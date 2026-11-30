# -*- coding: utf-8 -*-
"""
@author: Rinze de Laat

Copyright © 2012-2020 Rinze de Laat, Éric Piel, Delmic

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

import json
import logging
import re
from collections.abc import Iterable
from typing import Tuple

import numpy
import yaml
from yaml.emitter import Emitter
from yaml.representer import SafeRepresenter
from yaml.resolver import Resolver
from yaml.serializer import Serializer


def wavelength2rgb(wavelength):
    """
    Convert a wavelength into a (r, g, b) value
    wavelength (0 < float): wavelength in m
    return (3-tuple int in 0..255): RGB value

    Notes:
    Inspired by code from:
    http://codingmess.blogspot.nl/2009/05/conversion-of-wavelength-in-nanometers.html
    based on:
    http://www.physics.sfasu.edu/astro/color/spectra.html
    """
    wavelength *= 1e9  # Convert the wavelength from [m] to [nm]

    # maps w to a single color value between 0 and 255 for r1 > r2 and between 255 and 0 for r1 < r2
    w2color = lambda w, r1, r2: abs(-round((w - r2) / abs((r2 - r1)) * 255))

    if wavelength < 440:
        # min for clipping below 350; outside the visible spectrum use purple as a fixed colour
        red = min(w2color(wavelength, 350, 440), 255)
        return red, 0, 255  # red changes from 255 to 0 with blue 255 (purple to blue)
    elif wavelength < 490:
        return 0, w2color(wavelength, 490, 440), 255  # green changes from 0 to 255 with blue 255 (blue to turquoise)
    elif wavelength < 510:
        return 0, 255, w2color(wavelength, 490, 510)  # blue changes from 255 to 0 with green 255 (turquoise to green)
    elif wavelength < 580:
        return w2color(wavelength, 580, 510), 255, 0  # red changes from 0 to 255 with green 255 (green to yellow)
    elif wavelength < 645:
        return 255, w2color(wavelength, 580, 645), 0  # green changes from 255 to 0 with red 255 (yellow to red)
    else:
        return 255, 0, 0  # outside the visible spectrum use red as a fixed colour


def hex_to_rgb(hex_str):
    """  Convert a Hexadecimal colour representation into a 3-tuple of RGB integers

    :param hex_str: str  Colour value of the form '#FFFFFF'
    :rtype : (int, int int)

    """

    if len(hex_str) != 7:
        raise ValueError("Invalid HEX colour %s" % hex_str)
    hex_str = hex_str[-6:]
    return tuple(int(hex_str[i:i + 2], 16) for i in [0, 2, 4])


def hex_to_rgba(hex_str, af=255):
    """ Convert a Hexadecimal colour representation into a 4-tuple of RGBA ints

    :param hex_str: str  Colour value of the form '#FFFFFF'
    :param af: int  Alpha value in the range [0..255]
    :rtype : (int, int int, int)

    """

    if len(hex_str) != 7:
        raise ValueError("Invalid HEX colour %s" % hex_str)
    return hex_to_rgb(hex_str) + (af,)


def rgb_to_frgb(rgb):
    """ Convert an integer RGB value into a float RGB value

    :param rgb: (int, int, int) RGB values in the range [0..255]
    :return: (float, float, float)

    """
    # check if the tuple consists of three values
    if len(rgb) != 3:
        raise ValueError("Illegal RGB colour %s" % (rgb,))
    # check if the tuple values are valid RGB values
    if not all(0 <= c <= 255 for c in rgb):
        raise ValueError("Not all values are valid RGB values (0-255) of passed colour %s" % (rgb,))
    return tuple(v / 255.0 for v in rgb)


def rgba_to_frgba(rgba):
    """ Convert an integer RGBA value into a float RGBA value

    :param rgba: (int, int, int, int) RGBA values in the range [0..255]
    :return: (float, float, float, float)

    """

    if len(rgba) != 4:
        raise ValueError("Illegal RGB colour %s" % rgba)
    return tuple(v / 255.0 for v in rgba)


def frgb_to_rgb(frgb):
    """ Convert an float RGB value into an integer RGB value

    :param frgb: (float, float, float) RGB values in the range [0..1]
    :return: (int, int, int)

    """

    if len(frgb) != 3:
        raise ValueError("Illegal RGB colour %s" % frgb)
    return tuple(int(v * 255) for v in frgb)


def frgba_to_rgba(frgba):
    """ Convert an float RGBA value into an integer RGBA value

    :param rgba: (float, float, float, float) RGBA values in the range [0..1]
    :return: (int, int, int, int)

    """

    if len(frgba) != 4:
        raise ValueError("Illegal RGB colour %s" % frgba)
    return tuple(int(v * 255) for v in frgba)


def hex_to_frgb(hex_str):
    """ Convert a Hexadecimal colour representation into a 3-tuple of floats
    :rtype : (float, float, float)
    """
    return rgb_to_frgb(hex_to_rgb(hex_str))


def hex_to_frgba(hex_str, af=1.0):
    """ Convert a Hexadecimal colour representation into a 4-tuple of floats
    :rtype : (float, float, float, float)
    """
    return rgba_to_frgba(hex_to_rgba(hex_str, int(af * 255)))

# from claude / ome_types
def rgba_to_int32(rgba: Tuple[int]) -> int:
    """Convert an RGBA tuple to a signed 32-bit integer representation.
    :param rgba: A tuple of values (Red, Green, Blue, Alpha) (0-255)
    :return: A signed 32-bit integer representation of the color with alpha"""
    if len(rgba) != 4:
        raise ValueError(f"Illegal RGBA colour {rgba}")
    r, g, b, a = rgba
    v = r << 24 | g << 16 | b << 8 | a
    return v if v < 2**31 else v - 2**32

def int32_to_rgba(int32_color: int) -> Tuple[int]:
    """
    Convert a signed 32-bit integer representation back to an RGBA tuple.

    :param int32_color: A signed 32-bit integer representation of the color with alpha
    :return: A tuple of four values (Red, Green, Blue, Alpha),
        where each value is in the range (0-255)
    """
    if not isinstance(int32_color, int):
        raise TypeError(f"Value {int32_color} is not an integer")
    # check if the value is a signed 32-bit integer
    if not -2**31 <= int32_color < 2**31:
        raise ValueError(f"Value {int32_color} is not a signed 32-bit integer")

    # Convert to unsigned if negative
    if int32_color < 0:
        int32_color += 2**32

    r = (int32_color >> 24) & 255
    g = (int32_color >> 16) & 255
    b = (int32_color >> 8) & 255
    a = (int32_color & 255)

    return r, g, b, a

def frgba_to_hex(frgba: Tuple[float, float, float, float]) -> str:
    """ Convert a float RGBA value into a Hexadecimal colour representation.
    If the alpha value is 1.0, it will output a 6-character hex (e.g., #RRGGBB).
    Otherwise, it will output an 8-character hex (e.g., #RRGGBBAA).

    :param frgba: (float, float, float, float) RGBA values in the range [0..1]
    :return: Hexadecimal colour representation as a string
    """
    if len(frgba) != 4:
        raise ValueError(
            f"RGBA {frgba} not accepted, must have length 4 but has length {len(frgba)}"
        )

    r = int(round(frgba[0] * 255))
    g = int(round(frgba[1] * 255))
    b = int(round(frgba[2] * 255))
    a = int(round(frgba[3] * 255))

    if a == 255:  # Fully opaque, do not include alpha in hex string
        return '#{:02x}{:02x}{:02x}'.format(r, g, b)
    else:  # Include alpha in hex string
        return '#{:02x}{:02x}{:02x}{:02x}'.format(r, g, b, a)


# String -> VA conversion helper
def convert_to_object(s):
    """
    Tries to convert a string to a (simple) object.
    s (str): string that will be converted
    return (object) the value contained in the string with the type of the real value
    raises
      ValueError() if not possible to convert
    """
    try:
        # be nice and accept list and dict without [] or {}
        fixed = s.strip()
        if re.match(
                r"([-.a-zA-Z0-9_]+\s*:\s+[-.a-zA-Z0-9_]+)(\s*,\s*([-.a-zA-Z0-9_]+\s*:\s+[-.a-zA-Z0-9_]+))*$",
                fixed):  # a dict?
            fixed = "{" + fixed + "}"
        elif re.match(r"[-.a-zA-Z0-9_]+(\s*,\s*[-.a-zA-Z0-9_]+)+$", fixed):  # a list?
            fixed = "[" + fixed + "]"
        # We could also use ast.literal_eval() to accept Python syntax instead,
        # but as the microscope file is in YAML, it might be easier for the user
        # that this follows the same syntax.
        return yaml.safe_load(fixed)
    except yaml.YAMLError as exc:
        logging.error("Syntax error: %s", exc)
        # TODO: with Python3: raise from?
        raise ValueError("Failed to parse %s" % s)


def boolify(s):
    if s == 'True' or s == 'true':
        return True
    if s == 'False' or s == 'false':
        return False
    raise ValueError('Not a boolean value: %s' % s)


def reproduce_typed_value(typed_value, str_val):
    """ Convert a string to the type of the given typed value

    Args:
        typed_value: (object) Example value with the type that must be converted to
        str_val: (string) String to be converted

    Returns:
        (object) The converted string value:

    Raises:
        ValueError: if not possible to convert
        TypeError: if type of real value is not supported

    """

    if isinstance(typed_value, bool):
        return boolify(str_val)
    elif isinstance(typed_value, int):
        return int(str_val)
    elif isinstance(typed_value, float):
        return float(str_val)
    elif isinstance(typed_value, str):
        return str_val
    # Process dictionaries before matching against Iterables
    elif isinstance(typed_value, dict):
        # Grab the first key/value pair, to determine their types
        if typed_value:
            key_typed_val = list(typed_value.keys())[0]
            value_typed_val = typed_value[key_typed_val]
        else:
            logging.warning("Type of attribute is unknown, using string")
            key_typed_val = ""
            value_typed_val = ""

        dict_val = {}

        for sub_str in str_val.split(','):
            item = sub_str.split(':')
            if len(item) != 2:
                raise ValueError("Cannot convert '%s' to a dictionary item" % item)
            key = reproduce_typed_value(key_typed_val, item[0])
            value = reproduce_typed_value(value_typed_val, item[1])
            dict_val[key] = value

        return dict_val
    elif isinstance(typed_value, Iterable):
        if typed_value:
            typed_val_elm = typed_value[0]
        else:
            logging.warning("Type of attribute is unknown, using string")
            typed_val_elm = ""

        # Try to be open-minded if the sub-type is a number (so that things like
        # " 3 x 5 px" returns (3, 5)
        if isinstance(typed_val_elm, int):
            pattern = r"[+-]?[\d]+"  # ex: -15
        elif isinstance(typed_val_elm, float):
            pattern = r"[+-]?[\d.]+(?:[eE][+-]?[\d]+)?"  # ex: -156.41e-9
        else:
            pattern = "[^,]+"

        iter_val = []

        for sub_str in re.findall(pattern, str_val):
            iter_val.append(reproduce_typed_value(typed_val_elm, sub_str))

        # Cast to detected type
        final_val = type(typed_value)(iter_val)

        return final_val

    raise TypeError("Type %r is not supported to convert %s" % (type(typed_value), str_val))


def ensure_tuple(v):
    """
    Recursively convert an iterable object into a tuple
    v (iterable or object): If it is an iterable, it will be converted into a tuple, and
      otherwise it will be returned as is
    return (tuple or object): same a v, but a tuple if v was iterable
    """
    if isinstance(v, Iterable) and not isinstance(v, str):
        # convert to a tuple, with each object contained also converted
        return tuple(ensure_tuple(i) for i in v)
    else:
        return v


class JsonExtraEncoder(json.JSONEncoder):
    """Support for data types that JSON default encoder
    does not do.
    This includes:
        * Numpy array or number
        * Complex number
        * Set
        * Bytes

    Based on astropy.utils.misc.JsonCustomEncoder.
    Use as: json.dumps(obj, cls=JsonExtraEncoder)
    """

    def default(self, obj):
        if isinstance(obj, (numpy.number, numpy.ndarray)):
            return obj.tolist()
        elif isinstance(obj, complex):
            return [obj.real, obj.imag]
        elif isinstance(obj, set):
            return list(obj)
        elif isinstance(obj, bytes):
            return obj.decode()

        return json.JSONEncoder.default(self, obj)


class CustomSafeRepresenter(SafeRepresenter):
    """
    Support for data types that SafeRepresenter
    does not do.
    This includes:
        * Numpy floating

    Use as: yaml.dump(data, Dumper=YamlExtraDumper)
    """

    def represent_numpy_floating(self, data):
        data = float(data)
        return self.represent_float(data)


CustomSafeRepresenter.add_multi_representer(
    numpy.floating, CustomSafeRepresenter.represent_numpy_floating
)


class YamlExtraDumper(Emitter, Serializer, CustomSafeRepresenter, Resolver):

    def __init__(self, stream,
                 default_style=None, default_flow_style=False,
                 canonical=None, indent=None, width=None,
                 allow_unicode=None, line_break=None,
                 encoding=None, explicit_start=None, explicit_end=None,
                 version=None, tags=None,
                 **kwargs):  # kwargs added to support sort_keys argument in newer PyYaml versions
        Emitter.__init__(self, stream, canonical=canonical,
                         indent=indent, width=width,
                         allow_unicode=allow_unicode, line_break=line_break)
        Serializer.__init__(self, encoding=encoding,
                            explicit_start=explicit_start, explicit_end=explicit_end,
                            version=version, tags=tags)

        kwargs_representer = {}
        if "sort_keys" in kwargs:
            kwargs_representer["sort_keys"] = kwargs["sort_keys"]
        CustomSafeRepresenter.__init__(self, default_style=default_style,
                                       default_flow_style=default_flow_style,
                                       **kwargs_representer)
        Resolver.__init__(self)
