# -*- coding: utf-8 -*-
"""
Utility functions to generate scan patterns: the positions of a series of regions
of interest (ROIs) to acquire, for instance on a wafer.

Copyright © 2026 Nandish Patel, Toon Coenen, Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the terms
of the GNU General Public License version 2 as published by the Free Software
Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR
PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
Odemis. If not, see http://www.gnu.org/licenses/.
"""

from enum import Enum
from typing import Optional, Tuple, Union

import numpy

# Tolerance (in m) to consider two positions identical
POSITION_TOLERANCE = 1e-12


class PatternType(Enum):
    """The arrangement of the ROIs."""
    GRID = "Grid"
    CROSS = "Cross profile"


class MaskType(Enum):
    """The shape of the area outside of which the ROIs are discarded."""
    CIRCULAR = "Circular"
    CIRCULAR_WAFER_FLAT = "Circular with wafer flat"
    RECTANGULAR = "Rectangular"


class SpacingType(Enum):
    """How the distance between adjacent ROIs is defined."""
    OVERLAP = "Overlap"
    DISTANCE = "Distance"


class CircularMask:
    """A circular mask (e.g. a wafer), optionally cut by a horizontal wafer flat at the bottom."""

    def __init__(self, center: Tuple[float, float], diameter: float,
                 wafer_flat_y: Optional[float] = None) -> None:
        """
        :param center: The center of the circle (x, y) in m.
        :param diameter: The diameter of the circle in m.
        :param wafer_flat_y: The distance (in m) between the center and the wafer flat,
            which is located below the center. If None, there is no wafer flat.
        :raises ValueError: If the diameter is not positive or the wafer flat is not
            within the circle.
        """
        if diameter <= 0:
            raise ValueError(f"Mask diameter must be positive, got {diameter}.")
        if wafer_flat_y is not None and not 0 <= wafer_flat_y < diameter / 2:
            raise ValueError(f"Mask wafer flat Y must be between 0 and the radius ({diameter / 2} m), "
                             f"got {wafer_flat_y}.")
        self.center = center
        self.diameter = diameter
        self.wafer_flat_y = wafer_flat_y

    @property
    def radius(self) -> float:
        """:returns: The radius of the circle in m."""
        return self.diameter / 2

    def contains(self, points: numpy.ndarray) -> numpy.ndarray:
        """
        :param points: Positions (x, y) in m, of shape (N, 2).
        :returns: For each position, whether it is inside the mask, of shape (N,).
        """
        rel = points - numpy.asarray(self.center)
        inside = (rel[:, 0] ** 2 + rel[:, 1] ** 2) <= self.radius ** 2 * (1 + 1e-9)
        if self.wafer_flat_y is not None:
            inside &= rel[:, 1] >= -self.wafer_flat_y - POSITION_TOLERANCE
        return inside


class RectangularMask:
    """A rectangular mask, aligned with the axes."""

    def __init__(self, center: Tuple[float, float], size: Tuple[float, float]) -> None:
        """
        :param center: The center of the rectangle (x, y) in m.
        :param size: The width and height of the rectangle in m.
        :raises ValueError: If the size is not positive.
        """
        if size[0] <= 0 or size[1] <= 0:
            raise ValueError(f"Mask shape must be positive, got {size}.")
        self.center = center
        self.size = size

    def contains(self, points: numpy.ndarray) -> numpy.ndarray:
        """
        :param points: Positions (x, y) in m, of shape (N, 2).
        :returns: For each position, whether it is inside the mask, of shape (N,).
        """
        rel = numpy.abs(points - numpy.asarray(self.center))
        half_size = numpy.asarray(self.size) / 2 + POSITION_TOLERANCE
        return (rel[:, 0] <= half_size[0]) & (rel[:, 1] <= half_size[1])


Mask = Union[CircularMask, RectangularMask]


def compute_step(roi_size: float, spacing: SpacingType, value: float) -> float:
    """
    Compute the distance between the centers of two adjacent ROIs.

    :param roi_size: The size of a ROI along the axis in m.
    :param spacing: How the value defines the distance between adjacent ROIs.
    :param value: For SpacingType.OVERLAP, the ratio (0 ≤ value < 1) of the ROI size which
        overlaps with the adjacent ROI. For SpacingType.DISTANCE, the distance in m between the
        centers of adjacent ROIs (if smaller than the ROI size, the ROIs overlap).
    :returns: The step between the centers of the ROIs in m.
    :raises ValueError: If the ROI size is not positive or the value is out of range.
    """
    if roi_size <= 0:
        raise ValueError(f"ROI size must be positive, got {roi_size}.")
    if spacing == SpacingType.OVERLAP:
        if not 0 <= value < 1:
            raise ValueError(f"Overlap must be between 0 and 1 (excluded), got {value}.")
        return roi_size * (1 - value)
    elif spacing == SpacingType.DISTANCE:
        if value <= 0:
            raise ValueError(f"Distance between centers must be positive, got {value}.")
        return value
    else:
        raise ValueError(f"Unknown spacing type {spacing}.")


