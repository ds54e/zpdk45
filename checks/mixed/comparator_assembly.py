# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Assemble a comparator with core-domain pads and a routed digital neighbor."""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from checks.common import ROOT, command, write_json
from checks.mixed.comparator_package import check_geometry
from checks.mixed.comparator_routing import layer_index
from examples.analog import comparator_package as package
from examples.mixed.converter.comparator_placement import placement
from generators.digital.flow.physical import inventory
from generators.io.frame import Frame
from generators.io.views import LIBRARY
from generators.klayout.netlist_ref import subcircuits
from generators.pcells import mos
from generators.top.description import ROTATIONS, ring

HERE = Path(__file__).parent
TOP = 'COMPARATOR_DIE'
NEIGHBOR = 'CMP_NEIGHBOR'
PORTS = frozenset('VDD VSS CVDD CVSS VRAMP VIN IBIAS CLK Y CMP_LINK'.split())
PADS = [
    dict(instance='power', cell='IO_VDD', side='east', slot=0),
    dict(instance='ground', cell='IO_VSS', side='east', slot=1),
    dict(instance='corep', cell='IO_CVDD', side='south', slot=3, port='CVDD'),
    dict(instance='coreg', cell='IO_CVSS', side='north', slot=0, port='CVSS'),
    dict(instance='vin', cell='IO_ANA', side='north', slot=1, port='VIN'),
    dict(instance='vramp', cell='IO_ANA', side='north', slot=3, port='VRAMP'),
    dict(instance='bias', cell='IO_ANA', side='north', slot=2, port='IBIAS'),
    dict(instance='clock', cell='IO_ANA', side='south', slot=4, port='CLK'),
    dict(instance='output', cell='IO_ANA', side='south', slot=5, port='Y'),
]
DIE = (960000, 480000)
COMPARATOR_LOCATION = (260000, 190000)
DIGITAL_ORIGIN = (145000, 230000)


def digital_block(work, kit):
    for name in ('comparator_neighbor.v', 'comparator_neighbor.sdc'):
        shutil.copyfile(HERE/name, work/name)
    command([sys.executable, ROOT/'tools/zpdk45_flow.py', '--top', NEIGHBOR,
             '--verilog', work/'comparator_neighbor.v', '--sdc', work/'comparator_neighbor.sdc',
             '--out', work/'digital', '--pdk', kit], work/'digital.log', timeout=180)
    data = json.loads((work/'digital/physical.json').read_text())
    assert data['cells_by_type']['DFF_X1'] == 2 and data['unwired_nets'] == 0
    assert data['ports'] == ['A', 'CLK', 'VDD', 'VSS', 'Y'] and data['nets'] > len(data['ports'])
    return data


