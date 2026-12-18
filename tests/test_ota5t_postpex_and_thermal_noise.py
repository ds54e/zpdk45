# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""OTA repair under lumped parasitics and the thermal-noise verifier, with live negative controls."""
import ast, hashlib, json, math, os, tempfile, unittest
from pathlib import Path
from unittest import mock

from examples.analog.bundle_sizing import replay
from generators.analog import ota5t_postpex as ota
from models.mc import generate, targets as mismatch_targets
from tools.strict_io import canonical_json

CASE = json.loads((ota.ROOT / 'examples/analog/bundle_sizing/nominal.json').read_text())
CIRCUIT, TARGETS, METRICS = CASE['circuit'], CASE['targets'], ('gain_db', 'gbw_hz', 'pm_deg', 'headroom_v')
FIXTURE = dict(CIRCUIT, pair=dict(CIRCUIT['pair'], l=4e-7, w=1.0395e-5))  # calibrated length, same pair W/L
POINTS = [dict(polarity=p, l=9e-8, vgs=0.8, vds=1.0, temperature_c=27) for p in 'np']
fast = unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice 44.2')
no_spice = lambda: mock.patch.object(ota, '_spice', side_effect=AssertionError('a refused input reached SPICE'))


def fixed_input_replay(c, p, offsets):
    """A second netlist written here (only the ngspice runner is shared): both DC inputs held at vicm."""
    deck = ['fixed input replay', '.temp 27', f'.lib "{ota.OTA_LIBRARY}" tt', f'vdd vdd 0 {c["vdd"]!r}',
            f'ib vdd bias dc {c["ibias_a"]!r}', f'vip inp 0 dc {c["vicm"]!r} ac 0.5',
            f'vin inn 0 dc {c["vicm"]!r} ac -0.5', f'rs out far {p["r_out_ohm"]!r}', f'cl far 0 {c["cload_f"]!r}',
            f'cp far 0 {p["c_out_par_f"]!r}', f'cm load 0 {p["c_load_par_f"]!r}', f'ct tail 0 {p["c_tail_par_f"]!r}']
    for name, (role, *nodes) in replay.DEVICES.items():
        model, w, l = (c[role][key] for key in ('model', 'w', 'l'))
        extra = 'delvto={!r} mulu0={!r}'.format(*offsets[name]) if name in offsets else ''
        deck.append(f'{name} {" ".join(nodes)} {model} w={w!r} l={l!r} {extra}')
    prints = [f'print @{name}[{key}]' for name in replay.DEVICES for key in ('vds', 'vdsat')]
    log, (text,) = ota._spice(deck, ['op', *prints, 'ac dec 100 1 1e11', 'wrdata ac.txt v(far)'], ['ac.txt'])
    op = dict(line.split(' = ') for line in log.splitlines() if line.startswith('@'))
    headroom = min(abs(float(op[f'@{name}[vds]'])) - abs(float(op[f'@{name}[vdsat]'])) for name in replay.DEVICES)
    points = [(f, complex(re, im)) for f, re, im in (map(float, line.split()) for line in text.splitlines())]
    return {**replay._response(points), 'headroom_v': headroom}


def shard_receipt(**changes):
    """An r38 grid-shard receipt with the producer's field names and its own digest rule."""
    control = dict(control_id='ntnoi_2x_thermal_floor_doubles', expected='FAIL', observed='FAIL', passed=True)
    metrics = dict(points_measured=90, ntnoi_2x_ratio=1.9999983, gamma_min=0.14, gamma_max=6.6,
                   max_sum_rel_err=4.3e-16, max_transfer_rel_err=5.6e-16, waveform_bytes_retained=0)
    record = dict(dict(schema_version=1, case_id='v60-svt-noise-nfet-l50-tt', domain='analog', verdict='PASS',
                       summary='s', metrics=metrics, limit_ids=['limit.checked-transistor-instances'], levers=[],
                       indistinguishable_candidates=[], next_best_probe=None, consumer_gate='g',
                       negative_controls=[control], rows=[{'channel_floor_a2hz': 6.2e-26}] * 90), **changes)
    return canonical_json(dict(record, sha256=hashlib.sha256(canonical_json(record)[:-1]).hexdigest()))


