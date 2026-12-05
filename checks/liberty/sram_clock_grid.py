"""Collect provisional timing pieces and replay selected points independently."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from itertools import product

from checks.common import ROOT, capped_omp_thread_limit, job_budget, write_json
from checks.liberty.check import compare_value
from checks.liberty.history import reachable_starts
from checks.liberty.interpolation import bilinear, bracket
from checks.liberty.oracle import Oracle, checked_netlist
from checks.liberty.sram_clock_load import EDGES, clock_model, design_load_ff, read_clock_pins
from generators.digital.liberty import bench, writer
from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.config import CORNERS, Grid, contracts, power_plan
from generators.digital.liberty.prestate.topology import pre_states
from generators.digital.liberty.run import Simulator
from generators.digital.stdcells.generate import SRAM_CLOCK_PROTOTYPE, build, cdl, topology
from generators.klayout.manifest import executable

REPLAY_QUANTITIES = ('delay', 'transition')


def candidate_grid(design_ff):
    base = GRIDS['final']
    if not 16 < design_ff < 32:
        raise ValueError('Pilot points must bracket the design load')
    loads = tuple(sorted({*base.loads_ff, 24, design_ff, 32}))
    return Grid(base.slews_ps, loads)


def replay_points(grid):
    loads = grid.loads_ff[-3:]
    if len(set(loads)) != 3:
        raise ValueError('Clock replay requires three distinct load columns')
    # When the design load equals a pilot point, include the preceding column.
    points = [(slew, load, False)
              for slew in (grid.slews_ps[0], grid.slews_ps[-1]) for load in loads]
    return [*points, (30, 30 if 28 in grid.loads_ff else 28, True)]


def replay_identity(row):
    return (row['slew_ps'], row['load_ff'], row['interpolated'], row['edge'],
            row['measurement'], row['deck'])


def replay_table_key(row, slew, load):
    edge = row['edge']
    table = f'cell_{edge}' if row['measurement'] == 'delay' else f'{edge}_transition'
    return (SRAM_CLOCK_PROTOTYPE, 'A', 'Y', 'combinational', table, slew, load, '')


def compare_replay(values, row, grid):
    slew, load = row['slew_ps'], row['load_ff']
    key = replay_table_key(row, slew, load)
    expected = bilinear(values, key, slew, load, grid) if row['interpolated'] else values[key]
    return dict(expected_ns=expected, **compare_value(row['measurement'], expected, row['observed_ns']))


def validate_replay(piece):
    """Require one passing comparison per replay quantity and bench point."""
    grid = Grid(tuple(piece['slews_ps']), tuple(piece['loads_ff']))
    expected = {(slew, load, interior, edge, kind, f'replay-{index}-{edge}.cir')
                for index, (slew, load, interior) in enumerate(replay_points(grid))
                for edge, kind in product(EDGES, REPLAY_QUANTITIES)}
    rows = piece.get('replay', ())
    if (piece['start'] != 'DC for both edges' or len(rows) != len(expected)
            or {replay_identity(row) for row in rows} != expected
            or any(row.get('passed') is not True for row in rows)):
        raise ValueError(f"{piece['corner']}: clock prototype lacks complete successful independent replay")
    values = {tuple(row[key] for key in writer.FIELDS): row['value'] for row in piece['values']}
    for row in rows:
        comparison = compare_replay(values, row, grid)
        if not comparison['passed'] or any(row[key] != value for key, value in comparison.items()):
            raise ValueError(f"{piece['corner']}: replay differs from the measured table for {replay_identity(row)}")
    return values


def replay_controls(values, replay, grid):
    endpoint = next(row for row in replay if (row['slew_ps'], row['load_ff'], row['edge'], row['measurement'])
                    == (grid.slews_ps[0], grid.loads_ff[-1], 'rise', 'delay'))
    interior = next(row for row in replay if row['interpolated']
                    and (row['edge'], row['measurement']) == ('fall', 'transition'))
    controls = {}
    for label, row in (('endpoint', endpoint), ('interior', interior)):
        slew, load = row['slew_ps'], row['load_ff']
        if row['interpolated']:
            slew = bracket(grid.slews_ps, slew)[0]
            load = min(bracket(grid.loads_ff, load), key=lambda point: abs(point - load))
        key = replay_table_key(row, slew, load)
        mutated = dict(values)
        mutated[key] *= 2
        failures = [replay_identity(sample) for sample in replay
                    if not compare_replay(mutated, sample, grid)['passed']]
        if failures != [replay_identity(row)]:
            raise ValueError(f'Clock replay {label} control expected only {replay_identity(row)}, got {failures}')
        controls[label] = dict(table_entry=list(key), rejected=list(failures[0]))
    return controls


def collect(work, wire_ff):
    macro = ROOT/'build/pdk/libs.ref/zpdk45_sram/liberty'
    design = design_load_ff(read_clock_pins(macro), wire_ff)
    grid = candidate_grid(design)
    points = replay_points(grid)
    name = SRAM_CLOCK_PROTOTYPE
    spec = contracts(('BUF_X4',))['BUF_X4']
    if topology(name) != topology('BUF_X4'):
        raise ValueError('Clock prototype and reference buffer topologies differ')
    netlist = cdl(build(name))
    specs = {name: spec}
    arc, = spec['arcs']
    pins, histories, floating = reachable_starts(netlist)
    if pins != ('A',) or histories or floating or any(
            pre_states(name, arc, edge == 'rise') for edge in EDGES):
        raise ValueError('Clock prototype has additional reachable starts')
    binary = executable('ngspice')
    work.mkdir(parents=True, exist_ok=True)
    (work/'summary.json').unlink(missing_ok=True)
    summaries = {}
    for corner, (voltage, temperature, _) in CORNERS.items():
        directory = work/corner

        def produce(point):
            edge, (i, slew), (j, load) = point
            text = bench.logic_deck(name, arc, edge == 'rise', slew, load, specs, corner, grid=grid)
            label = f'timing-{edge}-{i}-{j}'
            result = simulator.timing(text, edge == 'rise', label=label)
            return [dict(cell=name, source='A', target='Y', timing='combinational',
                         kind=kind, x=slew, y=load, when='', value=result[quantity]*1e9)
                    for kind, quantity in ((f'cell_{edge}', 'delay'), (f'{edge}_transition', 'transition'))]

        # Simulator reads the environment at each launch, including in the timing threads.
        with capped_omp_thread_limit():
            simulator = Simulator(directory, specs, corner, binary, grid)
            with ThreadPoolExecutor(max_workers=job_budget()) as pool:
                measurements = [row for pair in pool.map(produce, product(
                    EDGES, enumerate(grid.slews_ps), enumerate(grid.loads_ff))) for row in pair]
            for case in power_plan(specs):
                for edge in case['edges']:
                    measurements.extend(simulator.measure(dict(case, edge=edge)))
        values = {tuple(row[key] for key in writer.FIELDS): row['value'] for row in measurements}
        if (len(values) != len(measurements)
                or values.keys() != writer.expected_keys(specs, grid.slews_ps, grid.loads_ff)):
            raise ValueError(f'{corner}/{name}: timing grid is incomplete')

        independent_path = directory/'independent'
        independent_path.mkdir(exist_ok=True)
        model = clock_model(corner)
        (independent_path/model).write_bytes((directory/model).read_bytes())
        (independent_path/(name+'.cdl')).write_text(checked_netlist(netlist))
        oracle = Oracle(independent_path, binary, voltage, temperature, model, corner)
        replay = []
        for index, (slew, load, interior) in enumerate(points):
            for edge in EDGES:
                label = f'replay-{index}-{edge}'
                result = oracle.timing(name, spec, arc, edge, slew, load, None, label)
                if result is None:
                    raise ValueError(f'{corner}/{name} {edge}: replay at {slew} ps/{load} fF failed')
                for kind in REPLAY_QUANTITIES:
                    row = dict(edge=edge, slew_ps=slew, load_ff=load, measurement=kind,
                               interpolated=interior, deck=label+'.cir', observed_ns=result[kind])
                    replay.append(dict(row, **compare_replay(values, row, grid)))
        failures = [row for row in replay if not row['passed']]
        controls = replay_controls(values, replay, grid) if not failures else {}
        decks = {p.relative_to(directory).as_posix(): sha256(p.read_bytes()).hexdigest()
                 for p in sorted(directory.rglob('*.cir'))}
        model_digests = {p.name: sha256(p.read_bytes()).hexdigest()
                         for p in sorted(directory.glob('*.lib'))}
        worst = defaultdict(float)
        for row in measurements:
            if row['kind'].endswith('_transition'):
                worst[row['kind']] = max(worst[row['kind']], row['value']*1000)
        receipt = directory/'measurements.json'
        write_json(receipt, dict(master=name, corner=corner,
                   voltage_v=voltage, temperature_c=temperature, slews_ps=grid.slews_ps,
                   loads_ff=grid.loads_ff, spec=spec, start='DC for both edges',
                   values=measurements, replay=replay, replay_controls=controls, deck_sha256=decks,
                   models_sha256=model_digests, netlist_sha256=sha256(netlist.encode()).hexdigest()))
        summaries[corner] = dict(worst_transition_ps=dict(worst),
                                 timing_quantities=len(measurements),
                                 replay_samples=len(replay),
                                 replay_failures=failures,
                                 measurements_sha256=sha256(receipt.read_bytes()).hexdigest())
        print(f'{corner}: provisional clock grid and replay measured', flush=True)
    write_json(work/'summary.json', dict(master=name, wire_ff=wire_ff, design_load_ff=design,
                                        corners=summaries))
    if any(row['replay_failures'] for row in summaries.values()):
        raise ValueError('Independent clock-driver replay exceeded the Liberty comparison bound')
