# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check banked IO port agreement and four-state functional behavior."""
import argparse
from dataclasses import dataclass
from fractions import Fraction
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import BUILD, command, write_json
from checks.digital.simulation import mutate_module, rising_samples
from checks.io.views import read_gds, shapes
from env.lock import load_lock
from generators.io.active import LIBRARY, LOGIC, SPECS, install
from generators.io.catalog import Direction
from generators.io.frame import CORE_METAL, Frame
from generators.klayout.manifest import check_version, executable
from generators.klayout.netlist_ref import subcircuits


CELLS = ('IO_UP', 'IO_DOWN', 'IO_IN_IO', 'IO_OUT_IO', 'IO_BIDIR_IO')
CYCLES = 16
BENCH = """`define IO_RAILS .VSSIO(1'b0), .VDDIO(1'b1)
`define SHIFT_RAILS .VSSC(1'b0), .VDDC(1'b1), `IO_RAILS

module standalone(input clk, output a, outside, oe, up_y, down_y,
                  input_y, output_pad, bidir_pad, bidir_y);
  reg [2:0] step = 0;
  always @(negedge clk) step <= step + 1'b1;
  assign {oe, outside, a} = step;
  assign bidir_pad = oe ? 1'bz : outside;
  IO_UP up(`SHIFT_RAILS, .A(a), .Y(up_y));
  IO_DOWN down(`SHIFT_RAILS, .A(a), .Y(down_y));
  IO_IN_IO rx(`IO_RAILS, .PAD(outside), .Y(input_y));
  IO_OUT_IO tx(`IO_RAILS, .A(a), .PAD(output_pad));
  IO_BIDIR_IO bi(`IO_RAILS, .PAD(bidir_pad), .A(a), .OE(oe), .Y(bidir_y));
endmodule

module chained(input clk, output core_a, outside, core_oe, pad_out,
               core_in_y, bidir_pad, core_bidir_y);
  reg [2:0] step = 0;
  always @(negedge clk) step <= step + 1'b1;
  assign {core_oe, outside, core_a} = step;
  wire io_a, io_oe, io_in_y, io_bidir_y;
  assign bidir_pad = core_oe ? 1'bz : outside;
  IO_UP up_a(`SHIFT_RAILS, .A(core_a), .Y(io_a));
  IO_OUT_IO tx(`IO_RAILS, .A(io_a), .PAD(pad_out));
  IO_IN_IO rx(`IO_RAILS, .PAD(outside), .Y(io_in_y));
  IO_DOWN down_in(`SHIFT_RAILS, .A(io_in_y), .Y(core_in_y));
  IO_UP up_oe(`SHIFT_RAILS, .A(core_oe), .Y(io_oe));
  IO_BIDIR_IO bi(`IO_RAILS, .PAD(bidir_pad), .A(io_a), .OE(io_oe), .Y(io_bidir_y));
  IO_DOWN down_bidir(`SHIFT_RAILS, .A(io_bidir_y), .Y(core_bidir_y));
endmodule

module floating(input clk, output a, oe, pad, y);
  reg [2:0] step = 0;
  always @(negedge clk) step <= step + 1'b1;
  assign oe = step[0];
  assign a = step[2] ? 1'bx : step[1];
  IO_BIDIR_IO bi(`IO_RAILS, .PAD(pad), .A(a), .OE(oe), .Y(y));
endmodule
"""

SIGNALS = {
    'standalone': ('a', 'outside', 'oe', 'up_y', 'down_y', 'input_y', 'output_pad',
                   'bidir_pad', 'bidir_y'),
    'chained': ('core_a', 'outside', 'core_oe', 'pad_out', 'core_in_y', 'bidir_pad', 'core_bidir_y'),
    'floating': ('a', 'oe', 'pad', 'y'),
}


