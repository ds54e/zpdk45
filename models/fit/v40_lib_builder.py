# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify v4.0 candidate receipts and publish a private M2 handoff directory."""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python

require_python()

import argparse
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import cache
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import MappingProxyType

from checks.common import single_thread_env
from models.corner.generate import wrapper as core_wrapper
from models.corner.loader import contracts as core_contracts, tt_section, wrapper_grid
from models.fit import junction_geometry
from models.fit.config import ROOT, spice_number
from models.fit.junction_geometry import dimensions
from models.fit.v40_pipeline import Card, FIXED
from tools._receipt_io import read_file, stage_output, write_private_file
from tools.release_closure import open_directory, safe_path
from tools.strict_io import parse_strict_json

BASE_SHA = '6c21760021413d494ff2c85a3bea91c279dfe07c'
SCHEMA = 'zpdk45-v40-m1-candidate-v1'
FAMILIES = {
    f'{polarity}fet_{option}': (f'{polarity}mos', vdd)
    for option, vdd in [('core', 1.0), ('hvt', 1.0), ('thkox', 1.8)]
    for polarity in ('n', 'p')
}
BODY_GATE_FAMILIES = tuple(family for family in FAMILIES if not family.endswith('_thkox'))
MIN_CGB_F = -1e-18
LIB_DIR = ROOT / 'models/lib'
LIB_NAME = 'zpdk45_v40.lib'
SHIPPED_V40_SHA256 = 'd57b0dab5ee2e4a050c70506685c2b4efeac51b27ae2b3be247ee8b85bde9c4a'
NGSPICE_VERSION = '44.2'
L_SPLIT = 7.2e-7
TEMPERATURE_C = 27
BOLTZMANN = 1.380649e-23
DOMINANT = 0.1
BSIM4_DISCRETE_SELECTORS = frozenset({
    'diomod', 'paramchk', 'permod', 'mobmod', 'capmod', 'igcmod', 'igbmod', 'geomod',
    'rdsmod', 'rbodymod', 'rgatemod', 'fnoimod', 'tnoimod', 'trnqsmod', 'acnqsmod',
    'mtrlmod', 'mtrlcompatmod', 'tempmod', 'cvchargemod', 'wpemod',
})
# Check declarations even for selectors outside the ledger's readback exemption.
INTEGER_PARAMETERS = BSIM4_DISCRETE_SELECTORS | {'binunit', 'gidlmod', 'rgeomod', 'level'}
WIDTH_DEFAULTS = dict(wmin=0, wmax=1)
NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
PARAMETER = re.compile(r'[a-z][a-z0-9_]*')


class Rejected(ValueError):
    """The candidate or simulator measurement failed a release gate."""


def require(condition, message):
    if not condition:
        raise Rejected(message)


def canonical(record):
    return json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def number_tokens(raw, *, encoding=None):
    """Recover decimal spellings after strict validation of the same bytes."""
    return json.JSONDecoder(parse_float=str).decode(raw.decode(encoding or json.detect_encoding(raw)))


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


@dataclass(frozen=True)
class ModelBin:
    params: dict
    low: float
    high: float

    @property
    def bench_length(self):
        return min(max(1e-6, self.low), self.high)


@dataclass(frozen=True)
class Candidate:
    family: str
    mos_type: str
    vdd: float
    seed: int
    bin_mode: str
    max_rel_err: float
    card_sha256: str
    bins: tuple[ModelBin, ...]
    target_passed: int = 0
    target_total: int = 0

    @property
    def pass_fraction(self):
        return Fraction(self.target_passed, self.target_total) if self.target_total else Fraction(0)

    @property
    def sign(self):
        return 1 if self.mos_type == 'nmos' else -1

    def winner_record(self):
        record = dict(seed=self.seed, bin_mode=self.bin_mode, max_rel_err=self.max_rel_err,
                      card_sha256=self.card_sha256, gates_passed=True)
        if self.target_total:
            record.update(target_passed=self.target_passed, target_total=self.target_total)
        return record


@cache
def diffusion_defaults():
    return MappingProxyType(junction_geometry.apply({}))


def library_parameters(params):
    defaults = diffusion_defaults()
    geometry = defaults | dict(dmcgt=0, geomod=0, permod=1, xw=0, dwj=0, wlc=0, wwc=0, wwlc=0)
    # BSIM4 inherits omitted junction-width corrections from the CV and DC widths.
    inherited_width = dict(dwj=params.get('dwc', params.get('wint', 0)),
                           wlc=params.get('wl', 0), wwc=params.get('ww', 0), wwlc=params.get('wwl', 0))
    for key, value in geometry.items():
        require(params.get(key, inherited_width.get(key, value)) == value,
                f'{key} conflicts with PCell diffusion geometry')
    if not params.get('igcmod', 0):
        defaults = defaults | {'pigcd': 1}
    for key, value in FIXED.items():
        if key not in ('igcmod', 'igbmod'):
            require(params.get(key, value) == value, f'{key} must be {value}')
    return defaults | params | FIXED


