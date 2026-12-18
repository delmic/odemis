# -*- coding: utf-8 -*-

"""
@author: Rinze de Laat, Éric Piel, Philip Winkler, Victoria Mavrikopoulou,
         Anders Muskens, Bassim Lazem, Patrick Cleeve

Copyright © 2012-2022 Rinze de Laat, Éric Piel, Delmic

Handles the switch of the content of the main GUI tabs.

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

import collections
import logging
import os.path
from typing import List, Optional, Union
import wx

from odemis.gui import conf

from odemis import dataio
from odemis import model
import odemis.gui
import odemis.gui.cont.export as exportcont
from odemis.gui.cont.stream_bar import StreamBarController
import odemis.gui.cont.views as viewcont
import odemis.gui.model as guimod
import odemis.gui.util as guiutil
from odemis.acq.stream import OpticalStream, EMStream, StaticStream
from odemis.gui.cont.correlation import CorrelationController
from odemis.gui.cont.cryo_overview import FM_FRAME, CryoOverviewViewController
from odemis.gui.cont.tabs.stream_load_mixin import StreamLoadMixin
from odemis.gui.model import TOOL_ACT_ZOOM_FIT
from odemis.gui.cont.tabs.tab import Tab
from odemis.util.dataio import open_acquisition, open_files_and_stitch


class CorrelationTab(StreamLoadMixin, Tab):

    def __init__(self, name: str,
                 button: odemis.gui.comp.buttons.TabButton,
                 panel: wx.Panel,
                 main_frame: wx.Frame,
                 main_data: odemis.gui.model.MainGUIData):
        """ Correlation tab for the correlation of multiple streams"""

        tab_data = guimod.CryoCorrelationGUIData(main_data)
        super().__init__(name, button, panel, main_frame, tab_data)

        self.main_data = main_data

        # create the views, view_controller, and then add streams
        vpv = self._create_views(panel.pnl_correlaton_grid.viewports)
        self.view_controller = viewcont.ViewPortController(tab_data, panel, vpv)

        # Connect the view selection buttons
        buttons = collections.OrderedDict([
            (panel.btn_correlation_view_all,
                (None, panel.lbl_correlation_view_all)),
            (panel.btn_correlation_view_tl,
                (panel.vp_correlation_tl, panel.lbl_correlation_view_tl)),
            (panel.btn_correlation_view_tr,
                (panel.vp_correlation_tr, panel.lbl_correlation_view_tr)),
            (panel.btn_correlation_view_bl,
                (panel.vp_correlation_bl, panel.lbl_correlation_view_bl)),
            (panel.btn_correlation_view_br,
                (panel.vp_correlation_br, panel.lbl_correlation_view_br)),
        ])

        # view selector
        self._view_selector = viewcont.ViewButtonController(
            tab_data,
            panel,
            buttons,
            panel.pnl_correlaton_grid.viewports
        )

        # stream bar controller
        self._streambar_controller = StreamBarController(
            tab_data,
            panel.pnl_correlation_streams,
            static=True,
        )

        self._streambar_controller.add_action("From file...", self._on_add_file)
        self._streambar_controller.add_action("From tileset...", self._on_add_tileset)
        self.panel.fp_correlation_streams.Show(True) # show stream bar panel always

        # Overview images. All the views are in the FM frame: the SEM overviews are moved onto the FM ones.
        # The stream bar is shared by the 4 views, and should list each overview once. So only the FM view
        # (for the FM overviews) and the SEM view (for the SEM overviews) add stream panels; the overlay views
        # show the streams without panels. The panels act on the focused view, so that a stream can also be
        # hidden in an overlay view.
        fm, sem = model.MD_AT_FLUO, model.MD_AT_EM
        overview_views = (
            # (acquisition types shown, creates the stream panels), in the order of _create_views()
            ((fm,), True),  # Top-left: "FLM Overview"
            ((sem,), True),  # Top-right: "SEM Overview"
            ((fm, sem), False),  # Bottom-left: "Overlay 1"
            ((fm, sem), False),  # Bottom-right: "Overlay 2"
        )
        self._overview_view_controllers = []
        for view, vp, (acq_types, creates_panels) in zip(tab_data.views.value, panel.pnl_correlaton_grid.viewports,
                                                         overview_views):
            self._overview_view_controllers.append(CryoOverviewViewController(
                main_data, view, FM_FRAME, acq_types,
                stream_bar_controller=self._streambar_controller if creates_panels else None,
                canvas=vp.canvas,
                link_panels=False,
            ))

        # correlation controller
        self._correlation_controller = CorrelationController(
            tab_data,
            panel,
            self,
            panel.pnl_correlaton_grid.viewports
        )

        # export controller
        self.export_controller = exportcont.ExportController(tab_data, main_frame, panel, vpv)

        self.conf = conf.get_acqui_conf()

        # Toolbar
        self.tb = panel.correlation_toolbar
        for t in guimod.TOOL_ORDER:
            if t in tab_data.tool.choices:
                self.tb.add_tool(t, tab_data.tool)
        # Add fit view to content to toolbar
        self.tb.add_tool(TOOL_ACT_ZOOM_FIT, self.view_controller.fitViewToContent)

    @property
    def streambar_controller(self):
        return self._streambar_controller

    @property
    def correlation_controller(self):
        return self._correlation_controller

    def _create_views(self, viewports: list) -> collections.OrderedDict:
        """
        Create views depending on the actual hardware present
        :param viewports: list of viewports
        :return OrderedDict: as needed for the ViewPortController
        """
        # Acquired data at the top, live data at the bottom
        vpv = collections.OrderedDict([
            (viewports[0], # focused view
             {"name": "FLM Overview",
              "stream_classes": OpticalStream,
              }),
            (viewports[1],
             {"name": "SEM Overview",
              "stream_classes": EMStream,
              }),
            (viewports[2],
             {"name": "Overlay 1",
              "stream_classes": StaticStream,
              }),
            (viewports[3],
             {"name": "Overlay 2",
              "stream_classes": StaticStream,
              }),
        ])

        return vpv

    # from analysis/gallery tab
    def _on_add_file(self) -> None:
        """
        Called when the user requests to extend the current acquisition with
        an extra file.
        """
        self.select_acq_file()

    def _on_add_tileset(self) -> None:
        self.select_acq_file(tileset=True)

    def select_acq_file(self, tileset: bool = False):
        """ Open an image file using a file dialog box, and import it as overview (copied into
        the project folder, and shown in every tab).

        tileset (bool): if True, open files as tileset and stitch together
        return (boolean): True if the user did pick a file, False if it was
        cancelled.
        """
        # Find the available formats (and corresponding extensions)
        formats_to_ext = dataio.get_available_formats(os.O_RDONLY)

        path = self.conf.last_path

        wildcards, formats = guiutil.formats_to_wildcards(formats_to_ext, include_all=True, case_sensitive=False)
        msg = "Choose a file to load" if not tileset else "Choose a tileset to load"
        dialog = wx.FileDialog(self.panel,
                            message=msg,
                            defaultDir=path,
                            defaultFile="",
                            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE,
                            wildcard=wildcards)

        # Show the dialog and check whether is was accepted or cancelled
        if dialog.ShowModal() != wx.ID_OK:
            return False

        # Detect the format to use
        fmt = formats[dialog.GetFilterIndex()]

        overview_controller = self.main_data.overview_controller
        try:
            if tileset:
                filenames = dialog.GetPaths()
                data = open_files_and_stitch(filenames)
                overview_controller.import_overview_data(data, filenames[0])
            else:
                for filename in dialog.GetPaths():
                    logging.debug("Importing file %s as overview", filename)
                    overview_controller.import_overview_data(open_acquisition(filename, fmt), filename)
        except Exception:
            logging.exception("Failed to import the overview")
        return True

    def load_streams(self, das: List[Union[model.DataArray, model.DataArrayShadow]],
                     filename: Optional[os.PathLike] = None, **_) -> None:
        """
        Import data as overview (see CryoOverviewController.import_overview_data()). It is then
        shown in every tab.
        :param das: the data to import
        :param filename: the file the data comes from
        """
        self.main_data.overview_controller.import_overview_data(das, filename or "overview")

    @classmethod
    def get_display_priority(cls, main_data) -> Optional[int]:
        if main_data.is_viewer:
            return 0 # low priority in viewer
        if main_data.role == "meteor":
            return 1
        else:
            return None
