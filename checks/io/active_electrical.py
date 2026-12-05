# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read the fixed-cell symbols, functional logic and nominal pad bias."""
from itertools import product
import json
import re

from checks.digital.simulation import mutate_module
from checks.io import shifter_dc as dc
from checks.io.shifters import FIXTURE_PINS
from checks.io.verilog import BENCH, simulate
from checks.models.thkox import bench
from generators.io.active import LIBRARY, LOGIC, PADS, PHYSICAL, SPECS
from generators.io.catalog import BANKS, Bank, Kind
from generators.io.shifters import device_line, inverter
from generators.klayout.netlist_ref import parse
from generators.symbols import generate as symbols
from generators.symbols.schematic import HEADER, label_symbol


def check_symbols(native):
    (native.symbol_dir/'bank_port.sym').write_text(label_symbol().replace('type=label', 'type=iopin'))
    lines, expected = [HEADER.rstrip()], []
    for index, (name, spec) in enumerate(SPECS.items()):
        if spec.kind in PHYSICAL:
            assert not (native.symbol_dir/f'{name}.sym').exists(), name
            continue
        positions = FIXTURE_PINS if spec.kind == Kind.SHIFTER else (
            (0, 45), (0, -45), (-80, -10), (80, -10), (80, 10), (-80, 10))[:len(spec.terminals)]
        x = 250*index
        instance = 'Xpad' + str(index)
        lines.append(f'C {{{name}.sym}} {x} 0 0 0 {{name={instance}}}')
        ports = [f't{index}_{pin.name.lower()}' for pin in spec.terminals]
        for i, ((dx, dy), port) in enumerate(zip(positions, ports, strict=True)):
            lines.append(f'C {{bank_port.sym}} {x+dx} {dy} 0 0 {{name=p{index}_{i} lab={port}}}')
        expected.append(' '.join((instance, *ports, name)).lower())
    path = native.generated/'banked.sch'
    path.write_text('\n'.join((*lines, '')))

    def calls(label):
        netlist = native.netlist_file(path, label)
        return [' '.join(line.lower().split()) for line in netlist.splitlines()
                if line.lower().startswith('x')]

    assert calls('banked-symbols') == expected, 'Banked Xschem pin order mismatch'
    symbol = native.symbol_dir/'IO_BIDIR_IO.sym'
    original = symbol.read_text()
    altered = original.splitlines(keepends=True)
    a, = (i for i, line in enumerate(altered) if line.startswith('B 5 ') and '{name=A ' in line)
    oe, = (i for i, line in enumerate(altered) if line.startswith('B 5 ') and '{name=OE ' in line)
    altered[a], altered[oe] = altered[oe], altered[a]
    try:
        symbol.write_text(''.join(altered))
        actual = calls('banked-symbol-pin-swap')
        difference = [(left, right) for left, right in zip(actual, expected, strict=True) if left != right]
        (left, right), = difference
        good = right.split()
        bad = left.split()
        assert good[-1] == 'io_bidir_io' and bad == [*good[:4], good[5], good[4], *good[6:]], difference
    finally:
        symbol.write_text(original)
    assert calls('banked-symbol-restored') == expected, 'Positive Xschem symbol was not restored'
    return len(expected)


def check_logic(out, library):
    out.mkdir()
    source = out/'models.v'
    text = (library/'verilog'/f'{LIBRARY}.v').read_text()
    source.write_text(text)
    assert text == '\n'.join((library/'verilog'/f'{name}.v').read_text() for name in LOGIC)
    for name in LOGIC:
        header, = re.findall(rf'^module {name}\(([^\n]+)\);\n(.*?)^endmodule$', text, re.M | re.S)
        order, declarations = header
        assert tuple(order.split(', ')) == SPECS[name].pin_order, f'{name}: Verilog pin order'
        assert declarations.splitlines()[:len(SPECS[name].terminals)] == [
            f'  {pin.direction.value.lower()} {pin.name};' for pin in SPECS[name].terminals
        ], f'{name}: Verilog direction'

    bench_path = out/'bench.v'
    points = 0
    for bank in ('C', 'IO'):
        local = re.sub(r'\b(IO_IN|IO_OUT|IO_BIDIR)\b', rf'\1_{bank}', BENCH)
        bench_path.write_text(local)
        observed = simulate(out, bench_path, f'bank-{bank}', source, 'bench',
                            ('input_y', 'output_pad', 'bidir_pad', 'bidir_y'), permit_two_drivers=True)
        expected = []
        for step in range(8):
            a, outside = str(step & 1), str((step >> 1) & 1)
            pad = a if step >= 4 else outside
            expected.append((outside, a, pad, pad))
        assert observed == expected, f'{bank}: functional drive or readback mismatch'
        observed = simulate(out, bench_path, f'float-{bank}', source, 'float_bench', ('pad', 'y'))
        assert observed == [('z', 'z'), ('1', '1')]*4, f'{bank}: disabled PAD did not float'
        points += len(expected)+len(observed)
    mutant = mutate_module(out, text, 'inverted-oe', 'IO_BIDIR_IO',
                           'assign PAD = OE ?', 'assign PAD = !OE ?')
    observed = simulate(out, bench_path, 'float-wrong-oe', mutant, 'float_bench', ('pad', 'y'))
    assert observed == [('1', '1'), ('z', 'z')]*4, 'Inverted OE did not reverse drive and release'
    assert simulate(out, bench_path, 'float-restored', source, 'float_bench', ('pad', 'y')) == [
        ('z', 'z'), ('1', '1')]*4, 'Positive functional view was not restored'

    bench_path.write_text('''module shift_bench(input clk, output up_y, output down_y);
  reg bit_in = 0;
  always @(negedge clk) bit_in <= !bit_in;
  IO_UP up(1'b0, 1'b1, 1'b0, 1'b1, bit_in, up_y);
  IO_DOWN down(1'b0, 1'b1, 1'b0, 1'b1, bit_in, down_y);
endmodule
''')
    samples = simulate(out, bench_path, 'shift-directions', source, 'shift_bench', ('up_y', 'down_y'))
    assert samples == [('0', '0'), ('1', '1')]*4, 'Directional functional model changed polarity'
    return points+len(samples)


