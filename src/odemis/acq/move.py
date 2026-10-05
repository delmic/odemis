# -*- coding: utf-8 -*-
"""
Created on 27 July 2020

@author: Éric Piel, Bassim Lazem

Copyright © 2020 Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the
terms  of the GNU General Public License version 2 as published by the Free
Software  Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY;  without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR  PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
Odemis. If not, see http://www.gnu.org/licenses/.
"""

import copy
import functools
import logging
import math
import threading
from abc import abstractmethod
from concurrent.futures import CancelledError, Future
from concurrent.futures._base import CANCELLED, FINISHED, RUNNING
from enum import Enum
from typing import Dict, Union, Optional, Sequence, List, Tuple

import numpy
import scipy

from odemis import model, util
from odemis.util.licences import ODEMIS_ADVANCED_FLAG
from odemis.util import executeAsyncTask
from odemis.util.driver import isInRange, isNearPosition
from odemis.util.transform import get_rotation_transforms

MAX_SUBMOVE_DURATION = 90  # s

class Posture(str, Enum):
    """
    Posture represents the named state/position of the microscope stage.

    By inheriting from both str and Enum, this class behaves like Python 3.11's
    StrEnum: each member compares equal to its string value.
    """
    UNKNOWN = "UNKNOWN"
    LOADING = "LOADING"
    IMAGING = "IMAGING"
    ALIGNMENT = "ALIGNMENT"
    COATING = "COATING"
    LOADING_PATH = "LOADING PATH"
    MILLING = "MILLING"
    SEM_IMAGING = "SEM IMAGING"
    FM_IMAGING = "FM IMAGING"
    GRID_1 = "GRID 1"
    GRID_2 = "GRID 2"
    THREE_BEAMS = "THREE BEAMS"
    FIB_IMAGING = "FIB IMAGING"
    FIB_VIEW_FM = "FIB-VIEW FM"
    TRENCHING = "TRENCHING"
    SLM_IMAGING = "SLM IMAGING"

    def __str__(self) -> str:
        """Return the string value of the posture."""
        return self.value

# All the postures where an FM lens is used
FM_POSTURES = {Posture.FM_IMAGING, Posture.FIB_VIEW_FM}

RTOL_PROGRESS = 0.3
# Compensation factor for a rotational move to take the same amount of time as a linear move
ROT_DIST_SCALING_FACTOR = 0.06  # m/rad, 1° ~ 1mm
SAFETY_MARGIN_5DOF = 100e-6  # m
SAFETY_MARGIN_3DOF = 200e-6  # m

# The possible axes for linear and rotational movements
LINEAR_AXES = {'x', 'y', 'z', 'm'}
ROTATION_AXES = {'rx', 'ry', 'rz', 'rm'}

# Tolerance for the difference between the current position and the target position
# these should only be used for TFS1MeteorPostureManager _transform_from_sem_to_fm / _transform_from_fm_to_sem
ATOL_ROTATION_TRANSFORM = 0.04  # rad ~2.5 deg
ATOL_LINEAR_TRANSFORM = 5e-6  # 5 um

# roles that are affected by sample stage transformation
COMPS_AFFECTED_ROLES = ["ccd", "ccd-coincident", "e-beam", "ion-beam"]

# fib column tilts, relative to sem column
TFS_FIB_COLUMN_TILT = math.radians(52)
TESCAN_FIB_COLUMN_TILT = math.radians(55)
ZEISS_FIB_COLUMN_TILT = math.radians(54)
TESCAN_SLM_COLUMN_TILT = math.radians(155)

# These values might differ per system and would then require a configuration option per system.
# Hardcoded for now. Note that these values correspond to the milling angle, and not the actual stage tilt.
# The lower range of zero is atypical for milling, but it is so that we can achieve an orthogonal view at the trenching
# posture (the trenching angle is derived from the milling angle).
MILLING_RANGE = (math.radians(0), math.radians(30))
# For the trenching angle, on the lower end, allow for ortho view (which is basically FIB Imaging).
# On the upper end, allow for the max milling angle + 90°.
TRENCHING_RANGE = (math.radians(90), MILLING_RANGE[1] + math.radians(90))
# The absolute tolerance for non-linear axes for checking if a position corresponds to a posture.
POSTURE_ANGLE_ATOL = math.radians(1)

MIN_LENS_WD_FIB_VIEW_FM = 10e-3  # m, minimum working distance of the objective lens to allow FIB-view FM imaging

# The offset in radians to add to the SEM imaging scan rotation per posture.
# For each posture, the scan rotation of both the e-beam and the ion-beam (if present) is set
# to the reference scan rotation (read from stage-bare), plus the given offset. The offset
# compensates for a rotated stage position (e.g. the sample is imaged from the "other side").
# Both scanners always get the same rotation, as they can image the sample from the same
# stage position (SEM_IMAGING and MILLING), and must be kept in sync to stay aligned.
_SCAN_ROTATION_OFFSET = {
    Posture.SEM_IMAGING: 0,
    Posture.TRENCHING: math.pi,  # Compensate for 180° stage rotation
    Posture.MILLING: 0,
}

# For these postures, only MD_ROTATION_COR of the "ccd" component is updated (the actual
# rotation is not driven, as the camera orientation is fixed per installation).
_CAMERA_ROTATION_COR = {
    Posture.FM_IMAGING: 0,  # Installation is calibrated for FM_IMAGING, no correction needed
    Posture.FIB_VIEW_FM: math.pi,
}


# Per posture: stage-bare axes which must be moved first or last, relative to the other axes.
# The value is the direction (sign) for which the axis moves first; for the opposite direction it moves last.
# In SLM posture, a sample-stage Y move is a mix of stage-bare y and z. When z increases it must move
# before y, and when z decreases it must move after y.
_STAGE_MOVE_ORDER = {
    Posture.SLM_IMAGING: {"z": -1},
}


def filter_dict(keys: set, d: Dict[str, float]) -> Dict[str, float]:
    """
    Filter a dictionary to only keep the given keys
    :param keys: keys to keep
    :param d: complete dict
    :return: filtered dict
    """
    return {key: d[key] for key in keys if key in d}


class MicroscopePostureManager:
    def __new__(cls, microscope):
        role = microscope.role
        if role == "meteor":
            stage = model.getComponent(role='stage-bare')
            stage_md = stage.getMetadata()
            md_calib = stage_md.get(model.MD_CALIB, None)
            # Check the version in MD_CALIB, defaults to tfs_1
            stage_version = md_calib.get("version", "tfs_1") if md_calib else "tfs_1"
            if stage_version == "zeiss_1":
                return super().__new__(MeteorZeiss1PostureManager)
            elif stage_version == "tfs_1":
                return super().__new__(MeteorTFS1PostureManager)
            elif stage_version == "tfs_3":
                return super().__new__(MeteorTFS3PostureManager)
            elif stage_version == "tescan_1":
                return super().__new__(MeteorTescan1PostureManager)
            elif stage_version == "jeol_1":
                return super().__new__(MeteorJeol1PostureManager)
            else:
                raise ValueError(f"Stage version {stage_version} is not supported")
        else:
            raise ValueError(f"Microscope {role} is not supported")

    @abstractmethod
    def __init__(self, microscope):
        pass

    @abstractmethod
    def get_current_posture(self, position: Optional[Dict[str, float]] = None) -> Posture:
        """
        Determine where lies the current stage position
        :param position: the stage position in which the label needs to be found. If None, it uses the
         current position of the stage.
        :return: the current posture
        """
        pass

    def switch_posture(self, target_posture: Posture):
        """
        Provide the ability to switch to a different posture, without bumping into anything.
        :param target_posture: target posture
        :return (CancellableFuture -> None): cancellable future of the move to observe the progress, and control raising the
        ValueError exception
        """
        f = model.CancellableFuture()
        f.task_canceller = self._cancel_switch_posture
        f._task_state = RUNNING
        f._task_lock = threading.Lock()
        f._running_subf = model.InstantaneousFuture()
        # Run in separate thread
        executeAsyncTask(f, self._switch_posture, args=(f, target_posture))
        return f

    @abstractmethod
    def _switch_posture(self, future, target_posture: Posture):
        """
        Do the actual switching procedure for switch_posture
        :param future: cancellable future of the move
        :param target: target posture
        """
        pass

    def get_movement_progress(self, current_pos: Dict[str, float], start_pos: Dict[str, float],
                              end_pos: Dict[str, float]) -> Union[float, None]:
        """
        Compute the position on the path between start and end positions of a stage movement (such as Posture.LOADING to Posture.IMAGING)
        If it’s too far from the line between the start and end positions, then it’s considered out of the path.
        :param current_pos: (dict str->float) Current position of the stage
        :param start_pos: (dict str->float) A position to start the movement from
        :param end_pos: (dict str->float) A position to end the movement to
        :return: (0<=float<=1, or None) Ratio of the progress, None if it's too far away from of the path
        """
        # Get distance for current point in respect to start and end
        from_start = self._get_distance(start_pos, current_pos)
        to_end = self._get_distance(current_pos, end_pos)
        total_length = self._get_distance(start_pos, end_pos)
        if total_length == 0:  # same value
            return 1
        # Check if current position is on the line from start to end position
        # That would happen if start_to_current +  current_to_start = total_distance from start to end
        if util.almost_equal((from_start + to_end), total_length, rtol=RTOL_PROGRESS):
            return min(from_start / total_length, 1.0)  # Clip in case from_start slightly > total_length
        else:
            return None

    def _get_distance(self, start: dict, end: dict) -> float:
        """
        Calculate the difference between two 3D postures with x, y, z, m, rx, ry, rz, rm axes
        or a subset of these axes. If there are no common axes between the two passed
        postures, an error would be raised. The scaling factor of the rotation error is in meter.
        start, end (dict -> float): a 3D posture
        return (float >= 0): the difference between two 3D postures.
        """
        axes = start.keys() & end.keys()
        lin_axes = axes & LINEAR_AXES  # only the axes found on both points
        rot_axes = axes & ROTATION_AXES  # only the axes found on both points
        if not lin_axes and not rot_axes:
            raise ValueError("No common axes found between the two postures")

        lin_error = 0
        # for the linear error
        if lin_axes:
            sp = numpy.array([start[a] for a in sorted(lin_axes)])
            ep = numpy.array([end[a] for a in sorted(lin_axes)])
            lin_error = scipy.spatial.distance.euclidean(ep, sp)

        # for the rotation error: just the sum of all rotations
        rot_dist = sum(abs(util.rot_shortest_move(start[a], end[a])) for a in rot_axes)
        # Convert to a value which has the same order of magnitude as linear distances (in a microscope)
        rot_error = ROT_DIST_SCALING_FACTOR * rot_dist

        return lin_error + rot_error

    def check_stage_metadata(self, required_keys: set):
        """
        Checks the required metadata in the stage metadata.
        :param required_keys: A set of keys that must be present in on the stage metadata. The keys begin with MD_*.
        :raises ValueError: if the metadata does not have all required keys.
        """
        stage_md = self.stage.getMetadata()

        # Check for required keys
        if not required_keys.issubset(stage_md.keys()):
            missing_keys = required_keys - stage_md.keys()
            raise ValueError(f"Stage metadata is missing the following required keys: {missing_keys}.")

    def check_calib_data(self, required_keys: set):
        """
        Checks the keys in the stage metadata MD_CALIB.
        :param required_keys : A set of keys that must be present in the MD_CALIB metadata.
        :raises ValueError: if the metadata does not have all required keys.
        """
        # Check for required keys in the given metadata
        stage_md = self.stage.getMetadata()
        calibrated_md = stage_md[model.MD_CALIB]
        if not required_keys.issubset(calibrated_md.keys()):
            logging.debug(f"required {required_keys} md_calib {calibrated_md.keys()}")
            missing_keys = required_keys - calibrated_md.keys()
            raise ValueError(f"Stage metadata {model.MD_CALIB} is missing the following required keys: {missing_keys}.")

    def _cancel_switch_posture(self, future):
        """
        Canceller of switch posture tasks
        """
        logging.debug("Cancelling cryo switch move...")

        with future._task_lock:
            if future._task_state == FINISHED:
                return False
            future._task_state = CANCELLED
            future._running_subf.cancel()
            logging.debug("Cryo switch move cancellation requested.")

        return True

    def _run_reference(self, future, component):
        """
        Perform the stage reference procedure
        :param future: cancellable future of the reference procedure
        :param component: Either the stage or the align component
        :raises CancelledError: if the reference is cancelled
        """
        try:
            with future._task_lock:
                if future._task_state == CANCELLED:
                    logging.info("Reference procedure is cancelled.")
                    raise CancelledError()
                logging.debug("Performing stage referencing.")
                future._running_subf = component.reference(set(component.axes.keys()))
            future._running_subf.result()
        except Exception as error:
            logging.exception(error)
        if future._task_state == CANCELLED:
            logging.info("Reference procedure is cancelled.")
            raise CancelledError()

    def _run_sub_move(self, future, component, sub_move):
        """
        Perform the sub moveAbs using the given component and axis->pos dict
        :param future: cancellable future of the whole move
        :param component: Either the stage or the align component
        :param sub_move: the sub_move axis->pos dict
        :raises TimeoutError: if the sub move timed out
        :raises CancelledError: if the sub move is cancelled
        """
        try:
            with future._task_lock:
                if future._task_state == CANCELLED:
                    logging.info("Move procedure is cancelled before moving %s -> %s", component.name, sub_move)
                    raise CancelledError()

                logging.debug("Performing sub move %s -> %s", component.name, sub_move)
                future._running_subf = component.moveAbs(sub_move)
            future._running_subf.result(timeout=MAX_SUBMOVE_DURATION)
        except TimeoutError:
            future._running_subf.cancel()
            logging.exception("Timed out while moving %s -> %s", component.name, sub_move)
            raise

        if future._task_state == CANCELLED:
            logging.info("Move procedure is cancelled after moving %s -> %s", component.name, sub_move)
            raise CancelledError()

    def move_stage_in_order(self, pos: Dict[str, float]) -> Optional[Future]:
        """
        Move the stage-bare to the position, with the axes in the order required by the current posture
        (see _STAGE_MOVE_ORDER). A forced axis moves before the other axes if it moves in its "first"
        direction, and after the other axes otherwise.
        :param pos: the absolute stage-bare position (linear axes)
        :returns: a cancellable future, or None if the current posture doesn't require any specific order
        """
        order = _STAGE_MOVE_ORDER.get(self.current_posture.value)
        if not order:
            return None

        cur_pos = self.stage.position.value
        first = {an: v for an, v in pos.items() if an in order and (v - cur_pos[an]) * order[an] >= 0}
        last = {an: v for an, v in pos.items() if an in order and (v - cur_pos[an]) * order[an] < 0}
        normal = {an: v for an, v in pos.items() if an not in order}
        sub_moves = [(self.stage, m) for m in (first, normal, last) if m]
        if len(sub_moves) < 2:
            return None

        f = model.CancellableFuture()
        f.task_canceller = self._cancel_switch_posture
        f._task_state = RUNNING
        f._task_lock = threading.Lock()
        f._running_subf = model.InstantaneousFuture()
        executeAsyncTask(f, self._run_sub_moves, args=(f, sub_moves))
        return f

    def _run_sub_moves(self, future: Future, sub_moves: List[Tuple[model.Component, Dict[str, float]]]) -> None:
        """
        Execute the sub-moves one after the other
        :param future: the future of the whole move
        :param sub_moves: list of (component, absolute position)
        """
        for component, sub_move in sub_moves:
            self._run_sub_move(future, component, sub_move)

    def _update_posture(self, position: Dict[str, float]):
        """
        Update the current posture of the microscope
        """
        self.current_posture.value = self.get_current_posture(position)


