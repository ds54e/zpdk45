"""Independent switch reachability and transient verification of history tables."""
from collections import defaultdict, deque
from dataclasses import dataclass
from functools import lru_cache
from itertools import product
import random

from checks.liberty.oracle import Oracle, crossing, interpolate
from generators.digital.liberty import writer
from generators.digital.liberty.parse import parse
from generators.digital.stdcells.generate import build, cdl


# Shared measurement conventions, expressed in ps and V.
EVENT_SPACING = 500
HISTORY_SLEW = 10
DWELL_STEP = 250
MAX_DWELL = 4000
LAUNCH_TOLERANCE = .0005
LAUNCH_BOUNDARY_V = .000001
ABSOLUTE_TOLERANCE_PS = .002
HISTORY_SAMPLE_SEED = 20024

LOW, HIGH, WEAK_LOW, WEAK_HIGH, UNKNOWN = (1 << bit for bit in range(5))
WEAK_LEVELS = {WEAK_LOW: LOW | WEAK_LOW, WEAK_HIGH: HIGH | WEAK_HIGH}


def connections(edges):
    """Map each node to the component of closed switches that contains it."""
    groups = {}
    for a, b in edges:
        group = groups.get(a, {a}) | groups.get(b, {b})
        for node in group:
            groups[node] = group
    return groups


def switch_state(devices, driven, nodes):
    """Resolve internal gate voltages, then classify each conduction island."""
    known = driven
    for _ in range(len(devices) + 1):
        closed = [(polarity, drain, source) for gate, polarity, drain, source in devices
                  if known.get(gate) == polarity]
        islands = connections((d, s) for _, d, s in closed)
        resolved = driven.copy()
        for node, members in islands.items():
            levels = {driven[n] for n in members & driven.keys()}
            if len(levels) > 1:
                raise ValueError('Shorted independent history circuit')
            if levels:
                resolved[node], = levels
        if resolved == known:
            break
        known = resolved
    else:
        raise ValueError('Independent history circuit did not settle')
    if 'Y' not in resolved:
        raise ValueError('Undriven independent history output')
    strong = [connections((d, s) for p, d, s in closed if p == 1-bit)
              for bit in (0, 1)]
    levels, floating = [], set()
    indices = {node: i for i, node in enumerate(nodes)}
    for node in nodes:
        bit = resolved.get(node)
        if bit is None:
            floating.add(tuple(sorted(indices[n] for n in islands.get(node, {node}))))
            levels.append(UNKNOWN)
        elif strong[bit].get(node, set()) & driven.keys():
            levels.append((LOW, HIGH)[bit])
        else:
            levels.append((WEAK_LOW, WEAK_HIGH)[bit])
    return SwitchState(tuple(levels), tuple(sorted(floating)))


@dataclass(frozen=True)
class SwitchState:
    dc_levels: tuple
    floating: tuple

    def advance(self, previous):
        levels = list(self.dc_levels)
        for i, level in enumerate(levels):
            if level in WEAK_LEVELS and previous[i] & ~WEAK_LEVELS[level]:
                levels[i] |= previous[i]
        for island in self.floating:
            charge = 0
            for i in island:
                charge |= previous[i]
            for i in island:
                levels[i] = charge
        return tuple(levels)


@lru_cache(maxsize=64)
def reachable_starts(netlist):
    """Follow all input-vector changes from each DC vector in the CDL.

    Keep the first shortest witness for each vector and charge state.
    Prefer single-pin events, then lexicographic pin-order vectors. A
    floating island can keep or share charge, and a pass-limited drive
    can preserve part of the old charge. Direct DC starts are implicit.
    """
    rows = [line.split() for line in netlist.splitlines() if line.strip()]
    header, = [row for row in rows if row[0].lower() == '.subckt']
    if header[-3:] != ['Y', 'VDD', 'VSS']:
        raise ValueError('Independent history requires a combinational CDL cell')
    pins = tuple(header[2:-3])
    mos = [row for row in rows if row[0][0].lower() == 'm']
    devices = tuple((gate, {'nfet_core': 1, 'pfet_core': 0}[model], drain, source)
                    for _, drain, gate, source, _, model, *_ in mos)
    nodes = sorted({node for gate, _, drain, source in devices for node in (gate, drain, source)}
                   - set(header[2:]))
    states = {bits: switch_state(devices, dict(zip(pins, bits), VDD=1, VSS=0), nodes)
              for bits in product((0, 1), repeat=len(pins))}
    successors = {bits: sorted((other for other in states if other != bits),
                               key=lambda other: (sum(a != b for a, b in zip(bits, other)), other))
                  for bits in states}
    seen = {(bits, state.dc_levels): (bits,) for bits, state in states.items()}
    queue = deque(seen)
    histories = defaultdict(list)
    while queue:
        bits, levels = queue.popleft()
        for target in successors[bits]:
            following = target, states[target].advance(levels)
            if following not in seen:
                seen[following] = seen[bits, levels] + (target,)
                queue.append(following)
                histories[target].append(seen[following])
    floating = frozenset(bits for bits, state in states.items() if state.floating)
    return pins, dict(histories), floating


