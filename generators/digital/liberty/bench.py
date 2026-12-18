"""Project timing, constraint, charge and leakage measurement benches."""
import math
import re
from .config import SHIPPED_GRID
KINDS = ("cell_rise", "cell_fall", "rise_transition", "fall_transition")
def at_corner(text, corner):
    """Bind a unit-voltage stimulus to checked model wrappers and corner conditions.

    Only voltage-source ordinates and measurement voltages are scaled, never
    time coordinates, loads, search margins or integration windows.
    """
    from .config import corner_conditions, corner_key
    voltage, temperature, _ = corner_conditions(corner)
    corner = corner_key(corner)
    if text.count('.lib zpdk45.lib tt') != 1:
        raise ValueError('Corner/model mismatch')
    text = text.replace('.lib zpdk45.lib tt', '.lib '+('zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib')+' '+corner)
    text = re.sub(r'(?m)^\.temp .*$', f'.temp {temperature}', text)
    lines = []
    for line in text.splitlines():
        if line.startswith('V'):
            fields = line.split(maxsplit=3)
            stimulus = fields[3]
            if stimulus.startswith('PWL('):
                tokens = stimulus[4:-1].split()
                if len(tokens) % 2:
                    raise ValueError('Incomplete PWL stimulus')
                tokens[1::2] = [format(float(v)*voltage, '.16g') for v in tokens[1::2]]
                stimulus = 'PWL('+' '.join(tokens)+')'
            else:
                stimulus = format(float(stimulus)*voltage, '.16g')
            line = ' '.join([*fields[:3], stimulus])
        if line.startswith('.meas '):
            line = re.sub(r'val=([\d.]+)', lambda m: 'val='+format(float(m[1])*voltage,'.16g'), line)
        lines.append(line)
    return '\n'.join(lines)+'\n'


def deck(cell, pin, rising, slew_ps, load_ff, netlist=None, temperature_c=27, *, grid=SHIPPED_GRID):
    inputs = ('A',) if cell == 'INV_X1' else ('A', 'B') if cell == 'NAND2_X1' else ()
    if (pin not in inputs or type(slew_ps) not in (int,float) or type(load_ff) not in (int,float)
            or slew_ps not in grid.slews_ps or load_ff not in grid.loads_ff or type(rising) is not bool
            or temperature_c not in (25, 27)):
        raise ValueError('Outside inverter/two-input gate bench scope')
    start, end = (0, 1) if rising else (1, 0)
    ramp_end = 1e-9 + slew_ps * 1e-12 / 0.6
    output_edge = 'fall' if rising else 'rise'
    input_edge = 'rise' if rising else 'fall'
    low, high = (0.8, 0.2) if rising else (0.2, 0.8)
    lines = ['Project combinational timing bench',
             '.include ' + (netlist or cell + '.cdl'), '.lib zpdk45.lib tt',
             'VDD VDD 0 1.0', 'VSS VSS 0 0.0', f'.temp {temperature_c}', '.options tnom=27',
             f'V{pin} {pin} 0 PWL(0 {start} 1n {start} {ramp_end:.16g} {end} 5n {end})']
    lines += [f'V{p} {p} 0 1.0' for p in inputs if p != pin]
    lines += ['Xdut ' + ' '.join((*inputs, 'Y', 'VDD', 'VSS', cell)),
              f'Cload Y 0 {load_ff:.16g}f',
              '.tran 0.1p 5n 0 0.1p',
              f'.meas tran delay trig v({pin}) val=0.5 {input_edge}=1 targ v(Y) val=0.5 {output_edge}=1',
              f'.meas tran transition trig v(Y) val={low} {output_edge}=1 targ v(Y) val={high} {output_edge}=1',
              '.meas tran y_before find v(Y) at=0.9n',
              '.meas tran y_after find v(Y) at=4n', '.end', '']
    return '\n'.join(lines)


def measurements(text):
    values = {}
    for name, value in re.findall(r'(?m)^\s*(delay|transition|y_before|y_after)\s*=\s*(\S+)', text):
        if name in values:
            raise ValueError('Duplicate measurement')
        values[name] = float(value)
    if set(values) != {'delay', 'transition', 'y_before', 'y_after'} or not all(
            math.isfinite(v) for v in values.values()):
        raise ValueError('Missing or nonfinite native measurement')
    return values


