# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check a routed two-bank die with pinned KLayout and Netgen."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from copy import deepcopy
from dataclasses import replace
import json
import re
import subprocess
from tempfile import mkdtemp

from checks.common import BUILD, ROOT, write_json
from checks.io.active import reference_cards
from checks.io.segmented import check_tracks
from checks.io.segmented_fixture import plan
from checks.io.views import metal_components
from generators.digital.stdcells import generate as stdcells
from generators.io import active, segmented
from generators.io.frame import Frame, RAIL_METAL
from generators.klayout import lvs
from generators.klayout.manifest import check_version, executable, validate_manifest
from generators.top.banked_assemble import RAILS, assemble, ring
from generators.top.description import ROTATIONS
from tools import zpdk45_drc, zpdk45_lvs

TOP = 'DUAL_DOMAIN_DIE'
CORE_REFERENCE = """.subckt INV_X1 A Y VDD VSS
Mn Y A VSS VSS nfet_core W=200n L=50n NF=1 M=1
Mp Y A VDD VDD pfet_core W=200n L=50n NF=1 M=1
.ends INV_X1
"""
# Connectivity is fixed here independently of the placement, routing, and
# assembled CDL. Ports on the top reference also name the audited signals.
TOP_REFERENCE = f""".subckt {TOP} VSSC VDDC VSSIO VDDIO AUX ANA IN_PAD OUT_PAD IN_IO IN_CORE OUT_CORE OUT_IO
Xinput VSSIO VDDIO IN_PAD IN_IO IO_IN_IO
Xoutput VSSIO VDDIO OUT_PAD OUT_IO IO_OUT_IO
Xana VSSIO VDDIO ANA IO_ANA_IO
Xdown VSSC VDDC VSSIO VDDIO IN_IO IN_CORE IO_DOWN
Xinv IN_CORE OUT_CORE VDDC VSSC INV_X1
Xup VSSC VDDC VSSIO VDDIO OUT_CORE OUT_IO IO_UP
.ends {TOP}
"""
ANALOG_REFERENCE = """.subckt IO_ANA_IO VSSIO VDDIO ANA
Xlow VSSIO ANA dio_np W=1000 L=2000
Xhigh ANA VDDIO dio_pn W=1000 L=2000
.ends IO_ANA_IO
"""
CONNECTIONS = {
    'VSSC': ('core_supply.VSSC', 'up.VSSC', 'down.VSSC', 'inv.VSS'),
    'VDDC': ('core_supply.VDDC', 'up.VDDC', 'down.VDDC', 'inv.VDD'),
    'VSSIO': ('io_return.VSSIO', 'up.VSSIO', 'down.VSSIO'),
    'VDDIO': ('io_supply.VDDIO', 'up.VDDIO', 'down.VDDIO'),
    'IN_IO': ('input.RECEIVER_IO', 'down.A'),
    'IN_CORE': ('down.Y', 'inv.A'),
    'OUT_CORE': ('inv.Y', 'up.A'),
    'OUT_IO': ('up.Y', 'output.DATA_IO'),
}


