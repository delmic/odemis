# -*- coding: utf-8 -*-
"""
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

import csv
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import numpy
import wx

import odemis.gui.layout as layout
import odemis.gui.model as guimod
from odemis import dataio, model
from odemis.acq.feature import (
    FEATURE_ACTIVE,
    FEATURE_DEACTIVE,
    FEATURE_READY_TO_MILL,
    FEATURE_ROUGH_MILLED,
    CryoFeature,
    feature_decoder,
)
from odemis.acq.stream import StaticFIBStream
from odemis.acq.stream._fluo_monitor import DEFAULT_FM_MONITORING_ROI
from odemis.driver import simcam, simulated
from odemis.gui.comp.overlay.base import Vec
from odemis.gui.comp.viewport import FeatureOverviewViewport, LiveViewport
from odemis.gui.cont.cryo_project import load_project
from odemis.gui.cont.features import CryoFeatureController
from odemis.gui.cont.fm_monitor import FMMonitoringController
from odemis.gui.cont.milling import AutomatedMillingController, MillingTaskController
from odemis.gui.cont.tabs.fibsem_tab import FibsemTab
from odemis.gui.cont.views import ViewPortController
from odemis.gui.layout.components.panel_tab_fibsem import PnlTabFibsem


class PnlTabFibsemTest(unittest.TestCase):
    """Verify the pure-Python FIBSEM layout."""

    @classmethod
    def setUpClass(cls) -> None:
        """Create the wx application used by the layout tests."""
        cls.app = wx.App(False)

    @classmethod
    def tearDownClass(cls) -> None:
        """Destroy the wx application after the layout tests."""
        cls.app.Destroy()

    def setUp(self) -> None:
        """Create a fresh FIBSEM panel."""
        self.frame = wx.Frame(None)
        self.panel = PnlTabFibsem(self.frame)
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.panel, proportion=1, flag=wx.EXPAND)
        self.frame.SetSizer(sizer)
        self.frame.Maximize(True)
        self.frame.Show()
        self.fm_controller = None
        wx.Yield()

    def tearDown(self) -> None:
        """Drain callbacks before destroying the FIBSEM panel host frame."""
        wx.Yield()
        if self.fm_controller is not None:
            self.fm_controller.terminate()
            # Drain the existing canvases' delayed redraws before destroying their C++ objects.
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline:
                wx.Yield()
                time.sleep(0.01)
        self.frame.Destroy()
        wx.Yield()

    def _create_fm_monitoring(self) -> FMMonitoringController:
        """Connect actual simulated optical components to the monitoring UI.

        :returns: Controller using the bottom FIBSEM monitoring panel.
        """
        camera = simcam.Camera("camera", "ccd", "andorcam2-fake-clara.tiff", max_res=(128, 128))
        camera.updateMetadata({model.MD_OUT_WL: (500e-9, 550e-9), model.MD_ROTATION: 0.3,
                               model.MD_SHEAR: 0.05, model.MD_POS: (1e-3, 2e-3)})
        light = simulated.Light("light", "light", spectra=[(420e-9, 440e-9, 460e-9, 480e-9, 490e-9)])
        stage = simulated.Stage("stage", "stage", axes={"x", "y"})
        focus = simulated.Stage("optical focus", "focus", axes={"z"}, ranges={"z": (-0.01, 0.01)})
        self.addCleanup(camera.terminate)
        self.addCleanup(light.terminate)
        self.addCleanup(stage.terminate)
        self.addCleanup(focus.terminate)
        project = TemporaryDirectory()
        self.addCleanup(project.cleanup)
        main = SimpleNamespace(ccd=camera, light=light, light_filter=None, stage=stage,
                               focus=focus, opm=None,
                               posture_manager=None, debug=model.BooleanVA(False), hw_settings_config={},
                               is_milling=model.BooleanVA(False), is_acquiring=model.BooleanVA(False),
                               currentFeature=model.VigilantAttribute(None),
                               features=model.ListVA([]), overviews=model.ListVA([]),
                               tab=model.VigilantAttribute(SimpleNamespace(
                                   conf=SimpleNamespace(pj_last_path=Path(project.name)))))
        data = guimod.MicroscopyGUIData(main)
        data.fmMonitoring = model.BooleanVA(False)
        tab = FibsemTab.__new__(FibsemTab)
        tab.main_data, tab.tab_data_model, tab.panel = main, data, self.panel
        definitions = tab._create_views(main, self.panel.viewports)
        tab.view_controller = ViewPortController(data, self.panel, definitions)
        self.fm_controller = FMMonitoringController(tab, self.panel)
        main.is_milling.subscribe(tab._show_milling_progress, init=True)
        self.addCleanup(main.is_milling.unsubscribe, tab._show_milling_progress)
        self.fm_controller._toggle_monitoring(wx.CommandEvent())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            wx.Yield()
            if (self.fm_controller.stream.image.value is not None
                    and self.panel.vp_fm_intensity.canvas._data_buffer is not None
                    and self.panel.vp_fm._roi_overlay.get_physical_sel() is not None):
                break
            time.sleep(0.02)
        self.assertIsNotNone(self.fm_controller.stream.image.value)
        self.assertIsNotNone(self.panel.vp_fm_intensity.canvas._data_buffer)
        self.assertIsNotNone(self.panel.vp_fm._roi_overlay.get_physical_sel())
        return self.fm_controller

    def _send_fm_mouse(self, event_type: int, position: tuple[float, float]) -> None:
        """Send a native mouse gesture to the live FM canvas.

        :param event_type: wx mouse event type.
        :param position: Mouse position in viewport coordinates.
        """
        event = wx.MouseEvent(event_type)
        event.SetPosition(wx.Point(*(round(value) for value in position)))
        self.panel.vp_fm.canvas.GetEventHandler().ProcessEvent(event)

    def test_right_drag_moves_optical_focus_without_changing_roi(self):
        """Use Localization's focus gesture even when the mouse is over the ROI."""
        controller = self._create_fm_monitoring()
        canvas, overlay = self.panel.vp_fm.canvas, self.panel.vp_fm._roi_overlay
        canvas.fit_view_to_content(recenter=True)
        wx.Yield()
        canvas.update_drawing()
        before_roi = controller.stream.trackingRoi.value
        focus = controller._data.main.focus
        before_focus = focus.position.value["z"]
        start = (overlay.v_point1 + overlay.v_point3) / 2
        end = start + Vec(0, -40)
        for event_type, position in ((wx.wxEVT_RIGHT_DOWN, start), (wx.wxEVT_MOTION, end), (wx.wxEVT_RIGHT_UP, end)):
            self._send_fm_mouse(event_type, position)
        deadline = time.monotonic() + 2
        while focus.position.value["z"] == before_focus and time.monotonic() < deadline:
            wx.Yield()
            time.sleep(0.01)
        self.assertGreater(focus.position.value["z"], before_focus)
        self.assertEqual(controller.stream.trackingRoi.value, before_roi)

    def test_live_fm_click_focuses_view_with_roi_active(self):
        """Transfer focus from the trace, clearing its marker and retaining the ROI."""
        controller = self._create_fm_monitoring()
        before_roi = controller.stream.trackingRoi.value
        plot = self.panel.vp_fm_intensity.canvas
        plot.SetFocus()
        wx.Yield()
        plot.markline_overlay.val.value = (float(plot._data_buffer[0][-1]), None)
        for event_type in (wx.wxEVT_LEFT_DOWN, wx.wxEVT_LEFT_UP):
            self._send_fm_mouse(event_type, (5, 5))
        wx.Yield()
        self.assertIsNone(plot.markline_overlay.val.value)
        self.assertIs(controller._data.focussedView.value, self.panel.vp_fm.view)
        self.assertTrue(self.panel.vp_fm.HasFocus())
        self.assertEqual(controller.stream.trackingRoi.value, before_roi)
        self.assertIsNotNone(self.panel.vp_fm._roi_overlay.get_physical_sel())

    def test_reference_resolution_change_refits_after_stream_replacement(self):
        """Preserve manual zoom for equal dimensions and refit a differently sized replacement."""
        controller = self._create_fm_monitoring()
        controller.stop()
        view = self.panel.vp_secom_br.view
        frame = controller.stream.raw[0]
        first = StaticFIBStream("Reference", frame)
        view.addStream(first)
        view.stream_tree.getProjections()[0]._updateImage()
        wx.Yield()
        fitted_mpp = view.mpp.value
        view.mpp.value = fitted_mpp / 4
        view.lastUpdate.value = time.time()
        wx.Yield()
        self.assertAlmostEqual(view.mpp.value / (fitted_mpp / 4), 1, places=5)
        view.removeStream(first)
        view.addStream(StaticFIBStream("New reference", frame[::2, ::2]))
        view.stream_tree.getProjections()[0]._updateImage()
        wx.Yield()
        self.assertGreater(view.mpp.value, fitted_mpp / 4)
        self.assertLess(view.mpp.value, fitted_mpp)

    def test_feature_change_clears_trace_while_camera_stays_live(self):
        """Keep the image live while starting a fresh trace for another feature."""
        controller = self._create_fm_monitoring()
        controller.stream.recording.value = False
        controller._data.main.currentFeature.value = CryoFeature("Feature A", {}, {})
        controller.stream.intensity.append(controller.stream.raw[0], controller.stream.trackingRoi.value)
        self.assertEqual(len(controller.stream.intensity.get_history()), 1)
        controller._data.main.currentFeature.value = CryoFeature("Feature B", {}, {})
        self.assertEqual(len(controller.stream.intensity.get_history()), 0)
        self.assertTrue(controller.stream.is_active.value)

    def test_feature_switch_restores_each_monitoring_roi(self):
        """Keep independently edited ROI positions and dimensions for each feature."""
        controller = self._create_fm_monitoring()
        first, second = CryoFeature("Feature A", {}, {}), CryoFeature("Feature B", {}, {})
        controller._data.main.features.value = [first, second]
        controller._data.main.currentFeature.value = first
        controller.stream.trackingRoi.value = (0.1, 0.2, 0.4, 0.6)
        controller._data.main.currentFeature.value = second
        self.assertEqual(controller.stream.trackingRoi.value, DEFAULT_FM_MONITORING_ROI)
        controller.stream.trackingRoi.value = (0.5, 0.4, 0.9, 0.8)
        controller._data.main.currentFeature.value = first
        self.assertEqual(controller.stream.trackingRoi.value, (0.1, 0.2, 0.4, 0.6))
        controller._data.main.currentFeature.value = second
        self.assertEqual(controller.stream.trackingRoi.value, (0.5, 0.4, 0.9, 0.8))
        controller.terminate()
        saved = load_project(controller._data.main.tab.value.conf.pj_last_path)["features"]
        self.assertEqual([feature_decoder(item).fm_monitoring_roi.value for item in saved],
                         [first.fm_monitoring_roi.value, second.fm_monitoring_roi.value])

    def test_completed_steps_save_unique_feature_traces(self):
        """Save raw FM frames, plots, and samples per stage without replacing earlier exports."""
        controller = self._create_fm_monitoring()
        controller.stream.recording.value = False
        feature = CryoFeature("Feature A", {}, {})
        controller._data.main.currentFeature.value = feature
        controller.stream.trackingRoi.value = (0.1, 0.2, 0.4, 0.6)
        controller.stream.intensity.append(controller.stream.raw[0], controller.stream.trackingRoi.value)
        frame = controller.stream.raw[0].copy()
        frame.metadata[model.MD_ACQ_DATE] += 0.125
        controller.stream.intensity.append(frame, controller.stream.trackingRoi.value)
        samples = controller.stream.intensity.get_history()
        with TemporaryDirectory() as output:
            feature.path = output
            for step in ("Rough Milling 01", "Rough Milling 02", "Rough Milling 02"):
                controller.save_step(feature, step)
            images = list(Path(output).glob("*.ome.tiff"))
            self.assertEqual(len(images), 3)
            saved = dataio.find_fittest_converter(str(images[0])).read_data(str(images[0]))[0]
            self.assertEqual(saved.squeeze().shape, frame.shape)
            self.assertEqual(saved.dtype, frame.dtype)
            self.assertIn(model.MD_ACQ_DATE, saved.metadata)
            self.assertEqual(saved.metadata[model.MD_EXTRA_SETTINGS]["FM monitoring"]["ROI"][0],
                             list(controller.stream.trackingRoi.value))
            files = list(Path(output).glob("*.png"))
            self.assertEqual(len(files), 3)
            self.assertEqual(len(list(Path(output).glob("*.csv"))), 3)
            filename = files[0]
            self.assertTrue(wx.Image(str(filename), wx.BITMAP_TYPE_PNG).IsOk())
            with filename.with_suffix(".csv").open(newline="", encoding="utf-8") as source:
                rows = list(csv.DictReader(source))
            numpy.testing.assert_array_equal(
                [[float(row["mean_roi_intensity_au"]), float(row["timestamp_unix_s"])] for row in rows], samples)
            for row, sample in zip(rows, samples):
                acquired = datetime.fromisoformat(row["acquisition_time"])
                self.assertIsNotNone(acquired.tzinfo)
                self.assertAlmostEqual(acquired.timestamp(), sample[1], places=5)
            numpy.testing.assert_array_equal(controller.stream.intensity.get_history(), samples)

    def test_completed_step_saves_fm_image_without_trace_samples(self):
        """Keep the image export available when intensity recording has been paused."""
        controller = self._create_fm_monitoring()
        controller.stream.recording.value = False
        feature = CryoFeature("Feature A", {}, {})
        controller._data.main.currentFeature.value = feature
        with TemporaryDirectory() as output:
            feature.path = output
            controller.save_step(feature, "Polishing 01")
            self.assertEqual(len(list(Path(output).glob("*.ome.tiff"))), 1)
            self.assertFalse(list(Path(output).glob("*.csv")))

    def test_trace_export_failure_is_reported_without_raising(self):
        """Report an unwritable feature destination without interrupting milling."""
        controller = self._create_fm_monitoring()
        controller.stream.recording.value = False
        feature = CryoFeature("Feature A", {}, {})
        controller._data.main.currentFeature.value = feature
        controller.stream.intensity.append(controller.stream.raw[0], controller.stream.trackingRoi.value)
        with TemporaryDirectory() as output:
            destination = Path(output) / "existing-file"
            destination.touch()
            feature.path = str(destination)
            with self.assertLogs(level="ERROR"):
                controller.save_step(feature, "Polishing 01")
        wx.Yield()
        self.assertIn("Could not save FM trace", self.panel.lbl_fm_status.GetLabel())

    def _wait_for_trace_load(self) -> None:
        """Drain GUI callbacks until the selected CSV has finished loading."""
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            wx.Yield()
            if self.fm_controller._trace_future is None:
                break
            time.sleep(0.01)
        self.assertIsNone(self.fm_controller._trace_future)

    def test_milling_autostart_requires_visible_monitoring(self):
        """Start the camera at milling onset only when its monitoring panel is visible."""
        controller = self._create_fm_monitoring()
        controller.stop()
        for visible in (False, True):
            with self.subTest(visible=visible):
                controller._data.fmMonitoring.value = visible
                controller._data.main.is_milling.value = True
                wx.Yield()
                self.assertEqual(controller.stream.should_update.value, visible)
                self.assertEqual(controller.stream.is_active.value, visible)
                controller._data.main.is_milling.value = False
                wx.Yield()

    def test_workflow_completion_keeps_monitoring_and_shows_saved_trace(self):
        """Keep the image live while reviewing the final completed stage after milling."""
        controller = self._create_fm_monitoring()
        controller.stream.recording.value = False
        with TemporaryDirectory() as output:
            feature = CryoFeature("Feature A", {}, {})
            feature.path = output
            controller._data.main.currentFeature.value = feature
            controller._data.main.is_milling.value = True
            controller.start_feature(feature)
            wx.Yield()
            controller.stream.intensity.append(controller.stream.raw[0], controller.stream.trackingRoi.value)
            samples = controller.stream.intensity.get_history()
            controller.save_step(feature, "Polishing 01")
            controller._data.main.is_milling.value = False
            self._wait_for_trace_load()
            self.assertTrue(controller.stream.is_active.value)
            self.assertTrue(controller.stream.should_update.value)
            viewport = self.panel.vp_fm_intensity
            self.assertEqual(viewport.trace_label.GetLabel(), "Feature A - Saved")
            self.assertIn("Polishing 01", viewport.trace_selector.GetStringSelection())
            numpy.testing.assert_array_equal(viewport.canvas._data_buffer[1], samples[:, 0])
            controller._data.main.is_milling.value = True
            wx.Yield()
            self.assertEqual(viewport.trace_selector.GetStringSelection(), "Live")
            self.assertTrue(controller.stream.is_active.value)

    def test_feature_selection_loads_saved_stages_without_changing_live_samples(self):
        """Review persisted stages and return to the independent live recording buffer."""
        controller = self._create_fm_monitoring()
        controller.stream.recording.value = False
        with TemporaryDirectory() as output:
            first = Path(output) / "Feature-A-Rough-Milling-01-FM-intensity-2026-12-16T15:00-001.csv"
            latest = Path(output) / "Feature-A-Polishing-01-FM-intensity-2026-12-16T15:10-001.csv"
            samples = numpy.array(((10, 1700000000), (8, 1700000200)), dtype=float)
            controller._write_samples(first, samples)
            controller._write_samples(latest, samples + (5, 500))
            feature = CryoFeature("Feature A", {}, {})
            feature.path = output
            controller._data.main.currentFeature.value = feature
            self._wait_for_trace_load()
            viewport = self.panel.vp_fm_intensity
            self.assertIn("Polishing 01", viewport.trace_selector.GetStringSelection())
            self.assertEqual(viewport.hrange.value, (1700000500, 1700000700))
            viewport.trace_selector.SetFocus()
            viewport.trace_selector.SetSelection(2)
            viewport.trace_selector.GetEventHandler().ProcessEvent(wx.CommandEvent(wx.wxEVT_COMBOBOX))
            self._wait_for_trace_load()
            self.assertIs(wx.Window.FindFocus(), viewport.canvas)
            frame = controller.stream.raw[0].copy()
            frame[:] = 42
            controller.stream.intensity.append(frame, controller.stream.trackingRoi.value)
            controller.stream.intensity._updateImage()
            wx.Yield()
            numpy.testing.assert_array_equal(viewport.canvas._data_buffer[1], samples[:, 0])
            self.assertFalse(self.panel.btn_fm_reset.Enabled)
            viewport.trace_selector.SetFocus()
            viewport.trace_selector.SetSelection(0)
            viewport.trace_selector.GetEventHandler().ProcessEvent(wx.CommandEvent(wx.wxEVT_COMBOBOX))
            wx.Yield()
            self.assertIs(wx.Window.FindFocus(), viewport.canvas)
            numpy.testing.assert_array_equal(viewport.canvas._data_buffer[1], (42,))
            self.assertTrue(self.panel.btn_fm_reset.Enabled)
            self.assertTrue(controller.stream.is_active.value)

    def test_feature_switch_ignores_outdated_trace_load(self):
        """Discard an older CSV request when another feature is selected during loading."""
        controller = self._create_fm_monitoring()
        gate = threading.Event()
        self.addCleanup(gate.set)
        controller._trace_executor.submit(gate.wait, 3)
        with TemporaryDirectory() as output:
            for name, value in (("Feature A", 10), ("Feature B", 20)):
                feature = CryoFeature(name, {}, {})
                directory = Path(output) / name
                directory.mkdir()
                feature.path = str(directory)
                filename = directory / "Polishing-01-FM-intensity-2026-12-16T15:00-001.csv"
                controller._write_samples(filename, numpy.array(((value, 1700000000),)))
                controller._data.main.currentFeature.value = feature
                wx.Yield()
            gate.set()
            self._wait_for_trace_load()
            viewport = self.panel.vp_fm_intensity
            self.assertEqual(viewport.trace_label.GetLabel(), "Feature B - Saved")
            numpy.testing.assert_array_equal(viewport.canvas._data_buffer[1], (20,))

    def test_roi_resize_stays_inside_rotated_image(self):
        """Stop a corner resize at the camera bounds despite image rotation and shear."""
        controller = self._create_fm_monitoring()
        controller.stop()
        canvas, overlay = self.panel.vp_fm.canvas, self.panel.vp_fm._roi_overlay
        canvas.fit_view_to_content(recenter=True)
        wx.Yield()
        canvas.update_drawing()
        before = controller.stream.trackingRoi.value
        center = (overlay.v_point1 + overlay.v_point3) / 2
        self._send_fm_mouse(wx.wxEVT_LEFT_DOWN, center)
        self._send_fm_mouse(wx.wxEVT_LEFT_UP, center)
        start = overlay.v_point3
        end = start + (overlay.v_point3 - overlay.v_point1) * 10
        for event_type, position in ((wx.wxEVT_LEFT_DOWN, start), (wx.wxEVT_MOTION, end), (wx.wxEVT_LEFT_UP, end)):
            self._send_fm_mouse(event_type, position)
        numpy.testing.assert_allclose(controller.stream.trackingRoi.value, before[:2] + (1, 1), atol=1e-6)

    def test_roi_cannot_shrink_below_one_pixel(self):
        """Keep a nonempty measurement area when a corner crosses the opposite corner."""
        controller = self._create_fm_monitoring()
        controller.stop()
        canvas, overlay = self.panel.vp_fm.canvas, self.panel.vp_fm._roi_overlay
        canvas.fit_view_to_content(recenter=True)
        wx.Yield()
        canvas.update_drawing()
        center = (overlay.v_point1 + overlay.v_point3) / 2
        self._send_fm_mouse(wx.wxEVT_LEFT_DOWN, center)
        self._send_fm_mouse(wx.wxEVT_LEFT_UP, center)
        start = overlay.v_point3
        end = overlay.v_point1 - (overlay.v_point3 - overlay.v_point1)
        for event_type, position in ((wx.wxEVT_LEFT_DOWN, start), (wx.wxEVT_MOTION, end), (wx.wxEVT_LEFT_UP, end)):
            self._send_fm_mouse(event_type, position)
        roi = controller.stream.trackingRoi.value
        numpy.testing.assert_allclose(numpy.subtract(roi[2:], roi[:2]),
                                      (1 / controller.stream.raw[0].shape[1], 1 / controller.stream.raw[0].shape[0]))

    def test_roi_drag_stays_inside_image_and_preserves_size(self):
        """Clamp a dragged ROI at the image boundary without changing its dimensions."""
        controller = self._create_fm_monitoring()
        controller.stop()
        canvas, overlay = self.panel.vp_fm.canvas, self.panel.vp_fm._roi_overlay
        canvas.fit_view_to_content(recenter=True)
        wx.Yield()
        canvas.update_drawing()
        before = controller.stream.trackingRoi.value
        start = (overlay.v_point1 + overlay.v_point3) / 2
        end = start + (overlay.v_point3 - overlay.v_point1) * 10
        for event_type, position in ((wx.wxEVT_LEFT_DOWN, start), (wx.wxEVT_MOTION, end), (wx.wxEVT_LEFT_UP, end)):
            self._send_fm_mouse(event_type, position)
        roi = controller.stream.trackingRoi.value
        numpy.testing.assert_allclose(numpy.subtract(roi[2:], roi[:2]), numpy.subtract(before[2:], before[:2]))
        self.assertTrue(all(0 <= value <= 1 for value in roi))
        numpy.testing.assert_allclose(roi[2:], (1, 1))

    def test_dragging_roi_updates_intensity_before_release(self):
        """Measure the moving rectangle before the mouse button is released."""
        controller = self._create_fm_monitoring()
        controller.stop()
        stream = controller.stream
        stream.intensity.reset()
        frame = stream.raw[0].copy()
        frame[:] = numpy.arange(frame.shape[1])[None, :]
        frame.metadata[model.MD_ACQ_DATE] = 100
        stream._onNewData(stream._detector.data, frame)
        before_roi, before_mean = stream.trackingRoi.value, stream.intensity.currentMean.value
        canvas = self.panel.vp_fm.canvas
        canvas.fit_view_to_content(recenter=True)
        canvas.SetFocus()
        wx.Yield()
        canvas.update_drawing()
        overlay = self.panel.vp_fm._roi_overlay
        start = (overlay.v_point1 + overlay.v_point3) / 2
        end = start + Vec(40, 0)
        self._send_fm_mouse(wx.wxEVT_LEFT_DOWN, start)
        try:
            self._send_fm_mouse(wx.wxEVT_MOTION, end)
            self.assertTrue(overlay.left_dragging)
            self.assertNotEqual(stream.trackingRoi.value, before_roi)
            frame = frame.copy()
            frame.metadata[model.MD_ACQ_DATE] = 101
            stream._onNewData(stream._detector.data, frame)
            self.assertNotEqual(stream.intensity.currentMean.value, before_mean)
        finally:
            self._send_fm_mouse(wx.wxEVT_LEFT_UP, end)

    def test_controller_widget_api_and_initial_state(self) -> None:
        """Expose controller controls with their expected initial state."""
        attributes = (
            "secom_toolbar",
            "lbl_secom_view_all",
            "btn_secom_view_all",
            "lbl_secom_view_tl",
            "btn_secom_view_tl",
            "lbl_secom_view_tr",
            "btn_secom_view_tr",
            "lbl_secom_view_bl",
            "btn_secom_view_bl",
            "lbl_secom_view_br",
            "btn_secom_view_br",
            "btn_log",
            "pnl_secom_grid",
            "vp_secom_tl",
            "vp_secom_tr",
            "vp_secom_bl",
            "vp_secom_br",
            "scr_win_right",
            "btn_delete_feature",
            "cmb_features",
            "btn_create_move_feature",
            "cmb_feature_status",
            "btn_go_to_feature",
            "btn_feature_save_position",
            "btn_switch_sem_imaging",
            "btn_switch_milling",
            "ctrl_milling_angle",
            "fp_settings_secom_optical",
            "fp_secom_streams",
            "pnl_secom_streams",
            "fp_acquisitions",
            "streams_chk_list",
            "chkbox_save_acquisition",
            "txt_filename",
            "btn_cryosecom_change_file",
            "btn_cryosecom_acquire",
            "txt_cryosecom_est_time",
            "gauge_cryosecom_acq",
            "txt_cryosecom_left_time",
            "btn_cryosecom_acqui_cancel",
            "btn_acquire_all",
            "btn_acquire_overview",
            "btn_tdct",
            "fp_acquired",
            "pnl_cryosecom_acquired",
            "fp_automation",
            "workflow_features_chk_list",
            "workflow_task_chk_list",
            "chk_beams_off",
            "btn_run_automated_milling",
            "txt_automated_milling_est_time",
            "gauge_automated_milling",
            "txt_automated_milling_left_time",
            "btn_automated_milling_cancel",
            "txt_automated_milling_status",
            "fp_milling",
            "milling_task_chk_list",
            "chk_move_all_patterns",
            "btn_snap_patterns_to_feature",
            "pnl_patterns",
        )

        for attribute in attributes:
            with self.subTest(attribute=attribute):
                self.assertTrue(hasattr(self.panel, attribute))

        self.assertEqual(
            self.panel.pnl_secom_grid.viewports,
            (
                self.panel.vp_secom_tl,
                self.panel.vp_secom_tr,
                self.panel.vp_secom_bl,
                self.panel.vp_secom_br,
            ),
        )
        self.assertIsInstance(self.panel.vp_secom_tl, LiveViewport)
        self.assertIsInstance(self.panel.vp_secom_tr, LiveViewport)
        self.assertIsInstance(
            self.panel.vp_secom_bl,
            FeatureOverviewViewport,
        )
        self.assertIsInstance(self.panel.vp_secom_br, LiveViewport)
        self.assertFalse(self.panel.txt_cryosecom_est_time.IsShown())
        self.assertFalse(self.panel.txt_cryosecom_left_time.IsShown())
        self.assertEqual(
            self.panel.chk_move_all_patterns.GetForegroundColour(),
            wx.Colour(layout.theme.text_primary),
        )
        self.assertTrue(self.panel.chk_move_all_patterns.GetValue())
        self.assertFalse(self.panel.chk_beams_off.IsChecked())
        self.assertTrue(self.panel.milling_task_chk_list.GetWindowStyleFlag() & wx.LB_EXTENDED)
        self.assertTrue(self.panel.workflow_features_chk_list.GetWindowStyleFlag() & wx.LB_EXTENDED)
        selection_tip = self.panel.milling_task_chk_list.GetToolTipText()
        self.assertIn("Ctrl+click: select multiple", selection_tip)
        self.assertEqual(
            self.panel.btn_snap_patterns_to_feature.GetLabel(),
            "Recenter on Feature",
        )
        self.assertEqual(self.panel.gauge_cryosecom_acq.GetRange(), 100)
        self.assertEqual(self.panel.gauge_automated_milling.GetRange(), 100)

    def _create_automation_controller(self) -> AutomatedMillingController:
        """Connect real feature models to the panel without microscope hardware.

        :returns: Controller for feature selection and automated milling.
        """
        self.features = [CryoFeature(f"Feature {i}", {}, {}, milling_tasks={}) for i in range(3)]
        for feature in self.features:
            feature.status.value = FEATURE_READY_TO_MILL
        self.main = SimpleNamespace(
            features=model.ListVA(self.features),
            currentFeature=model.VigilantAttribute(self.features[0]),
            is_acquiring=model.BooleanVA(False),
        )
        tab_data = SimpleNamespace(main=self.main)
        milling_controller = MillingTaskController.__new__(MillingTaskController)
        milling_controller._tab_data = tab_data
        milling_controller._panel = self.panel
        milling_controller.selected_tasks = model.ListVA([])
        milling_controller.valid_patterns = model.BooleanVA(False)
        tab = SimpleNamespace(milling_task_controller=milling_controller)
        self.controller = AutomatedMillingController(tab_data, self.panel, tab)
        wx.Yield()
        return self.controller

    def test_workflow_step_interaction_clears_highlight_without_changing_checks(self) -> None:
        """Keep the original checklist while discarding its row-selection state."""
        self._create_automation_controller()
        task_list = self.panel.workflow_task_chk_list
        task_list.Check(0, False)
        for event_type in (wx.wxEVT_LISTBOX, wx.wxEVT_CHECKLISTBOX):
            task_list.SetSelection(0)
            event = wx.CommandEvent(event_type, task_list.GetId())
            event.SetInt(0)
            task_list.GetEventHandler().ProcessEvent(event)

            self.assertEqual(task_list.GetSelection(), wx.NOT_FOUND)
            self.assertEqual(list(task_list.GetCheckedItems()), [1])

    def _send_feature_selection(self, indices) -> None:
        """Dispatch a native selection event after setting the highlighted rows."""
        feature_list = self.panel.workflow_features_chk_list
        feature_list.SetSelection(wx.NOT_FOUND)
        for index in indices:
            feature_list.SetSelection(index)
        event = wx.CommandEvent(wx.wxEVT_LISTBOX, feature_list.GetId())
        event.SetInt(indices[-1] if indices else wx.NOT_FOUND)
        feature_list.GetEventHandler().ProcessEvent(event)
        wx.Yield()

    def _send_feature_key(self, key: int, control: bool = False) -> None:
        """Call the feature keyboard handler with a mocked input event.

        :param key: Key code delivered to the handler.
        :param control: Whether the Control modifier is pressed.
        """
        event = Mock()
        event.GetKeyCode.return_value = key
        event.ControlDown.return_value = control
        self.controller._on_feature_key_down(event)
        wx.Yield()

    def test_dropdown_navigation_replaces_bulk_selection(self) -> None:
        """Changing or reselecting the active dropdown feature restores one preview."""
        self._create_automation_controller()
        feature_list = self.panel.workflow_features_chk_list
        feature_list.Check(1, False)
        dropdown = self.panel.cmb_features
        dropdown.Clear()
        for feature in self.features:
            dropdown.Append(feature.name.value, feature)
        feature_controller = CryoFeatureController.__new__(CryoFeatureController)
        feature_controller._tab_data_model = self.controller._tab_data
        feature_controller._panel = self.panel
        dropdown.Bind(wx.EVT_COMBOBOX, feature_controller._on_cmb_features_change)

        for index in (1, 2):
            self._send_feature_selection([2])
            self._send_feature_selection([0, 1, 2])
            dropdown.SetSelection(index)
            event = wx.CommandEvent(wx.wxEVT_COMBOBOX, dropdown.GetId())
            dropdown.GetEventHandler().ProcessEvent(event)
            wx.Yield()

            self.assertIs(self.main.currentFeature.value, self.features[index])
            self.assertEqual(list(feature_list.GetSelections()), [index])
            self.assertEqual(list(feature_list.GetCheckedItems()), [0, 2])
            self.assertFalse(self.panel.pnl_milling_selection_hint.IsShown())

    def test_feature_removal_keeps_selection_valid(self) -> None:
        """Keep an active feature while any remain, and clear it after the last deletion."""
        self._create_automation_controller()
        self._send_feature_selection([2])
        self.main.features.value = self.features[:2]
        wx.Yield()
        self.assertIs(self.main.currentFeature.value, self.features[0])
        self.assertEqual(list(self.panel.workflow_features_chk_list.GetSelections()), [0])

        self.main.features.value = []
        wx.Yield()
        self.assertIsNone(self.main.currentFeature.value)
        self.assertEqual(self.panel.workflow_features_chk_list.GetCount(), 0)

    def test_new_feature_is_checked_and_selected(self) -> None:
        """Queue a new Active feature and preserve check choices as it is prepared."""
        self._create_automation_controller()
        feature_list = self.panel.workflow_features_chk_list
        feature_list.Check(1, False)
        self._send_feature_selection([0, 1])
        feature = CryoFeature("New feature", {}, {}, milling_tasks={})
        self.main.features.value.append(feature)
        self.main.currentFeature.value = feature
        wx.Yield()

        self.assertEqual(feature.status.value, FEATURE_ACTIVE)
        self.assertEqual(list(feature_list.GetSelections()), [3])
        self.assertEqual(list(feature_list.GetCheckedItems()), [0, 2, 3])
        self.assertFalse(self.panel.pnl_milling_selection_hint.IsShown())

        feature.status.value = FEATURE_READY_TO_MILL
        wx.Yield()
        self.assertEqual(list(feature_list.GetCheckedItems()), [0, 2, 3])

        feature_list.Check(3, False)
        feature.status.value = FEATURE_ROUGH_MILLED
        wx.Yield()
        self.assertEqual(list(feature_list.GetCheckedItems()), [0, 2])

    def test_status_refresh_preserves_bulk_highlights_checks_and_active_feature(self) -> None:
        """Refreshing labels keeps the active feature separate from bulk row selection."""
        self._create_automation_controller()
        feature_list = self.panel.workflow_features_chk_list
        feature_list.Check(1, False)
        self._send_feature_selection([2])
        self._send_feature_selection([0, 1])

        self.features[0].status.value = FEATURE_ROUGH_MILLED
        wx.Yield()

        self.assertEqual(list(feature_list.GetCheckedItems()), [0, 2])
        self.assertEqual(list(feature_list.GetSelections()), [0, 1])
        self.assertIs(self.main.currentFeature.value, self.features[2])
        self.assertTrue(self.panel.pnl_milling_selection_hint.IsShown())
        self.assertIn(FEATURE_ROUGH_MILLED, feature_list.GetString(0))

    def test_status_refresh_preserves_progress_during_acquisition(self):
        """Status notifications keep acquisition progress until validation can resume."""
        self._create_automation_controller()
        self.main.is_acquiring.value = True
        self.panel.txt_automated_milling_status.SetLabel("Rough milling Feature 0")
        self.features[0].status.value = FEATURE_ROUGH_MILLED
        wx.Yield()
        self.assertEqual(self.panel.txt_automated_milling_status.GetLabel(), "Rough milling Feature 0")

        self.main.is_acquiring.value = False
        self.features[0].status.value = FEATURE_READY_TO_MILL
        wx.Yield()
        self.assertEqual(self.panel.txt_automated_milling_status.GetLabel(), "")

    def test_checking_discarded_feature_shows_inline_explanation(self):
        """Reject a discarded feature's checkbox and explain why beside the button."""
        controller = self._create_automation_controller()
        self.features[0].status.value = FEATURE_DEACTIVE
        wx.Yield()
        feature_list = self.panel.workflow_features_chk_list
        feature_list.Check(0, True)
        event = wx.CommandEvent(wx.wxEVT_CHECKLISTBOX, feature_list.GetId())
        event.SetInt(0)

        controller._update_checked_features(event)

        self.assertFalse(feature_list.IsChecked(0))
        self.assertEqual(self.panel.txt_automated_milling_status.GetLabel(),
                         "Feature 0 is discarded and cannot be queued for milling.")

    def test_ctrl_a_and_space_keep_bulk_selection_separate_from_active_feature(self) -> None:
        """Ctrl+A highlights rows; Space changes their checks; both preserve the active feature."""
        self._create_automation_controller()
        feature_list = self.panel.workflow_features_chk_list
        feature_list.Check(1, False)
        self._send_feature_selection([2])
        self._send_feature_key(ord("A"), control=True)
        self.assertEqual(list(feature_list.GetSelections()), [0, 1, 2])
        self.assertEqual(list(feature_list.GetCheckedItems()), [0, 2])
        self.assertTrue(self.panel.pnl_milling_selection_hint.IsShown())
        for expected in ([0, 1, 2], []):
            self._send_feature_key(wx.WXK_SPACE)
            self.assertEqual(list(feature_list.GetCheckedItems()), expected)
            self.assertIs(self.main.currentFeature.value, self.features[2])

        self._send_feature_key(ord("A"), control=True)
        self.assertEqual(list(feature_list.GetSelections()), [2])
        self.assertEqual(list(feature_list.GetCheckedItems()), [])
        self.assertFalse(self.panel.pnl_milling_selection_hint.IsShown())

    def test_space_skips_ineligible_bulk_selected_features(self) -> None:
        """Bulk checks only include eligible features while preserving the highlight set."""
        self._create_automation_controller()
        feature_list = self.panel.workflow_features_chk_list
        self.features[0].status.value = FEATURE_ACTIVE
        self.features[2].status.value = FEATURE_DEACTIVE
        wx.Yield()
        self._send_feature_selection([0, 1, 2])
        for expected in ([], [0, 1]):
            self._send_feature_key(wx.WXK_SPACE)
            self.assertEqual(list(feature_list.GetCheckedItems()), expected)
            self.assertEqual(list(feature_list.GetSelections()), [0, 1, 2])

    def test_queued_navigation_cannot_erase_newer_bulk_highlights(self) -> None:
        """Pending navigation callbacks must not collapse a later Ctrl+A interaction."""
        self._create_automation_controller()
        self.main.currentFeature.value = self.features[2]
        self._send_feature_key(ord("A"), control=True)

        self.assertEqual(list(self.panel.workflow_features_chk_list.GetSelections()), [0, 1, 2])
        self.assertIs(self.main.currentFeature.value, self.features[2])
        self.assertTrue(self.panel.pnl_milling_selection_hint.IsShown())

    def test_empty_milling_selection_does_not_start_a_workflow(self) -> None:
        """Mass unchecking must safely prevent workflow startup with no selected features."""
        controller = self._create_automation_controller()
        for feature_checks, step_checks in (([], [0, 1]), ([0, 1, 2], [])):
            self.panel.workflow_features_chk_list.SetCheckedItems(feature_checks)
            self.panel.workflow_task_chk_list.SetCheckedItems(step_checks)
            controller._run_automated_milling(None)
            self.assertFalse(hasattr(controller, "automation_future"))

    def test_button_foregrounds(self) -> None:
        """Apply normal and contrasting foregrounds independently."""
        normal_buttons = (
            self.panel.btn_create_move_feature,
            self.panel.btn_go_to_feature,
            self.panel.btn_switch_sem_imaging,
            self.panel.btn_switch_milling,
            self.panel.btn_acquire_overview,
            self.panel.btn_snap_patterns_to_feature,
        )
        contrasting_buttons = (
            self.panel.btn_feature_save_position,
            self.panel.btn_cryosecom_acquire,
            self.panel.btn_acquire_all,
            self.panel.btn_run_automated_milling,
        )

        for button in normal_buttons:
            with self.subTest(button=button):
                self.assertEqual(
                    button.GetForegroundColour(),
                    wx.Colour(layout.theme.button_text),
                )
        for button in contrasting_buttons:
            with self.subTest(button=button):
                self.assertEqual(
                    button.GetForegroundColour(),
                    wx.Colour(layout.theme.button_text_contrast),
                )

    def test_uses_current_layout_theme_at_construction(self) -> None:
        """Resolve the selected layout theme when a component is created."""
        original_theme = layout.theme
        selected_theme = replace(original_theme, background="#121212")
        try:
            layout.theme = selected_theme
            panel = PnlTabFibsem(self.frame)
            self.assertIs(panel._theme, selected_theme)
            self.assertEqual(
                panel.GetBackgroundColour(),
                wx.Colour(selected_theme.background),
            )
            wx.Yield()
            panel.Destroy()
            wx.Yield()
        finally:
            layout.theme = original_theme


if __name__ == "__main__":
    unittest.main()
