# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Synthetic and drawn SRAM views, plus routing readback judgements."""
from dataclasses import replace
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from checks.sram.abstract.check import (Abstract, PROBE_LAYER, RoutingFixture, STEPPED_RAIL_BAND,
                                        STEPPED_RAIL_PIECES, _check_parallel_runs, _check_route_outputs,
                                        _check_route_readback, _faults, _probe_obstruction, _read_checked_abstract,
                                        _region, _replace_rectangle, _route_fixture, check, read_lef)
from generators.pcells.tapvia import Inputs, ROOT
from generators.sram.contract import _load_contract, _read_json, load_contract, member_names, resolve_member
from generators.sram.lef import _obstruction_groups, generate
from generators.sram.verilog import write as write_verilog

OUTLINE_LAYER = (1000, 0)  # Local fixture annotation, outside the process layers.
OUTLINE = (-405, 105, 11600, 2605)
CLOCK_LANDING = (35, 440, 195, 580)
ISLAND = (35, 940, 195, 1080)
WIDE_RAIL = (0, 0, 59660, 280)
PROBE_OBSTRUCTION = (39340, 350, 59380, 490)


class SramContractTests(unittest.TestCase):
    def test_scalar_bit_format_rejects_unbalanced_brackets(self):
        data = _read_json(load_contract().raw)
        for pattern in ('%s[%d', '%s<%d]', '%s)%d(', '%s[<%d]>'):
            with self.subTest(pattern=pattern):
                data['scalar_bit_format'] = pattern
                with self.assertRaisesRegex(ValueError, 'Unbalanced brackets in scalar bit format'):
                    _load_contract(json.dumps(data).encode())

    def test_scalar_bit_format_accepts_balanced_brackets_and_plain_names(self):
        data = _read_json(load_contract().raw)
        for pattern, terminal in (('', 'A1'), ('%s[%d]', 'A[1]'), ('%s<%d>', 'A<1>'),
                                  ('%s(%d)', 'A(1)'), ('%s_%d', 'A_1'), ('%s.%d', 'A.1'),
                                  ('%s[<(%d)>]', 'A[<(1)>]')):
            with self.subTest(pattern=pattern):
                data['scalar_bit_format'] = pattern
                contract = _load_contract(json.dumps(data).encode())
                self.assertEqual(contract.port_bits['A'][0], terminal)

    def test_input_checks_reject_duplicate_and_conflicting_endpoints(self):
        for check in ({'pin': 'WE', 'when': 'CS'}, {'pin': 'WE', 'when': 'always'},
                      {'pin': 'WE', 'modes': ['write']}, {'pin': 'DIN[*]', 'modes': ['write']},
                      {'pin': 'DIN[*]', 'when': 'WE & CS'},
                      {'pin': 'DIN[0]', 'when': 'always'}):
            with self.subTest(check=check):
                data = _read_json(load_contract().raw)
                data['timing']['input_checks'].append(check)
                with self.assertRaisesRegex(ValueError, 'Duplicate or conflicting input check'):
                    _load_contract(json.dumps(data).encode())

    def test_input_checks_allow_disjoint_conditions(self):
        data = _read_json(load_contract().raw)
        checks = data['timing']['input_checks']
        checks[0:1] = [{'pin': 'A[*]', 'modes': ['read']}, {'pin': 'A[*]', 'when': 'CS & WE'}]
        contract = _load_contract(json.dumps(data).encode())
        self.assertEqual(contract.data['timing']['input_checks'][1]['when'], 'CS & WE')

    def test_catalog_contracts_keep_the_published_input_checks(self):
        for master in member_names():
            with self.subTest(master=master):
                checks = resolve_member(master).data['timing']['input_checks']
                self.assertEqual(checks, ({'pin': 'A[*]', 'modes': ('read', 'write')},
                                          {'pin': 'DIN[*]', 'modes': ('write',)},
                                          {'pin': 'WE', 'when': 'CS'}, {'pin': 'CS', 'when': 'always'}))


