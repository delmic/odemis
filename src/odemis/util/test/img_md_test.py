# -*- coding: utf-8 -*-
"""
Copyright © 2026 Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the terms
of the GNU General Public License version 2 as published by the Free Software
Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR
PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
Odemis. If not, see http://www.gnu.org/licenses/.
"""
import logging
import math
import unittest

import numpy

from odemis import model
from odemis.util import img_md, testing, transform

logging.getLogger().setLevel(logging.DEBUG)


class TestImgTransformation(unittest.TestCase):

    def test_get_img_transformation_matrix(self):
        # simplest matrix
        md = {
            model.MD_PIXEL_SIZE: (1.0, 1.0),
            model.MD_ROTATION: 0.0,
            model.MD_SHEAR: 0.0,
        }
        mat = img_md.get_img_transformation_matrix(md)
        numpy.testing.assert_almost_equal(mat, [[1., 0.], [0., -1.]])

        micro = 1.0e-06
        # 90 degrees of rotation
        md = {
            model.MD_PIXEL_SIZE: (micro, micro),
            model.MD_ROTATION: math.pi / 2,
        }
        mat = img_md.get_img_transformation_matrix(md)
        numpy.testing.assert_almost_equal(mat, [[0.0, micro], [micro, 0.0]])

        # 180 degrees of rotation
        md = {
            model.MD_PIXEL_SIZE: (micro, micro),
            model.MD_ROTATION: math.pi,
        }
        mat = img_md.get_img_transformation_matrix(md)
        numpy.testing.assert_almost_equal(mat, [[-micro, 0.0], [0.0, micro]])

        # scale and rotation 45 degrees
        md = {
            model.MD_PIXEL_SIZE: (micro, micro),
            model.MD_ROTATION: math.pi / 4,
        }
        mat = img_md.get_img_transformation_matrix(md)
        sin = math.sin(math.pi / 4) * micro
        numpy.testing.assert_almost_equal(mat, [[sin, sin], [sin, -sin]])

        # scale and rotation 45 degrees
        md = {
            model.MD_PIXEL_SIZE: (micro, micro),
            model.MD_SHEAR: 0.5,
        }
        mat = img_md.get_img_transformation_matrix(md)
        numpy.testing.assert_almost_equal(mat, [[micro, 0.0], [-0.5 * micro, -micro]])

        # everything
        md = {
            model.MD_PIXEL_SIZE: (micro, micro),
            model.MD_ROTATION: math.pi / 4,
            model.MD_SHEAR: 0.1,
        }
        mat = img_md.get_img_transformation_matrix(md)
        numpy.testing.assert_almost_equal(mat, [[7.77817459e-07, sin], [6.36396103e-07, -sin]])

        # nothing
        md = {}
        with self.assertRaises(ValueError): # MD_PIXEL_SIZE must be present
            mat = img_md.get_img_transformation_matrix(md)

    def test_get_img_transformation_md(self):
        simg = numpy.zeros((512, 512), dtype=numpy.uint8)
        smd = {
            model.MD_PIXEL_SIZE: (1e-6, 1e-6),
            model.MD_POS: (-123, 23e-6),
            model.MD_ROTATION: 0.05,
            # model.MD_SHEAR : not defined
        }
        simg = model.DataArray(simg, smd)

        timg = numpy.zeros((512, 512), dtype=numpy.uint8)
        timg = model.DataArray(timg)

        # simplest matrix (unity) => same metadata as input
        mat = numpy.array([[1, 0, 0],
                           [0, 1, 0],
                           [0, 0, 1]])
        omd = img_md.get_img_transformation_md(mat, timg, simg)
        self.assertEqual(omd[model.MD_PIXEL_SIZE], smd[model.MD_PIXEL_SIZE])
        self.assertEqual(omd[model.MD_POS], smd[model.MD_POS])
        self.assertAlmostEqual(omd[model.MD_ROTATION], smd[model.MD_ROTATION])
        self.assertAlmostEqual(omd[model.MD_SHEAR], 0)

    def test_get_tile_md_pos(self):
        TILE_SIZE = 256
        BASE_MD_POS = (10e-6, 50e-6)

        tile_md = {
            model.MD_PIXEL_SIZE: (1e-6, 1e-6),
        }
        orig_md = {
            model.MD_ROTATION: 0.2,
            model.MD_SHEAR: 0.3,
            model.MD_POS: BASE_MD_POS,
            model.MD_PIXEL_SIZE: (1e-6, 1e-6)
        }
        tile = model.DataArray(numpy.zeros((TILE_SIZE, TILE_SIZE), numpy.uint8), tile_md)
        # image with the same size of the tile
        origda = model.DataArray(numpy.zeros((TILE_SIZE, TILE_SIZE), numpy.uint8), orig_md)
        # tile_md_pos should be the same as the full image, as there is only one tile
        tile_md_pos = img_md.get_tile_md_pos((0, 0), (TILE_SIZE, TILE_SIZE), tile, origda)
        self.assertEqual(tile_md_pos, BASE_MD_POS)

        # image with some tiles
        origda = model.DataArray(numpy.zeros((7 * TILE_SIZE, 11 * TILE_SIZE), numpy.uint8), orig_md)
        # tile_md_pos should be the same as the full image, as it is the center tile
        tile_md_pos = img_md.get_tile_md_pos((5, 3), (TILE_SIZE, TILE_SIZE), tile, origda)
        self.assertEqual(tile_md_pos, BASE_MD_POS)

        # image with some tiles
        origda = model.DataArray(numpy.zeros((6 * TILE_SIZE, 10 * TILE_SIZE), numpy.uint8), orig_md)
        tile_md_pos = img_md.get_tile_md_pos((5, 3), (TILE_SIZE, TILE_SIZE), tile, origda)
        numpy.testing.assert_almost_equal(tile_md_pos, [0.000168507098607, -8.76534042110e-05])

        # corner tile
        origda = model.DataArray(numpy.zeros((2000, 1000), numpy.uint8), orig_md)
        tile_md_pos = img_md.get_tile_md_pos((6, 5), (TILE_SIZE, TILE_SIZE), tile, origda)
        numpy.testing.assert_almost_equal(tile_md_pos, [0.0013012299138, -0.00046085531169])

        # 1 x 1 tile_size
        tile = model.DataArray(numpy.zeros((1, 1), numpy.uint8), tile_md)
        origda = model.DataArray(numpy.zeros((6 * TILE_SIZE, 10 * TILE_SIZE), numpy.uint8), orig_md)
        # it should be really close to BASE_MD_POS
        tile_md_pos = img_md.get_tile_md_pos((5, 3), (TILE_SIZE, TILE_SIZE), tile, origda)
        numpy.testing.assert_almost_equal(tile_md_pos, [1.06191683539e-05, 4.94622913898e-05])

        # 1 x 1 tile_size and tile.shape
        origda = model.DataArray(numpy.zeros((101, 201), numpy.uint8), orig_md)
        tile_md_pos = img_md.get_tile_md_pos((100, 50), (1, 1), tile, origda)
        self.assertEqual(tile_md_pos, BASE_MD_POS)

        # Second zoom level. The pixel size of the tile should be twice the value of the
        # pixel size of the image
        tile_md[model.MD_PIXEL_SIZE] = (2e-6, 2e-6)

        tile = model.DataArray(numpy.zeros((TILE_SIZE, TILE_SIZE), numpy.uint8), tile_md)
        # Zoomed image with the same size of the tile. The full image should be
        # twice the size of the image on the second zoom level
        origda = model.DataArray(numpy.zeros((TILE_SIZE * 2, TILE_SIZE * 2), numpy.uint8), orig_md)
        # tile_md_pos should be the same as the zoomed image, as there is only one tile
        tile_md_pos = img_md.get_tile_md_pos((0, 0), (TILE_SIZE, TILE_SIZE), tile, origda)
        self.assertEqual(tile_md_pos, BASE_MD_POS)

        # Third zoom level. The pixel size of the tile should be 4 times the value of the
        # pixel size of the image (2 ** 2)
        tile_md[model.MD_PIXEL_SIZE] = (4e-6, 4e-6)
        tile = model.DataArray(numpy.zeros((TILE_SIZE, TILE_SIZE), numpy.uint8), tile_md)
        # Zoomed image with 4 tiles. The only tile with TILE_SIZE X TILE_SIZE dimensions in
        # this image will be the top-left tile. The others will be smaller
        img_shape = (TILE_SIZE * 8 - 20, TILE_SIZE * 8 - 12)
        origda = model.DataArray(numpy.zeros(img_shape, numpy.uint8), orig_md)

        tile_md_pos = img_md.get_tile_md_pos((0, 0), (TILE_SIZE, TILE_SIZE), tile, origda)
        numpy.testing.assert_almost_equal(tile_md_pos, [-0.0006158036968, 0.00059024084721])
        tile_md_pos = img_md.get_tile_md_pos((0, 1), (TILE_SIZE, TILE_SIZE), tile, origda)
        numpy.testing.assert_almost_equal(tile_md_pos, [-0.00041236630212, -0.000413347328499])
        tile_md_pos = img_md.get_tile_md_pos((1, 1), (TILE_SIZE, TILE_SIZE), tile, origda)
        numpy.testing.assert_almost_equal(tile_md_pos, [0.00065225309200, -0.00051098638647])

    def test_get_tile_md_pos_correction(self):
        """
        The rotation and pixel size corrections (*_COR) should be taken into account
        when computing the tile position, otherwise the tiles are placed at a wrong position
        (with an error depending on the zoom level and the tiles displayed).
        The position correction should not be applied (it's applied later, when
        merging the metadata of the tile).
        """
        TILE_SIZE = 256
        BASE_MD_POS = (10e-6, 50e-6)
        rot_cor = 0.15
        pxs_cor = 1.07
        orig_md = {
            model.MD_POS: BASE_MD_POS,
            model.MD_PIXEL_SIZE: (1e-6, 1e-6),
            model.MD_ROTATION_COR: rot_cor,
            model.MD_PIXEL_SIZE_COR: (pxs_cor, pxs_cor),
            model.MD_POS_COR: (3e-6, -5e-6),
        }
        # Expected transformation: rotation = -rot_cor, pixel size * pxs_cor
        rcos, rsin = math.cos(-rot_cor), math.sin(-rot_cor)
        tmat = numpy.array([[rcos, -rsin], [rsin, rcos]]) @ numpy.array([[1e-6 * pxs_cor, 0],
                                                                       [0, -1e-6 * pxs_cor]])
        origda = model.DataArray(numpy.zeros((6 * TILE_SIZE, 10 * TILE_SIZE), numpy.uint8), orig_md)

        for zoom in (0, 1, 2):
            tile_md = dict(orig_md)
            tile_md[model.MD_PIXEL_SIZE] = (1e-6 * 2 ** zoom, 1e-6 * 2 ** zoom)
            tile = model.DataArray(numpy.zeros((TILE_SIZE, TILE_SIZE), numpy.uint8), tile_md)
            for i in ((0, 0), (1, 0), (1, 1)):
                tile_md_pos = img_md.get_tile_md_pos(i, (TILE_SIZE, TILE_SIZE), tile, origda)
                # Tile center in pixels of the full resolution image, relative to its center
                rel_px = (numpy.array(i) * TILE_SIZE + TILE_SIZE / 2) * 2 ** zoom - numpy.array([10, 6]) * TILE_SIZE / 2
                exp_pos = numpy.array(BASE_MD_POS) + tmat @ rel_px
                numpy.testing.assert_almost_equal(tile_md_pos, exp_pos)