class ContractTest(unittest.TestCase):
    def test_r38_shard_receipt_is_accepted_and_each_defect_is_refused(self):
        raw = shard_receipt()
        good = ota.load_sealed_receipt(raw)
        self.assertEqual(ota._thermal_family(good), good)
        edited = raw.replace(b'"points_measured":90', b'"points_measured":91')
        self.assertRaisesRegex(ValueError, 'sha256', ota.load_sealed_receipt, edited)
        metrics, control, rows = good['metrics'], good['negative_controls'][0], good['rows']
        failed = dict(control, observed='PASS', passed=False)
        judged = ('gamma_min', 'gamma_max', 'max_sum_rel_err', 'max_transfer_rel_err', 'waveform_bytes_retained')
        honest = dict(verdict='FAIL', levers=['x'], metrics=dict(metrics, max_sum_rel_err=1.0))
        ota._thermal_family(ota.load_sealed_receipt(shard_receipt(**honest)))  # a FAIL shard may report it
        with no_spice():
            for change in (
                    {'negative_controls': []}, {'negative_controls': [failed], 'verdict': 'FAIL', 'levers': ['x']},
                    {'rows': []}, {'rows': rows[1:]}, {'domain': 'digital'}, {'case_id': 'v60-svt-noise-nfet-l51-tt'},
                    {'waveform_bytes_retained': 1024}, *({'rows': rows[1:] + [row]} for row in
                      ({}, {'channel_floor_a2hz': 0.0}, {'channel_floor_a2hz': '6e-26'})),
                    *({'metrics': {k: v for k, v in metrics.items() if k != key}} for key in judged),
                    *({'metrics': dict(metrics, **bad)} for bad in
                      ({'waveform_bytes_retained': 1}, {'ntnoi_2x_ratio': 1.5}, {'gamma_min': -1.0},
                       {'gamma_min': 7.0}, {'gamma_min': 1.0, 'gamma_max': -1.0}, {'max_sum_rel_err': 1.0},
                       {'max_transfer_rel_err': 1e-8}, {'gamma_max': {'lower': 1.0, 'upper': 6.6}}))):
                self.assertRaisesRegex(ValueError, 'not a thermal-noise result', ota.verify_svt_thermal_noise,
                                       POINTS, receipts=[shard_receipt(**change)])

    def test_module_has_no_checks_import_and_both_files_parse_as_python39(self):
        for path in (Path(ota.__file__), Path(__file__)):
            tree = ast.parse(path.read_text(), feature_version=(3, 9))
            names = [node.module if isinstance(node, ast.ImportFrom) else alias.name for node in ast.walk(tree)
                     if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names]
            self.assertFalse([name for name in names if name.split('.')[0] == 'checks'], path.name)

    def test_mismatch_follows_the_shipped_generator_in_each_corner(self):
        pair, data, table, seen = FIXTURE['pair'], generate.load(), mismatch_targets.load(), set()
        scope = dict(ln=math.log, sqrt=math.sqrt, min=min, max=max, abs=abs, l=pair['l'], w=pair['w'])
        for corner in ('tt', 'ss', 'ff'):
            sv, sb = (eval(text, {}, scope) for text in generate.sigmas(data, table, 'n', corner))
            cross, ratio = (eval(generate.expr(t), {}, scope) for t in generate.ratios(data, 'n', corner))
            shift, mobility = ota.mismatch(pair, 3, corner)['m1']
            self.assertAlmostEqual(shift / (3 * (sv + cross * ratio * sb)), 1, delta=1e-9, msg=corner)
            self.assertAlmostEqual(mobility, math.exp(-3 * ratio * sb), delta=1e-12, msg=corner)
            seen.add((shift, mobility))
        self.assertEqual(len(seen), 3)

    def test_uncalibrated_length_with_mismatch_is_refused(self):  # zero mismatch needs no coefficient
        self.assertEqual(ota.mismatch(CIRCUIT['pair'], 0), {'m1': (0.0, 1.0), 'm2': (0.0, 1.0)})
        with no_spice():
            for call in (lambda: ota.mismatch(CIRCUIT['pair'], 0.25), lambda: ota.simulate(CIRCUIT, ota.PARASITICS),
                         lambda: ota.simulate(CIRCUIT, ota.PARASITICS, {}),
                         lambda: ota.diagnose_and_repair(CIRCUIT, ota.PARASITICS, TARGETS)):
                self.assertRaisesRegex(ValueError, 'drawn length 300 nm', call)

    def test_inputs_outside_the_contract_are_refused_before_simulation(self):
        off_grid = dict(FIXTURE, pair=dict(FIXTURE['pair'], w=1.0397e-5))
        with no_spice():
            for circuit, parasitics, targets in (
                    (off_grid, ota.PARASITICS, TARGETS), (FIXTURE, ota.PARASITICS, {}),
                    (dict(FIXTURE, ibias_a=0), ota.PARASITICS, TARGETS), (FIXTURE, {}, TARGETS),
                    (FIXTURE, dict(ota.PARASITICS, r_out_ohm=math.nan), TARGETS)):
                self.assertRaises(ValueError, ota.diagnose_and_repair, circuit, parasitics, targets)
            for key, value in (('c_tail_par_f', -1e-17), ('r_out_ohm', math.inf), ('c_load_par_f', math.nan),
                               ('mismatch_sigma', -1)):
                self.assertRaisesRegex(ValueError, 'parasitics', ota.simulate, FIXTURE, {**ota.PARASITICS, key: value})
            self.assertRaisesRegex(ValueError, 'parasitics', ota.simulate, FIXTURE, {'r_out_ohm': 0})
            for change in ({'w': 1.1932e-5}, {'l': 4e-8}, {'model': 'pfet_core'}):  # direct calls are refused too
                self.assertRaisesRegex(ValueError, 'pair', ota.simulate,
                                       dict(FIXTURE, pair=dict(FIXTURE['pair'], **change)), ota.PARASITICS)
            for freq_hz in (1e7, 9.9e7, math.nan):
                self.assertRaisesRegex(ValueError, 'floor', ota.verify_svt_thermal_noise, POINTS, freq_hz=freq_hz)
            for corner in ('xx', 'tt\n.include /dev/null', 'tt_mc', 'ss'):  # the noise library has no ss section
                self.assertRaisesRegex(ValueError, 'corner', ota.verify_svt_thermal_noise, POINTS, corner=corner)
            for circuit, fault in ((FIXTURE, 'short'), (dict(FIXTURE, fault='short'), 'open_mirror')):
                self.assertRaisesRegex(ValueError, 'fault', ota.diagnose_and_repair, circuit, ota.PARASITICS, TARGETS,
                                       fault=fault)

    def test_ingestion_refuses_edits_a_missing_digest_and_other_receipt_families(self):
        live = dict(white_ratio=1.0, flicker_to_thermal=0.1, max_flicker_to_thermal_ratio=0.1, freq_hz=1e10)
        noise = dict(case_id='svt-thermal-noise-bias', verdict='PASS', summary='s', levers=[], limit_ids=[],
                     metrics=dict(live, s_id_thermal_a2_hz=1e-24, ntnoi_2x_ratio=2.0), negative_controls=[
                         dict(control_id=ota.NOISE_CONTROL, expected='2', observed='2', passed=True)])
        good = ota._seal(**noise)
        reseal = lambda r: dict(r, sha256=ota._digest(r))  # the digest is right, so only the family check refuses
        earlier = reseal(dict(good, metrics=noise['metrics']))  # earlier local format: the count at top level only
        self.assertTrue(all(ota._thermal_family(ota.load_sealed_receipt(canonical_json(r))) for r in (good, earlier)))
        for bad in (dict(good, summary='t'), {k: v for k, v in good.items() if k != 'sha256'}):
            self.assertRaisesRegex(ValueError, 'sha256', ota.load_sealed_receipt, canonical_json(bad))
        self.assertEqual(good['metrics']['waveform_bytes_retained'], 0)
        kept = dict(good['metrics'], waveform_bytes_retained=1)  # counts that disagree, in each direction:
        others = [reseal(dict(base, **bad)) for base, bad in ((good, {'domain': 'digital'}), (good, {'metrics': kept}),
                  *((base, {'waveform_bytes_retained': 1024}) for base in (good, earlier)))]
        others += [ota._seal(**dict(noise, **change)) for change in (
            {'case_id': 'ota5t-postpex-closed-loop'}, {'metrics': {}}, {'negative_controls': []},
            *({'metrics': {k: v for k, v in noise['metrics'].items() if k != key}} for key in live),
            *({'metrics': dict(noise['metrics'], **bad)} for bad in (
                {'s_id_thermal_a2_hz': -1e-24}, {'ntnoi_2x_ratio': {'lower': 2.0, 'upper': 2.2}}, {'freq_hz': 1e7},
                {'white_ratio': 1.1}, {'flicker_to_thermal': 1.0}, {'max_flicker_to_thermal_ratio': 9.0})))]
        for record in others:
            with no_spice(), self.assertRaisesRegex(ValueError, 'not a thermal-noise result'):
                ota.verify_svt_thermal_noise(POINTS, receipts=[canonical_json(record)])

    def test_ntnoi_control_doubles_or_adds_the_parameter_in_core_models_only(self):
        card = '.model nfet_core.1 nmos (\n+ ntnoi=0.5\n+ )\n.model zpdk45_pfet_core.1 pmos (\n+ u0=1\n+ )\n'
        other, doubled = '.model nfet_hvt.1 nmos (\n+ ntnoi=0.5\n+ )\n', card.replace('=0.5', '=1')
        self.assertEqual(ota.double_ntnoi(card + other), doubled.replace('u0=1\n', 'u0=1\n+ ntnoi=2\n') + other)
        self.assertRaises(ValueError, ota.double_ntnoi, other)


