#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check installed IO views, closed rails, pad rules and clamp behavior."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from importlib.metadata import version
from math import isfinite
import os
import re

from checks.common import ROOT, CheckFailure, guarded_spice_command, job_budget, main, write_json
from checks.io import segmented
from checks.io.fixtures import (antenna, diode_fault, drawn, oriented, pad_rules, plate_label,
                                rail_pair, ring, short_core_to_ground, single_supply_core_cut,
                                supply_measurements, supply_ring, wrong_core_pin)
from checks.io.spice import characterize
from checks.io.verilog import check_verilog
from checks.io.views import check_installed_gds, check_views, rail_paths
from env.check_tools import guarded_command, guarded_run, rejected_output_notes
from env.lock import load_lock
from generators.io.cells import Diode, SPECS, build
from generators.io.frame import CORE_SUPPLIES, SUPPLIES, Frame
from generators.io.resistance import SUPPLY_PATH_LIMIT_OHM
from generators.io.views import LIBRARY, write_gds
from generators.klayout import generate, netlist_ref, release
from generators.klayout.manifest import check_python, check_version, executable, validate_manifest
from tools.zpdk45_drc import report_complete, report_counts


# Logic-ring DRC took 9.3089 s with two processes, the longest pad check.
IO_LAYOUT_HANG_SECONDS = 35
# The isolated ngspice clamp sweep took 0.005 s.
CLAMP_HANG_SECONDS = 60
# OpenROAD, ngspice and Yosys version probes took at most 0.034 s.
IO_VERSION_HANG_SECONDS = 60


@dataclass(frozen=True)
class Case:
    name: str
    layout: Path
    violations: dict | None = None
    netlist: Path | None = None
    top: str | None = None
    reference: Path | None = None
    mismatch: bool = False
    mixed: bool = False

    @property
    def kind(self):
        return 'lvs' if self.netlist or self.reference else 'drc'

    @property
    def control(self):
        return bool(self.violations) or self.mismatch


