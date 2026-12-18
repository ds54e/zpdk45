# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare routed setup or hold paths against pinned ngspice."""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from shutil import copyfileobj
from tempfile import mkdtemp, TemporaryFile
import time

from checks.common import ROOT, job_budget, write_json, single_thread_env
from env.check_tools import guarded_run
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.flow.run import sha
from generators.digital.flow.scripts import quote, setup
from generators.klayout.manifest import executable
from checks.digital.routed_spef.reader import _node as routed_node, read_spef as read_routed_spef

from .combinational import combinational_vector
from generators.digital.liberty.parse import Group, parse

from .physical import Liberty, read_cdl, read_spef, reject_if
from .results import (arrival_interval, blocked_control, load_control, metric, partition, render,
                      summarize, summary_values)
from .slice import CoupledWire, card_audit, finite_number, prepare
from .spice import (LAUNCH, MIN_RAMP_PS, Simulator, arrival_window, capture_pulse, full_trace,
                    isolated_arc, path_edges, setup_search)
from .timing import (Arc, canonical_port_loads, check_same_path, read_lookup, read_path,
                     report_command, sensitized_lookup, setup_candidates)
from .vector import NoStableSensitization, reachable_vector, side_pins

SMALL_DESIGNS = ('counter4', 'divider')
DESIGNS = (*SMALL_DESIGNS, 'fracn')
# These designs have no flow of their own here: compare their existing flow outputs.
FLOW_ROOT_DESIGNS = ('ramp_ctrl', 'sram_ctrl')
COMPARE_DESIGNS = (*DESIGNS, *FLOW_ROOT_DESIGNS)
ADDED_LOAD_FF = 4.
FF_PER_FARAD = Decimal('1e15')


# The fractional-N distributed-RC transient took 60.96 s in an earlier run.
# Keep the wider guard for the setup and hold sweeps.
PATH_COMMAND_HANG_SECONDS = 900
# The pinned ngspice version probe took 0.004 s.
PATH_VERSION_HANG_SECONDS = 60
# The fresh fractional-N flow for the path comparison took 176.561 s.
# An earlier whole-flow run took 285.968 s, including startup and handoff.
PATH_FLOW_HANG_SECONDS = 900


