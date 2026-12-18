# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit opt-in fast characterization against the shipped Liberty benches."""

import argparse
from collections import Counter, defaultdict
import hashlib
from itertools import product
import json
import math
import os
from pathlib import Path
import re
import sys
sys.dont_write_bytecode = True
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from checks.examples.conditions.probe import pinned_ngspice
from generators.digital.liberty import bench
from generators.digital.liberty.characterize.shipped_inputs import TIMING_BENCH, matches_timing_bench
from generators.digital.liberty.config import GRIDS, ROOT, Grid, contracts
from generators.digital.liberty.run import Simulator
from tools.fast_characterization import measure_comb, should_audit, warm_bisect_constraint

COMB_CELLS = ('INV_X1', 'NAND2_X1', 'NOR4_X1', 'AOI21_X1', 'XOR2_X1')
SEQ_CELLS = ('DFF_X1', 'DFFR_X1')
CORNERS = ('tt', 'ss', 'ff')
POINTS = ((2, 0.25), (40, 4), (160, 16))
AXES = ('setup', 'hold')
EDGES = (True, False)
SOURCE_PATHS = (TIMING_BENCH, 'tools/fast_characterization.py')
LEGACY_SOURCE_PATHS = (SOURCE_PATHS[0], 'tools/v22_fast_characterization.py')
NGSPICE_VERSION = '44.2'
FULL_SEARCH_PROBES = 12  # Two endpoints and ten steps across the 1024 ps bracket.


class EquivalenceError(ValueError):
    """An observation or receipt failed the equivalence checks."""


def _half_window(value):
    if type(value) is not int or value <= 0 or value & (value - 1):
        raise EquivalenceError('Constraint half-window must be a positive power-of-two integer')


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _tolerance(value):
    if not _finite(value) or value < 0:
        raise EquivalenceError('Relative tolerance must be finite and nonnegative')


def _comb_key(row):
    return ['comb', row['corner'], row['cell'], row['source'], row['when'],
            row['rising'], row['slew_ps'], row['load_ff']]


def _seq_key(row):
    return ['seq', row['corner'], row['cell'], row['axis'],
            row['rising'], row['target_slew_ps'], row['load_ff']]


def _comb_stratum(row):
    return row['cell'], row['corner'], 'comb_pos' if row['positive'] else 'comb_neg'


def _seq_stratum(row):
    return row['cell'], row['corner'], row['axis']


