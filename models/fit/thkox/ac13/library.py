# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Render the typical thick-oxide AC wrappers from two verified replay chains."""
from decimal import Decimal
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from env.python_requirement import require_python
require_python()

from generators.symbols.generate import specifications
from models.fit.junction_geometry import instance_terms
from models.fit.thkox.inputs import contract
from models.fit.thkox.ac13 import inputs, records


def wrapper(polarity, root, parameters, *, kit_version=None):
    device = contract(polarity, root=root)
    params = specifications(device, root)
    width, length = params['W'], params['L']
    nm = Decimal('1e-9')
    grid = width['grid'] * nm
    pins = ' '.join(pin['name'].lower() for pin in device['terminals'])
    if pins != 'd g s b':
        raise ValueError('unexpected thick-oxide terminal order')
    name, model = device['spice_wrapper'], device['spice_model']
    bounds = {
        'width': (f"w/{grid} < {width['min']/width['grid']}-1e-10 || "
                  f"w/{grid} > {width['max']/width['grid']}+1e-10"),
        'width_grid': f'abs(w/{grid}-nint(w/{grid})) > 1e-10',
        'length': ' && '.join(f'abs(l/{nm}-{v}) > 1e-10' for v in length['values']),
        'nf': f"nf != {params['NF']['min']}",
        'm': f"m != {params['M']['min']}",
    }
    w, l = (-1, -1) if kit_version is not None and kit_version >= (6, 0) else (
        width['min'] * nm, length['min'] * nm)
    lines = [f".subckt {name} {pins} w={w} l={l} "
             f"nf={params['NF']['min']} m={params['M']['min']}",
             f".model {model} {device['polarity']} (", '+ level=54', '+ version=4.8']
    lines.extend(f'+ {k}={v:.17g}' for k, v in sorted(parameters.items()))
    lines.append('+ )')
    for label, condition in bounds.items():
        lines.extend((f'.if ({condition})', f'Mref_{label} {pins} zpdk45_refuse_thkox_{label}', '.endif'))
    lines.extend((f'M1 {pins} {model} w={{w}} l={{l}} nf={{nf}} m={{m}} '+instance_terms(root, nf='nf'),
                  f'.ends {name}'))
    return lines


def render(root=inputs.ROOT, *, kit_version=None):
    fits = {p: records.verified(p, root) for p in 'np'}
    # REUSE-IgnoreStart
    lines = ['* /* SPDX-FileCopyrightText: 2026 The ZPDK45 contributors */',
             '* /* SPDX-License-Identifier: Apache-2.0 */',
             '* Typical thick-oxide loaded AC and nominal DC', '.lib tt', '.options wnflag=1']
    # REUSE-IgnoreEnd
    for p, fit in fits.items():
        lines.extend(wrapper(p, root, fit['chosen']['parameters'], kit_version=kit_version))
    return ('\n'.join([*lines, '.endl tt', ''])).encode('ascii')


if __name__ == '__main__':
    try:
        (inputs.ROOT / inputs.PACKAGE / 'zpdk45_thkox.lib').write_bytes(render())
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit(str(exc)) from None
