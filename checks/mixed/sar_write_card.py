# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Extract and simulate the split-CDAC SRAM write counterfactual."""

from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
import json
from math import fsum
from pathlib import Path
import sys

import numpy as np

from checks.evidence_schema import validate_receipt
from checks.mixed.counterfactual_f0 import shapley, validate_diagonals
from checks.mixed.ownership_ledger import LedgerError, ParasiticOwnershipLedger
from examples.mixed.bundle_sar_write import replay
from examples.mixed.bundle_sar_write.replay import PREDICTION_REL_TOL, periodic_step
from generators.klayout.manifest import executable
from generators.mixed.mom_cdac_array import FAULTS, build
from generators.pex.layout_ports_multi import LayoutPortError, LayoutPortUnavailable, extract
from models.passive.generate import Inputs as PassiveModel
from tools.strict_io import atomic_write_file, canonical_json, safe_path

ROOT = Path(__file__).resolve().parents[2]
LIMITS = ['limit.parasitic-extraction', 'limit.passive-and-multiplier-checks']
PROBES = dict(
    guard_ring_removed=('guard_return', 'Check continuity from the p-tap ring to its quiet return.'),
    cdac_top_aggressor=('fine_overlap', 'Measure write-wire mutual capacitance to the fine bus.'),
    kelvin_return_shorted=('kelvin_continuity', 'Measure resistance between the Kelvin and write returns.'),
    msb_plate_inverted=('plate_polarity', 'Command only bit 9 and measure its physical bottom-plate polarity.'),
    sampling_window_collision=('track_aperture', 'Measure the falling sample-gate edge relative to the write current.'),
)


def capture(directory, fault):
    directory = safe_path(directory, allow_missing=True)
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    gds, cdl, report = (directory/name for name in ('sar.gds', 'sar.cdl', 'sar.lvsdb'))
    build(gds, cdl, fault=fault)
    result = extract(gds, cdl, report=report, substrate='sub', timeout=120)
    ledger = ParasiticOwnershipLedger()
    stamps = [ledger.add(f'Cpex{i}', edge) for i, edge in enumerate(result.edges)]
    block = '\n'.join(stamps)
    ledger_record = json.loads(ledger.verify_completeness(result.edges, block))
    missing = 0
    try:
        ledger.verify_completeness(result.edges, '\n'.join(stamps[1:]))
    except LedgerError as exc:
        missing = json.loads(exc.report)['missing_edges']

    # Render simulation cards from the LVS-bound device records.
    cards = []
    for device in result.devices:
        name, kind, pins, p = (device[key] for key in ('name', 'device', 'terminals', 'parameters'))
        netlist_model = kind
        if kind == 'cap_mom':
            terminals = 'AB'
            params = f'bottom={p["bottom"][5:]} top={p["top"]} fingers={p["fingers"]} L={p["L"]}'
        elif kind == 'res_poly':
            terminals = 'AB'
            params = f'W={p["W"]} L={p["L"]}'
        else:
            terminals = 'DGSB'
            netlist_model += '_x'
            params = f'w={p["W"]}n l={p["L"]}n nf={p["NF"]} m={p["M"]}'
        cards.append(f'{name} {" ".join(pins[pin] for pin in terminals)} {netlist_model} {params}')
    header = f'.subckt {result.cell} {" ".join(result.pins)}'
    device_cards = [header, *cards, f'.ends {result.cell}']
    return result, ledger_record, missing, '\n'.join([*device_cards[:-1], block, device_cards[-1]]), device_cards


def predict(result, codes):
    """Solve charge conservation at the two floating nodes before latch evaluation."""
    nodes = ('dac', 'fine')
    matrix = np.zeros((2, 2))
    drives = defaultdict(lambda: np.zeros(2))
    model = PassiveModel(ROOT)
    edges = [(pair, value) for _, pair, _, value in result.edges]
    for device in result.devices:
        if device['device'] == 'cap_mom':
            edges.append((tuple(device['terminals'].values()), model.capacitance(**device['parameters'])))
    for pair, cap in edges:
        for i, node in enumerate(nodes):
            if node in pair:
                other = pair[1-pair.index(node)]
                matrix[i, i] += cap
                if other in nodes:
                    matrix[i, nodes.index(other)] -= cap
                else:
                    drives[other][i] += cap
    gates = {d['name'].lower(): d['terminals']['G'] for d in result.devices if d['name'].lower().startswith('xhigh')}
    weights = []
    for bit in range(10):
        inverted = gates[f'xhigh{bit}'] == f'lo{bit}'
        rhs = ((-1 if inverted else 1)*replay.SWING*drives[f'p{bit}']
               + drives[f'hi{bit}'] - drives[f'lo{bit}'])
        weights.append(float(np.linalg.solve(matrix, rhs)[0]))
    return [fsum(weight for bit, weight in enumerate(weights) if code & (1 << bit)) for code in codes]


