# -*- coding: utf-8 -*-
"""
Created on 8 December 2026

@author: Tim Moerkerken

Copyright © 2026 Tim Moerkerken, Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the
terms of the GNU General Public License version 2 as published by the Free
Software Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
Odemis. If not, see http://www.gnu.org/licenses/.

Overview images of the cryo projects. CryoOverviewController changes main_data.overviews and the
corrections. Each CryoOverviewViewController shows some of them in one view, with a correction per projection.
"""

import collections
import copy
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union

import wx

from odemis import model
from odemis.acq.move import Posture
from odemis.acq.stream import RGBSpatialProjection, StaticStream
from odemis import dataio
from odemis.dataio import tiff
from odemis.gui.cont.cryo_project import (CORRECTION_METADATA, CORRECTION_PIVOT, CORRECTION_REFERENCE, IMG_FILENAME,
                                          IMG_IN_FILE_IDS, Frame, OverviewKey, save_project)
from odemis.gui.util import call_in_wx_main, wxlimit_invocation
from odemis.util import img_md
from odemis.util.dataio import data_to_static_streams, open_acquisition

if TYPE_CHECKING:
    from odemis.gui.comp.miccanvas import DblMicroscopeCanvas
    from odemis.gui.cont.stream_bar import StreamBarController
    from odemis.gui.model import MainGUIData, StreamView

# Minimum interval between two saves caused by a change of the corrections (e.g. during a drag)
SAVE_THROTTLE_S = 1.0

OVERVIEW_NAME_PREFIX = "Overview "
# Suffix of the files imported in the project folder (so that find_overviews_in_folder() finds them)
OVERVIEW_FILE_SUFFIX = "-overview.ome.tiff"

# The frames of the views. Other frames (e.g. FM at FIB_VIEW_FM) are only reached through frame corrections.
FM_FRAME: Frame = (model.MD_AT_FLUO, Posture.FM_IMAGING)
SEM_FRAME: Frame = (model.MD_AT_EM, Posture.SEM_IMAGING)

# Posture of the overview streams without posture information, per acquisition type
_DEFAULT_POSTURES = {
    model.MD_AT_EM: Posture.SEM_IMAGING,
    model.MD_AT_FLUO: Posture.FM_IMAGING,
}


def data_to_overview_streams(data: Sequence[Union[model.DataArray, model.DataArrayShadow]]) -> List[StaticStream]:
    """
    Create the overview streams of the images of an overview file.
    :param data: the images of the file
    :returns: one stream per image, named "Overview ..."
    """
    streams = data_to_static_streams(data)
    for s in streams:
        s.name.value = OVERVIEW_NAME_PREFIX + s.name.value
    return streams


def _is_rgb_data(da: Union[model.DataArray, model.DataArrayShadow]) -> bool:
    """
    Check whether an image is RGB(A), with the same rule as data_to_static_streams().
    :param da: the image
    :returns: True if the image is RGB(A)
    """
    md = da.metadata
    if any(k in md for k in (model.MD_WL_LIST, model.MD_IN_WL, model.MD_OUT_WL, model.MD_AR_POLE)):
        return False
    dims = md.get(model.MD_DIMS, "CTZYX"[-da.ndim:])
    return dims in ("CYX", "YXC") and da.shape[dims.index("C")] in (3, 4)


def convert_rgb_data_to_sem(da: Union[model.DataArray, model.DataArrayShadow]) -> model.DataArray:
    """
    Convert RGB(A) data (e.g. an exported SEM image) to SEM data, by taking its first channel.
    :param da: the RGB(A) image
    :returns: the grayscale image, with acquisition type EM
    """
    if isinstance(da, model.DataArrayShadow):
        da = da.getData()
    d = da[:, :, 0] if da.metadata.get(model.MD_DIMS, "CYX") == "YXC" else da[0, :, :]
    md = copy.deepcopy(da.metadata)
    md[model.MD_ACQ_TYPE] = model.MD_AT_EM
    md[model.MD_DIMS] = "YX"
    return model.DataArray(d, md)


