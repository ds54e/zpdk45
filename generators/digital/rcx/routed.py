# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract corner-selected wire resistance and capacitance from a completed route."""

import argparse
from collections import Counter, defaultdict
import fcntl
from hashlib import sha256
import json
from math import fsum
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from generators.klayout import manifest, release
from generators.digital.flow.physical import inventory as saved_inventory, placement_rows, terminal_boxes
from generators.digital.flow.scripts import tap_master
from generators.digital.flow.validate import macro_plan
from generators.pex import corners, extract, layout_rc, spice_writer
from generators.pex.coefficients import Coefficients
from . import geometry, wire
from .spef import Network, Provenance, SCHEMA, read_identity, serialize

HERE = Path(__file__).resolve().parent
OUTPUTS = {'routed.spef', 'extraction.json'}
FLOW_FILES = {'routed.odb': 'detailed-route', 'routed.def': 'detailed-route',
              'routed.v': 'detailed-route', 'inventory.tsv': 'detailed-route',
              'merged.gds': 'merge'}
MACRO_FILES = {'inventory.tsv': 'routed-readback', 'routed.cdl': 'merge',
               'terminal-boxes.tsv': 'routed-readback', 'placements.tsv': 'routed-readback',
               'intended.cdl': 'merge', 'pin-map.json': 'merge', 'geometry.tsv': 'route-geometry'}
MACRO_VIEWS = ('blackbox', 'lef', 'gds', 'cdl', 'liberty_min', 'liberty_max')
KIT_DIRS = ('libs.tech/openroad', 'libs.tech/lef', 'libs.ref/zpdk45_std', 'tech')
EXTRACTOR = 'zpdk45-layout-rc'
SECTION_LIMIT = 5000


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def json_text(value):
    return json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + '\n'


def completed_flow(flow, pdk, *, macro_manifest=None, source_digests=None):
    """Bind the route and kit, and optionally verify synthesis and route source digests."""
    raw = (flow / 'flow.json').read_bytes()
    receipt = release.loads_strict(raw, source='flow receipt')
    if (not isinstance(receipt, dict) or receipt.get('schema_version') != 1
            or not isinstance(receipt.get('stages'), list)):
        raise ValueError('Unsupported routed flow receipt')
    stages = {}
    for stage in receipt['stages']:
        if (not isinstance(stage, dict) or not isinstance(stage.get('name'), str)
                or not isinstance(stage.get('inputs'), dict) or not isinstance(stage.get('outputs'), dict)):
            raise ValueError('Malformed routed flow stage')
        name = stage['name']
        if name in stages or stage.get('exit_status') != 0 or 'error' in stage:
            raise ValueError(f'Incomplete routed flow stage {name}')
        stages[name] = stage
    required = {'tool-identity', 'detailed-route', 'merge'}
    required.update({'routed-readback', 'route-geometry'} if macro_manifest else
                    {'timing-tt', 'timing-ss', 'timing-ff'})
    ending = ['merge', 'route-geometry'] if macro_manifest else ['merge']
    if not required <= stages.keys() or list(stages)[-len(ending):] != ending:
        raise ValueError('Expected a completed routed flow receipt')
    merge = stages['merge']
    jobs = [value for name, value in merge['inputs'].items() if Path(name).name == 'merge.json']
    if jobs != [digest(flow / 'merge.json')]:
        raise ValueError('Merge job is missing or differs from its receipt')
    job = release.read(flow / 'merge.json')
    original_kit = Path(job['pdk'])
    original_flow = Path(job['out'])
    if not original_kit.is_absolute() or not original_flow.is_absolute():
        raise ValueError('Invalid routed flow paths')
    original_macro = job.get('macro_manifest')
    macro_views = set()
    if macro_manifest:
        if (not isinstance(original_macro, str) or not Path(original_macro).is_absolute()
                or merge['inputs'].get(original_macro) != digest(macro_manifest)):
            raise ValueError('Macro declaration differs from the merge receipt')
        macro = macro_plan(macro_manifest, pdk)
        macro_views = {str(path.relative_to(pdk)) for key in MACRO_VIEWS for path in macro[key]}
    elif original_macro is not None:
        raise ValueError('A bound macro declaration is required for this route')
    flow_files = FLOW_FILES | MACRO_FILES if macro_manifest else FLOW_FILES
    merge_files = {'routed.def', 'inventory.tsv'}
    if macro_manifest:
        merge_files.update(('terminal-boxes.tsv', 'placements.tsv'))
    files = {name: digest(flow / name) for name in flow_files}
    for name, stage in flow_files.items():
        if files[name] != stages[stage]['outputs'].get(name):
            raise ValueError(f'Routed input digest differs: {name}')
        if name in merge_files and merge['inputs'].get(str(original_flow / name)) != files[name]:
            raise ValueError(f'Merge receipt does not bind {name}')

    if source_digests is not None:
        for stage in ('synthesis', 'detailed-route'):
            if stage not in stages:
                raise ValueError(f'Missing routed flow stage: {stage}')
            recorded = stages[stage]['inputs']
            for path, sha in source_digests.items():
                if path.parts[0] == '..':
                    key = os.path.normpath(original_flow / path)
                    matches = [recorded.get(key)]
                else:
                    # Checkout inputs may be recorded under a different root after relocation.
                    matches = [value for name, value in recorded.items()
                               if Path(name).is_absolute() and Path(name).parts[-len(path.parts):] == path.parts]
                if matches != [sha]:
                    raise ValueError(f'{stage} input digest differs: {path.name}')

    bound = {}
    for stage in stages.values():
        for name, sha in stage['inputs'].items():
            path = Path(name)
            if not path.is_relative_to(original_kit):
                continue
            relative = path.relative_to(original_kit)
            if ('..' in relative.parts or str(relative) not in macro_views
                    and not any(relative.is_relative_to(d) for d in KIT_DIRS)):
                raise ValueError(f'Unexpected bound kit path {relative}')
            if bound.setdefault(str(relative), sha) != sha:
                raise ValueError(f'Flow used different installed inputs for {relative}')
    installed = {str(path.relative_to(pdk)) for d in KIT_DIRS for path in (pdk / d).rglob('*')
                 if path.is_file()} | macro_views
    if installed != bound.keys():
        raise ValueError(f'Bound kit file coverage differs: {sorted(installed ^ bound.keys())}')
    for relative, sha in sorted(bound.items()):
        if digest(pdk / relative) != sha:
            raise ValueError(f'Installed kit digest differs: {relative}')

    app = Path(manifest.executable('openroad'))
    if digest(app) != stages['detailed-route'].get('executable_sha256'):
        raise ValueError('Pinned OpenROAD differs from the routed flow')
    return job['top'], files, sha256(raw).hexdigest(), bound