class TestApplyMdCorrections(unittest.TestCase):

    def test_simple(self):
        # Try correction is null (ie, identity)
        md = {model.MD_ROTATION: 0,  # °
              model.MD_PIXEL_SIZE: (1e-6, 1e-6),  # m
              model.MD_POS: (-5e-3, 2e-3),  # m
              model.MD_ROTATION_COR: 0,  # °
              model.MD_PIXEL_SIZE_COR: (1, 1),  # ratio
              model.MD_POS_COR: (0, 0),  # m
              }
        orig_md = dict(md)
        img_md.apply_md_corrections(md)
        for k in [model.MD_ROTATION, model.MD_PIXEL_SIZE, model.MD_POS]:
            self.assertEqual(orig_md[k], md[k])
        for k in [model.MD_ROTATION_COR, model.MD_PIXEL_SIZE_COR, model.MD_POS_COR]:
            self.assertNotIn(k, md)

        # Try the same but using a separate correction metadata
        id_cor = {model.MD_ROTATION_COR: 0,  # °
                  model.MD_PIXEL_SIZE_COR: (1, 1),  # ratio
                  model.MD_POS_COR: (0, 0),  # m
                  }

        orig_md = dict(md)
        img_md.apply_md_corrections(md, id_cor)
        for k in [model.MD_ROTATION, model.MD_PIXEL_SIZE, model.MD_POS]:
            self.assertEqual(orig_md[k], md[k])
        for k in [model.MD_ROTATION_COR, model.MD_PIXEL_SIZE_COR, model.MD_POS_COR]:
            self.assertNotIn(k, md)

        # Check that empty correction metadata is same as identity
        orig_md = dict(md)
        img_md.apply_md_corrections(md, {})
        for k in [model.MD_ROTATION, model.MD_PIXEL_SIZE, model.MD_POS]:
            self.assertEqual(orig_md[k], md[k])
        for k in [model.MD_ROTATION_COR, model.MD_PIXEL_SIZE_COR, model.MD_POS_COR]:
            self.assertNotIn(k, md)

        # Check that providing a metadata without correction data doesn't change
        # anything
        simpl_md = {model.MD_ROTATION: 90,  # °
                    model.MD_PIXEL_SIZE: (17e-8, 17e-8),  # m
                    model.MD_POS: (5e-3, 2e-3),  # m
                    }
        orig_md = dict(simpl_md)
        img_md.apply_md_corrections(simpl_md)
        for k in [model.MD_ROTATION, model.MD_PIXEL_SIZE, model.MD_POS]:
            self.assertEqual(orig_md[k], simpl_md[k])
        for k in [model.MD_ROTATION_COR, model.MD_PIXEL_SIZE_COR, model.MD_POS_COR]:
            self.assertNotIn(k, simpl_md)



