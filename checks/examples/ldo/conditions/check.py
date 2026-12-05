# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Score schematic regulation with an electrical proof for each acquisition."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from env.python_requirement import require_python
require_python()

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from tempfile import mkdtemp
from uuid import uuid4

from checks.common import CheckFailure, ROOT, job_budget, main
from checks.examples.conditions import probe, selection
from checks.examples.conditions.check import control_result, references_for
from checks.examples.ldo import measure
from examples.analog.ldo import bench, generate
from examples.analog.sim import netlist
from generators.klayout.release import kit_version, read, selectable_versions
from models.passive.generate import Inputs


NAME = 'examples/ldo/conditions'
EXAMPLE = Path('examples/analog/ldo')
NETLIST = EXAMPLE / 'netlist/ldo.spice'
DESIGN = EXAMPLE / 'design.json'
SPEC = Path('checks/examples/ldo/spec.json')
LIBDIR = Path('libs.tech/ngspice')
CELL = 'LDO'


@dataclass(frozen=True)
class BatchDeck:
    token: str
    text: str


@dataclass(frozen=True)
class PreparedCase:
    point: selection.Condition
    cards: tuple[str, ...]
    decks: dict[bench.Acquisition, BatchDeck]


@dataclass(frozen=True)
class CaseReadback:
    point: selection.Condition
    probes: dict[bench.Acquisition, probe.Reading]
    score: measure.Score


def approved_points(spec):
    return tuple(selection.Condition(case['corner'], case['temperature_c']) for case in spec['cases'])


def verify_inventory(text, design):
    actual = selection.validate_circuit(text)
    header = next(card for card in selection._cards(text) if card[0].lower() == '.subckt')
    if header[1:] != [CELL, *design['pins']]:
        raise ValueError('LDO_PORT_INVENTORY')
    expected = netlist.specification(design)
    if ({device['name']: device for device in actual['devices']} !=
            {device['name']: device for device in expected['devices']}):
        raise ValueError('LDO_DEVICE_INVENTORY')


def selected_bench(spec, case, acquisition, text, library_dir, token, cards):
    """Use the evaluator's selectors only when they agree with the bench."""
    original = bench.deck(spec, case, acquisition, text, CELL, library_dir, token)
    title, *bench_cards, body = original.split('\n', 4)
    if tuple(bench_cards) != cards:
        raise ValueError('BENCH_CARD_MISMATCH: selected library or temperature differs from the LDO bench')
    return '\n'.join((title, *cards, body))


def add_probes(deck):
    body, start, control = deck.partition('\n.control\n')
    commands, end, tail = control.partition('\nquit 0\n')
    if not start or not end or tail != '.endc\n.end\n':
        raise ValueError('UNEXPECTED_LDO_BENCH_CONTROL')
    return probe.with_operating_point(probe.insert_probes(body+'\n.end\n'),
                                      (*probe.readback_commands(), *commands.splitlines()))


def prepare(spec, point, kit, text, design):
    case = bench.select_case(spec, 'schematic', point.corner, point.temperature_c)
    cards = selection.select_for_circuit(point, kit, text)
    verify_inventory(text, design)
    decks = {}
    for acquisition in bench.acquisitions(spec):
        token = 'run_' + uuid4().hex
        original = selected_bench(spec, case, acquisition, text, kit/LIBDIR, token, cards)
        decks[acquisition] = BatchDeck(token, add_probes(original))
    return PreparedCase(point, cards, decks)


def selector_cards(text):
    lines = (line.strip() for line in text.splitlines() if line.strip())
    return tuple(line for line in lines if line.split(maxsplit=1)[0].lower() in ('.lib', '.temp'))