def snapshot_route(flow, work, inputs):
    saved = work / 'route'
    saved.mkdir()
    for name, sha in inputs.items():
        shutil.copyfile(flow / name, saved / name)
        if digest(saved / name) != sha:
            raise ValueError(f'Routed input changed while copying {name}')
    return saved


def native_command(args, work, **variables):
    result = subprocess.run(args, cwd=work, text=True, capture_output=True,
                            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
                                 'PYTHONDONTWRITEBYTECODE': '1', **variables})
    if result.returncode:
        output = (result.stderr + result.stdout).strip()
        raise ValueError(output or f'Failed to run {Path(args[0]).name}')
    return result


def get_geometry(pdk, flow, work, top, tech, db, *, macro=None):
    native_command([manifest.executable('openroad'), '-exit', str(HERE / 'read_odb.tcl')],
                   work, ZPDK45_ROUTED_ODB=str(flow / 'routed.odb'))
    if digest(work / 'reopened.def') != digest(flow / 'routed.def'):
        raise ValueError('Reopened ODB does not reproduce the bound DEF')
    route = geometry.read_odb_geometry((work / 'geometry.tsv').read_text())
    if route.top != top or route.units != round(1000 / tech['dbu_nm']):
        raise ValueError('OpenDB top or DBU differs from the flow or installed technology')
    library = pdk / 'libs.ref/zpdk45_std'
    masters = geometry.lef_ports((library / 'lef/zpdk45_std.lef').read_text())
    extra_gds, hierarchical, physical_only = {}, (), None
    if macro:
        for master, lef in zip((macro['master'], macro['driver']), macro['lef'], strict=True):
            extra = geometry.lef_ports(lef.read_text())
            if extra.keys() != {master} or master in masters:
                raise ValueError(f'Unexpected macro LEF master inventory: {master}')
            masters.update(extra)
        extra_gds = dict(zip((macro['master'], macro['driver']), macro['gds'], strict=True))
        hierarchical = (macro['master'],)
        physical_only = tap_master(pdk / 'libs.tech/openroad')
    inventory = geometry.logical_inventory((flow / 'routed.v').read_text(), masters, route,
                                           physical_only=physical_only)
    cells, connections, ports, counts = saved_inventory(flow / 'inventory.tsv')
    expected = {name: {} for name in route.instances}
    accesses = []
    instance_accesses = {}
    for name, net in route.nets.items():
        for terminal, (_, boxes) in net.pins.items():
            instance, sep, pin = terminal.rpartition('/')
            if sep:
                expected[instance][pin] = name
                instance_accesses[instance, pin] = Counter((layer, tuple(rect)) for layer, *rect in boxes)
            else:
                accesses.extend((pin, layer, tuple(rect)) for layer, *rect in boxes)
    if (counts['UNITS'] != route.units or counts['NETS'] != len(route.nets) or counts['UNWIRED']
            or cells != {n: row[0] for n, row in route.instances.items()}
            or connections != expected or Counter(ports) != Counter(accesses)):
        raise ValueError('Reopened route differs from the bound physical inventory')
    if macro:
        boxes = terminal_boxes(flow / 'terminal-boxes.tsv')
        placements = placement_rows(flow / 'placements.tsv')
        placed = {name: (cells[name], orient, x, y)
                  for name, (orient, _, x, y, *_) in placements.items()}
        if instance_accesses != {pin: Counter(boxes[pin]) for pin in boxes} or placed != route.instances:
            raise ValueError('Reopened route differs from the bound terminal boxes or placements')
    layers = {row['name']: row for row in release.read(pdk / 'tech/layers.json')['layers']}
    parts = list(geometry.route_regions(route, tech, db, macro_route=bool(macro)))
    regions = {name: masks for name, masks, _ in parts}
    layout, cell, cells, masks = geometry.read_gds(flow / 'merged.gds', route, layers, library, db,
                                                   extra_gds=extra_gds, hierarchical=hierarchical)
    geometry.verify_masks(masks, regions, db)
    geometry.verify_cuts(layout, cell, route, tech)
    geometry.verify_accesses(layout, cell, cells, layers, route, regions, db, hierarchical=hierarchical)
    contacts = geometry.contacts(route, regions, tech, db,
                                 edge_access_instance=macro['instance'] if macro else None)
    cuts = sum((count for _, _, count in parts), Counter())
    return route, inventory, regions, contacts, masks, cuts


