# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check saved pad and shifter routing, wire extraction, and settled behavior."""
from collections import Counter
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import CheckFailure, ROOT, main, write_json
from checks.io.active import extracted, reference_cards
from checks.io.active_electrical import pad_points
from checks.io import shifter_dc
from checks.models.thkox import bench
from checks.pex import netlist_oracle
from checks.pex.io.oracle import reachable, reject_constant
from env.lock import load_lock
from generators.io import active
from generators.io.catalog import BANKS, Bank
from generators.io.frame import Frame
from generators.io.shifters import device_line, inverter
from generators.klayout import netlist_ref
from generators.klayout.manifest import executable, validate_manifest
from generators.pcells import via_stack
from generators.pex import extract, thkox
from generators.symbols.generate import all_contracts
from tools.zpdk45_lvs import POLYRES_NOTICE


KIT = ROOT/'build/pdk'
TOOL_LVS = ROOT/'tools/zpdk45_lvs.py'
TOOL_PEX = ROOT/'tools/zpdk45_pex.py'
TOOL_DRC = ROOT/'tools/zpdk45_drc.py'
CORNERS = ('min', 'typ', 'max')
SHIFTER_PINS = ('VSSC', 'VDDC', 'VSSIO', 'VDDIO', 'A', 'Y')
PINS = {'IO_UP': SHIFTER_PINS, 'IO_DOWN': SHIFTER_PINS,
        'IO_BIDIR_IO': ('VSSIO', 'VDDIO', 'PAD', 'A', 'OE', 'Y'),
        'IO_OUT_IO': ('VSSIO', 'VDDIO', 'PAD', 'A'), 'IO_IN_IO': ('VSSIO', 'VDDIO', 'PAD', 'Y')}
INVENTORY = {'IO_UP': (10, 0, 0), 'IO_DOWN': (3, 1, 0), 'IO_BIDIR_IO': (22, 8, 2),
             'IO_OUT_IO': (6, 0, 2), 'IO_IN_IO': (4, 0, 2)}
# Project values for this check, at the established nominal supply and temperature.
DC_DELTA_V = 0.005
RELEASE_DELTA_V = 0.001
RELEASE_LOAD_OHM = 10_000
SUPPLY_LIMIT_OHM = {'VSSIO': 10, 'VDDIO': 15}
CLAMP_RAIL_LIMIT_OHM = {'VSSIO': 15, 'VDDIO': 15}
EXTENSION_NM = 20_000
SENSITIVITY_LOAD_F = 100e-15
SENSITIVITY_DRIVER_OHM = 50
SENSITIVITY_R_BAND = 0.05
SENSITIVITY_DELAY_BAND = 0.05
SENSITIVITY_MIN_DELTA_F = 0.1e-15
SENSITIVITY_MIN_DELTA_S = 1e-12


def command(tool, log, args, status=0):
    result = subprocess.run([sys.executable, str(tool), *map(str, args)], capture_output=True, text=True,
                            timeout=1800, env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
                                               'PDK_ROOT': str(KIT.parent), 'PDK': KIT.name})
    log.write_text(result.stdout + result.stderr)
    assert result.returncode == status, f'{log.name}: exit {result.returncode}, expected {status}'
    return result


def run_lvs(gds, cdl, name, report, *, status=0, prototype=True):
    args = ['--layout', gds, '--cell', name, '--routed-netlist', cdl, '--report', report]
    if prototype:
        args.append('--routed-io-prototype')
    result = command(TOOL_LVS, report.with_suffix('.lvs.log'), args, status)
    if status != 2:
        assert report.is_file() and ('LVS: match' if status == 0 else 'LVS: mismatch') in result.stdout
    return result


def assignments(name):
    return {net: BANKS[bank].rails[0]
            for net, bank in (active.CIRCUITS | active.PADS)[name].domains.items()}


