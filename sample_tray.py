"""Logical layout of the staggered Berkeley XY sample tray."""

TRAY_GRID_COLS = 10
TRAY_GRID_ROWS = 10
TRAY_CENTER_DROP_HOLE = 46
TRAY_ROW_OFFSET = 0.5
TRAY_ROW_STEP = 0.88
TRAY_CUP_PITCH_IN = 1.32


def tray_logical_position(hole: int) -> tuple[float, float]:
    row, col = divmod(hole - 1, TRAY_GRID_COLS)
    return col + 0.5 + (TRAY_ROW_OFFSET if row % 2 else 0.0), row * TRAY_ROW_STEP + 0.5
