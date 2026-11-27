# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Single device-range declaration and physically bounded fit coordinates."""
from pathlib import Path
import json
import re
import math
from decimal import Decimal
from functools import cache
from numbers import Real

ROOT = Path(__file__).resolve().parents[2]

def _spice_range(parameters):
    return {dimension.lower()+bound: float(Decimal(str(parameters[dimension][bound]))*Decimal('1e-9'))
            for dimension in ('L','W') for bound in ('min','max')}

def device_range():
    devices = [json.loads((ROOT/'devices'/name).read_text())['parameters']
               for name in ('nfet_core.json','pfet_core.json')]
    result = [_spice_range(parameters) for parameters in devices]
    if result[0] != result[1]:
        raise ValueError('core MOS ranges differ')
    return result[0]

RANGE = device_range()
TEMPERATURES = (-40, 0, 27, 85, 125)
LENGTHS = (0.05e-6, 1e-6, 2e-6, 10e-6)
EPS0 = 8.8541878128e-12
# Owner-approved recorded method mapping: G-01 physical equivalent; BSIM4 default relation.
FIX_OXIDE_RELATION = True

def target_rows(polarity):
    return json.loads((ROOT/'models/targets'/('nmos.json' if polarity=='n' else 'pmos.json')).read_text())

def fixed_inputs(polarity):
    rows={r['id']:r for r in target_rows(polarity)}
    thickness=rows['G-01']['value']['centre']/1e9
    permittivity=float(re.match(r'([0-9.]+)',rows['G-03']['condition'])[1])
    values={'toxe':thickness,'epsrox':permittivity}
    if FIX_OXIDE_RELATION: values.update(toxp=thickness,toxm=thickness)
    return values

@cache
def _svt_inputs():
    return {p:fixed_inputs(p) for p in ('n','p')}


def __getattr__(name):
    # Preserve the legacy dict API without opening electrical inputs on import.
    if name == 'FIXED_INPUTS':
        return _svt_inputs()
    raise AttributeError(name)

OWNER_OXIDE_DECISION = (
    'The base start method fixes TOXP and TOXM to TOXE at 1.5 nm and EPSROX to 3.9. '
    'Gate depletion and charge-centroid parameters remain free. '
    'The shipped physical-oxide adapter subsequently frees TOXE while preserving TOXP.')

OXIDE_MAPPING_LIMITATION = (
    'U2 maps EOT to TOXE, while BSIM4 TOXE denotes electrical oxide thickness. '
    'This unit consistently uses TOXP = TOXE. If Ion or gate-current rows fail, '
    'this mapping is a candidate cause, not an established diagnosis.')
OXIDE_MAPPING_REASON = (
    'Owner approved: G-01 is defined as physical-oxide-equivalent thickness; '
    'BSIM4 TOXP and TOXM default to TOXE; fix all three to G-01 and EPSROX to G-03 silica condition.')
G02_FREE_CONTROLS = {
    'ngate':'poly-gate depletion; retained baseline free coordinate',
    'moin':'gate-bias-dependent surface potential in inversion charge/centroid C-V treatment; added under recorded method, author knowledge',
}
DETERMINED_ROWS = ('G-01','G-03')

def validate_fixed(polarity, parameters, free=(), require=True):
    fixed = _svt_inputs()[polarity]
    overlap=set(free)&set(fixed)
    if overlap: raise ValueError('G-01 fixed inputs in free set: '+','.join(sorted(overlap)))
    for key,value in fixed.items():
        if (require or key in parameters) and parameters.get(key)!=value:
            raise ValueError('G-01 fixed input differs: '+key)

def input_audit(polarity):
    mappings={'G-01':list(_svt_inputs()[polarity]),'P-02':['cgso','cgdo'],
              'P-03':['cjs','cjd'],'P-04':['cjsws','cjswd'],'P-05':['cjswgs','cjswgd']}
    return [{'polarity':polarity,'id':r['id'],'exact':bool(r['tolerance'].get('exact')),
             'mapping':mappings.get(r['id'],mappings.get(r['id'][2:],[])),
             'fixed':bool(r['tolerance'].get('exact'))}
            for r in target_rows(polarity) if r['tolerance'].get('exact') or
            r['tolerance']['kind']=='input' or r['tolerance'].get('input')]

