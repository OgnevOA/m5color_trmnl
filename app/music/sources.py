"""Where recognized tracks come from.

The recording logic is transport-agnostic, so the transport is a small
abstraction: a :class:`TrackSource` yielding ``(track, observed_at)`` events,
where ``track`` is ``None`` for "nothing is spinning".

Two implementations:

* :class:`MqttSource` -- subscribes directly to the shazam2mqtt bridge. This is
  the source of truth (Home Assistant is just another subscriber), it timestamps
  each play the moment it is recognized rather than rounding to a poll tick, and
  it keeps recording through a Home Assistant restart.
* :class:`HaPollSource` -- polls the Home Assistant sensor on an interval. Used
  automatically when no broker is configured, so the feature works with no extra
  setup.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import AsyncIterator, Optional

import httpx

from .. import home_assistant
from ..config import Settings
from ..home_assistant import TurntableTrack

logger = logging.getLogger(__name__)

try:  # Optional: deployments that have not rebuilt yet fall back to polling.
    import aiomqtt

    _HAS_AIOMQTT = True
except ImportError:  # pragma: no cover - depends on the install
    aiomqtt = None  # type: ignore[assignment]
    _HAS_AIOMQTT = False

#: ``(track_or_None, observed_at)``.
TrackEvent = tuple[Optional[TurntableTrack], datetime]

_RECONNECT_INITIAL_SECONDS = 1.0
_RECONNECT_MAX_SECONDS = 60.0


class TrackSource:
    """A stream of turntable recognitions."""

    name = "source"

    def events(self) -> AsyncIterator[TrackEvent]:
        raise NotImplementedError


class MqttSource(TrackSource):
    """Recognitions straight from the shazam2mqtt bridge.

    The bridge fans each recognition out over several topics; we need two of
    them. ``<base>/now_playing/attributes`` carries the whole match as JSON
    (title / artist / confidence / artwork_url / genres plus a nested
    ``metadata`` dict with Album / Label / Released) -- the very same structure
    Home Assistant exposes as sensor attributes, so both transports share one
    parser. ``<base>/status_text`` is the "is a record actually spinning"
    signal, since the bridge keeps republishing the last match after a side
    ends.

    Note the bridge publishes **without** the retain flag, so a fresh connection
    sees nothing until the next recognition (a few minutes at most). Recovering
    the in-progress play across a restart therefore comes from the database, not
    from the broker.
    """

    name = "mqtt"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        #: Latest value of the status topic. Starts True so a recognition that
        #: arrives before any status message is still recorded -- the bridge
        #: publishes attributes *before* status within a cycle.
        self._playing = True
        #: Signature of the last recognition we passed on, used to tell a fresh
        #: match apart from a republish of the one that just ended.
        self._last_signature: Optional[str] = None

    async def events(self) -> AsyncIterator[TrackEvent]:
        if not _HAS_AIOMQTT:  # pragma: no cover - depends on the install
            raise RuntimeError("aiomqtt is not installed")

        cfg = self._settings
        delay = _RECONNECT_INITIAL_SECONDS
        while True:
            try:
                async with aiomqtt.Client(
                    hostname=cfg.mqtt_host,
                    port=cfg.mqtt_port,
                    username=cfg.mqtt_username or None,
                    password=cfg.mqtt_password or None,
                    tls_params=aiomqtt.TLSParameters() if cfg.mqtt_tls else None,
                    identifier=f"m5color-trmnl-{cfg.device_id}",
                ) as client:
                    await client.subscribe(cfg.mqtt_topic)
                    if cfg.mqtt_status_topic:
                        await client.subscribe(cfg.mqtt_status_topic)
                    logger.info(
                        "Listening history: subscribed to %s on %s:%d",
                        cfg.mqtt_topic,
                        cfg.mqtt_host,
                        cfg.mqtt_port,
                    )
                    delay = _RECONNECT_INITIAL_SECONDS  # connected: reset backoff

                    async for message in client.messages:
                        event = self._handle(message)
                        if event is not None:
                            yield event
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Listening history: MQTT connection lost (%s); retrying in %.0fs",
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RECONNECT_MAX_SECONDS)

    def _handle(self, message) -> Optional[TrackEvent]:
        """Turn one broker message into an event, or ``None`` to ignore it."""
        topic = str(message.topic)
        try:
            payload = message.payload.decode("utf-8", "replace").strip()
        except Exception:
            return None

        now = datetime.now(timezone.utc)

        if topic == self._settings.mqtt_status_topic:
            playing = payload.lower() == "playing"
            if playing == self._playing:
                return None
            self._playing = playing
            # Stopping is worth reporting so the dashboard's live card clears;
            # starting carries no track yet, so wait for the attributes message.
            return None if playing else (None, now)

        if topic != self._settings.mqtt_topic:
            return None

        try:
            attrs = json.loads(payload)
        except json.JSONDecodeError:
            logger.warning("Listening history: unparseable payload on %s", topic)
            return None
        if not isinstance(attrs, dict):
            return None

        track = home_assistant.track_from_attributes(
            attrs, min_confidence=self._settings.turntable_min_confidence
        )
        if track is None:
            return None

        # The status flag cannot simply gate this: within one cycle the bridge
        # publishes the attributes *before* the status, so a still-latched
        # "stopped" from the previous side would swallow the first recognition
        # of the next record. Instead, while stopped, accept anything that is
        # not a rerun of the match that just ended -- a genuinely new match
        # means a record is on again, whatever the older status said.
        if not self._playing:
            if track.signature == self._last_signature:
                return None
            self._playing = True

        self._last_signature = track.signature
        return track, now


class HaPollSource(TrackSource):
    """Recognitions polled from the Home Assistant sensor."""

    name = "home-assistant"

    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self._settings = settings
        self._http = http

    async def events(self) -> AsyncIterator[TrackEvent]:
        interval = max(self._settings.music_poll_seconds, 5)
        logger.info(
            "Listening history: polling %s every %ds",
            self._settings.turntable_entity,
            interval,
        )
        while True:
            try:
                track = await home_assistant.turntable_now_playing(
                    self._http, self._settings
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Listening history: poll failed (%s)", exc)
                track = None
            yield track, datetime.now(timezone.utc)
            await asyncio.sleep(interval)


def build_source(
    settings: Settings, http: httpx.AsyncClient
) -> Optional[TrackSource]:
    """Pick the ingest transport, preferring the broker over Home Assistant."""
    if settings.mqtt_configured:
        if _HAS_AIOMQTT:
            return MqttSource(settings)
        logger.warning(
            "MQTT_HOST is set but aiomqtt is not installed; "
            "falling back to Home Assistant polling"
        )
    if settings.turntable_configured:
        return HaPollSource(settings, http)
    return None
