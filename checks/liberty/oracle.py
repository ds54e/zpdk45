"""Separate native decks and waveform measurements; no characterization imports.

Only generated cell netlists and model libraries are shared with the producer.
Project measurement conventions: 50% delay, 20--80% transition, 20% delay
increase for constraints, a 512 ps partner margin, and a 4 fF constraint load.
"""
import math
from pathlib import Path
import re
import subprocess

from checks.common import single_thread_env


def checked_netlist(text):
    """Independently bind each MOS line, preserving its four drawn totals."""
    lines = []
    for line in text.splitlines():
        tokens = line.split()
        if tokens and tokens[0][0].lower() == 'm':
            if len(tokens) < 7 or tokens[5] not in ('nfet_core', 'pfet_core'):
                raise ValueError('Unknown independent transistor interface')
            pairs = [token.split('=', 1) for token in tokens[6:]]
            if any(len(pair) != 2 for pair in pairs):
                raise ValueError('Invalid independent transistor parameter')
            keys = [pair[0].lower() for pair in pairs]
            if any(keys.count(key) != 1 for key in ('as', 'ad', 'ps', 'pd')):
                raise ValueError('Missing or duplicate independent diffusion geometry')
            tokens[0] = 'X' + tokens[0][1:]
            tokens[5] += '_x'
            line = ' '.join(tokens)
        lines.append(line)
    return '\n'.join(lines) + '\n'


