import asyncio
import hashlib
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from quart import Quart, Response, jsonify, redirect, request, send_from_directory
from import_macros import refresh_public_macros, stored_macro_revision

ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / "cache"
PUBLIC_RENDER_DIR = CACHE_DIR / "renders"
WEB_DIR = ROOT / "web"
CACHE_DIR.mkdir(exist_ok=True)
PUBLIC_RENDER_DIR.mkdir(exist_ok=True)

RATE_SECONDS = int(os.environ.get("RATE_SECONDS", "0"))
RENDER_TIMEOUT = float(os.environ.get("RENDER_TIMEOUT", "60"))
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "2"))
MACRO_REFRESH_SECONDS = int(os.environ.get("MACRO_REFRESH_SECONDS", "3600"))
MACRO_REFRESH_TIMEOUT = int(os.environ.get("MACRO_REFRESH_TIMEOUT", "10"))
MAX_SCENE_LEN =  2 ** 22
MAX_SCENE_LINES = 20
MAX_FAILS_PER_MIN = 10
CACHE_MAX_FILES = 2000
PUBLIC_RENDER_MAX_FILES = 2000

app = Quart(__name__)
macro_revision = ""
last_macro_refresh = 0.0
macro_refresh_lock = asyncio.Lock()
macro_refresh_ready = asyncio.Event()
cooldown: dict[str, float] = {}      # ip -> time of next allowed render
failures: dict[str, deque] = {}      # ip -> timestamps of recent failed renders
inflight: set[str] = set()
slots = asyncio.Semaphore(MAX_CONCURRENT)

if not (ROOT / "robot.db").exists():
    print("WARNING: robot.db not found - run build_db.py first.", file=sys.stderr)

async def refresh_macro_snapshot(force: bool = False):
    global macro_revision, last_macro_refresh
    db_path = ROOT / "robot.db"
    async with macro_refresh_lock:
        if not force and time.monotonic() - last_macro_refresh < MACRO_REFRESH_SECONDS:
            return
        try:
            count, macro_revision = await asyncio.to_thread(
                refresh_public_macros, db_path, timeout=MACRO_REFRESH_TIMEOUT
            )
            print(f"Loaded {count} public macros.", file=sys.stderr)
        except Exception as exc:
            print(f"WARNING: Could not refresh public macros: {exc}", file=sys.stderr)
            try:
                macro_revision = await asyncio.to_thread(stored_macro_revision, db_path)
                print("Using the saved macro snapshot.", file=sys.stderr)
            except Exception as fallback_exc:
                macro_revision = "unavailable"
                print(f"WARNING: Could not read the saved macro snapshot: {fallback_exc}", file=sys.stderr)
        finally:
            last_macro_refresh = time.monotonic()
            macro_refresh_ready.set()

@app.before_serving
async def refresh_macros_on_startup():
    global macro_revision
    try:
        macro_revision = await asyncio.to_thread(stored_macro_revision, ROOT / "robot.db")
    except Exception as exc:
        macro_revision = "unavailable"
        print(f"WARNING: Could not read the saved macro snapshot: {exc}", file=sys.stderr)
    app.add_background_task(refresh_macro_snapshot, force=True)

@app.before_request
async def refresh_macros_if_stale():
    if request.endpoint not in ("index", "render_route") or MACRO_REFRESH_SECONDS <= 0:
        return
    if request.endpoint == "render_route" and not macro_refresh_ready.is_set():
        await macro_refresh_ready.wait()
    if not macro_refresh_ready.is_set() or time.monotonic() - last_macro_refresh < MACRO_REFRESH_SECONDS or inflight:
        return
    await refresh_macro_snapshot()

def client_ip() -> str:
    if TRUST_PROXY:  # last entry = the one our own proxy appended
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[-1].strip()
    return request.remote_addr or "unknown"

def error(status: int, message: str, retry_after: float | None = None):
    resp = jsonify({"error": message})
    resp.status_code = status
    if retry_after is not None:
        resp.headers["Retry-After"] = str(max(1, int(retry_after)))
    return resp

@app.after_request
async def add_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = ALLOWED_ORIGIN
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Expose-Headers"] = "Retry-After, Server-Timing"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp

def cache_lookup(key: str):
    for path in CACHE_DIR.glob(f"{key}.*"):
        return path
    return None

def cache_store(key: str, src: Path) -> Path:
    files = sorted(CACHE_DIR.iterdir(), key=lambda p: p.stat().st_mtime)

    for old in files[: max(0, len(files) - CACHE_MAX_FILES + 1)]:
        old.unlink(missing_ok=True)

    dest = CACHE_DIR / f"{key}{src.suffix}"
    shutil.move(str(src), dest)
    return dest

def save_public_render(src: Path) -> str:
    timestamp = datetime.now().strftime("render_%Y-%m-%d_%H.%M.%S")
    suffix = src.suffix
    filename = f"{timestamp}{suffix}"
    dest = PUBLIC_RENDER_DIR / filename
    collision = 1

    while dest.exists():
        collision += 1
        filename = f"{timestamp}_{collision}{suffix}"
        dest = PUBLIC_RENDER_DIR / filename

    shutil.copyfile(src, dest)

    files = sorted(PUBLIC_RENDER_DIR.iterdir(), key=lambda p: p.stat().st_mtime)
    for old in files[: max(0, len(files) - PUBLIC_RENDER_MAX_FILES)]:
        old.unlink(missing_ok=True)

    return filename

