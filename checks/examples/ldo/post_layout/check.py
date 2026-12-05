# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Require the installed LDO to meet its bench limits before and after extraction."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal
from tempfile import mkdtemp
from uuid import uuid4

from checks.common import CheckFailure, ROOT, job_budget, main
from checks.examples.conditions import probe, selection
from checks.examples.conditions.check import references_for
from checks.examples.ldo import measure
from checks.examples.ldo.conditions import check as conditions
from checks.examples.ldo.post_layout import extraction
from checks.examples.ldo.views import check as views
from checks.pex.layout_rc import check as wire
from checks.pex.post_sim.check import verify_saved_inputs
from env.lock import load_lock
from examples.analog.ldo import bench, generate
from examples.analog.schematic import selectors
from generators.klayout import release
from generators.pex import corners
from models.passive.generate import Inputs

NAME = 'examples/ldo/post_layout'


@dataclass(frozen=True)
class Simulation:
    point: selection.Condition
    score: measure.Score
    traces: dict
    paths: dict
    directory: Path


@dataclass(frozen=True)
class BenchRunner:
    kit: Path
    work: Path
    spec: dict
    executable: Path
    version: str
    references: dict
    resistances: dict

    def run(self, point, path, identity):
        """Use the same saved-deck checks, probe and bench for each circuit."""
        extraction.verify_files(identity)
        source = extraction.read_saved(path)
        circuit = source.decode('ascii')
        # The deck generator selects the stimulus using the frozen electrical
        # point. The verified circuit already carries the wire selection.
        case = bench.select_case(self.spec, 'schematic', point.corner, point.temperature_c)
        cards = selection.select(point, self.kit)
        libdir = self.kit/views.LIBRARIES
        libraries = {(libdir/name, section): extraction.read_saved(libdir/name)
                     for name, section in selectors(point.corner)}
        decks = {}
        for acquisition in bench.acquisitions(self.spec):
            token = 'run_' + uuid4().hex
            wrapper = conditions.selected_bench(self.spec, case, acquisition, circuit, libdir, token, cards)
            decks[acquisition] = conditions.BatchDeck(token, conditions.add_probes(wrapper))

        prepared = conditions.PreparedCase(point, cards, decks)
        run = Path(mkdtemp(prefix=f'{point.corner}-{path.stem}-', dir=self.work))
        traces, paths = {}, {}
        for index, (acquisition, deck) in enumerate(decks.items()):
            invocation = probe.simulate(self.executable, run, f'{index}-{acquisition.kind}', deck.text)
            verify_saved_inputs(invocation.directory/'circuit.cir', deck.text, path, source, libraries)
            trace, reading = conditions.read_acquisition(prepared, acquisition, invocation, self.version)
            temp = point.temperature_c
            result = probe.evaluate(point, reading, self.references[temp], self.resistances[temp])
            if result.diagnostics:
                raise ValueError(f'{acquisition.kind}: {", ".join(result.diagnostics)}')
            traces[acquisition], paths[acquisition] = trace, invocation.directory
        extraction.verify_files(identity)
        return Simulation(point, measure.assess(self.spec, traces), traces, paths, run)


def scorer_case(simulation, spec, view, rc=None):
    point = simulation.point
    case = bench.select_case(spec, view, point.corner, point.temperature_c, rc)
    return measure.CaseRun(case, simulation.score, simulation.directory, {})


def extra_pair(spec, before, after):
    """Score the same paired limits at an additional wire corner."""
    left, right = before.score.measured, after.score.measured
    dc = max(abs(Decimal(str(a)) - Decimal(str(b)))
             for row_a, row_b in zip(left['dc']['vout_v'], right['dc']['vout_v'], strict=True)
             for a, b in zip(row_a, row_b, strict=True))
    faults = ['matched_dc'] if dc > Decimal(str(spec['matched']['dc_v'])) else []
    phase = {}
    for load in spec['ac']['load_a']:
        a, b = (view['ac'][load]['phase_margin_deg'] for view in (left, right))
        if a is None or b is None:
            phase[load] = None
            faults.append(f'matched_phase_margin_unavailable/{load:g}')
        else:
            delta = abs(Decimal(str(a)) - Decimal(str(b)))
            phase[load] = float(delta)
            if delta > Decimal(str(spec['matched']['phase_margin_deg'])):
                faults.append(f'matched_phase_margin/{load:g}')
    return measure.Score(dict(maximum_dc_delta_v=float(dc), phase_margin_delta_deg=phase), tuple(faults))


