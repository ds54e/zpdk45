# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the routed layout-RC verifier at its public entry point."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import monotonic
import json
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks.digital.routed_rc.v15_layout_rc_contract import (  # noqa: E402
    CORNERS, POLICY, REPORTS, RULES, TOOL_LOCK, RoutedRcBundle, verify,
)


def _encode(value):
    return value if type(value) is bytes else json.dumps(value, sort_keys=True).encode()


def _sha(data):
    return sha256(data).hexdigest()


def _rect(x, y, u, v):
    return [[x, y], [u, y], [u, v], [x, v]]


NET_A, NET_B = 'data[0]', 'data[1]'
PIN_A, PIN_B = 'u_mem:D[0]', 'u_mem:D[1]'
NODE_A, NODE_B = f'{NET_A}:1', f'{NET_A}:2'
TOP, RUN = str(ROOT), ROOT / 'build/routed-contract'
KIT = Path('/relocated/zpdk45-kit')
EDGE_A = ['din', NODE_A]
EDGE_VIA = [NODE_A, NODE_B]
EDGE_UPPER = [NODE_B, PIN_A]
EDGE_B = ['u_drv:Q', PIN_B]
KIT_RULES = (ROOT / 'generators/pex/rules.json').read_bytes()
LOCK_BYTES = (ROOT / TOOL_LOCK).read_bytes()
SOURCE_RULES = {row['layer']: row for row in json.loads(KIT_RULES)['rows']}
LAYERS = [f'metal{index}' for index in range(1, 11)]
CUTS = [f'via{index}' for index in range(1, 10)]


def _rule(layer, field):
    return Decimal(str(SOURCE_RULES[layer][field]['value']))


class _Fixture:
    def __init__(self, run_id='recipient'):
        self.run_id = run_id
        self.kit = KIT
        self.lock_bytes = LOCK_BYTES
        self.rules = KIT_RULES
        self.receipts = {}
        self.policy = {
            'schema_version': 1,
            'layers': LAYERS[:],
            'corners': {
                'low': {'sheet': 0.8, 'via': 0.5, 'cap': 0.7},
                'typ': {'sheet': 1, 'via': 1, 'cap': 1},
                'high': {'sheet': 1.2, 'via': 1.5, 'cap': 1.3},
            },
            'coupons': {'delta_c_ff': [1, 2], 'shield_ratio': [0, 0.5],
                        'transition_ohm': {corner: [80, 120] for corner in CORNERS}},
        }
        via = ['via1', [1400, 0], {
            'metal1': [_rect(-70, -70, 70, 70)],
            'metal2': [_rect(-70, -70, 70, 70)],
            'via1': [_rect(-50, -32, 15, 33), _rect(20, -32, 85, 33)],
        }]
        for layer in ('metal1', 'metal2'):
            via[2][layer][0] = _rect(-70, -70, 90, 70)
        self.route = {
            'design': 'controller', 'dbu_nm': 1,
            'nodes': {
                'din': [NET_A, 'metal1', 0, 0],
                NODE_A: [NET_A, 'metal1', 1400, 0],
                NODE_B: [NET_A, 'metal2', 1400, 0],
                PIN_A: [NET_A, 'metal2', 2800, 0],
                'u_drv:Q': [NET_B, 'metal2', 0, 500],
                PIN_B: [NET_B, 'metal2', 2800, 500],
            },
            'pins': {'din': ['port', 'I', None], 'u_drv:Q': ['cell', 'O', 'BUF'],
                     PIN_A: ['macro', 'I', 'RAM'], PIN_B: ['macro', 'I', 'RAM']},
            'segments': {'a': [*EDGE_A, 140, 70, 0], 'upper': [*EDGE_UPPER, 140, 0, 70],
                         'b': [*EDGE_B, 140, 70, 70]},
            'vias': {'to_sink': EDGE_VIA[:]}, 'via_children': {'to_sink': via},
            'ground': [['din', 1], [NODE_B, 0], [PIN_A, 2], ['u_drv:Q', 1], [PIN_B, 1]],
            'mutual': [[NODE_B, PIN_B, 4]],
        }
        self.masks = {
            'metal': {'metal1': [_rect(-70, -70, 1400, 70)],
                      'metal2': [_rect(1400, -70, 2870, 70), _rect(-70, 430, 2870, 570)]},
            'via_children': deepcopy(self.route['via_children']),
            'pins': {name: [layer, _rect(x-10, y-10, x+10, y+10)]
                     for name in self.route['pins'] for _, layer, x, y in (self.route['nodes'][name],)},
        }
        self.nominal_r = [_rule('metal1', 'sheet_res_ohm_sq') * 10, _rule('via1', 'res_per_cut_ohm') / 2,
                          _rule('metal2', 'sheet_res_ohm_sq') * 10, _rule('metal2', 'sheet_res_ohm_sq') * 20]
        self.flat = {'run': run_id, 'tool_lock': _sha(LOCK_BYTES), 'exit_code': 0,
                     'resistors': [[*edge, float(value)] for edge, value in
                                   zip((EDGE_A, EDGE_VIA, EDGE_UPPER, EDGE_B), self.nominal_r)],
                     'ground': [[NET_A, 3], [NET_B, 2]], 'mutual': [[NET_A, NET_B, 4]]}
        self.coupons = {'run': run_id, 'tool_lock': _sha(LOCK_BYTES), 'exit_code': 0, 'corners': {}}
        self.spefs = {}
        for corner, spec in self.policy['corners'].items():
            sheet, via_factor, cap = (Decimal(str(spec[key])) for key in ('sheet', 'via', 'cap'))
            self.coupons['corners'][corner] = {
                'straight': {layer: [100, 1000, 1, float(1 + _rule(layer, 'sheet_res_ohm_sq') * 10 * sheet)]
                             for layer in LAYERS},
                'cuts': {cut: [2, float(_rule(cut, 'res_per_cut_ohm') * via_factor),
                               float(_rule(cut, 'res_per_cut_ohm') * via_factor / 2)] for cut in CUTS},
                'coupling': [float(2*cap), float(Decimal('3.5')*cap), float(Decimal('0.7')*cap)],
                'transition': [LAYERS[:], 100],
            }
            r = [value * factor for value, factor in zip(self.nominal_r, (sheet, via_factor, sheet, sheet))]
            self.spefs[corner] = self._spef(r, cap)

    def _spef(self, r, c):
        return f'''*SPEF "IEEE 1481-1998"
*DESIGN "controller"
*DATE "{self.run_id}"
*DESIGN_FLOW "ROUTED_LAYOUT_RC" "PIN_CAP NONE"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*C_UNIT 1 FF
*R_UNIT 1 OHM
*NAME_MAP
*1 {NET_A}
*2 {NET_B}
*3 u_mem
*PORTS
din I
*D_NET *1 {7*c}
*CONN
*P din I
*I *3:D[0] I *D RAM
*CAP
1 din {c}
2 *1:2 0
3 *3:D[0] {2*c}
4 *1:2 *3:D[1] {4*c}
*RES
1 din *1:1 {r[0]}
2 *1:1 *1:2 {r[1]}
3 *1:2 *3:D[0] {r[2]}
*END
*D_NET *2 {2*c}
*CONN
*I u_drv:Q O *D BUF
*I *3:D[1] I *D RAM
*CAP
1 u_drv:Q {c}
2 *3:D[1] {c}
*RES
1 u_drv:Q *3:D[1] {r[3]}
*END
'''.encode()

    def bundle(self):
        reports = {name: _encode(record) for name, record in
                   zip(REPORTS, (self.route, self.masks, self.flat, self.coupons))}
        installed = {POLICY: _encode(self.policy), RULES: self.rules}
        files = {str(ROOT / TOOL_LOCK): self.lock_bytes,
                 **{str(self.kit / name): data for name, data in installed.items()},
                 **{str(RUN / name): data for name, data in reports.items()}}
        for corner in CORNERS:
            spef = self.spefs[corner]
            files[str(RUN / corner / 'routed.spef')] = spef
            receipt = {'run': self.run_id, 'corner': corner, 'mode': 'routed-layout',
                       'exit_code': 0, 'tool_lock': _sha(LOCK_BYTES), 'spef': _sha(spef),
                       'installed': {name: _sha(data) for name, data in installed.items()},
                       'inputs': {name: _sha(data) for name, data in reports.items()}}
            override = self.receipts.get(corner, {})
            files[str(RUN / corner / 'extraction.json')] = (override if type(override) is bytes
                                                          else _encode({**receipt, **override}))
        return RoutedRcBundle(TOP, str(self.kit), str(RUN), self.run_id, files,
                              {key: _sha(data) for key, data in files.items()})


