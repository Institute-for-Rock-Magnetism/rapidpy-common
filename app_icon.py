"""Shared pure-QtGui application icon generator for RapidPy.

Builds crisp, optically centred rounded-gradient tile icons (1024px PNG and
multi-size PNG-in-ICO) from either a raster glyph image or a vector drawing
callback, with larger relative fill and thickened strokes at small icon sizes
(<= 32 px).
"""

from __future__ import annotations

import platform
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from PySide6 import QtCore, QtGui

PNG_SIZE = 1024
ICO_SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)
DEFAULT_CORNER_RADIUS_RATIO = 0.25
DEFAULT_FILL_RATIO = 0.78
DEFAULT_SMALL_FILL_RATIO = 0.84
SMALL_ICON_THRESHOLD = 32

GlyphDrawer = Callable[[QtGui.QPainter, float, float], None]


@dataclass(frozen=True)
class TileStyle:
    """Background rounded-tile appearance for an application icon."""

    start_color: str
    end_color: str | None = None
    corner_radius_ratio: float = DEFAULT_CORNER_RADIUS_RATIO
    border_color: str | None = None
    border_opacity: float = 0.14
    border_width_ratio: float = 0.0


def stroke_scale_for_size(size: int) -> float:
    """Return a stroke-width multiplier that keeps small icons crisp."""
    if size <= 16:
        return 1.50
    if size <= 24:
        return 1.32
    if size <= 32:
        return 1.20
    return 1.0


def fill_ratio_for_size(
    size: int,
    fill_ratio: float = DEFAULT_FILL_RATIO,
    small_fill_ratio: float = DEFAULT_SMALL_FILL_RATIO,
) -> float:
    """Return the glyph bounding-box fill ratio for a given output icon size."""
    if size <= SMALL_ICON_THRESHOLD:
        return small_fill_ratio
    return fill_ratio


def alpha_bounds_and_centroid(
    image: QtGui.QImage,
    alpha_threshold: int = 8,
) -> tuple[QtCore.QRect, tuple[float, float]]:
    """Return tight alpha bounding rect and normalized centroid offset ``(dx, dy)``.

    ``dx`` and ``dy`` are measured relative to the bounding-box centre as a
    fraction of bounding-box width and height.
    """
    rgba = image.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
    width = rgba.width()
    height = rgba.height()
    if width <= 0 or height <= 0:
        raise ValueError("Cannot inspect an empty glyph image.")

    stride = rgba.bytesPerLine()
    raw = bytes(rgba.constBits())

    left = width
    top = height
    right = -1
    bottom = -1
    sum_a = 0
    sum_x = 0
    sum_y = 0

    for y in range(height):
        row_start = y * stride
        alphas = raw[row_start + 3 : row_start + width * 4 : 4]
        # Fast-skip fully transparent rows.
        if max(alphas) <= alpha_threshold:
            continue
        if y < top:
            top = y
        bottom = y
        for x, alpha in enumerate(alphas):
            if alpha > alpha_threshold:
                if x < left:
                    left = x
                if x > right:
                    right = x
                sum_a += alpha
                sum_x += x * alpha
                sum_y += y * alpha

    if right < left or bottom < top or sum_a == 0:
        raise RuntimeError("No visible glyph pixels found.")

    bw = right - left + 1
    bh = bottom - top + 1
    cx = sum_x / sum_a
    cy = sum_y / sum_a
    bx = left + (bw - 1) / 2.0
    by = top + (bh - 1) / 2.0
    return QtCore.QRect(left, top, bw, bh), ((cx - bx) / bw, (cy - by) / bh)


def trim_glyph(
    image: QtGui.QImage,
    alpha_threshold: int = 8,
) -> tuple[QtGui.QImage, tuple[float, float]]:
    """Crop transparent padding around the glyph and return ``(cropped, centroid_offset)``."""
    rect, centroid_offset = alpha_bounds_and_centroid(image, alpha_threshold=alpha_threshold)
    cropped = image.convertToFormat(QtGui.QImage.Format.Format_ARGB32).copy(rect)
    return cropped, centroid_offset


