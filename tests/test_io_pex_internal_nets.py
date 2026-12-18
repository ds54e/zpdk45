# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Thick-oxide IO extraction of flat circuits whose internal nets carry no label."""
from collections import Counter, defaultdict
from contextlib import redirect_stderr
from dataclasses import asdict
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.pex.io import fixtures, oracle
from generators.klayout import pdk, release
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.pcells.thkox import thkox
from generators.pex import extract, layout_ports, thkox as io_thkox
from klayout import db
from tools import zpdk45_pex

ROOT = Path(__file__).resolve().parents[1]
PITCH = 2500
SERIES = (('XA', ('MID', 'IN', 'VSS', 'VSS')), ('XB', ('OUT', 'MID', 'VSS', 'VSS')))
CHAIN = (('XA', ('MID1', 'IN', 'VSS', 'VSS')), ('XB', ('MID2', 'IN', 'MID1', 'VSS')),
         ('XC', ('OUT', 'IN', 'MID2', 'VSS')))
TWINS = (('XA', ('MID1', 'IN', 'VSS', 'VSS')), ('XB', ('OUT', 'IN', 'MID1', 'VSS')),
         ('XC', ('MID2', 'IN', 'VSS', 'VSS')), ('XD', ('OUT', 'IN', 'MID2', 'VSS')))
PINS = ('IN', 'OUT', 'VSS')


def reference(units):
    lines = ['.subckt TOP ' + ' '.join(PINS)]
    lines += [f"{name} {' '.join(nets)} nfet_thkox_x w=1000n l=180n nf=1 m=1"
              for name, nets in units]
    return '\n'.join([*lines, '.ends TOP', ''])


