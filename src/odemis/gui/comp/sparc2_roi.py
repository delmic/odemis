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
from typing import TYPE_CHECKING, List, Tuple

from odemis import model
from odemis.gui.comp.overlay.rectangle import RectangleOverlay
from odemis.gui.comp.overlay.shapes import EditableShape

if TYPE_CHECKING:
    from odemis.gui.model.main_gui_data import MainGUIData
    from odemis.gui.model.tab_gui_data import MicroscopyGUIData


class Sparc2ROI:
    """
    Region of interest (ROI) of the SPARC acquisition tab, as drawn in the SEM view
    and listed in the ROI manager.
    """

    def __init__(self, shape: EditableShape, main_data: "MainGUIData", name: str = "") -> None:
        """
        :param shape: The shape representing the ROI in the canvas.
        :param main_data: The data corresponding to the entire GUI.
        :param name: Name of the ROI.
        """
        self.shape = shape
        self.main_data = main_data
        self.name = model.StringVA(name)

    def to_dict(self) -> dict:
        """
        Convert the necessary class attributes and its values to a dict.
        This method can be used to gather data for creating a json file.

        :returns: The ROI data.
        """
        return {
            "name": self.name.value,
            "shape": self.shape.to_dict(),
        }

    @staticmethod
    def from_dict(roi: dict, tab_data: "MicroscopyGUIData") -> "Sparc2ROI":
        """
        Use the dict keys and values to reconstruct the class from a json file.

        :param roi: The dict containing the class attributes and its values as key value pairs.
            to_dict() method must have been used previously to create this dict.
        :param tab_data: The data corresponding to a GUI tab helpful while reconstructing the class.
        :returns: The reconstructed ROI.
        :raises ValueError: If the shape type is not supported.
        """
        shape_data = roi["shape"]
        if shape_data["type"] != RectangleOverlay.__name__:
            raise ValueError(f"Unsupported ROI shape type {shape_data['type']}.")
        shape = RectangleOverlay.from_dict(shape_data, tab_data)
        return Sparc2ROI(shape, tab_data.main, name=roi["name"])

    def on_points(self, points: List[Tuple[float, float]]) -> None:
        """
        Called when the points of the ROI shape have changed (e.g. resize, moving).
        Nothing depends on the ROI geometry yet, so there is nothing to update.
        It is present as the ROI manager grid unsubscribes it when a ROI is deleted.

        :param points: List of points (x, y) representing the shape in physical coordinates.
        """
        pass
