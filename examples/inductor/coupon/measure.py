# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""KLayout batch macro. Use -rd coupon_output=build/<new-directory>."""

import json
import math
from pathlib import Path
import sys

import pya

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from examples.inductor.coupon import generate as gen
from generators.pex import extract

STRAIGHT_REL_ERROR = 0.01  # Existing straight-wire criterion in the PEX checks.
MIN_BRIDGE_DROP = 0.20  # Project threshold, below the predicted 39% ideal bypass.


def measure(path, geometry, tech):
    drawn = extract.read_gds(path, tech)
    generated = extract.regions(geometry, tech)
    if drawn.keys() != generated.keys() or any(not (drawn[k] ^ generated[k]).is_empty() for k in drawn):
        raise ValueError(f'{path.stem}: GDS readback differs from generated geometry')
    ports = [(layer, extract.polygon(rect, tech)) for layer, rect in geometry['ports']]
    return extract.net_resistance(drawn, ports, tech)


def run(out):
    application = extract.application_version(pya.Application.instance().version())
    table, stack = extract.load_inputs()
    tech = extract.technology(table)
    nominal = gen.nominal_coupons(tech['layers'][gen.VIA]['cut_size_nm'])
    faults = gen.fault_coupons(nominal['spiral'][0])
    out.mkdir(parents=True)
    for name, geometry in {**{k: v[0] for k, v in nominal.items()}, **faults}.items():
        extract.write_gds(geometry, out / f'{name}.gds', tech)

    rows, controls, errors = {}, {}, []
    for name, (geometry, paths) in nominal.items():
        count = gen.squares_count(paths, len(geometry['layers'].get(gen.VIA, ())), stack)
        value = measure(out / f'{name}.gds', geometry, tech)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f'{name}: expected positive finite resistance')
        delta = value - count['total_ohm']
        relative = delta / count['total_ohm']
        ports = {label: dict(layer=layer, box_nm=box)
                 for label, (layer, box) in zip(('A', 'B'), geometry['ports'])}
        rows[name] = dict(ports=ports, native_ohm=value, squares_count=count,
                          delta_ohm=delta, relative_delta=relative)
        if name.startswith('straight_') and abs(relative) > STRAIGHT_REL_ERROR:
            errors.append(f'{name}: port-centre comparison exceeds 1%')

    transfer = gen.check_elbow_transfer(rows, errors)

    try:
        value = measure(out / 'open.gds', faults['open'], tech)
    except extract.OpenCircuit as error:
        controls['open'] = dict(detected=True, diagnostic=str(error))
    else:
        controls['open'] = dict(detected=False, native_ohm=value)
        errors.append('Native extraction missed the missing via9')

    if controls['open']['detected']:
        value = measure(out / 'bridge.gds', faults['bridge'], tech)
        drop = 1 - value / rows['spiral']['native_ohm']
        detected = math.isfinite(value) and value >= 0 and drop >= MIN_BRIDGE_DROP
        controls['bridge'] = dict(detected=detected, native_ohm=value, relative_drop=drop)
        if not detected:
            errors.append('Native extraction missed the bridged turn')

    mismatch = dict(max_abs_ohm=max(abs(row['delta_ohm']) for row in rows.values()),
                    max_abs_relative=max(abs(row['relative_delta']) for row in rows.values()))
    result = dict(klayout=application, coupons=rows, mismatch=mismatch, controls=controls,
                  spiral_transfer=transfer, errors=errors)
    (out / 'resistance.json').write_text(json.dumps(result, indent=2, allow_nan=False) + '\n')
    if errors:
        raise RuntimeError('\n'.join(errors))


run(Path(globals()['coupon_output']))
