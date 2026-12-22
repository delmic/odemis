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

import copy
import threading
from concurrent.futures import CancelledError, Future
from typing import Any, Callable, Dict, Optional, Set, Tuple

from odemis import model
from odemis.model import CancellableFuture, CancellableThreadPoolExecutor, isasync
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


class EBeamFocusLinkedStage(model.Actuator):
    """
    Stage wrapper, used by the GUI in place of the stage, which keeps the e-beam in focus when the
    stage is moved along Z by the GUI, as long as the "linked" VA is True.

    For each move involving the Z axis, the stage and e-beam focus positions are read just before
    the move. Once the stage move is over (successfully or not), the actual stage Z shift is
    measured, and the e-beam focus is moved to the absolute position: initial focus + shift * factor.
    Using the actual shift (instead of the requested one) keeps the focus correct even if the move
    was cancelled, failed, or clipped by the hardware.

    As only the moves requested via this wrapper are followed, moving the stage from another
    software (eg, the SEM user interface) doesn't affect the e-beam focus, and if that software
    also links the focus to the stage Z, the focus is not moved twice.

    All the requests (moves and referencing) are executed one at a time, in order, so that the
    position read before a move is not changed by a previous move still running.

    If the focus move fails, the "linked" VA is set to False, as the focus is not anymore in sync
    with the stage, and the move request fails. The user has to refocus and link again.
    """

    def __init__(
        self,
        stage: model.Actuator,
        ebeam_focus: model.Actuator,
        linked: model.BooleanVA,
        factor: float = 1.0,
    ) -> None:
        """
        :param stage: The sample stage to wrap, with a z axis.
        :param ebeam_focus: The e-beam focus, with a z axis (the working distance).
        :param linked: When True, the e-beam focus follows the stage Z moves.
        :param factor: The e-beam focus shift for a stage Z shift of 1 m. Typically 1 or -1,
        depending on the direction of the stage Z axis compared to the working distance. With 1,
        the stage Z is expected to increase away from the pole-piece.
        :raises ValueError: If the factor is 0, or the stage has no z axis.
        """
        if factor == 0:
            raise ValueError("factor must not be 0")
        if "z" not in stage.axes:
            raise ValueError("Stage %s has no z axis" % (stage.name,))
        if "z" not in ebeam_focus.axes:
            raise ValueError("E-beam focus %s has no z axis" % (ebeam_focus.name,))

        self._stage = stage
        self._ebeam_focus = ebeam_focus
        self._linked = linked
        self._factor = factor

        axes = {}
        for an, ax in stage.axes.items():
            axes[an] = copy.deepcopy(ax)
            axes[an].canUpdate = False  # moves are queued, not replaced

        # Same name and role as the stage, so that it can be used everywhere in place of the stage
        model.Actuator.__init__(self, stage.name, stage.role, axes=axes, dependencies={"under": stage})

        # Takes care of executing the requests asynchronously, one at a time
        self._executor = CancellableThreadPoolExecutor(max_workers=1)

        # Duplicate the VAs, which are identical (position, speed, referenced, affects, state...),
        # but keep the component hierarchy of the wrapper.
        for vaname, va in model.getVAs(stage).items():
            if vaname not in ("dependencies", "children"):
                setattr(self, vaname, va)

    # The metadata is the one of the stage
    def getMetadata(self) -> Dict[str, Any]:
        return self._stage.getMetadata()

    def updateMetadata(self, md: Dict[str, Any]) -> None:
        self._stage.updateMetadata(md)

    def terminate(self) -> None:
        """
        Stop the requests in progress. The stage itself is not terminated, as it's not owned.
        """
        if self._executor:
            self.stop()
            self._executor.shutdown()
            self._executor = None
        super().terminate()

    @isasync
    def moveRel(self, shift: Dict[str, float], **kwargs) -> Future:
        """
        :param shift: The relative shift to be made, per axis
        :param **kwargs: passed to the stage moveRel()
        """
        if not shift:
            return model.InstantaneousFuture()
        self._checkMoveRel(shift)
        f = self._create_future()
        return self._executor.submitf(f, self._do_move, f, self._stage.moveRel, shift, kwargs)

    @isasync
    def moveAbs(self, pos: Dict[str, float], **kwargs) -> Future:
        """
        :param pos: The absolute position to move to, per axis
        :param **kwargs: passed to the stage moveAbs()
        """
        if not pos:
            return model.InstantaneousFuture()
        self._checkMoveAbs(pos)
        f = self._create_future()
        return self._executor.submitf(f, self._do_move, f, self._stage.moveAbs, pos, kwargs)

    @isasync
    def reference(self, axes: Set[str]) -> Future:
        """
        Reference the stage axes, after the previous requests are over. The e-beam focus is not
        moved, as referencing typically moves the stage far away (and the position afterwards
        cannot be compared to the position before).
        :param axes: The axes to reference
        """
        if not axes:
            return model.InstantaneousFuture()
        self._checkReference(axes)
        f = self._create_future()
        return self._executor.submitf(f, self._run_stage_request, f, self._stage.reference, axes, {})

    def stop(self, axes: Optional[Set[str]] = None) -> None:
        """
        Cancel all the pending requests, and stop the stage.
        """
        if self._executor:
            self._executor.cancel()
        self._stage.stop(axes)

    def _create_future(self) -> CancellableFuture:
        """
        :return: a future able to cancel the stage request it's running
        """
        f = CancellableFuture()
        f._moving_lock = threading.Lock()  # taken while starting/cancelling the stage request
        f._must_stop = threading.Event()  # set when cancellation is requested
        f._running_subf = None
        f.task_canceller = self._cancel_request
        return f

    def _cancel_request(self, future: CancellableFuture) -> bool:
        """
        Cancel the stage request of the given future. If the e-beam focus is being moved, it's
        not cancelled, so that the focus stays in sync with the actual stage position.
        :param future: the future of the request to cancel
        :return: True, as the request will stop at the latest after the focus move
        """
        # Set before taking the lock, so that a stage request about to start sees it
        future._must_stop.set()
        with future._moving_lock:
            if future._running_subf is not None:
                future._running_subf.cancel()
        return True

    def _run_stage_request(self, future: CancellableFuture, func: Callable[..., Future],
                           arg: Any, kwargs: Dict[str, Any]) -> None:
        """
        Start a request on the stage, and wait for it to be over.
        :param future: the future of the request
        :param func: the stage method starting the request
        :param arg: the argument of func
        :param kwargs: the keyword arguments of func
        :raises CancelledError: if the request was cancelled
        """
        with future._moving_lock:
            if future._must_stop.is_set():
                raise CancelledError()
            future._running_subf = func(arg, **kwargs)
        future._running_subf.result()

    def _do_move(self, future: CancellableFuture, func: Callable[..., Future],
                 arg: Dict[str, float], kwargs: Dict[str, Any]) -> None:
        """
        Move the stage, and if the e-beam focus follows the stage, move the e-beam focus by the
        actual stage Z shift.
        :param future: the future of the request
        :param func: the stage method starting the move (moveRel or moveAbs)
        :param arg: the shift or position of the move
        :param kwargs: the keyword arguments of func
        :raises CancelledError: if the request was cancelled
        :raises Exception: if the stage move or the e-beam focus move failed
        """
        if "z" not in arg or not self._linked.value:
            self._run_stage_request(future, func, arg, kwargs)
            return

        # Read the positions before the move, as the reference for the actual shift. As the
        # requests are run one at a time, no other move (via this wrapper) can change them.
        stage_z_start = self._stage.position.value["z"]
        focus_z_start = self._ebeam_focus.position.value["z"]
        try:
            self._run_stage_request(future, func, arg, kwargs)
        finally:
            # Even if the stage move failed or was cancelled, it might have partially moved
            self._follow_stage_z(stage_z_start, focus_z_start)

        if future._must_stop.is_set():
            # Cancelled, but the stage move couldn't be stopped, or the cancel came during the focus
            # move => report it as cancelled (as the future already is)
            raise CancelledError()

    def _follow_stage_z(self, stage_z_start: float, focus_z_start: float) -> None:
        """
        Move the e-beam focus according to the actual stage Z shift since the start of the move.
        If the focus doesn't follow the stage anymore (eg, the user unlinked it during the move),
        nothing is done.
        :param stage_z_start: the stage Z position before the move
        :param focus_z_start: the e-beam focus position before the move
        :raises Exception: if the stage position couldn't be read, or the focus move failed.
        In such case, the "linked" VA is set to False.
        """
        if not self._linked.value:
            logging.debug("E-beam focus unlinked during the stage move, not moving it")
            return

        try:
            stage_shift = self._stage.position.value["z"] - stage_z_start
            if stage_shift == 0:
                return
            focus_z = focus_z_start + stage_shift * self._factor
            logging.debug("Moving e-beam focus to %s m to follow the stage Z shift of %s m",
                          focus_z, stage_shift)
            self._ebeam_focus.moveAbs({"z": focus_z}).result()
        except Exception:
            logging.error("Failed to move the e-beam focus to follow the stage Z, "
                          "it's not following the stage anymore: refocus and link again")
            # The GUI is updated via the VA connector
            self._linked.value = False
            raise
