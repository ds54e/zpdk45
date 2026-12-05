# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check shift/capture timing and serial stuck-at detection on a scan counter."""
import argparse
from dataclasses import dataclass
from itertools import product
from pathlib import Path
import re
from shutil import copyfile

from checks.cells.candidates.scan_counter import instances, replace_once
from checks.common import ROOT, job_budget, write_json
from checks.digital import scan_liberty
from checks.digital.scan_insertion import qualify as prototype
from generators.digital.flow import scripts
from generators.digital.flow.run import Runner
from generators.digital.liberty.config import CORNERS
from generators.digital.stdcells.install import LIBRARY, VERILOG_VIEW
from generators.klayout.manifest import executable

from .timing import check_timing


@dataclass(frozen=True)
class Fault:
    pin: str
    bit: int
    stuck: int

    @property
    def name(self):
        return f'{self.pin}{self.bit}-SA{self.stuck}'


def declared_faults(order):
    # D sites are combinational driver outputs. SI is a register input
    # branch, and Q is a register output stem shared with the counter logic.
    sites = (('D', 0), ('D', 2), ('SI', order[2]), ('Q', 1))
    return tuple(Fault(pin, bit, stuck) for (pin, bit), stuck in product(sites, (0, 1)))


def reference(order, stimuli, fault=None):
    """Model the counter recurrence and sample SO before each rising clock."""
    width = len(order)
    stuck_q = fault is not None and fault.pin == 'Q'
    state = ['x'] * width
    if stuck_q:
        state[fault.bit] = str(fault.stuck)
    trace = []
    for enable, serial, step in stimuli:
        output = state[order[-1]]
        if enable:
            incoming = [str(serial), *(state[bit] for bit in order[:-1])]
            for bit, value in zip(order, incoming, strict=True):
                state[bit] = value
        else:
            captured = (int(''.join(reversed(state)), 2) + step) % (1 << width)
            state = list(reversed(f'{captured:0{width}b}'))
        if fault is not None and (stuck_q or fault.pin == ('SI' if enable else 'D')):
            state[fault.bit] = str(fault.stuck)
        trace.append((output, ''.join(reversed(state))))
    return trace


def pattern_suite(order, faults):
    """Enumerate scan loads and step inputs in a fixed order, then cover all sites."""
    candidates = {}
    width = len(order)
    for code, step in product(range(1 << width), (0, 1)):
        stream = f'{code:0{width}b}'
        stimuli = prototype.vectors(stream, step)
        clean = prototype.unload(reference(order, stimuli))
        candidates[stream, step] = {fault for fault in faults
                                    if prototype.unload(reference(order, stimuli, fault)) != clean}

    selected, remaining = [], set(faults)
    while remaining:
        best = max(candidates, key=lambda pattern: len(candidates[pattern] & remaining))
        detects = candidates[best] & remaining
        if not detects:
            raise ValueError('No serial witness for ' + ', '.join(sorted(f.name for f in remaining)))
        selected.append(best)
        remaining -= detects

    # Remove redundant patterns and keep one fault whose only witness is the
    # pattern used in the omission control.
    for pattern in selected[:]:
        others = set().union(*(candidates[other] for other in selected if other != pattern))
        if candidates[pattern] <= others:
            selected.remove(pattern)
    omitted = selected[-1]
    covered = set().union(*(candidates[pattern] for pattern in selected[:-1]))
    planted = next(fault for fault in faults if fault not in covered)
    return selected, omitted, planted


def verify_trace(label, expected, actual):
    expected_so, scan_out = map(prototype.unload, (expected, actual))
    if expected_so != scan_out:
        raise ValueError(f'{label}: serial scan-out differs, expected {expected_so}, observed {scan_out}')
    if actual != expected:
        raise ValueError(f'{label}: shift/capture trace differs')
    return scan_out


def require_coverage(faults, observations):
    missed = []
    for fault in faults:
        detected = False
        for row in observations[fault]:
            clean, faulty = row['clean_so'], row['faulty_so']
            if any(len(bits) != prototype.WIDTH or set(bits) - {'0', '1'} for bits in (clean, faulty)):
                raise ValueError(f'{fault.name}: incomplete or undefined fault readback')
            detected |= clean != faulty
        if not detected:
            missed.append(fault.name)
    if missed:
        raise ValueError('Undetected stuck-at fault(s): ' + ', '.join(missed))