class Oracle:
    def __init__(self, directory, binary, voltage, temperature, model, corner):
        self.directory, self.binary = Path(directory), Path(binary)
        self.voltage, self.temperature, self.model, self.corner = voltage, temperature, model, corner
        self.count = 0

    def wave(self, initial, events, slew):
        points = [(0., initial)]
        old = initial
        for center, value in events:
            points += [(center-slew/1.2, old), (center+slew/1.2, value)]
            old = value
        points.append((5000., old))
        return self.pwl(points)

    def pwl(self, points):
        if any(b[0] <= a[0] for a,b in zip(points, points[1:])):
            raise ValueError('Unordered independent stimulus')
        return 'PWL('+ ' '.join(f'{t*1e-12:.17g} {v*self.voltage:.17g}' for t,v in points)+')'

    def pulse(self, rising, setup, hold, slew):
        centers = (2000-setup, 2000+hold)
        times = sorted({0., 5000., *(c+sign*slew/1.2 for c in centers for sign in (-1,1))})
        def ramp(t,c):
            start, stop = c-slew/1.2, c+slew/1.2
            if t <= start: return 0.
            if t >= stop: return 1.
            return (t-start)/(stop-start)
        values = [(t, ramp(t,centers[0])-ramp(t,centers[1])) for t in times]
        return self.pwl([(t,v if rising else 1-v) for t,v in values])

    def latch_stimulus(self, rising, setup, hold, slew, gate_slew):
        return {
            'D': self.pulse(rising, setup, hold, slew),
            'G': self.wave(1, [(2000, 0)], gate_slew),
        }

    def latch_capture(self, name, spec, rising, setup, hold, slew, gate_slew, load, label):
        """Measure Q through closing and after D returns to its initial rail."""
        signals = self.latch_stimulus(rising, setup, hold, slew, gate_slew)
        wave = self.capture(name, spec['inputs'], spec['output'], signals, load, 'D', label, step_ps=.1)
        return dict(q_peak=max(row[2] for row in wave if 1.5e-9 <= row[0] <= 4e-9),
                    y_after=interpolate(wave, 2, 4e-9),
                    q_late=interpolate(wave, 2, 4.9e-9))

    def capture(self, name, inputs, output, signals, load, observed, label, *, stop=5e-9, step_ps=.05):
        stop_text = '5n' if stop == 5e-9 else format(stop, '.17g')
        lines = ['Independent Liberty verification', '.include '+name+'.cdl',
                 '.lib '+self.model+' '+self.corner, f'.temp {self.temperature}',
                 '.options tnom=27', f'VP VDD 0 {self.voltage}', 'VG VSS 0 0']
        lines += [f'VS{pin} {pin} 0 {signals[pin]}' for pin in inputs]
        lines += ['Xcheck '+' '.join([*inputs, output, 'VDD', 'VSS', name]),
                  f'CL {output} 0 {load}f', '.control', 'set wr_singlescale', 'set numdgt=17',
                  f'tran {step_ps:g}p {stop_text} 0 {step_ps:g}p',
                  f'wrdata {label}.dat v({observed}) v({output}) i({"VS"+observed if observed in inputs else "VP"}) i(VP)',
                  'quit', '.endc', '.end']
        path = self.directory/(label+'.cir')
        path.write_text('\n'.join(lines)+'\n')
        with (self.directory/(label+'.log')).open('w') as log:
            result = subprocess.run([str(self.binary), '-n', '-b', path.name], cwd=self.directory,
                stdout=log, stderr=subprocess.STDOUT, timeout=900,
                env=single_thread_env())
        self.count += 1
        if result.returncode: raise ValueError('Independent native execution failed: '+label)
        raw = self.directory/(label+'.dat')
        samples = [tuple(float(v) for v in line.split()) for line in raw.read_text().splitlines()]
        validate_samples(samples, stop=stop)
        raw.unlink()
        return samples

    def timing(self, name, spec, arc, edge, slew, load, clock, label, setup=512, hold=512, *, clk_low=False):
        rising = edge == 'rise'
        v = self.voltage
        fixed = lambda bit: format(bit*v, '.17g')
        trigger, direction, after = arc['source'], True, 1300.
        method = arc.get('measurement')
        if type(clk_low) is not bool or (clk_low and method != 'clear'):
            raise ValueError('Clock phase selection requires a clear measurement')
        if method is None:
            # A start-at-1-ns ramp has its 50% point half a ramp later.
            direction = rising == arc['positive']
            signals = {p:fixed(b) for p,b in arc['side'].items()}
            signals[trigger] = self.wave(int(not direction), [(1000+slew/1.2, int(direction))], slew)
            after = 900.
        elif method in ('clock', 'capture') and 'CLK' in spec['inputs']:
            signals = dict(D=self.pulse(rising,setup,hold,slew),
                CLK=self.wave(0, [(500,1),(1000,0),(2000,1)],clock))
            if 'RN' in spec['inputs']: signals['RN']=fixed(1)
            trigger = 'CLK'
        elif method == 'data':
            signals = dict(D=self.wave(int(not rising), [(2000,int(rising))],slew), G=fixed(1))
            trigger, direction = 'D', rising
        elif method == 'gate':
            signals = dict(D=self.wave(int(not rising), [(1500,int(rising))],slew),
                           G=self.wave(1,[(800,0),(2000,1)],clock))
            trigger = 'G'
        elif method == 'capture':
            signals = self.latch_stimulus(rising, setup, hold, slew, clock)
            trigger, direction = 'D', rising
        elif method == 'clear':
            events = [(500, 1), (1000, 0)] if clk_low else [(500, 1)]
            signals = dict(D=fixed(1),CLK=self.wave(0,events,clock),RN=self.wave(1,[(2000,0)],slew))
            trigger, direction = 'RN', False
        elif method == 'recovery':
            signals = dict(D=fixed(1),CLK=self.wave(0,[(2000,1)],clock),RN=self.wave(0,[(2000-setup,1)],slew))
            trigger = 'CLK'
        elif method == 'removal':
            signals = dict(D=fixed(1),CLK=self.wave(0,[(500,1),(1000,0),(2000,1),(2800,0),(3500,1)],clock),
                           RN=self.pulse(False,setup,hold,slew))
            trigger, after = 'CLK', 3200.
        else:
            raise ValueError('Unknown independent timing measurement')
        wave = self.capture(name, spec['inputs'], spec['output'], signals, load, trigger, label)
        before_time = 3100 if method == 'removal' else 1200 if method else 900
        before = interpolate(wave, 2, before_time*1e-12)/v
        end = interpolate(wave, 2, 4e-9)/v
        late = interpolate(wave, 2, 4.9e-9)/v
        if ((before > .2 if rising else before < .8) or (end < .8 if rising else end > .2)
                or abs(late-end) > .02): return None
        try:
            input_cross = crossing(wave, 1, .5*v, direction, after*1e-12)
            output_cross = crossing(wave, 2, .5*v, rising, after*1e-12)
            start = crossing(wave, 2, (.2 if rising else .8)*v, rising, after*1e-12)
            stop = crossing(wave, 2, (.8 if rising else .2)*v, rising, after*1e-12)
        except ValueError:
            return None
        return dict(delay=(output_cross-input_cross)*1e9, transition=(stop-start)*1e9)

    def constraint(self, name, spec, arc, edge, slew, clock, label):
        axis = arc['timing'].split('_')[0]
        pulse = ('fall' if edge == 'rise' else 'rise') if axis == 'hold' else edge
        count = 0
        def trial(setup, hold):
            nonlocal count
            result = self.timing(name,spec,arc,pulse,slew,4,clock,f'{label}-{count}',setup,hold)
            count += 1
            return result['delay'] if result else None
        baseline, settled = trial(256,256), trial(512,512)
        if baseline is None or settled is None or baseline <= 0 or settled <= 0 or abs(baseline-settled) > .001:
            raise ValueError('Independent sequential baseline failed')
        def passes(margin):
            result = trial(margin,512) if axis in ('setup','recovery') else trial(512,margin)
            return result is not None and 0 < result <= 1.2*settled
        lo, hi = -512., 512.
        if passes(lo) or not passes(hi): raise ValueError('Independent constraint is unbracketed')
        while hi-lo > .5:
            mid = (hi+lo)/2
            if passes(mid): hi=mid
            else: lo=mid
        return (lo+hi)/2000

    def scalar(self, case, spec, edge, label):
        source = case['source'] or (spec['inputs'][0] if spec['inputs'] else 'VDD')
        voltage = self.voltage
        state = dict(case.get('state', {p:0 for p in spec['inputs']}))
        cap = case['quantity'] == 'capacitance'
        if cap:
            if spec['arcs']:
                state.update(next(a['side'] for a in spec['arcs'] if a['source']==source))
            if 'RN' in state: state['RN']=1
            if 'G' in state: state['G']=1
            if source in ('CLK','G'): state['D']=int(edge=='fall')
            state[source] = int(edge=='fall')
        signals = {}
        for pin, bit in state.items():
            if cap and pin == source:
                events = [(2000, 1-bit)]
                if pin in ('CLK','G'):
                    # Capture the storage state associated with the measured edge.
                    events = [(500,1),(1000,bit),*events]
                    signals[pin] = self.pwl([(0,0),(450,0),(550,1),(950,1),(1050,bit),
                        (2000-40/1.2,bit),(2000+40/1.2,1-bit),(5000,1-bit)])
                else: signals[pin]=self.wave(bit,events,40)
            elif pin in ('CLK','G'):
                signals[pin]=self.pwl([(0,0),(450,0),(550,1),(950,1),(1050,bit),(5000,bit)])
            else:
                signals[pin]=format(bit*voltage,'.17g')
        wave = self.capture(case['cell'],spec['inputs'],spec['output'],signals,4,source,label)
        if cap:
            first,last = (interpolate(wave,1,t) for t in (1.8e-9,2.4e-9))
            delta = voltage if edge == 'rise' else -voltage
            if abs(last-first-delta) > 1e-6: raise ValueError('Independent pin ramp incomplete')
            if source in ('CLK','G') and max(abs(row[2]-state['D']*voltage) for row in wave if 1.2e-9 <= row[0] <= 1.8e-9) > .2*voltage:
                raise ValueError('Independent clock state not initialized')
            value = -integral(wave,3,1.8e-9,2.4e-9)/delta*1e12
        else:
            value = -integral(wave,4,4e-9,4.9e-9)/.9e-9*voltage*1e9
            output = integral(wave,2,4e-9,4.9e-9)/.9e-9/voltage
            if (output < .8 if case['expected_output'] else output > .2):
                raise ValueError('Independent leakage vector does not match function/state')
        if value <= 0 or not math.isfinite(value): raise ValueError('Independent nonphysical scalar')
        return value