def get_stream_center(stream: StaticStream) -> Tuple[float, float]:
    """
    Get the centre (MD_POS) of the image of a stream, without correction.
    :param stream: the overview stream
    :returns: the centre position, in m
    """
    pos = stream.raw[0].metadata.get(model.MD_POS, (0.0, 0.0))
    return float(pos[0]), float(pos[1])


def get_stream_frame(stream: StaticStream) -> Frame:
    """
    Get the frame of a stream: its acquisition type and posture.
    :param stream: the overview stream
    :returns: the frame of the stream
    """
    return stream.acquisitionType.value, stream.posture.value


def get_stream_key(stream: StaticStream) -> Optional[OverviewKey]:
    """
    Get the key which identifies the image of a stream in the project.
    :param stream: the overview stream
    :returns: the filename and in-file index of the image, or None if unknown
    """
    try:
        md = stream.raw[0].metadata
        return md[model.MD_FILENAME], md[model.MD_IN_FILE_INDEX]
    except (LookupError, AttributeError):
        return None


def group_streams_by_file(streams: Iterable[StaticStream]) -> List[Dict[str, Any]]:
    """
    Group the streams per file, as stored in the project.
    :param streams: the overview streams
    :returns: one project image entry per file (streams without file information are skipped)
    """
    entries: Dict[str, Dict[str, Any]] = {}  # filename -> entry
    for stream in streams:
        key = get_stream_key(stream)
        if key is None:
            logging.warning("Skip saving overview stream %s without file information", stream)
            continue
        entry = entries.setdefault(key[0], {IMG_FILENAME: key[0], IMG_IN_FILE_IDS: set()})
        entry[IMG_IN_FILE_IDS].add(key[1])
    return list(entries.values())


