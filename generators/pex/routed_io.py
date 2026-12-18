# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract saved IO metal and via RC after a matching routed comparison."""
from collections import defaultdict, deque
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from fractions import Fraction
import io
import json
import math
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from generators.klayout import lvs, release, routed_io
from generators.pcells.tapvia import Inputs
from generators.pex import extract, layout_ports, layout_rc, spice_writer, thkox
from generators.pex.rules import NETLIST_BYTE_LIMIT
from models.fit.junction_geometry import dimensions


ROOT = Path(__file__).resolve().parents[2]
RETURN_PINS = ('VSSC', 'VSSIO')
# The numerical solver treats this as an unconnected plane. The caller's
# assignments are applied only to the plane terms, after the geometry solve.
FIELD_PLANE = '@field'


def field_references(reference, assignments):
    returns = set(RETURN_PINS).intersection(reference.pins)
    if not returns:
        raise ValueError('An IO field reference needs a VSSC or VSSIO port')
    nets = set(reference.nets)
    result = {net: net for net in returns}
    for assignment in assignments:
        net, _, target = assignment.partition('=')
        if net not in nets or target not in returns or net in result:
            raise ValueError('Assign each non-return net once to a declared IO return')
        result[net] = target
    if len(returns) == 1:
        target, = returns
        return {net: target for net in reference.nets}
    if result.keys() != nets:
        raise ValueError('Assign every non-return net with --field-reference NET=RETURN for a two-bank cell')
    return result


def technology(corner, kit=ROOT):
    tech = spice_writer.metal_technology(layout_rc.kit_technology(kit))
    return layout_rc.scaled_technology(tech, corner, tech['layers'])


def read_masks(db, path, cell, inputs, tech, expected):
    layout = db.Layout()
    layout.read(str(path))
    tops = layout.top_cells()
    if (len(tops) != 1 or tops[0].name != cell
            or Fraction(str(layout.dbu)) * 1000 != inputs.dbu_nm):
        raise ValueError('Saved IO top or database units differ')
    top = tops[0]
    masks, labels = {}, {}
    for name, layer in inputs.layers.items():
        def layer_index(purpose):
            return layout.find_layer(layer['gds_layer'], layer['purposes'][purpose])

        index = layer_index('drawing')
        masks[name] = (db.Region(top.begin_shapes_rec(index)).flatten().merged()
                       if index is not None else db.Region())
        if name not in tech['layers'] or 'label' not in layer['purposes']:
            continue
        index = layer_index('label')
        if index is None:
            continue
        shapes = top.begin_shapes_rec(index)
        while not shapes.at_end():
            shape = shapes.shape()
            if not shape.is_text():
                raise ValueError(f'{name}.label must contain only text')
            text = shape.text.transformed(shapes.trans())
            if text.string in labels or text.x % inputs.grid or text.y % inputs.grid:
                raise ValueError('Expected one on-grid metal label per IO route')
            rect = layout_ports._label_rect(db, masks[name], text.x, text.y, int(inputs.grid))
            labels[text.string] = dict(net=text.string, layer=name, rect=rect)
            shapes.next()
    if labels.keys() != set(expected):
        raise ValueError('Metal labels must exactly identify the schematic nets')
    return masks, labels


def route_regions(masks, anchors, tech):
    geo = {name: masks[name] for name in tech['layers'] if not masks[name].is_empty()}
    vias = [name for name in geo if tech['layers'][name]['type'] == 'via']
    for via in vias:
        layer = tech['layers'][via]
        size = layer['cut_size_nm'] / tech['dbu_nm']
        if any(not cut.is_box() or cut.bbox().width() != size or cut.bbox().height() != size
               for cut in geo[via].each()):
            raise ValueError(f'{via} requires individual cuts of the declared size')
        for side in (layer['bottom'], layer['top']):
            if not (geo[via] - masks[side]).is_empty():
                raise ValueError(f'{via} requires coverage by {side}')
    extract.validate_regions(geo, tech)
    return layout_rc.named_regions(geo, anchors, tech, vias=vias)


