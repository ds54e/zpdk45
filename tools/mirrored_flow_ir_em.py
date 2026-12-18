# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check mirrored-row placement, physical closure and a predictive DC power grid."""
import sys

sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise
import json
from math import isfinite
import os
import re
import subprocess
from tempfile import NamedTemporaryFile
from unittest.mock import patch

from checks.common import single_thread_env
from env.lock import load_lock
from generators.digital.stdcells import euler_v2, generate as stdcells, lef as cell_lef, rail
from generators.digital.techlef.generate import generate as techlef, number
from generators.klayout.manifest import check_version, executable, validate_manifest
from generators.klayout.release import kit_version
from generators.pcells.tapvia import Inputs
from tools import mirrored_block_closure as block
from tools import sram_tile_invariance as sram
from tools.utility_cells import PORTS as UTILITY_PORTS
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs

ROOT = block.ROOT
TAP = 'TAPCELL_X1'
ACTIVE = 'INV_X1'
TAP_RULE = 'PRJ.WELL.TAP.1'
SITE = block.PROFILE
RAIL_NETS = ('VSS', 'VDD', 'VSS', 'VDD', 'VSS')
VDD = 1.0  # Project fixture supply in volts.
DEFAULT_PITCH_UM = 12.0  # Project fixture values.
DEFAULT_CELL_UA = 12.0
_DEFAULT_CUTS = object()
M2_DENSITY = 'peak_m2_density_ma_per_um'
# Each IR, Metal1 EM and Via1 EM limit is a "project value". See docs/limits.md
# for the absence of foundry electromigration qualification.
IR_LIMITS = {'total_ir_drop_pct': 2.5}
EM_LIMITS = {'max_m1_current_density_ma_per_um': 1.0, 'max_via1_current_ma': 0.25}
MISSING_STRAPS = 'missing_vertical_straps'
OVERLOAD = 'overloaded_outer_rail_em'
MISSING_TAP = 'missing_macro_edge_tap'
UNFLIPPED = 'unflipped_row_seam'


@dataclass(frozen=True)
class PlacementPlan:
    cells: dict
    rows: tuple
    width: int
    height: int
    outer_rail: int
    shared_rail: int
    macro_edge: int
    reach: int
    dbu_um: Decimal

    @property
    def top(self):
        return len(self.rows) * self.height

    @property
    def stem_x(self):
        """Local x in database units where both inverter stems meet their rails."""
        cell = self.cells[ACTIVE]
        pins, _ = cell_lef.abstract(cell)
        centers = []
        for net, edge, seam in (('VSS', 0, self.outer_rail),
                                ('VDD', cell.height, cell.height - self.outer_rail)):
            stems = [rect for rect in pins[net] if rect.y1 <= edge <= rect.y2
                     and rect.y1 < seam < rect.y2]
            if len(stems) != 1:
                raise block.Regression(f'{ACTIVE}: expected one Metal1 stem at {net}')
            centers.append(stems[0].x1 + stems[0].x2)
        if centers[0] != centers[1] or centers[0] % 2:
            raise block.Regression(f'{ACTIVE}: expected coincident stem centers on database units')
        return centers[0] // 2


@dataclass(frozen=True)
class Strap:
    net: str
    left: int
    right: int
    cut_xs: tuple


@dataclass(frozen=True)
class PowerGrid:
    straps: tuple
    pitch_um: float
    cut_size: int
    rail_ys: tuple
    cuts_per_intersection: int


@dataclass(frozen=True)
class Segment:
    layer: str
    first: str
    second: str
    ohms: float
    rail_index: int | None = None
    width_um: float | None = None


def layout_plan(inputs):
    """Tile rows up to a simulated macro halo, keeping the halo free of logic."""
    cells = {name: stdcells.build(name, rail_profile=SITE)
             for name in (TAP, ACTIVE, 'FILL_X1', 'FILL_X2', 'FILL_X4')}
    site = cells['FILL_X1'].width
    tap_width = cells[TAP].width
    active_width = cells[ACTIVE].width
    height = cells[TAP].height
    reach = int(inputs.rule(TAP_RULE))
    step = reach // site * site
    if step < tap_width + active_width + 2 * site:
        raise ValueError('Tap distance is too short for the fixture cells')

    # Put the center of the inverter beside the halo beyond the preceding
    # tap's reach. Its filler gap also puts it beyond the right-end tap's reach.
    macro_gap = step + tap_width + active_width // 2 + 2 * site
    halo_edge = step + macro_gap
    end = halo_edge + step
    required_taps = (0, step, halo_edge, end)
    width = end + tap_width
    block.tap_spans(required_taps, width, tap_width, height, reach)

    origins = {x: TAP for x in required_taps}
    # Leave a filler site between inverter and tap diffusion. Keep the usual
    # inverter pitch within each periodic span and place its final inverter
    # against the filler gap at the next tap.
    for left, right in pairwise(required_taps):
        if right > halo_edge:
            break
        origins[right - site - active_width] = ACTIVE
        last_periodic = left + step - site - active_width
        for x in range(last_periodic - 2 * active_width, left + tap_width + site - 1, -2 * active_width):
            origins[x] = ACTIVE

    row = []
    x = 0
    for start, master in sorted(origins.items()):
        for filler in block.fill(start - x, cells):
            row.append((filler, x))
            x += cells[filler].width
        row.append((master, start))
        x = start + cells[master].width
    if x != width:
        raise block.Regression('Row placement does not terminate at the end tap')
    rows = tuple(tuple(block.Placement(master, x, index) for master, x in row) for index in range(4))

    lef = techlef(ROOT/'tech')
    outer = rail.profile_rail_width(SITE, lef=lef)
    shared = rail.rail_width(lef=lef)
    if 2 * outer != shared or outer < inputs.rule('METAL1.1'):
        raise block.Regression('Invalid mirrored rail widths')
    dbu_um = Decimal(inputs.dbu_nm.numerator) / inputs.dbu_nm.denominator / 1000
    return PlacementPlan(cells, rows, width, height, outer, shared, halo_edge, reach, dbu_um)


