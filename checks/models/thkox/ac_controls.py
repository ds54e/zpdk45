# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fault controls for the installed loaded AC acceptance path."""
from decimal import Decimal
import math
from unittest.mock import patch

from checks.models.thkox import ac_criteria, ac_installed, ac_replay


def require(label, failures, reason, field='reason'):
    if not failures or {item.get(field) for item in failures} != {reason}:
        raise AssertionError(f'{label}: expected {reason}, measured {failures[:3]}')
    return dict(diagnostic=reason, detected=len(failures), witness=failures[0])


def changed_value(row, name, value):
    return dict(row, values={**row['values'], name: value})


def observable_faults(references, observed):
    controls = {}
    for polarity in 'np':
        key = next(key for key in references if key[1].wrapper.startswith(polarity))
        row = observed[key]
        for name in ac_installed.NAMES:
            lo, hi = ac_criteria.band(name, references[key]['targets'][name])
            fault = changed_value(row, name, hi + (hi - lo))
            label = f'{polarity}_{name}_out_of_band'
            controls[label] = require(label, ac_installed.row_errors(key, references[key], fault),
                                      name, field='observable')
    key = next(key for key, row in observed.items() if key[1].L_nm == 1800
               and not ac_criteria.accepts('Cdb', references[key]['targets']['Cdb'],
                                          row['diagnostics']['D_from_B_F']))
    row = observed[key]
    reverse = changed_value(row, 'Cdb', row['diagnostics']['D_from_B_F'])
    value_failure = require('D_from_B value', ac_installed.row_errors(key, references[key], reverse),
                            'Cdb', field='observable')
    reverse['Cdb_definition'] = 'D<-B'
    controls['substitute_D_from_B'] = require('D_from_B definition',
                                              ac_installed.row_errors(key, references[key], reverse),
                                              'Cdb.definition')
    controls['substitute_D_from_B']['value_failure'] = value_failure
    return controls


def omission(references, rows):
    _, _, failures, _ = ac_installed.score(references, rows)
    return require('omission control', failures, 'KEY.missing')


def omission_faults(points, references, rows):
    key = next(key for key in references if key[0] == 25)
    dropped = [(k, row) for k, row in rows if k != key]
    controls = {'drop_25_C_row': omission(references, dropped)}
    with patch.object(ac_installed, 'row_set_errors', return_value=[]):
        try:
            omission(references, dropped)
        except AssertionError as exc:
            controls['disable_row_set_guard'] = dict(diagnostic=str(exc))
        else:
            raise AssertionError('omission control still passes with the row-set guard disabled')

    holdout = next(p for p in points.values() if p.use == 'holdout')
    corner = holdout.comparison_key[:8]
    dropped = [(k, row) for k, row in rows if k[1][:8] != corner]
    controls['drop_holdout_corner'] = omission(references, dropped)
    if controls['drop_holdout_corner']['detected'] != len(rows) - len(dropped):
        raise AssertionError('only part of the omitted held-out corner was detected')
    return controls


def temperature_fault(references, observed, key, residual):
    # Inject the same normalized delta at each frequency. The individual gds
    # values and the frequency spread remain inside their own frozen bands.
    t, condition = key
    group = {k: row for k, row in references.items() if k[1][:-1] == condition[:-1]}
    rows = []
    for (temperature, sample), row in group.items():
        delta_targets = [float(group[when, sample]['targets']['gds']) for when in (25, 27)]
        width = max(max(map(abs, delta_targets))*ac_criteria.TEMPERATURE_RELATIVE,
                    ac_criteria.CONSISTENCY_FLOOR_FRACTION*ac_criteria.OBSERVABLES['gds'].floor)
        value = float(row['targets']['gds']) + (residual*width if temperature == t else 0)
        rows.append(((temperature, sample), changed_value(observed[temperature, sample], 'gds', value)))
    _, _, errors, _ = ac_installed.score(group, rows)
    result = require('temperature guard', errors, 'temperature difference gds', field='observable')
    expected_limit = ac_installed.known_limit(dict(id=ac_replay.key_id(*key), observable='temperature difference gds'))
    if len(errors) != len(ac_criteria.FREQUENCIES_HZ) or any(
            item['limit'] != expected_limit or not math.isclose(item['signed_residual'], residual)
            for item in errors):
        raise AssertionError(f'temperature control did not isolate residual {residual}: {errors}')
    return result


