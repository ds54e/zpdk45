# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind isolated thick-oxide MOS from routed LVS to the saved-layout RC engine."""
from collections import defaultdict, deque
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from fractions import Fraction
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import shutil
import tempfile

from generators.klayout import netlist_ref
from generators.pcells.tapvia import Inputs
from generators.pcells.thkox import DEVICES
from generators.pex import corners, extract, layout_ports, layout_rc, spice_writer
from generators.pex.rules import NETLIST_BYTE_LIMIT
from models.fit.junction_geometry import dimensions

ROOT = Path(__file__).resolve().parents[2]
MODULE = 'generators/pex/thkox.py'
LIBRARY = 'libs.tech/ngspice/zpdk45_thkox.lib'
SUBSTRATE = 'VSS'
METALS = ('metal1', 'metal2')
CUT = 'via1'
TERMINALS = 'DGSB'


def io_contracts(kit):
    return {device: json.loads((kit/f'devices/thkox/{device}.json').read_bytes())
            for device in DEVICES}


def read_reference(text, cell, kit):
    """Read one flat, guarded-X IO subcircuit with exact instance and net names."""
    cards = [line.split() for line in layout_ports._cards(text)]
    if (len(cards) < 3 or cards[0][:2] != ['.subckt', cell] or len(cards[0]) < 3
            or cards[-1] not in (['.ends', cell], ['.ends'])):
        raise ValueError('IO_PEX_REFERENCE: expected one selected .subckt with ordered ports')
    pins = tuple(cards[0][2:])
    wrappers = {c['spice_wrapper'] for c in io_contracts(kit).values()}
    spellings = {}
    for row in cards[1:-1]:
        if (len(row) != 10 or not row[0].lower().startswith('x')
                or len(row[0]) < 2 or not netlist_ref.IDENT.fullmatch(row[0])
                or row[5] not in wrappers
                or sorted(word.split('=', 1)[0].lower() for word in row[6:]) != ['l', 'm', 'nf', 'w']):
            raise ValueError('IO_PEX_REFERENCE: expected guarded thick-oxide X instances with W, L, NF, M')
    for node in (*pins, *(node for row in cards[1:-1] for node in row[1:5])):
        if not netlist_ref.IDENT.fullmatch(node) or spellings.setdefault(node.lower(), node) != node:
            raise ValueError(f'IO_PEX_REFERENCE: invalid or case-colliding net {node}')
    if SUBSTRATE not in spellings.values():
        raise ValueError('IO_PEX_REFERENCE: VSS must name the field substrate reference')
    reference, _ = netlist_ref.parse(text, cell, kit)
    for row, device in zip(cards[1:-1], reference['devices'], strict=True):
        device['name'] = row[0]
    return layout_ports.Schematic(reference, pins, SUBSTRATE)


def digest(path):
    checksum = sha256()
    with path.open('rb') as stream:
        while block := stream.read(1 << 20):
            checksum.update(block)
    return checksum.hexdigest()


@dataclass(frozen=True)
class LvsEvidence:
    cell: str
    gds_sha256: str
    reference_sha256: str
    report_sha256: str

    def require_match(self, gds, reference, report, cell, count):
        from tools.zpdk45_lvs import read_netgen_report

        try:
            raw = report.read_bytes()
            current = LvsEvidence(cell, digest(gds), digest(reference), sha256(raw).hexdigest())
        except FileNotFoundError as exc:
            raise ValueError('IO_PEX_STALE_LVS: saved layout, reference or LVS report is missing') from exc
        if self != current:
            raise ValueError('IO_PEX_STALE_LVS: saved layout, reference, top or report changed')
        verdict = read_netgen_report(raw, cell)
        if (not verdict['matches'] or verdict.get('ordered_matches') is not True
                or verdict['layout_mos'] != count or verdict['reference_mos'] != count):
            raise ValueError('IO_PEX_LVS: ordered drawn device inventory did not match')
        return verdict


def compare_lvs(gds, reference, report, cell, kit, app, *, timeout=None):
    from tools.zpdk45_lvs import CLIError, run_netgen

    layout_id, reference_id = digest(gds), digest(reference)
    try:
        # The public extractor reserves stdout/stderr for its own machine-readable status.
        with redirect_stdout(io.StringIO()):
            code = run_netgen(gds, reference, report, app, cell, kit=kit, timeout=timeout)
    except CLIError as exc:
        raise ValueError(f'IO_PEX_LVS: {exc}') from exc
    if code:
        raise ValueError('IO_PEX_LVS: routed LVS did not match')
    return LvsEvidence(cell, layout_id, reference_id, digest(report))


