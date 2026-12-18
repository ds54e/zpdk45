# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pathway attribution, directed repair and the ideal-element ledger of the SAR write coupon."""
import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks.digital.harvest_replay import body_digest
from examples.mixed.bundle_sar_write import fixture, replay
from generators.mixed import sar_write_closed_loop as loop
from generators.zprobe.schema import validate_receipt

DATA, QUIET = json.loads(fixture.CASE), dict.fromkeys(replay.MASKS, 0.)
GOLDEN = (DATA['cards'][:-1], {(a, b): c for a, b, c in DATA['nominal']})
SUBCKT, STORED = replay.deck_from_fixture(DATA['cards'], GOLDEN[1]), DATA['reference_masks_v']
TRACE, IDLE = [(10, 0, 0, 0), (11, 1e-3, 1e-3, .5), (12, 0, 0, 0)], 'd0 = 0\nh0 = 0\nq0 = 0\n'


def netlist(r_pkg=8.0, mask='111'):  # Capture the testbench text without a simulator.
    seen = []
    loop._testbench(lambda *args: seen.append(args[2]) or IDLE, SUBCKT, TRACE, mask, r_pkg)
    return seen[0]


def audit(text, r_pkg=8.0, **options):
    declared = loop.declared_boundaries(GOLDEN[0][0].split()[2:], r_pkg, TRACE, '111')
    return loop.audit_ideal_ledger(text, declared, **{'extracted': SUBCKT.splitlines(), **options})


def response(**effects):
    return {mask: sum(effects.get(p, 0.) for p, bit in zip('PSW', mask) if bit == '1') for mask in replay.MASKS}


