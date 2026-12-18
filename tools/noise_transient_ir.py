# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure predictive noise and switching droop with pinned ngspice.

Capture publishes one private, deterministic receipt. Verify replays it against
the current inputs. Exit codes: 0 pass, 1 regression, 2 refused input or tool error.
"""
import sys

sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import grp
from hashlib import sha256
from itertools import pairwise
import json
import math
import os
import re
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from checks.common import ROOT, single_thread_env
from checks.models.noise.equations import EPS0, psd
from checks.models.noise.fixture import check_scale, sweep
from examples.analog.sim import netlist
from generators.digital.stdcells import generate as stdcells
from generators.klayout.manifest import executable
from generators.klayout.release import kit_version
from models.corner.loader import tt_section
from models.fit.run import parse_library
from tech.schemas_v40 import _validate_package
from tools import mirrored_flow_ir_em as pdn, utility_cells as utility
from tools.shard_plan import parse_json
from tools.release_closure import open_directory, open_entry, safe_path
from tools.sram_tile_invariance import private_entry, read_file, stage_output, trusted_parent, write_private_file

LIB = ROOT / 'models/lib'
CORE = LIB / 'zpdk45.lib'
MC = LIB / 'zpdk45_mc.lib'
PASSIVE = LIB / 'zpdk45_passive.lib'
OTA_DESIGN = ROOT / 'examples/analog/design/ota5t.json'
PACKAGE = ROOT / 'tech/package.json'
NGSPICE_VERSION = '44.2'
BOLTZMANN = 1.380649e-23
CELSIUS_OFFSET = 273.15
ROOM_C = 27
RECEIPT = 'receipt.json'
SCHEMA = 1
RECEIPT_LIMIT = 128 * 1024
CONTROL_NAMES = ('noise_kf_tamper', 'resistor_temp_mismatch', 'excessive_pdn_resistance',
                 'disabled_decap_control', 'hardening_probes')

# Fixture choices and acceptance limits are project values.
RESISTORS_NM = ((500, 5000), (200, 20000))
RESISTOR_CASES = (('typ', -40), ('typ', ROOM_C), ('typ', 125), ('low', ROOM_C), ('high', ROOM_C))
MOS_SIZES_NM = ((400, 100), (800, 200), (1600, 400))
MOS_COPIES = (1, 4, 16)
MOS_VGS = 0.65
MOS_VDS = 0.6
AREA_RTOL = 0.40
ID_GM_RTOL = 0.20
MOS_SPECTRUM_RTOL = 0.01
OTA_BIAS_A = 2e-6
OTA_CM_V = 0.55
OTA_LOAD_F = 100e-15
OTA_NOISE_RTOL = 0.02
OTA_THERMAL_RTOL = 0.40
OTA_GAMMA = 2 / 3  # Project value for the long-channel analytical estimate.
OTA_INTEGRATION_POINTS = 200
PACKAGE_FEED_OHM = 40
CLUSTER_LOAD_F = 4e-15
PULSE_DELAY_PS = 300
PULSE_EDGE_PS = 20
PULSE_HIGH_PS = 250
PULSE_PERIOD_NS = 4
DECAP_CELLS_PER_CLUSTER = 8
TRANSIENT_STEP_PS = 0.5
TRANSIENT_STOP_NS = 1.5
PACKAGE_STOP_NS = 60  # Project value for the single-pulse supply to settle before charge comparison.
IR_LIMIT_MV = 50
MESH_DROP_LIMIT_MV = 15
DECAP_REDUCTION = 0.10
STAGGER_REDUCTION = 0.20
CHARGE_RTOL = 0.05
FAULT_MESH_MULTIPLIER = 12
SYNC = (0, 0, 0, 0)
STAGGERED = (0, 50, 100, 150)
SCENARIOS = {
    'sync_no_decap': (SYNC, False),
    'sync_with_decap': (SYNC, True),
    'staggered_no_decap': (STAGGERED, False),
    'staggered_with_decap': (STAGGERED, True),
}


class Regression(Exception):
    """The simulation ran successfully and failed an acceptance gate."""

    def __init__(self, gate, detail):
        self.gate = gate
        self.detail = detail
        super().__init__(f'{gate}: {detail}')


def _require(condition, gate, detail):
    if not condition:
        raise Regression(gate, detail)


def _relative(value, target):
    return abs(value / target - 1)


def _table(path, scale, columns, *, grid=None):
    """Require the complete, finite wrdata vector inventory."""
    with path.open(encoding='ascii') as stream:
        header = stream.readline().split()
        rows = [tuple(map(float, line.split())) for line in stream]
    if (header != [scale, *columns] or not rows
            or any(len(row) != len(header) or not all(map(math.isfinite, row)) for row in rows)):
        raise ValueError(f'{path.name}: invalid vector inventory or data')
    if any(b[0] <= a[0] for a, b in pairwise(rows)):
        raise ValueError(f'{path.name}: repeated or reversed coordinates')
    if grid is not None:
        if len(rows) != len(grid):
            raise ValueError(f'{path.name}: found {len(rows)} rows, expected {len(grid)}')
        if not all(map(math.isfinite, grid)) or any(b <= a for a, b in pairwise(grid)):
            raise ValueError(f'{path.name}: invalid or non-increasing expected coordinates')
        for expected, row in zip(grid, rows, strict=True):
            check_scale(row[0], expected)
    return rows


class _Spice:
    def __init__(self, work):
        self.work = Path(work)
        self.simulation_dirs = []
        self.binary = executable('ngspice')
        banner = self._run(['--version'], self.work)
        if not re.search(rf'\bngspice-{re.escape(NGSPICE_VERSION)}(?![\w.])', banner):
            raise ValueError(f'Expected ngspice {NGSPICE_VERSION}')

    def _run(self, args, work, *, timeout=60):
        result = subprocess.run([self.binary, *args], cwd=work, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout, env=single_thread_env(extra={'LC_ALL': 'C'}))
        if result.returncode or re.search(r'(?im)\berror\b|\bfatal\b|aborted|no such vector|unknown parameter',
                                          result.stdout):
            raise RuntimeError(f'{work.name}: ngspice failed\n{result.stdout[-3000:]}')
        return result.stdout

    def simulate(self, name, circuit, commands, *, timeout=60):
        work = self.work / name
        work.mkdir()
        self.simulation_dirs.append(work)
        deck = ['ZPDK45 predictive fixture', circuit, '.control', 'set wr_singlescale', 'set wr_vecnames',
                'set numdgt=17', *commands, 'quit', '.endc', '.end', '']
        (work / 'bench.cir').write_text('\n'.join(deck), encoding='utf-8')
        self._run(['-n', '-Dno_spinit', '-b', 'bench.cir'], work, timeout=timeout)
        return work


@contextmanager
def _spice_session(work):
    spice = _Spice(work)
    try:
        yield spice
    finally:
        for directory in spice.simulation_dirs:
            for path in directory.iterdir():
                if path.suffix in ('.raw', '.dat'):
                    path.unlink(missing_ok=True)


def _library(path, section='tt'):
    # Libraries are either shipped files or private copies in a caller's workspace.
    if any(char in str(path) for char in ('"', '\r', '\n')):
        raise ValueError('Unsafe SPICE library path')
    return f'.lib "{path}" {section}'


def _resistor_reference(w_nm, l_nm, corner, temp_c):
    # Shipped res_poly sheet and contact resistance, corner multipliers and coefficients.
    multiplier = {'low': 0.9, 'typ': 1.0, 'high': 1.1}[corner]
    delta = temp_c - ROOM_C
    resistance = multiplier * (7.8 * l_nm / w_nm + 16) * (1 + 1e-3 * delta + 1e-6 * delta**2)
    return resistance, 4 * BOLTZMANN * (temp_c + CELSIUS_OFFSET) * resistance


def _resistor_case(spice, w_nm, l_nm, corner, temp_c, *, reference_c=None):
    circuit = f"""{_library(PASSIVE, corner)}
