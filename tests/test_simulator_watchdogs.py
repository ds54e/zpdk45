# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the native watchdogs with a real child that cannot finish in time."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import errno
import io
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from checks import run_all
from checks.mixed import check as mixed, execution, process_watchdog
from checks.mixed.execution import InvocationTimeout
from checks.models import libraries, tt_targets
from checks.models.grid import check as grid
from checks.models.junction import check as junction
from checks.models.live_spice import LiveSimulator
from checks.models.noise import check as noise
from checks.models.noise import fixture as spectra
from checks.models.noise.equations import Case as NoiseCase
from checks.models.thkox import bench as oxide_bench
from checks.models.thkox import installed as oxide
from checks.models.thkox import loaded
from checks.models.varactor import measure as varactor
from checks.sram.abstract import check as abstract
from checks.sram.array import check as array
from checks.sram.assembled import check as assembled
from checks.sram.column import check as column
from checks.sram.core import bench as core_bench
from checks.sram.core import check as core
from checks.sram.functional import check as functional
from checks.sram.pilot import check as pilot
from checks.sram.timing import check as timing, replay
from examples.sram.bit import bench as bit
from generators.sram.contract import load_contract
from generators.sram.timing import sweep
from generators.sram.timing.pieces import Inputs
from models.passive import varactor_evidence


class SleepingSimulatorFixture:
    short_guard = .15

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.pid_log = self.work/'pids'
        self.sleeper = self.work/'sleeper'
        self.sleeper.write_text('#!/bin/sh\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\nexec sleep 30\n')
        self.sleeper.chmod(0o755)
        self.bin = self.work/'bin'
        self.bin.mkdir()
        for name in ('ngspice', 'klayout', 'sta', 'openroad', 'yosys'):
            (self.bin/name).symlink_to(self.sleeper)
        self.spice = self.bin/'ngspice'
        self.enterContext(patch.dict(os.environ, TOOLS_PREFIX=str(self.work), NGSPICE=str(self.spice),
                                     WATCHDOG_TEST_PIDS=str(self.pid_log)))
        # Give the stand-ins time to register their processes before the guard starts.
        # The shift preserves supervisor-side deadline errors. The timed_run and
        # direct launcher deadline tests check what each caller sends.
        ready_bootstrap = f"""
import os
from pathlib import Path
import sys
import time

_, root, _, _, deadline, _, tool, *_ = sys.argv
launch_deadline = float(deadline)
guard = float(os.environ.get('WATCHDOG_TEST_READY_GUARD', {self.short_guard!r}))
writer_pids = os.environ.get('WATCHDOG_TEST_WRITER_PIDS')
pid_log = Path(writer_pids or os.environ['WATCHDOG_TEST_PIDS'])
if writer_pids or (launch_deadline <= time.monotonic() + guard
                   and Path(tool).resolve() == pid_log.with_name('sleeper')):
    sys.path.insert(0, root)
    from checks.mixed import process_watchdog

    def pid_count():
        try:
            return pid_log.read_bytes().count(b'\\n')
        except FileNotFoundError:
            return 0

    expected = pid_count() + (2 if writer_pids else int(os.environ.get('WATCHDOG_TEST_PIDS_PER_LAUNCH', '1')))
    wait_for_tree = process_watchdog.wait_for_tree

    def wait_after_startup(leader, deadline, interval, cancelled):
        startup_limit = time.monotonic() + 5
        while not cancelled() and time.monotonic() < startup_limit:
            if pid_count() >= expected:
                deadline += time.monotonic() + guard - launch_deadline
                break
            # A writer's child can announce readiness after its leader exits.
            if not writer_pids and os.waitid(os.P_PID, leader, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                break
            time.sleep(.005)
        return wait_for_tree(leader, deadline, interval, cancelled)

    process_watchdog.wait_for_tree = wait_after_startup
"""
        self.enterContext(patch.object(execution, '_WATCHDOG_BOOTSTRAP',
                                       ready_bootstrap + execution._WATCHDOG_BOOTSTRAP))

    def assert_reaped(self, count):
        try:
            pids = [int(pid) for pid in self.pid_log.read_text().splitlines()]
        finally:
            self.pid_log.unlink(missing_ok=True)
        self.assertEqual(len(pids), count)
        for pid in pids:
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def assert_subprocess_timeout(self, label, launch, guard, case, *, mode=None):
        self.assertGreaterEqual(guard, 2)
        work = self.work/label
        work.mkdir()
        real_run = execution.run_process

        def shorten(argv, **options):
            self.assertEqual(Path(argv[0]).resolve(), self.sleeper)
            self.assertEqual(options['timeout'], guard)
            return real_run(argv, **dict(options, timeout=self.short_guard))

        with patch.object(execution, 'run_process', side_effect=shorten) as run:
            with self.assertRaisesRegex(InvocationTimeout, re.escape(case)+': timed out') as timeout:
                launch(work)
        self.assertNotIn(str(self.work), str(timeout.exception))
        run.assert_called_once()
        self.assert_reaped(1)
        receipts = list(work.rglob('*.execution.json'))
        if receipts:
            receipt, = receipts
            row = json.loads(receipt.read_text())
        else:
            timings, = work.parent.glob(f'.{work.name}-timings-*.jsonl')
            row, = map(json.loads, timings.read_text().splitlines())
            self.assertFalse(list(work.parent.glob(f'.{work.name}-attempt-*')))
        self.assert_timing_row(row, case, guard, mode)
        self.assertFalse(list(work.rglob('*.dat')))

    def assert_timing(self, receipt, case, guard, mode=None):
        self.assert_timing_row(json.loads(receipt.read_text()), case, guard, mode)

    def assert_timing_row(self, row, case, guard, mode=None):
        self.assertEqual((row['case'], row['hang_guard_s'], row['outcome']), (case, guard, 'timeout'))
        self.assertGreaterEqual(row.get('wall_seconds', row.get('wall_s')), self.short_guard)
        self.assertTrue(row['pinned_version'])
        if mode:
            self.assertEqual(row['mode'], mode)


