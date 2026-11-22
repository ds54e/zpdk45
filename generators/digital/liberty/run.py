"""Regenerate pre-layout Liberty by bounded parallel ngspice subprocesses."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import subprocess
import threading
import time

from checks.common import job_budget
from generators.digital.stdcells.generate import build, cdl
from . import bench, writer
from .config import (ROOT, contracts, corner_cdl, corner_conditions, CORNERS,
                     GRIDS, SHIPPED_GRID, PILOT_CELLS, power_plan,
                     ALL_NAMES, CONSTRAINT_TIMINGS, logic_value, scan_stimulus, stored_value)


def peak_memory(stop, result):
    """Sample the RSS sum of this process and its descendants (Linux, KiB)."""
    while not stop.is_set():
        pending, total = [os.getpid()], 0
        seen = set()
        while pending:
            pid = pending.pop()
            if pid in seen: continue
            seen.add(pid)
            try:
                base = Path('/proc')/str(pid)
                status = (base/'status').read_text()
                match = re.search(r'^VmRSS:\s+(\d+)', status, re.M)
                total += int(match[1]) if match else 0
                for task in (base/'task').iterdir():
                    pending.extend(map(int, (task/'children').read_text().split()))
            except (OSError, ValueError):
                pass  # A completed child may disappear between reads.
        result['peak_rss_kib'] = max(result['peak_rss_kib'], total)
        stop.wait(.05)


class NgspiceTimestepError(ValueError):
    """The transient solver reached its minimum time step."""

    def __init__(self, label):
        super().__init__('ngspice timestep too small: '+label)
        self.label = label


def sequential_key(name, method, rising, x, clock, load, setup, hold, case):
    arc = case['arc'] if case else {}
    group = (arc['target'], arc['when']) if arc.get('when') else ('', '')
    return name, method, rising, x, clock, load, setup, hold, group


class Simulator:
    def __init__(self, directory, specs, corner, binary, grid=SHIPPED_GRID):
        self.directory, self.specs, self.corner, self.binary = directory, specs, corner, binary
        self.grid = grid
        directory.mkdir(parents=True, exist_ok=True)
        self.counter = 0
        self.executions = 0
        self.sequential_cache = {}
        self.retries = []
        self.table_entries_with_retries = 0
        self.lock = threading.Lock()
        self.voltage = corner_conditions(corner)[0]
        for name in specs:
            (directory/(name+'.cdl')).write_text(corner_cdl(cdl(build(name)), corner))
        for name in ('zpdk45_mc.lib', 'zpdk45_corner.lib'):
            # Model files are command inputs, never modified or fitted here.
            (directory/name).write_bytes((ROOT/'models/lib'/name).read_bytes())

    def execute(self, text, label=None):
        with self.lock:
            label = label or f'run-{self.counter:06}'
            self.counter += 1
            self.executions += 1
        path = self.directory/(label+'.cir')
        path.write_text(text)
        result = subprocess.run([str(self.binary), '-n', '-b', path.name], cwd=self.directory,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=900,
            env={**os.environ, 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'})
        (self.directory/(label+'.log')).write_text(result.stdout)
        if result.returncode:
            if re.search(r'^doAnalyses: TRAN:\s+Timestep too small;', result.stdout, re.M):
                raise NgspiceTimestepError(label)
            raise ValueError('ngspice failed: '+label)
        return result.stdout

    def timing(self, text, rising, sequential=False, probe=False, *, label=None):
        if sequential:
            text = text.replace('.end\n', '.meas tran q_late find v(Q) at=4.9n\n.end\n')
        log = self.execute(text, label)
        try:
            values = bench.measurements(log)
        except ValueError:
            if probe and 'failed' in log.lower(): return None
            raise
        normalized = dict(values, y_before=values['y_before']/self.voltage,
                          y_after=values['y_after']/self.voltage)
        good = bench.functional(normalized, not rising)
        if sequential:
            late = re.findall(r'(?m)^\s*q_late\s*=\s*(\S+)', log)
            good = good and len(late) == 1 and abs(values['y_after']-float(late[0])) <= .02*self.voltage
        if not good:
            if probe: return None
            raise ValueError('Nonfunctional or unsettled timing observation')
        return values

    def sequential(self, name, method, rising, x, clock, load, setup=512, hold=512, probe=False,
                   *, case=None, accounting=None):
        key = (*sequential_key(name, method, rising, x, clock, load, setup, hold, case), probe)
        with self.lock:
            cached = self.sequential_cache.get(key)
        if cached is not None:
            value, retry_label = cached
            if accounting is not None and retry_label is not None:
                accounting['retry_labels'].append(retry_label)
            return value

        # The pilot's constraint search resolves a 1 ps bracket. Use at
        # least eight steps across its faster edge, with a 1 ps ceiling.
        pilot_probe = probe and self.grid == GRIDS['pilot']
        step = min(1, min(x, clock)/8) if pilot_probe else .1

        def observe(step_ps, label=None):
            if accounting is not None:
                accounting['simulator_calls'] += 1
            output_rising = rising
            spec = self.specs[name]
            if 'scan' in spec:
                pulse, fixed = scan_stimulus(spec, case['arc'])
                inverted = pulse == spec['scan'][2] and fixed[spec['scan'][0]] == 1
                output_rising = rising != inverted
                text = bench.dff_deck(rising, setup, hold, load, temperature_c=27,
                    slew_ps=x, clock_slew_ps=clock, corner=self.corner, grid=self.grid, step_ps=step_ps,
                    cell=name, pins=spec['inputs'], pulse_pin=pulse, fixed=fixed, output_rising=output_rising)
            elif name in ('DFF_X1', 'DFF_X2', 'DFF_X4'):
                text = bench.dff_deck(rising, setup, hold, load, temperature_c=27,
                    slew_ps=x, clock_slew_ps=clock, corner=self.corner, grid=self.grid, step_ps=step_ps,
                    cell=name)
            else:
                text = bench.sequential_deck(name, method, rising, x, load,
                    clock_slew_ps=clock, setup_ps=setup, hold_ps=hold, corner=self.corner,
                    grid=self.grid, step_ps=step_ps)
            return self.timing(text, output_rising, sequential=True, probe=probe, label=label)

        retry_label = None
        try:
            value = observe(step)
        except NgspiceTimestepError as exc:
            if not pilot_probe:
                raise
            # Preserve the failed log and let a completed transient decide
            # whether this probe meets the original constraint criteria.
            retry_label = exc.label + '-retry'
            arc = case['arc'] if case else {}
            retry = dict(corner=self.corner, cell=name, arc=arc or None,
                         table_edge=case['edge'] if case else None,
                         pulse_edge='rise' if rising else 'fall', slew_ps=x, clock_slew_ps=clock,
                         load_ff=load, setup_ps=setup, hold_ps=hold,
                         aborted_run=dict(label=exc.label, step_ps=step),
                         retry_run=dict(label=retry_label, step_ps=step/2),
                         completed=False, completed_delay_ps=None)
            try:
                value = observe(step/2, retry_label)
                retry['completed'] = True
                if value is not None:
                    retry['completed_delay_ps'] = value['delay']*1e12
            finally:
                with self.lock:
                    self.retries.append(retry)
            if accounting is not None:
                accounting['retry_labels'].append(retry_label)
        with self.lock:
            self.sequential_cache.setdefault(key, (value, retry_label))
        return value

    def measure(self, case):
        name, edge, x, y = case['cell'], case['edge'], case['x'], case['y']
        arc = case.get('arc')
        def row(kind, value):
            source = arc['source'] if arc else case['source']
            target = arc['target'] if arc else case['target']
            timing = arc['timing'] if arc else case['timing']
            when = arc['when'] if arc else case['when']
            return dict(zip(writer.FIELDS, (name, source, target, timing, kind, x, y, when)), value=value)
        if arc:
            rising = edge == 'rise'
            if arc['timing'] in CONSTRAINT_TIMINGS:
                axis = arc['timing'].split('_')[0]
                pulse = not rising if axis == 'hold' else rising
                accounting = dict(simulator_calls=0, retry_labels=[])
                def sample(rising, setup, hold, load):
                    value = self.sequential(name, arc['measurement'], rising, x, y, load, setup, hold,
                                            probe=True, case=case, accounting=accounting)
                    return value['delay']*1e12 if value else None
                result = bench.independent_constraint(sample, pulse,
                    'setup' if axis in ('setup', 'recovery') else 'hold')
                result.update(accounting)
                with self.lock:
                    receipt = f'constraint-{self.counter:06}.json'
                    self.counter += 1
                    self.table_entries_with_retries += bool(accounting['retry_labels'])
                (self.directory/receipt).write_text(json.dumps(dict(case=case, search=result), indent=2)+'\n')
                return [row(edge+'_constraint', result['estimate_ps']/1000)]
            if 'measurement' in arc:
                measured = self.sequential(name, arc['measurement'], rising, x, x, y, case=case)
            else:
                text = bench.logic_deck(name, arc, rising == arc['positive'], x, y, self.specs,
                                       self.corner, grid=self.grid)
                measured = self.timing(text, rising)
            return [row('cell_'+edge, measured['delay']*1e9), row(edge+'_transition', measured['transition']*1e9)]
        with self.lock:
            label = f'power-{self.counter:06}'
            self.counter += 1
        if bench.CLK_CAP_PINS.get(name) == case['source']:
            case = dict(case, storage_state=int(edge == 'fall'))
            case.pop('edge')
            text = bench.clk_cap_deck(case, edge, self.specs, label, self.corner)
        else:
            text = bench.power_deck(case, edge, self.specs, label, self.corner)
        self.execute(text, label)
        path = self.directory/(label+'.wave')
        wave = bench.read_wave(path.read_text())
        if case['quantity'] == 'capacitance':
            value = (bench.initialized_clk_capacitance(text, wave, case, edge, self.specs, self.corner)
                     if 'storage_state' in case else bench.charge_capacitance(wave, edge == 'rise', voltage_v=self.voltage))
            kind = edge+'_capacitance'
        else:
            value = bench.positive_leakage(wave, self.voltage)
            spec = self.specs[name]
            expected = (logic_value(name, case['state']) if spec['output'] == 'Y' else
                        stored_value(spec, case['state']))
            output = bench.integrate_wave(wave, 4, 4e-9, 4.9e-9)/.9e-9/self.voltage
            if (output < .8 if expected else output > .2):
                raise ValueError('Leakage state does not match generated function/storage initialization')
            kind = 'leakage_power'
        path.unlink()  # Deck and native log retain reproducible measurement inputs.
        return [row(kind, value)]


def plan(specs, slews, loads):
    result = []
    for name, spec in specs.items():
        for arc in writer.arcs(spec):
            for x in slews:
                for y in (slews if arc['timing'] in CONSTRAINT_TIMINGS else loads):
                    for edge in arc['edges']:
                        result.append(dict(cell=name, arc=arc, x=x, y=y, edge=edge))
    for case in power_plan(specs):
        result.extend(dict(case, edge=edge) for edge in case['edges'])
    return result


def generate(out, names=ALL_NAMES, grid='shipped', *, corners=tuple(CORNERS)):
    selected_grid = GRIDS[grid]
    slews, loads = selected_grid.slews_ps, selected_grid.loads_ff
    if not corners or len(set(corners)) != len(corners) or not set(corners) <= CORNERS.keys():
        raise ValueError('Invalid corner selection')
    jobs = job_budget()
    binary = Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()/'bin/ngspice'
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    specs = contracts(tuple(names))
    report = dict(wall_seconds=0, peak_rss_kib=0, jobs=jobs, status='fail', cells=len(specs),
                  grid=dict(name=grid, slews_ps=slews, loads_ff=loads), simulations=0, errors=[],
                  timings=[], retries=[], retry_count=0, table_entries_with_retries=0,
                  memory_method='50 ms sampled sum of parent and descendant RSS',
                  model_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in (ROOT/'models/lib/zpdk45_mc.lib', ROOT/'models/lib/zpdk45_corner.lib')})
    start = time.monotonic(); stop = threading.Event()
    monitor = threading.Thread(target=peak_memory, args=(stop, report), daemon=True); monitor.start()
    try:
        try:
            version = subprocess.check_output([str(binary), '--version'], timeout=900).decode()
            if 'ngspice-44.2' not in version:
                raise ValueError('Expected pinned ngspice 44.2')
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            report.update(status='could not run', reason=str(exc))
            return report
        for corner in corners:
            for suffix in ('.lib', '.json'):
                (out/(corner+suffix)).unlink(missing_ok=True)
        pool = ThreadPoolExecutor(max_workers=jobs)
        simulators = {}
        try:
            for corner in corners:
                simulator = Simulator(out/'runs'/corner, specs, corner, binary, selected_grid)
                simulators[corner] = simulator
                def measure(case):
                    try: return simulator.measure(case), None
                    except ValueError as exc:
                        return [], dict(case=case, error=str(exc))
                values = []
                for name, spec in specs.items():
                    cases = plan({name: spec}, slews, loads)
                    load_start = os.getloadavg()
                    cell_start = time.monotonic()
                    runs_before = simulator.executions
                    for rows, error in pool.map(measure, cases):
                        values.extend(rows)
                        if error: report['errors'].append(dict(corner=corner, **error))
                    timing = dict(cell=name, corner=corner, simulations=simulator.executions-runs_before,
                                  wall_seconds=round(time.monotonic()-cell_start, 3),
                                  load_average_start=load_start, load_average_end=os.getloadavg())
                    report['timings'].append(timing)
                    print(json.dumps(timing), flush=True)
                report['simulations'] += simulator.executions
                data = dict(schema=1, corner=corner, cells=specs, slews_ps=list(slews), loads_ff=list(loads), values=values)
                (out/(corner+'.json')).write_text(json.dumps(data, indent=2)+'\n')
                if not any(e['corner'] == corner for e in report['errors']):
                    text = writer.emit(data)
                    writer.round_trip(data, text)
                    (out/(corner+'.lib')).write_text(text)
                print(f'{corner}: {len(values)} values, {simulator.executions} simulations, '
                      f'{sum(e["corner"] == corner for e in report["errors"])} failures', flush=True)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            for simulator in simulators.values():
                retries = sorted(simulator.retries, key=lambda row: row['aborted_run']['label'])
                (simulator.directory/'retries.json').write_text(json.dumps(retries, indent=2)+'\n')
                report['retries'].extend(retries)
                report['retry_count'] += len(retries)
                report['table_entries_with_retries'] += simulator.table_entries_with_retries
        report['status'] = 'fail' if report['errors'] else 'pass'
    except (OSError, subprocess.SubprocessError) as exc:
        report.update(status='could not run', reason=str(exc))
    finally:
        stop.set(); monitor.join()
        report['wall_seconds'] = round(time.monotonic()-start, 3)
        (out/'run.json').write_text(json.dumps(report, indent=2)+'\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT/'liberty')
    parser.add_argument('--grid', choices=tuple(GRIDS), default='shipped',
                        help='Shipped release or four-cell pilot in build output')
    parser.add_argument('--benchmark', dest='grid', action='store_const', const='pilot',
                        help='Alias for --grid pilot')
    args = parser.parse_args()
    if args.grid == 'pilot' and ((ROOT/'build') not in args.out.resolve().parents
                               or args.out.resolve().is_relative_to(ROOT/'build/pdk')):
        parser.error('Use a separate --out under build/ for the pilot')
    job_budget()  # Validate the shared budget before any phase.
    if args.grid == 'pilot':
        report = generate(args.out, PILOT_CELLS, args.grid)
    else:
        from . import record
        from checks.liberty.check import validate
        from checks.liberty.interpolation import measure
        work = ROOT/'build/liberty-regeneration'
        inputs = record.input_identities()
        report = generate(work)
        if report['status'] == 'pass':
            try:
                result = validate(work/'independent', directory=work, full=True)
                interpolation = measure(work, work/'interpolation')
            except (OSError, subprocess.SubprocessError) as exc:
                print('Liberty regeneration could not run: '+str(exc), flush=True)
                return 2
            ordering_result = json.loads((work/'independent/ordering.json').read_text())
            record.publish(work, args.out, result['independent'], interpolation, ordering_result, inputs)
    if report['status'] == 'could not run':
        print('Liberty regeneration could not run: '+' '.join(report['reason'].split()), flush=True)
        return 2
    print(json.dumps({k: v for k, v in report.items() if k not in ('errors', 'model_sha256', 'timings')}))
    return {'pass': 0, 'fail': 1, 'could not run': 2}[report['status']]


if __name__ == '__main__':
    raise SystemExit(main())
