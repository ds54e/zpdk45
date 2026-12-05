"""Check an explicitly instantiated buffer and SRAM with a propagated clock."""
from dataclasses import asdict
import math
import re

from checks.common import ROOT, command, write_json
from checks.digital.tools.check import clean
from checks.liberty.sram_clock_load import EDGES, MASTER, read_clock_pins
from checks.liberty.sta import ABSOLUTE_NS, RELATIVE, program
from generators.digital.flow.scripts import read_liberty
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.parse import parse
from generators.digital.library import LIBERTY_PATH, read

PERIOD_PS = 1200
HIGH_PS = PERIOD_PS // 2


def close(actual, expected):
    return math.isclose(actual, expected, rel_tol=RELATIVE, abs_tol=1000 * ABSOLUTE_NS)


def violations(corner, master, load, rating_ff, slews, slew_limits_ps):
    """Report each out-of-envelope pin edge, even after finite STA timing."""
    errors = []
    lower, upper = slew_limits_ps
    for edge in EDGES:
        if not math.isfinite(load[edge]) or load[edge] > rating_ff:
            errors.append(f'{corner} driver/Y ({master}) {edge} capacitance '
                          f'{load[edge]:.6g} fF exceeds {rating_ff:g} fF')
        for view, slew in zip(('min', 'max'), slews[edge], strict=True):
            if not math.isfinite(slew) or not lower <= slew <= upper:
                limit = lower if slew < lower else upper
                errors.append(f'{corner} mem/CLK {edge} {view} slew '
                              f'{slew:.6g} ps violates {limit:g} ps limit')
    return errors


