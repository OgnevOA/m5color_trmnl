"""Checks for the NASA modes: what gets picked, and at what size.

Run from the repository root, with no network and no server:

    PYTHONPATH=. python scripts/check_nasa.py

Both APIs are stubbed. The failures worth guarding are the ones that still
produce a frame, just the wrong one. Neither source reports dimensions, so
orientation is measured from the pixels, and a bug there quietly fills a tall
panel with letterboxed landscapes. The archive's renditions differ by a hundred-
fold in size, so picking the wrong one either wastes the panel or tries to buffer
a film scan. And APOD runs a video some days, which is not something a
still-image panel can show.
"""

import asyncio
import io

import httpx
from PIL import Image

from app.config import Settings
from app.modes import nasa
from app.modes.base import ContentKind, ModeContext
from app.modes.nasa import ApodMode, NasaHubbleMode

#: The archive hands out plain-http asset URLs, exactly as the live API does.
#: The stub 301s them, and the client below does not follow redirects -- which
#: is how the real deployment is wired, and how this went unnoticed at first.
ASSETS = "http://images-assets.nasa.gov/image"
ASSETS_SECURE = "https://images-assets.nasa.gov/image"

#: Shapes the stub serves, by asset id: portrait, landscape, square.
SHAPES = {
    "tall-1": (600, 900),
    "tall-2": (800, 1200),
    "wide-1": (1600, 900),
    "wide-2": (1920, 1080),
    "square": (1000, 1000),
    "small-tall": (480, 640),
}

#: Every URL the run fetched, so the checks can assert on rendition choice.
calls: list[str] = []


def png(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (20, 30, 60)).save(buf, "PNG")
    return buf.getvalue()


def search_page(ids: list[str], total: int = 450) -> dict:
    return {
        "collection": {
            "metadata": {"total_hits": total},
            "items": [
                {
                    "href": f"{ASSETS}/{asset}/collection.json",
                    "data": [
                        {
                            "nasa_id": asset,
                            "title": f"Photograph {asset}",
                            "date_created": "1972-12-07T00:00:00Z",
                        }
                    ],
                    "links": [{"href": f"{ASSETS}/{asset}/{asset}~thumb.jpg"}],
                }
                for asset in ids
            ],
        }
    }


def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    calls.append(url)

    if url.startswith("http://"):
        return httpx.Response(
            301, headers={"location": "https://" + url[len("http://") :]}
        )

    if "images-api.nasa.gov/search" in url:
        return httpx.Response(200, json=search_page(list(SHAPES)))

    if url.endswith("collection.json"):
        asset = url.rsplit("/", 2)[1]
        # Deliberately unordered, and missing ~large for one asset.
        renditions = ["medium", "orig", "thumb"]
        if asset != "tall-2":
            renditions.insert(0, "large")
        return httpx.Response(
            200, json=[f"{ASSETS}/{asset}/{asset}~{r}.jpg" for r in renditions]
        )

    if url.startswith(ASSETS_SECURE):
        asset = url.rsplit("/", 2)[1]
        return httpx.Response(200, content=png(*SHAPES[asset]))

    if "planetary/apod" in url:
        return httpx.Response(200, json=APOD_BATCH)

    if url.startswith("https://apod.example/"):
        name = url.rsplit("/", 1)[-1].removesuffix(".jpg").removesuffix("-hd")
        return httpx.Response(200, content=png(*SHAPES[name]))

    return httpx.Response(404)


APOD_BATCH = [
    {
        "media_type": "video",
        "title": "A Film About Saturn",
        "url": "https://youtube.example/x",
        "date": "2024-03-02",
    },
    {
        "media_type": "image",
        "title": "Wide Field of the Milky Way",
        "url": "https://apod.example/wide-1.jpg",
        "hdurl": "https://apod.example/wide-1-hd.jpg",
        "date": "2023-05-04",
    },
    {
        # Portrait, but a 1990s-sized one: outranked by any full-size entry.
        "media_type": "image",
        "title": "Early Days of the Picture of the Day",
        "url": "https://apod.example/small-tall.jpg",
        "date": "1997-02-11",
    },
    {
        "media_type": "image",
        "title": "The Pillars, Standing Tall",
        "url": "https://apod.example/tall-1.jpg",
        "hdurl": "https://apod.example/tall-2-hd.jpg",
        "date": "2022-11-19",
        "copyright": "\nJane  Astronomer\n",
    },
    {"media_type": "image", "title": "No URL Here", "date": "2021-01-01"},
]