def _image_corners(md: dict, shape: tuple[int, int] = (200, 300)) -> numpy.ndarray:
    """
    Compute the corners of an image, to compare images independently of their metadata.
    :param md: the metadata of the image
    :param shape: the shape of the image, in pixels (height, width)
    :returns: the world coordinates of the 4 corners of the image
    """
    mat = img_md.get_img_transformation_matrix(md)
    h, w = shape
    offsets = numpy.array([(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)])
    return numpy.asarray(md[model.MD_POS]) + offsets @ mat.T


def _corrected_corners(md: dict, correction: dict) -> numpy.ndarray:
    """
    Compute the corners of an image, after applying a correction with apply_md_corrections().
    :param md: the metadata of the image
    :param correction: the correction metadata
    :returns: the world coordinates of the 4 corners of the corrected image
    """
    md = dict(md)
    img_md.apply_md_corrections(md, correction)
    return _image_corners(md)


class TestCorrectionTransform(unittest.TestCase):

    def setUp(self):
        self.pivot = (1e-3, -2e-3)
        self.cor = {model.MD_POS_COR: (5e-6, -3e-6), model.MD_ROTATION_COR: 0.05, model.MD_PIXEL_SIZE_COR: (1.02, 1.02)}
        self.md = {model.MD_POS: self.pivot, model.MD_PIXEL_SIZE: (1e-6, 1e-6), model.MD_ROTATION: 0.0}

    def test_pivot_image(self):
        """The correction converted for its own pivot image is the original correction"""
        cor = img_md.CorrectionTransform.from_correction(self.cor, self.pivot).to_correction(self.pivot)
        testing.assert_tuple_almost_equal(cor[model.MD_POS_COR], self.cor[model.MD_POS_COR])
        self.assertEqual(cor[model.MD_ROTATION_COR], self.cor[model.MD_ROTATION_COR])
        self.assertEqual(cor[model.MD_PIXEL_SIZE_COR], self.cor[model.MD_PIXEL_SIZE_COR])

    def test_inverse_round_trip(self):
        """The inverse maps an image by T^-1, so T brings its corners back"""
        md = dict(self.md, **{model.MD_POS: (1.3e-3, -1.8e-3), model.MD_ROTATION: 0.2})
        tf = img_md.CorrectionTransform.from_correction(self.cor, self.pivot)
        inv_cor = tf.inverse().to_correction(md[model.MD_POS])
        numpy.testing.assert_allclose(tf.affine.apply(_corrected_corners(md, inv_cor)),
                                      _image_corners(md), rtol=0, atol=1e-12)

    def test_adjacent_images(self):
        """Two adjacent images are both mapped by T, so they keep their relative layout"""
        rot = 0.3  # Same MD_ROTATION for both images, with anisotropic scaling
        cor = dict(self.cor, **{model.MD_PIXEL_SIZE_COR: (1.05, 0.97)})
        md_a = dict(self.md, **{model.MD_ROTATION: rot})
        md_b = dict(md_a, **{model.MD_POS: (self.pivot[0] + 300e-6 * math.cos(rot),
                                            self.pivot[1] + 300e-6 * math.sin(rot))})
        tf = img_md.CorrectionTransform.from_correction(cor, self.pivot, rot)
        for md in (md_a, md_b):
            numpy.testing.assert_allclose(_corrected_corners(md, tf.to_correction(md[model.MD_POS])),
                                          tf.affine.apply(_image_corners(md)), rtol=0, atol=1e-12)

    def test_move_group(self):
        """Moving two images as a group maps both by the same transformation D∘T"""
        md_b = dict(self.md, **{model.MD_POS: (self.pivot[0] + 300e-6, self.pivot[1] - 100e-6)})
        group_pivot, shift, drot, scale = (1.1e-3, -2.1e-3), (4e-6, -7e-6), 0.1, 1.03
        move = transform.AffineTransform(scale * transform.rotation_matrix_from_angle(-drot))
        tf = img_md.CorrectionTransform.from_correction(self.cor, self.pivot)
        group_move = img_md.CorrectionTransform.from_move(group_pivot, shift, drot, scale)
        for md in (self.md, md_b):
            img_cor = tf.to_correction(md[model.MD_POS])
            new_cor = img_md.CorrectionTransform.from_correction(img_cor, md[model.MD_POS]).then(group_move)
            expected = move.apply(tf.affine.apply(_image_corners(md)) - group_pivot) + group_pivot + shift
            numpy.testing.assert_allclose(_corrected_corners(md, new_cor.to_correction(md[model.MD_POS])),
                                          expected, rtol=0, atol=1e-12)


