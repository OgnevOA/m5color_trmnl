"""reTerminal E1004 (13.3" Spectra-6, T133A01 dual-chip) frame packer.

Server-side pipeline that turns an arbitrary image into the exact 4-bit-per-
pixel, GxEPD2-encoded full-frame buffer the device pushes straight into the
panel framebuffer via ``GxEPD2_T133A01_1200x1600::writeNative()``. The device
does NO dithering and NO image decoding -- it just copies these bytes into
PSRAM and triggers a refresh. All the (gamma-aware, error-diffusion) work
happens here, exactly like the M5 path in :mod:`app.render.image_ops`, just
emitting a packed nibble buffer instead of a PNG.

Wire format (matches the vendored driver's ``_frame_buf`` layout 1:1):
  * 1200 x 1600, row-major, 2 pixels per byte -> 600 bytes/row, 960000 total.
  * High nibble = even x (left pixel), low nibble = odd x (right pixel).
  * Each nibble is a GxEPD2 ``color7`` index, which the driver's
    ``_convert_to_native()`` maps to the panel's native ink code:
        0=Black 1=White 2=Green 3=Blue 4=Red 5=Yellow
    (Spectra 6 has no orange; index 6 is unused here.)
"""

from __future__ import annotations

import io

import epaper_dithering as epd
import numpy as np
from PIL import Image, ImageFilter, ImageOps

from .image_ops import _flatten_alpha, auto_orient

E1004_WIDTH = 1200
E1004_HEIGHT = 1600
E1004_SIZE = (E1004_WIDTH, E1004_HEIGHT)

#: Size of the packed full-frame buffer the device expects (960000 bytes).
FRAME_BYTES = E1004_WIDTH * E1004_HEIGHT // 2

# What each ink looks like on this panel, paired with the GxEPD2 color7 index
# that the T133A01 driver expects in its 4bpp framebuffer. Measured from a photo
# of the panel beside a ColorChecker, relative to the panel's own white and black
# (which is why those two stay at 255 and 0). Blue matters most: the generic
# Spectra-6 table has it as violet, and the green added to cancel violet that
# isn't there turned every gray teal.
#   name -> (RGB, GxEPD2 color7 index)
_PALETTE: dict[str, tuple[tuple[int, int, int], int]] = {
    "black": ((0, 0, 0), 0),
    "white": ((255, 255, 255), 1),
    "green": ((45, 145, 86), 2),
    "blue": ((0, 95, 212), 3),
    "red": ((200, 0, 0), 4),
    "yellow": ((255, 250, 0), 5),
}

#: How this panel blends neighbouring dots, measured off the same photo: half
#: black, half white gives about a third of white's light. The ditherer averages
#: sRGB codes, so it counts on a fifth and prints everything too light. Handing
#: it light ** (1 / _DOT_BLEND) instead makes its averages match the panel.
#: Lower prints darker; 2.2 is about the same as no correction.
_DOT_BLEND = 1.5


def _to_blend(code: int) -> int:
    """An sRGB code (0-255) re-expressed in the space the panel blends dots in."""
    c = code / 255
    light = c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    return round(255 * light ** (1 / _DOT_BLEND))


def _from_blend(code: int) -> int:
    """Inverse of :func:`_to_blend`."""
    light = (code / 255) ** _DOT_BLEND
    c = light * 12.92 if light <= 0.0031308 else 1.055 * light ** (1 / 2.4) - 0.055
    return round(255 * c)


_TO_BLEND = [_to_blend(code) for code in range(256)]
_FROM_BLEND = [_from_blend(code) for code in range(256)]

# The ditherer maps pure primaries (255,0,0 and so on) to inks by position, so
# the colors have to follow the scheme's own order or those inks get swapped.
_COLOR_PALETTE = epd.ColorPalette(
    colors={
        name: tuple(_TO_BLEND[c] for c in _PALETTE[name][0])
        for name in epd.ColorScheme.BWGBRY.palette.colors
    },
    accent="red",
    scheme=epd.ColorScheme.BWGBRY,
)

#: GxEPD2 color7 nibble index -> RGB, for decoding a packed frame back to an
#: image. Unmapped nibbles fall back to white.
_INDEX_TO_RGB = {idx: rgb for _name, (rgb, idx) in _PALETTE.items()}


def _fit_cover(
    img: Image.Image, background: tuple[int, int, int] = (255, 255, 255)
) -> Image.Image:
    """Center-crop/scale to exactly 1200x1600, flattening any alpha first."""
    img = _flatten_alpha(img, background)
    img = img.convert("RGB")
    return ImageOps.fit(img, E1004_SIZE, method=Image.LANCZOS)