.temp {temp_c}
Vin in 0 DC 0 AC 1
Xpoly in out res_poly W={w_nm} L={l_nm}"""
    command, grid = sweep('dec', 20, 10, 1e8)
    work = spice.simulate(f'poly-{w_nm}-{corner}-{temp_c}', circuit,
                          [f'noise v(out) vin {command}', 'setplot noise1', 'wrdata noise.dat onoise_spectrum'])
    rows = _table(work / 'noise.dat', 'frequency', ('onoise_spectrum',), grid=grid)
    resistance, expected = _resistor_reference(w_nm, l_nm, corner, temp_c if reference_c is None else reference_c)
    error = max(_relative(psd(amplitude), expected) for _, amplitude in rows)
    _require(error <= 1e-3, 'resistor_4ktr', f'W={w_nm} L={l_nm} {corner} {temp_c} C: relative error {error:.6g}')
    return dict(width_nm=w_nm, length_nm=l_nm, corner=corner, temp_c=temp_c, resistance_ohm=resistance,
                expected_psd_v2_hz=expected, measured_psd_v2_hz=psd(rows[0][1]), max_relative_error=error)


def _resistor_bench(spice):
    results = []
    for w_nm, l_nm in RESISTORS_NM:
        rows = [_resistor_case(spice, w_nm, l_nm, corner, temp) for corner, temp in RESISTOR_CASES]
        cold, nominal, hot, low, high = (row['measured_psd_v2_hz'] for row in rows)
        _require(cold < nominal < hot and low < nominal < high, 'resistor_monotonicity',
                 f'W={w_nm} L={l_nm}: PSD must rise with temperature and resistance corner')
        results.extend(rows)
    return results


def audit_library_noise_coverage(library_dir=LIB):
    """Record which shipped TT MOS cards explicitly specify the flicker law."""
    result = {}
    parameters = ('fnoimod', 'kf', 'af', 'ef')
    for family, basename in (('core', CORE.name), ('hvt', 'zpdk45_hvt.lib'), ('thkox', 'zpdk45_thkox.lib')):
        text = tt_section(Path(library_dir) / basename)
        for polarity in 'np':
            name = f'{polarity}fet_{family}'
            pattern = rf'^\.model\s+{name}(?:\.1)?\s+{polarity}mos\b[^\n]*(?:\n\+[^\n]*)*'
            cards = re.findall(pattern, text, re.IGNORECASE | re.MULTILINE)
            if len(cards) != 1:
                raise ValueError(f'Expected one TT card for {name}')
            pairs = re.findall(r'\b(fnoimod|kf|af|ef)\s*=\s*([^\s)]+)', cards[0].lower())
            values = {key: float(value) for key, value in pairs}
            if len(values) != len(pairs) or not all(map(math.isfinite, values.values())):
                raise ValueError(f'Invalid TT noise parameters for {name}')
            modeled = values.get('fnoimod') == 0 and all(values.get(key, 0) > 0 for key in parameters[1:])
            result[name] = dict(library=basename, status='modeled' if modeled else 'unmodeled_gap',
                                parameters=values, missing=[key for key in parameters if key not in values])
    return result


def _log_crossing(samples, level, gate):
    for (f1, y1), (f2, y2) in pairwise(samples):
        if y1 > level >= y2 > 0:
            fraction = math.log(level / y1) / math.log(y2 / y1)
            return f1 * (f2 / f1)**fraction
    raise Regression(gate, f'No downward crossing of {level:.6g} in the sampled band')


def _mos_case(spice, library, polarity, w_nm, l_nm, copies, card):
    sign = 1 if polarity == 'n' else -1
    circuit = f"""{_library(library)}
