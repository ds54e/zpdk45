# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast controls and a live ngspice fixture."""
from dataclasses import replace
from pathlib import Path
import json
import random
import shutil
from struct import pack
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch
from uuid import UUID

import numpy as np
from generators.cosim import engine, equivalence
from generators.klayout.manifest import executable
from tools import zpdk45_cosim as co
from tools import zpdk45_mc as mc
from models.mc import generate, local_variation

PARAMETERS = dict(correlation_length=8e-6, families={  # Project fixture values.
    family: dict(avt=.003, amu=.012, spatial_vt=.007, spatial_mu=.022) for family in mc.FAMILIES})
CALIBRATION = co.CellCalibration(2200, 1.5e-15, ((0, 0), (12e-12, 30e-6), (50e-12, 0)))
SPICE_LOG = 'Using KLU as Direct Linear Solver\n** ngspice-44.2 :\nZPDK45_BATCH_COMPLETE\n'

def devices(count):
    return [(UUID(int=1), UUID(int=i+2), 0, mc.FAMILIES[i%2], 400e-9, 50e-9,
             i*2.5e-9, i*5e-9) for i in range(count)]

def bits(draws):
    return {key: pack('dd', value.delvto, value.mulu0) for key, value in draws.items()}

def load_deck(rows, save=(), *, digital=False, **kwargs):
    bias = 'Vd d 0 .6\nVdd dd 0 1\nVa a 0 .6' + ('' if 'sweep_node' in kwargs else '\nVg g 0 .7')
    pins = {row[:3]: (('a' if i == 0 else 'd'), 'g', '0', '0') if i % 2 == 0
            else ('d', 'g', 'dd', 'dd') for i, row in enumerate(rows)}
    if digital:
        bias += '\nVinput din 0 .7'
        for i, row in enumerate(rows[1:]):
            rail = 'dd' if row[3] == 'pfet_core' else '0'
            pins[row[:3]] = (f'cell{i//2}', 'din', rail, rail)
    return mc.build_deck(rows, 'tt', 91, PARAMETERS, terminals=pins, circuit=bias, save=save, **kwargs)