def library_bin(candidate, model):
    # ngspice requires all four bounds when resolving a numbered model.
    limits = dict(lmin=model.low, lmax=model.high)
    for key, value in limits.items():
        require(model.params.get(key, value) == value, f'{key} differs from receipt bin boundary')
    params = WIDTH_DEFAULTS | library_parameters(model.params) | limits
    try:
        Card(candidate.family, params)
    except ValueError as error:
        raise Rejected(f'{candidate.family}: {error}') from error
    return params


def physical_box(params, mos_type):
    for key, value in (('capmod', 2), ('xpart', 0.5)):
        require(params.get(key) == value, f'{key} must be {value}')
    vmax = 1.6e5 if mos_type == 'nmos' else 1.0e5
    require(0 < params.get('vsat', 0) <= vmax, f'vsat outside (0, {vmax}]')
    require(0.55 <= params.get('dsub', 0) <= 1.45, 'dsub outside [0.55, 1.45]')


def validate_bin(params, low, high, mos_type, *, tokens=None):
    require(isinstance(params, dict) and all(PARAMETER.fullmatch(k) and numeric(v)
            for k, v in params.items()), 'expected lowercase BSIM4 names and finite numbers')
    for key in sorted(INTEGER_PARAMETERS.intersection(params)):
        value = params[key]
        token = value if tokens is None else tokens.get(key, value)
        try:
            exact = Decimal(token)
        except InvalidOperation as error:
            raise Rejected(f'{key} must be an exact integer') from error
        require(value == round(value) and exact == value, f'{key} must be an exact integer')
    require(params.get('level') == 54 and params.get('version') == 4.8, 'expected BSIM4.8 level 54')
    physical_box(params, mos_type)
    require(params.get('tnoimod', 0) in (0, 1), 'tnoimod must be 0 or 1')
    for key, bound in (('lmin', low), ('lmax', high)):
        require(params.get(key, bound) == bound, f'{key} differs from receipt bin boundary')
    require(0 <= params.get('wmin', 0) <= 1e-6 <= params.get('wmax', 1),
            'the model width range must contain the 1 um bench')
    return ModelBin(params, low, high)


def load_candidate(path):
    try:
        path = safe_path(path)
        with open_directory(path.parent) as directory:
            raw = read_file(directory, path.name, limit=sys.maxsize - 1)
        record = parse_strict_json(raw, path.name)
        require(isinstance(record, dict) and record.get('schema') == SCHEMA, 'wrong candidate schema')
        family = record['family']
        require(isinstance(family, str) and family in FAMILIES, 'unknown family')
        mos_type, vdd = FAMILIES[family]
        require(record['mos_type'] == mos_type and numeric(record['vdd_v']) and record['vdd_v'] == vdd,
                'wrong MOS type or supply for family')
        seed, error = record['seed'], record['max_rel_err']
        require(type(seed) is int and seed >= 0, 'seed must be a non-negative integer')
        require(numeric(error) and error >= 0, 'max_rel_err must be finite and non-negative')
        passed = total = 0
        if 'target_passed' in record or 'target_total' in record:
            passed, total = record.get('target_passed'), record.get('target_total')
            require(type(passed) is int and type(total) is int and total > 0 and 0 <= passed <= total,
                    'invalid target_passed or target_total')
        lengths = record['l_range_m']
        require(isinstance(lengths, list) and len(lengths) == 2 and all(map(numeric, lengths))
                and 0 < lengths[0] < lengths[1], 'invalid l_range_m')
        low, high = lengths
        mode, params = record['bin_mode'], record['params']
        card_hash = digest(canonical(params))
        require(record['card_sha256'] == card_hash, 'card_sha256 mismatch')
        tokens = number_tokens(raw, encoding='utf-8')['params']
        if mode == 'single':
            bins = (validate_bin(params, low, high, mos_type, tokens=tokens),)
        else:
            require(mode == 'ks3_2bin' and isinstance(params, dict)
                    and set(params) == {'l_split_m', 'bin_short', 'bin_long'}, 'invalid two-bin card')
            require(params['l_split_m'] == L_SPLIT and low <= L_SPLIT - 1e-9
                    and high >= L_SPLIT + 1e-9, 'invalid bin-seam seam or length range')
            bins = (validate_bin(params['bin_short'], low, L_SPLIT, mos_type, tokens=tokens['bin_short']),
                    validate_bin(params['bin_long'], L_SPLIT, high, mos_type, tokens=tokens['bin_long']))
        return Candidate(family, mos_type, vdd, seed, mode, error, card_hash, bins, passed, total)
    except (OSError, KeyError, ValueError, OverflowError, RecursionError) as error:
        raise Rejected(f'{path.name}: {error}') from error