def mirrored_lef(plan):
    """Emit the mirrored site and abstracts for every placed master."""
    def um(dbu):
        return format(dbu * plan.dbu_um, 'f')

    inputs = Inputs() if kit_version() >= (6, 0) else None
    site_width = plan.cells['FILL_X1'].width
    lines = ['VERSION 5.8 ;', 'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
             'UNITS', f'  DATABASE MICRONS {int(1 / plan.dbu_um)} ;', 'END UNITS',
             f'SITE {SITE}', '  CLASS CORE ;', '  SYMMETRY X Y ;',
             f'  SIZE {um(site_width)} BY {um(plan.height)} ;', f'END {SITE}', '']
    for name, cell in sorted(plan.cells.items()):
        kind = 'WELLTAP' if name == TAP else 'SPACER' if name.startswith('FILL_') else ''
        if inputs is not None and name == 'ANTENNA_X1':
            kind = 'ANTENNACELL'
        lines += [f'MACRO {name}', f'  CLASS CORE {kind} ;' if kind else '  CLASS CORE ;',
                  '  ORIGIN 0 0 ;', f'  SIZE {um(cell.width)} BY {um(cell.height)} ;',
                  '  SYMMETRY X Y ;', f'  SITE {SITE} ;']
        outputs = None
        euler = False
        if inputs is not None and name in UTILITY_PORTS:
            pins, obstructions = utility_abstract(cell, inputs)
            outputs = ('Y', 'GCK')
        elif inputs is not None and name in euler_v2.NAMES and (
                name in euler_v2.NEW_CELLS or any(
                    (pin.layer, pin.datatype) == (inputs.layers['metal2']['gds_layer'],
                                                 inputs.layers['metal2']['purposes']['pin'])
                    for pin in cell.pins)):
            euler = True
            arch = euler_v2.architecture()
            source = euler_v2.source_cell(name)
            masks = euler_v2.drawing_masks(cell, arch)
            landings = euler_v2.read_pins(cell, source.ports, masks, arch)
            pins = {}
            for net, bounds in landings.items():
                layer = euler_v2.pin_layer(net)
                pins[net] = layer, (inputs.rectangle(layer, bounds),)
            obstructions = {layer: sorted(set(cell_lef.difference(sorted(masks[layer]), [
                bounds for net, bounds in landings.items() if euler_v2.pin_layer(net) == layer])))
                for layer in ('metal1', 'via1', 'metal2')}
            outputs = source.outputs
        else:
            pin_metal, obs = cell_lef.abstract(cell)
            pins = {net: ('metal1', rectangles) for net, rectangles in pin_metal.items()}
            obstructions = {'metal1': list(map(cell_lef.box, obs))}
        areas = mirrored_antenna_areas(cell, pins, inputs, plan.dbu_um) if inputs is not None and not euler else {}
        for net, use, lo in (('VSS', 'GROUND', 0), ('VDD', 'POWER', cell.height - plan.outer_rail)):
            outer = (0, lo, cell.width, lo + plan.outer_rail)
            layer, shapes = pins.pop(net)
            rectangles = list(map(cell_lef.box, shapes))
            if layer != 'metal1' or outer not in rectangles:
                raise block.Regression(f'{name}: missing {net} outer rail')
            lines += lef_pin(net, 'INOUT', use, [outer], um,
                             ['    SHAPE ABUTMENT ;'] if inputs is not None else ())
            obstructions['metal1'].extend(cell_lef.difference(rectangles, [outer]))
        for net, (layer, rectangles) in pins.items():
            if inputs is None:
                direction = 'INPUT' if net == stdcells.topology(name)[0][0] else 'OUTPUT'
            else:
                if outputs is None:
                    outputs = stdcells.topology(name)[0][-3:-2]
                direction = 'OUTPUT' if net in outputs else 'INPUT'
            antenna = [f'    ANTENNA{kind}AREA {cell_lef.decimal(area)} ;'
                       for kind, area in zip(('GATE', 'DIFF'), areas.get(net, ())) if area]
            lines += lef_pin(net, direction, 'SIGNAL', map(cell_lef.box, rectangles), um, antenna, layer=layer)
        if any(obstructions.values()):
            lines.append('  OBS')
            for layer, rectangles in obstructions.items():
                if rectangles:
                    lines += [f'    LAYER {layer} ;', *(lef_rect(box, um) for box in rectangles)]
            lines.append('  END')
        lines += [f'END {name}', '']
    return '\n'.join([*lines, 'END LIBRARY', ''])


