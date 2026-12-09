# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify Stage 0 counterfactual data and probe the speculative two-bin boundary.

Run with python -m tools.stage0_f0_causal_contract. Mask strings list the
PDN, substrate, and wire bits in that order. The response y_v is signed.
"""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
from itertools import product
import json
import math
import re
import subprocess
from tempfile import TemporaryDirectory

from checks.common import ROOT, single_thread_env
from generators.klayout.manifest import executable


MASKS = tuple(f'{mask:03b}' for mask in range(8))
PATHWAY_BITS = {'P': 0b100, 'S': 0b010, 'W': 0b001}
SAMPLE_FIELDS = ('y_v', 'dc_op_v', 'c_diag_f', 'g_diag_s')
DIAGONAL_TOL = 1e-9
CONSERVATION_TOL_V = 1e-12


def _fields(value, expected, label):
    if not isinstance(value, dict) or value.keys() != set(expected):
        raise ValueError(f'{label} must have these fields: {", ".join(expected)}')


def _number(value, label):
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return value
    except OverflowError:
        pass
    raise ValueError(f'{label} must be a finite number')


def decompose(masks):
    """Validate all eight observations and return Möbius terms and Shapley values in V."""
    _fields(masks, MASKS, 'masks')
    readings = []
    for mask in MASKS:
        _fields(masks[mask], SAMPLE_FIELDS, mask)
        readings.append([_number(masks[mask][key], f'{mask}.{key}') for key in SAMPLE_FIELDS])
    response, dc, capacitance, conductance = (tuple(map(Fraction, column)) for column in zip(*readings))
    dc_shift = max(abs(value - dc[0]) for value in dc)
    if dc_shift > DIAGONAL_TOL:
        raise ValueError('DC diagonal invariance failed')
    diagonal_invariance = dict(max_dc_shift_v=float(dc_shift))
    for label, field, values in (('capacitance', 'c_diag', capacitance), ('conductance', 'g_diag', conductance)):
        if min(values) <= 0:
            raise ValueError(f'{label} diagonal invariance requires positive values for every mask')
        shift = max(abs(value - values[0]) for value in values) / values[0]
        if shift > DIAGONAL_TOL:
            raise ValueError(f'{label} diagonal invariance failed')
        diagonal_invariance[f'max_{field}_relative_shift'] = float(shift)

    # Keep cancellation and division by three exact until reporting in binary64.
    mobius = [
        sum((-1)**(subset.bit_count() - term.bit_count()) * response[term]
            for term in range(8) if term & subset == term)
        for subset in range(8)
    ]
    try:
        phi = {path: float(sum(mobius[subset] / subset.bit_count()
                               for subset in range(1, 8) if subset & bit))
               for path, bit in PATHWAY_BITS.items()}
        coefficients = dict(zip(MASKS, map(float, mobius), strict=True))
    except OverflowError as error:
        raise ValueError('Causal decomposition exceeds the numeric range') from error
    residual = abs(response[-1] - response[0] - sum(map(Fraction, phi.values())))
    if residual > CONSERVATION_TOL_V:
        raise ValueError('Shapley conservation failed')
    return dict(mobius_v=coefficients, shapley_v=phi, conservation_residual_v=float(residual),
                diagonal_invariance=diagonal_invariance, **diagonal_invariance)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key {key!r}')
        result[key] = value
    return result


def _json_float(token):
    value = _number(float(token), token)
    if value == 0 and any(digit in '123456789' for digit in token.lower().split('e')[0]):
        raise ValueError(f'JSON number underflows binary64: {token}')
    return value


def _parse(raw):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_pairs,
                          parse_float=_json_float, parse_constant=_json_float)
    except RecursionError as error:
        raise ValueError('JSON nesting is too deep') from error


def _canonical(record):
    return (json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')


def _sealed_record(payload):
    return {**payload, 'receipt_sha256': sha256(_canonical(payload)).hexdigest()}


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must be nonempty text')


def _rows(rows, identifier, *, numbers=(), texts=(), trimmed=False):
    if not isinstance(rows, list) or not rows:
        raise ValueError(f'{identifier} rows must be a nonempty array')
    seen = set()
    for row in rows:
        _fields(row, (identifier, *numbers, *texts), f'{identifier} row')
        for name in (identifier, *texts):
            _text(row[name], name)
            if trimmed and row[name] != row[name].strip():
                raise ValueError(f'{name} must have no surrounding whitespace')
        for name in numbers:
            _number(row[name], name)
        if row[identifier] in seen:
            raise ValueError(f'duplicate {identifier} {row[identifier]!r}')
        seen.add(row[identifier])


CAUSAL_RECEIPT = 'causal_receipt.json'
ASSUMPTION_SENSITIVITY = 'assumption_sensitivity.json'
ECF_AND_LIMITS = 'ecf_and_limits.json'
MODEL_FORM_LIMITS = 'model_form_limits.json'
OWNERSHIP_LEDGER = 'parasitic_ownership_ledger.json'
RECEIPT_FIELDS = {
    CAUSAL_RECEIPT: ('masks',),
    ASSUMPTION_SENSITIVITY: ('undeclared_bsim4_default_pct', 'assumptions'),
    ECF_AND_LIMITS: ('ecf', 'limits'),
    MODEL_FORM_LIMITS: ('limits',),
    OWNERSHIP_LEDGER: ('double_counted_edges', 'edges'),
}


@dataclass(frozen=True)
class ParasiticOwnershipLedger:
    """A stable physical edge ID has exactly one owner, even across extractors."""

    edges: tuple[tuple[str, str], ...]

    def __post_init__(self):
        if not isinstance(self.edges, tuple) or any(type(edge) is not tuple for edge in self.edges):
            raise ValueError('Ownership entries must be immutable (edge ID, owner) pairs')
        _rows([dict(edge_id=edge, owner=owner) for edge, owner in self.edges],
              'edge_id', texts=('owner',), trimmed=True)

    @property
    def double_counted_edges(self):
        return 0

    @classmethod
    def from_json(cls, raw):
        record = validate_receipt(OWNERSHIP_LEDGER, raw)
        return cls(tuple((row['edge_id'], row['owner']) for row in record['edges']))


def validate_receipt(name, raw):
    """Validate sealed UTF-8 JSON bytes using the exact schema for the filename.

    The SHA-256 covers canonical JSON of every field except receipt_sha256.
    Canonical JSON uses sorted keys, compact separators, ASCII escapes and LF.
    Causal results are recomputed by decompose from the sealed mask samples.
    ECF entries record named values with units. Limits give named inclusive
    bounds or, in the model-form receipt, a model and a description.
    """
    if name not in RECEIPT_FIELDS:
        raise ValueError(f'Unknown receipt type {name!r}')
    record = _parse(raw)
    _fields(record, ('schema_version', 'receipt_sha256', *RECEIPT_FIELDS[name]), name)
    version = record['schema_version']
    if type(version) is not int or version != 1:
        raise ValueError('Unsupported receipt schema version')
    seal = record['receipt_sha256']
    payload = {key: value for key, value in record.items() if key != 'receipt_sha256'}
    if seal != _sealed_record(payload)['receipt_sha256']:
        raise ValueError(f'{name} has an invalid SHA-256 seal')

    if name == CAUSAL_RECEIPT:
        decompose(record['masks'])
    elif name == ASSUMPTION_SENSITIVITY:
        percentage = _number(record['undeclared_bsim4_default_pct'], 'undeclared_bsim4_default_pct')
        if percentage != 0:
            raise ValueError('undeclared_bsim4_default_pct must be zero')
        _rows(record['assumptions'], 'name', numbers=('nominal_y_v', 'perturbed_y_v'), texts=('perturbation',))
    elif name == ECF_AND_LIMITS:
        _rows(record['ecf'], 'name', numbers=('value',), texts=('unit',))
        _rows(record['limits'], 'name', numbers=('lower', 'upper'), texts=('unit',))
        if any(row['lower'] > row['upper'] for row in record['limits']):
            raise ValueError('Limit bounds are reversed')
    elif name == MODEL_FORM_LIMITS:
        _rows(record['limits'], 'name', texts=('model', 'limitation'))
    elif name == OWNERSHIP_LEDGER:
        count = record['double_counted_edges']
        if type(count) is not int or count != 0:
            raise ValueError('double_counted_edges must be integer zero')
        _rows(record['edges'], 'edge_id', texts=('owner',), trimmed=True)
    return record


class _Ngspice:
    def __init__(self):
        self.binary = executable('ngspice')
        if not re.search(r'(?m)^\*\* ngspice-44\.2\s*:', self.run('--version')):
            raise ValueError('Expected ngspice 44.2')

    def run(self, *args, cwd=ROOT):
        result = subprocess.run([self.binary, *args], cwd=cwd, text=True, capture_output=True,
                                timeout=10, env=single_thread_env(extra={'LC_ALL': 'C'}))
        output = result.stdout + result.stderr
        if result.returncode or re.search(r'(?i)\b(error|fatal)\b|aborted|\b(?:unrecognized|unknown) parameter',
                                         output):
            raise RuntimeError(f'ngspice failed\n{output[-3000:]}')
        return output

    def simulate(self, work, circuit, commands):
        deck = ('ZPDK45 Stage 0 project coupon', circuit, '.control', 'set numdgt=17',
                'set wr_singlescale', 'set wr_vecnames', *commands, 'quit', '.endc', '.end', '')
        (work / 'bench.cir').write_text('\n'.join(deck), encoding='ascii')
        return self.run('-n', '-b', 'bench.cir', cwd=work)


def _table(path, *columns):
    header, *rows = (line.split() for line in path.read_text(encoding='ascii').splitlines())
    if header != list(columns) or not rows or any(len(row) != len(columns) for row in rows):
        raise ValueError(f'Unexpected ngspice vectors in {path.name}')
    return [tuple(_number(float(cell), vector) for cell, vector in zip(row, columns)) for row in rows]


def _coupon_deck(mask, double_substrate):
    # Each source switches only the drive. The coupling resistor or capacitor
    # remains attached to the victim with the same small-signal termination.
    pdn, substrate, wire = map(int, mask)
    second_substrate_terminal = 'sub' if double_substrate else 'bias'
    return f""".options reltol=1e-10 abstol=1e-14 vntol=1e-12