def fixtures(out, library, cells):
    check_installed_gds(out, library, cells)

    def layout(name, cell):
        path = out / (name + '.gds')
        write_gds(cell, path)
        return path

    frame = Frame()
    ana = cells['IO_ANA']
    ana_cdl = library/'cdl/IO_ANA.cdl'
    installed = library/'cdl'/f'{LIBRARY}.cdl'
    cases = []
    for name, cell in cells.items():
        gds = library/'gds'/f'{name}.gds'
        for turns in range(4):
            identity = f'{name}-R{turns*90}'
            cases.append(Case(identity, layout(identity, oriented(cell, turns)) if turns else gds))
        cases.append(Case(name, gds, netlist=library/'cdl'/f'{name}.cdl', top=name))

    counts = {}
    for identity, (design, circuit, placements) in (
            ('ring', ring(cells)), ('logic-ring', ring(cells, logic=True)),
            ('supply-ring', supply_ring(cells))):
        ring_gds = layout(identity, design)
        ring_cdl = out/f'{identity}.cdl'
        ring_cdl.write_text(installed.read_text()+circuit)
        cases += [Case(identity, ring_gds),
                  Case(identity, ring_gds, netlist=ring_cdl, top=design.name)]
        paths = rail_paths(ring_gds, design.name, frame)
        assert paths.keys() >= {'VSS', 'VDD'}, 'Missing ring rail'
        if identity != 'logic-ring':
            assert paths.keys() == {'VSS', 'VDD'}, 'Unexpected rail label in the plain ring'
        ground, power = paths['VSS'], paths['VDD']
        assert ground[1] == power[1] == 1 and ground != power, (
            'Ring rails must form two independent closed loops')
        prefix = identity.replace('-', '_')
        counts.update({f'{prefix}_{key}': value for key, value in dict(
            width_um=design.width*float(frame.inputs.dbu_nm)/1000,
            height_um=design.height*float(frame.inputs.dbu_nm)/1000, cells=len(placements),
            pads=len(drawn(design, 'pad', frame)),
            diodes=sum(isinstance(d, Diode) for _, name in placements for d in cells[name].devices),
            closed_rails=2).items()})
        if identity == 'supply-ring':
            shorted = short_core_to_ground(cells['IO_CVSS'], frame)
            fault, _, _ = supply_ring({**cells, shorted.name: shorted})
            cases.append(Case('core-plate-rail-short', layout('core-plate-rail-short', fault),
                              netlist=ring_cdl, top=design.name, mismatch=True))
    for identity, cell, rule in pad_rules(ana):
        cases.append(Case(identity, layout(identity, cell), {rule: 1} if rule else None))

    rail = cells['IO_FILL_1']
    intact = layout('rails-abutted', rail_pair(rail))
    broken = layout('rail-broken', rail_pair(rail, broken=True))
    for path in (intact, broken):
        ends = rail_paths(path, rail.name, frame)
        assert ends['VSS_0'] == ends['VSS_1'], 'Abutted ground rail is open'
        assert (ends['VDD_0'] == ends['VDD_1']) == (path == intact), (
            'Rail-break fixture did not separate the two power rail ends')
        assert ends['VSS_0'] not in (ends['VDD_0'], ends['VDD_1']), 'Abutted rails are shorted'
    cases += [Case('rails-abutted', intact),
              Case('rail-broken', broken, {'METAL3.2': 1, 'METAL3.5': 2,
                                           'METAL3.6': 2, 'METAL3.7': 2})]

    # CDL has one logical ANA pin. A temporary second label tests that the
    # exposed plate and the core access are on that same extracted net.
    spec, ignored = netlist_ref.parse(ana_cdl.read_text(), ana.name)
    assert not ignored
    next(net for net in spec['expected_nets'] if net == ['ANA']).append('PAD')
    reference = out/'plate-reference.json'
    reference.write_text(netlist_ref.dumps(spec))
    tapped = plate_label(ana)
    cut_layer = next(row['via_layer'] for row, upper in
                     zip(frame.inputs.stack, frame.inputs.stack[1:]) if upper.get('layer') == 'metal10')
    via, = drawn(tapped, cut_layer, frame)
    missing = replace(tapped, rectangles=tuple(r for r in tapped.rectangles if r != via))
    cases += [
        Case('plate-via-connected', layout('plate-via-connected', tapped), reference=reference),
        Case('missing-pad-via', layout('missing-pad-via', missing), reference=reference, mismatch=True),
    ]
    for identity, cell in (
        ('missing-diode', diode_fault(ana, remove=('VSS',))),
        ('diodes-exchanged', diode_fault(ana, exchange=SUPPLIES)),
        ('wrong-core-pin', wrong_core_pin(ana)),
    ):
        cases.append(Case(identity, layout(identity, cell), netlist=ana_cdl, top=ana.name, mismatch=True))

    for identity, remove in (('gate-with-clamps', ()),
                             ('gate-with-upper-clamp', ('VSS',)),
                             ('gate-without-clamps', ('VSS', 'VDD'))):
        cell = antenna(diode_fault(ana, remove=remove))
        cases.append(Case(identity, layout(identity, cell), {'METAL10_ANTENNA': 1} if remove else None))

    bidir = cells['IO_BIDIR']
    bidir_cdl = library/'cdl/IO_BIDIR.cdl'
    clamp_shapes = set(ana.rectangles) - set(diode_fault(ana, remove=('VSS',)).rectangles)
    without_clamp = replace(bidir, rectangles=tuple(r for r in bidir.rectangles if r not in clamp_shapes))
    for identity, cell in (
        ('logic-enable-cut', build(bidir.name, _logic_fault='enable_cut')),
        ('logic-output-finger-missing', build(bidir.name, _logic_fault='missing_output_finger')),
        ('logic-clamp-missing', without_clamp),
    ):
        cases.append(Case(identity, layout(identity, cell), netlist=bidir_cdl, top=bidir.name,
                          mismatch=True))
    return cases, counts


