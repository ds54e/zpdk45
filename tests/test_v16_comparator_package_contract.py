# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Contract controls for the six-pin comparator and its recipient evidence."""
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from time import perf_counter
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks.mixed.v16_comparator_package_contract import ComparatorPackageVerdict, verify

PINS = ('VDD', 'VSS', 'VRAMP', 'VIN', 'IBIAS', 'CMP')
ROLES = ('supply', 'ground', 'rising_ramp', 'fixed_input', 'current_bias', 'output')
REPORTS = ('gds', 'lef', 'lvs', 'trip', 'rebuild')
TECH_FILES = ('tech/layers.json', 'tech/rules.json', 'tech/stack.json')
INSTALLED = ('libs.tech/lef/zpdk45.tech.lef', 'libs.tech/librelane/tracks.info',
             'libs.tech/klayout/lvs/zpdk45.lvs', 'libs.tech/klayout/lvs/zpdk45_setup.tcl',
             'libs.tech/ngspice/zpdk45_mc.lib')
OUTLINE = [-505, -405, 5455, 1575]
SIZE = [5960, 1980]
INTERNAL = [-305, 1100, 395, 1270]
FILL = [1000, 1100, 1220, 1290]
HEX = 'a' * 64
PASS = 'comparator package contract passed'


def encode(value):
    return json.dumps(value, separators=(',', ':')).encode('utf-8')


def checksum(raw):
    return sha256(raw).hexdigest()


def sums(files):
    return {name: checksum(raw) for name, raw in files.items()}


def microns(dbu):
    return str(Decimal(dbu) / 2000)


def rect_line(rect):
    return 'RECT ' + ' '.join(map(microns, rect)) + ' ;'


def centered(x, y, dx, dy):
    return [x - dx, y - dy, x + dx, y + dy]


def native_netlist(master):
    design = json.loads((ROOT / 'examples/analog/design/comparator.json').read_bytes())
    lines = [f'.subckt {master} VDD VSS VRAMP', '+ VIN IBIAS CMP']
    for device in design['devices']:
        pins = ' '.join(device['terminals'][pin] for pin in 'DGSB')
        w, length = (Decimal(device['parameters'][key]).scaleb(-9) for key in ('W', 'L'))
        lines.append(f"X{device['name']} {pins} {device['device']}_x W={w} L={length} NF=1 M=1")
    return ('\n'.join([*lines, f'.ends {master}', ''])).encode('ascii')


def wrapper():
    return (native_netlist('CORE') + b'.subckt COMPARATOR VDD VSS VRAMP VIN IBIAS CMP\n'
            b'Xstage VDD VSS VRAMP VIN IBIAS CMP CORE\n.ends COMPARATOR\n')


def package():
    shape_records, labels, terminals = [], [['LOAD', 'metal2', [-100, 1200]]], []
    layout_base = ['VERSION 5.8 ;', 'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
                   'UNITS DATABASE MICRONS 2000 ; END UNITS', 'MACRO COMPARATOR', 'CLASS BLOCK ;',
                   'ORIGIN 0.2525 0.2025 ;', 'SIZE 2.98 BY 0.99 ;']
    texts, read_ports, landings = {}, {}, {}
    obs = [('metal2', INTERNAL, ''), ('metal3', FILL, '')]
    for index, name in enumerate(PINS):
        x, y = 60 + 840 * index, 160
        access = centered(x, y, 100, 165)
        metal1 = centered(x, y, 145, 75)
        cut = centered(x, y, 65, 65)
        # The VDD bus is wider than the port. OBS carries the drawn width
        # into the two narrow strips left by the port window.
        if name == 'VDD':
            wide = centered(x, y, 125, 165)
            obs += [('metal2', [wide[0], wide[1], access[0], wide[3]], ' DESIGNRULEWIDTH 0.125'),
                    ('metal2', [access[2], wide[1], wide[2], wide[3]], ' DESIGNRULEWIDTH 0.125')]
        else:
            wide = access
        shape_records += [['metal2', 'drawing', wide], ['metal1', 'drawing', metal1], ['via1', 'drawing', cut]]
        obs.extend([('metal1', metal1, ''), ('via1', cut, '')])
        labels.append([name, 'metal2', [x, y]])
        terminals.append([name, 'metal1', [x, y]])
        use = {'VDD': 'POWER', 'VSS': 'GROUND'}.get(name, 'SIGNAL')
        direction = {'VDD': 'INOUT', 'VSS': 'INOUT', 'CMP': 'OUTPUT'}.get(name, 'INPUT')
        layout_base += [f'PIN {name}', f'DIRECTION {direction} ;', f'USE {use} ;',
                        'PORT', 'LAYER metal2 ;', rect_line(access), 'END', f'END {name}']
        read_ports[name] = [[coord - OUTLINE[axis % 2] for axis, coord in enumerate(access)]]
        texts[name] = [x - OUTLINE[0], y - OUTLINE[1]]
        landings[name] = [['via2', texts[name]]]
    shape_records += [['metal2', 'drawing', INTERNAL], ['metal3', 'fill', FILL]]
    layout_base.append('OBS')
    for layer, rect, rule in obs:
        layout_base.extend([f'LAYER {layer}{rule} ;', rect_line(rect)])
    layout_base.extend(['END', 'END COMPARATOR', 'END LIBRARY', ''])
    return (dict(gds=b'\x00\x06\x00\x02\x02Xsynthetic layout bytes',
                 lef='\n'.join(layout_base).encode('ascii'), cdl=native_netlist('COMPARATOR'),
                 spice=wrapper(), keepout=encode(dict(master='COMPARATOR', frame='gds_dbu',
                                                       purpose='analog', bounds=[-600, -500, 5500, 1600]))),
            dict(master='COMPARATOR', dbu_nm='0.5', outline=OUTLINE, shapes=shape_records,
                 labels=labels, terminals=terminals),
            dict(dbu_per_micron=2000, placements={'N': dict(gds_bounds=[0, 0, *SIZE], lef_bounds=[0, 0, *SIZE],
                                                           gds_pin_texts=texts, ports=read_ports, landings=landings)}))


def trip_samples():
    return {name: dict(vin_v=vin, vdd_v=1, vss_v=0, low_min_v='0', low_max_v='0.01',
                      high_min_v='0.99', high_max_v='1',
                      trip_ramp_v=trip, rises=1, falls=0)
            for name, vin, trip in [('comparator_low', '0.55', '0.552'),
                                    ('comparator_mid', '0.75', '0.753'),
                                    ('comparator_high', '0.95', '0.951')]}


