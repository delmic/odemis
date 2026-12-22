Fleet telemetry
===============

The fleet telemetry records a few events about the status of each system (start and
stop of the software, versions, exceptions, camera temperature...), stores them
locally, and uploads them daily to Delmic (AWS S3). The events are only recorded if the
organization (or the user, for the session) accepted it.

Overview of the data flow::

    telemetry.log()  -->  journald namespace "odemis-telemetry"  (on the microscope PC)
                               |  odemis-telemetry-upload.timer (daily)
                               v
                     S3 bucket delmic-odemis-telemetry  (<date>-<host>-<rand>.json.zst)
                               |
                               v
                     odemis-telm-processor (separate project: reports)


Recording events
----------------

.. code-block:: python

   from odemis.util import telemetry
   telemetry.log("hw_metric", component="Camera", role="ccd", property="temperature",
                 value="-60.0", unit="C")

``telemetry.log(event, **kwargs)`` never raises (errors are logged as warnings), and
typically takes ~100 µs. The values are converted to strings, the user names in file
paths are replaced by ``[user]``, and each value is truncated to 4 KB. The arguments
``event`` and ``timestamp`` are reserved: the time is added automatically by journald.

Every event type, and its arguments, must be declared in
``doc/telemetry-events.schema.json``. The current events are ``app_start``,
``app_stop``, ``app_beat`` (every 10 min), ``version``, ``exception``, ``hw_metric``,
``telemetry_state``, and ``telemetry_truncated`` (added by the uploader).

Exceptions are recorded automatically once ``telemetry.log_exceptions()`` has been
called: every error logged with an exception (eg, ``logging.exception()``) and every
uncaught exception generates an ``exception`` event, with the backtrace (including the
remote Pyro part, and clipped at the top if longer than 4 KB). It is called by the GUI
at start, and by every ``model.Container`` (so every backend process). As the exception
messages may contain file paths defined by the user (with personal information in the
file names or network shares), all the absolute paths in the messages are replaced by
``[path]``, except the system paths (eg, ``/dev/ttyUSB0``). Only the frames of the backtrace (source file and code line) are kept as is.
The location is relative to the directory of the Python modules (eg,
``odemis/driver/andorcam2.py:1712``).


User consent
------------

The default is set by the organization in ``/etc/odemis/data_sharing.config``:

.. code-block:: ini

   [general]
   telemetry = true

This file is created at installation (from
``/usr/share/odemis/data_sharing.config.default``) with telemetry disabled, and is never
modified by Odemis. If it is missing or malformed, telemetry is disabled.

In the GUI, *Help > Data sharing > Change...* allows to override it for the session. The
GUI then writes ``true`` or ``false`` to ``/var/run/odemisd/telemetry_session``. This
file is deleted when the GUI starts and closes (not in viewer mode). Every process
checks both files at each call (with ``os.stat()``), and only re-reads them when they
have changed, so the backend follows the GUI choice immediately.


Local storage: journald namespace
---------------------------------

The events are sent to the journald namespace ``odemis-telemetry``, which is configured
by the package:

- ``/etc/systemd/journald@odemis-telemetry.conf``: persistent storage, at most 200 MB
  and 30 days.
- ``/etc/systemd/system/systemd-journald@odemis-telemetry.socket.d/odemis.conf``: started
  at boot, and only writable by root and the members of the ``odemis`` group.

To read the events::

    journalctl --namespace=odemis-telemetry -o json-pretty TELEMETRY_EVENT=app_start


Upload
------

``odemis-telemetry-upload.timer`` starts ``odemis-telemetry-upload.service`` daily,
which runs ``/usr/lib/odemis/odemis-telemetry-upload.py``. It exports the new records
(using a journalctl cursor), converts them to JSON lines (``timestamp``, ``event``, and
the arguments in lower case), splits them in files of 24 h (if they span more than 26 h),
truncates files above 100 MB, compresses them with ``zstd -3``, and uploads them. A file
is deleted locally after a successful upload, or if it has been waiting for more than 30
days (for instance, if the upload keeps failing).

