#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the SRAM Verilog views and replay the routed core's settled traces."""
from hashlib import sha256
import json
from os import fstat
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import main, write_json
from checks.digital.simulation import rising_samples
from checks.mixed.execution import timed_command
from checks.sram.core.bench import CORNERS_VT
from checks.sram.functional.scoreboard import (
    TraceMismatch, compare_replay, compare_trace, expected_trace, replay_samples, stimulus,
)
from generators.klayout.manifest import executable
from generators.sram.contract import load_contract
from generators.sram.verilog import write


CORE_RECEIPT = 'core-export.json'
CORE_STIMULUS = 'stimulus.json'
YOSYS_HANG_GUARD_S = 60


def core_result_export(result, contract):
    if not isinstance(result, dict) or result.get('name') != 'sram/core' or result.get('status') != 'pass':
        raise ValueError('SRAM replay requires a passing core check result')
    measurements = result.get('measurements', {})
    if not isinstance(measurements, dict) or measurements.get('contract_sha256') != contract.sha256:
        raise ValueError('Stale SRAM core result: contract SHA-256 mismatch')
    corners = measurements.get('corner_traces', {})
    if not isinstance(corners, dict) or corners.keys() != CORNERS_VT.keys() or any(
        not isinstance(row, dict) or type(row.get('cycles')) is not int
        or row['cycles'] <= 0 or row.get('failed_cycles') != 0
        for row in corners.values()
    ):
        raise ValueError('SRAM core result has incomplete or failed corner histories')
    names = {CORE_STIMULUS, *(f'{corner}-trace.json' for corner in corners)}
    files = measurements.get('export_sha256')
    if (not isinstance(files, dict) or files.keys() != names
            or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value)
                   for value in files.values())):
        raise ValueError('SRAM core result is missing valid trace or stimulus digests')
    return corners, files


def require_fresh(path, modified_ns, started_ns):
    if modified_ns < started_ns:
        raise ValueError(f'Stale SRAM core export {path.name}: predates the core run')


def record_core_export(core, result_path, receipt, started_ns):
    """Publish the producer's digests only for files from this run."""
    contract = load_contract()
    with result_path.open('rb') as stream:
        require_fresh(result_path, fstat(stream.fileno()).st_mtime_ns, started_ns)
        result = stream.read()
    _, files = core_result_export(json.loads(result), contract)
    for name in files:
        path = core / name
        require_fresh(path, path.stat().st_mtime_ns, started_ns)
    write_json(receipt, dict(contract_sha256=contract.sha256, core_result_sha256=sha256(result).hexdigest(),
                             files=files))


def export_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise FileNotFoundError(f'Missing SRAM core export {path.name}') from None


def verified_json(path, digest):
    raw = export_bytes(path)
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f'Stale SRAM core export {path.name}: SHA-256 mismatch')
    return json.loads(raw)


def load_core_replay(core, result_path, receipt_path, contract):
    receipt = json.loads(export_bytes(receipt_path))
    if not isinstance(receipt, dict) or receipt.get('contract_sha256') != contract.sha256:
        raise ValueError('Stale SRAM core export receipt: contract SHA-256 mismatch')
    result = verified_json(result_path, receipt.get('core_result_sha256'))
    corners, files = core_result_export(result, contract)
    if receipt.get('files') != files:
        raise ValueError('SRAM core export receipt differs from producer digests')

    export = verified_json(core / CORE_STIMULUS, files[CORE_STIMULUS])
    if export.get('contract_sha256') != contract.sha256 or tuple(export.get('terminals', ())) != contract.terminals:
        raise ValueError('Stale SRAM core stimulus: contract or terminal order differs')
    samples = tuple(replay_samples(contract, export))
    histories = {}
    for corner, summary in corners.items():
        name = f'{corner}-trace.json'
        trace = verified_json(core / name, files[name])
        measured = decode_corner(contract, corner, summary['cycles'], export['sampled_pin_levels'], trace)
        histories[corner] = samples, measured
    return histories


