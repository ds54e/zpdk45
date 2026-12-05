# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify the compact comparator with native DRC, LVS, PEX and ngspice."""

import argparse
from dataclasses import replace
from functools import partial
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, write_json
from checks.contract_core import EvidenceError
from checks.mixed import comparator_pex_check as qualification
from checks.pex.layout_rc import check as wire_check
from examples.analog import comparator_package, comparator_pex as pex
from examples.analog.layout import build as legacy
from examples.analog.layout import comparator_compact as compact
from examples.analog.sim import benches, netlist
from generators.klayout import generate
from generators.pcells.tapvia import Inputs
from generators.pex.layout_ports import parse_schematic
from tools.zpdk45_drc import CLIError, report_complete, report_counts
from tools.zpdk45_lvs import read_netgen_report

KIT = ROOT/'build/pdk'
SCHEMATIC = Path('examples/analog/netlist/comparator.spice')
SECTIONS = ROOT/'build/comparator-compact-sections'
LEGACY_WIRE_CAP_F = 116.9e-15
TOTAL_LIMIT_F = 25e-15
AMP_LIMIT_F = 5e-15
EXPECTED_CONTROLS = dict(metal_spacing=1, amp_open=1, amp_load=1, stripped_parasitics=2)


def source_for(kit):
    source = kit/SCHEMATIC
    if source.read_text() != netlist.render(netlist.load('comparator'), kit):
        raise EvidenceError('Installed comparator schematic differs from the design source')
    return source


def native_env(kit):
    return {'PDK_ROOT': str(kit.parent), 'PDK': kit.name,
            'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1'}


def drc(work, gds, kit):
    report = work/'drc.lyrdb'
    tech = generate.load_tech(kit/'tech')
    deck = kit/'libs.tech/klayout/drc/zpdk45.drc'
    expected = generate.render(generate.load_tech(ROOT/'tech'))['drc/zpdk45.drc']
    if deck.read_text() != expected or generate.render(tech)['drc/zpdk45.drc'] != expected:
        raise EvidenceError('Installed DRC deck differs from kit technology')
    result = pex.native([sys.executable, ROOT/'tools/zpdk45_drc.py', '--layout', gds, '--report', report],
                        work/'drc.log', env=native_env(kit), timeout=120)
    if result.returncode not in (0, 1) or result.stderr.strip() or not report.is_file():
        raise EvidenceError('KLayout did not complete DRC (see drc.log)')
    report_complete(report, deck, tech)
    counts, warnings = report_counts(report, tech)
    density = {rule: counts[rule] for rule in sorted(warnings) if 'DENSITY' in rule}
    violations = {rule: counts[rule] for rule in sorted(counts) if rule not in density}
    return dict(non_density_violations=sum(violations.values()), violations=violations, density=density)


def lvs(work, layout, source, kit):
    gds, report = work/'netgen.gds', work/'netgen.rpt'
    compact.write_lvs(layout, gds, root=kit)
    result = pex.native([sys.executable, ROOT/'tools/zpdk45_lvs.py', '--layout', gds,
                         '--routed-netlist', source, '--report', report, '--cell', pex.MASTER],
                        work/'netgen.log', env=native_env(kit))
    if result.returncode not in (0, 1) or result.stderr.strip() or not report.is_file():
        raise EvidenceError('Netgen did not complete LVS (see netgen.log)')
    comparison = read_netgen_report(report.read_bytes(), pex.MASTER)
    if comparison['matches'] != (result.returncode == 0):
        raise EvidenceError('Netgen exit status disagrees with the comparison')
    if comparison['matches']:
        pin_report = report.read_text().split('Subcircuit pins:\n')[1]
        pairs = re.findall(r'^(\w+) +\|(\w+) *$', pin_report, re.M)
        if sorted(pairs) != sorted((pin, pin) for pin in pex.PINS):
            raise EvidenceError('Netgen comparison must match the six comparator pins')
    return dict(status=result.returncode, **comparison)