def _edit(bundle, path, data, *, pin=False):
    key = str(path)
    pins = {**bundle.pins, key: _sha(data)} if pin else bundle.pins
    return replace(bundle, files={**bundle.files, key: data}, pins=pins)


def _drop(bundle, path):
    key = str(path)
    return replace(bundle, files={k: v for k, v in bundle.files.items() if k != key},
                   pins={k: v for k, v in bundle.pins.items() if k != key})


def _move(bundle, source, target):
    return _edit(_drop(bundle, source), target, bundle.files[str(source)], pin=True)


def _rewrite_spef(bundle, corner, data):
    path = RUN / corner / 'extraction.json'
    receipt = json.loads(bundle.files[str(path)])
    receipt['spef'] = _sha(data)
    bundle = _edit(bundle, RUN / corner / 'routed.spef', data)
    return _edit(bundle, path, _encode(receipt))


def _bridge(fixture):
    fixture.masks['metal']['metal2'].append(_rect(1430, 50, 1480, 450))


def _swap_bus(fixture):
    fixture.masks['pins'][PIN_A], fixture.masks['pins'][PIN_B] = (
        fixture.masks['pins'][PIN_B], fixture.masks['pins'][PIN_A])


def _spef_edit(fixture, before, after, corner='typ'):
    old = fixture.spefs[corner]
    if before not in old:
        raise AssertionError(f'fixture SPEF missing {before!r}')
    fixture.spefs[corner] = old.replace(before, after, 1)


