# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Project bench sanity bounds derived from existing kit data, not new targets."""
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Project bounds: intentionally broad enough for execution checks across all
# bench geometries. These do not replace the model target tolerances.
TRANSISTOR_FACTOR = 100
PASSIVE_FACTOR = 10


def response_bound(meta, root=ROOT):
    """Bound the final sample of the strongest sweep (drain current or passive value).

    MOS: interpolate inverse Ion/width between the short and long targets;
    beyond the long geometry use inverse length. Scale by total width, M and
    drain voltage relative to the target bias. This is an order estimate.
    Passives: use the same contract geometry formulas as their libraries.
    """
    name = meta['contract']
    p = {k: v if isinstance(v, str) else float(v) for k, v in meta['geometry'].items()}
    if name in ('nfet_core', 'pfet_core'):
        polarity = 'n' if name == 'nfet_core' else 'p'
        targets = {r['id']: r for r in json.loads(
            (Path(root)/'models/targets'/f'{polarity}mos.json').read_text())}
        prefix = polarity.upper()
        short = targets[prefix+'-S-03']['value']['centre']
        long = targets[prefix+'-L-03']['value']['centre']
        # Geometry and voltage anchors come from the existing bench conditions.
        from .testbench import CONDITIONS
        short_l = CONDITIONS['short_nm']['value'][1]
        long_l = CONDITIONS['long_nm']['value'][1]
        length = float(p['L'])
        if length <= long_l:
            fraction = (length-short_l)/(long_l-short_l)
            density = 1 / ((1-fraction)/short + fraction/long)
        else:
            density = long*long_l/length
        drain = (abs(meta['sweeps'][-1]['grid_v'][1]) if meta['bench']=='id_vds_family'
                 else abs(meta['sweeps'][-1]['fixed_v']))
        nominal = (density*1e-6 * float(p['W'])*float(p['NF'])*float(p['M'])/1000
                   * drain/CONDITIONS['saturation_vds_v']['value'])
        factor, column = TRANSISTOR_FACTOR, 3
        source = f'models/targets/{polarity}mos.json: {prefix}-S-03, {prefix}-L-03; geometry and drain scaling'
    else:
        from models.passive.generate import Inputs, REFERENCE_C, RES_CORNERS
        data = Inputs(root)
        if name == 'res_poly':
            nominal = 1/(data.resistance(**p)*RES_CORNERS[meta['section']])
            source = f'passive contract formula: 1 V / R{REFERENCE_C}(section, L, W)'
        elif name == 'ind_spiral':
            from generators.pcells.inductor import ind_spiral
            from models.passive.inductor import resistance
            nominal = 1 / resistance(data, ind_spiral(root=root, **p))
            source = '1 V across the nominal port-to-port DC resistance'
        elif name == 'cap_mom':
            nominal = data.capacitance(**p)
            source = 'passive contract formula: MOM sidewall capacitance'
        elif name == 'var_nmos':
            from models.passive.varactor import capacitance
            nominal = capacitance(0, meta['temperature_c'], meta['section'], root, **p)
            source = 'MOS capacitor solution at zero gate-to-well bias plus gate edges'
        elif name in ('dio_np', 'dio_pn'):
            data.validate(name, p)
            junction = data.junctions[name]
            saturation = (junction.get('jsd', 1e-4)*p['W']*p['L']*1e-18
                          + junction.get('jswd', 0)*2*(p['W']+p['L'])*1e-9)
            # Same SI constants used by the existing model measurements.
            thermal_v = 1.380649e-23*(meta['temperature_c']+273.15)/1.602176634e-19
            stop_v = meta['sweeps'][-1]['grid_v'][1]
            nominal = saturation*math.expm1(stop_v/(junction.get('njd', 1)*thermal_v))
            source = ('passive contract formula: junction area/perimeter, shipped saturation density, '
                      f'Shockley current at {stop_v:g} V')
        else:
            raise ValueError('no response bound for contract')
        factor, column = PASSIVE_FACTOR, 1
    if not math.isfinite(nominal) or nominal <= 0:
        raise ValueError('invalid nominal bench response')
    return dict(nominal=nominal, minimum=nominal/factor, maximum=nominal*factor,
                factor=factor, column=column, sweep=len(meta['sweeps'])-1,
                label='project bench bound; not a model target tolerance', source=source)
