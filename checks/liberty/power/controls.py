# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Deliberately broken pieces, Liberty tables and fixture inputs."""
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
import math

from checks.digital.power import fixture, sta
from generators.digital.liberty.characterize.identity import json_bytes, write
from generators.digital.liberty.config import CORNERS
from generators.digital.power import record
from generators.digital.power.inventory import Event, condition
from generators.digital.power.liberty import tables
from generators.digital.power.method import FIXTURE, READER, agreement


def rejects(name, why, action):
    try:
        action()
    except ValueError as exc:
        return dict(name=name, detected=why in str(exc), witness=str(exc))
    return dict(name=name, detected=False, witness='No error')


def alter(cells, cell, predicate, transform):
    modified = dict(cells)
    groups, leakage = modified[cell]
    if sum(map(predicate, groups)) != 1:
        raise ValueError('Control must select exactly one internal-power group')
    changed = []
    for group in groups:
        if predicate(group):
            group = transform(group)
        if group is not None:
            changed.append(group)
    modified[cell] = (tuple(changed), leakage)
    return modified


def gate_output(group):
    return (group.owner, group.related, group.when) == ('Y', 'A', 'B')


def quiet_clock(group):
    return (group.owner, group.related, group.when) == ('CLK', '', '!Q')


def map_values(group, change):
    values = {
        edge: tuple(tuple(change(edge, x, y, value) for y, value in enumerate(row))
                    for x, row in enumerate(rows)) for edge, rows in group.values_j.items()
    }
    return replace(group, values_j=values)


def structural(base, cells):
    dropped = alter(cells, 'NAND2_X1', lambda g: (g.owner, g.when) == ('A', '!B'),
                    lambda _: None)
    transposed = alter(cells, 'NAND2_X1', gate_output, lambda group: replace(
        group, values_j={edge: tuple(zip(*rows)) for edge, rows in group.values_j.items()}))
    clock = alter(cells, 'DFF_X1', quiet_clock, lambda group: map_values(
        group, lambda edge, x, y, value: 3*value))
    return [
        rejects('missing_conditional_group', 'group count mismatch',
                lambda: tables.verify(tables.overlay(base, dropped), cells)),
        rejects('transposed_axes', 'table dimensions',
                lambda: tables.verify(tables.overlay(base, transposed), cells)),
        rejects('changed_clock_lookup', 'CLK when !Q: internal-power lookup mismatch',
                lambda: tables.verify(tables.overlay(base, clock), cells)),
    ]


def receipt_controls(folder, pieces_dir, specs, identities, pieces):
    source = pieces['BUF_X1', 'tt']
    stale = deepcopy(source)
    stale['header']['inputs']['contract'] = '0'*64
    changed = deepcopy(source)
    model = 'models/lib/zpdk45_mc.lib'
    changed['header']['common']['inputs'][model] = '0'*64
    outcomes = []
    for name, value, witness in (('stale_cell', stale, 'stale power piece (inputs)'),
                                 ('changed_model_hash', changed, model)):
        path = folder/f'{name}.json'
        write(path, json_bytes(value))
        outcomes.append(rejects(name, witness, lambda: record.read(
            path, 'BUF_X1', 'tt', specs['BUF_X1'], identities, False)))
    missing = folder/'missing_corner'
    duplicate = folder/'duplicate_piece'
    for name, corner in pieces:
        path = record.piece_path(pieces_dir, name, corner)
        raw = path.read_bytes()
        if (name, corner) != ('BUF_X1', 'ff'):
            write(missing/path.name, raw)
        write(duplicate/path.name, raw)
    write(duplicate/'extra.json', (pieces_dir/'BUF_X1__tt.json').read_bytes())
    outcomes.extend((
        rejects('missing_corner', 'Missing BUF_X1__ff.json',
                lambda: record.campaign(missing, specs, identities, False)),
        rejects('duplicate_piece', 'Unexpected extra.json',
                lambda: record.campaign(duplicate, specs, identities, False)),
    ))
    return outcomes