def read_masks(db, path, cell, inputs):
    """Read transformed rectangles and top metal labels from the LVS snapshot."""
    layout = db.Layout()
    try:
        layout.read(str(path))
    except RuntimeError as exc:
        raise ValueError('IO_PEX_GEOMETRY: could not read the saved GDS') from exc
    if Fraction(str(layout.dbu)) * 1000 != inputs.dbu_nm:
        raise ValueError('IO_PEX_GEOMETRY: GDS database unit differs from kit DBU')
    tops = layout.top_cells()
    if len(tops) != 1 or tops[0].name != cell:
        raise ValueError('IO_PEX_GEOMETRY: --cell must exactly match the saved top')
    top = tops[0]
    marker = json.loads((inputs.root/'tech/thkox.json').read_bytes())['marker']
    layers = (*layout_ports.DEVICE_MASKS, *layout_ports.WELLS, *METALS, CUT, marker)
    allowed = {(inputs.layers[name]['gds_layer'], inputs.layers[name]['purposes'][purpose]):
               (name, purpose) for name in layers
               for purpose in (('drawing', 'label') if name in METALS else ('drawing',))}
    masks = {name: db.Region() for name in layers}
    labels, markers = [], []
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        iterator = top.begin_shapes_rec(index)
        if iterator.at_end():
            continue
        name, purpose = allowed.get((info.layer, info.datatype), ('', ''))
        if purpose == 'label':
            for shape in top.shapes(index).each():
                if not shape.is_text() or shape.text.x % inputs.grid or shape.text.y % inputs.grid:
                    raise ValueError('IO_PEX_GEOMETRY: expected an on-grid top metal label')
                text = shape.text
                labels.append((text.string, name, text.x, text.y))
            continue
        if purpose != 'drawing':
            raise ValueError('IO_PEX_GEOMETRY: unsupported GDS layer or purpose')
        while not iterator.at_end():
            shape = iterator.shape()
            if not shape.is_box():
                raise ValueError('IO_PEX_GEOMETRY: expected rectangular drawing masks')
            box = shape.box.transformed(iterator.trans())
            if box.area() <= 0 or any(coord % inputs.grid for coord in layout_ports._box_tuple(box)):
                raise ValueError('IO_PEX_GEOMETRY: expected a nonempty on-grid rectangle')
            masks[name].insert(box)
            if name == marker:
                markers.append(box)
            iterator.next()
    if not markers:
        raise ValueError('IO_PEX_DEVICE_INVENTORY: no drawn thick-oxide marker')
    return {name: mask.merged() for name, mask in masks.items()}, labels, markers


def metal_regions(db, masks, labels, inputs, expected, tech):
    """Map labelled access points to conductor components through via1."""
    if len(labels) != len(expected) or {label[0] for label in labels} != expected:
        raise ValueError('IO_PEX_TOPOLOGY: expected one top metal label per schematic net')
    for name in METALS:
        if not (masks[CUT] - masks[name]).is_empty():
            raise ValueError(f'IO_PEX_GEOMETRY: {CUT} requires coverage by {name}')
    anchors = {net: dict(net=net, layer=layer,
                         rect=layout_ports._label_rect(db, masks[layer], x, y, int(inputs.grid)))
               for net, layer, x, y in labels}
    geo = {layer: masks[layer] for layer in (*METALS, CUT) if not masks[layer].is_empty()}
    return anchors, layout_rc.named_regions(geo, anchors, tech)


def only_box(region, where):
    polygons = list(region.each())
    if len(polygons) != 1 or not polygons[0].is_box():
        raise ValueError(f'IO_PEX_GEOMETRY: expected one rectangular {where}')
    return polygons[0].bbox()


def junctions(db, active, gate, tap):
    """Return ordered, full-junction polygons and W/L in integer DBU."""
    if active.bottom == gate.bottom and active.top == gate.top:
        width, length = gate.height(), gate.width()
        limits = active.left, gate.left, gate.right, active.right, tap.left, tap.right
        sides = (db.Box(active.left, active.bottom, gate.left, active.top),
                 db.Box(gate.right, active.bottom, active.right, active.top))
    elif active.left == gate.left and active.right == gate.right:
        width, length = gate.width(), gate.height()
        limits = active.bottom, gate.bottom, gate.top, active.top, tap.bottom, tap.top
        sides = (db.Box(active.left, active.bottom, active.right, gate.bottom),
                 db.Box(active.left, gate.top, active.right, active.top))
    else:
        raise ValueError('IO_PEX_GEOMETRY: gate must cross one active island')
    start, low, high, end, tap_start, tap_end = limits
    if not (start < low < high < end):
        raise ValueError('IO_PEX_GEOMETRY: gate must separate two diffusions')
    if tap_end <= low:
        source, drain = sides
    elif tap_start >= high:
        drain, source = sides
    else:
        raise ValueError('IO_PEX_GEOMETRY: tap does not select one source side')
    return drain, source, width, length


