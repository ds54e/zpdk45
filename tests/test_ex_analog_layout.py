# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Model-free geometry measurements, independent of builder placement metadata."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
import unittest
from pathlib import Path
import sys
from unittest.mock import patch

# Discovery may originate in another checkout: bind imports to this candidate.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from examples.analog.layout.build import build, load, negative
from examples.analog.sim.netlist import DESIGN_NAMES
from generators.pcells.tapvia import Inputs
from generators.pcells import mos
from test_pcell_mos import components, intersection, subtract
from test_pcell_tapvia import covered_box


def drawing_rectangles(layout, inputs):
    return {name: [r for r in layout.rectangles if (r.layer, r.datatype) ==
                   (spec['gds_layer'], spec['purposes']['drawing'])]
            for name, spec in inputs.layers.items()}


def channels_in_well(layers, well):
    """Find channels in a single well rectangle of an unmodified example."""
    return {gate for active in layers['active'] for poly in layers['poly']
            if (gate := intersection(active, poly))
            and any(intersection(gate, r) == gate for r in layers[well])}


def measured_devices(layout):
    """Recover active islands and measure channels with the required body well."""
    inputs = Inputs()
    by_layer = drawing_rectangles(layout, inputs)
    ntap, ptap = (inputs.tap_layers(kind) for kind in ('ntap', 'ptap'))
    measured = []
    for island in components(by_layer['active']):
        gates = {g for a in island for p in by_layer['poly'] if (g := intersection(a, p))}
        if not gates:
            continue  # Actual taps have no gate intersections.
        dimensions = {(g.x2 - g.x1, g.y2 - g.y1) for g in gates}
        if len(dimensions) != 1:
            raise ValueError('Nonuniform finger dimensions')
        length, width = dimensions.pop()
        classes = []
        for device, implant_tap, body_tap in (('nfet_core', ntap, ptap), ('pfet_core', ptap, ntap)):
            implant = implant_tap['implant']
            if all(any(intersection(g, r) == g for r in by_layer[implant]) for g in gates):
                classes.append((device, body_tap['well'], implant_tap['well']))
        if len(classes) != 1:
            raise ValueError('Unclassified or ambiguous channel')
        device, well, opposite_well = classes[0]
        for gate in gates:
            box = (gate.x1, gate.y1, gate.x2, gate.y2)
            if not covered_box(box, by_layer[well]):
                raise ValueError(f'{device} channel {box} has incomplete coverage by required well {well}')
            if any(intersection(gate, r) for r in by_layer[opposite_well]):
                raise ValueError(f'{device} channel {box} overlaps opposite well {opposite_well}')
        measured.append((device, width * inputs.dbu_nm, length * inputs.dbu_nm, len(gates)))
    return Counter(measured)


