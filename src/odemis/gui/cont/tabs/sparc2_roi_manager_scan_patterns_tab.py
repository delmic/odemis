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
from enum import Enum
from typing import Callable, Optional, Tuple, Type

import numpy
import wx
from matplotlib import patches
from matplotlib.backends.backend_wxagg import FigureCanvasWxAgg
from matplotlib.figure import Figure
from matplotlib.ticker import EngFormatter

from odemis.gui.comp import popup
from odemis.gui.comp.buttons import TabButton
from odemis.gui.comp.combo import ComboBox
from odemis.gui.cont.tabs.tab import Tab
from odemis.gui.layout.components.panel_sparc2_scan_patterns import PnlSparc2ScanPatterns
from odemis.gui.model.tab_gui_data import SparcAcquisitionGUIData
from odemis.util import units
from odemis.util.scan_pattern import (
    CircularMask,
    Mask,
    MaskType,
    PatternType,
    RectangularMask,
    SpacingType,
    compute_step,
    generate_scan_pattern,
)

# Default values of the inputs
DEFAULT_MASK_SHAPE = (100e-6, 100e-6)  # m
DEFAULT_MASK_DIAMETER = 100e-6  # m
DEFAULT_MASK_WAFER_FLAT_Y = 40e-6  # m
DEFAULT_NUM_ROIS = (10, 10)
DEFAULT_ROI_SIZE = (10e-6, 10e-6)  # m
DEFAULT_DISTANCE = (10e-6, 10e-6)  # m, between the ROI centers

# Font size of the plot texts
PLOT_FONT_SIZE = 8


