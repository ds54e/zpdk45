# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the installed Verilog with CDL, LEF and cell logic."""
import json
import re
import subprocess
from env.check_tools import guarded_run

from checks.cells.oracle import parse_lef
from generators.digital.library import EULER_NAMES
from checks.common import write_json
from checks.digital.simulation import mutate_module, rising_samples
from generators.digital.liberty.config import truth_table
from generators.digital.stdcells.generate import ALL_NAMES, topology
from generators.digital.stdcells.install import LIBRARY, VERILOG_VIEW
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import subcircuits

SUPPLIES = ('VDD', 'VSS')
STORAGE = ('DFF_X1', 'DFFR_X1', 'DLH_X1', 'DFF_X2', 'DFF_X4', 'DFFR_X2')
STORAGE_REFERENCE = (0, 1, 2, 0, 0, 1)

# Change data away from clock edges. Sample after each change has settled.
# Columns are D, CLK (or G), RN, then Q for the two flops and the latch.
STEPS = (
    '001xxx', '101xxx', '111111', '011110', '001110', '101110',
    '100100', '001100', '011000', '111001', '101001', '111111',
    '110101', '100101', '110101',  # Rising edge with reset still asserted.
    '111101', '101101', '111111',  # Release while high, then capture 1.
    '101111', '001111', '011000',
    'x1100x', 'x0100x', 'x11xxx',
)


def storage_bench():
    cases = [f"      5'd{i}: {{d, clk, rn}} = 3'b{bits[:3]};"
             for i, bits in enumerate(STEPS)]
    instances = []
    for i, name in enumerate(STORAGE):
        control = '.G(clk)' if name == 'DLH_X1' else '.CLK(clk)'
        if name.startswith('DFFR'):
            control += ', .RN(rn)'
        instances.append(f'  {name} dut_{i}(.D(d), {control}, .Q(q[{len(STORAGE)-1-i}]));')
    return '\n'.join(['module storage(input step);',
                      '  reg [4:0] index = 0;',
                      '  reg d, clk, rn;',
                      f'  wire [{len(STORAGE)-1}:0] q;',
                      *instances,
                      '  always @(negedge step) index <= index + 1;',
                      '  always @* begin',
                      '    case (index)', *cases,
                      "      default: {d, clk, rn} = 3'bxxx;",
                      '    endcase',
                      '  end',
                      'endmodule', ''])


# D, SI, SE, CLK, captured Q. Each data source is tested with opposite data
# and with a change while the clock stays high.
SCAN_STEPS = ('0100x', '01010', '10010', '10000', '10011',
              '01111', '01101', '01111', '10111', '10101', '10110',
              '11110', '11100', '11111')


def scan_bench():
    cases = [f"      4'd{i}: {{d, si, se, clk}} = 4'b{bits[:4]};"
             for i, bits in enumerate(SCAN_STEPS)]
    return '\n'.join(['module scan(input step);',
                      '  reg [3:0] index = 0;',
                      '  reg d, si, se, clk;',
                      '  wire q;',
                      '  SDFF_X1 dut(.D(d), .SI(si), .SE(se), .CLK(clk), .Q(q));',
                      '  always @(negedge step) index <= index + 1;',
                      '  always @* begin',
                      '    case (index)', *cases,
                      "      default: {d, si, se, clk} = 4'bxxxx;",
                      '    endcase',
                      '  end',
                      'endmodule', ''])

# The three cells added by release 5.0. SDFFR_X1 columns: D, SI, SE, CLK, RN.
ADDED_STEPS = ('01000', '01011', '01001', '10001', '10011', '01111', '01101', '01111', '10111',
               '10110', '11111', '11101', '11111', '10101', '10111', '00101', '00111', '11110')


def added_reference():
    """Stimulus and expected Q, buffer output, sum and carry; the other inputs count through all cases."""
    q, previous, rows = 'x', '0', []
    for index, (d, si, se, clk, rn) in enumerate(ADDED_STEPS):
        a, b, ci = (index >> 2) & 1, (index >> 1) & 1, index & 1
        if rn == '0':
            q = '0'
        elif clk == '1' and previous == '0':
            q = si if se == '1' else d
        previous = clk
        rows.append((f'{d}{si}{se}{clk}{rn}{a}{b}{ci}', f'{q}{a}{(a+b+ci) & 1}{(a+b+ci) >> 1}'))
    return rows


