"""Live check of the MusicBrainz catalogue lookups (scratch, not committed)."""

import asyncio
import sys

import httpx

from app.music import catalogue


async def main() -> None:
    async with httpx.AsyncClient() as http:
        for album, artist in [
            ("Greatest Hits II", "Queen"),
            ("Twin Peaks Soundtrack", None),
            ("MCMXC a.D.", "Enigma"),
            ("Please Please Me", "The Beatles"),
            ("Jeff Wayne's Musical Version of The War of The Worlds", None),
            ("Так закалялась сталь", "Гражданская оборона"),
        ]:
            cands = await catalogue.search(http, album, artist, limit=4)
            print(f"\n=== {artist or '?'} - {album} -> {len(cands)} candidates", flush=True)
            for c in cands:
                print("   ", c.year, "|", c.artist, "|", c.album, "|", c.type)
            if not cands:
                continue
            best = cands[0]
            rel = await catalogue.detail(http, best.id)
            print(
                "  chosen:", best.album,
                "| year", catalogue.released(best, rel),
                "| label", rel.label,
                "| format", rel.format,
                "| discs", rel.discs,
                flush=True,
            )
            print("  tracks:", len(rel.tracks), "->", list(rel.tracks[:5]))
            art = await catalogue.cover(http, best.id, catalogue.THUMB_PX)
            print("  cover bytes:", len(art) if art else None, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
    print("\nOK", file=sys.stderr)
