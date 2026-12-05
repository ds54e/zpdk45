# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Route, assemble and physically verify the six-pin comparator package."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from collections import Counter
from hashlib import sha256
import json
import re
import shutil

from checks.common import command, write_json
from checks.mixed import comparator_routing as route
from checks.mixed.comparator_assembly import assembled_cases
from checks.mixed.comparator_package import MASTER, check_electrical, check_geometry
from env.lock import load_lock
from examples.analog import comparator_package as package
from examples.analog.sim import netlist
from generators.klayout import generate
from generators.klayout.manifest import check_version, executable
from generators.pcells.tapvia import Inputs
from tools.zpdk45_drc import report_complete, report_counts

DRC_DECK = Path('libs.tech/klayout/drc/zpdk45.drc')


def drc(work, gds, label, kit):
    report = (work/(label+'.lyrdb')).resolve()
    tech = generate.load_tech(kit/'tech')
    deck = (kit/DRC_DECK).resolve()
    expected = generate.render(tech)['drc/zpdk45.drc'].encode('utf-8')
    assert deck.read_bytes() == expected, f'{label}: installed DRC deck differs from kit technology'
    report.unlink(missing_ok=True)
    command([executable('klayout'), '-b', '-r', deck, '-rd', f'input={gds.resolve()}',
             '-rd', f'report={report}'],
            work/(label+'.log'), cwd=work, timeout=120)
    report_complete(report, deck, tech)
    counts, warnings = report_counts(report, tech)
    violations = {rule: count for rule, count in counts.items()
                  if rule not in warnings or 'DENSITY' not in rule}
    assert not violations, f'{label}: DRC violations {violations}'
    return {rule: counts[rule] for rule in sorted(warnings) if 'DENSITY' in rule}


def tightened_drc_control(work, gds, kit):
    copied = work/'kit'
    shutil.copytree(kit, copied)
    rules = copied/'tech/rules.json'
    doc = json.loads(rules.read_text())
    width, = (rule for rule in doc['rules'] if rule['id'] == 'METAL2.1')
    assert width['unit'] == 'nm' and width['value'] < 1000
    width['value'] = 1000
    write_json(rules, doc)
    generate.generate(copied, tech=copied/'tech')
    try:
        drc(work, gds, 'tightened-drc', copied)
    except AssertionError as error:
        assert re.fullmatch(r"tightened-drc: DRC violations \{'METAL2\.1': [1-9]\d*\}",
                            str(error)), error
        return str(error)
    raise AssertionError('METAL2.1: tightened kit width did not fail DRC')


def tool_identities(work):
    import klayout.db as db

    pins = {row['name']: row for row in load_lock()}
    router = command([executable('openroad'), '-version'], work/'openroad-version.log').stdout.strip()
    native = command([executable('klayout'), '-b', '-v'], work/'klayout-version.log').stdout.strip()
    check_version(router, pins['openroad']['components']['openroad']['version'])
    check_version(native, 'KLayout '+pins['klayout']['version'])
    check_version(db.__version__, pins['klayout']['version'])
    return dict(openroad=router, klayout=native, klayout_python=db.__version__)


def identical_routes(first, second):
    return first.keys() == second.keys() and all(
        Counter(first[key]) == Counter(second[key]) for key in first)


def closed_access(work, positive, abstract, landings, fixture, inputs):
    work.mkdir()
    for name in ('technology.lef', 'cells.lef', 'comparator.lef', 'input.def', 'route.tcl'):
        shutil.copyfile(positive/name, work/name)
    lef = work/'comparator.lef'
    pin = route.PIN_TO_CLOSE
    lef.write_text(route.close_port(lef.read_text(), abstract, landings[pin], int(inputs.grid),
                                    fixture.units))
    result = route.run_openroad(work, 'route.tcl', 'route.log', check=False)
    log = (work/'route.log').read_text()
    expected = f'[ERROR DRT-0073] No access point for dut/{pin} ({MASTER}).'
    assert result.returncode != 0 and expected in log.splitlines(), (
        f'{pin}: expected a named OpenROAD access failure')
    assert not (work/'routed.odb').exists(), f'{pin}: closed port left a routed database'
    return expected


def obstruction_control(work, positive, master, fixture, inputs, physical, abstract, wires):
    work.mkdir()
    for name in ('technology.lef', 'cells.lef', 'comparator.lef', 'readback.tcl'):
        shutil.copyfile(positive/name, work/name)
    original = (positive/'routed.def').read_text()
    (work/'crossed.def').write_text(route.obstruct_probe(original, fixture))
    crossed = route.geometry(route.readback(work, 'crossed.def'), fixture)
    unchanged = {key: boxes for key, boxes in crossed.items() if key[0] != route.THROUGH}
    assert identical_routes(unchanged, {key: boxes for key, boxes in wires.items()
                                        if key[0] != route.THROUGH})
    assert {layer for net, layer in crossed if net == route.THROUGH} == {route.M2}
    merged = work/'crossed.gds'
    route.merge(merged, master, fixture, crossed, inputs)
    _, _, routes = route.gds_route_regions(merged, fixture, crossed, inputs, physical)
    try:
        route.verify_clearance(routes, fixture, physical, abstract)
    except AssertionError as error:
        assert re.fullmatch(r'metal2: route intersects drawn obstruction \([1-9]\d* DBU²\)',
                            str(error)), error
        return str(error)
    raise AssertionError('through: crossed path escaped the physical obstruction check')


