# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Top-level nets and M1/XM1 identity in the reference netlist reader."""
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from generators.klayout import netlist_ref
from tools import zpdk45_lvs as cli

NF = '.subckt NF d g s b\nMn d g int1 b nfet_core W=1u L=1u\nMp int1 g s b nfet_core W=1u L=1u\n.ends\n'
STK = ('.subckt STK GA GB OUT VSS\nX1 OUT GA mid VSS NF\nX2 mid GB VSS VSS NF\n.ends\n')
MOS = 'M1 D G S B nfet_core W=1u L=1u'
WRAP = 'XM1 D G S B nfet_core_x W=1u L=1u NF=1 M=1'
RES = 'XM1 D G res_poly W=1000 L=1000'
STACK = '.subckt TOP D G S B\n{}\n{}\n.ends\n'


def names(spec):
    return [device['name'] for device in spec['devices']]


class TopNets(unittest.TestCase):
    def read(self, text):
        spec, _ = netlist_ref.parse_hierarchical(text, 'STK')
        return spec

    def test_top_internal_net_kept_and_child_nets_scoped(self):
        spec = self.read(STK + NF)
        nets = [net[0] for net in spec['expected_nets']]
        self.assertIn('mid', nets)
        self.assertNotIn('H6d6964', nets)
        scoped = [n for n in nets if n.startswith('H')]
        self.assertEqual(len(scoped), 2)
        self.assertEqual(len(set(scoped)), 2)
        self.assertTrue(all(n.endswith('_' + 'int1'.encode().hex()) for n in scoped))

    def test_mixed_case_top_net_unified_with_first_spelling(self):
        text = '.subckt STK GA GB OUT VSS\nX1 OUT GA Mid VSS NF\nX2 mid GB VSS VSS NF\n.ends\n' + NF
        nets = [net[0] for net in self.read(text)['expected_nets']]
        self.assertIn('Mid', nets)
        self.assertNotIn('mid', nets)

    def test_adversarial_top_nets_fail_closed(self):
        for net, token in (('H6d6964', 'TOP_PORT_SCOPED_NAME_COLLISION'), ('0', 'UNSUPPORTED_SPICE_GROUND'),
                           ('gnd', 'IMPLICIT_SUBCKT_GND'), ('GND', 'IMPLICIT_SUBCKT_GND')):
            text = STK.replace('mid', net) + NF
            with self.subTest(net=net), self.assertRaisesRegex(ValueError, f'^{token}$'):
                netlist_ref.flatten(text, 'STK')

    def test_child_scoped_name_cannot_hit_top_net(self):
        # A top net spelled like a child label is refused, whichever comes first.
        label = netlist_ref.hierarchy_name(('x1',), 'int1')
        for body in (f'X1 OUT GA {label} VSS NF\nX2 mid GB VSS VSS NF',
                     f'X2 mid GB VSS VSS NF\nX1 OUT GA {label} VSS NF'):
            with self.assertRaises(ValueError):
                netlist_ref.flatten(f'.subckt STK GA GB OUT VSS\n{body}\n.ends\n' + NF, 'STK')


class XmDisambiguation(unittest.TestCase):
    def test_direct_and_wrapped_in_both_orders(self):
        for second in (WRAP, RES):
            for pair in ((MOS, second), (second, MOS)):
                text = STACK.format(*pair)
                with self.subTest(pair=pair):
                    spec, _ = netlist_ref.parse(text, 'TOP')
                    found = names(spec)
                    self.assertEqual(sorted(found), ['M1', 'XM1'])
                    self.assertEqual(len({n.lower() for n in found}), 2)

    def test_x1_with_m1_and_xm1(self):
        text = STACK.format(MOS, WRAP).replace('.ends', 'X1 D G S B nfet_core_x W=1u L=1u NF=1 M=1\n.ends')
        spec, _ = netlist_ref.parse(text, 'TOP')
        self.assertEqual(sorted(names(spec)), ['M1', 'X1', 'XM1'])

    def test_non_colliding_wrapper_keeps_short_name(self):
        spec, _ = netlist_ref.parse(STACK.format(MOS, WRAP.replace('XM1', 'XM2')), 'TOP')
        self.assertEqual(sorted(names(spec)), ['M1', 'M2'])

    def test_case_variant_collision_and_true_duplicates(self):
        spec, _ = netlist_ref.parse(STACK.format(MOS, WRAP.replace('XM1', 'Xm1')), 'TOP')
        self.assertEqual(sorted(names(spec)), ['M1', 'Xm1'])
        wrap_lower = WRAP.replace('XM1', 'xm1')
        for pair in ((MOS, MOS.replace('M1', 'm1')), (WRAP, wrap_lower),
                     (MOS, WRAP, wrap_lower), (WRAP, MOS, wrap_lower)):
            text = '.subckt TOP D G S B\n' + '\n'.join(pair) + '\n.ends\n'
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, '^DUPLICATE_INSTANCE$'):
                netlist_ref.parse(text, 'TOP')


