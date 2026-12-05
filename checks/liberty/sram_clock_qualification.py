"""Qualify the project-confirmed clock envelope using completed native pieces."""
from hashlib import sha256
import json
import math

from checks.common import ROOT, write_json
from checks.liberty.interpolation import bracket
from checks.liberty.oracle import Oracle, checked_netlist
from checks.liberty.sram_clock_electrical import (
    OVERLOAD_CORNER, OVERLOAD_WIRE_FF, SOURCE_SLEW_PS, clock_failures, clock_margins, driven_deck,
)
from checks.liberty.sram_clock_grid import candidate_grid, replay_controls, validate_replay
from checks.liberty.sram_clock_load import EDGES, MASTER, MODEL_FILES, clock_model, design_load_ff, read_clock_pins
from checks.liberty.sram_clock_sta import observe
from checks.liberty.sram_clock_views import render_view, truncate_load_column, validate_rating
from generators.digital.flow.choices import CLOCK_ROOT
from generators.digital.liberty import writer
from generators.digital.liberty.config import CORNERS, contracts, corner_cdl
from generators.digital.liberty.parse import parse
from generators.digital.library import LIBERTY_PATH, read
from generators.digital.stdcells.generate import SRAM_CLOCK_PROTOTYPE, build, cdl


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def validate_electrical(directory, row, corner, wire_ff, label, pin, model_digest, *, overload=False):
    voltage, temperature, _ = CORNERS[corner]
    model = clock_model(corner)
    oracle = Oracle(directory, 'ngspice', voltage, temperature, model, corner)
    expected_deck = sha256(driven_deck(oracle, wire_ff, label).encode()).hexdigest()
    if (row['corner'], row['voltage_v'], row['temperature_c']) != (corner, voltage, temperature):
        raise ValueError(f'{corner} mem/CLK: electrical observation PVT differs')
    if row.get('deck_sha256') != expected_deck or digest(directory/(label+'.cir')) != expected_deck:
        raise ValueError(f'{corner} mem/CLK: electrical deck digest differs')
    if row.get('model_sha256') != model_digest or digest(directory/model) != model_digest:
        raise ValueError(f'{corner} mem/CLK: electrical model digest differs')
    failures = clock_failures(row, pin)
    if overload:
        if (failures.keys() != {'rise'} or row['edges']['rise']['transition_ps'] <= pin.slew_limits_ps[1]
                or row['violations'] != list(failures.values())):
            raise ValueError(f'{corner} mem/CLK: electrical overload result differs')
    elif failures or any(value < 0 for value in row['margin_ps'].values()):
        raise ValueError(f'{corner} mem/CLK: driven electrical waveform violates SRAM limits'
                         + ('\n' + '\n'.join(failures.values()) if failures else ''))
    if row['margin_ps'] != clock_margins(row, pin):
        raise ValueError(f'{corner} mem/CLK: electrical margins differ from measured waveform')