def extract(work, kit, source, gds, placements, corner):
    destination = work/f'{corner}.spice'
    layout_sha = pex.digest(gds)
    result = pex.native([sys.executable, ROOT/'tools/zpdk45_pex.py', '--layout', gds,
                         '--cell', pex.MASTER, '--netlist', source, '--placements', placements,
                         '--output', destination, '--rc-corner', corner, '--section-store', SECTIONS],
                        work/f'pex-{corner}.log', env=native_env(kit), timeout=1800)
    if (result.returncode or not destination.is_file() or pex.digest(gds) != layout_sha
            or result.stdout != 'LVS: match (connectivity and drawn device parameters)\n'):
        raise EvidenceError(f'{corner} extraction failed (see pex-{corner}.log)')
    schema = parse_schematic(source.read_text(), kit)
    claim = dict(layout_sha256=layout_sha, spice_sha256=pex.digest(destination))
    deck, evidence = pex.audit_extraction(destination, schema, corner, layout_sha, claim, kit)
    report = wire_check.verify_report(result.stderr, deck, corner, schema, float(Inputs(kit).dbu_nm))
    return destination, dict(
        wire_R_sum_ohm=evidence['wire_r_ohm'], wire_C_sum_F=evidence['wire_c_f'],
        resistors=evidence['resistors'], capacitors=evidence['capacitors'],
        core_mos=evidence['core_mos'], net_capacitance_F={
            net: report['net_totals_F'][net] for net in ('AMP', 'LOAD', 'RESTORE')}, **claim)


def metal_spacing_control(work, physical, kit):
    inputs = Inputs(kit)
    rail = physical.vss_rail
    width = int(inputs.rule('METAL1.1'))
    gap = int(inputs.rule('METAL1.2') - inputs.grid)
    y = rail.y1 - gap
    x = (rail.x1 + rail.x2) // (2 * inputs.grid) * inputs.grid
    bar = inputs.rectangle('metal1', (x, y - width, x + 4 * width, y))
    bad = replace(physical.layout, rectangles=(*physical.layout.rectangles, bar))
    gds = work/'spacing.gds'
    legacy.write_gds(bad, gds, kit)
    counts = drc(work, gds, kit)
    status = int(counts['violations'].get('METAL1.2', 0) > 0)
    return dict(status=status, **counts)


def amp_open_control(work, physical, kit, source):
    masks = list(physical.layout.rectangles)
    masks.remove(physical.amp_jumper)
    return lvs(work, replace(physical.layout, rectangles=tuple(masks)), source, kit)


def amp_load_control(work, kit, extracted, point):
    # The PEX audit binds the named AMP capacitance anchor to the OTA drain.
    loaded = work/'amp-loaded.spice'
    loaded.write_text(extracted.read_text().replace(f'.ends {pex.MASTER}\n',
                      f'CFAULT AMP VSS 40f\n.ends {pex.MASTER}\n', 1))
    metrics = pex.simulate(work/'amp-loaded', kit, loaded, point)
    qualification.validate_metrics(metrics)
    failures = list(qualification.measurement_failures(metrics, point))
    return dict(status=int('offset_limit' in failures), point=point.record(), metrics=metrics)


def stripped_control(kit, source, evidence):
    schema = parse_schematic(source.read_text(), kit)
    claim = {key: evidence[key] for key in ('layout_sha256', 'spice_sha256')}
    audit = partial(pex.audit_extraction, source, schema, 'high', claim['layout_sha256'])
    substituted = qualification.capture_control(2, [partial(audit, claim, kit)], [])
    forged = qualification.capture_control(
        2, [partial(audit, {**claim, 'spice_sha256': pex.digest(source)}, kit)], [])
    return dict(status=2 if substituted['caught'] and forged['caught'] else 0,
                digest=substituted, nonzero_rc=forged)


def controls(work, physical, kit, source, extracted, evidence, point):
    work.mkdir()
    spacing, opened = work/'spacing', work/'open'
    spacing.mkdir()
    opened.mkdir()
    return dict(metal_spacing=metal_spacing_control(spacing, physical, kit),
                amp_open=amp_open_control(opened, physical, kit, source),
                amp_load=amp_load_control(work, kit, extracted, point),
                stripped_parasitics=stripped_control(kit, source, evidence))


def areas(work, kit, gds):
    import klayout.db as db

    old = work/'legacy.gds'
    legacy.write_gds(legacy.build(legacy.load('comparator'), root=kit), old, kit)

    def area(path):
        layout = db.Layout()
        layout.read(str(path))
        return layout.top_cell().bbox().area() * layout.dbu ** 2

    return dict(compact=area(gds), legacy=area(old))