def added_bench():
    cases = [f"      5'd{i}: {{d, si, se, clk, rn, a, b, ci}} = 8'b{bits};"
             for i, (bits, _) in enumerate(added_reference())]
    return '\n'.join(['module added(input step);',
                      '  reg [4:0] index = 0;',
                      '  reg d, si, se, clk, rn, a, b, ci;',
                      '  wire [3:0] q;',
                      '  SDFFR_X1 flop(.D(d), .SI(si), .SE(se), .CLK(clk), .RN(rn), .Q(q[3]));',
                      '  CLKBUF_X4 buffer(.A(a), .Y(q[2]));',
                      '  FA_X1 adder(.A(a), .B(b), .CI(ci), .S(q[1]), .CO(q[0]));',
                      '  always @(negedge step) index <= index + 1;',
                      '  always @* begin',
                      '    case (index)', *cases,
                      "      default: {d, si, se, clk, rn, a, b, ci} = 8'bxxxxxxxx;",
                      '    endcase',
                      '  end',
                      'endmodule', ''])


def simulate_added(out, label, load):
    (out/'added.v').write_text(added_bench())
    yosys(out, label, load + 'read_verilog added.v\nhierarchy -check -top added\nproc\nflatten\n'
          f'sim -q -clock step -n {len(ADDED_STEPS)} -vcd {label}.vcd added\n', fresh=(out/f'{label}.vcd',))
    return rising_samples(out/f'{label}.vcd', 'step', ('q',))


def compare_added(trace):
    assert len(trace) == len(ADDED_STEPS), 'Incomplete added-cell simulation'
    for i, ((actual,), (_, expected)) in enumerate(zip(trace, added_reference(), strict=True)):
        for cell, got, wanted in zip(('SDFFR_X1', 'CLKBUF_X4', 'FA_X1.S', 'FA_X1.CO'), actual, expected, strict=True):
            assert got == wanted, f'{cell}: output differs at step {i}'


# The longest Yosys cell fixture, including executable startup, took 0.040 s.
YOSYS_HANG_SECONDS = 60


def yosys(out, name, script, *, fresh=()):
    path = out/(name+'.ys')
    path.write_text(script)
    result = guarded_run([executable('yosys'), '-Q', '-T', '-s', path.name], cwd=out,
                         operation=f'Yosys {name}', stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, timeout=YOSYS_HANG_SECONDS, fresh=fresh)
    (out/(name+'.log')).write_text(result.stdout)
    assert result.returncode == 0, f'Yosys failed in {name}.ys'
    return result.stdout


def ports_agree(modules, cdl, lef, *, powered=False):
    assert modules.keys() == lef.keys(), 'Verilog module inventory differs from LEF'
    assert {name.lower() for name in modules} == cdl.keys(), 'Verilog module inventory differs from CDL'
    for name, module in modules.items():
        abstract = lef[name]['pins']
        expected = tuple(pin for pin in abstract if powered or pin not in SUPPLIES)
        netlist = tuple(pin for pin in cdl[name.lower()][1] if powered or pin not in SUPPLIES)
        assert tuple(module['ports']) == expected == netlist, f'{name}: Verilog port order differs'
        for pin, spec in module['ports'].items():
            assert spec['direction'] == abstract[pin]['DIRECTION'][0].lower(), (
                f'{name}: Verilog direction differs for {pin}')
        if all(pin in SUPPLIES for pin in abstract):
            assert not module['cells'], f'{name}: physical cell has functional logic'


def truth_script(tables):
    lines = []
    for name, (pins, _) in tables.items():
        args = ''.join(f' -table {pin}' for pin in pins)
        lines += [f'log TRUTH {name}', f'cd {name}', f'eval{args} -show Y', 'cd ..']
    return '\n'.join(lines) + '\n'