def run_pex(gds, cdl, name, output, selector, store, *, prototype=True, status=0):
    args = ['--layout', gds, '--cell', name, '--netlist', cdl, '--rc-corner', selector,
            '--output', output, '--section-store', store]
    fields = assignments(name)
    if prototype:
        args.append('--routed-io-prototype')
        for net, target in fields.items():
            if net != target:
                args.extend(('--field-reference', f'{net}={target}'))
    result = command(TOOL_PEX, output.with_suffix('.pex.log'), args, status)
    if status != 0:
        assert not output.exists(), 'A refusal published a deck'
        return None
    stderr = result.stderr
    notice = POLYRES_NOTICE + '\n'
    while stderr.startswith(notice):
        stderr = stderr[len(notice):]
    report = json.loads(stderr, parse_constant=reject_constant)
    if not isinstance(report, dict):
        raise ValueError('Expected a JSON object in the PEX report')
    assert report['rc_corner'] == selector and report['stack_corner'] == {
        'min': 'low', 'typ': 'typ', 'max': 'high'}[selector]
    assert report['layout_sha256'] == thkox.digest(gds) and report['reference_sha256'] == thkox.digest(cdl)
    assert report['pins'] == list(PINS[name]) and report['field_references'] == fields
    assert report['junction_capacitor_count'] == 0 and report['sections'] > 0
    return report


def inventory(spec):
    models = Counter(d['device'] for d in spec['devices'])
    return (sum(n for model, n in models.items() if model.startswith(('nfet_', 'pfet_'))),
            models['res_poly'], models['dio_np'] + models['dio_pn'])


@dataclass(frozen=True)
class Deck:
    text: str
    resistance: list
    capacitance: list
    terminals: dict


def audit_deck(text, name, schematic):
    pins = tuple(next(line.split()[2:] for line in text.splitlines() if line.startswith('.subckt ')))
    assert pins == PINS[name], f'{name}: ordered ports changed'
    resistance = netlist_oracle.elements(text, 'R')
    capacitance = netlist_oracle.elements(text, 'C')
    if not resistance or not capacitance:
        raise ValueError('Missing positive wire resistance or capacitance')
    nets = {net for net, in schematic['expected_nets']}
    aliases = {}
    for net in nets:
        component = reachable(resistance, net)
        assert not (component & aliases.keys()), f'{name}: extracted wire shorted two named nets'
        aliases.update(dict.fromkeys(component, net))
    parts = [entry[0].lower() for entry in (*resistance, *capacitance)]
    assert len(set(parts)) == len(parts), f'{name}: duplicate wire elements'
    assert all(a in aliases and b in aliases and a != b for _, a, b, _ in resistance)
    assert all(a in nets and b in nets and a != b for _, a, b, _ in capacitance)
    assert len({frozenset((a, b)) for _, a, b, _ in capacitance}) == len(capacitance)

    devices_only = '\n'.join(line for line in text.splitlines() if line[:1] not in ('R', 'C'))
    actual, ignored = netlist_ref.parse(devices_only, name)
    expected = {'X_' + d['name']: d for d in schematic['devices']}
    assert not ignored and inventory(actual) == INVENTORY[name]
    assert set(expected) == {d['name'] for d in actual['devices']}
    terminals = {}
    for device in actual['devices']:
        target = expected[device['name']]
        assert device['device'] == target['device'] and device['parameters'] == target['parameters']
        assert {role: aliases[net] for role, net in device['terminals'].items()} == target['terminals']
        terminals[target['name']] = device['terminals']
    return Deck(text, resistance, capacitance, terminals)


def direct(deck, node):
    return math.fsum(value for _, a, b, value in deck.capacitance if node in (a, b))


def check_rail_resistance(name, deck, devices, limits):
    paths = {rail: [] for rail in limits}
    for device, terminal in devices:
        rail = device['terminals'][terminal]
        label = device['name']
        ohms = netlist_oracle.resistance(deck.text, rail, deck.terminals[label][terminal])
        paths[rail].append((ohms, label, terminal))

    measurements, errors = {}, []
    for rail, limit in limits.items():
        ohms, label, terminal = max(paths[rail])
        measurements[rail] = dict(device=label, resistance_ohm=ohms)
        if not 0 < ohms <= limit:
            errors.append(f'{name} {label}.{terminal} to {rail}: {ohms:.9g} ohm, '
                          f'expected above 0 and at most {limit:g} ohm')
    return measurements, errors


def check_supply_resistance(name, deck, schematic):
    """Measure each MOS source against its schematic rail in the extracted network."""
    sources = ((device, 'S') for device in schematic['devices']
               if device['device'].startswith(('nfet_', 'pfet_')))
    return check_rail_resistance(name, deck, sources, SUPPLY_LIMIT_OHM)


def check_clamp_rail_resistance(name, deck, schematic):
    """Measure the rail-side terminal of each clamp in the extracted network."""
    clamp_terminals = ((device, terminal) for device in schematic['devices']
                       if device['device'] in ('dio_np', 'dio_pn')
                       for terminal, net in device['terminals'].items() if net != 'PAD')
    return check_rail_resistance(name, deck, clamp_terminals, CLAMP_RAIL_LIMIT_OHM)


