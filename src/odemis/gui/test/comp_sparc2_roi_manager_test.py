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
import unittest

import numpy
import wx

import odemis.gui.model as guimodel
from odemis import model
from odemis.gui.comp.miccanvas import SparcAcquisitionCanvas
from odemis.gui.comp.overlay.rectangle import RectangleOverlay, RectangleState
from odemis.gui.comp.sparc2_roi_manager_panel import Sparc2ROIManagerPanel
from odemis.gui.comp.viewport import SparcLiveViewport
from odemis.gui.cont.sparc2_roi_grid import ROIColumnNames
from odemis.gui.cont.tools import ToolBar
from odemis.gui.layout.components.panel_sparc2_roi_manager import PnlSparc2ROIManager
from odemis.gui.layout.components.panel_tab_sparc_acqui import PnlTabSparcAcqui
from odemis.gui.layout.util.widgets import create_chevron_button
from odemis.gui.test import gui_loop


class Sparc2ROIManagerTestCase(unittest.TestCase):
    """Test the ROI manager of the SPARC acquisition tab."""

    @classmethod
    def setUpClass(cls) -> None:
        """Create the wx application used by the tests."""
        cls.app = wx.App(False)

    @classmethod
    def tearDownClass(cls) -> None:
        """Destroy the wx application after the tests."""
        cls.app.Destroy()

    def setUp(self) -> None:
        """Create a SEM canvas and a ROI manager sharing the same tab data."""
        self.frame = wx.Frame(None, size=(800, 800))
        main_data = guimodel.MainGUIData(None)  # no microscope backend
        self.tab_data = guimodel.MicroscopyGUIData(main_data)
        # Same ROI manager attributes as the SparcAcquisitionGUIData
        self.tab_data.shapes = model.ListVA([])
        self.tab_data.shape_to_copy = model.VigilantAttribute(None, readonly=True)
        self.tab_data.active_roi_manager_tab = model.VAEnumerated(None, choices={None: ""})
        self.tab_data.tool.choices = self.tab_data.tool.choices | {guimodel.TOOL_RECTANGLE, guimodel.TOOL_ROI}
        view = guimodel.MicroscopeView("SEM")
        self.tab_data.views.value.append(view)
        self.tab_data.focussedView.value = view

        self.canvas = SparcAcquisitionCanvas(self.frame)
        self.canvas.setView(view, self.tab_data)
        # The ROI manager panel is in the sizer of its parent, as in the SPARC acquisition tab
        self.roi_parent = wx.Panel(self.frame)
        self.roi_panel = PnlSparc2ROIManager(self.roi_parent)
        self.roi_panel.Hide()
        roi_sizer = wx.BoxSizer(wx.VERTICAL)
        roi_sizer.Add(self.roi_panel, flag=wx.EXPAND)
        self.roi_parent.SetSizer(roi_sizer)
        show_btn = create_chevron_button(self.frame, "up")
        detach_btn = create_chevron_button(self.frame, "up")
        self.toolbar = ToolBar(self.frame, style=wx.VERTICAL)
        self.toolbar.add_tool(guimodel.TOOL_RECTANGLE, self.tab_data.tool)
        self.toolbar.add_tool(guimodel.TOOL_ROI, self.tab_data.tool)
        self.roi_manager = Sparc2ROIManagerPanel(self.roi_panel, self.tab_data, self.frame, show_btn,
                                                 detach_btn, self.canvas, self.toolbar)
        self.grid = self.roi_manager.rois_tab.grid

    def tearDown(self) -> None:
        """Destroy the host frame."""
        # Let the delayed layout updates (of the tabs) run before destroying the widgets
        gui_loop(1.1)
        self.frame.Destroy()
        gui_loop()

    def _draw_rectangle(self, center_x: float) -> RectangleOverlay:
        """
        Draw a rectangle of 10 µm x 5 µm, as the ShapesOverlay does when the user creates it.

        :param center_x: The X position of the center of the rectangle [m].
        :returns: The drawn rectangle.
        """
        shape = RectangleOverlay(self.canvas)
        self.tab_data.shapes.value.append(shape)
        state = RectangleState.from_dict({
            "p_point1": (center_x - 5e-6, 2.5e-6),
            "p_point2": (center_x + 5e-6, 2.5e-6),
            "p_point3": (center_x + 5e-6, -2.5e-6),
            "p_point4": (center_x - 5e-6, -2.5e-6),
        }, shape)
        shape.is_created.value = True
        shape.restore_state(state)  # Sets the points
        gui_loop()
        return shape

    def _click_row_label(self, row: int, shift: bool = False) -> None:
        """
        Simulate a left click on a row label of the ROIs grid.

        :param row: The index of the row.
        :param shift: Whether the Shift key is pressed.
        """
        label_win = self.grid.GetGridRowLabelWindow()
        rect = self.grid.CellToRect(row, 0)
        for evt_type in (wx.wxEVT_LEFT_DOWN, wx.wxEVT_LEFT_UP):
            evt = wx.MouseEvent(evt_type)
            evt.SetPosition(wx.Point(5, rect.y + rect.height // 2))
            evt.SetShiftDown(shift)
            evt.SetEventObject(label_win)
            label_win.GetEventHandler().ProcessEvent(evt)

    def _get_column(self, label: str) -> list:
        """
        :param label: The label of the column.
        :returns: The values displayed in the ROIs grid column.
        """
        return self.grid.get_column_values_by_label(label)

    def test_layout(self):
        """The SPARC acquisition tab has a hidden ROI manager, and the SEM view supports drawing ROIs."""
        panel = PnlTabSparcAcqui(self.frame)
        self.assertFalse(panel.pnl_roi_manager.IsShown())
        # Same header structure as the FastEM project manager: centred between two paddings
        housing_children = [i.GetWindow() for i in panel.pnl_roi_manager_housing.GetSizer().GetChildren()]
        self.assertEqual(housing_children, [panel.pnl_roi_manager_left_padding,
                                            panel.pnl_roi_manager_header,
                                            panel.pnl_roi_manager_right_padding])
        self.assertIs(panel.btn_detach_roi_manager.Parent, panel.pnl_roi_manager_header)
        self.assertIsInstance(panel.vp_sparc_tl, SparcLiveViewport)
        self.assertIsInstance(panel.vp_sparc_tl.canvas, SparcAcquisitionCanvas)

    def test_draw_rois(self):
        """Each drawn shape is listed in the ROIs grid, and the ROI manager is shown."""
        self._draw_rectangle(0)
        self._draw_rectangle(20e-6)

        self.assertTrue(self.roi_panel.IsShown())
        self.assertIs(self.tab_data.active_roi_manager_tab.value, self.roi_manager.rois_tab)
        self.assertEqual(self._get_column(ROIColumnNames.NAME.value), ["ROI-1", "ROI-2"])
        self.assertEqual(self._get_column(ROIColumnNames.POSX.value), ["0.0", "2e-05"])
        self.assertEqual(self._get_column(ROIColumnNames.SIZEX.value), ["10 µm"] * 2)
        self.assertEqual(self._get_column(ROIColumnNames.SIZEY.value), ["5 µm"] * 2)

    def test_remove_shape(self):
        """Removing a shape from the canvas (e.g. Delete key) removes its row."""
        shape = self._draw_rectangle(0)
        self._draw_rectangle(20e-6)

        self.canvas.remove_shape(shape)
        gui_loop()

        self.assertEqual(self._get_column(ROIColumnNames.NAME.value), ["ROI-2"])

    def test_delete_and_move_rows(self):
        """The row buttons reorder the ROIs and delete them together with their shape."""
        self._draw_rectangle(0)
        self._draw_rectangle(20e-6)
        shape3 = self._draw_rectangle(40e-6)

        self.grid.ClearSelection()
        self.grid.SelectRow(2)
        self.roi_manager._on_move_up(None)
        self.assertEqual(self._get_column(ROIColumnNames.NAME.value), ["ROI-1", "ROI-3", "ROI-2"])
        self.assertEqual(self.grid.GetSelectedRows(), [1])  # The moved row stays selected

        self.grid.ClearSelection()
        self.grid.SelectRow(1)
        self.roi_manager._on_delete(None)
        gui_loop()
        self.assertEqual(self._get_column(ROIColumnNames.NAME.value), ["ROI-1", "ROI-2"])
        self.assertNotIn(shape3, self.tab_data.shapes.value)

    def test_move_block_of_rows(self):
        """A range of selected rows moves together, and stops at the top."""
        for x in range(3):
            self._draw_rectangle(x * 20e-6)
        self._click_row_label(1)
        self._click_row_label(2, shift=True)

        self.roi_manager._on_move_up(None)
        self.assertEqual(self._get_column(ROIColumnNames.NAME.value), ["ROI-2", "ROI-3", "ROI-1"])
        self.assertEqual(self.grid.GetSelectedRows(), [0, 1])

        # Already at the top: nothing changes
        self.roi_manager._on_move_up(None)
        self.assertEqual(self._get_column(ROIColumnNames.NAME.value), ["ROI-2", "ROI-3", "ROI-1"])
        self.assertEqual(self.grid.GetSelectedRows(), [0, 1])

    def test_scan_pattern_distance_xy(self):
        """The distance between the ROI centers can be different along X and Y."""
        scan_panel = self.roi_panel.pnl_tab_scan_patterns
        scan_panel.cmb_spacing.SetSelection(1)  # Distance
        scan_panel.txt_distance_x.SetValue(20e-6)
        scan_panel.txt_distance_y.SetValue(15e-6)

        _, _, _, step = self.roi_manager.scan_patterns_tab.generate()
        self.assertEqual(step, (20e-6, 15e-6))

    def test_shift_click_selects_range(self):
        """Shift + click on a row label selects the rows from the previously clicked row label."""
        for x in range(5):
            self._draw_rectangle(x * 20e-6)

        self._click_row_label(2)
        self._click_row_label(4, shift=True)
        self.assertEqual(self.grid.GetSelectedRows(), [2, 3, 4])

        # The range always starts from the last row clicked without Shift
        self._click_row_label(0, shift=True)
        self.assertEqual(self.grid.GetSelectedRows(), [0, 1, 2])

    def test_select_all(self):
        """Clicking the top-left corner selects all the rows (as Ctrl + A, which cannot be simulated)."""
        for x in range(3):
            self._draw_rectangle(x * 20e-6)

        self.grid.ClearSelection()
        corner_win = self.grid.GetGridCornerLabelWindow()
        for evt_type in (wx.wxEVT_LEFT_DOWN, wx.wxEVT_LEFT_UP):
            evt = wx.MouseEvent(evt_type)
            evt.SetPosition(wx.Point(2, 2))
            evt.SetEventObject(corner_win)
            corner_win.GetEventHandler().ProcessEvent(evt)
        self.assertEqual(self.grid.GetSelectedRows(), [0, 1, 2])

    def test_add_scan_pattern_to_rois(self):
        """The ROIs of the generated scan pattern are added in the scanning order."""
        self._draw_rectangle(0)
        scan_panel = self.roi_panel.pnl_tab_scan_patterns
        scan_panel.cmb_mask.SetSelection(2)  # Rectangular, large enough to keep all the ROIs
        scan_panel.txt_mask_shape_x.SetValue(1e-3)
        scan_panel.txt_mask_shape_y.SetValue(1e-3)
        scan_panel.txt_num_rois_x.SetValue(3)
        scan_panel.txt_num_rois_y.SetValue(2)

        self.roi_manager.scan_patterns_tab._on_add_to_rois(None)
        gui_loop()

        self.assertEqual(self._get_column(ROIColumnNames.NAME.value), [f"ROI-{i}" for i in range(1, 8)])
        # 10 µm ROIs without overlap, as a meander starting from the bottom left
        pos = [(float(x), float(y)) for x, y in zip(self._get_column(ROIColumnNames.POSX.value)[1:],
                                                    self._get_column(ROIColumnNames.POSY.value)[1:])]
        numpy.testing.assert_allclose(pos, [(-10e-6, -5e-6), (0, -5e-6), (10e-6, -5e-6),
                                            (10e-6, 5e-6), (0, 5e-6), (-10e-6, 5e-6)], atol=1e-12)
        self.assertEqual(self._get_column(ROIColumnNames.SIZEX.value)[1:], ["10 µm"] * 6)

    def test_roi_tools_need_visible_roi_manager(self):
        """The ROI tools are only available when the ROI manager is shown."""
        rect_btn = self.toolbar.get_button(guimodel.TOOL_RECTANGLE)
        gui_loop()
        self.assertFalse(rect_btn.IsEnabled())  # Collapsed at start

        self.roi_manager.show(True)
        self.assertTrue(rect_btn.IsEnabled())

        self.tab_data.tool.value = guimodel.TOOL_RECTANGLE
        self.roi_manager.show(False)
        self.assertFalse(rect_btn.IsEnabled())
        self.assertEqual(self.tab_data.tool.value, guimodel.TOOL_NONE)

    def test_roi_controls_only_on_rois_tab(self):
        """The row buttons and the ROI tools are only available on the ROIs tab."""
        rect_btn = self.toolbar.get_button(guimodel.TOOL_RECTANGLE)
        self.roi_manager.show(True)
        self.tab_data.tool.value = guimodel.TOOL_RECTANGLE
        self.tab_data.active_roi_manager_tab.value = self.roi_manager.scan_patterns_tab
        gui_loop()
        self.assertFalse(self.roi_panel.btn_panel.IsShown())
        self.assertFalse(rect_btn.IsEnabled())
        self.assertEqual(self.tab_data.tool.value, guimodel.TOOL_NONE)

        self.tab_data.active_roi_manager_tab.value = self.roi_manager.rois_tab
        gui_loop()
        self.assertTrue(self.roi_panel.btn_panel.IsShown())
        self.assertTrue(rect_btn.IsEnabled())

    def test_detach(self):
        """The ROI manager panel can be moved to a separate window, and back when closing it."""
        self.roi_manager.detach()
        gui_loop()
        frame = self.roi_manager.detached_frame
        self.assertIs(self.roi_panel.Parent, frame)
        self.assertTrue(self.roi_panel.IsShown())
        self.assertFalse(self.roi_manager.show_btn.IsEnabled())

        # Closing the window re-attaches the panel
        frame.Close()
        gui_loop()
        self.assertIsNone(self.roi_manager.detached_frame)
        self.assertIs(self.roi_panel.Parent, self.roi_parent)
        self.assertIsNotNone(self.roi_parent.GetSizer().GetItem(self.roi_panel))
        self.assertTrue(self.roi_panel.IsShown())
        self.assertTrue(self.roi_manager.show_btn.IsEnabled())

    def test_rename_roi(self):
        """A ROI cannot be renamed to the name of another ROI."""
        shape = self._draw_rectangle(0)
        self._draw_rectangle(20e-6)

        name_col = self.grid.get_column_by_label(ROIColumnNames.NAME.value)
        row = self.grid.rows[0]
        new_name = row.on_cell_changing("ROI-2", 0, name_col.index, self.grid)
        self.assertEqual(new_name, "ROI-3")
        self.assertEqual(shape.name.value, "ROI-3")


if __name__ == "__main__":
    unittest.main()