def fixture(work):
    """Generate shipped masters and a fixed, explicit set of top waypoints."""
    import klayout.db as db

    frame = Frame()
    pdk = work/'kit'
    base = pdk/'libs.ref'/segmented.LIBRARY
    passive = segmented.emit(base)
    banked = active.install(pdk)
    inv = stdcells.build('INV_X1')
    # Use the centers of the inverter's wires as via access points.
    inverter_access = {'VSS': (1250, 140), 'VDD': (200, 2660),
                       'A': (315, 1185), 'Y': (1000, 1825)}
    inv = replace(stdcells.abut(inv), labels=tuple((layer, dtype, pin, *inverter_access[pin])
                                                  for layer, dtype, pin, _, _ in inv.labels))
    stdcells.write_gds(inv, work/'inv.gds')
    (work/'inv.cdl').write_text(stdcells.cdl(inv))

    die, inventory = plan(frame.pitch)
    replacements = {'e2': ('input', 'IO_IN_IO', 'IN_PAD'), 's1': ('output', 'IO_OUT_IO', 'OUT_PAD'),
                    'ana': ('ana', 'IO_ANA_IO', 'ANA'), 'aux': ('aux', 'IO_AUX_CORE', 'AUX')}
    pads = []
    slots = {}
    for slot in inventory:
        side = slot.side.lower()
        index = slots.get(side, -1)
        instance, master, port = replacements.get(slot.name, (slot.name, slot.master, None))
        pad = dict(instance=instance, cell=master, side=side, slot=index)
        if port:
            pad['port'] = port
        pads.append(pad)
        slots[side] = index + slot.width//frame.pitch

    shifters = [
        dict(instance='up', cell='IO_UP', origin=[650000, 545000], orientation=ROTATIONS[0]),
        dict(instance='down', cell='IO_DOWN', origin=[270000, 415000], orientation=ROTATIONS[0]),
    ]
    blocks = [dict(instance='inv', cell=inv.name, origin=[490000, 460000],
                   orientation=ROTATIONS[0], gds='inv.gds', netlist='inv.cdl')]
    placements = {p.instance: (p.cell, p.origin, p.orientation) for p, *_ in ring(die, pads, frame.pitch)}
    placements.update({p['instance']: (p['cell'], p['origin'], p['orientation'])
                       for p in shifters + blocks})
    masters = passive | banked | {inv.name: inv}
    anchors = {}
    for inst, (cell, origin, rotation) in placements.items():
        transform = db.Trans(ROTATIONS.index(rotation), False, *origin)
        for layer, _, pin, x, y in masters[cell].labels:
            if layer == frame.inputs.layers['metal1']['gds_layer']:
                placed = transform*db.Point(x, y)
                anchors[f'{inst}.{pin}'] = (placed.x, placed.y)
    anchors['input.RECEIVER_IO'] = anchors['input.Y']
    anchors['output.DATA_IO'] = anchors['output.A']

    def access(pin):
        x, y = anchors[pin]
        instance = pin.split('.')[0]
        if instance == 'input':
            return x-10000, y
        if instance == 'inv':
            return {'inv.VSS': 480000, 'inv.VDD': 476000, 'inv.A': 472000, 'inv.Y': 500000}[pin], y
        escape = 10000 if instance in ('output', 'io_return', 'io_supply') else -10000
        return x, y+escape

    # Metal1 escapes clear the ring rail and shifter pin access. Metal5
    # carries horizontal trunks and metal6 crosses them in the core.
    tracks = {
        'VSSC': (765000, 750000, 725000), 'VDDC': (710000, 695000, 267000),
        'VSSIO': (255000, 240000), 'VDDIO': (225000, 210000),
        'IN_IO': (180000,), 'IN_CORE': (170000,), 'OUT_CORE': (320000,), 'OUT_IO': (310000,),
    }
    nets = []
    for wire, pins in CONNECTIONS.items():
        paths = []
        for target, y in zip(pins[1:], tracks[wire], strict=True):
            a, b = access(pins[0]), access(target)
            points = [anchors[pins[0]], a, (a[0], y), (b[0], y), b, anchors[target]]
            segments = ['metal1', 'metal6', 'metal5', 'metal6', 'metal1']
            nonzero = [(q, layer) for p, q, layer in zip(points[:-1], points[1:], segments, strict=True)
                       if p != q]
            paths.append({'from': pins[0], 'to': target,
                          'points': [list(points[0]), *(list(q) for q, _ in nonzero)],
                          'segments': [layer for _, layer in nonzero]})
        nets.append(dict(name=wire, pins=list(pins), layers=['metal5', 'metal6'], paths=paths))
    return pdk, dict(name=TOP, die_dbu=list(die), pads=pads, shifters=shifters,
                     blocks=blocks, nets=nets,
                     open_pins={'ana.ANA': 'Analog pad with no core connection.',
                                'aux.AUX': 'Independent fixture pad.'})


