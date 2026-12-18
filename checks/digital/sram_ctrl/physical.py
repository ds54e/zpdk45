# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Route and physically check the fixed 8-by-2 SRAM controller prototype."""
import argparse
from collections import Counter
from contextlib import redirect_stdout
from decimal import Decimal, DecimalException
from functools import cache
from hashlib import sha256
import json
from math import ceil, isfinite
from pathlib import Path
from shutil import copy2, copytree
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, job_budget, write_json
from checks.digital.paths.routed_rc import Model, read_geometry
from checks.digital.sram_ctrl import functional
from checks.liberty.sram_clock_views import validate_rating
from checks.sram.abstract.check import check as check_abstract, read_lef
from checks.sram.core.family import connectivity as sram_devices
from checks.sram.core.reference import reference_cdl
from examples.digital.sram_ctrl.binding import EXAMPLE, INSTANCE, TOP, render_top, roles
from generators.digital.flow import scripts
from generators.digital.flow.physical import (
    check_placements, inventory, load_master, placement_rows, terminal_boxes)
from generators.digital.flow.run import Runner, run as flow, sha
from generators.digital.flow.validate import MACRO_SCRIPTS, macro_clock, macro_plan
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.parse import parse
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.platform.choices import ROUTE_VIA_PREFIX
from generators.digital.stdcells.gds import encode as encode_cell
from generators.digital.stdcells.generate import SRAM_CLOCK_PROTOTYPE as DRIVER, build as build_cell
from generators.digital.stdcells.lef import generate as cell_lef
from generators.digital.stdcells.verilog import render as render_cells
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import flatten
from generators.pcells.tapvia import Inputs
from generators.pex.coefficients import Environment, section
from generators.sram.contract import resolve_member
from generators.sram.core.layout import Core, OUTLINE_LAYER
from generators.sram.core.schematic import write_cdl
from generators.sram.lef import extract_wiring, generate as macro_lef, metal_vias
from generators.sram.verilog import write as write_models
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs

MASTER = 'ZPDK45_SRAM_8X2'
DRIVER_INSTANCE = 'sram_clock'
DRIVER_NET = 'sram_clk'
WIRE_LIMIT_FF = 4
DRIVER_RATING_FF = 32
SUPPLIES = ('VDD', 'VSS')
GEOMETRY_SCRIPT = ROOT / 'checks/digital/paths/route_geometry.tcl'

# Pin-charge maxima in fF from the routed 8x2 core's nominal RC network.
# Measured with ngspice 44.2 using the SRAM timing sweep's capacitance cases.
# Both edges at TT, SS and FF at 20 ps, plus 2 and 160 ps for CLK and
# 160 ps at FF for the other inputs.
NATIVE_PIN_MAX_FF = {
    'CLK': 27.411043972915806,
    'CS': 2.4510078712917807,
    'WE': 2.437320242386369,
    'A[0]': 2.6820686487729346,
    'A[1]': 2.648828814350832,
    'A[2]': 2.644136187683732,
    'DIN[0]': 2.939828986465728,
    'DIN[1]': 2.9386546886052094,
}
SHELL_CAP_FLOOR_FF = {'CLK': 27.41, 'CS': 2.43, 'WE': 2.66, 'A': 2.66, 'DIN': 2.92}
# Round up in 0.01 fF increments and enforce the minimum allocations.
SHELL_PIN_CAP_FF = {pin: max(ceil(100 * ff) / 100, SHELL_CAP_FLOOR_FF[pin.split('[', 1)[0]])
                    for pin, ff in NATIVE_PIN_MAX_FF.items()}
# The routed SPEF and switching checks use the rounded shell load.
MACRO_CLK_FF = SHELL_PIN_CAP_FF['CLK']


def reject_if(failed, message, error=ValueError):
    """Raise `error(message)` when `failed` is true."""
    if failed:
        raise error(message)


def pin_bindings(contract):
    logical_nets = {'clock': DRIVER_NET, 'select': 'macro_request', 'write_enable': 'macro_write_enable',
                    'word_address': 'macro_address', 'write_data': 'macro_write_data',
                    'read_data': 'macro_read_data', 'primary_power': 'VDD', 'primary_ground': 'VSS'}
    return {pin: logical_nets[role] + pin[len(port['name']):] for role, port in roles(contract).items()
            for pin in contract.port_bits[port['name']]}


def shell_capacitance(pin):
    return f'capacitance : {SHELL_PIN_CAP_FF[pin] / 1000:.5f};'


def macro_liberty(contract, mode, header):
    # Preserve unit and slew conventions from the qualified driver's header.
    header = header[:header.index('  lu_table_template')].split('\n', 2)[2]
    prefix = f'/* physical_route_only: no SRAM delay or constraint tables. */\nlibrary (route_sram_{mode}) {{\n'
    ports = contract.data['ports_in_order']
    widths = sorted({port['width'] for port in ports if port['width'] > 1})
    text = [prefix + header]
    for width in widths:
        text.append(f'  type (bus{width}) {{ base_type : array; data_type : bit; '
                    f'bit_width : {width}; bit_from : {width - 1}; bit_to : 0; downto : true; }}')
    text.append(f'  cell ({contract.data["master"]}) {{')
    text.append('    dont_use : true;')
    for port in ports:
        name, role, width = port['name'], port['role'], port['width']
        direction = f'direction : {port["direction"]};'
        if role in ('primary_ground', 'primary_power'):
            text.append(f'    pg_pin ({name}) {{ pg_type : {role}; voltage_name : "{name}"; }}')
        elif width > 1 and port['direction'] == 'input':
            text.append(f'    bus ({name}) {{ bus_type : bus{width}; {direction}')
            for bit in contract.port_bits[name]:
                text.append(f'      pin ("{bit}") {{ {direction} {shell_capacitance(bit)} }}')
            text.append('    }')
        elif width > 1:
            text.append(f'    bus ({name}) {{ bus_type : bus{width}; {direction} }}')
        else:
            clock = 'clock : true; ' if role == 'clock' else ''
            cap = shell_capacitance(name) if port['direction'] == 'input' else ''
            text.append(f'    pin ({name}) {{ {direction} {clock}{cap} }}')
    return '\n'.join([*text, '  }', '}', ''])


