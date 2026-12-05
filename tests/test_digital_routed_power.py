# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Validate the routed power input contract and fail-closed scoring without EDA tools."""

from contextlib import redirect_stderr
from dataclasses import replace
from decimal import Decimal
import fcntl
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks import run_all
from checks.digital.routed_power import activity, check, inputs, native
from checks.digital.sram_ctrl import power, score, sta


def raw_counter_vcd():
    header = ('$timescale 1ps $end\n$scope module counter4 $end\n'
              '$var wire 1 c clk $end\n$var wire 4 b q [3:0] $end\n'
              '$var wire 1 a branch $end\n$upscope $end\n$enddefinitions $end\n')
    samples = ['#0\nbx c\nb0 b\nbx a']
    for edge in range(65):
        level = edge % 2
        value = ((edge + 1) // 2) % 16
        samples.append(f'#{1000 + edge * 1000}\nb{level} c\nb{value:04b} b\nb{level} a')
    return header + '\n'.join(samples) + '\n#66000\nb1 c\n'


class RoutedPowerTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(temporary)
        self.nets = {'clk': ['clk', 'branch'], **{f'q[{bit}]': [f'q[{bit}]'] for bit in range(4)}}

    def test_window_is_complete_and_all_pin_activity_is_checked(self):
        path = self.directory / 'counter.vcd'
        raw = raw_counter_vcd()
        text = activity.window_vcd(raw)
        path.write_text(text)
        source, window, traces = activity.validate(path, self.nets)
        self.assertEqual(source.sha, score.digest(text.encode()))
        self.assertEqual(window.seconds, Decimal('64e-9'))
        self.assertEqual(traces['clk'].summary(), dict(rises=32, falls=32, initial=0, final=0))
        self.assertEqual([len(traces[f'q[{bit}]'].changes) - 1 for bit in range(4)], [32, 16, 8, 4])

        path.write_text(text.replace('\n1a\n', '\n0a\n', 1))
        with self.assertRaisesRegex(sta.Rejected, 'histories differ on clk'):
            activity.validate(path, self.nets)
        path.write_text(text.replace('b0001 b', 'b1001 b', 1))
        with self.assertRaisesRegex(sta.Rejected, r'does not count correctly on q\[3\]'):
            activity.validate(path, self.nets)
        initial, _ = text.split('\n#1000\n', 1)
        path.write_text(initial + '\n#64000\n')
        with self.assertRaisesRegex(sta.Rejected, 'Zero-toggle VCD clock window'):
            activity.validate(path, self.nets)

    def test_missing_or_empty_trace_is_refused(self):
        path = self.directory / 'activity.vcd'
        for missing in (None, path):
            with self.assertRaisesRegex(sta.Rejected, 'Missing or empty VCD activity file'):
                activity.validate(missing, self.nets)
        path.touch()
        with self.assertRaisesRegex(sta.Rejected, 'Missing or empty VCD activity file'):
            activity.validate(path, self.nets)

    def test_manifest_requires_original_record_and_all_matching_views(self):
        pdk = self.directory / 'installed'
        timing = pdk / inputs.LIBERTY_PATH
        timing.mkdir(parents=True)
        candidate = self.directory / 'candidate'
        candidate.mkdir()
        record = candidate / 'power-record.json'
        names = [f'CELL_{index}' for index in range(53)]
        timing_record = dict(cell_set=dict(cells=names), files={})
        power_record = dict(schema=1, scope='production', cells=names, files={}, pieces={})
        files = {}
        for corner in inputs.CELL_WIRE:
            for view in inputs.VIEWS:
                name = files[corner, view] = f'{corner}-{view}.lib'
                parent = f'library ({corner}_{view}) {{ cell (CELL_0) {{ area : 1; }} }}'.encode()
                child = parent.replace(b'area : 1;', b'area : 1; cell_leakage_power : 2;')
                (timing / name).write_bytes(parent)
                (candidate / name).write_bytes(child)
                timing_record['files'][name] = dict(sha256=score.digest(parent))
                power_record['files'][name] = dict(timing_sha256=score.digest(parent),
                                                   candidate_sha256=score.digest(child))
        (timing / 'record.json').write_bytes(score.canonical(timing_record))
        power_record['timing_record_sha256'] = inputs.file(timing / 'record.json').sha
        record.write_bytes(score.canonical(power_record))
        pin = inputs.file(record).sha
        with patch.object(inputs, 'read', return_value=SimpleNamespace(record=timing_record, files=files)):
            self.assertEqual(inputs.load_candidates(pdk, candidate, power_record_sha256=pin)[2].keys(),
                             files.keys())
            swapped = (candidate / 'ff-max.lib').read_bytes()
            (candidate / 'ss-max.lib').write_bytes(swapped)
            with self.assertRaisesRegex(sta.Rejected, 'Candidate Liberty digest differs: ss-max.lib'):
                inputs.load_candidates(pdk, candidate, power_record_sha256=pin)
            power_record['files']['ss-max.lib']['candidate_sha256'] = score.digest(swapped)
            record.write_bytes(score.canonical(power_record))
            with self.assertRaisesRegex(sta.Rejected, 'power-record.json digest differs'):
                inputs.load_candidates(pdk, candidate, power_record_sha256=pin)
            power_record['timing_record_sha256'] = '0' * 64
            record.write_bytes(score.canonical(power_record))
            with self.assertRaisesRegex(sta.Rejected, 'timing_record_sha256 differs'):
                inputs.load_candidates(pdk, candidate, power_record_sha256=inputs.file(record).sha)

    def test_pinned_record_still_requires_strict_utf8_json(self):
        record = self.directory / 'power-record.json'
        for malformed, diagnostic in (
                (b'\xff', 'utf-8'),
                ('{"schema": 1}'.encode('utf-16'), 'utf-8'),
                (b'{"schema": NaN}', 'Malformed JSON number NaN'),
                (b'{"schema": 1, "schema": 1}', 'Duplicate JSON field schema')):
            with self.subTest(diagnostic=diagnostic):
                record.write_bytes(malformed)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    inputs.load_candidates(self.directory / 'unused', self.directory,
                                           power_record_sha256=score.digest(malformed))

    def test_missing_spef_and_stale_def_fail_before_parsing_or_scoring(self):
        source = score.File('routed.spef', b'intentionally invalid SPEF')
        hashes = {'routed.def': 'new'}
        with self.assertRaisesRegex(sta.Rejected, 'Missing routed SPEF file'):
            inputs.read_routed(self.directory, hashes, 'flow', 'typ')
        with self.assertRaisesRegex(sta.Rejected, 'Stale routed DEF digest'):
            inputs.validate_extraction(source, {'route_inputs': {'routed.def': 'old'}}, hashes, 'flow', 'typ')
        with self.assertRaisesRegex(sta.Rejected, 'Missing routed SPEF file'):
            native.case_for((), None, None, None, None, None, None, ())

    def test_changed_staged_inputs_are_refused_before_opensta(self):
        files = tuple(score.File(name, name.encode()) for name in ('routed.spef', 'activity.vcd', 'power.lib'))
        case = score.Case(('tt', 'typ', 'power', 'min'), files, 'puts {@@ complete}', {}, {}, files[0], {})
        (self.directory / 'inputs').mkdir()
        with patch.object(score.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as launch:
            score.run_native(case, {}, 'sta', self.directory, 'first', self.directory)
            for file in files:
                with self.subTest(file=file.path):
                    staged = self.directory / file.staged
                    staged.write_bytes(file.raw + b'\n')
                    with self.assertRaises(sta.Rejected) as caught:
                        score.run_native(case, {}, 'sta', self.directory, 'second', self.directory)
                    self.assertEqual(caught.exception.category, 'provenance')
                    self.assertEqual(str(caught.exception), f'Staged input digest differs: {file.path}')
                    staged.write_bytes(file.raw)
            launch.assert_called_once()

    def test_unannotated_clock_and_unannotated_vcd_have_separate_diagnostics(self):
        wires = SimpleNamespace(pins={'clk': ['buffer/A', 'clk']}, drivers={'clk': 'clk'})
        blocks = {'annotation': 'Found 1 unannotated drivers.\n clk\nFound 0 partially unannotated drivers.\n'}
        with self.assertRaisesRegex(sta.Rejected, 'Unannotated clock net clk'):
            native.annotation(blocks, wires)
        blocks.update(annotation='Found 0 unannotated drivers.\nFound 0 partially unannotated drivers.\n',
                      activity='Annotated 1 pin activities.\nvcd 1\nunannotated 1\n'
                               'Annotated pins:\n  vcd clk\nUnannotated pins:\n  buffer/A\n')
        blocks['net/0'] = 'clk\t1\t0\nbuffer/A\t0\t1\n'
        with self.assertRaisesRegex(sta.Rejected, 'OpenSTA VCD annotation differs'):
            native.annotation(blocks, wires)

    def test_switching_requires_vcd_edges_to_contribute(self):
        wires = SimpleNamespace(drivers={'data': 'gate/Y'})
        loads = {'data': {'total_pf': [Decimal('0.0019'), Decimal('0.0021')]}}
        voltage = Decimal('1.0')
        window = SimpleNamespace(seconds=Decimal('1e-9'))
        traces = {'data': power.Trace(((0, 0), (100, 1), (900, 0)))}
        instances = {'gate': {'switching': power.Printed.read('2.00000e-06')}}
        result = native.switching_power(wires, loads, instances, voltage, window, traces)
        self.assertEqual(result['gate'], [Decimal('1.9e-6'), Decimal('2.1e-6')])
        instances['gate']['switching'] = power.Printed.read('0.00000e+00')
        with self.assertRaisesRegex(sta.Rejected, 'gate VCD switching'):
            native.switching_power(wires, loads, instances, voltage, window, traces)

    def test_ground_and_unique_mutual_must_increase_in_all_wire_corners(self):
        def wire(value):
            return inputs.Wires(None, None, {'a': ['input', 'gate/A']}, {'a': 'input'},
                                {'a': Decimal(value)}, {('a:1', 'b:1'): Decimal(value)})

        corners = {corner: wire(index) for index, corner in enumerate(inputs.WIRE_CORNERS, 1)}
        inputs.check_capacitance(corners)
        self.assertEqual(corners['typ'].capacitance()['total_f'], 4)
        corners['high'] = replace(corners['high'], coupling_f=corners['typ'].coupling_f)
        with self.assertRaisesRegex(sta.Rejected, 'coupling capacitance must increase'):
            inputs.check_capacitance(corners)

    def test_failed_run_removes_prior_success_and_registration_is_standalone(self):
        out = self.directory / 'out'
        out.mkdir()
        result = out / 'result.json'
        result.write_text('{"status": "pass"}\n')
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = check.main(['--pdk', str(self.directory / 'absent'), '--out', str(out)])
        self.assertEqual(code, 1)
        self.assertIn('refused', stderr.getvalue())
        self.assertFalse(result.exists())
        entry = 'checks/digital/routed_power/check.py'
        self.assertIn(entry, run_all.STANDALONE_SCRIPTS)
        self.assertNotIn(entry, run_all.SCRIPTS.values())

    def test_overlapping_output_removes_prior_success_and_preserves_inputs(self):
        pdk = self.directory / 'installed'
        candidates = self.directory / 'candidate'
        protected = {pdk / 'kit.json': 'kit', candidates / 'power-record.json': 'candidate'}
        for path, content in protected.items():
            path.parent.mkdir()
            path.write_text(content)

        for out in (self.directory, pdk, candidates, pdk / 'nested', candidates / 'nested', pdk / 'absent'):
            with self.subTest(out=out.name):
                result = out / 'result.json'
                if out.name != 'absent':
                    out.mkdir(exist_ok=True)
                    result.write_text('{"status": "pass"}\n')
                expected = set(self.directory.rglob('*')) - {result}
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    code = check.main(['--pdk', str(pdk), '--candidate-dir', str(candidates), '--out', str(out)])
                self.assertEqual(code, 1)
                self.assertIn('Output and input directories must be separate', stderr.getvalue())
                self.assertEqual(set(self.directory.rglob('*')), expected)
                self.assertEqual({path: path.read_text() for path in protected}, protected)

    def test_cli_pin_value_parse_errors_invalidate_prior_success_under_lock(self):
        pdk = self.directory / 'installed'
        candidates = self.directory / 'candidate'
        out = self.directory / 'out'
        for path in (pdk, candidates, out):
            path.mkdir()
        result = out / 'result.json'
        args = ['--pdk', str(pdk), '--candidate-dir', str(candidates), '--out', str(out)]
        pin = '--power-record-sha256'
        directory_fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory_fd)
        unlink = os.unlink

        def verify_locked(path, *, dir_fd):
            self.assertEqual(path, result.name)
            self.assertTrue(os.path.samestat(os.fstat(dir_fd), os.fstat(directory_fd)))
            with self.assertRaises(BlockingIOError):
                fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlink(path, dir_fd=dir_fd)

        for command in ([*args, pin], [pin, *args], [*args, pin, '-invalid']):
            with self.subTest(command=command):
                result.write_text('{"status": "pass"}\n')
                with patch.object(os, 'unlink', side_effect=verify_locked) as remove, \
                        patch.object(check, 'run') as run, redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(check.main(command), 1)
                self.assertIn('argument --power-record-sha256: expected one argument', stderr.getvalue())
                remove.assert_called_once()
                run.assert_not_called()
                self.assertFalse(result.exists())

    def test_cli_pin_value_parse_error_preserves_replacement_output_result(self):
        pdk = self.directory / 'installed'
        candidates = self.directory / 'candidate'
        out = self.directory / 'out'
        original = self.directory / 'original'
        replacement = self.directory / 'replacement'
        for path in (pdk, candidates, out, replacement):
            path.mkdir()
        (out / 'result.json').write_text('original result\n')
        (replacement / 'result.json').write_text('replacement result\n')
        flock = fcntl.flock

        def swap_output(directory_fd, operation):
            flock(directory_fd, operation)
            out.rename(original)
            replacement.rename(out)

        with patch.object(fcntl, 'flock', side_effect=swap_output), \
                patch.object(check, 'run') as run, redirect_stderr(io.StringIO()) as stderr:
            code = check.main(['--pdk', str(pdk), '--candidate-dir', str(candidates),
                               '--out', str(out), '--power-record-sha256'])
        self.assertEqual(code, 1)
        run.assert_not_called()
        self.assertEqual((out / 'result.json').read_text(), 'replacement result\n')
        self.assertEqual((original / 'result.json').read_text(), 'original result\n')
        self.assertIn('Output directory changed while acquiring the lock', stderr.getvalue())

    def test_cli_pin_value_parse_errors_preserve_results_for_unsafe_output_paths(self):
        pdk = self.directory / 'installed'
        candidates = self.directory / 'candidate'
        out = self.directory / 'out'
        for path in (pdk, candidates, out):
            path.mkdir()
            (path / 'result.json').write_text('{"status": "pass"}\n')
        files = {path: path.read_text() for path in self.directory.rglob('result.json')}
        args = ['--pdk', str(pdk), '--candidate-dir', str(candidates)]
        pin = '--power-record-sha256'
        for invalid_out in (['--out', str(pdk)], ['--out', str(out), f'--out={candidates}']):
            for pin_args in ([pin], [pin, '-invalid']):
                with self.subTest(out=invalid_out, pin=pin_args), patch.object(check, 'run') as run, \
                        redirect_stderr(io.StringIO()):
                    try:
                        code = check.main([*args, *invalid_out, *pin_args])
                    except SystemExit as error:
                        code = error.code
                    self.assertIn(code, (1, 2))
                    run.assert_not_called()
                    self.assertEqual({path: path.read_text() for path in files}, files)