def functional(values, rising):
    high, low = (values['y_before'], values['y_after']) if rising else (values['y_after'], values['y_before'])
    return high >= 0.8 and low <= 0.2 and values['transition'] > 0



def initial_clock_center(slew_ps):
    """Leave a 100 ps initialization plateau for wide ramps (project value)."""
    return min(.5e-9, .9e-9-slew_ps*1e-12/.6)


def dff_deck(rising, setup_ps, hold_ps, load_ff, temperature_c=25, slew_ps=40,
             clock_slew_ps=None, corner='tt', *, grid=SHIPPED_GRID, step_ps=.1,
             cell='DFF_X1', pins=('D', 'CLK'), pulse_pin='D', fixed=None, output_rising=None,
             static_driver=None):
    """Reset/sample bench with separate data and clock slews.

    Setup and hold are measured between nominal 50% crossings. Opposite
    linear data edges superpose when their ramps overlap; no upstream
    waveform code or measurement code is used.
    """
    clock_slew_ps = slew_ps if clock_slew_ps is None else clock_slew_ps
    if (type(rising) is not bool or temperature_c not in (25, 27)
            or any(type(v) not in (int,float) for v in (slew_ps,clock_slew_ps,load_ff,setup_ps,hold_ps))
            or slew_ps not in grid.slews_ps or clock_slew_ps not in grid.slews_ps
            or load_ff not in grid.loads_ff or type(step_ps) not in (int, float) or not 0 < step_ps <= 1
            or not all(math.isfinite(t) and -1024 <= t <= 1024 for t in (setup_ps, hold_ps))
            or setup_ps + hold_ps < 0):
        raise ValueError('Outside flip-flop bench scope')
    center = 2e-9
    ramp = slew_ps * 1e-12 / 0.6
    first, second = center - setup_ps * 1e-12, center + hold_ps * 1e-12
    def edge(t, crossing):
        return min(1.0, max(0.0, (t - (crossing - ramp / 2)) / ramp))
    times = sorted({0.0, first - ramp / 2, first + ramp / 2,
                    second - ramp / 2, second + ramp / 2, 5e-9})
    points = [(t, edge(t, first) - edge(t, second)) for t in times]
    if not rising:
        points = [(t, 1 - v) for t, v in points]
    data = ' '.join(f'{t:.16g} {v:.16g}' for t, v in points)
    ramp = clock_slew_ps * 1e-12 / 0.6
    initial = initial_clock_center(clock_slew_ps)
    clock_points = [(0, 0), (initial - ramp / 2, 0), (initial + ramp / 2, 1),
                    (1e-9 - ramp / 2, 1), (1e-9 + ramp / 2, 0),
                    (center - ramp / 2, 0), (center + ramp / 2, 1), (5e-9, 1)]
    clock = ' '.join(f'{t:.16g} {v}' for t, v in clock_points)
    output_rising = rising if output_rising is None else output_rising
    direction = 'rise' if output_rising else 'fall'
    low, high = (0.2, 0.8) if output_rising else (0.8, 0.2)
    includes = [f'.include {cell}.cdl']
    fixed = fixed or {}
    if static_driver is None:
        static_sources = [f'V{pin} {pin} 0 {value}' for pin, value in fixed.items()]
    else:
        from .config import FINAL_CELLS
        if (static_driver not in FINAL_CELLS or not static_driver.startswith('BUF_')
                or not fixed or fixed.keys() != set(pins) - {pulse_pin, 'CLK'}
                or any(value not in (0, 1) for value in fixed.values())):
            raise ValueError('Outside static buffer driver scope')
        includes.append(f'.include {static_driver}.cdl')
        static_sources = [line for pin, value in fixed.items() for line in (
            f'V{pin} drive_{pin} 0 {value}',
            f'Xdrive_{pin} drive_{pin} {pin} VDD VSS {static_driver}',
        )]
    return at_corner('\n'.join([
        'Project sequential timing bench',
        *includes, '.lib zpdk45.lib tt',
        'VDD VDD 0 1.0', 'VSS VSS 0 0.0', f'.temp {temperature_c}', '.options tnom=27',
        f'V{pulse_pin} {pulse_pin} 0 PWL({data})', f'VCLK CLK 0 PWL({clock})',
        *static_sources,
        'Xdut '+' '.join((*pins, 'Q', 'VDD', 'VSS', cell)), f'Cload Q 0 {load_ff}f',
        f'.tran {step_ps:g}p 5n 0 {step_ps:g}p',
        f'.meas tran delay trig v(CLK) val=0.5 rise=1 td=1.5n targ v(Q) val=0.5 {direction}=1 td=1.5n',
        f'.meas tran transition trig v(Q) val={low} {direction}=1 td=1.5n targ v(Q) val={high} {direction}=1 td=1.5n',
        '.meas tran y_before find v(Q) at=1.2n',
        '.meas tran y_after find v(Q) at=4n', '.end', '']), corner)