def native_faults(executable, work, card, contracts, ranges, points, references, observed):
    work.mkdir()
    point = next(p for p in points.values()
                 if p.comparison_key.wrapper.startswith('p') and p.comparison_key.body == 'separate'
                 and p.comparison_key.VSB_V == Decimal('-0.75') and 1 < p.N <= 5)
    key = point.key
    contract = contracts['p']
    bounds = ranges[contract['name']]
    gate = observed[key]['settled']['requested_gate_V']
    frequencies = ac_criteria.FREQUENCIES_HZ
    deck = ac_installed.bank_deck(card, point, frequencies, gate)

    def rejected(label, diagnostic, changed):
        directory = work/label
        try:
            ac_installed.measure_bank(executable, directory, point, contract, bounds, frequencies, gate, changed)
        except ValueError as exc:
            if diagnostic in str(exc):
                return dict(diagnostic=str(exc))
            raise AssertionError(f'{label}: expected {diagnostic}, measured {exc}') from exc
        raise AssertionError(f'{label}: altered AC fixture was accepted')

    original_load = f'rparallel dl ret {point.drain_load.resistance_ohm}'
    changed = [line.replace(original_load, 'rparallel dl ret 50') for line in deck]
    controls = {'changed_load': rejected('changed_load', 'LOAD.residual', changed)}
    frequency = key[1].frequency_Hz
    measured = ac_installed.responses(work/'changed_load', 'drain', 'D', frequencies)[frequency]
    wrong_gds = point.drain_load.deembed_YDD(measured['loaded'], frequency).real
    target = references[key]['targets']['gds']
    if not math.isfinite(wrong_gds) or ac_criteria.accepts('gds', target, wrong_gds):
        raise AssertionError('changed load did not yield a finite out-of-band electrical result')
    controls['changed_load'].update(
        ac_replay.diagnostic(ac_replay.key_id(*key), 'gds', 'S', float(target),
                             *ac_criteria.band('gds', target), wrong_gds),
        expected_load_YDD_S=str(point.drain_load.admittance(frequency)),
        metered_load_YDD_S=str(measured['load']))

    controls['remove_parallel_instance'] = rejected(
        'remove_parallel_instance', 'BANK.count', [line for line in deck if not line.startswith(f'Xbank_{point.N} ')])
    source = point.terminal_volts(0)['S'] - Decimal('0.002')
    controls['violate_signed_body_limit'] = rejected(
        'violate_signed_body_limit', 'BIAS.VSB', [f'vs s 0 dc {source} ac 0 {ac_installed.DRIVE_PHASE}'
                                                if line.startswith('vs ') else line for line in deck])
    f = frequencies[0]
    command = f'ac lin 1 {f} {f}'
    controls['relabel_frequency'] = rejected(
        'relabel_frequency', 'FREQUENCY.vector',
        ['ac lin 1 101000 101000' if line == command else line for line in deck])

    restored = ac_installed.measure_bank(executable, work/'restored', point, contract, bounds, frequencies, gate, deck)
    for key, row in restored:
        if ac_installed.row_errors(key, references[key], row) or any(
                row[field] != observed[key][field] for field in ('values', 'diagnostics')):
            raise AssertionError(f'{ac_replay.key_id(*key)}: restored fixture differs from the original')
    controls['restored_fixture'] = dict(passing_rows=len(restored))
    return controls


def run(executable, work, card, contracts, ranges, points, references, rows, known):
    observed = dict(rows)
    controls = observable_faults(references, observed)
    controls.update(omission_faults(points, references, rows))
    labels = {item['id'] for item in known}
    listed = next(key for key in references if ac_replay.key_id(*key) in labels)
    unlisted = next(key for key in references if key[0] == 27 and key[1].total_uA == 3000
                    and ac_replay.key_id(*key) not in labels)
    controls['known_limit_over_1_05'] = temperature_fault(references, observed, listed, 1.051)
    controls['unlisted_over_1_0'] = temperature_fault(references, observed, unlisted, 1.001)
    controls.update(native_faults(executable, work, card, contracts, ranges, points, references, observed))
    return controls
