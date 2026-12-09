# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Result collection fails closed on absent, malformed and contradictory output."""
from copy import deepcopy
from concurrent.futures import FIRST_COMPLETED, Future
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from runpy import run_path
from shutil import copytree, ignore_patterns
import signal
from subprocess import Popen, TimeoutExpired, run as run_process
import sys
import tempfile
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from checks import run_all as runner
from checks import common
from checks.status_inputs import input_digests, installed_digest, record_install
from env import check_tools, lock
from generators.digital.librelane import install
from generators.klayout import set_version
from tests.hvt_fit_fixture import assert_detached_tree_reaped, assert_reaped, detached_sleeping_tree, fixture_processes


INVALID_JSON_VALUES = ('{"key": 0, "key": 1}', 'NaN', 'Infinity', '-Infinity', '1e999', '-1e999')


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

    def test_slot_cap_flag_selects_initial_process_shares_at_each_tier(self):
        for flag, full, liberty, layout in ((None, (4, 8, 12), (2, 4, 6), (2, 3, 4)),
                                           ('1', (2, 4, 6), (1, 2, 3), (2, 2, 2))):
            with patch.dict(os.environ), patch.object(sys, 'path', sys.path.copy()):
                if flag is None:
                    os.environ.pop('ZPDK45_LEGACY_SLOT_CAPS', None)
                else:
                    os.environ['ZPDK45_LEGACY_SLOT_CAPS'] = flag
                policy = SimpleNamespace(**run_path(runner.__file__))
            self.assertEqual(policy.ELASTIC_CHECKS, ('full-tests', 'sram/timing'), flag)
            for name, limits in (('sram/timing', (3, 5, 8)), ('full-tests', full), ('liberty', liberty),
                                 ('lvs', layout), ('pcells', layout)):
                with self.subTest(flag=flag, name=name):
                    fixed = flag == '1' and name in ('lvs', 'pcells')
                    self.assertEqual(name in policy.TWO_PROCESS_CHECKS, fixed)
                    self.assertEqual(policy.CHECK_PROCESS_LIMITS.get(name), None if fixed else limits)
                    for budget, limit in zip((8, 12, 16), limits):
                        self.assertEqual(policy.check_share(name, budget), min(budget // 2, limit))
        self.assertEqual(runner.check_share('sram/timing', 20), 8)
        for budget in range(1, 65):
            with self.subTest(budget=budget):
                self.assertLessEqual(runner.check_share('sram/timing', budget), max(1, budget // 2))

    def test_elastic_timing_uses_idle_slots_while_large_check_is_pending(self):
        budget, concurrent = 20, 12
        timing, large = 'sram/timing', 'full-tests'
        names = (timing, *(f'light-{index}' for index in range(28)), large)
        shares = {name: runner.check_share(name, budget) for name in names}
        running = {}
        pending = set(names)
        allocations = {}
        timeline = []
        available = budget

        def grant_slots(path, granted, capacity):
            nonlocal available
            self.assertEqual(capacity, budget)
            # The initial grant precedes the timing submission.
            if path.name == 'sram-timing-slots.json' and timing in allocations:
                available -= granted - allocations[timing]
                allocations[timing] = granted
                self.assertEqual(available + sum(allocations.values()), budget)

        def submit(check, name, share, store):
            nonlocal available
            self.assertLess(len(running), concurrent)
            self.assertGreaterEqual(available, share)
            available -= share
            pending.remove(name)
            allocations[name] = share
            running[name] = Future()
            return running[name]

        def complete_one(active, *, return_when):
            nonlocal available
            self.assertEqual(return_when, FIRST_COMPLETED)
            self.assertEqual(active, {future: allocations[name] for name, future in running.items()})
            self.assertGreaterEqual(available, 0)
            self.assertEqual(available + sum(active.values()), budget)
            largest_pending = max((shares[name] for name in pending), default=0)
            granted = allocations[timing]
            self.assertLessEqual(granted, budget - largest_pending)
            timeline.append((len(pending), largest_pending, granted, available))
            name = next((name for name in running if name != timing), timing)
            future = running.pop(name)
            available += allocations.pop(name)
            future.set_result(name)
            return {future}, active.keys() - {future}

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(runner, 'BUILD', Path(directory)),
              patch.object(runner, 'check_order', return_value=names),
              patch.object(runner, 'ThreadPoolExecutor') as pool,
              patch.object(runner, '_write_slot_grant', side_effect=grant_slots),
              patch.object(runner, 'wait', side_effect=complete_one)):
            pool.return_value.__enter__.return_value.submit.side_effect = submit
            self.assertEqual(runner.run_checks(budget), list(names))
            pool.assert_called_once_with(max_workers=concurrent)
        reserve = shares[large]
        self.assertEqual(timeline[0], (18, reserve, 9, 0))
        self.assertIn((1, reserve, budget - reserve, 0), timeline)
        self.assertIn((0, 0, budget - reserve, 0), timeline)
        self.assertEqual(timeline[-1], (0, 0, 20, 0))
        self.assertEqual(available, budget)

    def test_multi_elastic_water_filling_and_deadlock_freedom(self):
        elastic = ('full-tests', 'sram/timing')
        large = ('large-a', 'large-b')
        for budget in (8, 12, 16, 20):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory:
                names = (*elastic, *large)
                shares = {name: 6 if name in large else runner.check_share(name, budget) for name in names}
                pending = dict(shares)
                running = {}
                allocations = {}
                previous = {}
                started = {}
                finished_checks = []
                paths = {}
                grants = {}
                joined = []
                headrooms = []
                available = budget
                write_grant = runner._write_slot_grant

                def write(path, slots, capacity):
                    nonlocal available
                    name = next(name for name in elastic if path.name == f"{name.replace('/', '-')}-slots.json")
                    self.assertEqual(capacity, budget)
                    if name in running:
                        self.assertGreater(slots, allocations[name])
                        available -= slots - allocations[name]
                        allocations[name] = slots
                        self.assertGreaterEqual(available, 0)
                        self.assertEqual(available + sum(allocations.values()), budget)
                    else:
                        self.assertEqual(slots, shares[name])
                    paths[name] = path
                    grants[name] = slots
                    write_grant(path, slots, capacity)

                def submit(check, name, share, store):
                    nonlocal available
                    self.assertEqual(share, pending.pop(name))
                    self.assertLessEqual(share, available)
                    if name in elastic:
                        self.assertEqual(check.keywords['elastic_slots'], paths[name])
                        self.assertEqual(paths[name].parent, Path(store))
                    running[name] = Future()
                    allocations[name] = previous[name] = share
                    started[name] = len(finished_checks)
                    available -= share
                    return running[name]

                def complete_one(active, *, return_when):
                    nonlocal available
                    self.assertEqual(return_when, FIRST_COMPLETED)
                    self.assertEqual(active, {future: allocations[name] for name, future in running.items()})
                    self.assertEqual(available + sum(active.values()), budget)
                    self.assertGreaterEqual(available, 0)
                    headroom = max(pending.values(), default=0)
                    current = [name for name in elastic if name in running]
                    if headroom and current:
                        headrooms.append(headroom)
                    expected = {name: previous[name] for name in current}
                    before_growth = sum(expected.values())
                    free = budget - sum(previous[name] for name in running)
                    growth = min(free, max(0, budget - headroom - before_growth))
                    if current:
                        for _ in range(growth):
                            expected[min(expected, key=expected.__getitem__)] += 1
                    for name in current:
                        self.assertEqual(allocations[name], expected[name])
                        self.assertEqual(json.loads(paths[name].read_text()),
                                         dict(granted=allocations[name], max=budget))
                    if len(current) == len(elastic):
                        joined.append(tuple(allocations[name] for name in current))
                    # Release the large checks first when they fit.
                    finished = next((name for name in running if name in large), current[0] if current else None)
                    future = running.pop(finished)
                    available += allocations.pop(finished)
                    previous.update(allocations)
                    finished_checks.append(finished)
                    future.set_result(finished)
                    return {future}, active.keys() - {future}

                with (patch.object(runner, 'BUILD', Path(directory)),
                      patch.object(runner, 'check_share', side_effect=lambda name, _: shares[name]),
                      patch.object(runner, 'check_order', return_value=names),
                      patch.object(runner, 'ThreadPoolExecutor') as pool,
                      patch.object(runner, '_write_slot_grant', side_effect=write),
                      patch.object(runner, 'wait', side_effect=complete_one)):
                    pool.return_value.__enter__.return_value.submit.side_effect = submit
                    self.assertEqual(runner.run_checks(budget), list(names))
                self.assertIn(6, headrooms)
                self.assertEqual(tuple(started[name] for name in elastic), (0,) * len(elastic))
                self.assertEqual(joined[0], tuple(shares[name] for name in elastic))
                large_fits = sum(joined[0]) + shares[large[0]] <= budget
                self.assertEqual(joined[-1], (10, 10) if large_fits else joined[0])
                last = elastic[-1]
                self.assertEqual(grants[last], budget if shares[last] + shares[large[0]] <= budget else shares[last])
                self.assertEqual(available, budget)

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
        'checks/lvs/power_erc.py',
        'checks/models/qualification_matrix.py',
        'checks/pex/kelvin.py',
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
        self.assertEqual(len(paths), 34)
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
        cases.extend((0, json.dumps(good)[:-1] + ', "probe": ' + value + '}', 'could not run')
                     for value in INVALID_JSON_VALUES)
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

    def test_child_log_replaces_aliases_without_touching_public_file(self):
        program = "import sys\nprint('fresh stdout')\nprint('fresh stderr', file=sys.stderr)"
        child = [sys.executable, '-B', '-c', program]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public = root/'status.md'
            public.write_bytes(b'published status\n')
            logs = root/'checks/digital'
            logs.mkdir(parents=True)
            for link in (os.link, os.symlink):
                with self.subTest(alias=link.__name__):
                    log = logs/f'{link.__name__}.log'
                    link(public, log)
                    with log.open('rb') as previous:
                        old = os.fstat(previous.fileno())
                        code = runner.launch_check(child, name='digital/counter', env=os.environ.copy(),
                                                   log=log, timeout=10)
                        self.assertEqual(code, 0)
                        self.assertTrue(os.path.samestat(public.stat(), old))
                        self.assertEqual(public.stat().st_mtime_ns, old.st_mtime_ns)
                        self.assertEqual(previous.read(), b'published status\n')
                        self.assertEqual(public.read_bytes(), b'published status\n')
                        self.assertFalse(log.is_symlink())
                        self.assertFalse(os.path.samestat(log.stat(), old))
                        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
                        self.assertEqual(log.read_bytes(), b'fresh stdout\n\nfresh stderr\n')

    def test_child_log_refuses_symlinked_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public = root/'docs'
            public.mkdir()
            logs = root/'checks'
            logs.symlink_to(public, target_is_directory=True)
            with self.assertRaises(OSError):
                runner.launch_check([sys.executable, '-B', '-c', 'print("child")'], name='fixture',
                                    env=os.environ.copy(), log=logs/'nested/check.log', timeout=10)
            self.assertEqual(list(public.iterdir()), [])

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
        invalid = (b'', b'{', b'\xff', b'null', b'{}', b'{"returncode": false}', b'{"hang": 1}',
                   b'{"returncode": 2, "returncode": 0}')
        invalid += tuple(b'{"hang": ' + value.encode() + b', "cleanup_error": ""}'
                         for value in INVALID_JSON_VALUES)
        for payload in invalid:
            watchdog = f"""
import os, sys
os.write(int(sys.argv[2]), b'123\\n' + {payload!r})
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

    def test_watchdog_releases_elastic_reservation_only_after_confirmed_cleanup(self):
        for error, blocked_log in (('', False), ('injected reap failure', False), ('injected reap failure', True)):
            with self.subTest(error=error, blocked_log=blocked_log), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                script = root/'check.py'
                script.touch()
                timing = 'sram/timing'
                if blocked_log:
                    (root/f'{timing}.log').mkdir(parents=True)
                names = (timing, 'drc') if error else (timing,)
                receipt = json.dumps(dict(hang=1, cleanup_error=error)).encode()
                watchdog = f'import os, sys; os.write(int(sys.argv[2]), {b"123\n" + receipt!r})'
                active_reservations = []

                def observe_wait(active, **kwargs):
                    self.assertEqual(list(active.values()), [20 - (runner.check_share('drc', 20) if error else 0)])
                    active_reservations.append(active)
                    return wait_for_checks(active, **kwargs)

                wait_for_checks = runner.wait
                with (patch.object(runner, 'ROOT', root), patch.object(runner, 'BUILD', root),
                      patch.object(runner, 'CHECKS', dict.fromkeys(names)),
                      patch.object(runner, 'SCRIPTS', dict.fromkeys(names, script.name)),
                      patch.object(runner, 'check_order', return_value=names),
                      patch.object(runner, 'division', return_value=1),
                      patch.object(runner, 'wait', side_effect=observe_wait),
                      patch.object(runner, 'CHECK_WATCHDOG', watchdog), redirect_stdout(io.StringIO()) as output):
                    if error:
                        with self.assertRaisesRegex(runner.WatchdogCleanupError, error):
                            runner.run_checks(20)
                        self.assertTrue(active_reservations[0])
                        self.assertNotIn('Running drc', output.getvalue())
                    else:
                        row, = runner.run_checks(20)
                        self.assertEqual(row['status'], 'could not run')
                        self.assertIn('hung', row['error'])
                        self.assertEqual(active_reservations, [{}])

    def test_interrupted_developer_run_blocks_cold_run_until_detached_worker_exits(self):
        with tempfile.TemporaryDirectory() as directory, fixture_processes('interrupted check-dev') as children:
            root = Path(directory)
            runner_path = root/'checks/run_all.py'
            runner_path.parent.mkdir()
            source = Path(runner.__file__).read_text()
            entry = source.rindex('\nif __name__')
            runner_path.write_text(source[:entry] + """
ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT/'build/checks'
CHECKS = {'drc': 'Fixture'}
SCRIPTS = {'drc': 'check.py'}
unregistered = missing_children = lambda: []
input_digests = lambda *args: {}
""" + source[entry:])
            build = root/'build/checks'
            script = """
import sys, time
from pathlib import Path
out = Path(sys.argv[1])
out.with_suffix('.ready').touch()
deadline = time.monotonic() + 15
while not out.with_suffix('.finish').exists():
    if time.monotonic() >= deadline:
        raise TimeoutError('fixture subprocess was not released')
    time.sleep(.01)
out.write_text('late developer result')
"""
            (root/'check.py').write_text(f"""
import json, os, subprocess, sys
from pathlib import Path
out = Path(sys.argv[-1])
if os.environ.get('FIXTURE_DEVELOPER'):
    subprocess.run([sys.executable, '-c', {script!r}, str(out)], start_new_session=True, check=True)
else:
    out.write_text(json.dumps(dict(name='drc', status='pass', counts={{}}, tool_versions={{}}, wall_seconds=1)))
""")
            command = [sys.executable, '-B', str(runner_path)]
            env = {**os.environ, 'PYTHONPATH': str(common.ROOT), 'PYTHONDONTWRITEBYTECODE': '1', 'ZPDK45_JOBS': '1'}
            developer = Popen([*command, '--reuse-clean', str(build/'results.json')], cwd=root,
                              env=dict(env, FIXTURE_DEVELOPER='1'), start_new_session=True)
            children.append(developer)
            try:
                deadline = monotonic() + 10
                while not (build/'drc.ready').exists():
                    self.assertIsNone(developer.poll())
                    self.assertLess(monotonic(), deadline)
                    sleep(.01)
                os.killpg(developer.pid, signal.SIGTERM)
                self.assertEqual(developer.wait(timeout=10), -signal.SIGTERM)
                busy = run_process(command, cwd=root, env=env, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(busy.returncode, 0)
                self.assertIn('Another check is already running', busy.stderr)
                self.assertFalse((build/'results.json').exists())
            finally:
                (build/'drc.finish').touch()
            deadline = monotonic() + 10
            while True:
                try:
                    with runner.checkout_lock(root/'build'):
                        break
                except ValueError:
                    self.assertLess(monotonic(), deadline)
                    sleep(.01)
            self.assertEqual((build/'drc.json').read_text(), 'late developer result')
            cold = run_process(command, cwd=root, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(cold.returncode, 0, cold.stderr)
            record = json.loads((build/'results.json').read_bytes())
            self.assertIs(record['cold'], True)
            self.assertEqual(record['results'][0]['status'], 'pass')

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


class ReuseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.build = self.root/'build/checks'
        self.results = self.build/'results.json'
        self.enterContext(patch.object(runner, 'ROOT', self.root))
        self.enterContext(patch.object(runner, 'BUILD', self.build))
        self.enterContext(patch.object(runner, 'unregistered', return_value=[]))
        self.enterContext(patch.object(runner, 'missing_children', return_value=[]))
        self.enterContext(patch.object(runner, 'input_digests', side_effect=lambda root, names: dict.fromkeys(
            names, 'a' * 64)))
        # Keep the installed launcher symlinks outside the repository input snapshot.
        self.prefix = self.root/'tool-prefix'
        self.enterContext(patch.dict(os.environ, {'ZPDK45_JOBS': '2', 'TOOLS_PREFIX': str(self.prefix)}))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        digital = runner.digital_tools
        for name in set(runner.TOOL_EXECUTABLES) - digital.PROGRAMS.keys():
            self.write_file(self.prefix/'bin'/name, b'#!/bin/sh\nexit 0\n').chmod(0o755)
        bindings = self.prefix/'site-packages'
        dist = bindings/'klayout-0.30.7.dist-info'
        self.klayout_metadata = self.write_file(dist/'METADATA', b'Name: klayout\nVersion: 0.30.7\n')
        self.klayout_helper = self.write_file(bindings/'klayout/db/pcell_declaration_helper.py')
        self.klayout_binary = self.write_file(bindings/'klayout/dbcore.so', b'KLayout binary fixture')
        modules = {'klayout.db': self.write_file(bindings/'klayout/db/__init__.py'),
                   'klayout.dbcore': self.klayout_binary}
        self.enterContext(patch.object(runner.metadata, 'distribution', return_value=runner.metadata.Distribution.at(
            dist)))
        self.enterContext(patch.object(runner, 'import_module', side_effect=lambda name: SimpleNamespace(
            __file__=modules[name])))
        self.runtime = self.prefix/digital.RUNTIME
        loader_bytes = b'loader fixture'
        self.write_file(self.runtime/digital.LOADER, loader_bytes).chmod(0o755)
        for name, program in digital.PROGRAMS.items():
            self.write_file(self.runtime/program, f'{name} program fixture'.encode()).chmod(0o755)
        image = next(item['sha256'] for item in lock.load_lock() if item['name'] == 'openroad')
        inventory = digital.image_inventory(self.runtime, image)
        for name, program in digital.PROGRAMS.items():
            launcher = self.runtime/program
            launcher.rename(launcher.with_suffix('.bin'))
            self.write_file(launcher, digital.wrapper(name).encode()).chmod(0o755)
            self.write_file(launcher.parent/'.image-loader', loader_bytes).chmod(0o755)
            (self.prefix/'bin'/name).symlink_to(launcher)
        common.write_json(self.runtime/digital.INVENTORY, inventory)
        for path in runner.GLOBAL_INPUT_PREFIXES:
            if not path.endswith('/') and path != 'build/pdk':
                self.write_file(path)

    def write_file(self, name, contents=b'a'):
        path = self.root/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def select_checks(self, *names):
        self.enterContext(patch.object(runner, 'CHECKS', dict.fromkeys(names, 'Test check')))
        for name in names:
            self.write_file(runner.SCRIPTS[name])

    @staticmethod
    def pass_row(name):
        return dict(name=name, status='pass', counts={}, tool_versions={}, wall_seconds=1.5)

    def measure(self, args, *, before_result=None, expected_exit=0):
        def finish(argv, *, name, **kwargs):
            if before_result is not None:
                before_result(name)
            common.write_json(argv[-1], self.pass_row(name))
            return 0

        with patch.object(runner, 'launch_check', side_effect=finish) as launch:
            self.assertEqual(runner.run(args), expected_exit)
        return json.loads(self.results.read_bytes()), [call.kwargs['name'] for call in launch.call_args_list]

    def write_record_with_rows(self, record, rows):
        table = runner.render(rows, record['wall_seconds'], record['process_budget']).encode()
        common.write_json(self.results, dict(record, results=rows, exit_code=runner.exit_code(rows),
                                             status_sha256=sha256(table).hexdigest()))

    def reuse(self, prior, expected_reruns):
        record, ran = self.measure(['--reuse-clean', str(prior)])
        self.assertCountEqual(ran, expected_reruns)
        self.assertIs(record['cold'], False)
        reused = sorted(runner.CHECKS.keys() - set(ran))
        self.assertEqual(record['reused_checks'], reused)
        self.assertEqual(sorted(row['name'] for row in record['results'] if row.get('reused')), reused)
        self.assertTrue(all(row['wall_seconds'] == 0.0 for row in record['results'] if row.get('reused')))
        return record

    def test_cli_reuses_identical_inputs_and_reruns_the_affected_check(self):
        grid, assembled = 'models/grid', 'sram/assembled'
        self.select_checks(grid, assembled)
        fixture = self.write_file('checks/models/grid/fixture.json')
        cold, ran = self.measure([])
        self.assertCountEqual(ran, (grid, assembled))
        self.assertIs(cold['cold'], True)
        self.assertEqual(cold['reused_checks'], [])
        self.assertIs(cold['inputs_changed_during_run'], False)
        self.assertEqual(cold['reuse_input_digests'][fixture.relative_to(self.root).as_posix()],
                         sha256(b'file\0a').hexdigest())
        dev = self.reuse(self.results, ())
        self.assertEqual(dev['input_digests'], cold['reuse_input_digests'])
        self.reuse(self.results, ())
        cold, ran = self.measure([])
        self.assertCountEqual(ran, (grid, assembled))
        self.assertIs(cold['cold'], True)

        fixture.write_bytes(b'b')
        self.reuse(self.results, (grid,))
        fixture.unlink()
        self.reuse(self.results, (grid,))
        fixture.write_bytes(b'a')
        self.reuse(self.results, (grid,))

    def test_executable_bit_invalidates_reuse_and_status_without_umask_drift(self):
        grid, assembled = 'models/grid', 'sram/assembled'
        self.select_checks(grid, assembled)
        relative = runner.SCRIPTS[grid]
        script = self.root/relative
        kit = self.root/'installed'
        installed_script = self.write_file(kit/'script')
        digests = {}
        script.chmod(0o644)
        self.measure([])
        for mode, reruns in ((0o644, ()), (0o664, ()), (0o640, ()), (0o600, ()),
                             (0o700, (grid,)), (0o750, ()), (0o775, ()), (0o755, ()),
                             (0o655, (grid,))):
            with self.subTest(mode=oct(mode)):
                script.chmod(mode)
                self.reuse(self.results, reruns)
                installed_script.chmod(mode)
                source = input_digests(self.root, (grid, assembled))
                snapshot = runner.reuse_input_digests(self.root)
                digests[mode] = (source[grid], snapshot[relative], installed_digest(kit))
        for mode in (0o664, 0o640, 0o600, 0o655):
            self.assertEqual(digests[0o644], digests[mode], oct(mode))
        for mode in (0o700, 0o750, 0o775):
            self.assertEqual(digests[0o755], digests[mode], oct(mode))
        for executable, non_executable in zip(digests[0o755], digests[0o655], strict=True):
            self.assertNotEqual(executable, non_executable)

    def test_invalid_json_cannot_seed_reuse(self):
        self.select_checks('models/grid')
        self.measure([])
        baseline = self.results.read_text().rstrip()
        for value in INVALID_JSON_VALUES:
            with self.subTest(value=value):
                self.results.write_text(baseline[:-1] + ', "probe": ' + value + '}')
                self.reuse(self.results, ('models/grid',))

    def test_invalid_kit_json_cannot_authenticate_installed_status_inputs(self):
        marker = self.write_file('tech/kit.json', b'{"version": "2.1"}')
        path = self.write_file('build/pdk/fixture.sh')
        record_install(self.root, path.parent, '2.1')
        names = ('kit/inventory',)
        self.assertEqual(input_digests(self.root, names).keys(), set(names))
        for value in INVALID_JSON_VALUES:
            with self.subTest(value=value):
                marker.write_text('{"version": "2.1", "probe": ' + value + '}')
                self.assertEqual(input_digests(self.root, names), {})

    def test_io_reruns_when_the_thick_oxide_bench_changes(self):
        self.select_checks('io', 'io/openroad')
        bench = self.write_file('checks/models/thkox/bench.py')
        self.measure([])
        self.reuse(self.results, ())

        bench.write_bytes(b'changed bench')
        self.reuse(self.results, ('io',))

    def test_io_reruns_when_a_sibling_thick_oxide_module_is_added(self):
        self.select_checks('io', 'io/openroad')
        self.write_file('checks/models/thkox/bench.py')
        self.measure([])
        self.reuse(self.results, ())

        self.write_file('checks/models/thkox.py', b'# Sibling module fixture\n')
        self.reuse(self.results, ('io',))

    def test_missing_prior_global_changes_and_invalid_digests_rerun_all(self):
        names = ('models/grid', 'sram/assembled')
        self.select_checks(*names)
        self.reuse(self.results, names)
        for path in ('env/tools.lock.json', 'tech/kit.json', 'build/pdk/fixture.gds'):
            with self.subTest(path=path):
                self.write_file(path)
                self.reuse(self.results, names if path.startswith('build/pdk/') else ())
                self.write_file(path, b'b')
                self.reuse(self.results, names)
        baseline = json.loads(self.results.read_bytes())
        for invalid in (
                dict(schema_version=runner.RESULTS_SCHEMA_VERSION + 1),
                dict(input_digests={}),
                dict(input_digests=dict(baseline['input_digests'], invalid='broken')),
                dict(results=[self.pass_row(names[0])] * 2)):
            with self.subTest(fields=invalid.keys()):
                common.write_json(self.results, dict(baseline, **invalid))
                self.reuse(self.results, names)

    def test_incomplete_or_corrupt_cold_report_cannot_seed_reuse(self):
        names = ('models/grid', 'sram/bit')
        self.select_checks(*names)
        cold, _ = self.measure([])
        missing = dict(cold)
        del missing['input_digests']
        for record in (missing, dict(cold, status_sha256='0' * 64)):
            with self.subTest(fields=record.keys()):
                common.write_json(self.results, record)
                self.reuse(self.results, names)

    def test_one_hex_digit_change_in_cold_inputs_or_reuse_snapshot_forces_fresh_run(self):
        name = 'models/grid'
        self.select_checks(name)
        cold, _ = self.measure([])
        self.reuse(self.results, ())
        for field, key in (('input_digests', name), ('reuse_input_digests', runner.SCRIPTS[name])):
            with self.subTest(field=field):
                original = cold[field][key]
                changed = ('0' if original[0] != '0' else '1') + original[1:]
                common.write_json(self.results, dict(cold, **{field: dict(cold[field], **{key: changed})}))
                self.reuse(self.results, (name,))

    def test_grid_bit_and_column_track_execution_and_its_watchdog(self):
        names = ('models/grid', 'sram/bit', 'sram/column')
        independent = 'independent'
        self.enterContext(patch.dict(runner.SCRIPTS, {independent: 'checks/independent/check.py'}))
        self.enterContext(patch.dict(runner.CHECK_INPUT_PREFIXES, {independent: ('checks/independent/',)}))
        self.select_checks(*names, independent)
        paths = ('checks/mixed/execution.py', 'checks/mixed/process_watchdog.py')
        for path in paths:
            self.write_file(path)
        self.measure([])
        self.reuse(self.results, ())
        for path in paths:
            with self.subTest(path=path):
                self.write_file(path, b'b')
                self.reuse(self.results, names)

    def test_audited_inputs_rerun_each_dependent_check(self):
        complete, field, grid, digital, integrated = (
            'pex/complete', 'pex/field', 'models/grid', 'digital/platform', 'kit/inventory')
        self.select_checks(complete, field, grid, digital, integrated)
        cases = {
            'examples/analog/fixture.json': (complete, field, integrated),
            'LICENSE': (integrated,),
            'LICENSES/fixture.txt': (integrated,),
            'NOTICE': (integrated,),
            'tests/__init__.py': (integrated,),
            'sources/fixture.json': (complete, field, grid, digital, integrated),
            'devices/cap_mom.json': (complete, field, grid, digital, integrated),
            'devices/var_nmos.json': (complete, field, grid, digital, integrated),
        }
        for path in cases:
            self.write_file(path)
        self.measure([])
        self.reuse(self.results, ())
        for path, checks in cases.items():
            with self.subTest(path=path):
                self.write_file(path, b'changed')
                self.reuse(self.results, checks)

    def test_klayout_python_distribution_and_binary_changes_prevent_reuse(self):
        name = 'models/grid'
        self.select_checks(name)
        cold, _ = self.measure([])
        self.reuse(self.results, ())
        self.klayout_metadata.write_bytes(b'Name: klayout\nVersion: 0.30.8\n')
        changed_version = self.reuse(self.results, (name,))
        self.assertRegex(changed_version['tool_fingerprint'], r'^[0-9a-f]{64}$')
        self.assertNotEqual(changed_version['tool_fingerprint'], cold['tool_fingerprint'])
        self.klayout_binary.write_bytes(b'changed KLayout binary')
        changed_binary = self.reuse(self.results, (name,))
        self.assertRegex(changed_binary['tool_fingerprint'], r'^[0-9a-f]{64}$')
        self.assertNotEqual(changed_binary['tool_fingerprint'], changed_version['tool_fingerprint'])
        # Without a distribution file list, the imported package tree still binds helper files.
        self.klayout_helper.write_bytes(b'b')
        changed_helper = self.reuse(self.results, (name,))
        self.assertRegex(changed_helper['tool_fingerprint'], r'^[0-9a-f]{64}$')
        self.assertNotEqual(changed_helper['tool_fingerprint'], changed_binary['tool_fingerprint'])
        for error in (runner.metadata.PackageNotFoundError('klayout'), PermissionError()):
            with self.subTest(error=type(error).__name__), patch.object(runner.metadata, 'distribution',
                                                                       side_effect=error):
                common.write_json(self.results, changed_helper)
                self.assertIsNone(self.reuse(self.results, (name,))['tool_fingerprint'])
        self.klayout_metadata.unlink()
        common.write_json(self.results, changed_helper)
        self.assertIsNone(self.reuse(self.results, (name,))['tool_fingerprint'])

    def test_klayout_runtime_payload_invalidates_reuse_and_cold_run(self):
        names = ('models/grid', 'sram/bit')
        self.select_checks(*names)
        site_packages = self.klayout_metadata.parent.parent
        library = self.write_file(site_packages/'klayout.libs/libdependency.so.1')
        paths = (library, self.klayout_binary, self.klayout_helper, self.klayout_helper.with_name('__init__.py'))
        self.klayout_metadata.with_name('RECORD').write_text(
            ''.join(f'{path.relative_to(site_packages)},,\n' for path in paths)
            + 'klayout/db/__pycache__/pcell_declaration_helper.pyc,,\n')
        for path in (self.klayout_helper, library):
            with self.subTest(path=path.name):
                cold, ran = self.measure([])
                self.assertCountEqual(ran, names)
                original = runner.selected_tool_fingerprint()
                self.assertRegex(original, r'^[0-9a-f]{64}$')
                self.assertEqual(original, cold['tool_fingerprint'])
                self.reuse(self.results, ())

                path.write_bytes(b'b')
                changed = runner.selected_tool_fingerprint()
                self.assertRegex(changed, r'^[0-9a-f]{64}$')
                self.assertNotEqual(changed, original)
                self.assertEqual(self.reuse(self.results, names)['tool_fingerprint'], changed)

                def mutate(name):
                    if name == names[0]:
                        path.write_bytes(b'c')

                record, ran = self.measure([], before_result=mutate, expected_exit=1)
                self.assertCountEqual(ran, names)
                self.assertTrue(all(row['status'] == 'pass' for row in record['results']))
                self.assertIs(record['cold'], False)
                self.assertIs(record['inputs_changed_during_run'], True)
                self.assertEqual(record['exit_code'], 1)
                self.assertEqual(record['input_digests'], {})
                self.assertNotIn('reuse_input_digests', record)
        library.unlink()
        self.assertIsNone(runner.selected_tool_fingerprint())

    def test_absent_incomplete_or_changed_tool_installation_prevents_reuse(self):
        names = ('models/grid', 'sram/bit')
        self.select_checks(*names)
        cold, _ = self.measure([])
        self.assertRegex(cold['tool_fingerprint'], r'^[0-9a-f]{64}$')
        self.reuse(self.results, ())
        common.write_json(self.results, cold)
        with patch.dict(os.environ, TOOLS_PREFIX=str(self.root/'absent')):
            result = self.reuse(self.results, names)
            self.assertIsNone(result['tool_fingerprint'])
        executable = self.prefix/'bin/ngspice'
        executable.unlink()
        common.write_json(self.results, cold)
        self.assertIsNone(self.reuse(self.results, names)['tool_fingerprint'])
        self.write_file(executable, b'changed simulator').chmod(0o755)
        common.write_json(self.results, cold)
        self.assertNotEqual(self.reuse(self.results, names)['tool_fingerprint'], cold['tool_fingerprint'])

    def test_missing_openroad_program_or_changed_loader_forces_counter_to_run_fresh(self):
        name = 'digital/counter'
        self.select_checks(name)
        cold, _ = self.measure([])
        self.reuse(self.results, ())
        launcher = self.prefix/'bin/openroad'
        original_launcher = launcher.read_bytes()
        program = launcher.resolve().with_suffix('.bin')
        program_bytes = program.read_bytes()
        program.unlink()
        self.assertEqual(launcher.read_bytes(), original_launcher)
        common.write_json(self.results, cold)
        self.assertIsNone(self.reuse(self.results, (name,))['tool_fingerprint'])
        self.write_file(program, program_bytes).chmod(0o755)
        cold, _ = self.measure([])
        self.reuse(self.results, ())
        self.write_file(launcher.resolve().parent/'.image-loader', b'changed loader')
        common.write_json(self.results, cold)
        self.assertIsNone(self.reuse(self.results, (name,))['tool_fingerprint'])

    def test_absent_wheel_directory_or_missing_or_changed_wheel_forces_librelane_to_run_fresh(self):
        name = 'digital/librelane'
        self.select_checks(name)
        directory = self.prefix/lock.LIBRELANE_WHEEL_DIR
        wheel = self.write_file(directory/'fixture.whl', b'pinned wheel fixture')
        source = self.root/'sources/wheels.json'
        package = {'filename': wheel.name, 'sha256': sha256(wheel.read_bytes()).hexdigest()}
        common.write_json(source, {'packages': [package]})
        self.enterContext(patch.object(install, 'SOURCE', source))
        self.enterContext(patch.dict(os.environ, ZPDK45_LIBRELANE_WHEELS=''))
        cold, _ = self.measure([])
        self.reuse(self.results, ())
        alternate = self.root/'other-wheels'
        common.write_json(self.results, cold)
        with patch.dict(os.environ, ZPDK45_LIBRELANE_WHEELS=str(alternate)):
            self.assertIsNone(self.reuse(self.results, (name,))['tool_fingerprint'])
            self.write_file(alternate/wheel.name, wheel.read_bytes())
            common.write_json(self.results, cold)
            result = self.reuse(self.results, (name,))
            self.assertIsNotNone(result['tool_fingerprint'])
            self.assertNotEqual(result['tool_fingerprint'], cold['tool_fingerprint'])
        for contents in (None, b'changed wheel'):
            with self.subTest(contents=contents):
                if contents is None:
                    wheel.unlink()
                else:
                    wheel.write_bytes(contents)
                common.write_json(self.results, cold)
                self.assertIsNone(self.reuse(self.results, (name,))['tool_fingerprint'])

    def test_mid_run_edit_marks_cached_check_inconclusive(self):
        cached, fresh = 'models/grid', 'full-tests'
        self.select_checks(cached, fresh)
        fixture = self.write_file('checks/models/grid/fixture.json')
        self.measure([])
        record, ran = self.measure(['--reuse-clean', str(self.results)],
                                   before_result=lambda _: fixture.write_bytes(b'changed'), expected_exit=1)
        self.assertEqual(ran, [fresh])
        row = next(row for row in record['results'] if row['name'] == cached)
        self.assertEqual(row['status'], 'could not run')
        self.assertIn('Cached results are inconclusive', row['error'])
        self.assertIn('changed during the run', self.output.getvalue())
        self.assertEqual(record['exit_code'], 1)
        self.assertEqual(record['input_digests'], {})
        self.assertIs(record['inputs_changed_during_run'], True)
        self.assertNotIn('reuse_input_digests', record)

    def test_cold_mutation_fails_even_when_all_rows_pass(self):
        name = 'models/grid'
        self.select_checks(name)
        fixture = self.write_file('checks/models/grid/fixture.json')
        executable = self.prefix/'bin/ngspice'
        publication = dict.fromkeys((name,), 'a' * 64)
        changed = dict.fromkeys((name,), 'b' * 64)
        snapshot = runner.reuse_input_digests(self.root)
        cases = (
            ('checkout', lambda _: fixture.write_bytes(b'changed'), (publication, publication), None),
            ('tool', lambda _: executable.write_bytes(b'changed'), (publication, publication), None),
            ('publication digest', None, (publication, changed), None),
            ('unreadable publication inputs', None, (publication, OSError()), None),
            ('unavailable reuse snapshot', None, (publication, publication), (snapshot, {})),
            ('available reuse snapshot', None, (publication, publication), ({}, snapshot)),
        )
        for source, mutate, inputs, reuse_snapshots in cases:
            with self.subTest(source=source), patch.object(runner, 'input_digests', side_effect=inputs):
                with patch.object(runner, 'reuse_input_digests', wraps=runner.reuse_input_digests,
                                  side_effect=reuse_snapshots):
                    record, ran = self.measure([], before_result=mutate, expected_exit=1)
                self.assertEqual(ran, [name])
                self.assertEqual(runner.exit_code(record['results']), 0)
                self.assertEqual(record['exit_code'], 1)
                self.assertIs(record['cold'], False)
                self.assertIs(record['inputs_changed_during_run'], True)
                self.assertEqual(record['input_digests'], {})
                self.assertNotIn('reuse_input_digests', record)
                self.assertEqual(runner.reusable_rows(self.results, snapshot, record['tool_fingerprint']), {})

    def test_bad_rows_unmapped_check_and_sram_pair_rerun(self):
        grid, unmapped, core, functional = 'models/grid', 'models/noise', 'sram/core', 'sram/functional'
        self.select_checks(grid, unmapped, core, functional)
        self.enterContext(patch.object(runner, 'run_core_with_export', side_effect=runner.run_one))
        baseline = self.reuse(self.results, (grid, unmapped, core, functional))
        self.reuse(self.results, (unmapped,))
        for invalid in (
                dict(status='fail'), dict(counts={'known_failures': 1}),
                dict(counts={'section': {'known_target_misses': 1}}), dict(error='failed measurement'),
                dict(counts={'sections': [{'cases': [{'known_target_misses': 1}]}]})):
            with self.subTest(fields=invalid):
                rows = [dict(row, **invalid) if row['name'] == grid else row for row in baseline['results']]
                self.write_record_with_rows(baseline, rows)
                self.reuse(self.results, (grid, unmapped))
        rows = [dict(row, status='fail') if row['name'] == core else row for row in baseline['results']]
        self.write_record_with_rows(baseline, rows)
        self.reuse(self.results, (unmapped, core, functional))
        self.assertTrue(runner.has_known_failures(({'known_failures': 1},)))

    def test_full_tests_always_runs_even_when_inputs_are_unchanged(self):
        self.select_checks('full-tests', 'models/grid')
        self.measure([])
        self.reuse(self.results, ('full-tests',))
        self.write_file('new-unlicensed-note.md')
        self.reuse(self.results, ('full-tests',))

    def test_developer_replaces_aliased_staging_entries_without_writing_public_files(self):
        self.select_checks('models/grid')
        self.measure([])
        previous = {
            'status.md': self.write_file('docs/status.md', b'previous public page'),
            'results.json': self.write_file('docs/public-results.json', b'previous public results'),
        }
        for name, public in previous.items():
            path = self.build/name
            path.unlink()
            path.symlink_to(public)
        record = self.reuse(self.results, ('models/grid',))
        self.assertIs(record['cold'], False)
        self.assertEqual(previous['status.md'].read_bytes(), b'previous public page')
        self.assertEqual(previous['results.json'].read_bytes(), b'previous public results')
        for name in previous:
            self.assertFalse((self.build/name).is_symlink())

    def test_developer_rejects_symlinked_staging_directory(self):
        self.select_checks('models/grid')
        self.build.parent.mkdir(exist_ok=True)
        docs = self.write_file('docs/status.md', b'previous public page').parent
        self.build.symlink_to(docs, target_is_directory=True)
        with self.assertRaises(OSError):
            runner.run(['--reuse-clean', str(self.results)])
        self.assertEqual((docs/'status.md').read_bytes(), b'previous public page')
        self.assertFalse((docs/'results.json').exists())

    def test_publication_requires_cold_marker_and_no_reuse(self):
        self.select_checks('models/grid')
        self.write_file('tech/kit.json', (common.ROOT/'tech/kit.json').read_bytes())
        self.enterContext(patch.object(set_version, 'ROOT', self.root))
        row = self.pass_row('models/grid')
        table = runner.render([row], 1, 2).encode()
        self.write_file('build/checks/status.md', table)
        page = self.write_file('docs/status.md', b'previous report')
        inputs = {'models/grid': 'a' * 64}
        record = dict(schema_version=runner.RESULTS_SCHEMA_VERSION, results=[row],
                      wall_seconds=1, process_budget=2, exit_code=0, input_digests=inputs,
                      status_sha256=sha256(table).hexdigest())
        for changed in (
                {}, dict(cold=1), dict(cold=False, results=[dict(row, reused=True)]),
                dict(cold=False), dict(cold=True, reused_checks=['models/grid']),
                dict(cold=True), dict(cold=True, reused_checks=[], results=[dict(row, reused=True)])):
            with self.subTest(changed=changed):
                common.write_json(self.results, dict(record, **changed))
                for require_staged in (True, False):
                    with self.assertRaisesRegex(ValueError, 'requires cold check results'):
                        set_version.publish_status(require_staged=require_staged)
                self.assertEqual(page.read_bytes(), b'previous report')
        current = dict(record, cold=True, reused_checks=[])
        legacy = dict(current)
        del legacy['schema_version']
        common.write_json(self.results, legacy)
        with self.assertRaisesRegex(ValueError, 'Expected the current check results format'):
            set_version.publish_status()
        self.assertEqual(page.read_bytes(), b'previous report')
        for name in ('results.json', 'status.md'):
            with self.subTest(symlink=name):
                common.write_json(self.results, current)
                stage = self.build/name
                contents = stage.read_bytes()
                public = self.write_file('docs/alias', contents)
                stage.unlink()
                stage.symlink_to(public)
                with self.assertRaises(OSError):
                    set_version.publish_status()
                self.assertEqual(page.read_bytes(), b'previous report')
                stage.unlink()
                stage.write_bytes(contents)
        with patch.object(set_version, 'input_digests', return_value=inputs):
            common.write_json(self.results, current)
            set_version.publish_status()
        self.assertEqual(page.read_bytes(), table)