def step_decomposition(result, codes):
    fine_plates = {('dac', f'p{bit}') for bit in range(5)}
    plates = {f'p{bit}' for bit in range(10)}
    direct = tuple(edge for edge in result.edges if tuple(sorted(edge[1])) in fine_plates)
    fine = tuple(edge for edge in result.edges if 'fine' in edge[1])
    nonplate = tuple(edge for edge in fine if not plates.intersection(edge[1]) and 'dac' not in edge[1])
    without_direct = tuple(edge for edge in result.edges if edge not in direct)
    return {'dac_to_fine_plate_coupling_f': fsum(edge[3] for edge in direct),
            **{name: periodic_step(predict(replace(result, edges=edges), codes)) for name, edges in (
                ('fine_node_only_step_v', fine), ('fine_nonplate_only_step_v', nonplate),
                ('dac_to_fine_plate_only_step_v', direct),
                ('without_dac_to_fine_plate_step_v', without_direct))}}


def measure(tool, lib, trace, captured):
    result, ledger, missing, netlist, _ = captured
    codes = [k+delta for k in range(32, 1024, 32) for delta in (-2, -1, 0, 1)]
    ramp, latch = replay.simulate_ramp(tool, lib, netlist, codes)
    response, diagonals = replay.masks(tool, lib, netlist, trace)
    attributions, residual = shapley(response)
    invariance = validate_diagonals(diagonals)
    predicted = periodic_step(predict(result, codes))
    metrics = dict(
        **ramp, predicted_32_code_step_v=predicted, step_prediction_rel_tol=PREDICTION_REL_TOL,
        step_prediction_error_v=abs(ramp['measured_32_code_step_v']-predicted),
        fine_parasitics_f=fsum(e[3] for e in result.edges if 'fine' in e[1]),
        shapley_residual_v=residual,
        **{key: ledger[key] for key in ('edge_count', 'double_counted_edges', 'missing_edges')},
        max_dc_delta_v=invariance['max_dc_delta_v'],
        max_relative_self_cap_delta=invariance['max_relative_self_cap_delta'],
        **step_decomposition(result, codes), **{f'{key}_v': val for key, val in attributions.items()})
    return dict(metrics=metrics, response=response, diagonal=invariance['masks'],
                missing=missing, latch=latch, ledger_sha256=ledger['sha256'])


def diagnose(response, nominal, fixtures):
    if not replay.changed(response, nominal):
        return 'PASS', [], None
    candidates = [fault for fault, row in fixtures.items() if not replay.changed(response, row)]
    if not candidates:
        return 'INCONCLUSIVE', [], dict(
            probe_id='unmatched_signature',
            measurement='Inspect signal and return continuity and sampling timing for the unmatched signature.',
            discriminates=['connectivity', 'timing'])
    probe, measurement = PROBES[candidates[0]]
    verdict = 'FAIL' if len(candidates) == 1 else 'INCONCLUSIVE'
    return verdict, candidates, dict(probe_id=probe, measurement=measurement, discriminates=candidates[:2])


