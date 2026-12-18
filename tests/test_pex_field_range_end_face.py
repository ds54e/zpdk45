# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Live release 6.0 field-range, terminal, and nearest-neighbor regressions."""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.klayout.manifest import executable
from generators.klayout.release import read
from generators.pcells.zpdk45_pcells import ParasiticOwnershipLedger, cap_mom_v40, res_poly_hr
from generators.pex.capacitance import Shape, extract
from generators.pex.coefficients import Coefficients
from generators.pex.rules import ROOT


FIELD_RELEASE = (6, 0)
LEGACY_RELEASES = ((4, 5), (5, 5))
PAD_SIZES = ((1000, 997.5), (1000, 1000), (2000, 2000), (2000, 2002.5))
PADS = tuple([Shape('A', 'metal1', (0, 0, w, h))] for w, h in PAD_SIZES)
PLATES = [Shape('A', 'metal1', (0, 0, 2000, 3000)),
          Shape('B', 'metal1', (0, 3500, 2000, 6500))]
WIRE = [Shape('A', 'metal1', (0, 0, 5000, 65))]
RESISTOR_LENGTHS = (997.5, 1000, 1002.5)


def capacitance(caps, a, b):
    a, b = sorted((a, b))
    return next((row['farads'] for row in caps if (row['a'], row['b']) == (a, b)), 0.)


def native_pad_measurements(folder):
    """Run inside the pinned KLayout application, which exposes RNetExtractor."""
    import pya
    from checks.pex.netlist_oracle import resistance
    from generators.pex import extract as native, spice_writer as writer

    tech = native.technology()
    layer = 'metal2'
    design = dict(nets=['wire'], pins=['wire'])
    results = []
    root = Path(folder)
    (root / 'tech').mkdir()
    (root / 'tech/stack.json').symlink_to(ROOT / 'tech/stack.json')
    for version in (*LEGACY_RELEASES, FIELD_RELEASE):
        (root / 'tech/kit.json').write_text(json.dumps(dict(version='.'.join(map(str, version)))))
        for width in (3995, 4000, 4005):
            height, contact = 4000, 70  # integer DBU
            geo = {layer: pya.Region(pya.Box(0, 0, width, height))}
            request = writer.region_request({'wire': geo}, pya.Region(), 0, tech, 'sub', root)
            for direction, rects in (
                ('left/right', ((0, 0, contact, height), (width-contact, 0, width, height))),
                ('bottom/top', ((0, 0, width, contact), (0, height-contact, width, height))),
            ):
                ports = [writer.Port(key, 'wire', layer, rect)
                         for key, rect in zip(('A', 'B'), rects)]
                edges, nodes = writer.native_network(geo, ports, tech, kit_version=version)
                polys = [(layer, pya.Polygon(pya.Box(*rect))) for rect in rects]
                direct = native.net_resistance(geo, polys, tech, kit_version=version)
                with patch.object(writer.netlist, 'specification', return_value=dict(circuit='pad', devices=[])):
                    text, aliases = writer.render(design, {'wire': (edges, {**nodes, 'pin.wire': nodes['A']})}, [])
                written = resistance(text, aliases['A'], aliases['B'])
                span, breadth = (width, height) if direction == 'left/right' else (height, width)
                gap_ohms = tech['layers'][layer]['resistance'] * (span - 2*contact) / breadth
                results.append(dict(version=version, width=width, direction=direction,
                                    nodes=nodes, aliases=aliases, direct=direct, written=written,
                                    gap_ohms=gap_ohms, request_version=request.get('kit_version')))
    return results


