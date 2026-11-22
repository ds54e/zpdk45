# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Route and simulate a scan version of the shipped four-bit counter."""
import re
from collections import Counter

from checks.common import ROOT, job_budget, write_json
from checks.digital.simulation import rising_samples
from generators.digital.flow import scripts
from generators.digital.flow.physical import inventory
from generators.digital.flow.run import Runner, run
from generators.digital.flow.validate import timing
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.stdcells.candidate_topology import SCAN_CELL
from generators.digital.stdcells.install import LIBRARY, VERILOG_VIEW
from generators.klayout.manifest import executable
from .scan import CORNERS

TOP = 'counter4'
EXAMPLE = ROOT/'examples/digital'/TOP
PDK = ROOT/'build/pdk'
LIBRARY_PATH = 'libs.ref/' + LIBRARY
BASE_CELL = 'DFF_X1'
PATTERN = '1101'
# The intervening zero also exposes a direct scan_in-to-scan_out bypass.
SCAN_INPUT = PATTERN + '0' + PATTERN
COUNTER_BITS = tuple(f'q[{i}]' for i in range(len(PATTERN)))
PORTS = ('scan_in', 'scan_en', 'scan_out')


def instances(text, cell):
    return re.finditer(rf'^([ \t]*){cell}[ \t]+(\S+)[ \t]*\((.*?)\);', text, re.M | re.S)


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f'Expected exactly one {old!r}')
    return text.replace(old, new, 1)


def counter_registers(text, cell, pin_names):
    registers = {}
    for match in instances(text, cell):
        pins = dict(re.findall(r'\.(\w+)\(([^()]*)\)', match[3]))
        if pins.keys() != pin_names or pins['Q'] in registers:
            raise ValueError(f'Unexpected {cell} counter register pinout')
        registers[pins['Q']] = match
    if registers.keys() != set(COUNTER_BITS):
        raise ValueError('Expected one synthesized register per counter bit')
    return registers


def stitch(text):
    """Preserve the counter logic and stitch registers in q[0] to q[3] order."""
    registers = counter_registers(text, BASE_CELL, {'CLK', 'D', 'Q'})
    for output, source in zip(COUNTER_BITS, (PORTS[0], *COUNTER_BITS[:-1]), strict=True):
        match = registers[output]
        pins = match[3].rstrip() + f',\n    .SI({source}),\n    .SE({PORTS[1]})\n{match[1]}'
        instance = f'{match[1]}{SCAN_CELL} {match[2]} ({pins});'
        text = replace_once(text, match[0], instance)
    text, count = re.subn(r'^(module counter4\([^\n;]*)\);$', r'\1, scan_in, scan_en, scan_out);',
                          text, flags=re.M)
    if count != 1:
        raise ValueError('Expected one synthesized counter module header')
    ending = ('  input scan_in, scan_en;\n  output scan_out;\n'
              f'  assign scan_out = {COUNTER_BITS[-1]};\nendmodule')
    return replace_once(text, 'endmodule', ending), registers[COUNTER_BITS[2]][2]


def rewire_scan_input(text, match, source):
    body, count = re.subn(r'\.SI\([^()]+\)', f'.SI({source})', match[0])
    if count != 1 or body == match[0]:
        raise ValueError('Expected one different scan input on the control instance')
    return replace_once(text, match[0], body)


def broken_scan(text, instance):
    for match in instances(text, SCAN_CELL):
        if match[2] == instance:
            return rewire_scan_input(text, match, "1'b0")
    raise ValueError('Expected the broken-chain control instance')


def wrong_order_scan(text):
    """Swap q[0] and q[2], which hold equal bits after shifting 1101."""
    registers = counter_registers(text, SCAN_CELL, {'CLK', 'D', 'Q', 'SI', 'SE'})
    order = ('q[2]', 'q[1]', 'q[0]', 'q[3]')
    for output, source in zip(order, (PORTS[0], *order[:-1]), strict=True):
        text = rewire_scan_input(text, registers[output], source)
    return text


