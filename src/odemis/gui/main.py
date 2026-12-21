#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
@author: Rinze de Laat

Copyright © 2012-2014 Rinze de Laat, Éric Piel, Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the terms of the GNU
General Public License version 2 as published by the Free Software Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even
the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General
Public License for more details.

You should have received a copy of the GNU General Public License along with Odemis. If not,
see http://www.gnu.org/licenses/.

"""

from odemis.gui.util import wx_adapter
import Pyro4.errors
import argparse
import logging
from odemis import model, gui
import odemis
from odemis.gui import log, img, plugin
from odemis.gui.layout.components.frame_main import MainFrame
from odemis.gui.layout.components.panel_tab_correlation import PnlTabCorrelation
from odemis.gui.layout.components.panel_tab_cryosecom_chamber import PnlTabCryosecomChamber
from odemis.gui.layout.components.panel_tab_fastem_main import PnlTabFastemMain
from odemis.gui.layout.components.panel_tab_fibsem import PnlTabFibsem
from odemis.gui.layout.components.panel_tab_inspection import PnlTabInspection
from odemis.gui.layout.components.panel_tab_localization import PnlTabLocalization
from odemis.gui.layout.components.panel_tab_secom_align import PnlTabSecomAlign
from odemis.gui.layout.components.panel_tab_secom_streams import PnlTabSecomStreams
from odemis.gui.layout.components.panel_tab_sparc2_align import PnlTabSparc2Align
from odemis.gui.layout.components.panel_tab_sparc_acqui import PnlTabSparcAcqui
from odemis.gui.layout.components.panel_tab_sparc_align import PnlTabSparcAlign
from odemis.gui.layout.components.panel_tab_sparc_chamber import PnlTabSparcChamber
from odemis.gui.win.thoughts import show_important_thought_dialog
from odemis.gui.cont import acquisition
from odemis.gui.cont.menu import MenuController
from odemis.gui.cont.temperature import TemperatureController
from odemis.gui.util import call_in_wx_main
from odemis.util import telemetry
from odemis.util.datacollector import get_data_collector
import sys
import threading
import traceback
import wx
import warnings

import odemis.gui.cont.tabs as tabs
import odemis.gui.model as guimodel
from odemis.gui.model import TabName


class OdemisGUIApp(wx.App):
    """ This is Odemis' main GUI application class
    """

    def __init__(self, standalone=False, file_name=None):
        """

        Args:
            standalone: (bool or str) False, if not standalone, name string otherwise
            file_name: (str) Path to the file to open on launch

        """
        # Declare attributes BEFORE calling the super class constructor
        # because it will call 'OnInit' which uses them.

        self.main_data = None
        self.main_frame = None
        self.tab_controller = None
        self._is_standalone = standalone
        self._snapshot_controller = None
        self._temperature_controller = None
        self._menu_controller = None
        self._data_collector = get_data_collector()
        self.plugins = []  # List of instances of plugin.Plugins
        # Last exception handled by excepthook(), to not report it twice
        self._last_exception = None

        # User input devices
        self.dev_powermate = None

        l = logging.getLogger()
        self.log_level = l.getEffectiveLevel()

        # Output catcher using a helper class
        wx.App.outputWindowClass = OdemisOutputWindow

        # Constructor of the parent class
        # ONLY CALL IT AT THE END OF :py:method:`__init__` BECAUSE OnInit will
        # be called
        # and it needs the attributes defined in this constructor!
        # Change exception hook so unexpected exception get caught by the logger.
        # Done before OnInit(), so that an exception during the initialisation is
        # handled (and reported to the telemetry) only once.
        sys.excepthook = self.excepthook
        wx.App.__init__(self, redirect=True)

        if file_name:
            tab = self.main_data.getTabByName(TabName.ANALYSIS)
            self.main_data.tab.value = tab
            wx.CallLater(500, tab.load_data, file_name)

    def OnInit(self):
        """ Initialize the GUI

        This method is automatically called from the :wx:`App` constructor

        """

        gui.legend_logo = "legend_logo_delmic.png"
        if self._is_standalone:
            microscope = None
            gui.icon = img.getIcon("icon/ico_gui_viewer_256.png")
            gui.name = odemis.__shortname__ + " Viewer"

            if "delphi" == self._is_standalone:
                gui.logo = img.getBitmap("logo_delphi.png")
                gui.legend_logo = "legend_logo_delphi.png"
        else:
            gui.icon = img.getIcon("icon/ico_gui_full_256.png")
            gui.name = odemis.__shortname__
            try:
                microscope = model.getMicroscope()
            except (IOError, Pyro4.errors.CommunicationError) as e:
                logging.exception("Failed to connect to back-end")
                msg = ("The Odemis GUI could not connect to the Odemis back-end:"
                       "\n\n{0}\n\n"
                       "Launch user interface anyway?").format(e)

                answer = wx.MessageBox(msg,
                                       "Connection error",
                                       style=wx.YES | wx.NO | wx.ICON_ERROR)
                if answer == wx.NO:
                    sys.exit(1)
                microscope = None
            else:
                # Start a new session: drop any telemetry consent override left over from a
                # previous GUI (eg, after a crash), as early as possible, and before the
                # consent is shown to the user.
                telemetry.reset_session_consent()
                if microscope.role == "delphi":
                    gui.logo = img.getBitmap("logo_delphi.png")
                    gui.legend_logo = "legend_logo_delphi.png"

        # Warn the user the version is a development version.
        # Stable versions are of the form "vX.Y.Z", while development versions are "vX.Y.0-QQQ..."
        if "-" in odemis.__version__:
            gui.name += " (development)"

        # TODO: if microscope.ghost is not empty => wait and/or display a special
        # "hardware status" tab.

        if microscope and microscope.role == "mbsem":
            self.main_data = guimodel.FastEMMainGUIData(microscope)
        elif microscope and microscope.role == "meteor":
            self.main_data = guimodel.CryoMainGUIData(microscope)
        else:
            self.main_data = guimodel.MainGUIData(microscope)

        if not self.main_data.is_viewer:
            telemetry.log_app_start("gui", self.main_data.role)

        # Load the main frame
        self.main_frame = MainFrame(None)

        self.init_gui()

        try:
            from odemis.gui.dev.powermate import Powermate
            self.dev_powermate = Powermate(self.main_data)
        except (LookupError, NotImplementedError) as ex:
            logging.debug("Not using Powermate: %s", ex)
        except Exception:
            logging.exception("Failed to load Powermate support")

        # Application successfully launched
        return True

    def init_gui(self):
        """ This method binds events to menu items and initializes GUI controls """

        try:
            # Add frame icon
            ib = wx.IconBundle()
            ib.AddIcon(gui.icon)
            self.main_frame.SetIcons(ib)
            self.main_frame.SetTitle(gui.name)

            # IMPORTANT NOTE:
            # As all tab panels are hidden on start-up, the MinSize attribute
            # of the main GUI frame will be set to such a low value that most of
            # the interface will be invisible if the user takes the interface out of
            # 'full screen' view.
            # Also, Gnome's GDK library will start spewing error messages, saying
            # it cannot draw certain images, because the dimensions are 0x0.
            self.main_frame.SetMinSize((1000, 550))
            # Explicitly size the frame to the display's client area, in
            # addition to Maximize(): some window managers only honour the
            # maximize request once the frame is actually mapped, which can
            # otherwise make the (collapsed, mostly-hidden) frame flash at
            # its small pre-layout size for a moment right after Show(),
            # before snapping to full screen.
            self.main_frame.Maximize()  # must be done before Show()

            # Only show the dialog if today is the right day, before even showing the main window
            if not self.main_data.is_viewer:
                show_important_thought_dialog(self.main_frame)

            # List of all possible tabs used in Odemis' main GUI, and only load the tabs depending on
            # the current microscope role.
            from odemis.gui.cont.tabs.analysis_tab import AnalysisTab

            tab_defs = [
                # Analysis tab is common to almost all roles, so always load it.
                # (the mbsem actually doesn't use it, but it's simpler to load it all the time)
                {
                    "name": TabName.ANALYSIS.value,
                    "controller": AnalysisTab,
                    "button": self.main_frame.btn_tab_inspection,
                    "panel": PnlTabInspection
                }
            ]
            if self.main_data.role in ("secom", "delphi", "sem", "optical"):
                from odemis.gui.cont.tabs.secom_streams_tab import SecomStreamsTab
                from odemis.gui.cont.tabs.secom_align_tab import SecomAlignTab

                tab_defs.extend([
                    {
                        # Unique name of the tab
                        "name": TabName.SECOM_LIVE.value,
                        # Tab controller for this tab
                        "controller": SecomStreamsTab,
                        # Tab button for this tab
                        "button": self.main_frame.btn_tab_secom_streams,
                        # Constructor of the tab panel
                        "panel": PnlTabSecomStreams
                    },
                    {
                        "name": TabName.SECOM_ALIGN.value,
                        "controller": SecomAlignTab,
                        "button": self.main_frame.btn_tab_align,
                        "panel": PnlTabSecomAlign
                    },
                ])
            elif self.main_data.role in ("sparc-simplex", "sparc", "sparc2"):
                from odemis.gui.cont.tabs.sparc_acquisition_tab import SparcAcquisitionTab
                from odemis.gui.cont.tabs.sparc_align_tab import SparcAlignTab
                from odemis.gui.cont.tabs.sparc2_align_tab import Sparc2AlignTab
                from odemis.gui.cont.tabs.sparc2_chamber_tab import ChamberTab

                tab_defs.extend([
                    {
                        "name": TabName.SPARC_ACQUI.value,
                        "controller": SparcAcquisitionTab,
                        "button": self.main_frame.btn_tab_sparc_acqui,
                        "panel": PnlTabSparcAcqui
                    },
                    {
                        "name": TabName.SPARC_CHAMBER.value,
                        "controller": ChamberTab,
                        "button": self.main_frame.btn_tab_sparc_chamber,
                        "panel": PnlTabSparcChamber
                    },
                    {
                        "name": TabName.SPARC_ALIGN.value,
                        "controller": SparcAlignTab,
                        "button": self.main_frame.btn_tab_sparc_align,
                        "panel": PnlTabSparcAlign
                    },
                    {
                        "name": TabName.SPARC2_ALIGN.value,
                        "controller": Sparc2AlignTab,
                        "button": self.main_frame.btn_tab_sparc_align,
                        "panel": PnlTabSparc2Align
                    },
                ])

            elif self.main_data.role in ("meteor",):
                from odemis.gui.cont.tabs.correlation_tab import CorrelationTab
                from odemis.gui.cont.tabs.cryo_chamber_tab import CryoChamberTab
                from odemis.gui.cont.tabs.localization_tab import LocalizationTab
                from odemis.gui.cont.tabs.fibsem_tab import FibsemTab

                from odemis.gui.cont import features

                tab_defs.extend([
                    {
                        "name": TabName.METEOR_CORRELATION.value,
                        "controller": CorrelationTab,
                        "button": self.main_frame.btn_tab_correlation,
                        "panel": PnlTabCorrelation
                    },
                    {
                        "name": TabName.CRYOSECOM_CHAMBER.value,
                        "controller": CryoChamberTab,
                        "button": self.main_frame.btn_tab_cryosecom_chamber,
                        "panel": PnlTabCryosecomChamber
                    },
                    {
                        "name": TabName.CRYOSECOM_LOCALIZATION.value,
                        "controller": LocalizationTab,
                        "button": self.main_frame.btn_tab_localization,
                        "panel": PnlTabLocalization
                    },
                    {
                        "name": TabName.METEOR_FIBSEM.value,
                        "controller": FibsemTab,
                        "button": self.main_frame.btn_tab_fibsem,
                        "panel": PnlTabFibsem
                    },
                ])

            elif self.main_data.role == "mbsem":
                from odemis.gui.cont.tabs.fastem_main_tab import FastEMMainTab

                tab_defs.extend([
                    {
                        "name": TabName.FASTEM_MAIN.value,
                        "controller": FastEMMainTab,
                        "button": self.main_frame.btn_tab_fastem_main,
                        "panel": PnlTabFastemMain
                    },
                ])
            elif self.main_data.role is None:  # viewer
                # Correlation tab is also an option on the viewer.
                from odemis.gui.cont.tabs.correlation_tab import CorrelationTab

                tab_defs.extend([
                    {
                        "name": TabName.METEOR_CORRELATION.value,
                        "controller": CorrelationTab,
                        "button": self.main_frame.btn_tab_correlation,
                        "panel": PnlTabCorrelation
                    },
                ])
            else:
                logging.warning("Unknown microscope role '%s', no specific tab will be loaded", self.main_data.role)

            # Create the main tab controller and store a global reference
            # in the odemis.gui.cont package
            self.tab_controller = tabs.TabBarController(tab_defs, self.main_frame, self.main_data)

            # Connect the log panel button of each tab
            def toggle_log_panel(_):
                self.main_data.debug.value = not self.main_frame.pnl_log.IsShown()

            for tab in self.tab_controller.get_tabs():
                if hasattr(tab.panel, 'btn_log'):
                    tab.panel.btn_log.Bind(wx.EVT_BUTTON, toggle_log_panel)
            self.main_frame.btn_log.Bind(wx.EVT_BUTTON, toggle_log_panel)

            self.main_data.debug.subscribe(self.on_debug_va, init=True)
            self.main_data.level.subscribe(self.on_level_va, init=True)
            log.create_gui_logger(self.main_frame.txt_log, self.main_data.debug, self.main_data.level)

            self._menu_controller = MenuController(self.main_data, self.main_frame, self._data_collector)
            # Menu events
            self.main_frame.Bind(wx.EVT_MENU, self.on_close_window, id=self.main_frame.menu_item_quit.GetId())

            self.main_frame.Bind(wx.EVT_CLOSE, self.on_close_window)

            # To handle "Save snapshot" menu
            self._snapshot_controller = acquisition.SnapshotController(self.main_data,
                                                                       self.main_frame)

            # Update the logo if a non-default logo is defined
            if gui.logo:
                self.main_frame.logo.SetBitmap(gui.logo)
            # Update legend logo filepath
            self.main_frame.legend_logo = gui.legend_logo

            # Now starts the plugins, after the rest of the GUI is ready
            pfns = plugin.find_plugins()
            for p in pfns:
                pis = plugin.load_plugin(p, self.main_data.microscope, self)
                self.plugins.extend(pis)

            # add temperature controller
            if self.main_data.sample_thermostat:
                self._temperature_controller = TemperatureController(self.main_frame, self.main_data.sample_thermostat)

            # making it very late seems to make it smoother
            wx.CallAfter(self.main_frame.Show)
            # Due to a bug in wxPython, sometimes the .Maximize() at the beginning of the function
            # has no effect. So we call it after the Show() to be sure it works.
            wx.CallAfter(self.main_frame.Maximize)
            wx.CallAfter(self.main_frame.SetSize, wx.Display(0).GetClientArea())

        except Exception:
            self.excepthook(*sys.exc_info())
            # Re-raise the exception, so the program will exit. If this is not
            # done and exception will prevent the GUI from being shown, while
            # the program keeps running in the background.
            raise

    @call_in_wx_main
    def on_debug_va(self, enabled):
        """
        Sets (or unset) the application into "debug mode", opening the log panel
        """
        self.main_frame.pnl_log.Show(enabled)

        for tab in self.tab_controller.get_tabs():
            if hasattr(tab.panel, 'btn_log'):
                tab.panel.btn_log.Show(not enabled)

        # Reset highest log level
        self.main_data.level.value = 0
        self.main_frame.Layout()

    @call_in_wx_main
    def on_level_va(self, log_level):
        """ Set the log button color """
        # As this function is called in the main thread, it might not be called
        # in the called order. Therefore, the log level might not be up-to-date.
        # => Read the log level from the model, which contains the latest value.
        log_level = self.main_data.level.value

        colour = 'def'

        if log_level >= logging.ERROR:
            colour = 'red'
        elif log_level >= logging.WARNING:
            colour = 'orange'

        for tab in self.tab_controller.get_tabs():
            if hasattr(tab.panel, 'btn_log'):
                tab.panel.btn_log.set_face_colour(colour)

    def on_close_window(self, evt=None):
        """ This method cleans up and closes the Odemis GUI. """
        logging.info("Exiting Odemis")

        if self.main_data.is_acquiring.value:
            msg = ("Acquisition in progress!\n\n"
                   "Please cancel the current acquisition operation before exiting Odemis.")
            dlg = wx.MessageDialog(self.main_frame, msg, "Exit", wx.OK | wx.ICON_STOP)
            # if dlg.ShowModal() == wx.ID_NO:
            dlg.ShowModal()
            dlg.Destroy()  # frame
            return

        # Check if there's any action to do before tab termination
        # Do not terminate if returned False
        if not self.tab_controller.query_terminate():
            return

        if not self.main_data.is_viewer:
            telemetry.log_app_stop("gui", self.main_data.role)
            # The session is over => back to the default consent
            telemetry.reset_session_consent()

        for p in self.plugins:
            try:
                p.terminate()
            except Exception:
                logging.exception("Failed to end the plugin properly")
        self.plugins = []

        if self.dev_powermate:
            self.dev_powermate.terminate()

        try:
            # let all the tabs know we are stopping
            self.tab_controller.terminate()
        except Exception:
            logging.exception("Error during GUI shutdown")

        try:
            log.stop_gui_logger()
        except Exception:
            logging.exception("Error stopping GUI logging")

        self.main_frame.Destroy()

    def excepthook(self, etype, value, trace):
        """ Method to intercept unexpected errors that are not caught
        anywhere else and redirects them to the logger.
        Note that exceptions caught and logged will appear in the text pane,
        but not cause it to pop-up (as this method will not be called).
        """
        # An exception raised during the initialisation is first handled explicitly,
        # and then passed again by wxPython => only handle it once.
        if value is not None and value is self._last_exception:
            return
        self._last_exception = value

        # in case of error here, don't call again, it'd create infinite recursion
        if sys and traceback:
            sys.excepthook = sys.__excepthook__

            try:
                exc = traceback.format_exception(etype, value, trace)
                try:
                    remote_tb = value._pyroTraceback
                    rmt_exc = "Remote exception %s" % ("".join(remote_tb),)
                except AttributeError:
                    rmt_exc = ""
                logging.error("".join(exc) + rmt_exc)
                # logging.error() is called without the exception information, so the
                # telemetry handler doesn't see it => explicitly record it (once).
                if not isinstance(value, (KeyboardInterrupt, SystemExit)):
                    telemetry.log_exception(etype, value, trace)  # never raises
            finally:
                # put us back
                sys.excepthook = self.excepthook
        # python is ending... can't rely on anything
        else:
            print("%s: %s\n%s" % (etype, value, trace))

    def showwarning(self, message, category, filename, lineno, file=None, line=None):
        """
        Called when a warning is generated.
        The default behaviour is to write it on stderr, which would lead to it
        being shown as an error.
        """
        warn = warnings.formatwarning(message, category, filename, lineno, line)
        logging.warning(warn)


class OdemisOutputWindow(object):
    """ Helper class which allows ``wx`` to display uncaught
        messages in the way defined by the :py:mod:`log` module. """
    def __init__(self):
        pass

    def write(self, txt):
        if txt.strip() != "":
            logging.error("[CAP] %s", txt.strip())

    # Just to comply with the interface of sys.stdout
    def flush(self):
        pass


def installThreadExcepthook():
    """ Workaround for sys.excepthook thread bug
    http://spyced.blogspot.com/2007/06/workaround-for-sysexcepthook-bug.html

    Call once from ``__main__`` before creating any threads.
    """
    init_old = threading.Thread.__init__

    def init(self, *args, **kwargs):
        init_old(self, *args, **kwargs)
        run_old = self.run

        def run_with_except_hook(*args, **kw):
            try:
                run_old(*args, **kw)
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception:
                sys.excepthook(*sys.exc_info())

        self.run = run_with_except_hook
    threading.Thread.__init__ = init


def main(args):
    """
    args is the list of arguments passed
    """

    # HACK: odemis.model sets it at 16, because some hardware components needs
    # a lot of simultaneous connections. One the client side, there is almost
    # no server created, so it's useless... excepted for the callback of
    # RemoteFutures (corresponding to actuator moves). But even in such case,
    # 1 connection should be enough in every case. To be safe, we set it to 2.
    # That helps to reduce memory usage.
    Pyro4.config.THREADPOOL_MINTHREADS = 2

    # arguments handling
    parser = argparse.ArgumentParser(prog="odemis-gui",
                                     description=odemis.__fullname__)

    # nargs="?" to allow to pass just -f without argument, for the Linux desktop
    # file to work easily.
    parser.add_argument('-f', '--file', dest="file_name", nargs="?", default=None,
                        help="File to display")
    parser.add_argument('--version', dest="version", action='store_true',
                        help="show program's version number and exit")
    parser.add_argument('--standalone', dest="standalone", action='store_true',
                        default=False, help="just display simple interface, "
                        "without trying to connect to the back-end")
    parser.add_argument("--log-level", dest="loglev", metavar="<level>", type=int,
                        default=0, help="set verbosity level (0-2, default = 0)")
    parser.add_argument('--log-target', dest='logtarget',
                        help="Location of the GUI log file")

    options = parser.parse_args(args[1:])

    # Cannot use the internal feature, because it doesn't support multiline
    if options.version:
        print(odemis.__fullname__ + " " + odemis.__version__ + "\n" +
              odemis.__copyright__ + "\n" +
              "Licensed under the " + odemis.__license__)
        return 0

    # Set up logging before everything else
    if options.loglev < 0:
        parser.error("log-level must be positive.")
    loglev_names = [logging.WARNING, logging.INFO, logging.DEBUG]
    loglev = loglev_names[min(len(loglev_names) - 1, options.loglev)]
    log.init_logger(loglev, options.logtarget)
    # Record the exceptions in the telemetry (if the user accepted it)
    telemetry.log_exceptions()

    if 'linux' in sys.platform:
        # Set WM_CLASS on linux, needed to get connected to the right icon.
        # wxPython doesn't do it, see http://trac.wxwidgets.org/ticket/12778
        try:
            import gi
            from gi.repository import GLib

            # Must be done before the first window is displayed
            name = odemis.__shortname__
            if options.standalone:
                name += "-standalone"
            GLib.set_prgname(name)
        except Exception:
            logging.info("Failed to set WM_CLASS")

    logging.info("\n\n************  Starting Odemis GUI  ************\n")
    logging.info("Odemis GUI v%s (from %s) using Python %d.%d",
                 odemis.__version__, __file__, sys.version_info[0], sys.version_info[1])
    logging.info("wxPython v%s", wx.version())

    if wx.MAJOR_VERSION <= 3:
        logging.error("wxPython 3 is not supported anymore")
        app = wx.App()
        wx.MessageBox("Your system is using an old version of wxPython (%s) which is not supported anymore.\n"
                      "Please update with \"sudo apt install python3-wxgtk4.0\"." % (wx.version(),),
                      "Library needs to be updated",
                      style=wx.OK | wx.ICON_ERROR)
        return 129

    # Create application. It changes the exception hook so unexpected exception get
    # caught by the logger.
    backup_excepthook = sys.excepthook
    app = OdemisGUIApp(standalone=options.standalone, file_name=options.file_name)

    # Warnings are shown as warnings in the log.
    warnings.showwarning = app.showwarning

    # Start the application
    app.MainLoop()
    app.Destroy()

    sys.excepthook = backup_excepthook

if __name__ == '__main__':
    installThreadExcepthook()
    main(sys.argv)
