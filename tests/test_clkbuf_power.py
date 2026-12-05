# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify clock-driver power coverage, timing bindings and failure handling."""
from dataclasses import asdict, replace
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.liberty.power import clkbuf as check
from checks.liberty.sram_clock_grid import candidate_grid
from checks.liberty.sram_clock_views import render_view
from generators.digital.liberty.characterize.identity import json_bytes
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.record import digest
from generators.digital.power import record
from generators.digital.power.liberty import clkbuf, tables
from tests.test_sram_clock_load import clock_piece

MASTER = clkbuf.MASTER
GRID = candidate_grid(26.01640532966317)


class ProductionPowerBinding(unittest.TestCase):
    def test_clkbuf_is_excluded_from_production_power_source_hashes(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            grid = dict(name='final', slews_ps=list(record.GRID.slews_ps),
                        loads_ff=list(record.GRID.loads_ff))
            receipt = dict(grid=grid, views=['min', 'max'])
            (directory/'record.json').write_bytes(json_bytes(receipt))
            binary = directory/'ngspice'
            binary.write_bytes(b'simulator fixture')
            with patch.object(record.timing, 'verify', return_value=receipt):
                inputs = record.binding(directory, binary, {})['common']['inputs']
        self.assertIn('generators/digital/power/record.py', inputs)
        self.assertNotIn('clkbuf.py', {Path(path).name for path in inputs})


class ClockBufferPower(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parents = {key: render_view(clock_piece(key[0], GRID), key[1])
                       for key in product(CORNERS, clkbuf.VIEWS)}
        values = {edge: tuple(tuple((100*i+j+offset)*1e-16 for j in range(len(GRID.loads_ff)))
                              for i in range(len(GRID.slews_ps)))
                  for edge, offset in (('rise', 10), ('fall', -40))}
        cls.table = tables.Table('Y', 'A', '', GRID.slews_ps, GRID.loads_ff, values)
        cls.leakage = (('!A', 2e-9), ('A', 4e-9))
        cls.cells = {c: {MASTER: ((cls.table,), cls.leakage)} for c in CORNERS}

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.timing_dir = self.work/'timing'
        (self.timing_dir/'liberty').mkdir(parents=True)
        hashes = {}
        for key, view in self.parents.items():
            name = clkbuf.filename(*key)
            raw = view.encode('ascii')
            (self.timing_dir/'liberty'/name).write_bytes(raw)
            hashes[name] = digest(raw)
        (self.timing_dir/'qualification.json').write_bytes(json_bytes(
            dict(master=MASTER, candidates=hashes)))
        self.timing = clkbuf.read_timing(self.timing_dir)
        self.destination = self.work/'candidate'

    def test_full_axis_round_trip_and_parent_binding(self):
        self.assertEqual(self.timing.grid, GRID)
        self.assertEqual((len(GRID.slews_ps), len(GRID.loads_ff)), (7, 10))
        self.assertGreater(GRID.loads_ff[-1], 25)
        views, power = clkbuf.assemble(self.destination, self.timing, self.cells)
        record = json.loads((self.destination/clkbuf.RECORD).read_bytes())
        self.assertEqual(len(record['files']), 6)
        for key, parent in self.parents.items():
            with self.subTest(key=key):
                name = clkbuf.filename(*key)
                self.assertEqual(record['files'][name], dict(
                    timing_sha256=digest(parent.encode()), candidate_sha256=digest(views[key].encode())))
                self.assertEqual(clkbuf.timing_structure(views[key]), clkbuf.timing_structure(parent))
                group, leakage = power[key]
                self.assertEqual(group.loads_ff, GRID.loads_ff)
                self.assertEqual(group.slews_ps, GRID.slews_ps)
                self.assertLess(group.values_j['fall'][0][0], 0)
                self.assertEqual(leakage, self.leakage)

    def test_measurement_runs_every_edge_and_leakage_state_at_each_corner(self):
        def measure(folder, binary, name, spec, corner, event, slew, load):
            return dict(event=asdict(event), internal_j=1e-15, slew_ps=slew, load_ff=load), 0

        def static(folder, binary, name, spec, corner, state, output):
            return dict(state=tuple(state.items()), q=output, leakage_w=1e-9), 0

        with (patch.object(clkbuf.bench, 'prepare'),
              patch.object(clkbuf.bench, 'simulate', side_effect=measure) as dynamic,
              patch.object(clkbuf.bench, 'static', side_effect=static) as dc):
            cells = clkbuf.characterize(self.work, 'ngspice', self.timing, 1)
        expected = set(product(CORNERS, ('rise', 'fall'), GRID.slews_ps, GRID.loads_ff))
        actual = [(args[4], args[5].edge, args[6], args[7]) for args, _ in dynamic.call_args_list]
        self.assertEqual(set(actual), expected)
        self.assertEqual(len(actual), len(expected))
        self.assertCountEqual([(args[4], args[5]['A'], args[6]) for args, _ in dc.call_args_list],
                              [(c, bit, bit) for c, bit in product(CORNERS, (0, 1))])
        self.assertEqual(set(cells), set(CORNERS))

    def test_qualified_timing_digest_is_checked(self):
        parent = self.timing_dir/'liberty'/clkbuf.filename('ff', 'max')
        parent.write_bytes(parent.read_bytes()+b'\n')
        with self.assertRaisesRegex(ValueError, 'qualified timing view digest'):
            clkbuf.read_timing(self.timing_dir)

    def test_power_receipt_rejects_changed_digests(self):
        clkbuf.assemble(self.destination, self.timing, self.cells)
        path = self.destination/clkbuf.RECORD
        initial = path.read_bytes()
        for field, error in (('timing_sha256', 'timing-parent'), ('candidate_sha256', 'candidate')):
            with self.subTest(field=field):
                record = json.loads(initial)
                record['files'][clkbuf.filename('ss', 'min')][field] = '0'*64
                path.write_bytes(json_bytes(record))
                with self.assertRaisesRegex(ValueError, error+' digest'):
                    clkbuf.read_views(self.destination, self.timing)

    def test_recomputed_digests_do_not_hide_differing_payloads_or_timing(self):
        views, _ = clkbuf.assemble(self.destination, self.timing, self.cells)
        key = ('tt', 'max')
        changed_table = replace(self.table, values_j={
            'rise': self.table.values_j['fall'], 'fall': self.table.values_j['rise']})
        changed = tables.overlay(self.parents[key], {MASTER: ((changed_table,), self.leakage)}, grid=GRID)
        for text, error in ((changed, 'different power payloads'),
                            (views[key].replace('max_capacitance : 0.032;', 'max_capacitance : 0.031;'),
                             'candidate timing differs')):
            with self.subTest(error=error):
                self.assertNotEqual(text, views[key])
                clkbuf.write_views(self.destination, self.timing, dict(views) | {key: text})
                with self.assertRaisesRegex(ValueError, error):
                    clkbuf.read_views(self.destination, self.timing)

    def test_failed_check_removes_previous_pass(self):
        out = self.work/'verification'
        out.mkdir()
        result = out/'result.json'
        result.write_text('{"status": "pass"}')
        args = ['clkbuf.py', '--out', str(out), '--timing', str(self.timing_dir)]
        with (patch.object(check.sys, 'argv', args),
              patch.object(check, 'run', side_effect=ValueError('witness failure'))):
            with self.assertRaisesRegex(ValueError, 'witness failure'):
                check.main()
        self.assertFalse(result.exists())
