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

Fleet telemetry framework.

Telemetry events are small records (an event name, and a few string values) about the
status of the system. They are stored locally in a dedicated journald namespace
("odemis-telemetry"), and uploaded regularly to Delmic by a separate service
(odemis-telemetry-upload).

Usage:
  from odemis.util import telemetry
  telemetry.log("hw_metric", component="Camera", role="ccd", property="temperature", value="25", unit="C")

The events are only recorded if the user (organization) accepted it. The default is
defined in /etc/odemis/data_sharing.config ([general] telemetry = true/false), and the
GUI can override it for the current session by writing to the session file
(/var/run/odemisd/telemetry_session). Both files are checked at every call, but only
re-read when they have changed.

The list of the events, and their arguments, is described in doc/telemetry-events.schema.json.
"""

import configparser
import logging
import os
import platform
import re
import site
import socket
import struct
import sys
import sysconfig
import tempfile
import threading
import traceback
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

import odemis

# Name of the journald namespace where the events are stored
NAMESPACE = "odemis-telemetry"
# Native socket of the journald namespace
SOCKET_PATH = "/run/systemd/journal.%s/socket" % (NAMESPACE,)
# Organization-wide configuration (never modified by Odemis)
CONFIG_PATH = Path("/etc/odemis/data_sharing.config")
# Session override of the consent, written by the GUI. Contains "true" or "false".
SESSION_PATH = Path("/var/run/odemisd/telemetry_session")

# Maximum size of a value, in bytes (once encoded in UTF-8). Above this limit,
# "journalctl -o json" outputs null instead of the value (unless --all is passed).
MAX_VALUE_LENGTH = 4096
# Prefix added to every argument, to form the journald field name
FIELD_PREFIX = "TELEMETRY_"
# Argument names which are reserved (used for the event name and the time of the record)
RESERVED_ARGS = frozenset({"event", "timestamp"})
# Period of the "app_beat" events
HEARTBEAT_PERIOD = 10 * 60  # s

# Argument names: letters, digits and "_", starting with a letter (journald field names
# are upper case, and cannot start with "_")
_ARG_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
# Characters which journalctl doesn't output as text in JSON: control characters
# (except new line), and DEL
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
# Personal identifiers in file paths: the user name in the home folder, and in the
# mount point of removable drives.
_PERSONAL_PATH_RES = (
    (re.compile(r"(/home/|/media/|/Users/)[^/\s\"':]+"), r"\1[user]"),
    (re.compile(r"([A-Za-z]:\\Users\\)[^\\\s\"':]+", re.IGNORECASE), r"\1[user]"),
)
# Location of a frame, in a traceback (as formatted by Python)
_TB_LOCATION_RE = re.compile(r'File "([^"]+)", line (\d+)')
# Line describing a frame, in a traceback (also in exception groups, prefixed by "|")
_TB_FRAME_LINE_RE = re.compile(r'^([ |]*)File "[^"]*", line \d+')
# Start of an absolute path: POSIX (also in the home folder, or network share "//server"),
# Windows drive, Windows network share, or URL of a file system.
_PATH_START = r"(?:~?/(?=[^\s/])|//(?=\w)|[A-Za-z]:\\|\\\\(?=\w)|(?:file|smb|cifs|nfs|afp|sftp|ftps?|davs?)://)"
# Absolute path between quotes (which may contain spaces, and the other type of quote,
# as Python uses double quotes in repr() when the text contains a single quote)
_QUOTED_PATH_RE = re.compile(r"'" + _PATH_START + r"[^'\n]*'|\"" + _PATH_START + r"[^\"\n]*\"")
# Absolute path not quoted: it ends at the first space (or separator). It must not follow
# a letter, digit, ":" or another path character, so that "and/or", "mm/s", "1/2" or
# "http://host/" (not a file system URL) are kept.
_PATH_RE = re.compile(r"(?<![\w.~/\\:-])" + _PATH_START + r"[^\s'\"<>|,;()\[\]{}]*")
# Paths of the system (devices, sockets...), which are useful for diagnostics, and never
# contain personal information => kept
_SYSTEM_PATH_RE = re.compile(r"^/(?:dev|sys|proc|run|var/run)/")

_send_lock = threading.Lock()  # protects the socket
_sock: Optional[socket.socket] = None
_sock_pid: Optional[int] = None  # PID of the process which created the socket (changes after fork)
_send_failure_reported = False  # True once the failure to send has been reported

_consent_lock = threading.Lock()  # protects the cached consent values
# (path, file identity, value) of the files read
_config_cache: Tuple[Optional[Path], Optional[Tuple[int, int, int]], bool] = (None, None, False)
_session_cache: Tuple[Optional[Path], Optional[Tuple[int, int, int]], Optional[bool]] = (None, None, None)

_exception_lock = threading.Lock()
_exception_tracking = False  # True once log_exceptions() has been called
_exception_guard = threading.local()  # to avoid recursion when logging an exception

_heartbeat: Optional["Heartbeat"] = None


def _reinit_after_fork() -> None:
    """
    Reset the locks and the socket in a child process, as they might have been copied while
    held by another thread of the parent process.
    """
    global _send_lock, _consent_lock, _exception_lock, _sock, _sock_pid
    _send_lock = threading.Lock()
    _consent_lock = threading.Lock()
    _exception_lock = threading.Lock()
    _sock = None
    _sock_pid = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reinit_after_fork)


def _file_id(path: Path) -> Optional[Tuple[int, int, int]]:
    """
    Identify the current version of a file, cheaply.
    :param path: the file to check.
    :returns: (inode, modification time in ns, size), or None if the file cannot be accessed.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _read_config(path: Path) -> bool:
    """
    Read the telemetry setting from the data sharing configuration file.
    :param path: the configuration file.
    :returns: True if the telemetry is enabled. False if disabled, missing or malformed.
    """
    cp = configparser.ConfigParser(interpolation=None)
    try:
        with path.open("r", encoding="utf-8") as f:
            cp.read_file(f)
        return cp.getboolean("general", "telemetry")
    except (configparser.Error, ValueError, OSError, UnicodeDecodeError) as ex:
        logging.debug("Telemetry disabled, as config file %s cannot be read: %s", path, ex)
        return False


