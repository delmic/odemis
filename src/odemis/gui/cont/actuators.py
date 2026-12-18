# -*- coding: utf-8 -*-
'''
Created on 6 Sep 2013

@author: Éric Piel

Copyright © 2013 Éric Piel, Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License version 2 as published by the Free Software Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with Odemis. If not, see http://www.gnu.org/licenses/.
'''

import threading
from concurrent.futures import CancelledError, Future
from functools import partial
from typing import Dict, Tuple, Optional

from odemis import model
from odemis.gui.util.widgets import VigilantAttributeConnector
from odemis.gui.comp.combo import ComboBox
import logging
import wx
from odemis.gui.util import call_in_wx_main


# Known good key bindings
# WXK -> (args for tab_data_model.step())
KB_SECOM = {
    wx.WXK_LEFT: ("stage", "x", -1),
    wx.WXK_RIGHT: ("stage", "x", 1),
    wx.WXK_DOWN: ("stage", "y", -1),
    wx.WXK_UP: ("stage", "y", 1),
    wx.WXK_PAGEDOWN: ("focus", "z", -1),
    wx.WXK_PAGEUP: ("focus", "z", 1),
    wx.WXK_NUMPAD_HOME: ("aligner", "b", -1),
    wx.WXK_NUMPAD_PAGEDOWN: ("aligner", "b", 1),
    wx.WXK_NUMPAD_END: ("aligner", "a", -1),
    wx.WXK_NUMPAD_PAGEUP: ("aligner", "a", 1),
    # same but with NumLock
    wx.WXK_NUMPAD7: ("aligner", "b", -1),
    wx.WXK_NUMPAD3: ("aligner", "b", 1),
    wx.WXK_NUMPAD1: ("aligner", "a", -1),
    wx.WXK_NUMPAD9: ("aligner", "a", 1),
    # For SECOMv2 (aligner has X/Y)
    wx.WXK_NUMPAD_LEFT: ("aligner", "x", -1),
    wx.WXK_NUMPAD_RIGHT: ("aligner", "x", 1),
    wx.WXK_NUMPAD_DOWN: ("aligner", "y", -1),
    wx.WXK_NUMPAD_UP: ("aligner", "y", 1),
    # same but with NumLock
    wx.WXK_NUMPAD4: ("aligner", "x", -1),
    wx.WXK_NUMPAD6: ("aligner", "x", 1),
    wx.WXK_NUMPAD2: ("aligner", "y", -1),
    wx.WXK_NUMPAD8: ("aligner", "y", 1),
}

KB_SPARC = {
    wx.WXK_LEFT: ("mirror", "x", -1),  # so that image goes in same direction
    wx.WXK_RIGHT: ("mirror", "x", 1),
    wx.WXK_DOWN: ("mirror", "y", 1),
    wx.WXK_UP: ("mirror", "y", -1),
    wx.WXK_NUMPAD_LEFT: ("mirror", "rz", -1),
    wx.WXK_NUMPAD_RIGHT: ("mirror", "rz", 1),
    wx.WXK_NUMPAD_DOWN: ("mirror", "ry", 1),
    wx.WXK_NUMPAD_UP: ("mirror", "ry", -1),
    # same but with NumLock
    wx.WXK_NUMPAD4: ("mirror", "rz", -1),
    wx.WXK_NUMPAD6: ("mirror", "rz", 1),
    wx.WXK_NUMPAD2: ("mirror", "ry", 1),
    wx.WXK_NUMPAD8: ("mirror", "ry", -1),
}

KB_SPARC2 = {
    wx.WXK_LEFT: ("mirror_xy", "x", -1),
    wx.WXK_RIGHT: ("mirror_xy", "x", 1),
    wx.WXK_DOWN: ("mirror_xy", "y", 1),
    wx.WXK_UP: ("mirror_xy", "y", -1),
    wx.WXK_NUMPAD_LEFT: ("lens_mover", "x", -1),
    wx.WXK_NUMPAD_RIGHT: ("lens_mover", "x", 1),
    # same but with NumLock
    wx.WXK_NUMPAD4: ("lens_mover", "x", -1),
    wx.WXK_NUMPAD6: ("lens_mover", "x", 1),
    wx.WXK_PAGEDOWN: ("spectrograph", "focus", -1),
    wx.WXK_PAGEUP: ("spectrograph", "focus", 1),
}

