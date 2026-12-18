# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The view audit on a made-up library: four rails, made-up models and GDS layers; nothing of any real PDK."""
import ast, importlib.util, json, re, struct, subprocess, sys, tempfile, unittest, unittest.mock
from pathlib import Path

from checks.digital.harvest_replay import body_digest  # the digest as the replay of receipts computes it
from generators.zprobe import view_audit as probe

ROOT = Path(__file__).resolve().parents[1]
ACTIVE, POLY, NWELL, METAL, TABLES = 110, 111, 112, 120, 'cell_rise cell_fall rise_transition fall_transition'.split()
RAILS = dict(VPWR='POWER', VGND='GROUND', VPB='POWER', VNB='GROUND')
PG = dict(VPWR='primary_power', VGND='primary_ground', VPB='nwell', VNB='pwell')
DIALECT = dict(supplies=RAILS, pg_types=PG, power_rail='VPWR', ground_rail='VGND', nmos_models='aln_nfet_[rl]vt',
               pmos_models='aln_pfet_[rl]vt', grid_um=0.005, sealed_name_re='alien_std_', cdl_rail_order=list(RAILS),
               layers=dict(active=[110, 0], poly=[111, 0], nwell=[112, 0], m1=[120, 0], m1a=[120, 0], marker=[124, 0]),
               require_timing_reference=False)
# name: signal inputs, function, Verilog expression, transistors as (name, drain, gate, source, kind)
CELLS = dict(ALN_INV_X1=(['A'], '!A', '~A', [('MN', 'Y', 'A', 'VGND', 'n'), ('MP', 'Y', 'A', 'VPWR', 'p')]),
    ALN_NAND2_X1=(['A', 'B'], '!(A&B)', '~(A & B)', [('MN1', 'Y', 'A', 'N1', 'n'), ('MN2', 'N1', 'B', 'VGND', 'n'),
                                                     ('MP1', 'Y', 'A', 'VPWR', 'p'), ('MP2', 'Y', 'B', 'VPWR', 'p')]))
record = lambda kind, data=b'': struct.pack('>HH', 4 + len(data), kind) + data  # one GDSII record
box = lambda layer, x1, y1, x2, y2, *, datatype=0: record(0x0800) + record(0x0D02, struct.pack('>h', layer)) + record(
    0x0E02, struct.pack('>h', datatype)) + record(0x1003, struct.pack('>10i', *(round(v * 1000) for v in (
        x1, y1, x2, y1, x2, y2, x1, y2, x1, y1)))) + record(0x1100)
label = lambda layer, x, y, *, texttype=0: record(0x0D02, struct.pack('>h', layer)) + record(
    0x1602, struct.pack('>h', texttype)) + record(
    0x1003, struct.pack('>2i', x, y))  # layer, text type and anchor in nm of one text


def views(names=tuple(CELLS)):  # the five views of the named cells, as {file name: text or bytes}
    gds = record(0x0002, struct.pack('>h', 600)) + record(0x0102, bytes(24)) + record(0x0206, b'aln\0') + record(
        0x0305, bytes.fromhex('3e4189374bc6a7f03944b82fa09b5a54'))  # 1 nm database unit
    lef, cdl, verilog = 'SITE aln_site\n SIZE 0.2 BY 2 ;\n SYMMETRY Y ;\nEND aln_site\n', '', ''
    lib = ('library (aln_tt) { delay_model : table_lookup; time_unit : "1ns"; capacitive_load_unit (1, ff); nom_voltage'
           ' : 1.2; operating_conditions (tt) { voltage : 1.2; }\n lu_table_template (t) { variable_1 : input_net_'
           'transition; variable_2 : total_output_net_capacitance; index_1 ("0.01, 0.1"); index_2 ("1, 4"); }\n')
    for name in names:
        inputs, function, expression, fets = CELLS[name]; width, signals = 0.4 * len(inputs) + 0.4, [*inputs, 'Y']
        pins = {p: (0.1 + 0.4 * i, 0.9, 0.3 + 0.4 * i, 1.1) for i, p in enumerate(signals)}
        pins.update(VPWR=(0, 1.9, width, 2), VGND=(0, 0, width, 0.1), VPB=(0, 1.7, 0.1, 1.8), VNB=(0, 0.2, 0.1, 0.3))
        drawn = box(NWELL, 0, 1.2, width, 2) + box(124, 0, 0, width, 2) + b''.join(  # n below p; 124 is a marker
            box(ACTIVE, 0.15 + 0.4 * i, y1, 0.4 + 0.4 * i, y2) + box(POLY, 0.25 + 0.4 * i, y1, 0.3 + 0.4 * i, y2)
            for i in range(len(inputs)) for y1, y2 in ((0.3, 0.5), (1.4, 1.7)))
        lef += f'MACRO {name}\n SIZE {width:g} BY 2 ;\n SYMMETRY Y ;\n SITE aln_site ;\n'
        for pin, rect in pins.items():
            drawn += box(METAL, *rect) + record(0x0C00) + label(METAL, *(round(v * 1000) for v in rect[:2]))
            drawn += record(0x1906, pin.encode() + bytes(len(pin) % 2)) + record(0x1100)
            use, way = RAILS.get(pin, 'SIGNAL'), 'INOUT' if pin in RAILS else 'OUTPUT' if pin == 'Y' else 'INPUT'
            area = ' ANTENNAGATEAREA 0.025 ;\n' if pin in inputs else ' ANTENNADIFFAREA 0.05 ;\n' * (pin == 'Y')
            lef += (f' PIN {pin}\n DIRECTION {way} ;\n USE {use} ;\n{area} PORT\n LAYER m1{"a" * (pin == "VGND")} ;\n'
                    f' RECT {" ".join(f"{v:g}" for v in rect)} ;\n END\n END {pin}\n')
        lef += f'END {name}\n'
        gds += record(0x0502, bytes(24)) + record(0x0606, name.encode() + bytes(len(name) % 2)) + drawn + record(0x0700)
        cdl += f'.subckt {name} {" ".join([*signals, *RAILS])}\n' + ''.join(
            f'{n} {d} {g} {s} {"VNB" if k == "n" else "VPB"} aln_{k}fet_rvt W={"200n" if k == "n" else "300n"} L=50n\n'
            for n, d, g, s, k in fets) + '.ends\n'
        verilog += (f'module {name}({", ".join(signals)}\n`ifdef USE_POWER_PINS\n, {", ".join(RAILS)}\n`endif\n);\n'
                    f'input {", ".join(inputs)};\noutput Y;\n`ifdef USE_POWER_PINS\ninout {", ".join(RAILS)};\n'
                    f'`endif\nassign Y = {expression};\nendmodule\n')
        arc = ' '.join(f'{k} (t) {{ values ("0.02, 0.05", "0.03, 0.06"); }}' for k in TABLES)
        lib += f'cell ({name}) {{ area : {width * 2:g}; ' + ''.join(
            f'pg_pin ({p}) {{ pg_type : {t}; }} ' for p, t in PG.items()) + ''.join(
            f'pin ({p}) {{ direction : input; capacitance : 0.6; }}\n' for p in inputs) + (
            f'pin (Y) {{ direction : output; function : "{function}"; ' + ''.join(
                f'timing () {{ related_pin : "{p}"; timing_sense : negative_unate; {arc} }}' for p in inputs) + '} }\n')
    return {'a.lef': lef, 'a.gds': gds + record(0x0400), 'a.cdl': cdl, 'a.v': verilog, 'a.lib': lib + '}\n'}