def client() -> httpx.AsyncClient:
    """A fresh stub, with an empty page cache and call log behind it.

    Redirects are deliberately not followed, matching the shared client the
    modes are actually handed at runtime.
    """
    nasa._pages_cache.clear()
    calls.clear()
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def assert_no_redirects() -> None:
    """Nothing should have been requested over plain http."""
    insecure = [c for c in calls if c.startswith("http://")]
    assert not insecure, insecure


SETTINGS = Settings(nasa_api_key="key")


def ctx(http: httpx.AsyncClient) -> ModeContext:
    return ModeContext(http=http, settings=SETTINGS)


# --------------------------------------------------------------------------- #
# Plumbing
# --------------------------------------------------------------------------- #
def check_helpers() -> None:
    """Captions, years and rendition URLs."""
    assert nasa._https(f"{ASSETS}/a/a~large.jpg") == f"{ASSETS_SECURE}/a/a~large.jpg"
    assert nasa._https("https://x/y") == "https://x/y"
    assert nasa._https(None) is None

    assert nasa._caption("Apollo 17 liftoff", 1972) == "Apollo 17 liftoff (1972)"
    assert nasa._caption("Untitled", None) == "Untitled"
    # NASA titles run to whole sentences; the overlay has one line for them.
    long = "Apollo 11 Mission image - Astronaut Edwin Aldrin poses beside the flag"
    assert len(nasa._shorten(long)) <= nasa._TITLE_MAX + 1
    assert not nasa._shorten(long).endswith(" \u2026")

    assert nasa._year_of("1972-12-07T00:00:00Z") == 1972
    assert nasa._year_of(None) is None

    # Ingest filenames are not captions; real titles survive untouched.
    assert nasa._human_title("GSFC_20170331_2017-9420_050") is None
    assert nasa._human_title("ksc-81pc-137") is None
    assert nasa._human_title("iss038e017409") is None
    assert nasa._human_title("  ") is None
    assert nasa._human_title("Apollo 11 Lunar Module") == "Apollo 11 Lunar Module"
    assert nasa._human_title("Skylab") == "Skylab"

    thumb = f"{ASSETS}/as11/as11~thumb.jpg"
    assert nasa._rendition_from(thumb, "large") == f"{ASSETS}/as11/as11~large.jpg"
    assert nasa._rendition_from("no-tilde", "large") is None

    # A manifest arrives as a bare list, or wrapped by the /asset endpoint.
    assert nasa._manifest_hrefs(["a", "b"]) == ["a", "b"]
    assert nasa._manifest_hrefs({"collection": {"items": [{"href": "a"}]}}) == ["a"]
    assert nasa._manifest_hrefs(None) == []


def check_portrait_preference() -> None:
    """Landscape is used only when a batch turns up nothing taller."""
    tall = [{"width": 600, "height": 900, "id": "t"}]
    wide = [{"width": 1600, "height": 900, "id": "w"}]
    for _ in range(20):
        assert nasa._prefer_portrait(tall + wide)["id"] == "t"
    # Nothing portrait: a landscape frame beats no frame.
    assert nasa._prefer_portrait(wide)["id"] == "w"
    # Square is not portrait -- it fits the panel no better than wide does.
    assert nasa._prefer_portrait([{"width": 10, "height": 10, "id": "s"}])["id"] == "s"


async def check_download_cap() -> None:
    """An unexpectedly enormous asset is abandoned, not buffered."""
    async with client() as http:
        with_cap = nasa._download(ctx(http), f"{ASSETS}/wide-2/x.jpg", cap=64)
        try:
            await with_cap
            raise AssertionError("expected the cap to trip")
        except ValueError as exc:
            assert "exceeds" in str(exc), exc


# --------------------------------------------------------------------------- #
# Archive modes
# --------------------------------------------------------------------------- #
async def check_archive_picks_portrait() -> None:
    """A tall photograph, at the rendition meant for display."""
    async with client() as http:
        item = await NasaHubbleMode().generate(ctx(http))

    assert item.kind is ContentKind.image, item
    assert item.title.startswith("Photograph tall-"), item.title
    assert item.title.endswith("(1972)"), item.title

    with Image.open(io.BytesIO(item.image_bytes)) as img:
        assert img.height > img.width, img.size

    # ~large where it exists; ~orig only for the asset that has no ~large, and
    # never ~medium or ~thumb as the frame itself.
    drawn = calls[-1]
    assert "~large." in drawn or ("tall-2" in drawn and "~orig." in drawn), drawn
    assert_no_redirects()


