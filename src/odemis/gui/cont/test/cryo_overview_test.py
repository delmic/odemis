#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on 8 Dec 2026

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
import unittest
from types import SimpleNamespace

import numpy

from odemis import model
from odemis.acq.move import Posture
from odemis.acq.stream import StaticFluoStream, StaticSEMStream, StaticStream
from odemis.gui.cont.cryo_overview import FM_FRAME, SEM_FRAME, CryoOverviewController
from odemis.util import img_md

logging.getLogger().setLevel(logging.DEBUG)

SEM_FILE = "/project/1-overview.ome.tiff"
FM_FILE = "/project/2-overview.ome.tiff"
EXACT = {model.MD_POS_COR: (1e-6, -2e-6), model.MD_ROTATION_COR: 0.01, model.MD_PIXEL_SIZE_COR: (1.01, 1.01)}
FRAME_COR = {model.MD_POS_COR: (-3e-6, 4e-6), model.MD_ROTATION_COR: -0.02, model.MD_PIXEL_SIZE_COR: (0.99, 0.99)}
SEM_TO_FM = (SEM_FRAME, FM_FRAME)


def make_stream(klass: type, filename: str, index: int, pos: tuple) -> StaticStream:
    """
    Create an overview stream for the tests.
    :param klass: the class of the stream (e.g. StaticSEMStream)
    :param filename: the MD_FILENAME of the image
    :param index: the MD_IN_FILE_INDEX of the image
    :param pos: the centre (MD_POS) of the image, in m
    :returns: a stream of class klass, with the metadata of an overview image centred at pos
    """
    acq_type = model.MD_AT_EM if klass is StaticSEMStream else model.MD_AT_FLUO
    md = {model.MD_FILENAME: filename, model.MD_IN_FILE_INDEX: index, model.MD_POS: pos,
          model.MD_PIXEL_SIZE: (1e-6, 1e-6), model.MD_ACQ_TYPE: acq_type}
    return klass(f"s{index}", model.DataArray(numpy.zeros((8, 8), dtype=numpy.uint16), md))


def correct(cor: dict, pivot: tuple, center: tuple) -> dict:
    """
    Compute the expected correction of an image, from a correction made for another image.
    :param cor: the correction metadata
    :param pivot: the centre of the image cor was made for, in m
    :param center: the centre of the image to correct, in m
    :returns: the correction cor (made for the image at pivot) for the image at center
    """
    return img_md.CorrectionTransform.from_correction(cor, pivot).to_correction(center)


def correct_inverse(cor: dict, pivot: tuple, center: tuple) -> dict:
    """
    Compute the expected inverse correction of an image, from a correction made for another image.
    :param cor: the correction metadata
    :param pivot: the centre of the image cor was made for, in m
    :param center: the centre of the image to correct, in m
    :returns: the inverse of the correction cor (made for the image at pivot) for the image at center
    """
    return img_md.CorrectionTransform.from_correction(cor, pivot).inverse().to_correction(center)


