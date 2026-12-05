# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Public-pin cycle stimulus and independent voltage checks on the routed SRAM."""
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from subprocess import TimeoutExpired

from checks.common import ROOT, job_budget, write_json
from checks.mixed.execution import timed_command
from checks.sram.functional.scoreboard import Access
from examples.sram.bit.bench import LIMITS_V, SENSE_DELAY_PS, pulse
from examples.sram.bit.measure import interpolate, load_samples, stored_bit, window
from examples.sram.column.bench import PERIOD_PS
from generators.digital.liberty.config import CORNERS
from generators.klayout.manifest import executable
from generators.sram.timing.stimulus import READBACK_OPEN_PS

RISE = 150  # project value: leave time for the first inputs to settle before sampling.
FALL = RISE + PERIOD_PS//2  # project value: use a symmetric public clock.
INPUT_ASSERT_PS = 25  # project value: drive high inputs well before the sampling edge.
INPUT_FLIP_AFTER_RISE_PS = 100  # project value: probe address and data transparency during clock high.
INPUT_RESET_AFTER_FALL_PS = 70  # project value: return the flipped inputs to idle before the next cycle.
OUTPUT_LOAD_FF = 2  # project value: use the pilot's load on each output.
LATCH_LEAD_PS = 50  # project value: match the column's decision point before WL release.
TRANSIENT_STEP_PS = 2  # project value: resolve the inherited 10 ps input edges in transient runs.
CLOCK_SLEW_PS = 6  # The default 10 ps rail-to-rail clock edge, measured from 20% to 80%.
SLOW_CLOCK_SLEW_PS = 160  # Same clock slew as the slow timing pilot.
SLOW_CLOCK_CORNERS = ('ss', 'sf')
CLK_MIDPOINT_TOLERANCE = .01  # project value: allow numerical error at the source crossing.
CORNERS_VT = {k: v[:2] for k, v in CORNERS.items()} | {'fs': (1., 27), 'sf': (1., 27)}
DECK_HANG_GUARD_S = 900