def bisect_constraint(predicate, lower_ps, upper_ps, resolution_ps=1):
    """Keep a failing lower and passing upper bound; return a <=1 ps bracket."""
    if resolution_ps != 1 or not lower_ps < upper_ps:
        raise ValueError('Constraint search resolution is frozen at 1 ps')
    if predicate(lower_ps) or not predicate(upper_ps):
        raise ValueError('Unbracketed constraint search')
    while upper_ps - lower_ps > resolution_ps:
        middle = (lower_ps + upper_ps) / 2
        if predicate(middle):
            upper_ps = middle
        else:
            lower_ps = middle
    return dict(fail_ps=lower_ps, pass_ps=upper_ps,
                estimate_ps=(lower_ps + upper_ps) / 2,
                resolution_ps=resolution_ps)


def independent_constraint(simulate, rising, axis):
    """project method: one edge/axis, partner 512 ps, 4 fF, 20%, 1 ps.

    ``simulate`` returns a functional settled delay in ps, or None for
    invalid capture. Failed search probes are expected boundary observations.
    Both nominal references must be functional and agree within 1 ps.
    """
    if type(rising) is not bool or axis not in ('setup', 'hold'):
        raise ValueError('Outside independent constraint scope')
    cache = {}
    def sample(setup, hold):
        key = (setup, hold)
        if key not in cache:
            cache[key] = simulate(rising, setup, hold, 4)
        return cache[key]
    nominal, settled = sample(256, 256), sample(512, 512)
    if (nominal is None or settled is None
            or not all(math.isfinite(v) and v > 0 for v in (nominal, settled))
            or abs(nominal - settled) > 1):
        raise ValueError('Unsettled DFF baseline or invalid nominal logic')
    def good(margin):
        value = sample(margin, 512) if axis == 'setup' else sample(512, margin)
        return value is not None and math.isfinite(value) and 0 < value <= settled * 1.2
    return dict(bisect_constraint(good, -512, 512), baseline_delay_ps=settled,
                maximum_delay_ps=settled * 1.2, partner_ps=512,
                simulator_calls=len(cache))


def joint_capture(simulate, rising, setup_ps, hold_ps, load_ff=4):
    """Probe capture with both requested margins using the settled-delay callback."""
    delay = simulate(rising, setup_ps, hold_ps, load_ff)
    return delay is not None and math.isfinite(delay) and delay > 0


def sensitized(cell, arc, contracts):
    """Refuse controlling side inputs before selection, even if metadata lies."""
    from .config import logic_value
    spec = contracts[cell]
    pin, side = arc['source'], arc['side']
    if pin not in spec['inputs'] or set(side) != set(spec['inputs']) - {pin}:
        raise ValueError('Wrong arc pins')
    first = logic_value(cell, dict(side, **{pin: 0}))
    last = logic_value(cell, dict(side, **{pin: 1}))
    if first == last or arc['positive'] != (last > first):
        raise ValueError('Controlling or incorrectly directed arc')
    return last > first