def measured_connections(layout, design):
    """Trace physical M1/via1/M2 unions from PCell accesses to labelled buses."""
    i = Inputs()
    layers = {name: [r for r in layout.rectangles if (r.layer, r.datatype) ==
                    (spec['gds_layer'], spec['purposes']['drawing'])]
              for name, spec in i.layers.items()}
    groups = [(name, group) for name in ('metal1', 'metal2') for group in components(layers[name])]
    parents = list(range(len(groups)))

    def find(j):
        while j != parents[j]:
            j = parents[j]
        return j

    for via in layers['via1']:
        linked = [j for j, (_, group) in enumerate(groups) if any(intersection(via, r) for r in group)]
        for j in linked[1:]:
            parents[find(j)] = find(linked[0])
    labelled = {}
    for layer, _, net, x, y in layout.labels:
        for j, (name, group) in enumerate(groups):
            if layer == i.layers[name]['gds_layer'] and any(r.x1 < x < r.x2 and r.y1 < y < r.y2 for r in group):
                labelled.setdefault(find(j), set()).add(net)

    def net_at(access):
        nets = set()
        for j, (name, group) in enumerate(groups):
            if name == 'metal1' and any(intersection(access, r) for r in group):
                nets.update(labelled.get(find(j), set()))
        if len(nets) != 1:
            raise AssertionError('open or short at physical terminal: '+str(nets))
        return nets.pop()

    islands = components(layers['active'])
    channels = sorted([group for group in islands if any(intersection(a, p) for a in group for p in layers['poly'])],
                      key=lambda group: min(r.x1 for r in group))
    taps = [group for group in islands if not any(intersection(a, p) for a in group for p in layers['poly'])]
    if len(channels) != len(design['devices']):
        raise AssertionError('physical device inventory differs')
    result = {}
    for island, device in zip(channels, design['devices']):
        geometry = mos(device['device'], **device['parameters'])
        local_active = [r for r in geometry.rectangles if r.layer == i.layers['active']['gds_layer']]
        dx = min(r.x1 for r in island)-min(r.x1 for r in local_active)
        dy = min(r.y1 for r in island)-min(r.y1 for r in local_active)
        accesses = {pin: [replace(r, x1=r.x1+dx, x2=r.x2+dx, y1=r.y1+dy, y2=r.y2+dy) for r in rs]
                    for pin, rs in geometry.terminals.items()}
        nets = {}
        for pin in ('D', 'G', 'S'):
            connected = {net_at(r) for r in accesses[pin]}
            if len(connected) != 1:
                raise AssertionError('finger connections differ')
            nets[pin] = connected.pop()
        well = i.tap_layers('ptap' if device['device'] == 'nfet_core' else 'ntap')['well']
        body = accesses['B'][0]
        wells = [group for group in components(layers[well]) if any(intersection(body, r) for r in group)]
        body_contacts = [c for tap in taps for a in tap for c in layers['contact']
                         if intersection(a, c) and any(intersection(a, w) for group in wells for w in group)]
        body_nets = {net_at(c) for c in body_contacts}
        if len(body_nets) != 1:
            raise AssertionError('body connections differ')
        nets['B'] = body_nets.pop()
        result[device['name']] = nets
    return result