def _read_session(path: Path) -> Optional[bool]:
    """
    Read the session override of the consent.
    :param path: the session file.
    :returns: True or False if the file contains "true" or "false". None if the file is
      missing, cannot be read, or contains anything else.
    """
    try:
        content = path.read_text(encoding="utf-8").strip().lower()
    except (OSError, UnicodeDecodeError):
        return None
    return {"true": True, "false": False}.get(content)


def get_consent_default() -> bool:
    """
    :returns: True if the organization accepted the telemetry (in the configuration file),
      ignoring any session override.
    """
    global _config_cache
    path = CONFIG_PATH
    fid = _file_id(path)
    with _consent_lock:
        cpath, cid, value = _config_cache
        if cpath != path or cid != fid:
            value = _read_config(path) if fid is not None else False
            _config_cache = (path, fid, value)
    return value


def get_session_consent() -> Optional[bool]:
    """
    :returns: The consent for the current session, as set by the GUI. None if there is no
      override (ie, the default from the configuration file applies).
    """
    global _session_cache
    path = SESSION_PATH
    fid = _file_id(path)
    with _consent_lock:
        spath, sid, value = _session_cache
        if spath != path or sid != fid:
            value = _read_session(path) if fid is not None else None
            _session_cache = (path, fid, value)
    return value


def get_consent() -> bool:
    """
    :returns: True if the telemetry events are currently recorded: the session override if
      any, otherwise the default of the configuration file.
    """
    session = get_session_consent()
    if session is not None:
        return session
    return get_consent_default()


def _state_name(value: bool, default: bool) -> str:
    """
    :param value: the consent.
    :param default: the consent of the configuration file.
    :returns: the name of the consent state, as reported in the "telemetry_state" event.
    """
    name = "active" if value else "deactive"
    return name if value == default else "session_" + name


def set_session_consent(value: bool) -> None:
    """
    Override the consent for the current session. The configuration file is not modified.
    Setting the same value as the default removes the override. A "telemetry_state" event
    is recorded if the telemetry is active before or after the change.
    It never raises: in case of error, a warning is logged.
    :param value: True to activate, False to deactivate the telemetry.
    """
    try:
        default = get_consent_default()
        previous = get_consent()
        if value == default:
            reset_session_consent()
        else:
            _write_session_file(value)
        if previous or value:
            fields = _make_fields("telemetry_state", {"state": _state_name(value, default)})
            _send(fields)
        logging.info("Telemetry consent set to %s for the session (default = %s)", value, default)
    except Exception:
        logging.warning("Failed to change the telemetry consent", exc_info=True)


