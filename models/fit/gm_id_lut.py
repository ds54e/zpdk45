# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate deterministic single-finger MOS design tables from ngspice."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from hashlib import sha256
from itertools import batched, product
import subprocess

import numpy as np

from models.fit.holdout_vault import canonical_json, parse_json
from models.fit.v40_pipeline import BatchEvaluator, Bias, Card, TEMPERATURE_DEFAULT

AXES = ('W', 'L', 'Vgs', 'Vds')
UNITS = {'W': 'm', 'L': 'm', 'Vgs': 'V', 'Vds': 'V', 'gm_id': '1/V', 'id_w': 'A/m',
         'gm_gds': '1', 'ft': 'Hz', 'cgg_w': 'F/m'}


def _axis(values, name):
    axis = np.asarray(values, dtype='<f8')
    if axis.ndim != 1 or not axis.size or not np.isfinite(axis).all() or np.any(np.diff(axis) <= 0):
        raise ValueError(f'{name} must be a nonempty, finite, strictly increasing grid')
    return axis


def _ratio(numerator, denominator):
    return np.divide(numerator, denominator, out=np.full_like(numerator, np.nan),
                     where=denominator != 0)


def generate_lut(path, card, w, l, vgs, vds, *, temperature_c=TEMPERATURE_DEFAULT,
                 evaluator=None, batch_size=256):
    """Write a 4D .npz, returning its canonical metadata.

    Biases are polarity-normalized. Drain current and gm come from the
    intrinsic BSIM4 operating point. Cgg is the terminal AC measurement.
    Undefined ratios (including gm/Id when Id is zero) are IEEE NaN.
    """
    axes = tuple(_axis(values, name) for name, values in zip(AXES, (w, l, vgs, vds), strict=True))
    if axes[2][0] < 0 or axes[3][0] < 0:
        raise ValueError('gm/Id tables require forward, polarity-normalized biases')
    evaluator = evaluator if evaluator is not None else BatchEvaluator()
    vectors = ('gm', 'id', 'gds', 'cgg_terminal')
    batches = {name: [] for name in vectors}
    for coordinates in batched(product(*axes), batch_size):
        op = evaluator.measure(card, (Bias(*point) for point in coordinates),
                               temperature_c=temperature_c, ac_gate=True)
        for name in vectors:
            batches[name].append(op[name])
    gm, drain, gds, cgg = (np.concatenate(batches[name]) for name in vectors)
    drain = np.abs(drain)
    if np.any(cgg <= 0):
        raise ValueError('gm/Id requires positive terminal Cgg')
    shape = tuple(len(axis) for axis in axes)
    width = np.repeat(axes[0], shape[1] * shape[2] * shape[3])
    quantities = {'gm_id': _ratio(gm, drain), 'id_w': drain / width, 'gm_gds': _ratio(gm, gds),
                  'ft': gm / (2 * np.pi * cgg), 'cgg_w': cgg / width}
    arrays = dict(zip(AXES, axes, strict=True))
    arrays.update((name, np.asarray(values, dtype='<f8').reshape(shape))
                  for name, values in quantities.items())
    if any(np.any(np.isinf(array)) for array in arrays.values()):
        raise ValueError('infinite LUT value')
    metadata = {
        'schema_version': 1, 'simulator': 'ngspice-44.2', 'family': card.family,
        'temperature_c': float(temperature_c), 'axes': list(AXES),
        'card_sha256': sha256(canonical_json(dict(card.parameters))).hexdigest(),
        'arrays': {name: {'shape': list(array.shape), 'unit': UNITS[name], 'dtype': '<f8',
                          'sha256': sha256(array.tobytes(order='C')).hexdigest()}
                   for name, array in arrays.items()},
    }
    metadata['sha256'] = sha256(canonical_json(metadata)).hexdigest()
    with Path(path).open('wb') as output:
        np.savez(output, **arrays, metadata=np.frombuffer(canonical_json(metadata), dtype=np.uint8))
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('card', type=Path, help='JSON object with family and parameters')
    parser.add_argument('grid', type=Path, help='JSON object with W, L, Vgs and Vds axes in SI units')
    parser.add_argument('output', type=Path, help='output .npz file')
    parser.add_argument('--temperature-c', type=float, default=TEMPERATURE_DEFAULT)
    args = parser.parse_args()
    try:
        card = Card(**parse_json(args.card.read_bytes()))
        grid = parse_json(args.grid.read_bytes())
        generate_lut(args.output, card, *(grid[name] for name in AXES),
                     temperature_c=args.temperature_c)
    except (ValueError, KeyError, TypeError, OverflowError, OSError, RuntimeError,
            subprocess.SubprocessError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
