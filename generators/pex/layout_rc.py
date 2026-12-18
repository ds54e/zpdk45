# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract a wire RC deck from a verified flat user drawing."""
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
from types import FunctionType

from generators.klayout import release
from generators.pex import corners, extract, layout_ports, spice_writer
from generators.pex.rules import NETLIST_BYTE_LIMIT
from generators.pcells.mos import SVT_DEVICES


ROOT = Path(__file__).resolve().parents[2]
MODULE = 'generators/pex/layout_rc.py'
READERS = (MODULE, 'generators/pex/layout_ports.py', 'generators/pex/corners.py')
SOLVER = 'generators/pex/solve_layout.py'
SOLVER_INPUTS = (SOLVER, 'generators/pex/__init__.py', 'generators/pex/rules.py', 'generators/pex/capacitance.py',
                 'generators/pex/coefficients.py', 'generators/pex/field_solver.py', 'generators/pex/section_store.py',
                 'generators/pex/complete_memory.py', 'generators/pex/complete_order.py', 'checks/pex/qualification.py',
                 'checks/pex/coupling.py', 'checks/pex/stack_reference.py', 'checks/common.py',
                 # checks.common also imports models.fit when running inside the checkout's build/pdk.
                 'models/fit/__init__.py', 'env/python_requirement.py', 'generators/pex/qualification.json.gz')


def selected_corner(kit, selector, root=ROOT):
    """Verify the installed reader inputs and any bundled field solver against the checkout."""
    try:
        selected_release = release.kit_version(root/'tech')
        corner = corners._load_corner(selector, kit_root=kit, checkout_root=root,
                                      selected_version='.'.join(map(str, selected_release)))
        projection = release.Projection(root/'tech', selected=selected_release)
        for name, expected in projection.data.items():
            if release.read(kit/'tech'/name) != expected:
                raise ValueError(f'stale installed technology: tech/{name}')
        for device in sorted((*SVT_DEVICES, 'tap')):
            name = f'devices/{device}.json'
            if release.read(kit/name) != release.read(root/name):
                raise ValueError(f'stale installed device contract: {name}')
        if release.read(kit/'libs.tech/pex/rules.json') != release.read(root/'generators/pex/rules.json'):
            raise ValueError('stale installed extraction technology: libs.tech/pex/rules.json')
        for name in READERS:
            if name == MODULE and selected_release < (4, 0):
                expected = (root/name).read_bytes()
            elif name == 'generators/pex/layout_ports.py' and (4, 0) <= selected_release < (5, 5):
                from generators.pex.generate import layout_ports_bytes

                expected = layout_ports_bytes(selected_release, root=root)
            else:
                expected = release.installed_text(name, omitted=projection.omitted, root=root).encode()
            if (kit/name).read_bytes() != expected:
                raise ValueError(f'stale installed reader: {name}')
        if (kit/SOLVER).is_file():
            for name in SOLVER_INPUTS:
                if (kit/name).read_bytes() != (root/name).read_bytes():
                    raise ValueError(f'stale installed solver: {name}')
    except FileNotFoundError as exc:
        path = Path(exc.filename)
        name = path.relative_to(kit) if path.is_relative_to(kit) else path.name
        raise ValueError(f'missing extraction input {name}. Build the selected kit with make pdk.') from exc
    return corner


def extraction_paths(output, application, **inputs):
    """Validate saved inputs and locate the staging directory for atomic publication."""
    from tools.zpdk45_lvs import report_aliases_input

    inputs = {name: Path(path).resolve() for name, path in inputs.items()}
    output = Path(output).resolve()
    for name, path in inputs.items():
        if not path.is_file():
            raise ValueError(f'{name} input must be a regular file')
        if report_aliases_input(output, path):
            raise ValueError('output must differ from the saved inputs')
    app = Path(application).resolve()
    if not app.is_file():
        raise ValueError('set TOOLS_PREFIX or --klayout to the pinned application')
    ancestor = next((parent for parent in output.parents if parent.exists()), output.parent)
    if not ancestor.is_dir():
        raise ValueError('output parent must be a directory')
    return inputs, output, app, ancestor