def logic_deck(cell, arc, rising, slew_ps, load_ff, contracts, corner='tt', *, grid=SHIPPED_GRID):
    """Sensitized combinational timing from generated transistor topology."""
    if (type(rising) is not bool or type(slew_ps) not in (int,float)
            or type(load_ff) not in (int,float)
            or slew_ps not in grid.slews_ps or load_ff not in grid.loads_ff):
        raise ValueError('Outside characterization grid')
    positive = sensitized(cell, arc, contracts)
    spec, pin = contracts[cell], arc['source']
    if cell in ('INV_X1', 'NAND2_X1'):
        return at_corner(deck(cell, pin, rising, slew_ps, load_ff, grid=grid), corner)
    start, end = (0, 1) if rising else (1, 0)
    output_rising = rising == positive
    output_edge = 'rise' if output_rising else 'fall'
    input_edge = 'rise' if rising else 'fall'
    low, high = (0.2, 0.8) if output_rising else (0.8, 0.2)
    ramp_end = 1e-9 + slew_ps * 1e-12 / 0.6
    lines = ['Project project method sensitized timing bench', '.include '+cell+'.cdl',
             '.lib zpdk45.lib tt', 'VDD VDD 0 1.0', 'VSS VSS 0 0.0',
             '.temp 27', '.options tnom=27',
             f'V{pin} {pin} 0 PWL(0 {start} 1n {start} {ramp_end:.16g} {end} 5n {end})']
    lines += [f'V{p} {p} 0 {bit}.0' for p, bit in arc['side'].items()]
    lines += ['Xdut '+' '.join((*spec['inputs'], 'Y', 'VDD', 'VSS', cell)),
              f'Cload Y 0 {load_ff:.16g}f', '.tran 0.1p 5n 0 0.1p',
              f'.meas tran delay trig v({pin}) val=0.5 {input_edge}=1 targ v(Y) val=0.5 {output_edge}=1',
              f'.meas tran transition trig v(Y) val={low} {output_edge}=1 targ v(Y) val={high} {output_edge}=1',
              '.meas tran y_before find v(Y) at=0.9n',
              '.meas tran y_after find v(Y) at=4n', '.end', '']
    return at_corner('\n'.join(lines), corner)


