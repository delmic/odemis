#!/usr/bin/env python3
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

Export the new telemetry events from the journal, and upload them to the Delmic S3
storage. Run daily by the odemis-telemetry-upload systemd service (and timer).
To upload to the test bucket, set "test = true" in the [general] section of
/etc/odemis/telemetry_upload.config.

The new records of the journald namespace (since the previous run) are exported with
journalctl, converted to one JSON object per line, split in chunks of 24 hours (if
they span more than 26 hours), compressed with zstd, and stored in the state directory.
Then all the files waiting in the state directory are uploaded, and deleted once
uploaded. Files which failed to upload are kept, and uploaded at the next run.
"""

import argparse
import configparser
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

# This script is intentionally independent of Odemis (only the Python standard library,
# and boto3 for the upload), so that it keeps working whatever the state of Odemis, and
# can run in the sandbox of the systemd service (without access to /home). The constants
# below must stay identical to the ones in odemis.util.telemetry (checked by the tests).
# The S3 ones must also stay identical to the ones of the retriever (fetch.py, in the
# odemis-telm-processor repository).

# journald namespace containing the telemetry events
NAMESPACE = "odemis-telemetry"
# Prefix of the journal fields containing the arguments of the events
FIELD_PREFIX = "TELEMETRY_"
# Argument names which are reserved (used for the event name and the time of the record)
RESERVED_ARGS = frozenset({"event", "timestamp"})
# S3 storage
S3_BUCKET = "delmic-odemis-telemetry"
S3_TEST_BUCKET = "delmic-odemis-telemetry-test"  # To be used for development and tests
S3_REGION = "eu-west-1"
# Name of the telemetry files: <YYYYMMDDTHHmmss>-<hostname>-<rand_hex_8>.json.zst
S3_FILENAME_RE = re.compile(r"^(?P<date>\d{8}T\d{6})-(?P<host>[A-Za-z0-9_.]+)-(?P<rand>[0-9a-f]{8})\.json\.zst\Z")
S3_FILENAME_DATE_FORMAT = "%Y%m%dT%H%M%S"

# Configuration of the upload (INI file). [general] test = true selects the test bucket.
CONFIG_PATH = Path("/etc/odemis/telemetry_upload.config")

# Location of the files (cursor and files waiting for upload). systemd passes it
# via $STATE_DIRECTORY (cf StateDirectory= in the service).
DEFAULT_STATE_DIR = Path("/var/lib/odemis-telemetry")
# S3 credentials (upload-only key): JSON file with "access_key" and "secret_key"
CREDENTIALS_PATH = Path("/usr/share/odemis/telemetry-upload.key")

# If the events exported span more than this duration (in s), they are split in chunks
CHUNK_THRESHOLD = 26 * 3600
# Duration of each chunk (in s)
CHUNK_DURATION = 24 * 3600
# Maximum size of an (uncompressed) file, in bytes. Above it, the events are dropped.
MAX_FILE_SIZE = 100 * 1000 * 1000
# Files waiting for upload for longer than this (in s) are deleted
MAX_PENDING_AGE = 30 * 24 * 3600
# Name of the special event added at the end of a truncated file
TRUNCATED_EVENT = "telemetry_truncated"

CURSOR_FILENAME = "cursor"
CURSOR_BACKUP_FILENAME = "cursor.bak"
TMP_SUFFIX = ".tmp"
EXPORT_FILENAME = "export.tmp"
PART_SUFFIX = ".part"

# Characters which are not allowed in the host name part of the file name
_HOST_FORBIDDEN_RE = re.compile(r"[^A-Za-z0-9_.]")


def format_timestamp(time_us: int) -> str:
    """
    Convert a time to the format of the telemetry files.
    :param time_us: time in microseconds since the epoch.
    :returns: ISO 8601 date in UTC, with millisecond precision (eg 2026-10-09T14:30:00.123Z).
    """
    d = datetime.fromtimestamp(time_us // 1000000, tz=timezone.utc)
    return "%s.%03dZ" % (d.strftime("%Y-%m-%dT%H:%M:%S"), (time_us % 1000000) // 1000)


def _decode_value(value: Any) -> Optional[str]:
    """
    Convert a value of a field, as output by journalctl -o json, to a string.
    :param value: a string, or an array of byte values (for non-text data), or null (for
      values too long, without --all), or an array of the previous types (when the field
      appears several times in the entry).
    :returns: the value as text (invalid UTF-8 bytes are replaced), or None if there is
      no value. For a field appearing several times, the first value is returned.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        if value and all(isinstance(v, int) for v in value):
            try:
                return bytes(value).decode("utf-8", errors="replace")
            except ValueError:  # Not bytes values
                return None
        for v in value:
            s = _decode_value(v)
            if s is not None:
                return s
    return None