def check_corners(name, decks):
    def sums(deck):
        return tuple(math.fsum(row[3] for row in values) for values in (deck.resistance, deck.capacitance))

    totals = {corner: sums(deck) for corner, deck in decks.items()}
    assert all(lo < typ < hi for lo, typ, hi in zip(*(totals[corner] for corner in CORNERS))), name
    output = 'PAD' if name in ('IO_BIDIR_IO', 'IO_OUT_IO') else 'Y'
    return {corner: dict(wire_resistor_sum_ohm=r, wire_capacitance_sum_F=c,
                         output_capacitance_F=direct(decks[corner], output))
            for corner, (r, c) in totals.items()}


def layout_editor(source, target, edit):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(source))
    top = layout.top_cell()
    frame = Frame()

    def shapes(layer, purpose='drawing'):
        spec = frame.inputs.layers[layer]
        return top.shapes(layout.layer(spec['gds_layer'], spec['purposes'][purpose]))

    def label(name):
        (shape,) = (shape for shape in shapes('metal1', 'label').each() if shape.text.string == name)
        return shape

    result = edit(db, frame, shapes, label)
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(target), options)
    return result


def bridge_well_rail(db, frame, shapes, label):
    del label
    # Use metal4 to cross the two intervening tracks without joining them.
    # The metal3 tracks are the tapped VDDC and VDDIO rails in the saved shifter.
    u = frame.dbu
    x = u(4100)
    tracks = (u(5100), u(6400))
    stack = {rect.layer: rect for rect in via_stack(bottom='metal1', top=4, rows=1, columns=1)}
    layers = ('metal3', 'via3', 'metal4')
    metal3, cut, metal4 = (stack[frame.inputs.layers[name]['gds_layer']] for name in layers)
    cx, cy = (metal3.x1+metal3.x2)//2, (metal3.y1+metal3.y2)//2
    for y in tracks:
        assert any(shape.box.contains(db.Point(x, y)) for shape in shapes('metal3').each())
        for layer, rect in zip(layers, (metal3, cut, metal4), strict=True):
            shapes(layer).insert(db.Box(rect.x1-cx+x, rect.y1-cy+y, rect.x2-cx+x, rect.y2-cy+y))
    shapes('metal4').insert(db.Box(metal4.x1-cx+x, tracks[0]+metal4.y1-cy,
                                   metal4.x2-cx+x, tracks[1]+metal4.y2-cy))


def open_output(db, frame, shapes, label):
    x = label('Y').text.x
    point = db.Point(x, frame.dbu(700))
    (via,) = (shape for shape in shapes('via1').each() if shape.box.contains(point))
    via.delete()


def extend_output(db, frame, shapes, label):
    pin = label('Y')
    text = pin.text
    point = db.Point(text.x, text.y)
    (wire,) = (shape for shape in shapes('metal1').each() if shape.box.contains(point) and shape.box.bottom == 0)
    (pin_box,) = (shape for shape in shapes('metal1', 'pin').each() if shape.box.contains(point))
    extension = frame.dbu(EXTENSION_NM)
    for shape in (wire, pin_box):
        box = shape.box
        shape.box = db.Box(box.left, box.bottom-extension, box.right, box.top)
    text.y -= extension
    pin.text = text
    return wire.box.width() * float(frame.inputs.dbu_nm)


def layout_net_names(report):
    import klayout.db as db

    database = db.LayoutVsSchematic()
    database.read(str(report))
    return {net.name for net in database.netlist().top_circuit().each_net()}