def sequential_deck(cell, measurement, rising, slew_ps, load_ff, *,
                    clock_slew_ps=None, setup_ps=512, hold_ps=512,
                    corner='tt', clear_enabled=True, transparent=True, grid=SHIPPED_GRID,
                    step_ps=.1, clk_low=False):
    """State-machine stimuli for clock, clear, latch and constraint measurements.

    Constraint searches call independent_constraint unchanged. RN recovery
    releases reset before the sampling edge. Removal keeps reset across that
    edge and observes the next capture, refusing an early escape from reset.
    Latch constraints observe data propagation before the closing G edge.
    """
    clock_slew_ps = slew_ps if clock_slew_ps is None else clock_slew_ps
    from .config import corner_conditions
    corner_conditions(corner)
    if (cell not in ('DFFR_X1', 'DFFR_X2', 'DLH_X1')
            or any(type(v) not in (int,float) for v in (slew_ps,clock_slew_ps,load_ff,setup_ps,hold_ps))
            or type(rising) is not bool or type(clear_enabled) is not bool
            or type(transparent) is not bool or type(clk_low) is not bool
            or (clk_low and measurement != 'clear') or slew_ps not in grid.slews_ps
            or load_ff not in grid.loads_ff or clock_slew_ps not in grid.slews_ps
            or type(step_ps) not in (int, float) or not 0 < step_ps <= 1
            or not all(math.isfinite(v) and -1024 <= v <= 1024 for v in (setup_ps, hold_ps))
            or setup_ps+hold_ps < 0):
        raise ValueError('Outside sequential bench scope')
    allowed = ('clock', 'clear', 'capture', 'recovery', 'removal') if cell.startswith('DFFR_') else ('data', 'gate', 'capture')
    if measurement not in allowed or (measurement in ('clear', 'recovery', 'removal') and rising != (measurement != 'clear')):
        raise ValueError('Outside sequential measurement/edge')
    if measurement == 'clear' and not clear_enabled:
        raise ValueError('Clear arc never switches with RN held high')
    if cell == 'DLH_X1' and not transparent:
        raise ValueError('Latch arc refused while G = 0')
    if cell.startswith('DFFR_') and measurement in ('clock', 'capture'):
        return at_corner(dff_deck(rising, setup_ps, hold_ps, load_ff, temperature_c=27,
                        slew_ps=slew_ps, clock_slew_ps=clock_slew_ps, grid=grid, step_ps=step_ps).replace(
            '.lib zpdk45_mc.lib tt', '.lib zpdk45.lib tt').replace(
            'DFF_X1', cell).replace('Xdut D CLK Q', 'VRN RN 0 1\nXdut D CLK RN Q'), corner)
    def wave(initial, events, slew):
        ramp = slew*1e-12/0.6
        points = [(0., float(initial))]
        value = initial
        for center, after in events:
            points += [(center-ramp/2, value), (center+ramp/2, after)]
            value = after
        points.append((5e-9, value))
        if any(b[0] <= a[0] for a,b in zip(points,points[1:])):
            raise ValueError('Overlapping initialization ramps')
        return 'PWL('+' '.join(f'{t:.16g} {v:.16g}' for t,v in points)+')'
    def pulse(initial):
        ramp = slew_ps*1e-12/0.6
        first, second = 2e-9-setup_ps*1e-12, 2e-9+hold_ps*1e-12
        def edge(t, center):
            return min(1., max(0., (t-center+ramp/2)/ramp))
        times = sorted({0.,first-ramp/2,first+ramp/2,second-ramp/2,second+ramp/2,5e-9})
        return 'PWL('+' '.join(f'{t:.16g} {(1-initial)*(edge(t,first)-edge(t,second))+initial*(1-edge(t,first)+edge(t,second)):.16g}' for t in times)+')'
    direction = 'rise' if rising else 'fall'
    low, high = (.2,.8) if rising else (.8,.2)
    before, after, late = 1.2e-9, 4e-9, 4.9e-9
    trigger, trigger_edge, trigger_td = 'D', direction, 1.3e-9
    target_td = 1.3e-9
    signals = {}
    if cell == 'DLH_X1':
        if measurement == 'data':
            signals = dict(D=wave(int(not rising), [(2e-9,int(rising))],slew_ps), G='1')
        elif measurement == 'gate':
            signals = dict(D=wave(int(not rising), [(1.5e-9,int(rising))],slew_ps),
                           G=wave(1,[(.8e-9,0),(2e-9,1)],clock_slew_ps))
            trigger, trigger_edge = 'G', 'rise'
        else:
            signals = dict(D=pulse(int(not rising)), G=wave(1,[(2e-9,0)],clock_slew_ps))
    elif measurement == 'clear':
        events = [(.5e-9, 1)]
        if clk_low:
            events.append((1e-9, 0))
        signals = dict(D='1', CLK=wave(0,events,clock_slew_ps),
                       RN=wave(1,[(2e-9,0)],slew_ps))
        trigger, trigger_edge = 'RN','fall'
    elif measurement == 'recovery':
        signals = dict(D='1', CLK=wave(0,[(2e-9,1)],clock_slew_ps),
                       RN=wave(0,[(2e-9-setup_ps*1e-12,1)],slew_ps))
        trigger, trigger_edge = 'CLK','rise'
    else:
        signals = dict(D='1', CLK=wave(0,[(initial_clock_center(clock_slew_ps),1),(1e-9,0),(2e-9,1),(2.8e-9,0),(3.5e-9,1)],clock_slew_ps),
                       RN=pulse(1))
        trigger, trigger_edge, trigger_td, target_td = 'CLK','rise',3.2e-9,3.2e-9
        before = 3.1e-9
    lines = ['Project parameterized sequential bench', '.include '+cell+'.cdl',
             '.lib zpdk45.lib tt', 'VDD VDD 0 1.0', 'VSS VSS 0 0.0',
             '.temp 27', '.options tnom=27']
    lines += [f'V{p} {p} 0 {v}' for p,v in signals.items()]
    pins = ('D','CLK','RN') if cell.startswith('DFFR_') else ('D','G')
    lines += ['Xdut '+' '.join((*pins,'Q','VDD','VSS',cell)), f'Cload Q 0 {load_ff}f',
        f'.tran {step_ps:g}p 5n 0 {step_ps:g}p',
        f'.meas tran delay trig v({trigger}) val=0.5 {trigger_edge}=1 td={trigger_td:.16g} targ v(Q) val=0.5 {direction}=1 td={target_td:.16g}',
        f'.meas tran transition trig v(Q) val={low} {direction}=1 td={target_td:.16g} targ v(Q) val={high} {direction}=1 td={target_td:.16g}',
        f'.meas tran y_before find v(Q) at={before:.16g}',
        f'.meas tran y_after find v(Q) at={after:.16g}', '.end','']
    return at_corner('\n'.join(lines), corner)


class MeasurementSetupError(ValueError):
    """Reader, capture or measurement-precondition error; never a product FAIL."""


class NonphysicalMeasurement(ValueError):
    """Nonphysical value after measurement preconditions have been validated."""


def cap_leak_plan(contracts):
    """Project the unchanged combined inventory; never selection an energy case."""
    from .config import power_plan
    return [case for case in power_plan(contracts)
            if case['quantity'] in ('capacitance', 'leakage')]


