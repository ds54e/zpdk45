# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure Python controls for the Euler geometry and P2 decision receipt."""

from collections import Counter
from copy import deepcopy
from fractions import Fraction
from itertools import permutations, product
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.digital.stdcells.generate import build, topology
from tools import stage0_euler_p2_probe as probe


def oriented_orders(edges):
    for order in permutations(edges):
        for oriented in product(*[[(identity, gate, a, b), (identity, gate, b, a)]
                                   for identity, gate, a, b in order]):
            yield tuple(edge[1] for edge in oriented), tuple(
                a[3] != b[2] for a, b in zip(oriented, oriented[1:]))


def brute_joint(rows):
    """Enumerate both rows independently, then compare matching gate sequences."""
    by_gate = {}
    for gates, breaks in oriented_orders(rows[0]):
        by_gate.setdefault(gates, set()).add(breaks)
    return min((sum(n_breaks) + sum(p_breaks), sum(n or p for n, p in zip(n_breaks, p_breaks)))
               for gates, p_breaks in oriented_orders(rows[1]) for n_breaks in by_gate[gates])


def lef_boxes(lef, master, section, dbu_um):
    macro = lef.split(f'MACRO {master}\n', 1)[1].split(f'\nEND {master}\n', 1)[0]
    block = macro.split(f'  {section}\n', 1)[1].split('\n  END', 1)[0]
    for line in block.splitlines():
        fields = line.split()
        if fields and fields[0] == 'LAYER':
            layer = fields[1]
        if fields and fields[0] == 'RECT':
            yield layer, tuple(int(Fraction(value) / dbu_um) for value in fields[1:-1])


class EulerSolverTest(unittest.TestCase):
    def assert_optimal(self, rows):
        path, breaks = probe.joint_order(rows)
        cost = sum(sum(pair) for pair in breaks), sum(any(pair) for pair in breaks)
        self.assertEqual(cost, brute_joint(rows))
        for index, row in enumerate(rows):
            expected = {identity: (gate, sorted((a, b))) for identity, gate, a, b in row}
            emitted = [pair[index] for pair in path]
            self.assertEqual(Counter(edge[0] for edge in emitted), Counter(expected.keys()))
            for identity, a, b in emitted:
                self.assertEqual(sorted((a, b)), expected[identity][1])
            self.assertEqual([pair[index] for pair in breaks], [False, *(
                a[2] != b[1] for a, b in zip(emitted, emitted[1:]))])
        self.assertEqual(probe.joint_order(tuple(reversed(row) for row in rows)), (path, breaks))

    def test_exact_on_shipped_four_to_six_transistor_cells_and_folded_buffer(self):
        for name in ('NAND2_X1', 'NOR2_X1', 'AOI21_X1', 'OAI21_X1', 'AOI22_X1', 'CLKBUF_X4'):
            with self.subTest(cell=name):
                rows = [[(identity, gate, source, drain)
                         for identity, kind, drain, gate, source in topology(name)[1] if kind == polarity]
                        for polarity in 'np']
                self.assert_optimal(rows)
                path, _ = probe.joint_order(rows)
                gates = {identity: gate for row in rows for identity, gate, _, _ in row}
                self.assertTrue(all(gates[n[0]] == gates[p[0]] for n, p in path))
                if name == 'AOI21_X1':
                    self.assertTrue(all(not any(pair) for pair in probe.joint_order(rows)[1]))

    def test_exact_with_breaks_and_parallel_edges(self):
        pairs = (('AB', 'AC', 'AD', 'AE', 'AA', 'AB'), ('AB', 'BC', 'CA', 'DE', 'EF', 'FD'))
        rows = [tuple((f'{polarity}{index}', str(index), a, b)
                      for index, (a, b) in enumerate(edges)) for polarity, edges in zip('np', pairs)]
        self.assert_optimal(rows)

    def test_empty_and_duplicate_identity(self):
        self.assertEqual(probe.joint_order(((), ())), ([], []))
        with self.assertRaisesRegex(ValueError, 'Duplicate transistor'):
            row = (('0', 'A', 'VSS', 'Y'), ('0', 'B', 'Y', 'VSS'))
            probe.joint_order((row, row))
        with self.assertRaisesRegex(ValueError, 'gate inventories'):
            probe.joint_order(((('0', 'A', 'VSS', 'Y'),), (('1', 'B', 'VDD', 'Y'),)))

    def test_rejects_reversed_producer_edge_in_either_row(self):
        actual = probe.joint_order
        for polarity in range(2):
            def reversed_edge(rows, **options):
                path, breaks = actual(rows, **options)
                pair = list(path[1])
                identity, source, drain = pair[polarity]
                pair[polarity] = (identity, drain, source)
                path[1] = tuple(pair)
                return path, breaks

            with self.subTest(polarity=polarity), patch.object(probe, 'joint_order', reversed_edge):
                with self.assertRaisesRegex(ValueError, 'discontinuous diffusion trail'):
                    probe.prototype('NAND2_X1', probe.Inputs(probe.ROOT), 380, 2800, 140)


class GeometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = probe.build_manifest()
        cls.widths = probe.baseline_widths()
        cls.lef = probe.prototype_lef(cls.manifest, 0)
        cls.dbu_um = Fraction(str(cls.manifest['dbu_nm'])) / 1000

    def test_shipped_cohort_dimensions_and_diffusion_connectivity(self):
        manifest = self.manifest
        probe.validate_manifest(manifest, manifest)
        self.assertEqual((manifest['site_pitch_nm'], manifest['row_height_nm'],
                          manifest['tap_distance_nm'], manifest['rail_profile']),
                         (190, 1400, 20000, 'mirrored_70nm'))
        self.assertEqual(set(manifest['cells']), set(probe.PROTOTYPES))
        self.assertEqual(manifest['deferred_cells'], {
            name: 'deferred_in_v1_substituted' for name in ('FA_X1', 'SDFFR_X1')})
        for name, cell in manifest['cells'].items():
            with self.subTest(name=name):
                self.assertLessEqual(cell['width_um'], 10.0)
                self.assertEqual(cell['field_poly_routes'], 0)
                self.assertEqual(cell['baseline_width_dbu'], build(name).width)
                expected = {identity: (model, gate, sorted((drain, source)), body, w, length)
                            for identity, model, drain, gate, source, body, w, length in build(name).devices}
                actual = cell['transistors']
                self.assertEqual(expected, {identity: (t['model'], t['gate'], sorted((t['left'], t['right'])),
                                                       t['body'], t['w_nm'], t['l_nm'])
                                            for identity, t in actual.items()})
                for polarity, row in cell['diffusion_trails'].items():
                    covered = []
                    for trail in row:
                        self.assertEqual(len(trail['gates']) + 1, len(trail['nodes']))
                        for pos, identity in enumerate(trail['gates']):
                            transistor = actual[identity]
                            self.assertEqual((transistor['left'], transistor['right']),
                                             tuple(trail['nodes'][pos:pos + 2]))
                        covered.extend(trail['gates'])
                    self.assertEqual(Counter(covered), Counter(identity for identity, t in actual.items()
                                                               if t['polarity'] == polarity))
                    self.assertEqual(len(row) - 1, cell['diffusion_breaks'][polarity])
                aligned = [sorted((t['x_dbu'], t['gate']) for t in actual.values() if t['polarity'] == pol)
                           for pol in 'np']
                self.assertEqual(*aligned)
                distances = [b[0] - a[0] for a, b in zip(aligned[0], aligned[0][1:])]
                self.assertTrue(all(distance >= 380 and distance % 380 == 0 for distance in distances))
                if name not in probe.SEQUENTIAL:
                    self.assertTrue(all(distance == 380 for distance in distances))
        folded = manifest['cells']['CLKBUF_X4']['transistors']
        for polarity in 'np':
            fingers = [t for t in folded.values() if t['polarity'] == polarity
                       and 'Y' in (t['left'], t['right'])]
            self.assertEqual(len(fingers), 4)
            self.assertEqual(sum(t['w_nm'] / t['l_nm'] for t in fingers), 16)

    def test_rejects_field_poly_jumper_excess_width_and_drive_shrink(self):
        for name, key, value, reason in (
                ('SDFF_X1', 'field_poly_routes', 1, 'field-poly'), ('SDFF_X1', 'width_um', 10.07, 'width or tap'),
                ('SDFF_X1', 'width_um', 20.0, 'width or tap'), ('CLKBUF_X4', 'w_nm', -2.5, 'drive parity'),
                ('INV_X1', 'rectangles', dict(layer='poly', net='Y', box_dbu=[300, 900, 600, 1000]), 'field-poly')):
            with self.subTest(cell=name, key=key, value=value):
                edited = deepcopy(self.manifest)
                cell = edited['cells'][name]
                if key == 'rectangles':
                    cell[key].append(value)
                elif key == 'w_nm':
                    cell['transistors']['B1NF0'][key] += value
                else:
                    cell[key] = value
                with self.assertRaisesRegex(ValueError, reason):
                    probe.validate_manifest(edited, self.manifest)

    def test_area_weights_and_sequential_extension(self):
        count = {'INV_X1': 2, 'DFF_X1': 3, 'AND2_X1': 5}
        projection = probe.area_projection(count, self.widths, self.manifest, 0)
        expected_total = sum(self.widths[cell] * number for cell, number in count.items())
        expected_cohort = 2 * self.widths['INV_X1'] + 3 * self.widths['DFF_X1']
        self.assertAlmostEqual(projection['f'], expected_cohort / expected_total)
        self.assertAlmostEqual(projection['A_proj'], projection['f'] * projection['r'] + 1 - projection['f'])
        padded = probe.area_projection(count, self.widths, self.manifest, 4)
        self.assertAlmostEqual(padded['A_proj'] - projection['A_proj'], 3 * 4 * 380 / expected_total)
        self.assertEqual(probe.area_projection({'AND2_X1': 2}, self.widths, self.manifest, 0)['A_proj'], 1.0)
        with self.assertRaisesRegex(ValueError, 'unknown cell'):
            probe.area_projection({'$dff': 2}, self.widths, self.manifest, 0)
        padded_lef = probe.prototype_lef(self.manifest, 4)
        scan_width = self.manifest['cells']['SDFF_X1']['width_um'] + 4 * 0.19
        self.assertIn(f'MACRO SDFF_X1\n  CLASS CORE ;\n  ORIGIN 0 0 ;\n  SIZE {scan_width:.6f} BY 1.400000 ;',
                      padded_lef)
        self.assertIn('      LAYER metal2 ;', padded_lef)
        self.assertIn('  OBS\n', padded_lef)

    def test_lef_exposes_every_physical_via_cut(self):
        for pad in (0, 4):
            lef = self.lef if not pad else probe.prototype_lef(self.manifest, pad)
            for master, cell in self.manifest['cells'].items():
                with self.subTest(pad=pad, master=master):
                    expected = Counter(tuple(shape['box_dbu']) for shape in cell['rectangles']
                                       if shape['layer'] == 'via1')
                    self.assertEqual(expected, Counter(box for layer, box in
                                     lef_boxes(lef, master, 'OBS', self.dbu_um) if layer == 'via1'))

        inputs = probe.Inputs(probe.ROOT)
        via_width = int(inputs.rule('VIA1.1'))
        spacing = int(inputs.rule('VIA1.2'))
        # A VIA1_H centered 67.5 nm above the DFF clock cut.
        access = probe.rectangle(950, 1005, via_width // 2, via_width // 2)
        cuts = [box for layer, box in lef_boxes(self.lef, 'DFF_X1', 'OBS', self.dbu_um) if layer == 'via1']
        self.assertIn(tuple(probe.rectangle(950, 870, via_width // 2, via_width // 2)),
                      [box for box in cuts if probe.violates_spacing(access, box, spacing)])

    def floorplan(self, counts, pad_sites):
        sites = probe.placed_sites(counts, self.manifest, self.widths, pad_sites)
        rows, columns = probe.floorplan_rows(sites, counts, self.manifest)
        return sites, rows, columns

    def spacing_report(self, net, layer, box):
        x1, y1, x2, y2 = (float(coord * self.dbu_um) for coord in box)
        return (f'violation type: Metal Spacing\n  srcs: net:{net}\n'
                f'  bbox = ({x1}, {y1}) - ({x2}, {y2}) on Layer {layer}\n')

    def placed_fixture(self, counts, pad_sites=0):
        instances = {}
        rectangles = []
        mapped = {}
        driver_nets = [['', 'clk', 'clock']]
        sites, rows, columns = self.floorplan(counts, pad_sites)
        core_left, core_bottom, _, _ = probe.core_bounds(rows, columns, self.manifest)
        flops_per_row = columns // sites['DFF_X1']
        for index in range(counts['DFF_X1']):
            instance = f'ff{index}'
            row, column = divmod(index, flops_per_row)
            x = core_left + column * sites['DFF_X1'] * 380
            y = core_bottom + (row + row % 2) * 2800
            orient, sign = ('MX', -1) if row % 2 else ('R0', 1)
            instances[instance] = ['DFF_X1', orient, x, y]
            data_bit, output_bit = 3 + 2 * index, 4 + 2 * index
            mapped[instance] = dict(type='DFF_X1', connections={'CLK': [2], 'D': [data_bit], 'Q': [output_bit]},
                                    port_directions={'CLK': 'input', 'D': 'input', 'Q': 'output'})
            driver_nets.extend([[f'inv{index}', 'Y', f'{instance}_D'], [instance, 'Q', f'{instance}_Q']])
            for pin in ('CLK', 'D', 'Q'):
                for layer, (left, bottom, right, top) in lef_boxes(
                        self.lef, 'DFF_X1', f'PIN {pin}', self.dbu_um):
                    low, high = sorted((y + sign * bottom, y + sign * top))
                    net = 'clock' if pin == 'CLK' else f'{instance}_{pin}'
                    rectangles.append([instance, pin, net, layer,
                                       [x + left, low, x + right, high]])
        for index in range(counts['INV_X1']):
            mapped[f'inv{index}'] = dict(type='INV_X1', port_directions={'A': 'input', 'Y': 'output'},
                                        connections={'A': [2], 'Y': [3 + 2 * index]})
        module = dict(cells=mapped, ports={'clk': {'direction': 'input', 'bits': [2]},
                                           'aux': {'direction': 'input', 'bits': [3 + 2 * counts['INV_X1']]}})
        return instances, rectangles, module, sorted(driver_nets)

    def receipt(self, pad_sites=0):
        result = probe.envelope(self.manifest, pad_sites)
        result['benchmarks'] = {}
        for name, (top, rtl, sha) in probe.BENCHMARKS.items():
            counts = {'DFF_X1': 10, 'INV_X1': 50}
            sdc = (probe.ROOT / 'examples/digital' / rtl).with_name(name + '.sdc')
            sites, rows, columns = self.floorplan(counts, pad_sites)
            row_sites = rows * columns
            instances, pins, module, driver_nets = self.placed_fixture(counts, pad_sites)
            placement = dict(row_sites=row_sites, sequential_signal_pins=30, core_area_um2=row_sites * 266 / 1000,
                             sequential_instances=instances, pin_rectangles=pins, driver_nets=driver_nets,
                             row_utilization_pct=100 * sum(sites[cell] * n for cell, n in counts.items()) / row_sites)
            routing = dict(capacity=100, demand=10, usage_pct=10.0, total_overflow=0,
                           max_horizontal_overflow=0, max_vertical_overflow=0)
            result['benchmarks'][name] = dict(
                top=top, rtl=rtl, rtl_sha256=sha, sdc_sha256=probe.digest(sdc.read_bytes()), mapped_counts=counts,
                mapped_sequential=probe.mapped_sequential_connectivity(module),
                congestion=dict(sequential_pin_drc=0, sequential_pin_drc_by_type={},
                                placed_drc_report='', inaccessible_sequential_pins=[],
                                pin_access='completed', placed_drc=0, placement=placement, global_route=routing),
                **probe.area_projection(counts, self.widths, self.manifest, pad_sites))
        result['ks5_trigger'] = probe.ks5_trigger(result['benchmarks'])
        result['sha256'] = probe.digest(probe.canonical(result))
        return result

    def assert_resealed_refusal(self, result, reason):
        del result['sha256']
        result['sha256'] = probe.digest(probe.canonical(result))
        with self.assertRaisesRegex(ValueError, reason):
            probe.verify_receipt(result, self.manifest)

    def test_seal_and_recomputed_decision(self):
        result = self.receipt()
        with TemporaryDirectory() as tmp:
            directory = probe.open_directory(Path(tmp))
            try:
                probe.publish(directory, {probe.RECEIPT: probe.canonical(result)})
            finally:
                os.close(directory)
            path = Path(tmp) / probe.RECEIPT
            probe.verify_receipt(probe.read_canonical(path), self.manifest)
        result['ks5_trigger'] = not result['ks5_trigger']
        with self.assertRaisesRegex(ValueError, 'seal mismatch'):
            probe.verify_receipt(result, self.manifest)
        self.assert_resealed_refusal(result, 'complexity-gate decision')


    def test_resealed_impossible_placement_and_routing(self):
        controls = [
            ('placement', None, 'incomplete congestion'),
            ('placement', {'row_utilization_pct': 12}, 'whole-row floorplan'),
            ('placement', {'row_sites': 0}, 'whole-row floorplan'),
            ('placement', {'core_area_um2': 0}, 'whole-row floorplan'),
            ('global_route', {'capacity': -1}, 'invalid global routing'),
            ('global_route', {'usage_pct': 50.0}, 'inconsistent global routing'),
            ('global_route', {'max_vertical_overflow': 5}, 'inconsistent global routing'),
            ('global_route', {'total_overflow': 4}, 'inconsistent global routing'),
        ]
        for key, edits, reason in controls:
            with self.subTest(key=key, edits=edits):
                result = self.receipt()
                row = result['benchmarks']['fracn']['congestion']
                if edits is None:
                    del row[key]
                else:
                    row[key].update(edits)
                self.assert_resealed_refusal(result, reason)

    def test_incomplete_placed_terminal_is_rejected_before_marker_attribution(self):
        counts = {'DFF_X1': 2, 'INV_X1': 3}
        instances, pins, module, drivers = self.placed_fixture(counts)
        sequential = probe.mapped_sequential_connectivity(module)
        self.assertEqual(sequential['instances']['ff1']['bits'], {'CLK': 2, 'D': 5, 'Q': 6})
        self.assertIn(['inv1', 'Y', 5], sequential['drivers'])
        self.assertIn(['', 'clk', 2], sequential['drivers'])
        module['cells']['ff1']['connections']['Q'] = []
        with self.assertRaisesRegex(ValueError, 'mapped sequential pin inventory'):
            probe.mapped_sequential_connectivity(module)
        cell_rows = [['CELL', name, *values] for name, values in instances.items()]
        cell_rows.extend(['CELL', f'inv{index}', 'INV_X1', 'R0', 5700 + 1520 * index, 11200]
                         for index in range(counts['INV_X1']))
        pin_rows = [['PIN', *pin[:4], *pin[4]] for pin in pins]
        _, _, net, layer, box = next(pin for pin in pins if pin[:2] == ['ff1', 'D'] and pin[3] == 'metal2')
        report = self.spacing_report(net, layer, box)
        sites, rows, columns = self.floorplan(counts, 0)
        bounds = probe.core_bounds(rows, columns, self.manifest)
        header = [['CORE', 2000, *bounds, rows * columns], *cell_rows]
        driver_rows = [['DRIVER', *driver] for driver in drivers]
        driver_rows.extend([['DRIVER', 'inv2', 'Y', 'other_data'], ['DRIVER', '', 'aux', 'aux_net']])
        log = ('Final congestion report\nTotal 100 10 10.00% 0 / 0 / 0\n'
               'P2_PLACED_DRC_COMPLETE\nP2_PIN_ACCESS_COMPLETE\n')
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / 'placed-drc.rpt').write_text(report)

            def measure(rows, outputs=driver_rows):
                (work / 'placed.tsv').write_text(''.join('\t'.join(map(str, row)) + '\n'
                                                        for row in [*header, *outputs, *rows]))
                return probe.congestion(work, log, 0, counts, sequential, self.manifest, self.widths, 0)

            complete = measure(pin_rows)
            self.assertEqual(complete['placement']['sequential_signal_pins'], 6)
            self.assertEqual(complete['placement']['driver_nets'], drivers)
            self.assertEqual(complete['sequential_pin_drc_by_type'], {'Metal Spacing': 1})
            self.assertTrue(probe.ks5_trigger({'fixture': dict(A_proj=0.412162, congestion=complete)}))
            without_q = [row for row in pin_rows if row[1:3] != ['ff1', 'Q']]
            for rows in (without_q, pin_rows[:-1], [*pin_rows, pin_rows[-1]]):
                with self.subTest(rectangles=len(rows)), self.assertRaisesRegex(ValueError, 'pin geometry'):
                    measure(rows)
            split_clock = [[*row[:3], 'data', *row[4:]] if row[1:3] == ['ff1', 'CLK'] else row
                           for row in pin_rows]
            with self.assertRaisesRegex(ValueError, 'Incomplete placed sequential driver evidence at ff1/CLK'):
                measure(split_clock)
            reconnected = [[*row[:3], 'other_data', *row[4:]] if row[1:3] == ['ff1', 'D'] else row
                           for row in pin_rows]
            self.assertRaisesRegex(ValueError, 'mapped bit equivalence at ff1/D', measure, reconnected)
            with self.assertRaisesRegex(ValueError, 'Incomplete placed sequential driver'):
                measure(pin_rows, [row for row in driver_rows if row[1:3] != ['inv1', 'Y']])
            for endpoint in (['inv2', 'Y'], ['', 'aux']):
                with self.subTest(extra_driver=endpoint):
                    extra_driver = [[*row[:3], net] if row[1:3] == endpoint else row for row in driver_rows]
                    with self.assertRaisesRegex(ValueError, f'Multiple placed sequential drivers on net {net}'):
                        measure(pin_rows, extra_driver)

    def test_receipt_allows_driver_net_rename_and_rejects_relabelled_data_pin(self):
        result = self.receipt()
        congestion = result['benchmarks']['sram_ctrl']['congestion']
        placement = congestion['placement']
        pins = placement['pin_rectangles']
        for driver in placement['driver_nets']:
            if driver[:2] == ['inv1', 'Y']:
                driver[2] = 'renamed_data'
        data_pins = [pin for pin in pins if pin[:2] == ['ff1', 'D']]
        for pin in data_pins:
            pin[2] = 'renamed_data'
        _, _, net, layer, box = next(pin for pin in data_pins if pin[3] == 'metal2')
        report = self.spacing_report(net, layer, box)
        congestion['placed_drc_report'] = report

        def reseal():
            congestion.update(probe.sequential_drc(report, 2000, pins, []))
            result['ks5_trigger'] = probe.ks5_trigger(result['benchmarks'])
            del result['sha256']
            result['sha256'] = probe.digest(probe.canonical(result))

        reseal()
        self.assertEqual(congestion['sequential_pin_drc'], 1)
        probe.verify_receipt(result, self.manifest)
        for pin in data_pins:
            pin[2] = 'ff0_D'
        reseal()
        self.assertEqual(congestion['sequential_pin_drc'], 0)
        with self.assertRaisesRegex(ValueError, 'mapped bit equivalence at ff1/D'):
            probe.verify_receipt(result, self.manifest)

    def test_resealed_receipt_rejects_split_clock_and_merged_bits(self):
        for terminal, renamed_net, reason in (
                ('CLK', 'data', 'Incomplete placed sequential driver evidence at ff1/CLK'),
                ('D', 'clock', 'mapped bit equivalence at ff1/D')):
            with self.subTest(terminal=terminal):
                result = self.receipt()
                placement = result['benchmarks']['fracn']['congestion']['placement']
                for pin in placement['pin_rectangles']:
                    if pin[:2] == ['ff1', terminal]:
                        pin[2] = renamed_net
                self.assert_resealed_refusal(result, reason)

    def test_resealed_receipt_rejects_extra_placed_driver(self):
        for endpoint in (['inv10', 'Y'], ['', 'aux']):
            with self.subTest(extra_driver=endpoint):
                result = self.receipt()
                placement = result['benchmarks']['fracn']['congestion']['placement']
                placement['driver_nets'].append([*endpoint, 'ff1_D'])
                self.assert_resealed_refusal(result, 'Multiple placed sequential drivers on net ff1_D')

    def test_resealed_receipt_rejects_overlapping_sequential_footprints_in_one_row(self):
        for pad_sites in (0, 4):
            with self.subTest(pad_sites=pad_sites):
                result = self.receipt(pad_sites)
                probe.verify_receipt(result, self.manifest)
                placement = result['benchmarks']['fracn']['congestion']['placement']
                first, second = (placement['sequential_instances'][name] for name in ('ff0', 'ff1'))
                self.assertEqual(first[3], second[3])
                # With padding, move one site into the empty extension of the first flop.
                shift = -380 if pad_sites else first[2] - second[2]
                second[2] += shift
                for instance, _, _, _, box in placement['pin_rectangles']:
                    if instance == 'ff1':
                        box[0] += shift
                        box[2] += shift
                self.assert_resealed_refusal(result, 'Overlapping sequential footprints')

    def test_resealed_receipt_requires_complete_pin_geometry_and_matching_markers(self):
        for fault in ('terminal', 'rectangle', 'instance', 'drc_counts'):
            with self.subTest(fault=fault):
                result = self.receipt()
                row = result['benchmarks']['fracn']['congestion']
                placement = row['placement']
                if fault == 'terminal':
                    placement['pin_rectangles'] = [pin for pin in placement['pin_rectangles']
                                                   if pin[:2] != ['ff1', 'Q']]
                    placement['sequential_signal_pins'] -= 1
                elif fault == 'rectangle':
                    placement['pin_rectangles'].pop()
                elif fault == 'instance':
                    del placement['sequential_instances']['ff1']
                    placement['pin_rectangles'] = [pin for pin in placement['pin_rectangles'] if pin[0] != 'ff1']
                    placement['sequential_signal_pins'] -= 3
                else:
                    row['placed_drc'] = 1
                self.assert_resealed_refusal(result, 'pin geometry|mapped inventory|pin DRC evidence')

    def check_drawn_faults(self, cases):
        for name, fault, reason in cases:
            with self.subTest(cell=name, reason=reason):
                cell = deepcopy(self.manifest['cells'][name])
                fault(cell['rectangles'])
                with self.assertRaisesRegex(ValueError, reason):
                    probe.check_rectangles(name, cell, probe.Inputs(probe.ROOT), 380, 2800)

    def test_drawn_channel_and_implant_must_match(self):
        def swap_wells(shapes):
            for shape in shapes:
                if shape['layer'] in ('pwell', 'nwell'):
                    shape['layer'] = 'nwell' if shape['layer'] == 'pwell' else 'pwell'

        def shrink_implant(shapes):
            for shape in shapes:
                if shape['layer'] == 'nimplant':
                    shape['box_dbu'][3] -= 5

        self.check_drawn_faults([('NAND2_X1', swap_wells, 'device well'),
                                ('NAND2_X1', shrink_implant, 'implant edge')])

    def test_drawn_metal_width_and_clear_site_at_break(self):
        def narrow_wire(shapes):
            box = next(s['box_dbu'] for s in shapes if s['layer'] == 'metal1' and s['net'] == 'A')
            box[2] = box[0] + 125

        def remove_landing(shapes):
            shapes[:] = [s for s in shapes if s['layer'] != 'metal2']

        def narrow_break(shapes):
            previous, following = sorted(s['box_dbu'] for s in shapes
                                         if s['layer'] == 'active' and s['box_dbu'][3] < 1400)[:2]
            marker = next(s['box_dbu'] for s in shapes if s['layer'] == 'vtg' and s['box_dbu'] == following)
            marker[0] = following[0] = previous[2] + 375

        self.check_drawn_faults([('NAND2_X1', narrow_wire, 'metal1 has an undersized rectangle'),
                                ('NAND2_X1', remove_landing, 'via1 has an open landing'),
                                ('DFF_X1', narrow_break, 'one clear site')])


class ArtifactTest(unittest.TestCase):
    def test_symlink_components_and_occupied_outputs_are_refused(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / 'real'
            real.mkdir()
            symlink = root / 'alias'
            symlink.symlink_to(real, target_is_directory=True)
            with self.assertRaises(OSError):
                probe.open_directory(symlink / 'nested', create=True)
            with self.assertRaisesRegex(ValueError, 'parent traversals'):
                probe.open_directory(real / '..' / 'nested', create=True)
            self.assertFalse((real / 'nested').exists())
            target = real / 'target'
            target.write_bytes(b'old')
            lef = real / 'p2-cells.lef'
            lef.symlink_to(target)
            fd = probe.open_directory(real)
            try:
                with self.assertRaises(FileExistsError):
                    probe.publish(fd, {probe.MANIFEST: b'new', lef.name: b'new'})
                self.assertFalse((real / probe.MANIFEST).exists())
                self.assertEqual(target.read_bytes(), b'old')
                self.assertRaises(OSError, probe.read_canonical, lef)
                fifo = real / 'fifo'
                os.mkfifo(fifo)
                self.assertRaisesRegex(ValueError, 'regular file', probe.read_canonical, fifo)
                probe.publish(fd, {probe.MANIFEST: b'{}\n'})
                with self.assertRaises(FileExistsError):
                    probe.publish(fd, {probe.MANIFEST: b'new'})
                self.assertEqual(probe.read_canonical(real / probe.MANIFEST), {})
            finally:
                os.close(fd)

    def test_interrupted_publication_rolls_back_both_links(self):
        link = os.link

        def interrupt_after_link(source, destination, **kwargs):
            link(source, destination, **kwargs)
            if destination == probe.RECEIPT:
                raise KeyboardInterrupt

        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            fd = probe.open_directory(path)
            try:
                with patch.object(probe.os, 'link', interrupt_after_link), self.assertRaises(KeyboardInterrupt):
                    probe.publish(fd, {probe.MANIFEST: b'geometry', probe.RECEIPT: b'receipt'})
                self.assertEqual(list(path.iterdir()), [])
            finally:
                os.close(fd)

    def test_duplicate_keys_and_nonfinite_constants_in_all_json_objects(self):
        for content in (b'{"nested":{"a":1,"a":2}}', b'{"value":NaN}', b'{"value":Infinity}',
                        b'{"nested":[-1e999]}'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                probe.json_object(content)


class CongestionDecisionTest(unittest.TestCase):
    def test_openroad_restarts_only_after_exhausted_legalization(self):
        exhausted = (1, '[ERROR DPL-0036] Detailed placement failed.\nError: route.tcl, 17 DPL-0036\n')
        complete = (0, 'P2_PLACED_DRC_COMPLETE\nP2_PIN_ACCESS_COMPLETE\n')
        other = (1, exhausted[1] + 'Error: route.tcl, 22 DRT-0001\n')
        for attempts in ((exhausted, complete), (exhausted,) * 3, (other,), ((-9, exhausted[1]),)):
            with self.subTest(attempts=attempts), TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'route.tcl').write_text('floorplan and routing settings')
                (root / 'synth.v').write_text('mapped netlist')
                outcomes = iter(attempts)
                visited = []

                def tool(command, work, log_name, env):
                    self.assertEqual((work / 'route.tcl').read_text(), 'floorplan and routing settings')
                    self.assertEqual((work / 'synth.v').read_text(), 'mapped netlist')
                    self.assertFalse((work / 'placed.tsv').exists())
                    (work / 'placed.tsv').write_text('native report')
                    visited.append(work)
                    return next(outcomes)

                with patch.object(probe, 'run_tool', tool):
                    work, code, log = probe.run_openroad('openroad', root, {})
                self.assertEqual(visited, [root, *(root / f'retry-{i}' for i in range(1, len(attempts)))])
                self.assertEqual((work, code, log), (visited[-1], *attempts[-1]))

    def test_failed_openroad_cannot_publish_partial_pin_evidence(self):
        log = ('Final congestion report\nTotal 100 10 10.00% 0 / 0 / 0\n'
               'P2_PLACED_DRC_COMPLETE\nNo access point for ff/D\n')
        with TemporaryDirectory() as tmp, patch.object(probe, 'read_placement') as read_placement:
            for status in (-9, 137, 1):
                with self.subTest(status=status), self.assertRaisesRegex(ValueError, f'status {status}'):
                    probe.congestion(Path(tmp), log, status, {}, {}, {}, {}, 0)
            read_placement.assert_not_called()

    def test_successful_sequential_pin_failure_is_still_counted(self):
        log = ('Final congestion report\nTotal 100 10 10.00% 0 / 0 / 0\n'
               'P2_PLACED_DRC_COMPLETE\nNo access point for ff/D\nP2_PIN_ACCESS_COMPLETE\n')
        pins = [('ff', 'D', 'data', 'metal1', (10, 10, 20, 20))]
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / 'placed-drc.rpt').write_text('')
            placement = {'sequential_instances': {}, 'pin_rectangles': pins}
            with patch.object(probe, 'read_placement', return_value=(placement, 1000)):
                result = probe.congestion(work, log, 0, {}, {}, {}, {}, 0)
        self.assertEqual(result['sequential_pin_drc_by_type'], {'no_access': 1})
        self.assertTrue(probe.ks5_trigger({'frozen': dict(A_proj=0.49, congestion=result)}))

    def test_strict_area_boundary_and_negative_control(self):
        row = dict(A_proj=0.50, congestion={'sequential_pin_drc': 0})
        self.assertFalse(probe.ks5_trigger({'nominal': row}))
        plant = dict(A_proj=0.53, congestion={'sequential_pin_drc': 0})
        self.assertTrue(probe.ks5_trigger({'planted': plant, 'nominal': row}))
        plant['A_proj'] = 0.49
        plant['congestion']['sequential_pin_drc'] = 1
        self.assertTrue(probe.ks5_trigger({'planted': plant}))
        plant['A_proj'] = float('nan')
        with self.assertRaisesRegex(ValueError, 'Invalid area'):
            probe.ks5_trigger({'planted': plant})

    def test_drc_marker_must_touch_the_matching_sequential_pin(self):
        report = ('violation type: Metal Spacing\n  srcs: net:clk net:data\n'
                  '  bbox = ( 1.000, 2.000 ) - ( 1.050, 2.050 ) on Layer via1\n')
        pins = [('ff', 'CLK', 'clk', 'metal1', (990, 1990, 1000, 2000)),
                ('ff', 'D', 'data', 'metal3', (1000, 2000, 1100, 2100))]
        distant = report.replace('1.000, 2.000', '1.030, 2.030')
        other_net = report.replace('net:clk', 'net:reset')
        self.assertEqual(probe.pin_markers(report + distant + other_net, 1000, pins),
                         (3, {'Metal Spacing': 1}))
        self.assertRaisesRegex(ValueError, 'no location', probe.pin_markers, 'violation type: Short\n', 1000, pins)