def entry_to_record(entry: Dict[str, Any]) -> Optional[Tuple[int, Dict[str, str]]]:
    """
    Convert a journal entry to a telemetry record.
    :param entry: a journal entry, as output by journalctl -o json.
    :returns: the time of the entry (in µs since the epoch) and the record: timestamp,
      event, and the other telemetry fields, without their prefix and in lower case.
      None if the entry is not a telemetry event.
    """
    event = _decode_value(entry.get(FIELD_PREFIX + "EVENT"))
    if event is None:
        return None
    try:
        time_us = int(entry["__REALTIME_TIMESTAMP"])
    except (KeyError, TypeError, ValueError):
        logging.warning("Skipping telemetry entry without valid timestamp")
        return None

    record = {"timestamp": format_timestamp(time_us), "event": event}
    for key, value in entry.items():
        if not key.startswith(FIELD_PREFIX):
            continue
        name = key[len(FIELD_PREFIX):].lower()
        if name in RESERVED_ARGS:
            continue
        s = _decode_value(value)
        if s is not None:
            record[name] = s
    return time_us, record


def make_filename(time_us: int, hostname: Optional[str] = None) -> str:
    """
    Generate the name of a telemetry file.
    :param time_us: time of the last event of the file, in µs since the epoch.
    :param hostname: name of the computer. If None, the current host name is used.
    :returns: file name, in the format <YYYYMMDDTHHmmss>-<hostname>-<rand_hex_8>.json.zst.
    """
    if hostname is None:
        hostname = socket.gethostname()
    host = _HOST_FORBIDDEN_RE.sub("", hostname) or "unknown"
    date = datetime.fromtimestamp(time_us // 1000000, tz=timezone.utc)
    return "%s-%s-%s.json.zst" % (date.strftime(S3_FILENAME_DATE_FORMAT),
                                  host, secrets.token_hex(4))


def export_journal(namespace: str, cursor_file: Path, out_path: Path) -> Tuple[int, int, int]:
    """
    Export the telemetry records added to the journal since the previous call.
    The position is stored in the cursor file, so no record is missed or duplicated.
    :param namespace: the journald namespace to read.
    :param cursor_file: file containing the position of the last record exported.
    :param out_path: file where to write the records. Each line contains the time
      (in µs since the epoch), a tab, and the record as JSON.
    :returns: number of records, time of the first record, time of the last record
      (the times are 0 if there is no record).
    :raises subprocess.CalledProcessError: if journalctl failed.
    """
    cmd = ["journalctl", "--namespace", namespace, "-o", "json", "--all", "--no-pager",
           "--cursor-file", str(cursor_file)]
    count = 0
    first = last = 0
    with out_path.open("wb") as fout, \
            subprocess.Popen(cmd, stdout=subprocess.PIPE) as journal:
        for line in journal.stdout:
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    raise ValueError("not a JSON object")
            except ValueError as ex:
                logging.warning("Skipping invalid journal entry: %s", ex)
                continue
            conv = entry_to_record(entry)
            if conv is None:
                continue
            time_us, record = conv
            fout.write(b"%d\t%s\n" % (time_us, _record_to_json(record)))
            if count == 0:
                first = time_us
            last = time_us
            count += 1

    if journal.returncode != 0:
        raise subprocess.CalledProcessError(journal.returncode, cmd)
    return count, first, last


def _record_to_json(record: Dict[str, str]) -> bytes:
    """
    :param record: a telemetry record.
    :returns: the record as a JSON line (without the end of line), encoded in UTF-8.
    """
    return json.dumps(record, ensure_ascii=False).encode("utf-8")


class _ChunkWriter:
    """
    Write the records of one file, compressed with zstd, and truncate it when it is too long.
    """

    # Space kept for the truncation event at the end of a file
    TRUNCATION_RESERVE = 256

    def __init__(self, path: Path, max_size: int) -> None:
        """
        :param path: the (temporary) file to write.
        :param max_size: maximum size of the uncompressed content, in bytes.
        """
        self.path = path
        self._max_size = max_size
        self._size = 0
        self.last_time = 0  # time of the last record written
        self.dropped = 0
        self._first_dropped_time = 0
        self._fout: BinaryIO = path.open("wb")
        self._zstd = subprocess.Popen(["zstd", "-3", "-q", "-c"], stdin=subprocess.PIPE,
                                      stdout=self._fout)

    def add(self, time_us: int, line: bytes) -> None:
        """
        Add a record to the file. If the file is too long, the record is dropped.
        :param time_us: time of the record, in µs since the epoch.
        :param line: the record, as a JSON line (with the end of line).
        """
        if self.dropped or self._size + len(line) > self._max_size - self.TRUNCATION_RESERVE:
            if not self.dropped:
                self._first_dropped_time = time_us
            self.dropped += 1
            return
        self._zstd.stdin.write(line)
        self._size += len(line)
        self.last_time = time_us

    def close(self) -> int:
        """
        Finish the file (adding the truncation event if records were dropped).
        :returns: the time of the last record of the file, in µs since the epoch.
        :raises subprocess.CalledProcessError: if zstd failed.
        """
        if self.dropped:
            if self._size == 0:  # Not a single record fitted
                self.last_time = self._first_dropped_time
            logging.warning("Telemetry file too long, dropping %d events", self.dropped)
            trunc = {"timestamp": format_timestamp(self.last_time),
                     "event": TRUNCATED_EVENT,
                     "dropped": str(self.dropped)}
            self._zstd.stdin.write(_record_to_json(trunc) + b"\n")
        self._zstd.stdin.close()
        self._zstd.wait()
        self._fout.close()
        if self._zstd.returncode != 0:
            raise subprocess.CalledProcessError(self._zstd.returncode, self._zstd.args)
        return self.last_time

    def abort(self) -> None:
        """
        Stop writing, and delete the file.
        """
        try:
            self._zstd.kill()
            self._zstd.wait()
        finally:
            self._fout.close()
            self.path.unlink(missing_ok=True)


def write_files(export_path: Path, out_dir: Path, first: int, last: int,
                chunk_threshold: float = CHUNK_THRESHOLD,
                chunk_duration: float = CHUNK_DURATION,
                max_size: int = MAX_FILE_SIZE,
                hostname: Optional[str] = None) -> List[Tuple[Path, str]]:
    """
    Convert the exported records into compressed telemetry files.
    :param export_path: file of the records, as written by export_journal().
    :param out_dir: directory where to write the files.
    :param first: time of the first record (µs since the epoch).
    :param last: time of the last record (µs since the epoch).
    :param chunk_threshold: if the records span more than this duration (in s), they
      are split in several files.
    :param chunk_duration: duration of each file (in s), when split.
    :param max_size: maximum size of a file (uncompressed), in bytes.
    :param hostname: name of the computer (for the file names). None for the current one.
    :returns: for each file, the temporary path where it was written (ending with .part),
      and the final name it should have.
    :raises subprocess.CalledProcessError: if zstd failed.
    :raises OSError: if a file failed to be read or written.
    """
    split = (last - first) > chunk_threshold * 1e6
    duration_us = chunk_duration * 1e6
    files: List[Tuple[Path, str]] = []
    writer: Optional[_ChunkWriter] = None
    chunk_start = first
    try:
        with export_path.open("rb") as fin:
            for line in fin:
                stime, data = line.split(b"\t", 1)
                time_us = int(stime)
                if writer is not None and split and time_us >= chunk_start + duration_us:
                    files.append((writer.path, make_filename(writer.close(), hostname)))
                    writer = None
                if writer is None:
                    chunk_start = time_us
                    path = out_dir / ("chunk-%d%s" % (len(files), PART_SUFFIX))
                    writer = _ChunkWriter(path, max_size)
                writer.add(time_us, data)
        if writer is not None:
            files.append((writer.path, make_filename(writer.close(), hostname)))
            writer = None
    except BaseException:
        if writer is not None:
            writer.abort()
        for p, _ in files:
            p.unlink(missing_ok=True)
        raise
    return files


def is_cursor_valid(namespace: str, cursor_file: Path) -> bool:
    """
    Check whether journalctl accepts the cursor stored in a file.
    :param namespace: the journald namespace to read.
    :param cursor_file: file containing the cursor.
    :returns: False if the journal can be read, but the cursor is rejected. True otherwise
      (including if the journal cannot be read at all, as the cursor is not the culprit).
    """
    cursor = cursor_file.read_text().strip()
    if not cursor:  # journalctl starts from the beginning in such case
        return True
    cmd = ["journalctl", "--namespace", namespace, "-n", "0", "-q", "--no-pager"]
    if subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        return True
    ret = subprocess.run(cmd + ["--cursor", cursor], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return ret.returncode == 0


def export_new_files(state_dir: Path, namespace: str = NAMESPACE,
                     chunk_threshold: float = CHUNK_THRESHOLD,
                     chunk_duration: float = CHUNK_DURATION,
                     max_size: int = MAX_FILE_SIZE,
                     hostname: Optional[str] = None) -> List[Path]:
    """
    Export the new records of the journal to compressed files, in the state directory.
    If the export fails, the cursor is restored, so that the records are exported next time.
    If the cursor is rejected by journalctl (eg, corrupted), it is discarded and all the
    records are exported again (possibly duplicating some), so that the export does not
    keep failing.
    :param state_dir: directory where the cursor and the files are stored.
    :param namespace: the journald namespace to read.
    :param chunk_threshold: if the records span more than this duration (in s), they
      are split in several files.
    :param chunk_duration: duration of each file (in s), when split.
    :param max_size: maximum size of a file (uncompressed), in bytes.
    :param hostname: name of the computer (for the file names). None for the current one.
    :returns: the files created.
    :raises subprocess.CalledProcessError: if journalctl or zstd failed.
    :raises OSError: if a file failed to be read or written.
    """
    try:
        return _export_new_files(state_dir, namespace, chunk_threshold, chunk_duration,
                                 max_size, hostname)
    except subprocess.CalledProcessError:
        cursor = state_dir / CURSOR_FILENAME
        if not cursor.exists() or is_cursor_valid(namespace, cursor):
            raise
    logging.error("Journal cursor %s is invalid, exporting all the records again", cursor)
    cursor.unlink()
    return _export_new_files(state_dir, namespace, chunk_threshold, chunk_duration,
                             max_size, hostname)


def _export_new_files(state_dir: Path, namespace: str, chunk_threshold: float,
                      chunk_duration: float, max_size: int,
                      hostname: Optional[str]) -> List[Path]:
    """
    Same as export_new_files(), but without handling an invalid cursor.
    :param state_dir: directory where the cursor and the files are stored.
    :param namespace: the journald namespace to read.
    :param chunk_threshold: if the records span more than this duration (in s), they
      are split in several files.
    :param chunk_duration: duration of each file (in s), when split.
    :param max_size: maximum size of a file (uncompressed), in bytes.
    :param hostname: name of the computer (for the file names). None for the current one.
    :returns: the files created.
    :raises subprocess.CalledProcessError: if journalctl or zstd failed.
    :raises OSError: if a file failed to be read or written.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    cursor = state_dir / CURSOR_FILENAME
    backup = state_dir / CURSOR_BACKUP_FILENAME
    backup_tmp = state_dir / (CURSOR_BACKUP_FILENAME + TMP_SUFFIX)
    export_path = state_dir / EXPORT_FILENAME

    # Clean-up from a previous run which was interrupted
    if backup.exists():
        logging.warning("Previous export was interrupted, restoring the cursor")
        backup.replace(cursor)
    for p in state_dir.glob("*" + PART_SUFFIX):
        p.unlink()
    backup_tmp.unlink(missing_ok=True)

    if cursor.exists():
        # Atomic backup, so that it is never restored partially written
        shutil.copy2(cursor, backup_tmp)
        backup_tmp.replace(backup)
    try:
        count, first, last = export_journal(namespace, cursor, export_path)
        logging.info("Exported %d telemetry events from the journal", count)
        files = write_files(export_path, state_dir, first, last,
                            chunk_threshold, chunk_duration, max_size, hostname) if count else []
    except BaseException:
        if backup.exists():
            backup.replace(cursor)
        else:  # First export => start again from the beginning
            cursor.unlink(missing_ok=True)
        raise
    finally:
        export_path.unlink(missing_ok=True)

    final_paths = []
    for part, name in files:
        final = state_dir / name
        part.replace(final)
        final_paths.append(final)
        logging.info("Created telemetry file %s", final.name)
    backup.unlink(missing_ok=True)
    return final_paths


def get_pending_files(state_dir: Path) -> List[Path]:
    """
    :param state_dir: directory where the files are stored.
    :returns: the telemetry files waiting for upload, sorted by name (ie, by date).
    """
    return sorted(p for p in state_dir.glob("*.json.zst")
                  if S3_FILENAME_RE.match(p.name))


def purge_old_files(state_dir: Path, max_age: float = MAX_PENDING_AGE) -> None:
    """
    Delete the files waiting for upload for too long, to limit the disk usage if the
    upload keeps failing. The age is based on the time the file was created (not the
    date of its events), so that a file always gets several upload attempts.
    :param state_dir: directory where the files are stored.
    :param max_age: maximum time a file can wait for upload (in s).
    """
    now = time.time()
    for p in get_pending_files(state_dir):
        try:
            age = now - p.stat().st_mtime
        except OSError:
            continue
        if age > max_age:
            logging.warning("Deleting telemetry file %s, not uploaded for too long", p.name)
            p.unlink(missing_ok=True)


def get_credentials(path: Path = CREDENTIALS_PATH) -> Dict[str, str]:
    """
    Load the S3 credentials.
    :param path: JSON file containing access_key and secret_key.
    :returns: dict with access_key and secret_key.
    :raises LookupError: if the key file is not found.
    :raises ValueError: if the key file is not valid.
    """
    if not path.is_file():
        raise LookupError(f"S3 credentials key file not found at {path}")
    with path.open("r") as fh:
        data = json.load(fh)
    try:
        return {"access_key": data["access_key"], "secret_key": data["secret_key"]}
    except (KeyError, TypeError):
        raise ValueError(f"S3 credentials key file {path} is not valid")


def is_test_mode(config_path: Path) -> bool:
    """
    Read the "test" entry of the [general] section of the configuration file.
    :param config_path: the configuration file (INI format).
    :returns: True if the test bucket should be used. A missing file, or a missing or
      malformed value is read as False (with a warning if the file is malformed).
    """
    if not config_path.exists():
        return False
    cp = configparser.ConfigParser()
    try:
        with config_path.open("r", encoding="utf-8") as f:
            cp.read_file(f)
        return cp.getboolean("general", "test", fallback=False)
    except Exception:
        logging.warning("Failed to read the test entry of %s, using the production bucket",
                        config_path, exc_info=True)
        return False


def get_bucket(test: bool) -> str:
    """
    :param test: True to use the test bucket (for development), False for production.
    :returns: the S3 bucket to use.
    """
    return S3_TEST_BUCKET if test else S3_BUCKET


def upload_files(paths: List[Path], bucket: str, credentials: Dict[str, str]) -> int:
    """
    Upload the files to S3, and delete each of them once uploaded.
    The object key is the file name. A single PUT is used (no multipart upload), as
    the key only allows PutObject, and the files are small enough (< 100 MB).
    :param paths: the files to upload.
    :param bucket: the S3 bucket.
    :param credentials: dict with access_key and secret_key.
    :returns: the number of files which failed to upload (and are kept).
    """
    if not paths:
        return 0

    import boto3  # Only needed for the upload

    client = boto3.client(
        "s3",
        aws_access_key_id=credentials["access_key"],
        aws_secret_access_key=credentials["secret_key"],
        region_name=S3_REGION,
    )
    failures = 0
    for p in paths:
        try:
            with p.open("rb") as f:
                client.put_object(Bucket=bucket, Key=p.name, Body=f)
        except Exception:
            logging.exception("Failed to upload %s to s3://%s", p.name, bucket)
            failures += 1
            continue
        logging.info("Uploaded %s to s3://%s", p.name, bucket)
        p.unlink(missing_ok=True)
    return failures


def get_state_dir() -> Path:
    """
    :returns: the state directory, as passed by systemd, or the default one.
    """
    sd = os.environ.get("STATE_DIRECTORY")
    if sd:
        # systemd passes a colon-separated list, if several directories are specified
        return Path(sd.split(":")[0])
    return DEFAULT_STATE_DIR


def run(state_dir: Optional[Path] = None, namespace: str = NAMESPACE,
        key_path: Path = CREDENTIALS_PATH, bucket: Optional[str] = None, *,
        test: bool) -> int:
    """
    Export the new records, and upload all the files waiting.
    :param state_dir: directory where the cursor and the files are stored. If None,
      uses the one passed by systemd (or the default one).
    :param namespace: the journald namespace to read.
    :param key_path: file containing the S3 credentials.
    :param bucket: the S3 bucket. If None, picks the production or test one, based
      on test.
    :param test: True to upload to the test bucket, False for production (only used
      if bucket is None).
    :returns: 0 on success, 1 if anything failed.
    """
    if state_dir is None:
        state_dir = get_state_dir()
    if bucket is None:
        bucket = get_bucket(test)

    ret = 0
    try:
        # Purge before the export, so that every new file gets at least one upload attempt
        if state_dir.is_dir():
            purge_old_files(state_dir)
    except Exception:
        logging.exception("Failed to purge the old telemetry files")
        ret = 1

    try:
        export_new_files(state_dir, namespace)
    except Exception:
        logging.exception("Failed to export the telemetry events")
        ret = 1

    try:
        paths = get_pending_files(state_dir)
        if paths:
            credentials = get_credentials(key_path)
            if upload_files(paths, bucket, credentials):
                ret = 1
        else:
            logging.info("No telemetry file to upload")
    except Exception:
        logging.exception("Failed to upload the telemetry files")
        ret = 1
    return ret


def main(args: List[str]) -> int:
    """
    Parse the command line arguments, and run the export and upload.
    :param args: the command line arguments (including the program name).
    :returns: the exit code (0 on success).
    """
    parser = argparse.ArgumentParser(description="Upload the Odemis telemetry events")
    parser.add_argument("--namespace", default=NAMESPACE,
                        help="journald namespace to read (default: %(default)s)")
    parser.add_argument("--state-dir", type=Path, default=None,
                        help="directory for the cursor and the files waiting for upload "
                             "(default: $STATE_DIRECTORY or %s)" % (DEFAULT_STATE_DIR,))
    parser.add_argument("--key", type=Path, default=CREDENTIALS_PATH,
                        help="S3 credentials file (default: %(default)s)")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH,
                        help="configuration file, to select the test bucket (default: %(default)s)")
    options = parser.parse_args(args[1:])

    # stderr is recorded by the journal, which adds the time
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s", stream=sys.stderr)
    test = is_test_mode(options.config)
    return run(options.state_dir, options.namespace, options.key, test=test)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