def require_junction_geometry(drain, source, width, dbu_nm, wrapper_end_m, wrapper_lobe_m):
    """The installed one-finger wrappers derive the outer junctions from W."""
    dbu_m = dbu_nm / 10**9
    end = Fraction(wrapper_end_m) / dbu_m
    lobe = Fraction(wrapper_lobe_m) / dbu_m
    extra = max(lobe - width, 0)
    area = end * width + lobe * extra
    perimeter = 2 * (width + end + extra)
    for rect in (drain, source):
        if rect.area() != area or 2 * (rect.width() + rect.height()) != perimeter:
            raise ValueError('IO_PEX_JUNCTION_GEOMETRY: drawn junction differs from the installed wrapper')


def contact_port(db, region, contacts, metal):
    cuts = contacts.overlapping(region)
    if cuts.is_empty() or not (cuts - region).is_empty():
        raise ValueError('IO_PEX_LANDING: missing or partially covered terminal contact')
    rect = cuts.bbox()
    access = db.Region(rect)
    candidates = [net for net, regions in metal.items() if 'metal1' in regions
                  and (access - regions['metal1']).is_empty()]
    if len(candidates) != 1:
        raise ValueError('IO_PEX_LANDING: terminal requires one metal1 landing')
    return layout_ports.Port(candidates[0], 'metal1', layout_ports._box_tuple(rect))


def device_key(device, parameters, nets):
    return device, Fraction(parameters['W']), Fraction(parameters['L']), *nets


def bind_layout(gds, reference, report, evidence, schematic, inputs, tech):
    """Recover D/G/S/B access ports only after matching current routed LVS evidence."""
    try:
        from klayout import db
    except ImportError as exc:
        raise ValueError('pinned KLayout Python module is unavailable') from exc

    cell = schematic.reference['circuit']
    devices = schematic.reference['devices']
    evidence.require_match(gds, reference, report, cell, len(devices))
    masks, labels, markers = read_masks(db, gds, cell, inputs)
    active, poly, contacts = (masks[name] for name in ('active', 'poly', 'contact'))
    gates = (active & poly).merged()
    if len(markers) != gates.count() or len(markers) != len(devices):
        raise ValueError('IO_PEX_DEVICE_INVENTORY: expected one marked gate per reference unit')
    remaining = gates.dup()
    expected = {name for name, in schematic.reference['expected_nets']}
    anchors, metal = metal_regions(db, masks, labels, inputs, expected, tech)

    contracts = io_contracts(inputs.root)
    wrapper = dimensions(inputs.root)
    discovered = defaultdict(deque)
    for marker in sorted(markers, key=layout_ports._box_tuple):
        gate_region = remaining.overlapping(db.Region(marker))
        gate = only_box(gate_region, 'unclaimed gate at the marker')
        remaining -= gate_region
        hosts = [kind for kind, contract in contracts.items()
                 if (gate_region - masks[contract['layout']['well']]).is_empty()
                 and (gate_region - masks[contract['layout']['channel_implant']]).is_empty()]
        if len(hosts) != 1:
            raise ValueError('IO_PEX_GEOMETRY: gate requires one IO well and implant class')
        kind, = hosts
        contract = contracts[kind]['layout']
        well = masks[contract['well']].overlapping(gate_region)
        island = active.overlapping(gate_region)
        tap = active.overlapping(well) - island
        drain, source, width, length = junctions(db, only_box(island, 'channel island'), gate,
                                                  only_box(tap, 'local body tap'))
        require_junction_geometry(drain, source, width, inputs.dbu_nm, wrapper['end'], wrapper['lobe'])
        regions = (db.Region(drain), poly.overlapping(gate_region), db.Region(source), tap)
        landings = {term: contact_port(db, region, contacts, metal)
                    for term, region in zip(TERMINALS, regions, strict=True)}
        # Span and junction terms come from the drawing. The shared renderer
        # forwards W, L, NF and M to the audited installed wrapper.
        parameters = dict(W=float(width * inputs.dbu_nm), L=float(length * inputs.dbu_nm), NF=1, M=1)
        key = device_key(kind, parameters, (port.net for port in landings.values()))
        discovered[key].append(layout_ports.InstancePorts(kind, parameters, landings))

    instances = {}
    for device in devices:
        key = device_key(device['device'], device['parameters'],
                         (device['terminals'][term] for term in TERMINALS))
        if not discovered[key]:
            raise ValueError(f"IO_PEX_TOPOLOGY: ordered D/G/S/B, class or dimensions differ for {device['name']}")
        instances[device['name']] = discovered[key].popleft()
    return layout_ports.LayoutPorts(cell, inputs.dbu_nm, schematic.pins, SUBSTRATE, anchors, instances)


