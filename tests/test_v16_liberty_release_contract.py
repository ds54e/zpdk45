# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the release contract with synthetic observations from the kit interfaces."""

from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import sys
from time import perf_counter
import unittest

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from checks.io.v16_liberty_release_contract import (
    IoLibertyReleaseAnchors, IoLibertyReleaseBundle, IoLibertyReleaseVerdict, IoLibertyReportReceipt, verify,
)


RUN = 'recipient-run'
LOCK = sha256(b'pinned EDA tools').hexdigest()
OLD = '1.3'
NEW = '1.6'
UP = 'IO_UP'
BIDIR = 'IO_LOCAL_BIDIR'
METRICS = ('cell_rise', 'cell_fall', 'rise_transition', 'fall_transition')
CELLS = {
    UP: ('up', {'A': 'input', 'Y': 'output'}, [('A', 'Y', 'combinational', '')], {'Y': 'A'}),
    'IO_DOWN': ('down', {'A': 'input', 'Y': 'output'}, [('A', 'Y', 'combinational', '')], {'Y': 'A'}),
    'IO_LOCAL_IN': ('input', {'PAD': 'input', 'Y': 'output'}, [('PAD', 'Y', 'combinational', '')], {'Y': 'PAD'}),
    'IO_LOCAL_OUT': ('output', {'PAD': 'output', 'A': 'input'}, [('A', 'PAD', 'combinational', '')], {'PAD': 'A'}),
    BIDIR: (
        'bidir', {'PAD': 'inout', 'A': 'input', 'OE': 'input', 'Y': 'output'},
        [('PAD', 'Y', 'combinational', ''), ('A', 'PAD', 'combinational', 'OE'),
         ('OE', 'PAD', 'three_state_enable', 'OE'), ('OE', 'PAD', 'three_state_disable', '!OE')],
        {'PAD': 'A', 'Y': 'PAD'},
    ),
    'IO_PASSIVE': ('passive', {}, [], {}),
    'IO_PHYSICAL': ('physical', {}, [], {}),
}
LEGACY = 'libs.ref/zpdk45_io/lef/IO_IN.lef'
NEW_ROW = 'IO Liberty publication'
SUFFIX = {'xschem': 'sym', 'lef': 'lef', 'gds': 'gds', 'cdl': 'cdl', 'verilog': 'v'}
CORNERS = {
    'tt': dict(process=1, temperature_c=27, rails_v={'VDD': 1.8, 'VSS': 0, 'CVDD': 1.1, 'CVSS': 0.1}),
    'ss': dict(process=0.9, temperature_c=125, rails_v={'VDD': 1.62, 'VSS': 0, 'CVDD': 1.0, 'CVSS': 0.1}),
}
THRESHOLDS = {
    'input_rise': 50, 'input_fall': 50, 'output_rise': 50, 'output_fall': 50,
    'lower_rise': 20, 'lower_fall': 20, 'upper_rise': 80, 'upper_fall': 80,
}


def encoded(value):
    return json.dumps(value, separators=(',', ':')).encode('utf-8')


def digest(payload):
    return sha256(payload).hexdigest()


def entry(path):
    return [path, digest(path.encode('utf-8'))]


def vectors(role):
    if role == 'bidir':
        return [
            dict(inputs={'A': a, 'OE': '1', 'external': 'z'}, outputs={'PAD': a, 'Y': a})
            for a in ('0', '1')
        ] + [
            dict(inputs={'A': a, 'OE': '0', 'external': pad}, outputs={'PAD': pad, 'Y': pad})
            for a, pad in product(('0', '1'), ('z', '0', '1'))
        ]
    ports = ('PAD', 'Y') if role == 'input' else ('A', 'PAD') if role == 'output' else ('A', 'Y')
    return [dict(inputs={ports[0]: bit}, outputs={ports[1]: bit}) for bit in ('0', '1')]


def make_cell(name, role, signals):
    active = bool(signals)
    domains = {'io': dict(power='VDD', ground='VSS')} if active else {}
    rail = {'VSS': 'ground', 'VDD': 'power'} if name != 'IO_PHYSICAL' else {}
    pin_domains = dict.fromkeys(signals, 'io')
    if role in ('up', 'down'):
        domains['core'] = dict(power='CVDD', ground='CVSS')
        pin_domains['A' if role == 'up' else 'Y'] = 'core'
        rail.update(CVSS='ground', CVDD='power')
    pins = [*rail, *signals]
    if role == 'passive':
        pins.append('ANA')
    shapes = {pin: [['metal1', 20 * i, 0, 20 * i + 10, 12]] for i, pin in enumerate(pins)}
    lef = {pin: dict(direction=signals.get(pin, 'inout'), use=rail.get(pin, 'signal'), shapes=shapes[pin])
           for pin in pins}
    gds = dict(nets=[[pin] for pin in pins], shapes=shapes)
    instances = {'M1': dict(model='n_io', nets=[pins[-1], 'internal', 'VSS', 'VSS'])} if active else {}
    if role == 'passive':
        instances['XCLAMP'] = dict(model='dio_np', nets=['VSS', 'ANA'])
    names = SUFFIX if active else {key: value for key, value in SUFFIX.items() if key != 'verilog'}
    views = {kind: f'libs.ref/zpdk45_io_v16/{kind}/{name}.{suffix}' for kind, suffix in names.items()}
    plan = dict(role=role, pins=pins, domains=domains, pin_domains=pin_domains, views=views, lef=lef, gds=gds,
                cdl=instances, slew_ps=[10, 30] if active else [], load_ff=[100, 500] if active else [],
                held_out=[[15, 300]] if active else [])
    model = None
    if active:
        model = dict(pins=pins[:], directions=dict.fromkeys(rail, 'inout') | signals, vectors=vectors(role))
    cross_view = dict(xschem=pins[:], lef=dict(pins=pins[:], geometry=deepcopy(lef)),
                      gds=dict(pins=pins[:], **deepcopy(gds)),
                      cdl=dict(pins=pins[:], instances=deepcopy(instances)), verilog=model)
    return plan, cross_view


def library_cell(spec, directions, functions, pvt):
    pg = {pin: 'primary_' + data['use'] for pin, data in spec['lef'].items() if data['use'] in ('power', 'ground')}
    signals = {}
    for pin, direction in directions.items():
        domain = spec['domains'][spec['pin_domains'][pin]]
        power, ground = (pvt['rails_v'][domain[pol]] for pol in ('power', 'ground'))
        thresholds = {key: [percent, round(ground + (power - ground) * percent / 100, 6)]
                      for key, percent in THRESHOLDS.items()
                      if not (direction == 'input' and key.startswith('output_')
                              or direction == 'output' and key.startswith('input_'))}
        signals[pin] = dict(
            direction=direction, related_power_pin=domain['power'], related_ground_pin=domain['ground'],
            function=functions.get(pin, ''), three_state='!OE' if spec['role'] == 'bidir' and pin == 'PAD' else '',
            thresholds=thresholds,
        )
    return dict(pg_pins=pg, pins=signals, arcs=[])


