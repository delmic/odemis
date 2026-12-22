# -*- coding: utf-8 -*-
"""
Created on 21 December 2026

@author: Éric Piel

Copyright © 2026 Éric Piel, Delmic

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

import json
import logging
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Dict, List

import odemis
from odemis.util import telemetry

logging.getLogger().setLevel(logging.DEBUG)


def decode_record(payload: bytes) -> Dict[str, str]:
    """
    Decode a datagram following the journald native protocol.
    :param payload: the datagram.
    :returns: field name -> value.
    """
    fields = {}
    i = 0
    while i < len(payload):
        nl = payload.index(b"\n", i)
        line = payload[i:nl]
        if b"=" in line:
            key, val = line.split(b"=", 1)
            i = nl + 1
        else:  # Binary-safe form
            key = line
            length = struct.unpack("<Q", payload[nl + 1:nl + 9])[0]
            val = payload[nl + 9:nl + 9 + length]
            i = nl + 9 + length + 1
        fields[key.decode("ascii")] = val.decode("utf-8")
    return fields


class TelemetryTestBase(unittest.TestCase):
    """
    Redirect the telemetry to temporary files, and to a local socket which plays the role
    of journald.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._orig = (telemetry.CONFIG_PATH, telemetry.SESSION_PATH, telemetry.SOCKET_PATH)
        telemetry.CONFIG_PATH = tmp / "data_sharing.config"
        telemetry.SESSION_PATH = tmp / "telemetry_session"
        telemetry.SOCKET_PATH = str(tmp / "socket")
        self.receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.receiver.bind(telemetry.SOCKET_PATH)
        self.receiver.settimeout(0.5)

    def tearDown(self) -> None:
        self.receiver.close()
        telemetry.CONFIG_PATH, telemetry.SESSION_PATH, telemetry.SOCKET_PATH = self._orig
        self._tmp.cleanup()

    def set_config(self, enabled: bool) -> None:
        """
        :param enabled: the telemetry value written in the configuration file.
        """
        telemetry.CONFIG_PATH.write_text("[general]\nacquisition_analytics = false\ntelemetry = %s\n"
                                         % ("true" if enabled else "false",))

    def receive_all(self) -> List[Dict[str, str]]:
        """
        :returns: all the records received so far.
        """
        records = []
        while True:
            try:
                records.append(decode_record(self.receiver.recv(1 << 20)))
            except socket.timeout:
                return records


class TestLog(TelemetryTestBase):

    def test_log_enabled(self):
        """An event is sent with all its arguments, as strings, with the TELEMETRY_ prefix."""
        self.set_config(True)
        telemetry.log("hw_metric", component="Camera", role="ccd", property="temperature",
                      value=-25.5, unit="C")
        records = self.receive_all()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["TELEMETRY_EVENT"], "hw_metric")
        self.assertEqual(rec["TELEMETRY_COMPONENT"], "Camera")
        self.assertEqual(rec["TELEMETRY_VALUE"], "-25.5")

    def test_log_disabled(self):
        """Nothing is sent if the config file disables it, or is missing."""
        telemetry.log("app_start", component="gui", microscope="sparc2")
        self.set_config(False)
        telemetry.log("app_start", component="gui", microscope="sparc2")
        self.assertEqual(self.receive_all(), [])

    def test_invalid_args(self):
        """Reserved or invalid arguments are rejected, without raising."""
        self.set_config(True)

        class Unprintable:
            def __str__(self):
                raise TypeError("no way")

        telemetry.log("test", timestamp="12")
        telemetry.log("test", event="foo")
        telemetry.log("test", value=Unprintable())
        telemetry.log("bad event name!")
        self.assertEqual(self.receive_all(), [])

    def test_clean_values(self):
        """Values are anonymized, made printable, and truncated to 4 KB."""
        self.set_config(True)
        telemetry.log("test", path="/home/jdoe/data/acq.h5", ctrl="a\tb\x01c\nd", big="é" * 5000)
        rec = self.receive_all()[0]
        self.assertEqual(rec["TELEMETRY_PATH"], "/home/[user]/data/acq.h5")
        self.assertEqual(rec["TELEMETRY_CTRL"], "a    b\ufffdc\nd")
        self.assertLessEqual(len(rec["TELEMETRY_BIG"].encode("utf-8")), telemetry.MAX_VALUE_LENGTH)

    def test_no_journald(self):
        """If journald is not available, log() doesn't raise."""
        self.set_config(True)
        telemetry.SOCKET_PATH = "/nonexistent/socket"
        telemetry.log("test", value="1")

    def test_journald_busy(self):
        """If journald doesn't read the records, log() drops them instead of blocking."""
        self.set_config(True)

        def log_many():
            for i in range(2000):  # More than the receive queue can contain
                telemetry.log("test", value=str(i))

        t = threading.Thread(target=log_many, daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "log() blocked when journald was busy")
        self.assertLess(len(self.receive_all()), 2000)

    def test_speed(self):
        """log() takes less than 1 ms (99th percentile)."""
        self.set_config(True)
        durations = []
        for i in range(200):
            start = time.perf_counter()
            telemetry.log("test", value=i)
            durations.append(time.perf_counter() - start)
            if i % 50 == 0:
                self.receive_all()  # Avoid filling up the socket buffer
        durations.sort()
        self.assertLess(durations[int(len(durations) * 0.99)], 1e-3)