def without_fall_recovery(spec, traces):
    """Leave both trace endpoints intact while removing the fall recovery interval."""
    acquisition = bench.Acquisition('transient')
    header, *rows = traces[acquisition].wave.splitlines()
    cfg = spec['transient']
    start = cfg['ramp_start_s'][1] + cfg['ramp_duration_s']
    remaining = [row for row in rows if not start <= float(row.split()[0]) < start + cfg['recovery_s']]
    return {**traces, acquisition: measure.Trace('\n'.join([header, *remaining, '']))}


def expect_rejection(name, expected, action):
    try:
        action()
    except ValueError as exc:
        if str(exc).startswith(expected):
            return dict(control=name, detected=True, diagnostic=str(exc))
        raise AssertionError(f'{name}: expected {expected}, got {exc}') from exc
    raise AssertionError(f'{name}: fault was accepted')


def fault_measurement(spec, simulation, series_ohm):
    dc = simulation.score.measured['dc']
    load = spec['dropout']['load_a']
    samples = dc['vout_v'][dc['load_a'].index(load)]
    lower = spec['interface']['vref_v'] - spec['dc']['accuracy_v']
    if ('dc_accuracy' not in simulation.score.failed_checks
            or not all(value < lower for value in samples)):
        raise AssertionError('series landing control did not fail the full-load DC output band')
    return dict(control='series_output_landing', detected=True, diagnostic='dc_accuracy',
                corner=simulation.point.corner, temperature_c=simulation.point.temperature_c,
                load_a=load, series_ohm=series_ohm, series_drop_v=series_ohm*load,
                vin_v=dc['vin_v'], vout_v=samples, lower_v=lower,
                completed_analyses=len(simulation.traces))


def report_run(simulation, path, work, rc=None):
    return dict(corner=simulation.point.corner, temperature_c=simulation.point.temperature_c,
                rc_corner=rc, netlist=str(path.relative_to(work)),
                batches={f'{acq.kind}/{acq.load_a:g}' if acq.load_a is not None else acq.kind:
                         str(directory.relative_to(work)) for acq, directory in simulation.paths.items()},
                failed_checks=list(simulation.score.failed_checks), **simulation.score.measured)


def extrema(rows):
    def values(key, samples, select):
        measurements = [(value, case) for case, row in rows.items() for value in samples(row)
                        if value is not None]
        if not measurements:
            return {key: None}
        value, case = select(measurements)
        return {key: dict(value=value, case=case)}

    def vary(key, samples):
        return {**values(f'minimum_{key}', samples, min), **values(f'maximum_{key}', samples, max)}

    return dict(
        **vary('dc_output_v', lambda row: (v for sweep in row['dc']['vout_v'] for v in sweep)),
        **values('maximum_dc_error_v', lambda row: [row['dc']['maximum_error_v']], max),
        **values('maximum_line_span_v', lambda row: [row['dc']['maximum_line_span_v']], max),
        **values('maximum_load_span_v', lambda row: [row['dc']['maximum_load_span_v']], max),
        **vary('iq_a', lambda row: row['dc']['iq_range_a']),
        **values('maximum_dropout_headroom_v', lambda row: [row['dropout']['headroom_v']], max),
        **values('minimum_loop_gain_v_v', lambda row: (a['low_frequency_gain_v_v'] for a in row['ac'].values()), min),
        **vary('unity_gain_hz', lambda row: (a['unity_gain_hz'] for a in row['ac'].values())),
        **vary('phase_margin_deg', lambda row: (a['phase_margin_deg'] for a in row['ac'].values())),
        **values('maximum_load_step_excursion_v', lambda row: [row['transient']['maximum_excursion_v']], max),
        **values('maximum_load_step_recovery_s', lambda row: row['transient']['recovery_s'], max),
    )


