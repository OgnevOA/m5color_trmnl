"""End-to-end check of the shelf API against a live app (scratch)."""

import asyncio
import os
import shutil
from pathlib import Path

DATA = Path("tmp/apicheck")
os.environ.update(
    {
        "DATA_DIR": str(DATA),
        "DEVICE_ID": "test-device",
        "DEVICE_TOKEN": "test-token",
        "TELEGRAM_BOT_TOKEN": "",
        "TURNTABLE_ENTITY": "sensor.turntable_now_playing",
        "HOME_ASSISTANT_URL": "http://127.0.0.1:1",
        "HOME_ASSISTANT_TOKEN": "x",
        "MUSIC_HISTORY_ENABLED": "true",
    }
)

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402


async def main() -> None:
    shutil.rmtree(DATA, ignore_errors=True)
    DATA.mkdir(parents=True, exist_ok=True)

    from app.api.ui import router
    from app.runtime import shutdown, startup

    # No browser renderer or bot here: this exercises the API, not the panels.
    ctx = await startup(run_worker=False, run_bot=False)
    assert ctx.music is not None, "listening history failed to start"
    assert ctx.shelf is not None, "shelf failed to start"

    app = FastAPI()
    app.include_router(router)
    app.state.ctx = ctx
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=180
        ) as client:
            await checks(client)
    finally:
        await shutdown(ctx)


async def checks(client: httpx.AsyncClient) -> None:
    base = "/api/ui/music"

    resp = await client.get(f"{base}/shelf")
    resp.raise_for_status()
    shelf = resp.json()
    print(f"ok  shelf seeded: {len(shelf['records'])} records at {shelf['path']}")
    assert len(shelf["records"]) == 23, len(shelf["records"])
    assert shelf["path"].endswith("shelf.json")
    first = shelf["records"][0]
    assert set(first) >= {"album", "artist", "tracks", "plays", "enriched"}, first

    resp = await client.get(f"{base}/catalogue/search", params={"q": "Pawn Hearts"})
    resp.raise_for_status()
    results = resp.json()["results"]
    print(f"ok  search -> {[(r['artist'], r['album'], r['year']) for r in results[:3]]}")
    assert results, "expected search results"
    pick = results[0]

    resp = await client.get(f"{base}/catalogue/cover/{pick['id']}.jpg")
    print(f"ok  search cover -> HTTP {resp.status_code}, {len(resp.content)} bytes")

    resp = await client.post(
        f"{base}/shelf/records",
        json={
            "album": "Selling England by the Pound",
            "artist": "Genesis",
            "release_group_id": None,
        },
    )
    resp.raise_for_status()
    added = resp.json()["record"]
    print(
        f"ok  added: {added['artist']} - {added['album']} "
        f"[{added['year']}] {len(added['tracks'])} tracks, "
        f"{added['format']}, cover={added['has_cover']}"
    )
    assert added["tracks"], "expected a track list"
    assert added["has_cover"], "expected a sleeve"

    resp = await client.get(f"{base}/cover/{'shelf-' + added['key']}.jpg")
    print(f"ok  shelf cover served: HTTP {resp.status_code}, {len(resp.content)} bytes")
    assert resp.status_code == 200

    resp = await client.post(
        f"{base}/shelf/records", json={"album": "Selling England by the Pound",
                                       "artist": "Genesis"}
    )
    assert resp.status_code == 409, resp.status_code
    print("ok  duplicate rejected")

    resp = await client.patch(
        f"{base}/shelf/records/{added['key']}",
        json={"aliases": ["Selling England"]},
    )
    resp.raise_for_status()
    assert resp.json()["record"]["aliases"] == ["Selling England"]
    assert resp.json()["record"]["tracks"], "alias edit lost the track list"
    print("ok  alias edit keeps the catalogue data")

    resp = await client.delete(f"{base}/shelf/records/{added['key']}")
    resp.raise_for_status()
    keys = [r["key"] for r in resp.json()["shelf"]["records"]]
    assert added["key"] not in keys
    print(f"ok  removed; {len(keys)} records remain")

    resp = await client.put(
        f"{base}/shelf", json={"text": "Queen - Greatest Hits II\nMiles Davis - Kind of Blue"}
    )
    resp.raise_for_status()
    records = resp.json()["records"]
    print(f"ok  bulk text replace -> {[r['album'] for r in records]}")
    assert len(records) == 2

    print("\nAll API checks passed")


if __name__ == "__main__":
    asyncio.run(main())