Vbias bias 0 1
Vagg agg 0 PULSE(0 .2 1n 20p 20p 1n 4n)
Iagg rail 0 PULSE(0 1m 1n 20p 20p 1n 4n)
Rpdn bias pdn 1
Lpdn pdn rail 1n
Cpdn rail 0 10p
Epdn supply bias rail bias {pdn}
Esub sub bias agg 0 {substrate}
Ewire wire 0 agg 0 {wire}
Rp supply victim 1k
Rs sub victim 2k
Risol {second_substrate_terminal} victim 2k
Rv bias victim 1k
Cv victim 0 2p
Cc victim wire 1p
Itest 0 victim DC 0 AC 1"""


def _measure_mask(spice, work, circuit):
    spice.simulate(work, circuit, (
        'op', 'wrdata op.dat v(victim)',
        'ac lin 1 1meg 1meg',
        'let g_diag_s = real(1/v(victim))',
        'let c_diag_f = real(imag(1/v(victim))/(2*pi*frequency))',
        'wrdata ac.dat c_diag_f g_diag_s',
        'tran 1p 1.2n 1.1999n 1p', 'wrdata tran.dat v(victim)',
    ))
    (_, dc), = _table(work / 'op.dat', 'bias', 'v(victim)')
    (frequency, capacitance, conductance), = _table(work / 'ac.dat', 'frequency', 'c_diag_f', 'g_diag_s')
    stop, voltage = _table(work / 'tran.dat', 'time', 'v(victim)')[-1]
    if frequency != 1e6 or not math.isclose(stop, 1.2e-9, rel_tol=1e-12):
        raise ValueError('Coupon readback at unexpected frequency or time')
    return dict(y_v=voltage - dc, dc_op_v=dc, c_diag_f=capacitance, g_diag_s=conductance)


def measure_coupon(*, double_substrate=False):
    """Run all eight masks and return a sealed causal receipt and its decomposition."""
    spice = _Ngspice()
    build = ROOT / 'build'
    build.mkdir(exist_ok=True)
    masks = {}
    with TemporaryDirectory(prefix='stage0-coupon-', dir=build) as temp:
        for mask in MASKS:
            work = Path(temp) / mask
            work.mkdir()
            masks[mask] = _measure_mask(spice, work, _coupon_deck(mask, double_substrate))
    return _sealed_record(dict(schema_version=1, masks=masks)), decompose(masks)


BOUNDARY_NM = 720
BIN_START_NM = (180, BOUNDARY_NM)
BIN_STOP_NM = (BOUNDARY_NM, 1800)
PROBE_NM = (BOUNDARY_NM - 1, BOUNDARY_NM + 1)
BIN_WIDTH_UM = (1, 1.25)
TEMPS_C = (-40, 27, 125)
VGS_ABS_V = (.3, .9, 1.8)
VDS_ABS_V = (.1, 1.8)
VBS_ABS_V = {'n': (0.0, .65), 'p': (0.0, .75)}
VSAT_MAX = {'n': 1.6e5, 'p': 1.0e5}
CAPACITANCE_VECTORS = ('cgg', 'cdd', 'css', 'cbb')
OP_VECTORS = ('id', 'gm', *CAPACITANCE_VECTORS)


def _check_effective_vsat(parameters, polarity, label, lower_nm, upper_nm):
    # BSIM4 binunit=1 uses effective dimensions in micrometres. Model
    # offsets are specified in metres and the temperature ratio uses kelvin.
    for name in ('xl', 'xw', 'll', 'lw', 'lwl', 'wl', 'ww', 'wwl'):
        if parameters.get(name, 0) != 0:
            raise ValueError(f'{label} requires geometry offset {name}=0 for the effective vsat check')
    lint = parameters.get('lint', 0) * 1e6
    wint = parameters.get('wint', 0) * 1e6
    tnom_k = parameters.get('tnom', 27) + 273.15
    if not tnom_k > 0:
        raise ValueError(f'{label} tnom must be above absolute zero')
    if parameters.get('tempmod', 0) != 0:
        raise ValueError(f'{label} requires tempmod=0 for the effective vsat temperature check')
    at = parameters.get('at', 33000)
    lat, wat, pat = (parameters.get(name, 0) for name in ('lat', 'wat', 'pat'))
    lvsat, wvsat, pvsat = (parameters.get(name, 0) for name in ('lvsat', 'wvsat', 'pvsat'))
    ceiling = VSAT_MAX[polarity]
    for length_um, width_um in product((lower_nm / 1000, upper_nm / 1000), BIN_WIDTH_UM):
        leff, weff = length_um - 2 * lint, width_um - 2 * wint
        location = f'{label} at L={length_um:g} um, W={width_um:g} um'
        if not (math.isfinite(leff) and math.isfinite(weff) and min(leff, weff) > 0):
            raise ValueError(f'{location} requires positive finite effective length and width')
        # Divide one dimension at a time to avoid overflow in their product.
        vsat_nom = parameters['vsat'] + lvsat / leff + wvsat / weff + pvsat / leff / weff
        at_eff = at + lat / leff + wat / weff + pat / leff / weff
        for temp_c in TEMPS_C:
            effective = vsat_nom - at_eff * ((temp_c + 273.15) / tnom_k - 1)
            if not 0 < effective <= ceiling:
                raise ValueError(f'{location}: effective vsat at T={temp_c:g} C must be positive '
                                 f'and <= {ceiling:g} m/s (got {effective:g} m/s)')


def _thkox_models(cards):
    _fields(cards, ('n', 'p'), 'thkox cards')
    models = []
    probes = {}
    wmin, wmax = BIN_WIDTH_UM
    for polarity in VBS_ABS_V:
        _fields(cards[polarity], ('short', 'long'), f'{polarity} bins')
        for index, (side, lower, upper, length) in enumerate(
                zip(('short', 'long'), BIN_START_NM, BIN_STOP_NM, PROBE_NM, strict=True), 1):
            label = f'{polarity}.{side}'
            parameters = cards[polarity][side]
            required = {'binunit', 'vsat', 'vth0'}
            reserved = {'level', 'version', 'lmin', 'lmax', 'wmin', 'wmax'}
            if not isinstance(parameters, dict) or not required <= parameters.keys() or reserved & parameters.keys():
                raise ValueError(f'{label} requires binunit, vsat and vth0 with simulator and bin geometry fixed')
            for name, value in parameters.items():
                if not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9]*', name):
                    raise ValueError(f'{label} has an invalid BSIM4 parameter name')
                _number(value, f'{label}.{name}')
            if parameters['binunit'] != 1:
                raise ValueError(f'{label} requires binunit=1')
            _check_effective_vsat(parameters, polarity, label, lower, upper)
            common_model = f'{polarity}thkox'
            # The outer probes share a model family. Each seam probe has its
            # own family so it can instantiate its card at the same length.
            for sample, model, probe_nm in ((side, common_model, length),
                                            (f'{side}_seam', f'{common_model}_{side}', BOUNDARY_NM)):
                instance = f'm{polarity}_{sample}'
                selected = f'{model}.{index}'
                models.append(f'.model {selected} {polarity}mos (level=54 version=4.8 '
                              f'lmin={lower}n lmax={upper}n wmin={wmin:g}u wmax={wmax:g}u')
                models.extend(f'+ {key}={value:.17g}' for key, value in sorted(parameters.items()))
                models.append('+ )')
                probes[polarity, sample] = instance, model, selected, probe_nm
    return models, probes


def _selected_models(output):
    # ngspice's show command places the model names under their devices.
    groups = re.findall(r'(?m)^ *device +([^\n]+)\n *model +([^\n]+)$', output)
    return {device: model for devices, models in groups
            for device, model in zip(devices.split(), models.split(), strict=True)}


def _log_id_slope(left, right, span_nm):
    return (math.log(abs(right['id_a'])) - math.log(abs(left['id_a']))) / (span_nm * 1e-9)


def _seam_steps(result, location):
    short, long = result['short_seam'], result['long_seam']
    id_step = abs(long['id_a'] - short['id_a']) / max(abs(long['id_a']), abs(short['id_a']))
    gm_step = abs(long['gm_s'] - short['gm_s']) / max(long['gm_s'], short['gm_s'])
    if id_step > 1e-3 or gm_step > 1e-2:
        raise ValueError(f'bin-seam C1 gate failed for {location}: relative Id step {id_step:.6g}, '
                         f'gm step {gm_step:.6g}')
    short_slope = _log_id_slope(result['short'], short, BOUNDARY_NM - PROBE_NM[0])
    long_slope = _log_id_slope(long, result['long'], PROBE_NM[1] - BOUNDARY_NM)
    slope_floor = 1.0 / (BOUNDARY_NM * 1e-9)
    slope_step = abs(long_slope - short_slope) / max(abs(short_slope), abs(long_slope), slope_floor)
    if slope_step > .05:
        raise ValueError(f'bin-seam C1 gate failed for {location}: relative Id log-slope step {slope_step:.6g}')
    return dict(id_relative_step=id_step, gm_relative_step=gm_step, id_log_slope_relative_step=slope_step)


def _probe_width_temperature(spice, work, models, probes, width_um, temp_c):
    circuit = [f'.temp {temp_c:g}', '.options wnflag=1 tnom=27', *models]
    for polarity in VBS_ABS_V:
        circuit.extend(f'V{node}{polarity} {node}{polarity} 0 DC 0' for node in 'gdb')
    for (polarity, _), (instance, family, _, length_nm) in probes.items():
        circuit.append(f'{instance} d{polarity} g{polarity} 0 b{polarity} {family} '
                       f'w={width_um:g}u l={length_nm}n')
    instances = ' '.join(instance for instance, *_ in probes.values())
    vectors = [f'@{instance}[{parameter}]' for instance, *_ in probes.values() for parameter in OP_VECTORS]
    nodes = ('gn', 'dn', 'bn', 'gp', 'dp', 'bp')
    voltages = [f'v({node})' for node in nodes]
    biases = list(product(VGS_ABS_V, VDS_ABS_V, zip(*VBS_ABS_V.values(), strict=True)))
    drives = [(vgs, vds, -vbs_n, -vgs, -vds, vbs_p) for vgs, vds, (vbs_n, vbs_p) in biases]
    commands = []
    for index, drive in enumerate(drives):
        commands.extend(f'alter V{node} {bias:g}' for node, bias in zip(nodes, drive, strict=True))
        commands.append('op')
        if index == 0:
            commands.append(f'show {instances} : l')
        commands.append(f'wrdata op-{index}.dat ' + ' '.join([*voltages, *vectors]))
    output = spice.simulate(work, '\n'.join(circuit), commands)
    selected_models = _selected_models(output)
    for instance, _, expected, _ in probes.values():
        if selected_models.get(instance) != expected:
            raise ValueError(f'bin-seam bin selection failed for {instance} at W={width_um:g} um, T={temp_c:g} C: '
                             f'expected {expected}, got {selected_models.get(instance)}')

    for index, (vgs, vds, vbs_pair) in enumerate(biases):
        (_, *values), = _table(work / f'op-{index}.dat', 'gn', *voltages, *vectors)
        if any(not math.isclose(actual, expected, abs_tol=1e-12, rel_tol=0)
               for actual, expected in zip(values[:len(nodes)], drives[index], strict=True)):
            raise ValueError(f'bin-seam unexpected bias readback at W={width_um:g} um, T={temp_c:g} C')
        readings = {polarity: {} for polarity in VBS_ABS_V}
        for (polarity, sample), offset in zip(
                probes, range(len(nodes), len(values), len(OP_VECTORS)), strict=True):
            current, gm, *capacitances = values[offset:offset + len(OP_VECTORS)]
            readings[polarity][sample] = dict(id_a=current, gm_s=gm, c_diag_f=min(capacitances))
        for (polarity, readings_at_bias), vbs in zip(readings.items(), vbs_pair, strict=True):
            location = (f'{polarity} (W={width_um:g} um, T={temp_c:g} C, '
                        f'|Vgs|={vgs:g} V, |Vds|={vds:g} V, |Vbs|={vbs:g} V)')
            min_cap = min(sample['c_diag_f'] for sample in readings_at_bias.values())
            if min_cap <= 0 or any(not sample['id_a'] or sample['gm_s'] <= 0
                                   for sample in readings_at_bias.values()):
                raise ValueError(f'bin-seam C1 gate failed for {location}: invalid Id, gm or Cii')
            yield polarity, _seam_steps(readings_at_bias, location), min_cap


def verify_ks3(cards):
    """Check BSIM4 n/p short/long parameter maps with live binned model selection.

    Each card supplies finite numeric parameters including binunit=1, vth0,
    and the base vsat in m/s. The verifier supplies level, version and bin bounds.
    The vsat ceiling uses the BSIM4 tempmod=0 temperature equation and
    requires zero geometry offsets beyond lint and wint.
    The 719 and 721 nm samples confirm live bin selection at both widths.
    At every grid point the separately named 720 nm probes measure the Id
    and gm steps. All four samples must have positive intrinsic capacitance
    diagonals. The one-sided log slopes use current magnitudes and length
    in metres, with the reciprocal seam length as the comparison scale floor.
    The receipt reports the grid and worst result for each polarity.
    """
    models, probes = _thkox_models(cards)
    spice = _Ngspice()
    build = ROOT / 'build'
    build.mkdir(exist_ok=True)
    results = {polarity: dict(id_relative_step=0.0, gm_relative_step=0.0,
                             id_log_slope_relative_step=0.0, min_c_diag_f=math.inf,
                             selected_models={sample: expected
                                              for (device, sample), (_, _, expected, _) in probes.items()
                                              if device == polarity})
               for polarity in VBS_ABS_V}
    point_count = 0
    with TemporaryDirectory(prefix='stage0-ks3-', dir=build) as temp:
        for index, (width_um, temp_c) in enumerate(product(BIN_WIDTH_UM, TEMPS_C)):
            work = Path(temp) / str(index)
            work.mkdir()
            for polarity, steps, min_cap in _probe_width_temperature(spice, work, models, probes, width_um, temp_c):
                result = results[polarity]
                for metric, step in steps.items():
                    result[metric] = max(result[metric], step)
                result['min_c_diag_f'] = min(result['min_c_diag_f'], min_cap)
                point_count += 1
    return dict(grid=dict(widths_um=BIN_WIDTH_UM, temps_c=TEMPS_C, vgs_abs_v=VGS_ABS_V,
                          vds_abs_v=VDS_ABS_V, vbs_abs_v=VBS_ABS_V, point_count=point_count), **results)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    coupon = commands.add_parser('coupon', help='measure and decompose all eight masks')
    coupon.add_argument('--double-substrate', action='store_true')
    ks3 = commands.add_parser('ks3', help='probe n/p short/long BSIM4 parameter maps in JSON')
    ks3.add_argument('cards', type=Path)
    validate = commands.add_parser('validate', help='validate a sealed receipt by filename')
    validate.add_argument('receipt', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'coupon':
            receipt, decomposition = measure_coupon(double_substrate=args.double_substrate)
            result = dict(receipt=receipt, decomposition=decomposition)
        elif args.command == 'ks3':
            result = verify_ks3(_parse(args.cards.read_bytes()))
        else:
            validate_receipt(args.receipt.name, args.receipt.read_bytes())
            result = dict(valid=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))


if __name__ == '__main__':
    main()