class DecisionAndLedgerTests(unittest.TestCase):
    def test_replay_boundary_comments_and_directives(self):
        def check(line):
            replay.check_boundaries(f'title\n{line}\n.end\n')

        with self.subTest('standard SPICE comments and longer identifiers'):
            check('*** section banner ***\n*comment\n* comment\nRplain hertz_node temper_ref 10')
        for variable in ('temper', 'hertz', 'TeMpEr', 'HERTZ'):
            with self.subTest(variable=variable), self.assertRaisesRegex(replay.BoundaryError, 'rres'):
                check(f"Rres a b '{variable} > 20 ? 10 : 1e9'")
        for tag in ('.hdl', '.inc', '.include', '.lib', '.splice', '.csparam', '.func',
                    '.alter', '.verilog', '.unknown'):
            with self.subTest(tag=tag), self.assertRaisesRegex(replay.BoundaryError,
                                                               f'unscanned netlist input {tag}'):
                check(f'{tag} "addon.osdi"')
        for line in ('+ 10', '# comment', '*#echo command'):
            with self.subTest(line=line), self.assertRaises(replay.BoundaryError):
                check(line)

    def test_replay_boundary_checks_subcircuit_defaults(self):
        deck = ("title\nV1 a 0 1\n.subckt rcell p n {} rval={}\n"
                "Rres p n {{rval}}\n.ends rcell\nXcell a 0 rcell\n.end\n")
        for marker in ('params:', ''):
            replay.check_boundaries(deck.format(marker, '1000'))
            for value in ("'temper*2'", '{HERTZ+1}'):
                with self.subTest(marker=marker, value=value), self.assertRaisesRegex(replay.BoundaryError, r'\.subckt'):
                    replay.check_boundaries(deck.format(marker, value))

    def test_replay_boundary_rejects_chained_control_commands(self):
        deck = 'title\n.control\n{}\n.endc\n.end\n'
        replay.check_boundaries(deck.format('set klu\nop\nprint v(a)'))
        for line in ('set klu ; alter vref = 10 ; source evil.cir ; shell id', 'op ; shell id',
                     'print `id`', 'set x = $(id)', 'let y = $a'):
            with self.subTest(line=line), self.assertRaisesRegex(replay.BoundaryError, 'simulator command'):
                replay.check_boundaries(deck.format(line))

    def test_replay_boundary_requires_the_exact_bootstrap_drive(self):
        header, *elements, close = replay.BOOTSTRAP.strip().splitlines()
        wrap = lambda *lines: 'title\n' + '\n'.join(lines) + '\n.end\n'
        replay.check_boundaries(wrap(header, *elements, close))
        replay.check_boundaries(wrap(header, *elements[::-1], close))  # Element order is free.
        for name, lines in (('permuted', ('.subckt bootstrap_drive gate track vin', *elements, close)),
                            ('missing', (header, elements[0], close)),
                            ('duplicate', (header, elements[0], *elements, close)),
                            ('empty', (header, close)),
                            ('extra port', ('.subckt bootstrap_drive vin track gate extra', *elements, close))):
            with self.subTest(name), self.assertRaises(replay.BoundaryError):
                replay.check_boundaries(wrap(*lines))

    def test_replay_boundary_rejects_sources_and_coupled_elements_in_subcircuits(self):
        deck = 'title\nVref ref 0 1\n.subckt sar_cdac dac held\nCc dac held 1f\n{}\n.ends sar_cdac\n.end\n'
        replay.check_boundaries(deck.format('Rleak held 0 1e9'))
        for line in ('Vcheat dac 0 PWL(0 0 1n 1)', 'Icheat 0 held PULSE(0 1u 0 1n 1n 1u 2u)',
                     'Kcouple l1 l2 0.9', 'Ocheat dac 0 model', 'Pcheat dac 0 model', 'Ucheat dac 0 model',
                     'Ycheat dac 0 model', 'Bcheat dac 0 v=1', 'Ecopy dac 0 held 0 1'):
            with self.subTest(line=line), self.assertRaisesRegex(replay.BoundaryError, 'inside subcircuit'):
                replay.check_boundaries(deck.format(line))

    def test_replay_library_continuation_across_blank_lines(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, section in replay.MODELS:
            (work/name).write_text(f'.lib {section}\n.model nch nmos\n \n+ vth0=0.4\n.endl {section}\n')
        cards, _ = replay.libraries(work)
        self.assertEqual(cards.splitlines(), ['.model nch nmos vth0=0.4'] * len(replay.MODELS))

        name, section = replay.MODELS[-1]
        (work/name).write_text(f'.lib {section}\n\n+ vth0=0.4\n.endl {section}\n')
        with self.assertRaisesRegex(ValueError, 'continuation'):
            replay.libraries(work)

    def test_replay_rejects_ambiguous_or_nonfinite_fixture_json(self):
        for case, reason in (
            ('{"key":0,"key":1}\n', 'digest mismatch'),
            ('{"key":NaN}\n', 'non-standard JSON constant'),
            ('{"key":1e999}\n', 'Out of range float'),
        ):
            with self.subTest(case=case), patch.multiple(fixture, CASE=case, DIGEST=sha256(case.encode()).hexdigest()):
                with self.assertRaisesRegex(ValueError, reason):
                    replay.replay_fixture(None, None)

    def test_mask_decomposition_and_repairs_stay_in_their_pathway(self):
        terms = dict(P=1., S=2., W=3., PS=4., PW=5., SW=6., PSW=9.)
        volts = {mask: 7. + sum(value for name, value in terms.items()
                                if all(mask['PSW'.index(p)] == '1' for p in name)) for mask in replay.MASKS}
        result = loop.decompose(volts)
        found = ({name: result['delta_'+name] for name in terms}, [result['shapley_'+p] for p in 'PSW'])
        self.assertEqual(found, (terms, [8.5, 10., 11.5]))
        [self.assertRaises(ValueError, loop.decompose, volts | {'101': v}) for v in (float('nan'), 1e999, True, '0')]
        self.assertRaises(ValueError, loop.decompose, dict.fromkeys(replay.MASKS[1:], 0.))
        cards = [card for card in GOLDEN[0] if not card.startswith('Xguard')]
        faulty = (cards, GOLDEN[1] | {('fine', 'wr'): 6e-17, ('dac', 'fine'): 1e-15})
        (wired, caps), r_pkg = loop.apply_repair('W', faulty, GOLDEN, 16.)
        self.assertEqual((wired, r_pkg, caps.get(('fine', 'wr'))), (cards, 16., GOLDEN[1].get(('fine', 'wr'))))
        (guarded, caps), _ = loop.apply_repair('S', faulty, GOLDEN, 8.)
        self.assertCountEqual(guarded, GOLDEN[0])
        self.assertEqual((caps[('fine', 'wr')], caps[('dac', 'fine')]), (6e-17, 1e-15))
        self.assertEqual([loop.apply_repair('P', faulty, GOLDEN, r) for r in (16., 4.)], [(faulty, 8.), (faulty, 4.)])

    def test_ambiguous_tie_is_inconclusive(self):
        for above in (1.005e-3, 1.01e-3):  # Within the resolution floor, and exactly on it.
            tie = loop.diagnose(response(P=1e-3, S=above), QUIET)
            self.assertEqual((tie['verdict'], tie['dominant'], tie['candidates'], tie['probe']['discriminates']),
                             ('INCONCLUSIVE', 'INDISTINGUISHABLE', ['P', 'S'], ['P', 'S']))
        clear = loop.diagnose(response(P=1e-3, S=1.02e-3), QUIET)
        self.assertEqual((clear['verdict'], clear['dominant'], clear['probe']), ('FAIL', 'S', None))
        shift = loop.diagnose(dict.fromkeys(replay.MASKS, 2e-3), QUIET)['candidates']  # No aggressor involved.
        small = [loop.diagnose(response(**e), QUIET)['verdict'] for e in (dict(W=9e-6), dict(P=6e-6, S=6e-6))]
        self.assertEqual((shift, small), (['quiet_offset', 'P', 'S', 'W'], ['PASS', 'INCONCLUSIVE']))
        self.assertNotEqual(loop.diagnose(response(W=1.01e-3), response(W=1e-3))['verdict'], 'PASS')  # At the limit.
        [self.assertEqual(loop.diagnose(response(P=v), QUIET, limit_v=v+5e-13)['verdict'], 'PASS') for v in (0., 1e-3)]
        [self.assertRaises(ValueError, loop.diagnose, QUIET, QUIET, limit_v=v) for v in (0, -1, 1, float('nan'))]

    def test_unlisted_behavioral_element_fails_ledger(self):  # The clean netlists first: they are fully declared.
        for r in (8., 16.):
            found = [audit(netlist(r), r)[k] for k in ('verdict', 'unlisted_ideal_elements', 'ideal_element_count')]
            self.assertEqual(found, ['PASS', [], 40])
        self.assertEqual(audit(netlist(16))['unlisted_ideal_elements'], ['rpkg rail ref 16', 'missing rpkg rail ref 8'])
        self.assertEqual([audit(netlist(mask=m))['verdict'] for m in replay.MASKS], ['FAIL']*7+['PASS'])  # Only 111.
        seen = []  # The recorder returns no waveform, so the trace function must refuse.
        self.assertRaises(ValueError, loop._bind(replay.write_trace, spice=lambda *a: seen.append(a[2]) or ''), 0, '')
        self.assertEqual([*loop.audit_ideal_ledger(seen[0], loop.WRITE_BANK).values()][:2], ['PASS', 5])
        result = audit((clean := netlist())+'\nBcheat out 0 v=0')
        self.assertEqual((result['verdict'], result['unlisted_ideal_elements']), ('FAIL', ['bcheat out 0 v=0']))
        extras = ('Bcheat out\n* between\n+ 0 v=0 ; note', 'Ecl held 0 cm 0 1', 'Gcl held 0 cm 0 1', 'Hcl held 0 vcm 1',
                  'Rshunt held 0 1', 'Rh held 0 100g', 'Vclamp held 0 0', 'Lcl held 0 1n', '.subckt open a b', '// x',
                  'Xextra vin track held bootstrap_drive', 'Mcl held 0 0 0 nch', '.options rshunt=1', '.ic v(held)=0',
                  '.include other.cir', '*# alter rh = 1', 'Acl held 0 model', '.subckt res_poly a b\nRs a b 1\n.ends')
        edits = (('Rh held 0 100g', 'Rh held 0 1'), ('drive gate 20', 'drive gate 0'), ('l 0 0.44', 'l 0 0'),
                 ('v(track)*(1+v(vin))', 'v(vin)'), ('Cpex0 ', 'Cpex0 held '), ('Rh ', 'hold/Rh '),
                 ('Isubsignal ', '*'), ('\nVwiresignal wr 0 ', '\nVwiresignal wr 0 0\n*'))
        for text in (*(clean+'\n'+extra for extra in extras), *(clean.replace(old, new, 1) for old, new in edits)):
            self.assertEqual(audit(text)['verdict'], 'FAIL', text[-80:])
        self.assertEqual(audit(clean.replace('.ends', 'Bcheat out 0 v=0\n.ends', 1))['ideal_element_count'], 41)
        scope = 'h'*120  # A long scope name must not hide which elements are at fault.
        named = audit(f'{clean}\n.subckt {scope} a\nb_one a 0 v=0\nb_two a 0 v=0\n.ends')['unlisted_ideal_elements']
        self.assertEqual(named[1:3], [f'{scope}/b_one a 0 v=0', f'{scope}/b_two a 0 v=0'])
        refused = [audit(clean, extracted=()), audit(clean, library='Rx a 0 1', models='Rx a 0 1'), *(  # Files too.
            loop.audit_ideal_ledger(*case) for case in (('', {'convenient_clamp': []}), ('+ 5', {}), ('', {})))]
        self.assertEqual([row['verdict'] for row in refused], ['FAIL']*5)
        [self.assertRaises(ValueError, audit, clean+'\n'+card) for card in ('* x\rBcheat out 0 v=0', "Rbad a b '1;'")]

    def test_measurement_audits_the_deck_the_library_and_the_reference(self):
        self.enterContext(patch.object(loop, '_isolated', lambda a, **k: subprocess.CompletedProcess(a, 0, IDLE, '')))
        bench, lib, render = object.__new__(loop.Bench), replay.libraries(loop.MODEL_DIR)[0], replay.deck_from_fixture
        vars(bench).update(tool=None, lib=lib+'\nRcheat held 0 1k', trace=TRACE, golden=GOLDEN, golden_v=QUIET,
                           models={}, write_ledger=dict(unlisted_ideal_elements=[], ideal_element_count=5))
        added = '.ends', 'Cpex9999 held vss 1p\n.ends'  # Only the rendered deck has this capacitor.
        with patch.object(replay, 'deck_from_fixture', lambda *args: render(*args).replace(*added)):
            bench.golden_ledger, bench.lib = bench.measure(GOLDEN)[1], lib  # Only the reference run is faulty.
        names = ['library differs from the model files', 'library/rcheat held 0 1k', 'sar_cdac/cpex9999 held vss 1p']
        seal = (record := loop.diagnose_and_repair(bench=bench)).pop('sha256')  # Hashed without a final newline.
        found = [record['verdict'], record['unlisted_ideal_elements'], record['metrics']['ideal_element_count'], seal]
        self.assertEqual(found, ['FAIL', names, 47, body_digest(record)])  # 45 + 2 cards.

    def test_no_check_imports_and_python_39_syntax(self):
        probe = 'import sys, generators.mixed.sar_write_closed_loop; print("checks" in sys.modules)'
        run = subprocess.run([sys.executable, '-B', '-c', probe], cwd=Path(__file__).parents[1],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual((run.returncode, run.stdout.strip()), (0, 'False'), run.stderr)
        [ast.parse(path.read_text(), feature_version=(3, 9)) for path in (Path(loop.__file__), Path(__file__))]


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'runs ngspice and KLayout')
class LiveClosedLoopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.enterClassContext(patch.object(tempfile, 'tempdir', str(cls.scratch)))
        cls.bench = loop.Bench()

    def run_case(self, verdict, dominant, failed=(), **case):
        record = validate_receipt(loop.diagnose_and_repair(bench=self.bench, **case))
        self.assertEqual(record.pop('sha256'), body_digest(record))  # The replay verifier's own digest.
        self.assertEqual((record['verdict'], record['dominant_pathway']), (verdict, dominant), record['summary'])
        self.assertEqual([row['control_id'] for row in record['negative_controls'] if not row['passed']], list(failed))
        metrics, keys = record['metrics'], ('ideal_element', 'declared_boundary', 'unlisted_ideal_element')
        self.assertEqual([metrics[key+'_count'] for key in keys] + [metrics['waveform_bytes_retained']], [45, 5, 0, 0])
        self.assertEqual(list(self.scratch.iterdir()), [])
        return metrics | {'seen': record['negative_controls'][1]['observed'], 'after': metrics['after_disturbance_v']}

    def test_faults_fail_before_and_pass_after_their_directed_repair(self):
        self.assertEqual((self.bench.golden[0], replay.changed(self.bench.golden_v, STORED)), (GOLDEN[0], False))
        for fault, pathway in (('cdac_top_aggressor', 'W'), ('guard_ring_removed', 'S')):
            metrics = self.run_case('PASS', pathway, fault=fault)
            self.assertTrue(metrics['after_disturbance_v'] < loop.LIMIT_V < metrics['before_disturbance_v'], metrics)
        for verdict, r in (('PASS', 16.), ('FAIL', 4.)):  # A repair must never enlarge the package effect.
            row = self.run_case(verdict, 'P', r_pkg=r)
            self.assertLessEqual(*(abs(row[s+'_mask_100_v']-row[s+'_mask_000_v']) for s in ('after', 'before')), r)

    def test_wrong_pathway_repair_stays_fail(self):
        for fault, pathway, wrong in (('cdac_top_aggressor', 'W', 'S'), ('guard_ring_removed', 'S', 'W')):
            metrics = self.run_case('FAIL', pathway, fault=fault, repair=wrong)
            self.assertTrue(metrics['repair_changed_elements'] > 0 and metrics['after_disturbance_v'] > loop.LIMIT_V)
        unnamed, w = ('fault_before_repair_fails', 'fault_attributed_as_injected'), 'cdac_top_aggressor'
        for fix, ids in ((None, unnamed), ('W', (unnamed[0], 'fault_exceeds_limit', unnamed[1]))):  # Then at the limit.
            row = self.run_case('INCONCLUSIVE', 'INDISTINGUISHABLE', ids, fault=w, repair=fix, resolution_v=.01,
                                limit_v=row['before_disturbance_v'] if fix else loop.LIMIT_V)
            self.assertEqual((row['repair_changed_elements'] > 0, row['seen']), (fix == 'W', 'INCONCLUSIVE'))
        self.run_case('FAIL', 'W', ['fault_exceeds_limit'], fault=w, limit_v=row['before_disturbance_v'])  # Not above.
        self.assertLess(self.run_case('FAIL', 'P', unnamed[1:], fault=w, r_pkg=16., limit_v=.002)['after'], .002)