def run(layout, cell, netlist, placements, output, application, section_limit,
        section_store, selector, *, timeout=None):
    """Verify a private snapshot and publish only a complete native output."""
    from tools.zpdk45_drc import run_tool
    from tools.zpdk45_lvs import selected_kit

    if type(section_limit) is not int or section_limit < 1:
        raise ValueError('--section-limit must be a positive integer')
    kit = (selected_kit() or ROOT/'build/pdk').resolve()
    corner = selected_corner(kit, selector)
    inputs, output, app, ancestor = extraction_paths(output, application, layout=layout, netlist=netlist,
                                                     placements=placements)

    with tempfile.TemporaryDirectory(prefix='zpdk45-layout-rc-', dir=ancestor) as directory:
        folder = Path(directory)
        saved = {name: folder/f'{name}{ext}' for name, ext in
                 (('layout', '.gds'), ('netlist', '.spice'), ('placements', '.json'))}
        for name, source in inputs.items():
            shutil.copyfile(source, saved[name])
        try:
            ports = layout_ports.read_layout_ports(*saved.values(), report=folder/'match.lvsdb',
                                                  root=kit, application=app, timeout=timeout)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        if ports.cell != cell:
            raise ValueError('--cell must exactly match the GDS top and schematic subcircuit')
        destination, report, error, request = (folder/name for name in
                                              ('rc.spice', 'report.json', 'error.json', 'request.json'))
        bindings = asdict(ports)
        bindings['dbu_nm'] = float(ports.dbu_nm)
        request.write_text(json.dumps(dict(
            mode='layout_rc', layout=str(saved['layout']), kit=str(kit), corner=corner.selector, ports=bindings,
            output=str(destination), error=str(error), report=str(report), section_limit=section_limit,
            section_store=str(Path(section_store).resolve()) if section_store else None)))
        env = {**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}
        result = run_tool([str(app), '-b', '-r', str(ROOT/'generators/pex/command.py'),
                                 '-rd', f'request={request}'], env=env, capture_output=True, text=True, timeout=timeout)
        if error.is_file():
            raise ValueError(json.loads(error.read_text())['error'].replace(str(folder), 'staged inputs'))
        result.check_returncode()
        if not destination.is_file() or not 0 < destination.stat().st_size < NETLIST_BYTE_LIMIT:
            raise ValueError('native extraction did not write a valid netlist')
        report_data = json.loads(report.read_text())
        if report_data.get('rc_corner') != corner.selector:
            raise ValueError('native extraction did not report the requested wire corner')
        report_text = json.dumps(report_data, sort_keys=True, allow_nan=False)
        output.parent.mkdir(parents=True, exist_ok=True)
        destination.replace(output)
    return report_text


def kit_technology(kit):
    """Bind the pinned mapper's layer and grid reads without changing its module globals."""
    if kit == extract.ROOT:
        return extract.technology()
    table = release.read(kit/'libs.tech/pex/rules.json')
    extract.check_consistency(table, extract.load_stack(kit/'tech/stack.json'))
    mapper = extract.technology
    local = FunctionType(mapper.__code__, {**mapper.__globals__, 'ROOT': kit})
    return local(table, kit_version=release.kit_version(kit/'tech'))


def scaled_technology(tech, corner, included=(*layout_ports.METALS, *layout_ports.VIAS)):
    """Apply sheet and cut factors before handing resistivity to KLayout."""
    factors = {'conductor': float(corner.metal_sheet_r_multiplier),
               'via': float(corner.via_r_per_cut_multiplier)}
    layers = {name: {**row, 'resistance': row['resistance'] * factors[row['type']]}
              for name, row in tech['layers'].items() if name in included}
    return {**tech, 'layers': layers}


def scale_capacitances(caps, corner):
    factor = float(corner.interconnect_c_multiplier)
    return [{**cap, 'farads': cap['farads'] * factor} for cap in caps]