def driver(module, bit):
    outputs = [(cell['type'], name, pin)
               for name, cell in module['cells'].items() for pin, direction in cell['port_directions'].items()
               if direction == 'output' and cell['connections'][pin] == [bit]]
    if len(outputs) != 1:
        raise ValueError(f'Expected one driver for fault net {bit}')
    return outputs[0]


def clamp_output(text, cell, instance, pin, stuck):
    match, = (match for match in instances(text, cell) if match[2] == instance)
    connection, = re.findall(rf'\.{pin}\(([^()]+)\)', match[0])
    unused = 'fault_disconnected_driver'
    if re.search(rf'\b{unused}\b', text):
        raise ValueError(f'Fault injection wire already exists: {unused}')
    replaced = replace_once(match[0], f'.{pin}({connection})', f'.{pin}({unused})')
    body = replace_once(text, match[0], replaced)
    return replace_once(body, 'endmodule', f" wire {unused};\n assign {connection} = 1'b{stuck};\nendmodule")


def inject_fault(text, module, instance, fault):
    if fault.pin == 'SI':
        return prototype.rewire(text, instance, 'SI', f"1'b{fault.stuck}")
    bit, = module['cells'][instance]['connections'][fault.pin]
    cell, source, pin = driver(module, bit)
    if fault.pin == 'D' and cell == prototype.SCAN:
        raise ValueError(f'{fault.name}: expected a combinational driver')
    return clamp_output(text, cell, source, pin, fault.stuck)


def exercise_faults(runner, model, netlist, module, chain, order):
    faults = declared_faults(order)
    patterns, omitted, planted = pattern_suite(order, faults)
    instances_by_bit = dict(zip(order, chain, strict=True))
    clean_outputs = {}
    for index, pattern in enumerate(patterns):
        stimuli = prototype.vectors(*pattern)
        trace = prototype.simulate(runner, model, netlist, f'pattern-{index}-clean', stimuli)
        clean_outputs[pattern] = verify_trace(f'Pattern {pattern}', reference(order, stimuli), trace)

    observations, rows = {}, []
    source = netlist.read_text()
    for fault in faults:
        instance = instances_by_bit[fault.bit]
        net = runner.out/(fault.name+'.v')
        net.write_text(inject_fault(source, module, instance, fault))
        trials = []
        for index, pattern in enumerate(patterns):
            stimuli = prototype.vectors(*pattern)
            label = f'{fault.name}-pattern-{index}'
            actual = prototype.simulate(runner, model, net, label, stimuli)
            faulty_so = verify_trace(label, reference(order, stimuli, fault), actual)
            trials.append(dict(load=pattern[0], step=pattern[1],
                               clean_so=clean_outputs[pattern], faulty_so=faulty_so))
        observations[fault] = trials
        rows.append(dict(fault=fault.name, instance=instance, trials=trials))

    require_coverage(faults, observations)
    reduced = {fault: [row for row in observations[fault] if (row['load'], row['step']) != omitted]
               for fault in faults}
    rejection = prototype.require_rejection(lambda: require_coverage(faults, reduced), 'Undetected stuck-at fault(s)')
    if planted.name not in rejection.split(': ', 1)[1].split(', '):
        raise ValueError(f'Omitting {omitted} did not expose the planted fault {planted.name}')
    return dict(patterns=patterns, faults=rows, detected=len(faults), declared=len(faults),
                omission_control=dict(pattern=omitted, planted_fault=planted.name, rejection=rejection))


def exercise_shift(runner, model, netlist, library, initial, chain, order):
    stimuli = prototype.vectors(prototype.ASYMMETRIC_STREAM, 1)
    expected = reference(order, stimuli)
    actual = prototype.simulate(runner, model, netlist, 'shift-capture', stimuli)
    serial = verify_trace('Clean shift/capture', expected, actual)

    source = netlist.read_text()
    disabled = source
    for instance in chain:
        disabled = prototype.rewire(disabled, instance, 'SE', "1'b0")
    tied = runner.out/'se-tied-low.v'
    tied.write_text(disabled)
    disabled_trace = prototype.simulate(runner, model, tied, 'se-tied-low', stimuli)
    enable_rejection = prototype.require_rejection(
        lambda: verify_trace('SE tied low', expected, disabled_trace), 'SE tied low: serial scan-out differs')

    broken = runner.out/'broken-link.v'
    broken.write_text(prototype.rewire(source, chain[2], 'SI', "1'b0"))
    prototype.read_netlist(runner, library, broken.stem)
    link_rejection = prototype.require_rejection(
        lambda: prototype.chain_order(prototype.design(broken.with_suffix('.json')), chain, initial),
        'Scan chain connectivity differs from the OpenROAD plan')

    return dict(load=prototype.ASYMMETRIC_STREAM, step=1, expected_so=prototype.unload(expected),
                actual_so=serial, trace=actual, controls=dict(se_tied_low=enable_rejection, broken_link=link_rejection))


