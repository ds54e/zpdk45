# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate and verify opt-in utility cells and check a flat DFT scan chain."""
import sys

sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from collections import defaultdict
from dataclasses import dataclass, replace
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter
import json
import math
import re
import subprocess

from checks.common import single_thread_env
from generators.digital.platform.choices import STRAP_OFFSET_ROWS, STRAP_PITCH_ROWS, STRAP_SPACING_ROWS, STRAP_WIDTHS
from generators.digital.stdcells import architecture, gds, junction, lef, rail
from generators.digital.stdcells import generate as stdcells
from generators.klayout.manifest import check_version, executable, validate_manifest
from generators.pcells import dio_np
from generators.pcells.tapvia import Inputs, Rectangle, ROOT, tap
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs

PORTS = {
    'ANTENNA_X1': ('A', 'VDD', 'VSS'),
    'DECAP_X4': ('VDD', 'VSS'),
    'DECAP_X8': ('VDD', 'VSS'),
    'DLY1_X1': ('A', 'Y', 'VDD', 'VSS'),
    'ICG_X1': ('CK', 'E', 'TE', 'GCK', 'VDD', 'VSS'),
    'ICG_X2': ('CK', 'E', 'TE', 'GCK', 'VDD', 'VSS'),
}
CELL_NAMES = tuple(PORTS)
ICGS = ('ICG_X1', 'ICG_X2')
DECAPS = ('DECAP_X4', 'DECAP_X8')
SUPPLIES = ('VDD', 'VSS')
RAIL_PROFILES = rail.RAIL_PROFILES
NEGATIVE_CONTROLS = ('ungated_and_icg', 'shorted_decap', 'broken_scan_chain', 'missing_icg_te')
NGSPICE_VERSION = '44.2'
TIMEOUT = 120
# Project values for the antenna junction in its contacted guard ring, in nm.
DIODE_W, DIODE_L = 5500, 115


@dataclass(frozen=True)
class UtilityCell:
    name: str
    rail_profile: str
    width: int
    height: int
    rectangles: tuple[Rectangle, ...]
    labels: tuple
    pins: tuple[Rectangle, ...]
    cdl: str

    @property
    def ports(self):
        return PORTS[self.name]


@dataclass(frozen=True)
class Mos:
    polarity: str
    drain: str
    gate: str
    source: str
    width_nm: int
    length_nm: int


def _logic(name, length, fault=None):
    """CMOS transistor topology. Dimensions other than minimum L are project values."""
    devices = []
    drive = 4 if name == 'ICG_X2' else 2

    def add(polarity, d, g, s, *, copies=1, long=False):
        width = 150 if polarity == 'n' else 210
        devices.extend([Mos(polarity, d, g, s, width, 250 if long else length)] * copies)

    def inv(a, y, **size):
        add('n', y, a, 'VSS', **size)
        add('p', y, a, 'VDD', **size)

    def tg(a, y, gn, gp):
        add('n', y, gn, a)
        add('p', y, gp, a)

    def nand(a, b, y):
        add('n', 'nand_mid', a, 'VSS')
        add('n', y, b, 'nand_mid')
        add('p', y, a, 'VDD')
        add('p', y, b, 'VDD')

    if name == 'DLY1_X1':
        # The four long-channel inverters produce a non-inverting delay.
        for a, y in zip(('A', 'd1', 'd2', 'd3'), ('d1', 'd2', 'd3', 'Y'), strict=True):
            inv(a, y, long=True)
    elif fault == 'ungated_and_icg':
        nand('CK', 'E', 'gck_b')
        inv('gck_b', 'GCK', copies=drive)
    else:
        add('n', 'enable_b', 'E', 'VSS')
        add('n', 'enable_b', 'TE', 'VSS')
        add('p', 'nor_mid', 'E', 'VDD')
        add('p', 'enable_b', 'TE', 'nor_mid')
        inv('enable_b', 'enable')
        inv('CK', 'ck_b')
        # Input switch on when CK=0 and the feedback switch on when CK=1.
        tg('enable', 'hold', 'ck_b', 'CK')
        inv('hold', 'hold_b')
        inv('hold_b', 'latched')
        tg('latched', 'hold', 'CK', 'ck_b')
        nand('CK', 'latched', 'gck_b')
        # Parallel unit fingers double the final pull-up and pull-down widths.
        inv('gck_b', 'GCK', copies=drive)
    return devices