def timing_observations(lib_cell, arcs, corner, name, extracted, sta):
    for index, (source, target, kind, condition) in enumerate(arcs):
        tables = {}
        for metric_index, metric in enumerate(METRICS):
            offset = (50 if corner == 'ss' else 0) + index * 4 + metric_index
            values = [100 + offset, 200 + offset, 300 + offset, 500 + offset]
            tables[metric] = dict(time_unit='ns', load_unit='pf', slew=[0.01, 0.03], load=[0.1, 0.5],
                                  values=[[value / 1000 for value in values[:2]],
                                          [value / 1000 for value in values[2:]]])
            key = [corner, name, source, target, kind, metric]
            for (x, y), value in zip(product((10, 30), (100, 500)), values, strict=True):
                extracted['grid'].append([*key, x, y, value])
            extracted['held_out'].append([*key, 15, 300, 212.5 + offset])
            sta['outside'].extend([*key, x, y, True] for x, y in ((5, 100), (60, 500), (10, 50), (30, 1000)))
        sense = 'negative_unate' if kind == 'three_state_disable' else 'positive_unate'
        lib_cell['arcs'].append(dict(source=source, target=target, type=kind, condition=condition,
                                     sense=sense, tables=tables))


class Evidence:
    """Build recipient reports and capture independent anchors for fixture observations."""

    def __init__(self):
        units = dict(time='ns', capacitance='pf', voltage='V', temperature='C')
        cells, views = {}, {}
        for name, (role, directions, _, _) in CELLS.items():
            cells[name], views[name] = make_cell(name, role, directions)
        liberty_files = {corner: f'libs.ref/zpdk45_io_v16/liberty/{corner}.lib' for corner in CORNERS}
        additional = ['libs.ref/zpdk45_io_v16/record.json']
        self.plan = dict(
            earlier_release=OLD, units=units, corners=deepcopy(CORNERS), cells=cells, liberty_files=liberty_files,
            thresholds_pct=deepcopy(THRESHOLDS), threshold_bound_v=0.005, sta_bound_ps=dict(absolute=1, relative=0),
            grid_bound_ps=dict(absolute=2, relative=0), interpolation_bound_ps=dict(absolute=3, relative=0),
            additional_views=additional, new_rows=[NEW_ROW], legacy_views=[entry(LEGACY)],
        )
        extracted = dict(grid=[], held_out=[])
        sta = dict(outside=[], bidir={})
        liberty = {}
        for corner, pvt in CORNERS.items():
            lib_cells = {}
            for name, (_, directions, arcs, functions) in CELLS.items():
                lib_cell = library_cell(cells[name], directions, functions, pvt)
                timing_observations(lib_cell, arcs, corner, name, extracted, sta)
                lib_cells[name] = lib_cell
            liberty[corner] = dict(pvt=deepcopy(pvt), units=deepcopy(units), cells=lib_cells)
            sta['bidir'][corner] = {BIDIR: vectors('bidir')}
        sta.update(deepcopy(extracted))
        current_views = [entry(path) for path in sorted(
            set(liberty_files.values()) | set(additional) | {path for spec in cells.values()
                                                             for path in spec['views'].values()})]
        self.new_view = liberty_files['tt']
        earlier = [entry(LEGACY), entry('libs.ref/zpdk45_io/cdl/IO_IN.cdl')]
        selection = {NEW: dict(views=current_views + deepcopy(earlier), rows=[NEW_ROW, 'IO pads']),
                     OLD: dict(views=earlier, rows=['IO pads'])}
        self.data = dict(liberty=liberty, extracted=extracted, sta=sta, cross_view=views, release_selection=selection)
        self.observe_installations()

    def observe_installations(self):
        self.installed = {version: deepcopy(report['views'])
                          for version, report in self.data['release_selection'].items()}

    def document(self, name, plan, installed):
        return dict(kind=name, run_id=RUN, tool_lock_sha256=LOCK,
                    plan_sha256=digest(plan), kit_sha256=digest(installed), data=self.data[name])

    def bundle(self):
        plan, installed = encoded(self.plan), encoded(self.installed)
        reports = {}
        for name in self.data:
            payload = encoded(self.document(name, plan, installed))
            reports[name] = IoLibertyReportReceipt(payload, digest(payload), LOCK, 0)
        anchors = IoLibertyReleaseAnchors(RUN, LOCK, plan, installed, {k: r.sha256 for k, r in reports.items()})
        return IoLibertyReleaseBundle(anchors, reports)


def set_at(root, path, value):
    parent = root
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value


def remove_at(root, path):
    parent = root
    for key in path[:-1]:
        parent = parent[key]
    del parent[path[-1]]


def report_bytes(bundle, name, payload, *, anchor=True):
    receipt = replace(bundle.reports[name], payload=payload, sha256=digest(payload))
    anchors = bundle.anchors
    if anchor:
        anchors = replace(anchors, report_sha256=anchors.report_sha256 | {name: receipt.sha256})
    return replace(bundle, anchors=anchors, reports=bundle.reports | {name: receipt})


def edit_document(bundle, name, edit):
    doc = json.loads(bundle.reports[name].payload)
    edit(doc)
    return report_bytes(bundle, name, encoded(doc))


def receipt_field(bundle, name='sta', **change):
    return replace(bundle, reports=bundle.reports | {name: replace(bundle.reports[name], **change)})


UP_CELL = ('liberty', 'tt', 'cells', UP)
UP_Y = (*UP_CELL, 'pins', 'Y')
UP_TABLE = (*UP_CELL, 'arcs', 0, 'tables', 'cell_rise')
BIDIR_CELL = ('liberty', 'tt', 'cells', BIDIR)
BIDIR_VIEW = ('cross_view', BIDIR)
CROSS = ('cross_view', UP)


def damage_supply(evidence):
    set_at(evidence.data, (*UP_Y, 'related_power_pin'), 'CVDD')