class CryoOverviewController:
    """
    Changes the overview streams (main_data.overviews) and their corrections (main_data.overview_corrections
    and main_data.frame_corrections), and saves them in the project (except in the viewer).
    The methods which change the data must be called from the main GUI thread.
    """

    def __init__(self, main_data: "MainGUIData") -> None:
        """
        Subscribe to the corrections, to save the project when they change.
        :param main_data: the main GUI data, holding the overviews and corrections
        """
        self._main_data = main_data
        self._persist = not getattr(main_data, "is_viewer", False)  # The viewer has no project
        self._generation = 0  # Incremented at each reset(), to discard a loading of the previous project
        self._loading = False
        self._loading_entries: List[Dict[str, Any]] = []  # Project file entries being loaded
        self._save_requested = False
        self._save_suppressed = False  # True while changing the corrections without saving them
        # Files whose images were all removed. They stay in the project (with no in-file index), so
        # that they are not detected again as new overview files.
        self._removed_files: Set[str] = set()

        main_data.overview_corrections.subscribe(self._on_correction_change)
        main_data.frame_corrections.subscribe(self._on_correction_change)

    # Persistence

    def _on_correction_change(self, _: Dict) -> None:
        """
        Request a (throttled) save of the project, unless the corrections are being set without saving.
        :param _: the new corrections (unused)
        """
        if self._persist and not self._save_suppressed:
            self._save_requested = True
            self._throttled_save()

    @wxlimit_invocation(SAVE_THROTTLE_S)
    def _throttled_save(self) -> None:
        """
        Save the project if still requested. Called at most once per SAVE_THROTTLE_S.
        """
        if self._save_requested:  # Not saved in the meantime
            self._save_now()

    def _save_now(self) -> None:
        """
        Save the project, or postpone it to the end of the loading, as main_data.overviews is incomplete.
        """
        if not self._persist:
            return
        if self._loading:
            self._save_requested = True
            return
        self._write_project()

    def _write_project(self) -> None:
        """
        Write the project file. A failure is logged, not raised.
        """
        self._save_requested = False
        try:
            save_project(self._main_data)
        except Exception:
            logging.exception("Failed to save the project")

    def _set_corrections_without_save(self, **corrections: Dict) -> None:
        """
        Set correction VAs of main_data without requesting a save.
        :param corrections: the new value of each VA, by name (e.g. overview_corrections={})
        """
        self._save_suppressed = True
        try:
            for name, value in corrections.items():
                getattr(self._main_data, name).value = value
        finally:
            self._save_suppressed = False

    # Overview streams

    def get_posture(self, stream: StaticStream, posture: Optional[Posture] = None) -> Optional[Posture]:
        """
        Find the posture in which the image of a stream was acquired.
        :param stream: the overview stream
        :param posture: the posture known by the caller (e.g. just after acquiring), or None
        :returns: the given posture, else the posture of the stage position of the image, else the
            default posture of its acquisition type
        """
        if posture is not None:
            return posture
        pm = getattr(self._main_data, "posture_manager", None)
        stage_pos = stream.raw[0].metadata.get(model.MD_STAGE_POSITION_RAW)
        if pm is not None and stage_pos is not None:
            try:
                posture = pm.get_current_posture(position=stage_pos)
            except Exception as ex:
                logging.warning("Failed to find the posture of overview %s: %s", stream.name.value, ex)
            else:
                if posture not in (Posture.UNKNOWN, Posture.LOADING):
                    return posture
        return _DEFAULT_POSTURES.get(stream.acquisitionType.value)

    def _find_overview(self, key: OverviewKey) -> Optional[StaticStream]:
        """
        Find the overview stream of an image.
        :param key: the filename and in-file index of the image
        :returns: the overview stream, or None if not loaded
        """
        return next((s for s in self._main_data.overviews.value if get_stream_key(s) == key), None)

    def _merge_overviews(self, streams: Iterable[StaticStream]) -> List[StaticStream]:
        """
        Add streams to main_data.overviews, in one update, skipping the ones already present (same file and index).
        :param streams: the overview streams to add
        :returns: the streams added
        """
        overviews = list(self._main_data.overviews.value)  # A new list, so that the VA notifies
        keys = {get_stream_key(s) for s in overviews} - {None}
        added = []
        for s in streams:
            key = get_stream_key(s)
            if s in overviews or key in keys:
                logging.debug("Overview %s already loaded, skipping it", s.name.value)
                continue
            overviews.append(s)
            added.append(s)
            if key is not None:
                keys.add(key)
                self._removed_files.discard(key[0])
        if added:
            self._main_data.overviews.value = overviews
        return added

    def load_project(self, entries: List[Dict[str, Any]], overview_corrections: Dict[OverviewKey, Dict[str, Any]],
                     frame_corrections: Dict[Any, Dict[str, Any]]) -> None:
        """
        Set the corrections of the project, and load its overview files in a background thread
        (missing files are skipped). The project is saved at the end of the loading.
        :param entries: the overview entries of the project file
        :param overview_corrections: the exact corrections, as in main_data.overview_corrections
        :param frame_corrections: the frame corrections, as in main_data.frame_corrections
        """
        self._set_corrections_without_save(overview_corrections=overview_corrections,
                                           frame_corrections=frame_corrections)
        self._removed_files = {str(e[IMG_FILENAME]) for e in entries if e.get(IMG_IN_FILE_IDS) == []}
        self._loading = True
        self._loading_entries = list(entries)
        threading.Thread(target=self._load_overviews, args=(list(entries), self._generation),
                         name="Overview loader", daemon=True).start()

    def get_project_overview_entries(self) -> List[Dict[str, Any]]:
        """
        List the overview entries to store in the project file.
        :returns: the overview entries of the project file: the loaded files, the removed files (with no
            in-file index), and while loading, the files not loaded yet
        """
        images = group_streams_by_file(self._main_data.overviews.value)
        present = {str(image[IMG_FILENAME]) for image in images}
        for entry in self._loading_entries:  # Empty when not loading
            filename = str(entry[IMG_FILENAME])
            if filename not in present and filename not in self._removed_files:
                images.append(dict(entry))
                present.add(filename)
        images.extend({IMG_FILENAME: f, IMG_IN_FILE_IDS: []} for f in sorted(self._removed_files - present))
        return images

    def _load_overviews(self, entries: List[Dict[str, Any]], generation: int) -> None:
        """
        Open the overview files and create the streams. Runs in a background thread.
        :param entries: the overview entries of the project file
        :param generation: the generation of the project, passed to _on_overviews_loaded()
        """
        streams = []
        try:
            for entry in entries:
                filename = str(entry[IMG_FILENAME])
                in_file_ids = entry.get(IMG_IN_FILE_IDS)
                if in_file_ids == []:
                    continue  # All the images were removed
                if not Path(filename).is_file():
                    logging.info("Overview file %s not found, skipping it", filename)
                    continue
                data = open_acquisition(filename)
                if not data:
                    logging.warning("Failed to open overview file %s, skipping it", filename)
                    continue
                data = [d for d in data if in_file_ids is None or d.metadata.get(model.MD_IN_FILE_INDEX) in in_file_ids]
                for s in data_to_overview_streams(data):
                    s.posture.value = self.get_posture(s)
                    streams.append(s)
        except Exception:
            logging.exception("Failed to load the overview images")
        finally:
            self._on_overviews_loaded(streams, generation)

    @call_in_wx_main
    def _on_overviews_loaded(self, streams: List[StaticStream], generation: int) -> None:
        """
        Add the loaded streams, end the loading, and save the project.
        :param streams: the overview streams loaded
        :param generation: the generation of the project when the loading started. If it changed, the
            streams belong to a previous project and are discarded.
        """
        if generation != self._generation:
            logging.info("Project changed while loading the overviews, discarding %d streams", len(streams))
            return
        added = self._merge_overviews(streams)
        logging.debug("Loaded %d overview streams", len(added))
        self._loading = False
        self._loading_entries = []
        self._drop_orphaned_corrections()
        self._save_now()  # Store what was actually found (e.g. new or missing files)

    def _drop_orphaned_corrections(self) -> None:
        """
        Drop the exact corrections of the images not loaded (e.g. a missing file). Call only when nothing is loading.
        """
        keys = {get_stream_key(s) for s in self._main_data.overviews.value}
        corrections = self._main_data.overview_corrections.value
        kept = {k: c for k, c in corrections.items() if k in keys}
        if len(kept) != len(corrections):
            logging.info("Dropping %d exact corrections of overviews not found", len(corrections) - len(kept))
            self._set_corrections_without_save(overview_corrections=kept)

    def add_overview(self, streams: Sequence[StaticStream], posture: Optional[Posture] = None) -> None:
        """
        Add the streams of an acquired (or imported) overview, and save the project.
        :param streams: the overview streams to add
        :param posture: the posture of the acquisition, or None to find it from the metadata
        """
        for s in streams:
            s.posture.value = self.get_posture(s, posture)
        self._merge_overviews(streams)
        self._save_now()

    def remove_overview(self, stream: StaticStream) -> None:
        """
        Remove an overview stream and its exact correction (and its use as reference), and save the project.
        :param stream: the overview stream to remove
        """
        key = get_stream_key(stream)
        overviews = [s for s in self._main_data.overviews.value if s is not stream]
        if len(overviews) != len(self._main_data.overviews.value):
            self._main_data.overviews.value = overviews
        if key is not None:
            if not any((get_stream_key(s) or ("",))[0] == key[0] for s in overviews):
                self._removed_files.add(key[0])
            corrections = {}
            for k, c in self._main_data.overview_corrections.value.items():
                if k != key:
                    refs = [r for r in c.get(CORRECTION_REFERENCE, []) if tuple(r) != key]
                    corrections[k] = dict(c, **{CORRECTION_REFERENCE: refs})
            if corrections != self._main_data.overview_corrections.value:
                self._set_corrections_without_save(overview_corrections=corrections)
        self._save_now()

    def import_overview_data(self, data: Sequence[Union[model.DataArray, model.DataArrayShadow]],
                             path: Union[str, Path]) -> List[StaticStream]:
        """
        Import image data as overview (RGB converted to SEM), copied in the project folder (except in the viewer).
        :param data: the images to import
        :param path: the file the images come from
        :returns: the streams added
        """
        path = Path(path)
        if not data:
            logging.warning("No data found in %s, not importing it", path)
            return []
        data = [convert_rgb_data_to_sem(d) if _is_rgb_data(d) else d for d in data]

        if self._persist:
            out_path = self._get_import_filename(Path(self._main_data.tab.value.conf.pj_last_path), path)
            data = [d.getData() if isinstance(d, model.DataArrayShadow) else d for d in data]
            logging.info("Importing %s as overview %s", path, out_path)
            tiff.export(str(out_path), data, pyramid=True)
            data = open_acquisition(out_path)
        else:
            for i, d in enumerate(data):  # Normally already set by the reader
                d.metadata.setdefault(model.MD_FILENAME, str(path))
                d.metadata.setdefault(model.MD_IN_FILE_INDEX, i)

        streams = data_to_overview_streams(data)
        self.add_overview(streams)
        return streams

    @staticmethod
    def _get_import_filename(project_dir: Path, path: Path) -> Path:
        """
        Pick the filename of the copy of an imported file, without overwriting an existing file.
        :param project_dir: the project folder
        :param path: the imported file
        :returns: <project_dir>/<name>-overview.ome.tiff, with a number added if it already exists
        """
        name = Path(dataio.splitext(path)[0]).name
        out_path = project_dir / f"{name}{OVERVIEW_FILE_SUFFIX}"
        i = 1
        while out_path.exists():
            i += 1
            out_path = project_dir / f"{name}-{i}{OVERVIEW_FILE_SUFFIX}"
        return out_path

    def reset(self) -> None:
        """
        Forget all the overviews and corrections (on project change), after saving any pending change.
        """
        if self._save_requested and self._persist:
            self._write_project()
        self._generation += 1
        self._loading = False
        self._loading_entries = []
        self._removed_files = set()
        self._main_data.overviews.value = []
        self._set_corrections_without_save(overview_corrections={}, frame_corrections={})

    # Corrections

    def get_correction(self, stream: StaticStream, reference: Frame) -> Dict[str, Any]:
        """
        Compute the correction which moves a stream onto a view frame: the first of its exact correction, the
        inverse of a paired correction, or none, which leads to the reference through the frame corrections.
        :param stream: the overview stream
        :param reference: the frame of the view
        :returns: the correction metadata (MD_*_COR), or an empty dict
        """
        if get_stream_frame(stream) == reference:
            return {}
        exact = self._main_data.overview_corrections.value.get(get_stream_key(stream))
        if exact is not None and self._get_correlation_frame(exact) == reference:
            return dict(exact[CORRECTION_METADATA])  # As made by the user

        center = get_stream_center(stream)
        rotation = stream.raw[0].metadata.get(model.MD_ROTATION, 0.0)
        for start, start_frame in self._get_start_corrections(stream, center, rotation):
            path = self._find_frame_path(start_frame, reference, rotation)
            if path is not None:
                return start.then(path).to_correction(center)
        return {}

    def _get_start_corrections(self, stream: StaticStream, center: Tuple[float, float],
                               rotation: float) -> Iterator[Tuple[img_md.CorrectionTransform, Frame]]:
        """
        Yield the image specific corrections of a stream, with the frame they move it onto, by preference:
        its exact correction, the inverse of the corrections paired to its file, and no correction.
        :param stream: the overview stream
        :param center: the centre of the image of the stream, in m
        :param rotation: the MD_ROTATION of the image of the stream
        :returns: (correction, frame) pairs
        """
        key = get_stream_key(stream)
        corrections = self._main_data.overview_corrections.value
        if key in corrections:
            yield (img_md.CorrectionTransform.from_correction(corrections[key][CORRECTION_METADATA], center, rotation),
                   self._get_correlation_frame(corrections[key]))
        if key is not None:
            for paired_key, correction in corrections.items():
                if not any(tuple(r)[0] == key[0] for r in correction.get(CORRECTION_REFERENCE, [])):
                    continue
                paired = self._find_overview(paired_key)
                # Not loaded (yet: the views will compute the correction again), or correlated to another frame
                if paired is None or self._get_correlation_frame(correction) != get_stream_frame(stream):
                    continue
                paired_rotation = paired.raw[0].metadata.get(model.MD_ROTATION, 0.0)
                tf = img_md.CorrectionTransform.from_correction(correction[CORRECTION_METADATA],
                                                                get_stream_center(paired), paired_rotation)
                yield tf.inverse(), get_stream_frame(paired)
        yield img_md.CorrectionTransform(), get_stream_frame(stream)

    def _get_correlation_frame(self, correction: Dict[str, Any]) -> Frame:
        """
        Find the frame onto which an exact correction moves its image: the frame of its reference images.
        :param correction: the exact correction (with CORRECTION_REFERENCE)
        :returns: the frame of the first loaded reference image (FM_FRAME if none is loaded)
        """
        for ref in correction.get(CORRECTION_REFERENCE, []):
            stream = self._find_overview(tuple(ref))
            if stream is not None:
                return get_stream_frame(stream)
        return FM_FRAME

    def _find_frame_path(self, start: Frame, end: Frame, rotation: float) -> Optional[img_md.CorrectionTransform]:
        """
        Chain the frame corrections along the shortest path between two frames (each usable both ways).
        :param start: the frame to start from
        :param end: the frame to reach
        :param rotation: the MD_ROTATION of the image to correct
        :returns: the chained transformation, or None if there is no path
        """
        edges = collections.defaultdict(list)  # frame -> [(next frame, transformation)]
        for (moving, ref), correction in self._main_data.frame_corrections.value.items():
            tf = img_md.CorrectionTransform.from_correction(correction[CORRECTION_METADATA],
                                                            correction[CORRECTION_PIVOT], rotation)
            edges[moving].append((ref, tf))
            edges[ref].append((moving, tf.inverse()))

        paths = {start: img_md.CorrectionTransform()}
        queue = collections.deque([start])
        while queue:
            frame = queue.popleft()
            if frame == end:
                return paths[frame]
            for next_frame, tf in edges[frame]:
                if next_frame not in paths:
                    paths[next_frame] = paths[frame].then(tf)
                    queue.append(next_frame)
        return None


