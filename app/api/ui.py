"""Open LAN web control-panel API (``/api/ui/*``).

A thin JSON layer over the existing :class:`~app.services.Services` facade so the
React SPA (served from ``web/dist``) can drive every device: read status and
telemetry, change settings, push content, and preview the next frame.

Unauthenticated on purpose -- the same posture as the ``/stats`` page. It is
meant for a trusted LAN deployment; do not expose it to the public internet.
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from ..modes.artist import ArtistMode
from ..modes.registry import available_modes
from ..music import catalogue
from ..music.enrich import ShelfEnricher
from ..music.store import MusicHistory
from ..services import PHOTO_COLLAGE_MAX, Services

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ui", tags=["ui"])


def _services(request: Request, device_id: str) -> Services:
    """Resolve the ``Services`` for a device stack, or 404 if unknown."""
    ctx = request.app.state.ctx
    if not ctx.stacks:
        raise HTTPException(status_code=503, detail="No device stacks running")
    stack = ctx.stacks.get(device_id)
    if stack is None:
        raise HTTPException(status_code=404, detail="Unknown device")
    return stack.services


def _music(request: Request) -> MusicHistory:
    """Resolve the shared listening history, or 503 when it is not running."""
    music = getattr(request.app.state.ctx, "music", None)
    if music is None:
        raise HTTPException(
            status_code=503, detail="Listening history is not configured"
        )
    return music


# --------------------------------------------------------------------------- #
# Request bodies
# --------------------------------------------------------------------------- #
class ModeBody(BaseModel):
    name: str


class IntervalBody(BaseModel):
    minutes: int


class ToggleBody(BaseModel):
    enabled: bool


class CountBody(BaseModel):
    count: int


class TextBody(BaseModel):
    text: str


class QrBody(BaseModel):
    payload: str


class ImageIdBody(BaseModel):
    image_id: str


class ShelfAddBody(BaseModel):
    album: str
    artist: Optional[str] = None
    aliases: Optional[list[str]] = None
    #: Set when the user picked a specific release out of the search results,
    #: which skips the catalogue search entirely.
    release_group_id: Optional[str] = None


class ShelfEditBody(BaseModel):
    album: Optional[str] = None
    artist: Optional[str] = None
    aliases: Optional[list[str]] = None
    release_group_id: Optional[str] = None
    #: Re-read the record from the catalogue, keeping its name.
    refresh: bool = False


# --------------------------------------------------------------------------- #
# Read endpoints
# --------------------------------------------------------------------------- #
@router.get("/meta")
async def meta() -> JSONResponse:
    """Static choices the UI needs to render pickers (modes, collage counts)."""
    return JSONResponse(
        {
            "modes": available_modes(),
            "collage_counts": list(ArtistMode.COLLAGE_COUNTS),
            "collage_count_default": ArtistMode.COLLAGE_COUNT_DEFAULT,
            "photo_collage_max": PHOTO_COLLAGE_MAX,
        }
    )


@router.get("/devices")
async def devices(request: Request) -> JSONResponse:
    """Every device stack running in this process (id + panel type; no tokens)."""
    ctx = request.app.state.ctx
    out = [
        {"device_id": device_id, "device_type": stack.settings.device_type}
        for device_id, stack in ctx.stacks.items()
    ]
    return JSONResponse({"devices": out})


@router.get("/devices/{device_id}/status")
async def device_status(request: Request, device_id: str) -> JSONResponse:
    """Live status + settings snapshot for one device."""
    services = _services(request, device_id)
    snapshot = await services.get_status_snapshot()
    data = snapshot.model_dump(mode="json")
    data["device_type"] = services.settings.device_type
    return JSONResponse(data)


@router.get("/devices/{device_id}/stats")
async def device_stats(
    request: Request,
    device_id: str,
    days: int = Query(default=7, ge=1, le=90),
) -> JSONResponse:
    """Telemetry summary + raw records for the last ``days`` days."""
    services = _services(request, device_id)
    summary = await services.get_stats_summary(hours=days * 24)
    records = await services.get_stats_records(days=days)
    return JSONResponse(
        {"device_id": device_id, "days": days, "summary": summary, "records": records}
    )


@router.get("/devices/{device_id}/preview.png")
async def device_preview(request: Request, device_id: str) -> Response:
    """PNG of the next frame the device will show (E1004 .bin is decoded)."""
    services = _services(request, device_id)
    result = await services.get_next_preview_image()
    if result is None:
        raise HTTPException(status_code=404, detail="No preview available yet")
    data, image_id = result
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "no-store", "X-Image-Id": image_id},
    )


@router.get("/devices/{device_id}/current.png")
async def device_current(request: Request, device_id: str) -> Response:
    """PNG of the frame currently on the device (overlay included; E1004 decoded)."""
    services = _services(request, device_id)
    result = await services.get_current_image()
    if result is None:
        raise HTTPException(status_code=404, detail="No current image yet")
    data, image_id = result
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "no-store", "X-Image-Id": image_id},
    )


# --------------------------------------------------------------------------- #
# Listening history (global: one turntable, not per device)
# --------------------------------------------------------------------------- #
@router.get("/music/now")
async def music_now(request: Request) -> JSONResponse:
    """The record currently spinning, with its album session, or ``null``."""
    music = _music(request)
    return JSONResponse({"now": await music.now_playing()})


@router.get("/music/sessions")
async def music_sessions(
    request: Request,
    days: int = Query(default=30, ge=1, le=3650),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> JSONResponse:
    """Album spins, newest first -- the timeline's primary unit."""
    music = _music(request)
    sessions = await music.sessions(days=days, limit=limit, offset=offset)
    return JSONResponse({"days": days, "sessions": sessions})