def read_truth(log, tables):
    fields = re.split(r'^TRUTH (\w+) *$', log, flags=re.M)[1:]
    assert tuple(fields[::2]) == tuple(tables), 'Missing or unexpected Yosys truth tables'
    result = {}
    for name, section in zip(fields[::2], fields[1::2], strict=True):
        pins, _ = tables[name]
        if pins:
            header, = re.findall(r'^ +((?:\\\w+ +)+)\| +\\Y *$', section, re.M)
            order = [header.split().index('\\'+pin) for pin in pins]
            rows = re.findall(r"^ *((?:1'[01] +)+)\| +1'([01]) *$", section, re.M)
            assert len(rows) == 2**len(pins), f'{name}: incomplete Yosys truth table'
            result[name] = {tuple(int(bits.split()[i][-1]) for i in order): int(value)
                            for bits, value in rows}
        else:
            value, = re.findall(r"^Eval result: \\Y = 1'([01])\.$", section, re.M)
            result[name] = {(): int(value)}
    return result


def compare_truth(actual, expected):
    for name, rows in actual.items():
        assert rows == expected[name], f'{name}: functional truth table differs'


def expect_mismatch(action, message):
    try:
        action()
    except AssertionError as failure:
        assert str(failure) == message, str(failure)
    else:
        raise AssertionError(f'Fault escaped: {message}')


def simulate_storage(out, label, load, *, bench='storage'):
    steps, signals = ((STEPS, ('index', 'd', 'clk', 'rn', 'q')) if bench == 'storage'
                      else (SCAN_STEPS, ('index', 'd', 'si', 'se', 'clk', 'q')))
    vcd = label+'.vcd'
    yosys(out, label, load + f'read_verilog {bench}.v\n'
          f'hierarchy -check -top {bench}\nproc\nflatten\n'
          f'sim -q -clock step -n {len(steps)} -vcd {vcd} {bench}\n', fresh=(out/vcd,))
    return rising_samples(out/vcd, 'step', signals)


def compare_storage(trace):
    assert len(trace) == len(STEPS), 'Incomplete storage simulation'
    for i, (sample, step) in enumerate(zip(trace, STEPS, strict=True)):
        index, d, clk, rn, q = sample
        assert int(index, 2) == i and d+clk+rn == step[:3], f'Incorrect storage stimulus at step {i}'
        for cell, actual, reference in zip(STORAGE, q, STORAGE_REFERENCE, strict=True):
            assert actual == step[3+reference], f'{cell}: storage output differs at step {i}'


def compare_scan(trace):
    assert len(trace) == len(SCAN_STEPS), 'Incomplete scan simulation'
    for i, ((index, *sample), expected) in enumerate(zip(trace, SCAN_STEPS, strict=True)):
        assert int(index, 2) == i and ''.join(sample[:-1]) == expected[:-1], (
            f'Incorrect scan stimulus at step {i}')
        assert sample[-1] == expected[-1], f'SDFF_X1: scan output differs at step {i}'


def truth_tables():
    return {name: (topology(name)[0][:-3], dict(truth_table(name)))
            for name in ALL_NAMES if 'Y' in topology(name)[0]}


def check_liberty_truth(out, path, names):
    out.mkdir(parents=True, exist_ok=True)
    tables = {name: table for name, table in truth_tables().items() if name in names}
    actual = read_truth(yosys(out, 'liberty', f'read_liberty -ignore_miss_func "{path}"\n'
                              + truth_script(tables)), tables)
    compare_truth(actual, {name: rows for name, (_, rows) in tables.items()})
    return sum(len(rows) for _, rows in tables.values())