def check_shell_pin_caps(text, contract):
    """Read the actual Liberty pin loads and bound the native measurements."""
    lib = parse(text)
    cell, = lib.children('cell')
    if cell.args != (MASTER,) or lib.attrs.get('capacitive_load_unit') != ('1', 'pf'):
        raise ValueError('Expected the 8x2 SRAM shell with capacitance in pF')

    expected = {('bus' if port['width'] > 1 else 'pin', (port['name'],))
                for port in contract.data['ports_in_order'] if port['direction'] == 'input'}
    inputs = [group for group in cell.groups if group.attrs.get('direction') == 'input']
    if len(inputs) != len(expected) or {(group.name, group.args) for group in inputs} != expected:
        raise ValueError('Shell input ports differ from the 8x2 SRAM contract')

    caps = {}
    for group in inputs:
        name, = group.args
        members = group.children('pin') if group.name == 'bus' else [group]
        if [pin.args for pin in members] != [(bit,) for bit in contract.port_bits[name]]:
            raise ValueError(f'{name}: shell input pins differ from the contract')
        for pin in members:
            bit, = pin.args
            try:
                ff = float(Decimal(pin.attrs['capacitance']) * 1000)
            except (DecimalException, KeyError, TypeError, ValueError):
                raise ValueError(f'{bit}: missing or invalid shell capacitance') from None
            native = NATIVE_PIN_MAX_FF[bit]
            if pin.attrs.get('direction') != 'input' or not isfinite(ff) or ff <= 0:
                raise ValueError(f'{bit}: expected a positive shell input capacitance')
            if ff < native:
                raise ValueError(f'{bit}: shell capacitance {ff:g} fF is below native {native:g} fF')
            if ff < SHELL_CAP_FLOOR_FF[name]:
                raise ValueError(f'{bit}: shell capacitance {ff:g} fF is below its minimum allocation')
            caps[bit] = ff
    if caps.keys() != NATIVE_PIN_MAX_FF.keys():
        raise ValueError('Shell input pins differ from the native capacitance inventory')
    if caps['CLK'] + WIRE_LIMIT_FF >= DRIVER_RATING_FF:
        raise ValueError('SRAM shell clock capacitance plus allocated wiring exceeds the driver budget')
    return caps


def master_views(root, master):
    return {kind: root / kind / f'{master}.{ext}'
            for kind, ext in (('gds', 'gds'), ('lef', 'lef'), ('cdl', 'cdl'), ('verilog', 'v'))}


def qualified_driver(clock_driver, base):
    qualified = clock_driver / 'qualification.json'
    reject_if(not qualified.is_file(), 'Supply the qualified CLKBUF_X4 handoff with --clock-driver')
    receipt = json.loads(qualified.read_text())
    if (receipt['master'] != DRIVER or receipt['wire_ff'] != WIRE_LIMIT_FF
            or {row['corner'] for row in receipt['observations']} != CORNERS.keys()
            or any(row['design']['violations'] for row in receipt['observations'])):
        raise ValueError('Clock driver qualification differs from the allocated envelope')
    if any(base.get(Path('libs.ref/zpdk45_std/liberty') / name) != digest
           for name, digest in receipt['base_liberty_sha256'].items()):
        raise ValueError('Clock driver was qualified against a different standard-cell kit')
    physical = clock_driver / 'physical'
    physical_receipt = physical / 'result.json'
    if sha(physical_receipt) != receipt['evidence_sha256']['physical/result.json']:
        raise ValueError('Clock driver physical evidence differs from qualification')
    source = master_views(physical / 'pdk/libs.ref/zpdk45_std', DRIVER)
    # Regenerate the standalone views with the same cell generators as qualification.
    driver = build_cell(DRIVER)
    views = {'gds': encode_cell(driver), 'lef': cell_lef((driver,)).encode()}
    for kind, expected in views.items():
        if not source[kind].is_file() or source[kind].read_bytes() != expected:
            raise ValueError(f'Clock driver {kind.upper()} differs from the qualified generated view')
    cdl = source['cdl'].read_bytes()
    if sha256(cdl).hexdigest() != json.loads(physical_receipt.read_text())['netlist_sha256']:
        raise ValueError('Clock driver CDL differs from qualification')
    return receipt, views | {'cdl': cdl}