def positive_leakage(samples, voltage_v=1.):
    """The published 4--4.9 ns mean at 1 V, with a product positivity gate."""
    value = -integrate_wave(samples, 3, 4e-9, 4.9e-9) / .9e-9 * 1e9 * voltage_v
    if not math.isfinite(value):
        raise MeasurementSetupError('Nonfinite leakage')
    if value <= 0:
        raise NonphysicalMeasurement('Nonphysical leakage power')
    return value


def integrate_wave(samples, column, start, stop):
    """Trapezoidal integration with interpolated endpoints and closed coverage."""
    if (not samples or not math.isfinite(start) or not math.isfinite(stop) or start >= stop
            or any(len(r) != 5 or not all(math.isfinite(v) for v in r) for r in samples)
            or any(b[0] <= a[0] for a,b in zip(samples,samples[1:]))
            or samples[0][0] > start or samples[-1][0] < stop):
        raise MeasurementSetupError('Incomplete, nonfinite or unordered measurement window')
    def at(t):
        for a,b in zip(samples,samples[1:]):
            if a[0] <= t <= b[0]:
                return a[column]+(b[column]-a[column])*(t-a[0])/(b[0]-a[0])
        raise MeasurementSetupError('Truncated window')
    points = [(start,at(start))]+[(r[0],r[column]) for r in samples if start < r[0] < stop]+[(stop,at(stop))]
    return sum((b[0]-a[0])*(a[1]+b[1])/2 for a,b in zip(points,points[1:]))


def read_wave(text):
    """ngspice wrdata, single time scale, four explicitly ordered vectors."""
    try:
        rows = [tuple(map(float,line.split())) for line in text.splitlines() if line.strip()]
    except ValueError as exc:
        raise MeasurementSetupError('Invalid native waveform token') from exc
    if not rows or any(len(r) != 5 for r in rows):
        raise MeasurementSetupError('Expected time, voltage, pin current, supply current, output')
    # Validate the complete captured time axis as well as the integration window.
    integrate_wave(rows,1,rows[0][0],rows[-1][0])
    return rows


def charge_capacitance(samples, rising, start=1.8e-9, stop=2.4e-9, voltage_v=1.):
    if type(rising) is not bool:
        raise MeasurementSetupError('An input edge is required')
    charge = integrate_wave(samples,2,start,stop) * -1  # current into DUT
    delta = voltage_v if rising else -voltage_v
    first = next(r[1] for r in reversed(samples) if r[0] <= start)
    last = next(r[1] for r in samples if r[0] >= stop)
    if abs((last-first)-delta) > 1e-6:
        raise MeasurementSetupError('Incomplete pin transition')
    value = charge/delta
    if value <= 0 or not math.isfinite(value):
        raise NonphysicalMeasurement('Nonphysical input capacitance')
    return value*1e12  # pF