def model_block(name, mos_type, params):
    lines = [f'.model {name} {mos_type} (']
    for key, value in sorted(params.items()):
        token = '4.8' if key == 'version' else spice_number(value)
        lines.append(f'+ {key}={token}')
    return '\n'.join([*lines, '+ )', ''])


class Ngspice:
    def __init__(self, scratch):
        prefix = os.environ.get('TOOLS_PREFIX')
        default = str(Path(prefix) / 'bin/ngspice') if prefix else 'ngspice'
        executable = shutil.which(os.environ.get('NGSPICE', default))
        require(executable is not None, 'ngspice executable not found')
        self.command = [str(Path(executable).absolute()), '-n', '-Dno_spinit']
        self.scratch = scratch
        result = self.run('--version')
        version = re.search(r'(?im)^\*+\s+ngspice-([^\s]+)\s+:', result)
        require(version is not None and version[1] == NGSPICE_VERSION, 'ngspice 44.2 is required')

    def run(self, option, deck=None):
        result = subprocess.run([*self.command, option], input=deck, text=True, capture_output=True,
                                timeout=60, cwd=self.scratch, env=single_thread_env(extra={'LC_ALL': 'C'}))
        diagnostics = result.stderr + result.stdout
        error = re.search(r'(?im)^.*(?:^\s*(?:error|fatal)\b|(?:unknown|unrecognized|no such) parameter|'
                          r'no such (?:model|vector)|not available or has zero length).*$', diagnostics)
        if result.returncode or error:
            excerpt = diagnostics[error.start():].strip() if error else diagnostics.strip()
            raise Rejected('ngspice failed: ' + excerpt[:600])
        return result.stdout

    def bench(self, candidate, params, length, commands, *, extra=''):
        models = model_block('dut', candidate.mos_type, params)
        return self.device_bench(models, 'dut', length, commands, extra=extra,
                                 title=f'ZPDK45 v4.0 {candidate.family} verification')

    def device_bench(self, models, model_name, length, commands, *, title, body=False, extra=''):
        body_source, body_node = ('vb b 0 0\n', 'b') if body else ('', '0')
        deck = (f'{title}\n.temp {TEMPERATURE_C}\n'
                '.options wnflag=1 reltol=1e-9 abstol=1e-20 vntol=1e-11\n'
                f'{models}vg g 0 0\nvd d 0 0\nvs s 0 0\n{body_source}'
                f'm0 d g s {body_node} {model_name} w=1u l={spice_number(length)}\n{extra}'
                '.control\nset numdgt=17\n' + '\n'.join(commands) + '\nquit\n.endc\n.end\n')
        return self.run('-b', deck)


def measure(output, names):
    values = {}
    for name in names:
        matches = re.findall(rf'(?m)^{re.escape(name)} = ({NUMBER})\s*$', output)
        require(len(matches) == 1 and math.isfinite(float(matches[0])), f'missing or invalid live value {name}')
        values[name] = float(matches[0])
    require(values, 'at least one measurement is required')
    return values


def at_bias(vg, vd, vs=0):
    return [f'alter {source} dc={spice_number(voltage)}'
            for source, voltage in [('vg', vg), ('vd', vd), ('vs', vs)]]


def publish_vectors(assignments):
    return [*(f'let {key} = {expression}' for key, expression in assignments.items()),
            'print ' + ' '.join(assignments)]


def relative_error(a, b, floor):
    return abs(a - b) / max(abs(a), abs(b), floor)


def check_seam(sim, candidate):
    current, slopes = [], []
    for model in candidate.bins:
        samples = []
        for length in (L_SPLIT - 1e-9, L_SPLIT, L_SPLIT + 1e-9):
            output = sim.bench(candidate, model.params, length,
                               [*at_bias(candidate.sign * 0.7 * candidate.vdd, candidate.sign * candidate.vdd),
                                'op', 'print i(vd)'])
            samples.append(measure(output, ['i(vd)'])['i(vd)'])
        magnitudes = list(map(abs, samples))
        require(min(magnitudes) > 0, 'bin-seam log slope requires nonzero currents')
        current.append(samples[1])
        slopes.append((math.log(magnitudes[2]) - math.log(magnitudes[0])) / 2e-9)
    jump = relative_error(*current, 1e-18)
    slope_jump = relative_error(*slopes, 1e-12)
    require(jump <= 1e-3 and slope_jump <= 0.05, f'bin-seam seam failed: current={jump:g}, slope={slope_jump:g}')
    return dict(relative_current_jump=jump, relative_log_slope_jump=slope_jump)


