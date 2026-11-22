# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Model-free writer contracts; no KLayout import or native execution."""
from dataclasses import replace
import math
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from examples.analog.layout import build as layouts
from examples.analog.sim import netlist
from generators.klayout import netlist_ref
from generators.pcells import mos, tap
from generators.pcells.tapvia import Inputs
from generators.pex import spice_writer as writer


def shorted(text):
    """Independently short written R edges and discard C, then parse MOS."""
    parent = {}
    def root(n):
        parent.setdefault(n, n)
        if parent[n] != n:
            parent[n] = root(parent[n])
        return parent[n]
    lines = text.splitlines()
    pins = next(l.split()[2:] for l in lines if l.startswith('.subckt'))
    for line in lines:
        fields = line.split()
        if fields and fields[0].startswith('R'):
            a, b = map(root, fields[1:3])
            parent[a] = b
    groups = {}
    for name in list(parent):
        groups.setdefault(root(name), []).append(name)
    aliases = {n: next((p for p in pins if p in group),
                       next((x for x in group if not x.startswith('px')), min(group)))
               for group in groups.values() for n in group}
    result = []
    for line in lines:
        fields = line.split()
        if fields and fields[0][0] in 'RC':
            continue
        if fields and fields[0].startswith('X'):
            fields[1:5] = [aliases.get(n, n) for n in fields[1:5]]
            line = ' '.join(fields)
        result.append(line)
    return '\n'.join(result)+'\n'


