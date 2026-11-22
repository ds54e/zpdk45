# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reproducible selector experiment; modifies build copies only, never shipped models."""
import json
from pathlib import Path
import re

from . import capacitance as cap, decks

# Project probe grid: resolve a sign step down to 1 pV, then its bias dependence.
MAGNITUDES = (1e-12, 1e-9, 1e-6, 1e-4, .001, .002, .005, .01, .02, .05, .1, .2, .5, 1.)
BIASES = tuple(-x for x in reversed(MAGNITUDES)) + (0.,) + MAGNITUDES
SELECTORS = tuple((c, x) for c in (0, 1, 2) for x in (0., .5, 1.))


def selector_copy(text, capmod, xpart):
    if (capmod, xpart) not in SELECTORS:
        raise ValueError('unplanned selectors')
    def change(match):
        block = re.sub(r'(?im)^\+\s*(?:capmod|xpart)=\S+\s*\n', '', match[0])
        return block[:-1]+f' capmod={capmod} xpart={xpart:g})'
    result, count = re.subn(r'(?im)^\.model\s+\S+\s+[np]mos\s*\([^)]*\)', change, text)
    if not count:
        raise ValueError('missing models')
    return result


def sweep_deck(point, gate, excitation, library):
    prefix = cap.deck(point, gate, excitation, library).split('.control')[0]
    lines = [prefix, '.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17']
    sign = 1 if point['polarity'] == 'n' else -1
    vectors = ' '.join('imag(i(v{}{}))'.format(t, tag) for tag in ('n', 's') for t in cap.TERMINALS)
    for direction, values in (('up', BIASES), ('down', tuple(reversed(BIASES)))):
        for index, bias in enumerate(values):
            lines += [f'alter vdn dc={sign*bias:.17g}', f'alter vds dc={sign*bias:.17g}',
                      f'ac lin 1 {cap.FREQUENCY:g} {cap.FREQUENCY:g}',
                      f'wrdata {direction}-{index}.dat '+vectors, 'destroy $curplot']
    return '\n'.join(lines+['quit', '.endc', '.end', ''])


def measure(simulator, directory, library):
    """Both directions retain circuit-node Cgd/Cgs, for both device orientations."""
    from checks.common import write_json
    observations = []
    for capmod, xpart in SELECTORS:
        label = f'capmod{capmod}-xpart{xpart:g}'
        selected = directory/label/'lib'
        selected.mkdir(parents=True, exist_ok=True)
        (selected/'zpdk45_mc.lib').write_text(selector_copy(
            (library/'zpdk45_mc.lib').read_text(), capmod, xpart))
        for point in cap.points():
            for gate in (0, 1):
                samples = {}
                for excitation in ('d', 's'):
                    work = directory/label/decks.point_id(point)/f'vg{gate}'/excitation
                    receipt = simulator.execute(work, sweep_deck(point, gate, excitation, selected))
                    log = (work/'ngspice.log').read_text().lower()
                    if receipt['exit_status'] or any(w in log for w in ('error', 'fatal', 'failed', 'singular', 'not converg')):
                        raise ValueError('zero-bias sweep failed')
                    samples[excitation] = {direction: [cap.read(work/f'{direction}-{i}.dat')
                        for i in range(len(BIASES))] for direction in ('up', 'down')}
                sweeps = {}
                for direction, biases in (('up', BIASES), ('down', tuple(reversed(BIASES)))):
                    sweeps[direction] = [dict(drain_normalized_v=bias,
                        capacitances=cap.summarize({ex: samples[ex][direction][i] for ex in samples}, 1))
                        for i, bias in enumerate(biases)]
                observations.append(dict(point=decks.point_id(point), gate_magnitude_v=gate,
                                         capmod=capmod, xpart=xpart, sweeps=sweeps))
        print('Zero-bias sweep: '+label, flush=True)
        write_json(directory/'measurements.json', dict(biases_v=BIASES, observations=observations))
    return observations


def summarize(observations):
    result = []
    for row in observations:
        up = row['sweeps']['up']
        down = list(reversed(row['sweeps']['down']))
        if ([r['drain_normalized_v'] for r in up] != list(BIASES)
                or [r['drain_normalized_v'] for r in down] != list(BIASES)):
            raise ValueError('incomplete zero-bias sweep')
        max_return = max(cap.relative_difference(a['capacitances'][side][key], b['capacitances'][side][key])
            for a, b in zip(up, down) for side in ('normal', 'swapped') for key in ('cgd_f', 'cgs_f'))
        by_bias = {r['drain_normalized_v']: r['capacitances']['normal'] for r in up}
        negative, zero, positive = (by_bias[v] for v in (-MAGNITUDES[0], 0, MAGNITUDES[0]))
        # Difference of the two gate shares, not an acceptance criterion.
        split = lambda r: r['cgs_f']-r['cgd_f']
        result.append({k: row[k] for k in ('point', 'gate_magnitude_v', 'capmod', 'xpart')} | dict(
            zero=zero, negative_limit=negative, positive_limit=positive,
            gate_drain_step_f=positive['cgd_f']-negative['cgd_f'],
            zero_source_drain_ratio=zero['cgs_f']/zero['cgd_f'],
            return_max_relative=max_return,
            splits=[dict(drain_normalized_v=v, source_minus_drain_f=split(by_bias[v])) for v in BIASES]))
    return result