@fast
class RepairNativeTest(unittest.TestCase):
    def test_without_parasitics_the_bench_reproduces_the_replay(self):
        measured = ota.simulate(CIRCUIT, dict.fromkeys(ota.PARASITICS, 0.0))
        reference = replay.simulate(CIRCUIT, ota.OTA_LIBRARY)
        for key in METRICS:
            self.assertAlmostEqual(measured[key] / reference[key], 1, delta=1e-6, msg=key)

    def test_closed_loop_repair_passes_an_independent_fixed_input_replay(self):
        with tempfile.TemporaryDirectory() as scratch, mock.patch.object(tempfile, 'tempdir', scratch):
            receipt = ota.diagnose_and_repair(FIXTURE, ota.PARASITICS, TARGETS)
            self.assertEqual(os.listdir(scratch), [])
        metrics, repaired = receipt['metrics'], receipt['repaired_circuit']
        self.assertEqual((receipt['verdict'], receipt['waveform_bytes_retained']), ('PASS', 0))
        self.assertEqual(metrics['waveform_bytes_retained'], 0)
        self.assertLess(metrics['before_gbw_hz'], TARGETS['gbw_hz_min'])
        self.assertEqual((receipt['failures_after'], receipt['parasitics']), ([], ota.PARASITICS))
        self.assertEqual([c['observed'] for c in receipt['negative_controls']], ['FAIL', 'FAIL'])
        shift, mobility = metrics['delvto_m1_v'], metrics['mulu0_m1']
        offsets = {'m1': (shift, mobility), 'm2': (-shift, 1 / mobility)}
        again = fixed_input_replay(repaired, ota.PARASITICS, offsets)
        self.assertEqual(replay.judge(again, TARGETS), [])
        for key in METRICS:
            self.assertAlmostEqual(again[key] / metrics[key], 1, delta=1e-6, msg=key)
        swapped = {'m1': offsets['m2'], 'm2': offsets['m1']}  # the other mismatch sign
        self.assertEqual(replay.judge(fixed_input_replay(repaired, ota.PARASITICS, swapped), TARGETS), [])
        self.assertEqual(replay.judge(replay.simulate(repaired, ota.OTA_LIBRARY), TARGETS), [])
        for role, key in ((role, key) for role in ('pair', 'load', 'tail') for key in 'wl'):
            self.assertAlmostEqual(repaired[role][key] / 5e-9, round(repaired[role][key] / 5e-9), places=6)
        self.assertEqual(ota.load_sealed_receipt(canonical_json(receipt)), receipt)
        large = ota.diagnose_and_repair(FIXTURE, dict(ota.PARASITICS, mismatch_sigma=3.0), TARGETS)
        self.assertEqual(large['verdict'], 'FAIL')  # no input trim hides the offset of a large mismatch
        self.assertLess(large['metrics']['gain_db'], 20)

    def test_open_mirror_primary_fault_fails_in_both_invocation_forms(self):
        for circuit, kwargs in ((FIXTURE, {'fault': 'open_mirror'}), (dict(FIXTURE, fault='open_mirror'), {})):
            receipt = ota.diagnose_and_repair(circuit, ota.PARASITICS, TARGETS, **kwargs)
            metrics = receipt['metrics']
            self.assertEqual((receipt['verdict'], receipt['fault']), ('FAIL', 'open_mirror'))
            for prefix in ('before_', ''):  # present from the first measurement to the last
                self.assertLess(metrics[prefix + 'gain_db'], 0)
                self.assertEqual((metrics[prefix + 'gbw_hz'], metrics[prefix + 'pm_deg']), (0.0, 0.0))
            self.assertEqual((metrics['unity_gain_reached'], metrics['unity_gain_crossed']), (0, 0))
            self.assertEqual(ota.load_sealed_receipt(canonical_json(receipt)), receipt)
        self.assertLess(ota.simulate(FIXTURE, ota.PARASITICS, fault='open_mirror')['gain_db'], 0)

    def test_each_missed_target_moves_its_own_lever(self):
        for word, circuit, parasitics, targets in (
                ('headroom', dict(FIXTURE, vicm=0.6), ota.PARASITICS, TARGETS),
                ('lengthen load', FIXTURE, ota.PARASITICS, dict(TARGETS, gain_db_min=35.5)),
                ('phase margin', FIXTURE, dict(ota.PARASITICS, c_load_par_f=5e-13),
                 dict(TARGETS, gbw_hz_min=3e7, pm_deg_min=79))):
            receipt = ota.diagnose_and_repair(circuit, parasitics, targets)
            self.assertEqual(receipt['verdict'], 'PASS', word)
            self.assertTrue(any(word in lever for lever in receipt['levers']), receipt['levers'])
        short = dict(CIRCUIT, pair=dict(CIRCUIT['pair'], l=1.2e-7, w=3.12e-6))  # steps to the next calibrated L
        receipt = ota.diagnose_and_repair(short, ota.PARASITICS, TARGETS)
        self.assertIn('lengthen pair at constant W/L for gain', receipt['levers'])
        self.assertAlmostEqual(receipt['repaired_circuit']['pair']['l'] * 1e9, 400, delta=1e-8)

    def test_unreachable_target_fails_at_the_bias_bound_and_a_toothless_control_blocks_pass(self):
        receipt = ota.diagnose_and_repair(FIXTURE, ota.PARASITICS, dict(TARGETS, gbw_hz_min=1e9))
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertAlmostEqual(receipt['metrics']['ibias_a_after'] / FIXTURE['ibias_a'], ota.IBIAS_MAX_SCALE)
        easy = dict(gain_db_min=-1e3, gbw_hz_min=0, pm_deg_min=-1e3, headroom_v_min=-10)
        receipt = ota.diagnose_and_repair(FIXTURE, ota.PARASITICS, easy)
        self.assertEqual((receipt['failures_after'], receipt['verdict']), ([], 'FAIL'))
        self.assertFalse(receipt['negative_controls'][0]['passed'])


