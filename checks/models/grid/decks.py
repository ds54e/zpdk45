# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Project model characterization grid and native ngspice decks (units: um, V, Celsius)."""
from itertools import product
from pathlib import Path
import re
import json

ROOT = Path(__file__).resolve().parents[3]
CORNERS = ('tt', 'ff', 'ss', 'fs', 'sf')
TEMPS = (-40, 27, 125)
GATES = (0.25, 0.5, 0.75, 1.0)
STEP = 0.002
COLUMNS = ('v-sweep', 'v(d)', 'v(g)', 'i(vsn)', 'i(vdn)', 'i(vgn)',
           'i(vss)', 'i(vds)', 'i(vgs)')
ANALYSES = ('op', 'vg_005', 'vg_100', 'vd_025', 'vd_050', 'vd_075', 'vd_100')


def contract(polarity, root=ROOT):
    name = 'nfet_core' if polarity == 'n' else 'pfet_core'
    return json.loads((root/'devices'/(name+'.json')).read_text())


def grid(root=ROOT):
    points = []
    for polarity in ('n', 'p'):
        params = contract(polarity, root)['parameters']
        axes = []
        for key, interior in (('W', (.2, 1, 5)), ('L', (.07, .1, .2, .4, 1, 5))):
            bounds = params[key]
            if bounds['unit'] != 'nm':
                raise ValueError('geometry contract must use nm')
            axes.append((bounds['min']/1000, *interior, bounds['max']/1000))
        points.extend(dict(zip(('w', 'l', 'corner', 'temp', 'polarity'), row))
                      for row in product(*axes, CORNERS, TEMPS, (polarity,)))
    if len(points) != 1200 or len({point_id(p) for p in points}) != 1200:
        raise ValueError('grid must contain 1200 distinct points')
    return points


def point_id(point):
    return '{polarity}-w{w:g}-l{l:g}-{corner}-t{temp:g}'.format(**point)


CONTROL_ELEMENT = 'Bgrid_discontinuity d s I={abs(v(g,s)) > 0.5 ? 1m : 0}\n'


def control_point():
    return dict(w=1, l=.1, corner='ff', temp=27, polarity='n')


def control_card(original):
    """One added element in ff nfet_core_x: a 1 mA step above |Vgs|=0.5 V."""
    corner = re.search(r'(?ms)^\.lib ff\n(.*?)^\.endl ff$', original)
    wrapper = None if corner is None else re.search(
        r'(?ms)^\.subckt nfet_core_x [^\n]+\n.*?(?=^\.ends nfet_core_x$)', corner[1])
    if wrapper is None or 'Bgrid_discontinuity' in original:
        raise ValueError('requires unmodified ff nfet_core_x wrapper')
    insertion = corner.start(1) + wrapper.end()
    return original[:insertion] + CONTROL_ELEMENT + original[insertion:]


TIGHT_OPTIONS = 'reltol=1e-9 abstol=1e-18 vntol=1e-12'


def exchange_control_card(original, resistance_ohm=100000):
    """Build-only ff nMOS copy with a drain series resistor (project control value)."""
    if resistance_ohm not in (1000, 100000):
        raise ValueError('unknown exchange control resistance')
    section = re.search(r'(?ms)^\.lib ff\n(.*?)^\.endl ff$', original)
    if section is None:
        raise ValueError('requires ff section')
    body, count = re.subn(r'(?m)^M1 d g s b (zpdk45_nfet_core .*)$',
                         rf'Rgrid_exchange d grid_internal_d {resistance_ohm:g}\nM1 grid_internal_d g s b \1', section[1])
    if count != 1:
        raise ValueError('requires unmodified ff nMOS channel')
    return original[:section.start(1)] + body + original[section.end(1):]


def deck(point, library='lib', refusal=False, analyses=ANALYSES, tightened=False):
    """Selected analyses and both terminal orientations; default options unless requested."""
    if not analyses or not set(analyses) <= set(ANALYSES):
        raise ValueError('unknown or empty analysis selection')
    sign = 1 if point['polarity'] == 'n' else -1
    device = contract(point['polarity'])
    name = device['spice_model']
    terminals = [t['name'].lower() for t in device['terminals']]
    if set(terminals) != {'d', 'g', 's', 'b'} or len(terminals) != 4:
        raise ValueError('requires a four-terminal transistor contract')
    corner = point['corner']
    card = 'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib'
    lib = Path(library).as_posix()
    if any(c in lib for c in ('"', '\n', '\r')):
        raise ValueError('unsafe library path')
    # The deterministic tt section also exposes the guarded interface.
    instance = 'X'
    model = name + '_x'
    lines = ['* Predictive model grid bench', '.lib "{}/{}" {}'.format(lib, card, corner),
             '.temp {}'.format(point['temp']), 'Vd d 0 {}'.format(sign),
             'Vg g 0 {}'.format(sign)]
    for tag in ('n', 's'):
        for terminal, node in (('d', 'd'), ('g', 'g'), ('s', '0'), ('b', '0')):
            lines.append('V{}{} {} {}{} 0'.format(terminal, tag, node, terminal, tag))
        pins = {t: t+tag for t in terminals}
        if tag == 's':
            pins['d'], pins['s'] = pins['s'], pins['d']
        ordered = ' '.join(pins[t] for t in terminals)
        lines.append('{}{} {} {} w={}u l={}u'.format(instance, tag, ordered, model, point['w'], point['l']))
    if refusal:
        return '\n'.join(lines + ['.op', '.end', ''])
    if tightened:
        lines.append('.options '+TIGHT_OPTIONS)
    lines += ['.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17']
    vectors = 'v(d) v(g) i(vsn) i(vdn) i(vgn) i(vss) i(vds) i(vgs)'
    if 'op' in analyses:
        lines += ['op', 'wrdata op.dat ' + vectors]
    for vds, label in ((0.05, 'vg_005'), (1.0, 'vg_100')):
        if label not in analyses:
            continue
        lines += ['alter Vd = {}'.format(sign*vds)]
        lines += ['dc Vg 0 {} {}'.format(sign, sign*STEP), 'wrdata {}.dat {}'.format(label, vectors)]
    for gate in GATES:
        label = 'vd_{:03d}'.format(round(gate*100))
        if label not in analyses:
            continue
        lines += ['alter Vg = {}'.format(sign*gate), 'dc Vd 0 {} {}'.format(sign, sign*STEP),
                  'wrdata {}.dat {}'.format(label, vectors)]
    return '\n'.join(lines + ['quit', '.endc', '.end', ''])