KEY_BINDINGS = {
    "secom": KB_SECOM,
    "sparc": KB_SPARC,
    "sparc2": KB_SPARC2,
}


class ActuatorController(object):
    """ This controller manages the buttons to manually move the actuators.
    """

    def __init__(
            self, tab_data, tab_panel, tab_prefix, slider_ss_map: Optional[Dict[str, str]] = None,
            btn_actuator_map: Optional[Dict[str, Tuple[str, str, int]]] = None,
        ):
        """ Binds the step and axis buttons to their appropriate
        Vigilant Attributes in the model.ActuatorGUIData. It only connects the
        buttons which exists with the actuators which exists.

        tab_data (ActuatorGUIData): the data model of the tab
        tab_panel: (wx.Frame): the main frame of the GUI
        tab_prefix (string): common prefix of the names of the buttons
        slider_ss_map: Optional mapping of slider name to step size name.
            Overrides the default slider and step size VA binding if provided.
            e.g. {"slider_stage": "mirror_z"} to bind the stage slider to the mirror_z step size.
        btn_actuator_map: Optional mapping of button name to actuator (name, axis, factor).
            Overrides the default button and actuator's axis binding if provided.
            e.g. {"btn_p_mirror_xy_x": ("mirror", "x", 1)} to bind the mirror_xy x+ button to the
            mirror x+ axis.
        """
        self._tab_data_model = tab_data
        self._tab_panel = tab_panel
        # Check which widgets and VAs exist. Bind the matching ones.

        # Bind size steps (= sliders)
        self._va_connectors = []
        # Build default slider -> stepsize name map, then apply overrides
        slider_map = {tab_prefix + "slider_" + ssn: ssn for ssn in tab_data.stepsizes}
        if slider_ss_map:
            slider_map.update(slider_ss_map)

        for slider_name, ssn in slider_map.items():
            if ssn not in tab_data.stepsizes:
                continue
            try:
                slider = getattr(tab_panel, slider_name)
            except AttributeError:
                logging.debug("%s not found in panel %s", slider_name, tab_panel.GetName())
                continue
            ss = tab_data.stepsizes[ssn]
            slider.SetRange(*ss.range)
            vac = VigilantAttributeConnector(ss, slider, events=wx.EVT_SLIDER)
            self._va_connectors.append(vac)

        if not self._va_connectors:
            logging.warning("No slider found for tab %s", tab_prefix)

        # Bind buttons
        self._btns = []
        btn_map = {}
        # Build default button -> (actuator, axis, factor) map, then apply overrides
        for actuator, axis in tab_data.axes:
            for suffix, factor in [("m", -1), ("p", 1)]:
                # something like "lens_align_btn_p_mirror_rz"
                btn_name = "%sbtn_%s_%s_%s" % (tab_prefix, suffix, actuator, axis)
                btn_map[btn_name] = (actuator, axis, factor)
        if btn_actuator_map:
            btn_map.update(btn_actuator_map)

        for btn_name, (actuator, axis, factor) in btn_map.items():
            if getattr(tab_data.main, actuator, None) is None:
                continue
            try:
                btn = getattr(tab_panel, btn_name)
            except AttributeError:
                logging.debug(
                    "%s not found for %s axis in panel %s",
                    btn_name,
                    (actuator, axis),
                    tab_panel.GetName()
                )
                continue

            def btn_action(evt, tab_data=tab_data, actuator=actuator, axis=axis, factor=factor):
                # Button events don't contain key state, so check ourselves
                if wx.GetKeyState(wx.WXK_SHIFT):
                    factor /= 10
                tab_data.step(actuator, axis, factor)

            btn.Bind(wx.EVT_BUTTON, btn_action)
            self._btns.append(btn)

        # On SECOM, show the right aligner panel (X/Y or A/B)
        if ("aligner", "x") in tab_data.axes:
            tab_panel.pnl_xy_align.Show()
        if ("aligner", "a") in tab_data.axes:
            tab_panel.pnl_ab_align.Show()

        # On SPARC, show the mirror control only if present
        if hasattr(tab_panel, 'pnl_mirror'):
            show_mirror = any(an in ("mirror", "mirror_xy") for an, a in tab_data.axes)
            tab_panel.pnl_mirror.Show(show_mirror)

        # On SPARC, show the Yaw/Pitch only if present
        if hasattr(tab_panel, 'pnl_sparc_rot'):
            showrot = (("mirror", "ry") in tab_data.axes or
                       ("mirror", "rz") in tab_data.axes)
            tab_panel.pnl_sparc_rot.Show(showrot)

        # On SPARCv2, that the tab controller which decides what is shown and when

        tab_data.main.is_acquiring.subscribe(self._on_acquisition)

    @call_in_wx_main
    def _on_acquisition(self, acquiring):
        self._enable_buttons(not acquiring)

    def _enable_buttons(self, enable=True):
        for b in self._btns:
            b.Enable(enable)

    def bind_keyboard(self, tab_frame):
        """
        Bind the keyboard keys to the actuator axes
        """
        role = self._tab_data_model.main.role
        try:
            self.key_bindings = KEY_BINDINGS[role]
        except KeyError:
            logging.warning("No known key binding for microscope %s", role)
            return
        # Remove keys for axes not available
        for key, (actuator, axis, _) in list(self.key_bindings.items()):
            if not (actuator, axis) in self._tab_data_model.axes:
                del self.key_bindings[key]

        # Keybinding is difficult:
        # evt_key_* and evt_char are not passed to their parents, even if
        # skipped. Only evt_char_hook is propagated, the problem is that it's
        # not what the children bind to, so we always get it, even if the child
        # handles the key events.
        # http://article.gmane.org/gmane.comp.python.wxpython/50485
        # http://wxpython.org/Phoenix/docs/html/KeyEvent.html
        tab_frame.Bind(wx.EVT_CHAR_HOOK, self._on_key)


    def _on_key(self, event):
        key = event.GetKeyCode()
        if key in self.key_bindings:
            # check the focus is not on some children that'll handle the key
            focusedWin = wx.Window.FindFocus()
            # TODO: need to check for more widget types?
            if not isinstance(focusedWin, (wx.TextCtrl, ComboBox)):
                if self._tab_data_model.main.is_acquiring.value:
                    logging.debug("Skipping key event due to acquisition in progress")
                else:
                    actuator, axis, size = self.key_bindings[key]
                    if event.ShiftDown():
                        size /= 10
                    self._tab_data_model.step(actuator, axis, size)
                    return # keep it for ourselves

        # everything else we don't process
        event.Skip()


