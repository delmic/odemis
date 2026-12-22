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
from concurrent.futures import CancelledError

from odemis import model
from odemis.driver import simulated
from odemis.gui.cont.actuators import EBeamFocusLinkedStage

logging.getLogger().setLevel(logging.DEBUG)


class HalfMoveStage(simulated.Stage):
    """
    Simulated stage which only moves half of the requested relative shift (eg, as a stage
    which would stop early)
    """

    def moveRel(self, shift, **kwargs):
        return super().moveRel({a: s / 2 for a, s in shift.items()}, **kwargs)


class TestEBeamFocusLinkedStage(unittest.TestCase):

    def setUp(self):
        self.stage = simulated.Stage("stage", "stage", axes={"x", "z"},
                                     ranges={"x": (-10e-3, 10e-3), "z": (-10e-3, 10e-3)})
        self.addCleanup(self.stage.terminate)
        self.focus = simulated.Stage("focus", "ebeam-focus", axes={"z"}, ranges={"z": (0, 20e-3)})
        self.addCleanup(self.focus.terminate)
        self.focus.moveAbs({"z": 5e-3}).result()
        self.linked = model.BooleanVA(False)
        # Cleanups are called in reverse order => the wrappers are terminated before the stages
        self.lstage = EBeamFocusLinkedStage(self.stage, self.focus, self.linked)
        self.addCleanup(self.lstage.terminate)

    def test_wrapper(self):
        """The wrapper can be used in place of the stage"""
        self.assertEqual(self.lstage.name, self.stage.name)
        self.assertEqual(self.lstage.role, self.stage.role)
        self.assertEqual(set(self.lstage.axes), set(self.stage.axes))
        self.assertIs(self.lstage.position, self.stage.position)
        self.assertIs(self.lstage.speed, self.stage.speed)
        self.assertEqual(self.lstage.dependencies.value, {self.stage})
        self.lstage.updateMetadata({model.MD_POS_COR: (1e-6, 2e-6)})
        self.assertEqual(self.stage.getMetadata()[model.MD_POS_COR], (1e-6, 2e-6))
        self.assertEqual(self.lstage.getMetadata()[model.MD_POS_COR], (1e-6, 2e-6))

    def test_follow_rel(self):
        """The e-beam focus moves by the same amount as the stage Z, when following"""
        self.linked.value = True
        self.lstage.moveRel({"z": 1e-3}).result()
        self.assertAlmostEqual(self.stage.position.value["z"], 1e-3)
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_follow_abs(self):
        """The e-beam focus follows absolute moves of the stage Z"""
        self.lstage.moveAbs({"z": 1e-3}).result()
        self.linked.value = True
        self.lstage.moveAbs({"z": -1e-3}).result()
        self.assertAlmostEqual(self.focus.position.value["z"], 3e-3)

    def test_not_follow(self):
        """The e-beam focus doesn't move with the stage, when not following"""
        self.lstage.moveRel({"z": 1e-3}).result()
        self.assertAlmostEqual(self.stage.position.value["z"], 1e-3)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

        self.linked.value = True
        self.linked.value = False
        self.lstage.moveRel({"z": 1e-3}).result()
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

    def test_no_z_move(self):
        """A stage move without Z doesn't move the e-beam focus"""
        self.linked.value = True
        self.lstage.moveRel({"x": 1e-3}).result()
        self.assertAlmostEqual(self.stage.position.value["x"], 1e-3)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

    def test_external_move(self):
        """A stage move not requested via the wrapper (eg, from the SEM software) doesn't move the focus"""
        self.linked.value = True
        self.stage.moveRel({"z": 1e-3}).result()
        time.sleep(0.2)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

        # The next move via the wrapper only follows its own shift
        self.lstage.moveRel({"z": 1e-3}).result()
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_queued_moves(self):
        """Moves requested before the previous one is over are all followed"""
        self.linked.value = True
        self.stage.speed.value = {"x": 1, "z": 10e-3}  # 0.1 s per move
        fs = [self.lstage.moveRel({"z": 1e-3}) for _ in range(3)]
        fs.append(self.lstage.moveAbs({"z": 2e-3}))
        for f in fs:
            f.result()
        self.assertAlmostEqual(self.stage.position.value["z"], 2e-3)
        self.assertAlmostEqual(self.focus.position.value["z"], 7e-3)

    def test_actual_shift(self):
        """The e-beam focus follows the actual stage shift, not the requested one"""
        stage = HalfMoveStage("stage half", "stage", axes={"z"}, ranges={"z": (-10e-3, 10e-3)})
        self.addCleanup(stage.terminate)
        lstage = EBeamFocusLinkedStage(stage, self.focus, self.linked)
        self.addCleanup(lstage.terminate)
        self.linked.value = True
        lstage.moveRel({"z": 2e-3}).result()
        self.assertAlmostEqual(stage.position.value["z"], 1e-3)
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_cancel_running(self):
        """When the move is cancelled, the e-beam focus follows the stage Z shift which actually happened"""
        self.linked.value = True
        self.stage.speed.value = {"x": 1, "z": 2e-3}  # 0.5 s
        f = self.lstage.moveRel({"z": 1e-3})
        time.sleep(0.1)
        f.cancel()
        with self.assertRaises(CancelledError):
            f.result()
        # The simulated stage cannot stop a running move => it ends the move anyway
        self.lstage.moveRel({"z": 0}).result()  # wait for the cancelled request to be over
        shift = self.stage.position.value["z"]
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3 + shift)

    def test_cancel_pending(self):
        """A cancelled move which hasn't started doesn't move the stage, nor the focus"""
        self.linked.value = True
        self.stage.speed.value = {"x": 1, "z": 10e-3}  # 0.1 s per move
        f1 = self.lstage.moveRel({"z": 1e-3})
        f2 = self.lstage.moveRel({"z": 1e-3})
        self.assertTrue(f2.cancel())
        f1.result()
        time.sleep(0.2)
        self.assertAlmostEqual(self.stage.position.value["z"], 1e-3)
        self.assertAlmostEqual(self.focus.position.value["z"], 6e-3)

    def test_stop(self):
        """stop() cancels the pending moves"""
        self.linked.value = True
        self.stage.speed.value = {"x": 1, "z": 10e-3}  # 0.1 s per move
        fs = [self.lstage.moveRel({"z": 1e-3}) for _ in range(5)]
        time.sleep(0.05)
        self.lstage.stop()
        for f in fs:
            try:
                f.result()
            except CancelledError:
                pass
        time.sleep(0.3)
        # Whatever was actually done, the focus followed the stage
        self.assertLess(self.stage.position.value["z"], 5e-3)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3 + self.stage.position.value["z"])

    def test_unlink_during_move(self):
        """If the user unlinks during the move, the e-beam focus is not moved"""
        self.linked.value = True
        self.stage.speed.value = {"x": 1, "z": 2e-3}  # 0.5 s
        f = self.lstage.moveRel({"z": 1e-3})
        time.sleep(0.1)
        self.linked.value = False
        f.result()
        self.assertAlmostEqual(self.stage.position.value["z"], 1e-3)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)

    def test_factor(self):
        """The e-beam focus moves by the stage Z shift multiplied by the factor"""
        lstage = EBeamFocusLinkedStage(self.stage, self.focus, self.linked, factor=-0.5)
        self.addCleanup(lstage.terminate)
        self.linked.value = True
        lstage.moveRel({"z": 1e-3}).result()
        self.assertAlmostEqual(self.focus.position.value["z"], 4.5e-3)

    def test_factor_zero(self):
        """A factor of 0 is refused"""
        with self.assertRaises(ValueError):
            EBeamFocusLinkedStage(self.stage, self.focus, self.linked, factor=0)

    def test_focus_move_failure(self):
        """If the e-beam focus fails to move, the move fails and it stops following the stage"""
        self.focus.moveAbs({"z": 19.5e-3}).result()
        self.linked.value = True
        f = self.lstage.moveRel({"z": 1e-3})  # Focus would go to 20.5 mm => out of range
        with self.assertRaises(ValueError):
            f.result()
        self.assertFalse(self.linked.value)
        self.assertAlmostEqual(self.stage.position.value["z"], 1e-3)

        # The next stage move should not move the focus anymore
        self.lstage.moveRel({"z": -1e-3}).result()
        self.assertAlmostEqual(self.focus.position.value["z"], 19.5e-3)

    def test_stage_move_failure(self):
        """If the stage move fails, the error is reported, and the link is kept"""
        self.linked.value = True
        with self.assertRaises(ValueError):
            self.lstage.moveRel({"z": 20e-3}).result()  # out of range
        self.assertTrue(self.linked.value)
        self.assertAlmostEqual(self.focus.position.value["z"], 5e-3)


if __name__ == "__main__":
    unittest.main()
