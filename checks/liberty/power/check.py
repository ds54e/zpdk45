# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure a pilot and compare power by term in both OpenSTA timing views."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
from itertools import product
from pathlib import Path
import sys
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import CheckFailure, capped_omp_thread_limit, job_budget, main, write_json
from checks.digital.power import fixture, functional, sta
from generators.digital.liberty.characterize.release import filename
from generators.digital.liberty.config import CORNERS, ROOT
from generators.digital.power import bench, record, run
from generators.digital.power.inventory import PILOT, TIES, plan
from generators.digital.power.liberty import views as power_views
from generators.digital.power.method import FIXTURE, READER, agreement
from checks.liberty.power import controls, replay


def quarter_rate_leakage_note(rows):
    deltas = (f'{row["leakage_independence"]["ff1"]["relative_error"]:+.2%} at '
              f'{row["corner"].upper()}' for row in rows
              if (row['mode'], row['timing_view']) == ('quarter_rate', 'max'))
    return ('At quarter rate, OpenSTA weights data and stored values independently. '
            'The measured flip-flop leakage differences from the state-occupancy prediction were '
            + ', '.join(deltas) + '. The flip-flop and design differences are recorded as '
            'diagnostics. The reader lookups and metered totals are checked in this window. '
            'The frozen leakage band (1 nW or 10%, whichever is larger) gates every other '
            'leakage comparison.')