def _write_session_file(value: bool) -> None:
    """
    Write the session file atomically: written in a temporary file, then renamed, so that
    a reader never sees a partially written file.
    :param value: the session consent.
    :raises OSError: if the file cannot be written.
    """
    path = SESSION_PATH
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("true\n" if value else "false\n")
        os.chmod(tmp_path, 0o664)  # Readable by everyone, writable by the group (odemis)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def reset_session_consent() -> None:
    """
    Remove the session override of the consent, so that the default (from the
    configuration file) applies. To be called when the GUI starts and stops.
    It never raises: in case of error, a warning is logged.
    """
    try:
        os.remove(SESSION_PATH)
        logging.debug("Removed telemetry session file %s", SESSION_PATH)
    except FileNotFoundError:
        pass
    except OSError as ex:
        logging.warning("Failed to remove telemetry session file %s: %s", SESSION_PATH, ex)


def anonymize(text: str) -> str:
    """
    Remove the personal identifiers (user names) from the file paths in a text.
    :param text: any text, which may contain file paths.
    :returns: the same text, with the user names in paths replaced by "[user]".
    """
    for regex, repl in _PERSONAL_PATH_RES:
        text = regex.sub(repl, text)
    return text


def remove_paths(text: str) -> str:
    """
    Remove the absolute file paths from a text. Used for the texts which may contain paths
    defined by the user (eg, exception messages), as the file names, or the network
    shares, may contain personal information.
    A path not quoted is assumed to end at the first space.
    :param text: any text, which may contain file paths.
    :returns: the same text, with each absolute path replaced by "[path]".
    """
    text = _QUOTED_PATH_RE.sub(_replace_quoted_path, text)
    return _PATH_RE.sub(_replace_path, text)


def _replace_quoted_path(m: re.Match) -> str:
    """
    :param m: match of _QUOTED_PATH_RE.
    :returns: the replacement of the quoted path: unchanged if it's a system path,
      otherwise "[path]", between the same quotes.
    """
    quoted = m.group(0)
    if _SYSTEM_PATH_RE.match(quoted[1:-1]):
        return quoted
    return quoted[0] + "[path]" + quoted[-1]


def _replace_path(m: re.Match) -> str:
    """
    :param m: match of _PATH_RE.
    :returns: the replacement of the path: unchanged if it's a system path, otherwise
      "[path]", followed by the punctuation which ended the path (eg, ":" or ".").
    """
    path = m.group(0)
    if _SYSTEM_PATH_RE.match(path):
        return path
    core = path.rstrip(".:")
    return "[path]" + path[len(core):]


def _remove_backtrace_paths(backtrace: str) -> str:
    """
    Remove the file paths from the messages in a backtrace, while keeping the frames (the
    location in the source code, and the source code line).
    :param backtrace: backtrace, as formatted by Python.
    :returns: the same backtrace, with the absolute paths in the messages replaced by "[path]".
    """
    lines = []
    frame_indent: Optional[int] = None  # indentation of the current frame line, if in a frame
    for line in backtrace.splitlines(keepends=True):
        m = _TB_FRAME_LINE_RE.match(line)
        if m:
            frame_indent = len(m.group(1))
            lines.append(line)
            continue
        if frame_indent is not None and line.strip():
            # The source code line (and the "^^^" markers) are more indented than the frame
            prefix = len(line) - len(line.lstrip(" |"))
            if prefix > frame_indent:
                lines.append(line)
                continue
        frame_indent = None
        lines.append(remove_paths(line))
    return "".join(lines)


def _get_source_roots() -> List[str]:
    """
    :returns: the directories containing the Python modules, each ending with a path
      separator. The one containing the odemis package comes first, then the standard
      library and the site-packages, from the longest to the shortest. The other entries
      of sys.path (eg, the current directory) are not used, as they could be anything
      (including "/").
    """
    others = set()
    try:
        others.update(site.getsitepackages())
        others.add(site.getusersitepackages())
    except AttributeError:  # Not available in some virtual environments
        pass
    paths = sysconfig.get_paths()
    others.update(paths[k] for k in ("stdlib", "platstdlib", "purelib", "platlib") if k in paths)
    roots = [os.path.dirname(os.path.dirname(os.path.abspath(odemis.__file__)))]
    roots += sorted({os.path.abspath(p) for p in others}, key=len, reverse=True)
    return [os.path.join(r, "") for r in roots if len(r) > 1]


