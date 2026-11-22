# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build optional preconditioned decks and select measured delay extrema."""
from decimal import Decimal
import math
import re
from threading import Lock

from .. import bench
from ..config import SHIPPED_GRID, corner_conditions
from .topology import PreState, pre_states

PRECONDITION_SLEW_PS = 10
HISTORY_DWELL_PS = 500
HISTORY_DWELL_STEP_PS = 250
HISTORY_MAX_DWELL_PS = 4000
LAUNCH_TOLERANCE_V = .0005


class UnsettledLaunch(ValueError):
    def __init__(self, error_v):
        super().__init__(f'Output {error_v*1000:g} mV from its DC level at launch '
                         f'(limit {LAUNCH_TOLERANCE_V*1000:g} mV)')
        self.error_v = error_v


class DcReferences:
    """Reuse the DC operating point by cell and input state within one corner."""

    def __init__(self):
        self.outputs = {}
        self.lock = Lock()

    def output_v(self, cell, inputs, log):
        key = cell, inputs
        with self.lock:
            if key not in self.outputs:
                # A transient without UIC begins with an operating point.
                # The DC-start deck holds the pre-edge inputs at that point.
                solution = re.search(r'(?m)^Initial Transient Solution\n-+\n\n([^\n]+(?:\n[^\n]+)*)', log)
                rows = solution[1] if solution else ''
                self.outputs[key] = _voltage(rows, r'^[ \t]*y[ \t]+(\S+)', 'DC output')
            return self.outputs[key]


def _voltage(log, pattern, label):
    samples = re.findall(pattern, log, re.M)
    try:
        if len(samples) == 1 and math.isfinite(float(samples[0])):
            return Decimal(samples[0])
    except ValueError:
        pass
    raise ValueError(f'Missing, duplicate or invalid {label} voltage')


def launch_error_v(log, dc_output_v):
    launch_v = _voltage(log, r'^[ \t]*y_at_launch[ \t]*=[ \t]*(\S+)', 'launch output')
    # Subtract the printed voltages before converting to float so a reading
    # exactly at the tolerance is accepted on either side of the reference.
    error = float(abs(launch_v - dc_output_v))
    if error > LAUNCH_TOLERANCE_V:
        raise UnsettledLaunch(error)
    return error


def dc_timing(log, rising, voltage):
    """Read the unchanged combinational timing measurements."""
    values = bench.measurements(log)
    normalized = dict(values, y_before=values['y_before']/voltage,
                      y_after=values['y_after']/voltage)
    if not bench.functional(normalized, not rising):
        raise ValueError('Nonfunctional or unsettled timing observation')
    return values


def conditioned_timing(log, rising, voltage, dc_output_v):
    """Check a conditioned launch before interpreting its measured edge."""
    error = launch_error_v(log, dc_output_v)
    return dict(dc_timing(log, rising, voltage), dc_output_v=float(dc_output_v), launch_error_v=error)


def logic_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner='tt', *,
               grid=SHIPPED_GRID, pre_state=None):
    """With no pre-state use the release's DC initialization and deck."""
    if pre_state is None:
        return bench.logic_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner, grid=grid)
    return _conditioned_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner,
                             grid, pre_state, HISTORY_DWELL_PS)


def measure_conditioned(execute, cell, arc, rising, slew_ps, load_ff, contracts, corner, grid, pre_state,
                        dc_output_v):
    """Retry only a failed launch check and accept the first settled launch."""
    if dc_output_v is None:
        raise ValueError('Missing DC output voltage')
    retries = []
    for dwell in range(HISTORY_DWELL_PS, HISTORY_MAX_DWELL_PS + 1, HISTORY_DWELL_STEP_PS):
        text = _conditioned_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner,
                                 grid, pre_state, dwell)
        log = execute(text)
        try:
            values = conditioned_timing(log, rising == arc['positive'], corner_conditions(corner)[0], dc_output_v)
        except UnsettledLaunch as exc:
            if dwell == HISTORY_MAX_DWELL_PS:
                raise ValueError(f'{exc} at {dwell} ps dwell') from exc
            retries.append(dict(dwell_ps=dwell, launch_error_v=exc.error_v))
        else:
            return dict(values, dwell_ps=dwell, settling_retries=retries)


def _conditioned_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner, grid, pre_state, dwell_ps):
    if type(pre_state) is not PreState or pre_state not in pre_states(cell, arc, rising):
        raise ValueError('Unreachable pre-state for this combinational edge')
    text = bench.logic_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner, grid=grid)

    # Retries extend only the time from the last history ramp to launch.
    history = pre_state.history
    start_ps = HISTORY_DWELL_PS * (len(history) - 1) + dwell_ps
    shift_ps = start_ps - 1000
    stop_ps = 5000 + shift_ps
    before_ps = 900 + shift_ps
    after_ps = 4000 + shift_ps
    voltage = corner_conditions(corner)[0]
    stimuli = {}
    for i, pin in enumerate(contracts[cell]['inputs']):
        points = [(0, history[0][i])]
        for step, (old, new) in enumerate(zip(history, history[1:]), 1):
            if old[i] != new[i]:
                time_ps = HISTORY_DWELL_PS * step
                points.extend(((time_ps, old[i]), (time_ps + PRECONDITION_SLEW_PS/.6, new[i])))
        if pin == arc['source']:
            points.extend(((start_ps, int(not rising)), (start_ps + slew_ps/.6, int(rising))))
        points.append((stop_ps, points[-1][1]))
        if len(points) == 2:
            stimuli['V'+pin] = f'V{pin} {pin} 0 {points[0][1] * voltage:.16g}'
        else:
            pwl = ' '.join(f'{t:.16g}p {bit * voltage:.16g}' for t, bit in points)
            stimuli['V'+pin] = f'V{pin} {pin} 0 PWL({pwl})'

    lines = []
    for line in text.splitlines():
        source = line.partition(' ')[0]
        if source in stimuli:
            line = stimuli[source]
        elif line.startswith('.tran '):
            line = f'.tran 0.1p {stop_ps}p 0 0.1p'
        elif line.startswith(('.meas tran delay ', '.meas tran transition ')):
            # ngspice counts threshold crossings separately for trigger and
            # target. Exclude preconditioning crossings on both ends.
            for edge in ('rise', 'fall'):
                line = line.replace(f'{edge}=1', f'{edge}=1 td={before_ps}p')
        elif line.startswith('.meas tran y_before '):
            line = f'.meas tran y_before find v(Y) at={before_ps}p'
        elif line.startswith('.meas tran y_after '):
            line = f'.meas tran y_after find v(Y) at={after_ps}p'
        elif line == '.end':
            lines.append(f'.meas tran y_at_launch find v(Y) at={start_ps}p')
        lines.append(line)
    return '\n'.join(lines)+'\n'


def extrema(cell, arc, rising, delays):
    """Return fastest and slowest states for one slew/load/corner point.

    Supply every reachable representative and the DC default, indexed by
    state. Resolve equal delays in favor of the default and then witness order.
    """
    states = (None, *pre_states(cell, arc, rising))
    if set(delays) != set(states) or any(
            type(value) not in (float, int) or not math.isfinite(value) for value in delays.values()):
        raise ValueError('Missing, extra or nonfinite pre-state delay')
    return min(states, key=delays.__getitem__), max(states, key=delays.__getitem__)
