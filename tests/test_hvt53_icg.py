# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""HVT catalog, ICG_X1/ICG_X2 and ANTENNA_X1. Fast mode samples cells; native mode covers all 53."""
import concurrent.futures
import contextlib
from dataclasses import replace
import functools
import io
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from checks.common import job_budget
from checks.digital import hvt53_icg_card as card
from checks.evidence_schema import validate_receipt
from generators.digital.liberty.config import FINAL_CELLS
from generators.digital.stdcells import euler_v2, hvt_catalog as hc, icg_antenna as icg
from generators.klayout.manifest import executable
from tests.sampling_support import fast

SAMPLE = ('INV_X1', 'NAND2_X1', 'AOI21_X1', 'TIEHI', 'TIELO', 'BUF_X1', 'AND2_X1', 'OR2_X1', 'NOR3_X1',
          'NAND2B_X1', 'AOI31_X1', 'TAPCELL_X1', 'FILL_X1', 'FILL_X2', 'FILL_X4')


# The unpatched functions: tests may patch the module attributes, the shared fixtures never do.
REAL = SimpleNamespace(build_catalog=hc.build_catalog, measure_clock_gate=icg.measure_clock_gate,
                       measure_antenna=icg.measure_antenna, delay_leakage=card.delay_leakage, lef=icg.lef)
_SHARED = {}


def shared(key, compute):
    """Read-only fixture computed once per process: every ngspice measurement here is deterministic."""
    if key not in _SHARED:
        _SHARED[key] = compute()
    return _SHARED[key]


def gate(ngspice, work, cell, flavor, naive=False, cdl=None):
    return shared(('gate', cell, flavor, naive, cdl),
                  lambda: REAL.measure_clock_gate(cell, flavor, ngspice, naive=naive, cwd=work, cdl=cdl))


def antenna(ngspice, work, reversed_polarity=False):
    return shared(('antenna', reversed_polarity),
                  lambda: REAL.measure_antenna(ngspice, reversed_polarity=reversed_polarity, cwd=work))


def delay(ngspice, work, cell, flavor):
    return shared(('delay', cell, flavor), lambda: REAL.delay_leakage(cell, flavor, ngspice, work))


@functools.lru_cache(maxsize=None)
def catalog_of(names):
    return REAL.build_catalog(names, 4)


def clip_cdl():
    """Defect fixture: a switch gated by ENB pulls GCLK low whenever the raw enable is low."""
    clip = icg._line('CLIP', 'n', 'GCLK', 'ENB', 'VSS', 2000, 'svt')
    return icg.icg_cdl('ICG_X1').replace('.ends ICG_X1', clip + '\n.ends ICG_X1')


def bypass_cdl():
    """Defect fixture: GCLK = internal gate OR TE, so TE alone raises GCLK while CLK is still low."""
    lines = [l.replace(' GCLK ', ' GI ') if l[:1] == 'M' else l for l in icg.icg_cdl('ICG_X1').splitlines()]
    extra = [icg._line(*a, 'svt') for a in (('BN1', 'n', 'OB', 'GI', 'VSS', 200), ('BN2', 'n', 'OB', 'TE', 'VSS', 200),
                                            ('BP1', 'p', 'PB', 'GI', 'VDD', 200), ('BP2', 'p', 'OB', 'TE', 'PB', 200),
                                            ('BN3', 'n', 'GCLK', 'OB', 'VSS', 200), ('BP3', 'p', 'GCLK', 'OB', 'VDD', 200))]
    return '\n'.join([*lines[:-1], *extra, '.ends ICG_X1', ''])


def skip_cdl():
    """Defect fixture: a series pull-down (TE, GCLK) on GB keeps GCLK high after its first rise while TE is high."""
    faults = [icg._line('SKA', 'n', 'GB', 'TE', 'FX', 2000, 'svt'), icg._line('SKB', 'n', 'FX', 'GCLK', 'VSS', 2000, 'svt')]
    return icg.icg_cdl('ICG_X1').replace('.ends ICG_X1', '\n'.join(faults) + '\n.ends ICG_X1')


def warm(ngspice):
    """Compute the catalog, then every shared simulator result once, side by side (the runs are independent and
    single-threaded). Later calls, from any test, return at once."""
    if ('warm',) in _SHARED:
        return
    # The catalog build forks child processes: do it before any thread exists, so no fork happens in a threaded process.
    catalog_of(tuple(FINAL_CELLS) if not fast() else SAMPLE)
    with tempfile.TemporaryDirectory() as work:
        jobs = [lambda c=c, f=f: gate(ngspice, work, c, f) for c in ('ICG_X1', 'ICG_X2') for f in ('svt', 'hvt')]
        jobs += [lambda cdl=cdl: gate(ngspice, work, 'ICG_X1', 'svt', cdl=cdl) for cdl in (clip_cdl(), bypass_cdl(), skip_cdl())]
        jobs += [lambda: gate(ngspice, work, 'ICG_X1', 'svt', naive=True), lambda: antenna(ngspice, work),
                 lambda: antenna(ngspice, work, True)]
        jobs += [lambda c=c, f=f: delay(ngspice, work, c, f) for c in ('INV_X1', 'NAND2_X1') for f in ('svt', 'hvt')]
        with concurrent.futures.ThreadPoolExecutor(max_workers=job_budget()) as pool:
            for future in [pool.submit(job) for job in jobs]:
                future.result()
    _SHARED[('warm',)] = True


def foreign_lef(text, name):
    return text.replace('ORIGIN 0 0 ;', f'ORIGIN 0 0 ;\n  FOREIGN {name} ;')


SHORT = '\nRshort Y VSS 1\n.ends'


def extra_element(cdl, body=SHORT):
    return cdl.replace('\n.ends', body)


def svt_and_hvt(name):
    placed = euler_v2.place(name)
    svt = euler_v2.cdl_text(name, placed.columns, placed.centers)
    return svt, hc.hvt_cdl(name, svt)


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.names = SAMPLE if fast() else FINAL_CELLS
        cls.catalog = catalog_of(tuple(cls.names))

    def test_partition_and_rules(self):
        self.assertEqual((len(FINAL_CELLS), len(hc.ACTIVE), len(hc.UTILITY)), (53, 49, 4))
        self.assertEqual(set(hc.ACTIVE) | set(hc.UTILITY), set(FINAL_CELLS))
        self.assertEqual(hc.hvt_rules(), dict(width=70, space=20, enclosure=10, marker='vth', svt_marker='vtg'))

    def test_every_cell_is_covered_clean(self):
        self.assertEqual(set(self.catalog), set(self.names))
        for name, entry in self.catalog.items():
            with self.subTest(name):
                self.assertEqual(entry['kind'], 'utility' if name in hc.UTILITY else 'active')
                self.assertTrue(all(v == 0 for v in entry['violations'].values()), entry['violations'])
                if entry['kind'] == 'active':
                    svt, hvt = svt_and_hvt(name)
                    self.assertEqual(hvt, entry['hvt_cdl'])
                    self.assertNotRegex(hvt, r'(?:nfet|pfet)_core')
                    self.assertEqual(entry['transistors'], svt.count('\nM'))
                    self.assertGreater(entry['edge_inset_nm'], 10)
        if not fast():
            self.assertEqual(sum(e['kind'] == 'active' for e in self.catalog.values()), 49)

    def test_catalog_is_deterministic(self):
        again = hc.build_catalog(('INV_X1', 'AOI21_X1'))
        self.assertTrue(all(again[n]['sha256'] == self.catalog[n]['sha256'] for n in again))

    def test_audit_rejects_defects(self):
        svt, hvt = svt_and_hvt('NAND2_X1')
        self.assertEqual(hc.audit_pair('NAND2_X1', svt, hvt)['transistors'], 4)
        edits = (('core device left', 'nfet_hvt', 'nfet_core'), ('width changed', 'W=200n', 'W=210n'),
                 ('pin order changed', 'A B', 'B A'), ('below minimum length', 'L=50n', 'L=40n'))
        broken = {label: hvt.replace(old, new, 1) for label, old, new in edits}
        broken['transistor dropped'] = '\n'.join(l for l in hvt.splitlines() if not l.startswith('MN')) + '\n'
        broken['hidden lowercase core device'] = extra_element(hvt,
            '\nmhidden Y A VSS VSS NFET_CORE W=200n L=50n AS=1e-14 AD=1e-14 PS=1e-6 PD=1e-6 NF=1 M=1\n.ends')
        broken.update({'upper-case core model': hvt.replace('nfet_hvt', 'NFET_CORE', 1),
                       'extra element': extra_element(hvt), 'extra comment': extra_element(hvt, '\n* hidden\n.ends'),
                       'continuation line changes W': re.sub(r'(?m)^(MN0 .*)$', r'\1\n+ W=100n', hvt, count=1)})
        for label, text in broken.items():
            with self.subTest(label):
                self.assertRaises(ValueError, hc.audit_pair, 'NAND2_X1', svt, text)
        self.assertRaises(ValueError, hc.hvt_cdl, 'NAND2_X1', svt.replace('nfet_core', 'nfet_thkox', 1))

    def test_generator_side_insertion_is_rejected_by_build_entry(self):
        real = hc.hvt_cdl
        inserted = lambda name, svt: extra_element(real(name, svt))
        with mock.patch.object(hc, 'hvt_cdl', inserted):
            self.assertRaisesRegex(ValueError, 'differs|lines', hc.build_entry, 'NOR2_X1')

    def test_mos_sizes_need_the_nm_suffix(self):
        real = euler_v2.cdl_text
        bare = lambda *a, **k: re.sub(r'(?m)^(M\S+ .*?)\bW=(\d+)n', r'\1W=\2', real(*a, **k), count=1)
        with mock.patch.object(euler_v2, 'cdl_text', bare):
            self.assertRaisesRegex(ValueError, 'suffix', hc.build_entry, 'NOR2_X1')

    def test_selection_and_utility_guards(self):
        for names in ((), ('INV_X1', 'INV_X1'), ('NOT_A_CELL',)):
            self.assertRaises(ValueError, hc.build_catalog, names)
        with mock.patch.object(euler_v2, 'utility_cell', return_value=euler_v2.place('INV_X1').cell):
            self.assertRaises(ValueError, hc.build_entry, 'FILL_X1')