def simulate_matrix(runner, paths, extracted, identity, measurements):
    spec = runner.spec
    schematic, matched, errors, baseline = [], [], [], {}
    for point, condition in zip(conditions.approved_points(spec), spec['cases'], strict=True):
        key = f'{point.corner}/{point.temperature_c}'
        source = paths[point.corner]
        before = runner.run(point, source, identity)
        baseline[point] = before
        schematic.append(scorer_case(before, spec, 'schematic'))
        measurements['schematic'][key] = report_run(before, source, runner.work)
        for selector, rc in extracted.items():
            label = f'{key}/{selector}'
            after = runner.run(point, rc.path, rc.identity)
            measurements['extracted'][label] = report_run(after, rc.path, runner.work, selector)
            if selector == condition['routed_rc']:
                matched.append(scorer_case(after, spec, 'extracted', selector))
            else:
                comparison = extra_pair(spec, before, after)
                measurements['paired'][label] = comparison.measured
                errors.extend(f'{label}/extracted/{fault}' for fault in after.score.failed_checks)
                errors.extend(f'{label}/{fault}' for fault in comparison.failed_checks)

    approved = measure.compare_views(schematic, matched, spec_path=runner.kit/views.SPEC)
    for case in matched:
        key = f'{case.case.corner}/{case.case.temperature_c}'
        measurements['paired'][f'{key}/{case.case.routed_rc}'] = approved.measured[key]
    errors.extend(approved.failed_checks)
    return errors, schematic, matched, baseline


