# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Scanline, field reference, SPEF parity, and scale controls."""

from ast import literal_eval
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from dataclasses import replace
from functools import cached_property
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from random import Random
import tempfile
from threading import Barrier
from time import process_time
from timeit import Timer
import unittest
from unittest.mock import patch

from checks.digital.routed_spef.reader import read_spef
from generators.digital.rcx import geometry, routed, spef, wire
from generators.digital.rcx.allocation import closest
from generators.pex.solve_layout import calculate
from tools import stage0_spef_p3_probe as probe


def staircase_boxes(bands):
    return [(0, y, y + 10, y + 10) for y in range(0, 10 * bands, 10)]


def staircase_ring(bands):
    corners = (point for _, y0, x1, y1 in staircase_boxes(bands) for point in ((x1, y0), (x1, y1)))
    return [(0, 0), *corners, (0, 10 * bands)]


def transverse_staircase(bands, db):
    overlapping = [db.Box(0, 0, 400 + 5 * (bands - i), 300 + 5 * i) for i in range(bands)]
    return tuple((1, box, 0, False) for box in probe.region_rectangles(db.Region(overlapping).merged()))


def placed_access_fixture(count, db, *, foreign=False):
    tech = json.loads((probe.ROOT / 'tech/layers.json').read_text())
    m1 = next(layer for layer in tech['layers'] if layer['name'] == 'metal1')
    layout = db.Layout()
    layout.dbu = 0.0005
    top, cell = layout.create_cell('placed'), layout.create_cell('cell')
    drawing, marker, label = (layout.layer(m1['gds_layer'], m1['purposes'][purpose])
                              for purpose in ('drawing', 'pin', 'label'))
    pins = {'a': db.Box(0, 0, 100, 100), 'b': db.Box(300, 0, 400, 100)}
    for pin, box in pins.items():
        cell.shapes(drawing).insert(box)
        cell.shapes(marker).insert(box)
        cell.shapes(label).insert(db.Text(pin, db.Trans(box.center().x, box.center().y)))

    route = geometry.Route(top.name, 2000, {}, {})
    regions = {}
    for i in range(count):
        x = i * 1400
        orient, origin = ('MY', x + 400) if i % 2 else ('R0', x)
        instance, name = f'u{i}', f'n{i}'
        transform = geometry.cell_transform(db, orient, origin, 0)
        route.instances[instance] = cell.name, orient, origin, 0
        top.insert(db.CellInstArray(cell.cell_index(), transform))
        right = 1420 if foreign and i == 0 else x + 330
        records = [('metal1', x + 70, 20, right, 80)]
        route.nets[name] = geometry.Net('signal', {
            f'{instance}/{pin}': ('I', [('metal1', *probe.box_coordinates(box.transformed(transform)))])
            for pin, box in pins.items()
        }, records)
        regions[name] = geometry.mask_regions(records, db)
    return (layout, top, {cell.name: cell}, {'metal1': m1}, route), regions


def comb_contact_fixture(fingers, db):
    pitch, width = 1400, 280
    records = [('metal2', 0, 0, pitch * fingers, width)]
    pins = {}
    for i in range(fingers):
        x = i * pitch + 300
        records.append(('metal2', x, width, x + width, 1120))
        pins[f'p{i}'] = ('I', [('metal2', x + 40, 500, x + 200, 700)])
    route = geometry.Route('comb', 2000, {}, {'comb': geometry.Net('signal', pins, records)})
    return route, {'comb': geometry.mask_regions(records, db)}