class DrawnGateTests(unittest.TestCase):
    """The marker checks need drawn gates: a stripped, re-typed or partial gate set must not pass build_entry."""

    @classmethod
    def setUpClass(cls):
        cls.placed = {n: euler_v2.place(n) for n in ('INV_X1', 'BUF_X1')}
        cls.layer = hc.hvt_rectangles(cls.placed['INV_X1'].cell, hc.hvt_rules())[2]

    def entry(self, name, edit):
        placed = self.placed[name]
        broken = replace(placed, cell=replace(placed.cell, rectangles=tuple(edit(list(placed.cell.rectangles)))))
        with mock.patch.object(euler_v2, 'place', return_value=broken):
            return hc.build_entry(name)

    def test_nominal_gates_match_the_cdl_fingers(self):
        self.assertEqual(hc.excluded_layers(), {'thkox': (8, 0)})
        for name in self.placed:
            entry = hc.build_entry(name)
            self.assertEqual(entry['fingers'], sum(int(n) for n in re.findall(r' NF=(\d+) ', svt_and_hvt(name)[0])))
            self.assertEqual((entry['violations']['gate_count'], entry['violations']['excluded_gate']), (0, 0))
        for name in ('TAPCELL_X1', 'FILL_X1'):
            self.assertEqual(hc.build_entry(name)['violations'], dict.fromkeys(hc.build_entry(name)['violations'], 0))
            self.assertIn('gate_count', hc.build_entry(name)['violations'])
        self.assertEqual(hc.expected_fingers(svt_and_hvt('BUF_X1')[0]), hc.build_entry('BUF_X1')['fingers'])
        self.assertEqual(hc.expected_fingers('.subckt X A\n.ends X\n'), 0)
        self.assertRaises(ValueError, hc.expected_fingers, 'M1 D G S B nfet_core W=200n L=50n NF=0 M=1\n')

    def test_missing_or_retyped_poly_is_not_vacuously_clean(self):
        poly = self.layer['poly']
        fingers = {n: hc.build_entry(n)['fingers'] for n in self.placed}
        for name in self.placed:
            stripped = self.entry(name, lambda r: [x for x in r if (x.layer, x.datatype) != poly])
            retyped = self.entry(name, lambda r: [replace(x, datatype=1) if (x.layer, x.datatype) == poly else x for x in r])
            for label, entry in (('stripped', stripped), ('9/1', retyped)):
                with self.subTest(f"{name} {label}"):
                    self.assertEqual(entry['violations']['gate_count'], fingers[name])
                    self.assertGreater(sum(entry['violations'].values()), 0)

    def test_partial_gate_loss_is_counted(self):
        poly, active = self.layer['poly'], self.layer['active']
        act = [r for r in self.placed['BUF_X1'].cell.rectangles if (r.layer, r.datatype) == active]
        first = next(r for r in self.placed['BUF_X1'].cell.rectangles if (r.layer, r.datatype) == poly
                     and any(r.x1 < a.x2 and a.x1 < r.x2 and r.y1 < a.y2 and a.y1 < r.y2 for a in act))
        entry = self.entry('BUF_X1', lambda r: [x for x in r if x is not first])
        self.assertGreater(entry['violations']['gate_count'], 0)

    def test_thick_oxide_over_a_gate_is_refused(self):
        poly = self.layer['poly']
        cover = next(r for r in self.placed['INV_X1'].cell.rectangles if (r.layer, r.datatype) == poly)
        entry = self.entry('INV_X1', lambda r: [*r, replace(cover, layer=8, datatype=0)])
        self.assertGreater(entry['violations']['excluded_gate'], 0)
        elsewhere = self.entry('INV_X1', lambda r: [*r, replace(cover, layer=8, datatype=1)])
        self.assertEqual(elsewhere['violations']['excluded_gate'], 0)
        found = hc.marker_violations(((1, 0, 0, 0, 600, 400), (9, 0, 100, -100, 200, 500),
            (8, 0, 150, 100, 160, 200)), ((80, -20, 220, 420),), dict(active=(1, 0), poly=(9, 0), vtg=(6, 0),
            vth=(7, 0), thkox=(8, 0)), hc.hvt_rules(), 0.5, expected_gates=1, excluded=('thkox',))
        self.assertEqual((found['gate_count'], found['excluded_gate']), (0, 1))

    def test_card_fails_the_broken_entries(self):
        poly = self.layer['poly']
        bad = self.entry('INV_X1', lambda r: [x for x in r if (x.layer, x.datatype) != poly])
        lacking = dict(hc.build_entry('INV_X1'), violations={})
        for entry, diagnostic in ((bad, 'violations'), (lacking, 'drawn-gate')):
            fails = []
            card._catalog_metrics({'INV_X1': entry}, ('INV_X1',), {}, fails)
            self.assertTrue(any(diagnostic in f for f in fails), fails)


class MarkerGeometryTests(unittest.TestCase):
    """PRJ.VTH.1..3 via klayout.db on one gate: poly x 100..200 over active y 0..400 (0.5 nm dbu)."""

    def violations(self, marker, vtg=(), extra=()):
        layer = dict(active=(1, 0), poly=(9, 0), vtg=(6, 0), vth=(7, 0))
        kept = ((1, 0, 0, 0, 600, 400), (9, 0, 100, -100, 200, 500), *extra)
        return hc.marker_violations(kept, marker, layer, hc.hvt_rules(), 0.5, vtg)

    def test_good_marker_and_each_defect(self):
        good = ((80, -20, 220, 420),)
        self.assertEqual(sum(self.violations(good).values()), 0)
        self.assertEqual(self.violations(((80, -20, 220, 200), (80, 240, 220, 420)))['PRJ.VTH.2'], 0)
        cases = (('PRJ.VTH.3', 'PRJ.VTH.3', ((80, -10, 220, 420),), (), ()),
            ('PRJ.VTH.1', 'PRJ.VTH.1', ((100, -20, 200, 420),), (), ()), ('PRJ.VTH.2 vth gap', 'PRJ.VTH.2',
            ((80, -20, 220, 200), (80, 220, 220, 420)), (), ()), ('vtg too close', 'PRJ.VTH.2', good,
            ((230, 0, 300, 400),), ()), ('mixed overlap off the gate', 'PRJ.VTH.2', good, ((210, 0, 300, 400),),
            ()), ('vtg contained in vth', 'PRJ.VTH.2', ((80, -20, 500, 420),), ((300, 100, 350, 150),), ()),
            ('retained vtg off the gate', 'PRJ.VTH.2', good, (), ((6, 0, 210, 0, 300, 400),)), ('coverage',
            'coverage', ((300, -20, 400, 420),), (), ()), ('vtg on gate', 'vtg_on_gate', good, ((90, 0, 210, 400),),
            ()), ('retained vtg on the gate', 'vtg_on_gate', good, (), ((6, 0, 90, 0, 210, 400),)),
            ('preexisting thin vth rectangle', 'PRJ.VTH.1', good, (), ((7, 0, 225, 0, 245, 50),)),
            ('preexisting vth too close', 'PRJ.VTH.2', good, (), ((7, 0, 230, 0, 400, 400),)))
        for label, key, marker, vtg, extra in cases:
            with self.subTest(label):
                found = self.violations(marker, vtg, extra)
                self.assertGreater(found[key], 0, found)

    def test_marker_datatype_is_exact(self):
        thin = ((90, -10, 210, 410),)  # 5 nm growth only
        full = (80, -20, 220, 420)
        self.assertGreater(self.violations(thin, extra=((7, 1, *full),))['PRJ.VTH.3'], 0)
        self.assertEqual(sum(self.violations(thin, extra=((7, 0, *full),)).values()), 0)
        self.assertEqual(hc.hvt_rectangles(euler_v2.place('INV_X1').cell, hc.hvt_rules())[2]['vth'], (7, 0))

    def test_gate_corner_enclosure_is_the_enlarged_gate_difference(self):
        # Gate (100,0,200,400); the corner (80..85, 415..420) of the 10 nm-grown gate is bare at x=85.
        for x, bare in ((85, True), (80, False)):
            found = self.violations(((0, -100, 400, 415), (x, 415, 400, 600)))
            self.assertEqual(found['PRJ.VTH.3'] > 0, bare, (x, found))

    def test_same_layer_spacing_is_isolated_not_notch(self):
        arms = ((0, 0, 180, 400), (200, 0, 380, 400))  # two 90 nm arms 10 nm apart
        bridge = ((0, 400, 380, 580),)  # a 90 nm bridge joins them into one U-shaped polygon
        self.assertEqual(self.violations((*arms, *bridge))['PRJ.VTH.2'], 0)
        self.assertEqual(self.violations(arms)['PRJ.VTH.2'], 1)


# (label, edit of the ICG_X2_HVT Verilog, True when the card must pass it)
_BEGIN = '`define BEGIN_CELL module\n'
_POWER = '`ifdef USE_POWER_PINS'
VERILOG_GATE_FIXTURES = (
    ('as generated', lambda g: g, True), ('unused define ending in module', lambda g: _BEGIN + g, True),
    ('unused define continued', lambda g: '`define BEGIN_CELL \\\n module\n' + g, True),
    ('CRLF line ends', lambda g: g.replace('\n', '\r\n'), True),
    ('line directives', lambda g: '`timescale 1ns/1ps\n`default_nettype none // x\n`celldefine\n' + g
     + '`endcelldefine\n`resetall\n', True), ('unused second branch', lambda g: f'`ifdef NEVER\n{g}`endif\n{g}', True),
    ('include guard', lambda g: f'`ifndef G\n`define G\n{g}`endif\n`ifndef G\n{g}`endif\n', True),
    ('longer module name', lambda g: g + 'module ICG_X2_HVT$aux(input Z); endmodule\n', True),
    ('duplicate', lambda g: g + g, False), ('duplicate after an unused define', lambda g: g + _BEGIN + g, False),
    ('duplicate glued to the keyword', lambda g: g + 'module\\ICG_X2_HVT (output Z);\nendmodule\n', False),
    ('duplicate of another module', lambda g: g + 'module aux; endmodule\nmodule aux; endmodule\n', False),
    ('whole module compiled out', lambda g: f'`ifdef NEVER\n{g}`endif\n', False),
    ('tool macro guard', lambda g: f'`ifndef SYNTHESIS\n{g}`endif\n', False),
    ('comment as the guard name', lambda g: g.replace(_POWER, '`ifdef /* x */USE_POWER_PINS'), False),
    ('guard name on the next line', lambda g: g.replace(_POWER, '`ifdef\nUSE_POWER_PINS'), False),
    ('ports skipped by translate_off', lambda g: g.replace(_POWER, '// synopsys translate_off\n' + _POWER).replace(
        '`endif', '`endif\n// synopsys translate_on'), False),
    ('module on a celldefine line', lambda g: g.replace('\nmodule ', '\n`celldefine module '), False),
    ('block comment ends a define', lambda g: g + '`define X a /*\n */ module aux; endmodule module aux; endmodule\n',
     False),
    ('macro makes a second module', lambda g: _BEGIN + g + '`BEGIN_CELL ICG_X2_HVT(output Z); endmodule\n', False),
    ('no endmodule', lambda g: g.replace('endmodule', ''), False),
    ('input declared reg', lambda g: g.replace('input TE', 'input reg TE'), False),
    ('unterminated conditional', lambda g: g + '`ifdef NEVER\n', False),)


def pinned_ngspice():
    """Probe ngspice only when a test body runs, never at import or decoration time."""
    ngspice = icg.resolve_ngspice()
    if ngspice is None:
        if fast():
            raise unittest.SkipTest('requires pinned ngspice-44.2')
        raise AssertionError('pinned ngspice-44.2 is required in native mode')
    return ngspice


class SimulationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ngspice = pinned_ngspice()
        cls.work = cls.enterClassContext(tempfile.TemporaryDirectory())
        warm(cls.ngspice)
        cls.icg = {(c, f): gate(cls.ngspice, cls.work, c, f) for c in ('ICG_X1', 'ICG_X2') for f in ('svt', 'hvt')}

    def test_icg_follows_clock_stays_off_and_is_glitch_free(self):
        for key, m in self.icg.items():
            with self.subTest(key):
                self.assertTrue(all(map(math.isfinite, m.values())))
                self.assertEqual(icg.icg_verdict(m), 'PASS')
                self.assertTrue(m['en_hi'] > .8 and m['te_hi'] > .8 and m['te_hi2'] > .8 and m['en_lo'] < .2
                                and m['te_lo'] < .1)
                self.assertTrue(m['tpd'] > 0 and m['off_max'] < .05 and m['glitch_max'] < .15)
                self.assertTrue(m['fall_hold'] > .8 and m['dip_min'] > .8)
        self.assertGreater(gate(self.ngspice, self.work, 'ICG_X1', 'svt', naive=True)['glitch_max'], .8)

    def check_gate_fault(self, cdl, violates):
        result = gate(self.ngspice, self.work, 'ICG_X1', 'svt', cdl=cdl)
        self.assertTrue(violates(result), result)
        self.assertEqual(icg.icg_verdict(result), 'FAIL')

    def test_enable_falling_or_dipping_while_clock_high_cannot_clip_the_pulse(self):
        self.check_gate_fault(clip_cdl(), lambda m: m['fall_hold'] < .2 and m['dip_min'] < .2)

    def test_te_only_bypass_is_rejected(self):
        self.check_gate_fault(bypass_cdl(), lambda m: m['te_pre'] > .8 and m['tpd_te'] <= 0)

    def test_te_high_gclk_must_fall_between_two_scan_pulses(self):
        self.check_gate_fault(skip_cdl(), lambda m: m['te_lo'] > .8)
        for good in (self.icg['ICG_X1', 'svt'], self.icg['ICG_X2', 'hvt']):
            self.assertLess(good['te_lo'], .1)
            self.assertGreater(good['te_hi2'], .8)
        for edit in (dict(te_hi2=.5), dict(te_lo=.15)):
            self.assertEqual(icg.icg_verdict(dict(self.icg['ICG_X1', 'svt'], **edit)), 'FAIL')

    def test_drive_and_threshold_ordering(self):
        for flavor in ('svt', 'hvt'):
            self.assertLess(self.icg['ICG_X2', flavor]['tpd'], self.icg['ICG_X1', flavor]['tpd'])
        for cell in ('ICG_X1', 'ICG_X2'):
            self.assertGreater(self.icg[cell, 'hvt']['tpd'], self.icg[cell, 'svt']['tpd'])
        for cell in ('INV_X1', 'NAND2_X1'):
            (ds, ls), (dh, lh) = (delay(self.ngspice, self.work, cell, f) for f in ('svt', 'hvt'))
            self.assertTrue(dh > ds and lh < ls)

    def test_antenna_iv_and_reversed_fixture(self):
        m = icg.antenna_metrics(antenna(self.ngspice, self.work))
        self.assertTrue(m['leak_max_a'] < 1e-6 and m['clamp_0p8_a'] > 100e-6 and m['clamp_1p0_a'] > 100e-6)
        self.assertEqual(icg.antenna_verdict(m), 'PASS')
        bad = icg.antenna_metrics(antenna(self.ngspice, self.work, True))
        self.assertGreater(bad['forward_vdd_a'], 100e-6)
        self.assertEqual(icg.antenna_verdict(bad), 'FAIL')

    def test_simulator_cleanup_spares_files_the_caller_already_has(self):
        with tempfile.TemporaryDirectory() as work:
            keep = [Path(work) / 'preexisting.dat', Path(work) / 'old.raw']
            for path in keep:
                path.write_bytes(b'caller data')
            sub = Path(work) / 'sub'
            sub.mkdir()
            (sub / 'nested.dat').write_bytes(b'caller data')
            icg.measure_antenna(self.ngspice, cwd=work)
            self.assertTrue(all(p.read_bytes() == b'caller data' for p in (*keep, sub / 'nested.dat')))
            self.assertEqual(sorted(p.name for p in Path(work).iterdir()), ['old.raw', 'preexisting.dat', 'sub'])

    def test_antenna_parser_rejects_incomplete_grid(self):
        good = icg.run_ngspice(icg.antenna_deck(), self.ngspice, cwd=self.work)
        for label, edit in (('nan voltage', lambda t: re.sub(r'(?m)^(10\s+)\S+', r'\1nan', t, count=1)),
                            ('nan current', lambda t: re.sub(r'(?m)^(10\s+\S+\s+)\S+', r'\1nan', t, count=1)),
                            ('moved voltage', lambda t: re.sub(r'(?m)^(10\s+)\S+', r'\g<1>0.123', t, count=1))):
            with self.subTest(label), mock.patch.object(icg, 'run_ngspice', return_value=edit(good)):
                self.assertRaises(ValueError, icg.measure_antenna, self.ngspice)

    def test_waveform_file_is_refused_and_purged(self):
        deck = '\n'.join(['t', 'V1 a 0 1', 'Rl a 0 1k', '.control', 'tran 1n 10n', 'write t.raw', 'quit',
                           '.endc', '.end', ''])
        with tempfile.TemporaryDirectory() as work:
            self.assertRaisesRegex(ValueError, 'waveform', icg.run_ngspice, deck, self.ngspice, cwd=work)
            self.assertEqual(list(Path(work).glob('*.raw')), [])


class PolicyAndArtifactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.arch = card.load_architecture()

    def lef_problems(self, master):
        return card._lef_problems(master, self.arch)

    def check_lef_clean(self, master):
        self.assertEqual(self.lef_problems(master), [])
        self.assertEqual(card.artifact_problems(), [])

    def check_lef_rejected(self, master, label=None, *, diagnostic=None):
        self.assertTrue(self.lef_problems(master), label)
        self.assertTrue(any((diagnostic or master) in p for p in card.artifact_problems()), label)

    def edited_artifact(self, generator, edit):
        with mock.patch.object(icg, generator, edit):
            return card.artifact_problems()

    def run_stub(self, stdout, code=0):
        done = mock.Mock(returncode=code, stdout=stdout, stderr='')
        with mock.patch.object(icg.subprocess, 'run', return_value=done):
            return icg.run_ngspice('x', '/bin/true')

    def test_simulator_policy(self):
        self.run_stub('Warning: Moin = 25 is too large.\nok\n')
        self.assertRaisesRegex(ValueError, 'unexpected', self.run_stub, 'Warning: some new notice\n')
        self.assertRaisesRegex(ValueError, 'exit code', self.run_stub, '', code=1)
        for text in ('tpd = failed\n', 'tpd = nan\n', ''):
            self.assertRaises(ValueError, icg.values, text, ('tpd',))
        self.assertEqual(icg.values('tpd = 1.5e-10 targ= 1\n', ('tpd',)), {'tpd': 1.5e-10})

    def reject_lef_edits(self, master, edits, *, changed=False, diagnostic=None):
        for label, old, new in edits:
            edit = self.edit_lef(master, lambda text: text.replace(old, new, 1))
            if changed:
                self.assertNotEqual(edit(master), icg.lef(master), label)
            with self.subTest(label), mock.patch.object(icg, 'lef', edit):
                self.check_lef_rejected(master, label, diagnostic=diagnostic)

    def check_lef_diagnostic(self, master, *needles):
        problems = self.lef_problems(master)
        self.assertTrue(any(all(needle in p for needle in needles) for p in problems), problems)

    def test_artifacts_follow_the_contract(self):
        self.assertEqual(card.artifact_problems(), [])
        lib = icg.MODEL.read_text()
        for cell in ('ICG_X1', 'ICG_X2'):
            svt, hvt = icg.icg_cdl(cell), icg.icg_cdl(cell, 'hvt')
            self.assertEqual(svt.splitlines()[1], f'.subckt {cell} CLK EN TE GCLK VDD VSS')
            self.assertIn(f'.subckt {cell}_HVT ', hvt)
            self.assertIn('clock_gating_integrated_cell', icg.icg_verilog(cell))
            for text in (svt, hvt, icg.antenna_cdl(), icg.antenna_cdl('hvt')):
                for model in set(re.findall(r'(?m)^M\S+(?: \S+){4} (\S+) ', text)):
                    self.assertIn(f'.model {model}.1 ', lib)
        self.assertIn('ANTENNADIFFAREA', icg.lef('ANTENNA_X1'))
        for name in ('ICG_X1', 'ICG_X2', 'ANTENNA_X1'):
            for master in (name, name + '_HVT'):
                text = icg.lef(master)
                self.assertIn(f'MACRO {master}\n', text)
                self.assertIn(f'RECT 0 0 {re.search(r"SIZE (\S+) BY", text.split("MACRO")[1])[1]} 0.07 ;', text)
                self.assertIn('RECT 0 1.33 ', text)
        self.assertRaises(ValueError, icg.lef, 'NOT_A_CELL')

    def test_lef_checker_sees_halved_rails(self):
        self.assertEqual(self.lef_problems('ANTENNA_X1_HVT'), [])
        with self.replace_lef('0 0 0.38 0.07 ;', '0 0 0.38 0.035 ;'):
            self.assertTrue(any('VSS rail' in p for p in self.lef_problems('ANTENNA_X1')))

    def test_antenna_lef_is_an_antenna_cell_class(self):
        for master in ('ANTENNA_X1', 'ANTENNA_X1_HVT'):
            self.assertIn(f'MACRO {master}\n  CLASS CORE ANTENNACELL ;\n', icg.lef(master))
        for master in ('ICG_X1', 'ICG_X2_HVT'):
            self.assertIn(f'MACRO {master}\n  CLASS CORE ;\n', icg.lef(master))
        with self.replace_lef('CLASS CORE ANTENNACELL', 'CLASS CORE'):
            self.assertTrue(any('class' in p for p in self.lef_problems('ANTENNA_X1')))

    def test_artifact_checker_rejects_port_and_model_defects(self):
        real_v, real_c = icg.icg_verilog, icg.antenna_cdl
        renamed = lambda cell, flavor='svt': re.sub(r'\bTE\b', 'TEST_ENABLE', real_v(cell, flavor))
        with mock.patch.object(icg, 'icg_verilog', renamed):
            self.assertTrue(any('Verilog' in p for p in card.artifact_problems()))
        unshipped = lambda flavor='svt': real_c(flavor).replace('nfet_hvt', 'unshipped_test_model')
        with mock.patch.object(icg, 'antenna_cdl', unshipped):
            self.assertTrue(any('model token' in p or 'differs' in p for p in card.artifact_problems()))
        wrong_flavor = icg.icg_cdl('ICG_X1', 'hvt').replace('nfet_hvt', 'nfet_core', 1)
        self.assertTrue(card._model_problems('ICG_X1_HVT', wrong_flavor, 'hvt'))
        self.assertTrue(card._model_problems('X', 'no transistor here\n', 'svt'))
        self.assertEqual(card._verilog_ports(icg.antenna_verilog(), 'ANTENNA_X1'), ['A', 'VDD', 'VSS'])

    def test_checker_rejects_extra_models_devices_and_ports(self):
        real_c, real_v = icg.antenna_cdl, icg.icg_verilog
        extra = lambda flavor='svt': real_c(flavor).replace(
            '.ends', '.model extra_diode D (IS=1e-18)\nDextra VSS A extra_diode\n.ends')
        problems = self.edited_artifact('antenna_cdl', extra)
        self.assertTrue(any('ANTENNA_X1' in p and 'not a shipped MOS' in p for p in problems), problems)
        self.assertTrue(any('ANTENNA_X1_HVT' in p and 'not a shipped MOS' in p for p in problems), problems)
        grouped = lambda cell, flavor='svt': (real_v(cell, flavor).replace('input TE,', 'input TE, AUX,')
                                              if (cell, flavor) == ('ICG_X2', 'hvt') else real_v(cell, flavor))
        with mock.patch.object(icg, 'icg_verilog', grouped):
            self.assertTrue(any('ICG_X2_HVT' in p and 'Verilog' in p for p in card.artifact_problems()))
        self.assertEqual(card._verilog_ports(grouped('ICG_X2', 'hvt'), 'ICG_X2_HVT'),
                         ['CLK', 'EN', 'TE', 'AUX', 'GCLK', 'VDD', 'VSS'])
        for bad in ('input [1:0] A', 'A', 'input A,'):
            self.assertIsNone(card._verilog_ports(f'module M(\n  {bad}\n);\nendmodule', 'M'), bad)

    def test_verilog_directions_and_power_guard_are_exact(self):
        real = icg.icg_verilog
        for label, edit in (('wrong direction', lambda t: t.replace('output wire GCLK', 'input wire GCLK')),
                            ('misspelled guard', lambda t: t.replace('`ifdef USE_POWER_PINS', '`ifdef USE_POWER_PIN'))):
            changed = lambda cell, flavor='svt': edit(real(cell, flavor))
            with self.subTest(label), mock.patch.object(icg, 'icg_verilog', changed):
                self.assertTrue(any('Verilog' in p for p in card.artifact_problems()))
        text = icg.antenna_verilog()
        self.assertEqual(card._verilog_header(text, 'ANTENNA_X1', False), [('input', 'A')])
        self.assertEqual(card._verilog_header(text.replace('USE_POWER_PINS', 'USE_POWER_PIN'), 'ANTENNA_X1', True),
                         [('input', 'A')])

    def test_lef_power_pin_needs_the_complete_rectangle_inventory(self):
        shorted = lambda cell: REAL.lef(cell).replace('      RECT 0 0 0.38 0.07 ;\n', '      RECT 0 0 0.38 0.07 ;\n'
                                                  '      RECT 0.1 0 0.2 1.4 ;\n', 1)
        self.assertNotEqual(shorted('ANTENNA_X1_HVT'), REAL.lef('ANTENNA_X1_HVT'))
        with mock.patch.object(icg, 'lef', shorted):
            self.assertTrue(any('VSS' in p for p in self.lef_problems('ANTENNA_X1_HVT')))
            self.assertTrue(any('VSS' in p for p in card.artifact_problems()))
        with self.replace_lef('LAYER metal2', 'LAYER metal3', 1):
            self.assertTrue(self.lef_problems('ICG_X1'))

    def test_lef_ports_need_their_exact_distinct_positions(self):
        clk = '0.06 0.2075 0.13 0.3525'
        text = REAL.lef('ICG_X2_HVT')
        self.assertIn(clk, text)
        gclk = re.search(r'PIN GCLK.*?RECT (\S+ \S+ \S+ \S+) ;', text, re.S)[1]
        with self.replace_lef(gclk, clk, master='ICG_X2_HVT'):
            problems = self.lef_problems('ICG_X2_HVT')
            self.assertTrue(any('GCLK' in p and 'position' in p for p in problems), problems)
            self.assertTrue(any('GCLK' in p and 'CLK' in p and 'overlap' in p for p in problems), problems)
            self.assertTrue(any('GCLK' in p for p in card.artifact_problems()))
        with self.replace_lef(clk, '0.061 0.2075 0.131 0.3525'):
            self.assertTrue(any('position' in p for p in self.lef_problems('ICG_X1')))
        with self.replace_lef('RECT 0 0 0.38 0.07 ;', 'RECT 0 0 0.38 0.07 ;'.replace('0.38', '0.37')):
            self.assertTrue(self.lef_problems('ANTENNA_X1'))

    def test_lef_inline_second_port_and_stray_statements_are_rejected(self):
        real, master, end = icg.lef, 'ANTENNA_X1', '  END VSS'
        rect = 'LAYER metal1 ; RECT 0.1 0 0.2 1.4 ; END'
        supply = (
            ('inline port', f'    PORT {rect}\n{end}'), ('same-line port', f'  PORT {rect} END VSS'),
            ('duplicate rail port', f'    PORT LAYER metal1 ; RECT 0 0 0.38 0.07 ; END\n{end}'),
            ('extra statement', f'    OBS {rect}\n{end}'), ('stray rect in pin', f'    RECT 0.1 0 0.2 1.4 ;\n{end}'))
        edits = (*((label, end, new) for label, new in supply),
                 ('inline in VDD', '  END VDD', f'    PORT {rect}\n  END VDD'),
                 ('obs after pins', 'END ANTENNA_X1', 'OBS LAYER metal1 ; RECT 0 0 1 1 ; END\nEND ANTENNA_X1'),
                 ('missing semicolon', 'USE GROUND ;', 'USE GROUND'))
        for label, old, new in edits:
            changed = self.edit_lef(None, lambda text: text.replace(old, new))
            self.assertNotEqual(changed(master), real(master), label)
            with self.subTest(label), mock.patch.object(icg, 'lef', changed):
                self.assertTrue(self.lef_problems(master), label)
                self.assertTrue(card.artifact_problems(), label)
        pins, error = card._lef_pins(real('ICG_X1'), 'ICG_X1')
        self.assertEqual((list(pins), error), (['CLK', 'EN', 'TE', 'GCLK', 'VDD', 'VSS'], None))
        self.assertEqual(self.lef_problems('ICG_X1'), [])

    def test_lef_keywords_are_case_insensitive_and_names_keep_their_case(self):
        words = r'\b(MACRO|CLASS|ORIGIN|SIZE|SYMMETRY|SITE|PIN|DIRECTION|USE|PORT|LAYER|RECT|END|ANTENNADIFFAREA)\b'
        lowered = lambda cell: re.sub(words, lambda m: m[1].lower(), REAL.lef(cell)).replace(
            '\nend LIBRARY', '\nEnd Library')
        self.assertNotEqual(lowered('ICG_X1'), REAL.lef('ICG_X1'))
        with mock.patch.object(icg, 'lef', lowered):
            pins, error = card._lef_pins(icg.lef('ICG_X1'), 'ICG_X1')
            self.assertEqual((list(pins), error), (['CLK', 'EN', 'TE', 'GCLK', 'VDD', 'VSS'], None))
            self.assertEqual(pins['GCLK'][2], 'OUTPUT')
            self.assertEqual(card._lef_pins(icg.lef('ICG_X1'), 'icg_x1')[1], 'has no single macro of that name')
        with self.replace_lef('LAYER metal2', 'LAYER METAL2'):
            self.assertTrue(self.lef_problems('ICG_X1'))

    def test_lef_header_is_read_from_the_same_comment_stripped_case_insensitive_parse(self):
        commented = self.edit_lef('ICG_X2_HVT', lambda text: text.replace(
            'SIZE 2.66 BY 1.4 ;', '# SIZE 2.66 BY 1.4 ;\n  size 2.66 by 1.26 ;'))
        self.assertNotEqual(commented('ICG_X2_HVT'), REAL.lef('ICG_X2_HVT'))
        with mock.patch.object(icg, 'lef', commented):
            self.check_lef_diagnostic('ICG_X2_HVT', 'size')
            self.assertTrue(any('ICG_X2_HVT' in p and 'size' in p for p in card.artifact_problems()))
        for spelling in ('macro', 'mAcRo'):
            def lowered(cell, spelling=spelling):
                words = (r'\b(CLASS|ORIGIN|SIZE|BY|SYMMETRY|SITE|PIN|DIRECTION|USE|PORT|LAYER|RECT|END|ANTENNADIFFAREA)\b')
                text = re.sub(words, lambda m: m[1].lower(), REAL.lef(cell))
                return text.replace('MACRO ICG_X2_HVT', f'{spelling} ICG_X2_HVT') if cell == 'ICG_X2_HVT' else text
            self.assertIn(f'{spelling} ICG_X2_HVT', lowered('ICG_X2_HVT'))
            with self.subTest(spelling), mock.patch.object(icg, 'lef', lowered):
                self.check_lef_clean('ICG_X2_HVT')
        for label, old, new, count in (
                ('wrong class', 'MACRO ICG_X2_HVT\n  CLASS CORE ;', 'MACRO ICG_X2_HVT\n  CLASS BLOCK ;', -1),
                ('repeated size', '  SIZE 2.66 BY 1.4 ;', '  SIZE 2.66 BY 1.4 ;\n  SIZE 2.66 BY 1.4 ;', -1),
                ('other site', 'SITE zpdk45_core ;', 'SITE ZPDK45_CORE ;', 1)):
            with self.subTest(label), self.replace_lef(old, new, count, master='ICG_X2_HVT'):
                self.assertTrue(self.lef_problems('ICG_X2_HVT'), label)

    def test_lef_origin_and_foreign_must_stay_at_zero(self):
        origin = 'ORIGIN 0 0 ;'
        for label, old, new in (('origin up', origin, 'ORIGIN 0 0.14 ;'),
            ('origin right', origin, 'ORIGIN 0.14 0 ;'), ('origin repeated', origin, f'{origin}\n  {origin}'),
            ('origin malformed', origin, 'ORIGIN 0 ;'), ('origin missing', f'  {origin}\n', ''),
            ('foreign shifted', origin, f'{origin}\n  FOREIGN ICG_X2_HVT 0 0.14 ;')):
            changed = self.edit_lef('ICG_X2_HVT', lambda text: text.replace(old, new))
            self.assertNotEqual(changed('ICG_X2_HVT'), REAL.lef('ICG_X2_HVT'), label)
            with self.subTest(label), mock.patch.object(icg, 'lef', changed):
                self.assertTrue(any('ORIGIN' in p or 'FOREIGN' in p for p in self.lef_problems('ICG_X2_HVT')), label)
                self.assertTrue(any('ICG_X2_HVT' in p for p in card.artifact_problems()), label)
        for label, new in (('lowercase origin', 'origin 0 0 ;'),
                           ('zero foreign', f'{origin}\n  FOREIGN ICG_X2_HVT 0 0 ;')):
            with self.subTest(label), self.replace_lef(origin, new, master='ICG_X2_HVT'):
                self.check_lef_clean('ICG_X2_HVT')

    def test_lef_foreign_forms_and_the_exact_zero_rule(self):
        def edited(origin='ORIGIN 0 0 ;', foreign=None):
            text = origin + ('' if foreign is None else f'\n  FOREIGN {foreign} ;')
            return self.edit_lef('ICG_X2_HVT', lambda lef: lef.replace('ORIGIN 0 0 ;', text))

        name = 'ICG_X2_HVT'
        legal = [edited(foreign=f) for f in (name, f'{name} 0 0', f'{name} 0 0 N', f'{name} -0 0.0 fs',
                                             f'{name} 0. .0e+3 FW', f'{name} ( 0 0 )', f'{name} ( 0 0 ) S')]
        legal += [edited(origin=f'ORIGIN {o} ;') for o in ('( 0 0 )', '-0.0 0e5')]
        for changed in legal:
            with self.subTest(changed(name).split('MACRO')[1][:90]), mock.patch.object(icg, 'lef', changed):
                self.check_lef_clean(name)
        near = ('0 0.000000001', '0 1e-9', '1e-400 0', '+0 0', '0_0 0', 'nan 0', '0 inf', '( 0 0', '0 0 )', '0')
        bad = [('ORIGIN', edited(origin=f'ORIGIN {o} ;')) for o in near]
        bad += [('FOREIGN', edited(foreign=f'{name} {o}')) for o in near]
        bad += [('FOREIGN', edited(foreign=f)) for f in (f'{name} 0 0 BOGUS', f'{name} 0 0 0.14',
            f'{name} 0 0 0', f'{name} N', f'{name} 0 0 N N', f'{name} 0.14 0 N', f'{name} ( 0 0.14 )', '0 0')]
        for key, changed in bad:
            with self.subTest(changed(name).split('MACRO')[1][:90]), mock.patch.object(icg, 'lef', changed):
                self.check_lef_diagnostic(name, key)
                self.assertTrue(any(name in p and key in p for p in card.artifact_problems()))

    def test_lef_rect_literals_must_state_whole_database_units(self):
        name, rail, port = 'ICG_X2_HVT', 'RECT 0 0 2.66 0.07 ;', 'RECT 0.06 0.2075 0.13 0.3525 ;'
        def edited(old, new):
            self.assertIn(old, REAL.lef(name))
            return lambda cell: REAL.lef(cell).replace(old, f'RECT {new} ;') if cell == name else REAL.lef(cell)

        # Half a unit: the pinned reader places each of the first five elsewhere (away from zero), round() did not.
        moved = [(rail, r) for r in ('0 0 2.66 0.07025', '-0.00025 0 2.66 0.07', '0 -0.00025 2.66 0.07',
                                     '0 0 2.66025 0.07')]
        moved += [(port, '0.06025 0.2075 0.13025 0.3525')]
        moved += [(rail, r) for r in ('0 0 2.66 0.0700000001', '0 0 2.66 0.07000000000000000000000000000001',
                                      '1e-400 0 2.66 0.07', '1e-99999999999999999999 0 2.66 0.07', '0 0 2.66 1e308')]
        moved += [(port, '0.05975 0.2075 0.12975 0.3525')]
        for old, new in moved:
            with self.subTest(new), mock.patch.object(icg, 'lef', edited(old, new)):
                self.check_lef_rejected(name)
        for old, new in ((rail, '-0 0.0 2.660 7e-2'), (rail, '0. .0 266E-2 .0700'),
                         (port, '6e-2 0.20750 .13 3.525e-1')):
            with self.subTest(new), mock.patch.object(icg, 'lef', edited(old, new)):
                self.check_lef_clean(name)

    def test_lef_foreign_takes_every_cell_name_the_reader_takes(self):
        name = 'ICG_X2_HVT'
        ordinary = ('ICG-X2-HVT', 'icg.gds', 'a/b', 'a[0]', '9abc', '0.14', '-', '+x', 'a#b', 'x(', '&ENDALIAS',
                    'PIN', 'end', 'Macro', 'LAYER', 'N')
        punctuation = ('a;b', 'a"b', 'a;', ';a', ';;', 'a"', 'A"B"', 'a";"b', 'PIN;', 'END"', 'a\x0cb', 'a\x01b')
        invalid = ('(', ')', '*', '+', '&alias', '&ALIAS', '"q"', '"q', '"', '"a b"', ';', '#a', 'é', 'a;é')
        valid_operands, bad_operands = ('', ' 0 0', ' 0 0 N', ' ( 0 0 ) fs'), (' 0 0.14 N', ' 0 0 BOGUS', ' 0 0 0.14')
        for category, names in (('ordinary', ordinary), ('punctuation', punctuation), ('invalid', invalid)):
            for cell in names:
                if category != 'invalid':
                    for operands in valid_operands:
                        foreign = cell + operands
                        with self.subTest(foreign), self.foreign_lef(name, foreign):
                            self.check_lef_clean(name)
                for operands in {'ordinary': bad_operands,
                    'punctuation': (*bad_operands, ' 0 0; N', ' 0 0 N"'), 'invalid': ('', ' 0 0 N')}[category]:
                    foreign = cell + operands
                    with self.subTest(foreign), self.foreign_lef(name, foreign):
                        if category == 'ordinary':
                            self.assertTrue(any('FOREIGN' in p for p in self.lef_problems(name)))
                        else:
                            self.assertTrue(any(name in p for p in card.artifact_problems()))
        for unterminated in ('a;', 'x 0 0;', 'x 0 0 N;'):
            with self.subTest(unterminated), self.foreign_lef(name, unterminated, terminator=''):
                self.assertTrue(self.lef_problems(name))
        site = f'SITE {icg.SITE} ;\n  PIN'
        lost = self.edit_lef(name, lambda text: text.replace(site, site.replace('  PIN', '  FOREIGN\n  PIN')))
        self.assertNotEqual(lost(name), icg.lef(name))
        with mock.patch.object(icg, 'lef', lost):
            self.assertTrue(self.lef_problems(name))

    def foreign_lef(self, master, clause, *, terminator=' ;'):
        origin = 'ORIGIN 0 0 ;'
        return self.replace_lef(origin, f'{origin}\n  FOREIGN {clause}{terminator}', master=master)

    def test_lef_every_operand_the_reader_judges_is_checked(self):
        size, rect = 'SIZE 2.66 BY 1.4 ;', 'RECT 0.06 0.2075 0.13 0.3525 ;'
        port = '    ANTENNADIFFAREA {} ;\n    PORT'
        self.reject_lef_edits('ICG_X2_HVT', (('symmetry token', 'SYMMETRY X Y ;', 'SYMMETRY X BOGUS ;'),
            ('symmetry missing', '  SYMMETRY X Y ;\n', ''), ('use token', 'USE SIGNAL ;', 'USE BOGUS ;'),
            ('use of a rail', 'USE POWER ;', 'USE SIGNAL ;'), ('use missing', 'USE GROUND ;', ''),
            ('diff area token', '    PORT', port.format('BOGUS')), ('diff area nan', '    PORT', port.format('nan')),
            ('diff area negative', '    PORT', port.format('-1')), ('underscore size', size, 'SIZE 2.6_6 BY 1.4 ;'),
            ('signed size', size, 'SIZE +2.66 BY 1.4 ;'), ('underscore rect', rect, 'RECT 0.0_6 0.2075 0.13 0.3525 ;'),
            ('attached semicolon', size, 'SIZE 2.66 BY 1.4;'), ('glued comment', size, size + '#x'),
            ('hash inside the site name', 'SITE zpdk45_core ;\n  PIN', 'SITE zpdk45_core#x\n ;\n  PIN'),
            ('form feed', 'ORIGIN 0 0', 'ORIGIN\f0 0'), ('no-break space', 'ORIGIN 0 0', 'ORIGIN\xa00 0'),
            ('preamble statement', 'MACRO ', 'BOGUS junk ;\nMACRO '),
            ('preamble site class', '  CLASS CORE ;\n  SYMMETRY Y ;', '  CLASS BOGUS ;\n  SYMMETRY Y ;'),
            ('preamble site name', 'END zpdk45_core', 'END ZPDK45_CORE'),
            ('preamble site size', 'SIZE 0.19 BY 1.4 ;', 'SIZE 0.19 BY 1.26 ;')), changed=True)
        # comments (with quotes, semicolons and any character) and tab or CR separators are still read
        with self.replace_lef('ORIGIN 0 0 ;', '# SIZE 9 BY 9 ; "\xa0\n\tORIGIN\t0\t0 ; # "x ;\r'):
            self.assertEqual(card.artifact_problems(), [])

    def test_verilog_header_is_not_read_from_a_comment_or_string(self):
        real = icg.antenna_verilog()
        good = [('input', 'A'), ('inout', 'VDD'), ('inout', 'VSS')]
        decoy = 'module ANTENNA_X1(input A, inout VDD, inout VSS);'
        wrong = real.replace('input A', 'output A')
        for label, prefix in (('line comment', f'// {decoy}\n'), ('block comment', f'/* {decoy} */\n'),
                              ('string', f'// x\n/* y */ initial $display("{decoy}");\n')):
            with self.subTest(label):
                self.assertEqual(card._verilog_header(prefix + real, 'ANTENNA_X1', True), good)
                self.assertEqual(card._verilog_header(prefix + wrong, 'ANTENNA_X1', True)[0], ('output', 'A'))
        self.assertEqual(card._verilog_header(real.replace('input A', 'input /* ); */ A'), 'ANTENNA_X1', True), good)
        # quotes and comment marks inside an escaped identifier open nothing and hide nothing
        for word in ('\\a"b', '\\c//d', '\\x/*'):
            inside = real.replace('endmodule', f'  wire {word} ;\nendmodule')
            with self.subTest(word):
                self.assertEqual(card._verilog_header(inside, 'ANTENNA_X1', True), good)
        hidden = real.replace('endmodule', '  wire \\x/* ;\nendmodule') + wrong + '// */\n'
        glued = real + 'module\\ANTENNA_X1 (output Z);\n  assign Z = 1\'b1;\nendmodule\n'
        for label, text in (('second name glued to the keyword', glued), ('hidden second module', hidden),
            ('escaped second name', real + wrong.replace('module ANTENNA_X1', 'module \\ANTENNA_X1 ')),
            ('two modules', real + wrong), ('open comment', real + '/* x'), ('open string', real + '"x')):
            self.assertIsNone(card._verilog_header(text, 'ANTENNA_X1', True), label)
        # a longer name that only starts with the module name is another module, not a second definition
        for other in ('\\ANTENNA_X1$aux ', 'ANTENNA_X1$aux '):
            with self.subTest(other):
                text = f'{real}module {other}(input Z); endmodule\n'
                self.assertEqual(card._verilog_header(text, 'ANTENNA_X1', True), good)

    def test_verilog_duplicate_and_directive_fixtures_through_the_card(self):
        real = icg.icg_verilog
        for label, edit, clean in VERILOG_GATE_FIXTURES:
            changed = lambda cell, flavor='svt', edit=edit: (edit(real(cell, flavor)) if (cell, flavor) == ('ICG_X2', 'hvt')
                                                             else real(cell, flavor))
            with self.subTest(label), mock.patch.object(icg, 'icg_verilog', changed):
                problems = card.artifact_problems()
                if clean:
                    self.assertEqual(problems, [])
                else:
                    self.assertEqual({p.split(':')[0] for p in problems}, {'ICG_X2_HVT'}, problems)
                    self.assertTrue(all('Verilog' in p for p in problems), problems)

    def test_verilog_reading_matches_the_pinned_yosys(self):
        yosys = executable('yosys')
        if shutil.which(yosys) is None:
            if fast():
                raise unittest.SkipTest('requires the pinned yosys')
            raise AssertionError('the pinned yosys is required in native mode')
        gate, name = icg.icg_verilog('ICG_X2', 'hvt'), 'ICG_X2_HVT'
        texts = [(label, edit(gate), clean) for label, edit, clean in VERILOG_GATE_FIXTURES]

        def read(text, power):
            """(direction, port) list of the module as yosys reads it; None when it reads no such module."""
            with tempfile.TemporaryDirectory() as work:
                Path(work, 'm.v').write_bytes(text.encode())
                define = '-DUSE_POWER_PINS ' if power else ''
                run = subprocess.run([yosys, '-q', '-p', f'read_verilog -noblackbox {define}m.v; proc; write_json o.json'],
                                     cwd=work, capture_output=True, text=True, timeout=120)
                if run.returncode:
                    return None
                module = json.loads(Path(work, 'o.json').read_text())['modules'].get(name)
                return module and [(port['direction'], pin) for pin, port in module['ports'].items()]

        want = {power: card._verilog_header(gate, name, power) for power in (False, True)}
        cases = [(label, text, power, clean) for label, text, clean in texts for power in (False, True)]
        with concurrent.futures.ThreadPoolExecutor(job_budget()) as pool:
            seen = list(pool.map(lambda case: read(case[1], case[2]), cases))
        for (label, text, power, clean), theirs in zip(cases, seen, strict=True):
            mine = card._verilog_header(text, name, power)
            with self.subTest(label, power=power):
                if mine is not None:  # whatever the card reads, yosys reads the same
                    self.assertEqual(theirs, mine)
                if clean:  # and a text the card must pass gives yosys the expected ports
                    self.assertEqual((mine, theirs), (want[power], want[power]))

    def test_cdl_must_be_one_whole_subcircuit(self):
        real = icg.antenna_cdl
        def edited(edit):
            def changed(flavor='svt'):
                return edit(real(flavor), ('ANTENNA_X1' + ('_HVT' if flavor == 'hvt' else '')), icg.MODELS[flavor][0])
            return changed

        device = lambda model: f'M9 Z Z Z Z {model} W=200n L=50n NF=1\n'
        for label, edit in (('indented second definition', lambda t, n,
            m: f'{t}  .subckt {n} Z\n  {device(m)}  .ends {n}\n'), ('device after the block', lambda t, n,
            m: t + device(m)), ('device before the block', lambda t, n, m: device(m) + t), ('no .ends', lambda t, n,
            m: t.split('.ends')[0]), ('.ends of another name', lambda t, n, m: t.replace(f'.ends {n}', '.ends OTHER'))):
            with self.subTest(label), mock.patch.object(icg, 'antenna_cdl', edited(edit)):
                self.assertTrue(any('ANTENNA_X1' in p and '.subckt' in p for p in card.artifact_problems()))
        svt, hvt = icg.antenna_cdl(), icg.antenna_cdl('hvt')
        twice = lambda text: text + '  ' + text.splitlines()[1] + '\n'
        with self.assertRaisesRegex(ValueError, 'pin order or subcircuit name'):
            hc.audit_pair('ANTENNA_X1', twice(svt), twice(hvt))

    def test_rule_file_with_a_duplicate_key_or_nan_is_refused(self):
        source = (hc.ROOT / 'tech/hvt.json').read_text()
        for label, text in (('duplicate', source.replace('{', '{"rules": [], ', 1)),
                            ('nan', source.replace('{', '{"x": NaN, ', 1))):
            with self.subTest(label), tempfile.TemporaryDirectory() as root:
                Path(root, 'tech').mkdir()
                Path(root, 'tech/hvt.json').write_text(text)
                self.assertRaisesRegex(ValueError, 'invalid JSON', hc.hvt_rules, root)

    def test_lef_lowercase_pin_before_the_first_pin_is_parsed_and_rejected(self):
        bypass = ('  pin BYPASS\n    direction inout ;\n    use signal ;\n    port\n      layer metal1 ;\n'
                  '      rect 0 0 0.38 1.4 ;\n    end\n  end BYPASS\n')
        extra = ('  pin EXTRA\n    direction input ;\n    use signal ;\n    port\n      layer metal2 ;\n'
                 '      rect 0.06 0.2075 0.13 0.3525 ;\n    end\n  end EXTRA\n')
        for label, master, first, text, pin in (('bridging', 'ANTENNA_X1_HVT', '  PIN A\n', bypass, 'BYPASS'),
                                                ('coincident with CLK', 'ICG_X2_HVT', '  PIN CLK\n', extra, 'EXTRA')):
            edited = lambda cell, master=master, first=first, text=text: (
                REAL.lef(cell).replace(first, text + first, 1) if cell == master else REAL.lef(cell))
            self.assertNotEqual(edited(master), REAL.lef(master), label)
            with self.subTest(label), mock.patch.object(icg, 'lef', edited):
                pins, error = card._lef_pins(icg.lef(master), master)
                self.assertEqual((pin in pins, pins[pin][2] if pin in pins else None, error),
                                 (True, 'INOUT' if pin == 'BYPASS' else 'INPUT', None))
                self.check_lef_diagnostic(master, pin)
                self.assertTrue(any(pin in p for p in card.artifact_problems()))
        # a header or tail the parser does not understand never hides a pin
        hidden = lambda cell: REAL.lef(cell).replace('  SITE zpdk45_core ;\n', '  SITE zpdk45_core\n' + bypass.replace(
            'inout ;', 'inout ;\n    pin X ;'), 1) if cell == 'ANTENNA_X1' else REAL.lef(cell)
        with mock.patch.object(icg, 'lef', hidden):
            self.assertTrue(card._lef_pins(icg.lef('ANTENNA_X1'), 'ANTENNA_X1')[1])
            self.assertTrue(card.artifact_problems())
        again = lambda cell: REAL.lef(cell) + REAL.lef(cell) if cell == 'ICG_X1' else REAL.lef(cell)
        with mock.patch.object(icg, 'lef', again):
            self.assertTrue(card._lef_pins(icg.lef('ICG_X1'), 'ICG_X1')[1])

    def test_lef_pin_direction_is_kept_and_checked(self):
        self.assertEqual({p: v[2] for p, v in card._lef_pins(REAL.lef('ICG_X2_HVT'), 'ICG_X2_HVT')[0].items()},
                         {'CLK': 'INPUT', 'EN': 'INPUT', 'TE': 'INPUT', 'GCLK': 'OUTPUT', 'VDD': 'INOUT', 'VSS': 'INOUT'})
        cases = (('output to input', 'DIRECTION INPUT ;'), ('unknown', 'DIRECTION FEEDTHRU ;'),
                 ('lowercase input', 'direction input ;'), ('missing', ''))
        edits = ((label, 'DIRECTION OUTPUT ;', new) for label, new in cases)
        self.reject_lef_edits('ICG_X2_HVT', edits, changed=True, diagnostic='GCLK')
        with self.replace_lef('USE SIGNAL ;', 'USE SIGNAL ;\n    DIRECTION INPUT ;', 1, master='ICG_X1'):
            self.assertTrue(card._lef_pins(icg.lef('ICG_X1'), 'ICG_X1')[1])

    @staticmethod
    def edit_lef(master, edit):
        real = icg.lef
        return lambda cell: edit(real(cell)) if master is None or cell == master else real(cell)

    def replace_lef(self, old, new, count=-1, *, master=None):
        return mock.patch.object(icg, 'lef', self.edit_lef(master, lambda text: text.replace(old, new, count)))

    def lef_fixture(self, master, edit):
        """(`_lef_problems`, `artifact_problems`) with only that master's LEF text edited."""
        changed = self.edit_lef(master, edit)
        self.assertNotEqual(changed(master), icg.lef(master))
        with mock.patch.object(icg, 'lef', changed):
            return self.lef_problems(master), card.artifact_problems()

    def test_lef_nul_byte_is_refused(self):
        # The pinned reader cuts the first name at the NUL, meets the reserved word and discards the file.
        for name in ('&ALIAS\0J', 'AB\0J', '\0'):
            with self.subTest(name):
                direct, whole = self.lef_fixture('ICG_X2_HVT', lambda t: foreign_lef(t, name))
                self.assertIn('ICG_X2_HVT: LEF has a NUL byte', direct)
                self.assertIn('ICG_X2_HVT: LEF has a NUL byte', whole)
        self.assertTrue(self.lef_fixture('ANTENNA_X1', lambda t: t.replace('ORIGIN 0 0 ;', 'ORIGIN 0 0 ; # \0'))[0])
        self.assertEqual(self.lef_fixture('ICG_X2_HVT', lambda t: foreign_lef(t, 'CELL')), ([], []))

    def lef_replacement(self, master, old, new, count=-1):
        return self.lef_fixture(master, lambda text: text.replace(old, new, count))

    def test_lef_width_is_the_masters_own_not_the_files(self):
        # 1073741.87 um is a whole number of sites but 2147483740 database units: both pinned readers wrap it, and
        # the rails land left of the origin. 5.32 um and one site less are in range but are not this master.
        for width in ('1073741.87', '5.32', '2.47', '2.66025', '2.6600000001', '1e300'):
            with self.subTest(width):
                direct, whole = self.lef_replacement('ICG_X2_HVT', '2.66', width)
                for found in (direct, whole):
                    self.assertTrue(any('ICG_X2_HVT: LEF size' in p for p in found), found)
                    self.assertTrue(any('VSS rail' in p for p in found), found)
        self.assertEqual(self.lef_replacement('ICG_X2_HVT', '2.66', '266e-2'), ([], []))
        for master in ('ICG_X1', 'ICG_X2', 'ANTENNA_X1'):
            self.assertEqual(self.lef_problems(master) + self.lef_problems(master + '_HVT'), [])

    def test_lef_antenna_diff_area_is_exact_and_only_on_the_diode_pin(self):
        line = '    ANTENNADIFFAREA 0.215 ;\n'
        for label, new in (('missing', ''), ('huge', line.replace('0.215', '1e308')),
                           ('tiny', line.replace('0.215', '1e-300'))):
            with self.subTest(label):
                direct, whole = self.lef_replacement('ANTENNA_X1', line, new)
                self.assertTrue(any('ANTENNADIFFAREA' in p for p in direct) and whole, direct)
        stray = self.lef_replacement('ICG_X1', '    PORT', line + '    PORT', 1)
        self.assertTrue(any('ANTENNADIFFAREA' in p for p in stray[0]), stray)
        same = self.lef_replacement('ANTENNA_X1', line, line.replace('0.215', '215e-3'))
        self.assertEqual(same, ([], []))

    def test_antenna_diff_area_must_equal_the_cdl_junctions_on_pin_a(self):
        want = 'ANTENNA_X1: LEF ANTENNADIFFAREA 0.215 um2 differs from the CDL junction area on pin A 0.1075 um2'
        # Half-width diode: the netlist junctions halve, the stated LEF area does not.
        found = self.edited_artifact('ANTENNA_W_NM', 500)
        self.assertEqual(found, [want, want.replace('ANTENNA_X1', 'ANTENNA_X1_HVT')])
        real = icg.antenna_cdl
        for label, old, new in (('one diffusion off A', 'MD A VSS A ', 'MD A VSS VSS '), ('two copies', 'M=1', 'M=2'),
                                ('no drain area', 'AD=', 'XD='), ('area behind a comment', 'AD=', 'AD=5e-14 ; AD=')):
            with self.subTest(label), mock.patch.object(icg, 'antenna_cdl', lambda f='svt': real(f).replace(old, new)):
                self.assertTrue(any(p.startswith('ANTENNA_X1: ') and 'on pin A' in p for p in card.artifact_problems()))
        same = lambda f='svt': real(f).replace('MD A VSS A ', 'md a VSS a ').replace('AD=1.075e-13', 'ad=107.5e-15')
        self.assertEqual(card._antenna_area_problems('ANTENNA_X1', same(), {'A': '215e-3'}), [])

    def test_cdl_device_hidden_from_the_simulator_is_refused(self):
        # ngspice reads each of these as part of the comment; Python's splitlines() starts a transistor there.
        real = icg.antenna_cdl
        for mark in ('\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\r', '\x85', '\u2028', '\0'):
            hidden = lambda flavor='svt', mark=mark: real(flavor).replace('\nMD ', f'\n* x{mark}MD ')
            with self.subTest(repr(mark)), mock.patch.object(icg, 'antenna_cdl', hidden):
                found = card.artifact_problems()
                self.assertTrue(any(p.startswith('ANTENNA_X1: CDL has a character') for p in found), found)
        with mock.patch.object(icg, 'antenna_cdl', lambda flavor='svt': real(flavor).replace('\n', '\r\n')):
            self.assertEqual(card.artifact_problems(), [])

    def test_rule_distance_that_would_empty_a_marker_check_is_refused(self):
        real = hc._hvt_json
        # 2**31 and 2**32 database units wrap in klayout.db; 0.25 nm is half a unit and int() makes it zero.
        for value in (2 ** 31, 2 ** 29, 10 ** 12, 0.25, 10.25, 0, -10, '10', True):
            def edited(root, value=value):
                data = real(root)
                next(r for r in data['rules'] if r['id'] == 'PRJ.VTH.3')['value'] = value
                return data
            with self.subTest(value), mock.patch.object(hc, '_hvt_json', edited):
                self.assertRaisesRegex(ValueError, 'PRJ.VTH.3', hc.build_entry, 'INV_X1')

    def test_stage_a_registration_invariant(self):
        import checks.run_all as run_all
        self.assertEqual(run_all.unregistered(), [])


