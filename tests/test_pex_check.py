# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Expected-outcome, provenance and command failure controls without EDA tools."""
from copy import deepcopy
import contextlib
import errno
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from checks.pex import check, multiwire
from checks.pex.expectations import assess
from generators.pex.generate import install
from generators.pex.rules import compare_coupon
from tools import zpdk45_pex as cli

ROOT = Path(__file__).resolve().parents[1]


class PexCheckTests(unittest.TestCase):
    def setUp(self):
        self.expected = json.loads((ROOT/'checks/pex/expected.json').read_text())
        self.coupons = json.loads((ROOT/'generators/pex/coupons.json').read_text())['coupons']
        self.rows = deepcopy(self.expected['coupons'])

    def test_complete_recorded_measurements(self):
        errors, families = assess(self.coupons, self.rows, self.expected)
        self.assertFalse(errors)
        self.assertEqual(families['wire_resistance'], dict(run=11, passing=0, known_failures=11, not_evaluable=0))
        self.assertEqual(families['via_chain_resistance'], dict(run=10, passing=10, known_failures=0, not_evaluable=0))
        self.assertEqual(families['plate_capacitance'], dict(run=45, passing=45, known_failures=0, not_evaluable=2))
        for row in self.rows:
            if row['verdict'] != 'PASS':
                self.assertTrue(row['limitation'])

    def test_every_class_change_both_directions_is_rejected(self):
        for coupon in self.coupons:
            if coupon['status'] != 'EVALUABLE':
                continue
            rows = deepcopy(self.rows)
            row = next(r for r in rows if r['id'] == coupon['id'])
            row['measured'] = coupon['expected'] * (1 if row['verdict'] == 'FAIL' else 1.10)
            row['verdict'] = compare_coupon(coupon, row['measured'], row['unit'])['verdict']
            with self.subTest(coupon=coupon['id']):
                self.assertTrue(assess(self.coupons, rows, self.expected)[0])

    def test_recorded_values_are_required_even_when_the_class_stays_the_same(self):
        for verdict, factor in (('FAIL', 1.10), ('PASS', 1.005)):
            for saved in self.rows:
                if saved['verdict'] != verdict:
                    continue
                rows = deepcopy(self.rows)
                row = next(r for r in rows if r['id'] == saved['id'])
                row['measured'] *= factor
                coupon = next(c for c in self.coupons if c['id'] == row['id'])
                self.assertEqual(compare_coupon(coupon, row['measured'], row['unit'])['verdict'], verdict)
                with self.subTest(coupon=row['id']):
                    self.assertIn(row['id']+': recorded measurement changed',
                                  assess(self.coupons, rows, self.expected)[0])

    def test_recorded_value_tolerance_is_relative_with_no_absolute_allowance(self):
        for factor, accepted in ((1+0.5e-9, True), (1+2e-9, False)):
            rows = deepcopy(self.rows)
            for row in rows:
                if row['measured'] is not None:
                    row['measured'] *= factor
            self.assertEqual(not assess(self.coupons, rows, self.expected)[0], accepted)

    def test_missing_duplicate_invalid_and_native_error_are_not_known_failures(self):
        for rows in (self.rows[:-1], self.rows+[self.rows[0]]):
            with self.assertRaises(ValueError):
                assess(self.coupons, rows, self.expected)
        for value in (None, True, float('nan'), float('inf'), -1, 0):
            rows = deepcopy(self.rows)
            rows[0]['measured'] = value
            self.assertTrue(assess(self.coupons, rows, self.expected)[0])
        rows = deepcopy(self.rows)
        rows[0]['error'] = 'native failure'
        self.assertTrue(assess(self.coupons, rows, self.expected)[0])
        for key, value in [('unit', 'F'), ('kind', 'plate_capacitance'), ('verdict', 'PASS')]:
            rows = deepcopy(self.rows)
            rows[0][key] = value
            self.assertTrue(assess(self.coupons, rows, self.expected)[0])

    def test_generated_install_and_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            output = install(directory)
            for name in ('rules', 'coupons', 'cap_coupons'):
                self.assertEqual((output/(name+'.json')).read_bytes(),
                                 (ROOT/'generators/pex'/(name+'.json')).read_bytes())
        from models.fit.limits import pex_lines
        text = '\n'.join(pex_lines())
        for term in ('66', '55', '11', '1%', 'metal1, metal2 and via1', 'nearest same-layer', 'predictive only'):
            self.assertIn(term, text)
        for term in ('same table', 'number of cuts', 'shorter wires', 'one extra square', '1e-9'):
            self.assertIn(term, text)
        for term in ('coupon', 'landing', 'drop'):
            self.assertNotIn(term, text)

    def test_multiwire_figures_follow_the_observation_record(self):
        data = json.loads((ROOT/multiwire.DATA).read_text())
        overview = '\n'.join(multiwire.overview_lines(data))
        self.assertIn(overview, (ROOT/'generators/pex/README.md').read_text())
        limits = (ROOT/'docs/limits.md').read_text()
        self.assertIn('\n'.join(multiwire.limits_lines()), limits)
        for group in ('two', 'three'):
            low = data[group]['worst_low_total']
            self.assertIn(f'{-low:.0f}% in {group}-layer layouts', overview)
            for key, worst in data[group]['worst'].items():
                family_errors = [r[key] for r in data[group]['families'].values() if key in r]
                self.assertEqual(max(family_errors, key=abs), worst)

    def test_native_measurements_survive_first_cli_timeout(self):
        controls = {name: dict(detected=True, observation=self.rows[0]) for name in
                    ('sheet_resistance_plus_10_percent', 'sheet_resistance_plus_10_percent_metal3',
                     'one_square_removed')}
        native = dict(coupons=self.rows, circuits=[dict(name=name) for name in check.NAMES],
                      native_regressions=dict(run=5, failures=0, errors=0, ok=True),
                      negative_controls=controls)
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)

            def invoke(argv, log, **kwargs):
                if log.name == 'version.log':
                    return subprocess.CompletedProcess(argv, 0, stdout='KLayout 0.30.7\n')
                if log.name == 'native.log':
                    (log.parent/'native.json').write_text(json.dumps(native))
                    return subprocess.CompletedProcess(argv, 0)
                self.assertEqual(log.name, check.NAMES[0]+'.cli.log')
                self.assertEqual(json.loads((work/'measurements.json').read_text()), native)
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])

            with patch.object(check, 'command', side_effect=invoke), \
                    patch.multiple(check.layouts, load=lambda name: name, build=lambda design: design,
                                   write_gds=lambda design, path: None):
                with self.assertRaises(subprocess.TimeoutExpired):
                    check.run(work)
            self.assertEqual(json.loads((work/'measurements.json').read_text()), native)

    def test_repeatability_requires_every_allowed_case_and_a_detected_fault_per_key(self):
        def observation(budget):
            keys = [str(i) for i in range(6)]
            return dict(process_budget=budget, cold_keys=keys,
                        rows=[dict(jobs=jobs, state=state, section_solves=solves,
                                   identical_bytes=True, different_netlists=[])
                              for jobs in (1,2,6) if jobs <= budget
                              for state, solves in (('cold',6), ('warm',0))],
                        skipped=[dict(jobs=jobs, reason='exceeds the allocated process budget')
                                 for jobs in (1,2,6) if jobs > budget],
                        fault_controls=[dict(key=key, relative_change=1e-10, section_solves=0,
                                             different_netlists=['inv']) for key in keys])

        for budget in (1, 2, 6):
            with self.subTest(budget=budget):
                obs = observation(budget)
                self.assertEqual(check.repeatability_errors(obs, budget), [])
                obs['rows'].pop()
                self.assertTrue(check.repeatability_errors(obs, budget))
        for field in ('skipped', 'fault_controls'):
            obs = observation(2)
            obs[field].clear()
            self.assertTrue(check.repeatability_errors(obs, 2))
        obs = observation(2)
        obs['fault_controls'][0]['different_netlists'] = []
        self.assertIn('missed the warm inverter matrix fault', check.repeatability_errors(obs, 2)[0])
        obs = observation(6)
        obs['rows'][-1].update(identical_bytes=False, different_netlists=['mirror'])
        self.assertEqual(check.repeatability_errors(obs, 6),
                         ["Extended netlist bytes differ at 6 processes, warm store: ['mirror']"])

    def test_source_page_restriction_and_notice(self):
        source = json.loads((ROOT/'sources/sakurai-spn-20000471-capacitance.json').read_text())
        self.assertEqual(source['use_restriction']['allowed_pdf_pages'], [44, 45])
        self.assertEqual(source['use_restriction']['excluded_pages'], 'ALL_OTHER_PAGES')
        self.assertIn('teaching compact-model example', source['use_restriction']['policy'])
        self.assertIn('sources/sakurai-spn-20000471-capacitance.json', (ROOT/'NOTICE').read_text())

    def test_cli_refuses_missing_inputs_and_overwrite_before_invoking_tool(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(cli.subprocess, 'run') as invoke:
            layout = Path(directory)/'input.gds'
            design = ROOT/'examples/analog/design/inv.json'
            with self.assertRaises(ValueError):
                cli.run(layout, design, Path(directory)/'out.spice', 'unused')
            layout.write_bytes(b'layout')
            for output in (layout, design):
                with self.assertRaises(ValueError):
                    cli.run(layout, design, output, 'unused')
            invoke.assert_not_called()

    def test_cli_native_failure_preserves_previous_output(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            layout, output, app = (folder/n for n in ('input.gds', 'out.spice', 'klayout'))
            layout.write_bytes(b'layout'); output.write_text('keep'); app.touch()
            replies = [subprocess.CompletedProcess([], 0, stdout='KLayout 0.30.7\n'),
                       subprocess.CalledProcessError(1, 'klayout')]
            with patch.object(cli.subprocess, 'run', side_effect=replies):
                with self.assertRaises(subprocess.CalledProcessError):
                    cli.run(layout, ROOT/'examples/analog/design/inv.json', output, app)
            self.assertEqual(output.read_text(), 'keep')

    def test_cli_validates_report_before_publishing_netlist(self):
        bad_reports = [('{', 'Expecting property name'), (None, 'No such file or directory')]
        bad_reports.extend((f'{{"capacitance": {constant}}}', f'Invalid JSON report constant {constant}')
                           for constant in ('NaN', 'Infinity', '-Infinity'))
        previous = b'* previous netlist\r\n.end\r\n'
        netlist = b'* extracted inverter\n.subckt inv A Y\nRwire A Y 10\n.ends inv\n.end\n'

        def invoke(argv, **kwargs):
            if '-v' in argv:
                return subprocess.CompletedProcess(argv, 0, stdout='KLayout 0.30.7\n')
            request = json.loads(Path(argv[-1].removeprefix('request=')).read_text())
            Path(request['output']).write_bytes(netlist)
            report_path = Path(request['report'])
            if report_text is None:
                report_path.symlink_to('missing.json')
            else:
                report_path.write_text(report_text)
            return subprocess.CompletedProcess(argv, 0)

        for bad_report, reason in bad_reports:
            with tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                layout, app = folder/'input.gds', folder/'klayout'
                layout.touch()
                app.touch()
                existing = folder/'out.spice'
                first_missing = folder/'new'
                nested = first_missing/'nested'/'out.spice'
                existing.write_bytes(previous)

                for output in (existing, nested):
                    with self.subTest(report=bad_report, output=output.relative_to(folder)), \
                            patch.object(cli.subprocess, 'run', side_effect=invoke):
                        args = ['--layout', str(layout), '--design', str(ROOT/'examples/analog/design/inv.json'),
                                '--output', str(output), '--klayout', str(app)]
                        report_text = bad_report
                        with contextlib.redirect_stderr(io.StringIO()) as error:
                            status = cli.main(args)
                        if output == existing:
                            self.assertEqual((status, output.read_bytes()), (2, previous))
                        else:
                            self.assertEqual((status, first_missing.exists()), (2, False))
                        self.assertIn(reason, error.getvalue())

                        report_text = '{"wire_count": 2, "capacitance": 1}'
                        with contextlib.redirect_stderr(io.StringIO()) as error:
                            status = cli.main(args)
                        self.assertEqual(status, 0)
                        self.assertEqual(output.read_bytes(), netlist)
                        self.assertEqual(error.getvalue(), '{"capacitance": 1, "wire_count": 2}\n')

    def test_section_limit_is_validated_and_forwarded(self):
        with patch.object(cli.subprocess,'run') as invoke:
            for invalid in (0,-1,True,2.5):
                with self.assertRaisesRegex(ValueError,'section-limit'):
                    cli.run('layout','design','output','app',section_limit=invalid)
            invoke.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory);layout=folder/'input.gds';app=folder/'klayout'
            layout.touch();app.touch();output=folder/'out.spice'
            limits=[]
            def invoke(argv,**kwargs):
                if '-v' in argv:return subprocess.CompletedProcess(argv,0,stdout='KLayout 0.30.7\n')
                request=json.loads(Path(argv[-1].removeprefix('request=')).read_text())
                limits.append((request['section_limit'],kwargs['timeout']))
                Path(request['output']).write_text('netlist')
                return subprocess.CompletedProcess(argv,0)
            with patch.object(cli.subprocess,'run',side_effect=invoke):
                self.assertEqual(cli.run(layout,ROOT/'examples/analog/design/inv.json',output,app,17),0)
                self.assertEqual(cli.run(layout,ROOT/'examples/analog/design/inv.json',output,app,5000),0)
            self.assertEqual(limits,[(17,None),(5000,None)])
            self.assertEqual(output.read_text(),'netlist')

    def test_cli_native_failure_reports_layout_cause_without_creating_output_parents(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            layout, app = folder/'input.gds', folder/'klayout'
            layout.touch(); app.touch()
            output = folder/'new'/'nested'/'out.spice'
            def invoke(argv, **kwargs):
                if '-v' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='KLayout 0.30.7\n')
                request = json.loads(Path(argv[-1].removeprefix('request=')).read_text())
                Path(request['error']).write_text(json.dumps({'error': 'unknown GDS layer/purpose'}))
                raise subprocess.CalledProcessError(1, argv)
            error = io.StringIO()
            with patch.object(cli.subprocess, 'run', side_effect=invoke), contextlib.redirect_stderr(error):
                status = cli.main(['--layout', str(layout), '--design',
                    str(ROOT/'examples/analog/design/inv.json'), '--output', str(output), '--klayout', str(app)])
            self.assertEqual(status, 2)
            self.assertIn('Layout input '+str(layout), error.getvalue())
            self.assertIn('unknown GDS layer/purpose', error.getvalue())
            self.assertEqual(set(folder.iterdir()), {layout, app})

    def test_cli_design_error_identifies_the_input_and_cause(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            layout, design = folder/'input.gds', folder/'bad.json'
            layout.touch(); design.write_text('{')
            error = io.StringIO()
            with patch.object(cli.subprocess, 'run') as invoke, contextlib.redirect_stderr(error):
                status = cli.main(['--layout', str(layout), '--design', str(design),
                                   '--output', str(folder/'new'/'out.spice')])
            self.assertEqual(status, 2)
            self.assertIn('Design input '+str(design), error.getvalue())
            self.assertIn('Expecting property name', error.getvalue())
            invoke.assert_not_called()
            self.assertFalse((folder/'new').exists())

    def test_cli_output_failure_removes_only_its_new_empty_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            layout, app = folder/'input.gds', folder/'klayout'
            layout.touch(); app.touch()
            output = folder/'new'/'nested'/'out.spice'
            def invoke(argv, **kwargs):
                if '-v' in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout='KLayout 0.30.7\n')
                request = json.loads(Path(argv[-1].removeprefix('request=')).read_text())
                Path(request['output']).write_text('netlist')
                return subprocess.CompletedProcess(argv, 0)
            with patch.object(cli.subprocess, 'run', side_effect=invoke), \
                    patch.object(Path, 'replace', side_effect=OSError('cannot replace output')):
                with self.assertRaisesRegex(ValueError, 'cannot replace output'):
                    cli.run(layout, ROOT/'examples/analog/design/inv.json', output, app)
            self.assertEqual(set(folder.iterdir()), {layout, app})

    def test_cli_relative_path_input_errors_do_not_disclose_working_directory(self):
        cases = (
            ('missing layout', 'Layout input ./input.gds', 'file does not exist'),
            ('missing design', 'Design input ./design.json', 'file does not exist'),
            ('invalid JSON', 'Design input ./design.json', 'Expecting property name'),
            ('invalid design', 'Design input ./design.json', 'INVALID_DESIGN_SCHEMA_OR_UNITS'),
            ('overwrite layout', 'Output ./input.gds', 'must differ'),
            ('overwrite design', 'Output ./design.json', 'must differ'),
            ('missing application', 'Application ./klayout', 'pinned application'),
            ('unreadable design', 'Design input ./design.json', 'Permission denied'),
        )
        design_bytes = (ROOT/'examples/analog/design/inv.json').read_bytes()
        for case, path, reason in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                (folder/'input.gds').touch()
                (folder/'design.json').write_bytes(design_bytes)
                (folder/'klayout').touch()
                output = './new/out.spice'
                if case.startswith('missing'):
                    name = {'missing layout': 'input.gds', 'missing design': 'design.json',
                            'missing application': 'klayout'}[case]
                    (folder/name).unlink()
                elif case == 'invalid JSON':
                    (folder/'design.json').write_text('{')
                elif case == 'invalid design':
                    (folder/'design.json').write_text('{}')
                elif case.startswith('overwrite'):
                    output = './input.gds' if case == 'overwrite layout' else './design.json'
                error = io.StringIO()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(contextlib.chdir(folder))
                    invoke = stack.enter_context(patch.object(cli.subprocess, 'run'))
                    if case == 'unreadable design':
                        stack.enter_context(patch.object(Path, 'read_text', side_effect=
                            PermissionError(errno.EACCES, 'Permission denied', str(folder/'design.json'))))
                    stack.enter_context(contextlib.redirect_stderr(error))
                    status = cli.main(['--layout', './input.gds', '--design', './design.json',
                                       '--output', output, '--klayout', './klayout'])
                self.assertEqual(status, 2)
                self.assertIn(path, error.getvalue())
                self.assertIn(reason, error.getvalue())
                self.assertNotIn(str(folder), error.getvalue())
                self.assertFalse((folder/'new').exists())
                invoke.assert_not_called()

    def test_cli_relative_path_tool_and_output_errors_hide_internal_paths(self):
        cases = (
            ('application OS error', 'Application ./klayout', 'Permission denied'),
            ('version failure', 'Application ./klayout', 'exit code 1'),
            ('version timeout', 'Application ./klayout', 'timed out'),
            ('wrong version', '', 'pinned KLayout'),
            ('native failure', 'Application ./klayout', 'exit code 1'),
            ('native timeout', 'Layout input ./input.gds', 'with --section-limit 5000'),
            ('native validation', 'Layout input ./input.gds with design ./design.json', 'unknown GDS layer'),
            ('native output error', './new/nested/out.spice', 'Permission denied'),
            ('missing netlist', '', 'did not write a valid netlist'),
            ('empty netlist', '', 'did not write a valid netlist'),
            ('oversized netlist', '', 'did not write a valid netlist'),
            ('blocked parent', 'Output ./new/nested/out.spice', 'parent path is not a directory'),
            ('output directory', 'Output ./new/nested/out.spice', 'Is a directory'),
            ('staging OS error', 'Output ./new/nested/out.spice', 'Permission denied'),
            ('create parent OS error', 'Output ./new/nested/out.spice', 'Permission denied'),
            ('replace OS error', 'Output ./new/nested/out.spice', 'Permission denied'),
        )
        design_bytes = (ROOT/'examples/analog/design/inv.json').read_bytes()
        for case, path, reason in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                (folder/'input.gds').touch()
                (folder/'design.json').write_bytes(design_bytes)
                (folder/'klayout').touch()
                if case == 'blocked parent':
                    (folder/'new').touch()
                elif case == 'output directory':
                    (folder/'new/nested/out.spice').mkdir(parents=True)

                def invoke(argv, **kwargs):
                    version = '-v' in argv
                    if case == 'application OS error':
                        raise PermissionError(errno.EACCES, 'Permission denied', str(folder/'klayout'))
                    if case == ('version failure' if version else 'native failure'):
                        raise subprocess.CalledProcessError(1, argv, stderr=str(folder))
                    if case == ('version timeout' if version else 'native timeout'):
                        raise subprocess.TimeoutExpired(argv, kwargs['timeout'], stderr=str(folder))
                    if version:
                        value = '0.0' if case == 'wrong version' else '0.30.7'
                        return subprocess.CompletedProcess(argv, 0, stdout='KLayout '+value+'\n')
                    request = json.loads(Path(argv[-1].removeprefix('request=')).read_text())
                    if case in ('native validation', 'native output error'):
                        cause = ('unknown GDS layer in '+request['layout'] if case == 'native validation'
                                 else 'Permission denied: '+request['output'])
                        Path(request['error']).write_text(json.dumps({'error': cause}))
                        raise subprocess.CalledProcessError(1, argv)
                    if case != 'missing netlist':
                        text = '' if case == 'empty netlist' else 'netlist'
                        if case == 'oversized netlist':
                            from generators.pex.rules import NETLIST_BYTE_LIMIT
                            text = 'x'*NETLIST_BYTE_LIMIT
                        Path(request['output']).write_text(text)
                    return subprocess.CompletedProcess(argv, 0)

                error, stdout = io.StringIO(), io.StringIO()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(contextlib.chdir(folder))
                    stack.enter_context(patch.object(cli, 'run_tool', side_effect=invoke))
                    if case == 'staging OS error':
                        temporary_directory = tempfile.TemporaryDirectory
                        def refuse_staging(*args, **kwargs):
                            if kwargs.get('prefix') == 'zpdk45-pex-':
                                raise PermissionError(errno.EACCES, 'Permission denied', str(folder/'internal'))
                            return temporary_directory(*args, **kwargs)
                        stack.enter_context(patch.object(cli.tempfile, 'TemporaryDirectory', refuse_staging))
                    elif case == 'create parent OS error':
                        stack.enter_context(patch.object(Path, 'mkdir', side_effect=
                            PermissionError(errno.EACCES, 'Permission denied', str(folder/'new'))))
                    elif case == 'replace OS error':
                        def refuse_replace(source, destination):
                            raise PermissionError(errno.EACCES, 'Permission denied', str(source),
                                                  None, str(destination))
                        stack.enter_context(patch.object(Path, 'replace', refuse_replace))
                    stack.enter_context(contextlib.redirect_stderr(error))
                    stack.enter_context(contextlib.redirect_stdout(stdout))
                    limit = ['--timeout', '1'] if case.endswith('timeout') else []
                    status = cli.main(['--layout', './input.gds', '--design', './design.json',
                                       '--output', './new/nested/out.spice', '--klayout', './klayout', *limit])
                self.assertEqual(status, 2)
                message = error.getvalue()+stdout.getvalue()
                self.assertIn(path, message)
                self.assertIn(reason, message)
                self.assertNotIn(str(folder), message)
                self.assertNotIn('zpdk45-pex-', message)
                self.assertNotIn('request.json', message)
                if case not in ('blocked parent', 'output directory'):
                    self.assertFalse((folder/'new').exists())