def read_acquisition(prepared, acquisition, invocation, version):
    """Read both outputs after checking the invocation's deck and completion."""
    probe.require_success(invocation.returncode, invocation.log)
    deck = prepared.decks[acquisition]
    path = invocation.directory / 'circuit.cir'
    if not path.is_file() or path.is_symlink():
        raise probe.ReadbackError('LDO_DECK_MISSING')
    saved = path.read_text(encoding='utf-8')
    if selector_cards(saved) != prepared.cards:
        raise probe.ReadbackError('SECTION_MISMATCH', 'invocation library or temperature cards differ')
    if saved != deck.text:
        raise probe.ReadbackError('DECK_MISMATCH')
    try:
        trace = measure.read_probed_batch(acquisition, invocation.directory, invocation.returncode,
                                          invocation.log, deck.token, prepared.point.temperature_c, version)
    except ValueError as exc:
        raise probe.ReadbackError('LDO_BATCH_READBACK', str(exc)) from exc
    if (invocation.directory / probe.READBACK).is_symlink():
        raise probe.ReadbackError('READBACK_SYMLINK')
    return trace, probe.read_probe(invocation)


def read_case(spec, prepared, invocations, version):
    """Collect the regulator score and probe readings from the same batches."""
    if invocations.keys() != prepared.decks.keys():
        raise ValueError('LDO_ACQUISITION_INVENTORY')
    traces, readings = {}, {}
    for acquisition in prepared.decks:
        traces[acquisition], readings[acquisition] = read_acquisition(
            prepared, acquisition, invocations[acquisition], version)
    try:
        score = measure.assess(spec, traces)
    except ValueError as exc:
        raise probe.ReadbackError('LDO_WAVEFORM_INVALID', str(exc)) from exc
    return CaseReadback(prepared.point, readings, score)


def run_case(spec, prepared, executable, version, work):
    point = prepared.point
    invocations = {}
    for i, (acquisition, deck) in enumerate(prepared.decks.items()):
        label = f'ldo-{point.corner}-{point.temperature_c}-{i}-{acquisition.kind}'
        invocations[acquisition] = probe.simulate(executable, work, label, deck.text)
    return read_case(spec, prepared, invocations, version)


def verified_row(point, readback, references, resistances):
    signatures = references[point.temperature_c]
    resistance = resistances[point.temperature_c]
    for acquisition, reading in readback.probes.items():
        result = probe.evaluate(point, reading, signatures, resistance)
        if result.diagnostics:
            raise probe.ReadbackError(result.diagnostics[0], f'{acquisition.kind}: {result.diagnostics}; '
                                      f'matched corners {result.matched_corners}; measured {asdict(reading)}')
    if readback.point != point:
        raise probe.ReadbackError('CONDITION_MISMATCH')

    # All acquisitions have verified the point. Show the first DC probe in the table.
    reading = next(iter(readback.probes.values()))
    measured = readback.score.measured
    dc, dropout, transient = (measured[kind] for kind in ('dc', 'dropout', 'transient'))
    margins = [result['phase_margin_deg'] for result in measured['ac'].values()]
    failed = list(readback.score.failed_checks)
    return dict(**asdict(point), probe=asdict(reading), verified_acquisitions=len(readback.probes),
                maximum_dc_error_v=dc['maximum_error_v'], line_span_v=dc['maximum_line_span_v'],
                load_span_v=dc['maximum_load_span_v'], iq_range_a=dc['iq_range_a'],
                dropout_headroom_v=dropout['headroom_v'], transient_excursion_v=transient['maximum_excursion_v'],
                recovery_s=transient['recovery_s'], minimum_phase_margin_deg=None if None in margins else min(margins),
                verdict='fail' if failed else 'pass', failed_checks=failed)


def inventory_errors(points, rows):
    """Require one row for each approved condition, regardless of row order."""
    expected = {(point.corner, point.temperature_c) for point in points}
    counts = Counter((row['corner'], row['temperature_c']) for row in rows)
    return [f'{diagnostic}: {corner}/{temperature}' for diagnostic, pairs in (
        ('MISSING_CONDITION', expected - counts.keys()),
        ('DUPLICATE_CONDITION', {pair for pair, count in counts.items() if count > 1}),
        ('UNEXPECTED_CONDITION', counts.keys() - expected),
    ) for corner, temperature in sorted(pairs)]


