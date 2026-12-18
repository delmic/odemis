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

Widgets to switch between a single view and multiple views, and to pick the view to display:
* MenuToggleButton: toggle button which opens a menu on long press or right-click
* ViewMenuPopup: list of the available views, each represented by an icon and its name
"""

import logging
import math
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Sequence, Tuple

import wx

from odemis.gui.comp.buttons import ImageToggleButton
from odemis.gui.layout import theme

# Time (in ms) the button must be held down to open the menu instead of toggling
LONG_PRESS_DELAY = 400

# Types of view, used to select the icon representing the data displayed
VIEW_KIND_ALL = "all"
VIEW_KIND_SEM = "sem"
VIEW_KIND_AR = "ar"
VIEW_KIND_SPECTRUM = "spectrum"
VIEW_KIND_TEMPORAL_SPECTRUM = "temporal-spectrum"
VIEW_KIND_AR_SPECTRUM = "ar-spectrum"
VIEW_KIND_CHRONOGRAPH = "chronograph"


class MenuToggleButton(ImageToggleButton):
    """
    Toggle button which, in addition to the standard click, can open a menu.
    The menu is opened by holding the button down (long press) or by a right-click.
    After a long press, the mouse button can be kept down, moved over an entry of
    the menu, and released to select that entry.
    A small triangle in the bottom-right corner indicates that a menu is available.
    The menu is only available when .menu_handler is set. Otherwise, it behaves as
    a standard ImageToggleButton.
    """

    def __init__(self, *args, **kwargs) -> None:
        """
        Accepts the same arguments as ImageToggleButton.
        """
        super().__init__(*args, **kwargs)
        # Called when the menu should be shown. It may return the pop-up window it
        # opened, so that a drag-and-release from the button can select an entry.
        self.menu_handler: Optional[Callable[[], Optional["ViewMenuPopup"]]] = None
        self._menu_popup: Optional[ViewMenuPopup] = None
        self._long_press_timer: Optional[wx.CallLater] = None
        # True when the current press opened the menu (so the release must not toggle)
        self._long_press_triggered = False
        self.Bind(wx.EVT_RIGHT_DOWN, self._on_right_down)

    def _cancel_long_press(self) -> None:
        """
        Stop the timer detecting a long press, if it is running.
        """
        if self._long_press_timer is not None:
            self._long_press_timer.Stop()
            self._long_press_timer = None

    def _get_open_popup(self) -> Optional["ViewMenuPopup"]:
        """
        :returns: the menu pop-up opened by this button, if it is still displayed.
        """
        popup = self._menu_popup
        if popup is None:
            return None
        try:
            if popup.IsShown():
                return popup
        except RuntimeError:  # wrapped C++ object already deleted
            pass
        self._menu_popup = None
        return None

    def OnLeftDown(self, event: wx.MouseEvent) -> None:
        """
        Start the press, and the timer to detect a long press.
        :param event: the mouse event
        """
        self._long_press_triggered = False
        super().OnLeftDown(event)
        if self.menu_handler and self.IsEnabled() and self.HasCapture():
            self._cancel_long_press()
            self._long_press_timer = wx.CallLater(LONG_PRESS_DELAY, self._on_long_press)

    def OnLeftUp(self, event: wx.MouseEvent) -> None:
        """
        End the press: toggle if it was a short click. If the menu was opened by a
        long press, and the mouse is released over one of its entries, select it.
        :param event: the mouse event
        """
        self._cancel_long_press()
        if self._long_press_triggered:
            # The menu was opened => do not toggle
            self._long_press_triggered = False
            # Normally, the pop-up receives the release itself, but depending on the
            # platform, it may be delivered to the button (which received the press).
            popup = self._get_open_popup()
            if popup:
                popup.select_at_screen_pos(self.ClientToScreen(event.GetPosition()))
            return
        super().OnLeftUp(event)

    def OnMotion(self, event: wx.MouseEvent) -> None:
        """
        While dragging after a long press, highlight the entry of the menu under the mouse.
        :param event: the mouse event
        """
        if self._long_press_triggered and event.LeftIsDown():
            popup = self._get_open_popup()
            if popup:
                popup.hover_at_screen_pos(self.ClientToScreen(event.GetPosition()))
            return
        super().OnMotion(event)

    def _on_long_press(self) -> None:
        """
        Called when the button has been held down long enough: open the menu.
        """
        self._long_press_timer = None
        if not self.HasCapture():
            return  # Already released, or the press was cancelled
        # Cancel the click: restore the state from before the press
        self.ReleaseMouse()
        self.up = self.saveUp
        self.Refresh()
        self._long_press_triggered = True
        self._show_menu()

    def _on_right_down(self, event: wx.MouseEvent) -> None:
        """
        Open the menu on right-click.
        :param event: the mouse event
        """
        if self.menu_handler and self.IsEnabled():
            self._show_menu()
        else:
            event.Skip()

    def _show_menu(self) -> None:
        """
        Call the menu handler, and remember the pop-up it opened (if any).
        """
        try:
            self._menu_popup = self.menu_handler()
        except Exception:
            self._menu_popup = None
            logging.exception("Failed to show the menu of button %s", self.GetName())

    def _on_capture_lost(self, evt: wx.MouseCaptureLostEvent) -> None:
        """
        Cancel the long press detection when the mouse capture is lost.
        :param evt: the capture lost event
        """
        self._cancel_long_press()
        super()._on_capture_lost(evt)

    def Enable(self, enable: bool = True) -> bool:
        """
        Enable or disable the button. When disabled, a pending long press is cancelled.
        :param enable: True to enable, False to disable
        :returns: True if the state changed
        """
        if not enable:
            self._cancel_long_press()
        return super().Enable(enable)

    def DrawLabel(self, dc: wx.DC, width: int, height: int, dx: int = 0, dy: int = 0) -> None:
        """
        Draw the button content, plus a small triangle if a menu is available.
        :param dc: the device context to draw on
        :param width: width of the button
        :param height: height of the button
        :param dx: horizontal shift of the content (when pressed)
        :param dy: vertical shift of the content (when pressed)
        """
        super().DrawLabel(dc, width, height, dx, dy)
        if self.menu_handler is None:
            return

        # Small triangle in the bottom-right corner, to indicate a menu is available
        s = 3
        colour = theme.text_primary if self.IsEnabled() else theme.text_disabled
        dc.SetPen(wx.Pen(colour))
        dc.SetBrush(wx.Brush(colour))
        dc.DrawPolygon([
            wx.Point(width - 1, height - 1 - s),
            wx.Point(width - 1, height - 1),
            wx.Point(width - 1 - s, height - 1),
        ])


@dataclass
class ViewMenuItem:
    """
    One entry of the ViewMenuPopup.
    """
    key: Any  # Value passed to the selection callback
    label: str
    kind: str  # VIEW_KIND_*: defines the icon
    checked: bool = False  # Currently displayed
    live: bool = False  # One of its streams is currently playing (green dot)


class ViewMenuPopup(wx.PopupTransientWindow):
    """
    Pop-up listing views as rows of: icon + name (+ a dot if a stream is playing).
    The row(s) currently displayed are highlighted. Clicking on a row calls the
    callback with the key of the item and closes the pop-up.
    """

    ROW_HEIGHT = 32
    ICON_SIZE = 20
    PADDING = 8
    MIN_WIDTH = 180

    def __init__(self, parent: wx.Window, items: Sequence[ViewMenuItem],
                 on_select: Callable[[Any], None]) -> None:
        """
        :param parent: window which opens the pop-up (typically the button)
        :param items: the entries to show, from top to bottom
        :param on_select: called with the key of the selected item
        """
        super().__init__(parent, flags=wx.BORDER_SIMPLE)
        self._items = list(items)
        self._on_select = on_select
        self._hover_idx: Optional[int] = None
        self._selected = False  # To ensure the selection is done only once

        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.SetBackgroundColour(theme.legend_background)
        self.SetFont(parent.GetFont())

        self.SetClientSize(self._compute_size())

        self.Bind(wx.EVT_PAINT, self._on_paint)
        self.Bind(wx.EVT_MOTION, self._on_motion)
        self.Bind(wx.EVT_LEAVE_WINDOW, self._on_leave)
        self.Bind(wx.EVT_LEFT_UP, self._on_left_up)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_char)

    def _compute_size(self) -> wx.Size:
        """
        :returns: the client size needed to display all the items
        """
        dc = wx.ClientDC(self)
        dc.SetFont(self.GetFont())
        text_width = max((dc.GetTextExtent(it.label)[0] for it in self._items), default=0)
        # | mark | pad | icon | pad | text | pad | live dot | pad |
        width = 3 + self.PADDING + self.ICON_SIZE + self.PADDING + text_width + 3 * self.PADDING
        width = max(self.MIN_WIDTH, width)
        return wx.Size(width, self.ROW_HEIGHT * len(self._items))

    def show_next_to(self, btn: wx.Window) -> None:
        """
        Display the pop-up on the right of the given window, aligned to its top.
        :param btn: the window next to which to display the pop-up
        """
        self.Position(btn.ClientToScreen((0, 0)), (btn.Size.width + 2, 0))
        self.Popup()

    def _index_at(self, pos: Tuple[int, int]) -> Optional[int]:
        """
        :param pos: position in client coordinates
        :returns: the index of the item at the position, or None if there is none
        """
        idx = pos[1] // self.ROW_HEIGHT
        if 0 <= pos[0] < self.ClientSize.width and 0 <= idx < len(self._items):
            return idx
        return None

    def _set_hover(self, idx: Optional[int]) -> None:
        """
        :param idx: index of the item to highlight, or None to highlight none
        """
        if idx != self._hover_idx:
            self._hover_idx = idx
            self.Refresh()

    def _select(self, idx: int) -> None:
        """
        Close the pop-up and report the selected item (only once).
        :param idx: index of the selected item
        """
        if self._selected:
            return
        self._selected = True
        key = self._items[idx].key
        self.Dismiss()
        # Call after closing, so that a slow callback doesn't leave the pop-up hanging
        wx.CallAfter(self._on_select, key)

    def hover_at_screen_pos(self, pos: Tuple[int, int]) -> None:
        """
        Highlight the item at the given position (used when the mouse events are
        received by another window, such as when dragging from the button).
        :param pos: position in screen coordinates
        """
        self._set_hover(self._index_at(self.ScreenToClient(wx.Point(*pos))))

    def select_at_screen_pos(self, pos: Tuple[int, int]) -> bool:
        """
        Select the item at the given position, if any (used when the mouse events
        are received by another window, such as when dragging from the button).
        :param pos: position in screen coordinates
        :returns: True if an item was selected
        """
        idx = self._index_at(self.ScreenToClient(wx.Point(*pos)))
        if idx is None:
            return False
        self._select(idx)
        return True

    def _on_motion(self, evt: wx.MouseEvent) -> None:
        """
        Highlight the item under the mouse.
        :param evt: the mouse event
        """
        self._set_hover(self._index_at(evt.GetPosition()))
        evt.Skip()

    def _on_leave(self, evt: wx.MouseEvent) -> None:
        """
        Remove the highlight when the mouse leaves the pop-up.
        :param evt: the mouse event
        """
        self._set_hover(None)
        evt.Skip()

    def _on_left_up(self, evt: wx.MouseEvent) -> None:
        """
        Select the item under the mouse.
        :param evt: the mouse event
        """
        idx = self._index_at(evt.GetPosition())
        if idx is None:
            evt.Skip()
            return
        self._select(idx)

    def _on_char(self, evt: wx.KeyEvent) -> None:
        """
        Close the pop-up when Escape is pressed.
        :param evt: the key event
        """
        if evt.GetKeyCode() == wx.WXK_ESCAPE:
            self.Dismiss()
        else:
            evt.Skip()

    def _on_paint(self, _: wx.PaintEvent) -> None:
        """
        Draw all the items.
        """
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.GetBackgroundColour()))
        dc.Clear()
        gc = wx.GraphicsContext.Create(dc)

        width = self.ClientSize.width
        for i, it in enumerate(self._items):
            y = i * self.ROW_HEIGHT

            # Background: highlighted when hovered
            if i == self._hover_idx:
                gc.SetPen(wx.TRANSPARENT_PEN)
                gc.SetBrush(wx.Brush(theme.panel_background))
                gc.DrawRectangle(0, y, width, self.ROW_HEIGHT)

            # Currently displayed: coloured bar on the left
            fg = theme.text_primary
            if it.checked:
                fg = theme.selection
                gc.SetPen(wx.TRANSPARENT_PEN)
                gc.SetBrush(wx.Brush(theme.selection))
                gc.DrawRectangle(0, y + 4, 3, self.ROW_HEIGHT - 8)

            x = 3 + self.PADDING
            icon_y = y + (self.ROW_HEIGHT - self.ICON_SIZE) / 2
            draw_view_icon(gc, it.kind, x, icon_y, self.ICON_SIZE, wx.Colour(fg))

            x += self.ICON_SIZE + self.PADDING
            gc.SetFont(self.GetFont(), wx.Colour(fg))
            _, th = gc.GetTextExtent(it.label)
            gc.DrawText(it.label, x, y + (self.ROW_HEIGHT - th) / 2)

            if it.live:
                r = 3
                gc.SetPen(wx.TRANSPARENT_PEN)
                gc.SetBrush(wx.Brush(theme.categorical_green))
                gc.DrawEllipse(width - self.PADDING - 2 * r, y + self.ROW_HEIGHT / 2 - r, 2 * r, 2 * r)

            # Separator between "All" and the individual views
            if it.kind == VIEW_KIND_ALL and i + 1 < len(self._items):
                gc.SetPen(wx.Pen(theme.panel_background))
                gc.StrokeLine(self.PADDING, y + self.ROW_HEIGHT - 0.5,
                              width - self.PADDING, y + self.ROW_HEIGHT - 0.5)


def draw_view_icon(gc: wx.GraphicsContext, kind: str, x: float, y: float, size: float,
                   colour: wx.Colour) -> None:
    """
    Draw a generic icon representing the type of data shown in a view.
    :param gc: the context to draw onto
    :param kind: VIEW_KIND_*
    :param x: left position of the icon
    :param y: top position of the icon
    :param size: width and height of the icon
    :param colour: colour of the lines
    """
    gc.PushState()
    gc.Translate(x, y)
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
        # Unknown: plain frame
        gc.DrawRectangle(1, 1, s - 2, s - 2)

    gc.PopState()
