# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the installed thick-oxide symbols in nominal and loaded DC benches."""
from collections import Counter
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re

from checks.common import ROOT
from checks.models.thkox import bench, criteria, loaded
from checks.models.thkox import loaded_bench as fixture
from checks.schematic import installed
from checks.schematic.oracle import active_lines, normalize_device_line, swap_pins
from generators.symbols import generate as symbols, schematic
from models.fit.thkox import inputs, nominal
from models.fit.thkox.library import LIBRARY


SELECTORS = ('zpdk45_thkox.lib', 'zpdk45_mc.lib', 'zpdk45_hvt_x.lib')
SPICE_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
STEERING = {
    f'steer_{p}_{side}': (p, (f'pad_{side}', f'buffer_{side}', source, body))
    for p, source, body in (('n', 'sink', 'vss'), ('p', 'feed', 'raw'))
    for side in loaded.PADS
}
# The reference and symbol-based loaded circuits use ngspice's default
# operating-point convergence tolerances.
RELTOL, VNTOL, ABSTOL = 1e-3, 1e-6, 1e-12


def netlist_cards(text):
    """Read the circuit of a complete Xschem netlist past its physical title."""
    _, _, circuit = text.partition('\n')
    return [line for raw in circuit.split('\n')
            if (line := raw.strip(' \t\r')) and not line.startswith('*')]


def check_call(call, device, width, length):
    if not call.isascii():
        raise ValueError('requires an ASCII instance card')
    if any(token in call for token in ('@', '{', '}', 'tcleval')):
        raise ValueError('unexpanded native expression')
    fields = re.split(r'[ \t]+', call)
    wrapper = device + '_x'
    if len(fields) < 10:
        raise ValueError('requires four ordered D/G/S/B pins and four parameters')
    if fields[5] != wrapper:
        raise ValueError(f'requires guarded wrapper {wrapper}')
    try:
        params = {}
        for field in fields[6:]:
            name, value = field.split('=')
            if name in params:
                raise ValueError(f'repeated instance parameter {name}')
            if re.fullmatch(r"'[^']*'", value):
                value = normalize_device_line(value)
            if not SPICE_NUMBER.fullmatch(value):
                raise ValueError(f'invalid SPICE number {value!r}')
            params[name] = Decimal(value)
    except (ValueError, InvalidOperation) as exc:
        raise ValueError(f'invalid w/l/nf/m arguments: {exc}') from exc
    nm = Decimal('1e-9')
    expected = dict(w=Decimal(str(width)) * nm, l=Decimal(str(length)) * nm, nf=1, m=1)
    if params != expected:
        raise ValueError('w/l/nf/m mismatch')
    return fields[1:5]


def check_selectors(lines, library_dir):
    selectors = Counter(['.end', *(f'.lib {library_dir / name} tt' for name in SELECTORS)])
    if Counter(lines) != selectors:
        raise ValueError('thick-oxide or nominal core selector mismatch')


def check_wiring(text, device, width, length, library_dir, pins=('d', 'g', 's', 'b')):
    """Judge title-free cards independently of symbol generation."""
    lines = active_lines(text) if isinstance(text, str) else text
    calls = [line for line in lines if line[0] in 'mMxX']
    if not calls:
        raise ValueError(f'missing Xdut for {device}')
    if len(calls) != 1 or calls[0].split()[0] != 'Xdut':
        raise ValueError('requires one guarded Xdut call')
    observed = check_call(calls[0], device, width, length)
    if observed != list(pins):
        raise ValueError(f'ordered D/G/S/B mismatch: {observed}')
    check_selectors([line for line in lines if line != calls[0]], library_dir)


def prepare_unloaded(text, *wiring, pins=('d', 'g', 's', 'b')):
    """Validate the native circuit and return its cards for the unloaded deck."""
    cards = netlist_cards(text)
    check_wiring(cards, *wiring, pins=pins)
    return [line for line in cards if line != '.end']