class CryoOverviewViewController:
    """
    Shows the overview streams of some acquisition types in a view, following main_data.overviews, and
    keeps the correction of their projections up to date. The visibility set by the user is kept.
    """

    def __init__(self, main_data: "MainGUIData", view: "StreamView", reference: Frame,
                 acquisition_types: Iterable[str], stream_bar_controller: Optional["StreamBarController"] = None,
                 canvas: Optional["DblMicroscopeCanvas"] = None, link_panels: bool = True) -> None:
        """
        Show the overviews in the view, and follow the changes of the overviews and corrections.
        :param main_data: the main GUI data, holding the overviews and corrections
        :param view: the view to show the overviews in
        :param reference: the frame of the view (e.g. FM_FRAME), onto which the other images are moved
        :param acquisition_types: the acquisition types (MD_AT_*) of the overview streams to show
        :param stream_bar_controller: if provided, each stream gets a (removable) stream panel
        :param canvas: if provided, it is fit to the overviews added
        :param link_panels: if False, the stream panels act on the focused view instead of this one
        """
        self._main_data = main_data
        self._overview_controller: CryoOverviewController = main_data.overview_controller
        self._view = view
        self._reference = reference
        self._acquisition_types = frozenset(acquisition_types)
        self._sb_ctrl = stream_bar_controller
        self._canvas = canvas
        self._link_panels = link_panels
        self._streams: List[StaticStream] = []  # The overview streams shown in this view
        self._update_scheduled = False  # True when an update after a correction change is pending

        self._prev_remove_callback = None
        if stream_bar_controller is not None:
            # Handle the removal of the overview streams, and pass the other streams to the previous callback
            stream_bar = stream_bar_controller.stream_bar
            self._prev_remove_callback = stream_bar.get_on_user_remove_callback()
            stream_bar.set_on_user_remove_callback(self._on_user_stream_remove)

        # When a projection is added (stream added, or shown again), set its correction
        view.stream_tree.flat.subscribe(self._update_projections, init=True)
        main_data.overview_corrections.subscribe(self._on_correction_change)
        main_data.frame_corrections.subscribe(self._on_correction_change)
        main_data.overviews.subscribe(self._on_overviews, init=True)

    @call_in_wx_main
    def _on_overviews(self, _: List[StaticStream]) -> None:
        """
        Add to the view the new overviews of its acquisition types, and remove the ones removed.
        :param _: the overview streams (unused, the current value is read instead)
        """
        # Read the current value, as it might have changed since the call
        streams = [s for s in self._main_data.overviews.value if s.acquisitionType.value in self._acquisition_types]
        removed = [s for s in self._streams if s not in streams]
        added = [s for s in streams if s not in self._streams]

        for s in removed:
            self._streams.remove(s)
            if self._sb_ctrl is not None:
                self._sb_ctrl.remove_view_stream(s)
            self._view.removeStream(s)

        for s in added:
            self._streams.append(s)
            if self._sb_ctrl is not None:
                self._sb_ctrl.add_view_stream(s, self._view, removable=True, link_view=self._link_panels)
            else:
                self._view.addStream(s)

        # The correction of a stream can depend on the other streams (e.g. paired image)
        self._update_projections(self._view.getProjections())
        if added:
            self._fit_to_streams(added)

    def _fit_to_streams(self, streams: List[StaticStream]) -> None:
        """
        Fit the canvas to the given streams, with their correction.
        :param streams: the overview streams to fit to
        """
        if self._canvas is None:
            return
        bboxes = []
        for s in streams:
            md = dict(s.raw[0].metadata, **self._overview_controller.get_correction(s, self._reference))
            try:
                bboxes.append(img_md.get_bounding_box(s.raw[0], md))
            except (LookupError, ValueError):
                continue
        if bboxes:
            left, top, right, bottom = zip(*bboxes)
            self._canvas.fit_to_bbox((min(left), min(top), max(right), max(bottom)))

    def _on_correction_change(self, _: Dict) -> None:
        """
        Schedule an update of the correction of the projections, as it depends on the corrections changed.
        The corrections are often changed together (frame and exact corrections), so a single update is
        scheduled for all the changes made before the GUI thread is idle.
        :param _: the new corrections (unused)
        """
        if not self._update_scheduled:
            self._update_scheduled = True
            wx.CallAfter(self._on_correction_change_update)

    def _on_correction_change_update(self) -> None:
        """
        Update the correction of the projections, after one or more correction changes.
        """
        self._update_scheduled = False
        self._update_projections(self._view.getProjections())

    def _update_projections(self, projections: List[Any]) -> None:
        """
        Set the correction of the projections of the overview streams.
        :param projections: the projections (or streams) of the view
        """
        for p in projections:
            if isinstance(p, RGBSpatialProjection) and p.stream in self._streams:
                # Only notifies if the correction changed
                p.metadata_correction.value = self._overview_controller.get_correction(p.stream, self._reference)

    def _on_user_stream_remove(self, stream: StaticStream) -> None:
        """
        Remove the overview when the user removes its stream panel, else pass on to the previous callback.
        :param stream: the stream removed by the user
        """
        if stream in self._streams:
            self._overview_controller.remove_overview(stream)
        elif self._prev_remove_callback is not None:
            self._prev_remove_callback(stream)
