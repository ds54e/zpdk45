# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build the converter die from the simulation's routed controller and check its GDS."""
from collections import Counter
from importlib.metadata import version
import json
import sys

from checks.common import ROOT, write_json
from checks.mixed import converter
from checks.mixed.layout_controls import (WRONG_SUPPLY_PAD_COUNTS, damage_layout, exchanged_pad_routes,
                                          fault_evidence, replaced_ground_pad, supply_pad_count_evidence)
from checks.mixed.layout_report import require_published_layout
from checks.mixed.pad_resistance import pad_resistances
from checks.mixed.wire_loads import driven_nets, route_estimates, wire_paths
from checks.top.check import measured
from checks.top.pin_tests import check_pad_ports
from examples.analog.layout import build as analog
from examples.analog.sim.netlist import render
from examples.mixed.converter.layout import SLOTS, description
from examples.mixed.converter.supply_budget import (
    RAILS, measurement_hashes, measurement_netlists, read_record, verify_current_record,
)
from generators.io.frame import Frame
from generators.io.views import LIBRARY
from generators.klayout.generate import load_tech
from generators.top.description import ROTATIONS
from tools.zpdk45_drc import report_complete, report_counts


def check_slots(design, record, pitch):
    """Identify each named pad by its physical box, rotation and master."""
    width, height = record['die_dbu']
    placements = {p['instance']: p for p in record['placements']}
    checked = []
    for side, slots in SLOTS.items():
        for slot, pin in enumerate(slots):
            if pin is None:
                continue
            offset = (slot+1)*pitch
            lower_left = {'west': (0, offset), 'north': (offset, height-pitch),
                          'south': (width-offset-pitch, 0), 'east': (width-pitch, height-offset-pitch)}
            x, y = lower_left[side]
            pad = design['pins'][pin]
            actual = placements[pad['instance']]
            rotation = ROTATIONS[('north', 'west', 'south', 'east').index(side)]
            assert (actual['cell'], actual['orientation'], actual['bounds']) == (
                pad['cell'], rotation, [x, y, x+pitch, y+pitch]), f'{pin} is outside {side} slot {slot}'
            checked.append(pin)
    return checked


def lvs_result(work, label, args, report, cell, expected=0, *, verdict=None):
    import klayout.db as db

    log = work/(label+'.log')
    code, usage = measured([sys.executable, *args], log)
    if verdict is None:
        verdict = 'mismatch' if expected else 'match'
    assert code == expected and f'LVS: {verdict} (connectivity and drawn device parameters)' in (
        log.read_text().splitlines()), f'{label}: expected LVS {verdict}, exit {code}, see {log.name}'
    result = db.LayoutVsSchematic()
    result.read(str(report))
    physical, reference = result.netlist().top_circuit(), result.reference.top_circuit()
    assert physical.name == reference.name == cell
    devices = Counter(d.device_class().name for d in physical.each_device())
    assert devices and devices == Counter(d.device_class().name for d in reference.each_device())
    usage.update(verdict=verdict, devices=dict(devices))
    return result, usage, devices