def contact_port(region, contacts, metal1):
    cuts = contacts.overlapping(region)
    if cuts.is_empty() or not (cuts - region).is_empty():
        raise ValueError('Expected fully covered device contacts')
    owners = [net for net, route in metal1.items() if (cuts - route).is_empty()]
    if len(owners) != 1:
        raise ValueError('Device contacts must land on one named metal1 route')
    # A well ring can have contacts on four sides. Use one drawn contact as
    # the lumped terminal access, without turning its whole bounding box into a port.
    center = cuts.bbox().center()
    access = min((polygon.bbox() for polygon in cuts.each()),
                 key=lambda box: ((box.center().x-center.x)**2 + (box.center().y-center.y)**2,
                                  layout_ports._box_tuple(box)))
    return layout_ports.Port(owners[0], 'metal1', layout_ports._box_tuple(access))


def core_junctions(db, island, region, dbu_nm, wrapper):
    sides = list((island - region).each_merged())
    if len(sides) != 2:
        raise ValueError('IO core MOS requires two single-finger diffusions')
    gate = region.bbox()
    left, right = sorted((side.bbox() for side in sides), key=lambda box: box.left)
    bottom, top = sorted((side.bbox() for side in sides), key=lambda box: box.bottom)
    if left.right == gate.left and right.left == gate.right:
        width, length = gate.height(), gate.width()
    elif bottom.top == gate.bottom and top.bottom == gate.top:
        width, length = gate.width(), gate.height()
    else:
        raise ValueError('IO core MOS gate must separate two diffusions')
    scale = dbu_nm / 10**9
    end, lobe = (Fraction(wrapper[name]) / scale for name in ('end', 'lobe'))
    extra = max(lobe - width, 0)
    for side in sides:
        if side.area() != end*width + lobe*extra or side.perimeter() != 2*(width+end+extra):
            raise ValueError('IO core MOS junction differs from the installed wrapper')
    return db.Region(sides[0]), db.Region(sides[1]), width, length


def well_tap(active, gates, masks, item, well):
    """Majority-carrier tap diffusion in a well, excluding every gated or junction island."""
    tap = active.not_interacting(gates).overlapping(well) & masks[item['opposite_implant']]
    if tap.is_empty():
        raise ValueError('IO device requires a well tap')
    return tap