class CosimTests(unittest.TestCase):
    def test_declared_drawn_lengths(self):
        legacy = json.loads((mc.ROOT/'tech/variation.json').read_bytes())
        variation = local_variation.project_variation(legacy, mc.release.kit_version())
        data = generate.load(mc.ROOT)
        for corner in data['cross']:
            for nm in (50, 120, 400):
                rows = [(*r[:5], nm * 1e-9, 0., 0.) for r in devices(2)]
                for family, z in zip(mc.FAMILIES, (1, -1), strict=True):
                    pair = [(*r[:3], family, *r[4:]) for r in rows]
                    record = variation['local']['mos'][family]['by_drawn_length_nm'][str(nm)]
                    gains = data['cross'][corner][family[0]][str(nm)]
                    c = gains['S_vm']/gains['S_vv']
                    r = gains['S_bm']/(gains['S_bm']-gains['S_bv']*c)
                    diagonal = data['diagonal'][corner][family[0]]
                    kv, kb = (generate.interpolate(diagonal[q], nm) for q in ('vt', 'beta'))
                    sm = r*record['A_beta_pct_um']*.01*z/kb
                    target = np.array([record['A_VT_mv_um']*.001/kv - c*sm, sm]) / np.sqrt(.4*nm*.001)
                    with patch.object(mc, '_normal_pair', side_effect=[(1., z), (0., 0.)]):
                        a, b = mc.draw_devices(pair, corner, 13, wafer_origin_mm=(0., 0.)).values()
                    single = np.array([a.delvto-b.delvto, np.log(a.mulu0/b.mulu0)])
                    np.testing.assert_allclose(single, target/np.sqrt(2), rtol=2e-14)
                    with patch.object(mc, '_normal_pair', side_effect=[(2**-.5, z*2**-.5), (-2**-.5, -z*2**-.5)]):
                        a, b = mc.draw_devices(pair, corner, 13, wafer_origin_mm=(0., 0.)).values()
                    np.testing.assert_allclose([a.delvto-b.delvto, np.log(a.mulu0/b.mulu0)],
                                               single*np.sqrt(2), rtol=2e-14)
        for family, sign in zip(mc.FAMILIES, (1, -1), strict=True):
            colocated = [(*row[:3], family, *row[4:6], 0., 0.) for row in devices(300)]
            draws = mc.draw_devices(colocated, 'tt', 13, wafer_origin_mm=(0., 0.)).values()
            dv, mu = np.array([(d.delvto, d.mulu0) for d in draws]).T
            self.assertGreater(sign*np.cov(dv, np.log(mu))[0, 1], 0.)
        gains = mc._sensitivity('tt')
        for family in mc.FAMILIES:
            points = local_variation.coefficients(variation['local']['mos'][family], gains[family[0]])
            terms = generate.terms(np.array([points[k] for k in (50, 120, 400)]))
            for nm in (52.5, 80):
                with self.subTest(family=family, nm=nm):
                    pair = [(*row[:3], family, row[4], nm * 1e-9, 0., 0.) for row in devices(2)]
                    with patch.object(mc, '_normal_pair', side_effect=[(1., 1.), (0., 0.)]):
                        a, b = mc.draw_devices(pair, 'tt', 13, wafer_origin_mm=(0., 0.)).values()
                    vt, mu, mixing = generate.interpolate(terms, nm)
                    target = np.array([vt - mixing * mu, mu]) / np.sqrt(2 * .4 * nm / 1000)
                    np.testing.assert_allclose([a.delvto - b.delvto, np.log(a.mulu0 / b.mulu0)],
                                               target, rtol=1e-12)
        row, = devices(1)
        for nm in (40, 51):
            with self.subTest(nm=nm), self.assertRaisesRegex(ValueError, 'outside the device contract'):
                mc.draw_devices([(*row[:5], nm * 1e-9, *row[6:])], 'tt', 13, wafer_origin_mm=(0., 0.))

    def test_spatial_magnitude_and_wafer_coordinates(self):
        rows = [(*r[:6], 0., 0.) for r in devices(2)]
        with self.assertRaisesRegex(ValueError, 'wafer_origin_mm'):
            mc.draw_devices(rows, 'tt', 13)
        with patch.object(mc, '_normal_pair', return_value=(0., 0.)):
            n, p = mc.draw_devices(rows, 'tt', 13, wafer_origin_mm=(0., 0.)).values()
            shifted, _ = mc.draw_devices(rows, 'tt', 13, wafer_origin_mm=(2., 1.)).values()
        self.assertNotEqual(n.delvto, 0.)
        self.assertEqual(n.delvto, -p.delvto)
        self.assertAlmostEqual(shifted.delvto-n.delvto, .05e-3)

    def test_direct_coefficients_and_calibration_identity(self):
        row, = devices(1)
        with (patch.object(mc, '_normal_pair', return_value=(1., 1.)),
              patch.object(mc, '_field', return_value=np.zeros((1, 2))),
              patch.object(mc, '_sensitivity', side_effect=AssertionError)):
            draw, = mc.draw_devices([row], 'tt', 13, PARAMETERS).values()
        area = np.sqrt(2*.4*.05)
        np.testing.assert_allclose([draw.delvto, np.log(draw.mulu0)], [.003/area, .012/area], rtol=2e-14)
        with TemporaryDirectory() as work:
            root = Path(work)
            for name in ('devices', 'tech', 'models/targets', 'models/mc', 'models/lib'):
                shutil.copytree(mc.ROOT/name, root/name)
            with patch.object(mc, 'ROOT', root):
                mc._sensitivity('tt')
                for name in ('zpdk45.lib', 'zpdk45_corner.lib'):
                    path = root/'models/lib'/name
                    saved = path.read_bytes()
                    path.write_bytes(saved.replace(b'\n', b'\r\n'))
                    with self.assertRaises(ValueError):
                        mc._sensitivity('tt')
                    path.write_bytes(saved)
                path = root/'models/mc/sensitivity.json'
                receipt = json.loads(path.read_bytes())
                for key in ('base_card_sha256', 'corner_card_sha256'):
                    path.write_text(json.dumps(receipt | {key: '0'*64}))
                    with self.assertRaises(ValueError):
                        mc._sensitivity('tt')
                for key, name in [('base_card_sha256', 'zpdk45.lib'), ('corner_card_sha256', 'zpdk45_corner.lib')]:
                    receipt[key] = mc.sha256((root/'models/lib'/name).read_bytes()).hexdigest()
                path.write_text(json.dumps(receipt))
                self.assertGreater(mc._sensitivity('ss')['p']['120'][0], 0.)
                for bad in (0., float('inf'), True):
                    receipt['cross']['ss']['p']['120']['S_bm'] = bad
                    path.write_text(json.dumps(receipt))
                    with self.assertRaises(ValueError):
                        mc._sensitivity('ss')

    def test_device_order_and_view_are_bit_invariant(self):
        rows = devices(257)
        flat = bits(mc.draw_devices(rows, 'sf', 91, PARAMETERS))
        self.assertEqual(len(set(flat.values())), len(rows))
        subset = bits(mc.draw_devices(rows[:7], 'sf', 91, PARAMETERS))
        self.assertEqual(subset, {key: flat[key] for key in subset})
        random.Random(31).shuffle(rows)
        self.assertEqual(flat, bits(mc.draw_devices(rows, 'sf', 91, PARAMETERS)))
        self.assertNotEqual(flat, bits(mc.draw_devices(rows, 'sf', 92, PARAMETERS)))

    def test_geometry_and_duplicate_identifiers_fail(self):
        row, = devices(1)
        for table in ([row, row], [(*row[:4], 401e-9, *row[5:])], [(*row[:6], np.inf, 0)]):
            with self.assertRaises(ValueError):
                mc.draw_devices(table, 'tt', 91, PARAMETERS)
        for body, message in (('.subckt Foo 1 2\n.ends\n.subckt foo 1 2', 'duplicate .subckt'),
                              ('.incl victim.inc', 'Unsupported SPICE library directive')):
            with self.assertRaisesRegex(ValueError, message):
                mc.circuit_body(body, monte_carlo=True)

    def test_post_run_fail_closed(self):
        deck = load_deck(devices(1))
        log = SPICE_LOG + '\n'.join(deck.echoes)
        nominal = np.array([[-3e-5, 2e-5, -2e-5, -8e-5]] * len(deck.sweep))
        data = np.column_stack((deck.sweep, nominal, np.full((len(nominal), 2), deck.poison)))
        np.testing.assert_array_equal(mc.verify_run(deck, 0, log, data, nominal), data)
        bad_logs = (log.replace('ZPDK45_BATCH_COMPLETE', ''), log + '\nWarning: redefinition of .subckt latch',
                    log + '\nunknown model Error: no simulation', log.replace(deck.nonce, '0' * 32),
                    log + '\n' + deck.echoes[-1], SPICE_LOG + '\n'.join(reversed(deck.echoes)))
        failures = [(12, log, data), (0, log, data[:-1]), (0, log, data[::-1])]
        failures.extend((0, bad_log, data) for bad_log in bad_logs)
        for edits in ({2: np.nan}, {1: 0}, {4: -2e-5}, {5: 0}, {3: -1.5e-5, 4: -6e-5}):
            bad = data.copy()
            bad[0, list(edits)] = list(edits.values())
            failures.append((0, log, bad))
        for index, parts in enumerate(failures):
            with self.subTest(index=index), self.assertRaises(ValueError):
                mc.verify_run(deck, *parts, nominal)
        self.assertNotRegex(deck.text, r'agauss|\.if')

    def test_modules_and_operating_envelope(self):
        self.assertEqual(co.compose('', {}, backend='auto').backend, 'bsource_ks1')
        with self.assertRaisesRegex(ValueError, 'all five PD'):
            co.compose('', {}, backend='xspice')
        with self.assertRaisesRegex(ValueError, 'five PD'):
            co.compose('', {}, backend='xspice', modules=['table.cm'])
        circuit, flat, transient = latch_bench(1)
        ledger = co.EquivalenceLedger(1e-12, .01, .02, 1e-6, 1e9, circuit.backend, transient.fingerprint(),
                                     co._snapshot(circuit)[2], '0' * 64, .9, 1.)
        for statement in ('.incl victim.inc', '.libsave corner.lib tt'):
            changed = replace(circuit, body=f'{circuit.body}\n{statement}')
            for operation, args in ((co.equivalence, (changed, flat, transient)), (co.run, (changed, transient, ledger))):
                with self.assertRaisesRegex(ValueError, 'Unsupported SPICE library directive'):
                    operation(*args)
        for before, after in (('load f 15k', 'load f 30k'), ('src 0 1', 'src 0 PWL(0 1 220p 1 330p .7)')):
            with self.assertRaisesRegex(ValueError, 'circuit differs'):
                co.run(replace(circuit, body=circuit.body.replace(before, after)), transient, ledger)
        ledger.require_domain(1e-6, 1e9)
        for current, slew in ((1.01e-6, 1e9), (1e-6, 1.01e9)):
            with self.assertRaisesRegex(ValueError, 'out-of-domain'):
                ledger.require_domain(current, slew)

    def test_packet_conserves_charge(self):
        line, charge = co.charge_packet(0, co.Packet('d', 1e-9, 'dd'), CALIBRATION)
        times, currents = np.array(line.split('PWL(')[1][:-1].split(), dtype=float).reshape(-1, 2).T
        self.assertLessEqual(abs(np.trapezoid(currents, times) / charge - 1), 1e-6)
        with self.assertRaisesRegex(ValueError, 'precision'):
            co.charge_packet(0, co.Packet('d', 1e9, 'dd'), CALIBRATION)