class MeteorPostureManager(MicroscopePostureManager):
    def __init__(self, microscope):
        # Load components
        self.stage = model.getComponent(role='stage-bare')
        self.focus = model.getComponent(role='focus')
        # set linear axes and rotational axes used
        self.axes = self.stage.axes
        self.linear_axes = set(key for key in self.axes.keys() if key in LINEAR_AXES)
        self.rotational_axes = set(key for key in self.axes.keys() if key in ROTATION_AXES)
        # required keys that must be present in the stage metadata
        self.required_keys = {
            model.MD_FAV_POS_DEACTIVE, model.MD_FAV_SEM_POS_ACTIVE, model.MD_FAV_FM_POS_ACTIVE,
            model.MD_SAMPLE_CENTERS}

        # Supporting parameter to convert between sample and stage positions
        self._transforms: Dict[Posture, numpy.ndarray] = {}  # transforms (to-sample-stage)
        self._inv_transforms: Dict[Posture, numpy.ndarray] = {}  # inverse transforms (from-sample-stage)
        self._metadata = {}
        self._axes_dep = {}  # axes dependencies between different planes

        # Assumed SEM scan rotation if it cannot be read from the hardware (e-beam)
        # Used for displaying the features and moving the stage in SEM imaging posture in the right orientation.
        self._default_scan_rotation = 0  # rad

        # pre-tilt is required for milling posture, but not all systems have it
        stage_md = self.stage.getMetadata()
        md_calib = stage_md.get(model.MD_CALIB, {})
        self.pre_tilt = md_calib.get(model.MD_SAMPLE_PRE_TILT, None)
        # Simultaneous Light Microscopy (SLM) is a fluoroscence imaging device that images the sample
        # at the same time as milling. SLM imaging can be performed only at one milling angle such that
        # it is orthogonal to the sample. The SLM is an optional device and if present, it consists of
        # several components. It consists of a lens arm that controls the long and short axes, a focus component
        # that controls objective stage and an align component that controls focus, lens arm in a way that it
        # move parallel to the sample stage.
        self._slm_focus = None
        self._slm_arm = None
        self._slm_available = False
        self.slm_column_tilt = TESCAN_SLM_COLUMN_TILT

        try:
            self._slm_focus = model.getComponent(role="focus-coincident")
            self._align_coincident = model.getComponent(role="align-coincident")
            self._slm_arm = model.getComponent(role="lens-arm-coincident")
            md_slm_arm = self._slm_arm.getMetadata()
            required_slm_keys = {model.MD_FAV_POS_ACTIVE, model.MD_FAV_POS_DEACTIVE, model.MD_POS_ACTIVE_RANGE}
            if not required_slm_keys.issubset(md_slm_arm.keys()):
                missing_keys = required_slm_keys - md_slm_arm.keys()
                raise ValueError(f"SLM lens arm metadata is missing the following required keys: {missing_keys}.")
            self._slm_available = True
        except LookupError:
            pass

        self.fib_column_tilt = TFS_FIB_COLUMN_TILT
        if self.pre_tilt is not None:
            self.fm_column_tilt = self.pre_tilt + stage_md.get(model.MD_FAV_FM_POS_ACTIVE)["rx"]
        else:
            self.fm_column_tilt = None

        # use_linked_sem_focus_compensation: when True, the SEM focus is restored to the eucentric
        # focus when moving the stage. This is done on TFS systems to compensate
        # for the SEM focus changing when the stage is moved in Z (due to stage linking).
        # In this case, MD_CALIB["SEM-Eucentric-Focus"] specifies the fixed focus position to use.
        self.use_linked_sem_focus_compensation: bool = md_calib.get("use_linked_sem_focus_compensation", False)

        # Upgrade path MD_FAV_MILL_POS_ACTIVE["rx"] -> ["mill_angle"]
        # Can be deleted once all installations microscope files have been updated.
        # In Odemis v3.7, MD_FAV_MILL_POS_ACTIVE used the "rx" key to refer to the milling angle.
        # From Odemis v3.8 onwards, the "mill_angle" key is used instead.
        # As now, the "rx" angle is not used, we know the precense of a "rx" key indicates it's a
        # legacy config. So we automatically convert it here, and it will stay as-is for as long as the
        # back-end runs.
        if model.MD_FAV_MILL_POS_ACTIVE in stage_md:
            mill_md = stage_md[model.MD_FAV_MILL_POS_ACTIVE]
            if "rx" in mill_md:
                if "mill_angle" in mill_md:
                    raise ValueError("stage-bare metadata FAV_MILL_POS_ACTIVE contains both 'rx' and "
                                     "'mill_angle' keys. Only 'mill_angle' should be provided.")
                logging.info("Upgrading stage metadata %s: converting 'rx' to 'mill_angle'", model.MD_FAV_MILL_POS_ACTIVE)
                mill_md["mill_angle"] = mill_md.pop("rx")
                self.stage.updateMetadata({model.MD_FAV_MILL_POS_ACTIVE: mill_md})

            milling_angle = mill_md["mill_angle"]
        else:
            milling_angle = MILLING_RANGE[0]

        self.milling_angle = model.FloatContinuous(
            milling_angle, (MILLING_RANGE[0], MILLING_RANGE[1]), unit="rad", setter=self._set_milling_angle
        )
        # The trenching angle is deviated from the milling angle and should not be directly edited
        self.trenching_angle = model.FloatVA(milling_angle + math.radians(90), unit="rad", readonly=True)

        # Check if objective is FIB-view FM
        self.has_fib_view_fm_objective = False
        try:
            lens = model.getComponent(role='lens')
            if model.hasVA(lens, "workingDistance") and lens.workingDistance.value >= MIN_LENS_WD_FIB_VIEW_FM:
                self.has_fib_view_fm_objective = True
        except LookupError:
            pass

        # current posture va
        self.current_posture = model.VigilantAttribute(Posture.UNKNOWN)
        self.stage.position.subscribe(self._update_posture)
        if self._slm_available:
            # The SLM posture also depends on the lens arm position
            self._slm_arm.position.subscribe(self._on_slm_arm_position)

        # Supported postures for sample stage (can be extended by the subclass)
        self.postures = (Posture.SEM_IMAGING, Posture.FM_IMAGING)

        # set the transforms between different postures
        self._posture_transforms = {
            Posture.FM_IMAGING: {
                Posture.SEM_IMAGING: self._transform_from_fm_to_sem,
                Posture.MILLING: self._transform_from_fm_to_milling,
                Posture.FIB_IMAGING: self._transform_from_fm_to_fib,
                Posture.FIB_VIEW_FM: self._transform_from_fm_to_fib_view_fm,
                Posture.TRENCHING: self._transform_from_fm_to_trenching,
                Posture.SLM_IMAGING: self._transform_from_fm_to_slm,
            },
            Posture.SEM_IMAGING: {
                Posture.FM_IMAGING: self._transform_from_sem_to_fm,
                Posture.MILLING: self._transform_from_sem_to_milling,
                Posture.FIB_IMAGING: self._transform_from_sem_to_fib,
                Posture.FIB_VIEW_FM: self._transform_from_sem_to_fib_view_fm,
                Posture.TRENCHING: self._transform_from_sem_to_trenching,
                Posture.SLM_IMAGING: self._transform_from_sem_to_slm,
            },
            Posture.MILLING: {
                Posture.SEM_IMAGING: self._transform_from_milling_to_sem,
                Posture.FM_IMAGING: self._transform_from_milling_to_fm,
                # milling position can be dynamically updated, so we need to support this recalculation
                Posture.MILLING: self._transform_from_milling_to_milling,
                Posture.FIB_IMAGING: self._transform_from_milling_to_fib,
                Posture.FIB_VIEW_FM: self._transform_from_milling_to_fib_view_fm,
                Posture.TRENCHING: self._transform_from_milling_to_trenching,
                Posture.SLM_IMAGING: self._transform_from_milling_to_slm,
            },
            Posture.FIB_IMAGING: {
                Posture.SEM_IMAGING: self._transform_from_fib_to_sem,
                Posture.FM_IMAGING: self._transform_from_fib_to_fm,
                Posture.MILLING: self._transform_from_fib_to_milling,
                Posture.FIB_VIEW_FM: self._transform_from_fib_to_fib_view_fm,
                Posture.SLM_IMAGING: self._transform_from_fib_to_slm,
            },
            Posture.FIB_VIEW_FM: {
                Posture.MILLING: self._transform_from_fib_view_fm_to_milling,
                Posture.SEM_IMAGING: self._transform_from_fib_view_fm_to_sem,
                Posture.FM_IMAGING: self._transform_from_fib_view_fm_to_fm,
                Posture.FIB_IMAGING: self._transform_from_fib_view_fm_to_fib,
                Posture.TRENCHING: self._transform_from_fib_view_fm_to_trenching,
                Posture.SLM_IMAGING: self._transform_from_fib_view_fm_to_slm,
            },
            Posture.TRENCHING: {
                Posture.FIB_VIEW_FM: self._transform_from_trenching_to_fib_view_fm,
                Posture.FM_IMAGING: self._transform_from_trenching_to_fm,
                Posture.MILLING: self._transform_from_trenching_to_milling,
                Posture.SEM_IMAGING: self._transform_from_trenching_to_sem,
                # trenching position can be dynamically updated, so we need to support this recalculation
                Posture.TRENCHING: self._transform_from_trenching_to_trenching,
                Posture.SLM_IMAGING: self._transform_from_trenching_to_slm,
            },
            Posture.SLM_IMAGING: {
                Posture.SEM_IMAGING: self._transform_from_slm_to_sem,
                Posture.FM_IMAGING: self._transform_from_slm_to_fm,
                Posture.MILLING: self._transform_from_slm_to_milling,
                Posture.FIB_IMAGING: self._transform_from_slm_to_fib,
                Posture.TRENCHING: self._transform_from_slm_to_trenching,
            },
            Posture.UNKNOWN: {
                Posture.UNKNOWN: lambda x: x
            },
        }

    def _check_fm_sem_rotation(self, axis: str, expected_rot: float,
                               atol: float = math.radians(5)) -> None:
        """
        Sanity check of the rotation between the FM and SEM imaging postures, based on the stage metadata.
        Only logs a warning if the rotation is not as expected. It depends on the position of the
        METEOR objective relative to the e-beam column and on the stage capabilities.
        :param axis: the rotation axis to check (eg, "rz" or "rm")
        :param expected_rot: the expected rotation (rad) from the FM to the SEM imaging posture
        :param atol: the tolerance (rad)
        """
        try:
            stage_md = self.stage.getMetadata()
            rot_fm = stage_md[model.MD_FAV_FM_POS_ACTIVE][axis]
            rot_sem = stage_md[model.MD_FAV_SEM_POS_ACTIVE][axis]
            rot_fm_sem = rot_sem - rot_fm
            if not util.rot_almost_equal(rot_fm_sem, expected_rot, atol=atol):
                logging.warning(f"FM and SEM imaging postures are expected to be {math.degrees(expected_rot):.1f}° "
                                f"rotated in {axis}, but got {math.degrees(rot_fm_sem):.1f}°.")
        except Exception:
            logging.exception("Failed to check the rotation between FM and SEM imaging postures")

    def create_sample_stage(self):
        self.sample_stage = SampleStage(name="Sample Stage",
                                        role="stage",
                                        stage_bare=self.stage,
                                        posture_manager=self)

    def get_current_posture(self, position: Optional[Dict[str, float]] = None) -> Posture:
        """
        Returns the posture corresponding to the current stage position.
        :param position: the stage position in which the label needs to be found. If None, it uses the
         current position of the stage.
        :return: the posture belonging to the current stage position
        """
        stage_md = self.stage.getMetadata()
        stage_deactive = stage_md[model.MD_FAV_POS_DEACTIVE]
        stage_fm_imaging_rng = stage_md[model.MD_FM_IMAGING_RANGE]
        stage_sem_imaging_rng = stage_md[model.MD_SEM_IMAGING_RANGE]
        if position is None:
            position = self.stage.position.value
        # Check the stage is near the loading position
        if isNearPosition(position, stage_deactive, self.stage.axes):
            return Posture.LOADING
        if isInRange(position, stage_fm_imaging_rng, self.linear_axes):
            # Differentiate between FM Posture and FIB-view FM.
            if self.at_fm_imaging_posture(position):
                return Posture.FM_IMAGING
            if self.at_fib_view_fm_posture(position):
                return Posture.FIB_VIEW_FM
        if self.at_trenching_posture(position):
            # Trenching rotates the sample out of the raw SEM XYZ range.
            sem_position = self._transform_from_trenching_to_sem(position)
            if isInRange(sem_position, stage_sem_imaging_rng, self.linear_axes):
                return Posture.TRENCHING
            return Posture.UNKNOWN
        if isInRange(position, stage_sem_imaging_rng, self.linear_axes):
            # the stage bare tilt are rotation is same between milling and slm
            # posture. In slm posture, slm objective is active.
            if self.at_slm_imaging_posture(position):
                return Posture.SLM_IMAGING
            elif self.at_milling_posture(position):
                return Posture.MILLING
            if self.at_fib_imaging_posture(position):
                return Posture.FIB_IMAGING
            return Posture.SEM_IMAGING
        # None of the above -> unknown position
        return Posture.UNKNOWN

    def get_current_grid_label(self) -> Optional[Posture]:
        """
        Detects which grid on the sample shuttle of meteor being viewed
        :return: the guessed grid. If current posture doesn't allow to distinguish,
        for instance because it's in LOADING posture, None is returned.
        """
        current_position = self.stage.position.value
        current_posture = self.get_current_posture(current_position)
        if current_posture not in self.postures:
            logging.warning("Cannot detect current grid in posture %s",
                            current_posture.value)
            return None

        stage_md = self.stage.getMetadata()

        # Grid positions are defined in the stage bare coordinates, on the SEM_IMAGING posture
        # They only contain the linear axes (x, y, z, m).
        # The rotation axes are defined on MD_FAV_SEM_POS_ACTIVE.
        sem_grid1_pos = stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_1.value]
        sem_grid1_pos.update(stage_md[model.MD_FAV_SEM_POS_ACTIVE])
        sem_grid2_pos = stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_2.value]
        sem_grid2_pos.update(stage_md[model.MD_FAV_SEM_POS_ACTIVE])

        try:
            grid1_pos = self.to_posture(sem_grid1_pos, current_posture)
            grid2_pos = self.to_posture(sem_grid2_pos, current_posture)
        except ValueError as ex:
            logging.warning("Cannot detect current grid in posture %s: %s", current_posture, ex)
            return None

        distance_to_grid1 = self._get_distance(current_position, grid1_pos)
        distance_to_grid2 = self._get_distance(current_position, grid2_pos)

        return Posture.GRID_1 if distance_to_grid2 > distance_to_grid1 else Posture.GRID_2

    def at_milling_posture(self, pos: Dict[str, float]) -> bool:
        """
        Check whether the provided position is at the milling posture
        :param pos: the stage position
        :return: True if the stage is at the milling posture, False if not (or not available)
        """
        if Posture.MILLING not in self.postures:
            return False
        stage_tilt_range = [self.calculate_stage_tilt(a, posture=Posture.MILLING) for a in MILLING_RANGE]
        milling_orientation = self.get_posture_orientation(Posture.MILLING)
        tilt_in_range = isInRange(pos, active_range={"rx": stage_tilt_range}, axes={"rx"})
        rotation_close = isNearPosition(pos, milling_orientation, axes={"rz"}, atol_rotation=POSTURE_ANGLE_ATOL)
        return tilt_in_range and rotation_close

    def at_trenching_posture(self, pos: Dict[str, float]) -> bool:
        """
        Check whether the provided position is at the trenching posture
        :param pos: the stage position
        :return: True if the stage is at the trenching posture, False if not (or not available)
        """
        if Posture.TRENCHING not in self.postures:
            return False
        # Milling angle is trenching angle - 90°
        stage_tilt_range = [self.calculate_stage_tilt(a - math.radians(90), posture=Posture.TRENCHING)
                            for a in TRENCHING_RANGE[::-1]]  # Invert range due to 180° stage rotation

        trenching_orientation = self.get_posture_orientation(Posture.TRENCHING)
        tilt_in_range = isInRange(pos, active_range={"rx": stage_tilt_range}, axes={"rx"})
        rotation_close = isNearPosition(pos, trenching_orientation, axes={"rz"}, atol_rotation=POSTURE_ANGLE_ATOL)
        return tilt_in_range and rotation_close

    def at_fib_imaging_posture(self, pos: Dict[str, float]) -> bool:
        """
        Check whether the provided position if at fib imaging posture
        :param pos: the stage position
        :return: True if the stage is at the fib posture, False if not (or not available)
        """
        if Posture.FIB_IMAGING not in self.postures:
            return False

        fib_orientation = self.get_posture_orientation(Posture.FIB_IMAGING)
        return isNearPosition(pos, fib_orientation, self.rotational_axes, atol_rotation=POSTURE_ANGLE_ATOL)

    def at_fm_imaging_posture(self, pos: Dict[str, float]) -> bool:
        """
        Check whether the provided position is at fm posture

        :param pos: the stage position
        :return: True if the stage is at the fm posture
        """
        if Posture.FM_IMAGING not in self.postures:
            return False
        fm_orientation = self.get_posture_orientation(Posture.FM_IMAGING)
        return isNearPosition(pos, fm_orientation, self.rotational_axes, atol_rotation=POSTURE_ANGLE_ATOL)

    def _on_slm_arm_position(self, _pos: Dict[str, float]) -> None:
        """
        Update the current posture when the SLM lens arm moves.

        :param _pos: the new lens arm position (unused, the stage position is read again)
        """
        self._update_posture(self.stage.position.value)

    def at_slm_imaging_posture(self, pos: Dict[str, float]) -> bool:
        """
        Check if at SLM posture: the stage is at the SLM orientation and the lens arm is
        within its active range (MD_POS_ACTIVE_RANGE).

        :param pos: the stage position
        :return: True if the stage is at the slm imaging posture and lens arm in active range
        """
        if Posture.SLM_IMAGING not in self.postures:
            return False

        stage_slm = self.get_posture_orientation(Posture.SLM_IMAGING)
        logging.debug("Checking SLM posture against computed orientation: %s", stage_slm)
        if not isNearPosition(pos, stage_slm, self.rotational_axes, atol_rotation=math.radians(1.5)):
            return False
        md = self._slm_arm.getMetadata()
        lens_pos = self._slm_arm.position.value
        lens_range = md.get(model.MD_POS_ACTIVE_RANGE)

        return isInRange(lens_pos, lens_range, lens_range.keys())

    def at_fib_view_fm_posture(self, pos: Dict[str, float]) -> bool:
        """
        Check whether the provided position is at fib-view fm posture

        :param pos: the stage position
        :return: True if the stage is at the fib-view fm posture, False if not (or not available)
        """
        if Posture.FIB_VIEW_FM not in self.postures:
            return False
        fib_view_fm_orientation = self.get_posture_orientation(Posture.FIB_VIEW_FM)

        stage_tilt_range = [self.calculate_stage_tilt(a, posture=Posture.FIB_VIEW_FM) for a in MILLING_RANGE]
        tilt_in_range = isInRange(pos, active_range={"rx": stage_tilt_range}, axes={"rx"})
        rotation_close = isNearPosition(pos, fib_view_fm_orientation, axes={"rz"}, atol_rotation=POSTURE_ANGLE_ATOL)
        return tilt_in_range and rotation_close

    def get_posture_orientation(self, posture: Posture) -> Dict[str, float]:
        """Get the orientation of the stage for the given posture
        :param posture: the posture to get the orientation for
        :return: a dict with the orientation of the stage for the given posture
        """
        stage_md = self.stage.getMetadata()

        if posture == Posture.SEM_IMAGING:
            return stage_md[model.MD_FAV_SEM_POS_ACTIVE]
        elif posture == Posture.FM_IMAGING:
            return stage_md[model.MD_FAV_FM_POS_ACTIVE]
        elif posture == Posture.LOADING:
            return stage_md[model.MD_FAV_POS_DEACTIVE]
        elif posture == Posture.FIB_IMAGING:
            return stage_md[model.MD_FAV_FIB_POS_ACTIVE]
        elif posture == Posture.MILLING:
            md = stage_md[model.MD_FAV_MILL_POS_ACTIVE]
            rx = self.calculate_stage_tilt(posture=Posture.MILLING)
            return {"rx": rx, "rz": md["rz"]}
        elif posture == Posture.FIB_VIEW_FM:
            md = stage_md[model.MD_FAV_MILL_POS_ACTIVE]
            rx = self.calculate_stage_tilt(posture=Posture.FIB_VIEW_FM)
            return {"rx": rx, "rz": md["rz"]}
        elif posture == Posture.TRENCHING:
            md = stage_md[model.MD_FAV_FM_POS_ACTIVE]
            rx = self.calculate_stage_tilt(posture=Posture.TRENCHING)
            return {"rx": rx, "rz": md["rz"]}
        elif posture == Posture.SLM_IMAGING:
            md = stage_md[model.MD_FAV_MILL_POS_ACTIVE]
            rx = self.calculate_slm_stage_tilt()
            orientation = {"rx": rx, "rz": md["rz"]}
            logging.debug("Computed SLM posture orientation: %s", orientation)
            return orientation
        else:
            raise ValueError(f"posture {posture} not supported for orientation retrieval")

    def get_target_position(self, target_posture: Posture) -> Dict[str, float]:
        """
        Returns the position that the stage would go to.
        target_posture: the target posture
        :return: the target position of the stage
        :raises ValueError: if the target position is not supported
        """
        pass

    def _transform_from_sem_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the SEM imaging area to the
            meteor/FM imaging area.
        :param pos: (dict str->float) the current stage position. The position has to have linear and rotational axes,
         otherwise error would be raised.
        :return: (dict str->float) the transformed position. It returns the updated axes.
        """
        pass

    def _set_milling_angle(self, angle: float) -> float:
        """
        Set the milling angle of the stage
        :param angle: (float) milling angle in radians
        """
        if model.MD_FAV_MILL_POS_ACTIVE not in self.stage.getMetadata():
            logging.warning("Trying to set a milling angle on a system that was not configured for milling")
            return angle
        rotations = {'mill_angle': angle, 'rz': self.stage.getMetadata()[model.MD_FAV_MILL_POS_ACTIVE]["rz"]}
        self.stage.updateMetadata({model.MD_FAV_MILL_POS_ACTIVE: rotations})

        # Also update the trenching angle (since they are coupled for now), if system is capable of trenching.
        if hasattr(self, "trenching_angle"):
            self.trenching_angle._set_value(angle + math.radians(90), force_write=True)
        return angle

    def _transform_from_fm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the meteor/FM imaging area
            to the SEM imaging area.
        :param pos: (dict str->float) the current stage position
        :param stage: (Actuator) the stage component
        :return: (dict str->float) the transformed stage position.
        """
        pass

    def _initialise_transformation(
            self,
            axes: Sequence[str],
            rotation: float = 0,
    ):
        """
        Initializes the transformation parameters that allows conversion between stage-bare and sample plane.
        :param axes: stage axes which are used to calculate transformation parameters
        :param rotation: rotation in radians from sample plane to stage
        """
        self._axes_dep = {"x": axes[0], "y": axes[1]}  # TODO: Should be called y, z... or even better: also take x as first axis
        self._update_conversion(rotation)
        self._initialise_offset()

    def _update_conversion(self,
                           pre_tilt: float = 0,
                           ) -> None:
        """
        Computes transformation parameters based on the given metadata to allow conversion
        stage-bare and sample plane.
        This version assumes the FM imaging posture is 180° rotated in rx compared to the SEM imaging posture.
        NOTE: transformations are defined as sample stage -> stage bare
        the inverse transformation is used for stage bare -> sample stage
        :param pre_tilt: rotation in radians from sample plane to stage (pre-tilt)
        """
        tf_id = numpy.eye(3)  # identity transform for the UNKNOWN posture, to make it clear it's not handled
        tf_rz_180, _ = get_rotation_transforms(rz=math.pi)

        # Compensate for the scan rotation (around Z)
        sr = self._get_sem_imaging_scan_rotation()
        tf_sr, _ = get_rotation_transforms(rz=sr)

        # Note that the tilt of the stage doesn't matter here, because the XYZ of the stage is
        # "after" the tilt axis.

        # FM imaging: compensate for the pre-tilt
        tf_tilt, _ = get_rotation_transforms(rx=pre_tilt)
        # Rotate by 180° to compensate for the stage being rotated in rz compared to the SEM imaging posture
        # Also rotate by the scan rotation, as the CCD image is aligned with the SEM image
        tf_fm = tf_tilt @ tf_sr @ tf_rz_180
        tf_fm_inv = numpy.linalg.inv(tf_fm)

        # SEM imaging + milling: stage 180° rotated along rz compared to FM imaging Posture + opposite pre-tilt.
        tf_tilt, _ = get_rotation_transforms(rx=-pre_tilt)
        tf_sem = tf_tilt @ tf_sr
        tf_sem_inv = numpy.linalg.inv(tf_sem)

        logging.debug(f"tf_fm: {tf_fm}, tf_sem: {tf_sem}")

        # FIB IMAGING: stage is 180° rotated compared to the SEM imaging Posture.
        # TODO: test once FIB imaging Posture is supported

        tf_fib_im = tf_sem @ tf_rz_180
        tf_fib_im_inv = numpy.linalg.inv(tf_fib_im)

        # From sample-stage to stage-bare
        self._transforms = {
            Posture.FM_IMAGING: tf_fm,
            Posture.SEM_IMAGING: tf_sem,
            Posture.FIB_IMAGING: tf_fib_im,
            Posture.MILLING: tf_sem,
            Posture.FIB_VIEW_FM: tf_sem,
            Posture.SLM_IMAGING: tf_sem,
            Posture.UNKNOWN: tf_id
        }
        # From stage-bare to sample-stage
        self._inv_transforms = {
            Posture.FM_IMAGING: tf_fm_inv,
            Posture.SEM_IMAGING: tf_sem_inv,
            Posture.FIB_IMAGING: tf_fib_im_inv,
            Posture.MILLING: tf_sem_inv,
            Posture.FIB_VIEW_FM: tf_sem_inv,
            Posture.SLM_IMAGING: tf_sem_inv,
            Posture.UNKNOWN: tf_id
        }

    def _reference_slm_axes_before_engage(self, future) -> None:
        """Reference the SLM axes immediately before every SLM engage."""
        if Posture.SLM_IMAGING not in self.postures:
            return

        logging.info("Referencing SLM axes before engaging SLM optics.")
        for component, axes in (
                (self._slm_arm, ("l", "s")),
                (self._slm_focus, ("z",)),
        ):
            for axis in axes:
                with future._task_lock:
                    if future._task_state == CANCELLED:
                        logging.info("SLM engage referencing cancelled before axis %s on %s", axis, component.name)
                        raise CancelledError()
                    logging.debug("Referencing SLM axis %s on %s", axis, component.name)
                    future._running_subf = component.reference({axis})
                future._running_subf.result()

                if future._task_state == CANCELLED:
                    logging.info("SLM engage referencing cancelled after axis %s on %s", axis, component.name)
                    raise CancelledError()

    def _append_slm_arm_focus_moves(self,
                                     sub_moves: List[Tuple[model.Component, Dict[str, float]]],
                                     engage: bool) -> List[Tuple[model.Component, Dict[str, float]]]:
        """
        Append SLM lens/focus sub-moves and return the updated list. If there is no SLM, nothing
        will happen.

        :param sub_moves: Existing list of (component, move_dict) tuples.
        :param engage: True to engage (active), False to retract (deactive).
        :return: Updated sub_moves list.
        """
        if Posture.SLM_IMAGING not in self.postures:
            return sub_moves

        lens_md = self._slm_arm.getMetadata()
        focus_md = self._slm_focus.getMetadata()

        if engage:
            lens_target = lens_md.get(model.MD_FAV_POS_ACTIVE, {})
            focus_target = focus_md.get(model.MD_FAV_POS_ACTIVE, {})
            moves = [
                (self._slm_arm, {"s": lens_target.get("s")}),
                (self._slm_arm, {"l": lens_target.get("l")}),
                (self._slm_focus, {"z": focus_target.get("z")}),
            ]
        else:
            lens_target = lens_md.get(model.MD_FAV_POS_DEACTIVE, {})
            focus_target = focus_md.get(model.MD_FAV_POS_DEACTIVE, {})
            moves = [
                (self._slm_focus, {"z": focus_target.get("z")}),
                (self._slm_arm, {"l": lens_target.get("l")}),
                (self._slm_arm, {"s": lens_target.get("s")}),
            ]

        sub_moves.extend(moves)
        return sub_moves

    def _initialise_offset(self):
        stage_md = self.stage.getMetadata()

        # Grid positions are defined in the stage bare coordinates, on the SEM_IMAGING posture
        # They only contain the linear axes (x, y, z, m).
        # The rotation axes are defined on MD_FAV_SEM_POS_ACTIVE.
        sem_grid1_pos = stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_1.value]
        sem_grid1_pos.update(stage_md[model.MD_FAV_SEM_POS_ACTIVE])

        # Shift (x,y,z) from sample-stage to stage-bare coordinates
        self._offset = {p: numpy.array([0, 0, 0]) for p in self.postures}
        self._offset[Posture.UNKNOWN] = numpy.array([0, 0, 0])

        # TODO: update MILLING offset when changing milling angle

        # We define the position in SEM_IMAGING as the reference, it's arbitrary, but using the SEM
        # coordinates system means the positions will look similar to the one on the SEM software,
        # which is handy.
        ref_p1 = numpy.array([sem_grid1_pos["x"],
                              sem_grid1_pos[self._axes_dep["x"]],
                              sem_grid1_pos[self._axes_dep["y"]]])
        for p in self.postures:
            grid1_pos = self.to_posture(sem_grid1_pos, p)
            p1_sample = self.to_sample_stage_from_stage_position(grid1_pos, p)
            p1_sample = numpy.array([p1_sample["x"], p1_sample["y"], p1_sample["z"]])
            self._offset[p] = p1_sample - ref_p1

        logging.debug("Sample stage transformation offsets: %s", self._offset)

    def _get_sem_imaging_scan_rotation(self) -> float:
        """
        Get the SEM imaging scan rotation, used both to enforce the scanners' rotation, and to
        compute the sample-stage <-> stage-bare transformations.

        :return: the SEM imaging scan rotation, in radians. Read from the MD_SEM_IMAGING_SCAN_ROTATION
            metadata on the stage-bare component, if available, otherwise the default scan
            rotation of this posture manager is used.
        """
        try:
            stage = model.getComponent(role="stage-bare")
            return stage.getMetadata()[model.MD_SEM_IMAGING_SCAN_ROTATION]
        except (LookupError, KeyError):
            logging.warning(
                "No SEM imaging scan rotation was set on the stage-bare component, "
                "assuming %s°", round(math.degrees(self._default_scan_rotation))
            )
            return self._default_scan_rotation

    def _enforce_scan_rotation(self, posture: Posture) -> None:
        """
        Set the scan rotation of the scanners (e-beam and ion-beam) or the rotation
        correction of the camera, for the given posture, based on the SEM imaging scan rotation.

        Both e-beam and ion-beam are always updated with the same rotation, so that they
        stay in sync and remain aligned.

        :param posture: the posture for which to enforce the scan rotation.
        """
        sem_imaging_scan_rotation = self._get_sem_imaging_scan_rotation()

        if posture in _SCAN_ROTATION_OFFSET:
            scan_rotation = sem_imaging_scan_rotation + _SCAN_ROTATION_OFFSET[posture]
            for role in ("e-beam", "ion-beam"):
                try:
                    scanner = model.getComponent(role=role)
                except LookupError:
                    # e.g. no ion-beam on this system
                    continue
                scanner.rotation.value = scan_rotation
                scanner.updateMetadata({model.MD_ROTATION_COR: scan_rotation})
        elif posture in _CAMERA_ROTATION_COR:
            camera = model.getComponent(role="ccd")
            camera.updateMetadata({model.MD_ROTATION_COR: _CAMERA_ROTATION_COR[posture]})
        elif posture in (Posture.LOADING, Posture.GRID_1, Posture.GRID_2, Posture.UNKNOWN):
            pass
        else:
            logging.warning(f"No implemented offset for scan rotation for posture: {posture}")

    def _init_posture(self) -> None:
        """
        Update the current posture of the microscope at startup, and enforce the scan
        rotation if starting in a known posture.
        """
        self._update_posture(self.stage.position.value)
        if self.current_posture.value in _SCAN_ROTATION_OFFSET or self.current_posture.value in _CAMERA_ROTATION_COR:
            try:
                self._enforce_scan_rotation(self.current_posture.value)
            except Exception as e:
                logging.warning("Failed to enforce scan rotation at startup: %s", e)

    def from_sample_stage_to_stage_movement(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Get the stage movement coordinates from the sample stage movement coordinates.
        (sample-stage -> stage-bare, for relative movements)
        :param pos: move in sample-stage coordinates (not all axes are required)
        :return: move in the stage-bare coordinates
        """
        q = numpy.array([pos.get("x", 0), pos.get("y", 0), pos.get("z", 0)])
        posture = self.current_posture.value
        pinv = self._transforms[posture] @ q

        ppos = {"x": pinv[0], self._axes_dep["x"]: pinv[1], self._axes_dep["y"]: pinv[2]}
        return ppos

    def from_sample_stage_to_stage_position(self, pos: Dict[str, float], posture: Optional[Posture] = None) -> Dict[str, float]:
        """
        Get stage position coordinates from sample stage coordinates (sample-stage -> stage-bare).
        :param pos: position in the sample-stage coordinates
        :param posture: The posture to use for the transformation. If None, uses the current posture.
            Valid values include Posture.SEM_IMAGING, Posture.FM_IMAGING, Posture.MILLING, Posture.FIB_IMAGING, etc.
        :return: position in the stage-bare coordinates
        """
        q = numpy.array([pos["x"], pos["y"], pos["z"]])
        if posture is None:
            posture = self.current_posture.value
        q += self._offset[posture]
        pinv = self._transforms[posture] @ q

        # add orientation (rx, rz)
        orientation = self.get_posture_orientation(posture)

        ppos = {"x": pinv[0], self._axes_dep["x"]: pinv[1], self._axes_dep["y"]: pinv[2]}
        ppos.update(orientation)
        return ppos

    def to_sample_stage_from_stage_position(self, pos: Dict[str, float], posture: Optional[Posture] = None) -> Dict[str, float]:
        """
        Get sample stage coordinates from stage coordinates. (stage-bare -> sample stage)
        :param pos: position in the stage-bare coordinates
        :param posture: The posture to use for the transformation. If None, uses the current posture.
            Valid values include Posture.SEM_IMAGING, Posture.FM_IMAGING, Posture.MILLING, Posture.FIB_IMAGING, etc.
        :return: position in the sample-stage coordinates
        """
        p = numpy.array([pos["x"], pos[self._axes_dep["x"]], pos[self._axes_dep["y"]]])
        if posture is None:
            posture = self.current_posture.value
        q = self._inv_transforms[posture] @ p
        q -= self._offset[posture]

        qpos = {"x": q[0], "y": q[1], "z": q[2]}
        return qpos

    def calculate_slm_stage_tilt(self, column_tilt:float = TESCAN_SLM_COLUMN_TILT) -> float:
        return self.pre_tilt + column_tilt - math.radians(180)

    def calculate_stage_tilt(
        self,
        milling_angle: Optional[float] = None,
        posture: Posture = Posture.MILLING,
    ) -> float:
        """Calculate the stage tilt for a given milling angle and posture.
        :param milling_angle: the milling angle in radians. If None, the current milling angle is used. Default None.
        :param posture: the posture to use for the transformation.
        :return: the stage tilt in radians
        """
        if milling_angle is None:
            milling_angle = self.milling_angle.value

        # Trenching has a 180° rz difference compared to milling and fib-view fm postures, hence the opposite sign in
        # pre-tilt and milling angle. It is an orthogonal view to the milling angle, hence the 90° difference.
        if posture == Posture.TRENCHING:
            stage_tilt = self.fib_column_tilt - self.pre_tilt - milling_angle
        # Milling and fib-view fm are identical, apart from a potential difference in FIB and FM column tilt.
        elif posture in [Posture.MILLING, Posture.FIB_VIEW_FM]:
            if posture == Posture.MILLING:
                column_tilt = self.fib_column_tilt
            elif posture == Posture.FIB_VIEW_FM:
                column_tilt = self.fm_column_tilt
            stage_tilt = milling_angle + self.pre_tilt + column_tilt - math.radians(90)
        else:
            raise ValueError("Provided posture does not depend on milling angle.")
        return stage_tilt

    def calculate_milling_angle(
        self,
        stage_tilt: Optional[float] = None,
        posture: Posture = Posture.MILLING,
    ) -> float:
        """
        Calculate the milling angle for a given stage tilt and posture.
        :param stage_tilt: the stage tilt in radians. If None, the current stage position will be used. Default None.
        :param posture: the posture to use for the transformation.
        :return: the milling angle in radians
        """
        if stage_tilt is None:
            stage_tilt = self.stage.position.value["rx"]

        if posture == Posture.TRENCHING:
            milling_angle = self.fib_column_tilt - self.pre_tilt - stage_tilt
        elif posture in [Posture.MILLING, Posture.FIB_VIEW_FM]:
            if posture == Posture.MILLING:
                column_tilt = self.fib_column_tilt
            elif posture == Posture.FIB_VIEW_FM:
                column_tilt = self.fm_column_tilt
            milling_angle = stage_tilt - self.pre_tilt - column_tilt + math.radians(90)
        else:
            raise ValueError("Provided posture does not depend on milling angle.")

        return milling_angle

    def to_posture(self, pos: Dict[str, float], posture: Posture) -> Dict[str, float]:
        """Convert a stage-bare position to a position in the target posture.
        :param pos: stage position in the stage-bare coordinates
        :param posture: the target posture of the stage
        :return: stage-bare position in the target posture"""

        position_posture = self.get_current_posture(pos)

        logging.info(f"Position Posture: {position_posture}, Target Posture: {posture}")

        # For other postures than milling and trenching, a posture switch to itself would result in identical stage
        # position. For milling and trenching, the user is able to change the milling and trenching angle, resulting in
        # a different stage position when performing a "posture -> <angle change> -> posture" sequence.
        if posture not in [Posture.MILLING, Posture.TRENCHING] and position_posture == posture:
            return pos

        # validate the transformation
        if position_posture not in self._posture_transforms:
            raise ValueError(f"Position posture {position_posture} not supported")

        if posture not in self._posture_transforms[position_posture]:
            raise ValueError(f"Posture {posture} not supported for position posture {position_posture}")

        tf = self._posture_transforms[position_posture][posture]

        return tf(pos)

    def _transform_from_sem_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from sem imaging to milling position
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        # the only difference is the tilt axes assuming eucentricity
        position = pos.copy()
        position.update(self.get_posture_orientation(Posture.MILLING))

        return position

    def _transform_from_milling_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to sem imaging position
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        # the only difference is the tilt axes assuming eucentricity
        position = pos.copy()
        position.update(self.get_posture_orientation(Posture.SEM_IMAGING))

        return position

    def _transform_from_fm_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fm imaging to milling position
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        sem_pos = self._transform_from_fm_to_sem(pos)
        return self._transform_from_sem_to_milling(sem_pos)

    def _transform_from_milling_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to fm imaging position
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        sem_pos = self._transform_from_milling_to_sem(pos)
        return self._transform_from_sem_to_fm(sem_pos)

    def _transform_from_sem_to_fib(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from SEM imaging to FIB imaging position
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        raise NotImplementedError()

    def _transform_from_fib_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from FIB imaging to SEM imaging position
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        raise NotImplementedError()

    def _transform_from_fm_to_fib(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from meteor to FIB imaging position
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        raise NotImplementedError()

    def _transform_from_fib_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from FIB imaging to meteor position
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        raise NotImplementedError()

    def _transform_from_milling_to_fib(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to fib imaging position"
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        sem_pos = self._transform_from_milling_to_sem(pos)
        return self._transform_from_sem_to_fib(sem_pos)

    def _transform_from_fib_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib imaging to milling position"
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        sem_pos = self._transform_from_fib_to_sem(pos)
        return self._transform_from_sem_to_milling(sem_pos)

    def _transform_from_fib_view_fm_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib-view fm to milling
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        raise NotImplementedError()

    def _transform_from_milling_to_fib_view_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to fib-view fm
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        raise NotImplementedError()

    def _transform_from_fib_view_fm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib-view fm to sem
        :param pos: the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        milling_pos = self._transform_from_fib_view_fm_to_milling(pos)
        return self._transform_from_milling_to_sem(milling_pos)

    def _transform_from_fib_view_fm_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib-view fm to fm
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        milling_pos = self._transform_from_fib_view_fm_to_milling(pos)
        return self._transform_from_milling_to_fm(milling_pos)

    def _transform_from_fm_to_fib_view_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fm to fib-view fm
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        milling_pos = self._transform_from_fm_to_milling(pos)
        return self._transform_from_milling_to_fib_view_fm(milling_pos)

    def _transform_from_sem_to_fib_view_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from sem to fib-view fm
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        milling_pos = self._transform_from_sem_to_milling(pos)
        return self._transform_from_milling_to_fib_view_fm(milling_pos)

    def _transform_from_fib_to_fib_view_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib to fib-view fm
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        milling_pos = self._transform_from_fib_to_milling(pos)
        return self._transform_from_milling_to_fib_view_fm(milling_pos)

    def _transform_from_fib_view_fm_to_trenching(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib-view fm to trenching
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        milling_pos = self._transform_from_fib_view_fm_to_milling(pos)
        return self._transform_from_milling_to_trenching(milling_pos)

    def _transform_from_fib_view_fm_to_fib(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib-view fm to fib
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        milling_pos = self._transform_from_fib_view_fm_to_milling(pos)
        return self._transform_from_milling_to_fib(milling_pos)

    def _transform_from_trenching_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from trenching to sem
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        raise NotImplementedError()

    def _transform_from_sem_to_trenching(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from sem to trenching
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        raise NotImplementedError()

    def _transform_from_milling_to_trenching(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to trenching
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        sem_pos = self._transform_from_milling_to_sem(pos)
        return self._transform_from_sem_to_trenching(sem_pos)

    def _transform_from_fm_to_trenching(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fm to trenching
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        sem_pos = self._transform_from_fm_to_sem(pos)
        return self._transform_from_sem_to_trenching(sem_pos)

    def _transform_from_trenching_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from trenching to milling
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        sem_pos = self._transform_from_trenching_to_sem(pos)
        return self._transform_from_sem_to_milling(sem_pos)

    def _transform_from_trenching_to_fib_view_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from trenching to fib-view fm
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        sem_pos = self._transform_from_trenching_to_sem(pos)
        return self._transform_from_sem_to_fib_view_fm(sem_pos)

    def _transform_from_trenching_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from trenching to fm imaging
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        sem_pos = self._transform_from_trenching_to_sem(pos)
        return self._transform_from_sem_to_fm(sem_pos)

    # Two special methods that are a roundtrip to the original posture, just to utilize updated metadata.
    def _transform_from_milling_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to milling with a different angle
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        sem_pos = self._transform_from_milling_to_sem(pos)
        return self._transform_from_sem_to_milling(sem_pos)

    def _transform_from_trenching_to_trenching(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from trenching to trenching with a different angle
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        sem_pos = self._transform_from_trenching_to_sem(pos)
        return self._transform_from_sem_to_trenching(sem_pos)

    def _transform_from_sem_to_slm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from SEM posture to SLM posture."""
        transformed_pos = pos.copy()
        transformed_pos.update(self.get_posture_orientation(Posture.SLM_IMAGING))
        return transformed_pos

    def _transform_from_slm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from SLM posture to SEM posture."""
        transformed_pos = pos.copy()
        transformed_pos.update(self.get_posture_orientation(Posture.SEM_IMAGING))
        return transformed_pos

    def _transform_from_fm_to_slm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from FM posture to SLM posture."""
        return self._transform_from_sem_to_slm(self._transform_from_fm_to_sem(pos))

    def _transform_from_slm_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from SLM posture to FM posture."""
        return self._transform_from_sem_to_fm(self._transform_from_slm_to_sem(pos))

    def _transform_from_milling_to_slm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from milling posture to SLM posture."""
        transformed_pos = pos.copy()
        transformed_pos.update(self.get_posture_orientation(Posture.SLM_IMAGING))
        return transformed_pos

    def _transform_from_slm_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from SLM posture to milling posture."""
        transformed_pos = pos.copy()
        transformed_pos.update(self.get_posture_orientation(Posture.MILLING))
        return transformed_pos

    def _transform_from_fib_to_slm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from FIB posture to SLM posture."""
        return self._transform_from_sem_to_slm(self._transform_from_fib_to_sem(pos))

    def _transform_from_slm_to_fib(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from SLM posture to FIB posture."""
        return self._transform_from_sem_to_fib(self._transform_from_slm_to_sem(pos))

    def _transform_from_slm_to_trenching(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from SLM posture to trenching posture."""
        return self._transform_from_sem_to_trenching(self._transform_from_slm_to_sem(pos))

    def _transform_from_trenching_to_slm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from trenching posture to SLM posture."""
        return self._transform_from_sem_to_slm(self._transform_from_trenching_to_sem(pos))

    def _transform_from_slm_to_trenching(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from SLM posture to trenching posture."""
        return self._transform_from_sem_to_trenching(self._transform_from_slm_to_sem(pos))

    def _transform_from_trenching_to_slm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """Transform from trenching posture to SLM posture."""
        return self._transform_from_sem_to_slm(self._transform_from_trenching_to_sem(pos))

    def is_posture_switch_allowed(self, source_posture: Posture, target_posture: Posture) -> bool:
        """
        Check if it is allowed to move from source to target posture. This is a combination of availability of
        transformation matrices between postures and workflow specific restrictions.
        :param source_posture: the source posture
        :param target_posture: the target posture
        :return: whether it is allowed to move from source to target posture
        """
        # Grids are an edge case, since it is basically a movement within the current posture,
        # but we typically allow grid movement when we are at a non-loading and known posture.
        if target_posture in [Posture.GRID_1, Posture.GRID_2] and source_posture not in [Posture.LOADING, Posture.UNKNOWN]:
            return True
        # Always allow to "stay" at the posture
        elif source_posture == target_posture:
            return True
        # It is always accepted to go to the loading position.
        elif target_posture == Posture.LOADING:
            return True
        # From unknown position we never allow moves, except to the loading position, which we handled above.
        elif source_posture == Posture.UNKNOWN:
            return False
        # Check if the hardware or license allows for the posture.
        if target_posture not in self.postures:
            return False
        # For FIB-view FM we only allow to go to and from the milling posture.
        elif source_posture != Posture.MILLING and target_posture == Posture.FIB_VIEW_FM:
            return False
        elif source_posture == Posture.FIB_VIEW_FM and target_posture != Posture.MILLING:
            return False
        elif source_posture == Posture.LOADING:
            if target_posture == Posture.SEM_IMAGING:
                return True
            # When we are at the loading position, we internally work with the SEM imaging source posture
            # to go to the desired target posture
            else:
                source_posture = Posture.SEM_IMAGING

        # Check for availability in posture transforms
        transform_available = bool(
            self._posture_transforms.get(source_posture, {}).get(target_posture, False)
        )
        return transform_available

class MeteorTFS1PostureManager(MeteorPostureManager):
    def __init__(self, microscope):
        super().__init__(microscope)
        # Check required metadata used during switching
        self.required_keys.add(model.MD_POS_COR)
        self.check_stage_metadata(required_keys=self.required_keys)
        self._check_fm_sem_rotation("rz", math.pi)
        if not {"x", "y", "rz", "rx"}.issubset(self.stage.axes):
            raise KeyError("The stage misses 'x', 'y', 'rx' or 'rz' axes")

        # On TFS, the default scan orientation makes the FIB image in Posture.MILLING posture display the
        # closest points at the top, which is not intuitive. So typically, the users apply a scan
        # rotation of 180° (on e-beam and ion-beam)
        self._default_scan_rotation = math.pi  # rad

        # forced conversion to sample-stage axes
        comp = model.getComponent(name="Linked YZ")
        self.pre_tilt = comp.getMetadata()[model.MD_ROTATION_COR]
        self.postures = [Posture.SEM_IMAGING, Posture.FM_IMAGING]
        self._initialise_transformation(axes=["y", "z"], rotation=self.pre_tilt)
        self.create_sample_stage()
        # Update the posture and enforce scan rotation if in a known posture
        self._init_posture()

    def get_target_position(self, target_posture: Posture) -> Dict[str, float]:
        """
        Returns the position that the stage would go to when moving to the provided posture.
        :param target_posture: the target posture representing
        :return: the end position of the stage
        :raises ValueError: if the target position is not supported
        """
        stage_md = self.stage.getMetadata()
        stage_position = self.stage.position.value
        current_posture = self.get_current_posture(stage_position)
        end_pos = None

        if target_posture in (Posture.GRID_1, Posture.GRID_2):
            # Go to grid center: only works if in a supported sample stage posture (ie, not Posture.LOADING, Posture.UNKNOWN...)
            if current_posture not in self.postures:
                raise ValueError(f"Cannot go to grid position from current posture {current_posture}")
            sem_grid_pos = stage_md[model.MD_SAMPLE_CENTERS][target_posture.value]
            sem_grid_pos.update(stage_md[model.MD_FAV_SEM_POS_ACTIVE])
            end_pos = self.to_posture(pos=sem_grid_pos, posture=current_posture)
        elif target_posture == Posture.LOADING:  # Always accept going to loading position from any posture
            end_pos = stage_md[model.MD_FAV_POS_DEACTIVE]
        elif current_posture == Posture.LOADING:
            # If at loading, go to GRID 1 by default
            # Note: all grid positions need to have rx, rz axes to be able to transform
            # this is not the case by default, and needs to be added in the metadata
            sem_grid1_pos = stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_1.value]
            sem_grid1_pos.update(stage_md[model.MD_FAV_SEM_POS_ACTIVE])
            end_pos = self.to_posture(pos=sem_grid1_pos, posture=target_posture)
        elif current_posture == Posture.FM_IMAGING:
            if target_posture in [Posture.SEM_IMAGING, Posture.MILLING, Posture.FIB_IMAGING, Posture.SLM_IMAGING]:
                # Revert to the same Z height as before going to FM (if known)
                deactive_fm_position = stage_md.get(model.MD_FM_POS_SAMPLE_DEACTIVE)
                if deactive_fm_position and "z" in deactive_fm_position:
                    sample_stage_pos = self.to_sample_stage_from_stage_position(stage_position, posture=Posture.FM_IMAGING)
                    sample_stage_pos["z"] = deactive_fm_position["z"]
                    stage_position = self.from_sample_stage_to_stage_position(sample_stage_pos, posture=Posture.FM_IMAGING)
                end_pos = self.to_posture(pos=stage_position, posture=target_posture)

        elif current_posture in (Posture.SEM_IMAGING, Posture.MILLING, Posture.FIB_IMAGING, Posture.FIB_VIEW_FM, Posture.SLM_IMAGING):
            if target_posture in self.postures:
                end_pos = self.to_posture(pos=stage_position, posture=target_posture)

        if end_pos is None:
            raise ValueError("Unknown target position {} when in {}".format(target_posture, current_posture))

        return end_pos

    # Note: this transformation consists of translation of along x and y
    # axes, and 7 degrees rotation around rx, and 180 degree rotation around rz.
    # The rotation angles are constant existing in "FM_POS_ACTIVE" metadata,
    # but the translation are calculated based on the current position and some
    # correction/shifting parameters existing in metadata "FM_POS_ACTIVE".
    # This correction parameters can change every session. They are calibrated
    # at the beginning of each run.
    def _transform_from_sem_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the SEM imaging area to the
        meteor/FM imaging area.
        :param pos: (dict str->float) the initial stage position.
        :return: (dict str->float) the transformed position.
        """
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()
        pos_cor = stage_md[model.MD_POS_COR]
        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]

        # check if the stage positions have rz axes
        if not ("rz" in pos and "rz" in fm_pos_active):
            raise ValueError(f"The stage position does not have rz axis pos={pos}, fm_pos_active={fm_pos_active}")

        # whether we need to rotate around the z axis (180deg)
        has_rz = not isNearPosition(pos, fm_pos_active, {"rz"},
                                    atol_rotation=ATOL_ROTATION_TRANSFORM)

        # NOTE:
        # if we are rotating around the z axis (180deg), we need to flip the x and y axes
        # if we are not rotating around the z axis, we we only need to translate the x and y axes
        # For the rotation case: pos_cor calibration data is multipled by 2x due to historical reasons
        # it is the radius of rotation -> we need the diameter, therefore 2x
        # TODO: remove the 2x multiplication when the calibration data is updated
        if has_rz:
            transformed_pos["x"] = 2 * pos_cor[0] - pos["x"]
            transformed_pos["y"] = 2 * pos_cor[1] - pos["y"]
        else:
            transformed_pos["x"] = pos["x"] + pos_cor[0]
            transformed_pos["y"] = pos["y"] + pos_cor[1]

        transformed_pos.update(fm_pos_active)

        # check if the transformed position is within the FM imaging range
        if not isInRange(transformed_pos, stage_md[model.MD_FM_IMAGING_RANGE], {'x', 'y'}):
            # only log warning, because transforms are used to get current position too
            logging.warning(f"Transformed position {transformed_pos} is outside FM imaging range")

        return transformed_pos

    # Note: this transformation also consists of translation and rotation.
    # The translation is along x and y axes. They are calculated based on
    # the current position and correction parameters which are calibrated every session.
    # The rotation angles are 180 degree around rz axis, and a rotation angle
    # around rx axis which should also be calibrated at the beginning of the run.
    # The rx angle is actually the same as the milling angle.
    def _transform_from_fm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the meteor/FM imaging area
        to the SEM imaging area.
        :param pos: (dict str->float) the initial stage position.
        :return: (dict str->float) the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()
        pos_cor = stage_md[model.MD_POS_COR]
        sem_pos_active = stage_md[model.MD_FAV_SEM_POS_ACTIVE]

        # check if the stage positions have rz axes
        if not ("rz" in pos and "rz" in sem_pos_active):
            raise ValueError(f"The stage position does not have rz axis. pos={pos}, sem_pos_active={sem_pos_active}")

        # whether we need to rotate around the z axis (180deg)
        has_rz = not isNearPosition(pos, sem_pos_active, {"rz"},
                                    atol_rotation=ATOL_ROTATION_TRANSFORM)

        # NOTE:
        # if we are rotating around the z axis (180deg), we need to flip the x and y axes
        # if we are not rotating around the z axis, we we only need to translate the x and y axes
        # For the rotation case: pos_cor calibration data is multipled by 2x due to historical reasons
        # it is the radius of rotation -> we need the diameter, therefore 2x
        # TODO: remove the 2x multiplication when the calibration data is updated
        if has_rz:
            transformed_pos["x"] = 2 * pos_cor[0] - pos["x"]
            transformed_pos["y"] = 2 * pos_cor[1] - pos["y"]
        else:
            transformed_pos["x"] = pos["x"] - pos_cor[0]
            transformed_pos["y"] = pos["y"] - pos_cor[1]

        transformed_pos.update(sem_pos_active)

        # check if the transformed position is within the SEM imaging range
        if not isInRange(transformed_pos, stage_md[model.MD_SEM_IMAGING_RANGE], {'x', 'y'}):
            # only log warning, because transforms are used to get current position too
            logging.warning(f"Transformed position {transformed_pos} is outside SEM imaging range")

        return transformed_pos

    def _switch_posture(self, future, target_posture: Posture):
        """
        Do the actual switching procedure for switch_posture
        :param future: cancellable future of the move
        :param target_posture: target posture
        """
        try:
            # get the metadata
            focus_md = self.focus.getMetadata()
            focus_deactive = focus_md[model.MD_FAV_POS_DEACTIVE]
            focus_active = focus_md[model.MD_FAV_POS_ACTIVE]

            # To hold the ordered sub moves list
            sub_moves = []  # list of tuples (component, position)

            # get the current label
            current_posture = self.get_current_posture()
            if not self.is_posture_switch_allowed(current_posture, target_posture):
                raise ValueError(f"Moving from posture {current_posture} to posture {target_posture} is not allowed.")

            if current_posture == target_posture:
                logging.warning(f"Requested move to the same posture as current: {target_posture}")

            # get the set point position
            current_position = self.stage.position.value
            target_position = self.get_target_position(target_posture)
            slm_engage_index: Optional[int] = None

            # If at some "weird" position, it's quite unsafe. We consider the targets
            # LOADING and SEM_IMAGING safe to go. So if not going there, first pass
            # by SEM_IMAGING and then go to the actual requested position.
            if current_posture == Posture.UNKNOWN:
                logging.warning("Moving stage while current position is unknown.")
                if target_posture not in (Posture.LOADING, Posture.SEM_IMAGING):
                    logging.debug(f"Moving first to {Posture.SEM_IMAGING} position")
                    target_pos_sem = self.get_target_position(Posture.SEM_IMAGING)
                    if not isNearPosition(self.focus.position.value, focus_deactive, self.focus.axes):
                        sub_moves.append((self.focus, focus_deactive))
                    sub_moves = self._append_slm_arm_focus_moves(sub_moves, engage=False)
                    sub_moves.append((self.stage, filter_dict({'x', 'y', 'z'}, target_pos_sem)))
                    sub_moves.append((self.stage, filter_dict({'rx', 'rz'}, target_pos_sem)))

            if target_posture in (Posture.GRID_1, Posture.GRID_2):
                # The current mode doesn't change. Only X/Y/Z should move (typically
                # only X/Y). In the same mode, GRID 1/2, the rx/rz values should not change
                # TODO: probably a better way would be to forbid grid switching if not in SEM/FM imaging posture
                sub_moves.append((self.stage, filter_dict({'x', 'y', 'z'}, target_position)))
                sub_moves.append((self.stage, filter_dict({'rx', 'rz'}, target_position)))
            elif target_posture in (Posture.LOADING, Posture.SEM_IMAGING, Posture.FM_IMAGING, Posture.MILLING, Posture.FIB_IMAGING, Posture.FIB_VIEW_FM, Posture.SLM_IMAGING):
                # Park the focuser for safety
                if not isNearPosition(self.focus.position.value, focus_deactive, self.focus.axes):
                    sub_moves.append((self.focus, focus_deactive))
                sub_moves = self._append_slm_arm_focus_moves(sub_moves, engage=False)

                if (type(self) == MeteorTFS1PostureManager):
                    if current_posture == Posture.SEM_IMAGING and target_posture == Posture.FM_IMAGING:
                        # NOTE: with TFS1, no distinction was made between SEM and MILL positions, and these
                        # were dynamically updated based on the current SEM position when switching to FM,
                        # and used to restore the same position when switching back from FM -> SEM.
                        # From TFS3, there is a separate Posture.MILLING position, so the SEM position has really a
                        # fixed rotation and tilt.
                        self.stage.updateMetadata({model.MD_FAV_SEM_POS_ACTIVE: {'rx': current_position['rx'],
                                                                                 'rz': current_position['rz']}})
                    # Move translation axes, then rotational ones
                    sub_moves.append((self.stage, filter_dict({'x', 'y', 'z'}, target_position)))
                    sub_moves.append((self.stage, filter_dict({'rx', 'rz'}, target_position)))

                elif (type(self) == MeteorTFS3PostureManager):
                    stage_md = self.stage.getMetadata()
                    md_calib = stage_md[model.MD_CALIB]
                    # If the CALIB has z_low defined, use a safer choreography, which first moves the
                    # stage down before doing the rest of the moves. The only drawback is that this
                    # safe Z depends on the microscope type, and some older microscopes (eg, some Aquilos)
                    # detect such "out-of-reach" moves as "unsafe" and block them. So for compatibility,
                    # the default is to move directly.

                    if (current_posture in [Posture.SEM_IMAGING, Posture.MILLING, Posture.FIB_IMAGING]
                      and target_posture == Posture.FM_IMAGING
                     ):
                        # Store the Z position, for recovery when going back to SEM.
                        # We record it by computing its projection in FM sample coordinates, without the fixed plane
                        # correction. As Z is the same for SEM, Milling or FIB, and it's fine to just use SEM to Meteor
                        # for all occasions.
                        target_pos_unfixed = self._transform_from_sem_to_fm(current_position, fix_fm_plane=False)
                        sample_stage_pos = self.to_sample_stage_from_stage_position(target_pos_unfixed, posture=Posture.FM_IMAGING)
                        sample_stage_pos = {"z": sample_stage_pos["z"]}  # Drop x and y, to make clear only z is used
                        self.stage.updateMetadata({model.MD_FM_POS_SAMPLE_DEACTIVE: sample_stage_pos})

                        if "z_low" in md_calib:
                            # Stage switching based on Hydra Bio TFS assessment
                            # move lower than 27 mm (z_low)
                            # move r and t
                            # move x and y
                            # move all to final position
                            z_low: float = md_calib.get("z_low")  # safe z to achieve before switching to SEM posture
                            sub_moves.append((self.stage, {"z": z_low}))
                            sub_moves.append((self.stage, filter_dict({'rx', 'rz'}, target_position)))
                            sub_moves.append((self.stage, filter_dict({'x', 'y'}, target_position)))
                            sub_moves.append((self.stage, target_position))  # Only moves the Z back
                        else:
                            # Old-style choreography, less safe, but doesn't get blocked by "safety" checks
                            sub_moves.append((self.stage, filter_dict({'x', 'y', 'z'}, target_position)))
                            sub_moves.append((self.stage, filter_dict({'rx', 'rz'}, target_position)))
                    elif (current_posture == Posture.FM_IMAGING
                          and target_posture in [Posture.SEM_IMAGING, Posture.MILLING, Posture.FIB_IMAGING]):
                        if "z_low" in md_calib:
                            # Stage switching based on Hydra Bio TFS assessment
                            # If current z is more than safe value, move it to safe z value else skip it.
                            # move x and y
                            # move all to final position
                            z_low: float = md_calib.get("z_low")  # safe z to achieve before switching to SEM posture
                            if current_position["z"] > z_low:
                                sub_moves.append((self.stage, {"z": z_low}))
                            sub_moves.append((self.stage, filter_dict({'x', 'y'}, target_position)))
                            sub_moves.append((self.stage, target_position))
                        else:
                            # Old-style choreography, less safe, but doesn't get blocked by "safety" checks
                            sub_moves.append((self.stage, filter_dict({'x', 'y', 'z'}, target_position)))
                            sub_moves.append((self.stage, filter_dict({'rx', 'rz'}, target_position)))
                    else:  # Direct move between postures near SEM or near FM
                        sub_moves.append((self.stage, target_position))

                if target_posture in FM_POSTURES:
                    # Engage the focuser
                    sub_moves.append((self.focus, focus_active))
                elif target_posture == Posture.SLM_IMAGING:
                    slm_engage_index = len(sub_moves)
                    # Engage the SLM lens and focus as last move
                    sub_moves = self._append_slm_arm_focus_moves(sub_moves, engage=True)
            else:
                raise ValueError(f"Unsupported move to target {target_posture}")

            # run the moves
            logging.info("Moving from position {} to position {}.".format(current_posture, target_posture))
            for index, (component, sub_move) in enumerate(sub_moves):
                if slm_engage_index is not None and index == slm_engage_index:
                    self._reference_slm_axes_before_engage(future)
                self._run_sub_move(future, component, sub_move)
        except CancelledError:
            logging.info("CryoSwitchSamplePosition cancelled.")
        except Exception:
            logging.exception("Failure to move to {} position.".format(target_posture))
            raise
        finally:
            try:
                self._update_posture(self.stage.position.value)
                self._enforce_scan_rotation(self.current_posture.value)
            except Exception as e:
                logging.warning("Failed to update posture after move: %s", e)

            with future._task_lock:
                if future._task_state == CANCELLED:
                    raise CancelledError()
                future._task_state = FINISHED


class MeteorTFS3PostureManager(MeteorTFS1PostureManager):
    def __init__(self, microscope):
        MeteorPostureManager.__init__(self, microscope)
        stage_md = self.stage.getMetadata()
        # Check required metadata used during switching
        self.required_keys.add(model.MD_CALIB)
        self.check_stage_metadata(required_keys=self.required_keys)
        required_calib = {model.MD_SAMPLE_PRE_TILT, "dx", "dy"}
        # Note: when use_linked_sem_focus_compensation is set, "SEM-Eucentric-Focus" can be defined,
        # but it has a default value, so it is never required.
        self.check_calib_data(required_calib)
        if not {"x", "y", "rz", "rx"}.issubset(self.stage.axes):
            raise KeyError("The stage misses 'x', 'y', 'rx' or 'rz' axes")

        # On TFS, the default scan orientation makes the FIB image in Posture.MILLING posture display the
        # closest points at the top, which is not intuitive. So typically, the users apply a scan
        # rotation of 180° (on e-beam and ion-beam)
        self._default_scan_rotation = math.pi  # rad

        self.postures = [Posture.SEM_IMAGING, Posture.FM_IMAGING]
        # These positions are "optional", and only used with Odemis advanced
        if ODEMIS_ADVANCED_FLAG:
            if self._slm_available:
                self.postures.append(Posture.SLM_IMAGING)
            if model.MD_FAV_MILL_POS_ACTIVE in stage_md:
                self.postures.append(Posture.MILLING)
            if model.MD_FAV_FIB_POS_ACTIVE in stage_md:
                self.postures.append(Posture.FIB_IMAGING)
            if model.MD_FAV_MILL_POS_ACTIVE in stage_md and self.has_fib_view_fm_objective:
                self.postures.append(Posture.FIB_VIEW_FM)

        # Hack warning: during initialization of the transforms, the offset is computed by calling
        # to_posture(), which calls _transform_from_sem_to_fm() for the SEM->FM transform. If
        # MD_FM_POS_SAMPLE_ACTIVE is already present, the fix_fm_plane logic is triggered, which
        # uses the sample plane transformations, which aren't fully initialized yet. This can cause
        # an incorrect offset computation, and eventually an incorrect movement to FM.
        # To avoid this, we temporarily set to_posture() to not use the fix_fm_plane logic.
        _transform_from_sem_to_fm_no_fix_fm = functools.partial(self._transform_from_sem_to_fm, fix_fm_plane=False)
        self._posture_transforms[Posture.SEM_IMAGING][Posture.FM_IMAGING] = _transform_from_sem_to_fm_no_fix_fm
        self._initialise_transformation(axes=["y", "z"], rotation=self.pre_tilt)
        self.create_sample_stage()
        # Reset to the standard function (with fixed FM plane)
        self._posture_transforms[Posture.SEM_IMAGING][Posture.FM_IMAGING] = self._transform_from_sem_to_fm

        # If there is no known fixed sample z for FM, compute it here and store it for later use
        if not stage_md.get(model.MD_FM_POS_SAMPLE_ACTIVE):
            # For FM imaging, fix the imaging plane so that all features always lie on the same plane.
            # Pick a sane default for the sample stage z using grid 1.
            sem_grid1_pos = dict(stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_1.value])
            sem_grid1_pos.update(stage_md[model.MD_FAV_SEM_POS_ACTIVE])
            sem_grid1_pos_fm = self._transform_from_sem_to_fm(sem_grid1_pos, fix_fm_plane=False)
            fixed_fm_sample = self.to_sample_stage_from_stage_position(sem_grid1_pos_fm, posture=Posture.FM_IMAGING)
            fixed_fm_sample = {"z": fixed_fm_sample["z"]}  # Drop x and y, to make clear only z is used
            self.stage.updateMetadata({model.MD_FM_POS_SAMPLE_ACTIVE: fixed_fm_sample})

        # Update the posture and enforce scan rotation if in a known posture
        self._init_posture()

    def _transform_from_sem_to_fm(self, pos: Dict[str, float], fix_fm_plane: bool = True) -> Dict[str, float]:
        """
        Transforms the current stage position from the SEM imaging area to the meteor/FM imaging area.
        :param pos: the initial stage position.
        :param fix_fm_plane: If True, maintains a consistent FM imaging plane by keeping the z-coordinate
            in sample-stage space constant. It uses the z value stored in MD_FM_POS_SAMPLE_ACTIVE.
            If False, performs direct transformation without z-adjustment.
        :return: the transformed position.
        """
        # NOTE: this transform now always rotates around the z axis (180deg)
        # for pure translation, use FIB -> FM transform
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()
        md_calib = stage_md[model.MD_CALIB]
        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]
        fm_sample_pos_active = stage_md.get(model.MD_FM_POS_SAMPLE_ACTIVE)

        # check if the stage positions have rz axes
        if not ("rz" in pos and "rz" in fm_pos_active):
            raise ValueError(f"The stage position does not have rz axis pos={pos}, fm_pos_active={fm_pos_active}")

        transformed_pos["x"] = md_calib["dx"] - pos["x"]
        transformed_pos["y"] = md_calib["dy"] - pos["y"]
        transformed_pos.update(fm_pos_active)

        if fix_fm_plane and fm_sample_pos_active and "z" in fm_sample_pos_active:
            sample_stage_pos = self.to_sample_stage_from_stage_position(transformed_pos, posture=Posture.FM_IMAGING)
            sample_stage_pos["z"] = fm_sample_pos_active["z"]
            transformed_pos = self.from_sample_stage_to_stage_position(sample_stage_pos, posture=Posture.FM_IMAGING)

        return transformed_pos

    def _transform_from_fm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the meteor/FM imaging area
        to the SEM imaging area.
        :param pos: (dict str->float) the initial stage position.
        :return: (dict str->float) the transformed stage position.
        """
        # NOTE: this transform now always rotates around the z axis (180deg)
        # for pure translation, use FM -> FIB transform
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()
        md_calib = stage_md[model.MD_CALIB]
        sem_pos_active = stage_md[model.MD_FAV_SEM_POS_ACTIVE]

        # check if the stage positions have rz axes
        if not ("rz" in pos and "rz" in sem_pos_active):
            raise ValueError(f"The stage position does not have rz axis. pos={pos}, sem_pos_active={sem_pos_active}")

        transformed_pos["x"] = md_calib["dx"] - pos["x"]
        transformed_pos["y"] = md_calib["dy"] - pos["y"]
        transformed_pos.update(sem_pos_active)

        return transformed_pos

    def _transform_from_fib_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the FIB imaging area to the
        meteor/FM imaging area.
        :param pos: (dict str->float) the initial stage position.
        :return: (dict str->float) the transformed position.
        """
        # TODO: check this is correct
        return self._transform_from_sem_to_fm(self._transform_from_fib_to_sem(pos))

    def _transform_from_fm_to_fib(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the meteor/FM imaging area to the FIB imaging area.
        :param pos: (dict str->float) the initial stage position.
        :return: (dict str->float) the transformed stage position.
        """
        # TODO: check this is correct
        return self._transform_from_sem_to_fib(self._transform_from_fm_to_sem(pos))

    def _transform_from_sem_to_fib(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from SEM imaging to the FIB imaging area.
        :param pos: (dict str->float) the initial stage position.
        :return: (dict str->float) the transformed stage position.
        """
        # NOTE: This should be a compucentric rotation. need to translate around rotation centre
        transformed_pos = pos.copy()
        fib_pos_active = self.get_posture_orientation(Posture.FIB_IMAGING)
        transformed_pos.update(fib_pos_active)

        # invert x,y for compucentric rotation (rotation centered at 0,0)
        transformed_pos["x"] = -transformed_pos["x"]
        transformed_pos["y"] = -transformed_pos["y"]
        return transformed_pos

    def _transform_from_fib_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from FIB imaging to the SEM imaging area.
        :param pos: (dict str->float) the initial stage position.
        :return: (dict str->float) the transformed stage position.
        """
        # NOTE: This should be a compucentric rotation. need to translate around rotation centre
        transformed_pos = pos.copy()
        fib_pos_active = self.get_posture_orientation(Posture.SEM_IMAGING)
        transformed_pos.update(fib_pos_active)

        # invert x,y for compucentric rotation (rotation centered at 0,0)
        transformed_pos["x"] = -transformed_pos["x"]
        transformed_pos["y"] = -transformed_pos["y"]

        return transformed_pos

    def _transform_from_fib_view_fm_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib-view fm to the milling imaging area.
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        md_calib = stage_md[model.MD_CALIB]
        rx_milling = self.get_posture_orientation(Posture.MILLING)["rx"]

        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]
        # check if the stage positions have rz axes
        if not ("rz" in pos and "rz" in fm_pos_active):
            raise ValueError(f"The stage position does not have rz axis pos={pos}, fm_pos_active={fm_pos_active}")

        transformed_pos = {
            "x": pos["x"] - md_calib["dx"],
            "y": pos["y"] - md_calib["dy"],
            "z": pos["z"],
            "rx": rx_milling,
            "rz": pos["rz"],
        }
        return transformed_pos

    def _transform_from_milling_to_fib_view_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to fib-view fm imaging area.
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        md_calib = stage_md[model.MD_CALIB]
        rx_fib_view_fm = self.get_posture_orientation(Posture.FIB_VIEW_FM)["rx"]

        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]
        # check if the stage positions have rz axes
        if not ("rz" in pos and "rz" in fm_pos_active):
            raise ValueError(f"The stage position does not have rz axis pos={pos}, fm_pos_active={fm_pos_active}")

        transformed_pos = {
            "x": pos["x"] + md_calib["dx"],
            "y": pos["y"] + md_calib["dy"] ,
            "z": pos["z"],
            "rx": rx_fib_view_fm,
            "rz": pos["rz"],
        }
        return transformed_pos

    def _transform_from_chamber_to_stage(self, shift: Dict[str, float]) -> Dict[str, float]:
        """Transform the shift from chamber to stage bare coordinates.
        Used for moving the stage vertically in the chamber.
        :param shift: The shift to be transformed
        :return: The transformed shift
        """
        # get the shift values
        dx = shift.get("x", 0)
        pdz = shift.get("z", 0)

        # calculate axis components
        theta = self.stage.position.value["rx"] # tilt, in radians
        dy = pdz * math.sin(theta)
        dz = pdz / math.cos(theta)
        vshift = {"x": dx, "y": dy, "z": dz}
        logging.debug(f"transforming from chamber to stage-bare, vshift: {vshift}, theta: {theta}, initial shift: {shift}")
        return vshift


