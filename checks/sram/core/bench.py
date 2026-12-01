# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Public-pin cycle stimulus and independent voltage checks on the routed SRAM."""
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from checks.common import ROOT, job_budget, write_json
from checks.mixed.execution import timed_command
from checks.sram.functional.scoreboard import Access
from examples.sram.bit.bench import LIMITS_V, SENSE_DELAY_PS, pulse
from examples.sram.bit.measure import interpolate, load_samples, stored_bit, window
from examples.sram.column.bench import PERIOD_PS
from generators.digital.liberty.config import CORNERS
from generators.klayout.manifest import executable

RISE = 150  # project value: leave time for the first inputs to settle before sampling.
FALL = RISE + PERIOD_PS//2  # project value: use a symmetric public clock.
INPUT_ASSERT_PS = 25  # project value: drive high inputs well before the sampling edge.
INPUT_FLIP_AFTER_RISE_PS = 100  # project value: probe address and data transparency during clock high.
INPUT_RESET_AFTER_FALL_PS = 70  # project value: return the flipped inputs to idle before the next cycle.
OUTPUT_LOAD_FF = 2  # project value: use the pilot's load on each output.
LATCH_LEAD_PS = 50  # project value: match the column's decision point before WL release.
TRANSIENT_STEP_PS = 2  # project value: resolve the inherited 10 ps input edges in transient runs.
EDGE_HALF_PS = 5  # Half of the 10 ps transition in pulse().
CLK_MIDPOINT_TOLERANCE = .01  # project value: allow numerical error at the source crossing.
CORNERS_VT = {k: v[:2] for k, v in CORNERS.items()} | {'fs': (1., 27), 'sf': (1., 27)}
DECK_HANG_GUARD_S = 900


def operations():
    """Each pair of neighbouring rows stores complementary bits."""
    pattern = (1, 2, 0, 3)
    rows = []
    for invert in (0, 3):
        for address, value in enumerate(pattern):
            rows.append(Access(True, True, address, value ^ invert))
            rows.append(Access(True, False, address, 0))
        rows.extend(Access(True, False, address, 3) for address in (2, 0, 3, 1))
        rows.extend((Access(False, False, 0, 0), Access(False, True, 1, pattern[1]^invert^3),
                     Access(True, False, 1, 0)))
    return rows


def probes(aliases):
    """Logical waveform roles mapped to the actual load-model terminals."""
    nets = {}
    for row in range(4):
        for bit in range(2):
            for stem in ('Q', 'QB'):
                nets[f'{stem}{row}{bit}'] = aliases[f'{stem}{row}{bit}']
            for branch in ('q', 'qb'):
                key = f'wl{row}{bit}{branch}'
                nets[key] = aliases[f'Xsite{row}{bit}_M{branch}access_G']
            for line, transistor in [('bl','q'),('blb','qb')]:
                nets[f'{line}{row}{bit}'] = aliases[f'Xsite{row}{bit}_M{transistor}access_S']
    for bit in range(2):
        for line in ('bl','blb'):
            nets[f'{line}_sense{bit}'] = aliases[f'Xcolumn{bit}_Minput_{line}_G']
            nets[f'pre{bit}_{line}'] = aliases[f'Xcolumn{bit}_Mpre_{line}_G']
            nets[f'drive{bit}_{line}'] = aliases[f'Xcolumn{bit}_Mdrive_lo_{line}_G']
        nets[f'sense{bit}'] = aliases[f'Xcolumn{bit}_Mtail_G']
        nets[f'out{bit}'] = aliases[f'Xreset{bit}_A']
        nets[f'outb{bit}'] = aliases[f'Xset{bit}_A']
    return {k:'v(xdut.'+v.lower()+')' for k,v in nets.items()} | {'y0':'v(y0)','y1':'v(y1)'}


def sources(rows, vdd, ignore_cs=False):
    starts = [PERIOD_PS*i for i in range(len(rows))]
    result = [f'Vclk clk 0 {pulse([(s+RISE,s+FALL) for s in starts],vdd)}']
    for name in ('cs', 'we', 'a1', 'a0', 'd1', 'd0'):
        intervals = []
        for s, op in zip(starts, rows):
            values = dict(cs=op.selected or ignore_cs, we=op.writing,
                          a1=op.address>>1, a0=op.address&1, d1=op.data>>1, d0=op.data&1)
            # Inputs change during clock high, after sampling, to expose
            # transparent address/data paths into the array and output latch.
            if values[name]:
                intervals.append((s+INPUT_ASSERT_PS, s+RISE+INPUT_FLIP_AFTER_RISE_PS))
            elif name[0] in ('a','d'):
                intervals.append((s+RISE+INPUT_FLIP_AFTER_RISE_PS, s+FALL+INPUT_RESET_AFTER_FALL_PS))
        result.append(f'V{name} {name} 0 {pulse(intervals,vdd)}')
    return result