class CardTests(unittest.TestCase):
    @functools.cached_property
    def ngspice(self):
        return pinned_ngspice()

    @contextlib.contextmanager
    def scratch(self):
        with tempfile.TemporaryDirectory() as scratch, mock.patch.object(tempfile, 'tempdir', scratch):
            yield scratch

    def run_in_clean_scratch(self, scratch, names, **options):
        receipt = validate_receipt(card.run(names, **options))
        self.assertEqual(list(Path(scratch).iterdir()), [])
        return receipt

    def cached_catalog(self):
        return mock.patch.object(hc, 'build_catalog', side_effect=lambda names, jobs: catalog_of(tuple(names)))

    def validated_run(self, ngspice, names=SAMPLE, **options):
        return validate_receipt(card.run(names, ngspice=ngspice, **options))

    def sampled_receipt(self, *fixtures, simulate=True):
        with contextlib.ExitStack() as stack:
            stack.enter_context(self.cached_catalog())
            for fixture in fixtures:
                stack.enter_context(fixture)
            if not simulate:
                stack.enter_context(mock.patch.object(card, '_simulate', return_value=None))
            return self.validated_run(self.ngspice)

    def assert_failed_with(self, receipt, diagnostic):
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertIn(diagnostic, receipt['summary'])

    def buffer_receipt(self, scratch, ngspice):
        return self.run_in_clean_scratch(scratch, (*card.SIM_CELLS, 'BUF_X1'), jobs=2, ngspice=ngspice)

    def test_zero_cells_or_missing_ngspice_is_unsupported(self):
        receipts = (card.run((), ngspice='/nonexistent/ngspice'), card.run(('INV_X1',), ngspice='/nonexistent/ngspice'))
        for receipt in receipts:
            self.assertEqual(validate_receipt(receipt)['verdict'], 'UNSUPPORTED')
        with mock.patch.object(card, 'run', return_value=receipts[0]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(card.main([]), 2)

    def test_utility_only_empty_or_unmeasured_selection_is_not_a_pass(self):
        for names in (('FILL_X1',), ('TAPCELL_X1',), ('TAPCELL_X1', 'FILL_X2')):
            with self.subTest(names):
                receipt = validate_receipt(card.run(names, ngspice=self.ngspice))
                self.assertEqual(receipt['verdict'], 'UNSUPPORTED')
                self.assertEqual(receipt['metrics']['retained_waveform_bytes'], 0)
        self.assertEqual(card.run(('INV_X1',), ngspice=self.ngspice, sim_cells=())['verdict'], 'UNSUPPORTED')
        for argv in (['--cells', ''], ['--cells', 'FILL_X1']):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(card.main(argv), 2)

    def test_simulator_timeout_gives_a_receipt_and_leaves_no_scratch(self):
        boom = icg.subprocess.TimeoutExpired('ngspice', 600)
        real = icg.subprocess.run
        # Only the 600 s simulator runs time out; the version probe still works.
        flaky = lambda cmd, **kw: real(cmd, **kw) if '--version' in cmd else (_ for _ in ()).throw(boom)
        with self.scratch() as scratch, mock.patch.object(icg.subprocess, 'run', side_effect=flaky):
            receipt = self.run_in_clean_scratch(scratch, ('INV_X1',), ngspice=self.ngspice)
        self.assertEqual((receipt['verdict'], receipt['metrics']['retained_waveform_bytes']), ('INCONCLUSIVE', 0))
        self.assertIn('timed out', receipt['summary'])
        with mock.patch.object(icg.subprocess, 'run', side_effect=boom):
            self.assertRaisesRegex(ValueError, 'timed out', icg.run_ngspice, 'x', '/bin/true')

    def test_dead_catalog_child_is_inconclusive_and_leaves_no_scratch(self):
        with self.scratch() as scratch, \
                mock.patch.object(hc, 'build_catalog', side_effect=concurrent.futures.BrokenExecutor('a child process died')):
            receipt = self.run_in_clean_scratch(scratch, ('INV_X1',), ngspice=self.ngspice)
        self.assertEqual((receipt['verdict'], receipt['metrics']['retained_waveform_bytes']), ('INCONCLUSIVE', 0))

    @contextlib.contextmanager
    def catalog_without_simulation(self, entries):
        with (mock.patch.object(hc, 'build_catalog', return_value=entries),
              mock.patch.object(card, '_simulate', lambda *a, **k: None)):
            yield

    def test_incomplete_catalog_is_never_a_pass(self):
        only = {'INV_X1': catalog_of(SAMPLE)['INV_X1']}
        with self.catalog_without_simulation(only):
            receipt = validate_receipt(card.run(FINAL_CELLS, ngspice=self.ngspice))
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertIn('catalog audited', receipt['summary'])
        self.assertEqual((receipt['metrics']['cells_audited'], receipt['metrics']['cells_missing']), (1, 52))
        extra = dict(only, NAND2_X1=catalog_of(SAMPLE)['NAND2_X1'])
        with self.catalog_without_simulation(extra):
            self.assertEqual(card.run(('INV_X1',), ngspice=self.ngspice)['verdict'], 'FAIL')

    def test_card_fails_a_duplicate_device_name_outside_the_timing_sample(self):
        ngspice, real = pinned_ngspice(), euler_v2.cdl_text
        self.assertNotIn('BUF_X1', card.SIM_CELLS)
        for second in ('MB0N', 'mb0n'):
            def twice(name, *args, second=second):
                text = real(name, *args)
                return text.replace('\nMB0P ', f'\n{second} ') if name == 'BUF_X1' else text
            # Two jobs, so the finding also has to come back from a child process.
            with self.subTest(second), mock.patch.object(euler_v2, 'cdl_text', twice), \
                    self.scratch() as scratch:
                receipt = self.buffer_receipt(scratch, ngspice)
            self.assertEqual((receipt['verdict'], receipt['metrics']['retained_waveform_bytes']), ('FAIL', 0))
            self.assertIn('BUF_X1: duplicate MOS instance name(s) mb0n', receipt['summary'])

    def test_card_fails_the_half_width_antenna_diode(self):
        receipt = self.sampled_receipt(mock.patch.object(icg, 'ANTENNA_W_NM', 500))
        self.assert_failed_with(
            receipt, 'LEF ANTENNADIFFAREA 0.215 um2 differs from the CDL junction area on pin A 0.1075 um2')
        # The half-width diode still clamps and the controls still fail: only the area comparison rejects it.
        self.assertNotIn('ANTENNA_X1 leakage', receipt['summary'])
        self.assertTrue(all(c['passed'] for c in receipt['negative_controls']))
        self.assertEqual(len(receipt['negative_controls']), 4)

    def test_cdl_reader_takes_only_the_emitted_form(self):
        text = icg.antenna_cdl()
        for label, same in (('as emitted', text), ('CRLF', text.replace('\n', '\r\n')),
                            ('indent, tab and case', text.replace('\nMD A ', '\n \tmd\tA ').replace('AS=', 'as=')),
                            ('parameter order', text.replace('NF=1 M=1', 'M=1 NF=1'))):
            with self.subTest(label):
                ports, devices = hc.read_cdl('X', 'ANTENNA_X1', same)
                self.assertEqual((ports, len(devices), devices[0][1]['AS']), (['A', 'VDD', 'VSS'], 1, '1.075e-13'))
        # Each is read by ngspice otherwise than by a split on blanks, or is no complete subcircuit.
        for label, old, bad in (
            ('comma on the name', 'MD ', 'MD, '), ('comma on a node', 'MD A ', 'MD A, '),
            ('parenthesis', 'MD A ', 'MD (A) '), ('attached ;', 'PS=2.215e-06', 'PS=2.215e-06;'),
            ('; comment', 'M=1', 'M=1 ;NOTE=1'), ('$ comment', 'M=1', 'M=1 $ x'), ('// comment', 'M=1', 'M=1 //x'),
            ('continuation', ' NF=1', '\n+ NF=1'), ('control comment', '\n.ends', '\n*# quit\n.ends'),
            ('quoted value', 'W=1000n', "W='1000n'"), ('expression', 'W=1000n', 'W={1000n}'),
            ('overflow', 'L=50n', 'L=1e999n'), ('no copies', 'M=1', 'M=0'), ('two copies', 'M=1', 'M=2'),
            ('negative area', 'AS=', 'AS=-'), ('missing parameter', 'PD=2.215e-06 ', ''),
            ('repeated parameter', 'PD=', 'AD='), ('repeated pin', 'A VDD VSS', 'A VDD a'),
            ('no .ends', '.ends ANTENNA_X1', ''), ('bare .ends', '.ends ANTENNA_X1', '.ends'),
            ('device outside', '.ends ANTENNA_X1\n', '.ends ANTENNA_X1\nMQ A A A A m W=1n\n')):
            with self.subTest(label):
                self.assertIn(old, text)
                self.assertRaisesRegex(ValueError, '^X: ', hc.read_cdl, 'X', 'ANTENNA_X1', text.replace(old, bad, 1))

    def test_card_fails_a_netlist_the_pinned_ngspice_cannot_load(self):
        ngspice, real = pinned_ngspice(), euler_v2.cdl_text
        self.assertNotIn('BUF_X1', card.SIM_CELLS)
        # The last one has the emitted form: only the simulator knows that no model bin is that wide.
        for want, edit in (
                ('BUF_X1: CDL statement differs', lambda t: t.replace('\nMB0P ', '\nMB0N, ')),
                ('BUF_X1: CDL has no complete .subckt', lambda t: t.replace('.ends BUF_X1', '')),
                ('BUF_X1_HVT: pinned ngspice refuses', lambda t: re.sub(r'W=\d+n', 'W=10000000n', t, count=1))):
            def broken(name, *args, edit=edit):
                return edit(real(name, *args)) if name == 'BUF_X1' else real(name, *args)
            with self.subTest(want), mock.patch.object(euler_v2, 'cdl_text', broken), \
                    self.scratch() as scratch:
                svt = broken('BUF_X1', *(lambda p: (p.columns, p.centers))(euler_v2.place('BUF_X1')))
                deck = '\n'.join(['load', f'.lib "{icg.MODEL}" tt', svt, 'VDD VDD 0 1', 'X1 0 Y VDD 0 BUF_X1',
                                  '.control', 'op', 'quit', '.endc', '.end', ''])
                with self.assertRaises(icg.Refused):  # the fixture really is unloadable
                    icg.run_ngspice(deck, ngspice, cwd=scratch)
                receipt = self.buffer_receipt(scratch, ngspice)
                self.assertEqual((receipt['verdict'], receipt['metrics']['retained_waveform_bytes']), ('FAIL', 0))
                self.assertIn(want, receipt['summary'])

    def card_with_buffer(self, old, new, line='MB1N'):
        """The card over the sample cells and BUF_X1, which no bench simulates, with one BUF_X1 netlist line edited."""
        ngspice, real = pinned_ngspice(), euler_v2.cdl_text
        self.assertNotIn('BUF_X1', card.SIM_CELLS)

        def edited(name, *args):
            lines = real(name, *args).split('\n')
            if name == 'BUF_X1':
                at = next(k for k, text in enumerate(lines) if text.startswith(line + ' '))
                self.assertIn(old, lines[at])
                lines[at] = lines[at].replace(old, new, 1)
            return '\n'.join(lines)

        # Two jobs, so the finding also has to come back from a child process.
        with mock.patch.object(euler_v2, 'cdl_text', edited), self.scratch() as scratch:
            receipt = self.buffer_receipt(scratch, ngspice)
        self.assertEqual(receipt['metrics']['retained_waveform_bytes'], 0)
        return receipt

    def test_card_fails_a_parallel_copy_that_has_no_drawn_gate(self):
        receipt = self.card_with_buffer(' M=1', ' M=2')
        diagnostic = ('BUF_X1: MB1N NF=1 M=2 differs from the drawn Euler chains' if hc.kit_version() >= (6, 0)
                      else 'BUF_X1: MB1N M=2 is not 1')
        self.assert_failed_with(receipt, diagnostic)

    def test_card_fails_a_netlist_that_differs_from_the_drawn_cell(self):
        # ngspice loads each of these and the gate count stays right: only the comparison with the layout sees it.
        for label, old, new in (('width', 'W=200n', 'W=300n'), ('length', 'L=50n', 'L=60n'),
                                ('junction area', 'AD=0.0000000000000215', 'AD=0.000000000000043'),
                                ('gate net', ' AB ', ' A '), ('model', 'nfet_core', 'pfet_core')):
            with self.subTest(label):
                receipt = self.card_with_buffer(old, new)
                self.assertEqual(receipt['verdict'], 'FAIL')
                self.assertEqual(receipt['summary'], 'BUF_X1: netlist differs from the placed layout at MB1N')
                self.assertTrue(all(c['passed'] for c in receipt['negative_controls']))
                self.assertEqual(len(receipt['negative_controls']), 4)
        receipt = self.card_with_buffer('A Y VDD', 'Y A VDD', line='.subckt')
        self.assertEqual((receipt['verdict'], receipt['summary']),
                         ('FAIL', 'BUF_X1: netlist pin order differs from the cell'))

    def catalog_findings(self, entry):
        fails = []
        card._catalog_metrics({'BUF_X1': entry}, ('BUF_X1',), {}, fails)
        return fails

    def test_drawn_cell_that_differs_from_the_placement_is_reported(self):
        placed = euler_v2.place('BUF_X1')
        layer = hc.hvt_rectangles(placed.cell, hc.hvt_rules())[2]['active']
        strip = next(r for r in placed.cell.rectangles if (r.layer, r.datatype) == layer)
        short = replace(placed, cell=replace(placed.cell, rectangles=tuple(
            replace(r, y2=r.y2 - 10) if r == strip else r for r in placed.cell.rectangles)))
        with mock.patch.object(euler_v2, 'place', return_value=short):
            entry = hc.build_entry('BUF_X1')
        self.assertEqual(sum(entry['violations'].values()), 0)  # every gate is still there and marked
        fails = self.catalog_findings(entry)
        self.assertTrue(any(f.startswith('BUF_X1: drawn layout audit failed') for f in fails), fails)
        unaudited = {k: v for k, v in hc.build_entry('BUF_X1').items() if k != 'layout_problems'}
        fails = self.catalog_findings(unaudited)
        self.assertTrue(any('lacks the netlist and layout audit' in f for f in fails), fails)

    def test_clock_gate_fingers_must_fill_the_lef_macro(self):
        real = icg.icg_cdl
        def folded(cell, flavor='svt'):
            return real(cell, flavor).replace('NF=1 M=1', 'NF=2 M=1', 1) if cell == 'ICG_X2' else real(cell, flavor)

        sites = icg.columns('ICG_X2')
        with mock.patch.object(icg, 'icg_cdl', folded):
            found = card.artifact_problems()
        self.assertEqual(found, [f'{name}: CDL puts {sites} gate fingers in a row, the LEF macro has {sites} sites'
                                 for name in ('ICG_X2', 'ICG_X2_HVT')])
        with mock.patch.object(icg, 'icg_cdl', lambda c, f='svt': real(c, f).replace('NF=1 M=1', 'NF=1 M=2', 1)):
            found = card.artifact_problems()
        for name in ('ICG_X1', 'ICG_X2'):
            self.assertTrue(any(p.startswith(f'{name}: ') and 'M=2 is not 1' in p for p in found), found)
        self.assertIn('ICG_X2_HVT: the gate fingers cannot be counted from the CDL', found)

    def test_a_finding_reported_twice_still_gives_a_receipt(self):
        receipt = validate_receipt(card._receipt('FAIL', 'x', {}, [], ['same', 'other', 'same']))
        self.assertEqual(receipt['levers'], ['same', 'other'])

    def test_card_loads_the_diode_no_bench_simulates_and_the_unselected_samples(self):
        real_a, real_t = icg.antenna_cdl, euler_v2.cdl_text
        wide = lambda flavor='svt': real_a(flavor).replace('W=1000n', 'W=10000000n')
        receipt = self.sampled_receipt(mock.patch.object(icg, 'antenna_cdl', wide))
        self.assert_failed_with(receipt, 'ANTENNA_X1_HVT: pinned ngspice refuses')
        # INV_X1 is simulated for the comparison although it is not in the selection, so no catalog audit read it.
        open_block = lambda name, *a: real_t(name, *a).replace('.subckt', '*') if name == 'INV_X1' else real_t(name, *a)
        with mock.patch.object(euler_v2, 'cdl_text', open_block):
            receipt = validate_receipt(card.run(('BUF_X1',), jobs=1, ngspice=self.ngspice))
        self.assert_failed_with(receipt, 'INV_X1: CDL statement differs')

    def test_card_fails_the_antenna_area_hidden_behind_a_comment(self):
        real = icg.antenna_cdl
        moved = lambda t: t.replace('AS=1.075e-13 ', '').replace('M=1', 'M=1 ;NOTE=1 AS=1.075e-13')
        attached = lambda t: t.replace('AD=1.075e-13 PS=2.215e-06', 'PS=2.215e-06; AD=1.075e-13')
        for edit in (moved, attached):
            changed = lambda flavor='svt', edit=edit: edit(real(flavor))
            self.assertNotEqual(changed(), real())
            with self.subTest(changed()):
                receipt = self.sampled_receipt(mock.patch.object(icg, 'antenna_cdl', changed))
            self.assertEqual(receipt['verdict'], 'FAIL')
            for name in ('ANTENNA_X1', 'ANTENNA_X1_HVT'):
                self.assertIn(f'{name}: the junction areas on pin A cannot be read from the CDL', receipt['levers'])

    def test_a_found_defect_survives_a_later_failure_and_a_killed_simulator_is_no_defect(self):
        timeout = mock.patch.object(card, '_simulate', side_effect=ValueError('ngspice timed out after 600 s'))
        receipt = self.sampled_receipt(mock.patch.object(icg, 'ANTENNA_W_NM', 500), timeout)
        self.assert_failed_with(receipt, 'LEF ANTENNADIFFAREA')
        for code, refused in ((-9, False), (1, True)):
            done = subprocess.CompletedProcess([], code, '', '')
            with self.subTest(code), mock.patch.object(icg.subprocess, 'run', return_value=done), \
                    self.assertRaisesRegex(ValueError, f'exit code {code}') as caught:
                icg.run_ngspice('x', self.ngspice)
            self.assertEqual(isinstance(caught.exception, icg.Refused), refused)

    def test_sampled_card_fails_the_unreadable_and_the_overflowing_abstract(self):
        for want, modify in (('LEF has a NUL byte', lambda t: foreign_lef(t, '&ALIAS\0J')),
                             ('LEF size', lambda t: t.replace('2.66', '1073741.87'))):
            changed = lambda cell: modify(REAL.lef(cell)) if cell == 'ICG_X2_HVT' else REAL.lef(cell)
            with self.subTest(want):
                receipt = self.sampled_receipt(mock.patch.object(icg, 'lef', changed), simulate=False)
                self.assert_failed_with(receipt, f'ICG_X2_HVT: {want}')

    def test_sampled_run_is_inconclusive_not_pass(self):
        # card.run runs for real: its own scratch directory, the validated simulator executable and every simulator
        # call. Only the sample catalog build (no cwd, no executable) is served from the shared result.
        with self.cached_catalog():
            receipt = card.run(SAMPLE, jobs=job_budget(), ngspice=self.ngspice)
        validate_receipt(receipt)
        self.assertEqual(receipt['verdict'], 'INCONCLUSIVE')
        self.assertIn('Partial coverage', receipt['summary'])
        self.assertEqual((receipt['metrics']['retained_waveform_bytes'], receipt['metrics']['vth_violations']), (0, 0))
        controls = {c['control_id']: c for c in receipt['negative_controls']}
        self.assertEqual(set(controls), {'svt_model_in_hvt_cell', 'unlatched_icg_glitch',
                                         'reversed_antenna_diode', 'thin_vth_marker'})
        self.assertTrue(all(c['passed'] and c['observed'] == 'FAIL' for c in controls.values()))

    def test_sampled_card_fails_cleanly_on_a_missing_cwd_or_executable(self):
        catalog = catalog_of(SAMPLE)
        with tempfile.TemporaryDirectory() as scratch:
            missing = str(Path(scratch) / 'missing-dir')
            for label, args in (('cwd', (self.ngspice, missing)), ('executable', ('/nonexistent/ngspice', scratch))):
                with self.subTest(label), self.assertRaises((OSError, ValueError)):
                    card._simulate(catalog, args[0], args[1], card.SIM_CELLS, {}, [], [])
            # through card.run: a nonexistent executable is refused up front, a vanished scratch directory is reported
            self.assertEqual(card.run(SAMPLE, ngspice='/nonexistent/ngspice')['verdict'], 'UNSUPPORTED')
            fake = Path(scratch) / 'gone'
            real_dir = tempfile.TemporaryDirectory
            vanished = lambda *a, dir=None, **k: real_dir(*a, dir=dir, **k) if dir else contextlib.nullcontext(str(fake))
            with mock.patch.object(tempfile, 'TemporaryDirectory', side_effect=vanished), \
                    mock.patch.object(hc, 'build_catalog', return_value=catalog):
                receipt = self.validated_run(self.ngspice)
        self.assertEqual(receipt['verdict'], 'INCONCLUSIVE')
        self.assertIn('could not be gathered', receipt['summary'])

    @unittest.skipIf(fast(), 'the full catalog takes about a minute')
    def test_full_card_passes(self):
        receipt = card.run(FINAL_CELLS, jobs=4, ngspice=pinned_ngspice())
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual((receipt['metrics']['cells_audited'], receipt['metrics']['cells_missing']), (53, 0))
        self.assertEqual((receipt['domain'], receipt['consumer_gate'], len(receipt)), ('digital', card.GATE, 12))