def _get_relative_source_path(path: str) -> str:
    """
    Convert the path of a Python source file to a path relative to the directory of the
    Python modules, so that it doesn't depend on the installation (and doesn't contain
    personal information).
    :param path: path of a source file, as reported in a traceback.
    :returns: the path relative to its module directory (eg, "odemis/driver/andorcam2.py").
      If the file is not in any module directory, only its file name is kept (as
      "[path]/name.py"). Unchanged if it's not an absolute path (eg, "<string>").
    """
    if not os.path.isabs(path):
        return path
    for root in _get_source_roots():
        if path.startswith(root):
            return path[len(root):]
    return "[path]/" + os.path.basename(path)


def _clean_value(text: str) -> str:
    """
    Make a value safe to be stored as a string in journald.
    :param text: the original value.
    :returns: the value, anonymized, and with the characters that journald cannot store as
      text replaced. Tabulations are replaced by spaces, and other control characters by
      the replacement character.
    """
    text = anonymize(text)
    text = text.replace("\t", "    ")
    text = _CONTROL_CHARS_RE.sub("\ufffd", text)
    # Lone surrogates cannot be encoded in UTF-8 => replace them
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _truncate_start(text: str, max_length: int = MAX_VALUE_LENGTH) -> str:
    """
    Clip the beginning of a text, so that it fits within the maximum length.
    Used for backtraces, which have the most important information at the end.
    :param text: the text, which may contain multiple lines.
    :param max_length: maximum length, in bytes, once encoded in UTF-8.
    :returns: the text, unchanged if short enough, otherwise starting with "[...]\n"
      followed by the end of the text, starting at the beginning of a line if possible.
    """
    data = text.encode("utf-8")
    if len(data) <= max_length:
        return text
    prefix = "[...]\n"
    end = data[-(max_length - len(prefix)):].decode("utf-8", errors="ignore")
    # Start at a line boundary, if it doesn't lose too much
    nl = end.find("\n")
    if 0 <= nl < len(end) // 2:
        end = end[nl + 1:]
    return prefix + end


def _truncate_end(text: str, max_length: int = MAX_VALUE_LENGTH) -> str:
    """
    Clip the end of a text, so that it fits within the maximum length.
    :param text: the text.
    :param max_length: maximum length, in bytes, once encoded in UTF-8.
    :returns: the text, unchanged if short enough, otherwise its beginning.
    """
    data = text.encode("utf-8")
    if len(data) <= max_length:
        return text
    return data[:max_length].decode("utf-8", errors="ignore")


def _get_identifier() -> str:
    """
    :returns: the name of the program, to be stored as SYSLOG_IDENTIFIER.
    """
    try:
        name = os.path.basename(sys.argv[0])
    except (AttributeError, IndexError, TypeError):
        name = ""
    return name or "odemis"


def _make_fields(event: str, kwargs: Dict[str, Any]) -> Dict[str, str]:
    """
    Convert an event and its arguments to journald fields.
    :param event: the name of the event.
    :param kwargs: the arguments of the event.
    :returns: field name -> value.
    :raises ValueError: if the event or an argument is not valid.
    """
    if not isinstance(event, str) or not _ARG_NAME_RE.match(event):
        raise ValueError("Invalid telemetry event name %r" % (event,))
    fields = {
        "MESSAGE": "Telemetry event " + event,
        "PRIORITY": "6",  # info
        "SYSLOG_IDENTIFIER": _get_identifier(),
        FIELD_PREFIX + "EVENT": event,
    }
    for name, value in kwargs.items():
        if not _ARG_NAME_RE.match(name):
            raise ValueError("Invalid telemetry argument name %r for event %s" % (name, event))
        if name.lower() in RESERVED_ARGS:
            raise ValueError("Telemetry argument name %r is reserved" % (name,))
        if not isinstance(value, str):
            try:
                value = str(value)
            except Exception as ex:
                raise ValueError("Telemetry argument %s of event %s cannot be converted to a string: %s"
                                 % (name, event, ex))
        value = _clean_value(value)
        clipped = _truncate_end(value)
        if clipped != value:
            logging.info("Telemetry argument %s of event %s truncated to %d bytes",
                         name, event, MAX_VALUE_LENGTH)
        fields[FIELD_PREFIX + name.upper()] = clipped
    return fields


