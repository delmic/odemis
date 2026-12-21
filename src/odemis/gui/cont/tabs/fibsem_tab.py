# -*- coding: utf-8 -*-

"""
@author: Patrick Cleeve, Alexéy Ilyushkin
Copyright © 2024-2026 Patrick Cleeve, Alexéy Ilyushkin, Delmic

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

import collections
import logging
import math
from concurrent.futures import CancelledError
from typing import Dict, List

import numpy
import wx

import odemis.gui.cont.views as viewcont
import odemis.gui.model as guimod
import odemis.gui.util as guiutil
from odemis import model
from odemis.acq.milling import is_milling_enabled
from odemis.acq.move import Posture, MILLING_RANGE
from odemis.acq.stream import (
    FIBStream,
    FluoMonitoringStream,
    LiveStream,
    ROIIntensityStream,
    SEMStream,
    StaticFIBStream,
    StaticStream,
)
from odemis.gui import conf
from odemis.gui.comp.buttons import BTN_TOGGLE_COMPLETE, BTN_TOGGLE_OFF, BTN_TOGGLE_PROGRESS
from odemis.gui.conf.data import get_local_vas
from odemis.gui.cont import milling, settings
from odemis.gui.cont.acquisition.cryo_acq import CryoAcquiController
from odemis.gui.cont.features import CryoFeatureController
from odemis.gui.cont.fm_monitor import FMMonitoringController
from odemis.gui.cont.stream_bar import CryoFIBAcquiredStreamsController, CryoStreamsController
from odemis.gui.cont.tabs.tab import Tab
from odemis.gui.model import TabName, TOOL_ACT_ZOOM_FIT
from odemis.gui.util import call_in_wx_main
from odemis.util.dataio import data_to_static_streams
from odemis.util.licences import LICENCE_FIBSEM_ENABLED


FIBSEM_POSTURES = [Posture.SEM_IMAGING, Posture.MILLING, Posture.FIB_IMAGING, Posture.TRENCHING]

class FibsemTab(Tab):

    def __init__(self, name, button, panel, main_frame, main_data):
        """
        :type name: str
        :type button: odemis.gui.comp.buttons.TabButton
        :type panel: wx._windows.Panel
        :type main_frame: wx.Frame
        :type main_data: odemis.gui.model.MainGUIData
        """

        tab_data = guimod.CryoFIBSEMGUIData(main_data)
        super(FibsemTab, self).__init__(
            name, button, panel, main_frame, tab_data)

        self.main_data = main_data

        # First we create the views, then the streams
        vpv = self._create_views(main_data, panel.viewports)

        # Order matters!
        self.view_controller = viewcont.ViewPortController(tab_data, panel, vpv)

        # Connect the view selection buttons
        buttons = collections.OrderedDict([
            (panel.btn_secom_view_all,
                (None, panel.lbl_secom_view_all)),
            (panel.btn_secom_view_tl,
                (panel.vp_secom_tl, panel.lbl_secom_view_tl)),
            (panel.btn_secom_view_tr,
                (panel.vp_secom_tr, panel.lbl_secom_view_tr)),
            (panel.btn_secom_view_bl,
                (panel.vp_secom_bl, panel.lbl_secom_view_bl)),
            (panel.btn_secom_view_br,
                (panel.vp_secom_br, panel.lbl_secom_view_br)),
        ])

        # remove the play overlay from the top view with static streams
        panel.vp_secom_bl.canvas.remove_view_overlay(panel.vp_secom_bl.canvas.play_overlay)
        panel.vp_secom_br.canvas.remove_view_overlay(panel.vp_secom_br.canvas.play_overlay)

        tab_data.focussedView.subscribe(self._on_view, init=True)

        self._view_selector = viewcont.ViewButtonController(
            tab_data,
            panel,
            buttons,
            panel.pnl_secom_grid.viewports
        )

        self._settingbar_controller = settings.LocalizationSettingsController(
            panel,
            tab_data
        )
        panel.fp_settings_secom_optical.Show(False) # TODO: remove dependency

        self._streambar_controller = CryoStreamsController(
            tab_data,
            panel.pnl_secom_streams,
            view_ctrl=self.view_controller
        )
        self._streambar_controller._stream_bar.btn_add_stream.Hide()

        self._acquisition_controller = CryoAcquiController(tab_data, panel, self, mode=guimod.AcquiMode.FIBSEM)
        self.conf = conf.get_acqui_conf()

        # Toolbar
        self.tb = panel.secom_toolbar
        for t in guimod.TOOL_ORDER:
            if t in tab_data.tool.choices:
                self.tb.add_tool(t, tab_data.tool)
        # Add fit view to content to toolbar
        self.tb.add_tool(TOOL_ACT_ZOOM_FIT, self.view_controller.fitViewToContent)

        self.sem_stream = SEMStream(
            name="SEM",
            detector=main_data.sed,
            dataflow=main_data.sed.data,
            emitter=main_data.ebeam,
            focuser=main_data.ebeam_focus,
            hwemtvas=get_local_vas(main_data.ebeam, main_data.hw_settings_config),
            hwdetvas=get_local_vas(main_data.sed, main_data.hw_settings_config),
            blanker=None)

        hwemtvas = get_local_vas(main_data.ion_beam, main_data.hw_settings_config)
        # Explicitly add accelVoltage in order to show it too with Tescan SEM, although it's read-only
        if model.hasVA(main_data.ion_beam, "accelVoltage"):
            hwemtvas.add("accelVoltage")

        self.fib_stream = FIBStream(
            name="FIB",
            detector=main_data.ion_sed,
            dataflow=main_data.ion_sed.data,
            emitter=main_data.ion_beam,
            focuser=main_data.ion_focus,
            hwemtvas=hwemtvas,
            hwdetvas=get_local_vas(main_data.ion_sed, main_data.hw_settings_config),
            )

        sem_stream_cont = self._streambar_controller.addStream(self.sem_stream, add_to_view=True)
        sem_stream_cont.stream_panel.show_remove_btn(False)

        fib_stream_cont = self._streambar_controller.addStream(self.fib_stream, add_to_view=True)
        fib_stream_cont.stream_panel.show_remove_btn(False)

        # The streams were just inserted in front of tab_data_model.streams in the order
        # they were added (ie, FIB ends up first), regardless of which viewport is
        # focused. Re-sync the "current" stream with the already focused viewport.
        self._update_current_stream(self.tab_data_model.focussedView.value)

        self._feature_panel_controller = CryoFeatureController(tab_data, panel, self,
                                                               mode=guimod.AcquiMode.FIBSEM)

        self._acquired_stream_controller = CryoFIBAcquiredStreamsController(
            tab_data=tab_data,
            feature_view=tab_data.views.value[3],
            ov_view = tab_data.views.value[2],
            stream_bar=panel.pnl_cryosecom_acquired,
            view_ctrl=self.view_controller,
            static=True,
        )

        # milling pattern controls
        self.milling_task_controller = milling.MillingTaskController(tab_data, panel, self)
        self.automation_controller = milling.AutomatedMillingController(tab_data, panel, self)
        panel.Layout()

        # fib viewport double click event for vertical movements
        self.pm = self.tab_data_model.main.posture_manager
        panel.pnl_secom_grid.viewports[1].canvas.Bind(wx.EVT_LEFT_DCLICK, self.on_dbl_click)

        self.panel = panel

        self._posture_switch_future = model.InstantaneousFuture()

        milling_angle_degrees = math.degrees(self.pm.milling_angle.value)
        self.panel.ctrl_milling_angle.SetValue(milling_angle_degrees)
        self.pm.current_posture.subscribe(self._on_current_posture, init=True)

        # Tilt field is in degrees, so convert from radians to integer degrees to prevent a lot of decimals from showing
        self.panel.ctrl_milling_angle.SetValueRange(*numpy.round(numpy.rad2deg(MILLING_RANGE)).astype(int))
        self.panel.ctrl_milling_angle.Bind(wx.EVT_COMMAND_ENTER, self._update_milling_angle)
        self.pm.milling_angle.subscribe(self._update_angle_controls)
        self.panel.btn_switch_milling.Bind(wx.EVT_BUTTON, self._move_to_milling_posture)
        self.panel.btn_switch_sem_imaging.Bind(wx.EVT_BUTTON, self._move_to_sem_posture)

        if Posture.TRENCHING in self.pm.postures:
            self.panel.ctrl_trenching_angle.Enable(False)  # To reflect the read-only state
            self.pm.trenching_angle.subscribe(self._update_angle_controls)
            self.panel.btn_switch_trenching.Bind(wx.EVT_BUTTON, self._move_to_trenching_posture)
        else:
            self.panel.btn_switch_trenching.Show(False)
            self.panel.ctrl_trenching_angle.Show(False)

        self._update_angle_controls()
        self.tab_data_model.streams.subscribe(self._remove_deleted_acquired_streams)
        self.fm_monitor_controller = FMMonitoringController(self, panel)
        main_data.is_milling.subscribe(self._show_milling_progress, init=True)

    @call_in_wx_main
    def _show_milling_progress(self, milling: bool) -> None:
        """Update the Workflow milling progress controls on the GUI thread.

        :param milling: Whether a milling workflow is active.
        """
        self.panel.show_milling_progress(milling)

    @call_in_wx_main
    def _on_view(self, view: guimod.StreamView) -> None:
        """Show view controls while keeping milling controls available during monitoring.

        :param view: Newly focused microscope or intensity view.
        """
        # is_fib_view = issubclass(view.stream_classes, FIBStream)
        is_fib_view = view == self.panel.vp_secom_br.view
        monitoring = self.tab_data_model.fmMonitoring.value
        milling_active = self.main_data.is_milling.value
        fm_view = view in (self.panel.vp_fm.view, self.panel.vp_fm_intensity.view)
        self.panel.fp_milling.Show((is_fib_view or monitoring or milling_active) and is_milling_enabled())
        # TODO: activate the corresponding channel on xtui

        self.tab_data_model.is_sem_active_view = view == self.panel.vp_secom_tl.view
        self.tab_data_model.is_fib_active_view = view == self.panel.vp_secom_tr.view
        self._update_current_stream(view)
        if hasattr(self, "_acquisition_controller"):
            txt = "ACQUIRE"
            if self.tab_data_model.is_sem_active_view:
                txt = "ACQUIRE SEM"
            if self.tab_data_model.is_fib_active_view:
                txt = "ACQUIRE FIB"
            self._acquisition_controller._panel.btn_cryosecom_acquire.SetLabel(txt)

        live = issubclass(view.stream_classes, LiveStream)
        self.panel.fp_secom_streams.Show(live and not fm_view)
        self.panel.fp_acquisitions.Show(live and not fm_view)
        self.panel.fp_automation.Show((not live or monitoring or milling_active) and is_milling_enabled())
        self.panel.fp_acquired.Show(not live and not fm_view)
        self.panel.Layout()

    def _update_current_stream(self, view) -> None:
        """
        Update the current live stream based on the focused view and update
        the ordering of the streams in the tab data model so that the focussed stream is first.
        :param view: the current focused view
        """
        if not hasattr(self, "sem_stream") or not hasattr(self, "fib_stream"):
            return

        if view == self.panel.vp_secom_tl.view:
            stream = self.sem_stream
        elif view == self.panel.vp_secom_tr.view:
            stream = self.fib_stream
        else:
            return

        streams = self.tab_data_model.streams.value
        if streams[0] is not stream:
            self.tab_data_model.streams.value = [stream] + [s for s in streams if s is not stream]

    @property
    def settingsbar_controller(self):
        return self._settingbar_controller

    @property
    def streambar_controller(self):
        return self._streambar_controller

    def _create_views(self, main_data: guimod.MainGUIData, viewports: tuple) -> collections.OrderedDict:
        """Create the four imaging views and two bottom monitoring views.

        :param main_data: Shared microscope hardware and state.
        :param viewports: Imaging viewports followed by fluorescence and plot viewports.
        :returns: View definitions for the viewport controller.
        """
        # The bottom monitoring panel is separate from the four imaging quadrants.
        vpv = collections.OrderedDict([
            (viewports[0],  # focused view
             {
                "cls": guimod.MicroscopeView,
                "stage": main_data.stage,
                "name": "SEM",
                "stream_classes": SEMStream,
              }),
            (viewports[1],
             {
                "cls": guimod.MicroscopeView,
                "name": "FIB",
                "stage": main_data.stage,
                "stream_classes": FIBStream,
              }),
            (viewports[2],
             {"name": "Overview",
              "cls": guimod.FeatureOverviewView,
              "stage": main_data.stage,
              "stream_classes": StaticStream,
              }),
            (viewports[3],
             {"name": "FeatureView",
              "stream_classes": StaticFIBStream,
              }),
            (viewports[4],
             {"name": "Live FM",
              "stream_classes": FluoMonitoringStream,
              }),
            (viewports[5],
             {"name": "FM intensity",
              "stream_classes": ROIIntensityStream,
              }),
        ])

        return vpv

    @call_in_wx_main
    def load_overview_data(self, data):
        # Create streams from data
        streams = data_to_static_streams(data)
        bbox = (None, None, None, None)  # ltrb in m
        for s in streams:
            s.name.value = "Overview " + s.name.value
            # Add the static stream to the streams list of the model and also to the overviewStreams to easily
            # distinguish between it and other acquired streams
            self.tab_data_model.overviewStreams.value.append(s)
            self.tab_data_model.streams.value.insert(0, s)
            self._acquired_stream_controller.showOverviewStream(s)

            # Compute the total bounding box
            try:
                s_bbox = s.getBoundingBox()
            except ValueError:
                continue  # Stream has no data (yet)
            if bbox[0] is None:
                bbox = s_bbox
            else:
                bbox = (min(bbox[0], s_bbox[0]), min(bbox[1], s_bbox[1]),
                        max(bbox[2], s_bbox[2]), max(bbox[3], s_bbox[3]))

        # Recenter to the new content only
        if bbox[0] is not None:
            self.panel.vp_secom_bl.canvas.fit_to_bbox(bbox)

        # sync overview streams with correlation tab
        if len(streams) > 0 and self.main_data.role == "meteor":
            correlation_tab = self.main_data.getTabByName(TabName.METEOR_CORRELATION)
            correlation_tab.correlation_controller.add_streams(streams)

    def add_overview_streams(self, streams: List[StaticStream]):
        """
        Show already created overview streams (eg, acquired in the Localization tab)
        in the Overview view. Must be called in the main GUI thread.
        :param streams: list of StaticStream to add as overview streams
        """
        # Prevent _remove_deleted_acquired_streams from being called while updating the lists
        self._stop_streams_subscriber()
        for s in streams:
            self.tab_data_model.overviewStreams.value.append(s)
            self.tab_data_model.streams.value.insert(0, s)
            self._acquired_stream_controller.showOverviewStream(s)
        self._start_streams_subscriber()

    @call_in_wx_main
    def _remove_deleted_acquired_streams(self, streams):
        """
        Filter out deleted acquired streams (features and overview) from their respective origin
        :param streams: list(Stream) updated list of tab streams
        """
        # Get all acquired streams from features list and overview streams
        acquired_streams = set()
        for feature in self.tab_data_model.main.features.value:
            acquired_streams.update(feature.streams.value)
        acquired_streams.update(self.tab_data_model.overviewStreams.value)

        unused_streams = acquired_streams.difference(set(streams))

        for st in unused_streams:
            if st in self.tab_data_model.overviewStreams.value:
                self.tab_data_model.overviewStreams.value.remove(st)
                # Remove from chamber tab too
                chamber_tab = self.main_data.getTabByName(TabName.CRYOSECOM_CHAMBER)
                chamber_tab.remove_overview_streams([st])

        # Update and save the used stream settings on acquisition
        if acquired_streams:
            self._streambar_controller.update_stream_settings()

    def _stop_streams_subscriber(self):
        self.tab_data_model.streams.unsubscribe(self._remove_deleted_acquired_streams)

    def _start_streams_subscriber(self):
        self.tab_data_model.streams.subscribe(self._remove_deleted_acquired_streams)

    def on_dbl_click(self, evt):

        active_canvas = evt.GetEventObject()
        logging.debug(f"mouse down event, canvas: {active_canvas}")

        if evt.AltDown():
            if not self._posture_switch_future.done():
                return
            # get the position of the mouse, convert to physical position
            pos = evt.GetPosition()
            p_pos = active_canvas.view_to_phys(pos, active_canvas.get_half_buffer_size())
            init_pos = self.fib_stream.raw[0].metadata[model.MD_POS]

            # Only take the "vertical" displacement, since horizontal displacement
            # is not desired for the coincidental alignment process.
            dy = p_pos[1] - init_pos[1]

            # invert dy if scan rotated.
            if numpy.isclose(self.main_data.ion_beam.rotation.value,
                                math.radians(180),
                                atol=1e-2):
                dy *= -1
                logging.debug("Scan rotation detected, inverting dy")
            target_pos = self.pm.stage.position.value.copy()
            for axis, shift in self.pm._transform_from_chamber_to_stage({"z": dy}).items():
                target_pos[axis] += shift
            if self.pm.get_current_posture(target_pos) not in FIBSEM_POSTURES:
                logging.warning("Vertical correction would leave the FIBSEM imaging area: %s", target_pos)
                return
            logging.info(f"Moving stage vertically by: {dy}")
            f = self.pm.sample_stage.moveRelChamberCoordinates({"z": dy})
            f.result()
            return

        # super event passthrough
        active_canvas.on_left_down(evt)

    @call_in_wx_main
    def _on_current_posture(self, posture: Posture) -> None:
        """
        Called when the posture is updated, enable the tab if position is in allowed imaging mode, disable otherwise
        :param posture: the current posture
        """
        guiutil.enable_tab_on_stage_position(
            tab=self,
            posture_manager=self.pm,
            target=FIBSEM_POSTURES,
            tooltip=f"FIBSEM tab is only available at {', '.join(FIBSEM_POSTURES)} postures"
        )
        if posture not in FIBSEM_POSTURES and hasattr(self, "fm_monitor_controller"):
            self.fm_monitor_controller.stop()
        self._update_angle_controls()
        # update the stage position buttons
        if self._posture_switch_future.done():
            self.panel.btn_switch_sem_imaging.Enable(posture in FIBSEM_POSTURES)
            self.panel.btn_switch_milling.Enable(posture in FIBSEM_POSTURES)
            self.panel.btn_switch_trenching.Enable(posture in FIBSEM_POSTURES)
            self.panel.lbl_trenching_angle.Show(posture == Posture.TRENCHING)
            self.panel.ctrl_trenching_angle.Show(posture == Posture.TRENCHING)

            if posture == Posture.SEM_IMAGING:
                self.panel.btn_switch_sem_imaging.SetValue(BTN_TOGGLE_COMPLETE)
            else:
                self.panel.btn_switch_sem_imaging.SetValue(BTN_TOGGLE_OFF)
            if posture == Posture.MILLING:
                self.panel.btn_switch_milling.SetValue(BTN_TOGGLE_COMPLETE)
            else:
                self.panel.btn_switch_milling.SetValue(BTN_TOGGLE_OFF)
            if posture == Posture.TRENCHING:
                self.panel.btn_switch_trenching.SetValue(BTN_TOGGLE_COMPLETE)
            else:
                self.panel.btn_switch_trenching.SetValue(BTN_TOGGLE_OFF)

            self.panel.Layout()

    def _update_milling_angle(self, evt: wx.Event):
        # update the metadata of the stage
        milling_angle = math.radians(self.panel.ctrl_milling_angle.GetValue())
        self.pm.milling_angle.value = milling_angle  # this will call the setter in the move posture manager and handle md update
        md = self.pm.get_posture_orientation(Posture.MILLING)
        stage_tilt = md["rx"]

        # if the tab isn't shown, we don't want to perform a move or change features
        if evt is None:
            return

        logging.debug(f"Updating existing feature positions with the updated milling angle ({math.degrees(milling_angle):.2f}°)")
        # NOTE: use stage_tilt, not milling_angle
        for feature in self.main_data.features.value:
            milling_position = feature.get_posture_position(Posture.MILLING)
            if milling_position is not None:
                milling_position["rx"] = stage_tilt
                feature.set_posture_position(Posture.MILLING, milling_position)


        current_posture = self.pm.get_current_posture()
        if current_posture == Posture.MILLING:
            # Normally this happens automatically when clicking the ProgressRadioButton, but since we are now not
            # clicking it, but still want to show progress, we set the progress state of the button manually.
            self.panel.btn_switch_milling.SetValue(BTN_TOGGLE_PROGRESS)
            self._move_to_milling_posture()
        elif current_posture == Posture.TRENCHING:
            self.panel.btn_switch_trenching.SetValue(BTN_TOGGLE_PROGRESS)
            self._move_to_trenching_posture()

    def _update_angle_controls(self, *args):
        """Update the visibility of the milling and trenching angle controls"""
        current_posture = self.pm.get_current_posture()
        angle = self.pm.milling_angle.value
        if current_posture in [Posture.MILLING, Posture.SEM_IMAGING]:
            rx = self.pm.calculate_stage_tilt(angle, Posture.MILLING)
            self.panel.ctrl_milling_angle.SetToolTip(f"A milling angle of {math.degrees(angle):.2f}° "
                                                     f"corresponds to a stage tilt of {math.degrees(rx):.2f}°")
        elif Posture.TRENCHING in self.pm.postures and current_posture == Posture.TRENCHING:
            self.panel.ctrl_milling_angle.SetToolTip("")
            rx = self.pm.calculate_stage_tilt(angle, Posture.TRENCHING)
            self.panel.ctrl_trenching_angle.SetValue(math.degrees(self.pm.trenching_angle.value))
            self.panel.ctrl_trenching_angle.SetToolTip(f"Stage tilt required to align the FIB perpendicular (90°) to "
                                                       f"the target milling angle:  {math.degrees(rx):.2f}°")

    def _move_to_milling_posture(self, *args):
        """Update the stage to move to the milling posture"""
        self._switch_posture(Posture.MILLING)

    def _move_to_sem_posture(self, *args):
        """Update the stage to move to the sem posture"""
        self._switch_posture(Posture.SEM_IMAGING)

    def _move_to_trenching_posture(self, *args):
        """Update the stage to move to the trenching posture"""
        self._switch_posture(Posture.TRENCHING)

    def _switch_posture(self, posture: Posture) -> None:
        """Show only the destination as in progress until the move finishes."""
        if not self._posture_switch_future.done():
            return
        for target, button in ((Posture.SEM_IMAGING, self.panel.btn_switch_sem_imaging),
                               (Posture.MILLING, self.panel.btn_switch_milling),
                               (Posture.TRENCHING, self.panel.btn_switch_trenching)):
            button.Enable(False)
            button.SetValue(BTN_TOGGLE_PROGRESS if target == posture else BTN_TOGGLE_OFF)
        self._posture_switch_future = self.pm.switch_posture(posture)
        self._posture_switch_future.add_done_callback(self._on_move_complete)

    @call_in_wx_main
    def _on_move_complete(self, future):
        try:
            future.result()
        except CancelledError:
            logging.info("Posture switch was cancelled")
        except Exception:
            logging.exception("Failed to switch posture")
        self._on_current_posture(self.pm.current_posture.value)

    def terminate(self) -> None:
        """Stop optical monitoring and beam streams before closing the tab."""
        self.fm_monitor_controller.terminate()
        self.main_data.is_milling.unsubscribe(self._show_milling_progress)
        self.pm.current_posture.unsubscribe(self._on_current_posture)
        # make sure the streams are stopped
        for s in self.tab_data_model.streams.value:
            s.is_active.value = False

    def Show(self, show: bool = True) -> None:
        """Release the optical hardware when leaving the outer FIBSEM tab.

        :param show: Whether the FIBSEM tab is visible.
        """
        if not show:
            self.fm_monitor_controller.stop()
        super().Show(show)

    @classmethod
    def get_display_priority(cls, main_data):
        if main_data.role == "meteor" and main_data.fibsem and LICENCE_FIBSEM_ENABLED:
            return 2
        else:
            return None