def digital_anchors(path, inputs):
    _, _, ports, counts = inventory(path)
    assert counts['UNITS'] == package.units_per_micron(inputs)
    anchors = defaultdict(list)
    x, y = DIGITAL_ORIGIN
    for name, _, (left, bottom, right, top) in ports:
        anchors[name].append((x + (left+right)//2, y + (bottom+top)//2))
    return {name: min(choices) for name, choices in anchors.items()}


def pad_anchors(kit, inputs):
    import klayout.db as db

    wanted = {pad['instance']: ('ANA' if pad['cell'] == 'IO_ANA' else pad['port'])
              for pad in PADS if 'port' in pad}
    result = {}
    for pad in ring(DIE, PADS, Frame(kit).pitch):
        if pad.instance not in wanted:
            continue
        terminal = wanted[pad.instance]
        layout = db.Layout()
        layout.read(str(kit/'libs.ref'/LIBRARY/'gds'/f'{pad.cell}.gds'))
        labels = layout.cell(pad.cell).shapes(layer_index(layout, inputs, 'metal1', 'label'))
        label, = (s.text for s in labels.each() if s.is_text() and s.text.string == terminal)
        trans = db.Trans(ROTATIONS.index(pad.orientation), False, *pad.origin)
        point = trans * db.Point(label.x, label.y)
        result[pad.instance+'.'+terminal] = (point.x, point.y)
    return result


def description(manifest, points, orientation, pads, digital, *, swapped=False):
    block, pins = placement(manifest, points, COMPARATOR_LOCATION, orientation)
    access = {**pads, **{'comparator.'+k: v for k, v in pins.items()},
              **{'neighbor.'+k: v for k, v in digital.items()}}
    nets = []

    def path(source, target, *bends):
        points = [access[source], *bends, access[target]]
        return {'from': source, 'to': target, 'points': [list(point) for point in points]}

    def route(name, horizontal, vertical, *paths, **options):
        pins = dict.fromkeys(p[field] for p in paths for field in ('from', 'to'))
        nets.append(dict(name=name, pins=list(pins), layers=[horizontal, vertical],
                         paths=list(paths), **options))

    # Keep the initial leg from each pad on its native M1 contact until
    # it clears the ring rails. Use the upper metals in the core.
    vin, vramp = ('VRAMP', 'VIN') if swapped else ('VIN', 'VRAMP')
    route('VIN', 'metal5', 'metal1', path('vin.ANA', 'comparator.'+vin,
          (pads['vin.ANA'][0], 345000), (245000, 345000), (245000, pins[vin][1])))
    route('VRAMP', 'metal6', 'metal1', path('vramp.ANA', 'comparator.'+vramp,
          (pads['vramp.ANA'][0], 335000), (250000, 335000), (250000, pins[vramp][1])))
    route('IBIAS', 'metal6', 'metal1', path('bias.ANA', 'comparator.IBIAS',
          (pads['bias.ANA'][0], 340000), (255000, 340000), (255000, pins['IBIAS'][1])))
    route('CVDD', 'metal6', 'metal1',
          path('corep.CVDD', 'comparator.VDD', (pads['corep.CVDD'][0], 170000),
               (258000, 170000), (258000, pins['VDD'][1])),
          path('corep.CVDD', 'neighbor.VDD', (pads['corep.CVDD'][0], 170000),
               (128000, 170000), (128000, digital['VDD'][1])),
          width_multiple=2, via_cuts=2)
    route('CVSS', 'metal5', 'metal1',
          path('coreg.CVSS', 'comparator.VSS', (pads['coreg.CVSS'][0], 350000),
               (252000, 350000), (252000, pins['VSS'][1])),
          path('coreg.CVSS', 'neighbor.VSS', (pads['coreg.CVSS'][0], 331000),
               (138000, 331000), (138000, digital['VSS'][1])), width_multiple=2, via_cuts=2)
    route('CMP_LINK', 'metal3', 'metal4', path('comparator.CMP', 'neighbor.A',
          (132000, pins['CMP'][1]), (132000, digital['A'][1])))
    route('CLK', 'metal8', 'metal1', path('clock.ANA', 'neighbor.CLK',
          (pads['clock.ANA'][0], 150000), (digital['CLK'][0], 150000)))
    route('Y', 'metal8', 'metal1', path('output.ANA', 'neighbor.Y',
          (pads['output.ANA'][0], 160000), (digital['Y'][0], 160000)))

    neighbor = dict(instance='neighbor', cell=NEIGHBOR, gds='digital/merged.gds',
                    netlist='digital/routed.cdl', origin=list(DIGITAL_ORIGIN), orientation=ROTATIONS[0])
    return dict(name=TOP, die_dbu=list(DIE), pads=PADS, blocks=[block, neighbor], nets=nets)


def reference(work, kit):
    source = work/'reference.cdl'
    files = (HERE/'comparator_reference.cdl', work/'package/comparator.cdl',
             work/'digital/routed.cdl', kit/'libs.ref'/LIBRARY/'cdl'/f'{LIBRARY}.cdl')
    source.write_text('\n'.join(path.read_text() for path in files))
    return source


def lvs(work, kit, log, arguments, report, expected):
    import klayout.db as db

    environment = {**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
                   'PDK_ROOT': str(kit.parent), 'PDK': kit.name}
    result = subprocess.run([sys.executable, *map(str, arguments)], cwd=work, capture_output=True,
                            text=True, env=environment, timeout=120)
    (work/log).write_text(result.stdout + result.stderr)
    assert result.returncode == (0 if expected == 'match' else 1) and (
        f'LVS: {expected} (connectivity and drawn device parameters)' in result.stdout.splitlines()
    ), f'{log}: expected LVS {expected}, exit {result.returncode}'
    comparison = db.LayoutVsSchematic()
    comparison.read(str(report))
    assert comparison.netlist().top_circuit().name == comparison.reference.top_circuit().name == TOP
    return comparison


def assemble(work, kit, spec, schematic, case, *, expected='match'):
    source = work/(case+'.json')
    write_json(source, spec)
    out = work/case
    result = lvs(work, kit, case+'.log', [ROOT/'tools/zpdk45_top.py', source, '--out', out,
                 '--pdk', kit, '--reference', schematic], out/'top.lvsdb', expected)
    return out, result


def generated(work, kit, out, case, *, expected='match'):
    return lvs(work, kit, case+'.log', [ROOT/'tools/zpdk45_lvs.py', '--layout', out/'top.gds',
               '--cell', TOP, '--mixed-netlist', out/'top.cdl', '--report', work/(case+'.lvsdb')],
               work/(case+'.lvsdb'), expected)


def observed_ports(circuit):
    return {pin.name() for pin in circuit.each_pin()}


def check_match(report):
    xref = report.xref()
    physical, schematic = report.netlist().top_circuit(), report.reference.top_circuit()
    assert observed_ports(physical) == observed_ports(schematic) == PORTS
    ports = {p.first().name(): p.second().name() for p in xref.each_pin_pair(physical)
             if p.status() == xref.Match and p.first() and p.second()}
    assert ports == {name: name for name in PORTS}
    devices, parameters = Counter(), Counter()
    input_gates = []
    pairs = list(xref.each_device_pair(physical))
    assert pairs and len(pairs) == sum(1 for _ in physical.each_device()) == sum(
        1 for _ in schematic.each_device())
    for pair in pairs:
        first, second = pair.first(), pair.second()
        assert pair.status() == xref.Match and first and second, 'Unmatched leaf device'
        kind = first.device_class().name
        assert kind == second.device_class().name
        devices[kind] += 1
        if kind in ('nfet_core', 'pfet_core'):
            for parameter in ('W', 'L'):
                assert first.parameter(parameter) == second.parameter(parameter) > 0, (
                    f'{kind}: {parameter} differs from the reference')
                parameters[parameter] += 1
        if kind == 'nfet_core' and second.net_for_terminal('G').name in ('VIN', 'VRAMP'):
            gate = second.net_for_terminal('G').name
            assert first.net_for_terminal('G').name == gate, f'{gate}: comparator input gate differs'
            input_gates.append(gate)
    assert sorted(input_gates) == ['VIN', 'VRAMP'] and devices['pfet_core'] > 0 and parameters
    return dict(ports=sorted(ports), leaf_devices=dict(devices), drawn_parameters=dict(parameters),
                comparator_input_gates=sorted(input_gates))


def check_swap(report):
    physical = report.netlist().top_circuit()
    xref = report.xref()
    pairs = {p.first().name(): p.second().name() for p in xref.each_pin_pair(physical)
             if p.first() and p.second() and p.first().name() != p.second().name()}
    assert pairs == {'VIN': 'VRAMP', 'VRAMP': 'VIN'}, pairs
    assert all(pair.status() == xref.Match for pair in xref.each_device_pair(physical))
    return pairs


def disconnect(source, target, design, inputs):
    """Remove the contacts from the first input MOS source to the private TAIL bus."""
    import klayout.db as db

    device = design['devices'][0]
    assert (device['name'], device['terminals']['S']) == ('MINP', 'TAIL')
    geometry = mos(device['device'], root=inputs.root, **device['parameters'])
    layout = db.Layout()
    layout.read(str(source))
    master = layout.top_cell()
    # The analog layout puts its first device 2 µm from the start of the bus.
    offset = 2 * package.units_per_micron(inputs)
    source_metal = db.Region([db.Box(int(rect.x1)+offset, int(rect.y1),
                                     int(rect.x2)+offset, int(rect.y2))
                              for rect in geometry.terminals['S']])
    contact = master.shapes(layer_index(layout, inputs, 'contact', 'drawing'))
    cuts = [shape for shape in contact.each() if shape.is_box() and
            (db.Region(shape.box) - source_metal).is_empty()]
    assert cuts, 'MINP.S: no contacts to remove'
    for cut in cuts:
        cut.delete()
    layout.write(str(target))
    return len(cuts)


def check_disconnect(report, cut_count):
    physical, schematic = report.netlist().top_circuit(), report.reference.top_circuit()
    assert observed_ports(physical) == observed_ports(schematic) == PORTS
    xref = report.xref()
    mismatches = [pair for pair in xref.each_device_pair(physical) if pair.status() != xref.Match]
    # The input controlled by VRAMP must be among the affected reference devices.
    affected = [pair.second().device_class().name for pair in mismatches
                if pair.second() is not None and pair.second().device_class().name == 'nfet_core'
                and pair.second().net_for_terminal('G').name == 'VRAMP']
    assert affected, 'MINP.S disconnect did not produce a mismatch on the VRAMP input device'
    return dict(disconnected_terminal='MINP.S', unaltered_ports=sorted(PORTS),
                contact_cuts_removed=cut_count, mismatched_leaf_pairs=len(mismatches))


def assembled_cases(work, kit, manifest, physical, abstract, design, inputs, access, orientation, drc):
    digital = digital_block(work, kit)
    points = {name: (point.x, point.y) for name, point in physical.points.items()}
    pad_points = pad_anchors(kit, inputs)
    digital_points = digital_anchors(work/'digital/inventory.tsv', inputs)
    schematic = reference(work, kit)
    spec = description(manifest, points, orientation, pad_points, digital_points)
    out, clean = assemble(work, kit, spec, schematic, 'assembly')
    positive = check_match(clean)
    self_match = check_match(generated(work, kit, out, 'generated'))
    assert positive == self_match, 'Independent and generated LVS evidence differs'
    comparator = next(row for row in json.loads((out/'placement.json').read_text())['placements']
                      if row['instance'] == 'comparator')
    block, placed = placement(manifest, points, COMPARATOR_LOCATION, orientation)
    assert comparator['origin'] == block['origin'] and comparator['orientation'] == block['orientation']
    assert comparator['pins'] == {pin: [['metal2', *point]] for pin, point in placed.items()}
    density = drc(work, out/'top.gds', 'assembly-drc')

    swapped = description(manifest, points, orientation, pad_points, digital_points, swapped=True)
    fault, failed = assemble(work, kit, swapped, schematic, 'swapped-inputs', expected='mismatch')
    pairs = check_swap(failed)
    definitions, _ = subcircuits((fault/'top.cdl').read_text(), kit)
    instance, = (row for row in definitions[TOP.lower()][2] if row[-1] == 'COMPARATOR')
    assert instance[1:-1] == ['CVDD', 'CVSS', 'VIN', 'VRAMP', 'IBIAS', 'CMP_LINK'], (
        'Generated CDL did not follow the fixture input swap')
    assert check_match(generated(work, kit, fault, 'swap-generated')) == positive

    damaged = work/'disconnect-package'
    shutil.copytree(work/'package', damaged)
    original = work/'package/comparator.gds'
    cut_count = disconnect(original, damaged/'comparator.gds', design, inputs)
    original_lef = work/'package/comparator.lef'
    damaged_lef = damaged/'comparator.lef'
    assert damaged_lef.read_bytes() == original_lef.read_bytes()
    physical_fault = package.read_gds(damaged/'comparator.gds', design, inputs)
    checked, _ = check_geometry(damaged_lef, physical_fault, inputs, access)
    assert checked == abstract and physical_fault.points == physical.points
    spec['blocks'][0]['gds'] = 'disconnect-package/comparator.gds'
    fault, failed = assemble(work, kit, spec, schematic, 'internal-disconnect', expected='mismatch')
    assert (out/'top.cdl').read_bytes() == (fault/'top.cdl').read_bytes()
    internal = check_disconnect(failed, cut_count)
    check_disconnect(generated(work, kit, fault, 'disconnect-generated', expected='mismatch'), cut_count)
    internal.update(abstract_matches=True, independent_lvs='mismatch', generated_lvs='mismatch')
    return dict(independent_lvs=positive, generated_lvs=self_match, drc_errors=0,
                density_by_rule=density, digital=digital,
                swap=dict(crossed_ports=pairs, independent_lvs='mismatch', generated_lvs='match'),
                internal_disconnect=internal)