def native_two_layer_measurements(_folder):
    """A strap on metal2 and a transverse plate on metal3, joined by one via."""
    import pya
    from generators.pex import extract as native, spice_writer as writer

    tech = native.technology()
    plate = (0, 0, 4000, 4000)
    geo = {name: pya.Region(pya.Box(*rect)) for name, rect in
           (('metal2', plate), ('metal3', plate), ('via2', (2000, 2000, 2140, 2140)))}
    native.validate_regions(geo, tech)
    ports = [writer.Port(key, 'w', layer, rect) for key, layer, rect in (
        ('A', 'metal2', (800, 200, 1000, 400)), ('B', 'metal2', (800, 2800, 1000, 3400)),
        ('C', 'metal2', (400, 1200, 3800, 1400)),
        ('D', 'metal3', (0, 0, 4000, 70)), ('E', 'metal3', (0, 3930, 4000, 4000)))]
    edges, nodes = writer.native_network(geo, ports, tech, kit_version=FIELD_RELEASE)
    return dict(edges=edges, nodes=nodes)


class Branch:
    def __init__(self, layer_a, layer_b, ohms):
        self.layers, self.ohms = (layer_a, layer_b), ohms

    def a(self):
        return SimpleNamespace(layer=lambda: self.layers[0])

    def b(self):
        return SimpleNamespace(layer=lambda: self.layers[1])

    def resistance(self):
        return self.ohms


MULTI_CONTACT_CASES = {
    # A wide strap contact lies between two small contacts on a 2 um x 2 um plate.
    'strap': dict(A=(800, 200, 1000, 400), B=(800, 2800, 1000, 3400),
                  C=(400, 1200, 3800, 1400)),
    # The same strap drawn as two overlapping ports (mixed touching and separated).
    'overlap': dict(A=(800, 200, 1000, 400), B=(800, 2800, 1000, 3400),
                    C=(400, 1200, 3800, 1350), D=(400, 1250, 3800, 1400)),
}


def native_multi_contact_measurements(_folder):
    """Extract conductors with three or more contact groups at 5.5 and 6.0."""
    import pya
    from generators.pex import extract as native, spice_writer as writer

    tech = native.technology()
    layer = 'metal2'
    geo = {layer: pya.Region(pya.Box(0, 0, 4000, 4000))}
    results = []
    for name, rects in MULTI_CONTACT_CASES.items():
        ports = [writer.Port(key, 'wire', layer, rect) for key, rect in rects.items()]
        row = dict(name=name)
        for version in LEGACY_RELEASES[-1:] + (FIELD_RELEASE,):
            with patch.object(native, 'native_technology', wraps=native.native_technology) as build:
                edges, nodes = writer.native_network(geo, ports, tech, kit_version=version)
            row[str(version[0])] = dict(edges=edges, nodes=nodes, attempts=build.call_count)
        results.append(row)
    return results


def native_contact_measurements(_folder):
    """Compare mixed and transitively touching ports on one transverse pad."""
    import pya
    from generators.pex import extract as native, spice_writer as writer

    tech = native.technology()
    layer = 'metal2'
    geo = {layer: pya.Region(pya.Box(0, 0, 4000, 4000))}
    results = []
    for kind, middle, last in (('abutting', 70, 3930), ('overlap', 35, 3930), ('chain', 70, 140)):
        rects = {key: (0, start, 4000, start + 70)
                 for key, start in zip('ABC', (0, middle, last))}
        for order in ('ABC', 'CBA', 'ACB'):
            ports = [writer.Port(key, 'wire', layer, rects[key]) for key in order]
            with patch.object(native, 'native_technology', wraps=native.native_technology) as build:
                edges, nodes = writer.native_network(geo, ports, tech, kit_version=FIELD_RELEASE)
            results.append(dict(kind=kind, order=order, nodes=nodes, edges=edges,
                                attempts=build.call_count))
    return results


class FieldRangeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.provider = Coefficients()

    def solve(self, shapes, *, version=FIELD_RELEASE, **kwargs):
        order = sorted({s.layer for s in shapes}, key=lambda name: int(name[5:]) if name != 'poly' else 0)
        return extract(shapes, self.provider, 'sub', order, kit_version=version, **kwargs)

    def layout(self, shapes, wire_model, version=FIELD_RELEASE):
        from generators.pex.solve_layout import calculate

        request = dict(shapes=[asdict(s) for s in shapes], substrate='sub',
                       order=[shapes[0].layer], kit_version=list(version), wire_model=wire_model)
        result = calculate(request, provider=self.provider, jobs=1)
        return result['caps'], result['report']['notices'], result['report'].get('advisories')

    def test_legacy_pad_plate_wire_and_resistor_parity(self):
        # Capture from the unmodified extractor using the pinned tools.
        original = '6cc2baa57abbd111975c6a3834b2809e6501cdf0b02e9706de57b1aa9b2c1a4c'
        original_resistor = [1.9012359445946942e-16, 2.6576437941959244e-16, 1.909104965192287e-16]
        for version in LEGACY_RELEASES:
            with self.subTest(version=version):
                results = [self.solve(case, version=version) for case in (*PADS, PLATES, WIRE)]
                self.assertEqual(sha256(json.dumps(results, sort_keys=True).encode()).hexdigest(), original)
                actual = [res_poly_hr(W=1000, L=l, kit_version=version).model.bottom_cap_f
                          for l in RESISTOR_LENGTHS]
                self.assertEqual(actual, original_resistor)

    def test_pads_and_facing_plates_keep_fringe_and_mutual(self):
        caps = [capacitance(self.solve(case)[0], 'A', 'sub') for case in PADS]
        for square, near_square in ((caps[1], caps[0]), (caps[2], caps[3])):
            self.assertLessEqual(abs(near_square/square - 1), .01)
        plates, report = self.solve(PLATES)
        mutual = capacitance(plates, 'A', 'B')
        self.assertGreaterEqual(mutual, 2e-17)
        self.assertEqual(mutual, next(row['farads'] for row in report['components'] if row['kind'] == 'lateral'))

    def test_wire_short_ends_are_excluded(self):
        edges = []
        _, report = self.solve(WIRE, substrate_edges=edges)
        self.assertEqual([(edge['axis'], edge['high']-edge['low']) for edge in edges], [(0, 5000)]*2)
        fringe = next(row['farads'] for row in report['components'] if row['kind'] == 'fringe')
        self.assertEqual(fringe, self.provider.isolated('metal1', 65)['edge'][0]*5000*1e-9)

    def test_resistor_fringe_continuity(self):
        caps = [res_poly_hr(W=1000, L=l, kit_version=FIELD_RELEASE).model.bottom_cap_f
                for l in RESISTOR_LENGTHS]
        for previous, following in zip(caps, caps[1:]):
            self.assertLessEqual(abs(following/previous - 1), .01)

    def test_direct_extraction_and_resistor_use_the_same_selected_release(self):
        body = [Shape('r', 'poly', (0, 0, 1002.5, 1000))]
        for version in (*LEGACY_RELEASES, FIELD_RELEASE):
            with self.subTest(version=version), patch('generators.klayout.release.kit_version', return_value=version):
                caps, _ = extract(body, self.provider, 'sub', ['poly'])
                model = res_poly_hr(W=1000, L=1002.5).model
                self.assertAlmostEqual(capacitance(caps, 'r', 'sub') / model.bottom_cap_f, 1, places=12)

    def test_stacked_wire_mirror_symmetry_and_one_grid_steps(self):
        values = []
        for offset in (-2.5, 0, 2.5, 5):
            shapes = [Shape('A', 'metal2', (0, 0, 10000, 70)),
                      Shape('B', 'metal3', (0, offset, 10000, offset+70))]
            values.append(capacitance(self.solve(shapes)[0], 'A', 'B'))
        self.assertEqual(values[0], values[2])
        for previous, following in zip(values, values[1:]):
            self.assertLessEqual(abs(following/previous - 1), .05)

    def test_present_warns_on_dense_comb_and_complete_preserves_enlargement(self):
        comb = [Shape('A', 'metal3', (0, i*140, 100000, i*140+70)) for i in range(16)]
        solid = [Shape('A', 'metal3', (0, 0, 100000, 2170))]
        notice = "metal3: dense same-net comb; consider wire_model='complete'"
        self.assertIn(notice, self.layout(comb, 'present')[2])
        self.assertNotIn(notice, self.layout(comb, 'present')[1])
        self.assertNotIn(notice, self.layout(comb, 'present', LEGACY_RELEASES[-1])[1])
        self.assertIsNone(self.layout(comb, 'present', LEGACY_RELEASES[-1])[2])
        self.assertNotIn(notice, self.layout(comb[:2], 'present')[2])
        comb_caps, complete_notices, complete_advisories = self.layout(comb, 'complete')
        self.assertNotIn(notice, complete_notices + complete_advisories)
        self.assertLessEqual(capacitance(comb_caps, 'A', 'sub'),
                             capacitance(self.layout(solid, 'complete')[0], 'A', 'sub'))

    def test_present_warns_on_shadowing_and_complete_preserves_odd_mode_energy(self):
        driven = [Shape('A', 'metal1', (0, 0, 10000, 65)),
                  Shape('B', 'metal1', (0, 650, 10000, 715))]
        floating = [*driven, Shape('F', 'metal1', (0, 325, 10000, 390))]
        notice = "metal1: nearest-neighbor shadowing; consider wire_model='complete'"
        self.assertIn(notice, self.layout(floating, 'present')[2])
        self.assertNotIn(notice, self.layout(floating, 'present')[1])
        self.assertNotIn(notice, self.layout(floating, 'present', LEGACY_RELEASES[-1])[1])
        self.assertIsNone(self.layout(floating, 'present', LEGACY_RELEASES[-1])[2])
        self.assertNotIn(notice, self.layout(driven, 'present')[2])

        def odd_mode(shapes):
            caps, notices, advisories = self.layout(shapes, 'complete')
            self.assertNotIn(notice, notices + advisories)
            # At equal opposite excitation on A and B, symmetry sets floating
            # F to zero. Return the capacitance seen by either driven wire.
            ground = sum(capacitance(caps, drive, ref) for drive in ('A', 'B') for ref in ('F', 'sub'))
            return ground/2 + 2*capacitance(caps, 'A', 'B')

        self.assertGreaterEqual(odd_mode(floating), odd_mode(driven))

    def test_resistor_leads_pass_only_at_their_bound_terminal(self):
        device = res_poly_hr(W=100, L=500, kit_version=FIELD_RELEASE)
        ledger = ParasiticOwnershipLedger(kit_version=FIELD_RELEASE)
        ledger.add(device, dict(a='A', b='B', sub='sub'))
        leads = [Shape('A', 'poly', (-145, -5, 0, 95)), Shape('B', 'poly', (500, -5, 645, 95))]
        caps, _ = self.solve(leads, ownership=ledger)
        for net in ('A', 'B'):
            self.assertAlmostEqual(capacitance(caps, net, 'sub')/1e-18, 10.29, places=2)
        merged = [Shape('A', 'poly', (-145, -5, 200, 95)), Shape('B', 'poly', (300, -5, 645, 95))]
        self.assertEqual(self.solve(merged, ownership=ledger)[0], caps)
        for wrong in (Shape('A', 'poly', (500, -5, 645, 95)),
                      Shape('F', 'poly', (0, 250, 145, 350))):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, 'passive lateral coupling range'):
                self.solve([wrong], ownership=ledger)

    def test_mom_bus_lead_is_extracted_and_foreign_conductors_are_refused(self):
        device = cap_mom_v40(bottom='metal4', top=5, fingers=2, L=8000)
        ledger = ParasiticOwnershipLedger(kit_version=FIELD_RELEASE)
        ledger.add(device, {name: name for name in device.terminals})
        lead = Shape('p', 'metal4', (-1000, -140, 0, 0))
        shapes = [Shape(*region) for region in device.owned_regions]
        self.assertEqual(self.solve(shapes, ownership=ledger)[0], [])
        caps, _ = self.solve([*shapes, lead], ownership=ledger)
        self.assertEqual(caps, self.solve([lead])[0])
        self.assertAlmostEqual(capacitance(caps, 'p', 'sub')/1e-18, 45.83, places=2)
        for foreign, reason in ((Shape('X', 'metal4', (0, -420, 140, -280)), 'lateral coupling'),
                                (Shape('X', 'metal3', (10, -100, 120, -20)), 'overlaps passive')):
            with self.subTest(foreign=foreign), self.assertRaisesRegex(ValueError, reason):
                self.solve([*shapes, lead, foreign], ownership=ledger)

    def test_owned_shapes_still_check_other_passive_placements(self):
        mom = cap_mom_v40(bottom='metal4', top=5, fingers=2, L=8000)
        resistor = res_poly_hr(W=100, L=500, kit_version=FIELD_RELEASE)
        bus = next(rect for terminal, layer, rect in mom.owned_regions
                   if terminal == 'p' and layer == 'metal4')
        plate = Shape('P', 'metal4', bus)
        body = Shape('A', 'poly', (200, -110, 400, -10))
        self.assertGreater(capacitance(self.solve([plate, body])[0], 'A', 'P'), 0)
        placements = [(mom, dict(p='P', n='N', sub='sub'), (0, 0)),
                      (resistor, dict(a='A', b='B', sub='sub'), (200, -105))]
        for order in (placements, placements[::-1]):
            ledger = ParasiticOwnershipLedger(kit_version=FIELD_RELEASE)
            for device, nets, origin in order:
                ledger.add(device, nets, origin_nm=origin)
            for shape in (plate, body):
                with self.subTest(shape=shape), self.assertRaisesRegex(ValueError, 'overlaps passive'):
                    self.solve([shape], ownership=ledger)

        ledger = ParasiticOwnershipLedger(kit_version=FIELD_RELEASE)
        ledger.add(resistor, dict(a='A', b='B', sub='sub'), origin_nm=(200, -105))
        ledger.add(resistor, dict(a='C', b='D', sub='sub'), origin_nm=(200, 105))
        with self.assertRaisesRegex(ValueError, 'passive lateral coupling range'):
            self.solve([body], ownership=ledger)

    def test_end_face_length_is_not_an_edge_width_notice(self):
        # Wire length behind an end face is not a width. Older releases never
        # treated it as one, so no release reports it as a notice.
        cases = {
            'long wire': [Shape('a', 'metal1', (0, 0, 34000, 260))],
            'bend': [Shape('a', 'metal1', (0, 0, 100000, 100)),
                     Shape('a', 'metal1', (99900, 0, 100000, 10000))],
            'jog': [Shape('a', 'metal2', (0, 0, 36000, 70)),
                    Shape('a', 'metal2', (35930, 0, 36000, 400))],
        }
        for name, shapes in cases.items():
            for version in (*LEGACY_RELEASES, FIELD_RELEASE):
                with self.subTest(case=name, version=version):
                    report = self.solve(shapes, version=version)[1]
                    self.assertEqual(report['notices'], [])
                    self.assertEqual('advisories' in report, version == FIELD_RELEASE)
        wide = [Shape('a', 'metal1', (0, 0, 40000, 50000))]
        self.assertEqual(self.solve(wide)[1]['notices'], ['metal1: edge width beyond verified extrapolation range'])

    def test_ownership_rectangles_from_a_json_request_are_accepted(self):
        class Ledger:
            def overlaps(self, shape):
                return [[0, 0, 100, 65]]

            def owns_edge(self, *_):
                return False

        report = self.solve(WIRE, ownership=Ledger())[1]
        self.assertEqual(report['notices'], [])

    def test_minimum_pitch_bus_reports_shadowing_only_as_advisory(self):
        bus = [Shape(net, 'metal1', (i*130, 0, i*130+65, 5000)) for i, net in enumerate('abc')]
        for version in (*LEGACY_RELEASES, FIELD_RELEASE):
            with self.subTest(version=version):
                report = self.solve(bus, version=version)[1]
                self.assertEqual(report['notices'], [])
                self.assertEqual('advisories' in report, version == FIELD_RELEASE)

    def test_native_multi_contact_conductors_fall_back_to_square_counting(self):
        results = self.native_results(native_multi_contact_measurements)
        self.assertEqual([row['name'] for row in results], list(MULTI_CONTACT_CASES))
        for row in results:
            with self.subTest(case=row['name']):
                legacy, present = row['5'], row['6']
                self.assertEqual(present['edges'], legacy['edges'])
                self.assertEqual(present['nodes'], legacy['nodes'])
                self.assertTrue(all(r > 0 for _, _, r in present['edges']))
                # 6.0 did retry; the tessellated network was rejected.
                self.assertEqual((legacy['attempts'], present['attempts']), (1, 2))

    def test_retry_falls_back_per_layer_and_keeps_a_valid_transverse_retry(self):
        result = self.native_results(native_two_layer_measurements)
        nodes = result['nodes']
        # The metal2 strap falls back to square counting; metal3 stays tessellated.
        self.assertEqual(nodes['A'], nodes['B'])
        self.assertNotEqual(nodes['A'], nodes['C'])
        self.assertNotEqual(nodes['D'], nodes['E'])
        self.assertTrue(all(r > 0 for _, _, r in result['edges']))

    def test_only_invalid_branches_on_retried_layers_reject_a_retry(self):
        from generators.pex.extract import _invalid_retry_layers

        def invalid(branches, retry):
            return _invalid_retry_layers(SimpleNamespace(each_element=lambda: iter(branches)), retry)

        m2, m3 = 2, 3
        for ohms in (0., -1., float('nan'), float('inf'), float('-inf')):
            with self.subTest(ohms=ohms):
                self.assertEqual(invalid([Branch(m2, m2, ohms), Branch(m3, m3, 1.)], {m2: 0, m3: 0}), {m2})
                self.assertEqual(invalid([Branch(m2, m2, 1.), Branch(m3, m3, ohms)], {m3: 0}), {m3})
        # Square-counting layers keep legitimate 0 ohm links and cuts may be 0 ohm.
        self.assertEqual(invalid([Branch(m2, m2, 0.), Branch(m3, m3, 1.)], {m3: 0}), set())
        self.assertEqual(invalid([Branch(m2, m3, 0.), Branch(m3, m3, 1.)], {m3: 0}), set())
        # A bad branch outside every retried layer cannot be repaired by retrying.
        self.assertIsNone(invalid([Branch(m2, m2, -1.), Branch(m3, m3, 1.)], {m3: 0}))
        self.assertEqual(invalid([Branch(m2, m3, -1.)], {m3: 0}), {m3})

    def test_routed_io_reports_field_advisories_and_rejects_bad_capacitance(self):
        import klayout.db as db
        from generators.pex import routed_io as io

        notices = ["metal3: edge width beyond verified extrapolation range"]
        advisories = ["metal3: nearest-neighbor shadowing; consider wire_model='complete'"]
        report = dict(notices=notices, advisories=advisories, distinct_sections=2)
        solved = dict(caps=[dict(a='PAD', b=io.FIELD_PLANE, farads=1e-15)], report=report)
        masks = {layer: db.Region() for layer in ('poly', 'polyres', 'active', 'contact')}
        corner = SimpleNamespace(interconnect_c_multiplier=1)

        def solve():
            return io.wire_capacitances(db, {}, masks, {}, {'PAD': 'VSSIO'}, corner, 10, None)

        with patch.object(io.spice_writer, 'region_request', return_value=dict(kit_version=FIELD_RELEASE)), \
                patch.object(io.spice_writer, 'solve_field_requests', return_value=[solved]):
            caps, terms, field = solve()
            self.assertEqual(field['notices'], notices)
            self.assertEqual(field['advisories'], advisories)
            self.assertEqual(terms, {'PAD': 1e-15})
            self.assertEqual(caps, [dict(a='PAD', b='VSSIO', farads=1e-15)])
            for value in (0., -1e-16, float('nan'), float('inf')):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'invalid IO wire'):
                    solved['caps'] = [solved['caps'][0], dict(a='PAD', b='VSSIO', farads=value)]
                    solve()
            masks['poly'].insert(db.Box(0, 0, 100, 100))
            with self.assertRaisesRegex(ValueError, 'single contacted route'):
                solve()

    def native_results(self, probe):
        with TemporaryDirectory(prefix='pex-pad-') as temp:
            script = Path(temp) / 'probe.py'
            script.write_text('import sys, json\nfrom pathlib import Path\n'
                              f'sys.path[:0] = {[str(ROOT), str(ROOT / "tests")]!r}\n'
                              f'from test_pex_field_range_end_face import {probe.__name__}\n'
                              f'results = {probe.__name__}({temp!r})\n'
                              f'Path({temp!r}, "pad.json").write_text(json.dumps(results))\n')
            process = subprocess.run([executable('klayout'), '-b', '-r', str(script)], cwd=ROOT,
                                     text=True, capture_output=True, timeout=60)
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            self.assertTrue((Path(temp) / 'pad.json').is_file(), process.stdout + process.stderr)
            return read(Path(temp) / 'pad.json')

    def test_native_touching_groups_keep_every_port_and_retry_only_separate_groups(self):
        results = self.native_results(native_contact_measurements)
        self.assertEqual(len(results), 9)
        for row in results:
            with self.subTest(kind=row['kind'], order=row['order']):
                nodes = row['nodes']
                self.assertEqual(nodes['A'], nodes['B'])
                if row['kind'] == 'chain':
                    self.assertEqual(row['attempts'], 1)
                    self.assertEqual(nodes['A'], nodes['C'])
                else:
                    self.assertEqual(row['attempts'], 2)
                    self.assertNotEqual(nodes['A'], nodes['C'])
                    self.assertTrue(any(r > 0 for _, _, r in row['edges']))

    def test_native_transverse_ports_remain_distinct_in_spice(self):
        results = self.native_results(native_pad_measurements)
        self.assertEqual(len(results), 18)
        legacy = {(row['width'], row['direction']): row['direct'] for row in results
                  if tuple(row['version']) == (5, 5)}
        square = {}
        for row in results:
            with self.subTest(row=row):
                self.assertAlmostEqual(row['direct'], row['written'], places=14)
                if tuple(row['version']) == FIELD_RELEASE:
                    self.assertEqual(tuple(row['request_version']), FIELD_RELEASE)
                    self.assertNotEqual(row['nodes']['A'], row['nodes']['B'])
                    self.assertNotEqual(row['aliases']['A'], row['aliases']['B'])
                    self.assertLessEqual(.23, row['written'])
                    self.assertLessEqual(row['written'], .25)
                    original = legacy[row['width'], row['direction']]
                    if original:
                        self.assertEqual(row['direct'], original)
                    else:
                        # The tessellated path spans the gap between the contact faces.
                        self.assertAlmostEqual(row['written'], row['gap_ohms'], places=12)
                    if row['width'] == 4000:
                        square[row['direction']] = row['written']
                else:
                    self.assertIsNone(row['request_version'])
                    if row['width'] == 4000 and row['direction'] == 'bottom/top':
                        self.assertEqual(row['written'], 0.)
                        self.assertEqual(row['aliases']['A'], row['aliases']['B'])
        self.assertLessEqual(abs(square['bottom/top']/square['left/right'] - 1), .05)
