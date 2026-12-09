# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise device boundaries from drawn dimensions through circuit observables."""
from collections import Counter
from hashlib import sha256
from itertools import product
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.contract_core import ContractResult, EvidenceError, verify_pinned_report
from checks.examples.conditions import selection
from checks.models.hvt import criteria as hvt
from checks.models.thkox import ac_criteria, ac_grid
from checks.pcells.inductor import samples
from examples.analog.ldo import bench as ldo, generate as regulator
from examples.analog.sim import netlist
from examples.inductor.coupon import generate as coupons
from examples.inductor.tank import bench as tank
from generators.klayout import netlist_ref
from generators.pcells.inductor import ind_spiral
from generators.pcells.mos import mos
from generators.pcells.tapvia import Inputs, ROOT, guard_ring
from generators.pcells.thkox import thkox
from generators.symbols import schematic
from models.fit.thkox.ac13 import records
from models.passive import varactor
from models.passive.generate import Inputs as PassiveInputs
from tools import boundary_fuzzer
from tools._receipt_io import canonical, stage_output, write_private_file
from tools.strict_io import parse_strict_json, safe_path


def dimension_spec(contract_path, dimensions):
    """Fuzz a schematic instance bound to the bytes of its device declaration."""
    declaration = (ROOT / contract_path).read_bytes()

    def build(root):
        source = root / 'instance' / 'dimensions.json'
        source.parent.mkdir()
        source.write_bytes(canonical(dict(dimensions, contract_sha256=sha256(declaration).hexdigest())))
        return boundary_fuzzer.BoundaryFixture(source, root / 'validated')

    def verify(fixture):
        try:
            raw = safe_path(fixture.input).read_bytes()
            values = parse_strict_json(raw, 'dimensions')
            if canonical(values) != raw:
                raise ValueError('noncanonical dimensions')
            contract = verify_pinned_report(declaration, values.pop('contract_sha256'), {})
            schematic.validated_values(contract, values)
            with stage_output(fixture.output) as stage:
                write_private_file(stage / 'dimensions.json', canonical({contract['name']: values}))
        except (ValueError, EvidenceError, FileExistsError) as error:
            return ContractResult(2, 'invalid_instance', (str(error),), {})
        return 0

    return boundary_fuzzer.ContractSpec(
        build, verify, {
            'duplicate_json_key': "duplicate key 'NF'",
            'json_nan_constant': 'non-standard constant NaN',
            'json_infinity_constant': 'non-standard constant Infinity',
            'json_float_overflow_1e999': 'non-finite number 1e999',
            'bool_for_int_field': 'non-numeric parameter',
            'missing_required_field': 'parameter mismatch',
            'unexpected_extra_field': 'parameter mismatch',
            'stale_sha256_digest': 'SHA-256 does not match',
            'symlink_input_leaf': r'Unsafe path component: .*dimensions\.json$',
            'symlink_input_parent': r'Unsafe path component: .*instance$',
            'dangling_symlink_output': r'Symlink in artifact path: .*validated$',
            'existing_output_clobber': 'Output already exists',
            'world_writable_parent_0777': 'Unsafe receipt parent owner or mode',
            'non_canonical_receipt_bytes': 'noncanonical dimensions',
        },
        integer_field=('NF',), number_field=('W',), required_field=('L',),
        digest_field=('contract_sha256',), directory_output=True,
    )


