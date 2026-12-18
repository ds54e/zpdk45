# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Negative controls for the field extractor used by the routed proof."""

from dataclasses import replace
from functools import cached_property
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.digital.routed_spef.reader import read_spef
from generators.digital.rcx import geometry, routed, spef, wire
from generators.pex import section_store
from generators.pex.solve_layout import calculate
from tools import field_rc
from tools import stage0_spef_p3_probe as probe


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.corner = probe.corner_for('typ')

    @cached_property
    def tech(self):
        return probe.extract.technology()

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
        return spef.serialize(reference, design.inventory)

    def test_bracket_reuses_all_four_matrices_across_models(self):
        args = ('metal2', 70, 'metal1', 'open', 80, 120)
        uncached = field_rc.UncappedCoefficients(reuse_native_store=False)
        self.addCleanup(uncached.bracket.cache_clear)
        expected = uncached.bracket(*args)
        obtain = section_store.obtain
        solves = []

        def count_solves(*args):
            result = obtain(*args)
            solves.append(result[1])
            return result

        with patch.object(field_rc, 'ROOT', self.work()), patch.object(section_store, 'obtain', count_solves):
            cold = field_rc.UncappedCoefficients(reuse_native_store=True)
            self.assertEqual(cold.bracket(*args), expected)
            self.assertEqual(solves, [1] * 4)
            warm = field_rc.UncappedCoefficients(reuse_native_store=True)
            self.assertEqual(warm.bracket(*args), expected)
            self.assertEqual(solves, [1] * 4 + [0] * 4)

    def test_exact_field_and_corner_control(self):
        design = probe.synthetic(1, self.corner)
        exact = read_spef(self.exact(design))
        fields, scan = [], probe.scan_field
        with patch.object(probe, 'scan_field', lambda *args: fields.append(scan(*args)) or fields[-1]):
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
        # The field does not depend on the corner, so both corners reuse the typical scan.
        with patch.object(probe, 'scan_field', return_value=fields[0]):
            for selector in ('low', 'high'):
                corner = probe.corner_for(selector)
                scaled = probe.synthetic(1, corner)
                self.assertEqual(scaled.segments, design.segments)
                corners.append(read_spef(spef.serialize(probe.compute(scaled, corner)[0], scaled.inventory)))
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

    def test_uniform_pi_load_has_the_midpoint_first_moment(self):
        design = probe.synthetic(1, self.corner)
        a, b = (segment.net for segment in design.segments[:2])
        cap = 4e-15
        term = (cap, cap, cap)
        rows = [(0, ((probe.SUBSTRATE, term), (1, term))), (1, ((probe.SUBSTRATE, term),))]
        with patch.object(probe, 'scan_field', return_value=(rows, 0)):
            network, _ = probe.compute(design, self.corner)
        midpoint = replace(network, nets={
            **network.nets,
            a: replace(network.nets[a], ground=(spef.Ground(2, cap),)),
            b: replace(network.nets[b], ground=(spef.Ground(2, cap),)),
        }, mutual=(spef.Mutual((a, 2), (b, 2), cap),))
        pi, centered = (read_spef(spef.serialize(net, design.inventory)) for net in (network, midpoint))
        for name in (a, b):
            expected = 2 * cap * network.nets[name].resistors[0].ohms
            for decoded in (pi, centered):
                delay = probe.elmore_delays(decoded.wires[name])[f'{name}_out']
                self.assertAlmostEqual(delay / expected, 1)

    def test_compare_exact_temperature(self):
        def run_exact(pdk, flow, corner, out, *, macro_manifest):
            out.mkdir()
            (out / 'routed.spef').write_text(self.exact(design), encoding='ascii')
        design, root = probe.synthetic(1, self.corner), self.work()
        self.enterContext(patch.object(probe.routed, 'run', run_exact))
        self.enterContext(patch.object(probe, 'sta_load', return_value={'accepted': True}))
        for temp in (27, -40, 125):
            candidate, out = root / f'candidate-{temp}', root / f'comparison-{temp}'
            probe.publish(candidate, design, *probe.compute(design, self.corner, temp_c=temp, tc1=0.0039))
            cli = ['compare-exact', '--flow-dir', str(root / 'flow'), '--candidate', str(candidate), '--tc1', '0.0039']
            self.assertEqual(probe.main([*cli, '--out', str(out), '--temp-c', str(temp)]), 0)
            errors = json.loads((out / 'comparison.json').read_text())['max_relative_error_pct']
            self.assertLess(max(errors.values()), 0.01, (temp, errors))
        with patch('sys.stderr') as stderr:
            self.assertEqual(probe.main([*cli, '--out', str(root / 'mismatch')]), 2)
        self.assertIn('temperature provenance mismatch', str(stderr.write.call_args_list))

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

    def test_native_contacts_scale_on_disjoint_tracks_and_detect_a_short(self):
        import klayout.db as db

        def tracks(count):
            nets = {}
            for i in range(count):
                y = 400 * i
                nets[f'n{i}'] = geometry.Net('signal', {
                    'in': ('I', [('metal2', 0, y, 100, y + 100)]),
                    'out': ('O', [('metal2', 9_900, y, 10_000, y + 100)]),
                }, [('metal2', 0, y, 10_000, y + 100)])
            route = geometry.Route('tracks', 1000, {}, nets)
            regions = {name: masks for name, masks, _ in geometry.route_regions(route, self.tech, db)}
            return route, regions

        def work(count):
            route, regions = tracks(count)
            with patch.object(probe, 'intersects', wraps=probe.intersects) as overlaps:
                contacts = probe.indexed_contacts(route, regions, self.tech, db)
            self.assertEqual(contacts.keys(), route.nets.keys())
            for name, pins in contacts.items():
                for terminal, (_, [record]) in route.nets[name].pins.items():
                    layer, *box = record
                    self.assertEqual(pins[terminal], [(layer, db.Polygon(db.Box(*box)))])
            return overlaps.call_count

        small, large = work(128), work(512)
        self.assertGreater(large, small)
        self.assertLess(large / small, 5.5, (small, large))

        route, regions = tracks(4)
        # A corner touch has zero area but still shorts the two nets.
        regions['n1']['metal2'].insert(db.Box(10_000, 100, 10_100, 400))
        with self.assertRaisesRegex(ValueError, 'Short between n1 and n0 on metal2'):
            probe.indexed_contacts(route, regions, self.tech, db)