def run(out, library, *, compact=False):
    names = EULER_NAMES if compact else ALL_NAMES
    out.mkdir(parents=True, exist_ok=True)
    verilog = library/VERILOG_VIEW
    cdl, ignored = subcircuits((library/'cdl'/(LIBRARY+'.cdl')).read_text())
    assert not ignored
    lef = parse_lef((library/'lef'/(LIBRARY+'.lef')).read_text(),
                    ('metal1', 'via1', 'metal2') if compact else ('metal1',))['macros']
    tables = truth_tables()
    expected = {name: rows for name, (_, rows) in tables.items()}
    truth = truth_script(tables)
    (out/'storage.v').write_text(storage_bench())
    (out/'scan.v').write_text(scan_bench())
    for label, flag in (('signal', ''), ('powered', '-DUSE_POWER_PINS ')):
        load = f'read_verilog {flag}"{verilog}"\n'
        yosys(out, label, load + f'proc\nwrite_json {label}.json\n' + truth, fresh=(out/f'{label}.json',))
        report = json.loads((out/(label+'.json')).read_text())
        ports_agree(report['modules'], cdl, lef, powered=bool(flag))
        observed = read_truth((out/(label+'.log')).read_text(), tables)
        compare_truth(observed, expected)
        compare_storage(simulate_storage(out, label+'-storage', load))
        compare_scan(simulate_storage(out, label+'-scan', load, bench='scan'))
        if compact:
            compare_added(simulate_added(out, label+'-added', load))

    text = verilog.read_text()
    term = mutate_module(out, text, 'inverted-term', 'NOR2_X1', '(~A & ~B)', '~(~A & ~B)')
    actual = read_truth(yosys(out, 'inverted-term', f'read_verilog {term.name}\n' + truth), tables)
    expect_mismatch(lambda: compare_truth(actual, expected), 'NOR2_X1: functional truth table differs')
    swapped = mutate_module(out, text, 'swapped-ports', 'NOR2_X1',
                            'input A,\n  input B,', 'input B,\n  input A,')
    yosys(out, 'swapped-ports', f'read_verilog {swapped.name}\nproc\nwrite_json swapped-ports.json\n',
          fresh=(out/'swapped-ports.json',))
    modules = json.loads((out/'swapped-ports.json').read_text())['modules']
    expect_mismatch(lambda: ports_agree(modules, cdl, lef), 'NOR2_X1: Verilog port order differs')
    wrong_edge = mutate_module(out, text, 'wrong-edge', 'DFF_X1', 'posedge CLK', 'negedge CLK')
    no_reset = mutate_module(out, text, 'no-reset', 'DFFR_X1',
                             "always @(posedge CLK or negedge RN)\n    if (!RN) Q <= 1'b0;\n    else Q <= D;",
                             'always @(posedge CLK)\n    Q <= D;')
    for fault, message in ((wrong_edge, 'DFF_X1: storage output differs at step 2'),
                           (no_reset, 'DFFR_X1: storage output differs at step 6')):
        trace = simulate_storage(out, fault.stem, f'read_verilog {fault.name}\n')
        expect_mismatch(lambda: compare_storage(trace), message)
    swapped_scan = mutate_module(out, text, 'swapped-scan', 'SDFF_X1', 'SE ? SI : D', 'SE ? D : SI')
    trace = simulate_storage(out, swapped_scan.stem, f'read_verilog {swapped_scan.name}\n', bench='scan')
    expect_mismatch(lambda: compare_scan(trace), 'SDFF_X1: scan output differs at step 1')
    added = ()
    if compact:
        added = (('SDFFR_X1', 'SE ? SI : D', 'SE ? D : SI', 'SDFFR_X1'), ('FA_X1', 'assign CO = ', 'assign CO = ~', 'FA_X1.CO'))
        for cell, old, new, subject in added:
            fault = mutate_module(out, text, 'added-'+cell, cell, old, new)
            trace = simulate_added(out, fault.stem, f'read_verilog {fault.name}\n')
            try:
                compare_added(trace)
            except AssertionError as failure:
                assert str(failure).startswith(subject+': output differs'), str(failure)
            else:
                raise AssertionError(f'Fault escaped: {cell}')
    counts = dict(verilog_port_lists_matched=2*len(names),
                  verilog_truth_vectors_matched=sum(map(len, expected.values())),
                  verilog_storage_cells_simulated=len(STORAGE)+1+bool(compact),
                  verilog_controls_detected=5+len(added))
    version = report['creator'].split()[1]
    write_json(out/'observations.json', dict(counts=counts, yosys=version))
    return counts, version