def extract_glyph_from_tile_icon(
    icon_image: QtGui.QImage,
    tile: TileStyle,
    *,
    color_tolerance: float = 28.0,
    edge_inset_ratio: float = 0.06,
) -> QtGui.QImage:
    """Extract a foreground glyph by keying out a known diagonal tile gradient."""
    rgba = icon_image.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    c0 = QtGui.QColor(tile.start_color)
    c1 = QtGui.QColor(tile.end_color or tile.start_color)
    r0, g0, b0 = c0.red(), c0.green(), c0.blue()
    r1, g1, b1 = c1.red(), c1.green(), c1.blue()

    inset_x = int(w * edge_inset_ratio)
    inset_y = int(h * edge_inset_ratio)
    out = QtGui.QImage(w, h, QtGui.QImage.Format.Format_ARGB32)
    out.fill(QtCore.Qt.GlobalColor.transparent)

    denom = max(1.0, float((w - 1) + (h - 1)))
    lo = color_tolerance
    hi = color_tolerance * 1.8

    for y in range(inset_y, h - inset_y):
        for x in range(inset_x, w - inset_x):
            px = rgba.pixelColor(x, y)
            if px.alpha() == 0:
                continue
            t = (x + y) / denom
            er = r0 + (r1 - r0) * t
            eg = g0 + (g1 - g0) * t
            eb = b0 + (b1 - b0) * t
            dist = ((px.red() - er) ** 2 + (px.green() - eg) ** 2 + (px.blue() - eb) ** 2) ** 0.5
            if dist <= lo:
                continue
            if dist >= hi:
                out.setPixelColor(x, y, px)
            else:
                frac = (dist - lo) / max(1e-6, hi - lo)
                out.setPixelColor(
                    x,
                    y,
                    QtGui.QColor(px.red(), px.green(), px.blue(), int(round(px.alpha() * frac))),
                )
    return out


def draw_rounded_tile(painter: QtGui.QPainter, size: int, style: TileStyle) -> None:
    """Paint the rounded-square diagonal gradient tile at ``size x size``."""
    rect = QtCore.QRectF(0.0, 0.0, float(size), float(size))
    radius = size * style.corner_radius_ratio
    gradient = QtGui.QLinearGradient(0.0, 0.0, float(size), float(size))
    gradient.setColorAt(0.0, QtGui.QColor(style.start_color))
    gradient.setColorAt(1.0, QtGui.QColor(style.end_color or style.start_color))
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(gradient)
    painter.drawRoundedRect(rect, radius, radius)

    if style.border_color and style.border_width_ratio > 0.0:
        bw = max(1.0, size * style.border_width_ratio)
        inset = bw * 0.5 + max(0.5, size * 0.008)
        border_col = QtGui.QColor(style.border_color)
        border_col.setAlphaF(style.border_opacity)
        pen = QtGui.QPen(border_col, bw)
        painter.setPen(pen)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        inner_r = max(1.0, radius - inset)
        painter.drawRoundedRect(rect.adjusted(inset, inset, -inset, -inset), inner_r, inner_r)