def lef_rect(box, um):
    return '      RECT ' + ' '.join(map(um, box)) + ' ;'


def lef_pin(net, direction, use, rectangles, um, attributes=(), *, layer='metal1'):
    return [f'  PIN {net}', f'    DIRECTION {direction} ;', f'    USE {use} ;', *attributes, '    PORT',
            f'      LAYER {layer} ;', *(lef_rect(box, um) for box in rectangles), '    END', f'  END {net}']


def mirrored_antenna_areas(cell, pins, inputs, dbu_um):
    metal1 = {net: shapes for net, (layer, shapes) in pins.items() if layer == 'metal1'}
    areas = {net: tuple(area * dbu_um**2 for area in pair)
             for net, pair in cell_lef.antenna_areas(cell, metal1, inputs).items()}
    # Utility logic has signal buses on Metal3, with lower-layer escapes.
    upper_pins = [net for net, (layer, _) in pins.items() if layer != 'metal1']
    if upper_pins:
        areas.update(cell_lef.cdl_antenna_areas(cell.cdl, cell.name, upper_pins))
    return areas


def utility_abstract(cell, inputs):
    """Partition each utility-cell routing layer by the labelled pin components."""
    pins, obstructions = {}, {}
    for layer in ('metal1', 'metal2', 'metal3'):
        entry = inputs.layers[layer]
        gds, purposes = entry['gds_layer'], entry['purposes']
        metal = [rect for rect in cell.rectangles
                 if (rect.layer, rect.datatype) == (gds, purposes['drawing'])]
        labels = [(name, x, y) for number, purpose, name, x, y in cell.labels
                  if (number, purpose) == (gds, purposes['label'])]
        unused = set(metal)
        for pin in cell.pins:
            if (pin.layer, pin.datatype) != (gds, purposes['pin']):
                continue
            names = {name for name, x, y in labels if pin.x1 <= x <= pin.x2 and pin.y1 <= y <= pin.y2}
            if len(names) != 1 or names & pins.keys():
                raise block.Regression(f'{cell.name}: missing or duplicate signal or rail label')
            name = names.pop()
            box = cell_lef.box(pin)
            connected = {rect for rect in metal if cell_lef.intersection(cell_lef.box(rect), box) == box}
            pending = list(connected)
            while pending:
                current = pending.pop()
                neighbors = {rect for rect in metal if cell_lef.touches(current, rect)} - connected
                connected.update(neighbors)
                pending.extend(neighbors)
            if not connected or not connected <= unused:
                raise block.Regression(f'{cell.name}: missing or shorted {layer} for {name}')
            unused -= connected
            pins[name] = layer, tuple(rect for rect in metal if rect in connected)
        obstructions[layer] = [cell_lef.box(rect) for rect in metal if rect in unused]
    if pins.keys() != set(UTILITY_PORTS[cell.name]):
        raise block.Regression(f'{cell.name}: incorrect pin inventory')
    return pins, obstructions


