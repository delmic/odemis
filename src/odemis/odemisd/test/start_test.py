# -*- coding: utf-8 -*-
"""
Created on 4 May 2022

@author: Kleijwegt

Copyright © 2022 Kleijwegt, Delmic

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

import contextlib
import multiprocessing
import os
import queue
import subprocess
import sys
import time
import unittest
from typing import Any, Callable, List, Optional, Tuple
from unittest import mock

import notify2

import odemis
from odemis.odemisd import start
from odemis.odemisd.start import find_gui_process, is_gui_running, run_model_options
from odemis.util import testing

CONFIG_PATH = os.path.dirname(odemis.__file__) + "/../../install/linux/usr/share/odemis/"
SECOM_CONFIG = CONFIG_PATH + "sim/secom-sim.odm.yaml"

# Use "spawn" so that the child is a fresh interpreter: no wx, Pyro or thread
# state is inherited from the test process (or from previous test runs).
MP_CONTEXT = multiprocessing.get_context("spawn")


def run_start_main(args: List[str], calls: "multiprocessing.Queue", mock_dialogs: bool) -> None:
    """
    Run odemis-start main() in the current process, with notify2 mocked.
    Meant to be the target of a separate process, so that main() (and the wx.App
    it creates) runs on the main thread of its own process, like in production.
    Every call to notify2.init() and Notification.update() is reported on the
    queue, so that the test process can check them.
    The process exits with the return value of main().

    :param args: the command line arguments to pass to main()
    :param calls: queue on which (function name, arguments) tuples are put
    :param mock_dialogs: if True, the blocking error dialogs (display_log() and
      show_error_box()) are not shown, but only reported on the queue. This is
      needed for automated tests, because when the GUI is closed less than 10s
      after starting, main() considers it failed and shows the log in a modal dialog.
    """
    def recorder(name: str) -> Callable[..., None]:
        """
        :param name: the name under which the calls are reported on the queue
        :returns: a function which reports its (positional) arguments on the queue
        """
        def record(*a: Any, **kw: Any) -> None:
            """
            Report a call on the queue.

            :param a: positional arguments of the call, which are reported
            :param kw: keyword arguments of the call, which are ignored
            """
            calls.put((name, a))
        return record

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(notify2, "init", side_effect=recorder("init")))
        notif_cls = stack.enter_context(mock.patch.object(notify2, "Notification"))
        notif_cls.return_value.update.side_effect = recorder("update")
        if mock_dialogs:
            stack.enter_context(mock.patch.object(start, "display_log", side_effect=recorder("display_log")))
            stack.enter_context(mock.patch.object(start, "show_error_box", side_effect=recorder("show_error_box")))
        ret = start.main(args)
    sys.exit(ret)


class StartTestCase(unittest.TestCase):

    def setUp(self):
        self._start_proc: Optional[multiprocessing.Process] = None
        self._calls = MP_CONTEXT.Queue()

        try:
            testing.stop_backend()
        except IOError:
            pass
        self._kill_gui_process()

    def tearDown(self):
        try:
            # Closing the GUI should make main() return (as the error dialogs are
            # mocked), and so the process end
            self._kill_gui_process()
        finally:
            # Even if closing the GUI failed, clean up the rest, so that nothing
            # is left running for the next tests. The pkill error is still raised.
            if self._start_proc is not None:
                self._start_proc.join(10)
                if self._start_proc.is_alive():
                    # Unexpected: main() is blocked (eg, on the back-end start dialog)
                    self._start_proc.terminate()
                    self._start_proc.join(5)
                if self._start_proc.is_alive():
                    self._start_proc.kill()
                    self._start_proc.join()

            try:
                testing.stop_backend()
            except IOError:
                pass

            self._calls.close()
            self._calls.join_thread()

    def _kill_gui_process(self):
        """
        Force-terminate any lingering odemis-gui process. Done unconditionally,
        as a crashed GUI might not have a window called "Odemis".
        """
        cmd = ["pkill", "-f", "odemis.gui.main"]
        ret = subprocess.call(cmd)
        if ret == 0:
            time.sleep(1)  # Wait for the Odemis GUI to properly close
        elif ret > 1:  # 1 means no matching process was found, anything else is a failure
            raise subprocess.CalledProcessError(ret, cmd)

    def _start_main(self, args: List[str], mock_dialogs: bool = True) -> None:
        """
        Run odemis-start main() in a separate process.

        :param args: the command line arguments to pass to main()
        :param mock_dialogs: if True, the blocking error dialogs are not shown (see run_start_main())
        """
        self._start_proc = MP_CONTEXT.Process(target=run_start_main, args=(args, self._calls, mock_dialogs),
                                              name="odemis-start", daemon=True)
        self._start_proc.start()

    def _get_calls(self) -> List[Tuple[str, tuple]]:
        """
        :returns: all the notify2 calls reported so far by the child process
        """
        calls = []
        while True:
            try:
                calls.append(self._calls.get(timeout=1))
            except queue.Empty:
                return calls

    def test_odemis_start_default(self):
        # The back-end is stopped, so main() will start it, and then the GUI
        self._start_main([" ", SECOM_CONFIG])

        # Poll for the GUI process to appear, rather than using a fixed sleep
        timeout = 60  # s
        end_time = time.monotonic() + timeout
        while time.monotonic() < end_time:
            if is_gui_running():
                break
            if not self._start_proc.is_alive():
                self.fail("odemis-start ended early with exit code %s" % (self._start_proc.exitcode,))
            time.sleep(1)

        self.assertTrue(is_gui_running())

        # A GUI which crashes while starting (eg, on an import error) can still be
        # briefly detected, as only its process is looked up.
        # So check it's still running a little later. Same as odemis-start, which
        # considers that a GUI closing within 10 s has failed.
        time.sleep(10)
        self.assertTrue(is_gui_running(), "GUI stopped within 10 s after starting")

        calls = self._get_calls()
        # start.get_notify_object()
        init_calls = [a for n, a in calls if n == "init"]
        self.assertEqual(init_calls, [("Odemis",)])
        # start.BackendStarter.show_popup(), internally start.BackendStarter._notif.update()
        update_calls = [a for n, a in calls if n == "update"]
        self.assertTrue(update_calls, "No notification update received, all calls: %s" % (calls,))
        self.assertEqual(update_calls[-1], ("Odemis back-end successfully started",
                                            "Graphical interface will now start.",
                                            "odemis"))

    @unittest.skip("This is a test which can only be run manually, see docstring on how to use it.")
    def test_odemis_start_with_an_error(self):
        """
        To run this test an error needs to be raised when starting the GUI.
        This error can be added manually by adding for example "raise ValueError" to a tab which is used by SECOM. The
        user should also close the pop-up windows which show the logs so that the process 'main(["", SECOM_CONFIG])'
        finishes.
        """
        self._start_main(["", SECOM_CONFIG], mock_dialogs=False)
        time.sleep(30)  # Give the back-end & GUI time to properly start
        # Give the test-user time to close the pop-up dialogs for "main" in the process to finish
        self._start_proc.join(10)

        self.assertFalse(is_gui_running())
        self.assertFalse(self._start_proc.is_alive())
        self.assertGreater(self._start_proc.exitcode, 0)


class GuiDetectionTestCase(unittest.TestCase):
    """Tests for the function used to detect the GUI process."""

    def _start_fake_gui(self, *args: str) -> subprocess.Popen:
        """
        Start a process whose command line looks like "python3 ... -m <args>".

        :param args: arguments placed after "-m" on the command line
        :returns: the process started, which is terminated at the end of the test
        """
        # With -c, the rest of the arguments is ignored, but visible on the command line
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "-m", *args])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        return proc

    def test_find_gui_process(self):
        proc = self._start_fake_gui("fake.gui.main")
        self.assertTrue(find_gui_process("fake.gui.main"))
        self.assertFalse(find_gui_process("fake.gui.mai"))  # Only full module name matches
        self.assertFalse(find_gui_process("fake.gui.main", standalone=True))
        proc.terminate()
        proc.wait()
        self.assertFalse(find_gui_process("fake.gui.main"))

    def test_find_gui_process_standalone(self):
        # A viewer is not the main GUI
        self._start_fake_gui("fake.gui.main", "--standalone", "--file", "test.h5")
        self.assertFalse(find_gui_process("fake.gui.main"))
        self.assertTrue(find_gui_process("fake.gui.main", standalone=True))


class RunModelOptionsTestCase(unittest.TestCase):
    """Unit tests for run_model_options(), exercising glob pattern expansion."""

    def test_glob_expansion_single_pattern(self):
        """A wildcard pattern matching sim files is expanded and odemis-select-mic-start is called
        with the resulting file list."""
        pattern = CONFIG_PATH + "sim/*.yaml"
        with mock.patch("odemis.odemisd.start.subprocess.call", return_value=0) as mock_call, \
             mock.patch("odemis.odemisd.start.show_error_box"):
            ret = run_model_options(pattern)

        self.assertEqual(ret, 0)
        mock_call.assert_called_once()
        call_args = mock_call.call_args[0][0]  # positional first arg: the list
        self.assertEqual(call_args[0], "odemis-select-mic-start")
        # The known secom-sim file must be among the expanded paths
        self.assertIn(SECOM_CONFIG, call_args[1:])
        # There should be multiple files
        self.assertGreater(len(call_args[1:]), 1)

    def test_glob_expansion_multiple_patterns(self):
        """Two space-separated patterns are each expanded and all matches are forwarded."""
        optical_config = CONFIG_PATH + "sim/optical-sim.odm.yaml"
        pattern = '"%s" "%s"' % (SECOM_CONFIG, optical_config)
        with mock.patch("odemis.odemisd.start.subprocess.call", return_value=0) as mock_call, \
             mock.patch("odemis.odemisd.start.show_error_box"):
            run_model_options(pattern)

        call_args = mock_call.call_args[0][0]
        self.assertIn(SECOM_CONFIG, call_args)
        self.assertIn(optical_config, call_args)

    def test_no_match_raises_value_error(self):
        """A pattern that matches no files raises ValueError and shows an error box."""
        pattern = "/nonexistent/path/that/does/not/exist/*.yaml"
        with mock.patch("odemis.odemisd.start.subprocess.call") as mock_call, \
             mock.patch("odemis.odemisd.start.show_error_box") as mock_error_box:
            with self.assertRaises(ValueError):
                run_model_options(pattern)

        mock_error_box.assert_called_once()
        mock_call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