def named_regions(geo, anchors, tech, *, vias=layout_ports.VIAS):
    """Separate the native metal regions by their verified label access ports."""
    pya = extract._pya()
    graph = pya.LayoutToNetlist('User layout RC', tech['dbu_nm'] / 1000)
    layers = {name: region.dup() for name, region in geo.items()}
    for name, region in layers.items():
        graph.register(region, name)
        graph.connect(region)
    for via in vias:
        if via in layers:
            cut = tech['layers'][via]
            for side in ('bottom', 'top'):
                graph.connect(layers[via], layers[cut[side]])
    graph.extract_netlist()
    graph.check_extraction_errors()
    circuit = graph.netlist().top_circuit()
    components = {net.cluster_id for net in circuit.each_net()} if circuit else set()
    seen = set()
    result = {}
    for name, port in anchors.items():
        native = graph.probe_net(layers[port['layer']], pya.Box(*port['rect']).center())
        if native is None or native.cluster_id in seen or native.cluster_id not in components:
            raise ValueError(f'cannot recover verified metal component for {name}')
        seen.add(native.cluster_id)
        regions = {layer_name: graph.shapes_of_net(native, region).merged()
                   for layer_name, region in layers.items()}
        # Materialize owned regions before the connectivity database is released.
        result[name] = {layer_name: pya.Region(list(region.each())) for layer_name, region in regions.items()
                        if not region.is_empty()}
    if seen != components:
        raise ValueError('native layout contains an unbound metal component')
    return result


def wire_ports(bindings):
    """Keep schematic instance keys distinct from terminal and net names."""
    pya = extract._pya()
    ports = {name: [spice_writer.Port('pin.' + name, **anchor)]
             for name, anchor in bindings['nets'].items()}
    for name, device in bindings['instances'].items():
        for terminal, anchor in device['terminals'].items():
            x0, y0, x1, y1 = anchor['rect']
            point = pya.Box(x0, y0, x1, y1).center()
            # A full-pad polygon port can change the square counting for a
            # different terminal on the same route. Use the smallest DBU
            # box centred at the landing that the polygon-port API can take.
            rect = (max(x0, point.x - 1), max(y0, point.y - 1),
                    min(x1, point.x + 1), min(y1, point.y + 1))
            net = anchor['net']
            ports[net].append(spice_writer.Port(f'{name}.{terminal}', net, anchor['layer'], rect))
    return ports


def header(corner):
    return (f'* ZPDK45 predictive wire RC corner={corner.selector} '
            f'temperature={corners.REFERENCE_TEMPERATURE_C}C R=ohm C=F')


def render(bindings, networks, caps, corner, kit, *, passive_models=()):
    """Serialize positive R and C and keep the guarded devices and pin order."""
    from generators.symbols.testbench import instance_line

    cell = bindings['cell']
    lines = [header(corner), '.subckt ' + ' '.join((cell, *bindings['pins']))]
    used = {name.casefold() for name in bindings['nets']}
    aliases = {}
    resistors = []
    for index, (net, (edges, ports)) in enumerate(networks.items()):
        anchor = ports['pin.' + net]
        names = {anchor: net}
        nodes = {node for a, b, _ in edges for node in (a, b)} | set(ports.values())
        for node in sorted(nodes - {anchor}):
            name = f'px{index}_{node}'
            while name.casefold() in used:
                name = 'p' + name
            names[node] = name
            used.add(name.casefold())
        aliases.update({key: names[node] for key, node in ports.items()})
        resistors.extend((names[a], names[b], value) for a, b, value in edges)
    contracts = release.device_contracts(kit)
    for name, device in bindings['instances'].items():
        terminals = {term: aliases[f'{name}.{term}'] for term in device['terminals']}
        model = device['device']
        if model in passive_models:
            order = [terminal['name'] for terminal in contracts[model]['terminals']]
            call = ' '.join(('X1', *(terminals[term] for term in order), model,
                             *(f'{key}={value}' for key, value in device['parameters'].items())))
        else:
            call = instance_line(contracts[model], device['parameters'], kit, terminals)
        lines.append(name + call[len('X1'):])
    lines.extend(f'R{k} {a} {b} {value:.17g}' for k, (a, b, value) in enumerate(resistors))
    lines.extend(spice_writer.capacitor_lines(caps))
    lines.extend((f'.ends {cell}', ''))
    return '\n'.join(lines)


