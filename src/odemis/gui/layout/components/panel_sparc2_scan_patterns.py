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

from typing import Optional, Type

import wx

import odemis.gui.layout as layout
from odemis.gui.comp.combo import ComboBox
from odemis.gui.comp.text import UnitFloatCtrl, UnitIntegerCtrl, UnitNumberCtrl
from odemis.gui.layout.constants.themes import Theme
from odemis.gui.layout.util.sizers import hbox, vbox
from odemis.gui.layout.util.widgets import create_text_button

# Width of the input column (left side of the splitter)
INPUTS_WIDTH = 440

# Maximum number of ROIs along one axis
MAX_NUM_ROIS = 100


class PnlSparc2ScanPatterns(wx.Panel):
    """Provide the layout of the scan patterns sub-tab of the SPARC ROI manager.

    The left side contains the (scrollable) inputs of the scan pattern and the
    Generate and Add to ROIs buttons, the right side the panel in which the
    generated pattern is plotted. The controls are exposed as attributes for
    the Sparc2ROIManagerScanPatternsTab controller.
    """

    def __init__(self, parent: wx.Window, theme: Optional[Theme] = None) -> None:
        """Create the scan pattern controls.

        :param parent: Parent window.
        :param theme: Semantic layout theme.
        """
        super().__init__(parent)
        theme = layout.theme if theme is None else theme
        self._theme = theme
        self.SetBackgroundColour(theme.background)

        self.splitter = wx.SplitterWindow(self, style=wx.SP_LIVE_UPDATE | wx.SP_NOBORDER)
        self.splitter.SetBackgroundColour(theme.background)
        self.splitter.SetMinimumPaneSize(200)
        inputs_panel = self._build_inputs_panel(self.splitter)
        self.pnl_plot = wx.Panel(self.splitter)
        self.pnl_plot.SetBackgroundColour(theme.background)
        self.splitter.SplitVertically(inputs_panel, self.pnl_plot, INPUTS_WIDTH)

        with vbox() as root_sizer:
            root_sizer.Add(self.splitter, proportion=1, flag=wx.EXPAND)
        self.SetSizer(root_sizer)

    def _build_inputs_panel(self, parent: wx.Window) -> wx.Panel:
        """Build the scrollable inputs and the action buttons.

        :param parent: Parent window.
        :returns: Inputs panel.
        """
        panel = wx.Panel(parent)
        panel.SetBackgroundColour(self._theme.background)

        with vbox() as sizer:
            sizer.Add(self._build_inputs_scroller(panel), proportion=1, flag=wx.EXPAND)

            line = wx.StaticLine(panel, size=(-1, 1))
            line.SetBackgroundColour(self._theme.section_header)
            sizer.Add(line, flag=wx.LEFT | wx.RIGHT | wx.EXPAND, border=self._theme.spacing_standard)

            with hbox() as buttons_sizer:
                buttons_sizer.AddStretchSpacer()
                self.btn_generate = self._text_button(panel, "Generate")
                buttons_sizer.Add(self.btn_generate, flag=wx.RIGHT, border=self._theme.spacing_standard)
                self.btn_add_to_rois = self._text_button(panel, "Add to ROIs")
                buttons_sizer.Add(self.btn_add_to_rois)
                buttons_sizer.AddStretchSpacer()
            sizer.Add(buttons_sizer, flag=wx.ALL | wx.EXPAND, border=self._theme.spacing_standard)

        panel.SetSizer(sizer)
        return panel

    def _build_inputs_scroller(self, parent: wx.Window) -> wx.ScrolledWindow:
        """Build the scrollable grid of labelled inputs.

        :param parent: Parent window.
        :returns: Inputs scrolled window.
        """
        self.scr_win_inputs = wx.ScrolledWindow(parent, style=wx.VSCROLL)
        self.scr_win_inputs.SetBackgroundColour(self._theme.background)
        self.scr_win_inputs.SetScrollRate(0, 10)
        win = self.scr_win_inputs

        grid = wx.FlexGridSizer(cols=2, vgap=4, hgap=10)
        grid.AddGrowableCol(1)

        self._add_row(grid, "lbl_pattern", "Pattern", self._combo_box(win, "cmb_pattern"))
        self._add_row(grid, "lbl_mask", "Mask", self._combo_box(win, "cmb_mask"))
        self._add_row(grid, "lbl_mask_shape", "Mask shape",
                      self._xy_fields(win, "pnl_mask_shape", "txt_mask_shape", UnitFloatCtrl,
                                      unit="m", min_val=0, key_step_min=1e-6, accuracy=4))
        self._add_row(grid, "lbl_mask_diameter", "Mask diameter",
                      self._field(win, "txt_mask_diameter", UnitFloatCtrl, unit="m", min_val=0, key_step_min=1e-6, accuracy=4))
        self._add_row(grid, "lbl_mask_wafer_flat_y", "Mask wafer flat Y",
                      self._field(win, "txt_mask_wafer_flat_y", UnitFloatCtrl, unit="m", min_val=0, key_step_min=1e-6, accuracy=4))
        self._add_row(grid, "lbl_center", "Center position",
                      self._xy_fields(win, "pnl_center", "txt_center", UnitFloatCtrl, unit="m", accuracy=6))
        self._add_row(grid, "lbl_num_rois", "Number of ROIs",
                      self._xy_fields(win, "pnl_num_rois", "txt_num_rois", UnitIntegerCtrl,
                                      unit=None, min_val=1, max_val=MAX_NUM_ROIS))
        self._add_row(grid, "lbl_roi_width", "ROI width",
                      self._field(win, "txt_roi_width", UnitFloatCtrl, unit="m", min_val=0, key_step_min=1e-6, accuracy=4))
        self._add_row(grid, "lbl_roi_height", "ROI height",
                      self._field(win, "txt_roi_height", UnitFloatCtrl, unit="m", min_val=0, key_step_min=1e-6, accuracy=4))
        self._add_row(grid, "lbl_spacing", "Spacing", self._combo_box(win, "cmb_spacing"))
        self._add_row(grid, "lbl_overlap", "Overlap",
                      self._field(win, "txt_overlap", UnitFloatCtrl, unit="%", min_val=0, max_val=99, accuracy=3))
        self._add_row(grid, "lbl_distance", "Distance between centers",
                      self._xy_fields(win, "pnl_distance", "txt_distance", UnitFloatCtrl,
                                      unit="m", min_val=0, key_step_min=1e-6, accuracy=4))

        with vbox() as sizer:
            sizer.Add(grid, flag=wx.ALL | wx.EXPAND, border=self._theme.spacing_standard)
        win.SetSizer(sizer)
        return win

    def _add_row(self, grid: wx.FlexGridSizer, label_attr: str, label: str, ctrl: wx.Window) -> None:
        """Add a labelled input row to the grid.

        :param grid: Grid sizer of the inputs.
        :param label_attr: Public attribute name for the label.
        :param label: Label text.
        :param ctrl: Input control (or panel of controls).
        """
        lbl = wx.StaticText(self.scr_win_inputs, label=label)
        lbl.SetForegroundColour(self._theme.text_primary)
        setattr(self, label_attr, lbl)
        grid.Add(lbl, flag=wx.ALIGN_CENTER_VERTICAL | wx.TOP | wx.BOTTOM, border=4)
        grid.Add(ctrl, flag=wx.EXPAND | wx.ALIGN_CENTER_VERTICAL)

    def _combo_box(self, parent: wx.Window, attr: str) -> ComboBox:
        """Create a styled read-only combo box.

        :param parent: Parent window.
        :param attr: Public attribute name for the combo box.
        :returns: Styled combo box.
        """
        combo = ComboBox(
            parent,
            size=(-1, 16),
            style=wx.BORDER_NONE | wx.CB_DROPDOWN | wx.CB_READONLY | wx.TE_PROCESS_ENTER,
        )
        combo.SetForegroundColour(self._theme.text_edit)
        setattr(self, attr, combo)
        return combo

    def _field(self, parent: wx.Window, attr: str, klass: Type[UnitNumberCtrl], **kwargs) -> UnitNumberCtrl:
        """Create a number field.

        :param parent: Parent window.
        :param attr: Public attribute name for the field.
        :param klass: Class of the number field.
        :param kwargs: Arguments passed to the number field (e.g. unit, min_val).
        :returns: Number field.
        """
        ctrl = klass(parent, value=0, size=(-1, 20), **kwargs)
        ctrl.SetForegroundColour(self._theme.text_edit)
        ctrl.SetBackgroundColour(self._theme.background)
        setattr(self, attr, ctrl)
        return ctrl

    def _xy_fields(self, parent: wx.Window, panel_attr: str, attr_prefix: str,
                   klass: Type[UnitNumberCtrl], **kwargs) -> wx.Panel:
        """Create a pair of X and Y number fields, named <attr_prefix>_x and <attr_prefix>_y.

        :param parent: Parent window.
        :param panel_attr: Public attribute name for the panel holding the fields.
        :param attr_prefix: Prefix of the public attribute names for the fields.
        :param klass: Class of the number fields.
        :param kwargs: Arguments passed to the number fields (e.g. unit, min_val).
        :returns: Panel holding both fields.
        """
        panel = wx.Panel(parent)
        panel.SetBackgroundColour(self._theme.background)
        setattr(self, panel_attr, panel)
        with hbox() as sizer:
            for axis in ("x", "y"):
                lbl = wx.StaticText(panel, label=f"{axis.upper()}:")
                lbl.SetForegroundColour(self._theme.text_secondary)
                sizer.Add(lbl, flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, border=4)
                ctrl = self._field(panel, f"{attr_prefix}_{axis}", klass, **kwargs)
                sizer.Add(ctrl, proportion=1, flag=wx.RIGHT | wx.ALIGN_CENTER_VERTICAL, border=10)
        panel.SetSizer(sizer)
        return panel

    def _text_button(self, parent: wx.Window, label: str) -> wx.Window:
        """Create an action button.

        :param parent: Parent window.
        :param label: Button label.
        :returns: Button.
        """
        return create_text_button(
            parent,
            label,
            height=24,
            text_colour=self._theme.button_text,
            face_colour="def",
            min_size=(120, -1),
        )


if __name__ == "__main__":
    from odemis.gui.layout.util.preview import run_preview

    run_preview(PnlSparc2ScanPatterns)