def pad_points(name):
    if name == 'IO_IN_IO':
        for fraction in dc.FRACTIONS:
            yield {'PAD': fraction}, {'Y': fraction >= 0.8}
    elif name == 'IO_OUT_IO':
        for fraction in dc.FRACTIONS:
            yield {'A': fraction}, {'PAD': fraction >= 0.8}
    else:
        for a, oe in product(dc.FRACTIONS, repeat=2):
            if oe >= 0.8:
                yield {'A': a, 'OE': oe}, {'PAD': a >= 0.8, 'Y': a >= 0.8}
            else:
                for pad in dc.FRACTIONS:
                    yield {'A': a, 'OE': oe, 'PAD': pad}, {'Y': pad >= 0.8}


def pad_dc(native, library):
    contracts = symbols.all_contracts()
    root = symbols.ROOT
    bounds = json.loads((root/'devices/thkox/loaded_range.json').read_text())['devices']
    supply = BANKS[Bank.IO].nominal_supply_v
    rows = {}
    for name in PADS:
        pins = SPECS[name].pin_order
        text = (library/'spice'/f'{name}.spice').read_text()
        circuit, ignored = parse(text, name)
        header, = (line.split()[2:] for line in text.splitlines() if line.startswith('.subckt '))
        assert not ignored and tuple(header) == pins

        def vector(node):
            ref = node.lower() if node in pins else 'xdut.' + node.lower()
            return f'v({ref})'

        devices = [d for d in circuit['devices'] if d['device'] != 'res_poly']
        for device in devices:
            local = 'VSSIO' if device['device'] == 'nfet_thkox' else 'VDDIO'
            assert device['device'] in bounds and device['terminals']['S'] == device['terminals']['B'] == local
        vectors = list(dict.fromkeys(map(vector, (*pins, *(net for d in devices for net in d['terminals'].values())))))
        rows[name] = []
        for ordinal, (drive, wanted) in enumerate(pad_points(name)):
            loads = [device_line(d, contracts) for pin in wanted
                     for d in inverter(f'Load{pin}', pin, f'LOAD_{pin}', Bank.IO)]
            currents = ['i(vdd)', *(['i(vpad)'] if 'PAD' in drive else [])]
            columns = [*vectors, *currents]
            lines = ['High-bank pad DC',
                     *(f'.lib "{native.library_dir/lib}" {section}' for lib, section in dc.LIBRARIES),
                     text, f'Xdut {" ".join(pins)} {name}', *loads, f'VDD VDDIO VSSIO {supply}',
                     'VSS VSSIO 0 0', '.temp 27', '.options reltol=1e-7 abstol=1e-18 vntol=1e-9',
                     *(f'V{pin} {pin} VSSIO {supply*fraction:g}' for pin, fraction in drive.items())]
            if name == 'IO_BIDIR_IO' and drive == {'A': 0.8, 'OE': 1.0}:
                # The cold start overshoots near ground at OE_BAR and NOR_RAW.
                lines.append('.nodeset v(xdut.oe_bar)=0 v(xdut.nor_raw)=0.1')
                # Keep Newton iteration enabled and disable all operating-point fallbacks.
                lines.extend(('.control', 'optran 1 0 0 0 0 0'))
            else:
                lines.append('.control')
            lines.extend(('set wr_singlescale', 'set wr_vecnames', 'set numdgt=17', 'op',
                          'wrdata op.dat ' + ' '.join(columns), 'quit', '.endc', '.end', ''))
            directory = native.work/f'{name}-{ordinal}'
            code, log = bench.execute(native.executables['ngspice'], directory, '\n'.join(lines))
            label = f'{name} {drive}'
            assert bench.convergence(code, log, ['op'], required=['op'])['verdict'] == 'PASS', label
            value, = bench.data(directory, 'op', columns, 1)
            point = dict(zip(columns, value, strict=True))
            for pin, high in wanted.items():
                volts = point[vector(pin)]
                assert (volts >= dc.VOH*supply if high else volts <= dc.VOL*supply), (label, pin, volts)
            if name == 'IO_BIDIR_IO' and drive['OE'] <= 0.2:
                assert point[vector('PULL_UP')] >= dc.VOH*supply, (label, 'pull-up still enabled')
                assert point[vector('PULL_DOWN')] <= dc.VOL*supply, (label, 'pull-down still enabled')
            for d in devices:
                terminals = {p: point[vector(n)] for p, n in d['terminals'].items()}
                report = dc.terminal_report(d, terminals, contracts)
                assert not report['outside_bias'], (label, d['name'], report['outside_bias'])
                for delta, (lo, hi) in bounds[d['device']].items():
                    pair = delta.removesuffix('_V')
                    volts = dc.difference(terminals[pair[1]], terminals[pair[2]])
                    assert lo <= volts <= hi, (label, d['name'], pair, volts)
            rows[name].append(dict(drive=drive, observed=point))
    return rows