def draw(kit, path, units, *, metal1=(), labelled=PINS, floating=False):
    """Draw each net as stubs and one track. Nets in metal1 use only metal1 and sit on the top track."""
    from klayout import db

    inputs = Inputs(kit)
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm) / 1000
    top = layout.create_cell('TOP')
    drawn = thkox('nfet_thkox', W=1000, L=180, NF=1, M=1, body='separate', root=kit)
    cell = layout.create_cell('NF')
    for rectangle in drawn.rectangles:
        cell.shapes(layout.layer(rectangle.layer, rectangle.datatype)).insert(fixtures.box(db, rectangle))
    pads = {}
    for index, (name, nets) in enumerate(units):
        top.insert(db.CellInstArray(cell.cell_index(), db.Trans(index * PITCH, 0)))
        for term, net in zip('DGSB', nets, strict=True):
            landing, = drawn.terminals[term]
            pads.setdefault(net, []).append((term, fixtures.box(db, landing).moved(index * PITCH, 0)))
    size = int(inputs.value('cut_size', 'via1'))
    wire = int(inputs.rule('METAL1.1'))
    shapes = {name: top.shapes(fixtures.layer(layout, inputs, name)) for name in ('metal1', 'metal2', 'via1')}
    order = sorted(pads, key=lambda net: (net in metal1, net))
    for level, net in enumerate(order):
        y = 3000 + 600 * level
        spans = []
        for term, pad in pads[net]:
            # The stubs of neighbouring terminals leave room for the via pads.
            x = pad.left if term in 'SB' else pad.right - wire
            shapes['metal1'].insert(db.Box(x, pad.top - 10, x + wire, y + size))
            cut = (x, y, x + size, y + size)
            if net in metal1:
                spans.append((x, x + wire))
                continue
            shapes['via1'].insert(db.Box(*cut))
            for layer in ('metal1', 'metal2'):
                landing = db.Box(*map(int, inputs.landing(layer, [('via1', cut)])))
                shapes[layer].insert(landing)
            spans.append((landing.left, landing.right))
        layer, height = ('metal1', size) if net in metal1 else ('metal2', landing.height())
        shapes[layer].insert(db.Box(min(lo for lo, _ in spans), y, max(hi for _, hi in spans), y + height))
    for net in labelled:
        point = pads[net][0][1].center()
        fixtures.label(db, layout, top, inputs, 'metal1', net, db.Point(point.x // 5 * 5, point.y // 5 * 5))
    if floating:
        shapes['metal1'].insert(db.Box(-6000, 0, -5000, 130))
    top.flatten(True)
    fixtures.save(db, layout, path)


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which(executable('klayout')) is None and os.environ.get('ZPDK45_TEST_MODE') != 'full':
            raise unittest.SkipTest('KLayout application is missing')
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.work = Path(cls.folder.name)
        cls.kit = pdk.build(cls.work/'build/pdk')
        cls.env = dict(PDK_ROOT=str(cls.kit.parent), PDK=cls.kit.name, QT_QPA_PLATFORM='offscreen')

    def extract(self, name, units, *, drawn=None, **options):
        gds, netlist, output = (self.work/f'{name}.{suffix}' for suffix in ('gds', 'spice', 'out.spice'))
        draw(self.kit, gds, drawn or units, **options)
        netlist.write_text(reference(units))
        args = ['--layout', str(gds), '--cell', 'TOP', '--netlist', str(netlist), '--output', str(output)]
        with patch.dict(os.environ, self.env), redirect_stderr(io.StringIO()) as log:
            code = zpdk45_pex.main(args)
        return code, log.getvalue(), output, netlist

    def accepted(self, name, units, nets, **options):
        code, log, output, netlist = self.extract(name, units, **options)
        self.assertEqual(code, 0, log)
        text = output.read_text()
        self.assertEqual(text.splitlines()[1], '.subckt TOP IN OUT VSS')
        schematic = io_thkox.read_reference(netlist.read_text(), 'TOP', ROOT)
        deck = oracle.parse_deck(text, schematic, 'typ', ROOT)
        self.assertEqual(set(deck.terminals), {name for name, _ in units})
        wires = [line.split() for line in text.splitlines() if line.startswith('R')]
        links = defaultdict(set)
        for _, one, other, _ in wires:
            links[one].add(other)
            links[other].add(one)

        def net_of(node):
            seen, todo = set(), [node]
            while todo:
                seen.add(todo[-1])
                todo.extend(links[todo.pop()] - seen)
            found = seen & {net for _, nets in units for net in nets}
            return found.pop() if len(found) == 1 else None

        bound = {name: tuple(map(net_of, nodes)) for name, nodes in deck.terminals.items()}
        self.assertEqual(bound, dict(units))
        totals = release.loads_strict(log[log.index('{'):], source='IO extraction report')['net_totals_F']
        for net in nets:
            self.assertGreater(totals[net], 0)
            self.assertTrue(any(net in fields[1:3] and float(fields[3]) > 0 for fields in wires), net)
        return bound

    def refused(self, name, units, diagnostic, **options):
        code, log, output, _ = self.extract(name, units, **options)
        self.assertEqual(code, 2, log)
        self.assertRegex(log, diagnostic)
        self.assertFalse(output.exists())


class UnlabelledInternalNets(Fixture):
    def test_one_internal_net_on_metal1_and_on_metal2(self):
        for name, metal1 in (('series1', ('MID',)), ('series2', ())):
            with self.subTest(name):
                self.accepted(name, SERIES, ('MID',), metal1=metal1)

    def test_no_internal_net_keeps_the_labelled_flow(self):
        self.accepted('flat', (('XA', ('OUT', 'IN', 'VSS', 'VSS')),), ())

    def test_two_internal_nets_are_told_apart_by_connectivity(self):
        self.accepted('chain', CHAIN, ('MID1', 'MID2'))

    def test_symmetric_branches_bind_in_layout_order(self):
        self.accepted('twins', TWINS, ('MID1', 'MID2'))

    def test_symmetric_branches_ignore_the_wire_extent(self):
        gds, netlist, report = (self.work/f'wires.{suffix}' for suffix in ('gds', 'spice', 'rpt'))
        netlist.write_text(reference(TWINS))
        schematic = io_thkox.read_reference(netlist.read_text(), 'TOP', self.kit)
        inputs, bound = Inputs(self.kit), {}
        for stem in ('plain', 'extended'):
            draw(self.kit, gds, TWINS)
            if stem == 'extended':
                # One more wire of the right branch runs left below every device. No contact moves.
                layout = db.Layout()
                layout.read(str(gds))
                shapes = layout.top_cell().shapes(fixtures.layer(layout, inputs, 'metal1'))
                shapes.insert(db.Box(5850, -1000, 5980, 100))
                shapes.insert(db.Box(-1000, -1000, 5980, -870))
                fixtures.save(db, layout, gds)
            proof = io_thkox.compare_lvs(gds, netlist, report, 'TOP', self.kit, executable('klayout'))
            ports = io_thkox.bind_layout(gds, netlist, report, proof, schematic, inputs, extract.technology())
            bound[stem] = {name: device.terminals['D'].rect for name, device in ports.instances.items()}
        self.assertEqual(bound['plain'], bound['extended'])
        # The devices stand in the order XA, XB, XC, XD: MID1 is the left branch.
        lefts = [bound['plain'][name][0] for name, _ in TWINS]
        self.assertEqual(lefts, sorted(lefts))
        self.assertEqual(len(set(lefts)), len(TWINS))

    def test_library_swapped_after_the_host_check_is_refused(self):
        library = self.kit/io_thkox.LIBRARY
        good, dc_only = library.read_bytes(), (ROOT/'models/lib'/library.name).read_bytes()
        self.assertNotEqual(good, dc_only)
        gds, netlist, output = (self.work/f'swap.{suffix}' for suffix in ('gds', 'spice', 'out.spice'))
        draw(self.kit, gds, SERIES)
        netlist.write_text(reference(SERIES))
        output.write_text('earlier deck\n')
        host_check = io_thkox.compare_lvs

        def swap_after_lvs(*args, **kwargs):
            proof = host_check(*args, **kwargs)
            os.chmod(library, 0o644)
            library.write_bytes(dc_only)
            return proof

        args = ['--layout', str(gds), '--cell', 'TOP', '--netlist', str(netlist), '--output', str(output)]
        try:
            with patch.dict(os.environ, self.env), patch.object(io_thkox, 'compare_lvs', swap_after_lvs), \
                    redirect_stderr(io.StringIO()) as log:
                code = zpdk45_pex.main(args)
        finally:
            library.write_bytes(good)
        self.assertEqual(code, 2, log.getvalue())
        self.assertRegex(log.getvalue(), 'stale installed thick-oxide library')
        self.assertEqual(output.read_text(), 'earlier deck\n')
        self.assertEqual([path.name for path in self.work.glob('zpdk45-io-pex-*')], [])

    def test_extra_floating_island_is_refused(self):
        self.refused('island', SERIES, 'IO_PEX_TOPOLOGY', floating=True)

    def test_labelled_internal_net_still_fails_routed_lvs(self):
        self.refused('labelled', SERIES, 'IO_PEX_LVS', labelled=(*PINS, 'MID'))

    def test_missing_port_label_is_refused(self):
        self.refused('nolabel', SERIES, 'IO_PEX_(LVS|TOPOLOGY)', labelled=('IN', 'VSS'))

    def test_shorted_internal_nets_are_refused(self):
        shorted = tuple((name, tuple('MID' if net.startswith('MID') else net for net in nets))
                        for name, nets in TWINS)
        self.refused('short', TWINS, 'IO_PEX_(LVS|TOPOLOGY)', drawn=shorted)


def landed(device, nets, x=0):
    ports = {term: layout_ports.Port(net, 'metal1', (x, 0, x + 5, 5)) for term, net in zip('DGSB', nets)}
    return device, dict(W=1000.0, L=180.0, NF=1, M=1), ports


def schematic_device(nets, device='nfet_thkox'):
    return dict(device=device, parameters=dict(W=Fraction(1000), L=Fraction(180)),
                terminals=dict(zip('DGSB', nets)))


class BindInternalNets(unittest.TestCase):
    def test_chain_is_solved_by_connectivity(self):
        found = [landed('nfet_thkox', (0, 'IN', 'VSS', 'VSS')), landed('nfet_thkox', (1, 'IN', 0, 'VSS')),
                 landed('nfet_thkox', ('OUT', 'IN', 1, 'VSS'))]
        wanted = [schematic_device(('B', 'IN', 'VSS', 'VSS')), schematic_device(('A', 'IN', 'B', 'VSS')),
                  schematic_device(('OUT', 'IN', 'A', 'VSS'))]
        self.assertEqual(io_thkox.bind_internal(found, wanted, {'A', 'B'}), {0: 'B', 1: 'A'})

    def test_identical_branches_choose_the_first_sorted_names(self):
        found = [landed('nfet_thkox', (0, 'IN', 'VSS', 'VSS')), landed('nfet_thkox', (1, 'IN', 'VSS', 'VSS'))]
        wanted = [schematic_device(('N2', 'IN', 'VSS', 'VSS')), schematic_device(('N1', 'IN', 'VSS', 'VSS'))]
        self.assertEqual(io_thkox.bind_internal(found, wanted, {'N1', 'N2'}), {0: 'N1', 1: 'N2'})

    def test_every_mismatch_is_refused(self):
        found = [landed('nfet_thkox', (0, 'IN', 'VSS', 'VSS')), landed('nfet_thkox', ('OUT', 0, 'VSS', 'VSS'))]
        good = [schematic_device(('M', 'IN', 'VSS', 'VSS')), schematic_device(('OUT', 'M', 'VSS', 'VSS'))]
        self.assertEqual(io_thkox.bind_internal(found, good, {'M'}), {0: 'M'})
        for reason, wanted, internal in (
            ('class', [good[0], schematic_device(('OUT', 'M', 'VSS', 'VSS'), 'pfet_thkox')], {'M'}),
            ('terminal order', [good[0], schematic_device(('M', 'OUT', 'VSS', 'VSS'))], {'M'}),
            ('formal net', [good[0], schematic_device(('OUT', 'M', 'IN', 'VSS'))], {'M'}),
        ):
            with self.subTest(reason), self.assertRaisesRegex(ValueError, 'IO_PEX_TOPOLOGY'):
                io_thkox.bind_internal(found, wanted, internal)


    def search_cases(self, branches):
        """Return a mismatching and a matching circuit with many unrelated, interchangeable nets."""
        names = [f'MID{index:02}' for index in range(branches + 1)]
        actual = [landed('nfet_thkox', (index, 'IN', 'VSS', 'VSS')) for index in range(branches + 1)]
        wanted = [schematic_device((name, 'IN', 'VSS', 'VSS')) for name in names]
        actual[-1][1]['W'] = 1100
        wanted[-1]['parameters']['W'] = 1100
        wrong = [dict(row, terminals={**row['terminals'], 'S': 'OUT'}) if row is wanted[-1] else row
                 for row in wanted]
        last = branches + 1
        loop = [landed('nfet_thkox', (a, 'IN', b, 'VSS'))
                for a, b in [(0, last), (last, 0), *((index, index) for index in range(1, last))]]
        singles = [f'A{index:02}' for index in range(branches)]
        feedback = [schematic_device((a, 'IN', b, 'VSS'))
                    for a, b in [('Z0', 'Z1'), ('Z1', 'Z0'), *((name, name) for name in singles)]]
        return (actual, wrong, set(names)), (loop, feedback, {*singles, 'Z0', 'Z1'})

    def test_unrelated_nets_do_not_multiply_the_search(self):
        for branches in (4, 7, 12, 40):
            mismatch, feedback = self.search_cases(branches)
            with self.subTest(branches=branches):
                # 200 steps are far below the factorial cost and well above the linear one.
                with self.assertRaisesRegex(ValueError, 'differs from the schematic'):
                    io_thkox.bind_internal(*mismatch, limit=200)
                mapping = io_thkox.bind_internal(*feedback, limit=200)
                self.assertEqual({mapping[0], mapping[branches + 1]}, {'Z0', 'Z1'})

    def test_shorted_schematic_nets_are_refused_without_a_search(self):
        names = [f'M{index:02}' for index in range(12)]
        found = [landed('nfet_thkox', (index, 'IN', 'VSS', 'VSS')) for index in range(13)]
        wanted = [schematic_device((name, 'IN', 'VSS', 'VSS')) for name in names]
        wanted.append(schematic_device((names[0], 'IN', 'VSS', 'VSS')))
        with self.assertRaisesRegex(ValueError, 'differs from the schematic'):
            io_thkox.bind_internal(found, wanted, set(names), limit=50)

    def test_search_that_runs_out_of_work_fails_closed(self):
        _, (found, wanted, internal) = self.search_cases(4)
        self.assertTrue(io_thkox.bind_internal(found, wanted, internal))
        with self.assertRaisesRegex(ValueError, 'IO_PEX_TOPOLOGY: .*work limit'):
            io_thkox.bind_internal(found, wanted, internal, limit=2)

    def test_binding_follows_device_placement_not_component_numbers(self):
        wanted = [schematic_device(('MID1', 'IN', 'VSS', 'VSS')), schematic_device(('OUT', 'IN', 'MID1', 'VSS')),
                  schematic_device(('MID2', 'IN', 'VSS', 'VSS')), schematic_device(('OUT', 'IN', 'MID2', 'VSS'))]
        for left, right in ((0, 1), (1, 0)):
            found = [landed('nfet_thkox', (left, 'IN', 'VSS', 'VSS'), 0),
                     landed('nfet_thkox', ('OUT', 'IN', left, 'VSS'), 100),
                     landed('nfet_thkox', (right, 'IN', 'VSS', 'VSS'), 200),
                     landed('nfet_thkox', ('OUT', 'IN', right, 'VSS'), 300)]
            with self.subTest(left=left):
                for order in (found, found[::-1]):
                    self.assertEqual(io_thkox.bind_internal(order, wanted, {'MID1', 'MID2'}),
                                     {left: 'MID1', right: 'MID2'})


    def test_split_ring_among_interchangeable_branches_fails_before_any_search(self):
        """One 10-net ring and two 5-net rings look alike net by net. The components do not."""
        ring = [landed('nfet_thkox', (index, 'IN', (index + 1) % 10, 'VSS'), 100 * index) for index in range(10)]
        twigs = [landed('nfet_thkox', (10 + index, 'IN', 'VSS', 'VSS'), 2000 + 100 * index) for index in range(5)]
        names = [f'R{index}' for index in range(5)] + [f'S{index}' for index in range(5)]
        halves = [schematic_device((name, 'IN', names[(index + 1) % 5 + 5 * (index // 5)], 'VSS'))
                  for index, name in enumerate(names)]
        branches = [f'B{index}' for index in range(5)]
        wanted = halves + [schematic_device((name, 'IN', 'VSS', 'VSS')) for name in branches]
        # Two steps would not even bind one branch, so only the component check can refuse this.
        with self.assertRaisesRegex(ValueError, 'IO_PEX_TOPOLOGY: internal metal wiring differs'):
            io_thkox.bind_internal(ring + twigs, wanted, {*names, *branches}, limit=2)
        same = [schematic_device((f'N{index}', 'IN', f'N{(index + 1) % 10}', 'VSS')) for index in range(10)]
        mapping = io_thkox.bind_internal(ring + twigs, same + wanted[10:], {*(f'N{i}' for i in range(10)), *branches},
                                         limit=60)
        self.assertEqual([mapping[index] for index in range(10)], [f'N{index}' for index in range(10)])
        self.assertEqual([mapping[10 + index] for index in range(5)], branches)

    def fanout(self, control):
        """The two-bank fanout: 23 internal nets and 37 devices, placed one after the other from left to right."""
        rows, wanted = [], []

        def add(drawn, *nets):
            rows.append(landed('nfet_thkox', (*drawn, 'VSS', 'VSS'), 100 * len(rows)))
            wanted.append(schematic_device((*nets, 'VSS', 'VSS')))

        for index in range(7):
            add((index, index), f'D{index}', f'D{index}')
        for ctl, name, end, spelling, first in ((7, 'H0', 'IN', 'P', 9), (8, control, 'OUT', 'Q', 16)):
            add((ctl, 'IN'), name, 'IN')
            for index in range(7):
                add((first + index, ctl), f'{spelling}{index}', name)
                add((end, first + index), end, f'{spelling}{index}')
        self.assertEqual(len(rows), 37)
        names = {name for row in wanted for name in row['terminals'].values()} - {'IN', 'OUT', 'VSS'}
        self.assertEqual(len(names), 23)
        return rows, wanted, names

    def test_fanout_binding_ignores_the_spelling_of_net_names(self):
        placed = {}
        for control in ('H1', 'A1'):
            with self.subTest(control):
                found, wanted, internal = self.fanout(control)
                mapping = io_thkox.bind_internal(found, wanted, internal, limit=100)
                self.assertEqual(sorted(mapping.values()), sorted(internal))
                # Every device keeps the same contact boxes on the same nets, whichever name the control has.
                placed[control] = {row[2]['D'].rect: tuple(
                    {control: 'H1'}.get(name, name) for name in (mapping.get(port.net, port.net)
                                                                for port in row[2].values())) for row in found}
        self.assertEqual(placed['H1'], placed['A1'])
        self.assertEqual(len(placed['H1']), 37)

    def hub(self, drain):
        """A hub, eight drains and an eight-net directed ring: 26 devices, drawn in a scrambled order."""
        found, wanted = [], []
        for place, index in enumerate([3, 0, 6, 1, 7, 4, 2, 5]):
            at, nxt = 9 + index, 9 + (index + 1) % 8
            name = drain if index == 1 else f'D{index}'
            found += [landed('nfet_thkox', (1 + index, 0, 'VSS', 'VSS'), 1000 * place),
                      landed('nfet_thkox', (at, 1 + index, 'VSS', 'VSS'), 1000 * place + 100),
                      landed('nfet_thkox', (at, 'IN', nxt, 'VSS'), 1000 * place + 200)]
            wanted += [schematic_device((name, 'H', 'VSS', 'VSS')),
                       schematic_device((f'Q{index}', name, 'VSS', 'VSS')),
                       schematic_device((f'Q{index}', 'IN', f'Q{(index + 1) % 8}', 'VSS'))]
        found += [landed('nfet_thkox', (0, 'IN', 'VSS', 'VSS'), 9000),
                  landed('nfet_thkox', (0, 'OUT', 'VSS', 'VSS'), 9100)]
        wanted += [schematic_device(('H', 'IN', 'VSS', 'VSS')), schematic_device(('H', 'OUT', 'VSS', 'VSS'))]
        self.assertEqual(len(found), 26)
        return found, wanted, {'H', *(f'Q{index}' for index in range(8)),
                               *(drain if index == 1 else f'D{index}' for index in range(8))}

    def spokes(self, names):
        """A hub and a directed ring of twelve nets, 24 devices: the spokes stand even before odd, then the ring."""
        found = [landed('nfet_thkox', (0, 'IN', 1 + index, 'VSS'), 100 * place)
                 for place, index in enumerate([*range(0, 12, 2), *range(1, 12, 2)])]
        found += [landed('nfet_thkox', (1 + index, 'OUT', 1 + (index + 1) % 12, 'VSS'), 2000 + 100 * index)
                  for index in range(12)]
        wanted = [schematic_device(('HUB', 'IN', names[index], 'VSS'))
                  for index in [*range(0, 12, 2), *range(1, 12, 2)]]
        wanted += [schematic_device((names[index], 'OUT', names[(index + 1) % 12], 'VSS')) for index in range(12)]
        return found, wanted, {'HUB', *names}

    def induced(self, found, mapping):
        """The schematic net at every terminal of every drawn device."""
        return {row[2]['D'].rect: tuple(mapping.get(port.net, port.net) for port in row[2].values())
                for row in found}

    def test_connected_rings_bind_under_any_net_spelling(self):
        names = [f'N{index:02}' for index in range(12)]
        renamed = [f'N{index // 2 + 6 * (index % 2):02}' for index in range(12)]
        bound = {}
        for label, spelling in (('original', names), ('renamed', renamed)):
            undo = dict(zip(spelling, names))
            with self.subTest(label):
                found, wanted, internal = self.spokes(spelling)
                self.assertEqual((len(internal), len(found)), (13, 24))
                mapping = io_thkox.bind_internal(found, wanted, internal, limit=100)
                self.assertEqual(sorted(mapping.values()), sorted(internal))
                self.assertEqual(Counter(self.induced(found, mapping).values()),
                                 Counter(tuple(row['terminals'].values()) for row in wanted))
                bound[label] = {rect: tuple(undo.get(net, net) for net in nets)
                                for rect, nets in self.induced(found, mapping).items()}
        self.assertEqual(bound['original'], bound['renamed'])
        self.assertEqual(len(bound['original']), 24)
        for drain in ('D1', 'Z1'):
            with self.subTest(drain=drain):
                found, wanted, internal = self.hub(drain)
                mapping = io_thkox.bind_internal(found, wanted, internal, limit=100)
                self.assertEqual(len(mapping), 17)
                self.assertEqual(Counter(self.induced(found, mapping).values()),
                                 Counter(tuple(row['terminals'].values()) for row in wanted))

    def test_renaming_one_net_renames_the_binding_and_nothing_else(self):
        bound = {}
        for drain in ('D1', 'Z1'):
            found, wanted, internal = self.hub(drain)
            bound[drain] = {rect: tuple('D1' if net == 'Z1' else net for net in nets)
                            for rect, nets in self.induced(found, io_thkox.bind_internal(
                                found, wanted, internal, limit=100)).items()}
        self.assertEqual(bound['D1'], bound['Z1'])
        self.assertEqual(len(bound['D1']), 26)

class ApplicationSideInputs(unittest.TestCase):
    """The RC step runs in an application whose Python cannot import the model generators."""

    def test_library_digest_replaces_the_model_import(self):
        raw = ROOT/'models/lib'/Path(io_thkox.LIBRARY).name
        with tempfile.TemporaryDirectory() as directory:
            kit = Path(directory)
            for name in (io_thkox.MODULE, *(f'devices/thkox/{kind}.json' for kind in io_thkox.DEVICES)):
                (kit/name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT/name, kit/name)
            (kit/io_thkox.LIBRARY).parent.mkdir(parents=True)
            from generators.symbols.schematic import thkox_library_source
            shutil.copyfile(thkox_library_source(ROOT), kit/io_thkox.LIBRARY)
            good = io_thkox.digest(kit/io_thkox.LIBRARY)
            blocked = {'generators.symbols.schematic': None}
            with patch.object(io_thkox.layout_rc, 'selected_corner') as selected:
                with patch.dict('sys.modules', blocked), self.assertRaises(ImportError):
                    io_thkox.selected_inputs(kit, 'typ')
                with patch.dict('sys.modules', blocked):
                    self.assertIs(io_thkox.selected_inputs(kit, 'typ', good), selected.return_value)
                    for stale in ('0' * 64, io_thkox.digest(raw)):
                        with self.assertRaisesRegex(ValueError, 'stale installed thick-oxide library'):
                            io_thkox.selected_inputs(kit, 'typ', stale)


MEASURE = """
import json, sys
sys.path.insert(0, {root!r})
from types import SimpleNamespace
from pathlib import Path
from generators.klayout import release
from generators.pex import extract, layout_rc, spice_writer

folder = Path({folder!r})
tech = layout_rc.scaled_technology(extract.technology(), SimpleNamespace(
    metal_sheet_r_multiplier=1, via_r_per_cut_multiplier=1))
bindings = release.read(folder/'bindings.json')
geometry, _, _, _ = spice_writer.read_layout(folder/'series.gds', tech, Path({root!r}))
regions = layout_rc.named_regions(geometry, bindings['nets'], tech)['MID']
ports = layout_rc.wire_ports(bindings)['MID']
result = {{}}
for name, accesses in (('with_pin', ports), ('terminals_only', ports[1:])):
    edges, nodes = spice_writer.native_network(regions, accesses, tech)
    (a, b, ohm), = edges
    result[name] = dict(ohm=ohm, ends=sorted([a, b]), terminals=sorted([nodes['XA.D'], nodes['XB.G']]),
                        pin_is_xa_d=nodes.get('pin.MID') == nodes['XA.D'])
(folder/'result.json').write_text(json.dumps(result))
"""


class AnchorResistance(unittest.TestCase):
    def test_internal_pin_adds_nothing_to_the_terminal_network(self):
        """The pin at a landing must give the resistance the terminal ports alone give."""
        app = shutil.which(executable('klayout'))
        if app is None and os.environ.get('ZPDK45_TEST_MODE') != 'full':
            self.skipTest('KLayout application is missing')
        schematic = io_thkox.read_reference(reference(SERIES), 'TOP', ROOT)
        proof = SimpleNamespace(require_match=lambda *args: None)
        for metal1 in (('MID',), ()):
            with self.subTest(metal1=metal1), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                draw(ROOT, folder/'series.gds', SERIES, metal1=metal1)
                bindings = asdict(io_thkox.bind_layout(folder/'series.gds', None, None, proof, schematic,
                                                       Inputs(ROOT), extract.technology()))
                bindings['dbu_nm'] = float(bindings['dbu_nm'])
                (folder/'bindings.json').write_text(json.dumps(bindings))
                (folder/'measure.py').write_text(MEASURE.format(root=str(ROOT), folder=str(folder)))
                run = subprocess.run([app, '-b', '-r', str(folder/'measure.py')], timeout=120, text=True,
                                     capture_output=True, env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
                self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
                found = release.loads_strict((folder/'result.json').read_bytes(), source='measurement')
                with_pin, bare = found['with_pin'], found['terminals_only']
                self.assertEqual(with_pin['ends'], with_pin['terminals'])
                self.assertEqual(bare['ends'], bare['terminals'])
                self.assertTrue(with_pin['pin_is_xa_d'])
                self.assertGreater(bare['ohm'], 1)
                self.assertAlmostEqual(with_pin['ohm'], bare['ohm'], delta=1e-9)