def capacitance_drive(excited, observed, suffix='', *, terminals='gds'):
    """C_ij senses current at i with unit AC excitation at j."""
    vectors = {f'c{pin}{excited}{suffix}': f'imag(-i(v{pin}))/(2*pi*1e6)' for pin in observed}
    commands = [f'alter v{pin} acmag={int(pin == excited)}' for pin in terminals]
    return [*commands, 'ac lin 1 1e6 1e6', *publish_vectors(vectors)], vectors


def hvt_self_capacitance_sentinel(sim, library=LIB_DIR / 'v40' / LIB_NAME, *, allow_known=True):
    """Measure direct HVT totals at zero VDS/VBS. Set allow_known=False for a strict gate."""
    library = Path(library).absolute()
    library_hash = digest(library.read_bytes())
    # Project sampling at W=1 um, NF=1. Use the same outer junction geometry
    # as the guarded symbols, including the gate edge in each perimeter.
    width = 1e-6
    end = float(dimensions()['end'])
    area, perimeter = width * end, 2 * (width + end)
    area_spice, perimeter_spice = spice_number(area), spice_number(perimeter)
    junctions = f'ad={area_spice} as={area_spice} pd={perimeter_spice} ps={perimeter_spice}'
    ports = 'gdsb'
    gate_biases = (0.45, 0.70)
    samples, observations = [], []
    for model, sign in (('nfet_hvt', 1), ('pfet_hvt', -1)):
        for length_um in (1, 10, 20):
            commands, names = [], {}
            for index, vg in enumerate(gate_biases):
                commands.extend(at_bias(sign * vg, 0))
                for pin in ports:
                    drive, vectors = capacitance_drive(pin, pin, index, terminals=ports)
                    commands.extend(drive)
                    names.update(vectors)
            deck = '\n'.join(['ZPDK45 direct HVT self-capacitance sentinel', f'.lib "{library}" tt',
                              f'.temp {TEMPERATURE_C}', *(f'v{pin} {pin} 0 0' for pin in ports),
                              f'm0 d g s b {model} w={spice_number(width)} l={length_um}u {junctions}',
                              '.control', 'set numdgt=17', *commands, 'quit', '.endc', '.end', ''])
            values = measure(sim.run('-b', deck), names)
            for index, vg in enumerate(gate_biases):
                point = dict(model=model, length_um=length_um, vgs_v=sign * vg)
                self_caps = {f'c{pin}{pin}': values[f'c{pin}{pin}{index}'] for pin in ports}
                samples.append(dict(point, self_capacitance_f=self_caps))
                for terminal, value in self_caps.items():
                    if value > 0:
                        continue
                    known = (allow_known and library_hash == SHIPPED_V40_SHA256
                             and model == 'nfet_hvt' and length_um in (10, 20)
                             and vg == 0.45 and terminal == 'css' and value < 0)
                    require(known, f'nonpositive {terminal} for {model} at L={length_um} um, '
                                   f'VGS={sign * vg:g} V: {value:.6g} F')
                    observations.append(dict(point, terminal=terminal, value_f=value,
                                             reason='Known negative source self-capacitance in the shipped '
                                                    'v4.0 direct HVT card, pending the v7.0 refit.'))
    return dict(library_sha256=library_hash, width_m=width, junction_area_m2=area,
                junction_perimeter_m=perimeter, temperature_c=TEMPERATURE_C,
                frequency_hz=1e6, vds_v=0, vbs_v=0, samples=samples, observations=observations)


def body_gate_inputs(library, families):
    path = str(Path(library).absolute())
    require(not any(char in path for char in '"\r\n'), 'invalid SPICE library path')
    families = tuple(families)
    require(families and all(family in BODY_GATE_FAMILIES for family in families),
            'body gates require core or high-threshold MOS families')
    return f'.lib "{path}" tt\n', families


