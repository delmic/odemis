# -*- coding: utf-8 -*-
"""
Created on 15 April 2026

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
"""
import logging
import json
import os
import re
from packaging.version import Version
from pathlib import Path
from typing import Any, Dict, List, Iterable, Optional, Tuple
from odemis.acq.move import Posture
from odemis.util.filepath import is_relative_to


# This lookup is to go from legacy int based postures to enum based postures.
# The lookup can later be extended when changing the enum values. For instance, when we change Posture.FM_IMAGING's
# value from FM IMAGING to FM ORTHO, we can add an entry: "FM IMAGING": Posture.FM_IMAGING, which would then map to the
# new value. This however would require to update the migration logic a bit to discern strings from ints.
LEGACY_POSTURE_REGISTRY = {
    -1: Posture.UNKNOWN,
     0: Posture.LOADING,
     1: Posture.IMAGING,
     2: Posture.ALIGNMENT,
     3: Posture.COATING,
     4: Posture.LOADING_PATH,
     5: Posture.MILLING,
     6: Posture.SEM_IMAGING,
     7: Posture.FM_IMAGING,
     8: Posture.GRID_1,
     9: Posture.GRID_2,
    10: Posture.THREE_BEAMS,
    11: Posture.FIB_IMAGING,
    12: Posture.FIB_VIEW_FM,
}

PROJECT_NAME = "project.json"
PROJECT_VERSION = "1.2"
LEGACY_PROJECT_NAME = "features.json"
IMG_FILENAME = "filename"
IMG_IN_FILE_IDS = "in_file_indices"
IMG_IN_FILE_ID = "in_file_index"
# Keys of the overview corrections (see CRYO_PROJECT_CHANGELOG.md)
CORRECTION_METADATA = "metadata"
CORRECTION_REFERENCE = "reference"
CORRECTION_PIVOT = "pivot"
CORRECTION_MOVING = "moving"
FRAME_ACQ_TYPE = "acquisition_type"
FRAME_POSTURE = "posture"

OverviewKey = Tuple[str, int]  # (absolute filename, in-file index) of an overview image
Frame = Tuple[str, Optional[Posture]]  # (MD_AT_*, posture): coordinate system of a set of images
FrameCorrectionKey = Tuple[Frame, Frame]  # (moving frame, reference frame)
TRASH_SUFFIX = "_trash"

# Characters which are not allowed in a feature name, as it's also used as directory name
_UNSAFE_NAME_CHARS = re.compile(r'[\x00-\x1f\x7f/\\<>:"|?*]')


def sanitize_feature_name(name: str) -> str:
    """
    Make a feature name safe to be used as a file or directory name: path separators, control characters and
    other special characters are replaced by an underscore, and leading/trailing spaces and dots are removed
    (so that the name can never be "." or ".." nor hidden).
    :param name: the proposed feature name
    :return: the sanitized name (which can be empty if nothing usable remained)
    """
    return _UNSAFE_NAME_CHARS.sub("_", name).strip(" .")


def get_feature_dir(project_dir: os.PathLike, name: str) -> Optional[Path]:
    """
    Get the directory where the data of a feature is stored, which is always directly inside the project directory.
    :param project_dir: path to the project directory
    :param name: the name of the feature
    :return: the path of the feature directory (which may not exist yet), or None if the name doesn't allow
    to get a valid directory inside the project directory.
    """
    safe_name = sanitize_feature_name(name)
    if not safe_name:
        return None
    project_dir = Path(project_dir)
    feature_dir = project_dir / safe_name
    if feature_dir.parent != project_dir:
        return None
    return feature_dir


def trash_feature_dir(feature_dir: os.PathLike) -> Optional[Path]:
    """
    Move a feature directory out of the way, by appending "_trash" to its name. As feature names are auto-generated,
    a deleted name can be reused by a new feature, so the trashed directory must never conflict with a new
    one (nor with an earlier trashed one). Nothing is deleted.
    :param feature_dir: the directory to move
    :return: the new path of the directory, or None if there was nothing to move or it failed
    """
    feature_dir = Path(feature_dir)
    if not feature_dir.is_dir():
        return None

    trash_dir = feature_dir.with_name(feature_dir.name + TRASH_SUFFIX)
    i = 1
    while trash_dir.exists():
        i += 1
        trash_dir = feature_dir.with_name(f"{feature_dir.name}{TRASH_SUFFIX}{i}")

    try:
        feature_dir.rename(trash_dir)
    except OSError:
        logging.exception(f"Failed to move feature directory {feature_dir} to {trash_dir}")
        return None
    return trash_dir