def verilog_ports(path, name, work):
    output = work/f'{name}-ports.json'
    script = work/f'{name}-ports.ys'
    source = str(path.absolute())
    assert not any(char in source for char in '\n\r"\\'), f'{name}: unsupported Verilog path'
    script.write_text(f'read_verilog "{source}"\nproc\nwrite_json {output.name}\n')
    output.unlink(missing_ok=True)
    command([executable('yosys'), '-Q', '-T', '-s', script.name], work/f'{name}-ports.log', cwd=work, timeout=30)
    modules = json.loads(output.read_text())['modules']
    assert modules.keys() == {name}, f'{name}: expected one Verilog module'
    # Yosys emits ports in port-ID order. JSON decoding preserves that order.
    ports = modules[name]['ports']
    return tuple(ports), {pin: data['direction'].upper() for pin, data in ports.items()}


@dataclass(frozen=True)
class LefMacro:
    size: tuple
    directions: dict
    access: dict


def read_lef(path, name):
    """Read the outline and rectangular terminal access of an emitted IO macro."""
    uncommented = re.sub(r'#[^\n]*', '', path.read_text())
    text = ' '.join(re.findall(r'[^;\s]+|;', uncommented))
    macros = re.findall(r'(?i)(?<!\S)MACRO (\S+) (.*?) END \1(?= |$)', text)
    assert len(re.findall(r'(?i)(?<!\S)MACRO(?= |$)', text)) == len(macros) == 1 and macros[0][0] == name, (
        f'{name}: expected one LEF macro')
    body = macros[0][1]
    header = re.split(r'(?i)(?<!\S)(?:PIN|OBS)(?= |$)', body, maxsplit=1)[0]
    sizes = re.findall(r'(?i)(?<!\S)SIZE (\S+) BY (\S+) ;', header)
    origins = re.findall(r'(?i)(?<!\S)ORIGIN (\S+) (\S+) ;', header)
    assert len(sizes) == len(origins) == 1, f'{name}: expected LEF SIZE and ORIGIN declarations'
    size = tuple(map(Fraction, sizes[0]))
    assert min(size) > 0 and tuple(map(Fraction, origins[0])) == (0, 0), f'{name}: invalid LEF outline'

    pins = re.findall(r'(?i)(?<!\S)PIN (\S+) (.*?) END \1(?= |$)', body)
    assert len(re.findall(r'(?i)(?<!\S)PIN(?= |$)', body)) == len(pins), f'{name}: malformed LEF pin block'
    directions, access = {}, {}
    for pin, block in pins:
        roles = re.findall(r'(?i)(?<!\S)DIRECTION (\S+) ;', block)
        assert pin not in directions and len(roles) == 1 and roles[0].upper() in Direction, (
            f'{name}: invalid LEF direction for {pin}')
        directions[pin] = roles[0].upper()
        access[pin] = lef_access(block, f'{name}/{pin}')
    return LefMacro(size, directions, access)


def lef_access(block, terminal):
    rectangles = []
    for port in re.findall(r'(?i)(?<!\S)PORT (.*?) END(?= |$)', block):
        layer = None
        for statement in port.split(';'):
            fields = statement.split()
            if not fields:
                continue
            keyword, *args = fields
            match keyword.upper():
                case 'LAYER':
                    layer, = args
                case 'RECT':
                    assert layer and len(args) == 4, f'{terminal}: invalid LEF access rectangle'
                    rectangles.append((layer, tuple(map(Fraction, args))))
                case 'CLASS':
                    pass
                case _:
                    raise AssertionError(f'{terminal}: unsupported LEF port statement {keyword}')
    assert rectangles, f'{terminal}: missing LEF access rectangles'
    return rectangles


