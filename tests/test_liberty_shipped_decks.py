# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Guard the shipped characterization decks and constraint search sequences."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from generators.digital.liberty import bench, config, run
from generators.klayout import release

# Regenerate from the repository root with the selected Python:
# python -c 'from tests.test_liberty_shipped_decks import capture; print(capture())'
# Update these pins only with re-characterization or a demonstration of sameness.
# Each corner pins the deck count, search count, deck SHA-256 and search SHA-256.
SHIPPED = {
    'tt': (3853, 126, '810a4769bb536a89a58e2c5fad26ddcd0e3a9a9862a2f964a4cdc888037361f3',
           'a7c898dc465c12aee6b867fa524eba1ed8aa50e6a4f982bd25853fa41e562b0d'),
    'ss': (3853, 126, '8794373826c34e186981678eba2f89c0be62d66480073ce4e94da97812068e00',
           'a7c898dc465c12aee6b867fa524eba1ed8aa50e6a4f982bd25853fa41e562b0d'),
    'ff': (3853, 126, '821af43b93f41b95d74d7d2f7cc5c3465a15f204776530bd297ece29169614fd',
           'a7c898dc465c12aee6b867fa524eba1ed8aa50e6a4f982bd25853fa41e562b0d'),
}


def capture(grid=config.SHIPPED_GRID, corners=tuple(config.CORNERS), names=config.ALL_NAMES,
            dff_step=None):
    """Run the real case inventory serially against deterministic native output."""
    specs = config.contracts(names)
    cases = run.plan(specs, grid.slews_ps, grid.loads_ff)
    constraint = bench.independent_constraint
    original_dff_deck = bench.dff_deck
    result = {}
    for corner in corners:
        decks, searches = sha256(), sha256()
        deck_count = search_count = 0
        margin = None
        voltage = config.corner_conditions(corner)[0]

        def search(simulate, rising, axis):
            nonlocal search_count
            probes = []

            def probe(edge, setup, hold, load):
                nonlocal margin
                probes.append((edge, setup, hold, load))
                margin = min(setup, hold)
                try:
                    return simulate(edge, setup, hold, load)
                finally:
                    margin = None

            value = constraint(probe, rising, axis)
            search_count += 1
            searches.update(json.dumps([case, probes, value['fail_ps'], value['pass_ps']],
                                       sort_keys=True).encode() + b'\n')
            return value

        def altered_step(*args, **kwargs):
            return original_dff_deck(*args, **dict(kwargs, step_ps=dff_step))

        def native(command, *, cwd, **kwargs):
            nonlocal deck_count
            path = cwd/command[-1]
            decks.update(path.read_bytes() + b'\0')
            deck_count += 1
            if 'arc' not in case:
                path.with_suffix('.wave').write_text(power_wave(case, specs, voltage))
                log = ''
            elif margin is not None and margin < 20:
                log = 'delay measurement failed\n'
            else:
                rising = case['edge'] == 'rise'
                if case['arc']['timing'].startswith('hold_'):
                    rising = not rising
                before, after = (0, voltage) if rising else (voltage, 0)
                delay = '80e-12' if margin is not None else '11e-12'
                log = (f'delay = {delay}\ntransition = 20e-12\ny_before = {before}\n'
                       f'y_after = {after}\nq_late = {after}\n')
            return SimpleNamespace(returncode=0, stdout=log)

        with TemporaryDirectory() as directory, \
                patch.object(release, 'kit_version', return_value=(5, 5)), \
                patch.object(run.subprocess, 'run', new=native), \
                patch.object(bench, 'independent_constraint', new=search), \
                patch.object(bench, 'dff_deck', new=altered_step if dff_step else original_dff_deck):
            simulator = run.Simulator(Path(directory), specs, corner, 'ngspice', grid)
            for case in cases:
                simulator.measure(case)
        result[corner] = deck_count, search_count, decks.hexdigest(), searches.hexdigest()
    return result


def power_wave(case, specs, voltage):
    if case['quantity'] == 'leakage':
        state = case['state']
        if specs[case['cell']]['output'] == 'Y':
            level = config.logic_value(case['cell'], state)*voltage
        else:
            level = (0 if state.get('RN') == 0 else state['D'])*voltage
        return f'0 0 0 -1e-9 {level}\n5e-9 0 0 -1e-9 {level}\n'
    rising = case['edge'] == 'rise'
    before, after = (0, voltage) if rising else (voltage, 0)
    current = -1e-6 if rising else 1e-6
    # The clock capacitance cases initialize D low on rise and high on fall.
    return (f'0 {before} {current} -1e-9 {before}\n'
            f'1.5e-9 {before} {current} -1e-9 {before}\n'
            f'1.8e-9 {before} {current} -1e-9 {before}\n'
            f'2.4e-9 {after} {current} -1e-9 {after}\n'
            f'5e-9 {after} {current} -1e-9 {after}\n')


class ShippedDeckTests(unittest.TestCase):
    def test_shipped_decks_and_constraint_searches(self):
        self.assertEqual(capture(), SHIPPED)

    def test_changed_step_and_axis_are_detected(self):
        selection = dict(corners=('tt',), names=('DFF_X1',))
        baseline = capture(**selection)['tt']
        step = capture(**selection, dff_step=.2)['tt']
        self.assertNotEqual(step[2], baseline[2])
        self.assertEqual(step[3], baseline[3])
        changed = config.Grid((10, 41, 160), config.SHIPPED_GRID.loads_ff)
        axis = capture(**selection, grid=changed)['tt']
        self.assertNotEqual(axis[2], baseline[2])
        self.assertNotEqual(axis[3], baseline[3])