def save_project(main_data: "CryoMainGUIData") -> None:
    """
    Save the project to file based on Odemis GUI data.
    :param main_data: the application GUI data
    """
    project_dir = main_data.tab.value.conf.pj_last_path
    filename = Path(project_dir) / PROJECT_NAME
    tmp_filename = filename.with_name(f".{filename.name}.tmp")
    try:
        with open(tmp_filename, "w") as jsonfile:
            json.dump(serialize_project_data(main_data), jsonfile, indent=4)
            jsonfile.flush()
            os.fsync(jsonfile.fileno())
        # Only reached when writing to tmp file succeeded, preventing us from saving corrupted data
        tmp_filename.replace(filename)
    except Exception as e:
        # We don't delete the temporary file here, since it can be useful for debugging post-mortem.
        logging.warning(f"Save failed! The original project file was preserved. Error: {e}")


def read_project_file(project_file: os.PathLike) -> List["CryoFeature"]:
    """
    Read the provided project file and return its contents as is
    :param project_file: path to a json project file
    :return: loaded project contents
    """
    project_file = Path(project_file)
    if not project_file.exists():
        raise ValueError(f"{project_file.name} file doesn't exists in this location. {project_file}")
    with open(project_file, "r") as jsonfile:
        return json.load(jsonfile)


def load_project(project_dir: os.PathLike) -> dict:
    """
    Load a cryo project based on the project directory, and format its contents into a structured manner.
    Handles legacy projects.

    :param project_dir: path to the project directory
    :return: the loaded project, with the keys "features", "overviews" (absolute filenames),
        "overview_corrections" and "frame_corrections" (as in main_data)
    """
    project_dir = Path(project_dir)
    overview_corrections = {}
    frame_corrections = {}
    try:
        # Read features
        project = read_project_file(project_dir / PROJECT_NAME)
        features = project["features"]
        overviews = project["overviews"]
        # Not present in projects older than 1.2
        overview_corrections = deserialize_overview_corrections(project.get("overview_corrections", []), project_dir)
        frame_corrections = deserialize_frame_corrections(project.get("frame_corrections", []))
        project_version = Version(project.get("version", "0.0"))
        # Section where we can handle backwards compatibility later.
        if project_version.major < 1:
            logging.error(f"Project version {project_version} not supported")
    except ValueError:
        try:
            project = read_project_file(project_dir / LEGACY_PROJECT_NAME)
        except ValueError:
            # Graceful, since legacy method already handles logging.
            project = {"feature_list": []}
        finally:
            # Load overview images, mimicking legacy method, but using pathlib instead
            overview_filenames = project_dir.glob("*overview*.ome.tiff")
            # Legacy projects lacked any bookkeeping of deleted files. Since we did not store the original in-file
            # indices to a project file, we need to recover it here. In order to get the real indices, we need to load
            # the imagedata. Let's populate the indices later, where we load the imagedata, so we don't do it double.
            overviews = [{IMG_FILENAME: str(ovf.relative_to(project_dir))} for ovf in overview_filenames]
            features = project["feature_list"]
            for feature in features:
                filenames = project_dir.glob(f"*-{feature['name']}*")
                images = []
                for filename in filenames:
                    images.append({IMG_FILENAME: str(filename)})
                feature["images"] = images

    # Recover absolute image paths for features
    for feature in features:
        feature["images"] = deserialize_images(feature["images"], project_dir)

    # The feature directory (containing the milling data) is always named after the feature, so it is not stored in
    # the project file (older versions did store it, as an absolute path, which is ignored).
    for feature in features:
        feature.pop("path", None)
        feature_dir = get_feature_dir(project_dir, feature["name"])
        if feature_dir is not None and feature_dir.is_dir():
            feature["path"] = str(feature_dir)

    # Recover absolute image paths for overview images
    overviews = deserialize_images(overviews, project_dir)

    # Feature streams are intentionally not loaded here; they are lazy-loaded
    # on demand by CryoAcquiredStreamsController when a feature is selected.

    # Migrate integer posture keys to string values (legacy format)
    for feature in features:
        for posture_key in list(feature["posture_positions"].keys()):
            try:
                posture_key_int = int(posture_key)
            except ValueError:
                continue  # already a string key, no migration needed
            new_key = LEGACY_POSTURE_REGISTRY.get(posture_key_int, Posture.UNKNOWN).value
            feature["posture_positions"][new_key] = feature["posture_positions"].pop(posture_key)

    # Migrate the single focus position to a focus position per posture (legacy format)
    for feature in features:
        focus_pos = feature["fm_focus_position"]
        if focus_pos and len(focus_pos) == 1 and "z" in focus_pos:
            feature["fm_focus_position"] = {Posture.FM_IMAGING.value: focus_pos}
    return {"overviews": overviews, "features": features,
            "overview_corrections": overview_corrections, "frame_corrections": frame_corrections}