class Fixture:
    def __init__(self):
        files, gds, lef = package()
        kit = {name: checksum((ROOT / name).read_bytes()) for name in TECH_FILES}
        kit.update({name: checksum(name.encode()) for name in INSTALLED})
        self.recipient = dict(run_id='recipient-run', tool_lock=checksum((ROOT / 'env/tools.lock.json').read_bytes()),
                              installed=kit, sources=sums(files), reports={})
        self.bundle = dict(recipient=self.recipient, artifacts=files, second_build=dict(files), receipts={})
        case_reports = dict(gds=gds, lef=lef,
                            lvs=dict(matched=True, layout_master='COMPARATOR',
                                     reference_master='COMPARATOR', ports=list(PINS)),
                            trip=dict(roles=dict(zip(PINS, ROLES)), samples=trip_samples()),
                            rebuild=dict(second_run_id='recipient-second-run', first=sums(files), second=sums(files)))
        for kind, data in case_reports.items():
            self.raw_report(kind, encode(dict(kind=kind, run_id=self.recipient['run_id'],
                                              tool_lock=self.recipient['tool_lock'], installed=kit,
                                              sources=sums(files), data=data)))

    def raw_report(self, kind, raw, *, anchor=True):
        self.bundle['receipts'][kind] = dict(exit_code=0, sha256=checksum(raw), report=raw)
        if anchor:
            self.recipient['reports'][kind] = dict(sha256=checksum(raw), exit_code=0)

    def report(self, kind, change, *, anchor=True, envelope=False):
        doc = json.loads(self.bundle['receipts'][kind]['report'])
        change(doc if envelope else doc['data'])
        self.raw_report(kind, encode(doc), anchor=anchor)

    def artifact(self, kind, change):
        raw = self.bundle['artifacts'][kind]
        updated = change(raw)
        if updated == raw:
            raise AssertionError(f'Control did not change {kind}')
        self.bundle['artifacts'][kind] = self.bundle['second_build'][kind] = updated
        self.recipient['sources'][kind] = checksum(updated)
        for report in REPORTS:
            self.report(report, lambda doc: doc['sources'].update({kind: checksum(updated)}), envelope=True)
        self.report('rebuild', lambda doc: [doc[key].update({kind: checksum(updated)}) for key in ('first', 'second')])

    def second_build(self, kind, raw):
        self.bundle['second_build'][kind] = raw
        self.report('rebuild', lambda doc: doc['second'].update({kind: checksum(raw)}))

    def swap_wrapper(self):
        self.artifact('spice', lambda raw: raw.replace(b'Xstage VDD VSS VRAMP VIN', b'Xstage VDD VSS VIN VRAMP'))

    def move_pin_text(self):
        self.report('gds', lambda doc: doc['labels'][1].__setitem__(2, [-500, -400]))

    def narrow_access(self):
        original = centered(900, 160, 100, 165)
        narrow = centered(900, 160, 55, 165)
        strips = ([original[0], original[1], narrow[0], original[3]],
                  [narrow[2], original[1], original[2], original[3]])
        obs = 'LAYER metal2 DESIGNRULEWIDTH 0.1 ;\n' + '\n'.join(map(rect_line, strips)) + '\n'
        self.artifact('lef', lambda raw: raw.replace(rect_line(original).encode(), rect_line(narrow).encode())
                      .replace(b'OBS\n', b'OBS\n' + obs.encode()))
        placed = [coord - OUTLINE[axis % 2] for axis, coord in enumerate(narrow)]
        self.report('lef', lambda data: data['placements']['N']['ports'].update(VSS=[placed]))

    def tile_drawn_vdd(self):
        def tile(data):
            layer, purpose, (left, bottom, right, top) = data['shapes'].pop(0)
            middle = (left + right) // 2
            data['shapes'] += [[layer, purpose, [left, bottom, middle, top]],
                               [layer, purpose, [middle, bottom, right, top]]]

        self.report('gds', tile)

    def bridge_metal2(self, rect):
        self.report('gds', lambda doc: doc['shapes'].append(['metal2', 'drawing', rect]))
        obstruction = f'OBS\nLAYER metal2 ;\n{rect_line(rect)}\n'.encode()
        self.artifact('lef', lambda raw: raw.replace(b'OBS\n', obstruction))

    def add_vdd_port(self, *rects):
        geometry = '\n'.join(map(rect_line, rects))
        port = f'PORT\nLAYER metal2 ;\n{geometry}\nEND\n'.encode()
        self.artifact('lef', lambda raw: raw.replace(b'END VDD\n', port + b'END VDD\n'))

        def observe(doc):
            north = doc['placements']['N']
            for rect in rects:
                north['ports']['VDD'].append([coord - OUTLINE[axis % 2] for axis, coord in enumerate(rect)])
                north['landings']['VDD'].append(north['landings']['VDD'][0])

        self.report('lef', observe)