def _audit_selection(keys, fraction, *, strata=None):
    """Keep the hash sample and promote the minimum digest in each uncovered stratum."""
    should_audit([], fraction)
    selected = [should_audit(key, fraction) for key in keys]
    if fraction == 0:
        return selected

    def digest(index):
        # Match the canonical encoding in should_audit.
        canonical = json.dumps(keys[index], sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
        return hashlib.sha256(canonical).digest()

    groups = defaultdict(list)
    if strata is None:
        strata = (None for _ in selected)
    for index, (_, stratum) in enumerate(zip(selected, strata, strict=True)):
        groups[stratum].append(index)
    for indices in groups.values():
        if not any(selected[index] for index in indices):
            selected[min(indices, key=digest)] = True
    return selected


def _arcs(cell, spec, all_arcs):
    arcs = spec['arcs']
    if all_arcs:
        return arcs
    if cell != 'XOR2_X1':
        return arcs[:1]
    return tuple(next(arc for arc in arcs if arc['positive'] is sense) for sense in EDGES)


def _relative_error(fast, reference):
    if reference == 0:
        return 0.0 if fast == 0 else math.inf
    return abs(fast - reference) / abs(reference)


def run_combinational_suite(work, ngspice, *, cells=COMB_CELLS, corners=CORNERS, points=POINTS,
                            audit_fraction=0.05, all_arcs=False, rel_tol=1e-6):
    """Measure pilot points and compare selected points to the unchanged 5 ns deck."""
    _tolerance(rel_tol)
    specs = contracts(cells)
    points = tuple(points)
    grid = GRIDS['pilot']
    cases = []
    for corner, (cell, spec) in product(corners, specs.items()):
        for arc, (slew, load), rising in product(_arcs(cell, spec, all_arcs), points, EDGES):
            row = dict(corner=corner, cell=cell, source=arc['source'], when=arc['when'], positive=arc['positive'],
                       rising=rising, slew_ps=slew, load_ff=load,
                       ref_wall_s=None, ref_delay_s=None, ref_transition_s=None,
                       delay_rel_error=None, transition_rel_error=None)
            cases.append((row, arc))
    keys = [_comb_key(row) for row, _ in cases]
    selection = _audit_selection(keys, audit_fraction, strata=(_comb_stratum(row) for row, _ in cases))
    simulators = {}
    for (row, arc), audited in zip(cases, selection, strict=True):
        corner, cell, rising, slew, load = (row[name] for name in ('corner', 'cell', 'rising', 'slew_ps', 'load_ff'))
        if corner not in simulators:
            simulators[corner] = Simulator(Path(work) / corner, specs, corner, ngspice, grid=grid)
        simulator = simulators[corner]
        start = time.perf_counter()
        fast = measure_comb(simulator.execute, cell, arc, rising, slew, load, specs, corner, grid=grid)
        row.update(audited=audited, fast_wall_s=time.perf_counter() - start, delay_s=fast['delay'],
                   transition_s=fast['transition'], extended_to_full=fast['extended_to_full'])
        if audited:
            start = time.perf_counter()
            deck = bench.logic_deck(cell, arc, rising, slew, load, specs, corner, grid=grid)
            reference = bench.measurements(simulator.execute(deck))
            row['ref_wall_s'] = time.perf_counter() - start
            for quantity in ('delay', 'transition'):
                error = _relative_error(fast[quantity], reference[quantity])
                if not math.isfinite(error) or error > rel_tol:
                    key = _comb_key(row)
                    raise EquivalenceError(f'{key}: {quantity} relative error {error:.9g} exceeds {rel_tol:g}')
                row[f'ref_{quantity}_s'] = reference[quantity]
                row[f'{quantity}_rel_error'] = error
    return [row for row, _ in cases]


def _sequential_point(simulator, row, half_window_ps):
    cell, rising, axis = row['cell'], row['rising'], row['axis']
    target, load = row['target_slew_ps'], row['load_ff']

    def delay(slew, edge, setup, hold):
        values = simulator.sequential(cell, 'capture', edge, slew, target, load, setup, hold, probe=True)
        return None if values is None else values['delay'] * 1e12

    def neighbor_delay(edge, setup, hold, _load):
        return delay(row['hint_slew_ps'], edge, setup, hold)

    neighbor = bench.independent_constraint(neighbor_delay, rising, axis)
    nominal, settled = (delay(target, rising, margin, margin) for margin in (256, 512))
    if not all(_finite(value) and value > 0 for value in (nominal, settled)) or abs(nominal - settled) > 1:
        raise EquivalenceError('Unsettled target baseline or invalid nominal logic')

    def passes(offset):
        setup, hold = (offset, 512) if axis == 'setup' else (512, offset)
        value = delay(target, rising, setup, hold)
        return _finite(value) and 0 < value <= settled * 1.2

    bracket = warm_bisect_constraint(passes, -512, 512, hint_ps=neighbor['estimate_ps'],
                                     half_window_ps=half_window_ps, audit_full=row['audited'])
    return dict(row, **bracket, hint_ps=neighbor['estimate_ps'], warm_hit=not bracket['fallback_used'],
                delta_ps=0.0 if row['audited'] else None)


def run_sequential_suite(work, ngspice, *, cells=SEQ_CELLS, corners=CORNERS, corner=None, axes=AXES, rising_edges=EDGES,
                         hint_slew_ps=20, target_slew_ps=40, load_ff=4, half_window_ps=8, audit_fraction=0.05):
    """Warm-start setup and hold searches at 40 ps from their 20 ps neighbors in each corner."""
    _half_window(half_window_ps)
    if corner is not None:
        if tuple(corners) != CORNERS:
            raise EquivalenceError('Specify either corner or non-default corners')
        corners = (corner,)
    specs = contracts(cells)
    # A dedicated grid keeps Simulator's 0.1 ps transient step for these probes.
    grid = Grid((hint_slew_ps, target_slew_ps), (load_ff,))
    points = [dict(corner=corner, cell=cell, axis=axis, rising=rising,
                   hint_slew_ps=hint_slew_ps, target_slew_ps=target_slew_ps, load_ff=load_ff)
              for corner, cell, axis, rising in product(corners, specs, axes, rising_edges)]
    selected = _audit_selection([_seq_key(row) for row in points], audit_fraction,
                                strata=(_seq_stratum(row) for row in points))
    simulators = {}
    rows = []
    for row, audited in zip(points, selected, strict=True):
        corner = row['corner']
        if corner not in simulators:
            simulators[corner] = Simulator(Path(work) / f'seq-{corner}', specs, corner, ngspice, grid=grid)
        row['audited'] = audited
        try:
            rows.append(_sequential_point(simulators[corner], row, half_window_ps))
        except ValueError as exc:
            raise EquivalenceError(f'{_seq_key(row)}: {exc}') from exc
    return rows


def _speedup(rows):
    if not rows:
        return None
    return math.fsum(row['ref_wall_s'] for row in rows) / math.fsum(row['fast_wall_s'] for row in rows)


def _audit_coverage(rows, stratum_for):
    counts = Counter()
    for row in rows:
        counts[stratum_for(row)] += row['audited'] is True
    return len(counts), sum(count > 0 for count in counts.values())


def _summary(combinational, sequential):
    comb = [row for row in combinational if row['audited']]
    seq = [row for row in sequential if row['audited']]
    light_mid = [row for row in comb if row['load_ff'] <= 4]
    heavy = [row for row in comb if row['load_ff'] > 4]
    comb_total_strata, comb_audited_strata = _audit_coverage(combinational, _comb_stratum)
    seq_total_strata, seq_audited_strata = _audit_coverage(sequential, _seq_stratum)
    warm_hits, fallbacks = Counter(), Counter()
    for row in sequential:
        warm_hits[row['corner']] += row['warm_hit']
        fallbacks[row['corner']] += not row['warm_hit']
    mean_probes = sum(row['search_probes'] for row in sequential) / len(sequential) if sequential else None
    return dict(status='pass', comb_points=len(combinational), comb_audited=len(comb),
                comb_total_strata=comb_total_strata, comb_audited_strata=comb_audited_strata,
                comb_max_rel_error=max((max(row['delay_rel_error'], row['transition_rel_error']) for row in comb),
                                       default=None),
                comb_speedup_overall=_speedup(comb), comb_speedup_light_mid=_speedup(light_mid),
                comb_speedup_heavy=_speedup(heavy), seq_points=len(sequential), seq_audited=len(seq),
                seq_total_strata=seq_total_strata, seq_audited_strata=seq_audited_strata,
                seq_max_delta_ps=max((abs(row['delta_ps']) for row in seq), default=None),
                seq_warm_hits=warm_hits.total(), seq_fallbacks=fallbacks.total(), seq_mean_search_probes=mean_probes,
                seq_warm_hits_by_corner=dict(warm_hits), seq_fallbacks_by_corner=dict(fallbacks),
                seq_probe_reduction_ratio=1 - mean_probes / FULL_SEARCH_PROBES if sequential else None)


def _verify_audits(rows, key_for, stratum_for, fraction):
    if not isinstance(rows, list) or not rows:
        raise EquivalenceError('Receipt requires a nonempty suite')
    keys = [key_for(row) for row in rows]
    selected = _audit_selection(keys, fraction, strata=map(stratum_for, rows))
    if fraction == 0:
        raise EquivalenceError('Receipt requires a positive audit fraction and at least one audited point per suite')
    total, audited_strata = _audit_coverage(rows, stratum_for)
    if audited_strata != total:
        raise EquivalenceError('Receipt has an uncovered audit stratum')
    seen = set()
    for row, key, audited in zip(rows, keys, selected, strict=True):
        if type(row['rising']) is not bool or row['audited'] is not audited:
            raise EquivalenceError(f'{key}: invalid audit selection')
        identity = tuple(key)
        if identity in seen:
            raise EquivalenceError(f'{key}: duplicate point')
        seen.add(identity)


def _verify_coverage(comb, seq):
    # Infer the arc selection from the rows, then require a complete grid for each arc.
    arcs = {}
    for row in comb:
        identity = row['cell'], row['source'], row['when']
        if (type(row['positive']) is not bool or not all(isinstance(part, str) for part in identity)
                or arcs.setdefault(identity, row['positive']) is not row['positive']):
            raise EquivalenceError('Invalid combinational arc identity')
    arc_counts = Counter(cell for cell, _, _ in arcs)
    representative = dict(zip(COMB_CELLS, (1, 1, 1, 1, 2)))
    expanded = dict(zip(COMB_CELLS, (1, 2, 4, 5, 4)))
    if (arc_counts not in (representative, expanded)
            or {positive for (cell, _, _), positive in arcs.items() if cell == 'XOR2_X1'} != set(EDGES)):
        raise EquivalenceError('Incomplete combinational arc coverage')
    expected = {(corner, cell, source, when, rising, slew, load)
                for corner, (cell, source, when), rising, (slew, load) in product(CORNERS, arcs, EDGES, POINTS)}
    if {tuple(_comb_key(row)[1:]) for row in comb} != expected:
        raise EquivalenceError('Incomplete combinational grid coverage')
    expected_seq = {(corner, cell, axis, rising, 40, 4)
                    for corner, cell, axis, rising in product(CORNERS, SEQ_CELLS, AXES, EDGES)}
    if {tuple(_seq_key(row)[1:]) for row in seq} != expected_seq or any(row['hint_slew_ps'] != 20 for row in seq):
        raise EquivalenceError('Incomplete sequential grid coverage')


def _verify_comb(rows, max_rel_error):
    for row in rows:
        if not all(_finite(value) and value > 0 for value in (row['fast_wall_s'], row['delay_s'], row['transition_s'])):
            raise EquivalenceError('Invalid combinational timing')
        if row['audited'] and (not _finite(row['ref_wall_s']) or row['ref_wall_s'] <= 0):
            raise EquivalenceError('Invalid reference wall time')
        if not row['audited'] and row['ref_wall_s'] is not None:
            raise EquivalenceError('Unaudited point contains reference wall time')
        for quantity in ('delay', 'transition'):
            reference, error = row[f'ref_{quantity}_s'], row[f'{quantity}_rel_error']
            if row['audited']:
                if (not _finite(reference) or reference <= 0 or not _finite(error)
                        or error != _relative_error(row[f'{quantity}_s'], reference) or error > max_rel_error):
                    raise EquivalenceError(f'Invalid audited {quantity} comparison')
            elif reference is not None or error is not None:
                raise EquivalenceError(f'Unaudited point contains a {quantity} comparison')


def _verify_seq(rows):
    for row in rows:
        if row['audited']:
            if not _finite(row['delta_ps']) or row['delta_ps'] != 0.0:
                raise EquivalenceError('Audited sequential delta must be exactly zero')
        elif row['delta_ps'] is not None:
            raise EquivalenceError('Unaudited point contains a sequential delta')
        fail, passed = row['fail_ps'], row['pass_ps']
        if (not all(_finite(value) and value == int(value) for value in (fail, passed))
                or not -512 <= fail < passed <= 512 or passed - fail != 1
                or row['estimate_ps'] != (fail + passed) / 2 or row['resolution_ps'] != 1):
            raise EquivalenceError('Invalid sequential bracket')
        probes, calls = row['search_probes'], row['simulator_calls']
        if (type(row['fallback_used']) is not bool or row['warm_hit'] is not (not row['fallback_used'])
                or type(probes) is not int or type(calls) is not int or not 2 <= probes <= calls
                or (row['audited'] and calls < FULL_SEARCH_PROBES)
                or (row['fallback_used'] and probes < FULL_SEARCH_PROBES)
                or (not row['audited'] and calls != probes)):
            raise EquivalenceError('Invalid sequential probe accounting')


def _source_hashes(root):
    return {name: hashlib.sha256((Path(root) / name).read_bytes()).hexdigest() for name in SOURCE_PATHS}


def _canonical_source_hashes(hashes):
    if isinstance(hashes, dict) and all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)
                                        for value in hashes.values()):
        if hashes.keys() == set(SOURCE_PATHS):
            return hashes
        if hashes.keys() == set(LEGACY_SOURCE_PATHS):
            return {name: hashes[path] for name, path in zip(SOURCE_PATHS, LEGACY_SOURCE_PATHS, strict=True)}
    raise EquivalenceError('Invalid source hashes')


