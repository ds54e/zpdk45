# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Rebuild local mismatch exclusively from native shipped-card sensitivities.

Sensitivity nodes cover four lengths and all corners. Targets beyond the last
owner evaluation length (400 nm) are explicitly end-clamped, not new targets.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from decimal import Decimal
import hashlib
import json
import math
import re
import statistics as st

from generators.klayout.release import version
from models.mc import local_variation, targets
from models.fit.junction_geometry import instance_terms, DEFAULTS, FORWARD, geometry_guard

ROOT = Path(__file__).resolve().parents[2]
LENGTHS = (50, 120, 400, 1000)
CORNERS = ('tt', 'ss', 'ff', 'fs', 'sf')
S_NAMES = ('S_vv', 'S_vm', 'S_bv', 'S_bm')
SOURCE = 'models/mc/native-sensitivity.json'
WIDTH_SPAN = .20


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(data):
    return json.dumps(data, sort_keys=True, indent=2, allow_nan=False)+'\n'


def load(root=ROOT):
    return json.loads((Path(root)/'models/mc/sensitivity.json').read_text())


def terms(values):
    return [values[0]]+[b-a for a, b in zip(values, values[1:])]


def interpolate(coefficients, length):
    return coefficients[0]+sum(d*min(max(math.log(length/a)/math.log(b/a), 0), 1)
                               for d, a, b in zip(coefficients[1:], LENGTHS, LENGTHS[1:]))


def expr(coefficients):
    return '('+f'{coefficients[0]:.17g}'+''.join(
        f'+({d:.17g})*min(max(ln(max(l,1e-30)/{a}e-9)/ln({b}/{a}),0),1)'
        for d, a, b in zip(coefficients[1:], LENGTHS, LENGTHS[1:]))+')'


def rederive_cross(source):
    """Refuse incomplete, nonfinite or width-dependent calibration inputs."""
    WIDTHS = {int(k): v for k, v in source["widths_nm"].items()}
    rows = source['rows']
    expected = {(c,p,l) for c in CORNERS for p in 'np' for l in LENGTHS}
    if len(rows) != len(expected) or {(r['corner'],r['polarity'],r['length_nm']) for r in rows} != expected:
        raise ValueError('missing_length')
    result = {c: {p: {} for p in 'np'} for c in CORNERS}
    for row in rows:
        gs = row['geometries']
        if sorted(g['width_nm'] for g in gs) != sorted(WIDTHS[row['length_nm']]):
            raise ValueError('missing_width')
        values = {}
        for key in S_NAMES:
            samples = [g['one_sigma'][key] for g in gs]
            if not all(math.isfinite(v) for v in samples):
                raise ValueError('nonfinite_sensitivity')
            mean = st.mean(samples)
            if max(samples)-min(samples) > WIDTH_SPAN*abs(mean):
                raise ValueError('width_spread')
            values[key] = mean
        result[row['corner']][row['polarity']][str(row['length_nm'])] = values
    return result


def ratios(data, p, corner='tt'):
    cs, rs = [], []
    for length in LENGTHS:
        try:
            s = data['cross'][corner][p][str(length)]
            kv, kb = [interpolate(data['diagonal'][corner][p][q], length) for q in ('vt','beta')]
        except KeyError as exc:
            raise ValueError('missing_length') from exc
        if set(s) != set(S_NAMES) or not all(math.isfinite(v) for v in s.values()):
            raise ValueError('nonfinite_sensitivity')
        if kv <= 0 or kb <= 0 or not (abs(abs(s['S_vv'])/kv-1) <= .05 and abs(s['S_bm']/kb-1) <= .05):
            raise ValueError('diagonal_mismatch')
        c = s['S_vm']/s['S_vv']
        denominator = s['S_bm']-s['S_bv']*c
        if denominator == 0:
            raise ValueError('r_range')
        r = s['S_bm']/denominator
        if not math.isfinite(r) or not .8 <= r <= 1.25:
            raise ValueError('r_range')
        cs.append(c)
        rs.append(r)
    return terms(cs), terms(rs)


