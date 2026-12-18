# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare settled Yosys testbench outputs and exercise cell-model faults."""
import re


def rising_samples(path, clock, signals):
    return clock_samples(path, clock, signals, level='1')


def clock_samples(path, clock, signals, *, level):
    """Read settled clock edges, including the first low sample for reset."""
    names = {clock, *signals}
    codes, values = {}, {}
    trace = []
    depth = 0
    definitions_complete = False
    in_comment = False
    previous_tick, previous_clock = 0, None

    def record():
        nonlocal previous_clock
        value = values.get(codes[clock])
        edge = previous_clock == '0' if level == '1' else previous_clock != '0'
        if edge and value == level:
            trace.append(tuple(values[codes[name]] for name in signals))
        previous_clock = value

    with path.open() as stream:
        for raw in stream:
            line = raw.strip()
            command = line.split(None, 1)[0] if line.startswith('$') else None
            if in_comment or command == '$comment':
                in_comment = '$end' not in line.split()
                continue
            if not definitions_complete:
                if command == '$scope':
                    depth += 1
                elif command == '$upscope':
                    depth -= 1
                elif command == '$var' and depth == 1:
                    _, _, _, code, name, *_ = line.split()
                    if name in names:
                        codes[name] = code
                elif command == '$enddefinitions':
                    assert codes.keys() == names, 'Incomplete testbench VCD'
                    definitions_complete = True
                continue
            if not line or command is not None:
                continue
            if line.startswith('#'):
                if not re.fullmatch(r'#[0-9]+', line):
                    raise AssertionError(f'Malformed VCD time marker {line!r}')
                tick = int(line[1:])
                if tick < previous_tick:
                    raise AssertionError(f'VCD time decreased from tick {previous_tick} to tick {tick}')
                if tick > previous_tick:
                    record()
                    previous_tick = tick
            else:
                if line[0] == 'b':
                    value, code = line[1:].split()
                else:
                    value, code = line[0], line[1:]
                if code in codes.values():
                    values[code] = value
    if definitions_complete:
        record()
    assert codes.keys() == names and trace, 'Incomplete testbench VCD'
    return trace


def compare_mapped(rtl, mapped):
    assert rtl and len(mapped) == len(rtl), 'Incomplete mapped simulation'
    for cycle, (expected, actual) in enumerate(zip(rtl, mapped, strict=True)):
        assert None not in expected, f'Undefined RTL output at sample {cycle}'
        assert expected == actual, f'Mapped Verilog differs from RTL at sample {cycle}'


def mutate_module(out, text, label, cell, old, new):
    match = re.search(rf'^module {cell}\(.*?^endmodule$', text, re.M | re.S)
    assert match and match[0].count(old) == 1, f'{label}: cannot apply fault to {cell}'
    path = out/(label+'.v')
    path.write_text(text[:match.start()] + match[0].replace(old, new) + text[match.end():])
    return path


def mapped_faults(out, library, netlist, logic_cell, term, clock_cell):
    text = library.read_text()
    netlist_text = netlist.read_text()
    for cell in (logic_cell, clock_cell):
        assert re.search(rf'^\s*{cell}\s+\S+\s*\(', netlist_text, re.M), (
            f'Mapped library control needs a {cell} instance')
    return (
        mutate_module(out, text, 'inverted-term', logic_cell, term, '~'+term),
        mutate_module(out, text, 'wrong-edge', clock_cell, 'posedge CLK', 'negedge CLK'),
    )


def mapped_fault_mismatch(rtl, mapped, fault):
    try:
        compare_mapped(rtl, mapped)
    except AssertionError as exc:
        assert str(exc).startswith('Mapped Verilog differs from RTL at sample '), str(exc)
        return str(exc)
    raise AssertionError(f'{fault}: library fault escaped mapped simulation')


def equivalence(top, source, gate):
    """Use the same Yosys equivalence passes for Liberty and Verilog models."""
    return f'''read_verilog "{source}"
hierarchy -top {top}
proc
opt
rename {top} gold
design -stash rtl
{gate}
hierarchy -check -top {top}
flatten
proc
opt
rename {top} gate
design -copy-from rtl gold
equiv_make gold gate equiv
hierarchy -top equiv
equiv_simple -short
equiv_induct -seq 4
equiv_status -assert
'''
