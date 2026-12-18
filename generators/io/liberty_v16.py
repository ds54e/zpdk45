# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Characterize the extracted dual-domain IO paths and write predictive NLDM."""
import argparse
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from itertools import product
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import mkdtemp

from env.python_requirement import require_python
require_python()

from checks.common import ROOT, job_budget, single_thread_env
from checks.contract_core import is_sha256
from checks.io import routed_prototype as routed
from checks.io.dual_domain_switching import (
    DATA_ENDS_NS, MAX_STEP_NS, PULL_OHM, THIN_MAX_V, THIN_MODELS, pinned_ngspice, read_waveform, stage_models,
)
from checks.io.shifter_dc import LIBRARIES
from checks.io.spice import crossing
from checks.io.v16_liberty_release_contract import ACTIVE_PINS, ARC_CONTRACT, FUNCTIONS, METRICS
from checks.models.thkox.bench import convergence
from checks.schematic.installed import validate_file
from generators.io import active
from generators.io.catalog import BANKS, Bank
from generators.io.cross_view_domains import COMPOSITE_ALIASES, audit_cross_view_domains
from generators.io.frame import Frame
from generators.klayout import netlist_ref, release
from tools.shard_plan import atomic_file, canonical, output_lock, parse_json

TEMPERATURE_C = 25
FROZEN_BASE = '9d5a4493'
THKOX_MODEL = 'zpdk45_thkox.lib'
THKOX_SOURCE = Path('models/fit/thkox/ac13/zpdk45_thkox.lib')
THKOX_SHA256 = 'c8f96e4de5f7c25731c4b2243a8a4b70bf1e41731e1619331dd77af5a66ffd20'
NGSPICE_VERSION = '44.2'
CORE_CORNERS = ('tt', 'ss', 'ff', 'fs', 'sf')
ROLES = dict(zip(('IO_UP', 'IO_DOWN', 'IO_IN_IO', 'IO_OUT_IO', 'IO_BIDIR_IO'), ACTIVE_PINS, strict=True))
PG_PINS = {rail: 'primary_' + kind for bank in (Bank.CORE, Bank.IO)
           for rail, kind in zip(BANKS[bank].rails, ('ground', 'power'), strict=True)}
# Project values for the compact and production characterization grids.
SMOKE_GRID = ((40, 80, 160), (20, 50, 100))
FULL_GRID = ((20, 30, 40, 60, 80, 120, 160), (10, 15, 20, 30, 50, 75, 100, 150, 200))
DEFAULT_OUT = ROOT/'build/io-liberty-v16'
SECTION_STORE = Path(os.environ.get('ZPDK45_PEX_SECTION_STORE') or ROOT/'build/io-liberty-v16-sections')
TIMING_TEMPLATE = 'io_slew_load'
AUX_METRICS = ('capacitance_ff', 'rise_energy_fj', 'fall_energy_fj', 'peak_thin_voltage_v')
THIN_PAIRS = {'VGS': ('G', 'S'), 'VGD': ('G', 'D'), 'VDS': ('D', 'S'), 'VGB': ('G', 'B')}
ARCS = tuple((cell, *arc) for cell, role in ROLES.items() for arc in ARC_CONTRACT[role])


@dataclass(frozen=True)
class Conditions:
    temp: float = TEMPERATURE_C
    v_core: float = BANKS[Bank.CORE].nominal_supply_v
    v_io: float = BANKS[Bank.IO].nominal_supply_v
    rc_corner: str = 'typ'
    core_corner: str = 'tt'
    frozen_sha: str = FROZEN_BASE

    def validate(self):
        if self.temp != TEMPERATURE_C:
            raise ValueError('thick-oxide AC requires 25 °C')
        if not (0 < self.v_core <= BANKS[Bank.CORE].nominal_supply_v
                and 0 < self.v_io <= BANKS[Bank.IO].nominal_supply_v):
            raise ValueError('supply outside the thick-oxide AC envelope (core <= 1.0 V, IO <= 1.8 V)')
        if self.rc_corner not in routed.CORNERS or self.core_corner not in CORE_CORNERS:
            raise ValueError('unsupported characterization corner')
        if self.frozen_sha != FROZEN_BASE and not re.fullmatch(r'[0-9a-f]{40}', self.frozen_sha):
            raise ValueError('frozen_sha must be a full lowercase commit SHA')

    def voltage(self, bank):
        return self.v_core if bank == Bank.CORE else self.v_io

    def rails(self):
        return {rail: self.voltage(bank) if rail == BANKS[bank].rails[1] else 0.0
                for bank in (Bank.CORE, Bank.IO) for rail in BANKS[bank].rails}


