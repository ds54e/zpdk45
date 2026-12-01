#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure the selected core conditions and exercise electrical and readback faults."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import shutil
import sys
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, CheckFailure, job_budget, main
from checks.examples.conditions import circuit, probe, selection
from checks.models.libraries import electrical_mutation, section_body
from models.passive.generate import Inputs


NAME = 'examples/conditions'
LIBDIR = Path('libs.tech/ngspice')
CORNER_LIB = 'zpdk45_corner.lib'
TYPICAL_LIB = 'zpdk45_mc.lib'
PASSIVE_LIB = 'zpdk45_passive.lib'
DUPLICATE_WARNINGS = tuple(
    f'Warning: redefinition of .subckt {polarity}fet_core_x, ignored' for polarity in 'np')


def circuit_deck(point, kit, text):
    cards = selection.select_for_circuit(point, kit, text)
    deck = '\n'.join(('Selected core inverter with operating-point probes', *cards, text.rstrip(),
                      f'Vdd vdd 0 {probe.SUPPLY_V:g}', 'Vin in 0 0',
                      'Xcircuit vdd 0 in out inv', '.end', ''))
    return probe.with_operating_point(probe.insert_probes(deck), probe.readback_commands())


def references_for(pool, executable, work, kit, points):
    shifts = probe.reference_shifts()
    jobs = {(point, polarity): pool.submit(probe.reference_current, executable, work, kit, point,
                                           polarity, shift)
            for point in points for polarity, shift in zip('np', shifts[point.corner], strict=True)}
    references = {point.temperature_c: {} for point in points}
    for point in points:
        references[point.temperature_c][point.corner] = tuple(jobs[point, p].result() for p in 'np')
    for signatures in references.values():
        probe.reference_intervals(signatures)
    return references


def copy_library_kit(work, kit, name):
    copy = work / name
    (copy / LIBDIR).mkdir(parents=True)
    for filename in (CORNER_LIB, TYPICAL_LIB, PASSIVE_LIB, 'zpdk45.lib'):
        shutil.copyfile(kit / LIBDIR / filename, copy / LIBDIR / filename)
    return copy


def body(text, section):
    start = f'.lib {section}\n'
    end = f'.endl {section}\n'
    return text.split(start, 1)[1].split(end, 1)[0]


def faulty_libraries(work, kit):
    corner_text = (kit / LIBDIR / CORNER_LIB).read_text()
    passive_text = (kit / LIBDIR / PASSIVE_LIB).read_text()
    swapped = section_body(corner_text, 'fs', lambda _: body(corner_text, 'sf'))
    swapped = section_body(swapped, 'sf', lambda _: body(corner_text, 'fs'))
    n_shift_suppressed = electrical_mutation(corner_text, 'ff', 'n', 'corner')
    typical_shifts = electrical_mutation(n_shift_suppressed, 'ff', 'p', 'corner')
    mutations = (
        ('ff-typical', CORNER_LIB, typical_shifts),
        ('swapped-skews', CORNER_LIB, swapped),
        ('n-shift-suppressed', CORNER_LIB, n_shift_suppressed),
        ('high-passive-as-typical', PASSIVE_LIB, section_body(passive_text, 'typ',
                                                            lambda _: body(passive_text, 'high'))),
    )
    copies = {}
    for name, filename, text in mutations:
        copies[name] = copy_library_kit(work, kit, name)
        (copies[name] / LIBDIR / filename).write_text(text)
    return copies


def temperature_control_result(point, invocation, references, resistances, simulated_temperature):
    row = circuit.probe_measurement(point, invocation, references, resistances)
    observed = circuit.probe_measurement(replace(point, temperature_c=simulated_temperature),
                                         invocation, references, resistances)
    expected = ('MOS_CORNER_MISMATCH', 'TEMPERATURE_MISMATCH', 'RESISTOR_MISMATCH')
    return dict(**row, matched_at_simulated_temperature=observed['matched_corners'],
                detected=row['diagnostics'] == expected and not observed['diagnostics'])