def check_title_fault(text, name, clean, prepare, *args):
    """Move one required call to the title in a copy of a passing netlist."""
    _, _, circuit = text.partition('\n')
    lines = circuit.split('\n')
    index, = (i for i, line in enumerate(lines) if line.split()[:1] == [name])
    card = lines.pop(index)
    changed = '\n'.join([card, *lines])
    try:
        prepare(changed, *args)
    except ValueError as exc:
        refusal = str(exc)
        if not refusal.startswith(f'missing {name} '):
            raise AssertionError(f'{name} on the title line: unexpected refusal {refusal!r}') from exc
    else:
        raise AssertionError(f'accepted {name} on the title line')
    if prepare(text, *args) != clean:
        raise AssertionError(f'{name}: restored netlist changed the circuit cards')
    return refusal


def check_symbol_faults(native, path, label, symbol, *wiring):
    original = symbol.read_text()
    missing = [line for line in original.splitlines(keepends=True)
               if not (line.startswith('B 5 ') and '{name=B ' in line)]
    assert len(missing) + 1 == len(original.splitlines())
    device = wiring[0]
    controls = (
        ('swap_gd', swap_pins(original, 'G', 'D'), 'ordered D/G/S/B mismatch', ('g', 'd', 's', 'b')),
        ('swap_sb', swap_pins(original, 'S', 'B'), 'ordered D/G/S/B mismatch', ('d', 'g', 'b', 's')),
        ('raw_m', original.replace('format="@name @pinlist ' + device + '_x',
                                   'format="Mdut @pinlist ' + device),
         'requires one guarded Xdut call', ()),
        ('missing_b', ''.join(missing), 'requires four ordered D/G/S/B pins', ()),
    )
    diagnostics = {}
    for fault, changed, reason, swapped in controls:
        assert changed != original, fault
        try:
            symbol.write_text(changed)
            case = label + '-' + fault
            if fault == 'missing_b':
                directory = native.work / case
                directory.mkdir()
                proc = native.invoke('xschem',
                                     ['--rcfile', native.rc, '-r', '-n', '-s', '-q', '-x', '-o', directory, path],
                                     directory, 'xschem')
                assert proc.returncode and 'Error: undriven node: b' in proc.stderr + proc.stdout
                text = (directory / path.with_suffix('.spice').name).read_text()
            else:
                text = native.netlist_file(path, case)
        finally:
            symbol.write_text(original)
        try:
            prepare_unloaded(text, *wiring)
        except ValueError as exc:
            assert str(exc).startswith(reason), (fault, str(exc))
            diagnostics[fault] = str(exc)
        else:
            raise AssertionError(f'{label}: accepted {fault}')
        if swapped:
            prepare_unloaded(text, *wiring, pins=swapped)
    return diagnostics


def check_loaded_wiring(text, library_dir, sizes):
    lines = active_lines(text) if isinstance(text, str) else text
    calls = [line for line in lines if line[0] in 'mMxX']
    by_name = {line.split()[0]: line for line in calls}
    expected = {'X' + name for name in STEERING}
    if missing := expected - by_name.keys():
        raise ValueError(f'missing {", ".join(sorted(missing))} in loaded schematic')
    if len(calls) != len(expected):
        raise ValueError('loaded schematic requires one guarded X call per steering bank')
    for name, (polarity, pins) in STEERING.items():
        observed = check_call(by_name['X' + name], polarity + 'fet_thkox', *sizes[polarity])
        if observed[:3] != list(pins[:3]):
            raise ValueError(f'{name}: ordered D/G/S/B mismatch: {observed}')
        if observed[3] != pins[3]:
            raise ValueError(f'{name}: body_rail: B is on {observed[3]}, expected {pins[3]}')
    selectors = [line for line in lines if line[0] not in 'mMxX']
    check_selectors(selectors, library_dir)
    return by_name, [line for line in selectors if line != '.end']


def prepare_loaded(text, library_dir, sizes):
    """Validate the native circuit and return its calls and library selectors."""
    return check_loaded_wiring(netlist_cards(text), library_dir, sizes)