def selected_inputs(kit, selector):
    from generators.symbols.schematic import thkox_library_source

    corner = layout_rc.selected_corner(kit, selector)
    for relative in (MODULE, *(f'devices/thkox/{kind}.json' for kind in DEVICES)):
        if (kit/relative).read_bytes() != (ROOT/relative).read_bytes():
            raise ValueError(f'stale installed IO extraction input: {relative}')
    if (kit/LIBRARY).read_bytes() != thkox_library_source(ROOT).read_bytes():
        raise ValueError('stale installed thick-oxide library')
    return corner


def write_rc(job):
    """Expose the two sides of isolated vias as ports to the shared RC engine."""
    from generators.pex.coefficients import Coefficients

    kit = Path(job['kit'])
    corner = selected_inputs(kit, job['corner'])
    tech = layout_rc.scaled_technology(extract.technology(), corner)
    bindings = job['ports']
    if bindings['dbu_nm'] != tech['dbu_nm']:
        raise ValueError('verified port DBU differs from the extraction technology')
    geo, _, _, rectangles = spice_writer.read_layout(job['layout'], tech, kit)
    provider = Coefficients(section_limit=job['section_limit'])
    limits = {name: 512 * provider.environment(name)[0]['minimum_width']
              for name in ('poly', *METALS)}
    mapping = spice_writer.layer_mapping(kit)
    for rect in rectangles:
        name, _ = mapping[rect.layer, rect.datatype]
        if name in limits and min(rect.x2 - rect.x1, rect.y2 - rect.y1) * tech['dbu_nm'] > limits[name]:
            raise ValueError(f'{name}: width beyond verified extrapolation range')
    nets = layout_rc.named_regions(geo, bindings['nets'], tech)
    ports = layout_rc.wire_ports(bindings)
    cuts = {}
    for name, regions in nets.items():
        via = regions.get(CUT)
        if via is None or via.count() != 1:
            continue
        cut = via.bbox()
        x, y = cut.center().x, cut.center().y
        for layer in METALS:
            ports[name].append(spice_writer.Port('via1.' + layer, name, layer, (x - 1, y - 1, x + 1, y + 1)))
        cuts[name] = layout_ports._box_tuple(cut)
    networks = {name: spice_writer.native_network(regions, ports[name], tech)
                for name, regions in nets.items()}
    caps, report = spice_writer.field_capacitances(
        nets, tech, bindings['substrate'], ROOT, rectangles, job['section_limit'], job['section_store'])
    outside = [notice for notice in report['notices'] if 'width beyond' in notice]
    if outside:
        raise ValueError(', '.join(outside))
    caps = layout_rc.scale_capacitances(caps, corner)
    if any(not math.isfinite(cap['farads']) or cap['farads'] <= 0 for cap in caps):
        raise ValueError('invalid scaled wire capacitance')
    report['components'] = layout_rc.scale_capacitances(report['components'], corner)
    totals = dict.fromkeys(nets, 0.0)
    for cap in caps:
        for name in (cap['a'], cap['b']):
            totals[name] += cap['farads']

    text = layout_rc.render(bindings, networks, caps, corner, kit)
    series = []
    written = [line.split() for line in text.splitlines() if line.startswith('R')]
    offset = 0
    for name, (edges, indices) in networks.items():
        if name in cuts:
            m1, m2 = (indices['via1.' + layer] for layer in METALS)
            for index, (a, b, _) in enumerate(edges, offset):
                if {a, b} == {m1, m2}:
                    element, first, second, _ = written[index]
                    nodes = [first, second] if a == m1 else [second, first]
                    series.append(dict(net=name, cut_dbu=cuts[name], element=element, metal_nodes=nodes))
        offset += len(edges)
    report.update(rc_corner=corner.selector, reference_temperature_c=corners.REFERENCE_TEMPERATURE_C,
                  units=dict(resistance='ohm', capacitance='F', dbu='nm'),
                  dbu_nm=tech['dbu_nm'], substrate=bindings['substrate'], net_totals_F=totals,
                  resistor_count=len(written), series_via1=series,
                  scope=dict(sheet_resistance=list(layout_ports.METALS), cut_resistance=list(layout_ports.VIAS),
                             wire_capacitance=['area', 'fringe', 'mutual', 'field_substrate'],
                             device_capacitance='guarded device models'))
    spice_writer.write_text(job['output'], text, report)
    return report