class MeteorZeiss1PostureManager(MeteorPostureManager):
    def __init__(self, microscope):
        super().__init__(microscope)
        # Check required metadata used during switching
        required_keys_zeiss1 = {'x', 'y', 'm', 'z', 'z_ct', 'dx', 'dy'}
        self.required_keys.add(model.MD_CALIB)
        self.check_stage_metadata(self.required_keys)
        self._check_fm_sem_rotation("rm", math.pi)
        self.check_calib_data(required_keys_zeiss1)
        if not {"x", "y", "m", "z", "rx", "rm"}.issubset(self.stage.axes):
            missed_axes = {'x', 'y', 'm', 'z', 'rx', 'rm'} - self.stage.axes.keys()
            raise KeyError("The stage misses %s axes" % missed_axes)
        self.fib_column_tilt = ZEISS_FIB_COLUMN_TILT

        self._default_scan_rotation = math.pi  # rad

        if self.pre_tilt is None: # pre-tilt not available in the stage calib metadata
            # First version of the microscope file had it hard-coded on the Linked YM wrapper component
            comp = model.getComponent(name="Linked YM")
            self.pre_tilt = comp.getMetadata()[model.MD_ROTATION_COR]

        self.postures = [Posture.SEM_IMAGING, Posture.FM_IMAGING]
        # Automatic conversion to sample-stage axes
        self._initialise_transformation(axes=["y", "m"], rotation=self.pre_tilt)
        self.create_sample_stage()
        # Update the posture and enforce scan rotation if in a known posture
        self._init_posture()

    def from_sample_stage_to_stage_position(self, pos: Dict[str, float]) -> Dict[str, float]:
        new_pos = super().from_sample_stage_to_stage_position(pos)
        # No knowledge about "z", so just copy it. As it's the same posture, it should be correct
        new_pos["z"] = self.stage.position.value["z"]
        return new_pos

    def check_calib_data(self, required_keys: set):
        """
        Checks the keys in the stage metadata MD_CALIB.
        :param required_keys : A set of keys that must be present in the MD_CALIB metadata.
        :raises ValueError: if the metadata does not have all required keys.
        """
        # Check for unique keys in the given metadata
        stage_md = self.stage.getMetadata()
        calibrated_md = stage_md[model.MD_CALIB]
        if not required_keys.issubset(calibrated_md.keys()):
            missing_keys = required_keys - calibrated_md.keys()
            raise ValueError(f"Stage metadata {model.MD_CALIB} is missing the following required keys: {missing_keys}.")

    def get_target_position(self, target_posture: Posture) -> Dict[str, float]:
        """
        Returns the position that the stage would go to.
        :param target_posture: the target posture
        :return: the end position of the stage
        :raises ValueError: if the target position is not supported
        """
        stage_md = self.stage.getMetadata()
        current_position = self.get_current_posture()
        end_pos = None

        if target_posture == Posture.LOADING:
            end_pos = stage_md[model.MD_FAV_POS_DEACTIVE]
        elif current_position in [Posture.LOADING, Posture.SEM_IMAGING]:
            if target_posture in [Posture.SEM_IMAGING, Posture.GRID_1]:
                # if at loading, and sem is pressed, choose grid1 by default
                sem_grid1_pos = stage_md[model.MD_FAV_SEM_POS_ACTIVE]  # get the base
                sem_grid1_pos.update(stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_1.value])
                end_pos = sem_grid1_pos
            elif target_posture == Posture.GRID_2:
                sem_grid2_pos = stage_md[model.MD_FAV_SEM_POS_ACTIVE]
                sem_grid2_pos.update(stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_2.value])
                end_pos = sem_grid2_pos
            elif target_posture == Posture.FM_IMAGING:
                if current_position == Posture.LOADING:
                    # if at loading and fm is pressed, choose grid1 by default
                    sem_grid1_pos = stage_md[model.MD_FAV_SEM_POS_ACTIVE]
                    sem_grid1_pos.update(stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_1.value])
                    fm_target_pos = self._transform_from_sem_to_fm(sem_grid1_pos)
                elif current_position == Posture.SEM_IMAGING:
                    fm_target_pos = self._transform_from_sem_to_fm(self.stage.position.value)
                end_pos = fm_target_pos
        elif current_position == Posture.FM_IMAGING:
            if target_posture == Posture.GRID_1:
                sem_grid1_pos = stage_md[model.MD_FAV_SEM_POS_ACTIVE]  # get the base
                sem_grid1_pos.update(stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_1.value])
                end_pos = self._transform_from_sem_to_fm(sem_grid1_pos)
            elif target_posture == Posture.GRID_2:
                sem_grid2_pos = stage_md[model.MD_FAV_SEM_POS_ACTIVE]
                sem_grid2_pos.update(stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_2.value])
                end_pos = self._transform_from_sem_to_fm(sem_grid2_pos)
            elif target_posture == Posture.SEM_IMAGING:
                end_pos = self._transform_from_fm_to_sem(self.stage.position.value)

        if end_pos is None:
            raise ValueError("Unknown target position {} when in {}".format(target_posture, current_position))

        return end_pos

    # Note: this transformation consists of translation and rotation.
    # The translations are along the x, y and m axes. They are calculated based on
    # the current position and some calibrated values existing in metadata "CALIB".
    # The rotations are 180 degree around the rm axis, and a calibrated angle around the rx axis.
    # These angles exist in the metadata "FM_POS_ACTIVE".
    def _transform_from_sem_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the SEM imaging area to the
        meteor/FM imaging area.
        :param pos: (dict str->float) the current stage position.
        :return: (dict str->float) the transformed position.
        """
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()

        # Call out calibrated values and stage tilt and rotation angles
        calibrated_values = stage_md[model.MD_CALIB]
        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]
        sem_pos_active = stage_md[model.MD_FAV_SEM_POS_ACTIVE]

        # Define values that are used more than once
        try:
            rx_sem = pos["rx"]  # Current tilt angle (can differ per point of interest)
            z = pos["z"]
        except KeyError:
            raise KeyError(f"The stage position does not have rx or z axis. pos={pos}")

        rx_fm = fm_pos_active["rx"]  # Calibrated tilt angle, for imaging perpendicular to objective
        b_0 = z - calibrated_values["z_ct"]
        x_0 = calibrated_values["x"]
        y_0 = calibrated_values["y"]
        m_0 = calibrated_values["m"]

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position, at the SEM position stage tilt
        sem_reference_pos_x = x_0
        sem_reference_pos_y = y_0 + b_0 * math.sin(rx_sem)
        sem_reference_pos_m = m_0 + b_0 * (math.cos(rx_sem) - 1)

        # Calculate the equivalent coordinates of the calibrated position, at the FM position
        fm_reference_pos_x = x_0 + calibrated_values["dx"]
        fm_reference_pos_y = y_0 + calibrated_values["dy"] + b_0 * math.sin(rx_fm)
        fm_reference_pos_m = m_0 + b_0 * (math.cos(rx_fm) - 1)

        # Use the above reference positions to calculate the equivalent coordinates of the point of interest,
        # at the FM position.
        # Note that the 180-degree rotation is taken care of by swapping the +/- signs for x and y (wrt the m equation).
        transformed_pos["x"] = fm_reference_pos_x + (sem_reference_pos_x - pos["x"])
        transformed_pos["y"] = fm_reference_pos_y + (sem_reference_pos_y - pos["y"])
        transformed_pos["m"] = fm_reference_pos_m + (pos["m"] - sem_reference_pos_m)

        # Update the angles to the FM position angles
        transformed_pos.update(fm_pos_active)

        # Return transformed_pos (containing the new x, y, m, rx, rm coordinates, as well as the unchanged z coordinate)
        return transformed_pos

    # Note: this transformation consists of translation and rotation.
    # The translations are along the x, y and m axes. They are calculated based on
    # the current position and some calibrated values existing in metadata "CALIB".
    # The rotations are 180 degree around the rm axis, and a calibrated angle around the rx axis.
    # These angles exist in the metadata "FM_POS_ACTIVE" and "SEM_POS_ACTIVE".
    def _transform_from_fm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the meteor/FM imaging area
        to the SEM imaging area.
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()

        # Call out calibrated values and stage tilt and rotation angles
        calibrated_values = stage_md[model.MD_CALIB]
        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]
        sem_pos_active = stage_md[model.MD_FAV_SEM_POS_ACTIVE]

        # Define values that are used more than once
        rx_sem = sem_pos_active["rx"]
        rx_fm = fm_pos_active["rx"]
        b_0 = pos["z"] - calibrated_values["z_ct"]
        x_0 = calibrated_values["x"]
        y_0 = calibrated_values["y"]
        m_0 = calibrated_values["m"]

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position, at the SEM position stage tilt
        sem_ref_pos_x = x_0
        sem_ref_pos_y = y_0 + b_0 * math.sin(rx_sem)
        sem_ref_pos_m = m_0 + b_0 * (math.cos(rx_sem) - 1)

        # Calculate the equivalent coordinates of the calibrated position, at the FM position
        fm_ref_pos_x = x_0 + calibrated_values["dx"]
        fm_ref_pos_y = y_0 + calibrated_values["dy"] + b_0 * math.sin(rx_fm)
        fm_ref_pos_m = m_0 + b_0 * (math.cos(rx_fm) - 1)

        # Use the above reference positions to calculate the equivalent coordinates of the point of interest,
        # at the FM position.
        # Note that the 180-degree rotation is taken care of by swapping the +/- signs for x and y (wrt the m equation).
        transformed_pos["x"] = sem_ref_pos_x + (fm_ref_pos_x - pos["x"])
        transformed_pos["y"] = sem_ref_pos_y + (fm_ref_pos_y - pos["y"])
        transformed_pos["m"] = sem_ref_pos_m + (pos["m"] - fm_ref_pos_m)

        # Update the angles to the FM position angles
        transformed_pos.update(sem_pos_active)

        # Return transformed_pos (containing the new x, y, m, rx, rm coordinates, as well as the unchanged z coordinate)
        return transformed_pos

    def _switch_posture(self, future, target_posture: Posture):
        try:
            focus = model.getComponent(role='focus')
            stage = model.getComponent(role='stage-bare')
            # get the meta data
            focus_md = focus.getMetadata()
            focus_deactive = focus_md[model.MD_FAV_POS_DEACTIVE]
            focus_active = focus_md[model.MD_FAV_POS_ACTIVE]
            # To hold the ordered sub moves list
            sub_moves = []  # list of tuples (component, position)

            # get the current label
            current_posture = self.get_current_posture()

            # get the set point position
            target_position = self.get_target_position(target_posture)

            # If at some "weird" position, it's quite unsafe. We consider the targets
            # LOADING and SEM_IMAGING safe to go. So if not going there, first pass
            # by SEM_IMAGING and then go to the actual requested position.
            if current_posture == Posture.UNKNOWN:
                logging.warning("Moving stage while current position is unknown.")
                if target_posture not in (Posture.LOADING, Posture.SEM_IMAGING):
                    logging.debug("Moving first to SEM_IMAGING position")
                    target_pos_sem = self.get_target_position(Posture.SEM_IMAGING)
                    if not isNearPosition(focus.position.value, focus_deactive, focus.axes):
                        sub_moves.append((focus, focus_deactive))
                    sub_moves.append((stage, filter_dict({'z', 'm'}, target_pos_sem)))
                    sub_moves.append((stage, filter_dict({'x', 'y', 'rm'}, target_pos_sem)))
                    sub_moves.append((stage, filter_dict({'rx'}, target_pos_sem)))

            if target_posture in (Posture.GRID_1, Posture.GRID_2):
                # The current mode doesn't change.
                sub_moves.append((stage, filter_dict({'x', 'y', 'm', 'z'}, target_position)))
                sub_moves.append((stage, filter_dict({'rx', 'rm'}, target_position)))

            elif target_posture in (Posture.LOADING, Posture.SEM_IMAGING, Posture.FM_IMAGING):
                # Park the focuser for safety
                if not isNearPosition(focus.position.value, focus_deactive, focus.axes):
                    sub_moves.append((focus, focus_deactive))

                if target_posture == Posture.LOADING:
                    # TODO lower the z position
                    sub_moves.append((stage, filter_dict({'z', 'm'}, target_position)))
                    sub_moves.append((stage, filter_dict({'x', 'y', 'rm'}, target_position)))
                    sub_moves.append((stage, filter_dict({'rx'}, target_position)))
                    # TODO increase the z position
                if target_posture == Posture.SEM_IMAGING:
                    # when switching from FM to SEM
                    # move in the following order
                    sub_moves.append((stage, filter_dict({'rx', 'rm', 'x', 'y', 'm', 'z'}, target_position)))
                if target_posture == Posture.FM_IMAGING:

                    if current_posture == Posture.LOADING:
                        # In practice, the user will not go directly from LOADING to FM_IMAGING
                        # but will go through SEM_IMAGING first. But just in case, we handle the case
                        # where the current position is LOADING and the target is FM_IMAGING, do the following:
                        # First switch from Loading to SEM_IMAGING
                        sem_int_posit = self.get_target_position(Posture.SEM_IMAGING)
                        sub_moves.append((stage, filter_dict({'rx'}, sem_int_posit)))
                        sub_moves.append((stage, filter_dict({'rm', 'x', 'y'}, sem_int_posit)))
                        sub_moves.append((stage, filter_dict({'m', 'z'}, sem_int_posit)))
                        # Then switch the stage from SEM_IMAGING to FM_IMAGING
                        sub_moves.append((stage, filter_dict({'m', 'z'}, target_position)))
                        sub_moves.append((stage, filter_dict({'y', 'x', 'rm'}, target_position)))
                        sub_moves.append((stage, filter_dict({'rx'}, target_position)))

                    if current_posture == Posture.SEM_IMAGING:
                        # save rotation and tilt in SEM before switching to FM imaging
                        # to restore rotation and tilt while switching back from FM -> SEM
                        current_value = self.stage.position.value
                        self.stage.updateMetadata({model.MD_FAV_SEM_POS_ACTIVE: {'rx': current_value['rx'],
                                                                                 'rm': current_value['rm']}})
                        # when switching from SEM to FM
                        # move in the following order :
                        sub_moves.append((stage, filter_dict({'rx', 'rm', 'x', 'y', 'm', 'z'}, target_position)))

                    # Engage the focuser
                    sub_moves.append((focus, focus_active))
            else:
                raise ValueError(f"Unsupported move to target {target_posture}")

            # run the moves
            logging.info("Moving from position {} to position {}.".format(current_posture, target_posture))
            for component, sub_move in sub_moves:
                self._run_sub_move(future, component, sub_move)

        except CancelledError:
            logging.info("CryoSwitchSamplePosition cancelled.")
        except Exception:
            logging.exception("Failure to move to {} position.".format(target_posture))
            raise
        finally:
            try:
                self._update_posture(self.stage.position.value)
                self._enforce_scan_rotation(self.current_posture.value)
            except Exception as e:
                logging.warning("Failed to update posture after move: %s", e)

            with future._task_lock:
                if future._task_state == CANCELLED:
                    raise CancelledError()
                future._task_state = FINISHED

# Extra Z margin, to be certain no intermediary move can cause a collision during posture switch
TESCAN_SAFETY_Z_MARGIN = 7e-3  # m


class MeteorTescan1PostureManager(MeteorPostureManager):
    def __init__(self, microscope):
        super().__init__(microscope)
        stage_md = self.stage.getMetadata()
        # Check required metadata used during switching
        required_keys_tescan1 = {"x_0", "y_0", "z_ct", "dx", "dy", "b_y"}
        self.required_keys.add(model.MD_CALIB)
        self.check_stage_metadata(self.required_keys)
        self._check_fm_sem_rotation("rz", math.pi)
        self.check_calib_data(required_keys_tescan1)
        if not {"x", "y", "z", "rx", "rz"}.issubset(self.stage.axes):
            missed_axes = {'x', 'y', 'z', 'rx', 'rz'} - self.stage.axes.keys()
            raise KeyError("The stage misses %s axes" % missed_axes)
        self.fib_column_tilt = TESCAN_FIB_COLUMN_TILT
        self._default_scan_rotation = math.pi  # rad

        if self.pre_tilt is None: # pre-tilt not available in the stage calib metadata
            # First version of the microscope file had it hard-coded on the Linked YM wrapper component
            # Y/Z axes are not perpendicular. The angle depends on rx (if rx==0°, they are perpendicular)
            # To compensate for this, we use shear and scale.
            comp = model.getComponent(name="Linked YZ")
            self.pre_tilt = comp.getMetadata()[model.MD_ROTATION_COR]
        self.fm_column_tilt = self.pre_tilt + stage_md.get(model.MD_FAV_FM_POS_ACTIVE)["rx"]

        # Get shutter VA if available on the e-beam scanner
        self.shutter = None
        try:
            scanner = model.getComponent(role='e-beam')
            self.shutter = getattr(scanner, 'shutter', None)
        except LookupError:
            pass

        # Automatic conversion to sample-stage axes
        self.postures = [Posture.SEM_IMAGING, Posture.FM_IMAGING]
        # The milling-related postures are only available with Odemis advanced
        if ODEMIS_ADVANCED_FLAG:
            if self._slm_available:
                self.postures.append(Posture.SLM_IMAGING)
            if model.MD_FAV_MILL_POS_ACTIVE in stage_md:
                self.postures.append(Posture.MILLING)
                self.postures.append(Posture.TRENCHING)
            if model.MD_FAV_MILL_POS_ACTIVE in stage_md and self.has_fib_view_fm_objective:
                self.postures.append(Posture.FIB_VIEW_FM)

        self.linked_axes = ["y", "z"]
        # The setter of self.milling_angle sets the milling angle metadata, which is used to update the transformation parameters.
        self.milling_angle.subscribe(self._initialise_transformation, init=True)
        self.create_sample_stage()

        # Update the posture and enforce scan rotation if in a known posture
        self._init_posture()

    def _initialise_transformation(self, angle):
        """
        Initializes the transformation parameters that allows conversion between stage-bare and sample plane.
        """
        self._axes_dep = {"x": self.linked_axes[0], "y": self.linked_axes[1]}  # TODO: Should be called y, z... or even better: also take x as first axis
        self._update_conversion(self.pre_tilt)
        self._initialise_offset()

    def _update_conversion(self,
                           pre_tilt: float,
                           ):
        """
        Computes transformation parameters based on the given metadata to allow conversion
        stage-bare and sample plane.
        NOTE: transformations are defined as sample stage -> stage bare
        the inverse transformation is used for stage bare -> sample stage
        :param pre_tilt: pre-tilt in radians, rotation from sample plane to stage
        """
        tf_id = numpy.eye(3)
        tf_reverse = -tf_id  # The Tescan stage convention is opposite of Odemis so inverse the direction of the XYZ axis.
        tf_rz_180, _ = get_rotation_transforms(rz=math.pi)

        # Compensate for the scan rotation (around Z)
        sr = self._get_sem_imaging_scan_rotation()
        tf_sr, _ = get_rotation_transforms(rz=-sr)

        # FM imaging
        stage_md = self.stage.getMetadata()

        rx_fm = stage_md[model.MD_FAV_FM_POS_ACTIVE]["rx"]
        tf_tilt = self._get_tilt_transformation(pre_tilt, rx_fm)
        # The stage rz is 180° opposite of the SEM imaging, which compensates for the stage convention to
        # be opposite of Odemis. So no need to "reverse" the XYZ axes.
        # Only the other hand, although the scan rotation has no direct effect on the FM image, in
        # practice, the camera image is also "transposed" to match the SEM image orientation, in the
        # microscope file. So also need to apply the scan rotation here.
        tf_fm = tf_tilt @ tf_sr
        tf_fm_inv = numpy.linalg.inv(tf_fm)

        rx_sem = stage_md[model.MD_FAV_SEM_POS_ACTIVE]["rx"]
        # The stage rz is 180° opposite of the FM imaging => -pre_tilt
        tf_tilt = self._get_tilt_transformation(-pre_tilt, rx_sem)
        tf_sem = tf_reverse @ tf_tilt @ tf_sr
        tf_sem_inv = numpy.linalg.inv(tf_sem)

        tf_fib_im = tf_sem @ tf_rz_180
        tf_fib_im_inv = numpy.linalg.inv(tf_fib_im)

        if model.MD_FAV_MILL_POS_ACTIVE in stage_md:
            rx_mill = self.calculate_stage_tilt(posture=Posture.MILLING)
            # Scan rotation and pre-tilt are the same as in SEM imaging, so can reuse tf_sr
            tf_tilt = self._get_tilt_transformation(-pre_tilt, rx_mill)
            tf_mill = tf_reverse @ tf_tilt @ tf_sr

            rx_fib_view_fm = self.calculate_stage_tilt(posture=Posture.FIB_VIEW_FM)

            tf_tilt = self._get_tilt_transformation(-pre_tilt, rx_fib_view_fm)
            tf_fib_view_fm = tf_reverse @ tf_tilt @ tf_sr
        else:
            tf_mill = tf_id
            tf_fib_view_fm = tf_id

        if self._slm_available:
            rx_slm = self.get_posture_orientation(Posture.SLM_IMAGING)["rx"]
            tf_tilt = self._get_tilt_transformation(-pre_tilt, rx_slm)
            tf_slm = tf_reverse @ tf_tilt @ tf_sr
        else:
            tf_slm = tf_id

        tf_mill_inv = numpy.linalg.inv(tf_mill)
        tf_fib_view_fm_inv = numpy.linalg.inv(tf_fib_view_fm)
        tf_slm_inv = numpy.linalg.inv(tf_slm)

        logging.debug(f"tf_matrix: {tf_fm}, tf_sem: {tf_sem}, tf_mill: {tf_mill}")

        # From sample-stage to stage-bare
        self._transforms = {
            Posture.FM_IMAGING: tf_fm,
            Posture.SEM_IMAGING: tf_sem,
            Posture.MILLING: tf_mill,
            Posture.FIB_VIEW_FM: tf_fib_view_fm,
            Posture.TRENCHING: tf_fib_im,
            Posture.SLM_IMAGING: tf_slm,
            Posture.UNKNOWN: tf_id,
        }
        # From stage-bare to sample-stage
        self._inv_transforms = {
            Posture.FM_IMAGING: tf_fm_inv,
            Posture.SEM_IMAGING: tf_sem_inv,
            Posture.MILLING: tf_mill_inv,
            Posture.FIB_VIEW_FM: tf_fib_view_fm_inv,
            Posture.SLM_IMAGING: tf_slm_inv,
            Posture.TRENCHING: tf_fib_im_inv,
            Posture.UNKNOWN: tf_id,
        }

    def _get_tilt_transformation(self, pre_tilt: float, rx: float) -> numpy.ndarray:
        """
        Computes the transformation matrix based on the given tilt (rx) angle, on the Tescan stage.
        Note that this is special on Tescan because the Z axis is not perpendicular to Y when the
        stage is tilted.
        :param pre_tilt: stage pre-tilt angle (ie, angle between sample and stage XY plane) in radians
        :param rx: stage-bare tilt angle (ie, angle between x and z axes) in radians
        :return: tilt transformation matrix
        """
        tf_pre_tilt, _ = get_rotation_transforms(rx=pre_tilt)
        shear = (-math.tan(rx), 0)
        scale = (1, 1 / math.cos(rx))  # rx is always < 90°, so no division by zero
        # The shear & scale parameters are for the 2nd and 3rd axes (Y and Z) because Z stays always
        # parallel to the e-beam column, while Y changes with the stage tilt.
        shear_matrix_3d = numpy.array([
            [1, 0, 0],         # x-axis remains unaffected
            [0, 1, shear[0]],  # y-axis shear
            [0, shear[1], 1],  # z-axis shear
        ])

        scale_matrix_3d = numpy.array([
            [1, 0, 0],  # x-axis remains unaffected
            [0, scale[0], 0],  # y-axis scale
            [0, 0, scale[1]],  # z-axis scale
        ])

        tf_tilt = scale_matrix_3d @ shear_matrix_3d @ tf_pre_tilt
        return tf_tilt

    def check_calib_data(self, required_keys: set):
        """
        Checks the keys in the stage metadata MD_CALIB.
        :param required_keys : A set of keys that must be present in the MD_CALIB metadata.
        :raises ValueError: if the metadata does not have all required keys.
        """
        # Check for required keys in the given metadata
        stage_md = self.stage.getMetadata()
        calibrated_md = stage_md[model.MD_CALIB]
        if not required_keys.issubset(calibrated_md.keys()):
            missing_keys = required_keys - calibrated_md.keys()
            raise ValueError(f"Stage metadata {model.MD_CALIB} is missing the following required keys: {missing_keys}.")

    def get_target_position(self, target_posture: Posture) -> Dict[str, float]:
        """
        Returns the position that the stage would go to.
        :param target_posture: the target posture
        :return: the end position of the stage
        :raises ValueError: if the target position is not supported
        """
        stage_md = self.stage.getMetadata()
        stage_position = self.stage.position.value
        current_posture = self.get_current_posture(stage_position)

        if target_posture in (Posture.GRID_1, Posture.GRID_2):
            # Go to grid center: only works if in a supported sample stage posture
            if current_posture not in self.postures:
                raise ValueError(f"Cannot go to grid position from current posture {current_posture}")
            sem_grid_pos = stage_md[model.MD_SAMPLE_CENTERS][target_posture.value]
            sem_grid_pos.update(stage_md[model.MD_FAV_SEM_POS_ACTIVE])
            end_pos = self.to_posture(pos=sem_grid_pos, posture=current_posture)
        elif target_posture == Posture.LOADING:
            end_pos = stage_md[model.MD_FAV_POS_DEACTIVE]
        elif current_posture == Posture.LOADING:
            # Go always to GRID 1 center, in the posture requested
            sem_grid1_pos = stage_md[model.MD_SAMPLE_CENTERS][Posture.GRID_1.value]
            sem_grid1_pos.update(stage_md[model.MD_FAV_SEM_POS_ACTIVE])
            end_pos = self.to_posture(pos=sem_grid1_pos, posture=target_posture)
        elif current_posture in self.postures:
            end_pos = self.to_posture(pos=stage_position, posture=target_posture)
        else:
            raise ValueError("Unknown target position {} when in {}".format(
                target_posture.value,
                current_posture.value)
            )

        return end_pos

    def _transform_from_sem_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the SEM imaging area to the
        meteor/FM imaging area.
        :param pos: the current stage position.
        :return: the transformed position.
        """
        if "rx" not in pos:
            raise ValueError(f"The stage-bare position does not have rx axis. pos={pos}")

        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()

        # Call out calibrated values and stage tilt and rotation angles
        calibrated_values = stage_md[model.MD_CALIB]
        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]

        # Define values that are used more than once
        rx_sem = pos["rx"]  # Current tilt angle (can differ per point of interest)
        rx_fm = fm_pos_active["rx"]  # Calibrated tilt angle, for imaging perpendicular to objective
        x_0 = calibrated_values["x_0"]
        y_0 = calibrated_values["y_0"]
        z_ct = calibrated_values["z_ct"]
        b_y = calibrated_values["b_y"]
        b_z = (pos["z"] - z_ct) * math.cos(rx_sem) + b_y * math.sin(rx_sem)

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position,
        # at the SEM position stage tilt
        sem_current_pos_x = x_0
        sem_current_pos_y = y_0 - b_y * (1 - 1 / math.cos(rx_sem)) - b_z * math.tan(rx_sem)
        sem_current_pos_z = 0 - b_y * math.tan(rx_sem) - b_z * (1 - 1 / math.cos(rx_sem))

        # Calculate the equivalent coordinates of the calibrated position, at the FM position
        fm_target_pos_x = x_0 + calibrated_values["dx"]
        fm_target_pos_y = y_0 + calibrated_values["dy"] - b_y * (1 - 1 / math.cos(rx_fm)) - b_z * math.tan(rx_fm)
        fm_target_pos_z = 0 - b_y * math.tan(rx_fm) - b_z * (1 - 1 / math.cos(rx_fm))

        # Use the above reference positions to calculate the equivalent coordinates of the point of interest,
        # at the FM position.
        # Note that the 180-degree rotation is taken care of by swapping the +/- signs for x and y (wrt the m equation).
        transformed_pos["x"] = fm_target_pos_x + (sem_current_pos_x - pos["x"])
        transformed_pos["y"] = fm_target_pos_y + (sem_current_pos_y - pos["y"])
        transformed_pos["z"] = fm_target_pos_z + (pos["z"] - sem_current_pos_z)

        # Update the angles to the FM position angles
        transformed_pos.update(fm_pos_active)

        return transformed_pos

    # Note: this transformation consists of translation and rotation.
    # The translations are along the x, y and m axes. They are calculated based on
    # the current position and some calibrated values existing in metadata "CALIB".
    # The rotations are 180 degree around the rm axis, and a calibrated angle around the rx axis.
    # These angles exist in the metadata "FM_POS_ACTIVE" and "SEM_POS_ACTIVE".
    def _transform_from_fm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the meteor/FM imaging area
        to the SEM imaging area.
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()

        # Call out calibrated values and stage tilt and rotation angles
        calibrated_values = stage_md[model.MD_CALIB]
        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]
        sem_pos_active = stage_md[model.MD_FAV_SEM_POS_ACTIVE]

        # Define values that are used more than once
        rx_sem = sem_pos_active["rx"]
        rx_fm = fm_pos_active["rx"]
        x_0 = calibrated_values["x_0"]
        y_0 = calibrated_values["y_0"]
        z_ct = calibrated_values["z_ct"]
        b_y = calibrated_values["b_y"]
        b_z = (pos["z"] - z_ct) * math.cos(rx_fm) + b_y * math.sin(rx_fm)

        # Calculate the equivalent coordinates of the calibrated position, at the FM position
        fm_current_pos_x = x_0 + calibrated_values["dx"]
        fm_current_pos_y = y_0 + calibrated_values["dy"] - b_y * (1 - 1 / math.cos(rx_fm)) - b_z * math.tan(rx_fm)
        fm_current_pos_z = 0 - b_y * math.tan(rx_fm) - b_z * (1 - 1 / math.cos(rx_fm))

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position, at the SEM position stage tilt
        sem_target_pos_x = x_0
        sem_target_pos_y = y_0 - b_y * (1 - 1 / math.cos(rx_sem)) - b_z * math.tan(rx_sem)
        sem_target_pos_z = 0 - b_y * math.tan(rx_sem) - b_z * (1 - 1 / math.cos(rx_sem))

        # Use the above reference positions to calculate the equivalent coordinates of the point of interest,
        # at the FM position.
        # Note that the 180-degree rotation is taken care of by swapping the +/- signs for x and y (wrt the m equation).
        transformed_pos["x"] = sem_target_pos_x + (fm_current_pos_x - pos["x"])
        transformed_pos["y"] = sem_target_pos_y + (fm_current_pos_y - pos["y"])
        transformed_pos["z"] = sem_target_pos_z + (pos["z"] - fm_current_pos_z)

        # Update the angles to the FM position angles
        transformed_pos.update(sem_pos_active)

        return transformed_pos

    def _transform_from_sem_to_milling(self, pos: Dict[str, float],
                                       posture: Posture = Posture.MILLING) -> Dict[str, float]:
        """
        Transforms the current stage position from the SEM imaging area to the
        milling imaging area. The same transformation is used for the SLM imaging area,
        which only differs by its tilt.
        :param pos: the current stage position.
        :param posture: the target posture, either MILLING or SLM_IMAGING.
        :return: the transformed position.
        """
        if "rx" not in pos:
            raise ValueError(f"The stage-bare position does not have rx axis. pos={pos}")

        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()

        # Call out calibrated values and stage tilt and rotation angles
        calibrated_values = stage_md[model.MD_CALIB]
        mill_pos_active = self.get_posture_orientation(posture)

        # Define values that are used more than once
        rx_sem = pos["rx"]  # Current tilt angle (can differ per point of interest)
        rx_mill = mill_pos_active["rx"]  # computed from the milling angle (or the SLM tilt)

        z_ct = calibrated_values["z_ct"]
        b_y = calibrated_values["b_y"]
        b_z = (pos["z"] - z_ct) * math.cos(rx_sem) + b_y * math.sin(rx_sem)

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position,
        # at the SEM position stage tilt
        sem_current_pos_y = 0 - b_y * (1 - 1 / math.cos(rx_sem)) - b_z * math.tan(rx_sem)
        sem_current_pos_z = 0 - b_y * math.tan(rx_sem) - b_z * (1 - 1 / math.cos(rx_sem))

        # Calculate the equivalent coordinates of the calibrated position, at the milling position
        mill_target_pos_y = 0 - b_y * (1 - 1 / math.cos(rx_mill)) - b_z * math.tan(rx_mill)
        mill_target_pos_z = 0 - b_y * math.tan(rx_mill) - b_z * (1 - 1 / math.cos(rx_mill))

        # Use the above reference positions to calculate the equivalent coordinates of the point of interest,
        # at the milling position.
        # X stays the same as when switching from SEM to MILL only Y and Z change.
        transformed_pos["x"] = pos["x"]
        transformed_pos["y"] = mill_target_pos_y + (pos["y"] - sem_current_pos_y)
        transformed_pos["z"] = mill_target_pos_z + (pos["z"] - sem_current_pos_z)

        # Update the angles to the MILL position angles
        transformed_pos.update(mill_pos_active)

        return transformed_pos

    def _transform_from_sem_to_slm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from SEM imaging to SLM imaging, using the SLM tilt.
        :param pos: the current stage position.
        :return: the transformed position.
        """
        return self._transform_from_sem_to_milling(pos, posture=Posture.SLM_IMAGING)

    def _transform_from_slm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from SLM imaging to SEM imaging. As the current rx is
        read from pos, the milling transformation is valid as is.
        :param pos: the current stage position.
        :return: the transformed position.
        """
        return self._transform_from_milling_to_sem(pos)

    def _transform_from_milling_to_slm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to SLM imaging.
        :param pos: the current stage position.
        :return: the transformed position.
        """
        return self._transform_from_sem_to_slm(self._transform_from_milling_to_sem(pos))

    def _transform_from_slm_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from SLM imaging to milling.
        :param pos: the current stage position.
        :return: the transformed position.
        """
        return self._transform_from_sem_to_milling(self._transform_from_slm_to_sem(pos))

    def _transform_from_milling_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the milling imaging area
        to the SEM imaging area.
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()

        # Call out calibrated values and stage tilt and rotation angles
        calibrated_values = stage_md[model.MD_CALIB]
        sem_pos_active = stage_md[model.MD_FAV_SEM_POS_ACTIVE]

        # Define values that are used more than once
        rx_sem = sem_pos_active["rx"]
        rx_mill = pos["rx"]  # Since we are already in milling, just take current rx

        z_ct = calibrated_values["z_ct"]
        b_y = calibrated_values["b_y"]
        b_z = (pos["z"] - z_ct) * math.cos(rx_mill) + b_y * math.sin(rx_mill)

        # Calculate the equivalent coordinates of the calibrated position, at the milling position
        mill_current_pos_y = 0 - b_y * (1 - 1 / math.cos(rx_mill)) - b_z * math.tan(rx_mill)
        mill_current_pos_z = 0 - b_y * math.tan(rx_mill) - b_z * (1 - 1 / math.cos(rx_mill))

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position, at the SEM position stage tilt
        sem_target_pos_y = 0 - b_y * (1 - 1 / math.cos(rx_sem)) - b_z * math.tan(rx_sem)
        sem_target_pos_z = 0 - b_y * math.tan(rx_sem) - b_z * (1 - 1 / math.cos(rx_sem))

        # Use the above reference positions to calculate the equivalent coordinates of the point of interest,
        # at the milling position.
        # X stays the same as when switching from SEM to MILL only Y and Z change.
        transformed_pos["x"] = pos["x"]
        transformed_pos["y"] = sem_target_pos_y + (pos["y"] - mill_current_pos_y)
        transformed_pos["z"] = sem_target_pos_z + (pos["z"] - mill_current_pos_z)

        # Update the angles to the milling position angles
        transformed_pos.update(sem_pos_active)

        return transformed_pos

    def _transform_from_fib_view_fm_to_milling(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from fib-view fm to the milling imaging area.
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        # Obtain the angles for milling and fib-view fm. Note that these should typically be equal, since the FIB
        # column and FM objective column are often parallel. When there is deviation by design, it's typically in the
        # order of a few degrees.
        rx_milling = self.get_posture_orientation(Posture.MILLING)["rx"]
        rx_fib_view_fm = pos["rx"]

        calibrated_values = stage_md[model.MD_CALIB]
        x_0 = calibrated_values["x_0"]
        y_0 = calibrated_values["y_0"]
        z_ct = calibrated_values["z_ct"]
        b_y = calibrated_values["b_y"]
        b_z = (pos["z"] - z_ct) * math.cos(rx_fib_view_fm) + b_y * math.sin(rx_fib_view_fm)

        # Calculate the equivalent coordinates of the calibrated position, at the FIB-view FM position
        fib_view_fm_reference_pos_x = x_0 + calibrated_values["dx"]
        fib_view_fm_reference_pos_y = y_0 + calibrated_values["dy"] - b_y * (1 - 1 / math.cos(rx_fib_view_fm)) - b_z * math.tan(rx_fib_view_fm)
        fib_view_fm_reference_pos_z = 0 - b_y * math.tan(rx_fib_view_fm) - b_z * (1 - 1 / math.cos(rx_fib_view_fm))
        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position,
        # at the milling position stage tilt
        milling_reference_pos_x = x_0
        milling_reference_pos_y = y_0 - b_y * (1 - 1 / math.cos(rx_milling)) - b_z * math.tan(rx_milling)
        milling_reference_pos_z = 0 - b_y * math.tan(rx_milling) - b_z * (1 - 1 / math.cos(rx_milling))

        # Use the above reference positions to calculate the equivalent coordinates of the point of interest,
        # at the milling position.
        # Note that the 180-degree rotation is taken care of by swapping the +/- signs for x and y (wrt the m equation).
        transformed_pos = {
            "x": milling_reference_pos_x + (pos["x"] - fib_view_fm_reference_pos_x),
            "y": milling_reference_pos_y + (pos["y"] - fib_view_fm_reference_pos_y),
            "z": milling_reference_pos_z + (pos["z"] - fib_view_fm_reference_pos_z),
            "rx": rx_milling,
            "rz": pos["rz"],
        }
        return transformed_pos

    def _transform_from_milling_to_fib_view_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from milling to fib-view fm imaging area.
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        rx_milling = pos["rx"]
        rx_fib_view_fm = self.get_posture_orientation(Posture.FIB_VIEW_FM)["rx"]

        calibrated_values = stage_md[model.MD_CALIB]
        x_0 = calibrated_values["x_0"]
        y_0 = calibrated_values["y_0"]
        z_ct = calibrated_values["z_ct"]
        b_y = calibrated_values["b_y"]
        b_z = (pos["z"] - z_ct) * math.cos(rx_milling) + b_y * math.sin(rx_milling)

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position,
        # at the milling position stage tilt
        milling_reference_pos_x = x_0
        milling_reference_pos_y = y_0 - b_y * (1 - 1 / math.cos(rx_milling)) - b_z * math.tan(rx_milling)
        milling_reference_pos_z = 0 - b_y * math.tan(rx_milling) - b_z * (1 - 1 / math.cos(rx_milling))
        # Calculate the equivalent coordinates of the calibrated position, at the FIB-view FM position
        fib_view_fm_reference_pos_x = x_0 + calibrated_values["dx"]
        fib_view_fm_reference_pos_y = y_0 + calibrated_values["dy"] - b_y * (1 - 1 / math.cos(rx_fib_view_fm)) - b_z * math.tan(rx_fib_view_fm)
        fib_view_fm_reference_pos_z = 0 - b_y * math.tan(rx_fib_view_fm) - b_z * (1 - 1 / math.cos(rx_fib_view_fm))

        # Use the above reference positions to calculate the equivalent coordinates of the point of interest,
        # at the FIB-view FM position.
        # Note that the 180-degree rotation is taken care of by swapping the +/- signs for x and y (wrt the m equation).
        transformed_pos = {
            "x": fib_view_fm_reference_pos_x + (pos["x"] - milling_reference_pos_x),
            "y": fib_view_fm_reference_pos_y + (pos["y"] - milling_reference_pos_y),
            "z": fib_view_fm_reference_pos_z + (pos["z"] - milling_reference_pos_z),
            "rx": rx_fib_view_fm,
            "rz": pos["rz"],
        }
        return transformed_pos

    def _transform_from_sem_to_trenching(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from sem to trenching.
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        if "rx" not in pos:
            raise ValueError(f"The stage-bare position does not have rx axis. pos={pos}")

        stage_md = self.stage.getMetadata()
        rx_sem = pos["rx"]
        trenching_orientation = self.get_posture_orientation(Posture.TRENCHING)
        rx_trenching = trenching_orientation["rx"]
        rz_trenching = trenching_orientation["rz"]

        calibrated_values = stage_md[model.MD_CALIB]
        x_0 = calibrated_values["x_0"]
        y_0 = calibrated_values["y_0"]
        z_ct = calibrated_values["z_ct"]
        b_y = calibrated_values["b_y"]
        b_z = (pos["z"] - z_ct) * math.cos(rx_sem) + b_y * math.sin(rx_sem)

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position,
        # at the sem position stage tilt
        sem_reference_pos_x = x_0
        sem_reference_pos_y = y_0 - b_y * (1 - 1 / math.cos(rx_sem)) - b_z * math.tan(rx_sem)
        sem_reference_pos_z = 0 - b_y * math.tan(rx_sem) - b_z * (1 - 1 / math.cos(rx_sem))
        # Calculate the equivalent coordinates of the calibrated position, at the trenching position
        trenching_reference_pos_x = x_0
        trenching_reference_pos_y = y_0 - b_y * (1 - 1 / math.cos(rx_trenching)) - b_z * math.tan(rx_trenching)
        trenching_reference_pos_z = 0 - b_y * math.tan(rx_trenching) - b_z * (1 - 1 / math.cos(rx_trenching))

        # Update the angles to the trenching position angles
        transformed_pos = {
            "x": trenching_reference_pos_x - (pos["x"] - sem_reference_pos_x),
            "y": trenching_reference_pos_y - (pos["y"] - sem_reference_pos_y),
            "z": trenching_reference_pos_z + (pos["z"] - sem_reference_pos_z),
            "rx": rx_trenching,
            "rz": rz_trenching,
        }

        return transformed_pos

    def _transform_from_trenching_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the stage position from trenching to sem.
        :param pos: (dict str->float) the current stage position
        :return: (dict str->float) the transformed stage position.
        """
        if "rx" not in pos:
            raise ValueError(f"The stage-bare position does not have rx axis. pos={pos}")

        stage_md = self.stage.getMetadata()
        rx_trenching = pos["rx"]
        sem_orientation = self.get_posture_orientation(Posture.SEM_IMAGING)
        rx_sem = sem_orientation["rx"]
        rz_sem = sem_orientation["rz"]

        calibrated_values = stage_md[model.MD_CALIB]
        x_0 = calibrated_values["x_0"]
        y_0 = calibrated_values["y_0"]
        z_ct = calibrated_values["z_ct"]
        b_y = calibrated_values["b_y"]
        b_z = (pos["z"] - z_ct) * math.cos(rx_trenching) + b_y * math.sin(rx_trenching)

        # Calculate the equivalent coordinates of the (0-degree tilt) calibrated position,
        # at the trenching position stage tilt
        trenching_reference_pos_x = x_0
        trenching_reference_pos_y = y_0 - b_y * (1 - 1 / math.cos(rx_trenching)) - b_z * math.tan(rx_trenching)
        trenching_reference_pos_z = 0 - b_y * math.tan(rx_trenching) - b_z * (1 - 1 / math.cos(rx_trenching))
        # Calculate the equivalent coordinates of the calibrated position, at the sem position
        sem_reference_pos_x = x_0
        sem_reference_pos_y = y_0 - b_y * (1 - 1 / math.cos(rx_sem)) - b_z * math.tan(rx_sem)
        sem_reference_pos_z = 0 - b_y * math.tan(rx_sem) - b_z * (1 - 1 / math.cos(rx_sem))

        # Update the angles to the trenching position angles
        transformed_pos = {
            "x": sem_reference_pos_x - (pos["x"] - trenching_reference_pos_x),
            "y": sem_reference_pos_y - (pos["y"] - trenching_reference_pos_y),
            "z": sem_reference_pos_z + (pos["z"] - trenching_reference_pos_z),
            "rx": rx_sem,
            "rz": rz_sem,
        }

        return transformed_pos

    def _switch_posture(self, future, target_posture):
        try:
            # get the meta data
            focus_md = self.focus.getMetadata()
            focus_deactive = focus_md[model.MD_FAV_POS_DEACTIVE]
            focus_active = focus_md[model.MD_FAV_POS_ACTIVE]
            # To hold the ordered sub moves list
            sub_moves = []  # list of tuples (component, position)

            # get the current label
            current_position = self.stage.position.value
            current_posture = self.get_current_posture(current_position)
            if not self.is_posture_switch_allowed(current_posture, target_posture):
                raise ValueError(f"Moving from posture {current_posture} to posture {target_posture} is not allowed.")

            # get the set point position
            target_position = self.get_target_position(target_posture)
            slm_engage_index: Optional[int] = None

            # In many cases, to move safely, we force the stage Z to go down first + extra margin,
            # do the actual moves, and then move back up. But on Tescan (stage-bare), the Z axis
            # *increases* when going down.
            lowest_z = max(target_position["z"], current_position["z"])
            safety_z = lowest_z + TESCAN_SAFETY_Z_MARGIN
            # Handle the (very unlikely) case where we would ask to go too low
            z_range = self.stage.axes["z"].range
            if safety_z > z_range[1]:
                logging.warning("Limiting Z safety position from %s m to %s m due to axis range", safety_z, z_range[1])
                safety_z = z_range[1]

            # If at some "weird" position, it's quite unsafe. We consider the targets
            # LOADING and SEM_IMAGING safe to go. So if not going there, first pass
            # by SEM_IMAGING and then go to the actual requested position.
            if current_posture == Posture.UNKNOWN:
                logging.warning("Moving stage while current position is unknown (at %s).", current_position)
                if target_posture not in (Posture.LOADING, Posture.SEM_IMAGING):
                    logging.debug(f"Moving first to {Posture.SEM_IMAGING} position")
                    target_pos_sem = self.get_target_position(Posture.SEM_IMAGING)
                    if not isNearPosition(self.focus.position.value, focus_deactive, self.focus.axes):
                        sub_moves.append((self.focus, focus_deactive))
                    sub_moves = self._append_slm_arm_focus_moves(sub_moves, engage=False)
                    sub_moves.append((self.stage, {'z': safety_z}))
                    sub_moves.append((self.stage, filter_dict({'x', 'y', 'rx', 'rz'}, target_pos_sem)))
                    # Don't move in Z of Posture.SEM_IMAGING, as it'll move down first to safety_z later

            if target_posture in (Posture.GRID_1, Posture.GRID_2):
                # The current posture doesn't change.
                # Moving should mostly consist in a move in X (and Y+Z to go back to the center of the grid)
                pos_rotation = filter_dict({'rx', 'rz'}, current_position)
                target_rotation = filter_dict({'rx', 'rz'}, target_position)
                if not isNearPosition(pos_rotation, target_rotation, {'rx', 'rz'}):
                    raise ValueError(f"Unexpected change of stage rotation/tilt when moving to grid "
                                     f"position: {pos_rotation} vs {target_rotation}. Aborting move.")
                sub_moves.append((self.stage, filter_dict({'x'}, target_position)))
                sub_moves.append((self.stage, filter_dict({'y', 'z'}, target_position)))

            elif target_posture in (
                Posture.LOADING,
                Posture.SEM_IMAGING,
                Posture.FM_IMAGING,
                Posture.MILLING,
                Posture.FIB_VIEW_FM,
                Posture.TRENCHING,
                Posture.SLM_IMAGING,
            ):
                # Park the focuser for safety
                if not isNearPosition(self.focus.position.value, focus_deactive, self.focus.axes):
                    sub_moves.append((self.focus, focus_deactive))
                sub_moves = self._append_slm_arm_focus_moves(sub_moves, engage=False)

                # In the Odemis Standard case, which doesn't distinguish between SEM_IMAGING and MILLING,
                # the user might have changed the tilt/rotation of the stage while in SEM mode,
                # to change posture. So store them so that when going back to SEM_IMAGING,
                # we can go back to the same posture.
                # TODO: if there is a Posture.MILLING posture, should we still save rx & rz?
                if current_posture == Posture.SEM_IMAGING and target_posture == Posture.FM_IMAGING:
                    pos_rotation = filter_dict({'rx', 'rz'}, current_position)
                    sem_pos_active = self.stage.getMetadata()[model.MD_FAV_SEM_POS_ACTIVE]
                    if not isNearPosition(pos_rotation, sem_pos_active, {"rx", "rz"}):
                        logging.info("Updating SEM posture from %s to %s", sem_pos_active, pos_rotation)
                        self.stage.updateMetadata({model.MD_FAV_SEM_POS_ACTIVE: pos_rotation})

                # Same order in every case:
                # MILLING <-> SLM: if the orientation is the same, only the sample plane position changes,
                # so no need to go via the safety Z. Otherwise, the tilt is corrected in the move.
                same_orientation = False
                if {current_posture, target_posture} == {Posture.MILLING, Posture.SLM_IMAGING}:
                    orient_mill = self.get_posture_orientation(Posture.MILLING)
                    orient_slm = self.get_posture_orientation(Posture.SLM_IMAGING)
                    same_orientation = isNearPosition(orient_mill, orient_slm, {'rx', 'rz'})
                    if not same_orientation:
                        logging.info("Correcting tilt/rotation between MILLING %s and SLM %s",
                                     orient_mill, orient_slm)

                if same_orientation:
                    sub_moves.append((self.stage, filter_dict({'x', 'y', 'z'}, target_position)))
                else:
                    sub_moves.append((self.stage, {'z': safety_z}))  # Move Z to really low position
                    sub_moves.append((self.stage, filter_dict({'x', 'y', 'rx', 'rz'},
                                                              target_position)))  # Do all moves simultaneously
                    sub_moves.append((self.stage, filter_dict({'z'}, target_position)))  # Move the final Z

                if target_posture in FM_POSTURES:
                    if self.shutter is not None:
                        logging.info("Retracting shutter before engaging the objective for FM imaging")
                        self.shutter.value = False  # False = retracted (open), blocking call
                    # Engage the focuser as last move
                    sub_moves.append((self.focus, focus_active))

                if target_posture == Posture.SLM_IMAGING:
                    slm_engage_index = len(sub_moves)
                    # Engage the SLM lens and focus as last move
                    sub_moves = self._append_slm_arm_focus_moves(sub_moves, engage=True)
            else:
                raise ValueError(f"Unsupported move to target {target_posture}")

            # run the moves
            logging.info("Moving from position %s to position %s.",current_posture, target_posture)
            for index, (component, sub_move) in enumerate(sub_moves):
                if slm_engage_index is not None and index == slm_engage_index:
                    self._reference_slm_axes_before_engage(future)
                self._run_sub_move(future, component, sub_move)

            # Handle shutter when transitioning to MILLING, SEM imaging and TRENCHING positions, coming from FM.
            # We rely on Tescan's automatic shutter control, that acts when the imaging mode changes.
            if target_posture in [Posture.MILLING, Posture.SEM_IMAGING, Posture.TRENCHING] and current_posture == Posture.FM_IMAGING and self.shutter is not None:
                if self.shutter.value is False:
                    logging.info("Setting shutter to automatic for transition from FM imaging")
                    self.shutter.value = None  # None = automatic

        except CancelledError:
            logging.info("CryoSwitchSamplePosition cancelled.")
        except Exception:
            logging.exception("Failure to move to %s position.", target_posture)
            raise
        finally:
            try:
                self._update_posture(self.stage.position.value)
                self._enforce_scan_rotation(self.current_posture.value)
            except Exception as e:
                logging.warning("Failed to update posture after move: %s", e)

            with future._task_lock:
                if future._task_state == CANCELLED:
                    raise CancelledError()
                future._task_state = FINISHED

    def _transform_from_chamber_to_stage(self, shift: Dict[str, float]) -> Dict[str, float]:
        """Transform the shift from stage bare to chamber coordinates.
        Used for moving the stage vertically in the chamber.
        For tescan, the z-axis is already aligned with the chamber axis,
        so this function returns the input, with the sidenote that the z-axis is inverted.
        Increasing stage z lowers the stage in the chamber.
        :param shift: The shift to be transformed
        :return: The transformed shift
        """
        vshift = {"x": shift.get("x", 0), "z": -shift.get("z", 0)}
        return vshift


class MeteorJeol1PostureManager(MeteorPostureManager):
    def __init__(self, microscope):
        super().__init__(microscope)
        # Check required metadata used during switching
        required_keys_jeol1 = {"x_0", "y_0", "z_0", "dx", "dy", "dz"}
        self.required_keys.add(model.MD_CALIB)
        self.check_stage_metadata(self.required_keys)
        self._check_fm_sem_rotation("rz", 0)
        self.check_calib_data(required_keys_jeol1)

        # Jeol microscopes typically use x, y, z, rx, rz axes
        if not {"x", "y", "z", "rx", "rz"}.issubset(self.stage.axes):
            missed_axes = {'x', 'y', 'z', 'rx', 'rz'} - self.stage.axes.keys()
            raise KeyError(f"The stage misses {missed_axes} axes")

        if self.pre_tilt is None:
            self.pre_tilt = 0  # Standard on JEOL is no pre-tilt (ie, 0°)

        if self.pre_tilt != 0:
            raise ValueError("JEOL Posture Manager only supports pre-tilt of 0°")

        self.postures = [Posture.SEM_IMAGING, Posture.FM_IMAGING]
        # Automatic conversion to sample-stage axes
        self._initialise_transformation(axes=["y", "z"])
        self.create_sample_stage()
        # Update the posture and enforce scan rotation if in a known posture
        self._init_posture()

    def _update_conversion(self,
                           rotation: float = 0,
                           ):
        """
        Computes transformation parameters based on the given metadata to allow conversion
        between the stage-bare and sample plane.
        NOTE: transformations are defined as sample stage -> stage bare
        the inverse transformation is used for stage bare -> sample stage
        :param rotation: rotation in radians from sample plane to stage (rx)
        """
        tf_id = numpy.eye(3)
        # The JEOL stage convention is opposite of Odemis so invert the direction of the XYZ axes.
        tf_reverse = -tf_id

        # Otherwise, nothing to do: there is no pre-tilt, and the stage X/Y is above the Rx axis,
        # so no need to compensate for the tilt.
        tf_fm = tf_reverse
        tf_fm_inv = numpy.linalg.inv(tf_fm)

        # get the scan rotation value
        sr = self._get_sem_imaging_scan_rotation()

        # get scan rotation matrix (rz -> rx)
        tf_sr, _ = get_rotation_transforms(rz=-sr)
        tf_sem = tf_reverse @ tf_sr
        tf_sem_inv = numpy.linalg.inv(tf_sem)

        logging.debug(f"Sample stage transformation matrices, FM: {tf_fm}, SEM: {tf_sem}")

        # From sample-stage to stage-bare
        self._transforms = {Posture.FM_IMAGING: tf_fm,
                            Posture.SEM_IMAGING: tf_sem,
                            Posture.UNKNOWN: tf_id}
        # From stage-bare to sample-stage
        self._inv_transforms = {Posture.FM_IMAGING: tf_fm_inv,
                                Posture.SEM_IMAGING: tf_sem_inv,
                                Posture.UNKNOWN: tf_id}

    def get_target_position(self, target_posture: Posture) -> Dict[str, float]:
        """
        Returns the position that the stage would go to.
        :param target_posture: the target posture
        :return: the end position of the stage
        :raises ValueError: if the target position is not supported
        """
        stage_md = self.stage.getMetadata()
        current_position = self.get_current_posture()
        end_pos = None

        # SEM posture + grid center
        def get_sem_grid(grid_label):
            pos = stage_md[model.MD_FAV_SEM_POS_ACTIVE].copy()
            pos.update(stage_md[model.MD_SAMPLE_CENTERS][grid_label.value])
            return pos

        if target_posture == Posture.LOADING:
            end_pos = stage_md[model.MD_FAV_POS_DEACTIVE]
        if current_position in [Posture.LOADING, Posture.SEM_IMAGING]:
            if target_posture in [Posture.SEM_IMAGING, Posture.GRID_1]:
                end_pos = get_sem_grid(Posture.GRID_1)
            elif target_posture == Posture.GRID_2:
                end_pos = get_sem_grid(Posture.GRID_2)
            elif target_posture == Posture.FM_IMAGING:
                if current_position == Posture.LOADING:
                    # if at loading and fm is pressed, choose grid1 by default
                    end_pos = self._transform_from_sem_to_fm(get_sem_grid(Posture.GRID_1))
                else:
                    end_pos = self._transform_from_sem_to_fm(self.stage.position.value)
        elif current_position == Posture.FM_IMAGING:
            if target_posture == Posture.GRID_1:
                end_pos = self._transform_from_sem_to_fm(get_sem_grid(Posture.GRID_1))
            elif target_posture == Posture.GRID_2:
                end_pos = self._transform_from_sem_to_fm(get_sem_grid(Posture.GRID_2))
            elif target_posture == Posture.SEM_IMAGING:
                end_pos = self._transform_from_fm_to_sem(self.stage.position.value)

        if end_pos is None:
            raise ValueError(
                f"Unknown target position {target_posture} when in {current_position}")

        return end_pos

    def _transform_from_sem_to_fm(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the SEM imaging area to the
        meteor/FM imaging area.
        :param pos: the current stage position.
        :return: the transformed position.
        """
        if "rx" not in pos:
            raise ValueError(f"The stage-bare position does not have rx axis. pos={pos}")

        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()

        # Get calibrated values and stage angles
        calibrated_values = stage_md[model.MD_CALIB]
        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]

        # Define reference positions and current tilt
        rx_sem = pos["rx"]  # Current tilt angle
        rx_fm = fm_pos_active["rx"]  # FM tilt angle
        z_0 = calibrated_values["z_0"]

        # Calculate position transformation considering tilt compensation
        # For Jeol systems, typically use simple translation with tilt correction
        dx = calibrated_values["dx"]
        dy = calibrated_values["dy"]
        dz = calibrated_values.get("dz", 0)

        # Apply tilt-dependent correction (similar to Tescan approach)
        z_offset = pos["z"] - z_0
        tilt_correction_y = z_offset * (math.sin(rx_fm) - math.sin(rx_sem))
        tilt_correction_z = z_offset * (math.cos(rx_sem) - math.cos(rx_fm))

        # Calculate transformed position
        transformed_pos["x"] = pos["x"] + dx
        transformed_pos["y"] = pos["y"] + dy + tilt_correction_y
        transformed_pos["z"] = pos["z"] + dz + tilt_correction_z

        # Update angles to FM position
        transformed_pos.update(fm_pos_active)

        return transformed_pos

    def _transform_from_fm_to_sem(self, pos: Dict[str, float]) -> Dict[str, float]:
        """
        Transforms the current stage position from the meteor/FM imaging area
        to the SEM imaging area.
        :param pos: the current stage position
        :return: the transformed stage position.
        """
        stage_md = self.stage.getMetadata()
        transformed_pos = pos.copy()

        # Get calibrated values and stage angles
        calibrated_values = stage_md[model.MD_CALIB]
        fm_pos_active = stage_md[model.MD_FAV_FM_POS_ACTIVE]
        sem_pos_active = stage_md[model.MD_FAV_SEM_POS_ACTIVE]

        # Define reference positions and angles
        rx_sem = sem_pos_active["rx"]
        rx_fm = fm_pos_active["rx"]
        z_0 = calibrated_values["z_0"]

        # Calculate reverse transformation
        dx = calibrated_values["dx"]
        dy = calibrated_values["dy"]
        dz = calibrated_values.get("dz", 0)

        # Apply reverse tilt-dependent correction
        z_offset = pos["z"] - z_0
        tilt_correction_y = z_offset * (math.sin(rx_sem) - math.sin(rx_fm))
        tilt_correction_z = z_offset * (math.cos(rx_fm) - math.cos(rx_sem))

        # Calculate transformed position (reverse transformation)
        transformed_pos["x"] = pos["x"] - dx
        transformed_pos["y"] = pos["y"] - dy + tilt_correction_y
        transformed_pos["z"] = pos["z"] - dz + tilt_correction_z

        # Update angles to SEM position
        transformed_pos.update(sem_pos_active)

        return transformed_pos

    def _switch_posture(self, future, target_posture: Posture):
        """
        Do the actual switching procedure for switch_posture
        :param future: cancellable future of the move
        :param target_posture: target posture
        """
        try:
            # To hold the ordered sub moves list
            sub_moves: List[Tuple[model.Actuator, Dict[str, float]]] = []  # series of component + position
            current_name = str(self.current_posture.value)

            target_position = self.get_target_position(target_posture)  # raises an exception if move is unsupported

            if target_posture in (Posture.GRID_1, Posture.GRID_2):
                sub_moves.append((self.stage, target_position))
            else:  # posture switch (Posture.LOADING, Posture.SEM_IMAGING, Posture.FM_IMAGING)
                focus_md = self.focus.getMetadata()
                focus_deactive = focus_md[model.MD_FAV_POS_DEACTIVE]
                focus_active = focus_md[model.MD_FAV_POS_ACTIVE]

                # Park the focuser for safety
                if not isNearPosition(self.focus.position.value, focus_deactive, self.focus.axes):
                    sub_moves.append((self.focus, focus_deactive))

                # Move stage directly (the JEOL software takes care of the safety aspects)
                sub_moves.append((self.stage, target_position))

                if target_posture == Posture.FM_IMAGING:
                    # Engage the focuser as last move
                    sub_moves.append((self.focus, focus_active))

            # run the moves
            logging.info("Moving from position %s to position %s.", current_name, target_posture)
            for component, sub_move in sub_moves:
                self._run_sub_move(future, component, sub_move)

        except CancelledError:
            logging.info("CryoSwitchSamplePosition cancelled.")
        except Exception:
            logging.exception("Failure to move to %s position.", target_posture)
            raise
        finally:
            try:
                self._update_posture(self.stage.position.value)
                self._enforce_scan_rotation(self.current_posture.value)
            except Exception as e:
                logging.warning("Failed to update posture after move: %s", e)

            with future._task_lock:
                if future._task_state == CANCELLED:
                    raise CancelledError()
                future._task_state = FINISHED

    def _transform_from_chamber_to_stage(self, shift: Dict[str, float]) -> Dict[str, float]:
        """Transform the shift from stage bare to chamber coordinates.
        Used for moving the stage vertically in the chamber.
        Should not be used in JEOL1 configuration.
        :param shift: The shift to be transformed
        :return: The transformed shift
        """
        raise NotImplementedError("_transform_from_chamber_to_stage is not used in JEOL1 configuration")


class SampleStage(model.Actuator):
    """
    Stage wrapper component which converts the stage position to the sample stage position.
    The sample stage coordinates system is along the sample-plane which is adjusted
    according to the pre-tilt and other factors.
    """

    def __init__(self, name: str, role: str, stage_bare: model.Actuator,
                 posture_manager: MeteorPostureManager, **kwargs):
        """
        :param name: the name of the component (usually "Sample Stage")
        :param role: the role of the component (usually "stage")
        :param stage_bare: the stage component to be wrapped
        :param posture_manager: the posture manager to be used for conversion
        :param **kwargs: additional arguments to be passed to the parent class
        """

        self._stage_bare = stage_bare
        sample_stage_axes = copy.deepcopy({"x": self._stage_bare.axes["x"],
                                           "y": self._stage_bare.axes["y"],
                                           "z": self._stage_bare.axes["z"],})

        model.Actuator.__init__(self, name=name, role=role, dependencies={"under": stage_bare},
                                axes=sample_stage_axes, **kwargs)

        # update related MDs
        self._affected_components = []
        for role in COMPS_AFFECTED_ROLES:
            try:
                self._affected_components.append(model.getComponent(role=role))
            except Exception:
                pass

        # get the ebeam focus component, for the SEM focus compensation (not always available)
        self.ebeam_focus = None
        try:
            self.ebeam_focus = model.getComponent(role="ebeam-focus")
        except Exception:
            pass

        # posture manager to convert the positions
        self._pm = posture_manager

        # RO, as to modify it the client must use .moveRel() or .moveAbs()
        self.position = model.VigilantAttribute({"x": 0, "y": 0, "z": 0},
                                                unit=("m", "m", "m"),  readonly=True)
        # it's just a conversion from the dep's position
        self._stage_bare.position.subscribe(self._updatePosition, init=True)
        # The posture can change without the stage moving (eg, when only the SLM objective is engaged),
        # in which case the sample stage position must be recomputed with the transform of the new posture.
        self._pm.current_posture.subscribe(self._onPostureChange)

        if model.hasVA(self._stage_bare, "speed"):
            speed_axes = set(sample_stage_axes.keys())
            if set(self.axes) <= speed_axes:
                self.speed = model.VigilantAttribute({}, readonly=True)
                self._stage_bare.speed.subscribe(self._updateSpeed, init=True)
            else:
                logging.info("Axes %s of dependency are missing from .speed, so not providing it",
                             set(self.axes) - speed_axes)

    def _onPostureChange(self, posture: Posture) -> None:
        """
        Update the position VA when the posture changes, as the transform depends on it
        :param posture: the new posture (unused, recomputed from the stage position)
        """
        self._updatePosition(self._stage_bare.position.value)

    def _updatePosition(self, pos_dep):
        """
        update the position VA when the dep's position is updated
        """
        # Explicitly computes the posture, as .current_posture is updated by a subscriber that might be
        # called after this one.
        posture = self._pm.get_current_posture(pos_dep)
        if posture not in self._pm.postures:
            logging.info("Not updating stage sample position for unsupported posture %s", posture)
            return
        pos = self._pm.to_sample_stage_from_stage_position(pos_dep, posture)
        # it's read-only, so we change it via _value
        self.position._set_value(pos, force_write=True)
        logging.debug("Sample stage position updated to %s (posture = %s)", pos, posture)

        # update related mds
        for comp in self._affected_components:
            try:
                md_pos = pos.get("x", 0), pos.get("y", 0)
                comp.updateMetadata({
                    model.MD_POS: md_pos,
                    model.MD_STAGE_POSITION_RAW: pos_dep,
                })
            except Exception as e:
                logging.error("Failed to update %s with new position: %s", comp, e)

        # Update the SEM focus position when the stage is moved to compensate for linked behavior.
        # Note: normally, only useful on SEM IMAGING posture, but sometimes the user might want to
        # do SEM imaging also in MILLING posture (as it's the same as SEM IMAGING posture, but with some tilt).
        # So also update the e-beam focus in that posture.
        # TODO: update the self.sem_eucentric_focus when the user manually focuses.
        if self._pm.use_linked_sem_focus_compensation and posture in (Posture.SEM_IMAGING, Posture.MILLING):
            try:
                # get the eucentric focus position from the metadata
                self.sem_eucentric_focus = self._stage_bare.getMetadata()[model.MD_CALIB].get("SEM-Eucentric-Focus", 7.0e-3)
                f = self.ebeam_focus.moveAbs({"z": self.sem_eucentric_focus})
                f.result()
            except Exception as e:
                logging.error(f"Failed to update ebeam-focus with new position: 'z': {self.sem_eucentric_focus}, {e}")

    def _updateSpeed(self, dep_speed):
        """
        update the speed VA based on the dependency's speed
        """
        self.speed._set_value(dep_speed, force_write=True)

    def moveRel(self, shift: Dict[str, float], **kwargs) -> Future:
        """
        :param shift: The relative shift to be made
        :param **kwargs: Mostly there to support "update" argument
        """
        # missing values are assumed to be zero
        shift_stage = self._pm.from_sample_stage_to_stage_movement(shift)
        # Only the linear axes are necessary for the move, so drop the others (to avoid extraneous moves)
        shift_stage = filter_dict(LINEAR_AXES, shift_stage)
        logging.debug("converted relative move from %s to %s", shift, shift_stage)
        # Some postures require a specific order between the axes (executed as absolute moves)
        cur_pos = self._stage_bare.position.value
        f = self._pm.move_stage_in_order({an: cur_pos[an] + v for an, v in shift_stage.items()})
        if f is not None:
            return f
        return self._stage_bare.moveRel(shift_stage, **kwargs)

    def moveAbs(self, pos: Dict[str, float], **kwargs) -> Future:
        """
        :param pos: The absolute position to be moved to
        :param **kwargs: Mostly there to support "update" argument
        """

        # if key is missing from pos, fill it with the current position
        for key in self.axes.keys():
            if key not in pos:
                pos[key] = self.position.value[key]

        # pos is a position, so absolute conversion
        pos_stage = self._pm.from_sample_stage_to_stage_position(pos)
        # Only the linear axes are necessary for the move, so drop the others (to avoid extraneous moves)
        pos_stage = filter_dict(LINEAR_AXES, pos_stage)
        logging.debug("converted absolute move from %s to %s", pos, pos_stage)
        f = self._pm.move_stage_in_order(pos_stage)
        if f is not None:
            return f
        return self._stage_bare.moveAbs(pos_stage, **kwargs)

    def moveRelChamberCoordinates(self, shift: Dict[str, float]) -> Future:
        """Move the stage vertically in the chamber. This is non-blocking. From fibsemOS.
        The desired input shift (x, z) is transformed to x, y, z axis components such that the
        the stage moves in the vertical direction in the chamber.
        The input shift is expected in the sample-stage coordinates. A feature in the FIB FoV is
        expected to be moved by dx in the x-image coordinates, and dz in the y-image coordinates. The
        feature will not be moved in the SEM FoV. To achieve this, we compute the stage-bare movement such
        that the stage moves vertically in the chamber, resulting in the desired behavior in the SEM/FIB FoV.
        For TFS, the z-axis is attached to the tilt, so the tilt angle must be taken into account.
        This is used to correct coincidence between the SEM and FIB FoV.
        For Tescan systems, the z-axis is always vertical in the chamber, so conversion is not required.
        This functionality works at any posture.
        :param shift: The relative shift to be made (x, z).
        :return: A cancellable future
        """
        # TODO: account for scan rotation
        # transform the shift from stage bare to chamber coordinates
        vshift = self._pm._transform_from_chamber_to_stage(shift)
        return self._stage_bare.moveRel(vshift)

    def stop(self, axes=None):
        self._stage_bare.stop()