class TestRotateImage(unittest.TestCase):

    def test_rotate_img_metadata(self):
        """
        Verify that rotating an image around a center of rotation results in
        the correct metadata being set on the image.
        """

        # Expected position calculated with the equation:
        # exp_pos_x = cos(alpha) * (pos_x - cor_x) - sin(alpha) * (pos_y - cor_y) + cor_y
        # exp_pos_y = sin(alpha) * (pos_x - cor_x) + sin(alpha) * (pos_y - cor_y) + cor_y
        test_data = [
            # pos:  {center of rot, rotation,  expected position}
            {"pos": (0, 0), "cor": (0, 0), "rot": 10, "exp_pos": (0, 0)},
            {"pos": (0, 1), "cor": (0, 0), "rot": 90, "exp_pos": (-1, 0)},
            {"pos": (0, 1), "cor": (0, 0), "rot": -90, "exp_pos": (1, 0)},
            {"pos": (123e-6, 24e-7), "cor": (123.0e-6, 2.4e-6), "rot": 5.7, "exp_pos": (123.0e-6, 2.4e-6)},
            {"pos": (123e-6, 24e-7), "cor": (10.0e-6, 24e-6), "rot": 5.7, "exp_pos": (1.24586586e-4, 1.37299314e-05)},
            {"pos": (123e-6, 24e-7), "cor": (10.0e-6, 24e-6), "rot": -5.7, "exp_pos": (1.20295973e-4, -8.7163320e-06)},
        ]

        data = numpy.ones((51, 76))
        for t in test_data:
            md = {model.MD_POS: t["pos"]}
            image = model.DataArray(data, md)
            rotation = math.radians(t["rot"])
            center_of_rot = t["cor"]
            rotated_img = img_md.rotate_img_metadata(image, rotation, center_of_rot)

            self.assertEqual(rotation, rotated_img.metadata[model.MD_ROTATION])
            testing.assert_tuple_almost_equal(t["exp_pos"], rotated_img.metadata[model.MD_POS])
            numpy.testing.assert_array_equal(image, rotated_img)  # The data should not change, only the metadata.