def validate(data):
    if data['schema'] != 2 or data['lengths_nm'] != list(LENGTHS) or set(data['cross']) != set(CORNERS):
        raise ValueError('missing_length')
    for corner in CORNERS:
        for p in 'np':
            for q in ('vt','beta'):
                values = data['diagonal'][corner][p][q]
                if len(values) != len(LENGTHS) or not all(math.isfinite(v) for v in values):
                    raise ValueError('nonfinite_sensitivity')
            ratios(data, p, corner)


def corner_identity(root):
    """Keep the native receipt pinned to its original electrical bytes.

    Reverse the private-base embedding and exact reviewed numerical allowances.
    Every copy must first equal the pinned project card; all other wrapper
    expressions survive.
    """
    path = Path(root)/'models/lib/zpdk45_corner.lib'
    text = path.read_text()
    if '.model zpdk45_' not in text:
        return sha(path.read_bytes())
    for model in ('nfet_core', 'pfet_core'):
        expected = '\n'.join(embedded_model(root, model))+'\n'
        blocks = re.findall(r'(?m)^\.model zpdk45_'+model+r'\.1 [^\n]+\n(?:\+[^\n]*\n)+',text)
        references = re.findall(r'(?m)^M1 d g s b zpdk45_'+model+r' ', text)
        if (not blocks or len(references) != len(blocks)
                or any(block != expected for block in blocks)):
            raise ValueError('cross_source_identity')
        text = text.replace(expected, '')
        text = text.replace('M1 d g s b zpdk45_'+model+' ', 'M1 d g s b '+model+' ')
    # Reverse only the reviewed count normalization and allowance. A forward
    # round trip prevents raw count uses from hiding in this inverse mapping.
    normalized = text
    text = text.replace('.param nf_count={nint(nf)} m_count={nint(m)}\n', '')
    for key in ('nf', 'm'):
        text = text.replace(f'!(abs({key}-nint({key})) <= 1e-9*max(abs(nint({key})),1))',
                            f'{key} <> floor({key})')
        text = text.replace(key+'_count', key)
    if '_count' in normalized:
        restored = []
        for line in text.splitlines(keepends=True):
            if line.startswith('.subckt '):
                restored += [line, '.param nf_count={nint(nf)} m_count={nint(m)}\n']
                continue
            if line.startswith('.if '):
                if '<> floor(' in line:
                    for key in ('nf', 'm'):
                        line = line.replace(f'{key} <> floor({key})',
                            f'!(abs({key}-nint({key})) <= 1e-9*max(abs(nint({key})),1))')
                else:
                    line = re.sub(r'\b(nf|m)\b', lambda m: m[0]+'_count', line)
            elif line.startswith('M1 '):
                line = line.replace('nf={nf}', 'nf={nf_count}').replace('m={m}', 'm={m_count}')
            restored.append(line)
        if ''.join(restored) != normalized:
            raise ValueError('cross_source_identity')
    # Reverse only the reviewed numerical allowance, retaining receipt checks
    # on every other wrapper byte and on all embedded model parameters.
    for contract in contracts(root)[0]:
        ps = contract['parameters']
        for key, factor in (('L', ''), ('W', '*max(nf,1)')):
            for limit, op, sign in (('min', '<', '-'), ('max', '>', '+')):
                value = str(Decimal(str(ps[key][limit]))*Decimal('1e-9'))
                old = f'{key.lower()} {op} ({value}{factor})'
                text = text.replace(old+f'*(1{sign}1e-12)', old)
    text = text.replace('.options wnflag=1\n', '.lib zpdk45.lib tt\n')
    return sha(text.encode())