def corrupt_role(text):
    group = scan_liberty.test_cell()
    bad = replace_once(group, 'signal_type : test_scan_in;', 'signal_type : test_scan_out;')
    return replace_once(text, group, bad)


def require_chain(count, corner):
    if count != 1:
        raise ValueError(f'{corner}: expected one automatic scan chain, OpenROAD reported {count}')


def role_control(runner, pdk, library, initial, corner):
    bad = runner.out/'corrupt-test-cell.lib'
    bad.write_text(corrupt_role(library.read_text()))
    count, planned = prototype.insert(runner, pdk, bad, label=bad.stem)
    replaced = prototype.design(runner.out/(bad.stem+'-replaced.json'))
    if count != 0 or planned or prototype.registers(replaced, prototype.SCAN):
        raise ValueError(f'{corner}: corrupt test_cell SI role escaped OpenROAD rejection')
    if prototype.registers(replaced, prototype.BASE).keys() != prototype.registers(initial, prototype.BASE).keys():
        raise ValueError(f'{corner}: corrupt test_cell changed the original register inventory')
    rejection = prototype.require_rejection(lambda: require_chain(count, corner), 'OpenROAD reported 0')
    return dict(chains=count, replacements=0, rejection=rejection)


def run(out, pdk):
    if not __debug__:
        raise ValueError('Scan fault qualification requires Python assertions to be enabled')
    jobs = job_budget()
    versions = prototype.tool_versions()
    library_root = pdk/'libs.ref'/LIBRARY
    cdl = library_root/'cdl'/(prototype.SCAN+'.cdl')
    out.mkdir(parents=True, exist_ok=True)
    _, published = prototype.qualify_views(out/'liberty', pdk/prototype.LIBERTY_PATH, cdl.read_text())
    libraries = {(entry['corner'], entry['view']): out/'liberty'/name for name, entry in published['files'].items()}

    # Hold the mapped logic fixed so only the Liberty corner varies here.
    typical = libraries['tt', 'max']
    synth = Runner(out/'synthesis', [prototype.RTL, typical], jobs, timeout=120)
    script = synth.out/'synth.ys'
    script.write_text(scripts.synthesis(prototype.TOP, [prototype.RTL], typical))
    synth.stage('synthesis', [executable('yosys'), '-s', script], [script], ['synth.v', 'synth.json'])
    initial = prototype.design(synth.out/'synth.json')
    if len(prototype.registers(initial, prototype.BASE)) != prototype.WIDTH or prototype.registers(initial, prototype.SCAN):
        raise ValueError('Unexpected ordinary synthesis mapping')

    results = {}
    for corner in CORNERS:
        early, late = (libraries[corner, view] for view in ('min', 'max'))
        runner = Runner(out/corner, [], jobs, timeout=120)
        copyfile(synth.out/'synth.v', runner.out/'synth.v')
        count, planned = prototype.insert(runner, pdk, late, label='inserted')
        require_chain(count, corner)
        prototype.verify_replacement(prototype.design(runner.out/'inserted-replaced.json'), initial)
        module = prototype.design(runner.out/'inserted.json')
        chain, order = prototype.chain_order(module, planned, initial)
        netlist = runner.out/'inserted.v'
        model = library_root/VERILOG_VIEW
        timing = check_timing(runner, (early, late), netlist, chain)
        shift = exercise_shift(runner, model, netlist, late, initial, chain, order)
        faults = exercise_faults(runner, model, netlist, module, chain, order)
        roles = role_control(runner, pdk, late, initial, corner)
        results[corner] = dict(chains=count, chain=chain, state_bit_order=order, timing=timing, shift_capture=shift,
                               coverage=faults, corrupt_role_control=roles)
    write_json(out/'result.json', dict(status='pass', tools=versions, corners=results))
    print('Scan timing and serial fault coverage passed at TT, SS and FF with all four negative controls.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--pdk', type=Path, default=ROOT/'build/pdk')
    args = parser.parse_args()
    out, pdk = args.out.resolve(), args.pdk.resolve()
    if (ROOT/'build' not in out.parents or pdk in out.parents or out == pdk or out in pdk.parents
            or (out.exists() and (not out.is_dir() or any(out.iterdir())))):
        parser.error('Use an empty directory under build/ outside the installed kit')
    run(out, pdk)