def pin_bank(cell, pin):
    if cell in active.PADS:
        # Pads in the routed prototype expose local-voltage pins. The kit-facing
        # timing cell includes the extracted boundary shifters for its core pins.
        return Bank.IO if pin == 'PAD' else Bank.CORE
    return active.CIRCUITS[cell].domains[pin]


def composite_cell_name(cell, *, kit_version=None):
    """Return the Liberty name for the selected kit's timing cell."""
    selected = release.kit_version() if kit_version is None else kit_version
    return COMPOSITE_ALIASES.get(cell, cell) if selected >= (6, 0) else cell


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verify_thkox(path):
    if digest(path) != THKOX_SHA256:
        raise ValueError('zpdk45_thkox.lib SHA-256 differs from the frozen loaded AC model')


@dataclass(frozen=True)
class ExtractedCell:
    text: str
    thin_terminals: dict


@dataclass(frozen=True)
class Characterization:
    conditions: Conditions
    tool: str
    models: Path
    sections: tuple
    decks: dict
    provenance: dict


def extract_cells(work, corner, *, merge=False):
    active.install(work)
    library = work/'libs.ref'/active.LIBRARY
    layouts = {cell: library/'gds'/f'{cell}.gds' for cell in routed.INVENTORY}
    hashes = {cell: {'layout_sha256': digest(layout)} for cell, layout in layouts.items()}
    decks = {}
    if merge:
        return decks, hashes
    references = routed.reference_cards()
    for cell, expected in routed.INVENTORY.items():
        cdl, pex = work/f'{cell}.cdl', work/f'{cell}.spice'
        cdl.write_text(references[cell])
        schematic, ignored = netlist_ref.parse(references[cell], cell)
        if ignored or routed.inventory(schematic) != expected:
            raise ValueError(f'{cell}: reference circuit inventory differs')
        summary = routed.run_pex(layouts[cell], cdl, cell, pex, corner, SECTION_STORE)
        deck = routed.audit_deck(pex.read_text(), cell, schematic)
        if (summary['resistor_count'], summary['capacitor_count']) != (len(deck.resistance), len(deck.capacitance)):
            raise ValueError(f'{cell}: extraction inventory differs')
        terminals = {device['name']: deck.terminals[device['name']] for device in schematic['devices']
                     if device['device'] in THIN_MODELS}
        decks[cell] = ExtractedCell(deck.text, terminals)
        hashes[cell]['pex_sha256'] = digest(pex)
    return decks, hashes


def prepare(conditions, work, thkox_model=None, *, merge=False):
    conditions.validate()
    source = ROOT/'models/lib'
    verify_thkox(ROOT/THKOX_SOURCE)
    override = thkox_model.read_bytes() if thkox_model is not None else None
    if override is not None and sha256(override).hexdigest() != THKOX_SHA256:
        raise ValueError('zpdk45_thkox.lib SHA-256 differs from the frozen loaded AC model')
    _, models, hashes = stage_models(routed.KIT, work, root=ROOT)
    if override is not None:
        (models/THKOX_MODEL).write_bytes(override)
    verify_thkox(models/THKOX_MODEL)
    sections = LIBRARIES
    if conditions.core_corner != 'tt':
        model = 'zpdk45_corner.lib'
        validate_file(routed.KIT, Path('libs.tech/ngspice')/model, source/model, copy_to=work)
        hashes[model] = digest(models/model)
        sections = ((model, conditions.core_corner), *LIBRARIES[1:])
    tool, version = pinned_ngspice()
    if version != NGSPICE_VERSION:
        raise ValueError(f'characterization requires ngspice {NGSPICE_VERSION}')
    decks, deck_hashes = extract_cells(work, conditions.rc_corner, merge=merge)
    provenance = dict(frozen_sha=conditions.frozen_sha, thkox_sha256=THKOX_SHA256,
                      rc_corner=conditions.rc_corner, core_corner=conditions.core_corner,
                      ngspice_version=version, models=hashes, decks=deck_hashes,
                      tool_lock_sha256=digest(ROOT/'env/tools.lock.json'),
                      characterizer_sha256=digest(Path(__file__)))
    return Characterization(conditions, tool, models, sections, decks, provenance)


