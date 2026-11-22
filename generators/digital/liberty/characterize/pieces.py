# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Plan, characterize and assemble independent cell/corner pieces."""
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
from tempfile import mkdtemp
import threading
import time

from .. import record, run, writer
from ..config import CONSTRAINT_TIMINGS, contracts
from . import history, views
from .config import GRIDS
from .identity import cell_inputs, common_inputs, grid_entry, identity, json_bytes, lock, write

PIECE_SCHEMA = 3


class PieceSimulator(history.HistorySimulator):
    def __init__(self, *args):
        super().__init__(*args)
        self.probe_locks = {}

    def sequential(self, name, method, rising, x, clock, load, setup=512, hold=512, probe=False,
                   *, case=None, accounting=None):
        if not probe:
            return super().sequential(name, method, rising, x, clock, load, setup, hold, case=case)
        # Setup and hold share nominal timings. Serialize identical probes so
        # concurrent searches use one native run and share its retry receipt.
        key = run.sequential_key(name, method, rising, x, clock, load, setup, hold, case)
        with self.lock:
            guard = self.probe_locks.get(key)
            if guard is None:
                guard = self.probe_locks[key] = threading.Lock()
        with guard:
            return super().sequential(name, method, rising, x, clock, load, setup, hold, probe,
                                      case=case, accounting=accounting)


def constraint_pulse(case):
    return (case['edge'] == 'rise') != case['arc']['timing'].startswith('hold_')


def propagation(case):
    return 'arc' in case and case['arc']['timing'] not in CONSTRAINT_TIMINGS


def point_key(case):
    arc = case['arc']
    return (*history.edge_key(case['cell'], arc, case['edge']), arc['timing'], case['x'], case['y'], arc['target'])


def planned_counts(cases, selected):
    counts = dict.fromkeys(('propagation', 'constraints', 'capacitance', 'leakage', 'history'), 0)
    nominal = set()
    for case in cases:
        arc = case.get('arc')
        if arc is None:
            counts[case['quantity']] += 1
        elif propagation(case):
            counts['propagation'] += 1
            key = history.edge_key(case['cell'], arc, case['edge'])
            counts['history'] += len(selected.get(key, ()))
        else:
            # One lower bound and ten bisections of [-512, 512] at 1 ps.
            # The upper bound reuses the 512 ps nominal measurement.
            counts['constraints'] += 11
            nominal.add(run.sequential_key(case['cell'], arc['measurement'], constraint_pulse(case),
                                           case['x'], case['y'], 4, 512, 512, case))
    counts['constraints'] += 2*len(nominal)
    return dict(counts, total=sum(counts.values()))


def table_data(corner, specs, grid, rows):
    return dict(schema=1, corner=corner, cells=specs,
                slews_ps=list(grid.slews_ps), loads_ff=list(grid.loads_ff), values=rows)


def measurements_sha256(content):
    return identity([content['values'], content['propagation']])