@router.get("/music/history")
async def music_history(
    request: Request,
    days: int = Query(default=30, ge=1, le=3650),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> JSONResponse:
    """Raw per-track plays, for the timeline's Tracks view."""
    music = _music(request)
    plays = await music.history(days=days, limit=limit, offset=offset)
    return JSONResponse({"days": days, "plays": plays})


@router.get("/music/stats")
async def music_stats(
    request: Request,
    days: int = Query(default=30, ge=1, le=3650),
) -> JSONResponse:
    """Listening summary: spins per day, top artists, top albums."""
    music = _music(request)
    return JSONResponse(await music.stats(days=days))


# --------------------------------------------------------------------------- #
# The shelf: the records you own
# --------------------------------------------------------------------------- #
def _shelf(request: Request) -> ShelfEnricher:
    """The shelf writer, or 503 when no shelf is configured."""
    shelf = getattr(request.app.state.ctx, "shelf", None)
    if shelf is None:
        raise HTTPException(status_code=503, detail="No shelf is configured")
    return shelf


async def _shelf_payload(music: MusicHistory) -> dict:
    """The collection, each record with how much it has been played."""
    shelf_file = music.shelf
    if shelf_file is None:
        return {"text": "", "records": [], "path": None}

    played = await music.shelf_play_counts()
    records = [
        {**record.to_dict(), "plays": played.get(record.key)}
        for record in shelf_file.load()
    ]
    records.sort(key=lambda r: ((r["artist"] or r["album"]).lower(), r["album"].lower()))
    return {
        "text": shelf_file.text(),
        "records": records,
        "path": str(shelf_file.path),
    }


@router.get("/music/shelf")
async def music_shelf(request: Request) -> JSONResponse:
    """The records you own, with play counts, plus the editable text form."""
    return JSONResponse(await _shelf_payload(_music(request)))


@router.put("/music/shelf")
async def music_shelf_save(request: Request, body: TextBody) -> JSONResponse:
    """Replace the whole shelf from the line format (the bulk-paste path).

    History re-groups on the next read, retroactively.
    """
    music = _music(request)
    try:
        await _shelf(request).save_text(body.text)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not write: {exc}") from exc
    return JSONResponse(await _shelf_payload(music))


@router.post("/music/shelf/records")
async def music_shelf_add(request: Request, body: ShelfAddBody) -> JSONResponse:
    """Add a record, pulling its sleeve and track list before it lands.

    Slow by web standards -- it is two rate-limited catalogue calls plus an
    image -- which is why the UI shows it working.
    """
    music = _music(request)
    album = body.album.strip()
    if not album:
        raise HTTPException(status_code=400, detail="An album title is required")
    try:
        record = await _shelf(request).add(
            album,
            (body.artist or "").strip() or None,
            aliases=tuple(a for a in (body.aliases or []) if a.strip()),
            release_group_id=body.release_group_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(
        {"record": record.to_dict(), "shelf": await _shelf_payload(music)}
    )


@router.patch("/music/shelf/records/{key}")
async def music_shelf_update(
    request: Request, key: str, body: ShelfEditBody
) -> JSONResponse:
    """Edit a record's names or aliases, or re-read it from the catalogue."""
    music = _music(request)
    try:
        record = await _shelf(request).update(
            key,
            album=body.album,
            artist=body.artist,
            aliases=None if body.aliases is None else tuple(body.aliases),
            release_group_id=body.release_group_id,
            refresh=bool(body.refresh),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="No such record") from exc
    return JSONResponse(
        {"record": record.to_dict(), "shelf": await _shelf_payload(music)}
    )


@router.delete("/music/shelf/records/{key}")
async def music_shelf_remove(request: Request, key: str) -> JSONResponse:
    """Take a record off the shelf. Its plays stay, regrouped without it."""
    music = _music(request)
    try:
        await _shelf(request).remove(key)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="No such record") from exc
    return JSONResponse({"shelf": await _shelf_payload(music)})


@router.get("/music/catalogue/search")
async def music_catalogue_search(
    request: Request,
    q: str = Query(default="", max_length=200),
    artist: str = Query(default="", max_length=200),
) -> JSONResponse:
    """Search MusicBrainz for a record to add."""
    if not q.strip():
        return JSONResponse({"results": []})
    http = request.app.state.ctx.http
    found = await catalogue.search(http, q.strip(), artist.strip() or None)
    return JSONResponse({"results": [candidate.to_dict() for candidate in found]})


@router.get("/music/catalogue/cover/{release_group_id}.jpg")
async def music_catalogue_cover(request: Request, release_group_id: str) -> Response:
    """Thumbnail for a search result, straight from the Cover Art Archive.

    Cached hard: a release group's sleeve is as fixed as anything on the web,
    and this is only ever requested a dozen at a time while somebody types.
    """
    http = request.app.state.ctx.http
    data = await catalogue.cover(http, release_group_id, catalogue.THUMB_PX)
    if not data:
        raise HTTPException(status_code=404, detail="No sleeve for that release")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@router.get("/music/records")
async def music_records(request: Request) -> JSONResponse:
    """All-time odometer and personal bests, independent of the range filter."""
    music = _music(request)
    return JSONResponse(await music.records())


@router.get("/music/cover/{cover_id}.jpg")
async def music_cover(request: Request, cover_id: str) -> Response:
    """Cached album art. 404 while a cover is still unresolved."""
    music = _music(request)
    data = await music.cover_bytes(cover_id)
    if data is None:
        raise HTTPException(status_code=404, detail="No cover for that album")
    return Response(
        content=data,
        media_type="image/jpeg",
        # Covers are immutable per album id, so let the browser keep them.
        headers={"Cache-Control": "public, max-age=86400"},
    )


# --------------------------------------------------------------------------- #
# Favorites
# --------------------------------------------------------------------------- #
@router.get("/devices/{device_id}/favorites")
async def list_favorites(request: Request, device_id: str) -> JSONResponse:
    services = _services(request, device_id)
    return JSONResponse({"favorites": await services.list_favorites()})


@router.get("/devices/{device_id}/favorites/{image_id}.png")
async def favorite_image(
    request: Request, device_id: str, image_id: str
) -> Response:
    services = _services(request, device_id)
    data = await services.get_favorite_bytes(image_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Unknown favorite")
    return Response(content=data, media_type="image/png")


@router.post("/devices/{device_id}/favorite")
async def add_favorite(
    request: Request, device_id: str, body: ImageIdBody
) -> JSONResponse:
    services = _services(request, device_id)
    ok = await services.add_favorite(body.image_id)
    if not ok:
        raise HTTPException(
            status_code=404, detail="No favoritable image for that id"
        )
    return JSONResponse({"ok": True})


@router.post("/devices/{device_id}/unfavorite")
async def remove_favorite(
    request: Request, device_id: str, body: ImageIdBody
) -> JSONResponse:
    services = _services(request, device_id)
    removed = await services.remove_favorite(body.image_id)
    return JSONResponse({"ok": removed})


# --------------------------------------------------------------------------- #
# Control endpoints
# --------------------------------------------------------------------------- #
@router.post("/devices/{device_id}/mode")
async def set_mode(request: Request, device_id: str, body: ModeBody) -> JSONResponse:
    services = _services(request, device_id)
    known, item_id = await services.select_mode(body.name)
    if not known:
        raise HTTPException(status_code=400, detail=f"Unknown mode: {body.name}")
    return JSONResponse({"ok": True, "queued_item_id": item_id})


@router.post("/devices/{device_id}/interval")
async def set_interval(
    request: Request, device_id: str, body: IntervalBody
) -> JSONResponse:
    services = _services(request, device_id)
    await services.set_interval(body.minutes)
    return JSONResponse({"ok": True})


@router.post("/devices/{device_id}/night")
async def set_night(request: Request, device_id: str, body: ToggleBody) -> JSONResponse:
    services = _services(request, device_id)
    await services.set_night_mode(body.enabled)
    return JSONResponse({"ok": True})


@router.post("/devices/{device_id}/overlay")
async def set_overlay(
    request: Request, device_id: str, body: ToggleBody
) -> JSONResponse:
    services = _services(request, device_id)
    await services.set_overlay(body.enabled)
    return JSONResponse({"ok": True})


@router.post("/devices/{device_id}/collage")
async def set_collage(
    request: Request, device_id: str, body: ToggleBody
) -> JSONResponse:
    services = _services(request, device_id)
    await services.set_collage(body.enabled)
    return JSONResponse({"ok": True})


@router.post("/devices/{device_id}/collage_count")
async def set_collage_count(
    request: Request, device_id: str, body: CountBody
) -> JSONResponse:
    services = _services(request, device_id)
    snapped = await services.set_collage_count(body.count)
    return JSONResponse({"ok": True, "collage_count": snapped})


@router.post("/devices/{device_id}/next")
async def next_item(request: Request, device_id: str) -> JSONResponse:
    services = _services(request, device_id)
    item_id = await services.generate_for_active_mode(force=True)
    return JSONResponse({"ok": True, "queued_item_id": item_id})


@router.post("/devices/{device_id}/skip")
async def skip_item(request: Request, device_id: str) -> JSONResponse:
    services = _services(request, device_id)
    result = await services.skip_next()
    return JSONResponse({"ok": result["skipped"] or result["regenerated"], **result})


@router.post("/devices/{device_id}/clear")
async def clear_queue(request: Request, device_id: str) -> JSONResponse:
    services = _services(request, device_id)
    cleared = await services.clear_queue()
    return JSONResponse({"ok": True, "cleared": cleared})


@router.post("/devices/{device_id}/text")
async def send_text(request: Request, device_id: str, body: TextBody) -> JSONResponse:
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="Text is empty")
    services = _services(request, device_id)
    item_id = await services.enqueue_user_text(body.text)
    return JSONResponse({"ok": True, "queued_item_id": item_id})


@router.post("/devices/{device_id}/qr")
async def send_qr(request: Request, device_id: str, body: QrBody) -> JSONResponse:
    if not body.payload.strip():
        raise HTTPException(status_code=400, detail="Payload is empty")
    services = _services(request, device_id)
    item_id = await services.enqueue_qr(body.payload)
    return JSONResponse({"ok": True, "queued_item_id": item_id})


@router.post("/devices/{device_id}/image")
async def send_images(
    request: Request,
    device_id: str,
    files: list[UploadFile] = File(...),
) -> JSONResponse:
    """Upload one or more images.

    Mirrors the Telegram album behavior: a single image is shown on its own; a
    batch becomes a face-aware collage when collage mode is on, otherwise an
    image carousel.
    """
    services = _services(request, device_id)
    blobs: list[bytes] = []
    for upload in files[:PHOTO_COLLAGE_MAX]:
        data = await upload.read()
        if data:
            blobs.append(data)
    if not blobs:
        raise HTTPException(status_code=400, detail="No image data received")

    cfg = await services.get_device_settings()
    if len(blobs) == 1:
        item_id, _ = await services.enqueue_user_image(blobs[0])
        return JSONResponse({"ok": True, "kind": "image", "queued_item_id": item_id})

    if cfg.collage_enabled:
        item_id = await services.enqueue_user_collage(blobs)
        return JSONResponse({"ok": True, "kind": "collage", "queued_item_id": item_id})

    # Multiple images, collage off -> group them into one image carousel.
    group = f"web-{uuid.uuid4().hex[:8]}"
    last_id: int | None = None
    for data in blobs:
        last_id, _ = await services.enqueue_user_image(data, media_group_id=group)
    return JSONResponse({"ok": True, "kind": "carousel", "queued_item_id": last_id})