def previous_card_identity(root):
    """The retained sensitivity receipt measured the card before geometry.

    Verify the new card first, then remove exactly the generated post-fit
    distances to recover its byte-pinned predecessor. This does not relabel
    historical waveform measurements as measurements of the new geometry.
    """
    from models.corner.loader import CARD_SHA256
    from models.fit.junction_geometry import apply
    text = (Path(root)/'models/lib/zpdk45.lib').read_text()
    if sha(text.encode()) != CARD_SHA256:
        raise ValueError('cross_source_identity')
    for key,value in apply({}, root).items():
        text = text.replace('+ '+key+'='+format(value, '.17g')+'\n', '')
    return sha(text.encode())


def previous_corner_identity(root):
    from models.corner.loader import CARD_SHA256, CALIBRATION_CARD_SHA256, verify_base
    from models.fit.junction_geometry import apply
    path = Path(root)/'models/lib/zpdk45_corner.lib'
    try:
        verify_base(path)
    except ValueError as exc:
        raise ValueError('cross_source_identity') from exc
    text = path.read_text()
    # Reverse exactly the optional interface before checking the historical
    # receipt. Missing or changed guards/defaults must not be hidden here.
    defaults = ' '+DEFAULTS
    guard = '\n'.join(geometry_guard())+'\n'
    if text.count(defaults) != 8 or text.count(guard) != 8:
        raise ValueError('cross_source_identity')
    text = text.replace(defaults, '').replace(guard, '')
    terms = ' '+instance_terms(root, optional=True)
    if text.count(terms) != 8:
        raise ValueError('cross_source_identity')
    text = text.replace(terms, '')
    for key,value in apply({}, root).items():
        text = text.replace('+ '+key+'='+format(value, '.17g')+'\n', '')
    return sha(text.replace(CARD_SHA256, CALIBRATION_CARD_SHA256).encode())


def verify_source(data, root=ROOT):
    blob = (Path(root)/SOURCE).read_bytes()
    source = json.loads(blob)
    if (sha(blob) != data['native_output_sha256'] or
            source['base_card_sha256'] != previous_card_identity(root) or
            source['corner_card_sha256'] != previous_corner_identity(root) or
            rederive_cross(source) != data['cross']):
        raise ValueError('cross_source_identity')
    expected = derive(source, sha(blob))
    if expected != data:
        raise ValueError('diagonal_source_identity')
    validate(data)


def derive(source, digest):
    cross = rederive_cross(source)
    diagonal = {c: {p: {} for p in 'np'} for c in CORNERS}
    for c in CORNERS:
        for p in 'np':
            for q, key in (('vt','S_vv'),('beta','S_bm')):
                values = []
                for l in LENGTHS:
                    row, = [r for r in source['rows'] if (r['corner'],r['polarity'],r['length_nm']) == (c,p,l)]
                    values.append(st.mean(abs(g['two_sigma'][key]) for g in row['geometries']))
                diagonal[c][p][q] = terms(values)
    return dict(schema=2, lengths_nm=list(LENGTHS), cross=cross, diagonal=diagonal,
                native_output_sha256=digest, base_card_sha256=source['base_card_sha256'],
                corner_card_sha256=source['corner_card_sha256'],
                sign_convention='Extracted Vth magnitude for n/p; signed sensitivities; magnitude diagonal comparison.')


def target_value(target_map, p, length, q):
    values = target_map[p]
    nodes = tuple(sorted(values))
    if length <= nodes[0]:
        return values[nodes[0]][q]
    for a,b in zip(nodes,nodes[1:]):
        if length <= b:
            t = math.log(length/a)/math.log(b/a)
            return values[a][q]+t*(values[b][q]-values[a][q])
    return values[nodes[-1]][q]


def sigmas(data, target_map, p, corner='tt', *, av_factor=1, abeta_divisor=1):
    area = 'sqrt(2*max(w,1e-30)*max(l,1e-30))'
    av, ab = [expr(terms([target_value(target_map,p,l,q)*scale for l in LENGTHS]))
              for q,scale in (('vt',1e-9*av_factor),('beta',1e-8/abeta_divisor))]
    kv,kb = [expr(data['diagonal'][corner][p][q]) for q in ('vt','beta')]
    return f'({av}/(abs({kv})*{area}))', f'({ab}/({kb}*{area}))'


