"""Checks for the Now Playing card: what gets identified, and what gets drawn.

Run from the repository root, with no network and no server:

    PYTHONPATH=. python scripts/check_now_playing.py

Home Assistant and TMDB are both stubbed, so this exercises the wiring rather
than either service. The failures worth guarding are the quiet ones. TMDB always
answers something, and answering with the sequel captions the panel with a cast
who are not in it. A media_player reports a film, an episode and a record
through the same three attributes, and reading them wrong sends an episode down
the film path. And the card has to come out of a player that offers almost
nothing, because plenty do.
"""

import asyncio

import httpx

from app import home_assistant, tmdb
from app.config import Settings
from app.home_assistant import NowPlaying
from app.modes import now_playing
from app.modes.base import ContentKind, ModeContext
from app.modes.now_playing import NowPlayingMode, build_card

# --------------------------------------------------------------------------- #
# Stubbed services
# --------------------------------------------------------------------------- #
PULP = {
    "id": 680,
    "title": "Pulp Fiction",
    "release_date": "1994-09-10",
    "backdrop_path": "/backdrop.jpg",
    "poster_path": "/poster.jpg",
    "credits": {
        "crew": [
            {"job": "Director", "name": "Quentin Tarantino"},
            {"job": "Screenplay", "name": "Quentin Tarantino"},
            {"job": "Story", "name": "Roger Avary"},
        ],
        "cast": [
            {"name": "John Travolta"},
            {"name": "Samuel L. Jackson"},
            {"name": "Uma Thurman"},
            {"name": "Bruce Willis"},
            {"name": "Ving Rhames"},
        ],
    },
}

PEAKS = {
    "id": 1920,
    "name": "Twin Peaks",
    "first_air_date": "1990-04-08",
    "backdrop_path": "/peaks.jpg",
    "created_by": [{"name": "David Lynch"}, {"name": "Mark Frost"}],
    "credits": {"cast": [{"name": "Kyle MacLachlan"}, {"name": "Sheryl Lee"}]},
}

#: A 2x2 PNG, so the swatch pass and the data URI have something real to chew.
PIXEL = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000020000000208020000"
    "00fdd49a730000001849444154789c6360f8cfc0f01f8819181a1802"
    "a30600b7c40216c9f1a1a80000000049454e44ae426082"
)

#: A media_player state as Home Assistant serves it, Plex playing an episode.
HA_STATE = "playing"
HA_ATTRS = {
    "media_content_id": "plex://episode/5",
    "media_content_type": "tvshow",
    "media_title": "The Orchid's Curse",
    "media_series_title": "Twin Peaks",
    "media_season": "2",
    "media_episode": "5",
    "app_name": "Plex",
    "entity_picture": "/api/media_proxy/xyz.png",
}

#: Every request the run made, so the checks can assert on routing.
calls: list[str] = []


def handler(request: httpx.Request) -> httpx.Response:
    path, params = request.url.path, request.url.params
    calls.append(path)

    if path.startswith("/api/states/"):
        return httpx.Response(
            200, json={"state": HA_STATE, "attributes": HA_ATTRS}
        )

    if path == "/3/search/movie":
        query = params.get("query", "")
        # Ordered as TMDB does: by popularity, so the sequel comes first.
        if query.lower() == "alien":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"id": 1, "title": "Alien: Romulus"},
                        {"id": 2, "title": "Alien"},
                    ]
                },
            )
        if query.lower() == "pulp fiction":
            return httpx.Response(200, json={"results": [{"id": 680, **PULP}]})
        return httpx.Response(200, json={"results": []})

    if path == "/3/search/tv":
        return httpx.Response(200, json={"results": [{"id": 1920, "name": "Twin Peaks"}]})

    if path == "/3/movie/680":
        return httpx.Response(200, json=PULP)
    if path == "/3/movie/2":
        return httpx.Response(200, json={"id": 2, "title": "Alien", "release_date": "1979-05-25"})
    if path == "/3/tv/1920":
        return httpx.Response(200, json=PEAKS)
    if path.startswith("/3/tv/1920/season/2/episode/5"):
        return httpx.Response(200, json={"name": "The Orchid's Curse", "still_path": "/still.jpg"})

    if request.url.host == "image.tmdb.org":
        return httpx.Response(200, content=PIXEL, headers={"content-type": "image/png"})
    if request.url.host == "ha.local":  # entity_picture / media proxy
        return httpx.Response(200, content=PIXEL, headers={"content-type": "image/png"})

    return httpx.Response(404, json={})