def _linspace_centered(n: int, step: float, center: float) -> numpy.ndarray:
    """
    :param n: Number of positions.
    :param step: Distance between adjacent positions.
    :param center: The center of all the positions.
    :returns: n positions, separated by step, centered on center.
    """
    span = (n - 1) * step
    return numpy.linspace(-span / 2, span / 2, n) + center


def generate_grid(n: Tuple[int, int], step: Tuple[float, float],
                  center: Tuple[float, float] = (0, 0)) -> numpy.ndarray:
    """
    Generate a grid of positions, ordered as a meander along X: the rows are scanned from
    the bottom to the top, alternatively from left to right and right to left.

    :param n: The number of positions along X and Y.
    :param step: The distance between adjacent positions along X and Y in m.
    :param center: The center of the grid (x, y) in m.
    :returns: The positions (x, y) in m, of shape (n[0] * n[1], 2).
    :raises ValueError: If the number of positions is less than 1.
    """
    if n[0] < 1 or n[1] < 1:
        raise ValueError(f"Number of ROIs must be at least 1, got {n}.")
    xs = _linspace_centered(n[0], step[0], center[0])
    ys = _linspace_centered(n[1], step[1], center[1])
    grid_x, grid_y = numpy.meshgrid(xs, ys, indexing="xy")
    # Reverse every other row, to go back and forth (meander)
    grid_x[1::2, :] = grid_x[1::2, ::-1]
    return numpy.column_stack((grid_x.ravel(), grid_y.ravel()))


def generate_cross(n: Tuple[int, int], step: Tuple[float, float],
                   center: Tuple[float, float] = (0, 0)) -> numpy.ndarray:
    """
    Generate a cross profile: a horizontal line of positions followed by a vertical line
    of positions, intersecting at the center. If one of the numbers of positions is 1, it is
    a single line. The position at the intersection is only present once.

    :param n: The number of positions along X (horizontal line) and Y (vertical line).
    :param step: The distance between adjacent positions along X and Y in m.
    :param center: The center of the cross (x, y) in m.
    :returns: The positions (x, y) in m, of shape (N, 2).
    :raises ValueError: If the number of positions is less than 1.
    """
    if n[0] < 1 or n[1] < 1:
        raise ValueError(f"Number of ROIs must be at least 1, got {n}.")
    xs = _linspace_centered(n[0], step[0], center[0])
    horizontal = numpy.column_stack((xs, numpy.full(n[0], center[1])))
    ys = _linspace_centered(n[1], step[1], center[1])
    vertical = numpy.column_stack((numpy.full(n[1], center[0]), ys))

    if n[0] == 1 and n[1] > 1:
        return vertical
    if n[1] == 1 and n[0] > 1:
        return horizontal

    # Drop the vertical positions which are already in the horizontal line (ie, the intersection)
    dist = numpy.linalg.norm(vertical[:, numpy.newaxis, :] - horizontal[numpy.newaxis, :, :], axis=2)
    is_duplicate = numpy.any(dist < POSITION_TOLERANCE, axis=1)
    return numpy.vstack((horizontal, vertical[~is_duplicate]))


def generate_scan_pattern(pattern: PatternType, n: Tuple[int, int], step: Tuple[float, float],
                          center: Tuple[float, float] = (0, 0),
                          mask: Optional[Mask] = None) -> numpy.ndarray:
    """
    Generate the positions of the ROIs of a scan pattern.

    :param pattern: The arrangement of the ROIs.
    :param n: The number of ROIs along X and Y (before masking).
    :param step: The distance between the centers of adjacent ROIs along X and Y in m.
    :param center: The center of the pattern (x, y) in m.
    :param mask: If provided, only the ROIs whose center is inside the mask are kept.
    :returns: The positions (x, y) of the centers of the ROIs in m, in the scanning order,
        of shape (N, 2).
    :raises ValueError: If the pattern type is unknown or the number of ROIs is less than 1.
    """
    if pattern == PatternType.GRID:
        points = generate_grid(n, step, center)
    elif pattern == PatternType.CROSS:
        points = generate_cross(n, step, center)
    else:
        raise ValueError(f"Unknown pattern type {pattern}.")

    if mask is not None:
        points = points[mask.contains(points)]
    return points