def overlay(pdk, out, clock_driver, contract):
    kit = out / 'pdk'
    base = {path.relative_to(pdk): sha(path) for path in sorted(pdk.rglob('*')) if path.is_file()}
    receipt, qualified_views = qualified_driver(clock_driver, base)
    copytree(pdk, kit)
    macro_views = master_views(kit / contract.data['library'], MASTER)
    driver_views = master_views(kit / 'libs.ref/zpdk45_sram_clock', DRIVER)
    for path in (*macro_views.values(), *driver_views.values()):
        if path.exists():
            raise ValueError(f'Overlay would overwrite an installed view: {path.name}')
        path.parent.mkdir(parents=True, exist_ok=True)
    Core(contract).write_gds(macro_views['gds'])
    write_cdl(macro_views['cdl'], contract)
    macro_views['lef'].write_text(macro_lef(macro_views['gds'], outline_layer=OUTLINE_LAYER, contract=contract))
    (kit / contract.data['library'] / 'macro.json').write_bytes(contract.raw)
    write_models(macro_views['verilog'].parent, contract)
    blackbox = macro_views['verilog'].with_name(f'{MASTER}_blackbox.v')
    check_abstract(macro_views['gds'], macro_views['lef'], macro_views['cdl'],
                   outline_layer=OUTLINE_LAYER, contract=contract, verilog_paths=(macro_views['verilog'], blackbox))

    for kind, data in qualified_views.items():
        driver_views[kind].write_bytes(data)
    driver_views['verilog'].write_text(render_cells((DRIVER,)))
    copy2(clock_driver / 'qualification.json', driver_views['verilog'].parents[1] / 'qualification.json')

    plan = dict(instance=INSTANCE, master=MASTER, driver=DRIVER, driver_instance=DRIVER_INSTANCE,
                driver_net=DRIVER_NET, clock_pin=roles(contract)['clock']['name'], top_clock='clk',
                pins=pin_bindings(contract), provenance='physical_route_only',
                gds_sha256={MASTER: sha(macro_views['gds']), DRIVER: sha256(qualified_views['gds']).hexdigest()},
                floorplan='floorplan.tcl', power_grid='power.tcl', tracks='tracks.tcl')
    for kind in ('gds', 'lef', 'cdl'):
        plan[kind] = [str(v[kind].relative_to(kit)) for v in (macro_views, driver_views)]
    plan['blackbox'] = [str(path.relative_to(kit)) for path in (blackbox, driver_views['verilog'])]
    for mode in ('min', 'max'):
        for corner, (_, _, tag) in CORNERS.items():
            name = f'zpdk45_clock_driver__{tag}__{mode}.lib'
            source = clock_driver / 'liberty' / name
            text = source.read_text()
            if sha(source) != receipt['candidates'][name] or validate_rating(text) != DRIVER_RATING_FF:
                raise ValueError(f'Clock driver Liberty digest or rating differs: {name}')
            driver_lib = driver_views['verilog'].parents[1] / 'liberty' / name
            driver_lib.parent.mkdir(exist_ok=True)
            copy2(source, driver_lib)
            if corner == 'tt':
                macro_lib = macro_views['verilog'].parents[1] / 'liberty' / f'route_sram_{mode}.lib'
                macro_lib.parent.mkdir(exist_ok=True)
                macro_lib.write_text(macro_liberty(contract, mode, text))
                plan[f'liberty_{mode}'] = [str(path.relative_to(kit)) for path in (macro_lib, driver_lib)]
    if any(sha(kit / path) != digest or sha(pdk / path) != digest for path, digest in base.items()):
        raise ValueError('Overlay changed the selected installed kit')
    views = {str(path.relative_to(kit)): sha(path) for path in sorted(kit.rglob('*'))
             if path.is_file() and path.relative_to(kit) not in base}
    write_json(out / 'views.json', dict(provenance='physical_route_only', installed_files=len(base), sha256=views))
    for key in MACRO_SCRIPTS:
        copy2(EXAMPLE / plan[key], out / plan[key])
    manifest = out / 'macro-flow.json'
    write_json(manifest, plan)
    return kit, manifest, macro_views, driver_views


def read_drawing(path, top):
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    roots = layout.top_cells()
    if len(roots) != 1 or roots[0].name != top:
        raise ValueError(f'Expected only {top} at the top of the GDS')
    return layout, roots[0]


def save_drawing(layout, top, path):
    import klayout.db as db

    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    options.select_cell(top.cell_index())
    layout.write(str(path), options)


def installed_decks(pdk):
    """Bind the kit to the deck bytes generated by the supported DRC and LVS commands."""
    with TemporaryDirectory(prefix='zpdk45-ctrl-decks-') as directory:
        work = Path(directory)
        drc_deck, doc = drc.deck(work)
        lvs_deck = lvs.deck(work)
        sources = (drc_deck, lvs_deck, lvs_deck.with_name('zpdk45.lvs'), lvs_deck.with_name('zpdk45_reference.py'))
        digests = {}
        for source in sources:
            relative = source.relative_to(work)
            path = pdk / relative
            if not path.is_file():
                raise ValueError(f'Missing installed verification source: {relative}')
            expected = source.read_bytes()
            if path.read_bytes() != expected:
                raise ValueError(f'Installed verification source differs from rendered bytes: {relative}')
            digests[relative.as_posix()] = sha256(expected).hexdigest()
    return doc, digests


