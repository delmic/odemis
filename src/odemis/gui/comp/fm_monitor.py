# -*- coding: utf-8 -*-
"""Created on Dec 2026

@author: Alexéy Ilyushkin

Copyright © 2026 Alexéy Ilyushkin, Delmic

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

from collections.abc import Callable
from datetime import datetime
from typing import Any

import cairo
import numpy
import wx
import wx.adv

from odemis import gui, model
from odemis.acq.stream import FluoMonitoringStream
from odemis.acq.stream._fluo_monitor import get_roi_slices
from odemis.gui import img
from odemis.gui.comp.canvas import CAN_MOVE_STAGE, PLOT_CLOSE_NOT, PLOT_MODE_LINE
from odemis.gui.comp.miccanvas import NavigableBarPlotCanvas
from odemis.gui.comp.overlay._constants import MILLING_LABEL_BACKGROUND_OPACITY
from odemis.gui.comp.overlay.base import DragMixin, SEL_MODE_DRAG, SEL_MODE_NONE, Vec
from odemis.gui.comp.overlay.repetition_select import RepetitionSelectOverlay
from odemis.gui.comp.viewport import ChronographViewport, LiveViewport
from odemis.gui.layout import theme
from odemis.gui.util import wxlimit_invocation
from odemis.gui.util.img import calculate_ticks
from odemis.util import img_md
from odemis.util.conversion import hex_to_frgba


INTENSITY_UNIT_TOOLTIP = "Arbitrary units: mean camera pixel value in the ROI."


class FMROIOverlay(RepetitionSelectOverlay):
    """Reuse rectangle editing and report the current physical selection."""

    def __init__(self, canvas: Any, on_selection: Callable[[], None]) -> None:
        """Create the editable ROI overlay.

        :param canvas: Fluorescence microscope canvas.
        :param on_selection: Callback while a rectangle is created or edited.
        """
        super().__init__(canvas)
        self.selected = model.BooleanVA(False)
        self.initial_corners: tuple[Vec, Vec, Vec, Vec] | None = None
        self._on_selection = on_selection
        for label in (self._side1_label, self._side2_label):
            label.background = hex_to_frgba(theme.viewport_background, MILLING_LABEL_BACKGROUND_OPACITY)

    def set_physical_sel(self, corners: list[tuple[float, float]] | None) -> None:
        """Preserve all transformed pixel corners, including image shear.

        :param corners: Four physical corners, or None to clear the ROI.
        """
        if corners is None:
            self.clear_selection()
            return
        self.p_point1, self.p_point2, self.p_point3, self.p_point4 = [Vec(point) for point in corners]
        self._phys_to_view()
        self._calc_rotation()
        self._calc_edges()

    def clear_selection(self) -> None:
        """Remove the rectangle and its edit selection."""
        super().clear_selection()
        self.selected.value = False

    def deselect(self) -> None:
        """Hide edit handles and labels while retaining the measurement ROI."""
        self.selected.value = False
        self.cnvs.reset_dynamic_cursor()
        self.cnvs.request_drawing_update()

    def _on_focus_lost(self, event: wx.FocusEvent) -> None:
        """Deselect the ROI when another control or viewport receives focus.

        :param event: Canvas focus-loss event.
        """
        super()._on_focus_lost(event)
        self.selection_mode = SEL_MODE_NONE
        self.edit_hover = None
        self.initial_corners = None
        self.deselect()

    def get_hover(self, position: tuple[float, float]) -> tuple[int, int | None]:
        """Expose resize handles only after selecting the rectangle.

        :param position: Mouse position in viewport coordinates.
        :returns: Hover type and optional corner or edge index.
        """
        hover, index = super().get_hover(position)
        if not self.selected.value and hover in (gui.HOVER_EDGE, gui.HOVER_LINE):
            return gui.HOVER_SELECTION, None
        return hover, index

    def on_left_down(self, event: wx.MouseEvent) -> None:
        """Select the ROI or deselect it when clicking outside its outline.

        :param event: Mouse press event.
        """
        if not self.active.value or self.get_physical_sel() is None:
            event.Skip()
            return
        self._phys_to_view()
        self._calc_edges()
        hover, index = self.get_hover(event.Position)
        if hover == gui.HOVER_NONE:
            self.deselect()
            event.Skip()
            return
        self.initial_corners = (self.p_point1, self.p_point2, self.p_point3, self.p_point4)
        DragMixin._on_left_down(self, event)
        if hover == gui.HOVER_SELECTION:
            self.start_drag()
        else:
            self.start_edit(hover, index)
        self.selected.value = True
        self.cnvs.on_mouse_down()
        self.cnvs.cancel_drag()
        self.cnvs.request_drawing_update()

    def on_motion(self, event: wx.MouseEvent) -> None:
        """Publish the current selection while the mouse is dragging it.

        :param event: Mouse motion event.
        """
        if self.active.value and self.left_dragging:
            DragMixin._on_motion(self, event)
            self._on_selection()
            return
        if self.cnvs.dragging:
            event.Skip()
            return
        super().on_motion(event)
        if self.active.value and self.hover == gui.HOVER_NONE:
            self.cnvs.reset_dynamic_cursor()
        event.Skip()

    def on_left_up(self, event: wx.MouseEvent) -> None:
        """Finish the constrained edit while retaining the measurement ROI.

        :param event: Mouse release event.
        """
        if not self.active.value or not self.left_dragging:
            event.Skip()
            return
        self.drag_v_end_pos = Vec(event.Position)
        self._on_selection()
        DragMixin._on_left_up(self, event)
        self.selection_mode = SEL_MODE_NONE
        self.edit_hover = None
        self.initial_corners = None
        self.cnvs.on_mouse_up()
        self.cnvs.request_drawing_update()

    def _draw_edit_knobs(self, ctx: cairo.Context, point1: Vec, point2: Vec, point3: Vec, point4: Vec) -> None:
        """Draw resize handles only for the mouse-selected ROI.

        :param ctx: Drawing context.
        :param point1: First corner in buffer coordinates.
        :param point2: Second corner in buffer coordinates.
        :param point3: Third corner in buffer coordinates.
        :param point4: Fourth corner in buffer coordinates.
        """
        if self.selected.value:
            super()._draw_edit_knobs(ctx, point1, point2, point3, point4)

    def _draw_side_labels(self, ctx: cairo.Context, point1: Vec, point2: Vec, point3: Vec, point4: Vec) -> None:
        """Draw physical dimension labels only for the mouse-selected ROI.

        :param ctx: Drawing context.
        :param point1: First corner in buffer coordinates.
        :param point2: Second corner in buffer coordinates.
        :param point3: Third corner in buffer coordinates.
        :param point4: Fourth corner in buffer coordinates.
        """
        if self.selected.value:
            super()._draw_side_labels(ctx, point1, point2, point3, point4)


class FMViewport(LiveViewport):
    """Show live fluorescence with an editable ROI and a matching crop inset."""

    def __init__(self, parent: wx.Window, **kwargs: Any) -> None:
        """Create the viewport and an inset above its image canvas.

        :param parent: Parent viewport grid.
        :param kwargs: Additional viewport options.
        """
        super().__init__(parent, **kwargs)
        self._monitor_stream: FluoMonitoringStream | None = None
        self._roi_overlay = FMROIOverlay(self.canvas, self._store_roi)
        self.canvas.add_world_overlay(self._roi_overlay)
        self.canvas.abilities.discard(CAN_MOVE_STAGE)
        self._inset = wx.Panel(self.canvas, style=wx.BORDER_SIMPLE)
        self._inset.SetBackgroundColour(theme.viewport_background)
        label = wx.StaticText(self._inset, label="Enlarged ROI")
        label.SetForegroundColour(theme.text_secondary)
        self._crop_bitmap = wx.StaticBitmap(self._inset, bitmap=wx.Bitmap(1, 1))
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(label, flag=wx.ALL, border=3)
        sizer.Add(self._crop_bitmap, proportion=1, flag=wx.ALIGN_CENTER | wx.ALL, border=3)
        self._inset.SetSizer(sizer)
        self._inset.Hide()
        self.canvas.Bind(wx.EVT_SIZE, self._position_inset)
        for widget in (self.canvas, self._inset, label, self._crop_bitmap):
            widget.Bind(wx.EVT_LEFT_DOWN, self._focus_canvas)

    def _focus_canvas(self, event: wx.MouseEvent) -> None:
        """Focus the FM view before its ROI editor consumes the mouse click.

        :param event: Click on the live image or its enlargement.
        """
        self.canvas.SetFocus()
        self.OnChildFocus(event)

    def connect_stream(self, stream: FluoMonitoringStream) -> None:
        """Connect the image and normalized ROI without driving acquisition.

        :param stream: The single monitored fluorescence channel.
        """
        self._monitor_stream = stream
        stream.image.subscribe(self._refresh_image, init=True)
        stream.trackingRoi.subscribe(self._refresh_roi)
        self._roi_overlay.active.value = True

    @wxlimit_invocation(0.1)
    def _onImageUpdate(self, value: Any) -> None:
        """Update the live legend while discarding callbacks after destruction.

        :param value: View image-update notification.
        """
        if self._view is not None:
            self._checkMergeSliderDisplay()
            self.UpdateMagnification()

    def disconnect_stream(self) -> None:
        """Detach callbacks before the controller or viewport is destroyed."""
        if self._monitor_stream is not None:
            self._monitor_stream.image.unsubscribe(self._refresh_image)
            self._monitor_stream.trackingRoi.unsubscribe(self._refresh_roi)
            self._monitor_stream = None
        self._roi_overlay.active.value = False

    def _position_inset(self, event: wx.SizeEvent | None = None) -> None:
        """Keep the ROI enlargement in the upper-right of the FM image.

        :param event: Optional canvas resize event.
        """
        width, height = self.canvas.ClientSize
        inset_width = min(160, max(70, width // 3))
        inset_height = min(125, max(65, height // 3))
        self._inset.SetSize((inset_width, inset_height))
        self._inset.SetPosition((max(0, width - inset_width - 8), 8))
        self._inset.Layout()
        if event is not None:
            event.Skip()
        self._refresh_image(None)

    def _refresh_roi(self, roi: tuple[float, float, float, float]) -> None:
        """Refresh the selection and crop after a measurement ROI changes.

        :param roi: Updated normalized rectangle.
        """
        self._refresh_image(None)

    @wxlimit_invocation(0.1)
    def _refresh_image(self, image: model.DataArray | None) -> None:
        """Crop the displayed RGB frame and project the ROI onto the image.

        :param image: Image notification; the latest frame is read on execution.
        """
        stream = self._monitor_stream
        if stream is None or stream.image.value is None:
            return
        image = stream.image.value
        rows, columns = get_roi_slices(stream.trackingRoi.value, image.shape)
        crop = numpy.ascontiguousarray(image[rows, columns, :3])
        crop_height, crop_width = crop.shape[:2]
        bitmap = wx.Image(crop_width, crop_height)
        bitmap.SetData(crop.tobytes())
        target_width = max(1, self._inset.ClientSize.width - 8)
        target_height = max(1, self._inset.ClientSize.height - 28)
        scale = min(target_width / crop_width, target_height / crop_height)
        bitmap = bitmap.Scale(max(1, round(crop_width * scale)), max(1, round(crop_height * scale)),
                              quality=wx.IMAGE_QUALITY_NEAREST)
        self._crop_bitmap.SetBitmap(wx.Bitmap(bitmap))
        self._inset.Show()
        self._inset.Layout()
        self._inset.Raise()

        self._update_roi_overlay(image)

    def _update_roi_overlay(self, image: model.DataArray) -> None:
        """Keep the displayed outline aligned with the actual monitored pixels.

        :param image: Projected camera frame with calibrated spatial metadata.
        """
        rows, columns = get_roi_slices(self._monitor_stream.trackingRoi.value, image.shape)
        center = numpy.array((image.shape[1] / 2, image.shape[0] / 2))
        points = numpy.array(((columns.start, rows.start), (columns.stop, rows.start),
                              (columns.stop, rows.stop), (columns.start, rows.stop)))
        matrix = img_md.get_img_transformation_matrix(image.metadata)
        position = numpy.asarray(image.metadata.get(model.MD_POS, (0, 0)))
        corners = (points - center) @ matrix.T + position
        self._roi_overlay.set_physical_sel([tuple(point) for point in corners])
        self.canvas.request_drawing_update()

    def _store_roi(self) -> None:
        """Constrain dragging and resizing to a nonempty rectangle inside the camera image."""
        stream = self._monitor_stream
        overlay = self._roi_overlay
        corners = overlay.initial_corners
        if stream is None or stream.image.value is None or corners is None:
            return
        image = stream.image.value
        matrix = img_md.get_img_transformation_matrix(image.metadata)
        position = numpy.asarray(image.metadata.get(model.MD_POS, (0, 0)))
        size = numpy.array((image.shape[1], image.shape[0]))
        pixels = numpy.linalg.solve(matrix, (numpy.asarray(corners) - position).T).T + size / 2
        pixels = numpy.round(pixels, decimals=6)
        minimum, maximum = numpy.rint(pixels.min(axis=0)), numpy.rint(pixels.max(axis=0))
        offset = self.canvas.get_half_buffer_size()
        start = numpy.asarray(self.canvas.view_to_phys(overlay.drag_v_start_pos, offset))
        end = numpy.asarray(self.canvas.view_to_phys(overlay.drag_v_end_pos, offset))
        delta = numpy.rint(numpy.linalg.solve(matrix, end - start))
        if overlay.selection_mode == SEL_MODE_DRAG:
            delta = numpy.clip(delta, -minimum, size - maximum)
            minimum, maximum = minimum + delta, maximum + delta
        else:
            index = overlay.edit_v_point_idx - 1
            edge_indices = ((0, 1), (1, 2), (2, 3), (3, 0))
            vertices = pixels[[index]] if overlay.edit_hover == gui.HOVER_EDGE else pixels[list(edge_indices[index])]
            for axis in (0, 1):
                if numpy.all(numpy.isclose(vertices[:, axis], minimum[axis])):
                    minimum[axis] = numpy.clip(minimum[axis] + delta[axis], 0, maximum[axis] - 1)
                elif numpy.all(numpy.isclose(vertices[:, axis], maximum[axis])):
                    maximum[axis] = numpy.clip(maximum[axis] + delta[axis], minimum[axis] + 1, size[axis])
        stream.trackingRoi.value = tuple(minimum / size) + tuple(maximum / size)
        self._update_roi_overlay(image)
        self._refresh_image(None)


def format_acquisition_time(timestamp: float) -> str:
    """Format an acquisition timestamp in the user's local time zone.

    :param timestamp: Acquisition time as seconds since the Unix epoch.
    :returns: Local clock time including seconds.
    """
    return datetime.fromtimestamp(timestamp).strftime("%H:%M:%S")


def format_intensity(value: float) -> str:
    """Show raw camera intensity without applying an SI prefix.

    :param value: Mean pixel intensity in the selected region.
    :returns: Unscaled intensity in arbitrary units.
    """
    return f"{value:g} a.u."


class FMIntensityCanvas(NavigableBarPlotCanvas):
    """Draw the intensity grid and dismiss the sample marker when leaving the plot."""

    def on_focus_lost(self, event: wx.FocusEvent) -> None:
        """Hide the sample marker when another control receives focus.

        :param event: Canvas focus-loss event.
        """
        super().on_focus_lost(event)
        self.markline_overlay.clear_labels()
        self.Refresh()

    def on_char(self, event: wx.KeyEvent) -> None:
        """Dismiss the sample marker with Escape.

        :param event: Canvas keyboard event.
        """
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self.markline_overlay.clear_drag()
            self.markline_overlay.clear_labels()
            self.on_mouse_up()
            self.Refresh()
        else:
            super().on_char(event)

    def _draw_background(self, ctx: cairo.Context) -> None:
        """Align grid lines with the divisions used by the plot legends.

        :param ctx: Drawing context for the canvas background.
        """
        super()._draw_background(ctx)
        if self.range_x is None or self.range_y is None:
            return
        width, height = self.ClientSize
        ctx.save()
        ctx.set_source_rgba(*hex_to_frgba(theme.text_secondary, 0.18))
        ctx.set_line_width(1)
        ctx.set_dash([3, 5])
        for x, _ in calculate_ticks(self.range_x, self.ClientSize, wx.HORIZONTAL, 100):
            ctx.move_to(x + 0.5, 0)
            ctx.line_to(x + 0.5, height)
        for y, _ in calculate_ticks(self.range_y, self.ClientSize, wx.VERTICAL, 50):
            ctx.move_to(0, y + 0.5)
            ctx.line_to(width, y + 0.5)
        ctx.stroke()
        ctx.restore()


class FMTraceSelector(wx.adv.OwnerDrawnComboBox):
    """Keep the displayed trace dark and highlight choices only in the open list."""

    def OnDrawBackground(self, dc: wx.DC, rect: wx.Rect, item: int, flags: int) -> None:
        """Use a neutral background when drawing the closed dropdown.

        :param dc: Drawing context for the control or popup item.
        :param rect: Background rectangle.
        :param item: Index of the trace being drawn.
        :param flags: Whether the control or a popup selection is being drawn.
        """
        if flags & wx.adv.ODCB_PAINTING_CONTROL:
            dc.SetBrush(wx.Brush(self.GetBackgroundColour()))
            dc.SetPen(wx.TRANSPARENT_PEN)
            dc.DrawRectangle(rect)
            dc.SetTextForeground(self.GetForegroundColour() if self.IsEnabled()
                                 else wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))
            dc.SetClippingRegion(rect)
        else:
            super().OnDrawBackground(dc, rect, item, flags)


class FMIntensityViewport(ChronographViewport):
    """Plot the raw ROI mean against its acquisition timestamp."""

    canvas_class = FMIntensityCanvas

    def __init__(self, parent: wx.Window, **kwargs: Any) -> None:
        """Configure the existing plot canvas for a camera-intensity line.

        :param parent: Parent viewport grid.
        :param kwargs: Additional viewport options.
        """
        super().__init__(parent, **kwargs)
        self.canvas.plot_mode = PLOT_MODE_LINE
        self.canvas.set_closure(PLOT_CLOSE_NOT)
        self.left_legend.unit = "a.u."
        self.left_legend.label_formatter = format_intensity
        self.bottom_legend.label_formatter = format_acquisition_time
        self.bottom_legend._tick_spacing = 100
        self.canvas.markline_overlay.x_label_formatter = format_acquisition_time
        self.canvas.markline_overlay.y_label_formatter = format_intensity
        self._saved_data: model.DataArray | None = None
        header = wx.Panel(self)
        header.SetBackgroundColour(theme.legend_background)
        row = wx.BoxSizer(wx.HORIZONTAL)
        self.trace_label = wx.StaticText(header, label="No feature - Stopped", style=wx.ST_ELLIPSIZE_END)
        self.trace_label.SetForegroundColour(theme.text_secondary)
        self.trace_label.SetMinSize((100, -1))
        row.Add(self.trace_label, proportion=1, flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, border=10)
        label = wx.StaticText(header, label="Trace")
        label.SetForegroundColour(theme.text_secondary)
        row.Add(label, flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, border=5)
        self.trace_selector = FMTraceSelector(
            header, size=(230, -1), style=wx.BORDER_NONE | wx.CB_DROPDOWN | wx.TE_PROCESS_ENTER | wx.CB_READONLY)
        self.trace_selector.SetButtonBitmaps(img.getBitmap("button/btn_down.png"), pushButtonBg=False)
        self.trace_selector.SetForegroundColour(theme.text_primary)
        self.trace_selector.SetBackgroundColour(theme.legend_background)
        self.trace_selector.SetToolTip("Choose a live or saved trace")
        self.trace_selector.SetMinSize((140, -1))
        self.trace_selector.Append("Live")
        self.trace_selector.SetSelection(0)
        self.trace_selector.Enable(False)
        row.Add(self.trace_selector, proportion=2, flag=wx.ALIGN_CENTER_VERTICAL)
        header_sizer = wx.BoxSizer(wx.VERTICAL)
        header_sizer.Add(row, flag=wx.EXPAND | wx.ALL, border=5)
        header.SetSizer(header_sizer)
        self.GetSizer().Insert(0, header, flag=wx.EXPAND)
        self.Layout()

    def show_saved_trace(self, samples: numpy.ndarray | None) -> None:
        """Display saved samples independently of the live recording buffer.

        :param samples: Rows of intensity and timestamp, or None to follow live data.
        """
        self._saved_data = None
        if samples is not None:
            self._saved_data = model.DataArray(samples[:, 0], {model.MD_TIME_LIST: samples[:, 1]})
        self.hrange_lock.value = False
        self.vrange_lock.value = False
        self.hrange.value = None
        self.vrange.value = None
        self.canvas.play_overlay.show = samples is None and self._stream is not None
        if self._saved_data is not None:
            self._display_trace(self._saved_data)
        elif self._projection is not None:
            self._display_trace(self._projection.image.value)

    def _connect_projection(self, projection: Any) -> None:
        """Use acquisition timestamps instead of a negative time window.

        :param projection: Intensity stream or its projection.
        """
        super()._connect_projection(projection)
        self.hrange_lock.value = False
        self.hrange.value = None
        self.bottom_legend.SetToolTip("Acquisition time")
        self.left_legend.SetToolTip(INTENSITY_UNIT_TOOLTIP)

    @wxlimit_invocation(0.2)
    def _on_new_data(self, data: model.DataArray | None) -> None:
        """Follow the latest live data unless a saved trace is being reviewed.

        :param data: Intensity samples with acquisition timestamps in metadata.
        """
        if self._stream is None:
            return  # A queued frame may arrive after the stream was disconnected.
        if self._saved_data is None:
            self._display_trace(self._projection.image.value)

    def _display_trace(self, data: model.DataArray | None) -> None:
        """Plot live or saved measurements with the existing navigable controls.

        :param data: Intensity samples with acquisition timestamps in metadata.
        """
        if data is None or not data.size:
            self.hrange_lock.value = False
            self.vrange_lock.value = False
            self.hrange.value = None
            self.vrange.value = None
            self.clear()
            return
        times = numpy.asarray(data.metadata[model.MD_TIME_LIST])
        if not self.hrange_lock.value or self.hrange.value is None:
            if self._saved_data is not None:
                display_x = (float(times[0]), max(float(times[0]) + 0.001, float(times[-1])))
            else:
                period = self._stream.windowPeriod.value
                end = max(float(times[0]) + period, float(times[-1]))
                display_x = (end - period, end)
        else:
            display_x = self.hrange.value
        minimum, maximum = float(data.min()), float(data.max())
        margin = max((maximum - minimum) * 0.05, abs(maximum) * 0.01, 1)
        display_y = self.vrange.value
        if not self.vrange_lock.value or display_y is None:
            display_y = (max(0, minimum - margin), maximum + margin)
        self.canvas.set_1d_data(times, data, unit_x="s", unit_y="a.u.",
                                range_x=(float(times[0]), max(float(times[0]) + 0.001, float(times[-1]))),
                                range_y=(minimum, maximum), display_xrange=display_x, display_yrange=display_y)
        self.hrange.value = display_x
        self.vrange.value = display_y
        self.bottom_legend.unit = "s"
        date = datetime.fromtimestamp(float(times[-1])).astimezone()
        self.bottom_legend.SetToolTip(f"Acquisition time ({date:%Y-%m-%d %Z})")
        self.Refresh()