def check_strong_inversion_cgb(library, sim, *, families=BODY_GATE_FAMILIES):
    """Check the selected families in the tt section at W=L=1 um and 1 MHz."""
    models, families = body_gate_inputs(library, families)
    results, failures = {}, []
    for family in families:
        sign = 1 if FAMILIES[family][0] == 'nmos' else -1
        commands, names = [], []
        for drain in (0, 1):
            commands.extend(at_bias(sign, sign * drain))
            for terminal in 'gbs':
                drive, vectors = capacitance_drive(terminal, 'g', drain, terminals='gdsb')
                commands.extend(drive)
                names.extend(vectors)
        output = sim.device_bench(models, family, 1e-6, commands, title='Strong-inversion Cgb', body=True)
        values = measure(output, names)
        rows = results[family] = {}
        for drain in (0, 1):
            # Mutual capacitances use the opposite sign to the diagonal term.
            cgg, cgb, cgs = values[f'cgg{drain}'], -values[f'cgb{drain}'], -values[f'cgs{drain}']
            rows[drain] = dict(cgg_f=cgg, cgb_f=cgb, cgs_f=cgs)
            if cgb < MIN_CGB_F or cgs > cgg:
                failures.append(f'{family} |Vds|={drain} V: Cgb={cgb:.6e} F (min {MIN_CGB_F:.0e} F), '
                                f'Cgs={cgs:.6e} F (max Cgg={cgg:.6e} F)')
    require(not failures, 'Strong-inversion Cgb gate failed: ' + '; '.join(failures))
    return results


def check_reverse_body_effect(library, sim, *, families=BODY_GATE_FAMILIES, length_m=50e-9):
    """Check that reverse body bias in the tt section leaves |Ids| non-increasing."""
    models, families = body_gate_inputs(library, families)
    require(numeric(length_m) and length_m > 0, 'body-effect length must be finite and positive')
    results, failures = {}, []
    for family in families:
        sign = 1 if FAMILIES[family][0] == 'nmos' else -1
        commands, names = [], []
        for state, gate in [('ioff', 0), ('ion', sign)]:
            commands.extend(at_bias(gate, sign))
            for label, bias in [('zero', 0), ('reverse', -sign * 0.5)]:
                name = f'{state}_{label}_a'
                # The BSIM4 channel current excludes the reverse-biased junction leakage.
                commands.extend([f'alter vb dc={bias:g}', 'op', *publish_vectors({name: 'abs(@m0[id])'})])
                names.append(name)
        output = sim.device_bench(models, family, length_m, commands, title='Reverse body effect', body=True)
        row = results[family] = measure(output, names)
        for label in ('Ioff', 'Ion'):
            baseline, reverse = (row[f'{label.lower()}_{bias}_a'] for bias in ('zero', 'reverse'))
            if reverse > baseline:
                ratio = f' ({reverse / baseline:.6g}x)' if baseline else ''
                failures.append(f'{family} L={length_m * 1e9:g} nm {label}: '
                                f'{baseline:.6e} A at zero bias -> {reverse:.6e} A at |Vbs|=0.5 V{ratio}')
    require(not failures, 'Reverse body-effect gate failed: ' + '; '.join(failures))
    return results


def charge_and_capacitance(sim, candidate, model):
    rail = candidate.sign * candidate.vdd
    # Check charge balance along each leg and closure at each terminal.
    charges, commands = [], []
    loop = [(0.2, 0), (0.45, 0), (0.7, 0), (0.7, 0.25), (0.7, 0.5),
            (0.45, 0.5), (0.2, 0.5), (0.2, 0.25), (0.2, 0)]
    for index, (vg, vd) in enumerate(loop):
        vectors = {f'q{pin}{index}': f'@m0[q{pin}]' for pin in ('g', 'd', 's', 'b')}
        commands.extend([*at_bias(vg * rail, vd * rail), 'op', *publish_vectors(vectors)])
        charges.append(vectors)

    caps = {}
    gate_fractions = (0.5, 0.7, 0.85, 1.0)
    for index, fraction in enumerate(gate_fractions):
        drive, vectors = capacitance_drive('g', 'gds', index)
        commands.extend([*at_bias(fraction * rail, 0), *drive])
        caps.update(vectors)
    commands.extend(at_bias(0.7 * rail, 0))
    for excited, observed in [('d', 'dg'), ('s', 'sg')]:
        drive, vectors = capacitance_drive(excited, observed)
        commands.extend(drive)
        caps.update(vectors)
    output = sim.bench(candidate, model.params, model.bench_length, commands)
    rows = [list(measure(output, names).values()) for names in charges]
    capacitances = measure(output, caps)
    residuals = [abs(math.fsum(row)) / max(math.fsum(map(abs, row)), 1e-30) for row in rows]
    for before, after in zip(rows, rows[1:]):
        increments = [right - left for left, right in zip(before, after)]
        residuals.append(abs(math.fsum(increments)) / max(math.fsum(map(abs, increments)), 1e-30))
    for trace in zip(*rows):
        residuals.append(abs(trace[-1] - trace[0]) / max(*map(abs, trace), 1e-30))
    residual = max(residuals)
    symmetry = max(relative_error(capacitances[f'csg{i}'], capacitances[f'cdg{i}'], 1e-22)
                   for i in range(len(gate_fractions)))
    self_caps = dict(cgg=capacitances['cgg1'], cdd=capacitances['cdd'], css=capacitances['css'])
    require(residual <= 1e-5, f'closed-loop charge residual {residual:g}')
    require(min(self_caps.values()) > 0, 'nonpositive self-capacitance')
    require(symmetry <= 1e-6, f'gate-driven S/D capacitance symmetry residual {symmetry:g}')
    return dict(charge_loop_residual=residual, self_capacitance_f=self_caps, gate_sd_relative_error=symmetry,
                gate_row_sd_asymmetry=relative_error(capacitances['cgs'], capacitances['cgd'], 1e-22))