def compare_term(name, observed, expected, term, inst, *, other_terms=True):
    distinct = not agreement(observed[inst][term], expected[inst][term], READER)
    unaffected = not other_terms or all(
        agreement(observed[inst][key], expected[inst][key], READER)
        for key in ('internal', 'switching', 'leakage') if key != term)
    return dict(name=name, detected=distinct and unaffected, instance=inst, term=term,
                actual_w=observed[inst][term], expected_w=expected[inst][term],
                other_terms_match=unaffected)


def old_clock_groups(piece, spec):
    """Restore the previous D/Q-conditioned clock groups at the fixture lookup point."""
    groups = defaultdict(lambda: defaultdict(list))
    for row in piece['events']:
        if (row['slew_ps'], row['load_ff']) != (fixture.TRANSITION_PS, fixture.LOAD_FF):
            continue
        event = Event(**row['event'])
        if event.switching:
            key = ('Q', 'CLK', '')
        elif event.pin == 'CLK':
            key = ('CLK', '', event.condition(spec))
        else:
            key = ('D', '', condition([('CLK', dict(event.before)['CLK'])]))
        groups[key][event.table_edge].append(row['internal_j'])
    return tuple(tables.Table(
        owner, related, when, (fixture.TRANSITION_PS,), (fixture.LOAD_FF,) if related else (),
        {edge: ((math.fsum(values[edge])/(len(values[edge]) or 1),),) for edge in tables.EDGES}
    ) for (owner, related, when), values in groups.items())


def quarter_rate(folder, base, cells, piece, spec, report):
    data = dict(cells)
    data['DFF_X1'] = (old_clock_groups(piece, spec), cells['DFF_X1'][1])
    mode = 'quarter_rate'
    mutated, _ = sta.execute(folder, tables.overlay(base, data), mode, fixture.vcd(mode))
    outcome = compare_term('independent_clock_pin_conditions', mutated,
                           report['reader_expected_w'], 'internal', 'ff1')
    expected = report['expected_w']['ff1']['internal']
    current = report['opensta_w']['ff1']['internal']
    excess = (outcome['actual_w']-expected)/expected
    outcome.update(corner=report['corner'], event_rate_w=expected, regrouped_w=current,
                   mutated_relative_error=excess)
    outcome['detected'] &= (excess > .21
                            and not agreement(outcome['actual_w'], expected, FIXTURE['internal'])
                            and agreement(current, expected, FIXTURE['internal']))
    return outcome