class DeviceBoundaries(unittest.TestCase):
    def test_device_instance_faults(self):
        for path, values in (
                ('devices/var_nmos.json', dict(W=90, L=50, NF=1)),
                ('devices/thkox/nfet_thkox.json', dict(W=1002.5, L=180, NF=1, M=1)),
                ('devices/thkox/pfet_thkox.json', dict(W=1250, L=1800, NF=1, M=1))):
            with self.subTest(path=path):
                self.assertEqual(boundary_fuzzer.run(dimension_spec(path, values)), 14)

    def test_hvt_fingers_and_body_well(self):
        layers = Inputs().layers
        for device, well in (('nfet_hvt', 'pwell'), ('pfet_hvt', 'nwell')):
            for width, length, fingers in ((90, 50, 1), (1002.5, 180, 3), (20000, 20000, 64)):
                with self.subTest(device=device, width=width, length=length, fingers=fingers):
                    cell = mos(device, W=width, L=length, NF=fingers, M=1)
                    counts = Counter(rect.layer for rect in cell.rectangles)
                    self.assertEqual(counts[layers['vth']['gds_layer']], fingers)
                    self.assertEqual(counts[layers['vtg']['gds_layer']], 0)
                    body, = cell.terminals['B']
                    self.assertEqual(body.layer, layers[well]['gds_layer'])
            for change in (dict(W=89), dict(L=51), dict(NF=True), dict(M=0)):
                with self.subTest(device=device, change=change), self.assertRaises(ValueError):
                    mos(device, **(dict(W=90, L=50, NF=1, M=1) | change))

    def test_target_derivations_and_default_start_replay(self):
        for polarity in ('nmos', 'pmos'):
            with self.subTest(polarity=polarity):
                target = hvt.load_fit_target(polarity, Path('models/targets/hvt') / f'{polarity}.json')
                parents = json.loads((ROOT / 'models/targets' / f'{polarity}.json').read_bytes())
                hvt.verify_derivations(target, polarity, parents)
                target['common_conditions']['supply_V'] = 1.8
                with self.assertRaisesRegex(ValueError, 'nominal bias'):
                    hvt.verify_derivations(target, polarity, parents)
                fit = records.verified(polarity[0])
                self.assertEqual(fit['holdout']['evaluations'], 1)
                self.assertEqual(fit['chosen']['polarity'], polarity[0])

    def test_thick_oxide_strap_and_discrete_lengths(self):
        metal = Inputs().layers['metal1']['gds_layer']
        for device, length, width in product(
                ('nfet_thkox', 'pfet_thkox'), (180, 1800), (1000, 1002.5, 1250)):
            with self.subTest(device=device, length=length, width=width):
                values = dict(W=width, L=length, NF=1, M=1)
                tied = thkox(device, **values)
                separate = thkox(device, body='separate', **values)
                self.assertEqual(tied.terminals, separate.terminals)
                self.assertEqual(set(tied.terminals), set('DGSB'))
                self.assertEqual(tied.rectangles[:-1], separate.rectangles)
                strap = tied.rectangles[-1]
                self.assertEqual(strap.layer, metal)
                for pin in ('S', 'B'):
                    pad, = tied.terminals[pin]
                    self.assertLess(max(strap.x1, pad.x1), min(strap.x2, pad.x2))
                    self.assertLess(max(strap.y1, pad.y1), min(strap.y2, pad.y2))
                with self.assertRaisesRegex(ValueError, 'length'):
                    thkox(device, **(values | {'L': 185}))

    def test_loaded_ac_current_and_admittance_at_both_polarities(self):
        points = ac_grid.read_grid()
        residuals = dict.fromkeys('DGSB', 0.)
        for polarity, sign in (('n', 1), ('p', -1)):
            for hz in (100_000, 300_000, 1_000_000):
                with self.subTest(polarity=polarity, hz=hz):
                    point = next(p for p in points if p.comparison_key.wrapper == f'{polarity}fet_thkox_x'
                                 and p.comparison_key.frequency_Hz == hz and p.N > 1)
                    current = sign * point.comparison_key.total_uA * 1e-6 / point.N
                    self.assertTrue(ac_criteria.bias_residual_ok(point, current, residuals))
                    self.assertFalse(ac_criteria.bias_residual_ok(point, -current, residuals))
                    self.assertFalse(ac_criteria.bias_residual_ok(point, current, residuals | {'B': .01}))
                    load = complex(1 / point.drain_load.resistance_ohm,
                                   math.tau * hz * float(point.drain_load.capacitance_F))
                    intrinsic = 1.3e-3 + 2e-7j
                    self.assertAlmostEqual(ac_criteria.deembed_gds(point, intrinsic + load, load),
                                           intrinsic.real, places=14)
                    with self.assertRaisesRegex(ac_criteria.Refusal, 'metered drain load'):
                        ac_criteria.deembed_gds(point, intrinsic + load, load.conjugate())

    def test_guard_ring_contacts_surround_an_empty_opening(self):
        inputs = Inputs()
        for kind, well in (('ptap', 'pwell'), ('ntap', 'nwell')):
            with self.subTest(kind=kind):
                ring = guard_ring(kind=kind, inner_W=1000, inner_L=1500, ring_width=300)
                names = {layer['gds_layer']: name for name, layer in inputs.layers.items()}
                counts = Counter(names[r.layer] for r in ring)
                self.assertEqual((counts[well], counts['metal1'], counts['contact']), (1, 4, 4))
                for rect in ring:
                    if names[rect.layer] != well:
                        self.assertTrue(rect.x2 <= 0 or rect.x1 * inputs.dbu_nm >= 1000
                                        or rect.y2 <= 0 or rect.y1 * inputs.dbu_nm >= 1500)


