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
import shutil
import subprocess
import tempfile
import time
import unittest

from checks.common import ROOT, command, main
from checks.top.controls import (check_lvs_fault, exchanged_inputs, invalid_descriptions,
                                 layout_fault, move_label)
from checks.top.pad_pair import DESCRIPTION as PAD_PAIR
from checks.top.pin_tests import check_pad_ports, check_pins
from examples.analog.layout import build as analog
from examples.analog.sim.netlist import render
from generators.io.cells import SPECS
from generators.io.frame import Frame
from generators.io.views import LIBRARY
from generators.klayout.generate import load_tech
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

        rows = defaultdict(set)
        for layer, (left, bottom, right, _) in shapes:
            if layer.startswith('via'):
                rows[layer, bottom].add((left, right))
        assert {layer for layer, _ in rows} == {'via1', 'via2', 'via3', 'via4'}, (
            f'{supply}: missing or unexpected via levels')
        for (layer, bottom), cuts in rows.items():
            spacing = inputs.value('space', layer)
            # Shared route branches can record the same cut more than once.
            # Each distinct cut in a two-cut row has exactly one neighbor.
            assert all(sum(x1-right == spacing or left-x2 == spacing for x1, x2 in cuts) == 1
                       for left, right in cuts), (
                f'{supply}: {layer} at y={bottom} must have two cuts per via')