def connected_decks(cell):
    """Connect routed prototypes at their audited port order and voltage domains."""
    rail_pins = routed.SHIFTER_PINS[:4]
    instances = []
    bindings = {}
    if cell in ('IO_OUT_IO', 'IO_BIDIR_IO'):
        bindings['A'] = 'drive_io'
        instances.append(('Xdata_up', 'IO_UP', (*rail_pins, 'A', bindings['A'])))
    if cell == 'IO_BIDIR_IO':
        bindings['OE'] = 'enable_io'
        instances.append(('Xenable_up', 'IO_UP', (*rail_pins, 'OE', bindings['OE'])))
    if cell in ('IO_IN_IO', 'IO_BIDIR_IO'):
        bindings['Y'] = 'receive_io'
        instances.append(('Xreceive_down', 'IO_DOWN', (*rail_pins, bindings['Y'], 'Y')))
    instances.append(('Xdut', cell, tuple(bindings.get(pin, pin) for pin in routed.PINS[cell])))
    return instances


def terminal_vectors(decks, instances):
    """Resolve macro ports to fixture nodes and scope internal nodes to their instance."""
    vectors = {}
    for instance, cell, pins in instances:
        ports = dict(zip(routed.PINS[cell], pins, strict=True))
        for device, terminals in decks[cell].thin_terminals.items():
            vectors[f'{instance}.{device}'] = {
                role: f'v({ports.get(node, f"{instance}.{node}").lower()})' for role, node in terminals.items()
            }
    return vectors


def fixture(context, arc, slew, load, bias_high=None):
    cell, source, target, timing_type, _, _ = arc
    cfg = context.conditions
    source_v = cfg.voltage(pin_bank(cell, source))
    output_v = cfg.voltage(pin_bank(cell, target))
    start, stop_fall, end = DATA_ENDS_NS[:3]
    ramp_ns = slew / 800  # A linear full-swing ramp is 1/0.8 times its 10–90% slew.
    ground, _ = BANKS[pin_bank(cell, source)].rails
    target_ground, _ = BANKS[pin_bank(cell, target)].rails
    instances = connected_decks(cell)
    dependencies = dict.fromkeys(name for _, name, _ in instances)
    cards = [f'{instance} {" ".join(pins)} {name}' for instance, name, pins in instances]
    lines = [f'{cell} extracted IO transient',
             *(f'.lib "{context.models / model}" {section}' for model, section in context.sections),
             *(context.decks[name].text for name in dependencies), *cards, f'.temp {cfg.temp:g}',
             '.options reltol=1e-5 abstol=1e-14 vntol=1e-8 itl1=500',
             f'Cload {target} {target_ground} {load:.12g}f']
    for bank in (Bank.CORE, Bank.IO):
        ret, power = BANKS[bank].rails
        lines += [f'V{ret} {ret} 0 0', f'V{power} {power} {ret} {cfg.voltage(bank)}']
    lines += [f'Vdrive {source} {ground} PWL(0 0 {start}n 0 {start + ramp_ns:.12g}n {source_v} '
              f'{stop_fall}n {source_v} {stop_fall + ramp_ns:.12g}n 0)']
    if bias_high is not None:
        # Meter DUT rail draw independently of the external bias source.
        lines += [f'VA A VSSC {0 if bias_high else cfg.v_core}',
                  f'Vbias bias VSSIO {cfg.v_io if bias_high else 0}',
                  f'Rbias PAD bias {PULL_OHM}']
    elif cell == 'IO_BIDIR_IO':
        lines += [f'VOE OE VSSC {cfg.v_core if source == "A" else 0}']
        if source == 'PAD':
            lines.append('VA A VSSC 0')
    if timing_type.startswith('three_state') != (bias_high is not None):
        raise ValueError('OE characterization requires an opposing pull')
    terminals = terminal_vectors(context.decks, instances)
    vectors = (f'v({source.lower()})', f'v({target.lower()})', 'i(vdrive)', 'i(vvddc)', 'i(vvddio)')
    vectors = tuple(dict.fromkeys((*vectors, *(v for device in terminals.values() for v in device.values()))))
    lines += ['.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
              f'tran {MAX_STEP_NS:g}n {end}n 0 {MAX_STEP_NS:g}n',
              'wrdata tran.dat ' + ' '.join(vectors), 'quit', '.endc', '.end', '']
    return '\n'.join(lines), vectors, (start, stop_fall, end), source_v, output_v, terminals


