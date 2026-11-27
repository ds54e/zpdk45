# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The public IO library, selector, discrete dimensions and DC observation path."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from checks.models.thkox import bench, installed, loaded, loaded_bench, loaded_controls
from checks.schematic.oracle import check_ranges
from generators.symbols import generate as symbols, schematic
from models.fit.thkox import inputs, library, nominal, records


class CoreSectionCurrentTests(unittest.TestCase):
    def setUp(self):
        mc = 'zpdk45_mc.lib'
        corner = 'zpdk45_corner.lib'
        self.tt, self.ss, self.ff_mc = (mc, 'tt'), (corner, 'ss'), (mc, 'ff_mc')
        self.rows = {
            (name, section): dict(library=name, section=section, nmos_ID_A=0.0004, pmos_ID_A=-0.0002,
                                 core_ID_A=0.0003)
            for name, sections in [(mc, ('tt', 'tt_mc', 'ss_mc', 'ff_mc', 'fs_mc', 'sf_mc')),
                                   (corner, ('ff', 'ss', 'fs', 'sf'))]
            for section in sections
        }
        self.rows[self.ss]['core_ID_A'] = 0.00025
        self.rows[self.ff_mc]['core_ID_A'] = 0.00035

    def test_core_section_witnesses(self):
        for key in (self.ss, self.ff_mc):
            with self.subTest(section=key):
                altered = deepcopy(self.rows)
                altered[key]['core_ID_A'] = self.rows[self.tt]['core_ID_A']
                self.assertEqual(installed.score_core_sections(altered.values()), [
                    f'{"/".join(key)}: inactive core witness (0.0003 A vs TT 0.0003 A)',
                ])
        self.assertEqual(installed.score_core_sections(self.rows.values()), [])

    def test_core_section_inventory(self):
        altered = self.rows.copy()
        removed = altered.pop(self.ff_mc)
        self.assertEqual(installed.score_core_sections(altered.values()), [
            'zpdk45_mc.lib/ff_mc: missing core section',
        ])
        misplaced = dict(removed, library='zpdk45_corner.lib')
        self.assertEqual(installed.score_core_sections([*altered.values(), misplaced]), [
            'zpdk45_mc.lib/ff_mc: missing core section',
            'zpdk45_corner.lib/ff_mc: unexpected core section',
        ])
        altered[self.ff_mc] = removed
        self.assertEqual(installed.score_core_sections(altered.values()), [])
        self.assertEqual(installed.score_core_sections([*altered.values(), removed]), [
            'zpdk45_mc.lib/ff_mc: duplicate core section',
        ])

    def test_core_section_nmos_comparison_and_current_validation(self):
        for name, value, diagnostic in [
            ('nmos_ID_A', 0.0008, 'nMOS IO current changed from TT 0.0004 A to 0.0008 A'),
            ('nmos_ID_A', -0.0004, 'nMOS IO current has wrong sign (-0.0004 A)'),
            ('pmos_ID_A', 0.0002, 'pMOS IO current has wrong sign (0.0002 A)'),
            ('core_ID_A', float('nan'), 'missing or nonfinite core_ID_A'),
        ]:
            with self.subTest(name=name, value=value):
                altered = deepcopy(self.rows)
                altered[self.ff_mc][name] = value
                self.assertEqual(installed.score_core_sections(altered.values()), ['zpdk45_mc.lib/ff_mc: ' + diagnostic])
        self.assertEqual(installed.score_core_sections(self.rows.values()), [])

    def test_core_section_pmos_control(self):
        original = deepcopy(self.rows)
        control = installed.pmos_section_control(self.rows.values())
        self.assertEqual(control, dict(
            library='zpdk45_mc.lib', section='ff_mc', polarity='pMOS', tt_ID_A=-0.0002, changed_ID_A=-0.0004,
            diagnostic='zpdk45_mc.lib/ff_mc: pMOS IO current changed from TT -0.0002 A to -0.0004 A',
        ))
        self.assertEqual(self.rows, original)
        self.assertEqual(installed.score_core_sections(self.rows.values()), [])


