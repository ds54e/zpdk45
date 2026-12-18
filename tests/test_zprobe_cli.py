# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The zprobe command: its exit codes, its replay boundaries and its install from release 5.5."""
import ast
from contextlib import redirect_stderr, redirect_stdout
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.kit import cold_start_ux
from checks.status_inputs import installed_digest
from generators.digital.stdcells import euler_v2
from generators.klayout import pdk, release
from generators.zprobe import cli, sta_audit
from generators.zprobe.schema import validate_receipt
from tests.test_sta_audit_lvf_si import LVF
from tools import code_budget_gate as budget_gate
from tools.strict_io import canonical_json

ROOT = Path(__file__).resolve().parents[1]
FAST = os.environ.get('ZPDK45_TEST_MODE') == 'fast'
OTA = ROOT / 'examples/analog/bundle_sizing'
SAR = ROOT / 'examples/mixed/bundle_sar_write'
SAR_MASKS = ('state', 'verdict', 'expected')
# The shipped extracted case: its cards are the supported dialect.
SAR_CASE = json.loads(ast.literal_eval(ast.parse((SAR / 'fixture.py').read_text()).body[1].value))


def run(*argv):
    out, error = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(error):
        code = cli.main([str(word) for word in argv])
    return code, out.getvalue(), error.getvalue()


def record(verdict='PASS'):
    return {'schema_version': 1, 'case_id': 'c', 'domain': 'analog', 'verdict': verdict, 'summary': 's',
            'metrics': {}, 'limit_ids': ['limit.analog-examples'], 'levers': ['l'],
            'indistinguishable_candidates': ['x'], 'consumer_gate': 'g', 'negative_controls': [],
            'next_best_probe': {'probe_id': 'p', 'measurement': 'm', 'discriminates': ['d']}}


def script(path, body):
    path.write_text('#!/bin/sh\n' + body)
    path.chmod(0o755)
    return path


class Scratch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def write(self, name, value):
        path = self.root / name
        path.write_text(value if type(value) is str else json.dumps(value))
        return path

    def assertExit(self, code, *calls):
        for argv in calls:
            self.assertEqual(run(*argv)[0], code, argv)


class ValidateReceiptCodes(Scratch):
    def test_valid_receipts_of_every_verdict_exit_zero(self):
        for verdict in cli.VERDICTS:
            code, out, _ = run('validate-receipt', self.write('r.json', record(verdict)))
            self.assertEqual((code, out), (0, f'Receipt is valid: {verdict}\n'))

    def test_receipt_seals(self):
        body = dict(record(), metrics={'delay_ns': 1})
        encoded = canonical_json(body)
        for data in (encoded[:-1], encoded):
            seal = hashlib.sha256(data).hexdigest()
            changes = ({}, dict(metrics={'delay_ns': 2}), dict(summary=body['summary'] + '!'))
            for change in (*changes, *(dict(sha256=x) for x in (None, '0' * 64, seal.upper(), seal[:-1], 123))):
                code, _, error = run('validate-receipt', self.write('r.json', dict(body, sha256=seal) | change))
                expected = cli.EXIT_RECEIPT_INVALID if change else 0
                self.assertEqual((code, 'sha256' in error), (expected, bool(change)), (change, error))

    def test_invalid_unreadable_and_usage(self):
        good = self.write('good.json', record())
        for name, text in (('schema.json', dict(record(), verdict='MAYBE')), ('syntax.json', '{'),
                           ('nonfinite.json', json.dumps(dict(record(), metrics={'delay_ns': 'overflow'})).replace('"overflow"', '1e999')),
                           ('limit.json', dict(record(), limit_ids=['limit.unknown']))):
            self.assertEqual(run('validate-receipt', self.write(name, text))[0], 2, name)
        (self.root / 'link.json').symlink_to(good)
        (self.root / 'linked').symlink_to(self.root)
        (self.root / 'sub').mkdir()
        os.mkfifo(self.root / 'pipe')
        for path in ('missing.json', 'link.json', 'linked/good.json', 'sub/../good.json', 'sub', 'pipe'):
            self.assertEqual(run('validate-receipt', self.root / path)[0], 3, path)
        with patch.object(cli, 'default_capabilities_path', lambda: self.root / 'absent.json'):
            self.assertEqual(run('validate-receipt', good)[0], 3)
        for argv in (('validate-receipt',), ('--expect-verdict', 'PASS', 'validate-receipt', good),
                     ('validate-receipt', good, '--expect-verdict', 'PASS')):
            self.assertEqual(run(*argv)[0], 64, argv)