def power_deck(case, edge, contracts, label, corner='tt', *, selected=None):
    """Same generated CDL, grid, temperature and timing-stimulus functions."""
    cell, spec = case['cell'], contracts[case['cell']]
    quantity = case['quantity']
    if edge not in case['edges'] or not re.fullmatch(r'[A-Za-z0-9_-]+',label):
        raise MeasurementSetupError('Outside measurement inventory')
    source = case['source'] or (spec['inputs'][0] if spec['inputs'] else 'VDD')
    if quantity not in ('capacitance', 'leakage'):
        raise MeasurementSetupError('Internal power is not characterized')
    # Deterministic initialization, then a single pin edge or static vector.
    state = case.get('state', {p:0 for p in spec['inputs']})
    if quantity == 'capacitance':
        state = dict(state)
        if spec['arcs']:
            arc = next(a for a in spec['arcs'] if a['source']==source)
            state.update(arc['side'])
        if 'RN' in state: state['RN']=1
        if 'G' in state: state['G']=1
        state[source] = int(edge=='fall')
    if quantity == 'capacitance' and 'scan' in spec:
        data, alternate, select = spec['scan']
        if source == alternate:
            state[select] = 1
        elif source == select:
            state[alternate] = 1
    if quantity == 'capacitance' and source == 'RN' and edge == 'fall' and 'sequential' in spec:
        from generators.klayout.release import kit_version
        if (kit_version() if selected is None else selected) >= (6, 0):
            scan = spec.get('scan')
            data = scan[state[scan[2]]] if scan else 'D'
            state[data] = 1
    ramp = 40e-12/.6
    signals = {}
    for p,bit in state.items():
        if quantity == 'capacitance' and p == source:
            signals[p] = f'PWL(0 {bit} {2e-9-ramp/2:.16g} {bit} {2e-9+ramp/2:.16g} {1-bit} 5n {1-bit})'
        elif p in ('CLK','G'):
            # Sample D at 0.5 ns, return low at 1 ns if final low.
            signals[p] = f'PWL(0 0 0.45n 0 0.55n 1 0.95n 1 1.05n {bit} 5n {bit})'
        else:
            signals[p] = str(bit)
    text = '\n'.join(['Project charge/leakage bench','.include '+cell+'.cdl',
            '.lib zpdk45.lib tt','VDD VDD 0 1','VSS VSS 0 0','.temp 27','.options tnom=27',
            *[f'V{p} {p} 0 {v}' for p,v in signals.items()],
            'Xdut '+' '.join((*spec['inputs'],spec['output'],'VDD','VSS',cell)),
            f'Cload {spec["output"]} 0 4f','.end',''])
    # Remove timing measures: only qualified raw-vector readers produce power.
    text = re.sub(r'(?m)^\.meas .*\n|^\.tran .*\n','',text)
    control = '\n'.join(['.control','set noaskquit','set wr_singlescale','set numdgt=17',
                'tran 0.1p 5n 0 0.1p',
                f'wrdata {label}.wave v({source}) i(V{source if source != "VDD" else "DD"}) i(VDD) v({spec["output"]})',
                'quit','.endc','.end',''])
    return at_corner(text.replace('.lib zpdk45_mc.lib tt', '.lib zpdk45.lib tt').replace('.end\n',control), corner)


CLK_CAP_PINS = {'DFF_X1': 'CLK', 'DFFR_X1': 'CLK', 'DLH_X1': 'G',
                'DFF_X2': 'CLK', 'DFF_X4': 'CLK', 'DFFR_X2': 'CLK', 'SDFF_X1': 'CLK'}


def clk_cap_plan(contracts):
    """Each clock or gate pin with both initialized storage states."""
    return [dict(case, storage_state=state)
            for case in cap_leak_plan(contracts)
            if CLK_CAP_PINS.get(case['cell']) == case['source']
            and case['quantity'] == 'capacitance'
            for state in (0, 1)]


def clk_cap_deck(case, edge, contracts, label, corner='tt'):
    """Capture D before the unchanged 1.8--2.4 ns charge window."""
    if case not in clk_cap_plan(contracts):
        raise MeasurementSetupError('Outside initialized clock capacitance inventory')
    text = power_deck(case, edge, contracts, label)
    pin, state = case['source'], case['storage_state']
    bit = int(edge == 'fall')
    ramp = 40e-12/.6
    source = (f'V{pin} {pin} 0 PWL(0 0 0.45n 0 0.55n 1 0.95n 1 '
              f'1.05n {bit} {2e-9-ramp/2:.16g} {bit} '
              f'{2e-9+ramp/2:.16g} {1-bit} 5n {1-bit})')
    text = re.sub(r'^V'+pin+r' '+pin+r' 0 .*$', lambda _: source, text, flags=re.M)
    text = re.sub(r'^VD D 0 .*$', 'VD D 0 '+str(state), text, flags=re.M)
    return at_corner(text.replace('.lib zpdk45_mc.lib tt', '.lib zpdk45.lib tt'), corner)


def initialized_clk_capacitance(text, samples, case, edge, contracts, corner='tt'):
    """Refuse a missing capture before inspecting the sign of measured charge."""
    from .config import corner_conditions
    # Bind the complete stimulus, not a comment purporting to initialize it.
    label = re.search(r'wrdata ([A-Za-z0-9_-]+)\.wave ', text)
    if label is None or text != clk_cap_deck(case, edge, contracts, label[1], corner):
        raise MeasurementSetupError('Missing or altered premeasurement capture')
    voltage = corner_conditions(corner)[0]
    expected = case['storage_state']*voltage
    before = [r[4] for r in samples if 1.2e-9 <= r[0] <= 1.8e-9]
    if not before or max(abs(v-expected) for v in before) > .2*voltage:
        raise MeasurementSetupError('Clock capacitance storage initialization not captured')
    return charge_capacitance(samples, edge == 'rise', voltage_v=voltage)