def drawn_devices(db, masks, nets, inputs, spec, oxide):
    metal1 = {name: geo['metal1'] for name, geo in nets.items() if 'metal1' in geo}
    active, poly, contacts = (masks[name] for name in ('active', 'poly', 'contact'))
    gates = (active & poly).merged()
    body = poly & masks['polyres']
    poly_wire = (poly - body).merged()
    wrapper = dimensions(inputs.root)

    def instance(model, parameters, regions):
        return layout_ports.InstancePorts(model, parameters, {
            terminal: contact_port(region, contacts, metal1) for terminal, region in regions.items()})

    for gate in gates.each():
        region = db.Region(gate)
        hosts = [item for item in spec.values() if 'class_by_marker' in item
                 and (region - masks[item['well']]).is_empty()
                 and (region - masks[item['implant']]).is_empty()]
        if len(hosts) != 1:
            raise ValueError('IO gate requires one well and implant class')
        host, = hosts
        matches = [name for marker, name in host['class_by_marker'].items()
                   if (region - masks[marker]).is_empty()]
        if len(matches) != 1:
            raise ValueError('IO gate requires one oxide and threshold class')
        model, = matches
        island = active.overlapping(region)
        well = masks[host['well']].overlapping(region)
        tap = well_tap(active, gates, masks, host, well)
        if model == host['class_by_marker'].get(oxide):
            drain, source, width, length = thkox.junctions(
                db, thkox.only_box(island, 'channel island'), gate.bbox(), thkox.only_box(tap, 'well tap'))
            thkox.require_junction_geometry(drain, source, width, inputs.dbu_nm,
                                           wrapper['end'], wrapper['lobe'])
            drain, source = db.Region(drain), db.Region(source)
        else:
            drain, source, width, length = core_junctions(db, island, region, inputs.dbu_nm, wrapper)
        params = dict(W=width*inputs.dbu_nm, L=length*inputs.dbu_nm, NF=1, M=1)
        yield instance(model, params, dict(D=drain, G=poly.overlapping(region), S=source, B=tap))

    for resistor in body.each_merged():
        region = db.Region(resistor)
        box = thkox.only_box(region, 'resistor body')
        endpoints = list(poly_wire.interacting(region).each())
        if len(endpoints) != 2:
            raise ValueError('IO resistor requires two conducting poly ends')
        body_edges = region.edges()
        # A lead can jog past the body. Only shared edge segments locate its terminal.
        first, second = (
            {('x', edge.p1.x) if edge.dx() == 0 else ('y', edge.p1.y)
             for edge in (db.Region(end).edges() & body_edges).each()}
            for end in endpoints)
        axes = [axis for axis, lo, hi in (('x', box.left, box.right), ('y', box.bottom, box.top))
                if ((axis, lo) in first and (axis, hi) in second
                    or (axis, hi) in first and (axis, lo) in second)]
        if len(axes) != 1:
            raise ValueError('IO resistor ends must abut opposite edges along one axis')
        horizontal = axes[0] == 'x'
        width, length = (box.height(), box.width()) if horizontal else (box.width(), box.height())
        yield instance('res_poly', dict(W=width*inputs.dbu_nm, L=length*inputs.dbu_nm),
                       dict(zip('AB', map(db.Region, endpoints))))

    for model in ('dio_np', 'dio_pn'):
        diode = spec[model]
        material = active.not_interacting(gates) & masks[diode['implant']] & masks[diode['well']]
        for polygon in material.each_merged():
            junction = db.Region(polygon)
            box = thkox.only_box(junction, 'diode junction')
            well = masks[diode['well']].overlapping(junction)
            tap = well_tap(active, gates, masks, diode, well)
            width, length = sorted((box.width()*inputs.dbu_nm, box.height()*inputs.dbu_nm))
            yield instance(model, dict(W=width, L=length),
                           {diode['junction_terminal']: junction, diode['well_terminal']: tap})


def device_signature(model, params, terminals, specs):
    equivalent = specs[model]['terminal_equivalence']
    terminals = dict(terminals)
    for a, b in equivalent:
        terminals[a], terminals[b] = sorted((terminals[a], terminals[b]))
    dimensions = tuple(Fraction(params[key]) for key in specs[model]['class_parameters'])
    if model.startswith('dio_'):
        dimensions = tuple(sorted(dimensions))
    return model, dimensions, tuple(sorted(terminals.items()))


def bind_devices(drawn, expected, specs):
    by_signature = defaultdict(deque)
    for device in drawn:
        key = device_signature(device.device, device.parameters,
                               {pin: port.net for pin, port in device.terminals.items()}, specs)
        by_signature[key].append(device)
    result = {}
    for device in expected:
        model, params, terminals = (device[key] for key in ('device', 'parameters', 'terminals'))
        key = device_signature(model, params, terminals, specs)
        if not by_signature[key]:
            raise ValueError(f'No physical device landings for {device["name"]}')
        actual = by_signature[key].popleft()
        ports = dict(actual.terminals)
        for a, b in specs[model]['terminal_equivalence']:
            if ports[a].net != terminals[a]:
                ports[a], ports[b] = ports[b], ports[a]
        # Ordered terminals and dimensions have already matched the drawing.
        # Use integer counts for the guarded wrapper, and plain nm for passives.
        values = {key: int(value) if value == int(value) else float(value) for key, value in params.items()}
        name = 'X_' + device['name']
        result[name] = asdict(layout_ports.InstancePorts(model, values, ports))
    if any(by_signature.values()):
        raise ValueError('Unbound physical IO device landings')
    return result


