# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the comparator package and its use in the converter without native commands."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from checks.common import ROOT
from checks.mixed.comparator_package import (check_electrical, check_geometry, geometry_faults,
                                             installed_spice_fault, wide_metal_fault)
from checks.mixed.converter import connections
from examples.analog import comparator_package as package, schematic
from examples.analog.generate import install as install_analog
from examples.analog.sim import netlist
from examples.mixed.converter.layout import description
from generators.klayout.netlist_ref import SELECTOR_INVENTORY_PATH
from generators.pcells.tapvia import Inputs
from generators.top.description import ROTATIONS
from tests.test_user_guide import broken_links


def install_comparator_fixture(kit):
    """Stage the installed analog files and model selector inventory for build-only tests."""
    install_analog(kit)
    for name in ('devices', 'tech'):
        (kit/name).symlink_to(ROOT/name, target_is_directory=True)
    inventory = kit/SELECTOR_INVENTORY_PATH
    inventory.parent.mkdir(parents=True)
    inventory.write_text(json.dumps({name: [section] for name, section in schematic.selectors('tt')}))
    libraries = kit/package.LIBRARIES
    libraries.mkdir(parents=True)
    for name, _ in schematic.selectors('tt'):
        (libraries/name).write_text('* Test fixture for a model selector\n')


class ComparatorPackage(TestCase):
    def test_positional_electrical_views(self):
        design = netlist.load('comparator')
        design['pins'][2], design['pins'][3] = design['pins'][3], design['pins'][2]
        swapped = netlist.render(design)
        original = netlist.render(netlist.load('comparator'))
        device_fault = original.replace('AMP VIN TAIL', 'AMP VRAMP TAIL')
        self.assertNotEqual(original, device_fault)
        with TemporaryDirectory() as temp:
            kit = Path(temp)/'kit'
            install_comparator_fixture(kit)
            check_electrical(original, original, kit)
            with self.assertRaisesRegex(ValueError, 'positional port order'):
                check_electrical(original, swapped, kit)
            with self.assertRaisesRegex(ValueError, 'terminal connections differ'):
                check_electrical(original, device_fault, kit)
            installed_spice_fault(Path(temp)/'drifted-kit', kit, original, original)

    def test_installed_analog_readme_links(self):
        with TemporaryDirectory() as temp:
            analog = install_analog(Path(temp))
            self.assertEqual(broken_links(analog/'README.md'), [])

    def test_duplicate_design_port(self):
        design = netlist.load('comparator')
        design['pins'].append('VIN')
        with self.assertRaisesRegex(ValueError, 'Duplicate comparator port'):
            package.port_roles(design)

    def test_access_and_converter_contacts(self):
        import klayout.db as db

        inputs = Inputs()
        access = package.Access.for_kit(inputs)
        design = netlist.load('comparator')
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as temp:
            out = Path(temp)
            gds, lef = (out/package.VIEWS[kind] for kind in ('gds', 'lef'))
            package.draw(design, gds, inputs, access)
            physical = package.read_gds(gds, design, inputs)
            master = netlist.circuit_name(design['name'])
            lef.write_text(package.render_lef(master, package.port_roles(design), physical, inputs, access))
            abstract, landings = check_geometry(lef, physical, inputs, access)
            geometry_faults(out/'faults', out, physical, inputs, access, abstract)
            wide_metal_fault(out/'wide-metal', gds, design, inputs, access)
            wide_metal_fault(out/'stepped-wide-metal', gds, design, inputs, access, stepped=True)
        self.assertEqual(len(landings), 6)
        self.assertLess(physical.outline.bottom, 0)

        # The converter keeps its own pin plan and explicit sense of VIN and VRAMP.
        spec = description(connections())
        block, = (b for b in spec['blocks'] if b['instance'] == 'comparator')
        self.assertEqual((block['cell'], block['orientation'], block['gds'], block['netlist']),
                         ('COMPARATOR', ROTATIONS[0], package.VIEWS['gds'], package.VIEWS['cdl']))
        dx, dy = block['origin']
        roles = {}
        for net in spec['nets']:
            for path in net['paths']:
                for endpoint, (x, y) in [('from', path['points'][0]), ('to', path['points'][-1])]:
                    instance, pin = path[endpoint].split('.')
                    if instance == block['instance']:
                        geometry, = abstract.pins[pin].geometry[package.ACCESS_LAYER]
                        self.assertTrue(db.Box(*geometry).contains(db.Point(x-dx, y-dy)), pin)
                        roles[pin] = net['name']
        self.assertEqual(roles, {'VIN': 'vin', 'VRAMP': 'vramp', 'IBIAS': 'ibias',
                                 'CMP': 'cmp', 'VDD': 'VDD', 'VSS': 'VSS'})
