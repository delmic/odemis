#!/usr/bin/env python3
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

Generates the icons representing the type of data shown in a view, as used by
the view selector pop-up (see odemis.gui.comp.view_selector.ViewMenuPopup).
For each kind of view, two PNG files are written in src/odemis/gui/img/icon/:
* ico_view_<kind>.png: in the primary text colour
* ico_view_<kind>_blue.png: in the selection colour (for the displayed view)

Run from the root of the repository, after changing the drawing or the theme:
python3 util/generate_view_icons.py
"""

import math
import os
import sys
from typing import List, Tuple

import wx

from odemis.gui.comp.view_selector import (
    ALL_VIEW_KINDS,
    ICON_SIZE,
    VIEW_KIND_ALL,
    VIEW_KIND_AR,
    VIEW_KIND_AR_SPECTRUM,
    VIEW_KIND_CHRONOGRAPH,
    VIEW_KIND_SEM,
    VIEW_KIND_SPECTRUM,
    VIEW_KIND_TEMPORAL_SPECTRUM,
    view_icon_filename,
)
from odemis.gui.layout import theme

ICON_PATH = os.path.join("src", "odemis", "gui", "img")


def draw_view_icon(gc: wx.GraphicsContext, kind: str, size: float, colour: wx.Colour) -> None:
    """
    Draw a generic icon representing the type of data shown in a view.
    :param gc: the context to draw onto, with the icon at the origin
    :param kind: VIEW_KIND_*
    :param size: width and height of the icon
    :param colour: colour of the lines
    """
    s = size
    thick_pen = wx.Pen(colour, 2)
    thin_pen = wx.Pen(colour, 1)
    gc.SetPen(thick_pen)
    gc.SetBrush(wx.TRANSPARENT_BRUSH)

    def curve(points: List[Tuple[float, float]]) -> None:
        """
        Draw a polyline.
        :param points: the successive points of the line
        """
        path = gc.CreatePath()
        path.MoveToPoint(*points[0])
        for p in points[1:]:
            path.AddLineToPoint(*p)
        gc.StrokePath(path)

    def axes() -> None:
        """
        Draw the X and Y axes of a plot.
        """
        curve([(1, 1), (1, s - 1), (s - 1, s - 1)])

    if kind == VIEW_KIND_ALL:
        h = (s - 3) / 2
        for ox, oy in ((1, 1), (h + 2, 1), (1, h + 2), (h + 2, h + 2)):
            gc.DrawRoundedRectangle(ox, oy, h, h, 1.5)
    elif kind == VIEW_KIND_SEM:
        # Image with raster scan lines
        gc.DrawRectangle(1, 1, s - 2, s - 2)
        gc.SetPen(thin_pen)
        for i in range(1, 4):
            ly = 1 + i * (s - 2) / 4
            gc.StrokeLine(4, ly, s - 4, ly)
    elif kind == VIEW_KIND_AR:
        # Polar plot: circle + cross + inner ring
        c = s / 2
        gc.DrawEllipse(1, 1, s - 2, s - 2)
        gc.SetPen(thin_pen)
        gc.DrawEllipse(c - s / 5, c - s / 5, 2 * s / 5, 2 * s / 5)
        gc.StrokeLine(c, 2, c, s - 2)
        gc.StrokeLine(2, c, s - 2, c)
    elif kind == VIEW_KIND_SPECTRUM:
        # Axes + a peak
        axes()
        pts = []
        for i in range(21):
            t = i / 20
            px = 2 + t * (s - 4)
            py = s - 3 - (s - 7) * math.exp(-((t - 0.55) / 0.15) ** 2)
            pts.append((px, py))
        curve(pts)
    elif kind == VIEW_KIND_CHRONOGRAPH:
        # Axes + an exponential decay
        axes()
        pts = []
        for i in range(21):
            t = i / 20
            px = 3 + t * (s - 5)
            py = s - 3 - (s - 7) * math.exp(-t * 4)
            pts.append((px, py))
        curve(pts)
    elif kind == VIEW_KIND_TEMPORAL_SPECTRUM:
        # 2D image (wavelength x time) with a streak: decay along the vertical axis
        gc.DrawRectangle(1, 1, s - 2, s - 2)
        gc.SetPen(thin_pen)
        for ox in (-2, 0, 2):
            pts = []
            for i in range(11):
                t = i / 10
                pts.append((s / 2 + ox * (1 + 2 * t), 3 + t * (s - 6)))
            curve(pts)
    elif kind == VIEW_KIND_AR_SPECTRUM:
        # 2D image (wavelength x angle) with curved bands
        gc.DrawRectangle(1, 1, s - 2, s - 2)
        gc.SetPen(thin_pen)
        for oy in (s * 0.35, s * 0.55, s * 0.75):
            pts = []
            for i in range(11):
                t = i / 10
                pts.append((3 + t * (s - 6), oy - (s / 5) * math.sin(t * math.pi)))
            curve(pts)
    else:
        raise ValueError(f"Unknown view kind {kind}")


def render_icon(kind: str, colour: wx.Colour, fn: str) -> None:
    """
    Draw the icon on a transparent background and save it as PNG.
    :param kind: VIEW_KIND_*
    :param colour: colour of the lines
    :param fn: path of the file to write
    """
    im = wx.Image(ICON_SIZE, ICON_SIZE)
    im.InitAlpha()
    im.SetAlpha(bytes(ICON_SIZE * ICON_SIZE))  # Fully transparent
    gc = wx.GraphicsContext.Create(im)
    draw_view_icon(gc, kind, ICON_SIZE, colour)
    del gc  # The drawing is only copied to the image when the context is destroyed
    if not im.SaveFile(fn, wx.BITMAP_TYPE_PNG):
        raise IOError(f"Failed to save {fn}")
    print(f"Wrote {fn}")


def main() -> int:
    app = wx.App(False)  # Needed for the drawing
    for kind in ALL_VIEW_KINDS:
        for selected, colour in ((False, theme.text_primary), (True, theme.selection)):
            fn = os.path.join(ICON_PATH, view_icon_filename(kind, selected))
            render_icon(kind, wx.Colour(colour), fn)
    del app
    return 0


if __name__ == "__main__":
    sys.exit(main())