class IoLibertyReleaseContractTests(unittest.TestCase):
    def verdict(self, bundle, status, diagnostic):
        verdict = verify(bundle)
        self.assertIs(type(verdict), IoLibertyReleaseVerdict)
        self.assertIs(type(verdict.status), int)
        self.assertEqual(verdict.status, status, verdict.diagnostic)
        self.assertIn(diagnostic, verdict.diagnostic)

    def test_pass_and_clean_restoration(self):
        evidence = Evidence()
        self.verdict(evidence.bundle(), 0, 'IO Liberty release contract passed')
        damage_supply(evidence)
        self.verdict(evidence.bundle(), 1, f'tt {UP} Y: related power pin differs')
        set_at(evidence.data, (*UP_Y, 'related_power_pin'), 'VDD')
        self.verdict(evidence.bundle(), 0, 'IO Liberty release contract passed')

    def test_liberty_semantic_controls(self):
        changes = (
            (('liberty', 'tt', 'pvt', 'rails_v', 'VDD'), 1.7, 'tt: Liberty PVT values differ'),
            (('liberty', 'tt', 'units', 'time'), 'ps', 'tt: Liberty declared units differ'),
            ((*UP_CELL, 'pg_pins', 'VDD'), 'primary_ground', f'tt {UP}: power/ground pin roles differ'),
            ((*UP_Y, 'direction'), 'input', f'tt {UP} Y: Liberty pin direction differs'),
            ((*UP_Y, 'related_power_pin'), 'CVDD', f'tt {UP} Y: related power pin differs'),
            ((*UP_Y, 'related_ground_pin'), 'CVSS', f'tt {UP} Y: related ground pin differs'),
            ((*UP_Y, 'thresholds', 'output_rise'), [50, 0.55], 'output_rise threshold differs from local rail swing'),
            ((*UP_Y, 'thresholds', 'lower_fall'), [21, 0.36], 'lower_fall threshold differs from local rail swing'),
            ((*BIDIR_CELL, 'pins', 'PAD', 'three_state'), 'OE',
             'PAD: Liberty function or three-state expression differs'),
            ((*UP_CELL, 'arcs', 0, 'sense'), 'negative_unate', f'tt {UP}: Liberty arc timing sense differs'),
            ((*BIDIR_CELL, 'arcs', 3, 'sense'), 'positive_unate', f'tt {BIDIR}: Liberty arc timing sense differs'),
            ((*UP_TABLE, 'time_unit'), 'ps', 'cell_rise: timing table units differ'),
            ((*UP_TABLE, 'load_unit'), 'ff', 'cell_rise: timing table units differ'),
            ((*UP_TABLE, 'slew', 1), 0.029, 'cell_rise: timing table slew/load axes differ'),
            ((*UP_TABLE, 'load', 1), 0.499, 'cell_rise: timing table slew/load axes differ'),
            ((*UP_TABLE, 'values', 0), [0.1], 'cell_rise: timing table dimensions differ'),
            ((*UP_CELL, 'arcs', 0, 'tables', 'rise_transition', 'values', 0, 0), -0.1, 'negative transition time'),
            ((*BIDIR_CELL, 'arcs', 1, 'condition'), '', 'combinational: Liberty arc condition differs'),
            (('sta', 'bidir', 'ss', BIDIR, 2, 'outputs', 'PAD'), '1', 'STA BIDIR drive/release readback differs'),
        )
        for path, value, message in changes:
            with self.subTest(path=path):
                evidence = Evidence()
                set_at(evidence.data, path, value)
                self.verdict(evidence.bundle(), 1, message)

    def test_liberty_inventory_controls(self):
        removals = (
            (('liberty', 'ss'), 'Liberty PVT corner inventory differs'),
            (UP_CELL, 'tt: Liberty cell inventory differs'),
            ((*UP_CELL, 'pins', 'A'), 'Liberty signal pin inventory differs'),
            ((*UP_Y, 'thresholds', 'output_fall'), 'incomplete pin threshold inventory'),
            ((*UP_CELL, 'arcs', 0), 'Liberty arc inventory differs'),
            ((*UP_CELL, 'arcs', 0, 'tables', 'cell_fall'), 'rise/fall delay and transition tables are incomplete'),
            (('sta', 'bidir', 'ss'), 'STA BIDIR readback corner inventory differs'),
        )
        for path, message in removals:
            with self.subTest(path=path):
                evidence = Evidence()
                remove_at(evidence.data, path)
                self.verdict(evidence.bundle(), 1, message)
        evidence = Evidence()
        cells = evidence.data['sta']['bidir']['ss']
        cells['IO_UNEXPECTED'] = cells.pop(BIDIR)
        self.verdict(evidence.bundle(), 1, 'STA BIDIR readback cell inventory differs')

    def test_enable_disable_exchange_and_unexpected_arcs(self):
        evidence = Evidence()
        arcs = evidence.data['liberty']['tt']['cells'][BIDIR]['arcs']
        arcs[2]['condition'], arcs[3]['condition'] = arcs[3]['condition'], arcs[2]['condition']
        self.verdict(evidence.bundle(), 1, 'three_state_enable: Liberty arc condition differs')
        for name in ('IO_PASSIVE', 'IO_PHYSICAL'):
            with self.subTest(cell=name):
                evidence = Evidence()
                cells = evidence.data['liberty']['tt']['cells']
                cells[name]['arcs'].append(deepcopy(cells[UP]['arcs'][0]))
                self.verdict(evidence.bundle(), 1, f'{name}: passive or physical cell carries timing arcs')

    def test_untimed_liberty_pin_controls(self):
        for name in ('IO_PASSIVE', 'IO_PHYSICAL'):
            with self.subTest(cell=name):
                evidence = Evidence()
                cells = evidence.data['liberty']['tt']['cells']
                cells[name]['pins']['ANA'] = dict(cells[UP]['pins']['Y'], function='1')
                self.verdict(evidence.bundle(), 1, f'{name}: Liberty signal pin inventory differs')
        for name in ('IO_PASSIVE', 'IO_PHYSICAL'):
            with self.subTest(cell=name):
                evidence = Evidence()
                evidence.data['liberty']['tt']['cells'][name]['pg_pins'] = {'VDD': 'primary_power'}
                self.verdict(evidence.bundle(), 1, f'{name}: power/ground pin roles differ')

    def test_missing_measurements_and_refusal(self):
        for axis, column, value in (('slew', 6, 30), ('load', 7, 500)):
            with self.subTest(axis=axis):
                evidence = Evidence()
                grid = evidence.data['extracted']['grid']
                grid[:] = [row for row in grid if row[column] != value]
                self.verdict(evidence.bundle(), 1, 'grid: missing extracted point')
        for i, axis in enumerate(('low slew', 'high slew', 'low load', 'high load')):
            with self.subTest(axis=axis):
                evidence = Evidence()
                evidence.data['sta']['outside'][i][-1] = False
                self.verdict(evidence.bundle(), 1, 'out-of-grid load/slew refusal missing')
        for report, group, message in (
            ('extracted', 'held_out', 'held-out: missing extracted point'),
            ('sta', 'grid', 'grid: missing STA point'),
            ('sta', 'held_out', 'held-out: missing STA point'),
            ('sta', 'outside', 'out-of-grid load/slew refusal missing'),
        ):
            with self.subTest(report=report, group=group):
                evidence = Evidence()
                evidence.data[report][group].pop(0)
                self.verdict(evidence.bundle(), 1, message)

    def test_reject_unexpected_probe_points(self):
        for report, group in (('extracted', 'grid'), ('extracted', 'held_out'),
                              ('sta', 'grid'), ('sta', 'held_out'), ('sta', 'outside')):
            with self.subTest(report=report, group=group):
                evidence = Evidence()
                readings = evidence.data[report][group]
                new = readings[0][:]
                new[6] = 9999
                readings.append(new)
                label = 'STA' if report == 'sta' else report
                self.verdict(evidence.bundle(), 1, f'unexpected {label} {group} point')

    def test_independent_measurements_and_sta_exact_boundaries(self):
        controls = (
            ('sta', 'grid', b'101', b'101.00000000000000000000001', 'grid: STA readback mismatch'),
            ('sta', 'held_out', b'211.5', b'211.49999999999999999999999', 'held-out: STA readback mismatch'),
            ('extracted', 'grid', b'102', b'102.00000000000000000000001', 'grid: Liberty differs'),
            ('extracted', 'held_out', b'215.5', b'215.50000000000000000000001', 'held-out: Liberty differs'),
        )
        for report, group, inside, outside, message in controls:
            for value, status in ((inside, 0), (outside, 1)):
                with self.subTest(report=report, group=group, status=status):
                    evidence = Evidence()
                    evidence.data[report][group][0][-1] = 'decimal literal'
                    bundle = evidence.bundle()
                    payload = bundle.reports[report].payload.replace(b'"decimal literal"', value, 1)
                    self.verdict(report_bytes(bundle, report, payload), status,
                                 message if status else 'IO Liberty release contract passed')

    def test_threshold_exact_inclusive_boundary_and_local_ground(self):
        for literal, status in ((b'0.605', 0), (b'0.60500000000000000000001', 1)):
            with self.subTest(status=status):
                evidence = Evidence()
                path = (*UP_CELL, 'pins', 'A', 'thresholds', 'input_rise', 1)
                set_at(evidence.data, path, 'decimal literal')
                bundle = evidence.bundle()
                payload = bundle.reports['liberty'].payload.replace(b'"decimal literal"', literal, 1)
                self.verdict(report_bytes(bundle, 'liberty', payload), status,
                             'input_rise threshold differs from local rail swing' if status else 'contract passed')

    def test_sta_must_agree_with_both_liberty_and_extraction(self):
        evidence = Evidence()
        evidence.plan['sta_bound_ps'] = dict(absolute=0.5, relative=0.005)
        evidence.data['extracted']['grid'][0][-1] = 99
        evidence.data['sta']['grid'][0][-1] = 101
        self.verdict(evidence.bundle(), 0, 'contract passed')
        evidence.data['extracted']['grid'][0][-1] = 98
        self.verdict(evidence.bundle(), 1, 'grid: STA readback mismatch')

    def test_exact_slew_and_load_grid_boundaries(self):
        for axis, point, literal, message in (
            ('slew', 0, b'0.00999999999999999999999999', 'timing table slew/load axes differ'),
            ('slew', 1, b'0.03000000000000000000000001', 'timing table slew/load axes differ'),
            ('load', 0, b'0.09999999999999999999999999', 'timing table slew/load axes differ'),
            ('load', 1, b'0.50000000000000000000000001', 'timing table slew/load axes differ'),
        ):
            with self.subTest(axis=axis, point=point):
                evidence = Evidence()
                set_at(evidence.data, (*UP_TABLE, axis, point), 'decimal literal')
                bundle = evidence.bundle()
                payload = bundle.reports['liberty'].payload.replace(b'"decimal literal"', literal, 1)
                self.verdict(report_bytes(bundle, 'liberty', payload), 1, message)

    def test_cross_view_controls(self):
        changes = (
            ((*CROSS, 'lef', 'geometry', 'A', 'shapes', 0, 1), 37, 'OpenROAD LEF pin shape or role differs'),
            ((*CROSS, 'lef', 'geometry', 'A', 'use'), 'power', 'OpenROAD LEF pin shape or role differs'),
            ((*CROSS, 'gds', 'nets', 0, 0), 'WRONG', 'GDS label, connectivity or net group order differs'),
            ((*CROSS, 'gds', 'nets'), [['VSS', 'VDD'], ['CVSS'], ['CVDD'], ['A'], ['Y']],
             'GDS label, connectivity or net group order differs'),
            ((*CROSS, 'gds', 'shapes', 'A', 0, 2), 1, 'GDS pin shapes differ'),
            ((*CROSS, 'cdl', 'instances', 'M1', 'nets', 1), 'wrong', 'CDL connectivity differs'),
            ((*CROSS, 'verilog', 'directions', 'Y'), 'input', 'Verilog pin directions differ'),
            ((*BIDIR_VIEW, 'verilog', 'vectors', 0, 'outputs', 'PAD'), 'z', 'Verilog driven/released behavior differs'),
            ((*BIDIR_VIEW, 'verilog', 'vectors', 2, 'outputs', 'PAD'), '0', 'Verilog driven/released behavior differs'),
            (('cross_view', 'IO_PASSIVE', 'verilog'), dict(pins=[], directions={}, vectors=[]),
             'unexpected functional Verilog view'),
        )
        for path, value, message in changes:
            with self.subTest(path=path):
                evidence = Evidence()
                set_at(evidence.data, path, value)
                self.verdict(evidence.bundle(), 1, message)
        for path, message in (
            ((*CROSS, 'xschem'), 'Xschem ordered pins differ'),
            ((*CROSS, 'lef', 'pins'), 'OpenROAD LEF ordered pins differ'),
            ((*CROSS, 'gds', 'pins'), 'GDS ordered pins differ'),
            ((*CROSS, 'cdl', 'pins'), 'CDL ordered pins differ'),
            ((*CROSS, 'verilog', 'pins'), 'Verilog ordered pins differ'),
        ):
            with self.subTest(path=path):
                evidence = Evidence()
                set_at(evidence.data, path, evidence.plan['cells'][UP]['pins'][::-1])
                self.verdict(evidence.bundle(), 1, message)
        evidence = Evidence()
        evidence.data['cross_view'][UP]['gds']['nets'].reverse()
        self.verdict(evidence.bundle(), 1, 'GDS label, connectivity or net group order differs')
        evidence = Evidence()
        del evidence.data['cross_view'][UP]
        self.verdict(evidence.bundle(), 1, 'cross-view cell inventory differs')

    def test_release_selection_controls(self):
        for version, field, edit, message in (
            (NEW, 'views', lambda rows, e: rows.remove(entry(e.new_view)), '1.6 selection omits a new installed view'),
            (NEW, 'rows', lambda rows, _: rows.remove(NEW_ROW), '1.6 selection omits a new check row'),
            (NEW, 'views', lambda rows, _: rows.remove(entry(LEGACY)), '1.6 selection loses or changes a legacy'),
            (NEW, 'views', lambda rows, _: next(row for row in rows if row[0] == LEGACY).__setitem__(1, LOCK),
             '1.6 selection loses or changes a legacy'),
            (OLD, 'views', lambda rows, e: rows.append(entry(e.new_view)), 'earlier selection leaks a 1.6-owned view'),
            (OLD, 'views', lambda rows, e: rows.append(entry(e.plan['cells'][UP]['views']['lef'] + '.bak')),
             'earlier selection installs an unlisted file in the 1.6-owned directory'),
            (OLD, 'rows', lambda rows, _: rows.append(NEW_ROW), 'earlier selection leaks a 1.6-owned row'),
            (OLD, 'views', lambda rows, _: rows.remove(entry(LEGACY)), 'earlier selection loses or changes a legacy'),
            (OLD, 'views', lambda rows, _: rows[0].__setitem__(1, LOCK), 'earlier selection loses or changes a legacy'),
        ):
            with self.subTest(version=version, field=field, diagnostic=message):
                evidence = Evidence()
                edit(evidence.data['release_selection'][version][field], evidence)
                evidence.observe_installations()
                self.verdict(evidence.bundle(), 1, message)

    def test_release_selection_content_identity(self):
        for kind in ('liberty', 'lef'):
            with self.subTest(kind=kind):
                evidence = Evidence()
                path = evidence.new_view if kind == 'liberty' else evidence.plan['cells'][UP]['views'][kind]
                evidence.data['release_selection'][OLD]['views'].append([f'extra/copy.{kind}', entry(path)[1]])
                evidence.observe_installations()
                self.verdict(evidence.bundle(), 1, 'earlier selection leaks 1.6-owned content by digest')

        evidence = Evidence()
        selection = evidence.data['release_selection']
        new_file = next(row for row in selection[NEW]['views'] if row[0] == evidence.new_view)
        new_file[1] = entry(LEGACY)[1]
        selection[OLD]['views'].append(entry('libs.ref/zpdk45_io_v16_extra/record.json'))
        evidence.observe_installations()
        self.verdict(evidence.bundle(), 0, 'contract passed')
        selection[OLD]['views'].append(['extra/copied.lib', new_file[1]])
        evidence.observe_installations()
        self.verdict(evidence.bundle(), 1, 'earlier selection leaks 1.6-owned content by digest')

    def test_unplanned_owned_content_cannot_leak_under_a_renamed_path(self):
        evidence = Evidence()
        selection = evidence.data['release_selection']
        legacy_digest = entry(LEGACY)[1]
        selection[NEW]['views'].append(['libs.ref/zpdk45_io_v16/liberty/extra.lib', legacy_digest])
        evidence.observe_installations()
        self.verdict(evidence.bundle(), 0, 'contract passed')

        selection[OLD]['views'].append(['other/renamed.lib', legacy_digest])
        evidence.observe_installations()
        bundle = evidence.bundle()
        self.verdict(bundle, 1, 'earlier selection leaks 1.6-owned content by digest')
        self.verdict(receipt_field(bundle, exit_code=1), 2, 'nonzero tool exit code')
        damage_supply(evidence)
        self.verdict(evidence.bundle(), 1, f'tt {UP} Y: related power pin differs')

    def test_recipient_report_anchors_reject_donor_bytes(self):
        donor = Evidence()
        donor.data['extracted']['grid'][0][-1] += 0.5
        donor.data['sta']['grid'][0][-1] += 0.5
        lef = donor.data['cross_view'][UP]['lef']
        lef['geometry'] = dict(reversed(lef['geometry'].items()))
        donor.data['release_selection'][NEW]['rows'].reverse()
        del donor.data['liberty']['tt']['cells']['IO_PASSIVE']
        donor_bundle = donor.bundle()
        self.verdict(donor_bundle, 0, 'contract passed')
        for name in donor_bundle.reports:
            for paired in (False, True):
                with self.subTest(report=name, paired=paired):
                    recipient = Evidence()
                    if paired:
                        # Use a different report so the swap does not remove the failed check.
                        if name == 'liberty':
                            recipient.data['cross_view'][UP]['xschem'].reverse()
                        else:
                            damage_supply(recipient)
                    bundle = recipient.bundle()
                    if paired:
                        diagnostic = 'Xschem ordered pins differ' if name == 'liberty' else 'related power pin differs'
                        self.verdict(bundle, 1, diagnostic)
                    self.assertEqual(bundle.anchors.plan, donor_bundle.anchors.plan)
                    self.assertEqual(bundle.anchors.installed, donor_bundle.anchors.installed)
                    swapped = report_bytes(bundle, name, donor_bundle.reports[name].payload, anchor=False)
                    self.assertIs(swapped.anchors, bundle.anchors)
                    self.verdict(swapped, 2, f'{name}: report does not match recipient anchor')
                    self.verdict(bundle, 1 if paired else 0, diagnostic if paired else 'contract passed')

    def test_envelope_and_receipt_guards_preempt_failed_checks(self):
        def with_anchor(bundle, **change):
            return replace(bundle, anchors=replace(bundle.anchors, **change))

        controls = (
            (lambda b: {}, 'IoLibertyReleaseBundle: unexpected type'),
            (lambda b: object.__new__(IoLibertyReleaseBundle), 'IoLibertyReleaseBundle: uninitialized evidence'),
            (lambda b: replace(b, anchors=object.__new__(IoLibertyReleaseAnchors)),
             'IoLibertyReleaseAnchors: uninitialized evidence'),
            (lambda b: replace(b, reports=b.reports | {'sta': object.__new__(IoLibertyReportReceipt)}),
             'IoLibertyReportReceipt: uninitialized evidence'),
            (lambda b: replace(b, reports=b.reports | {'sta': {}}), 'IoLibertyReportReceipt: unexpected type'),
            (lambda b: with_anchor(b, run_id=' bad'), 'recipient run: invalid token'),
            (lambda b: with_anchor(b, tool_lock_sha256='hardcoded'), 'recipient tool lock: invalid SHA-256 digest'),
            (lambda b: with_anchor(b, plan=None), 'plan: expected report or anchor bytes'),
            (lambda b: with_anchor(b, installed=b''), 'installed kit: empty or oversized payload'),
            (lambda b: with_anchor(b, installed=b'{}'), 'installed kit: wrong release selections'),
            (lambda b: with_anchor(b, report_sha256={}), 'recipient report anchors: wrong fields'),
            (lambda b: with_anchor(b, report_sha256=b.anchors.report_sha256 | {'sta': None}),
             'sta recipient anchor: invalid SHA-256 digest'),
            (lambda b: replace(b, reports={}), 'report receipts: wrong fields'),
            (lambda b: replace(b, reports=[]), 'report receipts: expected an object'),
            (lambda b: receipt_field(b, exit_code=True), 'sta exit code: expected a bounded integer'),
            (lambda b: receipt_field(b, exit_code=10**4400), 'sta exit code: expected a bounded integer'),
            (lambda b: receipt_field(b, exit_code=1), 'sta: nonzero tool exit code'),
            (lambda b: receipt_field(b, tool_lock_sha256=''), 'sta tool lock: invalid SHA-256 digest'),
            (lambda b: receipt_field(b, tool_lock_sha256='a' * 64), 'sta: wrong tool lock'),
            (lambda b: receipt_field(b, sha256='abc'), 'sta receipt: invalid SHA-256 digest'),
            (lambda b: receipt_field(b, sha256='0' * 64), 'sta: report receipt digest mismatch'),
            (lambda b: receipt_field(b, payload='{}'), 'sta: expected report or anchor bytes'),
            (lambda b: receipt_field(b, payload=b' ' * (32 * 1024 * 1024 + 1)), 'sta: empty or oversized payload'),
            (lambda b: edit_document(b, 'sta', lambda doc: doc.pop('run_id')), 'sta: wrong fields'),
            (lambda b: edit_document(b, 'sta', lambda doc: doc.update(kind='extracted')), 'sta: wrong report kind'),
            (lambda b: edit_document(b, 'sta', lambda doc: doc.update(run_id='donor-run')), 'sta: wrong recipient run'),
            (lambda b: edit_document(b, 'sta', lambda doc: doc.update(tool_lock_sha256='0' * 64)),
             'sta: wrong report tool lock'),
            (lambda b: edit_document(b, 'sta', lambda doc: doc.update(plan_sha256='0' * 64)),
             'sta: stale characterization plan'),
            (lambda b: edit_document(b, 'sta', lambda doc: doc.update(kit_sha256='0' * 64)),
             'sta: stale installed kit'),
            (lambda b: edit_document(b, 'sta', lambda doc: doc.update(data={})), 'sta: empty report data'),
        )
        for paired in (False, True):
            evidence = Evidence()
            if paired:
                damage_supply(evidence)
            bundle = evidence.bundle()
            for edit, message in controls:
                with self.subTest(diagnostic=message, paired=paired):
                    self.verdict(edit(bundle), 2, message)

    def test_report_paths_and_spice_namespaces_preempt_failed_checks(self):
        parent = 'libs.ref/zpdk45_io/lef'
        controls = (
            (lambda e: e.installed[OLD].append([LEGACY, LOCK]), 'installed kit: conflicting installed-path digests'),
            (lambda e: e.installed[OLD].append(entry(LEGACY)), 'installed kit: duplicate installed path'),
            (lambda e: e.installed[OLD].insert(0, entry(parent)), 'installed kit: ancestor/descendant'),
            (lambda e: e.installed[OLD].append(entry(parent)), 'installed kit: ancestor/descendant'),
            (lambda e: e.installed[OLD].append(entry('libs.ref/../legacy.lef')),
             'installed kit: invalid installed path'),
            (lambda e: e.data['release_selection'][OLD]['views'].append([LEGACY, LOCK]),
             'release_selection.views: conflicting installed-path digests'),
            (lambda e: e.data['release_selection'][OLD]['views'].append(entry(parent)),
             'release_selection.views: ancestor/descendant'),
            (lambda e: e.data['release_selection'][OLD]['views'][0].__setitem__(1, LOCK),
             'installed manifest mismatch or conflicting installed-path digests'),
            (lambda e: e.data['release_selection'][OLD]['rows'].append('IO pads'),
             'release status rows: duplicate item'),
            (lambda e: e.data['release_selection'].pop(OLD), 'release selection: wrong release selections'),
            (lambda e: e.data['liberty']['ss']['pvt']['rails_v'].update(vdd=1.62), 'SPICE rails: case-colliding'),
            (lambda e: e.data['liberty']['ss']['pvt']['rails_v'].update({' VDD': 1.62}), 'rails_v: invalid token'),
            (lambda e: set_at(e.data, ('liberty', 'ss', 'cells', UP, 'pins', 'A', 'related_power_pin'), ' Cvdd'),
             'related_power_pin: invalid token'),
            (lambda e: set_at(e.data, ('liberty', 'ss', 'cells', UP, 'pins', 'A', 'related_power_pin'), 'cvdd'),
             'SPICE rails: case-colliding'),
            (lambda e: set_at(e.data, (*CROSS, 'cdl', 'pins', 0), 'VSS '), 'cdl.pins: invalid token'),
            (lambda e: set_at(e.data, (*CROSS, 'cdl', 'pins', 0), 'vss'), 'SPICE/CDL nets: case-colliding'),
            (lambda e: set_at(e.data, (*CROSS, 'cdl', 'pins', 0), 'VDD'), 'ordered CDL pins: duplicate item'),
            (lambda e: set_at(e.data, (*CROSS, 'cdl', 'instances', 'M1', 'nets', 1), 'vss'),
             'SPICE/CDL nets: case-colliding'),
            (lambda e: set_at(e.data, (*CROSS, 'cdl', 'instances', 'M1', 'nets', 1), 'bad net'),
             'nets: invalid token'),
            (lambda e: set_at(e.data, (*CROSS, 'cdl', 'instances', 'm1'), dict(model='n_io', nets=['VSS'])),
             'CDL instance names: case-colliding'),
            (lambda e: set_at(e.data, (*CROSS, 'cdl', 'instances', 'M1', 'model'), 'N_IO'),
             'CDL model names: case-colliding'),
            (lambda e: set_at(e.data, ('cross_view', 'IO_PASSIVE', 'cdl', 'instances', 'XCLAMP', 'model'), 'N_IO'),
             'CDL model names: case-colliding'),
            (lambda e: e.data['cross_view'].update(io_up=deepcopy(e.data['cross_view'][UP])),
             'CDL cell names: case-colliding'),
        )
        for edit, message in controls:
            for paired in (False, True):
                with self.subTest(diagnostic=message, paired=paired):
                    evidence = Evidence()
                    if paired:
                        damage_supply(evidence)
                    edit(evidence)
                    self.verdict(evidence.bundle(), 2, message)

    def test_matching_cdl_readback_cannot_hide_a_shared_model_collision(self):
        for paired in (False, True):
            with self.subTest(paired=paired):
                evidence = Evidence()
                if paired:
                    damage_supply(evidence)
                passive = 'IO_PASSIVE'
                evidence.plan['cells'][passive]['cdl']['XCLAMP']['model'] = 'N_IO'
                evidence.data['cross_view'][passive]['cdl']['instances']['XCLAMP']['model'] = 'N_IO'
                self.verdict(evidence.bundle(), 2, 'CDL model names: case-colliding')

    def test_cdl_instance_target_and_subcircuit_share_a_namespace(self):
        for target, paired, status, diagnostic in (
            ('IO_DOWN', False, 0, 'contract passed'),
            ('io_down', False, 2, 'CDL subcircuit names: case-colliding'),
            ('io_down', True, 2, 'CDL subcircuit names: case-colliding'),
        ):
            with self.subTest(target=target, paired=paired):
                evidence = Evidence()
                evidence.plan['cells']['IO_PASSIVE']['cdl']['XCLAMP']['model'] = target
                evidence.data['cross_view']['IO_PASSIVE']['cdl']['instances']['XCLAMP']['model'] = target
                if paired:
                    damage_supply(evidence)
                self.verdict(evidence.bundle(), status, diagnostic)

    def test_supply_names_share_a_namespace_across_cells(self):
        def add_supply(evidence, name, rail):
            spec = evidence.plan['cells'][name]
            view = evidence.data['cross_view'][name]
            geometry = dict(direction='inout', use='power', shapes=[])
            spec['pins'].append(rail)
            spec['lef'][rail] = geometry
            spec['gds']['nets'].append([rail])
            view['xschem'].append(rail)
            view['lef']['geometry'][rail] = deepcopy(geometry)
            view['gds']['nets'].append([rail])
            for kind in ('lef', 'gds', 'cdl'):
                view[kind]['pins'].append(rail)
            for lib in evidence.data['liberty'].values():
                lib['cells'][name]['pg_pins'][rail] = 'primary_power'

        for rail, paired, status, diagnostic in (
            ('VDDA', False, 0, 'contract passed'),
            ('vdda', False, 2, 'SPICE rails: case-colliding'),
            ('vdda', True, 2, 'SPICE rails: case-colliding'),
        ):
            with self.subTest(rail=rail, paired=paired):
                evidence = Evidence()
                add_supply(evidence, 'IO_PASSIVE', 'VDDA')
                add_supply(evidence, 'IO_PHYSICAL', rail)
                if paired:
                    damage_supply(evidence)
                self.verdict(evidence.bundle(), status, diagnostic)

    def test_same_format_views_can_share_an_installed_path(self):
        evidence = Evidence()
        cells = evidence.plan['cells']
        views = evidence.data['release_selection'][NEW]['views']
        views.remove(entry(cells['IO_DOWN']['views']['lef']))
        cells['IO_DOWN']['views']['lef'] = cells[UP]['views']['lef']
        evidence.observe_installations()
        self.verdict(evidence.bundle(), 0, 'contract passed')

    def test_incompatible_formats_preempt_failed_checks(self):
        for other in ('gds', 'liberty'):
            for paired in (False, True):
                with self.subTest(other=other, paired=paired):
                    evidence = Evidence()
                    if paired:
                        damage_supply(evidence)
                    views = evidence.plan['cells'][UP]['views']
                    evidence.data['release_selection'][NEW]['views'].remove(entry(views['xschem']))
                    views['xschem'] = evidence.new_view if other == 'liberty' else views[other]
                    evidence.observe_installations()
                    self.verdict(evidence.bundle(), 2, 'incompatible view formats for an installed path')

    def test_incompatible_formats_cannot_share_an_installed_digest(self):
        for other, paired, status, diagnostic in (
            ('xschem', False, 0, 'contract passed'),
            ('gds', False, 2, 'incompatible view formats for an installed content digest'),
            ('gds', True, 2, 'incompatible view formats for an installed content digest'),
        ):
            with self.subTest(other=other, paired=paired):
                evidence = Evidence()
                cells = evidence.plan['cells']
                symbol_path = cells[UP]['views']['xschem']
                other_cell = 'IO_DOWN' if other == 'xschem' else UP
                other_path = cells[other_cell]['views'][other]
                views = evidence.data['release_selection'][NEW]['views']
                next(row for row in views if row[0] == symbol_path)[1] = entry(other_path)[1]
                evidence.observe_installations()
                if paired:
                    damage_supply(evidence)
                self.verdict(evidence.bundle(), status, diagnostic)

    def test_plan_guards_preempt_failed_checks(self):
        plan_cell = ('cells', UP)
        controls = (
            (('earlier_release',), '1.6', 'expected an earlier selectable release'),
            (('earlier_release',), '01.3', 'invalid release version'),
            (('units', 'time'), 'hr', 'unsupported Liberty units'),
            (('liberty_files',), {}, 'incomplete PVT/library inventory'),
            (('corners', 'tt', 'temperature_c'), -274, 'invalid PVT'),
            (('corners', 'tt', 'rails_v'), {'VDD': 1.8, 'vdd': 1.8}, 'plan rails: case-colliding'),
            (('cells',), {}, 'incomplete IO role inventory'),
            ((*plan_cell, 'pins', 1), 'VSS', 'plan cell pins: duplicate item'),
            ((*plan_cell, 'views'), {}, 'missing or unexpected view kinds'),
            ((*plan_cell, 'lef'), {}, 'incomplete LEF pin reference'),
            ((*plan_cell, 'gds', 'nets', 0, 0), 'WRONG', 'invalid GDS pin reference'),
            ((*plan_cell, 'gds', 'shapes'), {}, 'inconsistent LEF/GDS shape reference'),
            (('cells', 'IO_PASSIVE', 'load_ff'), [100], 'unexpected timing plan'),
            ((*plan_cell, 'load_ff'), [100, 100], 'invalid slew/load axes'),
            ((*plan_cell, 'held_out'), [[15, 300], [15, 300]], 'plan held-out probes: duplicate item'),
            ((*plan_cell, 'held_out'), [[10, 100]], 'invalid held-out coordinates'),
            ((*plan_cell, 'pin_domains', 'Y'), 'missing', 'incomplete pin domain reference'),
            ((*plan_cell, 'domains', 'core', 'power'), 'CVSS', 'invalid power/ground pin reference'),
            ((*plan_cell, 'lef', 'Y', 'direction'), 'input', 'invalid LEF signal role'),
            ((*plan_cell, 'lef', 'VSS', 'use'), 'signal', 'invalid LEF supply role'),
            (('corners', 'tt', 'rails_v'), {'VDD': 1.8, 'VSS': 0, 'CVSS': 0.1}, 'missing rail voltage'),
            (('corners', 'tt', 'rails_v', 'CVDD'), 0.1, 'nonpositive local rail swing'),
            (('corners', 'tt', 'rails_v', 'CVDD'), 1.95, 'incorrect shifter rail direction'),
            (('thresholds_pct',), {}, 'incomplete threshold reference'),
            (('thresholds_pct', 'upper_fall'), 101, 'threshold percent out of range'),
            (('sta_bound_ps', 'relative'), -0.1, 'negative comparison bound'),
            (('new_rows',), [NEW_ROW, NEW_ROW], 'plan status rows: duplicate item'),
            (('legacy_views',), [], 'invalid release ownership inventory'),
            (('additional_views',), ['libs.ref/zpdk45_io_v16'], 'plan installed paths: ancestor/descendant'),
        )
        for path, value, message in controls:
            for paired in (False, True):
                with self.subTest(path=path, paired=paired):
                    evidence = Evidence()
                    if paired:
                        damage_supply(evidence)
                    set_at(evidence.plan, path, value)
                    self.verdict(evidence.bundle(), 2, message)

    def test_nested_schema_guards_preempt_failed_checks(self):
        controls = (
            (('sta', 'grid'), {}, 'sta.grid: expected an array'),
            (('sta', 'grid', 0), ['tt'], 'sta.grid: wrong row width'),
            (('sta', 'grid', 0, -1), True, 'sta.grid: expected a finite decimal number'),
            (('sta', 'grid', 0, -1), 'NaN', 'sta.grid: expected a finite decimal number'),
            (('sta', 'outside', 0, -1), 1, 'sta.outside: expected a boolean'),
            (('extracted', 'grid', 1), 'copy-grid-row', 'extracted.grid: duplicate observation'),
            ((*UP_TABLE, 'values', 0, 0), float('nan'), 'liberty: non-finite JSON number'),
            ((*UP_TABLE, 'values', 0, 0), float('inf'), 'liberty: non-finite JSON number'),
            ((*UP_TABLE, 'time_unit'), None, 'time_unit: invalid text'),
            ((*UP_TABLE, 'time_unit'), 'fs', 'time_unit: unsupported Liberty units'),
            ((*UP_TABLE, 'load_unit'), 'uf', 'load_unit: unsupported Liberty units'),
            (('liberty', 'ss', 'units', 'time'), 'fs', 'units.time: unsupported Liberty units'),
            (('liberty', 'ss', 'units', 'capacitance'), 'uf', 'units.capacitance: unsupported Liberty units'),
            (('liberty', 'ss', 'units', 'voltage'), 'mV', 'units.voltage: unsupported Liberty units'),
            (('liberty', 'ss', 'units', 'temperature'), 'K', 'units.temperature: unsupported Liberty units'),
            ((*CROSS, 'lef', 'geometry', 'A', 'shapes', 0, 1), True, 'shapes: expected a bounded integer'),
            ((*CROSS, 'lef'), {'geometry': {}}, 'lef: wrong fields'),
            ((*CROSS, 'gds'), {'nets': [], 'shapes': {}}, 'gds: wrong fields'),
            ((*CROSS, 'gds', 'shapes'), [], 'gds.shapes: expected an object'),
            ((*CROSS, 'cdl'), {}, 'cdl: wrong fields'),
            ((*CROSS, 'verilog', 'vectors', 0, 'outputs', 'Y'), '2', 'invalid four-state logic level'),
            ((*CROSS, 'verilog', 'vectors', 1), 'copy-vector', 'vectors: duplicate stimulus'),
            (('release_selection', OLD, 'rows', 0), ' row', 'rows: invalid text'),
            (('release_selection', OLD, 'views', 0, 1), 'invalid', 'views: invalid SHA-256 digest'),
            (('extracted',), dict(grid=[], held_out=[]), 'extracted: empty report data'),
        )
        for path, replacement, message in controls:
            for paired in (False, True):
                with self.subTest(path=path, diagnostic=message, paired=paired):
                    evidence = Evidence()
                    if paired:
                        damage_supply(evidence)
                    value = replacement
                    if value == 'copy-grid-row':
                        value = evidence.data['extracted']['grid'][0][:]
                    elif value == 'copy-vector':
                        value = deepcopy(evidence.data['cross_view'][UP]['verilog']['vectors'][0])
                    set_at(evidence.data, path, value)
                    self.verdict(evidence.bundle(), 2, message)

    def test_empty_sta_observations_preempt_failed_checks(self):
        controls = (
            (('sta', 'grid'), [], 'sta.grid: empty observation set'),
            (('sta', 'held_out'), [], 'sta.held_out: empty observation set'),
            (('sta', 'outside'), [], 'sta.outside: empty observation set'),
            (('sta', 'bidir'), {}, 'sta.bidir: empty observation set'),
            (('sta', 'bidir', 'tt'), {}, 'sta.bidir tt: empty observation set'),
            (('sta', 'bidir', 'tt', BIDIR), [], 'sta.bidir tt: empty observation set'),
            (('sta',), dict(grid=[], held_out=[], outside=[], bidir={'tt': {}}), 'sta.grid: empty observation set'),
        )
        for path, value, message in controls:
            for paired in (False, True):
                with self.subTest(path=path, paired=paired):
                    evidence = Evidence()
                    if paired:
                        damage_supply(evidence)
                    set_at(evidence.data, path, value)
                    self.verdict(evidence.bundle(), 2, message)

    def test_plan_geometry_and_rail_counts_preempt_failed_checks(self):
        def invalid_rectangle(evidence):
            rectangle = evidence.plan['cells'][UP]['gds']['shapes']['A'][0]
            rectangle[3] = rectangle[1]

        def shifter_shared_power(evidence):
            spec = evidence.plan['cells'][UP]
            spec['domains']['core']['power'] = 'VDD'
            spec['pins'].remove('CVDD')
            spec['lef'].pop('CVDD')
            spec['gds']['shapes'].pop('CVDD')
            spec['gds']['nets'].remove(['CVDD'])

        def local_pad_multiple_rails(evidence):
            cells = evidence.plan['cells']
            spec = deepcopy(cells[UP])
            spec['role'] = 'input'
            spec['pins'] = ['PAD' if pin == 'A' else pin for pin in spec['pins']]
            spec['pin_domains']['PAD'] = spec['pin_domains'].pop('A')
            spec['lef']['PAD'] = spec['lef'].pop('A')
            spec['gds']['shapes']['PAD'] = spec['gds']['shapes'].pop('A')
            spec['gds']['nets'][spec['gds']['nets'].index(['A'])] = ['PAD']
            cells['IO_LOCAL_IN'] = spec

        for edit, message in (
            (invalid_rectangle, 'invalid reference rectangle'),
            (shifter_shared_power, 'shifter requires distinct input/output domains'),
            (local_pad_multiple_rails, 'local pad requires a single rail domain'),
        ):
            for paired in (False, True):
                with self.subTest(diagnostic=message, paired=paired):
                    evidence = Evidence()
                    if paired:
                        damage_supply(evidence)
                    edit(evidence)
                    self.verdict(evidence.bundle(), 2, message)

    def test_missing_active_terminal_geometry_preempts_failed_checks(self):
        for pin in ('A', 'CVSS'):
            for paired in (False, True):
                with self.subTest(pin=pin, paired=paired):
                    evidence = Evidence()
                    if paired:
                        damage_supply(evidence)
                    spec = evidence.plan['cells'][UP]
                    spec['lef'][pin]['shapes'] = []
                    del spec['gds']['shapes'][pin]
                    view = evidence.data['cross_view'][UP]
                    view['lef']['geometry'][pin]['shapes'] = []
                    del view['gds']['shapes'][pin]
                    self.verdict(evidence.bundle(), 2, 'missing active terminal geometry')

    def test_raw_json_guards_preempt_failed_checks(self):
        controls = (
            ('empty', b'', 'empty or oversized payload'),
            ('blank', b' \n\t', 'empty report or anchor'),
            ('duplicate keys', b'{"x":1,"x":2}', 'duplicate JSON key'),
            ('non-UTF-8', b'{"x":"\xff"}', 'non-UTF-8 JSON'),
            ('malformed', b'{"x":}', 'malformed JSON'),
            ('early closing brace', b'}', 'malformed JSON'),
            ('deep nesting', b'[' * 12000 + b'0' + b']' * 12000, 'excessive JSON depth'),
            ('oversized integer', b'{"x":1' + b'0' * 4400 + b'}', 'oversized JSON integer'),
            ('oversized decimal', b'{"x":1.' + b'1' * 4400 + b'}', 'oversized JSON decimal'),
            ('excessive exponent', b'{"x":1e1000000}', 'JSON decimal exponent out of range'),
            ('negative infinity', b'{"x":-Infinity}', 'non-finite JSON number'),
            ('unterminated escaped quotes', b'{"x":"' + b'\\"' * 40000, 'unterminated JSON string'),
        )
        for paired in (False, True):
            evidence = Evidence()
            if paired:
                damage_supply(evidence)
            bundle = evidence.bundle()
            for name, payload, message in controls:
                with self.subTest(case=name, paired=paired):
                    hostile = report_bytes(bundle, 'release_selection', payload)
                    start = perf_counter()
                    self.verdict(hostile, 2, f'release_selection: {message}')
                    if name == 'unterminated escaped quotes':
                        self.assertLess(perf_counter() - start, 1.0)