def image_response(path: Path, cached: bool):
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    resp = Response(path.read_bytes(), mimetype=ctype)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    resp.headers["X-Cache"] = "HIT" if cached else "MISS"
    return resp

@app.get("/")
async def index():
    return await send_from_directory(WEB_DIR, "index.html")

@app.get("/health")
async def health():
    return jsonify({"ok": True})

@app.get("/renders/<filename>")
async def public_render(filename: str):
    response = await send_from_directory(PUBLIC_RENDER_DIR, filename)
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response

@app.get("/render")
@app.post("/render")
async def render_route():
    params = await request.get_json(silent=True) if request.method == "POST" else request.args
    params = params if isinstance(params, dict) or request.method == "GET" else {}
    mode = str(params.get("mode", "r")).lower()
    mode = {"tile": "t", "text": "r", "rule": "r"}.get(mode, mode)
    scene_value = params.get("scene")
    scene = scene_value.strip() if isinstance(scene_value, str) else ""
    share = params.get("share") is True or params.get("share") == "1"
    fresh = (
        params.get("fresh") is True or params.get("fresh") == "1"
        or (mode == "t" and scene == "2")
    )

    if mode not in ("t", "r"):
        return error(400, "mode must be 'tile'/'t' or 'text'/'rule'/'r'.")
    if not scene:
        return error(400, "scene is empty.")
    if len(scene) > MAX_SCENE_LEN or scene.count("\n") >= MAX_SCENE_LINES:
        return error(400, f"scene is too long (max {MAX_SCENE_LEN} characters, {MAX_SCENE_LINES} lines).")

    key = hashlib.sha256(f"{mode}\n{macro_revision}\n{scene}".encode()).hexdigest()[:32]

    ip, now = client_ip(), time.time()
    if cooldown.get(ip, 0) > now:
        return error(429, "Too many requests: one render per minute.", cooldown[ip] - now)

    hit = None if fresh else cache_lookup(key)
    if hit:
        cooldown[ip] = now + RATE_SECONDS
        if share:
            return redirect(f"/renders/{save_public_render(hit)}")
        return image_response(hit, cached=True)

    ip, now = client_ip(), time.time()
    if cooldown.get(ip, 0) > now:
        return error(429, "Too many requests: one render per minute.", cooldown[ip] - now)
    recent = failures.setdefault(ip, deque())

    while recent and recent[0] < now - 60:
        recent.popleft()
    if len(recent) >= MAX_FAILS_PER_MIN:
        return error(429, "Too many failed renders. Wait a minute.", recent[0] + 60 - now)
    if ip in inflight:
        return error(429, "A render from your address is already running.", 2)
    if slots.locked():
        return error(503, "The renderer is busy. Try again shortly.", 5)

    inflight.add(ip)
    try:
        async with slots:
            return await run_render(mode, scene, key, ip, share, fresh)
    finally:
        inflight.discard(ip)

async def run_render(mode: str, scene: str, key: str, ip: str, share: bool, fresh: bool):
    tmp = Path(tempfile.mkdtemp(prefix="render_"))

    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "render_cli.py", f"={mode} {scene}", "-o", str(tmp / "out"),
            cwd=str(ROOT), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout, err = await asyncio.wait_for(proc.communicate(), RENDER_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()

            await proc.wait()

            failures.setdefault(ip, deque()).append(time.time())
            return error(504, f"Render took longer than {RENDER_TIMEOUT:g}s and was stopped.")

        outputs = list(tmp.glob("out.*"))

        if proc.returncode != 0 or not outputs:
            failures.setdefault(ip, deque()).append(time.time())

            text = err.decode("utf-8", "replace").strip().splitlines()
            last = text[-1] if text else ""

            if last.startswith("Render error:"):
                return error(400, last.removeprefix("Render error:").strip()[:300])
            
            print(f"render failed (code {proc.returncode}):\n" + "\n".join(text[-15:]), file=sys.stderr)
            return error(500, "The renderer failed on this input.")

        cooldown[ip] = time.time() + RATE_SECONDS           # only successes count

        if len(cooldown) > 10000:                           # drop expired entries
            for k in [k for k, v in cooldown.items() if v < time.time()]:
                del cooldown[k]
                
        rendered = outputs[0] if fresh else cache_store(key, outputs[0])
        timing_match = re.search(
            r"Timer: On Startup: ([\d.]+), On Render: ([\d.]+)",
            stdout.decode("utf-8", "replace"),
        )

        if share:
            response = redirect(f"/renders/{save_public_render(rendered)}")
        else:
            response = image_response(rendered, cached=False)

        if timing_match:
            response.headers["Server-Timing"] = (
                f"startup;dur={timing_match.group(1)}, render;dur={timing_match.group(2)}"
            )
        if fresh:
            response.headers["Cache-Control"] = "no-store"
        return response
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8000")))