def find_overviews_in_folder(overviews: List[Dict[str, Any]], project_dir: os.PathLike) -> List[Dict[str, Any]]:
    """
    Update the overview list to match the files actually present in the project directory, as the user
    might have renamed or removed overview files. Entries whose file doesn't exist are dropped, and overview
    files (with "overview" in their name) not referenced by the project are added.

    :param overviews: overview entries, with absolute filenames
    :param project_dir: the project directory
    :return: the updated overview list (the one passed is not modified)
    """
    result = []
    for o in overviews:
        if Path(o[IMG_FILENAME]).is_file():
            result.append(o)
        else:
            logging.info("Overview file %s not found, removing it from the project", o[IMG_FILENAME])

    known = {Path(o[IMG_FILENAME]) for o in result}
    for f in sorted(Path(project_dir).glob("*overview*.ome.tiff")):
        if f.is_file() and f not in known:
            logging.info("Detected new overview file %s, adding it to the project", f)
            result.append({IMG_FILENAME: str(f)})

    return result


def serialize_project_data(main_data: "CryoMainGUIData") -> Dict:
    """
    Convert the in-memory project data with complex structure to a serialized form,
    so it can be nicely persisted on disk.
    :param main_data: the application GUI data, with the overview_controller which provides the overview entries
    :return: the serialized project data
    """
    features = main_data.features.value
    overviews = main_data.overview_controller.get_project_overview_entries()
    project_dir = main_data.tab.value.conf.pj_last_path
    feature_list = []
    for feature in features:
        feature_item = {
            'name': feature.name.value,
            'status': feature.status.value,
            'is_collectible': feature.is_collectible,
            'stage_position': feature.stage_position.value,
            'fm_focus_position': feature.fm_focus_position.value,
            'posture_positions': feature.posture_positions,
            "milling_tasks": {k: v.to_dict() for k, v in feature.milling_tasks.items()},
            'milling_alignment_area': feature.milling_alignment_area.value,
            'system_state': feature.system_state,
            'correlation_data': feature.correlation_data.to_dict() if feature.correlation_data  else {},
            'superz_stream_name': feature.superz_stream_name,
            'superz_focused': feature.superz_focused,
            'images': serialize_images(feature.images.value, project_dir),
        }
        if feature.milling_feature_offset.value is not None:
            feature_item['milling_feature_offset'] = feature.milling_feature_offset.value
        feature_list.append(feature_item)

    overview_list = serialize_images(overviews, project_dir)
    return {"version": PROJECT_VERSION, "features": feature_list, "overviews": overview_list,
            "overview_corrections": serialize_overview_corrections(main_data.overview_corrections.value, project_dir),
            "frame_corrections": serialize_frame_corrections(main_data.frame_corrections.value)}


def _to_relative_filename(filename: os.PathLike, project_dir: os.PathLike) -> Optional[str]:
    """
    Convert a filename to the form stored in the project: relative to the project directory.
    :param filename: the absolute filename
    :param project_dir: the project directory
    :returns: the filename relative to the project directory, or None if it is outside of it
    """
    path = Path(filename)
    if not is_relative_to(path, project_dir):
        logging.warning("Skip saving reference to %s, which is outside of the project directory", path)
        return None
    return str(path.relative_to(project_dir))