def gummel(sim, candidate, model):
    gate = candidate.sign * 0.7 * candidate.vdd
    commands, names = [], []
    for index, vx in enumerate((-0.02, -0.01, 0.01, 0.02)):
        name = f'ids{index}'
        # BSIM4 reports the channel current in its intrinsic orientation.
        # Gate tunneling also contributes to the terminal current.
        sign = -1 if vx < 0 else 1
        commands.extend([*at_bias(gate, vx, -vx), 'op', *publish_vectors({name: f'{sign}*@m0[id]'})])
        names.append(name)
    currents = measure(sim.bench(candidate, model.params, model.bench_length, commands), names)
    residual = max(relative_error(currents[a], -currents[b], 1e-18)
                   for a, b in [('ids0', 'ids3'), ('ids1', 'ids2')])
    require(residual <= 1e-6, f'DC Gummel odd symmetry residual {residual:g}')
    return residual


def fdt(sim, candidate, model):
    gate = candidate.sign * 0.7 * candidate.vdd
    step = 1e-6
    commands = [*at_bias(gate, 0), 'alter vd acmag=1', 'noise v(out) vd lin 1 1e8 1e8',
                'setplot noise1', 'print onoise_spectrum']
    for name, drain in [('id_plus', step), ('id_minus', -step)]:
        commands.extend([*at_bias(gate, drain), 'op', *publish_vectors({name: '-i(vd)'})])
    output = sim.bench(candidate, model.params, model.bench_length, commands, extra='hnoise out 0 vd 1\n')
    values = measure(output, ['id_plus', 'id_minus', 'onoise_spectrum'])
    # The noise probe senses drain-port current through vd. Differentiate that same current.
    gds = (values['id_plus'] - values['id_minus']) / (2 * step)
    density = values['onoise_spectrum']
    require(gds > 0 and density >= 0, 'FDT requires positive gds and non-negative noise density')
    expected = 4 * BOLTZMANN * (TEMPERATURE_C + 273.15) * gds
    return density ** 2 / expected - 1


def ledger_observables(sim, candidate, model, params, *, show=False, query=None):
    rail = candidate.sign * candidate.vdd
    saturated = {'id_sat': '-i(vd)', 'vth': '@m0[vth]', 'cgg': '@m0[cgg]'}
    linear = {'id_lin': '-i(vd)'}
    commands = [*at_bias(0.7 * rail, rail), 'op', *publish_vectors(saturated),
                *at_bias(0.7 * rail, candidate.sign * 0.05), 'op', *publish_vectors(linear)]
    if show:
        commands.append('showmod all')
    if query is not None:
        commands.append(f'print {query}')
    output = sim.bench(candidate, params, model.bench_length, commands)
    return measure(output, saturated | linear), output