def _smooth_scale(image: QtGui.QImage, target_w: int, target_h: int) -> QtGui.QImage:
    """Progressive halving before final smooth scale to keep 16/32 px icons crisp."""
    current = image
    while current.width() > target_w * 2 and current.height() > target_h * 2:
        current = current.scaled(
            max(1, current.width() // 2),
            max(1, current.height() // 2),
            QtCore.Qt.AspectRatioMode.IgnoreAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation,
        )
    return current.scaled(
        max(1, target_w),
        max(1, target_h),
        QtCore.Qt.AspectRatioMode.IgnoreAspectRatio,
        QtCore.Qt.TransformationMode.SmoothTransformation,
    )


def compose_glyph_on_tile(
    glyph_source: QtGui.QImage,
    size: int,
    tile: TileStyle | None,
    *,
    fill_ratio: float = DEFAULT_FILL_RATIO,
    small_fill_ratio: float = DEFAULT_SMALL_FILL_RATIO,
    optical_strength: float = 0.35,
    optical_offset: tuple[float, float] = (0.0, 0.0),
    alpha_threshold: int = 8,
    pretrimmed: tuple[QtGui.QImage, tuple[float, float]] | None = None,
) -> QtGui.QImage:
    """Trim, scale, optically centre, and composite a glyph onto a ``size x size`` tile."""
    if pretrimmed is not None:
        trimmed, (dx, dy) = pretrimmed
    else:
        trimmed, (dx, dy) = trim_glyph(glyph_source, alpha_threshold=alpha_threshold)

    effective_fill = fill_ratio_for_size(size, fill_ratio=fill_ratio, small_fill_ratio=small_fill_ratio)
    target = size * effective_fill
    scale = target / max(trimmed.width(), trimmed.height())
    gw = max(1, int(round(trimmed.width() * scale)))
    gh = max(1, int(round(trimmed.height() * scale)))
    scaled = _smooth_scale(trimmed, gw, gh)

    # Box-centred base position with optical centroid compensation + manual nudge.
    x = (size - gw) / 2.0 - optical_strength * dx * gw + optical_offset[0] * size
    y = (size - gh) / 2.0 - optical_strength * dy * gh + optical_offset[1] * size

    min_margin = max(0.5, size * 0.04) if tile is not None else 0.0
    max_x = max(min_margin, size - gw - min_margin)
    max_y = max(min_margin, size - gh - min_margin)
    x = min(max(x, min_margin), max_x)
    y = min(max(y, min_margin), max_y)

    canvas = QtGui.QImage(size, size, QtGui.QImage.Format.Format_ARGB32)
    canvas.fill(QtCore.Qt.GlobalColor.transparent)

    painter = QtGui.QPainter(canvas)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)

    if tile is not None:
        draw_rounded_tile(painter, size, tile)

    painter.drawImage(QtCore.QPointF(round(x), round(y)), scaled)
    painter.end()
    return canvas


def render_vector_glyph(
    glyph_drawer: GlyphDrawer,
    *,
    stroke_scale: float = 1.0,
    canvas_size: int = 1024,
) -> QtGui.QImage:
    """Render a vector glyph callback onto a transparent square canvas."""
    image = QtGui.QImage(canvas_size, canvas_size, QtGui.QImage.Format.Format_ARGB32)
    image.fill(QtCore.Qt.GlobalColor.transparent)

    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
    glyph_drawer(painter, float(canvas_size), stroke_scale)
    painter.end()
    return image


def write_ico(images_by_size: dict[int, QtGui.QImage], output_ico: Path) -> None:
    """Write a multi-size Windows ``.ico`` file with PNG-encoded frames."""
    sizes = sorted(images_by_size)
    if not sizes:
        raise ValueError("write_ico requires at least one icon image.")

    header = struct.pack("<HHH", 0, 1, len(sizes))
    entry = struct.Struct("<BBBBHHII")
    offset = len(header) + entry.size * len(sizes)
    directory = bytearray(header)
    payloads = bytearray()

    for size in sizes:
        image = images_by_size[size]
        if image.width() != size or image.height() != size:
            image = _smooth_scale(image, size, size)
        buf = QtCore.QBuffer()
        buf.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buf, "PNG"):
            raise OSError(f"Could not encode {size}x{size} ICO frame as PNG")
        buf.close()
        payload = bytes(buf.data())
        dim = 0 if size >= 256 else size
        directory.extend(entry.pack(dim, dim, 0, 0, 1, 32, len(payload), offset))
        payloads.extend(payload)
        offset += len(payload)

    output_ico.parent.mkdir(parents=True, exist_ok=True)
    output_ico.write_bytes(bytes(directory + payloads))


def generate_icon_files(
    *,
    output_png: Path | None,
    output_ico: Path | None,
    tile: TileStyle | None,
    glyph_path: Path | None = None,
    glyph_image: QtGui.QImage | None = None,
    glyph_drawer: GlyphDrawer | None = None,
    png_size: int = PNG_SIZE,
    ico_sizes: Sequence[int] = ICO_SIZES,
    fill_ratio: float = DEFAULT_FILL_RATIO,
    small_fill_ratio: float = DEFAULT_SMALL_FILL_RATIO,
    optical_strength: float = 0.35,
    optical_offset: tuple[float, float] = (0.0, 0.0),
    alpha_threshold: int = 8,
) -> QtGui.QImage:
    """Generate PNG and multi-size ICO icon files and return the ``png_size`` image."""
    sources = sum(x is not None for x in (glyph_path, glyph_image, glyph_drawer))
    if sources != 1:
        raise ValueError("Provide exactly one of glyph_path, glyph_image, or glyph_drawer.")

    pretrimmed_raster: tuple[QtGui.QImage, tuple[float, float]] | None = None
    if glyph_path is not None:
        loaded = QtGui.QImage(str(glyph_path))
        if loaded.isNull():
            raise FileNotFoundError(f"Missing glyph image: {glyph_path}")
        pretrimmed_raster = trim_glyph(loaded, alpha_threshold=alpha_threshold)
    elif glyph_image is not None:
        if glyph_image.isNull():
            raise ValueError("Provided glyph_image is null.")
        pretrimmed_raster = trim_glyph(glyph_image, alpha_threshold=alpha_threshold)

    vector_cache: dict[float, tuple[QtGui.QImage, tuple[float, float]]] = {}

    def render_at(size: int) -> QtGui.QImage:
        if glyph_drawer is not None:
            ss = stroke_scale_for_size(size)
            if ss not in vector_cache:
                rendered = render_vector_glyph(glyph_drawer, stroke_scale=ss, canvas_size=1024)
                vector_cache[ss] = trim_glyph(rendered, alpha_threshold=alpha_threshold)
            return compose_glyph_on_tile(
                vector_cache[ss][0],
                size,
                tile,
                fill_ratio=fill_ratio,
                small_fill_ratio=small_fill_ratio,
                optical_strength=optical_strength,
                optical_offset=optical_offset,
                alpha_threshold=alpha_threshold,
                pretrimmed=vector_cache[ss],
            )
        assert pretrimmed_raster is not None
        return compose_glyph_on_tile(
            pretrimmed_raster[0],
            size,
            tile,
            fill_ratio=fill_ratio,
            small_fill_ratio=small_fill_ratio,
            optical_strength=optical_strength,
            optical_offset=optical_offset,
            alpha_threshold=alpha_threshold,
            pretrimmed=pretrimmed_raster,
        )

    master = render_at(png_size)
    if output_png is not None:
        output_png.parent.mkdir(parents=True, exist_ok=True)
        if not master.save(str(output_png), "PNG"):
            raise OSError(f"Could not write icon PNG: {output_png}")

    if output_ico is not None:
        frames = {s: render_at(s) for s in ico_sizes}
        write_ico(frames, output_ico)

    return master