class EBeamFocusFollowStageController:
    """
    Keeps the e-beam in focus when the stage moves along Z, by moving the e-beam focus
    by the stage Z shift multiplied by a factor, as long as the "follow" VA is True.
    With the default factor of 1, the stage Z is expected to increase away from the pole-piece,
    so that the working distance changes by the same amount. Use -1 if the stage Z increases
    towards the pole-piece.
    If a focus move fails, the e-beam focus stops following the stage (and the "follow" VA
    is set to False), as the focus is not anymore in sync with the stage. The focus moves still
    pending are cancelled, so that they don't move the focus after the failure (e.g. while the
    user refocuses).
    """

    def __init__(
        self,
        stage: model.Actuator,
        ebeam_focus: model.Actuator,
        follow: model.BooleanVA,
        factor: float = 1.0,
    ) -> None:
        """
        :param stage: The sample stage, with a z axis.
        :param ebeam_focus: The e-beam focus, with a z axis (the working distance).
        :param follow: When True, the e-beam focus follows the stage Z moves.
        :param factor: The e-beam focus shift for a stage Z shift of 1 m. Typically 1 or -1,
        depending on the direction of the stage Z axis compared to the working distance.
        :raises ValueError: If the factor is 0.
        """
        if factor == 0:
            raise ValueError("factor must not be 0")
        self._factor = factor
        self._stage = stage
        self._ebeam_focus = ebeam_focus
        self._follow = follow
        # Protects _following, _last_stage_z, _link_id and _pending_moves
        self._lock = threading.Lock()
        self._following = False  # True when the e-beam focus follows the stage Z
        self._last_stage_z = None  # last stage Z position seen while the e-beam focus follows the stage
        self._link_id = 0  # incremented at each link, to ignore failures of the moves of a previous link
        self._pending_moves = set()  # Futures of the focus moves not yet finished
        # Always subscribed, and _on_stage_pos() ignores the updates when not following. Subscribing
        # only while following would require to (un)subscribe with the lock held, which can deadlock:
        # a proxy VA subscribe() waits for its notification thread, which might be waiting for the
        # lock in _on_stage_pos().
        self._stage.position.subscribe(self._on_stage_pos)
        follow.subscribe(self._on_follow, init=True)

    def _on_follow(self, _: bool) -> None:
        """
        Start or stop following the stage Z moves with the e-beam focus, according to the "follow" VA.
        The current value of the VA is used (instead of the value passed), as the VA can be set from
        different threads, so the notifications might arrive in a different order than the changes.
        If the stage position cannot be read, the link is not established, and the VA is reset to False,
        so that the user can try again later.
        """
        link_failed = False
        with self._lock:
            if self._follow.value:
                if not self._following:
                    try:
                        stage_z = self._stage.position.value["z"]
                    except Exception:
                        logging.exception("Failed to read the stage Z position, cannot link the e-beam focus")
                        link_failed = True
                    else:
                        self._last_stage_z = stage_z
                        self._following = True
                        self._link_id += 1
                        logging.debug("E-beam focus linked to stage Z at %s m", stage_z)
            else:
                self._stop_following()

        if link_failed:
            # Outside of the lock, as it calls _on_follow() again
            self._follow.value = False

    def _stop_following(self) -> None:
        """
        Stop following the stage Z moves. Must be called with the lock held.
        """
        if self._following:
            self._following = False
            self._last_stage_z = None
            logging.debug("E-beam focus unlinked from stage Z")

    def _on_stage_pos(self, _: Dict[str, float]) -> None:
        """
        Called when the stage position changes. If the e-beam focus follows the stage,
        moves the e-beam focus by the stage Z shift multiplied by the factor.
        The notified position is only used as a trigger: the current stage position is read instead,
        as the notification might be older than the position read when linking (e.g. it was already
        queued when the user linked). Using it would move the e-beam focus for a stage move which
        happened before linking.
        """
        with self._lock:
            if not self._following:
                return
            link_id = self._link_id
            try:
                stage_z = self._stage.position.value["z"]
            except Exception:
                logging.exception("Failed to read the stage Z position, cannot move the e-beam focus")
                f = None
            else:
                stage_shift = stage_z - self._last_stage_z
                if stage_shift == 0:
                    return
                shift = stage_shift * self._factor
                self._last_stage_z = stage_z
                try:
                    f = self._ebeam_focus.moveRel({"z": shift})
                    self._pending_moves.add(f)
                    logging.debug("Moving e-beam focus by %s m to follow the stage Z", shift)
                except Exception:
                    logging.exception("Failed to move the e-beam focus by %s m to follow the stage Z", shift)
                    f = None

        if f is None:
            self._on_focus_move_failed(link_id)
        else:
            # Outside of the lock, as the callback is called immediately if the move is already over
            f.add_done_callback(partial(self._on_focus_move_done, shift=shift, link_id=link_id))

    def _on_focus_move_done(self, f: Future, shift: float, link_id: int) -> None:
        """
        Called when a focus move, following the stage, is over. Stops following the stage if it failed.

        :param f: The future of the focus move.
        :param shift: The shift requested to the e-beam focus.
        :param link_id: The link during which the move was requested.
        """
        with self._lock:
            self._pending_moves.discard(f)

        try:
            f.result()
        except CancelledError:
            # Typically, cancelled by _on_focus_move_failed(), after another move failed
            logging.debug("E-beam focus move by %s m to follow the stage Z was cancelled", shift)
        except Exception:
            logging.exception("Failed to move the e-beam focus by %s m to follow the stage Z", shift)
        else:
            return
        self._on_focus_move_failed(link_id)

    def _on_focus_move_failed(self, link_id: int) -> None:
        """
        Stop following the stage, as the e-beam focus is not anymore in sync with the stage Z.
        It's not safe to retry the move, as it might have partially happened. Instead, the user
        has to refocus, and link again. The pending focus moves are cancelled, so that they don't
        move the focus after the failure. A move already running cannot be cancelled, but as the
        focus has to be adjusted by the user anyway, it's fine.

        :param link_id: The link during which the failed move was requested. If the link was
        stopped since then (by the user, or due to another failure), nothing is done, so that a
        late failure doesn't stop a new link.
        """
        with self._lock:
            if not self._following or link_id != self._link_id:
                logging.debug("E-beam focus move failure of a previous link, ignored")
                return
            self._stop_following()
            to_cancel = list(self._pending_moves)

        logging.error("E-beam focus not following the stage Z anymore, refocus and link again")
        # Outside of the lock, as cancelling calls _on_focus_move_done() immediately
        for f in to_cancel:
            f.cancel()
        # Outside of the lock, as it calls _on_follow(), and updates the GUI
        self._follow.value = False