class CountedEntries(tuple):
    reads = 0

    def __iter__(self):
        for entry in super().__iter__():
            self.reads += 1
            yield entry

    def __getitem__(self, index):
        self.reads += 1
        return super().__getitem__(index)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.corner = probe.corner_for('typ')

    @cached_property
    def db(self):
        import klayout.db as db
        return db

    @cached_property
    def tech(self):
        return probe.extract.technology()

    def route_regions(self, route):
        return {name: masks for name, masks, _ in geometry.route_regions(route, self.tech, self.db)}

    @contextmanager
    def count_interactions(self):
        calls = 0
        interacting = self.db.Region.interacting

        def counted(region, other):
            nonlocal calls
            calls += 1
            return interacting(region, other)

        with patch.object(self.db.Region, 'interacting', counted):
            yield lambda: calls

    def assert_contacts(self, route, contacts):
        self.assertEqual(contacts.keys(), route.nets.keys())
        for name, pins in contacts.items():
            for terminal, (_, [record]) in route.nets[name].pins.items():
                layer, *box = record
                self.assertEqual(pins[terminal], [(layer, self.db.Polygon(self.db.Box(*box)))])

    def assert_scaling(self, work, count, limit, *, strict=False):
        small, large = work(count), work(4 * count)
        self.assertGreater(large, small)
        compare = self.assertLess if strict else self.assertLessEqual
        compare(large / small, limit, (small, large))

    def published_fixture(self):
        out = self.work() / 'probe'
        self.assertEqual(probe.main(['extract', '--cells', '1', '--out', str(out)]), 0)
        self.assertEqual(probe.main(['verify', '--out', str(out)]), 0)
        return out, out / 'extraction.json'

    def encoded(self, design, *, corner=None, **options):
        network, receipt = probe.compute(design, self.corner if corner is None else corner, **options)
        return spef.serialize(network, design.inventory), receipt

    def work(self):
        root = probe.ROOT / 'build'
        root.mkdir(exist_ok=True)
        return Path(self.enterContext(tempfile.TemporaryDirectory(prefix='p3-test-', dir=root)))

    def exact(self, design):
        dbu = 1000 / design.units
        request = dict(
            substrate='VSS', order=[f'metal{n}' for n in range(1, 11)], audit_area=True,
            shapes=[dict(net=s.net, layer=f'metal{s.layer}', rect=[v * dbu for v in s.box])
                    for s in design.segments])
        native = {
            name: dict(points={str(n): (p.x, p.y, p.layer) for n, p in net.nodes.items()},
                       anchors=[(n, (p.x, p.y, p.layer)) for n, p in net.nodes.items()],
                       landings=net.landings, resistors=[(r.a, r.b, r.ohms) for r in net.resistors])
            for name, net in design.nets.items()
        }
        field = calculate(request, jobs=1)
        nets, mutual, _ = wire.assemble(design.inventory, native, request, field, self.corner, dbu)
        reference = spef.Network(spef.SCHEMA, design.inventory.top, design.units,
                                 spef.Provenance('extracted', routed.EXTRACTOR, 'typ', design.route_sha),
                                 nets, mutual)
        return read_spef(spef.serialize(reference, design.inventory))

    def test_exact_field_and_corner_control(self):
        design = probe.synthetic(1, self.corner)
        exact = self.exact(design)
        network, _ = probe.compute(design, self.corner)
        observed = spef.serialize(network, design.inventory)
        report = probe.compare_spef(read_spef(observed), exact)
        self.assertTrue(report['accepted'], report)
        self.assertTrue(report['identity_match'], report)

        relabeled = replace(network, provenance=replace(network.provenance, corner='high'))
        relabeled_report = probe.compare_spef(read_spef(spef.serialize(relabeled, design.inventory)), exact)
        self.assertFalse(relabeled_report['accepted'], relabeled_report)
        self.assertFalse(relabeled_report['identity_match'], relabeled_report)
        self.assertEqual(relabeled_report['max_relative_error_pct'], report['max_relative_error_pct'])

        corners = []
        for selector in ('low', 'high'):
            corner = probe.corner_for(selector)
            encoded, _ = self.encoded(probe.synthetic(1, corner), corner=corner)
            corners.append(read_spef(encoded))
        report = probe.compare_spef(*corners)
        self.assertFalse(report['accepted'])
        self.assertGreater(report['max_relative_error_pct']['resistance_edge_sum_ohm'], 2)

        # Remove a genuine net and its pin records from the independent parse.
        dropped = next(iter(exact.wires))
        observed = read_spef(observed)
        removed = observed.wires.pop(dropped)
        observed.mutual = {pair: value for pair, value in observed.mutual.items()
                           if removed.nodes.isdisjoint(pair)}
        report = probe.compare_spef(observed, exact)
        self.assertFalse(report['accepted'])
        self.assertEqual(report['missing_nets'], [dropped])
        self.assertEqual(len(report['missing_pins']), 2)

    def test_parallel_m2_outside_local_window_matches_exact(self):
        for gap_nm in (3010, 3500):
            with self.subTest(gap_nm=gap_nm):
                design = probe.synthetic(1, self.corner)
                units = design.units
                width = round(self.tech['layers']['metal2']['min_width_nm'] * units / 1000)
                gap = round(gap_nm * units / 1000)
                design.segments = [replace(s, layer=2, box=(0, y, 4 * units, y + width))
                                   for s, y in zip(design.segments, (0, width + gap))]
                names = [s.net for s in design.segments]
                design.inventory = spef.Inventory(design.inventory.top, {n: design.inventory.nets[n] for n in names})
                design.nets = {n: replace(design.nets[n], nodes={
                    node: replace(point, y=segment.box[1] + width // 2, layer='metal2')
                    for node, point in design.nets[n].nodes.items()
                }) for n, segment in zip(names, design.segments)}
                exact = self.exact(design)
                observed, receipt = self.encoded(design)
                self.assertTrue(exact.mutual)
                self.assertTrue(receipt['accepted'], receipt)
                report = probe.compare_spef(read_spef(observed), exact)
                self.assertTrue(report['accepted'], report)

    def test_wide_banded_end_faces_match_exact_after_transposition(self):
        db = self.db
        for transpose in (False, True):
            with self.subTest(transpose=transpose):
                design = probe.synthetic(1, self.corner)
                names = tuple(design.nets)[:2]
                design.inventory = spef.Inventory(design.inventory.top, {n: design.inventory.nets[n] for n in names})
                design.segments = []

                def orient(x, y):
                    x = round(x * design.units / 1000)
                    y = round(y * design.units / 1000)
                    return (y, x) if transpose else (x, y)

                nets = {}
                for i, name in enumerate(names):
                    start = i * 35_140
                    records = []
                    widths = (32_140, 32_000, 32_140, 32_000)
                    # The narrow bands face each other across the 140 nm gap.
                    # The M1 pair window misses the far band behind each face.
                    for band, width in enumerate(reversed(widths) if i else widths):
                        y = start + band * 8_750
                        box = (*orient(0, y), *orient(width, y + 8_750))
                        records.append(('metal1', *box))
                    region = geometry.mask_regions(records, db)['metal1']
                    design.segments.extend(probe.conductor_segments(name, 1, region, {}))
                    nodes = {index: spef.Point(*orient(x, start + 17_500), 'metal1')
                             for index, x in enumerate((0, 32_000), 1)}
                    nets[name] = replace(design.nets[name], nodes=nodes)
                design.nets = nets
                design.boundaries = probe.exposed_boundaries(design.segments)
                exact = self.exact(design)
                network, receipt = probe.compute(design, self.corner)
                observed = read_spef(spef.serialize(network, design.inventory))
                comparison = probe.compare_spef(observed, exact)
                self.assertFalse(exact.mutual)
                self.assertFalse(observed.mutual)
                self.assertLess(comparison['max_relative_error_pct']['ground_F'], 0.01)
                self.assertTrue(comparison['accepted'], comparison)
                self.assertEqual(receipt['accepted'], comparison['accepted'], receipt)
                out = self.work() / 'banded'
                probe.publish(out, design, network, receipt)
                self.assertTrue((out / 'routed.spef').is_file())
                probe.verify(out)

    def test_periodic_bands_keep_field_work_and_cache_keys_local(self):
        db = self.db

        def work(bands):
            records = [('metal1', 0, 8000 * i, 280 + 280 * (i % 2), 8000 * (i + 1))
                       for i in range(bands)]
            route = geometry.Route('bands', 2000, {}, {'wire': geometry.Net('signal', {}, records)})
            [(_, masks, _)] = geometry.route_regions(route, self.tech, db)
            segments = list(probe.conductor_segments('wire', 1, masks['metal1'], masks))
            self.assertEqual([s.box for s in segments], [r[1:] for r in records])
            design = probe.Design(segments, None, {}, route.units, '', {}, probe.exposed_boundaries(segments))
            query_entries = 0
            original_query = probe.BoxIndex.query

            def counted_query(index, box):
                nonlocal query_entries
                for number in original_query(index, box):
                    query_entries += 1
                    yield number

            with (patch.object(probe.BoxIndex, 'query', counted_query),
                  patch.object(probe, 'blake2b', wraps=probe.blake2b) as digest):
                rows, _ = probe.scan_field(design, 1, 128, 'typ')
            self.assertEqual([(i, [target for target, _ in terms]) for i, terms in rows],
                             [(i, [probe.SUBSTRATE]) for i in range(bands)])
            payloads = [call.args[0] for call in digest.call_args_list]
            sizes = [len(literal_eval(payload.decode('ascii'))[1][-2]) for payload in payloads]
            self.assertLessEqual(max(sizes), 9)
            return query_entries, sum(sizes), sum(map(len, payloads))

        small, large = work(64), work(256)
        for before, after in zip(small, large):
            self.assertGreater(after, before)
            self.assertLessEqual(after / before, 5, (small, large))

    def test_cross_section_includes_runs_touching_either_window_limit(self):
        for sign in (-1, 1):
            with self.subTest(sign=sign):
                def oriented(x0, y0, x1, y1):
                    return (x0, y0, x1, y1) if sign > 0 else (x0, -y1, x1, -y0)

                owner = probe.Segment('owner', 1, oriented(0, 0, 200, 40))
                near = probe.Segment('neighbor', 1, oriented(0, 50, 100, 60))
                far = probe.Segment('neighbor', 1, oriented(0, 60, 200, 90))
                segments = [owner, near, far]
                boundaries = probe.exposed_boundaries(segments)
                indexes = probe.cross_section_indexes(segments, {('neighbor', 1)}, boundaries)
                face = next(side for side in probe.segment_sides(owner, boundaries)
                            if side[0] == 0 and side[4] == sign)
                cuts = probe.window_extensions(indexes, owner, 10, [face])
                _, across, lo, hi, _, length = face
                y = owner.box[1]
                entries = [(s.layer, probe.relative_box(s.box, 0, y), i, False)
                           for i, s in enumerate((owner, near))]
                sections = probe.edge_sections(entries, 1, 0, across - y, sign, [(lo, hi, length)], cuts[0])
                self.assertEqual([(lo, hi, [(b - a, index) for a, b, index, net in runs if net == 1])
                                  for lo, hi, _, runs, _, _ in sections],
                                 [(0, 100, [(40, 1)]), (100, 200, [])])

    def test_occupancy_key_includes_corner(self):
        design = probe.synthetic(1, self.corner)
        keys = {}
        for selector in ('low', 'typ', 'high'):
            with patch.object(probe, 'blake2b', wraps=probe.blake2b) as digest:
                probe.compute(design, probe.corner_for(selector))
            keys[selector] = {call.args[0] for call in digest.call_args_list}
            self.assertTrue(keys[selector])
        self.assertTrue(keys['low'].isdisjoint(keys['typ'] | keys['high']))
        self.assertTrue(keys['typ'].isdisjoint(keys['high']))

    def test_stripe_owner_and_hash_parity(self):
        design = probe.synthetic(16, self.corner, long_crossings=True)
        ymin = min(s.box[1] for s in design.segments)
        ymax = max(s.box[3] for s in design.segments)
        limits = [ymin + (ymax - ymin) * k / 4 for k in (1, 2, 3)]
        self.assertTrue(any(sum(s.box[1] < limit < s.box[3] for limit in limits) >= 1
                            for s in design.segments))
        self.assertEqual({s.layer for s in probe.synthetic(9, self.corner, stack=True).segments},
                         set(range(1, 11)))
        serial, single = self.encoded(design, stripes=1)
        parallel, four = self.encoded(design, stripes=4, hash_bits=64)
        self.assertTrue(single['accepted'])
        self.assertTrue(four['accepted'])
        self.assertEqual(sha256(serial.encode()).hexdigest(), sha256(parallel.encode()).hexdigest())
        self.assertEqual(single['net_totals'], four['net_totals'])
        self.assertEqual(single['segment_count'], len(design.segments))

    def test_unshielded_far_field_fails_closed(self):
        design = probe.synthetic(1, self.corner)
        name = design.segments[0].net
        # Plant one exposed upper-metal wire, without a lower or upper shield.
        width = round(self.tech['layers']['metal10']['min_width_nm'] * design.units / 1000)
        affected = replace(design.segments[0], layer=10, box=(0, 0, 4 * design.units, width))
        design.segments = [affected]
        design.inventory = spef.Inventory(design.inventory.top, {name: design.inventory.nets[name]})
        net = design.nets[name]
        design.nets = {name: replace(net, nodes={i: replace(p, layer='metal10') for i, p in net.nodes.items()})}
        network, receipt = probe.compute(design, self.corner, trunc_pct=1.0)
        row = receipt['net_totals'][name]
        self.assertGreater(row['grounded_boundary']['ground_upper_F'], row['open_vacuum']['ground_lower_F'])
        self.assertGreater(receipt['u_trunc_pct'], 1.0)
        self.assertFalse(receipt['accepted'])
        out = self.work() / 'reject'
        probe.publish(out, design, network, receipt)
        self.assertFalse((out / 'routed.spef').exists())
        self.assertEqual(json.loads((out / 'extraction.json').read_text())['u_trunc_pct'], row['u_trunc_pct'])
        self.assertRaisesRegex(ValueError, 'rejected', probe.verify, out)

    def test_nominal_outside_boundary_solutions_fails_closed(self):
        design = probe.synthetic(1, self.corner)
        _, baseline = self.encoded(design)
        self.assertTrue(baseline['accepted'])
        stencil = probe.stencil

        def excessive_nominal(*args):
            return tuple((target, (nominal * 2, opened, grounded))
                         for target, (nominal, opened, grounded) in stencil(*args))

        with patch.object(probe, 'stencil', side_effect=excessive_nominal):
            network, report = probe.compute(design, self.corner)
        self.assertFalse(report['accepted'])
        self.assertEqual(set(report['bracket_violations']), set(design.nets))
        self.assertEqual(report['mesh_tol'], 0.015)
        self.assertLess(report['u_trunc_pct'], report['u_trunc_limit_pct'])
        for name, row in report['net_totals'].items():
            for boundary in ('open_vacuum', 'grounded_boundary'):
                self.assertEqual(row[boundary], baseline['net_totals'][name][boundary])
        out = self.work() / 'outside-bracket'
        probe.publish(out, design, network, report)
        self.assertFalse((out / 'routed.spef').exists())

    def test_swapped_boundary_endpoints_fail_extraction_and_verify(self):
        design = probe.synthetic(1, self.corner)
        cap = 1e-16
        low, high = cap * 0.995, cap * 1.005
        rows = [(number, ((probe.SUBSTRATE, (cap, low, high)),))
                for number in range(len(design.segments))]
        rows[0] = (0, (*rows[0][1], (1, (cap, high, low))))
        with patch.object(probe, 'scan_field', return_value=(rows, 0)):
            network, report = probe.compute(design, self.corner)
        out = self.work() / 'reference'
        probe.publish(out, design, network, report)
        probe.verify(out)
        path = out / 'extraction.json'
        reference = path.read_text()

        # Both swapped endpoints lie within mesh tolerance of nominal.
        for ground, opened, grounded in ((True, 'ground_lower_F', 'ground_upper_F'),
                                         (False, 'mutual_upper_F', 'mutual_lower_F')):
            with self.subTest(capacitance='ground' if ground else 'mutual'):
                swapped = [(number, tuple(
                    (target, (nominal, closed, start) if (target == probe.SUBSTRATE) == ground
                     else (nominal, start, closed))
                    for target, (nominal, start, closed) in terms)) for number, terms in rows]
                with patch.object(probe, 'scan_field', return_value=(swapped, 0)):
                    rejected_network, rejected = probe.compute(design, self.corner)
                self.assertFalse(rejected['accepted'])
                self.assertIn(design.segments[0].net, rejected['bracket_violations'])
                self.assertEqual(rejected['u_trunc_pct'], report['u_trunc_pct'])
                rejected_out = out.parent / opened
                probe.publish(rejected_out, design, rejected_network, rejected)
                self.assertFalse((rejected_out / 'routed.spef').exists())

                receipt = json.loads(reference)
                row = receipt['net_totals'][design.segments[0].net]
                a, b = row['open_vacuum'], row['grounded_boundary']
                a[opened], b[grounded] = b[grounded], a[opened]
                path.write_text(json.dumps(receipt))
                self.assertRaisesRegex(ValueError, 'totals or truncation', probe.verify, out)

    def test_tc1_preserves_capacitance_and_nominal_bytes(self):
        design = probe.synthetic(1, self.corner)
        nominal, baseline = self.encoded(design)
        cold, _ = self.encoded(design, temp_c=27.0, tc1=0.0039)
        hot_text, hot = self.encoded(design, temp_c=125.0, tc1=0.0039)
        self.assertEqual(cold, nominal)
        nominal_file, hot_file = map(read_spef, (nominal, hot_text))
        self.assertEqual(nominal_file.mutual, hot_file.mutual)
        for name in nominal_file.wires:
            self.assertEqual(nominal_file.wires[name].ground, hot_file.wires[name].ground)
        self.assertEqual(hot['temperature_factor'], 1 + 0.0039 * 98.0)
        for name, before in baseline['net_totals'].items():
            after = hot['net_totals'][name]
            self.assertEqual(before['ground_F'], after['ground_F'])
            self.assertEqual(before['incident_mutual_F'], after['incident_mutual_F'])
            self.assertEqual(after['resistance_edge_sum_ohm'],
                             before['resistance_edge_sum_ohm'] * (1 + 0.0039 * 98.0))
        with self.assertRaises(ValueError):
            probe.temperature_factor(-100, 1)

    def test_benchmark_above_ten_thousand_segments(self):
        out = self.work() / 'benchmark'
        self.assertEqual(probe.main(['benchmark', '--cells', '3340', '--out', str(out)]), 0)
        report = json.loads((out / 'benchmark.json').read_text())
        run, = report['runs']
        self.assertGreater(run['segment_count'], 10_000)
        self.assertGreater(run['cache_hit_pct'], 95)
        self.assertGreater(run['peak_rss_mb'], 0)
        self.assertGreater(run['wall_seconds'], 0)
        self.assertFalse(report['ks6_trigger'])

    def test_section_admission_does_not_inherit_the_exact_cap(self):
        model = probe.UncappedCoefficients(reuse_native_store=False)
        _, _, env = model.environment('metal1')
        model.collect()
        for width in range(70, 5071):
            model._value(env, [width], None)
        self.assertEqual(len(model.requests), 5001)
        model._check_limit()
        exact = probe.Coefficients()
        exact.requests.update(model.requests)
        self.assertRaisesRegex(ValueError, '5001 distinct cross sections', exact._check_limit)
        model.environment.cache_clear()

    def test_receipt_uses_emitted_parallel_resistance(self):
        design = probe.synthetic(1, self.corner)
        name = design.segments[0].net
        net = design.nets[name]
        edge, = net.resistors
        design.anchors[name] = [(n, (p.x, p.y, p.layer)) for n, p in net.nodes.items()]
        design.nets[name] = replace(net, resistors=(edge, edge))
        network, receipt = probe.compute(design, self.corner)
        self.assertEqual(receipt['net_totals'][name]['resistance_edge_sum_ohm'], edge.ohms / 2)
        out = self.work() / 'parallel'
        probe.publish(out, design, network, receipt)
        probe.verify(out)

    def test_native_anchor_index_matches_linear_lookup(self):
        design = probe.synthetic(1, self.corner)
        name = design.segments[0].net
        design.units = 800  # Exercise the native nm conversion, including half-DBU centers.
        design.segments[:3] = [probe.Segment(name, layer, box) for layer, box in (
            (1, (-20, -1, 20, 1)), (3, (-20, -1, 20, 1)), (1, (201, -2, 220, 2)))]
        anchors = [(7, (-10, 0, 'metal1')), (5, (10, 0, 'metal1')),
                   (3, (10, 0, 'metal1')), (2, (0, 0, 'metal2'))]
        # A reduced node can have anchors at distinct coordinates on one layer.
        anchors += [(40 + abs(i), (20 * i, 18, 'metal1')) for i in range(-32, 33)]
        design.anchors[name] = anchors
        selected = probe.CapacitanceNodes(design)
        dbu = 1000 / design.units
        expected = [closest(anchors, (f'metal{s.layer}', (s.box[0] + s.box[2]) * dbu / 2,
                                     (s.box[1] + s.box[3]) * dbu / 2), dbu)
                    for s in design.segments]
        self.assertEqual(expected[:2], [3, 2])
        with patch.object(probe.BoxIndex, 'nearest', autospec=True, side_effect=probe.BoxIndex.nearest) as query:
            for _ in range(3):
                self.assertEqual([selected.node(i) for i in range(3)], expected)
        self.assertEqual(query.call_count, 3)

    def test_ground_and_coupling_share_the_segment_anchor_cache(self):
        design = probe.synthetic(1, self.corner)
        name = design.segments[0].net
        design.anchors[name] = [(n, (p.x, p.y, p.layer)) for n, p in design.nets[name].nodes.items()]
        cap = (1e-16,) * 3
        rows = [(0, ((probe.SUBSTRATE, cap), (1, cap), (2, cap)))]
        with (patch.object(probe, 'scan_field', return_value=(rows, 0)),
              patch.object(probe.BoxIndex, 'nearest', autospec=True, side_effect=probe.BoxIndex.nearest) as query):
            network, receipt = probe.compute(design, self.corner)
        self.assertTrue(receipt['accepted'])
        self.assertEqual(len(network.mutual), 2)
        self.assertEqual(query.call_count, 1)

    def test_verify_detects_tampered_spef_and_receipt(self):
        out, receipt_path = self.published_fixture()
        receipt = json.loads(receipt_path.read_text())
        row = next(iter(receipt['net_totals'].values()))
        opened, grounded = row['open_vacuum'], row['grounded_boundary']
        displacement = row['ground_F']
        opened['ground_lower_F'] += displacement
        grounded['ground_upper_F'] += displacement
        receipt_path.write_text(json.dumps(receipt))
        self.assertRaisesRegex(ValueError, 'totals or truncation', probe.verify, out)
        opened['ground_lower_F'] -= displacement
        grounded['ground_upper_F'] -= displacement
        row['ground_F'] *= 2
        receipt_path.write_text(json.dumps(receipt))
        self.assertRaisesRegex(ValueError, 'totals or truncation', probe.verify, out)
        with (out / 'routed.spef').open('a') as stream:
            stream.write('\n')
        self.assertRaisesRegex(ValueError, 'digest', probe.verify, out)
        with redirect_stderr(StringIO()):
            self.assertEqual(probe.main(['extract', '--cells', '1', '--out', str(out)]), 2)

    def test_verify_rejects_negative_or_nonfinite_receipt_resistance(self):
        out, path = self.published_fixture()
        receipt = json.loads(path.read_text())
        key = 'resistance_edge_sum_ohm'
        row = next(row for row in receipt['net_totals'].values() if row[key] > 0)
        for invalid in (-row[key], float('inf'), float('nan')):
            with self.subTest(resistance=invalid):
                row[key] = invalid
                path.write_text(json.dumps(receipt))
                with redirect_stderr(StringIO()) as errors:
                    self.assertEqual(probe.main(['verify', '--out', str(out)]), 2)
                self.assertIn('Invalid SPEF totals', errors.getvalue())
        self.assertEqual(probe.relative_pct(3, -2), 250)

    def test_writers_refuse_existing_and_linked_outputs(self):
        work = self.work()
        empty, full, file = (work / name for name in ('empty', 'full', 'file'))
        empty.mkdir()
        full.mkdir()
        (full / 'sentinel').write_text('kept')
        file.write_text('kept')
        link, dangling = work / 'link', work / 'dangling'
        link.symlink_to(empty, target_is_directory=True)
        dangling.symlink_to(work / 'missing', target_is_directory=True)
        commands = (['extract', '--cells', '1'], ['benchmark', '--cells', '1'],
                    ['compare-exact', '--flow-dir', str(work / 'route')])
        for command in commands:
            for destination in (empty, full, file, link, dangling):
                with self.subTest(command=command[0], destination=destination.name):
                    with redirect_stderr(StringIO()) as errors:
                        self.assertEqual(probe.main([*command, '--out', str(destination)]), 2)
                    self.assertIn('Output already exists', errors.getvalue())
        self.assertEqual(list(empty.iterdir()), [])
        self.assertEqual([p.name for p in full.iterdir()], ['sentinel'])
        self.assertEqual((full / 'sentinel').read_text(), 'kept')
        self.assertEqual(file.read_text(), 'kept')
        self.assertTrue(link.is_symlink())
        self.assertTrue(dangling.is_symlink())
        self.assertFalse(dangling.exists())

    def test_publication_refuses_empty_directory_created_after_validation(self):
        out = self.work() / 'late-directory'
        with self.assertRaises(FileExistsError):
            with probe.staged_output(out) as staged:
                (staged / 'new').touch()
                out.mkdir()
        self.assertEqual(list(out.iterdir()), [])
        self.assertEqual(list(out.parent.iterdir()), [out])

    def test_concurrent_extract_writers_publish_one_complete_result(self):
        out = self.work() / 'shared'
        ready = Barrier(2, timeout=30)
        write = probe.write_json

        def synchronized_write(path, data):
            write(path, data)
            ready.wait()

        def run(corner):
            return probe.main(['extract', '--cells', '1', '--rc-corner', corner, '--out', str(out)])

        with patch.object(probe, 'write_json', side_effect=synchronized_write), redirect_stderr(StringIO()):
            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses = dict(zip(('low', 'high'), pool.map(run, ('low', 'high'))))
        self.assertEqual(sorted(statuses.values()), [0, 2])
        receipt = probe.verify(out)
        self.assertEqual(statuses[receipt['rc_corner']], 0)
        self.assertEqual({p.name for p in out.iterdir()}, {'routed.spef', 'extraction.json'})
        self.assertEqual(list(out.parent.iterdir()), [out])

    def test_long_wire_crossing_work_scales_with_track_count(self):
        model = probe.UncappedCoefficients(reuse_native_store=False)
        self.addCleanup(model.environment.cache_clear)
        self.addCleanup(model.isolated.cache_clear)
        model.collect()

        def work(tracks):
            width, length = 70, 200 * tracks
            entries = CountedEntries([(2, (0, 0, length, width), 0, False)] + [
                (1, (i * 200 + 50, -100, i * 200 + 120, 200), i + 1, False)
                for i in range(tracks)
            ])
            segment = probe.Segment('upper', 2, entries[0][1])
            sides = tuple(probe.segment_sides(segment, None))
            with patch.object(model, 'bracket', return_value=((0.0,) * 4,) * 2):
                terms = probe.stencil(model, 2, length, width, sides, entries, 1)
            self.assertEqual(len(terms), tracks + 1)
            return entries.reads

        self.assert_scaling(work, 64, 5.5)

    def test_same_net_notch_is_bounded_but_distinct_net_notch_fails_closed(self):
        design, name = probe.synthetic(1, self.corner), 'n00000000_0'
        design.segments = [probe.Segment(name, 2, (0, y, 2000, y + 140)) for y in (0, 210)]
        network, receipt = probe.compute(design, self.corner)
        row = receipt['net_totals'][name]
        self.assertEqual((receipt['accepted'], network.mutual, row['incident_mutual_F']), (True, (), 0))
        opened, grounded = row['open_vacuum']['ground_lower_F'], row['grounded_boundary']['ground_upper_F']
        self.assertTrue(0 < opened <= row['ground_F'] <= grounded)
        design.segments[1] = replace(design.segments[1], net='n00000000_1')
        self.assertRaisesRegex(ValueError, 'metal2: spacing below minimum', probe.compute, design, self.corner)

    def test_normalized_comb_edge_work_scales_with_fingers(self):
        model = probe.UncappedCoefficients(reuse_native_store=False)
        self.addCleanup(model.environment.cache_clear)

        def work(fingers):
            pitch, width, length = 200, 70, 200 * fingers
            spine = probe.Segment('comb', 1, (0, 0, length, width))
            segments = [spine] + [
                probe.Segment(spine.net, 1, (i * pitch + 80, width, i * pitch + 150, 3 * width))
                for i in range(fingers)]
            entries = CountedEntries((s.layer, s.box, 0, s.via) for s in segments)
            sides = tuple(probe.segment_sides(spine, probe.exposed_boundaries(segments)))
            self.assertEqual(sum(axis == 0 and sign > 0 for axis, _, _, _, sign, _ in sides), fingers + 1)
            with (patch.object(model, 'isolated', return_value={'plate': (0.0, 0.0), 'edge': (2.0, 0.0)})
                  as isolated, patch.object(model, 'bracket', return_value=((0.0,) * 4,) * 2)):
                probe.stencil(model, 1, length, width, sides, entries, 1)
            # The continuous bottom edge sees each gap and finger. The top
            # edge sees each gap except the last, which is shorter than the width.
            self.assertEqual(isolated.call_count, 3 * fingers + 1)
            return entries.reads

        self.assert_scaling(work, 64, 4.1)

    def test_transverse_staircase_updates_scale_and_keep_exact_widths(self):
        db = self.db
        def work(bands):
            entries = CountedEntries(transverse_staircase(bands, db))
            self.assertEqual(len(entries), bands)
            end = 400 + 5 * bands
            with patch.object(probe.TransverseRuns, '_join', wraps=probe.TransverseRuns._join) as joins:
                sections = list(probe.edge_sections(entries, 1, 0, 0, -1, [(0, end, end)], ((), ())))
            self.assertEqual([(lo, hi, runs) for lo, hi, _, runs, _, _ in sections],
                             [(0 if i == 0 else 400 + 5 * i, 400 + 5 * (i + 1),
                               [(0, 300 + 5 * (bands - 1 - i), 0, 0)]) for i in range(bands)])
            self.assertEqual(entries.reads, bands)
            return joins.call_count

        self.assert_scaling(work, 64, 5.5)

    def test_transverse_runs_split_and_refuse_invalid_contacts(self):
        entries = [(1, (0, 0, 30, 10), 0, False), (1, (10, 10, 20, 20), 0, False),
                   (1, (0, 20, 30, 30), 0, False)]

        def sections():
            return [runs for _, _, _, runs, _, _ in
                    probe.edge_sections(entries, 1, 0, 0, -1, [(0, 30, 30)], ((), ()))]

        separated = [(0, 10, 0, 0), (20, 30, 2, 0)]
        self.assertEqual(sections(), [separated, [(0, 30, 0, 0)], separated])
        for box, net in (((10, 10, 20, 20), 1), ((10, 9, 20, 20), 0)):
            with self.subTest(box=box, net=net):
                entries[1] = (1, box, net, False)
                self.assertRaisesRegex(ValueError, 'Touching or overlapping conductors', sections)

    def test_polygon_staircase_edge_work_scales_with_bands(self):
        def work(bands):
            ring = staircase_ring(bands)
            edges, levels = probe.polygon_edges([ring])
            counted = CountedEntries(edges)
            with patch.object(probe, 'polygon_edges', return_value=(counted, levels)):
                rectangles = list(probe.polygon_rectangles([ring]))
            self.assertEqual(rectangles, staircase_boxes(bands))
            return counted.reads

        self.assert_scaling(work, 256, 5)

    def test_polygon_staircase_via_tags_match_klayout(self):
        db = self.db
        bands = 6
        region = db.Region(db.Polygon([db.Point(*point) for point in staircase_ring(bands)]))
        geo = {
            'via1': db.Region([db.Box(2, 2, 4, 4), db.Box(22, 12, 24, 24),
                               db.Box(18, 22, 24, 24)]).merged(),
            'via2': db.Region([db.Box(40, 32, 42, 34), db.Box(60, 48, 62, 50)]),
            'via3': db.Region(db.Box(2, 42, 4, 44)),
        }
        # The merged L-shaped cut's bounding box overlaps the second band.
        # The via2 cuts touch the fourth band along an edge and the last at a corner.
        cuts = geo['via1'] + geo['via2']
        boxes = staircase_boxes(bands)
        tags = [not cuts.interacting(db.Region(db.Box(*box))).is_empty() for box in boxes]
        self.assertEqual(tags, [True, False, True, True, False, True])
        self.assertEqual(list(probe.conductor_segments('step', 2, region, geo)),
                         [probe.Segment('step', 2, box, tag) for box, tag in zip(boxes, tags)])
        self.assertEqual(list(probe.conductor_segments('step', 2, region, {'via3': geo['via3']})),
                         [probe.Segment('step', 2, box) for box in boxes])

    def test_polygon_staircase_via_tagging_scales_with_bands(self):
        db = self.db
        def timer(bands):
            region = db.Region(db.Polygon([db.Point(*point) for point in staircase_ring(bands)]))
            cuts = db.Region([db.Box(2, y + 2, 4, y + 4) for y in range(0, 10 * bands, 10)])
            geo = {'via1': cuts}

            def tag():
                return list(probe.conductor_segments('step', 2, region, geo))

            self.assertEqual(tag(), [probe.Segment('step', 2, box, True) for box in staircase_boxes(bands)])
            return Timer(tag, timer=process_time)

        small, large = timer(2_000), timer(8_000)
        # Equalize sample lengths. Timer keeps cyclic GC outside the measurement.
        timings = [(small.timeit(number=4) / 4, large.timeit(number=1)) for _ in range(3)]
        small_seconds, large_seconds = map(min, zip(*timings))
        self.assertLess(large_seconds / small_seconds, 5.5, timings)

    def test_polygon_rectangles_preserve_holes_and_band_boundaries(self):
        hull = [(0, 0), (8, 0), (8, 2), (8, 2), (8, 5), (0, 5)]
        hole = [(2, 1), (2, 3), (6, 3), (6, 1)]
        self.assertEqual(list(probe.polygon_rectangles([hull, hole])), [
            (0, 0, 8, 1), (0, 1, 2, 2), (6, 1, 8, 2),
            (0, 2, 2, 3), (6, 2, 8, 3), (0, 3, 8, 5),
        ])
        with self.assertRaisesRegex(ValueError, 'non-Manhattan'):
            list(probe.polygon_rectangles([[(0, 0), (8, 0), (7, 5), (0, 5)]]))

    def test_native_access_audit_scales_and_refuses_foreign_master_metal(self):
        db = self.db
        def work(count):
            inputs, regions = placed_access_fixture(count, db)
            with self.count_interactions() as interactions:
                probe.indexed_accesses(*inputs, probe.mask_indexes(regions.items()), db)
            self.assertEqual(interactions(), count)
            return interactions()

        small, large = work(64), work(256)
        self.assertLessEqual(large, 6 * small, (small, large))

        inputs, regions = placed_access_fixture(2, db, foreign=True)
        error = 'Route n0 contacts unowned master metal on u1'
        with self.assertRaisesRegex(ValueError, error):
            geometry.verify_accesses(*inputs, regions, db)
        with self.assertRaisesRegex(ValueError, error):
            probe.indexed_accesses(*inputs, probe.mask_indexes(regions.items()), db)

    def test_comb_pin_intersections_use_local_geometry_and_keep_exact_landings(self):
        db = self.db

        def work(count):
            route, regions = comb_contact_fixture(count, db)
            pins = route.nets['comb'].pins
            pins['macro/edge'] = ('I', [('metal2', 580, 500, 700, 700)])
            intersect = db.Region.__and__
            vertices = 0

            def counted_intersection(conductor, pin):
                nonlocal vertices
                vertices += sum(poly.num_points_hull() for poly in conductor.each())
                return intersect(conductor, pin)

            with patch.object(db.Region, '__and__', counted_intersection):
                contacts = probe.indexed_contacts(route, regions, self.tech, db, edge_access_instance='macro')
            self.assertEqual(contacts['comb'], {
                **{name: [(layer, db.Polygon(db.Box(*box)))]
                   for name, (_, [(layer, *box)]) in pins.items() if name != 'macro/edge'},
                'macro/edge': [('metal2', db.Point(580, 600))],
            })
            self.assertEqual(vertices, 4 * (count + 1))
            return vertices

        small, large = work(256), work(1024)
        self.assertLessEqual(large, 5 * small, (small, large))

    def test_native_contacts_scale_on_disjoint_tracks_and_detect_a_short(self):
        db = self.db

        def tracks(count):
            nets = {}
            for i in range(count):
                y = 400 * i
                nets[f'n{i}'] = geometry.Net('signal', {
                    'in': ('I', [('metal2', 0, y, 100, y + 100)]),
                    'out': ('O', [('metal2', 9_900, y, 10_000, y + 100)]),
                }, [('metal2', 0, y, 10_000, y + 100)])
            route = geometry.Route('tracks', 1000, {}, nets)
            regions = self.route_regions(route)
            return route, regions

        def work(count):
            route, regions = tracks(count)
            with patch.object(probe, 'intersects', wraps=probe.intersects) as overlaps:
                contacts = probe.indexed_contacts(route, regions, self.tech, db)
            self.assert_contacts(route, contacts)
            return overlaps.call_count

        self.assert_scaling(work, 128, 5.5, strict=True)

        route, regions = tracks(4)
        # A corner touch has zero area but still shorts the two nets.
        regions['n1']['metal2'].insert(db.Box(10_000, 100, 10_100, 400))
        with self.assertRaisesRegex(ValueError, 'Short between n1 and n0 on metal2'):
            probe.indexed_contacts(route, regions, self.tech, db)

    def test_indexed_contacts_preserve_foreign_pin_and_macro_edge_checks(self):
        db = self.db
        # Both masks overlap in bounding boxes. The second wire sits in the
        # first wire's notch and the macro pin touches the first wire on an edge.
        arms = [('metal2', 0, 0, 400, 100), ('metal2', 0, 100, 100, 400)]
        inner = [('metal2', 200, 200, 400, 300)]
        edge = [('metal2', 100, 200, 150, 300)]
        route = geometry.Route('notch', 1000, {}, {
            'outer': geometry.Net('signal', {'macro/in': ('I', edge)}, arms),
            'inner': geometry.Net('signal', {'port': ('O', inner)}, inner),
        })
        regions = {name: geometry.mask_regions(net.masks, db) for name, net in route.nets.items()}
        exact = geometry.contacts(route, regions, self.tech, db, edge_access_instance='macro')
        result = probe.indexed_contacts(route, regions, self.tech, db, edge_access_instance='macro')
        self.assertEqual(result, exact)
        self.assertEqual(result['outer']['macro/in'], [('metal2', db.Point(100, 250))])
        self.assertEqual(probe.indexed_segment_sites([('metal2', 50, 200, 150, 300),
                                                     ('metal3', 50, 200, 150, 300)], result['outer'], db),
                         [('metal3', 100, 250)])

        route.nets['outer'].pins['macro/in'] = ('I', [('metal2', 100, 200, 200, 300)])
        with self.assertRaisesRegex(ValueError, 'Wrong net inner contacts macro/in on outer'):
            probe.indexed_contacts(route, regions, self.tech, db, edge_access_instance='macro')

    def test_native_contacts_prune_empty_nested_elbow_interiors(self):
        db = self.db

        def elbows(count):
            nets = {}
            for i in range(count):
                r = 8000 * (i + 1)
                a, b = -r, -r + 280
                arms = [('metal2', a, a, b, r), ('metal2', a, a, r, b)]
                pins = {'in': ('I', [('metal2', a, r - 280, b, r)]),
                        'out': ('O', [('metal2', r - 280, a, r, b)])}
                nets[f'n{i}'] = geometry.Net('signal', pins, arms)
            route = geometry.Route('elbows', 2000, {}, nets)
            regions = self.route_regions(route)
            return route, regions

        def work(count):
            route, regions = elbows(count)
            with (patch.object(probe, 'intersects', wraps=probe.intersects) as overlaps,
                  self.count_interactions() as interactions):
                contacts = probe.indexed_contacts(route, regions, self.tech, db)
            self.assert_contacts(route, contacts)
            self.assertEqual(interactions(), 0)
            return overlaps.call_count

        self.assert_scaling(work, 64, 5.5)

        route, regions = elbows(2)
        route.nets['n1'].pins['stray/p'] = ('I', [('metal2', -7720, 8000, -7440, 8280)])
        with self.assertRaisesRegex(ValueError, 'Wrong net n0 contacts stray/p on n1'):
            probe.indexed_contacts(route, regions, self.tech, db)

    def test_indexed_contacts_preserve_pin_component_equivalence(self):
        db = self.db
        islands = [('metal2', x, 0, x + 100, 100) for x in (0, 200, 400)]
        pins = {'a/bridge': ('I', islands[:2]), 'b/bridge': ('I', islands[1:]), 'out': ('O', islands[2:])}
        route = geometry.Route('islands', 1000, {}, {'n': geometry.Net('signal', pins, islands)})
        regions = {'n': geometry.mask_regions(islands, db)}
        self.assertEqual(probe.indexed_contacts(route, regions, self.tech, db), geometry.contacts(route, regions, self.tech, db))

        pins['b/bridge'] = ('I', islands[2:])
        with self.assertRaisesRegex(ValueError, 'Disconnected terminal component on n'):
            probe.indexed_contacts(route, regions, self.tech, db)

    def test_native_sites_scale_on_a_high_fanout_chain(self):
        db = self.db

        def work(count):
            records = [('metal2', i * 400, 0, (i + 1) * 400, 100) for i in range(count)]
            pins = {}
            for i, (_, x, _, _, _) in enumerate(records):
                offset = 0 if i % 2 else 150
                pins[f'p{i}'] = ('I', [('metal2', x + offset, 0, x + offset + 100, 100)])
            route = geometry.Route('chain', 1000, {}, {'chain': geometry.Net('signal', pins, records)})
            regions = self.route_regions(route)
            contacts = probe.indexed_contacts(route, regions, self.tech, db)['chain']
            self.assertEqual(contacts.keys(), pins.keys())
            with patch.object(probe, 'intersects', wraps=probe.intersects) as overlaps:
                sites = probe.indexed_segment_sites(records, contacts, db)
            self.assertEqual(sites, [('metal2', 400 * i + 200, 50) for i in range(1, count, 2)])
            return overlaps.call_count

        self.assert_scaling(work, 256, 5.5, strict=True)

    def test_rotated_staggered_plate_overlap_work_and_capacitance(self):
        model = probe.UncappedCoefficients(reuse_native_store=False)
        self.addCleanup(model.environment.cache_clear)
        _, _, lower = model.environment('metal2', 'metal1')
        _, _, substrate = model.environment('metal2')

        def work(tracks):
            width, length = 400, 200 * tracks
            ends = range(40, 40 + tracks)
            entries = CountedEntries([(2, (0, 0, width, length), 0, False)] + [
                (1, (-1000, 200 * i + 55, end, 200 * i + 125), i + 1, False)
                for i, end in enumerate(ends)])
            terms = dict(probe.stencil(model, 2, width, length, (), entries, 1))
            expected = {i: (lower.plates(end * 70 / length)[0],) * 3
                        for i, end in enumerate(ends, 1)}
            open_area = width * length - 70 * sum(ends)
            expected[probe.SUBSTRATE] = (substrate.plates(open_area / length)[0],) * 3
            self.assertEqual(terms, expected)
            return entries.reads

        self.assert_scaling(work, 64, 5.5)

    def test_projected_plate_coverage_unions_overlapping_shields(self):
        targets = [(1, (0, 0, 9, 10)), (2, (2, 10, 7, 14)), (3, (4, 14, 6, 16))]
        shields = [(4, (2, -1, 8, 17)), (5, (0, 3, 4, 8)),
                   (6, (1, 0, 6, 11)), (7, (5, 12, 10, 14))]
        expected = {
            index: sum(not any(a <= x < c and b <= y < d for _, (a, b, c, d) in shields)
                       for x in range(x0, x1) for y in range(y0, y1))
            for index, (x0, y0, x1, y1) in targets}
        self.assertEqual(probe.unshielded_areas(targets, shields), expected)

    def track_query_work(self, tracks, vertical, *, mixed):
        rng = Random(9876)
        pitch, width, halo = 400 if mixed else 2500, 70, probe.HALO_NM
        segments = []
        for i in range(tracks):
            if mixed:
                center = rng.randrange(-8_000_000, 8_000_000)
                half = 8_000_000 if i % 2 else 100
                left, right = center - half, center + half
            else:
                left = rng.randrange(-2_500_000, 2_500_000)
                right = left + 6_000_000
            y = i * pitch
            box = (y, left, y + width, right) if vertical else (left, y, right, y + width)
            segments.append(probe.Segment(str(i), 1, box))
        index = probe.Scanline(segments)
        reach = (halo + width) // pitch if mixed else 1
        intersects = probe.intersects
        operations = 0

        def counted(box, query):
            nonlocal operations
            operations += 1
            return intersects(box, query)

        with patch.object(probe, 'intersects', counted):
            for i, segment in enumerate(segments):
                x0, y0, x1, y1 = segment.box
                query = x0 - halo, y0 - halo, x1 + halo, y1 + halo
                neighbors = range(max(0, i - reach), min(tracks, i + reach + 1))
                expected = [j for j in neighbors if not mixed or intersects(segments[j].box, query)]
                self.assertEqual(sorted(index.query(query)), expected)
        return operations

    def check_parallel_tracks(self, *, mixed, count, factor, per_track):
        for vertical in (False, True):
            with self.subTest(mixed=mixed, vertical=vertical):
                small, large = (self.track_query_work(n, vertical, mixed=mixed) for n in (count, 4*count))
                if mixed:
                    self.assertGreater(large, small)
                self.assertLessEqual(large / small, factor, (small, large))
                self.assertLessEqual(large, per_track * 4 * count)

    def test_staggered_parallel_track_queries_prune_both_axes(self):
        self.check_parallel_tracks(mixed=False, count=128, factor=6, per_track=45)

    def test_mixed_length_parallel_track_queries_prune_both_axes(self):
        self.check_parallel_tracks(mixed=True, count=2000, factor=5, per_track=80)

    def test_interval_index_and_normalized_boundaries(self):
        segments = [probe.Segment('n', 1, (0, 0, 40, 100)),
                    probe.Segment('n', 1, (0, 100, 40, 200))]
        scan = probe.Scanline(segments)
        self.assertEqual(sorted(scan.query((0, 100, 15, 101))), [0, 1])
        self.assertEqual(list(scan.query((41, 100, 42, 101))), [])
        boundaries = probe.exposed_boundaries(segments)
        self.assertFalse(any(axis == 0 and across == 100
                             for axis, across, *_ in probe.segment_sides(segments[0], boundaries)))
        self.assertIn((1, 40, 0, 100, 1, 200), list(probe.segment_sides(segments[0], boundaries)))