def generate_icns(output_png: Path, output_icns: Path, iconset_name: str | None = None) -> bool:
    """Generate a macOS ``.icns`` bundle when running on Darwin with ``sips``/``iconutil``."""
    if platform.system() != "Darwin":
        return False

    iconutil = subprocess.run(["which", "iconutil"], capture_output=True, text=True)
    sips = subprocess.run(["which", "sips"], capture_output=True, text=True)
    if iconutil.returncode != 0 or sips.returncode != 0:
        return False

    name = iconset_name or output_icns.stem
    iconset_dir = output_icns.parent / f"{name}.iconset"
    if iconset_dir.exists():
        shutil.rmtree(iconset_dir)
    iconset_dir.mkdir(parents=True, exist_ok=True)

    for size in (16, 32, 64, 128, 256, 512):
        subprocess.run(
            ["sips", "-z", str(size), str(size), str(output_png), "--out", str(iconset_dir / f"icon_{size}x{size}.png")],
            check=True,
        )
        subprocess.run(
            ["sips", "-z", str(size * 2), str(size * 2), str(output_png), "--out", str(iconset_dir / f"icon_{size}x{size}@2x.png")],
            check=True,
        )

    subprocess.run(["iconutil", "-c", "icns", str(iconset_dir), "-o", str(output_icns)], check=True)
    shutil.rmtree(iconset_dir, ignore_errors=True)
    return output_icns.exists()


def run_icon_cli(
    *,
    output_png: Path | None,
    output_ico: Path | None,
    output_icns: Path | None = None,
    iconset_name: str | None = None,
    tile: TileStyle | None,
    glyph_path: Path | None = None,
    glyph_image: QtGui.QImage | None = None,
    glyph_drawer: GlyphDrawer | None = None,
    png_size: int = PNG_SIZE,
    ico_sizes: Sequence[int] = ICO_SIZES,
    fill_ratio: float = DEFAULT_FILL_RATIO,
    small_fill_ratio: float = DEFAULT_SMALL_FILL_RATIO,
    optical_strength: float = 0.35,
    optical_offset: tuple[float, float] = (0.0, 0.0),
    alpha_threshold: int = 8,
) -> int:
    """Standard CLI entry point for per-app ``generate_icon.py`` scripts."""
    created_app = QtGui.QGuiApplication.instance() is None
    app = QtGui.QGuiApplication([]) if created_app else QtGui.QGuiApplication.instance()

    generate_icon_files(
        output_png=output_png,
        output_ico=output_ico,
        tile=tile,
        glyph_path=glyph_path,
        glyph_image=glyph_image,
        glyph_drawer=glyph_drawer,
        png_size=png_size,
        ico_sizes=ico_sizes,
        fill_ratio=fill_ratio,
        small_fill_ratio=small_fill_ratio,
        optical_strength=optical_strength,
        optical_offset=optical_offset,
        alpha_threshold=alpha_threshold,
    )

    if output_png is not None:
        print(f"Generated {output_png}")
    if output_ico is not None:
        print(f"Generated {output_ico}")
    if output_png is not None and output_icns is not None:
        if generate_icns(output_png, output_icns, iconset_name=iconset_name):
            print(f"Generated {output_icns}")
        else:
            print("Skipped .icns generation (non-macOS or missing iconutil/sips).")

    if created_app and app is not None:
        app.quit()
    return 0
