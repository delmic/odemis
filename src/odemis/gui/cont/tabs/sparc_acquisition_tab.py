# -*- coding: utf-8 -*-

"""
@author: Rinze de Laat, Éric Piel, Philip Winkler, Victoria Mavrikopoulou,
         Anders Muskens, Bassim Lazem

Copyright © 2012-2022 Rinze de Laat, Éric Piel, Delmic

Handles the switch of the content of the main GUI tabs.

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
from typing import List

import wx

import odemis.acq.stream as acqstream
import odemis.gui.cont.acquisition as acqcont
import odemis.gui.cont.views as viewcont
import odemis.gui.model as guimod
from odemis import model
from odemis.acq import leech
from odemis.acq.stream import (
    AngularSpectrumStream,
    ARSettingsStream,
    CLSettingsStream,
    EMStream,
    MonochromatorSettingsStream,
    ScannedTemporalSettingsStream,
    SpectrumStream,
    TemporalSpectrumStream,
)
from odemis.gui.comp import popup
from odemis.gui.comp.sparc2_roi_manager_panel import Sparc2ROIManagerPanel
from odemis.gui.comp.view_selector import (
    VIEW_KIND_AR,
    VIEW_KIND_AR_SPECTRUM,
    VIEW_KIND_CHRONOGRAPH,
    VIEW_KIND_SEM,
    VIEW_KIND_SPECTRUM,
    VIEW_KIND_TEMPORAL_SPECTRUM,
)
from odemis.gui.comp.viewport import (
    MicroscopeViewport,
    PlotViewport,
    TemporalSpectrumViewport,
)
from odemis.gui.conf.data import get_stream_settings_config
from odemis.gui.cont.recipes import SparcRecipesController
from odemis.gui.cont.settings import (
    EBeamBlankerSettingsController,
    GunExciterSettingsController,
)
from odemis.gui.cont.stream_bar import SparcStreamsController
from odemis.gui.cont.tabs.tab import Tab
from odemis.gui.model import (
    TOOL_ACT_ZOOM_FIT,
    TOOL_NONE,
    TOOL_RECTANGLE,
    TOOL_ROI,
    TOOL_SPOT,
    TOOL_VIEW_LAYOUT,
)
from odemis.gui.util import call_in_wx_main


class SparcAcquisitionTab(Tab):
    def __init__(self, name, button, panel, main_frame, main_data):
        tab_data = guimod.SparcAcquisitionGUIData(main_data)
        # The ROI manager is only available on the SPARC2
        has_roi_manager = main_data.role == "sparc2"
        if has_roi_manager:
            # Tools to draw (TOOL_RECTANGLE) and edit (TOOL_ROI) the ROIs of the ROI manager.
            # Must be set before the viewports are created, as their canvas only creates the
            # overlays of the available tools.
            tab_data.tool.choices = tab_data.tool.choices | {TOOL_RECTANGLE, TOOL_ROI}
        super(SparcAcquisitionTab, self).__init__(name, button, panel, main_frame, tab_data)
        self.set_label("ACQUISITION")

        # Create the streams (first, as SEM viewport needs SEM concurrent stream):
        # * Spot SEM: live stream to set e-beam into spot mode
        # * SEM (concurrent): SEM stream used to store SEM settings for final acquisition.
        #           That's tab_data.semStream
        # * SEM (survey): live stream displaying the current SEM view (full FoV)
        # When one new stream is added, it actually creates two streams:
        # * XXXSettingsStream: for the live view and the settings
        # * MDStream: for the acquisition (view)
        tab_data.fovComp = main_data.ebeam
        # This stream is a bit tricky, because it will play (potentially)
        # simultaneously as another one, and it changes the SEM settings at
        # play and pause.
        # The stream controller takes care of turning on/off the stream when
        # another stream needs it, or the tool mode selects it.
        spot_stream = acqstream.SpotSEMStream("Spot", main_data.sed,
                                              main_data.sed.data, main_data.ebeam)
        tab_data.spotStream = spot_stream
        # TODO: add to tab_data.streams and move the handling to the stream controller?
        tab_data.spotPosition.subscribe(self._onSpotPosition)

        # TODO: when there is an active monochromator stream, copy its dwell time
        # to the spot stream (so that the dwell time is correct). Otherwise, use
        # 0.1s dwell time for the spot stream (affects only the refreshing of
        # position). => The goal is just to reset the dwell time after monochromator
        # is paused? There are easier ways.

        # the SEM acquisition simultaneous to the CCDs
        semcl_stream = acqstream.SEMStream(
            "Secondary electrons concurrent",
            main_data.sed,
            main_data.sed.data,
            main_data.ebeam
        )
        tab_data.semStream = semcl_stream
        tab_data.roa = semcl_stream.roi
        # Force the ROA to be defined by the user on first use
        tab_data.roa.value = model.UNDEFINED_ROI

        tab_data.driftCorrector = leech.AnchorDriftCorrector(semcl_stream.emitter,
                                                             semcl_stream.detector)

        # drift correction is disabled until a ROI is selected
        tab_data.driftCorrector.roi.value = model.UNDEFINED_ROI

        # To make sure the spot mode is stopped when the tab loses focus
        tab_data.streams.value.append(spot_stream)

        viewports = panel.pnl_sparc_grid.viewports

        for vp in viewports[:4]:
            assert(isinstance(vp, (MicroscopeViewport, PlotViewport, TemporalSpectrumViewport)))

        # Connect the views
        # TODO: make them different depending on the hardware available?
        #       If so, to what? Does having multiple SEM views help?
        vpv = collections.OrderedDict([
            (viewports[0],
             {"name": "SEM",
              "cls": guimod.ContentView,  # Center on content (instead of stage)
              "stage": main_data.stage,
              "stream_classes": (EMStream, CLSettingsStream),
              }),
            (viewports[1],
             {"name": "Angle-resolved",
              "stream_classes": ARSettingsStream,
              }),
            (viewports[2],
             {"name": "Spectrum",
              "stream_classes": SpectrumStream,
              }),
        ])

        # Depending on HW choose which viewport should initialized. We don't initialize viewports
        # which will never be needed.
        if main_data.streak_ccd:
            vpv[panel.vp_sparc_ts] = {
                "name": "Temporal Spectrum",
                "stream_classes": TemporalSpectrumStream,
            }
        if main_data.isAngularSpectrumSupported():
            vpv[panel.vp_sparc_as] = {
                "name": "AR Spectrum",
                "stream_classes": AngularSpectrumStream,
            }
        if main_data.monochromator or main_data.time_correlator:
            vpv[panel.vp_sparc_br] = {
                "name": "Temporal Intensity",
                "stream_classes": (MonochromatorSettingsStream, ScannedTemporalSettingsStream),
            }

        # Type of data of each viewport, to select the icon in the view menu.
        # Also covers the viewports connected later by plugins (eg, spectrum_raw).
        self._vp_kinds = {
            panel.vp_sparc_tl: VIEW_KIND_SEM,
            panel.vp_sparc_tr: VIEW_KIND_AR,
            panel.vp_sparc_bl: VIEW_KIND_SPECTRUM,
            panel.vp_sparc_ts: VIEW_KIND_TEMPORAL_SPECTRUM,
            panel.vp_sparc_as: VIEW_KIND_AR_SPECTRUM,
            panel.vp_sparc_br: VIEW_KIND_CHRONOGRAPH,
        }

        # At init, only the SEM view is visible. The other views are shown by the
        # ViewLayoutController, when a compatible stream is added.
        for vp in viewports:
            vp.Shown = vp is panel.vp_sparc_tl

        # Add connection to SEM hFoV if possible
        if main_data.ebeamControlsMag:
            vpv[viewports[0]]["fov_hw"] = main_data.ebeam
            viewports[0].canvas.fit_view_to_next_image = False

        self.view_controller = viewcont.ViewPortController(tab_data, panel, vpv)

        # Display the name of each view on its canvas, to tell them apart in the grid
        # (including the views added later by plugins)
        tab_data.views.subscribe(self._on_views, init=True)

        # Create Stream Bar Controller
        self._stream_controller = SparcStreamsController(
            tab_data,
            panel.pnl_sparc_streams,
            ignore_view=True,  # Show all stream panels, independent of any selected viewport
            view_ctrl=self.view_controller,
        )

        # The sem stream is always visible, so add it by default
        sem_stream_cont = self._stream_controller._add_sem_stream("Secondary electrons survey", main_data.sed, add_to_view=True)
        sem_stream_cont.stream_panel.show_remove_btn(False)
        sem_stream_cont.stream_panel.show_visible_btn(False)
        self.sem_stream = sem_stream_cont.stream

        # Set anchor region dwell time to the same value as the SEM survey
        self.sem_stream.emtDwellTime.subscribe(self._copyDwellTimeToAnchor, init=True)

        # Toolbar
        self.tb = self.panel.sparc_acq_toolbar
        for t in guimod.TOOL_ORDER:
            # The ROI tool is added together with the other ROI manager tools
            if t in tab_data.tool.choices and t != TOOL_ROI:
                self.tb.add_tool(t, tab_data.tool)
        if has_roi_manager:
            self.tb.add_tool(TOOL_RECTANGLE, tab_data.tool)
            self.tb.add_tool(TOOL_ROI, tab_data.tool)
        self.tb.add_tool(TOOL_ACT_ZOOM_FIT, self.view_controller.fitViewToContent)
        # TODO: autofocus tool if there is an ebeam-focus
        # View layout button: switch between one view and all the available views
        # (which depend on the streams present), and choose a view via its menu.
        self.tb.add_tool(TOOL_VIEW_LAYOUT, lambda evt: None)  # handled by the controller
        # While a stream not shown in the SEM view plays (eg, AR Spectrum), only the
        # SEM view and the view of that stream are displayed.
        self._view_layout_controller = viewcont.SparcViewLayoutController(
            tab_data,
            self.tb.get_button(TOOL_VIEW_LAYOUT),
            self._get_view_kind,
            main_view=panel.vp_sparc_tl.view,
        )

        tab_data.tool.subscribe(self.on_tool_change)

        # ROI manager, which lists the ROIs drawn in the SEM view
        if has_roi_manager:
            self._roi_manager = Sparc2ROIManagerPanel(
                panel.pnl_roi_manager,
                tab_data,
                main_frame,
                panel.btn_pnl_roi_manager,
                panel.btn_detach_roi_manager,
                panel.vp_sparc_tl.canvas,
                self.tb,
            )
        else:
            self._roi_manager = None
            panel.pnl_roi_manager_housing.Hide()
            panel.pnl_roi_manager.Hide()

        # Will show the e-beam "gun exciter" settings (for pulsed e-beam), if available, otherwise will do nothing
        self._gun_exciter_ctrl = GunExciterSettingsController(panel, tab_data)
        # Will show the (pulsed) ebeam blanker settings, if available, otherwise will do nothing
        # Note: both hardware may be present, but typically only one of them is used at a time
        self._ebeam_blanker_ctrl = EBeamBlankerSettingsController(panel, tab_data)

        if main_data.ebeam_blanker and main_data.streak_unit:
            main_data.ebeam_blanker.power.subscribe(self._on_ebeam_blanker)

        # FIXME
        # Display on the SEM live stream panel, the extra settings of the SEM concurrent stream
        # * Drift correction period
        # * Probe current activation & period (if supported)
        # * Scan stage (if supported)
        self.dc_period_ent = sem_stream_cont.add_setting_entry(
            "dcPeriod",
            tab_data.driftCorrector.period,
            None,  # component
            get_stream_settings_config()[acqstream.SEMStream]["dcPeriod"]
        )
        tab_data.driftCorrector.roi.subscribe(self._on_dc_roi, init=True)

        if main_data.pcd:
            # Create a "leech" that we can add/remove to the SEM stream
            self._pcd_acquirer = leech.ProbeCurrentAcquirer(main_data.pcd, main_data.pcd_sel)
            self.pcd_active_ent = sem_stream_cont.add_setting_entry(
                "pcdActive",
                tab_data.pcdActive,
                None,  # component
                get_stream_settings_config()[acqstream.SEMStream]["pcdActive"]
            )
            self.pcdperiod_ent = sem_stream_cont.add_setting_entry(
                "pcdPeriod",
                self._pcd_acquirer.period,
                None,  # component
                get_stream_settings_config()[acqstream.SEMStream]["pcdPeriod"]
            )
            # Drop the top border from the period entry to get it closer
            for si in sem_stream_cont.stream_panel.gb_sizer.GetChildren():
                if si.GetWindow() in (self.pcdperiod_ent.lbl_ctrl, self.pcdperiod_ent.value_ctrl):
                    si.Flag &= ~wx.TOP
            tab_data.pcdActive.subscribe(self._on_pcd_active, init=True)

        # add "Use scan stage" check box if scan_stage is present
        sstage = main_data.scan_stage
        if sstage:
            ssaxes = sstage.axes
            posc = {"x": sum(ssaxes["x"].range) / 2,
                    "y": sum(ssaxes["y"].range) / 2}
            # In case of a 'independent' scan stage, move the scan stage
            # to the center (so that scan has maximum range)
            if not main_data.stage or main_data.stage.name not in sstage.affects.value:
                sstage.moveAbs(posc)

            self.scan_stage_ent = sem_stream_cont.add_setting_entry(
                "useScanStage",
                tab_data.useScanStage,
                None,  # component
                get_stream_settings_config()[acqstream.SEMStream]["useScanStage"]
            )

            tab_data.useScanStage.subscribe(self._on_use_scan_stage, init=True)

            # draw the limits on the SEM view
            roi = (ssaxes["x"].range[0] - posc["x"],
                   ssaxes["y"].range[0] - posc["y"],
                   ssaxes["x"].range[1] - posc["x"],
                   ssaxes["y"].range[1] - posc["y"])
            panel.vp_sparc_tl.set_stage_limits(roi)

        # On the sparc-simplex, there is no alignment tab, so no way to check
        # the CCD temperature. => add it at the bottom of the SEM stream
        if main_data.role == "sparc-simplex" and model.hasVA(main_data.spectrometer, "temperature"):
            self._ccd_temp_ent = sem_stream_cont.add_setting_entry(
                "ccdTemperature",
                main_data.spectrometer.temperature,
                main_data.spectrometer,
                get_stream_settings_config()[acqstream.SEMStream]["ccdTemperature"]
            )

        main_data.is_acquiring.subscribe(self.on_acquisition)

        self._acquisition_controller = acqcont.SparcAcquiController(
            tab_data,
            panel,
            self._stream_controller
        )

        # Acquisition recipes
        self._recipes_controller = SparcRecipesController(
            tab_data,
            panel,
            self.sem_stream,
            self._stream_controller,
            self._acquisition_controller
        )

        # Force SEM view fit to content when magnification is updated
        if not main_data.ebeamControlsMag:
            main_data.ebeam.magnification.subscribe(self._onSEMMag)

    @property
    def streambar_controller(self):
        return self._stream_controller

    @property
    def acquisition_controller(self):
        return self._acquisition_controller

    def _get_view_kind(self, view: guimod.View) -> str:
        """
        :param view: one of the views of the tab
        :returns: the type of data displayed by the view (VIEW_KIND_*), or "" if unknown
        """
        try:
            vp = self.view_controller.get_viewport_by_view(view)
        except IndexError:
            return ""
        return self._vp_kinds.get(vp, "")

    @call_in_wx_main
    def _on_views(self, views: List[guimod.View]) -> None:
        """
        Display the name of each view on its canvas.
        :param views: all the views of the tab
        """
        for vp in self.view_controller.views_to_viewports(views):
            vp.show_view_name()

    def on_tool_change(self, tool):
        """ Ensure spot position is always defined when using the spot """
        if tool == TOOL_SPOT:
            # Put the spot position at a "good" place if not yet defined
            if self.tab_data_model.spotPosition.value == (None, None):
                roa = self.tab_data_model.roa.value
                if roa == model.UNDEFINED_ROI:
                    # If no ROA => just at the center of the FoV
                    pos = (0.5, 0.5)
                else:  # Otherwise => in the center of the ROI
                    pos = ((roa[0] + roa[2]) / 2, (roa[1] + roa[3]) / 2)

                self.tab_data_model.spotPosition.value = pos
            # TODO: reset the spot position as defined in the spec?
            # Too much reset for the user and not really helpful?

    def _onSpotPosition(self, pos):
        """
        Called when the spot position is changed (via the overlay)
        """
        if None not in pos:
            assert len(pos) == 2
            assert all(0 <= p <= 1 for p in pos)
            # Just use the same value for LT and RB points
            self.tab_data_model.spotStream.roi.value = (pos + pos)

    def _onSEMMag(self, mag):
        """
        Called when user enters a new SEM magnification
        """
        # Restart the stream and fit view to content when we get a new image
        cur_stream = self.tab_data_model.streams.value[0]
        ebeam = self.tab_data_model.main.ebeam
        if cur_stream.is_active.value and cur_stream.emitter is ebeam:
            # Restarting is nice because it will get a new image faster, but
            # the main advantage is that it avoids receiving one last image
            # with the old magnification, which would confuse fit_view_to_next_image.
            cur_stream.is_active.value = False
            cur_stream.is_active.value = True
        self.panel.vp_sparc_tl.canvas.fit_view_to_next_image = True

    @call_in_wx_main
    def on_acquisition(self, is_acquiring):
        # TODO: Make sure nothing can be modified during acquisition

        self._ebeam_blanker_ctrl.enable(not is_acquiring)
        self.tb.enable(not is_acquiring)
        # Changing the displayed view is still allowed during acquisition
        self.tb.enable_button(TOOL_VIEW_LAYOUT, True)
        if self._roi_manager:
            # The ROI tools are only enabled in some cases, so restore their state
            self._roi_manager.update_tools()
        self._recipes_controller.import_btn.Enable(not is_acquiring)
        self._recipes_controller.export_btn.Enable(not is_acquiring)
        self.panel.vp_sparc_tl.Enable(not is_acquiring)
        # TODO: Leave the canvas accessible, but only forbid moving the stage and
        # if the mpp changes, do not update the horizontalFoV of the e-beam.
        # For now, as a hack, we re-enable the legend to allow changing the merge
        # ratio between SEM and CL.
        if is_acquiring:
            self.panel.vp_sparc_tl.bottom_legend.Enable(True)

        self.panel.btn_sparc_change_file.Enable(not is_acquiring)

    def _copyDwellTimeToAnchor(self, dt):
        """
        Use the sem stream dwell time as the anchor dwell time
        """
        self.tab_data_model.driftCorrector.dwellTime.value = dt

    @call_in_wx_main
    def _on_pcd_active(self, active):
        acq_leeches = self.tab_data_model.semStream.leeches
        if active:
            # ensure the leech is present
            if self._pcd_acquirer not in acq_leeches:
                acq_leeches.append(self._pcd_acquirer)
        else:
            # ensure the leech is not present
            try:
                acq_leeches.remove(self._pcd_acquirer)
            except ValueError:
                pass

        self.pcdperiod_ent.lbl_ctrl.Enable(active)
        self.pcdperiod_ent.value_ctrl.Enable(active)

    def _on_use_scan_stage(self, use):
        if use:
            self.panel.vp_sparc_tl.show_stage_limit_overlay()
        else:
            self.panel.vp_sparc_tl.hide_stage_limit_overlay()

    @call_in_wx_main
    def _on_dc_roi(self, roi):
        """
        Called when the Anchor region changes.
        Used to enable/disable the drift correction period control
        """
        enabled = (roi != model.UNDEFINED_ROI)
        self.dc_period_ent.lbl_ctrl.Enable(enabled)
        self.dc_period_ent.value_ctrl.Enable(enabled)

        # The driftCorrector should be a leech iif drift correction is enabled
        dc = self.tab_data_model.driftCorrector
        sems = self.tab_data_model.semStream
        if enabled:
            if dc not in sems.leeches:
                self.tab_data_model.semStream.leeches.append(dc)
        else:
            try:
                sems.leeches.remove(dc)
            except ValueError:
                pass  # It was already not there

    @call_in_wx_main
    def _on_ebeam_blanker(self, blanked: bool) -> None:
        """
        Callback when the e-beam blanker is activated/deactivated. Used to protect the streak-cam
        as a lot more light could be emitted when unblanking the e-beam.
        :param blanked: True if the e-beam is (pulsed-)blanked, False if e-beam is active.
        """
        # Protect the streakcam in case the ebeam goes from blanked to unblanked, as suddenly a lot of light might be emitted
        if blanked:  # just changed to blanked => no danger
            return
        if not self.IsShown():
            return

        # Reset all the temporal spectrum stream settings to avoid hardware damage is playing, or
        # playing later
        streams_changed = False
        for s in self.tab_data_model.streams.value:
            if isinstance(s, TemporalSpectrumStream):
                if hasattr(s, "detMCPGain") and s.detMCPGain.value != 0:
                    s.detMCPGain.value = 0
                    streams_changed = True
                if hasattr(s, "detShutter") and not s.detShutter.value:
                    s.detShutter.value = True
                    streams_changed = True

        if streams_changed:
            popup.show_message(self.main_frame, "Streak camera protection",
                               message = "Temporal Spectrum stream settings were reset due to e-beam unblanking.",
                               level = logging.WARNING)

    @call_in_wx_main
    def on_hardware_protect(self) -> None:
        """
        Called when the detector protection is activated (eg, by pressing the "Pause" button)
        """
        # In practice, for now the only thing which is done by the MainGUIData is to protect the
        # streakcam, if there is one.
        # In addition to that we also pause the stream. This has two advantages:
        # * Some of the (other) detectors might also get protected when the acquisition is paused
        # * The TemporalSpectrumSettingsStream MCPGain and shutter values are not updated from the
        #   hardware state, so it's clearer to retain the value set by the user, but force them to
        #   play the stream again to set them again.
        if self.IsShown():
            self._stream_controller.pauseStreams()

    def Show(self, show=True):
        assert (show != self.IsShown())  # we assume it's only called when changed
        super(SparcAcquisitionTab, self).Show(show)
        if self._roi_manager:
            self._roi_manager.on_tab_show(show)

        # pause streams when not displayed
        if not show:
            self._stream_controller.pauseStreams()
            # Also stop the spot mode (as it's not useful for the spot mode to
            # restart without any stream playing when coming back, and special
            # care would be needed to restart the spotStream in this case)
            if self.tab_data_model.tool.value == TOOL_SPOT:
                self.tab_data_model.tool.value = TOOL_NONE

    def terminate(self):
        # make sure the streams are stopped
        for s in self.tab_data_model.streams.value:
            s.is_active.value = False

    @classmethod
    def get_display_priority(cls, main_data):
        # For SPARCs
        if main_data.role in ("sparc-simplex", "sparc", "sparc2"):
            return 1
        else:
            return None