def build(work, pdk, description, label='chip'):
    source = work/(label+'.json')
    write_json(source, description)
    output = work/label
    assemble(source, output, pdk)
    return output


def write_reference(path):
    cards = reference_cards()
    path.write_text(''.join(cards[cell] for cell in ('IO_IN_IO', 'IO_OUT_IO', 'IO_UP', 'IO_DOWN'))
                    + CORE_REFERENCE + ANALOG_REFERENCE + TOP_REFERENCE)


def run_drc(layout, report, generated, rules):
    result = zpdk45_drc.run(layout, report, executable('klayout'))
    zpdk45_drc.report_complete(report, generated, rules)
    counts, warnings = zpdk45_drc.report_counts(report, rules)
    violations = {rule: count for rule, count in counts.items() if rule not in warnings}
    if result != bool(violations):
        raise AssertionError(f'Inconsistent DRC outcome for {layout.name}')
    return violations


def extract(layout, reference, work):
    """Run the public LVS tool's mixed recognizer with its saved-IO guards."""
    tools = validate_manifest()['tools']
    spec, public, ignored = zpdk45_lvs.mixed_reference(reference.read_text(), TOP)
    assert not ignored
    names, schematic = work/'public.json', work/'reference.json'
    write_json(names, public)
    write_json(schematic, spec)
    normalized, report = work/'normalized.gds', work/'layout.lvsdb'
    tech = lvs.load_tech()
    policy = zpdk45_lvs.routed_layout_policy(tech, True, prototype=True)
    identity = {key: tools[key]['version'] for key in ('python', 'klayout')}
    result = zpdk45_lvs.lvs_invoke('Banked IO layout normalization', [
        executable('python'), '-I', '-c', zpdk45_lvs.ROUTED_NORMALIZER, str(layout), str(normalized),
        json.dumps(identity), '--routed', json.dumps(policy),
    ])
    assert result.stdout.strip() == 'ZPDK45_ROUTED_IO_MARKED'
    status = zpdk45_lvs.run(normalized, schematic, report, executable('klayout'),
                            public=names, kit=ROOT, routed_input=layout)
    return status, report, tuple(public)


def spice(circuit, ports, unit):
    """Translate extracted/reference circuit records into native Netgen SPICE.

    Dimensional parameters are part of the device model key in DBU. This
    keeps W/L/NF/M exact even when Netgen compares equivalent MOS channels.
    A named terminal marker binds each public pin to its physical cluster.
    Two labels on one shorted cluster remain two pins bound to the same node.
    """
    nets = {net.name: f'N{i}' for i, net in enumerate(circuit.each_net(), 1)}
    assert len(nets) == sum(1 for _ in circuit.each_net())
    models, cards = {}, []
    for i, device in enumerate(circuit.each_device(), 1):
        cls = device.device_class()
        pins = {t.name: nets[device.net_for_terminal(t.id()).name]
                for t in cls.terminal_definitions()}
        dims = {p.name: device.parameter(p.id()) for p in cls.parameter_definitions()}
        assert all(value == int(value) for value in dims.values())
        model = cls.name + ''.join(f'_{int(value)}' for value in dims.values())
        if cls.name.startswith(('nfet_', 'pfet_')):
            polarity = 'nmos' if cls.name.startswith('nfet_') else 'pmos'
            models[model] = polarity
            nodes = ' '.join(pins[role] for role in 'DGSB')
            w, length = dims['W']*unit, dims['L']*unit
            cards.append(f'M{i} {nodes} {model} W={w:g}n L={length:g}n')
        elif cls.name.startswith('dio_'):
            models[model] = 'd'
            cards.append(f"D{i} {pins['A']} {pins['K']} {model}")
        elif cls.name == 'res_poly':
            models[model] = 'r'
            cards.append(f"R{i} {pins['A']} {pins['B']} {model} 1")
        else:
            raise AssertionError(f'Unexpected device class {cls.name}')
    physical_ports = {}
    for pin in circuit.each_pin():
        assert pin.name() in ports and pin.name() not in physical_ports
        physical_ports[pin.name()] = circuit.net_for_pin(pin.id()).name
    for i, port in enumerate(ports, 1):
        if port in physical_ports:
            model = f'PIN_{port}'
            models[model] = 'd'
            cards.append(f'Dport{i} {port} {nets[physical_ports[port]]} {model}')
    declarations = [f'.model {model} {kind}' for model, kind in sorted(models.items())]
    return ('\n'.join([*declarations, f'.subckt {TOP} '+' '.join(ports),
                       *cards, f'.ends {TOP}', '']), physical_ports, models)