class Sparc2ROIManagerScanPatternsTab(Tab):
    """
    Tab class to generate the ROIs of a scan pattern. The pattern can be visualised
    (Generate button), and its ROIs added to the ROIs tab (Add to ROIs button).
    """

    def __init__(
        self,
        name: str,
        button: TabButton,
        panel: PnlSparc2ScanPatterns,
        main_frame: wx.Frame,
        tab_data: SparcAcquisitionGUIData,
        add_rois: Callable[[numpy.ndarray, Tuple[float, float]], None],
    ) -> None:
        """
        :param name: The name of the tab.
        :param button: The button associated with the tab.
        :param panel: The panel that contains the tab's UI components.
        :param main_frame: The main application window.
        :param tab_data: The data model of the SPARC acquisition tab.
        :param add_rois: Function called to add the ROIs of the pattern. It receives the positions
            (x, y) of the centers of the ROIs in m, of shape (N, 2), and the size of the ROIs in m.
        """
        super().__init__(name, button, panel, main_frame, tab_data)
        self._add_rois = add_rois

        self._fill_combo_box(panel.cmb_pattern, PatternType)
        self._fill_combo_box(panel.cmb_mask, MaskType)
        self._fill_combo_box(panel.cmb_spacing, SpacingType)
        panel.cmb_mask.Bind(wx.EVT_COMBOBOX, self._on_input_type)
        panel.cmb_spacing.Bind(wx.EVT_COMBOBOX, self._on_input_type)

        panel.txt_mask_shape_x.SetValue(DEFAULT_MASK_SHAPE[0])
        panel.txt_mask_shape_y.SetValue(DEFAULT_MASK_SHAPE[1])
        panel.txt_mask_diameter.SetValue(DEFAULT_MASK_DIAMETER)
        panel.txt_mask_wafer_flat_y.SetValue(DEFAULT_MASK_WAFER_FLAT_Y)
        panel.txt_num_rois_x.SetValue(DEFAULT_NUM_ROIS[0])
        panel.txt_num_rois_y.SetValue(DEFAULT_NUM_ROIS[1])
        panel.txt_roi_width.SetValue(DEFAULT_ROI_SIZE[0])
        panel.txt_roi_height.SetValue(DEFAULT_ROI_SIZE[1])
        panel.txt_distance_x.SetValue(DEFAULT_DISTANCE[0])
        panel.txt_distance_y.SetValue(DEFAULT_DISTANCE[1])

        panel.btn_generate.SetToolTip("Generate the scan pattern and display it.")
        panel.btn_generate.Bind(wx.EVT_BUTTON, self._on_generate)
        panel.btn_add_to_rois.SetToolTip("Generate the scan pattern and add its ROIs to the ROIs tab.")
        panel.btn_add_to_rois.Bind(wx.EVT_BUTTON, self._on_add_to_rois)

        self.figure = Figure(constrained_layout=True)
        self.ax = self.figure.add_subplot(111)
        self.canvas = FigureCanvasWxAgg(panel.pnl_plot, wx.ID_ANY, self.figure)
        plot_sizer = wx.BoxSizer(wx.VERTICAL)
        plot_sizer.Add(self.canvas, proportion=1, flag=wx.EXPAND)
        panel.pnl_plot.SetSizer(plot_sizer)

        self._update_inputs_visibility()
        self._on_generate(None)

    @staticmethod
    def _fill_combo_box(ctrl: ComboBox, choices: Type[Enum]) -> None:
        """
        Fills a combo box with the values of an enum, and selects the first one.

        :param ctrl: The combo box.
        :param choices: The enum whose values are the choices.
        """
        for choice in choices:
            ctrl.Append(choice.value, choice)
        ctrl.SetSelection(0)

    @staticmethod
    def _get_combo_box_choice(ctrl: ComboBox) -> Enum:
        """
        :param ctrl: The combo box filled by _fill_combo_box().
        :returns: The enum member selected.
        """
        return ctrl.GetClientData(ctrl.GetSelection())

    def _on_input_type(self, evt: wx.CommandEvent) -> None:
        """Updates the inputs shown when the mask or spacing type changes."""
        self._update_inputs_visibility()
        evt.Skip()

    def _update_inputs_visibility(self) -> None:
        """Only shows the inputs which are relevant for the selected mask and spacing types."""
        panel = self.panel
        mask_type = self._get_combo_box_choice(panel.cmb_mask)
        spacing = self._get_combo_box_choice(panel.cmb_spacing)
        rows = (
            (panel.lbl_mask_shape, panel.pnl_mask_shape, mask_type == MaskType.RECTANGULAR),
            (panel.lbl_mask_diameter, panel.txt_mask_diameter, mask_type != MaskType.RECTANGULAR),
            (panel.lbl_mask_wafer_flat_y, panel.txt_mask_wafer_flat_y, mask_type == MaskType.CIRCULAR_WAFER_FLAT),
            (panel.lbl_overlap, panel.txt_overlap, spacing == SpacingType.OVERLAP),
            (panel.lbl_distance, panel.pnl_distance, spacing == SpacingType.DISTANCE),
        )
        for lbl, ctrl, show in rows:
            lbl.Show(show)
            ctrl.Show(show)
        panel.scr_win_inputs.Layout()
        panel.scr_win_inputs.FitInside()

    def _get_mask(self, center: Tuple[float, float]) -> Mask:
        """
        :param center: The center of the mask (x, y) in m.
        :returns: The mask defined by the inputs.
        :raises ValueError: If the mask inputs are invalid.
        """
        panel = self.panel
        mask_type = self._get_combo_box_choice(panel.cmb_mask)
        if mask_type == MaskType.RECTANGULAR:
            size = (panel.txt_mask_shape_x.GetValue(), panel.txt_mask_shape_y.GetValue())
            return RectangularMask(center, size)
        elif mask_type == MaskType.CIRCULAR:
            return CircularMask(center, panel.txt_mask_diameter.GetValue())
        else:
            return CircularMask(center, panel.txt_mask_diameter.GetValue(),
                                wafer_flat_y=panel.txt_mask_wafer_flat_y.GetValue())

    def generate(self) -> Tuple[numpy.ndarray, Mask, Tuple[float, float], Tuple[float, float]]:
        """
        Generates the scan pattern defined by the inputs.

        :returns: The positions (x, y) of the centers of the ROIs in m in the scanning order,
            of shape (N, 2), the mask, the size of the ROIs in m and the step between the ROIs in m.
        :raises ValueError: If the inputs are invalid.
        """
        panel = self.panel
        pattern = self._get_combo_box_choice(panel.cmb_pattern)
        center = (panel.txt_center_x.GetValue(), panel.txt_center_y.GetValue())
        mask = self._get_mask(center)
        n = (int(panel.txt_num_rois_x.GetValue()), int(panel.txt_num_rois_y.GetValue()))
        roi_size = (panel.txt_roi_width.GetValue(), panel.txt_roi_height.GetValue())
        spacing = self._get_combo_box_choice(panel.cmb_spacing)
        if spacing == SpacingType.OVERLAP:
            overlap = panel.txt_overlap.GetValue() / 100  # % -> ratio
            values = (overlap, overlap)
        else:
            values = (panel.txt_distance_x.GetValue(), panel.txt_distance_y.GetValue())
        step = (compute_step(roi_size[0], spacing, values[0]), compute_step(roi_size[1], spacing, values[1]))
        points = generate_scan_pattern(pattern, n, step, center, mask)
        return points, mask, roi_size, step

    def _generate_and_plot(self) -> Optional[Tuple[numpy.ndarray, Tuple[float, float]]]:
        """
        Generates the scan pattern and plots it. If the inputs are invalid, the error is displayed instead.

        :returns: The positions of the centers of the ROIs and the size of the ROIs, or None if the
            inputs are invalid.
        """
        try:
            points, mask, roi_size, step = self.generate()
        except ValueError as ex:
            logging.warning("Failed to generate the scan pattern: %s", ex)
            self._plot_error(str(ex))
            return None

        self._plot_pattern(points, mask, step)
        return points, roi_size

    def _on_generate(self, evt: Optional[wx.CommandEvent]) -> None:
        """Generates the scan pattern and displays it."""
        self._generate_and_plot()

    def _on_add_to_rois(self, evt: wx.CommandEvent) -> None:
        """Generates the scan pattern, displays it and adds its ROIs to the ROIs tab."""
        result = self._generate_and_plot()
        if result is None:
            return
        points, roi_size = result
        if len(points) == 0:
            popup.show_message(self.main_frame, "Scan pattern", message="The scan pattern has no ROI to add.",
                               level=logging.WARNING)
            return
        self._add_rois(points, roi_size)

    def _plot_error(self, message: str) -> None:
        """
        Displays an error message instead of the scan pattern.

        :param message: The message to display.
        """
        self.ax.clear()
        self.ax.set_axis_off()
        self.ax.text(0.5, 0.5, message, ha="center", va="center", wrap=True,
                     color="red", fontsize=PLOT_FONT_SIZE + 2, transform=self.ax.transAxes)
        self.canvas.draw_idle()

    def _plot_pattern(self, points: numpy.ndarray, mask: Mask, step: Tuple[float, float]) -> None:
        """
        Displays the scan pattern: the mask boundary, the scanning path and the ROI centers.

        :param points: The positions (x, y) of the centers of the ROIs in m, of shape (N, 2).
        :param mask: The mask applied on the pattern.
        :param step: The step between the ROIs in m.
        """
        ax = self.ax
        ax.clear()
        ax.set_axis_on()

        # Mask boundary
        if isinstance(mask, CircularMask):
            ax.add_patch(patches.Circle(mask.center, mask.radius, linewidth=1.5, edgecolor="red",
                                        facecolor="none", linestyle="--", label="Mask boundary"))
            if mask.wafer_flat_y is not None:
                # The flat is a chord at wafer_flat_y below the center
                half_chord = numpy.sqrt(mask.radius ** 2 - mask.wafer_flat_y ** 2)
                flat_y = mask.center[1] - mask.wafer_flat_y
                ax.plot([mask.center[0] - half_chord, mask.center[0] + half_chord], [flat_y, flat_y],
                        color="red", linewidth=1.5, label="Wafer flat")
        else:
            ax.add_patch(patches.Rectangle((mask.center[0] - mask.size[0] / 2, mask.center[1] - mask.size[1] / 2),
                                           mask.size[0], mask.size[1], linewidth=1.5, edgecolor="red",
                                           facecolor="none", linestyle="--", label="Mask boundary"))

        # Scanning path and ROI centers
        if len(points) > 0:
            ax.plot(points[:, 0], points[:, 1], color="blue", alpha=0.4, linewidth=1, label="Path")
            ax.scatter(points[:, 0], points[:, 1], color="black", s=6, zorder=2, label="ROI centers")
            ax.scatter(points[0, 0], points[0, 1], c="green", s=50, marker="o", zorder=5, label="Start")
            ax.scatter(points[-1, 0], points[-1, 1], c="red", s=50, marker="x", zorder=5, label="End")
        ax.scatter(mask.center[0], mask.center[1], c="blue", s=40, marker="+", zorder=4, label="Center")

        step_x = units.readable_str(step[0], "m", sig=3)
        step_y = units.readable_str(step[1], "m", sig=3)
        ax.set_title(f"{len(points)} ROIs (step X: {step_x}, Y: {step_y})", fontsize=PLOT_FONT_SIZE + 1)
        ax.set_xlabel("X position", fontsize=PLOT_FONT_SIZE)
        ax.set_ylabel("Y position", fontsize=PLOT_FONT_SIZE)
        formatter = EngFormatter(unit="m")
        ax.xaxis.set_major_formatter(formatter)
        ax.yaxis.set_major_formatter(formatter)
        ax.tick_params(labelsize=PLOT_FONT_SIZE)
        ax.tick_params(axis="x", labelrotation=30)
        ax.set_aspect("equal", adjustable="datalim")
        ax.margins(0.1)
        ax.autoscale_view()
        ax.grid(True, linestyle=":", alpha=0.6)
        ax.legend(loc="upper left", bbox_to_anchor=(1.02, 1), borderaxespad=0, fontsize=PLOT_FONT_SIZE - 1)
        self.canvas.draw_idle()

    def Show(self, show: bool = True) -> None:
        # Don't call Tab.Show(), as it would connect the main frame menu items to
        # this sub-tab, while they are handled by the SPARC acquisition tab.
        self.button.SetToggle(show)
        self.panel.Show(show)
        # The tab panels share the same sizer, so it needs to be updated
        self.panel.Parent.Layout()