def wire_capacitances(db, nets, masks, tech, assignments, corner, section_limit, store, kit=ROOT):
    # Keep terminal poly as a field conductor. The compact models own
    # junction capacitance and the resistor body stays inside its device.
    field = {name: dict(geo) for name, geo in nets.items()}
    poly = masks['poly'] - masks['polyres']
    count = 0
    for shape in poly.each_merged():
        region = db.Region(shape)
        contacts = region & masks['contact']
        owners = [name for name, geo in nets.items()
                  if 'metal1' in geo and not (contacts & geo['metal1']).is_empty()]
        if len(owners) != 1:
            raise ValueError('Each IO poly segment requires a single contacted route')
        field[owners[0]].setdefault('poly', db.Region()).insert(shape)
        count += 1
    request = spice_writer.region_request(field, masks['active'], count, tech, FIELD_PLANE,
                                          kit, section_limit)
    solved, = layout_rc.solve_field(kit, spice_writer.solve_field_requests, [request], kit, store)
    report = solved['report']
    # From 6.0 the present model reports shadowing and comb advisories under
    # their own key. Notices keep their earlier meaning and stay fatal for
    # releases that predate the advisory key.
    if report['notices'] and tuple(request.get('kit_version', ())) < (6, 0):
        raise ValueError(', '.join(report['notices']))
    caps, field_terms = bind_capacitances(layout_rc.scale_capacitances(solved['caps'], corner), assignments)
    return caps, field_terms, report


def bind_capacitances(records, assignments):
    """Connect only the field-plane terms to the specified returns."""
    totals = defaultdict(list)
    field_terms = {}
    for record in records:
        a, b, value = (record[key] for key in ('a', 'b', 'farads'))
        if not math.isfinite(value) or value <= 0:
            raise ValueError('Missing or invalid IO wire capacitance')
        if FIELD_PLANE in (a, b):
            a = b if a == FIELD_PLANE else a
            b = assignments[a]
            if a != b:
                field_terms[a] = value
        if a != b:
            totals[tuple(sorted((a, b)))].append(value)
    caps = [dict(a=a, b=b, farads=math.fsum(values)) for (a, b), values in sorted(totals.items())]
    if not caps or any(not math.isfinite(cap['farads']) or cap['farads'] <= 0 for cap in caps):
        raise ValueError('Missing or invalid IO wire capacitance')
    return caps, field_terms


def extract_rc(job, db):
    kit = Path(job['kit'])
    corner = layout_rc.selected_corner(kit, job['corner'])
    source = Path(job['netlist'])
    reference = routed_io.read_reference(source.read_text(), job['cell'], kit)
    inputs = Inputs(kit)
    doc = lvs.load_tech(kit/'tech')
    tech = technology(corner, kit)
    masks, anchors = read_masks(db, job['layout'], job['cell'], inputs, tech, reference.nets)
    nets = route_regions(masks, anchors, tech)
    spec = lvs.device_specification(doc)['devices']
    oxide, = lvs.excluded_markers(doc)
    devices = bind_devices(drawn_devices(db, masks, nets, inputs, spec, oxide),
                           reference.specification['devices'], spec)
    bindings = dict(cell=job['cell'], pins=reference.pins, nets=anchors, instances=devices)
    ports = layout_rc.wire_ports(bindings)
    version = release.kit_version(kit/'tech')
    networks = {name: spice_writer.native_network(geo, ports[name], tech, kit_version=version)
                for name, geo in nets.items()}
    resistor_count = sum(len(edges) for edges, _ in networks.values())
    if not resistor_count:
        raise ValueError('Missing IO wire resistance')
    caps, field_terms, field_report = wire_capacitances(
        db, nets, masks, tech, job['field_references'], corner, job['section_limit'], job['section_store'], kit)
    deck_corner = replace(corner, selector=job['requested_corner'])
    text = layout_rc.render(bindings, networks, caps, deck_corner, kit, passive_models=routed_io.PASSIVES)
    drawn_layers = [name for name in tech['layers'] if not masks[name].is_empty()]
    report = dict(rc_corner=job['requested_corner'], stack_corner=corner.selector,
                  pins=reference.pins, field_references=job['field_references'],
                  field_capacitance_F=field_terms,
                  resistor_count=resistor_count, capacitor_count=len(caps), sections=field_report['distinct_sections'],
                  wire_layers=drawn_layers, junction_capacitor_count=0,
                  capacitance='Lumped wire coupling and assigned field-plane capacitance')
    if field_report['notices']:
        report['notices'] = field_report['notices']
    if field_report.get('advisories'):
        report['advisories'] = field_report['advisories']
    spice_writer.write_text(job['output'], text, report)
    return report