def run_lvs(layout, reference, work):
    import klayout.db as db

    work.mkdir()
    exact, report, ports = extract(layout, reference, work)
    dbs = db.LayoutVsSchematic()
    dbs.read(str(report))
    actual, expected = dbs.netlist().top_circuit(), dbs.reference.top_circuit()
    assert actual.name == expected.name == TOP
    assert not list(actual.each_subcircuit()) and not list(expected.each_subcircuit())
    unit = float(Frame().inputs.dbu_nm)
    layout_spice, physical_ports, layout_models = spice(actual, ports, unit)
    reference_spice, _, reference_models = spice(expected, ports, unit)
    (work/'layout.spice').write_text(layout_spice)
    (work/'reference.spice').write_text(reference_spice)

    binary = executable('netgen')
    probe = subprocess.run([binary, '-batch'], input='', capture_output=True, text=True, timeout=30,
                           check=True)
    version = re.search(r'^Netgen\s+(\d+\.\d+\.\d+)\s+compiled\b', probe.stdout+probe.stderr, re.M)
    assert version, 'Netgen identity is missing'
    check_version(version[1], validate_manifest()['tools']['netgen']['version'])
    setup = ['property default']
    # Preserve every extracted device. Only thin-oxide MOS drain/source and
    # the poly resistor endpoints are interchangeable in the contracts.
    for number, models in enumerate((layout_models, reference_models), 1):
        for model in sorted(models):
            selector = f'"-circuit{number} {model}"'
            setup.append(f'property {selector} parallel disable')
            if model.startswith(('nfet_core_', 'pfet_core_')):
                setup.append(f'permute {selector} drain source')
            elif model.startswith('res_poly_'):
                setup.extend((f'property {selector} series disable', f'permute {selector} end_a end_b'))
    (work/'setup.tcl').write_text('\n'.join(setup)+'\n')
    native = 'netgen.rpt'
    result = subprocess.run([binary, '-batch', 'lvs', f'layout.spice {TOP}', f'reference.spice {TOP}',
                             'setup.tcl', native], cwd=work, capture_output=True, text=True, timeout=30)
    (work/'netgen.log').write_text(result.stdout+result.stderr)
    assert (result.returncode == 0 and not result.stderr.strip()
            and not re.search(r'^Error(?:\s|:)', result.stdout, re.M)), f'Netgen failed, see {work.name}'
    parsed = zpdk45_lvs.read_netgen_report((work/native).read_bytes(), TOP, native=True,
                                          expect_ordered=True)
    devices = sum(1 for _ in actual.each_device())
    reference_devices = sum(1 for _ in expected.each_device())
    assert parsed['layout_mos'] == devices+len(physical_ports)
    assert parsed['reference_mos'] == reference_devices+len(ports)
    return dict(matches=exact == 0 and parsed['matches'], netgen_match=parsed['matches'],
                extraction_match=exact == 0,
                devices=devices, reference_devices=reference_devices,
                nets=sum(1 for _ in actual.each_net()), pins=physical_ports, netgen=version[1])


