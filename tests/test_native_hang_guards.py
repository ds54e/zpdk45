# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise native guards at the real launcher without installed EDA programs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.cells import check as cells, junction, verilog as cell_verilog
from checks.cells.candidates import measure, qualify, routing
from checks.common import ROOT, error_summary
from checks.digital import routed
from checks.digital.paths import combinational, compare
from checks.digital.platform import check as platform, physical
from checks.digital.tools import check as digital_tools
from checks.examples import check as examples
from checks.fill import check as fill
from checks.io import check as pads, spice as pad_spice, verilog as pad_verilog, views
from checks.io.openroad import check as pad_openroad
from checks.lvs.netlist import netgen_cases, xschem_cases
from checks.pex import post_layout
from checks.schematic import check as schematic
from env import check_tools
from env.lock import load_lock
from generators.io import views as installed_pads
from generators.klayout import generate, lvs
from tests.hvt_fit_fixture import (
    DETACHED_SLEEPING_TREE, adopt_processes, assert_detached_tree_reaped,
)
from tests.test_divider_check import ROUTED_HOLD_FAILURE
from tests.test_io_clamp_table import CLAMP_LOG
from tools.zpdk45_drc import CLIError


LVS_REPORT = ('#%lvsdb-klayout\nlayout(top(TOP) unit(0.0005) circuit(TOP))\n'
              'reference(circuit(TOP))\nxref(circuit(TOP TOP match))\n')
LVS_NO_MATCH_REPORT = (
    '#%lvsdb-klayout\nlayout(top(TOP) unit(0.0005) circuit(TOP) circuit(CHILD))\n'
    'reference(circuit(TOP) circuit(CHILD))\n'
    'xref(circuit(TOP TOP match) circuit(CHILD CHILD nomatch))\n'
)


def completed(stdout='', *, stderr='', code=0, files=()):
    # Correct and damaged results have the same intentional delay.
    writes = ''.join(f'Path({str(path)!r}).write_text({content!r})\n' for path, content in files)
    body = ('from pathlib import Path\nimport sys, time\ntime.sleep(0.12)\n' + writes
            + f'sys.stdout.write({stdout!r})\nsys.stderr.write({stderr!r})\nsys.exit({code})\n')
    return [sys.executable, '-c', body]


def drc_fixture(deck):
    doc = generate.load_tech()
    ids = [rule['id'] for rule in generate.output_rules(doc)]
    deck.parent.mkdir(parents=True, exist_ok=True)
    deck.write_text(''.join(f'layer.output("{name}")\n' for name in ids))
    categories = ''.join(f'<category><name>{name}</name></category>' for name in ids)
    return f'<report-database><categories>{categories}</categories><items/></report-database>'


class AcceptedVersion(Exception):
    """The caller reached its first work item after version validation."""