def decode_corner(contract, corner, cycles, stimulus_pins, trace):
    if len(stimulus_pins) != cycles or len(trace) != cycles:
        raise ValueError(f'{corner}: expected {cycles} exported cycles')
    ports = {port['role']: port for port in contract.data['ports_in_order']}
    bits = {role: contract.port_bits[port['name']] for role, port in ports.items()}
    edge_roles = ('select', 'write_enable', 'word_address', 'write_data')
    edge_bits = {pin for role in edge_roles for pin in bits[role]}
    edge_order = [pin for pin in contract.terminals if pin in edge_bits]
    sample_level = int(contract.data['sample']['edge'] == 'rising')
    fixed = {bits['clock'][0]: sample_level, bits['primary_power'][0]: 1, bits['primary_ground'][0]: 0}
    measured = []
    for cycle, (pins, row) in enumerate(zip(stimulus_pins, trace, strict=True)):
        label = f'{corner} cycle {cycle}'
        if type(row.get('cycle')) is not int or row['cycle'] != cycle or row.get('errors') != []:
            raise ValueError(f'{label}: unordered or failed transistor sample')
        if len(pins) != len(contract.terminals):
            raise ValueError(f'{label}: wrong number of stimulus pins')
        levels = dict(zip(contract.terminals, pins, strict=True))
        edge = row.get('sampled_inputs', ())
        if (any(type(levels[pin]) is not int or levels[pin] != value for pin, value in fixed.items())
                or any(levels[pin] is not None for pin in bits['read_data'])
                or len(edge) != len(edge_order)
                or any(type(bit) is not int or bit not in (0, 1) for bit in edge)
                or any(type(levels[pin]) is not int for pin in edge_order)
                or list(edge) != [levels[pin] for pin in edge_order]):
            raise ValueError(f'{label}: measured edge pins differ from exported stimulus')
        dout = row.get('measured_dout', ())
        if len(dout) != len(bits['read_data']) or any(
            bit is not None and (type(bit) is not int or bit not in (0, 1)) for bit in dout
        ):
            raise ValueError(f'{label}: invalid settled transistor DOUT')
        measured.append(''.join('x' if bit is None else str(bit) for bit in dout))
    return measured


def yosys(work, label, script):
    path = work / f'{label}.ys'
    path.write_text(script, encoding='ascii')
    timed_command([executable('yosys'), '-Q', '-T', '-s', path.name], work/f'{label}.log',
                  mode='functional', cwd=work, timeout=YOSYS_HANG_GUARD_S)


def elaborate(view, label):
    work = view.parent
    netlist = f'{label}.json'
    yosys(work, label, f'read_verilog {view.name}\nproc\nwrite_json {netlist}\n')
    return json.loads((work / netlist).read_text())


def check_ports(actual, contract):
    ports = contract.data['ports_in_order']
    expected_names = tuple(port['name'] for port in ports)
    missing = [name for name in expected_names if name not in actual]
    if missing:
        raise AssertionError(f'Missing port(s): {", ".join(missing)}')
    extra = [name for name in actual if name not in expected_names]
    if extra:
        raise AssertionError(f'Unexpected port(s): {", ".join(extra)}')
    assert tuple(actual) == expected_names, f'Port order: expected {expected_names}, got {tuple(actual)}'
    seen = set()
    for port in ports:
        name = port['name']
        pin = actual[name]
        bits = pin['bits']
        assert pin['direction'] == port['direction'], (
            f'{name}: expected direction {port["direction"]}, got {pin["direction"]}')
        assert len(bits) == port['width'], f'{name}: expected width {port["width"]}, got {len(bits)}'
        left, right = port.get('range', (0, 0))
        offset = pin.get('offset', 0)
        high = offset + len(bits) - 1
        observed = (offset, high) if pin.get('upto', 0) else (high, offset)
        assert observed == (left, right), f'{name}: expected range [{left}:{right}], got {observed}'
        assert not pin.get('signed', 0), f'{name}: expected unsigned port'
        # Yosys stores each packed vector least-significant bit first.
        for terminal, bit in zip(reversed(contract.port_bits[name]), bits, strict=True):
            assert type(bit) is int and bit not in seen, f'{terminal}: constant or aliased port bit'
            seen.add(bit)


def check_view(netlist, contract, *, blackbox):
    master = contract.data['master']
    modules = netlist['modules']
    assert set(modules) == {master}, f'Expected only module {master}, got {tuple(modules)}'
    module = modules[master]
    check_ports(module['ports'], contract)
    is_blackbox = bool(int(module['attributes'].get('blackbox', '0'), 2))
    assert is_blackbox == blackbox, f'{master}: expected black box = {blackbox}'
    if blackbox:
        assert not module['cells'] and not module.get('memories'), f'{master}: stub contains logic'