def audit_ring(gds, manifest):
    """Prove every ring seam and that the four drawn rails stay distinct."""
    import klayout.db as db

    frame = Frame()
    layout = db.Layout()
    layout.read(str(gds))
    top = layout.cell(TOP)
    top.flatten(True)
    drawing, _, component, root = metal_components(layout, top, frame)
    _, slots = plan(frame.pitch)
    seams = check_tracks(drawing[RAIL_METAL], slots, frame)
    rails = {}
    for rec in manifest['placements']:
        for port, anchors in rec['pins'].items():
            pin = f"{rec['instance']}.{port}"
            wire = manifest['nets'][pin]
            if wire in RAILS:
                for layer, x, y in anchors:
                    cluster = root(component(layer, db.Point(x, y)))
                    assert rails.setdefault(wire, cluster) == cluster, f'Open {wire} at {pin}'
    assert set(rails) == RAILS and len(set(rails.values())) == 4, 'Bank rails are shorted'
    return seams


def refused(work, pdk, description, label, diagnostic):
    try:
        build(work, pdk, description, label)
    except ValueError as error:
        assert diagnostic in str(error), f'{label}: unexpected refusal: {error}'
    else:
        raise AssertionError(f'{label}: assembler accepted fault')
    assert not (work/label).exists(), f'{label}: assembler emitted geometry'


def description_controls(work, pdk, description):
    missing = deepcopy(description)
    breaker, = [pad for pad in missing['pads'] if pad['cell'] == 'IO_BREAK_CORE_IO']
    # Fill the vacated pitch with a CORE supply pad to make the two banks
    # abut directly at a complete seam.
    breaker.update(instance='unbroken_supply', cell='IO_VDDC')
    refused(work, pdk, missing, 'missing-breaker',
            'Bank continuity violation between unbroken_supply and input')

    direct = deepcopy(description)
    direct['shifters'] = [shift for shift in direct['shifters'] if shift['cell'] != 'IO_UP']
    for net in direct['nets']:
        if net['name'] in RAILS:
            net['pins'] = [pin for pin in net['pins'] if not pin.startswith('up.')]
            net['paths'] = [path for path in net['paths'] if not path['to'].startswith('up.')]
    core, io = (next(net for net in direct['nets'] if net['name'] == name)
                for name in ('OUT_CORE', 'OUT_IO'))
    core['pins'] = ['inv.Y', 'output.DATA_IO']
    before, after = core['paths'][0]['points'][:3], io['paths'][0]['points'][-2:]
    core['paths'][0].update(to='output.DATA_IO', points=[*before, [after[0][0], before[-1][1]], *after])
    direct['nets'].remove(io)
    refused(work, pdk, direct, 'unshifted', 'unshifted CORE to IO signal tie')

    crossed = deepcopy(description)
    core_supply = next(net for net in crossed['nets'] if net['name'] == 'VDDC')
    path = next(path for path in core_supply['paths'] if path['to'] == 'up.VDDC')
    # Lower the metal5 trunk so the metal6 leg crosses the IO_VDDIO landing.
    for waypoint in path['points'][2:4]:
        waypoint[1] = 110000
    refused(work, pdk, crossed, 'crossed-pad-landing',
            'Two nets VDDC and VDDIO on one point of metal6 at (651200, 111860)')