def default_ledger(sim, candidate, model):
    require(model.params.get('igcmod', 0) == 0 or 'pigcd' in model.params,
            'DefaultDominanceLedger: active igcmod requires an explicit pigcd')
    baseline, output = ledger_observables(sim, candidate, model, model.params, show=True)
    table = re.search(r'(?m)^ BSIM4 models[^\n]*\n +model +dut\s*\n([^\n].*?)(?:\n\s*\n)',
                      output, re.S)
    require(table is not None, 'showmod all did not provide a BSIM4 model table')
    names = []
    for line in table[1].splitlines():
        match = re.fullmatch(rf'\s*([a-z][a-z0-9_]*)\s+({NUMBER})\s*', line)
        require(match is not None, f'invalid showmod all row: {line}')
        name = {'mtrlcompatm': 'mtrlcompatmod'}.get(match[1], match[1])
        value = float(match[2])
        require(math.isfinite(value), f'nonfinite showmod all parameter {name}')
        if value != 0 and name not in model.params:
            names.append(name)
    require(len(names) == len(set(names)), 'duplicate showmod all parameter')
    queries = [f'@dut[{name}]' for name in names]
    box_queries = {key: f'@dut[{key}]' for key in ('capmod', 'xpart', 'vsat', 'dsub')}
    # showmod supplies the roster, but its display rounds to six significant digits.
    output = sim.bench(candidate, model.params, model.bench_length,
                       [*at_bias(candidate.sign * 0.7 * candidate.vdd, candidate.sign * candidate.vdd),
                        'op', *(f'print {query}' for query in [*queries, *box_queries.values()])])
    effective = measure(output, [*queries, *box_queries.values()])
    box = {key: effective[query] for key, query in box_queries.items()}
    physical_box(box, candidate.mos_type)
    entries = {}
    discrete_selectors, derived_from_declared = {}, {}
    for name, query in sorted(zip(names, queries)):
        value = effective[query]
        if name in BSIM4_DISCRETE_SELECTORS and value == round(value):
            discrete_selectors[name] = int(round(value))
            continue
        if name == 'vfb' and 'vth0' in model.params:
            derived_from_declared[name] = 'vth0'
            continue
        perturbed = value + 0.01 * value
        # The model API reports Kelvin; .model tnom accepts degrees Celsius.
        supplied = perturbed - 273.15 if name == 'tnom' else perturbed
        observables, output = ledger_observables(sim, candidate, model, model.params | {name: supplied},
                                               query=query)
        applied = measure(output, [query])[query]
        # Allow roundoff in the parameter conversion, including the tnom unit conversion.
        require(applied != value and math.isclose(applied, perturbed, rel_tol=1e-12),
                f'DefaultDominanceLedger {name}: +1% perturbation did not apply '
                f'(expected {perturbed:.17g}, read {applied:.17g}); declare {name} explicitly')
        sensitivities = {}
        for observable, original in baseline.items():
            difference = abs(observables[observable] - original)
            require(original != 0 or difference == 0,
                    f'DefaultDominanceLedger {name}: zero baseline for changing {observable}')
            sensitivities[observable] = difference / (0.01 * abs(original)) if original else 0.0
        maximum = max(sensitivities.values())
        require(math.isfinite(maximum), f'DefaultDominanceLedger {name}: nonfinite sensitivity')
        entries[name] = dict(effective_value=value, sensitivities=sensitivities, max_sensitivity=maximum)
    dominant = [name for name, entry in entries.items() if entry['max_sensitivity'] > DOMINANT]
    require(not dominant, 'DefaultDominanceLedger undeclared dominant parameters: ' + ', '.join(dominant))
    return box, dict(undeclared_dominant_count=len(dominant), undeclared_dominant_parameters=dominant,
                     bench_length_m=model.bench_length, baseline=baseline, undeclared=entries,
                     discrete_selectors=discrete_selectors, derived_from_declared=derived_from_declared)


def verify_candidate(sim, candidate):
    require(candidate.bins, 'candidate has no model bins')
    limits, ledger = [], []
    if len(candidate.bins) == 2:
        seam = check_seam(sim, candidate)
    else:
        seam = None
    for model in candidate.bins:
        box, audit = default_ledger(sim, candidate, model)
        ledger.append(audit)
        thermal = fdt(sim, candidate, model)
        mode = model.params.get('tnoimod', 0)
        require(abs(thermal) <= 0.01, f'FDT tnoimod={mode:g} residual {thermal:g}')
        limits.append(dict(bench_length_m=model.bench_length, physical_parameters=box,
                           tnoimod=mode, fdt_residual=thermal,
                           gummel_relative_error=gummel(sim, candidate, model),
                           **charge_and_capacitance(sim, candidate, model)))
    return dict(bins=limits, ks3_seam=seam), ledger


def assert_hoisted_lib(library):
    """Reject local models and unbalanced subcircuit directives."""
    depth = 0
    for index, line in enumerate(library.splitlines(), 1):
        tokens = line.lower().split()
        if not tokens:
            continue
        command = tokens[0]
        if command == '.subckt':
            depth += 1
        elif command == '.ends':
            depth -= 1
            require(depth >= 0, f'unmatched .ends on line {index}')
        elif command == '.model':
            require(depth == 0, f'embedded .model on line {index}')
    require(depth == 0, 'unclosed .subckt')


def library_models(winners):
    require(winners, 'no candidate model families')
    for family, candidate in sorted(winners.items()):
        require(candidate.bins, 'candidate has no model bins')
        for index, model in enumerate(candidate.bins, 1):
            yield model_block(f'{family}.{index}', candidate.mos_type, library_bin(candidate, model))