def peak_thin_voltage(terminals, traces):
    peak = (0.0, '', '')
    for device, nodes in terminals.items():
        for pair, (left, right) in THIN_PAIRS.items():
            voltage = max(abs(a - b) for a, b in zip(traces[nodes[left]], traces[nodes[right]], strict=True))
            peak = max(peak, (voltage, device, pair))
    return peak


def simulate(context, work, arc, slew, load, bias_high=None):
    text, vectors, ends, source_v, output_v, terminals = fixture(context, arc, slew, load, bias_high)
    work.mkdir()
    (work/'bench.cir').write_text(text)
    trace = work/'tran.dat'
    try:
        result = subprocess.run([context.tool, '-n', '-Dno_spinit', '-b', 'bench.cir'], cwd=work,
                                capture_output=True, text=True, timeout=300,
                                env=single_thread_env())
        log = result.stdout + result.stderr
        (work/'ngspice.log').write_text(log)
        tables = ['tran'] if trace.is_file() else []
        if convergence(result.returncode, log, tables, required=['tran'])['verdict'] != 'PASS':
            raise ValueError(f'{work.name}: ngspice transient failed, see ngspice.log')
        axis, traces = read_waveform(trace, vectors, ends[-1])
    finally:
        trace.unlink(missing_ok=True)
    timing_and_currents = [traces[vector] for vector in vectors[:5]]
    return axis, timing_and_currents, ends, source_v, output_v, peak_thin_voltage(terminals, traces)


def edge_specs(arc):
    """Yield output edge, launch edge, and external pull state."""
    timing = arc[3]
    if timing == 'three_state_enable':
        return (('rise', 'rise', False), ('fall', 'rise', True))
    if timing == 'three_state_disable':
        return (('rise', 'fall', True), ('fall', 'fall', False))
    return (('rise', 'rise', None), ('fall', 'fall', None))


def integrate(axis, samples, baseline, *, positive_only=False):
    """Integrate source draw in A·ns after subtracting the two settled states."""
    values = [-sample - dc for sample, dc in zip(samples, baseline, strict=True)]
    if positive_only:
        values = [max(value, 0) for value in values]
    return math.fsum((b - a) * (left + right) / 2
                     for a, b, left, right in zip(axis[:-1], axis[1:], values[:-1], values[1:], strict=True))


def settled_baseline(axis, samples, start, stop, launch):
    # Average over the last two ns in each settled phase to avoid basing an
    # integrated quantity on a single adaptive-step sample.
    before = samples[bisect_left(axis, start-2):bisect_left(axis, start)]
    after = samples[bisect_left(axis, stop-2):bisect_left(axis, stop)]
    split = bisect_left(axis, launch)
    baseline = []
    for window, count in ((before, split), (after, len(axis) - split)):
        if count:
            baseline.extend([-math.fsum(window)/len(window)] * count)
    return baseline


