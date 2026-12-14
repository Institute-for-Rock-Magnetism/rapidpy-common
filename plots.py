"""pyqtgraph as RapidPy apps use it: every plot is created without the "A" auto-range button.

Import ``pg`` from here instead of importing pyqtgraph directly. Auto-range stays
available from each plot's right-click menu ("View All").
"""

from __future__ import annotations

import pyqtgraph as pg

__all__ = ["pg"]


def _hide_auto_range_button() -> None:
    plot_item = pg.PlotItem
    if getattr(plot_item, "_rapidpy_buttons_hidden", False):
        return
    original_init = plot_item.__init__

    def __init__(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.hideButtons()

    __init__.__wrapped__ = original_init
    plot_item.__init__ = __init__
    plot_item._rapidpy_buttons_hidden = True


_hide_auto_range_button()