FLAT_LATCH = """.subckt latch d clk clkb q dd
Min x clk d 0 nfet_core w=180n l=50n
Mip x clkb d dd pfet_core w=360n l=50n
Mn1 y x 0 0 nfet_core w=180n l=50n
Mp1 y x dd dd pfet_core w=360n l=50n
Mn2 q y 0 0 nfet_core w=180n l=50n
Mp2 q y dd dd pfet_core w=360n l=50n
Mfn x clkb q 0 nfet_core w=180n l=50n
Mfp x clk q dd pfet_core w=360n l=50n
.ends latch"""

def latch_bench(count, victim=None):
    if victim is None:
        victim = """Vsource src 0 1
Rsupply src dd .25
Csupply dd 0 2p
Vstim stim 0 PULSE(0 1 .35n 60p 60p .8n 10n)
Vclk clk 0 PWL(0 1 .9n 1 .96n 0 1.45n 0 1.51n 1 1.9n 1 1.96n 0)
Vreset rst 0 PWL(0 0 .15n 0 .2n 1)
Bdata d 0 V={v(rst)*max(v(stim),v(fb))}
Vkick q0 load 0
Rvictim load f 15k
Cvictim f 0 20f
Mvn inv f 0 0 nfet_core w=180n l=50n
Mvp inv f dd dd pfet_core w=360n l=50n
Mfn fb inv 0 0 nfet_core w=180n l=50n
Mfp fb inv dd dd pfet_core w=360n l=50n
Cfb fb 0 3f
""" + '\n'.join(f'Cload{i} q{i} 0 2f' for i in range(count))
    victim = ''.join(card for card, _ in mc._models('tt').values()) + victim
    flat = '\n'.join((victim, FLAT_LATCH, 'Bclkb clkb 0 V={v(dd)-v(clk)}',
                      *(f'X{i} d clk clkb q{i} dd latch' for i in range(count))))
    circuit = co.compose(victim, {'l': CALIBRATION},
                         [co.Latch(f'l{i}', 'l', 'd', 'clk', f'q{i}', 'dd', 9e-12) for i in range(count)])
    transient = co.Transient(4e-12, 2.4e-9, dict(timing='v(q0)', supply='v(dd)', victim='v(f)',
                             kickback='i(vkick)', slew='v(f)'), .5, 1)
    return circuit, flat, transient