def native(request):
    import pya

    job = json.loads(Path(request).read_bytes())
    try:
        extract.application_version(pya.Application.instance().version())
        result = write_rc(job)
        Path(job['report']).write_text(json.dumps(result, allow_nan=False))
    except Exception as exc:
        Path(job['error']).write_text(json.dumps(dict(error=str(exc))))
        raise


def run(layout, cell, netlist, output, application, section_limit, section_store, selector, *, timeout=None):
    """Run routed LVS and the shared RC engine on one private input snapshot."""
    from tools.zpdk45_drc import run_tool
    from tools.zpdk45_lvs import report_aliases_input, selected_kit

    if type(section_limit) is not int or section_limit < 1:
        raise ValueError('--section-limit must be a positive integer')
    kit = (selected_kit() or ROOT/'build/pdk').resolve()
    corner = selected_inputs(kit, selector)
    layout, netlist, output, app = (Path(path).resolve() for path in (layout, netlist, output, application))
    for path in (layout, netlist):
        if not path.is_file():
            raise ValueError('layout and reference inputs must be regular files')
        if report_aliases_input(output, path):
            raise ValueError('output must differ from the saved inputs')
    if not app.is_file():
        raise ValueError('set TOOLS_PREFIX or --klayout to the pinned application')
    ancestor = output.parent
    while not ancestor.exists():
        ancestor = ancestor.parent
    if not ancestor.is_dir():
        raise ValueError('output parent must be a directory')

    with tempfile.TemporaryDirectory(prefix='zpdk45-io-pex-', dir=ancestor) as directory:
        folder = Path(directory)
        gds, reference, lvs_report = (folder/name for name in ('layout.gds', 'reference.spice', 'match.rpt'))
        shutil.copyfile(layout, gds)
        shutil.copyfile(netlist, reference)
        schematic = read_reference(reference.read_text(), cell, kit)
        evidence = compare_lvs(gds, reference, lvs_report, cell, kit, app, timeout=timeout)
        tech = layout_rc.scaled_technology(extract.technology(), corner)
        try:
            ports = asdict(bind_layout(gds, reference, lvs_report, evidence, schematic, Inputs(kit), tech))
        except RuntimeError as exc:
            raise ValueError(f'IO_PEX_GEOMETRY: {exc}') from exc
        ports['dbu_nm'] = float(ports['dbu_nm'])
        destination, report, error, request = (folder/name for name in
                                              ('rc.spice', 'report.json', 'error.json', 'request.json'))
        request.write_text(json.dumps(dict(layout=str(gds), kit=str(kit),
                                          corner=corner.selector, ports=ports, output=str(destination),
                                          report=str(report), error=str(error), section_limit=section_limit,
                                          section_store=str(Path(section_store).resolve())
                                          if section_store else None)))
        script = folder/'run.py'
        script.write_text('import sys\n'
                          f'sys.path.insert(0, {str(ROOT)!r})\n'
                          'from generators.pex.thkox import native\n'
                          'native(request)\n')
        result = run_tool([str(app), '-b', '-r', str(script),
                                 '-rd', f'request={request}'], capture_output=True, text=True, timeout=timeout,
                                env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
        if error.is_file():
            raise ValueError(json.loads(error.read_bytes())['error'].replace(str(folder), 'staged IO inputs'))
        result.check_returncode()
        if not destination.is_file() or not 0 < destination.stat().st_size < NETLIST_BYTE_LIMIT:
            raise ValueError('native IO extraction did not write a valid netlist')
        data = json.loads(report.read_bytes())
        if data.get('rc_corner') != corner.selector:
            raise ValueError('native IO extraction did not report the requested wire corner')
        verdict = evidence.require_match(gds, reference, lvs_report, cell, len(ports['instances']))
        data['io_lvs'] = {**asdict(evidence), **verdict}
        text = json.dumps(data, sort_keys=True, allow_nan=False)
        output.parent.mkdir(parents=True, exist_ok=True)
        destination.replace(output)
    return text