def electrical_controls(pool, executable, work, kit, text, resistances):
    def control_references(name, temperatures):
        points = [selection.Condition(corner, t) for t in temperatures for corner in probe.CORNERS]
        try:
            return references_for(pool, executable, work, copies[name], points)
        except ValueError as exc:
            raise ValueError(f'{name}: {exc}') from exc

    _, nominal, hot = selection.TEMPERATURES_C
    copies = faulty_libraries(work, kit)
    record = []
    for name, point, matches, polarities, diagnostic in (
        ('ff-typical', selection.Condition('ff', nominal), ('tt',), ('n', 'p'), 'MOS_CORNER_MISMATCH'),
        ('swapped-skews', selection.Condition('fs', nominal), ('sf',), ('n', 'p'), 'MOS_CORNER_MISMATCH'),
        ('swapped-skews', selection.Condition('sf', nominal), ('fs',), ('n', 'p'), 'MOS_CORNER_MISMATCH'),
        ('n-shift-suppressed', selection.Condition('ff', nominal), (), ('n',), 'MOS_CORNER_MISMATCH'),
        ('high-passive-as-typical', selection.Condition('tt', nominal), ('tt',), (), 'RESISTOR_MISMATCH'),
    ):
        references = control_references(name, (point.temperature_c,))
        deck = circuit_deck(point, copies[name], text)
        invocation = probe.simulate(executable, work, f'{name}-{point.corner}', deck)
        row = circuit.probe_measurement(point, invocation, references, resistances)
        detected = (row['diagnostics'] == (diagnostic,) and row['matched_corners'] == matches
                    and row['mismatched_polarities'] == polarities)
        record.append(dict(control=name, **row, detected=detected))

    name = 'temperature-changed'
    point = selection.Condition('tt', hot)
    copies[name] = copy_library_kit(work, kit, name)
    references = control_references(name, (nominal, hot))
    deck = circuit_deck(point, copies[name], text)
    deck = deck.replace(f'.temp {hot}\n', f'.temp {nominal}\n', 1)
    invocation = probe.simulate(executable, work, name, deck)
    record.append(dict(control=name, **temperature_control_result(point, invocation, references,
                                                                  resistances, nominal)))
    return record


def refusal(invocation, expected):
    try:
        probe.read_probe(invocation)
    except probe.ReadbackError as exc:
        return dict(diagnostic=str(exc), detected=exc.code == expected, exit_code=invocation.returncode)
    return dict(diagnostic='ACCEPTED', detected=False, exit_code=invocation.returncode)


def duplicate_result(invocation):
    """Credit only the two expected redefinitions on an otherwise clean run."""
    row = refusal(invocation, 'SIMULATOR_REDEFINITION')
    lines = invocation.log.splitlines()
    warnings = [line.strip() for line in lines if line.strip() in DUPLICATE_WARNINGS]
    remaining = '\n'.join(line for line in lines if line.strip() not in DUPLICATE_WARNINGS)
    try:
        probe.read_probe(replace(invocation, log=remaining))
        if sorted(warnings) != sorted(DUPLICATE_WARNINGS):
            raise probe.ReadbackError('DUPLICATE_LOAD_WARNINGS')
    except probe.ReadbackError as exc:
        row.update(diagnostic=str(exc), detected=False)
    return dict(**row, warnings=warnings)


def duplicate_load(executable, work, kit, text):
    name = 'tt-before-ff'
    copy = copy_library_kit(work, kit, name)
    point = selection.Condition('ff', selection.TEMPERATURES_C[1])
    tt_card = selection.select(replace(point, corner='tt'), copy)[0]
    ff_card = selection.select(point, copy)[0]
    deck = circuit_deck(point, copy, text).replace(ff_card, tt_card+'\n'+ff_card, 1)
    invocation = probe.simulate(executable, work, name, deck)
    return dict(control=name, run_directory=invocation.directory.relative_to(ROOT).as_posix(),
                **duplicate_result(invocation))


