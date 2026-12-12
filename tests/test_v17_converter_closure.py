# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise converter closure provenance, exit classification and publication."""
from contextlib import redirect_stderr
from dataclasses import asdict, replace
from decimal import Decimal
import errno
import grp
from io import StringIO
import os
from pathlib import Path
import pwd
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.symbols.schematic import thkox_library_source
from tools import converter_closure as closure
from tools import zpdk45_drc


def capture_models():
    root = closure.ROOT
    files = {name: closure.capture(root/'models/lib'/Path(name).name) for name in closure.MODEL_FILES}
    files[closure.THICK_MODEL] = closure.capture(thkox_library_source(root))
    return files


def replay_fixture():
    # Reset synchronizes before cycle 6. The comparator trips at cycle 8,
    # and its synchronized value ends conversion at cycle 10 with code 3.
    pins = [[int(cycle >= 3), int(cycle == 6), int(cycle >= 8)] for cycle in range(24)]
    outputs = [[0, 0, 0] for _ in range(4)] + [[1, 0, 0] for _ in range(4)] + [[0, 3, 1] for _ in range(14)]
    return dict(verified_cycles=22, sampled_core_inputs=pins, observed=outputs, rtl=outputs, gates=outputs)


def replay_vcd(replay):
    variables = ('step_clk', 'step', 'clk', 'rst_n', 'start', 'cmp', 'ramp_en', 'data', 'done')
    widths = (1, 7, 1, 1, 1, 1, 1, 4, 1)
    lines = ['$scope module bench $end',
             *(f'$var wire {width} {name} {name} $end' for name, width in zip(variables, widths, strict=True)),
             '$upscope $end', '$enddefinitions $end', '#0', '0step_clk']
    pins = [row for row in replay['sampled_core_inputs'] for _ in range(4)]
    cycles = [('x', 'xxxx', 'x')] * 2 + [(ramp, f'{data:04b}', done) for ramp, data, done in replay['observed']]
    for step, (reset, start, cmp) in enumerate(pins[1:], 1):
        ramp, data, done = cycles[max(0, (step - 2)//4)]
        lines += [f'#{2*step-1}', '1step_clk', f'b{step:b} step', f'{(step >> 1) & 1}clk',
                  f'{reset}rst_n', f'{start}start', f'{cmp}cmp', f'{ramp}ramp_en', f'b{data} data', f'{done}done',
                  f'#{2*step}', '0step_clk']
    return ('\n'.join(lines) + '\n').encode()


def pin_replay(files, index, replay):
    vcd = closure.Capture.from_bytes(replay_vcd(replay))
    for name in closure.replay_paths('typ', index).values():
        files[name] = vcd


def conversion_point():
    return dict(index=0, input_v=closure.bench.select_vin('0/10')[0][1], code=3, core_code=3, done_cycle=4,
                replay=replay_fixture(), failures=[], peaks=[
                    dict(oxide=oxide, cell='xdut', device=f'xdut.x{oxide}', terminals='D0', voltage_V=voltage,
                         limit_V=limit, time_ps=10, comparison_tolerance_V=1e-4)
                    for oxide, voltage, limit in (('thin', 1.1, 1.1), ('thick', 1.8001, 1.8))])


class ClosureIOTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_strict_utf8_json_and_schema(self):
        invalid = (b'{"a":1,"a":2}', b'{"nested":{"a":1,"a":2}}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":-Infinity}',
                   b'{"x":1e999}', b'{"x":"\xff"}', b'\xef\xbb\xbf{}', b'\xff\xfe{\x00}\x00')
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises((ValueError, closure.EvidenceError)):
                closure.strict_json(raw)
        for invalid_number in (True, False, '1'):
            with self.subTest(value=invalid_number), self.assertRaises(closure.EvidenceError):
                closure.integer(invalid_number)
        with self.assertRaises(closure.EvidenceError):
            closure.fields({'schema_version': 1, 'extra': True}, ('schema_version',))
        with self.assertRaises(closure.EvidenceError):
            closure.equal({'n': 1}, {'n': True}, 'type mismatch')
        self.assertEqual(closure.strict_json('{"é": 1.5}'.encode()), {'é': 1.5})
        raw = b'{\n  "voltage": 1.80010000000000001\n}\n'
        self.assertEqual(closure.strict_json(raw)['voltage'], Decimal('1.80010000000000001'))
        self.assertEqual(closure.canonical(closure.strict_json(raw)), raw)

    def test_both_path_spellings_and_special_entries_are_refused(self):
        real = self.root/'real'
        real.mkdir()
        (self.root/'alias').symlink_to(real, target_is_directory=True)
        for path in (self.root/'alias/../real', self.root/'alias', 'real/../alias'):
            with self.subTest(path=path), self.assertRaisesRegex(closure.EvidenceError, 'Unsafe path'):
                closure.safe_path(self.root/path)
        self.assertEqual(closure.safe_path(real/'../new', missing=True), self.root/'new')
        self.assertEqual(closure.safe_path('/' + str(real)), real)
        (real/'dangling').symlink_to(real/'absent')
        with closure.directory_path(real) as fd:
            with self.assertRaises(closure.EvidenceError):
                closure.read_at(fd, 'dangling')
            with self.assertRaises(closure.EvidenceError):
                closure.tree(fd)
            (real/'dangling').unlink()
            os.mkfifo(real/'fifo')
            with self.assertRaises(closure.EvidenceError):
                closure.read_at(fd, 'fifo')
            with self.assertRaises(closure.EvidenceError):
                closure.tree(fd)
            (real/'fifo').unlink()
            os.mknod(real/'socket', stat.S_IFSOCK | 0o600)
            with self.assertRaises(closure.EvidenceError):
                closure.tree(fd)

    def test_descriptor_reads_once_and_hashes_the_parsed_bytes(self):
        path = self.root/'input.json'
        path.write_bytes(b'{"measurement":13.5}')
        with patch.object(closure.os, 'open', wraps=os.open) as opening:
            captured = closure.capture(path)
        file_opens = [call for call in opening.call_args_list if call.args[0] == path.name]
        self.assertEqual(len(file_opens), 1)
        self.assertEqual(file_opens[0].args[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        path.write_bytes(b'{"measurement":14.5}')
        self.assertEqual(captured.json(), {'measurement': 13.5})
        self.assertEqual(captured.digest, closure.sha256(b'{"measurement":13.5}').hexdigest())

    def test_descriptor_refuses_replaced_file_even_with_identical_bytes(self):
        path = self.root/'input'
        path.write_bytes(b'evidence')
        replacement = self.root/'replacement'
        replacement.write_bytes(b'evidence')
        real_open = os.open

        def swap_at_open(name, flags, *args, **kwargs):
            if name == path.name:
                replacement.replace(path)
            return real_open(name, flags, *args, **kwargs)

        with patch.object(closure.os, 'open', side_effect=swap_at_open):
            with self.assertRaisesRegex(closure.EvidenceError, 'changed during capture'):
                closure.capture(path)

    def test_descriptor_refuses_mutation_during_read(self):
        path = self.root/'input'
        path.write_bytes(b'aaaa')
        previous = path.stat()
        real_fstat = os.fstat
        calls = 0

        def change_before_final_fstat(fd):
            nonlocal calls
            info = real_fstat(fd)
            if stat.S_ISREG(info.st_mode):
                calls += 1
                if calls == 2:
                    path.write_bytes(b'bbbbb')
                    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                return real_fstat(fd)
            return info

        with patch.object(closure.os, 'fstat', side_effect=change_before_final_fstat):
            with self.assertRaisesRegex(closure.EvidenceError, 'changed during capture'):
                closure.capture(path)

    def test_publication_accepts_user_private_group_and_preserves_existing_directory(self):
        uid, gid = self.root.stat().st_uid, self.root.stat().st_gid
        caller = SimpleNamespace(pw_uid=uid, pw_gid=gid, pw_name='caller')
        group = SimpleNamespace(gr_name=caller.pw_name, gr_mem=[])
        sources = {'nested/artifact': closure.Capture.from_bytes(b'contents')}
        result = {'status': 1}
        self.addCleanup(os.umask, os.umask(0o002))
        with (patch.object(pwd, 'getpwuid', return_value=caller), patch.object(grp, 'getgrgid', return_value=group),
              patch.object(pwd, 'getpwall', return_value=[caller]),
              patch.object(closure, 'verify_fd', return_value=result)):
            for mode in (0o775, 0o770):
                with self.subTest(mode=oct(mode)):
                    parent = self.root/f'{mode:o}'
                    parent.mkdir(mode=mode)
                    self.assertEqual(stat.S_IMODE(parent.stat().st_mode), mode)
                    out = parent/'out'
                    out.mkdir()
                    before = out.stat()
                    with closure.directory_path(parent) as fd:
                        closure.private_parent(fd)
                        with self.assertRaisesRegex(closure.EvidenceError, 'Output already exists'):
                            closure.no_clobber(fd, out.name)
                        with self.assertRaisesRegex(closure.EvidenceError, 'Output already exists'):
                            closure.publish(parent, fd, out.name, sources, result)
                        closure.publish(parent, fd, 'published', sources, result)
                    self.assertTrue(os.path.samestat(before, out.stat()))
                    self.assertEqual(list(out.iterdir()), [])
                    published = parent/'published'
                    self.assertEqual(set(parent.iterdir()), {out, published})
                    for directory in (published, published/'nested'):
                        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                    for file in (published/'nested/artifact', published/closure.RESULT):
                        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
                    self.assertEqual((published/'nested/artifact').read_bytes(), b'contents')

    def test_private_parent_rejects_unverified_group_writes(self):
        uid, gid = self.root.stat().st_uid, self.root.stat().st_gid
        caller = SimpleNamespace(pw_uid=uid, pw_gid=gid, pw_name='caller')
        group = SimpleNamespace(gr_name=caller.pw_name, gr_mem=[caller.pw_name])
        other = SimpleNamespace(pw_uid=uid + 1, pw_gid=gid, pw_name='other')
        cases = (
            ('supplementary member', caller, SimpleNamespace(gr_name=caller.pw_name, gr_mem=['other']), [caller]),
            ('name mismatch', caller, SimpleNamespace(gr_name='team', gr_mem=[]), [caller]),
            ('not primary group', SimpleNamespace(pw_uid=uid, pw_gid=gid + 1, pw_name=caller.pw_name), group, [caller]),
            ('shared primary group', caller, group, [caller, other]),
            ('unresolved uid', KeyError(uid), group, [caller]),
            ('unresolved gid', caller, KeyError(gid), [caller]),
        )
        for mode in (0o775, 0o770):
            self.root.chmod(mode)
            for name, user, parent_group, users in cases:
                with (self.subTest(mode=oct(mode), case=name), patch.object(pwd, 'getpwuid', side_effect=[user]),
                      patch.object(grp, 'getgrgid', side_effect=[parent_group]),
                      patch.object(pwd, 'getpwall', return_value=users), closure.directory_path(self.root) as fd,
                      self.assertRaisesRegex(closure.EvidenceError, 'private group')):
                    closure.private_parent(fd)

    def test_private_parent_rejects_named_acl_writers_even_with_a_private_group(self):
        # Linux ACL v2 with a write/search mask and a named user or group with write/search access.
        owner, owning_group, mask = ((tag, perm, 0xffffffff) for tag, perm in ((0x01, 7), (0x04, 5), (0x10, 7)))
        cases = ((owner, (0x02, 3, os.geteuid()), owning_group, mask),
                 (owner, (0x02, 3, os.geteuid() + 1), owning_group, mask),
                 (owner, owning_group, (0x08, 3, self.root.stat().st_gid + 1), mask))
        with (closure.directory_path(self.root) as fd,
              patch.object(closure, 'is_user_private_group', return_value=True)):
            for mode in (0o770, 0o775):
                self.root.chmod(mode)
                other = (0x20, mode & 7, 0xffffffff)
                for entries in cases:
                    acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in (*entries, other))
                    with (self.subTest(mode=oct(mode), entries=entries),
                          patch.object(os, 'getxattr', return_value=acl) as read_acl):
                        with self.assertRaisesRegex(closure.EvidenceError, 'POSIX access ACL'):
                            closure.private_parent(fd)
                        read_acl.assert_called_once_with(fd, 'system.posix_acl_access')

    def test_private_parent_validates_acl_layout(self):
        valid = struct.pack('<IHHIHHIHHI', 2, 0x01, 7, 0xffffffff, 0x04, 0, 0xffffffff, 0x20, 0, 0xffffffff)
        with closure.directory_path(self.root) as fd:
            with patch.object(os, 'getxattr', return_value=valid):
                closure.private_parent(fd)
            for acl in (valid[:-1], b'\x03' + valid[1:], valid[:12] + valid[20:], valid[:20] + valid[12:20]):
                with (self.subTest(acl=acl), patch.object(os, 'getxattr', return_value=acl),
                      self.assertRaisesRegex(closure.EvidenceError, 'Malformed .* POSIX access ACL')):
                    closure.private_parent(fd)

    def test_private_parent_fails_closed_when_acl_cannot_be_read(self):
        with (closure.directory_path(self.root) as fd,
              patch.object(closure, 'is_user_private_group', return_value=True)):
            for mode in (0o700, 0o770):
                self.root.chmod(mode)
                for code in (errno.ENODATA, errno.EOPNOTSUPP, errno.ENOSYS, errno.EIO):
                    with (self.subTest(mode=oct(mode), errno=code),
                          patch.object(os, 'getxattr', side_effect=OSError(code, ''))):
                        if code == errno.ENODATA or (mode == 0o700 and code != errno.EIO):
                            closure.private_parent(fd)
                        else:
                            with self.assertRaisesRegex(closure.EvidenceError, 'Cannot verify .* POSIX access ACL'):
                                closure.private_parent(fd)

    def test_private_parent_rejects_world_writes_and_foreign_ownership(self):
        with closure.directory_path(self.root) as fd:
            for mode in (0o777, 0o702):
                with self.subTest(mode=oct(mode)), self.assertRaisesRegex(closure.EvidenceError, 'other writes'):
                    self.root.chmod(mode)
                    closure.private_parent(fd)
            self.root.chmod(0o700)
            with (patch.object(closure.os, 'geteuid', return_value=self.root.stat().st_uid + 1),
                  self.assertRaisesRegex(closure.EvidenceError, 'owned by the caller')):
                closure.private_parent(fd)

    def test_cli_preflight_refuses_overlap_and_existing_out(self):
        pdk = self.root/'kit'
        pdk.mkdir()
        existing = self.root/'out'
        existing.mkdir()
        for out, diagnostic in ((pdk/'closure', 'overlaps an input'), (existing, 'already exists')):
            output = StringIO()
            with redirect_stderr(output):
                self.assertEqual(closure.main(['run', '--pdk', str(pdk), '--out', str(out)]), 2)
            self.assertIn(diagnostic, output.getvalue())
        self.assertEqual(list(existing.iterdir()), [])

    def test_cli_classifies_invalid_drc_xml_and_structure(self):
        report = self.root/'die-drc.lyrdb'

        def parse_report(_args):
            return zpdk45_drc.report_counts(report, {})

        for raw, diagnostic in ((b'<report-database>', 'no element found'),
                                (b'<report-database><categories/></report-database>', 'Invalid DRC report structure')):
            with self.subTest(raw=raw):
                report.write_bytes(raw)
                output = StringIO()
                with patch.object(closure, 'run', side_effect=parse_report), redirect_stderr(output):
                    self.assertEqual(closure.main(['run', '--pdk', 'kit', '--out', 'closure']), 2)
                self.assertIn(diagnostic, output.getvalue())

    def test_stage5_reads_one_trace_for_conversion_replay_and_all_terminal_disclosures(self):
        bench = closure.bench
        point = conversion_point()
        work = self.root/'point'
        raw = work/'transient.dat'
        network = bench.Network('', 'dut', {}, {})
        devices = (('xdut.core', 'nfet_core_x', ('vcore', '0', '0', '0')),
                   ('xdut.small', 'nfet_thkox_x', ('vwithin', '0', '0', '0')),
                   ('xdut.large', 'nfet_thkox_x', ('vover', '0', '0', '0')))
        topology = ('Xdut dut', devices)
        conditions = bench.Conditions()
        count = int(bench.END_PS / bench.STEP_PS) + 1
        voltage_rows = ''.join(f'{index/count * bench.END_PS * 1e-12:.17g} 1.09 1.8001 1.80011\n'
                               for index in range(count + 1))

        def native(argv, folder, log, timeout):
            if log == 'ngspice.log':
                raw.write_text('time v(vcore) v(vwithin) v(vover)\n' + voltage_rows)
                (folder/log).write_text('')
            else:
                vcd = Path(folder)/Path(log).with_suffix('.vcd')
                vcd.write_bytes(replay_vcd(point['replay']))

        captured = []
        load_trace = bench.load_trace

        def capture_then_change_path(path, probes, vectors):
            trace = load_trace(path, probes, vectors)
            captured.append(trace)
            raw.write_text('time v(vcore) v(vwithin) v(vover)\n' + voltage_rows.replace('1.80011', '1.0'))
            return trace

        def decode(trace, vin, envelope, result):
            self.assertIs(trace, captured[0])
            self.assertEqual(trace.at('vover', 0), 1.80011)
            result.update(code=point['code'], core_code=point['core_code'], done_cycle=point['done_cycle'],
                          capture_aperture_edges=[])
            pins = tuple(tuple(row) for row in point['replay']['sampled_core_inputs'])
            observed = [(0, 0, 0)] * 2 + [tuple(row) for row in point['replay']['observed']]
            return [pins], observed

        evidence = closure.Evidence()
        with (patch.object(bench, 'native', side_effect=native), patch.object(bench, 'ROOT', self.root),
              patch.object(bench, 'executable', return_value='yosys'),
              patch.object(bench, 'load_trace', side_effect=capture_then_change_path),
              patch.object(closure.conversion, 'run_point', wraps=closure.conversion.run_point) as native_point,
              patch.object(closure.conversion, 'decode', side_effect=decode) as decoding,
              patch.object(closure.os, 'open', wraps=os.open) as opening):
            row = closure.stage5_point(work, evidence, 'ngspice', (), network, topology, conditions,
                                       point['index'], point['input_v'], Path('library.v'), Path('mapped.v'))
        native_point.assert_called_once()
        decoding.assert_called_once()
        self.assertEqual(len(captured), 1)
        opens = [call.args[1] for call in opening.call_args_list if call.args[0] == raw.name]
        self.assertEqual(opens, [os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK])
        self.assertTrue(raw.is_file())
        self.assertEqual(set(evidence.files), set(closure.replay_paths('typ', 0).values()))
        closure.equal(row['replay'], point['replay'], 'Replay differs from the original capture')
        disclosure = closure.terminal_disclosure(row['peaks'], conditions)
        self.assertEqual({oxide: peak['voltage_V'] for oxide, peak in disclosure['terminal_maxima'].items()},
                         {'thin': 1.09, 'thick': 1.80011})
        self.assertEqual([peak['voltage_V'] for peak in disclosure['within_tolerance_excursions']], [1.8001])
        self.assertEqual([peak['voltage_V'] for peak in disclosure['overdrive_violations']], [1.80011])

    def test_stage5_retains_only_diagnostic_waveforms_and_restores_callbacks(self):
        audit_terminals = closure.bench.audit_terminals
        verify_replay = closure.conversion.verify_replay
        work = self.root/'point'
        work.mkdir()
        raw = work/'transient.dat'
        cases = (('clean pass', dict(status=0, capture_aperture_edges=[]), None, False),
                 ('pass without aperture field', dict(status=0), None, False),
                 ('ambiguity', dict(status=0, capture_aperture_edges=[5]), None, True),
                 ('reported failure', dict(status=1), None, True),
                 ('native error status', dict(status=2, error='Native failure'), closure.EvidenceError, True),
                 ('native exception', TimeoutError('Native timeout'), TimeoutError, True))
        for label, outcome, error, retained in cases:
            with self.subTest(case=label):
                def run_point(*args):
                    self.assertIsNot(closure.bench.audit_terminals, audit_terminals)
                    self.assertIsNot(closure.conversion.verify_replay, verify_replay)
                    raw.write_bytes(b'diagnostic waveform')
                    if isinstance(outcome, Exception):
                        raise outcome
                    return dict(failures=[], waveform=str(raw), **outcome)

                evidence = closure.Evidence()
                args = (work, evidence, 'ngspice', (), None, None, closure.bench.Conditions(),
                        0, 0.1, Path('library.v'), Path('mapped.v'))
                with patch.object(closure.conversion, 'run_point', side_effect=run_point):
                    if error:
                        with self.assertRaisesRegex(error, 'Native'):
                            closure.stage5_point(*args)
                    else:
                        point = closure.stage5_point(*args)
                        self.assertNotIn(b'transient.dat', closure.canonical(point))
                        self.assertNotIn(os.fsencode(work), closure.canonical(point))
                self.assertIs(closure.bench.audit_terminals, audit_terminals)
                self.assertIs(closure.conversion.verify_replay, verify_replay)
                self.assertEqual(evidence.files, {})
                self.assertEqual(evidence.sources, {})
                self.assertEqual(raw.exists(), retained)
                if retained:
                    self.assertEqual(raw.read_bytes(), b'diagnostic waveform')

    def test_stage5_timeout_cli_default_override_and_rejection(self):
        args = ['run', '--pdk', 'kit', '--out', 'closure']
        for options, expected in (([], 1800.0), (['--stage5-timeout', '12.5'], 12.5)):
            with self.subTest(options=options), patch.object(closure, 'run', return_value={'status': 0}) as run:
                self.assertEqual(closure.main(args + options), 0)
                timeout = run.call_args.args[0].stage5_timeout
                self.assertIs(type(timeout), float)
                self.assertEqual(timeout, expected)
        for invalid in ('0', '-1', 'nan', 'inf', '1e999', 'invalid'):
            with self.subTest(timeout=invalid), patch.object(closure, 'run') as run, redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit) as error:
                    closure.main(args + ['--stage5-timeout', invalid])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_offline_verify_rejects_malformed_result_values_and_unknown_files(self):
        result = dict.fromkeys(closure.STAGE_FLAGS, True)
        result.update(schema_version=True, kit_version='1.4', pex_corners=['typ'], vin_slice='0/5', status=0,
                      comparison_tolerance_V=closure.TOLERANCE, sha256={}, controls={},
                      stage1={}, stage2={}, stage3={}, stage4={}, stage5={})
        target = self.root/closure.RESULT
        cases = (({}, 'integer'), ({'schema_version': 1, 'status': False}, 'integer'),
                 ({'schema_version': 1, closure.STAGE_FLAGS[0]: 1}, 'result types'),
                 ({'schema_version': 1, 'comparison_tolerance_V': 2e-4}, 'Tampered terminal comparison tolerance'),
                 ({'schema_version': 1, 'extra': 0}, 'Expected fields'),
                 ({'schema_version': 1}, 'artifact digest mismatch'))
        (self.root/'unlisted').write_bytes(b'extra')
        for change, diagnostic in cases:
            with self.subTest(change=change):
                target.write_bytes(closure.canonical(result | change))
                output = StringIO()
                with redirect_stderr(output):
                    self.assertEqual(closure.main(['verify', '--closure', str(self.root)]), 2)
                self.assertIn(diagnostic, output.getvalue())

    def test_cross_seed_canonical_disclosure(self):
        code = '''
from tools import converter_closure as c
c.terminal_control()
from sys import stdout
stdout.buffer.write(c.canonical({
    'controls': dict.fromkeys(set(c.CONTROL_PROBES), True),
    'sha256': {part: c.Capture.from_bytes(part.encode()).digest for part in set(c.HANDOFF_FILES)},
    'comparison_tolerance_V': c.TOLERANCE,
}))
'''
        outputs = [subprocess.check_output([sys.executable, '-B', '-c', code], cwd=closure.ROOT,
                                           env={**os.environ, 'PYTHONHASHSEED': seed}) for seed in ('1', '42')]
        self.assertEqual(*outputs)


class ClosureContractTests(unittest.TestCase):
    def test_terminal_comparison_controls_and_lossless_maxima(self):
        closure.terminal_control()
        conditions = closure.bench.Conditions()
        for voltage in (1.800014, 1.800100, 1.800110, 1.800200, 1.85, 2.15):
            with self.subTest(voltage=voltage):
                trace = closure.bench.Trace([(0, 0, voltage, 0, 0), (10, 0, voltage, 0, 0)], ['D', 'G', 'S', 'B'])
                devices = (('xdut.pad', 'nfet_thkox_x', ('D', 'G', 'S', 'B')),)
                peaks = closure.measured_peaks(trace, devices, conditions)
                disclosed = closure.terminal_disclosure(peaks, conditions)
                maxima, overdrives = closure.bench.audit_terminals(trace, devices, conditions)
                self.assertEqual(disclosed['terminal_maxima'], maxima)
                self.assertEqual(disclosed['overdrive_violations'], overdrives)
                self.assertEqual(maxima['thick']['voltage_V'], voltage)
                self.assertEqual(maxima['thick']['limit_V'], 1.8)
                self.assertEqual(maxima['thick']['comparison_tolerance_V'], 1e-4)
                self.assertEqual(disclosed['within_tolerance_excursions'], peaks if voltage <= 1.800100 else [])
        trace = closure.bench.Trace([(0, 1.113, 0, 0, 0), (10, 1.113, 0, 0, 0)], ['D', 'G', 'S', 'B'])
        peaks = closure.measured_peaks(trace, (('xdut.core', 'nfet_core_x', ('D', 'G', 'S', 'B')),), conditions)
        result = closure.terminal_disclosure(peaks, conditions)
        self.assertEqual(result['overdrive_violations'], peaks)
        self.assertEqual(result['terminal_maxima']['thin']['limit_V'], 1.1)

    def test_zero_tolerance_for_supplies_and_frozen_models(self):
        thick = closure.capture(thkox_library_source(closure.ROOT)).data
        conditions = closure.bench.Conditions(timeout=1800.0)
        closure.envelope(conditions, thick)
        closure.envelope(replace(conditions, timeout=12.5), thick)
        for altered in (replace(conditions, temp=85), replace(conditions, v_io=1.80005),
                        replace(conditions, v_core=1.00001), replace(conditions, temp=True)):
            with self.subTest(altered=altered), self.assertRaises((ValueError, closure.EvidenceError)):
                closure.envelope(altered, thick)
        with self.assertRaisesRegex(ValueError, 'SHA-256 differs'):
            closure.envelope(conditions, thick + b' ')
        for invalid in (0, -1, float('nan'), float('inf'), True):
            with self.subTest(timeout=invalid), self.assertRaises((ValueError, closure.EvidenceError)):
                closure.envelope(replace(conditions, timeout=invalid), thick)

    def test_controller_cross_owner_caps_retain_each_discovered_pair(self):
        _, caps = closure.pex.elements([['C1', 'Vin', 'CTRL_A', '1f'], ['C2', 'ctrl_a', 'cmp', '0.25f'],
                                        ['C3', 'ctrl_a', 'ctrl_b', '2f'], ['C4', 'ctrl_b', '0', '3f'],
                                        ['C5', 'vin', 'ibias', '4f']])
        self.assertEqual(closure.controller_cross_owner_caps(caps), {'ctrl_a vin': 1e-15, 'cmp ctrl_a': 2.5e-16})
        self.assertEqual(closure.controller_cross_owner_caps(caps[2:]), {})

    def test_pex_verdict_allows_empty_coupling_and_checks_each_measured_pair(self):
        selectors = ('min', 'typ', 'max')
        corners = {corner: dict(rc={'wire_C_sum_F': capacitance}, controller_cross_owner_caps_F={})
                   for corner, capacitance in zip(selectors, (1e-12, 2e-12, 3e-12))}
        report = dict(stock_comparator=False, corners=corners)
        with patch.object(closure, 'pex_corner', return_value=True):
            self.assertTrue(closure.pex_verdict({}, selectors, report))
            for corner, capacitance in zip(selectors, (1e-15, 2e-15, 3e-15)):
                corners[corner]['controller_cross_owner_caps_F'] = {'cmp ctrl_a': capacitance}
            self.assertTrue(closure.pex_verdict({}, selectors, report))
            corners['typ']['controller_cross_owner_caps_F']['cmp ctrl_a'] = 4e-15
            self.assertFalse(closure.pex_verdict({}, selectors, report))
            corners['typ']['controller_cross_owner_caps_F']['cmp ctrl_a'] = 2e-15
            corners['max']['rc']['wire_C_sum_F'] = 2e-12
            self.assertFalse(closure.pex_verdict({}, selectors, report))
        with self.assertRaisesRegex(closure.EvidenceError, 'compact comparator'):
            closure.pex_verdict({}, selectors, report | {'stock_comparator': True})

    def test_actual_external_consumer_refuses_single_byte_pex_flip(self):
        spice = closure.Capture.from_bytes(b'.subckt dut d g s b\n.ends dut\n')
        record = dict(die_pex_sha256=spice.digest, spice_sha256=spice.digest, rc_corner='typ', temperature_C=25,
                      top='dut', ports={name: name for name in closure.bench.PORTS},
                      probes={name: name for name in closure.bench.INTERNAL_PROBES})
        files = {'pex/typ/die_pex.spice': spice,
                 'pex/typ/pex_manifest.json': closure.Capture.from_bytes(closure.canonical(record))}
        network, _ = closure.external(files, 'typ', closure.bench.Conditions())
        self.assertEqual(network.provenance['spice_sha256'], spice.digest)
        files['pex/typ/die_pex.spice'] = closure.Capture.from_bytes(b'!' + spice.data[1:])
        with self.assertRaisesRegex(ValueError, 'digest or operating conditions'):
            closure.external(files, 'typ', closure.bench.Conditions())

    def test_exact_handoff_rejects_comparator_substitute_before_extraction(self):
        files = {path: closure.Capture.from_bytes(path.encode()) for path in closure.HANDOFF_FILES}
        identity = {key: files[path].digest for key, path in (('gds', closure.COMP_GDS), ('cdl', closure.COMP_CDL))}
        files[closure.compact.COMPACT_GDS] = files[closure.COMP_GDS]
        flows = {f'leaves/flow/{key}': closure.Capture.from_bytes(key.encode()) for key in ('routed.cdl', 'merged.gds')}
        files.update(flows)
        controller = dict(gds=files['leaves/flow/merged.gds'].digest, cdl=files['leaves/flow/routed.cdl'].digest)
        record = dict(name=closure.die.TOP, die_dbu=[1440000, 1200000], dbu_um=0.0005, placements=[], nets={},
                      anchors={}, ports=[], open_pins=[], routes={}, die_um=[720, 600], pad_counts={},
                      macro_counts={}, shifter_counts={}, masters={'COMPARATOR': identity, 'ramp_ctrl': controller},
                      sha256={'gds': files[closure.GDS].digest, 'cdl': files[closure.CDL].digest})
        files[closure.PLACEMENT] = closure.Capture.from_bytes(closure.canonical(record))
        handoff = dict(schema_version=1, cwd='..', argv=closure.compact.HANDOFF_ARGV,
                       sha256={path: files[path].digest for path in closure.HANDOFF_FILES})
        files['handoff/handoff.json'] = closure.Capture.from_bytes(closure.canonical(handoff))
        self.assertEqual(closure.canonical(closure.validate_handoff(files)), closure.canonical(record))
        files[closure.COMP_GDS] = closure.Capture.from_bytes(b'legacy layout')
        with self.assertRaisesRegex(closure.EvidenceError, 'handoff digest mismatch'):
            closure.validate_handoff(files)

    def test_sta_and_replay_completeness(self):
        sta = dict(schema_version=1, status='pass', tool_versions={}, boundary={}, sha256={}, liberty_sha256={},
                   corners={'tt': {}, 'ss': {}})
        with self.assertRaisesRegex(closure.EvidenceError, 'ff, ss, tt'):
            closure.sta_verdict({}, sta)
        point = conversion_point()
        replay = point['replay']
        outputs = replay['observed']
        files = {}
        pin_replay(files, point['index'], replay)
        self.assertTrue(closure.replay_verdict(files, 'typ', point))
        with self.assertRaisesRegex(closure.EvidenceError, '22-cycle'):
            closure.replay_verdict(files, 'typ', point | {'replay': replay | {'verified_cycles': 21}})
        with self.assertRaisesRegex(closure.EvidenceError, 'gates VCD replay disagrees'):
            closure.replay_verdict(files, 'typ', point | {'replay': replay | {'gates': [[0, 0, 0], *outputs[:-1]]}})
        with self.assertRaisesRegex(closure.EvidenceError, 'integer'):
            closure.replay_verdict(files, 'typ', point | {'core_code': True})
        self.assertFalse(closure.replay_verdict(files, 'typ', point | {'replay': None, 'failures': [
            {'criterion': 'logic-level', 'diagnostic': 'unsettled signal'}]}))
        with self.assertRaisesRegex(closure.EvidenceError, 'Missing 22-cycle Yosys replay evidence'):
            closure.replay_verdict(files, 'typ', point | {'replay': None, 'failures': [
                {'criterion': 'replay', 'diagnostic': 'mismatched cycle'}]})

    @staticmethod
    def sta_fixture():
        files = {'env/tools.lock.json': closure.capture(closure.ROOT/'env/tools.lock.json')}
        liberty = {}
        for path in (closure.ROOT/'liberty').glob('*.lib'):
            file = closure.capture(path)
            files[f'{closure.LIBERTY_PATH}/{path.name}'] = file
            liberty[path.name] = file.digest
        route = {}
        for name in ('routed.v', 'nominal.spef'):
            files[f'leaves/flow/{name}'] = file = closure.Capture.from_bytes(name.encode())
            route[name] = file.digest
        pins, = [pin['components'] for pin in files['env/tools.lock.json'].json()['inputs']
                 if pin['name'] == 'openroad']
        metrics = dict(propagated_clock=True, endpoint_coverage=True, status='pass', setup_slack_ns=1.2,
                       setup_tns_ns=0, hold_slack_ns=0.1, hold_tns_ns=0, setup_skew_ns=0.02, hold_skew_ns=0.02,
                       sync_hold_slack_ns={'reset_sample->running': 0.1, 'cmp_sample->cmp_sync': 0.2},
                       min_period_ns=0.43, min_pulse_width_status='absent_in_liberty', min_pulse_width_violations=0,
                       max_slew_ps=92, slew_violations=0, max_capacitance_ff=9, capacitance_violations=0)
        corners = {corner: metrics.copy() for corner in closure.LIBERTY_CORNERS}
        return files, dict(schema_version=1, status='pass', tool_versions={
            name: pins[name]['version'] for name in ('openroad', 'opensta')}, boundary=closure.STA_BOUNDARY,
                           sha256=route, liberty_sha256=liberty, corners=corners)

    def test_sta_audits_six_real_liberty_views_and_strict_period_limit(self):
        files, report = self.sta_fixture()
        corners = report['corners']
        self.assertTrue(closure.sta_verdict(files, report))
        corners['ff']['min_period_ns'] = 2.5
        corners['ff']['status'] = report['status'] = 'fail'
        self.assertFalse(closure.sta_verdict(files, report))
        corners['tt']['endpoint_coverage'] = 1
        with self.assertRaisesRegex(closure.EvidenceError, 'Missing propagated clock'):
            closure.sta_verdict(files, report)

    def test_sta_pulse_width_status_matches_pinned_liberty_and_violations(self):
        files, report = self.sta_fixture()
        corner = 'ff'
        name = next(name for name in report['liberty_sha256']
                    if name.startswith(f'zpdk45_std__{corner}_') and name.endswith('__min.lib'))
        path = f'{closure.LIBERTY_PATH}/{name}'
        original = files[path]
        body, tail = original.data.rsplit(b'}', 1)
        with_pulse = closure.Capture.from_bytes(body + b'''
  cell (PULSE_FIXTURE) {
    pin (CLK) {
      direction : input;
      clock : true;
      timing () {
        related_pin : "CLK";
        timing_type : min_pulse_width;
        rise_constraint (scalar) { values ("0.10"); }
        fall_constraint (scalar) { values ("0.10"); }
      }
    }
  }
}''' + tail)
        cases = ((original, 'absent_in_liberty', 0, True), (with_pulse, 'checked', 0, True),
                 (with_pulse, 'checked', 1, False), (with_pulse, 'absent_in_liberty', 0, None),
                 (original, 'checked', 0, None), (original, 'skipped', 0, None))
        row = report['corners'][corner]
        for file, status, violations, verdict in cases:
            with self.subTest(pulse=file is with_pulse, status=status, violations=violations):
                files[path] = file
                report['liberty_sha256'][name] = file.digest
                row['status'] = report['status'] = 'fail' if violations else 'pass'
                row.update(min_pulse_width_status=status, min_pulse_width_violations=violations)
                if verdict is None:
                    with self.assertRaisesRegex(closure.EvidenceError, 'pulse-width status disagrees'):
                        closure.sta_verdict(files, report)
                else:
                    self.assertIs(closure.sta_verdict(files, report), verdict)

    def test_sta_pulse_width_ignores_liberty_comments(self):
        files, report = self.sta_fixture()
        name = next(name for name in report['liberty_sha256'] if name.startswith('zpdk45_std__ff_'))
        path = f'{closure.LIBERTY_PATH}/{name}'
        original = files[path].data
        row = report['corners']['ff']
        for comment in (b'/*\n timing_type : min_pulse_width;\n*/\n', b'// min_pulse_width : 0.1;\n'):
            with self.subTest(comment=comment):
                files[path] = file = closure.Capture.from_bytes(original + b'\n' + comment)
                report['liberty_sha256'][name] = file.digest
                row['min_pulse_width_status'] = 'absent_in_liberty'
                self.assertTrue(closure.sta_verdict(files, report))
                row['min_pulse_width_status'] = 'checked'
                with self.assertRaisesRegex(closure.EvidenceError,
                                            'STA pulse-width status disagrees with the pinned Liberty views'):
                    closure.sta_verdict(files, report)

    def test_sta_violation_counts_are_strict_nonnegative_integers(self):
        files, report = self.sta_fixture()
        row = report['corners']['ff']
        for key in ('min_pulse_width_violations', 'slew_violations', 'capacitance_violations'):
            for value in (-1, True, 0.0):
                with self.subTest(key=key, value=value):
                    row[key] = value
                    with self.assertRaisesRegex(closure.EvidenceError, 'nonnegative integer'):
                        closure.sta_verdict(files, report)
                    row[key] = 0

    def test_conversion_verification_rederives_the_band_and_checks_every_device(self):
        bench = closure.bench
        spice = closure.Capture.from_bytes((f'.subckt dut {" ".join(bench.PORTS)}\n'
                                            'xthin vddc vin vssc vssc nfet_core_x\n'
                                            'xthick vddio pad_clk vssio vssio nfet_thkox_x\n.ends dut\n').encode())
        manifest = dict(top='dut', rc_corner='typ', temperature_C=25, spice_sha256=spice.digest,
                        ports={key: key for key in bench.PORTS}, probes={key: key for key in bench.INTERNAL_PROBES})
        files = {'pex/typ/die_pex.spice': spice,
                 'pex/typ/pex_manifest.json': closure.Capture.from_bytes(closure.canonical(manifest))}
        models = capture_models()
        files.update(models)
        files.update({name: closure.Capture.from_bytes(name.encode()) for name in closure.REPLAY_FILES})
        conditions = bench.Conditions(timeout=1234.5)
        network, _ = closure.external(files, 'typ', conditions)
        point = conversion_point()
        peaks = point['peaks']
        pin_replay(files, point['index'], point['replay'])
        report = dict(ngspice_version='44.2', comparison_tolerance_V=1e-4,
                      model_sha256={name: file.digest for name, file in models.items()},
                      replay_sha256={name: files[name].digest for name in closure.REPLAY_FILES},
                      corners={'typ': dict(conditions=vars(conditions), pex=network.provenance, points=[point])})
        passes, (row,) = closure.conversion_verdict(files, ('typ',), '0/10', report)
        self.assertTrue(passes)
        self.assertEqual(row['within_tolerance_excursions'], [peaks[1]])
        self.assertEqual(row['overdrive_violations'], [])
        peaks[1]['voltage_V'] = 1.80011
        _, (row,) = closure.conversion_verdict(files, ('typ',), '0/10', report)
        self.assertEqual(row['overdrive_violations'], [peaks[1]])
        with self.assertRaisesRegex(closure.EvidenceError, 'comparison tolerance'):
            closure.conversion_verdict(files, ('typ',), '0/10', report | {'comparison_tolerance_V': 2e-4})
        peaks.pop()
        with self.assertRaisesRegex(closure.EvidenceError, 'device peaks'):
            closure.conversion_verdict(files, ('typ',), '0/10', report)


class ClosureOfflineTests(unittest.TestCase):
    selectors = ('typ',)
    vin_slice = '0/10'
    prefix = 'pex/typ'

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for check in ('check_physical', 'sta_verdict'):
            context = patch.object(closure, check, return_value=True)
            self.addCleanup(context.stop)
            context.start()
        # Use the real stitch and totals audit on a small hierarchy.
        context = patch.object(closure.pex, 'reconcile_top', side_effect=closure.pex.definitions)
        self.addCleanup(context.stop)
        context.start()
        self.point = point = conversion_point()
        self.conditions = asdict(closure.bench.Conditions())
        libs = {f'zpdk45_std__{corner}_fixture__{view}.lib' for corner in closure.LIBERTY_CORNERS
                for view in ('min', 'max')}
        names = closure.expected_artifacts(self.selectors, libs, {}, {'typ': {'points': [point]}})
        self.files = {name: closure.Capture.from_bytes(name.encode()) for name in names}
        pin_replay(self.files, point['index'], point['replay'])
        for name in self.files:
            (self.root/name).parent.mkdir(parents=True, exist_ok=True)
        self.files.update(capture_models())
        self.record('tech/kit.json', dict(version='1.4', thkox_body_modes={}))
        self.record('env/tools.lock.json', dict(schema_version=1, platform='fixture', inputs=[]))
        transforms = dict(origin_nm=[0, 0], rotation=0, mirror=False)
        instances = {str(index): dict(mos=transforms, tap=transforms) for index in range(10)}
        self.record('leaves/comparator_placements.json', dict(schema_version=1, instances=instances))
        for name in ('stage1.json', 'stage4.json'):
            self.record(name, {})
        self.assemble_comparator()
        self.assemble_pex()
        network, _ = closure.external(self.files, 'typ', closure.bench.Conditions())
        self.stage5 = dict(ngspice_version='44.2', comparison_tolerance_V=1e-4,
                           model_sha256={name: self.files[name].digest
                                         for name in (*closure.MODEL_FILES, closure.THICK_MODEL)},
                           replay_sha256={name: self.files[name].digest for name in closure.REPLAY_FILES},
                           corners={'typ': dict(conditions=self.conditions, pex=network.provenance, points=[point])})
        self.record('stage5.json', self.stage5)
        for name, file in self.files.items():
            (self.root/name).write_bytes(file.data)
        self.result = self.reconstruct()

    def write(self, name, data):
        self.files[name] = closure.Capture.from_bytes(data)
        (self.root/name).write_bytes(data)

    def record(self, name, value):
        self.write(name, closure.canonical(value))

    def assemble_comparator(self):
        comparator = closure.comparator
        corners = comparator.RC_CORNERS
        extraction = {corner: dict(wire_R_sum_ohm=1, wire_C_sum_F=index * 1e-15, resistors=1, capacitors=1, core_mos=10,
                                   net_capacitance_F=dict(AMP=1e-16, LOAD=1e-16, RESTORE=1e-16),
                                   layout_sha256=self.files[closure.COMP_GDS].digest,
                                   spice_sha256=self.files[f'comparator/{corner}.spice'].digest)
                      for index, corner in enumerate(corners, 1)}
        rows = []
        for index, point in enumerate(comparator.campaign(True, (closure.comparator_check.benches.SUPPLY_V,))):
            eq, fall_eq = 10 + index, 100 - index
            schematic = dict(t_eq_ps=eq, t_trip_ps=eq+1, delay_ps=1, offset_mV=0.0, rise_ps=1, fall_ps=1,
                             vol_v=0, voh_v=1, t_eq_fall_ps=fall_eq, t_trip_fall_ps=fall_eq+1, fall_delay_ps=1,
                             fall_offset_mV=0, vin_kickback_mV=0, vramp_kickback_mV=0)
            metrics = schematic | dict(t_trip_ps=eq+2, delay_ps=2, offset_mV=25.0)
            rows.append(dict(index=index, point=point.record(), schematic=schematic,
                             pex={corner: dict(metrics=metrics.copy(), delta=comparator.compare(schematic, metrics))
                                  for corner in corners}))
        self.record('stage2.json', dict(extraction=extraction, rows=rows, offset_limit_mV=25.0, points=27,
                                        max_offset_mV=25.0, failures=[], ngspice='44.2'))

    def assemble_pex(self):
        pex = closure.pex
        top, controller = closure.die.TOP, 'ramp_ctrl'
        ports = closure.die.PORT_ORDER
        masters = {owner: dict(gds='a' * 64, cdl='b' * 64) for owner in pex.ACTIVE}
        self.record(closure.PLACEMENT, dict(masters=masters))
        cells = {'top': (top, ports), 'controller': (controller, ('p',)),
                 **{owner: (owner, ('p',)) for owner in ('comparator', *pex.ACTIVE)}}
        self.write(closure.CDL, '\n'.join(pex.block(name, pins, []) for name, pins in cells.values()).encode())
        bodies = {'top': [['xthin', 'VDDC', 'VIN', 'VSSC', 'VSSC', 'nfet_core_x'],
                          ['xthick', 'VDDIO', 'clk', 'VSSIO', 'VSSIO', 'nfet_thkox_x'],
                          ['rwire', 'VDDC', 'internal', '1'], ['cwire', 'internal', '0', '2e-15']],
                  'comparator': [['ccomp', 'p', '0', '1e-15']]}
        sources = {'top': (closure.GDS, closure.CDL), 'comparator': (closure.COMP_GDS, closure.COMP_CDL),
                   'controller': tuple(f'leaves/flow/{name}' for name in ('merged.gds', 'routed.cdl', 'routed.def'))}
        partitions = {}
        blocks = {}
        for owner, (name, pins) in cells.items():
            blocks[name.lower()] = text = pex.block(name, pins, bodies.get(owner, []))
            leaf = f'{self.prefix}/{owner}.spice'
            self.write(leaf, text.encode())
            if owner in sources:
                gds, cdl, *route = (self.files[key].digest for key in sources[owner])
            else:
                gds, cdl, route = masters[owner]['gds'], masters[owner]['cdl'], []
            partitions[owner] = dict(partition=owner, rc_corner='typ', stack_corner='typ', gds_sha256=gds,
                                     cdl_sha256=cdl, route_sha256=route, spice_sha256=self.files[leaf].digest)
        self.record(f'{self.prefix}/partitions.json', partitions)
        deck = '\n'.join(blocks[name] for name in sorted(blocks))
        spice = f'{self.prefix}/die_pex.spice'
        self.write(spice, deck.encode())
        rc = pex.rc_totals(pex.definitions(deck))
        manifest = f'{self.prefix}/pex_manifest.json'
        self.record(manifest, dict(top=top, rc_corner='typ', stack_corner='typ', temperature_C=25,
                                   ports=pex.PORTS, probes=pex.PROBES, gds_sha256=self.files[closure.GDS].digest,
                                   cdl_sha256=self.files[closure.CDL].digest, **rc,
                                   kit_sha256=self.files['tech/kit.json'].digest, thkox_sha256=closure.THICK_DIGEST,
                                   tools_lock_sha256=self.files['env/tools.lock.json'].digest,
                                   die_pex_sha256=self.files[spice].digest, spice_sha256=self.files[spice].digest))
        self.write(f'{self.prefix}/op.dat', b'0 ' * (1 + len(pex.PROBES)))
        self.record('stage3.json', dict(stock_comparator=False, corners={'typ': dict(
            manifest_sha256=self.files[manifest].digest, ngspice_version='44.2', rc=rc,
            operating_point=dict(verdict='PASS', exit_status=0, diagnostics=[], analyses=['op']),
            controller_cross_owner_caps_F={}, compact_comparator_capacitance_F=1e-15)}))

    def reconstruct(self):
        result = closure.result_for(self.files, self.selectors, self.vin_slice)
        (self.root/closure.RESULT).write_bytes(closure.canonical(result))
        return result

    def refresh_digests(self):
        self.result['sha256'] = {name: file.digest for name, file in self.files.items()}
        (self.root/closure.RESULT).write_bytes(closure.canonical(self.result))

    def assert_verdict(self, code, diagnostic=''):
        output = StringIO()
        with redirect_stderr(output):
            self.assertEqual(closure.main(['verify', '--closure', str(self.root)]), code, output.getvalue())
        self.assertIn(diagnostic, output.getvalue())

    def test_saved_voltage_tokens_on_both_sides_of_the_comparison_band(self):
        for index, boundary, overdrive in ((0, '1.1001', '1.10010000000000001'), (1, '1.8001', '1.80010000000000001')):
            peak = self.point['peaks'][index]
            rated = peak['voltage_V']
            for token, status in ((boundary, 0), (overdrive, 1)):
                with self.subTest(token=token):
                    peak['voltage_V'] = Decimal(token)
                    self.record('stage5.json', self.stage5)
                    self.assertIn(token.encode(), self.files['stage5.json'].data)
                    self.reconstruct()
                    self.assert_verdict(status)
                    self.assertIn(token.encode(), (self.root/closure.RESULT).read_bytes())
            peak['voltage_V'] = rated

    def test_saved_supply_and_temperature_tokens_are_exact(self):
        self.assert_verdict(0)  # 1.0 V, 1.8 V and 25 °C at the allowed boundaries.
        for name, invalid, diagnostic in (('v_io', '1.80000000000000001', 'supply envelope'),
                                          ('v_core', '1.00000000000000001', 'supply envelope'),
                                          ('v_io', '0', 'supply envelope'), ('v_core', '0', 'supply envelope'),
                                          ('temp', '25.00000000000000001', 'temperature must be 25'),
                                          ('temp', '24.99999999999999999', 'temperature must be 25')):
            with self.subTest(name=name, token=invalid):
                nominal = self.conditions[name]
                self.conditions[name] = Decimal(invalid)
                self.record('stage5.json', self.stage5)
                self.refresh_digests()
                self.assert_verdict(2, diagnostic)
                self.conditions[name] = nominal

    def test_saved_comparator_offset_and_limit_tokens_are_exact(self):
        report = self.files['stage2.json'].json()
        self.assertTrue(self.result['stage2_comparator_25mv_pass'])
        self.assert_verdict(0)
        over_limit = Decimal('25.00000000000000001')
        leg = report['rows'][0]['pex']['low']
        for offset in (over_limit, over_limit.copy_negate()):
            with self.subTest(offset=offset):
                leg['metrics']['offset_mV'] = offset
                leg['delta']['delta_offset_mV'] = offset
                report['max_offset_mV'] = over_limit
                self.record('stage2.json', report)
                self.assertFalse(self.reconstruct()['stage2_comparator_25mv_pass'])
                self.assert_verdict(1)
        report['offset_limit_mV'] = over_limit
        self.record('stage2.json', report)
        self.refresh_digests()
        self.assert_verdict(2, 'Comparator offset limit differs from the fixed 25 mV')

    def test_saved_comparator_offset_maximum_must_match_exactly(self):
        report = self.files['stage2.json'].json()
        offsets = [leg['metrics']['offset_mV'] for row in report['rows'] for leg in row['pex'].values()]
        self.assertEqual(offsets, [Decimal('25.0')] * 27)
        for token in ('24.99999999999999999', '25.00000000000000001'):
            with self.subTest(maximum=token):
                maximum = Decimal(token)
                report['max_offset_mV'] = maximum
                self.result['stage2']['max_offset_mV'] = maximum
                self.record('stage2.json', report)
                self.refresh_digests()
                self.assert_verdict(2, 'Inconsistent comparator offset maximum')

    def test_stitched_body_must_match_captured_partitions_even_with_updated_digests(self):
        spice = f'{self.prefix}/die_pex.spice'
        manifest = f'{self.prefix}/pex_manifest.json'
        original = self.files[spice].data
        edited = original.replace(b'xthick VDDIO clk', b'xthick VDDIO VSSIO')
        self.assertNotEqual(original, edited)
        self.write(spice, edited)
        digest = self.files[spice].digest
        self.record(manifest, self.files[manifest].json() | dict(die_pex_sha256=digest, spice_sha256=digest))
        manifest_digest = self.files[manifest].digest
        stage3 = self.files['stage3.json'].json()
        stage3['corners']['typ']['manifest_sha256'] = manifest_digest
        self.record('stage3.json', stage3)
        self.stage5['corners']['typ']['pex'].update(spice_sha256=digest, manifest_sha256=manifest_digest)
        self.record('stage5.json', self.stage5)
        self.result['stage3'] = stage3
        self.refresh_digests()
        self.assert_verdict(2, 'stitched PEX differs from the captured CDL and partitions')

    def test_replay_transition_must_match_receipt_even_with_updated_digest(self):
        paths = closure.replay_paths('typ', 0)
        for name, before, after, diagnostic in (
            (paths['gates'], b'\n1done\n#84\n', b'\n0done\n#84\n', 'VCD replay disagrees'),
            (paths['rtl'], b'\n1start\n', b'\n0start\n', 'Incorrect ramp testbench stimulus'),
        ):
            with self.subTest(path=name):
                original = self.files[name].data
                edited = original.replace(before, after, 1)
                self.assertNotEqual(original, edited)
                self.write(name, edited)
                self.refresh_digests()
                self.assert_verdict(2, diagnostic)
                self.write(name, original)

    def test_replay_requires_step_clock_in_the_top_level_bench(self):
        clock = b'$var wire 1 step_clk step_clk $end\n'
        end = b'$enddefinitions $end\n'
        monitor = b'$scope module monitor $end\n' + clock + b'$upscope $end\n'
        for path in closure.replay_paths('typ', 0).values():
            with self.subTest(path=path):
                original = self.files[path].data
                edited = original.replace(clock, b'', 1).replace(end, monitor + end, 1)
                self.assertNotEqual(original, edited)
                self.assertEqual(original.split(end, 1)[1], edited.split(end, 1)[1])
                self.write(path, edited)
                self.refresh_digests()
                self.assert_verdict(2, 'Incomplete testbench VCD')
                self.write(path, original)
                self.refresh_digests()

    def test_replay_ignores_nested_and_sibling_signal_names(self):
        path = closure.replay_paths('typ', 0)['rtl']
        original = self.files[path].data
        upscope = b'$upscope $end\n'
        nested = b'$scope module dut $end $var wire 1 nested step_clk $end ' + upscope
        sibling = b'$scope module monitor $end $var wire 1 sibling step_clk $end ' + upscope
        comment = b'$comment $scope module bogus\n$upscope $end\n'
        edited = comment + original.replace(upscope, nested + upscope + sibling, 1) + b'1nested 1sibling\n'
        self.write(path, edited)
        self.refresh_digests()
        self.assert_verdict(0)

    def test_replay_rejects_malformed_headers(self):
        path = closure.replay_paths('typ', 0)['rtl']
        original = self.files[path].data
        scope, upscope = b'$scope module bench $end\n', b'$upscope $end\n'
        clock = b'$var wire 1 step_clk step_clk $end\n'
        for edited, diagnostic in (
            (original.replace(scope, b'$scope module $end\n', 1), 'Malformed VCD $scope'),
            (original.replace(scope, b'$scope module bench extra $end\n', 1), 'Malformed VCD $scope'),
            (original.replace(scope, b'$scope task bench $end\n', 1), 'Incomplete testbench VCD'),
            (original.replace(upscope, b'$upscope extra $end\n', 1), 'Malformed VCD $upscope'),
            (original.replace(upscope, b'', 1), 'Incomplete testbench VCD'),
            (upscope + original, 'Unmatched VCD $upscope'),
            (original.replace(clock, clock + clock, 1), 'Duplicate VCD signal step_clk'),
            (original.replace(clock, clock.removesuffix(b'$end\n') + upscope, 1), 'Malformed VCD $var'),
            (original.split(b'$enddefinitions', 1)[0] + b'$comment missing terminator', 'Unterminated VCD $comment'),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.write(path, edited)
                self.refresh_digests()
                self.assert_verdict(2, diagnostic)

    def test_replay_requires_95_real_step_clock_edges(self):
        paths = closure.replay_paths('typ', 0)
        mapped = self.files[paths['gates']].data
        edited = mapped.replace(b'\n0step_clk\n', b'\n')
        # Restore the initial low so the 95 high assignments contain exactly one real rising edge.
        edited = edited.replace(b'\n#0\n', b'\n#0\n0step_clk\n', 1)
        self.write(paths['gates'], edited)
        self.refresh_digests()
        self.assert_verdict(2, 'Expected 95 distinct rising step_clk edges')
        self.write(paths['gates'], mapped)
        rtl = self.files[paths['rtl']].data
        self.write(paths['rtl'], rtl.replace(b'\n#3\n', b'\n#2\n', 1))
        self.refresh_digests()
        self.assert_verdict(2, 'Invalid VCD step_clk assignment at one timestamp')

    def test_replay_ignores_clock_changes_in_multiline_comments(self):
        path = closure.replay_paths('typ', 0)['gates']
        original = self.files[path].data
        edited = original.replace(b'\n#2\n0step_clk\n', b'\n$comment\n#2\n0step_clk\n$end\n', 1)
        self.assertNotEqual(original, edited)
        self.write(path, edited)
        self.refresh_digests()
        self.assert_verdict(2, 'Expected 95 distinct rising step_clk edges')

    def test_replay_applies_unknown_clock_changes_sharing_a_line(self):
        path = closure.replay_paths('typ', 0)['rtl']
        original = self.files[path].data
        edited = original.replace(b'\n#190\n', b'\n#191\n', 1)
        edited = edited.replace(b'\n#189\n', b'\n#189\n0clk xstep_clk\n#190\n', 1)
        self.assertNotEqual(original, edited)
        self.write(path, edited)
        self.refresh_digests()
        self.assert_verdict(2, 'Expected 95 distinct rising step_clk edges')

    def test_replay_accepts_multiple_tokens_and_dump_blocks(self):
        path = closure.replay_paths('typ', 0)['rtl']
        original = self.files[path].data
        edited = original.replace(b'\n#0\n0step_clk\n', b' $dumpvars 0step_clk $end #0\n', 1)
        edited = edited.replace(b'#1\n1step_clk\nb1 step\n0clk\n', b'#1 $dumpall 1step_clk B1 step 0clk $end\n', 1)
        edited = edited.replace(b'#2\n0step_clk\n', b'#2 $dumpoff Zstart $end $dumpon 0step_clk $end\n', 1)
        self.assertNotEqual(original, edited)
        self.write(path, edited)
        self.refresh_digests()
        self.assert_verdict(0)

    def test_replay_rejects_malformed_simulation_tokens_and_blocks(self):
        path = closure.replay_paths('typ', 0)['rtl']
        original = self.files[path].data
        for suffix, diagnostic in ((b'$finish $end', 'Unexpected VCD directive'), (b'$end', 'Unexpected VCD $end'),
                                   (b'$comment missing terminator', 'Unterminated VCD $comment'),
                                   (b'$dumpvars 0clk', 'Unterminated VCD $dumpvars'),
                                   (b'$dumpvars $dumpall $end $end', 'Unexpected VCD directive'),
                                   (b'$dumpvars #191 $end', 'Invalid VCD time marker'),
                                   (b'#-1', 'Invalid VCD time marker'), (b'0clk 2clk', 'Malformed VCD value change'),
                                   (b'b102 step', 'Malformed VCD value change'),
                                   (b'b1 #191', 'Undeclared VCD identifier')):
            with self.subTest(suffix=suffix):
                self.write(path, original + suffix + b'\n')
                self.refresh_digests()
                self.assert_verdict(2, diagnostic)

    def test_measured_replay_mismatch_requires_pinned_vcd_pairs(self):
        conditions = closure.bench.Conditions()
        network, port_map = closure.external(self.files, 'typ', conditions)
        topology = closure.bench.prepare(network, port_map)
        nodes = sorted({node for _, _, terminals in topology[1] for node in terminals})
        voltages = (0,) * len(nodes)
        trace = closure.bench.Trace([(0, *voltages), (1, *voltages)], nodes)
        original = self.point['replay']
        previous = [row.copy() for row in original['sampled_core_inputs']]
        previous[-1][-1] ^= 1
        candidates = [previous, original['sampled_core_inputs']]
        observed = [(0, 0, 0)] * 2 + [tuple(row) for row in original['observed']]
        observed[2] = (1, 0, 0)

        def decode(_trace, _vin, _conditions, row):
            row.update(code=self.point['code'], core_code=self.point['core_code'], done_cycle=self.point['done_cycle'])
            return candidates, observed

        def yosys(_argv, work, log, _timeout):
            candidate = int(Path(log).stem.rsplit('-', 1)[1])
            (Path(work)/Path(log).with_suffix('.vcd')).write_bytes(
                replay_vcd(original | {'sampled_core_inputs': candidates[candidate]}))

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        work = Path(temporary.name)
        point_work = work/'diagnostic-point'
        raw = point_work/'transient.dat'

        def simulate(*args):
            raw.write_bytes(b'diagnostic waveform')
            return trace

        evidence = closure.Evidence()
        with (patch.object(closure.bench, 'ROOT', work), patch.object(closure.bench, 'simulate', side_effect=simulate),
              patch.object(closure.bench, 'executable', return_value='yosys'),
              patch.object(closure.bench, 'native', side_effect=yosys),
              patch.object(closure.conversion, 'decode', side_effect=decode)):
            measured = closure.stage5_point(point_work, evidence, 'ngspice', (), network, topology,
                                            conditions, self.point['index'], self.point['input_v'],
                                            Path('library.v'), Path('mapped.v'))
        self.assertEqual(measured['failures'], [
            dict(criterion='replay',
                 diagnostic='Core replay differs at cycle 2: observed (1, 0, 0), expected (0, 0, 0)'),
        ])
        self.assertEqual(measured['replay']['verified_cycles'], 0)
        self.assertEqual(set(evidence.files), {name for candidate in (0, None)
                                               for name in closure.replay_paths('typ', 0, candidate).values()})
        for name, file in evidence.files.items():
            self.write(name, file.data)
        self.stage5['corners']['typ']['points'] = [measured]
        self.record('stage5.json', self.stage5)
        self.result = self.reconstruct()
        self.assertFalse(self.result['stage5_conversion_replay_pass'])
        self.assert_verdict(1)
        self.assertEqual(raw.read_bytes(), b'diagnostic waveform')
        with closure.directory_path(work) as fd:
            closure.publish(work, fd, 'published', self.files, self.result)
        published = work/'published'
        self.assertEqual(closure.verify(published)['status'], 1)
        self.assertEqual({path.relative_to(published).as_posix() for path in published.rglob('*') if path.is_file()},
                         {*self.files, closure.RESULT})
        for name in ('stage5.json', closure.RESULT):
            data = (published/name).read_bytes()
            self.assertNotIn(b'transient.dat', data)
            self.assertNotIn(b'diagnostic-point', data)
        measured['replay']['observed'] = original['observed']
        self.record('stage5.json', self.stage5)
        self.refresh_digests()
        self.assert_verdict(2, 'Replay should have stopped at an earlier candidate')
        measured['replay']['observed'] = observed[2:]
        self.record('stage5.json', self.stage5)
        for name in evidence.files:
            del self.files[name]
            (self.root/name).unlink()
        (self.root/'conversion/typ/vin-00').rmdir()
        (self.root/'conversion/typ').rmdir()
        self.refresh_digests()
        self.assert_verdict(2, 'Missing rtl replay VCD')

    def test_control_claims_require_matching_pinned_outcomes(self):
        self.result['controls'] = dict.fromkeys(closure.CONTROL_PROBES, True)
        self.refresh_digests()
        self.assert_verdict(2, 'Closure result disagrees with audited evidence')
        controls = {name: {key: dict(status=status, diagnostic=diagnostic)
                           for key, (status, diagnostic) in probes.items()}
                    for name, probes in closure.CONTROL_PROBES.items()}
        proof = dict(schema_version=1, controls=controls)
        self.record(closure.CONTROLS, proof)
        self.refresh_digests()
        self.assert_verdict(0)
        self.result['controls']['legacy_comparator'] = False
        self.refresh_digests()
        self.assert_verdict(2, 'Closure result disagrees with audited evidence')
        self.result['controls']['legacy_comparator'] = True
        controls['legacy_comparator']['handoff_digest']['status'] = 0
        self.record(closure.CONTROLS, proof)
        self.refresh_digests()
        self.assert_verdict(2, 'Incomplete or failed closure control')

    def test_post_audit_descriptor_walk_detects_in_place_mutation_without_rereading(self):
        leaf = self.root/'leaves/flow/routed.v'
        baseline = leaf.stat()
        reconstruct = closure.result_for

        def mutate_after_audit(*args):
            result = reconstruct(*args)
            original = self.files['leaves/flow/routed.v'].data
            leaf.write_bytes(bytes([original[0] ^ 1]) + original[1:])
            os.utime(leaf, ns=(baseline.st_atime_ns, baseline.st_mtime_ns))
            return result

        with (patch.object(closure, 'result_for', side_effect=mutate_after_audit),
              patch.object(closure, 'read_at', wraps=closure.read_at) as reads):
            self.assert_verdict(2, 'Closure inventory changed during the semantic audit')
        self.assertEqual(reads.call_count, len(self.files) + 1)