class TestGetCenterOfTiles(unittest.TestCase):

    def setUp(self):
        md = {
              model.MD_DIMS: 'CTZYX',
              model.MD_PIXEL_SIZE: (1e-6, 1e-6),
              model.MD_POS: (0.04, 0.07),
              model.MD_SHEAR: 0.1
             }

        # create rectangular tile sizes of 5 dimensions
        self.size = (1, 1, 1, 600, 400)
        tile1 = model.DataArray(numpy.zeros(self.size), md)
        tile2 = model.DataArray(numpy.zeros(self.size), md)
        tile3 = model.DataArray(numpy.zeros(self.size), md)

        # start index for y-axis
        y_start = 0

        # create a pattern in the tile
        for x in reversed(range(self.size[-2])):
            for y in range(y_start, self.size[-1]):
                tile1[..., x, y] = 1
            y_start += 1

        # create the other 2 tiles by swapping axis of tile1
        tile2 = numpy.flip(tile1, axis=1)
        tile3 = numpy.flip(tile1, axis=0)

        # create a Tuple of 3 tiles
        tile_set = (tile1, tile2, tile3)
        # create a tile collection of 3x3 tiles
        self.tile_collection = (tile_set, tile_set, tile_set)

    def test_get_center_of_tiles(self):
        """
        Verify that using a 5D shaped DA tiles list will return the right
        physical position if compared with input metadata position.
        """
        result_shape = tuple(len(self.tile_collection) * len(self.tile_collection) * elem for elem in self.size[-2:])

        # normal input of CTZYX dimension of DA's in tuple list of tuples
        output_pos = img_md.get_center_of_tiles(self.tile_collection, result_shape)

        # get the middle of the 3x3 tile info
        x_pos = self.tile_collection[1][1].metadata[model.MD_POS][0]
        y_pos = self.tile_collection[1][1].metadata[model.MD_POS][1]

        x_pos_out = round(output_pos[0], 2)
        y_pos_out = round(output_pos[1], 2)

        # check if the x positions match
        self.assertEqual(x_pos_out, x_pos)
        # check if the y positions match
        self.assertEqual(y_pos_out, y_pos)

    def test_get_center_of_tiles_rotated(self):
        """
        Verify that using a 5D shaped DA tiles list which is rotated 90° will
        return the right physical position if compared with input metadata position.
        """
        # rotate 90°
        for x in range(len(self.tile_collection)):
            for y in range(len(self.tile_collection[x])):
                self.tile_collection[x][y].metadata[model.MD_ROTATION] = math.pi/2

        result_shape = tuple(len(self.tile_collection) * len(self.tile_collection) * elem for elem in self.size[-2:])

        # normal input of CTZYX dimension of DA's in tuple list of tuples
        output_pos = img_md.get_center_of_tiles(self.tile_collection, result_shape)

        # get the middle of the 3x3 tile info
        x_pos = self.tile_collection[1][1].metadata[model.MD_POS][0]
        y_pos = self.tile_collection[1][1].metadata[model.MD_POS][1]

        x_pos_out = round(output_pos[0], 2)
        y_pos_out = round(output_pos[1], 2)

        # check if the x positions match
        self.assertEqual(x_pos_out, x_pos)
        # check if the y positions match
        self.assertEqual(y_pos_out, y_pos)

    def test_get_center_of_tiles_single(self):
        """
        Verify that using a 5D shaped DA tiles list containing a single tile will
        return the right physical position if compared with input metadata position.
        """
        single_size = [[self.tile_collection[0][0]]]

        # normal input of CTZYX dimension of DA's in tuple list of tuples
        output_pos = img_md.get_center_of_tiles(single_size, self.tile_collection[0][0].shape)

        x_pos = self.tile_collection[0][0].metadata[model.MD_POS][0]
        y_pos = self.tile_collection[0][0].metadata[model.MD_POS][1]

        # check if the x positions match
        self.assertEqual(output_pos[0], x_pos)
        # check if the y positions match
        self.assertEqual(output_pos[1], y_pos)

    def test_get_center_of_tiles_incorrect_shape(self):
        """
        Verify that using a wrong shaped DA tiles list will raise an IndexError exception.
        """
        new_tiles = []

        for t1 in self.tile_collection:
            new_tile = []
            for t2 in t1:
                # remove the first 2 axis so effectively keep a 3D ZYX array
                new_tile.append(t2[0, 0, :, :, :])
            new_tiles.append(new_tile)

        # using wrong shape forces an IndexError while expected shape is CTZYX
        result_shape = tuple(len(new_tiles) * elem for elem in self.size)

        with self.assertRaises(IndexError):
            img_md.get_center_of_tiles(new_tiles, result_shape)

    def test_get_center_of_tiles_no_pixelsize(self):
        """
        Verify that leaving out PIXEL_SIZE in the metadate DA tiles list will raise a ValueError exception.
        """
        # force ValueError by deleting PIXEL_SIZE from the MD
        del self.tile_collection[0][0].metadata[model.MD_PIXEL_SIZE]
        result_shape = tuple(len(self.tile_collection) * elem for elem in self.size)

        with self.assertRaises(ValueError):
            img_md.get_center_of_tiles(self.tile_collection, result_shape)