class NativeCommands:
    def __init__(self, out):
        self.ledger = out/'commands.jsonl'
        self.env = {**os.environ, 'ZPDK45_JOBS': str(min(job_budget(), 4)),
                    'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1',
                    'PYTHONDONTWRITEBYTECODE': '1'}

    def __call__(self, command, cwd, log, timeout=PATH_COMMAND_HANG_SECONDS):
        start = time.monotonic()
        env = single_thread_env(self.env) if Path(command[0]).name == 'ngspice' else self.env
        row = dict(command=list(map(str, command)), cwd=str(cwd), log=str(log),
                   start_load=os.getloadavg(), exit_status=None)
        try:
            with TemporaryFile(dir=log.parent) as stream:
                result = guarded_run(command, operation=f'Path comparison {log.stem}',
                                     cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
                stream.seek(0)
                with log.open('wb') as finished:
                    copyfileobj(stream, finished)
            row['exit_status'] = result.returncode
            if result.returncode:
                raise ValueError(f'Command exited {result.returncode}. See {log}')
        except subprocess.TimeoutExpired:
            row['exit_status'] = 'timeout'
            raise
        except OSError:
            row['exit_status'] = 'could not start'
            raise
        finally:
            row['wall_seconds'] = round(time.monotonic()-start, 3)
            with self.ledger.open('a') as stream:
                stream.write(json.dumps(row)+'\n')


def openroad(native, out, name, base, commands):
    script = out/(name+'.tcl')
    script.write_text('set_thread_count 1\n'+base+'\n'+'\n'.join(commands)+'\nexit\n')
    log = out/(name+'.log')
    native([executable('openroad'), '-exit', script.name], out, log)
    return log.read_text()


def timing_base(pdk, libraries, sdc, flow, spef, *, macro=None):
    return (setup(pdk, libraries, sdc, flow/'routed.odb', macro) + 'set_propagated_clock [all_clocks]\n'
            + f'read_spef {quote(spef)}\n')


def liberty_commands(script):
    """The `read_liberty` commands of an OpenROAD script: the timing views it loads, in order."""
    return [line for line in script.splitlines() if line.startswith('read_liberty ')]


def added_load_base(pdk, views, sdc, flow, load_spef, base, macro):
    """The script of the added-load replay: the nominal one with the edited SPEF.

    It must load the same Liberty views, macro pairs included, or the arrival shift would not
    isolate the added load: OpenSTA would time the macro cells without their views.
    """
    loaded = timing_base(pdk, views, sdc, flow, load_spef, macro=macro)
    if liberty_commands(loaded) != liberty_commands(base):
        raise ValueError('The added-load replay must read the same Liberty views as the nominal one')
    return loaded


def paired_view_order(libraries, paths, digests):
    entries = libraries.record['files']
    return all(entries[path.name]['view'] == role and entries[path.name]['sha256'] == digests[path.name]
               for role, path in zip(('min', 'max'), paths, strict=True))


def split_arc_reports(log, prefix, count):
    """Validate the complete marker sequence before returning any report bodies."""
    sections = re.split(rf'^({re.escape(prefix)}[0-9]+)$', log, flags=re.M)
    markers = sections[1::2]
    for index, marker in enumerate(markers):
        if index >= count:
            raise ValueError(f'Unexpected arc report marker {marker} after {count} requested reports')
        expected = f'{prefix}{index}'
        if marker != expected:
            raise ValueError(f'Expected arc report marker {expected}, found {marker}')
    if len(markers) < count:
        raise ValueError(f'Missing arc report marker {prefix}{len(markers)}')
    return sections[2::2]


def checked_arc_report_blocks(log, prefix, count):
    """Require rejection of a renumbered marker in the completed native log."""
    blocks = split_arc_reports(log, prefix, count)
    if count == 0:
        return blocks
    expected = f'{prefix}{count-1}'
    renumbered = f'{prefix}{count}'
    damaged = re.sub(rf'^{re.escape(expected)}$', renumbered, log, count=1, flags=re.M)
    try:
        split_arc_reports(damaged, prefix, count)
    except ValueError as error:
        if str(error) != f'Expected arc report marker {expected}, found {renumbered}':
            raise
    else:
        raise ValueError(f'Renumbered arc report marker {renumbered} was accepted')
    return blocks


def lookup_arcs(native, out, base, path, lib, *, clock_branch=True):
    data = path.data_arcs
    clocks = (*path.clock_arcs[0], *path.clock_arcs[1]) if clock_branch else ()
    unique = {arc.key: arc for arc in (*data, *clocks)}
    setup_arc = Arc(path.capture_clock[-1], path.data[-1])
    prefix = 'PATH_ARC_'
    commands = [report_command(path.group, path)]
    for index, arc in enumerate([*unique.values(), setup_arc]):
        commands += [f'puts {prefix}{index}',
                     f'report_dcalc -from {quote(arc.source.pin)} -to {quote(arc.sink.pin)} -max -digits 9']
    log = openroad(native, out, 'sta-lookup', base, commands)
    sections = checked_arc_report_blocks(log, prefix, len(unique)+1)
    result = {arc.key: read_lookup(block, lib, arc, arc.sink.delay_ps)
              for arc, block in zip(unique.values(), sections[:-1], strict=True)}
    result[setup_arc.key] = read_lookup(sections[-1], lib, setup_arc, path.setup_ps, setup=True)
    return result


def isolate(sim, design, path, lookups, vector, clock_branch, liberty):
    clock_arcs = (*path.clock_arcs[0], *path.clock_arcs[1]) if clock_branch else ()
    arcs = {arc.key: arc for arc in (*path.data_arcs, *clock_arcs)}
    rows, deltas, selections = [], {}, {}
    for index, arc in enumerate(arcs.values()):
        lookup = lookups[arc.key]
        sequential = arc == path.data_arcs[0]
        active = lookup
        if not sequential:
            side = {pin: vector.fixed[net] for pin, net in side_pins(design, arc).items()}
            active = sensitized_lookup(liberty, arc, lookup, side)
        values = isolated_arc(sim, f'isolated-{index:02d}', design, arc, active, vector.fixed, sequential=sequential)
        description = f"`{arc.source.pin} → {arc.sink.pin}`"
        rows.extend([metric(description+' delay', active.value_ps, values['delay'], active),
                     metric(description+' table slew', active.table_slew_ps, values['slew'], active)])
        deltas[arc.key] = values['delay'] - active.value_ps
        selections[arc.key] = active.value_ps - lookup.value_ps
        rows[-2].update(path_condition=lookup.condition, path_table_ps=lookup.value_ps,
                        condition_delta_ps=selections[arc.key])
    setup_lookup = lookups[path.capture_clock[-1].pin, path.data[-1].pin]
    setup = setup_search(sim, 'isolated-setup', design, path, setup_lookup.input_ps, setup_lookup.second, load=4.)
    estimate = setup['estimate_ps']
    rows.append(metric('Capture setup (4 fF Liberty bench load)', path.setup_ps, estimate,
                       setup_lookup, lookup_kind='setup'))
    return rows, deltas, selections, estimate-path.setup_ps, setup


def measure_phase(sim, name, design, slice_, path, vector, lookups, *, branch, phase):
    mode = {}
    for label, lumped in (('distributed', False), ('lumped', True)):
        prefix = f'{name}-{label}'
        trace = full_trace(sim, prefix, slice_, path, vector, clock_branch=branch, capture_phase=phase, lumped=lumped)
        _, data, capture, _, _ = edges = path_edges(trace, path, slice_, branch, phase)
        clk, pin = path.capture_clock[-1], path.data[-1]
        data_at, data_slew = data[pin.pin]
        clk_at, clk_slew = capture[clk.pin]
        setup = setup_search(sim, prefix+'-setup', design, path, data_slew, clk_slew,
                             load=slice_.networks[slice_.capture_q], lumped=lumped,
                             data_shape=trace.shape(pin.pin, pin.rising, data_at, data_slew),
                             clock_shape=trace.shape(clk.pin, clk.rising, clk_at, clk_slew))
        mode[label] = summarize(path, edges, setup, lookups, branch, phase)
    return mode


def select_setup_path(worst, candidates, vector_for):
    """Try register paths in slack order and give the first stable-side witness."""
    try:
        return worst, vector_for(worst), None
    except NoStableSensitization as error:
        reason = str(error)
    tried = {worst.signature()}
    count = 8
    while True:
        paths = candidates(count)
        for path in paths:
            signature = path.signature()
            if signature in tried:
                continue
            tried.add(signature)
            try:
                return path, vector_for(path), reason
            except NoStableSensitization:
                continue
        if len(paths) < count:
            raise NoStableSensitization(reason)
        count *= 2


def read_json_file(path, what):
    """Read one regular JSON file; reject duplicate keys, NaN, infinities and overflowing numbers."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'duplicate key {key}')
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f'invalid constant {value}')

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            reject_constant(value)
        return number

    path = Path(path)
    try:
        reject_if(path.is_symlink() or not path.is_file(), 'not a regular file')
        return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object,
                          parse_constant=reject_constant, parse_float=finite_float)
    except (OSError, ValueError, OverflowError) as error:
        raise ValueError(f'Cannot read {what} {path}: {error}') from error


GENERATED_MODES = ('ideal clocks', 'simulated clock branch')
CAPTURE_PHASES = ('high', 'low')


def generated_path_ids(modes=GENERATED_MODES):
    """Path ids the STA card derives from a measured record: one per mode and capture phase."""
    return {f'{mode}/{phase}' for mode in modes for phase in CAPTURE_PHASES}


def macro_boundary_records(items, reserved=None):
    """Validate the open path records that cross the SRAM macro boundary.

    Each record has no SPICE arrival unless `spice_ps` is given. The records are
    stored as `macro_boundary_paths` for the STA card, which reads each row as the name of
    a row condition of the macro (a nonempty text) and compares the open rows of the paths.
    The card prefixes a boundary id and a measured mode and phase id with the same label, so a
    boundary id may not equal a generated `mode/phase` id (`reserved`, by default every one).
    """
    reject_if(not isinstance(items, list) or not items, 'Macro boundary paths must be a nonempty list')
    reserved = generated_path_ids() if reserved is None else set(reserved)
    records, seen = [], set()
    for item in items:
        reject_if(not isinstance(item, dict), 'Each macro boundary path must be an object')
        name = item.get('path_id')
        if not isinstance(name, str) or not name or name in seen:
            raise ValueError(f'Macro boundary path {name!r} needs a unique nonempty path_id')
        if name in reserved:
            raise ValueError(f'Macro boundary path id {name!r} collides with a measured '
                             'mode and capture phase id')
        seen.add(name)
        times = [item.get(key) for key in ('early_ps', 'late_ps')]
        if not all(finite_number(t) for t in times) or times[0] > times[1]:
            raise ValueError(f'{name}: early_ps and late_ps must be finite with early <= late')
        spice = item.get('spice_ps')
        if spice is not None and not finite_number(spice):
            raise ValueError(f'{name}: spice_ps must be a finite number or absent')
        rows = item.get('rows')
        if (not isinstance(rows, list) or not rows
                or not all(isinstance(row, str) and row.strip() == row and row.isprintable() and row
                           for row in rows) or len(set(rows)) != len(rows)):
            raise ValueError(f'{name}: the open rows must be a nonempty list of distinct nonempty '
                             'row condition names without blanks or surrounding whitespace')
        records.append(dict(path_id=name, early_ps=float(times[0]), late_ps=float(times[1]),
                            rows=list(rows), **({} if spice is None else {'spice_ps': float(spice)})))
    # The two-row requirement of the card applies to the open rows of a whole design, which may
    # come from several comparison files, so it is not enforced on one file here.
    return records


class RoutedSpef:
    """The coupled routed SPEF of the SRAM controller handoff, as the slice builder reads it.

    Ground capacitors, resistors and coupling come from one file, which OpenSTA reads for the
    same path. Coupling to other nets is summed per node of the net it loads.
    """
    def __init__(self, text):
        readback = read_routed_spef(text)
        self.text = text
        self.wires = {}
        for net, wire in readback.wires.items():
            coupling = {}
            for (node, _), value in wire.mutual.items():
                coupling[node] = coupling.get(node, 0.) + float(value*FF_PER_FARAD)
            self.wires[net] = CoupledWire(
                terminals={node: attrs[0] for node, attrs in wire.terminals.items()},
                masters={node: attrs[1] for node, attrs in wire.terminals.items() if len(attrs) == 2},
                capacitors={node: float(value*FF_PER_FARAD) for node, value in wire.ground.items()},
                resistors=[(a, b, float(value)) for a, b, value in wire.resistors],
                coupling=coupling)

    def with_load(self, net, terminal, added_ff):
        """Return the SPEF text with `added_ff` more ground capacitance at one terminal of a net."""
        reject_if(not finite_number(added_ff) or added_ff <= 0, 'Added load must be finite and positive')
        # Split lines and header fields as the reader does: a tab or leading blanks are legal.
        lines = self.text.splitlines()
        starts = [index for index, line in enumerate(lines) if line.split()[:1] == ['*D_NET']]
        for index, begin in enumerate(starts):
            header = lines[begin].split()
            if len(header) == 3 and re.sub(r'\\(.)', r'\1', header[1]) == net:
                break
        else:
            raise ValueError(f'No SPEF section for net {net}')
        stop = starts[index+1] if index+1 < len(starts) else len(lines)
        body = range(begin+1, stop)
        cap = next((i for i in body if lines[i] == '*CAP'), None)
        res = next((i for i in body if lines[i] == '*RES'), None)
        if cap is None or res is None or res < cap:
            raise ValueError(f'Incomplete SPEF section for net {net}')
        added = Decimal(f'{added_ff:.15g}')
        for i in range(cap+1, res):
            fields = lines[i].split()
            if len(fields) == 3 and routed_node(fields[1]) == terminal:
                raw = fields[1]
                lines[i] = f'{fields[0]} {raw} {Decimal(fields[2])+added:f}'
                break
        else:
            # Connection rows are split on any whitespace, as the reader does (a tab is legal).
            raw = next((fields[1] for fields in map(str.split, lines[begin+1:cap])
                        if len(fields) >= 2 and fields[0] in ('*I', '*P')
                        and routed_node(fields[1]) == terminal), None)
            if raw is None:
                raise ValueError(f'No SPEF terminal {terminal} on net {net}')
            # The reader numbers element records and skips blank lines, so count records, not lines.
            number = sum(1 for i in range(cap+1, res) if lines[i]) + 1
            lines.insert(res, f'{number} {raw} {added:f}')
        lines[begin] = f'*D_NET {header[1]} {Decimal(header[2])+added:f}'
        return '\n'.join(lines)


def installed_cdl(standard, macro_files):
    """The definitions a routed CDL must hold: standard cells, then each namespaced macro master."""
    from generators.digital.flow.physical import namespaced_cdl
    return '\n'.join([standard, *(namespaced_cdl(path) for path in macro_files)])


class MacroLiberty(Liberty):
    """Standard-cell Liberty plus the route-only views of the SRAM and clock driver.

    The route view of the macro declares its address and data pins as buses and may leave a
    pin capacitance out. OpenSTA then loads the net with no capacitance for that pin, and so
    does the slice. Standard cells keep their strict lookup.
    """
    def __init__(self, text):
        super().__init__(text)
        self.macro_cap_scale = {}

    def add_macros(self, text):
        library = parse(text)
        unit = library.attrs.get('capacitive_load_unit')
        scales = {'pf': 1000., 'ff': 1.}
        if not isinstance(unit, tuple) or len(unit) != 2 or unit[1] not in scales:
            raise ValueError('Expected macro Liberty capacitive_load_unit in pf or ff')
        scale = float(unit[0]) * scales[unit[1]]
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError('Expected a finite positive macro Liberty capacitive_load_unit')
        type_groups = library.children('type')
        types = {group.args[0]: group.attrs for group in type_groups}
        if len(types) != len(type_groups):
            raise ValueError('A macro Liberty view repeats the type name')
        macros = {}
        for cell in library.children('cell'):
            name = cell.args[0]
            if name in self.cells or name in macros:
                raise ValueError(f'A macro Liberty view repeats the cell {name}')
            pin_groups = cell.children('pin')
            pins = {pin.args[0]: pin for pin in pin_groups}
            if len(pins) != len(pin_groups):
                raise ValueError(f'A macro Liberty view repeats the pin name in {name}')
            buses = set()
            for bus in cell.children('bus'):
                bus_name = bus.args[0]
                if bus_name in buses or bus_name in pins:
                    raise ValueError(f'A macro Liberty view repeats the bus name {name}/{bus_name}')
                buses.add(bus_name)
                kind = types.get(bus.attrs.get('bus_type'))
                if kind is None or kind.get('base_type') != 'array':
                    raise ValueError(f'Unknown bus type on {name}/{bus_name}')
                low, high = sorted(int(kind[key]) for key in ('bit_from', 'bit_to'))
                bits = dict.fromkeys(f'{bus_name}[{bit}]' for bit in range(low, high+1))
                for child in bus.children('pin'):
                    if len(child.args) != 1 or child.args[0] not in bits or bits[child.args[0]] is not None:
                        raise ValueError(f'Invalid or duplicate bus child pin on {name}/{bus_name}: {child.args}')
                    bits[child.args[0]] = child.attrs
                for bit, attrs in bits.items():
                    if bit in pins or bit in buses:
                        raise ValueError(f'A macro Liberty view repeats the pin {name}/{bit}')
                    pins[bit] = Group('pin', (bit,), {**bus.attrs, **(attrs or {})})
            macros[name] = pins
        self.cells.update(macros)
        self.macro_cap_scale.update(dict.fromkeys(macros, scale))

    def pin_load_ff(self, master, pin, rising):
        if master not in self.macro_cap_scale:
            return super().pin_load_ff(master, pin, rising)
        attrs = self.pin(master, pin).attrs
        key = 'rise_capacitance' if rising else 'fall_capacitance'
        load = self.macro_cap_scale[master] * float(attrs.get(key, attrs.get('capacitance', 0)))
        if not math.isfinite(load):
            raise ValueError(f'Expected a finite macro Liberty capacitance on {master}/{pin}')
        return load


def merged_liberty(texts):
    """One Liberty reader over the standard cells and the extra masters of a macro design."""
    liberty = MacroLiberty(texts[0])
    for text in texts[1:]:
        liberty.add_macros(text)
    return liberty


def check_native_log(text, label):
    """Fail on any tool warning or error: the macro-design reports must be clean."""
    found = [line for line in text.splitlines() if re.match(r'\s*(\[(WARNING|ERROR)\b|Warning\b|Error\b)', line)]
    if found:
        raise ValueError(f'Unexpected tool diagnostic in {label}: {found[0].strip()}')


def purge_waveforms(out):
    """Delete the transient waveform tables below `out`; the comparison keeps measurements only."""
    for folder, _, names in os.walk(out, followlinks=False):
        for name in names:
            if name.lower().endswith(('.dat', '.raw')):
                try:
                    (Path(folder)/name).unlink()
                except FileNotFoundError:
                    pass


def interval_problem(interval):
    """Why an arrival interval cannot be compared, or None: early, late and SPICE must be finite."""
    if not isinstance(interval, dict):
        return 'the early and late arrival interval is not a record'
    values = [interval.get(key) for key in ('early_ps', 'late_ps', 'spice_ps')]
    if not all(finite_number(value) for value in values):
        return 'the arrival interval lacks a finite early_ps, late_ps or spice_ps'
    if values[0] > values[1]:
        return 'the arrival interval has early_ps above late_ps'
    return None


def unreachable_problems(net):
    """Why the serialized RC graph of a well-shaped network audit is broken, as a list of reasons.

    The card solves the tree through the resistors from the driver, so on an annotated net (or any
    net that lists resistors) every resistor end, every capacitance node and every sink must be
    joined to the driver by resistors. A net with no resistor is complete when it is ideal: all of
    its annotated capacitance sits at the driver (`root_loads` are at the driver by definition). A
    net without annotation and without resistors is a lumped placement net and has no graph.
    """
    resistors = net['resistors']
    if not resistors and not net.get('annotated'):
        return []
    driver = net['driver']
    adjacent = {}
    for a, b, _ in resistors:
        adjacent.setdefault(a, set()).add(b)
        adjacent.setdefault(b, set()).add(a)
    reached, todo = {driver}, [driver]
    while todo:
        for node in adjacent.get(todo.pop(), ()):
            if node not in reached:
                reached.add(node)
                todo.append(node)
    nodes = {*adjacent, *net['wire_caps'], *net['coupling_caps'], *(load['terminal'] for load in net['loads'])}
    lost = sorted(nodes - reached)
    if lost:
        return [f'a network has nodes that no resistor path joins to the driver: {", ".join(lost[:3])}']
    return []


def network_problems(net):
    """Why one network audit cannot be solved by the STA card, as a list of reasons.

    The card reads the driver, the wire resistors, the wire and coupling capacitances and the
    receiver loads of a net, so each must be present with its container type. Capacitances must be
    finite and non-negative; resistors must join two different named nodes through a positive
    finite resistance (`card_audit` joins zero-ohm aliases and drops loops before the record is
    written). An empty coupling map and an empty resistor list are valid.
    """
    if not isinstance(net, dict):
        return ['a network audit is not a record']
    problems = []

    def named(value):
        return isinstance(value, str) and bool(value)

    if not named(net.get('driver')):
        problems.append('a network lacks its driver node')
    for key in ('wire_caps', 'coupling_caps'):
        caps = net.get(key)
        if not isinstance(caps, dict):
            problems.append(f'a network lacks its {key} record')
        elif not all(named(node) and finite_number(ff) and ff >= 0 for node, ff in caps.items()):
            problems.append(f'a network has {key} that are not finite and non-negative on named nodes')
    resistors = net.get('resistors')
    if not isinstance(resistors, list):
        problems.append('a network lacks its resistor list')
    elif not all(isinstance(row, (list, tuple)) and len(row) == 3 and named(row[0]) and named(row[1])
                 and row[0] != row[1] and finite_number(row[2]) and row[2] > 0 for row in resistors):
        problems.append('a network has a wire resistor that is not positive and finite between two '
                        'different named nodes')
    for key, required in (('loads', True), ('root_loads', False)):
        loads = net.get(key)
        if loads is None and not required:
            continue
        if not isinstance(loads, list):
            problems.append(f'a network lacks its {key} list')
        elif not all(isinstance(load, dict) and named(load.get('terminal')) and finite_number(load.get('ff'))
                     and load['ff'] >= 0 for load in loads):
            problems.append(f'a network has a {key} entry without a named terminal and a finite '
                            'non-negative capacitance')
        elif named(net.get('driver')):
            # The card holds the driver node ideal: a load there is a root load, never a sink.
            at_driver = [load['terminal'] == net['driver'] for load in loads]
            if key == 'loads' and any(at_driver):
                problems.append('a network lists a load at its driver among the sinks; it belongs '
                                'under root_loads')
            if key == 'root_loads' and not all(at_driver):
                problems.append('a network has a root load away from its driver')
    return problems or unreachable_problems(net)


def token(text):
    """A nonempty text without whitespace: the grammar of a pin or master in a timing report."""
    return isinstance(text, str) and bool(text) and not any(ch.isspace() for ch in text)


def path_point_problems(timing):
    """Why the points of a `timing_path` cannot identify a physical path, as a list of reasons.

    Every point of the launch clock, data and capture clock lists needs a pin and a master token
    and a Boolean rising edge, as the STA card reads them; an empty object is not a point.
    """
    problems = []
    for key in ('launch_clock', 'data', 'capture_clock'):
        points = timing.get(key, [])
        if not isinstance(points, list):
            problems.append(f'the timing path {key} is not a list')
        elif not all(isinstance(point, dict) and token(point.get('pin')) and token(point.get('master'))
                     and isinstance(point.get('rising'), bool) for point in points):
            problems.append(f'a timing path {key} point lacks its pin, master or Boolean rising edge')
    return problems


def path_record(path):
    """A `TimingPath` as a record whose point sequences are lists, as the JSON file will hold them."""
    record = asdict(path)
    for key in ('launch_clock', 'data', 'capture_clock'):
        record[key] = list(record[key])
    return record


def metric_row_ok(row):
    """A measured row names its metric and carries finite STA and SPICE values."""
    return (isinstance(row, dict) and isinstance(row.get('metric'), str) and bool(row['metric'])
            and finite_number(row.get('sta_ps')) and finite_number(row.get('spice_ps')))


def measured_record_problems(result, *, paired=False):
    """Reasons a measured record has nothing to compare; an empty record never passes.

    Both capture phases are always required. A paired-view record (minimum and maximum Liberty)
    also needs a finite, ordered early and late arrival interval in each phase; the single-view
    setup comparison has none and omits it. An interval that is present is checked either way.
    """
    problems = []
    timing = result.get('timing_path')
    if not isinstance(timing, dict) or not timing.get('data'):
        problems.append('the timing path has no data points')
    else:
        problems += path_point_problems(timing)
    if not result.get('modes'):
        problems.append('no timing mode was measured')
    for mode, body in result.get('modes', {}).items():
        if not body.get('network_audit'):
            problems.append(f'{mode}: the network audit is empty')
        for net in body.get('network_audit', ()):
            problems += [f'{mode}: {reason}' for reason in network_problems(net)]
        phases = body.get('capture_phases', {})
        for phase in ('high', 'low'):
            if phase not in phases:
                problems.append(f'{mode}: capture clock {phase} was not measured')
        for phase, run in phases.items():
            rows = run.get('distributed', {}).get('rows')
            if not rows:
                problems.append(f'{mode}, capture clock {phase}: no measured rows')
            elif not isinstance(rows, list) or not all(metric_row_ok(row) for row in rows):
                problems.append(f'{mode}, capture clock {phase}: a measured row lacks its metric '
                                'name or its finite STA and SPICE values')
            if paired or 'arrival_interval' in run:
                reason = interval_problem(run.get('arrival_interval'))
                if reason:
                    problems.append(f'{mode}, capture clock {phase}: {reason}')
    return problems


@dataclass
class RoutedInputs:
    """Where one design's routed views live: kit, route files, parasitics and library text."""
    kit: Path
    flow: Path
    odb: Path
    routed_cdl: Path
    spef_path: Path
    log: Path | None
    libraries: object
    views: tuple
    installed_cdl: str
    liberty_texts: list
    macro: dict | None
    read_spef: object
    pinned: list


def low_phase_reachable(path):
    """Whether the stimulus of the low capture phase has the capture clock low before D switches.

    Same geometry as `capture_pulse`: the capture clock falls a pulse width after its rising
    edge. A register path shorter than that pulse cannot be measured in the low phase.
    """
    clock, data = path.capture_clock[-1], path.data[-1]
    latency = clock.time_ps - path.capture_origin_ps
    width = capture_pulse(path, clock.slew_ps, latency, shared=False, phase='low')
    half_ramp = max(MIN_RAMP_PS, clock.slew_ps)/1.2
    if not all(map(math.isfinite, (latency, width, half_ramp, path.arrival_ps, data.slew_ps))):
        return False
    clock_low_at = latency + width + .6*half_ramp
    return clock_low_at <= path.arrival_ps - data.slew_ps/2


def routed_inputs(top, flow, pdk):
    """Resolve the inputs of the standard-cell flow, or of the verified SRAM controller handoff."""
    if top != 'sram_ctrl':
        library = pdk/'libs.ref/zpdk45_std'
        libraries = read(pdk/LIBERTY_PATH)
        views = libraries.timing('tt')
        cdl_path = library/'cdl/zpdk45_std.cdl'
        return RoutedInputs(
            pdk, flow, flow/'routed.odb', flow/'routed.cdl', flow/'nominal.spef', flow/'timing-tt.log',
            libraries, views, cdl_path.read_text(), [views[-1].read_text()], None, lambda text: read_spef(text),
            [cdl_path, flow/'timing-tt.log', flow/'routed.cdl', flow/'routed.odb'])
    # The SRAM controller route has its own handoff: the verified routed SPEF export. It holds
    # the route, the kit overlay with the SRAM and clock-driver views, and the coupled SPEF.
    from checks.digital.sram_ctrl import spef_handoff
    from generators.digital.flow.validate import macro_plan
    spef_handoff.verify_handoff(flow, pdk)
    kit, route = flow/'physical/pdk', flow/'physical/route'
    macro = macro_plan(flow/'physical/macro-flow.json', kit)
    libraries = read(kit/LIBERTY_PATH)
    views = libraries.timing('tt')
    cdl_path = kit/'libs.ref/zpdk45_std/cdl/zpdk45_std.cdl'
    # The routed CDL defines the standard cells, then the namespaced SRAM and driver masters.
    installed = installed_cdl(cdl_path.read_text(), macro['cdl'])
    liberty_texts = [views[-1].read_text(), *(path.read_text() for path in macro['liberty_max'])]
    return RoutedInputs(kit, route, route/'routed.odb', route/'routed.cdl', flow/'typ/routed.spef', None,
                        libraries, views, installed, liberty_texts, macro, RoutedSpef,
                        [cdl_path, flow/'handoff-manifest.json', route/'routed.cdl', route/'routed.odb'])


def compare(top, flow, out, pdk, native, *, boundary=None):
    print(f'{top}: audit routed timing, netlist and parasitics', flush=True)
    out.mkdir()
    example = ROOT/'examples/digital'/top
    sdc = example/(top+'.sdc')
    inputs = routed_inputs(top, flow, pdk)
    pdk, flow = inputs.kit, inputs.flow
    macro = inputs.macro
    libraries, views = inputs.libraries, inputs.views
    pair = len(views) == 2
    if top in FLOW_ROOT_DESIGNS and not pair:
        # Without the minimum and maximum views there is no arrival interval, and the STA card
        # reads no path from a record without one: a success here would measure nothing.
        raise ValueError(f'{top}: the comparison needs the minimum and maximum Liberty views, '
                         f'found {len(views)}')
    digests = {path.name: sha(path) for path in views}
    if pair and not paired_view_order(libraries, views, digests):
        raise ValueError('Expected minimum Liberty for early timing and maximum Liberty for late timing')
    model = pdk/'libs.tech/ngspice/zpdk45_mc.lib'
    cdl_path = pdk/'libs.ref/zpdk45_std/cdl/zpdk45_std.cdl'
    cdl = cdl_path.read_text()
    lib = merged_liberty(inputs.liberty_texts)
    design = read_cdl(inputs.routed_cdl.read_text(), top, inputs.installed_cdl)
    nets = design.terminals(lib)
    spef_path = inputs.spef_path
    spef = inputs.read_spef(spef_path.read_text())
    base = timing_base(pdk, views, sdc, flow, spef_path, macro=macro)
    if inputs.log is not None:
        compact = read_path(inputs.log.read_text(), detailed=False)
    else:
        # The SRAM route flow writes no timing log: report the worst register path of the
        # routed SPEF. Paths that end at the macro or at a port are not compared here.
        registers = '-from [all_registers] -to [all_registers -data_pins]'
        summary = openroad(native, out, 'sta-summary', base, [
            'puts "SUMMARY max"',
            f'report_checks -path_delay max {registers} -format full_clock_expanded -digits 9',
            'puts "SUMMARY min"',
            f'report_checks -path_delay min {registers} -format full_clock_expanded -digits 9'])
        compact = read_path(summary, detailed=False)
    detailed = openroad(native, out, 'sta-path', base, [report_command(compact.group, compact),
                                                        'write_sdc -no_timestamp -digits 12 canonical.sdc'])
    path = read_path(detailed, detailed=True)
    check_same_path(compact, path)
    worst = path

    def candidates(count):
        report = openroad(native, out, f'sta-setup-candidates-{count}', base,
                              [report_command(worst.group, registers=True, path_count=count)])
        return setup_candidates(report)

    rejected = Counter()

    def reject(reason):
        rejected[reason] += 1
        raise NoStableSensitization(reason)

    def vector_for(candidate):
        if top in FLOW_ROOT_DESIGNS and candidate.data[0].instance == candidate.data[-1].instance:
            reject('A self-capture path has no separate slice stimulus')
        if top in FLOW_ROOT_DESIGNS and not low_phase_reachable(candidate):
            reject('The path is shorter than the low capture phase pulse')
        if macro and any(point.instance in (macro['instance'], macro['driver_instance']) for point in candidate.data):
            # The SRAM has no transistor model here: its paths are macro boundary paths.
            reject('The path crosses the SRAM macro boundary')
        if top in SMALL_DESIGNS:
            return reachable_vector(top, design, candidate)
        directory = out if candidate is worst else Path(mkdtemp(prefix='setup-cone-', dir=out))
        try:
            return combinational_vector(directory, native, design, candidate)
        except ValueError as error:
            net = str(error).removeprefix('No combinational source for routed net ')
            if macro and net != str(error) and any(inst.master == macro['master'] and net in inst.pins.values()
                                                   for inst in design.instances.values()):
                rejected['The cone reaches the unmodeled SRAM output'] += 1
                raise NoStableSensitization(f'{error}: the SRAM output is not modeled') from error
            raise

    try:
        path, vector, fallback = select_setup_path(worst, candidates, vector_for)
    except NoStableSensitization as error:
        if top in FLOW_ROOT_DESIGNS:
            seen = '; '.join(f'{count} x {reason}' for reason, count in rejected.items())
            raise ValueError(f'{top}: no register path can be measured ({seen or error})') from error
        raise
    early = None
    failures = []
    if pair:
        early_log = openroad(native, out, 'sta-early-path', base, [report_command(path.group, path, mode='min')])
        early = read_path(early_log, detailed=True, mode='min')
        reject_if(early.signature() != path.signature(), 'Early timing selected a different path or edge')
    port_loads = canonical_port_loads((out/'canonical.sdc').read_text(), design.ports)
    branch = top in SMALL_DESIGNS
    modes = {'ideal clocks': False}
    if branch:
        modes['simulated clock branch'] = True
    slices = {name: prepare(design, path, lib, spef, port_loads, nets, clock_branch=clock)
              for name, clock in modes.items()}
    lookups = lookup_arcs(native, out, base, path, lib, clock_branch=branch)
    sim = Simulator(out/'spice', model, cdl, native)
    print(f'{top}: isolated arcs and capture at STA lookup coordinates', flush=True)
    isolated, lookup_delay, selections, lookup_setup, isolated_setup = isolate(
        sim, design, path, lookups, vector, branch, lib)
    result = dict(design=top, status='measured', corner='tt',
                  inputs_sha256={**digests, **{p.name: sha(p) for p in (model, sdc, spef_path, *inputs.pinned)}},
                  timing_path=path_record(path), worst_setup_path=path_record(worst),
                  setup_fallback_reason=fallback, reachability=vector.proof, isolated=isolated,
                  isolated_setup=isolated_setup, modes={})
    for index, (name, is_branch) in enumerate(modes.items()):
        slice_ = slices[name]
        phases = {}
        for phase in ('high', 'low'):
            print(f'{top}: {name}, capture clock {phase} at D arrival', flush=True)
            runs = measure_phase(sim, f'mode-{index}-{phase}', design, slice_, path, vector,
                                 lookups, branch=is_branch, phase=phase)
            runs['split'] = partition(path, summary_values(runs['distributed']),
                                      summary_values(runs['lumped']), lookup_delay,
                                      lookup_setup, is_branch, selections)
            if early is not None:
                observed = summary_values(runs['distributed'])['arrival']['spice_ps']
                interval = arrival_interval(early.arrival_ps, path.arrival_ps, observed)
                runs['arrival_interval'] = interval
                lumped = summary_values(runs['lumped'])['arrival']['spice_ps']
                runs['lumped_arrival_interval'] = arrival_interval(early.arrival_ps, path.arrival_ps, lumped)
                if not interval['passed']:
                    failures.append(f'{name}, capture clock {phase}: DC arrival {observed:.6g} ps '
                                    f'outside the early and late interval '
                                    f'[{early.arrival_ps:.6g}, {path.arrival_ps:.6g}] ps with tolerance')
            phases[phase] = runs
        last = path.data_arcs[-1]
        arc_name = f'`{last.source.pin} → {last.sink.pin}`'
        isolated_delay = next(row['spice_ps'] for row in isolated if row['metric'] == arc_name+' delay')
        high_delay, low_delay = (next(row['spice_ps'] for row in run['distributed']['rows']
                                      if row['metric'] == 'Data '+arc_name+' delay') for run in phases.values())
        mode = dict(capture_phases=phases, last_arc=dict(arc=arc_name, isolated_delay_ps=isolated_delay,
                                                         high_minus_isolated_ps=high_delay-isolated_delay,
                                                         low_minus_isolated_ps=low_delay-isolated_delay,
                                                         low_minus_high_ps=low_delay-high_delay),
                    network_audit=[card_audit(net) for net in slice_.networks.values()])
        result['modes'][name] = mode

    print(f'{top}: added load and controlling-value controls', flush=True)
    launch_q, capture_d = path.data[0], path.data[-1]
    load_driver = next((p for p in path.data if p.load_ff is not None and design.signal(p.pin) in spef.wires), None)
    reject_if(load_driver is None, 'The added-load control needs an annotated driver')
    control_net = design.signal(load_driver.pin)
    load_spef = out/'added-load.spef'
    load_spef.write_text(spef.with_load(control_net, load_driver.pin, ADDED_LOAD_FF))
    loaded_report = openroad(native, out, 'sta-added-load',
                             added_load_base(pdk, views, sdc, flow, load_spef, base, macro),
                             [report_command(path.group, path)])
    loaded_path = read_path(loaded_report, detailed=True)
    reject_if(loaded_path.signature() != path.signature(), 'Added load timing selected a different path or edge')
    loaded = prepare(design, loaded_path, lib, inputs.read_spef(load_spef.read_text()),
                     port_loads, nets, clock_branch=False)
    trace = full_trace(sim, 'added-load', loaded, loaded_path, vector, clock_branch=False, capture_phase='low')
    _, loaded_edges, _, _, _ = path_edges(trace, loaded_path, loaded, False, 'low')
    baseline = result['modes']['ideal clocks']['capture_phases']['low']['distributed']
    baseline_sim = summary_values(baseline)['arrival']['spice_ps']
    load = load_control(path.arrival_ps, loaded_path.arrival_ps, baseline_sim, loaded_edges[capture_d.pin][0]-LAUNCH)
    load.update(added_ff=ADDED_LOAD_FF, net=control_net, driver=load_driver.pin, capture_data_phase='low')

    blocked_slice = slices['ideal clocks']
    blocked_trace = full_trace(sim, 'blocked', blocked_slice, path, vector,
                               clock_branch=False, capture_phase='low', blocked=True)
    start, stop = arrival_window(blocked_trace, path)
    blocked_trace.edge(launch_q.pin, launch_q.rising, start, stop)
    blocked = blocked_control(blocked_trace, vector.blocked_cell_output, capture_d.pin, start, stop)
    blocked.update(net=vector.blocked_net, pin=vector.blocked_pin, value=1-vector.fixed[vector.blocked_net])
    result['controls'] = dict(load=load, blocked=blocked)
    if boundary is not None:
        result['macro_boundary_paths'] = macro_boundary_records(boundary, generated_path_ids(result['modes']))
    failures += measured_record_problems(result, paired=pair)
    if macro:
        for log in sorted(out.glob('sta-*.log')):
            check_native_log(log.read_text(), log.name)
    if pair:
        detected = not paired_view_order(libraries, views[::-1], digests)
        result['controls']['exchanged_libraries'] = dict(detected=detected)
        if not detected:
            failures.append('exchanged Liberty libraries were accepted')
    if not load['passed']:
        failures.append('added-load arrival shift did not agree with STA')
    if not blocked['blocked']:
        failures.append('a transition survived the controlling value')
    if failures:
        result['status'] = 'failed comparison'
        result['failures'] = failures
    write_json(out/'comparison.json', result)
    (out/'comparison.md').write_text(render(result))
    if failures:
        raise ValueError(f"{top}: {', '.join(failures)}")
    print(f'{top}: {out/"comparison.md"}', flush=True)


def main(argv=None):
    from env.python_requirement import require_python
    from .clock_wires import CORNERS as CLOCK_CORNERS, compare_clock_wires
    from .hold import CORNERS, compare_hold
    from .hold_cells import characterize
    require_python()
    parser = argparse.ArgumentParser(prog='sh checks/digital/paths/compare.sh', description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--pdk', type=Path, default=ROOT/'build/pdk')
    parser.add_argument('--design', choices=COMPARE_DESIGNS, action='append',
                        help='ramp_ctrl and sram_ctrl need --flow-root and the setup comparison; '
                             'for sram_ctrl it holds sram_ctrl/, a verified routed SPEF handoff')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--hold', action='store_true', help='compare worst minimum-delay paths')
    mode.add_argument('--cells', action='store_true', help='compare simultaneous inputs in isolated cells')
    mode.add_argument('--clock-wires', action='store_true', help='compare routed clock wire parasitics')
    parser.add_argument('--cell', action='append', help='limit the isolated grid to named shipped cells')
    parser.add_argument('--corner', choices=CLOCK_CORNERS, action='append',
                        help='select corners for hold, isolated cells, or clock wires')
    parser.add_argument('--flow-root', type=Path,
                        help='read existing flow outputs from this directory instead of routing again; '
                             'sram_ctrl reads the handoff of checks/digital/sram_ctrl/spef_handoff.py')
    parser.add_argument('--macro-boundary-paths', type=Path,
                        help='JSON list of open SRAM macro boundary paths, recorded for sram_ctrl')
    args = parser.parse_args(argv)
    flow_only = set(args.design or ()) & set(FLOW_ROOT_DESIGNS)
    if flow_only and not args.flow_root:
        parser.error(f'{", ".join(sorted(flow_only))} need --flow-root with existing flow outputs')
    if flow_only and (args.hold or args.cells or args.clock_wires):
        parser.error('ramp_ctrl and sram_ctrl are available in the setup comparison only')
    if args.macro_boundary_paths and 'sram_ctrl' not in (args.design or ()):
        parser.error('--macro-boundary-paths is available with --design sram_ctrl')
    if args.corner and not (args.hold or args.cells or args.clock_wires):
        parser.error('--corner is available with --hold, --cells or --clock-wires')
    if args.corner and not args.clock_wires and set(args.corner) - set(CORNERS):
        parser.error('the slow corner is available with --clock-wires')
    if args.cell and not args.cells:
        parser.error('--cell is available with --cells')
    if args.cells and (args.design or args.flow_root):
        parser.error('isolated cells use the kit installation and do not take a design or flow')
    out, pdk = args.out.resolve(), args.pdk.resolve()
    created = False
    try:
        out.mkdir(parents=True)
        created = True
        native = NativeCommands(out)
        version = out/'ngspice-version.log'
        native([executable('ngspice'), '--version'], out, version, timeout=PATH_VERSION_HANG_SECONDS)
        if not re.search(r'\bngspice-44\.2(?![\w.])', version.read_text()):
            raise ValueError('The comparison requires pinned ngspice 44.2')
        # Each ngspice run can use about two processors on the shared machine.
        jobs = max(1, min(6, job_budget())//2)
        if args.cells:
            characterize(out, pdk, native, args.corner or CORNERS, args.cell, jobs=jobs)
            return 0
        passed = True
        boundary = (macro_boundary_records(read_json_file(args.macro_boundary_paths, 'macro boundary paths'))
                    if args.macro_boundary_paths else None)
        for top in dict.fromkeys(args.design or (DESIGNS if args.hold or args.clock_wires else SMALL_DESIGNS)):
            if top == 'sram_ctrl':
                # The handoff check refuses a symlink in the path, so do not resolve it.
                flow = Path(os.path.abspath(args.flow_root))/top
            else:
                flow = args.flow_root.resolve()/top if args.flow_root else out/'flow'/top
            if not args.flow_root:
                source = ROOT/'examples/digital'/top
                native([executable('python'), '-B', ROOT/'tools/zpdk45_flow.py', '--top', top,
                        '--verilog', source/(top+'.v'), '--sdc', source/(top+'.sdc'),
                        '--out', flow, '--pdk', pdk], ROOT, out/(top+'-flow.log'), timeout=PATH_FLOW_HANG_SECONDS)
            if args.clock_wires:
                compare_clock_wires(top, flow, out/top, pdk, native,
                                    tuple(dict.fromkeys(args.corner or CLOCK_CORNERS)))
            elif args.hold:
                (out/top).mkdir(exist_ok=True)
                for corner in dict.fromkeys(args.corner or ('tt',)):
                    passed = compare_hold(top, flow, out/top/corner, pdk, native, corner, jobs=jobs) and passed
            else:
                compare(top, flow, out/top, pdk, native, boundary=boundary if top == 'sram_ctrl' else None)
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        return 2
    finally:
        # Waveform tables are scratch: remove them even when the comparison stops early.
        if created:
            purge_waveforms(out)
    return 0 if passed else 2