def _to_absolute_filename(filename: str, project_dir: os.PathLike) -> Optional[str]:
    """
    Convert a filename stored in the project to an absolute filename.
    :param filename: the filename, relative to the project directory
    :param project_dir: the project directory
    :returns: the absolute filename, or None if the filename is not relative
    """
    path = Path(filename)
    if path.is_absolute():
        logging.warning("Skip loading reference to %s: only relative paths are allowed", path)
        return None
    return str(Path(project_dir) / path)


def _serialize_frame(frame: Frame) -> Dict[str, Optional[str]]:
    """
    Convert a frame to its JSON form.
    :param frame: the acquisition type and posture
    :returns: the frame in JSON form
    """
    acq_type, posture = frame
    return {FRAME_ACQ_TYPE: acq_type, FRAME_POSTURE: None if posture is None else Posture(posture).value}


def _deserialize_frame(entry: Dict[str, Optional[str]]) -> Frame:
    """
    Convert a frame from its JSON form.
    :param entry: the output of _serialize_frame()
    :returns: the acquisition type and posture
    :raises ValueError: if the posture is unknown
    """
    posture = entry[FRAME_POSTURE]
    return str(entry[FRAME_ACQ_TYPE]), None if posture is None else Posture(posture)


def _deserialize_metadata(md: Dict[str, Any]) -> Dict[str, Any]:
    """
    Convert correction metadata from its JSON form.
    :param md: the correction metadata, as read from the JSON file
    :returns: the correction metadata, with the JSON lists converted back to tuples
    """
    return {k: tuple(v) if isinstance(v, list) else v for k, v in md.items()}


def serialize_overview_corrections(corrections: Dict[OverviewKey, Dict[str, Any]],
                                   project_dir: os.PathLike) -> List[Dict[str, Any]]:
    """
    Convert the exact corrections of the overviews to their JSON form.
    :param corrections: main_data.overview_corrections
    :param project_dir: the project directory
    :returns: the corrections in JSON form, with filenames relative to the project directory (see
        CRYO_PROJECT_CHANGELOG.md). Corrections of images outside of the project directory are skipped.
    """
    entries = []
    for (filename, index), correction in corrections.items():
        filename_rel = _to_relative_filename(filename, project_dir)
        if filename_rel is None:
            continue
        references = []
        for ref_filename, ref_index in correction.get(CORRECTION_REFERENCE, []):
            ref_filename_rel = _to_relative_filename(ref_filename, project_dir)
            if ref_filename_rel is not None:
                references.append({IMG_FILENAME: ref_filename_rel, IMG_IN_FILE_ID: ref_index})
        entries.append({IMG_FILENAME: filename_rel, IMG_IN_FILE_ID: index,
                        CORRECTION_METADATA: correction[CORRECTION_METADATA], CORRECTION_REFERENCE: references})
    return entries


def deserialize_overview_corrections(entries: List[Dict[str, Any]],
                                     project_dir: os.PathLike) -> Dict[OverviewKey, Dict[str, Any]]:
    """
    Convert the exact corrections of the overviews from their JSON form.
    :param entries: the output of serialize_overview_corrections()
    :param project_dir: the project directory
    :returns: the corrections as in main_data.overview_corrections. Invalid entries are skipped.
    """
    corrections = {}
    for entry in entries:
        try:
            filename = _to_absolute_filename(entry[IMG_FILENAME], project_dir)
            if filename is None:
                continue
            references = []
            for ref in entry.get(CORRECTION_REFERENCE, []):
                ref_filename = _to_absolute_filename(ref[IMG_FILENAME], project_dir)
                if ref_filename is not None:
                    references.append((ref_filename, int(ref[IMG_IN_FILE_ID])))
            corrections[(filename, int(entry[IMG_IN_FILE_ID]))] = {
                CORRECTION_METADATA: _deserialize_metadata(entry[CORRECTION_METADATA]),
                CORRECTION_REFERENCE: references,
            }
        except (KeyError, TypeError, ValueError) as ex:
            logging.warning("Skip loading invalid overview correction %s: %s", entry, ex)
    return corrections