class RoutedRcContractTests(unittest.TestCase):
    def assert_verdict(self, bundle, status, diagnostic):
        actual = verify(bundle)
        self.assertEqual(actual.status, status, actual.diagnostic)
        self.assertIn(diagnostic, actual.diagnostic)

    def test_clean_pass_and_restoration(self):
        fixture = _Fixture()
        original = fixture.bundle()
        self.assert_verdict(original, 0, 'routed RC contract passed')
        removed = fixture.masks['via_children'].pop('to_sink')
        self.assert_verdict(fixture.bundle(), 1, 'layout connectivity: disconnected net')
        fixture.masks['via_children']['to_sink'] = removed
        self.assertEqual(original, fixture.bundle())
        self.assert_verdict(fixture.bundle(), 0, 'routed RC contract passed')

    def test_geometry_controls(self):
        def disconnected_route(f):
            f.route['vias'].clear()
            f.route['via_children'].clear()

        def moved_via_child(f):
            f.masks['via_children']['to_sink'][1][0] += 1

        def different_enclosure(f):
            f.masks['via_children']['to_sink'][2]['metal1'][0][0][0] -= 1
            f.masks['via_children']['to_sink'][2]['metal1'][0][3][0] -= 1

        controls = (
            ('sole via', lambda f: f.masks['via_children'].clear(), 'layout connectivity: disconnected net'),
            ('bridge', _bridge, 'layout connectivity: separate nets bridged'),
            ('bus mapping', _swap_bus, 'endpoint mapping: wrong landing'),
            ('route connectivity', disconnected_route, 'route connectivity: disconnected net'),
            ('non-Manhattan', lambda f: f.masks['metal']['metal1'][0][0].__setitem__(0, -69),
             'non-Manhattan mask polygon'),
            ('simple diagonal ring', lambda f: f.masks['metal']['metal1'].append(
                [[0, 0], [10, 10], [8, 10], [0, 2]]), 'non-Manhattan mask polygon'),
            ('non-Manhattan centerline', lambda f: f.route['nodes']['din'].__setitem__(3, 1),
             'non-Manhattan route segment'),
            ('child transform', moved_via_child, 'via child geometry: masks differ'),
            ('child enclosure', different_enclosure, 'via child geometry: masks differ'),
            ('child cut size', lambda f: f.masks['via_children']['to_sink'][2]['via1'].__setitem__(
                0, _rect(-50, -32, 14, 33)), 'via child geometry: masks differ'),
            ('route mask', lambda f: f.masks['metal']['metal1'].append(_rect(-80, -50, -60, 50)),
             'route-to-GDS metal masks differ'),
            ('standard-cell pin', lambda f: f.masks['pins']['u_drv:Q'].__setitem__(1, _rect(0, 0, 10, 10)),
             'standard-cell route pin: wrong landing'),
            ('missing pin', lambda f: f.masks['pins'].pop(PIN_A), 'endpoint mapping: GDS and logical pin'),
            ('pin touches two nets', lambda f: f.masks['pins'][PIN_A].__setitem__(1, _rect(2790, -10, 2810, 510)),
             'endpoint mapping: pin contacts the wrong conductor'),
        )
        for name, change, diagnostic in controls:
            with self.subTest(control=name):
                fixture = _Fixture()
                change(fixture)
                self.assert_verdict(fixture.bundle(), 1, diagnostic)

    def test_same_layer_bus_pin_contact(self):
        short = 'layout connectivity: separate nets bridged by pin contact'
        for top, status in ((249, 0), (250, 1), (260, 1)):
            with self.subTest(first_pin_top=top):
                fixture = _Fixture()
                fixture.masks['pins'][PIN_A][1] = _rect(2790, -10, 2810, top)
                fixture.masks['pins'][PIN_B][1] = _rect(2790, 250, 2810, 510)
                self.assert_verdict(fixture.bundle(), status, short if status else 'contract passed')

    def test_polygon_order_and_fracture_are_irrelevant(self):
        fixture = _Fixture()
        fixture.masks['metal']['metal1'] = [_rect(-70, -70, 0, 70)[::-1], _rect(0, -70, 1400, 70)]
        fixture.masks['via_children']['to_sink'][2]['via1'][0].insert(2, [15, 0])
        self.assert_verdict(fixture.bundle(), 0, 'routed RC contract passed')

    def test_duplicate_metal_segment_cannot_add_parallel_resistor(self):
        fixture = _Fixture()
        fixture.route['segments']['copy'] = fixture.route['segments']['b'][:]
        fixture.flat['resistors'].append(fixture.flat['resistors'][-1][:])
        for corner in CORNERS:
            row = b'1 u_drv:Q *3:D[1] '
            amount = fixture.spefs[corner].split(row, 1)[1].splitlines()[0]
            original = row + amount + b'\n'
            parallel = b'2 u_drv:Q *3:D[1] ' + amount + b'\n'
            _spef_edit(fixture, original, original + parallel, corner)
        self.assert_verdict(fixture.bundle(), 1, 'overlapping same-layer route segments')

        _spef_edit(fixture, b'din I\n*D_NET', b'din I\ndin I\n*D_NET')
        self.assert_verdict(fixture.bundle(), 2, 'typ routed.spef: duplicate SPEF port')

    def test_split_metal_spans_may_abut_but_must_not_overlap(self):
        controls = ((False, 0, 'routed RC contract passed'), (True, 1, 'overlapping same-layer route segments'))
        for keep_full, status, diagnostic in controls:
            with self.subTest(keep_full=keep_full):
                fixture = _Fixture()
                middle = f'{NET_B}:1'
                fixture.route['nodes'][middle] = [NET_B, 'metal2', 1400, 500]
                fixture.route['segments']['b_left'] = [EDGE_B[0], middle, 140, 70, 70]
                fixture.route['segments']['b_right'] = [middle, EDGE_B[1], 140, 70, 70]
                if not keep_full:
                    del fixture.route['segments']['b']
                    fixture.flat['resistors'].pop()
                half = fixture.nominal_r[-1] / 2
                fixture.flat['resistors'].extend([[EDGE_B[0], middle, float(half)], [middle, EDGE_B[1], float(half)]])
                for corner in CORNERS:
                    sheet = Decimal(str(fixture.policy['corners'][corner]['sheet']))
                    full_row = f'1 u_drv:Q *3:D[1] {half * 2 * sheet}\n'.encode()
                    split_rows = f'2 u_drv:Q *2:1 {half * sheet}\n3 *2:1 *3:D[1] {half * sheet}\n'.encode()
                    _spef_edit(fixture, full_row, (full_row if keep_full else b'') + split_rows, corner)
                self.assert_verdict(fixture.bundle(), status, diagnostic)

    def test_parallel_via_cuts_must_be_physically_distinct(self):
        fixture = _Fixture()
        fixture.route['vias']['copy'] = EDGE_VIA[:]
        for children in (fixture.route['via_children'], fixture.masks['via_children']):
            children['copy'] = deepcopy(children['to_sink'])
        fixture.flat['resistors'].append(fixture.flat['resistors'][1][:])
        for corner in CORNERS:
            prefix, suffix = b'2 *1:1 *1:2 ', b'3 *1:2 *3:D[0]'
            amount = fixture.spefs[corner].split(prefix, 1)[1].splitlines()[0]
            _spef_edit(fixture, suffix, b'4 *1:1 *1:2 ' + amount + b'\n' + suffix, corner)
        self.assert_verdict(fixture.bundle(), 1, 'via child geometry: overlapping cuts')

        # The same child-local cuts become separate physical cuts when placed
        # elsewhere on the two conductors.
        lower, upper = f'{NET_A}:4', f'{NET_A}:5'
        fixture.route['nodes'][lower] = [NET_A, 'metal1', 1120, 0]
        fixture.route['nodes'][upper] = [NET_A, 'metal2', 1120, 0]
        fixture.route['vias']['copy'] = [lower, upper]
        for children in (fixture.route['via_children'], fixture.masks['via_children']):
            children['copy'][1][0] = 1120
        fixture.route['segments']['a'][1] = lower
        fixture.route['segments']['tap_lower'] = [lower, NODE_A, 140, 0, 0]
        fixture.route['segments']['tap_upper'] = [upper, NODE_B, 140, 0, 0]
        fixture.masks['metal']['metal2'][0] = _rect(1120, -70, 2870, 70)
        r_first = _rule('metal1', 'sheet_res_ohm_sq') * 8
        r_lower = _rule('metal1', 'sheet_res_ohm_sq') * 2
        r_upper = _rule('metal2', 'sheet_res_ohm_sq') * 2
        fixture.flat['resistors'][0] = ['din', lower, float(r_first)]
        fixture.flat['resistors'][-1] = [lower, upper, float(fixture.nominal_r[1])]
        fixture.flat['resistors'].extend([[lower, NODE_A, float(r_lower)], [upper, NODE_B, float(r_upper)]])
        for corner in CORNERS:
            sheet = Decimal(str(fixture.policy['corners'][corner]['sheet']))
            original = fixture.nominal_r[0] * sheet
            _spef_edit(fixture, f'1 din *1:1 {original}\n'.encode(), f'1 din *1:4 {r_first * sheet}\n'.encode(), corner)
            _spef_edit(fixture, b'4 *1:1 *1:2 ', b'4 *1:4 *1:5 ', corner)
            extra = f'5 *1:1 *1:4 {r_lower * sheet}\n6 *1:2 *1:5 {r_upper * sheet}\n'.encode()
            _spef_edit(fixture, b'*END\n', extra + b'*END\n', corner)
        self.assert_verdict(fixture.bundle(), 0, 'routed RC contract passed')

        # Moving the local masks back onto the original cuts reintroduces the
        # collision even though the two children have different origins.
        for children in (fixture.route['via_children'], fixture.masks['via_children']):
            for rings in children['copy'][2].values():
                for ring in rings:
                    for point in ring:
                        point[0] += 280
        self.assert_verdict(fixture.bundle(), 1, 'via child geometry: overlapping cuts')

    def test_aliased_port_declaration_and_terminal(self):
        fixture = _Fixture()
        _spef_edit(fixture, b'*PORTS\ndin I', b'*4 din\n*PORTS\n*4 I')
        _spef_edit(fixture, b'*P din I', b'*P *4 I')
        self.assert_verdict(fixture.bundle(), 0, 'routed RC contract passed')
        _spef_edit(fixture, b'*4 I\n*D_NET', b'*4 I\ndin I\n*D_NET')
        self.assert_verdict(fixture.bundle(), 2, 'duplicate SPEF port')

    def test_wire_spef_controls(self):
        controls = (
            ('cut factor twice', b'2 *1:1 *1:2 1.5', b'2 *1:1 *1:2 0.75', 'low',
             'cut resistance factor differs'),
            ('sheet factor', b'1 din *1:1 3.80\n', b'1 din *1:1 3.9\n', 'typ',
             'sheet resistance factor differs'),
            ('C factor', b'1 din 0.7', b'1 din 0.49', 'low', 'ground capacitance factor'),
            ('known neighbor suppressed', b'4 *1:2 *3:D[1] 4\n', b'', 'typ', 'coupling inventory or factor'),
            ('master resistance', b'3 *1:2 *3:D[0] 2.50\n', b'3 *1:2 u_mem:inside 2.50\n', 'typ',
             'intra-master or foreign node'),
            ('master capacitance', b'3 *3:D[0] 2', b'3 u_mem:inside 2', 'typ',
             'intra-master or foreign node'),
            ('extra same-net resistor', b'3 *1:2 *3:D[0] 2.50\n', b'3 *1:2 *3:D[0] 2.50\n4 din *3:D[0] 1\n',
             'typ', 'SPEF connectivity or intra-master resistance topology'),
            ('open SPEF', b'2 *1:1 *1:2 3\n', b'', 'typ', 'SPEF connectivity'),
            ('wrong master', b'*I *3:D[0] I *D RAM', b'*I *3:D[0] I *D OTHER', 'typ', 'SPEF endpoint mapping'),
            ('port direction', b'din I\n', b'din O\n', 'typ', 'SPEF port declarations differ from route'),
            ('missing port', b'din I\n', b'', 'typ', 'SPEF port declarations differ from route'),
            ('total', b'*D_NET *1 7\n', b'*D_NET *1 9\n', 'typ', 'SPEF reported capacitance total'),
            ('zero term', b'2 *1:2 0', b'2 *1:2 0.000000000000000001', 'typ', 'ground capacitance factor'),
        )
        for name, before, after, corner, diagnostic in controls:
            with self.subTest(control=name):
                fixture = _Fixture()
                _spef_edit(fixture, before, after, corner)
                self.assert_verdict(fixture.bundle(), 1, diagnostic)

    def test_cut_coupons_use_layer_resistance_corner_factor_and_count(self):
        def scale_low_twice(f):
            for row in f.coupons['corners']['low']['cuts'].values():
                row[1:] = [value * 0.5 for value in row[1:]]

        def transpose_cuts(f):
            low, high = (f.coupons['corners'][corner] for corner in ('low', 'high'))
            low['cuts'], high['cuts'] = high['cuts'], low['cuts']

        def use_typ_cuts(f):
            for corner in ('low', 'high'):
                f.coupons['corners'][corner]['cuts'] = deepcopy(f.coupons['corners']['typ']['cuts'])

        def swap_layers(f):
            cuts = f.coupons['corners']['typ']['cuts']
            cuts['via1'], cuts['via9'] = cuts['via9'], cuts['via1']

        controls = (
            (scale_low_twice, 'low: single-cut resistance factor differs on via1'),
            (transpose_cuts, 'low: single-cut resistance factor differs on via1'),
            (use_typ_cuts, 'low: single-cut resistance factor differs on via1'),
            (swap_layers, 'typ: single-cut resistance factor differs on via1'),
            (lambda f: f.coupons['corners']['typ']['cuts'].__setitem__('via1', [4, 6, 5.994]),
             'typ: parallel-cut resistance scaling differs on via1'),
        )
        for change, diagnostic in controls:
            with self.subTest(control=change):
                fixture = _Fixture()
                change(fixture)
                self.assert_verdict(fixture.bundle(), 1, diagnostic)

    def test_cut_coupon_inclusive_parallel_tolerance(self):
        for parallel, status in ((1.4999999985, 0), (1.5000000015, 0), (1.500000001500001, 1)):
            with self.subTest(parallel=parallel):
                fixture = _Fixture()
                fixture.coupons['corners']['typ']['cuts']['via1'] = [4, 6, parallel]
                diagnostic = 'typ: parallel-cut resistance scaling differs on via1' if status else 'contract passed'
                self.assert_verdict(fixture.bundle(), status, diagnostic)

    def test_flat_and_coupon_controls(self):
        controls = (
            ('flat resistance', lambda f: f.flat['resistors'][3].__setitem__(2, 5.000000006),
             'flat CLI mismatch: resistance'),
            ('flat ground', lambda f: f.flat['ground'][0].__setitem__(1, 3.1), 'flat CLI mismatch: ground C'),
            ('flat mutual', lambda f: f.flat['mutual'][0].__setitem__(2, 4.01), 'flat CLI mismatch: mutual C'),
            ('straight extension', lambda f: f.coupons['corners']['typ']['straight']['metal1'].__setitem__(
                3, 4.838000000001), 'straight-extension delta R out of band on metal1'),
            ('parallel cut', lambda f: f.coupons['corners']['typ']['cuts']['via1'].__setitem__(2, 6),
             'parallel-cut resistance did not decrease on via1'),
            ('coupling delta', lambda f: f.coupons['corners']['typ']['coupling'].__setitem__(1, 4.000000000001),
             'coupled extension delta C out of band'),
            ('full shield', lambda f: f.coupons['corners']['typ']['coupling'].__setitem__(2, 3.5),
             'shield did not reduce direct coupling into band'),
            ('shield limit', lambda f: f.coupons['corners']['typ']['coupling'].__setitem__(2, 1.750000000001),
             'shield did not reduce direct coupling into band'),
            ('transition inventory', lambda f: f.coupons['corners']['typ']['transition'][0].pop(),
             'longest layer transition differs'),
            ('transition band', lambda f: f.coupons['corners']['typ']['transition'].__setitem__(1, 120.00000000001),
             'longest layer transition differs'),
        )
        for name, change, diagnostic in controls:
            with self.subTest(control=name):
                fixture = _Fixture()
                change(fixture)
                self.assert_verdict(fixture.bundle(), 1, diagnostic)

    def test_inclusive_boundaries(self):
        for r, straight, c_long, shield, transition in (
                (b'4.999999995', 4.762, 3, 0, 80),
                (b'5.000000005', 4.838, 4, 2, 120)):
            with self.subTest(resistance=r):
                fixture = _Fixture()
                _spef_edit(fixture, b'1 u_drv:Q *3:D[1] 5.00', b'1 u_drv:Q *3:D[1] ' + r)
                coupon = fixture.coupons['corners']['typ']
                coupon['straight']['metal1'][3] = straight
                coupon['coupling'][1:] = [c_long, shield]
                coupon['transition'][1] = transition
                self.assert_verdict(fixture.bundle(), 0, 'routed RC contract passed')

    def test_flat_zero_requires_exact_zero(self):
        fixture = _Fixture()
        fixture.route['ground'][3][1] = fixture.route['ground'][4][1] = 0
        fixture.flat['ground'][1][1] = 0
        for corner, amount in zip(CORNERS, (b'0.7', b'1', b'1.3')):
            total = str(2*Decimal(amount.decode())).encode()
            _spef_edit(fixture, b'*D_NET *2 ' + total, b'*D_NET *2 0', corner)
            _spef_edit(fixture, b'1 u_drv:Q ' + amount, b'1 u_drv:Q 0', corner)
            _spef_edit(fixture, b'2 *3:D[1] ' + amount, b'2 *3:D[1] 0', corner)
        self.assert_verdict(fixture.bundle(), 0, 'routed RC contract passed')
        fixture.flat['ground'][1][1] = 1e-30
        self.assert_verdict(fixture.bundle(), 1, 'flat CLI mismatch: ground C')

    def test_spef_units_and_reciprocal_coupling_rows(self):
        fixture = _Fixture()
        _spef_edit(fixture, b'*C_UNIT 1 FF', b'*C_UNIT 0.001 PF')
        _spef_edit(fixture, b'*R_UNIT 1 OHM', b'*R_UNIT 0.001 KOHM')
        _spef_edit(fixture, b'*D_NET *2 2\n', b'*D_NET *2 6\n')
        _spef_edit(fixture, b'2 *3:D[1] 1\n', b'2 *3:D[1] 1\n3 *3:D[1] *1:2 4\n')
        self.assert_verdict(fixture.bundle(), 0, 'routed RC contract passed')
        _spef_edit(fixture, b'3 *3:D[1] *1:2 4\n', b'3 *3:D[1] *1:2 4.5\n')
        self.assert_verdict(fixture.bundle(), 1, 'coupling entries disagree')

    def test_substitution_path_tool_and_receipt_controls(self):
        def change_receipt(bundle, at='high', **changes):
            path = RUN / at / 'extraction.json'
            return _edit(bundle, path, _encode({**json.loads(bundle.files[str(path)]), **changes}), pin=True)

        def conflict(bundle):
            path = RUN / 'high/extraction.json'
            installed = json.loads(bundle.files[str(path)])['installed']
            return change_receipt(bundle, installed={**installed, POLICY: 'f'*64})

        def wrong_installation(bundle):
            for corner in CORNERS:
                path = RUN / corner / 'extraction.json'
                installed = json.loads(bundle.files[str(path)])['installed']
                bundle = change_receipt(bundle, corner, installed={**installed, POLICY: 'f'*64})
            return bundle

        def installed_collision(bundle):
            path = RUN / 'high/extraction.json'
            installed = json.loads(bundle.files[str(path)])['installed']
            return change_receipt(bundle, installed={**installed, POLICY + '/nested': 'f'*64})

        def missing_installed_input(bundle):
            path = RUN / 'high/extraction.json'
            installed = json.loads(bundle.files[str(path)])['installed']
            del installed[POLICY]
            return change_receipt(bundle, installed=installed)

        controls = (
            ('nominal filename', lambda b: _move(b, RUN / 'typ/routed.spef', RUN / 'typ/nominal.spef'),
             'nominal.spef substitution'),
            ('placement receipt', lambda b: change_receipt(b, mode='placement'), 'placement-RC substitution'),
            ('installed policy', lambda b: _drop(b, KIT / POLICY), 'missing installed policy'),
            ('installed PEX rules', lambda b: _drop(b, KIT / RULES), 'missing installed PEX rules'),
            ('inside checkout', lambda b: replace(b, kit=str(ROOT / 'installed')), 'relocated kit inside checkout'),
            ('run inside kit', lambda b: replace(b, run_dir=str(KIT / 'run')), 'overlapping evidence roots'),
            ('snapshot collision', lambda b: _edit(b, KIT / POLICY / 'nested', b'{}', pin=True),
             'ancestor/descendant path collision'),
            ('receipt collision', installed_collision, 'ancestor/descendant path collision'),
            ('digest conflict', conflict, 'conflicting installed-path digests'),
            ('incomplete installed inventory', missing_installed_input, 'installed input inventory mismatch'),
            ('incorrect installed digest', wrong_installation, 'installed input digest mismatch'),
            ('receipt lock', lambda b: change_receipt(b, tool_lock='f'*64), 'high extraction receipt: wrong tool lock'),
            ('wrong lock bytes', lambda b: _edit(b, ROOT / TOOL_LOCK, b'{"fake":true}'), 'wrong tool lock'),
            ('nonzero extraction exit', lambda b: change_receipt(b, exit_code=1), 'nonzero tool exit code'),
            ('wrong receipt corner', lambda b: change_receipt(b, corner='typ'),
             'high extraction receipt: wrong corner'),
            ('wrong input hash', lambda b: change_receipt(b, inputs={}), 'wrong input digests'),
            ('wrong SPEF hash', lambda b: change_receipt(b, spef='a'*64), 'wrong SPEF digest'),
            ('bad pin digest', lambda b: replace(b, pins={**b.pins, str(KIT / POLICY): 'short'}),
             'recipient pin: invalid SHA-256'),
            ('missing SPEF', lambda b: _drop(b, RUN / 'low/routed.spef'), 'missing routed evidence file'),
            ('invalid path', lambda b: replace(b, checkout=''), 'checkout: invalid path'),
            ('noncanonical path', lambda b: _edit(b, f'{KIT}/../wire', b'{}', pin=True), 'noncanonical path'),
            ('unexpected path', lambda b: _edit(b, RUN / 'unrelated.json', b'{}', pin=True),
             'unexpected evidence path'),
            ('missing pin', lambda b: replace(b, pins={k: v for k, v in b.pins.items() if k != str(KIT / POLICY)}),
             'recipient pin inventory differs'),
        )
        for name, change, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(control=name, paired=paired):
                    fixture = _Fixture()
                    if paired:
                        _bridge(fixture)
                    self.assert_verdict(change(fixture.bundle()), 2, diagnostic)

    def test_donor_and_transposed_reports_refused_with_recipient_pins_fixed(self):
        donor = _Fixture('donor').bundle()

        def swap_coupon(bundle):
            path = RUN / 'coupons.json'
            data = donor.files[str(path)]
            # Rebuild the dependent receipt hashes as a donor can do.
            bundle = _edit(bundle, path, data)
            for corner in CORNERS:
                receipt_path = RUN / corner / 'extraction.json'
                receipt = json.loads(bundle.files[str(receipt_path)])
                receipt['inputs']['coupons.json'] = _sha(data)
                bundle = _edit(bundle, receipt_path, _encode(receipt))
            return bundle

        def swap_receipt(bundle):
            path = RUN / 'high/extraction.json'
            # Even if the donor's receipt is rewritten for this run, the original
            # bytes (including field order) were independently pinned.
            report = json.loads(donor.files[str(path)])
            original = json.loads(bundle.files[str(path)])
            report.update(original)
            return _edit(bundle, path, json.dumps(report, indent=1).encode())

        def transpose(bundle):
            low = bundle.files[str(RUN / 'low/routed.spef')]
            high = bundle.files[str(RUN / 'high/routed.spef')]
            return _rewrite_spef(_rewrite_spef(bundle, 'low', high), 'high', low)

        path = RUN / 'high/extraction.json'
        controls = (
            ('SPEF', lambda b: _rewrite_spef(b, 'low', donor.files[str(RUN / 'low/routed.spef')]),
             'low/routed.spef: recipient digest mismatch'),
            ('receipt', lambda b: _edit(b, path, donor.files[str(path)]), 'wrong recipient run'),
            ('rewritten receipt', swap_receipt, 'high/extraction.json: recipient digest mismatch'),
            ('coupon', swap_coupon, 'coupons.json: recipient digest mismatch'),
            ('transposed corners', transpose, 'low/routed.spef: recipient digest mismatch'),
        )
        for name, change, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(control=name, paired=paired):
                    fixture = _Fixture()
                    if paired:
                        _bridge(fixture)
                    before = fixture.bundle()
                    after = change(before)
                    self.assertEqual(before.pins, after.pins)
                    self.assert_verdict(after, 2, diagnostic)

    def test_duplicate_corner_refused_even_with_matching_recipient_pins(self):
        for source in CORNERS:
            for target in CORNERS:
                if source == target:
                    continue
                for paired in (False, True):
                    with self.subTest(source=source, target=target, paired=paired):
                        fixture = _Fixture()
                        if paired:
                            _bridge(fixture)
                        fixture.spefs[target] = fixture.spefs[source]
                        self.assert_verdict(fixture.bundle(), 2, 'duplicate corner SPEF evidence')

    def test_untrusted_document_controls_preempt_physics(self):
        controls = (
            ('empty JSON report', 'coupons', b'{}', 'coupon report: report: expected object'),
            ('empty bytes', 'coupons', b'', 'coupons.json: missing or oversized bytes'),
            ('missing field', 'route', b'{"nodes":{}}', 'route inventory: invalid fields'),
            ('malformed JSON', 'coupons', b'{"x":]}', 'coupon report: malformed JSON'),
            ('balanced malformed JSON', 'coupons', b'{"x":}', 'coupon report: malformed JSON'),
            ('NaN', 'coupons', b'{"x":NaN}', 'non-finite JSON number'),
            ('infinity', 'coupons', b'{"x":Infinity}', 'non-finite JSON number'),
            ('exponent overflow', 'coupons', b'{"x":1e9999999}', 'invalid JSON number'),
            ('exponent representation', 'coupons', b'{"x":1e9999999999999999999999}', 'numeric exponent out of range'),
            ('oversized integer', 'coupons', b'{"x":1' + b'0'*4400 + b'}', 'oversized JSON integer'),
            ('nested arrays', 'coupons', b'{"x":' + b'['*12001 + b'0' + b']'*12001 + b'}', 'JSON nesting limit'),
            ('duplicates', 'coupons', b'{"x":1,"\\u0078":2}', 'duplicate JSON key'),
            ('not UTF-8', 'coupons', b'\xff', 'coupon report: invalid UTF-8'),
            ('escaped quotes', 'coupons', b'{"x":"' + b'\\"'*32769, 'malformed JSON string'),
            ('schema kind', 'policy', b'{"schema_version":true,"layers":[],"corners":{},"coupons":{}}',
             'policy version: invalid integer'),
            ('exit kind', 'coupons', _encode({**_Fixture().coupons, 'exit_code': False}),
             'coupon report exit code: invalid integer'),
            ('flat exit', 'flat', _encode({**_Fixture().flat, 'exit_code': 4}), 'flat CLI report: nonzero tool exit'),
            ('coupon exit', 'coupons', _encode({**_Fixture().coupons, 'exit_code': 4}),
             'coupon report: nonzero tool exit'),
        )
        for name, field, data, diagnostic in controls:
            with self.subTest(control=name):
                fixture = _Fixture()
                _bridge(fixture)
                setattr(fixture, field, data)
                start = monotonic()
                self.assert_verdict(fixture.bundle(), 2, diagnostic)
                if name == 'escaped quotes':
                    self.assertLess(monotonic() - start, 1)

    def test_uninitialized_and_malformed_bundle_controls(self):
        self.assert_verdict(None, 2, 'invalid or uninitialized bundle')
        self.assert_verdict(object.__new__(RoutedRcBundle), 2, 'invalid or uninitialized bundle')
        fixture = _Fixture()
        _bridge(fixture)
        original = fixture.bundle()
        incomplete = object.__new__(RoutedRcBundle)
        for field in ('checkout', 'kit', 'run_dir', 'files', 'pins'):
            object.__setattr__(incomplete, field, getattr(original, field))
        self.assert_verdict(incomplete, 2, 'invalid or uninitialized bundle')
        path = str(RUN / 'coupons.json')
        for value in (10**4400, object.__new__(RoutedRcBundle), False, float('nan')):
            with self.subTest(kind=type(value).__name__):
                self.assert_verdict(replace(original, files={**original.files, path: value}), 2,
                                    'coupons.json: missing or oversized bytes')

    def test_resolved_path_refusals_preempt_physics(self):
        fixture = _Fixture()
        _bridge(fixture)
        bundle = fixture.bundle()
        resolve = Path.resolve

        def resolve_kit(path, *args, **kwargs):
            return ROOT / 'installed' if path == KIT else resolve(path, *args, **kwargs)

        with patch.object(Path, 'resolve', autospec=True, side_effect=resolve_kit):
            self.assert_verdict(bundle, 2, 'installed kit: noncanonical resolved path')
        with patch.object(Path, 'resolve', side_effect=OSError):
            self.assert_verdict(bundle, 2, 'checkout: cannot resolve path')

    def test_spef_refusals_preempt_physics(self):
        controls = (
            (b'ROUTED_LAYOUT_RC', b'PLACEMENT_RC', 'placement-RC substitution'),
            (b'PIN_CAP NONE', b'PIN_CAP INCLUDED', 'included pin capacitance declaration'),
            (b'*DESIGN "controller"', b'*DESIGN "other"', 'wrong SPEF design'),
            (b'*SPEF "IEEE 1481-1998"', b'*SPEF "other"', 'missing or invalid SPEF version'),
            (b'*DATE "recipient"', b'*DATE "recipient', 'invalid SPEF quoted header'),
            (b'*C_UNIT 1 FF', b'*C_UNIT 1 J', 'invalid SPEF unit'),
            (b'*R_UNIT 1 OHM', b'*R_UNIT 0 OHM', 'invalid SPEF scale'),
            (b'*R_UNIT 1 OHM', b'*R_UNIT 1 OHM\n*R_UNIT 1 OHM', 'invalid SPEF header'),
            (b'*I *3:D[0] I *D RAM', b'*I *3:D[0] I', 'invalid connection'),
            (b'*I *3:D[0]', b'*I *8:D[0]', 'unknown SPEF alias'),
            (b'2 *1:2 0', b'1 *1:2 0', 'duplicate or invalid RC index'),
            (b'2 *1:2 0', b'2 din 0', 'duplicate capacitor'),
            (b'2 *1:2 0', b'2 *1:2 NaN', 'invalid numeric token'),
            (b'2 *1:2 0', b'2 *1:2 -1', 'SPEF amount: invalid quantity'),
            (b'*END\n*D_NET', b'*D_NET', 'invalid net header'),
            (b'*NAME_MAP\n', b'*NAME_MAP\n*0 bad\n*0 also_bad\n', 'invalid SPEF alias'),
            (b'din I\n*D_NET', b'din X\n*D_NET', 'invalid SPEF port'),
            (b'din I\n*D_NET', b'din I\ndin I\n*D_NET', 'duplicate SPEF port'),
            (b'*P din I\n', b'*P din I\n*P din I\n', 'duplicate terminal'),
            (b'*D_NET *2 ', b'*D_NET *1 ', 'duplicate net'),
            (b'*CONN\n*P', b'*CONN extra\n*P', 'unexpected *CONN section'),
            (b'2 *1:2 0', b'index *1:2 0', 'invalid RC row'),
            (b'*NAME_MAP\n', b'*NAME_MAP\n*NAME_MAP\n', 'invalid *NAME_MAP section'),
            (b'*END\n*D_NET', b'*END\nignored\n*D_NET', 'unexpected SPEF record'),
        )
        for before, after, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(control=diagnostic, paired=paired):
                    fixture = _Fixture()
                    if paired:
                        _bridge(fixture)
                    _spef_edit(fixture, before, after, 'high')
                    self.assert_verdict(fixture.bundle(), 2, diagnostic)

        fixture = _Fixture()
        _bridge(fixture)
        fixture.spefs['high'] = fixture.spefs['high'].removesuffix(b'*END\n')
        self.assert_verdict(fixture.bundle(), 2, 'incomplete SPEF')

    def test_schema_refusals_preempt_physics(self):
        def bad_ring(f):
            f.masks['metal']['metal1'].append(
                [[-10, -10], [10, -10], [10, 10], [0, 10], [0, -20], [-10, -20]])

        def diagonal_bow_tie(f):
            f.masks['metal']['metal1'].append([[0, 0], [20, 20], [0, 20], [20, 0]])

        def net_has_no_pins(f):
            del f.route['pins']['u_drv:Q']
            del f.route['pins'][PIN_B]

        controls = (
            (lambda f: f.route['nodes']['din'].pop(), 'route node: invalid array'),
            (lambda f: f.route['nodes']['din'].__setitem__(0, ''), 'route net: invalid name'),
            (lambda f: f.route['nodes']['din'].__setitem__(2, True), 'route x: invalid integer'),
            (lambda f: f.route['nodes']['din'].__setitem__(1, 'unknown'), 'route node: unknown metal layer'),
            (lambda f: f.route['segments']['a'].__setitem__(2, False), 'segment width: invalid integer'),
            (lambda f: f.route['segments']['a'].__setitem__(1, 'unknown'), 'route segment: invalid node reference'),
            (lambda f: f.route['pins']['din'].__setitem__(0, 'other'), 'route pin: invalid endpoint'),
            (lambda f: f.route['pins']['din'].__setitem__(2, 'BUF'), 'route port: unexpected master'),
            (net_has_no_pins, 'route net missing logical endpoints'),
            (lambda f: f.route['vias']['to_sink'].__setitem__(1, 'unknown'), 'route via: invalid node reference'),
            (lambda f: f.route['via_children'].clear(), 'route via child inventory differs'),
            (lambda f: f.route['via_children']['to_sink'].__setitem__(0, 'unknown'),
             'route via child: unknown cut layer'),
            (lambda f: f.route['via_children']['to_sink'][2].pop('via1'), 'incomplete via child'),
            (lambda f: f.route['mutual'][0].__setitem__(0, 'unknown'), 'route C: invalid node reference'),
            (lambda f: f.route['ground'].append(['din', 1]), 'route ground C: duplicate or self element'),
            (lambda f: f.masks['metal']['metal1'].clear(), 'GDS metal: empty layer'),
            (lambda f: f.masks['metal'].__setitem__('unknown', [_rect(0, 0, 1, 1)]), 'GDS metal: unknown layer'),
            (lambda f: f.masks['pins'][PIN_A].__setitem__(0, 'unknown'), 'GDS pin: unknown metal layer'),
            (bad_ring, 'self-intersecting polygon ring'),
            (diagonal_bow_tie, 'self-intersecting polygon ring'),
            (lambda f: f.masks['metal']['metal1'].append([[0, 0], [20, 20], [10, 10], [20, 0]]),
             'self-intersecting polygon ring'),
            (lambda f: f.masks['pins'][PIN_A][1].append(f.masks['pins'][PIN_A][1][0]),
             'GDS pin: invalid polygon ring'),
            (lambda f: f.policy['coupons'].__setitem__('shield_ratio', [0.5, 0]), 'shield ratio band: reversed bounds'),
            (lambda f: f.policy['coupons'].__setitem__('shield_ratio', [0, 2]), 'invalid coupon policy band'),
            (lambda f: f.policy['corners']['typ'].__setitem__('via', 0), 'corner factor: invalid quantity'),
            (lambda f: f.policy.__setitem__('schema_version', 2), 'unsupported policy version'),
            (lambda f: f.policy['layers'].append('metal1'), 'invalid routing layer stack'),
            (lambda f: f.policy['layers'].append('unknown'), 'incomplete PEX routing stack'),
            (lambda f: f.flat['resistors'].clear(), 'empty flat CLI resistance report'),
            (lambda f: f.coupons['corners']['typ']['cuts']['via1'].__setitem__(0, 1),
             'parallel cut count: invalid integer'),
            (lambda f: f.coupons['corners']['typ']['straight'].pop('metal1'), 'straight coupons: invalid fields'),
        )
        for change, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(control=diagnostic, paired=paired):
                    fixture = _Fixture()
                    if paired:
                        _bridge(fixture)
                    change(fixture)
                    self.assert_verdict(fixture.bundle(), 2, diagnostic)

    def test_invalid_rule_tables_preempt_physics(self):
        def duplicate_cut(rules):
            rules['rows'].extend([{'layer': 'metal1'}, SOURCE_RULES['via1'], {'layer': 'metal2'}])

        controls = (
            (lambda rules: rules.__setitem__('schema_version', 2), 'unsupported PEX rules version'),
            (lambda rules: rules['rows'].append(SOURCE_RULES['metal1']), 'duplicate PEX conductor rule'),
            (duplicate_cut, 'duplicate PEX cut rule'),
        )
        for change, diagnostic in controls:
            with self.subTest(control=diagnostic):
                fixture = _Fixture()
                _bridge(fixture)
                rules = json.loads(fixture.rules)
                change(rules)
                fixture.rules = _encode(rules)
                self.assert_verdict(fixture.bundle(), 2, diagnostic)
