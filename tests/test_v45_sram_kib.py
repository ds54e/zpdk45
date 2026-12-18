# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bank decoding, distributed connections, live far-corner margins and controls."""
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.sram import v45_sram_kib as sram
from tools.strict_io import canonical_json, parse_strict_json


class BankedSRAMTests(unittest.TestCase):
    def setUp(self):
        build = sram.ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(dir=build)))

    def compiled_write(self, bundle, bit):
        pairs = [(f'bl{i}', f'blb{i}') for i in range(16)]
        ports = [port for pair in pairs for port in pair]
        far = 'xdut.xbank0'
        q, qb = (f'v({far}.{node}63_15)' for node in ('q', 'qb'))
        lines = ['Full-word write', '.lib model.lib tt', '.include array.spice', '.temp 27', '.options tnom=27',
                 'Vdd vdd 0 1', sram.instance('dut', ['en', *(['vdd']*6), *ports, 'vdd', '0'], 'sram_64x16'),
                 *sram.transient_drivers(bit, 'none', pairs)]
        lines.extend(f'.nodeset v({far}.q{r}_{b})={1-bit} v({far}.qb{r}_{b})={bit}' for r in range(64) for b in range(16))
        lines.extend(['.control', 'set klu', f'save {q} {qb}', 'tran 1p 310p 0 1p',
                      f'meas tran flipped when {q}={qb} cross=1', 'quit', '.endc', '.end'])
        run = subprocess.run([sram.executable('ngspice'), '-n', '-Dno_spinit', '-b'], cwd=bundle,
                             env=sram.single_thread_env(), input='\n'.join(lines)+'\n', capture_output=True,
                             text=True, timeout=300, check=True)
        match = re.search(r'^flipped\s*=\s*(\S+)', run.stdout, re.M)
        self.assertIsNotNone(match, (run.stdout + run.stderr)[-2000:])
        return float(match[1]) * 1e12 - sram.WRITE[0]

    def test_address_and_bitline_connectivity(self):
        for size, banks, bits in [('64x16', 1, 16), ('128x64', 2, 64)]:
            text = sram.array(size)
            cards = {card.split()[0]: card.split()[1:] for card in text.splitlines() if card.startswith(('B', 'X'))}
            self.assertEqual(sum(c.startswith('Xbank') for c in cards), banks)
            self.assertEqual(sum(c.startswith('Xcell') for c in cards), 64 * bits)
            bus = [f'{line}{b}' for b in range(bits) for line in ('bl', 'blb')]
            taps = [tap for r in range(64) for tap in cards[f'Xwl{r}'][1:-2]]
            self.assertEqual(len(set(taps)), 64 * bits)
            column_taps = {node for port in bus for node in cards['X'+port][1:-2]}
            self.assertEqual(len(column_taps), 2 * 64 * bits)
            self.assertTrue(column_taps.isdisjoint(taps))
            for bank in range(banks):
                pins = [f'bank{bank}', 'en', *(f'a{i}' for i in range(6)), *bus, 'vdd', 'vss', 'sram_bank']
                self.assertEqual(cards[f'Xbank{bank}'], pins)
                if banks == 2:
                    sign = '>' if bank else '<'
                    self.assertIn(f'v(a6,vss){sign}', cards[f'Bselect{bank}'][-1])
            for row in range(64):
                self.assertEqual(cards[f'Xdriver{row}'][:2], [f'drive{row}', cards[f'Xwl{row}'][0]])
                decoded = re.findall(r'v\(a(\d),vss\)([<>])', cards[f'Brow{row}'][-1])
                self.assertEqual(decoded, [(str(i), '>' if row & (1 << i) else '<') for i in range(6)])
                for col in range(bits):
                    tap = cards[f'Xwl{row}'][1 + col]
                    pair = [cards[f'X{line}{col}'][1 + row] for line in ('bl', 'blb')]
                    name = f'{row}_{col}'
                    self.assertEqual(cards[f'Xcell{name}'], [*pair, tap, 'vdd', 'vss', 'q'+name, 'qb'+name, 'SRAM_BIT'])
            for port in bus:
                self.assertIn(f'S{port} {port} near_{port} bank vss bank_mux', text)

    def test_wire_totals_and_fault(self):
        wl, bl = sram.pitches()
        self.assertEqual(bl[0], sram.line_load().row_pitch_um)
        for name, count, geometry in [('wl', 16, wl), ('wl', 64, wl), ('bl', 64, bl)]:
            length = count * geometry[0] + 2 * geometry[1]
            for fault in ('none', 'wl_rc_10x'):
                cards = [s.split() for s in sram.ladder(name, count, geometry, fault)]
                rs = [c for c in cards if c[0].startswith('R')]
                nodes = ['pin', *cards[0][3:-1], 'end']
                self.assertEqual([(c[1], c[2]) for c in rs], list(zip(nodes, nodes[1:])))
                self.assertAlmostEqual(sum(float(c[-1]) for c in rs), length * geometry[2])
                ff = sum(float(c[-1][:-1]) for c in cards if c[0].startswith('C'))
                self.assertAlmostEqual(ff, length * geometry[3] * (10 if name == 'wl' and fault != 'none' else 1))

    def test_compile_seal_and_reject_unsafe_output(self):
        out = self.work/'macro'
        with patch('builtins.print'):
            sram.main(['compile', '--size', '64x16', '--out', str(out)])
        record = sram.verify(out)
        self.assertEqual(record, sram.publish('compile', '64x16', 'none', self.work/'copy'))
        self.assertRegex(record['input_digest'], r'^[0-9a-f]{64}$')
        link = self.work/'link'
        link.symlink_to(out)
        for bad in (out, link, link/'child'):
            self.assertRaises((ValueError, FileExistsError), sram.publish, 'compile', '64x16', 'none', bad)
        path = out/'receipt.json'
        original = path.read_bytes()
        path.write_bytes(b'{"kind":"simulate",' + original[1:])
        self.assertRaisesRegex(ValueError, 'duplicate key', sram.verify, out)
        path.write_bytes(original)
        (out/'model.lib').unlink()
        (out/'model.lib').symlink_to(sram.MODEL)
        self.assertRaises(ValueError, sram.verify, out)

    def test_simulator_version_and_error_exit(self):
        out = self.work/'failure'
        bad_version = subprocess.CompletedProcess([], 0, stdout='ngspice-44.20 ')
        good_version = subprocess.CompletedProcess([], 0, stdout='ngspice-44.2 ')
        with patch.object(sram.subprocess, 'run', return_value=bad_version) as run:
            self.assertRaisesRegex(ValueError, 'Expected ngspice-44.2', sram.publish, 'simulate', '64x16', 'none', out)
            self.assertEqual(run.call_args.kwargs['env']['OMP_THREAD_LIMIT'], '1')
        with patch.object(sram.subprocess, 'run', side_effect=[good_version, subprocess.CalledProcessError(1, 'ngspice')]):
            self.assertRaises(subprocess.CalledProcessError, sram.publish, 'simulate', '64x16', 'none', out)
        self.assertFalse(out.exists())

    @unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires pinned ngspice')
    def test_live_measurements_receipts_and_faults(self):
        metrics = {}
        for size in ('64x16', '128x64'):
            out = self.work/size
            with patch('builtins.print'):
                sram.main(['simulate', '--size', size, '--out', str(out)])
                sram.main(['verify', '--input', str(out)])
            path = out/'receipt.json'
            record = parse_strict_json(path.read_bytes(), 'test')
            metrics[size] = m = dict(record['metrics'])
            self.assertTrue(0 < m['t_wl_ps'] < m['t_aa_ps'] <= 100)
            self.assertTrue(0 < m['t_write_ps'] < 300)
            self.assertTrue(50 <= m['rsnm_mv'] < 500)
            self.assertGreater(m['i_leak_ua'], 0)
            self.assertEqual((record['simulator'], record['omp_thread_limit']), ('ngspice-44.2', 1))
            self.assertEqual(len(record['traces']), 3)
            traces = {name: (out/name).read_bytes() for name in record['traces']}
            if size == '64x16':
                for bit in (0, 1):
                    crossing = sram.timing(traces[f'bit{bit}.dat'], bit)['t_write_ps']
                    self.assertAlmostEqual(self.compiled_write(out, bit), crossing, delta=1)  # One transient step.
            del record['receipt_sha256']
            record['metrics']['t_aa_ps'] = 1
            record['receipt_sha256'] = sram.digest(canonical_json(record))
            path.write_bytes(canonical_json(record))
            self.assertRaisesRegex(ValueError, 'measured traces', sram.verify, out)
            data = out/'bit1.dat'
            data.write_bytes(data.read_bytes().splitlines(keepends=True)[0] + b'0 nan 1 1 1 0\n')
            self.assertRaisesRegex(ValueError, 'bit1.dat: incomplete or nonfinite', sram.verify, out)
            data.write_bytes(traces[data.name])
            for fault, reason in [('wl_rc_10x', 'far wordline'), ('write_driver_weakened', 'write crossing')]:
                failed = self.work/fault
                with self.subTest(size=size, fault=fault), self.assertRaisesRegex(ValueError, reason):
                    sram.publish('simulate', size, fault, failed)
                self.assertFalse(failed.exists())
                files = sram.inputs('simulate', size, fault)
                for name, raw in files.items():
                    (out/name).write_bytes(raw)
                forged = sram.receipt('simulate', size, 'none', files, traces)
                del forged['receipt_sha256']
                forged['fault'] = fault
                path.write_bytes(canonical_json(dict(forged, receipt_sha256=sram.digest(canonical_json(forged)))))
                self.assertRaisesRegex(ValueError, 'configuration', sram.verify, out)
        for key in ('t_aa_ps', 't_wl_ps', 't_write_ps', 'i_leak_ua'):
            self.assertGreater(metrics['128x64'][key], metrics['64x16'][key])