def draw(path, inputs, contract, *, missing_label=None, omit_via=False, short_labels=False):
    import klayout.db as db
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    top = layout.create_cell(contract.data['master'])
    top.shapes(layout.layer(*OUTLINE_LAYER)).insert(db.Box(*OUTLINE))

    def shapes(cell, name, purpose='drawing'):
        layer = inputs.layers[name]
        return cell.shapes(layout.layer(layer['gds_layer'], layer['purposes'][purpose]))

    clock = contract.data['sample']['pin']
    strip = layout.create_cell('STRIP')
    shapes(strip, 'metal1').insert(db.Box(0, 0, 300, 220))
    # Child annotations are local to the child master.
    shapes(strip, 'metal1', 'label').insert(db.Text(clock, 110, 110))
    shapes(strip, 'metal1', 'pin').insert(db.Box(15, 15, 80, 80))
    for index, name in enumerate(contract.terminals):
        x = index * 1000
        top.insert(db.CellInstArray(strip.cell_index(), db.Trans(x, 400)))
        if name != missing_label:
            shapes(top, 'metal1', 'label').insert(db.Text(name, x + 110, 510))
        if name != clock:
            shapes(top, 'metal1', 'pin').insert(db.Box(x + 35, 440, x + 195, 580))
    if short_labels:
        shapes(top, 'metal1').insert(db.Box(150, 500, 1150, 520))
    shapes(top, 'metal2').insert(db.Path([db.Point(115, 400), db.Point(115, 805)], 200))
    shapes(top, 'metal2', 'pin').insert(db.Box(*CLOCK_LANDING))
    if not omit_via:
        shapes(top, 'via1').insert(db.Box(55, 450, 185, 580))
    shapes(top, 'metal2').insert(db.Box(*ISLAND))
    shapes(top, 'metal3').insert(db.Polygon([db.Point(x, y) for x, y in
        [(1200, 900), (2000, 900), (2000, 1200), (1600, 1200), (1600, 1500), (1200, 1500)]]))
    shapes(top, 'metal4', 'fill').insert(db.Box(2150, 900, 2700, 1450))
    layout.write(str(path))


def pin_fault(pin, old, new, diagnostic):
    """Build an isolated LEF edit on the selected contract pin."""
    def test(case):
        name = getattr(case, pin)
        if pin == 'output':
            name = case.contract.port_bits[name][0]
        case.change_pin(name, lambda block: block.replace(old, new))
        case.assertRaisesRegex(ValueError, diagnostic.format(pin=re.escape(name)), case.check_views)
    return test


class SramAbstract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = Inputs()
        cls.contract = load_contract()
        cls.master = cls.contract.data['master']
        cls.options = dict(outline_layer=OUTLINE_LAYER, contract=cls.contract)
        cls.units = int(1000 / cls.inputs.dbu_nm)
        cls.clock = cls.contract.data['sample']['pin']
        roles = {port['role']: port['name'] for port in cls.contract.data['ports_in_order']}
        cls.address, cls.ground, cls.output = (roles[key] for key in ('word_address', 'primary_ground', 'read_data'))
        cls.work = ROOT/'build'
        cls.work.mkdir(exist_ok=True)

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix='sram-abstract-', dir=self.work))
        self.gds, self.lef, self.cdl = (Path(directory)/f'macro.{ext}' for ext in ('gds', 'lef', 'cdl'))
        draw(self.gds, self.inputs, self.contract)
        self.lef.write_text(generate(self.gds, **self.options))
        self.write_cdl(self.contract.terminals)

    def write_cdl(self, terminals):
        # CDL continuation cards are accepted for positional ports.
        self.cdl.write_text(f'.subckt {self.master} {" ".join(terminals[:3])}\n'
                            f'+ {" ".join(terminals[3:])}\n.ends {self.master}\n')

    def check_views(self):
        check(self.gds, self.lef, self.cdl, **self.options)

    def change_pin(self, name, edit):
        lef = self.lef.read_text()
        start = lef.index(f'  PIN {name}\n')
        end = lef.index(f'  END {name}\n', start) + len(f'  END {name}\n')
        updated = edit(lef[start:end])
        self.assertNotEqual(updated, lef[start:end])
        self.lef.write_text(lef[:start] + updated + lef[end:])

    def test_drawn_outline_access_and_occupied_layers(self):
        self.check_views()
        abstract = read_lef(self.lef, self.units)
        self.assertEqual(abstract.name, self.master)
        self.assertEqual(abstract.origin, (405, -105))
        self.assertEqual(abstract.size, (12005, 2500))
        self.assertEqual(tuple(abstract.pins), self.contract.terminals)
        self.assertEqual(abstract.pins[self.clock].geometry, {'metal2': [CLOCK_LANDING]})
        self.assertEqual(abstract.pins[self.ground].use, 'GROUND')
        first_output = self.contract.port_bits[self.output][0]
        self.assertEqual(abstract.pins[first_output].direction, 'OUTPUT')
        self.assertEqual(set(abstract.obstructions), {'metal1', 'metal2', 'metal3', 'metal4', 'via1'})
        self.assertIn(ISLAND, abstract.obstructions['metal2'])
        self.assertEqual(self.lef.read_text(), generate(self.gds, **self.options))

    def test_missing_gds_label(self):
        bit = self.contract.port_bits[self.address][0]
        draw(self.gds, self.inputs, self.contract, missing_label=bit)
        self.assertRaisesRegex(ValueError, f'GDS missing metal label for {re.escape(bit)}', self.check_views)
        with self.assertRaisesRegex(ValueError, f'GDS missing metal label for {re.escape(bit)}'):
            generate(self.gds, **self.options)

    def test_missing_lef_bit(self):
        bit = self.contract.port_bits[self.address][1]
        self.change_pin(bit, lambda _: '')
        self.assertRaisesRegex(ValueError, f'LEF pins differ.*{re.escape(bit)}', self.check_views)

    def test_swapped_cdl_bus_order(self):
        high, low = self.contract.port_bits[self.address]
        terminals = list(self.contract.terminals)
        first, second = terminals.index(high), terminals.index(low)
        terminals[first], terminals[second] = terminals[second], terminals[first]
        self.write_cdl(terminals)
        with self.assertRaisesRegex(ValueError, f'CDL port order.*{re.escape(high)}.*{re.escape(low)}'):
            self.check_views()

    def test_reversed_verilog_address_range(self):
        behavior, stub = write_verilog(self.gds.parent, self.contract)
        options = self.options | dict(verilog_paths=(behavior, stub))
        check(self.gds, self.lef, self.cdl, **options)
        stub.write_text(stub.read_text().replace(f'[1:0] {self.address}', f'[0:1] {self.address}'))
        with self.assertRaisesRegex(ValueError, rf'Verilog .*port .*{self.address}.*\(0, 1\)'):
            check(self.gds, self.lef, self.cdl, **options)

    test_lef_pin_on_unconnected_metal = pin_fault(
        'clock', 'RECT 0.0175 0.22 0.0975 0.29', 'RECT 0.0175 0.47 0.0975 0.54',
        'LEF {pin}:.*off its metal2 conductor')
    test_rectangle_extending_past_conductor = pin_fault('clock', '0.0975 0.29',
                                                        '0.1125 0.29', 'LEF {pin}:.*off its metal2 conductor')
    test_wrong_supply_use = pin_fault('ground', 'USE GROUND', 'USE POWER', 'LEF {pin}: USE POWER, expected GROUND')
    test_wrong_direction = pin_fault('output', 'DIRECTION OUTPUT',
                                     'DIRECTION INPUT', 'LEF {pin}: DIRECTION INPUT, expected OUTPUT')
    test_fractional_database_coordinate = pin_fault('clock', 'RECT 0.0175',
                                                    'RECT 0.01751', 'LEF coordinate 0.01751 is off the database grid')
    test_rectangle_outside_outline = pin_fault('clock', 'RECT 0.0175 0.22 0.0975 0.29',
                                               'RECT 0.0175 0.22 3000000 0.29', 'LEF {pin}:.*outside the outline')
    test_access_on_same_conductor_but_outside_marker = pin_fault('clock', '0.22 0.0975 0.29', '0.30 0.0975 0.37',
                                                                 'metal2: port access differs from GDS pin markers')
    test_access_on_cut_layer = pin_fault('clock',
                                         'LAYER metal2', 'LAYER via1', 'LEF CLK: via1 is not an access metal')

    def test_missing_via_breaks_port_connection(self):
        draw(self.gds, self.inputs, self.contract, omit_via=True)
        self.assertRaisesRegex(ValueError, f'LEF {self.clock}:.*off its metal2 conductor', self.check_views)
        with self.assertRaisesRegex(ValueError, 'GDS metal2:.*off its labelled conductor'):
            generate(self.gds, **self.options)

    def test_omitted_obstruction(self):
        lef = self.lef.read_text()
        altered = re.sub(r'(?m)^    LAYER metal4(?: DESIGNRULEWIDTH [^ ]+)? ;\n(?:      RECT .*\n)+', '', lef)
        self.assertNotEqual(altered, lef)
        self.lef.write_text(altered)
        self.assertRaisesRegex(ValueError, 'LEF metal4: obstruction differs', self.check_views)

    def test_duplicate_label_owner(self):
        draw(self.gds, self.inputs, self.contract, short_labels=True)
        with self.assertRaisesRegex(ValueError, r'GDS (CS: conductor also carries CLK|CLK: conductor also carries CS)'):
            generate(self.gds, **self.options)

    def test_lef_outline_mismatches(self):
        source = self.lef.read_text()
        for field, edit in [('origin', 'ORIGIN 0 0'), ('size', 'SIZE 6 BY 1.25')]:
            with self.subTest(field=field):
                self.lef.write_text(re.sub(rf'{field.upper()} [^;]+;', edit + ' ;', source))
                self.assertRaisesRegex(ValueError, f'LEF {field} differs from the GDS outline', self.check_views)

    def test_wrong_cdl_master(self):
        self.cdl.write_text(self.cdl.read_text().replace(self.master, self.master.lower()))
        self.assertRaisesRegex(ValueError, f'CDL missing subcircuit {self.master}', self.check_views)

    def test_invalid_obstruction_rectangles(self):
        source = self.lef.read_text()
        for layer, box, reason in [('metal1', '0 0 1 1', 'obstruction extends outside the outline'),
                                   ('absent', '1 0.5 2 1', 'unknown obstruction layer')]:
            with self.subTest(layer=layer):
                self.lef.write_text(source.replace('  OBS\n', f'  OBS\n    LAYER {layer} ;\n'
                                                              f'      RECT {box} ;\n'))
                self.assertRaisesRegex(ValueError, f'LEF {layer}: {reason}', self.check_views)

    def test_access_clipping_preserves_drawn_rule_width(self):
        abstract = read_lef(self.lef, self.units)
        # The 200 DBU clock path has narrow slivers beside the access.
        # Their LEF width must still be the full pre-clip path width.
        layer = 'metal2'
        sliver = (15, 400, 35, 805)
        self.assertIn(sliver, abstract.obstructions[layer])
        self.assertEqual(abstract.rule_widths[layer, sliver], 200)
        self.assertFalse(any(layer.startswith('via') for layer, box in abstract.rule_widths))

    def test_crossing_wide_obstructions_retain_both_parallel_runs(self):
        import klayout.db as db
        horizontal = (0, 3900, 10000, 4100)
        vertical = (4700, 0, 5300, 8000)
        occupied = db.Region([db.Box(*box) for box in (horizontal, vertical)])
        clipped = (20, 3900, 160, 4100)
        groups = list(_obstruction_groups('metal1', occupied, [clipped], self.inputs, preserve_runs=True))
        self.assertTrue(any(width == 200 and (160, 3900, 10000, 4100) in boxes for width, boxes in groups))
        self.assertTrue(any(width == 600 and vertical in boxes for width, boxes in groups))
        drawn = db.Region([db.Box(*box) for _, boxes in groups for box in boxes])
        self.assertTrue((drawn ^ (occupied - db.Region(db.Box(*clipped)))).is_empty())

    def test_stepped_wide_obstruction_retains_full_band_in_both_axes(self):
        import klayout.db as db
        layer = 'metal1'
        tiers = [(rule['conditions']['width_gt_nm'] / self.inputs.dbu_nm,
                  rule['conditions']['length_gt_nm'] / self.inputs.dbu_nm)
                 for rule in self.inputs.rules if rule['kind'] == 'wide_space' and layer in rule['layers']]
        for transform in (db.Trans(), db.Trans.M45):
            with self.subTest(transform=str(transform)):
                occupied = db.Region([db.Box(*box).transformed(transform) for box in STEPPED_RAIL_PIECES]).merged()
                band = db.Box(*STEPPED_RAIL_BAND).transformed(transform)
                expected = (band.left, band.bottom, band.right, band.top)
                legacy = list(_obstruction_groups(layer, occupied, [], self.inputs))
                preserved = list(_obstruction_groups(layer, occupied, [], self.inputs, preserve_runs=True))
                self.assertFalse(any(width == 280 and expected in boxes for width, boxes in legacy))
                self.assertTrue(any(width == 280 and expected in boxes for width, boxes in preserved))
                for groups in (legacy, preserved):
                    widths = {(layer, box): width for width, boxes in groups if width is not None for box in boxes}
                    boxes = [box for _, rectangles in groups for box in rectangles]
                    exported = Abstract('fixture', (0, 0), (4000, 4000), {}, {layer: boxes}, widths)
                    drawn = db.Region([db.Box(*box) for box in boxes])
                    self.assertTrue((drawn ^ occupied).is_empty())
                    if groups is legacy:
                        with self.assertRaisesRegex(ValueError, r'LEF metal1: wide parallel run'):
                            _check_parallel_runs(layer, occupied, db.Region(), exported, tiers)
                    else:
                        _check_parallel_runs(layer, occupied, db.Region(), exported, tiers)

    def test_untested_orientation(self):
        self.lef.write_text(re.sub(r'(  SIZE .*? ;\n)', r'\1  SYMMETRY X Y ;\n', self.lef.read_text()))
        self.assertRaisesRegex(ValueError, 'only supports the drawn orientation', self.check_views)


