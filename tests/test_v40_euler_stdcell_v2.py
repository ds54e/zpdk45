# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact placement, published-view consistency and broken physical controls."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from itertools import permutations, product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from generators.digital.liberty.config import FINAL_CELLS, switch_value
from generators.digital.stdcells import euler_publish as publish, euler_v2 as v2
class EulerStdcellV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = Path(cls.enterClassContext(TemporaryDirectory())) / 'views'
        cls.manifest = publish.synthesize(cls.out)
    def test_inventory_and_physical_envelope(self):
        names = set(FINAL_CELLS) - {*v2.FILLERS, 'TAPCELL_X1'}
        self.assertEqual(self.manifest, publish.verify(self.out))
        self.assertEqual(set(self.manifest['cells']), names | {'FA_X1', 'SDFFR_X1', 'CLKBUF_X4'})
        for key, value in (('site_pitch_nm', 190), ('row_height_nm', 1400), ('rail_profile', 'mirrored_70nm')):
            self.assertEqual(self.manifest[key], value)
        for name, row in self.manifest['cells'].items():
            with self.subTest(cell=name):
                self.assertEqual(row['sites'], row['columns'] + row['diffusion_breaks'] +
                                 row['end_cap_sites'] + row['routing_sites'])
                self.assertAlmostEqual(row['width_um'], row['sites'] * .190)
                self.assertLessEqual(row['width_um'], 10.0)
                self.assertEqual(row['field_poly_routes'], 0)
                self.assertTrue(row['drive_parity'])
                self.assertEqual(len(row['sha256']), 4)
                if name in names:
                    self.assertLess(row['width_um'], row['v1_width_um'])
        for name in ('INV_X2', 'INV_X4', 'INV_X8'):
            row, strength = self.manifest['cells'][name], int(name[-1])
            self.assertEqual((row['columns'], row['drive']['n']['total_finger_width_nm']), (strength, strength * 200))
    def test_fold_a_wide_device_and_preserve_every_branch(self):
        arch = v2.architecture()
        for strength in (2, 4, 8):
            fets = tuple(replace(fet, width=fet.width * strength) for fet in v2.source_cell('INV_X1').fets)
            folded = v2.fold(fets, arch)
            self.assertEqual(len(folded), 2 * strength)
            for original in fets:
                fingers = [fet for fet in folded if fet.origin == original.identity]
                self.assertEqual(sum(fet.width for fet in fingers), original.width)
                self.assertTrue(all(f.length == original.length and arch.dbu(f.width) <= arch.max_finger for f in fingers))
    def test_cdl_encodes_the_drawn_finger_count(self):
        layout = v2.place('INV_X8')
        raw = (self.out / 'INV_X8.cdl').read_text()
        for text in ('W=1600n L=50n', 'NF=8 M=1'):
            self.assertEqual(raw.count(text), 2)
        with self.assertRaisesRegex(ValueError, 'folded finger count'):
            v2.audit_cdl('INV_X8', raw.replace('NF=8', 'NF=7', 1), layout.columns, layout.centers)
    def test_brute_force_optimality(self):
        def paths(fets):
            for order in permutations(fets):
                for flips in product((False, True), repeat=len(order)):
                    domains = [(f.right, f.left) if flip else (f.left, f.right)
                               for f, flip in zip(order, flips, strict=True)]
                    broken = {j for j, (a, b) in enumerate(zip(domains, domains[1:]), 1) if a[1] != b[0]}
                    yield tuple(f.gate for f in order), broken
        for name in ('NAND2_X1', 'NOR2_X1', 'AOI21_X1', 'OAI21_X1'):
            with self.subTest(cell=name):
                fets = v2.source_cell(name).fets
                ns, ps = ([f for f in fets if f.polarity == p] for p in v2.POLARITIES)
                optimum = min(len(a | b) for gates, a in paths(ns)
                              for pgates, b in paths(ps) if gates == pgates)
                self.assertEqual(len(v2.break_sites(v2.solve(fets))), optimum)
    def test_abutment_and_pin_access(self):
        arch = v2.architecture()
        self.assertEqual(v2.diagonal_notch({(0, 0, 140, 140), (190, 215, 330, 355)}, 140), (140, 140, 190, 215))
        offset = arch.grid * v2.TRACK_OFFSET_GRID_STEPS
        landing = arch.rule('VIA2.1') + 2 * arch.rule('METAL2.4')
        for name in (*v2.FILLERS, 'TAPCELL_X1'):
            companion = v2.build(name, rail_profile=v2.RAIL_PROFILE)
            for layer, (low, high) in arch.wells.items():
                self.assertIn(arch.inputs.rectangle(layer, (0, low, companion.width, high)), companion.rectangles)
        inverter = v2.place('INV_X1').cell
        ports, _, _ = v2.audit_geometry(inverter)
        spacing, y = arch.edge_spacing['metal2'], sum(ports['A'][1::2]) // 2
        patch = arch.inputs.rectangle('metal2', (ports['A'][2] + spacing - arch.grid, y, inverter.width - spacing, y + arch.grid))
        with self.assertRaisesRegex(ValueError, 'metal2 violates pin clearance'):
            v2.audit_geometry(replace(inverter, rectangles=(*inverter.rectangles, patch)))
        for name in self.manifest['cells']:
            cell = v2.decode_gds(name, (self.out / f'{name}.gds').read_bytes())
            pins, masks, _ = v2.audit_geometry(cell)
            for net in pins.keys() - set(v2.RAILS):
                x1, y1, x2, y2 = pins[net]
                for shift in (-offset, offset):
                    center = ((x1 + x2) // 2, (y1 + y2) // 2 + shift)
                    self.assertIn(center[1] % arch.upper_track, (offset, arch.upper_track - offset))
                    self.assertTrue(v2.contains(pins[net], v2.centered(*center, arch.m2, landing)), (name, net))
            for layer, boxes in masks.items():
                continuous = layer in ('pwell', 'nwell', 'nimplant', 'pimplant')
                spacing = 0 if continuous else arch.inputs.value('space', 'active' if layer == 'vtg' else layer)
                for x1, y1, x2, y2 in boxes:
                    if continuous or (layer == 'metal1' and (x1, y1, x2, y2) in (pins['VDD'], pins['VSS'])):
                        self.assertEqual((x1, x2), (0, cell.width), (name, layer))
                        continue
                    left, right = x1, cell.width - x2
                    self.assertGreaterEqual(2 * min(left, right), spacing, (name, layer))
                    for orientation, neighbor in (('unflipped|unflipped', left), ('unflipped|mirrored', right)):
                        self.assertGreaterEqual(right + neighbor, spacing, (name, layer, orientation))
    def test_published_geometry_and_netlist_negative_controls(self):
        name = 'NAND2_X1'
        columns = v2.aligned_columns(name)
        cell = v2.decode_gds(name, (self.out / f'{name}.gds').read_bytes())
        arch = v2.architecture()
        poly = arch.inputs.rectangle('poly', (200, 1340, 560, 1440))
        oversized = replace(cell.rectangles[0], x2=arch.dbu(10070))
        pad = arch.inputs.rectangle('metal2', tuple(map(arch.dbu, (27.5, 400, 162.5, 470))))
        reflected = replace(pad, x1=cell.width - pad.x2, x2=cell.width - pad.x1)
        under_rail = replace(pad, x1=arch.pitch, x2=arch.pitch + arch.m2, y1=arch.rail, y2=arch.rail + arch.m2)
        for error, shapes in (('field-poly', (*cell.rectangles, poly)),
                              ('tap envelope', (oversized, *cell.rectangles[1:])),
                              ('metal2 violates power-rail clearance', (*cell.rectangles, under_rail)),
                              *(('metal2 violates cell edge spacing', (*cell.rectangles, r)) for r in (pad, reflected))):
            changed = v2.gds.encode(replace(cell, rectangles=shapes))
            with self.assertRaisesRegex(ValueError, error):
                v2.audit_geometry(v2.decode_gds(name, changed), columns)
        via = next(r for r in cell.rectangles if r.layer == arch.inputs.layers['via1']['gds_layer'])
        redundant = replace(via, y1=via.y1 + arch.grid, y2=via.y2 + arch.grid)
        self.assertEqual(v2.space_via_cuts(replace(cell, rectangles=(*cell.rectangles, redundant)), columns, arch), cell)
        disconnected = replace(cell, rectangles=tuple(r for r in cell.rectangles if r.layer != via.layer))
        unlabelled = replace(cell, labels=tuple(label for label in cell.labels if label[2] != 'NX'))
        port = next(p for p in cell.pins if p.layer == arch.inputs.layers['metal2']['gds_layer'])
        def shift(rect):
            return replace(rect, y1=rect.y1 - arch.grid, y2=rect.y2 - arch.grid) if v2.box(rect) == v2.box(port) else rect
        misaligned = replace(cell, pins=tuple(map(shift, cell.pins)), rectangles=tuple(map(shift, cell.rectangles)))
        for error, altered in (('open or short|floating', disconnected), ('missing internal GDS labels', unlabelled),
                               ('no track-aligned pin landing', misaligned)):
            with self.assertRaisesRegex(ValueError, error):
                v2.audit_geometry(altered, columns)
        first, second = columns[0][0], columns[1][0]
        self.assertEqual(first.right, second.left)
        for actual, expected in (('W=195n', 'drive-strength parity'), ('wrong_node', 'D/S abutment')):
            lines = (self.out / f'{name}.cdl').read_text().splitlines()
            index = next(j for j, line in enumerate(lines) if line.startswith(f'M{second.identity} '))
            fields = lines[index].split()
            fields[6 if actual.startswith('W=') else 3] = actual
            lines[index] = ' '.join(fields)
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                v2.audit_cdl(name, '\n'.join(lines) + '\n', columns, v2.place(name).centers)
    def test_new_logic(self):
        ports, rows = v2.full_adder()
        self.assertEqual(ports, ('A', 'B', 'CI', 'S', 'CO', 'VDD', 'VSS'))
        for bits in product((0, 1), repeat=3):
            values = dict(zip(ports, bits))
            self.assertEqual(switch_value(rows, values, 'S'), sum(bits) % 2)
            self.assertEqual(switch_value(rows, values, 'CO'), sum(bits) // 2)
        scan_reset = v2.source_cell('SDFFR_X1')
        self.assertEqual(scan_reset.ports, ('D', 'SI', 'SE', 'CLK', 'RN', 'Q', 'VDD', 'VSS'))
        base = v2.topology('DFFR_X1')[1]
        rows = {f.identity: (f.polarity, f.right, f.gate, f.left) for f in scan_reset.fets}
        for identity, polarity, drain, gate, source in base:
            self.assertEqual(rows[identity], (polarity, drain, gate, 'SCAN_DATA' if source == 'D' else source))
        self.assertIn('posedge CLK or negedge RN', v2.verilog_text('SDFFR_X1'))
        self.assertIn('Q <= SE ? SI : D', v2.verilog_text('SDFFR_X1'))
    def test_sequential_padding_and_invalid_options(self):
        arch = v2.architecture()
        for name in ('DFF_X1', 'DLH_X1', 'SDFFR_X1', 'FA_X1', 'INV_X8'):
            with self.subTest(cell=name):
                base = v2.place(name)
                padded = v2.place(name, 4)
                self.assertEqual(padded.cell.width - base.cell.width, 4 * arch.pitch * v2.source_cell(name).sequential)
                self.assertEqual(base.columns, padded.columns)
                v2.audit_geometry(padded.cell, padded.columns)
        for value in (True, -1):
            with self.assertRaisesRegex(ValueError, 'nonnegative'):
                v2.place('DFF_X1', value)
        with self.assertRaisesRegex(ValueError, 'tap envelope'):
            v2.place('DFF_X1', 53)
    def test_determinism_and_no_clobber(self):
        self.assertEqual((self.out / v2.MANIFEST).read_bytes(), publish.canonical(self.manifest))
        with self.assertRaises(FileExistsError):
            publish.synthesize(self.out)
        with TemporaryDirectory() as scratch:
            self.assertEqual(publish.synthesize(other := Path(scratch) / 'new'), self.manifest)
            for path in self.out.iterdir():
                self.assertEqual(path.read_bytes(), (other / path.name).read_bytes())
            (link := Path(scratch) / 'link').symlink_to(other, target_is_directory=True)
            for action in (publish.synthesize, publish.verify):
                with self.assertRaisesRegex(ValueError, 'Symlink'):
                    action(link)
            (victim := other / 'INV_X1.lef').unlink()
            victim.symlink_to(self.out / victim.name)
            with self.assertRaisesRegex(ValueError, 'Symlink'):
                publish.verify(other)
    def test_cli_and_refuse_changed_lef(self):
        with redirect_stdout(stream := StringIO()):
            publish.main(['area-table', '--out', str(self.out)])
        for label in ('| FA_X1 | — |', '| Cells with a v1 view |'):
            self.assertIn(label, stream.getvalue())
        artifacts = {path: (self.out / path).read_bytes() for path in v2.ARTIFACTS}
        for master, direction in [('MUX2_X1', b'INPUT'), ('FA_X1', b'OUTPUT')]:
            self.assertIn(b'PIN S\n    DIRECTION ' + direction, artifacts[f'{master}.lef'])
        artifacts['INV_X1.lef'] = artifacts['INV_X1.lef'].replace(b'PIN A', b'PIN A_CHANGED')
        with self.assertRaisesRegex(ValueError, 'LEF differs'):
            v2.manifest_table(artifacts, 0)

    def test_release_six_joins_all_signal_pins(self):
        from collections import Counter
        from fractions import Fraction
        from itertools import combinations
        import re
        import klayout.db as k
        from generators.digital.flow.kit_select import lef_interfaces
        from generators.digital.stdcells.install import _euler_abstract

        def metal2(text):
            layer = re.search(r'(?m)^ +LAYER metal2 ;\n((?: +RECT [^\n]+\n)*)', text)
            return [tuple(map(Fraction, line.split()[1:5])) for line in layer[1].splitlines()] if layer else []

        def pin_body(text, pin):
            return text.split(f'\n  PIN {pin}\n', 1)[1].split(f'\n  END {pin}\n', 1)[0]

        def pin_rects(text, pin):
            return metal2(pin_body(text, pin))

        def obs_body(text):
            return text.partition('\n  OBS\n')[2].partition('\n  END\n')[0] + '\n'

        arch = v2.architecture()
        scale = Fraction(1000) / arch.inputs.dbu_nm

        def rect_region(rects):
            return k.Region([k.Box(*(int(value * scale) for value in rect)) for rect in rects])

        def without_metal2(body):
            return re.sub(r'(?m)^    LAYER metal2 ;\n(?:      RECT [^\n]+\n)*', '', body)

        count = widened = 0
        self.assertEqual(len(v2.NAMES), 52)
        for name in v2.NAMES:
            with self.subTest(cell=name):
                original = (self.out / f'{name}.lef').read_text()
                raw = (self.out / f'{name}.gds').read_bytes()
                text = _euler_abstract(name, original, raw, selected=(6, 0))
                legacy = _euler_abstract(name, original, raw, selected=(5, 5))
                ports = v2.source_cell(name).ports
                pins = [pin for pin in ports if pin not in v2.RAILS]
                count += len(pins)
                self.assertEqual(lef_interfaces(text), [(name, list(ports))])
                self.assertNotRegex(text, r'(?m)^ +LAYER [^\n]+\n(?! +RECT )')
                self.assertNotIn('\n  OBS\n  END\n', text)
                self.assertEqual(without_metal2(obs_body(text)).strip(), without_metal2(obs_body(original)).strip())
                for rail in v2.RAILS:
                    self.assertEqual(pin_body(text, rail), pin_body(original, rail))

                layout = k.Layout()
                layout.read_bytes(raw)
                cell = layout.top_cell()
                drawing = []
                for layer in ('metal1', 'via1', 'metal2'):
                    entry = arch.inputs.layers[layer]
                    index = layout.layer(entry['gds_layer'], entry['purposes']['drawing'])
                    drawing.append(k.Region(cell.begin_shapes_rec(index)).merged())
                m1, vias, m2 = drawing

                blocked = metal2(obs_body(text))
                shapes = {pin: pin_rects(text, pin) for pin in pins}
                before = Counter(metal2(obs_body(original)))
                after = Counter(blocked)
                for pin, rects in shapes.items():
                    landings = pin_rects(original, pin)
                    prior = pin_rects(legacy, pin)
                    self.assertEqual(len(landings), 1)
                    self.assertTrue(set(landings) <= set(prior) <= set(rects))
                    widened += len(rects) > len(prior)
                    self.assertFalse(any(v2.clearance(a, b) == 0 for a in rects for b in blocked), pin)
                    reached = m2.overlapping(rect_region(landings))
                    while True:
                        lower = m1.overlapping(vias.overlapping(reached))
                        added = m2.overlapping(vias.overlapping(lower)) - reached
                        if added.is_empty():
                            break
                        reached = (reached + added).merged()
                    self.assertTrue((rect_region(rects) ^ reached).is_empty(), pin)
                    self.assertTrue((rect_region(blocked) & reached).is_empty(), pin)
                    before.update(landings)
                    after.update(rects)
                self.assertEqual(before, after)
                self.assertTrue((rect_region(after) ^ m2).is_empty())
                for first, second in combinations(shapes, 2):
                    self.assertFalse(any(v2.clearance(a, b) == 0 for a in shapes[first] for b in shapes[second]),
                                     (first, second))
                if name in ('TIEHI', 'TIELO'):
                    self.assertFalse(blocked)
                    self.assertGreater(len(shapes['Y']), 1)
                if name == 'OAI21_X1':
                    # The second via makes this metal2 island part of Y. Removing
                    # that cut leaves the overlapping metal1 and metal2 intact.
                    crossing = k.Region(k.Box(*map(arch.dbu, (455, 735, 590, 805))))
                    self.assertFalse((m1 & crossing).is_empty())
                    self.assertTrue((crossing - rect_region(shapes['Y'])).is_empty())
                    cut = arch.inputs.rectangle('via1', tuple(map(arch.dbu, (490, 737.5, 555, 802.5))))
                    decoded = v2.decode_gds(name, raw)
                    self.assertIn(cut, decoded.rectangles)
                    altered = replace(decoded, rectangles=tuple(r for r in decoded.rectangles if r != cut))
                    without_via = _euler_abstract(name, original, v2.gds.encode(altered), selected=(6, 0))
                    self.assertTrue((crossing - rect_region(metal2(obs_body(without_via)))).is_empty())
                    self.assertTrue((crossing & rect_region(pin_rects(without_via, 'Y'))).is_empty())
        self.assertEqual((count, widened), (181, 173))


class EulerPinObstructionTests(unittest.TestCase):
    def test_pin_joining_stops_at_the_end_of_its_obstructions(self):
        from generators.digital.stdcells.install import _connected_pin

        arch = v2.architecture()
        landing = tuple(map(arch.dbu, (0, 0, 100, 100)))
        pin = ['MACRO FIRST', '  PIN A', '    PORT', '      LAYER metal2 ;',
               '      RECT 0 0 0.1 0.1 ;', '    END', '  END A']
        joined = ['      RECT 0.1 0 0.2 0.1 ;', '      RECT 0.2 0 0.3 0.1 ;']
        metal2 = ['    LAYER metal2 ;', *joined]
        suffix = ['END FIRST', 'MACRO SECOND', '  OBS', *metal2, '  END', 'END SECOND']
        no_obs = '\n'.join([*pin, 'END FIRST'])
        self.assertEqual(_connected_pin(no_obs, 'A', landing, arch), no_obs.splitlines())
        metal1 = ['    LAYER metal1 ;', '      RECT 0.1 0 0.2 0.1 ;']
        for remaining in ([], metal1):
            with self.subTest(remaining=remaining):
                original = '\n'.join([*pin, '  OBS', *remaining, *metal2, '  END', *suffix])
                obs = ['  OBS', *remaining, '  END'] if remaining else []
                self.assertEqual(_connected_pin(original, 'A', landing, arch),
                                 [*pin[:-2], *joined, *pin[-2:], *obs, *suffix])
