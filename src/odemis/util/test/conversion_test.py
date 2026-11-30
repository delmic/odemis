#!/usr/bin/env python3
# -*- coding: utf-8 -*-
'''
Created on 1 Jul 2013

@author: Éric Piel

Copyright © 2013 Éric Piel, Delmic

This file is part of Odemis.

Odemis is free software: you can redistribute it and/or modify it under the terms
of the GNU General Public License version 2 as published by the Free Software
Foundation.

Odemis is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR
PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
Odemis. If not, see http://www.gnu.org/licenses/.
'''
import json
import unittest

import numpy
import yaml

from odemis import model
from odemis.util import conversion
from odemis.util.conversion import (JsonExtraEncoder, YamlExtraDumper,
                                    convert_to_object, ensure_tuple,
                                    reproduce_typed_value, rgba_to_int32,
                                    int32_to_rgba, frgba_to_hex)


class TestConversion(unittest.TestCase):

    def test_wave2rgb(self):
        #         (input) (expected output)
        values = [(200.51513e-9, (255, 0, 255)),
                  (350e-9, (255, 0, 255)),
                  (490e-9, (0, 255, 255)),
                  (700e-9, (255, 0, 0)),
                  (900.5e-9, (255, 0, 0)),
                  ]
        for (i, eo) in values:
            o = conversion.wavelength2rgb(i)
            self.assertEqual(o, eo, "%f nm -> %s should be %s" % (i * 1e9, o, eo))

    def test_convertToObject_good(self):
        """
        check various inputs and compare to expected output
        for values that should work
        """
        # example value / input str / expected output
        tc = [("-1561", -1561),
              ("0.123", 0.123),
              ("true", True),
              ("c: 6,d: 1.3", {"c": 6., "d":1.3}),
              ("-9, -8", [-9, -8]),
              (" 9, -8", [9, -8]),
              ("0, -8, -15.e-3, 6.", [0, -8, -15e-3, 6.0]),
              ("0.1", 0.1),
              ("[aa,bb]", ["aa", "bb"]),
              # TODO: more complicated but nice to support for the user
              # ("256 x 256 px", (256, 256)),
              # ("21 x 0.2 m", (21, 0.2)),
              ("", None),
              ("{5: }", {5: None}), # Should it fail?
              ("-1, 63, 12", [-1, 63, 12]), # NotifyingList becomes a list
              ("9.3, -8", [9.3, -8]),
              # Note: we don't support SI prefixes
              ("[aa, c a]", ["aa", "c a"]),
              ]

        for str_val, expo in tc:
            out = convert_to_object(str_val)
            self.assertEqual(out, expo,
                 "Testing with '%s' -> %s" % (str_val, out))

    def test_convertToObject_bad(self):
        """
        check various inputs and compare to expected output
        for values that should raise an exception
        """
        # example value / input str
        tc = ["{5:",
              "[5.3",
              # ("5,6]"), # TODO
              ]

        for str_val in tc:
            with self.assertRaises((ValueError, TypeError)):
                out = convert_to_object(str_val)

    def test_reproduceTypedValue_good(self):
        """
        check various inputs and compare to expected output
        for values that should work
        """
        lva = model.ListVA([12, -3])
        # example value / input str / expected output
        tc = [(3, "-1561", -1561),
              (-9.3, "0.123", 0.123),
              (False, "true", True),
              ({"a": 12.5, "b": 3.}, "c:6,d:1.3", {"c": 6., "d":1.3}),
              ((-5, 0, 6), " 9, -8", (9, -8)),  # we don't force to be the same size
              ((1.2, 0.0), "0, -8, -15e-3, 6.", (0.0, -8.0, -15e-3, 6.0)),
              ([1.2, 0.0], "0.1", [0.1]),
              (("cou", "bafd"), "aa,bb", ("aa", "bb")),
              # more complicated but nice to support for the user
              ((1200, 256), "256 x 256 px", (256, 256)),
              ((1.2, 256), " 21 x 0.2 m", (21, 0.2)),
              ([-5, 0, 6], "9,, -8", [9, -8]),
              ((1.2, 0.0), "", tuple()),
              (lva.value, "-1, 63, 12", [-1, 63, 12]),  # NotifyingList becomes a list
              ((-5, 0, 6), "9.3, -8", (9, 3, -8)),  # maybe this shouldn't work?
              # Note: we don't support SI prefixes
              (("cou",), "aa, c a", ("aa", " c a")),  # TODO: need to see if spaces should be kept or trimmed
              ]

        for ex_val, str_val, expo in tc:
            out = reproduce_typed_value(ex_val, str_val)
            self.assertEqual(out, expo,
                 "Testing with %s / '%s' -> %s" % (ex_val, str_val, out))

    def test_ensure_tuple(self):
        obj = [1, [2, 3], (["5", "678"],), 9]
        exp_out = (1, (2, 3), (("5", "678"),), 9)
        out = ensure_tuple(obj)
        self.assertEqual(out, exp_out)

        # Should return the same thing
        obj = 42
        out = ensure_tuple(obj)
        self.assertEqual(out, obj)

        obj = (1, 2, 3)
        out = ensure_tuple(obj)
        self.assertEqual(out, obj)

    def test_reproduceTypedValue_bad(self):
        """
        check various inputs and compare to expected output
        for values that should raise an exception
        """
        # example value / input str
        tc = [(3, "-"),
              (-9, "0.123"),
              (False, "56"),
              ({"a": 12.5, "b": 3.}, "6,1.3"),
              (9.3, "0, 123"),
              ]

        for ex_val, str_val in tc:
            with self.assertRaises((ValueError, TypeError)):
                out = reproduce_typed_value(ex_val, str_val)

    def test_json_numpy(self):

        # Lots of types which are not supported by default
        obj = {"int": numpy.int64(65),  # Works on Python 2 without trick
               "float": numpy.float64(-64.1),  # Actually works without trick
               "2d": numpy.array([[1, 2], [3, 4]])
        }

        s = json.dumps(obj, cls=JsonExtraEncoder)

        # decoding it back is not going to bring back the numpy types, but
        # something equivalent
        dec_obj = json.loads(s)
        self.assertEqual(dec_obj["int"], 65)
        self.assertEqual(dec_obj["float"], -64.1)
        self.assertEqual(dec_obj["2d"], [[1, 2], [3, 4]])

    def test_json_extra(self):

        # Lots of types which are not supported by default
        obj = {"set": {"a", "b"},
               "complex": 1 + 2j,
               "bytes": b"boo",  # only matters on Python 3
        }

        s = json.dumps(obj, cls=JsonExtraEncoder)

        # decoding it back is not going to bring back the same types, but
        # something close
        dec_obj = json.loads(s)
        self.assertEqual(sorted(dec_obj["set"]), ["a", "b"])  # a list in random order => sorted
        self.assertEqual(dec_obj["complex"], [1, 2])  # as a list
        self.assertEqual(dec_obj["bytes"], "boo")

    def test_yaml_numpy_floating(self):
        """
        Test that YAML can serialise a numpy float using YamlExtraDumper.
        """
        data = {
            "floating": (numpy.float16(1.1), numpy.float32(2.1), numpy.float64(3.1)),
            "float16": numpy.float16(1.1),
            "float32": numpy.float32(2.1),
            "float64": numpy.float64(3.1),
        }
        # The SafeDumper doesn't support numpy floats
        self.assertRaises(yaml.representer.RepresenterError, yaml.safe_dump, data)
        # The YamlExtraDumper does support numpy floats
        dumped_data = yaml.dump(data, Dumper=YamlExtraDumper)
        loaded_data = yaml.safe_load(dumped_data)
        # Check that the data is the same
        self.assertEqual(loaded_data["floating"], list(data["floating"]))
        self.assertEqual(loaded_data["float16"], data["float16"])
        self.assertEqual(loaded_data["float32"], data["float32"])
        self.assertEqual(loaded_data["float64"], data["float64"])

    def test_frgba_to_hex(self):
        # Test conversion of fully opaque colors.
        self.assertEqual(frgba_to_hex((1.0, 0.0, 0.0, 1.0)), '#ff0000')  # Red
        self.assertEqual(frgba_to_hex((0.0, 1.0, 0.0, 1.0)), '#00ff00')  # Green
        self.assertEqual(frgba_to_hex((0.0, 0.0, 1.0, 1.0)), '#0000ff')  # Blue
        self.assertEqual(frgba_to_hex((1.0, 1.0, 1.0, 1.0)), '#ffffff')  # White
        self.assertEqual(frgba_to_hex((0.0, 0.0, 0.0, 1.0)), '#000000')  # Black

        # Test conversion of colors with transparency.
        self.assertEqual(frgba_to_hex((1.0, 0.0, 0.0, 0.5)), '#ff000080')  # Red with 50% opacity
        self.assertEqual(frgba_to_hex((0.0, 1.0, 0.0, 0.25)), '#00ff0040')  # Green with 25% opacity
        self.assertEqual(frgba_to_hex((0.0, 0.0, 1.0, 0.75)), '#0000ffbf')  # Blue with 75% opacity
        self.assertEqual(frgba_to_hex((0.5, 0.5, 0.5, 0.0)), '#80808000')  # Gray with 0% opacity

        # Test that invalid input length raises a ValueError.
        with self.assertRaises(ValueError):
            frgba_to_hex((1.0, 0.0, 0.0))  # Missing alpha

        with self.assertRaises(ValueError):
            frgba_to_hex((1.0, 0.0, 0.0, 1.0, 0.5))  # Extra value


    def test_color_conversion(self):
        # Test color conversion between rgba and int32

        # check limits
        rgba = (255, 255, 255, 255)
        int32 = rgba_to_int32(rgba)
        self.assertEqual(int32, -1)

        rgba = (0, 0, 0, 0)
        int32 = rgba_to_int32(rgba)
        self.assertEqual(int32, 0)

        # red
        rgba = (255, 0, 0, 255)
        int32 = rgba_to_int32(rgba)
        self.assertEqual(int32, -16776961)

        # roundtrip rgba -> int32 -> rgba
        rgba = (255, 128, 0, 255)
        int32 = rgba_to_int32(rgba)
        rgba2 = int32_to_rgba(int32)
        self.assertEqual(rgba, rgba2)

        # check error cases
        with self.assertRaises(ValueError):
            rgba_to_int32((255, 0, 0)) # no alpha
        with self.assertRaises(TypeError):
            int32_to_rgba("foo") # not an int
        with self.assertRaises(ValueError):
            int32_to_rgba(1 << 32) # too big (not int32)


if __name__ == "__main__":
    unittest.main()


# vim:tabstop=4:shiftwidth=4:expandtab:spelllang=en_gb:spell:
