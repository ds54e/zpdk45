# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check synthesis and routing contracts for the fixed SRAM controller."""
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from checks.digital.sram_ctrl.functional import expected_history, stimulus
from checks.digital.sram_ctrl.physical import (
    CORNERS, DRIVER, DRIVER_INSTANCE, DRIVER_NET, INSTANCE, MASTER, TOP, WIRE_LIMIT_FF,
    installed_decks, layer_index, main, master_views, metal_connectivity, pin_bindings,
    qualified_driver, read_drawing, save_drawing, short_pg_feeds, swap_reference_bits,
)
from checks.sram.abstract.check import read_lef
from examples.digital.sram_ctrl.binding import read_latency, render_top
from generators.digital.flow.physical import check_placements
from generators.digital.flow.run import sha
from generators.digital.flow.validate import macro_clock, macro_synthesis, scalar_bits
from generators.digital.platform.choices import TAP_MASTER
from generators.digital.stdcells.architecture import load as load_architecture
from generators.digital.stdcells.gds import encode
from generators.digital.stdcells.generate import build, cdl
from generators.digital.stdcells.lef import generate as cell_lef
from generators.pcells.tapvia import Inputs
from generators.sram.contract import resolve_member
from generators.sram.core.layout import Core, OUTLINE_LAYER
from generators.sram.lef import generate as macro_lef
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs


def strictly_inside(inner, outer):
    left, bottom, right, top = inner
    return outer[0] < left < right < outer[2] and outer[1] < bottom < top < outer[3]


def check_sram_fit(die, core, sram_box):
    width = sram_box[2] - sram_box[0]
    height = sram_box[3] - sram_box[1]
    errors = []
    if core[2] - core[0] < width:
        errors.append('core width is smaller than SRAM width')
    if core[3] - core[1] < height:
        errors.append('core height is smaller than SRAM height')
    if sram_box[2] > die[2]:
        errors.append('SRAM xMax exceeds die xMax')
    elif not strictly_inside(sram_box, die):
        errors.append('SRAM is not strictly inside the die')
    if not strictly_inside(sram_box, core):
        errors.append('SRAM is not strictly inside the core')
    if not (die[0] <= core[0] < core[2] <= die[2] and die[1] <= core[1] < core[3] <= die[3]):
        errors.append('core is not contained in the die')
    if errors:
        raise ValueError(', '.join(errors))