def execute(out, case, deck, rules):
    kind = case.kind
    report = out / (case.name + ('.lyrdb' if kind == 'drc' else '.lvsdb'))
    argv = [executable('python'), ROOT/'tools'/f'zpdk45_{kind}.py',
            '--layout', case.layout, '--report', report]
    if case.netlist:
        argv += ['--mixed-netlist' if case.mixed else '--netlist', case.netlist, '--cell', case.top]
    if case.reference:
        argv += ['--reference', case.reference]
    result = guarded_run(argv, operation=f'{case.name} IO {kind.upper()}', capture_output=True, text=True,
                         timeout=IO_LAYOUT_HANG_SECONDS, fresh=(report,), expected_exit=int(case.control),
                         env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
    (out/f'{case.name}-{kind}.log').write_text(result.stdout+'\n'+result.stderr)
    assert result.returncode == int(case.control), '. '.join((
        f'{case.name}: unexpected {kind} exit {result.returncode}',
        *rejected_output_notes(report, relative_to=ROOT)))
    assert report.is_file() and report.stat().st_size, f'{case.name}: missing {kind} report'
    record = dict(name=case.name, kind=kind, control=case.control)
    if kind == 'lvs':
        status = 'mismatch' if case.mismatch else 'match'
        assert f'LVS: {status} (connectivity and drawn device parameters)' in result.stdout.splitlines(), (
            f'{case.name}: missing LVS result')
    else:
        report_complete(report, deck, rules)
        markers, warnings = report_counts(report, rules)
        actual = {rule: count for rule, count in markers.items() if rule not in warnings}
        assert actual == (case.violations or {}), f'{case.name}: unexpected DRC markers {actual}'
        record.update(violations=actual, density_min_warnings=markers['PRJ.DENSITY.1'],
                      density_max_warnings=markers['PRJ.DENSITY.2'])
        if case.name == 'plate-only':
            assert (record['density_min_warnings'], record['density_max_warnings']) == (9, 1), (
                'An isolated metal10 plate should have one maximum-density warning')
    return record


class ClampVectorError(AssertionError):
    """The clamp print table declared unexpected vectors."""


def read_clamp_table(log):
    lines = log.splitlines()
    headers = [index for index, line in enumerate(lines) if line.split()[:1] == ['Index']]
    assert headers, 'Missing clamp table header (expected Index i-sweep v(ana))'
    if len(headers) > 1:
        first, second = (lines[index].strip() for index in headers[:2])
        raise AssertionError(f'Second clamp table header: {second!r} (first header: {first!r})')
    header_index, = headers
    header = lines[header_index]
    if header.split() != ['Index', 'i-sweep', 'v(ana)']:
        raise ClampVectorError(f'Wrong clamp table vectors: expected Index i-sweep v(ana), got {header.strip()}')
    table = iter(lines[header_index + 1:])
    assert re.fullmatch(r'-+', next(table, '').strip()), 'Missing separator below the clamp table header'

    rows = []
    for index, line in enumerate(table):
        if not line.strip():
            break
        assert index < 3, f'Extra clamp table row after index 2: {line.strip()!r}'
        fields = line.split()
        assert len(fields) == 3, f'Clamp table row {index} must have three columns: {line.strip()!r}'
        assert fields[0] == str(index), f'Wrong clamp table row index: expected {index}, got {fields[0]!r}'
        numbers = fields[1:]
        assert all('_' not in number for number in numbers), (
            f'Invalid numeric value in clamp table row {index}: underscores in {line.strip()!r}')
        try:
            row = tuple(map(Decimal, numbers))
        except InvalidOperation as error:
            raise AssertionError(f'Invalid numeric value in clamp table row {index}: {line.strip()!r}') from error
        assert all(value.is_finite() for value in row), f'Nonfinite numeric value in clamp table row {index}'
        rows.append(row)
    assert len(rows) == 3, f'Missing clamp table row: expected index {len(rows)}'

    current, voltage = zip(*rows)
    assert current == (Decimal('-1e-6'), Decimal(0), Decimal('1e-6')), 'Wrong clamp current sweep'
    drops = (-voltage[0], voltage[2]-1)
    # Project bounds for this illustrative forced-current bench only.
    assert all(Decimal('0.45') <= v <= Decimal('0.9') for v in drops) and 0 <= voltage[1] <= 1, (
        f'Clamp voltage outside the project bench bounds: {voltage}')
    return dict(current_a=list(map(float, current)), pad_voltage_v=list(map(float, voltage)))


def clamp_voltage(out, pdk, library):
    bench = out/'clamp.cir'
    model = pdk/'libs.tech/ngspice/zpdk45_passive.lib'
    cdl = library/'cdl/IO_ANA.cdl'
    bench.write_text(f'IO clamp current sweep\n.lib "{model}" typ\n.include "{cdl}"\n'
                     'VDD VDD 0 1\nXANA 0 VDD ANA IO_ANA\nIDRIVE 0 ANA 0\n'
                     '.temp 27\n.dc IDRIVE -1u 1u 1u\n.print dc v(ANA)\n.end\n')
    result = guarded_spice_command([executable('ngspice'), '-n', '-b', bench], out/'clamp.log',
                                   cwd=out, timeout=CLAMP_HANG_SECONDS)
    return read_clamp_table(result.stdout)


def check_clamp_vector_control(out):
    log = (out/'clamp.log').read_text()
    control, replacements = re.subn(
        r'(?m)^([ \t]*Index[ \t]+i-sweep[ \t]+)v\(ana\)(?=[ \t]*$)',
        r'\g<1>v(other)', log)
    assert replacements == 1, 'Clamp wrong-vector control requires one v(ana) heading'
    (out/'clamp-wrong-vector.log').write_text(control)
    try:
        read_clamp_table(control)
    except ClampVectorError:
        return
    raise AssertionError('Clamp wrong-vector control accepted v(other)')


def supply_paths(cells):
    frame = Frame()
    measured = {}
    for net in (*SUPPLIES, *CORE_SUPPLIES):
        cell = cells[f'IO_{net}']
        paths = supply_measurements(cell)
        if net in CORE_SUPPLIES:
            for rail in SUPPLIES:
                assert paths.pop(rail) == float('inf'), f'{cell.name}: plate touches {rail}'
        for port, resistance in paths.items():
            assert 0 < resistance <= SUPPLY_PATH_LIMIT_OHM, (
                f'{cell.name}: plate to {port} was {resistance:.3f} ohm')
        control = supply_measurements(single_supply_core_cut(cell, frame))
        assert isfinite(control['core']) and control['core'] > SUPPLY_PATH_LIMIT_OHM, (
            f'{cell.name}: expected a connected, high-resistance core path with one via1, got {control}')
        if net in SUPPLIES:
            assert 0 < control['rail'] <= SUPPLY_PATH_LIMIT_OHM, (
                f'{cell.name}: single core cut affected rail path: {control}')
        measured[cell.name] = dict(paths, single_core_cut=control['core'])
    return measured


def run(out):
    manifest = validate_manifest()
    check_python(manifest)
    versions = {'klayout': version('klayout')}
    check_version(versions['klayout'], manifest['tools']['klayout']['version'])
    pins = {pin['name']: pin for pin in load_lock()}
    versions['openroad'] = guarded_command([executable('openroad'), '-version'], out/'openroad-version.log',
                                          timeout=IO_VERSION_HANG_SECONDS).stdout.strip()
    check_version(versions['openroad'], pins['openroad']['components']['openroad']['version'])
    spice = guarded_command([executable('ngspice'), '--version'], out/'ngspice-version.log',
                            timeout=IO_VERSION_HANG_SECONDS)
    versions['ngspice'], = re.findall(r'\bngspice-(\d+\.\d+(?:\.\d+)?)\b', spice.stdout+spice.stderr)
    check_version(versions['ngspice'], pins['ngspice']['version'])
    yosys = guarded_command([executable('yosys'), '-V'], out/'yosys-version.log', timeout=IO_VERSION_HANG_SECONDS)
    versions['yosys'], = re.findall(r'\bYosys (\S+)', yosys.stdout)
    check_version(versions['yosys'], pins['openroad']['components']['yosys']['version'])
    pdk = ROOT/'build/pdk'
    library = pdk/'libs.ref'/LIBRARY
    cells = {name: build(name) for name in SPECS}

    cases, counts = fixtures(out, library, cells)
    deck = pdk/'libs.tech/klayout/drc/zpdk45.drc'
    rules = generate.load_tech()

    def attempt(case):
        try:
            return execute(out, case, deck, rules)
        except Exception as exc:
            return dict(name=case.name, kind=case.kind, error=str(exc) or type(exc).__name__)

    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        records = list(pool.map(attempt, cases))
    write_json(out/'cases.json', records)
    errors = [record['error'] for record in records if 'error' in record]
    complete = [record for record in records if 'error' not in record]
    clean = [record for record in complete if not record['control']]
    checks = Counter(record['kind'] for record in clean)
    counts.update(drc_clean_cases=checks['drc'], lvs_matches=checks['lvs'],
                  controls_detected=sum(record['control'] for record in complete),
                  density_min_warnings=sum(record.get('density_min_warnings', 0) for record in clean),
                  density_max_warnings=sum(record.get('density_max_warnings', 0) for record in clean))
    measured = {}
    try:
        measured['supply_paths_ohm'] = supply_paths(cells)
        counts['controls_detected'] += len(measured['supply_paths_ohm'])
    except (AssertionError, ValueError) as error:
        errors.append(str(error) or 'Supply pad resistance check failed')
    try:
        counts['views_matched'] = check_views(out, library, pdk/'libs.tech/lef/zpdk45.tech.lef')
        counts['controls_detected'] += 1
    except (AssertionError, RuntimeError, ValueError, OSError) as error:
        errors.append(str(error) or 'LEF view check failed')
    try:
        measured['clamp_dc'] = clamp_voltage(out, pdk, library)
        check_clamp_vector_control(out)
        counts['controls_detected'] += 1
    except (AssertionError, RuntimeError, ValueError, OSError) as error:
        errors.append(str(error) or 'Clamp voltage check failed')
    try:
        measured['logic_pads'] = characterize(out/'logic-spice', pdk, library)
        counts['logic_spice_corners'] = len(measured['logic_pads']['corners'])
        counts['controls_detected'] += len(measured['logic_pads']['controls'])
    except (AssertionError, RuntimeError, ValueError, OSError) as error:
        errors.append(str(error) or 'Logic pad transistor simulation failed')
    try:
        counts['verilog_samples'] = check_verilog(out, library)
        counts['controls_detected'] += 1
    except (AssertionError, RuntimeError, ValueError, OSError) as error:
        errors.append(str(error) or 'Logic pad Verilog simulation failed')
    if release.includes('devices/thkox/nfet_thkox.json'):
        from checks.io.active import run as check_banked
        from checks.io.shifters import run as check_shifters

        try:
            shifter_versions, shifter_counts, measured['shifters'] = check_shifters(out)
        except CheckFailure as error:
            shifter_versions, shifter_counts = error.versions, error.counts
            measured['shifters'] = error.measurements
            errors.append(str(error))
        except (AssertionError, RuntimeError, ValueError, OSError) as error:
            shifter_versions, shifter_counts = {}, {}
            errors.append(str(error) or 'Directional shifter check failed')
        versions.update(shifter_versions)
        counts.update({f'shifter_{key}': value for key, value in shifter_counts.items()})
        try:
            banked_versions, banked_counts = check_banked(out, pdk, deck, rules, Case, execute)
            versions.update(banked_versions)
            counts.update(banked_counts)
        except CheckFailure as error:
            counts.update(error.counts)
            errors.append(str(error))
        except (AssertionError, RuntimeError, ValueError, OSError) as error:
            errors.append(str(error) or 'Banked IO fixed-cell check failed')
    try:
        segmented_counts, paths = segmented.run(out/'segmented', pdk, deck, rules, Case, execute)
        counts.update(segmented_counts)
        measured['segmented_supply_paths_ohm'] = paths
    except CheckFailure as error:
        counts.update(error.counts)
        errors.append(str(error))
    except (AssertionError, RuntimeError, ValueError, OSError) as error:
        errors.append(str(error) or 'Passive ring check failed')
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measured)
    return dict(counts=counts, tool_versions=versions, measurements=measured, limits=[
        'The pad dimensions are project values. The cells are for 1.0 V core circuits. '
        'The LEF was read in KLayout and OpenROAD. No placement flow was exercised. '
        'The circuit simulations use predictive models at 27 °C with drawn MOS '
        'junction dimensions and ideal wiring. The supply resistance estimates use '
        'nominal sheet and cut values with ideal contacts. They establish no current rating.',
        'The passive two-bank test ring checks drawn metal and local diode polarity. '
        'The diode current sweep is for the installed analog pad at 1.0 V. '
        'The passive test ring has no diode simulation, ESD evidence or current rating.'])


if __name__ == '__main__':
    raise SystemExit(main('io', run))