def verify_sources(receipt, root=ROOT):
    """Compare the source digests, including the proven historical timing bench."""
    try:
        actual = _source_hashes(root)
        hashes = receipt['source_hashes']
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise EquivalenceError(f'Cannot verify source hashes: {exc}') from exc
    recorded = _canonical_source_hashes(hashes)
    for name, digest in actual.items():
        if name == TIMING_BENCH and matches_timing_bench(digest, recorded[name]):
            continue
        if recorded[name] != digest:
            raise EquivalenceError(f'Source hash mismatch for {name}')
    return True


def verify_receipt(receipt, *, max_rel_error=1e-6, root=None):
    """Validate the audit rows and summary, and check the actual sources when root is supplied."""
    _tolerance(max_rel_error)
    try:
        if type(receipt['schema_version']) is not int or receipt['schema_version'] != 1:
            raise EquivalenceError('Unsupported receipt schema version')
        if (receipt['tool_versions'] != {'ngspice': NGSPICE_VERSION}
                or type(receipt['omp_thread_limit']) is not int or receipt['omp_thread_limit'] != 1):
            raise EquivalenceError('Unexpected simulator or thread limit')
        _half_window(receipt['half_window_ps'])
        if root is not None:
            verify_sources(receipt, root)
        else:
            _canonical_source_hashes(receipt['source_hashes'])
        fraction = receipt['audit_fraction']
        comb, seq = receipt['combinational'], receipt['sequential']
        _verify_audits(comb, _comb_key, _comb_stratum, fraction)
        _verify_audits(seq, _seq_key, _seq_stratum, fraction)
        _verify_coverage(comb, seq)
        _verify_comb(comb, max_rel_error)
        _verify_seq(seq)
        expected = _summary(comb, seq)
        summary = receipt['summary']
        if (any(type(summary[key]) is not type(value) or summary[key] != value for key, value in expected.items())
                or any(type(count) is not int for key in ('seq_warm_hits_by_corner', 'seq_fallbacks_by_corner')
                       for count in summary[key].values())
                or any(not _finite(value) for value in expected.values() if type(value) is float)):
            raise EquivalenceError('Receipt summary disagrees with audited measurements')
    except EquivalenceError:
        raise
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        raise EquivalenceError(f'Malformed receipt: {exc}') from exc
    return True