def read_evidence(work, kit, pins, wire_ff, design, grid):
    """Bind every corner before the caller can render any candidate view."""
    name = SRAM_CLOCK_PROTOTYPE
    physical_path = work/'physical/result.json'
    electrical_path = work/'electrical/result.json'
    summary_path = work/'grid/summary.json'
    evidence = {path.relative_to(work).as_posix(): path.read_bytes()
                for path in (physical_path, electrical_path, summary_path)}
    physical, electrical, measured = map(json.loads, evidence.values())
    electrical_rows = {row['corner']: row for row in electrical['observations']}
    if (any(row['master'] != name for row in (physical, electrical, measured))
            or electrical['wire_ff'] != wire_ff or electrical['source_slew_ps'] != SOURCE_SLEW_PS
            or measured['wire_ff'] != wire_ff or measured['design_load_ff'] != design
            or measured['corners'].keys() != CORNERS.keys() or electrical_rows.keys() != CORNERS.keys()
            or len(electrical['observations']) != len(CORNERS)):
        raise ValueError('Physical, grid and driven macro fixtures must match the clock envelope')

    netlist = cdl(build(name))
    netlist_digest = sha256(netlist.encode()).hexdigest()
    physical_cdl = work/'physical/pdk/libs.ref/zpdk45_std/cdl'/(name+'.cdl')
    if physical.get('netlist_sha256') != netlist_digest or digest(physical_cdl) != netlist_digest:
        raise ValueError(f'{name}: physical driver netlist digest differs')
    electrical_dir = electrical_path.parent
    independent_netlist = sha256(checked_netlist(netlist).encode()).hexdigest()
    if (electrical.get('netlist_sha256') != netlist_digest
            or digest(electrical_dir/'driver.cdl') != independent_netlist):
        raise ValueError(f'{name}: electrical driver netlist digest differs')

    macro = kit/'libs.ref/zpdk45_sram'
    released = json.loads((macro/'liberty/record.json').read_bytes())['inputs']
    circuit_digest = digest(electrical_dir/'sram.cdl')
    if (electrical.get('circuit_sha256') != circuit_digest
            or any(binding['circuit'] != circuit_digest for binding in released.values())):
        raise ValueError('Electrical SRAM circuit digest differs from the released CLK circuit')
    layout_digest = digest(macro/'gds'/(MASTER+'.gds'))
    if (digest(electrical_dir/'core.gds') != layout_digest
            or any(binding['layout'] != layout_digest for binding in released.values())):
        raise ValueError('Electrical SRAM layout digest differs from the released CLK layout')

    models = {model: digest(kit/'libs.tech/ngspice'/model) for model in MODEL_FILES}
    corner = OVERLOAD_CORNER
    validate_electrical(electrical_dir, electrical['overload'], corner, OVERLOAD_WIRE_FF,
                        f'{corner}-overloaded-sram', pins[corner], models[clock_model(corner)], overload=True)
    receipts = {}
    spec = contracts(('BUF_X4',))['BUF_X4']
    for corner, (voltage, temperature, _) in CORNERS.items():
        model = clock_model(corner)
        if models[model] != released[corner]['model']:
            raise ValueError(f'{corner}: installed model digest differs from the released CLK model')
        validate_electrical(electrical_dir, electrical_rows[corner], corner, wire_ff,
                            f'{corner}-driven-sram', pins[corner], models[model])

        directory = work/'grid'/corner
        raw = (directory/'measurements.json').read_bytes()
        summary = measured['corners'][corner]
        if sha256(raw).hexdigest() != summary.get('measurements_sha256'):
            raise ValueError(f'{corner}/{name}: grid measurements digest differs')
        receipt = json.loads(raw)
        if (receipt['master'] != name or receipt['corner'] != corner or receipt['spec'] != spec
                or (receipt['voltage_v'], receipt['temperature_c']) != (voltage, temperature)
                or tuple(receipt['slews_ps']) != grid.slews_ps or tuple(receipt['loads_ff']) != grid.loads_ff):
            raise ValueError(f'{corner}/{name}: measurements differ from the clock envelope')
        values = validate_replay(receipt)
        if summary.get('replay_samples') != len(receipt['replay']) or summary.get('replay_failures') != []:
            raise ValueError(f'{corner}/{name}: replay summary differs from the measurements')
        if (receipt.get('netlist_sha256') != netlist_digest
                or digest(directory/(name+'.cdl')) != sha256(corner_cdl(netlist, corner).encode()).hexdigest()
                or digest(directory/'independent'/(name+'.cdl')) != independent_netlist):
            raise ValueError(f'{corner}/{name}: grid driver netlist digest differs')
        if (receipt.get('models_sha256') != models or any(digest(directory/m) != value for m, value in models.items())
                or digest(directory/'independent'/model) != models[model]):
            raise ValueError(f'{corner}/{name}: grid model digest differs')
        decks = {path.relative_to(directory).as_posix(): digest(path) for path in directory.rglob('*.cir')}
        if (receipt.get('deck_sha256') != decks
                or any(f"independent/{row['deck']}" not in decks for row in receipt['replay'])):
            raise ValueError(f'{corner}/{name}: grid deck digest differs')

        if (len(values) != len(receipt['values']) or summary['timing_quantities'] != len(values)
                or values.keys() != writer.expected_keys({name: spec}, grid.slews_ps, grid.loads_ff)
                or any(not math.isfinite(value) for value in values.values())):
            raise ValueError(f'{corner}/{name}: timing grid is incomplete or invalid')
        if receipt.get('replay_controls') != replay_controls(values, receipt['replay'], grid):
            raise ValueError(f'{corner}/{name}: replay controls differ from the measured table')
        upper = pins[corner].slew_limits_ps[1]
        worst = {table: max(value*1000 for key, value in values.items() if key[4] == table)
                 for table in (f'{edge}_transition' for edge in EDGES)}
        if summary['worst_transition_ps'] != worst:
            raise ValueError(f'{corner}/{name}: grid transition summary differs from the measurements')
        for table, value in worst.items():
            if value > upper:
                raise ValueError(f'{corner}/{name}/Y {table}: {value:g} ps exceeds {upper:g} ps on the measured grid')
        receipts[corner] = receipt
    return receipts, electrical_rows, {name: sha256(raw).hexdigest() for name, raw in evidence.items()}


def check_upstream(corner, upstream_text, input_loads, source_ps, candidate):
    upstream = parse(upstream_text)
    values = writer.read_values(upstream_text)
    driver, = (group for group in upstream.children('cell') if group.args == (CLOCK_ROOT,))
    output, = (pin for pin in driver.children('pin') if pin.args == ('Y',))
    rating = float(output.attrs['max_capacitance'])*1000
    grid = writer.read_grid(upstream)
    lower_load, upper_load = grid.loads_ff[0], min(rating, grid.loads_ff[-1])
    if not all(lower_load <= load <= upper_load for load in input_loads.values()):
        raise ValueError(f'{corner} {CLOCK_ROOT}/Y: candidate A outside the measured load range '
                         f'{lower_load:g}–{upper_load:g} fF')
    lower_slew, upper_slew = candidate.slews_ps[0], candidate.slews_ps[-1]
    upstream_slews = {}
    for edge, load in input_loads.items():
        def transition(y):
            return 1000*values[CLOCK_ROOT, 'A', 'Y', 'combinational', edge+'_transition', source_ps, y, '']

        if load in grid.loads_ff:
            slew = transition(load)
        else:
            lo, hi = bracket(grid.loads_ff, load)
            slew = transition(lo) + (transition(hi)-transition(lo))*(load-lo)/(hi-lo)
        if not lower_slew <= slew <= upper_slew:
            raise ValueError(f'{corner} {CLOCK_ROOT}/Y {edge}: {slew:g} ps outside candidate A slew range '
                             f'{lower_slew:g}–{upper_slew:g} ps')
        upstream_slews[edge] = slew
    return rating, upstream_slews