def measure(context, work, arc, slew, load):
    cases = {}
    result, capacitances = {}, []
    peak_v = 0.0
    for edge, launch_edge, bias in edge_specs(arc):
        if bias not in cases:
            cases[bias] = simulate(context, work/f'{bias}', arc, slew, load, bias)
        axis, traces, ends, source_v, output_v, (voltage, device, pair) = cases[bias]
        if voltage > THIN_MAX_V:
            raise ValueError(f'thin-oxide {device} |{pair}| peak {voltage:.9g} V exceeds {THIN_MAX_V:g} V')
        peak_v = max(peak_v, voltage)
        drive, output, input_i, core_i, io_i = traces
        start, stop = ends[:2] if launch_edge == 'rise' else ends[1:]
        launch = crossing(axis, drive, source_v/2, launch_edge, start, stop)
        arrive = crossing(axis, output, output_v/2, edge, start, stop)
        thresholds = (0.1, 0.9) if edge == 'rise' else (0.9, 0.1)
        begin, finish = [crossing(axis, output, level * output_v, edge, start, stop) for level in thresholds]
        if not begin < arrive < finish:
            raise ValueError('output midpoint lies outside the transition')
        result[f'cell_{edge}'] = (arrive - launch) * 1000
        result[f'{edge}_transition'] = (finish - begin) * 1000

        window = slice(bisect_left(axis, start-2), bisect_left(axis, stop))
        time = axis[window]
        baseline = settled_baseline(axis, input_i, start, stop, launch)[window]
        charge = integrate(time, input_i[window], baseline)
        capacitances.append(charge * (1 if launch_edge == 'rise' else -1) * 1e6 / source_v)
        energies = []
        for current, voltage in ((core_i, context.conditions.v_core), (io_i, context.conditions.v_io)):
            baseline = settled_baseline(axis, current, start, stop, launch)[window]
            energies.append(integrate(time, current[window], baseline, positive_only=True) * voltage * 1e6)
        result[f'{edge}_energy_fj'] = math.fsum(energies)
    result['capacitance_ff'] = math.fsum(capacitances) / len(capacitances)
    result['peak_thin_voltage_v'] = peak_v
    validate_metrics(result)
    return result


def validate_metrics(metrics):
    if (metrics.keys() != set((*METRICS, *AUX_METRICS))
            or any(type(value) not in (float, int) or not math.isfinite(value) or value < 0
                   for value in metrics.values())):
        raise ValueError(f'nonfinite, negative, or missing characterization value: {metrics}')
    if metrics['peak_thin_voltage_v'] > THIN_MAX_V:
        raise ValueError(f'characterization point exceeds the {THIN_MAX_V:g} V thin-oxide limit')


def points(grid):
    return tuple(product(range(len(ARCS)), *grid))


def sweep(context, work, grid, shard_index=0, shard_count=1):
    def run(point):
        index, slew, load = point
        arc = ARCS[index]
        directory = work/f'{arc[0]}-{arc[1]}-{arc[3]}-{slew}-{load}'
        directory.mkdir()
        try:
            return [*point, measure(context, directory, arc, slew, load)]
        except (ValueError, AssertionError) as error:
            raise ValueError(f'{directory.name}: {error}') from error

    assigned = points(grid)[shard_index::shard_count]
    with ThreadPoolExecutor(max_workers=min(job_budget(), 6)) as pool:
        return list(pool.map(run, assigned))


def array(values):
    return '"' + ', '.join(f'{value:.9g}' for value in values) + '"'


def table_lines(name, template, rows, indent):
    lead = ' ' * indent
    return [f'{lead}{name} ({template}) {{', f'{lead}  values (',
            *(f'{lead}    {array(row)}{"," if index < len(rows)-1 else ""}' for index, row in enumerate(rows)),
            f'{lead}  );', f'{lead}}}']


def layout_hashes(provenance):
    return {cell: hashes['layout_sha256'] for cell, hashes in provenance['decks'].items()}


