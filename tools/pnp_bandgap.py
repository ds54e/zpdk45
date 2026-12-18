#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate and verify predictive vertical PNP layouts and a Kuijk reference.

The ideal behavioral buffer supports DC operating-point checks across supplies.
Finite supply feedthrough is unmodeled, so the reported slope is diagnostic.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from fractions import Fraction
from itertools import product
import json
import math
import os
import re
import subprocess
from tempfile import TemporaryDirectory
import warnings

from checks.common import single_thread_env
from checks.drc import runtime
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.sram.lef import extract_wiring
from tools.zpdk45_drc import CLIError, deck, report_complete, report_counts

ROOT = Path(__file__).resolve().parents[1]
UNIT = 'pnp_vsub_1x1'
ARRAY = 'pnp_vsub_1to8_cc'
RECEIPT = 'pnp-bandgap-receipt.json'
PASSIVES = ROOT / 'models/lib/zpdk45_passive.lib'

# Model and bench settings are project values. The test model starts from the
# simulator's Gummel-Poon defaults and the silicon bandgap and ideality inputs
# specified for this reference. No previously fitted BJT values enter this model.
PNP_MODEL = """* project value: standalone predictive Gummel-Poon test model
* project value: silicon temperature-law inputs eg, xti, nf and nominal temperature
* project value: is, bf, vaf and the rb, re, rc series resistances
.model zpdk45_pnp_vsub_test pnp (eg=1.17 xti=3.0 nf=1.0 tnom=27
+ is=1e-16 bf=10 vaf=50 rb=50 re=5 rc=20)
"""
TEMPERATURES = tuple(sorted((*range(-40, 126, 5), 27)))
SUPPLIES = (1.62, 1.71, 1.8, 1.89, 1.98)
CORNERS = ('low', 'typ', 'high')
CONTROLS = ('wrong_polarity_feedback', 'unity_area_ratio_1to1', 'uncompensated_ctat_only',
            'disabled_startup_zero_state', 'drc_pnp_fault')
VDD = 1.8
# Project startup envelope for a monotonic 1.8 V rail with the 20 kΩ × 10 nF detector.
SUPPORTED_STARTUP_RAMP_MAX_S = 1.3e-3
DEFAULT_STARTUP_RAMP_S = 100e-6
OUTER_EMITTER_FEED_INDEX = 4
POLY_CORNER_SPREAD_LIMIT = 0.005
# Matched-poly sizing and auxiliary branches are project values.
RESISTOR_WIDTH_NM = 100
PTAT_RES_LENGTH_NM = 32500
GAIN_RES_SEGMENT_LENGTH_NM = 170000
BALLAST_LENGTH_NM = 1000
CTAT_PULLUP_LENGTH_NM = 150000

def require(condition, message):
    if not condition:
        raise ValueError(message)