def power_check(work, timing=ROOT/'liberty', pilot=None):
    jobs = job_budget()
    binary = bench.simulator()
    sta_version = subprocess.check_output([str(sta.binary()), '-version'], text=True).strip()
    if sta_version != '3.1.0':
        raise ValueError(f'Expected pinned OpenSTA 3.1.0, got {sta_version}')
    specs = plan(PILOT)
    if pilot is None:
        pilot = work/'pilot'
        with capped_omp_thread_limit(bench.ENV):
            run.run(pilot, timing, binary, specs, CORNERS, jobs)
    identities = record.binding(timing, binary, specs)
    pieces_dir = pilot/'pieces'
    pieces = record.campaign(pieces_dir, specs, identities, False)
    native = work/'consumer'
    all_cells, views = power_views.assemble(work/'views', timing, specs, identities, pieces, False)
    base_by_corner = {corner: (timing/filename(corner, 'max')).read_text() for corner in CORNERS}
    faults = controls.receipt_controls(work/'controls', pieces_dir, specs, identities, pieces)
    errors = []
    functional_result = functional.verify(work/'functional')
    write_json(work/'functional.json', functional_result)
    faults += controls.structural(base_by_corner['tt'], all_cells['tt'])

    reference = {(corner, mode): fixture.reference(mode, corner, specs, pieces)
                 for corner, mode in product(CORNERS, fixture.MODES)}
    reader = {(corner, mode): fixture.reader_reference(mode, corner, pieces, *expected)
              for (corner, mode), expected in reference.items()}
    caps = {corner: fixture.contract_cap_pf(views[corner, 'max']) for corner in CORNERS}

    def meter(case):
        corner, mode = case
        return case, fixture.metered(native/corner/mode/'meter', binary, corner, mode, caps[corner])

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        cyclers = dict(pool.map(meter, reference))
    rows = []
    for corner, view, mode in product(CORNERS, ('min', 'max'), fixture.MODES):
        lib = views[corner, view]
        if fixture.contract_cap_pf(lib) != caps[corner]:
            raise ValueError('Receiver capacitance differs by timing view')
        wave = fixture.vcd(mode)
        act = fixture.count_vcd(wave, mode)
        measured, ann = sta.execute(native/corner/mode/view, lib, mode, wave)
        expected, _ = reference[corner, mode]
        reader_expected, internal_magnitude = reader[corner, mode]
        cycle = cyclers[corner, mode]
        leakage_independence = {}
        for inst, expected_terms in expected.items():
            for term in sta.TERMS:
                # The reader accumulates single-precision contributions. For
                # signed energies, bound rounding before cancellation.
                numeric = (max(READER[0], READER[1]*internal_magnitude[inst]), READER[1]
                           ) if term == 'internal' else READER
                if not agreement(measured[inst][term], reader_expected[inst][term], numeric):
                    errors.append(f'{corner}/{view}/{mode}/{inst}: OpenSTA {term} lookup differs')
                actual, predicted = measured[inst][term], expected_terms[term]
                within_band = agreement(actual, predicted, FIXTURE[term])
                if mode == 'quarter_rate' and term == 'leakage' and inst in ('ff1', 'Total'):
                    # The reader uses marginal D and Q duties for leakage.
                    # Their correlation makes this an occupancy diagnostic.
                    leakage_independence[inst] = dict(
                        opensta_w=actual, state_occupancy_w=predicted,
                        relative_error=(actual-predicted)/predicted, within_frozen_band=within_band,
                        frozen_absolute_band_w=FIXTURE['leakage'][0],
                        frozen_relative_band=FIXTURE['leakage'][1])
                elif not within_band:
                    errors.append(f'{corner}/{view}/{mode}/{inst}: fixture {term} prediction differs')
            independently_metered = cycle['total_w'] if inst == 'Total' else cycle['supply_w'][inst]
            if not agreement(expected_terms['total'], independently_metered, FIXTURE['total']):
                errors.append(f'{corner}/{view}/{mode}/{inst}: event-rate total differs from metered cycle')
            if not agreement(measured[inst]['total'], independently_metered, FIXTURE['total']):
                errors.append(f'{corner}/{view}/{mode}/{inst}: OpenSTA total differs from metered cycle')
        rows.append(dict(corner=corner, timing_view=view, mode=mode, voltage_v=CORNERS[corner][0],
                         temperature_c=CORNERS[corner][1], model=bench.power_model(corner),
                         parasitics='lumped loads plus Liberty receiver capacitance',
                         verilog_sha256=sha256(fixture.verilog().encode()).hexdigest(),
                         activity_sha256=sha256(wave.encode()).hexdigest(), scope=fixture.SCOPE,
                         activity={pin: asdict(a) for pin,a in act.items()}, annotations=ann,
                         expected_w=expected, reader_expected_w=reader_expected,
                         leakage_independence=leakage_independence,
                         internal_magnitude_w=internal_magnitude,
                         opensta_w=measured, metered=cycle))
    write_json(work/'fixture-results.json', rows)
    faults += controls.native(work/'controls', base_by_corner['tt'], all_cells['tt'],
                              {mode: reference['tt',mode][0] for mode in fixture.MODES},
                              reader['tt', 'q_toggling'][0])
    for row in rows:
        if (row['timing_view'], row['mode']) == ('max', 'quarter_rate'):
            corner = row['corner']
            faults.append(controls.quarter_rate(
                work/'controls'/corner/'clock_conditions', base_by_corner[corner],
                all_cells[corner], pieces['DFF_X1', corner], specs['DFF_X1'], row))
    write_json(work/'controls.json', faults)
    errors += ['Control undetected: '+f['name'] for f in faults if not f['detected']]

    tie_results = []
    for name, corner in product(TIES, CORNERS):
        spec = plan((name,))[name]
        target = work/'ties'/name/corner
        bench.prepare(target, name, corner)
        with capped_omp_thread_limit(bench.ENV):
            result, _ = bench.static(target, binary, name, spec, corner, {}, int(name == 'TIEHI'))
        tie_results.append(dict(name=name, corner=corner, **result))
    write_json(work/'ties.json', tie_results)

    checks = replay.sample(work/'replay', binary, specs, pieces, jobs)
    worst = {tag: max((row for row in checks if row['case'] == tag),
                      key=lambda row: row['absolute_j']) for tag in ('low', 'high', 'interior')}
    write_json(work/'replay.json', dict(samples=checks, worst_absolute=worst))
    errors += [f'{x["corner"]}/{x["name"]}/{x["case"]}: independent replay differs'
               for x in checks if not x['passed']]
    counts = dict(pieces=len(pieces), events=sum(len(p['events']) for p in pieces.values()),
                  leakage_states=sum(len(p['leakage']) for p in pieces.values())+len(tie_results),
                  functional_samples=functional_result['samples'], independent_replays=len(checks), independent_passed=sum(x['passed'] for x in checks),
                  power_reports=len(rows), annotated_pins_per_report=len(fixture.TRACE),
                  controls_detected=sum(f['detected'] for f in faults), controls=len(faults))
    versions = dict(ngspice='44.2', opensta=sta_version)
    if errors:
        raise CheckFailure(errors, counts, versions)
    return dict(counts=counts, tool_versions=versions, limits=[
        'Predictive power pilot with lumped capacitance.',
        'Four standard cells measured. The fixture covers both holding and capturing at the flip-flop.',
        'Clock-pin energy uses the stored-state baseline. High-phase data energy includes the '
        'excess for a subsequent clock fall with different data and stored values.',
        quarter_rate_leakage_note(rows),
        'Reset-to-Q has a falling-only output arc. Production reader accuracy for this arc remains open.',
    ])


if __name__ == '__main__':
    raise SystemExit(main('liberty/power', power_check))
