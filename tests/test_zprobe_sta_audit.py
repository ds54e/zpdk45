# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Real OpenSTA calibration and negative controls for the sta-audit probe."""
import contextlib
from decimal import Decimal
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from checks.evidence_schema import validate_receipt
from checks.probes import sta_audit as probe

FIXTURE_SPEF, FIXTURE_LIB = probe.FIXTURE_SPEF, probe.FIXTURE_LIB
CHAIN_RESISTOR = '1 u1:Y u2:A 800'
MUTUAL_CAP = '3 u1:Y u2:Y 0.015'
RECIPROCAL_CAP = '3 u2:Y u1:Y 0.015'
PROGRAM = '*PROGRAM "sta-audit"'
FAST = os.environ.get('ZPDK45_TEST_MODE') == 'fast'
NATIVE = 'Runs the pinned OpenSTA, which fast mode does not use'
GOOD_LANES = (0.0, 0.5, 1.0, 1.0, 1.5, 2.0, 2.0)
REWRITES = ({}, dict(res_scale=1.3), dict(drop_coupling=True))
DROPPING_FIRST = (REWRITES[0], REWRITES[2], REWRITES[1])
PADDED_SPEF = ((CHAIN_RESISTOR, '1 u1:Y u2:A ' + '0' * 4300 + '800'),
               ('*R_UNIT 1 OHM', '*R_UNIT ' + '0' * 4302 + '1 OHM'))
PIN_LOAD_FORMS = (('*P a I\n', '*P a I\n*L {}\n'), ('*D_NET a 0.010', '*PORTS\na I *L {}\n*D_NET a 0.010'))
PIN_LOADS = (('0.002', True), ('-0.002', False), ('1e99', False))
EXIT = {'PASS': 0, 'FAIL': 1, 'UNSUPPORTED': 2, 'INCONCLUSIVE': 0}  # the CLI exit code of each verdict
FLOW = 'delta_r13_ps delta_cc0_ps baseline_arrival_ps'
BLOCKED = '''import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] == 'checks':
            raise AssertionError('imported ' + name)
sys.meta_path.insert(0, Block())
from generators.zprobe.sta_audit import main
raise SystemExit(main(['--self-calibrate']))
'''


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = probe.main(list(argv))
    return code, (json.loads(out.getvalue()) if out.getvalue() else None)


def lvf_row(**change):
    row = dict(early_sigma_ps=1.0, late_sigma_ps=1.2, delay_sigma_ps=5.0, zero_variation_sigma_ps=0.0,
               pmos_polarity_ps_per_sigma=0.8, stage_sigma_ps=[3.0, 4.0])
    return dict(row, **change)


REQUIRED = tuple(c for names in probe.REQUIRED_CONTROLS.values() for c in names)


def proof(*rows, controls=True):
    data = {'rows': list(rows)}
    if controls:
        data['negative_controls'] = [control(c, 'FAIL', 'FAIL') for c in REQUIRED]
    return data


def lane(k, aligned=True, **change):
    row = dict(c_ground_ff=5.0, c_couple_ff=5.0, r_ohm=800.0, k_miller=k, window_aligned=aligned,
               victim_edge='rise', aggressor_edge='quiet' if k == 1 or not aligned else 'rise' if k < 1 else 'fall',
               delay_ps=800.0 * (5.0 + k * 5.0) * 1e-3)
    return dict(row, **change)


def spef(old, new, count=-1):
    return FIXTURE_SPEF.replace(old, new, count)


def spef_edits(*edits, text=FIXTURE_SPEF, count=-1):
    for old, new in edits:
        text = text.replace(old, new, count)
    return text


def half_cap_edits(order):
    return ((f'{RECIPROCAL_CAP}\n', ''), (MUTUAL_CAP, f'3 {order} 0.015'), ('*D_NET n2 0.040', '*D_NET n2 0.025'))


def half_cap(order='u1:Y u2:Y'):
    return spef_edits(*half_cap_edits(order))


def arrival_log(first, second='0.19'):
    return (f'ZPSA_PATHS\nStartpoint: a\n   {first}   data arrival time\n   2.00   data required time\n'
            f'  -{second}   data arrival time\n   1.8  slack (MET)\n')


def micro_ohm_spef(text):
    text = text.replace('*R_UNIT 1 OHM', '*R_UNIT 1e-6 OHM')
    return re.sub(r'(?m)^(1 \S+ \S+ )(400|800)$', lambda m: f'{m.group(1)}{m.group(2)}e6', text)


def sigma_lib(values, count=-1):
    """The fixture library with every `values ("0.005");` sigma table written as `values` instead."""
    return FIXTURE_LIB.replace('values ("0.005");', values, count)


def si_row():
    return {'lanes': [lane(k) for k in GOOD_LANES]}


def kind_rows():
    return ('lvf', lvf_row()), ('si', si_row())


def control(control_id, expected, observed, passed=True):
    return dict(control_id=control_id, expected=expected, observed=observed, passed=passed)