SHORT, OPEN, SWAP = (f'gds_cdl_{s}' for s in ('supply_short_in_cdl', 'open_output_net_in_cdl', 'nfet_pfet_model_swap'))
RAIL, VOLTS, PIN = 'lef_gds_power_rail_missing_shape', 'lib_cdl_wrong_voltage_corner', 'lef_gds_pin_rect_outside_gds'
FETS = lambda *rows: ''.join('M{} aln_{}fet_rvt W=200n L=50n\n'.format(*r.rsplit(' ', 1)) for r in rows) + 'MP Y A'
BIASED = FETS('NB XD XD SN VNB n', 'NR SN VPWR VGND VNB n', 'PB XD XD SP VPB p', 'PF SP VGND VPWR VPB p')  # a short
DIODES = lambda n, p: FETS(f'DN XD XD {n} VNB n', f'DP XD XD {p} VPB p')  # two diodes in a row, added before MP
LOW = lambda *rows: FETS('B XD XD VGND VNB n', *rows)  # B holds its net XD low
ROW = lambda g, *more: FETS(f'UP VPWR {g} X VNB n', 'MID X X G VNB n', 'END G G VGND VNB n', *more)  # open: G>X>G
MIRROR = lambda g, *more: FETS('UP G G VPWR VPB p', 'MID X X G VPB p', f'END VGND {g} X VPB p', *more)  # p-channel row
LINK = ('TN H VPWR G VNB n', 'TP H VGND G VPB p')  # a transmission gate that holds H at G
NN, PP = ('TN H VPWR J VNB n', 'TJ J VPWR G VNB n'), ('TP H VGND J VPB p', 'TJ J VGND G VPB p')  # two switches in a row
OFF = (DIODES('VPWR', 'VGND'), LOW('OFF VPWR XD XD VNB n'), LOW('OFF VPWR XD M VNB n', 'ON M VPWR VGND VNB n'),  # open
       ROW('G'), MIRROR('G'), ROW('H', *LINK), MIRROR('H', *LINK), ROW('H', *NN, LINK[1]), MIRROR('H', *PP, LINK[0]))
BRIDGE = lambda x, top: ('a.gds', record(0x0700), box(METAL, x, 0.05, x + 0.02, top) + record(0x0700))  # pin to pin
PAIR = 'VNB aln_{}fet_rvt W=200n L=50n\nMP Y A VPWR VPB aln_{}fet_rvt'.format  # the two model names of the inverter
MOVED = ('a.gds', *(struct.pack('>6H', 6, 0x0D02, METAL, 6, 0x0E02, kind) for kind in (0, 7)))  # metal datatype 0 -> 7
NAMED = ('a.gds', label(METAL, 0, 1900))  # the VPWR label, then moved to another layer, or onto the ground metal
FAULTS = (  # (slug to report, file, clean, faulty). OPEN: output left on the n-well or p-well bias, or floating
    (SHORT, 'a.cdl', 'MP2 Y B VPWR', 'MP2 N1 A VPWR'), (SHORT, 'a.cdl', 'MP Y A VPWR', 'MP VPB A VGND'),
    (SHORT, 'a.cdl', 'VNB aln_nfet', 'VGND aln_nfet'), (OPEN, 'a.cdl', 'MN Y A VGND', 'MN Y A VPB'),
    (OPEN, 'a.cdl', 'Y A VGND', 'Y A NX'), (OPEN, 'a.cdl', 'Y A VGND', 'Y A VNB'), (OPEN, 'a.cdl', 'B VGND', 'B VPB'),
    (SWAP, 'a.cdl', 'VNB aln_nfet_rvt', 'VNB aln_pfet_rvt'), (SHORT, 'a.cdl', 'MP Y A', BIASED),
    (SWAP, 'a.cdl', PAIR(*'np'), PAIR(*'pn')), ('lib_v_missing_port_in_verilog', 'a.v', ', VNB', ''),
    ('lef_gds_offgrid_pin_coord', 'a.lef', 'RECT 0.1 0.9', 'RECT 0.102 0.9'), (PIN, *MOVED),
    ('lib_cdl_negative_delay_entry', 'a.lib', '"0.02, 0.05"', '"-0.02, 0.05"'), (RAIL, *MOVED),
    ('lef_lib_pg_use_mismatch', 'a.lib', 'pg_type : pwell', 'pg_type : primary_ground'), (RAIL, *BRIDGE(0.04, 0.25)),
    (RAIL, *NAMED, label(123, 0, 1900)), (RAIL, *NAMED, label(METAL, 0, 0)), (RAIL, *BRIDGE(0.74, 1.95)),
    (PIN, *BRIDGE(0.6, 0.95)), (SHORT, 'a.cdl', 'MP Y A', DIODES('VGND', 'VPWR')),
    (SHORT, 'a.cdl', 'MP Y A', ROW('VPWR')), (SHORT, 'a.cdl', 'MP Y A', MIRROR('H', LINK[0])),  # half a link: doubt
    (SHORT, 'a.cdl', 'MP Y A', MIRROR('H', *NN)), (SHORT, 'a.cdl', 'MP Y A', ROW('VPWR', *NN, LINK[1])))
STRAP = box(121, 0.74, 0.04, 0.76, 1.96) + box(122, 0.745, 1.945, 0.755, 1.955) + box(122, 0.745, 0.045, 0.755, 0.055)
REFUSED = (  # not read as a tool reads it (node 0, three-state, pin groups of one line), or a route through vias
    ('a.gds', record(0x0700), STRAP + record(0x0700)), ('a.cdl', 'Y A VGND', 'Y A 0'), ('a.cdl', 'MP Y A', 'MP Y gnd'),
    ('a.lib', '}\npin (Y)', '} pin (Y)'), ('a.lib', 'function : "!A";', 'function : "!A"; three_state : "A";'))


SHARED, SPLIT = ((0, 1.2, 0.8, 2),), ((0, 1.2, 0.8, 1.82), (0.12, 1.815, 0.8, 2), (0, 1.87, 0.1, 2))  # n-wells
WRONG = ((0, 1.2, 0.8, 1.7), (0.12, 1.695, 0.8, 2), (0, 1.87, 0.8, 2), (0, 1.705, 0.1, 1.81))  # PMOS in the VPWR well


def tapped(ys, wells, implants):  # the inverter with a contacted tap island at each height, 126 being the contact
    drawn = b''.join(box(NWELL, *w) for w in wells) + (box(125, .15, .3, .4, .5) + box(127, .15, 1.4, .4, 1.7))*implants
    for y in ys:
        drawn += box(ACTIVE, .02, y - .035, .08, y + .035) + box(126, .04, y - .01, .06, y + .01)
        drawn += box(125 if y > 1.2 else 127, .01, y - .04, .09, y + .04) * implants
    return 'a.gds', box(NWELL, *SHARED[0]), drawn


IMPLANTS = dict(DIALECT['layers'], nimplant=[125, 0], pimplant=[127, 0], contact=[126, 0])
MARKERS = {dict(nimplant='marker_nplus', pimplant='marker_pplus').get(n, n): v for n, v in IMPLANTS.items()}
WIRES = lambda *rects: b''.join(box(METAL, *r) for r in rects)
CUTS = lambda *points: b''.join(box(126, x - .005, y - .005, x + .005, y + .005) for x, y in points)
ROUTED = box(POLY, .25, .48, .3, 1.42) + WIRES(  # the inverter wired: sources to the rails, drains to Y, A to its gates
    (.19, .045, .21, .41), (.19, 1.54, .21, 1.955), (.34, .39, .36, 1.56), (.35, 1.04, .51, 1.06)) + CUTS(
    (.2, .4), (.2, 1.55), (.35, .4), (.35, 1.55), (.275, 1))
# One n-well inside the cell, and in it a contacted n+ tap on its own metal; then that metal taken to VPB or to Y
INNER = (.1, 1.25, .7, 1.85)
ISLAND = box(ACTIVE, .5, 1.74, .56, 1.8) + box(125, .49, 1.73, .57, 1.81) + WIRES((.51, 1.75, .55, 1.79)) + CUTS(
    (.53, 1.77))
TO_VPB, TO_Y = WIRES((.05, 1.75, .52, 1.77)), WIRES((.52, 1.05, .54, 1.76))
BUTTED = box(ACTIVE, .05, 1.65, .16, 1.74) + box(125, .05, 1.65, .15, 1.74) + box(
    125, .15, 1.7, .16, 1.74)  # the VPB tap butted into the PMOS, every part of its active under an implant
TAIL = box(ACTIVE, .39, 1.6, .46, 1.69) + box(125, .4, 1.6, .46, 1.69)  # an n+ tap butted to the PMOS drain; then on Y
Y_ON_TAIL = WIRES((.42, 1.64, .52, 1.66), (.5, 1.05, .52, 1.66)) + CUTS((.43, 1.65))