def use_symbol_calls(circuit, calls, selectors):
    """Bind each native call to the fixture's metered terminals as a subcircuit."""
    definitions, replacements = [], {}
    for name, (_, pins) in STEERING.items():
        group = circuit.banks[name]
        nets = tuple('0' if pin == 'vss' else pin for pin in pins)
        if group.nets != nets:
            raise ValueError(f'{name}: loaded fixture nets {group.nets}, expected {nets}')
        # A local port for each schematic net preserves the native X card
        # verbatim while keeping the fixture's per-bank ammeters in series.
        subckt = f'schematic_{name}'
        definitions.extend([f".subckt {subckt} {' '.join(pins)}", calls['X' + name], '.ends ' + subckt])
        for index in range(group.count):
            instance = f'x{name}{index}'
            replacements[instance] = f"{instance} {' '.join(group.pins.values())} {subckt}"
    title, *lines = circuit.lines
    cards = [replacements.pop(line.split()[0], line) for line in lines]
    if replacements:
        raise ValueError(f'missing loaded fixture calls: {list(replacements)}')
    circuit.lines = [title, *selectors, *definitions, *cards]


def compare_operating_points(reference, observed, label):
    if reference.keys() != observed.keys():
        raise ValueError(f'{label}: operating-point observation mismatch')
    maxima = dict(voltage_V=0.0, current_A=0.0)
    for vector, value in observed.items():
        wanted = reference[vector]
        delta = abs(value - wanted)
        voltage = vector.startswith('v(')
        # Use the solver's relative allowance plus its voltage or current
        # floor, including for vectors close to zero.
        tolerance = RELTOL * max(abs(value), abs(wanted)) + (VNTOL if voltage else ABSTOL)
        if delta > tolerance:
            raise ValueError(f'{label}: operating-point mismatch at {vector}: {value} vs {wanted} '
                             f'(difference {delta:g}, tolerance {tolerance:g})')
        key = 'voltage_V' if voltage else 'current_A'
        maxima[key] = max(maxima[key], delta)
    return maxima


def operating_point(native, circuit, label):
    audit = loaded.Audit()
    result = list(loaded.solve(circuit, loaded.OP, native.executables['ngspice'],
                               native.work / label, audit, label))
    if audit.failures:
        raise ValueError(f'{label}: {audit.failures}')
    (_, (point,)), = result
    return point


def check_steering_voltages(circuit, point, state):
    for name, (_, pins) in STEERING.items():
        for pin, local, net in zip('DGSB', circuit.banks[name].pins.values(), pins, strict=True):
            expected = loaded.v(point, '0' if net == 'vss' else net)
            actual = loaded.v(point, local)
            if loaded.difference(actual, expected):
                rule = 'body_rail' if pin == 'B' else 'terminal_voltage'
                raise ValueError(f'{state}: {name}: {rule}: {pin} is {actual} V, expected {expected} V on {net}')


def expect_wiring_fault(text, library_dir, sizes, reason):
    try:
        prepare_loaded(text, library_dir, sizes)
    except ValueError as exc:
        if str(exc).startswith(reason):
            return str(exc)
        raise AssertionError(f'expected {reason!r}, got {str(exc)!r}') from exc
    raise AssertionError(f'loaded schematic accepted fault: {reason}')


def check_range_fault(native, declaration, contracts, operating_points, rows, polarity, endpoint):
    changed = deepcopy(declaration)
    interval = changed['devices'][contracts[polarity]['name']]['VSB_V']
    interval[1 if polarity == 'n' else 0] = float(endpoint)
    suffix = '' if polarity == 'n' else '-p'
    path = native.work / f'thkox-loaded-narrow-range{suffix}.json'
    path.write_text(json.dumps(changed, indent=2) + '\n')
    ranges = loaded.read_range(path, contracts)['devices']
    expected = [('reverse_source', f'steer_{polarity}_{side}') for side in loaded.PADS]
    failures = []
    for drive, (circuit, point) in enumerate(operating_points):
        audit = loaded.Audit()
        loaded.output_state(circuit, point, drive, ranges, rows, audit)
        if [(f['rule'], f['device']) for f in audit.failures] != expected:
            raise AssertionError(f'drive {drive}: expected {expected} for narrowed VSB_V, got {audit.failures}')
        failures.extend(audit.failures)

    audit = loaded.Audit()
    for drive, (circuit, point) in enumerate(operating_points):
        loaded.output_state(circuit, point, drive, declaration['devices'], rows, audit)
    if audit.failures:
        raise AssertionError(f'{polarity}MOS VSB_V restored, got {audit.failures}')
    return dict(interval_V=interval, failures=failures)