class NativeGuardTests(unittest.TestCase):
    def setUp(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='native-guard-', dir=build)))
        self.marker = self.work/'tree'
        self.launch = check_tools._run_native

    def wait_for(self, predicate):
        deadline = time.monotonic() + 8
        while not predicate():
            self.assertLess(time.monotonic(), deadline, 'Process fixture did not get ready')
            time.sleep(.01)

    def test_paused_supervisor_uses_the_native_exit_status_at_expiry(self):
        for status in (0, 7, None):
            with self.subTest(status=status), ThreadPoolExecutor(max_workers=1) as pool:
                self.marker.unlink(missing_ok=True)
                tool = (
                    'import os, signal, sys, time\nfrom pathlib import Path\n'
                    'supervisor = os.getppid()\n'
                    'Path(sys.argv[1]).write_text(f"{supervisor} {os.getpid()}")\n'
                    'os.kill(supervisor, signal.SIGSTOP)\n'
                    + ('time.sleep(30)\n' if status is None else f'sys.exit({status})\n')
                )
                guard = 1
                future = pool.submit(check_tools.guarded_run,
                                     [sys.executable, '-c', tool, self.marker],
                                     operation='paused supervisor fixture', timeout=guard)
                self.wait_for(lambda: self.marker.exists() and len(self.marker.read_text().split()) == 2)
                supervisor, native = map(int, self.marker.read_text().split())
                supervisor_stat = Path('/proc')/str(supervisor)/'stat'
                native_stat = Path('/proc')/str(native)/'stat'
                try:
                    self.wait_for(lambda: supervisor_stat.read_text().rsplit(')', 1)[1].split()[0] == 'T')
                    if status is not None:
                        self.wait_for(lambda: native_stat.read_text().rsplit(')', 1)[1].split()[0] == 'Z')
                    time.sleep(guard)
                    self.assertFalse(future.done())
                finally:
                    os.kill(supervisor, signal.SIGCONT)
                if status is None:
                    with self.assertRaisesRegex(check_tools.NativeHang, 'paused supervisor fixture hung'):
                        future.result(timeout=8)
                else:
                    self.assertEqual(future.result(timeout=8).returncode, status)
                self.assertFalse(native_stat.exists())

    def test_blocked_sigterm_is_escalated_and_detached_descendants_are_reaped(self):
        tool = ('import signal\nsignal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])\n'
                + DETACHED_SLEEPING_TREE)
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])
        try:
            with self.assertRaisesRegex(check_tools.NativeHang, 'blocked fixture hung'):
                # The leader exits but an adopted child still needs cleanup.
                tool = tool.replace('sleep(30)', 'if os.getpid() != root: sleep(30)')
                check_tools.guarded_run([sys.executable, '-c', tool, self.marker],
                                        operation='blocked fixture', timeout=.65)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        assert_detached_tree_reaped(self, self.marker)

    def test_caller_group_cancellation_restores_outputs_and_leaves_other_commands_alone(self):
        output = self.work/'report'
        original = b'prior\x00report\n'
        output.write_bytes(original)
        caller_code = ('import sys\nfrom pathlib import Path\n'
                       'from env.check_tools import guarded_run\n'
                       'guarded_run(sys.argv[2:], operation="cancelled fixture", timeout=30, '
                       'fresh=(Path(sys.argv[1]),))\n')
        tool = f'from pathlib import Path\nPath({str(output)!r}).write_bytes(b"partial")\n'
        tool += DETACHED_SLEEPING_TREE
        peer_ready, peer_release = self.work/'peer-ready', self.work/'peer-release'
        peer = ('import sys, time\nfrom pathlib import Path\n'
                'Path(sys.argv[1]).touch()\n'
                'while not Path(sys.argv[2]).exists(): time.sleep(.01)\n')
        with (adopt_processes('caller cancellation fixture'),
              ThreadPoolExecutor(max_workers=1) as pool,
              subprocess.Popen([sys.executable, '-B', '-c', caller_code, output,
                                sys.executable, '-c', tool, self.marker],
                               cwd=ROOT, start_new_session=True) as caller):
            other = pool.submit(check_tools.guarded_run,
                                [sys.executable, '-c', peer, peer_ready, peer_release],
                                operation='independent fixture', timeout=12)
            try:
                self.wait_for(lambda: peer_ready.exists() and self.marker.exists()
                              and len(self.marker.read_text().split()) == 3)
                self.assertEqual(output.read_bytes(), b'partial')
                leader = int(self.marker.read_text().split()[0])
                supervisor = int((Path('/proc')/str(leader)/'stat').read_text().rsplit(')', 1)[1].split()[1])
                os.killpg(caller.pid, signal.SIGTERM)
                self.assertEqual(caller.wait(timeout=8), -signal.SIGTERM)
                self.wait_for(lambda: os.waitpid(supervisor, os.WNOHANG)[0] == supervisor)
                assert_detached_tree_reaped(self, self.marker)
                self.assertEqual(output.read_bytes(), original)
                self.assertFalse(other.done())
            finally:
                if caller.poll() is None:
                    caller.terminate()
                    caller.wait(timeout=8)
                peer_release.touch()
            self.assertEqual(other.result(timeout=8).returncode, 0)

    def test_ignored_sigchld_preserves_nonzero_and_signal_exits(self):
        previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            for shell, code in [('exit 7', 7), ('kill -TERM $$', -signal.SIGTERM)]:
                result = check_tools.guarded_run(['/bin/sh', '-c', shell],
                                                 operation='waitable fixture', timeout=2)
                self.assertEqual(result.returncode, code)
        finally:
            signal.signal(signal.SIGCHLD, previous)

    def test_missing_or_invalid_status_is_a_supervisor_failure(self):
        popen = subprocess.Popen
        for body in ('', 'os.write(int(sys.argv[1]), b"unknown 0\\n")'):
            def empty_supervisor(argv, **options):
                script = ('import os, sys\n'
                          'sys.stderr.buffer.write(b"record fixture diagnostic \\xff\\n")\n'
                          'sys.stderr.flush()\n' + body)
                return popen([sys.executable, '-c', script, argv[5]], **options)

            with (patch.object(check_tools.subprocess, 'Popen', side_effect=empty_supervisor),
                  self.assertRaisesRegex(check_tools.NativeSupervisorError,
                                         r'(?s)fixture.*supervisor status.*record fixture diagnostic')):
                check_tools.guarded_run(['/bin/true'], operation='record fixture', timeout=2,
                                        capture_output=True, text=True)
        with self.assertRaises(FileNotFoundError):
            check_tools.guarded_run([self.work/'absent-tool'], operation='launch fixture', timeout=2)

    def test_failed_writer_cannot_replace_prior_output(self):
        output = self.work/'report'
        rejected = self.work/'report.rejected'
        original = b'prior\x00report\n'
        output.write_bytes(original)
        for shell, status in [('printf partial > "$1"; kill -TERM $$', -signal.SIGTERM),
                              ('printf partial > "$1"; exit 7', 7)]:
            result = check_tools.guarded_run(['/bin/sh', '-c', shell, 'writer', output],
                                             operation='writer fixture', timeout=2, fresh=(output,))
            self.assertEqual(result.returncode, status)
            self.assertEqual(output.read_bytes(), original)
            self.assertEqual(rejected.read_bytes(), b'partial')
        with self.assertRaisesRegex(AssertionError, 'missing fresh output'):
            check_tools.guarded_run(['/bin/true'], operation='writer fixture', timeout=2, fresh=(output,))
        self.assertEqual(output.read_bytes(), original)
        self.assertFalse(rejected.exists())

    def test_writer_can_retry_after_rejected_directory(self):
        output = self.work/'samples.dat'
        rejected = self.work/'samples.dat.rejected'
        linked_dir = self.work/'keep'
        linked_dir.mkdir()
        marker = linked_dir/'marker'
        marker.write_text('keep')
        for writer in ('output.mkdir(); (output / "partial").write_text("partial")',
                       'output.symlink_to(sys.argv[2], target_is_directory=True)'):
            with self.subTest(writer=writer):
                output.write_bytes(b'original\r\n')
                program = 'from pathlib import Path\nimport sys\noutput = Path(sys.argv[1])\n' + writer
                with self.assertRaisesRegex(AssertionError, 'missing fresh output') as error:
                    check_tools.guarded_run([sys.executable, '-c', program, output, linked_dir],
                                            operation='directory writer', timeout=2, fresh=(output,))
                self.assertIn(f'Rejected output kept at {rejected}', error.exception.__notes__)
                self.assertEqual(output.read_bytes(), b'original\r\n')
                self.assertTrue(rejected.is_dir())

                check_tools.guarded_run(completed(files=[(output, 'valid\n')]),
                                        operation='retry writer', timeout=2, fresh=(output,))
                self.assertEqual(output.read_bytes(), b'valid\n')
                self.assertFalse(os.path.lexists(rejected))
                self.assertEqual(marker.read_text(), 'keep')

    def test_calibrated_guard_minimums(self):
        for operation, limit in (
            ('tool version', check_tools.VERSION_HANG_SECONDS),
            ('cell OpenROAD version', cells.OPENROAD_VERSION_HANG_SECONDS),
            ('cell layout', cells.CELL_LAYOUT_HANG_SECONDS),
            ('cell junction', junction.JUNCTION_HANG_SECONDS),
            ('cell Yosys', cell_verilog.YOSYS_HANG_SECONDS),
            ('candidate logic', qualify.LOGIC_HANG_SECONDS),
            ('candidate transient', measure.TRANSIENT_HANG_SECONDS),
            ('pad tool versions', pads.IO_VERSION_HANG_SECONDS),
            ('pad clamp', pads.CLAMP_HANG_SECONDS),
            ('pad SPICE', pad_spice.PAD_SPICE_HANG_SECONDS),
            ('pad Yosys', pad_verilog.PAD_YOSYS_HANG_SECONDS),
            ('pad geometry', views.PAD_GEOMETRY_HANG_SECONDS),
            ('platform KLayout version', platform.KLAYOUT_VERSION_HANG_SECONDS),
            ('platform DRC', physical.PLATFORM_DRC_HANG_SECONDS),
            ('path ngspice version', compare.PATH_VERSION_HANG_SECONDS),
            ('path Yosys', combinational.SAT_PROCESS_HANG_SECONDS),
            ('digital tools', digital_tools.TOOL_HANG_SECONDS),
            ('example DRC', examples.EXAMPLE_DRC_HANG_SECONDS),
            ('example LVS', examples.EXAMPLE_LVS_HANG_SECONDS),
            ('fill CLI LVS', fill.FILL_LVS_HANG_SECONDS),
            ('fill native LVS', fill.FILL_MUTATION_HANG_SECONDS),
            ('Netgen setup', netgen_cases.NETGEN_SETUP_HANG_SECONDS),
            ('Xschem netlist', xschem_cases.XSCHEM_HANG_SECONDS),
            ('post-layout deck', post_layout.POST_LAYOUT_HANG_SECONDS),
        ):
            with self.subTest(operation=operation):
                self.assertGreaterEqual(limit, 60)
        for operation, limit, measured in (
            ('path transient', compare.PATH_COMMAND_HANG_SECONDS, 61),
            ('candidate transient', measure.TRANSIENT_HANG_SECONDS, .7206),
            ('candidate layout', qualify.LAYOUT_HANG_SECONDS, 4.2672),
            ('example DRC', examples.EXAMPLE_DRC_HANG_SECONDS, 3.6585),
            ('example LVS', examples.EXAMPLE_LVS_HANG_SECONDS, 3.3626),
            ('fill CLI LVS', fill.FILL_LVS_HANG_SECONDS, 3.1615),
            ('fill native LVS', fill.FILL_MUTATION_HANG_SECONDS, 2.3933),
            ('logic-ring DRC', pads.IO_LAYOUT_HANG_SECONDS, 9.3089),
            ('schematic command', schematic.SCHEMATIC_HANG_SECONDS, 1.3126),
            ('routed DRC', routed.DEFAULT_CHECK_TIMEOUT_SECONDS, 116.7),
            ('tool version', check_tools.VERSION_HANG_SECONDS, .133),
        ):
            with self.subTest(operation=operation):
                self.assertGreaterEqual(limit, max(2, 3 * measured))

    def control(self, invoke, operation, limit, good, bad, *, prior=(), write_partial=(),
                other=None, failure=AssertionError, diagnostic=None,
                hang=check_tools.NativeHang, success=None):
        self.assertGreaterEqual(limit, 2)
        for mode, stub in [('hung', None), ('valid', good), ('damaged', bad)]:
            with self.subTest(operation=operation, mode=mode):
                self.marker.unlink(missing_ok=True)
                for output in prior:
                    output.write_text('prior output\n')
                seen = []

                def launch(command, label, timeout, **options):
                    if label != operation and other is not None:
                        return other(command, label, timeout, **options)
                    self.assertEqual(label, operation)
                    self.assertEqual(timeout, limit)
                    seen.append(command)
                    if mode == 'hung':
                        damage = ''.join(f'Path({str(path)!r}).write_text("incomplete")\n'
                                         for path in write_partial)
                        body = 'from pathlib import Path\n' + damage + DETACHED_SLEEPING_TREE
                        return self.launch([sys.executable, '-c', body, self.marker],
                                           label, 0.65, **options)
                    replacement = stub(command) if callable(stub) else stub
                    return self.launch(replacement, label, timeout, **options)

                with patch.object(check_tools, '_run_native', side_effect=launch):
                    if mode == 'hung':
                        with self.assertRaisesRegex(hang, operation + r'.*hung'):
                            invoke()
                        assert_detached_tree_reaped(self, self.marker)
                        for output in prior:
                            self.assertEqual(output.read_text(), 'prior output\n')
                    elif mode == 'damaged':
                        with self.assertRaises(failure) as error:
                            invoke()
                        if diagnostic:
                            self.assertIn(diagnostic, str(error.exception))
                    elif success:
                        with self.assertRaises(success):
                            invoke()
                    else:
                        invoke()
                self.assertTrue(seen, 'The production command never reached the launcher')

    def test_fill_lvs_pair_and_cut(self):
        for label, invoke in (
            ('row fill LVS', lambda: fill.lvs_match(self.work/'row.gds', self.work/'row.lvsdb',
                                                  self.work/'row.cdl', 'ROW')),
            ('contact baseline fill LVS', lambda: fill.verify_cut_lvs(
                self.work/'row.gds', self.work/'reference.json', 'contact', 'baseline')),
        ):
            report = self.work/('row.lvsdb' if label.startswith('row') else 'contact-baseline.lvsdb')
            write = [(report, LVS_REPORT)]
            self.control(invoke, label, fill.FILL_LVS_HANG_SECONDS,
                         completed('LVS: match', files=write), completed('LVS: mismatch', files=write),
                         prior=(report,), write_partial=(report,))
            for content, code, diagnostic in (
                (None, 0, 'missing or unreadable LVS report'),
                (LVS_REPORT[:-3], 0, 'missing or unreadable LVS report'),
                (LVS_NO_MATCH_REPORT, 0, 'contains a circuit that did not match'),
                (LVS_REPORT, 1, 'LVS failed'),
            ):
                with self.subTest(label=label, diagnostic=diagnostic, code=code):
                    original = LVS_REPORT.replace('\n', '\r\n').encode()
                    report.write_bytes(original)
                    files = () if content is None else [(report, content)]

                    def launch(command, operation, timeout, **options):
                        stub = completed('LVS: match', stderr='tool diagnostic', code=code, files=files)
                        return self.launch(stub, operation, timeout, **options)

                    with (patch.object(check_tools, '_run_native', side_effect=launch),
                          self.assertRaisesRegex(AssertionError, diagnostic) as error):
                        invoke()
                    self.assertEqual(report.read_bytes(), original)
                    log = 'row.log' if label.startswith('row') else 'contact-baseline-lvs.log'
                    self.assertEqual((self.work/log).read_text(), 'LVS: match\ntool diagnostic')
                    rejected = report.with_name(report.name + '.rejected')
                    if content is None:
                        self.assertFalse(rejected.exists())
                    else:
                        self.assertEqual(rejected.read_text(), content)
                        self.assertIn(f'Rejected output kept at {rejected}', error.exception.__notes__)

    def test_fill_cut_refusal_must_leave_no_report(self):
        report = self.work/'contact-mutated.lvsdb'
        refusal = 'Error: Fill touches drawn metal'

        def invoke():
            fill.verify_cut_lvs(self.work/'touch.gds', self.work/'reference.json', 'contact', 'mutated')
            self.assertFalse(report.exists())

        self.control(invoke, 'contact mutated fill LVS', fill.FILL_LVS_HANG_SECONDS,
                     completed(stderr=refusal, code=2),
                     completed(stderr=refusal, code=2, files=[(report, LVS_REPORT)]),
                     prior=(report,), write_partial=(report,))
        self.assertEqual(report.read_text(), 'prior output\n')

    def test_fill_mutation_uses_both_launchers_and_checks_exact_refusal(self):
        def invoke():
            fill.verify_mutation(self.work/'touch.gds', self.work/'run.rb',
                                 self.work/'ref.native', self.work/'ref.json', 'edge')
            self.assertFalse((self.work/'edge-native.lvsdb').exists())
            self.assertFalse((self.work/'edge.lvsdb').exists())

        native = 'edge fill mutation KLayout LVS'
        cli = 'edge fill mutation CLI LVS'
        good = {
            native: completed(stderr='FILL_TOUCH_metal1', code=1),
            cli: completed(stderr='Error: Fill touches drawn metal\n', code=2),
        }
        limits = {native: fill.FILL_MUTATION_HANG_SECONDS, cli: fill.FILL_LVS_HANG_SECONDS}

        def other(command, operation, timeout, **options):
            self.assertEqual(timeout, limits[operation])
            return self.launch(good[operation], operation, 4, **options)

        for operation, name, log in ((native, 'edge-native.lvsdb', 'edge-lvs.log'),
                                     (cli, 'edge.lvsdb', 'edge-cli-lvs.log')):
            report = self.work/name
            self.control(invoke, operation, limits[operation], good[operation],
                         completed(stderr='Unrelated error', code=1, files=[(report, LVS_REPORT)]), other=other,
                         prior=(report,), write_partial=(report,))
            self.assertEqual((self.work/log).read_text(), '\nUnrelated error')
            self.assertEqual(report.read_bytes(), b'prior output\n')
            self.assertEqual(report.with_name(report.name + '.rejected').read_text(), LVS_REPORT)

    def test_cell_layout_requires_lvs_result(self):
        report = self.work/'inv.lvsdb'
        job = 'lvs', 'inv', 'INV_X1', self.work/'inv.gds', self.work/'inv.cdl', False
        self.control(lambda: cells.execute_layout(job, self.work, None, None), 'inv cell LVS',
                     cells.CELL_LAYOUT_HANG_SECONDS,
                     completed('LVS: match', files=[(report, 'result')]),
                     completed('LVS: unknown', files=[(report, 'result')]),
                     prior=(report, self.work/'inv-lvs.log'), write_partial=(report,),
                     diagnostic='missing LVS result')

    def test_layout_exit_diagnostic_names_rejected_report(self):
        layout, netlist = self.work/'inv.gds', self.work/'inv.cdl'
        original = b'prior\x00report\n'

        def launch(command, operation, timeout, **options):
            report = command[command.index('--report') + 1]
            stub = completed(stderr='layout tool diagnostic\n', code=1, files=[(report, 'rejected report\n')])
            return self.launch(stub, operation, timeout, **options)

        with (patch.object(check_tools, '_run_native', side_effect=launch),
              patch.object(examples, 'write_gds', side_effect=lambda data, path: path.write_text('gds'))):
            for kind, suffix in (('drc', '.lyrdb'), ('lvs', '.lvsdb')):
                job = (kind, 'cell', 'INV_X1', layout, netlist, False)
                pad = pads.Case('pad', layout, netlist=netlist if kind == 'lvs' else None, top='IO_ANA')
                for label, log, invoke, diagnostic in (
                    ('cell', f'cell-{kind}.log', lambda: cells.execute_layout(job, self.work, None, None),
                     f'cell: unexpected {kind} exit'),
                    ('pad', f'pad-{kind}.log', lambda: pads.execute(self.work, pad, None, None),
                     f'pad: unexpected {kind} exit 1'),
                    ('example', 'example.log',
                     (lambda: examples.drc(self.work, None, object(), 'example', public=True))
                     if kind == 'drc' else
                     (lambda: examples.lvs(self.work, layout, netlist, 'inv', 'example')),
                     f'{kind.upper()} outcome differs: example'),
                ):
                    with self.subTest(kind=kind, caller=label):
                        report = self.work/(label + suffix)
                        rejected = self.work/(report.name + '.rejected')
                        report.write_bytes(original)
                        with self.assertRaisesRegex(AssertionError, diagnostic) as error:
                            invoke()
                        self.assertIn(f'Rejected output kept at {rejected.relative_to(ROOT)}',
                                      error_summary(str(error.exception)))
                        self.assertEqual(report.read_bytes(), original)
                        self.assertEqual(rejected.read_text(), 'rejected report\n')
                        self.assertEqual((self.work/log).read_text(), '\nlayout tool diagnostic\n')

    def test_cell_openroad_probe(self):
        pins = {row['name']: row for row in load_lock()}
        version = pins['openroad']['components']['openroad']['version']
        with (patch.object(cells.importlib.metadata, 'version', return_value=pins['klayout']['version']),
              patch.object(cells, 'check_verilog', side_effect=AcceptedVersion)):
            self.control(lambda: cells.run(self.work), 'OpenROAD version probe',
                         cells.OPENROAD_VERSION_HANG_SECONDS, completed(version), completed('wrong version'),
                         failure=ValueError, diagnostic='Tool version mismatch', success=AcceptedVersion)

    def test_cell_junction_ac(self):
        cell = SimpleNamespace(name='INV')
        library = (ROOT/'models/lib/zpdk45.lib').read_text().split('.lib tt\n')[1].split('.endl tt')[0]
        data = self.work/'ac.dat'
        self.control(lambda: junction.sample(cell, 'M1 d g s b nfet_core', library, self.work, ('d',)),
                     'INV junction probe', junction.JUNCTION_HANG_SECONDS,
                     completed(files=[(data, 'header\n1000000 2e-8 1e-8 2e-8 1e-8\n')]),
                     completed(files=[(data, 'header\n1000000 2e-8\n')]),
                     prior=(data,), write_partial=(data,), diagnostic='Incomplete junction AC output')

    def test_cell_yosys_truth(self):
        log = "TRUTH INV_X1\n \\A | \\Y\n 1'0 | 1'1\n 1'1 | 1'0\n"
        self.control(lambda: cell_verilog.check_liberty_truth(self.work, self.work/'cell.lib', ('INV_X1',)),
                     'Yosys liberty', cell_verilog.YOSYS_HANG_SECONDS,
                     completed(log), completed(log.replace("1'0 | 1'1", "1'0 | 1'0")),
                     prior=(self.work/'liberty.log',), diagnostic='functional truth table differs')

    def test_candidate_layout_logic_and_transient(self):
        report = self.work/'candidate.lvsdb'
        self.control(lambda: qualify.lvs(self.work/'candidate.gds', self.work, self.work/'candidate.cdl'),
                     'candidate candidate LVS', qualify.LAYOUT_HANG_SECONDS,
                     completed('LVS: match', files=[(report, 'result')]),
                     completed('LVS: unknown', files=[(report, 'result')]),
                     prior=(report,), write_partial=(report,), diagnostic='missing LVS: match')
        levels = self.work/'levels.dat'
        self.control(lambda: qualify.simulate('INV_X8', self.work, self.work),
                     'INV_X8 candidate logic', qualify.LOGIC_HANG_SECONDS,
                     completed(files=[(levels, 'index v(y0) v(y1)\n0 1 0\n')]),
                     completed(files=[(levels, 'index v(y0) v(y1)\n0 0 1\n')]),
                     prior=(levels,), write_partial=(levels,), diagnostic='Incorrect output voltage')
        data = self.work/'samples.dat'
        self.control(lambda: measure.transient('INV_X8', '', ('A', 'Y', 'VDD', 'VSS'),
                     {'A': (0, ())}, 2, 'tt', 1, ('v(y)',), self.work),
                     'INV_X8 transient delay', measure.TRANSIENT_HANG_SECONDS,
                     completed(files=[(data, 'time v(y)\n0 0\n2e-12 1\n')]),
                     completed(files=[(data, 'time bad\n0 0\n2e-12 1\n')]),
                     prior=(data,), write_partial=(data,))

    def test_candidate_layout_reports_exit_before_missing_report(self):
        def launch(command, operation, timeout, **options):
            stub = completed(stderr='layout tool diagnostic', code=1)
            return self.launch(stub, operation, timeout, **options)

        with (patch.object(check_tools, '_run_native', side_effect=launch),
              self.assertRaisesRegex(AssertionError, 'unexpected drc exit 1')):
            qualify.layout_report('drc', self.work/'candidate.gds', self.work)
        self.assertEqual((self.work/'candidate-drc.log').read_text(), 'layout tool diagnostic')

    def test_candidate_transient_validation_restores_prior_waveform(self):
        wave = self.work/'samples.dat'
        rejected = self.work/'samples.dat.rejected'
        original = b'time v(y)\r\n0 0\r\n2e-12 1\r\n'
        wave.write_bytes(original)

        def transient(content):
            def launch(command, operation, timeout, **options):
                return self.launch(completed(files=[(wave, content)]), operation, timeout, **options)

            with patch.object(check_tools, '_run_native', side_effect=launch):
                return measure.transient('INV_X8', '', ('A', 'Y', 'VDD', 'VSS'),
                                         {'A': (0, ())}, 2, 'tt', 1, ('v(y)',), self.work)

        for damaged, error_type, diagnostic in (
            ('time bad\n0 0\n2e-12 1\n', AssertionError, 'waveform header'),
            ('time v(y)\n0 0\n2e-12\n', ValueError, 'shorter'),
        ):
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(error_type, diagnostic) as error:
                    transient(damaged)
                self.assertEqual(wave.read_bytes(), original)
                self.assertEqual(rejected.read_text(), damaged)
                self.assertIn(f'Rejected output kept at {rejected}', error.exception.__notes__)

        valid = 'time v(y)\n0 0\n2e-12 0.5\n'
        self.assertEqual(transient(valid), {'time': (0, 2), 'v(y)': (0, 0.5)})
        self.assertEqual(wave.read_text(), valid)
        self.assertFalse(rejected.exists())

    def test_cell_pin_access(self):
        report = self.work/'route.drc'
        self.control(lambda: routing.route('INV_X1', self.work), 'INV_X1 pin access',
                     routing.PIN_ACCESS_HANG_SECONDS,
                     completed('CELL_ROUTE_OK\n', files=[(report, ''), (self.work/'route.guide', ''),
                                                        (self.work/'routed.def', '')]),
                     completed('CELL_ROUTE_OK\n', files=[(report, 'bad wire'), (self.work/'route.guide', ''),
                                                        (self.work/'routed.def', '')]),
                     prior=(report, self.work/'openroad.log'), write_partial=(report,),
                     diagnostic='Nonempty detailed-route report')

    def test_example_and_platform_drc(self):
        deck = self.work/'libs.tech/klayout/drc/zpdk45.drc'
        good = drc_fixture(deck)
        for operation, invoke, timeout in (
            ('layout example DRC', lambda: examples.drc(self.work, deck, object(), 'layout', public=True),
             examples.EXAMPLE_DRC_HANG_SECONDS),
            ('layout', lambda: physical.drc(self.work/'layout.gds', self.work/'layout.lyrdb', self.work),
             physical.PLATFORM_DRC_HANG_SECONDS),
        ):
            report = self.work/'layout.lyrdb'
            with patch.object(examples, 'write_gds', side_effect=lambda data, path: path.write_text('gds')):
                self.control(invoke, operation, timeout, completed(files=[(report, good)]),
                             completed(files=[(report, good.replace('<category>', '<wrong>', 1)
                                                      .replace('</category>', '</wrong>', 1))]),
                             prior=(report, self.work/'layout.log'), write_partial=(report,),
                             failure=CLIError)

    def test_example_lvs_uses_completed_verdict(self):
        report = self.work/'inv-lvs.lvsdb'
        self.control(lambda: examples.lvs(self.work, self.work/'inv.gds', self.work/'ref.cdl', 'inv', 'inv-lvs'),
                     'inv-lvs example LVS', examples.EXAMPLE_LVS_HANG_SECONDS,
                     completed('LVS: match (connectivity and drawn device parameters)\n', files=[(report, 'result')]),
                     completed('LVS: mismatch (connectivity and drawn device parameters)\n', files=[(report, 'result')]),
                     prior=(report,), write_partial=(report,), diagnostic='LVS outcome differs')

    def test_io_lvs_and_lef(self):
        report = self.work/'pad.lvsdb'
        case = pads.Case('pad', self.work/'pad.gds', netlist=self.work/'pad.cdl', top='IO_ANA')
        match = 'LVS: match (connectivity and drawn device parameters)\n'
        self.control(lambda: pads.execute(self.work, case, None, None), 'pad IO LVS',
                     pads.IO_LAYOUT_HANG_SECONDS, completed(match, files=[(report, 'result')]),
                     completed(match.replace('match', 'unknown'), files=[(report, 'result')]),
                     prior=(report, self.work/'pad-lvs.log'), write_partial=(report,),
                     diagnostic='missing LVS result')
        self.control(lambda: views.openroad_geometry(self.work/'pad.lef', self.work, self.work/'tech.lef'),
                     'pad-road', views.PAD_GEOMETRY_HANG_SECONDS, completed('IO_LEF_COMPLETE\nDBU 1000.0'),
                     completed('IO_LEF_INCOMPLETE\nDBU 1000.0'), prior=(self.work/'pad-road.log',),
                     diagnostic='OpenROAD LEF read did not finish')

    def test_io_clamp_and_spice_readers(self):
        self.control(lambda: pads.clamp_voltage(self.work, self.work, self.work), 'clamp',
                     pads.CLAMP_HANG_SECONDS, completed(CLAMP_LOG),
                     completed(CLAMP_LOG.replace('v(ana)', 'v(other)')), prior=(self.work/'clamp.log',),
                     diagnostic='Wrong clamp table vectors')
        bench = pad_spice.Spice(self.work, self.work, 'tt', '')
        data = self.work/'small.dat'
        self.control(lambda: bench.run('small', '', 'op', ('v(a)',)), 'small',
                     pad_spice.PAD_SPICE_HANG_SECONDS, completed(files=[(data, 'scale v(a)\n0 .5\n')]),
                     completed(files=[(data, 'scale v(other)\n0 .5\n')]),
                     prior=(data, self.work/'small.log'), write_partial=(data,))

    def test_io_verilog_compares_rising_samples(self):
        library = installed_pads.install(self.work/'installed')
        names = ('input_y', 'output_pad', 'bidir_pad', 'bidir_y')
        expected = [(str(i >> 1 & 1), str(i & 1), str((i if i >= 4 else i >> 1) & 1))
                    for i in range(8)]

        def vcd(path, signals, rows):
            definition = ('$scope module bench $end\n' +
                          ''.join(f'$var wire 1 {i} {name} $end\n'
                                  for i, name in enumerate(('clk', *signals))) +
                          '$upscope $end\n$enddefinitions $end\n')
            changes = ''.join(f'#{2*i}\n00\n#{2*i+1}\n10\n' +
                              ''.join(f'{value}{j}\n' for j, value in enumerate(row, 1))
                              for i, row in enumerate(rows))
            return completed(files=[(path, definition + changes)])

        shared = self.work/'shared-pad.vcd'
        normal = [(*row, row[-1]) for row in expected]
        damaged = [(*row, str(1-int(row[-1]))) for row in expected]
        others = {
            'floating-pad': vcd(self.work/'floating-pad.vcd', ('pad', 'y'), [('z', 'z'), ('1', '1')]*4),
            'readback-control': vcd(self.work/'readback-control.vcd', names, damaged),
        }

        def other(command, operation, timeout, **options):
            self.assertEqual(timeout, pad_verilog.PAD_YOSYS_HANG_SECONDS)
            return self.launch(others[operation], operation, 4, **options)

        self.control(lambda: pad_verilog.check_verilog(self.work, library), 'shared-pad',
                     pad_verilog.PAD_YOSYS_HANG_SECONDS, vcd(shared, names, normal),
                     vcd(shared, names, damaged), other=other,
                     prior=(shared,), write_partial=(shared,), diagnostic='readback or drive mismatch')

    def test_io_probes_validate_versions(self):
        pins = {pin['name']: pin for pin in load_lock()}
        expected = {
            'openroad-version': pins['openroad']['components']['openroad']['version'],
            'ngspice-version': 'ngspice-'+pins['ngspice']['version'],
            'yosys-version': 'Yosys '+pins['openroad']['components']['yosys']['version'],
        }

        def other(command, operation, timeout, **options):
            self.assertEqual(timeout, pads.IO_VERSION_HANG_SECONDS)
            return self.launch(completed(expected[operation]), operation, 4, **options)

        with (patch.object(pads, 'version', return_value=pins['klayout']['version']),
              patch.object(pads, 'fixtures', side_effect=AcceptedVersion)):
            for operation, banner in expected.items():
                bad = (banner.split()[0]+' 0.0.0' if operation == 'yosys-version'
                       else 'ngspice-0.0' if operation == 'ngspice-version' else '0.0.0')
                self.control(lambda: pads.run(self.work), operation, pads.IO_VERSION_HANG_SECONDS,
                             completed(banner), completed(bad), other=other, failure=ValueError,
                             diagnostic='Tool version mismatch', success=AcceptedVersion,
                             prior=(self.work/(operation+'.log'),))

    def test_platform_klayout_version_probe(self):
        pin = next(row for row in load_lock() if row['name'] == 'klayout')
        rc = self.work/'build/pdk/libs.tech/openroad/rc.tcl'
        rc.parent.mkdir(parents=True)
        rc.touch()
        bootstrap = SimpleNamespace(check_digital=lambda *_: True, digital_pins=lambda _: {})
        with (patch.object(platform, 'ROOT', self.work),
              patch.object(platform, 'read'),
              patch.object(platform.os, 'access', return_value=True),
              patch.object(platform.importlib.metadata, 'version', return_value=pin['version']),
              patch.object(platform, 'run_fixture', side_effect=AcceptedVersion),
              patch.object(platform.sys, 'path', [str(ROOT/'env'), *sys.path]),
              patch.dict(sys.modules, {'check_tools': bootstrap})):
            self.control(lambda: platform.run(self.work), 'klayout-version',
                         platform.KLAYOUT_VERSION_HANG_SECONDS,
                         completed('KLayout '+pin['version']), completed('KLayout 0.0.0'),
                         diagnostic='KLayout application identity mismatch', success=AcceptedVersion,
                         prior=(self.work/'klayout-version.log',))

    def test_routed_commands_hold_the_log_until_completion(self):
        timing_ok = ROUTED_HOLD_FAILURE.replace('-0.027056145', '0.03').replace('-0.12923792', '0.0')
        deck = 'tap.output("PRJ.WELL.TAP.1")\ntap.output("PRJ.WELL.TAP.2")'
        markers = {'PRJ.WELL.TAP.1': 0, 'PRJ.WELL.TAP.2': 0}
        netgen = ('Subcircuit summary:\nCircuit 1: INV |Circuit 2: INV\n'
                  'Number of devices: 1 |Number of devices: 1\n'
                  'Netlists match uniquely.\nCell pin lists are equivalent.\n'
                  'Device classes INV and INV are equivalent.\nFinal result: Circuits match uniquely.\n.\n')
        cases = (
            ('flow', routed.FLOW_CHECK_TIMEOUT_SECONDS, timing_ok, ROUTED_HOLD_FAILURE,
             lambda log: routed.require_timing(routed.timing(log), 'tt'), AssertionError, 'hold slack'),
            ('drc', routed.DEFAULT_CHECK_TIMEOUT_SECONDS, json.dumps(markers),
             json.dumps({**markers, 'PRJ.WELL.TAP.1': 1}),
             lambda log: routed.require_clean_drc(json.loads(log), deck, set()),
             AssertionError, 'Non-density DRC markers'),
            ('lvs', routed.DEFAULT_CHECK_TIMEOUT_SECONDS, netgen, netgen.replace('devices: 1\n', 'devices: 2\n'),
             lambda log: routed.read_netgen_report(log.encode(), 'INV'), ValueError, 'CONTRADICTORY_MATCH'),
        )
        for stage, limit, good, bad, validate, error, diagnostic in cases:
            def invoke():
                result = routed.command(['tool'], self.work, stage)
                self.assertEqual(result.returncode, 0)
                validate(result.stdout)

            self.control(invoke, 'Routed '+stage, limit, completed(good), completed(bad),
                         prior=(self.work/(stage+'.log'),), failure=error, diagnostic=diagnostic)

    def test_path_comparison_guard_and_live_ledger(self):
        native = compare.NativeCommands(self.work)
        log = self.work/'report.log'

        def invoke():
            native(['openroad'], self.work, log)
            compare.split_arc_reports(log.read_text(), 'ROW_', 1)

        self.control(invoke, 'Path comparison report', compare.PATH_COMMAND_HANG_SECONDS,
                     completed('ROW_0\nvalue'), completed('ROW_9\nvalue'), prior=(log,),
                     failure=ValueError, diagnostic='Expected arc report marker')
        rows = [json.loads(line) for line in native.ledger.read_text().splitlines()]
        self.assertEqual([row['exit_status'] for row in rows], ['timeout', 0, 0])
        self.assertTrue(all(row['wall_seconds'] > 0 for row in rows))

    def test_path_version_and_whole_flow_guards(self):
        version = 'Path comparison ngspice-version'
        flow = 'Path comparison counter4-flow'
        gold = {version: completed('ngspice-44.2'), flow: completed()}
        limits = {version: compare.PATH_VERSION_HANG_SECONDS, flow: compare.PATH_FLOW_HANG_SECONDS}

        def other(command, operation, timeout, **options):
            self.assertEqual(timeout, limits[operation])
            return self.launch(gold[operation], operation, 4, **options)

        for operation, bad in ((version, completed('ngspice-0.0')),
                               (flow, completed('corrupted route', code=1))):
            def invoke():
                with TemporaryDirectory(prefix='paths-', dir=self.work) as parent:
                    with redirect_stderr(io.StringIO()) as errors:
                        status = compare.main(['--out', str(Path(parent)/'work'), '--design', 'counter4'])
                    if status:
                        # The CLI turns the original named refusal into exit 2.
                        self.assertEqual(status, 2)
                        diagnostic = errors.getvalue().strip()
                        if 'hung' in diagnostic:
                            raise RuntimeError(diagnostic)
                        raise ValueError(diagnostic)

            with patch.object(compare, 'compare') as compare_path:
                self.control(invoke, operation, limits[operation], gold[operation], bad, other=other,
                             hang=RuntimeError,
                             failure=ValueError, diagnostic=('requires pinned' if operation == version
                                                             else 'Command exited 1'))
                compare_path.assert_called_once()

    def test_sat_solver_expiry_has_no_witness_and_does_not_become_unsat(self):
        self.assertGreaterEqual(combinational.SAT_SOLVER_HANG_SECONDS, 60)
        self.assertGreaterEqual(combinational.SAT_PROCESS_HANG_SECONDS, 120)
        native = compare.NativeCommands(self.work)
        alias = self.work/'alias'
        alias.symlink_to(self.work, target_is_directory=True)
        invoke = lambda: combinational.combinational_vector(alias, native, None, None)
        proof = self.work/'witness.json'

        def witness_with(signal):
            def stub(command):
                config = (self.work/'cone.ys').read_text()
                self.assertIn(f'-timeout {combinational.SAT_SOLVER_HANG_SECONDS}', config)
                destination = self.work/config.split('-dump_json ')[1].strip()
                data = json.dumps({'signal': [{'name': signal, 'wave': '14'}]})
                return completed('SAT solving finished - model found:', files=[(destination, data)])
            return stub

        with (patch.object(combinational, 'requirements', return_value=({}, ['side'])),
              patch.object(combinational, 'cone_source', return_value=('module cone; endmodule\n', [])),
              patch.object(combinational, 'find_block', return_value=('side', 'inst/A', 'inst/Y')),
              patch.object(combinational, 'logical_slice') as unsat):
            self.control(invoke, 'Path comparison cone', combinational.SAT_PROCESS_HANG_SECONDS,
                         witness_with('side_bits'), witness_with('wrong_name'),
                         prior=(proof, self.work/'cone.log'), failure=ValueError,
                         diagnostic='exactly one signal entry')
            proof.write_text('prior witness\n')

            def expired(command, operation, timeout, **options):
                self.assertEqual(timeout, combinational.SAT_PROCESS_HANG_SECONDS)
                self.assertGreater(timeout, combinational.SAT_SOLVER_HANG_SECONDS)
                self.assertIn(f'-timeout {combinational.SAT_SOLVER_HANG_SECONDS}',
                              (self.work/'cone.ys').read_text())
                return self.launch(completed('Interrupted SAT solver: TIMEOUT!'), operation, 4, **options)

            with (patch.object(check_tools, '_run_native', side_effect=expired),
                  self.assertRaisesRegex(check_tools.NativeHang, 'Yosys combinational SAT solver.*hung')):
                invoke()
            unsat.assert_not_called()
            self.assertEqual(proof.read_text(), 'prior witness\n')

            def no_model(command, operation, timeout, **options):
                return self.launch(completed('SAT solving finished - no model found'),
                                   operation, timeout, **options)

            unsat.return_value = {'side': 0}
            with patch.object(check_tools, '_run_native', side_effect=no_model):
                vector = invoke()
            unsat.assert_called_once()
            self.assertIn('unsatisfiable', vector.proof['combinational_cone'])
            self.assertEqual(vector.fixed, {'side': 0})

    def test_schematic_invocation_still_requires_pinned_versions(self):
        pins = {pin['name']: pin['version'] for pin in load_lock()}
        native = object.__new__(schematic.Native)
        native.work = self.work
        native.executables = dict(xschem='xschem', ngspice='ngspice')
        native.env = None
        variants = {'xschem xschem-version': f'XSCHEM V{pins["xschem"]}',
                    'ngspice ngspice-version': f'ngspice-{pins["ngspice"]}'}

        def other(command, operation, timeout, **options):
            self.assertEqual(timeout, schematic.SCHEMATIC_HANG_SECONDS)
            return self.launch(completed(variants[operation]), operation, 4, **options)

        for operation, banner in variants.items():
            self.control(native.preflight, operation, schematic.SCHEMATIC_HANG_SECONDS,
                         completed(banner), completed('wrong version'),
                         prior=(self.work/(operation.split()[-1]+'.log'),),
                         other=other, failure=schematic.Unavailable, diagnostic='version is required',
                         hang=schematic.Unavailable)

        with patch.object(schematic, 'guarded_run', return_value=SimpleNamespace(stdout='', stderr='')) as launch:
            native.invoke('ngspice', ['-b', 'nominal.cir'], self.work, 'bench')
        self.assertEqual(launch.call_args.kwargs['timeout'], schematic.SCHEMATIC_HANG_SECONDS)
        self.assertGreaterEqual(launch.call_args.kwargs['timeout'], 60)

    def test_openroad_pad_commands_forward_the_calibrated_guard(self):
        with (patch.object(pad_openroad, 'executable', return_value='openroad'),
              patch.object(pad_openroad, 'command',
                           return_value=SimpleNamespace(stdout='IO_PAD_COMPLETE\n', stderr='')) as command,
              patch.object(pad_openroad, 'check_version', side_effect=AcceptedVersion)):
            pad_openroad.run_tcl(self.work, 'pad', '')
            with self.assertRaises(AcceptedVersion):
                pad_openroad.run(self.work)
        self.assertEqual(command.call_count, 2)
        for call in command.call_args_list:
            self.assertEqual(call.kwargs['timeout'], pad_openroad.OPENROAD_HANG_SECONDS)
            self.assertGreaterEqual(call.kwargs['timeout'], 60)

    def test_netgen_setup_guard_preserves_control_verdicts(self):
        cases = lvs.mos_specification(lvs.load_tech())['devices']
        models = ''.join(f'MODEL_CHECK {i} {name} {"nmos" if item["well"] == "pwell" else "pmos"}\n'
                         for i in (1, 2) for name, item in cases.items())
        cutoffs = ' W circuit1: width cutoff=0%)\n'*len(cases)+'Property errors were found.\n'
        report = self.work/'generated.report'
        stubs = {'Netgen setup wrong_files': completed('No such cell or bad file number'),
                 'Netgen setup integer_tolerances': completed(models,
                         files=[(self.work/'integer_tolerances.report', cutoffs.replace('0%', '1%'))])}

        def other(command, operation, timeout, **options):
            self.assertEqual(timeout, netgen_cases.NETGEN_SETUP_HANG_SECONDS)
            return self.launch(stubs[operation], operation, 4, **options)

        self.control(lambda: netgen_cases.setup_controls(self.work), 'Netgen setup generated',
                     netgen_cases.NETGEN_SETUP_HANG_SECONDS,
                     completed(models, files=[(report, cutoffs)]),
                     completed(models, files=[(report, cutoffs.replace('0%', '1%'))]),
                     prior=(report,), write_partial=(report,), other=other,
                     diagnostic='Netgen setup zero width cutoff: generated')

    def test_xschem_netlist_guard_still_checks_the_selectors(self):
        case = xschem_cases.baselines()[0]
        pin = next(row for row in load_lock() if row['name'] == 'xschem')
        name = case['name']
        netlist = self.work/(name+'.spice')
        text = (f'.subckt {name} D G S B\n.lib one tt\n.lib two typ\n'
                "XNF D G S B nfet_core_x w='1000*1'\nXPF D G S B pfet_core_x\n.ends\n")

        def other(command, operation, timeout, **options):
            self.assertEqual(operation, 'Xschem version.log')
            self.assertEqual(timeout, xschem_cases.XSCHEM_HANG_SECONDS)
            return self.launch(completed('XSCHEM V'+pin['version']), operation, 4, **options)

        with patch.object(xschem_cases, 'schematic_text', return_value=''):
            self.control(lambda: xschem_cases.command_cases(self.work), 'Xschem xschem.log',
                         xschem_cases.XSCHEM_HANG_SECONDS, completed(files=[(netlist, text)]),
                         completed(files=[(netlist, text.replace('.lib two typ\n', ''))]),
                         prior=(netlist, self.work/'xschem.log'), write_partial=(netlist,), other=other,
                         diagnostic='Selectors must be inside')

    def test_post_layout_duration_leaves_waveform_validation_in_place(self):
        def invoke():
            with TemporaryDirectory(prefix='post-layout-', dir=self.work) as work:
                folder = Path(work)
                for suffix in ('.spice', '.area-only.spice'):
                    (folder/('inv'+suffix)).write_text('* inverter\n')
                return post_layout.run(folder)

        def wave(command, good=True):
            if good:
                lines = ['v-sweep input_v output_v']
                lines += [f'{i*.005} {i*.005} {1-i*.005}' for i in range(201)]
                text = '\n'.join(lines)
            else:
                text = 'incorrect waveform'
            # The stub writes relative to the simulator's real working directory.
            return completed(files=[(Path('wave.dat'), text)])

        def other(command, operation, timeout, **options):
            self.assertEqual(timeout, post_layout.POST_LAYOUT_HANG_SECONDS)
            self.assertEqual(operation, 'inv_dc post-layout with_edges')
            return self.launch(wave(command), operation, 4, **options)

        with patch.object(post_layout.benches, 'BENCHES', ['inv_dc']):
            self.control(invoke, 'inv_dc post-layout area_only', post_layout.POST_LAYOUT_HANG_SECONDS,
                         wave, lambda argv: wave(argv, False), other=other, failure=ValueError,
                         diagnostic='Post-layout bench could not be measured')