def inverter(wells, extra=b'', top=1.7):  # the inverter with implants over its transistors (p+ up to `top`),
    return 'a.gds', box(NWELL, *SHARED[0]), b''.join(box(NWELL, *w) for w in wells) + box(  # these n-wells and more
        125, .15, .3, .4, .5) + box(127, .15, 1.4, .4, top) + extra


def wired(sti=False, skip=None):  # the NAND2 routed: both n gates on one active, every gate, end and body contacted
    drawn = box(ACTIVE, .4, 1.4, .55, 1.7) + box(127, .15, 1.4, .8, 1.7)  # with `sti` a 20 nm gap between the n gates
    drawn += box(ACTIVE, .4, .3, .45, .5) + box(ACTIVE, .47, .3, .55, .5) if sti else box(ACTIVE, .4, .3, .55, .5)
    drawn += box(POLY, .25, .49, .3, 1.41) + box(POLY, .65, .49, .7, 1.41) + WIRES(
        (.19, .39, .21, .66), (.19, .64, 1.01, .66), (.99, .64, 1.01, 1.31), (.19, 1.29, 1.01, 1.31),
        (.19, 1.29, .21, 1.56), (.74, 1.29, .76, 1.56), (.74, .045, .76, .41), (.49, 1.54, .51, 1.96))
    points = (.2, .4), (.75, .4), (.2, 1.55), (.75, 1.55), (.5, 1.55), (.275, 1), (.675, 1)
    drawn += CUTS(*(p for p in points if p != skip))
    for y, implant in ((.25, 127), (1.75, 125)):  # a tap for each body pin
        drawn += box(ACTIVE, .02, y - .035, .08, y + .035) + box(implant, .01, y - .04, .09, y + .04) + CUTS((.05, y))
    return drawn


def fixed_via(name, *layers):
    shapes = ''.join(f' LAYER {n} ;\n RECT -0.005 -0.005 0.005 0.005 ;\n' for n in layers)
    return f'VIA {name} DEFAULT\n{shapes}END {name}\n'


def tech_layer(name, kind):
    return f'LAYER {name}\n TYPE {kind} ;\nEND {name}\n'


END_CELL = record(0x0700)
GROUND_VIA = box(122, .745, .025, .755, .035)
VPB_VIA = box(122, .045, 1.745, .055, 1.755)


def local_nand2(upper, *, reversed_vias=False):
    base = views(['ALN_NAND2_X1'])
    drawn = base['a.gds'].replace(END_CELL, wired() + box(125, .15, .3, .8, .5) + END_CELL)
    # Upper routing geometry and pin labels use datatype and text type 1.
    metal = record(0x0D02, struct.pack('>h', METAL))
    for kind in (0x0E02, 0x1602):
        drawn = drawn.replace(metal + record(kind, b'\0\0'), metal + record(kind, b'\0\1'))
    # Ground reaches its upper route by a via down at the rail, away from the contact.
    local = box(METAL, .74, .02, .76, .41) + box(METAL, .04, 1.74, .06, 1.76)
    for x, y in ((.2, .4), (.2, 1.55), (.75, 1.55), (.5, 1.55), (.275, 1), (.675, 1), (.05, .25)):
        local += box(METAL, x - .01, y - .01, x + .01, y + .01)
        local += box(122, x - .005, y - .005, x + .005, y + .005)
    base['a.gds'] = drawn.replace(END_CELL, local + END_CELL)
    base['a.lef'] = re.sub(r'LAYER m1a? ;', f'LAYER {upper} ;', base['a.lef'])
    layers = {k: v for k, v in IMPLANTS.items() if k != 'm1a'}
    layers.update(local_wire=[120, 0], m1=[120, 1], via1=[122, 0])
    layers[upper] = [120, 1]
    stack = (tech_layer('active', 'MASTERSLICE') + tech_layer('poly', 'MASTERSLICE')
             + tech_layer('contact', 'CUT') + tech_layer('local_wire', 'ROUTING')
             + tech_layer('via1', 'CUT') + tech_layer(upper, 'ROUTING'))
    via_layers = (('AC_LI', 'active', 'contact', 'local_wire'), ('PO_LI', 'poly', 'contact', 'local_wire'),
                  ('LI_M1', 'local_wire', 'via1', upper))
    vias = ''.join(fixed_via(name, *(ends[::-1] if reversed_vias else ends)) for name, *ends in via_layers)
    if reversed_vias:  # the two definitions of the routing via must resolve to the same endpoints
        vias += fixed_via('LI_M1_ALT', 'local_wire', 'via1', upper)
    return base, layers, stack, vias


def shifted(files, dx, origin):  # every GDS point and LEF rectangle moved by dx um, with the ORIGIN for it or none
    gds, at = bytearray(files['a.gds']), 0
    while at < len(gds):
        size, kind = struct.unpack_from('>HH', gds, at)
        for x in range(at + 4, at + size, 8) if kind == 0x1003 else ():
            struct.pack_into('>i', gds, x, struct.unpack_from('>i', gds, x)[0] + round(dx * 1000))
        at += size
    lef = re.sub(r'RECT (\S+) (\S+) (\S+)', lambda m: f'RECT {float(m[1]) + dx:g} {m[2]} {float(m[3]) + dx:g}',
                 files['a.lef']).replace(' SIZE 0.8 BY', f' ORIGIN {-dx:g} 0 ;\n' * origin + ' SIZE 0.8 BY')
    return dict(files, **{'a.gds': bytes(gds), 'a.lef': lef})


class AlienViewAuditTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.views, self.folder = views(), self.root / 'views'; self.folder.mkdir(); self.write()
    def write(self, name=None, old='', new=''):
        self.assertIn(old, self.views.get(name, old))
        for file, view in self.views.items():
            view = view.replace(old, new) if file == name else view
            (self.folder / file).write_bytes(view if isinstance(view, bytes) else view.encode())
    def judge(self, fault=(), **change):  # the views are written anew, clean but for the stated fault
        self.write(*fault); found = probe.audit_directory(self.folder, dialect=dict(DIALECT, **change))
        self.assertEqual(found.get('sha256'), body_digest({k: v for k, v in found.items() if k != 'sha256'}))
        return found['verdict'], sorted({f['defect_slug'] for f in found.get('findings', ())}), found

    def test_clean_fault_and_repair(self):
        verdict, slugs, found = self.judge()
        self.assertEqual((verdict, slugs, found['metrics']['waveform_bytes_retained']), ('PASS', [], 0), found)
        self.assertEqual(found['metrics']['detected_count'], found['metrics']['injected_count'])
        self.assertGreater(found['metrics']['n_defect_rules_applied'], 25)
        for slug, *fault in FAULTS:
            verdict, slugs, found = self.judge(fault)
            self.assertEqual((verdict, probe.exit_code(found)), ('FAIL', 1), fault); self.assertIn(slug, slugs, fault)
            self.assertEqual(self.judge()[:2], ('PASS', []), fault)
        [self.assertNotIn(SHORT, self.judge(('a.cdl', 'MP Y A', new))[1], new) for new in OFF]; self.write()
        ordered = json.loads(json.dumps(DIALECT, sort_keys=True))  # the order of JSON keys means nothing
        self.assertEqual(probe.audit_directory(self.folder, dialect=ordered)['verdict'], 'PASS')
        self.write('a.lib', '(aln_tt)', '(zpdk45_std__tt_1p00V_27C__max)')  # a project name in another dialect
        self.assertFalse(probe._audit.load_views(self.folder, dialect=probe.dialect_from_json(DIALECT))['a.lib']['ref'])
        fault = ('a.lib', '(aln_tt)', '(aln_io_1p8V_core_tt)')  # a name states a voltage only where a dialect says so
        self.assertEqual((self.judge(fault)[0], self.judge(fault, voltage_in_name=True)[1]), ('PASS', [VOLTS]))
        [self.assertEqual(self.judge(fault)[0], 'UNSUPPORTED', fault) for fault in REFUSED]
        alias = dict(DIALECT['layers'], m2=[121, 0], nwell_bias_bus=[121, 0])  # one conductor with a well-like name too
        self.assertEqual(self.judge(REFUSED[0], layers=alias)[0], 'UNSUPPORTED')
    def test_a_well_joins_its_taps(self):  # with implant layers, and without them: then a tap is an active with no gate
        self.views = views(['ALN_INV_X1'])
        roles = dict(DIALECT['layers'], nimplant=[125, 0], pimplant=[127, 0])
        for implants in (False, True):
            layers = roles if implants else DIALECT['layers']
            for ys, wells, verdict in (((1.75, 1.95), SHARED, 'UNSUPPORTED'), ((1.75, 1.95), SPLIT, 'PASS'),
                                       ((.05, .25), SHARED, 'UNSUPPORTED'), ((.25,), SHARED, 'PASS'),
                                       ((.05,), SHARED, 'UNSUPPORTED'), ((1.95,), SHARED, 'UNSUPPORTED'),  # wrong body
                                       ((1.75, 1.95), WRONG, 'UNSUPPORTED'), ((1.75,), WRONG, 'UNSUPPORTED')):
                found = self.judge(tapped(ys, wells, implants), layers=layers)
                self.assertEqual(found[0], verdict, (implants, ys, wells, found[2]))
        for wells, verdict in ((SHARED, 'UNSUPPORTED'), (SPLIT, 'PASS')):
            file, old, new = tapped((1.75, 1.95), wells, True)
            for layers in (roles, DIALECT['layers']):
                self.assertEqual(self.judge((file, old, new + BUTTED), layers=layers)[0], verdict, (wells, layers))
        layers = {('marker_n' if n == 'nwell' else n): v for n, v in roles.items()}  # no n-well role: one unnamed well
        for y, verdict in ((1.75, 'PASS'), (1.95, 'UNSUPPORTED')):
            self.assertEqual(self.judge(tapped((y,), SHARED, True), layers=layers)[0], verdict, y)
    def test_a_channel_needs_its_well(self):  # the implant says p or n, and the well must agree
        self.views = views(['ALN_INV_X1'])
        pwell = box(128, 0, 0, .8, 1.1)
        for layers, wells, extra, verdict in (
                (IMPLANTS, SHARED, b'', 'PASS'), (IMPLANTS, ((0, 1.75, .8, 2),), b'', 'FAIL'),  # n-well off the PMOS
                (IMPLANTS, ((0, 1.55, .8, 2),), b'', 'FAIL'), (IMPLANTS, ((0, 0, .8, 2),), b'', 'FAIL'),  # half; NMOS
                (MARKERS, ((0, 1.75, .8, 2),), b'', 'FAIL'), (dict(IMPLANTS, pwell=[128, 0]), SHARED, pwell, 'PASS'),
                (dict(IMPLANTS, pwell=[128, 0]), SHARED, b'', 'FAIL')):
            found = self.judge(inverter(wells, extra), layers=layers)
            self.assertEqual(found[0], verdict, (wells, found[2]))
            if verdict == 'FAIL':
                self.assertIn('gds_cdl_missing_transistor_in_cdl', found[1], wells)  # the count of gates
                restored = inverter(SHARED, pwell * ('pwell' in layers))
                self.assertEqual(self.judge(restored, layers=layers)[0], 'PASS', wells)
        for ys in ((.25, 1.75, 1.95), ()):  # all wired, with and without taps: still FAIL, though routes are in doubt
            for wells, verdict in ((((0, 1.75, .8, 2),), 'FAIL'), (SPLIT, 'PASS')):
                file, old, new = tapped(ys, wells, True)
                self.assertEqual(self.judge((file, old, new + ROUTED), layers=IMPLANTS)[0], verdict, (ys, wells))
    def test_a_tap_in_an_inner_well_reaches_the_body_rail(self):  # no neighbour can bias a well inside the cell
        self.views = views(['ALN_INV_X1'])
        for layers in (IMPLANTS, MARKERS):
            for wells, extra, verdict in (
                    ((INNER,), ISLAND, 'UNSUPPORTED'), ((INNER,), ISLAND + TO_VPB, 'PASS'),
                    ((INNER,), ISLAND + TO_Y, 'UNSUPPORTED'), ((INNER,), ISLAND + TO_VPB + TO_Y, 'FAIL'),
                    ((INNER,), b'', 'UNSUPPORTED'),  # no tap at all
                    (SHARED, ISLAND, 'PASS')):  # a well on the cell edge may be biased by a neighbour
                found = self.judge(inverter(wells, extra), layers=layers)
                self.assertEqual(found[0], verdict, (wells, extra == ISLAND, found[2]))
        diode = ISLAND.replace(box(125, .49, 1.73, .57, 1.81), box(127, .49, 1.73, .57, 1.81))  # p+ in the n-well
        for layers, verdicts in ((IMPLANTS, ('PASS', 'UNSUPPORTED')),  # without implant roles it looks like the tap
                                 (dict(DIALECT['layers'], contact=[126, 0]), ('UNSUPPORTED', 'UNSUPPORTED'))):
            for extra, verdict in zip((ISLAND, diode), verdicts):
                found = self.judge(inverter((INNER,), extra + TO_VPB), layers=layers)
                self.assertEqual(found[0], verdict, (layers, extra == diode, found[2]))
        tap = box(ACTIVE, .5, .6, .56, .66) + box(127, .49, .59, .57, .67) + WIRES((.51, .61, .55, .65)) + CUTS(
            (.53, .63))
        for extra, verdict in ((b'', 'UNSUPPORTED'), (tap, 'UNSUPPORTED'),  # the same for a p-well inside the cell
                               (tap + WIRES((.05, .26, .07, .63), (.05, .62, .52, .64)), 'PASS')):
            found = self.judge(inverter(SHARED, box(128, .1, .2, .7, .7) + extra),
                               layers=dict(IMPLANTS, pwell=[128, 0]))
            self.assertEqual(found[0], verdict, found[2])
        self.views['a.cdl'] = self.views['a.cdl'].replace('VPB aln', 'VPWR aln').replace('VNB aln', 'VGND aln')
        blind = dict(DIALECT['layers'], contact=[126, 0], marker_x=[125, 0], marker_y=[127, 0])  # no implant roles:
        for extra in (b'', ISLAND + WIRES((.19, 1.75, .52, 1.77))):  # no tap, or an island that may be one
            found = self.judge(inverter((INNER,), ROUTED + extra), layers=blind, pmos_bulk='VPWR', nmos_bulk='VGND')
            self.assertEqual(found[0], 'UNSUPPORTED', found[2])
    def test_a_tap_needs_a_drawn_connection_to_its_pin(self):
        self.views, layers = views(['ALN_INV_X1']), dict(IMPLANTS, m2=[121, 0])
        stub, strap = WIRES((.05, 1.75, .3, 1.77)), box(121, .25, 1.75, .53, 1.77)  # M1 to .3, then M2 with no via
        corner = stub + WIRES((.3, 1.77, .52, 1.78))  # meets the stub at one point only
        for extra, verdict in ((ISLAND + stub + strap, 'UNSUPPORTED'), (ISLAND + TO_VPB + strap, 'PASS'),
                               (ISLAND + corner, 'UNSUPPORTED'), (ISLAND + TO_VPB, 'PASS'),
                               (ISLAND.replace(CUTS((.53, 1.77)), b'') + TO_VPB, 'UNSUPPORTED')):  # no contact
            found = self.judge(inverter((INNER,), extra), layers=layers)
            self.assertEqual(found[0], verdict, found[2])
        vpb = 'RECT 0 1.7 0.1 1.8 ;\n'  # the tap metal stated as a second shape of VPB, with nothing drawn between
        self.views['a.lef'] = self.views['a.lef'].replace(vpb, vpb + ' RECT 0.51 1.75 0.55 1.79 ;\n')
        self.assertEqual(self.judge(inverter((INNER,), ISLAND), layers=layers)[0], 'UNSUPPORTED')
        self.assertEqual(self.judge(inverter((INNER,), ISLAND + TO_VPB), layers=layers)[0], 'PASS')
    def test_the_cell_box_follows_the_lef_origin(self):
        base = views(['ALN_INV_X1'])
        for dx in (.3, -.3):
            for wells, extra, origin, verdict in (
                    ((INNER,), b'', True, 'UNSUPPORTED'), ((INNER,), ISLAND, True, 'UNSUPPORTED'),
                    ((INNER,), ISLAND + TO_VPB, True, 'PASS'), (SHARED, ISLAND, True, 'PASS'),  # a well on the edge
                    (SHARED, ISLAND, False, 'UNSUPPORTED')):  # moved, and no ORIGIN says so
                file, old, new = inverter(wells, extra)
                self.views = shifted(dict(base, **{file: base[file].replace(old, new)}), dx, origin)
                found = self.judge(layers=IMPLANTS)
                self.assertEqual(found[0], verdict, (dx, origin, found[2]))
        self.views = base
        self.assertEqual(self.judge(('a.lef', ' SIZE 0.8 BY', ' ORIGIN 0 ;\n SIZE 0.8 BY'))[0], 'UNSUPPORTED')
    def test_a_channel_needs_a_source_and_a_drain(self):  # implanted active on both sides of the gate
        self.views = views(['ALN_INV_X1'])
        file, old, new = inverter(SHARED)
        for layers in (IMPLANTS, MARKERS):
            for layer, y1, y2 in ((125, .3, .5), (127, 1.4, 1.7)):
                for x1, x2 in ((.25, .4), (.15, .3)):  # the implant ends at one edge of the gate
                    cut = new.replace(box(layer, .15, y1, .4, y2), box(layer, x1, y1, x2, y2))
                    self.assertNotEqual(cut, new)
                    found = self.judge((file, old, cut), layers=layers)
                    self.assertEqual(found[:2], ('FAIL', ['gds_cdl_missing_transistor_in_cdl']), (layer, x1, found[2]))
                    self.assertEqual(self.judge((file, old, new), layers=layers)[:2], ('PASS', []), (layer, x1))
    def test_implants_cover_the_whole_source_and_drain(self):
        self.views = views(['ALN_INV_X1'])
        file, old, new = inverter(SHARED)
        plus = lambda *spans: b''.join(box(127, x1, 1.4, x2, y2) for x1, x2, y2 in spans)  # in place of the p+ box
        gate = (.25, .3, 1.7)
        for spans, extra in (
                (((.15, .3, 1.7), (.3, .4, 1.5)), b''), (((.15, .25, 1.5), gate, (.3, .4, 1.7)), b''),  # narrow strip
                (((.15, .23, 1.7), (.25, .4, 1.7)), b''), (((.15, .25, 1.7), gate, (.32, .4, 1.7)), b''),  # 0.02 gap
                (((.15, .23, 1.7), (.25, .4, 1.7)), box(125, .23, 1.4, .25, 1.7)),  # the gap filled with n+
                (((.15, .4, 1.6),), box(127, .15, 1.6, .3, 1.7)),  # the same strip, beside one side only
                (((.15, .4, 1.7),), box(ACTIVE, .4, 1.4, .5, 1.7))):  # bare active further out
            bad = new.replace(plus((.15, .4, 1.7)), plus(*spans) + extra)
            self.assertNotEqual(bad, new)
            for layers in (IMPLANTS, MARKERS):
                found = self.judge((file, old, bad), layers=layers)
                self.assertEqual(found[:2], ('FAIL', ['gds_cdl_missing_transistor_in_cdl']), (spans, found[2]))
                self.assertEqual(self.judge((file, old, new), layers=layers)[:2], ('PASS', []), spans)
    def test_a_cut_in_a_shared_diffusion_opens_the_series_node(self):  # NAND2 with both n gates on one active
        self.views = views(['ALN_NAND2_X1'])
        self.views['a.gds'] = self.views['a.gds'].replace(box(ACTIVE, .55, .3, .8, .5), b'').replace(
            box(ACTIVE, .15, .3, .4, .5), box(ACTIVE, .15, .3, .8, .5))
        whole, halves = box(125, .15, .3, .8, .5), box(125, .15, .3, .45, .5) + box(125, .5, .3, .8, .5)
        other, fill = box(127, .45, .3, .5, .5), box(125, .45, .3, .5, .5)  # p+ or n+ in the 0.05 um gap
        taps, strap = CUTS((.4, .4), (.55, .4)), WIRES((.39, .38, .47, .42), (.47, .38, .56, .42))
        apart = WIRES((.39, .38, .45, .42), (.5, .38, .56, .42))
        for layers in (IMPLANTS, MARKERS):
            for name, drawn, verdict in (
                    ('clean', whole, 'PASS'), ('bare break', halves, 'FAIL'), ('p+ break', halves + other, 'FAIL'),
                    ('repaired', halves + fill, 'PASS'), ('contacts only', halves + other + taps, 'FAIL'),
                    ('two metals', halves + other + taps + apart, 'FAIL'),
                    ('metal1 strap', halves + other + taps + strap, 'PASS'),
                    ('n+ passes by the p+', halves + box(125, .45, .42, .5, .5) + box(127, .45, .3, .5, .42), 'PASS')):
                gds = box(127, .15, 1.4, .4, 1.7) + box(127, .55, 1.4, .8, 1.7) + drawn + record(0x0700)
                found = self.judge(('a.gds', record(0x0700), gds), layers=layers)
                slugs = ['gds_cdl_missing_transistor_in_cdl'] * (verdict == 'FAIL')
                self.assertEqual(found[:2], (verdict, slugs), (name, found[2]))
    def test_a_wired_cell_must_have_the_nets_of_the_cdl(self):  # the NAND2 on four rails, every net routed
        base, clean = views(['ALN_NAND2_X1']), ('PASS', [])
        broken, refused = ('FAIL', ['gds_cdl_missing_transistor_in_cdl']), ('UNSUPPORTED', [])
        layers = dict(IMPLANTS, m2=[121, 0], via1=[122, 0])
        whole, halves = box(125, .15, .3, .8, .5), box(125, .15, .3, .45, .5) + box(125, .47, .3, .8, .5)
        cut = halves + box(127, .45, .3, .47, .5)  # a p+ stripe between the two n gates
        lands = CUTS((.4, .4), (.52, .4)) + WIRES((.38, .38, .42, .42), (.5, .38, .54, .42))
        strap, one = WIRES((.39, .39, .53, .41)), box(122, .395, .395, .405, .405)
        upper = box(121, .38, .38, .54, .42) + one  # metal2 with one via; then with both
        both = upper + box(122, .515, .395, .525, .405)
        shunt = WIRES((.39, .24, .41, .4), (.05, .24, .41, .26))  # from the middle node to the VNB pin
        for name, change, drawn, expected, roles in (
                ('continuous', {}, whole, clean, layers), ('opposite', {}, cut, broken, layers),
                ('m1', {}, cut + lands + strap, clean, layers), ('m2', {}, cut + lands + both, clean, layers),
                ('missing via', {}, cut + lands + upper, broken, layers),
                ('STI', dict(sti=True), whole, broken, layers),
                ('body shunt', {}, cut + lands + strap + shunt, broken, layers), ('again', {}, whole, clean, layers),
                ('shunt on whole active', {}, whole + lands + strap + shunt, broken, layers),
                ('open gate', dict(skip=(.675, 1)), whole, broken, layers),
                ('open source', dict(skip=(.75, .4)), whole, broken, layers),
                ('unmapped upper layers', {}, cut + lands + both, refused, IMPLANTS),
                ('unmapped shunt', {}, whole + lands + box(121, .38, .24, .54, .42) + both + box(
                    122, .495, .245, .505, .255) + WIRES((.05, .24, .51, .26)), refused, IMPLANTS),
                ('no contact role', {}, whole, refused, {n: v for n, v in layers.items() if n != 'contact'})):
            self.views = dict(base, **{'a.gds': base['a.gds'].replace(record(0x0700), wired(
                **change) + drawn + record(0x0700))})
            found = self.judge(layers=roles)
            self.assertEqual(found[:2], expected, (name, found[2]))
        # fingers: two series stacks, each with a middle node of its own, are the M=2 stack of the CDL
        parsed = probe._audit.parse_cdl_subckts(base['a.cdl'].replace('W=200n', 'W=200n M=2'),
                                                probe.dialect_from_json(DIALECT))['ALN_NAND2_X1']
        N, P = ('n', .05, .2), ('p', .05, .3)  # (polarity, length, width)
        stack = lambda n, low=None: [(N, 'A', 'Y', n), (N, 'B', low or n, 'VGND')]
        cell = dict(dialect=probe.dialect_from_json(dict(DIALECT, layers=IMPLANTS)), cdl=parsed,
                    fets={N: 4, P: 2}, channels={N: 4, P: 2})
        pull_up = [(P, g, 'Y', 'VPWR') for g in 'AB']
        for drawn, same in ((stack(1) + stack(2), True), (stack(1) + stack(1), True),
                            (stack(1) + stack(2, 3), False), (stack(1, 3) + stack(2, 4), False)):
            with unittest.mock.patch.object(probe._audit, '_extract', lambda c: drawn + pull_up):
                self.assertEqual(not probe._audit._net_errors(cell), same, drawn)
    def test_pin_labels_open_routes_and_sizes_per_device(self):  # the routed NAND2, in these variations
        self.views = base = views(['ALN_NAND2_X1'])
        clean, broken, refused = ('PASS', []), ('FAIL', ['gds_cdl_missing_transistor_in_cdl']), ('UNSUPPORTED', [])
        points = (.2, .4), (.75, .4), (.2, 1.55), (.75, 1.55), (.5, 1.55), (.275, 1), (.675, 1)
        whole = wired() + box(125, .15, .3, .8, .5)
        bare = whole
        for point in points:
            bare = bare.replace(CUTS(point), b'')  # the body taps stay contacted
        stubs = whole  # then every wire to a pin gone, the seven cuts kept
        for rect in ((.19, .39, .21, .66), (.19, .64, 1.01, .66), (.99, .64, 1.01, 1.31), (.19, 1.29, 1.01, 1.31),
                     (.19, 1.29, .21, 1.56), (.74, 1.29, .76, 1.56), (.74, .045, .76, .41), (.49, 1.54, .51, 1.96)):
            stubs = stubs.replace(WIRES(rect), b'')
        wide = whole + box(ACTIVE, .15, .25, .4, .32) + box(125, .15, .25, .4, .32) + box(POLY, .25, .25, .3, .32)
        longer = whole + box(POLY, .65, .3, .72, .5)  # the B-gated n channel is then 70 nm long
        sized = lambda row, old, new: '\n'.join(
            v.replace(old, new) if v.startswith(row + ' ') else v for v in base['a.cdl'].split('\n'))
        pin_cut = box(122, .505, .91, .515, .92)
        def upper(layer, *vias):  # B through metal2 (layer, 1): from its metal1 pin to the metal1 pad on its gates
            m2 = box(layer, .49, .82, .69, .93).replace(*(struct.pack('>3H', 6, 0x0E02, kind) for kind in (0, 1)))
            return whole.replace(CUTS((.675, 1)), b'') + WIRES((.66, .82, .69, .85)) + CUTS((.675, .84)) + m2 + box(
                122, .67, .835, .68, .845) + b''.join(vias)
        def typed(kind):  # the label of pin B with this GDS text type
            at = base['a.gds'].index(record(0x1906, b'B\0'))
            head = base['a.gds'][:at].rsplit(record(0x0C00), 1)
            return record(0x0C00).join((head[0], head[1].replace(
                record(0x1602, bytes(2)), record(0x1602, struct.pack('>h', kind))))) + base['a.gds'][at:]
        for name, drawn, expected, change in (
                ('clean', whole, clean, {}), ('one terminal cut gone', whole.replace(CUTS(points[6]), b''), broken, {}),
                ('all terminal cuts gone', bare, broken, {}), ('restored', whole, clean, {}),
                ('no wire reaches a pin', stubs, broken, {}),
                ('widths match', wide, clean, dict(cdl=sized('MN1', '200n', '250n'))),
                ('widths exchanged', wide, broken, dict(cdl=sized('MN2', '200n', '250n'))),
                ('lengths match', longer, clean, dict(cdl=sized('MN2', '50n', '70n'))),
                ('lengths exchanged', longer, broken, dict(cdl=sized('MN1', '50n', '70n'))),
                ('B via', upper(120, pin_cut), clean, dict(m2=120)),
                ('B via missing', upper(120), broken, dict(m2=120)),
                ('B via missing distinct', upper(121), broken, dict(m2=121)),
                ('B via restored', upper(120, pin_cut), clean, dict(m2=120)),
                ('label type of metal2', whole, refused, dict(m2=120, gds=typed(1))),
                ('label type of neither', whole, refused, dict(m2=120, gds=typed(5))),
                ('label type, one metal', whole, clean, dict(gds=typed(5)))):
            self.views = dict(base, **{'a.cdl': change.get('cdl', base['a.cdl']), 'a.gds': change.get(
                'gds', base['a.gds']).replace(record(0x0700), drawn + record(0x0700))})
            roles = dict(IMPLANTS, via1=[122, 0], **({'m2': [change['m2'], 1]} if 'm2' in change else {}))
            found = self.judge(layers=roles)
            self.assertEqual(found[:2], expected, (name, found[2]))
    def test_stepped_gates_pin_purpose_layers_and_labels_without_text_type(self):  # the routed NAND2 again
        self.views = base = views(['ALN_NAND2_X1'])
        clean, broken = ('PASS', []), 'gds_cdl_missing_transistor_in_cdl'
        whole, gate = wired() + box(125, .15, .3, .8, .5), box(POLY, .25, .3, .3, .5)
        one = lambda kind, data: data.replace(*(struct.pack('>3H', 6, kind, v) for v in (0, 1)))  # datatype, text type
        head, ground, tail = base['a.gds'].partition(record(0x1906, b'VGND'))
        named = head[:-30] + one(0x1602, head[-30:]) + ground + tail  # the ground label on the pin purpose
        purpose = lambda y: one(0x0E02, box(METAL, 0, 0, 1.2, y))
        tiles = lambda x: base['a.gds'].replace(gate, box(POLY, .25, .3, x, .4) + box(POLY, .25, .4, .3, .5))
        marked, short = whole + purpose(.1), WIRES((.04, .05, .06, .95))  # then ground pin metal to pin A
        opened = marked.replace(CUTS((.75, .4)), b'')
        bad = ('FAIL', [broken])
        for name, gds, drawn, expected in (
                ('stepped', tiles(.29), marked, ('UNSUPPORTED', [])), ('gate of two tiles', tiles(.3), marked, clean),
                ('pin-purpose', named, marked, clean), ('pin-purpose open', named, opened, bad),
                ('drawing label', base['a.gds'], marked, clean),
                ('overhang', named, whole + purpose(.15), ('FAIL', [RAIL])),
                ('short', named, marked + short, ('FAIL', [broken, RAIL])), ('repair', named, marked, clean)):
            self.views = dict(base, **{'a.gds': gds.replace(record(0x0700), drawn + record(0x0700))})
            if name == 'overhang':  # LEF states pin metal where only the marker is drawn
                self.views['a.lef'] = base['a.lef'].replace('RECT 0 0 1.2 0.1 ;', 'RECT 0 0 1.2 0.15 ;')
            found = self.judge(layers=dict(IMPLANTS, m1a=[120, 1]))
            self.assertEqual(found[:2], expected, (name, found[2]))
            self.assertIn('no rectangle' if name == 'stepped' else '', found[2]['summary'], name)
        audit, dialect = probe._audit, probe.dialect_from_json(DIALECT)
        self.views = base; self.write()
        library, = audit.load_views(self.folder, dialect=dialect).values()
        expected = audit.audit_views(library)
        for cell in library['gds'].values():  # labels as (layer, x, y), the form without the text type
            cell['labels'] = {text: {a[:3] for a in found} for text, found in cell['labels'].items()}
        self.assertEqual(audit.audit_views(library), expected)
        two = probe.dialect_from_json(dict(DIALECT, layers=dict(DIALECT['layers'], m2=[120, 1])))
        self.assertRaisesRegex(ValueError, 'ambiguous conductor', audit.audit_views, dict(library, dialect=two))

    def test_declared_routing_layer_on_a_shared_gds_number_needs_its_via(self):
        self.views = views(['ALN_NAND2_X1'])
        lower = 'LAYER m1\n TYPE ROUTING ;\n DIRECTION HORIZONTAL ;\n PITCH 0.1 ;\n WIDTH 0.05 ;\nEND m1\n'
        upper = lower.replace('m1', 'upper_wire')
        cut = 'LAYER via1\n TYPE CUT ;\nEND via1\n'
        self.views['a.lef'] = lower + cut + upper + self.views['a.lef'].replace('LAYER m1a ;', 'LAYER upper_wire ;')
        ground_text = record(0x1906, b'VGND')
        self.views['a.gds'] = self.views['a.gds'].replace(
            label(METAL, 0, 0) + ground_text, label(METAL, 0, 0, texttype=1) + ground_text)
        drawn = wired() + box(125, .15, .3, .8, .5) + box(METAL, 0, 0, 1.2, .1, datatype=1)
        via = box(122, .73, .02, .75, .04)
        end = record(0x0700)
        layers = dict(IMPLANTS, upper_wire=[120, 1], via1=[122, 0])
        net_mismatch = 'gds_cdl_missing_transistor_in_cdl'
        for case, geometry, expected in (
                ('connected', drawn + via, ('PASS', [])),
                ('open', drawn, ('FAIL', [net_mismatch])),
                ('repaired', drawn + via, ('PASS', []))):
            with self.subTest(case=case):
                verdict, slugs, receipt = self.judge(('a.gds', end, geometry + end), layers=layers)
                self.assertEqual((verdict, slugs), expected, receipt)
        with self.subTest(case='unmapped routing layer'):
            unmapped = {name: pair for name, pair in layers.items() if name != 'upper_wire'}
            verdict, _, receipt = self.judge(('a.gds', end, drawn + end), layers=unmapped)
            self.assertEqual(verdict, 'UNSUPPORTED', receipt)
            self.assertIn('unmapped LEF routing layer upper_wire', receipt['summary'])
        with self.subTest(case='undeclared routing layer'):
            self.views['a.lef'] = self.views['a.lef'].replace(lower + cut + upper, '')
            verdict, _, receipt = self.judge(('a.gds', end, drawn + end), layers=layers)
            self.assertEqual(verdict, 'UNSUPPORTED', receipt)
        with self.subTest(case='separate technology LEF'):
            properties = 'PROPERTYDEFINITIONS\n LAYER width_class STRING ;\nEND PROPERTYDEFINITIONS\n'
            self.views['tech.lef'] = properties + ' '.join((lower + cut + upper).split())
            verdict, slugs, receipt = self.judge(('a.gds', end, drawn + via + end), layers=layers)
            self.assertEqual((verdict, slugs), ('PASS', []), receipt)

    def test_device_contacts_land_below_m1(self):
        contact = tech_layer('contact', 'CUT')
        mismatch = ('FAIL', ['gds_cdl_missing_transistor_in_cdl'])
        for upper in ('upper_wire', 'm1'):
            self.views, layers, stack, vias = local_nand2(upper)
            self.views['tech.lef'] = stack + vias
            self.views['a.gds'] = self.views['a.gds'].replace(END_CELL, VPB_VIA + END_CELL)
            for case, cut, expected in (('connected', GROUND_VIA, ('PASS', [])),
                                        ('ground via removed', b'', mismatch),
                                        ('restored', GROUND_VIA, ('PASS', []))):
                with self.subTest(upper=upper, case=case):
                    verdict, slugs, receipt = self.judge(('a.gds', END_CELL, cut + END_CELL), layers=layers)
                    self.assertEqual((verdict, slugs), expected, receipt)
                    if verdict == 'FAIL':
                        self.assertEqual({f['defect_id'] for f in receipt['findings']}, {'D17'})
            with self.subTest(upper=upper, case='ordered stack only'):
                self.views['tech.lef'] = stack
                self.assertEqual(self.judge(layers=layers)[:2], mismatch)
            for case, definitions, expected in (('explicit vias only', vias, 'FAIL'), ('no landing', '', 'UNSUPPORTED')):
                with self.subTest(upper=upper, case=case):
                    self.views['tech.lef'] = stack.replace(contact, '') + contact + definitions
                    verdict, slugs, receipt = self.judge(layers=layers)
                    self.assertEqual(verdict, expected, receipt)
                    if definitions:
                        self.assertEqual((verdict, slugs), mismatch, receipt)
                    else:
                        self.assertIn('landing conductor is not established', receipt['summary'])
            with self.subTest(upper=upper, case='ambiguous contact'):
                self.views['tech.lef'] = stack + vias + fixed_via('AC_UPPER', 'active', 'contact', upper)
                verdict, _, receipt = self.judge(('a.gds', END_CELL, GROUND_VIA + END_CELL), layers=layers)
                self.assertEqual(verdict, 'UNSUPPORTED', receipt)
                self.assertIn('ambiguous', receipt['summary'])

    def test_an_enclosed_nwell_needs_its_vpb_via(self):
        for upper in ('upper_wire', 'm1'):
            for reversed_vias in (False, True):
                self.views, layers, stack, vias = local_nand2(upper, reversed_vias=reversed_vias)
                self.views['tech.lef'] = stack + vias
                # The VPB contact overlaps both local wire and upper metal. Only via1 can join them.
                self.views['a.gds'] = self.views['a.gds'].replace(
                    box(NWELL, 0, 1.2, 1.2, 2), box(NWELL, .01, 1.30, 1.15, 1.85)
                ).replace(END_CELL, GROUND_VIA + VPB_VIA + END_CELL)
                for case, fault, expected in (
                        ('connected', (), ('PASS',)),
                        ('VPB via removed', ('a.gds', VPB_VIA, b''), ('FAIL', 'UNSUPPORTED')),
                        ('restored', (), ('PASS',))):
                    with self.subTest(upper=upper, reversed_vias=reversed_vias, case=case):
                        verdict, _, receipt = self.judge(fault, layers=layers)
                        self.assertIn(verdict, expected, receipt)

    def test_diffusion_on_a_third_gate_edge_is_unsupported(self):
        self.views = views(['ALN_NAND2_X1'])
        drawn = wired() + box(125, .15, .3, .8, .5)
        end = record(0x0700)
        self.assertEqual(self.judge(('a.gds', end, drawn + end), layers=IMPLANTS)[:2], ('PASS', []))
        for case, x1, x2 in (('extra source edge', .22, .28), ('extra drain edge', .27, .33)):
            with self.subTest(case=case):
                extra = box(ACTIVE, x1, .28, x2, .3) + box(125, x1, .28, x2, .3)
                verdict, slugs, receipt = self.judge(('a.gds', end, drawn + extra + end), layers=IMPLANTS)
                self.assertEqual((verdict, slugs), ('UNSUPPORTED', []), receipt)
                self.assertIn('diffusion touches a channel-width edge', receipt['summary'])

    def test_bare_active_joins_nothing(self):  # a strip of active from VGND to VPWR conducts only where implanted
        self.views = views(['ALN_INV_X1'])
        strip = box(ACTIVE, .74, .04, .76, 1.96) + CUTS((.75, .05), (.75, 1.95))
        for implants, verdict in (((), 'PASS'), ((box(125, .74, .04, .76, 1.96),), 'UNSUPPORTED')):
            found = self.judge(inverter(SHARED, strip + b''.join(implants)), layers=IMPLANTS)
            self.assertEqual(found[0], verdict, found[2])
    def test_parsed_lef_macros_need_no_origin(self):
        self.write()
        library, = probe._audit.load_views(self.folder, dialect=probe.dialect_from_json(DIALECT)).values()
        expected = probe._audit.audit_views(library)
        for macro in library['lef'].values():
            macro.pop('origin')
        self.assertEqual(probe._audit.audit_views(library), expected)
    def test_the_whole_channel_is_in_its_pwell_and_implant(self):
        self.views, body = views(['ALN_INV_X1']), box(128, 0, 0, .8, 1.1)
        clean, short = ('PASS', []), ('FAIL', ['gds_cdl_missing_transistor_in_cdl'])
        unnamed = {('marker_w' if n == 'nwell' else n): v for n, v in IMPLANTS.items()}  # implants, no n-well role
        for layers in (IMPLANTS, MARKERS, DIALECT['layers'], unnamed):
            for extra, expected in ((b'', short), (body, clean)):
                found = self.judge(inverter(SHARED, extra), layers=dict(layers, pwell=[128, 0]))
                self.assertEqual(found[:2], expected, (layers, found[2]))
        # a third gate, not in the CDL, p+ and off the n-well: it is no transistor, yet it must not vanish
        third = box(ACTIVE, .6, .6, .75, .9) + box(POLY, .65, .6, .7, .9) + box(127, .6, .6, .75, .9)
        for layers in (IMPLANTS, MARKERS):
            for fault, expected in ((inverter(SHARED, top=1.6), short), (inverter(SHARED), clean),
                                    (inverter(SHARED, third), short)):
                found = self.judge(fault, layers=layers)
                self.assertEqual(found[:2], expected, (layers, found[2]))
    def test_contacted_wells_with_and_without_implants(self):
        self.views = views(['ALN_INV_X1'])
        file, old, new = tapped((.25, 1.75, 1.95), SPLIT, True)  # every rail and signal contacted
        self.assertEqual(self.judge((file, old, new + ROUTED), layers=MARKERS)[0], 'PASS')
        file, old, new = tapped((1.75, 1.95), SPLIT, True)
        blind = dict(DIALECT['layers'], contact=[126, 0])  # n-well only: a tap and a source look alike
        for layers, extra, verdict in ((blind, TAIL, 'PASS'), (blind, TAIL + Y_ON_TAIL, 'UNSUPPORTED'),
                                       (DIALECT['layers'], TAIL + Y_ON_TAIL, 'UNSUPPORTED'),
                                       (IMPLANTS, TAIL, 'PASS'), (IMPLANTS, TAIL + Y_ON_TAIL, 'UNSUPPORTED')):
            found = self.judge((file, old, new + extra), layers=layers)
            self.assertEqual(found[0], verdict, (extra == TAIL, found[2]))
            if layers is blind and verdict == 'UNSUPPORTED':
                self.assertIn('pin Y: verifying contacted wells', found[2]['summary'])
                self.assertIn('needs implant masks', found[2]['summary'])
    def test_compiled_patterns_have_the_same_bounds(self):
        for field, pattern in (('nmos_models', '(a|a)+b'), ('pmos_models', 'a' * 129), ('sealed_name_re', 'a?' * 9),
                               ('nmos_models', b'a')):
            change = dict(DIALECT, **{field: re.compile(pattern)})
            self.assertRaisesRegex(ValueError, field, probe.dialect_from_json, change)
            self.assertRaisesRegex(ValueError, field, probe.ViewDialect, **change)
        compiled = {k: re.compile(DIALECT[k]) for k in ('nmos_models', 'pmos_models', 'sealed_name_re')}
        self.assertEqual(self.judge(**compiled)[0], 'PASS')
    def test_doubt_and_refusals_are_receipts(self):
        verdict, _, found = self.judge(require_timing_reference=True)  # nothing to compare the timing with
        self.assertEqual((verdict, found['metrics']['unreferenced_cell_count']), ('INCONCLUSIVE', 2))
        self.assertEqual(probe.audit_directory(self.folder)['verdict'], 'UNSUPPORTED')  # ZPDK45 knows no such rails
        verdict, slugs, found = self.judge(('a.lib', 'operating_conditions (tt) { voltage : 1.2; }', ''))  # unseen
        self.assertEqual((verdict, slugs, found['negative_controls'][0]['passed']), ('INCONCLUSIVE', [], False))
        for change in (
                dict(power_rail='VDD'), dict(nmos_models='('), dict(layers=None), dict(grid_um=0), dict(unknown=1),
                dict(layers=dict(active=110, poly=111)), dict(pg_types=dict(PG, VPB='pwell')), dict(supplies=['VPWR']),
                dict(pg_types=dict.fromkeys(RAILS, 7)), dict(supplies=[['VPWR', 'GROUND'], *RAILS.items()]),
                dict(pg_types=dict(PG, VNB=dict(pwell=False))), dict(cdl_rail_order=['VPWR'] * 4),
                dict(project_references=True), dict(nmos_models='(a|a)+b'), dict(sealed_name_re='a?' * 40)):
            self.assertRaises(ValueError, probe.dialect_from_json, dict(DIALECT, **change))
            self.assertEqual(self.judge(**change)[0], 'UNSUPPORTED', change)
        [self.assertRaises(ValueError, probe.dialect_from_json, v) for v in (42, dict(DIALECT, cdl_rail_order=RAILS))]
        self.assertEqual(probe.audit_directory(self.folder, dialect=42)['verdict'], 'UNSUPPORTED')
        (path := self.root / 'dialect.json').write_text(json.dumps(DIALECT))
        probe.audit_directory(self.folder, dialect=path, out=self.root / 'out/r.json')
        self.assertEqual(('PASS', json.loads((self.root / 'out/r.json').read_text())), self.judge()[::2])
        self.assertEqual(self.judge(('a.lib', 'pin (Y)', 'bus (D) { } pin (Y)'))[0], 'UNSUPPORTED')
    @unittest.skipUnless(importlib.util.find_spec('klayout'), 'Requires the pinned klayout wheel')
    def test_probes_run_without_the_checks_package(self):
        for name in (f'generators/{part}/view_audit.py' for part in ('zprobe', 'digital')):
            nodes = list(ast.walk(ast.parse((ROOT / name).read_text(), feature_version=(3, 9))))
            named = [a.name for n in nodes if isinstance(n, ast.Import) for a in n.names]
            named += [n.module or '' for n in nodes if isinstance(n, ast.ImportFrom)]
            self.assertEqual([m for m in named if m.split('.')[0] == 'checks'], [], name)
        lanes = [dict(c_ground_ff=5, c_couple_ff=5, r_ohm=800, k_miller=k, window_aligned=True, victim_edge='rise',
                      aggressor_edge='quiet' if k == 1 else 'rise' if k < 1 else 'fall', delay_ps=4 * (1 + k))
                 for k in (0, 0.5, 1, 1, 1.5, 2, 2)]
        (self.root / 'si.json').write_text(json.dumps(dict(rows=[dict(lanes=lanes)], negative_controls=[dict(
            control_id=c, expected='FAIL', observed='FAIL', passed=True) for c in ('quiet_aggressor', 'no_coupling')])))
        (self.root / 'roles.json').write_text(json.dumps(dict(active=[ACTIVE, 0], gate=[POLY, 0], dbu_um=0.001)))
        (self.root / 'nand.gds').write_bytes(views(['ALN_NAND2_X1'])['a.gds'])  # one top cell, four channels
        script = '''import json, pathlib, sys
class Block:
    def find_spec(self, name, *_): assert name.split('.')[0] != 'checks', 'imported ' + name
sys.meta_path.insert(0, Block()); from generators.zprobe import match_audit, sta_audit, view_audit
root, dialect, cdl = sys.argv[1], json.loads(sys.argv[2]), pathlib.Path(sys.argv[1], 'views/a.cdl')
judge = lambda: view_audit.audit_directory(root + '/views', dialect=dialect)['verdict']
clean, _ = judge(), cdl.write_text(cdl.read_text().replace('MP Y A VPWR', 'MP VPWR A VGND'))
faulty, sta = judge(), sta_audit.main(['--si-table', root + '/si.json', '--out', root + '/sta.json'])
match_audit.main(f'--gds {root}/nand.gds --roles {root}/roles.json --gradient 75 0 --out {root}/match.json'.split())
match, loaded = json.load(open(root + '/match.json')), [m for m in sys.modules if m.split('.')[0] == 'checks']
print(json.dumps([clean, faulty, sta, [match['verdict'], match['metrics'].get('n_channels')], loaded]))
'''
        run = subprocess.run([sys.executable, '-B', '-c', script, str(self.root), json.dumps(DIALECT)], cwd=ROOT,
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout.splitlines()[-1]), ['PASS', 'FAIL', 0, ['INCONCLUSIVE', 4], []])