def live(spice, modules=()):
    rows = devices(73)
    mos = 'm' + mc._mos_name(mc._key(*rows[0][:3]))
    save = (f'@{mos}[delvto]', f'@{mos}[mulu0]', 'i(va)')
    one = mc.run(load_deck(rows[:1], save), spice=spice)[:, -3:]
    expanded = load_deck(rows, save, digital=True)
    np.testing.assert_array_equal(one.view(np.uint64), mc.run(expanded, spice=spice)[:, -3:].view(np.uint64))
    for text in (expanded.text.replace(expanded.nonce, '0' * 32),
                 expanded.text.replace('\nversion', '\necho Warning: redefinition of .subckt fake\nversion')):
        with unittest.TestCase().assertRaises(ValueError):
            mc.run(replace(expanded, text=text), spice=spice)
    order = (.91, .123456789, 1., .026)
    shuffled = mc.run(load_deck(rows[:1], ('i(va)',), sweep=order, sweep_node='g'), spice=spice)
    np.testing.assert_allclose(shuffled[:, 0], order, rtol=8e-16, atol=0)
    assert np.ptp(shuffled[:, -1]) > 1e-6
    start = perf_counter()
    mc.run(load_deck(devices(10_000)), spice=spice)
    elapsed = perf_counter() - start
    print(f'10k MC build, launch and verify: {elapsed:.3f} s', flush=True)
    circuit, flat, transient = latch_bench(128)
    with TemporaryDirectory() as work:
        rail, source, decoy = (Path(work) / name for name in ('rail.inc$1', r'rail.inc\1', 'rail.inc1'))
        rail.write_text(f'.include {source.name}\n')
        for path in (source, decoy):
            path.write_text('Vsource src 0 1\n')
        circuit = replace(circuit, body=circuit.body.replace('Vsource src 0 1', f'.include {rail} $ calibrated supply'))
        flat = flat.replace('Vsource src 0 1', f'.include "{work}//{rail.name}" // calibrated supply')
        ledger, speedup = co.equivalence(circuit, flat, transient, spice=spice)
        co.run(circuit, transient, ledger, spice=spice)
        for analysis, limits in ((replace(transient, step=2e-12), ledger), (transient, replace(ledger, kickback_a=0)),
                                 (transient, replace(ledger, supply_min_v=1))):
            with unittest.TestCase().assertRaisesRegex(ValueError, 'out-of-domain'):
                co.run(circuit, analysis, limits, spice=spice)
        source.write_text('Vsource src 0 .85\n')
        with unittest.TestCase().assertRaisesRegex(ValueError, 'circuit differs'):
            co.run(circuit, transient, ledger, spice=spice)
    print(f'{speedup:.3f}x speedup; {ledger}', flush=True)
    assert speedup >= 5 and ledger.timing_s <= 30e-12 and ledger.droop_v <= .015 and ledger.victim_v <= .08
    event = co.Packet('l', 50e-12, 'dd')
    charge = co.charge_packet(0, event, CALIBRATION)[1]
    packet_transient = replace(transient, step=1e-12, stop=200e-12,
                               probes={**dict.fromkeys(transient.probes, 'v(dd)'), 'kickback': 'i(vsupply)'})
    time, columns, _ = co._simulate(co.compose('Vsupply dd 0 1', {'l': CALIBRATION}, events=[event]), packet_transient, spice)
    residual = abs(np.trapezoid(-columns['kickback'], time) / charge - 1)
    print(f'live PWL {charge:.12g} C; relative residual {residual:.3g}', flush=True)
    assert residual <= 1e-6 and elapsed < 1.5
    live_latch(spice, modules)