.temp {ROOM_C}
Vd supply 0 {sign * MOS_VDS}
Vsense supply d 0
Vg g 0 DC {sign * MOS_VGS} AC 1
Xdut d g 0 0 {polarity}fet_core_x w={w_nm}n l={l_nm}n m={copies}
Hprobe out 0 Vsense 1"""
    op_keys = ('id', 'gm', 'vdsat', 'leff')
    op_vectors = tuple(f'@m.xdut.m1[{key}]' for key in op_keys)
    flicker_vec, channel_vec = ('onoise.m.xdut.m1.' + key for key in ('1overf', 'id'))
    noise_vectors = ('onoise_spectrum', 'inoise_spectrum', flicker_vec, channel_vec)
    command, grid = sweep('dec', 20, 1, 1e9)
    work = spice.simulate(f'mos-{polarity}-{l_nm}-{copies}', circuit, [
        'op', 'let point = 0', 'setscale point', 'wrdata op.dat ' + ' '.join(op_vectors),
        'ac lin 1 10 10', 'let gain = mag(v(out))', 'wrdata gain.dat gain',
        f'noise v(out) vg {command} 1', 'setplot noise1', 'wrdata noise.dat ' + ' '.join(noise_vectors),
    ])
    (_, current, gm, vdsat, leff), = _table(work / 'op.dat', 'point', op_vectors, grid=(0,))
    (_, gain), = _table(work / 'gain.dat', 'frequency', ('gain',), grid=(10,))
    _require(gm > 0 and gain > 0 and abs(current) > 0 and 0 < abs(vdsat) < MOS_VDS and leff > 0,
             'mos_saturation', f'{polarity}MOS {w_nm}/{l_nm} M={copies}: invalid saturated operating point')
    rows = _table(work / 'noise.dat', 'frequency', noise_vectors, grid=grid)
    # The current probe has unity transimpedance. The pinned fnoimod=0 law uses
    # per-copy drain current, effective length and oxide capacitance per area.
    cox = EPS0 * card['epsrox'] / card['toxe']
    expected_flicker = copies * card['kf'] * (abs(current) / copies)**card['af'] / (leff**2 * cox)
    flicker_error = max(_relative(psd(flicker), expected_flicker / f**card['ef'])
                        for f, _, _, flicker, _ in rows)
    white = [psd(total) - psd(flicker) for _, total, _, flicker, _ in rows]
    _require(min(white) > 0 and _relative(max(white), min(white)) < MOS_SPECTRUM_RTOL,
             'mos_thermal_floor', 'White drain PSD must be positive and flat')
    # The two exported SPICE densities permit subtraction in power units even
    # when the high end of the sweep still has appreciable flicker noise.
    corner = _log_crossing([(row[0], psd(row[3]) / floor) for row, floor in zip(rows, white, strict=True)],
                           1, 'mos_corner')
    expected_corner = (expected_flicker / white[20])**(1 / card['ef'])
    corner_error = _relative(corner, expected_corner)
    _require(max(flicker_error, corner_error) < MOS_SPECTRUM_RTOL, 'mos_flicker_and_corner',
             f'{polarity}MOS: PSD error {flicker_error:.6g}, corner error {corner_error:.6g}')
    frequency, _, input_density, flicker, channel = rows[20]
    check_scale(frequency, 10)
    slope = -math.log(psd(rows[80][3]) / psd(flicker)) / math.log(rows[80][0] / frequency)
    gamma = psd(channel) / (4 * BOLTZMANN * (ROOM_C + CELSIUS_OFFSET) * gm)
    _require(0.4 <= gamma <= 3.0 and _relative(slope, card['ef']) < MOS_SPECTRUM_RTOL,
             'mos_thermal_and_slope', f'{polarity}MOS: gamma={gamma:.6g}, slope={slope:.6g}')
    return dict(width_nm=w_nm, length_nm=l_nm, multiplicity=copies, id_a=abs(current), gm_s=gm,
                abs_vdsat_v=abs(vdsat), effective_length_m=leff, flicker_psd_10hz=psd(flicker, gain),
                total_input_psd_10hz=psd(input_density), thermal_floor_v2_hz=white[20] / gain**2,
                corner_hz=corner, expected_corner_hz=expected_corner, corner_relative_error=corner_error,
                gamma=gamma, flicker_slope=slope, max_flicker_relative_error=flicker_error)


def _mos_bench(spice):
    cards = parse_library(tt_section(CORE))
    results = {}
    for polarity in 'np':
        def measure(size, copies):
            return _mos_case(spice, MC, polarity, *size, copies, cards[polarity])

        area = [measure(size, 1) for size in MOS_SIZES_NM]
        multiplicity = [area[0], *(measure(MOS_SIZES_NM[0], copies) for copies in MOS_COPIES[1:])]
        base = area[0]
        area_ratios = []
        for before, after in pairwise(area):
            _require(before['flicker_psd_10hz'] > after['flicker_psd_10hz']
                     and before['corner_hz'] > after['corner_hz'], 'mos_area_scaling',
                     f'{polarity}MOS: flicker and corner must decrease with area')
        for row in area:
            ideal = row['width_nm'] * row['length_nm'] / (base['width_nm'] * base['length_nm'])
            flicker = base['flicker_psd_10hz'] / row['flicker_psd_10hz']
            corner = base['corner_hz'] / row['corner_hz']
            id_gm = row['id_a'] / row['gm_s']
            base_id_gm = base['id_a'] / base['gm_s']
            _require(max(_relative(flicker, ideal), _relative(corner, ideal)) <= AREA_RTOL
                     and _relative(id_gm, base_id_gm) <= ID_GM_RTOL,
                     'mos_area_scaling', f'{polarity}MOS: ideal={ideal:g}, PSD={flicker:.6g}, corner={corner:.6g}')
            area_ratios.append(dict(ideal=ideal, flicker=flicker, corner=corner, id_over_gm_v=id_gm))
        scaling_errors = []
        for row in multiplicity:
            copies = row['multiplicity']
            errors = {key: _relative(copies * row[key], base[key])
                      for key in ('flicker_psd_10hz', 'thermal_floor_v2_hz')}
            errors['corner_hz'] = _relative(row['corner_hz'], base['corner_hz'])
            _require(max(errors.values()) < MOS_SPECTRUM_RTOL, 'mos_multiplicity',
                     f'{polarity}MOS M={copies}: worst relative error {max(errors.values()):.6g}')
            scaling_errors.append(errors)
        results[f'{polarity}fet_core'] = dict(area=area, area_ratios=area_ratios, multiplicity=multiplicity,
                                            multiplicity_relative_errors=scaling_errors)
    return results


def _integrate_log_psd(samples, stop_hz):
    """Trapezoid in log frequency, including the Jacobian d(f)/d(log f)."""
    if math.isclose(stop_hz, samples[-1][0], rel_tol=1e-12):
        stop_hz = samples[-1][0]
    if not samples[0][0] < stop_hz <= samples[-1][0]:
        raise ValueError('Integration limit is outside the sampled band')
    terms = []
    for (f1, p1), (f2, p2) in pairwise(samples):
        if f2 > stop_hz:
            fraction = math.log(stop_hz / f1) / math.log(f2 / f1)
            p2 = p1 * (p2 / p1)**fraction
            f2 = stop_hz
        terms.append(0.5 * (f1 * p1 + f2 * p2) * math.log(f2 / f1))
        if f2 == stop_hz:
            break
    return math.fsum(terms)


def _noise_commands(sweep_command, *, components=(), plot=1, prefix=''):
    return [
        f'noise v(out) vin {sweep_command}' + (' 1' if components else ''),
        f'setplot noise{plot + 1}', 'let point = 0', 'setscale point',
        f'wrdata {prefix}integrated.dat inoise_total onoise_total',
        f'setplot noise{plot}',
        f'wrdata {prefix}noise.dat ' + ' '.join(('inoise_spectrum', 'onoise_spectrum', *components)),
    ]


def _native_integral(work, *, prefix=''):
    (_, input_rms, output_rms), = _table(work / f'{prefix}integrated.dat', 'point',
                                        ('inoise_total', 'onoise_total'), grid=(0,))
    if input_rms <= 0 or output_rms <= 0:
        raise ValueError('ngspice noise integrals must be positive')
    return input_rms, output_rms


def _ota_bench(spice):
    design = netlist.load('ota5t')
    subcircuit = netlist.render(design)
    circuit = f"""{_library(MC)}
