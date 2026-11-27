# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast checks of the thick-oxide declaration, fixture and loaded scorers."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from checks.models.thkox import bench, criteria, installed, loaded, loaded_controls
from checks.models.thkox import loaded_bench as fixture
from checks.schematic import installed as schematic_install
from checks.schematic import thkox as schematic
from models.fit import limits
from models.fit.thkox import inputs

ROOT = Path(__file__).resolve().parents[1]


class SchematicRangeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        relative = Path(loaded.DECLARATION)
        self.original = (ROOT / relative).read_bytes()
        source = root / relative
        source.parent.mkdir(parents=True)
        source.write_bytes(self.original)
        self.installed_path = root / 'build/pdk' / relative
        self.installed_path.parent.mkdir(parents=True)
        self.installed_path.write_bytes(self.original)

        self.io = Mock()
        self.native = self.io.native
        self.native.pdk = root / 'private/zpdk45'
        self.native.generated = root / 'generated'
        self.native.generated.mkdir()
        self.native.netlist_file.side_effect = RuntimeError('first IO netlist reached')
        self.io.render.return_value = ''
        self.enterContext(patch.object(schematic, 'ROOT', root))
        self.enterContext(patch.object(schematic.schematic, 'schematic', self.io.render))
        self.enterContext(patch.object(bench, 'measure', self.io.measure))
        self.enterContext(patch.object(loaded, 'output_state', self.io.score))

    def assert_io_refused(self, diagnostic):
        try:
            with self.assertRaises(AssertionError) as raised:
                schematic.run(self.native)
            self.assertEqual(str(raised.exception), diagnostic)
        finally:
            self.assertEqual(self.io.mock_calls, [], 'IO work started before refusal')

    def test_stale_installed_range_refuses_before_io_work(self):
        stale = self.original.replace(b'"VSB_V": [0, 0.65]', b'"VSB_V": [0, 0.70]')
        self.installed_path.write_bytes(stale)
        contracts = {p: inputs.contract(p) for p in 'np'}
        accepted = loaded.read_range(self.installed_path, contracts)
        self.assertEqual(accepted['devices']['nfet_thkox']['VSB_V'], [0, .70])
        self.assert_io_refused('Installed kit file differs from source: build/pdk/devices/thkox/loaded_range.json')
        self.installed_path.write_bytes(self.original)
        self.assert_first_io_netlist()

    def test_missing_installed_range_refuses_before_io_work(self):
        self.installed_path.unlink()
        self.assert_io_refused('Missing installed kit file: build/pdk/devices/thkox/loaded_range.json')

    def assert_first_io_netlist(self):
        with self.assertRaisesRegex(RuntimeError, 'first IO netlist reached'):
            schematic.run(self.native)
        self.native.netlist_file.assert_called_once_with(self.native.generated / 'thkox-0.sch', 'thkox-0')

    def test_staged_range_remains_readable_after_installed_file_is_removed(self):
        validate_file = schematic_install.validate_file

        def stage_then_remove(*args, **kwargs):
            validate_file(*args, **kwargs)
            self.installed_path.unlink()

        with patch.object(schematic_install, 'validate_file', side_effect=stage_then_remove) as validator:
            self.assert_first_io_netlist()
            self.assertFalse(self.installed_path.exists())

            # Exercise the real loaded reader with the private kit from the IO run.
            self.native.netlist.side_effect = RuntimeError('loaded range parsed')
            with patch.object(loaded, 'read_range', wraps=loaded.read_range) as reader:
                with self.assertRaisesRegex(RuntimeError, 'loaded range parsed'):
                    schematic.run_loaded(self.native, {})
            validator.assert_called_once()

        staged = self.native.pdk / loaded.DECLARATION
        reader.assert_called_once_with(staged, {p: inputs.contract(p) for p in 'np'})
        self.assertEqual(staged.read_bytes(), self.original)
        self.native.netlist.assert_called_once()


class LoadedThickOxideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contracts = {p: inputs.contract(p) for p in 'np'}
        cls.document = loaded.read_range(ROOT / loaded.DECLARATION, cls.contracts)
        cls.ranges = cls.document['devices']
        cls.fits = {p: criteria.fit_rows(json.loads(inputs.verified(p)[inputs.frozen(p)[0]])) for p in 'np'}

    def test_declaration_extends_both_frozen_benches(self):
        expected = {'nfet_thkox': {'VSB_V': [0, .65], 'VGB_V': [0, 1.8], 'VDB_V': [0, 1.8]},
                    'pfet_thkox': {'VSB_V': [-.75, 0], 'VGB_V': [-1.8, 0], 'VDB_V': [-1.8, 0]}}
        self.assertEqual(self.document, dict(schema_version=1, mode='loaded settled DC', devices=expected))
        self.assertTrue(all(c['bench']['mode'] == 'unloaded settled DC' for c in self.contracts.values()))
        gate = 'VGB_V'
        for mutation in ([0, 1.81], [-.01, 1.8], [0, True], [0]):
            invalid = deepcopy(self.document)
            invalid['devices']['nfet_thkox'][gate] = mutation
            path = Mock(read_bytes=Mock(return_value=json.dumps(invalid).encode()))
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'number|bounds|interval'):
                loaded.read_range(path, self.contracts)
        for bad_endpoint in (.651, .64):
            invalid = deepcopy(self.document)
            invalid['devices']['nfet_thkox']['VSB_V'][1] = bad_endpoint
            path = Mock(read_bytes=Mock(return_value=json.dumps(invalid).encode()))
            with self.assertRaisesRegex(ValueError, 'off the sweep grid'):
                loaded.read_range(path, self.contracts)

    def test_missing_declaration_has_a_range_diagnostic(self):
        path = Mock(read_bytes=Mock(side_effect=FileNotFoundError('missing declaration')))
        with self.assertRaisesRegex(ValueError, 'cannot read loaded range declaration'):
            loaded.read_range(path, self.contracts)

    def test_declaration_rejects_invalid_schema_and_device_inventory(self):
        missing, extra, nonfinite = (deepcopy(self.document) for _ in range(3))
        del missing['devices']['nfet_thkox']
        extra['devices']['other'] = extra['devices']['pfet_thkox']
        nonfinite['devices']['pfet_thkox']['VSB_V'][0] = float('nan')
        cases = [
            (missing, 'must cover both installed devices'),
            (extra, 'must cover both installed devices'),
            (dict(self.document, schema_version=2), 'expected the loaded settled DC declaration'),
            (dict(self.document, schema_version=True), 'expected the loaded settled DC declaration'),
            (nonfinite, 'pfet_thkox: invalid VSB_V bounds: finite observation required'),
            ([self.document], 'must be a JSON object'),
        ]
        for document, diagnostic in cases:
            path = Mock(read_bytes=Mock(return_value=json.dumps(document).encode()))
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(ValueError, diagnostic):
                loaded.read_range(path, self.contracts)

    def test_loaded_circuit_connects_latch_to_steering_and_drops_only_termination(self):
        for drive in (0, 1):
            circuit = fixture.output_circuit([], self.contracts, drive)
            no_load = fixture.output_circuit([], self.contracts, drive, termination=False)
            self.assertEqual(set(circuit.lines) - set(no_load.lines), {'r100 r100_sense clk_minus 100'})
            self.assertFalse(set(no_load.lines) - set(circuit.lines))
            self.assertEqual(circuit.branches['vr100'], ('clk_plus', 'clk_minus'))
            for side, other, gate in [('plus', 'minus', 'drive'), ('minus', 'plus', 'complement')]:
                latch, buffer, pad = (f'{node}_{side}' for node in ('latch', 'buffer', 'pad'))
                self.assertEqual(circuit.banks[f'latch_n_{side}'].nets, (latch, gate, '0', '0'))
                self.assertEqual(circuit.banks[f'latch_p_{side}'].nets, (latch, f'latch_{other}', 'raw', 'raw'))
                self.assertEqual(circuit.banks[f'latch_n_{side}'].count, 8)
                self.assertEqual(circuit.banks[f'latch_p_{side}'].count, 1)
                self.assertEqual(circuit.banks[f'buffer_n_{side}'].nets, (buffer, latch, '0', '0'))
                self.assertEqual(circuit.banks[f'buffer_p_{side}'].nets, (buffer, latch, 'raw', 'raw'))
                self.assertEqual(circuit.banks[f'buffer_n_{side}'].count, 2)
                self.assertEqual(circuit.banks[f'buffer_p_{side}'].count, 2)
                self.assertEqual(circuit.banks[f'steer_n_{side}'].nets, (pad, buffer, 'sink', '0'))
                self.assertEqual(circuit.banks[f'steer_p_{side}'].nets, (pad, buffer, 'feed', 'raw'))
                self.assertEqual(circuit.banks[f'steer_n_{side}'].count, 64)
                self.assertEqual(circuit.banks[f'steer_p_{side}'].count, 64)
                self.assertIn(f'rarm_{side} rarm_{side}_sense arm 500', circuit.lines)
                self.assertEqual({branch for branch, ends in circuit.branches.items() if latch in ends},
                                 {f'vlatch_n_{side}_d', f'vlatch_p_{side}_d', f'vlatch_p_{other}_g',
                                  f'vbuffer_n_{side}_g', f'vbuffer_p_{side}_g'})
            self.assertIn(f'einput drive 0 core 0 {drive}', circuit.lines)
            self.assertIn('ecomplement complement 0 core drive 1', circuit.lines)
            self.assertIn('gref_n gref_n_sense ref_n core 0 3.4375e-05', circuit.lines)
            self.assertIn('gref_p gref_p_sense 0 core 0 3.4375e-05', circuit.lines)
            for polarity in 'np':
                self.assertEqual(circuit.banks['mirror_' + polarity].count, 128)
            instances = [line.split() for line in circuit.lines if line.startswith('x')]
            self.assertEqual(len(instances), sum(bank.count for bank in circuit.banks.values()))
            self.assertEqual(len(instances), len({instance[0] for instance in instances}))
            self.assertEqual({tuple(instance[5:]) for instance in instances}, {
                ('nfet_thkox_x', 'w=1250n', 'l=180n', 'nf=1', 'm=1'),
                ('pfet_thkox_x', 'w=1250n', 'l=180n', 'nf=1', 'm=1'),
            })

    def test_loaded_fixture_uses_each_contracts_widest_short_device(self):
        contracts = deepcopy(self.contracts)
        parameters = contracts['p']['parameters']
        parameters['W']['max'] = 1200
        parameters['L']['values'] = [1800, 185]
        circuit = fixture.output_circuit([], contracts, 0)
        self.assertEqual({(b.width, b.length) for b in circuit.banks.values()
                          if b.contract is contracts['p']}, {(1200, 185)})
        coupon = fixture.bias_circuit([], contracts['p'], 0, -.1, -.5)
        dut = coupon.banks['dut']
        self.assertEqual((dut.width, dut.length), (1200, 185))

    def test_loaded_schematic_binds_native_calls_to_the_metered_banks(self):
        library_dir = Path('libs')
        selectors = ['.lib libs/zpdk45_thkox.lib tt', '.lib libs/zpdk45_mc.lib tt', '.lib libs/zpdk45_hvt_x.lib tt']
        instances = [
            f"Xsteer_{p}_{side} pad_{side} buffer_{side} {source} {body} {p}fet_thkox_x "
            "w='1250*1*1e-9' l='180*1e-9' nf=1 m=1"
            for p, source, body in [('n', 'sink', 'vss'), ('p', 'feed', 'raw')]
            for side in ('plus', 'minus')
        ]
        baseline = '\n'.join([*instances, *selectors, '.end'])
        sizes = {p: (1250, 180) for p in 'np'}
        calls, libs = schematic.check_loaded_wiring(baseline, library_dir, sizes)
        self.assertEqual(list(calls.values()), instances)
        self.assertEqual(libs, selectors)
        circuit = fixture.output_circuit([], self.contracts, 0)
        meters = [line for line in circuit.lines if line.startswith('vsteer_')]
        schematic.use_symbol_calls(circuit, calls, libs)
        self.assertEqual([line for line in circuit.lines if line.startswith('vsteer_')], meters)
        self.assertEqual([line for line in circuit.lines if line.startswith('.lib ')], selectors)
        for p in 'np':
            for side in ('plus', 'minus'):
                name = f'steer_{p}_{side}'
                self.assertIn(calls['X' + name], circuit.lines)
                self.assertEqual(sum(line.startswith('x') and line.endswith(f' schematic_{name}')
                                     for line in circuit.lines), 64)
        for before, after, reason in (
            ('feed raw pfet', 'feed core pfet', 'steer_p_plus: body_rail: B is on core, expected raw'),
            ('feed raw pfet', 'raw feed pfet', 'steer_p_plus: ordered D/G/S/B mismatch'),
            ('sink vss nfet', 'feed vss nfet', 'steer_n_plus: ordered D/G/S/B mismatch'),
            ('nf=1', 'nf=2', 'w/l/nf/m mismatch'),
            ('thkox.lib tt', 'thkox.lib ss', 'selector mismatch'),
        ):
            with self.subTest(fault=after), self.assertRaisesRegex(ValueError, reason):
                schematic.check_loaded_wiring(baseline.replace(before, after, 1), library_dir, sizes)

    def test_loaded_schematic_compares_voltages_and_currents_at_solver_tolerances(self):
        baseline = {'v(raw)': 1.8, 'v(vss)': 0, 'i(vraw)': .004, 'i(vcore)': 0}
        close = {'v(raw)': 1.801, 'v(vss)': 5e-7, 'i(vraw)': .004003, 'i(vcore)': 5e-13}
        residuals = schematic.compare_operating_points(baseline, close, 'drive-0')
        self.assertAlmostEqual(residuals['voltage_V'], .001)
        self.assertAlmostEqual(residuals['current_A'], 3e-6)
        for vector, value in [('v(raw)', 1.802), ('v(vss)', 2e-6), ('i(vraw)', .004005), ('i(vcore)', 2e-12)]:
            with self.subTest(vector=vector), self.assertRaisesRegex(ValueError, 'operating-point mismatch'):
                schematic.compare_operating_points(baseline, {**close, vector: value}, 'drive-0')

    def test_loaded_schematic_narrows_only_pmos_lower_bound_in_both_states(self):
        original = deepcopy(self.document)
        narrowed = deepcopy(self.ranges)
        narrowed['pfet_thkox']['VSB_V'][0] = -.40
        rows = {(self.contracts[p]['name'], length): row for p in 'np'
                for row in self.fits[p][3:5] for length in row['condition']['L_nm']}
        points = [(fixture.output_circuit([], self.contracts, drive), {
            'n': self.device('n', vgs=0, vds=.1, vsb=.509)[1],
            'p': self.device('p', vgs=0, vds=-.1, vsb=vsb)[1],
        }) for drive, vsb in enumerate((-.501, -.502))]
        scored = []

        def score_steering(circuit, point, drive, ranges, rows, audit):
            self.assertIs(circuit, points[drive][0])
            self.assertIs(point, points[drive][1])
            scored.append((drive, deepcopy(ranges)))
            for name, (p, _) in schematic.STEERING.items():
                group = circuit.banks[name]
                model = group.contract['name']
                loaded.device_checks(group, point[p], f'drive-{drive}', audit,
                                     ranges[model], rows[model, group.length])

        with TemporaryDirectory() as work, patch.object(loaded, 'output_state', side_effect=score_steering):
            result = schematic.check_range_fault(Mock(work=Path(work)), self.document, self.contracts,
                                                 points, rows, 'p', -.40)

        self.assertEqual(self.document, original)
        self.assertEqual(scored, [(0, narrowed), (1, narrowed), (0, self.ranges), (1, self.ranges)])
        self.assertEqual(result['interval_V'], [-.40, 0])
        self.assertEqual([(f['state'], f['rule'], f['device']) for f in result['failures']], [
            ('drive-0', 'reverse_source', 'steer_p_plus'),
            ('drive-0', 'reverse_source', 'steer_p_minus'),
            ('drive-1', 'reverse_source', 'steer_p_plus'),
            ('drive-1', 'reverse_source', 'steer_p_minus'),
        ])

    def test_board_dc_network_reproduces_balanced_path_goals(self):
        board = fixture.BoardPath()
        circuit = fixture.output_circuit([], self.contracts, 0)
        cards = {line.split()[0]: line.split()[-1] for line in circuit.lines if line.startswith('r')}
        diff = .4
        term = diff / 100
        out_series = float(cards['rline_out_plus']) + float(cards['rline_out_minus'])
        in_series = float(cards['rline_in_plus']) + float(cards['rline_in_minus'])
        loop = float(cards['rloop_plus']) + float(cards['rloop_minus'])
        line_midpoint = diff + out_series * term
        line_current = term + line_midpoint / float(cards['rline_shunt'])
        land = line_midpoint + in_series * line_current
        pad = land + loop * line_current
        goal = board.goal()
        self.assertAlmostEqual(goal['differential_land_V'], land, places=12)
        self.assertAlmostEqual(goal['differential_pad_V'], pad, places=12)
        self.assertAlmostEqual(goal['diagonal_A'], line_current + pad / 1000, places=12)
        self.assertAlmostEqual(goal['differential_pad_V'], .401547, places=6)
        self.assertAlmostEqual(goal['diagonal_A'], .00441134, places=8)

    def device(self, polarity, *, vgs, vds, vsb=0, id_a=0, ib_a=0, length=180, width=1250):
        contract = self.contracts[polarity]
        rail = fixture.body_rail(contract)
        group = fixture.Bank('dut', contract, ('drain', 'gate', 'source', rail), width, length, 1)
        b = contract['bench']['source_and_body_V']
        source = b + vsb
        return group, dict(terminal_V=dict(D=source + vds, G=source + vgs, S=source, B=b),
                           nets=dict(zip('DGSB', group.nets, strict=True)),
                           per_unit_A=dict(ID_A=id_a, IG_A=0, IS_A=-id_a - ib_a, IB_A=ib_a))

    def score_device(self, group, readings, audit=None):
        if audit is None:
            audit = loaded.Audit()
        name, polarity = group.contract['name'], group.contract['polarity'][0]
        row, = (r for r in self.fits[polarity][3:] if group.length in r['condition']['L_nm'])
        observed = loaded.device_checks(group, readings, 'sample', audit, self.ranges[name], row)
        return observed, {failure['rule'] for failure in audit.failures}

    def test_signed_bias_bounds_include_off_gate_and_reverse_endpoints(self):
        for p, sign, endpoint in [('n', 1, .65), ('p', -1, -.75)]:
            with self.subTest(polarity=p):
                args = dict(vgs=-endpoint, vds=sign*.1, vsb=endpoint, ib_a=-sign*1e-15)
                report, failed = self.score_device(*self.device(p, **args))
                self.assertEqual(failed, set())
                self.assertEqual(report['VGS_V'], -endpoint)
                self.assertEqual(report['VSB_V'], endpoint)
                self.assertEqual(report['VGB_V'], 0)
                for change, rule in [(dict(vsb=endpoint+sign*.001, vgs=-endpoint-sign*.001), 'reverse_source'),
                                     (dict(vgs=-endpoint-sign*.001), 'voltage_box'),
                                     (dict(vds=-sign*.001), 'voltage_box'),
                                     (dict(vds=sign*1.81, vsb=0, vgs=sign*.5), 'voltage_box'),
                                     (dict(vsb=-sign*.001, vgs=sign*.5), 'junction')]:
                    with self.subTest(change=change):
                        _, failed = self.score_device(*self.device(p, **(args | change)))
                        self.assertEqual(failed, {rule})
                _, failed = self.score_device(*self.device(p, **(args | dict(ib_a=sign*.99e-15))))
                self.assertFalse(failed)
                _, failed = self.score_device(*self.device(p, **(args | dict(ib_a=sign*1e-15))))
                self.assertEqual(failed, {'leakage_sign'})

    def test_body_referred_voltage_controls_report_only_the_exceeded_limit(self):
        for p, sign in [('n', 1), ('p', -1)]:
            axis = fixture.reverse_axis(self.ranges[self.contracts[p]['name']])
            endpoint = float(axis[-1])
            cases = [('VGB_V', float(axis[6]), sign * 1.51, sign * .1, .01),
                     ('VDB_V', endpoint, sign * .5, sign * 1.85 - endpoint, .05)]
            for limit, vsb, vgs, vds, excess in cases:
                with self.subTest(polarity=p, limit=limit):
                    device = self.device(p, vsb=vsb, vgs=vgs, vds=vds)
                    control = loaded_controls.isolated(limit, 'voltage_box', lambda audit:
                                                       self.score_device(*device, audit=audit))
                    failure, = control['detected']
                    self.assertEqual(failure['measured']['limit'], limit)
                    self.assertAlmostEqual(failure['residual'], excess)

    def test_drawn_width_scales_signed_full_and_partial_drive_checks(self):
        width = 1072.5
        for p, sign in [('n', 1), ('p', -1)]:
            for row in self.fits[p][3:]:
                length, = row['condition']['L_nm']
                vgs, vds = (row['condition'][key] for key in ('VGS_V', 'VDS_V'))
                lo, hi = sorted(abs(row['tolerance'][k]) * width * 1e-9 for k in ('min', 'max'))
                for gate, current, rules in [(vgs, sign*(lo + hi)/2, set()),
                                             (vgs, sign*lo/2, {'full_drive_band'}),
                                             (sign*.6, sign*lo/2, set()),
                                             (sign*.6, sign*hi*1.01, {'drive_ceiling'}),
                                             (sign*.6, -sign*lo/2, {'drive_polarity'})]:
                    with self.subTest(p=p, length=length, gate=gate, id=current):
                        _, failed = self.score_device(*self.device(p, vgs=gate, vds=vds, length=length,
                                                                   width=width, id_a=current))
                        self.assertEqual(failed, rules)

    def test_sweep_has_inclusive_bias_axis_and_signed_gate_inside_body_rails(self):
        for p, sign, count in [('n', 1, 14), ('p', -1, 16)]:
            contract = self.contracts[p]
            bounds = self.ranges[contract['name']]
            axis = fixture.reverse_axis(bounds)
            self.assertEqual(axis, [sign * i * Decimal('.05') for i in range(count)])
            for width in installed.widths(contract):
                for row in self.fits[p][1:3]:
                    condition = row['condition']
                    length, = condition['L_nm']
                    circuit, analyses = fixture.transfer_circuit([], contract, width, length, condition,
                                                                 bounds, axis)
                    self.assertEqual(circuit.banks['dut'].width, width)
                    self.assertEqual(circuit.banks['dut'].length, length)
                    self.assertIn(f"vdrain drain source {sign*.1}", circuit.lines)
                    for vsb, (_, commands, points) in zip(axis, analyses, strict=True):
                        self.assertEqual(commands[0], f'alter vsource {vsb:f}')
                        gate, step = map(Decimal, commands[1].split()[-2:])
                        self.assertEqual(vsb + gate, Decimal('1.8') * sign)
                        self.assertEqual(points, 1 + int(gate / step))

    def test_each_threshold_step_must_rise_even_when_endpoints_do(self):
        for p, sign in [('n', 1), ('p', -1)]:
            values = [sign * val for val in (.45, .475, .47, .50)]
            steps = [dict(state=f'VSB={i*.05*sign:g}', VSB_V=i*.05*sign, Vth_V=value)
                     for i, value in enumerate(values)]
            result = loaded_controls.isolated('interior', 'threshold_direction', lambda audit:
                                              loaded.threshold_direction(audit, p, steps))
            self.assertEqual(len(result['detected']), 1)
            self.assertEqual(result['detected'][0]['state'], steps[2]['state'])
            self.assertAlmostEqual(result['detected'][0]['residual'], -.005)

    def test_missing_and_nonfinite_solution_diagnostics_use_the_installed_reader(self):
        circuit = fixture.output_circuit([], self.contracts, 1)
        for diagnostic in ('op: missing observation', 'op[0]: missing or nonfinite observation'):
            with self.subTest(diagnostic=diagnostic), patch.object(bench, 'data', side_effect=ValueError(diagnostic)):
                result = loaded_controls.isolated('tables', 'observations', lambda audit:
                                                  list(loaded.score_receipt(circuit, loaded.OP, Path('.'), 0,
                                                                            'No. of Data Rows : 1', audit, 'negative')))
                self.assertEqual(result['detected'][0]['measured'], diagnostic)
                self.assertEqual(result['detected'][0]['state'], 'negative/op')

    def test_signed_termination_current_and_exact_kcl_budget(self):
        for current in (.004, -.004):
            audit = loaded.Audit()
            result = loaded.check_termination(audit, 'state', 100 * current, current)
            self.assertAlmostEqual(result['calculated_A'], current)
            self.assertEqual(audit.failures, [])
            rejected = loaded_controls.isolated('termination', 'termination', lambda audit:
                                                loaded.check_termination(audit, 'state', 100 * current, -current))
            self.assertAlmostEqual(rejected['detected'][0]['measured']['residual_A'], -2 * current)
        audit = loaded.Audit()
        trial = 1e-3
        limit = 1e-9 + 1e-4 * trial
        result = loaded.check_kcl(audit, 'node_kcl', 'state', 'pad', [trial, limit - trial])
        self.assertAlmostEqual(result['limit_A'], limit)
        self.assertEqual(audit.failures, [])
        loaded_controls.isolated('excess', 'node_kcl', lambda audit:
                                 loaded.check_kcl(audit, 'node_kcl', 'state', 'pad', [trial, 1.01*limit - trial]))

    def output_point(self, circuit, drive):
        high, low = ('minus', 'plus') if drive else ('plus', 'minus')
        volts = {'0': 0, 'raw': 1.8, 'celsius': 27, 'core': 1, 'drive': drive,
                 'complement': 1 - drive, 'arm': .850, 'ref_n': .55, 'ref_p': 1.25,
                 'sink': .5, 'feed': 1.3}
        reference = fixture.REFERENCE_A
        board = (.985975 - .628888) / 100
        source, sink = board + .000273330, board + .000443606
        currents = {'vraw': -source - 2 * reference, 'varm': source - sink, 'vr100': (-1)**drive * board,
                    'vgref_n': reference, 'vref_n_d': reference, 'vref_n_s': -reference,
                    'vgref_p': reference, 'vref_p_d': -reference, 'vref_p_s': reference,
                    'vmirror_n_d': sink, 'vmirror_n_s': -sink,
                    'vmirror_p_d': -source, 'vmirror_p_s': source,
                    f'vsteer_p_{high}_d': -source, f'vsteer_p_{high}_s': source,
                    f'vsteer_n_{low}_d': sink, f'vsteer_n_{low}_s': -sink}
        for side, pad, clk, arm, latch, buffer, flow in [
            (high, .986665, .985975, .000273330, 1.7, .01, board),
            (low, .628197, .628888, -.000443606, .1, 1.79, -board),
        ]:
            volts.update({f'pad_{side}': pad, f'land_{side}': pad, f'clk_{side}': clk,
                          f'latch_{side}': latch, f'buffer_{side}': buffer})
            currents[f'vrarm_{side}'] = arm
            for element in ('rloop', 'rline_in', 'rline_out'):
                currents[f'v{element}_{side}'] = flow
        for group in circuit.banks.values():
            volts.update({pin: volts[net] for pin, net in zip(group.pins.values(), group.nets, strict=True)})
        return {**{f'v({node})': volts.get(node, 0) for node in (*circuit.nodes, *volts)},
                **{f'i({branch})': currents.get(branch, 0) for branch in circuit.branches}}

    def test_output_state_checks_each_signed_arm_current(self):
        rows = {(self.contracts[p]['name'], length): row for p in 'np'
                for row in self.fits[p][3:5] for length in row['condition']['L_nm']}
        for drive, state, signed in [(0, 'positive', (.000273330, -.000443606)),
                                     (1, 'negative', (-.000443606, .000273330))]:
            circuit = fixture.output_circuit([], self.contracts, drive)
            point = self.output_point(circuit, drive)
            shifted = dict(point)
            for node in ('arm', 'pad_plus', 'pad_minus'):
                shifted[f'v({node})'] += .050
            for observation in (point, shifted):
                with self.subTest(drive=drive, arm=observation['v(arm)']):
                    audit = loaded.Audit()
                    result = loaded.output_state(circuit, observation, drive, self.ranges, rows, audit)
                    self.assertEqual(audit.failures, [])
                    self.assertEqual(result['state'], state)
                    self.assertEqual(result['held_input_V'], drive)
                    self.assertEqual(result['arm_V'], observation['v(arm)'])
                    for side, current in zip(('plus', 'minus'), signed, strict=True):
                        comparison = result['arm_currents'][side]
                        self.assertEqual(comparison['measured_A'], current)
                        self.assertAlmostEqual(comparison['calculated_A'], current, delta=1e-15)
                        self.assertAlmostEqual(comparison['residual_A'], 0, delta=1e-15)
                        self.assertAlmostEqual(comparison['limit_A'], 1e-9 + 1e-4 * abs(current), delta=1e-15)

            for side in ('plus', 'minus'):
                with self.subTest(drive=drive, damaged_pad=side):
                    key = f'v(pad_{side})'
                    damaged = {**point, key: point[key] + .010}
                    audit = loaded.Audit()
                    loaded.output_state(circuit, damaged, drive, self.ranges, rows, audit)
                    self.assertEqual([(f['rule'], f['state'], f['device']) for f in audit.failures],
                                     [('arm_current', state, 'rarm_' + side)])
                    failure, = audit.failures
                    self.assertAlmostEqual(failure['measured']['residual_A'], -20e-6, delta=1e-15)
                    self.assertGreater(failure['residual'], 0)

    def test_latch_limits_are_independent_in_both_states(self):
        for drive, low, high in [(0, 'minus', 'plus'), (1, 'plus', 'minus')]:
            nominal = {low: .18, high: 1.62}
            audit = loaded.Audit()
            loaded.check_latch(audit, 'state', nominal, drive)
            self.assertEqual(audit.failures, [])
            for rule, node, voltage, bank in [('latch_low', low, .5, 'latch_n_'),
                                              ('latch_high', high, 1.0, 'latch_p_')]:
                with self.subTest(drive=drive, rule=rule):
                    levels = {**nominal, node: voltage}
                    control = loaded_controls.isolated(rule, rule, lambda audit:
                                                       loaded.check_latch(audit, 'state', levels, drive))
                    failure, = control['detected']
                    self.assertEqual(failure['device'], bank + node)
                    self.assertGreater(failure['residual'], 0)
            loaded.check_latch(audit, 'state', {low: nominal[high], high: nominal[low]}, drive)
            self.assertEqual({f['rule'] for f in audit.failures}, {'latch_low', 'latch_high'})

    def test_output_polarity_control_can_return_without_a_swing(self):
        positive = dict(state='positive', differential_V=.4)
        negative = dict(state='negative', differential_V=-.4)
        audit = loaded.Audit()
        self.assertAlmostEqual(loaded.output_pair(audit, [positive, negative])['differential_swing_V'], .8)
        self.assertEqual(audit.failures, [])
        control = loaded_controls.isolated('polarity', 'output_polarity', lambda audit:
                                           self.assertEqual(loaded.output_pair(audit, [positive, positive]), {}))
        self.assertEqual(control['detected'][0]['measured'], [.4, .4])

    def test_output_reach_uses_signed_extrema_from_both_states(self):
        def state(n, p):
            return {'devices': {key: dict(model=self.contracts[key]['name'], VSB_V=voltage)
                                for key, voltage in [('n', n), ('p', p)]}}

        states = [state(.5082, -.5014), state(.5094, -.5002)]
        audit = loaded.Audit()
        self.assertEqual(loaded.check_output_reach(audit, states, self.contracts),
                         {'n': .5094, 'p': -.5014})
        self.assertEqual(audit.failures, [])

        for index, polarity, voltage in [(1, 'n', .5096), (0, 'p', -.5016)]:
            with self.subTest(polarity=polarity):
                changed = deepcopy(states)
                changed[index]['devices'][polarity]['VSB_V'] = voltage
                control = loaded_controls.isolated(polarity, 'loaded_vsb_reach', lambda audit:
                                                   loaded.check_output_reach(audit, changed, self.contracts))
                failure, = control['detected']
                self.assertEqual(failure['device'], self.contracts[polarity]['name'])
                self.assertEqual(failure['measured']['rounded_VSB_V'], round(voltage, 3))

    def test_limits_scope_reads_the_checked_reach(self):
        with patch.dict(loaded.LOADED_VSB_REACH_V, n=.510, p=-.502):
            self.assertIn('+0.510 V for nMOS and −0.502 V', limits.loaded_range_scope(('tied', 'separate'))[0])

    def test_stimulus_limits_each_reject_an_independent_deviation(self):
        for drive in (0, 1):
            nominal = dict(core_V=fixture.CORE_V, input_V=drive * fixture.CORE_V,
                           complement_V=(1 - drive) * fixture.CORE_V,
                           reference_n_A=fixture.REFERENCE_A, reference_p_A=fixture.REFERENCE_A)
            for field, delta in [('core_V', .01), ('input_V', .01), ('complement_V', .01),
                                 ('reference_n_A', 1e-8), ('reference_p_A', -1e-8)]:
                with self.subTest(drive=drive, field=field):
                    observed = {**nominal, field: nominal[field] + delta}
                    control = loaded_controls.isolated(field, 'stimulus', lambda audit:
                                                       loaded.check_stimulus(audit, 'state', observed, drive))
                    failure, = control['detected']
                    self.assertEqual({k for k, value in failure['residual'].items() if value}, {field})
                    self.assertAlmostEqual(failure['residual'][field], delta)