def serialize_frame_corrections(corrections: Dict[FrameCorrectionKey, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Convert the frame corrections to their JSON form.
    :param corrections: main_data.frame_corrections
    :returns: the corrections in JSON form (see CRYO_PROJECT_CHANGELOG.md)
    """
    return [{CORRECTION_MOVING: _serialize_frame(moving), CORRECTION_REFERENCE: _serialize_frame(reference),
             CORRECTION_METADATA: correction[CORRECTION_METADATA], CORRECTION_PIVOT: correction[CORRECTION_PIVOT]}
            for (moving, reference), correction in corrections.items()]


def deserialize_frame_corrections(entries: List[Dict[str, Any]]) -> Dict[FrameCorrectionKey, Dict[str, Any]]:
    """
    Convert the frame corrections from their JSON form.
    :param entries: the output of serialize_frame_corrections()
    :returns: the corrections as in main_data.frame_corrections. Invalid entries (e.g. unknown posture) are skipped.
    """
    corrections = {}
    for entry in entries:
        try:
            key = (_deserialize_frame(entry[CORRECTION_MOVING]), _deserialize_frame(entry[CORRECTION_REFERENCE]))
            corrections[key] = {CORRECTION_METADATA: _deserialize_metadata(entry[CORRECTION_METADATA]),
                                CORRECTION_PIVOT: tuple(entry[CORRECTION_PIVOT])}
        except (KeyError, TypeError, ValueError) as ex:
            logging.warning("Skip loading invalid frame correction %s: %s", entry, ex)
    return corrections


def add_image(images: List[Dict[str, Any]], filename: os.PathLike, indices: Optional[Iterable[int]] = None):
    """
    Add image to a list of images
    :param images: list of images to append to
    :param filename: the filename (full path) of the image to add
    :param indices: the list of sub indices that belong to the image. If not provided, it will be omitted, assuming we
        want to use all channels of the image.
    """
    # Our naming schemes should not allow to add a duplicate filename, so that is not handled here
    images.append({IMG_FILENAME: filename, **({IMG_IN_FILE_IDS: set(indices)} if indices else {})})


def remove_image(images: List[Dict[str, Any]], filename: os.PathLike, indices: Optional[Iterable[int]] = None):
    """
    Remove image from a list of images
    :param images: list of images to remove from
    :param filename: the filename (full path) of the image to remove
    :param indices: the list of sub indices that belong to the image. If not provided, the entire image will be deleted.
    """
    for im in images:
        if Path(filename) == Path(im[IMG_FILENAME]):
            if indices is None:  # If no indices provided, remove the entire image
                images.remove(im)
            else:  # If indices are provided, try to subtract the sets and see if there is anything left
                new_ids = set(im.get(IMG_IN_FILE_IDS, [])) - set(indices)
                if new_ids:  # If there are in-file indices left, overwrite the set when the newly reduced set
                    im[IMG_IN_FILE_IDS] = new_ids
                else:  # Remove entire image if no sub-image is left
                    images.remove(im)
            break  # Nothing left to do


def serialize_images(images: List[Dict[str, Any]], project_dir: os.PathLike) -> List[Dict[str, Any]]:
    """
    Convert a list of images into a serialized form
    :param images: list of images to serialize
    :param project_dir: the project directory
    :return: serialized list of images, containing relative image paths
    """
    images_serialized = []
    for image in images:
        # Everything acquired in Odemis is being stored in the project dir, skip if somehow otherwise.
        image_filename_rel = _to_relative_filename(image[IMG_FILENAME], project_dir)
        if image_filename_rel is None:
            continue
        image_serialized = {IMG_FILENAME: image_filename_rel}
        # In-file ids not always known at this point, so we allow to write an image without the in-file ids.
        if IMG_IN_FILE_IDS in image:
            image_serialized[IMG_IN_FILE_IDS] = list(image[IMG_IN_FILE_IDS])
        images_serialized.append(image_serialized)
    return images_serialized


def deserialize_images(images: List[Dict[str, Any]], project_dir: os.PathLike) -> List[Dict[str, Any]]:
    """
    Convert a list of images back into a form with absolute paths
    :param images: list of images to deserialize
    :param project_dir: the project directory
    :return: deserialized list of images, containing absolute image paths
    """
    images_deserialized = []
    for image in images:
        # Only relative paths are allowed in the project file, skip if somehow otherwise.
        image_filename = _to_absolute_filename(image[IMG_FILENAME], project_dir)
        if image_filename is None:
            continue

        image_deserialized = image.copy()
        image_deserialized[IMG_FILENAME] = image_filename
        images_deserialized.append(image_deserialized)
    return images_deserialized