HEAD = '.subckt TOP GA GB OUT VSS\n'
LEAF = '.ends\n.subckt NF D G S B\nM2 D G S B nfet_core W=1u L=100n\n.ends\n'


def stack(wire, device_first=False):
    """Two stacked nMOS joined by a top wire; one is a child call, one is direct M1."""
    cards = [f'Xup OUT GA {wire} VSS NF', f'M1 {wire} GB VSS VSS nfet_core W=1.5u L=100n']
    return HEAD + '\n'.join(cards[::-1] if device_first else cards) + '\n' + LEAF


def terminal_labels(spec):
    return {label for device in spec['devices'] for label in device['terminals'].values()}


class MixedTopWires(unittest.TestCase):
    """The mixed reference names a top wire exactly as its device terminals do."""

    def test_public_labels_match_device_terminals(self):
        bit = 'B' + 'n[0]'.encode().hex()
        for wire, label in (('mid', 'mid'), ('Mid', 'Mid'), ('n[0]', bit)):
            spec, public, _ = cli.mixed_reference(stack(wire), 'TOP')
            with self.subTest(wire=wire):
                self.assertEqual(public[wire], label)
                self.assertIn(label, terminal_labels(spec))
                self.assertEqual([net for net, in spec['expected_nets']].count(label), 1)
                self.assertFalse(netlist_ref.hierarchy_name((), wire) in public.values())

    def test_first_spelling_names_the_public_wire(self):
        text = stack('Mid').replace('M1 Mid', 'M1 mid')
        spec, public, _ = cli.mixed_reference(text, 'TOP')
        self.assertEqual(public['Mid'], 'Mid')
        self.assertNotIn('mid', public)
        self.assertIn('Mid', terminal_labels(spec))

    def test_wire_on_unused_formal_pin_keeps_a_label(self):
        text = HEAD + 'Xup OUT GA GB VSS spare NF2\n.ends\n' + (
            '.subckt NF2 D G S B X\nM2 D G S B nfet_core W=1u L=100n\n.ends\n')
        spec, public, _ = cli.mixed_reference(text, 'TOP')
        self.assertEqual(public['spare'], 'spare')
        self.assertNotIn('spare', terminal_labels(spec))
        self.assertIn(['spare'], spec['expected_nets'])

    def test_private_child_nets_stay_scoped(self):
        text = HEAD + 'X1 OUT GA mid VSS NFI\nX2 mid GB VSS VSS NFI\n' + (
            '.ends\n.subckt NFI D G S B\nMa D G int S nfet_core W=1u L=100n\n'
            'Mb int G S B nfet_core W=1u L=100n\n.ends\n')
        spec, public, _ = cli.mixed_reference(text, 'TOP')
        self.assertNotIn('int', public)
        private = sorted(label for label in terminal_labels(spec) if label.startswith('H'))
        self.assertEqual(len(private), 2)
        self.assertIn('mid', terminal_labels(spec))

    def test_device_names_do_not_reserve_wire_names(self):
        # M1 and M2 are generated as MH6d31 and MH6d32; those are legal wires.
        for wire, device in (('MH6d31', 'M1'), ('MH6d32', 'M2')):
            cards = (f'X1 OUT GA {wire} VSS NF', f'{device} {wire} GB VSS VSS nfet_core W=1u L=1u')
            for order in (cards, cards[::-1]):
                text = HEAD + '\n'.join(order) + '\n' + LEAF
                with self.subTest(wire=wire, order=order):
                    spec, _ = netlist_ref.parse_hierarchical(text, 'TOP')
                    self.assertEqual([net for net, in spec['expected_nets']].count(wire), 1)
                    self.assertIn(wire, [d['name'] for d in spec['devices']])

    def test_reserved_names_stay_refused_in_both_orders(self):
        for wire in ('H6d6964', 'H6d31_6d'):
            for first in (True, False):
                with self.subTest(wire=wire, first=first), self.assertRaises(ValueError):
                    netlist_ref.flatten(stack(wire, first), 'TOP')
        for port in ('H6d6964',):
            with self.assertRaises(ValueError):
                netlist_ref.flatten(stack('mid').replace('GA', port), 'TOP')