def simulate(work, contract, aliases, corner, rows, ignore_cs=False, tag=None):
    vdd, temp = CORNERS_VT[corner]
    file = 'zpdk45_mc.lib' if corner == 'tt' else 'zpdk45_corner.lib'
    name = tag or corner + ('-ignored-cs' if ignore_cs else '')
    signals = probes(aliases)
    public_inputs = {n:'v('+n+')' for n in ('clk','cs','we','a1','a0','d1','d0','vdd')}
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
        f'Cout0 y0 0 {OUTPUT_LOAD_FF}f', f'Cout1 y1 0 {OUTPUT_LOAD_FF}f', *sources(rows,vdd,ignore_cs),
        '.control', 'set wr_vecnames', 'set wr_singlescale', 'set numdgt=15',
        'save '+' '.join(vectors), f'tran {TRANSIENT_STEP_PS}p {stop}p 0 {TRANSIENT_STEP_PS}p',
        f'wrdata {data.name} '+' '.join(vectors), 'quit', '.endc', '.end', '']))
    timed_command([executable('ngspice'), '-n', '-b', deck.name], work/(name+'.log'),
                  mode='core', cwd=work, timeout=DECK_HANG_GUARD_S,
                  extra_env={'OMP_NUM_THREADS': '1', 'OMP_THREAD_LIMIT': '1'})
    times, values = load_samples(data, 'time', vectors, 0, stop*1e-12)
    axis = [t*1e12 for t in times]
    axis[-1] = float(stop)  # load_samples already verified the final time.
    return axis, {key:values[vector] for key,vector in signals.items()}


def edge_time(times, volts, level, rising):
    for t, u, v, w in zip(times, times[1:], volts, volts[1:]):
        crossed = v < level <= w if rising else v > level >= w
        if crossed:
            return t+(u-t)*(level-v)/(w-v)
    return None