class AuditCodes(Scratch):
    """Table audits need no EDA tool and give real PASS, FAIL and UNSUPPORTED receipts."""

    def test_bad_role_map_does_not_expose_its_path(self):
        argv = ('lut-size', '--cdl', self.write('circuit.cdl', ''), '--role-map', self.write('private roles.json', '{'))
        code, out, error = run(*argv)
        self.assertEqual((code, json.loads(out)['verdict'], 'private roles.json' in out), (2, 'UNSUPPORTED', False), error)

    def table(self, verdict):
        data = json.loads(json.dumps(LVF))
        if verdict == 'FAIL':
            data['sha256'] = '0' * 64
        return self.write(verdict + '.json', {'rows': []} if verdict == 'UNSUPPORTED' else data)

    def test_verdict_and_expectation_modes(self):
        for verdict, code in (('PASS', 0), ('FAIL', 1), ('UNSUPPORTED', 2)):
            with self.subTest(verdict=verdict):
                argv = ('sta-audit', '--lvf-table', self.table(verdict))
                got, out, error = run(*argv)
                self.assertEqual(got, code, out + error)
                self.assertEqual(validate_receipt(json.loads(out))['verdict'], verdict)
                other = 'PASS' if verdict != 'PASS' else 'FAIL'
                for expected, wanted in ((verdict, 0), (other, 1)):
                    self.assertExit(wanted, ('--expect-verdict', expected, *argv), (*argv, '--expect-verdict', expected))

    def test_out_holds_the_printed_receipt(self):
        out_path = self.root / 'out.json'
        code, out, _ = run('sta-audit', '--lvf-table', self.table('PASS'), '--out', out_path)
        self.assertEqual((code, out_path.read_text()), (0, out))

    def test_invalid_input_is_never_a_verdict(self):
        table = self.table('PASS')
        (self.root / 'link.json').symlink_to(table)
        flow = ('--netlist', table, '--spef', table, '--lib', table, '--sdc', table)
        sta = ('sta-audit', '--lvf-table', table)
        cases = (
            ('sta-audit',), ('sta-audit', '--self-calibrate', '--lvf-table', table), ('sta-audit', '--netlist', table),
            ('sta-audit', '--lvf-table', ''), ('sta-audit', '--lvf-table', self.root / 'absent.json'),
            ('sta-audit', '--lvf-table', self.root / 'link.json'), ('sta-audit', *flow, '--top', 'a;b'),
            (*sta, '--out', ''), (*sta, '--out', self.root / 'x.raw'), (*sta, '--out', self.root / 'x.DAT'),
            (*sta, '--out', self.root / 'link.json'), (*sta, '--out', self.root / 'no/x.json'),
            (*sta, '--out', self.root), (*sta, '--out', table),
            ('match-audit',), ('match-audit', '--gds', table, '--roles', table, '--gradient', '1', '0'),
            ('match-audit', '--gds', self.root / 'a.gds', '--roles', table, '--gradient', '1', '0'),
            ('match-audit', '--calibrate-zpdk45', '--gds', table),
            ('match-audit', '--calibrate-zpdk45', '--gradient', 'nan', '0'),
            ('match-audit', '--calibration-manifest', table),
            ('lut-size',), ('lut-size', '--bundle', self.root), ('lut-size', '--lut', self.root / 'absent'),
            ('lut-size', '--lut', table, '--bundle', self.root), ('ms-check', '--calibration', ''),
            ('ms-check', '--bundle', self.root / 'absent', '--pdk', self.root))
        for argv in cases:
            self.assertExit(4, argv, ('--expect-verdict', 'FAIL', *argv))
        self.assertEqual(json.loads(table.read_text()), LVF)

    @unittest.skipIf(os.geteuid() == 0, 'The superuser can read every file')
    def test_a_file_that_cannot_be_read_is_invalid_input(self):
        table, bundle = self.table('PASS'), self.root / 'bundle'
        shutil.copytree(OTA, bundle)
        shutil.copyfile(SAR / 'fixture.py', bundle / 'fixture.py')
        roles = self.write('roles.json', {'active': [1, 0], 'gate': [2, 0], 'dbu_um': 0.001})
        manifest = self.write('manifest.json', {'cases': [
            {'name': 'a', 'gds': table.name, 'roles': roles.name, 'gradient': [1, 0], 'expected': 'PASS'}]})
        for path in (table, bundle / 'nominal.json', bundle / 'fixture.py'):
            path.chmod(0)
        for argv in (('sta-audit', '--lvf-table', table), ('lut-size', '--lut', table),
                     ('ms-check', '--calibration', table), ('lut-size', '--bundle', bundle, '--pdk', self.root),
                     ('ms-check', '--bundle', bundle, '--pdk', self.root),
                     ('match-audit', '--gds', table, '--roles', roles, '--gradient', '1', '0'),
                     ('match-audit', '--calibration-manifest', manifest)):
            self.assertExit(4, argv, ('--expect-verdict', 'UNSUPPORTED', *argv))

    def test_empty_numbers_and_unreadable_or_kit_out_are_invalid_input(self):
        table = self.table('PASS')
        for argv in (('match-audit', '--gradient', '', '0'), ('match-audit', '--max-offset-uv', ' ')):
            self.assertEqual(run(*argv)[0], 4, argv)
        locked = self.write('locked.json', 'original')
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o600)
        if os.geteuid():
            self.assertEqual(run('sta-audit', '--lvf-table', table, '--out', locked)[0], 4)
        registry = cli.default_capabilities_path()
        before = registry.read_bytes()
        self.assertEqual(run('sta-audit', '--lvf-table', table, '--out', registry)[0], 4)
        self.assertEqual(registry.read_bytes(), before)

    def test_usage_errors_exit_64_and_help_exits_zero(self):
        for argv in ((), ('nothing',), ('sta-audit', '--unknown'), ('sta-audit', '--self'),
                     ('--expect-verdict', 'BOGUS', 'sta-audit'), ('sta-audit', '--expect-verdict', 'BOGUS'),
                     ('--expect-verdict', 'PASS', 'sta-audit', '--expect-verdict', 'FAIL'),
                     ('sta-audit', '--expect-verdict', 'PASS', '--expect-verdict', 'FAIL'),
                     ('match-audit', '--gradient', 'x', '0')):
            self.assertEqual(run(*argv)[0], 64, argv)
        for argv in (('--help',), ('-h',), *((name, '--help') for name in (
                'match-audit', 'sta-audit', 'lut-size', 'ms-check', 'validate-receipt'))):
            self.assertEqual(run(*argv)[0], 0, argv)

    def test_internal_errors_exit_70(self):
        argv = ('sta-audit', '--lvf-table', self.table('PASS'))
        for error in (RuntimeError('x'), RecursionError(), SystemExit(1), SystemExit('text'), KeyboardInterrupt()):
            with self.subTest(error=error), patch.object(sta_audit, 'run_mode', side_effect=error):
                self.assertExit(70, argv, (*argv, '--expect-verdict', 'FAIL'))
        with patch.object(sta_audit, 'run_mode', return_value={'verdict': 'PASS'}):
            self.assertEqual(run(*argv)[0], 70)

    def test_missing_wrong_crashed_and_slow_opensta_exit_5(self):
        (self.root / 'bin').mkdir()
        version = '[ "$1" = -version ] && { echo 3.1.0; exit 0; }\n'
        for name, body in (('absent', None), ('version', 'echo 2.0.0\n'), ('broken', 'exit 3\n'),
                           ('crash', version + 'kill -SEGV $$\n'), ('slow', version + 'exec sleep 20\n'),
                           ('refusal', version + 'echo "Error: fatal"; exit 1\n'), ('silent', version + 'exit 0\n')):
            with self.subTest(name=name):
                if body is not None:
                    script(self.root / 'bin/sta', body)
                with patch.dict(os.environ, TOOLS_PREFIX=str(self.root)), patch.object(sta_audit, 'TIMEOUT_S', 1):
                    argv = ('sta-audit', '--self-calibrate')
                    self.assertExit(5, argv, ('--expect-verdict', 'FAIL', *argv))
                self.assertIs(sta_audit.subprocess, subprocess)

    @unittest.skipIf(FAST, 'Runs the pinned OpenSTA, which fast mode does not use')
    def test_real_opensta_passes_calibration_and_fails_a_blind_flow(self):
        self.assertEqual(run('sta-audit', '--self-calibrate')[0], 0)
        paths = sta_audit.write_fixture(self.root)
        flow = [word for key, path in paths.items() for word in ('--' + key, path)]
        code, out, _ = run('sta-audit', *flow, '--top', 'chain3', '--no-read-spef')
        self.assertEqual((code, json.loads(out)['verdict']), (1, 'FAIL'))