def lvs_controls(work, gds, cdl):
    name = 'IO_UP'
    reports = {}
    for label, edit in (('well-rail-short', bridge_well_rail), ('missing-output-via', open_output)):
        fault = work/f'{label}.gds'
        layout_editor(gds, fault, edit)
        reports[label] = work/f'{label}.lvsdb'
        run_lvs(fault, cdl, name, reports[label], status=1)
    joined = layout_net_names(reports['well-rail-short'])
    assert any(set(net.split(',')) == {'VDDC', 'VDDIO'} for net in joined), joined
    actual, reference = extracted(reports['missing-output-via'])
    assert (not any('Y' in row[1:] for row in actual)
            and any('Y' in row[1:] for row in reference)), 'Opening the output did not detach its devices'
    original = cdl.read_text()
    wrong_class = work/'changed-oxide.cdl'
    wrong_class.write_text(original.replace(' nfet_thkox ', ' nfet_core ', 1))
    report = work/'changed-oxide.lvsdb'
    run_lvs(gds, wrong_class, name, report, status=1)
    actual, reference = extracted(report)
    assert [difference[0] for difference in (actual-reference).elements()] == ['nfet_thkox']
    assert [difference[0] for difference in (reference-actual).elements()] == ['nfet_core']
    swapped = work/'exchanged-thick-terminals.cdl'
    changed, count = re.subn(r'(?m)^(M7) (LATCH_BAR) (INPUT_TRUE) (VSSIO) VSSIO ',
                             r'\1 \4 \3 \2 VSSIO ', original)
    assert count == 1
    swapped.write_text(changed)
    run_lvs(gds, swapped, name, work/'exchanged-thick-terminals.lvsdb', status=1)
    return {'IO and core power joined': True, 'output disconnected': True,
            'changed oxide class': True, 'thick drain and source exchanged': True}


def simulate_dc(tool, directory, text, name, drive, wanted, seed, contracts):
    pins = PINS[name]
    domains = (active.CIRCUITS | active.PADS)[name].domains
    banks = {domains[pin] for pin in pins}
    supplies = []
    for bank in sorted(banks, key=lambda bank: bank.value):
        local = BANKS[bank]
        ret, power = local.rails
        supplies.extend((f'V_{ret} {ret} 0 0', f'V_{power} {power} {ret} {local.nominal_supply_v:g}'))
    vectors = [f'v({pin.lower()})' for pin in wanted]
    sources, loads = [], []
    for net, fraction in drive.items():
        local = BANKS[domains[net]]
        if net == 'PAD':
            sources.extend((f'V_pad external {local.rails[0]} {local.nominal_supply_v*fraction:g}',
                            f'R_external external PAD {RELEASE_LOAD_OHM}'))
            vectors.append('v(pad)')
        else:
            sources.append(f'V_{net} {net} {local.rails[0]} {local.nominal_supply_v*fraction:g}')
    for pin in wanted:
        loads.extend(device_line(device, contracts, root=KIT)
                     for device in inverter(f'Load{pin}', pin, f'LOAD_{pin}', domains[pin]))
    options = '.options reltol=1e-7 abstol=1e-18 vntol=1e-9'
    if name in active.PADS:
        # The pad decks include clamp junctions and extra wire nodes.
        options += ' itl1=500 pivrel=1e-5'
    lines = ['Settled IO comparison',
             *(f'.lib "{KIT/"libs.tech/ngspice"/model}" {section}' for model, section in shifter_dc.LIBRARIES),
             text, f'Xdut {" ".join(pins)} {name}', *supplies, *sources, *loads, '.temp 27',
             options]
    if seed is not None:
        lines.append(f'.nodeset v(y)={seed:g} v(xdut.latch_bar)={BANKS[Bank.IO].nominal_supply_v-seed:g}')
    lines.extend(('.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17', 'op',
                  'wrdata op.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', ''))
    code, log = bench.execute(tool, directory, '\n'.join(lines))
    if bench.convergence(code, log, ['op'], required=['op'])['verdict'] != 'PASS':
        return None, [f'{directory.name}: no settled DC solution']
    values, = bench.data(directory, 'op', vectors, 1)
    point = dict(zip(vectors, values, strict=True))
    errors = []
    for pin, high in wanted.items():
        supply = BANKS[domains[pin]].nominal_supply_v
        level = point[f'v({pin.lower()})']
        correct = level >= shifter_dc.VOH*supply if high else level <= shifter_dc.VOL*supply
        if not correct:
            errors.append(f'{directory.name}: {pin} missed the logic level at {level:.9g} V')
    if name == 'IO_BIDIR_IO' and 'PAD' in drive:
        volts = drive['PAD'] * BANKS[Bank.IO].nominal_supply_v
        if abs(point['v(pad)'] - volts) > RELEASE_DELTA_V:
            errors.append(f'{directory.name}: disabled PAD did not release')
    return point, errors


