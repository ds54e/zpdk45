# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Tier-B recipes on a 5 nm grid and certification of 27 degC BEOL extraction ledgers.

Wire values hold only at 27 degC: no interconnect temperature coefficient is measured (docs/decisions.md).
The collector checks what a receipt records; it repeats no field solve or circuit simulation.
"""
from contextlib import suppress
import gzip
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import sys
from uuid import uuid4
import zlib

import numpy as np

from checks.evidence_schema import validate_receipt
from generators.pex import corners as pex_corners
from tools.strict_io import (DIRECTORY_FLAGS, _open_directory, canonical_json, parse_strict_json, private_parent,
                             require_int, safe_path)


ROOT = Path(__file__).resolve().parents[2]
GRID_NM, EVEN_PITCH_STEP_NM, CALIBRATED_L_NM, WAFER_ORIGIN_MM = 5.0, 10.0, 50.0, (0.0, 0.0)
TEMPERATURE_C = pex_corners.REFERENCE_TEMPERATURE_C
RC_CORNERS = ('low', 'typ', 'high')
PEX_CORNERS = tuple(f'{name}:{TEMPERATURE_C}c' for name in RC_CORNERS)
# The two spellings of each corner, keyed by either. Inside a block of that name both are accepted as rc_corner.
CORNER_LABELS = {key: pair for pair in zip(RC_CORNERS, PEX_CORNERS) for key in pair}
DEVICE_CORNERS = tuple(parse_strict_json((ROOT / 'tech/pvt.json').read_bytes(), 'pvt')['corners'])
# Declared Tier-B ranges (project values). The seed text and the order of the draws define a recipe.
SEED_PREFIX, MAX_SEED = 'v60-tierb-5nm-v2-seed-', 1_000_000
RECIPE_RANGES = dict(
    grid_nm=(GRID_NM,), dl_nm=(0.0,), dw_nm=(-10.0, -5.0, 0.0, 5.0, 10.0, 15.0, 20.0),
    beol_pitch_nm=(130.0, 140.0, 150.0, 160.0), beol_dw_nm=(-5.0, 0.0, 5.0),
    beol_deps=(0.92, 0.96, 1.0, 1.04, 1.08), beol_dh=(0.95, 1.0, 1.05), dvt_sys_mv=(-15.0, -7.5, 0.0, 7.5, 15.0))
RECIPE_KEYS = frozenset((*RECIPE_RANGES, 'seed_idx', 'drawn_l_nm', 'wafer_origin_mm'))
TIERB_LAYERS = ('metal1', 'metal2', 'metal3')
MIN_SOLVED_NM, BATCH_SEEDS, INVERTER_CELL = 50.0, 12, 'INV_X1'
MESH_LIMIT, DOMAIN_LIMIT, EPS_TOLERANCE, PITCH_RATIO_LIMIT = 0.015, 0.005, 1e-6, 0.99
ZERO_SIGMA_LIMIT_PS = 1e-6
PITCH_PROBE_NM = 20.0  # The added spacing of pitch_plus20nm_cc_delta_F_per_m.
# neg_ctrl_pitch_wide_ratio: an extraction producer adds 15 % of the minimum spacing rounded to the grid, but at
# least its floor: 15 nm in the batch (recipes) producer, 20 nm in the metal4 to metal10 producer. A one-recipe
# ledger does not say which producer wrote it, so its probe lies between the two spacings.
BATCH_PROBE_FLOORS_NM, PEX_PROBE_FLOORS_NM = (15.0, 15.0), (15.0, 20.0)
SOLVER_RESIDUAL_LIMIT = 1e-9  # generators.pex.field_solver refuses a larger residual.
# Each extraction producer clips a smaller width or spacing to its floor, so it then solves another wire.
# (floor nm, largest lateral shift of its recipes: nm for one recipe, a fraction of the minimum rule for a batch)
M1M3_PRODUCER, UPPER_PRODUCER, BATCH_PRODUCER = (20.0, 5.0), (40.0, 30.0), (25.0, 0.1)
# The supported recipes: what the extraction producers emit. Convergence is not shown outside this envelope.
SCALE_RANGES = dict(dh_sc=(0.94, 1.06), deps_sc=(0.92, 1.08))
MULTIPLES = dict(w_mult=(1.0, 2.0, 4.0), s_mult=(1.0, 2.0))
SAME_SOLVE_REL = 1e-6  # Covers the rounding of the recorded height and permittivity.
LINEAR_REL = 1e-4  # One dielectric band: at fixed conductors, every capacitance is proportional to the permittivity.
# What the seed producers record for each flavour: (mc_formula, mc_provenance).
FLAVOUR_MODELS = {
    'svt': ('models.mc.local_variation.coefficients_delvto_mulu0_mixc_rff_L50', 'sources/hart-2020-cryo-mismatch.json'),
    'hvt': ('tech_variation_json_hvt_project_value_delvto_mulu0_rff_L50', 'project_value')}
HVT_LIMIT = 'limit.high-threshold-transistors'
RECEIPT_BYTE_CAP = 32 * 1024 * 1024
PEX_CONTROLS = ('eps_2x_linear_scaling', 'corner_c_mult_monotonicity', 'approved_27c_corners_only')
PITCH_CONTROL = 'pitch_coupled_to_pex'
TIERB_CONTROLS = ('off_grid_5nm_refusal', 'uncalibrated_length_55nm_refused', 'zero_variation_sigma_zero',
                  'mulu0_mobility_sensitivity', 'eps_2x_linear_scaling', PITCH_CONTROL)
# What a producer control must have observed to have passed. The pitch control differs by receipt kind.
OBSERVED = {
    'off_grid_5nm_refusal': lambda value: value is True,
    'uncalibrated_length_55nm_refused': lambda value: value is True,
    'zero_variation_sigma_zero': lambda value: 0 <= _finite(value, 'zero-variation sigma') <= ZERO_SIGMA_LIMIT_PS,
    'mulu0_mobility_sensitivity': lambda value: _finite(value, 'mobility delay change') > 0,
    'eps_2x_linear_scaling': lambda value: abs(_finite(value, 'eps 2x ratio') - 2.0) <= EPS_TOLERANCE,
    'corner_c_mult_monotonicity': lambda value: value is True,
    'approved_27c_corners_only': lambda value: type(value) is int and value == len(PEX_CORNERS),
    'all_12_seeds_passed_inner_controls': lambda value: type(value) is int and value == BATCH_SEEDS,
}
# Record fields and metric names that declare a kind of receipt. A receipt must declare exactly one.
KIND_MARKERS = {
    'extraction': ({'rows'}, {'n_tasks', 'n_layers'}),
    'batch': ({'seeds'}, {'n_seeds', 'n_passed'}),
    'single': ({'beol_rows', 'beol_m1m3', 'cell_rows', 'anchor_cells', 'recipe_sha256'}, {'n_anchor_cells'}),
}
# Names of temperature coefficients (tc, tc1, tc2r, tcr, tempco) and of temperature values.
TCR_NAME = re.compile(r'(?:^|_)tc[12]?r?(?:_|$)|tcr|temp\w*_?coef|tempco', re.IGNORECASE)
TEMPERATURE_NAME = re.compile(r'temp(?:erature)?_?c$', re.IGNORECASE)
# Seed metrics that repeat what a control observed.
CONTROL_METRICS = (('zero_variation_sigma_zero', 'zero_var_sigma_ps'),
                   ('mulu0_mobility_sensitivity', 'mulu0_0p85_delta_ps'),
                   ('eps_2x_linear_scaling', 'eps_2x_ratio'), (PITCH_CONTROL, 'pitch_plus20nm_cc_delta_F_per_m'))
# Minimum width and spacing of metal1 to metal10 in nm, and the metal stack, from the project data.
_RULE_NM = {r['id']: r['value'] for r in parse_strict_json((ROOT / 'tech/rules.json').read_bytes(), 'rules')['rules']}
MIN_METAL_RULES = {f'metal{n}': (float(_RULE_NM[f'METAL{n}.1']), float(_RULE_NM[f'METAL{n}.2'])) for n in range(1, 11)}
_STACK = {r['layer']: r for r in parse_strict_json((ROOT / 'generators/pex/rules.json').read_bytes(), 'stack')['rows']
          if r['layer'] in MIN_METAL_RULES}
SHEET_OHM_SQ = {layer: float(row['sheet_res_ohm_sq']['value']) for layer, row in _STACK.items()}
# (thickness nm, bottom height nm, relative permittivity)
STACK_SECTION = {layer: tuple(float(row[name]['value']) for name in ('thickness_nm', 'bottom_nm', 'intra_level_eps_r'))
                 for layer, row in _STACK.items()}


class EvidenceError(ValueError):
    """A readable receipt failed certification. Unreadable input raises OSError or a plain ValueError."""


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _finite(value, label):
    # The magnitude test also refuses NaN, infinity and integers too large for a float.
    _require(type(value) in (int, float) and abs(value) <= sys.float_info.max, f'{label}: expected a finite number')
    return float(value)


def load_multipliers():
    """Return {corner: (capacitance factor, sheet resistance factor)} from the approved table."""
    table = pex_corners.parse_corners((ROOT / 'tech' / pex_corners.FILENAME).read_bytes(), pex_corners.FILENAME)
    return {name: (float(table[name].interconnect_c_multiplier), float(table[name].metal_sheet_r_multiplier))
            for name in RC_CORNERS}


def is_on_5nm_grid(value_nm):
    """Exact test without a tolerance: integer remainder, or fmod, which does not round."""
    if type(value_nm) is int:
        return value_nm % int(GRID_NM) == 0
    return type(value_nm) is float and math.isfinite(value_nm) and math.fmod(value_nm, GRID_NM) == 0


def generate_tierb_recipe(seed_idx):
    """Return the recipe of one seed. The same seed always gives the same recipe."""
    require_int(seed_idx, 'seed_idx', minimum=1, maximum=MAX_SEED)
    digest = hashlib.sha256(f'{SEED_PREFIX}{seed_idx:02d}'.encode()).hexdigest()
    rng = np.random.default_rng(int(digest[:8], 16))
    return dict(
        seed_idx=seed_idx, grid_nm=GRID_NM, dl_nm=0.0, drawn_l_nm=CALIBRATED_L_NM,
        dw_nm=float(int(rng.integers(-2, 5)) * 5), beol_pitch_nm=float(140 + int(rng.integers(-1, 3)) * 10),
        beol_dw_nm=float(int(rng.integers(-1, 2)) * 5), wafer_origin_mm=list(WAFER_ORIGIN_MM),
        **{name: float(rng.choice(RECIPE_RANGES[name])) for name in ('beol_deps', 'beol_dh', 'dvt_sys_mv')})


def validate_tierb_recipe(recipe, *, harvested=False):
    """Raise ValueError unless every value is on grid and in range. A harvested recipe may omit the wafer origin."""
    _require(type(recipe) is dict, 'recipe: expected an object')
    optional = {'wafer_origin_mm'} if harvested else set()
    missing, extra = RECIPE_KEYS - optional - recipe.keys(), recipe.keys() - RECIPE_KEYS
    _require(not missing and not extra, f'recipe: missing {sorted(missing)}, unknown {sorted(extra)}')
    require_int(recipe['seed_idx'], 'seed_idx', minimum=1, maximum=MAX_SEED)
    for name in ('dl_nm', 'dw_nm', 'beol_pitch_nm', 'beol_dw_nm'):
        _finite(recipe[name], name)
        _require(is_on_5nm_grid(recipe[name]), f'{name}={recipe[name]!r} is off the 5 nm grid')
    _require(recipe['beol_pitch_nm'] % EVEN_PITCH_STEP_NM == 0, 'beol_pitch_nm must be a multiple of 10 nm')
    _require(_finite(recipe['drawn_l_nm'], 'drawn_l_nm') == CALIBRATED_L_NM,
             f'drawn_l_nm={recipe["drawn_l_nm"]} is not calibrated; only {CALIBRATED_L_NM} nm is')
    for name, allowed in RECIPE_RANGES.items():
        _require(_finite(recipe[name], name) in allowed, f'{name}={recipe[name]} is outside the declared range')
    origin = recipe.get('wafer_origin_mm', WAFER_ORIGIN_MM)
    _require(type(origin) in (list, tuple) and tuple(_finite(v, 'wafer_origin_mm') for v in origin) == WAFER_ORIGIN_MM,
             'wafer_origin_mm must be [0.0, 0.0]')


def refuse_extrapolation(value):
    """Refuse temperature coefficients, other temperatures or corners and retained data anywhere in a record."""
    pending = [(value, PEX_CORNERS)]
    while pending:
        item, labels = pending.pop()
        if isinstance(item, list):
            pending.extend((child, labels) for child in item)
        if not isinstance(item, dict):
            continue
        for key, child in item.items():
            _require(not TCR_NAME.search(key), f'Uncalibrated interconnect TCR field {key!r}')
            _require(not TEMPERATURE_NAME.search(key) or child == TEMPERATURE_C,
                     f'Uncalibrated {key}={child}: only {TEMPERATURE_C} degC is calibrated')
            _require(key != 'rc_corner' or child in labels,
                     f'rc_corner={child!r} is not an approved {TEMPERATURE_C} degC corner here')
            if key in ('waveform_bytes_retained', 'persisted_variant_tree_bytes'):
                _require(type(child) is int and child == 0, f'{key} must be 0, not {child!r}')
            pending.append((child, CORNER_LABELS.get(key, labels)))


def _check_capacitances(blocks, multipliers):
    for corner, block in blocks.items():
        c_self, c_coup = (_finite(block[name], f'{corner}.{name}') for name in ('c_self', 'c_coup'))
        _require(c_self > c_coup > 0, f'{corner}: expected c_self > c_coup > 0')
        _require(math.isclose(block.get('c_gnd', c_self - c_coup), c_self - c_coup, rel_tol=1e-9), f'{corner}: c_gnd')
        _require(0 <= _finite(block.get('res', 0.0), 'res') <= SOLVER_RESIDUAL_LIMIT, f'{corner}: solver residual')
    _require(blocks['low']['c_self'] < blocks['typ']['c_self'] < blocks['high']['c_self'],
             'Corner capacitance is not monotonic: expected low < typ < high')
    for corner, block in blocks.items():
        for name in ('c_self', 'c_coup'):
            _require(math.isclose(block[name], blocks['typ'][name] * multipliers[corner][0], rel_tol=1e-9),
                     f'{corner}.{name} differs from the approved capacitance multiplier')


def _check_labels(corner, block, multipliers):
    """A corner block may record its factors. Each must match the approved table."""
    for names, factor in zip((('c_mult', 'cap_corner_mult'), ('r_mult', 'r_corner_mult')), multipliers[corner]):
        for name in names:
            _require(name not in block or _finite(block[name], name) == factor,
                     f'{corner}.{name} differs from the approved table')


def _check_resistance(layer, corner, entry, row, width_key, multipliers):
    """Each recorded resistance must follow the approved sheet value, corner factor and conductor width."""
    sheet = SHEET_OHM_SQ[layer] * multipliers[corner][1]
    if 'r_sq_ohm' in entry:
        _require(abs(_finite(entry['r_sq_ohm'], 'r_sq_ohm') - sheet) <= 1e-6,
                 f'{layer} {corner}: sheet resistance differs from the approved {TEMPERATURE_C} degC value')
    if 'r_per_um_ohm' in entry:
        per_um = _finite(entry['r_per_um_ohm'], 'r_per_um_ohm')
        _require(abs(per_um - sheet * 1000.0 / row[width_key]) <= 1e-6,
                 f'{layer} {corner}: resistance per length differs from the width')


def _check_eps(ratio):
    _require(OBSERVED['eps_2x_linear_scaling'](ratio), f'eps 2x ratio {ratio} is not linear')


def _check_pitch_ratio(ratio):
    _require(0 < _finite(ratio, 'pitch ratio') < PITCH_RATIO_LIMIT,
             f'{PITCH_CONTROL}: wide/nominal coupling {ratio} is not below {PITCH_RATIO_LIMIT}')


def _check_pex_row(row, multipliers):
    layer = row['layer']
    _require(layer in MIN_METAL_RULES, f'Unknown BEOL layer {layer!r}')
    refuse_extrapolation(row)
    geometry = [name for name in ('var_w_nm', 'var_s_nm', 'var_pitch_nm') if name in row]
    _require(len(geometry) in (0, 3), f'{layer}: width, spacing and pitch must be recorded together')
    for name in geometry:
        _require(_finite(row[name], name) > 0 and is_on_5nm_grid(row[name]), f'{layer}: {name} is off the 5 nm grid')
    _require(not geometry or row['var_w_nm'] + row['var_s_nm'] == row['var_pitch_nm'],
             f'{layer}: pitch is decoupled from width + spacing')
    for name, mult, minimum in zip(('nom_w_nm', 'nom_s_nm'), ('w_mult', 's_mult'), MIN_METAL_RULES[layer]):
        for key in (name, mult):
            _require(key not in row or _finite(row[key], key) > 0, f'{layer}: {key} must be positive')
        _require(name not in row or row[name] == row[mult] * minimum, f'{layer}: {name} differs from metal rules')
    # The field solver takes only positive finite values. No recipe changes the thickness.
    for name in ('thickness_nm', 'var_bottom_nm', 'var_eps_r'):
        _require(name not in row or _finite(row[name], name) > 0, f'{layer}: {name} must be positive')
    thickness = STACK_SECTION[layer][0]
    _require(row.get('thickness_nm', thickness) == thickness, f'{layer}: thickness_nm differs from the metal stack')
    by_corner = row['by_corner']
    _require(set(by_corner) == set(PEX_CORNERS), f'{layer}: corners must be exactly {", ".join(PEX_CORNERS)}')
    entries = dict(zip(RC_CORNERS, (by_corner[key] for key in PEX_CORNERS)))
    for corner, entry in entries.items():
        _check_labels(corner, entry, multipliers)
        _require(entry['temperature_c'] == TEMPERATURE_C, f'{layer}: only {TEMPERATURE_C} degC is calibrated')
        _require('r_sq_ohm' in entry, f'{layer} {corner}: sheet resistance is not recorded')
        _check_resistance(layer, corner, entry, row, 'var_w_nm', multipliers)
    for block in ('variant', 'nom'):
        recorded = [block in entry for entry in entries.values()]
        if block == 'variant' or any(recorded):
            _require(all(recorded), f'{layer}: all three corners must record {block}')
            _check_capacitances({corner: entry[block] for corner, entry in entries.items()}, multipliers)
    for name, block in (('nom_typ', 'nom'), ('variant_typ', 'variant')):  # A second copy of the typical solve.
        if name in row:
            for key in ('c_self', 'c_coup'):
                _require(math.isclose(_finite(row[name][key], key), entries['typ'][block][key], rel_tol=1e-9),
                         f'{layer}: {name}.{key} differs from the typ corner')
            copy, solved = row[name], entries['typ'][block]
            if 'c_gnd' in copy or 'c_gnd' in solved:  # Required here when the typ corner records it.
                c_gnd = _finite(copy['c_gnd'], f'{name}.c_gnd')
                for expected in (copy['c_self'] - copy['c_coup'], solved.get('c_gnd', c_gnd)):
                    _require(c_gnd > 0 and math.isclose(c_gnd, expected, rel_tol=1e-9),
                             f'{layer}: {name}.c_gnd differs from c_self - c_coup or the typ corner')
            residual = _finite(row[name].get('res', 0.0), 'res')
            _require(0 <= residual <= SOLVER_RESIDUAL_LIMIT, f'{layer}: {name} solver residual')
    if row.get('conv') is not None:
        limits = dict(mesh_self_rel=MESH_LIMIT, mesh_coup_rel=MESH_LIMIT, dom_self_rel=DOMAIN_LIMIT)
        if 'dom_coup_rel' in row['conv']:  # Older rows record the domain error of the self capacitance only.
            limits['dom_coup_rel'] = DOMAIN_LIMIT
        for name, limit in limits.items():
            _require(0 <= _finite(row['conv'][name], name) <= limit, f'{layer}: {name} exceeds {limit}')
    for name, check in (('neg_ctrl_2x_eps', _check_eps), ('neg_ctrl_pitch_wide_ratio', _check_pitch_ratio)):
        if row.get(name) is not None:
            check(row[name])


def _validate_beol_pex_rows(rows, multipliers):
    _require(type(rows) is list and rows, 'rows: expected a nonempty list')
    for row in rows:
        _check_pex_row(row, multipliers)
    return {row['layer'] for row in rows}


def validate_beol_pex_rows(rows):
    """Validate every extraction row against the approved multipliers and return the set of layers covered."""
    return _validate_beol_pex_rows(rows, load_multipliers())


def reference_pex_row(layer):
    """A synthetic minimum-geometry row with placeholder capacitances, for self-tests only."""
    width, space = MIN_METAL_RULES[layer]
    by_corner = {key: {'temperature_c': float(TEMPERATURE_C), 'r_sq_ohm': round(SHEET_OHM_SQ[layer] * r_mult, 6),
                       'variant': {'c_self': 2e-10 * c_mult, 'c_coup': 1e-10 * c_mult}}
                 for key, (c_mult, r_mult) in zip(PEX_CORNERS, load_multipliers().values())}
    return {'layer': layer, 'var_w_nm': width, 'var_s_nm': space, 'var_pitch_nm': width + space, 'by_corner': by_corner}


def _check_spacing(solved, conductors, low_nm, high_nm, value):
    """Coupling per permittivity falls with the spacing at equal layer, width, thickness and height.

    Every solve and probe of every receipt kind shares this one table. The value belongs to one spacing from low_nm
    to high_nm. Ranges that do not overlap must be in order.
    """
    points = solved.setdefault(('spacing', *conductors), set())
    fits = all((high_nm >= low or value > other) and (high >= low_nm or other > value) for low, high, other in points)
    _require(fits, f'{conductors[0]}: coupling does not fall with the spacing')
    points.add((low_nm, high_nm, value))


def _check_ends(solved, wire, floor=-math.inf, ceiling=math.inf):
    """Order the couplings per permittivity that meet at one spacing of wire (layer, width, spacing, thickness, height).

    A floor was found at this spacing or a wider one, a ceiling at this spacing or a narrower one, and a solve is
    both. No floor may exceed a ceiling by more than the bound for a rounded ratio.
    """
    key = ('ends', *wire)
    low, high = solved.get(key, (floor, ceiling))
    solved[key] = low, high = max(low, floor), min(high, ceiling)
    _require(low <= high * (1 + LINEAR_REL), f'{wire[0]}: coupling does not fall with the spacing')


def _check_candidates(solved):
    """A one-recipe probe is at one of two adjacent grid spacings. Where both have a solve, it must agree with one.

    Run after the last receipt, so the file order does not matter.
    """
    for *wires, value in solved.get('probes', ()):
        found = [solved.get((*wire, 'c_coup')) for wire in wires]  # (lowest, highest) per permittivity, or None.
        if all(found) and not any(math.isclose(value, end, rel_tol=LINEAR_REL) for pair in found for end in pair):
            raise EvidenceError(f'{wires[0][0]}: coupling agrees with neither candidate spacing')


def _check_pitch_probe(solved, layer, w_nm, s_nm, dh_sc, deps_sc, coupling, ratio, floors):
    """Hold the widened probe of one extraction solve, if recorded, to the other solves and the spacing order.

    One wire must also record one pitch ratio. The permittivity cancels in the ratio, so it is not in that key.
    floors are those of the producers that may have written the ratio. Where they give one spacing, the probe is a
    solve there and must agree with every solve of that wire. Otherwise it is bounded by what meets its two ends,
    and _check_candidates holds it to one of them when both have a solve.
    """
    thickness, bottom, eps = STACK_SECTION[layer]
    bottom, per_eps = round(bottom * dh_sc, 3), coupling / round(eps * deps_sc, 6)
    conductors = (layer, w_nm, thickness, bottom)
    if ratio is None:
        return
    key = ('ratio', *conductors, s_nm)
    low, high = solved.get(key, (ratio, ratio))
    solved[key] = low, high = min(low, ratio), max(high, ratio)
    _require(math.isclose(low, high, rel_tol=LINEAR_REL), f'{layer}: one wire records different pitch ratios')
    step = round(0.15 * MIN_METAL_RULES[layer][1] / GRID_NM) * GRID_NM
    low_nm, high_nm = (s_nm + max(floor, step) for floor in floors)
    if low_nm == high_nm:  # The spacing order skips equal spacings, so compare the two values themselves.
        _check_same_solve(solved, layer, w_nm, low_nm, dh_sc, deps_sc, {'c_coup': coupling * ratio}, from_ratio=True)
    else:
        low_end, high_end = ((layer, w_nm, end, thickness, bottom) for end in (low_nm, high_nm))
        _check_ends(solved, low_end, floor=per_eps * ratio)
        _check_ends(solved, high_end, ceiling=per_eps * ratio)
        solved.setdefault('probes', []).append((low_end, high_end, per_eps * ratio))
    _check_spacing(solved, conductors, low_nm, high_nm, per_eps * ratio)


def _check_same_solve(solved, layer, w_nm, s_nm, dh_sc, deps_sc, block, from_ratio=False):
    """Compare one typical solve with every earlier one on the same conductors, from any kind of receipt.

    Its coupling also joins the spacing order.
    Capacitance per relative permittivity depends on the conductors alone. Equal solver inputs meet the tighter
    bound too. Each key keeps its lowest and highest value, so every pair of solves meets the bound in any order.
    A block without c_self records the coupling only. from_ratio marks a coupling rebuilt from a ratio that the
    producer rounded to 6 decimals; it is too coarse for the tighter bound.
    """
    thickness, bottom, eps = STACK_SECTION[layer]
    conductors = (layer, w_nm, s_nm, thickness, round(bottom * dh_sc, 3))
    eps = round(eps * deps_sc, 6)
    values = {'c_coup': block['c_coup']}
    if 'c_self' in block:
        values = {'c_self': block['c_self'], **values, 'c_gnd': block['c_self'] - block['c_coup']}
    for name, value in values.items():
        value /= eps
        same = [((*conductors, name, eps), SAME_SOLVE_REL, 'identical solver inputs record different capacitances')]
        linear = 'capacitance does not scale with the permittivity at equal conductors'
        for key, limit, fault in (  # A difference (c_gnd) or a rounded value meets the wider bound only.
                *(same if name != 'c_gnd' and not from_ratio else ()),
                ((*conductors, name), LINEAR_REL, linear)):
            low, high = solved.get(key, (value, value))
            solved[key] = low, high = min(low, value), max(high, value)
            _require(math.isclose(low, high, rel_tol=limit), f'{layer}: {fault}')
    per_eps = block['c_coup'] / eps
    _check_ends(solved, conductors, per_eps, per_eps)
    _check_spacing(solved, (layer, w_nm, thickness, conductors[-1]), s_nm, s_nm, per_eps)


def _check_tierb_rows(rows, recipe, multipliers, solved):
    """The solved geometry of metal1 to metal3 must follow the recipe pitch."""
    _require(sorted(row['layer'] for row in rows) == list(TIERB_LAYERS), 'Tier-B rows must be metal1 to metal3')
    for row in rows:
        layer = row['layer']
        width, pitch = max(MIN_SOLVED_NM, MIN_METAL_RULES[layer][0] + recipe['beol_dw_nm']), recipe['beol_pitch_nm']
        _require((row['w_nm'], row['s_nm'], row['pitch_nm']) == (width, pitch - width, pitch),
                 f'{layer}: solved geometry is decoupled from the recipe pitch')
        by_corner = row['by_corner']
        _require(set(by_corner) in (set(RC_CORNERS), set(PEX_CORNERS)), f'{layer}: unapproved corner set')
        blocks = {key.split(':')[0]: block for key, block in by_corner.items()}
        for corner, block in blocks.items():
            _check_labels(corner, block, multipliers)
            _check_resistance(layer, corner, block, row, 'w_nm', multipliers)  # Capacitance-only seeds record none.
        _check_capacitances(blocks, multipliers)
        _check_same_solve(solved, layer, width, pitch - width, recipe['beol_dh'], recipe['beol_deps'], blocks['typ'])
        # Metal1 must record both measurements. Another layer is held to the same bounds for each one it records.
        if layer == 'metal1' or row.get('eps_2x_ratio') is not None:
            _check_eps(row['eps_2x_ratio'])
        if layer == 'metal1' or row.get('pitch_plus20nm_cc_delta_F_per_m') is not None:
            # The row records how much coupling a 20 nm wider spacing removes from the nominal (typical) value.
            delta, nominal = _finite(row['pitch_plus20nm_cc_delta_F_per_m'], 'pitch delta'), blocks['typ']['c_coup']
            _check_pitch_ratio(1.0 - delta / nominal)
            # The producer solves the same wire again with that spacing, so the wider coupling is a solve too.
            _check_same_solve(solved, layer, width, pitch - width + PITCH_PROBE_NM, recipe['beol_dh'],
                              recipe['beol_deps'], {'c_coup': nominal - delta})


def _check_controls(controls, required, pitch=None):
    """Every required control is present, and each known observation supports its pass."""
    found = {control['control_id']: control for control in controls}
    _require(len(found) == len(controls) and set(required) <= found.keys(),
             f'Negative controls are missing or repeated; required {sorted(required)}')
    failed = sorted(name for name, control in found.items() if control['passed'] is not True)
    _require(not failed, f'Negative controls did not pass: {failed}')
    for name, control in found.items():
        holds = pitch if name == PITCH_CONTROL else OBSERVED.get(name)
        _require(holds is None or holds(control['observed']),
                 f'{name}: observed {control["observed"]!r} contradicts a pass')
    return found


def _digests(record):
    body = canonical_json({key: value for key, value in record.items() if key != 'sha256'})
    # Producers hash the canonical form with or without its final newline.
    return {hashlib.sha256(text).hexdigest() for text in (body, body[:-1])}


def _producer_id(flavour, seed_idx, corner):
    """The case_id under which the seed producer seals one stand-alone seed."""
    return f'v60-tierb-5nm-v2-{flavour}-s{seed_idx:02d}-{corner}'


def _source_record(entry, batch, rows, cells):
    """Rebuild the stand-alone seed record that the batch producer sealed before it copied only some fields."""
    recipe, flavour, corner = entry['recipe'], batch['vt_flavor'], batch['corner']
    seed, svt = f's{recipe["seed_idx"]:02d}', flavour == 'svt'
    formula, provenance = FLAVOUR_MODELS[flavour]
    return dict(
        schema_version=1, case_id=_producer_id(flavour, recipe['seed_idx'], corner), domain='digital',
        verdict=entry['verdict'], metrics=entry['metrics'], negative_controls=entry['negative_controls'],
        summary=(f'v6.0 Tier-B Z-Variant 5.0nm even-grid seed {seed} ({flavour.upper()}@{corner}, L=50nm calibrated, '
                 f'beol_pitch={int(recipe["beol_pitch_nm"])}nm live, dW={int(recipe["dw_nm"])}nm): '
                 '8 anchor cells canonical MC + M1-M3 2D FV RC.'),
        limit_ids=([] if svt else [HVT_LIMIT])
        + ['limit.liberty-characterization', 'limit.parasitic-extraction'],
        levers=[], indistinguishable_candidates=[], next_best_probe=None, consumer_gate='v6.0 view-audit & Tier-B gate',
        mc_formula=formula, mc_provenance=provenance,
        recipe=recipe, recipe_sha256=hashlib.sha256(canonical_json(recipe)[:-1]).hexdigest(), vt_flavor=flavour,
        corner=corner, archive_sha=batch.get('archive_sha'), anchor_cells=cells, beol_m1m3=rows)


def _aliased(entry, first, second):
    """Return the rows stored under either name. Two stored copies must be identical."""
    stored = [entry[name] for name in (first, second) if entry.get(name) is not None]
    _require(len(stored) < 2 or canonical_json(stored[0]) == canonical_json(stored[1]), f'{first} and {second} differ')
    return stored[0] if stored else None


def _check_seed(entry, batch, multipliers, solved):
    """Validate one seed and return (recipe, whether its physics rows are present). batch is None for one seed."""
    recipe = entry['recipe']
    validate_tierb_recipe(recipe, harvested=True)
    _require({**recipe, 'wafer_origin_mm': list(WAFER_ORIGIN_MM)} == generate_tierb_recipe(recipe['seed_idx']),
             f'Seed {recipe["seed_idx"]}: recipe is not reproducible from its seed')
    if batch:  # The receipt schema reaches only the outer fields, so apply it to the inner ones too.
        validate_receipt(dict(batch, metrics=entry['metrics'], negative_controls=entry['negative_controls']))
    count = entry['metrics'].get('n_anchor_cells', 0)
    _require(isinstance(count, int) and not isinstance(count, bool), 'n_anchor_cells must be an integer')
    controls = _check_controls(entry['negative_controls'], TIERB_CONTROLS,
                               lambda delta: _finite(delta, PITCH_CONTROL) > 0)
    _require(entry['metrics']['waveform_bytes_retained'] == 0, 'waveform_bytes_retained must be 0')
    for control, name in CONTROL_METRICS:
        observed = controls[control]['observed']
        _require(entry['metrics'].get(name, observed) == observed, f'metrics.{name} differs from its control')
    rows, cells = _aliased(entry, 'beol_rows', 'beol_m1m3'), _aliased(entry, 'cell_rows', 'anchor_cells')
    if rows is None and cells is None:
        return recipe, False  # An inner digest may cover the absent rows, so it is not checked.
    _require(rows and cells, f'Seed {recipe["seed_idx"]}: BEOL rows and cell rows must be recorded together')
    _check_tierb_rows(rows, recipe, multipliers, solved)
    names = [cell['cell'] for cell in cells]  # A repeated row would stand in for a cell that was not measured.
    _require(all(type(name) is str and name for name in names) and len(set(names)) == len(names),
             f'Seed {recipe["seed_idx"]}: every cell row must name a different cell')
    _require(len(cells) == entry['metrics']['n_anchor_cells'], 'Cell row count differs from n_anchor_cells')
    inverters = [cell for cell in cells if cell['cell'] == INVERTER_CELL]
    _require(len(inverters) == 1, f'Seed {recipe["seed_idx"]}: expected one {INVERTER_CELL} row')
    for cell in cells:
        _require(cell['drawn_l_nm'] == CALIBRATED_L_NM, f'{cell["cell"]}: drawn_l_nm is not calibrated')
        _require(type(cell['n_samples']) is int and cell['n_samples'] >= 2, f'{cell["cell"]}: n_samples is below 2')
        _require(min(_finite(cell[k], k) for k in ('delay_mean_ps', 'delay_sigma_ps')) > 0, 'Delay is not positive')
        _require(all(_finite(cell[k], k) > 0 for k in ('slew_mean_ps', 'slew_sigma_ps') if k in cell),
                 'Slew is not positive')
        # The inverter must record both control measurements. Any cell that records one is held to its limit.
        for name, control in (('zero_sig', 'zero_variation_sigma_zero'), ('dmu_ps', 'mulu0_mobility_sensitivity')):
            if cell is inverters[0] or cell.get(name) is not None:
                _require(OBSERVED[control](cell.get(name)), f'{cell["cell"]}: {name} fails {control}')
    inverter, metal1 = inverters[0], next(row for row in rows if row['layer'] == 'metal1')
    for control, value, source in (  # Each observation is its row value, at the producer's rounding.
            ('zero_variation_sigma_zero', round(inverter['zero_sig'], 8), 'inverter'),
            ('mulu0_mobility_sensitivity', round(inverter['dmu_ps'], 4), 'inverter'),
            ('eps_2x_linear_scaling', round(metal1['eps_2x_ratio'], 8), 'metal1'),
            (PITCH_CONTROL, metal1['pitch_plus20nm_cc_delta_F_per_m'], 'metal1')):
        _require(controls[control]['observed'] == value, f'{control}: observation differs from the {source} row')
    for name, value in (('inv_delay_mean_ps', inverter['delay_mean_ps']), ('n_beol_layers', len(rows)),
                        ('inv_delay_sigma_ps', inverter['delay_sigma_ps'])):
        _require(entry['metrics'].get(name, value) == value, f'metrics.{name} differs from the rows')
    if batch and 'sha256' in entry:  # Sealed either as stored, or as the stand-alone record it was cut from.
        _require(entry['sha256'] in _digests(entry) | _digests(_source_record(entry, batch, rows, cells)),
                 f'Seed {recipe["seed_idx"]}: embedded sha256 does not match the seed')
    return recipe, True


def _check_pex_recipes(record, rows, geometry, solved):
    """Check the declared recipes and solve identities; each recorded solver input must follow its recipe.

    One ledger shifts every row by the same nm (recipe); a batch shifts by a fraction of the minimum rule,
    rounded to the grid (recipes, chosen by recipe_id). Height and permittivity are rounded to 3 and 6 decimals.
    Every declared recipe must solve each (layer, w_mult, s_mult) of the ledger exactly once. Recipes and
    multiples stay inside what the producers emit, also where the rows do not record the solved geometry.
    Only a batch over all ten layers, with the solved geometry on every row, may omit the nominal solve.
    """
    batched = 'recipes' in record
    _require(batched != ('recipe' in record), 'An extraction ledger needs exactly one of recipe and recipes')
    declared = record['recipes'] if batched else [record['recipe']]
    by_id = {entry['recipe_id'] if batched else None: entry for entry in declared}
    _require(len(by_id) == len(declared), 'Repeated recipe_id')
    _require(record['metrics'].get('n_recipes', len(declared)) == len(declared), 'Recipe count differs from n_recipes')
    shifts, section, layers = {}, {}, {row['layer'] for row in rows}
    floor, widest = BATCH_PRODUCER if batched else M1M3_PRODUCER if layers <= set(TIERB_LAYERS) else UPPER_PRODUCER
    for recipe_id, recipe in by_id.items():  # The physical domain holds whether or not rows record geometry.
        for name, (low, high) in SCALE_RANGES.items():
            _require(low <= _finite(recipe[name], name) <= high, f'recipe: {name} is outside {low} to {high}')
        for layer in layers:
            _, bottom, eps = STACK_SECTION[layer]
            section[recipe_id, layer] = round(bottom * recipe['dh_sc'], 3), round(eps * recipe['deps_sc'], 6)
        for index, key in enumerate(('dw', 'ds')):
            name = f'{key}_frac' if batched else f'{key}_nm'
            value = _finite(recipe[name], name)
            _require(value <= widest, f'recipe: {name} exceeds the largest producer shift {widest}')
            _require(batched or is_on_5nm_grid(recipe[name]), f'recipe: {name} is off the 5 nm grid')
            for layer in layers:
                minimum = MIN_METAL_RULES[layer][index]
                shift = round(minimum * value / GRID_NM) * GRID_NM if batched else value
                _require(minimum + shift > 0, f'{layer}: recipe {name} leaves no positive width or spacing')
                shifts[recipe_id, layer, key] = shift
    variant_only = batched and geometry and len(layers) == len(MIN_METAL_RULES)
    solves = set()
    for row in rows:
        layer, recipe_id = row['layer'], row['recipe_id'] if batched else None
        solve = (recipe_id, layer, row['w_mult'], row['s_mult'])
        _require(solve not in solves, f'Repeated solve (recipe_id, layer, w_mult, s_mult) = {solve}')
        solves.add(solve)
        sizes, nominal = [], []
        for name, mult, minimum, key in zip(('var_w_nm', 'var_s_nm'), ('w_mult', 's_mult'), MIN_METAL_RULES[layer],
                                            ('dw', 'ds')):
            _require(_finite(row[mult], mult) in MULTIPLES[mult], f'{layer}: {mult} must be one of {MULTIPLES[mult]}')
            size = row[mult] * minimum + shifts[recipe_id, layer, key]
            _require(size >= floor and is_on_5nm_grid(size),
                     f'{layer}: {mult} and the recipe give no positive 5 nm size of at least {floor} nm')
            _require(not geometry or row[name] == size, f'{layer}: {name} differs from the recipe')
            sizes.append(size)
            nominal.append(row[mult] * minimum)
        for name, value in zip(('var_bottom_nm', 'var_eps_r'), section[recipe_id, layer]):
            if geometry or name in row:  # Without lateral sizes the record may be unrounded: allow float noise.
                _require(row[name] == value if geometry else math.isclose(row[name], value, rel_tol=1e-9),
                         f'{layer}: {name} differs from the recipe and metal stack')
        typ, recipe = row['by_corner']['typ:27c'], by_id[recipe_id]
        _require(variant_only or 'nom' in typ, f'{layer}: this ledger must record the nominal solve at every corner')
        _check_same_solve(solved, layer, *sizes, recipe['dh_sc'], recipe['deps_sc'], typ['variant'])
        _check_pitch_probe(solved, layer, *sizes, recipe['dh_sc'], recipe['deps_sc'], typ['variant']['c_coup'],
                           row.get('neg_ctrl_pitch_wide_ratio'),
                           BATCH_PROBE_FLOORS_NM if batched else PEX_PROBE_FLOORS_NM)
        if 'nom' in typ:
            _check_same_solve(solved, layer, *nominal, 1.0, 1.0, typ['nom'])
    _require(len(solves) == len(by_id) * len({solve[1:] for solve in solves}),
             'Every declared recipe must solve the same layers and multiples')


def _check_pex_receipt(record, totals, multipliers, solved):
    rows = record['rows']
    layers = _validate_beol_pex_rows(rows, multipliers)
    _require(record['metrics']['n_tasks'] == len(rows), 'Row count differs from n_tasks')
    declared = record['metrics'].get('n_layers', len(layers))
    _require(declared == len(layers), f'n_layers is {declared}, but the rows cover {len(layers)} layers')
    # Only a ledger of metal1 to metal3 alone may omit the perturbed geometry.
    geometry = not layers <= set(TIERB_LAYERS) or any('var_pitch_nm' in row for row in rows)
    _require(not geometry or all('var_pitch_nm' in row for row in rows), 'Rows lack the perturbed geometry')
    for name in ('conv', 'neg_ctrl_2x_eps') + (('neg_ctrl_pitch_wide_ratio',) if geometry else ()):
        absent = layers - {row['layer'] for row in rows if row.get(name) is not None}
        _require(not absent, f'No {name} evidence for {sorted(absent)}')
    _check_pex_recipes(record, rows, geometry, solved)
    controls = _check_controls(record['negative_controls'], PEX_CONTROLS + ((PITCH_CONTROL,) if geometry else ()),
                               lambda ratio: 0 < _finite(ratio, PITCH_CONTROL) < PITCH_RATIO_LIMIT)
    for control, name in (('eps_2x_linear_scaling', 'neg_ctrl_2x_eps'), (PITCH_CONTROL, 'neg_ctrl_pitch_wide_ratio')):
        if control in controls:  # A control reports the largest value that its rows measured.
            worst = max((row[name] for row in rows if row.get(name) is not None), default=None)
            _require(controls[control]['observed'] == worst, f'{control}: observation differs from the rows')
    metrics = record['metrics']
    for name, limit in (('max_mesh_rel', MESH_LIMIT), ('max_mesh_self_rel', MESH_LIMIT),
                        ('max_dom_self_rel', DOMAIN_LIMIT)):
        _require(0 <= _finite(metrics.get(name, 0.0), name) <= limit, f'metrics.{name} exceeds {limit}')
    if 'max_pitch_wide_coup_ratio' in metrics:
        _check_pitch_ratio(metrics['max_pitch_wide_coup_ratio'])
    totals['n_pex_rows_verified'] += len(rows)
    totals['layers'] |= layers


def _check_identity(record, flavour, corner):
    """Every flavour, corner or model label of a receipt or of an inner seed must agree. Absent labels are allowed."""
    _require(record.get('vt_flavor', flavour) == flavour and record.get('corner', corner) == corner,
             f'vt_flavor or corner is not {flavour} and {corner}')
    # Producers also name the flavour in the case_id and end it with the device corner of the run.
    case_id = record.get('case_id', '')
    _require({'svt', 'hvt'} & set(case_id.split('-')) <= {flavour}, f'case_id names a flavour not {flavour}')
    named = case_id.rsplit('-', 1)[-1]
    _require(named not in DEVICE_CORNERS or named == corner, f'case_id names corner {named}, not {corner}')
    formula, provenance = FLAVOUR_MODELS[flavour]
    _require(record.get('mc_formula', formula) == formula and record.get('mc_provenance', provenance) == provenance
             and (flavour == 'hvt' or HVT_LIMIT not in record.get('limit_ids', ())),
             f'The recorded model is not that of flavour {flavour}')


def _check_tierb_receipt(record, batched, totals, cases, seen_seeds, multipliers, solved):
    entries = record['seeds'] if batched else [record]
    counts = {len(entries), record['metrics']['n_seeds'], record['metrics']['n_passed']} if batched else {BATCH_SEEDS}
    _require(counts == {BATCH_SEEDS}, f'A batched ledger must hold {BATCH_SEEDS} passing seeds')
    corner, flavour = record['corner'], record['vt_flavor']
    _require(flavour in ('svt', 'hvt') and corner in DEVICE_CORNERS, 'Unknown flavour or corner')
    _check_identity(record, flavour, corner)
    _require(batched or 'mc_formula' in record, 'A single-seed ledger must record the model of its flavour')
    if batched:
        _check_controls(record['negative_controls'], ())
    for entry in entries:
        _check_identity(entry, flavour, corner)  # An inner seed is credited under the labels of its batch.
        _require(entry['verdict'] == 'PASS', 'A seed verdict is not PASS')
        recipe, has_rows = _check_seed(entry, record if batched else None, multipliers, solved)
        index = entry['seed_idx'] if batched else entry.get('seed_idx', recipe['seed_idx'])
        _require(type(index) is int and index == recipe['seed_idx'], 'Seed index differs from its recipe')
        name = entry.get('case_id', '')  # A seed number in the case_id of a seed record names that seed.
        _require({int(part[1:]) for part in name.split('-') if re.fullmatch(r's\d+', part)} <= {index},
                 f'case_id {name} names another seed than {index}')
        if batched:  # The stored and the producer name of an inner seed are unique among all receipt and seed case_ids.
            produced = _producer_id(flavour, index, corner)
            for name in dict.fromkeys((entry.get('case_id', produced), produced)):
                _require(name not in cases, f'Conflicting duplicate of case_id {name}')
                cases[name] = canonical_json(entry)  # Never equal to a file digest, so a later receipt conflicts too.
        _require(batched or has_rows, 'A single-seed ledger must hold its BEOL and cell rows')
        _require('recipe_sha256' not in entry
                 or entry['recipe_sha256'] == hashlib.sha256(canonical_json(recipe)[:-1]).hexdigest(),
                 'recipe_sha256 mismatch')
        identity = (flavour, corner, recipe['seed_idx'])
        _require(identity not in seen_seeds, f'Conflicting duplicate seed {identity}')
        seen_seeds.add(identity)
        totals['n_seeds_verified' if has_rows else 'n_seeds_without_rows'] += 1
        totals['n_seeds_without_origin'] += 'wafer_origin_mm' not in recipe
        totals['layers'] |= set(TIERB_LAYERS) if has_rows else set()


def _read_receipt(directory_fd, name, label):
    """Read one regular file, bounded after decompression."""
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=directory_fd), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Not a regular file')
            source = gzip.GzipFile(fileobj=stream) if name.endswith('.gz') else stream
            data = bytearray()
            while chunk := source.read(1 << 16):
                data += chunk
                if len(data) > RECEIPT_BYTE_CAP:
                    raise ValueError(f'larger than {RECEIPT_BYTE_CAP} bytes')
    except (OSError, EOFError, zlib.error, ValueError) as error:
        raise ValueError(f'{label}: {error}') from error
    return bytes(data)


def _walk_receipts(directory_fd, prefix=''):
    """Yield (relative name, bytes). Each entry is opened from its parent's descriptor, never by a full path."""
    for name in sorted(os.listdir(directory_fd)):
        label = prefix + name
        mode = os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            child = os.open(name, DIRECTORY_FLAGS, dir_fd=directory_fd)
            try:
                yield from _walk_receipts(child, label + '/')
            finally:
                os.close(child)
        elif not stat.S_ISREG(mode):
            raise ValueError(f'Symlink or special entry: {label}')
        elif name.endswith(('.json', '.json.gz')):
            yield label, _read_receipt(directory_fd, name, label)


