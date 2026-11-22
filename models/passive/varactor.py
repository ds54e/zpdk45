"""Predictive n+ / n-well capacitor from the kit's own transistor cards.

Project assumptions: uniform fully ionized well, nondegenerate work functions,
classical gate depletion, equilibrium high-frequency inversion capacitance.
No parameter is fitted here, including to the transistor capacitance curve.
"""
import hashlib
import json
import math
from pathlib import Path
import re

from models.passive.moscap import EPS0, EPS_SI, K, Q, ROOT, cards
from models.passive.moscap_alignment import GateCapacitor, NI_27_M3

EG_EV = 1.12  # Accepted project value, constant band gap for ni(T).
TEMPERATURES = (-40, 27, 125)
VOLTAGE_RANGE = (-2., 1.)  # Project validation range; includes inversion onset.
FREQUENCY = 1e6  # Project probe setting, not a validated frequency band.
LIBRARIES = ('zpdk45.lib', 'zpdk45_mc.lib', 'zpdk45_corner.lib')


def identities(root=ROOT):
    return {name: hashlib.sha256((Path(root)/'models/lib'/name).read_bytes()).hexdigest()
            for name in LIBRARIES}


def physics_identities(root=ROOT):
    return {name: hashlib.sha256((Path(root)/name).read_bytes()).hexdigest() for name in (
        'models/passive/varactor.py', 'models/passive/moscap.py',
        'models/passive/moscap_alignment.py')}


def corner_shifts(root=ROOT):
    """Transfer the actual pMOS DELVTO, with its signed gate-voltage convention."""
    result = {'tt': 0.}
    text = (Path(root)/'models/lib/zpdk45_corner.lib').read_text()
    for section, body in re.findall(r'(?ms)^\.lib (\w+)\n(.*?)^\.endl \1', text):
        wrapper, = re.findall(r'(?ms)^\.subckt pfet_core_x\b(.*?)^\.ends pfet_core_x', body)
        value, = re.findall(r'(?m)^M1 .*\bdelvto=([^\s]+)', wrapper)
        result[section] = float(value)
    if set(result) != {'tt', 'ff', 'ss', 'fs', 'sf'} or not all(map(math.isfinite, result.values())):
        raise ValueError('missing or invalid global corners')
    return result


def intrinsic(temperature_k):
    """Accepted project ni(300.15 K)=1e16 /m^3, constant Eg=1.12 eV."""
    if not math.isfinite(temperature_k) or temperature_k <= 0:
        raise ValueError('invalid temperature')
    return NI_27_M3*(temperature_k/300.15)**1.5*math.exp(
        -EG_EV*Q/(2*K)*(1/temperature_k-1/300.15))


def capacitor(temperature_c=27, corner='tt', root=ROOT):
    if not math.isfinite(temperature_c) or not -40 <= temperature_c <= 125:
        raise ValueError('temperature outside -40..125 C')
    shifts = corner_shifts(root)
    if corner not in shifts:
        raise ValueError('unknown varactor corner')
    values = cards(root)
    well, gate = values['pfet_core'], values['nfet_core']
    t = temperature_c+273.15
    # Common electron affinity and intrinsic level cancel for two n-type regions.
    vfb = -K*t/Q*math.log(gate['ngate']/well['ndep'])+shifts[corner]
    return GateCapacitor(well['ndep']*1e6, EPS0*well['epsrox']/well['toxp'],
                         vfb, t, gate['ngate']*1e6, 'n', intrinsic(t))


def charge_density(cap, voltage):
    """Integral of HF C, with the physical gate charge as integration constant.

    Outside inversion dQg/dV is precisely the series oxide/well/poly C. Below
    onset the linear extension integrates constant Cmin, and is not the
    equilibrium physical gate charge (minority carriers do not follow AC).
    """
    point = cap.point(voltage)
    if point['inversion_clamped']:
        onset = cap.at_surface(cap.inversion_psi)
        return onset['gate_charge_c_m2'] + onset['capacitance_f_m2']*(voltage-onset['voltage_v'])
    return point['gate_charge_c_m2']


def geometry_bounds(root=ROOT):
    from generators.pcells.tapvia import Inputs
    inputs = Inputs(root)
    contract = json.loads((Path(root)/'devices/var_nmos.json').read_text())
    bounds = {}
    for name, spec in contract['parameters'].items():
        reference = spec['reference']
        source = json.loads((Path(root)/'devices'/(reference['device']+'.json')).read_text())
        resolved = source['parameters'][reference['parameter']]
        bounds[name] = {key: inputs.resolve(resolved[key]) for key in ('min','max','grid')}
    return bounds


def validate_geometry(params, root=ROOT):
    from fractions import Fraction
    bounds = geometry_bounds(root)
    if params.keys() != bounds.keys():
        raise ValueError('supply exactly W, L and NF; no M')
    for name, value in params.items():
        if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):
            raise ValueError('invalid '+name)
        try:
            number = Fraction(str(value))
        except (ValueError, ZeroDivisionError):
            raise ValueError('invalid '+name) from None
        b = bounds[name]
        if not b['min'] <= number <= b['max'] or number % b['grid']:
            raise ValueError('out of range or off grid: '+name)
    return params


def cf_record(root=ROOT):
    record = json.loads((Path(root)/'models/passive/varactor_cf.json').read_text())
    if record['library_sha256'] != identities(root):
        raise ValueError('stale varactor CF readback; regenerate before library generation')
    if record['simulator'] != 'ngspice-44.2' or record['parameter'] != 'nfet_core.1.cf':
        raise ValueError('invalid CF readback identity')
    if not math.isfinite(record['value_f_m']) or record['value_f_m'] <= 0:
        raise ValueError('invalid CF readback')
    return record


def edge_coefficient(root=ROOT):
    gate = cards(root)['nfet_core']
    return gate['cgso']+gate['cgdo']+2*cf_record(root)['value_f_m']


def capacitance(voltage, temperature_c=27, corner='tt', root=ROOT, **params):
    validate_geometry(params, root)
    cap = capacitor(temperature_c, corner, root)
    return (cap.point(voltage)['capacitance_f_m2']*params['W']*params['L']*params['NF']*1e-18
            + edge_coefficient(root)*params['W']*params['NF']*1e-9)