class TestGetBoundingBox(unittest.TestCase):

    def setUp(self):
        # create a 5D size and metadata with necessary items
        self.size = (9, 10, 13, 400, 600)
        self.md = {
            model.MD_DIMS: 'CTZYX',
            model.MD_PIXEL_SIZE: (1e-6, 1e-6),
            model.MD_POS: (0.95, 0.07)
        }

    def test_get_bounding_box_normal(self):
        """
        Verify that using a 5D shaped DA will return the right bounding box.
        """
        # create a DA with random values
        new_da = numpy.random.random(self.size)
        new_da = model.DataArray(new_da, self.md)

        output_pos = img_md.get_bounding_box(new_da)

        # set the positions to check for
        pos_x = new_da.metadata[model.MD_POS][0]
        pos_y = new_da.metadata[model.MD_POS][1]

        # check if the min position of the bounding box is the same as half the
        # size of the DA calculating from the middle point on the 0-axis downwards
        expected_pos_x_min = pos_x - self.size[-1] * self.md[model.MD_PIXEL_SIZE][0] / 2
        self.assertEqual(output_pos[0], expected_pos_x_min)

        # check if the max position of the bounding box is the same as half the
        # size of the DA calculating from the middle point on the 0-axis upwards
        expected_pos_x_max = pos_x + self.size[-1] * self.md[model.MD_PIXEL_SIZE][0] / 2
        self.assertEqual(output_pos[2], expected_pos_x_max)

        # check if the min position of the bounding box is the same as half the
        # size of the DA calculating from the middle point on the 1-axis downwards
        expected_pos_y_min = pos_y - self.size[-2] * self.md[model.MD_PIXEL_SIZE][1] / 2
        self.assertEqual(output_pos[1], expected_pos_y_min)

        # check if the max position of the bounding box is the same as half the
        # size of the DA calculating from the middle point on the 1-axis upwards
        expected_pos_y_max = pos_y + self.size[-2] * self.md[model.MD_PIXEL_SIZE][1] / 2
        self.assertEqual(output_pos[3], expected_pos_y_max)

    def test_get_bounding_box_incomplete_metadata(self):
        """
        Verify that removing PIXEL_SIZE in the metadate DA will fail and a LookupError exception is raised.
        """
        # create a DA with random values
        new_da = numpy.random.random(self.size)
        new_da = model.DataArray(new_da, self.md)

        # remove the DIMS key and check if a return value is passed and no exception is raised
        del new_da.metadata[model.MD_DIMS]
        bbox = img_md.get_bounding_box(new_da)
        self.assertTrue(isinstance(bbox, tuple))

        # remove the PIXEL_SIZE key and check if a LookupError is forced
        del self.md[model.MD_PIXEL_SIZE]

        with self.assertRaises(LookupError):
            img_md.get_bounding_box(new_da)

    def test_get_bounding_box_wrong_arrayshape(self):
        """
        Verify that using an unexpected shaped DA will fail and if an IndexError exception is raised.
        The DA is assumed unexpected due to the MD_DIMS stating the DA is supposed to be 5 dims.
        """
        # use an unexpected 2 dimensional shaped DA with random values
        self.size = (4000, 3500)
        new_da = numpy.random.random(self.size)
        new_da = model.DataArray(new_da, self.md)

        # force an IndexError due to wrong DA shape
        with self.assertRaises(IndexError):
            img_md.get_bounding_box(new_da)


if __name__ == "__main__":
    unittest.main()
