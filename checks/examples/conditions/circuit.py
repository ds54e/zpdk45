# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pair the installed inverter's DC sweep with its electrical condition proof."""
from collections import Counter
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re

from checks.common import ROOT
from checks.examples import waveforms
from checks.examples.conditions import probe, selection
from examples.analog.sim import benches, netlist


BENCH = 'inv_dc'
NETLIST = Path('examples/analog/netlist/inv.spice')
NOMINAL = selection.Condition('tt', 27)
POINTS = tuple(selection.Condition(corner, t)
               for t in selection.TEMPERATURES_C for corner in probe.CORNERS)
DECK_FILE = 'circuit.cir'


@dataclass(frozen=True)
class InverterRun:
    point: selection.Condition
    kit: Path
    deck: str
    cards: tuple[str, ...]
    metadata: dict


def installed_netlist(kit):
    kit = Path(kit).resolve()
    path = kit / NETLIST
    if not path.resolve().is_relative_to(kit):
        raise ValueError('INVERTER_OUTSIDE_INSTALLATION')
    return _read_output(path, 'INVERTER', 'utf-8')


def prepare(point, kit, text):
    """Build the sole accepted deck from the installed subcircuit and DC bench."""
    kit = Path(kit).resolve()
    cards = selection.select_for_circuit(point, kit, text)
    actual = selection.validate_circuit(text)
    design = netlist.load('inv')
    header = next(card for card in selection._cards(text) if card[0].lower() == '.subckt')
    if header[1:] != [netlist.circuit_name('inv'), *design['pins']]:
        raise ValueError('INVERTER_PORT_INVENTORY')
    expected = netlist.specification(design)
    actual_devices = {item['name']: item for item in actual['devices']}
    expected_devices = {item['name']: item for item in expected['devices']}
    if actual_devices != expected_devices:
        raise ValueError('INVERTER_DEVICE_INVENTORY')

    library_dir = kit / 'libs.tech/ngspice'
    bench, metadata = benches.deck(BENCH, text, point.corner, point.temperature_c, library_dir)
    if tuple(bench.splitlines()[1:4]) != cards:
        raise ValueError('SECTION_MISMATCH: generated bench selectors differ')
    body, _, control = bench.rpartition('\n.control\n')
    commands, end, tail = control.partition('\nquit 0\n')
    if not body or not end or tail != '.endc\n.end\n':
        raise ValueError('UNEXPECTED_BENCH_CONTROL')
    deck = probe.with_operating_point(probe.insert_probes(body+'\n.end\n'),
                                      (*probe.readback_commands(), *commands.splitlines()))
    return InverterRun(point, kit, deck, cards, metadata)


def probe_measurement(point, invocation, references, resistances):
    """Read and score the isolated operating point against the requested point."""
    reading = probe.read_probe(invocation)
    currents = references[point.temperature_c]
    resistance = resistances[point.temperature_c]
    evaluation = probe.evaluate(point, reading, currents, resistance)
    n_ref, p_ref = currents[point.corner]
    return dict(
        requested=asdict(point), **asdict(evaluation), exit_code=invocation.returncode,
        run_directory=invocation.directory.relative_to(ROOT).as_posix(),
        measured=dict(**asdict(reading), resistance_ohm=reading.resistance_ohm),
        reference=dict(temperature_c=point.temperature_c, n_current_a=n_ref, p_current_a=p_ref,
                       resistor_current_a=-probe.SUPPLY_V / resistance, resistance_ohm=resistance))


def _read_output(path, label, encoding):
    try:
        return path.read_text(encoding=encoding)
    except FileNotFoundError:
        raise probe.ReadbackError(label+'_MISSING') from None
    except UnicodeDecodeError:
        raise probe.ReadbackError(label+'_ENCODING') from None


def _library_labels(cards, kit):
    labels = []
    for card in cards:
        match = re.fullmatch(r'\s*\.lib\s+"([^"]+)"\s+([a-z0-9_]+)\s*', card, re.I)
        if match is None:
            labels.append('<invalid .lib card>')
            continue
        filename, section = match.groups()
        path = Path(filename)
        if path.is_relative_to(kit):
            filename = path.relative_to(kit).as_posix()
        elif path.is_absolute():
            filename = f'<outside kit>/{path.name}'
        else:
            filename = f'<relative selector>/{filename}'
        labels.append(f'{filename} {section}')
    return tuple(labels)


def read(run, invocation, references, resistances):
    """Return a verified row from the deck and both outputs of one invocation."""
    probe.require_success(invocation.returncode, invocation.log)
    text = _read_output(invocation.directory / DECK_FILE, 'DECK', 'utf-8')
    libraries = tuple(line for line in text.splitlines() if line.lstrip().lower().startswith('.lib'))
    if libraries != run.cards[:2]:
        expected = _library_labels(run.cards[:2], run.kit)
        found = _library_labels(libraries, run.kit)
        raise probe.ReadbackError('SECTION_MISMATCH', f'expected {expected}, found {found}')
    if text != run.deck:
        raise probe.ReadbackError('DECK_MISMATCH')
    row = probe_measurement(run.point, invocation, references, resistances)
    waveform = _read_output(invocation.directory / run.metadata['waveform'], 'WAVEFORM', 'ascii')
    score = waveforms.assess(invocation.returncode, invocation.log, waveform, run.metadata)
    if score['errors']:
        raise probe.ReadbackError('WAVEFORM_INVALID', ', '.join(score['errors']))
    if row['diagnostics']:
        raise probe.ReadbackError(row['diagnostics'][0],
                                  f"{row['diagnostics']}; matched corners {row['matched_corners']}; "
                                  f"mismatched polarities {row['mismatched_polarities']}; measured {row['measured']}")

    outcome = dict(points=score['points'], **score['measured'])
    if run.point == NOMINAL:
        expected = json.loads((ROOT / 'checks/examples/expected.json').read_text())
        expected['outcomes'] = {BENCH: expected['outcomes'][BENCH]}
        if differences := waveforms.compare([score], expected):
            raise probe.ReadbackError('INVERTER_OUTCOME_MISMATCH', ', '.join(differences))
        outcome['failed_checks'] = score['failed_checks']
    selected = []
    for card in libraries:
        _, path, section = card.split('"')
        selected.append(dict(library=Path(path).name, section=section.strip()))
    return dict(**row, libraries=selected, circuit=outcome)


def inventory_errors(rows):
    """Require exactly one verified row for each approved pair in any order."""
    pairs = Counter((row['requested']['corner'], row['requested']['temperature_c']) for row in rows)
    expected = {(point.corner, point.temperature_c) for point in POINTS}
    return [f'{code}: {corner}/{temperature}' for code, failures in (
        ('MISSING_CONDITION', expected - pairs.keys()),
        ('DUPLICATE_CONDITION', {pair for pair, count in pairs.items() if count > 1}),
        ('UNEXPECTED_CONDITION', pairs.keys() - expected),
    ) for corner, temperature in sorted(failures)]