def live_latch(spice, modules):
    base = '\nBdata d 0 V={v(in)*v(dd)}\nCq0 q0 0 2f'
    test = co.Transient(.25e-12, 700e-12, dict(timing='v(q0)', supply='v(dd)', victim='v(d)',
                                               kickback='i(vdd)', slew='v(q0)'), .5, 1)
    latch = [co.Latch('a', 'l', 'd', 'clk', 'q0', 'dd', 9e-12)]
    timing = ('Vdd dd 0 PWL(0 1 270p 1 420p .7)\nBclk clk 0 V={v(dd)}\n'
              'Vin in 0 PWL(0 0 100p 0 110p 1 220p 1 230p 0 520p 0 530p 1)') + base
    ratios = []
    reduced, flat, _ = latch_bench(1, timing)
    for circuit in (reduced, co.Circuit(flat, 'flat')):
        t, w, _ = co._simulate(circuit, test, spice)
        d, q = (co._crossings(t, w[name] - .5 * w['supply'], 0)[1][::2] for name in ('victim', 'timing'))
        first, second = q - d
        assert 0 < first < second
        ratios.append(second / first)
    assert abs(ratios[0] - ratios[1]) < abs(1 - ratios[1]) / 2
    print(f'live local-rail delay ratios, reduced and flat: {ratios}', flush=True)
    hold = ('Vdd dd 0 PWL(0 1 5u 1 6u .85)\nVclk clk 0 PWL(0 1 2u 1 2.01u 0)\n'
            'Vin in 0 PWL(0 1 3u 1 3.01u 0)') + base
    test = replace(test, step=1e-6, stop=2e-3)
    _, reference, _ = co._simulate(co.Circuit(latch_bench(1, hold)[1], 'flat'), test, spice)
    for mode, paths in [('bsource_ks1', ())] + ([('xspice', modules)] if modules else []):
        circuit = co.compose(hold, {'l': CALIBRATION}, latch, backend=mode, modules=paths)
        assert circuit.backend == mode
        t, w, _ = co._simulate(circuit, test, spice)
        assert abs(np.interp(1.6e-6, t, w['timing']) - 1) < 1e-4
        assert abs(w['timing'][-1] - .85) < 1e-4 and abs(w['timing'][-1] - reference['timing'][-1]) < 1e-4
        print(f'live {mode} held {w["timing"][-1]:.6f} V at 2 ms', flush=True)