def audit_text_ports(library, name, work, lef):
    spec = SPECS[name]
    order, directions = verilog_ports(library/'verilog'/f'{name}.v', name, work)
    assert order == spec.pin_order, f'{name}: Verilog port order mismatch with catalog'
    assert directions == {pin.name: pin.direction.value for pin in spec.terminals}, (
        f'{name}: Verilog port direction mismatch with catalog')
    for view in ('cdl', 'spice'):
        definitions, _ = subcircuits((library/view/f'{name}.{view}').read_text())
        assert definitions.keys() == {name.lower()} and definitions[name.lower()][0] == name, (
            f'{name}: expected one {view.upper()} subcircuit')
        assert tuple(definitions[name.lower()][1]) == order, f'{name}: {view.upper()} port order mismatch'
    assert lef.directions.keys() == directions.keys(), f'{name}: LEF port set mismatch'
    for pin in order:
        observed = lef.directions[pin]
        assert observed == directions[pin], (
            f'{name}: LEF direction mismatch for {pin} (expected {directions[pin]}, observed {observed})')
    return dict(port_order=list(order), directions=directions)


def audit_gds(path, name, frame, lef):
    import klayout.db as db

    layout, cell = read_gds(path, name, frame)
    units = 1000 / frame.inputs.dbu_nm

    def dbu(values):
        scaled = tuple(value * units for value in values)
        assert all(value.denominator == 1 for value in scaled), f'{name}: LEF coordinate off the GDS grid'
        return tuple(map(int, scaled))

    outline = db.Box(0, 0, *dbu(lef.size))
    expected = {}
    for pin, rectangles in lef.access.items():
        for layer, coords in rectangles:
            key = layer, dbu(coords)
            assert key not in expected, f'{name}: duplicate LEF pin box on {layer}'
            expected[key] = pin

    # Terminals with a core access carry their label there. The additional
    # supply rail rectangles still have to match their own LEF terminal.
    label_layers = {pin.name: CORE_METAL if CORE_METAL in pin.contacts else pin.contacts[0]
                    for pin in SPECS[name].terminals}
    found, labelled, covered = set(), set(), {}
    for layer, info in frame.inputs.layers.items():
        if 'pin' not in info['purposes']:
            continue
        boxes = {}
        for shape in shapes(layout, cell, frame, layer, 'pin'):
            assert shape.is_box(), f'{name}: nonrectangular GDS pin on {layer}'
            box = shape.box
            assert box.inside(outline), f'{name}: GDS pin box on {layer} outside the LEF outline'
            key = layer, (box.left, box.bottom, box.right, box.top)
            assert key in expected and key not in boxes, f'{name}: unexpected or duplicate GDS pin box on {layer}'
            boxes[key] = box
        found.update(boxes)

        for shape in shapes(layout, cell, frame, layer, 'label'):
            if not shape.is_text():
                continue
            label = shape.text
            point = db.Point(label.x, label.y)
            hits = [key for key, box in boxes.items() if box.contains(point)]
            if label.string not in label_layers and not hits:
                continue  # Internal net label.
            assert (len(hits) == 1 and expected[hits[0]] == label.string
                    and label_layers.get(label.string) == layer), (
                f'{name}: GDS label {label.string} does not mark its own {layer} pin box')
            assert label.string not in covered and hits[0] not in labelled, (
                f'{name}: duplicate GDS label for {label.string}')
            labelled.add(hits[0])
            covered[label.string] = [info['gds_layer'], info['purposes']['label']]
    assert found == expected.keys(), f'{name}: missing GDS pin boxes from LEF'
    assert (covered.keys() == label_layers.keys()
            and labelled == {key for key, pin in expected.items() if key[0] == label_layers[pin]}), (
        f'{name}: missing GDS label on terminal access')
    return covered


def audit_ports(library, work):
    frame = Frame()
    cells = {}
    for name in CELLS:
        lef = read_lef(library/'lef'/f'{name}.lef', name)
        cells[name] = audit_text_ports(library, name, work, lef)
        labels = audit_gds(library/'gds'/f'{name}.gds', name, frame, lef)
        cells[name]['gds_label_layers'] = {pin: labels[pin] for pin in cells[name]['port_order']}
    return cells


