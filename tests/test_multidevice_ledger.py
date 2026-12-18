# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Mixed MOS and passive extraction and parasitic ownership, with negative controls."""
from contextlib import nullcontext
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest

from klayout import db

from checks.mixed.ownership_ledger import LedgerError, ParasiticOwnershipLedger
from generators.analog.boot_mos import switches
from generators.klayout.manifest import executable
from generators.pcells.mos import mos
from generators.pcells.passive import cap_mom, res_poly
from generators.pcells.tapvia import Inputs, tap, via_stack
from generators.pex import layout_ports_multi as multi

# Written by hand from the intended circuit: two unit capacitors share the internal node fine.
CDL = '''* two-unit capacitor array with a reset switch
.subckt unit plate common\nXC plate common cap_mom bottom=1 top=2 fingers=4 L=2000\n.ends unit\n.subckt CDAC2 b0 b1 ctl vss
XU0 b0 fine unit\nXU1 b1 fine unit\nXsw fine ctl vss vss nfet_core_x w=400n l=100n\n+ nf=1 m=1\n.ends CDAC2\n'''
LABELS = (('b0', 'metal1', 400, -130), ('b1', 'metal1', 2400, -130), ('fine', 'metal1', 1430, 0), ('ctl', 'metal6', 1900, -1700),
          ('vss', 'metal1', -600, -2880))
ROUTES = (('pwell', (-1710, -3110, 970, -2090)), ('metal1', (-1070, -3020, -20, -2750)), ('metal1', (980, 4180, 1930, 4450)),  # fine:
          ('metal1', (1300, -3020, 1570, 4450)), ('metal1', (610, -3020, 1570, -2750)), ('metal6', (300, -1840, 2000, -1560)))  # and ctl
# A second metal1 piece of fine, joined to its route only by contact, poly and contact.
BRIDGE = (('metal1', (1300, -4300, 1570, -2750)), ('contact', (1370, -4230, 1500, -4100)), ('poly', (1300, -4300, 2300, -4030)),
          ('contact', (2100, -4230, 2230, -4100)), ('metal1', (2030, -4300, 2300, -4030)))


def save(path, cell, placed, routes=(), labels=()):
    """Save a flat drawing; coordinates are database units of 0.5 nm."""
    inputs, layout = Inputs(), db.Layout()
    layout.dbu = float(inputs.dbu_nm / 1000)
    top, layers = layout.create_cell(cell), inputs.layers
    drawn = [(r.layer, r.datatype, db.Box(r.x1 + x, r.y1 + y, r.x2 + x, r.y2 + y)) for part, x, y in placed for r in part]
    shapes = [(n, 'drawing', db.Box(*box)) for n, box in routes] + [(n, 'label', db.Text(text, x, y)) for text, n, x, y in labels]
    for layer, datatype, shape in drawn + [(layers[n]['gds_layer'], layers[n]['purposes'][kind], s) for n, kind, s in shapes]:
        top.shapes(layout.layer(layer, datatype)).insert(shape)
    layout.write(str(path))


def stamp(edges, prefix='C', ledger=None):  # returns the ledger and the block assembled from its lines
    ledger = ledger or ParasiticOwnershipLedger()
    return ledger, ''.join(ledger.add(f'{prefix}{index}', edge) + '\n' for index, edge in enumerate(edges))


class MultiDeviceTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.netlist, self.report = self.folder / 'cdac.cdl', self.folder / 'cdac.lvsdb'
        self.netlist.write_text(CDL)

    def extract(self, extra=(), labels=LABELS, gds=None, parts=(), **options):
        if gds is None:
            gds, unit = self.folder / 'cdac.gds', cap_mom(bottom='metal1', top=2, fingers=4, L=2000).rectangles
            save(gds, 'CDAC2', ((unit, 0, 0), (unit, 2000, 0), (tap(kind='ptap', W=300, L=300), -1600, -3000),
                                (mos('nfet_core', W=400, L=100, NF=1, M=1).rectangles, 0, -3000),
                                (via_stack(bottom='metal1', top=6, rows=1, columns=1), 340, -1800), *parts), (*ROUTES, *extra), labels)
        try:
            return multi.extract(gds, self.netlist, report=self.report, timeout=120, **options)
        except multi.LayoutPortUnavailable:
            if Path(executable('klayout')).is_file():
                raise
            self.skipTest('Native LVS requires the pinned KLayout application')

    def refused(self, diagnostic):
        return self.assertRaisesRegex(multi.LayoutPortError, diagnostic)

    def ledger_refuses(self, ledger, edges, block, diagnostic):
        with self.assertRaisesRegex(LedgerError, diagnostic) as caught:
            ledger.verify_completeness(edges, block)
        report = json.loads(caught.exception.report)
        self.assertEqual((caught.exception.status, report['verdict']), (1, 'fail'))
        return report['double_counted_edges'], report['missing_edges']

    def test_floating_or_ambiguous_conductor_is_refused(self):
        for layer in ('metal1', 'metal4', 'poly', 'contact'):  # isolated islands
            with self.refused(f'floating or unbound conductor on {layer}'):
                self.extract(extra=((layer, (5000, 0, 5130, 130)),))
        with self.refused('ambiguous label fine'):
            self.extract(extra=(('metal1', (5000, 0, 5300, 300)),), labels=(*LABELS, ('fine', 'metal1', 5100, 100)))
        with self.refused('floating or unbound conductor'):  # a net with no label
            self.extract(labels=LABELS[:2] + LABELS[3:])

    def test_clean_extraction_and_ledger(self):
        result = self.extract()
        self.assertEqual((result.internal_nets, result.substrate), (('fine',), 'vss'))
        self.assertEqual([d['name'] for d in result.devices], ['XU0__XC', 'XU1__XC', 'Xsw'])
        self.assertEqual(result.edges, self.extract().edges)
        # One overlap outside a capacitor: 135 x 140 nm, 1780 nm of eps_r 2.5 from metal1 to 6.
        overlap, = (e for e in result.edges if e[2] == 'overlap_capacitance')
        self.assertEqual(overlap[1], ('ctl', 'fine'))
        self.assertAlmostEqual(overlap[3] / (8.8541878128e-12 * 2.5 * 135 * 140e-9 / 1780), 1, 6)
        ledger, block = stamp(result.edges)
        line = ledger.verify_completeness(result.edges, '* parasitics\n\n' + block)
        renamed, other = stamp([(e[0], e[1][::-1], *e[2:]) for e in reversed(result.edges)], 'Cb')
        self.assertEqual((line.count(b'\n'), renamed.verify_completeness(result.edges, other)), (1, line))
        receipt = dict(schema_version=1, verdict='pass', limit_ids=[], double_counted_edges=0, missing_edges=0)
        self.assertEqual(dict(json.loads(line), sha256=None), dict(receipt, edge_count=len(result.edges), sha256=None))

    def test_alias_double_count_and_single_edge_omission_are_refused(self):
        digest, (first, second), kind, value = (edges := self.extract().edges)[0]
        for alias in ((second, first), (second.upper(), first.upper())):
            head = (ledger := ParasiticOwnershipLedger()).add('C_alias_1', edges[0]) + '\n'
            with self.assertRaisesRegex(LedgerError, 'double-counted .*C_alias_2 repeats C_alias_1'):
                ledger.add('C_alias_2', (digest, alias, kind, value))
            block = head + stamp(edges[1:], ledger=ledger)[1]  # a caller that swallows the refusal still cannot pass
            self.assertEqual(self.ledger_refuses(ledger, edges, block, 'double-counted'), (1, 0))
        ledger, block = stamp(edges)
        lines = block.splitlines(keepends=True)
        for omitted in range(len(edges)):  # single-edge omission, both never stamped and lost while assembling the block
            for owner, text in (stamp(edges[:omitted] + edges[omitted + 1:]), (ledger, ''.join(lines[:omitted] + lines[omitted + 1:]))):
                self.assertEqual(self.ledger_refuses(owner, edges, text, 'missing parasitic edge'), (0, 1))

    def test_poly_and_body_taps_join_metal_into_one_conductor(self):
        self.assertEqual(len(self.extract(extra=BRIDGE).edges), len(self.extract().edges) + 1)
        for contact in (1, 3):  # either missing contact leaves a floating island
            with self.refused('floating or unbound conductor on metal1'):
                self.extract(extra=BRIDGE[:contact] + BRIDGE[contact + 1:])
        self.netlist.write_text(CDL.replace('ctl vss', 'ctl', 1))  # vss internal; its two tap landings meet only in the p-well
        well, part = (('pwell', (-2810, -3110, -1600, -2090)),), tap(kind='ptap', W=300, L=300)
        self.assertEqual(self.extract(extra=well, parts=((part, -2700, -3000),)).internal_nets, ('fine', 'vss'))
        for extra, drawn in (((), part), (well, [r for r in part if r.layer != Inputs().layers['pimplant']['gds_layer']])):
            with self.refused('floating or unbound conductor on metal1'):  # a separate well; a landing without the implant
                self.extract(extra=extra, parts=((drawn, -2700, -3000),))

    def test_resistor_body_does_not_join_its_ends(self):
        self.netlist.write_text('.subckt R a b\nXr a b res_poly W=200 L=1000\n.ends R\n')
        part, gds = res_poly(W=200, L=1000), self.folder / 'r.gds'
        pads = [(net, 'metal1', part.terminals[end][0].x1, part.terminals[end][0].y1) for net, end in ('aA', 'bB')]
        save(gds, 'R', ((part.rectangles, 0, 0),), labels=pads)
        self.assertEqual([edge[1] for edge in self.extract(gds=gds, substrate='a').edges], [('a', 'b')])

    def test_lvs_report_is_private_and_replaced_not_rewritten(self):
        (old := self.folder / 'old').write_text('stale')
        old.chmod(0o664)
        for fingers, outcome in ((4, nullcontext()), (6, self.refused('native LVS circuit mismatch'))):
            self.report.unlink(missing_ok=True)
            self.report.hardlink_to(old)  # an in-place write would change old too
            self.netlist.write_text(CDL.replace('fingers=4', f'fingers={fingers}'))
            with outcome:
                self.extract()
            self.assertEqual((stat.S_IMODE(self.report.stat().st_mode), old.read_text()), (0o600, 'stale'))
        self.report.unlink()
        self.report.symlink_to(old)
        with self.refused('unsafe LVS report destination'):
            self.extract()

    def test_hierarchy_and_every_device_kind(self):
        result = multi.parse_schematic('''.subckt leg in out vp vn\nXr in mid res_poly W=200 L=1000
Xn out mid vn vn nfet_hvt_x w=800n l=100n nf=2 m=2\nXp out mid vp vp pfet_hvt_x w=400n l=100n nf=1 m=3
Xq out mid vp vp pfet_core_x w=400n l=100n nf=1 m=1\n.ends leg\n.subckt TOP a y vdd vss\nXl a y vdd vss leg\n.ends TOP\n''')
        devices = {d['name']: d for d in result.reference['devices']}
        self.assertEqual(list(devices), ['Xl__Xr', 'Xl__Xn', 'Xl__Xp', 'Xl__Xq'])
        self.assertEqual(devices['Xl__Xr']['terminals'], dict(A='a', B='Xl__mid'))
        self.assertEqual([devices['Xl__Xn']['parameters'][k] for k in ('W', 'NF', 'M')], [400, 2, 2])

    def test_schematic_refusals(self):
        for old, new, diagnostic in (
                ('* two-unit', '+ nf=1 *', 'orphan'), ('XU1', 'xu0', 'case-colliding instance'), ('b1 ctl', 'B0 ctl', 'colliding pins'),
                ('XU1 b1 fine', 'XU1 b1 Fine', 'colliding schematic net'), ('XU0 b0', 'XU0 b0 x', 'positional'), ('nf=1', 'nf=0', 'NF'),
                ('.subckt CDAC2', '.subckt UNIT a\n.ends\n.subckt CDAC2', 'duplicate or reserved'), (' m=1', ' m=101', 'OUT_OF_RANGE'),
                ('.subckt CDAC2', '.subckt empty a\n.ends\n.subckt CDAC2', 'nonempty'), ('ctl vss', 'ctl vss p', 'every top'),
                ('XC plate', 'XD plate common unit\nXC plate', 'recursive'), ('fine unit', 'fine other', 'unsupported device or missing'),
                ('.ends CDAC2', '.ends CDAC2\n.include m.lib', 'unsupported schematic card'), ('w=400n', 'w=401n', 'OFF_GRID'),
                ('Xsw fine', 'Xsw__a fine', 'invalid instance'), (' m=1', ' m=1 ad=0', 'unsupported parameter'),
                ('l=100n', 'l=45n', 'OUT_OF_RANGE'), ('fingers=4', 'fingers=129', 'OUT_OF_RANGE'), ('L=2000', 'L=2001', 'OFF_GRID'),
                ('bottom=1 top=2', 'bottom=2 top=2', 'MOM_STACK'), ('L=2000', 'L=2000 m=2', 'UNSUPPORTED_PAR')):
            with self.subTest(new=new), self.assertRaisesRegex(multi.LayoutPortError, diagnostic):
                multi.parse_schematic(CDL.replace(old, new, 1))

    def test_overlap_inside_a_capacitor_belongs_to_the_device(self):
        schematic = multi.parse_schematic('.subckt T a b\nXc a b cap_mom bottom=2 top=3 fingers=4 L=2000\n.ends\n')
        nets = {net: {metal: db.Region() for metal in multi.METALS} for net in 'ab'}
        left, right, crossing = (db.Region(db.Box(*b)) for b in ((0, 0, 400, 400), (400, 0, 800, 400), (0, 0, 200, 200)))
        nets['a'].update(metal2=left, metal3=right, metal4=crossing)
        nets['b'].update(metal1=crossing, metal2=right, metal3=left)
        raw, masked = (multi._edges(db, Inputs(), schematic, nets, 'a', m) for m in (db.Region(), left + right))
        overlaps = [e for e in raw if e[2] == 'overlap_capacitance']
        self.assertEqual(len(overlaps), 4)
        self.assertCountEqual([e for e in masked if e[2] == 'overlap_capacitance'], sorted(overlaps, key=lambda e: e[3])[:2])
        hand = 8.8541878128e-12 * 1e-14 / (170e-9 / 2.5 + 300e-9 / 3.9)
        self.assertAlmostEqual(min(e[3] for e in masked if e[2] == 'substrate_area_capacitance') / hand, 1, 6)

    def test_overlap_under_another_capacitor_stays_parasitic(self):
        x1, x2 = (db.Region(db.Box(x, 0, x + 2000, 2000)) for x in (0, 5000))
        left, bus = db.Region(db.Box(0, 0, 1000, 2000)), db.Region(db.Box(5000, -200, 7000, 0))
        fingers = db.Region([db.Box(5000, 0, 5200, 1700), db.Box(6650, 0, 6750, 1700)])
        plates = (bus + fingers, bus + fingers.transformed(db.Trans(2, True, 12000, 0)))
        for bottom in (3, 1):
            schematic = multi.parse_schematic('.subckt T a b c d\nX1 a b cap_mom bottom=1 top=2 fingers=4 L=2000\n'
                                              f'X2 c d cap_mom bottom={bottom} top={bottom + 1} fingers=4 L=2000\n.ends\n')
            nets = {net: dict.fromkeys(multi.METALS, db.Region()) for net in 'abcd'}
            nets['a'].update(metal1=left + db.Region(db.Box(5500, 100, 6500, 1500)), metal2=x1 - left)
            nets['b'].update(metal1=x1 - left, metal2=left + db.Region(db.Box(5500, 500, 6500, 1900)))
            for layer, plate, opposite in zip(multi.METALS[bottom - 1:bottom + 1], plates, reversed(plates)):
                nets['c'][layer], nets['d'][layer] = plate, opposite.transformed(db.Trans(0, True, 0, 2000))
            for net, layer, landing in (('a', 'metal2', db.Box()), ('a', 'metal2', db.Box(5500, 100, 5800, 350)),
                                        ('b', 'metal1', db.Box(6200, 1650, 6500, 1900))):
                nets[net][layer] = nets[net][layer] + db.Region(landing)
                only_x1, only_x2, both = ([e for e in multi._edges(db, Inputs(), schematic, nets, 'a', marker)
                                          if e[2] == 'overlap_capacitance' and e[1] in (('a', 'b'), ('c', 'd'))]
                                         for marker in (x1, x2, x1 + x2))
                self.assertCountEqual([e[1] for e in only_x1], [('a', 'b')] + [('c', 'd')] * 4)
                self.assertEqual([e[1] for e in only_x2], [('a', 'b')] * 3)
                self.assertEqual(both, [e for e in only_x1 if e[1] == ('a', 'b')])
        nets['c']['metal1'] = nets['c']['metal1'] - bus  # same stack, both unrelated landings present
        with self.refused('ambiguous MOM marker ownership'):
            multi._edges(db, Inputs(), schematic, nets, 'a', x1 + x2)

    def test_direct_mos_cards(self):
        boot = switches()[0].cdl()
        card = boot.replace('Msample', 'M1')
        cdl = (f'.subckt leg IN G OUT\n{card}\n.ends\n'
               f'.subckt T IN G OUT\n{boot}\n{card}\nXu IN G OUT leg\n{{}}\n.ends\n')
        self.assertEqual([d['name'] for d in multi.parse_schematic(cdl.format('')).reference['devices']],
                         ['Msample', 'M1', 'Xu__M1'])
        wrapper = 'X' + card.replace('nfet_core', 'nfet_core_x') + ' nf=1 m=1'
        for spelling in ('XM1', 'Xm1'):  # #65: M1 and a wrapper XM1 are distinct SPICE instances
            self.assertEqual([d['name'] for d in multi.parse_schematic(
                cdl.format(wrapper.replace('XM1', spelling))).reference['devices']],
                ['Msample', 'M1', 'Xu__M1', spelling])
        for extra, diagnostic in ((card.lower(), 'case-colliding instance'),
                                  (wrapper + '\n' + wrapper, 'case-colliding instance'),
                                  (wrapper + '\n' + wrapper.replace('XM1', 'Xm1'), 'case-colliding instance'),
                                  *((f'M2 IN G OUT OUT {target}', 'MOS model') for target in ('leg', 'cap_mom', 'nfet_core_x'))):
            with self.refused(diagnostic):
                multi.parse_schematic(cdl.format(extra))

    def test_wrong_netlists_and_malformed_stamps_are_refused(self):
        digest, terminals, kind, value = edge = ('a' * 64, ('out', 'vss'), 'overlap_capacitance', 1e-17)
        for stamped, extracted, diagnostic in (
                ((edge,), ((digest, terminals, kind, 2 * value),), 'changed value'), ((), (), 'no extracted edges'),
                ((edge, ('b' * 64, *edge[1:])), (edge,), 'unextracted'), ((edge,), (edge, edge), 'in the extraction')):
            ledger, block = stamp(stamped)
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(LedgerError, diagnostic):
                ledger.verify_completeness(extracted, block)
        ledger, block = stamp((edge,))
        for text, diagnostic in (  # the assembled block differs from the emitted lines
                (block + block, 'double-counted in the assembled'), ('', 'missing'), ('* ' + block, 'missing'),
                ('*\f' + block, 'missing'), (block.encode(), 'must be text'), (block + '+ m=2\n', 'unowned line'),
                (block + 'C9 out vss 1e-17\n', 'unowned line'), (block.replace('e-17', 'e-16'), 'unowned line')):
            with self.subTest(text=text), self.assertRaisesRegex(LedgerError, diagnostic):
                ledger.verify_completeness((edge,), text)
        for card in ('*#alter C0=0', '*\r#alter C0=0', '.control'):  # ngspice acts on each, so none may get a passing receipt
            self.assertEqual(self.ledger_refuses(ledger, (edge,), block + card, 'unowned line'), (0, 0))
        (ledger := ParasiticOwnershipLedger()).add('C1', (digest, ('gnd', 'out'), kind, value))
        for name, bad in (
                ('C2', (digest, ('OUT', '0'), kind, value)),  # gnd is node 0
                ('c1', edge), ('Rx', edge), ('C2 x', edge), ('C2', ('short', terminals, kind, value)),
                ('C2', (digest, ('up', 'UP'), kind, value)), ('C2', (digest, ('o\nRx', 'vss'), kind, value)), ('C2', (digest, terminals,
                 'inductance', value)), ('C2', (digest, terminals, kind, float('nan'))), ('C2', (digest, terminals, kind, -value))):
            with self.subTest(name=name, edge=bad), self.assertRaises(LedgerError):
                ledger.add(name, bad)

    def test_invalid_stamps_leave_the_ledger_available_for_retry(self):
        digest, terminals, kind, value = edge = ('a' * 64, ['n2', 'N1'], 'overlap_capacitance', 1)
        iterator = iter(terminals)
        for bad in ('ab', b'ab', {'a', 'b'}, {'a': 1, 'b': 2}, iterator, [], ['a'], ['a', 'b', 'c']):
            with self.subTest(terminals=bad):
                ledger = ParasiticOwnershipLedger()
                with self.assertRaisesRegex(LedgerError, 'terminals must be a tuple or list'):
                    ledger.add('C1', (digest, bad, kind, value))
                self.assertEqual((ledger.names, ledger.edges, ledger.refused), (set(), {}, []))
                self.assertEqual(ledger.add('C1', edge), 'C1 n2 N1 1')
        self.assertEqual(list(iterator), terminals)
        for bad in (10**400, -(10**400), float('inf'), float('nan')):
            with self.subTest(value=bad):
                ledger = ParasiticOwnershipLedger()
                with self.assertRaisesRegex(LedgerError, 'invalid parasitic value'):
                    ledger.add('C1', (digest, terminals, kind, bad))
                self.assertEqual((ledger.names, ledger.edges, ledger.refused), (set(), {}, []))
                self.assertEqual(ledger.add('C1', edge), 'C1 n2 N1 1')

    def test_duplicate_name_is_atomic_but_duplicate_edge_records_a_refusal(self):
        edge = ('a' * 64, ('n1', 'n2'), 'overlap_capacitance', 1)
        other = ('b' * 64, *edge[1:])
        ledger = ParasiticOwnershipLedger()
        head = ledger.add('C1', edge)
        edges = ledger.edges.copy()
        with self.assertRaisesRegex(LedgerError, 'duplicate element name'):
            ledger.add('c1', other)
        self.assertEqual((ledger.names, ledger.edges, ledger.refused), ({'c1'}, edges, []))
        ledger.verify_completeness([edge], head)

        with self.assertRaisesRegex(LedgerError, 'double-counted parasitic edge'):
            ledger.add('C2', edge)
        self.assertEqual((ledger.names, ledger.edges), ({'c1'}, edges))
        self.assertEqual(len(ledger.refused), 1)
        tail = ledger.add('C2', other)
        self.assertEqual(self.ledger_refuses(ledger, [edge, other], f'{head}\n{tail}', 'double-counted'), (1, 0))

    def test_physical_duplicate_with_colliding_name_records_a_refusal(self):
        edge = ('a' * 64, ('out', 'gnd'), 'overlap_capacitance', 1)
        alias = (edge[0], ('0', 'OUT'), *edge[2:])
        for name in ('C1', 'c1'):
            with self.subTest(name=name):
                ledger = ParasiticOwnershipLedger()
                block = ledger.add('C1', edge)
                edges = ledger.edges.copy()
                with self.assertRaisesRegex(LedgerError, f'double-counted parasitic edge: {name} repeats C1') as caught:
                    ledger.add(name, alias)
                self.assertEqual((ledger.names, ledger.edges, ledger.refused), ({'c1'}, edges, [(True, str(caught.exception))]))
                self.assertEqual(self.ledger_refuses(ledger, [edge], block, 'double-counted'), (1, 0))

    def test_exact_integer_float_limit_in_stamping_and_audit(self):
        maximum = int(sys.float_info.max)
        edge = ('a' * 64, ('n1', 'n2'), 'overlap_capacitance', maximum)
        too_large = (*edge[:3], maximum + 1)
        with self.subTest(operation='add'):
            ledger = ParasiticOwnershipLedger()
            with self.assertRaisesRegex(LedgerError, 'invalid parasitic value outside the finite float range'):
                ledger.add('C1', too_large)
            self.assertEqual((ledger.names, ledger.edges, ledger.refused), (set(), {}, []))
            block = ledger.add('C1', edge)
            self.assertEqual(json.loads(ledger.verify_completeness([edge], block))['verdict'], 'pass')

        with self.subTest(operation='verify_completeness'):
            ledger = ParasiticOwnershipLedger()
            block = ledger.add('C1', edge)
            edges = ledger.edges.copy()
            with self.assertRaisesRegex(LedgerError, 'invalid parasitic value outside the finite float range'):
                ledger.verify_completeness([too_large], block)
            self.assertEqual((ledger.names, ledger.edges, ledger.refused), ({'c1'}, edges, []))
            self.assertEqual(json.loads(ledger.verify_completeness([edge], block))['verdict'], 'pass')