def drc_result(directory, gds, top, doc):
    report = directory / 'drc.lyrdb'
    with (directory / 'drc.log').open('w') as log, redirect_stdout(log):
        status = drc.run(gds, report, executable('klayout'), top)
    counts, warnings = drc.report_counts(report, doc)
    categories = len(ET.parse(report).findall('./categories/category'))
    density = sum(counts[rule] for rule in warnings if rule.startswith('PRJ.DENSITY.'))
    remaining = {rule: count for rule, count in counts.items()
                 if rule not in warnings or not rule.startswith('PRJ.DENSITY.')}
    return dict(status=status, categories=categories, density=density,
                non_density=sum(remaining.values()), markers=dict(counts))


def mixed_lvs(directory, gds, reference, top, kit):
    import klayout.db as db

    report = directory / 'compare.lvsdb'
    with (directory / 'lvs.log').open('w') as log, redirect_stdout(log):
        status = lvs.run_mixed(gds, reference, report, executable('klayout'), top, kit=kit)
    database = db.LayoutVsSchematic()
    database.read(str(report))
    physical = database.netlist().top_circuit()
    schematic = database.reference.top_circuit()

    def mos_counts(circuit):
        counts = Counter()
        for device in circuit.each_device():
            counts[device.device_class().name] += int(device.parameter('M'))
        return dict(counts)

    return status, database, dict(
        physical_devices=dict(Counter(device.device_class().name for device in physical.each_device())),
        reference_devices=dict(Counter(device.device_class().name for device in schematic.each_device())),
        physical_mos_with_multiplicity=mos_counts(physical), reference_mos_with_multiplicity=mos_counts(schematic),
        physical_pins=sorted(pin.name() for pin in physical.each_pin()),
        reference_pins=sorted(pin.name() for pin in schematic.each_pin()))


def check_expanded_lvs(status, devices, reference, kit, ports, *, leaf_mos=0):
    fields = ('devices', 'mos_with_multiplicity', 'pins')
    mos = devices.get('physical_mos_with_multiplicity')
    if (status != 0 or not isinstance(mos, dict)
            or any(type(count) is not int or count <= 0 for count in mos.values())
            or any(not devices.get(f'physical_{field}')
                   or devices[f'physical_{field}'] != devices.get(f'reference_{field}') for field in fields)):
        raise ValueError('Expanded controller LVS did not match')

    expanded, _ = flatten(reference.read_text(), TOP, kit=kit)
    expected_mos = sum(line.startswith('M') for line in expanded.splitlines())
    actual_mos = sum(mos.values())
    if expected_mos <= leaf_mos or actual_mos != expected_mos:
        raise ValueError('Expanded controller LVS MOS count differs from the intended circuit '
                         f'({actual_mos}/{expected_mos})')
    if not {name for name, _, _ in ports} <= set(devices['physical_pins']):
        raise ValueError('Expanded controller LVS is missing routed top ports')
    return actual_mos


def qualify_leaf(out, kit, contract, macro_views, doc):
    out.mkdir()
    gds = macro_views['gds']
    drc_report = drc_result(out, gds, MASTER, doc)
    reject_if(drc_report['status'] or drc_report['non_density'], 'SRAM master DRC has non-density markers')
    independent = out / 'independent.cdl'
    independent.write_text(reference_cdl(MASTER))
    results = {}
    for name, reference in (('staged', macro_views['cdl']), ('independent', independent)):
        case = out / name
        case.mkdir()
        status, database, counts = mixed_lvs(case, gds, reference, MASTER, kit)
        if status != 0 or not set(contract.terminals) <= set(counts['physical_pins']):
            raise ValueError(f'SRAM master LVS mismatch against the {name} reference')
        devices, wordlines, sense = sram_devices(database, contract.data['words'], contract.data['bits_per_word'])
        results[name] = dict(expanded_mos=devices, wordlines=wordlines, sense_pairs=sense,
                             reference_sha256=sha(reference), **counts)
    return dict(gds_sha256=sha(gds), ordered_terminals=contract.terminals, drc=drc_report, lvs=results)


def simulate(out, contract, harness, netlist, kit, macro_views, driver_views, *, power_pins):
    sources = (*netlist, kit / 'libs.ref/zpdk45_std/verilog/zpdk45_std.v', driver_views['verilog'])
    bench, period, expected, windows = harness
    result, _ = functional.replay(out, contract, macro_views['verilog'], sources, bench, (INSTANCE,),
                                  period, expected, windows, power_pins=power_pins)
    return result


def replay_design(out, route, top, kit, contract, macro_views, driver_views):
    out.mkdir()
    cycles, windows = functional.stimulus(contract)
    period = functional.clock_period_ps()
    expected = functional.expected_history(contract, cycles)
    bench = out / 'stimulus.v'
    bench.write_text(functional.bench_source(contract, cycles))
    harness = bench, period, expected, windows
    results = {}
    for name, sources, powered in (('rtl', (top, functional.CONTROLLER), False),
                                   ('mapped', (route / 'synth.v',), False), ('routed', (route / 'routed.v',), True)):
        results[name] = simulate(out / name, contract, harness, sources, kit,
                                 macro_views, driver_views, power_pins=powered)
    if any(result['history'] != results['rtl']['history'] for result in results.values()):
        raise ValueError('RTL, mapped and routed observations differ')
    return dict(edges=len(expected), operations=results['routed']['operations'],
                routed_trace_sha256=sha(out / 'routed/trace.vcd'))


