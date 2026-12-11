"""Ink test pattern for photographing next to a ColorChecker.

    python tmp/calibration/make_pattern.py      # from the repository root

Writes pattern_m5.png and pattern_e1004.png beside this file. Every pixel is a
pure primary (255,0,0 and so on), which the image pipeline maps straight to that
ink whatever the ink table says, so the pattern outlives a recalibration. The
layout (CELLS, cell_box) is what the analysis reads back.

A 6x6 grid fills a square at the top; the strip left below it is blank so the
card can lie on the screen. The corner cells are ArUco markers, for finding and
squaring up the panel in a photo. Solid inks appear twice, mirrored through the
centre, so averaging the two cancels a left-to-right or top-to-bottom falloff in
the light. Panel white is everywhere else.
"""

import io
import sys
from pathlib import Path

import cv2
import epaper_dithering as epd
import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from app.render import e1004, image_ops  # noqa: E402

PURE = epd.ColorScheme.BWGBRY.palette.colors
INK = {"K": "black", "W": "white", "R": "red", "Y": "yellow", "G": "green", "B": "blue"}
INK = {k: PURE[name] for k, name in INK.items()}

#: name -> (size, first ArUco id). Markers run TL, TR, BR, BL.
PANELS = {"m5": ((400, 600), 0), "e1004": ((1200, 1600), 4)}

#: "R" solid ink; "R50" that % ink on white; "R+Y" equal parts; "#rrggbb" a
#: colour as the pipeline currently dithers it (two of the card's patches,
#: light skin and blue sky); "M" marker.
CELLS = [
    "M     R     Y     G       B       M".split(),
    "K     R50   Y50   G50     B50     K50".split(),
    "K88   R25   Y25   G25     B25     K25".split(),
    "K75   R+Y   Y+G   G+B     B+R     K12".split(),
    "K62   R+G   Y+B   #c39582 #5d7b9d K".split(),
    "M     B     G     Y       R       M".split(),
]
GRID = 6
MARKER_CORNERS = [(0, 0), (0, 5), (5, 5), (5, 0)]


def cell_box(width: int, row: int, col: int) -> tuple[int, int, int, int]:
    """Pixel box (x0, y0, x1, y1) of one cell."""
    gap = width // 50
    cell = (width - (GRID + 1) * gap) // GRID
    edge = (width - GRID * cell - (GRID - 1) * gap) // 2
    x, y = edge + col * (cell + gap), edge + row * (cell + gap)
    return x, y, x + cell, y + cell


def mix(size, ink, other, percent):
    """``percent`` of one ink error-diffused into another, dot for dot."""
    dots = np.asarray(Image.new("L", size, round(255 * percent / 100)).convert("1"))
    return np.where(dots[..., None], INK[ink], INK[other]).astype(np.uint8)


def rendered(panel, spec, size):
    """A flat colour as the panel's own pipeline renders it, in pure primaries."""
    png = io.BytesIO()
    Image.new("RGB", PANELS[panel][0], spec).save(png, "PNG")
    if panel == "m5":
        out = image_ops.dither_to_device_png(png.getvalue())
        inks = image_ops.DEVICE_PALETTE
    else:
        out = e1004.frame_to_png(e1004.render_e1004_frame(png.getvalue()))
        inks = {name: rgb for name, (rgb, _) in e1004._PALETTE.items()}
    dots = np.asarray(Image.open(io.BytesIO(out)).convert("RGB"))[: size[1], : size[0]]
    art = np.zeros_like(dots)
    for name, rgb in inks.items():
        art[(dots == rgb).all(-1)] = PURE[name]
    return art


def patch(panel, spec, size):
    if spec.startswith("#"):
        return rendered(panel, spec, size)
    if "+" in spec:
        return mix(size, *spec.split("+"), 50)
    return mix(size, spec[0], "W", int(spec[1:] or 100))


def marker(marker_id, cell):
    """A 4x4 ArUco marker (6 modules a side) centred in a white cell."""
    side = cell * 5 // 6 // 6 * 6
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    art = cv2.aruco.generateImageMarker(dictionary, marker_id, side)
    out = np.full((cell, cell, 3), 255, np.uint8)
    at = (cell - side) // 2
    out[at : at + side, at : at + side] = art[..., None]
    return out


def make(panel):
    (width, height), first_id = PANELS[panel]
    frame = np.full((height, width, 3), 255, np.uint8)
    for row, specs in enumerate(CELLS):
        for col, spec in enumerate(specs):
            x0, y0, x1, y1 = cell_box(width, row, col)
            if spec == "M":
                art = marker(first_id + MARKER_CORNERS.index((row, col)), x1 - x0)
            else:
                art = patch(panel, spec, (x1 - x0, y1 - y0))
            frame[y0:y1, x0:x1] = art
    return Image.fromarray(frame)


if __name__ == "__main__":
    for panel in PANELS:
        make(panel).save(HERE / f"pattern_{panel}.png", optimize=True)
        print(HERE / f"pattern_{panel}.png")