def _encode_record(fields: Dict[str, str]) -> bytes:
    """
    Encode the fields following the journald native protocol.
    :param fields: field name -> value. The values must be already cleaned (see _clean_value()).
    :returns: the datagram payload.
    """
    data = bytearray()
    for key, value in fields.items():
        val = value.encode("utf-8")
        if b"\n" in val:
            # Binary-safe form: KEY \n <uint64 little endian length> value \n
            data += key.encode("ascii") + b"\n" + struct.pack("<Q", len(val)) + val + b"\n"
        else:
            data += key.encode("ascii") + b"=" + val + b"\n"
    return bytes(data)


def _send(fields: Dict[str, str]) -> None:
    """
    Send a record to journald, whatever the consent. It never blocks: if journald is
    busy (and its receive queue is full), the record is dropped. In case of failure, an
    info message is logged (only the first time).
    :param fields: field name -> value.
    """
    global _sock, _sock_pid, _send_failure_reported
    payload = _encode_record(fields)
    try:
        with _send_lock:
            # A new socket is needed after a fork, as it'd be shared with the parent process
            if _sock is None or _sock_pid != os.getpid():
                _sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                # Never wait for journald: better drop the record than delaying the caller
                _sock.setblocking(False)
                _sock_pid = os.getpid()
            # Not connected, so that it works even after the namespace journald restarted
            _sock.sendto(payload, SOCKET_PATH)
    except BlockingIOError:
        logging.debug("Telemetry record dropped, as journald is busy")
    except OSError as ex:
        if not _send_failure_reported:
            _send_failure_reported = True
            logging.info("Telemetry not available (failed to send to %s: %s)", SOCKET_PATH, ex)


def log(event: str, /, **kwargs: Any) -> None:
    """
    Record a telemetry event, if the telemetry is enabled. The time is automatically added.
    It never raises: in case of error (eg, invalid argument), a warning is logged.
    It is not blocking, and typically takes less than 1 ms.
    :param event: name of the event (letters, digits and "_").
    :param kwargs: arguments of the event. The values are converted to strings, anonymized
      (user names removed from paths), and truncated to MAX_VALUE_LENGTH bytes.
      "event" and "timestamp" are reserved and cannot be used.
    """
    try:
        if not get_consent():
            return
        _send(_make_fields(event, kwargs))
    except Exception:
        logging.warning("Failed to record telemetry event %r", event, exc_info=True)


def _get_type_name(etype: Type[BaseException]) -> str:
    """
    :param etype: an exception class.
    :returns: the name of the class, as displayed by Python in a backtrace.
    """
    module = getattr(etype, "__module__", None)
    name = getattr(etype, "__qualname__", None) or getattr(etype, "__name__", str(etype))
    if module in (None, "builtins", "__main__"):
        return name
    return "%s.%s" % (module, name)


def _get_location(tb: Optional[TracebackType], remote_tb: Optional[str]) -> str:
    """
    Find the location of the line which raised the exception.
    :param tb: the (local) traceback.
    :param remote_tb: the remote traceback (from Pyro), or None if there is none.
    :returns: "package/path.py:123", relative to the directory of the Python modules,
      or an empty string if unknown.
    """
    # The exception was originally raised remotely
    if remote_tb:
        locations = _TB_LOCATION_RE.findall(remote_tb)
        if locations:
            filename, lineno = locations[-1]
            return "%s:%s" % (_get_relative_source_path(filename), lineno)
    if tb is None:
        return ""
    while tb.tb_next is not None:
        tb = tb.tb_next
    return "%s:%d" % (_get_relative_source_path(tb.tb_frame.f_code.co_filename), tb.tb_lineno)


def log_exception(etype: Optional[Type[BaseException]],
                  value: Optional[BaseException],
                  tb: Optional[TracebackType]) -> None:
    """
    Record an "exception" event, if the telemetry is enabled.
    It never raises: in case of error, a warning is logged.
    :param etype: the exception class, as returned by sys.exc_info().
    :param value: the exception.
    :param tb: the traceback.
    """
    if etype is None or getattr(_exception_guard, "active", False):
        return
    _exception_guard.active = True
    try:
        if not get_consent():
            return
        backtrace = "".join(traceback.format_exception(etype, value, tb))
        # Pyro exceptions also contain the backtrace from the remote side
        remote = getattr(value, "_pyroTraceback", None)
        remote_tb = "".join(remote) if remote else None
        if remote_tb:
            backtrace += "Remote exception " + remote_tb
        try:
            message = str(value)
        except Exception:
            message = "<unprintable %s>" % (etype.__name__,)
        # The messages may contain paths defined by the user => remove them
        log("exception",
            type=_get_type_name(etype),
            message=remove_paths(message),
            location=_get_location(tb, remote_tb),
            # Keep the end of the backtrace, as it contains the line which raised the exception
            backtrace=_truncate_start(_clean_value(_remove_backtrace_paths(backtrace))),
            )
    except Exception:
        logging.warning("Failed to record telemetry exception", exc_info=True)
    finally:
        _exception_guard.active = False


