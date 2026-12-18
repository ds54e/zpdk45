# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Atomic cell/corner pieces bound to the selected timing and simulator inputs."""
from dataclasses import asdict
from itertools import product
import json
import math
import re

from generators.digital.liberty import record as timing
from generators.digital.liberty.characterize.identity import identity, json_bytes
from generators.digital.liberty.characterize.shipped_inputs import source_digest
from generators.digital.liberty.config import ROOT, CORNERS, corner_cdl
from generators.digital.stdcells.generate import build, cdl
from generators.digital.stdcells.verilog import render
from generators.klayout.release import kit_version
from . import bench
from .inventory import GRID, PILOT, classification, events, loads, states

PILOT_GRID_PS = (2, 10, 20, 40, 160)
PILOT_GRID_FF = (.25, 2, 4, 16)


def pilot_anchors(event):
    before = dict(event.before)
    if event.kind.startswith('logic'):
        return event.pin == 'A'
    if event.pin != 'CLK' or event.q0 != 0:
        return False
    return before['D'] == 0 and before.get('SI', 0) == before.get('SE', 0)


def measurements(name, spec, production):
    for event in events(name, spec):
        if production:
            axes = product(GRID.slews_ps, loads(event))
        elif pilot_anchors(event):
            axes = product(PILOT_GRID_PS, PILOT_GRID_FF if event.switching else loads(event))
        else:
            axes = ((20, 4),)
        yield from ((event, slew, load) for slew, load in axes)


def binding(directory, binary, specs):
    receipt = timing.verify(directory)
    if receipt['grid'] != dict(name='final', slews_ps=list(GRID.slews_ps),
                               loads_ff=list(GRID.loads_ff)) or receipt['views'] != ['min', 'max']:
        raise ValueError('Power requires a verified pair of final timing views')
    paths = [ROOT/'models/lib'/name for name in timing.MODELS]
    paths += sorted((ROOT/'generators/digital/power').glob('*.py'))
    paths.append(ROOT/'env/tools.lock.json')
    legacy = kit_version() < (6, 0)
    inputs = {}
    for path in paths:
        name = path.relative_to(ROOT).as_posix()
        actual = timing.digest(path.read_bytes())
        inputs[name] = source_digest(name, actual) if legacy else actual
    common = dict(timing=timing.digest((directory/'record.json').read_bytes()),
                  simulator=timing.digest(binary.read_bytes()),
                  axes=identity(asdict(GRID)), corners={key: list(value) for key, value in CORNERS.items()},
                  inputs=inputs)
    cells = {}
    for name, spec in specs.items():
        source = cdl(build(name))
        cells[name] = dict(contract=identity(spec), cdl=timing.digest(source.encode()),
                           functional=timing.digest(render((name,)).encode()),
                           checked_cdl={key: timing.digest(corner_cdl(source,key).encode()) for key in CORNERS})
    return dict(common=common, cells=cells)


def header(name, corner, spec, identities, production):
    return dict(schema=1, cell=name, corner=corner, mode='production' if production else 'pilot',
                classification=classification(name, spec), units={'energy': 'J', 'power': 'W',
                'slew': 'ps', 'load': 'fF'}, common=identities['common'], inputs=identities['cells'][name])


def finite_tree(value):
    if isinstance(value, dict):
        return all(finite_tree(item) for item in value.values())
    if isinstance(value, (tuple, list)):
        return all(finite_tree(item) for item in value)
    return type(value) is not float or math.isfinite(value)


def validate(data, name, corner, spec, identities, production):
    actual = data['header']
    expected = header(name, corner, spec, identities, production)
    if actual != expected:
        changed = [key for key in expected if actual.get(key) != expected[key]]
        if 'common' in changed:
            changed += [key for key in expected['common']
                        if actual.get('common', {}).get(key) != expected['common'][key]]
            changed += [key for key, value in expected['common']['inputs'].items()
                        if actual.get('common', {}).get('inputs', {}).get(key) != value]
        raise ValueError(f'{name}/{corner}: stale power piece ({", ".join(changed)})')
    rows = data['events']
    scalar = data['leakage']
    if (set(data) != {'header', 'events', 'leakage', 'runtime_s', 'payload_sha256'}
            or not finite_tree(data)
            or not isinstance(data['runtime_s'], (int, float)) or data['runtime_s'] < 0
            or data['payload_sha256'] != identity([rows, scalar])):
        raise ValueError('Power piece payload or checksum mismatch')
    voltage = CORNERS[corner][0]
    for row, (event, slew, load) in zip(rows, measurements(name, spec, production), strict=True):
        expected = bench.account(row['observations'], voltage, event, slew, load)
        deck = timing.digest(bench.deck(name, spec, corner, event, slew, load).encode())
        validate_measurement(row, expected, deck)
    for row, (before, q0) in zip(scalar, states(name, spec), strict=True):
        expected = dict(state=list(before.items()), q=q0, observations=row['observations'],
                        leakage_w=row['observations']['bias'])
        deck = timing.digest(bench.static_deck(name, spec, corner, before, q0).encode())
        validate_measurement(row, expected, deck)
    return data


def validate_measurement(row, expected, deck):
    if (set(row) != set(expected) | {'deck_sha256', 'waveform_sha256'}
            or json_bytes({key: row.get(key) for key in expected}) != json_bytes(expected)
            or row['deck_sha256'] != deck
            or not re.fullmatch('[0-9a-f]{64}', row['waveform_sha256'])):
        raise ValueError('Power measurement order, accounting or identity mismatch')


def read(path, name, corner, spec, identities, production):
    raw = path.read_bytes()
    result = json.loads(raw)
    if json_bytes(result) != raw:
        raise ValueError('Noncanonical or duplicated power piece data')
    return validate(result, name, corner, spec, identities, production)


def piece_path(directory, name, corner):
    return directory/f'{name}__{corner}.json'


def campaign(directory, specs, identities, production):
    keys = set(product(specs, CORNERS))
    expected = {piece_path(directory, *key) for key in keys}
    found = set(directory.glob('*.json'))
    if expected != found:
        raise ValueError('Power campaign inventory mismatch. Missing '
                         + ', '.join(p.name for p in sorted(expected-found))
                         + '. Unexpected ' + ', '.join(p.name for p in sorted(found-expected)))
    return {(name, corner): read(piece_path(directory, name, corner), name, corner, spec,
                                 identities, production)
            for name, spec in specs.items() for corner in CORNERS}
