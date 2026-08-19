"""Registry of available content modes.

Adding a future mode (weather, calendar, now_playing, ...) is just a matter of
implementing :class:`~app.modes.base.Mode` and registering it here.
"""

from __future__ import annotations

from .artist import CaravaggioMode, KlimtMode, MonetMode, VanGoghMode
from .base import Mode
from .favorites import FavoritesMode
from .image import ImageMode
from .nasa import (
    ApodMode,
    NasaApolloMode,
    NasaEarthMode,
    NasaHubbleMode,
    NasaLaunchMode,
    NasaWebbMode,
)
from .now_playing import NowPlayingMode
from .placeholder_unknown import PlaceholderUnknownMode
from .plain_text import PlainTextMode
from .qr_code import QrCodeMode
from .random_friends_quote import RandomFriendsQuoteMode
from .random_office_quote import RandomOfficeQuoteMode
from .random_scrubs_quote import RandomScrubsQuoteMode
from .random_xkcd import RandomXkcdMode
from .turntable import TurntableMode
from .weather import WeatherMode

_MODE_CLASSES: dict[str, type[Mode]] = {
    PlainTextMode.name: PlainTextMode,
    ImageMode.name: ImageMode,
    QrCodeMode.name: QrCodeMode,
    WeatherMode.name: WeatherMode,
    NowPlayingMode.name: NowPlayingMode,
    TurntableMode.name: TurntableMode,
    RandomFriendsQuoteMode.name: RandomFriendsQuoteMode,
    RandomOfficeQuoteMode.name: RandomOfficeQuoteMode,
    RandomScrubsQuoteMode.name: RandomScrubsQuoteMode,
    RandomXkcdMode.name: RandomXkcdMode,
    VanGoghMode.name: VanGoghMode,
    MonetMode.name: MonetMode,
    CaravaggioMode.name: CaravaggioMode,
    KlimtMode.name: KlimtMode,
    NasaHubbleMode.name: NasaHubbleMode,
    NasaWebbMode.name: NasaWebbMode,
    NasaApolloMode.name: NasaApolloMode,
    NasaEarthMode.name: NasaEarthMode,
    NasaLaunchMode.name: NasaLaunchMode,
    ApodMode.name: ApodMode,
    FavoritesMode.name: FavoritesMode,
}

DEFAULT_MODE = PlainTextMode.name

#: Reserved queue-item ``mode_name`` marker for a user-photo collage (an album
#: composed into one mosaic). It is not a selectable mode -- it just tags the
#: enqueued HTML so the worker dithers it as continuous-tone artwork rather than
#: a flat card. Kept here (imported by both services and the worker) to avoid a
#: circular import between them.
PHOTO_COLLAGE_MODE = "photo_collage"


def available_modes() -> list[str]:
    """Names of all registered (selectable) modes."""
    return list(_MODE_CLASSES.keys())


def is_known_mode(name: str) -> bool:
    return name in _MODE_CLASSES


def get_mode(name: str) -> Mode:
    """Return a mode instance, falling back to the placeholder mode."""
    mode_cls = _MODE_CLASSES.get(name)
    if mode_cls is None:
        return PlaceholderUnknownMode(requested=name)
    return mode_cls()