class AnalogLayoutTest(unittest.TestCase):
    def test_physical_terminal_connections_and_builder_fault(self):
        from examples.analog.layout import build as builder
        source = Path(builder.__file__).read_text()
        changed = source.replace("drop(access, d['terminals'][name])",
                                 "drop(access, d['terminals']['G'] if name == 'D' else d['terminals'][name])")
        self.assertNotEqual(source, changed)
        namespace = dict(vars(builder))
        exec(compile(changed, '<changed-analog-builder>', 'exec'), namespace)
        for name in DESIGN_NAMES:
            design = load(name)
            expected = {d['name']: d['terminals'] for d in design['devices']}
            self.assertEqual(measured_connections(build(design), design), expected)
            with self.subTest(design=name), self.assertRaises(AssertionError):
                self.assertEqual(measured_connections(namespace['build'](design), design), expected)

    def test_measured_geometry(self):
        for name,count in (('inv',2),('mirror',2),('ota5t',6),('comparator',10)):
            d=load(name); layout=build(d)
            expected=Counter((v['device'],v['parameters']['W'],v['parameters']['L'],v['parameters']['NF']) for v in d['devices'])
            self.assertEqual(measured_devices(layout),expected)
            self.assertEqual(sum(measured_devices(layout).values()),count)
            self.assertEqual(Counter(t[2] for t in layout.labels),Counter(d['nets']))
            self.assertEqual(Counter(t[2] for t in layout.pins),Counter(d['pins']))
            i=Inputs(); grid=i.grid
            for r in layout.rectangles:
                self.assertTrue(all(type(v) is int and v%grid==0 for v in (r.x1,r.y1,r.x2,r.y2)))
            self.assertTrue(all(x%grid==y%grid==0 for _,_,_,x,y in layout.labels+layout.pins))
            self.assertEqual(layout.canonical_bytes(),build(d).canonical_bytes())

    def test_measurement_detects_changed_channel(self):
        l=build(load('inv')); i=Inputs(); layer=i.layers['poly']['gds_layer']
        rs=list(l.rectangles)
        j=next(j for j,r in enumerate(rs) if r.layer==layer and r.y1<0)
        rs[j]=replace(rs[j],x2=rs[j].x2+int(i.grid))
        self.assertNotEqual(measured_devices(l),measured_devices(replace(l,rectangles=tuple(rs))))

    def test_measurement_rejects_opposite_well_overlap(self):
        design = load('inv')
        layout = build(design)
        inputs = Inputs()
        well = inputs.tap_layers('ptap')['well']
        opposite_well = inputs.tap_layers('ntap')['well']
        gate, = channels_in_well(drawing_rectangles(layout, inputs), well)
        overlap = inputs.rectangle(opposite_well, (gate.x1, gate.y1, gate.x2, gate.y2))
        bad = replace(layout, rectangles=layout.rectangles + (overlap,))
        with self.assertRaisesRegex(ValueError, rf'nfet_core .* overlaps opposite well {opposite_well}'):
            measured_devices(bad)
        self.assertEqual(measured_connections(bad, design), measured_connections(layout, design))

        edge = replace(overlap, x1=gate.x2, x2=gate.x2 + int(inputs.grid))
        touching = replace(layout, rectangles=layout.rectangles + (edge,))
        self.assertEqual(measured_devices(touching), measured_devices(layout))

    def test_measurement_requires_complete_well_coverage(self):
        layout = build(load('inv'))
        inputs = Inputs()
        well = inputs.tap_layers('ntap')['well']
        layers = drawing_rectangles(layout, inputs)
        gate, = channels_in_well(layers, well)
        # Keep the original well outside the channel, then cover the channel with two pieces.
        outside = tuple(piece for r in layout.rectangles
                        for piece in (subtract(r, gate) if r in layers[well] else (r,)))
        grid = int(inputs.grid)
        split_x = gate.x1 + grid
        left = inputs.rectangle(well, (gate.x1, gate.y1, split_x, gate.y2))
        right = inputs.rectangle(well, (split_x, gate.y1, gate.x2, gate.y2))
        covered = replace(layout, rectangles=outside + (left, right))
        self.assertEqual(measured_devices(covered), measured_devices(layout))

        shortened = replace(right, x1=split_x + grid)
        gap = replace(layout, rectangles=outside + (left, shortened))
        with self.assertRaisesRegex(ValueError, rf'pfet_core .* has incomplete coverage by required well {well}'):
            measured_devices(gap)

    def test_validation_precedes_geometry(self):
        for key,values in {'W':(87.5,20002.5,91),'L':(47.5,20002.5,51),'NF':(0,65,1.5),'M':(0,2)}.items():
            for value in values:
                d=deepcopy(load('ota5t')); d['devices'][-1]['parameters'][key]=value
                with patch('examples.analog.layout.build.mos') as constructor:
                    with self.assertRaises(ValueError): build(d)
                    constructor.assert_not_called()

    def test_multifinger_measurement(self):
        d=deepcopy(load('mirror'))
        for v in d['devices']: v['parameters']['NF']=3
        layout = build(d)
        self.assertEqual(measured_devices(layout), Counter({('nfet_core', 1000, 500, 3): 2}))
        inputs = Inputs()
        well = inputs.tap_layers('ptap')['well']
        opposite_well = inputs.tap_layers('ntap')['well']
        gates = channels_in_well(drawing_rectangles(layout, inputs), well)
        self.assertEqual(len(gates), 6)
        for gate in gates:
            overlap = inputs.rectangle(opposite_well, (gate.x1, gate.y1, gate.x2, gate.y2))
            bad = replace(layout, rectangles=layout.rectangles + (overlap,))
            with self.subTest(gate=gate), self.assertRaisesRegex(ValueError, 'overlaps opposite well'):
                measured_devices(bad)

    def test_frozen_controls(self):
        l=build(load('ota5t')); i=Inputs()
        bad=negative(l,'m1_spacing'); changed=[(a,b) for a,b in zip(l.rectangles,bad.rectangles) if a!=b]
        self.assertEqual(len(changed),1)
        a,b=changed[0]
        self.assertEqual((b.x1,b.y1,b.x2,b.y2),(a.x1,a.y1-i.grid,a.x2,a.y2-i.grid))
        self.assertEqual(len(negative(l,'tap_removed').rectangles),len(l.rectangles)-len(l.taps[0]))

    def assert_bus_text(self, layout, pin_names):
        inputs = Inputs()
        bus = inputs.layers['metal2']
        layer = bus['gds_layer']
        purposes = bus['purposes']
        groups = components(r for r in layout.rectangles
                            if (r.layer, r.datatype) == (layer, purposes['drawing']))
        self.assertTrue(groups)
        self.assertEqual(Counter(pin[2] for pin in layout.pins), Counter(pin_names))

        bus_labels = {}
        for purpose, entries in (('label', layout.labels), ('pin', layout.pins)):
            self.assertTrue(entries)
            for text_layer, datatype, net, x, y in entries:
                self.assertEqual((text_layer, datatype), (layer, purposes[purpose]))
                self.assertEqual((x % inputs.grid, y % inputs.grid), (0, 0))
                group = next((index for index, rectangles in enumerate(groups)
                              if any(r.x1 < x < r.x2 and r.y1 < y < r.y2 for r in rectangles)), None)
                self.assertIsNotNone(group, f'{purpose} {net} is outside the interior of metal2 drawing')
                if purpose == 'label':
                    bus_labels.setdefault(group, set()).add(net)
                else:
                    self.assertEqual(bus_labels.get(group, set()), {net},
                                     f'pin {net} is misplaced at ({x}, {y}) on metal2')

    def test_bus_text_purposes_and_strict_inside(self):
        for name in DESIGN_NAMES:
            with self.subTest(design=name):
                design = load(name)
                self.assert_bus_text(build(design), design['pins'])

    def test_bus_text_rejects_swapped_pin_anchors(self):
        design = load('inv')
        layout = build(design)
        anchors = {net: (x, y) for _, _, net, x, y in layout.pins}
        swapped = {'IN': anchors['OUT'], 'OUT': anchors['IN']}
        pins = tuple(pin[:3] + swapped.get(pin[2], pin[3:]) for pin in layout.pins)
        with self.assertRaisesRegex(AssertionError, r'pin (IN|OUT) is misplaced'):
            self.assert_bus_text(replace(layout, pins=pins), design['pins'])

    def test_bus_text_accepts_pin_shifted_along_its_bus(self):
        design = load('inv')
        layout = build(design)
        grid = int(Inputs().grid)
        pins = tuple((layer, datatype, net, x + grid, y) if net == 'IN' else (layer, datatype, net, x, y)
                     for layer, datatype, net, x, y in layout.pins)
        pin_anchor = next(pin[3:] for pin in pins if pin[2] == 'IN')
        label_anchor = next(label[3:] for label in layout.labels if label[2] == 'IN')
        self.assertNotEqual(pin_anchor, label_anchor)
        self.assert_bus_text(replace(layout, pins=pins), design['pins'])

    def test_bus_text_rejects_legacy_text_layer(self):
        i=Inputs(); bus=i.layers['metal2']; layout=build(load('inv'))
        legacy=i.layers['text']['gds_layer']
        self.assertNotEqual(legacy,bus['gds_layer'])
        for purpose,entries in (('label',layout.labels),('pin',layout.pins)):
            old=tuple((legacy,datatype,net,x,y) for _,datatype,net,x,y in entries)
            wrong=[entry for entry in old if entry[:2]!=(bus['gds_layer'],bus['purposes'][purpose])]
            self.assertEqual(len(wrong),len(entries))
            self.assertGreater(len(wrong),0)
