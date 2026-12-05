# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Score native OpenSTA power against the routed pin and VCD inventories."""

from decimal import Decimal

from checks.digital.routed_power.activity import PERIOD_PS
from checks.digital.routed_power.inputs import TOP
from checks.digital.routed_spef.check import _annotation
from checks.digital.sram_ctrl import power, score, sta
from checks.digital.sram_ctrl.sta import group, number, require
from generators.digital.flow.scripts import quote
from generators.digital.liberty.config import CORNERS

# The counter's sole input is the clock. In OpenSTA 3.1.0, attaching the
# reference clock to that port leaves the feedback data activity at zero even
# with all pins VCD-annotated. Keep the SDC loads, clock period and input slew
# while letting the VCD supply activity on the routed clock tree as well.
VIRTUAL_CLOCK = '''
set clocks [all_clocks]
set clk [lindex $clocks 0]
if {[llength $clocks] != 1 || [get_full_name $clk] ne "clk" || [$clk is_virtual]} {
    error "Expected one source clock named clk"
}
set period [sta::time_sta_ui [$clk period]]
set waveform {}
foreach edge [$clk waveform] {lappend waveform [sta::time_sta_ui $edge]}
foreach edge {rise fall} {
    foreach bound {min max} {
        set slew [sta::time_sta_ui [$clk slew $edge $bound]]
        set_input_transition -$edge -$bound $slew [get_ports clk]
    }
}
delete_clock $clk
create_clock -name clk -period $period -waveform $waveform
puts "$period $waveform"
'''.strip()


def case_for(key, wires, source, trace, library, sdc, verilog, provenance):
    require(source is not None and source.raw, 'spef', 'Missing routed SPEF file')
    require(trace is not None and trace.raw, 'activity', 'Missing or empty VCD activity file')
    commands = [sta._TCL, f'read_liberty {quote(library.staged)}', f'read_verilog {quote(verilog.staged)}',
                f'if {{![link_design {quote(TOP)}]}} {{error {{Cannot link routed design}}}}',
                f'read_sdc {quote(sdc.staged)}',
                f'read_spef -coupling_reduction_factor 1.0 {quote(source.staged)}',
                *group('clock', VIRTUAL_CLOCK), *group('units', 'report_units')]
    commands += sta.network_commands(wires.pins)
    commands += group('activity', f'read_vcd -scope {quote(TOP)} {quote(trace.staged)}',
                      'report_activity_annotation -report_unannotated -report_annotated')
    commands += group('power', f'report_power -digits {power.POWER_DIGITS}')
    commands += group('instance-power',
                      f'report_power -digits {power.POWER_DIGITS} -instances [sta::network_leaf_instances]')
    for index, net in enumerate(wires.pins):
        commands += group(f'load/{index}', f'report_net -digits {sta.DIGITS} {quote(net)}')
    files = (source, wires.receipt, trace, library, sdc, verilog, *provenance)
    return score.Case(key, files, sta.wrap(commands), wires.pins, {}, source, {},
                      vcd=trace, power_views=(library,))


def annotation(blocks, wires):
    missing, partial = _annotation(blocks['annotation'].strip('\n'))
    require('clk' not in missing and 'clk' not in partial, 'annotation',
            'Unannotated clock net clk in routed SPEF')
    require(not missing and not partial, 'annotation',
            f'Unannotated SPEF drivers {missing}, partially annotated drivers {partial}')
    for index, (net, pins) in enumerate(wires.pins.items()):
        rows = [tuple(row.split('\t')) for row in blocks[f'net/{index}'].splitlines()]
        expected = [(pin, '1', '0') if pin == wires.drivers[net] else (pin, '0', '1') for pin in pins]
        require(sorted(rows) == expected, 'annotation', f'OpenSTA linked terminals differ on {net}')
    positive, negative = power.annotated(blocks['activity'])
    expected = {pin for pins in wires.pins.values() for pin in pins}
    require(positive.keys() == expected and not negative, 'activity',
            f'OpenSTA VCD annotation differs. Missing pins: {sorted(expected - positive.keys())}. '
            f'Unexpected pins: {sorted(positive.keys() - expected)}.')
    return dict(annotated_nets=len(wires.pins), unannotated_nets=len(missing),
                partially_annotated_nets=len(partial), annotated_pins=len(positive),
                unannotated_pins=len(negative), pins_by_net=wires.pins)


def switching_power(wires, loads, instances, voltage, window, traces):
    # The two native load limits enclose the power engine's capacitance for
    # a single view (its rise/fall pin capacitances can differ).
    expected = {}
    for net, driver in wires.drivers.items():
        if '/' not in driver:
            continue  # Power consumed by the external clock driver is outside the block.
        low, high = loads[net]['total_pf']
        rate = (len(traces[net].changes) - 1) * voltage ** 2 / (2 * sta.PF * window.seconds)
        lower, upper = rate * low, rate * high
        estimate = power.Printed((upper + lower) / 2, (upper - lower) / 2)
        expected.setdefault(driver.rsplit('/', 1)[0], []).append(estimate)
    estimates = {name: power.summed(entries) for name, entries in expected.items()}
    require(estimates.keys() <= instances.keys(), 'power', 'Missing power for a routed driver instance')
    for name, row in instances.items():
        estimate = estimates.get(name, power.Printed(Decimal(0), Decimal(0)))
        power.reconcile(row['switching'], estimate, f'{name} VCD switching', band=power.SWITCHING_BAND)
    return {name: [value.value - value.half_digit, value.value + value.half_digit]
            for name, value in estimates.items()}


def quantities(values):
    return {unit: {name: value.scaleb(scale) for name, value in values.items()}
            for unit, scale in (('w', 0), ('nw', 9), ('uw', 6))}


def measure(case, wires, tool, sta_command, work, out, window, traces):
    label = '-'.join(case.key)
    receipt = score.run_native(case, tool, sta_command, work, label, out)
    score.inventory([receipt], {case.key: case}, tool)
    score.verified_file(receipt, 'script', out)
    log = score.verified_file(receipt, 'log', out).decode()
    blocks = sta.reports(log, receipt['native_exit'])
    require(blocks.get('binding', '').strip() == case.replay_identity(tool), 'provenance',
            f'Native log binding differs for {label}')
    sta.units(blocks['units'])
    period, rise, fall = map(number, blocks['clock'].split())
    require([period, rise, fall] == [Decimal(PERIOD_PS).scaleb(-3), Decimal(0),
                                     Decimal(PERIOD_PS).scaleb(-3) / 2],
            'activity', 'SDC clock and VCD stimulus differ')
    coverage = annotation(blocks, wires)
    design = power.power_table(blocks['power'])
    instances = power.power_table(blocks['instance-power'], instances=True)
    power.power_sums(design, instances, {'all': list(instances)})
    loads = {net: sta.capacitive_load(blocks[f'load/{index}'], net) for index, net in enumerate(wires.pins)}
    voltage = number(CORNERS[case.key[0]][0])
    expected = switching_power(wires, loads, instances, voltage, window, traces)
    values = {name: row.value for name, row in design['Total'].items()}
    require(all(value > 0 for value in values.values()), 'power', 'Missing positive internal, switching or leakage power')
    return dict(run=receipt, coverage=coverage, power=quantities(values), voltage_v=voltage,
                vcd_switching_bounds_w=expected, native_capacitance_pf=loads,
                native_power_groups_w={name: {component: entry.value for component, entry in row.items()}
                                       for name, row in design.items()})
