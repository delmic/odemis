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

import math
import threading
import time
from collections import deque
from typing import Any

import numpy

from odemis import model
from odemis.acq.stream._base import Stream
from odemis.acq.stream._live import FluoStream


DEFAULT_FM_MONITORING_ROI = (0.25, 0.25, 0.75, 0.75)


def validate_monitoring_roi(roi: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Require a nonempty rectangle contained in the camera image.

    :param roi: Normalized left, top, right, and bottom coordinates.
    :returns: Validated rectangle.
    :raises ValueError: Coordinates are nonfinite, unordered, or outside the image.
    """
    left, top, right, bottom = roi
    if not all(math.isfinite(value) for value in roi) or not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError("The monitoring ROI must be a nonempty rectangle inside the image")
    return roi


def get_roi_slices(roi: tuple[float, float, float, float], shape: tuple[int, ...]) -> tuple[slice, slice]:
    """Convert a normalized image ROI into nonempty pixel slices.

    :param roi: Left, top, right, and bottom fractions of the image.
    :param shape: Image dimensions, with rows followed by columns.
    :returns: Row and column slices covering the selected pixels.
    """
    height, width = shape[:2]
    left = min(width - 1, max(0, math.floor(roi[0] * width)))
    top = min(height - 1, max(0, math.floor(roi[1] * height)))
    right = min(width, max(left + 1, math.ceil(roi[2] * width)))
    bottom = min(height, max(top + 1, math.ceil(roi[3] * height)))
    return slice(top, bottom), slice(left, right)


class ROIIntensityStream(Stream):
    """Accumulate raw ROI means without acquiring or configuring hardware."""

    def __init__(self) -> None:
        """Initialize an intensity history retained until explicitly cleared."""
        self._history_lock = threading.RLock()
        self._samples: deque[tuple[float, float]] = deque()
        super().__init__("FM ROI intensity", None, None, None)
        self.windowPeriod = model.FloatContinuous(120, range=(1, 3600), unit="s")
        self.currentMean = model.FloatVA(0, readonly=True)
        self.reset()

    def reset(self) -> None:
        """Clear the history when a new trace is explicitly requested."""
        with self._history_lock:
            self._samples.clear()
            self.raw = []
            self.image.value = model.DataArray([], {model.MD_DIMS: "T", model.MD_TIME_LIST: []})

    def append(self, data: model.DataArray, roi: tuple[float, float, float, float]) -> bool:
        """Measure one raw frame and retain its acquisition timestamp.

        :param data: Unmapped grayscale camera frame with acquisition metadata.
        :param roi: Normalized rectangle to measure.
        :returns: Whether the frame was recorded.
        :raises ValueError: If the camera frame is not a two-dimensional image.
        """
        if data.ndim != 2 or not data.size:
            raise ValueError("FM intensity monitoring requires a nonempty grayscale camera image")
        value = float(numpy.mean(data[get_roi_slices(roi, data.shape)], dtype=numpy.float64))
        date = float(data.metadata[model.MD_ACQ_DATE])
        with self._history_lock:
            if self._samples and date <= self._samples[-1][1]:
                return False  # Do not duplicate frames or join a restarted acquisition clock.
            self._samples.append((value, date))
        self.currentMean._set_value(value, must_notify=True, force_write=True)
        self._shouldUpdateImage()
        return True

    def get_history(self) -> numpy.ndarray:
        """Copy the complete trace independently of display refresh timing.

        :returns: Rows containing mean intensity and acquisition timestamp.
        """
        with self._history_lock:
            return numpy.asarray(self._samples, dtype=numpy.float64).reshape(-1, 2).copy()

    def _updateImage(self) -> None:
        """Publish a snapshot with absolute acquisition timestamps in metadata."""
        with self._history_lock:
            if not self._samples:
                return
            samples = numpy.asarray(self._samples, dtype=numpy.float64)
            self.raw = [model.DataArray(samples)]
            metadata = {
                model.MD_DIMS: "T",
                model.MD_TIME_LIST: samples[:, 1],
                model.MD_DET_TYPE: model.MD_DT_INTEGRATING,
            }
            self.image.value = model.DataArray(samples[:, 0], metadata)


class FluoMonitoringStream(FluoStream):
    """Display one fluorescence channel and measure its raw frames in an ROI."""

    def __init__(self, name: str, detector: model.Detector, dataflow: model.DataFlow,
                 emitter: model.Emitter, em_filter: model.Actuator | None, **kwargs: Any) -> None:
        """Create the fluorescence stream and its passive intensity output.

        :param name: Display name of the monitored fluorescence channel.
        :param detector: Existing fluorescence camera.
        :param dataflow: Camera frames shared by display and measurement.
        :param emitter: Existing fluorescence illumination component.
        :param em_filter: Emission filter, or None for a fixed filter.
        :param kwargs: Additional fluorescence stream settings.
        """
        super().__init__(name, detector, dataflow, emitter, em_filter, **kwargs)
        self.intensity = ROIIntensityStream()
        self.trackingRoi = model.TupleContinuous(DEFAULT_FM_MONITORING_ROI,
                                                range=((0, 0, 0, 0), (1, 1, 1, 1)),
                                                cls=(int, float), setter=validate_monitoring_roi)
        self.recording = model.BooleanVA(True)
        self._sampling_lock = threading.RLock()
        self._last_sample_date: float | None = None
        self._sample_dates: deque[float] = deque(maxlen=10)
        self._sample_arrivals: deque[float] = deque(maxlen=10)
        self.samplingRate = model.FloatContinuous(1, range=(0.001, 1e6), unit="Hz")
        self.samplingRate.clip_on_range = True
        self.actualSamplingRate = model.FloatVA(0, unit="Hz", readonly=True)
        for attribute in (self.samplingRate, self.recording, self.is_active):
            attribute.subscribe(self._reset_sampling_cadence)
        self._timing_vas = []
        for name in ("exposureTime", "frameDuration", "frameRate", "resolution", "readoutRate"):
            try:
                attribute = self._getDetectorVA(name)
            except AttributeError:
                continue
            attribute.subscribe(self._update_sampling_limit)
            self._timing_vas.append(attribute)
        self._update_sampling_limit()

    def _update_sampling_limit(self, value: Any = None) -> None:
        """Keep the selectable rate within the camera's current timing limit.

        :param value: Updated camera timing setting, if supplied.
        """
        period = max(1e-6, self._getDetectorVA("exposureTime").value)
        if model.hasVA(self._detector, "frameDuration"):
            period = max(period, self._detector.frameDuration.value)
        elif model.hasVA(self._detector, "readoutRate") and self._detector.readoutRate.value > 0:
            period += math.prod(self._getDetectorVA("resolution").value) / self._detector.readoutRate.value
        maximum = 1 / period
        if model.hasVA(self._detector, "frameRate"):
            maximum = min(maximum, self._detector.frameRate.value)
        maximum = max(1e-6, maximum)
        self.samplingRate.range = (min(0.1, maximum / 10), maximum)

    def _reset_sampling_cadence(self, value: float | bool) -> None:
        """Restart rate measurement without clearing the intensity history.

        :param value: Updated sampling rate, recording state, or stream state.
        """
        with self._sampling_lock:
            self._last_sample_date = None
            self._sample_dates.clear()
            self._sample_arrivals.clear()
            self.actualSamplingRate._set_value(0, force_write=True)

    def _onNewData(self, dataflow: model.DataFlow, data: model.DataArray) -> None:
        """Feed the live image and intensity output from the same raw frame.

        :param dataflow: Camera dataflow delivering the frame.
        :param data: Raw grayscale frame and acquisition metadata.
        """
        super()._onNewData(dataflow, data)
        if not self.recording.value:
            return
        date = float(data.metadata[model.MD_ACQ_DATE])
        with self._sampling_lock:
            if not self.recording.value:
                return
            if self._last_sample_date is not None:
                elapsed = date - self._last_sample_date
                if elapsed + 1e-6 < 1 / self.samplingRate.value:
                    return
            if not self.intensity.append(data, self.trackingRoi.value):
                return
            self._last_sample_date = date
            self._sample_dates.append(date)
            self._sample_arrivals.append(time.monotonic())
            rate = 0.0
            if len(self._sample_dates) > 1:
                interval = max(date - self._sample_dates[0],
                               self._sample_arrivals[-1] - self._sample_arrivals[0])
                rate = (len(self._sample_dates) - 1) / interval
            self.actualSamplingRate._set_value(rate, force_write=True)