def layout_control(source, target, manifest, fault):
    import klayout.db as db

    frame = Frame()
    layout = db.Layout()
    layout.read(str(source))
    top = layout.cell(TOP)

    def drawing(layer):
        spec = frame.inputs.layers[layer]
        return top.shapes(layout.layer(spec['gds_layer'], spec['purposes']['drawing']))

    if fault == 'short':
        breaker, = [rec for rec in manifest['placements'] if rec['cell'] == 'IO_BREAK_CORE_IO']
        gap = segmented.breaker_gap(frame)
        grid = int(frame.inputs.grid)
        left = (frame.pitch - gap)//(2*grid)*grid
        y = frame.rail_y['VDD']
        orientation = ROTATIONS.index(breaker['orientation'])
        transform = db.Trans(orientation, False, *breaker['origin'])
        bridge = db.Box(left-grid, y, left+gap+grid, y+frame.rail_width)
        drawing(RAIL_METAL).insert(bridge.transformed(transform))
    else:
        layer = 'metal6' if fault == 'spacing' else 'metal5'
        axis = int(fault == 'spacing')
        left, bottom, right, top_edge = max(
            (box for metal, box in manifest['routes']['OUT_IO'] if metal == layer),
            key=lambda box: box[axis+2]-box[axis],
        )
        shapes = drawing(layer)
        if fault == 'spacing':
            grid = int(frame.inputs.grid)
            gap = frame.rule_dbu('space', layer) - grid
            start = (3*bottom+top_edge)//(4*grid)*grid
            end = (bottom+3*top_edge)//(4*grid)*grid
            shapes.insert(db.Box(right+gap, start, right+gap+right-left, end))
        elif fault == 'open':
            box = db.Box(left, bottom, right, top_edge)
            segment, = [shape for shape in shapes.each() if shape.is_box() and shape.box == box]
            segment.delete()
        else:
            raise ValueError(f'Unrecognized layout control {fault}')
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(target), options)


def run(work):
    pdk, description = fixture(work)
    chip = build(work, pdk, description)
    gds = chip/'top.gds'
    manifest = json.loads((chip/'placement.json').read_text())
    reference = work/'reference.cdl'
    write_reference(reference)
    deck, rules = zpdk45_drc.deck(work)
    drc = run_drc(gds, work/'chip.lyrdb', deck, rules)
    assert not drc, f'Whole-die DRC found {drc}'
    lvs_result = run_lvs(gds, reference, work/'positive')
    assert lvs_result['matches'], 'Whole-die LVS mismatch'
    assert lvs_result['devices'] == lvs_result['reference_devices'] > 0
    seams = audit_ring(gds, manifest)

    description_controls(work, pdk, description)
    controls = dict.fromkeys(('missing_breaker', 'unshifted', 'crossed_pad_landing'), 'assembler refusal')
    for fault in ('short', 'spacing', 'open'):
        altered = work/(fault+'.gds')
        layout_control(gds, altered, manifest, fault)
        if fault == 'spacing':
            violations = run_drc(altered, work/'spacing.lyrdb', deck, rules)
            assert violations.get('METAL6.2', 0) > 0, f'Missing metal6 spacing marker: {violations}'
            controls[fault] = violations
        else:
            result = run_lvs(altered, reference, work/fault)
            assert not result['netgen_match'], f'Netgen accepted {fault}'
            assert result['devices'] == lvs_result['devices'], f'{fault} changed device inventory'
            if fault == 'short':
                assert result['pins']['VDDC'] == result['pins']['VDDIO'], 'Supply bridge missed the rails'
                assert result['nets'] == lvs_result['nets'] - 1
            if fault == 'open':
                assert result['nets'] == lvs_result['nets'] + 1, 'Signal cut did not open one net'
            controls[fault] = 'Netgen mismatch'
    return dict(status='pass', die_um=[round(v*manifest['dbu_um'], 6) for v in manifest['die_dbu']],
                perimeter_cells=len(description['pads']), pads=len(manifest['ports']),
                shifters=len(description['shifters']), core_blocks=len(description['blocks']),
                devices=lvs_result['devices'], nets=lvs_result['nets'], rail_seams=seams,
                drc_violations=sum(drc.values()), lvs_match=lvs_result['matches'],
                controls=controls, netgen=lvs_result['netgen'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=BUILD/'banked-ring/result.json')
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(prefix='run-', dir=args.out.parent))
    result = run(work)
    write_json(args.out, result)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