def run_loaded(native, base):
    contracts = {p: inputs.contract(p) for p in 'np'}
    sizes = {p: fixture.loaded_geometry(contract) for p, contract in contracts.items()}
    declaration = loaded.read_range(native.pdk / loaded.DECLARATION, contracts)
    ranges = declaration['devices']
    rows = {(contract['name'], length): row
            for p, contract in contracts.items()
            for row in nominal.target(p)[3:5]
            for length in row['condition']['L_nm']}
    records = []
    for name, (p, pins) in STEERING.items():
        device = contracts[p]['name']
        width, length = sizes[p]
        records.append(dict(name='X' + name, contract=device, symbol=device + '.sym',
                            values=dict(W=width, L=length, NF=1, M=1), nets=dict(zip('DGSB', pins))))
    label = 'thkox-loaded'
    extra = f'C {{{symbols.MIXED_SYMBOL}}} 850 0 0 0 {{name=CORE}}\n'
    case = dict(base, instances=records, section='tt')
    text = native.netlist(case, label, extra=extra)
    calls, selectors = prepare_loaded(text, native.library_dir, sizes)
    title_fault = check_title_fault(text, 'Xsteer_n_plus', (calls, selectors),
                                    prepare_loaded, native.library_dir, sizes)

    audit = loaded.Audit()
    states, comparisons, operating_points = [], [], []
    paths = bench.libraries(native.library_dir)
    for drive in (0, 1):
        state_label = f'{label}-drive-{drive}'
        reference = fixture.output_circuit(paths, contracts, drive)
        baseline = operating_point(native, reference, state_label + '-reference')
        circuit = fixture.output_circuit([], contracts, drive)
        use_symbol_calls(circuit, calls, selectors)
        point = operating_point(native, circuit, state_label)
        comparisons.append(compare_operating_points(baseline, point, state_label))
        check_steering_voltages(circuit, point, state_label)
        states.append(loaded.output_state(circuit, point, drive, ranges, rows, audit))
        operating_points.append((circuit, point))
    swing = loaded.output_pair(audit, states)
    if audit.failures:
        raise ValueError(f'{label}: {audit.failures}')

    miswired = [dict(record, nets=dict(record['nets'], B='core'))
                if record['name'] == 'Xsteer_p_plus' else record for record in records]
    bad_body = native.netlist(dict(case, instances=miswired), label + '-core-body', extra=extra)
    body = expect_wiring_fault(bad_body, native.library_dir, sizes, 'steer_p_plus: body_rail:')
    symbol = native.symbol_dir / (contracts['p']['name'] + '.sym')
    original = symbol.read_text()
    try:
        symbol.write_text(swap_pins(original, 'S', 'B'))
        swapped = native.netlist_file(native.generated / (label + '.sch'), label + '-swap-sb')
    finally:
        symbol.write_text(original)
    order = expect_wiring_fault(swapped, native.library_dir, sizes, 'steer_p_plus: ordered D/G/S/B mismatch:')
    n_bounds = ranges[contracts['n']['name']]
    measured = criteria.number(states[0]['devices']['steer_n_plus']['VSB_V'])
    # Move the nMOS outer endpoint inward on the declaration's existing sweep grid.
    endpoint = max(step for step in fixture.reverse_axis(n_bounds)[1:-1] if step < measured)
    n_fault = check_range_fault(native, declaration, contracts, operating_points[:1], rows, 'n', endpoint)
    p_fault = check_range_fault(native, declaration, contracts, operating_points, rows, 'p', -.40)
    return dict(states=states, **swing, limits=ranges, max_differences=comparisons,
                solver_tolerance=dict(reltol=RELTOL, vntol_V=VNTOL, abstol_A=ABSTOL),
                controls=dict(core_body=body, swap_sb=order, narrowed_vsb=n_fault, narrowed_p_vsb=p_fault,
                              title_only_call=title_fault))