class Work:
    def __init__(self, out, grid, names, corners, selected=(), selection_sha256=None):
        self.out, self.grid_name, self.corners = Path(out).resolve(), grid, tuple(corners)
        self.grid = GRIDS[grid]
        self.specs = contracts(tuple(names))
        keys = set(map(tuple, selected))
        groups = history.inventory(self.specs) if keys else {}
        self.selected = {key: starts for key, (_, starts) in groups.items() if key in keys}
        self.selection_sha256 = selection_sha256
        self.common = common_inputs(grid)
        self.cells = cell_inputs(self.specs)
        self.cases = {cell: run.plan({cell: spec}, self.grid.slews_ps, self.grid.loads_ff)
                      for cell, spec in self.specs.items()}
        self.counts = {cell: planned_counts(cases, self.selected) for cell, cases in self.cases.items()}

    def plan(self, seconds_per_run, processes):
        rows = [dict(cell=cell, corner=corner, **counts) for corner in self.corners
                for cell, counts in self.counts.items()]
        totals = {name: sum(row[name] for row in rows) for name in next(iter(self.counts.values()))}
        return dict(grid=grid_entry(self.grid_name), selection_sha256=self.selection_sha256,
                    history_group_edges=len(self.selected),
                    history_additional_starts=sum(map(len, self.selected.values())),
                    cells={cell: {k: v*len(self.corners) for k, v in counts.items()}
                           for cell, counts in self.counts.items()},
                    includes_settling_retries=False,
                    pieces=rows, totals=totals, processes=processes, seconds_per_run=seconds_per_run,
                    hours=totals['total']*seconds_per_run/(processes*3600))

    def inputs(self, cell, corner):
        return dict(cell=cell, corner=corner, simulator='ngspice-44.2',
                    cell_inputs=self.cells[cell], common=self.common,
                    selection_sha256=self.selection_sha256)

    def path(self, cell, corner):
        return self.out/'pieces'/self.grid_name/corner/(cell+'.json')

    def read(self, cell, corner):
        path = self.path(cell, corner)
        name = f'{self.grid_name}/{corner}/{cell}'
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raise ValueError(f'Missing piece {name}') from None
        try:
            result = json.loads(raw)
            if result['schema'] != PIECE_SCHEMA or result['inputs'] != self.inputs(cell, corner):
                raise ValueError('Piece identities differ')
            if result['measurements_sha256'] != measurements_sha256(result['content']):
                raise ValueError('Piece measurement hash differs')
            self.validate(cell, corner, result['content'])
        except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            raise ValueError(f'Stale or incomplete piece {name} (use --redo): {exc}') from exc
        return result

    def validate(self, cell, corner, content):
        values = writer.validated(table_data(corner, {cell: self.specs[cell]}, self.grid, content['values']))
        expected = {point_key(case) for case in self.cases[cell] if propagation(case)}
        seen = set()
        history_retries = 0
        for point in content['propagation']:
            key = tuple(point['point'])
            if key not in expected or key in seen:
                raise ValueError('Unexpected or duplicate propagation point')
            seen.add(key)
            _, pin, when, edge, timing, x, y, target = key
            starts = self.selected.get(key[:4], ())
            if starts:
                samples = point['samples']
                history.validate_samples(samples, starts)
                if point['extremes'] != history.extremes(samples):
                    raise ValueError('Invalid measured propagation extrema')
                history_retries += history.settling_retry_count(samples)
            for quantity, kind in (('delay', 'cell_'+edge), ('transition', edge+'_transition')):
                readings = [point['extremes'][view][quantity] for view in views.VIEWS]
                dc, low, high = (reading['value'] for reading in readings)
                if (not starts and any(reading['start'] is not None for reading in readings)
                        or dc != values[(cell, pin, target, timing, kind, x, y, when)]
                        or not low <= dc <= high
                        or any(not math.isfinite(v) or (quantity == 'transition' and v <= 0)
                               for v in (dc, low, high))
                        or (not starts and not low == dc == high)):
                    raise ValueError('Invalid propagation extrema')
        if seen != expected:
            raise ValueError('Missing propagation points')
        receipt = content['receipt']
        expected_count = self.counts[cell]
        if (receipt['planned'] != expected_count or receipt['issued'] != expected_count['total']+receipt['retry_count']
                or receipt['history_retry_count'] != history_retries
                or len(receipt['retries'])+history_retries != receipt['retry_count']
                or receipt['difference'] != receipt['issued']-expected_count['total']
                or not all(retry['completed'] for retry in receipt['retries'])):
            raise ValueError('Inconsistent native-run accounting')

    def measure(self, cell, corner, binary, jobs, *, redo=False):
        path = self.path(cell, corner)
        name = f'{self.grid_name}/{corner}/{cell}'
        with lock(path.with_suffix('.lock')):
            if path.exists() and not redo:
                self.read(cell, corner)
                print(f'{name}: skipped complete piece', flush=True)
                return False
            print(f'{name}: measuring', flush=True)
            base = self.out/'runs'/self.grid_name/corner/cell
            base.mkdir(parents=True, exist_ok=True)
            logs = Path(mkdtemp(prefix='attempt-', dir=base))
            start = time.monotonic()
            simulator = PieceSimulator(logs, {cell: self.specs[cell]}, corner, binary, self.grid)

            def one(case):
                arc = case.get('arc')
                def measure():
                    try:
                        return simulator.measure(case)
                    except ValueError as exc:
                        group = (f"{arc['source']} to {arc['target']} {arc['timing']} "
                                 f"({arc['when']})" if arc else case['quantity'])
                        raise ValueError(f"{name} {group} {case['edge']} at {case['x']}, "
                                         f"{case['y']}: {exc}") from exc

                if not propagation(case):
                    return measure(), None
                key = point_key(case)
                starts = self.selected.get(key[:4], ())
                if starts:
                    samples = history.observe(simulator, cell, arc, case['edge'], case['x'], case['y'], starts)
                    rows = [dict(zip(writer.FIELDS, (cell, arc['source'], arc['target'], arc['timing'],
                                     kind, case['x'], case['y'], arc['when'])), value=samples[0][quantity])
                            for kind, quantity in (('cell_'+case['edge'], 'delay'),
                                                   (case['edge']+'_transition', 'transition'))]
                else:
                    rows = measure()
                    samples = [dict(start=None, delay=rows[0]['value'], transition=rows[1]['value'])]
                point = dict(point=list(key), extremes=history.extremes(samples))
                if starts:
                    point['samples'] = samples
                return rows, point

            values, points = [], []
            try:
                pool = ThreadPoolExecutor(max_workers=jobs)
                try:
                    for rows, point in pool.map(one, self.cases[cell]):
                        values.extend(rows)
                        if point is not None:
                            points.append(point)
                finally:
                    pool.shutdown(wait=True, cancel_futures=True)
            except (ValueError, OSError, KeyboardInterrupt) as exc:
                write(logs/'failed.json', json_bytes(dict(
                    planned=self.counts[cell]['total'], issued=simulator.executions,
                    seconds=round(time.monotonic()-start, 3), reason=str(exc))))
                raise
            finally:
                retries = sorted(simulator.retries, key=lambda row: row['aborted_run']['label'])
                write(logs/'retries.json', json_bytes(retries))

            history_retries = sum(history.settling_retry_count(point['samples'])
                                  for point in points if 'samples' in point)
            receipt = dict(planned=self.counts[cell], issued=simulator.executions,
                           difference=simulator.executions-self.counts[cell]['total'],
                           retries=retries, retry_count=len(retries)+history_retries,
                           history_retry_count=history_retries,
                           table_entries_with_retries=simulator.table_entries_with_retries,
                           seconds=round(time.monotonic()-start, 3), processes=jobs,
                           logs=logs.relative_to(self.out).as_posix())
            content = dict(values=values, propagation=points, receipt=receipt)
            self.validate(cell, corner, json.loads(json_bytes(content)))
            if common_inputs(self.grid_name) != self.common or cell_inputs({cell: self.specs[cell]})[cell] != self.cells[cell]:
                raise ValueError(f'Inputs changed during piece {name}')
            write(path, json_bytes(dict(schema=PIECE_SCHEMA, inputs=self.inputs(cell, corner),
                                        measurements_sha256=measurements_sha256(content), content=content)))
            print(f"{name}: {receipt['planned']['total']} planned, {receipt['issued']} issued, "
                  f"{receipt['retry_count']} retries, {receipt['seconds']:.3f} s", flush=True)
            return True

    def assemble(self, requested_views):
        # Check every piece before creating or updating any assembly output.
        pieces = {corner: {cell: self.read(cell, corner) for cell in self.specs}
                  for corner in self.corners}
        for view in requested_views:
            output = self.out/'views'/view
            with lock(output/'.assemble.lock'):
                self.write_view(output, pieces, view)

    def write_view(self, output, pieces, view):
        manifest = dict(schema=3, grid=grid_entry(self.grid_name), view=view,
                        simulator='ngspice-44.2', inputs=self.common, cells=self.cells,
                        selection_sha256=self.selection_sha256, pieces={}, files={})
        for corner, cells in pieces.items():
            rows = []
            manifest['pieces'][corner] = {}
            for cell, piece in cells.items():
                content = piece['content']
                overrides = view_values(content, view)
                rows.extend(dict(row, value=overrides.get(tuple(row[field] for field in writer.FIELDS[1:]),
                                                          row['value'])) for row in content['values'])
                receipt = content['receipt']
                # A repeat measurement has a different log path and duration.
                # The assembly identifies its deterministic measurement data.
                manifest['pieces'][corner][cell] = dict(
                    inputs_sha256=identity(piece['inputs']),
                    measurements_sha256=piece['measurements_sha256'],
                    planned=receipt['planned'], issued=receipt['issued'], retry_count=receipt['retry_count'],
                    table_entries_with_retries=receipt['table_entries_with_retries'])
            data = table_data(corner, self.specs, self.grid, rows)
            library = views.emit(data, view).encode()
            write(output/(corner+'.json'), json_bytes(data))
            write(output/(corner+'.lib'), library)
            manifest['files'][corner+'.lib'] = record.digest(library)
        write(output/'record.json', json_bytes(manifest))


def view_values(content, view):
    overrides = {}
    if view == 'default':
        return overrides
    for point in content['propagation']:
        _, source, when, edge, timing, x, y, target = point['point']
        for kind, quantity in (('cell_'+edge, 'delay'), (edge+'_transition', 'transition')):
            overrides[source, target, timing, kind, x, y, when] = point['extremes'][view][quantity]['value']
    return overrides