class HighClockLoad(Model):
    @cache
    def cap_per_nm(self, layer, width):
        """Close return planes and two minimum-space wires switching opposite."""
        lower = self.below[layer]
        upper = next((metal for metal, below in self.below.items() if below == layer), 'open')
        geometry = self.mapping[f'{layer}/{lower}/{upper}']
        env = Environment(**self.environments[geometry['key']]['environment'])
        side = geometry['minimum_width']
        inputs = Inputs()
        spacing = float(inputs.rule(layer.upper()+'.2') * inputs.dbu_nm)
        solution = section(env, (side, width, side), spacing=spacing)
        left, center, right = (solution.terminals.index(f'wire{i}') for i in range(3))
        row = solution.matrix_F_per_m[center]
        return (row[center] - row[left] - row[right]) * 1e6


def clock_load(units, nets, macro_clk_ff):
    branch = nets[DRIVER_NET]
    if set(branch.pins) != {f'{INSTANCE}/CLK', f'{DRIVER_INSTANCE}/Y'}:
        raise ValueError('Clock-route geometry differs from the dedicated branch')
    nominal_model = Model(units)
    high_model = HighClockLoad(units)
    _, nominal = nominal_model.extract(DRIVER_NET, branch)
    _, high = high_model.extract(DRIVER_NET, branch)
    # Include landing metal even where it overlaps a modeled centerline.
    landings_ff = 0
    for via in branch.vias:
        for layer, kind, left, bottom, right, top in via.boxes:
            if kind == 'ROUTING':
                width, length = sorted(((right-left)*high_model.nm, (top-bottom)*high_model.nm))
                landings_ff += high_model.cap_per_nm(layer, width) * length
    wire = high['cap_ff'] + landings_ff
    load = wire + macro_clk_ff
    if not 0 < wire <= WIRE_LIMIT_FF or load >= DRIVER_RATING_FF:
        raise ValueError(f'SRAM clock load {load:.3f} fF with {wire:.3f} fF wiring exceeds its allocation')
    return dict(nominal=nominal, high_wire_ff=wire, conservative_landings_ff=landings_ff,
                sram_pin_ff=macro_clk_ff, high_load_ff=load, wire_limit_ff=WIRE_LIMIT_FF,
                driver_rating_ff=DRIVER_RATING_FF)


def layer_index(layout, inputs, name):
    layer = inputs.layers[name]
    return layout.layer(layer['gds_layer'], layer['purposes']['drawing'])


