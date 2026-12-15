# -*- coding: utf-8 -*-
"""Controller logic for the SLM alignment dialog."""

from __future__ import annotations

import logging
import math

import odemis.gui.cont.views as viewcont
import wx
from odemis import model
from odemis.util import driver, fluo
from odemis.acq.stream import FIBStream, FluoStream
from odemis.gui.conf.data import get_local_vas
from odemis.gui.model import TOOL_ACT_ZOOM_FIT, TOOL_RULER
from odemis.gui.cont.milling import FibucialMillingTaskController
from typing import Dict, Optional, Tuple

# Default settings of the FM stream in the alignment dialog
DEFAULT_FM_EXCITATION = 470e-9  # m
DEFAULT_FM_POWER = 0.05  # W
DEFAULT_FM_EXPOSURE_TIME = 0.01  # s


class SLMAlignmentController:
    """Provide non-lifecycle behavior for the SLM alignment dialog."""

    def __init__(self, frame) -> None:
        """Initialize the controller with an existing dialog instance."""
        self._tab_data_model = frame.tab_data
        self._main_data_model = self._tab_data_model.main
        self._panel = frame
        self._viewports = frame.pnl_slm_alignment_grid.viewports
        self._alignment_stage = self._main_data_model.align_coincident
        self._fib_stream: Optional[FIBStream] = None
        self._slm_stream: Optional[FluoStream] = None
        self._fiducial_milling_controller: Optional[FibucialMillingTaskController] = None
        self._fine_alignment_active = False
        self.is_processing = False

    def initialize(self) -> None:
        """Configure the dialog widgets and start live stream views."""
        self.is_processing = True
        self._setup_views_and_streams()
        self._alignment_stage.position.subscribe(self._on_alignment_stage_pos, init=True)
        self._bind_fine_alignment_events()
        self._fiducial_milling_controller = FibucialMillingTaskController(panel=self._panel, tab=self)
        self.is_processing = False

    @staticmethod
    def _set_default_fm_settings(stream: FluoStream) -> None:
        """
        Set the default settings of the FM stream: 470 nm excitation, pass-through emission,
        50 mW power and 10 ms exposure time. Each setting is skipped (with a warning) if unavailable.

        :param stream: the FM stream to configure
        """
        # Excitation: the closest band to 470 nm. Set first, as it defines the power range.
        stream.excitation.value = min(
            stream.excitation.choices,
            key=lambda band: abs(fluo.get_one_center(band) - DEFAULT_FM_EXCITATION),
        )

        if model.BAND_PASS_THROUGH in stream.emission.choices:
            stream.emission.value = model.BAND_PASS_THROUGH
        else:
            logging.warning("No pass-through emission available, keeping %s", stream.emission.value)

        stream.power.value = DEFAULT_FM_POWER  # clipped to the range of the channel
        stream.detExposureTime.value = stream.detExposureTime.clip(DEFAULT_FM_EXPOSURE_TIME)

    def _setup_views_and_streams(self) -> None:
        """Initialize viewports, stream bars, and live streams for alignment."""
        vpv = self._panel._create_views(self._panel.pnl_slm_alignment_grid.viewports)
        self.view_controller = viewcont.ViewPortController(self._tab_data_model, None, vpv)

        tb = self._panel.tb_slm_alignment
        tb.add_tool(TOOL_ACT_ZOOM_FIT, self.view_controller.fitViewToContent)
        tb.add_tool(TOOL_RULER, self._tab_data_model.tool)

        hwemtvas = get_local_vas(self._main_data_model.ion_beam, self._main_data_model.hw_settings_config)
        # Explicitly add accelVoltage in order to show it too with Tescan SEM, although it's read-only
        if model.hasVA(self._main_data_model.ion_beam, "accelVoltage"):
            hwemtvas.add("accelVoltage")

        # Create FIB stream FIRST
        self._fib_stream = FIBStream(
            name="FIB",
            detector=self._main_data_model.ion_sed,
            dataflow=self._main_data_model.ion_sed.data,
            emitter=self._main_data_model.ion_beam,
            focuser=self._main_data_model.ion_focus,
            hwemtvas=hwemtvas,
            hwdetvas=get_local_vas(self._main_data_model.ion_sed, self._main_data_model.hw_settings_config),
        )
        fib_sc = self._panel.streambar_controller.addStream(self._fib_stream, play=True,
                                                            add_to_view=self._tab_data_model.views.value[1])
        fib_sc.stream_panel.show_remove_btn(False)

        # Create FM/SLM stream SECOND
        ccd = getattr(self._main_data_model, "ccd_coincident", None)
        light = getattr(self._main_data_model, "light_coincident", None)
        light_filter = getattr(self._main_data_model, "filter_coincident", None)
        focuser = getattr(self._main_data_model, "focus_coincident", None)
        if all((ccd, light, light_filter, focuser)):
            stage_pos = self._alignment_stage.position.value
            fm_forced_md = {model.MD_POS: (stage_pos["x"], stage_pos["y"])}
            logging.debug("Prepared FM forced metadata from alignment stage: %s", fm_forced_md)
            self._slm_stream = FluoStream(
                "FM",
                ccd,
                ccd.data,
                light,
                light_filter,
                focuser=focuser,
                opm=self._main_data_model.opm,
                detvas={"exposureTime"},
                forcemd=fm_forced_md,
            )
            self._set_default_fm_settings(self._slm_stream)
            slm_sc = self._panel.streambar_controller.addStream(self._slm_stream, play=True,
                                                                add_to_view=self._tab_data_model.views.value[0])
            slm_sc.stream_panel.show_remove_btn(False)
            # The SLM objective moves in this view: show its Z position
            self._viewports[0].show_focuser_z(focuser)
        else:
            logging.warning(
                "Missing SLM coincident components for alignment stream: ccd=%s light=%s filter=%s focus=%s",
                ccd,
                light,
                light_filter,
                focuser,
            )
            self._slm_stream = None

        for vp in self._viewports:
            vp.canvas.fit_view_to_content()

    def _on_alignment_stage_pos(self, pos: Dict[str, float]) -> None:
        """Update FM forced metadata whenever the alignment stage position changes."""
        forced_md = {model.MD_POS: (pos["x"], pos["y"])}
        self._slm_stream._forcemd = forced_md
        logging.debug("Updated FM forced metadata to %s", forced_md)

        image_va = getattr(self._slm_stream, "image", None)
        image = image_va.value if image_va is not None else None
        if image is None:
            return

        metadata = image.metadata.copy()
        if metadata.get(model.MD_POS) == forced_md[model.MD_POS]:
            return

        metadata.update(forced_md)
        self._slm_stream.image.value = model.DataArray(image, metadata=metadata)
        logging.debug("Refreshed live FM image metadata with forced MD_POS=%s", forced_md[model.MD_POS])

    def _bind_fine_alignment_events(self) -> None:
        """Bind click handlers on SLM alignment canvases for one-shot FM point selection."""
        self._panel.vp_slm_fm_live.canvas.Bind(wx.EVT_LEFT_UP, self._on_left_up)
        self._panel.vp_slm_fib_live.canvas.Bind(wx.EVT_LEFT_UP, self._on_left_up)

    def _unbind_fine_alignment_events(self) -> None:
        """Unbind click handlers and restore the default cursor if needed."""
        self._panel.vp_slm_fm_live.canvas.Unbind(wx.EVT_LEFT_UP, handler=self._on_left_up)
        self._panel.vp_slm_fib_live.canvas.Unbind(wx.EVT_LEFT_UP, handler=self._on_left_up)
        self._deactivate_fine_alignment_mode()

    def _deactivate_fine_alignment_mode(self) -> None:
        """Disable one-shot FM click mode and restore FM cursor."""
        if self._fine_alignment_active:
            logging.debug("Fine alignment mode deactivated")
        self._fine_alignment_active = False
        self._panel.vp_slm_fm_live.canvas.reset_default_cursor()

    def _apply_fine_alignment(self, fm_click_phys: Tuple[float, float]) -> None:
        """Compute and apply ion-beam shift correction from FM click position."""
        if not model.hasVA(self._main_data_model.ion_beam, "shift"):
            raise AttributeError("Ion beam scanner has no 'shift' attribute")

        pm = self._main_data_model.posture_manager
        milling_angle = pm.milling_angle.value
        cos_angle = math.cos(milling_angle)

        # fm_center = self._get_fov_center(self._slm_stream, self._main_data_model.ion_beam)
        fm_center = self._slm_stream.image.value.metadata.get(model.MD_POS)
        # fib_center = self._get_fov_center(self._fib_stream, self._main_data_model.ion_beam)
        fib_center = self._fib_stream.image.value.metadata.get(model.MD_POS)
        fm_offset = (fm_click_phys[0] - fm_center[0], fm_click_phys[1] - fm_center[1])
        # Only Y is affected by tilt projection; keep X unchanged.
        # TODO: the following shift in Y axis is not tested. During testing, the y had more than the
        # desired compensation when fib_offset[1] = fm_offset[1] / cos_angle. Due to which, I suppose
        # cos should be multiplied instead of applying division.
        fib_offset = (fm_offset[0], fm_offset[1] * cos_angle)

        # fib_offset is a *relative* displacement expressed in the (possibly rotated)
        # on-screen image coordinate system. Delegate to driver.shiftBy(),
        # which takes care of inverting the displacement when the scan is rotated
        # by 180 degrees (the image is flipped), before combining it with the
        # current absolute beam shift.
        current_shift = self._main_data_model.ion_beam.shift.value
        new_shift = driver.shiftBy(self._main_data_model.ion_beam, fib_offset[0], fib_offset[1])

        # TODO Refine the logging message after testing
        logging.debug(
            "Fine alignment click phys=%s fm_center=%s fib_center=%s milling_angle=%s cos=%s fm_offset=%s fib_offset=%s current_shift=%s new_shift=%s",
            fm_click_phys,
            fm_center,
            fib_center,
            milling_angle,
            cos_angle,
            fm_offset,
            fib_offset,
            current_shift,
            new_shift,
        )

    def _on_left_up(self, evt: wx.MouseEvent) -> None:
        """Handles fine-alignment left mouse click up event"""
        if not self._fine_alignment_active:
            evt.Skip()
            return

        clicked_canvas = evt.GetEventObject()
        fm_canvas = self._panel.vp_slm_fm_live.canvas
        if clicked_canvas is not fm_canvas:
            logging.warning("Fine alignment click ignored: please click only on FM view")
            evt.Skip()
            return

        try:
            view_pos = evt.GetPosition()
            fm_click_phys = fm_canvas.view_to_phys(view_pos, fm_canvas.get_half_buffer_size())
            self._apply_fine_alignment(fm_click_phys)
            self._deactivate_fine_alignment_mode()
            logging.debug("Fine alignment correction applied successfully")
        except Exception:
            logging.exception("Failed to apply fine alignment correction")
            self._deactivate_fine_alignment_mode()
        finally:
            evt.Skip()

    def stop_streams(self) -> None:
        """Stop live stream updates before dialog closure."""
        for stream in (self._fib_stream, self._slm_stream):
            if stream is None:
                continue
            stream.should_update.value = False

    def _on_fine_alignment(self, _evt: wx.CommandEvent) -> None:
        """Enter fine alignment mode (currently not wired to any GUI widget)."""
        logging.info("Fine alignment requested")
        self._fine_alignment_active = True
        self._panel.vp_slm_fm_live.canvas.set_default_cursor(wx.CROSS_CURSOR)
        logging.debug("Fine alignment mode activated; waiting for FM view click")

    def stop(self) -> None:
        """Stop processing and release runtime listeners and streams."""
        self.is_processing = False
        self._alignment_stage.position.unsubscribe(self._on_alignment_stage_pos)
        self._unbind_fine_alignment_events()
        if self._fiducial_milling_controller is not None:
            self._fiducial_milling_controller.stop()
            self._fiducial_milling_controller = None
        self.stop_streams()