class LiveMixedTopWires(unittest.TestCase):
    """Pinned KLayout LVS over a drawn two-nMOS stack with a labelled middle wire."""

    def setUp(self):
        from generators.klayout.manifest import executable
        if not (shutil.which(executable('klayout')) or shutil.which('klayout')):
            self.skipTest('KLayout application is missing')
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def lvs(self, key, mode, wire, text, misplaced=False, cell='TOP'):
        from checks.lvs.devices.fixtures import write_layout
        from checks.lvs.netlist.guarded_cases import circuit
        from generators.pcells.tapvia import Inputs
        layout, source, report = (self.work / f'{key}.{ext}' for ext in ('gds', 'cdl', 'lvsdb'))
        fixture = circuit(cell, [('nfet_core', 1000, 100, 1, 1, ('OUT', 'GA', wire, 'VSS')),
                                  ('nfet_core', 1500, 100, 1, 1, (wire, 'GB', 'VSS', 'VSS'))])
        if misplaced:  # Move the wire's label onto an isolated conductor.
            fixture['labels'] = [row for row in fixture['labels'] if row[1] != wire]
            inputs = Inputs()
            x = max(rect.x2 for rect in fixture['shapes']) + int(2000 / inputs.dbu_nm)
            width = int(inputs.rule('METAL5.1'))
            fixture['shapes'].append(inputs.rectangle('metal5', (x, 0, x + 10 * width, width)))
            fixture['labels'].append(('metal5', wire, x + int(inputs.grid), int(inputs.grid)))
        write_layout(fixture, layout)
        source.write_text(text)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = cli.main(['--layout', str(layout), mode, str(source), '--cell', cell,
                             '--report', str(report), '--timeout', '60'])
        return code, output.getvalue()

    def test_scalar_wire_matches_in_both_modes_and_misplaced_label_fails(self):
        text = stack('mid')
        for key, mode in (('mixed', '--mixed-netlist'), ('plain', '--netlist')):
            code, out = self.lvs(key, mode, 'mid', text)
            self.assertEqual(code, 0, out)
        code, out = self.lvs('moved', '--mixed-netlist', 'mid', text, misplaced=True)
        self.assertEqual(code, 1, out)

    def test_bus_bit_wire_matches_and_misplaced_label_fails(self):
        text = stack('n[0]')
        code, out = self.lvs('bus', '--mixed-netlist', 'n[0]', text)
        self.assertEqual(code, 0, out)
        code, out = self.lvs('busmoved', '--mixed-netlist', 'n[0]', text, misplaced=True)
        self.assertEqual(code, 1, out)

    def test_wire_named_like_a_device_passes_in_both_orders(self):
        wire = 'MH6d31'
        for key, first in (('device', True), ('call', False)):
            code, out = self.lvs(key, '--netlist', wire, stack(wire, first))
            self.assertEqual(code, 0, out)

    def test_cell_named_like_an_encoded_bus_bit(self):
        # The circuit name is not a net: a cell spelled like n[0]'s label is valid.
        wire = 'n[0]'
        cell = 'B' + wire.encode().hex()
        text = stack(wire).replace('TOP', cell)
        for key, mode in (('cellmixed', '--mixed-netlist'), ('cellplain', '--netlist')):
            code, out = self.lvs(key, mode, wire, text, cell=cell)
            self.assertEqual(code, 0, out)
        code, out = self.lvs('cellmoved', '--mixed-netlist', wire, text, misplaced=True, cell=cell)
        self.assertEqual(code, 1, out)
        # A second, literal wire with the encoded spelling is still a collision.
        clash = text.replace('M1 ' + wire, 'M1 ' + cell.lower())
        with self.assertRaisesRegex(ValueError, '^SCALAR_PORT_COLLISION$'):
            cli.mixed_reference(clash, cell)


class LegacyClosureTopWires(unittest.TestCase):
    """Generated closure layouts label top wires with their plain CDL spelling."""

    def check(self, module, build, wires):
        import klayout.db as db
        from generators.klayout.manifest import executable
        if not (shutil.which(executable('klayout')) or shutil.which('klayout')):
            self.skipTest('KLayout application is missing')
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        build(work)
        gds, cdl = (work / name for name in module.VIEWS)
        layout = db.Layout()
        layout.read(str(gds))
        labels = {shape.text.string for index in layout.layer_indexes()
                  for shape in layout.top_cell().shapes(index).each() if shape.is_text()}
        self.assertTrue(set(wires) <= labels, sorted(labels))
        self.assertFalse({netlist_ref.hierarchy_name((), wire) for wire in wires} & labels)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = cli.main(['--layout', str(gds), '--netlist', str(cdl), '--cell', module.BLOCK_NAME,
                             '--report', str(work / 'top.lvsdb'), '--timeout', '60'])
        self.assertEqual(code, 0, output.getvalue())

    def test_mirrored_block(self):
        from tools import mirrored_block_closure as module
        self.check(module, module.build_mirrored_block, module.LINKS)

    def test_diagonal_abutment_block(self):
        from tools import integrated_closure as module
        self.check(module, module.build_diagonal_abutment_block, module.ROUTED)
