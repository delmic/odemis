# -*- coding: utf-8 -*-
"""
Copyright © 2026 Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the terms of the GNU
General Public License version 2 as published by the Free Software Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even
the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General
Public License for more details.

You should have received a copy of the GNU General Public License along with Odemis. If not,
see http://www.gnu.org/licenses/.
"""
import logging
import time
import unittest
import unittest.mock

from odemis import model
from odemis.driver import simulated
from odemis.gui.cont.actuators import EBeamFocusFollowStageController

logging.getLogger().setLevel(logging.DEBUG)


class TestEBeamFocusStageLinkController(unittest.TestCase):

    def setUp(self):
        self.stage = simulated.Stage("stage", "stage", axes={"z"}, ranges={"z": (-10e-3, 10e-3)})
        self.focus = simulated.Stage("focus", "ebeam-focus", axes={"z"}, ranges={"z": (0, 20e-3)})
        self.focus.moveAbs({"z": 5e-3}).result()
        self.follow = model.BooleanVA(False)
        self.controller = EBeamFocusFollowStageController(self.stage, self.focus, self.follow)

    def tearDown(self):
        self.stage.terminate()
        self.focus.terminate()

    def test_follow(self):
        """The e-beam focus moves by the same amount as the stage Z, when following"""
        self.follow.value = True
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.5)  # The focus move is started asynchronously
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_not_follow(self):
        """The e-beam focus doesn't move with the stage, after unlinking"""
        self.follow.value = True
        self.follow.value = False
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

    def test_relink(self):
        """The e-beam focus follows the stage again, after unlinking and linking again"""
        self.follow.value = True
        self.follow.value = False
        self.follow.value = True
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_relink_keeps_stage_subscription(self):
        """
        Linking and unlinking doesn't (un)subscribe to the stage position, as subscribing to a proxy
        VA while holding the lock could deadlock with an in-flight position update
        """
        n_listeners = len(self.stage.position._listeners)
        self.follow.value = True
        self.assertEqual(len(self.stage.position._listeners), n_listeners)
        self.follow.value = False
        self.assertEqual(len(self.stage.position._listeners), n_listeners)

    def test_follow_uses_latest_value(self):
        """A late notification with an outdated value doesn't change the link state"""
        self.follow.value = True
        # Simulate a notification (True) delivered after the VA was set to False
        self.follow._value = False
        self.controller._on_follow(True)
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

    def test_link_failure(self):
        """If the stage position cannot be read when linking, the link is not established, and can be retried"""
        stage = self.stage
        self.controller._stage = unittest.mock.Mock(wraps=stage)
        type(self.controller._stage).position = unittest.mock.PropertyMock(side_effect=IOError("Connection lost"))
        self.follow.value = True
        self.assertFalse(self.follow.value)

        # Once the stage position can be read again, linking works
        self.controller._stage = stage
        self.follow.value = True
        self.assertTrue(self.follow.value)
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_outdated_stage_pos(self):
        """A stage position notification from before linking doesn't move the e-beam focus"""
        self.follow.value = True
        # Simulate a notification which was queued before linking, with an outdated stage Z
        self.controller._on_stage_pos({"z": 1e-3})
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

        # Actual stage moves are still followed
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_stage_pos_read_failure(self):
        """If the stage position cannot be read while following, the e-beam focus stops following"""
        self.follow.value = True
        stage = self.stage
        self.controller._stage = unittest.mock.Mock(wraps=stage)
        type(self.controller._stage).position = unittest.mock.PropertyMock(side_effect=IOError("Connection lost"))
        self.controller._on_stage_pos({"z": 1e-3})
        self.assertFalse(self.follow.value)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

    def test_focus_move_failure_cancels_pending(self):
        """After a focus move fails, the focus moves still queued are not executed"""
        self.focus.moveAbs({"z": 19.9e-3}).result()
        self.focus.speed.value = {"z": 0.1e-3}  # 0.1 mm/s => 0.5 s for the first move, so the next ones are queued
        self.follow.value = True
        self.stage.moveRel({"z": 0.05e-3}).result()  # => 19.95 mm
        self.stage.moveRel({"z": 0.1e-3}).result()  # => 20.05 mm => out of range
        self.stage.moveRel({"z": -0.05e-3}).result()  # would be 19.9 mm (after 0.5 s), but should be cancelled
        time.sleep(2)
        self.assertFalse(self.follow.value)
        self.assertAlmostEqual(self.focus.position.value["z"], 19.95e-3)

    def test_old_failure_keeps_new_link(self):
        """A failure of a focus move requested before relinking doesn't stop the new link"""
        self.follow.value = True
        old_link_id = self.controller._link_id
        self.follow.value = False
        self.follow.value = True
        self.controller._on_focus_move_failed(old_link_id)
        self.assertTrue(self.follow.value)
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_factor(self):
        """The e-beam focus moves by the stage Z shift multiplied by the factor"""
        follow = model.BooleanVA(False)  # Separate VA, so that the default controller doesn't follow
        controller = EBeamFocusFollowStageController(self.stage, self.focus, follow, factor=-0.5)
        follow.value = True
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 4.5e-3)

    def test_factor_zero(self):
        """A factor of 0 is refused"""
        with self.assertRaises(ValueError):
            EBeamFocusFollowStageController(self.stage, self.focus, self.follow, factor=0)

    def test_focus_move_failure(self):
        """If the e-beam focus fails to move, it stops following the stage"""
        self.focus.moveAbs({"z": 19.5e-3}).result()
        self.follow.value = True
        self.stage.moveRel({"z": 1e-3}).result()  # Focus would go to 20.5 mm => out of range
        time.sleep(0.5)
        self.assertFalse(self.follow.value)

        # The next stage move should not move the focus anymore
        self.stage.moveRel({"z": -1e-3}).result()
        time.sleep(0.5)
        self.assertAlmostEqual(self.focus.position.value["z"], 19.5e-3)


if __name__ == "__main__":
    unittest.main()