def contracts(root):
    result = [json.loads((Path(root)/f'devices/{p}fet_core.json').read_text()) for p in 'np']
    rules = json.loads((Path(root)/'tech/rules.json').read_text())
    def find(value):
        if isinstance(value,dict):
            if value.get('id') == 'GRID.1':
                yield value
            else:
                for child in value.values():
                    yield from find(child)
        elif isinstance(value,list):
            for child in value:
                yield from find(child)
    grid, = find(rules)
    if grid['unit'] != 'pm':
        raise ValueError('grid_unit')
    return result,grid['value']*1e-12


def wrapper_header(contract, *, kit_version=None):
    ps = contract['parameters']
    w, l = (-1, -1) if kit_version is not None and kit_version >= (6, 0) else (
        Decimal(str(ps['W']['min'])) * Decimal('1e-9'),
        Decimal(str(ps['L']['min'])) * Decimal('1e-9'))
    terminals = ' '.join(t['name'].lower() for t in contract['terminals'])
    return f".subckt {contract['spice_model']}_x {terminals} w={w} l={l} nf=1 m=1 {DEFAULTS}"


def refusals(contract, grid):
    ps = contract['parameters']
    si = lambda k,limit: str(Decimal(str(ps[k][limit]))*Decimal('1e-9'))
    guards = [('l_below_min',f"l < {si('L','min')}*(1-1e-12)"),('l_above_max',f"l > {si('L','max')}*(1+1e-12)"),
              ('wf_below_min',f"w < ({si('W','min')}*max(nf_count,1))*(1-1e-12)"),
              ('wf_above_max',f"w > ({si('W','max')}*max(nf_count,1))*(1+1e-12)")]
    for k in ('nf','m'):
        guards += [(k+'_below_min',f"{k}_count < {ps[k.upper()]['min']}"),
                   (k+'_above_max',f"{k}_count > {ps[k.upper()]['max']}"),
                   (k+'_not_integer',f'!(abs({k}-nint({k})) <= 1e-9*max(abs(nint({k})),1))')]
    guards += [('wf_off_grid',f'abs((w/max(nf_count,1))/{grid:.17g}-nint((w/max(nf_count,1))/{grid:.17g})) > 1e-6'),
               ('l_off_grid',f'abs(l/{grid:.17g}-nint(l/{grid:.17g})) > 1e-6')]
    return [line for name,condition in guards for line in
            (f'.if ({condition})',f'Mref_{name} d g s b zpdk45_refuse_{name} w=1u l=1u','.endif')]


def offsets(root=ROOT):
    text = (Path(root)/'models/lib/zpdk45_corner.lib').read_text()
    result = {'tt': {p:0. for p in 'np'}}
    for c in CORNERS[1:]:
        section = text.split('.lib '+c+'\n')[1].split('.endl '+c)[0]
        result[c] = {}
        for p in 'np':
            matches = re.findall(rf'^M1 .*? zpdk45_{p}fet_core .*?delvto=([-+.0-9eE]+)$',section,re.M)
            if len(matches) != 1:
                raise ValueError('corner_offset')
            result[c][p] = float(matches[0])
    return result


def embedded_model(root, model):
    """Mechanical private copy of the pinned project card."""
    data = (Path(root)/'models/lib/zpdk45.lib').read_bytes()
    if sha(data) != '9e7e16aa58d81e2e14ff000e51615f347fa624a06d95f40aa2ea86f0966955b7':
        raise ValueError('shipped_card_identity')
    name = model.encode()+b'.1'
    block, = re.findall(rb'(?m)^\.model '+re.escape(name)+rb' [^\n]+\n(?:\+[^\n]*\n)+',data)
    return block.replace(name,b'zpdk45_'+name,1).decode().rstrip('\n').splitlines()