class StaAuditCase(unittest.TestCase):
    """Fixtures and assertions shared by both groups of tests."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='sta-audit-test-')))

    def args(self, **fixture):
        paths = probe.write_fixture(self.tmp, **fixture)
        return ['--netlist', str(paths['netlist']), '--spef', str(paths['spef']), '--lib', str(paths['lib']),
                '--sdc', str(paths['sdc']), '--top', 'chain3']

    def table(self, name, data):
        path = self.tmp / name
        path.write_text(data if type(data) is str else json.dumps(data), encoding='utf-8')
        return str(path)

    def table_run(self, flag, name, data):
        return run(flag, self.table(name, data))

    def table_outcome(self, verdict, flag, name, data, **kwargs):
        return self.outcome(verdict, flag, self.table(name, data), **kwargs)

    def controls(self, record):
        return {c['control_id']: c['observed'] for c in record['negative_controls']}

    def assert_controls(self, verdict, args, **expected):
        seen = self.controls(self.outcome(verdict, *args))
        for name, value in expected.items():
            self.assertEqual(seen[name], value, name)

    def replace_arg(self, args, flag, new):
        updated = args.copy()
        updated[updated.index(flag) + 1] = new
        return updated

    def path(self, args, flag):
        return Path(args[args.index(flag) + 1])

    def edited(self, flag, old, new):
        return self.edited_input(flag, (old, new))

    def edited_input(self, flag, *replacements):
        args = self.args()
        for old, new in replacements:
            self.edit(args, flag, old, new)
        return args

    def spef_outcome(self, verdict, text, *, msg=None):
        return self.outcome(verdict, *self.with_spef(text), msg=msg)

    def edited_spef(self, verdict, old, new, *, msg=None):
        return self.outcome(verdict, *self.edited('--spef', old, new), msg=msg)

    def edited_code(self, flag, old, new):
        return run(*self.edited(flag, old, new))[0]

    def spef_code(self, old, new):
        return self.edited_code('--spef', old, new)

    def lvf_outcome(self, verdict, name, data, **kwargs):
        return self.table_outcome(verdict, '--lvf-table', name, data, **kwargs)

    def with_input(self, flag, text):
        args = self.args()
        self.path(args, flag).write_text(text)
        return args

    def with_spef(self, text):
        return self.with_input('--spef', text)

    def valid(self, record):
        self.assertEqual(validate_receipt(record), record)
        return record

    def outcome(self, verdict, *argv, msg=None):
        """Run the probe, require this verdict with its exit code, and return the receipt."""
        code, record = run(*argv)
        self.assertEqual((code, record['verdict']), (EXIT[verdict], verdict), (msg, record))
        return record

    def rejects(self, call, *args, match='', msg=None, **kwargs):
        with self.assertRaisesRegex(probe.AuditError, match, msg=msg):
            call(*args, **kwargs)

    def refuses(self, text, **kwargs):
        self.rejects(probe.rewrite_spef, text, **kwargs)

    def summary_contains(self, text, verdict, *argv, msg=None):
        self.assertIn(text, self.outcome(verdict, *argv, msg=msg)['summary'])

    def edited_summary(self, flag, old, new, expected, *, msg=None):
        record = self.outcome('FAIL', *self.edited(flag, old, new), msg=msg)
        self.assertIn(expected, record['summary'])
        return record

    def pins(self, record, **expected):
        for name, value in expected.items():
            self.assertAlmostEqual(record['metrics'][name], value, delta=1e-3, msg=name)

    def same(self, metrics, reference, names, delta, msg=None):
        for name in names.split():
            self.assertAlmostEqual(metrics[name], reference[name], delta=delta, msg=(msg, name))

    def baseline_metrics(self):
        return run(*self.args())[1]['metrics']

    def flow_like(self, alone, args, msg=None):
        """PASS with all four resistors and the same shifts and arrival as the unedited flow metrics `alone`."""
        record = self.outcome('PASS', *args, msg=msg)
        self.assertEqual(record['metrics']['spef_resistors'], 4)
        self.same(record['metrics'], alone, FLOW, delta=1e-9, msg=msg)

    @contextlib.contextmanager
    def sta_logs(self, change):
        """Hand change(work, name, log) every OpenSTA log and time with whatever it returns."""
        real = probe.run_sta
        with mock.patch.object(probe, 'run_sta', lambda work, name, script: change(work, name, real(work, name, script))):
            yield

    def sigma_flow_passes(self, old, new):
        """A respelled sigma library still passes with the calibrated sigma shift."""
        self.pins(self.outcome('PASS', *self.edited('--lib', old, new)), delta_lvf_ps=36.742359)

    def table_code(self, kind, name, data):
        return self.table_run(f'--{kind}-table', name, data)[0]

    def si_code(self, lanes, **extra):
        return self.table_code('si', 'd.json', dict(proof({'lanes': lanes}), **extra))

    def control_outcome(self, verdict, kind, file, row, name, expected, observed):
        data = self.table_control(row, name, expected, observed)
        return self.table_outcome(verdict, f'--{kind}-table', file, data, msg=(name, expected))

    def table_control(self, row, name, expected, observed, **change):
        data = proof(row)
        data['negative_controls'][REQUIRED.index(name)] = control(name, expected, observed, **change)
        return data

    def rejected_spef_edits(self, *cases, text=FIXTURE_SPEF, count=-1, match=''):
        for old, new in cases:
            with self.subTest(original=old, replacement=new):
                self.refuses(text.replace(old, new, count), match=match, msg=new)

    def check_rewrites(self, text, reference, msg, *, stats_only=False):
        for options in REWRITES:
            observed, expected = (probe.rewrite_spef(body, **options) for body in (text, reference))
            self.assertEqual(observed[1] if stats_only else observed, expected[1] if stats_only else expected,
                             (msg, options))

    def two_endpoint_flow(self):
        """The calibration chain a -> y next to an independent path b -> z whose output delay makes z the worst-slack
        endpoint in the baseline and y the worst-slack endpoint once every wire resistance is 1.3x."""
        args = self.args()
        extra = ('*D_NET b 0.010\n*CONN\n*P b I\n*I u4:A I\n*CAP\n1 b 0.005\n2 u4:A 0.005\n*RES\n1 b u4:A 400\n*END\n'
                 '*D_NET z 0.010\n*CONN\n*I u4:Y O\n*P z O\n*CAP\n1 u4:Y 0.005\n2 z 0.005\n*RES\n1 u4:Y z 400\n*END\n')
        self.edit(args, '--netlist', 'input a, output y', 'input a, input b, output y, output z')
        self.edit(args, '--netlist', 'endmodule', 'INV_X1 u4(.A(b), .Y(z));\nendmodule')
        spef_path = self.path(args, '--spef')
        spef_path.write_text(spef_path.read_text() + extra)
        sdc = self.path(args, '--sdc')
        sdc.write_text(sdc.read_text() + 'set_input_delay 0 -clock ck [get_ports b]\n'
                       'set_output_delay 0.14 -clock ck [get_ports z]\nset_load 0.002 [get_ports z]\n')
        return args, spef_path

    def worst_endpoint(self, args, spef, scale):
        """Endpoint of the first (worst-slack) path OpenSTA reports for the SPEF scaled by `scale`."""
        scaled = self.tmp / f'scaled{scale}.spef'
        scaled.write_text(probe.rewrite_spef(spef.read_text(), res_scale=scale)[0])
        names = {k: str(Path(args[args.index(f'--{k}') + 1])) for k in ('netlist', 'lib', 'sdc')}
        log = probe.run_sta(self.tmp, f'worst{scale}', probe.sta_script(dict(names, top='chain3'), spef=str(scaled)))
        return probe.timed_paths(log)[0][0][1]

    def edit(self, args, flag, old, new):
        path = self.path(args, flag)
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def reciprocal_spef(self, value, header):
        return spef(RECIPROCAL_CAP, f'3 u2:Y u1:Y {value}').replace('*D_NET n2 0.040', f'*D_NET n2 {header}')

    def mapped_spef(self, forward='*1:Y *2:Y', reverse='*2:Y *1:Y'):
        text = spef('*D_NET a ', '*NAME_MAP\n*1 u1\n*2 u2\n*D_NET a ', 1)
        return text.replace('3 u1:Y u2:Y', f'3 {forward}').replace('3 u2:Y u1:Y', f'3 {reverse}')

    def delimited_spef(self, delimiter):
        text = re.sub(r'(u\d):([AY])', lambda m: m.group(1) + delimiter + m.group(2), FIXTURE_SPEF)
        text = text.replace('*DELIMITER :', f'*DELIMITER {delimiter}')
        text = text.replace('*D_NET a ', '*NAME_MAP\n*1 u1\n*2 u2\n*D_NET a ', 1)
        return text.replace(f'3 u1{delimiter}Y u2{delimiter}Y', f'3 *1{delimiter}Y *2{delimiter}Y')

    def zero_ohm_spef(self, split):
        """n1:1 is joined to u1:Y by a 0 ohm resistor; split halves the u1:Y–u2:Y mutual over both aliases."""
        if not split:
            return FIXTURE_SPEF
        return spef_edits(('1 u1:Y u2:A 800\n', '1 u1:Y u2:A 800\n2 n1:1 u1:Y 0\n'),
            ('3 u1:Y u2:Y 0.015\n', '3 u1:Y u2:Y 0.015\n5 n1:1 u2:Y 0.015\n'),
            ('3 u2:Y u1:Y 0.015\n', '3 u2:Y u1:Y 0.015\n5 u2:Y n1:1 0.015\n'),
            *((f'*D_NET {net} 0.040', f'*D_NET {net} 0.055') for net in ('n1', 'n2')))

    def collapsed_spef(self):
        return spef_edits(*((f'3 {ends} 0.015', f'3 {ends} 0.030') for ends in ('u1:Y u2:Y', 'u2:Y u1:Y')),
            *((f'*D_NET {net} 0.040', f'*D_NET {net} 0.055') for net in ('n1', 'n2')))

    def triplet_coupling(self, n1='0.010:0.040:0.040', n2='0.010:0.040:0.040', first='0.0', last='0.015'):
        text = spef('*D_NET n1 0.040', f'*D_NET n1 {n1}').replace('*D_NET n2 0.040', f'*D_NET n2 {n2}')
        return text.replace(' 0.015\n', f' {first}:0.015:{last}\n')

    def joined_res(self, net, anchor):
        """Net `a` or `y` with its *RES row as separate lines and joined onto the end of the previous line.

        anchor 'cap' joins behind the last *CAP row (OpenSTA reads it); 'conn' moves *RES behind the *D_NET / *P line,
        an order only the audit's own reader takes.
        """
        text = FIXTURE_SPEF
        row = '1 a u1:A 400' if net == 'a' else '1 u3:Y y 400'
        if anchor == 'cap':
            last = '2 u1:A 0.005' if net == 'a' else '2 y 0.005'
            return text, text.replace(f'{last}\n*RES\n{row}\n', f'{last} *RES {row}\n')
        head = '*D_NET a 0.010\n' if net == 'a' else '*P y O\n'
        text = text.replace(f'*RES\n{row}\n', '')
        return text.replace(head, f'{head}*RES\n{row}\n'), text.replace(head, f'{head.rstrip()} *RES {row}\n')

    def quoted_program(self, text):
        return spef(PROGRAM, f'*PROGRAM "{text}"')

    HIDDEN = '*D_NET example 0 *RES 1 node1 node2 400 *END'

    HEADERS = ('*PROGRAM "tool line one\n%s\nline three"' % HIDDEN, '*PROGRAM "sta-audit" /* %s */' % HIDDEN,
               '*PROGRAM "sta-audit" /* line one\n%s\nline three */' % HIDDEN, '*PROGRAM "a \\" b\n*RES 1 x y 9 \\" c"')

    SPLIT_COMMENT = '/*\n' + HIDDEN + '\n*/'

    def three_ways(self, text):
        """Return the base, 1.3x and no-coupling rewrites of text, each with its statistics."""
        return [probe.rewrite_spef(text, **kwargs) for kwargs in REWRITES]

    def staged_base(self, text, msg=None):
        record, staged = self.staged_run('PASS', text, msg=msg)
        self.assertEqual(staged['base.spef'], text, msg)
        return record, staged

    def staged_run(self, verdict, text, msg=None):
        """Run the flow on bytes-exact caller SPEF text; return (record, the SPEF files staged for OpenSTA)."""
        args = self.args()
        self.path(args, '--spef').write_bytes(text.encode('utf-8'))
        staged = {}

        def spy(work, name, log):
            staged.update((p.name, p.read_bytes().decode('utf-8')) for p in Path(work).glob('*.spef'))
            return log
        with self.sta_logs(spy):
            return self.outcome(verdict, *args, msg=msg), staged

    TRIPLETS = (  # (compact row, spaced and commented spellings of the same row)
        ('1 a u1:A 400', ('1 a u1:A 1200:800:400', '1 a u1:A 1200 : 800 : 400', '1 a u1:A 1200 /* lane\n separator */\n : 800 : 400',
                          '1 a u1:A 1200\n:800 :\n400', '1 a u1:A 1200: 800 :400')),
        ('1 a 0.005', ('1 a 0.005:0.005:0.005', '1 a 0.005 : 0.005 : 0.005', '1 a 0.005 // g\n : 0.005 /* h */ : 0.005')),
        (MUTUAL_CAP, ('3 u1:Y u2:Y 0.015:0.015:0.015', '3 u1:Y u2:Y 0.015 /* first corner */\n : 0.015 : 0.015')))

    PENDING = (  # (record, the same record on one line, spread so that a required value waits on a later line)
        ('*D_NET n1 0.040', '*D_NET n1 /* lead */ 0.040 : /* typ */ 0.040 : 0.040',
         '*D_NET n1 /* lead */\n0.040 : /* typ */ 0.040 : 0.040'),
        ('*P a I', '*P a I *L /* lead */ 0.005 : /* typ */ 0.005 : 0.005',
         '*P a I *L /* lead */\n0.005 : /* typ */ 0.005 : 0.005'))

    def rich_spef(self):
        """The calibration SPEF with a name map (partly used, partly literal names), ports and pin attributes."""
        text = FIXTURE_SPEF
        for old, new in (('*D_NET a 0.010', '*NAME_MAP\n*1 u1\n*2 u2\n*POWER_NETS VDD\n*PORTS\na I *L 0.0\ny O *C 1.0 2.0\n'
                                            '*D_NET a 0.010 *V 100'),
                         ('*P a I\n', '*P a I *C 0.0 1.0 *L 0.005 : 0.005 : 0.005 *S 0.1 0.2\n'),
                         ('*I u3:A I\n', '*I u3:A I *L 0.0 *D INV_X1\n'), (MUTUAL_CAP, '3 *1:Y *2:Y 0.015'),
                         ('1 u1:Y u2:A 800\n*END', '1 u1:Y u2:A 800 : 800 : 800\n*INDUC\n1 u1:Y u2:A 0.001\n*END')):
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        return text

    def reading(self, text):
        """What the reader makes of text: the statistics and tokens of the base, 1.3x and no-coupling copies."""
        return [(stats, [str(t) for record in probe.records(body) for t in probe.lex(record)[0]])
                for body, stats in self.three_ways(text)]

    SEPARATORS = ('\n', ' /* c */\r\n', ' // c\n')

    RECORD_KINDS = (  # one record of each kind in rich_spef, for the full three-file rewrite
        '*DELIMITER :', '*C_UNIT 1 PF', '*1 u1', 'a I *L 0.0', '*D_NET n1 0.040',
        '*P a I *C 0.0 1.0 *L 0.005 : 0.005 : 0.005 *S 0.1 0.2', '*I u3:A I *L 0.0 *D INV_X1', '1 a 0.005',
        '3 *1:Y *2:Y 0.015', '1 u1:Y u2:A 800 : 800 : 800', '1 u1:Y u2:A 0.001')

    OPTIONAL_TAIL = re.compile(  # start of a rich_spef line up to a break that may end the record early
        r'\*(SPEF|DESIGN|DATE|VENDOR|PROGRAM|VERSION|DESIGN_FLOW|DIVIDER|BUS_DELIMITER|POWER_NETS)\b'  # not read
        r'|[ay]\b|\*D_NET \S+ \S+|\*[PI] \S+ [IO]\b')  # a *PORTS entry, or attributes after the required tokens

    def logical(self, text):
        """The tokens of each logical record: all that rewrite_spef validates, counts and rewrites."""
        return [tokens for tokens in ([str(t) for t in probe.lex(r)[0]] for r in probe.records(text)) if tokens]


class StaAuditTests(StaAuditCase):
    def test_perturbed_report_without_the_baseline_path_is_inconclusive(self):
        base = ('ZPSA_PATHS\nStartpoint: a\nEndpoint: y\n   0.0 0.0 v a (in)\n   0.1 0.1 ^ y (out)\n'
                '   0.1   data arrival time\n')
        other = base.replace('Endpoint: y', 'Endpoint: z').replace('0.1   data', '0.3   data')
        ref, shifted = probe.timed_paths(base), probe.timed_paths(base + other)
        self.assertEqual(probe.matched_arrival_ps(shifted, ref[0][0]), 100.0)
        self.assertIsNone(probe.matched_arrival_ps(probe.timed_paths(other), ref[0][0]))
        self.assertIsNone(probe.matched_arrival_ps(probe.timed_paths(base + base), ref[0][0]))
        self.assertEqual(probe.judge(None, True, '')[0], 'INCONCLUSIVE')

    def test_negative_sigma_is_rejected(self):
        for value in ('-0.005', '-1e-30'):
            self.rejects(probe.liberty_sigma, sigma_lib(f'values ("{value}");'), zero=True, msg=value)
        self.rejects(probe.liberty_sigma, sigma_lib('values ("0.005, -0.005");'))
        self.assertEqual(probe.liberty_sigma(FIXTURE_LIB.replace('0.005', '-0.0'))[1:], (0, 2))

    def test_signed_spef_record_indices_are_scaled_like_plain_ones(self):
        plain, plain_stats = probe.rewrite_spef(FIXTURE_SPEF, res_scale=1.3)
        signed, signed_stats = probe.rewrite_spef(spef(CHAIN_RESISTOR, '+1 u1:Y u2:A 800'), res_scale=1.3)
        self.assertIn('+1 u1:Y u2:A 1040.0', signed)
        self.assertEqual(signed_stats, plain_stats)
        self.assertEqual(signed_stats['resistors'], 4)
        self.assertEqual(signed.replace('+1 u1:Y', '1 u1:Y'), plain)
        # A signed index in *CAP and *INDUC is parsed too; dropping coupling renumbers the surviving rows.
        caps = FIXTURE_SPEF.replace(MUTUAL_CAP, '+3 u1:Y u2:Y 0.015').replace('2 u2:A 0.005', '+2 u2:A 0.005')
        self.assertEqual(probe.rewrite_spef(caps, drop_coupling=True)[1]['coupling_caps'], 2)
        self.refuses(FIXTURE_SPEF.replace('*RES\n1 u1:Y u2:A 800', '*INDUC\n+1 u1:Y u2:A 1e309\n*RES\n1 u1:Y u2:A 800'))
        # Any other row inside *RES, *CAP or *INDUC is never copied unperturbed.
        for index in ('-1', '1.5', 'x1', '++1', '*FOO 1'):
            row = f'{index} u1:Y u2:A 800'
            self.refuses(spef(CHAIN_RESISTOR, row, 1), res_scale=1.3, msg=row)
        self.refuses(spef('2 u2:A 0.005', '*2 u2:A 0.005', 1), res_scale=1.3, msg='*2 u2:A 0.005')
        self.refuses(FIXTURE_SPEF.replace('*END\n*D_NET n1', '*INDUC\nL1 u1:Y u2:A 1\n*END\n*D_NET n1', 1))

    def test_a_missing_companion_table_never_masks_a_failing_table(self):
        failing = {'lvf': self.table('bad_lvf.json', proof(lvf_row(delay_sigma_ps=50.0))),
                   'si': self.table('bad_si.json', proof({'lanes': [lane(1.0)] * 7}))}
        missing = str(self.tmp / 'missing.json')
        for bad, flag, other in (('lvf', '--lvf-table', '--si-table'), ('si', '--si-table', '--lvf-table')):
            record = self.valid(self.outcome('FAIL', flag, failing[bad], other, missing, msg=bad))
            order = {'lvf': 'si', 'si': 'lvf'}
            self.assertIn(f'{bad} row 0', record['summary'])
            self.assertIn(f'{order[bad]}: unreadable input', record['summary'])
            seen = self.controls(record)
            self.assertEqual((seen[f'{bad}_table'], seen[f'{order[bad]}_table']), ('FAIL', 'UNSUPPORTED'))
        # With no other table to judge, a lone unreadable table is still UNSUPPORTED, and two unreadable ones too.
        self.assertEqual(run('--lvf-table', missing)[0], 2)
        self.outcome('UNSUPPORTED', '--lvf-table', missing, '--si-table', missing)

    def test_spef_rewrite_consistency_and_finite_guard(self):
        uncoupled, stats = probe.rewrite_spef(FIXTURE_SPEF, drop_coupling=True)
        self.assertEqual(stats['coupling_caps'], 2)
        self.assertNotIn(' u1:Y 0.015', uncoupled)
        self.assertIn('*D_NET n1 0.01', uncoupled)
        scaled, stats = probe.rewrite_spef(FIXTURE_SPEF, res_scale=1.3)
        self.assertEqual(stats['resistors'], 4)
        self.assertIn('1 u1:Y u2:A 1040.0', scaled)
        self.assertEqual(probe.rewrite_spef(uncoupled)[1]['coupling_caps'], 0)
        self.refuses(FIXTURE_SPEF.replace('1 a u1:A 400', '1 a u1:A nan'))
        self.assertEqual(probe.liberty_sigma(FIXTURE_LIB)[1], 2)
        zeroed = probe.liberty_sigma(FIXTURE_LIB, zero=True)[0]
        self.assertEqual(probe.liberty_sigma(zeroed)[1], 0)
        self.assertIn('cell_rise (dly) { values ("0.050, 0.150"', zeroed)

    def test_waveform_purge(self):
        (self.tmp / 'a.raw').write_bytes(b'x' * 8)
        (self.tmp / 'sub').mkdir()
        (self.tmp / 'sub/b.dat').write_bytes(b'y')
        self.assertEqual(probe.purge_waveforms(self.tmp), 0)
        self.assertEqual(list(self.tmp.rglob('*.raw')) + list(self.tmp.rglob('*.dat')), [])

    def test_lvf_table_accept_and_reject(self):
        self.assertEqual(self.table_code('lvf', 'good.json', proof(lvf_row())), 0)
        bad = (dict(delay_sigma_ps=0.0, stage_sigma_ps=[0.0]), dict(delay_sigma_ps=True),
               dict(early_sigma_ps=-0.1), dict(late_sigma_ps='1'), dict(zero_variation_sigma_ps=2e-6),
               dict(pmos_polarity_ps_per_sigma=-0.8), dict(delay_sigma_ps=9.0), dict(stage_sigma_ps=[]),
               dict(delay_sigma_ps=1e999), dict(zero_variation_sigma_ps=-1.0),
               dict(delay_sigma_ps=5.0, stage_sigma_ps=[1e308]), dict(stage_sigma_ps=[10 ** 401]))
        for change in bad:
            self.valid(self.lvf_outcome('FAIL', 'bad.json', proof(lvf_row(**change)), msg=change))
        for name, text, code in (('nan.json', json.dumps(proof(lvf_row())).replace('5.0', 'NaN'), 1),
                                 ('empty.json', {'rows': []}, 2)):
            with self.subTest(table=name):
                self.assertEqual(self.table_code('lvf', name, text), code)
        self.assertEqual(run('--lvf-table', str(self.tmp / 'missing.json'))[0], 2)
        huge = '{"rows": [{"early_sigma_ps": 1' + '0' * 400 + '}]}'
        self.assertEqual(self.table_code('lvf', 'huge.json', huge), 1)

    def test_si_table_closed_form_bound(self):
        lanes = si_row()['lanes']
        self.table_outcome('PASS', '--si-table', 'si.json', proof({'lanes': lanes}))
        slow = [dict(l) for l in lanes]
        slow[5]['delay_ps'] *= 1.2
        self.assertEqual(self.table_code('si', 'slow.json', proof({'lanes': slow})), 1)
        self.assertEqual(self.table_code('si', 'few.json', proof({'lanes': lanes[:6]})), 1)
        free = [lane(k, c_couple_ff=0.0, delay_ps=4.0) for k in (1.0,) * 7]
        self.table_outcome('UNSUPPORTED', '--si-table', 'free.json', proof({'lanes': free}))
        # Outside the switching window the lane sees a quiet aggressor (k=1), so k=2 delay is not allowed.
        quiet = [lane(2.0, aligned=False)] + lanes[1:]
        self.assertEqual(self.table_code('si', 'quiet.json', proof({'lanes': quiet})), 1)

    def test_cli_contract(self):
        for argv in ((), ('--netlist', 'x.v'), ('--self-calibrate', '--lvf-table', 'x.json'), ('--bogus',)):
            self.assertEqual(run(*argv)[0], 2, argv)
        args = self.args()
        args[args.index('--spef') + 1] = str(self.tmp / 'missing.spef')
        record = self.outcome('UNSUPPORTED', *args)
        self.assertEqual(record['metrics']['waveform_bytes_retained'], 0)
        self.assertTrue(all(math.isfinite(v) for v in record['metrics'].values()))

    def test_annotation_counter(self):
        self.assertEqual(probe.unannotated('ZPSA_ANNOTATION\nFound 0 unannotated drivers.\n'
                                           'Found 1 partially unannotated drivers.\nZPSA_PATHS'), 1)
        self.rejects(probe.unannotated, 'ZPSA_ANNOTATION\nZPSA_PATHS')

    def test_spef_rewrite_totals_indices_and_values(self):
        head = '*SPEF "x"\n'
        reciprocal = (head + '*D_NET a 0.3\n*CONN\n*I u:Y O\n*CAP\n1 u:Y v:A 0.1\n2 u:Y w:A 0.2\n*RES\n*END\n'
                      '*D_NET b 0.3\n*CONN\n*I v:A I\n*I w:A I\n*CAP\n1 v:A u:Y 0.1\n2 w:A u:Y 0.2\n*RES\n*END\n')
        text, stats = probe.rewrite_spef(reciprocal, drop_coupling=True)
        self.assertEqual(stats['coupling_caps'], 2)
        self.assertEqual([l for l in text.splitlines() if l.startswith('*D_NET')], ['*D_NET a 0.0', '*D_NET b 0.0'])
        scalar_total = (head + '*D_NET a 0.025 // keep\n*CAP\n1 u:Y 0.005\n2 u:Y v:A 0.015:0.015:0.015\n'
                        '3 u:A 0.005\n*RES\n*END\n*D_NET b 0.02\n*CAP\n1 v:A 0.005\n2 v:A u:Y 0.015\n*END\n'
                        '*D_NET c 0.01 // untouched\n*CAP\n1 x:A 0.01\n*END\n')
        text, _ = probe.rewrite_spef(scalar_total, drop_coupling=True)
        lines = text.splitlines()
        self.assertIn('*D_NET a 0.01:0.01:0.01 // keep', lines)
        self.assertIn('2 u:A 0.005', lines)
        self.assertNotIn('u:Y v:A', text)
        self.assertIn('*D_NET c 0.01 // untouched', lines)
        self.assertEqual(probe.rewrite_spef(scalar_total)[0], scalar_total)
        for bad in ('1e309', '-0.1'):
            self.refuses(scalar_total.replace('1 u:Y 0.005', f'1 u:Y {bad}'), msg=bad)
        self.refuses('*SPEF "x"\n')
        self.refuses(scalar_total.replace('*D_NET a 0.025', '*D_NET a 0.01'), drop_coupling=True)

    def test_nonfinite_ground_cap_fails_through_the_cli(self):
        for bad in ('1e309', '-0.005'):
            self.edited_spef('FAIL', '1 a 0.005', f'1 a {bad}', msg=bad)

    def test_si_switching_response_direction(self):
        self.assertEqual(self.si_code(si_row()['lanes']), 0)
        inverted = [lane(0.0, delay_ps=4.0), lane(0.5, delay_ps=3.5), lane(1.0, delay_ps=3.0),
                    lane(1.0, delay_ps=3.0), lane(1.5, delay_ps=2.5), lane(2.0, delay_ps=2.0), lane(2.0, delay_ps=2.0)]
        self.assertEqual(self.si_code(inverted), 1)
        self.assertEqual(self.si_code([lane(k, delay_ps=4.0) for k in GOOD_LANES]), 1)
        self.assertEqual(self.si_code([lane(2.0)] * 7), 1)
        huge = [lane(k, c_ground_ff=1e308, c_couple_ff=1e308, delay_ps=1e307) for k in GOOD_LANES]
        self.assertEqual(self.si_code(huge), 1)

    def test_harvested_controls_are_required_and_must_pass(self):
        for kind, row in kind_rows():
            flag = f'--{kind}-table'
            self.assertEqual(self.table_run(flag, 'ok.json', proof(row))[0], 0, kind)
            self.table_outcome('UNSUPPORTED', flag, 'none.json', proof(row, controls=False), msg=kind)
            failed = proof(row)
            failed['negative_controls'] = [control('c', 'FAIL', 'PASS', passed=False)]
            self.table_outcome('FAIL', flag, 'failed.json', failed, msg=kind)
            lie = proof(row)
            lie['negative_controls'][0].update(observed='PASS', passed=True)
            self.assertEqual(self.table_run(flag, 'lie.json', lie)[0], 1, kind)
            record = self.table_run(flag, 'ok.json', proof(row))[1]
            self.assertIn(f'{kind}:zero_variation', self.controls(record))
            self.assertEqual(record['metrics']['waveform_bytes_retained'], 0)

    def test_malformed_rows_and_failure_precedence(self):
        self.assertEqual(self.table_code('si', 'null.json', proof(None)), 1)
        self.assertEqual(self.table_code('lvf', 'str.json', proof('x')), 1)
        free = {'lanes': [lane(1.0, c_couple_ff=0.0, delay_ps=4.0)] * 7}
        self.table_outcome('FAIL', '--si-table', 'mix.json', proof(free, {'lanes': []}))
        self.assertEqual(self.table_code('si', 'dup.json', '{"rows": [], "rows": []}'), 1)

    def test_path_and_option_guards_exit_2(self):
        args, good = self.args(), self.table('good.json', proof(lvf_row()))
        link = self.tmp / 'link.json'
        link.symlink_to(good)
        self.assertEqual(run('--lvf-table', str(link))[0], 2)
        (self.tmp / 'link.spef').symlink_to(self.path(args, '--spef'))
        self.assertEqual(run(*self.replace_arg(args, '--spef', str(self.tmp / 'link.spef')))[0], 2)
        target = self.tmp / 'target.json'
        target.write_text('keep')
        (self.tmp / 'out.json').symlink_to(target)
        self.assertEqual(run('--lvf-table', good, '--out', str(self.tmp / 'out.json'))[0], 2)
        self.assertEqual(target.read_text(), 'keep')
        for extra in (('--out', str(self.tmp / 'no/out.json')), ('--out', str(self.tmp / 'out.dat')),
                      ('--pocv-lib', 'x.lib'), ('--no-read-spef',)):
            self.assertEqual(run('--lvf-table', good, *extra)[0], 2, extra)
        self.assertEqual(run('--self-calibrate', '--pocv-lib', 'x.lib')[0], 2)
        self.assertEqual([p for p in self.tmp.iterdir() if p.suffix in ('.raw', '.dat')], [])

    def test_read_spef_uses_explicit_full_coupling_factor(self):
        script = probe.sta_script(dict(lib='l', netlist='n', top='t', sdc='s'), spef='x.spef')
        self.assertIn('read_spef -coupling_reduction_factor 1.0 x.spef', script)
        self.assertLess(script.index('read_sdc'), script.index('set_cmd_units'))

    def test_spef_charge_consistency_units_and_number_format(self):
        head = '*SPEF "x"\n'
        for drop in (False, True):
            self.refuses(spef('*D_NET n1 0.040', '*D_NET n1 0.050'), drop_coupling=drop, match='Charge total')
        mixed = head + '*D_NET a 0.040\n*CAP\n1 u:Y 0.010\n2 u:Y v:A 0.010:0.015:0.018\n*END\n'
        self.refuses(mixed, drop_coupling=True, match='Charge total')
        fixed = mixed.replace('*D_NET a 0.040', '*D_NET a 0.020:0.025:0.028') + (
            '*D_NET b 0.010:0.015:0.018\n*CONN\n*I v:A I\n*CAP\n1 v:A u:Y 0.010:0.015:0.018\n*END\n')
        self.assertIn('*D_NET a 0.01:0.01:0.01', probe.rewrite_spef(fixed, drop_coupling=True)[0])
        # The serializer rounds totals and entries independently.
        for total, mutual in (('0.30000000000000004', '0.2'), ('0.8', '0.7')):
            rounded = (head + f'*D_NET a {total}\n*CONN\n*I u:Y O\n*CAP\n1 u:Y v:A 0.1\n2 u:Y w:A {mutual}\n*END\n'
                       f'*D_NET b {total}\n*CONN\n*I v:A I\n*I w:A I\n*CAP\n1 v:A u:Y 0.1\n2 w:A u:Y {mutual}\n*END\n')
            self.assertIn('*D_NET a 0.0\n', probe.rewrite_spef(rounded, drop_coupling=True)[0])
        for unit in ('1e309', '0', '-1', 'nan', '1:2:3'):
            self.refuses(spef('*L_UNIT 1 HENRY', f'*L_UNIT {unit} HENRY'), msg=unit)
        text = probe.rewrite_spef(micro_ohm_spef(FIXTURE_SPEF), res_scale=1.3)[0]
        self.assertIn('1 u1:Y u2:A 1040000000.0', text)
        self.assertIsNone(re.search(r'(?m)^1 \S+ \S+ \d+$', text))

    def test_liberty_comments_strings_and_plain_attributes_are_not_sigma_groups(self):
        plain = re.sub(r'\s*ocv_sigma_cell_\w+ \(scalar\)[^\n]*', '', FIXTURE_LIB)
        self.assertEqual(probe.liberty_sigma(plain)[1:], (0, 0))
        decoy = plain.replace('        cell_rise (dly)', '        /* ocv_sigma_cell_rise (scalar) { values (\"0.9\"); } */\n        cell_rise (dly)')
        decoy = decoy.replace('        cell_fall (dly)', '        // ocv_sigma_cell_fall (scalar)\n        cell_fall (dly)')
        decoy = decoy.replace('timing () {', 'timing () { comment : "ocv_sigma_cell_rise (x) {"; ocv_sigma_cell_fall (a);')
        for text in (decoy, decoy.replace('//', '/*') .replace('(scalar)\n', '(scalar) */\n')):
            result = probe.liberty_sigma(text, zero=True)
            self.assertEqual(result[1:], (0, 0))
            self.assertEqual(result[0], text, 'nominal tables must survive byte for byte')
        real = sigma_lib('values ("0.005" /* 9 { */);', 1)
        zeroed, nonzero, values = probe.liberty_sigma(real, zero=True)
        self.assertEqual((nonzero, values), (2, 2))
        self.assertIn('values ("0" /* 9 { */);', zeroed)
        self.rejects(probe.liberty_sigma, real + '/* open')

    def test_si_flat_and_one_sided_responses_are_rejected(self):
        self.assertEqual(self.si_code(si_row()['lanes']), 0)
        self.assertEqual(self.si_code([lane(k, r_ohm=0.0, delay_ps=0.0) for k in GOOD_LANES]), 1)
        self.assertEqual(self.si_code([lane(0.0, delay_ps=4.0)] * 3 + [lane(1.0, delay_ps=8.0)] * 4), 1)
        other = dict(c_ground_ff=7.0)
        mixed = [lane(0.0), lane(1.0), lane(2.0)] + [lane(k, delay_ps=0.0, **other) for k in (0.0, 1.0, 1.5, 2.0)]
        self.assertEqual(self.si_code(mixed), 1)
        self.assertEqual(self.si_code([lane(k, aligned=False, delay_ps=4.0) if k == 1.0 else lane(k) for k in GOOD_LANES]), 0)
        self.assertEqual(self.si_code([lane(1.0, aligned=False)] * 7), 1)

    def test_lvf_positive_path_sigma_needs_positive_stage_variation(self):
        for stages in ([0.0, 0.0], [0.0]):
            row = lvf_row(delay_sigma_ps=5e-10, stage_sigma_ps=stages)
            self.assertIn('all zero', self.lvf_outcome('FAIL', 'z.json', proof(row), msg=stages)['summary'])

    def test_producer_envelope_failure_and_nonfinite_metrics(self):
        for kind, row in kind_rows():
            flag = f'--{kind}-table'
            envelope = probe.receipt('producer', 'PASS', 'ok', {'delta_ps': 1.0}, [(c, 'FAIL', 'FAIL') for c in REQUIRED])
            self.assertEqual(self.table_run(flag, 'ok.json', dict(envelope, rows=[row]))[0], 0, kind)
            failed = probe.receipt('producer', 'FAIL', 'bad', {}, [(c, 'FAIL', 'FAIL') for c in REQUIRED])
            record = self.table_outcome('FAIL', flag, 'fail.json', dict(failed, rows=[row]), msg=kind)
            self.assertIn('producer verdict is FAIL', record['summary'])
            for text in ('{"rows": [], "metrics": {"x": 1e309}}', '{"rows": [], "metrics": {"x": 1e999}}'):
                self.assertEqual(self.table_run(flag, 'inf.json', text)[0], 1, text)
            for extra in ({'verdict': 'MAYBE'}, {'verdict': 7}, {'metrics': {'x': True}}, {'metrics': []},
                          {'metrics': {'x': {'lower': 2, 'upper': 1}}}, {'case_id': 'only'}):
                self.assertEqual(self.table_run(flag, 'bad.json', dict(proof(row), **extra))[0], 1, extra)
            self.assertEqual(self.table_run(flag, 'inc.json', dict(proof(row), verdict='INCONCLUSIVE'))[0], 2, kind)

    def test_numeric_controls_and_failure_precedence_without_rows(self):
        numeric = proof(lvf_row())
        numeric['negative_controls'] += [control('n', 0, 0), control('t', 'PASS', 'pass'),
                                         dict(control_id='i', expected=dict(lower=4, upper=6), observed=5, passed=True)]
        record = self.valid(self.lvf_outcome('PASS', 'num.json', numeric))
        for bad in (dict(expected=0, observed=1, passed=True), dict(expected=0, observed=0, passed=False),
                    dict(expected=None, observed=0, passed=True), dict(expected=True, observed=True, passed=True),
                    dict(expected=[], observed=[], passed=True)):
            numeric['negative_controls'] = [dict(control_id='n', **bad)]
            self.assertEqual(self.table_code('lvf', 'num.json', numeric), 1, bad)
        numeric['negative_controls'] = [control('t', 'same', 'same')]
        self.assertEqual(self.table_code('lvf', 'num.json', numeric), 1)
        failed = {'rows': [], 'negative_controls': [control('c', 'FAIL', 'PASS', passed=False)]}
        self.lvf_outcome('FAIL', 'norows.json', failed)
        self.lvf_outcome('UNSUPPORTED', 'norows.json', {'rows': []})

    def test_out_path_and_empty_option_guards(self):
        path = Path(self.table('good.json', proof(lvf_row())))
        argv, original = ('--lvf-table', str(path)), path.read_text()
        hard = self.tmp / 'hard.json'
        for output in (path, hard):
            if output == hard:
                hard.hardlink_to(path)
            self.assertEqual(run(*argv, '--out', str(output))[0], 2)
            self.assertEqual(path.read_text(), original)
        for name in ('raw', '.raw', '.dat', 'x.RAW', 'dat', 'a.dat'):
            self.assertEqual(run(*argv, '--out', str(self.tmp / name))[0], 0 if name in ('raw', 'dat') else 2, name)
        self.assertEqual(list(self.tmp.glob('*.raw')) + list(self.tmp.glob('*.dat')), [])
        for flag in ('--out', '--pocv-lib', '--netlist', '--si-table', '--lvf-table', '--top'):
            for empty in ('', '  '):
                self.assertEqual(run(*argv, flag, empty)[0], 2, (flag, empty))
        self.assertEqual(run('--lvf-table', '')[0], 2)
        args = self.args()
        for flag in ('--netlist', '--spef', '--lib', '--sdc', '--top'):
            self.assertEqual(run(*self.replace_arg(args, flag, ''))[0], 2, flag)
        self.assertEqual(run(*args, '--pocv-lib', '')[0], 2)

    def test_top_and_suffix_cannot_inject_tcl(self):
        args = self.args()
        args[args.index('--top') + 1] = 'chain3; exit'
        code, record = run(*args)
        self.assertEqual(code, 2)
        self.assertIsNone(record)
        args[args.index('--top') + 1] = 'two words'
        self.assertEqual(run(*args)[0], 2)
        self.rejects(probe.measure, self.tmp, {'metrics': {}, 'controls': {}}, 'n', 's', 'l', 'd', 'a b', None, True)

    def test_spef_nonfinite_induc_and_inconsistent_reciprocal_coupling_are_rejected(self):
        for row in ('1 a u1:A 1e309', '1 a u1:A nan', '1 a u1:A -1', '1 a u1:A'):
            self.refuses(FIXTURE_SPEF.replace('*D_NET n1 0.040', f'*INDUC\n{row}\n*D_NET n1 0.040', 1), msg=row)
        self.refuses(spef('*RES\n1 u1:Y u2:A 800', '*RES\n1 u1:Y u2:A 800 *C 1e309 x'))
        probe.rewrite_spef(FIXTURE_SPEF)
        # Local totals balanced, the two records of one capacitor disagree (0.014 vs 0.015, and 0.030 vs 0.015).
        for value, header in (('0.014', '0.039'), ('0.030', '0.055')):
            for options in ({'drop_coupling': True}, {}):
                self.refuses(self.reciprocal_spef(value, header), msg=value, **options)
        # A mutual capacitor recorded on one net only is valid (OpenSTA reads it); a foreign endpoint is not.
        once = FIXTURE_SPEF.replace('3 u2:Y u1:Y 0.015\n', '').replace('*D_NET n2 0.040', '*D_NET n2 0.025')
        self.assertEqual(probe.rewrite_spef(once)[1]['coupling_caps'], 2)
        dropped = probe.rewrite_spef(once, drop_coupling=True)[0]
        self.assertNotIn('u1:Y u2:Y', dropped)
        self.assertIn('*D_NET n1 0.01\n', dropped)
        self.refuses(FIXTURE_SPEF.replace(MUTUAL_CAP, '3 u1:Y u9:Y 0.015'))

    def test_liberty_sigma_values_are_parsed_completely(self):
        # A missing semicolon before the closing brace still holds a sigma table: both tables are found and zeroed.
        loose = FIXTURE_LIB.replace('values ("0.005"); }', 'values ("0.005") }', 1)
        zeroed, nonzero, values = probe.liberty_sigma(loose, zero=True)
        self.assertEqual((nonzero, values), (2, 2))
        self.assertEqual(probe.liberty_sigma(zeroed)[1:], (0, 2))
        self.assertNotIn('0.005', zeroed)
        for token in ('NaN', 'Inf', '-inf', '1e309', 'x1'):
            self.rejects(probe.liberty_sigma, sigma_lib(f'values ("{token}");'), msg=token)
            extra = f'cell (UNUSED) {{ ocv_sigma_cell_rise (s) {{ values ("{token}"); }} }}\n'
            unused = FIXTURE_LIB.replace('}\n}\n', '}\n}\n' + extra, 1)
            if unused != FIXTURE_LIB:
                self.rejects(probe.liberty_sigma, unused, msg=token)
        self.rejects(probe.liberty_sigma, sigma_lib('values ("0.005", "bad" 7);'))
        self.rejects(probe.liberty_sigma, sigma_lib(''))
        # /* inside a quoted string is not a comment; a real unterminated comment still is.
        quoted = FIXTURE_LIB.replace('delay_model', 'comment : "gain/*load"; delay_model', 1)
        self.assertEqual(probe.liberty_sigma(quoted)[1:], (2, 2))
        self.rejects(probe.liberty_sigma, FIXTURE_LIB + '/* open')
        self.rejects(probe.liberty_sigma, quoted + ' "x" /* open')

    def test_rss_mismatch_is_judged_relative_to_the_path_sigma(self):
        for delay, stages in ((1e-14, [9e-10]), (1e-9, [1e-6]), (5.0, [3.0, 4.1])):
            self.outcome('FAIL', '--lvf-table', self.table('r.json',
                proof(lvf_row(delay_sigma_ps=delay, stage_sigma_ps=stages))), msg=(delay, stages))
        tiny = lvf_row(delay_sigma_ps=5e-9, stage_sigma_ps=[3e-9, 4e-9])
        self.assertEqual(self.table_code('lvf', 'r.json', proof(tiny)), 0)

    def test_first_arrival_line_is_the_path_arrival(self):
        self.assertEqual(probe.late_arrival_ps(arrival_log('0.19')), (190.0, 1))
        for first in ('NaN', 'nan', 'Inf', '-inf', '1e309', 'x'):
            self.rejects(probe.late_arrival_ps, arrival_log(first), msg=first)

    def test_si_extremes_trend_and_edges_are_checked(self):
        mid = (0.5, 0.5, 0.75, 1.0, 1.25, 1.5, 1.5)
        self.assertEqual(self.si_code([lane(k) for k in mid]), 1)  # no k=0 and no k=2 evidence
        flat = dict(c_ground_ff=100.0, c_couple_ff=2.0, r_ohm=800.0)
        for ks, delays in (((0, 0, 0.5, 1, 1.5, 2, 2), (80, 80, 78, 76, 78, 82, 82)),
                           ((0, 0, 0.5, 1, 1.5, 2, 2), (80, 80, 80.8, 81.6, 82.4, 83.2, 83.2))):
            lanes = [lane(float(k), delay_ps=float(d), **flat) for k, d in zip(ks, delays)]
            self.assertEqual(self.si_code(lanes), 1 if delays[0] > delays[3] else 0, delays)
        base = si_row()['lanes']
        self.assertEqual(self.si_code(base), 0)
        for index, change in ((0, dict(aggressor_edge='fall')), (5, dict(aggressor_edge='rise')),
                              (2, dict(aggressor_edge='fall')), (3, dict(aggressor_edge='rise')),
                              (0, dict(victim_edge='quiet')), (0, dict(aggressor_edge='x'))):
            lanes = [dict(l) for l in base]
            lanes[index].update(change)
            self.assertEqual(self.si_code(lanes), 1, change)
        lanes = [dict(l) for l in base]
        del lanes[0]['victim_edge']
        self.assertEqual(self.si_code(lanes), 1)

    def test_unrelated_controls_do_not_satisfy_the_required_ones(self):
        for kind, row in kind_rows():
            data = proof(row)
            data['negative_controls'] = [control('unrelated', 'PASS', 'PASS')]
            record = self.table_outcome('UNSUPPORTED', f'--{kind}-table', 'u.json', data, msg=kind)
            self.assertIn('required controls not recorded', record['summary'])
            data['negative_controls'] += proof(row)['negative_controls'][:1]
            self.assertEqual(self.table_run(f'--{kind}-table', 'u.json', data)[0], 2, kind)

    def test_interval_controls(self):
        for expected, observed, code in ((dict(lower=4, upper=6), 5, 0), (dict(lower=4, upper=6), 7, 1),
                                         (dict(lower=6, upper=4), 5, 1), (dict(lower=4, upper=6), 'x', 1)):
            data = proof(lvf_row())
            data['negative_controls'].append(control('band', expected, observed))
            record = self.table_run('--lvf-table', 'i.json', data)
            self.assertEqual(record[0], code, (expected, observed))
            if not code:
                self.assertEqual(validate_receipt(record[1]), record[1])

    def test_spef_name_map_references_name_the_same_endpoints(self):
        base = probe.rewrite_spef(FIXTURE_SPEF)[1]
        for forward, reverse in (('*1:Y *2:Y', 'u2:Y u1:Y'), ('u1:Y u2:Y', '*2:Y *1:Y'), ('*1:Y *2:Y', '*2:Y *1:Y')):
            text = self.mapped_spef(forward, reverse)
            for kwargs in DROPPING_FIRST:
                out, stats = probe.rewrite_spef(text, **kwargs)
                self.assertEqual(stats['coupling_caps'], base['coupling_caps'], (forward, reverse))
            self.assertIn(f'3 {forward}', probe.rewrite_spef(text, res_scale=1.3)[0])  # original spelling is kept
        # The mapping does not hide a real mismatch or a foreign endpoint.
        self.refuses(self.mapped_spef().replace('3 *2:Y *1:Y 0.015', '3 *2:Y *1:Y 0.014'))
        self.refuses(self.mapped_spef('*1:Y *9:Y', '*2:Y *1:Y'))

    def test_liberty_values_keyword_is_taken_from_code_not_from_strings(self):
        header = re.search(r'ocv_sigma_cell_rise\s*\([^)]*\)\s*\{', FIXTURE_LIB)
        noted = FIXTURE_LIB[:header.end()] + ' comment : "values (documented)";' + FIXTURE_LIB[header.end():]
        self.assertEqual(probe.liberty_sigma(noted)[1:], (2, 2))
        zeroed = probe.liberty_sigma(noted, zero=True)[0]
        self.assertIn('values (documented)', zeroed)
        self.assertEqual(probe.liberty_sigma(zeroed)[1:], (0, 2))
        # A bare scalar argument is a value too: OpenSTA reads it, so it must be counted and zeroed.
        bare = sigma_lib('values (0.005);')
        self.assertEqual(probe.liberty_sigma(bare)[1:], (2, 2))
        zeroed = probe.liberty_sigma(bare, zero=True)[0]
        self.assertEqual(probe.liberty_sigma(zeroed)[1:], (0, 2))
        self.assertNotIn('0.005', zeroed)
        for token in ('NaN', '1e309', 'x1'):
            self.rejects(probe.liberty_sigma, sigma_lib(f'values ({token});'), msg=token)

    def test_primary_arrival_line_must_hold_exactly_one_number(self):
        for first in ('', '0.1 0.2', 'x 0.1'):
            self.rejects(probe.late_arrival_ps, arrival_log(first), msg=first)
        self.rejects(probe.late_arrival_ps, 'ZPSA_PATHS\nStartpoint: a\n   2.00   data required time\n')

    def test_si_victim_edge_is_part_of_the_matched_comparison(self):
        flat = dict(c_ground_ff=100.0, c_couple_ff=2.0, r_ohm=800.0)
        # Falling victims at k=0, rising victims at k=2: the 5 ps contrast is the edge, not the coupling.
        falls = [lane(0.0, victim_edge='fall', aggressor_edge='fall', delay_ps=75.0, **flat)] * 4
        rises = [lane(2.0, victim_edge='rise', aggressor_edge='fall', delay_ps=80.0, **flat)] * 3
        self.assertEqual(self.si_code(falls + rises), 1)
        # Each edge on its own, with a measured response across k, passes.
        ks = (0.0, 1.0, 2.0)
        good = [lane(k, victim_edge='fall', aggressor_edge='quiet' if k == 1 else 'fall' if k < 1 else 'rise',
                     delay_ps=800.0 * (100.0 + 2.0 * k) * 1e-3 - 4.0 + 0.8 * k, **flat) for k in ks]
        self.assertEqual(self.si_code(good + [good[0]] * 4), 0)
        # A zero resolved modeled step (R and C_c underflow) is not evidence, whatever the delays say.
        tiny = dict(c_ground_ff=0.0, c_couple_ff=1e-200, r_ohm=1e-200)
        self.assertEqual(self.si_code([lane(k, delay_ps=0.0, **tiny) for k in GOOD_LANES]), 1)
        # A response that is not strictly positive is rejected even when the modeled step is tiny.
        small = dict(c_ground_ff=0.0, c_couple_ff=1e-3, r_ohm=1e-3)
        self.assertEqual(self.si_code([lane(k, delay_ps=0.0, **small) for k in GOOD_LANES]), 1)

    def test_si_out_of_window_edges_keep_k_one(self):
        base = si_row()['lanes']
        for edge in ('quiet', 'rise', 'fall'):
            lanes = [dict(l) for l in base]
            for k, extra, code in ((1.0, {}, 0), (0.5, {'delay_ps': 3.0}, 1), (1.5, {'delay_ps': 3.0}, 1)):
                lanes[2] = lane(k, aligned=False, aggressor_edge=edge, **extra)
                self.assertEqual(self.si_code(lanes), code, (edge, k))

    def test_zero_variation_control_stays_inside_the_task_limit(self):
        for expected, observed, code in ((dict(lower=0.0, upper=1e-6), 5e-7, 0), (dict(lower=0.0, upper=1e-6), 0.0, 0),
                                         (dict(lower=0.1, upper=0.2), 0.15, 1), (dict(lower=0.0, upper=0.2), 5e-7, 1),
                                         (dict(lower=0.0, upper=1e-6), 2e-6, 1), (0.15, 0.15, 1), (0.0, 0.0, 0)):
            data = self.table_control(lvf_row(), 'zero_variation', expected, observed)
            self.assertEqual(self.table_code('lvf', 'z.json', data), code, (expected, observed))

    def test_spef_name_map_follows_the_declared_pin_delimiter(self):
        base = probe.rewrite_spef(FIXTURE_SPEF)[1]
        for delimiter in ('|', '.', '/'):
            text = self.delimited_spef(delimiter)
            for kwargs in DROPPING_FIRST:
                self.assertEqual(probe.rewrite_spef(text, **kwargs)[1]['coupling_caps'], base['coupling_caps'])
            self.assertIn(f'3 *1{delimiter}Y *2{delimiter}Y', probe.rewrite_spef(text, res_scale=1.3)[0])
            with self.assertRaises(probe.AuditError, msg=delimiter):  # real mismatches still fail
                probe.rewrite_spef(text.replace(f'3 u2{delimiter}Y u1{delimiter}Y 0.015',
                                                f'3 u2{delimiter}Y u1{delimiter}Y 0.014'))
            self.refuses(text.replace(f'*2{delimiter}Y', f'*9{delimiter}Y'), msg=delimiter)
        for bad in ('*DELIMITER', '*DELIMITER ::', '*DELIMITER a', '*DELIMITER | :'):
            self.refuses(spef('*DELIMITER :', bad), msg=bad)

    def test_liberty_continuation_inside_a_sigma_group_header_is_whitespace(self):
        for old, new in (('ocv_sigma_cell_rise (scalar)', 'ocv_sigma_cell_rise \\\n(scalar)'),
            ('ocv_sigma_cell_rise (scalar) {', 'ocv_sigma_cell_rise (scalar) \\\n{'), ('ocv_sigma_cell_rise (scalar)',
            'ocv_sigma_cell_rise\\\r\n (scalar)'), ('values ("0.005");', 'values \\\n("0.005");')):
            text = FIXTURE_LIB.replace(old, new, 1)
            self.assertNotEqual(text, FIXTURE_LIB)
            self.assertEqual(probe.liberty_sigma(text)[1:], (2, 2), new)
            zeroed = probe.liberty_sigma(text, zero=True)[0]
            self.assertEqual(probe.liberty_sigma(zeroed)[1:], (0, 2), new)
            self.assertEqual(len(zeroed.splitlines()), len(text.splitlines()))
        # A backslash inside a quoted string stays text and shifts nothing.
        quoted = FIXTURE_LIB.replace('delay_model', 'comment : "a\\\nb"; delay_model', 1)
        self.assertEqual(probe.liberty_sigma(quoted)[1:], (2, 2))

    def test_control_identifiers_are_normalized_before_duplicate_detection(self):
        for first, second in (('zero_variation', ' Zero_Variation '), ('pmos_polarity_inverted', 'PMOS_POLARITY_INVERTED\t'),
                              ('zero_variation', 'ZERO_VARIATION')):
            data = proof(lvf_row())
            data['negative_controls'] += [control(first, 'PASS', 'PASS'), control(second, 'FAIL', 'FAIL')]
            self.assertIn('duplicate', self.lvf_outcome('FAIL', 'dup.json', data, msg=(first, second))['summary'])
        # The contradictory pair named in the review: PASS/PASS and FAIL/FAIL for one required control.
        data = proof(lvf_row())
        data['negative_controls'] = [control('zero_variation', 'PASS', 'PASS'),
            control(' Zero_Variation ', 'FAIL', 'FAIL'), control('pmos_polarity_inverted', 'FAIL', 'FAIL')]
        self.assertEqual(self.table_code('lvf', 'dup.json', data), 1)
        # Case-folded and padded spellings still satisfy the required-control check once, and the limit still applies.
        data = proof(lvf_row())
        data['negative_controls'][0]['control_id'] = ' ZERO_VARIATION '
        data['negative_controls'][1]['control_id'] = 'Pmos_Polarity_Inverted'
        self.assertEqual(self.table_code('lvf', 'ok.json', data), 0)
        data['negative_controls'][0].update(expected=dict(lower=0.1, upper=0.2), observed=0.15)
        self.assertEqual(self.table_code('lvf', 'lim.json', data), 1)

    def test_inverted_pmos_control_must_be_rejected_not_passed_or_numeric(self):
        def verdict(expected, observed):
            data = self.table_control(lvf_row(), 'pmos_polarity_inverted', expected, observed)
            code, record = self.table_run('--lvf-table', 'pmos.json', data)
            self.valid(record)
            return code, record['verdict']

        for expected, observed in (('FAIL', 'FAIL'), (' fail ', 'Fail')):
            self.assertEqual(verdict(expected, observed), (0, 'PASS'))
        for expected, observed in (('PASS', 'PASS'), (7.0, 7.0), (0, 0), ({'lower': 0.0, 'upper': 10.0}, 7.0),
                                   ('same', 'same')):
            self.assertEqual(verdict(expected, observed), (1, 'FAIL'))
        # An unresolved result does not establish the control: no PASS, and the table is UNSUPPORTED.
        for word in ('INCONCLUSIVE', 'UNSUPPORTED'):
            controls = [control('zero_variation', 'FAIL', 'FAIL'), control('pmos_polarity_inverted', word, word)]
            record = self.lvf_outcome('UNSUPPORTED', 'pmos.json', dict(proof(lvf_row()), negative_controls=controls),
                                      msg=word)
            self.assertIn('pmos_polarity_inverted', record['summary'])

    def test_every_required_control_must_be_resolved_and_use_its_evidence_type(self):
        for kind, row in kind_rows():
            names = probe.REQUIRED_CONTROLS[kind]
            for name in names:
                for word in ('INCONCLUSIVE', 'UNSUPPORTED'):
                    record = self.control_outcome('UNSUPPORTED', kind, 'unres.json', row, name, word, word)
                    self.assertIn(name, record['summary'])
                    self.valid(record)
            data = proof(row)
            data['negative_controls'] = [control(n, 'INCONCLUSIVE', 'INCONCLUSIVE') for n in names]
            self.assertEqual(self.table_run(f'--{kind}-table', 'unres.json', data)[0], 2, kind)
        for name in ('quiet_aggressor', 'no_coupling'):
            for expected, observed in ((dict(lower=-8, upper=-7), -7.5), (-7.5, -7.5), (0, 0), (dict(lower=0, upper=1), 0.5)):
                record = self.control_outcome('FAIL', 'si', 'num.json', si_row(), name, expected, observed)
                self.assertIn('verdict evidence', record['summary'])
        # Only canonical verdict words are evidence; matching prose is not.
        for name, text in (('quiet_aggressor', 'aggressor switched'), ('no_coupling', 'coupling present'),
                           ('quiet_aggressor', 'confirmed quiet')):
            data = self.table_control(si_row(), name, text, text)
            record = self.table_outcome('FAIL', '--si-table', 'txt.json', data, msg=(name, text))
            self.assertIn('other text is no evidence', record['summary'])
        for word in ('pass', ' FAIL '):
            data = self.table_control(si_row(), 'no_coupling', word, word)
            self.assertEqual(self.table_code('si', 'word.json', data), 0, word)

    def test_spef_value_with_an_out_of_range_exponent_fails_through_the_receipt_path(self):
        for token in ('1e-999999999999999999999', '1e999999999999999999999', '1:2e-999999999999999999999:3'):
            self.rejects(probe.spef_value, token, msg=token)
        for value in ('1e-999999999999999999999', '1e999999999999999999999'):
            args = self.edited('--spef', CHAIN_RESISTOR, f'1 u1:Y u2:A {value}')
            record = self.valid(self.outcome('FAIL', *args, msg=value))
            self.assertEqual(record['metrics']['waveform_bytes_retained'], 0)

    def test_bare_integer_spef_values_outside_signed_32_bit_are_rejected(self):
        for token in ('4000000000', '-2147483649', '1:4000000000:3'):
            self.rejects(probe.spef_value, token, msg=token)
        for token in ('2147483647', '4000000000.0', '4e9'):
            self.assertTrue(probe.spef_value(token), token)

    def test_every_scalar_unit_multiplier_applies_the_signed_32_bit_guard(self):
        for unit in ('*R_UNIT', '*C_UNIT', '*T_UNIT', '*L_UNIT'):
            for value, ok in (('4294967297', False), ('2147483647', True), ('5000000000.0', True)):
                text = spef(f'{unit} 1 ', f'{unit} {value} ', 1)
                if ok:
                    probe.rewrite_spef(text)
                else:
                    self.refuses(text, msg=(unit, value))

    def test_numeric_zero_variation_control_rejects_non_numeric_text_evidence(self):
        for expected, observed in (('10 ps', '10 ps'), ('0', '0'), (0.0, '10 ps'), ('10 ps', 0.0), (True, True)):
            data = self.table_control(lvf_row(), 'zero_variation', expected, observed)
            self.lvf_outcome('FAIL', 'z.json', data, msg=(expected, observed))

    def test_liberty_continuation_inside_a_quoted_sigma_string_joins_the_text(self):
        for new, total in (('values ("\\\n0.005");', 2), ('values ("0.00\\\n5");', 2), ('values ("0.00\\\r\n5");', 2),
                           ('values ("\\\n0.005\\\n");', 2), ('values ("0.00\\\n5 \\\n0.00\\\n5");', 4)):
            text = sigma_lib(new)
            self.assertNotEqual(text, FIXTURE_LIB)
            self.assertEqual(probe.liberty_sigma(text)[1:], (total, total), new)
            self.assertEqual(probe.liberty_sigma(probe.liberty_sigma(text, zero=True)[0])[1:], (0, total), new)

    def test_duplicate_d_net_is_detected_through_name_map(self):
        text = spef('*D_NET y', '*NAME_MAP\n*1 y\n*D_NET *1').replace('*DELIMITER :\n', '*DELIMITER :\n', 1)
        self.refuses(text + text[text.index('*D_NET *1'):].replace('*D_NET *1', '*D_NET y'))

    def test_single_record_coupling_capacitor_order_is_checked_without_the_tool(self):
        one = half_cap()
        for order in ('u1:Y u2:Y', 'u2:Y u1:Y'):
            self.assertEqual(probe.rewrite_spef(one.replace('3 u1:Y u2:Y', f'3 {order}'))[1]['coupling_caps'], 2, order)
        for bad in ('3 u1:Y u2:A 0.015', '3 u2:Y u3:Y 0.015'):  # both endpoints local, or neither endpoint local
            self.refuses(one.replace(MUTUAL_CAP, bad), msg=bad)

    def test_zero_ohm_aliases_are_one_physical_coupling_node(self):
        split = self.zero_ohm_spef(True)
        for kwargs in DROPPING_FIRST:
            self.assertEqual(probe.rewrite_spef(split, **kwargs)[1]['coupling_caps'], 2, kwargs)
            self.assertEqual(probe.rewrite_spef(self.collapsed_spef(), **kwargs)[1]['coupling_caps'], 2, kwargs)
        # A nonzero resistor is no ideal join: the same two mutuals are two physical capacitors.
        self.assertEqual(probe.rewrite_spef(split.replace('2 n1:1 u1:Y 0\n', '2 n1:1 u1:Y 1\n'))[1]['coupling_caps'], 3)
        # The join may be declared after the mutuals and through *NAME_MAP.
        late = split.replace('2 n1:1 u1:Y 0\n', '').replace('*RES\n1 u1:Y u2:A 800\n', '*RES\n1 u1:Y u2:A 800\n2 n1:1 u1:Y 0\n')
        self.assertEqual(probe.rewrite_spef(late)[1]['coupling_caps'], 2)

    def test_positive_parasitics_that_underflow_float32_are_rejected(self):
        # 1e-40 pF is 1e-52 F: it becomes 0.0 in the float32 OpenSTA stores. Zero itself stays valid.
        for old, new in ((MUTUAL_CAP, '3 u1:Y u2:Y 1e-40'), (RECIPROCAL_CAP, '3 u2:Y u1:Y 1e-40'),
                         ('1 u1:Y 0.005', '1 u1:Y 1e-40'), ('*D_NET a 0.010', '*D_NET a 1e-40'),
                         ('1 a u1:A 400', '1 a u1:A 1e-50'), ('*P a I\n', '*P a I *L 1e-40\n')):
            self.refuses(spef(old, new), match='underflows', msg=old)
        self.assertTrue(probe.rewrite_spef(spef('*P a I\n', '*P a I *L 0.0\n')))

    def test_zero_padded_integer_spef_tokens_are_parsed_without_the_tool(self):
        self.assertFalse(probe.int32_overflow('0' * 4300 + '800'))
        self.assertTrue(probe.int32_overflow('-' + '0' * 4300 + '4000000000'))
        self.assertTrue(probe.int32_overflow('1' * 4400))
        for old, new in PADDED_SPEF:
            text = spef(old, new)
            self.assertNotEqual(text, FIXTURE_SPEF)
            with mock.patch.object(probe, 'run_sta', side_effect=AssertionError('launched OpenSTA')):
                try:
                    rewritten = probe.rewrite_spef(text)[0]
                except probe.AuditError:
                    continue  # a clean rejection is as good as a clean parse; a crash is the failure
            self.assertIn('800', rewritten)

    def test_pin_load_is_validated_on_every_conn_and_ports_line(self):
        for name, (old, new) in zip(('multi-line *CONN', '*PORTS'), PIN_LOAD_FORMS):
            for load, ok in PIN_LOADS:
                text = spef(old, new.format(load))
                if ok:
                    self.assertTrue(probe.rewrite_spef(text), name)
                else:
                    self.refuses(text, msg=(name, load))
        self.refuses(spef('*D_NET a 0.010', '*PORTS\na I *L\n*D_NET a 0.010'))

    def test_conn_pin_load_is_validated_like_a_capacitance(self):
        for load, ok in (*PIN_LOADS, ('4000000000', False)):
            args = self.edited('--spef', '*P a I\n', f'*P a I *L {load}\n')
            if ok:
                self.assertTrue(probe.rewrite_spef(self.path(args, '--spef').read_text()))
                if FAST:
                    continue
            code, record = run(*args)
            self.valid(record)
            self.assertEqual((code, record['verdict']) if ok else code, (0, 'PASS') if ok else 1, (load, record['summary']))
            if not ok:
                self.assertEqual(record['verdict'], 'FAIL', load)
        self.refuses(spef('*P a I\n', '*P a I *L\n'))

    def test_record_on_a_section_header_line_gets_the_same_checks_and_scaling(self):
        inline = spef_edits(('*RES\n1 u1:Y u2:A 800', '*RES 1 u1:Y u2:A 800'), ('*CAP\n1 a 0.005', '*CAP 1 a 0.005'))
        self.assertNotEqual(inline, FIXTURE_SPEF)
        self.check_rewrites(inline, FIXTURE_SPEF, 'inline section headers')
        self.assertEqual(probe.rewrite_spef(inline, res_scale=1.3)[1]['resistors'], 4)
        self.assertIn('\n1 u1:Y u2:A 1040.0\n', probe.rewrite_spef(inline, res_scale=1.3)[0])
        two = probe.rewrite_spef(FIXTURE_SPEF.replace('*RES\n1 u1:Y u2:A 800', '*RES 1 u1:Y u2:A 800 2 u1:Y u2:A 800'))
        self.assertEqual(two[1]['resistors'], probe.rewrite_spef(FIXTURE_SPEF)[1]['resistors'] + 1)
        conn = '*CONN\n*P a I\n'
        for load, ok in (('0.002', True), ('-0.002', False), ('1e99', False), ('1e-40', False)):
            joined = FIXTURE_SPEF.replace(conn, f'*CONN *P a I *L {load}\n')
            if ok:
                self.assertTrue(probe.rewrite_spef(joined))
            else:
                self.refuses(joined, msg=load)
        self.rejected_spef_edits(('*D_NET a 0.010', '*PORTS a I *L -0.002\n*D_NET a 0.010'), ('*RES\n1 u1:Y u2:A 800',
            '*INDUC 1 u1:Y u2:A 1e309\n*RES\n1 u1:Y u2:A 800'), ('*RES\n1 u1:Y u2:A 800', '*RES 1 u1:Y u2:A 1e99'))

    def test_coupling_that_is_zero_in_the_component_opensta_reads_is_not_counted(self):
        for options in ({}, {'drop_coupling': True}):
            self.assertEqual(probe.rewrite_spef(self.triplet_coupling(), **options)[1]['coupling_caps'], 0)
        # Only the first component counts for applicability: a live first component is a real coupler.
        live = self.triplet_coupling('0.040:0.010:0.010', '0.040:0.010:0.010').replace('0.0:0.015:0.015', '0.015:0.0:0.0')
        self.assertEqual(probe.rewrite_spef(live)[1]['coupling_caps'], 2)
        # The other components are still validated: charge balance and reciprocal agreement.
        self.refuses(self.triplet_coupling(n2='0.010:0.040:0.050'), match='Charge total')
        text = self.triplet_coupling(n2='0.010:0.040:0.041').replace('3 u2:Y u1:Y 0.0:0.015:0.015', '3 u2:Y u1:Y 0.0:0.015:0.016')
        self.refuses(text, match='Reciprocal')

    def test_float32_underflow_is_checked_on_the_raw_token_before_unit_scaling(self):
        # 1e-46 is 0.0 in float32 as written, although times the 1e16 unit scale it would be a fine 1e-30.
        text = spef('*C_UNIT 1 PF', '*C_UNIT 1.0e28 PF')
        self.assertTrue(probe.rewrite_spef(text))
        for old, new in (('1 u1:Y 0.005', '1 u1:Y 1.0e-46'), ('*D_NET a 0.010', '*D_NET a 1.0e-46'),
                         ('*P a I\n', '*P a I *L 1.0e-46\n')):
            self.refuses(text.replace(old, new), match='underflows', msg=old)
        self.assertEqual(probe.spef_value('1.0e-30', Decimal(1), Decimal(1)), (Decimal('1.0e-30'),))

    def test_section_and_record_tokens_mid_line_are_parsed_like_separate_lines(self):
        for net, anchor, scaled in (('a', 'cap', '1 a u1:A 520.0'), ('y', 'cap', '1 u3:Y y 520.0'),
                                    ('a', 'conn', '1 a u1:A 520.0'), ('y', 'conn', '1 u3:Y y 520.0')):
            plain, joined = self.joined_res(net, anchor)
            self.assertNotEqual(plain, joined)
            self.check_rewrites(joined, plain, net)
            body, stats = probe.rewrite_spef(joined, res_scale=1.3)
            self.assertEqual(stats['resistors'], 4)
            self.assertIn(scaled, body)
            self.assertNotIn(scaled.replace('520.0', '400'), body)
        for load in ('-0.002', '1e99', '1e-40'):
            self.refuses(spef('*D_NET a 0.010\n*CONN\n*P a I\n', f'*D_NET a 0.010 *CONN *P a I *L {load}\n'), msg=load)
        # A unit joined onto another unit line is parsed as its own line; nothing structural stays unparsed.
        two = spef('*C_UNIT 1 PF\n*R_UNIT 1 OHM', '*C_UNIT 1 PF *R_UNIT 1 OHM')
        self.assertEqual(probe.rewrite_spef(two), probe.rewrite_spef(FIXTURE_SPEF))
        self.refuses(spef('*C_UNIT 1 PF\n*R_UNIT 1 OHM', '*C_UNIT 1 PF *R_UNIT 1e-46 OHM'), match='underflows')
        for old, new in (('*C_UNIT 1 PF', '*C_UNIT 1 PF 7'),
                         ('2 u1:A 0.005\n', '2 u1:A 0.005 *P a I *L 1e99\n'), ('1 a u1:A 400\n', '1 a u1:A 400 *CAP 1 a 1e99\n'), ('*D_NET y 0.010\n', '*D_NET y 0.010 *P y I\n')):
            self.refuses(spef(old, new), msg=new)

    def test_zero_ohm_join_is_judged_on_the_active_triplet_component(self):
        split = self.zero_ohm_spef(True)
        triplet = split.replace('2 n1:1 u1:Y 0\n', '2 n1:1 u1:Y 0:1:1\n')
        self.check_rewrites(triplet, split, 'triplet join', stats_only=True)
        for key, count in (('resistors', 4), ('coupling_caps', 2)):
            self.assertEqual(probe.rewrite_spef(triplet)[1][key], count, key)
        self.assertIn('2 n1:1 u1:Y 0.0:1.3:1.3', probe.rewrite_spef(triplet, res_scale=1.3)[0])  # every component scales
        self.refuses(split.replace('2 n1:1 u1:Y 0\n', '2 n1:1 u1:Y 0:1:1e99\n'))
        self.assertEqual(probe.rewrite_spef(split.replace('2 n1:1 u1:Y 0\n', '2 n1:1 u1:Y 1:0:0\n'))[1]['coupling_caps'], 3)

    def test_float32_unit_underflow_and_operand_rounding_are_rejected(self):
        self.assertEqual(probe.f32(1e39), math.inf)
        self.assertEqual(probe.f32(1e-46), 0.0)
        for unit in ('1e-46 PF', '5e-34 PF', '1.0e-35 PF'):  # raw multiplier, or its SI scale, is 0.0 in float32
            self.refuses(spef('*C_UNIT 1 PF', f'*C_UNIT {unit}'), match='underflows', msg=unit)
        # float32(2e-45) * float32(0.4) is 0.0 although the exact product 8e-46 would round to a positive float32.
        mutual = spef('*C_UNIT 1 PF', '*C_UNIT 4.0e11 PF')
        for old, new in ((MUTUAL_CAP, '3 u1:Y u2:Y 2e-45'), (RECIPROCAL_CAP, '3 u2:Y u1:Y 2e-45'),
                         ('*D_NET n1 0.040', '*D_NET n1 0.025'), ('*D_NET n2 0.040', '*D_NET n2 0.025')):
            mutual = mutual.replace(old, new)
        self.refuses(mutual, match='underflows')
        self.rejects(probe.spef_value, '2e-45', Decimal('0.4'), Decimal('0.4'), match='underflows')
        self.assertEqual(probe.spef_value('3e-45', Decimal('0.4'), Decimal('0.4')), (Decimal('3e-45'),))
        self.assertTrue(probe.rewrite_spef(spef('*C_UNIT 1 PF', '*C_UNIT 1e-3 PF')))

    def test_quoted_header_strings_never_split_on_structural_keywords(self):
        for text in ('tool for *D_NET example 0 *RES 1 node1 node2 400 *END syntax', 'tool with *RES keyword',
                     'a // not a comment *CAP', r'esc \" *RES 1 x y 9 \" end'):
            quoted = self.quoted_program(text)
            self.assertIn(text, quoted)
            for kwargs in REWRITES:
                body, stats = probe.rewrite_spef(quoted, **kwargs)
                plain, base = probe.rewrite_spef(FIXTURE_SPEF, **kwargs)
                self.assertEqual(stats['resistors'], 4, text)
                self.assertEqual((stats, body.replace(f'"{text}"', '"sta-audit"')), (base, plain), (text, kwargs))
                self.assertIn(f'*PROGRAM "{text}"', body)

    def test_multiline_strings_and_block_comments_are_inert_and_kept_byte_for_byte(self):
        for header in self.HEADERS:
            text = spef(PROGRAM, header)
            for kwargs in REWRITES:
                body, stats = probe.rewrite_spef(text, **kwargs)
                plain, base = probe.rewrite_spef(FIXTURE_SPEF, **kwargs)
                self.assertEqual((stats['resistors'], stats['nets']), (4, 4), header)
                self.assertEqual((stats, body.replace(header, PROGRAM)), (base, plain), (header, kwargs))
        mid = spef('1 a u1:A 400', '1 a /* 400 */ u1:A 400 /* c */ // d')
        self.assertIn('1 a /* 400 */ u1:A 520.0 /* c */ // d', probe.rewrite_spef(mid, res_scale=1.3)[0])
        for bad in ('*PROGRAM "open\n', '*PROGRAM "x" /* open\n'):
            self.refuses(spef('*PROGRAM "sta-audit"\n', bad), match='Unterminated')

    def test_block_comment_between_two_rows_splits_them_but_inside_a_row_it_does_not(self):
        comment = self.SPLIT_COMMENT
        between = spef('1 a 0.005\n2 u1:A 0.005', f'1 a 0.005 {comment} 2 u1:A 0.005')
        self.assertNotEqual(between, FIXTURE_SPEF)
        for body, stats in self.three_ways(between):
            self.assertEqual((stats['resistors'], stats['nets']), (4, 4))
            self.assertIn(f' {comment} 2 u1:A 0.005', body)
        inside = ((MUTUAL_CAP, f'3 u1:Y {comment} u2:Y 0.015'), (MUTUAL_CAP, f'3 u1:Y u2:Y {comment} 0.015'),
                  (CHAIN_RESISTOR, f'1 u1:Y {comment} u2:A 800'), ('1 a u1:A 400', f'1 a u1:A {comment} 400'))
        plain = self.three_ways(FIXTURE_SPEF)
        for old, new in inside:
            found = self.three_ways(spef(old, new, 1))
            for (body, stats), (_, base) in zip(found, plain):
                self.assertEqual(stats, base, new)
                self.assertIn(comment, body)
            self.assertIn(new, found[0][0])

    def test_dropping_a_mutual_row_keeps_its_comments(self):
        old = MUTUAL_CAP
        split = self.SPLIT_COMMENT
        cases = ((f'{old} // trail', ['// trail']), (f'{old} /* trail */', ['/* trail */']),
                 (f'3 u1:Y {split} u2:Y /* b */ 0.015 // c', [split, '/* b */', '// c']))
        for new, kept in cases:
            base, r13, cc0 = (body for body, _ in self.three_ways(spef(old, new, 1)))
            for body in (base, r13):
                self.assertIn(new, body)
            self.assertNotIn('3 u1:Y', cc0)
            self.assertEqual(cc0.count(self.SPLIT_COMMENT), 1 if self.SPLIT_COMMENT in new else 0)
            for comment in kept:
                self.assertIn(comment, cc0)
            self.assertEqual(cc0.count('3 u1:Y'), 0)

    def test_crlf_bytes_survive_in_strings_comments_and_rewritten_rows(self):
        text = spef(PROGRAM, '*PROGRAM "one\ntwo *RES"\n/* c1\n' + self.HIDDEN + '\nc3 */')
        crlf = text.replace('\n', '\r\n')
        for body, stats in self.three_ways(crlf):
            self.assertEqual((stats['resistors'], stats['nets']), (4, 4))
            self.assertIn('"one\r\ntwo *RES"\r\n/* c1\r\n', body)
            self.assertIn('\r\nc3 */\r\n', body)
            self.assertNotRegex(body, r'(?<!\r)\n')
        for sep in ('\r', '\r\n'):
            self.assertEqual(self.three_ways(text.replace('\n', sep))[0][1], self.three_ways(text)[0][1])
        self.assertEqual(probe.rewrite_spef(crlf)[0], crlf)

    def test_rewrites_add_no_trailing_newline(self):
        text = FIXTURE_SPEF[:-1] + ' // comment'
        for body, _ in self.three_ways(text):
            self.assertTrue(body.endswith('*END // comment'))

    def test_rows_are_read_by_tokens_across_comments_and_newlines(self):
        split = '/* line one\n*D_NET fake 0 *RES 1 dummyA dummyB 400 *END\nline three */'
        for old, new in ((MUTUAL_CAP, f'3 u1:Y u2:Y {split}\n  0.015'),
            ('1 a 0.005\n2 u1:A 0.005', '1 a 0.005 /* between */ 2 u1:A 0.005'), ('1 a 0.005\n2 u1:A 0.005',
            '1 a 0.005 2 u1:A 0.005'), (CHAIN_RESISTOR, f'1 u1:Y\n{split} u2:A\n800')):
            for body, stats in self.three_ways(spef(old, new, 1)):
                self.assertEqual((stats['resistors'], stats['nets']), (4, 4), new)
                self.assertEqual(body.count(split), new.count(split), new)  # comments stay verbatim
        for old, new in ((MUTUAL_CAP, '3 u1:Y u2:Y\n'), (CHAIN_RESISTOR, '1 u1:Y u2:A')):
            self.refuses(spef(old, new, 1), msg=new)

    def test_spaced_and_commented_triplets_are_one_value(self):
        plain = {old: self.three_ways(spef(old, compact, 1)) for old, (compact, *_) in self.TRIPLETS}
        for old, spellings in self.TRIPLETS:
            for new in spellings:
                found = self.three_ways(spef(old, new, 1))
                self.assertEqual(found[0][1], plain[old][0][1], new)
                self.assertEqual(found[0][0], spef(old, new, 1))  # base rewrite is byte-identical
        comment = '/* lane\n separator */'
        row = spef('1 a u1:A 400', f'1 a u1:A 1200 {comment}\n : 800 : 400', 1)
        self.assertIn(f'1 a u1:A 1560.0 {comment}\n : 1040.0 : 520.0', probe.rewrite_spef(row, res_scale=1.3)[0])
        self.assertEqual(probe.rewrite_spef(row)[1]['resistors'], 4)
        mutual = spef(MUTUAL_CAP, '3 u1:Y u2:Y 0.015 /* first corner */\n : 0.015 : 0.015', 1)
        cc0 = probe.rewrite_spef(mutual, drop_coupling=True)[0]
        self.assertIn('/* first corner */', cc0)
        self.assertNotIn('3 u1:Y', cc0)
        self.assertNotIn(': 0.015 : 0.015', cc0)
        induc = spef('*D_NET n1 0.040', '*D_NET n1 0.040\n*INDUC\n1 u1:Y u2:A 0.001 /* l */\n : 0.002 : 0.003', 1)
        self.assertIn('0.001 /* l */\n : 0.002 : 0.003', probe.rewrite_spef(induc)[0])
        for bad in ('1 a u1:A 1200 : 800', '1 a u1:A 1200 : 800 :'):
            self.refuses(spef('1 a u1:A 400', bad, 1), msg=bad)

    def test_triplet_in_induc_d_net_and_load_stay_whole(self):
        for old, new in (('*D_NET a 0.010', '*D_NET a 0.010 : 0.010 /* t */ : 0.010'), ('*D_NET a 0.010',
            '*D_NET a 0.010 /* t */\n : 0.010 : 0.010'), ('*P a I', '*P a I *L 0.005 : 0.005 : 0.005')):
            for body, stats in self.three_ways(spef(old, new, 1)):
                self.assertEqual((stats['resistors'], stats['nets']), (4, 4), new)
                self.assertIn(new, body)

    def test_a_record_waits_for_its_required_value_on_a_later_line(self):
        for old, joined, split in self.PENDING:
            for new in (joined, split, split.replace('\n', '\r\n'), split.replace('/* lead */', '// lead'),
                        split.replace('\n', '\n// alone on its line\n')):
                text = spef(old, new, 1)
                self.assertEqual(self.reading(text), self.reading(spef(old, joined, 1)), new)
                self.assertEqual(probe.rewrite_spef(text)[0], text, new)  # the base rewrite is byte-identical

    def test_a_newline_at_any_token_boundary_changes_nothing(self):
        text = self.rich_spef()
        reference = self.reading(text)
        self.assertEqual((reference[0][0]['resistors'], reference[0][0]['coupling_caps']), (4, 2))
        quoted = [m.span() for m in re.finditer(r'"[^"]*"', text)]
        gaps = [m.span() for m in re.finditer(r'(?<=\S)[ \n](?=\S)', text)]
        gaps = [(a, b) for a, b in gaps if not any(low < a < high for low, high in quoted)]
        self.assertGreater(len(gaps), 150)
        # Every gap with every separator, reading only the header or net block that holds it (and the next line).
        starts = [0, *(m.start() for m in re.finditer(r'(?m)^\*D_NET ', text)), len(text)]
        for a, b in gaps:
            block = max(i for i, start in enumerate(starts[:-1]) if start <= a)
            low, high = starts[block], text.find('\n', starts[block + 1]) + 1 or len(text)
            found = [self.logical(text[low:a] + separator + text[b:high]) for separator in self.SEPARATORS]
            self.assertEqual(found[1:], found[:-1], text[a - 30:b + 10])
            if found[0] != self.logical(text[low:high]):  # the break ends a record early: rewrite the whole file
                line = text[text.rfind('\n', 0, a) + 1:a]
                self.assertTrue(self.OPTIONAL_TAIL.match(line), line)
                self.assertEqual(self.reading(text[:a] + '\n' + text[b:]), reference, text[a - 30:b + 10])
        for record in self.RECORD_KINDS:
            self.assertIn(record, text)
            for separator in self.SEPARATORS:
                new = record.replace(' ', separator)
                self.assertEqual(self.reading(text.replace(record, new, 1)), reference, new)
        words = re.findall(r'"[^"]*"|\S+', text)
        for glue in ('\n', ' '):
            self.assertEqual(self.reading(glue.join(words) + '\n'), reference, repr(glue))

    def test_a_genuinely_missing_value_still_fails_when_split(self):
        self.rejected_spef_edits(('*D_NET n1 0.040', '*D_NET n1 /* lead */\n'),
            ('*D_NET n1 0.040', '*D_NET\nn1'), ('*P a I', '*P a I *L /* lead */\n'),
            ('*P a I', '*P a I *L\n*C 0.0 0.0'), ('*C_UNIT 1 PF', '*C_UNIT\n1'), ('*DELIMITER :', '*DELIMITER\n'),
            ('*T_UNIT 1 NS', '*T_UNIT 1 NS junk'), ('*DELIMITER :', '*DELIMITER : junk'), count=1)
        for tail in ('*D_NET z', '*C_UNIT 1', '*D_NET a 0.010\n*CONN\n*P a I *L\n'):
            self.refuses(FIXTURE_SPEF + tail, msg=tail)

    def test_stored_float32_unit_scale_that_rounds_to_zero_is_rejected(self):
        # float32(7.00649233e-34) times 1e-12 is 7.00649229e-46, below half the smallest float32, although the decimal
        # 7.00649233e-46 would round up to 1.4e-45.
        self.assertEqual(probe.f32(probe.f32(7.00649233e-34) * 1e-12), 0.0)
        self.assertGreater(probe.f32(7.00649233e-46), 0.0)
        text = spef('*C_UNIT 1 PF', '*C_UNIT 7.00649233e-34 PF')
        for old, new in (('0.005', '7.0e32'), ('0.010', '1.4e33'), ('0.015', '2.1e33'), ('0.040', '5.6e33')):
            text = text.replace(old, new)
        self.refuses(text, match='underflows')


@unittest.skipIf(FAST, NATIVE)
class StaAuditNativeTests(StaAuditCase):
    def test_self_calibration_with_real_opensta(self):
        code, record = run('--self-calibrate')
        self.assertEqual(code, 0, record)
        self.valid(record)
        metrics = record['metrics']
        for name in ('delta_r13_ps', 'delta_cc0_ps', 'delta_lvf_ps'):
            self.assertGreater(metrics[name], probe.NOISE_FLOOR_PS, name)
        self.assertEqual(metrics['waveform_bytes_retained'], 0)
        self.assertEqual(self.controls(record), {'wire_r_1p3x': 'PASS',
            'cc_zero': 'PASS', 'ocv_sigma_zero': 'PASS', 'blind_flow_without_read_spef': 'FAIL',
            'uncoupled_spef_cc_zero': 'UNSUPPORTED', 'zero_resistance_wire_r_1p3x': 'FAIL'})
        self.assertTrue(all(c['passed'] for c in record['negative_controls']))
        self.assertEqual(sorted(record['limit_ids']), sorted(probe.LIMIT_IDS))

    def test_caller_flow_passes_and_out_file_matches(self):
        out = self.tmp / 'receipt.json'
        record = self.outcome('PASS', *self.args(), '--out', str(out))
        self.assertEqual(json.loads(out.read_text()), record)
        for name, count in (('waveform_bytes_retained', 0), ('spef_coupling_caps', 2)):
            self.assertEqual(record['metrics'][name], count)

    def test_uncoupled_spef_cc_zero_is_unsupported_not_pass(self):
        record = self.valid(self.outcome('INCONCLUSIVE', *self.args(coupled=False)))
        observed = self.controls(record)
        self.assertEqual(observed['cc_zero'], 'UNSUPPORTED')
        self.assertEqual(observed['wire_r_1p3x'], 'PASS')
        self.assertLess(record['metrics']['delta_cc0_ps'], probe.NOISE_FLOOR_PS)
        self.assertEqual(record['metrics']['spef_coupling_caps'], 0)

    def test_blind_flow_and_zero_resistance_fail(self):
        record = self.outcome('FAIL', *self.args(), '--no-read-spef')
        for name in ('wire_r_1p3x', 'cc_zero'):
            self.assertEqual(self.controls(record)[name], 'FAIL')
        self.assertEqual(self.controls(self.outcome('FAIL', *self.args(ohms=False)))['wire_r_1p3x'], 'FAIL')

    def test_lib_without_sigma_is_unsupported_for_lvf(self):
        library = probe.liberty_sigma(FIXTURE_LIB, zero=True)[0].replace('ocv_sigma_', 'unused_attr_')
        self.assert_controls('INCONCLUSIVE', self.with_input('--lib', library), ocv_sigma_zero='UNSUPPORTED')

    def test_opensta_error_fails(self):
        text = probe.FIXTURE_SDC + 'set_load 0.1 [get_ports nonexistent]\n'
        self.summary_contains('OpenSTA', 'FAIL', *self.with_input('--sdc', text))

    def test_unannotated_net_fails(self):
        self.summary_contains('unannotated', 'FAIL', *self.with_spef(FIXTURE_SPEF[:FIXTURE_SPEF.index('*D_NET y')]))

    def test_wire_r_shift_compares_the_same_path_when_the_worst_slack_endpoint_flips(self):
        args, spef_path = self.two_endpoint_flow()
        self.assertEqual(self.worst_endpoint(args, spef_path, 1.0), 'Endpoint: z (output port clocked by ck)')
        self.assertEqual(self.worst_endpoint(args, spef_path, 1.3), 'Endpoint: y (output port clocked by ck)')
        record = self.outcome('PASS', *args)
        alone = self.baseline_metrics()['delta_r13_ps']
        # The shift of the worst-arrival path a -> y itself; comparing y (perturbed) with z (baseline) gives ~140 ps.
        self.pins(record, delta_r13_ps=alone)
        self.assertEqual(record['metrics']['timed_paths'], 4)

    def test_unmatched_perturbed_path_makes_the_control_inconclusive_in_the_flow(self):
        with self.sta_logs(lambda work, name, log: log.replace('u2/Y', 'u9/Y') if name == 'r13' else log):
            record = self.outcome('INCONCLUSIVE', *self.args())
        self.assertEqual(self.controls(record)['wire_r_1p3x'], 'INCONCLUSIVE')
        self.assertNotIn('delta_r13_ps', record['metrics'])

    def test_negative_sigma_library_fails_the_flow(self):
        groups = [f'{name} (scalar) {{ sigma_type : early_and_late; values ("0.005"); }}'
                  for name in ('ocv_sigma_cell_rise', 'ocv_sigma_cell_fall')]
        edits = [(group, group.replace('0.005', '-0.005')) for group in groups]
        self.summary_contains('Negative ocv_sigma', 'FAIL', *self.edited_input('--lib', *edits))

    def test_signed_resistor_index_gives_the_same_flow_shift(self):
        alone = self.baseline_metrics()
        record = self.edited_spef('PASS', CHAIN_RESISTOR, '+1 u1:Y u2:A 800')
        self.assertEqual(record['metrics']['spef_resistors'], 4)
        self.same(record['metrics'], alone, 'delta_r13_ps', delta=1e-9)

    def test_zero_timed_paths_in_a_perturbation_make_that_control_unsupported(self):
        for hidden, control in (('r13', 'wire_r_1p3x'), ('cc0', 'cc_zero'), ('lvf', 'ocv_sigma_zero'), ('lvf0', 'ocv_sigma_zero')):
            def fake(work, name, log, hidden=hidden):
                if name == hidden:
                    log = log.partition('ZPSA_PATHS')[0] + 'ZPSA_PATHS\nNo paths found.\nZPSA_DONE\n'
                return log
            with self.sta_logs(fake):
                record = self.outcome('INCONCLUSIVE', *self.args(), msg=hidden)
            observed = self.controls(record)
            self.assertEqual(observed[control], 'UNSUPPORTED', hidden)
            self.assertEqual(sum(v == 'PASS' for v in observed.values()), 2, hidden)
            self.assertIn('0 timed paths', record['summary'])
            self.valid(record)

    def test_differing_nonzero_path_counts_still_fail(self):
        self.assertGreater(self.baseline_metrics()['timed_paths'], 1)

        def fake(work, name, log):
            if name == 'cc0':
                head, _, rest = log.partition('ZPSA_PATHS')
                log = head + 'ZPSA_PATHS' + 'Startpoint:'.join(rest.split('Startpoint:')[:2]).partition('ZPSA_DONE')[0] + 'ZPSA_DONE\n'
            return log
        with self.sta_logs(fake):
            record = self.outcome('FAIL', *self.args())
        self.assertIn('timed paths', record['summary'])

    def test_partial_annotation_fails(self):
        self.summary_contains('unannotated', 'FAIL', *self.edited('--spef', '1 u1:Y u2:A 800\n', ''))

    def test_liberty_time_units_do_not_change_the_result(self):
        args = self.args()
        lib, base = self.path(args, '--lib'), run(*args)[1]['metrics']
        text = lib.read_text().replace('"1ns"', '"1ps"').replace('index_1 ("0.01, 1.0")', 'index_1 ("10, 1000")')
        text = re.sub(r'((?:cell|.*_transition|ocv_sigma_cell)_?\w*\s*\(\w+\)\s*\{[^}]*?values\s*\()([^)]*)\)',
            lambda m: m.group(1) + re.sub(r'[\d.]+', lambda n: f'{float(n.group(0)) * 1000:g}', m.group(2)) + ')', text)
        lib.write_text(text)
        self.edit(args, '--sdc', 'period 2', 'period 2000')
        scaled = run(*args)[1]['metrics']
        self.same(scaled, base, 'baseline_arrival_ps delta_r13_ps delta_cc0_ps delta_lvf_ps', delta=1e-3)

    def test_all_zero_sigma_library_fails_but_absent_is_unsupported(self):
        library = probe.liberty_sigma(FIXTURE_LIB, zero=True)[0]
        self.assert_controls('FAIL', self.with_input('--lib', library), ocv_sigma_zero='FAIL')

    def test_failure_receipts_record_waveform_bytes_and_leave_no_scratch(self):
        scratch = self.tmp / 'tmpdir'
        scratch.mkdir()
        with mock.patch.dict(os.environ, {'TMPDIR': str(scratch)}), mock.patch.object(tempfile, 'tempdir', str(scratch)):
            args = self.edited('--sdc', 'set_load 0.002', 'set_load 0.1 [get_ports nonexistent]\nset_load 0.002')
            self.assertEqual(self.outcome('FAIL', *args)['metrics']['waveform_bytes_retained'], 0)
            args[args.index('--spef') + 1] = str(self.tmp / 'missing.spef')
            self.assertEqual(run(*args)[1]['metrics']['waveform_bytes_retained'], 0)
            self.assertEqual(os.listdir(scratch), [])

    def test_commented_sigma_names_stay_unsupported_in_the_flow(self):
        args = self.args()
        lib = self.path(args, '--lib')
        text = re.sub(r'\s*ocv_sigma_cell_\w+ \(scalar\)[^\n]*', '', lib.read_text())
        text = text.replace('        cell_rise (dly)', '        /* ocv_sigma_cell_rise(scalar) omitted */\n        cell_rise (dly)')
        lib.write_text(text.replace('        cell_fall (dly)', '        /* ocv_sigma_cell_fall(scalar) omitted */\n        cell_fall (dly)'))
        record = self.outcome('INCONCLUSIVE', *args)
        self.assertEqual(self.controls(record)['ocv_sigma_zero'], 'UNSUPPORTED')
        self.assertNotIn('delta_lvf_ps', record['metrics'])

    def test_scaled_resistance_unit_is_read_at_the_intended_value(self):
        args = self.args()
        base, spef_path = run(*args)[1]['metrics'], self.path(args, '--spef')
        spef_path.write_text(micro_ohm_spef(spef_path.read_text()))
        self.same(run(*args)[1]['metrics'], base, 'baseline_arrival_ps delta_r13_ps', delta=1e-3)

    def test_unit_multiplier_overflow_fails_through_the_cli(self):
        self.assertEqual(self.spef_code('*L_UNIT 1 HENRY', '*L_UNIT 1e309 HENRY'), 1)

    def test_loose_sigma_table_is_zeroed_completely_in_the_flow(self):
        self.sigma_flow_passes('values ("0.005"); }', 'values ("0.005") }')
        self.assertEqual(self.edited_code('--lib', 'delay_model', 'comment : "gain/*load"; delay_model'), 0)

    def test_dollar_in_a_module_name_reaches_opensta_literally(self):
        args = self.edited('--netlist', 'module chain3(', 'module chain$gate(')
        self.pins(self.outcome('PASS', *self.replace_arg(args, '--top', 'chain$gate')), baseline_arrival_ps=192.716286)

    def test_name_mapped_spef_gives_the_same_flow_result(self):
        self.pins(self.spef_outcome('PASS', self.mapped_spef()), baseline_arrival_ps=192.716286, delta_cc0_ps=23.800850)

    def test_bare_scalar_sigma_is_zeroed_in_the_flow(self):
        self.sigma_flow_passes('values ("0.005");', 'values (0.005);')
        args = self.edited('--lib', 'delay_model', 'comment : "values (documented)"; delay_model')
        self.assertEqual(run(*args)[0], 0)

    def test_name_mapped_spef_with_a_non_colon_delimiter_gives_the_same_flow_result(self):
        for delimiter in ('|', '.'):
            record = self.spef_outcome('PASS', self.delimited_spef(delimiter), msg=delimiter)
            self.pins(record, baseline_arrival_ps=192.716286, delta_r13_ps=8.024528, delta_cc0_ps=23.800850)

    def test_continued_sigma_header_is_zeroed_completely_in_the_flow(self):
        for old, new in (('ocv_sigma_cell_rise (scalar)', 'ocv_sigma_cell_rise \\\n(scalar)'),
                         ('ocv_sigma_cell_rise (scalar) {', 'ocv_sigma_cell_rise (scalar) \\\n{')):
            self.sigma_flow_passes(old, new)

    def test_bare_integers_beyond_signed_32_bit_never_pass_but_decimals_do(self):
        for ohms, verdict in ((('4000000000', '8000000000'), 'bare'), (('4000000000.0', '8000000000.0'), 'decimal')):
            args = self.edited('--spef', '*R_UNIT 1 OHM', '*R_UNIT 0.0000001 OHM')
            for pins, old, value in zip(('a u1:A', 'u1:Y u2:A', 'u2:Y u3:A', 'u3:Y y'),
                                        (400, 800, 800, 400), (ohms[0], ohms[1], ohms[1], ohms[0])):
                self.edit(args, '--spef', f'1 {pins} {old}', f'1 {pins} {value}')
            code, record = run(*args)
            expected = (1, 'FAIL') if verdict == 'bare' else (0, 'PASS')
            self.assertEqual((code, record['verdict']), expected, record['summary'])
            if verdict == 'bare':
                self.assertIn('32-bit', record['summary'])
            else:
                self.pins(record, baseline_arrival_ps=192.716286, delta_r13_ps=8.024528)

    def test_bare_integer_unit_multipliers_beyond_signed_32_bit_fail_but_decimals_reproduce_baseline(self):
        for unit, verdict in (('5000000000', 'bare'), ('4294967297', 'bare'), ('5000000000.0', 'decimal')):
            args = self.edited('--spef', '*R_UNIT 1 OHM', f'*R_UNIT {unit} OHM')
            for ohms, scaled in (('400', '0.00000008'), ('800', '0.00000016')):
                spef_path = self.path(args, '--spef')
                spef_path.write_text(re.sub(rf'(?m)^(1 \S+ \S+ ){ohms}$', lambda m: f'{m.group(1)}{scaled}',
                                            spef_path.read_text()))
            code, record = run(*args)
            expected = (1, 'FAIL') if verdict == 'bare' else (0, 'PASS')
            self.assertEqual((code, record['verdict']), expected, (unit, record['summary']))
            if verdict == 'bare':
                self.assertIn('32-bit', record['summary'])
                self.assertNotIn('baseline_arrival_ps', record['metrics'])
            else:
                self.pins(record, baseline_arrival_ps=192.716286, delta_r13_ps=8.024528, delta_cc0_ps=23.800850)

    def test_continued_quoted_sigma_string_is_zeroed_completely_in_the_flow(self):
        for new in ('values ("\\\n0.005");', 'values ("0.00\\\n5");'):
            self.sigma_flow_passes('values ("0.005");', new)

    def test_spef_values_beyond_float32_fail_before_and_after_scaling(self):
        for value in ('1.0e39', '1.0e100', '3.0e38'):  # 3e38 x 1.3 overflows only after the rewrite
            self.valid(self.edited_summary('--spef', CHAIN_RESISTOR, f'1 u1:Y u2:A {value}', 'float32', msg=value))
        for unit, token in (('*R_UNIT 1 OHM', '*R_UNIT 1.0e39 OHM'), ('*R_UNIT 1 OHM', '*R_UNIT 1 MOHM'),
                            ('*C_UNIT 1 PF', '*C_UNIT 1.0e39 PF')):
            text = spef(unit, token)
            if 'MOHM' in token:
                text = text.replace(CHAIN_RESISTOR, '1 u1:Y u2:A 1.0e33')
            self.refuses(text, msg=token)
        for line, new in (('*D_NET y 0.010', '*D_NET y 1.0e39'), ('1 u3:Y y 400', '1 u3:Y y 1.0e39')):
            self.refuses(spef(line, new), msg=new)
        self.refuses(spef('*CAP\n1 a 0.005', '*INDUC\n1 a u1:A 1.0e39\n*CAP\n1 a 0.005'))
        self.assertTrue(probe.rewrite_spef(spef(CHAIN_RESISTOR, '1 u1:Y u2:A 1.0e38')))

    def test_sigma_is_validated_in_lib_even_when_pocv_lib_is_given(self):
        args = self.args()
        lib, pocv = self.path(args, '--lib'), self.tmp / 'pocv.lib'
        pocv.write_text(FIXTURE_LIB, encoding='utf-8')
        self.edit(args, '--lib', 'values ("0.005");', 'values ("NaN");')
        self.assertIn('ocv_sigma', self.outcome('FAIL', *args, '--pocv-lib', str(pocv))['summary'])
        lib.write_text(FIXTURE_LIB, encoding='utf-8')
        self.outcome('PASS', *args, '--pocv-lib', str(pocv))

    def test_duplicate_d_net_for_one_resolved_net_fails_before_timing(self):
        net = 'y'
        for ohms in (('400', '4000'), ('4000', '400')):
            text = FIXTURE_SPEF
            block = text[text.index('*D_NET y'):]
            first, second = (block.replace('1 u3:Y y 400', f'1 u3:Y y {o}') for o in ohms)
            args = self.with_spef(text[:text.index('*D_NET y')] + first + second)
            with mock.patch.object(probe, 'run_sta', side_effect=AssertionError('timed a duplicate net')):
                record = self.outcome('FAIL', *args, msg=ohms)
            self.assertIn(f'Duplicate *D_NET for net {net}', record['summary'])
            self.valid(record)

    def test_single_record_coupling_capacitor_is_accepted_like_opensta_does(self):
        # The one record may name the local endpoint first or the remote one first; the timing is identical.
        for order in ('u1:Y u2:Y', 'u2:Y u1:Y'):
            args = self.edited_input('--spef', *half_cap_edits(order))
            self.pins(self.outcome('PASS', *args, msg=order), baseline_arrival_ps=191.005766, delta_r13_ps=7.943,
                delta_cc0_ps=22.090, delta_lvf_ps=36.742)

    def test_zero_ohm_alias_fixtures_through_the_cli(self):
        seen = [self.spef_outcome('PASS', text)['metrics']['spef_coupling_caps']
                for text in (self.zero_ohm_spef(True), self.collapsed_spef())]
        self.assertEqual(seen, [2, 2])

    def test_underflowing_coupling_capacitor_fails_through_the_cli(self):
        edits = [(f'3 {pins} 0.015', f'3 {pins} 1e-40') for pins in ('u1:Y u2:Y', 'u2:Y u1:Y')]
        self.summary_contains('underflows', 'FAIL', *self.edited_input('--spef', *edits))

    def test_zero_padded_integer_spef_tokens_do_not_crash_the_cli(self):
        for old, new in PADDED_SPEF:
            code, record = run(*self.edited('--spef', old, new))
            self.assertIn(code, (0, 1), old)
            self.valid(record)
            self.assertNotIn('did not run', record['summary'], 'a tool-start failure, not input handling')
            if code:
                self.assertEqual(record['verdict'], 'FAIL')

    def test_pin_load_on_every_conn_and_ports_line_through_the_cli(self):
        for old, new in PIN_LOAD_FORMS:
            for load, ok in PIN_LOADS:
                code, record = run(*self.edited('--spef', old, new.format(load)))
                self.valid(record)
                self.assertEqual((code, record['verdict']), (0, 'PASS') if ok else (1, 'FAIL'),
                                 (old, load, record['summary']))

    def test_record_on_a_section_header_line_through_the_cli(self):
        alone = self.baseline_metrics()
        record = self.edited_spef('PASS', '*RES\n1 u1:Y u2:A 800', '*RES 1 u1:Y u2:A 800')
        self.same(record['metrics'], alone, 'spef_resistors delta_r13_ps delta_cc0_ps baseline_arrival_ps', delta=1e-9)
        self.assertEqual(record['metrics']['spef_resistors'], 4)
        for load in ('-0.002', '1e99'):
            self.edited_spef('FAIL', '*CONN\n*P a I\n', f'*CONN *P a I *L {load}\n', msg=load)

    def test_coupling_that_is_zero_in_the_component_opensta_reads_is_unsupported_like_scalar_zero(self):
        record = self.spef_outcome('INCONCLUSIVE', self.triplet_coupling())
        self.assertEqual(self.controls(record)['cc_zero'], 'UNSUPPORTED')
        self.assertEqual(record['metrics']['spef_coupling_caps'], 0)
        self.assertLess(record['metrics']['delta_cc0_ps'], probe.NOISE_FLOOR_PS)

    def test_section_and_record_tokens_mid_line_through_the_cli(self):
        alone = self.baseline_metrics()
        for net in ('a', 'y'):
            self.flow_like(alone, self.with_spef(self.joined_res(net, 'cap')[1]), msg=net)
        for load in ('-0.002', '1e99'):
            self.assertEqual(self.spef_code('*CONN\n*P a I\n', f'*CONN *P a I *L {load}\n'), 1, load)

    def test_zero_ohm_join_with_a_zero_active_triplet_component_through_the_cli(self):
        split = self.zero_ohm_spef(True)
        seen = [self.spef_outcome('PASS', text)['metrics'] for text in
                (split, split.replace('2 n1:1 u1:Y 0\n', '2 n1:1 u1:Y 0:1:1\n'))]
        self.same(seen[0], seen[1], 'spef_resistors spef_coupling_caps delta_r13_ps delta_cc0_ps baseline_arrival_ps',
                  delta=1e-9)
        self.assertEqual((seen[1]['spef_resistors'], seen[1]['spef_coupling_caps']), (4, 2))

    def test_quoted_header_strings_through_the_cli(self):
        alone = self.baseline_metrics()
        for text in ('tool for *D_NET example 0 *RES 1 node1 node2 400 *END syntax', 'tool with *RES keyword'):
            self.flow_like(alone, self.edited('--spef', PROGRAM, f'*PROGRAM "{text}"'), msg=text)

    def test_multiline_strings_and_block_comments_through_the_cli(self):
        alone = self.baseline_metrics()
        for header in self.HEADERS[:3]:
            self.flow_like(alone, self.edited('--spef', PROGRAM, header), msg=header)

    def test_staged_spef_files_keep_crlf_and_comments_byte_for_byte(self):
        keep = '/* line one\r\n' + self.HIDDEN + '\r\nline three */'
        text = spef(PROGRAM, '*PROGRAM "a\ntwo"\n' + keep.replace('\r\n', '\n'))
        text = text.replace(MUTUAL_CAP, f'{MUTUAL_CAP} {keep} // trail')
        text = text.replace('1 a 0.005\n2 u1:A', f'1 a 0.005 {keep} 2 u1:A')
        record, staged = self.staged_run('PASS', text.replace('\n', '\r\n').replace('\r\r\n', '\r\n'))
        self.assertEqual(record['metrics']['spef_resistors'], 4)
        self.assertEqual(sorted(staged), ['base.spef', 'cc0.spef', 'r13.spef'])
        for name, body in staged.items():
            self.assertNotRegex(body, r'(?<!\r)\n', name)
            self.assertIn('"a\r\ntwo"\r\n' + keep, body, name)
            self.assertEqual(body.count(keep), 3, name)
            self.assertIn('// trail', body, name)
            self.assertEqual('3 u1:Y u2:Y' in body, name != 'cc0.spef', name)

    def test_comment_between_two_ground_rows_through_the_cli(self):
        alone = self.baseline_metrics()
        for old, new in (('1 a 0.005\n2 u1:A', '1 a 0.005 /*\n' + self.HIDDEN + '\n*/ 2 u1:A'),
                         (MUTUAL_CAP, '3 u1:Y /*\n' + self.HIDDEN + '\n*/ u2:Y 0.015 // t')):
            self.flow_like(alone, self.edited('--spef', old, new), msg=new)

    def test_spaced_and_commented_triplets_match_compact_ones_through_opensta(self):
        for old, (compact, *spaced) in self.TRIPLETS:
            reference = None
            for new in (compact, *spaced):
                text = spef(old, new, 1)
                record, staged = self.staged_base(text, msg=new)
                metrics = {k: v for k, v in record['metrics'].items() if k.startswith(('delta_', 'baseline_'))}
                reference = reference or metrics
                self.assertEqual(metrics, reference, new)
                if 'first corner' in new:
                    self.assertIn('/* first corner */', staged['cc0.spef'])
                    self.assertNotIn('3 u1:Y', staged['cc0.spef'])
                if '1200' in new:
                    self.assertEqual(len(re.findall(r'1560\.0\D+1040\.0\D+520\.0', staged['r13.spef'])), 1, new)

    def test_spaced_induc_triplet_matches_compact_one_through_opensta(self):
        runs = []
        for row in ('1 u1:Y u2:A 0.001:0.002:0.003', '1 u1:Y u2:A 0.001 : 0.002 /* m */\n : 0.003'):
            text = spef('1 u1:Y u2:A 800\n*END', '1 u1:Y u2:A 800\n*INDUC\n' + row + '\n*END', 1)
            record, _ = self.staged_base(text)
            runs.append(record['metrics']['baseline_arrival_ps'])
        self.assertEqual(runs[0], runs[1])

    def test_end_comment_without_final_newline_fails_like_opensta(self):
        tail = FIXTURE_SPEF[:-len('*END\n')]
        self.staged_run('FAIL', tail + '*END // comment')
        self.staged_run('PASS', tail + '*END // comment\n')

    def test_base_spef_is_the_callers_exact_bytes(self):
        split = '/* line one\n*D_NET fake 0 *RES 1 dummyA dummyB 400 *END\nline three */'
        for old, new in (('1 a 0.005\n2 u1:A 0.005', '1 a 0.005 /*\n' + self.HIDDEN + '\n*/ 2 u1:A 0.005'),
                         ('1 a 0.005\n2 u1:A 0.005', '1 a 0.005 /* between */ 2 u1:A 0.005'),
                         (MUTUAL_CAP, f'3 u1:Y u2:Y {split}\n  0.015')):
            text = spef(old, new, 1)
            record, staged = self.staged_run('PASS', text)
            self.assertEqual(record['metrics']['spef_resistors'], 4, new)
            self.assertEqual(staged['base.spef'], text, new)
            if split in new:
                self.assertEqual(staged['cc0.spef'].count(split), 1)
                self.assertNotIn('3 u1:Y', staged['cc0.spef'])

    def test_split_and_one_line_records_give_the_same_flow_result_through_opensta(self):
        words = re.findall(r'"[^"]*"|\S+', self.rich_spef())
        groups = [[spef(old, new, 1) for new in (joined, split)] for old, joined, split in self.PENDING]
        groups.append([self.rich_spef(), '\n'.join(words) + '\n', ' '.join(words) + '\n'])
        for group in groups:
            reference = None
            for text in group:
                record, _ = self.staged_base(text, msg=text[:200])
                metrics = {k: v for k, v in record['metrics'].items() if k.startswith(('delta_', 'baseline_', 'spef_'))}
                reference = reference or metrics
                self.assertEqual(metrics, reference, text[:200])

    def test_a_missing_value_before_the_next_record_fails_the_flow(self):
        for old, new in (('*D_NET n1 0.040', '*D_NET n1 /* lead */'), ('*P a I', '*P a I *L /* lead */')):
            record, _ = self.staged_run('FAIL', spef(old, new, 1), msg=new)
            self.assertNotIn('baseline_arrival_ps', record['metrics'])

    def test_stored_float32_unit_scale_that_rounds_to_zero_fails_before_timing(self):
        record = self.edited_summary('--spef', '*C_UNIT 1 PF', '*C_UNIT 7.00649233e-34 PF', 'underflows')
        self.assertNotIn('baseline_arrival_ps', record['metrics'])


class PackagedProbeTests(unittest.TestCase):
    def test_old_import_path_is_the_package_module_and_it_never_loads_checks(self):
        from generators.zprobe import sta_audit
        from tests.test_zprobe_match_audit import checks_imports
        self.assertIs(probe, sta_audit)
        self.assertEqual(checks_imports(Path(sta_audit.__file__).read_text()), [])
        cases = [({'TOOLS_PREFIX': '/nonexistent/prefix'}, 1, 'FAIL')] + ([] if FAST else [({}, 0, 'PASS')])
        for change, code, verdict in cases:
            done = subprocess.run([sys.executable, '-B', '-c', BLOCKED], cwd=Path(__file__).resolve().parents[1],
                                  env=dict(os.environ, **change), capture_output=True, text=True, timeout=300)
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            record = json.loads(done.stdout)
            self.assertEqual((record['verdict'], record['metrics']['waveform_bytes_retained']), (verdict, 0))

    def test_a_set_tools_prefix_pins_opensta_and_path_serves_only_without_one(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ), contextlib.chdir(temp):
            root, work = Path(temp).resolve(), Path(temp).resolve() / 'work'
            work.mkdir()

            def install(folder):
                (root / folder).mkdir(parents=True)
                (root / folder / 'sta').write_text(f'#!/bin/sh\necho {folder}\necho ZPSA_DONE\n')
                (root / folder / 'sta').chmod(0o755)

            def ran():
                return probe.run_sta(work, 'base', '').split()[0]

            install('path')
            os.environ.update(PATH=str(root / 'path'), TOOLS_PREFIX=str(root / 'pin'))
            with mock.patch.object(probe.manifest, 'ROOT', root):
                self.assertRaisesRegex(probe.AuditError, 'did not run', ran)  # pinned and missing: no fallback
                install('pin/bin')
                self.assertEqual(ran(), 'pin/bin')
                del os.environ['TOOLS_PREFIX']
                self.assertEqual(ran(), 'path')
                os.environ['PATH'] = 'path'  # a relative entry is taken from the caller's directory
                self.assertEqual(ran(), 'path')
                os.environ['PATH'] = str(work)
                self.assertRaisesRegex(probe.AuditError, 'did not run', ran)  # neither place has one
                os.environ['PATH'] = str(root / 'path')
                held, sta = root / 'build/tools/bin', root / 'build/tools/bin/sta'
                for make in (lambda: sta.mkdir(parents=True), lambda: (sta.rmdir(), sta.symlink_to('gone')),
                             lambda: (sta.unlink(), held.rmdir(), held.touch()), lambda: (held.unlink(), held.symlink_to('gone'))):
                    make()  # a directory, a dangling link, a file or a dangling link as bin/: PATH stays out
                    self.assertRaisesRegex(probe.AuditError, 'did not run.*build/tools', ran)
                held.unlink()
                install('build/tools/bin')
                self.assertEqual(ran(), 'build/tools/bin')  # the build tree's comes before PATH
