# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Core-voltage pad circuits, placed in two tapped MOS banks."""
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction

from generators.digital.stdcells.generate import topology
from generators.digital.stdcells.junction import decimal, strip
from generators.digital.stdcells.lef import box
from generators.pcells import nfet_core, pfet_core, tap, via_stack

from .catalog import LEGACY_CELLS
from .frame import CORE_METAL, DIODE_METAL, RAIL_METAL


LOGIC_PORTS = {
    name: {pin.name: pin.direction.value for pin in spec.terminals if pin.use == 'SIGNAL'}
    for name, spec in LEGACY_CELLS.items() if spec.plate == 'PAD'
}
OUTPUT_FINGERS = 32
FINGER_WIDTH_NM = 200


@dataclass(frozen=True)
class Mos:
    name: str
    kind: str
    drain: str
    gate: str
    source: str
    body: str
    width_nm: int
    length_nm: int
    fingers: int
    junction: tuple[str, ...]


def circuit(name, *, missing_finger=False):
    """Each row is (name, polarity, drain, gate, source, fingers)."""
    rows = []

    def gate(identity, template, fingers, **connections):
        _, devices = topology(template)

        def node(net):
            if net in ('VDD', 'VSS'):
                return net
            return connections.get(net, f'{identity}_{net}')

        rows.extend((identity+'_'+tag, polarity, node(drain), node(control), node(source), fingers)
                    for tag, polarity, drain, control, source in devices)

    if name in ('IO_IN', 'IO_BIDIR'):
        gate('RX', 'INV_X1', 1, A='PAD', Y='RXB')
        gate('CORE', 'INV_X1', 4, A='RXB', Y='Y')
    if name == 'IO_OUT':
        gate('PRE', 'INV_X1', 4, A='A', Y='DRIVE')
        pull_up = pull_down = 'DRIVE'
    elif name == 'IO_BIDIR':
        gate('EN', 'INV_X1', 1, A='OE', Y='OEB')
        gate('UP', 'NAND2_X1', 2, A='A', B='OE', Y='PULL_UP')
        gate('DOWN', 'NOR2_X1', 2, A='A', B='OEB', Y='PULL_DOWN')
        pull_up, pull_down = 'PULL_UP', 'PULL_DOWN'
    if name != 'IO_IN':
        rows.extend((('DRIVER_N', 'n', 'PAD', pull_down, 'VSS', OUTPUT_FINGERS - missing_finger),
                     ('DRIVER_P', 'p', 'PAD', pull_up, 'VDD', OUTPUT_FINGERS)))
    return tuple(rows)


def center(lo, hi, grid):
    return (lo + hi) // (2 * grid) * grid


def moved(rect, dx, dy):
    return (rect.x1+dx, rect.y1+dy, rect.x2+dx, rect.y2+dy)


def junctions(active, gate_x, length, dbu_nm):
    """Sum the shares of alternate source and drain diffusion regions."""
    values = [Fraction(0)] * 4
    for index, (_, a_s, a_d, p_s, p_d) in enumerate(
            strip(box(active), gate_x, length, tuple(range(len(gate_x))), dbu_nm)):
        shares = (a_d, a_s, p_d, p_s) if index % 2 else (a_s, a_d, p_s, p_d)
        for field, share in enumerate(shares):
            values[field] += Fraction(share)
    return tuple(map(decimal, values))


