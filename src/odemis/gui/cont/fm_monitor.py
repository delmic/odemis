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

import copy
import csv
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from functools import partial
from itertools import count
from pathlib import Path
from typing import Any

import numpy
import wx

from odemis import dataio, model
from odemis.acq.feature import CryoFeature
from odemis.acq.stream import FluoMonitoringStream
from odemis.acq.stream._fluo_monitor import DEFAULT_FM_MONITORING_ROI, get_roi_slices
from odemis.gui.conf import get_acqui_conf
from odemis.gui.cont.cryo_project import get_feature_dir, sanitize_feature_name, save_project
from odemis.gui.cont.stream import StreamController
from odemis.gui.util import call_in_wx_main, wxlimit_invocation
from odemis.gui.util.widgets import VigilantAttributeConnector
from odemis.util import img_md, units
from odemis.util.filename import create_filename


class FMMonitoringController:
    """Manage a single optical stream independently of the beam scheduler."""

    def __init__(self, tab: Any, panel: wx.Panel) -> None:
        """Connect panel visibility, camera settings, and tracking controls.

        :param tab: Owning FIBSEM tab.
        :param panel: FIBSEM panel containing monitoring controls and viewports.
        """
        self._tab = tab
        self._panel = panel
        self._data = tab.tab_data_model
        self._terminated = False
        self._preparation: Future = model.InstantaneousFuture()
        self.stream: FluoMonitoringStream | None = None
        self._feature: CryoFeature | None = None
        self._feature_lock = threading.RLock()
        self._roi_save_pending = False
        self._display_feature: CryoFeature | None = None
        self._trace_files: list[Path] = []
        self._selected_trace: Path | None = None
        self._trace_future: Future | None = None
        self._trace_request = 0
        self._trace_error = False
        self._was_milling = False
        main = self._data.main
        if main.ccd is None or main.light is None:
            panel.btn_settings_fm.Enable(False)
            panel.btn_settings_fm.SetToolTip("Camera or illumination unavailable")
            return
        self._trace_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fm-trace")
        panel.vp_fm_intensity.trace_selector.Enable()
        panel.vp_fm_intensity.trace_selector.Bind(wx.EVT_COMBOBOX, self._choose_trace)
        panel.fp_fm_monitoring.Show()
        panel.chk_fm_show.Bind(wx.EVT_CHECKBOX, self._toggle_panel)
        self._data.fmMonitoring.subscribe(self._show_panel, init=True)
        self.stream = FluoMonitoringStream("Filtered colour", main.ccd, main.ccd.data,
                                           main.light, main.light_filter, focuser=main.focus,
                                           opm=main.opm, detvas={"exposureTime"})
        if self.stream.power.value == 0:
            self.stream.power.value = self.stream.power.range[1] * 0.1
        panel.vp_fm.view.addStream(self.stream)
        panel.vp_fm_intensity.view.addStream(self.stream.intensity)
        panel.vp_fm.connect_stream(self.stream)
        self._stream_controller = StreamController(panel.pnl_fm_streams, self.stream, self._data,
                                                   view=panel.vp_fm.view)
        self._stream_controller.stream_panel.show_remove_btn(False)
        self._stream_controller.stream_panel.show_updated_btn(False)
        self._stream_controller.stream_panel.show_visible_btn(False)
        self._sampling_connector = VigilantAttributeConnector(
            self.stream.samplingRate, panel.sld_fm_sampling_rate,
            va_2_ctrl=self._update_sampling_control, events=wx.EVT_SCROLL_CHANGED,
        )
        self.stream.actualSamplingRate.subscribe(self._update_sampling_readout, init=True)
        panel.btn_fm_start.Bind(wx.EVT_BUTTON, self._toggle_monitoring)
        panel.btn_fm_pause.Bind(wx.EVT_BUTTON, self._toggle_recording)
        panel.btn_fm_reset.Bind(wx.EVT_BUTTON, self._reset_trace)
        self.stream.intensity.currentMean.subscribe(self._update_readout)
        self.stream.trackingRoi.subscribe(self._update_roi_readout)
        self.stream.trackingRoi.subscribe(self._store_feature_roi)
        self.stream.recording.subscribe(self._update_recording_controls, init=True)
        main.is_milling.subscribe(self._lock_settings, init=True)
        main.ccd.state.subscribe(self._on_camera_state)
        main.currentFeature.subscribe(self._on_feature_selected, init=True)

    def _on_feature_selected(self, feature: CryoFeature | None) -> None:
        """Follow manual feature selection outside an active milling workflow.

        :param feature: Feature selected by the user.
        """
        if not self._data.main.is_milling.value:
            self.start_feature(feature, prefer_saved=True)

    def start_feature(self, feature: CryoFeature | None, *, prefer_saved: bool = False) -> None:
        """Restore the ROI and clear the trace when monitoring changes feature.

        :param feature: Feature selected manually or started by the workflow.
        :param prefer_saved: Display the latest saved stage when browsing a feature.
        """
        with self._feature_lock:
            if self._terminated or self.stream is None:
                return
            if feature is not self._feature:
                self._feature = feature
                self.stream.trackingRoi.value = feature.fm_monitoring_roi.value if feature else DEFAULT_FM_MONITORING_ROI
                self.stream.intensity.reset()
        self._refresh_trace_choices(feature, prefer_saved=prefer_saved)

    def _store_feature_roi(self, roi: tuple[float, float, float, float]) -> None:
        """Keep the selected feature's measurement rectangle up to date during editing.

        :param roi: Updated normalized monitoring rectangle.
        """
        with self._feature_lock:
            feature = self._feature
            if self._terminated or feature is None or feature.fm_monitoring_roi.value == roi:
                return
            feature.fm_monitoring_roi.value = roi
            self._roi_save_pending = True
        self._save_feature_roi()

    @wxlimit_invocation(0.5)
    def _save_feature_roi(self) -> None:
        """Persist ROI edits at a limited rate while the user drags the rectangle."""
        if not self._terminated and self._roi_save_pending:
            save_project(self._data.main)
            self._roi_save_pending = False

    @call_in_wx_main
    def _refresh_trace_choices(self, feature: CryoFeature | None, *, prefer_saved: bool = False,
                              keep_selection: bool = False) -> None:
        """List the selected feature's saved stages without changing acquisition.

        :param feature: Feature whose saved traces should be listed.
        :param prefer_saved: Select the latest saved stage if one is available.
        :param keep_selection: Keep the current trace when a new export appears.
        """
        if self._terminated or feature is not self._feature:
            return
        files = []
        if feature is not None:
            directory = Path(feature.path) if feature.path else get_feature_dir(
                get_acqui_conf().pj_last_path, feature.name.value)
            try:
                if directory is not None:
                    files = sorted(directory.glob("*-FM-intensity-*.csv"),
                                   key=lambda path: (path.stem.rsplit("-FM-intensity-", 1)[1].rsplit("-", 1)[0],
                                                     path.stat().st_mtime_ns, path.name), reverse=True)
            except OSError:
                logging.exception("Could not list FM traces for %s", feature.name.value)
        self._trace_files = files
        selected = None
        if keep_selection and self._selected_trace in files:
            selected = self._selected_trace
        elif prefer_saved and files:
            selected = files[0]
            self._data.fmMonitoring.value = True
        selector = self._panel.vp_fm_intensity.trace_selector
        labels = ["Live"]
        for filename in files:
            title, stamp = filename.stem.rsplit("-FM-intensity-", 1)
            prefix = sanitize_feature_name(feature.name.value).replace(" ", "-") + "-"
            step = title.removeprefix(prefix).replace("-", " ")
            labels.append(f"{step} - {stamp.replace('T', ' ')}")
        selector.SetItems(labels)
        selector.SetSelection(files.index(selected) + 1 if selected is not None else 0)
        self._select_trace(selected, feature)

    def _choose_trace(self, event: wx.CommandEvent) -> None:
        """Switch the plot between the live buffer and a saved milling stage.

        :param event: Trace selector event.
        """
        selection = self._panel.vp_fm_intensity.trace_selector.GetSelection()
        if selection != wx.NOT_FOUND:
            self._select_trace(self._trace_files[selection - 1] if selection else None, self._display_feature)
            wx.CallAfter(self._focus_trace_plot)

    def _focus_trace_plot(self) -> None:
        """Return keyboard focus to the plot after the trace dropdown closes."""
        if not self._terminated and self._panel.vp_fm_intensity.IsShownOnScreen():
            self._panel.vp_fm_intensity.canvas.SetFocus()

    def _select_trace(self, filename: Path | None, feature: CryoFeature | None) -> None:
        """Load a saved trace asynchronously or reconnect the live plot.

        :param filename: Saved CSV path, or None for the live recording buffer.
        :param feature: Feature owning the displayed trace choices.
        """
        if feature is not self._feature:
            return
        if filename == self._selected_trace and self._display_feature is feature and not self._trace_error:
            self._update_trace_header()
            return
        self._trace_request += 1
        if self._trace_future is not None:
            self._trace_future.cancel()
        self._trace_future = None
        self._trace_error = False
        self._selected_trace = filename
        self._display_feature = feature
        viewport = self._panel.vp_fm_intensity
        if filename is None:
            viewport.show_saved_trace(None)
        else:
            viewport.show_saved_trace(numpy.empty((0, 2)))
            self._trace_future = self._trace_executor.submit(self._read_samples, filename)
            self._trace_future.add_done_callback(
                partial(self._show_loaded_trace, feature, filename, self._trace_request))
        self._update_recording_controls(self.stream.recording.value)
        self._update_trace_header()

    @staticmethod
    def _read_samples(filename: Path) -> numpy.ndarray:
        """Read and validate the raw samples from an exported trace.

        :param filename: CSV containing acquisition timestamps and mean ROI intensity.
        :returns: Rows containing mean intensity and acquisition timestamp.
        :raises OSError: The file could not be read.
        :raises ValueError: Samples are empty, invalid, or not ordered by acquisition time.
        :raises KeyError: Required sample columns are missing.
        """
        with filename.open(newline="", encoding="utf-8") as source:
            samples = numpy.asarray([(float(row["mean_roi_intensity_au"]), float(row["timestamp_unix_s"]))
                                     for row in csv.DictReader(source)], dtype=numpy.float64).reshape(-1, 2)
        if not samples.size or not numpy.isfinite(samples).all() or numpy.any(numpy.diff(samples[:, 1]) <= 0):
            raise ValueError(f"Invalid FM intensity samples in {filename}")
        return samples

    @call_in_wx_main
    def _show_loaded_trace(self, feature: CryoFeature | None, filename: Path, request: int, future: Future) -> None:
        """Display a loaded stage only if the user still has it selected.

        :param feature: Feature selected when loading started.
        :param filename: CSV selected when loading started.
        :param request: Selection generation identifying this load request.
        :param future: Background CSV loading result.
        """
        if (self._terminated or feature is not self._feature or filename != self._selected_trace
                or request != self._trace_request):
            return
        self._trace_future = None
        try:
            samples = future.result()
        except Exception:
            logging.exception("Could not load FM trace %s", filename)
            self._trace_error = True
            self._panel.lbl_fm_status.SetLabel("Could not load FM trace. See the log.")
            self._update_trace_header()
            return
        self._panel.vp_fm_intensity.show_saved_trace(samples)
        self._update_trace_header()

    def _update_trace_header(self) -> None:
        """Identify the plotted feature and distinguish saved data from live sampling."""
        if self._terminated:
            return
        name = self._display_feature.name.value if self._display_feature is not None else "No feature"
        if self._selected_trace is not None:
            state = "Loading…" if self._trace_future is not None else "Saved"
            if self._trace_error:
                state = "Load failed"
        else:
            state = "Live" if self.stream.is_active.value else "Stopped"
        self._panel.vp_fm_intensity.trace_label.SetLabel(f"{name} - {state}")
        self._panel.vp_fm_intensity.trace_label.Parent.Layout()

    def save_step(self, feature: CryoFeature, step_name: str) -> None:
        """Save the latest live FM frame and complete trace after a successful stage.

        :param feature: Feature whose milling stage completed.
        :param step_name: Name of the completed milling stage.
        """
        with self._feature_lock:
            if self._terminated or self.stream is None or feature is not self._feature:
                return
            samples = self.stream.intensity.get_history()
            frame = None
            if self.stream.is_active.value and self.stream.raw:
                raw = self.stream.raw[0]
                frame = model.DataArray(raw.copy(), copy.deepcopy(raw.metadata))
                frame.metadata[model.MD_DESCRIPTION] = f"{feature.name.value} - {step_name} - Filtered colour"
                frame.metadata.setdefault(model.MD_EXTRA_SETTINGS, {})["FM monitoring"] = {
                    "ROI": (self.stream.trackingRoi.value, None)}
        if frame is not None:
            self._save_fm_image(feature, step_name, frame)
        if not samples.size:
            return
        temporary: Path | None = None
        try:
            directory = Path(feature.path) if feature.path else get_feature_dir(
                get_acqui_conf().pj_last_path, feature.name.value)
            if directory is None:
                raise ValueError("The feature has no valid output directory")
            directory.mkdir(parents=True, exist_ok=True)
            prefix = sanitize_feature_name(f"{feature.name.value}-{step_name}-FM-intensity").replace(" ", "-")
            pattern = prefix.replace("{", "{{").replace("}", "}}") + "-{datelng_hyphen}T{timeshrt_colon}-{cnt}"
            for counter in count(1):
                filename = Path(create_filename(str(directory), pattern, ".png", count=f"{counter:03d}"))
                csv_filename = filename.with_suffix(".csv")
                if not csv_filename.exists():
                    break
            temporary = csv_filename.with_suffix(".csv.tmp")
            self._write_samples(temporary, samples)
            temporary.replace(csv_filename)
            temporary = filename.with_suffix(".png.tmp")
            self._write_trace(temporary, feature, step_name, samples)
            temporary.replace(filename)
            logging.info("Saved FM intensity trace to %s and %s", filename, csv_filename)
            self._refresh_trace_choices(feature, keep_selection=True)
        except Exception:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logging.warning("Could not remove incomplete FM trace %s", temporary)
            logging.exception("Failed to save FM trace for %s, %s", feature.name.value, step_name)
            self._report_export_error()

    def _save_fm_image(self, feature: CryoFeature, step_name: str, frame: model.DataArray) -> None:
        """Export the raw frame without stopping live acquisition or milling.

        :param feature: Feature whose milling stage completed.
        :param step_name: Name of the completed stage.
        :param frame: Snapshot of the latest raw FM frame and its metadata.
        """
        filename: Path | None = None
        try:
            directory = Path(feature.path) if feature.path else get_feature_dir(
                get_acqui_conf().pj_last_path, feature.name.value)
            if directory is None:
                raise ValueError("The feature has no valid output directory")
            directory.mkdir(parents=True, exist_ok=True)
            prefix = sanitize_feature_name(f"{feature.name.value}-{step_name}-FM").replace(" ", "-")
            pattern = prefix.replace("{", "{{").replace("}", "}}") + "-{datelng_hyphen}T{timeshrt_colon}-{cnt}"
            filename = Path(create_filename(str(directory), pattern, ".ome.tiff"))
            dataio.find_fittest_converter(str(filename)).export(str(filename), frame)
            logging.info("Saved FM monitoring image to %s", filename)
        except Exception:
            if filename is not None:
                try:
                    filename.unlink(missing_ok=True)
                except OSError:
                    logging.warning("Could not remove incomplete FM image %s", filename)
            logging.exception("Failed to save FM image for %s, %s", feature.name.value, step_name)
            self._report_export_error("image")

    @staticmethod
    def _write_samples(filename: Path, samples: numpy.ndarray) -> None:
        """Write the raw plotted samples with clock and numeric acquisition times.

        :param filename: Temporary CSV destination.
        :param samples: Rows containing mean intensity and acquisition timestamp.
        :raises OSError: The CSV file could not be written.
        """
        with filename.open("w", newline="", encoding="utf-8") as output:
            writer = csv.writer(output)
            writer.writerow(("acquisition_time", "timestamp_unix_s", "mean_roi_intensity_au"))
            writer.writerows(
                (datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="microseconds"), timestamp, intensity)
                for intensity, timestamp in samples
            )

    @staticmethod
    def _write_trace(filename: Path, feature: CryoFeature, step_name: str, samples: numpy.ndarray) -> None:
        """Render a trace without depending on the visible plot's size or zoom.

        :param filename: Temporary PNG destination.
        :param feature: Feature identified in the plot title.
        :param step_name: Completed stage identified in the plot title.
        :param samples: Rows containing mean intensity and acquisition timestamp.
        """
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.dates import DateFormatter, date2num
        from matplotlib.figure import Figure

        dates = [datetime.fromtimestamp(timestamp).astimezone() for timestamp in samples[:, 1]]
        figure = Figure(figsize=(10, 4), tight_layout=True)
        FigureCanvasAgg(figure)
        axes = figure.add_subplot(111)
        axes.plot(date2num(dates), samples[:, 0], linewidth=1.2, marker="." if len(dates) == 1 else None)
        axes.xaxis.set_major_formatter(DateFormatter("%H:%M:%S", tz=dates[0].tzinfo))
        axes.set_xlabel(f"Acquisition time ({dates[0]:%Y-%m-%d %Z})")
        axes.set_ylabel("Mean ROI intensity (a.u.)")
        axes.set_title(f"{feature.name.value} - {step_name}")
        axes.grid(True, linestyle="--", alpha=0.2)
        figure.savefig(filename, format="png", dpi=150)

    @call_in_wx_main
    def _report_export_error(self, output: str = "trace") -> None:
        """Expose an export failure without interrupting milling.

        :param output: Kind of monitoring output that could not be saved.
        """
        if not self._terminated:
            self._panel.lbl_fm_status.SetLabel(f"Could not save FM {output}. See the log.")

    def _update_sampling_control(self, value: float) -> None:
        """Update the standard slider when camera timing changes its limit.

        :param value: Target number of intensity samples per second.
        """
        if not self._terminated:
            self._panel.sld_fm_sampling_rate.SetRange(*self.stream.samplingRate.range)
            self._panel.sld_fm_sampling_rate.SetValue(value)

    @wxlimit_invocation(0.2)
    def _update_sampling_readout(self, rate: float) -> None:
        """Show the rate actually delivered by the camera and measurement path.

        :param rate: Measured intensity samples per second.
        """
        if not self._terminated:
            text = f"Actual: {rate:.2g} Hz" if rate > 0 else "Actual: -"
            self._panel.lbl_fm_sampling_rate.SetLabel(text)

    def _toggle_panel(self, event: wx.CommandEvent) -> None:
        """Change bottom panel visibility independently of camera acquisition.

        :param event: Monitoring panel checkbox event.
        """
        self._data.fmMonitoring.value = self._panel.chk_fm_show.IsChecked()

    @call_in_wx_main
    def _show_panel(self, show: bool) -> None:
        """Show the bottom panel without replacing any imaging quadrants.

        :param show: Whether the fluorescence image and trace are visible.
        """
        if self._terminated:
            return
        self._panel.chk_fm_show.SetValue(show)
        if not show and self._data.focussedView.value in (self._panel.vp_fm.view,
                                                         self._panel.vp_fm_intensity.view):
            self._data.focussedView.value = self._panel.pnl_secom_grid.visible_viewports[0].view
        self._panel.show_fm_monitoring(show)
        self._tab._on_view(self._data.focussedView.value)
        self._panel.Layout()
        self._panel.scr_win_fm.FitInside()

    def _toggle_monitoring(self, event: wx.CommandEvent) -> None:
        """Start or stop the optical stream without changing milling activity.

        :param event: Monitoring start/stop button event.
        """
        if self.stream.should_update.value:
            self.stop()
        else:
            self.start()

    def start(self) -> None:
        """Show the live trace and start the optical stream if it is stopped."""
        main = self._data.main
        if main.is_acquiring.value and not main.is_milling.value:
            self._panel.lbl_fm_status.SetLabel("Wait for the current acquisition to finish.")
            return
        self._data.fmMonitoring.value = True
        self._panel.vp_fm_intensity.trace_selector.SetSelection(0)
        self._select_trace(None, self._feature)
        if self.stream.should_update.value:
            return
        self.stream.should_update.value = True
        self.stream.intensity.should_update.value = True
        self._panel.btn_fm_start.SetLabel("STOP MONITORING")
        self._panel.lbl_fm_status.SetLabel("Preparing fluorescence camera…")
        self._preparation = self.stream.prepare()
        self._preparation.add_done_callback(self._start_prepared)

    @call_in_wx_main
    def _start_prepared(self, future: Future) -> None:
        """Activate the prepared stream if monitoring has not been canceled.

        :param future: Optical stream preparation result.
        """
        if self._terminated or future is not self._preparation or not self.stream.should_update.value:
            return
        try:
            future.result()
            self.stream.is_active.value = True
        except Exception:
            logging.exception("Failed to start FM intensity monitoring")
            self.stop()
            self._panel.lbl_fm_status.SetLabel("Could not start monitoring. See the log.")
        else:
            self._panel.lbl_fm_status.SetLabel("")
            self._update_trace_header()

    def stop(self) -> None:
        """Stop camera acquisition and illumination while retaining the trace."""
        if self.stream is None:
            return
        self.stream.should_update.value = False
        self._preparation.cancel()
        self.stream.is_active.value = False
        self.stream.intensity.should_update.value = False
        self._panel.btn_fm_start.SetLabel("START MONITORING")
        self._panel.lbl_fm_status.SetLabel("Monitoring stopped")
        self._update_trace_header()

    def _toggle_recording(self, event: wx.CommandEvent) -> None:
        """Pause intensity sampling while keeping the fluorescence image live.

        :param event: Trace pause/resume button event.
        """
        self.stream.recording.value = not self.stream.recording.value

    @call_in_wx_main
    def _update_recording_controls(self, recording: bool) -> None:
        """Reflect intensity sampling state independently of panel visibility.

        :param recording: Whether new intensity samples are recorded.
        """
        if not self._terminated:
            self._panel.btn_fm_pause.SetLabel("PAUSE TRACE" if recording else "RESUME TRACE")
            self._panel.btn_fm_pause.Enable(self._selected_trace is None)
            self._panel.btn_fm_reset.Enable(self._selected_trace is None)

    def _reset_trace(self, event: wx.CommandEvent) -> None:
        """Clear the intensity history without stopping the camera.

        :param event: Clear-trace button event.
        """
        if self._selected_trace is None:
            self.stream.intensity.reset()

    @wxlimit_invocation(0.2)
    def _update_readout(self, value: float) -> None:
        """Display the current raw mean and refresh the selected region size.

        :param value: Most recently measured mean intensity.
        """
        if self._terminated:
            return
        self._panel.lbl_fm_intensity.SetLabel(f"Mean ROI intensity: {value:.1f} a.u.")
        self._update_roi_readout(self.stream.trackingRoi.value)

    @call_in_wx_main
    def _update_roi_readout(self, roi: tuple[float, float, float, float]) -> None:
        """Show ROI dimensions in pixels and calibrated physical units.

        :param roi: Updated normalized ROI bounds.
        """
        if self._terminated or not self.stream.raw:
            return
        frame = self.stream.raw[0]
        rows, columns = get_roi_slices(roi, frame.shape)
        width, height = columns.stop - columns.start, rows.stop - rows.start
        text = f"ROI: {width} × {height} px"
        if model.MD_PIXEL_SIZE in frame.metadata:
            metadata = frame.metadata.copy()
            img_md.apply_md_corrections(metadata)
            matrix = img_md.get_img_transformation_matrix(metadata)
            dimensions = numpy.linalg.norm(matrix, axis=0) * (width, height)
            text += ", " + units.readable_str(dimensions.tolist(), "m", sig=3).replace(" x ", " × ")
        self._panel.lbl_fm_roi.SetLabel(text)

    @call_in_wx_main
    def _lock_settings(self, milling: bool) -> None:
        """Lock optical settings and start visible monitoring when milling begins.

        :param milling: Whether a milling workflow is active.
        """
        if not self._terminated:
            started = milling and not self._was_milling
            self._was_milling = milling
            self._stream_controller.enable(not milling)
            if started and self._panel.pnl_fm_monitoring.IsShownOnScreen():
                self.start()
            if not milling:
                self._on_feature_selected(self._data.main.currentFeature.value)
            self._tab._on_view(self._data.focussedView.value)

    @call_in_wx_main
    def _on_camera_state(self, state: Any) -> None:
        """Stop monitoring and expose a reported camera failure.

        :param state: Hardware state reported by the camera.
        """
        if not self._terminated and isinstance(state, model.HwError):
            self.stop()
            self._panel.lbl_fm_status.SetLabel(f"Camera error: {state}")
            self._panel.lbl_fm_status.Wrap(350)

    def terminate(self) -> None:
        """Stop acquisition and remove subscriptions before destroying the panel."""
        if self._terminated:
            return
        if self._roi_save_pending:
            save_project(self._data.main)
            self._roi_save_pending = False
        self._terminated = True
        if self.stream is not None:
            self._trace_executor.shutdown(wait=False, cancel_futures=True)
            self.stop()
            self._sampling_connector.disconnect()
            self.stream.actualSamplingRate.unsubscribe(self._update_sampling_readout)
            self.stream.intensity.currentMean.unsubscribe(self._update_readout)
            self.stream.trackingRoi.unsubscribe(self._update_roi_readout)
            self.stream.trackingRoi.unsubscribe(self._store_feature_roi)
            self.stream.recording.unsubscribe(self._update_recording_controls)
            self._data.main.is_milling.unsubscribe(self._lock_settings)
            self._data.main.ccd.state.unsubscribe(self._on_camera_state)
            self._data.main.currentFeature.unsubscribe(self._on_feature_selected)
            self._panel.vp_fm.disconnect_stream()
            self._panel.vp_fm.view.removeStream(self.stream)
            self._panel.vp_fm_intensity.view.removeStream(self.stream.intensity)
        self._data.fmMonitoring.unsubscribe(self._show_panel)