class _Layout:
    """Flat layout assembly in database units, with the shipped row and rails."""

    def __init__(self, profile):
        self.i = Inputs()
        arch = architecture.load()
        self.site = self.units(arch['site_pitch_nm'])
        self.height = self.units(arch['row_height_nm'])
        self.rail = rail.profile_rail_width(profile)
        filler = stdcells.build('FILL_X1', rail_profile=profile)
        self.wells = {
            layer: next(rect for rect in filler.rectangles if rect.layer == self.i.layers[layer]['gds_layer'])
            for layer in ('pwell', 'nwell')
        }
        self.drawings, self.labels, self.pins = [], [], []
        self.r = self.i.rule
        self.cut = self.r('CONTACT.1')
        self.border = self.i.tap_border()
        self.m1 = self.r('METAL1.1')
        self.m1_contact = self.r('METAL1.3')
        self.poly_enc = self.r('CONTACT.5')
        self.tap_side = self.cut + 2 * self.border
        self.tap_y = self.r('ACTIVE.3') + self.r('CONTACT.5') * 2
        # The tap and the field-poly endcap must both clear the active below.
        self.active_y = self.tap_y + self.tap_side + max(self.r('ACTIVE.2'),
                                                       self.r('POLY.3') + self.r('POLY.5'))
        self.terminals = defaultdict(list)

    def units(self, nm):
        dbu = Fraction(str(nm)) / self.i.dbu_nm
        if dbu % self.i.grid:
            raise ValueError(f'Off-grid dimension: {nm} nm')
        return int(dbu)

    def nm(self, dbu):
        return junction.decimal(dbu * self.i.dbu_nm)

    def add(self, layer, box):
        self.drawings.append(self.i.rectangle(layer, box))

    def orient(self, box, upper):
        x1, y1, x2, y2 = box
        return (x1, self.height - y2, x2, self.height - y1) if upper else box

    def label(self, layer, net, box, pin=False):
        entry = self.i.layers[layer]
        x, y = box[0] + self.i.grid, box[1] + self.i.grid
        self.labels.append((entry['gds_layer'], entry['purposes']['label'], net, int(x), int(y)))
        if pin:
            self.pins.append(replace(self.i.rectangle(layer, box), datatype=entry['purposes']['pin']))

    def frame(self, width):
        for well in self.wells.values():
            self.drawings.append(replace(well, x2=int(width)))
        for upper, supply in enumerate(reversed(SUPPLIES)):
            box = self.orient((0, 0, width, self.rail), upper)
            self.add('metal1', box)
            self.label('metal1', supply, box, pin=True)

    def well_depth(self, upper):
        well = self.wells['nwell' if upper else 'pwell']
        return well.y2 - well.y1

    def tap(self, x, upper, *, y=None):
        if y is None:
            y = self.tap_y
        kind = 'ntap' if upper else 'ptap'
        well_layer = self.i.layers[self.i.tap_layers(kind)['well']]['gds_layer']
        m1_layer = self.i.layers['metal1']['gds_layer']
        dim = self.tap_side * self.i.dbu_nm
        for rect in tap(kind=kind, W=dim, L=dim):
            if rect.layer == well_layer:
                if rect.y2 + y > self.well_depth(upper):
                    layer = 'nwell' if upper else 'pwell'
                    self.add(layer, self.orient((rect.x1 + x, 0, rect.x2 + x, rect.y2 + y), upper))
            else:
                box = self.orient((rect.x1 + x, rect.y1 + y, rect.x2 + x, rect.y2 + y), upper)
                self.drawings.append(replace(rect, x1=int(box[0]), y1=int(box[1]), x2=int(box[2]), y2=int(box[3])))
            if rect.layer == m1_layer:
                self.stem(x + self.border, rect.y2 + y, upper)

    def stem(self, x, high, upper):
        self.add('metal1', self.orient((x, 0, x + self.m1, high), upper))

    def via(self, level, x, y, low, high):
        cut = self.r(f'VIA{level}.1')
        enc = self.r('METAL2.3' if level == 1 else 'METAL2.4')
        wire = self.r('METAL2.1')
        self.add(f'via{level}', (x, y, x + cut, y + cut))
        self.add('metal2', (x, min(low, y - enc), x + wire, max(high, y + cut + enc)))

    def jog(self, start, end):
        x1, y1 = start
        x2, y2 = end
        wire = self.r('METAL2.1')
        y = (y1 + y2) // (2 * self.i.grid) * self.i.grid
        for x, terminal_y in (start, end):
            self.via(1, x, terminal_y, y, y + wire)
        self.add('metal2', (min(x1, x2), y, max(x1, x2) + wire, y + wire))

    def route(self, ports):
        """Interval-pack horizontal M3 buses, with one M2 column per contact."""
        m3 = self.r('METAL3.1')
        enc = self.r('METAL3.4')
        spacing = self.r('METAL3.2')
        step = m3 + spacing
        # Project both PDN stripes into each row phase and its reflection.
        stripe_width = STRAP_WIDTHS * m3
        first = self.height * Fraction(str(STRAP_OFFSET_ROWS[0]))
        second = first + stripe_width + STRAP_SPACING_ROWS * self.height
        centers = [center for row_y in range(0, STRAP_PITCH_ROWS * self.height, self.height)
                   for stripe in (first, second)
                   for center in (stripe - row_y, self.height - (stripe - row_y))]
        clearance = stripe_width / 2 + spacing
        tracks = {y: [] for y in range(int(step), int(self.height - step) + 1, int(step))
                  if all(y + m3 <= center - clearance or y >= center + clearance for center in centers)}
        for net, terminals in self.terminals.items():
            left = min(x for x, _ in terminals) - enc
            right = max(x for x, _ in terminals) + self.r('VIA2.1') + enc
            for y, occupied in tracks.items():
                if all(right + spacing <= a or b + spacing <= left for a, b in occupied):
                    occupied.append((left, right))
                    break
            else:
                raise ValueError(f'No routing track for {net}')
            bus = left, y, right, y + m3
            self.add('metal3', bus)
            self.label('metal3', net, bus, pin=net in ports)
            for x, contact_y in terminals:
                low = min(contact_y, y)
                high = max(contact_y + self.r('VIA1.1'), y + self.r('VIA2.1'))
                self.via(1, x, contact_y, low, high)
                self.via(2, x, y, low, high)

    def strip(self, box, gates, length, cut_x, gate_cut, upper, *, rail_diffusions, implant_span=None,
              gate_bus_y=None):
        """Draw one planar active strip with contacted diffusions and a poly gate bus."""
        x1, y1, x2, y2 = box
        for layer in ('active', 'vtg'):
            self.add(layer, self.orient(box, upper))
        margin = self.r('IMPLANT.1')
        edge = max(0, self.r('IMPLANT.2') - self.r('CONTACT.4'))
        left, right = implant_span if implant_span is not None else (x1 - edge, x2 + edge)
        implant = left, y1 - margin, right, y2 + margin
        self.add('pimplant' if upper else 'nimplant', self.orient(implant, upper))
        cx, cy = gate_cut
        pe, cut = self.poly_enc, self.cut
        left, right = min(cx - pe, gates[0]), max(cx + cut + pe, gates[-1] + length)
        if gate_bus_y is None:
            head = left, cy - pe, right, cy + cut + pe
        else:
            head = left, gate_bus_y, right, gate_bus_y + self.r('POLY.1')
            self.add('poly', self.orient((cx - pe, cy - pe, cx + cut + pe, cy + cut + pe), upper))
        self.add('poly', self.orient(head, upper))
        for gx in gates:
            self.add('poly', self.orient((gx, y1 - self.r('POLY.3'), gx + length, head[3]), upper))
        contacts = []
        y = y1 + self.border
        for x, on_rail in zip(cut_x, rail_diffusions, strict=True):
            if on_rail:
                self.stem(x, y + cut + self.m1_contact, upper)
            contacts.append(self.contact(x, y, upper, not on_rail))
        return contacts, self.contact(cx, cy, upper, True)

    def contact(self, x, y, upper, pad):
        box = self.orient((x, y, x + self.cut, y + self.cut), upper)
        self.add('contact', box)
        if pad:
            enc = max(self.m1_contact, self.r('METAL1.4'))
            self.add('metal1', (box[0] - enc, box[1], box[2] + enc, box[3]))
        return box[:2]

    def gate_y(self, active_top):
        return active_top + max(self.r('IMPLANT.1') + self.r('IMPLANT.2'),
                                self.r('POLY.3') + self.poly_enc, self.r('CONTACT.7'))

    def mos_line(self, polarity, box, gates, length, diffusion, gate):
        width = box[3] - box[1]
        fingers = len(gates)
        bulk = 'VSS' if polarity == 'n' else 'VDD'
        device = 'nfet_core' if polarity == 'n' else 'pfet_core'
        contract, _ = self.i.parameters(
            device, dict(W=width * self.i.dbu_nm, L=length * self.i.dbu_nm, NF=fingers, M=1))
        strips = junction.strip(box, gates, length, range(fingers), self.i.dbu_nm)
        totals = (junction.decimal(sum(map(Fraction, values))) for values in zip(*(row[1:] for row in strips)))
        terms = ' '.join(key + '=' + value for key, value in zip(('AS', 'AD', 'PS', 'PD'), totals, strict=True))
        source, drain = diffusion
        return (f'M{{}} {drain} {gate} {source} {bulk} {contract["spice_model"]}'
                f' W={self.nm(width * fingers)}n L={self.nm(length)}n {terms} NF={fingers} M=1')

    def logic(self, name, fault):
        """One well-tied MOS island per transistor keeps routing pitch independent of L."""
        min_length = self.r('POLY.1')
        devices = _logic(name, int(min_length * self.i.dbu_nm), fault)
        # Each pin has its own vertical escape, including both sides of pass gates.
        pitch = max(self.r('METAL2.1') + self.r('METAL2.2'),
                    self.r('VIA1.1') + self.r('VIA1.2'), self.r('VIA2.1') + self.r('VIA2.2'),
                    self.cut + 2 * self.m1_contact + self.r('METAL1.2'))
        gap = max(self.r('ACTIVE.2'), self.r('POLY.6'), pitch)
        if name == 'ICG_X2':
            # The facing columns also have the contact width and both active
            # enclosures between them. Keep one full Metal1 spacing between pads.
            enclosure = max(self.m1_contact, self.r('METAL1.4'))
            gap = max(self.r('ACTIVE.2'), self.r('POLY.6'),
                      pitch - self.cut - 2 * self.border, self.r('METAL1.2') + 2 * enclosure)
        x = 2 * self.site
        active_margin = self.r('ACTIVE.3')
        p_active = []
        lines = []
        for dev in devices:
            w, length = self.units(dev.width_nm), self.units(dev.length_nm)
            upper = dev.polarity == 'p'
            left = x + self.border
            gx = left + pitch
            right = gx + max(pitch, length + self.r('CONTACT.6'))
            box = x, self.active_y, right + self.cut + self.border, self.active_y + w
            if upper:
                p_active.append(box)
            supplies = [net == ('VDD' if upper else 'VSS') for net in (dev.source, dev.drain)]
            diffusions, gate = self.strip(box, (gx,), length, (left, right),
                                          (gx, self.gate_y(box[3])), upper, rail_diffusions=supplies)
            for net, terminal, tied in zip((dev.source, dev.drain, dev.gate), (*diffusions, gate), (*supplies, False)):
                if not tied:
                    self.terminals[net].append(terminal)
            lines.append(self.mos_line(dev.polarity, box, (gx,), length, (dev.source, dev.drain), dev.gate))
            x = box[2] + gap
        size = -(-x // self.site) * self.site
        self.frame(size)
        # A continuous extension encloses the pMOS band without narrow gaps
        # between islands or changes to the common n-well edge at the seams.
        self.add('nwell', self.orient((p_active[0][0] - active_margin, 0, p_active[-1][2] + active_margin,
                                       max(box[3] for box in p_active) + active_margin), True))
        for x in (active_margin, size - active_margin - self.tap_side):
            self.tap(x, False)
            self.tap(x, True)
        self.route(PORTS[name])
        return size, lines

    def decap(self, name):
        sites = int(name[-1])
        size = sites * self.site
        # One pitch is reserved for the contacted ends. Tap contacts sit
        # outside the strips along y and cost no extra placement sites.
        fingers = sites - 1
        length = self.r('POLY.1')
        active_enc = self.r('CONTACT.4')
        offset = (self.site - length - self.cut) // (2 * self.i.grid) * self.i.grid
        span = length + (fingers - 1) * self.site + 2 * (offset + self.cut + active_enc)
        x = (size - span) // (2 * self.i.grid) * self.i.grid
        first = x + offset + self.cut + active_enc
        gates = tuple(first + j * self.site for j in range(fingers))
        diffusion_cuts = (x + active_enc, *(gx + length + offset for gx in gates))
        # Fit the lower strip between the rail-side tap and the p-well edge.
        enclosure = self.r('ACTIVE.3')
        ptap_y = enclosure
        n_y = ptap_y + (self.active_y - self.tap_y)
        n_width = self.well_depth(False) - enclosure - n_y
        # Place the upper strip closer to VDD to leave room for the n-well tap.
        active_y = (n_y, self.units(100))
        widths = (n_width, self.units(200))
        self.frame(size)
        lines = []
        for upper, supply in enumerate(reversed(SUPPLIES)):
            other = SUPPLIES[upper]
            y = active_y[upper]
            box = x, y, x + span, y + widths[upper]
            gate_bus_y = None
            if upper:
                # The narrow poly bus clears the tap. The gate contact has its
                # own landing, clear in x from the tap's VDD diffusion stem.
                gate_bus_y = box[3] + self.r('POLY.5')
                tap_y = gate_bus_y + self.r('POLY.1') + self.r('POLY.5')
                self.tap(diffusion_cuts[1] - self.border, upper, y=tap_y)
            else:
                self.tap(x, upper, y=ptap_y)
            gx = gates[-1] + length - self.cut if upper else first
            _, gate = self.strip(box, gates, length, diffusion_cuts, (gx, self.gate_y(box[3])), upper,
                                 rail_diffusions=(True,) * (fingers + 1), implant_span=(0, size), gate_bus_y=gate_bus_y)
            if upper:
                self.add('pimplant', self.orient((0, 0, size, y), upper))
            # Cross the two M1 supply networks on separate M2 jogs. The
            # rail-side vias land on diffusion stems away from the row seam.
            opposite_x = diffusion_cuts[-1 if upper else 0]
            contact_y = active_y[not upper] + self.border
            opposite_y = contact_y if upper else self.height - contact_y - self.cut
            self.jog(gate, (opposite_x, opposite_y))
            lines.append(self.mos_line('p' if upper else 'n', box, gates, length, (supply, supply), other))
        return size, lines

    def antenna(self):
        geometry = dio_np(W=DIODE_W, L=DIODE_L)
        well_layer = self.i.layers['pwell']['gds_layer']
        well = next(rect for rect in geometry.rectangles if rect.layer == well_layer)
        dx, dy = self.site - well.x1, -well.y1
        size = -(-(well.x2 + dx + self.site) // self.site) * self.site
        self.frame(size)
        bottom, _, left, right = geometry.terminals['A']
        cut_layer = self.i.layers['contact']['gds_layer']
        for rect in geometry.rectangles:
            if rect != bottom:
                self.drawings.append(replace(rect, x1=int(rect.x1 + dx), x2=int(rect.x2 + dx),
                                             y1=int(rect.y1 + dy), y2=int(rect.y2 + dy)))
            if rect.layer == cut_layer and bottom.y1 <= rect.y1 < rect.y2 <= bottom.y2:
                # Tie the bottom contact locally. A wide strip against the
                # rail would widen the conductor across two mirrored rows.
                enc = self.m1_contact
                self.add('metal1', (rect.x1 + dx - enc, 0, rect.x2 + dx + enc, rect.y2 + dy))
        for pad in (left, right):
            self.stem(pad.x1 + dx, pad.y1 + dy + self.m1, False)
        (cathode,) = geometry.terminals['K']
        self.label('metal1', 'A', (cathode.x1 + dx, cathode.y1 + dy, cathode.x2 + dx, cathode.y2 + dy), pin=True)
        self.tap(self.site, True)
        return size, [f'XJ VSS A dio_np W={DIODE_W} L={DIODE_L}']


def _build(name, profile, fault=None):
    if name not in PORTS:
        raise ValueError(f'Unknown utility cell: {name!r}')
    layout = _Layout(profile)
    if name == 'ANTENNA_X1':
        width, lines = layout.antenna()
    elif name in DECAPS:
        width, lines = layout.decap(name)
    else:
        width, lines = layout.logic(name, fault)
    lines = [line.replace('M{}', f'M{idx}', 1) for idx, line in enumerate(lines, 1)]
    if fault == 'shorted_decap':
        for index, line in enumerate(lines):
            name_, d, _, s, tail = line.split(maxsplit=4)
            lines[index] = f'{name_} {d} {s} {s} {tail}'
    cdl = '\n'.join([f'.subckt {name} ' + ' '.join(PORTS[name]), *lines, f'.ends {name}', ''])
    return UtilityCell(name, profile, int(width), int(layout.height), tuple(layout.drawings), tuple(layout.labels),
                  tuple(layout.pins), cdl)


def build_utility_cell(name, *, rail_profile=rail.DEFAULT_RAIL_PROFILE):
    """Return grid-aligned GDS rectangles/labels and corresponding flat CDL."""
    return _build(name, rail_profile)


def utility_cell_lef(cell):
    """Expose the GDS pin markers and obstruct the remaining drawn metal."""
    inputs = Inputs()
    arch = architecture.load()
    scale = inputs.dbu_nm / 1000
    site = lef.SITE if cell.rail_profile == rail.DEFAULT_RAIL_PROFILE else cell.rail_profile

    def rect(bounds):
        return '      RECT ' + ' '.join(junction.decimal(v * scale) for v in bounds) + ' ;'

    pins, obstacles = {}, {}
    for layer in ('metal1', 'metal2', 'metal3'):
        entry = inputs.layers[layer]
        number, purposes = entry['gds_layer'], entry['purposes']
        metal = [lef.box(r) for r in cell.rectangles if (r.layer, r.datatype) == (number, purposes['drawing'])]
        labels = [(name, x, y) for l, datatype, name, x, y in cell.labels
                  if (l, datatype) == (number, purposes['label'])]
        access = []
        for pin in cell.pins:
            if (pin.layer, pin.datatype) != (number, purposes['pin']):
                continue
            bounds = lef.box(pin)
            names = [name for name, x, y in labels if pin.x1 < x < pin.x2 and pin.y1 < y < pin.y2]
            if len(names) != 1 or names[0] in pins or lef.difference([bounds], metal):
                raise ValueError(f'{cell.name}: invalid LEF pin geometry on {layer}')
            pins[names[0]] = layer, bounds
            access.append(bounds)
        obstacles[layer] = sorted(set(lef.difference(metal, access)))
    if pins.keys() != set(cell.ports):
        raise ValueError(f'{cell.name}: missing or unexpected LEF pins')

    kind = ' ANTENNACELL' if cell.name == 'ANTENNA_X1' else ''
    lines = ['# Project-generated predictive utility cell abstract.', 'VERSION 5.8 ;',
             'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
             'UNITS', f'  DATABASE MICRONS {int(1 / scale)} ;', 'END UNITS',
             f'SITE {site}', '  CLASS CORE ;', '  SYMMETRY X Y ;',
             f'  SIZE {junction.decimal(Fraction(str(arch["site_pitch_nm"])) / 1000)} BY '
             f'{junction.decimal(cell.height * scale)} ;', f'END {site}',
             f'MACRO {cell.name}', f'  CLASS CORE{kind} ;', '  ORIGIN 0 0 ;',
             f'  SIZE {junction.decimal(cell.width * scale)} BY {junction.decimal(cell.height * scale)} ;',
             '  SYMMETRY X Y ;', f'  SITE {site} ;']
    for name in cell.ports:
        layer, bounds = pins[name]
        use = {'VDD': 'POWER', 'VSS': 'GROUND'}.get(name, 'SIGNAL')
        direction = 'INOUT' if name in SUPPLIES else 'OUTPUT' if name in ('Y', 'GCK') else 'INPUT'
        lines += [f'  PIN {name}', f'    DIRECTION {direction} ;', f'    USE {use} ;']
        if name in SUPPLIES:
            lines.append('    SHAPE ABUTMENT ;')
        lines += ['    PORT', f'      LAYER {layer} ;', rect(bounds), '    END', f'  END {name}']
    if any(obstacles.values()):
        lines.append('  OBS')
        for layer, rectangles in obstacles.items():
            if rectangles:
                lines.extend([f'    LAYER {layer} ;', *map(rect, rectangles)])
        lines.append('  END')
    return '\n'.join([*lines, f'END {cell.name}', 'END LIBRARY', ''])


def write_utility_cell(cell, directory):
    """Write deterministic GDS, CDL and LEF views to a caller-owned directory."""
    layout = Path(directory) / (cell.name + '.gds')
    netlist = layout.with_suffix('.cdl')
    abstract = utility_cell_lef(cell)
    gds.write_gds(cell, layout)
    netlist.write_text(cell.cdl, encoding='ascii')
    layout.with_suffix('.lef').write_text(abstract, encoding='ascii')
    return layout, netlist


class VerificationError(ValueError):
    """A completed check measured a result outside its acceptance threshold."""

    def __init__(self, message, measurements):
        super().__init__(message)
        self.measurements = measurements


class _PhysicalChecks:
    def __init__(self, work):
        self.application = executable('klayout')
        manifest = validate_manifest()['tools']
        result = drc.invoke([self.application, '-b', '-v'], TIMEOUT)
        match = re.fullmatch(r'KLayout\s+(\d+\.\d+\.\d+)\s*', result.stdout)
        if not match:
            raise ValueError('Unrecognized KLayout application version')
        self.version = match[1]
        check_version(self.version, manifest['klayout']['application']['version'])
        self.deck, self.tech = drc.deck(work)
        self.lvs_script, self.prepare, self.verify = lvs.lvs_batch_setup(work, manifest, kit=None, timeout=TIMEOUT)

    def drc(self, layout, work):
        path = work / 'drc.lyrdb'
        drc.invoke_deck(self.application, self.deck, ['-rd', f'input={layout}', '-rd', f'report={path}'], TIMEOUT)
        drc.report_complete(path, self.deck, self.tech)
        counts, warnings = drc.report_counts(path, self.tech)
        errors = {name: count for name, count in sorted(counts.items()) if name not in warnings}
        return dict(report_complete=True, non_density_errors=sum(errors.values()), violations=errors,
                    density_warnings=sum(counts[name] for name in warnings))

    def lvs(self, layout, netlist, work, name):
        report = work / 'lvs.lvsdb'
        native = self.prepare(dict(netlist=netlist, cell=name), work)
        args = ['-rd', f'input={layout}', '-rd', f'reference_native={native}', '-rd', f'report={report}']
        result = drc.invoke_deck(self.application, self.lvs_script, args, TIMEOUT)
        code, status = self.verify(report, False, result.stdout, result.stderr)
        message = lvs.lvs_message(status)
        (work / 'lvs.log').write_text(message + '\n' + result.stdout, encoding='utf-8')
        return dict(match=code == 0, message=message)


def verify_utility_physical(directory):
    """Check all twelve emitted views, plus the same-rail gate CDL control."""
    work = Path(directory).resolve()
    work.mkdir(parents=True)
    native = _PhysicalChecks(work)
    cases = {}
    for profile in RAIL_PROFILES:
        cases[profile] = {}
        for name in CELL_NAMES:
            case = work / profile / name
            cell = build_utility_cell(name, rail_profile=profile)
            layout, netlist = write_utility_cell(cell, case)
            result = dict(drc=native.drc(layout, case), lvs=native.lvs(layout, netlist, case, name))
            if result['drc']['non_density_errors'] or not result['lvs']['match']:
                raise VerificationError(f'{profile}/{name}: physical checks failed', result)
            cases[profile][name] = result

    case = work / 'shorted_decap'
    case.mkdir()
    name = 'DECAP_X4'
    profile = rail.DEFAULT_RAIL_PROFILE
    layout = work / profile / name / (name + '.gds')
    netlist = case / (name + '.cdl')
    netlist.write_text(_build(name, profile, 'shorted_decap').cdl, encoding='ascii')
    shorted = native.lvs(layout, netlist, case, name)
    if shorted['match']:
        raise VerificationError('Shorted decap CDL was accepted by LVS', shorted)
    return dict(klayout=native.version, profiles=cases, shorted_decap=shorted)


def _spice_version(binary):
    result = subprocess.run([binary, '--version'], env=single_thread_env(), check=True,
                            text=True, capture_output=True, timeout=TIMEOUT)
    versions = re.findall(r'\bngspice-([\d.]+)\s*:', result.stdout)
    if versions != [NGSPICE_VERSION]:
        raise ValueError(f'Expected pinned ngspice {NGSPICE_VERSION}')
    return versions[0]


class _Spice:
    def __init__(self, work):
        self.work = work
        self.binary = executable('ngspice')
        self.version = _spice_version(self.binary)

    def simulate(self, name, circuit, control):
        work = self.work / name
        work.mkdir(parents=True)
        model = ROOT / 'models/lib/zpdk45.lib'
        deck = f"""Utility cell verification
.lib "{model}" tt
.temp 27
Vdd vdd 0 1
{circuit}
.control
set wr_vecnames
set wr_singlescale
set numdgt=16
{control}
quit
.endc
.end
"""
        (work / 'bench.cir').write_text(deck, encoding='ascii')
        result = subprocess.run([self.binary, '-n', '-b', 'bench.cir'], cwd=work, env=single_thread_env(),
                                text=True, capture_output=True, timeout=TIMEOUT)
        log = result.stdout + result.stderr
        (work / 'ngspice.log').write_text(log, encoding='utf-8')
        if result.returncode or re.search(r'\b(error|fatal|aborted|failed)\b', log, re.I):
            raise ValueError(f'{name}: ngspice failed. See ngspice.log in the bench directory.')
        return work


def _read_vectors(path, *vectors, scale=None):
    """Read ngspice wrdata rows, rejecting empty, partial or nonfinite data."""
    with path.open(encoding='ascii') as file:
        header = file.readline().lower().split()
        if not header or header[1:] != list(vectors) or (scale and header[0] != scale):
            raise ValueError(f'{path.name}: unexpected ngspice vectors')
        rows = [tuple(map(float, line.split())) for line in file]
    if not rows or any(len(row) != len(header) or not all(map(math.isfinite, row)) for row in rows):
        raise ValueError(f'{path.name}: invalid ngspice data')
    if any(left[0] >= right[0] for left, right in zip(rows, rows[1:])):
        raise ValueError(f'{path.name}: nonincreasing ngspice scale')
    return rows


def _transient(spice, name, circuit, stop_ns, *nodes):
    data = spice.simulate(name, circuit, f'tran 2p {stop_ns}n 0 2p\nwrdata trace.dat ' + ' '.join(nodes))
    rows = _read_vectors(data / 'trace.dat', *nodes, scale='time')
    if rows[0][0] != 0 or not math.isclose(rows[-1][0], stop_ns * 1e-9, abs_tol=1e-15, rel_tol=0):
        raise ValueError(f'{name}: incomplete transient')
    trace = list(zip(*rows))
    return trace[0], dict(zip(nodes, trace[1:], strict=True))


def _crossings(time, signal, threshold, rising):
    points = zip(time, signal)
    last_t, last_v = next(points)
    result = []
    for t, v in points:
        crossed = last_v < threshold <= v if rising else last_v > threshold >= v
        if crossed:
            result.append(last_t + (t - last_t) * (threshold - last_v) / (v - last_v))
        last_t, last_v = t, v
    return result


def _samples(time, signal, lo_ns, hi_ns):
    return [v for t, v in zip(time, signal, strict=True) if lo_ns * 1e-9 <= t <= hi_ns * 1e-9]


def _icg(spice, cell, fault=None):
    name = cell.name
    circuit = f"""{cell.cdl}
Vck ck 0 PULSE(0 1 1n 20p 20p 0.8n 1.8n)
Ve e 0 PWL(0 0 3.19n 0 3.21n 1 4.99n 1 5.01n 0)
Vte te 0 PWL(0 0 6.09n 0 6.11n 1)
Xdut ck e te gck vdd 0 {name}
Cl gck 0 8f
"""
    time, trace = _transient(spice, fault or name, circuit, 7.7, 'v(ck)', 'v(e)', 'v(te)', 'v(gck)')
    ck, e, te, gck = trace.values()
    ck_rises = _crossings(time, ck, 0.5, True)
    ck_falls = _crossings(time, ck, 0.5, False)
    e_up, e_down = _crossings(time, e, 0.5, True), _crossings(time, e, 0.5, False)
    te_up = _crossings(time, te, 0.5, True)
    if not (len(ck_rises) == len(ck_falls) == 4 and len(e_up) == len(e_down) == len(te_up) == 1
            and ck_rises[1] < e_up[0] < ck_falls[1] and ck_rises[2] < e_down[0] < ck_falls[2]
            and ck_falls[2] < te_up[0] < ck_rises[3]):
        raise ValueError('ICG stimulus is incomplete')
    # Measure every disabled sample and the entire settled high interval on
    # enabled cycles, including the E falling edge during cycle 3.
    high = [_samples(time, gck, (r + 0.15e-9) * 1e9, f * 1e9)
            for r, f in zip(ck_rises[2:], ck_falls[2:], strict=True)]
    rises = _crossings(time, gck, 0.5, True)
    falls = _crossings(time, gck, 0.5, False)
    held_low = _samples(time, gck, 0, ck_rises[2] * 1e9)
    metrics = dict(
        cycle_1_max_v=max(_samples(time, gck, 1, 1.84)),
        cycle_2_max_v=max(_samples(time, gck, 2.8, 3.64)),
        cycle_3_min_v=min(high[0]), cycle_3_max_v=max(high[0]),
        cycle_4_min_v=min(high[1]), cycle_4_max_v=max(high[1]),
        gck_rise_50_ns=[t * 1e9 for t in rises], gck_fall_50_ns=[t * 1e9 for t in falls],
    )
    if max(held_low) >= 0.05:
        raise VerificationError(f'{name}: disabled GCK pulsed', metrics)
    enabled = len(rises) == len(falls) == 2 and all(
        0 < out - inp < 0.15e-9
        for out, inp in zip(rises + falls, ck_rises[2:] + ck_falls[2:], strict=True))
    between = _samples(time, gck, ck_falls[2] * 1e9 + 0.15, ck_rises[3] * 1e9)
    after = _samples(time, gck, ck_falls[3] * 1e9 + 0.15, 7.7)
    if not enabled or min(map(min, high)) <= 0.95 or max(between + after) >= 0.05:
        raise VerificationError(f'{name}: GCK did not hold and track the enabled clock', metrics)

    # The 10–90% output transition is measured on the TE-enabled fourth pulse.
    for rising, direction in ((True, 'rise'), (False, 'fall')):
        lo, hi = (_crossings(time, gck, threshold, rising) for threshold in (0.1, 0.9))
        if len(lo) != 2 or len(hi) != 2:
            raise VerificationError(f'{name}: incomplete GCK {direction}', metrics)
        duration = hi[-1] - lo[-1] if rising else lo[-1] - hi[-1]
        if duration <= 0:
            raise VerificationError(f'{name}: reversed GCK {direction} thresholds', metrics)
        metrics[f'{direction}_transition_ps'] = duration * 1e12
    return metrics


def _decap(spice, cell, fault=None):
    circuit = cell.cdl + f'Vtest supply vdd DC 0 AC 1\nXdut supply 0 {cell.name}'
    data = spice.simulate(fault or cell.name, circuit, """op
let leakage = i(Vtest)
wrdata dc.dat leakage
ac lin 1 100meg 100meg
let reactive = imag(i(Vtest))
wrdata ac.dat reactive""")
    (_, leakage), = _read_vectors(data / 'dc.dat', 'leakage')
    (frequency, reactive), = _read_vectors(data / 'ac.dat', 'reactive', scale='frequency')
    if frequency != 100e6:
        raise ValueError(f'{cell.name}: wrong AC frequency')
    # SPICE reports positive voltage-source current into its positive supply
    # terminal, the opposite of the charging current into the DUT.
    return dict(cap_f=-reactive / (2 * math.pi * frequency), leakage_a=abs(leakage))


def _delay(spice, cell):
    reference = stdcells.cdl(stdcells.build('INV_X1'))
    circuit = f"""{cell.cdl}
{reference}
Va a 0 PULSE(0 1 1n 20p 20p 3n 9n)
Xdut a y vdd 0 {cell.name}
Xref a yref vdd 0 INV_X1
Cout y 0 4f
Cref yref 0 4f
"""
    time, trace = _transient(spice, cell.name, circuit, 8, 'v(a)', 'v(y)', 'v(yref)')
    output = trace['v(y)']
    if not (output[0] < 0.05 and max(output) > 0.95 and output[-1] < 0.05):
        raise ValueError('DLY1_X1 did not produce a full-swing non-inverting pulse')
    metrics = {}
    for rising, direction in ((True, 'rise'), (False, 'fall')):
        (start,) = _crossings(time, trace['v(a)'], 0.5, rising)
        (out,) = _crossings(time, trace['v(y)'], 0.5, rising)
        (inv,) = _crossings(time, trace['v(yref)'], 0.5, not rising)
        metrics[f'{direction}_delay_ps'] = (out - start) * 1e12
        metrics[f'inv_on_input_{direction}_ps'] = (inv - start) * 1e12
    for direction in ('rise', 'fall'):
        delay = metrics[f'{direction}_delay_ps']
        inv = metrics[f'inv_on_input_{direction}_ps']
        if not (inv > 0 and delay > 100 and delay > 3 * inv):
            raise VerificationError('DLY1_X1 did not exceed 100 ps and 3x INV_X1 on both edges', metrics)
    return metrics


def _antenna(spice, cell):
    model = ROOT / 'models/lib/zpdk45_passive.lib'
    circuit = f""".lib "{model}" typ
{cell.cdl}
Va a 0 0
Xdut a vdd 0 {cell.name}
"""
    data = spice.simulate(cell.name, circuit, """dc Va -0.8 1.0 0.01
let forward = i(Va)
wrdata iv.dat forward""")
    rows = _read_vectors(data / 'iv.dat', 'forward', scale='v-sweep')
    sweep = range(-80, 101)
    if len(rows) != len(sweep) or any(
            not math.isclose(v, i / 100, abs_tol=1e-12, rel_tol=0) for (v, _), i in zip(rows, sweep, strict=True)):
        raise ValueError('Incomplete antenna I–V sweep')
    current = dict(zip(sweep, (i for _, i in rows), strict=True))
    metrics = dict(reverse_at_1v_a=abs(current[100]), reverse_max_a=max(abs(current[v]) for v in range(101)),
                   forward_at_minus_0p7v_a=current[-70], forward_at_minus_0p8v_a=current[-80])
    if not (metrics['reverse_max_a'] < 1e-9 and 1e-5 < current[-70] < current[-80]):
        raise VerificationError('ANTENNA_X1 failed reverse leakage or forward conduction', metrics)
    return metrics


def verify_utility_electrical(directory, *, fault=None):
    """Simulate all cells at TT, 1.0 V, 27 °C, refusing planted electrical faults.

    Each invocation requires an unused output directory for its native traces.
    Electrical decks use the emitted CDL, which is rail-profile independent.
    """
    if fault not in (None, *NEGATIVE_CONTROLS[:2]):
        raise ValueError(f'Unknown electrical control: {fault!r}')
    work = Path(directory).resolve()
    work.mkdir(parents=True)
    spice = _Spice(work)
    if fault == 'ungated_and_icg':
        _icg(spice, _build('ICG_X1', rail.DEFAULT_RAIL_PROFILE, fault), fault)
        raise ValueError('Ungated AND control escaped the glitch check')
    results = {}
    for name in DECAPS:
        results[name] = _decap(spice, build_utility_cell(name))
    x4, x8 = (results[name]['cap_f'] for name in DECAPS)
    if not (x8 > 1.8 * x4 > 0 and all(result['leakage_a'] < 1e-5 for result in results.values())):
        raise VerificationError('DECAP capacitance ratio or leakage failed', results)
    if fault == 'shorted_decap':
        shorted = _decap(spice, _build('DECAP_X4', rail.DEFAULT_RAIL_PROFILE, fault), fault)
        shorted['normal_cap_f'] = x4
        if abs(shorted['cap_f']) < x4 / 10:
            raise VerificationError('DECAP_X4 capacitance collapsed on the same-rail gate control', shorted)
        raise ValueError('Same-rail gate control escaped the capacitance check')

    results['ANTENNA_X1'] = _antenna(spice, build_utility_cell('ANTENNA_X1'))
    results['DLY1_X1'] = _delay(spice, build_utility_cell('DLY1_X1'))
    for name in ICGS:
        results[name] = _icg(spice, build_utility_cell(name))
    if any(results['ICG_X2'][f'{edge}_transition_ps'] >= results['ICG_X1'][f'{edge}_transition_ps']
           for edge in ('rise', 'fall')):
        raise VerificationError('ICG_X2 must transition faster than ICG_X1 on both edges', results)
    return dict(ngspice=spice.version, corner='tt', supply_v=1.0, temperature_c=27,
                cap_frequency_hz=100_000_000, icg_load_ff=8, delay_load_ff=4, cells=results)


_SCAN_FF = 'SDFF_X1'
_SCAN_PORTS = {_SCAN_FF: stdcells.topology(_SCAN_FF)[0], **{name: PORTS[name] for name in ICGS}}
_IDENT = r'[A-Za-z_][A-Za-z0-9_$]*'
_VLOG_NODE = rf"(?:{_IDENT}|1'[bB][01])"


class ScanChainError(ValueError):
    """The netlist cannot establish an unambiguous stitched scan path."""


def _scalar_names(text):
    names = [name.strip() for name in text.split(',')]
    if not all(re.fullmatch(_IDENT, name) for name in names) or len(names) != len(set(names)):
        raise ScanChainError('Expected distinct scalar net names')
    return names


def _scan_pins(master, values, *, powered):
    if master not in _SCAN_PORTS:
        raise ScanChainError(f'Unsupported scan netlist cell: {master}')
    ports = _SCAN_PORTS[master]
    if not powered and len(values) == len(ports) - 2:
        ports = ports[:-2]
    if len(ports) != len(values):
        raise ScanChainError(f'{master}: wrong scan cell pin count')
    return dict(zip(ports, values, strict=True))


def _verilog_ports(header):
    ports = {}
    direction = None
    for field in header.split(','):
        match = re.fullmatch(rf'\s*(?:(input|output|inout)\s+(?:wire\s+)?)?({_IDENT})\s*', field)
        if not match or match[2] in ports:
            raise ScanChainError('Invalid or duplicate Verilog port')
        direction = match[1] or direction
        ports[match[2]] = direction
    if None in ports.values() and any(ports.values()):
        raise ScanChainError('Mixed ANSI and non-ANSI port declarations')
    return ports


def _verilog_instance(statement):
    match = re.fullmatch(rf'({_IDENT})\s+({_IDENT})\s*\((.*)\)', statement, re.S)
    if not match or match[1] not in _SCAN_PORTS:
        raise ScanChainError('Expected a supported flat scan cell instance')
    master, name, connections = match.groups()
    fields = [field.strip() for field in connections.split(',')]
    if fields[0].startswith('.'):
        pins = {}
        for field in fields:
            item = re.fullmatch(rf'\.({_IDENT})\s*\(\s*({_VLOG_NODE})\s*\)', field)
            if not item:
                raise ScanChainError(f'{name}: floating or malformed named pin')
            if item[1] in pins:
                raise ScanChainError(f'{name}: duplicate named pin {item[1]}')
            pins[item[1]] = item[2]
        ports = set(_SCAN_PORTS[master])
        if pins.keys() not in (ports, ports - set(SUPPLIES)):
            raise ScanChainError(f'{name}: missing or unknown pins')
    else:
        if not all(re.fullmatch(_VLOG_NODE, field) for field in fields):
            raise ScanChainError(f'{name}: floating or malformed positional pin')
        pins = _scan_pins(master, fields, powered=False)
    return name, master, pins


def _verilog_scan(source):
    source = re.sub(r'/\*.*?\*/|//[^\n]*', ' ', source, flags=re.S)
    module = re.fullmatch(rf'\s*module\s+{_IDENT}\s*\(([^()]*)\)\s*;(.*)\bendmodule\s*', source, re.S)
    if not module:
        raise ScanChainError('Expected one flat structural Verilog module')
    ports = _verilog_ports(module[1])
    statements = module[2].split(';')
    if statements.pop().strip():
        raise ScanChainError('Unterminated structural Verilog statement')
    wires = set()
    instances = []
    for statement in map(str.strip, statements):
        declaration = re.fullmatch(r'(input|inout|output|wire)\s+(?:wire\s+)?(.+)', statement, re.S)
        if not declaration:
            instances.append(_verilog_instance(statement))
            continue
        kind, nets = declaration.groups()
        for net in _scalar_names(nets):
            if kind == 'wire' and net not in wires:
                wires.add(net)
            elif kind != 'wire' and net in ports and ports[net] is None:
                ports[net] = kind
            else:
                raise ScanChainError(f'Invalid or duplicate declaration for {net}')
    if None in ports.values():
        raise ScanChainError('Undeclared Verilog top port direction')
    return ports, wires, instances


def _cdl_scan(source):
    lines = []
    for raw in source.splitlines():
        line = raw.strip()
        if not line or line.startswith('*'):
            continue
        if line.startswith('+'):
            if not lines:
                raise ScanChainError('Orphan CDL continuation')
            lines[-1].extend(line[1:].upper().split())
        else:
            lines.append(line.upper().split())
    if (len(lines) < 3 or len(lines[0]) < 3 or lines[0][0] != '.SUBCKT'
            or lines[-1] not in (['.ENDS'], ['.ENDS', lines[0][1]])
            or not re.fullmatch(_IDENT, lines[0][1])):
        raise ScanChainError('Expected one flat CDL subcircuit')
    ports = dict.fromkeys(_scalar_names(','.join(lines[0][2:])))
    instances = []
    for tag, *body in lines[1:-1]:
        if (len(body) < 2 or not tag.startswith('X') or not re.fullmatch(_IDENT, tag)
                or not all(re.fullmatch(rf'{_IDENT}|0', net) for net in body[:-1])):
            raise ScanChainError('Floating or malformed CDL scan connection')
        *nets, master = body
        instances.append((tag, master, _scan_pins(master, nets, powered=True)))
    return ports, None, instances


def verify_scan_chain(netlist, *, syntax=None):
    """Return scan order from a flat scalar structural Verilog or positional CDL string.

    Verilog accepts one ANSI or non-ANSI module and the two scan cell families.
    Supply pins may be omitted in Verilog; CDL uses the published positional
    order, including both supplies. Unsupported statements fail closed.
    """
    if not isinstance(netlist, str):
        raise TypeError('Expected scan netlist text')
    if syntax is None:
        syntax = 'cdl' if re.search(r'^\s*\.subckt\b', netlist, re.I | re.M) else 'verilog'
    if syntax == 'cdl':
        ports, wires, instances = _cdl_scan(netlist)
        constants = {'0'}
    elif syntax == 'verilog':
        ports, wires, instances = _verilog_scan(netlist)
        constants = {"1'b0", "1'b1", "1'B0", "1'B1"}
    else:
        raise ScanChainError(f'Unknown scan netlist syntax: {syntax!r}')

    for net, direction in (('SCAN_IN', 'input'), ('SCAN_EN', 'input'), ('SCAN_OUT', 'output')):
        if net not in ports or (syntax == 'verilog' and ports[net] != direction):
            raise ScanChainError(f'Missing or invalid top port {net}')
    if len(instances) != len({name for name, _, _ in instances}):
        raise ScanChainError('Duplicate scan netlist instance')

    drivers, next_flop, gates = {}, {}, {}
    clock_nets = set()
    for name, master, pins in instances:
        output = 'Q' if master == _SCAN_FF else 'GCK'
        sink = pins[output]
        if (sink in drivers or sink in constants or sink in ('SCAN_IN', 'SCAN_EN', *SUPPLIES)
                or ports.get(sink) in ('input', 'inout')):
            raise ScanChainError(f'{name}: conflicting driver for {sink}')
        drivers[sink] = name
        if wires is not None and not set(pins.values()) <= ports.keys() | wires | constants:
            raise ScanChainError(f'{name}: undeclared or floating connection')
        enable = 'SE' if master == _SCAN_FF else 'TE'
        if pins[enable] != 'SCAN_EN':
            raise ScanChainError(f'{name}.{enable} must be connected to SCAN_EN')
        clock = 'CLK' if master == _SCAN_FF else 'CK'
        if pins[clock] in constants:
            raise ScanChainError(f'{name}.{clock} is tied to a constant')
        clock_nets.add(pins[clock])
        if master == _SCAN_FF:
            if pins['SI'] in next_flop:
                raise ScanChainError(f'Scan chain branches at {pins["SI"]}')
            next_flop[pins['SI']] = (name, sink)
        else:
            gates[name] = (pins['CK'], pins['E'], pins['TE'])
    if not gates or not next_flop:
        raise ScanChainError('Expected at least one scan flip-flop and one clock gate')

    available = constants | drivers.keys() | {net for net, direction in ports.items()
                                              if net != 'SCAN_OUT' and direction != 'output'}
    for name, _, pins in instances:
        if name in gates and pins['GCK'] not in clock_nets:
            raise ScanChainError(f'{name}.GCK does not drive a clock input')
        for pin, net in pins.items():
            if net not in available:
                raise ScanChainError(f'{name}.{pin} floats on {net}')
    # A clock gate has a direct CK-to-GCK path. Conservatively check all of
    # its inputs for feedback; flip-flop Qs break combinational dependency.
    dependencies = {name: {drivers[net] for net in nets if drivers.get(net) in gates}
                    for name, nets in gates.items()}
    try:
        tuple(TopologicalSorter(dependencies).static_order())
    except CycleError:
        raise ScanChainError('Combinational feedback between clock gates') from None

    ordered = []
    net = 'SCAN_IN'
    while net != 'SCAN_OUT' and net in next_flop and len(ordered) < len(next_flop):
        name, net = next_flop[net]
        ordered.append(name)
    if net != 'SCAN_OUT' or net in next_flop or len(ordered) != len(next_flop):
        raise ScanChainError('Broken scan chain from SCAN_IN to SCAN_OUT')
    return dict(chain=ordered, clock_gates=sorted(gates))


_SCAN_EXAMPLE = """module scan(input SCAN_IN, SCAN_EN, CK, E, D0, D1, VSS, output SCAN_OUT);
wire gated, carry;
ICG_X1 clock_gate (.CK(CK), .E(E), .TE(SCAN_EN), .GCK(gated));
SDFF_X1 tail (.D(D1), .SI(carry), .SE(SCAN_EN), .CLK(gated), .Q(SCAN_OUT));
SDFF_X1 head (.D(D0), .SI(SCAN_IN), .SE(SCAN_EN), .CLK(gated), .Q(carry));
endmodule
"""


def _verify_controls(work):
    results = {}
    for fault in NEGATIVE_CONTROLS[:2]:
        try:
            verify_utility_electrical(work / fault, fault=fault)
        except VerificationError as error:
            results[fault] = dict(refused=True, reason=str(error), measurements=error.measurements)
    ungated = results.get('ungated_and_icg', {}).get('measurements', {})
    shorted = results.get('shorted_decap', {}).get('measurements', {})
    if ungated.get('cycle_2_max_v', 0) <= 0.5 or 'normal_cap_f' not in shorted:
        raise ValueError('Electrical negative controls were not detected as intended')

    for fault, old, new in (('broken_scan_chain', '.SI(carry)', '.SI()'),
                            ('missing_icg_te', '.TE(SCAN_EN)', '.TE(VSS)')):
        try:
            verify_scan_chain(_SCAN_EXAMPLE.replace(old, new))
        except ScanChainError as error:
            results[fault] = dict(refused=True, reason=str(error))
        else:
            raise ValueError(f'{fault} escaped scan-chain verification')
    return results


def verify_utility(directory):
    """Emit the two rail-profile libraries and write a versioned verification receipt."""
    work = Path(directory).resolve()
    work.mkdir(parents=True)
    physical = verify_utility_physical(work / 'physical')
    electrical = verify_utility_electrical(work / 'electrical')
    controls = _verify_controls(work / 'controls')
    controls['shorted_decap']['lvs'] = physical.pop('shorted_decap')
    receipt = dict(schema_version=1, physical=physical, electrical=electrical,
                   scan=verify_scan_chain(_SCAN_EXAMPLE), controls=controls)
    (work / 'receipt.json').write_text(json.dumps(receipt, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='new directory for generated views, reports and receipt')
    args = parser.parse_args()
    try:
        verify_utility(args.directory)
    except VerificationError as error:
        parser.exit(1, f'{error}\n{json.dumps(error.measurements, indent=2)}\n')
    except (ValueError, OSError, subprocess.SubprocessError, drc.CLIError) as error:
        parser.exit(1, f'{error}\n')
    print('Utility cell and scan checks passed')


if __name__ == '__main__':
    main()
