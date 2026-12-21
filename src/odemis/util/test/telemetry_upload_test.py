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

import importlib.util
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from odemis.util import telemetry


def _load_upload_script() -> Any:
    """
    :returns: the upload script, loaded as a module. It is a standalone file (not part of
      the odemis package), whose name is not a valid module name.
    """
    path = Path(__file__).parents[4] / "install/linux/usr/lib/odemis/odemis-telemetry-upload.py"
    spec = importlib.util.spec_from_file_location("odemis_telemetry_upload", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


telemetry_upload = _load_upload_script()

logging.getLogger().setLevel(logging.DEBUG)
for _name in ("botocore", "boto3", "s3transfer", "urllib3"):
    logging.getLogger(_name).setLevel(logging.INFO)

# Key file in the source tree, or installed
KEY_PATHS = (Path(__file__).parents[4] / "install/linux/usr/share/odemis/telemetry-upload.key",
             telemetry_upload.CREDENTIALS_PATH)
# Namespaces which may exist on the test computer
NAMESPACES = (telemetry.NAMESPACE, "telemetry-test")

HOUR_US = 3600 * 1000000
T0 = 1797871445512555  # 2026-12-21T16:44:05.512555Z


def find_namespace() -> Optional[str]:
    """
    :returns: a telemetry journald namespace which is readable and has events, or None.
    """
    for ns in NAMESPACES:
        out = subprocess.run(["journalctl", "--namespace", ns, "-n", "1", "-o", "json", "-q"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if out.returncode == 0 and out.stdout.strip():
            return ns
    return None


def read_zst(path: Path) -> List[Dict[str, str]]:
    """
    Decompress a telemetry file.
    :param path: the .json.zst file.
    :returns: the records it contains.
    """
    out = subprocess.run(["zstd", "-dc", str(path)], check=True, stdout=subprocess.PIPE).stdout
    return [json.loads(line) for line in out.decode("utf-8").splitlines()]


class TestConversion(unittest.TestCase):

    def test_constants(self):
        """The constants copied in the standalone script are the same as in odemis.util.telemetry"""
        for name in ("NAMESPACE", "FIELD_PREFIX", "RESERVED_ARGS"):
            self.assertEqual(getattr(telemetry_upload, name), getattr(telemetry, name), name)

    def test_no_odemis_import(self):
        """The script runs completely without Odemis (the service cannot access it in /home)"""
        script = Path(__file__).parents[4] / "install/linux/usr/lib/odemis/odemis-telemetry-upload.py"
        with tempfile.TemporaryDirectory() as d:
            # Run main() on an empty namespace (so nothing to upload), in isolated mode
            # (-I: neither PYTHONPATH nor the current directory are used)
            code = ("import runpy, sys\n"
                    "sys.argv = [%r, '--namespace', 'telemetry-nonexistent', '--state-dir', %r,"
                    " '--config', %r]\n"
                    "try:\n    runpy.run_path(sys.argv[0], run_name='__main__')\n"
                    "except SystemExit:\n    pass\n"
                    "print('odemis' in sys.modules)") % (str(script), d, str(Path(d) / "none.config"))
            res = subprocess.run([sys.executable, "-I", "-c", code], cwd=d,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, text=True)
        self.assertEqual(res.stdout.strip().splitlines()[-1], "False")

    def test_entry_to_record(self):
        long_val = "x" * 5000
        entry = {"__REALTIME_TIMESTAMP": "1797871445512555",
                 "MESSAGE": "not telemetry",
                 "TELEMETRY_EVENT": "hw_metric",
                 "TELEMETRY_COMPONENT": [67, 97, 109, 255],  # Invalid UTF-8
                 "TELEMETRY_VALUE": long_val,
                 "TELEMETRY_UNIT": None}
        time_us, record = telemetry_upload.entry_to_record(entry)
        self.assertEqual(time_us, 1797871445512555)
        self.assertEqual(record, {"timestamp": "2026-12-21T16:44:05.512Z",
                                  "event": "hw_metric",
                                  "component": "Cam\ufffd",
                                  "value": long_val})
        self.assertIsNone(telemetry_upload.entry_to_record({"__REALTIME_TIMESTAMP": "1", "MESSAGE": "a"}))

    def test_filename(self):
        name = telemetry_upload.make_filename(T0, "meteor-5099.local")
        m = telemetry_upload.S3_FILENAME_RE.match(name)
        self.assertIsNotNone(m)
        self.assertEqual(m.group("date"), "20261221T164405")
        self.assertEqual(m.group("host"), "meteor5099.local")


class TestWriteFiles(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, times: List[int], **kwargs: Any) -> List[Tuple[Path, str]]:
        """
        Write an export file with one event at each time, and convert it to telemetry files.
        :param times: the times of the events (µs).
        :param kwargs: passed to write_files().
        :returns: the result of write_files().
        """
        export = self.dir / "export"
        with export.open("wb") as f:
            for i, t in enumerate(times):
                rec = {"timestamp": telemetry_upload.format_timestamp(t), "event": "test", "n": str(i)}
                f.write(b"%d\t%s\n" % (t, json.dumps(rec).encode("utf-8")))
        return telemetry_upload.write_files(export, self.dir, times[0], times[-1], hostname="host", **kwargs)

    def test_single_file(self):
        times = [T0, T0 + HOUR_US, T0 + 26 * HOUR_US]  # Exactly 26h => no split
        files = self._write(times)
        self.assertEqual(len(files), 1)
        path, name = files[0]
        self.assertEqual(telemetry_upload.S3_FILENAME_RE.match(name).group("date"), "20261222T184405")
        records = read_zst(path)
        self.assertEqual([r["n"] for r in records], ["0", "1", "2"])

    def test_chunks(self):
        times = [T0, T0 + 23 * HOUR_US, T0 + 24 * HOUR_US, T0 + 30 * HOUR_US, T0 + 49 * HOUR_US]
        files = self._write(times)
        self.assertEqual([[r["n"] for r in read_zst(p)] for p, _ in files],
                         [["0", "1"], ["2", "3"], ["4"]])

    def test_truncation(self):
        files = self._write([T0 + i * 1000000 for i in range(100)], max_size=2000)
        self.assertEqual(len(files), 1)
        records = read_zst(files[0][0])
        last = records[-1]
        self.assertEqual(last["event"], telemetry_upload.TRUNCATED_EVENT)
        self.assertEqual(int(last["dropped"]) + len(records) - 1, 100)
        self.assertEqual(last["timestamp"], records[-2]["timestamp"])


class TestJournalExport(unittest.TestCase):
    """
    Export from a real journald namespace (if present and readable).
    """

    def setUp(self):
        self.ns = find_namespace()
        if self.ns is None:
            self.skipTest("No readable telemetry journal namespace")
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_export(self):
        ns = self.ns
        telemetry_upload.export_new_files(self.dir, ns, hostname="test")
        self.assertTrue((self.dir / telemetry_upload.CURSOR_FILENAME).exists())
        for p in telemetry_upload.get_pending_files(self.dir):
            for r in read_zst(p):
                self.assertIn("event", r)
        # Second export: nothing new (most likely)
        self.assertLessEqual(len(telemetry_upload.export_new_files(self.dir, ns)), 1)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if not p.name.endswith(".zst")),
                         [telemetry_upload.CURSOR_FILENAME])

    def test_export_failure_rollback(self):
        """If the file creation fails, the cursor is not advanced and nothing is left"""
        fake_bin = self.dir / "bin"
        fake_bin.mkdir()
        fake_zstd = fake_bin / "zstd"
        fake_zstd.write_text("#!/bin/sh\nexit 1\n")
        fake_zstd.chmod(0o755)
        state = self.dir / "state"
        with mock.patch.dict(os.environ, {"PATH": f"{fake_bin}:{os.environ['PATH']}"}):
            # zstd fails either at the end, or already while writing (broken pipe)
            with self.assertRaises((subprocess.CalledProcessError, BrokenPipeError)):
                telemetry_upload.export_new_files(state, self.ns)
        self.assertEqual(list(state.iterdir()), [])
        # Next time, all the events are exported
        self.assertGreaterEqual(len(telemetry_upload.export_new_files(state, self.ns)), 1)

    def test_invalid_cursor(self):
        """A corrupted cursor is discarded, and all the events are exported again"""
        (self.dir / telemetry_upload.CURSOR_FILENAME).write_text("s=garbage")
        self.assertGreaterEqual(len(telemetry_upload.export_new_files(self.dir, self.ns)), 1)
        self.assertFalse((self.dir / telemetry_upload.CURSOR_BACKUP_FILENAME).exists())


class TestUpload(unittest.TestCase):
    """
    Upload to the S3 test bucket (if the key is available).
    """

    def test_upload(self):
        key_path = next((p for p in KEY_PATHS if p.is_file()), None)
        if key_path is None:
            self.skipTest("No S3 key file")
        credentials = telemetry_upload.get_credentials(key_path)
        with tempfile.TemporaryDirectory() as d:
            export = Path(d) / "export"
            rec = {"timestamp": telemetry_upload.format_timestamp(T0), "event": "upload_test"}
            export.write_bytes(b"%d\t%s\n" % (T0, json.dumps(rec).encode("utf-8")))
            part, name = telemetry_upload.write_files(export, Path(d), T0, T0, hostname="odemistest")[0]
            path = part.replace(Path(d) / name)
            failures = telemetry_upload.upload_files([path], telemetry_upload.S3_TEST_BUCKET, credentials)
            self.assertEqual(failures, 0)
            self.assertFalse(path.exists())

    def test_upload_failure(self):
        """A file which fails to upload is kept"""
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / telemetry_upload.make_filename(T0, "odemistest")
            path.write_bytes(b"")
            credentials = {"access_key": "x", "secret_key": "y"}
            failures = telemetry_upload.upload_files([path], telemetry_upload.S3_TEST_BUCKET, credentials)
            self.assertEqual(failures, 1)
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