class WriterContracts(unittest.TestCase):
    def setUp(self):
        self.native = patch('generators.pex.extract._pya', side_effect=AssertionError('native import'))
        self.native.start()
        self.addCleanup(self.native.stop)

    def test_exact_ports_all_designs(self):
        inputs = Inputs()
        m1 = inputs.layers['metal1']['gds_layer']
        for name in netlist.NAMES:
            design = layouts.load(name)
            layout = layouts.build(design)
            ports = writer.terminal_ports(design, layout)
            self.assertEqual(len(ports), 4*len(design['devices']))
            # Independently locate the original contiguous MOS block, then
            # compare every complete landing rectangle (not just its centre).
            start = 0
            for dev, indices in zip(design['devices'], layout.taps):
                geometry = mos(dev['device'], **dev['parameters'])
                block = layout.rectangles[start:start+len(geometry.rectangles)]
                dx = block[0].x1-geometry.rectangles[0].x1
                dy = block[0].y1-geometry.rectangles[0].y1
                for terminal in ('D', 'G', 'S', 'B'):
                    port = next(p for p in ports if p.key == dev['name']+'.'+terminal)
                    if terminal == 'B':
                        r = next(layout.rectangles[j] for j in indices if layout.rectangles[j].layer == m1)
                        expected = (r.x1,r.y1,r.x2,r.y2)
                    else:
                        r = geometry.terminals[terminal][0]
                        expected = (r.x1+dx,r.y1+dy,r.x2+dx,r.y2+dy)
                    self.assertEqual(port.rect, expected)
                    self.assertEqual(port.net, dev['terminals'][terminal])
                    self.assertEqual(port.layer, 'metal1')
                # The next block begins after the tap's drop and well bridge.
                start = max(indices)+1+5

    def test_missing_or_ambiguous_template(self):
        design = layouts.load('inv')
        layout = layouts.build(design)
        with self.assertRaises(ValueError):
            writer.terminal_ports(design, replace(layout, rectangles=layout.rectangles[1:]))
        geometry = mos(design['devices'][0]['device'], **design['devices'][0]['parameters'])
        duplicate = tuple(replace(r,y1=r.y1+10000,y2=r.y2+10000) for r in geometry.rectangles)
        with self.assertRaisesRegex(ValueError, 'found 2'):
            writer.unique_offset(geometry.rectangles, geometry.rectangles+duplicate)
        with self.assertRaisesRegex(ValueError, 'found 0'):
            writer.unique_offset(geometry.rectangles, geometry.rectangles[:-1])
        # An ambiguous MOS in an instance's own segment also fails closed.
        placed = layout.rectangles[:len(geometry.rectangles)]
        duplicate = tuple(replace(r, y1=r.y1+10000, y2=r.y2+10000) for r in placed)
        mutated = replace(layout, rectangles=duplicate+layout.rectangles)
        with self.assertRaisesRegex(ValueError, 'found 2'):
            writer.terminal_ports(design, mutated)

    def test_missing_ambiguous_and_misplaced_body_access(self):
        design = layouts.load('inv')
        layout = layouts.build(design)
        indices = layout.taps[0]
        missing = replace(layout, rectangles=tuple(r for j, r in enumerate(layout.rectangles)
                                                   if j != indices[0]))
        with self.assertRaisesRegex(ValueError, 'found 0'):
            writer.terminal_ports(design, missing)
        added = tuple(replace(layout.rectangles[j], y1=layout.rectangles[j].y1+10000,
                              y2=layout.rectangles[j].y2+10000) for j in indices)
        with self.assertRaisesRegex(ValueError, 'found 2'):
            writer.terminal_ports(design, replace(layout, rectangles=layout.rectangles+added))
        moved = tuple(replace(r, y1=r.y1+10000, y2=r.y2+10000) if j in indices else r
                      for j, r in enumerate(layout.rectangles))
        with self.assertRaisesRegex(ValueError, 'placement'):
            writer.terminal_ports(design, replace(layout, rectangles=moved))

    def test_identical_mirror_pair_has_distinct_ports(self):
        design = layouts.load('mirror')
        layout = layouts.build(design)
        ports = writer.terminal_ports(design, layout)
        first, second = design['devices'][:2]
        self.assertEqual(first['parameters'], second['parameters'])
        for terminal in ('D', 'G', 'S', 'B'):
            a = next(p for p in ports if p.key == first['name']+'.'+terminal)
            b = next(p for p in ports if p.key == second['name']+'.'+terminal)
            self.assertNotEqual(a.rect, b.rect)
        self.assertEqual(ports, writer.terminal_ports(design,
            rectangles=tuple(reversed(layout.rectangles))))

    def test_labels_layers_and_port_controls(self):
        self.assertEqual(writer.validate_labels([['A'],['B']], ['A','B']), ['A','B'])
        for groups in ([[],['B']], [['A','A'],['B']], [['A'],['A']], [['X'],['B']], [['A']]):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                writer.validate_labels(groups, ['A','B'])
        with self.assertRaises(ValueError):
            writer.validate_layer(65530, 0)
        port = writer.Port('P','A','metal1',(0,0,5,5))
        with self.assertRaises(ValueError):
            writer.validate_port(port, lambda layer, rect: False)
        writer.validate_port(port, lambda layer, rect: True)
        tech = writer.metal_technology()
        self.assertEqual(set(tech['layers']), {f'metal{i}' for i in range(1,11)} | {f'via{i}' for i in range(1,10)})

    def test_zero_edges_and_invalid_resistance(self):
        edges, ports = writer.merge_network(range(4), [(0,1,0),(1,2,2),(2,3,3),(0,2,4)], {'a':0,'b':3})
        self.assertEqual(edges, [(0,2,2),(0,2,4),(2,3,3)])
        self.assertEqual(ports, {'a':0,'b':3})
        for invalid in (-1, math.inf, math.nan):
            with self.assertRaises(ValueError):
                writer.merge_network(range(2), [(0,1,invalid)], {})

    def test_serializer_short_round_trip_all_designs(self):
        for name in netlist.NAMES:
            design = layouts.load(name)
            ports = writer.terminal_ports(design)
            networks = {}
            for net in design['nets']:
                selected = [p for p in ports if p.net == net]
                networks[net] = ([(0,j+1,j+1.5) for j in range(len(selected))],
                    {'pin.'+net:0, **{p.key:j+1 for j,p in enumerate(selected)}})
            caps = [{'a':design['nets'][0], 'b':design['nets'][1], 'farads':1e-16}]
            text, _ = writer.render(design, networks, caps)
            self.assertEqual(text, writer.render(design, networks, caps)[0])
            self.assertFalse(re.search(r'(?i)(?<![A-Za-z0-9_])(?:listing|showmod|show|wnflag)(?![A-Za-z0-9_])', text))
            self.assertEqual(next(l for l in text.splitlines() if l.startswith('.subckt')).split()[2:], design['pins'])
            actual, ignored = netlist_ref.parse(shorted(text), netlist.circuit_name(name))
            reference, _ = netlist_ref.parse(netlist.render(design), netlist.circuit_name(name))
            self.assertEqual(actual, reference)
            self.assertFalse(ignored)
            # Deliberately wrong terminal survives R shorting and is detected.
            changed = text.replace('MN ', 'MN ', 1).splitlines()
            index = next(i for i,l in enumerate(changed) if l.startswith('X'))
            fields = changed[index].split()
            fields[1] = design['nets'][1]
            changed[index] = ' '.join(fields)
            bad, _ = netlist_ref.parse(shorted('\n'.join(changed)), netlist.circuit_name(name))
            self.assertNotEqual(bad, reference)

    def test_independent_written_network_checker_controls(self):
        from checks.pex.netlist_oracle import resistance, shorted as collapse
        text = 'R_a A x 10\nR_b x B 10\nR_c A B 20\n'
        self.assertAlmostEqual(resistance(text, 'A', 'B'), 10)
        with self.assertRaises(ValueError):
            resistance(text, 'A', 'isolated')
        for invalid in ('0', '-1', 'nan', 'inf'):
            with self.assertRaises(ValueError):
                resistance('R_0 A B '+invalid, 'A', 'B')
        with self.assertRaises(ValueError):
            collapse(text, ['A', 'B'])
        self.assertEqual(resistance('', 'A', 'A'), 0)

    def test_capacitor_checker_negative_controls(self):
        from checks.pex.netlist_oracle import check_capacitors
        expected = [('A', 'B', 1e-16)]
        check_capacitors('C0 A B 1e-16', expected)
        for text in ('', 'C0 A B 2e-16', 'C0 A X 1e-16',
                     'C0 A B 1e-16\nC1 A B 1e-16', 'C0 A B nan'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                check_capacitors(text, expected)

    def test_no_file_on_validation_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)/'net.spice'
            with patch.object(writer, 'read_layout', side_effect=ValueError('missing port')):
                with self.assertRaises(ValueError):
                    writer.write(layouts.load('inv'), 'unused.gds', output)
            self.assertFalse(output.exists())