class SimulatorWatchdogs(SleepingSimulatorFixture, unittest.TestCase):
    def test_supervisor_receives_the_configured_deadline(self):
        started, timeout = 1000.25, 12.5
        argv = [str(self.bin/'openroad'), '-version']
        with (patch.object(execution.time, 'monotonic', return_value=started),
              patch.object(execution.subprocess, 'Popen', side_effect=OSError('fixture launch stopped')) as popen,
              self.assertRaisesRegex(OSError, 'fixture launch stopped')):
            execution.timed_run(argv, self.work/'openroad.log', mode='fixture', timeout=timeout)
        popen.assert_called_once()
        supervisor_argv = popen.call_args.args[0]
        self.assertEqual(float(supervisor_argv[9]), started + timeout)

    def test_direct_launchers_send_their_configured_deadline(self):
        started, timeout = 1000.25, 12.5
        simulator = grid.Simulator(self.spice, timeout)
        self.addCleanup(simulator.close)
        argv = [str(self.spice)]
        for name, launch in (
            ('grid', lambda: simulator.execute(self.work/'grid', 'deck')),
            ('libraries', lambda: libraries.cpu_process(argv, self.work/'cpu.log', timeout, None)),
            ('mixed', lambda: mixed.simulate(argv, self.work, self.work/'mixed.log', timeout=timeout)),
        ):
            with (self.subTest(launcher=name), patch.object(execution.time, 'monotonic', return_value=started),
                  patch.object(execution.subprocess, 'Popen', side_effect=OSError('fixture launch stopped')) as popen):
                with self.assertRaisesRegex(OSError, 'fixture launch stopped'):
                    launch()
                popen.assert_called_once()
                self.assertEqual(float(popen.call_args.args[0][9]), started + timeout)

    def test_calibrated_watchdogs_keep_their_minimum_guards(self):
        self.assertGreaterEqual(sweep.REPLAY_TIMEOUT_S, 2400)
        self.assertGreaterEqual(pilot.PRIMARY_HANG_GUARD_S, 300)
        loaded_independent_seconds = 5 * 78
        self.assertGreaterEqual(pilot.INDEPENDENT_HANG_GUARD_S, 3 * loaded_independent_seconds)
        self.assertGreaterEqual(pilot.EXTENDED_HANG_GUARD_S, 3 * loaded_independent_seconds)
        guards = {
            'pilot tools': pilot.TOOL_HANG_GUARD_S,
            'noise decks': spectra.DECK_HANG_GUARD_S,
            'noise version': noise.VERSION_HANG_GUARD_S,
            'core extraction': core.EXTRACTION_HANG_GUARD_S,
            'timing OpenSTA': timing.TIMING_HANG_GUARD_S,
            'timing loader': timing.LOADER_HANG_GUARD_S,
            'timing OpenROAD': timing.OPENROAD_HANG_GUARD_S,
            'bit and column decks': bit.DECK_HANG_GUARD_S,
            'live model version': LiveSimulator.VERSION_HANG_GUARD_S,
            'varactor evidence decks': varactor_evidence.DECK_HANG_GUARD_S,
        }
        for operation, guard in guards.items():
            with self.subTest(operation=operation):
                self.assertGreaterEqual(guard, 60)

    def test_timeout_survives_an_unwritable_execution_record(self):
        log = self.work/'deck.log'
        receipt = log.with_suffix('.execution.json')
        receipt.mkdir()
        receipt = receipt.resolve()
        expected = (receipt.relative_to(execution.ROOT).as_posix()
                    if receipt.is_relative_to(execution.ROOT) else receipt.name)
        argv = [str(self.spice)]
        timeout = subprocess.TimeoutExpired(argv, 60)
        with (patch.object(execution, 'run_process', side_effect=timeout),
              self.assertRaises(InvocationTimeout) as caught):
            execution.timed_run(argv, log, mode='noise', timeout=60)
        error = caught.exception
        self.assertEqual(str(error), f'deck: timed out after 60 s, see {expected}')
        self.assertEqual(error.__notes__,
                         [f'Could not write execution record {expected}: {os.strerror(errno.EISDIR)}'])
        row = dict(name='models/noise', status='could not run', counts={}, error=str(error))
        table = run_all.render([row], 60, 8)
        self.assertIn('deck: timed out after 60 s', table)
        self.assertNotIn(str(self.work), table)

    def test_simulation_timeout_survives_an_unwritable_resource_record(self):
        log = self.work/'spice.log'
        receipt = self.work/'resources.json'
        receipt.mkdir()
        with self.assertRaises(mixed.SimulationTimeout) as caught:
            mixed.simulate([str(self.spice)], self.work, log, timeout=self.short_guard, case='deck')
        self.assert_reaped(1)
        error = caught.exception
        self.assertEqual(str(error),
                         f'deck: ngspice exceeded {self.short_guard:g} s, see {execution.checkout_path(log)}')
        self.assertEqual(error.__notes__, [
            f'Could not write execution record {execution.checkout_path(receipt)}: {os.strerror(errno.EISDIR)}',
        ])
        row = dict(name='mixed', status='could not run', counts={}, error=str(error))
        table = run_all.render([row], 1, 8)
        self.assertIn(str(error), table)
        self.assertNotRegex(table, r'(?<![\w./-])/')
        self.assertNotIn(str(self.work), error.__notes__[0])

    def test_missing_watchdog_executable_has_a_safe_status_row(self):
        missing = self.bin/'missing-ngspice'
        log = self.work/'deck.log'
        with self.assertRaises(FileNotFoundError) as caught:
            execution.timed_run([str(missing)], log, mode='noise', timeout=60)
        error = caught.exception
        self.assertEqual((error.errno, error.strerror, error.filename),
                         (errno.ENOENT, os.strerror(errno.ENOENT), missing.name))
        row = dict(name='models/noise', status='could not run', counts={}, error=str(error))
        table = run_all.render([row], 1, 8)
        self.assertIn(f'{error.strerror}: {missing.name!r}', table)
        self.assertNotRegex(table, r'(?<![\w./-])/')

    def test_missing_or_invalid_final_watchdog_report_has_a_safe_status_row(self):
        for payload, label in ((b'', 'No result'), (b'broken\n', 'Invalid result')):
            with self.subTest(label=label):
                report = b'{"pid": 1}\n' + payload
                bootstrap = f'import os, sys; os.write(int(sys.argv[2]), {report!r})'
                log = self.work/'deck.log'
                with (patch.object(execution, '_WATCHDOG_BOOTSTRAP', bootstrap),
                      self.assertRaises(OSError) as caught):
                    execution.timed_run([str(self.spice)], log, mode='noise', timeout=60)
                row = dict(name='models/noise', status='could not run', counts={}, error=str(caught.exception))
                table = run_all.render([row], 60, 8)
                self.assertIn(f'{label} from the watchdog for ngspice', table)
                self.assertNotIn(str(self.work), table)

    def test_late_parent_rechecks_the_whole_tree_before_killing(self):
        pid = 42
        usage = object()
        with (patch.object(os, 'wait4', side_effect=[(0, 0, None), (pid, 7 << 8, usage), ChildProcessError]),
              patch.object(time, 'monotonic', return_value=10),
              patch.object(process_watchdog, 'kill_children') as kill):
            self.assertEqual(process_watchdog.wait_for_tree(pid, 10, .01, lambda: False), (7, usage, False))
        kill.assert_not_called()

    def test_completed_invocations_keep_status_output_and_child_usage(self):
        self.sleeper.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\n'
            'printf "completed output\\n"\nexit 7\n')
        simulator = grid.Simulator(self.spice, 2)
        self.addCleanup(simulator.close)

        for name in ('captured', 'mixed', 'grid', 'library'):
            with self.subTest(launcher=name):
                work = self.work/name
                work.mkdir()
                log = work/'ngspice.log'
                if name == 'captured':
                    result = execution.timed_run([self.spice], log, mode='fixture', timeout=2,
                                                 capture_output=True, text=True)
                    self.assertEqual((result.returncode, result.stdout), (7, 'completed output\n'))
                elif name == 'mixed':
                    with self.assertRaisesRegex(RuntimeError, 'ngspice exited with 7'):
                        mixed.simulate([self.spice], work, log, timeout=2)
                    self.assertGreater(sweep.read_json(work/'resources.json')['peak_rss_kib'], 0)
                elif name == 'grid':
                    wait = execution._Invocation.wait

                    def check_sampled_pids(process):
                        with simulator.lock:
                            self.assertNotEqual(process.pid, process.supervisor_pid)
                            self.assertEqual(simulator.active, {process.pid, process.supervisor_pid})
                        return wait(process)

                    with patch.object(execution._Invocation, 'wait', check_sampled_pids):
                        result = simulator.execute(work, 'Grid point')
                    self.assertFalse(simulator.active)
                    self.assertEqual(result['exit_status'], 7)
                    self.assertGreater(result['cpu_seconds'], 0)
                else:
                    status, cpu, _ = libraries.cpu_process([self.spice], log, 2, os.environ)
                    self.assertEqual(status, 7)
                    self.assertGreater(cpu, 0)
                receipt = work/('resources.json' if name == 'mixed' else 'ngspice.execution.json')
                row = sweep.read_json(receipt)
                self.assertEqual((row['exit_status'], row['outcome']), (7, 'exit'))
                if name != 'captured':
                    self.assertEqual(log.read_text(), 'completed output\n')
                self.assert_reaped(1)

    def test_simulator_with_piped_stdin_sees_eof(self):
        self.sleeper.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\n'
            'if read -r line; then exit 1; fi\nprintf "EOF\\n"\n')
        log = self.work/'eof.log'
        result = execution.timed_run([self.spice], log, mode='fixture', timeout=2, stdin=subprocess.PIPE,
                                     capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, 'EOF\n')
        self.assertEqual(sweep.read_json(log.with_suffix('.execution.json'))['outcome'], 'exit')
        self.assert_reaped(1)

    def launch_writer(self, name, mode, guard, *, capture=True):
        script = """
import os
from pathlib import Path
import sys
import time

mode, pid_log, release = sys.argv[1:]
leader = os.getpid()
with open(pid_log, 'a') as pids:
    print(leader, file=pids)
print('leader finished', flush=True)
if os.fork():
    if mode == 'blocked':
        os.wait()
    sys.exit(0)
if mode != 'same-session':
    os.setsid()
if mode != 'blocked':
    while os.getppid() == leader:
        time.sleep(.01)
if mode != 'finished':
    print('unfinished output', flush=True)
with open(pid_log, 'a') as pids:
    print(os.getpid(), file=pids)
if mode == 'finished':
    Path(pid_log).with_suffix('.ready').touch()
    while not Path(release).exists():
        time.sleep(.01)
    print('complete stdout', flush=True)
    print('complete stderr', file=sys.stderr, flush=True)
else:
    time.sleep(30)
"""
        pid_log = self.work/f'{name}.pids'
        argv = [sys.executable, '-c', script, mode, pid_log, self.work/'release']
        env = os.environ.copy()
        if mode != 'finished':
            env.update(WATCHDOG_TEST_WRITER_PIDS=str(pid_log), WATCHDOG_TEST_READY_GUARD=str(guard))
        return execution.timed_run(argv, self.work/f'{name}.log', mode='fixture', case=name, timeout=guard, tool='ngspice',
                                   capture_output=capture, text=True, env=env,
                                   stdout=None if capture else subprocess.DEVNULL)

    def assert_writer_reaped(self, name):
        pids = (self.work/f'{name}.pids').read_text().splitlines()
        self.assertEqual(len(pids), 2)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid), 0)

    def test_captured_output_waits_for_a_finished_writer(self):
        (self.work/'release').touch()
        result = self.launch_writer('finished', 'finished', 2)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, 'leader finished\ncomplete stdout\n', 'complete stderr\n'))
        receipt = sweep.read_json(self.work/'finished.execution.json')
        self.assertEqual((receipt['outcome'], receipt['exit_status']), ('exit', 0))
        self.assert_writer_reaped('finished')

    def test_live_writer_at_deadline_is_a_timeout(self):
        for mode in ('same-session', 'detached', 'blocked'):
            with self.subTest(mode=mode):
                started = time.monotonic()
                guard = .5
                with self.assertRaisesRegex(InvocationTimeout, f'{mode}: timed out') as timeout:
                    self.launch_writer(mode, mode, guard, capture=mode != 'blocked')
                self.assertLess(time.monotonic()-started, 5)
                if mode != 'blocked':
                    self.assertEqual(timeout.exception.output, b'leader finished\nunfinished output\n')
                self.assert_timing(self.work/f'{mode}.execution.json', mode, guard)
                self.assert_writer_reaped(mode)

    def test_concurrent_watchdogs_clean_up_only_their_own_tree(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            finished = pool.submit(self.launch_writer, 'unrelated', 'finished', 5)
            try:
                ready = self.work/'unrelated.ready'
                while not ready.exists():
                    self.assertFalse(finished.done(), 'unrelated writer exited before overlap')
                    time.sleep(.01)
                stalled = pool.submit(self.launch_writer, 'stalled', 'detached', .5)
                with self.assertRaisesRegex(InvocationTimeout, 'stalled: timed out'):
                    stalled.result()
                self.assert_writer_reaped('stalled')
                self.assertFalse(finished.done())
            finally:
                (self.work/'release').touch()
            result = finished.result()
        self.assertEqual((result.returncode, result.stdout), (0, 'leader finished\ncomplete stdout\n'))
        self.assert_writer_reaped('unrelated')

    def test_timeout_reaps_shell_and_its_output_writing_child(self):
        self.sleeper.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\n'
            "sh -c 'printf \"still running\\n\" >> \"$WATCHDOG_TEST_TRACE\"\n"
            'printf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\n'
            'i=1; while [ "$i" -lt 200 ]; do sleep .01; printf "still running\\n" >> '
            '"$WATCHDOG_TEST_TRACE"; i=$((i+1)); done\' &\nwait\n')
        self.enterContext(patch.dict(os.environ, WATCHDOG_TEST_PIDS_PER_LAUNCH='2'))
        simulator = grid.Simulator(self.spice, self.short_guard)
        self.addCleanup(simulator.close)
        for name, error in (('captured', InvocationTimeout), ('mixed', mixed.SimulationTimeout),
                            ('grid', grid.CouldNotRun), ('library', InvocationTimeout),
                            ('live', InvocationTimeout)):
            with self.subTest(launcher=name):
                work = self.work/name
                work.mkdir()
                log = work/'ngspice.log'
                argv = [self.spice]
                trace = work/'trace.log'
                diagnostic = 'svt-bench-0001' if name == 'live' else name
                with (patch.dict(os.environ, WATCHDOG_TEST_TRACE=str(trace)),
                      self.assertRaisesRegex(error, diagnostic)):
                    if name == 'captured':
                        execution.timed_run(argv, log, mode='fixture', case=name, cwd=work,
                                            timeout=self.short_guard, capture_output=True, text=True)
                    elif name == 'mixed':
                        mixed.simulate(argv, work, log, timeout=self.short_guard)
                    elif name == 'grid':
                        simulator.execute(work, 'Grid point')
                    elif name == 'library':
                        libraries.cpu_process(argv, log, self.short_guard, os.environ)
                    else:
                        live = LiveSimulator(scratch=work, execution_log=work/'fit-executions.jsonl')
                        with patch.object(live, 'remaining', return_value=self.short_guard):
                            live.execute('Nominal target')
                self.assert_reaped(2)
                contents = trace.read_bytes()
                self.assertIn(b'still running', contents)
                time.sleep(.03)
                self.assertEqual(trace.read_bytes(), contents)
                if name == 'mixed':
                    receipt, case = work/'resources.json', f'{self.work.name}/{name}'
                elif name == 'live':
                    receipt, = work.glob('timings-*/*.json')
                    case = diagnostic
                    self.assertEqual(sweep.read_json(work/'fit-executions.jsonl')['outcome'], 'TIMEOUT')
                else:
                    receipt = work/'ngspice.execution.json'
                    case = f'{self.work.name}/{name}' if name == 'grid' else name
                self.assert_timing(receipt, case, self.short_guard)

    def test_width_refusal_requires_electrical_exit(self):
        self.sleeper.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\n'
            'printf "%s\\n" zpdk45_refuse_wf_below_min "could not find a valid modelname"\n'
            'if test -n "$WATCHDOG_TEST_SIGNAL"; then kill -TERM "$$"; fi\nexit 1\n')
        simulator = grid.Simulator(self.spice, self.short_guard)
        self.addCleanup(simulator.close)
        genuine = self.work/'width-refusal'
        with patch.dict(os.environ, WATCHDOG_TEST_SIGNAL=''):
            receipt = simulator.execute(genuine, 'Width refusal')
        self.assertTrue(grid.width_refused(receipt['exit_status'], (genuine/'ngspice.log').read_text()))
        self.assert_reaped(1)
        interrupted = self.work/'width-signal'
        with patch.dict(os.environ, WATCHDOG_TEST_SIGNAL='1'):
            with self.assertRaisesRegex(grid.CouldNotRun, 'width-signal: simulator terminated by signal 15'):
                simulator.execute(interrupted, 'Width refusal')
        row = sweep.read_json(interrupted/'ngspice.execution.json')
        self.assertEqual((row['exit_status'], row['outcome']), (-signal.SIGTERM, 'signal'))
        self.assertEqual((interrupted/'ngspice.log').read_text(), (genuine/'ngspice.log').read_text())
        self.assertFalse(grid.width_refused(row['exit_status'], (interrupted/'ngspice.log').read_text()))
        self.assert_reaped(1)

    def test_nominal_targets_forward_the_1200_second_deadline(self):
        with (patch.object(tt_targets, 'BUILD', self.work),
              patch.object(tt_targets, 'time', SimpleNamespace(monotonic=lambda: 42)),
              patch.dict(sys.modules, numpy=SimpleNamespace(), scipy=SimpleNamespace()),
              patch.object(tt_targets, 'LiveSimulator', side_effect=AssertionError('deadline fixture')) as launch,
              redirect_stdout(io.StringIO())):
            self.assertEqual(tt_targets.main([]), 2)
        launch.assert_called_once_with(1242, execution_log=self.work/'ngspice-executions.jsonl')
        self.assertEqual(sweep.read_json(self.work/'tt_targets.json')['error'], 'deadline fixture')

    def test_varactor_retry_cannot_measure_a_sample_from_a_timed_out_attempt(self):
        out = self.work/'varactor'
        self.sleeper.write_text(
            '#!/bin/sh\n'
            'if [ "$WATCHDOG_TEST_SAMPLE" != missing ]; then\n'
            '  printf "frequency imag(i(Vg)) imag(i(Vw))\\n1e6 -1e-6 1e-6\\n" > sample-0.dat\n'
            'fi\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\n'
            'if [ "$WATCHDOG_TEST_SAMPLE" = stalled ]; then exec sleep 30; fi\n')
        args = (out, self.work/'model.lib', 'tt', 27, {}, (0.,))
        with (patch.object(varactor, 'DECK_HANG_GUARD_S', self.short_guard),
              patch.dict(os.environ, WATCHDOG_TEST_SAMPLE='stalled')):
            with self.assertRaisesRegex(InvocationTimeout, 'varactor: timed out'):
                varactor.ac(*args)
        self.assert_reaped(1)
        stale_sample, = out.rglob('sample-0.dat')
        self.assert_timing(stale_sample.with_name('ngspice.execution.json'), 'varactor', self.short_guard)
        with patch.dict(os.environ, WATCHDOG_TEST_SAMPLE='missing'):
            with self.assertRaisesRegex(FileNotFoundError, 'sample-0.dat') as missing:
                varactor.ac(*args)
        self.assert_reaped(1)
        self.assertNotEqual(Path(missing.exception.filename), stale_sample)
        with patch.dict(os.environ, WATCHDOG_TEST_SAMPLE='complete'):
            rows = varactor.ac(*args)
        self.assert_reaped(1)
        self.assertAlmostEqual(rows[0]['capacitance_f'], 1e-6 / (2 * math.pi * varactor.FREQUENCY), places=22)

    def test_varactor_evidence_keeps_previous_publication_until_all_tables_pass(self):
        out = self.work/'evidence'
        tables = self.work/'tables'
        tables.mkdir()
        evidence = varactor_evidence
        (tables/'dc.dat').write_text(' '.join(evidence.DC_VECTORS)+'\n'+''.join(
            f'{bias} {bias} 1e-12 .3 0 0\n' for bias in evidence.BIASES))
        (tables/'ac.dat').write_text(' '.join(evidence.AC_VECTORS)+'\n'
                                    f'{evidence.FREQUENCY} {-2 * math.pi * evidence.FREQUENCY * 1e-12}\n')
        self.sleeper.write_text(
            '#!/bin/sh\nif [ "$2" = --version ]; then printf "ngspice-44.2\\n"; exit; fi\n'
            'cp "$WATCHDOG_TEST_TABLES/dc.dat" .\n'
            'for sample in 0 1 2 3 4 5 6 7; do\n'
            '  if [ "${PWD##*/}:$WATCHDOG_TEST_SAMPLE:$sample" != ff:missing:7 ]; then\n'
            '    cp "$WATCHDOG_TEST_TABLES/ac.dat" "ac-$sample.dat"\n'
            '  fi\ndone\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\n'
            'if [ "${PWD##*/}:$WATCHDOG_TEST_SAMPLE" = ff:stalled ]; then exec sleep 30; fi\n')
        self.enterContext(patch.dict(os.environ, WATCHDOG_TEST_TABLES=str(tables), WATCHDOG_TEST_SAMPLE='complete'))
        out.mkdir()
        sentinel = out/'user-notes.txt'
        sentinel.write_text('Keep this file in the evidence directory.\n')
        evidence.run(out)
        self.assert_reaped(3)
        nested = out/'tt'/'user-notes.txt'
        nested.write_text('Keep this file in the corner directory.\n')
        identities = {path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in (sentinel, nested)}
        original = {p.relative_to(out): p.read_bytes() for p in out.rglob('*') if p.is_file()}
        evidence_test_guard = .5
        with (patch.object(evidence, 'DECK_HANG_GUARD_S', evidence_test_guard),
              patch.dict(os.environ, WATCHDOG_TEST_SAMPLE='stalled',
                         WATCHDOG_TEST_READY_GUARD=str(evidence_test_guard))):
            with self.assertRaisesRegex(InvocationTimeout, 'ff: timed out'):
                evidence.run(out)
        self.assert_reaped(2)
        self.assertFalse(list(self.work.glob('.evidence-attempt-*')))
        timings, = self.work.glob('.evidence-timings-*.jsonl')
        rows = {row['case']: row for row in map(json.loads, timings.read_text().splitlines())}
        self.assertEqual(rows['tt']['outcome'], 'exit')
        self.assert_timing_row(rows['ff'], 'ff', evidence_test_guard)
        with patch.dict(os.environ, WATCHDOG_TEST_SAMPLE='missing'):
            with self.assertRaisesRegex(FileNotFoundError, 'ac-7.dat'):
                evidence.run(out)
        self.assert_reaped(2)
        self.assertEqual({p.relative_to(out): p.read_bytes() for p in out.rglob('*') if p.is_file()}, original)
        (out/'curves.csv').write_text('previous evidence')
        result = evidence.run(out)
        self.assert_reaped(3)
        self.assertEqual(sweep.read_json(out/'summary.json'), result)
        self.assertEqual(set(result['corners']), set(evidence.CORNERS))
        self.assertEqual((out/'curves.csv').read_bytes(), original[Path('curves.csv')])
        for corner in evidence.CORNERS:
            self.assertEqual((out/corner/'ac.csv').read_bytes(), original[Path(corner, 'ac.csv')])
        for path, identity in identities.items():
            self.assertEqual(path.read_bytes(), original[path.relative_to(out)])
            self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), identity)
        self.assertFalse(list(self.work.glob('.evidence-attempt-*')))

    def test_varactor_publication_rolls_back_when_a_later_corner_is_read_only(self):
        out = self.work/'evidence'
        files = [Path(corner, name) for corner in varactor_evidence.CORNERS for name in ('ac.csv', 'dc.dat')]
        files += [Path('curves.csv'), Path('summary.json')]
        extra = Path('ff/fresh/trace.dat')

        def generate(work, generation, paths):
            for path in paths:
                target = work/path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f'{generation} {path}\n')

        varactor_evidence._publish(out, lambda work: generate(work, 'previous', files))
        sentinels = [out/'notes.txt', out/'ff/notes.txt', out/'ss/notes.txt']
        for path in sentinels:
            path.write_text('Unrelated notes\n')
        identities = {path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in sentinels}
        previous = {path: path.read_bytes() for path in out.rglob('*') if path.is_file()}
        ss = out/'ss'
        permissions = ss.stat().st_mode & 0o777
        replace = Path.replace

        def block_later_corner(source, target):
            if target.parent == ss:
                for path in [p for p in files if p.parent == Path('ff')] + [extra]:
                    self.assertEqual((out/path).read_text(), f'new {path}\n')
                ss.chmod(0o555)
                if os.access(ss, os.W_OK):  # Cover privileged test runners too.
                    raise PermissionError('Read-only corner')
            return replace(source, target)

        try:
            with (patch.object(Path, 'replace', block_later_corner), self.assertRaises(PermissionError)):
                varactor_evidence._publish(out, lambda work: generate(work, 'new', [*files, extra]))
        finally:
            ss.chmod(permissions)
        self.assertEqual({path: path.read_bytes() for path in out.rglob('*') if path.is_file()}, previous)
        self.assertFalse((out/extra.parent).exists())
        for path, identity in identities.items():
            self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), identity)
        self.assertFalse(list(self.work.glob('.evidence-attempt-*')))

    def test_version_probes_use_their_configured_guards(self):
        def installed_oxide(work):
            with patch.object(oxide_bench, 'libraries', return_value=()):
                oxide.run(work)

        def abstract_version(work):
            with patch.object(abstract, 'run_synthetic', return_value={'counts': {}, 'tool_versions': {}}):
                abstract.run(work)

        versions = (
            ('mixed', mixed.ngspice_version, mixed.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('noise', noise.run, noise.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('junction', junction.run, junction.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('oxide', installed_oxide, oxide.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('varactor', varactor_evidence.run, varactor_evidence.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('bit', lambda work: bit.run(work, self.spice), bit.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('column', column.run, bit.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('array', array.run, array.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('core', core.run, core.VERSION_HANG_GUARD_S, 'ngspice-version'),
            ('assembled', assembled.run, assembled.YOSYS_HANG_GUARD_S, 'yosys-version'),
            ('abstract', abstract_version, abstract.OPENROAD_TIMEOUT, 'openroad-version'),
            ('pilot', lambda work: pilot.native('sta', ('-version',), work, 'sta-version.log'),
             pilot.TOOL_HANG_GUARD_S, 'sta-version'),
            ('timing', lambda work: timing._timing_result(work, {}, {'counts': {'replay_decks': 30}}),
             timing.VERSION_HANG_GUARD_S, 'sta-version'),
        )
        for label, launch, guard, case in versions:
            with self.subTest(probe=label):
                self.assertGreaterEqual(guard, 60)
                self.assert_subprocess_timeout(label, launch, guard, case, mode='version')

    def test_grid_and_matrix_version_timeouts_report_infrastructure_failure(self):
        real_run = execution.run_process
        for check, guard, case in ((grid, grid.INITIAL_HANG_GUARD_S, 'ngspice-version'),
                                   (libraries, libraries.VERSION_HANG_GUARD_S, 'libraries-ngspice-version')):
            self.assertGreaterEqual(guard, 60)
            work = self.work/case
            result = work/'result.json'

            def shorten(argv, **options):
                self.assertEqual(Path(argv[0]).resolve(), self.sleeper)
                self.assertEqual(options['timeout'], guard)
                return real_run(argv, **dict(options, timeout=self.short_guard))

            with (patch.object(check, 'BUILD', work), patch.object(execution, 'run_process', side_effect=shorten) as launch,
                  redirect_stdout(io.StringIO())):
                self.assertEqual(check.main(['--out', str(result)]), 2)
            launch.assert_called_once()
            self.assert_reaped(1)
            self.assert_timing(work/f'{case}.execution.json', case, guard, 'version')
            row = json.loads(result.read_text())
            self.assertEqual(row['status'], 'could not run')
            self.assertIn(f'{case}: timed out', row['error'])

    def test_deck_and_tool_launchers_use_their_configured_guards(self):
        contract = load_contract()
        probe = timing.probe_netlist(contract)
        spice_case = NoiseCase('target', 'n', 1000, .5, .05, 27)
        audit = Mock()
        circuit = SimpleNamespace(deck=lambda analyses: 'Loaded oxide')
        aliases = defaultdict(lambda: 'node')

        def evidence_deck(work):
            original = varactor_evidence.timed_run

            def with_version(argv, log, *, mode, **kwargs):
                if mode == 'version':
                    return subprocess.CompletedProcess(argv, 0, stdout='ngspice-44.2')
                return original(argv, log, mode=mode, **kwargs)

            with patch.object(varactor_evidence, 'timed_run', side_effect=with_version):
                varactor_evidence.run(work)

        def assembled_control(work):
            with patch.object(assembled, 'bench_source', return_value=''):
                assembled.simulate(work, {}, '', contract, self.bin/'yosys', ())

        def route(work):
            fixture = SimpleNamespace(pitch=1, units=1000, supplies=(),
                                      endpoints={('TOP', 'rail_probe', 'rail_left', 'metal1'): (1, 2, 3, 4)})
            view = SimpleNamespace(name='macro')
            with patch.object(abstract, '_straight_guides', return_value=''):
                abstract._route(work, view, abstract.Inputs(), self.bin/'openroad', 'CLK', fixture)

        def loader_refusal(work):
            loader = work/'loader.tcl'
            early, late = work/'early.lib', work/'late.lib'
            loader.write_text(f'read_liberty -min {early.name}\n')
            failed = ('ff', '-min', str(early.with_suffix('.missing.lib')), '1')
            reason = repr(timing._relative_calls([failed])[0])
            with (patch.object(timing, '_loader_faults', return_value={}),
                  patch.object(timing, '_probe_release_loader', return_value=({}, 0, '')),
                  patch.object(timing, '_check_load_calls', side_effect=AssertionError(reason))):
                timing._check_loader_controls(work, loader, {'ff': {}},
                                              {'tt': (early, late), 'ff': (early, late)}, contract, probe)

        cases = (
            ('noise', lambda work: spectra.execute(self.spice, work, 'spectra', 'lib', spice_case, ()),
             spectra.DECK_HANG_GUARD_S, f'{self.work.name}/noise/spectra'),
            ('varactor', lambda work: varactor.invoke(work, 'refusal', refusal=True),
             varactor.DECK_HANG_GUARD_S, 'varactor'),
            ('evidence', evidence_deck, varactor_evidence.DECK_HANG_GUARD_S, 'tt'),
            ('loaded', lambda work: list(loaded.solve(circuit, (), self.spice, work/'drive-1', audit, 'drive=1')),
             oxide_bench.DECK_HANG_GUARD_S, 'drive-1'),
            ('bit', lambda work: bit.simulate(self.spice, work, 'tt', 'missed-write', (), 'op', (), 'time', 0, 1),
             bit.DECK_HANG_GUARD_S, 'missed-write'),
            ('array', lambda work: array.transient(work, 'crossed-data', '', array.OPERATIONS, crossed_data=True),
             array.DECK_HANG_GUARD_S, 'crossed-data'),
            ('core', lambda work: core_bench.simulate(work, contract, aliases, 'tt', core_bench.operations(), True),
             core_bench.DECK_HANG_GUARD_S, 'tt-ignored-cs'),
            ('extraction', lambda work: core.extract_loads(work, 'fine', {}),
             core.EXTRACTION_HANG_GUARD_S, 'fine-extract'),
            ('functional', lambda work: functional.yosys(work, 'scoreboard', ''),
             functional.YOSYS_HANG_GUARD_S, 'scoreboard'),
            ('assembled', assembled_control, assembled.YOSYS_HANG_GUARD_S, 'assembled'),
            ('route', route, abstract.OPENROAD_TIMEOUT, 'route'),
            ('pilot', lambda work: pilot.native('sta', ('-exit', 'ss-path.tcl'), work, 'ss-path.log'),
             pilot.TOOL_HANG_GUARD_S, 'ss-path'),
            ('timing', lambda work: timing._probe_timing(work, 'tt-sta', '', contract, probe, tool='sta'),
             timing.TIMING_HANG_GUARD_S, 'tt-sta'),
            ('timing-openroad', lambda work: timing._probe_timing(work, 'tt-openroad', '', contract, probe,
                                                                 tool='openroad'),
             timing.OPENROAD_HANG_GUARD_S, 'tt-openroad'),
            ('loader-refusal', loader_refusal, timing.LOADER_HANG_GUARD_S, 'release-unknown-corner'),
            ('guide', lambda work: timing._check_guide(work, work, timing.ROOT/'docs/guide/digital-flow.md',
                                                       Mock(timing=lambda corner: ('first.lib', 'second.lib')),
                                                       {name: ('early.lib', 'late.lib') for name in timing.CORNERS},
                                                       contract),
             timing.LOADER_HANG_GUARD_S, 'guide-sta-tt'),
        )
        for label, launch, guard, case in cases:
            with self.subTest(probe=label):
                self.assert_subprocess_timeout(label, launch, guard, case)
        audit.require.assert_not_called()

    def test_openroad_version_and_guide_use_openroad_guard(self):
        contract = load_contract()
        command = timing.command

        def complete_sta(argv, log, **options):
            if Path(argv[0]).name == 'openroad':
                return command(argv, log, **options)
            mode = options['mode']
            guard = timing.LOADER_HANG_GUARD_S if mode == 'loader-guide' else timing.VERSION_HANG_GUARD_S
            self.assertEqual(options['timeout'], guard)
            master = contract.data['master']
            return subprocess.CompletedProcess(argv, 0, stderr='',
                                               stdout=f'Path Type: min\n({master})\nPath Type: max\n({master})\n')

        def openroad_guide(work):
            guide = timing.ROOT/'docs/guide/digital-flow.md'
            with patch.object(timing, '_check_load_calls'):
                timing._check_guide(work, work, guide, Mock(timing=lambda corner: ('a.lib', 'b.lib')),
                                    {name: ('early.lib', 'late.lib') for name in timing.CORNERS}, contract)

        with patch.object(timing, 'command', side_effect=complete_sta):
            self.assert_subprocess_timeout('openroad-guide', openroad_guide, timing.OPENROAD_HANG_GUARD_S,
                                           'guide-openroad-tt', mode='loader-guide')
            self.assert_subprocess_timeout('openroad-version',
                                           lambda work: timing._timing_result(work, {}, {'counts': {'replay_decks': 30}}),
                                           timing.OPENROAD_HANG_GUARD_S, 'openroad-version', mode='version')

    def test_split_clock_timeout_is_not_a_detected_routing_control(self):
        def split_clock(work):
            rail = (0, 0, 59660, 280)
            obstruction = (0, 0, 10, 10)
            view = SimpleNamespace(name='macro', rule_widths={('metal1', rail): rail[3]-rail[1]})
            fixture = SimpleNamespace(pitch=1, units=1000, supplies=(), wide_rail=rail, obstruction=obstruction,
                                      endpoints={('TOP', 'rail_probe', 'rail_left', 'metal1'): rail})
            for name in ('access.def', 'macro.lef', 'missing-obstruction.lef'):
                (work/name).write_text('fixture\n')
            original = abstract.timed_command

            def complete_routes(argv, log, **options):
                self.assertEqual(options['timeout'], abstract.OPENROAD_TIMEOUT)
                if argv[-1] == 'split-clock.tcl':
                    return original(argv, log, **options)
                self.assertEqual(argv[-1], 'route.tcl')
                (log.parent/'routed.def').write_text('routed\n')
                (log.parent/'route.drc').write_text('')
                return subprocess.CompletedProcess(argv, 0, stdout='')

            with (patch.object(abstract, '_straight_guides', return_value=''),
                  patch.object(abstract, 'timed_command', side_effect=complete_routes),
                  patch.object(abstract, '_check_route_outputs'),
                  patch.object(abstract, '_check_route_readback') as readback,
                  patch.object(abstract, '_merge_route'),
                  patch.object(abstract, '_merged_probe_overlap', side_effect=(0, 100)),
                  patch.object(abstract, '_check_merged_connections',
                               side_effect=(None, AssertionError('probe short to rail'))),
                  patch.object(abstract, 'read_lef', return_value=view),
                  patch.object(abstract, '_replace_rectangle', return_value=''),
                  patch.object(abstract, '_split_clock', return_value='split\n'),
                  patch.object(abstract, '_merged_drc',
                               side_effect=(0, abstract.MergedDRCError({'METAL1.5': 1})))):
                try:
                    abstract._route(work, view, abstract.Inputs(), self.bin/'openroad', 'CLK', fixture)
                finally:
                    self.assertEqual(readback.call_count, 3)

        self.assert_subprocess_timeout('split-clock', split_clock, abstract.OPENROAD_TIMEOUT, 'split-clock',
                                       mode='abstract-route-control')

    def test_library_timeouts_are_independent_of_cpu_and_electrical_verdicts(self):
        for name, launch, mode in (
            ('matrix', lambda runner: runner.run(libraries.Case('matrix', None, '', '', {}, category='range')),
             'range'),
            ('passive-load', lambda runner: libraries.passive_load_times(runner, self.work), 'passive-source-op'),
            ('per-copy-control', lambda runner: libraries.timed_load(runner, self.work/'control.lib', 'tt',
                                                                    'per-copy-control'), 'paired-source-cpu'),
        ):
            with self.subTest(probe=name):
                runner = libraries.Runner(self.spice, self.work, timeout=self.short_guard)
                with self.assertRaisesRegex(libraries.CouldNotRun, f'{name}: simulator timeout'):
                    launch(runner)
                self.assert_reaped(1)
                self.assert_timing(self.work/name/'ngspice.execution.json', name, self.short_guard, mode)
                self.assertEqual((runner.rows, runner.load_rows), ([], []))

    def test_grid_and_live_fit_launchers_never_accept_a_timed_out_deck(self):
        simulator = grid.Simulator(self.spice, self.short_guard)
        try:
            with self.assertRaisesRegex(grid.CouldNotRun, 'grid-point: simulator timeout'):
                simulator.execute(self.work/'grid-point', 'Grid point')
            self.assertFalse(simulator.active)
        finally:
            simulator.close()
        self.assert_reaped(1)
        self.assert_timing(self.work/'grid-point/ngspice.execution.json', f'{self.work.name}/grid-point',
                           self.short_guard, 'grid')

        simulator = LiveSimulator(scratch=self.work, execution_log=self.work/'fit-executions.jsonl')
        real_run = execution.run_process
        for kind, guard, launch in (
                ('version', simulator.VERSION_HANG_GUARD_S, simulator.version),
                ('bench', 180, lambda: simulator.execute('Nominal target'))):
            def shorten(argv, **options):
                self.assertEqual(options['timeout'], guard)
                return real_run(argv, **dict(options, timeout=self.short_guard))

            with patch('checks.models.live_spice.run_process', side_effect=shorten):
                with self.assertRaisesRegex(InvocationTimeout, f'svt-{kind}-[0-9]+: timed out'):
                    launch()
            self.assert_reaped(1)
        rows = [json.loads(path.read_text()) for path in self.work.glob('timings-*/*.json')]
        self.assertCountEqual([row['outcome'] for row in rows], ['timeout', 'timeout'])
        self.assertTrue(all(row['wall_seconds'] >= self.short_guard for row in rows))

    def test_sram_timeouts_leave_sweep_and_replay_without_measurements(self):
        contract = load_contract()
        shards = sweep.inventory(contract)
        target = shards['read-tt'][0]
        case = shards['replay-tt'][0]
        inputs = {target.corner: Inputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool')}
        binary = 'a'*64

        for independent, guard in ((False, sweep.NGSPICE_TIMEOUT_S), (True, sweep.REPLAY_TIMEOUT_S)):
            with self.subTest(independent=independent):
                mode = 'independent' if independent else 'primary'
                out = self.work/f'sweep-{mode}'
                out.mkdir()
                original = sweep.ngspice
                guards = []

                def shorten(directory, name, **kwargs):
                    guards.append(kwargs['timeout'])
                    self.assertEqual(kwargs['case'], target.label)
                    self.assertEqual(kwargs['mode'], f'sweep-{mode}')
                    self.assertEqual(kwargs['omp_thread_limit'], 1 if independent else None)
                    return original(directory, name, **dict(kwargs, timeout=self.short_guard))

                measure = 'independent_evidence' if independent else 'measure'
                store = sweep.Store(out, contract, inputs, binary=binary)
                with (patch.object(sweep, 'ngspice', side_effect=shorten),
                      patch.object(sweep, measure) as measured, redirect_stderr(io.StringIO())):
                    with self.assertRaisesRegex(sweep.ProbeInterrupted, f'{re.escape(target.label)}.*attempt 3'):
                        store.trial(target, independent=independent)
                    measured.assert_not_called()
                self.assertEqual(guards, [n*guard for n in range(1, 4)])
                self.assert_reaped(3)
                self.assertFalse(list(out.rglob('piece.json')))
                self.assertFalse(list(out.rglob('refusal.json')))
                receipts = sorted(out.rglob('resources.json'))
                self.assertEqual(len(receipts), 3)
                for path in receipts:
                    self.assert_timing(path, target.label, self.short_guard, f'sweep-{mode}')
                    with self.assertRaisesRegex(ValueError, 'ngspice timeout in resources.json'):
                        sweep.verify_saved_simulation(path.parent, target)
                decks = {(path.parent/'bench.cir').read_bytes() for path in receipts}
                self.assertEqual(len(decks), 1)

                key = sweep.probe_key(contract, inputs, target, None, independent=independent)
                # A resumed probe can publish a measured electrical failure.
                def completed(work, name, **options):
                    (work/'spice.log').write_text('completed\n')
                    sweep.write_json(work/'resources.json', {'exit_status': 0})

                resumed = sweep.Store(out, contract, inputs, binary=binary)
                with (patch.object(sweep, 'ngspice', side_effect=completed),
                      patch.object(sweep, measure, return_value=(False, {'voltage': .2})),
                      redirect_stdout(io.StringIO())):
                    result = resumed.trial(target, independent=independent)
                self.assertEqual(result['key'], key)
                self.assertIs(result['passed'], False)
                self.assertEqual(resumed.launched, 1)

        key = sweep.probe_key(contract, inputs, target, None, independent=True)
        identity = sweep.digest(sweep.canonical(key))
        item = SimpleNamespace(target=target, case=case, label=case.label,
                               saved={'offset_ps': None, 'piece': identity})
        out = self.work/'installed'
        out.mkdir()

        def shorten_replay(directory, name, **kwargs):
            self.assertEqual(kwargs['timeout'], sweep.REPLAY_TIMEOUT_S)
            self.assertEqual(kwargs['omp_thread_limit'], 1)
            return sweep.ngspice(directory, name, **dict(kwargs, timeout=self.short_guard))

        with patch.object(replay, 'ngspice', side_effect=shorten_replay):
            with self.assertRaisesRegex(replay.ReplaySimulationError, re.escape(case.label)+'.*exceeded'):
                replay._run_fresh(out, contract, inputs, binary, item)
        self.assert_reaped(1)
        self.assertFalse(list(out.rglob('piece.json')))
        receipt, = out.rglob('resources.json')
        self.assert_timing(receipt, case.label, self.short_guard, 'installed-replay')

    def test_sram_launch_and_receipt_errors_leave_probe_resumable(self):
        contract = load_contract()
        case = sweep.inventory(contract)['read-tt'][0]
        inputs = {case.corner: Inputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool')}
        binary = 'a'*64

        self.spice.unlink()
        with patch.object(sweep, 'measure') as measure:
            store = sweep.Store(self.work, contract, inputs, binary=binary)
            with self.assertRaises(FileNotFoundError):
                store.trial(case)
            measure.assert_not_called()
        self.assertFalse(list(self.work.rglob('refusal.json')))

        self.spice.symlink_to(self.sleeper)
        self.sleeper.write_text('#!/bin/sh\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\nexit 0\n')
        with (patch.object(sweep, 'measure') as measure,
              patch.object(mixed, 'write_json', side_effect=PermissionError('Cannot write resources receipt'))):
            store = sweep.Store(self.work, contract, inputs, binary=binary)
            with self.assertRaisesRegex(PermissionError, 'Cannot write resources receipt'):
                store.trial(case)
            measure.assert_not_called()
        self.assert_reaped(1)
        self.assertFalse(list(self.work.rglob('refusal.json')))
        self.assertFalse(list(self.work.rglob('piece.json')))

        with (patch.object(sweep, 'measure', return_value=(True, {'voltage': .9})),
              redirect_stdout(io.StringIO())):
            store = sweep.Store(self.work, contract, inputs, binary=binary)
            piece = store.trial(case)
        self.assert_reaped(1)
        self.assertTrue(piece['passed'])
        self.assertEqual(piece['key'], sweep.probe_key(contract, inputs, case, None))
        published, = self.work.rglob('piece.json')
        self.assertEqual(sweep.read_json(published), piece)
        self.assertFalse(list(self.work.rglob('refusal.json')))

    def test_sram_restart_validates_and_archives_a_saved_failed_launch(self):
        for command in ('ngspice', 'missing-executable'):
            with self.subTest(command=command):
                self.check_sram_failed_launch_restart(command)

    def check_sram_failed_launch_restart(self, command):
        contract = load_contract()
        case = sweep.inventory(contract)['read-tt'][0]
        cases = {'read-tt': [case]}
        out = self.work/command
        inputs = {case.corner: Inputs(b'circuit', b'layout', b'loads', b'model', b'grid', b'tool')}
        binary = 'a'*64
        frozen = sweep.freeze(contract, inputs, cases)
        order = sweep.base64.b64encode(sweep.zlib.compress(b'{}')).decode()
        args = SimpleNamespace(out=out, shard='read-tt', limit=None, start=time.monotonic(), rc_order=order,
                               freeze=sweep.digest(sweep.canonical(frozen)))
        launch = sweep.ngspice

        def old_launch(*argv, **options):
            try:
                launch(*argv, **options)
            except FileNotFoundError as exc:
                raise RuntimeError(sweep.refusal_error(exc)) from exc

        with (patch.object(sweep, 'qualify_launch', return_value=(frozen, inputs, binary)),
              patch.object(sweep, 'measure', return_value=(True, {'voltage': .9})) as measure,
              redirect_stdout(io.StringIO())):
            with (patch.object(sweep, 'ngspice', side_effect=old_launch),
                  patch.object(sweep, 'executable', return_value=str(self.work/'uninstalled'/command))):
                self.assertEqual(sweep.run_shard(args, contract, cases), 1)
            measure.assert_not_called()
            probe, = (out/'refusals').iterdir()
            receipt = probe/'refusal.json'
            original = receipt.read_bytes()
            record = sweep.read_json(receipt)
            refusal = sweep.case_path(out, case, refused=True)
            refused_case = refusal.read_bytes()
            self.assertEqual(record['stage'], 'simulation')
            self.assertTrue(record['error'].endswith(': '+command))
            self.assertEqual((probe/'spice.log').read_bytes(), b'')
            self.assertFalse((probe/'resources.json').exists())

            self.sleeper.write_text('#!/bin/sh\nprintf "%s\\n" "$$" >> "$WATCHDOG_TEST_PIDS"\nexit 0\n')
            collector = sweep.Store(out, contract, inputs, collecting=True)
            with self.assertRaises(sweep.CaseRefusal) as saved:
                collector.trial(case)
            self.assertEqual(str(saved.exception), record['error'])
            (probe/'spice.log').write_text('Electrical diagnostic\n')
            record['files'] = sweep.probe_files(probe)
            sweep.atomic_json(receipt, record)
            with self.assertRaisesRegex(ValueError, 'Invalid legacy launcher refusal'):
                sweep.run_shard(args, contract, cases)
            (probe/'spice.log').write_bytes(b'')
            receipt.write_bytes(original)
            sweep.atomic_json(refusal, sweep.read_json(refusal) | {'error': 'Different error'})
            with self.assertRaisesRegex(ValueError, 'Invalid legacy launcher case receipt'):
                sweep.run_shard(args, contract, cases)

            sweep.atomic_json(refusal, json.loads(refused_case) | {'refused_piece': '0'*64})
            conflicting = refusal.read_bytes()
            bundle = {p: p.read_bytes() for p in probe.iterdir()}
            with patch.object(sweep, 'ngspice', wraps=launch) as resumed_launch:
                with self.assertRaisesRegex(ValueError, 'Invalid legacy launcher case receipt'):
                    sweep.run_shard(args, contract, cases)
                resumed_launch.assert_not_called()
                measure.assert_not_called()
                self.assertFalse(self.pid_log.exists())
                self.assertEqual({p: p.read_bytes() for p in probe.iterdir()}, bundle)
                self.assertEqual(refusal.read_bytes(), conflicting)
                self.assertFalse((out/'requeued-launches').exists())
                self.assertFalse(list(out.rglob('piece.json')))
                self.assertFalse(sweep.case_path(out, case).exists())

                refusal.write_bytes(refused_case)
                self.assertEqual(sweep.run_shard(args, contract, cases), 0)
                resumed_launch.assert_called_once()
            measure.assert_called_once()
        self.assert_reaped(1)
        piece, = (out/'pieces').glob('*/piece.json')
        self.assertEqual(piece.parent.name, probe.name)
        self.assertTrue(sweep.read_json(piece)['passed'])
        self.assertTrue(sweep.case_path(out, case).exists())
        self.assertFalse(refusal.exists())
        self.assertFalse(probe.exists())
        archive, = (out/'requeued-launches').iterdir()
        self.assertEqual((archive/probe.name/'refusal.json').read_bytes(), original)
        self.assertEqual((archive/refusal.name).read_bytes(), refused_case)

    def test_converter_timeout_cannot_produce_a_conversion(self):
        def synthesize(argv, log):
            destination = log.parent/'flow'
            destination.mkdir()
            (destination/'synth.json').write_text('{"modules":{"ramp_ctrl":{}}}')

        original = mixed.simulate

        def shorten(argv, work, log, **kwargs):
            self.assertEqual(kwargs['timeout'], mixed.CONVERTER_HANG_GUARD_S)
            return original(argv, work, log, **dict(kwargs, timeout=self.short_guard))

        with (patch.object(mixed, 'ngspice_version', return_value='44.2'),
              patch.object(mixed, 'command', side_effect=synthesize),
              patch.object(mixed.converter, 'libraries', return_value=('', (), {})),
              patch.object(mixed.converter, 'compose', return_value=(SimpleNamespace(lines=()), {}, 'model')),
              patch.object(mixed, 'simulate', side_effect=shorten),
              patch.object(mixed, 'assess') as assess):
            with self.assertRaisesRegex(TimeoutError, 'vin-.*ngspice exceeded'):
                mixed.run(self.work)
        assess.assert_not_called()
        self.assert_reaped(1)
        receipt, = self.work.rglob('resources.json')
        case = receipt.parent.parent.name + '/spice'
        self.assert_timing(receipt, case, self.short_guard, 'converter')
        summary, = self.work.rglob('measurements.json')
        self.assertEqual(json.loads(summary.read_text())['conversions'], [])

    def test_pilot_keeps_a_resource_receipt_for_a_killed_child(self):
        for name, extended, guard, mode in (
                ('bench.cir', False, pilot.PRIMARY_HANG_GUARD_S, 'pilot-primary'),
                ('independent.cir', False, pilot.INDEPENDENT_HANG_GUARD_S, 'pilot-independent'),
                ('independent.cir', True, pilot.EXTENDED_HANG_GUARD_S, 'pilot-extended-independent')):
            with self.subTest(deck=name, extended=extended):
                work = self.work/(name.removesuffix('.cir') + ('-extended' if extended else ''))
                work.mkdir()
                original = mixed.simulate

                def shorten(argv, directory, log, **kwargs):
                    self.assertEqual(kwargs['timeout'], guard)
                    return original(argv, directory, log, **dict(kwargs, timeout=self.short_guard))

                with patch.object(mixed, 'simulate', side_effect=shorten):
                    with self.assertRaisesRegex(TimeoutError, f'{work.name}: ngspice exceeded') as timeout:
                        pilot.ngspice(work, name, extended=extended)
                self.assert_reaped(1)
                self.assertTrue(str(timeout.exception).endswith('spice.log'))
                self.assertNotIn(str(self.work), str(timeout.exception))
                self.assert_timing(work/'resources.json', f'{self.work.name}/{work.name}', self.short_guard, mode)
                self.assertEqual(sweep.read_json(work/'resources.json')['exit_status'], -signal.SIGKILL)

    def test_pilot_timeout_in_status_uses_checkout_relative_log(self):
        build = execution.ROOT/'build'
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=build) as directory:
            work = Path(directory)/'write_setup-00'
            work.mkdir()
            with patch.object(pilot, 'PRIMARY_HANG_GUARD_S', self.short_guard):
                with self.assertRaisesRegex(mixed.SimulationTimeout, 'write_setup-00: ngspice exceeded') as timeout:
                    pilot.ngspice(work, 'bench.cir')
            self.assert_reaped(1)
            row = dict(name='sram/pilot', status='could not run', counts={}, error=str(timeout.exception))
            table = run_all.render([row], 1, 2)
            self.assertIn(f'see {(work/"spice.log").relative_to(execution.ROOT)}', table)
            self.assertNotRegex(table, r'(?<![\w./-])/')