def readback_controls(work, invocation):
    header, row = (invocation.directory / probe.READBACK).read_text().splitlines()
    first, *_, last = header.split()
    _, *values = row.split()
    mutations = (
        ('missing-row', header+'\n', 'READBACK_ROW_COUNT'),
        ('duplicate-column', header.replace(last, first)+'\n'+row+'\n', 'READBACK_COLUMNS'),
        ('nan', header+'\n'+' '.join(('NaN', *values))+'\n', 'READBACK_NONFINITE'),
    )
    record = []
    for name, text, expected in mutations:
        directory = Path(mkdtemp(prefix=name+'-', dir=work))
        (directory / probe.READBACK).write_text(text)
        record.append(dict(control=name, **refusal(replace(invocation, directory=directory), expected)))
    return record


def control_result(name, expected, action, *args):
    try:
        action(*args)
    except ValueError as exc:
        return dict(control=name, diagnostic=str(exc), detected=str(exc).split(':', 1)[0] == expected)
    return dict(control=name, diagnostic='ACCEPTED', detected=False)


def direct_mos_fixture(text):
    cards = selection._cards(text)
    for words in cards:
        if words[0] == 'XMN' and words[5:6] == ['nfet_core_x']:
            words[0], words[5] = 'MN', 'nfet_core'
            return '\n'.join(' '.join(card) for card in cards) + '\n'
    raise ValueError('DIRECT_MOS_SUBSTITUTION_FAILED: XMN nfet_core_x')


def matrix_controls(rows):
    first, second = (f"{row['requested']['corner']}/{row['requested']['temperature_c']}"
                     for row in rows[:2])
    extra = dict(rows[0], requested=dict(rows[0]['requested'], temperature_c=28))
    record = []
    for name, changed, wanted in (
        ('missing-point', rows[1:], [f'MISSING_CONDITION: {first}']),
        ('duplicate-point', rows[1:]+[rows[1]], [f'MISSING_CONDITION: {first}',
                                                f'DUPLICATE_CONDITION: {second}']),
        ('extra-temperature', rows+[extra], [f"UNEXPECTED_CONDITION: {extra['requested']['corner']}/28"]),
        ('reordered-points', reversed(rows), []),
    ):
        errors = circuit.inventory_errors(changed)
        record.append(dict(control=name, diagnostic='; '.join(errors) or 'ACCEPTED', detected=errors == wanted))
    return record


def inverter_controls(executable, work, kit, text, completed, references, resistances):
    fs, fs_invocation = completed[selection.Condition('fs', circuit.NOMINAL.temperature_c)]
    sf, sf_invocation = completed[replace(fs.point, corner='sf')]

    def read(run, invocation):
        return circuit.read(run, invocation, references, resistances)

    def fixture(name, invocation, *, probe_source, waveform):
        directory = Path(mkdtemp(prefix=name+'-', dir=work))
        for filename in (circuit.DECK_FILE, 'ngspice.log'):
            shutil.copyfile(invocation.directory / filename, directory / filename)
        shutil.copyfile(probe_source.directory / probe.READBACK, directory / probe.READBACK)
        if waveform is not None:
            (directory / fs.metadata['waveform']).write_text(waveform, encoding='ascii')
        return replace(invocation, directory=directory)

    rows = [control_result('direct-mos', 'DIRECT_TYPICAL_MOS',
                           lambda: circuit.prepare(fs.point, kit, direct_mos_fixture(text)))]
    changed = fs.deck.replace(fs.cards[0], sf.cards[0], 1)
    wrong_section = probe.simulate(executable, work, 'changed-section', changed)
    rows.append(control_result('changed-section', 'SECTION_MISMATCH', read, fs, wrong_section))

    for run, own, other in ((fs, fs_invocation, sf_invocation), (sf, sf_invocation, fs_invocation)):
        name = f'swapped-{run.point.corner}-readback'
        waveform = (own.directory / run.metadata['waveform']).read_text(encoding='ascii')
        copied = fixture(name, own, probe_source=other, waveform=waveform)
        rows.append(control_result(name, 'MOS_CORNER_MISMATCH', read, run, copied))

    wave = (fs_invocation.directory / fs.metadata['waveform']).read_text(encoding='ascii')
    header, first, rest = wave.split('\n', 2)
    sweep, vin, _ = first.split()
    nonfinite = f'{header}\n{sweep} {vin} NaN\n{rest}'
    copied = fixture('nonfinite-waveform', fs_invocation, probe_source=fs_invocation, waveform=nonfinite)
    rows.append(control_result('nonfinite-waveform', 'WAVEFORM_INVALID', read, fs, copied))

    # Use the same case label and leave the prior run's good waveform in place.
    label = f'{fs.point.corner}-{fs.point.temperature_c}'
    omitted = fixture(label, fs_invocation, probe_source=fs_invocation, waveform=None)
    rows.append(control_result('stale-waveform', 'WAVEFORM_MISSING', read, fs, omitted))
    return rows


