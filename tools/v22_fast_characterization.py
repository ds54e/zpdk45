# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Opt-in transient windows and constraint searches for characterization."""

import hashlib
import json
import math
import re

from generators.digital.liberty import bench
from generators.digital.liberty.config import GRIDS, corner_conditions

_START_NS = 1.0  # Keep the existing bench's input ramp and initialization plateau.
_FULL_STOP_NS = 5.0
_SETTLE_TAIL_NS = 0.75
_REFERENCE_LOAD_FF = 4.0


def _windowed_deck(deck, stop_ns):
    transient = '.tran 0.1p 5n 0 0.1p'
    pre_sample = '.meas tran y_before find v(Y) at=0.9n'
    post_sample = '.meas tran y_after find v(Y) at=4n'
    lines = deck.split('\n')
    if any(lines.count(line) != 1 for line in (transient, pre_sample, post_sample)):
        raise ValueError('Unexpected combinational bench window')
    post_index = lines.index(post_sample)
    if stop_ns < _FULL_STOP_NS:
        lines[lines.index(transient)] = f'.tran 0.1p {stop_ns:.16g}n 0 0.1p'
        lines[post_index] = f'.meas tran y_after find v(Y) at={stop_ns - 0.25:.16g}n'
    lines.insert(post_index + 1, f'.meas tran y_tail find v(Y) at={stop_ns - 0.05:.16g}n')
    lines.insert(lines.index(pre_sample), '.meas tran y_initial find v(Y) at=0.7n')
    return '\n'.join(lines)


def _compute_stop_ns(slew_ps, load_ff, settle_tail_ns):
    if settle_tail_ns is None:
        # Allow more time for the loaded output to approach its final rail.
        settle_tail_ns = _SETTLE_TAIL_NS * max(1.0, load_ff / _REFERENCE_LOAD_FF)
    if not math.isfinite(settle_tail_ns) or settle_tail_ns <= 0.25:
        raise ValueError('Settling tail must leave both samples after the ramp')
    ramp_end_ns = _START_NS + slew_ps * 1e-3 / 0.6
    return max(2.0, ramp_end_ns + settle_tail_ns)


def _compact_stop(slew_ps, load_ff, settle_tail_ns):
    stop_ns = _compute_stop_ns(slew_ps, load_ff, settle_tail_ns)
    if stop_ns >= _FULL_STOP_NS:
        raise ValueError('Compact window must be shorter than the full bench')
    return stop_ns


def compact_comb_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner='tt', *,
                      grid=GRIDS['pilot'], settle_tail_ns=None):
    """Build a compact deck with the same stimulus and thresholds as the full bench.

    ``rising`` is the input edge, as in ``bench.logic_deck``. The output is
    sampled twice before the ramp and twice near the end of the transient.
    By default the settling tail scales with loads above 4 fF.
    """
    deck = bench.logic_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner, grid=grid)
    return _windowed_deck(deck, _compact_stop(slew_ps, load_ff, settle_tail_ns))


def verify_settled(values, vdd, output_rising):
    """Check both logic levels and require stability on both plateaus."""
    names = ('y_initial', 'y_before', 'y_after', 'y_tail')
    earlier, before, after, tail = (values.get(name, math.nan) for name in names)
    if not all(math.isfinite(value) for value in (vdd, earlier, before, after, tail)) or vdd <= 0:
        return False
    initial, final = (0, vdd) if output_rising else (vdd, 0)
    return (abs(before - initial) <= 0.02 * vdd
            and abs(before - earlier) <= 1e-3 * vdd
            and abs(after - final) <= 0.02 * vdd
            and abs(tail - after) <= 1e-3 * vdd)


def _comb_measurements(log):
    values = bench.measurements(log)
    samples = re.findall(r'(?m)^[ \t]*(y_initial|y_tail)[ \t]*=[ \t]*(\S+)', log)
    if len(samples) != 2 or {name for name, _ in samples} != {'y_initial', 'y_tail'}:
        raise ValueError('Missing or duplicate settling measurement')
    return dict(values, **{name: float(value) for name, value in samples})