def caller_source(contract):
    declarations = []
    connections = []
    for port in contract.data['ports_in_order']:
        name = port['name']
        packed = ''
        if 'range' in port:
            left, right = port['range']
            packed = f'[{left}:{right}] '
        declarations.append(f'  {port["direction"]} {packed}{name}')
        connections.append(name)
    ports = ',\n'.join(declarations)
    pins = ', '.join(connections)
    return f'module sram_caller(\n{ports}\n);\n  {contract.data["master"]} dut({pins});\nendmodule\n'


def check_caller(stub, contract):
    work = stub.parent
    (work / 'caller.v').write_text(caller_source(contract), encoding='ascii')
    yosys(work, 'caller', f'read_verilog {stub.name} caller.v\n'
          'synth -top sram_caller -flatten\ncheck -assert\nwrite_json caller.json\n')
    modules = json.loads((work / 'caller.json').read_text())['modules']
    top = modules['sram_caller']
    check_ports(top['ports'], contract)
    cells = top['cells']
    master = contract.data['master']
    assert set(cells) == {'dut'} and cells['dut']['type'] == master, (
        f'{master}: expected one surviving black-box instance')
    cell = cells['dut']
    assert cell['port_directions'] == {name: port['direction'] for name, port in top['ports'].items()}
    assert cell['connections'].keys() == top['ports'].keys(), 'Caller instance port names differ'
    for name, pin in top['ports'].items():
        terminals = reversed(contract.port_bits[name])
        for terminal, external, instance in zip(terminals, pin['bits'], cell['connections'][name], strict=True):
            assert external == instance, f'Caller instance connection differs at {terminal}'


def input_vectors(inputs, sample):
    access = sample.access
    values = dict(clock=sample.clock, word_address=access.address, write_data=access.data,
                  select=access.selected, write_enable=access.writing)
    vectors = []
    for port in inputs:
        value = values[port['role']]
        if 'active' in port:
            value = port['active'] if value else 1 - port['active']
        vectors.append(f'{value:0{port["width"]}b}')
    return tuple(vectors)


def bench_source(contract, samples):
    """Use a separate tick to advance one settled stimulus sample at a time."""
    ports = contract.data['ports_in_order']
    inputs = [port for port in ports if port['direction'] == 'input']
    driven = {port['role']: f'pin_{port["role"]}' for port in inputs}
    connections = {**driven, 'read_data': 'observed',
                   'primary_power': "1'b1", 'primary_ground': "1'b0"}
    pins = ', '.join(f'.{port["name"]}({connections[port["role"]]})' for port in ports)
    width = contract.data['bits_per_word']
    index_width = (len(samples) - 1).bit_length()
    lines = [f'module sram_stimulus(input tick, output [{width - 1}:0] observed);',
             f'  reg [{index_width - 1}:0] step = 0;']
    for port in inputs:
        packed = f'[{port["width"] - 1}:0] ' if port['width'] > 1 else ''
        lines.append(f'  reg {packed}{driven[port["role"]]};')
    lines += [f'  {contract.data["master"]} dut({pins});',
              '  always @(negedge tick) step <= step + 1;',
              '  always @* begin', '    case (step)']
    lhs = '{' + ', '.join(driven.values()) + '}'
    vector_width = sum(port['width'] for port in inputs)
    for index, sample in enumerate(samples):
        vector = ''.join(input_vectors(inputs, sample))
        case = f"{index_width}'d{index}" if index < len(samples) - 1 else 'default'
        lines.append(f"      {case}: {lhs} = {vector_width}'b{vector};")
    return '\n'.join([*lines, '    endcase', '  end', 'endmodule', ''])


def simulate(view, contract, samples, label='clocked'):
    bench = view.parent / f'{label}-stimulus.v'
    bench.write_text(bench_source(contract, samples), encoding='ascii')
    name = f'{view.stem}-{label}'
    wave = f'{name}.vcd'
    yosys(view.parent, name + '-sim', f'read_verilog {view.name} {bench.name}\n'
          'hierarchy -check -top sram_stimulus\nproc\nflatten\nopt_clean\nmemory_map\n'
          f'sim -clock tick -n {len(samples)} -vcd {wave} sram_stimulus\n')
    ports = [p for p in contract.data['ports_in_order'] if p['direction'] != 'output']
    signals = [f'dut.{port["name"]}' for port in ports]
    terminals = [pin for port in ports for pin in contract.port_bits[port['name']]]
    rows = rising_samples(view.parent / wave, 'tick', ('step', 'observed', *signals))
    assert len(rows) == len(samples), f'{name}: expected {len(samples)} samples, got {len(rows)}'
    for index, ((step, _, *pins), sample) in enumerate(zip(rows, samples, strict=True)):
        assert int(step, 2) == index, f'{name}: wrong stimulus step at sample {index}'
        if sample.exported_pins is None:
            expected = ''.join(input_vectors([p], sample)[0] if p['direction'] == 'input'
                               else str(int(p['role'] == 'primary_power')) for p in ports)
        else:
            expected = sample.exported_pins
        for pin, want, got in zip(terminals, expected, ''.join(pins), strict=True):
            assert want == got, f'{name}: cycle {sample.cycle}, sample {index}: {pin} expected {want}, got {got}'
    return [row[1] for row in rows]