def _receipt_kind(record):
    kinds = [kind for kind, (fields, metrics) in KIND_MARKERS.items()
             if fields & record.keys() or metrics & record['metrics'].keys()]
    _require(len(kinds) == 1, f'Receipt kind is ambiguous or unknown: it declares {kinds}')
    return kinds[0]


def collect_zvariant_receipts(directory):
    """Certify all receipts: identical copies count once. EvidenceError: bad evidence. Other errors: bad input."""
    if '..' in Path(directory).parts:
        raise ValueError(f'Path must not contain "..": {directory}')
    multipliers = load_multipliers()
    totals = dict(n_receipts=0, n_duplicate_copies=0, n_seeds_verified=0, n_seeds_without_rows=0,
                  n_seeds_without_origin=0, n_pex_rows_verified=0, layers=set())
    cases, seen_seeds, solved = {}, set(), {}
    with _open_directory(safe_path(directory)) as root_fd:
        for name, raw in _walk_receipts(root_fd):
            try:
                record = validate_receipt(parse_strict_json(raw, name))
            except ValueError as error:
                raise ValueError(f'{name}: {error}') from error
            try:
                known, digest = cases.get(record['case_id']), hashlib.sha256(raw).digest()
                if known == digest:
                    totals['n_duplicate_copies'] += 1
                    continue
                _require(known is None, f'Conflicting duplicate of case_id {record["case_id"]}')
                cases[record['case_id']] = digest
                _require('sha256' not in record or record['sha256'] in _digests(record),
                         'Embedded sha256 does not match the payload')
                _require(record['verdict'] == 'PASS', f'Receipt verdict is {record["verdict"]}')
                refuse_extrapolation(record)
                _require(record['metrics']['waveform_bytes_retained'] == 0, 'waveform_bytes_retained must be 0')
                kind = _receipt_kind(record)
                if kind == 'extraction':
                    _check_pex_receipt(record, totals, multipliers, solved)
                else:
                    _check_tierb_receipt(record, kind == 'batch', totals, cases, seen_seeds, multipliers, solved)
                totals['n_receipts'] += 1
            except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as error:
                raise EvidenceError(f'{name}: {type(error).__name__}: {error}') from error
    if not cases:
        raise ValueError('No .json or .json.gz receipts found')
    _check_candidates(solved)
    totals['n_layers_covered'] = len(totals.pop('layers'))
    return totals


def publish_private(out, data):
    """Atomically write a mode 0600 file into a mode 0700 directory that stays open by descriptor."""
    if '..' in Path(out).parts:
        raise ValueError(f'Path must not contain "..": {out}')
    path = safe_path(out, allow_missing=True)
    with _open_directory(path.parent.parent) as above, suppress(FileExistsError):
        os.mkdir(path.parent.name, 0o700, dir_fd=above)
    with _open_directory(path.parent) as parent:
        private_parent(parent)
        if os.fstat(parent).st_mode & 0o077:
            raise ValueError(f'Output directory is open to group or others; use mode 0700: {path.parent}')
        with suppress(FileNotFoundError):
            if not stat.S_ISREG(os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode):
                raise ValueError(f'Output entry must be a regular file: {path.name}')
        staged = f'.stage-{uuid4().hex}'
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            os.unlink(staged, dir_fd=parent)
            raise