def require_layout(result, pins):
    resources = result['resources']
    for step in ('drc', 'assembly_and_reference_lvs', 'generated_lvs'):
        assert step in resources, f'Missing layout measurement for {step}'
        entry = resources[step]
        assert entry.get('wall_seconds', 0) > 0 and entry.get('peak_rss_kib', 0) > 0, step
        if step != 'drc':
            assert entry.get('verdict') == 'match' and entry.get('devices') == result['devices'], step
    assert result['devices'] and sum(result['devices'].values()) == result['layout_devices'] > 0
    assert result.get('drc_violations') == 0, 'Missing or failing DRC count'
    drc = resources['drc']
    assert 'violations_by_rule' in drc and sum(drc['violations_by_rule'].values()) == result['drc_violations']
    assert 'density_by_rule' in drc and sum(drc['density_by_rule'].values()) == result.get('density_warnings', 0) > 0, (
        'Expected measured density warnings')
    assert sorted(result['checked_pins']) == sorted(pins) and result['pad_slots'] == len(pins), (
        'Incomplete pad slot check')
    assert sorted(pad['port'].lower() for pad in result.get('pad_plan', ())) == sorted(pins), (
        'Incomplete placement pad list')
    assert result['analog'].keys() == {'vin', 'vramp'}, 'Missing analog load'
    outputs = result.get('output_wires', {})
    assert outputs.keys() == set(driven_nets(converter.connections()).values()), 'Missing output wire loads'
    assert all(wire['wire_ff'] > 0 for wire in outputs.values()), 'Invalid output wire load'
    expected_rails = {block+'.'+rail for block in ('comparator', 'controller') for rail in RAILS}
    assert result['supplies'].keys() == expected_rails, 'Missing supply estimate'
    observations = {'open-vdd': 'vdd_terminal_counts',
                    'rotated-controller': 'physical_and_reference_terminals',
                    'exchanged-inputs': 'reference_to_physical',
                    'exchanged-pad-routes': 'crossed_ports',
                    'wrong-supply-pad': 'pad_counts'}
    controls = result['controls']
    assert controls.keys() == observations.keys() and result['layout_controls'] == len(controls), (
        'Incomplete layout controls')
    for fault, key in observations.items():
        assert controls[fault].get(key), f'Missing {fault} observation'
    for fault in ('exchanged-inputs', 'exchanged-pad-routes'):
        assert controls[fault].get('generated_lvs', {}).get('verdict') == 'match', fault
    count_control = controls['wrong-supply-pad']
    assert count_control['pad_counts'] == WRONG_SUPPLY_PAD_COUNTS and count_control.get('verdict') == 'match', (
        'Supply pad control must fail the count with matching LVS')