.temp {ROOM_C}
{subcircuit}
Xdut {' '.join('0' if pin == 'VSS' else pin for pin in design['pins'])} {netlist.circuit_name(design['name'])}
Vdd vdd 0 {pdn.VDD}
Vcm cm 0 {OTA_CM_V}
Vin diff 0 DC 0 AC 1
Einp inp cm diff 0 0.5
Einn inn cm diff 0 -0.5
Ibias vdd ibias {OTA_BIAS_A:g}
Cload out 0 {OTA_LOAD_F:g}"""
    names = tuple(device['name'].lower() for device in design['devices'])
    mos = tuple(f'm.xdut.x{name}.m1' for name in names)
    op_keys = ('id', 'gm', 'vds', 'vdsat')
    op_vectors = tuple(f'@{device}[{key}]' for device in mos for key in op_keys)
    component_vectors = tuple(f'onoise.{device}.id' for device in mos)
    ac_noise_sweep, grid = sweep('dec', 20, 1, 1e9)
    work = spice.simulate('ota-full-band', circuit, [
        'op', 'let point = 0', 'setscale point', 'wrdata op.dat ' + ' '.join(op_vectors),
        f'ac {ac_noise_sweep}', 'let gain = mag(v(out))', 'wrdata gain.dat gain',
        *_noise_commands(ac_noise_sweep, components=component_vectors),
    ])
    (_, *op), = _table(work / 'op.dat', 'point', op_vectors, grid=(0,))
    operating_points = {}
    for i, name in enumerate(names):
        current, gm, vds, vdsat = map(abs, op[i * len(op_keys):(i + 1) * len(op_keys)])
        _require(current > 0 and gm > 0 and vds > vdsat > 0, 'ota_saturation',
                 f'{name}: |Vds|={vds:.6g} V, |Vdsat|={vdsat:.6g} V')
        operating_points[name] = dict(id_a=current, gm_s=gm, abs_vds_v=vds, abs_vdsat_v=vdsat)
    gains = _table(work / 'gain.dat', 'frequency', ('gain',), grid=grid)
    dc_gain = gains[0][1]
    _require(dc_gain > 10, 'ota_gain', f'DC gain is {dc_gain:.6g} V/V')
    bandwidth = _log_crossing(gains, dc_gain / math.sqrt(2), 'ota_bandwidth')
    rows = _table(work / 'noise.dat', 'frequency', ('inoise_spectrum', 'onoise_spectrum', *component_vectors),
                  grid=grid)

    # Finish the native logarithmic sweep with a two-point linear interval
    # so both integrations stop at the interpolated cutoff.
    points = OTA_INTEGRATION_POINTS
    band_end = 10**(math.floor(points * math.log10(bandwidth)) / points)
    band_command, band_grid = sweep('dec', points, 1, band_end)
    band_commands = _noise_commands(band_command)
    if band_end < bandwidth:
        band_commands += _noise_commands(f'lin 2 {band_end:.17g} {bandwidth:.17g}', plot=3, prefix='end-')
    band_work = spice.simulate('ota-to-bandwidth', circuit, band_commands)
    noise_vectors = ('inoise_spectrum', 'onoise_spectrum')
    _table(band_work / 'noise.dat', 'frequency', noise_vectors, grid=band_grid)
    native_band = _native_integral(band_work)
    if band_end < bandwidth:
        _table(band_work / 'end-noise.dat', 'frequency', noise_vectors, grid=(band_end, bandwidth))
        tail = _native_integral(band_work, prefix='end-')
        native_band = tuple(math.hypot(*parts) for parts in zip(native_band, tail, strict=True))

    # Input referral amplifies high-frequency noise as the OTA gain falls.
    # Resolve that rise with a finer sweep while keeping the 20-point sweep
    # as the reported spectrum and reference for the DC-gain comparison.
    fine_command, fine_grid = sweep('dec', points, 1, 1e9)
    fine = spice.simulate('ota-fine-band', circuit, _noise_commands(fine_command))
    fine_rows = _table(fine / 'noise.dat', 'frequency', noise_vectors, grid=fine_grid)
    input_psd = [(f, psd(i)) for f, i, _ in fine_rows]
    dc_referred_psd = [(f, psd(o, dc_gain)) for f, _, o, *_ in rows]
    native_full = (_native_integral(fine)[0], _native_integral(work)[1])

    def integration(native, stop_hz):
        native_input, native_output = native
        input_rms = math.sqrt(_integrate_log_psd(input_psd, stop_hz))
        dc_rms = math.sqrt(_integrate_log_psd(dc_referred_psd, stop_hz))
        # inoise_total applies frequency-dependent gain. The requested output
        # integral divided by DC gain uses the DC-referred output spectrum.
        input_error = _relative(input_rms, native_input)
        dc_error = _relative(dc_rms, native_output / dc_gain)
        _require(max(input_error, dc_error) <= OTA_NOISE_RTOL, 'ota_noise_integral',
                 f'{stop_hz:.6g} Hz: input error {input_error:.6g}, DC-referred error {dc_error:.6g}')
        return dict(stop_hz=stop_hz, ngspice_inoise_total_v=native_input,
                    ngspice_onoise_total_v=native_output, ngspice_dc_referred_v=native_output / dc_gain,
                    input_rms_v=input_rms, dc_referred_rms_v=dc_rms,
                    input_relative_error=input_error, dc_referred_relative_error=dc_error)

    spot = {str(f): next(row[1] for row in rows if math.isclose(row[0], f, rel_tol=1e-10))
            for f in (10, 100000, 100000000)}
    _, noise_gain = gains[20]
    thermal = {name: psd(amplitude, noise_gain) for name, amplitude in zip(names, rows[20][3:], strict=True)}
    gm1 = operating_points['minp']['gm_s']
    gm3 = operating_points['mload1']['gm_s']
    thermal_factor = 4 * BOLTZMANN * (ROOM_C + CELSIUS_OFFSET) * OTA_GAMMA
    input_pair_estimate = thermal_factor / gm1
    mirror_estimate = thermal_factor / gm3
    thermal_estimate = 2 * (input_pair_estimate + (gm3 / gm1)**2 * mirror_estimate)
    measured_thermal = math.fsum(thermal.values())
    thermal_error = _relative(measured_thermal, thermal_estimate)
    tail_fraction = (thermal['mtail'] + thermal['mbias']) / measured_thermal
    _require(thermal_error <= OTA_THERMAL_RTOL and tail_fraction < 0.10
             and all(thermal[key] > 0 for key in ('minp', 'minn', 'mload1', 'mload2')),
             'ota_thermal', f'relative error {thermal_error:.6g}, tail and bias fraction {tail_fraction:.6g}')
    return dict(bias_a=OTA_BIAS_A, common_mode_v=OTA_CM_V, load_f=OTA_LOAD_F, provenance='project value',
                operating_points=operating_points, gain_v_v=dc_gain, bandwidth_hz=bandwidth,
                input_quadrature_points_per_decade=points,
                input_density_v_sqrt_hz=spot,
                spectrum_columns=['frequency_hz', 'input_v_sqrt_hz', 'output_v_sqrt_hz', 'gain_v_v'],
                spectrum=[[f, i, o, gain] for (f, i, o, *_), (_, gain) in zip(rows, gains, strict=True)],
                integrated_to_bandwidth=integration(native_band, bandwidth),
                integrated_to_1ghz=integration(native_full, 1e9),
                thermal_psd_v2_hz=measured_thermal, analytical_thermal_psd_v2_hz=thermal_estimate,
                thermal_relative_error=thermal_error, thermal_by_device_v2_hz=thermal,
                tail_and_bias_thermal_fraction=tail_fraction)


def run_noise_suite(work):
    """Run the resistor, core MOS, and shipped OTA benches in an empty work directory."""
    with _spice_session(work) as spice:
        return _run_noise_suite(spice)


def _run_noise_suite(spice):
    coverage = audit_library_noise_coverage()
    _require(all(row['status'] == ('modeled' if name.endswith('_core') else 'unmodeled_gap')
                 for name, row in coverage.items()), 'library_noise_coverage', 'Shipped TT noise coverage changed')
    return dict(provenance='project value', resistor=_resistor_bench(spice), coverage=coverage,
                mos_bias_v=dict(vgs=MOS_VGS, vds=MOS_VDS), mos=_mos_bench(spice), ota=_ota_bench(spice))


@dataclass(frozen=True)
class TransientFixture:
    segments: tuple
    clusters: tuple
    resistance: dict
    inverter: str
    decap: str
    package: dict | None


def _package_feed():
    raw = PACKAGE.read_bytes()
    package = parse_json(raw)
    _validate_package(package)
    if type(package['schema_version']) is not int or package['schema_version'] != 1:
        raise ValueError('package.json: unsupported schema version')
    return dict(topology=package['topology'], profile='nominal', sha256=_digest(raw),
                **{key: package['profiles']['nominal'][key] for key in ('r_ohm', 'l_nh', 'c_pf')})


def _transient_fixture():
    inputs = pdn.Inputs()
    plan = pdn.layout_plan(inputs)
    grid = pdn.power_grid(plan, inputs)
    segments, loads, _, resistance = pdn.mesh(plan, grid)
    by_row = len(loads) // len(plan.rows)
    if len(plan.rows) != len(SYNC) or by_row < 2 or len(loads) != by_row * len(plan.rows):
        raise ValueError('Expected four mirrored rows with equal active placement counts')
    # One attachment in each row, from the leftmost to the rightmost active position.
    clusters = tuple(loads[i * by_row + i * (by_row - 1) // (len(plan.rows) - 1)][:2]
                     for i in range(len(plan.rows)))
    inverter = stdcells.cdl(stdcells.build('INV_X4', rail_profile=pdn.SITE))
    decap = utility.build_utility_cell('DECAP_X8', rail_profile=pdn.SITE).cdl
    package = _package_feed() if kit_version() >= (6, 0) else None
    return TransientFixture(tuple(segments), clusters, resistance, inverter, decap, package)


def _rail_droop_metrics(times, supply_waves, ground_waves):
    """Measure the largest rail-to-rail collapse at a single cluster and time."""
    collapse, cluster, time = max(
        (pdn.VDD - (vdd - vss), i, time)
        for i, (supply, ground) in enumerate(zip(supply_waves, ground_waves, strict=True))
        for time, vdd, vss in zip(times, supply, ground, strict=True)
    )
    return dict(peak_total_droop_mv=1e3 * collapse, peak_collapse_cluster=cluster, peak_collapse_time_ps=1e12 * time,
                peak_vdd_droop_mv=1e3 * (pdn.VDD - min(map(min, supply_waves))),
                peak_vss_bounce_mv=1e3 * max(map(max, ground_waves)))


def _transient_case(spice, name, fixture, skews, use_decap, *, mesh_multiplier=1, step_ps=TRANSIENT_STEP_PS):
    clusters, package = fixture.clusters, fixture.package
    if not pdn.finite_number(mesh_multiplier) or mesh_multiplier <= 0:
        raise ValueError('Mesh resistance multiplier must be positive and finite')
    if not pdn.finite_number(step_ps) or step_ps <= 0:
        raise ValueError('Transient sampling step must be positive and finite')
    stop_ns = TRANSIENT_STOP_NS if package is None else PACKAGE_STOP_NS
    pulse_period_ns = PULSE_PERIOD_NS if package is None else 2 * stop_ns
    lines = [_library(CORE), f'.temp {ROOM_C}', f'Vdd src 0 {pdn.VDD}', 'Vss ret 0 0']
    if package is None:
        lines += [f'Rfeedvdd src vdd {PACKAGE_FEED_OHM}', f'Rfeedvss vss ret {PACKAGE_FEED_OHM}']
    else:
        lines += [f'Rfeedvdd src pkg_vdd {package["r_ohm"]}', f'Lfeedvdd pkg_vdd vdd {package["l_nh"]}n',
                  f'Rfeedvss vss pkg_vss {package["r_ohm"]}', f'Lfeedvss pkg_vss ret {package["l_nh"]}n',
                  f'Cfeed vdd vss {package["c_pf"]}p']
    lines.append(fixture.inverter)
    decap_cells = DECAP_CELLS_PER_CLUSTER if use_decap else 0
    if decap_cells:
        lines.append(fixture.decap)
    lines.extend(f'Rmesh{i} {r.first} {r.second} {r.ohms * mesh_multiplier:.17g}'
                 for i, r in enumerate(fixture.segments))
    n_cluster = len(clusters)
    outputs = [f'out{i}' for i in range(n_cluster)]
    supply_nodes, ground_nodes = zip(*clusters, strict=True)
    for i, ((vdd, vss), skew, out) in enumerate(zip(clusters, skews, outputs, strict=True)):
        delay = PULSE_DELAY_PS + skew
        input_return = '0' if package is None else vss
        lines += [f'Vin{i} in{i} {input_return} PULSE(0 {pdn.VDD} {delay}p {PULSE_EDGE_PS}p {PULSE_EDGE_PS}p '
                  f'{PULSE_HIGH_PS}p {pulse_period_ns}n)',
                  f'Xinv{i} in{i} {out} {vdd} {vss} INV_X4', f'Cload{i} {out} {vss} {CLUSTER_LOAD_F:g}']
        lines.extend(f'Xdecap{i}_{j} {vdd} {vss} DECAP_X8' for j in range(decap_cells))
    columns = ('i(vdd)', *(f'v({node})' for node in (*supply_nodes, *ground_nodes, *outputs)))
    if package is not None:
        columns += ('v(vdd)', 'v(vss)')
        lines.append('.save ' + ' '.join(columns))
    work = spice.simulate(name, '\n'.join(lines), [
        f'tran {step_ps}p {stop_ns}n 0 {step_ps}p', 'wrdata transient.dat ' + ' '.join(columns),
    ], timeout=60 if package is None else 180)
    rows = _table(work / 'transient.dat', 'time', columns)
    check_scale(rows[0][0], 0)
    check_scale(rows[-1][0], stop_ns * 1e-9)
    if max(b[0] - a[0] for a, b in pairwise(rows)) > step_ps * 1e-12 * (1 + 1e-6):
        raise ValueError('Transient sampling exceeded the maximum step')
    waves = list(zip(*rows, strict=True))
    supply_waves = waves[2:2 + n_cluster]
    ground_waves = waves[2 + n_cluster:2 + 2 * n_cluster]
    output_waves = waves[2 + 2 * n_cluster:2 + 3 * n_cluster]
    for i, (wave, ground) in enumerate(zip(output_waves, ground_waves, strict=True)):
        local_swing = [v - vss for v, vss in zip(wave, ground, strict=True)]
        logic = [v > pdn.VDD / 2 for v in local_swing]
        _require(min(local_swing) < 0.1 * pdn.VDD and logic[0] and logic[-1]
                 and sum(a != b for a, b in pairwise(logic)) == 2, 'switching_activity',
                 f'{name}: cluster {i} did not complete one switching cycle')
    # SPICE current flows into the ideal source. Subtract the initial
    # quiescent current from the supplied charge over the settled cycle.
    total = -math.fsum((b[0] - a[0]) * (a[1] + b[1]) / 2 for a, b in pairwise(rows))
    switched = total + rows[0][1] * (rows[-1][0] - rows[0][0])
    _require(switched > 0 and total > 0, 'switched_charge', f'{name}: nonpositive supply charge')
    row = dict(skew_ps=list(skews), decap_count=n_cluster * decap_cells,
               **_rail_droop_metrics(waves[0], supply_waves, ground_waves),
               total_supply_charge_c=total, switched_charge_c=switched)
    if package is not None:
        # Compare the die entry and cluster rail pairs at the same sample.
        die_span = tuple(vdd - vss for vdd, vss in zip(*waves[-2:], strict=True))
        row['peak_on_die_mesh_drop_mv'] = 1e3 * max(
            die - (vdd - vss) for supply, ground in zip(supply_waves, ground_waves, strict=True)
            for die, vdd, vss in zip(die_span, supply, ground, strict=True))
        # Compare charge over the original cycle duration. The extra settling
        # time measures the switching charge and would otherwise amplify idle leakage.
        row['integrated_supply_charge_c'] = total
        row['total_supply_charge_c'] = switched - rows[0][1] * TRANSIENT_STOP_NS * 1e-9
    return row


def _droop_limit(row):
    if 'peak_on_die_mesh_drop_mv' in row:
        mesh_drop = row['peak_on_die_mesh_drop_mv']
        _require(mesh_drop <= MESH_DROP_LIMIT_MV, 'dynamic_ir_limit',
                 f'On-die mesh drop {mesh_drop:.6g} mV exceeds {MESH_DROP_LIMIT_MV} mV')
    droop = row['peak_total_droop_mv']
    _require(droop <= IR_LIMIT_MV, 'dynamic_ir_limit', f'{droop:.6g} mV exceeds {IR_LIMIT_MV} mV')


def _decap_reduction(sync, with_decap):
    reduction = 1 - with_decap['peak_total_droop_mv'] / sync['peak_total_droop_mv']
    _require(reduction >= DECAP_REDUCTION, 'decap_mitigation', f'Synchronous decap reduction {reduction:.6g}')
    return reduction


def run_transient_ir_suite(work):
    """Run four switching scenarios in an empty work directory.

    The parallel DECAP_X8 cell count per cluster is a "project value".
    """
    with _spice_session(work) as spice:
        return _run_transient_ir_suite(spice, _transient_fixture())


def _run_transient_ir_suite(spice, fixture):
    rows = {name: _transient_case(spice, name, fixture, skews, decap)
            for name, (skews, decap) in SCENARIOS.items()}
    sync, sync_decap, staggered, staggered_decap = (rows[name] for name in SCENARIOS)
    decap_reduction = _decap_reduction(sync, sync_decap)
    stagger_reduction = 1 - staggered['peak_total_droop_mv'] / sync['peak_total_droop_mv']
    _require(stagger_reduction >= STAGGER_REDUCTION, 'staggered_mitigation',
             f'Staggered switching reduction {stagger_reduction:.6g}')
    _require(staggered_decap['peak_total_droop_mv']
             <= min(sync_decap['peak_total_droop_mv'], staggered['peak_total_droop_mv']),
             'combined_mitigation', 'Staggered switching with decap must give the lowest peak droop')
    _droop_limit(staggered_decap)
    for name, row in rows.items():
        errors = {key: _relative(row[key], sync[key]) for key in ('total_supply_charge_c', 'switched_charge_c')}
        _require(max(errors.values()) <= CHARGE_RTOL, 'switched_charge',
                 f'{name}: greatest charge difference {max(errors.values()):.6g}')
        row['charge_relative_errors'] = errors
    feed = (dict(feed_ohm_per_rail=PACKAGE_FEED_OHM) if fixture.package is None else
            dict(package=fixture.package, on_die_mesh_drop_limit_mv=MESH_DROP_LIMIT_MV,
                 stop_ns=PACKAGE_STOP_NS, charge_reference_ns=TRANSIENT_STOP_NS))
    return dict(provenance='project value', supply_v=pdn.VDD, resistive_corner='high', **feed,
                input_edge_ps=PULSE_EDGE_PS, max_step_ps=TRANSIENT_STEP_PS,
                decap_bank=dict(cell='DECAP_X8', cells_per_cluster=DECAP_CELLS_PER_CLUSTER, provenance='project value'),
                load_f_per_cluster=CLUSTER_LOAD_F, mesh_segments=len(fixture.segments),
                cluster_rail_nodes=fixture.clusters, resistance={name: float(value) for name, value in fixture.resistance.items()},
                scenarios=rows, synchronous_decap_reduction=decap_reduction, staggered_reduction=stagger_reduction,
                droop_limit_mv=IR_LIMIT_MV)


def _canonical(record):
    return (json.dumps(record, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
            + '\n').encode('utf-8')


def _digest(raw):
    return sha256(raw).hexdigest()


def _seal(record):
    return _canonical({**record, 'receipt_sha256': _digest(_canonical(record))})


def _decode(raw):
    record = parse_json(raw)
    if (not isinstance(record, dict) or type(record.get('schema_version')) is not int
            or record['schema_version'] != SCHEMA):
        raise ValueError('Unexpected receipt schema')
    record.pop('receipt_sha256', None)
    if _seal(record) != raw:
        raise ValueError('Receipt encoding or SHA-256 differs')
    return record


def _publish(out, raw):
    # The shared publisher pins O_DIRECTORY | O_NOFOLLOW descriptors,
    # checks trusted_parent, locks with flock and uses RENAME_NOREPLACE.
    with stage_output(out) as stage:
        write_private_file(stage / RECEIPT, raw)


def _receipt_bytes(path):
    out = safe_path(path)
    with open_directory(out.parent) as parent_fd:
        trusted_parent(parent_fd)
        with open_entry(parent_fd, out.name, directory=True) as receipt_fd:
            private_entry(os.fstat(receipt_fd), 0o700)
            if os.listdir(receipt_fd) != [RECEIPT]:
                raise ValueError('Unexpected receipt directory contents')
            raw = read_file(receipt_fd, RECEIPT, limit=RECEIPT_LIMIT, private=True)
            private_entry(os.fstat(receipt_fd), 0o700)
            if not os.path.samestat(out.lstat(), os.fstat(receipt_fd)):
                raise ValueError('Receipt directory changed during read')
            return raw


def _refused(action, errors):
    try:
        action()
    except errors:
        return 2
    raise Regression('hardening_probes', 'An unsafe receipt operation was accepted')


def _hardening_probes(work):
    raw = _seal({'schema_version': SCHEMA})
    out = work / 'valid'
    _publish(out, raw)
    _require(_receipt_bytes(out) == raw, 'hardening_probes', 'Private receipt round trip changed its bytes')
    results = {'existing_output': _refused(lambda: _publish(out, b'overwrite'), (FileExistsError,))}
    _require(_receipt_bytes(out) == raw, 'hardening_probes', 'No-clobber publication changed the original')
    alias = work / 'alias'
    alias.symlink_to(out, target_is_directory=True)
    results['directory_symlink'] = _refused(lambda: _receipt_bytes(alias / '..' / out.name), (ValueError,))
    untrusted = work / 'untrusted'
    untrusted.mkdir(mode=0o700)
    untrusted.chmod(0o777)
    results['world_writable_parent'] = _refused(lambda: _publish(untrusted / 'out', raw), (ValueError,))
    untrusted.chmod(0o775)
    with patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=['another_member'])):
        results['shared_group_parent'] = _refused(lambda: _publish(untrusted / 'out', raw), (ValueError,))
    reader = work / 'reader'
    reader.mkdir(mode=0o700)
    (reader / RECEIPT).symlink_to(out / RECEIPT)
    results['file_symlink'] = _refused(lambda: _receipt_bytes(reader), (ValueError,))
    (out / RECEIPT).chmod(0o640)
    results['file_mode'] = _refused(lambda: _receipt_bytes(out), (ValueError,))
    (out / RECEIPT).chmod(0o600)
    out.chmod(0o750)
    results['directory_mode'] = _refused(lambda: _receipt_bytes(out), (ValueError,))
    malformed = {
        'utf8': b'{"value":"\xff"}\n',
        'duplicate_key': b'{"schema_version":1,"schema_version":1}\n',
        'nonfinite': b'{"schema_version":1,"value":1e999}\n',
        'boolean_schema_version': _seal({'schema_version': True}),
        'checksum': raw.replace(b'"receipt_sha256":"', b'"receipt_sha256":"0'),
    }
    for name, value in malformed.items():
        results[name] = _refused(lambda: _decode(value), (ValueError,))
    return dict(status=2, probes=results)


def _tamper_kf(work):
    # Restrict the mutation to the nfet_core_x model in the TT wrapper.
    tt = tt_section(MC)
    nmos, pmos = tt.split('.subckt pfet_core_x', maxsplit=1)
    nmos, count = re.subn(r'(?m)^(\+ kf=)([^\s]+)$',
                         lambda match: match[1] + f'{10 * float(match[2]):.17g}', nmos)
    if count != 1:
        raise ValueError('Expected exactly one nfet_core TT kf to mutate')
    fake = work / 'changed-mc.lib'
    fake.write_text(nmos + '.subckt pfet_core_x' + pmos, encoding='utf-8')
    return fake


def _control_fault(name, spice, *, fixture=None, synchronous=None):
    if name == 'noise_kf_tamper':
        _mos_case(spice, _tamper_kf(spice.work), 'n', *MOS_SIZES_NM[0], 1, parse_library(tt_section(CORE))['n'])
    elif name == 'resistor_temp_mismatch':
        _resistor_case(spice, *RESISTORS_NM[0], 'typ', 125, reference_c=ROOM_C)
    elif name == 'excessive_pdn_resistance':
        multiplier = FAULT_MESH_MULTIPLIER if fixture.package is None else 6
        _droop_limit(_transient_case(spice, name, fixture, STAGGERED, True, mesh_multiplier=multiplier))
    elif name == 'disabled_decap_control':
        if synchronous is None:
            synchronous = _transient_case(spice, 'sync_baseline', fixture, SYNC, False)
        _decap_reduction(synchronous, _transient_case(spice, name, fixture, SYNC, False))
    else:
        raise ValueError(f'Unknown control {name}')


def _run_control(name, work, *, fixture=None, synchronous=None):
    if name == 'hardening_probes':
        return _hardening_probes(work)
    if fixture is None and name in ('excessive_pdn_resistance', 'disabled_decap_control'):
        fixture = _transient_fixture()
    gates = dict(zip(CONTROL_NAMES[:4], ('mos_flicker_and_corner', 'resistor_4ktr',
                                        'dynamic_ir_limit', 'decap_mitigation'), strict=True))
    try:
        with _spice_session(work) as spice:
            _control_fault(name, spice, fixture=fixture, synchronous=synchronous)
    except Regression as failure:
        if failure.gate != gates[name]:
            raise
        return dict(status=1, gate=failure.gate, detail=failure.detail)
    raise Regression(name, 'Planted fault escaped its acceptance gate')


def _input_digests():
    paths = (CORE, MC, PASSIVE, LIB / 'zpdk45_hvt.lib', LIB / 'zpdk45_thkox.lib', OTA_DESIGN,
             Path(__file__).resolve(), Path(pdn.__file__), Path(utility.__file__), Path(stdcells.__file__),
             Path(netlist.__file__), ROOT / 'tech/stack.json', ROOT / 'tech/extraction_corners.json',
             ROOT / 'env/tools.lock.json')
    if kit_version() >= (6, 0):
        paths += (PACKAGE,)
    return {path.relative_to(ROOT).as_posix(): _digest(path.read_bytes()) for path in paths}


def _measure(*, run_controls):
    inputs = _input_digests()
    with TemporaryDirectory(prefix='zpdk45-noise-ir-') as directory, _spice_session(Path(directory)) as spice:
        work = Path(directory)
        simulator = dict(version=NGSPICE_VERSION, sha256=_digest(Path(spice.binary).read_bytes()), omp_thread_limit=1)
        noise = _run_noise_suite(spice)
        fixture = _transient_fixture()
        package_digest = fixture.package['sha256'] if fixture.package is not None else None
        if package_digest != inputs.get(PACKAGE.relative_to(ROOT).as_posix()):
            raise ValueError('Package input changed during measurement')
        transient = _run_transient_ir_suite(spice, fixture)
        controls = {}
        if run_controls:
            sync = transient['scenarios']['sync_no_decap']
            for name in CONTROL_NAMES:
                folder = work / f'control-{name}'
                folder.mkdir()
                controls[name] = _run_control(name, folder, fixture=fixture, synchronous=sync)
    if inputs != _input_digests():
        raise ValueError('Inputs changed during measurement')
    return dict(schema_version=SCHEMA, simulator=simulator, input_sha256=inputs,
                noise=noise, transient_ir=transient, controls=controls)


def capture(out, *, run_controls=False):
    """Measure and publish a new receipt under an existing trusted parent."""
    out = safe_path(out)
    with open_directory(out.parent) as parent_fd:
        trusted_parent(parent_fd)
        if out.name in os.listdir(parent_fd):
            raise FileExistsError('Receipt path already exists')
    raw = _seal(_measure(run_controls=run_controls))
    if len(raw) > RECEIPT_LIMIT:
        raise ValueError('Receipt exceeds the size limit')
    _publish(out, raw)
    return _digest(raw)


def verify(receipt):
    """Verify receipt integrity, then independently rerun the recorded suites."""
    raw = _receipt_bytes(receipt)
    record = _decode(raw)
    controls = record.get('controls')
    if not isinstance(controls, dict) or controls and set(controls) != set(CONTROL_NAMES):
        raise ValueError('Unexpected receipt control inventory')
    if record.get('input_sha256') != _input_digests():
        raise Regression('receipt_inputs', 'Current inputs differ from the captured inputs')
    current = _seal(_measure(run_controls=bool(controls)))
    _require(raw == current, 'receipt_replay', 'Live measurements differ from the captured receipt')
    return _digest(raw)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    take = commands.add_parser('capture', help='measure and publish a receipt', allow_abbrev=False)
    take.add_argument('--out', required=True, type=Path)
    take.add_argument('--run-controls', action='store_true')
    replay = commands.add_parser('verify', help='verify and replay a receipt', allow_abbrev=False)
    replay.add_argument('--receipt', required=True, type=Path)
    control = commands.add_parser('control', help='run one planted control and return its verdict', allow_abbrev=False)
    control.add_argument('name', choices=CONTROL_NAMES)
    args = parser.parse_args(argv)
    try:
        if args.command == 'capture':
            checksum = capture(args.out, run_controls=args.run_controls)
        elif args.command == 'verify':
            checksum = verify(args.receipt)
        else:
            with TemporaryDirectory(prefix='zpdk45-noise-ir-control-') as directory:
                verdict = _run_control(args.name, Path(directory))
            print(_canonical(verdict).decode('utf-8'), end='')
            return verdict['status']
    except Regression as failure:
        print(f'FAIL: {failure}', file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as failure:
        print(f'Refused: {failure}', file=sys.stderr)
        return 2
    print(f'PASS: receipt SHA-256 {checksum}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