def settled(work, tool, name, spice, deck, cdl):
    # The independent CDL includes the two clamp calls. Add them to the
    # generated guarded schematic so both decks use the shipped diode models.
    clamps = [line for line in cdl.splitlines() if re.search(r'\bdio_(np|pn)\b', line)]
    spice = spice.replace(f'.ends {name}', '\n'.join((*clamps, f'.ends {name}')))
    if name in active.PADS:
        points = ((drive, wanted, None) for drive, wanted in pad_points(name))
    else:
        seeds = (0, BANKS[Bank.IO].nominal_supply_v) if name == 'IO_UP' else (None,)
        points = (({'A': value}, {'Y': value >= 0.8}, seed)
                  for value in shifter_dc.FRACTIONS for seed in seeds)
    contracts = all_contracts(KIT)
    rows, errors = [], []
    for index, (drive, wanted, seed) in enumerate(points):
        (a, a_errors), (b, b_errors) = [
            simulate_dc(tool, work/f'{name}-{index}-{label}', text, name, drive, wanted, seed, contracts)
            for label, text in (('schematic', spice), ('extracted', deck.text))]
        errors.extend((*a_errors, *b_errors))
        delta = max(abs(a[pin] - b[pin]) for pin in a) if a is not None and b is not None else None
        if delta is not None and delta > DC_DELTA_V:
            errors.append(f'{name} point {index}: schematic-to-extracted delta {delta:.9g} V exceeds {DC_DELTA_V:g} V')
        rows.append(dict(drive=drive, seed_V=seed, schematic_V=a, extracted_V=b, max_delta_V=delta))
    return rows, errors


def wire_delay(work, tool, name, deck):
    drain = deck.terminals['M6']['D']
    component = reachable(deck.resistance, 'Y')
    resistance = netlist_oracle.resistance(deck.text, 'Y', drain)
    capacitance = direct(deck, 'Y')
    transfer = ['Linear IO output wire',
                f'V_step source 0 PULSE(0 1 10p 0.1p 0.1p 1n 2n)',
                f'R_driver source {drain} {SENSITIVITY_DRIVER_OHM}',
                f'C_load Y 0 {SENSITIVITY_LOAD_F:.17g}', f'C_wire Y 0 {capacitance:.17g}',
                *(' '.join(map(str, row)) for row in deck.resistance if row[1] in component),
                '.tran 0.05p 100p',
                '.meas tran delay TRIG v(source) VAL=0.5 RISE=1 TARG v(Y) VAL=0.5 RISE=1',
                '.end', '']
    status, log = bench.execute(tool, work/name, '\n'.join(transfer))
    match = re.search(r'(?m)^delay\s*=\s*(\S+)', log)
    assert status == 0 and match is not None, (name, 'unmeasured wire delay')
    delay = float(match[1])
    expected = math.log(2) * (SENSITIVITY_DRIVER_OHM + resistance) * (SENSITIVITY_LOAD_F + capacitance)
    assert math.isclose(delay, expected, rel_tol=SENSITIVITY_DELAY_BAND), (name, delay, expected)
    return dict(resistance_ohm=resistance, capacitance_F=capacitance, delay_s=delay)


def sensitivity(work, tool, gds, cdl, short, spec, store):
    name = 'IO_UP'
    changed = work/'lengthened.gds'
    width = layout_editor(gds, changed, extend_output)
    command(TOOL_DRC, work/'lengthened-drc.log',
            ['--layout', changed, '--top', name, '--report', work/'lengthened.lyrdb'])
    run_lvs(changed, cdl, name, work/'lengthened.lvsdb')
    spice = work/'lengthened.spice'
    run_pex(changed, cdl, name, spice, 'typ', store)
    long = audit_deck(spice.read_text(), name, spec)
    before, after = (wire_delay(work, tool, label, deck)
                     for label, deck in (('short-wire', short), ('long-wire', long)))
    expected_r = extract.technology()['layers']['metal1']['resistance'] * EXTENSION_NM / width
    observed_r = after['resistance_ohm'] - before['resistance_ohm']
    assert math.isclose(observed_r, expected_r, rel_tol=SENSITIVITY_R_BAND), (observed_r, expected_r)
    assert after['capacitance_F'] - before['capacitance_F'] >= SENSITIVITY_MIN_DELTA_F, (before, after)
    assert after['delay_s'] - before['delay_s'] >= SENSITIVITY_MIN_DELTA_S, (before, after)
    for kinds in ('R', 'C', 'RC'):
        stripped = '\n'.join(line for line in long.text.splitlines() if line[:1] not in tuple(kinds))
        try:
            audit_deck(stripped, name, spec)
        except ValueError as exc:
            assert 'Missing positive wire resistance or capacitance' in str(exc)
        else:
            raise AssertionError('Stripped wire elements escaped the parasitic presence check')
    return dict(short=before, long=after, added_length_nm=EXTENSION_NM, width_nm=width,
                expected_delta_ohm=expected_r, removal_refused=True)