def observe(work, corner, master, libraries, sram_libraries, pin, wire_ff, source_ps, *,
            standard=(), forced_rise_ps=None):
    work.mkdir(parents=True, exist_ok=True)
    (work/'clock.v').write_text(f'''module clock_fixture(input clk, input cs, input we,
                     input [1:0] addr, input [1:0] din, output [1:0] dout);
wire clk_net;
{master} driver (.A(clk), .Y(clk_net));
{MASTER} mem (.CLK(clk_net), .CS(cs), .WE(we), .A(addr), .DIN(din), .DOUT(dout));
endmodule
''')
    script = (read_liberty(standard) if standard else '') + read_liberty(libraries) + read_liberty(sram_libraries)
    script += f'''read_verilog clock.v
link_design clock_fixture
create_clock -name sram_clock -period {PERIOD_PS/1000:g} -waveform {{0 {HIGH_PS/1000:g}}} [get_ports clk]
set_input_transition {source_ps/1000:g} [get_ports clk]
set_propagated_clock [get_clocks sram_clock]
set_load {wire_ff/1000:.16g} [get_nets clk_net]
'''
    if forced_rise_ps is not None:
        script += f'set_assigned_transition -rise {forced_rise_ps/1000:g} [get_pins mem/CLK]\n'
    script += '''report_slews -digits 9 mem/CLK
report_dcalc -from driver/A -to driver/Y -digits 9 -max
report_net -digits 9 clk_net
report_check_types -max_capacitance -net clk_net -max_count 10 -digits 9
report_check_types -min_period -min_pulse_width -max_count 10 -verbose -digits 9
exit
'''
    (work/'clock.tcl').write_text(script)
    result = command([program(), '-exit', 'clock.tcl'], work/'sta.log', cwd=work, timeout=60)
    if not clean(result, allow_readline=True):
        raise ValueError(f'{corner}/{master}: OpenSTA diagnostics in the clock fixture')
    report = result.stdout
    if (f'driver/Y output ({master})' not in report or f'mem/CLK input ({MASTER})' not in report
            or ' Number of drivers: 1\n Number of loads: 1\n' not in report):
        raise ValueError(f'{corner}/{master}: clock fixture connectivity differs')
    load = dict(rise=pin.rise_ff + wire_ff, fall=pin.fall_ff + wire_ff)
    delays = {}
    for edge, symbol in zip(EDGES, ('^', 'v'), strict=True):
        arc = f'A {symbol} -> Y {symbol}\n'
        _, separator, body = report.partition(arc)
        if not separator:
            raise ValueError(f'{corner}/{master}: non-inverting {edge} timing arc missing')
        body = body.split('.............................................', 1)[0]
        observed_cap, = set(re.findall(r'total_output_net_capacitance = (\S+)', body))
        delay, = re.findall(r'^Delay = (\S+)$', body, re.M)
        if not (close(float(observed_cap)*1000, load[edge]) and math.isfinite(float(delay))):
            raise ValueError(f'{corner}/{master} {edge}: wrong STA capacitance or invalid delay')
        delays[edge] = float(delay)*1000
    (rise_min, rise_max, fall_min, fall_max), = re.findall(
        r'^mem/CLK \^ (\S+):(\S+) v (\S+):(\S+)$', report, re.M)
    slews = {edge: [float(v)*1000 for v in bounds]
             for edge, bounds in zip(EDGES, ((rise_min, rise_max), (fall_min, fall_max)), strict=True)}
    observed_load, = re.findall(r'^ Wire capacitance: (\S+)$', report, re.M)
    total, = re.findall(r'^ Total capacitance: (\S+)$', report, re.M)
    lo, hi = map(float, total.split('-')) if '-' in total else (float(total),)*2
    if not (close(float(observed_load)*1000, wire_ff)
            and close(lo*1000, min(load.values())) and close(hi*1000, max(load.values()))):
        raise ValueError(f'{corner}/{master}: clock wire and SRAM load were not counted once each')
    library = parse(libraries[-1].read_text())
    cell, = (group for group in library.children('cell') if group.args == (master,))
    output, = (group for group in cell.children('pin') if group.args == ('Y',))
    rating_ff = float(output.attrs['max_capacitance'])*1000
    (report_rating, report_load, _, status), = re.findall(
        r'^driver/Y\s+(\S+)\s+(\S+)\s+(\S+)\s+\((MET|VIOLATED)\)$', report, re.M)
    if not (close(float(report_rating)*1000, rating_ff)
            and close(float(report_load)*1000, max(load.values()))
            and (status == 'VIOLATED') == (max(load.values()) > rating_ff)):
        raise ValueError(f'{corner}/{master}: native output-capacitance report differs')
    actual = {}
    for required, edge, measured in re.findall(
            r'(\S+)\s+required pulse width \((high|low)\)\s+(\S+)\s+actual pulse width', report):
        if edge in actual or not close(float(required)*1000, getattr(pin, edge+'_ps')):
            raise ValueError(f'{corner}/mem/CLK: unexpected {edge} pulse limit')
        actual[edge] = float(measured)*1000
    (period, minimum_period), = re.findall(r'(\S+)\s+period\s+-(\S+)\s+min period', report)
    if actual.keys() != {'high', 'low'} or not close(float(minimum_period)*1000, pin.period_ps):
        raise ValueError(f'{corner}/mem/CLK: missing pulse or period measurements')
    actual['period'] = float(period)*1000
    margins = {key: value - getattr(pin, key+'_ps') for key, value in actual.items()}
    errors = violations(corner, master, load, rating_ff, slews, pin.slew_limits_ps)
    errors += [f'{corner} mem/CLK {key} {actual[key]:g} ps violates {getattr(pin, key+"_ps"):g} ps limit'
               for key, margin in margins.items() if not math.isfinite(margin) or margin < 0]
    return dict(corner=corner, master=master, edge_load_ff=load, rating_ff=rating_ff,
                delay_ps=delays, receiver_slew_ps=slews,
                receiver_limits=asdict(pin), clock_ps=actual, clock_margin_ps=margins,
                violations=errors)


def baseline(work, wire_ff):
    if not math.isfinite(wire_ff) or wire_ff < 0:
        raise ValueError('Wire capacitance must be finite and nonnegative')
    (work/'result.json').unlink(missing_ok=True)
    kit = ROOT/'build/pdk'
    std = read(kit/LIBERTY_PATH)
    macro = kit/'libs.ref/zpdk45_sram/liberty'
    pins = read_clock_pins(macro)
    rows = []
    for corner, (_, _, tag) in CORNERS.items():
        pair = tuple(macro/f'zpdk45_sram__{tag}__{view}.lib' for view in ('min', 'max'))
        row = observe(work/corner, corner, 'CLKBUF_X2', std.timing(corner), pair, pins[corner], wire_ff, 20)
        if len([error for error in row['violations'] if 'driver/Y' in error]) != 2:
            raise ValueError(f'{corner}/CLKBUF_X2: shipped-driver capacitance negative control escaped')
        rows.append(row)
    write_json(work/'result.json', dict(wire_ff=wire_ff, observations=rows))
    print('OpenSTA detected the shipped-driver capacitance violation at TT, SS and FF', flush=True)
