"""Shared RapidPy v2 design tokens (light warm-parchment theme).

Single source of truth for colours, spacing, radii, control heights, and
typography shared across ``rapidpy_common`` stylesheets and custom painters.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StatusStyle:
    """Foreground, background, and border colour triplet for a semantic state."""

    fg: str
    bg: str
    border: str


@dataclass(frozen=True)
class RapidTokens:
    """Immutable design token table for the warm maroon-and-parchment theme."""

    # Surfaces & brand colours
    bg: str = "#F3EEE2"
    wallpaper_stops: tuple[str, str, str] = ("#FBF4EA", "#F1E4DC", "#E4DCE4")
    accent: str = "#7A0219"
    accent_hover: str = "#920523"
    accent_pressed: str = "#4C0010"
    accent_contrast: str = "#FFFDF9"
    accent_soft: str = "rgba(122, 2, 25, 0.11)"
    highlight: str = "#FDB515"
    secondary: str = "#0F766E"

    glass: str = "rgba(255, 253, 250, 0.62)"
    glass_strong: str = "rgba(255, 253, 250, 0.84)"
    panel_opaque: str = "#FFFDF9"
    glass_border: str = "rgba(255, 255, 255, 0.86)"
    glass_edge: str = "rgba(76, 0, 16, 0.14)"
    hairline: str = "rgba(46, 27, 32, 0.13)"
    divider_idle: str = "rgba(60, 34, 40, 0.16)"
    card_shadow_rgba: tuple[int, int, int, int] = (70, 27, 37, 10)
    row_hover: str = "rgba(122, 2, 25, 0.06)"
    press: str = "rgba(46, 27, 32, 0.08)"

    # Inks, disabled state & focus
    text: str = "#241C1E"
    text_muted: str = "#5F5154"
    text_faint: str = "#7A6A6E"
    disabled_text: str = "rgba(56, 46, 48, 0.45)"
    disabled_bg: str = "rgba(255, 253, 250, 0.40)"
    disabled_border: str = "rgba(122, 2, 25, 0.24)"
    disabled_accent_text: str = "rgba(255, 253, 249, 0.84)"
    disabled_accent_bg: str = "rgba(122, 2, 25, 0.36)"
    disabled_accent_border: str = "rgba(122, 2, 25, 0.44)"
    disabled_danger_text: str = "rgba(127, 29, 29, 0.48)"
    disabled_danger_bg: str = "rgba(254, 226, 226, 0.44)"
    disabled_danger_border: str = "rgba(185, 28, 28, 0.34)"
    focus_ring: str = "rgba(122, 2, 25, 0.85)"
    focus_ring_on_solid: str = "#FDB515"

    # Semantic status triplets
    status_neutral: StatusStyle = StatusStyle(
        fg="#493B3E",
        bg="rgba(255, 253, 250, 0.72)",
        border="rgba(73, 59, 62, 0.26)",
    )
    status_info: StatusStyle = StatusStyle(
        fg="#115E59",
        bg="rgba(240, 253, 250, 0.90)",
        border="rgba(15, 118, 110, 0.38)",
    )
    status_ready: StatusStyle = StatusStyle(
        fg="#14532D",
        bg="rgba(220, 252, 231, 0.88)",
        border="rgba(21, 128, 61, 0.44)",
    )
    status_active: StatusStyle = StatusStyle(
        fg="#713F12",
        bg="rgba(254, 243, 199, 0.92)",
        border="rgba(180, 120, 4, 0.50)",
    )
    status_warning: StatusStyle = StatusStyle(
        fg="#5C3B00",
        bg="rgba(253, 181, 21, 0.30)",
        border="#B7790A",
    )
    status_error: StatusStyle = StatusStyle(
        fg="#881318",
        bg="rgba(254, 226, 226, 0.94)",
        border="rgba(185, 28, 28, 0.54)",
    )
    status_simulated: StatusStyle = StatusStyle(
        fg="#4C1D95",
        bg="rgba(237, 233, 254, 0.92)",
        border="rgba(109, 40, 217, 0.46)",
    )
    # High-salience warning/danger banners (WCAG AA on worst-case GlassBackdrop blobs)
    banner_warning: StatusStyle = StatusStyle(
        fg="#5C3B00",
        bg="rgba(253, 181, 21, 0.32)",
        border="#B7790A",
    )
    banner_danger: StatusStyle = StatusStyle(
        fg="#5C0012",
        bg="rgba(122, 2, 25, 0.20)",
        border="#8F1D2C",
    )

    # Plots & console
    plot_bg: str = "#FFFDF9"
    plot_grid: str = "rgba(76, 0, 16, 0.14)"
    plot_pens: tuple[str, ...] = ("#7A0219", "#0F766E", "#B45309", "#3B5BA9", "#6B21A8")
    console_bg: str = "#22191C"
    console_fg: str = "#FFF3D6"
    console_dim: str = "#BFAEA8"
    console_ok: str = "#86EFAC"
    console_warn: str = "#FDE68A"
    console_err: str = "#FCA5A5"

    # Spacing scale (integer px)
    space_1: int = 4
    space_2: int = 6
    space_3: int = 8
    space_4: int = 10
    space_5: int = 12
    space_6: int = 16

    # Radii scale (integer px)
    radius_xs: int = 4
    radius_sm: int = 6
    radius_md: int = 8
    radius_lg: int = 12
    radius_card: int = 16

    # Control & layout heights / widths (integer px)
    header_min_height: int = 44
    card_header_height: int = 38
    telemetry_min_height: int = 40
    control_height: int = 32
    control_compact: int = 26
    side_rail_width: int = 36
    splitter_gutter: int = 10

    # Typography
    font_sans: tuple[str, ...] = ("SF Pro Text", "Avenir Next", "Segoe UI")
    font_mono: str = 'Consolas, "Cascadia Mono", monospace'
    font_base_pt: int = 10


TOKENS = RapidTokens()