def run(native):
    relative = Path(loaded.DECLARATION)
    installed.validate_file(installed.installed_kit(ROOT), relative, ROOT / relative, copy_to=native.pdk)
    base = next(case for case in schematic.cases() if case['library'] == LIBRARY)
    results, faults = [], {}
    for index, record in enumerate(base['instances']):
        p = record['contract'][0]
        contract = inputs.contract(p)
        oxide, short_vt, long_vt, short_id, long_id = nominal.target(p)
        record = dict(record, name='Xdut', nets={pin: pin.lower() for pin in 'DGSB'})
        case = dict(base, instances=[record])
        label = f'thkox-{index}'
        path = native.generated / (label + '.sch')
        path.write_text(schematic.schematic(case, native.symbol_dir)
                        + f'C {{{symbols.MIXED_SYMBOL}}} 850 0 0 0 {{name=CORE}}\n')
        text = native.netlist_file(path, label)
        width, length = (record['values'][k] for k in ('W', 'L'))
        wiring = (p + 'fet_thkox', width, length, native.library_dir)
        cards = prepare_unloaded(text, *wiring)
        unloaded = bench.deck(contract, cards, oxide)
        currents, _, observed = bench.measure(
            native.executables['ngspice'], native.work / (label + '-sim'), contract,
            unloaded, float(width), int(length), oxide)
        vt, drive = (short_vt, short_id) if length in short_vt['condition']['L_nm'] else (long_vt, long_id)
        threshold = criteria.threshold(currents, vt['condition'], width, length)
        full = drive['condition']
        density = criteria.number(currents[full['VGS_V'], full['VDS_V']]) * 10**9 / width
        for value, row in ((threshold, vt), (density, drive)):
            if not criteria.number(row['tolerance']['min']) <= value <= criteria.number(row['tolerance']['max']):
                raise ValueError(f"{label} {row['id']}: measured {value}, residual {value-criteria.number(row['value'])}")
        results.append(dict(symbol=record['symbol'], W_nm=float(width), L_nm=int(length),
                            threshold_V=float(threshold), drive_uA_per_um=float(density),
                            geometry=observed['geometry']))

        if record['symbol'] not in faults:
            diagnostics = check_symbol_faults(
                native, path, label, native.symbol_dir / record['symbol'], *wiring)
            if index == 0:
                diagnostics['title_only_call'] = check_title_fault(text, 'Xdut', cards, prepare_unloaded, *wiring)
            assert width == 1000
            dut, = (card for card in cards if card.split()[0] == 'Xdut')
            # Exercise a DUT-shaped title while changing only the circuit call.
            assert prepare_unloaded('\n'.join([dut, *cards, '.end']), *wiring) == cards
            changed_dut, count = re.subn(r"(?<!\S)w='[^']+'(?=[ \t]|$)", 'w=0.00000_1', dut)
            assert count == 1, 'Expected one native width expression'
            changed_cards = [changed_dut if card == dut else card for card in cards]
            changed = '\n'.join([dut, *changed_cards, '.end'])
            try:
                prepare_unloaded(changed, *wiring)
            except ValueError as exc:
                assert str(exc) == "invalid w/l/nf/m arguments: invalid SPICE number '0.00000_1'", str(exc)
                diagnostics['invalid_width_token'] = str(exc)
            else:
                raise AssertionError(f'{label}: accepted invalid width token')

            driven = unloaded.replace('.control\n', 'Iaux d s DC 1e-9\n.control\n', 1)
            directory = native.work / (label + '-external-current')
            try:
                bench.measure(native.executables['ngspice'], directory, contract,
                              driven, float(width), int(length), oxide)
            except ValueError as exc:
                if str(exc) != 'unexpected unloaded bench element Iaux' or directory.exists():
                    raise
                diagnostics['external_current'] = str(exc)
            else:
                raise AssertionError(f'{label}: accepted external current source')
            faults[record['symbol']] = diagnostics

    duplicate = f'C {{model_selector_zpdk45_thkox_tt.sym}} 500 400 0 0 {{name=SECOND_SELECTOR}}\n'
    text = native.netlist(base, 'thkox-selector-conflict', extra=duplicate)
    native.selector_conflict(text, 'thkox-selector-conflict', 'thkox')
    return dict(simulations=results, swapped_symbols=list(faults), wiring_faults=faults,
                duplicate_selector_refused=True, loaded=run_loaded(native, base))
