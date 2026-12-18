# -*- coding: utf-8 -*-

"""
@author: Nandish Patel

Copyright © 2026 Nandish Patel, Delmic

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
import logging
import math
from functools import partial
from typing import Callable, Dict, List, Tuple

import numpy
import wx

from odemis.gui import img
from odemis.gui.comp.buttons import ImageButton
from odemis.gui.comp.miccanvas import SparcAcquisitionCanvas
from odemis.gui.comp.overlay.rectangle import RectangleOverlay, RectangleState
from odemis.gui.comp.overlay.shapes import EditableShape
from odemis.gui.comp.sparc2_roi import Sparc2ROI
from odemis.gui.layout import theme
from odemis.gui.cont.sparc2_roi_grid import ROIColumnNames
from odemis.gui.cont.tabs.sparc2_roi_manager_rois_tab import (
    DEFAULT_ROI_NAME,
    ROIRow,
    Sparc2ROIManagerROIsTab,
)
from odemis.gui.cont.tabs.sparc2_roi_manager_scan_patterns_tab import (
    Sparc2ROIManagerScanPatternsTab,
)
from odemis.gui.cont.tabs.tab import Tab
from odemis.gui.cont.tabs.tab_bar_controller import TabController
from odemis.gui.cont.tools import ToolBar
from odemis.gui.layout.components.panel_sparc2_roi_manager import PnlSparc2ROIManager
from odemis.gui.model import TOOL_NONE, TOOL_RECTANGLE, TOOL_ROI
from odemis.gui.model.tab_gui_data import SparcAcquisitionGUIData
from odemis.gui.util import call_in_wx_main
from odemis.util import units


class DetachedROIManagerFrame(wx.Frame):
    """
    Frame to display the ROI manager panel in a separate window. Closing the frame
    re-attaches the panel to the SPARC acquisition tab.
    """

    def __init__(self, roi_manager: "Sparc2ROIManagerPanel", pos: wx.Point, size: wx.Size) -> None:
        """
        :param roi_manager: The ROI manager whose panel is displayed in the frame.
        :param pos: The position where the frame should appear.
        :param size: The size of the frame.
        """
        # Child of the main frame, so that it's closed together with the GUI
        super().__init__(roi_manager.main_frame, title="ROI Manager", pos=pos, size=size,
                         style=wx.DEFAULT_FRAME_STYLE)
        self.SetBackgroundColour(theme.background)
        self.roi_manager = roi_manager

        panel = roi_manager.panel
        panel.Reparent(self)
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(panel, proportion=1, flag=wx.EXPAND)
        self.SetSizerAndFit(sizer)
        self.Maximize()

        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _on_close(self, evt: wx.CloseEvent) -> None:
        """Re-attaches the ROI manager panel to the SPARC acquisition tab, instead of closing it."""
        self.roi_manager.reattach()


class Sparc2ROIManagerPanel:
    """
    Manages the ROI manager panel of the SPARC acquisition tab. It contains the scan
    patterns and the ROIs sub-tabs. Each ROI drawn in the SEM view is listed in the
    grid of the ROIs sub-tab.
    """

    def __init__(
        self,
        panel: PnlSparc2ROIManager,
        tab_data: SparcAcquisitionGUIData,
        main_frame: wx.Frame,
        show_btn: ImageButton,
        detach_btn: ImageButton,
        canvas: SparcAcquisitionCanvas,
        toolbar: ToolBar,
    ) -> None:
        """
        :param panel: The ROI manager panel. It must be in the sizer of its parent.
        :param tab_data: The data model of the SPARC acquisition tab.
        :param main_frame: The main application frame.
        :param show_btn: The button to show/hide the ROI manager panel.
        :param detach_btn: The button to display the ROI manager panel in a separate window.
        :param canvas: The canvas of the SEM view, in which the ROIs are drawn.
        :param toolbar: The toolbar containing the tools to draw (TOOL_RECTANGLE) and
            edit (TOOL_ROI) the ROIs.
        """
        self.panel = panel
        self.toolbar = toolbar
        # Where the panel is located when it's attached
        self.panel_parent = panel.Parent
        self.main_frame = main_frame
        self.detach_btn = detach_btn
        # The frame containing the panel when it's detached, otherwise None
        self.detached_frame = None
        self.canvas = canvas
        self.tab_data = tab_data
        self.main_data = tab_data.main
        self.show_btn = show_btn
        self.previous_shapes = set(tab_data.shapes.value)
        # Shape -> callback subscribed to the points of a shape which is being created
        self._shape_points_sub_callback: Dict[EditableShape, Callable] = {}

        self.scan_patterns_tab = Sparc2ROIManagerScanPatternsTab(
            "sparc2_roi_manager_scan_patterns",
            panel.btn_tab_scan_patterns,
            panel.pnl_tab_scan_patterns,
            main_frame,
            tab_data,
            self.add_rois,
        )
        self.rois_tab = Sparc2ROIManagerROIsTab(
            "sparc2_roi_manager_rois",
            panel.btn_tab_rois,
            panel.pnl_tab_rois,
            main_frame,
            tab_data,
        )
        self.tab_controller = TabController(
            [self.scan_patterns_tab, self.rois_tab],
            tab_data.active_roi_manager_tab,
            main_frame,
            self.main_data,
            self.rois_tab,
        )

        show_btn.SetToolTip("Show the ROI manager")
        show_btn.Bind(wx.EVT_BUTTON, self._on_show_btn)
        detach_btn.SetToolTip(
            "Detach the ROI manager panel. Close the detached panel to re-attach it to the main window."
        )
        detach_btn.Bind(wx.EVT_BUTTON, self._on_detach_btn)
        panel.btn_move_up.SetToolTip(
            "Move selected row(s) up. Multiple rows can be selected pressing Ctrl + clicking the row label."
        )
        panel.btn_move_up.Bind(wx.EVT_BUTTON, self._on_move_up)
        panel.btn_move_down.SetToolTip(
            "Move selected row(s) down. Multiple rows can be selected pressing Ctrl + clicking the row label."
        )
        panel.btn_move_down.Bind(wx.EVT_BUTTON, self._on_move_down)
        panel.btn_delete.SetToolTip(
            "Delete selected row(s). Multiple rows can be selected pressing Ctrl + clicking the row label."
        )
        panel.btn_delete.Bind(wx.EVT_BUTTON, self._on_delete)

        tab_data.active_roi_manager_tab.subscribe(self._on_active_roi_manager_tab, init=True)
        tab_data.shapes.subscribe(self._on_shapes)
        self.main_data.is_acquiring.subscribe(self._on_is_acquiring)

    def show(self, show: bool = True) -> None:
        """
        Shows or hides the ROI manager panel.

        :param show: True to show the panel, False to hide it.
        """
        if self.detached_frame:
            # The panel is always shown in the detached frame
            if show:
                self.detached_frame.Raise()
            return
        if self.panel.IsShown() == show:
            return
        self.panel.Show(show)
        if show:
            self.show_btn.SetIcon(img.getBitmap("icon/ico_chevron_down.png"))
            self.show_btn.SetToolTip("Hide the ROI manager")
        else:
            self.show_btn.SetIcon(img.getBitmap("icon/ico_chevron_up.png"))
            self.show_btn.SetToolTip("Show the ROI manager")
        self.panel.Parent.Layout()
        self.update_tools()

    def _on_show_btn(self, evt: wx.CommandEvent) -> None:
        """Toggles the visibility of the ROI manager panel."""
        self.show(not self.panel.IsShown())

    def _on_detach_btn(self, evt: wx.CommandEvent) -> None:
        """Displays the ROI manager panel in a separate window."""
        self.detach()

    def detach(self) -> None:
        """
        Moves the ROI manager panel from the SPARC acquisition tab to a separate window.
        """
        if self.detached_frame:
            self.detached_frame.Raise()
            return

        pos = self.panel_parent.GetScreenPosition()
        width = max(self.panel_parent.Size.width, 800)
        height = max(self.panel.MinSize.height, self.panel.Size.height, 400)
        self.panel_parent.GetSizer().Detach(self.panel)
        self.detached_frame = DetachedROIManagerFrame(self, pos, wx.Size(width, height))
        self.panel.Show()
        self.show_btn.SetIcon(img.getBitmap("icon/ico_chevron_up.png"))
        self.show_btn.Enable(False)
        self.detach_btn.Enable(False)
        self.panel_parent.Layout()
        self.detached_frame.Layout()
        self.detached_frame.Show()
        self.update_tools()

    def reattach(self) -> None:
        """
        Moves back the ROI manager panel from the separate window to the SPARC acquisition tab.
        """
        if not self.detached_frame:
            return

        frame = self.detached_frame
        self.detached_frame = None
        frame.GetSizer().Detach(self.panel)
        self.panel.Reparent(self.panel_parent)
        # The ROI manager panel is the last item of the column
        self.panel_parent.GetSizer().Add(self.panel, flag=wx.EXPAND)
        self.show_btn.Enable(True)
        self.detach_btn.Enable(True)
        # Show the panel, as the user was using it
        self.panel.Hide()
        self.show(True)
        frame.Destroy()

    def on_tab_show(self, show: bool) -> None:
        """
        To be called when the SPARC acquisition tab is shown or hidden, to show or hide
        the detached ROI manager window together with it.

        :param show: True if the tab is shown, False if it's hidden.
        """
        if self.detached_frame:
            self.detached_frame.Show(show)

    @call_in_wx_main
    def _on_is_acquiring(self, is_acquiring: bool) -> None:
        """
        Enables or disables the ROI manager panel based on acquisition state.

        :param is_acquiring: Flag indicating if acquisition is in progress.
        """
        self.panel.Enable(not is_acquiring)
        self.update_tools()

    def update_tools(self) -> None:
        """
        Enables the ROI tools of the toolbar only if the ROI manager is visible (in the
        tab or detached), the ROIs tab is active and no acquisition is in progress.
        """
        enable = (not self.main_data.is_acquiring.value
                  and self.panel.IsShown()
                  and self.tab_data.active_roi_manager_tab.value == self.rois_tab)
        self._enable_tools(enable)

    def _enable_tools(self, enable: bool) -> None:
        """
        Enables or disables the ROI tools (rectangle and ROI editing) of the toolbar.

        :param enable: Flag to enable or disable the tools.
        """
        self.toolbar.enable_button(TOOL_RECTANGLE, enable)
        self.toolbar.enable_button(TOOL_ROI, enable)
        if not enable and self.tab_data.tool.value in (TOOL_RECTANGLE, TOOL_ROI):
            self.tab_data.tool.value = TOOL_NONE

    @call_in_wx_main
    def _on_active_roi_manager_tab(self, active_tab: Tab) -> None:
        """
        Updates the UI based on the currently active ROI manager tab.

        :param active_tab: The currently active tab in the ROI manager.
        """
        is_rois_tab = active_tab == self.rois_tab
        # The row buttons (move up/down, delete) and the ROI tools only apply to the ROIs grid
        self.panel.btn_panel.Show(is_rois_tab)
        self.panel.Layout()
        self.update_tools()
        if is_rois_tab:
            self.rois_tab.grid.Layout()
            self.rois_tab.grid.Refresh()

    def _get_selected_rows(self) -> List[int]:
        """
        :returns: The indices of the selected rows of the ROIs grid.
        """
        if self.tab_data.active_roi_manager_tab.value != self.rois_tab:
            return []
        return self.rois_tab.grid.GetSelectedRows()

    def _on_move_up(self, evt: wx.CommandEvent) -> None:
        """Moves selected row/s up in the grid."""
        self.rois_tab.grid.move_rows_up(self._get_selected_rows())

    def _on_move_down(self, evt: wx.CommandEvent) -> None:
        """Moves selected row/s down in the grid."""
        self.rois_tab.grid.move_rows_down(self._get_selected_rows())

    def _on_delete(self, evt: wx.CommandEvent) -> None:
        """Deletes the selected row/s from the grid, and their shapes from the canvas."""
        rows = self._get_selected_rows()
        for row in rows:
            shape = self.rois_tab.grid.rows[row].roa.shape
            self._shape_points_sub_callback.pop(shape, None)
        self.rois_tab.grid.delete_rows(rows)

    def add_rois(self, centers: numpy.ndarray, size: Tuple[float, float]) -> None:
        """
        Adds rectangular ROIs to the SEM view, and so to the ROIs grid, in the given order.

        :param centers: The positions (x, y) of the centers of the ROIs in m, of shape (N, 2).
        :param size: The width and height of the ROIs in m.
        """
        half_w, half_h = size[0] / 2, size[1] / 2
        # Name the ROIs in advance, as it's much faster than finding a unique name for each of them
        names = {row.data[ROIColumnNames.NAME.value] for row in self.rois_tab.grid.rows}
        names.update(s.name.value for s in self.tab_data.shapes.value)
        idx = 1
        shapes = []
        for x, y in centers:
            while f"ROI-{idx}" in names:
                idx += 1
            shape = RectangleOverlay(self.canvas)
            shape.name.value = f"ROI-{idx}"
            idx += 1
            state = RectangleState.from_dict({
                "p_point1": (x - half_w, y + half_h),
                "p_point2": (x + half_w, y + half_h),
                "p_point3": (x + half_w, y - half_h),
                "p_point4": (x - half_w, y - half_h),
            }, shape)
            shape.restore_state(state)
            shape.is_created.value = True
            shape.selected.value = False
            shapes.append(shape)

        # Add all the shapes at once, so that they are handled as a single change
        self.tab_data.shapes.value.extend(shapes)
        self.canvas.request_drawing_update()

    def _on_shape_points(self, points: List[Tuple[float, float]], shape: EditableShape,
                         autosize: bool = True) -> None:
        """
        Called when the points of a newly created shape are set (ie, the shape creation is done),
        and adds the corresponding ROI to the grid.

        :param points: The points of the shape in physical coordinates.
        :param shape: The shape which was created.
        :param autosize: If True, the size of the grid columns is adjusted to the new row.
        """
        if shape in self._shape_points_sub_callback:
            shape.points.unsubscribe(self._shape_points_sub_callback.pop(shape))

        if len(points) == 0:
            shape.cnvs.remove_shape(shape)
            return

        grid = self.rois_tab.grid
        # If the shape has a name already (undo, redo or copy), reuse it if it's still unique
        name = ROIRow.make_unique_name(shape.name.value or DEFAULT_ROI_NAME, grid.rows)
        roi = Sparc2ROI(shape, self.main_data, name=name)
        shape.name.value = name
        posx, posy = shape.get_position()
        sizex, sizey = shape.get_size()
        row_data = {
            ROIColumnNames.NAME.value: name,
            ROIColumnNames.POSX.value: round(posx, 9),
            ROIColumnNames.POSY.value: round(posy, 9),
            ROIColumnNames.SIZEX.value: units.readable_str(sizex, unit="m", sig=3),
            ROIColumnNames.SIZEY.value: units.readable_str(sizey, unit="m", sig=3),
            ROIColumnNames.ROT.value: round(math.degrees(shape.rotation)),
        }
        grid.add_row(ROIRow(row_data, roi), autosize=autosize)

        # Make sure the user sees the newly added ROI
        self.tab_data.active_roi_manager_tab.value = self.rois_tab
        self.show(True)

    def _on_shapes(self, shapes: List[EditableShape]) -> None:
        """Callback on shapes VA change, managing additions and deletions of ROIs."""
        new_shapes = set(shapes)
        # Keep the order of the list, as it defines the order of the ROIs
        added_shapes = [s for s in shapes if s not in self.previous_shapes]
        removed_shapes = self.previous_shapes - new_shapes
        self.previous_shapes = new_shapes

        added_rows = False
        for shape in added_shapes:
            logging.debug("ROI shape creation in progress.")
            # If shape has been named already it means undo, redo or copy operation is
            # ongoing in ShapesOverlay, or the shape was added by add_rois()
            if shape.name.value:
                self._on_shape_points(shape.points.value, shape, autosize=False)
                added_rows = True
            else:
                sub_callback = partial(self._on_shape_points, shape=shape)
                self._shape_points_sub_callback[shape] = sub_callback
                shape.points.subscribe(sub_callback)

        for shape in removed_shapes:
            # Delete key, undo or redo in ShapesOverlay
            logging.debug("ROI shape deletion in progress.")
            row = self.rois_tab.grid.get_row_by_shape(shape)
            if row:
                self.rois_tab.grid.delete_row(row.index)
            if shape in self._shape_points_sub_callback:
                shape.points.unsubscribe(self._shape_points_sub_callback.pop(shape))

        if added_rows:
            # Resize the grid columns once at the end, to save time
            self.rois_tab.grid.AutoSizeColumns()