class CosimLedgerTests(unittest.TestCase):
    def setUp(self):
        bounds = equivalence.ErrorBounds(1, 1, 1)
        row = equivalence.CornerCalibration(
            'tt', 'a' * 64, 1., 1., .5, .5, equivalence.ErrorBounds(.5, .5, .5),
            .1, .2, 1, True, 20, 1, 20., 0.,
        )
        self.ledger = equivalence.EquivalenceLedger(
            'bsource_ks1', '44.2', bounds, tuple(replace(row, corner=corner) for corner in engine.CORNERS))

    def test_ledger_rejects_invalid_physical_numbers(self):
        ledger, row = self.ledger, self.ledger.corners[0]
        for value in (True, False, float('nan'), float('inf'), '1', None, 10**400):
            for field in vars(ledger.bounds):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'header'):
                    replace(ledger, bounds=replace(ledger.bounds, **{field: value}))
                errors = replace(row.errors, **{field: value})
                with self.subTest(error=field, value=value), self.assertRaisesRegex(ValueError, 'calibration'):
                    replace(ledger, corners=(replace(row, errors=errors), *ledger.corners[1:]))
            for field, initial in vars(row).items():
                if type(initial) is float:
                    with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'calibration'):
                        replace(ledger, corners=(replace(row, **{field: value}), *ledger.corners[1:]))

    def test_ledger_rejects_ambiguous_json(self):
        ledger = self.ledger.json()
        read = equivalence.EquivalenceLedger.from_json
        self.assertEqual(read(ledger), self.ledger)
        for before, after in (('"version":', '"version": 1, "version":'),
                              ('"bounds": {', '"bounds": {"delay_s": 0,'),
                              ('"charge_residual":', '"charge_residual": 0, "charge_residual":'),
                              ('"errors": {', '"errors": {"delay_s": 0,')):
            with self.subTest(key=before), self.assertRaisesRegex(ValueError, 'duplicate key'):
                read(ledger.replace(before, after, 1))
        for value in ('NaN', 'Infinity', '-Infinity', '1e999'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'non-standard|non-finite'):
                read(ledger.replace('"charge_residual": 0.0', f'"charge_residual": {value}', 1))

    def test_circuit_rejects_invalid_physical_numbers(self):
        circuit = engine.Circuit(
            'test', 'tt', ('Vrail vdd_local 0 1',), ('Cvictim vdd_local 0 1p',),
            ('Rlogic vdd_local q 1k',), (), (), (), (),
            ('q', 'vdd_local', 'q', 'q', 'q', 'q', 'vdd_local'), 2, .5, .5, .5,
        )
        self.assertTrue(engine.circuit_fragments(circuit, self.ledger.backend, flat=True)[0])
        for field in ('step_s', 'stop_s', 'input_slew_s', 'kickback_limit_v'):
            for value in (True, False, float('nan'), float('inf'), '1', None, 10**400):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'transient domain'):
                    engine.circuit_fragments(replace(circuit, **{field: value}), self.ledger.backend, flat=True)

    def test_stage0_feedback_supply_charge(self):
        binary = Path(executable('ngspice'))
        engine.pinned_version(binary)
        root = mc.ROOT / 'build'
        root.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='feedback-charge-', dir=root) as scratch:
            work = Path(scratch)
            case = equivalence._calibrated_benchmark_case('tt', binary, work)
            bank_only = replace(case, packets=tuple(packet for packet in case.packets
                                                    if packet.cell != 'feedback_logic'))

            def rail_trace(circuit, vectors, *, flat=False):
                fragments, _ = engine.circuit_fragments(circuit, self.ledger.backend, flat)
                with TemporaryDirectory(dir=work) as run:
                    trace, _ = engine.transient(
                        binary, Path(run), fragments, vectors, circuit.step_s, circuit.stop_s)
                return trace

            time, upstream, feedback = rail_trace(case, ('i(vrail)', 'i(vfeedback_sense)'), flat=True)
            flat = -np.trapezoid(upstream, time)
            flat_feedback = np.trapezoid(feedback, time)
            time, upstream = rail_trace(case, ('i(vrail)',))
            reduced = -np.trapezoid(upstream, time)
            time, upstream = rail_trace(bank_only, ('i(vrail)',))
            bank = -np.trapezoid(upstream, time)

        measured_feedback = reduced - bank
        self.assertGreater(flat_feedback, 0)
        self.assertGreater(measured_feedback, 0)
        self.assertLessEqual(abs(measured_feedback / flat_feedback - 1), .05)
        self.assertLessEqual(abs(reduced / flat - 1), .01)
        self.assertGreater(abs(bank / flat - 1), .01)
