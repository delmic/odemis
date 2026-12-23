# -*- coding: utf-8 -*-
"""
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
import unittest

import numpy

from odemis.util.scan_pattern import (
    CircularMask,
    PatternType,
    RectangularMask,
    SpacingType,
    compute_step,
    generate_scan_pattern,
)


class ScanPatternTestCase(unittest.TestCase):
    """Test the generation of scan patterns."""

    def test_grid_meander(self):
        """The grid is centered, and scanned as a meander from the bottom row."""
        points = generate_scan_pattern(PatternType.GRID, (3, 2), (1e-6, 2e-6), center=(10e-6, 0))
        expected = [(9e-6, -1e-6), (10e-6, -1e-6), (11e-6, -1e-6),
                    (11e-6, 1e-6), (10e-6, 1e-6), (9e-6, 1e-6)]
        numpy.testing.assert_allclose(points, expected)

    def test_cross(self):
        """The cross has a horizontal line, then a vertical line without the center duplicate."""
        points = generate_scan_pattern(PatternType.CROSS, (3, 3), (1e-6, 1e-6))
        expected = [(-1e-6, 0), (0, 0), (1e-6, 0), (0, -1e-6), (0, 1e-6)]
        numpy.testing.assert_allclose(points, expected, atol=1e-15)

        # A single line if only one ROI along X
        points = generate_scan_pattern(PatternType.CROSS, (1, 3), (1e-6, 1e-6))
        numpy.testing.assert_allclose(points, [(0, -1e-6), (0, 0), (0, 1e-6)], atol=1e-15)

    def test_masks(self):
        """Only the ROIs with their center inside the mask are kept."""
        # 3x3 grid, at -1, 0, 1 µm: the circle of radius 1 µm drops the corners
        mask = CircularMask((0, 0), 2e-6)
        points = generate_scan_pattern(PatternType.GRID, (3, 3), (1e-6, 1e-6), mask=mask)
        self.assertEqual(len(points), 5)

        # The wafer flat at 0.5 µm below the center also drops the bottom row
        mask = CircularMask((0, 0), 2e-6, wafer_flat_y=0.5e-6)
        points = generate_scan_pattern(PatternType.GRID, (3, 3), (1e-6, 1e-6), mask=mask)
        self.assertEqual(len(points), 4)
        self.assertTrue(numpy.all(points[:, 1] >= 0))

        mask = RectangularMask((0, 0), (2e-6, 1e-6))
        points = generate_scan_pattern(PatternType.GRID, (3, 3), (1e-6, 1e-6), mask=mask)
        numpy.testing.assert_allclose(points, [(1e-6, 0), (0, 0), (-1e-6, 0)], atol=1e-15)

        with self.assertRaises(ValueError):
            CircularMask((0, 0), 2e-6, wafer_flat_y=1e-6)

    def test_compute_step(self):
        """The step is derived from the ROI size and the overlap or distance."""
        self.assertAlmostEqual(compute_step(10e-6, SpacingType.OVERLAP, 0.2), 8e-6)
        # The distance is between the centers, independently of the ROI size
        self.assertAlmostEqual(compute_step(10e-6, SpacingType.DISTANCE, 15e-6), 15e-6)
        with self.assertRaises(ValueError):
            compute_step(10e-6, SpacingType.OVERLAP, 1)
        with self.assertRaises(ValueError):
            compute_step(10e-6, SpacingType.DISTANCE, 0)


if __name__ == "__main__":
    unittest.main()