@unittest.skipUnless(importlib.util.find_spec('klayout'), 'Requires the pinned klayout wheel')
class MatchAuditCodes(Scratch):
    def layout(self, positions):
        import klayout.db as db
        layout = db.Layout()
        layout.dbu = 0.001
        top = layout.create_cell('TOP')
        for x in positions:
            top.shapes(layout.layer(1, 0)).insert(db.Box(x, 0, x + 200, 400))
            top.shapes(layout.layer(2, 0)).insert(db.Box(x + 75, -100, x + 125, 500))
        layout.write(str(self.root / 'pair.gds'))
        roles = self.write('roles.json', {'active': [1, 0], 'gate': [2, 0], 'dbu_um': 0.001})
        return ('match-audit', '--gds', self.root / 'pair.gds', '--roles', roles, '--gradient', '100', '0')

    def test_inconclusive_stays_3_and_is_not_a_pass(self):
        argv = self.layout((0, 1000, 2000, 3000))
        code, out, error = run(*argv)
        self.assertEqual((code, json.loads(out)['verdict']), (3, 'INCONCLUSIVE'), error)
        self.assertEqual(run(*argv, '--expect-verdict', 'INCONCLUSIVE')[0], 0)
        self.assertEqual(run('--expect-verdict', 'PASS', *argv)[0], 1)

    def test_offset_pair_fails(self):
        self.assertEqual(run(*self.layout((0, 1000)))[0], 1)

    def test_missing_or_unpinned_klayout_is_a_tool_error(self):
        import klayout
        argv = self.layout((0, 1000))
        for broken in (patch.dict(sys.modules, {'klayout.db': None}), patch.object(klayout, '__version__', '0.0.0')):
            with broken:
                self.assertExit(5, argv, (*argv, '--expect-verdict', 'FAIL'))

    def test_a_broken_stream_is_invalid_input_and_an_unjudged_layout_is_not(self):
        argv = self.layout((0, 1000))
        gds = self.root / 'pair.gds'
        good = gds.read_bytes()
        manifest = self.write('cases.json', {'cases': [
            {'name': word, 'gds': gds.name, 'roles': 'roles.json', 'gradient': [100, 0], 'expected': word}
            for word in ('PASS', 'FAIL')]})
        for data in (b'', b'not a layout', good[:-6], b'\x1f\x8bbroken'):
            gds.write_bytes(data)
            for call in (argv, ('match-audit', '--calibration-manifest', manifest)):
                with self.subTest(data=data[:12]):
                    self.assertExit(4, call, (*call, '--expect-verdict', 'UNSUPPORTED'))
        gds.write_bytes(gzip.compress(good))  # a layout, in a form the audit does not judge
        self.assertEqual(run(*argv)[0], 2)

    def test_roles_with_another_database_unit_are_invalid_input(self):
        argv = self.layout((0, 1000))
        self.write('wrong.json', {'active': [1, 0], 'gate': [2, 0], 'dbu_um': 0.002})
        manifest = self.write('cases.json', {'cases': [
            {'name': word, 'gds': 'pair.gds', 'roles': roles, 'gradient': [100, 0], 'expected': word}
            for word, roles in (('PASS', 'roles.json'), ('FAIL', 'wrong.json'))]})
        direct = tuple(self.root / 'wrong.json' if word == self.root / 'roles.json' else word for word in argv)
        for call in (direct, ('match-audit', '--calibration-manifest', manifest)):
            self.assertExit(4, call, (*call, '--expect-verdict', 'UNSUPPORTED'), (*call, '--expect-verdict', 'FAIL'))

    def test_out_never_replaces_a_manifest_input(self):
        argv = self.layout((0, 1000))
        manifest = self.write('cases.json', {'cases': [
            {'name': 'a', 'gds': 'pair.gds', 'roles': 'roles.json', 'gradient': [100, 0], 'expected': 'FAIL'}]})
        for name in ('roles.json', 'pair.gds', 'cases.json'):
            before = (self.root / name).read_bytes()
            self.assertEqual(run('match-audit', '--calibration-manifest', manifest, '--out', self.root / name)[0], 4)
            self.assertEqual((self.root / name).read_bytes(), before)
        self.assertEqual(run(*argv)[0], 1)


