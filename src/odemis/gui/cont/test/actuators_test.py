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

from odemis import model
from odemis.driver import simulated
from odemis.gui.cont.actuators import EBeamFocusStageLinkController

logging.getLogger().setLevel(logging.DEBUG)


class TestEBeamFocusStageLinkController(unittest.TestCase):

    def setUp(self):
        self.stage = simulated.Stage("stage", "stage", axes={"z"}, ranges={"z": (-10e-3, 10e-3)})
        self.focus = simulated.Stage("focus", "ebeam-focus", axes={"z"}, ranges={"z": (0, 20e-3)})
        self.focus.moveAbs({"z": 5e-3}).result()
        self.follow = model.BooleanVA(False)
        self.controller = EBeamFocusStageLinkController(self.stage, self.focus, self.follow)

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