def native(folder, base, cells, baseline, q_reader):
    outcomes = []

    def run(name, data, mode='data_toggling', **kwargs):
        return sta.execute(folder/name, tables.overlay(base, data), mode, fixture.vcd(mode), **kwargs)[0]

    def scale(group):
        return map_values(group, lambda edge, x, y, value: 1000*value)

    data = {cell: (tuple(scale(group) for group in groups), leakage)
            for cell, (groups, leakage) in cells.items()}
    outcomes.append(compare_term('internal_units_x1000', run('scale', data),
                                 baseline['data_toggling'], 'internal', 'buf1'))
    outcomes.append(compare_term('missing_wire_load', run('no_load', cells, no_load=True),
                                 baseline['data_toggling'], 'switching', 'buf1', other_terms=False))

    def double_charge(group):
        def charge(edge, x, y, value):
            return value+CORNERS['tt'][0]**2*group.loads_ff[y]*1e-15 if edge == 'rise' else value
        return map_values(group, charge)

    data = alter(cells, 'NAND2_X1', gate_output, double_charge)
    outcomes.append(compare_term('external_charge_twice', run('double_charge', data),
                                 baseline['data_toggling'], 'internal', 'gate1'))
    data = dict(cells)
    groups, leakage = data['NAND2_X1']
    data['NAND2_X1'] = (groups, tuple((when, value+(1e-6 if when == '!A & B' else 0.))
                                     for when, value in leakage))
    outcomes.append(compare_term('wrong_state_leakage', run('wrong_leakage', data),
                                 baseline['data_toggling'], 'leakage', 'gate1'))
    data = alter(cells, 'DFF_X1', quiet_clock, lambda g: map_values(g, lambda e,x,y,v: 3*v))
    outcomes.append(compare_term('wrong_clock_energy', run('clock', data, 'clock_only'),
                                 baseline['clock_only'], 'internal', 'ff1'))

    data = dict(cells)
    groups, leakage = cells['DFF_X1']
    clock, = (group for group in groups if (group.owner, group.related) == ('Q', 'CLK'))
    split = tuple(replace(map_values(clock, lambda edge, x, y, value: value if edge == keep else 0.),
                          when=when)
                  for keep, when in (('rise', 'D & !Q'), ('fall', '!D & Q')))
    data['DFF_X1'] = (tuple(group for group in groups if group != clock) + split, leakage)
    outcome = compare_term('one_sided_clock_to_q_groups', run('split_clock', data, 'q_toggling'),
                           q_reader, 'internal', 'ff1')
    event_power = baseline['q_toggling']['ff1']['internal']
    outcome['event_rate_w'] = event_power
    outcome['detected'] &= not agreement(outcome['actual_w'], event_power, FIXTURE['internal'])
    outcomes.append(outcome)

    # Independently injected energies. The negative-unate output rise samples
    # the input fall at 16 ps, and output fall samples the input rise at 10 ps.
    def injected(group):
        def known(edge, x, y, old):
            return (group.slews_ps[x]+3*group.loads_ff[y])*1e-16 if edge == 'rise' else -2e-15
        return map_values(group, known)

    data = alter(cells, 'NAND2_X1', gate_output, injected)
    rate = 1/(fixture.PERIOD_PS*1e-12)
    expected = ((16+3*fixture.LOAD_FF)*1e-16-2e-15)*rate
    known = run('injected', data, asymmetric=True)['gate1']['internal']
    outcomes.append(dict(name='known_signed_energy_units_and_axis_sense',
                         detected=agreement(known, expected, READER),
                         actual_w=known, expected_w=expected))
    swapped = alter(data, 'NAND2_X1', gate_output, lambda g: replace(
        g, values_j={edge: g.values_j[other] for edge,other in (('rise','fall'), ('fall','rise'))}))
    got = run('swapped_edge', swapped, asymmetric=True)['gate1']['internal']
    outcomes.append(dict(name='swapped_output_edges', detected=not agreement(got, expected, READER)
                         and agreement(got, ((10+3*fixture.LOAD_FF)*1e-16-2e-15)*rate, READER),
                         actual_w=got, expected_w=expected))
    axes = tables.VARIABLES[tables.OUTPUT]
    normal = f'variable_1 : {axes[0]};\n    variable_2 : {axes[1]};'
    transposed = f'variable_1 : {axes[1]};\n    variable_2 : {axes[0]};'
    lib = tables.overlay(base, data).replace(normal, transposed)
    got = sta.execute(folder/'swapped_template_axes', lib, 'data_toggling',
                      fixture.vcd('data_toggling'), asymmetric=True)[0]['gate1']['internal']
    swapped_expected = ((fixture.LOAD_FF+3*16)*1e-16-2e-15)*rate
    outcomes.append(dict(name='swapped_template_axes', detected=not agreement(got, expected, READER)
                         and agreement(got, swapped_expected, READER),
                         actual_w=got, expected_w=expected, swapped_expected_w=swapped_expected))

    coverage = [
        ('dropped_activity', fixture.vcd('clock_only'), {'omit_activity': True}),
        ('wrong_activity_scope', fixture.vcd('clock_only'), {'scope': 'tb/elsewhere'}),
        ('unobserved_primary_clock', fixture.vcd('clock_only', drop='ck'), {}),
        ('unobserved_gate_pin', fixture.vcd('clock_only', drop='gate1/Y'), {}),
    ]
    liberty = tables.overlay(base, cells)
    for name, wave, changes in coverage:
        outcomes.append(rejects(name, 'OpenSTA activity coverage',
                                lambda: sta.execute(folder/name, liberty, 'clock_only', wave, **changes)))
    outcomes.append(rejects('wrong_activity_window', 'activity window', lambda: fixture.count_vcd(
        fixture.vcd('clock_only', shift_end=fixture.PERIOD_PS), 'clock_only')))
    return outcomes