def _gxepd2_lut(p_img: Image.Image) -> np.ndarray:
    """Map each P-mode palette index in ``p_img`` to a GxEPD2 color7 nibble.

    The dithered image only ever uses our six palette colors, so we match each
    palette entry by its exact RGB value. Anything unexpected falls back to
    white (1), which is the panel's safe "no ink" state.
    """
    palette = p_img.getpalette() or []
    rgb_to_idx = {
        rgb: _PALETTE[name][1] for name, rgb in _COLOR_PALETTE.colors.items()
    }
    lut = np.ones(256, dtype=np.uint8)  # default -> white
    for i in range(min(256, len(palette) // 3)):
        rgb = (palette[i * 3], palette[i * 3 + 1], palette[i * 3 + 2])
        if rgb in rgb_to_idx:
            lut[i] = rgb_to_idx[rgb]
    return lut


def pack_p_image(p_img: Image.Image) -> bytes:
    """Pack a dithered P-mode 1200x1600 image into the device's 4bpp frame."""
    if p_img.mode != "P":
        raise ValueError(f"expected a P-mode image, got {p_img.mode!r}")
    if p_img.size != E1004_SIZE:
        raise ValueError(f"expected {E1004_SIZE}, got {p_img.size}")

    indices = np.asarray(p_img, dtype=np.uint8)  # (H, W) palette indices
    nibbles = _gxepd2_lut(p_img)[indices]  # (H, W) GxEPD2 color7 codes 0..5

    hi = nibbles[:, 0::2]  # even x -> high nibble
    lo = nibbles[:, 1::2]  # odd  x -> low nibble
    packed = ((hi << 4) | lo).astype(np.uint8)  # (H, W/2)
    data = packed.tobytes()
    assert len(data) == FRAME_BYTES, f"{len(data)} != {FRAME_BYTES}"
    return data


def _unpack(frame: bytes) -> Image.Image:
    """Reverse :func:`pack_p_image`: a 1200x1600 RGB image, one pixel per dot."""
    if len(frame) != FRAME_BYTES:
        raise ValueError(f"expected {FRAME_BYTES} bytes, got {len(frame)}")

    packed = np.frombuffer(frame, dtype=np.uint8).reshape(
        E1004_HEIGHT, E1004_WIDTH // 2
    )
    nibbles = np.empty((E1004_HEIGHT, E1004_WIDTH), dtype=np.uint8)
    nibbles[:, 0::2] = packed >> 4   # even x -> high nibble
    nibbles[:, 1::2] = packed & 0x0F  # odd  x -> low nibble

    lut = np.full((16, 3), 255, dtype=np.uint8)  # default -> white
    for idx, rgb in _INDEX_TO_RGB.items():
        lut[idx] = rgb
    return Image.fromarray(lut[nibbles])  # (H, W, 3)


def frame_to_png(frame: bytes) -> bytes:
    """Decode a packed E1004 frame buffer back into a PNG, dot for dot."""
    buf = io.BytesIO()
    _unpack(frame).save(buf, format="PNG")
    return buf.getvalue()


def preview_png(frame: bytes) -> bytes:
    """A packed frame as it looks on the wall, for the web and Telegram previews.

    Shrinking the raw dots would average their sRGB codes and come out darker
    than the panel, so they are blended the panel's way first.
    """
    dots = _unpack(frame).point(_TO_BLEND * 3)
    seen = dots.filter(ImageFilter.GaussianBlur(2)).reduce(2).point(_FROM_BLEND * 3)
    buf = io.BytesIO()
    seen.save(buf, format="PNG")
    return buf.getvalue()


def render_e1004_frame(
    data: bytes,
    *,
    background: tuple[int, int, int] = (255, 255, 255),
    auto_rotate: bool = True,
    mode: epd.DitherMode = epd.DitherMode.FLOYD_STEINBERG,
) -> bytes:
    """Full pipeline: raw image bytes -> 960000-byte E1004 frame buffer.

    Runs one error-diffusion pass to the panel's measured inks, corrected for
    how its dots blend, then packs to the driver's GxEPD2 4bpp nibble layout.
    """
    img = Image.open(io.BytesIO(data))
    img = auto_orient(img, auto_rotate=auto_rotate)  # E1004 is portrait, like M5
    fitted = _fit_cover(img, background)
    dithered = epd.dither_image(
        fitted.point(_TO_BLEND * 3), _COLOR_PALETTE, mode=mode, serpentine=True
    )
    return pack_p_image(dithered)
