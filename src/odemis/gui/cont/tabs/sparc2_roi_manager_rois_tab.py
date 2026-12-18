# -*- coding: utf-8 -*-

"""
@author: Nandish Patel

Copyright © 2026 Nandish Patel, Delmic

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
import math
from typing import List

import wx
from wx.grid import GridCellFloatEditor, GridCellNumberEditor

from odemis.gui.comp.buttons import TabButton
from odemis.gui.comp.sparc2_roi import Sparc2ROI
from odemis.gui.cont.fastem_project_grid_base import (
    Column,
    GridBase,
    Row,
)
from odemis.gui.cont.sparc2_roi_grid import ROIColumnNames
from odemis.gui.cont.tabs.tab import Tab
from odemis.gui.model.tab_gui_data import MicroscopyGUIData, SparcAcquisitionGUIData
from odemis.util import units
from odemis.util.filename import make_compliant_string, make_unique_name

# Name given to a ROI if none is provided
DEFAULT_ROI_NAME = "ROI-1"


class ROIRow(Row):
    """Class representing a row in the ROI (Region of Interest) grid."""

    def __init__(self, data: dict, roa: Sparc2ROI, index: int = -1) -> None:
        """
        :param data: A dictionary of data for the row, where keys are column labels.
        :param roa: The ROI associated with the row.
        :param index: The index of the row.
        """
        super().__init__(data, roa, index)

    def to_dict(self) -> dict:
        """
        Converts the ROIRow instance to a dictionary format.

        :returns: The ROIRow data in dictionary format.
        """
        return {
            "index": self.index,
            "data": self.data,
            "roa": self.roa.to_dict(),
        }

    @staticmethod
    def from_dict(roi: dict, tab_data: MicroscopyGUIData) -> "ROIRow":
        """
        Creates a ROIRow instance from a dictionary.

        :param roi: Dictionary containing the ROI row data.
        :param tab_data: Data related to the tab.
        :returns: The created ROIRow instance.
        """
        return ROIRow(roi["data"], Sparc2ROI.from_dict(roi["roa"], tab_data), int(roi["index"]))

    @staticmethod
    def find_next_slice_index(name: str, rows: List[Row]) -> int:
        """
        ROIs have no slice index, they are identified by their unique name.

        :param name: The name for which the index is to be found.
        :param rows: The list of existing rows.
        :returns: Always 0.
        """
        return 0

    @staticmethod
    def is_unique_name_slice_idx(name: str, slice_idx: int, rows: List[Row]) -> bool:
        """
        Checks if the given name is unique in the list of rows. ROIs have no slice index,
        so only the name is checked.

        :param name: The name to check for uniqueness.
        :param slice_idx: Not used.
        :param rows: The list of existing rows.
        :returns: True if the name is unique, False otherwise.
        """
        return all(row.data[ROIColumnNames.NAME.value] != name for row in rows)

    @staticmethod
    def make_unique_name(name: str, rows: List[Row]) -> str:
        """
        Creates a ROI name which is not used by any of the given rows.

        :param name: The proposed name.
        :param rows: The list of existing rows.
        :returns: The unique name.
        """
        names = {row.data[ROIColumnNames.NAME.value] for row in rows}
        return make_unique_name(name, names)

    def update_data(self) -> None:
        """
        Updates the position, size and rotation data of the row based on the ROI shape.
        """
        posx, posy = self.roa.shape.get_position()
        sizex, sizey = self.roa.shape.get_size()
        self.data[ROIColumnNames.POSX.value] = round(posx, 9)
        self.data[ROIColumnNames.POSY.value] = round(posy, 9)
        self.data[ROIColumnNames.SIZEX.value] = units.readable_str(sizex, unit="m", sig=3)
        self.data[ROIColumnNames.SIZEY.value] = units.readable_str(sizey, unit="m", sig=3)
        self.data[ROIColumnNames.ROT.value] = round(math.degrees(self.roa.shape.rotation))

    def on_cell_changing(self, new_value: str, row: int, col: int, grid: GridBase) -> str:
        """
        Handles changes in cell values and updates associated data and ROI.

        :param new_value: The new value to set in the cell. The cell editor
            class will make sure that a user can only input value in the cell of
            the correct type.
        :param row: The index of the row being modified.
        :param col: The index of the column being modified.
        :param grid: The grid instance that contains the row.
        :returns: The value to set in the cell.
        """
        value_to_set = new_value
        col = grid.columns[col]
        if col.label == ROIColumnNames.NAME.value:
            value_to_set = make_compliant_string(value_to_set)
            if not value_to_set:
                value_to_set = DEFAULT_ROI_NAME
            other_rows = [r for r in grid.rows if r is not self]
            value_to_set = ROIRow.make_unique_name(value_to_set, other_rows)
            self.data[ROIColumnNames.NAME.value] = value_to_set
            self.roa.shape.name.value = value_to_set
            self.roa.name.value = value_to_set
        elif col.label == ROIColumnNames.POSX.value:
            if not value_to_set:
                value_to_set = str(self.data[ROIColumnNames.POSX.value])
            else:
                posy = self.data[ROIColumnNames.POSY.value]
                self.data[ROIColumnNames.POSX.value] = posx = float(value_to_set)
                self.roa.shape.move_to((posx, posy))
                self.roa.shape.cnvs.request_drawing_update()
        elif col.label == ROIColumnNames.POSY.value:
            if not value_to_set:
                value_to_set = str(self.data[ROIColumnNames.POSY.value])
            else:
                posx = self.data[ROIColumnNames.POSX.value]
                self.data[ROIColumnNames.POSY.value] = posy = float(value_to_set)
                self.roa.shape.move_to((posx, posy))
                self.roa.shape.cnvs.request_drawing_update()
        elif col.label == ROIColumnNames.ROT.value:
            self.data[ROIColumnNames.ROT.value] = rot = int(value_to_set)
            self.roa.shape.set_rotation(math.radians(rot))
            self.roa.shape.cnvs.request_drawing_update()
        return value_to_set


class Sparc2ROIManagerROIsTab(Tab):
    """Tab class for displaying and interacting with the ROIs of the SPARC acquisition tab."""

    def __init__(
        self,
        name: str,
        button: TabButton,
        panel: wx.Panel,
        main_frame: wx.Frame,
        tab_data: SparcAcquisitionGUIData,
    ) -> None:
        """
        :param name: The name of the tab.
        :param button: The button associated with the tab.
        :param panel: The panel that contains the tab's UI components.
        :param main_frame: The main application window.
        :param tab_data: The data model of the SPARC acquisition tab.
        """
        super().__init__(name, button, panel, main_frame, tab_data)

        self.grid = GridBase(panel, size=panel.Size)
        self.columns = [
            Column(0, ROIColumnNames.NAME.value),
            Column(
                1,
                ROIColumnNames.POSX.value,
                editor_cls=GridCellFloatEditor,
                editor_args={"precision": 9},
            ),
            Column(
                2,
                ROIColumnNames.POSY.value,
                editor_cls=GridCellFloatEditor,
                editor_args={"precision": 9},
            ),
            Column(
                3,
                ROIColumnNames.SIZEX.value,
                editor_cls=GridCellFloatEditor,
                is_read_only=True,
            ),
            Column(
                4,
                ROIColumnNames.SIZEY.value,
                editor_cls=GridCellFloatEditor,
                is_read_only=True,
            ),
            Column(
                5,
                ROIColumnNames.ROT.value,
                editor_cls=GridCellNumberEditor,
                editor_args={"min": 0, "max": 360},
            ),
        ]
        # The order of the ROIs is the order of the rows, as shown by the row labels
        self.grid.set_columns(self.columns)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.grid, proportion=1, flag=wx.EXPAND)
        panel.SetSizer(sizer)

    def Show(self, show: bool = True) -> None:
        # Don't call Tab.Show(), as it would connect the main frame menu items to
        # this sub-tab, while they are handled by the SPARC acquisition tab.
        self.button.SetToggle(show)
        self.panel.Show(show)
        # The tab panels share the same sizer, so it needs to be updated
        self.panel.Parent.Layout()