def install_models(work):
    install(work)
    library = work/'libs.ref'/LIBRARY
    source = library/'verilog'/f'{LIBRARY}.v'
    assert source.read_bytes() == b'\n'.join((source.parent/f'{name}.v').read_bytes() for name in LOGIC), (
        'Individual and combined banked Verilog models disagree')
    models = work/'models.v'
    shutil.copyfile(source, models)
    (work/'benches.v').write_text(BENCH)
    return library, models


def tool_versions(work):
    import klayout.db as db

    pins = {pin['name']: pin for pin in load_lock()}
    result = command([executable('yosys'), '-V'], work/'yosys-version.log', timeout=30)
    yosys, = re.findall(r'^Yosys (\S+)', result.stdout, re.M)
    check_version(yosys, pins['openroad']['components']['yosys']['version'])
    check_version(db.__version__, pins['klayout-python']['version'])
    return dict(yosys=yosys, klayout=db.__version__)


def simulate(work, source, top, label, *, fatal_assertions=True):
    script = work/f'{label}.ys'
    vcd = work/f'{label}.vcd'
    vcd.unlink(missing_ok=True)
    # The shared-pad benches use formal driver exclusion. Simulate the floating pad
    # directly because formal lowering replaces a disabled merged output with X.
    shared = '' if top == 'floating' else (
        'tribuf -formal\ncheck -assert\nselect -assert-count 2 t:$assert\n')
    assertion_flag = ' -assert' if fatal_assertions else ''
    script.write_text(f'read_verilog {source.name} benches.v\n'
                      f'hierarchy -check -top {top}\nproc\nflatten\n{shared}'
                      f'sim -q{assertion_flag} -clock clk -n {CYCLES} -vcd {vcd.name}\n')
    command([executable('yosys'), '-Q', '-T', '-s', script], work/f'{label}.log', cwd=work, timeout=30)
    return rising_samples(vcd, 'clk', SIGNALS[top])


def expected_samples(top):
    for cycle in range(CYCLES):
        step = cycle % 8
        if top == 'floating':
            a = 'x' if step & 4 else str((step >> 1) & 1)
            oe = str(step & 1)
            pad = a if oe == '1' else 'z'
            yield a, oe, pad, pad
            continue
        a, outside, oe = (str((step >> bit) & 1) for bit in range(3))
        pad = a if oe == '1' else outside
        if top == 'standalone':
            yield a, outside, oe, a, a, outside, a, pad, pad
        else:
            yield a, outside, oe, a, outside, pad, pad


def check_samples(top, observed):
    assert len(observed) == CYCLES, f'{top}: expected {CYCLES} rising edges, got {len(observed)}'
    for cycle, (want, got) in enumerate(zip(expected_samples(top), observed, strict=True), 1):
        for signal, expected, actual in zip(SIGNALS[top], want, got, strict=True):
            assert actual == expected, (
                f'{top}: cycle {cycle} {signal} expected {expected}, observed {actual}')
    return len(observed)


def rejected(probe, *args, reason):
    try:
        probe(*args)
    except AssertionError as exc:
        if not str(exc).startswith(reason):
            raise
        return str(exc)
    raise AssertionError(f'Planted fault escaped detection (expected {reason})')


def inverted_up_control(work, source):
    label = 'inverted-io-up'
    mutant = mutate_module(work, source.read_text(), label, 'IO_UP', 'assign Y = A;', 'assign Y = ~A;')
    # Inversion also creates overlap on the shifted OE path. Let Yosys report
    # that assertion while completing the trace for the transmit data path.
    observed = simulate(work, mutant, 'chained', label, fatal_assertions=False)
    mismatch = rejected(check_samples, 'chained', observed,
                        reason='chained: cycle 1 pad_out expected 0, observed 1')
    log = (work/f'{label}.log').read_text()
    assert re.search(r'(?m)^Warning: Assertion chained\.\$tribuf_conflict.* failed\.$', log), (
        'Inverted shifted OE did not trip the contention assertion')
    return dict(status='caught', mismatch=mismatch, contention='Yosys tri-state assertion failed')