def read_wires(job, kit, corner, metals):
    """Read verified core or IO port geometry and enforce the kit's width limits."""
    from generators.pex.coefficients import Coefficients

    bindings = job['ports']
    tech = scaled_technology(kit_technology(kit), corner)
    if bindings['dbu_nm'] != tech['dbu_nm']:
        raise ValueError('verified port DBU differs from the extraction technology')
    geo, _, _, rectangles = spice_writer.read_layout(job['layout'], tech, kit)
    widths = Coefficients(root=kit, section_limit=job['section_limit'])
    limits = {name: 512 * widths.environment(name)[0]['minimum_width']
              for name in ('poly', *metals)}
    mapping = spice_writer.layer_mapping(kit)
    for rect in rectangles:
        name, _ = mapping[rect.layer, rect.datatype]
        if name in limits and min(rect.x2 - rect.x1, rect.y2 - rect.y1) * tech['dbu_nm'] > limits[name]:
            raise ValueError(f'{name}: width beyond verified extrapolation range')
    nets = named_regions(geo, bindings['nets'], tech)
    return tech, nets, wire_ports(bindings), rectangles


def solve_field(kit, solve, *args):
    if (kit/SOLVER).is_file():
        return solve(*args)
    previous = {k: os.environ[k] for k in ('PYTHONPATH', 'PYTHONSAFEPATH') if k in os.environ}
    try:
        path = os.pathsep.join(filter(None, (str(ROOT), previous.get('PYTHONPATH'))))
        os.environ.update(PYTHONPATH=path, PYTHONSAFEPATH='1')
        return solve(*args)
    finally:
        os.environ.pop('PYTHONPATH', None)
        os.environ.pop('PYTHONSAFEPATH', None)
        os.environ.update(previous)


def solve_wires(job, kit, corner, tech, nets, ports, rectangles):
    bindings = job['ports']
    version = release.kit_version(kit/'tech')
    networks = {name: spice_writer.native_network(regions, ports[name], tech, kit_version=version)
                for name, regions in nets.items()}
    caps, report = solve_field(kit, spice_writer.field_capacitances,
        nets, tech, bindings['substrate'], kit, rectangles, job['section_limit'], job['section_store'])
    if widths_outside_range := [notice for notice in report['notices'] if 'width beyond' in notice]:
        raise ValueError(', '.join(widths_outside_range))
    caps = scale_capacitances(caps, corner)
    if any(not math.isfinite(cap['farads']) or cap['farads'] <= 0 for cap in caps):
        raise ValueError('invalid scaled wire capacitance')
    report['components'] = scale_capacitances(report['components'], corner)
    totals = dict.fromkeys(nets, 0.0)
    for cap in caps:
        for name in (cap['a'], cap['b']):
            totals[name] += cap['farads']
    report.update(rc_corner=corner.selector, reference_temperature_c=corners.REFERENCE_TEMPERATURE_C,
                  units=dict(resistance='ohm', capacitance='F', dbu='nm'),
                  dbu_nm=tech['dbu_nm'], net_totals_F=totals, substrate=bindings['substrate'],
                  resistor_count=sum(len(edges) for edges, _ in networks.values()),
                  scope=dict(sheet_resistance=list(layout_ports.METALS), cut_resistance=list(layout_ports.VIAS),
                             wire_capacitance=['area', 'fringe', 'mutual', 'field_substrate'],
                             device_capacitance='guarded device models'))
    return networks, caps, report


def write_layout_rc(job):
    """Run inside the pinned KLayout application after saved-port verification."""
    kit = Path(job['kit'])
    corner = selected_corner(kit, job['corner'])
    tech, nets, ports, rectangles = read_wires(job, kit, corner, layout_ports.METALS)
    networks, caps, report = solve_wires(job, kit, corner, tech, nets, ports, rectangles)
    spice_writer.write_text(job['output'], render(job['ports'], networks, caps, corner, kit), report)
    return report