class TestConsent(TelemetryTestBase):

    def test_session_override(self):
        """The session file overrides the config, in both directions, and is re-read when it changes."""
        self.set_config(False)
        self.assertFalse(telemetry.get_consent())

        # Enable for the session
        telemetry.set_session_consent(True)
        self.assertEqual(telemetry.SESSION_PATH.read_text().strip(), "true")
        self.assertTrue(telemetry.get_consent())
        self.assertFalse(telemetry.get_consent_default())
        records = self.receive_all()
        self.assertEqual([r["TELEMETRY_STATE"] for r in records], ["session_active"])

        # Back to the default => no more session file, and the state change is still recorded
        telemetry.set_session_consent(False)
        self.assertFalse(telemetry.SESSION_PATH.exists())
        self.assertFalse(telemetry.get_consent())
        records = self.receive_all()
        self.assertEqual([r["TELEMETRY_STATE"] for r in records], ["deactive"])

        # Config enabled, session disabled
        self.set_config(True)
        self.assertTrue(telemetry.get_consent())
        telemetry.set_session_consent(False)
        self.assertEqual(telemetry.SESSION_PATH.read_text().strip(), "false")
        self.assertFalse(telemetry.get_consent())
        records = self.receive_all()
        self.assertEqual([r["TELEMETRY_STATE"] for r in records], ["session_deactive"])
        telemetry.log("test")
        self.assertEqual(self.receive_all(), [])

        # The GUI closes => the default applies again
        telemetry.reset_session_consent()
        self.assertFalse(telemetry.SESSION_PATH.exists())
        self.assertTrue(telemetry.get_consent())

    def test_session_file_written_by_other_process(self):
        """A change of the session file by another process is detected."""
        self.set_config(True)
        self.assertTrue(telemetry.get_consent())
        telemetry.SESSION_PATH.write_text("false\n")
        self.assertFalse(telemetry.get_consent())
        telemetry.SESSION_PATH.write_text("garbage")
        self.assertTrue(telemetry.get_consent())