class ComparatorPackageContractTests(unittest.TestCase):
    def expect(self, fixture, status, diagnostic):
        verdict = verify(fixture.bundle)
        self.assertIs(type(verdict), ComparatorPackageVerdict)
        self.assertIs(type(verdict.status), int)
        self.assertEqual(verdict.status, status, verdict.diagnostic)
        self.assertEqual(verdict.diagnostic, diagnostic)

    def test_clean_and_restored_bundle(self):
        fixture = Fixture()
        clean = deepcopy(fixture.bundle)
        self.expect(fixture, 0, PASS)
        fixture.move_pin_text()
        self.expect(fixture, 1, 'GDS VDD: pin text is off its metal2 conductor')
        fixture.bundle = clean
        self.expect(fixture, 0, PASS)

    def test_netlists_accept_universal_line_endings(self):
        for newline in (b'\n', b'\r\n', b'\r'):
            with self.subTest(newline=newline):
                fixture = Fixture()
                if newline != b'\n':
                    for kind in ('cdl', 'spice'):
                        fixture.artifact(kind, lambda raw: raw.replace(b'\n', newline))
                self.expect(fixture, 0, PASS)

    def test_verified_mirror_uses_its_own_track_witnesses(self):
        fixture = Fixture()
        fixture.artifact('lef', lambda raw: raw.replace(b'PIN VDD\n', b'SYMMETRY X ;\nPIN VDD\n'))

        def mirror(doc):
            north = doc['placements']['N']
            ports = {pin: [[a, SIZE[1] - d, c, SIZE[1] - b] for a, b, c, d in boxes]
                     for pin, boxes in north['ports'].items()}
            # The mirrored port still meets the routing grid, away from its
            # original text center. The lower-left coordinates are independent.
            landings = {pin: [['via2', [x, 1405]]]
                        for pin, ((_, (x, _)),) in north['landings'].items()}
            texts = {pin: [x, SIZE[1] - y] for pin, (x, y) in north['gds_pin_texts'].items()}
            doc['placements']['FS'] = dict(gds_bounds=[0, 0, *SIZE], lef_bounds=[0, 0, *SIZE],
                                           gds_pin_texts=texts, ports=ports, landings=landings)

        fixture.report('lef', mirror)
        self.expect(fixture, 0, PASS)
        fixture.report('lef', lambda doc: doc['placements']['FS']['landings']['VDD'][0][1].__setitem__(1, 1400))
        self.expect(fixture, 1, 'LEF VDD: no legal via/track landing in FS')

    def test_exact_trip_and_ascii_names_at_the_boundary(self):
        fixture = Fixture()
        fixture.report('trip', lambda doc: doc['samples']['comparator_mid'].update(
            trip_ramp_v='0.775', low_max_v='0.1', high_min_v='0.9'))
        for name in ('cdl', 'spice'):
            fixture.artifact(name, lambda raw: re.sub(rb'(?<= )LOAD(?= )', b'BUS#1$A', raw)
                             .replace(b' TAIL ', b' BUS#2$A '))
        self.expect(fixture, 0, PASS)
        fixture.report('trip', lambda doc: doc['samples']['comparator_mid'].update(trip_ramp_v='0.775000000000000001'))
        self.expect(fixture, 1, 'trip bench COMPARATOR_MID: trip voltage exceeds offset limit')

    def test_joined_rectangles_preserve_drawn_spacing_width(self):
        fixture = Fixture()
        fixture.tile_drawn_vdd()
        self.expect(fixture, 0, PASS)
        fixture.artifact('lef', lambda raw: raw.replace(b' DESIGNRULEWIDTH 0.125', b''))
        self.expect(fixture, 1, 'LEF OBS metal2: obstruction understates drawn spacing width')

    def test_distinct_port_geometries_can_share_a_legal_landing(self):
        fixture = Fixture()
        fixture.add_vdd_port(centered(60, 160, 95, 165))
        self.expect(fixture, 0, PASS)

    def test_actual_via_uses_either_enclosed_pair_and_joined_metal(self):
        fixture = Fixture()
        metal = centered(60, 160, 65, 135)
        left, bottom, right, top = metal
        tiles = ([left, bottom, right, 95], [left, 95, right, 225], [left, 225, right, top])

        def tile(doc):
            doc['shapes'].pop(1)
            doc['shapes'].extend(['metal1', 'drawing', rect] for rect in tiles)

        fixture.report('gds', tile)
        fixture.artifact('lef', lambda raw: raw.replace(rect_line(centered(60, 160, 145, 75)).encode(),
                                                       rect_line(metal).encode()))
        self.expect(fixture, 0, PASS)

    def test_private_bus_stays_off_public_conductors(self):
        fixture = Fixture()
        fixture.bridge_metal2([-5, 325, 125, 1100])
        self.expect(fixture, 1, 'GDS LOAD: private label shares a public pin conductor')
        fixture.report('gds', lambda doc: doc['labels'].pop(0))
        self.expect(fixture, 0, PASS)
        fixture.report('gds', lambda doc: doc['labels'].append(['LOAD', 'metal1', [60, 160]]))
        self.expect(fixture, 1, 'GDS LOAD: private label shares a public pin conductor')

    def test_internal_nodes_cannot_alias_global_ground(self):
        for view in ('cdl', 'spice'):
            for ground in (b'0', b'gNd'):
                with self.subTest(view=view, ground=ground):
                    fixture = Fixture()
                    fixture.artifact(view, lambda raw: re.sub(rb'(?<= )LOAD(?= )', ground, raw))
                    self.expect(fixture, 1, f'{view.upper()}: MINP positional device terminals mismatch')

    def test_isolated_physical_and_functional_failures(self):
        controls = (
            ('pin text', Fixture.move_pin_text, 'GDS VDD: pin text is off its metal2 conductor'),
            ('wrapper positional exchange', Fixture.swap_wrapper, 'SPICE: wrapper positional connection mismatch'),
            ('OBS hole', lambda f: f.artifact('lef', lambda raw: raw.replace(rect_line(INTERNAL).encode(),
                rect_line([-305, 1100, 100, 1270]).encode())), 'LEF OBS metal2: uncovered occupied geometry'),
            ('OBS via', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'LAYER via1 ;\n' + rect_line(centered(60, 160, 65, 65)).encode() + b'\n', b'')),
             'LEF OBS via1: uncovered occupied geometry'),
            ('OBS fill', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'LAYER metal3 ;\n' + rect_line(FILL).encode() + b'\n', b'')),
             'LEF OBS metal3: uncovered occupied geometry'),
            ('OBS width', lambda f: f.artifact('lef', lambda raw: raw.replace(b' DESIGNRULEWIDTH 0.125', b'')),
             'LEF OBS metal2: obstruction understates drawn spacing width'),
            ('OBS port', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'OBS\n', b'OBS\nLAYER metal2 ;\n' + rect_line(centered(60, 160, 100, 165)).encode() + b'\n')),
             'LEF OBS: obstruction overlaps a PORT access window'),
            ('track landing', lambda f: f.report('lef', lambda doc:
                doc['placements']['N']['landings']['VDD'][0][1].__setitem__(0, 570)),
             'LEF VDD: no legal via/track landing in N'),
            ('narrow access', Fixture.narrow_access, 'LEF VSS: no legal via/track landing in N'),
            ('via landing', lambda f: f.report('lef', lambda doc:
                doc['placements']['N']['landings']['VDD'][0].__setitem__(0, 'via1')),
             'LEF VDD: no legal via/track landing in N'),
            ('LEF origin', lambda f: f.artifact('lef', lambda raw: raw.replace(b'0.2525 0.2025', b'0 0')),
             'LEF/GDS: SIZE or ORIGIN transform mismatch'),
            ('LEF size', lambda f: f.artifact('lef', lambda raw: raw.replace(b'SIZE 2.98', b'SIZE 2.97')),
             'LEF/GDS: SIZE or ORIGIN transform mismatch'),
            ('router origin', lambda f: f.report('lef', lambda doc:
                doc['placements']['N']['lef_bounds'].__setitem__(0, -5)),
             'LEF/GDS N: placement transform mismatch'),
            ('router PORT', lambda f: f.report('lef', lambda doc:
                doc['placements']['N']['ports']['VDD'][0].__setitem__(0, 0)),
             'LEF/GDS N VDD: PORT transform mismatch'),
            ('placed GDS text', lambda f: f.report('lef', lambda doc:
                doc['placements']['N']['gds_pin_texts']['VDD'].__setitem__(0, 560)),
             'LEF/GDS N VDD: pin text transform mismatch'),
            ('orientation', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'PIN VDD\n', b'SYMMETRY X ;\nPIN VDD\n')), 'LEF: advertised placement orientation is unverified'),
            ('quarter turn', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'PIN VDD\n', f'SYMMETRY R{360 // 4} ;\nPIN VDD\n'.encode())),
             'LEF: advertised placement orientation is unverified'),
            ('CDL order', lambda f: f.artifact('cdl', lambda raw: raw.replace(
                b'VDD VSS VRAMP\n+ VIN', b'VDD VSS VIN\n+ VRAMP')), 'CDL: comparator terminal order mismatch'),
            ('SPICE polarity', lambda f: f.artifact('spice', lambda raw: raw.replace(
                b'LOAD VRAMP TAIL VSS nfet_core_x', b'LOAD VRAMP TAIL VSS pfet_core_x')),
             'SPICE: MINP device polarity or model mismatch'),
            ('SPICE .end', lambda f: f.artifact('spice', lambda raw: raw + b'.end\n'),
             'SPICE: .end makes the package unsuitable for inclusion'),
            ('GDS via continuity', lambda f: f.report('gds', lambda data: data['shapes'].pop(2)),
             'GDS VDD: net identity is unconfirmed through vias'),
            ('GDS via identity', lambda f: f.report('gds',
                lambda data: data['terminals'][0].__setitem__(2, [900, 160])),
             'GDS VDD: net identity is unconfirmed through vias'),
            ('GDS via size', lambda f: f.report('gds', lambda data: data['shapes'][2][2].__setitem__(0, -10)),
             'GDS VIA1: via cut size differs from the kit'),
            ('GDS cut off conductor', lambda f: f.report('gds', lambda doc: doc['shapes'][1].__setitem__(
                2, [0, 85, 205, 235])), 'GDS VIA1: via cut is off its conductor'),
            ('GDS via enclosure', lambda f: f.report('gds', lambda doc: doc['shapes'][1].__setitem__(
                2, centered(60, 160, 65, 65))), 'GDS VIA1: insufficient metal1 via enclosure'),
            ('GDS public short', lambda f: f.bridge_metal2([185, 100, 800, 220]),
             'GDS VSS: shorted public pin conductors'),
            ('LEF case', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'PIN VDD\n', b'PIN vdd\n').replace(b'END VDD\n', b'END vdd\n')),
             'LEF: ordered six-pin interface mismatch'),
            ('LEF order', lambda f: f.artifact('lef', lambda raw: re.sub(
                rb'(PIN VDD\n.*?END VDD\n)(PIN VSS\n.*?END VSS\n)', rb'\2\1', raw, flags=re.DOTALL)),
             'LEF: ordered six-pin interface mismatch'),
            ('GDS label case', lambda f: f.report('gds', lambda doc: doc['labels'][1].__setitem__(0, 'vdd')),
             'GDS: missing or unexpected external label or extracted terminal'),
            ('GDS label padding', lambda f: f.report('gds', lambda doc: doc['labels'][1].__setitem__(0, ' VDD ')),
             'GDS: missing or unexpected external label or extracted terminal'),
            ('GDS terminal case', lambda f: f.report('gds', lambda doc: doc['terminals'][0].__setitem__(0, 'vdd')),
             'GDS: missing or unexpected external label or extracted terminal'),
            ('GDS terminal padding', lambda f: f.report('gds', lambda doc: doc['terminals'][0].__setitem__(0, ' VDD ')),
             'GDS: missing or unexpected external label or extracted terminal'),
            ('router pin padding', lambda f: f.report('lef', lambda doc: doc['placements']['N']['ports'].__setitem__(
                ' VDD ', doc['placements']['N']['ports'].pop('VDD'))), 'LEF N: incomplete orientation port readback'),
            ('LEF class', lambda f: f.artifact('lef', lambda raw: raw.replace(b'CLASS BLOCK', b'CLASS CORE')),
             'LEF: expected CLASS BLOCK'),
            ('LEF pin direction', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'DIRECTION OUTPUT', b'DIRECTION INPUT')), 'LEF CMP: pin direction or use mismatch'),
            ('LEF pin use', lambda f: f.artifact('lef', lambda raw: raw.replace(b'USE POWER', b'USE SIGNAL')),
             'LEF VDD: pin direction or use mismatch'),
            ('LEF pin grid', lambda f: f.artifact('lef', lambda raw: raw.replace(b'-0.02 -0.0025', b'-0.0199 -0.0025')),
             'LEF VDD: illegal or off-grid metal2 PORT'),
            ('LEF PORT layer case', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'PORT\nLAYER metal2 ;', b'PORT\nLAYER MeTaL2 ;', 1)), 'LEF VDD: illegal or off-grid metal2 PORT'),
            ('LEF OBS layer case', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'LAYER metal3 ;', b'LAYER MeTaL3 ;')), 'LEF OBS: illegal layer or off-grid obstruction'),
            ('keepout', lambda f: f.artifact('keepout', lambda raw: raw.replace(b'-600', b'0')),
             'analog keepout: declaration does not reserve the comparator outline'),
            ('keepout master case', lambda f: f.artifact('keepout', lambda raw: raw.replace(
                b'"COMPARATOR"', b'"comparator"')),
             'analog keepout: declaration does not reserve the comparator outline'),
            ('LVS', lambda f: f.report('lvs', lambda doc: doc.update(matched=False)),
             'mixed LVS: comparator match failed'),
            ('LVS layout master case', lambda f: f.report('lvs', lambda doc: doc.update(layout_master='comparator')),
             'mixed LVS: comparator match failed'),
            ('LVS pin case', lambda f: f.report('lvs', lambda doc: doc['ports'].__setitem__(0, 'vdd')),
             'mixed LVS: comparator match failed'),
            ('LVS pin padding', lambda f: f.report('lvs', lambda doc: doc['ports'].__setitem__(0, ' VDD ')),
             'mixed LVS: comparator match failed'),
            ('device parameters', lambda f: f.artifact('cdl', lambda raw: raw.replace(
                b'NF=1 M=1', b'NF=2 M=1', 1)), 'CDL: MINP device parameters mismatch'),
            ('trip', lambda f: f.report('trip', lambda doc: doc['samples']['comparator_mid'].update(rises=0)),
             'trip bench COMPARATOR_MID: expected one rising CMP trip'),
            ('trip operating point', lambda f: f.report('trip', lambda doc: doc['samples'].pop('comparator_mid')),
             'trip bench: missing or unexpected operating point'),
            ('trip stimulus', lambda f: f.report('trip', lambda doc: doc['samples']['comparator_mid'].update(
                vin_v='0.74')), 'trip bench COMPARATOR_MID: input or supply stimulus mismatch'),
            ('trip roles', lambda f: f.report('trip', lambda doc: doc['roles'].update(VIN='rising_ramp')),
             'trip bench: independent pin-role expectations differ'),
            ('trip rails', lambda f: f.report('trip', lambda doc: doc['samples']['comparator_mid'].update(
                high_min_v='0.89')), 'trip bench COMPARATOR_MID: output does not reach both rails'),
            ('trip high overshoot', lambda f: f.report('trip', lambda doc: doc['samples']['comparator_mid'].update(
                high_max_v='1.10001')), 'trip bench COMPARATOR_MID: output does not reach both rails'),
            ('second build', lambda f: f.second_build('gds', f.bundle['artifacts']['gds'] + b'different'),
             'rebuild: second build differs byte-for-byte'),
            ('valid second LEF', lambda f: f.second_build('lef', f.bundle['artifacts']['lef'] + b'# extra\n'),
             'rebuild: second build differs byte-for-byte'),
        )
        for name, change, diagnostic in controls:
            with self.subTest(name=name):
                fixture = Fixture()
                change(fixture)
                self.expect(fixture, 1, diagnostic)

    def test_remaining_package_guards(self):
        def off_grid_outline(fixture):
            fixture.report('gds', lambda doc: doc['outline'].__setitem__(0, -504))
            fixture.artifact('lef', lambda raw: raw.replace(b'ORIGIN 0.2525', b'ORIGIN 0.252')
                             .replace(b'SIZE 2.98', b'SIZE 2.9795'))

        controls = (
            ('CDL master', lambda f: f.artifact('cdl', lambda raw: raw.replace(b'COMPARATOR', b'OTHER')),
             'CDL: comparator master mismatch'),
            ('CDL extra subcircuit', lambda f: f.artifact('cdl', lambda raw: raw + b'.subckt EXTRA\n.ends EXTRA\n'),
             'CDL: unexpected subcircuit inventory'),
            ('CDL missing device', lambda f: f.artifact('cdl', lambda raw: re.sub(rb'^XMINP [^\n]*\n', b'',
                                                                                 raw, flags=re.MULTILINE)),
             'CDL: comparator device inventory mismatch'),
            ('CDL misnamed device', lambda f: f.artifact('cdl', lambda raw: raw.replace(b'XMINP ', b'XOTHER ')),
             'CDL: comparator device inventory mismatch'),
            ('CDL device terminal count', lambda f: f.artifact('cdl', lambda raw: raw.replace(
                b'LOAD VRAMP TAIL VSS nfet_core_x', b'LOAD VRAMP TAIL nfet_core_x')),
             'CDL: MINP positional device terminals mismatch'),
            ('LEF PORT misses text', lambda f: f.report('gds', lambda doc: doc['labels'][1].__setitem__(
                2, [-60, 160])), 'LEF VDD: PORT misses the external pin text'),
            ('LEF PORT leaves conductor', lambda f: f.artifact('lef', lambda raw: raw.replace(
                rect_line(centered(60, 160, 100, 165)).encode(), rect_line([-40, -5, 160, 330]).encode())),
             'LEF VDD: PORT is off its labelled metal2 conductor'),
            ('LEF OBS layer', lambda f: f.artifact('lef', lambda raw: raw.replace(b'LAYER metal3 ;', b'LAYER other ;')),
             'LEF OBS: illegal layer or off-grid obstruction'),
            ('LEF OBS width grid', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'DESIGNRULEWIDTH 0.125', b'DESIGNRULEWIDTH 0.1249')),
             'LEF OBS: invalid obstruction spacing width'),
            ('LEF readback omits a pin', lambda f: f.report('lef', lambda doc:
                doc['placements']['N']['gds_pin_texts'].pop('VDD')), 'LEF N: incomplete orientation port readback'),
            ('LEF master', lambda f: f.artifact('lef', lambda raw: raw.replace(b'COMPARATOR', b'comparator')),
             'LEF/GDS: comparator master mismatch'),
            ('GDS outline grid', off_grid_outline, 'GDS: outline is off the manufacturing grid'),
            ('GDS shape outside outline', lambda f: f.report('gds', lambda doc: doc['shapes'][-1][2].__setitem__(
                3, 1580)), 'GDS: occupied geometry is outside the outline or off grid'),
        )
        for name, change, diagnostic in controls:
            with self.subTest(name=name):
                fixture = Fixture()
                change(fixture)
                self.expect(fixture, 1, diagnostic)

    def invalid_alone_and_paired(self, controls):
        for name, change, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(name=name, paired=paired):
                    fixture = Fixture()
                    if paired:
                        fixture.move_pin_text()
                    change(fixture)
                    self.expect(fixture, 2, diagnostic)

    def test_invalid_sources_namespaces_and_tools(self):
        controls = [
            ('duplicate GDS ports', lambda f: f.report('gds', lambda doc: doc['labels'].append(
                ['  vDd  ', 'metal2', [60, 160]])), 'GDS labels: duplicate ports or names'),
            ('duplicate LVS ports', lambda f: f.report('lvs', lambda doc: doc['ports'].append(' vIN\t')),
             'mixed LVS: duplicate ports or names'),
            ('duplicate CDL port', lambda f: f.artifact('cdl', lambda raw: raw.replace(
                b'+ VIN IBIAS CMP', b'+ VIN IBIAS CMP \tvin')), 'CDL: duplicate ports or names'),
            ('duplicate SPICE port', lambda f: f.artifact('spice', lambda raw: raw.replace(
                b'VIN IBIAS CMP\nXstage', b'VIN IBIAS CMP  ViN\nXstage')), 'SPICE: duplicate ports or names'),
            ('CDL embedded comment signs', lambda f: f.artifact('cdl', lambda raw: raw.replace(
                b'+ VIN IBIAS CMP', b'+ VIN IBIAS CMP bus#1$a\n+  BUS#1$A') + b'.end\n'),
             'CDL: duplicate ports or names'),
            ('SPICE embedded comment signs', lambda f: f.artifact('spice', lambda raw: raw.replace(
                b'+ VIN IBIAS CMP', b'+ VIN IBIAS CMP bus$1#a\n+  BUS$1#A') + b'.end\n'),
             'SPICE: duplicate ports or names'),
            ('LEF embedded comment signs', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'OBS\n', b'PIN bus#1$a\nDIRECTION INPUT ;\nUSE SIGNAL ;\nEND bus#1$a\nPIN  BUS#1$A\nOBS\n')),
             'LEF: duplicate ports or names'),
            ('LEF duplicate pin', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'OBS\n', b'PIN \t ViN \nOBS\n')), 'LEF: duplicate ports or names'),
            ('LEF unmatched END pin', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'END VDD\n', b'END vdd\n')), 'LEF: mismatched END pin'),
            ('LEF unmatched END master', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'END COMPARATOR\n', b'END comparator\n')), 'LEF: mismatched END master'),
            ('LEF readback pin aliases', lambda f: f.report('lef', lambda doc: doc['placements']['N']['ports'].update(
                {' vDd\t': []})), 'LEF readback ports: duplicate ports or names'),
            ('rail aliases', lambda f: f.report('trip', lambda doc: doc['roles'].update({' \tvdd\r': 'supply'})),
             'trip bench roles: duplicate ports or names'),
            ('trailing SPICE .end content', lambda f: f.artifact('spice', lambda raw: raw + b'.end\n.end\n'),
             'SPICE: content after .end'),
            ('wrong GDS DBU', lambda f: f.report('gds', lambda doc: doc.update(dbu_nm='0.499999999999999999')),
             'GDS: wrong DBU'),
            ('wrong LEF DBU', lambda f: f.artifact('lef', lambda raw: raw.replace(b'MICRONS 2000', b'MICRONS 1000')),
             'LEF: wrong DBU'),
            ('wrong LEF readback DBU', lambda f: f.report('lef', lambda doc: doc.update(dbu_per_micron=1000)),
             'LEF readback: wrong DBU'),
            ('wrong lock', lambda f: f.recipient.update(tool_lock=HEX), 'recipient: wrong tool lock'),
            ('wrong tool run lock', lambda f: f.report('lvs', lambda doc: doc.update(tool_lock=HEX), envelope=True),
             'lvs report: wrong tool lock'),
            ('missing installed kit', lambda f: f.recipient['installed'].pop(INSTALLED[0]),
             'recipient: missing installed kit inputs'),
            ('wrong installed tech', lambda f: f.recipient['installed'].update({TECH_FILES[0]: HEX}),
             'recipient: wrong installed technology digest'),
            ('installed digest conflict', lambda f: f.report('lvs', lambda doc: doc['installed'].update(
                {TECH_FILES[0]: HEX}), envelope=True), 'lvs report: conflicting installed-path digest'),
            ('ancestor file', lambda f: f.recipient['installed'].update({'tech': HEX}),
             'recipient: ancestor/descendant installed path collision'),
            ('descendant file', lambda f: f.report('trip', lambda doc: doc['installed'].update(
                {TECH_FILES[0] + '/copy': HEX}), envelope=True),
             'trip report: ancestor/descendant installed path collision'),
            ('ancestor across inventories', lambda f: f.report('trip', lambda doc:
                doc.update(installed={'tech': HEX}), envelope=True),
             'trip report: ancestor/descendant installed path collision'),
            ('path traversal', lambda f: f.recipient['installed'].update({'tech/../copy': HEX}),
             'recipient: invalid installed path'),
            ('path prefix without boundary', lambda f: f.report('rebuild', lambda doc: doc['installed'].update(
                {'tech/layers.json.copy': HEX}), envelope=True),
             'rebuild report: installed inventory differs from recipient'),
            ('build replay', lambda f: f.report('rebuild', lambda doc: doc.update(second_run_id='recipient-run')),
             'rebuild: second run reuses recipient run'),
            ('duplicate report anchors', lambda f: f.recipient['reports']['trip'].update(
                sha256=f.recipient['reports']['lvs']['sha256']), 'recipient: duplicate report anchors'),
            ('first digest mismatch', lambda f: f.report('rebuild', lambda doc: doc['first'].update(gds=HEX)),
             'rebuild: first-build source digest mismatch'),
            ('second digest mismatch', lambda f: f.bundle['second_build'].update(gds=b'different'),
             'rebuild: second-build source digest mismatch'),
        ]
        for kind in REPORTS:
            controls.extend((
                (f'{kind} nonzero exit', lambda f, k=kind: f.bundle['receipts'][k].update(exit_code=-1),
                 f'{kind}: nonzero tool exit code'),
                (f'{kind} masked failure', lambda f, k=kind: f.recipient['reports'][k].update(exit_code=-1),
                 f'{kind}: recipient tool exit code mismatch'),
                (f'{kind} invalid pinned exit', lambda f, k=kind: f.recipient['reports'][k].update(exit_code=False),
                 f'recipient {kind} report anchor exit code: invalid integer'),
            ))
        self.invalid_alone_and_paired(controls)

    def test_local_subcircuits_cannot_shadow_guarded_devices(self):
        self.invalid_alone_and_paired((
            ('SPICE child shadows nFET', lambda f: f.artifact('spice', lambda raw: raw.replace(
                b'CORE', b'nfet_core_x')),
             'SPICE: local subcircuit shadows a kit device subcircuit'),
            ('CDL child shadows pFET', lambda f: f.artifact('cdl', lambda raw: wrapper().replace(
                b'CORE', b'PFET_core_X')),
             'CDL: local subcircuit shadows a kit device subcircuit'),
        ))

    def test_spice_positional_delimiters_are_refused(self):
        controls = [
            (replacement.decode('ascii'), lambda f, node=replacement: f.artifact(
                'spice', lambda raw: re.sub(rb'(?<= )LOAD(?= )', node, raw)),
             'SPICE: unsupported netlist delimiter')
            for replacement in (b'(0)', b'(GND)', b'LOAD,TAIL')
        ]
        controls.append(('equals in a terminal', lambda f: f.artifact('spice', lambda raw: raw.replace(
            b' LOAD ', b' LOAD=1 ')), 'SPICE: positional token after parameters'))
        self.invalid_alone_and_paired(controls)

    def test_netlist_duplicate_names_are_refused(self):
        self.invalid_alone_and_paired((
            ('subcircuit', lambda f: f.artifact('spice', lambda raw: raw + b'.subckt cOrE\n.ends cOrE\n'),
             'SPICE: duplicate subcircuit name'),
            ('instance', lambda f: f.artifact('spice', lambda raw: raw.replace(b'XMINN ', b'xMiNp ')),
             'SPICE: duplicate instance name'),
            ('parameter', lambda f: f.artifact('spice', lambda raw: raw.replace(b'NF=1 M=1', b'NF=1 nF=1 M=1', 1)),
             'SPICE: duplicate parameter name'),
        ))

    def test_all_reports_bind_gds_cdl_and_lef(self):
        controls = []
        for kind in REPORTS:
            for source in ('gds', 'cdl', 'lef'):
                controls.extend((
                    (f'{kind} missing {source}', lambda f, k=kind, s=source: f.report(
                        k, lambda doc: doc['sources'].pop(s), envelope=True), f'{kind} report sources: invalid fields'),
                    (f'{kind} mismatched {source}', lambda f, k=kind, s=source: f.report(
                        k, lambda doc: doc['sources'].update({s: HEX}), envelope=True),
                     f'{kind} report: source digest mismatch'),
                ))
        self.invalid_alone_and_paired(controls)

    def test_duplicate_port_geometry_is_invalid(self):
        def duplicate_observation(doc):
            ports = doc['placements']['N']['ports']['VDD']
            ports.append(ports[0])

        self.invalid_alone_and_paired((
            ('identical PORT groups', lambda f: f.add_vdd_port(centered(60, 160, 100, 165)),
             'LEF PORT: duplicate ports or names'),
            ('equivalent PORT unions', lambda f: f.add_vdd_port([-40, -5, 150, 325], [-30, -5, 160, 325]),
             'LEF PORT: duplicate ports or names'),
            ('duplicate source rectangle', lambda f: f.artifact('lef', lambda raw: raw.replace(
                b'END\nEND VDD\n', rect_line(centered(60, 160, 100, 165)).encode() + b'\nEND\nEND VDD\n')),
             'LEF PORT: duplicate ports or names'),
            ('duplicate router rectangle', lambda f: f.report('lef', duplicate_observation),
             'LEF readback PORT: duplicate ports or names'),
        ))

    def test_second_build_structured_artifacts_are_validated(self):
        changes = (
            ('lef', lambda raw: raw.replace(b'MICRONS 2000', b'MICRONS 1000'), 'LEF: wrong DBU'),
            ('cdl', lambda raw: raw.replace(b'+ VIN IBIAS CMP', b'+ VIN IBIAS CMP vin'),
             'CDL: duplicate ports or names'),
            ('spice', lambda raw: raw + b'.end\n.end\n', 'SPICE: content after .end'),
            ('keepout', lambda raw: raw.replace(b'-600', b'5500'), 'analog keepout: empty or reversed rectangle'),
        )
        self.invalid_alone_and_paired(tuple(
            (kind, lambda f, k=kind, c=change: f.second_build(k, c(f.bundle['artifacts'][k])), diagnostic)
            for kind, change, diagnostic in changes
        ))

    def test_decimal_limits_use_exact_magnitude(self):
        def numeric_literal(fixture, vin):
            raw = fixture.bundle['receipts']['trip']['report']
            fixture.raw_report('trip', raw.replace(b'"vin_v":"0.75"', b'"vin_v":' + vin.encode()))

        controls = []
        for bound in ('2147483647.00000000000000000001', '-2147483647.00000000000000000001'):
            controls.extend((
                (f'string {bound}', lambda f, v=bound: f.report(
                    'trip', lambda doc: doc['samples']['comparator_mid'].update(vin_v=v)),
                 'trip bench vin_v: decimal outside evidence bounds'),
                (f'number {bound}', lambda f, v=bound: numeric_literal(f, v),
                 'trip report: decimal outside evidence bounds'),
            ))
        self.invalid_alone_and_paired(controls)
        for bound in ('2147483647.0', '-2147483647.0'):
            with self.subTest(bound=bound):
                fixture = Fixture()
                numeric_literal(fixture, bound)
                self.expect(fixture, 1, 'trip bench COMPARATOR_MID: input or supply stimulus mismatch')

    def test_collection_limits_refuse_before_reading_excess_members(self):
        def oversized_generic_array(fixture):
            fixture.raw_report('trip', b'{"extra":[' + b'0,' * 1024 + b'NaN]}')

        def oversized_generic_object(fixture):
            value = {str(i): 0 for i in range(1024)}
            value['overflow'] = float('nan')
            fixture.raw_report('trip', encode({'extra': value}))

        def oversized_installed(fixture):
            value = {f'kit/item-{i}': HEX for i in range(256)}
            value['overflow'] = float('nan')
            fixture.report('trip', lambda doc: doc.update(installed=value), envelope=True)

        def oversized_lef_tokens(fixture):
            def change(raw):
                token_count = len(re.findall(rb'[^\s;]+|;', raw))
                return raw + b'extra ' * (16 * 1024 - token_count) + b'\xc3\xa9'

            fixture.artifact('lef', change)

        def oversized_lef_port(fixture):
            rect = rect_line(centered(60, 160, 100, 165)).encode() + b'\n'
            fixture.artifact('lef', lambda raw: raw.replace(b'END\nEND VDD\n', rect * 15
                                                           + b'RECT bad ;\nEND\nEND VDD\n'))

        self.invalid_alone_and_paired((
            ('generic JSON array', oversized_generic_array, 'trip report: JSON array exceeds count limit'),
            ('generic JSON object', oversized_generic_object, 'trip report: JSON object exceeds count limit'),
            ('installed JSON object', oversized_installed, 'trip report: invalid installed inventory'),
            ('field JSON array', lambda f: f.report('lef', lambda doc:
                doc['placements']['N']['ports'].update(VDD=[[0, 0, 5, 5]] * 16 + [float('nan')])),
             'LEF readback PORT: invalid inventory or count'),
            ('LEF tokens', oversized_lef_tokens, 'LEF: token count exceeds limit'),
            ('LEF port rectangles', oversized_lef_port, 'LEF: PORT rectangle count exceeds limit'),
            ('netlist cards', lambda f: f.artifact('cdl', lambda raw: raw + b'Mtoo many\n' * 256),
             'CDL: card count exceeds limit'),
            ('netlist card words', lambda f: f.artifact('spice', lambda raw: raw.replace(
                b'Xstage ', b'Xstage ' + b'word ' * 128)), 'SPICE: card count exceeds limit'),
            ('netlist continuation words', lambda f: f.artifact('spice', lambda raw: raw.replace(
                b' CMP CORE\n', b' CMP CORE\n+word ' + b'word ' * 128 + b'\n')), 'SPICE: card count exceeds limit'),
        ))

    def test_collection_limits_accept_the_boundary(self):
        fixture = Fixture()
        fixture.report('gds', lambda doc:
                       doc['shapes'].extend([['metal3', 'fill', FILL]] * (1024 - len(doc['shapes']))))
        fixture.artifact('cdl', lambda raw: raw.replace(
            b'NF=1 M=1\n', b'NF=1 M=1 ' + b' '.join(f'P{i}=1'.encode() for i in range(118)) + b'\n', 1))
        self.expect(fixture, 1, 'CDL: MINP device parameters mismatch')

    def test_donor_report_only_swaps(self):
        controls = {
            'gds': lambda doc: doc['labels'][1].__setitem__(2, [65, 160]),
            'lef': lambda doc: doc['placements']['N']['landings']['VDD'][0][1].__setitem__(0, 570),
            'lvs': lambda doc: doc.update(matched=False),
            'trip': lambda doc: doc['samples']['comparator_mid'].update(rises=2),
            'rebuild': lambda doc: doc.update(second_run_id='donor-second-run'),
        }
        for kind, change in controls.items():
            for paired in (False, True):
                with self.subTest(kind=kind, paired=paired):
                    fixture = Fixture()
                    if paired:
                        fixture.swap_wrapper()
                    donor = deepcopy(fixture)
                    donor.report(kind, change)
                    anchor = fixture.recipient['reports'][kind]
                    fixture.raw_report(kind, donor.bundle['receipts'][kind]['report'], anchor=False)
                    self.assertEqual(fixture.recipient['reports'][kind], anchor)
                    self.expect(fixture, 2, f'{kind} report: recipient report anchor mismatch')

    def test_malformed_and_bounded_inputs_preempt_failure(self):
        class Uninitialized:
            __slots__ = ('report',)

        nested = []
        for _ in range(12001):
            nested = [nested]
        controls = (
            ('missing receipt', lambda f: f.bundle['receipts'].pop('trip'), 'receipts: invalid fields'),
            ('recipient anchor', lambda f: f.recipient['reports'].update(trip=True),
             'recipient trip report anchor: invalid fields'),
            ('recipient digest', lambda f: f.recipient['reports']['trip'].update(sha256=True),
             'recipient trip report anchor: invalid SHA-256'),
            ('wrong run', lambda f: f.report('trip', lambda doc: doc.update(run_id='donor-run'), envelope=True),
             'trip report: wrong kind or recipient run'),
            ('wrong kind', lambda f: f.report('trip', lambda doc: doc.update(kind='lvs'), envelope=True),
             'trip report: wrong kind or recipient run'),
            ('receipt hash', lambda f: f.bundle['receipts']['trip'].update(sha256=HEX),
             'trip report: receipt digest mismatch'),
            ('artifact digest', lambda f: f.bundle['artifacts'].update(gds=b'changed'),
             'recipient: source digest mismatch'),
            ('uninitialized object', lambda f: f.bundle['receipts'].update(trip=object.__new__(Uninitialized)),
             'trip receipt: invalid fields'),
            ('boolean exit code', lambda f: f.bundle['receipts']['trip'].update(exit_code=False),
             'trip exit code: invalid integer'),
            ('huge Python integer', lambda f: f.bundle['receipts']['trip'].update(exit_code=10**4400),
             'trip exit code: invalid integer'),
            ('huge JSON integer', lambda f: f.raw_report('trip', b'{"x":' + b'9' * 4401 + b'}'),
             'trip report: oversized JSON integer'),
            ('JSON depth', lambda f: f.raw_report('trip', b'[' * 12001 + b'0' + b']' * 12001),
             'trip report: JSON depth exceeds limit'),
            ('Python depth', lambda f: f.bundle['receipts']['trip'].update(report=nested),
             'trip report: empty or oversized byte evidence'),
            ('Python nonfinite float', lambda f: f.bundle['receipts']['trip'].update(exit_code=float('nan')),
             'trip exit code: invalid integer'),
            ('boolean coordinate', lambda f: f.report('gds', lambda doc: doc['outline'].__setitem__(0, False)),
             'GDS outline: invalid integer'),
            ('boolean reading', lambda f: f.report('trip', lambda doc: doc['samples']['comparator_mid'].update(
                vin_v=True)), 'trip bench vin_v: invalid decimal'),
            ('boolean match', lambda f: f.report('lvs', lambda doc: doc.update(matched=1)),
             'mixed LVS: invalid match flag'),
            ('rail sample extrema', lambda f: f.report('trip', lambda doc: doc['samples']['comparator_mid'].update(
                high_min_v='1.01')), 'trip bench: inverted rail extrema'),
            ('NaN JSON', lambda f: f.raw_report('trip', b'{"x":NaN}'), 'trip report: non-finite JSON number'),
            ('Inf JSON', lambda f: f.raw_report('trip', b'{"x":Infinity}'), 'trip report: non-finite JSON number'),
            ('Inf decimal string', lambda f: f.report('trip', lambda doc: doc['samples']['comparator_mid'].update(
                vin_v='-Infinity')), 'trip bench vin_v: invalid decimal'),
            ('oversized exponent', lambda f: f.raw_report('trip', b'{"x":1e99}'),
             'trip report: decimal outside evidence bounds'),
            ('duplicate JSON keys', lambda f: f.raw_report('trip', b'{"source":{"x":1,"\\u0078":2}}'),
             'trip report: duplicate JSON key'),
            ('JSON non-UTF-8', lambda f: f.raw_report('trip', b'\xff'), 'trip report: non-UTF-8 evidence'),
            ('text non-UTF-8', lambda f: f.bundle['artifacts'].update(spice=b'\xff'),
             'artifact spice: non-UTF-8 evidence'),
            ('empty report', lambda f: f.raw_report('trip', b''), 'trip report: empty or oversized byte evidence'),
            ('whitespace report', lambda f: f.raw_report('trip', b'  \t'), 'trip report: empty text evidence'),
            ('oversized report', lambda f: f.raw_report('trip', b' ' * (1024**2 + 1)),
             'trip report: empty or oversized byte evidence'),
            ('oversized artifact', lambda f: f.bundle['artifacts'].update(gds=b'x' * (8 * 1024**2 + 1)),
             'artifact gds: empty or oversized byte evidence'),
            ('unbounded kit', lambda f: f.recipient['installed'].update(
                {f'kit/item-{i}': HEX for i in range(256)}), 'recipient: invalid installed inventory'),
            ('unbounded GDS shapes', lambda f: f.report('gds', lambda doc: doc.update(shapes=doc['shapes'] * 64)),
             'GDS shapes: invalid inventory or count'),
            ('unbounded orientation readback', lambda f: f.report('lef', lambda doc: doc['placements']['N'].update(
                ports={'VDD': [[0, 0, 5, 5]] * 17})), 'LEF readback PORT: invalid inventory or count'),
            ('non-ASCII token', lambda f: f.report('trip', lambda doc: doc['roles'].update({'VDD\u00a0': 'supply'})),
             'trip bench roles: invalid ASCII token'),
            ('schema member', lambda f: f.report('trip', lambda doc: doc.pop('roles')), 'trip bench: invalid fields'),
        )
        self.invalid_alone_and_paired(controls)

    def test_unclosed_escaped_quote_input_is_linear(self):
        fixture = Fixture()
        fixture.move_pin_text()
        source = b'{"x":"' + b'\\\"' * (64 * 1024)
        fixture.raw_report('trip', source)
        start = perf_counter()
        self.expect(fixture, 2, 'trip report: malformed JSON')
        self.assertLess(perf_counter() - start, 1.0)

    def test_wrong_bundle_type(self):
        self.assertEqual(verify(object.__new__(object)), ComparatorPackageVerdict(2, 'bundle: invalid fields'))