class SubstrateConventionTests(unittest.TestCase):
    def test_ambiguous_body_refuses_before_native_extraction(self):
        from copy import deepcopy
        design=deepcopy(layouts.load('mirror'))
        design['devices'][0]['terminals']['B']='IOUT'
        with patch.object(writer,'read_layout') as native:
            with self.assertRaisesRegex(ValueError,'exactly one substrate net'):
                writer.write(design,'unused.gds','unused.spice')
            native.assert_not_called()

    def test_common_nmos_body_is_required(self):
        from generators.pex.spice_writer import substrate_net
        from examples.analog.layout import build
        from copy import deepcopy
        for name in ('inv','mirror','ota5t'):
            design=build.load(name)
            self.assertEqual(substrate_net(design),'VSS')
            bad=deepcopy(design)
            bad['devices']=[d for d in bad['devices'] if d['device']!='nfet_core']
            with self.assertRaisesRegex(ValueError,'exactly one substrate net'):
                substrate_net(bad)
        design=deepcopy(build.load('mirror'))
        devices=[d for d in design['devices'] if d['device']=='nfet_core']
        devices[-1]['terminals']['B']='different_body'
        with self.assertRaisesRegex(ValueError,'exactly one substrate net'):
            substrate_net(design)
        for invalid in (None, '', [], {}, True):
            bad=deepcopy(build.load('mirror'))
            next(d for d in bad['devices'] if d['device']=='nfet_core')['terminals']['B']=invalid
            with self.subTest(body=invalid), self.assertRaisesRegex(ValueError,'exactly one substrate net'):
                substrate_net(bad)