class PnpGeometry:
    """Construct the ring, landing, and routing dimensions in integer DBU."""

    def __init__(self):
        import klayout.db as db

        self.db = db
        self.tech = Inputs()
        self.grid = int(self.tech.grid)
        self.layout = db.Layout()
        self.layout.dbu = float(self.tech.dbu_nm / 1000)
        self.ntap = self.tech.tap_layers('ntap')
        self.ptap = self.tech.tap_layers('ptap')
        self.cut = self.snap(self.tech.rule('CONTACT.1'))
        self.contact_pitch = self.cut + self.rule('CONTACT.2')
        self.via1 = self.snap(self.tech.rule('VIA1.1'))
        self.via2 = self.snap(self.tech.rule('VIA2.1'))

        # Use the largest applicable metal spacing so ring corners and
        # adjacent units retain clearance regardless of wide-metal tagging.
        self.clear = max(self.rule(f'METAL1.{n}') for n in (2, 5, 6, 7, 8, 9))
        # The 2 um emitter and the contact count are project values.
        self.emitter = self.snap(Fraction(1000) / self.tech.dbu_nm)
        gap = max(self.clear, self.rule('ACTIVE.2'), self.rule('IMPLANT.4'))
        cut_border = max(self.tech.tap_border(), self.rule('METAL1.3'))
        ring_width = self.snap(max(self.cut + 2 * cut_border, self.rule('ACTIVE.1'),
                                   self.rule('IMPLANT.3'), self.rule('METAL1.1'),
                                   self.via1 + 2 * self.rule('METAL1.4')), 2)
        self.base_inner = self.emitter + gap
        self.base_outer = self.base_inner + ring_width
        self.base_mid = (self.base_inner + self.base_outer) // 2

        well_border = self.rule('ACTIVE.3')
        self.nwell = self.base_outer + well_border
        well_gap = max(self.rule('WELL.2'), self.rule('WELL.3'))
        self.collector_inner = max(self.nwell + well_gap + well_border, self.base_outer + gap)
        self.collector_outer = self.collector_inner + ring_width
        self.collector_mid = (self.collector_inner + self.collector_outer) // 2
        self.pwell_inner = self.collector_inner - well_border
        self.pwell_outer = max(self.collector_outer + well_border, self.pwell_inner + self.rule('WELL.4'))
        self.pitch = 2 * (self.pwell_outer + max(self.clear, well_gap))
        self.m2_half = self.landing_half('metal2', self.via1, 'via1', self.via2, 'via2')
        self.m3_half = self.landing_half('metal3', self.via2, 'via2')

    def snap(self, value, grid_multiple=1):
        step = grid_multiple * self.grid
        return math.ceil(value / step) * step

    def rule(self, identifier):
        return self.snap(self.tech.rule(identifier))

    def layer(self, name, purpose='drawing', layout=None):
        layout = self.layout if layout is None else layout
        entry = self.tech.layers[name]
        return layout.layer(entry['gds_layer'], entry['purposes'][purpose])

    def landing_half(self, metal, cut, cut_layer, upper_cut=0, upper_layer=None):
        cuts = [(cut_layer, (0, 0, cut, cut))]
        if upper_layer:
            cuts.append((upper_layer, (0, 0, upper_cut, upper_cut)))
        x0, y0, x1, y1 = self.tech.landing(metal, cuts)
        return self.snap(max(x1 - x0, y1 - y0) / 2)

    def box(self, cell, layer, left, bottom, right, top):
        rect = self.tech.rectangle(layer, (left, bottom, right, top))
        cell.shapes(self.layer(layer)).insert(self.db.Box(rect.x1, rect.y1, rect.x2, rect.y2))

    def square(self, cell, layer, x, y, half):
        self.box(cell, layer, x - half, y - half, x + half, y + half)

    def ring(self, cell, layer, inner, outer):
        self.box(cell, layer, -outer, -outer, outer, -inner)
        self.box(cell, layer, -outer, inner, outer, outer)
        self.box(cell, layer, -outer, -inner, -inner, inner)
        self.box(cell, layer, inner, -inner, outer, inner)

    def contacts(self, cell, mid):
        half = self.cut // 2
        positions = range(0, mid - self.contact_pitch + 1, self.contact_pitch)
        sides = {0, *positions, *(-v for v in positions)}
        points = {(x, y) for x in (-mid, mid) for y in sides}
        points.update((x, y) for x in sides for y in (-mid, mid))
        points.update(product((-mid, mid), repeat=2))
        for x, y in sorted(points):
            self.square(cell, 'contact', x, y, half)

    def label(self, cell, layer, name, x, y):
        cell.shapes(self.layer(layer, 'label')).insert(self.db.Text(name, x, y))

    def unit(self, *, labels, fault=False):
        cell = self.layout.create_cell(UNIT)
        self.square(cell, self.ntap['well'], 0, 0, self.nwell)
        self.ring(cell, self.ptap['well'], self.pwell_inner, self.pwell_outer)
        for layer in ('active', self.ptap['implant'], 'metal1'):
            self.square(cell, layer, 0, 0, self.emitter)
        for x, y in product((-self.contact_pitch, 0, self.contact_pitch), repeat=2):
            self.square(cell, 'contact', x, y, self.cut // 2)
        for tap, inner, outer, mid in (
            (self.ntap, self.base_inner, self.base_outer, self.base_mid),
            (self.ptap, self.collector_inner, self.collector_outer, self.collector_mid),
        ):
            for layer in ('active', tap['implant'], 'metal1'):
                self.ring(cell, layer, inner, outer)
            self.contacts(cell, mid)
        if labels:
            self.label(cell, 'metal1', 'E', 0, 0)
            self.label(cell, 'metal1', 'B', self.base_mid, self.base_mid)
            self.label(cell, 'metal1', 'C', self.collector_mid, self.collector_mid)
        if fault:
            # Leave one manufacturing grid step to the ntap instead of ACTIVE.2.
            self.box(cell, 'active', 0, -self.emitter, self.base_inner - self.grid, self.emitter)
        return cell

    def wire(self, cell, metal, start, end, half):
        x1, y1 = start
        x2, y2 = end
        require(x1 == x2 or y1 == y2, 'Expected a Manhattan strap')
        self.box(cell, metal, min(x1, x2) - half, min(y1, y2) - half, max(x1, x2) + half, max(y1, y2) + half)

    def emitter_routes(self):
        pitch = self.pitch
        # The open perimeter leaves room for the center emitter access.
        center = [(0, 0), (0, pitch // 2), (-pitch - self.pwell_outer, pitch // 2)]
        outer = [(-pitch, 0), (-pitch, -pitch), (0, -pitch), (pitch, -pitch),
                 (pitch, 0), (pitch, pitch), (0, pitch), (-pitch, pitch)]
        return center, outer

    def array(self):
        unit = self.unit(labels=False)
        cell = self.layout.create_cell(ARRAY)
        pitch = self.pitch
        for x, y in product((-pitch, 0, pitch), repeat=2):
            cell.insert(self.db.CellInstArray(unit.cell_index(), self.db.Trans(x, y)))
            self.square(cell, 'via1', x, y, self.via1 // 2)
            for offset in (self.base_mid, self.collector_mid):
                tap_x, tap_y = x + offset, y + offset
                self.square(cell, 'via1', tap_x, tap_y, self.via1 // 2)
                self.square(cell, 'metal2', tap_x, tap_y, self.m2_half)
                self.square(cell, 'via2', tap_x, tap_y, self.via2 // 2)

        center, outer = self.emitter_routes()
        for route in (outer, center):
            for start, end in zip(route, route[1:]):
                self.wire(cell, 'metal2', start, end, self.m2_half)
        self.label(cell, 'metal2', 'E1', *center[-1])
        self.label(cell, 'metal2', 'E2', *outer[OUTER_EMITTER_FEED_INDEX])

        for pin, offset, side in (('B', self.base_mid, -1), ('C', self.collector_mid, 1)):
            spine = side * (pitch + self.pwell_outer)
            for row in (-pitch, 0, pitch):
                self.wire(cell, 'metal3', (spine, row + offset), (-side * pitch + offset, row + offset), self.m3_half)
            self.wire(cell, 'metal3', (spine, -pitch + offset), (spine, pitch + offset), self.m3_half)
            self.label(cell, 'metal3', pin, spine, offset)
        return cell

def build_pnp_unit(*, fault=False):
    """Return a KLayout database with the labelled vertical substrate unit."""
    geometry = PnpGeometry()
    geometry.unit(labels=True, fault=fault)
    return geometry.layout

def build_pnp_1to8_common_centroid():
    """Return a KLayout database with a wired 3 by 3 array of identical units."""
    geometry = PnpGeometry()
    geometry.array()
    return geometry.layout

def check_pnp_layout(layout):
    """Recover emitter areas, centroids, and all terminal connections from shapes."""
    geometry = PnpGeometry()
    db = geometry.db
    cell = layout.top_cell()
    require(cell is not None and cell.name in (UNIT, ARRAY), 'Unexpected PNP top cell')

    def region(name):
        return db.Region(cell.begin_shapes_rec(geometry.layer(name, layout=layout))).merged()

    active, nwell, pwell = (region(name) for name in ('active', geometry.ntap['well'], geometry.ptap['well']))
    nimplant, pimplant = (region(tap['implant']) for tap in (geometry.ntap, geometry.ptap))
    layers = {name: region(name) for name in ('contact', 'metal1', 'via1', 'metal2', 'via2', 'metal3')}
    layers.update(emitter=active & nwell & pimplant, base=active & nwell & nimplant,
                  collector=active & pwell & pimplant)
    array = cell.name == ARRAY
    vias = [('metal1', 'via1', 'metal2'), ('metal2', 'via2', 'metal3')] if array else []
    vias.extend((diffusion, 'contact', 'metal1') for diffusion in ('emitter', 'base', 'collector'))
    graph = extract_wiring(cell.name, layout.dbu, layers, vias)
    pins = {}
    allowed = {'E1', 'E2', 'B', 'C'} if array else {'E', 'B', 'C'}

    def net_at(layer, point):
        net = graph.probe_net(layers[layer], point)
        require(net is not None, f'Disconnected {layer} at {point}')
        return net.cluster_id

    for layer in ('metal1', 'metal2', 'metal3'):
        index = geometry.layer(layer, 'label', layout)
        for shape in cell.shapes(index).each():
            label = shape.text
            require(label.string in allowed and label.string not in pins, 'Unexpected PNP label')
            pins[label.string] = net_at(layer, db.Point(label.x, label.y))
    nets = {net.cluster_id for net in graph.netlist().top_circuit().each_net()}
    require(set(pins) == allowed and len(set(pins.values())) == len(pins) and set(pins.values()) == nets,
            'PNP terminal is missing, shorted, or an unlabelled conductor is present')

    count = 9 if array else 1
    for layer, pin in (('base', 'B'), ('collector', 'C')):
        rings = list(layers[layer].each_merged())
        require(len(rings) == count and all(ring.holes() == 1 for ring in rings), f'{pin} must contain closed rings')
        require(all(net_at(layer, next(ring.each_point_hull())) == pins[pin] for ring in rings),
                f'{pin} rings must share one terminal')

    emitters = {}
    for polygon in layers['emitter'].each_merged():
        box = polygon.bbox()
        require(polygon.is_box(), 'Expected a rectangular emitter')
        net = net_at('emitter', box.center())
        emitters.setdefault(net, []).append(box)
    if not array:
        require(set(emitters) == {pins['E']} and len(emitters[pins['E']]) == 1, 'Expected one unit emitter')
        return {'emitter_area_nm2': float(emitters[pins['E']][0].area() * geometry.tech.dbu_nm**2)}

    require(set(emitters) == {pins['E1'], pins['E2']}, 'Emitter nets must be E1 and E2')
    small, large = (emitters[pins[pin]] for pin in ('E1', 'E2'))
    require(len(small) == 1 and len(large) == 8, 'Expected one E1 and eight E2 emitters')
    def area_dbu2(box):
        return box.width() * box.height()

    area = area_dbu2(small[0])
    require(all(area_dbu2(box) == area for box in large), 'Emitter units have different areas')
    require({(box.center().x, box.center().y) for box in large}
            == set(product((-geometry.pitch, 0, geometry.pitch), repeat=2)) - {(0, 0)}
            and small[0].center() == db.Point(0, 0), 'Emitter pitch or center assignment is wrong')

    def centroid(boxes, low, high):
        moment = sum(area_dbu2(box) * (getattr(box, low) + getattr(box, high)) for box in boxes)
        return Fraction(moment, 2 * sum(map(area_dbu2, boxes)))

    offset = [(centroid(large, low, high) - centroid(small, low, high)) * geometry.tech.dbu_nm
              for low, high in (('left', 'right'), ('bottom', 'top'))]
    ratio = Fraction(sum(map(area_dbu2, large)), area)
    require(ratio == 8 and offset == [0, 0], 'Common-centroid emitter balance failed')
    area_nm2 = area * geometry.tech.dbu_nm**2
    return {'emitter_area_ratio': float(ratio), 'centroid_delta_nm': list(map(float, offset)),
            'e1_area_nm2': float(area_nm2), 'e2_area_nm2': float(area_nm2 * ratio),
            'pitch_nm': float(geometry.pitch * geometry.tech.dbu_nm)}

def write_round_trip(layout, path):
    """Write timestamp-free GDS and require exact database equality on readback."""
    import klayout.db as db

    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(path), options)
    restored = db.Layout()
    restored.read(str(path))
    require(db.LayoutDiff().compare(layout, restored), f'GDS round-trip differs for {path.name}')
    rewritten = path.with_suffix('.roundtrip.gds')
    restored.write(str(rewritten), options)
    require(path.read_bytes() == rewritten.read_bytes(), f'GDS bytes changed on round-trip for {path.name}')
    return restored

def live_drc(generated, doc, gds, report):
    identity = runtime.invoke(generated, gds, report)
    report_complete(report, generated, doc)
    counts, warnings = report_counts(report, doc)
    density = {rule['id'] for rule in doc['rules.json']['rules'] if rule['kind'].startswith('density_')}
    return {'version': identity['version'], 'report_complete': True, 'counts': dict(sorted(counts.items())),
            'non_density_errors': sum(count for rule, count in counts.items() if rule not in density),
            'density_warnings': sum(counts[rule] for rule in warnings & density)}

def ideal_delta_vbe(temperature_c):
    """Thermal voltage times ln(8), using the exact SI definitions of k and q."""
    return 1.380649e-23 / 1.602176634e-19 * (temperature_c + 273.15) * math.log(8)

def poly(name, left, right, length):
    return f'X{name} {left} {right} res_poly W={RESISTOR_WIDTH_NM} L={length}'

def gain_resistor(name, left, right):
    tap = f'tap_{name}'
    return '\n'.join((poly(name + 'a', left, tap, GAIN_RES_SEGMENT_LENGTH_NM),
                      poly(name + 'b', tap, right, GAIN_RES_SEGMENT_LENGTH_NM)))

def dc_seed(temperature):
    # Project-value starting estimates select the conducting equilibrium.
    # .nodeset releases these voltages before ngspice solves the operating point.
    e1 = 0.657 - 0.00185 * (temperature - 27)
    drive = 1.22
    sense = e1 - drive / 1000
    e2 = e1 - ideal_delta_vbe(temperature)
    vout = drive - 0.002
    nodes = [('drive', drive), ('command', drive), ('amp', drive), ('e1', e1), ('e2', e2),
             ('sense', sense), ('out1', vout), ('out2', vout)]
    return '.nodeset ' + ' '.join(f'v({name})={voltage:.8g}' for name, voltage in nodes)

def emitter_routing_resistances():
    """Estimate nominal resistances along the drawn M2 centerlines and VIA1 cuts."""
    geometry = PnpGeometry()
    stack = geometry.tech.stack
    sheet = next(row['sheet_res_ohm_sq']['value'] for row in stack if row.get('layer') == 'metal2')
    via = next(row['via_res_ohm']['value'] for row in stack if row.get('via_layer') == 'via1')
    ohms_per_dbu = sheet / (2 * geometry.m2_half)
    center, outer = geometry.emitter_routes()

    def links(route):
        return [ohms_per_dbu * (abs(x2 - x1) + abs(y2 - y1)) for (x1, y1), (x2, y2) in zip(route, route[1:])]

    return dict(center_access_ohm=sum(links(center)) + via, outer_links_ohm=links(outer), outer_via_ohm=via)

def routed_emitters():
    resistance = emitter_routing_resistances()
    lines = [f"Rcenter e1 center_emitter {resistance['center_access_ohm']:.12g}",
             'Q1 0 0 center_emitter zpdk45_pnp_vsub_test m=1']
    via = resistance['outer_via_ohm']
    links = resistance['outer_links_ohm']
    taps = ['e2' if index == OUTER_EMITTER_FEED_INDEX else f'outer_tap{index}' for index in range(len(links) + 1)]
    for index, tap in enumerate(taps):
        lines.extend([f'Router_via{index} {tap} outer_emitter{index} {via:g}',
                      f'Qouter{index} 0 0 outer_emitter{index} zpdk45_pnp_vsub_test m=1'])
    lines.extend(f'Router_link{index} {left} {right} {ohms:.12g}'
                 for index, (left, right, ohms) in enumerate(zip(taps, taps[1:], links)))
    return '\n'.join(lines)

def bandgap_deck(corner, supply, control=None, *, transient=False, temperature=27,
                 ramp_s=DEFAULT_STARTUP_RAMP_S, include_emitter_routing_r=False):
    """Build the ideal-wire bench or include the drawn emitter resistance estimate."""
    require(corner in CORNERS and (control is None or control in CONTROLS[:4]), 'Unknown bandgap bench case')
    require(isinstance(ramp_s, (int, float)) and not isinstance(ramp_s, bool)
            and math.isfinite(ramp_s) and ramp_s > 0, 'Startup ramp duration must be finite and positive')
    if ramp_s > SUPPORTED_STARTUP_RAMP_MAX_S:
        warnings.warn(f'Startup ramp {ramp_s * 1e3:g} ms exceeds the supported '
                      f'{SUPPORTED_STARTUP_RAMP_MAX_S * 1e3:g} ms maximum at 1.8 V',
                      RuntimeWarning, stacklevel=2)
    require(not include_emitter_routing_r or control not in
            ('unity_area_ratio_1to1', 'uncompensated_ctat_only'),
            'Drawn emitter resistance requires the 1:8 bandgap topology')
    # Bench sizing, the 60 dB OTA and startup timing are project values.
    source = f'PWL(0 0 {ramp_s:.12g} {supply})' if transient else str(supply)
    header = f""".lib "{PASSIVES.name}" {corner}
{PNP_MODEL}
.options tnom=27 reltol=1e-7 abstol=1e-13 vntol=1e-9
Vdd vdd 0 {source}
"""
    q1 = 'Q1 0 0 e1 zpdk45_pnp_vsub_test m=1'
    if control == 'uncompensated_ctat_only':
        return f"""Predictive resistor-biased CTAT diode
{header}{q1}
* The supply pull-up provides the only emitter current. The output is V_BE1.
{poly('r_ctat', 'vdd', 'e1', CTAT_PULLUP_LENGTH_NM)}
"""

    ratio = 1 if control == 'unity_area_ratio_1to1' else 8
    emitters = (routed_emitters() if include_emitter_routing_r else f'{q1}\nQ2 0 0 e2 zpdk45_pnp_vsub_test m={ratio}')
    feedback = 'v(sense)-v(e1)' if control == 'wrong_polarity_feedback' else 'v(e1)-v(sense)'
    startup = ('0' if control == 'disabled_startup_zero_state' else
               '15u*min(max((v(vdd)-1.2)/0.2,0),1)*min(max((v(vdd)-v(timer)-0.25)/0.1,0),1)')
    initial = '.ic v(amp)=0 v(timer)=0' if transient else dc_seed(temperature)
    return f"""Predictive Kuijk bandgap
{header}{emitters}
* Matched ballast adds the same nominal resistance to both branches.
{poly('ballast1', 'drive', 'out1', BALLAST_LENGTH_NM)}
{poly('ballast2', 'drive', 'out2', BALLAST_LENGTH_NM)}
{gain_resistor('r2_left', 'out1', 'e1')}
{gain_resistor('r2_right', 'out2', 'sense')}
{poly('r1', 'sense', 'e2', PTAT_RES_LENGTH_NM)}
* Startup injects a temporary current into the OTA summing circuit on a rising rail.
Rtimer vdd timer 20k
Ctimer timer 0 10n
Bstartup vdd kick I={{{startup}}}
Rkick kick 0 100k
Bota command 0 V={{min(max(1000*({feedback})+v(kick),0),v(vdd))}}
Rota command amp 10k
Cota amp 0 100p
Ebuffer drive 0 amp 0 1
{initial}
"""

class Spice:
    def __init__(self, work):
        self.work = work
        self.binary = executable('ngspice')
        banner = self.run('--version').stdout
        match = re.search(r'\bngspice-(44\.2)(?=\s|$)', banner)
        require(match is not None, 'Expected pinned ngspice 44.2')
        self.version = match[1]
        (work / PASSIVES.name).write_bytes(PASSIVES.read_bytes())

    def run(self, *args):
        return subprocess.run([self.binary, *args], cwd=self.work, text=True, capture_output=True,
                              env=single_thread_env(extra={'LC_ALL': 'C'}), timeout=60, check=True)

    def measure(self, name, circuit, commands, columns, rows=None):
        output = self.work / f'{name}.dat'
        output.unlink(missing_ok=True)
        bench = self.work / f'{name}.cir'
        bench.write_text(f'{circuit}\n.control\nset wr_singlescale\nset numdgt=17\n{commands}\n'
                         'quit\n.endc\n.end\n', encoding='ascii')
        result = self.run('-n', '-b', bench.name)
        log = result.stdout + '\n' + result.stderr
        require(output.is_file() and not re.search(r'(?im)^\s*(error|fatal|doanalyses|.*aborted)\b', log),
                f'ngspice {name} failed: {log[-1500:]}')
        data = [tuple(map(float, line.split())) for line in output.read_text(encoding='ascii').splitlines()]
        require(data and (rows is None or len(data) == rows)
                and all(len(row) == columns and all(map(math.isfinite, row)) for row in data),
                f'Missing or invalid ngspice data for {name}')
        return data

def dc_bandgap(spice, name, *, corner='typ', supply=VDD, control=None, sweep=False):
    first = TEMPERATURES[0] if sweep else 27
    action = 'dc temp -40 125 5' if sweep else 'set temp=27\nop'
    temperatures = [temp for temp in TEMPERATURES if temp != 27] if sweep else [27]
    circuit = bandgap_deck(corner, supply, control, temperature=first)
    ctat = control == 'uncompensated_ctat_only'
    vectors = 'v(e1) i(vdd) v(vdd)' if ctat else 'v(out1) v(e1) v(e2) v(drive) v(vdd)'
    command = f'{action}\nwrdata {name}.dat {vectors}'
    samples = spice.measure(name, circuit, command, 4 if ctat else 6, len(temperatures))
    require(not sweep or [row[0] for row in samples] == temperatures, 'Incorrect DC temperature sweep')
    require(all(abs(row[-1] - supply) < 1e-10 for row in samples), 'Incorrect bandgap supply')
    if ctat:
        return [{'temperature_c': temp, 'v_bg': row[1], 'emitter_current_a': -row[2]}
                for temp, row in zip(temperatures, samples, strict=True)]
    require(all(-1e-9 <= row[4] <= supply + 1e-9 for row in samples), 'DC OTA clamp violation')
    return [{'temperature_c': temp, 'v_bg': row[1], 'v_be1': row[2], 'v_be2': row[3],
             'delta_v_be': row[2] - row[3], 'ota_v': row[4]} for temp, row in zip(temperatures, samples, strict=True)]

def temperature_sweep(spice, name, *, control=None):
    curve = dc_bandgap(spice, f'{name}_sweep', control=control, sweep=True)
    curve.extend(dc_bandgap(spice, f'{name}_room', control=control))
    return sorted(curve, key=lambda row: row['temperature_c'])

def box_tc(samples, nominal_v):
    if nominal_v <= 0:
        return None
    return (max(samples) - min(samples)) / (nominal_v * (TEMPERATURES[-1] - TEMPERATURES[0])) * 1e6

def parabolic_peak(curve):
    # Use the adjacent uniform 5 degree samples around the measured maximum.
    uniform = [row for row in curve if row['temperature_c'] != 27]
    index = max(range(len(uniform)), key=lambda i: uniform[i]['v_bg'])
    if index in (0, len(uniform) - 1):
        return None
    before, peak, after = uniform[index - 1:index + 2]
    left, middle, right = (row['v_bg'] for row in (before, peak, after))
    curvature = left - 2 * middle + right
    if curvature >= 0:
        return None
    return peak['temperature_c'] + (after['temperature_c'] - peak['temperature_c']) * (left - right) / (2 * curvature)

def temperature_metrics(curve):
    require(tuple(row['temperature_c'] for row in curve) == TEMPERATURES, 'Incomplete temperature sweep')
    require(all(math.isfinite(row[key]) for row in curve for key in ('v_bg', 'delta_v_be')),
            'Non-finite temperature measurement')
    nominal = next(row['v_bg'] for row in curve if row['temperature_c'] == 27)
    errors = [abs(row['delta_v_be'] / ideal_delta_vbe(row['temperature_c']) - 1) for row in curve]
    return {'v_bg_27c': nominal, 'tc_ppm_per_c': box_tc([row['v_bg'] for row in curve], nominal),
            'peak_temperature_c': parabolic_peak(curve), 'max_delta_v_be_relative_error': max(errors),
            'curve': curve}

def voltage_passes(voltage):
    return 1.15 <= voltage <= 1.25

def temperature_coefficient_passes(tc):
    return tc is not None and 0 <= tc <= 60

def temperature_failures(metrics):
    return [label for label, valid in (
        ('nominal_voltage', voltage_passes(metrics['v_bg_27c'])),
        ('temperature_coefficient', temperature_coefficient_passes(metrics['tc_ppm_per_c'])),
        ('zero_tc_peak', metrics['peak_temperature_c'] is not None and -10 <= metrics['peak_temperature_c'] <= 60),
        ('delta_v_be', 0 <= metrics['max_delta_v_be_relative_error'] <= 0.03),
    ) if not valid]

def line_metrics(supplies, voltages):
    """Record the ideal-buffer DC sweep and its diagnostic slope."""
    require(tuple(supplies) == SUPPLIES and len(voltages) == len(supplies) and all(map(math.isfinite, voltages)),
            'Incomplete line regulation sweep')
    max_slope = max(abs((v2 - v1) / (s2 - s1))
                    for s1, s2, v1, v2 in zip(supplies[:-1], supplies[1:], voltages[:-1], voltages[1:], strict=True))
    return {'max_mv_per_v': max_slope * 1000, 'points': list(zip(supplies, voltages, strict=True)),
            'supply_feedthrough_modeled': False, 'status': 'not_modeled',
            'limitation': ('Ideal ground-referenced behavioral buffer (Ebuffer) does not model finite supply '
                           'feedthrough below the VDD clamp; only nominal DC operating-point stability '
                           'across supplies is verified.')}

def line_operating_point_passes(metrics):
    """Check that the measured outputs across the supply sweep are in the nominal band."""
    points = metrics['points']
    return bool(points) and all(voltage_passes(voltage) for _, voltage in points)

def line_passes(metrics):
    return (metrics.get('supply_feedthrough_modeled') is True
            and 0 <= metrics['max_mv_per_v'] <= 5 and line_operating_point_passes(metrics))

def startup_metrics(trace, nominal):
    time, supply, voltage = zip(*trace, strict=True)
    require(all(map(math.isfinite, (*time, *supply, *voltage, nominal))) and nominal > 0
            and time[0] <= 1e-6 and time[-1] >= 0.002 and all(b > a for a, b in zip(time, time[1:])),
            'Incomplete startup waveform')
    require(abs(supply[0]) <= 0.02 and abs(supply[-1] - VDD) <= 1e-9 and abs(voltage[0]) <= 0.02,
            'Startup waveform did not start at zero and reach nominal supply')
    # A crossing only counts when every later sample stays within the DC band.
    outside = [i for i, v in enumerate(voltage) if abs(v / nominal - 1) > 0.01 or supply[i] < VDD - 1e-9]
    settled = outside[-1] + 1 if outside else 0
    return {'final_v_bg': voltage[-1], 'peak_v_bg': max(voltage),
            'max_abs_v_bg': max(map(abs, voltage)),
            'final_relative_error': abs(voltage[-1] / nominal - 1),
            'settling_time_s': time[settled] if settled < len(time) else None}

def startup_passes(metrics):
    time = metrics['settling_time_s']
    return time is not None and 0 <= time < 0.002 and 0 <= metrics['final_relative_error'] <= 0.01

def run_startup(spice, nominal, *, control=None, ramp_s=DEFAULT_STARTUP_RAMP_S):
    name = control or 'startup'
    circuit = bandgap_deck('typ', VDD, control, transient=True, ramp_s=ramp_s)
    stop_s = max(2e-3, ramp_s + 0.5e-3)
    commands = f'set temp=27\ntran 1u {stop_s:.12g} uic\nwrdata {name}.dat v(vdd) v(out1) v(drive) v(kick)'
    trace = spice.measure(name, circuit, commands, 5)
    require(all(-1e-9 <= drive <= supply + 1e-9 for _, supply, _, drive, _ in trace), 'Transient OTA clamp violation')
    metrics = startup_metrics([row[:3] for row in trace], nominal)
    metrics['peak_startup_current_a'] = max(abs(row[4]) for row in trace) / 100000
    metrics['final_startup_current_a'] = abs(trace[-1][4]) / 100000
    return metrics

def resistor_tracking(spice, corner):
    """Measure the single-resistor and series-pair geometries used in the Kuijk circuit."""
    name = f'poly_{corner}'
    circuit = '\n'.join((
        'Matched poly resistor temperature coefficients',
        f'.lib "{PASSIVES.name}" {corner}',
        'Vtest1 r1 0 1', 'Vtest2 r2 0 1',
        poly('r1', 'r1', '0', PTAT_RES_LENGTH_NM), gain_resistor('r2', 'r2', '0'),
    ))
    commands = f"""dc temp -40 125 165
wrdata {name}.dat i(vtest1) i(vtest2)
set appendwrite
set temp=27
op
wrdata {name}.dat i(vtest1) i(vtest2)"""
    cold, hot, room = spice.measure(name, circuit, commands, 3, 3)
    require((cold[0], hot[0]) == (-40, 125) and all(i < 0 for row in (cold, room, hot) for i in row[1:]),
            'Invalid resistor temperature measurement')
    resistances = [{'temperature_c': temp, 'r1_ohm': -1 / row[1], 'r2_ohm': -1 / row[2],
                    'ratio': row[1] / row[2]} for temp, row in ((-40, cold), (27, room), (125, hot))]

    def coefficients(column):
        cold_factor = (room[column] / cold[column] - 1) / (-40 - 27)
        hot_factor = (room[column] / hot[column] - 1) / (125 - 27)
        tc2 = (hot_factor - cold_factor) / (125 - (-40))
        return {'tc1_per_c': hot_factor - tc2 * (125 - 27), 'tc2_per_c2': tc2}

    return {'points': resistances, 'r1_coefficients': coefficients(1), 'r2_coefficients': coefficients(2)}

def run_corners(spice, nominal):
    corners = {corner: resistor_tracking(spice, corner) for corner in CORNERS}
    for corner, measurements in corners.items():
        measurements['v_bg_27c'] = (nominal if corner == 'typ' else dc_bandgap(spice, corner, corner=corner)[0]['v_bg'])
    voltages = [value['v_bg_27c'] for value in corners.values()]
    shift = (max(voltages) - min(voltages)) / nominal
    reference = corners['typ']['points'][1]
    coefficients = corners['typ']['r1_coefficients']
    ratio_error = max(abs(point['ratio'] / reference['ratio'] - 1)
                      for value in corners.values() for point in value['points'])
    # Numerical comparison margins for measured resistor ratios are project values.
    require(shift < POLY_CORNER_SPREAD_LIMIT and all(map(voltage_passes, voltages)),
            'Poly corner voltage cancellation failed')
    require(ratio_error <= 1e-8 and all(coefficients.values()), 'Poly temperature ratio cancellation failed')
    for corner, scale in (('low', 0.9), ('typ', 1.0), ('high', 1.1)):
        value = corners[corner]
        for resistor in ('r1', 'r2'):
            key = f'{resistor}_ohm'
            require(math.isclose(value['points'][1][key] / reference[key], scale, rel_tol=1e-8),
                    f'Wrong res_poly scale in the {corner} corner')
            require(all(math.isclose(value[f'{resistor}_coefficients'][key], coefficient, rel_tol=1e-8)
                        for key, coefficient in coefficients.items()), f'Unmatched res_poly tc1/tc2 in {corner}')
    return {'max_v_bg_relative_shift': shift, 'max_resistor_ratio_relative_error': ratio_error, 'corners': corners}

def emitter_routing_sensitivity(spice, ideal_wire_shift):
    """Compare poly corner spreads with and without the drawn emitter access."""
    voltages = {}
    for corner in CORNERS:
        name = f'routed_{corner}'
        circuit = bandgap_deck(corner, VDD, include_emitter_routing_r=True)
        command = f'set temp=27\nop\nwrdata {name}.dat v(out1)'
        voltages[corner] = spice.measure(name, circuit, command, 2, 1)[0][1]
    require(all(map(voltage_passes, voltages.values())), 'Drawn-emitter sensitivity DC voltage invalid')
    drawn_shift = (max(voltages.values()) - min(voltages.values())) / voltages['typ']
    return dict(ideal_wire_relative_shift=ideal_wire_shift, drawn_emitter_relative_shift=drawn_shift,
                drawn_emitter_v_bg_27c=voltages, poly_corner_spread_limit=POLY_CORNER_SPREAD_LIMIT,
                drawn_emitter_passes=drawn_shift < POLY_CORNER_SPREAD_LIMIT)

def spice_negative_controls(spice, nominal):
    wrong = CONTROLS[0]
    row, = dc_bandgap(spice, wrong, control=wrong)
    require(not voltage_passes(row['v_bg']) and min(abs(row['ota_v']), abs(row['ota_v'] - VDD)) <= 1e-3,
            'Swapped OTA feedback did not rail and fail the nominal voltage check')
    results = {wrong: {'status': 'REFUSED', 'v_bg_27c': row['v_bg'], 'ota_v_27c': row['ota_v']}}

    unity = 'unity_area_ratio_1to1'
    curve = temperature_sweep(spice, unity, control=unity)
    room = next(row for row in curve if row['temperature_c'] == 27)
    peak_voltage = max(abs(row['v_bg']) for row in curve)
    peak_delta_v_be = max(abs(row['delta_v_be']) for row in curve)
    require(not voltage_passes(room['v_bg']) and peak_voltage <= 1e-3 and peak_delta_v_be <= 1e-3,
            'Unity-area reference did not collapse to zero PTAT drive and fail the voltage check')
    results[unity] = {'status': 'REFUSED', 'v_bg_27c': room['v_bg'], 'delta_v_be_27c': room['delta_v_be'],
                      'max_abs_v_bg': peak_voltage, 'max_abs_delta_v_be': peak_delta_v_be,
                      'failed_checks': ['nominal_voltage']}

    ctat = 'uncompensated_ctat_only'
    curve = temperature_sweep(spice, ctat, control=ctat)
    voltage = next(row['v_bg'] for row in curve if row['temperature_c'] == 27)
    tc = box_tc([row['v_bg'] for row in curve], voltage)
    slopes = [(b['v_bg'] - a['v_bg']) * 1000 / (b['temperature_c'] - a['temperature_c'])
              for a, b in zip(curve[:-1], curve[1:], strict=True)]
    # Project-value control bounds describe the conducting CTAT branch.
    require(all(row['emitter_current_a'] > 0 and 0 < row['v_bg'] < VDD for row in curve)
            and all(-2.5 <= slope <= -1.5 for slope in slopes),
            'CTAT diode did not conduct with the expected negative slope throughout the sweep')
    require(not voltage_passes(voltage) and not temperature_coefficient_passes(tc)
            and 0.65 <= voltage <= 0.75 and tc is not None and tc >= 2000,
            'Uncompensated CTAT output did not fail the voltage and temperature coefficient checks')
    results[ctat] = {'status': 'REFUSED', 'v_bg_27c': voltage, 'tc_ppm_per_c': tc, 'curve': curve,
                     'failed_checks': ['nominal_voltage', 'temperature_coefficient']}

    disabled = CONTROLS[3]
    startup = run_startup(spice, nominal, control=disabled)
    require(not startup_passes(startup) and startup['max_abs_v_bg'] <= 1e-3
            and startup['peak_startup_current_a'] <= 1e-12, 'Disabled startup did not stay in the zero state')
    results[disabled] = {'status': 'REFUSED', **startup}
    return results

def publish(out, work, receipt):
    """Publish a complete bundle in a single rename into an empty or new directory."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.pnp-bandgap-', dir=out.parent) as staging:
        bundle = Path(staging) / 'bundle'
        bundle.mkdir()
        payload = (json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False) + '\n').encode('utf-8')
        for name, data in ((f'{UNIT}.gds', (work / f'{UNIT}.gds').read_bytes()),
                           (f'{ARRAY}.gds', (work / f'{ARRAY}.gds').read_bytes()), (RECEIPT, payload)):
            with (bundle / name).open('wb') as stream:
                stream.write(data)
                stream.flush()
                os.fchmod(stream.fileno(), 0o644)
                os.fsync(stream.fileno())
        directory = os.open(bundle, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        os.replace(bundle, out)
        parent = os.open(out.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)

def verify(out):
    """Publish both checked GDS layouts and the receipt for the live checks.

    The supply sweep verifies the nominal DC operating points and reports
    finite supply feedthrough as unmodeled.
    """
    out = Path(out)
    with TemporaryDirectory(prefix='pnp-bandgap-') as scratch:
        work = Path(scratch)
        generated, doc = deck(work)
        layouts = {}
        for name, build in ((UNIT, build_pnp_unit), (ARRAY, build_pnp_1to8_common_centroid)):
            gds = work / f'{name}.gds'
            layout = write_round_trip(build(), gds)
            geometry = check_pnp_layout(layout)
            drc = live_drc(generated, doc, gds, work / f'{name}.lyrdb')
            require(drc['non_density_errors'] == 0, f'{name} has non-density DRC errors: {drc["counts"]}')
            layouts[name] = {'exact_gds_round_trip': True, 'geometry': geometry, 'drc': drc}
        fault_gds = work / 'fault.gds'
        write_round_trip(build_pnp_unit(fault=True), fault_gds)
        fault_drc = live_drc(generated, doc, fault_gds, work / 'fault.lyrdb')
        require(fault_drc['non_density_errors'] > 0 and fault_drc['counts'].get('ACTIVE.2', 0) > 0,
                'Planted PNP emitter-to-tap spacing fault was not detected')

        spice = Spice(work)
        temperature = temperature_metrics(temperature_sweep(spice, 'nominal'))
        failures = temperature_failures(temperature)
        require(not failures, f'Bandgap temperature checks failed: {", ".join(failures)}')
        nominal = temperature['v_bg_27c']
        corners = run_corners(spice, nominal)
        routing = emitter_routing_sensitivity(spice, corners['max_v_bg_relative_shift'])
        line = line_metrics(SUPPLIES, [dc_bandgap(spice, f'line_{index}', supply=supply)[0]['v_bg']
                                       for index, supply in enumerate(SUPPLIES)])
        require(line_operating_point_passes(line),
                'Bandgap DC operating point outside nominal voltage band across supplies')
        startup = run_startup(spice, nominal)
        require(startup_passes(startup) and startup['peak_startup_current_a'] > 0
                and startup['final_startup_current_a'] <= 1e-12, 'Bandgap startup failed')

        controls = spice_negative_controls(spice, nominal)
        controls['drc_pnp_fault'] = {'status': 'REFUSED', 'drc': fault_drc}
        receipt = {'schema_version': 1, 'status': 'PASS', 'ngspice_version': spice.version,
                   'pnp_model_provenance': 'project value', 'layouts': layouts, 'temperature': temperature,
                   'resistor_corners': corners, 'emitter_routing_sensitivity': routing,
                   'line_regulation': line, 'startup': startup,
                   'negative_controls': controls}
        publish(out, work, receipt)
        return out / RECEIPT

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--out', type=Path, default=ROOT / 'build/v30-pnp-bandgap',
                        help='new or empty directory for the two GDS files and JSON receipt')
    args = parser.parse_args(argv)
    try:
        verify(args.out)
    except (CLIError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f'PNP bandgap refused: {error}', file=sys.stderr)
        return 1
    print(f'PNP bandgap verified. Receipt at {args.out / RECEIPT}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