def run_harness(out, *, audit_fraction=0.05, half_window_ps=8, all_arcs=False):
    """Run both suites and publish a verified receipt by atomic replacement."""
    out = Path(out)
    _half_window(half_window_ps)
    should_audit([], audit_fraction)
    if audit_fraction == 0:
        raise EquivalenceError('Receipt requires a positive audit fraction')
    if os.environ.get('OMP_THREAD_LIMIT') != '1':
        raise EquivalenceError('Characterization requires OMP_THREAD_LIMIT=1')
    ngspice, version = pinned_ngspice()
    if version != NGSPICE_VERSION:
        raise EquivalenceError(f'Characterization requires ngspice {NGSPICE_VERSION}')
    source_hashes = _source_hashes(ROOT)
    with tempfile.TemporaryDirectory(prefix='v22-multicell-') as scratch:
        work = Path(scratch)
        comb = run_combinational_suite(work / 'comb', ngspice, audit_fraction=audit_fraction, all_arcs=all_arcs)
        seq = run_sequential_suite(work / 'seq', ngspice, audit_fraction=audit_fraction, half_window_ps=half_window_ps)
    receipt = dict(schema_version=1, tool_versions={'ngspice': version}, omp_thread_limit=1,
                   audit_fraction=audit_fraction, half_window_ps=half_window_ps, source_hashes=source_hashes,
                   combinational=comb, sequential=seq, summary=_summary(comb, seq))
    verify_receipt(receipt, root=ROOT)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.receipt-', dir=out) as stage:
        path = Path(stage) / 'receipt.json'
        path.write_text(json.dumps(receipt, sort_keys=True, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        path.replace(out / path.name)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--out', type=Path)
    mode.add_argument('--verify', type=Path, help='verify a saved receipt against the current sources')
    parser.add_argument('--audit-fraction', type=float, default=0.05)
    parser.add_argument('--half-window-ps', type=int, default=8)
    parser.add_argument('--all-arcs', action='store_true')
    args = parser.parse_args()
    try:
        if args.verify is not None:
            verify_receipt(json.loads(args.verify.read_text(encoding='utf-8')), root=ROOT)
        else:
            run_harness(args.out, audit_fraction=args.audit_fraction, half_window_ps=args.half_window_ps,
                        all_arcs=args.all_arcs)
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