class TestCryoOverviewController(unittest.TestCase):

    def setUp(self):
        # As in the viewer: no project to save, no posture manager
        self.main_data = SimpleNamespace(
            is_viewer=True, posture_manager=None, overviews=model.ListVA(),
            overview_corrections=model.VigilantAttribute({}), frame_corrections=model.VigilantAttribute({}))
        self.controller = CryoOverviewController(self.main_data)
        self.sem = make_stream(StaticSEMStream, SEM_FILE, 0, (1e-3, 2e-3))
        self.fm0 = make_stream(StaticFluoStream, FM_FILE, 0, (1.1e-3, 2.1e-3))
        self.fm1 = make_stream(StaticFluoStream, FM_FILE, 1, (1.1e-3, 2.1e-3))
        self.controller.add_overview([self.sem, self.fm0, self.fm1])
        self.main_data.frame_corrections.value = {SEM_TO_FM: {"metadata": FRAME_COR, "pivot": (0.0, 0.0)}}

    def test_default_postures(self):
        """Streams without posture information get the posture of the frame of their acquisition type."""
        self.assertEqual(self.fm0.posture.value, Posture.FM_IMAGING)
        self.assertEqual(self.sem.posture.value, Posture.SEM_IMAGING)

    def test_sem_frame_correction(self):
        """Without exact correction, SEM is moved onto FM by the frame correction."""
        self.assertEqual(self.controller.get_correction(self.sem, FM_FRAME), correct(FRAME_COR, (0.0, 0.0), (1e-3, 2e-3)))

    def test_reference_not_corrected(self):
        """The streams of the reference acquisition type are never corrected."""
        self.assertEqual(self.controller.get_correction(self.fm0, FM_FRAME), {})
        self.assertEqual(self.controller.get_correction(self.sem, SEM_FRAME), {})

    def test_sem_exact_wins_over_frame_correction(self):
        """An SEM stream with an exact correction gets it, even if there is a frame correction."""
        self.main_data.overview_corrections.value = {(SEM_FILE, 0): {"metadata": EXACT, "reference": []}}
        self.assertEqual(self.controller.get_correction(self.sem, FM_FRAME), EXACT)

    def test_fm_paired_sem_correction(self):
        """FM in the SEM frame: inverse of the SEM correction it is paired with, same for every channel."""
        self.main_data.overview_corrections.value = {(SEM_FILE, 0): {"metadata": EXACT, "reference": [(FM_FILE, 0)]}}
        expected = correct_inverse(EXACT, (1e-3, 2e-3), (1.1e-3, 2.1e-3))
        self.assertEqual(self.controller.get_correction(self.fm0, SEM_FRAME), expected)
        self.assertEqual(self.controller.get_correction(self.fm1, SEM_FRAME), expected)

    def test_fm_frame_correction(self):
        """FM in the SEM frame without paired SEM correction: inverse of the frame correction."""
        self.main_data.overview_corrections.value = {(SEM_FILE, 0): {"metadata": EXACT, "reference": []}}
        expected = correct_inverse(FRAME_COR, (0.0, 0.0), (1.1e-3, 2.1e-3))
        self.assertEqual(self.controller.get_correction(self.fm0, SEM_FRAME), expected)

    def test_sem_other_posture_in_sem_frame(self):
        """An SEM stream of another posture than the SEM frame is moved onto it, if a path exists."""
        self.sem.posture.value = Posture.MILLING
        self.assertEqual(self.controller.get_correction(self.sem, SEM_FRAME), {})  # No correction from MILLING
        self.main_data.frame_corrections.value = {
            **self.main_data.frame_corrections.value,
            ((model.MD_AT_EM, Posture.MILLING), FM_FRAME): {"metadata": EXACT, "pivot": (0.0, 0.0)}}
        milling = img_md.CorrectionTransform.from_correction(EXACT, (0.0, 0.0))
        sem = img_md.CorrectionTransform.from_correction(FRAME_COR, (0.0, 0.0))
        expected = milling.then(sem.inverse()).to_correction((1e-3, 2e-3))
        self.assertEqual(self.controller.get_correction(self.sem, SEM_FRAME), expected)

    def test_remove_overview(self):
        """Removing a stream removes its exact correction, and its key from the references."""
        self.main_data.overview_corrections.value = {
            (SEM_FILE, 0): {"metadata": EXACT, "reference": [(FM_FILE, 0), (FM_FILE, 1)]}}
        self.controller.remove_overview(self.fm0)
        self.assertEqual(self.main_data.overview_corrections.value,
                         {(SEM_FILE, 0): {"metadata": EXACT, "reference": [(FM_FILE, 1)]}})
        self.controller.remove_overview(self.sem)
        self.assertEqual(self.main_data.overviews.value, [self.fm1])
        self.assertEqual(self.main_data.overview_corrections.value, {})

    def test_removed_file_kept_in_project(self):
        """A file whose images were all removed stays in the project, with no in-file index."""
        self.controller.remove_overview(self.fm0)
        self.controller.remove_overview(self.sem)
        self.assertEqual(self.controller.get_project_overview_entries(),
                         [{"filename": FM_FILE, "in_file_indices": {1}}, {"filename": SEM_FILE, "in_file_indices": []}])

    def test_orphaned_corrections_dropped(self):
        """After loading, the exact corrections of images which are not loaded are dropped."""
        missing = ("/project/renamed-overview.ome.tiff", 0)
        self.main_data.overview_corrections.value = {
            (SEM_FILE, 0): {"metadata": EXACT, "reference": []}, missing: {"metadata": EXACT, "reference": []}}
        self.controller._drop_orphaned_corrections()
        self.assertEqual(list(self.main_data.overview_corrections.value), [(SEM_FILE, 0)])

    def test_entries_not_loaded_yet_kept(self):
        """While loading, the entries of the project file not loaded yet stay in the project."""
        other = {"filename": "/project/3-overview.ome.tiff", "in_file_indices": [0]}
        self.controller._loading = True  # As during load_project()
        self.controller._loading_entries = [{"filename": SEM_FILE, "in_file_indices": [0]}, other]
        entries = self.controller.get_project_overview_entries()
        self.assertEqual([e["filename"] for e in entries], [SEM_FILE, FM_FILE, other["filename"]])


if __name__ == "__main__":
    unittest.main()