def native(request):
    import pya

    job = json.loads(Path(request).read_bytes())
    try:
        extract.application_version(pya.Application.instance().version())
        report = extract_rc(job, pya)
        Path(job['report']).write_text(json.dumps(report, allow_nan=False))
    except Exception as exc:
        Path(job['error']).write_text(json.dumps(dict(error=str(exc))))
        raise


def run(layout, cell, netlist, output, application, section_limit, section_store, selector, assignments, *,
        timeout=None):
    from tools.zpdk45_drc import run_tool
    from tools.zpdk45_lvs import CLIError, selected_kit

    if type(section_limit) is not int or section_limit < 1:
        raise ValueError('--section-limit must be a positive integer')
    kit = (selected_kit() or ROOT/'build/pdk').resolve()
    corner = layout_rc.selected_corner(kit, {'min': 'low', 'max': 'high'}.get(selector, selector))
    layout, netlist, output, app = (Path(path).resolve() for path in (layout, netlist, output, application))
    for path in (layout, netlist):
        if not path.is_file():
            raise ValueError('Layout and reference inputs must be regular files')
        if path == output or (output.exists() and output.samefile(path)):
            raise ValueError('Output must differ from the saved inputs')
    if not app.is_file():
        raise ValueError('Set TOOLS_PREFIX or --klayout to the pinned application')
    ancestor = output.parent
    while not ancestor.exists():
        ancestor = ancestor.parent
    with TemporaryDirectory(prefix='zpdk45-routed-io-pex-', dir=ancestor) as directory:
        work = Path(directory)
        gds, source, comparison = (work/name for name in ('layout.gds', 'reference.cdl', 'match.lvsdb'))
        shutil.copyfile(layout, gds)
        shutil.copyfile(netlist, source)
        reference = routed_io.read_reference(source.read_text(), cell, kit)
        references = field_references(reference, assignments)
        try:
            with redirect_stdout(io.StringIO()):
                status = routed_io.compare(gds, source, comparison, app, cell, kit=kit, timeout=timeout)
        except CLIError as exc:
            raise ValueError(f'Routed IO LVS: {exc}') from exc
        if status:
            raise ValueError('Routed IO LVS mismatch')
        result, report, error, request, script = (work/name for name in
            ('rc.spice', 'report.json', 'error.json', 'request.json', 'run.py'))
        request.write_text(json.dumps(dict(layout=str(gds), netlist=str(source), cell=cell,
            kit=str(kit), corner=corner.selector, requested_corner=selector, output=str(result),
            report=str(report), error=str(error), field_references=references, section_limit=section_limit,
            section_store=str(Path(section_store).resolve()) if section_store else None)))
        script.write_text(f'import sys\nsys.path.insert(0, {str(ROOT)!r})\n'
                          'from generators.pex.routed_io import native\nnative(request)\n')
        process = run_tool([str(app), '-b', '-r', str(script), '-rd', f'request={request}'],
                           capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
        if error.is_file():
            raise ValueError(json.loads(error.read_text())['error'].replace(str(work), 'staged IO inputs'))
        process.check_returncode()
        data = json.loads(report.read_text())
        if data['rc_corner'] != selector or not result.is_file() or not 0 < result.stat().st_size < NETLIST_BYTE_LIMIT:
            raise ValueError('Invalid native routed IO extraction result')
        data['layout_sha256'] = thkox.digest(gds)
        data['reference_sha256'] = thkox.digest(source)
        data['lvs_sha256'] = thkox.digest(comparison)
        text = json.dumps(data, sort_keys=True, allow_nan=False)
        output.parent.mkdir(parents=True, exist_ok=True)
        result.replace(output)
        return text
