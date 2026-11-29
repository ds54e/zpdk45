# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the spiral DC response to independent changes in its stack."""
from collections import defaultdict
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from generators.klayout import release

ROOT = release.ROOT
# Checking file ownership also scans device contracts. The marker owns the
# spiral component and can establish selection from technology alone.
MARKER = next(row for row in release.read(ROOT / 'tech/layers.json')['layers']
              if row['name'] == 'inductor')
SPIRAL_SELECTED = release.reached(MARKER['release'], release.kit_version())

if SPIRAL_SELECTED:
    from checks.models.inductor.check import R_REL
    from examples.inductor.tank.design import COIL
    from generators.pcells.inductor import ind_spiral
    from generators.pcells.tapvia import Inputs as LayoutInputs
    from models.passive.generate import Inputs
    from models.passive.inductor import ELBOW_EXCESS, resistance


def metal_squares(runs, pin):
    """Trim square end caps to recover run lengths and centreline junctions."""
    width = pin.x2 - pin.x1
    assert width == pin.y2 - pin.y1 > 0, f'Expected a square pin: {pin}'
    half = width / 2
    pin_centre = pin.x1 + half, pin.y1 + half
    ends = defaultdict(list)
    length = 0
    for run in runs:
        dx, dy = run.x2 - run.x1, run.y2 - run.y1
        assert min(dx, dy) == width < max(dx, dy), f'Expected a square-ended run: {run}'
        axis = 'x' if dx > dy else 'y'
        ends[run.x1 + half, run.y1 + half].append(axis)
        ends[run.x2 - half, run.y2 - half].append(axis)
        length += max(dx, dy) - width
    assert len(ends.get(pin_centre, ())) == 1, f'Expected a run ending at {pin}'
    return length / width, ends


def mask_scales(root, geometry, turns):
    """Count the sheet squares, elbow correction and parallel drawing cuts."""
    layers = LayoutInputs(root).layers

    def tag(layer, purpose):
        spec = layers[layer]
        return spec['gds_layer'], spec['purposes'][purpose]

    def drawing(layer):
        return [r for r in geometry.rectangles if (r.layer, r.datatype) == tag(layer, 'drawing')]

    def terminal(name, layer):
        pin, = geometry.terminals[name]
        assert pin in geometry.rectangles and (pin.layer, pin.datatype) == tag(layer, 'pin'), name
        return pin

    winding = drawing('metal10')
    underpass = drawing('metal9')
    cuts = drawing('via9')
    assert len(winding) == 4 * turns and len(underpass) == 1 and cuts, (
        f'{turns} turns: {len(winding)} metal10 runs, {len(underpass)} metal9 runs, {len(cuts)} via9 cuts')
    winding_squares, winding_ends = metal_squares(winding, terminal('A', 'metal10'))
    underpass_squares, underpass_ends = metal_squares(underpass, terminal('B', 'metal9'))
    elbows = sum(len(axes) == 2 and axes[0] != axes[1] for axes in winding_ends.values())
    assert elbows == len(winding) - 1, f'{turns} turns: expected a right-angle elbow at each winding join'
    assert len(winding_ends.keys() & underpass_ends.keys()) == 1, (
        f'{turns} turns: expected a common winding and underpass endpoint')
    return {'metal9': underpass_squares, 'metal10': winding_squares + ELBOW_EXCESS * elbows,
            'via9': 1 / len(cuts)}


def stack_probes(nominal, folder):
    """Yield each private input root with its actual stack increment."""
    via_row, = (row['name'] for row in nominal.stack.values()
                if row['type'] == 'dielectric' and row.get('via_layer') == 'via9')
    for layer, row, field, increment in (
            ('metal9', 'metal9', 'sheet_res_ohm_sq', 0.01),
            ('metal10', 'metal10', 'sheet_res_ohm_sq', 0.01),
            ('via9', via_row, 'via_res_ohm', 0.25)):
        root = folder / layer
        for directory in ('devices', 'tech'):
            shutil.copytree(nominal.root / directory, root / directory)
        library = Path('models/lib/zpdk45.lib')
        (root / library).parent.mkdir(parents=True)
        shutil.copyfile(nominal.root / library, root / library)

        path = root / 'tech/stack.json'
        stack = json.loads(path.read_text())
        edited, = (entry for entry in stack['rows'] if entry['name'] == row)
        edited[field]['value'] += increment
        path.write_text(json.dumps(stack, indent=2) + '\n')
        data = Inputs(root)
        yield layer, data, data.quantity(row, field) - nominal.quantity(row, field)


def disagreements(expected, observed):
    return {layer: f'expected {target:.12g} Ω, observed {observed[layer]:.12g} Ω'
            for layer, target in expected.items()
            if not abs(observed[layer] / target - 1) <= R_REL}


@unittest.skipUnless(SPIRAL_SELECTED, 'The spiral inductor is outside the selected release')
class InductorResistanceLayers(unittest.TestCase):
    def test_resistance_responds_to_each_layer(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        folder = Path(subprocess.check_output(
            ['mktemp', '-d'], env={**os.environ, 'TMPDIR': str(build)}, text=True).strip())
        self.addCleanup(shutil.rmtree, folder)
        nominal = Inputs(ROOT)
        probes = list(stack_probes(nominal, folder))
        for name, params in (('tank', COIL), ('two-turn', dict(DOUT=60000, W=2400, S=2000, N=2))):
            with self.subTest(coil=name, **params):
                geometry = ind_spiral(root=nominal.root, **params)
                scales = mask_scales(nominal.root, geometry, params['N'])
                baseline = resistance(nominal, geometry)
                expected, observed = {}, {}
                for layer, data, increment in probes:
                    expected[layer] = scales[layer] * increment
                    observed[layer] = resistance(data, ind_spiral(root=data.root, **params)) - baseline
                self.assertEqual(disagreements(expected, observed), {})

                for edits in ({'metal9': observed['metal10'], 'metal10': observed['metal9']},
                              {'via9': 0.0}):
                    comparison = observed | edits
                    scores = disagreements(expected, comparison)
                    self.assertEqual(scores.keys(), edits.keys(), scores)
                    comparison.update(observed)
                    self.assertEqual(disagreements(expected, comparison), {})