def run_resistance_request(work, request):
    macro = work / 'resistance.py'
    macro.write_text(f'import sys\nsys.path.insert(0, {str(HERE.parents[2])!r})\n'
                     'from generators.digital.rcx.wire import run_native_resistance\n'
                     'run_native_resistance(request)\n', encoding='utf-8')
    native_command([manifest.executable('klayout'), '-b', '-r', str(macro),
                    '-rd', f'request={request}'], work, OMP_THREAD_LIMIT='1', OMP_NUM_THREADS='1',
                   OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')


def solve_resistance(pdk, corner, work, regions, pins, vertices):
    request, result = work / 'resistance-request.json', work / 'resistance-result.json'
    request.write_text(json_text(wire.resistance_request(regions, pins, vertices,
                                                         pdk=pdk, corner=corner, result=result)))
    run_resistance_request(work, request)
    return release.read(result)


def solve_field(request, section_store=None, *, pdk=None):
    from generators.pex import solve_layout
    options = dict(section_limit=request.get('section_limit', SECTION_LIMIT))
    provider = Coefficients(pdk, **options) if pdk is not None else Coefficients(**options)
    if not request['shapes']:
        raise ValueError('Field extraction requires conductor geometry')
    store = None
    if section_store is not None and pdk is None:
        from generators.pex.section_store import SectionStore
        store = SectionStore(section_store)
    result = solve_layout.calculate({**request, 'audit_area': True}, provider, store=store)
    result['report']['connected_poly_components'] = request['poly_count']
    if section_store is not None:
        reason = ('installed kit has no qualified section store' if store is None
                  else provider.section_store_bypass)
        result['report']['section_store'] = (dict(status='used') if reason is None
                                             else dict(status='bypassed', reason=reason))
    return result


def width_limits(route, regions, tech, *, pdk=None):
    """Check raw rectangle maxima and minimum widths of merged mask geometry."""
    coefficients = Coefficients(pdk) if pdk is not None else Coefficients()
    limits = {layer: 512 * coefficients.environment(layer)[0]['minimum_width']
              for layer, data in tech['layers'].items() if data['type'] == 'conductor'}
    for name, net in route.nets.items():
        rectangles = [*net.masks, *(box for _, _, _, via in net.vias for box in via)]
        for layer, x0, y0, x1, y1 in rectangles:
            if layer in limits and min(x1 - x0, y1 - y0) * tech['dbu_nm'] > limits[layer]:
                raise ValueError(f'{name}: {layer} width beyond verified extrapolation range')
    for geo in regions.values():
        extract.validate_regions(geo, tech)


def validate_output(folder, inventory, route_sha, corner):
    """Verify the receipt, output identity, and exact independent terminal list."""
    text = (folder / 'routed.spef').read_text('ascii')
    identity = read_identity(text, release=True)
    expected = Provenance('extracted', EXTRACTOR, corner, route_sha)
    if identity.provenance != expected or identity.top != inventory.top:
        raise ValueError('Routed SPEF provenance differs from route and corner')
    kinds = {name: net.kind for name, net in inventory.nets.items()}
    exclusions = {name: reason for name, net in inventory.nets.items()
                  if (reason := wire.exclusion(net)) is not None}
    if identity.nets != kinds or identity.exclusions != exclusions:
        raise ValueError('Routed SPEF coverage differs from the logical inventory')
    receipt = release.read(folder / 'extraction.json')
    expected_inventory = {name: sorted(t.name for t in net.terminals)
                          for name, net in inventory.nets.items() if name not in exclusions}
    if (receipt.get('schema_version') != 1 or receipt.get('top') != inventory.top
            or receipt.get('rc_corner') != corner or receipt.get('route_receipt_sha256') != route_sha
            or receipt.get('annotations') != expected_inventory or receipt.get('exclusions') != exclusions
            or receipt.get('spef_sha256') != sha256(text.encode('ascii')).hexdigest()):
        raise ValueError('Routed SPEF output digest or coverage differs from the extraction receipt')
    return receipt


def _run(pdk, flow, selector, work, *, macro_manifest=None):
    import klayout.db as db

    corner = wire.installed_corner(pdk, selector)
    policy = {name: digest(pdk / name) for name in
              (corners.INSTALLED, 'libs.tech/pex/rules.json', *layout_rc.READERS)}
    pin = manifest.validate_manifest()
    manifest.check_python(pin)
    manifest.check_version(db.__version__, pin['tools']['klayout']['version'])
    top, inputs, flow_sha, installed = completed_flow(flow, pdk, macro_manifest=macro_manifest)
    macro = macro_plan(macro_manifest, pdk) if macro_manifest else None
    tech = wire.installed_technology(pdk)
    saved = snapshot_route(flow, work, inputs)
    route, inventory, regions, contacts, masks, cuts = get_geometry(pdk, saved, work, top, tech, db, macro=macro)
    width_limits(route, regions, tech, pdk=pdk)
    included = {n for n, net in inventory.nets.items() if wire.exclusion(net) is None}
    pins = {n: contacts[n] for n in sorted(included)}
    vertices = {n: wire.segment_sites(route.nets[n].masks, contacts[n], db) for n in pins}
    resistance = solve_resistance(pdk, corner.selector, work, {n: regions[n] for n in pins}, pins, vertices)
    request = spice_writer.region_request(regions, db.Region(), 0, tech, 'VSS', root=pdk,
                                          section_limit=SECTION_LIMIT)
    field = solve_field(request, pdk=pdk)
    nets, mutual, ledger = wire.assemble(inventory, resistance, request, field, corner, tech['dbu_nm'], pdk=pdk)
    provenance = Provenance('extracted', EXTRACTOR, selector, flow_sha)
    network = Network(SCHEMA, top, route.units, provenance, nets, mutual)
    text = serialize(network, inventory, release=True)
    mutual_by_net = defaultdict(list)
    for cap in mutual:
        for name, _ in (cap.a, cap.b):
            mutual_by_net[name].append(cap.farads)

    folder = work / 'complete'
    folder.mkdir()
    (folder / 'routed.spef').write_text(text, encoding='ascii')
    report = field['report']
    receipt = dict(
        schema_version=1, top=top, rc_corner=selector, route_receipt_sha256=flow_sha,
        spef_sha256=digest(folder / 'routed.spef'), route_inputs=inputs, installed_policy=policy,
        selected_kit_files=installed, tools={name: digest(Path(manifest.executable(name)))
                                             for name in ('openroad', 'klayout')},
        extractor_files={path.name: digest(path) for path in sorted(HERE.iterdir())
                         if path.suffix in ('.py', '.tcl')},
        units=dict(dbu_per_micron=route.units, resistance='ohm', capacitance='F', spef_capacitance='fF'),
        annotations={n: sorted(wire.landings) for n, wire in nets.items() if wire.exclusion is None},
        exclusions={n: wire.exclusion for n, wire in nets.items() if wire.exclusion is not None},
        sheet_r_factor=float(corner.metal_sheet_r_multiplier), cut_r_factor=float(corner.via_r_per_cut_multiplier),
        interconnect_c_factor=float(corner.interconnect_c_multiplier),
        reference_temperature_c=corners.REFERENCE_TEMPERATURE_C, reference_net=request['substrate'],
        physical_mask={layer: dict(polygons=mask.count(), area_dbu_squared=mask.area())
                       for layer, mask in masks.items()}, cut_counts=dict(cuts),
        shields={n: {layer: mask.area() for layer, mask in geo.items()
                     if tech['layers'][layer]['type'] == 'conductor'}
                 for n, geo in regions.items() if inventory.nets[n].kind == 'pg'},
        model_scope=dict(access='mask intersections at verified named master-pin metal',
                         shields='top-level routed power and ground masks and via enclosures',
                         excluded='intra-master resistance, capacitance and unexposed shielding',
                         capacitance_location='overlap midpoint to nearest native wire node',
                         sta_coupling_reduction=1.0),
        net_totals={n: dict(resistors=len(wire.resistors),
                            resistance_edge_sum_ohm=fsum(r.ohms for r in wire.resistors),
                            ground_F=fsum(c.farads for c in wire.ground),
                            incident_mutual_F=fsum(mutual_by_net[n]))
                    for n, wire in nets.items() if wire.exclusion is None},
        contacts={n: {pin: len(shapes) for pin, shapes in all_pins.items()}
                  for n, all_pins in contacts.items()},
        electrical_pin_locations={n: {pin: dict(node=node, **vars(wire.nodes[node]))
                                      for pin, node in wire.landings.items()}
                                  for n, wire in nets.items() if wire.exclusion is None},
        physical_capacitance=ledger,
        field_components=layout_rc.scale_capacitances(report['components'], corner),
        field_solver={key: value for key, value in report.items()
                      if key not in ('area_tiles', 'substrate_edges', 'net_totals_F', 'components')})
    (folder / 'extraction.json').write_text(json_text(receipt))
    validate_output(folder, inventory, flow_sha, selector)
    if completed_flow(flow, pdk, macro_manifest=macro_manifest) != (top, inputs, flow_sha, installed):
        raise ValueError('Route or installed kit changed during extraction')
    if any(digest(pdk / name) != sha for name, sha in policy.items()):
        raise ValueError('Installed extraction policy changed during extraction')
    return folder


def run(pdk, flow, selector, out, *, macro_manifest=None):
    pdk, flow = Path(pdk).resolve(), Path(flow).resolve()
    out = Path(out).absolute()
    if out.is_symlink():
        raise ValueError('Output directory must not be a symbolic link')
    out = out.resolve()
    for source in (pdk, flow):
        if out == source or out in source.parents or source in out.parents:
            raise ValueError('Output and input directories must be separate')
    out.parent.mkdir(parents=True, exist_ok=True)
    with (out.parent / ('.' + out.name + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if out.exists():
            entries = list(out.iterdir())
            if any(entry.name not in OUTPUTS or not entry.is_file() or entry.is_symlink() for entry in entries):
                raise ValueError('Output directory contains files outside the extraction contract')
            for entry in entries:
                entry.unlink()
            out.rmdir()
        with tempfile.TemporaryDirectory(prefix='routed-rc-', dir=out.parent) as staging:
            _run(pdk, flow, selector, Path(staging), macro_manifest=macro_manifest).rename(out)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument('--pdk', required=True, type=Path)
    cli.add_argument('--flow-dir', required=True, type=Path)
    cli.add_argument('--rc-corner', required=True)
    cli.add_argument('--out', required=True, type=Path)
    args = cli.parse_args(argv)
    try:
        run(args.pdk, args.flow_dir, args.rc_corner, args.out)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as error:
        print(f'Routed extraction refused: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