async def check_archive_page_cache() -> None:
    """The topic's size is looked up once, not on every refill."""
    async with client() as http:
        mode = NasaHubbleMode()
        for _ in range(3):
            await mode.generate(ctx(http))
    searches = [c for c in calls if "images-api.nasa.gov/search" in c]
    # One search to learn the page count, then one per refill.
    assert len(searches) == 4, searches
    # 450 hits over 100 per page -> five pages, all within the cap.
    assert nasa._pages_cache[NasaHubbleMode.topic_query][1] == 5, nasa._pages_cache


async def check_archive_collage() -> None:
    """A mosaic of several photographs, from both orientations."""
    async with client() as http:
        item = await NasaHubbleMode().generate_collage(ctx(http), 4)

    assert item.kind is ContentKind.html, item
    assert item.html.count("data:image/jpeg;base64,") == 4, item.title
    # Tiles come from ~medium, rewritten from the thumbnail rather than looked
    # up one manifest at a time.
    assert any("~medium." in c for c in calls), calls
    assert not any("collection.json" in c for c in calls), calls
    assert_no_redirects()


async def check_machine_title_fallback() -> None:
    """An item titled with its ingest filename is captioned with the topic."""

    def stub(request: httpx.Request) -> httpx.Response:
        if "images-api.nasa.gov/search" in str(request.url):
            page = search_page(["tall-1"], total=100)
            page["collection"]["items"][0]["data"][0]["title"] = "GSFC_2017_9420_050"
            return httpx.Response(200, json=page)
        return handler(request)

    nasa._pages_cache.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(stub)) as http:
        item = await NasaHubbleMode().generate(ctx(http))
    assert item.kind is ContentKind.image, item
    assert item.title == "Hubble (1972)", item.title


async def check_archive_failure() -> None:
    """A source that is down costs a frame, not the mode."""

    def dead(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    nasa._pages_cache.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(dead)) as http:
        item = await NasaHubbleMode().generate(ctx(http))
    assert item.kind is ContentKind.text and item.title == "Hubble", item


# --------------------------------------------------------------------------- #
# APOD
# --------------------------------------------------------------------------- #
async def check_apod() -> None:
    """The portrait entry, credited to whoever took it."""
    async with client() as http:
        item = await ApodMode().generate(ctx(http))

    assert item.kind is ContentKind.image, item
    assert item.title.startswith("The Pillars, Standing Tall (2022)"), item.title
    # An entry's own copyright rides along with the title: the overlay's credit
    # line is fixed per mode, so it has nowhere else to go. Whitespace tidied.
    assert item.title.endswith("Jane Astronomer"), item.title

    with Image.open(io.BytesIO(item.image_bytes)) as img:
        assert img.height > img.width, img.size
        # 600x900 is under the panel's 1200, so the high-resolution copy is
        # fetched; that stub is 800x1200.
        assert img.size == (800, 1200), img.size

    # Videos and entries without a picture are never candidates, and a portrait
    # too small for the panel loses to a full-size one.
    assert not any("youtube" in c for c in calls), calls
    assert "Early Days" not in item.title, item.title


async def check_apod_keeps_measured_bytes() -> None:
    """Measuring downloads the picture, so it is not then fetched a second time."""
    async with client() as http:
        await ApodMode().generate(ctx(http))
    tall_1 = [c for c in calls if c.endswith("tall-1.jpg")]
    assert len(tall_1) == 1, tall_1


async def check_apod_video_only() -> None:
    """A batch of nothing but videos falls back rather than crashing."""

    def videos(request: httpx.Request) -> httpx.Response:
        if "planetary/apod" in str(request.url):
            return httpx.Response(200, json=[APOD_BATCH[0]])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(videos)) as http:
        item = await ApodMode().generate(ctx(http))
    assert item.kind is ContentKind.text, item


async def main() -> None:
    check_helpers()
    check_portrait_preference()
    await check_download_cap()
    await check_archive_picks_portrait()
    await check_archive_page_cache()
    await check_archive_collage()
    await check_machine_title_fallback()
    await check_archive_failure()
    await check_apod()
    await check_apod_keeps_measured_bytes()
    await check_apod_video_only()
    print("nasa: all checks passed")


if __name__ == "__main__":
    asyncio.run(main())