def check_capacitance(extractions):
    caps = [extractions[corner]['wire_C_sum_F'] for corner in pex.RC_CORNERS]
    failures = []
    if not 0 < caps[0] < caps[1] < caps[2]:
        failures.append('wire_capacitance_corner_order')
    if caps[1] * 4 > LEGACY_WIRE_CAP_F:
        failures.append('typ_wire_capacitance_reduction')
    for corner, row in extractions.items():
        if row['wire_C_sum_F'] >= TOTAL_LIMIT_F:
            failures.append(f'{corner}_wire_capacitance_limit')
        if row['net_capacitance_F']['AMP'] >= AMP_LIMIT_F:
            failures.append(f'{corner}_amp_capacitance_limit')
    return failures


def measure(work, kit, source, decks, points):
    rows = []
    for index, point in enumerate(points):
        folder = work/f'point-{index:02d}'
        before = pex.simulate(folder/'schematic', kit, source, point)
        legs = {}
        for corner, deck in decks.items():
            after = pex.simulate(folder/corner, kit, deck, point)
            legs[corner] = dict(metrics=after, delta=pex.compare(before, after))
        rows.append(dict(index=index, point=point.record(), schematic=before, pex=legs))
    qualification.validate_rows(rows, points, range(len(points)), pex.RC_CORNERS)
    failures = qualification.qualify_rows(rows, points, pex.RC_CORNERS)
    for row in rows:
        for corner, leg in row['pex'].items():
            delay = leg['delta']['delta_delay_ps']
            if delay is not None and delay <= 0:
                failures.append(dict(index=row['index'], rc_corner=corner, failure='nonpositive_wire_delay_shift'))
    return rows, failures


def run(work, kit, receipt):
    physical = compact.build(kit)
    gds, placements = compact.write(physical, work, root=kit)
    source = source_for(kit)
    receipt.update(area_um2=areas(work, kit, gds), layout_sha256=pex.digest(gds),
                   placement_sha256=pex.digest(placements), schematic_sha256=pex.digest(source))
    receipt['drc'] = drc(work, gds, kit)
    receipt['lvs'] = lvs(work, physical.layout, source, kit)
    if (receipt['drc']['non_density_violations'] or not receipt['lvs']['matches']
            or receipt['lvs']['layout_mos'] != 10 or receipt['lvs']['reference_mos'] != 10):
        receipt['failures'] = ['physical_verification']
        return 1

    decks, extractions = {}, {}
    receipt['extraction'] = extractions
    for corner in pex.RC_CORNERS:
        decks[corner], extractions[corner] = extract(work, kit, source, gds, placements, corner)
    receipt['ngspice'] = pex.ngspice_version(work)
    receipt['model_sha256'] = {
        name: pex.digest(kit/comparator_package.LIBRARIES/name)
        for name in sorted({name for corner, _ in pex.SMOKE_PVT for name, _ in pex.selectors(corner)})
    }
    points = pex.campaign(True, (benches.SUPPLY_V,))
    rows, point_failures = measure(work, kit, source, decks, points)
    failures = check_capacitance(extractions)
    receipt.update(rows=rows, point_failures=point_failures, controls={}, failures=failures,
                   offset_limit_mV=qualification.OFFSET_LIMIT_MV, points=len(points) * len(decks),
                   typ_capacitance_reduction=LEGACY_WIRE_CAP_F / extractions['typ']['wire_C_sum_F'])
    worst_pvt = next(point for point in points
                     if (point.corner, point.temperature_c) == ('ss', 125)
                     and point.vin_v == benches.COMPARATOR_INPUTS_V['comparator_low'])
    planted = controls(work/'controls', physical, kit, source, decks['high'], extractions['high'], worst_pvt)
    receipt['controls'] = planted
    failures.extend(name for name, status in EXPECTED_CONTROLS.items() if planted[name]['status'] != status)
    return int(bool(failures or point_failures))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--smoke', action='store_true', required=True, help='Run the 27-point smoke campaign')
    parser.add_argument('--out', required=True, type=Path, help='JSON receipt destination')
    parser.add_argument('--kit', type=Path, default=KIT, help='Installed PDK')
    args = parser.parse_args(argv)
    build = ROOT/'build'
    build.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='comparator-compact-', dir=build))
    receipt = dict(schema_version=1)
    try:
        status = run(work, args.kit.resolve(), receipt)
    except (CLIError, EvidenceError, KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        receipt['failure'] = 'native_execution_or_invalid_evidence'
        status = 2
    receipt['status'] = status
    write_json(args.out, receipt)
    print(f'Compact comparator status {status}. Native logs and layout in {work.relative_to(ROOT)}')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