def metal1_bridge_control(work, merged, fixture, wires, inputs, physical, abstract):
    import klayout.db as db

    work.mkdir()
    layout = db.Layout()
    layout.read(str(merged))
    layer = route.layer_index(layout, inputs, 'metal1', 'drawing')
    layout.top_cell().shapes(layer).insert(db.Box(9580, 25600, 11150, 25740))
    bridged = work/'bridged.gds'
    layout.write(str(bridged))
    try:
        route.verify_gds(bridged, fixture, wires, inputs, physical, abstract)
    except AssertionError as error:
        assert str(error) == 'Merged GDS changed the metal1 route', error
        return str(error)
    raise AssertionError('metal1: injected bridge escaped merged GDS verification')


def route_case(work, kit, inputs, manifest, physical, abstract, landings, orientation):
    master, lef = (work/'package'/package.VIEWS[kind] for kind in ('gds', 'lef'))
    positive = work/('route-'+orientation)
    fixture = route.prepare(positive, kit, lef, manifest, abstract, landings, physical, inputs,
                            orientation)
    result = route.run_openroad(positive, 'route.tcl', 'route.log')
    route.require_routed(positive, fixture, result.stdout)
    wires = route.geometry(route.readback(positive), fixture)
    def_wires = route.geometry(route.readback(positive, 'routed.def'), fixture)
    assert identical_routes(wires, def_wires), 'OpenROAD DEF and database routes differ'
    cuts = route.verify_routes(wires, fixture, inputs)
    through = route.verify_through(wires, fixture, inputs, physical)
    merged = positive/'merged.gds'
    route.merge(merged, master, fixture, wires, inputs)
    route.verify_gds(merged, fixture, wires, inputs, physical, abstract)
    density = drc(positive, merged, 'merged-drc', kit)
    closed = closed_access(work/('closed-'+orientation), positive, abstract, landings, fixture,
                           inputs)
    obstructed = obstruction_control(work/('obstruction-'+orientation), positive, master, fixture,
                                     inputs, physical, abstract, wires)
    bridge = metal1_bridge_control(work/('bridge-'+orientation), merged, fixture, wires, inputs,
                                   physical, abstract)
    return dict(connected_ports=list(cuts), access_via2=cuts, through_via2=through,
                drc_errors=0, density_by_rule=density, closed_access=closed,
                obstructed_through=obstructed, metal1_bridge=bridge)


def run(work, kit):
    work.mkdir(parents=True, exist_ok=True)
    identities = tool_identities(work)
    manifest = package.build(work/'package', kit)
    pinned_inputs = {path.as_posix(): sha256((kit/path).read_bytes()).hexdigest()
                     for path in (route.TECH_LEF, route.CELL_LEF, DRC_DECK)}
    write_json(work/'inputs.json', dict(tool_identities=identities, installed_views=pinned_inputs,
                                       package=manifest))
    inputs = Inputs(kit)
    access = package.Access.for_kit(inputs)
    design = netlist.load('comparator')
    gds, lef, cdl, spice = (work/'package'/package.VIEWS[kind]
                            for kind in ('gds', 'lef', 'cdl', 'spice'))
    physical = package.read_gds(gds, design, inputs)
    abstract, landings = check_geometry(lef, physical, inputs, access)
    check_electrical(cdl.read_text(), spice.read_text(), kit)
    assert manifest['orientations'], 'Comparator package declares no placement orientation'
    routes = {orientation: route_case(work, kit, inputs, manifest, physical, abstract, landings,
                                      orientation) for orientation in manifest['orientations']}
    write_json(work/'routes.json', routes)
    first_orientation = manifest['orientations'][0]
    tightened_drc = tightened_drc_control(work/'tightened-drc',
                                          work/('route-'+first_orientation)/'merged.gds', kit)
    assembly = assembled_cases(work, kit, manifest, physical, abstract, design, inputs, access,
                               first_orientation,
                               lambda directory, gds, label: drc(directory, gds, label, kit))
    result = dict(status='pass', tool_identities=identities, routes=routes, assembly=assembly,
                  tightened_drc=tightened_drc)
    write_json(work/'result.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kit', type=Path, required=True, help='Installed kit directory')
    parser.add_argument('--out', type=Path, required=True, help='Fresh check directory')
    args = parser.parse_args()
    work = args.out.resolve()
    if work.exists() and any(work.iterdir()):
        parser.error('--out must be a fresh directory')
    run(work, args.kit.resolve())
    print(f'Comparator route and assembly checks passed. Results in {work/"result.json"}')


if __name__ == '__main__':
    main()