def library_wrappers():
    hvt = tt_section(LIB_DIR / 'zpdk45_hvt_x.lib')
    grid = wrapper_grid(hvt)
    for contract in core_contracts(ROOT).values():
        yield core_wrapper(contract, grid, 0)
    for option, source in [('hvt', hvt), ('thkox', tt_section(LIB_DIR / 'zpdk45_thkox.lib'))]:
        for polarity in 'np':
            family = f'{polarity}fet_{option}'
            wrappers = re.findall(rf'(?ms)^\.subckt {family}_x\b.*?^\.ends {family}_x\s*?\n', source)
            require(len(wrappers) == 1, f'missing or duplicate {family}_x wrapper')
            wrapper = re.sub(r'(?m)^\.model[^\n]*\n(?:\+[^\n]*\n)+', '', wrappers[0])
            if option == 'hvt':
                wrapper, count = re.subn(rf'(?m)^(M1 d g s b )zpdk45_{family}\b',
                                         rf'\g<1>{family}', wrapper)
                require(count == 1, f'missing {family}_x model instance')
            yield wrapper


def emit_library(winners):
    sections = ['* ZPDK45 v4.0 predictive BSIM4 models\n.lib tt\n.options wnflag=1\n',
                *library_models(winners), *library_wrappers()]
    library = ''.join([*sections, '.endl tt\n'])
    assert_hoisted_lib(library)
    return library.encode()


def package(candidate_dir, out, *, qualify_body_bias=False):
    out = safe_path(out)
    require(not out.is_relative_to(LIB_DIR), 'select a staging directory outside models/lib')
    candidate_dir = safe_path(candidate_dir)
    require(candidate_dir.is_dir(), 'candidate input must be a directory')
    groups = {family: [] for family in FAMILIES}
    for path in sorted(candidate_dir.glob('*.json')):
        candidate = load_candidate(path)
        groups[candidate.family].append(candidate)
    missing = [family for family, cards in groups.items() if not cards]
    require(not missing, 'missing families: ' + ', '.join(missing))

    with stage_output(out) as stage:
        require(not out.exists(), 'output already exists')
        winners, limits, ledger = {}, {}, {}
        with TemporaryDirectory(prefix='ngspice-', dir=stage.resolve()) as scratch:
            sim = Ngspice(scratch)
            for family, cards in sorted(groups.items()):
                rejected = []
                for card in sorted(cards, key=lambda row: (-row.pass_fraction, -row.target_passed,
                                                           row.max_rel_err, row.card_sha256, row.seed,
                                                           row.bin_mode, row.bins[0].low, row.bins[-1].high)):
                    try:
                        card = replace(card, bins=tuple(replace(model, params=library_bin(card, model))
                                                        for model in card.bins))
                        body_gates = None
                        if qualify_body_bias and family in BODY_GATE_FAMILIES:
                            library = Path(scratch) / 'candidate.lib'
                            library.write_text(''.join(['.lib tt\n', *library_models({family: card}),
                                                        '.endl tt\n']))
                            cgb = check_strong_inversion_cgb(library, sim, families=(family,))
                            reverse = check_reverse_body_effect(library, sim, families=(family,))
                            body_gates = dict(strong_inversion_cgb=cgb[family], reverse_body_effect=reverse[family])
                        limits[family], ledger[family] = verify_candidate(sim, card)
                        if body_gates is not None:
                            limits[family]['body_bias'] = body_gates
                    except Rejected as error:
                        rejected.append(f'seed {card.seed}: {error}')
                    else:
                        winners[family] = card
                        break
                require(family in winners, f'{family}: no passing candidate: ' + '; '.join(rejected))
        files = {
            LIB_NAME: emit_library(winners),
            'model_form_limits.json': canonical(dict(families=limits)),
            'default_dominance_ledger.json': canonical(dict(families=ledger, undeclared_dominant_count=0)),
        }
        handoff = dict(schema='zpdk45-v40-m1-m2-handoff-v1', base_sha=BASE_SHA,
                       ngspice_version=NGSPICE_VERSION, files={name: digest(raw) for name, raw in files.items()},
                       winners={name: card.winner_record() for name, card in winners.items()})
        files['m1_reseal_handoff.json'] = canonical(handoff | dict(handoff_sha256=digest(canonical(handoff))))
        for name, raw in files.items():
            write_private_file(stage / name, raw)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidates', type=Path, help='directory of v4.0 candidate JSON receipts')
    parser.add_argument('--out', required=True, type=Path, help='new staging directory for the handoff')
    parser.add_argument('--qualify-body-bias', action='store_true',
                        help='apply the release 7.0 core and high-threshold body-bias gates')
    args = parser.parse_args(argv)
    try:
        package(args.candidates, args.out, qualify_body_bias=args.qualify_body_bias)
    except (OSError, ValueError, OverflowError, subprocess.TimeoutExpired) as error:
        parser.exit(2, f'{parser.prog}: {error}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