def validate_samples(samples, *, stop=5e-9):
    # ngspice can serialize the requested stop at the preceding IEEE float.
    # Permit precisely that one representation step, not a shortened run.
    stop_floor = math.nextafter(stop, -math.inf)
    if (len(samples) < 2 or any(len(row) != 5 or not all(math.isfinite(v) for v in row) for row in samples)
            or any(b[0] <= a[0] for a,b in zip(samples,samples[1:]))
            or samples[0][0] > .05e-12 or samples[-1][0] < stop_floor):
        raise ValueError('Truncated or invalid independent waveform')


def interpolate(samples, column, time):
    for a,b in zip(samples,samples[1:]):
        if a[0] <= time <= b[0]:
            return a[column]+(b[column]-a[column])*(time-a[0])/(b[0]-a[0])
    raise ValueError('Independent waveform does not cover requested time')


def integral(samples, column, start, stop):
    points = [(start,interpolate(samples,column,start))]
    points.extend((row[0],row[column]) for row in samples if start < row[0] < stop)
    points.append((stop,interpolate(samples,column,stop)))
    return math.fsum((b[0]-a[0])*(b[1]+a[1])/2 for a,b in zip(points,points[1:]))


def crossing(samples, column, level, rising, after):
    for a,b in zip(samples,samples[1:]):
        if b[0] < after: continue
        if (a[column] < level <= b[column] if rising else a[column] > level >= b[column]):
            value = a[0]+(level-a[column])*(b[0]-a[0])/(b[column]-a[column])
            if value >= after: return value
    raise ValueError('Independent waveform crossing missing')