# Project-value search bounds unless a target is cited.
# Each tuple: lower, upper, coordinate transform, physical reason for bounds.
BOUNDS = {
 'lint': (0, 8e-9, 'linear', 'drawn to physical gate reduction below minimum L/2'),
 'ndep': (1e16, 5e18, 'log', 'bulk channel doping in cm^-3'),
 'ngate': (1e19, 5e20, 'log', 'degenerately doped poly gate in cm^-3; free G-02 poly-depletion control'),
 'moin': (5, 25, 'linear', 'G-02 inversion charge/centroid surface-potential coefficient; positive order-ten electrostatic search bracket, author knowledge; not a sourced process value or proven physical limit'),
 'xj': (5e-9, 150e-9, 'log', 'shallow bulk source/drain junction'),
 'vth0': (0.05, 1.2, 'linear', 'magnitude of zero-bias threshold'),
 'k1': (0.01, 1.5, 'linear', 'bulk body effect'),
 'k2': (-0.3, 0.3, 'linear', 'second-order body effect correction'),
 'u0': (0.002, 0.15, 'log', 'low-field mobility in m^2/Vs'),
 'ua': (0, 1e-8, 'linear', 'vertical-field mobility degradation'),
 'ub': (0, 1e-17, 'linear', 'quadratic mobility degradation'),
 'uc': (-1e-9, 1e-9, 'linear', 'body-bias mobility correction'),
 'vsat': (2e4, 1.6e5, 'linear', 'electron injection ceiling; holes capped separately'),
 'rdsw': (0, 1000, 'linear', 'nonnegative width-normalized parasitic resistance'),
 'prwg': (-0.1, 2, 'linear', 'gate dependence of parasitic resistance'),
 'dvt0': (0, 10, 'linear', 'short-channel charge-sharing strength'),
 'dvt1': (0.01, 3, 'linear', 'short-channel characteristic length'),
 'dvt2': (-0.3, 0.3, 'linear', 'body dependence of short-channel effect'),
 'eta0': (0, 1, 'linear', 'drain-induced barrier modulation'),
 'etab': (-0.5, 0.5, 'linear', 'body dependence of barrier modulation'),
 'voff': (-0.4, 0.2, 'linear', 'moderate-inversion offset'),
 'nfactor': (0.3, 5, 'linear', 'subthreshold ideality correction'),
 'cdsc': (0, 0.01, 'linear', 'drain/source to channel capacitive coupling'),
 'pclm': (0.01, 10, 'linear', 'channel-length modulation'),
 'pdiblc1': (0, 2, 'linear', 'output resistance barrier coupling'),
 'pdiblc2': (0, 0.1, 'linear', 'long-channel barrier coupling'),
 'ute': (-3, -0.1, 'linear', 'phonon mobility temperature exponent'),
 'kt1': (-0.5, -0.001, 'linear', 'threshold decreases with temperature'),
 'kt1l': (-1e-7, 1e-7, 'linear', 'length-dependent thermal threshold shift'),
 'kt2': (-0.1, 0.1, 'linear', 'body-dependent thermal threshold shift'),
 'cgso': (1e-12, 5e-10, 'log', 'nonnegative source-edge capacitance per width'),
 'cgdo': (1e-12, 5e-10, 'log', 'nonnegative drain-edge capacitance per width'),
 'cjs': (1e-4, 5e-3, 'log', 'source area junction capacitance density'),
 'cjd': (1e-4, 5e-3, 'log', 'drain area junction capacitance density'),
 'cjsws': (1e-12, 5e-10, 'log', 'source isolation sidewall capacitance'),
 'cjswd': (1e-12, 5e-10, 'log', 'drain isolation sidewall capacitance'),
 'cjswgs': (1e-12, 1e-9, 'log', 'source gate-facing sidewall capacitance'),
 'cjswgd': (1e-12, 1e-9, 'log', 'drain gate-facing sidewall capacitance'),
 'kf': (1e-32, 1e-18, 'log', 'nonnegative simple flicker-noise amplitude'),
 'af': (0.3, 3, 'linear', 'current-power exponent; measured spectral exponent is ef'),
 'ef': (0.5, 1.5, 'linear', 'flicker frequency exponent'),
 'aigc': (0.001, 0.1, 'log', 'positive gate-channel tunnelling prefactor'),
 'bigc': (0.0001, 0.01, 'log', 'positive tunnelling barrier correction'),
 'cigc': (0.001, 0.2, 'log', 'positive gate-channel barrier coefficient'),
 'pigcd': (0.1, 10, 'log', 'finite gate-current source/drain partition'),
}


def bounds(polarity):
    result = {k:v for k,v in BOUNDS.items() if k not in _svt_inputs()[polarity]}
    validate_fixed(polarity, {}, result, require=False)
    if polarity == 'p':
        result['vsat'] = (2e4, 1e5, 'linear', 'hole thermal injection ceiling')
    return result