def finite_number(value):
    if type(value) not in (float, int):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def power_grid(plan, inputs, *, strap_pitch_um=DEFAULT_PITCH_UM, cuts_per_intersection=_DEFAULT_CUTS):
    if not finite_number(strap_pitch_um) or strap_pitch_um <= 0:
        raise ValueError('Strap pitch must be positive and finite')
    gate_metal2 = kit_version(inputs.root/'tech') >= (6, 0)
    if cuts_per_intersection is _DEFAULT_CUTS:
        cuts_per_intersection = 3 if gate_metal2 else 1
    if type(cuts_per_intersection) is not int or cuts_per_intersection < 1:
        raise ValueError('Via1 cut count must be a positive integer')
    pitch = Decimal(str(strap_pitch_um)) / plan.dbu_um
    if pitch > plan.width:
        raise ValueError('Strap pitch exceeds the block width')
    if pitch % int(inputs.grid):
        raise ValueError('Strap pitch is off GRID.1')
    pitch = int(pitch)
    cut = int(inputs.rule('VIA1.1'))
    cut_spacing = int(inputs.rule('VIA1.2'))
    enclosure = int(inputs.rule('METAL2.3'))
    cut_pitch = cut + cut_spacing
    cut_array = cut + (cuts_per_intersection - 1) * cut_pitch
    width = max(cut_array + 2 * enclosure, int(inputs.rule('METAL2.1')))
    if gate_metal2 and cuts_per_intersection == 3:
        # Add one manufacturing grid step per side for the 15 µm pitch.
        width += 2 * int(inputs.grid)
    gap = int(max(
        [inputs.rule('METAL2.2')] +
        [inputs.rule_dbu(rule) for rule in inputs.rules
         if rule['kind'] == 'wide_space' and rule['layers'] == ['metal2']
         and width * inputs.dbu_nm > rule['conditions']['width_gt_nm']
         and plan.top * inputs.dbu_nm > rule['conditions']['length_gt_nm']]))
    pair_width = 2 * width + gap
    edge = max(0, int(inputs.rule('METAL1.4')) - enclosure)
    if pitch < pair_width + gap or pitch + pair_width + 2 * edge > plan.width:
        raise ValueError('Strap pitch or cut count does not fit two separated strap pairs')
    if cut > plan.outer_rail or plan.outer_rail % (2 * int(inputs.grid)):
        raise ValueError('Via1 cut does not fit on the outer rail grid')

    straps = []
    for origin in range(edge, plan.width - edge - pair_width + 1, pitch):
        for net, left in (('VDD', origin), ('VSS', origin + width + gap)):
            first = left + (width - cut_array + cut) // 2
            cuts = tuple(first + k * cut_pitch for k in range(cuts_per_intersection))
            straps.append(Strap(net, left, left + width, cuts))
    ys = (plan.outer_rail // 2, plan.height, 2 * plan.height, 3 * plan.height, plan.top - plan.outer_rail // 2)
    return PowerGrid(tuple(straps), strap_pitch_um, cut, ys, cuts_per_intersection)


def resistive_corner(tech=ROOT/'tech'):
    stack = json.loads((tech/'stack.json').read_text(encoding='utf-8'), parse_float=Decimal)
    data = json.loads((tech/'extraction_corners.json').read_text(encoding='utf-8'), parse_float=Decimal)
    high = data['corners']['high']
    metal_scale = number({'value': high['metal_sheet_r_multiplier']}, 'metal sheet R multiplier', positive=True)
    via_scale = number({'value': high['via_r_per_cut_multiplier']}, 'via R multiplier', positive=True)
    layers = {row.get('layer', row.get('via_layer')): row for row in stack['rows']}
    result = {name: scale * number(layers[name][field], name, positive=True)
              for name, field, scale in (('metal1', 'sheet_res_ohm_sq', metal_scale),
                                         ('metal2', 'sheet_res_ohm_sq', metal_scale),
                                         ('via1', 'via_res_ohm', via_scale))}
    if any(not isfinite(value) or float(value) <= 0 for value in result.values()):
        raise ValueError('Resistive corner values must be representable as positive finite numbers')
    return result


def rail_width(plan, index):
    return plan.outer_rail if index in (0, len(RAIL_NETS) - 1) else plan.shared_rail


def mesh(plan, grid, *, cell_ua=DEFAULT_CELL_UA, fault=None):
    """Use one resistor per rail or strap segment and one per physical cut."""
    if not finite_number(cell_ua) or cell_ua <= 0 or not finite_number(2 * cell_ua):
        raise ValueError('Cell current must be positive and finite')
    if fault not in (None, MISSING_STRAPS, OVERLOAD):
        raise ValueError('Unknown electrical control')
    resistance = resistive_corner()
    straps = grid.straps[:2] if fault == MISSING_STRAPS else grid.straps
    rail_xs = [{0, plan.width} for _ in RAIL_NETS]
    segments = []
    loads = []
    stem_x = plan.stem_x

    for row_index, row in enumerate(plan.rows):
        vdd, vss = row_index, row_index + 1
        if RAIL_NETS[vdd] != 'VDD':
            vdd, vss = vss, vdd
        current_ua = 2 * cell_ua if fault == OVERLOAD and vss in (0, len(RAIL_NETS) - 1) else cell_ua
        for entry in row:
            if entry.master == ACTIVE:
                x = entry.x + stem_x
                rail_xs[vdd].add(x)
                rail_xs[vss].add(x)
                loads.append((f'row{vdd}_{x}', f'row{vss}_{x}', current_ua))

    if not loads:
        raise ValueError('Expected at least one active load in the mesh')
    for column, strap in enumerate(straps):
        previous, y = strap.net.lower(), plan.top
        width = strap.right - strap.left
        width_um = float(width * plan.dbu_um)
        for index in reversed(range(len(RAIL_NETS))):
            if RAIL_NETS[index] != strap.net:
                continue
            node = f'strap{column}_{index}'
            ohms = resistance['metal2'] * (y - grid.rail_ys[index]) / width
            segments.append(Segment('metal2', previous, node, float(ohms), width_um=width_um))
            previous, y = node, grid.rail_ys[index]
            for x in strap.cut_xs:
                rail_xs[index].add(x)
                segments.append(Segment('via1', node, f'row{index}_{x}', float(resistance['via1']), index))

    rail_nodes = {}
    for index, xs in enumerate(rail_xs):
        names = {x: f'row{index}_{x}' for x in sorted(xs)}
        rail_nodes[index] = tuple(names.values())
        for a, b in pairwise(names):
            ohms = resistance['metal1'] * (b - a) / rail_width(plan, index)
            segments.append(Segment('metal1', names[a], names[b], float(ohms), index))
    return segments, loads, rail_nodes, resistance


def spice_deck(segments, loads):
    nodes = sorted({node for branch in segments for node in (branch.first, branch.second)})
    lines = ['Mirrored four-row DC power grid', f'Vdd vdd 0 {VDD}', 'Vss vss 0 0']
    lines.extend(f'R{i} {r.first} {r.second} {r.ohms:.17g}' for i, r in enumerate(segments))
    lines.extend(f'I{i} {a} {b} {current:.17g}u' for i, (a, b, current) in enumerate(loads))
    lines.append('.save')
    for start in range(0, len(nodes), 8):
        lines.append('+ ' + ' '.join(f'v({node})' for node in nodes[start:start + 8]))
    lines += ['.control', 'set numdgt=17', 'set wr_singlescale', 'set wr_vecnames', 'op',
              'wrdata voltages.dat all', 'quit', '.endc', '.end', '']
    return '\n'.join(lines), set(nodes)


def read_voltages(raw, expected):
    lines = raw.splitlines()
    if len(lines) != 2:
        raise ValueError('Expected exactly one ngspice operating point')
    scale, *names = lines[0].split()
    values = [float(field) for field in lines[1].split()]
    if (len(names) != len(expected) or set(names) != expected or len(values) != len(names) + 1
            or scale not in expected or not all(map(finite_number, values))):
        raise ValueError('Invalid or incomplete operating-point voltages')
    voltages = dict(zip(names, values[1:], strict=True))
    if values[0] != voltages[scale]:
        raise ValueError('Inconsistent operating-point scale')
    return voltages


def grid_metrics(plan, segments, rail_nodes, voltages):
    expected = {node for branch in segments for node in (branch.first, branch.second)}
    if voltages.keys() != expected or not all(map(finite_number, voltages.values())):
        raise ValueError('Invalid or incomplete operating-point voltages')
    if voltages['vdd'] != VDD or voltages['vss'] != 0:
        raise ValueError('Unexpected operating-point supply voltage')

    currents_ma = [(branch, 1000 * (abs(voltages[branch.first] - voltages[branch.second]) / branch.ohms))
                   for branch in segments]
    if not all(finite_number(current) for _, current in currents_ma):
        raise ValueError('Nonfinite mesh branch current')
    by_width = {}
    for group, indices in (('outer', (0, len(RAIL_NETS) - 1)), ('shared', (1, 2, 3))):
        drop = bounce = 0.0
        for index in indices:
            values = [voltages[node] for node in rail_nodes[index]]
            if RAIL_NETS[index] == 'VDD':
                drop = max(drop, VDD - min(values))
            else:
                bounce = max(bounce, max(values))
        width_um = float(rail_width(plan, indices[0]) * plan.dbu_um)
        currents = [(branch.layer, current) for branch, current in currents_ma if branch.rail_index in indices]
        by_width[group] = dict(
            rail_width_um=width_um, worst_vdd_drop_mv=1000 * drop, worst_vss_bounce_mv=1000 * bounce,
            max_m1_current_density_ma_per_um=max(current for layer, current in currents if layer == 'metal1')
            / width_um,
            max_via1_current_ma=max(current for layer, current in currents if layer == 'via1'))
    metrics = {key: max(group[key] for group in by_width.values()) for key in
               ('worst_vdd_drop_mv', 'worst_vss_bounce_mv', *EM_LIMITS)}
    metrics['total_ir_drop_pct'] = (metrics['worst_vdd_drop_mv'] + metrics['worst_vss_bounce_mv']) / (10 * VDD)
    m2 = [(current, branch.width_um) for branch, current in currents_ma if branch.layer == 'metal2']
    metrics['max_m2_current_ma'] = max(current for current, _ in m2)
    metrics[M2_DENSITY] = max(current / width for current, width in m2)
    return {**metrics, 'rails': by_width}


def grid_limits():
    limits = IR_LIMITS | EM_LIMITS
    if kit_version() >= (6, 0):
        layers = {row.get('layer'): row for row in Inputs().stack}
        t1, t2 = (number(layers[layer]['thickness_nm'], layer, positive=True) for layer in ('metal1', 'metal2'))
        limits[M2_DENSITY] = EM_LIMITS['max_m1_current_density_ma_per_um'] * float(t2 / t1)
    return limits


def limit_violations(metrics, *, limits=None):
    limits = grid_limits() if limits is None else limits
    for key in (*limits, 'worst_vdd_drop_mv', 'worst_vss_bounce_mv'):
        value = metrics.get(key)
        if not finite_number(value) or value < 0:
            raise ValueError(f'Invalid measurement: {key}')
    return [key for key, limit in limits.items() if metrics[key] > limit]


def atomic_json(path, record):
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump(record, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
            os.replace(staged, path)
            sram.sync_directory(path.parent)
        finally:
            staged.unlink(missing_ok=True)


def check_ir_em_grid(directory, plan, grid, *, cell_ua=DEFAULT_CELL_UA, fault=None):
    """Run the pinned solver and publish its numeric verdict for this grid."""
    segments, loads, rail_nodes, resistance = mesh(plan, grid, cell_ua=cell_ua, fault=fault)
    deck, nodes = spice_deck(segments, loads)
    work = directory/'mesh'
    work.mkdir()
    (work/'power-grid.cir').write_text(deck, encoding='utf-8')
    binary = executable('ngspice')
    env = single_thread_env(extra={'LC_ALL': 'C'})
    pin = next(tool['version'] for tool in load_lock(ROOT/'env/tools.lock.json') if tool['name'] == 'ngspice')
    version = subprocess.run([binary, '--version'], capture_output=True, text=True, env=env, check=True, timeout=10)
    if not re.search(rf'\bngspice-{re.escape(pin)}(?![\w.])', version.stdout):
        raise ValueError(f'Expected pinned ngspice {pin}')
    data = work/'voltages.dat'
    try:
        result = subprocess.run([binary, '-n', '-Dno_spinit', '-b', 'power-grid.cir'], cwd=work, env=env,
                                capture_output=True, text=True, timeout=120)
        (work/'ngspice.log').write_text(result.stdout + result.stderr, encoding='utf-8')
        if (result.returncode or re.search(r'\b(?:error|fatal|singular matrix|failed)\b', result.stderr, re.I)
                or re.findall(r'^No\. of Data Rows\s*:\s*(\d+)$', result.stdout, re.M) != ['1']):
            raise block.Regression('ngspice operating point failed; see mesh/ngspice.log')
        voltages = read_voltages(data.read_text(encoding='utf-8'), nodes)
    finally:
        data.unlink(missing_ok=True)
        for waveform in work.glob('*.raw'):
            waveform.unlink(missing_ok=True)
    metrics = grid_metrics(plan, segments, rail_nodes, voltages)
    limits = grid_limits()
    violations = limit_violations(metrics, limits=limits)
    reason = None
    if violations:
        reason = 'ir_drop_exceeded' if violations[0] in IR_LIMITS else 'em_limit_exceeded'
    record = dict(schema=1, corner='high', ngspice_version=pin, passed=not violations, reason=reason,
                  violations=violations, limits=limits, limits_basis='project value',
                  m2_gated=M2_DENSITY in limits, strap_pitch_um=grid.pitch_um,
                  cuts_per_intersection=grid.cuts_per_intersection,
                  strap_pairs=1 if fault == MISSING_STRAPS else len(grid.straps) // 2,
                  vdd_v=VDD, cell_current_ua=cell_ua, fault=fault, load_sites=len(loads),
                  stem_x_nm=float(plan.stem_x * plan.dbu_um * 1000),
                  resistances={layer: float(r) for layer, r in resistance.items()}, **metrics)
    atomic_json(directory/'ir-em-receipt.json', record)
    return record


def draw_straps(db, top, layout, inputs, plan, grid, labels):
    metal2 = top.shapes(layout.layer(*sram.layers(inputs, 'metal2')))
    via1 = top.shapes(layout.layer(*sram.layers(inputs, 'via1')))
    straps = []
    radius = grid.cut_size // 2
    for strap in grid.straps:
        ys = [y for net, y in zip(RAIL_NETS, grid.rail_ys, strict=True) if net == strap.net]
        box = db.Box(strap.left, ys[0] - radius, strap.right, plan.top)
        metal2.insert(box)
        for y in ys:
            for x in strap.cut_xs:
                via1.insert(db.Box(x - radius, y - radius, x + radius, y + radius))
        if len(straps) < 2:
            labels.insert(db.Text(strap.net, strap.cut_xs[0], ys[0]))
        straps.append((strap.net, box))
    bands = [(net, db.Box(0, max(0, index * plan.height - plan.outer_rail),
                         plan.width, min(plan.top, index * plan.height + plan.outer_rail)))
             for index, net in enumerate(RAIL_NETS)]
    return straps, bands


def build_block(directory, inputs, plan, grid, *, fault=None):
    """Stream the placement and the shared power-grid geometry, with a matching CDL."""
    import klayout.db as db

    if fault not in (None, MISSING_TAP, UNFLIPPED):
        raise ValueError('Unknown physical control')
    layout = db.Layout()
    layout.dbu = float(plan.dbu_um)
    top = layout.create_cell(block.BLOCK_NAME)
    labels = top.shapes(layout.layer(*sram.layers(inputs, 'metal1', 'label')))

    masters = {}
    for name, cell in plan.cells.items():
        sram.assert_rails(cell, plan.outer_rail, inputs)
        if cell.height != plan.height:
            raise block.Regression(f'{name}: incorrect row height')
        child = layout.create_cell(name)
        for rect in cell.rectangles:
            child.shapes(layout.layer(rect.layer, rect.datatype)).insert(db.Box(*sram.dimensions(rect)))
        masters[name] = child

    signal_pins = stdcells.topology(ACTIVE)[0][:-2]
    accesses = block.ports_at(plan.cells[ACTIVE], db)
    rows, instances, ports, seams = [], [], [], []
    for row in plan.rows:
        xform_fault = block.UNFLIPPED if fault == UNFLIPPED else None
        transform = block.placement_transform(db, row[0], plan.height, xform_fault)
        flipped = transform.is_mirror()
        seams.append(('VDD', 'VSS') if flipped else ('VSS', 'VDD'))
        placements = []
        for entry in row:
            transform = block.placement_transform(db, entry, plan.height, xform_fault)
            master = entry.master
            if fault == MISSING_TAP and master == TAP and entry.x == plan.macro_edge:
                for filler in block.fill(plan.cells[master].width, plan.cells):
                    top.insert(db.CellInstArray(masters[filler].cell_index(), transform))
                    placements.append(dict(master=filler, x_dbu=transform.disp.x))
                    transform.disp = db.Vector(transform.disp.x + plan.cells[filler].width, transform.disp.y)
                continue
            top.insert(db.CellInstArray(masters[master].cell_index(), transform))
            placements.append(dict(master=master, x_dbu=entry.x))
            if master == ACTIVE:
                index = len(instances)
                nets = [f'{pin}{index}' for pin in signal_pins]
                for pin, net in zip(signal_pins, nets, strict=True):
                    xy = accesses[pin].transformed(transform).center()
                    labels.insert(db.Text(net, xy.x, xy.y))
                ports.extend(nets)
                instances.append(f'X{index} {" ".join(nets)} VDD VSS {master}')
        rows.append(dict(y_dbu=row[0].row * plan.height, orientation='MX' if flipped else 'R0',
                         placements=placements))

    straps, bands = draw_straps(db, top, layout, inputs, plan, grid, labels)
    regions = block.row_regions(db, top, layout, inputs)
    collisions = [index for index, (lower, upper) in enumerate(pairwise(seams), 1) if lower[1] != upper[0]]
    lef = techlef(ROOT/'tech')
    crossing = int(max((box[2] - box[0]) * 1000 / inputs.dbu_nm for _, _, box in rail.via_rectangles(lef)))
    if not collisions:
        block.check_seams(db, regions, plan.width, plan.height, plan.outer_rail, int(inputs.grid), crossing, lef)
        for pair in range(0, len(straps), 2):
            block.check_power(db, regions, dict(straps[pair:pair + 2]), bands)
        expected_cuts = len(straps) // 2 * len(bands) * grid.cuts_per_intersection
        if regions['via1'].count() != expected_cuts:
            raise block.Regression('Incorrect Via1 cut inventory')
    elif fault != UNFLIPPED:
        raise block.Regression(f'Rail polarity collision at seams {collisions}')

    top.flatten(True)
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    options.select_cell(top.cell_index())
    layout.write(str(directory/block.VIEWS[0]), options)
    header = f'.subckt {block.BLOCK_NAME} VDD VSS'
    continuation = ['+ ' + ' '.join(ports[start:start + 12]) for start in range(0, len(ports), 12)]
    cdl = stdcells.cdl(plan.cells[ACTIVE]) + '\n'.join([header, *continuation, *instances, '.ends', ''])
    (directory/block.VIEWS[1]).write_text(cdl, encoding='utf-8')
    record = dict(rail_profile=SITE, rows=rows, dbu_um=float(plan.dbu_um), width_dbu=plan.width,
                  row_height_dbu=plan.height, tap_reach_dbu=plan.reach, outer_rail_dbu=plan.outer_rail,
                  shared_rail_dbu=plan.shared_rail, seam_collisions=collisions,
                  macro_halo_dbu=[plan.macro_edge, 0, plan.width, plan.top],
                  transistors=len(instances) * len(plan.cells[ACTIVE].devices))
    atomic_json(directory/'row-placement.json', record)
    return record


def macro_edge_marker_rows(report, plan):
    """Confirm the native tap-distance markers reach the logic beside the halo."""
    import klayout.rdb as rdb

    database = rdb.ReportDatabase()
    database.load(str(report))
    category = next(category for category in database.each_category() if category.name() == TAP_RULE)
    active_x = max(entry.x for entry in plan.rows[0] if entry.master == ACTIVE)
    active_end = active_x + plan.cells[ACTIVE].width
    rows = set()
    for item in database.each_item_per_category(category.rdb_id()):
        (value,) = item.each_value()
        if not value.is_polygon():
            raise block.Regression('Well tap marker lacks active geometry')
        bounds = value.polygon().bbox().to_itype(float(plan.dbu_um))
        if active_x <= bounds.left <= bounds.right <= active_end:
            rows.add(bounds.bottom // plan.height)
    return sorted(rows)


def physical_controls(directory, inputs, plan, grid, deck, tech, tools, lvs_work, application):
    untapped = directory/MISSING_TAP
    untapped.mkdir()
    build_block(untapped, inputs, plan, grid, fault=MISSING_TAP)
    tap_drc = block.drc_result(untapped, deck, tech, application)
    count = tap_drc['markers'][TAP_RULE]
    if not count or tap_drc['non_density_errors'] != count:
        raise block.Regression(f'Macro-edge control did not isolate {TAP_RULE}')
    affected_rows = macro_edge_marker_rows(untapped/'block.lyrdb', plan)
    if affected_rows != list(range(len(plan.rows))):
        raise block.Regression('Macro-edge tap control did not expose uncovered active beside every row edge')
    seam = directory/UNFLIPPED
    seam.mkdir()
    geometry = build_block(seam, inputs, plan, grid, fault=UNFLIPPED)
    invalid_lvs = block.lvs_result(seam, lvs_work, tools, application)
    if geometry['seam_collisions'] != [1, 2] or invalid_lvs['status'] != 1:
        raise block.Regression('Unflipped control did not expose a rail polarity collision')
    return {
        MISSING_TAP: dict(passed=False, reason=TAP_RULE, markers=count, affected_rows=affected_rows),
        UNFLIPPED: dict(passed=False, reason='rail_polarity_collision', seams=geometry['seam_collisions'],
                        lvs=invalid_lvs),
    }


def run_closure(directory, *, strap_pitch_um=DEFAULT_PITCH_UM, cuts_per_intersection=_DEFAULT_CUTS, cell_ua=DEFAULT_CELL_UA):
    """Run the native gates and their seeded controls in a new output directory."""
    import klayout.db as db

    inputs = Inputs()
    plan = layout_plan(inputs)
    grid = power_grid(plan, inputs, strap_pitch_um=strap_pitch_um, cuts_per_intersection=cuts_per_intersection)
    directory = Path(directory).absolute()
    directory.mkdir()
    (directory/f'{SITE}.lef').write_text(mirrored_lef(plan), encoding='utf-8')
    geometry = build_block(directory, inputs, plan, grid)

    tools = validate_manifest()['tools']
    pin = tools['klayout']['version']
    check_version(db.__version__, pin)
    application = executable('klayout')
    deck, tech = drc.deck(directory/'native')
    lvs_work = lvs.deck(directory/'native').parent
    with patch.dict(os.environ, block.PIN_ENV):
        check_version(drc.invoke([application, '-b', '-v'], 120).stdout, f'KLayout {pin}')
        drc_result = block.drc_result(directory, deck, tech, application)
        if drc_result['status']:
            errors = {key: count for key, count in drc_result['markers'].items() if count}
            raise block.Regression(f'KLayout DRC failed: {errors}')
        lvs_result = block.lvs_result(directory, lvs_work, tools, application)
        if (lvs_result['status'] or lvs_result['rail_short']
                or lvs_result['extracted_mos'] != geometry['transistors']
                or lvs_result['reference_mos'] != geometry['transistors']):
            raise block.Regression(f'KLayout LVS failed: {lvs_result}')
        controls = physical_controls(directory, inputs, plan, grid, deck, tech, tools, lvs_work, application)

    ir_em = check_ir_em_grid(directory, plan, grid, cell_ua=cell_ua)
    # Use the project fixture settings for the planted faults so changing a
    # caller's load or pitch does not change what the controls exercise.
    control_grid = power_grid(plan, inputs, cuts_per_intersection=1)
    for fault, reason in ((MISSING_STRAPS, 'ir_drop_exceeded'), (OVERLOAD, 'em_limit_exceeded')):
        case = directory/fault
        case.mkdir()
        result = check_ir_em_grid(case, plan, control_grid, fault=fault)
        if result['reason'] != reason:
            raise block.Regression(f'{fault} did not expose {reason}')
        if fault == OVERLOAD and (
                result['rails']['outer']['max_m1_current_density_ma_per_um'] <=
                EM_LIMITS['max_m1_current_density_ma_per_um'] or 'max_via1_current_ma' not in result['violations']):
            raise block.Regression('Overload control did not exceed both the outer Metal1 and per-cut Via1 limits')
        controls[fault] = result

    invariant = block.invariance(directory)
    summary = dict(passed=ir_em['passed'], klayout_version=pin, drc=drc_result, lvs=lvs_result, ir_em=ir_em,
                   sram=dict(members=sorted(invariant['baseline']), default_cells=invariant['default_cells']),
                   controls=controls)
    atomic_json(directory/'closure.json', summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--out', required=True, type=Path, help='new output directory')
    parser.add_argument('--strap-pitch-um', type=float, default=DEFAULT_PITCH_UM)
    parser.add_argument('--cuts-per-intersection', type=int, default=_DEFAULT_CUTS)
    parser.add_argument('--cell-current-ua', type=float, default=DEFAULT_CELL_UA)
    args = parser.parse_args(argv)
    try:
        result = run_closure(args.out, strap_pitch_um=args.strap_pitch_um,
                             cuts_per_intersection=args.cuts_per_intersection, cell_ua=args.cell_current_ua)
    except block.Regression as error:
        print(f'Mirrored-row closure failed: {error}', file=sys.stderr)
        return 1
    except (drc.CLIError, lvs.CLIError, ImportError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'Mirrored-row closure refused: {error}', file=sys.stderr)
        return 2
    if not result['passed']:
        print(result['ir_em']['reason'], file=sys.stderr)
        return 1
    print('Mirrored-row closure passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