def judge(times, volts, rows, vdd):
    state = {}
    output = None
    results = []
    for i, op in enumerate(rows):
        begin, end = i*PERIOD_PS, (i+1)*PERIOD_PS
        setup = begin+RISE-EDGE_HALF_PS
        next_setup = min(times[-1], end+RISE-EDGE_HALF_PS)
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

        for row in range(4):
            selected = row == op.address and op.selected
            for bit in range(2):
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
        for bit in range(2):
            if previous is not None:
                last = end if op.mode != 'read' else setup
                require(rail(f'y{bit}', (previous>>bit)&1, begin,last), f'DOUT[{bit}] hold')
            if output is not None:
                require(rail(f'y{bit}', (output>>bit)&1, end, next_setup),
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
            phase.append(dict(bit=bit, wl_on_ps=wl_on-begin, wl_off_ps=wl_off-begin,
                              sense_on_ps=None if enable is None else enable-begin))
            require(enable is not None and wl_on < enable < wl_off, 'sense outside selected WL')
            precharged = [sample(n,wl_on) for n in (f'bl_sense{bit}', f'blb_sense{bit}')]
            precharge.append(dict(bit=bit, bl_v=precharged[0], blb_v=precharged[1]))
            require(min(precharged) >= .8*vdd and abs(precharged[0]-precharged[1]) <= LIMITS_V['read_delta'],
                    'bitlines not precharged before read')
            for at in (enable, wl_on+SENSE_DELAY_PS):
                if at is None or not wl_on <= at <= wl_off:
                    require(False, 'missing differential observation window')
                    continue
                for tap in ('_sense','0','3'):
                    delta = sign*(sample(f'bl{tap}{bit}',at)-sample(f'blb{tap}{bit}',at))
                    deltas.append(delta)
                    require(delta >= LIMITS_V['read_delta'], f'bit {bit} signed differential at {tap}')
            release = transition(wl, .5, False)
            decision = None if release is None else release - LATCH_LEAD_PS
            if decision is None or decision <= wl_on:
                require(False, 'missing latch observation window')
            else:
                require(sample(sense,decision) >= .8*vdd, 'sense enable low at latch observation')
                require(stored_bit(sample(f'out{bit}',decision), sample(f'outb{bit}',decision),
                                   vdd) == (output>>bit)&1, f'sense output {bit}')
        results.append(dict(cycle=i, mode=op.mode, **asdict(op), expected_dout=output,
                            dout_v=[sample('y1',end), sample('y0',end)],
                            storage_v=[[sample(f'Q{r}1',end),sample(f'Q{r}0',end)] for r in range(4)],
                            phase=phase, precharge=precharge, minimum_delta_v=min(deltas,default=None),
                            selected_min_q_separation_v=min(separations,default=None), errors=errors))
    return results


def replay_samples(results, times, volts, vdd, contract):
    """Save actual edge inputs in CDL order and settled output bits in bus order."""
    for r in results:
        begin = r['cycle']*PERIOD_PS
        levels = {}
        for pin, node in [('CS','cs'),('WE','we'),('A[1]','a1'),('A[0]','a0'),
                          ('DIN[1]','d1'),('DIN[0]','d0')]:
            v = interpolate(times, volts[node], begin+RISE)
            levels[pin] = 0 if v <= .2*vdd else 1 if v >= .8*vdd else None
        r['sampled_inputs'] = [levels[p] for p in contract.terminals if p in levels]
        expected = [int(r['selected']), int(r['writing']),
                    r['address'] >> 1, r['address'] & 1, r['data'] >> 1, r['data'] & 1]
        if r['sampled_inputs'] != expected:
            r['errors'].append('Public input levels at the sampling edge')
        crossing = interpolate(times, volts['clk'], begin + RISE)
        if abs(crossing - .5*vdd) > CLK_MIDPOINT_TOLERANCE*vdd:
            r['errors'].append('Missing public clock sampling edge')
        r['measured_dout'] = [0 if v <= .2*vdd else 1 if v >= .8*vdd else None for v in r['dout_v']]


def coverage(results):
    """A truncated history or a disconnected transition cannot clear a corner."""
    for bit in (0,1):
        for address in range(4):
            writes = {r['data']>>bit & 1 for r in results if r['mode']=='write' and r['address']==address}
            reads = {r['measured_dout'][1-bit] for r in results
                     if r['mode']=='read' and r['address']==address}
            assert writes == {0,1} and reads == {0,1}, f'Incomplete row {address} bit {bit} trace'
    assert {r['writing'] for r in results if r['mode']=='idle'} == {False,True}, 'Missing idle mode'
    pairs = {(a['address'], a['data']) for a,b in zip(results, results[1:])
             if a['mode']=='write' and b['mode']=='read' and a['address']==b['address']}
    assert len(pairs)==8, 'Missing immediate addressed readbacks'


def traces(work, contract, aliases):
    rows = operations()
    summary = {}
    errors = []
    write_json(work/'stimulus.json', dict(contract_sha256=contract.sha256, period_ps=PERIOD_PS,
               clock_rise_ps=RISE, clock_fall_ps=FALL, terminals=contract.terminals,
               normalized_sources=sources(rows, 1.), cycles=[asdict(op) for op in rows],
               sampled_pin_levels=[[1, int(op.selected), int(op.writing), op.address>>1,
                                    op.address&1, op.data>>1, op.data&1, None, None, 1, 0]
                                   for op in rows]))

    def corner_trace(corner):
        vdd, temp = CORNERS_VT[corner]
        t, volts = simulate(work, contract, aliases, corner, rows)
        results = judge(t, volts, rows, vdd)
        replay_samples(results, t, volts, vdd, contract)
        write_json(work/(corner+'-trace.json'), results)
        failures = [r for r in results if r['errors']]
        error = None
        if failures:
            first = failures[0]
            error = f'{corner} cycle {first["cycle"]} {first["mode"]}: '+', '.join(first['errors'])
        else:
            coverage(results)
        counts = dict(cycles=len(results), failed_cycles=len(failures), vdd=vdd,
                      temperature_c=temp, reads=sum(r['mode']=='read' for r in results),
                      minimum_delta_v=min((r['minimum_delta_v'] for r in results
                                           if r['minimum_delta_v'] is not None), default=None),
                      minimum_q_separation_v=min(r['selected_min_q_separation_v'] for r in results
                                                 if r['mode'] == 'read'))
        return counts, error

    # A disabled write is independently observable before initializing any
    # data: neither the addressed WL nor a column driver may turn on.
    disabled = [Access(False, True, 2, 3)]

    def idle_trace(name, ignored):
        t, volts = simulate(work, contract, aliases, 'tt', disabled, ignore_cs=ignored, tag=name)
        result, = judge(t, volts, disabled, CORNERS_VT['tt'][0])
        write_json(work/(name+'-trace.json'), result)
        return result

    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        corners = {corner: pool.submit(corner_trace, corner) for corner in CORNERS_VT}
        disabled_run = pool.submit(idle_trace, 'disabled-cs', False)
        ignored_run = pool.submit(idle_trace, 'ignored-cs', True)
        for corner, future in corners.items():
            summary[corner], error = future.result()
            if error:
                errors.append(error)
        assert set(summary) == {'tt','ss','ff','fs','sf'}, 'Missing PVT or strength-ratio probe'
        write_json(work/'corner-summary.json', summary)
        disabled_result, ignored_result = disabled_run.result(), ignored_run.result()

    controls = {}
    expected = {'unselected WL2 high', 'write driver active during idle'}
    if not disabled_result['errors'] and expected <= set(ignored_result['errors']):
        controls['ignored_cs'] = sorted(expected)
    else:
        errors.append('CS control did not distinguish a disabled edge from an active wordline and driver')
    return summary, controls, errors