class SramRealAbstract(unittest.TestCase):
    def test_drawn_core_and_independent_lef_fault_copies(self):
        from generators.sram.core.layout import Core, OUTLINE_LAYER
        from generators.sram.core.schematic import write_cdl
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        work = Path(self.enterContext(TemporaryDirectory(prefix='sram-real-abstract-', dir=build)))
        gds, lef, cdl = (work/f'core.{ext}' for ext in ('gds', 'lef', 'cdl'))
        core = Core()
        core.write_gds(gds)
        write_cdl(cdl)
        options = dict(outline_layer=OUTLINE_LAYER, contract=core.contract)
        source = generate(gds, **options)
        lef.write_text(source)
        actual, physical = _read_checked_abstract(gds, lef, cdl, inputs=core.tech, **options)
        units = int(1000 / core.tech.dbu_nm)
        self.assertEqual(tuple(actual.pins), core.contract.terminals)
        self.assertEqual(actual.rule_widths['metal1', WIDE_RAIL], 280)
        self.assertEqual(actual.origin, (0, 980))
        self.assertEqual(actual.size, (65360, 80430))
        self.assertEqual(set(actual.obstructions), {'metal1', 'metal2', 'metal3', 'metal4', 'via1', 'via2', 'via3'})
        fixture = _route_fixture(work/'access.def', actual, core.tech, physical.conductors)
        self.assertEqual(fixture.pitch, core.pitch)
        self.assertEqual(set(fixture.supplies), {'VDD', 'VSS'})
        self.assertEqual(len(fixture.endpoints), 2*len(actual.pins)+4)
        for side, expected_x in (('left', fixture.track[0]), ('right', fixture.track[2])):
            left, bottom, right, top = fixture.endpoints['TOP', 'probe', f'probe_{side}', PROBE_LAYER]
            self.assertEqual((left + right) // 2, expected_x)
            self.assertEqual(expected_x % fixture.pitch, 0)
            self.assertEqual((bottom, top), (fixture.track[1], fixture.track[3]))
        faults = _faults(gds, lef, cdl, actual, units, options, PROBE_OBSTRUCTION)
        self.assertEqual(lef.read_text(), source)
        self.assertRegex(faults['off-metal'], r'^LEF CLK: .*off its metal4 conductor')
        self.assertRegex(faults['missing-obstruction'], r'^LEF metal3: obstruction differs')
        off_metal = read_lef(work/'off-metal.lef', units)
        changed_pins = [pin for pin in actual.pins if actual.pins[pin] != off_metal.pins[pin]]
        self.assertEqual(changed_pins, ['CLK'])
        self.assertEqual(off_metal.pins['CLK'].geometry, actual.pins['CS'].geometry)
        self.assertEqual(off_metal.obstructions, actual.obstructions)
        omitted = read_lef(work/'missing-obstruction.lef', units)
        self.assertEqual(omitted.pins, actual.pins)
        remaining = dict(actual.obstructions)
        remaining[PROBE_LAYER] = [box for box in remaining[PROBE_LAYER] if box != PROBE_OBSTRUCTION]
        self.assertEqual(omitted.obstructions, remaining)
        with self.assertRaisesRegex(ValueError, 'LEF OBS: expected one target rectangle on metal3, found 0'):
            _replace_rectangle(source, 'OBS', PROBE_LAYER, (0, 0, 1, 1), [], units)


class SramRouteReadback(unittest.TestCase):
    def setUp(self):
        endpoints = {('TOP', 'probe', 'left', 'metal3'): (0, 10, 10, 20),
                     ('TOP', 'probe', 'right', 'metal3'): (90, 10, 100, 20)}
        obstruction = (25, 10, 75, 20)
        self.fixture = RoutingFixture(2000, (0, 0), (0, 0), 10, endpoints, (), (5, 10, 95, 20), obstruction)
        self.abstract = Abstract('fixture', (0, 0), (100, 100), {}, {'metal3': [obstruction]})
        self.ports = ('PLACEMENT 2000 0 0 0 0\n'
                      'TOP probe left metal3 0 10 10 20\n' 'TOP probe right metal3 90 10 100 20\n')
        self.detour = ('WIRE probe - metal3 0 10 10 30\n'
                       'WIRE probe - metal3 0 20 100 30\n' 'WIRE probe - metal3 90 10 100 30\n')
        self.straight = 'WIRE probe - metal3 5 10 95 20\n'

    def test_probe_obstruction_skips_floating_metal(self):
        floating = (280, 210, 840, 350)
        connected = (280, 490, 840, 630)
        abstract = Abstract('fixture', (0, 0), (1120, 840), {}, {PROBE_LAYER: [floating, connected]})
        conductors = {'CLK': {PROBE_LAYER: _region([connected])}}
        self.assertEqual(_probe_obstruction(abstract, Inputs(), (0, 0), conductors), connected)

    def test_probe_must_route_both_ends_without_using_the_blocked_track(self):
        _check_route_readback(self.ports+self.detour, self.fixture, self.abstract)
        with self.assertRaisesRegex(AssertionError, 'metal3: probe used the designated obstructed track'):
            _check_route_readback(self.ports+self.straight, self.fixture, self.abstract)
        with self.assertRaisesRegex(AssertionError, 'right: route probe misses its metal3 access'):
            _check_route_readback(self.ports+'WIRE probe - metal3 0 10 10 20\n', self.fixture, self.abstract)

    def test_omitted_obstruction_requires_straight_route(self):
        omitted = replace(self.abstract, obstructions={})
        _check_route_readback(self.ports+self.straight, self.fixture, omitted, omitted=True)
        with self.assertRaisesRegex(AssertionError, 'metal3: probe did not cross straight'):
            _check_route_readback(self.ports+self.detour, self.fixture, omitted, omitted=True)

    def test_split_clock_touches_both_ends(self):
        endpoints = {('MACRO', 'n0', 'CLK', 'metal4'): (0, 0, 10, 10),
                     ('TOP', 'n0', 'term_0', 'metal4'): (0, 90, 10, 100)}
        fixture = replace(self.fixture, endpoints=self.fixture.endpoints | endpoints)
        ports = (self.ports + self.detour + 'MACRO n0 CLK metal4 0 0 10 10\n' 'TOP n0 term_0 metal4 0 90 10 100\n')
        _check_route_readback(ports+'WIRE n0 - metal4 0 0 10 100\n', fixture, self.abstract)
        with self.assertRaisesRegex(AssertionError, 'CLK.*route n0 endpoints are disconnected'):
            _check_route_readback(ports+'WIRE n0 - metal4 0 0 10 30\nWIRE n0 - metal4 0 70 10 100\n',
                                  fixture, self.abstract)

    def test_layer_change_needs_a_contacting_via(self):
        bridge = (self.ports + 'WIRE probe - metal3 0 10 10 20\n' 'WIRE probe - metal3 90 10 100 20\n'
                  'WIRE probe - metal4 0 10 100 20\n' 'WIRE probe - via3 2 12 8 18\n')
        _check_route_readback(bridge+'WIRE probe - via3 92 12 98 18\n', self.fixture, self.abstract)
        for cut in ('', 'WIRE probe - via2 92 12 98 18\n', 'WIRE probe - via3 82 12 88 18\n'):
            with (self.subTest(cut=cut),
                  self.assertRaisesRegex(AssertionError, 'route probe endpoints are disconnected')):
                _check_route_readback(bridge+cut, self.fixture, self.abstract)

    def test_placement_and_endpoint_readback(self):
        for old, new, reason in [('2000 0 0 0 0', '2000 0 0 0 1', 'macro placement, origin or DBU differs'),
                                 ('right metal3 90',
                                  'right metal3 91', 'right: TOP access or net probe differs on metal3')]:
            with self.subTest(change=old), self.assertRaisesRegex(AssertionError, reason):
                _check_route_readback(self.ports.replace(old, new)+self.detour, self.fixture, self.abstract)

    def test_power_grid_result_required_for_each_supply(self):
        fixture = replace(self.fixture, supplies=('VDD', 'VSS'))
        powered = self.ports + self.detour + '[INFO PSM-0040] All shapes on net VDD are connected.\n'
        with self.assertRaisesRegex(AssertionError, 'VSS: missing power-grid connectivity result'):
            _check_route_readback(powered, fixture, self.abstract)
        _check_route_readback(powered+'[INFO PSM-0040] All shapes on net VSS are connected.\n',
                              fixture, self.abstract)

    def test_route_overlaps_other_obstruction(self):
        blocked = {'metal3': [self.fixture.obstruction, (40, 22, 45, 28)]}
        with self.assertRaisesRegex(AssertionError, 'probe: route overlaps a metal3 obstruction'):
            _check_route_readback(self.ports+self.detour, self.fixture, replace(self.abstract, obstructions=blocked))

    def test_router_verdict_and_fixed_placement(self):
        component = '- dut fixture + FIXED ( 0 0 ) N ;'
        _check_route_outputs('ROUTE 0 1', '', component, self.fixture, self.abstract)
        for verdict, drc, placed, reason in [
            ('ROUTE 1 1', '', component, 'detailed route violations'),
            ('ROUTE 0 0', '', component, 'Incomplete SRAM fixture route'),
            ('ROUTE 0 1', 'metal3 spacing violation', component, 'emitted a DRC report'),
            ('ROUTE 0 1', '', component.replace('FIXED', 'PLACED'), 'fixed N placement'),
            ('ROUTE 0 1', '', component.replace(' N ;', ' S ;'), 'fixed N placement')]:
            with self.subTest(verdict=verdict, drc=drc, placed=placed), self.assertRaisesRegex(AssertionError, reason):
                _check_route_outputs(verdict, drc, placed, self.fixture, self.abstract)