def run(out):
    import klayout.db as db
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
    shutil.copyfile(Path(__file__).with_name('fixture.json'), description)
    fixture = json.loads(description.read_text())

    def assemble(destination, source=description, extra=()):
        command([sys.executable, tools/'zpdk45_top.py', source, '--out', work/destination, *extra],
                work/(destination+'.log'))
        return work/destination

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
    layout = db.Layout()
    layout.read(str(gds))
    top = layout.top_cell()
    check_pad_ports(top, cdl, record, fixture)
    cells = Counter(i.cell.name for i in top.each_inst())
    assert record['open_pins'] == fixture['open_pins']
    assert cells.keys() == set(SPECS) | {'counter4', 'OTA5T'}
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

    def compare(label, physical, expected, netlist=reference, cell=top.name):
        report = work/(label+'.lvsdb')
        log = work/(label+'.log')
        code, usage = measured([sys.executable, tools/'zpdk45_lvs.py', '--layout', physical,
            '--mixed-netlist', netlist, '--cell', cell, '--report', report], log)
        status = 'mismatch' if expected else 'match'
        assert code == expected and f'LVS: {status} (connectivity and drawn device parameters)' in (
            log.read_text().splitlines()), f'{label}: expected LVS {status}, got exit {code}'
        result = read_lvs(report, cell)
        physical = result.netlist().top_circuit()
        devices = sum(1 for _ in physical.each_device())
        if expected == 0:
            assert devices == sum(1 for _ in result.reference.top_circuit().each_device())
        else:
            check_lvs_fault(label, result)
        return usage, devices

    measurements['lvs'], counts['devices'] = compare('lvs', gds, 0)
    compare('generated', gds, 0, cdl)
    changed_record = deepcopy(record)
    changed_record['pads'][0]['slot'] += 1
    with unittest.TestCase().assertRaisesRegex(
            AssertionError, '^Pad list differs from the described slots and plate centres$'):
        check_pad_ports(top, cdl, changed_record, fixture)
    detected = ['pad-list']
    for fault in ('open', 'short', 'orientation', 'pad'):
        path = work/(fault+'.gds')
        layout_fault(gds, path, fault, record)
        compare(fault, path, 1)
        detected.append(fault)
    move_label(work/'ota.gds', work/'moved.gds')
    changed = json.loads(description.read_text())
    ota, = (b for b in changed['blocks'] if b['cell'] == 'OTA5T')
    ota['gds'] = 'moved.gds'
    changed_file = work/'moved.json'
    changed_file.write_text(json.dumps(changed))
    moved = assemble('moved-chip', changed_file)
    assert (moved/'top.cdl').read_bytes() == cdl.read_bytes()
    compare('label', moved/'top.gds', 1)
    detected.append('label')

    def reject_wiring(label, fault, wiring, schematic):
        source = work/(label+'.json')
        source.write_text(json.dumps(wiring))
        destination = work/label
        result = subprocess.run([sys.executable, tools/'zpdk45_top.py', source, '--out', destination,
                                 '--reference', schematic], capture_output=True, text=True)
        (work/(label+'.log')).write_text(result.stdout + result.stderr)
        assert result.returncode == 1 and 'LVS: mismatch (connectivity and drawn device parameters)' in (
            result.stdout.splitlines()), f'{label}: expected an independent-reference LVS mismatch'
        cell = wiring['name']
        check_lvs_fault(fault, read_lvs(destination/'top.lvsdb', cell))
        compare(label+'-self', destination/'top.gds', 0, destination/'top.cdl', cell)
        detected.append(fault)
        return destination

    reject_wiring('exchanged', 'exchanged-inputs', exchanged_inputs(fixture), reference)
    pair_source = work/'pad-pair.json'
    pair_source.write_text(json.dumps(PAD_PAIR))
    pair_reference = work/'pad-pair-reference.cdl'
    pair_sources = [Path(__file__).with_name('pad_pair.cdl'), *sources[2:]]
    pair_reference.write_text('\n'.join(path.read_text() for path in pair_sources))
    pair = assemble('pad-pair', pair_source, extra=('--reference', pair_reference))
    fault = 'exchanged-pad-routes'
    exchanged_pair = reject_wiring(fault, fault, exchanged_inputs(PAD_PAIR, ('VIN', 'VRAMP')),
                                   pair_reference)
    pair_record = json.loads((pair/'placement.json').read_text())
    swapped_record = json.loads((exchanged_pair/'placement.json').read_text())
    assert pair_record['placements'] == swapped_record['placements']
    for destination, placement in ((pair, pair_record), (exchanged_pair, swapped_record)):
        pair_layout = db.Layout()
        pair_layout.read(str(destination/'top.gds'))
        check_pad_ports(pair_layout.top_cell(), destination/'top.cdl', placement, PAD_PAIR)

    fault = 'exchanged-plate-labels'
    exchanged_labels = work/(fault+'.gds')
    layout_fault(pair/'top.gds', exchanged_labels, fault, pair_record)
    label_layout = db.Layout()
    label_layout.read(str(exchanged_labels))
    with unittest.TestCase().assertRaisesRegex(
            AssertionError, r"^vin: expected plate label VIN, got \['VRAMP'\]$"):
        check_pad_ports(label_layout.top_cell(), pair/'top.cdl', pair_record, PAD_PAIR)
    detected.append(fault)

    fault = 'supply-pad-count'
    changed_pair = json.loads(pair_source.read_text())
    power, = (pad for pad in changed_pair['pads'] if pad['cell'] == 'IO_VDD')
    power.update(cell='IO_VSS', port='VSS')
    source = work/(fault+'.json')
    source.write_text(json.dumps(changed_pair))
    destination = work/fault
    result = subprocess.run([sys.executable, tools/'zpdk45_top.py', source, '--out', destination,
                             '--reference', pair_reference], capture_output=True, text=True)
    (work/(fault+'.log')).write_text(result.stdout + result.stderr)
    assert result.returncode == 1 and 'LVS: match (connectivity and drawn device parameters)' in (
        result.stdout.splitlines()), f'{fault}: expected rejection after LVS matched'
    assert set(result.stderr.splitlines()) >= {
        'Supply pad count mismatch for IO_VDD: reference 1, placement 0',
        'Supply pad count mismatch for IO_VSS: reference 1, placement 2',
    }, result.stderr
    detected.append(fault)

    for fault, expected in [('antenna-attached', 0), ('antenna-cut', 1)]:
        path = work/(fault+'.gds')
        layout_fault(gds, path, fault, record)
        _, errors, _ = drc(fault, path, expected)
        assert errors == ({'METAL4_ANTENNA': 1} if expected else {}), (fault, errors)
    detected.append('antenna')

    refused = []
    for fault, invalid, diagnostic in invalid_descriptions(fixture):
        source = work/(fault+'-description.json')
        source.write_text(json.dumps(invalid))
        destination = work/(fault+'-output')
        result = subprocess.run([sys.executable, tools/'zpdk45_top.py', source,
                                 '--out', destination], capture_output=True, text=True)
        assert result.returncode == 2 and diagnostic in result.stderr, (
            f'{fault}: expected {diagnostic}, got {result.stderr}')
        assert not destination.exists(), f'{fault}: created output for invalid description'
        refused.append(fault)
    assert {'drc', 'lvs'} <= measurements.keys(), 'Missing whole-top measurement'
    for usage in measurements.values():
        assert usage['wall_seconds'] > 0 and usage['peak_rss_kib'] > 0
    assert counts['devices'] > 0 and counts['drc_violations'] == 0
    assert set(detected) == {'open', 'short', 'orientation', 'pad', 'label', 'exchanged-inputs',
                             'exchanged-pad-routes', 'exchanged-plate-labels', 'supply-pad-count',
                             'antenna', 'pad-list'}
    assert set(refused) == {'overlap', 'ring-overlap', 'slot', 'pin', 'endpoint', 'crossing',
                            'unconnected', 'missing-port', 'duplicate-port', 'open-port-collision',
                            'routed-port-collision', 'wrong-pad-net', 'top-port-collision'}
    counts['controls_detected'] = len(detected)
    counts['descriptions_refused'] = len(refused)
    return dict(counts=counts, measurements=measurements, tool_versions={'klayout': version('klayout')})


if __name__ == '__main__':
    raise SystemExit(main('top', run))
