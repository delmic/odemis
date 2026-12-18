# -*- coding: utf-8 -*-
"""
Copyright © 2026 Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the
terms of the GNU General Public License version 2 as published by the Free
Software Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
Odemis. If not, see http://www.gnu.org/licenses/.
"""

from typing import Optional, Tuple, Type

import wx

import odemis.gui.layout as layout
from odemis.gui import img
from odemis.gui.comp.buttons import ImageButton, TabButton
from odemis.gui.layout.components.panel_sparc2_scan_patterns import PnlSparc2ScanPatterns
from odemis.gui.layout.constants.themes import Theme
from odemis.gui.layout.util.fonts import set_font
from odemis.gui.layout.util.sizers import hbox, vbox

# (attribute name of the button, attribute name of the tab panel, class of the tab panel, label)
_TABS: Tuple[Tuple[str, str, Type[wx.Panel], str], ...] = (
    ("btn_tab_scan_patterns", "pnl_tab_scan_patterns", PnlSparc2ScanPatterns, "SCAN PATTERNS"),
    ("btn_tab_rois", "pnl_tab_rois", wx.Panel, "ROIS"),
)

# (attribute name, icon file name)
_ROW_BUTTONS: Tuple[Tuple[str, str], ...] = (
    ("btn_move_up", "icon/arr_up.png"),
    ("btn_move_down", "icon/arr_down.png"),
    ("btn_delete", "icon/ico_trash.png"),
)


class PnlSparc2ROIManager(wx.Panel):
    """Provide the SPARC ROI manager layout.

    The row-action button strip, the sub-tab buttons and the sub-tab panels
    are exposed as attributes for the Sparc2ROIManagerPanel controller.
    """

    def __init__(self, parent: wx.Window, theme: Optional[Theme] = None) -> None:
        """Create the ROI manager controls.

        :param parent: Parent window.
        :param theme: Semantic layout theme.
        """
        super().__init__(parent)
        theme = layout.theme if theme is None else theme
        self._theme = theme
        self.SetBackgroundColour(theme.background)

        with hbox() as root_sizer:
            root_sizer.Add(self._build_row_button_column(), flag=wx.EXPAND)
            root_sizer.Add(self._build_tab_area(), proportion=1, flag=wx.EXPAND)

        self.SetSizer(root_sizer)

    def _build_row_button_column(self) -> wx.Panel:
        """Build the vertical row-action button strip.

        :returns: Row-action button column.
        """
        self.btn_panel = wx.Panel(self)
        self.btn_panel.SetBackgroundColour(self._theme.text_secondary)

        with vbox() as sizer:
            sizer.AddSpacer(40)

            buttons_panel = wx.Panel(self.btn_panel)
            buttons_panel.SetBackgroundColour(self._theme.viewport_background)

            with vbox() as buttons_sizer:
                for attr_name, icon_name in _ROW_BUTTONS:
                    button = ImageButton(
                        buttons_panel,
                        icon=img.getBitmap(icon_name),
                        height=16,
                        style=wx.ALIGN_CENTRE,
                    )
                    setattr(self, attr_name, button)
                    buttons_sizer.Add(
                        button, flag=wx.EXPAND | wx.BOTTOM, border=8
                    )

            buttons_panel.SetSizer(buttons_sizer)
            sizer.Add(buttons_panel)

        self.btn_panel.SetSizer(sizer)
        return self.btn_panel

    def _build_tab_area(self) -> wx.Sizer:
        """Build the tab-button strip and the tab content panels.

        :returns: Vertical sizer containing both.
        """
        with vbox() as sizer:
            sizer.Add(self._build_tab_buttons_panel(), flag=wx.EXPAND)

            self.pnl_roi_manager_tabs = wx.Panel(self)
            self.pnl_roi_manager_tabs.SetBackgroundColour(self._theme.background)

            # All the tab panels are in the same sizer, only the one of the
            # current tab is shown
            with vbox() as tabs_sizer:
                for _, panel_name, panel_cls, _ in _TABS:
                    tab_panel = panel_cls(self.pnl_roi_manager_tabs)
                    tab_panel.SetBackgroundColour(self._theme.background)
                    tab_panel.Hide()
                    setattr(self, panel_name, tab_panel)
                    tabs_sizer.Add(tab_panel, proportion=1, flag=wx.EXPAND)

            self.pnl_roi_manager_tabs.SetSizer(tabs_sizer)
            sizer.Add(self.pnl_roi_manager_tabs, proportion=1, flag=wx.EXPAND)
        return sizer

    def _build_tab_buttons_panel(self) -> wx.Panel:
        """Build the horizontal row of ROI manager tab buttons.

        :returns: Tab-button panel.
        """
        self.pnl_roi_manager_tabbuttons = wx.Panel(self, size=(-1, 40))
        self.pnl_roi_manager_tabbuttons.SetBackgroundColour(self._theme.text_secondary)

        with hbox() as sizer:
            for button_name, _, _, label in _TABS:
                button = TabButton(
                    self.pnl_roi_manager_tabbuttons,
                    label=label,
                    size=(160, 30),
                    face_colour="def",
                    style=wx.ALIGN_CENTRE,
                )
                button.SetForegroundColour(self._theme.text_primary)
                set_font(button, self._theme.font_size_button)
                setattr(self, button_name, button)
                sizer.Add(
                    button,
                    flag=wx.LEFT | wx.ALIGN_BOTTOM,
                    border=10,
                )

        self.pnl_roi_manager_tabbuttons.SetSizer(sizer)
        return self.pnl_roi_manager_tabbuttons


if __name__ == "__main__":
    from odemis.gui.layout.util.preview import run_preview

    run_preview(PnlSparc2ROIManager)