class ControllerSRAMBinding(unittest.TestCase):
    def test_banked_sram_and_clock_driver_fit_the_floorplan(self):
        example = Path(__file__).resolve().parents[1] / 'examples/digital/sram_ctrl'
        floorplan = (example / 'floorplan.tcl').read_text()
        power = (example / 'power.tcl').read_text()

        def capture(pattern, script):
            match = re.search(pattern, script, re.MULTILINE)
            self.assertIsNotNone(match, pattern)
            return match.groups()

        def area(option):
            coordinates, = capture(rf'-{option}_area \{{([^}}]+)\}}', floorplan)
            return tuple(map(Fraction, coordinates.split()))

        def placement(instance):
            coordinate = r'\[expr \{round\(([\d.]+) \* \$units\)\}\]'
            return tuple(map(Fraction, capture(rf'^\${instance} setLocation {coordinate} {coordinate}$', floorplan)))

        die, core = area('die'), area('core')
        row_limit, = capture(
            r'^\s*if \{\[\$row getOrient\] ne "R0" \|\| '
            r'\[lindex \[\$row getOrigin\] 1\] >= round\(([\d.]+) \* \$units\)\} \{\n'
            r'\s*odb::dbRow_destroy \$row$', floorplan,
        )
        power_limit, = capture(r'^set row_area [^\n]+\\\n[^\n]+round\(([\d.]+) \* \$units\)', power)
        row_ceiling = Fraction(row_limit)
        self.assertEqual(row_ceiling, Fraction(power_limit))

        architecture = load_architecture()
        site_pitch = Fraction(str(architecture['site_pitch_nm'])) / 1000
        row_height = Fraction(str(architecture['row_height_nm'])) / 1000

        def on_site_grid(box):
            steps = (site_pitch, row_height) * 2
            return all(value % step == 0 for value, step in zip(box, steps, strict=True))

        contract = resolve_member(MASTER)
        macro = Core(contract)
        units = int(1000 / macro.tech.dbu_nm)
        with TemporaryDirectory() as work:
            gds, lef = Path(work) / 'sram.gds', Path(work) / 'sram.lef'
            macro.write_gds(gds)
            lef.write_text(macro_lef(gds, outline_layer=OUTLINE_LAYER, contract=contract), encoding='ascii')
            abstract = read_lef(lef, units)
        macro_width, macro_height = (Fraction(value, units) for value in abstract.size)

        sx, sy = placement('sram')
        sram_box = (sx, sy, sx + macro_width, sy + macro_height)
        self.assertTrue(on_site_grid(core), core)
        check_sram_fit(die, core, sram_box)
        self.assertGreater(sy, row_ceiling)

        stripe_options = capture(
            r'^add_pdn_stripe -grid core -layer metal4 -width ([\d.]+) -pitch ([\d.]+) '
            r'-spacing ([\d.]+) -offset ([\d.]+)$', power,
        )
        width, pitch, spacing, offset = map(Fraction, stripe_options)
        self.assertGreater(width, 0)
        self.assertGreater(pitch, 0)
        regular_spans = []
        for center in (core[0] + offset, core[0] + offset + width + spacing):
            left = center - width / 2
            while left < core[2]:
                regular_spans.append((max(left, core[0]), min(left + width, core[2])))
                left += pitch
        self.assertTrue(regular_spans)

        rail_spans = {}
        for supply in ('VDD', 'VSS'):
            geometry = abstract.pins[supply].geometry
            self.assertEqual(set(geometry), {'metal4'})
            (left, _, right, _), = geometry['metal4']
            rail_spans[supply] = (Fraction(left, units), Fraction(right, units))

        def check_sram_stripes(sram_x):
            if sram_x % Fraction('0.14'):
                raise ValueError('SRAM X is off the metal4 track grid')
            for supply, (left, right) in rail_spans.items():
                for regular_left, regular_right in regular_spans:
                    if max(sram_x + left, regular_left) <= min(sram_x + right, regular_right):
                        raise ValueError(f'SRAM {supply} stripe overlaps the regular metal4 PDN grid')

        check_sram_stripes(sx)

        dx, dy = placement('driver')
        clock = build(DRIVER)
        driver_width, driver_height = Fraction(clock.width, units), Fraction(clock.height, units)
        rows = (core[0], core[1], core[2], row_ceiling)

        def check_driver_placement(driver_y):
            driver_box = (dx, driver_y, dx + driver_width, driver_y + driver_height)
            self.assertTrue(on_site_grid(driver_box), driver_box)
            self.assertTrue(strictly_inside(driver_box, rows), (driver_box, rows))
            # Row zero starts at core yMin in R0 orientation. The floorplan deletes the alternating rows.
            self.assertEqual((driver_y - core[1]) % (2 * row_height), 0,
                             'clock driver is not on a retained R0 row')

        check_driver_placement(dy)

        old_die = tuple(map(Fraction, '0 0 65 100'.split()))
        old_core = tuple(map(Fraction, '3.8 4.2 58.9 96.6'.split()))
        with self.assertRaisesRegex(ValueError, 'core width is smaller than SRAM width') as failure:
            check_sram_fit(old_die, old_core, sram_box)
        self.assertIn('SRAM xMax exceeds die xMax', str(failure.exception))

        with self.assertRaisesRegex(ValueError, 'core is not contained in the die'):
            check_sram_fit((die[0], die[1], Fraction(68), die[3]), core, sram_box)
        with self.assertRaisesRegex(ValueError, 'VDD stripe overlaps the regular metal4 PDN grid'):
            check_sram_stripes(Fraction('10.780'))
        with self.assertRaisesRegex(ValueError, 'SRAM X is off the metal4 track grid'):
            check_sram_stripes(Fraction('8.410'))
        with self.assertRaisesRegex(AssertionError, 'clock driver is not on a retained R0 row'):
            check_driver_placement(Fraction('25.2'))

    def test_8x2_wrapper_has_fixed_master_and_native_bus_widths(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        top = render_top(contract)
        instance = 'ZPDK45_SRAM_8X2 sram ('
        self.assertEqual(top.count(instance), 1)
        self.assertIn('input wire [2:0] address', top)
        self.assertIn('input wire [1:0] write_data', top)
        self.assertIn('output wire [1:0] readback', top)
        self.assertIn('.ADDRESS_WIDTH(3), .DATA_WIDTH(2)', top)
        self.assertIn('.A(macro_address)', top.split(instance, 1)[1])
        self.assertEqual(read_latency(contract), 1)

    def test_8x2_scoreboard_distinguishes_all_addresses_and_data_bits(self):
        contract = resolve_member('ZPDK45_SRAM_8X2')
        cycles, windows = stimulus(contract)
        history = expected_history(contract, cycles)
        window = windows['active']
        active = history[window.first_edge - 1:window.first_edge + window.cycles - 1]
        words = {f'{address:03b}': [] for address in range(8)}
        for row in active:
            if row['operation'] == 'read':
                words[row['pins_at_sample']['A']].append(row['macro_word_after_sample'])
        self.assertTrue(all(len(reads) >= 2 for reads in words.values()))
        signatures = {tuple(reads[:2]) for reads in words.values()}
        self.assertEqual(len(signatures), 8)
        for bit in range(2):
            self.assertEqual({read[bit] for reads in signatures for read in reads}, {'0', '1'})

    def test_wrapper_connects_the_qualified_driver_to_only_the_sram(self):
        top = render_top(resolve_member(MASTER), clock_driver=DRIVER)
        self.assertIn(f'{DRIVER} {DRIVER_INSTANCE} (.A(clk), .Y({DRIVER_NET}));', top)
        self.assertEqual(top.count(DRIVER_NET), 3)
        self.assertIn(f'.CLK({DRIVER_NET})', top)
        self.assertIn('.clk(clk)', top)


class PhysicalBindings(unittest.TestCase):
    def setUp(self):
        self.contract = resolve_member(MASTER)
        self.plan = dict(instance='sram', master=MASTER, driver=DRIVER, driver_instance=DRIVER_INSTANCE,
                         driver_net=DRIVER_NET, clock_pin='CLK', top_clock='clk',
                         pins=pin_bindings(self.contract))
        self.synth = self.synthesis_fixture()

    def synthesis_fixture(self):
        signals = {net.split('[')[0] for net in self.plan['pins'].values()} | {'clk'}
        widths = {name: sum(net.split('[')[0] == name for net in self.plan['pins'].values()) or 1
                  for name in signals}
        nets = {name: {'bits': list(range(i*4, i*4+widths[name]))}
                for i, name in enumerate(sorted(signals), 1)}
        bits = {pin: bit for name, net in nets.items() for pin, bit in scalar_bits(name, net).items()}
        connections = {}
        for name, ordered in self.contract.port_bits.items():
            # The logical bus declaration descends, so Yosys writes bit zero first.
            connections[name] = [bits[self.plan['pins'][pin]] for pin in reversed(ordered)]
        driver = {'A': [bits['clk']], 'Y': [bits[DRIVER_NET]]}
        return {'modules': {
            'sram_ctrl': {'netnames': nets, 'cells': {
                'sram': {'type': MASTER, 'connections': connections},
                DRIVER_INSTANCE: {'type': DRIVER, 'connections': driver},
            }},
            MASTER: {'attributes': {'blackbox': '1'},
                     'ports': {pin: {'bits': values} for pin, values in connections.items()}},
            DRIVER: {'attributes': {'blackbox': '1'},
                     'ports': {pin: {'bits': values} for pin, values in driver.items()}},
        }}

    def test_scalar_bit_indices_respect_offset_and_ascending_ports(self):
        self.assertEqual(scalar_bits('A', dict(bits=[12, 13, 14], offset=3, upto=1)),
                         {'A[5]': 12, 'A[4]': 13, 'A[3]': 14})

    def test_synthesis_requires_the_master_and_every_ordered_binding(self):
        macro_synthesis(self.synth, 'sram_ctrl', self.plan)
        for fault in ('missing', 'substituted', 'duplicated', 'logic', 'swapped', 'bypass'):
            with self.subTest(fault=fault):
                bad = deepcopy(self.synth)
                cells = bad['modules']['sram_ctrl']['cells']
                if fault == 'missing':
                    del cells['sram']
                elif fault == 'substituted':
                    cells['sram']['type'] = 'ZPDK45_SRAM_4X2'
                elif fault == 'duplicated':
                    cells['extra'] = cells['sram']
                elif fault == 'logic':
                    bad['modules'][MASTER]['attributes']['blackbox'] = '0'
                elif fault == 'swapped':
                    cells['sram']['connections']['DIN'].reverse()
                else:
                    cells['sram']['connections']['CLK'] = cells[DRIVER_INSTANCE]['connections']['A']
                expected = 'pin binding differs' if fault in ('swapped', 'bypass') else 'exactly one black-boxed'
                with self.assertRaisesRegex(ValueError, expected):
                    macro_synthesis(bad, 'sram_ctrl', self.plan)

    def test_routed_driver_branch_rejects_bypass_and_extra_loads(self):
        cells = {'sram': MASTER, DRIVER_INSTANCE: DRIVER}
        good = {'sram': {'CLK': 'branch'}, DRIVER_INSTANCE: {'A': 'clk', 'Y': 'branch'}}
        self.assertEqual(macro_clock(cells, good, self.plan), 'branch')
        for change in ({'sram': {'CLK': 'clk'}}, {'unexpected': {'A': 'branch'}}):
            with self.assertRaisesRegex(ValueError, 'dedicated driver and exactly one sink'):
                macro_clock(cells, good | change, self.plan)
        with self.assertRaisesRegex(ValueError, 'exactly one sink'):
            macro_clock(cells, good, self.plan, [('branch', 'metal4', (0, 0, 1, 1))])

    def test_reference_fault_swaps_only_the_two_ordered_data_bindings(self):
        terminals = self.contract.terminals
        source = (f'.subckt {MASTER} '+ ' '.join(terminals) + f'\n.ends {MASTER}\n'
                  '.subckt sram_ctrl VDD VSS\n'
                  'Xclock clk sram_clk VDD VSS CLKBUF_X4\n'
                  'Xsram ' + ' '.join(f'n{i}' for i in range(len(terminals))) + f' {MASTER}\n'
                  '.ends sram_ctrl\n')
        changed = swap_reference_bits(source, self.contract)
        pairs = [(before, after) for before, after in zip(source.splitlines(), changed.splitlines())
                 if before != after]
        before, after = pairs[0]
        self.assertEqual(len(pairs), 1)
        self.assertTrue(before.startswith('Xsram '))
        differences = {i-1 for i, (left, right) in enumerate(zip(before.split(), after.split()))
                       if left != right}
        self.assertEqual({terminals[i] for i in differences}, {'DIN[0]', 'DIN[1]'})
        self.assertEqual(swap_reference_bits(changed, self.contract), source)


class PhysicalInputs(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.kit = self.work / 'pdk'
        drc.deck(self.kit)
        lvs.deck(self.kit)
        self.handoff = self.work / 'handoff'
        self.out = self.work / 'output'

    def run_entry_point(self):
        main(['--pdk', str(self.kit), '--out', str(self.out), '--clock-driver', str(self.handoff)])

    def test_entry_point_rejects_missing_or_edited_installed_verification_sources(self):
        _, digests = installed_decks(self.kit)
        expected = {'drc/zpdk45.drc', 'lvs/zpdk45.lvs', 'lvs/zpdk45_lvs.rb', 'lvs/zpdk45_reference.py'}
        self.assertEqual(set(digests), {'libs.tech/klayout/' + name for name in expected})
        for source, digest in digests.items():
            path = self.kit / source
            good = path.read_bytes()
            self.assertEqual(digest, sha(path))
            with self.subTest(source=source, fault='missing'):
                path.unlink()
                with self.assertRaisesRegex(ValueError, 'Missing installed verification source: .*' + path.name):
                    self.run_entry_point()
            with self.subTest(source=source, fault='edited'):
                path.write_bytes(good + b'\n')
                with self.assertRaisesRegex(ValueError, 'differs from rendered bytes: .*' + path.name):
                    self.run_entry_point()
            path.write_bytes(good)
        self.assertFalse(self.out.exists())

    def test_entry_point_rejects_substituted_clock_driver_gds_and_lef(self):
        physical = self.handoff / 'physical'
        views = master_views(physical / 'pdk/libs.ref/zpdk45_std', DRIVER)
        clock = build(DRIVER)
        good = {'gds': encode(clock), 'lef': cell_lef((clock,)).encode(), 'cdl': cdl(clock).encode()}
        for kind, data in good.items():
            views[kind].parent.mkdir(parents=True)
            views[kind].write_bytes(data)
        report = physical / 'result.json'
        report.write_text(json.dumps({'netlist_sha256': sha(views['cdl'])}))
        receipt = dict(master=DRIVER, wire_ff=WIRE_LIMIT_FF, base_liberty_sha256={},
                       observations=[dict(corner=corner, design={'violations': 0}) for corner in CORNERS],
                       evidence_sha256={'physical/result.json': sha(report)})
        (self.handoff / 'qualification.json').write_text(json.dumps(receipt))
        self.assertEqual(qualified_driver(self.handoff, {}), (receipt, good))

        swapped = {'A': 'Y', 'Y': 'A'}
        substitute = replace(clock, labels=tuple((layer, purpose, swapped.get(name, name), x, y)
                                                 for layer, purpose, name, x, y in clock.labels))
        self.assertEqual(substitute.name, DRIVER)
        for kind, data in (('gds', encode(substitute)), ('lef', cell_lef((substitute,)).encode())):
            with self.subTest(view=kind):
                self.assertNotEqual(data, good[kind])
                views[kind].write_bytes(data)
                with self.assertRaisesRegex(ValueError, f'Clock driver {kind.upper()} differs'):
                    self.run_entry_point()
                self.assertFalse((self.out / 'pdk').exists())
                views[kind].write_bytes(good[kind])


class SavedPhysicalControls(unittest.TestCase):
    def setUp(self):
        import klayout.db as db

        self.db = db
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.layout = db.Layout()
        self.layout.dbu = float(Inputs().dbu_nm / 1000)
        self.top = self.layout.create_cell(TOP)

    def reread(self, name):
        path = self.work / (name + '.gds')
        save_drawing(self.layout, self.top, path)
        return read_drawing(path, TOP)

    def child(self, name):
        cell = self.layout.create_cell(name)
        cell.shapes(self.layout.layer(1, 0)).insert(self.db.Box(0, 0, 20, 20))
        return cell.cell_index()

    def test_saved_gds_rejects_magnified_sram_at_the_correct_origin(self):
        db = self.db
        cell = self.child(MASTER)
        transform = db.Trans(100, 200)
        orientation = f'R{90 * transform.angle}'
        placement = {INSTANCE: (orientation, 'FIRM', 100, 200, 100, 200, 120, 220)}
        instance = self.top.insert(db.CellInstArray(cell, transform))
        layout, top = self.reread('nominal')
        check_placements(layout, top, {INSTANCE: MASTER}, placement, {}, 1)

        instance.cplx_trans = db.ICplxTrans(2, 0, False, 100, 200)
        layout, top = self.reread('magnified')
        self.assertEqual(next(top.each_inst()).cplx_trans.mag, 2)
        with self.assertRaisesRegex(ValueError, 'Merged placement differs'):
            check_placements(layout, top, {INSTANCE: MASTER}, placement, {}, 1)

    def test_saved_gds_counts_overlapping_tap_array_elements(self):
        db = self.db
        master = TAP_MASTER
        cell = self.child(master)
        cells = {'tap0': master, 'tap1': master}
        transform = db.Trans(100, 200)
        orientation = f'R{90 * transform.angle}'
        placements = {name: (orientation, 'PLACED', x, 200, x, 200, x + 20, 220)
                      for name, x in [('tap0', 100), ('tap1', 140)]}
        array = self.top.insert(db.CellInstArray(cell, transform, db.Vector(40, 0), db.Vector(), 2, 1))
        layout, top = self.reread('array')
        saved, = top.each_inst()
        self.assertEqual(saved.na * saved.nb, 2)
        check_placements(layout, top, cells, placements, {}, 1)

        self.top.insert(db.CellInstArray(cell, db.Trans(140, 200)))
        layout, top = self.reread('overlap')
        self.assertEqual(sum(1 for _ in top.each_inst()), 2)
        self.assertEqual(array.na * array.nb, 2)
        with self.assertRaisesRegex(ValueError, r'Merged placement differs: \[\] missing, .* unexpected'):
            check_placements(layout, top, cells, placements, {}, 1)

    def test_saved_metal4_bridge_shorts_the_supply_grids(self):
        layer = 'metal4'
        pins = {INSTANCE: {'VDD': 'VDD', 'VSS': 'VSS'}}
        boxes = {(INSTANCE, 'VDD'): [(layer, (100, 200, 160, 260))],
                 (INSTANCE, 'VSS'): [(layer, (320, 200, 380, 260))]}
        ports = [('VDD', layer, (100, 0, 160, 60)), ('VSS', layer, (320, 0, 380, 60))]
        shapes = self.top.shapes(layer_index(self.layout, Inputs(), layer))
        for left, right in [(100, 160), (320, 380)]:
            shapes.insert(self.db.Box(left, 0, right, 260))
        layout, top = self.reread('isolated')
        self.assertEqual(metal_connectivity(layout, top, pins, ports, boxes),
                         dict(supplies={'VDD': True, 'VSS': True}, supply_short=False, signals={}))

        short_pg_feeds(self.layout, self.top, boxes)
        layout, top = self.reread('shorted')
        self.assertEqual(metal_connectivity(layout, top, pins, ports, boxes),
                         dict(supplies={'VDD': False, 'VSS': False}, supply_short=True, signals={}))