def missing_tristate_control(work, source):
    label = 'missing-tristate'
    mutant = mutate_module(work, source.read_text(), label, 'IO_BIDIR_IO',
                           "assign PAD = OE ? A : 1'bz;", 'assign PAD = A;')
    observed = simulate(work, mutant, 'floating', label)
    mismatch = rejected(check_samples, 'floating', observed,
                        reason='floating: cycle 1 pad expected z, observed 0')
    shared = f'{label}-shared'
    try:
        simulate(work, mutant, 'standalone', shared)
    except RuntimeError:
        log = (work/f'{shared}.log').read_text()
        if ('Warning: multiple conflicting drivers for standalone.' not in log
                or "problems in 'check -assert'" not in log):
            raise
    else:
        raise AssertionError('Shared pad accepted the unconditional bidirectional driver')
    return dict(status='caught', mismatch=mismatch, contention='Yosys found multiple conflicting drivers')


def swapped_cdl_control(work, library):
    copy = work/'swapped-cdl'
    shutil.copytree(library, copy)
    path = copy/'cdl'/'IO_BIDIR_IO.cdl'
    text, count = re.subn(r'(?m)^(\.subckt IO_BIDIR_IO [^\n]+ PAD) A OE Y$',
                          r'\1 OE A Y', path.read_text())
    assert count == 1, 'Expected one IO_BIDIR_IO CDL header for the pin swap'
    path.write_text(text)
    mismatch = rejected(audit_ports, copy, copy, reason='IO_BIDIR_IO: CDL port order mismatch')
    return dict(status='caught', mismatch=mismatch)


def wrong_lef_direction_control(work, library):
    copy = work/'wrong-lef-direction'
    shutil.copytree(library, copy)
    path = copy/'lef'/'IO_OUT_IO.lef'
    text, count = re.subn(r'(?m)^(  PIN PAD\n    DIRECTION )OUTPUT ;$',
                          r'\1INPUT ;', path.read_text())
    assert count == 1, 'Expected one IO_OUT_IO LEF PAD direction for the direction control'
    path.write_text(text)
    mismatch = rejected(audit_ports, copy, copy, reason='IO_OUT_IO: LEF direction mismatch for PAD')
    return dict(status='caught', mismatch=mismatch)


def run(work):
    versions = tool_versions(work)
    library, source = install_models(work)
    ports = audit_ports(library, work)
    traces = {top: simulate(work, source, top, top) for top in SIGNALS}
    cycles = {top: check_samples(top, trace) for top, trace in traces.items()}
    floating = traces['floating']
    controls = {
        'inverted_io_up': inverted_up_control(work, source),
        'missing_tristate': missing_tristate_control(work, source),
        'swapped_cdl_order': swapped_cdl_control(work, library),
        'wrong_lef_direction': wrong_lef_direction_control(work, library),
    }
    return dict(name='io/banked_verilog', status='pass', tool_versions=versions, counts=dict(
        cells=len(ports), terminals=sum(len(cell['port_order']) for cell in ports.values()),
        standalone_cycles=cycles['standalone'], chained_cycles=cycles['chained'],
        chained_combinations=len({row[:3] for row in traces['chained']}),
        floating_cycles=cycles['floating'], high_z_cycles=sum(row[2] == 'z' for row in floating),
        known_drive_cycles=sum(row[2] in ('0', '1') for row in floating),
        unknown_drive_cycles=sum(row[2] == 'x' for row in floating), controls=len(controls)),
        views=['GDS', 'LEF', 'CDL', 'SPICE', 'Verilog'], ports=ports, negative_controls=controls)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    BUILD.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(prefix='io-banked-verilog-', dir=BUILD))
    write_json(args.out, run(work))
    print('Banked IO Verilog and port audit passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
