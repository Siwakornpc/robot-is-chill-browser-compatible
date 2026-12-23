"""Render one level to a GIF without Discord.

Put this file in the root of your robot-is-chill clone, then run:
    python render_level.py baba/0level --game "PATH/TO/Baba Is You"   (one level)
    python render_level.py baba                                       (one world)
    python render_level.py all                                        (every world)
--game is only needed the first time.
When rendering many levels, existing GIFs are skipped; add --force to redo them.
"""
import argparse
import asyncio
import shutil
import warnings
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw, features


def copy_game_files(game: Path):
    """Copy what the renderer needs from your own copy of the game."""
    data = game / "Data"
    if not (data / "values.lua").is_file():
        raise SystemExit(f"No Data/values.lua in {game}")
    shutil.copy2(data / "values.lua", "data/values.lua")
    shutil.copytree(data / "Sprites", "data/sprites/vanilla", dirs_exist_ok=True)
    shutil.copytree(data / "Palettes", "data/palettes/vanilla", dirs_exist_ok=True)
    for world in (data / "Worlds").iterdir():
        if not world.is_dir():
            continue
        shutil.copytree(world, f"data/levels/{world.name}", dirs_exist_ok=True)
        for sub, dest in (("Sprites", "sprites"), ("Palettes", "palettes"), ("Images", "images")):
            if (world / sub).is_dir():
                shutil.copytree(world / sub, f"data/{dest}/{world.name}", dirs_exist_ok=True)


def allow_basic_text():
    """Without libraqm (usual on Windows), Pillow can't use font features, so drop them."""
    if features.check("raqm"):
        return
    original = ImageDraw.ImageDraw.multiline_text

    def multiline_text(self, *args, **kwargs):
        kwargs.pop("features", None)
        return original(self, *args, **kwargs)

    ImageDraw.ImageDraw.multiline_text = multiline_text


def copy_world_assets(world: str):
    """Copy a world's own images, palettes and sprites into place, as loadworld does."""
    for sub, dest in (("Images", "images"), ("Palettes", "palettes"), ("Sprites", "sprites")):
        folder = Path(f"data/levels/{world}/{sub}")
        if folder.is_dir():
            shutil.copytree(folder, f"data/{dest}/{world}", dirs_exist_ok=True)


def load_palette(name, source=None):
    """Stands in for the bot's database: read palettes straight from disk."""
    if isinstance(name, tuple):
        name, source = name
    for folder in (source, "vanilla"):
        path = Path(f"data/palettes/{folder}/{name}.png")
        if path.is_file():
            return Image.open(path).convert("RGBA")
    return None


def find_levels(target: str):
    """Turn "all", a world name or world/levelid into (world, levelid) pairs."""
    if "/" in target:
        return [tuple(target.split("/", 1))]
    pattern = "*/*.l" if target == "all" else f"{target}/*.l"
    return [(path.parent.name, path.stem) for path in sorted(Path("data/levels").glob(pattern))]


async def main(target: str, force: bool):
    from src.cogs.reader import Reader
    from src.cogs.render import Renderer
    from src.types import Color

    allow_basic_text()
    bot = SimpleNamespace(db=SimpleNamespace(palette=load_palette))
    renderer = Renderer(bot)
    original_render = renderer.render

    async def render(grid, shape, ctx):
        # Workaround: the renderer expects a Color here, not a palette position.
        if isinstance(ctx.background, tuple):
            ctx.background = Color(*load_palette(ctx.palette).getpixel(ctx.background))
        return await original_render(grid, shape, ctx)

    renderer.render = render
    bot.renderer = renderer

    levels = find_levels(target)
    if not levels:
        raise SystemExit(f"No levels found for {target!r} in data/levels")
    single = "/" in target
    if not single:
        # Missing sprites would otherwise flood the terminal.
        warnings.filterwarnings("ignore", message="Using default sprite")

    for world in {world for world, _ in levels}:
        copy_world_assets(world)

    Path("target/renders/failed.txt").unlink(missing_ok=True)
    reader = Reader(bot)
    skipped, failed = 0, []
    for number, (world, level_id) in enumerate(levels, 1):
        out = Path(f"target/renders/{world}/{level_id}.gif")
        if out.exists() and not (force or single):
            skipped += 1
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            await reader.render_level(level_id, source=world, remove_borders=True, keep_background=True)
        except Exception as error:
            if single:
                raise
            failed.append(f"{world}/{level_id}: {type(error).__name__}: {error}")
            out.unlink(missing_ok=True)  # don't leave a half-written GIF behind
        print(f"[{number}/{len(levels)}] {world}/{level_id}", flush=True)

    print(f"Done: {len(levels) - skipped - len(failed)} saved, {skipped} skipped, {len(failed)} failed.")
    if failed:
        Path("target/renders/failed.txt").write_text("\n".join(failed), encoding="utf-8")
        print("See target/renders/failed.txt for the failures.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("level", help="world/levelid, a world name, or all")
    parser.add_argument("--game", type=Path, help="Baba Is You install folder")
    parser.add_argument("--force", action="store_true", help="redo GIFs that already exist")
    args = parser.parse_args()
    if args.game:
        copy_game_files(args.game)
    if not Path("data/values.lua").is_file():
        raise SystemExit('data/values.lua is missing, so no objects can be drawn.\n'
                         'Run once with: --game "PATH/TO/Baba Is You"')
    asyncio.run(main(args.level, args.force))