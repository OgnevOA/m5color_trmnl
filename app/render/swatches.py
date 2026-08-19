"""The colours an image is mostly made of, for the Now Playing swatch strip.

Reading a palette off a film still is easy to do badly. Quantize an image and
take the five biggest buckets and a warm-lit scene hands back five browns a
shade apart, which tells you nothing you could not see. What makes the strip
worth printing is the thinning pass: walk the buckets by how much of the frame
they cover and keep one only when it is far enough from everything kept so far.

Sampling matches what ends up on screen -- the same square centre-crop the card
applies -- so the strip describes the visible image rather than the parts cropped
away.
"""

from __future__ import annotations

import io
import logging
import math
from typing import Optional

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

#: Colour is a low-frequency property, so a small sample is as good as the
#: original and far cheaper to quantize.
_SAMPLE_PX = 200

#: Quantize to more buckets than the strip needs. The thinning pass below drops
#: most of them, and it can only choose from what it is given.
_QUANTIZE_COLORS = 24

#: How far apart two colours must be to both earn a chip, in the redmean metric
#: below (which tops out around 800).
#:
#: Calibrated against the panel rather than by eye, since the question is not
#: whether two colours differ but whether they still differ once error-diffused
#: into six inks. Dithering chip-sized blocks and comparing the ink mixes: a
#: pair 12 apart comes out 4% different, which is the same chip twice, while a
#: pair 85 apart comes out 40% different, which is plainly two colours. This
#: sits between, nearer the low end -- printing a colour that turns out to be a
#: near-duplicate is a worse outcome than printing four chips instead of five.
_MIN_SEPARATION = 72

#: Chips on the card.
_WANTED = 5


def _redmean(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    """Approximate perceptual distance between two RGB colours.

    Plain Euclidean RGB rates greens far apart and blues close together, which
    would let five near-identical greens through while merging distinct blues.
    This weighting tracks human vision closely enough for the job without
    dragging in a colour-management dependency.
    """
    r_mean = (a[0] + b[0]) / 2
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return math.sqrt(
        (2 + r_mean / 256) * dr * dr
        + 4 * dg * dg
        + (2 + (255 - r_mean) / 256) * db * db
    )


def _sample(data: bytes) -> Optional[Image.Image]:
    """The displayed square crop, small, as RGB -- or ``None`` if undecodable."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            # ImageOps.fit is cover + centre crop: the same framing the card's
            # `object-fit: cover` applies, so the sample is what is on screen.
            return ImageOps.fit(
                img, (_SAMPLE_PX, _SAMPLE_PX), method=Image.LANCZOS
            )
    except Exception as exc:
        logger.warning("swatches: could not read image: %s", exc)
        return None


def dominant_colors(data: bytes, count: int = _WANTED) -> list[str]:
    """The ``count`` most present, visibly distinct colours, as ``#rrggbb``.

    Ordered by how much of the image each covers. Returns fewer than asked --
    possibly none -- when the image has no more distinct colours to give, which
    is the honest answer for a near-monochrome frame; the card then draws a
    shorter strip rather than padding it with repeats.
    """
    sample = _sample(data)
    if sample is None:
        return []

    try:
        quantized = sample.quantize(
            colors=_QUANTIZE_COLORS, method=Image.Quantize.MEDIANCUT
        )
        palette = quantized.getpalette() or []
        counts = quantized.getcolors() or []
    except Exception as exc:
        logger.warning("swatches: quantize failed: %s", exc)
        return []

    kept: list[tuple[int, int, int]] = []
    for _pixels, index in sorted(counts, key=lambda item: item[0], reverse=True):
        rgb = tuple(palette[index * 3 : index * 3 + 3])
        if len(rgb) != 3:
            continue
        if any(_redmean(rgb, other) < _MIN_SEPARATION for other in kept):
            continue
        kept.append(rgb)
        if len(kept) >= count:
            break

    return ["#%02x%02x%02x" % rgb for rgb in kept]
