# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Result collection fails closed on absent, malformed and contradictory output."""
from copy import deepcopy
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from shutil import copytree, ignore_patterns
from subprocess import TimeoutExpired, run as run_process
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from checks import run_all as runner
from checks import common
from env import check_tools
from generators.klayout import set_version
from tests.hvt_fit_fixture import assert_detached_tree_reaped, assert_reaped, detached_sleeping_tree, fixture_processes


def cpu_limited_argv(argv):
    # Passive PCells used the most CPU after the Liberty fix (about 6 s).
    # Give each child 20 CPU seconds so waiting to be scheduled costs nothing.
    launcher = (
        'import os, resource, sys\n'
        'resource.setrlimit(resource.RLIMIT_CPU, (20, 20))\n'
        'os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n'
    )
    return [argv[0], '-B', '-S', '-c', launcher, *argv[1:]]


def run_with_cpu_limit(argv, **kwargs):
    return run_process(cpu_limited_argv(argv), **kwargs)


class ResultTests(unittest.TestCase):
    RELEASE_14_TIMINGS = {
        'pex/io': 61.648, 'pex/layout_ports': 62.003, 'pex/layout_rc': 281.364,
        'pex/post_sim': 13.788, 'examples/conditions': 2.0, 'examples/ldo/views': 20.222,
        'examples/ldo/conditions': 1.0, 'examples/ldo/post_layout': 126.008,
        'lvs/io_routed': 151.397,
    }

    def test_status_page_matches_rendered_lock_timing_and_directory_labels(self):
        root = Path(__file__).resolve().parents[1]
        digest = sha256((root/'env/tools.lock.json').read_bytes()).hexdigest()
        titles = {'counter': 'Counter', 'divider': 'Divider', 'fracn': 'Fractional-N controller'}
        rows = [dict(name=f'digital/{name}', status='pass', wall_seconds=29.965,
                     counts=dict(home_directory_empty_after_run=True,
                                 temporary_directory_empty_after_run=True))
                for name in titles]
        tracked = (root/'docs/status.md').read_text().splitlines()
        rendered = runner.render(rows, 30, 2).splitlines()
        lock_line = f'Tool lock SHA-256 ([env/tools.lock.json](../env/tools.lock.json)) is `{digest}`.'
        self.assertIn(lock_line, rendered)
        self.assertEqual(tracked[:tracked.index('# Check results')+1], rendered[:rendered.index('# Check results')+1])
        self.assertIn(lock_line, tracked)
        self.assertIn('| Covers | Result | Wall seconds | Key numbers |', tracked)
        counts = 'home directory empty after run: True; temporary directory empty after run: True'
        for title in titles.values():
            with self.subTest(title=title):
                prefix = f'| {title}: RTL to routed GDS, DRC, LVS and timing |'
                self.assertIn(f'{prefix} pass | 29.965 | {counts} |', rendered)
                published = next(line for line in tracked if line.startswith(prefix))
                if published.split(' | ')[1].startswith('pass'):
                    self.assertIn(counts, published)
                else:
                    self.assertIn(published.split(' | ')[1], ('not run', 'fail', 'could not run'))
        for line in tracked:
            if line.startswith('| ') and line.split(' | ')[1].startswith('pass'):
                self.assertRegex(line.split(' | ')[2], r'^\d+(?:\.\d+)?(?:e[+-]\d+)?$')

    def test_typical_seconds_cover_exactly_the_registered_checks(self):
        self.assertEqual(runner.TYPICAL_SECONDS.keys(), runner.CHECKS.keys())

    def test_section_timeout_uses_slower_measurements_and_startup_floor(self):
        for name, seconds in (('kit/inventory', 300), ('schematic', 540),
                              ('examples/hvt_inverter', 300), ('pex', 810), ('pex/complete', 5650),
                              ('guide', 3600), ('techlef', 300)):
            with self.subTest(name=name):
                self.assertEqual(runner.section_timeout(name, 2), seconds)
                self.assertEqual(runner.section_timeout(name, 4), seconds)
                self.assertEqual(runner.section_timeout(name, 8), seconds)
                self.assertEqual(runner.section_timeout(name, 12), seconds)
        self.assertEqual(runner.section_timeout('pex/complete', 1), 11295)
        self.assertEqual(runner.section_timeout('unmeasured', 2), 36000)

    def test_loaded_sections_have_three_times_the_observed_run_time(self):
        # Retain loaded release measurements even after a new status is published.
        loaded_seconds = {
            'sram/timing': 7767, 'full-tests': 2882, 'liberty': 3698, 'lvs': 2558,
            'pcells': 2493, 'models/libraries': 1826, 'mixed': 3255, 'sram/pilot': 3268,
            'digital/librelane': 1299, 'drc': 1035, 'digital/fracn': 960, 'guide': 488,
            'sram/core': 1165, 'cells': 554, 'models/grid': 546, 'examples': 364,
            'pex/complete': 188, 'fill': 461, 'io': 389, 'pcells/passive': 367,
            'models': 306, 'top': 300, 'pex/field': 126, 'digital/divider': 197,
            'pex': 98, 'models/inductor': 164, 'digital/platform': 120, 'models/noise': 75,
            'schematic': 115, 'models/junction': 75, 'sram/tile': 85, 'digital/ramp': 33,
            'digital/counter': 34, 'models/varactor': 33, 'examples/hvt_inverter': 21,
            'models/hvt/nominal': 28, 'examples/tank': 33, 'kit/inventory': 16,
            'sram/abstract': 24, 'models/thkox/installed': 395, 'sram/array': 14,
            'sram/column': 6, 'models/thkox': 164, 'pcells/technology': 3, 'digital/tools': 4, 'sram/bit': 4,
            'sram/functional': 3, 'io/openroad': 1, 'sram/timing/samples': 1, 'sram/assembled': 1,
        }
        self.assertLessEqual(loaded_seconds.keys(), runner.ALL_CHECKS.keys())
        self.assertEqual(runner.SECTION_SECONDS.keys(), runner.ALL_CHECKS.keys())
        for name in runner.ALL_CHECKS:
            with self.subTest(name=name):
                self.assertGreaterEqual(runner.section_timeout(name, 8),
                                        max(300, 3 * loaded_seconds.get(name, 0)))

    def test_release_14_checks_have_watchdog_headroom(self):
        from generators.klayout import release
        selected = release.kit_version()
        for name, seconds in self.RELEASE_14_TIMINGS.items():
            with self.subTest(name=name):
                self.assertIn(name, runner.ALL_CHECKS)
                self.assertGreaterEqual(runner.SECTION_SECONDS[name], 2 * seconds)
                self.assertGreaterEqual(runner.section_timeout(name, 8), 6 * seconds)
                self.assertEqual(name in runner.CHECKS, selected >= (1, 4))
                if selected >= (1, 4):
                    self.assertEqual(runner.TYPICAL_SECONDS[name], seconds)

    def test_installed_thick_oxide_watchdog_and_process_shares(self):
        name = 'models/thkox/installed'
        self.assertGreater(runner.section_timeout(name, 1), 450)
        for budget, expected in ((1, 1), (4, 2), (12, 4), (20, 4)):
            with self.subTest(budget=budget):
                share = runner.check_share(name, budget)
                self.assertEqual(share, expected)
                self.assertLessEqual(share, max(1, budget // 2))

    def test_elastic_checks_keep_initial_process_shares_at_each_budget_tier(self):
        for name, limits in (('sram/timing', (3, 4, 5)), ('full-tests', (2, 4, 6)), ('liberty', (1, 2, 3))):
            with self.subTest(name=name):
                self.assertEqual(runner.CHECK_PROCESS_LIMITS[name], limits)
                self.assertEqual(tuple(runner.check_share(name, budget) for budget in (8, 12, 16)), limits)

    def assert_published_section_allowances(self, table):
        names = {label: name for name, label in runner.ALL_CHECKS.items()}
        for line in set_version.status_rows(table):
            label, _, seconds, _ = line[2:].split(' | ', 3)
            name = names[label]
            if seconds != '—':
                with self.subTest(name=name, wall_seconds=seconds):
                    wall_seconds = float(seconds)
                    if name in self.RELEASE_14_TIMINGS:
                        self.assertGreaterEqual(runner.SECTION_SECONDS[name], 2 * wall_seconds)
                        self.assertGreaterEqual(runner.section_timeout(name, 8), 6 * wall_seconds)
                    else:
                        self.assertGreaterEqual(runner.section_timeout(name, 8), 3 * wall_seconds)

    def test_published_sections_have_three_times_the_observed_run_time(self):
        self.assert_published_section_allowances((common.ROOT/'docs/status.md').read_bytes())

    def test_published_techlef_timing_can_increase_by_one_millisecond(self):
        label = runner.ALL_CHECKS['techlef']
        for seconds in ('0.126', '0.127'):
            self.assert_published_section_allowances(f'| {label} | pass | {seconds} | |\n'.encode())

    def test_sections_cover_loaded_estimates_from_standalone_runs(self):
        for name, seconds, minimum in (
                ('sram/pilot', 257.125, 3750),
                ('models/noise', 64.754, 975),
                ('pex/complete', 376.216, 0)):
            with self.subTest(name=name):
                self.assertGreaterEqual(runner.section_timeout(name, 8), max(15 * seconds, minimum))

    def test_standalone_checks_are_registered_without_kit_status_rows(self):
        paths = {
            'checks/digital/routed_power/check.py',
            'checks/digital/routed_rc/check.py',
            'checks/digital/routed_spef/check.py',
            'checks/digital/sram_ctrl/functional.py',
            'checks/digital/sram_ctrl/physical.py',
            'checks/digital/sram_ctrl/routed_power.py',
            'checks/digital/sram_ctrl/routed_spef.py',
            'checks/digital/sram_ctrl/score.py',
            'checks/io/banked_verilog.py',
            'checks/io/dual_domain_switching.py',
            'checks/io/liberty_v16_check.py',
            'checks/io/openroad/banked_active_ring.py',
            'checks/io/pvt_matrix_contract.py',
            'checks/io/routed_prototype.py',
            'checks/io/v16_pex_closure.py',
            'checks/liberty/power/check.py',
            'checks/liberty/power/clkbuf.py',
            'checks/liberty/power/production.py',
            'checks/mixed/comparator_compact_pex_check.py',
            'checks/mixed/comparator_package.py',
            'checks/mixed/comparator_pex_check.py',
            'checks/mixed/comparator_route.py',
            'checks/mixed/dual_domain_conversion_check.py',
            'checks/mixed/dual_domain_die_lvs.py',
            'checks/sram/pilot/family.py',
            'checks/sram/power/coupon.py',
            'checks/top/banked_ring_check.py',
            'checks/top/v20_floorplan_check.py',
            'checks/top/v20_power_ir_check.py',
            'checks/top/v20_preflight.py',
            'checks/top/v20_single_die_physical.py',
        }
        self.assertEqual(paths, runner.STANDALONE_SCRIPTS)
        self.assertEqual(len(runner.CHECKS), 60)
        self.assertFalse(paths.intersection(runner.SCRIPTS.values()))
        with patch.object(runner, 'STANDALONE_SCRIPTS', runner.STANDALONE_SCRIPTS - paths):
            self.assertLessEqual(paths, set(runner.unregistered()))

    def test_comparator_package_is_registered_for_direct_invocation(self):
        script = 'checks/mixed/comparator_package.py'
        self.assertIn(script, runner.STANDALONE_SCRIPTS)
        self.assertNotIn(script, runner.CHILD_SCRIPTS)
        self.assertNotIn(script, runner.SCRIPTS.values())
        self.assertEqual(runner.unregistered(), [])
        self.assertEqual(runner.missing_children(), [])
        with patch.object(runner, 'STANDALONE_SCRIPTS', set()):
            self.assertIn(script, runner.unregistered())

    def test_checks_start_longest_first_with_unknown_checks_at_the_front(self):
        checks = dict.fromkeys(('short', 'tie-b', 'new-b', 'long', 'tie-a', 'new-a'))
        seconds = {'short': 1, 'tie-b': 5, 'long': 10, 'tie-a': 5}
        with patch.object(runner, 'CHECKS', checks), patch.object(runner, 'TYPICAL_SECONDS', seconds):
            self.assertEqual(runner.check_order(), ['new-a', 'new-b', 'long', 'tie-a', 'tie-b', 'short'])

    def test_cli_help_and_unknown_arguments_do_not_start_work(self):
        for arguments, code in ((['--help'], 0), (['--unknown'], 2), (['drc'], 2)):
            output, errors = io.StringIO(), io.StringIO()
            from contextlib import redirect_stderr
            with self.subTest(arguments=arguments), patch.object(runner, 'job_budget') as budget, \
                    patch.object(runner, 'run_one') as check, redirect_stdout(output), redirect_stderr(errors):
                with self.assertRaises(SystemExit) as caught:
                    runner.run(arguments)
            self.assertEqual(caught.exception.code, code)
            self.assertIn('usage:', output.getvalue() + errors.getvalue())
            budget.assert_not_called()
            check.assert_not_called()
            result = run_with_cpu_limit([sys.executable, str(runner.ROOT/'checks/run_all.py'), *arguments],
                                        capture_output=True, text=True)
            self.assertEqual(result.returncode, code)
            self.assertIn('usage:', result.stdout + result.stderr)
            self.assertNotIn('Running ', result.stdout)

    def test_every_registered_native_check_without_tools_is_could_not_run(self):
        # full-tests is the pure Python suite, not a native-tool check.
        for name in runner.CHECKS:
            if name in ('full-tests', 'kit/inventory'):
                continue
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = runner.ROOT
                if name == 'sram/timing/samples':
                    # The child resolves the installed kit from its own checkout.
                    root = copytree(root, Path(directory)/'checkout', ignore=ignore_patterns(
                        '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
                    self.assertFalse((root/'build').exists())
                output = io.StringIO()
                environment = {**os.environ, 'PATH': '', 'ZPDK45_JOBS': '1',
                               'TOOLS_PREFIX': str(Path(directory)/'missing-tools')}
                codes = []

                launch = runner.launch_check

                def invoke(argv, **kwargs):
                    # Disable installed EDA Python extensions as well as binaries.
                    code = launch(cpu_limited_argv([argv[0], '-B', '-E', '-S', *argv[1:]]), **kwargs)
                    codes.append(code)
                    return code

                with patch.dict(os.environ, environment, clear=True), \
                        patch.object(runner, 'ROOT', root), \
                        patch.object(runner, 'BUILD', Path(directory)), \
                        patch.object(runner, 'launch_check', side_effect=invoke), \
                        redirect_stdout(output):
                    row = runner.run_one(name, 1)
                self.assertEqual(codes, [2], output.getvalue())
                self.assertEqual(row['status'], 'could not run')
                self.assertIn(name+': could not run', output.getvalue())
                self.assertNotIn(name+': fail', output.getvalue())
                raw = json.loads((Path(directory)/(name+'.json')).read_text())
                self.assertEqual(runner.validate_result(raw, name, 2)['status'], 'could not run')
                self.assertIn('error', raw)
                if name == 'sram/timing/samples':
                    self.assertIn('build/pdk: missing installed kit', raw['error'])

    def test_liberty_requires_all_tools_before_reading_the_release(self):
        from checks.liberty import check

        tools = ('sta', 'ngspice')
        for missing in tools:
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                bin_dir = root/'bin'
                bin_dir.mkdir()
                for tool in tools:
                    if tool != missing:
                        (bin_dir/tool).touch(mode=0o700)
                work = root/'work'
                with patch.dict(os.environ, TOOLS_PREFIX=directory), \
                        patch.object(check, 'validate_release') as validate_release:
                    with self.assertRaisesRegex(FileNotFoundError, f'^missing prefix program: {missing}$'):
                        check.validate(work)
                    validate_release.assert_not_called()
                    (bin_dir/missing).touch(mode=0o700)
                    self.assertIs(check.validate(work), validate_release.return_value)
                    validate_release.assert_called_once_with(work, check.ROOT/'liberty', False)

    def test_schema_and_exit_controls(self):
        row=dict(name='drc',status='pass',counts={'rules':158},tool_versions={'klayout':'0.30.7'},wall_seconds=1.2)
        self.assertEqual(runner.validate_result(row,'drc',0),row)
        for key, value in [('name', 'wrong'), ('status', 'unknown'), ('counts', []), ('tool_versions', None),
                           ('wall_seconds', -1), ('wall_seconds', float('nan')),
                           ('wall_seconds', float('inf')), ('wall_seconds', True)]:
            bad=dict(row,**{key:value})
            with self.subTest(key=key),self.assertRaises(ValueError):runner.validate_result(bad,'drc',0)
        with self.assertRaises(ValueError):runner.validate_result(row,'drc',1)
        with self.assertRaises(ValueError):runner.validate_result(dict(row,status='fail'),'drc',0)

    def test_stale_result_cannot_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            out=Path(directory)
            (out/'drc.json').write_text(json.dumps(dict(name='drc',status='pass')))
            output = io.StringIO()
            with (patch.object(runner, 'BUILD', out),
                  patch.object(runner, 'launch_check', return_value=1), redirect_stdout(output)):
                self.assertEqual(runner.run_one('drc')['status'],'could not run')
                self.assertFalse((out/'drc.json').exists())
            self.assertIn('drc: could not run', output.getvalue())

    def test_all_exit_statuses_and_result_errors(self):
        good=dict(name='drc',status='pass',counts={'rules':158},tool_versions={},wall_seconds=1.2)
        reason='simulator timeout in named-case'
        cases=[(0, good, 'pass'), (1, dict(good,status='fail'), 'fail'),
               (2, dict(good,status='fail',error=reason), 'could not run'),
               (2, dict(good,status='could not run',error=reason), 'could not run'),
               (3, good, 'could not run'), (-9, good, 'could not run'),
               (0, None, 'could not run'), (1, None, 'could not run'),
               (2, None, 'could not run'), (0, '{bad json', 'could not run'),
               (0, dict(good,status='fail'), 'could not run'),
               (1, good, 'could not run'), (2, good, 'could not run'),
               (0, dict(good,counts=[]), 'could not run')]
        for code,payload,status in cases:
            with self.subTest(code=code,payload=payload), tempfile.TemporaryDirectory() as directory:
                out=Path(directory)
                def process(argv, **kwargs):
                    if payload is not None:
                        (out/'drc.json').write_text(payload if isinstance(payload,str) else json.dumps(payload))
                    return code
                output=io.StringIO()
                with patch.object(runner,'BUILD',out), \
                     patch.object(runner, 'launch_check',side_effect=process), redirect_stdout(output):
                    row=runner.run_one('drc')
                self.assertEqual(row['status'],status)
                self.assertEqual(runner.exit_code([row]),int(status!='pass'))
                self.assertIn('drc: '+status,output.getvalue())
                table=runner.render([row],1,1)
                self.assertIn('| '+status+' |',table)
                if code==2 and payload and payload.get('error'):
                    self.assertIn(reason,output.getvalue())
                    self.assertIn(reason,table)
                if code not in (0,1,2):
                    self.assertIn('exit status '+str(code),row['error'])

    def test_missing_script_is_could_not_run(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(runner,'ROOT',Path(directory)), \
             patch.object(runner,'BUILD',Path(directory)), \
             patch.object(runner, 'launch_check') as process, redirect_stdout(output):
            row=runner.run_one('drc')
        self.assertEqual(row['status'],'could not run')
        self.assertIn('script is missing',row['error'])
        process.assert_not_called()
        self.assertIn('drc: could not run', output.getvalue())

    def test_unstarted_checks_are_not_run_and_fail_aggregate(self):
        for unregistered, missing, reason in (
            (['checks/new/check.py'], [], 'Check script is unregistered'),
            ([], ['checks/models/tt_targets.py'], 'Registered child script is missing'),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'docs').mkdir()
                output = io.StringIO()
                with patch.object(runner, 'ROOT', root), \
                     patch.object(runner, 'BUILD', root / 'build/checks'), \
                     patch.object(runner, 'CHECKS', {}), \
                     patch.object(runner, 'unregistered', return_value=unregistered), \
                     patch.object(runner, 'missing_children', return_value=missing), \
                     patch.object(runner.os, 'environ', dict(runner.os.environ)), \
                     patch.object(runner, 'run_one') as process, redirect_stdout(output):
                    self.assertEqual(runner.run([]), 1)
                process.assert_not_called()
                row, = json.loads((root / 'build/checks/results.json').read_text())['results']
                self.assertEqual(row['status'], 'not run')
                self.assertEqual(row['error'], reason)
                self.assertIn(row['name'] + ': not run: ' + reason, output.getvalue())
                table = (root / 'build/checks/status.md').read_text()
                self.assertFalse((root / 'docs/status.md').exists())
                self.assertIn('| not run |', table)
                self.assertIn(reason, table)

    def test_many_errors_have_short_reason_and_complete_log(self):
        errors = [f'failure {index}: deliberate library | defect' for index in range(400)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root / 'drc.json'
            def check(work):
                raise common.CheckFailure(errors, {'completed': 400}, {})
            with patch.object(common, 'BUILD', root), \
                 patch('sys.argv', ['check', '--out', str(out)]), redirect_stdout(io.StringIO()):
                self.assertEqual(common.main('drc', check), 1)
            row = json.loads(out.read_text())
            reason = errors[0] + '; 399 further errors; see build/checks/drc/error.log'
            self.assertEqual(row['error'], reason)
            log = (root / 'drc/error.log').read_text()
            for error in errors:
                self.assertIn(error, log)
            table = runner.render([row], 1, 1)
            self.assertIn(reason.replace('|', '\\|'), table)
            self.assertNotIn(errors[1], table)
            self.assertLess(len(table), 1000)

    def test_multiline_child_reason_is_shortened_in_table(self):
        errors = ['first | fault', '', 'second fault', 'third fault']
        row = dict(name='models/grid', status='could not run', counts={}, error='\n'.join(errors))
        table = runner.render([row], 1, 1)
        self.assertIn('first \\| fault; 2 further errors; see build/checks/models/grid.log', table)
        self.assertNotIn('second fault', table)
        self.assertNotIn('third fault', table)
        self.assertEqual(runner.summary(row), 'models/grid: could not run: first | fault; 2 further errors')

    def test_single_error_summary_has_no_further_errors(self):
        self.assertEqual(common.error_summary('  one\t fault \n\n'), 'one fault')
        self.assertEqual(common.error_summary(' \n'), '')

    def test_raw_subprocess_timeout_hides_command_paths_in_status(self):
        for command in ([str(common.ROOT/'build/tools/bin/ngspice'), str(common.BUILD/'probe.cir')],
                        ['ngspice', r'Q:\fixture\probe.cir']):
            with self.subTest(command=command):
                row = dict(name='models/noise', status='could not run', counts={},
                           error=str(TimeoutExpired(command, 60)))
                table = runner.render([row], 1, 1)
                self.assertIn('Command timed out after 60 seconds', table)
                self.assertNotIn(str(command), table)
                self.assertNotIn('probe.cir', table)

    def test_historical_failed_page_with_relative_timeout_still_authenticates(self):
        name = 'models/noise'
        label = runner.ALL_CHECKS[name]
        row = dict(name=name, status='fail', wall_seconds=60, counts={})
        with (patch.object(runner, 'CHECKS', {name: label}),
              tempfile.TemporaryDirectory() as directory,
              patch.object(set_version, 'ROOT', Path(directory))):
            historical = runner.render_legacy([row], 60, 8, 3600).encode()
            empty_row = f'| {label} | fail | 60.0 |  |'.encode()
            original_row = (f"| {label} | fail | 60.0 | Command 'ngspice benches/nominal.cir'"
                            ' timed out after 60 seconds |').encode()
            self.assertIn(empty_row, historical)
            historical = historical.replace(empty_row, original_row)
            row['error'] = str(TimeoutExpired('ngspice benches/nominal.cir', 60))
            inputs = {name: 'a' * 64}
            common.write_json(Path(directory)/'build/checks/results.json', {
                'results': [row], 'input_digests': inputs, 'exit_code': 1,
                'wall_seconds': 60, 'process_budget': 8, 'budget_seconds': 3600,
                'over_budget': False, 'status_sha256': sha256(historical).hexdigest(),
            })
            self.assertEqual(runner.render_legacy([row], 60, 8, 3600).encode(), historical)
            self.assertEqual(set_version.result_inputs(historical, runner),
                             set_version.bind_inputs(historical, inputs))

    def test_nonzero_native_commands_report_safe_log_paths(self):
        argv = [sys.executable, '-c', 'raise SystemExit(1)']
        with tempfile.TemporaryDirectory() as directory:
            external = Path(directory)/'tool.log'
            root = external.parent/'checkout'
            (root/'build').mkdir(parents=True)
            relative = Path(os.path.relpath(root/'build/tool.log'))
            for command in (common.command, check_tools.guarded_command):
                for log, expected in ((relative, 'build/tool.log'), (external, 'tool.log')):
                    with (self.subTest(command=command.__name__, log=log),
                          patch.object(common, 'ROOT', root),
                          patch.object(check_tools, 'ROOT', root),
                          self.assertRaises(RuntimeError) as caught):
                        command(argv, log, timeout=10)
                    self.assertEqual(str(caught.exception), f'Native command failed; see {expected}')

    def test_every_check_uses_runner_interpreter(self):
        for name in runner.CHECKS:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                def process(argv, **kwargs):
                    common.write_json(argv[-1],dict(name=name,status='pass',counts={},
                        tool_versions={},wall_seconds=0))
                    return 0
                with patch.object(runner,'BUILD',Path(directory)), \
                     patch.object(runner, 'launch_check',side_effect=process) as run, \
                     redirect_stdout(output := io.StringIO()):
                    self.assertEqual(runner.run_one(name)['status'],'pass')
                self.assertEqual(run.call_args.args[0][0],runner.sys.executable)
                self.assertEqual(run.call_args.kwargs['timeout'],
                                 runner.section_timeout(name, common.job_budget()))
                self.assertIn(name+': pass', output.getvalue())

    def test_completed_native_verdicts_across_old_boundary(self):
        program = """
import json, os, sys
from pathlib import Path
status = os.environ['FIXTURE_VERDICT']
Path(sys.argv[-1]).write_text(json.dumps(dict(
    name='fixture', status=status, counts={'completed': 1}, tool_versions={}, wall_seconds=1.234)))
sys.exit(int(status == 'fail'))
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root/'check.py'
            script.write_text(program)
            with (patch.object(runner, 'ROOT', root), patch.object(runner, 'BUILD', root/'build'),
                  patch.object(runner, 'CHECKS', {'fixture': 'Fixture check'}),
                  patch.object(runner, 'SCRIPTS', {'fixture': script.name}),
                  patch.object(runner, 'unregistered', return_value=[]),
                  patch.object(runner, 'missing_children', return_value=[]),
                  patch.object(runner, 'input_digests', return_value={}),
                  patch.dict(os.environ, ZPDK45_JOBS='2'), redirect_stdout(io.StringIO()) as output):
                for status in ('pass', 'fail'):
                    with patch.dict(os.environ, FIXTURE_VERDICT=status):
                        row = runner.run_one('fixture', 2)
                    for elapsed in (3599, 3601):
                        with (self.subTest(status=status, elapsed=elapsed),
                              patch.object(runner, 'run_checks', return_value=[row]),
                              patch.object(runner, 'time') as clock):
                            clock.monotonic.side_effect = [0, elapsed]
                            self.assertEqual(runner.run([]), int(status == 'fail'))
                            record = json.loads((root/'build/results.json').read_bytes())
                            self.assertEqual(record['results'], [row])
                            self.assertEqual(record['wall_seconds'], elapsed)
                            self.assertEqual(record['exit_code'], int(status == 'fail'))
                            page = (root/'build/status.md').read_text()
                            self.assertIn(f'| Fixture check | {status} | 1.234 | completed: 1 |', page)
                            self.assertIn(f'{elapsed}.0 seconds; process budget: 2', page)
                self.assertNotIn('exceeded', output.getvalue())

    def test_check_watchdog_reaps_detached_children_and_runs_the_next_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build = root/'build'
            marker = root/'tree'
            program = """
import json, os, subprocess, sys
from pathlib import Path
out = Path(sys.argv[-1])
row = dict(name=out.stem, status='pass', counts={}, tool_versions={}, wall_seconds=0)
out.write_text(json.dumps(row))
if out.stem == 'drc':
    (out.parent/'root-pid').write_text(str(os.getpid()))
    print('partial DRC output', flush=True)
    subprocess.run(FIXTURE_COMMAND, check=True)
""".replace('FIXTURE_COMMAND', repr(detached_sleeping_tree(marker)))
            script = root/'check.py'
            script.write_text(program)
            names = ('drc', 'techlef')
            docs = root/'docs'
            docs.mkdir()
            for path in (docs/'status.md', docs/'status.inputs.toml'):
                path.write_text('previous publication\n')
            launch = runner.launch_check
            with (patch.object(runner, 'ROOT', root), patch.object(runner, 'BUILD', build),
                  patch.object(runner, 'CHECKS', dict(zip(names, names))),
                  patch.object(runner, 'SCRIPTS', dict.fromkeys(names, script.name)),
                  patch.object(runner, 'unregistered', return_value=[]),
                  patch.object(runner, 'missing_children', return_value=[]),
                  patch.object(runner, 'input_digests', return_value={}),
                  patch.object(runner, 'division', return_value=1),
                  patch.object(runner, 'launch_check', wraps=launch) as watched,
                  patch.object(runner, 'section_timeout', side_effect=(1.0, runner.section_timeout('techlef', 2))),
                  patch.dict(os.environ, ZPDK45_JOBS='2'), redirect_stdout(io.StringIO())):
                self.assertEqual(runner.run([]), 1)
            self.assertEqual([call.kwargs['timeout'] for call in watched.call_args_list],
                             [1.0, runner.section_timeout('techlef', 2)])
            record = json.loads((build/'results.json').read_bytes())
            self.assertEqual([(row['name'], row['status']) for row in record['results']],
                             [('drc', 'could not run'), ('techlef', 'pass')])
            self.assertIn('drc hung after 1 seconds', record['results'][0]['error'])
            self.assertFalse((build/'drc.json').exists())
            self.assertIn('partial DRC output', (build/'drc.log').read_text())
            self.assertIn('drc hung', (build/'drc.log').read_text())
            assert_reaped(self, int((build/'root-pid').read_text()))
            assert_detached_tree_reaped(self, marker)
            for path in (docs/'status.md', docs/'status.inputs.toml'):
                self.assertEqual(path.read_text(), 'previous publication\n')

    def test_failed_check_reaps_detached_children_before_releasing_its_slot(self):
        self.check_detached_descendants_before_slot_reuse('fail', 1, 'fail')

    def test_successful_exit_with_invalid_result_reaps_descendants_before_releasing_its_slot(self):
        for result in ('{', None):
            with self.subTest(result=result):
                self.check_detached_descendants_before_slot_reuse(result, 0, 'could not run')

    def check_detached_descendants_before_slot_reuse(self, result, code, expected_status):
        with tempfile.TemporaryDirectory() as directory, fixture_processes('failed check'):
            root = Path(directory)
            build = root/'build'
            build.mkdir()
            marker = root/'tree'
            script = root/'check.py'
            script.write_text(f'''
import json, subprocess, sys, time
from pathlib import Path
out = Path(sys.argv[-1])
name = out.relative_to({str(build)!r}).with_suffix('').as_posix()
marker = Path({str(marker)!r})
counts = {{}}
if name == 'sram/timing':
    subprocess.Popen({detached_sleeping_tree(marker)!r})
    deadline = time.monotonic() + 5
    while not marker.exists() or len(marker.read_text().split()) < 3:
        if time.monotonic() >= deadline:
            raise TimeoutError('detached process fixture did not start')
        time.sleep(.01)
    if {result!r} == 'fail':
        out.write_text(json.dumps(dict(name=name, status='fail', counts=counts, tool_versions={{}}, wall_seconds=0)))
    elif {result!r} is not None:
        out.write_text({result!r})
    sys.exit({code})
else:
    counts['remaining'] = sum(Path('/proc', pid).exists() for pid in marker.read_text().split())
    out.write_text(json.dumps(dict(name=name, status='pass', counts=counts, tool_versions={{}}, wall_seconds=0)))
''')
            names = ('sram/timing', 'drc')
            with (patch.object(runner, 'ROOT', root), patch.object(runner, 'BUILD', build),
                  patch.object(runner, 'CHECKS', dict.fromkeys(names)),
                  patch.object(runner, 'SCRIPTS', dict.fromkeys(names, script.name)),
                  patch.object(runner, 'check_order', return_value=names), redirect_stdout(io.StringIO())):
                timing, drc = runner.run_checks(1)
            self.assertEqual((timing['status'], drc['status']), (expected_status, 'pass'))
            if code == 0:
                self.assertIn('Missing or invalid result', timing['error'])
            self.assertEqual(drc['counts']['remaining'], 0)
            assert_detached_tree_reaped(self, marker)

    def test_invalid_watchdog_receipt_blocks_reuse_of_the_slot(self):
        for payload in (b'', b'{', b'\xff', b'null', b'{}', b'{"returncode": false}', b'{"hang": 1}'):
            watchdog = f"""
import os, sys
os.write(int(sys.argv[2]), b'123\\n' + {payload!r})
sys.exit(1)
"""
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                script = root/'check.py'
                script.touch()
                names = ('sram/timing', 'drc')
                with (patch.object(runner, 'ROOT', root), patch.object(runner, 'BUILD', root),
                      patch.object(runner, 'CHECKS', dict.fromkeys(names)),
                      patch.object(runner, 'SCRIPTS', dict.fromkeys(names, script.name)),
                      patch.object(runner, 'check_order', return_value=names),
                      patch.object(runner, 'CHECK_WATCHDOG', watchdog), redirect_stdout(io.StringIO()) as output):
                    with self.assertRaisesRegex(RuntimeError, 'sram/timing watchdog exited without confirming'):
                        runner.run_checks(1)
                self.assertNotIn('Running drc', output.getvalue())

    def test_weighted_scheduler_waits_for_core_export_before_functional(self):
        names = ('sram/core', 'sram/functional', 'independent')
        for budget in (1, 2, 4, 8, 12):
            core_exported = Event()
            independent_started = Event()

            def core(name, jobs, store):
                if budget > 2:
                    self.assertTrue(independent_started.wait(5))
                core_exported.set()
                return name

            def check(name, jobs, store):
                if name == 'sram/functional':
                    self.assertTrue(core_exported.is_set())
                else:
                    independent_started.set()
                return name

            with (self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory,
                  patch.object(runner, 'BUILD', Path(directory)),
                  patch.object(runner, 'CHECKS', dict.fromkeys(names)),
                  patch.object(runner, 'check_order', return_value=names),
                  patch.object(runner, 'run_core_with_export', side_effect=core),
                  patch.object(runner, 'run_one', side_effect=check)):
                self.assertEqual(runner.run_checks(budget), list(names))

    def test_pending_check_that_cannot_fit_raises(self):
        fits_comparison = unittest.mock.Mock(side_effect=[True, AssertionError('scheduler retried without progress')])

        class OversizedShare(int):
            def __gt__(self, other):
                return fits_comparison(other)

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(runner, 'BUILD', Path(directory)),
              patch.object(runner, 'check_order', return_value=['drc']),
              patch.object(runner, 'check_share', return_value=OversizedShare(3))):
            with self.assertRaisesRegex(RuntimeError, "No pending check fits.*'drc': 3"):
                runner.run_checks(2)
        fits_comparison.assert_called_once_with(2)

    def test_common_check_outcomes_preserve_reason_and_counts(self):
        cases=[(None,0,'pass'), (AssertionError('kit defect'),1,'fail'),
               (common.CheckFailure(['matrix defect'], {'completed': 2}, {'tool': 'pinned'},
                                    measurements={'peak_process_rss_kib': 3}), 1, 'fail'),
               (FileNotFoundError('missing tool'),2,'could not run'),
               (TimeoutError('time limit'),2,'could not run'),
               (ValueError('checker defect'),2,'could not run')]
        for error,code,status in cases:
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory:
                out=Path(directory)/'out.json'
                def check(work):
                    if error is not None: raise error
                    return dict(counts={'completed':2},tool_versions={'tool':'pinned'})
                with patch.object(common,'BUILD',Path(directory)), \
                     patch('sys.argv',['check','--out',str(out)]), redirect_stdout(io.StringIO()):
                    self.assertEqual(common.main('fixture',check),code)
                row=json.loads(out.read_text())
                self.assertEqual(row['status'],status)
                runner.validate_result(row,'fixture',code)
                if error is not None: self.assertIn(str(error),row['error'])
                if error is None or isinstance(error,common.CheckFailure):
                    self.assertEqual(row['counts'],{'completed':2})
                if isinstance(error, common.CheckFailure):
                    self.assertEqual(row['measurements'], {'peak_process_rss_kib': 3})

    def test_table_key_numbers_ignore_digital_check_measurements(self):
        for name in ('digital/counter', 'digital/divider', 'digital/fracn'):
            row = dict(name=name, status='pass', counts={'routing_violations': 0})
            first = dict(row, measurements={'check_stage_wall_seconds': {'lvs': 70},
                                            'peak_process_rss_kib': 577332})
            second = dict(row, measurements={'check_stage_wall_seconds': {'lvs': 73},
                                             'peak_process_rss_kib': 578122})
            self.assertEqual(runner.render([first], 100, 2), runner.render([second], 100, 2))
            self.assertEqual(runner.display_counts(first), {'routing violations': 0})

    def test_table_labels_passes_with_nonzero_known_counts(self):
        cases = (
            ('target misses', 'pass', {'targets_met': 52, 'known_target_misses': 4},
             'pass (known failures listed)', 'targets met: 52; known target misses: 4'),
            ('known failures', 'pass', {'known_failures': 11},
             'pass (known failures listed)', 'known failures: 11'),
            ('zero count', 'pass', {'known_failures': 0}, 'pass', 'known failures: 0'),
            ('other count', 'pass', {'unknown_failures': 2}, 'pass', 'unknown failures: 2'),
            ('failed check', 'fail', {'known_failures': 11}, 'fail', 'known failures: 11'),
        )
        rows = [dict(name=name, status=status, counts=counts, wall_seconds=1.2)
                for name, status, counts, _, _ in cases]
        table = runner.render(rows, 10, 6)
        for name, _, _, result, numbers in cases:
            with self.subTest(name=name):
                self.assertIn(f'| {name} | {result} | 1.2 | {numbers} |', table.splitlines())
        self.assertIn('10.0 seconds', table)