def render(mode='fix',root=ROOT,data=None,*,zero_v=False,independent=False,
           double_c=False,deterministic=False,shared_cell=True,av_factor=1,kit_version=None):
    if mode != 'fix' or not shared_cell:
        raise ValueError('render_mode')
    data = load(root) if data is None else data
    validate(data)
    target_map = targets.load(root)
    devices,grid = contracts(root)
    shifts = offsets(root)
    lines = ['* Predictive local mismatch; statistical accuracy is not yet verified.',
             '* L50/120/400/1000 nm sensitivity nodes; interpolation and end clamping are not yet validated.',
             '* W is total SPICE width; contract W=W/NF; independent M copies; 27 C.',
             '* base-card-sha256: '+sha((Path(root)/'models/lib/zpdk45.lib').read_bytes()),
             '* sensitivity-sha256: '+sha(encoded(data).encode())]
    abeta_divisor = 1
    if kit_version is not None and kit_version >= (6, 0):
        abeta_divisor = local_variation.V60_ABETA_DIVISOR
        lines.append('* Release 6.0 A_beta calibration (Table 1 / 10 per docs/decisions.md).')
    for section in ('tt',)+tuple(c+'_mc' for c in CORNERS):
        c = 'tt' if section == 'tt' else section[:-3]
        lines += ['.lib '+section, '.options wnflag=1']
        if section != 'tt':
            # Recognise the private name during nested expansion. With no bin
            # limits, only a literal .0 name could bind the placeholder; no kit
            # device uses it. Wrapper devices bind the enclosing .1 model.
            lines += [f'.model zpdk45_{p}fet_core.0 {p}mos level=54 version=4.8' for p in 'np']
        for p,contract in zip('np',devices):
            model = contract['spice_model']
            lines += [wrapper_header(contract, kit_version=kit_version)
                      + (' z=0' if deterministic and section!='tt' else '')]
            lines += ['.param nf_count={nint(nf)} m_count={nint(m)}']
            lines += embedded_model(root, model)
            lines += refusals(contract,grid)
            lines += geometry_guard()
            shift = shifts[c][p]
            if section == 'tt':
                lines += [f'M1 d g s b zpdk45_{model} w={{w}} l={{l}} nf={{nf_count}} m={{m_count}} {instance_terms(root, optional=True)}']
            else:
                sv,sm = sigmas(data,target_map,p,c,av_factor=av_factor,abeta_divisor=abeta_divisor)
                ce,rr = [expr(v) for v in ratios(data,p,c)]
                if double_c:
                    ce = f'(2*{ce})'
                lines += [wrapper_header(contract).replace(model+'_x','zpdk45_mc_copy')+' z=0']
                z = 'agauss(0,1,1)' if independent else 'z'
                g = '0' if deterministic or zero_v else f'agauss(0,{sv},1)'
                dv = f'({shift:.17g})+{g}-{ce}*{rr}*{sm}*{z}'
                lines += [f'Mc1 d g s b zpdk45_{model} w={{w}} l={{l}} nf={{nf}} m=1 '
                          f'{instance_terms(root, nf="nf", optional=True)} delvto={{{dv}}} mulu0={{exp({rr}*{sm}*z)}}','.ends zpdk45_mc_copy']
                for k in range(1,contract['parameters']['M']['max']+1):
                    if k>1:
                        lines += [f'.if (m_count >= {k})']
                    z = 'z' if deterministic else 'agauss(0,1,1)'
                    lines += [f'Xc{k} d g s b zpdk45_mc_copy w={{w}} l={{l}} nf={{nf_count}} {FORWARD} z={{{z}}}']
                    if k>1:
                        lines += ['.endif']
            lines += ['.ends '+model+'_x']
        lines += ['.endl '+section]
    return '\n'.join(lines)+'\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--kit-version', help='kit release in major.minor form')
    args = parser.parse_args()
    selected = version(args.kit_version)
    if args.kit_version is not None and selected is None:
        parser.error('--kit-version requires a major.minor release')
    data = load()
    verify_source(data)
    args.out.write_text(render(data=data, kit_version=selected))


if __name__ == '__main__':
    main()