def operations(words=4, bits=2, *, extended=False):
    """Each pair of neighbouring rows stores complementary bits."""
    mask = (1 << bits) - 1
    pattern = (1, 2, 0, 3)
    if words == 8:
        low = (1, mask ^ 1, 2, mask ^ 2)
        pattern = (*low, *(mask ^ value for value in low))
    elif extended:
        pattern = (1, 2, 2, 1)
    rows = []
    for invert in (0, mask):
        for address, value in enumerate(pattern):
            rows.append(Access(True, True, address, value ^ invert))
            rows.append(Access(True, False, address, 0))
        read_order = (2, 0, 3, 1) if words == 4 else tuple(range(words))
        rows.extend(Access(True, False, address, mask) for address in read_order)
        rows.extend((Access(False, False, 0, 0), Access(False, True, 1, pattern[1]^invert^mask),
                     Access(True, False, 1, 0)))
        if words == 8:
            # Switch address and chip select together after idle, including
            # a read in the lower bank and both ends of the upper bank.
            for address in (words//2 - 1, words//2, words - 1):
                rows.extend((Access(False, False, 0, 0), Access(True, False, address, 0)))
    if words == 8 or extended:
        # Keep both high-address partners live while walking every lane.
        rows.append(Access(True, True, 0, pattern[0] ^ mask))
        walking = dict.fromkeys(word for bit in range(bits) for word in (1 << bit, mask ^ (1 << bit)))
        for word in walking:
            rows.extend((Access(True, True, words - 1, word),
                         Access(True, False, words - 1, 0),
                         Access(True, False, words//2 - 1, mask)))
    return rows


def probes(aliases, words=4, bits=2):
    """Logical waveform roles mapped to the actual load-model terminals."""
    nets = {}
    for row in range(words):
        for bit in range(bits):
            for stem in ('Q', 'QB'):
                nets[f'{stem}{row}{bit}'] = aliases[f'{stem}{row}{bit}']
            for branch in ('q', 'qb'):
                key = f'wl{row}{bit}{branch}'
                nets[key] = aliases[f'Xsite{row}{bit}_M{branch}access_G']
            for line, transistor in [('bl','q'),('blb','qb')]:
                nets[f'{line}{row}{bit}'] = aliases[f'Xsite{row}{bit}_M{transistor}access_S']
    for bit in range(bits):
        for line in ('bl','blb'):
            nets[f'{line}_sense{bit}'] = aliases[f'Xcolumn{bit}_Minput_{line}_G']
            nets[f'pre{bit}_{line}'] = aliases[f'Xcolumn{bit}_Mpre_{line}_G']
            nets[f'drive{bit}_{line}'] = aliases[f'Xcolumn{bit}_Mdrive_lo_{line}_G']
        nets[f'sense{bit}'] = aliases[f'Xcolumn{bit}_Mtail_G']
        nets[f'out{bit}'] = aliases[f'Xreset{bit}_A']
        nets[f'outb{bit}'] = aliases[f'Xset{bit}_A']
    return {k:'v(xdut.'+v.lower()+')' for k,v in nets.items()} | {
        f'y{bit}': f'v(y{bit})' for bit in range(bits)}


def edge_inputs(words, bits):
    return {'CS': 'cs', 'WE': 'we',
            **{f'A[{b}]': f'a{b}' for b in reversed(range((words - 1).bit_length()))},
            **{f'DIN[{b}]': f'd{b}' for b in reversed(range(bits))}}


def edge_levels(op, words, bits):
    return dict(CLK=1, CS=int(op.selected), WE=int(op.writing), VDD=1, VSS=0,
                **{f'A[{b}]': op.address >> b & 1 for b in range((words - 1).bit_length())},
                **{f'DIN[{b}]': op.data >> b & 1 for b in range(bits)})


def clock_half_edge(clock_slew_ps):
    return clock_slew_ps / 1.2  # 20–80% spans 60% of the linear rail-to-rail edge.


def sources(rows, vdd, ignore_cs=False, *, words=4, bits=2, clock_slew_ps=CLOCK_SLEW_PS):
    starts = [PERIOD_PS*i for i in range(len(rows))]
    half = clock_half_edge(clock_slew_ps)
    points = [(0, 0)]
    for s in starts:
        points.extend(((s+RISE-half, 0), (s+RISE+half, vdd),
                       (s+FALL-half, vdd), (s+FALL+half, 0)))
    clock = ' '.join(f'{at:.15g}p {voltage:g}' for at, voltage in points)
    result = [f'Vclk clk 0 PWL({clock})']
    for pin, name in edge_inputs(words, bits).items():
        intervals = []
        for s, op in zip(starts, rows):
            high = (pin == 'CS' and ignore_cs) or edge_levels(op, words, bits)[pin]
            # Inputs change during clock high, after sampling, to expose
            # transparent address/data paths into the array and output latch.
            if high:
                intervals.append((s+INPUT_ASSERT_PS, s+RISE+INPUT_FLIP_AFTER_RISE_PS))
            elif name[0] in ('a','d'):
                intervals.append((s+RISE+INPUT_FLIP_AFTER_RISE_PS, s+FALL+INPUT_RESET_AFTER_FALL_PS))
        result.append(f'V{name} {name} 0 {pulse(intervals,vdd)}')
    return result


class SimulationFailure(RuntimeError):
    pass


def simulate(work, contract, aliases, corner, rows, ignore_cs=False, tag=None, *, use_klu=False,
             clock_slew_ps=CLOCK_SLEW_PS):
    vdd, temp = CORNERS_VT[corner]
    file = 'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib'
    name = tag or corner + ('-ignored-cs' if ignore_cs else '')
    words, bits = contract.data['words'], contract.data['bits_per_word']
    signals = probes(aliases, words, bits)
    public_inputs = {n: f'v({n})' for n in ('clk', *edge_inputs(words, bits).values(), 'vdd')}
    signals.update(public_inputs)
    vectors = list(dict.fromkeys(signals.values()))
    interface = dict(CLK='clk', CS='cs', WE='we', VDD='vdd', VSS='0')
    for bus, stem in [('A','a'),('DIN','d'),('DOUT','y')]:
        for bit, pin in enumerate(reversed(contract.port_bits[bus])):
            interface[pin] = stem+str(bit)
    stop = len(rows)*PERIOD_PS + RISE
    deck, data = work/(name+'.cir'), work/(name+'.dat')
    data.unlink(missing_ok=True)
    deck.write_text('\n'.join([
        'Routed synchronous SRAM '+corner, f'.lib "{ROOT/"models/lib"/file}" {corner}',
        '.include loaded.spice', f'.temp {temp}', '.options tnom=27',
        f'Vdd vdd 0 {vdd}', ' '.join(['Xdut', *(interface[k] for k in contract.terminals),
                                      contract.data['master']]),
        *(f'Cout{b} y{b} 0 {OUTPUT_LOAD_FF}f' for b in range(bits)),
        *sources(rows, vdd, ignore_cs, words=words, bits=bits, clock_slew_ps=clock_slew_ps),
        '.control', *(['set klu'] if use_klu else []),
        'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15',
        'save '+' '.join(vectors), f'tran {TRANSIENT_STEP_PS}p {stop}p 0 {TRANSIENT_STEP_PS}p',
        f'wrdata {data.name} '+' '.join(vectors), 'quit', '.endc', '.end', '']))
    try:
        result = timed_command([executable('ngspice'), '-n', '-b', deck.name], work/(name+'.log'),
                               mode='core', cwd=work, timeout=DECK_HANG_GUARD_S,
                               extra_env={'OMP_NUM_THREADS': '1', 'OMP_THREAD_LIMIT': '1'})
        log = result.stdout + result.stderr
        if use_klu and 'Using KLU as Direct Linear Solver' not in log:
            raise RuntimeError('ngspice did not select KLU')
        for line in log.splitlines():
            if line.strip().lower().startswith(('error', 'fatal', 'doanalyses', 'run simulation(s) aborted')):
                raise RuntimeError(line.strip())
        times, values = load_samples(data, 'time', vectors, 0, stop*1e-12)
    except (OSError, RuntimeError, TimeoutExpired, ValueError) as exc:
        if words == 4 and not use_klu:
            raise
        raise SimulationFailure(f'{name}: {exc}') from exc
    axis = [t*1e12 for t in times]
    axis[-1] = float(stop)  # load_samples already verified the final time.
    return axis, {key:values[vector] for key,vector in signals.items()}


def edge_time(times, volts, level, rising):
    for t, u, v, w in zip(times, times[1:], volts, volts[1:]):
        crossed = v < level <= w if rising else v > level >= w
        if crossed:
            return t+(u-t)*(level-v)/(w-v)
    return None


def judge(times, volts, rows, vdd, words=4, bits=2, *, clock_slew_ps=CLOCK_SLEW_PS, extended=False):
    state = {}
    output = None
    results = []
    diagnostics = words == 8 or extended
    default_half = clock_half_edge(CLOCK_SLEW_PS)
    # Allow the slower falling edge to finish in its own cycle. Bound the
    # DOUT observation by the qualified settling time after the rising edge.
    phase_offset = max(0, clock_half_edge(clock_slew_ps) - default_half)
    output_offset = min(phase_offset, RISE + READBACK_OPEN_PS - PERIOD_PS)
    for i, op in enumerate(rows):
        cycle_start, cycle_end = i*PERIOD_PS, (i+1)*PERIOD_PS
        begin, end = cycle_start + phase_offset, cycle_end + phase_offset
        output_begin, output_end = cycle_start + output_offset, cycle_end + output_offset
        setup = cycle_start + RISE - default_half
        next_setup = min(times[-1], cycle_end + RISE - default_half)
        errors = []
        deltas = []
        separations = []
        phase = []
        precharge = []

        def span(net, lo=begin, hi=end):
            return window(times, volts[net], lo, hi)

        def sample(net, at):
            return interpolate(times, volts[net], at)

        def rail(net, expected, lo, hi):
            values = span(net, lo, hi)
            return min(values) >= .8*vdd if expected else max(values) <= .2*vdd

        def require(ok, message):
            if not ok and message not in errors:
                errors.append(message)

        def transition(key, level, rising):
            lo, hi = bisect_left(times, begin), bisect_left(times, end)+1
            return edge_time(times[lo:hi], volts[key][lo:hi], level*vdd, rising)

        for row in range(words):
            selected = row == op.address and op.selected
            for bit in range(bits):
                for branch in ('q','qb'):
                    key = f'wl{row}{bit}{branch}'
                    if selected:
                        require(rail(key, 0, begin, setup) and
                                max(span(key)) >= .8*vdd and sample(key,end) <= .2*vdd,
                                f'WL{row} missing selection or release')
                    else:
                        require(max(span(key)) <= .2*vdd, f'unselected WL{row} high')
                q, qb = f'Q{row}{bit}', f'QB{row}{bit}'
                if row in state and not selected:
                    old = (state[row] >> bit) & 1
                    require(rail(q, old, begin,end) and rail(qb,1-old,begin,end),
                            f'unselected Q{row}{bit} disturbed')
                if selected and op.mode == 'read':
                    old = (state[row] >> bit) & 1
                    separation = min((2*old-1)*(a-b) for a,b in zip(span(q),span(qb)))
                    separations.append(separation)
                    require(separation > 0, f'read upset Q{row}{bit}')
        previous = output
        if op.mode == 'write':
            state[op.address] = op.data
        if op.mode == 'read':
            output = state[op.address]
        for bit in range(bits):
            if previous is not None:
                last = output_end if op.mode != 'read' else setup
                require(rail(f'y{bit}', (previous>>bit)&1, output_begin,last), f'DOUT[{bit}] hold')
            if output is not None:
                require(rail(f'y{bit}', (output>>bit)&1, output_end, next_setup),
                        f'DOUT[{bit}] settled')
            for row, value in state.items():
                stored = stored_bit(sample(f'Q{row}{bit}',end), sample(f'QB{row}{bit}',end), vdd)
                require(stored == (value>>bit)&1, f'Q{row}{bit} readback')
            for line in ('bl','blb'):
                driver = f'drive{bit}_{line}'
                if op.mode != 'write':
                    require(max(span(driver)) <= .2*vdd, f'write driver active during {op.mode}')
                pre = f'pre{bit}_{line}'
                require(sample(pre,setup) <= .2*vdd and sample(pre,next_setup) <= .2*vdd,
                        'precharge did not recover')
            if not op.selected:
                require(max(span(f'sense{bit}')) <= .2*vdd, 'sense during idle')
                continue
            wl = f'wl{op.address}{bit}q'
            wl_on = transition(wl,.2,True)
            wl_off = transition(wl,.2,False)
            if wl_on is None or wl_off is None or wl_off <= wl_on:
                require(False, 'missing wordline phase')
                continue
            for line in ('bl','blb'):
                pre = f'pre{bit}_{line}'
                require(rail(pre, 1, wl_on, wl_off), 'precharge overlaps wordline')
                driver_on = transition(f'drive{bit}_{line}', .2, True)
                if driver_on is not None:
                    require(sample(pre,driver_on) >= .8*vdd, 'precharge overlaps write drive')
            sense = f'sense{bit}'
            if op.mode == 'write':
                require(max(span(sense)) <= .2*vdd, 'sense during write')
                low_line = 'blb' if op.data & (1<<bit) else 'bl'
                mid = (wl_on+wl_off)/2
                for line in ('bl','blb'):
                    value = sample(f'drive{bit}_{line}', mid)
                    require(value >= .8*vdd if line == low_line else value <= .2*vdd,
                            f'incorrect write drive bit {bit}')
                continue
            sign = 2*((output>>bit)&1)-1
            enable = transition(sense,.2,True)
            timing = dict(bit=bit, wl_on_ps=wl_on-cycle_start, wl_off_ps=wl_off-cycle_start,
                          sense_on_ps=None if enable is None else enable-cycle_start)
            phase.append(timing)
            if diagnostics:
                timing['differential'] = []
            require(enable is not None and wl_on < enable < wl_off, 'sense outside selected WL')
            if words == 8:
                bl = span(f'bl_sense{bit}', wl_on, wl_off)
                blb = span(f'blb_sense{bit}', wl_on, wl_off)
                lo, hi = bisect_right(times, wl_on), bisect_left(times, wl_off)
                axis = [wl_on, *times[lo:hi], wl_off]
                crossing = edge_time(axis, [sign*(a-b) for a,b in zip(bl, blb, strict=True)],
                                     LIMITS_V['read_delta'], True)
                margin = None if enable is None or crossing is None else enable - crossing
                timing['sense_margin_ps'] = margin
                require(margin is not None and margin > 0, f'bit {bit} sense precedes 50 mV crossing')
            precharged = [sample(n,wl_on) for n in (f'bl_sense{bit}', f'blb_sense{bit}')]
            precharge.append(dict(bit=bit, bl_v=precharged[0], blb_v=precharged[1]))
            require(min(precharged) >= .8*vdd and abs(precharged[0]-precharged[1]) <= LIMITS_V['read_delta'],
                    'bitlines not precharged before read')
            taps = ('_sense', '0', str(words-1))
            if diagnostics and str(op.address) not in taps:
                taps += (str(op.address),)
            for event, at in (('sense_enable', enable), ('after_wordline', wl_on+SENSE_DELAY_PS)):
                selected = at is not None and wl_on <= at <= wl_off
                require(selected, 'missing differential observation window')
                if not selected and (not diagnostics or at is None or not begin <= at <= end):
                    continue
                for tap in taps:
                    delta = sign*(sample(f'bl{tap}{bit}',at)-sample(f'blb{tap}{bit}',at))
                    if diagnostics:
                        timing['differential'].append(dict(event=event, tap=tap, time_ps=at-cycle_start,
                                                           signed_delta_v=delta))
                    if selected:
                        deltas.append(delta)
                        require(delta >= LIMITS_V['read_delta'], f'bit {bit} signed differential at {tap}')
            release = transition(wl, .5, False)
            decision = None if release is None else release - LATCH_LEAD_PS
            if decision is None or decision <= wl_on:
                require(False, 'missing latch observation window')
            else:
                sense_at_decision = sample(sense, decision)
                sense_output = [sample(f'{node}{bit}', decision) for node in ('out', 'outb')]
                if diagnostics:
                    timing.update(decision_ps=decision-cycle_start, sense_at_decision_v=sense_at_decision,
                                  sense_output_v=sense_output)
                require(sense_at_decision >= .8*vdd, 'sense enable low at latch observation')
                require(stored_bit(*sense_output, vdd) == (output>>bit)&1, f'sense output {bit}')
        results.append(dict(cycle=i, mode=op.mode, **asdict(op), expected_dout=output,
                            dout_v=[sample(f'y{b}', output_end) for b in reversed(range(bits))],
                            storage_v=[[sample(f'Q{r}{b}', end) for b in reversed(range(bits))]
                                       for r in range(words)],
                            phase=phase, precharge=precharge, minimum_delta_v=min(deltas,default=None),
                            selected_min_q_separation_v=min(separations,default=None), errors=errors))
        if diagnostics and op.mode == 'idle':
            results[-1]['idle_peak_v'] = [
                dict(bit=b,
                     addressed_wl=max(max(span(f'wl{op.address}{b}{branch}')) for branch in ('q', 'qb')),
                     write_drive=max(max(span(f'drive{b}_{line}')) for line in ('bl', 'blb')),
                     sense=max(span(f'sense{b}')))
                for b in range(bits)]
    return results


def replay_samples(results, times, volts, vdd, contract):
    """Save actual edge inputs in CDL order and settled output bits in bus order."""
    for r in results:
        begin = r['cycle']*PERIOD_PS
        levels = {}
        words, bits = contract.data['words'], contract.data['bits_per_word']
        for pin, node in edge_inputs(words, bits).items():
            v = interpolate(times, volts[node], begin+RISE)
            levels[pin] = 0 if v <= .2*vdd else 1 if v >= .8*vdd else None
        r['sampled_inputs'] = [levels[p] for p in contract.terminals if p in levels]
        intended = Access(r['selected'], r['writing'], r['address'], r['data'])
        ordered = edge_levels(intended, words, bits)
        expected = [ordered[p] for p in contract.terminals if p in levels]
        if r['sampled_inputs'] != expected:
            r['errors'].append('Public input levels at the sampling edge')
        crossing = interpolate(times, volts['clk'], begin + RISE)
        if abs(crossing - .5*vdd) > CLK_MIDPOINT_TOLERANCE*vdd:
            r['errors'].append('Missing public clock sampling edge')
        r['measured_dout'] = [0 if v <= .2*vdd else 1 if v >= .8*vdd else None for v in r['dout_v']]


def coverage(results, words=4, bits=2, *, extended=False):
    """A truncated history or a disconnected transition cannot clear a corner."""
    for bit in range(bits):
        for address in range(words):
            writes = {r['data']>>bit & 1 for r in results if r['mode']=='write' and r['address']==address}
            reads = {r['measured_dout'][bits-1-bit] for r in results
                     if r['mode']=='read' and r['address']==address}
            assert writes == {0,1} and reads == {0,1}, f'Incomplete row {address} bit {bit} trace'
    assert {r['writing'] for r in results if r['mode']=='idle'} == {False,True}, 'Missing idle mode'
    transitions = tuple(zip(results, results[1:]))
    pairs = {(a['address'], a['data']) for a,b in transitions
             if a['mode']=='write' and b['mode']=='read' and a['address']==b['address']}
    assert all(sum(row == address for row, _ in pairs) >= 2 for address in range(words)), (
        'Missing immediate addressed readbacks')
    if words == 8:
        idle_reads = {b['address'] for a, b in transitions
                      if a['mode'] == 'idle' and a['address'] == 0 and b['mode'] == 'read'}
        assert {words//2 - 1, words//2, words - 1} <= idle_reads, 'Missing idle-to-bank reads'
    if words == 8 or extended:
        modes = {(a['mode'], b['mode']) for a, b in transitions}
        assert all((a, b) in modes for a in ('read', 'write') for b in ('read', 'write')), (
            'Missing back-to-back access mode')
        actual = {r['data'] for r in results if r['mode'] == 'write' and r['address'] == words-1}
        mask = (1 << bits)-1
        walking = {word for b in range(bits) for word in (1 << b, mask ^ (1 << b))}
        assert walking <= actual, 'Missing walking bit writes on the far row'


def traces(work, contract, aliases, *, extended=False):
    words, bits = contract.data['words'], contract.data['bits_per_word']
    history = () if (words, bits) == (4, 2) else (words, bits)
    rows = operations(*history, extended=extended)
    simulator_options = {'use_klu': True} if extended else {}
    judge_options = {'extended': True} if extended else {}
    simulator_failures = {}
    summary = {}
    slow_summary = {}
    errors = []
    write_json(work/'stimulus.json', dict(contract_sha256=contract.sha256, period_ps=PERIOD_PS,
               clock_rise_ps=RISE, clock_fall_ps=FALL, terminals=contract.terminals,
               normalized_sources=sources(rows, 1., words=words, bits=bits),
               cycles=[asdict(op) for op in rows],
               sampled_pin_levels=[[edge_levels(op, words, bits).get(pin) for pin in contract.terminals]
                                   for op in rows]))

    def measure(case):
        corner, slew = case
        vdd, _ = CORNERS_VT[corner]
        name = corner if slew == CLOCK_SLEW_PS else f'{corner}-clk{slew}'
        trace = work/(name+'-trace.json')
        trace.unlink(missing_ok=True)
        clock_options = {} if slew == CLOCK_SLEW_PS else {'clock_slew_ps': slew}
        options = {} if slew == CLOCK_SLEW_PS else {'tag': name}
        try:
            t, volts = simulate(work, contract, aliases, corner, rows,
                                **simulator_options, **clock_options, **options)
        except SimulationFailure as exc:
            return name, None, str(exc)
        results = judge(t, volts, rows, vdd, *history, **clock_options, **judge_options)
        replay_samples(results, t, volts, vdd, contract)
        return name, results, None

    # A disabled write must activate neither the addressed WL nor a driver.
    disabled = [Access(False, True, 2, (1 << bits) - 1)]

    def idle_trace(name, ignored):
        trace = work/(name+'-trace.json')
        trace.unlink(missing_ok=True)
        try:
            t, volts = simulate(work, contract, aliases, 'tt', disabled, ignore_cs=ignored,
                                tag=name, **simulator_options)
        except SimulationFailure as exc:
            return None, str(exc)
        result, = judge(t, volts, disabled, CORNERS_VT['tt'][0], *history, **judge_options)
        write_json(trace, result)
        return result, None

    cases = [(corner, CLOCK_SLEW_PS) for corner in CORNERS_VT]
    if words == 8:
        cases.extend((corner, SLOW_CLOCK_SLEW_PS) for corner in SLOW_CLOCK_CORNERS)
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        histories = [pool.submit(measure, case) for case in cases]
        idle_runs = {name: pool.submit(idle_trace, name, ignored)
                     for name, ignored in (('disabled-cs', False), ('ignored-cs', True))}
    histories = [future.result() for future in histories]
    for (corner, slew), (name, results, failure) in zip(cases, histories, strict=True):
        if failure is not None:
            simulator_failures[name] = failure
            continue
        vdd, temp = CORNERS_VT[corner]
        write_json(work/(name+'-trace.json'), results)
        failures = [r for r in results if r['errors']]
        if failures:
            first = failures[0]
            errors.append(f'{name} cycle {first["cycle"]} {first["mode"]}: '+', '.join(first['errors']))
        else:
            coverage(results, *history, extended=extended)
        row = dict(cycles=len(results), failed_cycles=len(failures), vdd=vdd,
                   temperature_c=temp, reads=sum(r['mode']=='read' for r in results),
                   minimum_delta_v=min((r['minimum_delta_v'] for r in results
                                        if r['minimum_delta_v'] is not None), default=None),
                   minimum_q_separation_v=min(r['selected_min_q_separation_v'] for r in results
                                              if r['mode'] == 'read'))
        if words == 8:
            row['minimum_sense_margin_ps'] = min(
                (p['sense_margin_ps'] for r in results for p in r['phase']
                 if p['sense_margin_ps'] is not None), default=None)
        if slew == CLOCK_SLEW_PS:
            summary[corner] = row
        else:
            slow_summary[corner] = dict(row, clock_slew_ps=slew)
    if not simulator_failures:
        assert set(summary) == {'tt', 'ss', 'ff', 'fs', 'sf'}, 'Missing PVT or strength-ratio probe'
    write_json(work/'corner-summary.json', summary)
    if words == 8:
        write_json(work/'slow-clock-summary.json', slow_summary)
    controls = {}
    idle = {}
    for name, future in idle_runs.items():
        result, failure = future.result()
        if failure is None:
            idle[name] = result
        else:
            simulator_failures[name] = failure
    expected = {'unselected WL2 high', 'write driver active during idle'}
    if history or extended or simulator_failures:
        write_json(work/'simulator-failures.json', simulator_failures)
    errors.extend(f'Simulator failure: {message}' for message in simulator_failures.values())
    if len(idle) < 2:
        return summary, controls, errors
    if not idle['disabled-cs']['errors'] and expected <= set(idle['ignored-cs']['errors']):
        controls['ignored_cs'] = sorted(expected)
    else:
        errors.append('CS control did not distinguish a disabled edge from an active wordline and driver')
    return summary, controls, errors