def flavour(polarity):
    """Only flavour-derived departures from the simulator-default baseline."""
    cj = 1.2e-3 if polarity == 'n' else 1.1e-3
    return {
      'lint': (3.75e-9, 'flavour: 50 nm drawn becomes 42.5 nm physical'),
      'ndep': (1e18, 'U2 section 3.3: bulk SS and threshold imply heavily doped channel'),
      'ngate': (1e20, 'U2 section 3.3: degenerately doped poly with finite depletion'),
      'xj': (20e-9, 'flavour: shallow junction, below the drawn short gate length'),
      'cgso': (1e-10, 'P-02: 0.10 fF/um starting source overlap'),
      'cgdo': (1e-10, 'P-02: 0.10 fF/um starting drain overlap'),
      'cjs': (cj, 'P-03: zero-bias junction capacitance input'),
      'cjd': (cj, 'P-03: zero-bias junction capacitance input'),
      'cjsws': (8e-11, 'P-04: 0.08 fF/um isolation sidewall input'),
      'cjswd': (8e-11, 'P-04: 0.08 fF/um isolation sidewall input'),
      'cjswgs': (2e-10, 'P-05: 0.20 fF/um gate-edge sidewall input'),
      'cjswgd': (2e-10, 'P-05: 0.20 fF/um gate-edge sidewall input'),
      'igcmod': (1, 'U2 section 3.3: gate-to-channel tunnelling enabled'),
      'igbmod': (1, 'U2 section 3.3: gate-to-body tunnelling enabled'),
      'fnoimod': (0, 'U2 section 2.8.5: choose current-power flicker form'),
    }


def spice_number(value):
    """Explicit round-trip real format, independent of scalar repr implementations."""
    if isinstance(value,bool) or not isinstance(value,Real):
        raise ValueError('SPICE parameter must be a finite real scalar')
    try:converted=float(value)
    except (ValueError,OverflowError) as exc:raise ValueError('SPICE parameter must be finite') from exc
    if not math.isfinite(converted):raise ValueError('SPICE parameter must be finite')
    return format(converted,'.17g')


@cache
def _hvt_contracts(root):
    from generators.pcells.contracts import load_contracts
    return load_contracts(root)


def model_spec(polarity, option='svt'):
    """Select the public SPICE name and bin limits together."""
    if polarity not in ('n', 'p'):
        raise ValueError(f'unknown polarity {polarity}')
    if option == 'svt':
        return polarity + 'fet_core', RANGE
    if option != 'hvt':
        raise ValueError(f'unknown threshold option {option}')
    contract = _hvt_contracts(ROOT)[polarity + 'fet_hvt']
    if contract['threshold'] != option or contract['core'] != polarity + 'fet_core':
        raise ValueError('HVT contract polarity or threshold differs')
    return contract['spice_model'], _spice_range(contract['parameters'])


def model(polarity, parameters, binned=True, *, check_fixed=False, option='svt'):
    name, limits = model_spec(polarity, option)
    if check_fixed:
        if option != 'svt':
            raise ValueError('legacy fixed inputs require SVT')
        validate_fixed(polarity, parameters)
    if binned:
        name += '.1'
    values = {'level': 54, 'version': 4.8, 'tnom': 27, **parameters}
    if binned:
        values.update(limits)
        values['binunit'] = 1
    tokens={key:spice_number(value) for key,value in values.items()}
    # BSIM VERSION is a structural identifier: preserve its pinned spelling.
    if values['version']==4.8:tokens['version']='4.8'
    return '.model ' + name + ' ' + polarity + 'mos (\n' + '\n'.join(
        '+ ' + key + '=' + value for key, value in tokens.items()) + '\n+ )\n'


def _width_option():
    """Require explicit per-finger contracts before emitting a library."""
    required = {'nfet_core', 'pfet_core'}
    seen = set()
    for path in sorted((ROOT / 'devices').glob('*.json')):
        contract = json.loads(path.read_text())
        if path.stem in required:
            value = contract.get('width_semantics')
            if type(value) is not str or value != 'per_finger':
                raise ValueError('MOS width_semantics must be explicit per_finger')
            seen.add(path.stem)
        elif path.stem in ('nfet_hvt', 'pfet_hvt'):
            if 'width_semantics' in contract and contract['width_semantics'] != 'per_finger':
                raise ValueError('HVT MOS width_semantics must be per_finger')
        elif 'width_semantics' in contract:
            raise ValueError('width_semantics is only supported on core MOS contracts')
    if seen != required:
        raise ValueError('both core MOS device contracts are required')
    return '.options wnflag=1\n'


def library(vectors):
    option = _width_option()
    return ('* Project-authored predictive BSIM4; D G S B; generated by models/fit/run.py\n'
            '* Geometry in metres; single bin rejects geometry outside declared range.\n'
            '.lib tt\n' + option + ''.join(model(p, vectors[p], check_fixed=True) for p in ('n', 'p')) + '.endl tt\n')