class ReplayCodes(Scratch):
    """Stand-in bundles and simulator: the boundary is tested without running any simulation."""

    def setUp(self):
        super().setUp()
        self.kit, self.bundle = self.root / 'kit', self.root / 'bundle'
        self.ngspice = script(self.root / 'ngspice', 'echo "** ngspice-44.2 : Circuit level simulation"\n')
        self.enterContext(patch.dict(os.environ, NGSPICE=str(self.ngspice)))

    def digest(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def ota(self, results, status, extra='', foreign=''):
        shutil.rmtree(self.bundle, ignore_errors=True)
        shutil.copytree(OTA, self.bundle)
        library = self.kit / cli.OTA_LIBRARY
        library.parent.mkdir(parents=True, exist_ok=True)
        library.write_bytes((ROOT / cli.OTA_LIBRARY).read_bytes() + foreign.encode())
        lines = [f'{name} ' + json.dumps({'verdict': verdict, 'reproduced': True}) for name, verdict in results]
        (self.bundle / 'replay.py').write_text(
            f'import os, sys, time\nassert os.environ["PYTHONPATH"] == ""\n{extra}\n'
            f'print({chr(10).join(lines)!r})\nraise SystemExit({status})\n')
        manifest = json.loads((self.bundle / 'manifest.json').read_text())
        manifest['library_sha256'] = self.digest(library)
        manifest['files']['replay.py'] = self.digest(self.bundle / 'replay.py')
        (self.bundle / 'manifest.json').write_text(json.dumps(manifest))
        return ('lut-size', '--bundle', self.bundle, '--pdk', self.kit)

    def sar(self, rows, status, change=None, extra='', after='', foreign=None):
        shutil.rmtree(self.bundle, ignore_errors=True)
        shutil.copytree(SAR, self.bundle)
        models = self.kit / 'libs.tech/ngspice'
        models.mkdir(parents=True, exist_ok=True)
        for name in cli.SAR_MODELS:
            (models / name).write_bytes((ROOT / 'models/lib' / name).read_bytes() + b'*\n' * (name == foreign))
        data = json.loads(json.dumps(SAR_CASE))
        data['models_sha256'] = {name: self.digest(models / name) for name in cli.SAR_MODELS}
        if change:
            change(data)
        case = json.dumps(data)
        (self.bundle / 'fixture.py').write_text(
            f'CASE = {case!r}\nDIGEST = {hashlib.sha256(case.encode()).hexdigest()!r}\n{after}')
        lines = [json.dumps(dict(zip(SAR_MASKS, row))) for row in rows]
        (self.bundle / 'replay.py').write_text(
            'import os, sys\nassert os.environ["PYTHONPATH"] == os.pathsep.join(\n'
            f'    [os.path.dirname(os.path.abspath(__file__)), {str(self.kit)!r}])\n{extra}\n'
            f'print({chr(10).join(lines)!r})\nraise SystemExit({status})\n')
        return ('ms-check', '--bundle', self.bundle, '--pdk', self.kit)

    def receipt(self, argv, code, verdict, case_id):
        got, out, error = run(*argv)
        self.assertEqual(got, code, out + error)
        found = validate_receipt(json.loads(out))
        self.assertEqual((found['verdict'], found['case_id'], found['metrics']['waveform_bytes_retained']), (verdict, case_id, 0))
        return found

    def test_ota_replay(self):
        good = (('nominal', 'PASS'), ('fault', 'FAIL'), ('repaired', 'PASS'))
        self.receipt(self.ota(good, 0), 0, 'PASS', 'zprobe-lut-size-ota-replay')
        bad = (('nominal', 'PASS'), ('fault', 'PASS'), ('repaired', 'PASS'))
        found = self.receipt(self.ota(bad, 1), 1, 'FAIL', 'zprobe-lut-size-ota-replay')
        self.assertFalse(found['negative_controls'][0]['passed'])
        for results, status in ((good, 2), (good, 1), (bad, 0), (good[:2], 0), ((), 1)):
            with self.subTest(results=results, status=status):
                self.assertEqual(run(*self.ota(results, status), '--expect-verdict', 'FAIL')[0], 5)
        with patch.object(cli, 'OTA_SECONDS', 1):
            self.assertEqual(run(*self.ota(good, 0, 'time.sleep(30)'))[0], 5)
        argv = self.ota(good, 0)
        for simulator in ('/nonexistent/ngspice', str(script(self.root / 'old', 'echo ngspice-43\n'))):
            with patch.dict(os.environ, NGSPICE=simulator):
                self.assertEqual(run(*argv)[0], 5)

    def test_sar_replay(self):
        good = (('nominal', 'PASS', 'PASS'), ('injected', 'FAIL', 'FAIL'), ('repaired', 'PASS', 'PASS'))
        self.receipt(self.sar(good, 0), 0, 'PASS', 'zprobe-ms-check-sar-write-replay')
        bad = (good[0], ('injected', 'PASS', 'FAIL'))
        self.receipt(self.sar(bad, 1), 1, 'FAIL', 'zprobe-ms-check-sar-write-replay')
        for rows, status in ((good, 2), (good, 1), (good[:1], 1), (good[:2], 0), ((), 1)):
            with self.subTest(rows=rows, status=status):
                self.assertEqual(run(*self.sar(rows, status))[0], 5)

    def test_a_foreign_library_the_bundle_agrees_with_is_unsupported_before_ngspice(self):
        started = self.root / 'started'
        script(self.ngspice, f'touch "{started}"\necho ngspice-44.2\n')
        touch = f'open({str(started)!r}, "w")'
        ota = [(name, cli.OTA_PROTOCOL[name]) for name in cli.OTA_CASES]
        sar = [(state, word, word) for state, word in cli.SAR_PROTOCOL.items()]
        cases = [('lut-size-ota', lambda: self.ota(ota, 0, touch), lambda: self.ota(ota, 0, touch, '*\n'))]
        cases += [('ms-check-sar-write', lambda: self.sar(sar, 0, None, touch),
                   lambda name=name: self.sar(sar, 0, None, touch, foreign=name)) for name in cli.SAR_MODELS]
        for case, genuine, foreign in cases:
            with self.subTest(case=case):
                # A copy of this release's own library, outside the kit that runs, is replayed.
                self.receipt(genuine(), 0, 'PASS', f'zprobe-{case}-replay')
                started.unlink()
                argv = foreign()
                command = argv[0]
                found = self.receipt(argv, 2, 'UNSUPPORTED', f'zprobe-{command}-unsupported')
                self.assertIn('v6.0', found['levers'][0])
                self.assertEqual(run(*argv, '--expect-verdict', 'UNSUPPORTED')[0], 0)
                self.assertEqual(run('--expect-verdict', 'PASS', *argv)[0], 1)
                self.assertFalse(started.exists())
        # A library that also differs from the bundle stays invalid input.
        argv = self.sar(sar, 0, foreign=cli.SAR_MODELS[0])
        (self.kit / 'libs.tech/ngspice' / cli.SAR_MODELS[1]).write_text('changed')
        self.assertEqual(run(*argv)[0], 4)

    def test_a_bundle_cannot_redefine_the_protocol(self):
        # The injected fault goes undetected while the bundle or the replay says that was expected.
        states = [(state, 'PASS', 'PASS') for state in cli.SAR_STATES]
        found = self.receipt(self.sar(states, 0), 1, 'FAIL', 'zprobe-ms-check-sar-write-replay')
        self.assertEqual(found['negative_controls'][0], {
            'control_id': 'injected', 'expected': 'FAIL', 'observed': 'PASS', 'passed': False})
        argv = self.ota([(name, 'PASS') for name in cli.OTA_CASES], 0)
        shutil.copyfile(self.bundle / 'nominal.json', self.bundle / 'fault.json')
        manifest = json.loads((self.bundle / 'manifest.json').read_text())
        manifest['files']['fault.json'] = self.digest(self.bundle / 'fault.json')
        (self.bundle / 'manifest.json').write_text(json.dumps(manifest))
        found = self.receipt(argv, 1, 'FAIL', 'zprobe-lut-size-ota-replay')
        self.assertFalse(found['negative_controls'][0]['passed'])
        self.assertEqual(run(*self.sar([('nominal', 'MAYBE', 'MAYBE')], 1))[0], 5)

    def test_other_cards_fields_or_code_are_unsupported_and_never_run(self):
        marker = self.root / 'ran'
        touch = f'open({str(marker)!r}, "w")'
        changes = (lambda d: d['cards'].__setitem__(1, 'Xa fine vss vss vss alien_nfet w=1n'),
                   lambda d: d['cards'].__setitem__(1, 'XC0 a b cap_mom L=1\n.include x'),
                   lambda d: d['aggressor_delta'].clear(), lambda d: d['reference_masks_v'].clear(),
                   lambda d: d['nominal'].__setitem__(0, ['a', 'b', '1']),
                   # A pair reversed, respelled or repeated, and a capacitance that is not positive.
                   lambda d: d['aggressor_delta'][0].__setitem__(slice(2), d['aggressor_delta'][0][1::-1]),
                   lambda d: d['aggressor_delta'][0].__setitem__(0, d['aggressor_delta'][0][0].upper()),
                   lambda d: d['nominal'].__setitem__(0, ['a', 'gnd', 1e-18]),
                   lambda d: d['nominal'].append(d['nominal'][0]),
                   lambda d: d['nominal'][0].__setitem__(2, -d['nominal'][0][2]),
                   lambda d: d['aggressor_delta'][0].__setitem__(2, 0),
                   # A known model with an unknown, missing or repeated parameter.
                   lambda d: d['cards'].__setitem__(1, d['cards'][1] + ' foreign_length=999999'),
                   lambda d: d['cards'].__setitem__(1, d['cards'][1].replace(' L=', ' foreign_length=')),
                   lambda d: d['cards'].__setitem__(1, d['cards'][1] + ' l=1640'))
        calls = [lambda change=change: self.sar((), 0, change, touch) for change in changes]
        calls.append(lambda: self.sar((), 0, None, touch, 'CASE = str()\n'))
        for index, call in enumerate(calls):
            with self.subTest(index=index):
                argv = call()
                self.receipt(argv, 2, 'UNSUPPORTED', 'zprobe-ms-check-unsupported')
                self.assertEqual(run(*argv, '--expect-verdict', 'UNSUPPORTED')[0], 0)
        for key, role in (('w', 'pair'), ('recorded', None), ('corner', None)):
            argv = self.ota((), 0, touch)
            case = json.loads((self.bundle / 'nominal.json').read_text())
            del (case['circuit'][role] if role else case)[key]
            (self.bundle / 'nominal.json').write_text(json.dumps(case))
            self.receipt(argv, 2, 'UNSUPPORTED', 'zprobe-lut-size-unsupported')
        # An identical circuit must not become a fault through a stricter target, and no device field is ignored.
        # Nor may a size leave the device contract (off grid, too short) or the load be negative.
        for change in (lambda c: c['targets'].update(headroom_v_min=0.1), lambda c: c['circuit']['pair'].update(nf=4),
                       lambda c: c['circuit']['pair'].update(w=7.796e-6), lambda c: c['circuit']['tail'].update(l=4.75e-8),
                       lambda c: c['circuit'].update(cload_f=-1e-12),
                       # Nor may the supply, a source or the temperature leave the core envelope.
                       lambda c: c['circuit'].update(vdd=1.8), lambda c: c.update(temperature_c=-55),
                       lambda c: c['circuit'].update(vicm=1.8), lambda c: c['circuit'].update(ibias_a=-1e-5),
                       lambda c: (c['circuit']['tail'].update(model='nfet_hvt'), c.update(temperature_c=30))):
            argv = self.ota((), 0, touch)
            case = json.loads((self.bundle / 'nominal.json').read_text()) | {'expect': 'FAIL'}
            change(case)
            (self.bundle / 'fault.json').write_text(json.dumps(case))
            manifest = json.loads((self.bundle / 'manifest.json').read_text())
            manifest['files']['fault.json'] = self.digest(self.bundle / 'fault.json')
            (self.bundle / 'manifest.json').write_text(json.dumps(manifest))
            self.receipt(argv, 2, 'UNSUPPORTED', 'zprobe-lut-size-unsupported')
        self.assertFalse(marker.exists())
        # The parameter table follows the model libraries, and the shipped cards satisfy it.
        for name in cli.SAR_MODELS:
            for line in (ROOT / 'models/lib' / name).read_text().splitlines():
                words = line.split()
                if words[:1] == ['.subckt'] and words[1] in cli.SAR_PARAMETERS:
                    declared = {word.partition('=')[0].lower() for word in words if '=' in word}
                    self.assertEqual(set.union(*cli.SAR_PARAMETERS[words[1]]), declared, words[1])
        self.assertTrue(all(map(cli._sar_card, SAR_CASE['cards'][1:-1])))
        self.assertTrue(cli._ota_geometry({'model': 'nfet_hvt', 'w': 7.7975e-6, 'l': 5e-8}))  # on 2.5 nm, at min L
        shipped = json.loads((OTA / 'nominal.json').read_text())
        for vdd, temperature in ((0.9, -40), (1.1, 125)):  # the ends of the envelope are inside it
            shipped['circuit']['vdd'], shipped['temperature_c'] = vdd, temperature
            self.assertTrue(cli._ota_case(shipped))
        # High-threshold devices of either polarity, in any role, are held to tt, 27 C and 1.0 V.
        for role in cli.OTA_ROLES:
            for key, value in (('temperature_c', 27), ('temperature_c', 30), ('vdd', 1.05), ('corner', 'ss')):
                shipped = json.loads((OTA / 'nominal.json').read_text())
                device = shipped['circuit'][role]
                device['model'] = device['model'].replace('_core', '_hvt')
                (shipped['circuit'] if key == 'vdd' else shipped)[key] = value
                self.assertEqual(cli._ota_case(shipped), (key, value) == ('temperature_c', 27), (role, key, value))

    def test_the_checked_bytes_run_even_if_the_bundle_changes_afterwards(self):
        good = (('nominal', 'PASS'), ('fault', 'FAIL'), ('repaired', 'PASS'))
        sar = tuple((name, verdict, verdict) for name, verdict in zip(cli.SAR_STATES, ('PASS', 'FAIL', 'PASS')))
        for build in (lambda: self.ota(good, 0), lambda: self.sar(sar, 0)):
            argv = build()

            def swap():  # runs after the checks and before the replay starts
                (self.bundle / 'replay.py').write_text('raise SystemExit(7)\n')
                (self.bundle / 'fault.json').write_text('{}')
                return str(self.ngspice)

            with patch.object(cli, '_ngspice', swap):
                self.assertEqual(run(*argv)[0], 0, argv[0])

    def test_out_never_replaces_a_bundle_or_kit_file(self):
        self.ota((), 0)
        foreign = self.root / 'foreign'
        foreign.mkdir()
        (foreign / 'manifest.json').write_text('{}\n')
        library = self.kit / cli.OTA_LIBRARY
        alien = self.write('alien.txt', 'other')
        for command, source, out in (('lut-size', ('--bundle', foreign), foreign / 'manifest.json'),
                                     ('ms-check', ('--bundle', foreign), foreign / 'manifest.json'),
                                     ('lut-size', ('--lut', alien), library),
                                     ('ms-check', ('--calibration', alien), alien)):
            before = out.read_bytes()
            self.assertEqual(run(command, *source, '--pdk', self.kit, '--out', out)[0], 4)
            self.assertEqual(out.read_bytes(), before)

    def test_out_never_replaces_the_running_kits_reference_files(self):
        marker = self.root / 'ran'
        touch = f'open({str(marker)!r}, "w")'
        models = (cli.OTA_LIBRARY, *('models/lib/' + name for name in cli.SAR_MODELS))
        references = (*models, 'devices/nfet_core.json', 'devices/pfet_core.json', 'tech/rules.json',
                      'tech/pvt.json', 'env/tools.lock.json')
        alien = self.write('alien.txt', 'other')
        # A genuine and a foreign --pdk apart from the running kit, and another PDK's file.
        for build in (lambda: self.ota((), 0, touch), lambda: self.sar((), 0, None, touch),
                      lambda: self.ota((), 0, touch, '*\n'),
                      lambda: self.sar((), 0, None, touch, foreign=cli.SAR_MODELS[0]),
                      lambda: ('lut-size', '--lut', alien), lambda: ('ms-check', '--calibration', alien)):
            argv = build()
            for name in references:
                with self.subTest(command=argv[:2], name=name), patch.object(cli, 'atomic_write_file') as publish:
                    before = (ROOT / name).read_bytes()
                    self.assertEqual(run(*argv, '--out', ROOT / name)[0], 4)
                    publish.assert_not_called()
                    self.assertEqual((ROOT / name).read_bytes(), before)
        self.assertFalse(marker.exists())

    def test_a_link_is_refused_even_in_an_incomplete_bundle(self):
        self.kit.mkdir()
        for index, name in enumerate(('replay.py', 'fixture.py', 'env', 'fault.json')):
            bundle = self.root / f'part{index}'
            bundle.mkdir()
            (bundle / name).symlink_to(SAR / 'replay.py')
            for command in ('lut-size', 'ms-check'):
                argv = (command, '--bundle', bundle, '--pdk', self.kit)
                self.assertExit(4, argv, (*argv, '--expect-verdict', 'UNSUPPORTED'))

    def test_damaged_or_linked_bundles_are_refused_before_they_run(self):
        marker = self.root / 'ran'
        argv = self.ota((), 0, f'open({str(marker)!r}, "w")')
        (self.bundle / 'nominal.json').write_text((self.bundle / 'nominal.json').read_text() + ' ')
        self.assertEqual(run(*argv)[0], 4)
        for build, name, target in ((self.ota, 'fault.json', OTA / 'fault.json'), (self.sar, 'env', self.root / 'env')):
            argv = build((), 0)
            path = self.bundle / name
            path.rename(self.root / name)
            path.symlink_to(target)
            self.assertExit(4, argv)
        argv = self.sar((), 0)
        (self.kit / 'libs.tech/ngspice' / cli.SAR_MODELS[0]).write_text('changed')
        self.assertEqual(run(*argv)[0], 4)
        self.assertFalse(marker.exists())

    def test_other_pdk_inputs_are_unsupported_and_never_run(self):
        alien = self.write('alien.txt', 'another dialect')
        for command, flag, domain in (('lut-size', '--lut', 'analog'), ('ms-check', '--calibration', 'mixed_signal')):
            found = self.receipt((command, flag, alien), 2, 'UNSUPPORTED', f'zprobe-{command}-unsupported')
            self.assertEqual(found['domain'], domain)
            self.assertIn('v6.0', found['levers'][0])
            self.assertEqual(run('--expect-verdict', 'UNSUPPORTED', command, flag, alien)[0], 0)
        marker = self.root / 'ran'
        foreign = self.root / 'foreign'
        foreign.mkdir()
        for name in set(cli.OTA_FILES) | set(cli.SAR_FILES):
            (foreign / name).write_text(f'open({str(marker)!r}, "w")\n' if name.endswith('.py') else '{}')
        self.kit.mkdir()
        for command in ('lut-size', 'ms-check'):
            self.receipt((command, '--bundle', foreign, '--pdk', self.kit), 2, 'UNSUPPORTED',
                         f'zprobe-{command}-unsupported')
        self.ota((), 0)
        case = json.loads((self.bundle / 'nominal.json').read_text())
        case['circuit']['pair']['model'] = 'sky130_fd_pr__nfet_01v8'
        (self.bundle / 'nominal.json').write_text(json.dumps(case))
        self.assertEqual(run('lut-size', '--bundle', self.bundle, '--pdk', self.kit)[0], 2)
        self.assertFalse(marker.exists())


def tree(root):
    return {path.relative_to(root).as_posix(): (hashlib.sha256(path.read_bytes()).hexdigest()
                                               if path.is_file() else None, stat.S_IMODE(path.stat().st_mode))
            for path in root.rglob('*')}


class InstalledFromRelease55(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.env = dict(os.environ, PYTHONPATH='',
                       PATH=f'{Path(sys.executable).parent}{os.pathsep}{os.environ.get("PATH", "")}')
        cls.kits = {tag: pdk.build(cls.root / str(tag), selected=(tag // 10, tag % 10)) for tag in (45, 50, 55)}
        cls.group, = (g for g in release.checkout_ownership().groups if g.get('name') == 'zprobe_portable_cli')

    def installed(self, kit, *argv):
        empty = self.root / 'empty'
        empty.mkdir(exist_ok=True)
        return subprocess.run([str(kit / 'bin/zprobe'), *argv], cwd=empty, capture_output=True, text=True,
                              timeout=60, env=self.env)

    def test_earlier_releases_are_identical_and_carry_nothing_of_the_probe(self):
        legacy, older, newer = (tree(self.kits[tag]) for tag in (45, 50, 55))
        probe = set(self.group['installed'])
        v55_receipts = {
            'models/lib/v55_receipts/cascode.json',
            'models/lib/v55_receipts/matching.json',
            'models/lib/v55_receipts/mirror.json',
            'models/lib/v55_receipts/robustness.json',
            'models/lib/v55_receipts/timing.json',
        }
        self.assertFalse(probe & (legacy.keys() | older.keys()))
        self.assertTrue(v55_receipts.isdisjoint(legacy.keys() | older.keys()))
        self.assertFalse([name for kit in (legacy, older) for name in kit
                          if name.startswith(('bin', 'generators/zprobe'))])
        deck = 'libs.tech/klayout/drc/zpdk45.drc'
        for tag, kit in self.kits.items():
            self.assertIn(f'report("zpdk45 v{tag // 10}.{tag % 10} DRC"', (kit/deck).read_text())
        replaced = {'NOTICE', 'tech/kit.json', deck, 'libs.tech/openroad/zpdk45_sram.tcl',
                    'generators/mixed/v45_sar10b.py', 'generators/pex/corners.py'}
        published = {
            'checks/evidence_schema.py': 'abb101ee35dde37e23f43a738651abc2a1ced2266f9f9b431529d7599fa81d04',
            'checks/pex/layout_ports/check.py': '235b82f861677e1da5e36758dadb99e8db5766af8d541158644395759945db4d',
            'checks/pex/layout_rc/check.py': 'f6cfacc1d23bd944e0dcb2e929ec54117be2a5acb5223284c42acac28740b46e',
            'docs/limits.md': '2908d7f4cafbe478bd6d1400a69cbe2f4ae15cbd5991e2d3072286a3f13c46e5',
            'generators/digital/flow/kit_select.py': 'a157239e80dbd7be298269eb0ab0aac66039dbcdbc9ba5485b8d44513cd1324f',
            'generators/pex/layout_ports.py': 'ce5ba9b6dc626791d1fc22cc17a234c5c42b90dca9c6f06eabe5a068cbd57230',
            'generators/pex/layout_rc.py': '460eeb551b332d095ed7c0688fbb6c686b304366ad374861030eba8855964f54',
            'libs.tech/klayout/lvs/zpdk45_io_setup.tcl':
                '1ad7c27c7da9a88140280f103fde68075f25c40cb1607b9551f716a4151dac8b',
            'libs.tech/klayout/lvs/zpdk45_setup.tcl':
                'a05be8a8717ff667ba0b6813aebd38f7bb1742fa2ddff25010d8541c414b86ef',
            'models/capabilities.json': 'c2c2466bb5d8ff431b2d1e438cdd70c52043ac029e1b328af99478c0a48a5093',
            'tools/code_budget_gate.py': '325dffa83ffb50089ceb0b115dd2ad0c7f5540ef0313b50fa659aadffef31bfd',
        }
        budget_55 = 'b47237af5fbbc906c3ccf2e96bdf7fa6420728410b0cdb9cde7ea9a64780a1ee'
        self.assertEqual(sum(path.is_file() for path in self.kits[55].rglob('*')), 775)
        self.assertEqual(installed_digest(self.kits[55]),
                         'f3332dc43b71cbade44d756f3f1617df224464a7cf038016ccfd8bd3bb7223cb')
        published_55 = {
            'checks/evidence_schema.py': '26380f4eb5e662d735530fecb2e824325b3c991a36ca8aaad3865c16ada6a0b3',
            'checks/pex/layout_ports/check.py': '18e56c14f17f10a2c8b1cecfb220967094f650482ecff82d6f03903ea9016cf4',
            'checks/pex/layout_rc/check.py': 'dbc92d3705afdb7368a54d2b127b9260cd503d1ab3f50d6706882bd8c9980b80',
            'docs/limits.md': '5e77a033828210eaa55aab69c726dea9bc4608dbcb484a3103da221f6e8e1419',
            'examples/inductor/tank/layout/TANK.gds':
                '61349b3982264e35ef0a132f04f83d84fa00c0bfc06d8c98083d22c2759cb4ca',
            'examples/mixed/bundle_sar_write/README.md':
                '4f533015aa7a008375adc1221143a4f415207f910c29f6e5cade9b08ebf4c2d2',
            'examples/mixed/bundle_sar_write/fixture.py':
                'bcf6e61c0eb1657467fa376637077c3bca9181533e197a928a72903a1e51b12f',
            'examples/mixed/bundle_sar_write/replay.py':
                'b50c705d5296dfce1bd641d75e934e73024a828da8e8d326f1f1572033109e19',
            'generators/digital/flow/kit_select.py': '505777e3652226d97fb499e5d348be2385c2b35e8ae70445f88133995f653c81',
            'generators/pex/layout_ports.py': '801bf8a1f61839e6da2b5b83f5c3e9b8eb604b0e5256897592b7c9fb8fa35680',
            'generators/pex/layout_rc.py': '883ec7173b747456f3989c9a4ac178d6e1940d9c04ea57d554becaf117373589',
            'generators/zprobe/sta_audit.py': '268fcd0a0c73082fe00348e0a35c8540e345047f5f34ffe32cf8a57866419619',
            'libs.ref/zpdk45_io/lef/IO_BIDIR.lef': '2b07037a0a7a4f9794d7a2c04ae7bfc63bb330f72fe00e187277455d72b342c3',
            'libs.ref/zpdk45_io/lef/IO_CVDD.lef': 'd5b3df1d2c41ad4bdfce3a98757c866eeaa11cf9297458c3417c46b937fa9017',
            'libs.ref/zpdk45_io/lef/IO_CVSS.lef': '48b1be8623d4c6bf733ae0a181e5b5723009f51bcaac634cc2603075f62d3767',
            'libs.ref/zpdk45_io/lef/IO_IN.lef': '1ed1c985859fa0307662a545ed140afbcb3daed4f523155a39c1621e6a902b7a',
            'libs.ref/zpdk45_io/lef/IO_OUT.lef': 'ccbf608c99f2056b9d698edf7da693dd1f0df1185cec6d4d12e132eceb31c25b',
            'libs.ref/zpdk45_io/lef/IO_VDD.lef': 'c70ad28b2b2e8b7f3a3de02a47be55a7d3fccabe6c15cf31249334d539f277c9',
            'libs.ref/zpdk45_io/lef/zpdk45_io.lef': '654bd7cecd3debb94bbf77da879c9b2f7383d975779c9f681a0243541658d78d',
            'libs.tech/klayout/lvs/zpdk45_io_setup.tcl':
                '9bd05331e4482e1534e6e1e5208431122b5d449f3bba51ccc8e1c2890d641ed1',
            'libs.tech/klayout/lvs/zpdk45_setup.tcl':
                '9080352d3ffe712e5d31d3b17b06b8f2555ab47a0417a3c30235afb3bcf96769',
            'models/capabilities.json': '924ab28cde5ee0c606fabd36b183768407158363a2ce628d657014595b754067',
            'tools/code_budget_gate.py': budget_55,
        }
        for name, digest in published_55.items():
            self.assertEqual(newer[name][0], digest, name)
        self.assertEqual((self.kits[55]/'tools/code_budget_gate.py').read_bytes(), pdk.shipped_55_budget(ROOT))
        for name, digest in published.items():
            with self.subTest(path=name):
                self.assertEqual({kit[name] for kit in (legacy, older) if kit is older or '/pex/' in name},
                                 {(digest, newer[name][1])})
        sar_sources, = (group['installed_source_patches'] for group in release.checkout_ownership().groups
                        if group.get('name') == 'sar_bundle_sources')
        changed = {patch['path']: patch['output_sha256'] for patch in sar_sources}
        for name, digest in changed.items():
            with self.subTest(path=name):
                self.assertEqual(older[name], newer[name])
                self.assertEqual(newer[name][0], digest)
        sram_timing = 'libs.ref/zpdk45_sram/liberty/'
        sram_record = release.read(self.kits[55] / sram_timing / 'record.json')
        sram = {sram_timing + 'record.json'}
        for entry in sram_record['files']:
            name = sram_timing + entry['filename']
            self.assertEqual(newer[name], (entry['sha256'], older[name][1]), name)
            sram.add(name)
        shared = older.keys() - replaced - published.keys() - changed.keys() - sram
        for name in sorted(shared):
            self.assertEqual(newer[name], older[name], name)
        self.assertNotEqual(newer['NOTICE'], older['NOTICE'])
        self.assertEqual({name for name in newer.keys() - older.keys() if newer[name][0] is not None},
                         probe | v55_receipts)
        self.assertEqual(newer['generators/zprobe/schema.py'][0],
                         '5aff2c8e6186ed5310ec879bd0a5490945fc0608fde6344a58c2a39b73dd97ff')

        six = pdk.build(self.root / '60', selected=(6, 0))
        self.assertEqual((six/'tools/code_budget_gate.py').read_bytes(), (ROOT/'tools/code_budget_gate.py').read_bytes())
        self.check_release_six_shared_files(newer, tree(six))

    def check_release_six_shared_files(self, older, newer):
        shared = older.keys() & newer.keys()
        projected = {edit['path'] for group in release.later_components((5, 5))
                     if release.reached(group['release'], (6, 0))
                     for key in ('fragments', 'installed_source_patches')
                     for edit in group.get(key, ())}
        projected &= shared
        # Generated views and installed assets whose contents change at 6.0.
        projected.update({
            'NOTICE', 'tech/kit.json', 'tech/variation.json',
            'docs/limits.md', 'models/capabilities.json',
            'examples/analog/ldo/layout/ldo.gds', 'examples/inductor/tank/layout/TANK.gds',
            'devices/cap_mom.json', 'devices/dio_np.json', 'devices/dio_pn.json', 'devices/res_poly.json',
            'examples/mixed/bundle_sar_write/fixture.py', 'generators/mixed/v45_sar10b.py',
            'generators/pex/layout_ports.py', 'liberty/v40/assembly_manifest.json',
            'libs.ref/zpdk45_sram/lef/ZPDK45_SRAM_4X2.lef', 'libs.ref/zpdk45_sram/views.json',
            'libs.tech/klayout/lvs/zpdk45.lvs', 'libs.tech/klayout/lvs/zpdk45_lvs.rb',
            'libs.tech/klayout/lvs/zpdk45_reference.py',
            'libs.tech/klayout/drc/zpdk45.drc', 'libs.tech/ngspice/testbench/zpdk45/manifest.json',
            'libs.tech/ngspice/zpdk45_hvt.lib', 'libs.tech/pex/complete_qualification.json.gz',
            'tools/code_budget_gate.py', 'tools/stage0_p1_m1_probes.py',
        })
        projected.update(f'{folder}/{name}' for folder in ('libs.tech/ngspice', 'models/lib')
                         for name in ('zpdk45_mc.lib', 'zpdk45_passive.lib'))
        projected.update(f'libs.tech/xschem/zpdk45/{name}.sym' for name in (
            'nfet_core', 'nfet_core_x', 'nfet_core_unchecked', 'nfet_hvt_unchecked',
            'pfet_core', 'pfet_core_x', 'pfet_core_unchecked', 'pfet_hvt_unchecked',
        ))
        projected.update(f'libs.ref/zpdk45_io/lef/{name}.lef' for name in
                         ('IO_BIDIR', 'IO_CVDD', 'IO_CVSS', 'IO_IN', 'IO_OUT', 'IO_VDD', 'zpdk45_io'))
        projected.update(f'libs.ref/zpdk45_std/cdl/{name}.cdl' for name in
                         ('NAND2_X2', 'NAND2_X4', 'NOR2_X2', 'NOR2_X4', 'NOR4_X2', 'zpdk45_std'))
        projected.update(f'libs.ref/zpdk45_std/lef/{name}.lef' for name in (*euler_v2.NAMES, 'zpdk45_std'))
        for diode in ('dio_np', 'dio_pn'):
            for corner in ('high', 'low', 'typ'):
                for variant in ('default', 'maximum'):
                    name = f'{diode}__{corner}__{variant}__dc_current'
                    projected.add(f'libs.tech/ngspice/testbench/zpdk45/{name}.cir')
                    projected.add(f'libs.tech/xschem/zpdk45/commands_{name}.sym')

        changed = {name for name in shared if older[name] != newer[name]}
        self.assertEqual(changed, projected)
        for name in sorted(changed):
            self.assertEqual(older[name][1], newer[name][1], name)

    def test_a_downgrade_over_a_55_kit_removes_the_probe(self):
        kit = shutil.copytree(self.kits[55], self.root / 'downgrade')
        (cache := kit / 'generators/zprobe/__pycache__').mkdir()
        (cache / f'cli.{sys.implementation.cache_tag}.pyc').write_bytes(b'x')
        self.assertEqual(tree(pdk.build(kit, selected=(4, 5))), tree(self.kits[45]))

    def test_installed_command_runs_alone(self):
        kit = self.kits[55]
        self.assertEqual(stat.S_IMODE((kit / 'bin/zprobe').stat().st_mode), 0o755)
        self.assertEqual(self.installed(kit, '--help').returncode, 0)
        self.assertEqual(self.installed(kit, '--nothing').returncode, 64)
        found = self.installed(kit, 'lut-size', '--lut', str(kit / 'LICENSE'))
        self.assertEqual(found.returncode, 2, found.stderr)
        receipt = self.root / 'receipt.json'
        receipt.write_text(found.stdout)
        self.assertEqual(self.installed(kit, 'validate-receipt', str(receipt)).returncode, 0)
        self.assertFalse(list((kit / 'generators/zprobe').rglob('*.pyc')))
        reader, writer = os.pipe()
        os.close(reader)
        try:
            lost = subprocess.run([str(kit / 'bin/zprobe'), 'lut-size', '--lut', str(kit / 'LICENSE')], stdout=writer,
                                  stderr=subprocess.DEVNULL, timeout=60, env=self.env)
        finally:
            os.close(writer)
        self.assertEqual(lost.returncode, 70)

    def test_launcher_turns_an_import_failure_into_70(self):
        kit = shutil.copytree(self.kits[55] / 'bin', self.root / 'broken/bin').parent
        (kit / 'generators/zprobe').mkdir(parents=True)
        (kit / 'generators/zprobe/cli.py').write_text('raise RuntimeError("broken")\n')
        found = self.installed(kit, '--help')
        self.assertEqual(found.returncode, 70, found.stderr)

    @unittest.skipIf(FAST, 'Runs the pinned ngspice, which fast mode does not use')
    def test_installed_bundles_replay_with_the_pinned_ngspice(self):
        kit = self.kits[55]
        for command, folder in (('lut-size', OTA), ('ms-check', SAR)):
            found = self.installed(kit, command, '--bundle', str(kit / folder.relative_to(ROOT)), '--pdk', str(kit))
            self.assertEqual(found.returncode, 0, found.stdout + found.stderr)


class BudgetGateReleaseSources(Scratch):
    def git(self, *arguments):
        subprocess.run(['git', *arguments], cwd=self.root, check=True, capture_output=True)

    def tracked_tree(self):
        for name in ('generators', 'tools', 'docs', 'models'):
            (self.root / name).mkdir()
        (self.root / 'generators/kept.py').write_text('x = 1\n')
        (self.root / 'generators/gone.py').write_text('y = 2\n')
        self.git('init', '-q')
        self.git('add', '-f', '--', 'generators')

    def test_an_unstaged_deletion_is_skipped_but_a_symlink_still_fails(self):
        self.tracked_tree()
        (self.root / 'generators/gone.py').unlink()
        self.assertEqual([path.as_posix() for path in budget_gate._budget_paths(self.root, ('generators',))],
                         ['generators/kept.py'])
        self.assertEqual(budget_gate.budget_report(self.root)['stage_counts']['stage0']['prod_loc'], 1)
        for target in ('kept.py', 'missing.py'):
            with self.subTest(target=target):
                link = self.root / 'generators/gone.py'
                link.symlink_to(self.root / 'generators' / target)
                with self.assertRaisesRegex(ValueError, 'Symlink'):
                    list(budget_gate._budget_paths(self.root, ('generators',)))
                link.unlink()

    def test_the_release_55_source_ignores_whatever_sits_between_the_loader_anchors(self):
        text = (ROOT / 'tools/code_budget_gate.py').read_text()
        begin, end = '# BEGIN_V60_LOADER_AUDIT\n', '# END_V60_LOADER_AUDIT\n'
        self.assertEqual(text.count(begin), 1)
        self.assertEqual(text.count(end), 1)
        head, _, rest = text.partition(begin)
        body, _, tail = rest.partition(end)
        digests = {pdk.shipped_55_budget: 'b47237af5fbbc906c3ccf2e96bdf7fa6420728410b0cdb9cde7ea9a64780a1ee',
                   pdk.shipped_50_budget: '325dffa83ffb50089ceb0b115dd2ad0c7f5540ef0313b50fa659aadffef31bfd'}
        (self.root / 'tools').mkdir()
        target = self.root / 'tools/code_budget_gate.py'
        inside = {'comment': '# dummy\n',
                  'code': 'def _audit_loader_calls(tree, relative):\n    return [(1, "x")], ["y"]\n\n\n# more\n',
                  'inline marker': 'def helper():\n    return 0  ' + end,
                  'marker in a string': 'def helper():\n    return """\n' + end + '"""\n',
                  'marker line twice': 'def helper():\n    return 0\n' + end + 'def other():\n    return 1\n'}
        for project, digest in digests.items():
            for label, inner in inside.items():
                with self.subTest(project=project.__name__, body=label):
                    target.write_text(head + begin + inner + end + tail)
                    self.assertEqual(hashlib.sha256(project(self.root)).hexdigest(), digest)
            # Anything outside the block, including an extra blank line, or a missing marker, is rejected.
            for label, variant in {'blank after': head + begin + body + end + '\n' + tail,
                                   'missing blanks': head + begin + body + end + tail.lstrip('\n'),
                                   'blank before': head + '\n' + begin + body + end + tail,
                                   'line after': head + begin + body + end + '\n\nx = 1\n' + tail,
                                   'no begin': text.replace(begin, ''),
                                   'no end': text.replace(end, '')}.items():
                with self.subTest(project=project.__name__, outside=label):
                    target.write_text(variant)
                    with self.assertRaises(ValueError):
                        project(self.root)

    def test_release_50_is_restored_through_release_55(self):
        self.assertEqual(hashlib.sha256(pdk.shipped_50_budget(ROOT)).hexdigest(),
                         '325dffa83ffb50089ceb0b115dd2ad0c7f5540ef0313b50fa659aadffef31bfd')


class ReleaseTagsAndSources(Scratch):
    def ownership(self, **change):
        config = release.read(ROOT / 'tech/kit.json')
        group, = (g for g in config['components'] if g.get('name') == 'zprobe_portable_cli')
        for key, value in change.items():
            group.pop(key, None) if value is None else group.update({key: value})
        self.write('kit.json', config)
        return release.Ownership(self.root)

    def test_min_release(self):
        for change in ({}, {'release': None}, {'min_release': None}, {'release': 'v5.5'}):
            owners = self.ownership(**change)
            self.assertNotIn('bin/zprobe', owners.required_installed((5, 0)), change)
            self.assertIn('bin/zprobe', owners.required_installed((5, 5)), change)
            self.assertFalse(owners.includes('generators/zprobe/cli.py', (5, 0)))
        for change in ({'release': '5.0'}, {'min_release': 'soon'}, {'min_release': 'soon', 'release': None},
                       {'technology': 'hvt.json', 'release': None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.ownership(**change)

    def test_a_55_component_is_omitted_from_earlier_kits_without_a_label(self):
        # The kit inventory subtracts exactly these from its full reference install.
        for selected, omitted in (((4, 5), True), ((5, 0), True), ((5, 5), False)):
            found = release.Projection(selected=selected).omitted
            self.assertEqual(release.later_file('bin/zprobe', found), omitted, selected)
            self.assertFalse([g for g in found if g.get('name') == 'zprobe_portable_cli' and 'label' in g])

    def test_the_cold_start_check_still_reads_every_component(self):
        config = release.read(ROOT / 'tech/kit.json')
        self.assertEqual((config['version'], config['selectable_versions']), ('6.0', ['4.5', '5.0', '5.5', '6.0']))
        self.assertNotIn('bin/zprobe', cold_start_ux._declared(ROOT, config, '4.5', '5.0'))

    def test_no_checks_imports_and_python39_grammar(self):
        from tests.test_zprobe_lut_size import checks_imports
        for path in sorted((ROOT / 'generators/zprobe').glob('*.py')):
            self.assertEqual(checks_imports(path.stem), [], path.name)
        for path in (ROOT / 'generators/klayout/pdk.py', ROOT / 'generators/klayout/release.py', Path(__file__)):
            ast.parse(path.read_text(), feature_version=(3, 9))
        ast.parse(pdk.ZPROBE_LAUNCHER, feature_version=(3, 9))