def receipt(case, measured, nominal, fixtures, model_hashes, controls):
    verdict, candidates, probe = diagnose(measured['response'], nominal, fixtures)
    metrics = measured['metrics'] | {f'mask_{mask}_v': value for mask, value in measured['response'].items()}
    nominal_terms, _ = shapley(nominal)
    shifts = {p: abs(metrics[p+'_v'] - nominal_terms[p]) for p in 'PSW'}
    shifts['quiet_000'] = abs(measured['response']['000'] - nominal['000'])
    levers = [p for p in sorted(shifts, key=shifts.get, reverse=True) if shifts[p] > replay.DETECTION_V]
    summary = 'The simulated SRAM write response matches a fault fixture.'
    if verdict == 'PASS':
        summary = ('The simulated SRAM write response agrees with the baseline and the parasitic ledger is complete. '
                   + replay.ramp_summary(metrics))
    elif verdict == 'INCONCLUSIVE':
        summary = ('The simulated SRAM write response matches multiple fault fixtures.' if candidates else
                   'The simulated SRAM write response matches no known fault fixture.')
    # The receipt schema requires a label even when no known fixture matches.
    ambiguous = (candidates or ['unmatched']) if verdict == 'INCONCLUSIVE' else []
    if not all(row['passed'] for row in controls) or not measured['latch']:
        verdict = 'FAIL'
        summary = 'The simulated SRAM write check failed the latch or negative-control check.'
        levers = levers or ['check latch polarity and negative controls']
    predicted, simulated = (metrics[key] for key in ('predicted_32_code_step_v', 'measured_32_code_step_v'))
    if verdict == 'PASS' and not replay.step_agrees(predicted, simulated):
        verdict = 'INCONCLUSIVE'
        summary = 'The simulated and predicted 32-code excess carry steps disagree.'
        ambiguous = ['step_prediction_disagreement']
        probe = dict(probe_id='floating_node_capacitance',
                     measurement='Check floating-node capacitance and the sampled carry voltages.',
                     discriminates=['capacitance_model', 'ramp_sampling'])
        levers = levers or ['check charge prediction']
    if verdict == 'FAIL':
        ambiguous, probe = [], None
    if verdict != 'PASS' and not levers:
        levers = ['compare all eight mask differentials']
    output = dict(schema_version=1, case_id='sar-write' if case is None else 'sar-write-'+case,
                  domain='mixed_signal', verdict=verdict, summary=summary, metrics=metrics,
                  limit_ids=LIMITS, levers=levers, indistinguishable_candidates=ambiguous,
                  next_best_probe=probe, consumer_gate='predictive_coupon_only',
                  behavioral_boundaries=replay.BEHAVIORAL_BOUNDARIES,
                  negative_controls=controls, mask_diagonals=measured['diagonal'],
                  models_sha256=model_hashes, ledger_sha256=measured['ledger_sha256'])
    output['sha256'] = sha256(canonical_json(output)).hexdigest()
    return validate_receipt(output)


def control(control_id, expected, observed):
    return dict(control_id=control_id, expected=expected, observed=observed, passed=expected == observed)


def row_verified(case, record):
    """A row counts only if its verdict is the expected one and every negative control passed.

    A failed control forces the receipt verdict to FAIL, so a fault row must never be credited
    from its FAIL verdict alone.
    """
    return all(row['passed'] for row in record['negative_controls']) and \
        record['verdict'] == ('FAIL' if case else 'PASS')


def generate_receipts(out, *, fault=None, matrix=False):
    try:
        out = safe_path(out, allow_missing=True)
        out.mkdir(parents=True, mode=0o700, exist_ok=True)
        tool = executable('ngspice')
        lib, hashes = replay.libraries(ROOT/'models/lib')
        trace = replay.write_trace(tool, lib)
        faults = FAULTS if matrix else ((fault,) if fault else ())
        data = {case: measure(tool, lib, trace, capture(out/(case or 'nominal'), case))
                for case in (None, *faults)}
        baseline = data[None]['response']
        fixtures = {case: data[case]['response'] for case in faults}
        matrix_passed = True
        for case, row in data.items():
            controls = [control('one_omitted_parasitic', 1, row['missing'])]
            if matrix and case is None:
                controls.extend(control(name, 'FAIL', diagnose(observed, baseline, fixtures)[0])
                                for name, observed in fixtures.items())
            record = receipt(case, row, baseline, fixtures, hashes, controls)
            matrix_passed &= row_verified(case, record)
            if matrix:
                atomic_write_file(out/(case or 'nominal')/'receipt.json', canonical_json(record))
            if case == fault:
                atomic_write_file(out/'receipt.json', canonical_json(record))
        return int(not matrix_passed or (fault is not None and not matrix))
    except (LayoutPortError, LayoutPortUnavailable, OSError, ValueError, LookupError) as error:
        print(f'SAR write check failed: {error}', file=sys.stderr)
        return 2