def before_vector(key, pins, positive):
    _, source, _, _, table, _, _, when = key
    side = {term.lstrip('!'): int(not term.startswith('!')) for term in when.split(' & ') if term}
    side[source] = int(('rise' in table) != positive)
    return tuple(side[p] for p in pins)


def sample_plan(parsed, values, netlists, corner):
    """Pick one seeded grid point per selected sensitized edge."""
    rng = random.Random(f'{HISTORY_SAMPLE_SEED}:{corner}')
    gates = ('XOR2_X1', 'XNOR2_X1', 'MUX2_X1')
    aoi = ('AOI221_X1', 'AOI31_X1')
    # A partial assembly may have only the dual of the and-or-invert gate.
    compound = aoi if netlists.keys() & set(aoi) else ('OAI221_X1',)
    families = (('NAND4_X1', 'NOR4_X1', 'NOR4_X2'), compound)
    names = set(gates).union(*families) & netlists.keys()
    groups = defaultdict(list)
    for key in sorted(values):
        if key[0] in names and key[3] == 'combinational' and key[4] in ('cell_rise', 'cell_fall'):
            groups[key[:5] + key[7:]].append(key)
    choices = defaultdict(list)
    for cell in parsed.children('cell'):
        name, = cell.args
        if name not in names:
            continue
        pins, starts, floating = reachable_starts(netlists[name])
        output, = [pin for pin in cell.children('pin') if pin.args == ('Y',)]
        for arc in output.children('timing'):
            for table in ('cell_rise', 'cell_fall'):
                group = (name, arc.attrs['related_pin'], 'Y', 'combinational', table, arc.attrs.get('when', ''))
                if group not in groups:
                    continue
                key = rng.choice(groups[group])
                positive = arc.attrs['timing_sense'] == 'positive_unate'
                before = before_vector(key, pins, positive)
                if name in gates and before not in floating:
                    continue
                if histories := starts.get(before):
                    choices[name].append((key, pins, before, histories))
    for name in gates:
        if name in names and not choices[name]:
            raise ValueError('Missing independent history sample edges: ' + name)
    result = [probe for name in gates for probe in choices[name]]
    for family in families:
        candidates = [probe for name in family for probe in choices[name]]
        if candidates:
            result.append(rng.choice(candidates))
        elif names.intersection(family):
            raise ValueError('Missing independent history sample edges: ' + ', '.join(family))
    return result


def release_sample(text, corner):
    """Return the published view's entries, independent CDL, and sampled points."""
    values = writer.read_values(text)
    names = {key[0] for key in values if key[3] == 'combinational' and key[2] == 'Y'}
    netlists = {name: cdl(build(name)) for name in sorted(names)}
    return values, netlists, sample_plan(parse(text), values, netlists, corner)