class _ExceptionTelemetryHandler(logging.Handler):
    """
    Logging handler which records an "exception" event for every error logged with an
    exception (eg, via logging.exception()).
    """

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord) -> None:
        """
        :param record: the log record. Only the ones with an exception are used.
        """
        exc_info = record.exc_info
        if exc_info and exc_info[0] is not None:
            log_exception(*exc_info)


def log_exceptions() -> None:
    """
    Start recording an "exception" event for every exception logged with
    logging.exception() (or any error log with exc_info), and for every uncaught exception
    (in the main thread and other threads). The events are only recorded while the
    telemetry is enabled. It can be safely called multiple times.
    Note: it should be called after the logging is configured, as it adds a handler to the
    root logger (which makes logging.basicConfig() do nothing).
    """
    global _exception_tracking
    with _exception_lock:
        if _exception_tracking:
            return
        _exception_tracking = True

    logging.getLogger().addHandler(_ExceptionTelemetryHandler())

    prev_excepthook: Callable = sys.excepthook

    def excepthook(etype: Type[BaseException], value: BaseException, tb: Optional[TracebackType]) -> None:
        """Record the uncaught exception, and then pass it to the previous hook."""
        if not issubclass(etype, (KeyboardInterrupt, SystemExit)):
            log_exception(etype, value, tb)
        prev_excepthook(etype, value, tb)

    sys.excepthook = excepthook

    prev_threading_excepthook: Callable = threading.excepthook

    def threading_excepthook(args: Any) -> None:
        """Record the uncaught exception of a thread, and then pass it to the previous hook."""
        if args.exc_type is not None and not issubclass(args.exc_type, SystemExit):
            log_exception(args.exc_type, args.exc_value, args.exc_traceback)
        prev_threading_excepthook(args)

    threading.excepthook = threading_excepthook


def get_os_version() -> Tuple[str, str]:
    """
    :returns: the name of the OS (eg "ubuntu"), and its version (eg "22.04"). Empty
      strings if unknown.
    """
    try:
        info = platform.freedesktop_os_release()
        return info.get("ID", ""), info.get("VERSION_ID", "")
    except (OSError, AttributeError):
        return sys.platform, platform.release()


def log_versions() -> None:
    """
    Record the "version" events: version of Odemis, and of the OS.
    """
    try:
        import odemis
        log("version", component="odemis", number=odemis.__version__)
        os_name, os_version = get_os_version()
        log("version", component=os_name, number=os_version)
    except Exception:
        logging.warning("Failed to record telemetry version", exc_info=True)


class Heartbeat:
    """
    Thread which records an "app_beat" event at regular intervals.
    """

    def __init__(self, component: str, microscope: str, period: float = HEARTBEAT_PERIOD) -> None:
        """
        :param component: the application ("gui" or "backend").
        :param microscope: the role of the microscope.
        :param period: time between two events, in seconds.
        """
        self.component = component
        self.microscope = microscope
        self._period = period
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="Telemetry heartbeat", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        """Main loop of the thread."""
        while not self._stop.wait(self._period):
            log("app_beat", component=self.component, microscope=self.microscope)

    def stop(self) -> None:
        """Stop the thread (without waiting for it to end)."""
        self._stop.set()


def log_app_start(component: str, microscope: str) -> None:
    """
    Record an "app_start" event, and start recording an "app_beat" event every 10 minutes.
    :param component: the application ("gui" or "backend").
    :param microscope: the role of the microscope.
    """
    global _heartbeat
    log("app_start", component=component, microscope=microscope)
    if _heartbeat is not None:
        _heartbeat.stop()
    _heartbeat = Heartbeat(component, microscope)


def log_app_stop(component: str, microscope: str) -> None:
    """
    Record an "app_stop" event, and stop the "app_beat" events.
    :param component: the application ("gui" or "backend").
    :param microscope: the role of the microscope.
    """
    global _heartbeat
    if _heartbeat is not None:
        _heartbeat.stop()
        _heartbeat = None
    log("app_stop", component=component, microscope=microscope)