def client() -> httpx.AsyncClient:
    """A fresh stub, with an empty lookup cache and call log behind it."""
    tmdb._cache.clear()
    calls.clear()
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


SETTINGS = Settings(
    tmdb_api_key="key",
    home_assistant_url="http://ha.local",
    home_assistant_token="token",
    home_assistant_media_player_entity="media_player.living_room",
)


def playing(**kwargs) -> NowPlaying:
    kwargs.setdefault("title", "Pulp Fiction")
    kwargs.setdefault("signature", "sig")
    return NowPlaying(**kwargs)


# --------------------------------------------------------------------------- #
# What the player is showing
# --------------------------------------------------------------------------- #
def check_classification() -> None:
    """A film, an episode and a record arrive through the same attributes."""
    assert playing(content_type="movie").kind == "movie"
    assert playing(content_type="tvshow", series="Twin Peaks").kind == "tv"
    assert playing(content_type="music", artist="Queen").kind == "music"
    # No content type at all: the fields present still give it away.
    assert playing(series="Twin Peaks").kind == "tv"
    assert playing(album="Hot Space").kind == "music"

    # Music is never looked up on TMDB; an unlabelled title is worth a try.
    assert playing(content_type="music", artist="Queen").lookup is None
    assert playing().lookup == "movie"
    assert playing(series="Twin Peaks").lookup == "tv"


async def check_ha_parse() -> None:
    """The attribute names Home Assistant actually uses, read off a real state."""
    async with client() as http:
        found = await home_assistant.media_player_now_playing(http, SETTINGS)

    assert found is not None
    assert found.title == "The Orchid's Curse"
    assert found.series == "Twin Peaks"
    assert (found.season, found.episode) == ("2", "5")
    assert found.app == "Plex"
    assert found.picture == "/api/media_proxy/xyz.png"
    assert found.kind == "tv"
    # media_content_id is the stable identity, so a re-report of the same
    # episode does not count as a change.
    assert found.signature == "plex://episode/5"

    # Pausing a film does not mean you stopped watching it, so the card stays.
    # A player that has gone idle has nothing to show and holds the frame.
    global HA_STATE
    try:
        for state, expected in (("paused", True), ("idle", False), ("off", False)):
            HA_STATE = state
            async with client() as http:
                got = await home_assistant.media_player_now_playing(http, SETTINGS)
            assert (got is not None) is expected, state
    finally:
        HA_STATE = "playing"


def check_year_parsing() -> None:
    """Players that build a title from a file name carry the year inside it."""
    assert tmdb.split_year("Pulp Fiction (1994)") == ("Pulp Fiction", "1994")
    assert tmdb.split_year("Pulp Fiction [1994]") == ("Pulp Fiction", "1994")
    # Not a year: part of the name. Stripping these searches for the wrong film.
    assert tmdb.split_year("Blade Runner 2049") == ("Blade Runner 2049", None)
    assert tmdb.split_year("Apollo 13") == ("Apollo 13", None)


def check_title_gate() -> None:
    """TMDB answers something for anything; the gate decides if it is the thing."""
    assert tmdb._plausible("Pulp Fiction", "Pulp Fiction")
    # TMDB carries a subtitle the player does not.
    assert tmdb._plausible("Léon: The Professional", "Léon")
    # A typo should still land.
    assert tmdb._plausible("Pulp Ficton", "Pulp Fiction")
    # A sequel is a different film with a different cast.
    assert not tmdb._plausible("Doom Eternal", "Doom")
    assert not tmdb._plausible("Kill Bill", "Pulp Fiction")


