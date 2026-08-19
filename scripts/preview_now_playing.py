"""Render the Now Playing card to PNGs, for looking at it without a panel.

Run from the repository root:

    PYTHONPATH=. python scripts/preview_now_playing.py --image path/to/still.jpg
    PYTHONPATH=. python scripts/preview_now_playing.py --title "Pulp Fiction"

The card is three quarters photograph and lands on a six-ink panel, so the two
things worth checking cannot be checked in a browser: whether the credits still
read once dithered, and whether the swatch chips come out as colours rather than
speckle. Each panel is therefore written twice -- the screenshot as Chromium
drew it, and the frame as the device will actually show it.

With ``--title`` and ``TMDB_API_KEY`` set this goes to the real API, which is
also the quickest way to see whether a given film resolves. Without a key it
renders from the fixture alone.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
from pathlib import Path

import httpx
from PIL import Image

from app.config import Settings
from app.home_assistant import NowPlaying
from app.modes.now_playing import build_card
from app.render import e1004, image_ops
from app.render.browser import BrowserRenderer

PANELS = {
    "e1004": (e1004.E1004_WIDTH, e1004.E1004_HEIGHT),
    "m5": (image_ops.TARGET_WIDTH, image_ops.TARGET_HEIGHT),
}


def fixture(args: argparse.Namespace) -> NowPlaying:
    """The media_player reading to render, as Home Assistant would report it."""
    return NowPlaying(
        title=args.title,
        signature="preview",
        content_type="tvshow" if args.series else "movie",
        series=args.series,
        season=args.season,
        episode=args.episode,
        app=args.app,
        picture=args.image_url,
    )


#: Stand-in credits for the offline path, at the length the header has to hold:
#: two writers' worth of column and a full four-name cast.
FAKE_FILM = [
    {"label": "Written by", "lines": ["Quentin Tarantino"], "css": ""},
    {"label": "Directed by", "lines": ["Quentin Tarantino"], "css": ""},
    {
        "label": "Starring",
        "lines": ["John Travolta", "Samuel L. Jackson", "Uma Thurman", "Bruce Willis"],
        "css": "np-credit-cast",
    },
]

FAKE_TV = [
    {"label": "Created by", "lines": ["David Lynch", "Mark Frost"], "css": ""},
    {
        "label": "Starring",
        "lines": ["Kyle MacLachlan", "Sheryl Lee", "Sherilyn Fenn", "Lara Flynn Boyle"],
        "css": "np-credit-cast",
    },
]


def local_card(playing: NowPlaying, image: Path) -> str:
    """Build the card from a local image, touching no network at all."""
    from app.modes.now_playing import _data_uri, _episode_line
    from app.render.swatches import dominant_colors
    from app.render.templates import render_now_playing_html

    data = image.read_bytes()
    television = playing.kind == "tv"
    return render_now_playing_html(
        title=playing.series or playing.title,
        badge=playing.app or "Now Playing",
        year="1990" if television else "1994",
        subtitle=_episode_line(playing),
        credits=FAKE_TV if television else FAKE_FILM,
        swatches=dominant_colors(data),
        image_uri=_data_uri(data),
    )


def to_frame(png: bytes, panel: str) -> bytes:
    """What the panel physically shows: the six-ink frame, decoded back to RGB."""
    if panel == "e1004":
        return e1004.frame_to_png(e1004.render_e1004_frame(png))
    return image_ops.dither_to_device_png(png, fit_mode="cover")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", default="Pulp Fiction")
    parser.add_argument("--series", default=None, help="Show name, for an episode")
    parser.add_argument("--season", default=None)
    parser.add_argument("--episode", default=None)
    parser.add_argument("--app", default="Plex", help="Player name, for the badge")
    parser.add_argument("--image", type=Path, help="Local still, instead of a lookup")
    parser.add_argument("--image-url", default=None, help="entity_picture to fetch")
    parser.add_argument("--out", type=Path, default=Path("tmp/now_playing"))
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        tmdb_api_key=os.environ.get("TMDB_API_KEY", ""),
        home_assistant_url=os.environ.get("HOME_ASSISTANT_URL", ""),
        home_assistant_token=os.environ.get("HOME_ASSISTANT_TOKEN", ""),
    )
    playing = fixture(args)

    if args.image:
        html = local_card(playing, args.image)
    else:
        async with httpx.AsyncClient() as http:
            html, caption = await build_card(http, settings, playing)
            print(f"card: {caption}")

    renderer = BrowserRenderer()
    await renderer.start()
    try:
        for panel, (width, height) in PANELS.items():
            png = await renderer.render_html(html, width=width, height=height)
            (args.out / f"{panel}.png").write_bytes(png)
            (args.out / f"{panel}-panel.png").write_bytes(to_frame(png, panel))
            with Image.open(io.BytesIO(png)) as img:
                print(f"{panel}: {img.size[0]}x{img.size[1]} -> {args.out}/{panel}.png")
    finally:
        await renderer.stop()


if __name__ == "__main__":
    asyncio.run(main())