def replace_once(text, old, new):
    assert text.count(old) == 1, f'Cannot apply control at {old!r}'
    return text.replace(old, new)


def fault_views(behavior, contract):
    ports = {port['role']: port for port in contract.data['ports_in_order']}
    address = ports['word_address']['name']
    data = ports['write_data']['name']
    output = ports['read_data']['name']
    source = behavior.read_text(encoding='ascii')
    read = re.search(rf'\b{output} <= (\w+\[{address}\]);', source)
    assert read, f'Cannot locate {output} read for controls'
    word = read[1]
    write_assignment = f'{word} <= {data};'
    path = behavior.parent

    swapped = '{' + ', '.join(f'{word}[{i}]' for i in sorted(ports['read_data']['range'])) + '}'
    assert source.count(word) == 2, 'Cannot apply address alias to both memory accesses'
    aliased_address = f"{{1'b0, {address}[0]}}"
    faults = {
        'swapped-read-bits': replace_once(source, read[0], f'{output} <= {swapped};'),
        'address-alias': source.replace(word, word.replace(f'[{address}]', f'[{aliased_address}]')),
        'write-changes-output': replace_once(source, write_assignment,
                                              f'begin\n          {write_assignment}\n'
                                              f'          {read[0]}\n        end'),
    }
    # A falling select during clock high spoils the next read.
    select = ports['select']['name']
    clock = ports['clock']['name']
    drop = 'negedge' if ports['select']['active'] else 'posedge'
    edge = '  always @('
    faulty_hold = replace_once(source, edge, f'  reg dropped_while_high;\n'
                               f'  always @({drop} {select}) dropped_while_high <= {clock};\n' + edge)
    faults['select-dropped-high'] = replace_once(faulty_hold, read[0],
        f"{output} <= (dropped_while_high === 1'b1) ? 0 : {word};")
    views = {}
    for label, fault in faults.items():
        view = path / f'{label}.v'
        view.write_text(fault, encoding='ascii')
        views[label] = view
    return views


def simulate_controls(views, contract, samples, expected, bits):
    controls = (
        ('swapped-read-bits', 'read', 1, '01', '10'),
        ('address-alias', 'read', 1, '01', '11'),
        ('write-changes-output', 'write', 0, '10', '00'),
    )
    detected = {}
    for label, mode, addr, want, got in controls:
        actual = simulate(views[label], contract, samples)
        try:
            compare_trace(samples, expected, actual, bits)
        except TraceMismatch as exc:
            sample = exc.sample
            assert (sample.phase, sample.access.mode, sample.access.address, exc.expected, exc.actual) == (
                'sample edge', mode, addr, want, got), f'{label}: unexpected mismatch: {exc}'
            detected[label] = str(exc)
        else:
            raise AssertionError(f'{label}: fault escaped simulation')
    return detected


def missing_select_control(stub, contract):
    select = next(port['name'] for port in contract.data['ports_in_order'] if port['role'] == 'select')
    source = stub.read_text(encoding='ascii')
    # Yosys must still be able to elaborate the fault copy as Verilog.
    declaration = f'  input {select}'
    broken = (replace_once(source, declaration + ',\n', '') if declaration + ',\n' in source
              else replace_once(source, ',\n' + declaration + '\n', '\n'))
    view = stub.parent / 'missing-select.v'
    view.write_text(broken, encoding='ascii')
    try:
        check_view(elaborate(view, 'missing-select'), contract, blackbox=True)
    except AssertionError as exc:
        assert str(exc) == f'Missing port(s): {select}', f'missing-select: unexpected failure: {exc}'
        return str(exc)
    raise AssertionError(f'missing-select: omitted {select} escaped the interface check')