# --------------------------------------------------------------------------- #
# The card
# --------------------------------------------------------------------------- #
async def check_film() -> None:
    """A film gets its own credits, its year, and a strip of its colours."""
    async with client() as http:
        html, caption = await build_card(http, SETTINGS, playing(content_type="movie"))

    assert "Pulp Fiction" in html, html[:400]
    assert "1994" in caption, caption
    assert "Directed by" in html and "Quentin Tarantino" in html
    # Both writing credits, in TMDB's job order rather than alphabetically.
    assert html.index("Quentin Tarantino") < html.index("Roger Avary")
    assert "John Travolta" in html and "Bruce Willis" in html
    # Billed cast is capped, so the header cannot grow past the artwork.
    assert "Ving Rhames" not in html
    assert "data:image/png;base64," in html
    # The backdrop, not the poster: it crops to a square without losing heads.
    assert "/backdrop.jpg" in calls[-1] or any("backdrop" in c for c in calls)


async def check_episode() -> None:
    """An episode credits its creators and names itself under the show."""
    async with client() as http:
        html, caption = await build_card(
            http,
            SETTINGS,
            playing(
                title="The Orchid's Curse",
                content_type="tvshow",
                series="Twin Peaks",
                season="2",
                episode="5",
            ),
        )

    assert "Twin Peaks" in caption, caption
    assert "Created by" in html and "David Lynch" in html
    assert "S2 E5" in html and "The Orchid&#39;s Curse" in html, html[:600]
    # Directors are not credited per episode, so that column is absent.
    assert "Directed by" not in html


async def check_sequel_is_not_the_film() -> None:
    """Searching "Alien" must not answer with "Alien: Romulus"."""
    async with client() as http:
        found = await tmdb.lookup(http, "key", title="Alien")
    assert found is not None and found.title == "Alien", found
    assert found.year == "1979", found


async def check_unidentified() -> None:
    """A player offering almost nothing still gets a card, from its own data."""
    async with client() as http:
        html, caption = await build_card(
            http,
            SETTINGS,
            playing(
                title="Some Home Video",
                content_type="music",
                artist="Nobody",
                album="Unreleased",
                app="Jellyfin",
                picture="/api/image/xyz.png",
            ),
        )

    assert "Some Home Video" in html
    assert "Nobody" in html and "Unreleased" in html
    # The badge carries the player's name when it gives one.
    assert "Jellyfin" in html
    # Music is never sent to TMDB.
    assert not any("/3/search" in c for c in calls), calls
    # Artwork fell back to what Home Assistant had.
    assert "data:image/png;base64," in html
    assert caption == "Some Home Video"


async def check_no_key() -> None:
    """Without a TMDB key the card still renders, from the player alone."""
    settings = Settings(
        tmdb_api_key="",
        home_assistant_url="http://ha.local",
        home_assistant_token="token",
    )
    async with client() as http:
        html, _ = await build_card(http, settings, playing(picture="/api/x.png"))
    assert "Pulp Fiction" in html
    assert "Quentin Tarantino" not in html


async def check_html_and_dedupe() -> None:
    """The card is html, and the same item does not get drawn twice.

    Returning html is also what keeps the calendar/weather overlay off the
    poster: the worker composites that onto image items only, so a card that is
    never an image can never collect one.
    """
    now_playing._LAST_SIG.clear()
    async with client() as http:
        ctx = ModeContext(http=http, settings=SETTINGS)
        item = await NowPlayingMode().generate(ctx)
        assert item is not None and item.kind is ContentKind.html, item
        assert "np-art" in (item.html or "")

        # Still the same episode on the next refill -> hold the frame.
        assert await NowPlayingMode().generate(ctx) is None

        # The watcher reads the same record, so it agrees the frame is current.
        assert now_playing.rendered_signature(
            SETTINGS.home_assistant_media_player_entity
        ) == "plex://episode/5"


async def check_cache() -> None:
    """The watcher asks every few seconds; TMDB must be asked once per film."""
    async with client() as http:
        for _ in range(3):
            await tmdb.lookup(http, "key", title="Pulp Fiction")
    searches = [c for c in calls if c.startswith("/3/search")]
    assert len(searches) == 1, calls


async def main() -> None:
    check_classification()
    await check_ha_parse()
    check_year_parsing()
    check_title_gate()
    await check_film()
    await check_episode()
    await check_sequel_is_not_the_film()
    await check_unidentified()
    await check_no_key()
    await check_html_and_dedupe()
    await check_cache()
    print("now playing: all checks passed")


if __name__ == "__main__":
    asyncio.run(main())
