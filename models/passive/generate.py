# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""First-order passive and inductor libraries from device contracts and stack data."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()


import argparse
from fractions import Fraction
from functools import cached_property
import json
import math
import re

from generators.pcells.inductor import ind_spiral
from generators.pex import corners
from models.passive.geometry import Geometry
from models.passive.inductor import body_lines as inductor_body

ROOT = Path(__file__).resolve().parents[2]
SPIRAL_RC = 'libs.tech/pex/spiral-rc.lib'
EPS0 = 8.8541878128e-12  # Same SI vacuum permittivity as generators/pex/rules.py.
PASSIVE_DEVICES = ('res_poly', 'cap_mom', 'dio_np', 'dio_pn')
DEVICES = (*PASSIVE_DEVICES, 'ind_spiral')
# Project values: no admitted temperature/corner source (recorded method).
TC1 = 0.001  # /degC, whole two-terminal resistance.
TC2 = 0.000001  # /degC^2.
RES_CORNERS = {'typ': 1.0, 'high': 1.1, 'low': 0.9}
REFERENCE_C = 27  # Existing library nominal temperature.
# Only drain junction fields are consumed. Source fields are deliberately not
# averaged: the P-03/04 target observables and a gate-free diode use the drain/STI.
JUNCTION_KEYS = {'tnom', 'cjd', 'cjswd', 'jsd', 'jswd', 'njd', 'pbd',
                 'pbswd', 'mjd', 'mjswd', 'xtid'}


def junctions(path):
    lines = []
    for line in Path(path).read_text().splitlines():
        code = re.split(r'\$|;|//', line, maxsplit=1)[0].strip()
        if code and not code.startswith('*'):
            lines.append(code)
    out = {}
    cards = re.finditer(r'(?im)^\.model[ \t]+(nfet_core\.1|pfet_core\.1)'
                        r'[ \t]+[^\s(]+([^\n]*(?:\n(?:\+[^\n]*|\)))*)', '\n'.join(lines))
    for card in cards:
        name = card[1].lower()
        block = card[2].replace('\n+', '\n').lstrip()
        if not block.startswith('('):
            raise ValueError(f'{name}: missing junction model parameter block')
        depth = 1
        for end, char in enumerate(block[1:], 1):
            if char == '(':
                depth += 1
            elif char == ')':
                depth -= 1
                if depth == 0:
                    break
        else:
            raise ValueError(f'{name}: unbalanced junction model parameter block')
        fields = {k.lower(): float(v) for k, v in
                  re.findall(r'(?i)\b(' + '|'.join(sorted(JUNCTION_KEYS)) +
                             r')\s*=\s*([^\s)]+)', block[1:end])}
        if not {'tnom', 'cjd', 'cjswd'} <= fields.keys():
            raise ValueError(f'{name}: missing explicit junction capacitance/tnom')
        if any(not math.isfinite(v) or v < 0 or (v == 0 and k not in ('jsd', 'jswd'))
               for k, v in fields.items()):
            raise ValueError(f'{name}: invalid junction quantity')
        out['dio_np' if name.startswith('nfet') else 'dio_pn'] = fields
    if set(out) != {'dio_np', 'dio_pn'}:
        raise ValueError('missing tt junction model')
    return out


