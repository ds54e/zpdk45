#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Assemble the example blocks and exercise whole-chip DRC and mixed LVS."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from collections import Counter, defaultdict
from copy import deepcopy
from importlib.metadata import version
import json
import os
import subprocess
import tempfile
import time
import unittest

from checks.common import ROOT, command, main
from checks.top.controls import (check_core_results, check_core_supplies, check_lvs_fault, exchanged_ota_routes,
                                 invalid_descriptions, layout_fault, move_label)
from checks.top.core_supply import DESCRIPTION as CORE_SUPPLY, exchanged_core_pads
from checks.top.pad_pair import DESCRIPTION as PAD_PAIR
from checks.top.pin_tests import check_pad_ports, check_pins
from examples.analog.layout import build as analog
from examples.analog.sim.netlist import render
from generators.digital.flow.physical import inventory
from generators.digital.flow.kit_select import uses_euler
from generators.io.frame import Frame
from generators.io.views import LIBRARY
from generators.klayout.generate import load_tech
from generators.klayout.release import kit_version
from generators.top.description import ROTATIONS
from tools.zpdk45_drc import report_complete, report_counts


def measured(argv, log):
    """Linux wait4 gives this command's peak RSS including its waited children."""
    start = time.monotonic()
    with log.open('w') as output, subprocess.Popen(
        list(map(str, argv)), stdout=output, stderr=subprocess.STDOUT,
        env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}
    ) as process:
        _, status, usage = os.wait4(process.pid, 0)
        process.returncode = os.waitstatus_to_exitcode(status)
    return process.returncode, dict(wall_seconds=round(time.monotonic()-start, 3),
                                    peak_rss_kib=usage.ru_maxrss)


def check_supply_routes(record):
    inputs = Frame().inputs
    for supply in ('VDD', 'VSS'):
        shapes = record['routes'][supply]
        metal1 = [box for layer, box in shapes if layer == 'metal1']
        assert metal1, f'{supply}: missing metal1 supply wire'
        _, bottom, _, top = max(metal1, key=lambda box: box[2]-box[0])
        assert top - bottom == 2 * inputs.value('width', 'metal1'), (
            f'{supply}: metal1 supply wire must be twice the minimum width')

        via_layers = {layer for layer, _ in shapes if layer.startswith('via')}
        assert via_layers == {'via1', 'via2', 'via3', 'via4'}, (
            f'{supply}: missing or unexpected via levels')
        rows = defaultdict(set)
        for layer, (left, bottom, right, top) in shapes:
            if layer in via_layers:
                size = inputs.value('cut_size', layer)
                width, height = right - left, top - bottom
                assert (width, height) == (size, size), (
                    f'{supply}: {layer} cut size must be {size} by {size} DBU, '
                    f'got {width} by {height} DBU')
                rows[layer, bottom].add((left, right))
        for (layer, bottom), cuts in rows.items():
            spacing = inputs.value('space', layer)
            # Shared route branches can record the same cut more than once.
            # Each distinct cut in a two-cut row has exactly one neighbor.
            assert all(sum(x1-right == spacing or left-x2 == spacing for x1, x2 in cuts) == 1
                       for left, right in cuts), (
                f'{supply}: {layer} at y={bottom} must have two cuts per via')


def read_layout(path):
    import klayout.db as db
    layout = db.Layout()
    layout.read(str(path))
    return layout