@fast
class NoiseNativeTest(unittest.TestCase):
    def test_thermal_psd_follows_ntnoi_where_thermal_noise_dominates(self):
        for library in (ota.NOISE_LIBRARY, ota.OTA_LIBRARY):
            receipt = ota.verify_svt_thermal_noise(library=library)  # all 16 default bias points
            metrics = receipt['metrics']
            self.assertEqual((receipt['verdict'], metrics['points'], metrics['freq_hz']), ('PASS', 16, 1e10))
            self.assertEqual(metrics['waveform_bytes_retained'], 0)
            self.assertLess(metrics['max_flicker_to_thermal_ratio'], 0.25)
            for row in receipt['rows']:
                self.assertAlmostEqual(row['ntnoi_2x_ratio'], 2, delta=0.05)
                self.assertLess(row['s_id_flicker_a2_hz'], row['s_id_thermal_a2_hz'])
                self.assertAlmostEqual(row['white_ratio'], 1, delta=0.05)
        again = ota.verify_svt_thermal_noise(POINTS, receipts=[canonical_json(receipt)])
        self.assertEqual((again['verdict'], again['ingested_receipt_sha256']), ('PASS', [receipt['sha256']]))
        shard = ota.verify_svt_thermal_noise(POINTS[:1], receipts=[shard_receipt()])
        digest = json.loads(shard_receipt())['sha256']
        self.assertEqual((shard['verdict'], shard['ingested_receipt_sha256']), ('PASS', [digest]))
        # below the floor this point has flicker under thermal noise, so only the floor refuses it
        point = dict(POINTS[0], vgs=0.4, vds=0.5)
        row = ota.measure_noise(point, ota.OTA_LIBRARY, freq_hz=1e7)
        self.assertLess(row['s_id_flicker_a2_hz'], row['s_id_thermal_a2_hz'])
        self.assertRaisesRegex(ValueError, 'floor', ota.verify_svt_thermal_noise, [point], library=ota.OTA_LIBRARY,
                               freq_hz=1e7)

    def test_flicker_dominated_band_wrong_scaling_and_failed_receipts_cannot_pass(self):
        low = ota.verify_svt_thermal_noise(POINTS, freq_hz=1e8)
        self.assertEqual((low['verdict'], low['negative_controls'][0]['passed']), ('FAIL', True))
        self.assertGreater(low['metrics']['max_flicker_to_thermal_ratio'], 1)
        forged = canonical_json(dict(low, verdict='PASS', sha256=ota._digest(dict(low, verdict='PASS'))))
        self.assertRaisesRegex(ValueError, 'thermal-noise', ota.verify_svt_thermal_noise, POINTS, receipts=[forged])
        near = ota.verify_svt_thermal_noise(
            POINTS[:1], mutate=lambda text: ota.double_ntnoi(text).replace('ntnoi=2\n', 'ntnoi=1.92\n'))
        self.assertEqual((near['verdict'], near['negative_controls'][0]['observed']), ('FAIL', '1.920000..1.920000'))
        ingested = ota.verify_svt_thermal_noise(POINTS[:1], receipts=[canonical_json(near)])
        self.assertEqual((ingested['verdict'], ingested['negative_controls'][0]['passed']), ('FAIL', True))
        self.assertRaises(ValueError, ota.verify_svt_thermal_noise, [dict(POINTS[0], vds=1.5)])