def changed_trace_control(work, core, core_result, receipt, contract, corner):
    name = f'{corner}-trace.json'
    with TemporaryDirectory(prefix='changed-trace-', dir=work) as directory:
        copy = Path(directory)
        for basename in json.loads(receipt.read_bytes())['files']:
            raw = (core / basename).read_bytes()
            if basename == name:
                assert raw.endswith(b'\n'), f'{name}: expected a trailing newline for the byte control'
                raw = raw[:-1] + b' '
            (copy / basename).write_bytes(raw)
        try:
            load_core_replay(copy, core_result, receipt, contract)
        except ValueError as exc:
            assert str(exc) == f'Stale SRAM core export {name}: SHA-256 mismatch', str(exc)
            return str(exc)
    raise AssertionError(f'{name}: changed trace byte escaped the receipt check')


def replay_corner(view, contract, history, measured, corner, bits):
    data = contract.data
    reference = expected_trace(history, data['words'], data['bits_per_word'],
                               int(data['sample']['edge'] == 'rising'))
    actual = simulate(view, contract, history, f'replay-{corner}')
    return compare_replay(history, reference, actual, measured, bits, corner)


def replay_controls(views, behavior, contract, history, measured, bits):
    corner = 'tt'
    flipped = measured.copy()
    flipped[1] = '00'
    faults = (
        ('address-alias', views['address-alias'], measured, 'Verilog', 9, (bits[1],), '00'),
        ('swapped-read-bits', views['swapped-read-bits'], measured, 'Verilog', 1, bits, '10'),
        ('select-dropped-high', views['select-dropped-high'], measured, 'Verilog', 1, (bits[1],), '00'),
        ('changed-transistor-bit', behavior, flipped, 'transistor', 1, (bits[1],), '00'),
    )
    controls = {}
    for name, view, trace, source, cycle, differing, got in faults:
        try:
            replay_corner(view, contract, history, trace, corner, bits)
        except TraceMismatch as exc:
            assert (exc.label, exc.sample.cycle, exc.sample.phase, exc.differing, exc.expected, exc.actual) == (
                f'{corner} {source} versus scoreboard', cycle, 'settled', differing, '01', got
            ), f'{name}: unexpected mismatch: {exc}'
            controls[f'replay-{name}'] = str(exc)
        else:
            raise AssertionError(f'{corner} {name}: fault escaped core replay')
    return controls


def run(work):
    contract = load_contract()
    core = work.with_name('core')
    core_result = core.with_suffix('.json')
    receipt = work / CORE_RECEIPT
    histories = load_core_replay(core, core_result, receipt, contract)
    behavior, stub = write(work, contract)
    data = contract.data
    output = next(port['name'] for port in data['ports_in_order'] if port['role'] == 'read_data')
    bits = contract.port_bits[output]
    replay = {}
    for corner, (history, measured) in histories.items():
        known = replay_corner(behavior, contract, history, measured, corner, bits)
        replay[corner] = dict(cycles=len(measured), compared_transistor_bits=known)

    rtl = elaborate(behavior, 'behavior')
    check_view(rtl, contract, blackbox=False)
    check_view(elaborate(stub, 'blackbox'), contract, blackbox=True)
    check_caller(stub, contract)
    words, width = data['words'], data['bits_per_word']
    sample_level = int(data['sample']['edge'] == 'rising')
    samples = tuple(stimulus(words, width, sample_level))
    expected = expected_trace(samples, words, width, sample_level)
    actual = simulate(behavior, contract, samples)
    compare_trace(samples, expected, actual, bits)
    views = fault_views(behavior, contract)
    controls = simulate_controls(views, contract, samples, expected, bits)
    controls['missing-select'] = missing_select_control(stub, contract)
    corner = 'tt'
    history, measured = histories[corner]
    controls.update(replay_controls(views, behavior, contract, history, measured, bits))
    controls['changed-trace-byte'] = changed_trace_control(work, core, core_result, receipt, contract, corner)
    write_json(work / 'observations.json', dict(contract_sha256=contract.sha256,
               core_export_receipt_sha256=sha256(receipt.read_bytes()).hexdigest(), replay=replay, controls=controls))
    return dict(counts=dict(verilog_views=2, synthesized_instances=1, simulation_samples=len(samples),
                            replay_corners=len(replay), replay_cycles=sum(row['cycles'] for row in replay.values()),
                            compared_transistor_bits=sum(row['compared_transistor_bits'] for row in replay.values()),
                            negative_controls=len(controls)),
                tool_versions=dict(yosys=rtl['creator'].removeprefix('Yosys ')))


if __name__ == '__main__':
    sys.exit(main('sram/functional', run))