class InstalledThickOxideTests(unittest.TestCase):
    def test_library_contains_only_selected_and_fixed_bsim_parameters(self):
        text = library.render()
        path = inputs.ROOT / 'models/lib' / library.LIBRARY
        self.assertEqual(text.encode(), path.read_bytes())
        sections = symbols.library_interfaces(path)
        self.assertEqual(set(sections), {'tt'})
        self.assertFalse(sections['tt']['models'])
        self.assertEqual(set(sections['tt']['subckts']), {p+'fet_thkox_x' for p in 'np'})
        for p in 'np':
            record = records.decode((inputs.ROOT / f'models/fit/log/thkox/{p}/fit.yaml').read_bytes())
            name = record['model']
            body, = re.findall(r'^\.model ' + name + ' ' + p + r'mos \(\n(.*?)^\+ \)$', text, re.S | re.M)
            values = {k: float(v) for k, v in (line[2:].split('=') for line in body.splitlines())}
            self.assertEqual(values, dict(level=54, version=4.8, **record['fixed_inputs'], **record['selected_vector']))
            self.assertEqual(sections['tt']['subckts'][name+'_x'],
                             dict(pins=list('dgsb'), parameters=['w', 'l', 'nf', 'm']))

    def test_public_symbols_and_all_allowed_drawn_dimensions(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = symbols.generate(directory)
            self.assertEqual({p.name for p in dest.glob('*thkox*.sym')},
                             {'nfet_thkox.sym', 'pfet_thkox.sym', 'model_selector_zpdk45_thkox_tt.sym'})
            for p in 'np':
                c = inputs.contract(p)
                text = (dest / (c['name'] + '.sym')).read_text()
                check_ranges(text, c)
                self.assertIn(f"@pinlist {c['spice_wrapper']} w=", text)
                self.assertIn('zpdk45_L_values=180,1800\n', text)
                specs = symbols.specifications(c)
                w = specs['W']
                for length in specs['L']['values']:
                    for step in range(int((w['max'] - w['min']) / w['grid']) + 1):
                        point = dict(W=w['min'] + step*w['grid'], L=length, NF=1, M=1)
                        schematic.validated_values(c, point)
                for key, value in [('W', 997.5), ('W', 1252.5), ('W', 1001), ('L', 181),
                                   ('L', 182.5), ('NF', 1.5), ('M', 2), ('dummy', 1)]:
                    with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                        schematic.validated_values(c, {**point, key: value})

    def test_checked_deck_topology_and_sampling(self):
        for p, rail in [('n', 'ground'), ('p', 'VDDIO')]:
            contract = inputs.contract(p)
            sizes = installed.widths(contract)
            self.assertEqual(sizes, installed.widths(contract))
            self.assertEqual((min(sizes), max(sizes), len(set(sizes))), (1000, 1250, 5))
            self.assertTrue(all(Decimal(str(w)) % Decimal('2.5') == 0 for w in sizes))
            oxide = nominal.target(p)[0]
            lines = bench.circuit(contract, 1250, 1800, bench.libraries(Path('lib')))
            text = bench.deck(contract, lines, oxide)
            self.assertEqual(bench.terminal_nets(text, contract), dict(D='d', G='g', S=rail, B=rail))
            for bad in (text.replace('Xdut ', 'Mdut '), text.replace('d g s b ', 'g d s b ')):
                with self.assertRaises(ValueError):
                    bench.terminal_nets(bad, contract)
            self.assertEqual([len(points) for _, _, points in bench.sweeps(contract)], [181, 181, 1, 1])

    def test_missing_truncated_or_nonfinite_vectors_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            path = directory / 'output.dat'
            vectors = ['v(d)', 'i(vd)']
            with self.assertRaisesRegex(ValueError, 'missing observation'):
                list(bench.data(directory, 'output', vectors, 1))
            for contents in ['sweep v(d) i(vd)\n', 'sweep v(d) i(vs)\n0 0 1\n',
                             'sweep v(d) i(vd)\n0 0 nan\n', 'sweep v(d) i(vd)\n0 0\n']:
                path.write_text(contents)
                with self.assertRaisesRegex(ValueError, 'missing|nonfinite'):
                    list(bench.data(directory, 'output', vectors, 1))

    def test_loaded_source_reach_requires_a_solved_state(self):
        contracts = {p: inputs.contract(p) for p in 'np'}
        audit = loaded.Audit()

        self.assertEqual(loaded.check_output_reach(audit, [], contracts), {})
        self.assertEqual(audit.failures, [
            dict(rule='loaded_vsb_coverage', state='loaded output states', device='fixture',
                 measured=dict(states=0, minimum_states=1), residual=1),
        ])

    def test_loaded_source_reach_reports_both_missing_models_in_an_empty_drive(self):
        contracts = {p: inputs.contract(p) for p in 'np'}
        interior = {'n': .5082, 'p': -.5002}
        extrema = {'n': .5094, 'p': -.5014}
        for label in ('positive', None):
            with self.subTest(label=label):
                states = [dict(devices={p: dict(model=contracts[p]['name'], VSB_V=voltage)
                                        for p, voltage in voltages.items()})
                          for voltages in (interior, extrema)]
                states[1]['state'] = 'negative'
                if label is not None:
                    states[0]['state'] = label

                omitted = [dict(states[0], devices={}), states[1]]
                audit = loaded.Audit()
                self.assertEqual(loaded.check_output_reach(audit, omitted, contracts), {})
                self.assertCountEqual(audit.failures, [
                    dict(rule='loaded_vsb_coverage', state=label if label is not None else 0,
                         device=contract['name'], measured=dict(VSB_readings=0, minimum_readings=1),
                         residual=1)
                    for contract in contracts.values()
                ])

                audit = loaded.Audit()
                self.assertEqual(loaded.check_output_reach(audit, states, contracts), extrema)
                self.assertEqual(audit.failures, [])

    def test_loaded_source_reach_requires_each_model_in_each_state(self):
        contracts = {p: inputs.contract(p) for p in 'np'}
        extrema = {'n': .5094, 'p': -.5014}
        interior = {'n': .5082, 'p': -.5002}
        for missing, labels in [((0,), ('positive', 'negative')),
                                ((1,), ('positive', 'negative')),
                                ((0, 1), ('positive', 'negative')),
                                ((0, 1), (0, 1))]:
            for polarity in contracts:
                with self.subTest(missing=missing, labels=labels, polarity=polarity):
                    states = []
                    for index, label in enumerate(labels):
                        # A single-state omission leaves the original extremum in the other state.
                        voltages = interior if index == missing[0] else extrema
                        devices = {p: dict(model=contracts[p]['name'], VSB_V=voltage)
                                   for p, voltage in voltages.items()}
                        if index in missing:
                            del devices[polarity]
                        state = dict(devices=devices)
                        if isinstance(label, str):
                            state['state'] = label
                        states.append(state)

                    audit = loaded.Audit()
                    reach = loaded.check_output_reach(audit, states, contracts)
                    self.assertEqual(reach, {p: voltage for p, voltage in extrema.items() if p != polarity})
                    groups = [(f['rule'], f['state'], f['device']) for f in audit.failures]
                    device = contracts[polarity]['name']
                    self.assertEqual(groups, [('loaded_vsb_coverage', labels[i], device) for i in missing])

    def test_reverse_bias_coverage_requires_each_signed_endpoint(self):
        contracts = {p: inputs.contract(p) for p in 'np'}
        ranges = loaded.read_range(inputs.ROOT / loaded.DECLARATION, contracts)['devices']
        for p, axis, width, length in [('n', range(0, 66, 5), 1000, 180),
                                       ('p', range(0, -76, -5), 1250, 1800)]:
            name = contracts[p]['name']
            expected = [bias / 100 for bias in axis]
            for case, observed in [('clean', expected), ('missing', expected[:-1]),
                                   ('duplicate', expected[:-1] + [expected[-2]])]:
                with self.subTest(device=name, case=case):
                    audit = loaded.Audit()
                    sweep = dict(device=name, W_nm=width, L_nm=length,
                                 steps=[dict(VSB_V=bias) for bias in observed])
                    loaded.check_reverse_coverage(audit, sweep, ranges[name])
                    if case == 'clean':
                        self.assertEqual(audit.failures, [])
                    else:
                        self.assertEqual(audit.failures, [
                            dict(rule='reverse_vsb_coverage', state='reverse sweep', device=name,
                                 measured=dict(W_nm=width, L_nm=length, expected_VSB_V=expected,
                                               observed_VSB_V=observed),
                                 residual=dict(missing_VSB_V=[expected[-1]])),
                        ])

    def test_loaded_run_refuses_a_shortened_installed_range(self):
        contracts = {p: inputs.contract(p) for p in 'np'}
        tables = {p: json.loads((inputs.ROOT / inputs.frozen(p)[0]).read_bytes()) for p in contracts}
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root / 'kit'
        installed_range = kit / loaded.DECLARATION
        installed_range.parent.mkdir(parents=True)
        original = (inputs.ROOT / loaded.DECLARATION).read_bytes()
        installed_range.write_bytes(original)
        paths = bench.libraries(kit / 'libs.tech/ngspice')
        pmos = contracts['p']['name']
        full_axis = [Decimal(step).scaleb(-2) for step in range(0, -76, -5)]

        def run(case):
            return loaded.run(None, root / case, kit, paths, contracts, tables, installed.widths)

        def acquire(circuit, analyses, executable, work, audit, state):
            work.mkdir()
            return []

        def check_full_axis(solve):
            self.assertEqual(solve.call_count, 22)
            axes = [[Decimal(commands[0].removeprefix('alter vsource '))
                     for _, commands, _ in call.args[1]]
                    for call in solve.call_args_list if call.args[-1].startswith(pmos + '/')]
            self.assertEqual(axes, [full_axis] * 10)

        with patch.object(loaded, 'solve', side_effect=acquire) as solve:
            run('clean')
            check_full_axis(solve)

            shortened = original.replace(b'"VSB_V": [-0.75, 0]', b'"VSB_V": [-0.70, 0]')
            installed_range.write_bytes(shortened)
            ranges = loaded.read_range(installed_range, contracts)['devices']
            self.assertEqual(loaded_bench.reverse_axis(ranges[pmos]), full_axis[:-1])
            solve.reset_mock()
            diagnostic = 'Installed kit file differs from source: build/pdk/devices/thkox/loaded_range.json'
            with self.assertRaisesRegex(AssertionError, '^' + re.escape(diagnostic) + '$'):
                run('shortened')
            solve.assert_not_called()

            installed_range.write_bytes(original)
            stage_range = loaded.stage_range

            def stage_then_unlink(kit, work):
                staged = stage_range(kit, work)
                installed_range.unlink()
                return staged

            with patch.object(loaded, 'stage_range', side_effect=stage_then_unlink):
                run('restored')
            self.assertFalse(installed_range.exists())
            self.assertEqual((root / 'restored' / loaded.DECLARATION).read_bytes(), original)
            check_full_axis(solve)

    def test_shortened_range_control_rejects_reformatting_without_narrowing(self):
        staged = inputs.ROOT / loaded.DECLARATION
        original = staged.read_bytes()
        pmos = inputs.contract('p')
        bounds = json.loads(original)['devices'][pmos['name']]
        axis = loaded_bench.reverse_axis(bounds)
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))

        # Keep the requested endpoint unchanged so a JSON rewrite would only reformat the file.
        with patch.object(loaded_bench, 'reverse_axis', return_value=[*axis, axis[-1]]):
            with self.assertRaisesRegex(AssertionError, 'pMOS lower endpoint did not change'):
                loaded.shortened_range_control(work / 'unchanged', staged, pmos)

        self.assertEqual(loaded.shortened_range_control(work / 'narrowed', staged, pmos),
                         loaded.DECLARATION_MISMATCH)
        private = work / 'narrowed' / 'shortened-range' / loaded.DECLARATION
        expected = original.replace(b'"VSB_V": [-0.75, 0]', b'"VSB_V": [-0.70, 0]')
        self.assertEqual(private.read_bytes(), expected)

    def test_loaded_run_reports_missing_or_reordered_reverse_bias_steps(self):
        contracts = {p: inputs.contract(p) for p in 'np'}
        tables = {p: json.loads((inputs.ROOT / inputs.frozen(p)[0]).read_bytes()) for p in contracts}
        widths = (1000, 1250)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root / 'kit'
        declaration = kit / loaded.DECLARATION
        declaration.parent.mkdir(parents=True)
        declaration.write_bytes((inputs.ROOT / loaded.DECLARATION).read_bytes())
        ranges = loaded.read_range(declaration, contracts)['devices']
        paths = bench.libraries(kit / 'libs.tech/ngspice')

        # Fix the returned measurements independently of the consumer's bounds argument.
        complete = {}
        for contract in contracts.values():
            name = contract['name']
            axis = loaded_bench.reverse_axis(ranges[name])
            steps = [dict(VSB_V=float(bias), Vth_V=loaded_bench.sign(contract) * (400 + i) / 1000,
                          samples=[dict(VSB_V=float(bias))]) for i, bias in enumerate(axis)]
            for width in widths:
                for length in contract['parameters']['L']['values']:
                    complete[name, width, length] = steps

        affected = contracts['p']['name'], 1250, 1800
        device, width, length = affected
        steps = complete[affected]
        expected_axis = [step['VSB_V'] for step in steps]
        self.assertEqual(expected_axis[1:3], [-0.05, -0.10])
        self.assertEqual(expected_axis[-2:], [-0.70, -0.75])
        # Exchange only the step labels and preserve all measured crossings and samples.
        reordered = list(steps)
        reordered[1] = dict(steps[1], VSB_V=expected_axis[2])
        reordered[2] = dict(steps[2], VSB_V=expected_axis[1])

        def measure(executable, directory, paths, contract, width, length, fit, bounds, audit):
            directory.mkdir()
            name = contract['name']
            return dict(device=name, W_nm=width, L_nm=length, steps=deepcopy(returns[name, width, length]))

        self.enterContext(patch.object(loaded, 'solve', return_value=[]))
        self.enterContext(patch.object(loaded, 'sweep', side_effect=measure))
        for control in ('output_faults', 'bias_faults', 'sweep_faults'):
            self.enterContext(patch.object(loaded_controls, control, return_value={}))

        for case, returned_steps, missing in [
            ('complete', steps, None),
            ('missing endpoint', steps[:-1], [-0.75]),
            ('restored endpoint', steps, None),
            ('reordered labels', reordered, []),
            ('restored order', steps, None),
        ]:
            with self.subTest(case=case):
                returns = {**complete, affected: returned_steps}
                work = root / case
                report, errors = loaded.run(None, work, kit, paths, contracts, tables, lambda _: widths)
                sweeps = report['reverse_sweeps']
                self.assertCountEqual([(s['device'], s['W_nm'], s['L_nm']) for s in sweeps], returns)
                for sweep in sweeps:
                    geometry = sweep['device'], sweep['W_nm'], sweep['L_nm']
                    evidence = json.loads((work / sweep['measurements_file']).read_bytes())
                    self.assertEqual((evidence['device'], evidence['W_nm'], evidence['L_nm']), geometry)
                    self.assertEqual(evidence['steps'], returns[geometry], geometry)

                failures = []
                if missing is not None:
                    observed_axis = [step['VSB_V'] for step in returned_steps]
                    failures.append(dict(
                        rule='reverse_vsb_coverage', state='reverse sweep', device=device,
                        measured=dict(W_nm=width, L_nm=length, expected_VSB_V=expected_axis,
                                      observed_VSB_V=observed_axis),
                        residual=dict(missing_VSB_V=missing)))
                self.assertEqual([json.loads(error) for error in errors], failures)
                self.assertEqual(report['failures'], failures)

    def test_resolved_oxide_score_identifies_the_faulty_or_missing_coupon(self):
        def measure(executable, directory, contract, deck, width, length, oxide):
            if (width, length) == (1250, 1800):
                raise ValueError('missing observation')
            tox = 4 if (width, length) == (1000, 180) else 3
            return {}, dict(TOXE_nm=tox, EPSROX=3.9, supply_V=1.8), dict(geometry={'l': length * 1e-9})

        inputs_dir = inputs.ROOT / 'models/targets/thkox'
        contract = inputs.contract('n')
        paths = bench.libraries(inputs.ROOT / 'models/lib')
        with patch.object(bench, 'measure', side_effect=measure):
            member, _ = installed.measure_pair_member(
                None, Path('.'), contract, json.loads((inputs_dir / 'nmos.json').read_bytes()),
                json.loads((inputs_dir / 'comparison.json').read_bytes()), paths)
        scores = {(r['W_nm'], r['L_nm']): r for r in member['rows'] if r['id'] == 'N-TO-04'}
        self.assertEqual(scores[1000, 180]['status'], 'fail')
        self.assertEqual(scores[1000, 180]['residual']['TOXE_nm'], 1)
        self.assertEqual(scores[1250, 1800]['status'], 'fail')
        self.assertIsNone(scores[1250, 1800]['residual'])
        self.assertEqual(scores[1250, 180]['status'], 'pass')
