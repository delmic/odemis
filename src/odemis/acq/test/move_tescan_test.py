# -*- coding: utf-8 -*-
"""
Copyright © 2023-2025 Delmic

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
import logging
import math
import os
import time
import unittest
from concurrent.futures import CancelledError
from unittest import mock

import odemis
from odemis import model
from odemis.acq.test import move_tfs1_test, move_tfs3_test
from odemis.util import testing
from odemis.acq.move import MeteorTescan1PostureManager, MicroscopePostureManager, Posture

logging.getLogger().setLevel(logging.DEBUG)
logging.basicConfig(format="%(asctime)s  %(levelname)-7s %(module)s:%(lineno)d %(message)s")

CONFIG_PATH = os.path.dirname(odemis.__file__) + "/../../install/linux/usr/share/odemis/"
METEOR_TESCAN1_CONFIG = CONFIG_PATH + "sim/meteor-tescan-sim.odm.yaml"

METEOR_TESCAN1_FIBSEM_HW_CONFIG = CONFIG_PATH + "sim/meteor-tescan-fibsem-sim.odm.yaml"
METEOR_TESCAN1_FIBSEM_SIM_CONFIG = CONFIG_PATH + "sim/meteor-tescan-fibsem-full-sim.odm.yaml"

TEST_NOHW = (os.environ.get("TEST_NOHW", "0") != "0")  # Default to Hw testing


class TestMeteorTescan1Move(move_tfs1_test.TestMeteorTFS1Move):
    """
    Test the MeteorPostureManager functions for Tescan 1
    """
    MIC_CONFIG = METEOR_TESCAN1_CONFIG
    ROTATION_AXES = {'rx', 'rz'}

    @classmethod
    def setUpClass(cls):
        """Set up the test case with Tescan 1 configuration"""
        super().setUpClass()
        cls.stage_bare_md = cls.stage.getMetadata()

    def setUp(self):
        super().setUp()
        # reset stage-bare metadata, so that even if a test modifies it, the next test starts fresh
        self.stage.updateMetadata(self.stage_bare_md)

    def test_switching_consistency(self):
        """Test if switching to and from sem results in the same stage coordinates"""

        # Update the stage metadata according to the example
        # Note: this works for switching posture because the metadata is re-read every time in cryo_switch_sample_position()
        # However, for moving along the sample stage, this would not be sufficient, as the transformations are cached.
        self.stage.updateMetadata({model.MD_CALIB: {"x_0": 1.77472e-03, "y_0": -0.05993e-03, "b_y": -0.297e-03,
                                                    "z_ct": 4.774e-03, "dx": -40.1e-03, "dy": 0.157e-03,
                                                    "version": "tescan_1"}})
        self.stage.updateMetadata({model.MD_FAV_SEM_POS_ACTIVE: {"rx": 0.349065850, "rz": 0.523598775}})  # 20°, 30°
        self.stage.updateMetadata(
            {model.MD_FAV_FM_POS_ACTIVE: {"rx": 0.261799, "rz": -2.6179938779914944}})  # 15°, -150°
        self.linked_stage.updateMetadata({model.MD_ROTATION: 0.6981317})  # pre-tilt 40°
        sem_positions = [{"x": -4.413e-03, "y": -2.13888e-03, "z": 29.95268e-03, "rx": 0.349065850, "rz": 0.523598775},
                         {"x": -0.413e-03, "y": -3.139e-03, "z": 30.637e-03, "rx": 0.349065850, "rz": 0.523598775},
                         {"x": -5.413e-03, "y": -2.139e-03, "z": 29.953e-03, "rx": 0.349065850, "rz": 0.523598775}
                         ]
        # corresponding fm positions
        fm_positions = [
            {"x": -32.137e-03, "y": -12.741e-03, "z": 29.243e-03, "rx": 0.261799, "rz": -2.6179938779914944},
            {"x": -36.137e-03, "y": -12.147e-03, "z": 29.909e-03, "rx": 0.261799, "rz": -2.6179938779914944},
            {"x": -31.137e-03, "y": -12.745e-03, "z": 29.243e-03, "rx": 0.261799, "rz": -2.6179938779914944}
            ]
        for i in range(len(sem_positions)):
            # move to sem
            sem_position = sem_positions[i]
            self.stage.moveAbs(sem_position).result()
            current_stage_position = self.stage.position.value
            current_imaging_mode = self.posture_manager.get_current_posture()
            self.assertEqual(Posture.SEM_IMAGING, current_imaging_mode)
            for axis in sem_position.keys():
                self.assertAlmostEqual(sem_position[axis], current_stage_position[axis], places=4)
            # move to fm
            f = self.posture_manager.switch_posture(Posture.FM_IMAGING)
            f.result()
            current_imaging_mode = self.posture_manager.get_current_posture()
            self.assertEqual(Posture.FM_IMAGING, current_imaging_mode)
            fm_position = fm_positions[i]
            current_stage_position = self.stage.position.value
            for axis in fm_position.keys():
                self.assertAlmostEqual(fm_position[axis], current_stage_position[axis], places=4)
            # move back to sem
            f = self.posture_manager.switch_posture(Posture.SEM_IMAGING)
            f.result()
            current_stage_position = self.stage.position.value
            current_imaging_mode = self.posture_manager.get_current_posture()
            self.assertEqual(Posture.SEM_IMAGING, current_imaging_mode)
            for axis in sem_position.keys():
                self.assertAlmostEqual(sem_position[axis], current_stage_position[axis], places=4)

    def test_rel_move_fm_posture(self):
        f = self.posture_manager.switch_posture(Posture.FM_IMAGING)
        f.result()
        current_imaging_mode = self.posture_manager.get_current_posture()
        self.assertEqual(Posture.FM_IMAGING, current_imaging_mode)

        # relative moves in sample stage coordinates
        sample_stage_moves = [
            {"x": 10e-6, "y": 0},
            {"x": 0, "y": 10e-6},
        ]
        # corresponding stage-bare relative moves (based on "ground truth" tested on hardware)
        stage_bare_moves = [
            {"x": 10e-6, "y": 0, "z": 0},
            {"x": 0, "y": 5.9e-6, "z": 6.7e-6},  # 40° pre-tilt
        ]
        for m_sample, m_bare in zip(sample_stage_moves, stage_bare_moves):
            old_bare_pos = self.stage.position.value
            self.linked_stage.moveRel(m_sample).result()
            new_bare_pos = self.stage.position.value

            exp_bare_pos = old_bare_pos.copy()
            for axis in m_bare.keys():
                exp_bare_pos[axis] += m_bare[axis]
            testing.assert_pos_almost_equal(new_bare_pos, exp_bare_pos, atol=1e-6)

    def test_moving_in_grid1_fm_imaging_area_after_loading(self):
        """Check if the stage moves in the right direction when moving in the fm imaging grid 1 area."""
        super().test_moving_in_grid1_fm_imaging_area_after_loading()

        # move in the same imaging mode using linked YZ stage
        old_stage_pos = self.stage.position.value
        old_linked_yz_pos = self.linked_stage.position.value
        self.linked_stage.moveRel({"y": 1.0e-3}).result()
        new_stage_pos = self.stage.position.value
        new_linked_yz_pos = self.linked_stage.position.value

        self.assertAlmostEqual(old_linked_yz_pos["y"] + 1.0e-3, new_linked_yz_pos["y"], places=3)
        self.assertTrue(old_stage_pos["y"] < new_stage_pos["y"])

        # the stage moved in the right direction if the pre-tilt and tilt angles were maintained
        beta = math.radians(40)
        alpha = math.radians(15)
        ratio = math.cos(alpha + beta) / math.sin(beta)
        estimated_ratio = (old_stage_pos["y"] - new_stage_pos["y"]) / (
                old_stage_pos["z"] - new_stage_pos["z"])  # delta y/ delta z
        self.assertAlmostEqual(ratio, estimated_ratio, places=3)

    def test_unknown_label_at_initialization(self):
        arbitrary_position = {'rx': 0.0, 'rz': math.radians(-60), 'x': 0, 'y': 0, 'z': 40.e-3}
        self.stage.moveAbs(arbitrary_position).result()
        current_imaging_mode = self.posture_manager.get_current_posture()
        self.assertEqual(Posture.UNKNOWN, current_imaging_mode)
        current_grid = self.posture_manager.get_current_grid_label()
        self.assertEqual(current_grid, None)

    def test_stage_to_chamber(self):
        shift = {"x": 100e-6, "z": 50e-6}
        zshift = self.posture_manager._transform_from_chamber_to_stage(shift)
        self.assertAlmostEqual(zshift["x"], shift["x"], places=5)
        self.assertAlmostEqual(zshift["z"], -shift["z"], places=5)


class TestMeteorTescan1FibsemMove(move_tfs3_test.TestMeteorTFS3Move):
    if TEST_NOHW:
        MIC_CONFIG = METEOR_TESCAN1_FIBSEM_SIM_CONFIG
    else:
        MIC_CONFIG = METEOR_TESCAN1_FIBSEM_HW_CONFIG

    ROTATION_AXES = {'rx', 'rz'}

    @classmethod
    def setUpClass(cls):
        # Enable Odemis Advanced, to have access to the milling postures
        cls.odemis_advanced_patcher = mock.patch("odemis.acq.move.ODEMIS_ADVANCED_FLAG", True)
        cls.odemis_advanced_patcher.start()

        testing.start_backend(cls.MIC_CONFIG)
        cls.microscope = model.getMicroscope()
        cls.pm : MeteorTescan1PostureManager = MicroscopePostureManager(microscope=cls.microscope)

        # get the stage components
        cls.stage_bare = model.getComponent(role="stage-bare")
        cls.stage = cls.pm.sample_stage
        cls.stage_bare = model.getComponent(role="stage-bare")
        cls.ebeam = model.getComponent(role="e-beam")
        cls.ion_beam = model.getComponent(role="ion-beam")
        cls.ccd = model.getComponent(role="ccd")
        cls.sem_imaging_scan_rotation = cls.pm._get_sem_imaging_scan_rotation()

        # get the metadata
        cls.stage_md = cls.stage_bare.getMetadata()
        cls.stage_grid_centers = cls.stage_md[model.MD_SAMPLE_CENTERS]
        cls.stage_loading = cls.stage_md[model.MD_FAV_POS_DEACTIVE]

        # Reset to loading position (in case the backend was already running and in a different posture)
        f = cls.pm.switch_posture(Posture.LOADING)
        f.result()

    def _assert_scanner_rotation(self, scanner, expected: float):
        """Check that the scanner rotation, and its MD_ROTATION_COR, both match the expected value."""
        expected = expected % (2 * math.pi)
        self.assertAlmostEqual(scanner.rotation.value % (2 * math.pi), expected, places=6)
        self.assertAlmostEqual(scanner.getMetadata()[model.MD_ROTATION_COR] % (2 * math.pi), expected, places=6)

    def test_fixed_fm_z(self):
        self.skipTest("Test not meaningful for Tescan")

    def test_revert_from_fixed_fm_z(self):
        self.skipTest("Test not meaningful for Tescan")

    def test_fixed_fm_z_restart(self):
        self.skipTest("Test not meaningful for Tescan")

    def test_stage_to_chamber(self):
        # Override, as Tescan has different behaviour: the Z axis is inversely connected the chamber Z
        # go to sem imaging
        f = self.pm.switch_posture(Posture.SEM_IMAGING)
        f.result()
        time.sleep(0.1)

        # calculate the vertical shift in chamber coordinates
        shift = {"x": 100e-6, "z": 50e-6}
        zshift = self.pm._transform_from_chamber_to_stage(shift)
        # Should return the same movement, but with z inverted
        testing.assert_pos_almost_equal(zshift, {"x": shift["x"], "z": -shift["z"]})

    def test_rel_move_fm_posture(self):
        f = self.pm.switch_posture(Posture.FM_IMAGING)
        f.result()
        current_imaging_mode = self.pm.get_current_posture()
        self.assertEqual(Posture.FM_IMAGING, current_imaging_mode)

        # relative moves in sample stage coordinates
        sample_stage_moves = [
            {"x": 10e-6, "y": 0},
            {"x": 0, "y": 10e-6},
        ]
        # Corresponding stage-bare relative moves (based on "ground truth" tested on hardware)
        # The system is configured with a scan rotation of 180°, so all the moves are inverted.
        stage_bare_moves = [
            {"x": -10e-6, "y": 0, "z": 0},
            {"x": 0, "y": -5.9e-6, "z": -6.7e-6},  # 40° pre-tilt
        ]
        for m_sample, m_bare in zip(sample_stage_moves, stage_bare_moves):
            old_bare_pos = self.stage_bare.position.value
            self.stage.moveRel(m_sample).result()
            new_bare_pos = self.stage_bare.position.value

            exp_bare_pos = old_bare_pos.copy()
            for axis in m_bare.keys():
                exp_bare_pos[axis] += m_bare[axis]
            testing.assert_pos_almost_equal(new_bare_pos, exp_bare_pos, atol=1e-6)

    def _get_axes_move_order(self, shift: dict) -> list:
        """Move the sample stage by shift, and return the order in which the stage-bare axes moved."""
        order = []
        prev = [self.stage_bare.position.value]

        def on_pos(pos):
            moved = [a for a in ("y", "z") if abs(pos[a] - prev[0][a]) > 1e-9]
            order.extend(a for a in moved if a not in order)
            prev[0] = pos.copy()

        self.stage_bare.position.subscribe(on_pos)
        try:
            self.stage.moveRel(shift).result()
            for _ in range(20):  # position notifications are asynchronous: wait for both axes
                if len(order) >= 2:
                    break
                time.sleep(0.1)
        finally:
            self.stage_bare.position.unsubscribe(on_pos)
        return order

    def _skip_if_no_slm(self):
        if Posture.SLM_IMAGING not in self.pm.postures:
            self.skipTest("No SLM posture")

    def test_slm_posture_move_order(self):
        """In SLM posture, stage-bare z moves first when increasing, and last when decreasing."""
        self._skip_if_no_slm()
        self.pm.switch_posture(Posture.SLM_IMAGING).result()

        for dy in (200e-6, -200e-6):
            before = self.stage_bare.position.value
            order = self._get_axes_move_order({"y": dy})
            dz = self.stage_bare.position.value["z"] - before["z"]
            self.assertNotAlmostEqual(dz, 0, delta=1e-9)  # a sample y move always involves z
            self.assertEqual(order, ["y", "z"] if dz > 0 else ["z", "y"])

    def test_slm_detection(self):
        """SLM posture is detected only if the stage is at the SLM orientation and the lens arm is engaged."""
        self._skip_if_no_slm()
        self.pm.switch_posture(Posture.SLM_IMAGING).result()
        self.assertEqual(self.pm.get_current_posture(), Posture.SLM_IMAGING)
        self.assertEqual(self.pm.current_posture.value, Posture.SLM_IMAGING)

        # Retract only the lens arm: same stage position, but not SLM anymore
        lens_deactive = self.pm._slm_arm.getMetadata()[model.MD_FAV_POS_DEACTIVE]
        self.pm._slm_arm.moveAbs(lens_deactive).result()
        self.assertEqual(self.pm.get_current_posture(), Posture.MILLING)
        self.assertEqual(self.pm.current_posture.value, Posture.MILLING)

        # Engage it again: back to SLM (the posture VA follows the lens arm)
        lens_active = self.pm._slm_arm.getMetadata()[model.MD_FAV_POS_ACTIVE]
        self.pm._slm_arm.moveAbs(lens_active).result()
        self.assertEqual(self.pm.current_posture.value, Posture.SLM_IMAGING)

    def test_slm_transforms_inverse(self):
        """Transforming a sample-stage position to SLM and back must give the original position."""
        self._skip_if_no_slm()
        self.pm.switch_posture(Posture.SEM_IMAGING).result()
        pos = self.stage_bare.position.value
        lin = {k: v for k, v in pos.items() if k in ("x", "y", "z")}  # rotations are set from the posture MD
        slm_pos = self.pm._transform_from_sem_to_slm(pos)
        mill_pos = self.pm._transform_from_slm_to_milling(slm_pos)
        testing.assert_pos_almost_equal(self.pm._transform_from_milling_to_slm(mill_pos), slm_pos,
                                        match_all=False, atol=1e-5)
        testing.assert_pos_almost_equal(self.pm._transform_from_slm_to_sem(slm_pos), lin,
                                        match_all=False, atol=1e-5)

    def test_slm_switch_cancel(self):
        """Cancelling while the SLM engages stops the move without reaching the SLM posture."""
        self._skip_if_no_slm()
        self.pm.switch_posture(Posture.MILLING).result()

        f = self.pm.switch_posture(Posture.SLM_IMAGING)
        f.cancel()
        with self.assertRaises(CancelledError):
            f.result(timeout=30)
        self.assertTrue(f.cancelled())
        self.assertNotEqual(self.pm.get_current_posture(), Posture.SLM_IMAGING)

        # A new switch must still work afterwards
        self.pm.switch_posture(Posture.SLM_IMAGING).result()
        self.assertEqual(self.pm.get_current_posture(), Posture.SLM_IMAGING)

    def test_fm_shutter_control(self):
        """Test shutter state changes during FM mode transitions."""
        if self.pm.shutter is None:
            self.skipTest("Shutter not available")

        # Move to safe start position
        self.pm.switch_posture(Posture.LOADING).result()

        # Ensure shutter is engaged before engaging the objective, to make it more interesting
        self.pm.shutter.value = True  # True = engaged (closed)
        # Move to FM_IMAGING and check shutter is retracted
        self.pm.switch_posture(Posture.FM_IMAGING).result()
        self.assertEqual(self.pm.shutter.value, False, "Shutter should be retracted for FM")

        # Move to MILLING and check shutter is in auto mode
        self.pm.switch_posture(Posture.MILLING).result()
        self.assertEqual(self.pm.shutter.value, None, "Shutter should be in auto mode")

        # Move back to SEM_IMAGING and check shutter mode is unaltered (auto)
        self.pm.switch_posture(Posture.SEM_IMAGING).result()
        self.assertEqual(self.pm.shutter.value, None, "Shutter should remain in auto mode for SEM")

    def test_milling_angle_callback(self):
        initial_mill_pos_md = self.stage_md.get(model.MD_FAV_MILL_POS_ACTIVE)
        self.assertIsNotNone(initial_mill_pos_md)
        initial_mill_angle = math.radians(10)
        self.stage.updateMetadata({model.MD_FAV_MILL_POS_ACTIVE: {"mill_angle": initial_mill_angle, "rz": initial_mill_pos_md["rz"]}})
        # Now test that when altering the milling angle VA, the metadata is automatically updated.
        self.pm.milling_angle.value = math.radians(22)
        altered_mill_angle_md = self.pm.stage.getMetadata().get(model.MD_FAV_MILL_POS_ACTIVE)["mill_angle"]
        self.assertNotAlmostEqual(initial_mill_angle, altered_mill_angle_md, places=3)

    def test_milling_angle_stable_pos(self):
        # Make sure to start from a valid position
        self.pm.switch_posture(Posture.LOADING).result()
        # Transform to milling posture
        self.pm.switch_posture(Posture.MILLING).result()
        time.sleep(0.5)
        # Store shorthand for sample stage
        sample_stage = self.pm.sample_stage
        # Take note of sample stage pos
        initial_sample_stage_pos = sample_stage.position.value
        # Switch to SEM posture
        self.pm.switch_posture(Posture.SEM_IMAGING).result()
        time.sleep(0.5)
        # For the absolute tolerance, we pick a value that is relatively large (2 times the stage-bare stepsize),
        # but small enough to catch any logical mistakes.
        testing.assert_pos_almost_equal(sample_stage.position.value, initial_sample_stage_pos, atol=2e-6)
        # Switch back to milling posture
        self.pm.switch_posture(Posture.MILLING).result()
        time.sleep(0.5)
        testing.assert_pos_almost_equal(sample_stage.position.value, initial_sample_stage_pos, atol=2e-6)
        # Now change milling angle to check stability; sample stage pos should remain the same.
        milling_angle = math.radians(28)
        self.pm.milling_angle.value = milling_angle
        time.sleep(0.5)
        # Make sure to move the stage to the newly set milling angle
        self.pm.switch_posture(Posture.MILLING).result()
        time.sleep(0.5)
        # Switch to SEM posture
        self.pm.switch_posture(Posture.SEM_IMAGING).result()
        time.sleep(0.5)
        # Increase tolerances a bit more to overcome an accumulating error due to a very fast (and inaccurate) stage.
        testing.assert_pos_almost_equal(sample_stage.position.value, initial_sample_stage_pos, atol=4e-6)
        # Switch back to milling posture
        self.pm.switch_posture(Posture.MILLING).result()
        time.sleep(0.5)
        testing.assert_pos_almost_equal(sample_stage.position.value, initial_sample_stage_pos, atol=4e-6)

    def test_milling_position_contains_only_stage_axes(self):
        sem_position = self.pm.get_target_position(Posture.SEM_IMAGING)
        milling_position = self.pm.to_posture(sem_position, Posture.MILLING)

        self.assertLessEqual(milling_position.keys(), self.stage_bare.axes.keys())

    def test_fib_view_fm_movements(self):
        """Test that milling <> fib-view fm switches work as expected"""
        initial_translation = self.stage_grid_centers[Posture.GRID_1.value]
        initial_orientation = self.pm.get_posture_orientation(Posture.SEM_IMAGING)
        self.stage_bare.moveAbs({**initial_translation, **initial_orientation}).result()
        self.pm.switch_posture(Posture.MILLING).result()
        initial_pos = self.stage_bare.position.value
        self.assertEqual(self.pm.current_posture.value, Posture.MILLING)

        self.pm.switch_posture(Posture.FIB_VIEW_FM).result()
        resulting_posture = self.pm.get_current_posture()
        self.assertEqual(resulting_posture, Posture.FIB_VIEW_FM)

        # Verify that directly going from fib-view fm to fm imaging is not allowed
        with self.assertRaises(ValueError):
            self.pm.switch_posture(Posture.FM_IMAGING).result()

        self.pm.switch_posture(Posture.MILLING).result()
        time.sleep(0.5)
        resulting_posture = self.pm.get_current_posture()
        self.assertEqual(resulting_posture, Posture.MILLING)
        final_pos = self.stage_bare.position.value
        testing.assert_pos_almost_equal(initial_pos, final_pos, atol=3e-6)

    def test_trenching_outside_raw_sem_range(self):
        """Recognize Trenching using its equivalent SEM position."""
        sem_pos = dict(self.stage_grid_centers[Posture.GRID_1.value])
        sem_pos.update(self.stage_md[model.MD_FAV_SEM_POS_ACTIVE])
        sem_range = self.stage_md[model.MD_SEM_IMAGING_RANGE]
        sem_pos["x"] = sem_range["x"][0] + 1e-3
        trenching_pos = self.pm.to_posture(sem_pos, Posture.TRENCHING)
        self.assertGreater(trenching_pos["x"], sem_range["x"][1])
        self.assertEqual(self.pm.get_current_posture(trenching_pos), Posture.TRENCHING)
        trenching_pos["x"] += 0.1
        self.assertEqual(self.pm.get_current_posture(trenching_pos), Posture.UNKNOWN)

    def test_sem_fib_scan_rotation(self):
        """Test that a sequence of posture switches lead to the expected scan rotations"""
        self.pm.switch_posture(Posture.SEM_IMAGING).result()
        # Both scanners always get the same rotation, since these scanners are often used simultaneously for
        # coincidental SEM imaging and MILLING.
        self._assert_scanner_rotation(self.ebeam, self.sem_imaging_scan_rotation)
        self._assert_scanner_rotation(self.ion_beam, self.sem_imaging_scan_rotation)

        # TRENCHING compensates for the 180° stage rotation on both scanners.
        self.pm.switch_posture(Posture.TRENCHING).result()
        self._assert_scanner_rotation(self.ebeam, self.sem_imaging_scan_rotation + math.pi)
        self._assert_scanner_rotation(self.ion_beam, self.sem_imaging_scan_rotation + math.pi)

        # Switching to milling should yield same rotation as SEM imaging
        self.pm.switch_posture(Posture.MILLING).result()
        self._assert_scanner_rotation(self.ebeam, self.sem_imaging_scan_rotation)
        self._assert_scanner_rotation(self.ion_beam, self.sem_imaging_scan_rotation)

    def test_fm_rotation_cor(self):
        """"Test that a sequence of posture switches lead to the expected fm rotation correction"""
        self.pm.switch_posture(Posture.FM_IMAGING).result()
        self.assertAlmostEqual(self.ccd.getMetadata()[model.MD_ROTATION_COR], 0, places=6)
        # FIB_VIEW_FM is only reachable from MILLING
        self.pm.switch_posture(Posture.MILLING).result()
        self.pm.switch_posture(Posture.FIB_VIEW_FM).result()
        self.assertAlmostEqual(self.ccd.getMetadata()[model.MD_ROTATION_COR], math.pi, places=6)

    def test_init_posture_scan_rotation(self):
        """Regression test: when starting Odemis while the microscope is already at a known posture
        (such as MILLING or SEM), the scan rotation and MD_ROTATION_COR must be enforced upon startup."""
        # Move the stage directly to MILLING position without calling switch_posture
        milling_pos = self.pm.get_target_position(Posture.MILLING)
        self.stage_bare.moveAbs(milling_pos).result()

        # Reset scanner rotation and MD_ROTATION_COR to 0
        self.ebeam.rotation.value = 0
        self.ebeam.updateMetadata({model.MD_ROTATION_COR: 0})
        self.ion_beam.rotation.value = 0
        self.ion_beam.updateMetadata({model.MD_ROTATION_COR: 0})

        # Instantiate a new PostureManager (simulating Odemis startup while already in MILLING posture)
        new_pm = MicroscopePostureManager(self.microscope)
        self.assertEqual(new_pm.current_posture.value, Posture.MILLING)

        # Scanners must have rotation and MD_ROTATION_COR enforced so images are not rotated
        self._assert_scanner_rotation(self.ebeam, self.sem_imaging_scan_rotation)
        self._assert_scanner_rotation(self.ion_beam, self.sem_imaging_scan_rotation)

        # Also test FM_IMAGING
        fm_pos = self.pm.get_target_position(Posture.FM_IMAGING)
        self.stage_bare.moveAbs(fm_pos).result()
        self.ccd.updateMetadata({model.MD_ROTATION_COR: -1})
        new_pm = MicroscopePostureManager(self.microscope)
        self.assertEqual(new_pm.current_posture.value, Posture.FM_IMAGING)
        self.assertAlmostEqual(self.ccd.getMetadata()[model.MD_ROTATION_COR], 0, places=6)


if __name__ == "__main__":
    unittest.main()