class TestExceptions(TelemetryTestBase):

    @classmethod
    def setUpClass(cls) -> None:
        telemetry.log_exceptions()

    def test_logging_exception(self):
        """logging.exception() records an exception event."""
        self.set_config(True)
        try:
            int("not a number")
        except ValueError:
            logging.exception("Failed to convert")
        rec = self.receive_all()[0]
        self.assertEqual(rec["TELEMETRY_EVENT"], "exception")
        self.assertEqual(rec["TELEMETRY_TYPE"], "ValueError")
        self.assertIn("not a number", rec["TELEMETRY_MESSAGE"])
        self.assertTrue(rec["TELEMETRY_LOCATION"].startswith("odemis/util/test/telemetry_test.py:"))
        self.assertIn("Traceback", rec["TELEMETRY_BACKTRACE"])

        # Nothing if disabled
        self.set_config(False)
        try:
            int("not a number")
        except ValueError:
            logging.exception("Failed to convert")
        self.assertEqual(self.receive_all(), [])

    def test_uncaught_thread_exception(self):
        """An uncaught exception in a thread records an exception event."""
        self.set_config(True)

        def fail():
            raise KeyError("missing")

        t = threading.Thread(target=fail)
        t.start()
        t.join()
        records = self.receive_all()
        self.assertEqual([r["TELEMETRY_TYPE"] for r in records], ["KeyError"])

    def test_remote_and_long_backtrace(self):
        """The remote backtrace is used for the location, and the top of a long backtrace is clipped."""
        self.set_config(True)

        # Very long remote backtrace (as Python compresses the local recursion)
        foo_path = os.path.join(os.path.dirname(odemis.__file__), "driver", "foo.py")
        ex = IOError("hardware failed")
        ex._pyroTraceback = (['Traceback (most recent call last):\n'] +
                             ['  File "%s", line %d, in f%d\n' % (foo_path, i, i) for i in range(200)] +
                             ['  File "%s", line 42, in bar\n' % (foo_path,),
                              'OSError: hardware failed\n'])
        try:
            raise ex
        except IOError:
            telemetry.log_exception(*sys.exc_info())
        rec = self.receive_all()[0]
        self.assertEqual(rec["TELEMETRY_LOCATION"], "odemis/driver/foo.py:42")
        bt = rec["TELEMETRY_BACKTRACE"]
        self.assertLessEqual(len(bt.encode("utf-8")), telemetry.MAX_VALUE_LENGTH)
        self.assertTrue(bt.startswith("[...]\n"))
        self.assertTrue(bt.endswith("OSError: hardware failed\n"))


    def test_paths_removed(self):
        """The file paths are removed from the message and the backtrace, but not from the frames."""
        self.set_config(True)
        fn = "/nonexistent/John Smith/sample.h5"  # Not in the source line of the frame
        try:
            open(fn)
        except OSError:
            logging.exception("Failed to open file")
        rec = self.receive_all()[0]
        self.assertEqual(rec["TELEMETRY_MESSAGE"], "[Errno 2] No such file or directory: '[path]'")
        bt = rec["TELEMETRY_BACKTRACE"]
        self.assertNotIn("John", bt)
        self.assertIn('File "%s"' % (telemetry.anonymize(os.path.abspath(__file__)),), bt)

    def test_remove_paths(self):
        self.assertEqual(telemetry.remove_paths(r"see /mnt/a.h5, C:\b.tif, \\nas\c and smb://nas/d"),
                         "see [path], [path], [path] and [path]")
        self.assertEqual(telemetry.remove_paths("""No such file: "/mnt/O'Brien/a.h5". Done in /tmp/x."""),
                         "No such file: \"[path]\". Done in [path].")
        text = "speed in mm/s and/or N/A, ratio 1/2, http://example.com/x, port /dev/ttyUSB0: busy"
        self.assertEqual(telemetry.remove_paths(text), text)

    def test_relative_location(self):
        """The location is relative to the Python module directories, but not to any sys.path entry."""
        odemis_file = os.path.join(os.path.dirname(odemis.__file__), "driver", "foo.py")
        self.assertEqual(telemetry._get_relative_source_path(odemis_file), "odemis/driver/foo.py")
        sys.path.append("/")
        try:
            self.assertEqual(telemetry._get_relative_source_path("/mnt/jdoe/script.py"), "[path]/script.py")
        finally:
            sys.path.remove("/")


class TestJournald(unittest.TestCase):
    """
    Check the records are actually stored by journald. Requires the journald namespace to be
    running, and the journal to be readable by the current user.
    """

    def test_log_stored_in_journald(self):
        for ns in ("odemis-telemetry", "telemetry-test"):
            sock_path = "/run/systemd/journal.%s/socket" % (ns,)
            if os.access(sock_path, os.W_OK):
                break
        else:
            self.skipTest("No journald namespace available")

        orig = (telemetry.SOCKET_PATH, telemetry.CONFIG_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                telemetry.SOCKET_PATH = sock_path
                telemetry.CONFIG_PATH = Path(tmp) / "data_sharing.config"
                telemetry.CONFIG_PATH.write_text("[general]\ntelemetry = true\n")
                test_id = uuid.uuid4().hex
                telemetry.log("test", test_id=test_id, details="line 1\nline 2")
            finally:
                telemetry.SOCKET_PATH, telemetry.CONFIG_PATH = orig

        # Wait for journald to store the record
        for _ in range(20):
            out = subprocess.run(["journalctl", "--namespace", ns, "-o", "json", "--no-pager",
                                  "TELEMETRY_TEST_ID=" + test_id],
                                 capture_output=True, text=True)
            if out.stdout.strip():
                break
            time.sleep(0.1)
        else:
            self.skipTest("Cannot read the journald namespace %s (%s)" % (ns, out.stderr.strip()))
        entry = json.loads(out.stdout.splitlines()[0])
        self.assertEqual(entry["TELEMETRY_EVENT"], "test")
        self.assertEqual(entry["TELEMETRY_DETAILS"], "line 1\nline 2")


if __name__ == "__main__":
    unittest.main()