def route_scan(out, pdk, sdc, synth, jobs):
    out.mkdir()
    (out/'synth.v').write_text(synth)
    libraries = read(pdk/LIBERTY_PATH)
    typical = libraries.path('tt')
    early = libraries.path('tt', 'min')
    runner = Runner(out, [sdc, typical, early], jobs)
    openroad = executable('openroad')
    outputs = {'floorplan': ['floorplan.odb'], 'placement': ['placed.odb'],
               'clock-tree': ['clock.odb'], 'power-grid': ['power.odb'],
               'global-route': ['global.odb', 'route.guide'],
               'detailed-route': ['routed.odb', 'routed.def', 'routed.v', 'inventory.tsv']}
    for stage, text in scripts.stages(pdk, TOP, typical, sdc):
        if stage == 'power-grid':
            log = runner.openroad('hold-repair', scripts.hold_repair(pdk, early, sdc),
                                  openroad, outputs=['hold.odb'])
            if 'HOLD_BUFFERS 0' not in log.splitlines():
                text = scripts.power_grid(pdk, typical, sdc, 'hold.odb')
        runner.openroad(stage, text, openroad, outputs=outputs[stage])
    runner.openroad('parasitics', scripts.parasitics(pdk, typical, sdc), openroad,
                    outputs=['nominal.spef'])
    for corner in CORNERS:
        lib = libraries.timing(corner)
        runner.openroad('timing-'+corner, scripts.timing(pdk, lib, sdc), openroad, inputs=lib)


def flow_results(out, pdk):
    cells, pins, ports, counts = inventory(out/'inventory.tsv')
    if any(set(pins[name]) != {'D', 'SI', 'SE', 'CLK', 'Q', 'VDD', 'VSS'}
           for name in cells if cells[name] == SCAN_CELL):
        raise AssertionError('Routed scan register has unconnected pins')
    assert 'ROUTE_DRVS 0' in (out/'detailed-route.log').read_text().splitlines()
    shapes = (pdk/LIBRARY_PATH/'lef'/f'{LIBRARY}.lef').read_text()
    areas = {name: float(w)*float(h) for name, w, h in re.findall(
        r'^MACRO (\w+)\n.*?^  SIZE ([\d.]+) BY ([\d.]+) ;', shapes, re.M | re.S)}
    masters = Counter(cells.values())
    die = re.search(r'^DIEAREA \( (\d+) (\d+) \) \( (\d+) (\d+) \) ;',
                    (out/'routed.def').read_text(), re.M)
    x, y, right, top = map(int, die.groups())
    return dict(placed_cell_area_um2=round(sum(areas[m]*n for m, n in masters.items()), 6),
                die_area_um2=round((right-x)*(top-y)/counts['UNITS']**2, 6),
                cells=masters, routed_ports=sorted({p[0] for p in ports}),
                timing={corner: timing((out/f'timing-{corner}.log').read_text()) for corner in CORNERS})


def expected_scan_shift():
    width = len(PATTERN)
    return dict(readback=PATTERN,
                parallel_states=[SCAN_INPUT[i:i+width] for i in range(len(SCAN_INPUT)-width+1)])


def scan_shift(samples):
    width = len(PATTERN)
    return dict(readback=''.join(serial for _, serial, _, _ in samples[width:2*width]),
                parallel_states=[q for _, _, q, _ in samples[width-1:len(SCAN_INPUT)]])