class Inputs:
    """Electrical inputs in nm; Geometry resolves device contracts and technology data."""

    def __init__(self, root=ROOT):
        self.root = Path(root)
        self.contracts = {n: json.loads((self.root / f'devices/{n}.json').read_text())
                          for n in DEVICES}
        self.geometry = Geometry(self.root)
        self.stack = {r['name']: r for r in
                      json.loads((self.root / 'tech/stack.json').read_text())['rows']}
        self.junctions = junctions(self.root / 'models/lib/zpdk45.lib')

    @cached_property
    def spiral_lines(self):
        return inductor_body(self)

    def rule(self, name):
        return self.geometry.rule(name)

    def value(self, kind, layer, relative_to=None):
        return self.geometry.value(kind, layer, relative_to)

    def quantity(self, row, key):
        label = f'{row}.{key}'
        field = self.stack[row].get(key)
        if (not isinstance(field, dict) or field.get('provenance', {}).get('class') == 'MISSING'
                or isinstance(field.get('value'), bool) or
                not isinstance(field.get('value'), (int, float)) or
                not math.isfinite(field['value']) or field['value'] <= 0):
            raise ValueError(f'missing or invalid {label}')
        return field['value']

    def mom_plan(self, bottom, top):
        return self.geometry.mom_plan(bottom, top)

    def bounds(self, name, selection=None):
        return {p: {k: self.geometry.resolve(spec[k], selection) for k in ('min', 'max', 'grid')}
                for p, spec in self.contracts[name]['parameters'].items() if spec['type'] != 'enum'}

    def validate(self, name, params):
        contract = self.contracts[name]
        if set(params) != set(contract['parameters']):
            raise ValueError('supply exactly the declared parameters')
        selection = None
        if name == 'cap_mom':
            bottom, top = params['bottom'], params['top']
            if (type(bottom) is not str or bottom not in contract['connections'] or
                    isinstance(top, bool) or not isinstance(top, (int, Fraction)) or
                    top not in contract['connections'][bottom]):
                raise ValueError('unsupported MOM bottom/top connection')
            top = int(top)
            selection = bottom, top
            params = {**params, 'top': top}
        bounds = self.bounds(name, selection)
        for p, spec in contract['parameters'].items():
            v = params[p]
            if spec['type'] == 'enum':
                if type(v) is not str or v not in spec['values']:
                    raise ValueError(f'invalid {p}')
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float, Fraction)):
                raise ValueError(f'invalid numeric {p}')
            try:
                number = Fraction(str(v))
            except (ValueError, ZeroDivisionError):
                raise ValueError(f'invalid numeric {p}') from None
            b = bounds[p]
            if (not b['min'] <= number <= b['max'] or number % b['grid'] or
                    (spec['type'] == 'integer' and number.denominator != 1)):
                raise ValueError(f'{p} outside contract range/grid')
        if name == 'ind_spiral':
            ind_spiral(root=self.root, **params)
        return params

    def resistance(self, **params):
        p = self.validate('res_poly', params)
        return self.quantity('poly', 'sheet_res_ohm_sq') * p['L']/p['W'] + 2*self.quantity('poly_dielectric', 'via_res_ohm')

    def capacitance(self, **params):
        # Schematic bench metadata represents numeric geometry as floats.
        top = params.get('top')
        if isinstance(top, float) and top.is_integer():
            params['top'] = int(top)
        p = self.validate('cap_mom', params)
        layers, gap = self.mom_plan(p['bottom'], p['top'])
        coefficient = sum(EPS0*self.quantity(l, 'eps_r')*self.quantity(l, 'thickness_nm') /
                          float(self.value('space', l))*1e-9 for l in layers)
        return coefficient * (p['fingers']-1) * float(p['L']-gap)


def fmt(value):
    return format(float(value), '.17g')


def guard(bounds):
    terms = []
    for p, b in bounds.items():
        terms += [f'{p} >= {fmt(b["min"])}*(1-1e-12)', f'{p} <= {fmt(b["max"])}*(1+1e-12)',
                  f'abs({p}/{fmt(b["grid"])}-floor({p}/{fmt(b["grid"])}+0.5)) < 1e-8']
    return ' && '.join(f'({v})' for v in terms)


def refusal(condition):
    # Numparam resolves this after instance parameter substitution. ngspice's
    # .if preprocessing happens too early for instance-dependent guards.
    return [f'.param _contract_ok={{({condition}) ? 1 : sqrt(-1)}}']


def project_value_note():
    return (f'res_poly project value: TC1={TC1:g} /degC, TC2={TC2:g} /degC^2; '
            + ', '.join(f'{s} R{REFERENCE_C:g} multiplier={v:g}' for s, v in RES_CORNERS.items())
            + '. R(T)=multiplier*(Rs*L/W+2*Rcontact)*(1+TC1*dT+TC2*dT^2), '
            + f'dT=T-{REFERENCE_C} degC. These are predictive project values; '
            + 'diodes and MOM are identical across sections.')


def subcircuit_header(data, name):
    contract = data.contracts[name]
    terminals = ' '.join(t['name'] for t in contract['terminals'])
    parameters = ' '.join(f'{p}=-1' for p in contract['parameters'])
    return f'.subckt {name} {terminals} params: {parameters}'


def diode_lines(data, name, *, match_mos):
    bounds = data.bounds(name)
    condition = guard(bounds)
    if match_mos:
        swapped = {'W': bounds['L'], 'L': bounds['W']}
        condition = f'({condition}) || ({guard(swapped)})'
    j = data.junctions[name]
    # BSIM4 drain defaults where the sparse tt card omits fields.
    # A gate-free perimeter is entirely STI.
    mappings = {'is': ('jsd', 1e-4), 'jsw': ('jswd', 0), 'n': ('njd', 1),
                'cjo': ('cjd', None), 'cjsw': ('cjswd', None),
                'vj': ('pbd', 1), 'php': ('pbswd', 1),
                'm': ('mjd', .5), 'mjsw': ('mjswd', .33),
                'xti': ('xtid', 3), 'tnom': ('tnom', None)}
    if match_mos:
        fields = ' '.join(f'{source}={fmt(j.get(source, default))}'
                          for source, default in mappings.values())
        kind, drain, bulk = ('nmos', 'K', 'A') if name == 'dio_np' else ('pmos', 'A', 'K')
        # D=G=S makes Vds and Vgs zero. Turn off channel charge, gate leakage and
        # overlap, and zero the unused source and drain gate-edge junctions.
        return refusal(condition) + [
            f'M_junction {drain} {drain} {drain} {bulk} junction W=1u L=1u '
            'ad={_contract_ok*W*L*1e-18} pd={2*(W+L)*1e-9} as=0 ps=0',
            f'.model junction {kind} level=54 version=4.8 diomod=1 permod=0 xpart=-1 '
            'igcmod=0 igbmod=0 cgso=0 cgdo=0 cgbo=0 cf=0 jss=0 jsws=0 jswgs=0 '
            f'cjs=0 cjsws=0 cjswgs=0 jswgd=0 cjswgd=0 {fields}',
        ]
    fields = ' '.join(f'{key}={fmt(j.get(source, default))}'
                      for key, (source, default) in mappings.items())
    # D uses area in m^2 and perimeter in m. Its IS is a density.
    return refusal(condition) + [
        'D_junction A K junction area={_contract_ok*W*L*1e-18} pj={2*(W+L)*1e-9}',
        f'.model junction D level=3 {fields}',
    ]


