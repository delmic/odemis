
# -*- coding: utf-8 -*-

"""
@author Patrick Cleeve

Copyright © 2023, Delmic

Handles the controls for correlating two (or more) streams together.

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
from typing import Any, Dict, List, Optional, Tuple

import numpy
import wx

import odemis.gui.model as guimod
from odemis import model
from odemis.acq.stream import StaticStream
from odemis.gui.cont.cryo_project import CORRECTION_METADATA, CORRECTION_PIVOT, CORRECTION_REFERENCE, OverviewKey
from odemis.gui.cont.cryo_overview import FM_FRAME, get_stream_center, get_stream_frame, get_stream_key
from odemis.gui.util import call_in_wx_main
from odemis.util import img_md

CORRELATION_HELP = ("Moves all the SEM overviews together, on top of the FM overviews. "
                    "Shift + Left Click: move them to the position. "
                    "Left / Right / Up / Down Arrow Keys: translation. "
                    "Shift + Left / Right Arrow Keys: rotation. "
                    "Shift + Up / Down Arrow Keys: scale.")


class CorrelationController(object):
    """
    Correlation of the overviews in the Correlation tab: the SEM overviews are moved together onto the FM
    overviews. The moves are stored as corrections (main_data.overview_corrections and frame_corrections).
    """

    def __init__(self, tab_data, panel, tab, viewports):
        """
        :param tab_data: (MicroscopyGUIData) the representation of the microscope GUI
        :param panel: (wx._windows.Panel) the panel containing the UI controls
        :param tab: (Tab) the tab which should show the data
        :param viewports: (ViewPorts) the tab view ports
        """

        self._tab_data_model = tab_data
        self._main_data_model = tab_data.main
        self._panel = panel
        self._tab = tab
        self._viewports = viewports

        # disable if no streams are present
        self._tab_data_model.streams.subscribe(self._on_correlation_streams_change, init=True)

        # reset correlation data
        self._panel.btn_reset_correlation.Bind(wx.EVT_BUTTON, self.reset_correlation_pressed)

        # enable correlation controls
        self._panel.ctrl_enable_correlation.SetValue(True) # enable by default
        self._panel.ctrl_auto_resize_view.SetValue(False) # disable auto resize by default
        self._panel.ctrl_enable_correlation.SetToolTip("Enable/Disable correlation controls. " + CORRELATION_HELP)
        self._panel.ctrl_auto_resize_view.SetToolTip("Automatically resize correlation overlay viewports after moving the streams.")

        # bind mouse and keyboard events for correlation controls
        for vp in self._viewports:
            vp.canvas.Bind(wx.EVT_CHAR, self.on_char)
            vp.canvas.Bind(wx.EVT_LEFT_DOWN, self.on_mouse_down)

    @call_in_wx_main
    def _on_correlation_streams_change(self, streams: list) -> None:
        """hide/show the correlation panel if there are no streams
        :param streams: (list[StaticStream]) the streams in the correlation tab"""
        visible = len(streams) != 0
        self._panel.fp_meteor_correlation.Show(visible)

    def _get_sem_streams(self) -> List[StaticStream]:
        """
        List the SEM overviews moved by the correlation (the ones with file information).
        :returns: the SEM overview streams
        """
        return [s for s in self._main_data_model.overviews.value
                if s.acquisitionType.value == model.MD_AT_EM and get_stream_key(s) is not None]

    def _get_reference_keys(self) -> List[OverviewKey]:
        """
        List the FM overviews shown in the tab, which are the reference of the correlation.
        :returns: the keys of the FM overview streams
        """
        shown = set()
        for v in self._tab_data_model.views.value:
            shown.update(v.getStreams())
        return [get_stream_key(s) for s in self._main_data_model.overviews.value
                if s.acquisitionType.value == model.MD_AT_FLUO and s in shown and get_stream_key(s) is not None]

    def _get_corrections(self, streams: List[StaticStream]) -> List[Dict[str, Any]]:
        """
        Get the current correction of streams, as shown in the tab (in the FM frame).
        :param streams: the overview streams
        :returns: the correction of each stream
        """
        overview_controller = self._main_data_model.overview_controller
        return [overview_controller.get_correction(s, FM_FRAME) for s in streams]

    @staticmethod
    def _get_group_center(streams: List[StaticStream], corrections: List[Dict[str, Any]]) -> Tuple[float, float]:
        """
        Compute the centre of a group of images, as shown with their correction.
        :param streams: the overview streams
        :param corrections: the correction of each stream
        :returns: the mean position of the corrected centres of the images, in m
        """
        centers = []
        for s, cor in zip(streams, corrections):
            c = get_stream_center(s)
            pos_cor = cor.get(model.MD_POS_COR, (0, 0))
            centers.append((c[0] - pos_cor[0], c[1] - pos_cor[1]))
        center = numpy.mean(centers, axis=0)
        return float(center[0]), float(center[1])

    def reset_correlation_pressed(self, evt: Optional[wx.Event]) -> None:
        """
        Remove the exact and frame corrections of the SEM overviews.
        :param evt: the button event, or None
        """
        streams = self._get_sem_streams()
        keys = {get_stream_key(s) for s in streams}
        frames = {get_stream_frame(s) for s in streams}
        frame_corrections = {k: v for k, v in self._main_data_model.frame_corrections.value.items()
                             if k[0] not in frames}
        overview_corrections = {k: v for k, v in self._main_data_model.overview_corrections.value.items()
                                if k not in keys}
        self._main_data_model.frame_corrections.value = frame_corrections
        self._main_data_model.overview_corrections.value = overview_corrections
        self.fit_correlation_views_to_content(force=True)

    def correlation_enabled(self) -> bool:
        """
        Check whether the user can move the SEM overviews.
        :returns: True if the correlation controls are enabled and there are SEM overviews to move
        """
        return self._panel.ctrl_enable_correlation.IsChecked() and bool(self._get_sem_streams())

    def on_mouse_down(self, evt: wx.Event) -> None:
        """handle mouse down events
        :param evt: (wx.Event) the event"""
        active_canvas = evt.GetEventObject()
        logging.debug(f"mouse down event, canvas: {active_canvas}")

        # check if shift is pressed, and if a stream is selected
        if evt.ShiftDown() and self.correlation_enabled():

            # get the position of the mouse, convert to physical position
            pos = evt.GetPosition()
            p_pos = active_canvas.view_to_phys(pos, active_canvas.get_half_buffer_size())
            logging.debug(f"shift pressed, mouse_pos: {pos}, phys_pos: {p_pos}")

            # move selected stream to position
            self._move_streams_to_pos(p_pos)

        elif self._tab_data_model.tool.value == guimod.TOOL_RULER:
            logging.debug(f"Ruler is active, passing event to gadget overlay")
            active_canvas.gadget_overlay.on_left_down(evt)  # ruler is active, pass event to ruler
        else:
            logging.debug("invalid correlation event, passing event to canvas")
            active_canvas.on_left_down(evt)       # super event passthrough

    def on_char(self, evt: wx.Event) -> None:
        """handle key presses
        :param evt: (wx.Event) the event"""

        # event data
        key = evt.GetKeyCode()
        shift_mod = evt.ShiftDown()

        # pass through event, if not a valid correlation key or enabled
        valid_keys = [wx.WXK_LEFT, wx.WXK_RIGHT, wx.WXK_UP, wx.WXK_DOWN]
        if key not in valid_keys or not self.correlation_enabled():
            evt.Skip()
            return

        ### CONTROLS ##############################
        # SHIFT + LEFT CLICK -> MOVE_TO_POSITION
        # LEFT, RIGHT -> TRANSLATION X
        # UP, DOWN -> TRANSLATION Y
        # SHIFT + LEFT, RIGHT -> ROTATION
        # SHIFT + UP, DOWN -> SCALE
        ###########################################
        dx, dy, dr, dpx  = 0, 0, 0, 0

        # correlation control modifiers
        if shift_mod:
            dr = math.radians(self._panel.dr_step_cntrl.GetValue())
            dpx = self._panel.dpx_step_cntrl.GetValue() / 100
        else:
            dx = dy = self._panel.dxy_step_cntrl.GetValue()

        logging.debug(f"key: {key}, shift: {shift_mod}")
        logging.debug(f"dx: {dx}, dy: {dy}, dr: {dr}, dpx: {dpx}")

        if key == wx.WXK_LEFT:
            self._move_streams(-dx, 0, -dr, 0)
        elif key == wx.WXK_RIGHT:
            self._move_streams(dx, 0, dr, 0)
        elif key == wx.WXK_UP:
            self._move_streams(0, dy, 0, dpx)
        elif key == wx.WXK_DOWN:
            self._move_streams(0, -dy, 0, -dpx)

    def _move_streams(self, dx: float, dy: float, dr: float = 0, dpx: float = 0) -> None:
        """
        Move all the SEM overviews as one rigid group, around the centre of the group, by updating their corrections.
        :param dx: the translation along X, in m
        :param dy: the translation along Y, in m
        :param dr: the change of rotation correction, in rad
        :param dpx: the change of the pixel size correction of the first stream (e.g. 0.01 for 1 %)
        """
        streams = self._get_sem_streams()
        if not streams:
            return
        corrections = self._get_corrections(streams)
        pivot = self._get_group_center(streams, corrections)
        ref_scale = corrections[0].get(model.MD_PIXEL_SIZE_COR, (1, 1))[0]
        scale = (ref_scale + dpx) / ref_scale
        if scale <= 0:
            logging.info("Cannot scale the SEM overviews to a negative size")
            return

        logging.debug("Moving %d SEM overviews by %s, %s rad, x%s, around %s", len(streams), (dx, dy), dr, scale, pivot)
        references = self._get_reference_keys()
        overview_corrections = dict(self._main_data_model.overview_corrections.value)
        frame_corrections = dict(self._main_data_model.frame_corrections.value)
        move = img_md.CorrectionTransform.from_move(pivot, (dx, dy), dr, scale)
        for s, cor in zip(streams, corrections):
            center = get_stream_center(s)
            rotation = s.raw[0].metadata.get(model.MD_ROTATION, 0.0)
            new_cor = img_md.CorrectionTransform.from_correction(cor, center, rotation).then(move).to_correction(center)
            overview_corrections[get_stream_key(s)] = {CORRECTION_METADATA: new_cor, CORRECTION_REFERENCE: references}
            # The frame correction is the correction of the last moved stream of the frame
            frame_corrections[(get_stream_frame(s), FM_FRAME)] = {CORRECTION_METADATA: new_cor, CORRECTION_PIVOT: center}

        # The views update once both are set (see CryoOverviewViewController._on_correction_change())
        self._main_data_model.frame_corrections.value = frame_corrections
        self._main_data_model.overview_corrections.value = overview_corrections
        self.fit_correlation_views_to_content()

    def _move_streams_to_pos(self, pos: Tuple[float, float]) -> None:
        """
        Move the SEM overviews so that the centre of the group is at the given position.
        :param pos: the position, in m
        """
        streams = self._get_sem_streams()
        if streams:
            center = self._get_group_center(streams, self._get_corrections(streams))
            self._move_streams(pos[0] - center[0], pos[1] - center[1])

    def fit_correlation_views_to_content(self, force: bool = False) -> None:
        # TODO: be more selective about which viewports to fit
        # fit the source viewports to the content, as the image may have moved
        self._panel.vp_correlation_tl.canvas.fit_view_to_content()
        self._panel.vp_correlation_tr.canvas.fit_view_to_content()

        # fit the overlay viewports to the content (optional)
        auto_resize = self._panel.ctrl_auto_resize_view.IsChecked()
        if auto_resize or force:
            self._panel.vp_correlation_bl.canvas.fit_view_to_content()
            self._panel.vp_correlation_br.canvas.fit_view_to_content()