def native_controls(points, rows, readbacks, references, resistances):
    slow = selection.Condition('ss', 125)
    fast = selection.Condition('ff', -40)
    mixed = control_result('slow-hot-under-fast-cold-key', 'MOS_CORNER_MISMATCH', verified_row,
                           fast, readbacks[slow], references, resistances)
    missing = inventory_errors(points, [row for row in rows if row['corner'] != slow.corner])
    return [mixed, dict(control='missing-case', diagnostic='; '.join(missing) or 'ACCEPTED',
                        detected=missing == ['MISSING_CONDITION: ss/125'])]


def run(work):
    kit = (ROOT/'build/pdk').resolve()
    selected_release = kit_version()
    marker = kit/'tech/kit.json'
    error = 'select and install kit 1.4 or later with make pdk'
    try:
        metadata = read(marker) if marker.is_file() else None
    except (OSError, ValueError) as exc:
        raise ValueError(error) from exc
    if (selected_release < (1, 4) or not isinstance(metadata, dict)
            or metadata.get('version') != '.'.join(map(str, selected_release))):
        raise ValueError(error)
    if 'components' in metadata or 'selectable_versions' in metadata:
        try:
            selectable_versions(metadata)
        except ValueError as exc:
            raise ValueError(error) from exc
    if any(not (kit/path).resolve().is_relative_to(kit) for path in (SPEC, DESIGN, NETLIST)):
        raise ValueError('LDO_INPUT_OUTSIDE_INSTALLATION')
    if (kit/DESIGN).read_bytes() != (ROOT/DESIGN).read_bytes():
        raise ValueError('LDO_DESIGN_MISMATCH: installed design differs from the checkout')
    spec = bench.load_spec(kit/SPEC)
    design = generate.load_design(kit/DESIGN, spec)
    text = (kit/NETLIST).read_text(encoding='utf-8')
    points = approved_points(spec)
    measurements = dict(table=[])
    counts = dict(verified_cases=0, verified_acquisitions=0)
    try:
        prepared = {point: prepare(spec, point, kit, text, design) for point in points}
    except ValueError as exc:
        raise CheckFailure([str(exc)], counts, {}, measurements=measurements) from exc

    executable, version = probe.pinned_ngspice()
    versions = dict(ngspice=version)
    work = Path(mkdtemp(prefix='run-', dir=work))
    temperatures = {point.temperature_c for point in points}
    data = Inputs()
    resistances = {temperature: probe.expected_resistance(data, temperature) for temperature in temperatures}
    reference_points = [selection.Condition(corner, temperature)
                        for temperature in sorted(temperatures) for corner in probe.CORNERS]
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        references = references_for(pool, executable, work, kit, reference_points)

    table, readbacks = measurements['table'], {}
    errors = []
    for point, selected in prepared.items():
        label = f'{point.corner}/{point.temperature_c}'
        try:
            readback = run_case(spec, selected, executable, version, work)
            row = verified_row(point, readback, references, resistances)
        except ValueError as exc:
            errors.append(f'{label}: {exc}')
            continue
        table.append(row)
        readbacks[point] = readback
        errors.extend(f'{label}/{fault}' for fault in row['failed_checks'])

    counts.update(verified_cases=len(table), verified_acquisitions=sum(row['verified_acquisitions'] for row in table))
    errors.extend(inventory_errors(points, table))
    if not errors:
        controls = native_controls(points, table, readbacks, references, resistances)
        measurements['controls'] = controls
        counts['controls_verified'] = sum(control['detected'] for control in controls)
        errors.extend(f"{control['control']}: {control['diagnostic']}"
                      for control in controls if not control['detected'])
    if errors:
        measurements['diagnostics'] = errors
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    raise SystemExit(main(NAME, run))