class PassiveAndCircuitSmoke(unittest.TestCase):
    def test_passive_lvs_reference_preserves_pins_and_rejects_bad_geometry(self):
        cases = (
            ('var_nmos', {'G': 'drive', 'NW': 'well'}, 'W=1000 L=1000',
             'NF=2', 'NF=1.5', 'NOT_INTEGER'),
            ('ind_spiral', {'A': 'outer', 'B': 'inner'}, 'DOUT=30000 W=800 N=2',
             'S=802.5', 'S=12000', 'IND_INNER_CLEARANCE'),
        )
        for device, terminals, fixed, good, bad, reason in cases:
            with self.subTest(device=device):
                nets = ' '.join(terminals.values())
                deck = f'.subckt TOP {nets}\nX1 {nets} {device} {fixed} {good}\n.ends TOP\n'
                reference, ignored = netlist_ref.parse(deck, 'TOP')
                self.assertEqual(ignored, [])
                instance, = reference['devices']
                self.assertEqual(instance['device'], device)
                self.assertEqual(instance['terminals'], terminals)
                with self.assertRaisesRegex(ValueError, reason):
                    netlist_ref.parse(deck.replace(good, bad), 'TOP')

    def test_coupon_planes_and_elbow_resistance(self):
        inputs = Inputs()
        cut_nm = inputs.value('cut_size', 'via9') * inputs.dbu_nm
        layouts = coupons.nominal_coupons(cut_nm)
        stack = json.loads((ROOT / 'tech/stack.json').read_bytes())
        counts = {}
        for name, metals, cuts in (('bend', ('metal10', 'metal10'), 0),
                                   ('spiral', ('metal10', 'metal9'), 1)):
            with self.subTest(coupon=name):
                mask, paths = layouts[name]
                self.assertEqual(tuple(layer for layer, box in mask['ports']), metals)
                self.assertEqual(len(mask['layers'].get('via9', ())), cuts)
                counts[name] = coupons.squares_count(paths, cuts, stack)
        bend = dict(squares_count=counts['bend'], native_ohm=1.5115888308335965)
        for measured, accepted in ((2.921122, True), (2.909533, False)):
            with self.subTest(measured=measured):
                spiral = dict(squares_count=counts['spiral'], native_ohm=measured)
                prediction, issue = coupons.compare_elbow_transfer(bend, spiral)
                self.assertAlmostEqual(prediction['predicted_ohm'], 2.921122, places=6)
                self.assertEqual(issue is None, accepted)

    def test_spiral_views_agree_at_coupled_domain_edges(self):
        data = PassiveInputs()
        contract = data.contracts['ind_spiral']
        layers = Inputs().layers
        for row in samples():
            values = row.parameters
            with self.subTest(sample=row.name):
                if row.reason:
                    with self.assertRaises(ValueError):
                        data.validate('ind_spiral', values)
                    with self.assertRaises(ValueError):
                        schematic.validated_values(contract, values)
                else:
                    data.validate('ind_spiral', values)
                    schematic.validated_values(contract, values)
                    coil = ind_spiral(**values)
                    self.assertEqual(len(coil.segments), 4 * values['N'] + 1)
                    for pin, layer in (('A', 'metal10'), ('B', 'metal9')):
                        pad, = coil.terminals[pin]
                        self.assertEqual(pad.layer, layers[layer]['gds_layer'])

    def test_tank_complex_impedance_and_ringdown(self):
        coil = tank.RLC(2., 1e-8, 2e-12)
        for hz in (coil.f0 / 2, coil.f0, 2 * coil.f0):
            with self.subTest(hz=hz):
                omega = 2 * math.pi * hz
                expected = 1 / (1 / (coil.r + 1j * omega * coil.l) + 1j * omega * coil.c)
                self.assertLess(abs(coil.impedance(hz) / expected - 1), 1e-12)
        ring = list(enumerate((0, 4, 0, 2, 0, 1, 0)))
        self.assertEqual(tank.ringdown(ring, 1), (2, 2 / math.log(2)))
        for voltages, reason in (((0, 2, 0), 'Fewer than two'), ((0, 1, 0, 2, 0), 'did not decay')):
            with self.subTest(voltages=voltages), self.assertRaisesRegex(ValueError, reason):
                tank.ringdown(list(enumerate(voltages)), 0)

    def test_varactor_capacitance_is_the_charge_derivative(self):
        for temperature, corner, bias in product((-40, 27, 125), ('ss', 'tt', 'ff'), (-2, 0, 1)):
            with self.subTest(temperature=temperature, corner=corner, bias=bias):
                cap = varactor.capacitor(temperature, corner)
                step = 1e-6
                slope = (varactor.charge_density(cap, bias + step)
                         - varactor.charge_density(cap, bias - step)) / (2 * step)
                expected = cap.point(bias)['capacitance_f_m2']
                self.assertGreater(expected, 0)
                self.assertLess(abs(slope / expected - 1), 2e-5)

    def test_regulator_views_and_condition_boundaries(self):
        spec = ldo.load_spec()
        design = regulator.load_design(regulator.DESIGN, spec)
        circuit = netlist.render(design)
        reference = selection.validate_circuit(circuit)
        self.assertEqual(len(reference['devices']), len(design['devices']))
        for corner, temp, rc in (('tt', 27, 'typ'), ('ss', 125, 'high'), ('ff', -40, 'low')):
            with self.subTest(corner=corner):
                self.assertIsNone(ldo.select_case(spec, 'schematic', corner, temp).routed_rc)
                self.assertEqual(ldo.select_case(spec, 'extracted', corner, temp, rc).routed_rc, rc)
                with self.assertRaisesRegex(ValueError, 'expected routed RC'):
                    ldo.select_case(spec, 'extracted', corner, temp)
        for directive, diagnostic in (('.temp 27', 'CIRCUIT_TEMPERATURE'),
                                     ('.lib foo ss', 'CIRCUIT_LIBRARY_SELECTOR')):
            with self.subTest(directive=directive), self.assertRaisesRegex(ValueError, diagnostic):
                selection.validate_circuit(directive + '\n' + circuit)
        with TemporaryDirectory() as work:
            path = Path(work) / 'design.json'
            design['pins'].reverse()
            path.write_bytes(canonical(design))
            with self.assertRaisesRegex(ValueError, 'ordered ports'):
                regulator.load_design(path, spec)