def run(work):
    work = Path(mkdtemp(prefix='run-', dir=work)).resolve()
    kit, spec = views.relocate(ROOT/'build/pdk', work)
    env = views.kit_environment(kit, work)
    simulator, version = probe.pinned_ngspice()
    versions = {pin['name']: pin['version'] for pin in load_lock() if pin['name'] in ('ngspice', 'xschem', 'klayout')}
    views.native_version(work, env, versions['xschem'])
    design = generate.load_design(kit/views.EXAMPLE/'design.json', spec, kit)
    installed = (kit/views.EXAMPLE/'netlist/ldo.spice').read_text()
    views.verified_netlist(installed, design, kit)
    paths, native = {}, {}
    inputs = [kit/'tech/kit.json', kit/views.SPEC, kit/views.EXAMPLE/'design.json',
              kit/views.EXAMPLE/'netlist/ldo.spice', kit/views.EXAMPLE/'netlist/ldo.json',
              kit/'libs.tech/klayout/drc/zpdk45.drc', kit/corners.INSTALLED, kit/'libs.tech/pex/rules.json']
    inputs.extend(kit/'tech'/f'{name}.json' for name in ('layers', 'rules', 'stack'))
    for row in spec['cases']:
        corner = row['corner']
        native[corner] = views.netlist_schematic(kit, corner, work, env)
        path = native[corner].with_name('guarded.spice')
        path.write_text(views.verified_netlist(native[corner].read_text(), design, kit, corner), encoding='ascii')
        paths[corner] = path
        inputs.extend([native[corner], path, kit/views.EXAMPLE/f'schematic/{corner}/LDO.sch'])
        inputs.extend(kit/views.LIBRARIES/name for name, _ in selectors(corner))
    inputs.extend(kit/views.EXAMPLE/'schematic'/name for name in ('analog_port.sym', 'xschemrc'))
    identity = extraction.fingerprints(inputs)

    drawing, pins, drc, lvs, physical = extraction.replay_mask(
        kit, work, env, design, native['tt'], paths['tt'])
    identity.update(physical)
    counts = dict(mask_ports=len(pins), drc_violations=sum(drc['violations_by_rule'].values()),
                  density_warnings=sum(drc['density_by_rule'].values()),
                  layout_devices=sum(lvs['device_classes'].values()), rc_corners=0,
                  schematic_cases=0, extracted_cases=0, paired_cases=0, negative_controls=0)
    measurements = dict(kit_version='.'.join(map(str, release.kit_version(kit/'tech'))),
                        directory=str(work.relative_to(ROOT)),
                        mask_ports=pins, drc=drc, lvs=lvs, extraction={},
                        schematic={}, extracted={}, paired={}, controls=[])
    if counts['drc_violations'] or not (lvs['match'] and lvs['dimensions_match'] and lvs['connectivity_match']):
        raise CheckFailure(['LDO mask did not pass public DRC and LVS'], counts, versions, measurements=measurements)

    reference = extraction.schematic_reference(drawing.schematic, kit, pins)
    for path in paths.values():
        if extraction.schematic_reference(path, kit, pins) != reference:
            raise ValueError('Xschem corners do not describe one guarded LDO')
    extracted = {}
    for selector in wire.CORNERS:
        rc = extraction.extract(drawing, reference, selector, kit, work, env, identity)
        multiplier = corners.load_corner(selector, kit_root=kit).interconnect_c_multiplier
        wire.compare_capacitances(rc.deck, extracted.get('typ', rc).deck, float(multiplier))
        extracted[selector] = rc
        measurements['extraction'][selector] = dict(**rc.measurements,
                                                     sha256=extraction.relative_ids(rc.identity, work))
        counts['rc_corners'] += 1

    temperatures = {point.temperature_c for point in conditions.approved_points(spec)}
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        reference_points = [selection.Condition(corner, temp)
                            for temp in sorted(temperatures) for corner in probe.CORNERS]
        references = references_for(pool, simulator, work, kit, reference_points)
    technology = Inputs()
    resistances = {temp: probe.expected_resistance(technology, temp) for temp in temperatures}
    runner = BenchRunner(kit, work, spec, simulator, version, references, resistances)
    errors, schematic, matched, baseline = simulate_matrix(runner, paths, extracted, identity, measurements)
    counts.update(schematic_cases=len(schematic), extracted_cases=len(measurements['extracted']),
                  paired_cases=len(measurements['paired']))
    measurements['extrema'] = {view: extrema(measurements[view]) for view in ('schematic', 'extracted')}
    comparisons = measurements['paired']
    dc_delta, dc_case = max((row['maximum_dc_delta_v'], key) for key, row in comparisons.items())
    phases = [(value, key, load) for key, row in comparisons.items()
              for load, value in row['phase_margin_delta_deg'].items() if value is not None]
    measurements['extrema']['paired'] = dict(maximum_dc_delta_v=dict(value=dc_delta, case=dc_case))
    if phases:
        phase, phase_case, load = max(phases)
        measurements['extrema']['paired']['maximum_phase_delta_deg'] = dict(value=phase, case=phase_case, load_a=load)
        counts['maximum_phase_change_deg'] = round(phase, 3)
    counts['maximum_dc_change_uV'] = round(dc_delta*1e6, 3)
    minimum = measurements['extrema']['extracted']['minimum_phase_margin_deg']
    if minimum is not None:
        counts['minimum_extracted_phase_margin_deg'] = round(minimum['value'], 3)

    controls = measurements['controls']
    point = next(point for point in baseline if point.corner == 'tt')
    typical = extracted['typ']
    spec_path = kit/views.SPEC
    try:
        substitute = work/'schematic-substitution.spice'
        substitute.write_bytes(extraction.read_saved(paths['tt']))
        expected = {**typical.identity, substitute: typical.identity[typical.path]}
        controls.append(expect_rejection('schematic_substitution', 'saved input identity changed',
            lambda: extraction.verify_output(substitute, expected, reference, 'typ', kit,
                                             typical.path.with_suffix('.report.json'))))
        controls.append(expect_rejection('stale_corner', "extracted tt: expected routed RC 'typ'",
            lambda: measure.compare_views(schematic, [replace(row, case=replace(row.case, routed_rc='high'))
                if row.case.corner == 'tt' else row for row in matched], spec_path=spec_path)))
        controls.append(expect_rejection('missing_fall_recovery', 'transient_time_step',
            lambda: measure.assess(spec, without_fall_recovery(spec, baseline[point].traces))))
        controls.append(expect_rejection('duplicate_case', 'case_inventory: duplicate extracted',
            lambda: measure.compare_views(schematic, [*matched, matched[0]], spec_path=spec_path)))
        diagnostic = work/'series-output-landing.spice'
        resistance = extraction.output_fault(typical, diagnostic)
        fault = runner.run(point, diagnostic, {**typical.identity, **extraction.fingerprints((diagnostic,))})
        controls.append(dict(fault_measurement(spec, fault, 10000), rc_corner=typical.corner,
                             measured_route_ohm=resistance))
    except (ValueError, AssertionError) as exc:
        errors.append(str(exc))
    counts['negative_controls'] = len(controls)
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    raise SystemExit(main(NAME, run))