def measure_comb(execute, cell, arc, rising, slew_ps, load_ff, contracts, corner='tt', *,
                 grid=GRIDS['pilot'], settle_tail_ns=None):
    """Run the compact deck when possible, with a 5 ns fallback.

    ``execute(deck)`` returns the simulator log. An invalid full observation
    raises ValueError. Timing values retain the bench's units of seconds.
    """
    full_deck = bench.logic_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner, grid=grid)
    candidate_stop = _compute_stop_ns(slew_ps, load_ff, settle_tail_ns)
    stops = (_FULL_STOP_NS,) if candidate_stop >= _FULL_STOP_NS else (candidate_stop, _FULL_STOP_NS)
    vdd = corner_conditions(corner)[0]
    output_rising = rising == arc['positive']
    for stop_ns in stops:
        log = execute(_windowed_deck(full_deck, stop_ns))
        try:
            values = _comb_measurements(log)
        except ValueError:
            if stop_ns == _FULL_STOP_NS:
                raise
            continue
        if values['transition'] > 0 and verify_settled(values, vdd, output_rising):
            return dict(values, extended_to_full=stop_ns == _FULL_STOP_NS)
    raise ValueError('Unsettled or nonfunctional combinational timing at 5 ns')


def _power_of_two(value):
    return value > 0 and value & (value - 1) == 0


def warm_bisect_constraint(predicate, lower_ps, upper_ps, *, hint_ps,
                           half_window_ps=4, resolution_ps=1, audit_full=False):
    """Search a monotone constraint on the full search's integer grid.

    The caller supplies a failing lower bound and a passing upper bound.
    ``search_probes`` counts unique probes before the audit. ``simulator_calls``
    includes any additional unique probes from the audit.
    """
    if type(resolution_ps) not in (int, float) or resolution_ps != 1:
        raise ValueError('Constraint search resolution is frozen at 1 ps')
    if (type(lower_ps) is not int or type(upper_ps) is not int
            or not _power_of_two(upper_ps - lower_ps) or max(abs(lower_ps), abs(upper_ps)) > 2**53):
        raise ValueError('Constraint bounds must be exact integer picoseconds with a positive power-of-two width')
    if type(half_window_ps) is not int or not _power_of_two(half_window_ps):
        raise ValueError('Constraint half-window must be a positive power of two')
    if type(hint_ps) not in (int, float) or (type(hint_ps) is float and not math.isfinite(hint_ps)):
        raise ValueError('Constraint hint must be finite')

    span = min(2 * half_window_ps, upper_ps - lower_ps)
    lo = max(lower_ps, min(math.floor(hint_ps) - half_window_ps, upper_ps - span))
    hi = lo + span
    cache = {}

    def cached(offset):
        if offset not in cache:
            cache[offset] = predicate(offset)
        return cache[offset]

    p_lo, p_hi = cached(lo), cached(hi)
    fallback = p_lo or not p_hi
    search_bounds = (lower_ps, upper_ps) if fallback else (lo, hi)
    result = bench.bisect_constraint(cached, *search_bounds, resolution_ps=resolution_ps)
    search_probes = len(cache)
    if audit_full:
        full = bench.bisect_constraint(cached, lower_ps, upper_ps, resolution_ps=resolution_ps)
        if result['fail_ps'] != full['fail_ps'] or result['pass_ps'] != full['pass_ps']:
            raise ValueError('Warm-bracket mismatch vs full bisection')
    return dict(result, fallback_used=bool(fallback), search_probes=search_probes, simulator_calls=len(cache))


def should_audit(key, fraction=0.05):
    """Select a deterministic fraction of JSON-compatible characterization keys."""
    if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
        raise ValueError('Audit fraction must be in [0, 1]')
    canonical = json.dumps(key, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    digest = int.from_bytes(hashlib.sha256(canonical).digest())
    numerator, denominator = fraction.as_integer_ratio()
    return digest * denominator < numerator * 2**256