def metal_connectivity(layout, top, pins, ports, boxes):
    """Probe actual merged metal components, without joining nets by text."""
    import klayout.db as db

    inputs = Inputs()
    vias = metal_vias(inputs.stack)
    layers = {name: db.Region(top.begin_shapes_rec(layer_index(layout, inputs, name))).merged()
              for name in {name for triple in vias for name in triple}}
    extract = extract_wiring(top.name, layout.dbu, layers, vias)

    def components(rectangles):
        ids = set()
        for layer, (x0, y0, x1, y1) in rectangles:
            net = extract.probe_net(layers[layer], db.Point((x0+x1)//2, (y0+y1)//2))
            if net is not None:
                ids.add(net.cluster_id)
        return ids

    supplies, supply_components, signals = {}, {}, {}
    for pin, net in pins[INSTANCE].items():
        access = components(boxes[INSTANCE, pin])
        if pin in SUPPLIES:
            points = [(layer, box) for port, layer, box in ports if port == net]
            grid = components(points)
            supply_components[pin] = access | grid
            supplies[pin] = len(grid) == 1 and bool(access) and access == grid
        else:
            endpoints = [components(boxes[name, term]) for name, terminals in pins.items()
                         for term, wire in terminals.items() if wire == net and name != INSTANCE]
            signals[pin] = len(access) == 1 and bool(endpoints) and all(access & other for other in endpoints)
    vdd, vss = SUPPLIES
    supply_short = bool(supply_components[vdd] & supply_components[vss])
    if supply_short:
        supplies = dict.fromkeys(SUPPLIES, False)
    return dict(supplies=supplies, supply_short=supply_short, signals=signals)


def macro_access(contract, kit, macro_views, gds, route, cells, boxes, units):
    layout, top = read_drawing(gds, TOP)
    placements = placement_rows(route / 'placements.tsv')
    library = kit / 'libs.ref/zpdk45_std/gds'
    fixed = {MASTER: macro_views['gds']}
    fixed[DRIVER] = kit / 'libs.ref/zpdk45_sram_clock/gds' / f'{DRIVER}.gds'
    source_layouts = {master: fixed.get(master, library / f'{master}.gds') for master in set(cells.values())}
    check_placements(layout, top, cells, placements, source_layouts, units * layout.dbu)
    abstract = read_lef(macro_views['lef'], units)
    _, _, dx, dy, left, bottom, right, upper = placements[INSTANCE]
    if ((left, bottom) != (dx-abstract.origin[0], dy-abstract.origin[1])
            or (right-left, upper-bottom) != abstract.size):
        raise ValueError('Routed SRAM outline or origin differs from the LEF')
    for pin in contract.terminals:
        expected = sorted((layer, (x0+dx, y0+dy, x1+dx, y1+dy))
                          for layer, rectangles in abstract.pins[pin].geometry.items()
                          for x0, y0, x1, y1 in rectangles)
        if sorted(boxes[INSTANCE, pin]) != expected:
            raise ValueError(f'Routed SRAM access differs from the LEF at {pin}')
    return layout, top


def swap_reference_bits(text, contract):
    port = roles(contract)['write_data']['name']
    first, second = contract.port_bits[port]
    master = contract.data['master']
    definition = next(line.split()[2:] for line in text.splitlines() if line.startswith(f'.subckt {master} '))
    left, right = 1 + definition.index(first), 1 + definition.index(second)
    head, circuit = text.rsplit(f'.subckt {TOP} ', 1)
    lines = circuit.splitlines()
    index, = (i for i, line in enumerate(lines) if line.endswith(' '+master))
    instance = lines[index].split()
    reject_if(instance[left] == instance[right], 'Data swap needs distinct CDL bindings')
    instance[left], instance[right] = instance[right], instance[left]
    lines[index] = ' '.join(instance)
    return f'{head}.subckt {TOP} ' + '\n'.join(lines) + '\n'


def fault_layout(gds, target, edit):
    layout, top = read_drawing(gds, TOP)
    evidence = edit(layout, top)
    save_drawing(layout, top, target)
    return evidence


def cut_metal(layout, top, layer, window):
    import klayout.db as db

    index = layer_index(layout, Inputs(), layer)
    removed = 0
    for shape in list(top.shapes(index).each_overlapping(window)):
        if not (shape.is_box() or shape.is_polygon() or shape.is_path()):
            continue
        polygon = db.Region(shape.polygon)
        overlap = polygon & db.Region(window)
        if not overlap.is_empty():
            top.shapes(index).insert(polygon - overlap)
            removed += overlap.area()
            shape.delete()
    if not removed:
        raise ValueError(f'Fault window severs no routed {layer} metal: {window}')
    return removed


def remove_pg_feed(layout, top, boxes):
    import klayout.db as db

    layer, (x0, y0, x1, _) = boxes[INSTANCE, 'VDD'][0]
    width = x1-x0
    window = db.Box(x0, y0-3*width, x1, y0-2*width)
    return dict(pin='VDD', layer=layer, window=str(window), removed_dbu2=cut_metal(layout, top, layer, window))


def short_pg_feeds(layout, top, boxes):
    import klayout.db as db

    (layer, a), (other_layer, b) = (boxes[INSTANCE, supply][0] for supply in SUPPLIES)
    bottom, upper = max(a[1], b[1]), min(a[3], b[3])
    if layer != other_layer or bottom >= upper or max(a[0], b[0]) <= min(a[2], b[2]):
        raise ValueError('Power short control needs separate, facing supply accesses on one layer')
    left, right = sorted(((a[0]+a[2])//2, (b[0]+b[2])//2))
    bridge = db.Box(left, bottom, right, upper)
    top.shapes(layer_index(layout, Inputs(), layer)).insert(bridge)
    return dict(layer=layer, bridge=str(bridge))


def lead_gap(segments, layer, rect):
    """Select a cross-section of the routed lead just outside the pin box."""
    import klayout.db as db

    grid = int(Inputs().grid)
    for metal, width, x0, y0, x1, y1 in segments:
        if metal != layer:
            continue
        vertical = x0 == x1
        fixed, start, end = (x0, y0, y1) if vertical else (y0, x0, x1)
        low, high = (rect[1], rect[3]) if vertical else (rect[0], rect[2])
        side_low, side_high = (rect[0], rect[2]) if vertical else (rect[1], rect[3])
        if not side_low <= fixed <= side_high:
            continue
        inside, outside = (start, end) if low <= start <= high else (end, start)
        if not low <= inside <= high or low <= outside <= high:
            continue
        edge = low if outside < low else high
        center = ((edge + outside)//(2*grid))*grid
        if min(abs(center-edge), abs(center-outside)) <= 2*grid:
            continue
        side0, side1 = fixed-width//2-grid, fixed+width//2+grid
        return (db.Box(side0, center-grid, side1, center+grid) if vertical
                else db.Box(center-grid, side0, center+grid, side1))
    return None


def open_macro_input(layout, top, boxes, pins, geometry, contract):
    import klayout.db as db

    _, nets = read_geometry(geometry.read_text())
    inputs = Inputs()
    for role in ('word_address', 'write_data', 'select', 'write_enable'):
        for pin in contract.port_bits[roles(contract)[role]['name']]:
            layer, rect = boxes[INSTANCE, pin][0]
            pin_box = db.Box(*rect)
            route = nets[pins[INSTANCE][pin]]
            cuts = []
            for via in route.vias:
                if layer not in (via.lower, via.upper):
                    continue
                for name, kind, *box in via.boxes:
                    local = db.Box(*box).moved(db.Vector(via.x, via.y))
                    if kind == 'CUT' and pin_box.overlaps(local):
                        cuts.append((name, local))
            if len(cuts) != 1:
                gap = lead_gap(route.segments, layer, rect)
                if gap is not None:
                    return dict(pin=pin, layer=layer, window=str(gap),
                                removed_dbu2=cut_metal(layout, top, layer, gap))
                continue
            name, cut = cuts[0]
            for instance in list(top.each_inst()):
                if instance.cell.name.startswith(ROUTE_VIA_PREFIX) and instance.bbox().overlaps(cut):
                    instance.flatten(1)
            layer_id = layer_index(layout, inputs, name)
            matches = [shape for shape in top.shapes(layer_id).each_overlapping(cut) if shape.bbox() == cut]
            if len(matches) != 1:
                raise ValueError(f'Expected sole routed {name} cut at {pin}')
            matches[0].delete()
            return dict(pin=pin, layer=name, box=str(cut), removed_cuts=1)
    raise ValueError('No input with an isolated routed cut or lead for the open control')


def spacing_fault(layout, top):
    import klayout.db as db

    inputs = Inputs()
    width = int(inputs.value('width', 'metal1'))
    spacing = int(inputs.value('space', 'metal1'))
    grid = int(inputs.grid)
    gap = (spacing//(2*grid))*grid
    layer = layer_index(layout, inputs, 'metal1')
    x, y = 20*width, 20*width
    rectangles = (db.Box(x, y, x+2*width, y+16*width), db.Box(x+2*width+gap, y, x+4*width+gap, y+16*width))
    occupied = db.Region(top.begin_shapes_rec(layer))
    if any(not (occupied & db.Region(box.enlarged(spacing))).is_empty() for box in rectangles):
        raise ValueError('Spacing control must be isolated from the good route')
    for box in rectangles:
        top.shapes(layer).insert(box)
    return dict(rule='METAL1.2', actual_space_nm=gap*layout.dbu*1000)


def require_rejection(action, message):
    try:
        action()
    except ValueError as error:
        if message not in str(error):
            raise
        return str(error)
    raise ValueError(f'Fault escaped its expected rejection: {message}')


def master_faults(out, driver_gds, macro_digest):
    import klayout.db as db

    empty = db.Layout()
    cell = empty.create_cell(MASTER)
    save_drawing(empty, cell, out / 'empty.gds')
    copy2(driver_gds, out / 'substituted.gds')
    layout, top = read_drawing(driver_gds, DRIVER)
    top.name = MASTER
    save_drawing(layout, top, out / 'renamed.gds')
    return {name: require_rejection(lambda: load_master(out / f'{name}.gds', MASTER, macro_digest), reason)
            for name, reason in (('absent', 'Missing GDS master'), ('empty', 'Empty GDS master'),
                                 ('substituted', 'Substituted GDS master'), ('renamed', 'drawing digest differs'))}


def bypass_driver(out, route, macro, kit, jobs):
    liberty = read(kit / LIBERTY_PATH).path('tt')
    runner = Runner(out, [route / 'routed.odb'], jobs)
    script = scripts.setup(kit, liberty, None, route / 'routed.odb', macro) + '''
set block [ord::get_db_block]
set sram [$block findInst sram]
$sram setDoNotTouch 0
set input [$sram findITerm CLK]
[$input getNet] setDoNotTouch 0
$input disconnect
$input connect [$block findNet clk]
write_db bypassed.odb
''' + scripts.INVENTORY
    runner.openroad('bypass', script, executable('openroad'), outputs=['bypassed.odb', 'inventory.tsv'])
    cells, pins, ports, _ = inventory(out / 'inventory.tsv')
    reject_if(pins[INSTANCE]['CLK'] != 'clk', 'Bypass control did not connect the SRAM to the top clock')
    return require_rejection(lambda: macro_clock(cells, pins, macro, ports), 'exactly one sink')


def controls(out, route, gds, reference, kit, macro, contract, driver_views, doc, geometry, pins, ports, boxes):
    out.mkdir()
    results = {}
    for case in ('open-input', 'spacing', 'open-power', 'shorted-power', 'swapped-data', 'invalid-master',
                 'bypassed-driver'):
        (out / case).mkdir()
    def layout_fault(name, filename, edit):
        """Write one faulted layout and probe its merged metal."""
        fault = out / name / filename
        results[name] = fault_layout(gds, fault, edit)
        layout, top = read_drawing(fault, TOP)
        return fault, metal_connectivity(layout, top, pins, ports, boxes)

    case = out / 'open-input'
    fault, disconnected = layout_fault(
        'open-input', 'open.gds', lambda layout, top: open_macro_input(layout, top, boxes, pins, geometry, contract))
    if ({pin for pin, connected in disconnected['signals'].items() if not connected}
            != {results['open-input']['pin']} or not all(disconnected['supplies'].values())):
        raise ValueError('Open-input control did not isolate exactly the selected macro terminal')
    status, _, _ = mixed_lvs(case, fault, reference, TOP, kit)
    reject_if(status != 1, 'Severed SRAM input escaped mixed LVS')
    results['open-input']['lvs'] = 'mismatch'

    case = out / 'spacing'
    fault = case / 'spacing.gds'
    results['spacing'] = fault_layout(gds, fault, spacing_fault)
    result = drc_result(case, fault, TOP, doc)
    if result['status'] != 1 or result['markers'].get(results['spacing']['rule'], 0) < 1:
        raise ValueError('Injected routing spacing fault did not fire METAL1.2')
    results['spacing']['drc'] = result

    _, connectivity = layout_fault('open-power', 'open.gds', lambda layout, top: remove_pg_feed(layout, top, boxes))
    if connectivity['supplies'] != {'VDD': False, 'VSS': True}:
        raise ValueError('Severed macro VDD feed escaped the physical connectivity check')
    results['open-power']['connectivity'] = connectivity['supplies']

    _, connectivity = layout_fault('shorted-power', 'shorted.gds',
                                   lambda layout, top: short_pg_feeds(layout, top, boxes))
    if not connectivity['supply_short'] or any(connectivity['supplies'].values()):
        raise ValueError('Shorted macro supplies escaped the physical connectivity check')
    results['shorted-power']['connectivity'] = connectivity

    case = out / 'swapped-data'
    swapped = case / 'swapped.cdl'
    swapped.write_text(swap_reference_bits(reference.read_text(), contract))
    status, _, _ = mixed_lvs(case, gds, swapped, TOP, kit)
    reject_if(status != 1, 'Swapped reference data bits escaped mixed LVS')
    results['swapped-data'] = 'mismatch'
    results['invalid-master'] = master_faults(out / 'invalid-master', driver_views['gds'],
                                             macro['gds_sha256'][MASTER])
    results['bypassed-driver'] = bypass_driver(out / 'bypassed-driver', route, macro, kit, job_budget())
    return results


def run(pdk, out, clock_driver):
    pdk, out, clock_driver = (p.resolve() for p in (pdk, out, clock_driver))
    reject_if(out.exists() and any(out.iterdir()), 'Output directory must be empty')
    if out == pdk or pdk in out.parents or out in pdk.parents:
        raise ValueError('The overlay output must be separate from the installed kit')
    doc, decks = installed_decks(pdk)
    out.mkdir(parents=True, exist_ok=True)
    contract = resolve_member(MASTER)
    kit, plan, macro_views, driver_views = overlay(pdk, out, clock_driver, contract)
    macro = macro_plan(plan, kit)
    shell_caps = {mode: check_shell_pin_caps(macro[f'liberty_{mode}'][0].read_text(), contract)
                  for mode in ('min', 'max')}
    top = out / 'top.v'
    top.write_text(render_top(contract, clock_driver=DRIVER))
    runner = flow(TOP, (top, functional.CONTROLLER), functional.SDC, out / 'route', kit, job_budget(),
                  macro_manifest=plan)
    route = runner.out
    gds, reference = route / 'merged.gds', route / 'intended.cdl'
    liberty = read(kit / LIBERTY_PATH).path('tt')
    runner.openroad('route-geometry', scripts.setup(kit, liberty, None, 'routed.odb', macro) +
                    GEOMETRY_SCRIPT.read_text(), executable('openroad'), inputs=[GEOMETRY_SCRIPT],
                    outputs=['geometry.tsv'])
    geometry = route / 'geometry.tsv'
    units, nets = read_geometry(geometry.read_text())
    clock = clock_load(units, nets, max(caps['CLK'] for caps in shell_caps.values()))
    route_summary = json.loads((route / 'physical.json').read_text())
    route_summary.update(detailed_route_violations=0, antenna_violations=0, regular_nets=len(nets),
                         regular_vias=sum(len(net.vias) for net in nets.values()),
                         regular_wire_um=sum(abs(x1-x0) + abs(y1-y0) for net in nets.values()
                                             for _, _, x0, y0, x1, y1 in net.segments) / units)
    cells, pins, ports, counts = inventory(route / 'inventory.tsv')
    boxes = terminal_boxes(route / 'terminal-boxes.tsv')
    layout, merged_top = macro_access(contract, kit, macro_views, gds, route, cells, boxes, counts['UNITS'])
    grid = metal_connectivity(layout, merged_top, pins, ports, boxes)
    if not all(grid['supplies'].values()) or not all(grid['signals'].values()):
        raise ValueError(f'Merged SRAM connectivity failed: {grid}')
    print('Merged SRAM signals and supplies: connected, with separate supply grids', flush=True)

    leaf = qualify_leaf(out / 'leaf', kit, contract, macro_views, doc)
    replay = replay_design(out / 'simulation', route, top, kit, contract, macro_views, driver_views)
    nominal = out / 'nominal'
    nominal.mkdir()
    reports = drc_result(nominal, gds, TOP, doc)
    reject_if(reports['status'] or reports['non_density'], 'Merged controller has non-density DRC markers')
    status, _, devices = mixed_lvs(nominal, gds, reference, TOP, kit)
    actual_mos = check_expanded_lvs(status, devices, reference, kit, ports,
                                    leaf_mos=leaf['lvs']['independent']['expanded_mos'])
    print(f'Merged DRC and expanded LVS: {actual_mos} MOS', flush=True)
    good = [gds, reference, geometry, route / 'pin-map.json', route / 'routed.odb',
            route / 'routed.def', route / 'routed.v', route / 'routed.cdl']
    identities = {path.name: sha(path) for path in good}
    faults = controls(out / 'faults', route, gds, reference, kit, macro, contract,
                      driver_views, doc, geometry, pins, ports, boxes)
    reject_if(any(sha(path) != identities[path.name] for path in good), 'Fault controls changed the good design')
    restored = out / 'restored'
    restored.mkdir()
    if mixed_lvs(restored, gds, reference, TOP, kit)[0] or drc_result(restored, gds, TOP, doc)['status']:
        raise ValueError('Original design failed after the fault controls')
    write_json(out / 'result.json', dict(
        status='pass', provenance='physical_route_only', sram=MASTER, driver=DRIVER,
        contract_sha256=contract.sha256, digest=identities, verification_sources_sha256=decks, leaf=leaf, drc=reports,
        expanded_lvs=devices, physical_power_and_access=grid, clock_branch=clock, shell_pin_capacitances_ff=shell_caps,
        simulation=replay, controls=faults, route=route_summary))
    print('SRAM controller physical checks passed', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdk', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--clock-driver', type=Path, default=ROOT / 'build/clock-driver',
                        help='qualified CLKBUF_X4 views and qualification receipt')
    args = parser.parse_args(argv)
    run(args.pdk, args.out, args.clock_driver)


if __name__ == '__main__':
    main()