class Banks:
    """Disjoint metal2 risers cross shared horizontal metal3 tracks."""

    def __init__(self, frame, add, stack):
        self.frame = frame
        self.inputs = frame.inputs
        self.u = frame.dbu
        self.add = add
        self.stack = stack
        self.grid = int(self.inputs.grid)
        self.layers = {pair['gds_layer']: name for name, pair in self.inputs.layers.items()}
        self.risers = defaultdict(list)
        self.devices = []
        self.width = {layer: frame.rule_dbu('width', layer)
                      for layer in (CORE_METAL, DIODE_METAL, RAIL_METAL)}
        self.via_origins = {}
        for layer, top in ((DIODE_METAL, 2), (RAIL_METAL, 3)):
            via = via_stack(bottom=CORE_METAL, top=top, rows=1, columns=1,
                            root=self.inputs.root)
            self.via_origins[layer] = next(r for r in via if self.layers[r.layer] == DIODE_METAL)

    def centered_stack(self, layer, x, y):
        origin = self.via_origins[layer]
        return self.stack(layer, x-center(origin.x1, origin.x2, self.grid),
                          y-center(origin.y1, origin.y2, self.grid))

    def x_center(self, rect):
        return center(rect.x1, rect.x2, self.grid)

    def register(self, net, landing):
        self.risers[net].append(landing)

    def escape(self, net, layer, pad, x):
        """Extend a local landing horizontally to a metal2 riser."""
        y = center(pad.y1, pad.y2, self.grid)
        w = self.width[layer]
        bottom = y - w // (2 * self.grid) * self.grid
        if layer == CORE_METAL:
            lands = self.centered_stack(DIODE_METAL, x, y)
            left, right = lands[CORE_METAL].x1, lands[CORE_METAL].x2
            landing = lands[DIODE_METAL]
        else:
            left, right = x - w // 2, x + w // 2
            landing = self.add(layer, (left, bottom, right, bottom+w))
        self.add(layer, (min(left, pad.x1), bottom, max(right, pad.x2), bottom+w))
        self.register(net, landing)

    def bank(self, rows, polarity, start, stop):
        y = self.u(24_000)
        rail, tap_kind, make = (('VSS', 'ptap', nfet_core) if polarity == 'n'
                               else ('VDD', 'ntap', pfet_core))
        well = self.inputs.tap_layers(tap_kind)['well']
        tap_rectangles = tap(kind=tap_kind, W=200, L=200, root=self.inputs.root)
        well_boxes = []

        def place(rectangles, x):
            placed = {}
            for r in rectangles:
                layer = self.layers[r.layer]
                if layer == well:
                    well_boxes.append(moved(r, x, y))
                else:
                    placed.setdefault(layer, []).append(self.add(layer, moved(r, x, y)))
            return placed

        def supply_tap(x):
            metal, = place(tap_rectangles, x)[CORE_METAL]
            self.escape(rail, CORE_METAL, metal, self.x_center(metal))

        x = self.u(start)
        supply_tap(x)
        x += self.u(900)
        length = int(self.inputs.rule('POLY.1'))
        length_nm = int(length * self.inputs.dbu_nm)
        active_layer = self.inputs.layers['active']['gds_layer']
        poly_layer = self.inputs.layers['poly']['gds_layer']
        for name, _, drain, gate, source, fingers in rows:
            geo = make(W=FINGER_WIDTH_NM, L=length_nm, NF=fingers, M=1,
                       dummies='on' if fingers > 1 else 'off', root=self.inputs.root)
            active = next(r for r in geo.rectangles if r.layer == active_layer)
            gates = sorted(r.x1 for r in geo.rectangles if r.layer == poly_layer
                           and r.y1 < active.y1 < r.y2 and active.x1 <= r.x1 < active.x2)
            if len(gates) != fingers:
                raise ValueError('MOS channel count disagrees with the layout')
            self.devices.append(Mos(name, make.__name__, drain, gate, source, rail,
                                    FINGER_WIDTH_NM, length_nm, fingers,
                                    junctions(active, gates, length, self.inputs.dbu_nm)))
            placed = place(geo.rectangles, x)

            def terminal(key):
                local, = geo.terminals[key]
                return self.inputs.rectangle(CORE_METAL, moved(local, x, y))

            # The source exits left. The gate riser stays left of the first
            # drain cut. For a finger bank the PCell already buses D on metal2.
            self.escape(source, CORE_METAL, terminal('S'), x-self.u(300))
            self.escape(gate, CORE_METAL, terminal('G'), x)
            if fingers > 1:
                metal2 = placed[DIODE_METAL]
                drain_pad = max(metal2, key=lambda r: (r.x2-r.x1, -r.y1))
                drain_x = max(r.x2 for r in metal2) + self.u(300)
                self.escape(drain, DIODE_METAL, drain_pad, drain_x)
            else:
                drain_pad = terminal('D')
                drain_x = drain_pad.x2 + self.u(300)
                self.escape(drain, CORE_METAL, drain_pad, drain_x)
            x = max(drain_x, max(r.x2+x for r in geo.rectangles)) + self.u(700)

        supply_tap(x)
        if x + self.u(300) > self.u(stop):
            raise ValueError('Logic MOS bank extends past its frame allocation')
        self.add(well, (min(r[0] for r in well_boxes), min(r[1] for r in well_boxes),
                        max(r[2] for r in well_boxes), max(r[3] for r in well_boxes)))

    def route(self, pin_names):
        labels = []
        w2, w3 = self.width[DIODE_METAL], self.width[RAIL_METAL]
        metal3 = self.inputs.layers[RAIL_METAL]
        # Tracks fit between the inner rail and the pad's diode strap.
        first = self.frame.rail_width + int(self.inputs.rule('METAL3.9')) + self.u(250)
        for index, (net, landings) in enumerate(sorted(self.risers.items())):
            y = first + self.u(950*index)
            if y >= self.frame.stack_y - self.u(1_000):
                raise ValueError('Logic tracks overlap the clamp wiring')
            upper = []
            for landing in landings:
                x = self.x_center(landing)
                feed = self.centered_stack(RAIL_METAL, x, y)
                left = x - w2 // 2
                self.add(DIODE_METAL, (left, min(landing.y1, feed[DIODE_METAL].y1),
                                      left+w2, max(landing.y2, feed[DIODE_METAL].y2)))
                upper.append(feed[RAIL_METAL])
            low = y - w3 // 2
            self.add(RAIL_METAL, (min(r.x1 for r in upper), low, max(r.x2 for r in upper), low+w3))
            if net not in pin_names:
                labels.append((metal3['gds_layer'], metal3['purposes']['label'], net,
                               self.x_center(upper[0]), y))
        return labels


def place_logic(name, frame, add, stack, core_pin, pad_landings, *, fault=None):
    banks = Banks(frame, add, stack)
    if fault not in (None, 'missing_output_finger', 'enable_cut'):
        raise ValueError('Unknown logic layout fault')
    rows = circuit(name, missing_finger=fault == 'missing_output_finger')
    for polarity, start, stop in (('n', 1_000, 23_000), ('p', 37_500, 59_500)):
        banks.bank([r for r in rows if r[1] == polarity], polarity, start, stop)

    for net in ('VSS', 'VDD'):
        at = banks.centered_stack(DIODE_METAL, frame.core_x[net], frame.dbu(1_500))
        banks.register(net, at[DIODE_METAL])
    banks.register('PAD', pad_landings[DIODE_METAL])
    for net, x in (('A', 27_000), ('OE', 30_000), ('Y', 33_000)):
        if net not in LOGIC_PORTS[name]:
            continue
        at = banks.centered_stack(DIODE_METAL, frame.dbu(x), frame.dbu(700))
        r = at[CORE_METAL]
        add(CORE_METAL, (r.x1, 0, r.x2, max(r.y2, frame.pin_depth)))
        core_pin(net, r)
        if not (net == 'OE' and fault == 'enable_cut'):
            banks.register(net, at[DIODE_METAL])
    return tuple(banks.devices), banks.route(set(LOGIC_PORTS[name]) | {'VSS', 'VDD'})