The script is a standalone file, which does not import Odemis (only the Python standard
library, and boto3). So the upload keeps working even if Odemis is broken, and it can
run in the sandbox of the service (``DynamicUser``, without access to ``/home``), even
on a development computer where Odemis is run from the source code. The few constants
it shares with ``odemis.util.telemetry`` (namespace, field names) are copied, and the
test case ``src/odemis/util/test/telemetry_upload_test.py`` checks that they stay
identical. The S3 settings (bucket names, region) and the file name format must also
stay identical to the ones of the odemis-telm-processor project (see below). This is not
checked automatically.

The S3 credentials (upload-only) are read from ``/usr/share/odemis/telemetry-upload.key``
(``{"access_key": "...", "secret_key": "..."}``). This file is not in the git
repository: copy it to ``install/linux/usr/share/odemis/`` before building the package.

The upload is configured in ``/etc/odemis/telemetry_upload.config`` (INI file, created
at installation from ``/usr/share/odemis/telemetry_upload.config.default``). It is kept
separate from ``/etc/odemis/data_sharing.config``, which only contains the consent of
the customer. To use the test bucket (``delmic-odemis-telemetry-test``), which must
always be used during development, set ``test = true`` in its ``[general]`` section::

    sudo sed -i 's/^test *=.*/test = true/' /etc/odemis/telemetry_upload.config

To run the upload immediately, and check its output::

    sudo systemctl start odemis-telemetry-upload.service
    journalctl -u odemis-telemetry-upload.service

Proxy
~~~~~

The upload connects with HTTPS (port 443) to the S3 storage of Delmic
(``delmic-odemis-telemetry.s3.eu-west-1.amazonaws.com``). If the site only allows
access to Internet via a proxy, there is nothing to configure in Odemis: the upload
(via boto3) follows the standard environment variables ``https_proxy`` and
``no_proxy``. However, Ubuntu has no single place for the proxy settings, which reaches
all the programs:

* ``/etc/environment`` only applies to the login sessions (terminals, desktop, and so
  the Odemis GUI). It does *not* apply to the system services.
* The proxy settings of GNOME (*Settings > Network > Network Proxy*) are only used by
  some desktop applications, not by Python.
* For the system services, such as ``odemis-telemetry-upload.service``, the default
  environment of systemd should be used.

So, to use a proxy for the telemetry upload, create
``/etc/systemd/system.conf.d/proxy.conf`` (as root) with::

    [Manager]
    DefaultEnvironment="https_proxy=http://proxy.example.com:3128" "no_proxy=localhost,127.0.0.1"

And apply it with::

    sudo systemctl daemon-reexec
    systemctl show -p DefaultEnvironment

This setting applies to *all* the system services, including the Odemis backend. So
``no_proxy`` must also contain the address of any hardware the backend accesses via
HTTP on the local network (for instance, a SEM controlled via a web API).

The acquisition data sharing upload (see :doc:`data-framework-setup-guide`) runs in
the GUI, in the user session. So, on such a site, also add the same lines (without
quotes) to ``/etc/environment``, and log in again::

    https_proxy=http://proxy.example.com:3128
    no_proxy=localhost,127.0.0.1

If the proxy inspects the HTTPS connections, its certificate authority must be added
to the system certificates (in ``/usr/local/share/ca-certificates/``, then
``sudo update-ca-certificates``).


Processing
----------

The telemetry data uploaded to S3 is processed automatically by a separate project,
odemis-telm-processor, which retrieves the files and sends reports by email (weekly
dashboard of the systems, daily summary of the exceptions).


Testing
-------

::

    env TEST_NOHW=1 python3 src/odemis/util/test/telemetry_test.py
    env TEST_NOHW=1 python3 src/odemis/util/test/telemetry_upload_test.py

Some tests use a real journald namespace (``odemis-telemetry`` or ``telemetry-test``)
or the S3 test bucket, and are skipped if not available.