def measure_inverters(pool, executable, work, kit, text, references, resistances):
    rows, completed, errors, pending = [], {}, [], []
    for point in circuit.POINTS:
        try:
            run = circuit.prepare(point, kit, text)
        except ValueError as exc:
            errors.append(f'{point.corner}/{point.temperature_c}: {exc}')
            continue
        job = pool.submit(probe.simulate, executable, work, f'{point.corner}-{point.temperature_c}', run.deck)
        pending.append((run, job))
    for run, job in pending:
        point = run.point
        location = ''
        try:
            invocation = job.result()
            location = f' ({invocation.directory.relative_to(ROOT).as_posix()})'
            rows.append(circuit.read(run, invocation, references, resistances))
        except ValueError as exc:
            errors.append(f'{point.corner}/{point.temperature_c}: {exc}{location}')
            continue
        completed[point] = run, invocation
    return rows, completed, errors


def run(work):
    executable, version = probe.pinned_ngspice()
    versions = dict(ngspice=version)
    counts = dict(unique_measured_conditions=0, electrical_faults_detected=0,
                  duplicate_loads_rejected=0, malformed_readbacks_rejected=0,
                  inverter_curves_verified=0, inverter_controls_verified=0)
    measurements = dict(clean=[], electrical_controls=[], duplicate_load=None,
                        readback_controls=[], inverter_controls=[])

    def refused(errors):
        measurements['refusals'] = errors
        raise CheckFailure(errors, counts, versions, measurements=measurements)

    kit = ROOT / 'build/pdk'
    try:
        text = circuit.installed_netlist(kit)
    except ValueError as exc:
        refused([str(exc)])
    work = Path(mkdtemp(prefix='run-', dir=work))
    data = Inputs()
    resistances = {t: probe.expected_resistance(data, t) for t in selection.TEMPERATURES_C}

    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        references = references_for(pool, executable, work, kit, circuit.POINTS)
        clean, completed, errors = measure_inverters(pool, executable, work, kit, text, references, resistances)
        unique = {(row['matched_corners'][0], row['measured']['temperature_c'])
                  for row in clean if not row['diagnostics']}
        counts.update(unique_measured_conditions=len(unique), inverter_curves_verified=len(clean))
        measurements['clean'] = clean
        errors.extend(circuit.inventory_errors(clean))
        if len(unique) != len(circuit.POINTS):
            errors.append('Incomplete unique condition matrix')
        if errors:
            refused(errors)
        electrical = electrical_controls(pool, executable, work, kit, text, resistances)
    duplicate = duplicate_load(executable, work, kit, text)
    readbacks = readback_controls(work, next(iter(completed.values()))[1])
    controls = matrix_controls(clean) + inverter_controls(
        executable, work, kit, text, completed, references, resistances)

    counts.update(electrical_faults_detected=sum(row['detected'] for row in electrical),
                  duplicate_loads_rejected=int(duplicate['detected']),
                  malformed_readbacks_rejected=sum(row['detected'] for row in readbacks),
                  inverter_controls_verified=sum(row['detected'] for row in controls))
    measurements.update(electrical_controls=electrical, duplicate_load=duplicate,
                        readback_controls=readbacks, inverter_controls=controls)
    errors = [f"{row['control']}: unexpected control result"
              for row in [*electrical, duplicate, *readbacks, *controls] if not row['detected']]
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    sys.exit(main(NAME, run))