def render_section(data, section, *, kit_version=None):
    match_mos = kit_version is not None and kit_version >= (6, 0)
    lines = [f'.lib {section}']
    for name in PASSIVE_DEVICES:
        c = data.contracts[name]
        lines.append(subcircuit_header(data, name))
        if name == 'cap_mom':
            selections = []
            coefficients, gaps = [], []
            for bottom, tops in c['connections'].items():
                for top in tops:
                    choose = f'(bottom == {int(bottom[5:])}) && (top == {top})'
                    selections.append(f'(({choose}) && ({guard(data.bounds(name, (bottom, top)))}))')
                    layers, gap = data.mom_plan(bottom, top)
                    coefficient = sum(EPS0*data.quantity(l, 'eps_r')*data.quantity(l, 'thickness_nm') /
                                      float(data.value('space', l))*1e-9 for l in layers)
                    coefficients.append(f'({choose}) ? {fmt(coefficient)} : ')
                    gaps.append(f'({choose}) ? {fmt(gap)} : ')
            lines += refusal(' || '.join(selections))
            lines += ['.param _coefficient={' + ''.join(coefficients) + '0}',
                      '.param _gap={' + ''.join(gaps) + '0}',
                      'C_body A B {_contract_ok*_coefficient*(fingers-1)*(L-_gap)}']
        elif name == 'res_poly':
            lines += refusal(guard(data.bounds(name)))
            rs = data.quantity('poly', 'sheet_res_ohm_sq')
            head = 2*data.quantity('poly_dielectric', 'via_res_ohm')
            lines += [f'R_body A B body r={{_contract_ok*{fmt(RES_CORNERS[section])}*({fmt(rs)}*L/W+{fmt(head)})}}',
                      f'.model body R (tc1={fmt(TC1)} tc2={fmt(TC2)} tnom={REFERENCE_C})']
        else:
            lines += diode_lines(data, name, match_mos=match_mos)
        lines += [f'.ends {name}']
    lines += [f'.endl {section}', '']
    return '\n'.join(lines)


def render(root=ROOT, *, kit_version=None):
    data = Inputs(root)
    header = ['* Generated by python3 -m models.passive.generate; do not edit.',
              '* Predictive first-order values; docs/decisions.md. Geometry parameters in nm.',
              '* MOM bottom is a numeric metal index (1 means metal1). All parameters required.',
              '* ' + project_value_note()]
    return '\n'.join(header) + '\n' + ''.join(
        render_section(data, s, kit_version=kit_version) for s in RES_CORNERS)


def render_inductor(root=ROOT):
    data = Inputs(root)
    header = ['* Generated by python3 -m models.passive.generate; do not edit.',
              '* Predictive nominal spiral inductor. Geometry parameters in nm.',
              '* The model is identical in every section. All parameters required.']
    body = [subcircuit_header(data, 'ind_spiral'), *data.spiral_lines, '.ends ind_spiral']
    return '\n'.join(header + [line for section in RES_CORNERS
                              for line in [f'.lib {section}', *body, f'.endl {section}']] + [''])


def render_spiral_rc_section(data, corner):
    return [f'.lib {corner.selector}', subcircuit_header(data, 'ind_spiral'),
            *inductor_body(data, corner), '.ends ind_spiral', f'.endl {corner.selector}']


def render_spiral_rc(root=ROOT):
    source = Path(root)/'tech'/corners.FILENAME
    rows = corners.parse_corners(source.read_bytes(), source)
    data = Inputs(root)
    lines = ['* Generated by the kit builder; do not edit.',
             '* Predictive isolated spiral at the 27 C wire corners; docs/decisions.md.',
             '* Select one section in place of zpdk45_inductor.lib. All parameters required.']
    for selector in ('low', 'typ', 'high'):
        lines.extend(render_spiral_rc_section(data, rows[selector]))
    return '\n'.join([*lines, ''])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--output', type=Path, default=ROOT / 'models/lib/zpdk45_passive.lib')
    parser.add_argument('--inductor-output', type=Path,
                        help='defaults to zpdk45_inductor.lib beside the passive output')
    args = parser.parse_args()
    inductor_output = args.inductor_output or args.output.with_name('zpdk45_inductor.lib')
    if inductor_output.resolve() == args.output.resolve():
        parser.error('passive and inductor libraries need different output paths')
    passive_text = render(args.root)
    inductor_text = render_inductor(args.root)
    inductor_output.write_text(inductor_text)
    args.output.write_text(passive_text)


if __name__ == '__main__':
    main()