class HistoryOracle(Oracle):
    def observe(self, key, pins, history, dwell, label, dc_output=None):
        name, source, output, _, table, slew, load, _ = key
        launch = (len(history)-1)*EVENT_SPACING + dwell
        ramp_end = launch + slew/.6
        stop = (ramp_end + 1500)*1e-12
        after = int(not history[-1][pins.index(source)])
        signals = {}
        for index, pin in enumerate(pins):
            points = [(0, history[0][index])]
            for step, (old, new) in enumerate(zip(history, history[1:]), 1):
                if old[index] != new[index]:
                    time = step*EVENT_SPACING
                    points.extend(((time, old[index]), (time+HISTORY_SLEW/.6, new[index])))
            if pin == source:
                points.extend(((launch, 1-after), (ramp_end, after)))
            signals[pin] = self.pwl(points) if len(points) > 1 else str(points[0][1]*self.voltage)
        wave = self.capture(name, pins, output, signals, load, source, label, stop=stop, step_ps=.1)
        launch_v = interpolate(wave, 2, launch*1e-12)
        error = abs(launch_v-dc_output) if dc_output is not None else 0.
        if error > LAUNCH_TOLERANCE + LAUNCH_BOUNDARY_V:
            return None, error
        rising = table == 'cell_rise'
        low, high = (.2, .8) if rising else (.8, .2)
        before_v = interpolate(wave, 2, (launch-100)*1e-12)/self.voltage
        after_v = interpolate(wave, 2, stop-100e-12)/self.voltage
        initial_ok = before_v <= .2 if rising else before_v >= .8
        final_ok = after_v >= .8 if rising else after_v <= .2
        if not initial_ok or not final_ok:
            raise ValueError('Nonfunctional independent history transition')
        threshold_start = (launch-100)*1e-12
        trigger = crossing(wave, 1, .5*self.voltage, bool(after), threshold_start)
        start, mid, end = (crossing(wave, 2, ratio*self.voltage, rising, threshold_start)
                           for ratio in (low, .5, high))
        # The DC call supplies the output reference for subsequent launches.
        reference_or_error = wave[0][2] if dc_output is None else error
        return dict(delay_ns=(mid-trigger)*1e9, transition_ns=(end-start)*1e9,
                    start=history, dwell_ps=dwell, launch_error_v=error), reference_or_error

    def readings(self, key, pins, before, histories):
        dc, dc_output = self.observe(key, pins, (before,), 1000, 'dc')
        result = [dc]
        for index, history in enumerate(histories, 1):
            previous = None
            for dwell in range(EVENT_SPACING, MAX_DWELL+1, DWELL_STEP):
                reading, error = self.observe(key, pins, history, dwell, f'start-{index}-{dwell}', dc_output)
                # Within 0.001 mV of the launch limit the two benches may
                # choose adjacent dwells. Keep both readings for this start.
                if error <= LAUNCH_TOLERANCE:
                    result.append(reading)
                    if previous is not None:
                        result.append(dict(previous, alternate_dwell=True))
                    if abs(error-LAUNCH_TOLERANCE) <= LAUNCH_BOUNDARY_V and dwell < MAX_DWELL:
                        next_dwell = dwell + DWELL_STEP
                        following, _ = self.observe(key, pins, history, next_dwell,
                                                    f'start-{index}-{next_dwell}', dc_output)
                        if following is not None:
                            result.append(dict(following, alternate_dwell=True))
                    break
                previous = reading
            else:
                raise ValueError(f'Independent history {history} did not settle at {MAX_DWELL} ps: {error:g} V')
        return result


def compare_extremes(readings, low, high, key):
    rows = []
    starts = defaultdict(list)
    for observation in readings:
        starts[observation['start']].append(observation)
    transition = (*key[:4], key[4].removeprefix('cell_')+'_transition', *key[5:])
    for quantity, entry in (('delay', key), ('transition', transition)):
        field = quantity+'_ns'
        for view, table in (('min', low), ('max', high)):
            values = [[reading[field] for reading in options] for options in starts.values()]
            # An alternative can be an extreme only if each other start
            # has a reading on its inner side. Each start uses one dwell.
            if view == 'min':
                ceiling = min(map(max, values))
                eligible = [r for r in readings if r[field] <= ceiling]
            else:
                floor = max(map(min, values))
                eligible = [r for r in readings if r[field] >= floor]
            value = table[entry]
            start = min(eligible, key=lambda r: abs(r[field]-value))
            observed = start[field]
            difference = abs(observed-value)*1000
            rows.append(dict(key=entry, view=view, table_ns=value, observed_ns=observed,
                             start=start['start'], dwell_ps=start['dwell_ps'],
                             absolute_difference_ps=difference,
                             passed=difference <= ABSOLUTE_TOLERANCE_PS))
    return rows