def run(out):
    work = Path(mkdtemp(prefix='run-', dir=out))
    tool = executable('ngspice')
    pin = next(row['version'] for row in load_lock(ROOT/'env/tools.lock.json') if row['name'] == 'ngspice')
    assert re.search(r'\bngspice-' + re.escape(pin) + r'\b', subprocess.check_output([tool, '--version'], text=True))
    active.install(work)
    library = work/'libs.ref'/active.LIBRARY
    references = reference_cards()
    store = out/'sections'
    rows, files, errors = {}, {}, []
    for name in PINS:
        gds, cdl = library/'gds'/f'{name}.gds', work/f'{name}.cdl'
        cdl.write_text(references[name])
        spec, ignored = netlist_ref.parse(references[name], name)
        assert not ignored and inventory(spec) == INVENTORY[name]
        report = work/f'{name}.lvsdb'
        run_lvs(gds, cdl, name, report)
        actual, expected = extracted(report)
        assert actual == expected and sum(actual.values()) == sum(INVENTORY[name])
        assert set(PINS[name]) <= layout_net_names(report)
        run_lvs(gds, cdl, name, work/f'{name}-legacy.lvsdb', status=2, prototype=False)
        run_pex(gds, cdl, name, work/f'{name}-legacy.spice', 'typ', store, status=2, prototype=False)
        decks = {}
        for corner in CORNERS:
            output = work/f'{name}-{corner}.spice'
            summary = run_pex(gds, cdl, name, output, corner, store)
            deck = decks[corner] = audit_deck(output.read_text(), name, spec)
            assert deck.text.splitlines()[0].split()[5:] == [f'corner={corner}', 'temperature=27C', 'R=ohm', 'C=F']
            assert summary['resistor_count'] == len(deck.resistance) and summary['capacitor_count'] == len(deck.capacitance)
            caps = {frozenset((a, b)): value for _, a, b, value in deck.capacitance}
            field = summary['field_capacitance_F']
            assert {assignments(name)[net] for net in field} == set(PINS[name]) & {'VSSC', 'VSSIO'}
            assert all(0 < value <= caps[frozenset((net, assignments(name)[net]))] for net, value in field.items())
            if name in active.PADS:
                stack = {layer for layer in extract.technology()['layers'] if layer.startswith(('metal', 'via'))}
                assert set(summary['wire_layers']) == stack
                assert netlist_oracle.resistance(deck.text, 'PAD', deck.terminals['low']['K']) > 0
        schematic = (library/'spice'/f'{name}.spice').read_text()
        points, dc_errors = settled(work, tool, name, schematic, decks['typ'], references[name])
        errors.extend(dc_errors)
        rows[name] = dict(device_counts=INVENTORY[name], pins=PINS[name], fields=assignments(name),
                          corners=check_corners(name, decks), settled=points, dc_errors=dc_errors)
        if name in active.PADS:
            supply, supply_errors = check_supply_resistance(name, decks['typ'], spec)
            clamps, clamp_errors = check_clamp_rail_resistance(name, decks['typ'], spec)
            rows[name]['worst_supply_paths'] = supply
            rows[name]['worst_clamp_rail_paths'] = clamps
            errors.extend(supply_errors)
            errors.extend(clamp_errors)
        files[name] = gds, cdl, decks['typ'], spec
        write_json(work/'cells.json', rows)
    gds, cdl, short, spec = files['IO_UP']
    controls = lvs_controls(work, gds, cdl)
    controls['lengthened wire'] = sensitivity(work, tool, gds, cdl, short, spec, store)
    points = [point for row in rows.values() for point in row['settled']]
    deltas = [point['max_delta_V'] for point in points if point['max_delta_V'] is not None]
    counts = dict(cells=len(rows), extracted_decks=len(rows)*len(CORNERS),
                  dc_pairs_attempted=len(points), dc_pairs_settled=len(deltas),
                  dc_pairs_over_limit=sum(delta > DC_DELTA_V for delta in deltas),
                  controls=len(controls), legacy_refusals=2*len(rows))
    versions = dict(ngspice=pin, klayout=validate_manifest()['tools']['klayout']['version'])
    measurements = dict(cells=rows, negative_controls=controls)
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    raise SystemExit(main('io/routed_prototype', run))