def add_layout(work, pdk, simulation):
    import klayout.db as db

    design = converter.connections()
    spec = description(design)
    source = work/'die.json'
    write_json(source, spec)
    comparator = analog.load('comparator')
    analog.write_gds(analog.build(comparator), work/'comparator.gds')
    (work/'comparator.cdl').write_text(render(comparator))

    reference = work/'schematic.cdl'
    components = [converter.CONNECTIONS.with_name('schematic.cdl'), work/'comparator.cdl',
                  work/'flow/routed.cdl', pdk/'libs.ref'/LIBRARY/'cdl'/f'{LIBRARY}.cdl']
    reference.write_text('\n'.join(path.read_text() for path in components))
    assembler = ROOT/'tools/zpdk45_top.py'
    chip = work/'die'
    cell = spec['name']
    _, assembly_usage, devices = lvs_result(work, 'reference',
        [assembler, source, '--out', chip, '--reference', reference], chip/'top.lvsdb', cell)
    record = json.loads((chip/'placement.json').read_text())
    layout = db.Layout()
    gds = chip/'top.gds'
    layout.read(str(gds))
    top = layout.top_cell()
    assert top.name == cell and top.bbox() == db.Box(0, 0, *spec['die_dbu'])
    frame = Frame()
    slots = check_slots(design, record, frame.pitch)
    check_pad_ports(top, chip/'top.cdl', record, spec)
    # The record supplies the instance names. Confirm its inventory, positions
    # and rotations against the actual hierarchy written to the GDS.
    placed = Counter((p['cell'], p['orientation'], *p['bounds']) for p in record['placements'])
    actual = Counter()
    for instance in top.each_inst():
        box = instance.bbox()
        assert not instance.trans.is_mirror(), f'Unexpected mirror on {instance.cell.name}'
        actual[instance.cell.name, f'R{instance.trans.angle*90}',
               box.left, box.bottom, box.right, box.top] += 1
    assert actual == placed, 'GDS instances disagree with the placement record'

    usage = {'assembly_and_reference_lvs': assembly_usage}
    report = work/'die.lyrdb'
    code, usage['drc'] = measured([sys.executable, ROOT/'tools/zpdk45_drc.py', '--layout', gds,
                                   '--report', report], work/'drc.log')
    tech = load_tech()
    report_complete(report, pdk/'libs.tech/klayout/drc/zpdk45.drc', tech)
    markers, warnings = report_counts(report, tech)
    errors = {rule: n for rule, n in markers.items() if rule not in warnings or 'DENSITY' not in rule}
    density = {rule: n for rule, n in markers.items() if rule not in errors}
    usage['drc'].update(violations_by_rule=errors, density_by_rule=density)
    assert code == 0 and not errors, f'Whole-die DRC exit {code}, violations {errors}'

    def compare(label, physical, netlist, expected=0):
        db_path = work/(label+'.lvsdb')
        return lvs_result(work, label, [ROOT/'tools/zpdk45_lvs.py', '--layout', physical,
                          '--mixed-netlist', netlist, '--cell', cell, '--report', db_path],
                          db_path, cell, expected)

    _, usage['generated_lvs'], _ = compare('generated', gds, chip/'top.cdl')
    currents = read_record()
    inputs = measurement_hashes(measurement_netlists(work, pdk))
    verify_current_record(currents, inputs, simulation['tool_versions']['ngspice'])
    pads = pad_resistances(spec, record, frame.inputs)
    rc = (pdk/'libs.tech/openroad/rc.tcl').read_text()
    estimates = route_estimates(*wire_paths(spec, record, frame.inputs, rc, design), pads, currents)
    evidence = {}
    for fault in ('open-vdd', 'rotated-controller'):
        path = work/(fault+'.gds')
        damage_layout(gds, path, fault, spec, record)
        mismatch, _, _ = compare(fault, path, reference, 1)
        evidence[fault] = fault_evidence(fault, mismatch)

    nets = design['blocks']['comparator']['nets']
    nets['VIN'], nets['VRAMP'] = nets['VRAMP'], nets['VIN']
    for fault, changed in [('exchanged-inputs', description(design)),
                           ('exchanged-pad-routes', exchanged_pad_routes(spec))]:
        source = work/(fault+'.json')
        write_json(source, changed)
        faulty = work/fault
        mismatch, _, _ = lvs_result(work, fault+'-reference',
            [assembler, source, '--out', faulty, '--reference', reference], faulty/'top.lvsdb', cell, 1)
        evidence[fault] = fault_evidence(fault, mismatch)
        _, evidence[fault]['generated_lvs'], _ = compare(fault+'-generated', faulty/'top.gds', faulty/'top.cdl')
        faulty_record = json.loads((faulty/'placement.json').read_text())
        assert faulty_record['placements'] == record['placements']
        faulty_layout = db.Layout()
        faulty_layout.read(str(faulty/'top.gds'))
        check_pad_ports(faulty_layout.top_cell(), faulty/'top.cdl', faulty_record, spec)

    fault = 'wrong-supply-pad'
    changed = replaced_ground_pad(spec)
    source = work/(fault+'.json')
    write_json(source, changed)
    faulty = work/fault
    _, count_usage, _ = lvs_result(work, fault,
        [assembler, source, '--out', faulty, '--reference', reference], faulty/'top.lvsdb',
        cell, 1, verdict='match')
    faulty_record = json.loads((faulty/'placement.json').read_text())
    faulty_layout = db.Layout()
    faulty_layout.read(str(faulty/'top.gds'))
    check_pad_ports(faulty_layout.top_cell(), faulty/'top.cdl', faulty_record, changed)
    count_usage['pad_counts'] = supply_pad_count_evidence(record, faulty_record, (work/(fault+'.log')).read_text())
    evidence[fault] = count_usage

    counts = dict(die_width_um=top.bbox().width()*layout.dbu, die_height_um=top.bbox().height()*layout.dbu,
                  die_instances=sum(actual.values()), layout_devices=sum(devices.values()),
                  pad_slots=len(slots), drc_violations=sum(errors.values()),
                  density_warnings=sum(density.values()),
                  layout_controls=len(evidence))
    simulation['counts'].update(counts)
    simulation['tool_versions']['klayout'] = version('klayout')
    simulation['measurements']['layout'] = dict(**counts, devices=devices, resources=usage,
                                               checked_pins=slots, pad_plan=record['pads'],
                                               controls=evidence, **estimates)
    require_layout(simulation['measurements']['layout'], design['pins'])
    write_json(work/'measurements.json', simulation['measurements'])
    require_published_layout(simulation['measurements']['layout'],
                             converter.CONNECTIONS.with_name('README.md').read_text(),
                             (ROOT/'docs/limits.md').read_text())
    return simulation
