# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Library contract and exact rectangle checks without importing KLayout."""
from types import SimpleNamespace
import unittest

from generators.pcells import zpdk45_pcells as library
from generators.pcells.tapvia import Inputs
from checks.pcells.sampling import ROOT


class Parameter:
    def __init__(self, name, kind, default):
        self.name, self.type, self.default = name, kind, default
        self.choices = []

    def add_choice(self, text, value):
        self.choices.append((text, value))


class Accessor:
    def __init__(self, index):
        self.index = index

    def __get__(self, instance, owner):
        if instance is None:
            return self
        return instance.values[self.index]

    def __set__(self, instance, value):
        instance.values[self.index] = value


class Helper:
    TypeString, TypeInt, TypeDouble = 'string', 'int', 'double'

    def __init__(self):
        self.params = []
        self.values = []

    def param(self, name, kind, description, default):
        p = Parameter(name, kind, default)
        setattr(type(self), name, Accessor(len(self.params)))
        self.params.append(p)
        self.values.append(default)
        return p


class Cell:
    def __init__(self):
        self.rectangles = []

    def shapes(self, layer):
        return SimpleNamespace(insert=lambda box: self.rectangles.append((*layer, *box)))


class Layout:
    def __init__(self):
        self.dbu = float(Inputs().dbu_nm/1000)
        self.declarations = {}

    def register_pcell(self, name, declaration):
        self.declarations[name] = declaration

    def layer(self, layer, datatype):
        return layer, datatype

    def create_cell(self, name, lib, params):
        declaration = StubLibrary.current.layout().declarations[name]
        for p in declaration.params:
            setattr(declaration, p.name, params.get(p.name, p.default))
        declaration.layout, declaration.cell = self, Cell()
        declaration.produce_impl()
        return declaration.cell


class StubLibrary:
    current = None

    def __init__(self):
        self._layout = Layout()

    def layout(self):
        return self._layout

    def register(self, name):
        self.name = name
        StubLibrary.current = self


DB = SimpleNamespace(PCellDeclarationHelper=Helper, Library=StubLibrary, Box=lambda *coords: coords)


class PCellLibraryTests(unittest.TestCase):
    def setUp(self):
        self.lib = library.register(DB, ROOT)

    def test_bad_dbu_unknown_device_and_key(self):
        layout = Layout(); layout.dbu *= 2
        with self.assertRaisesRegex(ValueError, 'DBU'):
            library.create(layout, 'tap', {})
        declaration = self.lib.declarations['tap']
        declaration.layout, declaration.cell = layout, Cell()
        with self.assertRaisesRegex(ValueError, 'DBU'):
            declaration.produce_impl()
        self.assertEqual(declaration.cell.rectangles, [])
        with self.assertRaises(ValueError):
            library.create(Layout(), 'missing', {})
        with self.assertRaises(ValueError):
            library.create(Layout(), 'tap', {'missing': 1})