def emit(cfg, grid, provenance, rows, *, kit_version=None):
    selected = release.kit_version() if kit_version is None else kit_version
    slews, loads = grid
    values = {}
    for index, slew, load, metrics in rows:
        key = (index, slew, load)
        if key in values:
            raise ValueError('duplicate characterization point')
        validate_metrics(metrics)
        values[key] = metrics
    if values.keys() != set(points(grid)):
        raise ValueError('incomplete characterization grid')

    # REUSE-IgnoreStart
    lines = ['/* SPDX-FileCopyrightText: 2026 The ZPDK45 contributors',
             ' * SPDX-License-Identifier: Apache-2.0',
             ' * Predictive timing for extracted IO cells.',
             ' * Timing tables report whole ps. The receipt retains raw measurement precision.',
             f' * OE-to-PAD arcs use a {PULL_OHM} ohm opposing external pull.']
    # REUSE-IgnoreEnd
    for key in ('frozen_sha', 'thkox_sha256', 'rc_corner', 'core_corner', 'ngspice_version', 'tool_lock_sha256'):
        lines.append(f' * {key}: {provenance[key]}')
    for cell, value in sorted(layout_hashes(provenance).items()):
        lines.append(f' * {cell} layout_sha256: {value}')
    lines += [' */', 'library (zpdk45_io_v16) {', '  delay_model : table_lookup;',
              '  time_unit : "1ps";', '  capacitive_load_unit (1, ff);', '  voltage_unit : "1V";',
              '  current_unit : "1mA";', '  nom_process : 1.0;', f'  nom_voltage : {cfg.v_core};',
              '  nom_temperature : 25.0;', '  default_operating_conditions : nominal;',
              '  operating_conditions (nominal) {', '    process : 1.0;',
              f'    voltage : {cfg.v_core};', '    temperature : 25.0;', '  }']
    lines.extend(f'  voltage_map ({pin}, {value});' for pin, value in cfg.rails().items())
    for edge in ('rise', 'fall'):
        for name, value in (('input_threshold', 50), ('output_threshold', 50),
                            ('slew_lower_threshold', 10), ('slew_upper_threshold', 90)):
            lines.append(f'  {name}_pct_{edge} : {value};')
    lines += [f'  lu_table_template ({TIMING_TEMPLATE}) {{', '    variable_1 : input_net_transition;',
              '    variable_2 : total_output_net_capacitance;', f'    index_1 ({array(slews)});',
              f'    index_2 ({array(loads)});', '  }']
    midpoint = slews[len(slews)//2], loads[len(loads)//2]
    with_area = selected >= (6, 0)
    if with_area:
        dbu_um = Frame().inputs.dbu_nm / 1000
    for cell, role in ROLES.items():
        lines += [f'  cell ({composite_cell_name(cell, kit_version=selected)}) {{']
        if with_area:
            master = active.master(cell)
            lines.append(f'    area : {master.width * master.height * dbu_um**2:.6f};')
        for pin, kind in PG_PINS.items():
            lines += [f'    pg_pin ({pin}) {{', f'      pg_type : {kind};', f'      voltage_name : {pin};', '    }']
        for pin, direction in ACTIVE_PINS[role].items():
            ret, power = BANKS[pin_bank(cell, pin)].rails
            lines += [f'    pin ({pin}) {{', f'      direction : {direction};',
                      f'      related_power_pin : {power};', f'      related_ground_pin : {ret};']
            if pin in FUNCTIONS[role]:
                lines.append(f'      function : "{FUNCTIONS[role][pin]}";')
            if cell == 'IO_BIDIR_IO' and pin == 'PAD':
                lines.append('      three_state : "!OE";')
            caps = [values[(index, *midpoint)]['capacitance_ff'] for index, arc in enumerate(ARCS)
                    if arc[:2] == (cell, pin) and arc[3] != 'three_state_disable']
            if caps:
                lines.append(f'      capacitance : {math.fsum(caps)/len(caps):.3f};')
            for index, (owner, source, target, timing, condition, sense) in enumerate(ARCS):
                if owner != cell or target != pin:
                    continue
                lines += ['      timing () {', f'        related_pin : "{source}";',
                          f'        timing_type : {timing};', f'        timing_sense : {sense};']
                if condition:
                    lines.append(f'        when : "{condition}";')
                for metric in METRICS:
                    matrix = [[round(values[index, slew, load][metric]) for load in loads] for slew in slews]
                    lines.extend(table_lines(metric, TIMING_TEMPLATE, matrix, 8))
                lines.append('      }')
            lines.append('    }')
        lines.append('  }')
    text = '\n'.join((*lines, '}', ''))
    if selected >= (6, 0):
        audit_cross_view_domains('\n'.join(map(active.logic_view, active.LOGIC)), text)
    return text


def publish(path, data):
    with atomic_file(path) as pending:
        pending.write(data)


def read_shards(out, cfg, grid, count, provenance):
    rows, raw_pex_hashes = [], []
    identity = {key: value for key, value in provenance.items() if key != 'decks'}
    for index in range(count):
        shard = parse_json((out/f'shard-{index}.json').read_bytes())
        observed = shard['provenance']
        decks = observed['decks']
        # KLayout can rename electrically equivalent internal RC nodes. Keep
        # the raw hashes per attempt and bind shards to reproducible inputs.
        pex_hashes = {cell: item['pex_sha256'] for cell, item in decks.items()}
        if (shard['shard_index'] != index or shard['shard_count'] != count
                or shard['rails_v'] != cfg.rails() or shard['grid'] != [list(axis) for axis in grid]
                or {key: value for key, value in observed.items() if key != 'decks'} != identity
                or layout_hashes(observed) != layout_hashes(provenance)
                or not all(map(is_sha256, pex_hashes.values()))):
            raise ValueError(f'shard {index}: characterization inputs differ')
        if [tuple(row[:3]) for row in shard['points']] != list(points(grid)[index::count]):
            raise ValueError(f'shard {index}: point coverage differs')
        rows.extend(shard['points'])
        raw_pex_hashes.append(pex_hashes)
    return sorted(rows, key=lambda row: row[:3]), raw_pex_hashes


def characterize(cfg, out, *, grid=SMOKE_GRID, shard_index=0, shard_count=1, merge=False, thkox_model=None):
    cfg.validate()
    if grid not in (SMOKE_GRID, FULL_GRID):
        raise ValueError('unknown characterization grid')
    if not 0 <= shard_index < shard_count <= len(points(grid)) or (merge and (shard_index or shard_count == 1)):
        raise ValueError('invalid shard index or count')
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = Path(mkdtemp(prefix='characterize-', dir=out))
    context = prepare(cfg, work, thkox_model, merge=merge)
    provenance = context.provenance
    if merge:
        with output_lock(out):
            rows, raw_pex_hashes = read_shards(out, cfg, grid, shard_count, provenance)
    else:
        rows = sweep(context, work, grid, shard_index, shard_count)
        if shard_count > 1:
            shard = dict(shard_index=shard_index, shard_count=shard_count, rails_v=cfg.rails(),
                         provenance=provenance, grid=grid, points=rows)
            path = out/f'shard-{shard_index}.json'
            with output_lock(out):
                publish(path, canonical(shard) + b'\n')
            return path
    path = out/'zpdk45_io_v16.lib'
    payload = emit(cfg, grid, provenance, rows).encode()
    receipt = dict(provenance=provenance, rails_v=cfg.rails(), temperature_c=cfg.temp, grid=grid,
                   arcs=ARCS, points=rows, liberty_sha256=sha256(payload).hexdigest(),
                   peak_thin_voltage_v=max(metrics['peak_thin_voltage_v'] for _, _, _, metrics in rows),
                   oe_external_pull_ohm=PULL_OHM,
                   energy_method='Integrated positive excess DUT rail draw above settled baselines in fJ')
    if merge:
        receipt['shard_pex_sha256'] = raw_pex_hashes
    with output_lock(out):
        publish(out/'characterization.json', canonical(receipt) + b'\n')
        publish(path, payload)
    return path


def add_conditions(parser):
    parser.add_argument('--temp', type=float, default=TEMPERATURE_C)
    parser.add_argument('--v-core', type=float, default=BANKS[Bank.CORE].nominal_supply_v)
    parser.add_argument('--v-io', type=float, default=BANKS[Bank.IO].nominal_supply_v)
    parser.add_argument('--rc-corner', choices=routed.CORNERS, default='typ')
    parser.add_argument('--core-corner', choices=CORE_CORNERS, default='tt')
    parser.add_argument('--frozen-sha', default=FROZEN_BASE)


def conditions_from_args(args):
    return Conditions(args.temp, args.v_core, args.v_io, args.rc_corner, args.core_corner, args.frozen_sha)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_conditions(parser)
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--full-grid', action='store_true')
    parser.add_argument('--shard-index', type=int, default=0, help='zero-based shard index')
    parser.add_argument('--shard-count', type=int, default=1)
    parser.add_argument('--merge-shards', action='store_true')
    parser.add_argument('--thkox-model', type=Path, help='check a supplied staged copy against the required digest')
    args = parser.parse_args(argv)
    try:
        path = characterize(conditions_from_args(args), args.out, grid=FULL_GRID if args.full_grid else SMOKE_GRID,
                            shard_index=args.shard_index, shard_count=args.shard_count, merge=args.merge_shards,
                            thkox_model=args.thkox_model)
    except (OSError, ValueError, TypeError, KeyError, AssertionError, subprocess.SubprocessError) as error:
        print(f'IO Liberty characterization refused: {error}', file=sys.stderr)
        return 2
    print(f'{path.name} SHA-256 {digest(path)}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