def scan_simulation(out, routed, pdk, rtl, fault_instance, jobs):
    model = pdk/LIBRARY_PATH/VERILOG_VIEW
    out.mkdir()
    routed_text = routed.read_text()
    faulty = out/'broken.v'
    faulty.write_text(broken_scan(routed_text, fault_instance))
    misordered = out/'wrong-order.v'
    misordered.write_text(wrong_order_scan(routed_text))
    bench = out/'bench.v'
    shifts = len(SCAN_INPUT)
    cycles = shifts+1
    bench.write_text(f"""module bench(input clk, output [3:0] q, output reg serial,
                     output reg [3:0] sample, output [3:0] rtl_q);
  reg [3:0] cycle = 0;
  always @(negedge clk) cycle <= cycle + 1'b1;
  localparam [{shifts-1}:0] stimulus = {shifts}'b{SCAN_INPUT};
  wire scan_en = cycle < {shifts};
  wire scan_in = scan_en ? stimulus[{shifts-1} - cycle] : 1'b0;
  wire scan_out;
  scan_counter dut(.clk(clk), .q(q), .scan_in(scan_in), .scan_en(scan_en), .scan_out(scan_out));
  counter4 reference(.clk(clk), .q(rtl_q));
  always @(posedge clk) begin
    serial <= scan_out;
    sample <= cycle;
  end
endmodule
""")
    runner = Runner(out, [model, bench, rtl], jobs)

    def simulate(name, netlist):
        # Seed the resetless RTL so it reaches the scan-loaded state after
        # the shift clocks. The DUT must establish its state through scan.
        seed = (int(PATTERN, 2) - shifts) % 16
        test = out/(name+'.ys')
        test.write_text(f'''read_verilog "{model}" "{netlist}"
rename counter4 scan_counter
read_verilog "{rtl}"
select -assert-count 1 counter4/w:q
select counter4/q
setattr -set init 4'b{seed:04b}
select *
read_verilog "{bench}"
hierarchy -check -top bench
prep -top bench -flatten
sim -q -clock clk -n {cycles} -vcd {name}.vcd
''')
        runner.stage(name, [executable('yosys'), '-s', test], [netlist, test], [name+'.vcd'])
        samples = rising_samples(out/(name+'.vcd'), 'clk', ('sample', 'serial', 'q', 'rtl_q'))
        assert [int(s[0], 2) for s in samples] == list(range(cycles)), 'Incomplete scan simulation'
        return samples

    width = len(PATTERN)
    good = simulate('scan', routed)
    observed = scan_shift(good)
    expected = expected_scan_shift()
    assert observed == expected, f'Scan shift differed: {observed}, expected {expected}'
    assert good[-2][3] == PATTERN, 'Wrong initial RTL state for functional capture'
    assert good[-1][2] == good[-1][3] and good[-1][2] != PATTERN, 'Functional capture differs from RTL'
    broken = scan_shift(simulate('broken', faulty))['readback']
    assert len(broken) == width and set(broken) <= {'0', '1'} and broken != PATTERN, (
        'Broken scan chain escaped or produced incomplete data')
    wrong = scan_shift(simulate('wrong-order', misordered))
    assert wrong['readback'] == PATTERN, 'Wrong-order control changed serial readback'
    assert all(len(q) == width and set(q) <= {'0', '1'} for q in wrong['parallel_states']), (
        'Wrong-order control produced incomplete data')
    assert wrong != expected, 'Wrong register order escaped the scan shift check'
    return dict(shifted=PATTERN, **observed, functional_q=good[-1][2], rtl_q=good[-1][3],
                broken_readback=broken, broken_instance=fault_instance, wrong_order=wrong)


def demonstrate_scan(out):
    out = out.resolve()
    if ROOT/'build' not in out.parents or (out.exists() and any(out.iterdir())):
        raise ValueError('Use an empty output directory under build/')
    jobs = job_budget()
    rtl = EXAMPLE/f'{TOP}.v'
    original_sdc = EXAMPLE/f'{TOP}.sdc'
    shipped = out/'shipped'
    run(TOP, [rtl], original_sdc, shipped, PDK, jobs)
    scan, fault_instance = stitch((shipped/'synth.v').read_text())
    sdc = out/'scan.sdc'
    sdc.write_text(original_sdc.read_text() +
                   'set_case_analysis 0 [get_ports {scan_en scan_in}]\n'
                   'set_load 0.0 [get_ports scan_out]\n')
    candidate = out/'scan'
    route_scan(candidate, PDK, sdc, scan, jobs)
    shipped_results = flow_results(shipped, PDK)
    scan_results = flow_results(candidate, PDK)
    assert scan_results['cells'][SCAN_CELL] == len(PATTERN) and BASE_CELL not in scan_results['cells']
    assert set(PORTS) <= set(scan_results['routed_ports'])
    simulation = scan_simulation(out/'simulation', candidate/'routed.v', PDK, rtl,
                                 fault_instance, jobs)
    write_json(out/'result.json', dict(shipped=shipped_results, scan=scan_results,
                                      simulation=simulation))
    print('Routed scan counter detected the broken-chain and wrong-order controls', flush=True)
