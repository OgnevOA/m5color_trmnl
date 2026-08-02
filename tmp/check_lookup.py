"""Live check: bulk-enrich every line of the real shelf (scratch, not committed)."""

import asyncio
from pathlib import Path

import httpx

from app.music import catalogue
from app.music.shelf import Shelf


async def main() -> None:
    text = Path("app/music/shelf.default.txt").read_text(encoding="utf-8")
    shelf = Shelf.parse(text)
    print(f"shelf lines: {len(shelf)}\n", flush=True)

    hits = misses = 0
    async with httpx.AsyncClient() as http:
        for record in shelf:
            found = await catalogue.lookup(
                http, record.album, record.artist, record.aliases
            )
            if not found.found:
                misses += 1
                print(f"MISS  {record.artist or '?'} - {record.album}", flush=True)
                continue
            hits += 1
            cand, rel = found.candidate, found.release
            print(
                f"ok    {cand.artist} - {cand.album} "
                f"[{catalogue.released(cand, rel)}] "
                f"{len(rel.tracks)} tracks (+{len(rel.alt_tracks)} alt), "
                f"{rel.format or '?'}, {rel.label or '?'}",
                flush=True,
            )
    print(f"\n{hits} matched, {misses} left for manual pick")


if __name__ == "__main__":
    asyncio.run(main())