def qualify_clock(work, wire_ff):
    work = work.resolve()
    (work/'qualification.json').unlink(missing_ok=True)
    name = SRAM_CLOCK_PROTOTYPE
    kit = ROOT/'build/pdk'
    macro = kit/'libs.ref/zpdk45_sram/liberty'
    pins = read_clock_pins(macro)
    design = design_load_ff(pins, wire_ff)
    grid = candidate_grid(design)
    receipts, electrical_rows, evidence = read_evidence(work, kit, pins, wire_ff, design, grid)
    std = read(kit/LIBERTY_PATH)
    lib_dir = work/'liberty'
    lib_dir.mkdir(parents=True, exist_ok=True)
    observations, checked_base, candidates = [], {}, {}
    for corner, (_, _, tag) in CORNERS.items():
        receipt = receipts[corner]
        pair = []
        for mode in ('min', 'max'):
            shipped = std.path(corner, mode)
            installed = shipped.read_bytes()
            if installed != (ROOT/'liberty'/shipped.name).read_bytes():
                raise ValueError(f'{shipped.name}: shipped standard-cell view changed')
            checked_base[shipped.name] = sha256(installed).hexdigest()
            candidate = lib_dir/f'zpdk45_clock_driver__{tag}__{mode}.lib'
            text = render_view(receipt, mode)
            candidate.write_text(text)
            candidates[candidate.name] = sha256(text.encode()).hexdigest()
            pair.append(candidate)
        rating = validate_rating(text)
        broken = truncate_load_column(text)
        (work/f'{corner}-short-axis.lib').write_text(broken)
        try:
            validate_rating(broken)
        except ValueError as exc:
            if 'rating differs from' not in str(exc):
                raise
        else:
            raise ValueError(f'{corner}/{name}: truncated endpoint escaped')

        source_ps = SOURCE_SLEW_PS
        sram = tuple(macro/f'zpdk45_sram__{tag}__{mode}.lib' for mode in ('min', 'max'))
        standard = std.timing(corner)
        candidate_values = writer.read_values(text)
        input_loads = {edge: candidate_values[name, 'A', 'A', 'capacitance',
                                               edge+'_capacitance', 40, 4, '']*1000 for edge in EDGES}
        upstream_limit, upstream_slews = check_upstream(
            corner, standard[-1].read_text(), input_loads, source_ps, grid)
        arguments = (corner, name, tuple(pair), sram, pins[corner])
        good = observe(work/'sta'/corner/'design', *arguments, wire_ff, source_ps, standard=standard)
        if good['violations']:
            raise ValueError('\n'.join(good['violations']))
        overloaded = observe(work/'sta'/corner/'overload', *arguments,
                             rating - min(pins[corner].rise_ff, pins[corner].fall_ff) + 1,
                             source_ps, standard=standard)
        too_slow = observe(work/'sta'/corner/'slow-receiver', *arguments, wire_ff, source_ps,
                           standard=standard, forced_rise_ps=pins[corner].slew_limits_ps[1] + 1)
        if not all(any(f'{corner} driver/Y ({name}) {edge} capacitance' in error
                       for error in overloaded['violations']) for edge in EDGES):
            raise ValueError(f'{corner}/{name}: overload escaped')
        if (not any(f'{corner} mem/CLK rise' in error for error in too_slow['violations'])
                or any('driver/Y' in error for error in too_slow['violations'])):
            raise ValueError(f'{corner}/{name}: receiver slew control escaped')

        cross_check = electrical_rows[corner]
        difference = {edge: cross_check['edges'][edge]['transition_ps'] - good['receiver_slew_ps'][edge][1]
                      for edge in EDGES}
        observations.append(dict(corner=corner, design=good, overload=overloaded['violations'],
                                 receiver_slew_control=too_slow['violations'], removed_endpoint='rejected',
                                 upstream_input_ff=input_loads, upstream_capacitance_limit_ff=upstream_limit,
                                 upstream_output_slew_ps=upstream_slews,
                                 electrical_minus_sta_slew_ps=difference))
    write_json(work/'qualification.json', dict(master=name, wire_ff=wire_ff, candidates=candidates,
               evidence_sha256=evidence, base_liberty_sha256=checked_base, observations=observations))
    print(f'{name} candidate Liberty and propagated-clock fixture passed at TT, SS and FF', flush=True)