def run(out):
    import klayout.db as db
    expect = unittest.TestCase().assertRaisesRegex
    work = Path(tempfile.mkdtemp(dir=out, prefix='run-'))
    tools = ROOT/'tools'
    example = ROOT/'examples/digital/counter4'
    command([sys.executable, tools/'zpdk45_flow.py', '--top', 'counter4', '--verilog',
             example/'counter4.v', '--sdc', example/'counter4.sdc', '--out', work/'counter'],
            work/'counter.log')
    design = analog.load('ota5t')
    analog.write_gds(analog.build(design), work/'ota.gds')
    (work/'ota.cdl').write_text(render(design))
    check_pins(work, ROOT/'build/pdk')
    description = work/'fixture.json'
    fixture = json.loads(Path(__file__).with_name('fixture.json').read_text())
    shifted = deepcopy(fixture)
    shifted['blocks'][0]['gds'] = 'shifted-counter.gds'
    move_label(work/fixture['blocks'][0]['gds'], work/'shifted-counter.gds', 'q[0]', shift=5)
    if uses_euler(kit_version(ROOT/'build/pdk/tech')):
        # Use the routed OpenDB pin boxes recorded before the GDS is written.
        _, _, ports, counts = inventory(work/'counter/inventory.tsv')
        scale = counts['UNITS'] * Frame().inputs.dbu_nm / 1000
        for wiring in (fixture, shifted):
            block = wiring['blocks'][0]
            transform = db.Trans(ROTATIONS.index(block['orientation']), False, *block['origin'])
            paths = {net['name']: net['paths'][0]['points'] for net in wiring['nets']}
            for net, pin, endpoint, bend in (('drive', 'q[0]', 0, 1), ('clock', 'clk', -1, -2)):
                (x0, y0, x1, y1), = (box for name, layer, box in ports if name == pin and layer == 'metal2')
                point = transform * db.Point(round((x0+x1)/(2*scale)), round((y0+y1)/(2*scale)))
                paths[net][endpoint], paths[net][bend][0] = [point.x, point.y], point.x
    description.write_text(json.dumps(fixture))

    def assemble(destination, source=description, extra=()):
        command([sys.executable, tools/'zpdk45_top.py', source, '--out', work/destination, *extra],
                work/(destination+'.log'))
        return work/destination

    def assemble_fixture(label, wiring, schematic):
        source, reference = work/(label+'.json'), work/(label+'-reference.cdl')
        source.write_text(json.dumps(wiring))
        reference.write_text('\n'.join(path.read_text() for path in (schematic, *sources[2:])))
        return assemble(label, source, extra=('--reference', reference)), reference

    def attempt(label, wiring, destination, *extra):
        source = work/(label+'.json')
        source.write_text(json.dumps(wiring))
        return subprocess.run([sys.executable, tools/'zpdk45_top.py', source, '--out', destination, *extra],
                              capture_output=True, text=True)

    # Use the designer's top and the original component CDLs, independent of assembly.
    reference = work/'reference.cdl'
    sources = [Path(__file__).with_name('reference.cdl'), work/'counter/routed.cdl',
               work/'ota.cdl', ROOT/'build/pdk/libs.ref'/LIBRARY/'cdl'/f'{LIBRARY}.cdl']
    reference.write_text('\n'.join(path.read_text() for path in sources))
    chip = assemble('chip', extra=('--reference', reference))
    assert (chip/'top.lvsdb').is_file() and 'LVS: match (connectivity and drawn device parameters)' in (
        work/'chip.log').read_text().splitlines()
    gds, cdl = chip/'top.gds', chip/'top.cdl'
    for seed in ('1', '4', '6'):
        destination = work/('seed-'+seed)
        command(['env', 'PYTHONHASHSEED='+seed, sys.executable, tools/'zpdk45_top.py',
                 description, '--out', destination], destination.with_suffix('.log'))
        assert (destination/'top.cdl').read_bytes() == cdl.read_bytes(), f'CDL differs at seed {seed}'
    record = json.loads((chip/'placement.json').read_text())
    check_supply_routes(record)
    short_cut_record = deepcopy(record)
    cut = next(box for layer, box in short_cut_record['routes']['VDD'] if layer == 'via2')
    cut[3] -= int(Frame().inputs.grid)
    with expect(AssertionError, '^VDD: via2 cut size '):
        check_supply_routes(short_cut_record)
    detected = ['supply-cut-size']

    layout = read_layout(gds)
    top = layout.top_cell()
    check_pad_ports(top, cdl, record, fixture)
    cells = Counter(i.cell.name for i in top.each_inst())
    assert record['open_pins'] == fixture['open_pins']
    assert cells.keys() == {'IO_VDD', 'IO_VSS', 'IO_ANA', 'IO_IN', 'IO_OUT', 'IO_BIDIR',
                            'IO_FILL_1', 'IO_FILL_5', 'IO_CORNER', 'counter4', 'OTA5T'}
    assert cells == Counter(p['cell'] for p in record['placements'])
    assert cells['IO_CORNER'] == 4 and cells['counter4'] == cells['OTA5T'] == 1
    width, height = record['die_dbu']
    assert top.bbox() == db.Box(0, 0, width, height)
    counts = dict(width_um=width*layout.dbu, height_um=height*layout.dbu,
                  instances=sum(cells.values()))
    measurements = {}
    tech = load_tech()

    def drc(label, layout, expected):
        report = work/(label+'.lyrdb')
        code, usage = measured([sys.executable, tools/'zpdk45_drc.py', '--layout', layout,
                                '--report', report], work/(label+'.log'))
        assert code == expected, f'Unexpected DRC exit {code}. See {label}.log'
        report_complete(report, ROOT/'build/pdk/libs.tech/klayout/drc/zpdk45.drc', tech)
        markers, warnings = report_counts(report, tech)
        violations = {rule: n for rule, n in markers.items() if rule not in warnings and n}
        return usage, violations, {rule: markers[rule] for rule in sorted(warnings)}

    measurements['drc'], violations, counts['density_warnings'] = drc('drc', gds, 0)
    counts['drc_violations'] = sum(violations.values())
    assert not violations, violations

    def read_lvs(report, cell):
        result = db.LayoutVsSchematic()
        result.read(str(report))
        assert result.netlist().top_circuit().name == result.reference.top_circuit().name == cell
        return result

    core_evidence = {}

    def detect_lvs_fault(fault, report, pads=()):
        evidence = check_lvs_fault(fault, report, pads)
        if evidence is not None:
            core_evidence[fault] = evidence
        detected.append(fault)

    def compare(label, physical, expected, netlist=reference, cell=top.name, *, pads=()):
        report = work/(label+'.lvsdb')
        log = work/(label+'.log')
        code, usage = measured([sys.executable, tools/'zpdk45_lvs.py', '--layout', physical,
            '--mixed-netlist', netlist, '--cell', cell, '--report', report], log)
        status = 'mismatch' if expected else 'match'
        assert code == expected and f'LVS: {status} (connectivity and drawn device parameters)' in (
            log.read_text().splitlines()), f'{label}: expected LVS {status}, got exit {code}'
        result = read_lvs(report, cell)
        devices = sum(1 for _ in result.netlist().top_circuit().each_device())
        if expected == 0:
            assert devices == sum(1 for _ in result.reference.top_circuit().each_device())
        else:
            detect_lvs_fault(label, result, pads)
        return usage, devices

    measurements['lvs'], counts['devices'] = compare('lvs', gds, 0)
    compare('generated', gds, 0, cdl)
    changed_record = deepcopy(record)
    changed_record['pads'][0]['slot'] += 1
    with expect(AssertionError, '^Pad list differs from the described slots and plate centres$'):
        check_pad_ports(top, cdl, changed_record, fixture)
    detected.append('pad-list')

    changed_fixture = deepcopy(fixture)
    changed_record = deepcopy(record)
    index, = (i for i, pad in enumerate(fixture['pads']) if pad['instance'] == 'bidir')
    pad = changed_fixture['pads'][index]
    pad['slot'] += 1
    assert not any(p['side'] == pad['side'] and p['slot'] == pad['slot'] for p in fixture['pads'])
    changed_record['pads'][index]['slot'] = pad['slot']
    with expect(AssertionError, r'^bidir: east slot 1: expected plate centre \(794000, 180000\) DBU, '
                                r'observed \(794000, 300000\) DBU$'):
        check_pad_ports(top, cdl, changed_record, changed_fixture)
    detected.append('pad-slot-centre')

    for fault in ('open', 'short', 'orientation', 'pad'):
        path = work/(fault+'.gds')
        layout_fault(gds, path, fault, record)
        compare(fault, path, 1)
    move_label(work/'ota.gds', work/'moved.gds')
    changed = deepcopy(fixture)
    changed['blocks'][1]['gds'] = 'moved.gds'
    changed_file = work/'moved.json'
    changed_file.write_text(json.dumps(changed))
    moved = assemble('moved-chip', changed_file)
    assert (moved/'top.cdl').read_bytes() == cdl.read_bytes()
    compare('label', moved/'top.gds', 1)

    def reject_assembly(label, wiring, schematic, status, diagnostic):
        result = attempt(label, wiring, work/label, '--reference', schematic)
        (work/(label+'.log')).write_text(result.stdout + result.stderr)
        assert result.returncode == 1 and f'LVS: {status} (connectivity and drawn device parameters)' in (
            result.stdout.splitlines()), f'{label}: {diagnostic}'
        return result

    def reject_wiring(label, fault, wiring, schematic):
        reject_assembly(label, wiring, schematic, 'mismatch', 'expected an independent-reference LVS mismatch')
        destination = work/label
        cell = wiring['name']
        detect_lvs_fault(fault, read_lvs(destination/'top.lvsdb', cell))
        compare(label+'-self', destination/'top.gds', 0, destination/'top.cdl', cell)
        return destination

    reject_wiring('exchanged', 'exchanged-inputs', exchanged_ota_routes(fixture), reference)
    pair, pair_reference = assemble_fixture('pad-pair', PAD_PAIR, Path(__file__).with_name('pad_pair.cdl'))
    fault = 'exchanged-pad-routes'
    exchanged_pair = reject_wiring(fault, fault, exchanged_ota_routes(PAD_PAIR, ('VIN', 'VRAMP')),
                                   pair_reference)
    pair_record = json.loads((pair/'placement.json').read_text())
    swapped_record = json.loads((exchanged_pair/'placement.json').read_text())
    assert pair_record['placements'] == swapped_record['placements']
    for destination, placement in ((pair, pair_record), (exchanged_pair, swapped_record)):
        pair_layout = read_layout(destination/'top.gds')
        check_pad_ports(pair_layout.top_cell(), destination/'top.cdl', placement, PAD_PAIR)

    fault = 'exchanged-plate-labels'
    exchanged_labels = work/(fault+'.gds')
    layout_fault(pair/'top.gds', exchanged_labels, fault, pair_record)
    label_layout = read_layout(exchanged_labels)
    with expect(AssertionError, r"^vin: expected plate label VIN, got \['VRAMP'\]$"):
        check_pad_ports(label_layout.top_cell(), pair/'top.cdl', pair_record, PAD_PAIR)
    detected.append(fault)

    def reject_count(fault, wiring, reference, messages):
        result = reject_assembly(fault, wiring, reference, 'match', 'expected rejection after LVS matched')
        mismatches = {line for line in result.stderr.splitlines() if line.startswith('Supply pad count')}
        assert mismatches == messages, result.stderr
        detected.append(fault)

    changed_pair = deepcopy(PAD_PAIR)
    power, = (pad for pad in changed_pair['pads'] if pad['cell'] == 'IO_VDD')
    power.update(cell='IO_VSS', port='VSS')
    reject_count('supply-pad-count', changed_pair, pair_reference, {
        'Supply pad count mismatch for IO_VDD: reference 1, placement 0',
        'Supply pad count mismatch for IO_VSS: reference 1, placement 2',
    })

    core, core_ref = assemble_fixture('core', CORE_SUPPLY, Path(__file__).with_name('core_supply.cdl'))
    core_cell = CORE_SUPPLY['name']
    core_evidence['clean'] = check_core_supplies(read_lvs(core/'top.lvsdb', core_cell))
    core_gds = core/'top.gds'
    measurements['core_drc'], errors, _ = drc('core-drc', core_gds, 0)
    counts['core_drc_violations'] = sum(errors.values())
    assert not errors, errors
    measurements['core_generated_lvs'], counts['core_devices'] = compare(
        'core-generated', core_gds, 0, core/'top.cdl', core_cell)
    core_record = json.loads((core/'placement.json').read_text())
    core_layout = read_layout(core_gds)
    core_top = core_layout.top_cell()
    check_pad_ports(core_top, core/'top.cdl', core_record, CORE_SUPPLY)
    core_cells = Counter(i.cell.name for i in core_top.each_inst())
    assert core_cells == Counter(p['cell'] for p in core_record['placements'])
    assert core_cells == dict(IO_CORNER=4, IO_FILL_1=2, IO_FILL_5=1, IO_ANA=2,
                              IO_VDD=1, IO_VSS=1, IO_CVDD=2, IO_CVSS=1, OTA5T=1)

    for fault in ('core-supply-cut', 'core-ring-bridge', 'unjoined-core-plates'):
        path = work/(fault+'.gds')
        layout_fault(core_gds, path, fault, core_record)
        compare(fault, path, 1, core_ref, core_cell, pads=core_record['pads'])
    fault = 'exchanged-core-supplies'
    reject_wiring(fault, fault, exchanged_ota_routes(CORE_SUPPLY, ('CVDD', 'CVSS')), core_ref)

    unrouted = deepcopy(CORE_SUPPLY)
    supply, = (net for net in unrouted['nets'] if net['name'] == 'CVDD')
    supply['pins'].remove('east.CVDD')
    supply['paths'] = [path for path in supply['paths'] if path['to'] != 'east.CVDD']
    missing = deepcopy(unrouted)
    missing['pads'] = [pad for pad in missing['pads'] if pad['instance'] != 'east']
    reject_count('missing-core-pad', missing, core_ref, {
        'Supply pad count mismatch for IO_CVDD on CVDD: reference 2, placement 1'})
    missing_ref = work/'missing-core-reference.cdl'
    missing_ref.write_text(core_ref.read_text().replace('Xeast VSS VDD CVDD IO_CVDD\n', ''))
    reject_count('missing-reference-core-pad', CORE_SUPPLY, missing_ref, {
        'Supply pad count mismatch for IO_CVDD on CVDD: reference 1, placement 2'})

    east, = (pad for pad in unrouted['pads'] if pad['instance'] == 'east')
    east['port'] = 'SPARE'
    unrouted['open_pins']['east.CVDD'] = 'Spare power pad with no route.'
    reject_count('renamed-open-core-pad', unrouted, core_ref, {
        'Supply pad count mismatch for IO_CVDD on CVDD: reference 2, placement 1',
        'Supply pad count mismatch for IO_CVDD on SPARE: reference 0, placement 1'})
    reject_count('exchanged-core-pad-cells', exchanged_core_pads(missing), missing_ref, {
        'Supply pad count mismatch for IO_CVDD on CVDD: reference 1, placement 0',
        'Supply pad count mismatch for IO_CVDD on CVSS: reference 0, placement 1',
        'Supply pad count mismatch for IO_CVSS on CVDD: reference 0, placement 1',
        'Supply pad count mismatch for IO_CVSS on CVSS: reference 1, placement 0'})

    for fault, expected in [('antenna-attached', 0), ('antenna-cut', 1)]:
        path = work/(fault+'.gds')
        layout_fault(gds, path, fault, record)
        _, errors, _ = drc(fault, path, expected)
        assert errors == ({'METAL4_ANTENNA': 1} if expected else {}), (fault, errors)
    detected.append('antenna')

    refused = []
    on_rail = deepcopy(CORE_SUPPLY)
    supply, = (net for net in on_rail['nets'] if net['name'] == 'CVSS')
    supply['name'] = 'VSS'
    supply['pins'].append('coreg.VSS')
    supply['paths'].append({'from': 'coreg.CVSS', 'to': 'coreg.VSS',
                            'points': [[168065, 361000], [168065, 362000], [180000, 362000]]})
    core_rail = ('core-on-ring', on_rail, 'VSS: route to coreg.CVSS must use pad port CVSS')
    counter_label = ('counter-label', shifted, 'drive: segment does not reach counter.q[0]')
    for fault, invalid, diagnostic in (*invalid_descriptions(fixture), core_rail, counter_label):
        destination = work/(fault+'-output')
        result = attempt(fault+'-description', invalid, destination)
        assert result.returncode == 2 and diagnostic in result.stderr, (
            f'{fault}: expected {diagnostic}, got {result.stderr}')
        assert not destination.exists(), f'{fault}: created output for invalid description'
        refused.append(fault)
    assert {'drc', 'lvs'} <= measurements.keys(), 'Missing whole-top measurement'
    for usage in measurements.values():
        assert usage['wall_seconds'] > 0 and usage['peak_rss_kib'] > 0
    assert counts['devices'] > 0 and counts['drc_violations'] == 0
    check_core_results(counts, measurements, core_evidence)
    assert set(detected) == {'open', 'short', 'orientation', 'pad', 'label', 'exchanged-inputs',
                             'exchanged-pad-routes', 'exchanged-plate-labels', 'supply-pad-count',
                             'antenna', 'pad-list', 'pad-slot-centre', 'supply-cut-size',
                             'core-supply-cut', 'exchanged-core-supplies',
                             'missing-core-pad', 'missing-reference-core-pad', 'renamed-open-core-pad',
                             'exchanged-core-pad-cells', 'core-ring-bridge', 'unjoined-core-plates'}
    assert set(refused) == {'overlap', 'ring-overlap', 'slot', 'pin', 'endpoint', 'crossing',
                            'unconnected', 'missing-port', 'duplicate-port', 'open-port-collision',
                            'routed-port-collision', 'wrong-pad-net', 'top-port-collision',
                            'core-on-ring', 'counter-label'}
    counts['controls_detected'] = len(detected)
    counts['descriptions_refused'] = len(refused)
    return dict(counts=counts, measurements=measurements, core_supply_evidence=core_evidence,
                tool_versions={'klayout': version('klayout')})


if __name__ == '__main__':
    raise SystemExit(main('top', run))
