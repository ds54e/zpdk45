# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the same ngspice stimuli for both views of the predictive regulator."""
from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[3]
SPEC_PATH = ROOT/'checks/examples/ldo/spec.json'

# Version 1 fixes these project values. The deck and scorer both take their
# inputs from the checked document. A different contract needs its own version.
_SPEC_V1 = {
    'schema_version': 1,
    'basis': 'project values',
    'units': dict(voltage='V', current='A', capacitance='F', resistance='ohm',
                  time='s', frequency='Hz', phase='degree', temperature='degree Celsius'),
    'bounds': 'inclusive except low-frequency gain',
    'interface': dict(devices='core MOS', pass_device='pMOS', error_amplifier='transistor',
                      pins=['VIN', 'VSS', 'VREF', 'IBIAS', 'VOUT', 'FB'],
                      feedback='unity via external VOUT to FB link', vss_v=0, vref_v=.750,
                      bias_a=5e-6, bias_direction='into IBIAS', load_direction='out of VOUT',
                      output_cap_f=1e-10, output_series_ohm=1),
    'dc': dict(vin_v=[.90, .95, 1.00], load_a=[5e-6, 25e-6, 50e-6], accuracy_v=.015,
               line_span_v=.010, load_span_v=.015, iq_a=[0, 30e-6]),
    'dropout': dict(load_a=50e-6, vin_start_v=1.000, vin_stop_v=.750, vin_step_v=-.005,
                    threshold_v=.735, headroom_v=.150),
    'transient': dict(vin_v=.95, load_a=[5e-6, 50e-6, 5e-6], ramp_start_s=[5e-6, 15e-6],
                      ramp_duration_s=1e-7, stop_s=25e-6, max_step_s=1e-8, excursion_v=.075,
                      recovery_v=.015, recovery_s=5e-6),
    'ac': dict(vin_v=.95, load_a=[5e-6, 50e-6], frequency_hz=[1, 1e9], points_per_decade=20,
               low_frequency_gain_v_v_exclusive_min=1, descending_unity_crossings=1,
               phase_margin_deg=45),
    'cases': [dict(corner='tt', temperature_c=27, routed_rc='typ'),
              dict(corner='ss', temperature_c=125, routed_rc='high'),
              dict(corner='ff', temperature_c=-40, routed_rc='low')],
    'matched': dict(dc_v=.010, phase_margin_deg=10),
    'rationale': dict.fromkeys(('interface', 'dc', 'dropout', 'transient', 'ac', 'cases', 'matched'), str),
}

DC_VECTORS = {
    'vin_v': 'v(vin)-v(vss)', 'vss_v': 'v(vss)', 'vref_v': 'v(vref)-v(vss)',
    'ibias_v': 'v(ibias)-v(vss)', 'vout_v': 'v(vout)-v(vss)', 'fb_v': 'v(fb)-v(vss)',
    'vin_a': '-i(vvin)', 'vss_a': '-i(vvss)', 'vref_a': '-i(vvref)', 'bias_a': 'i(vbias)',
    'load_a': 'i(vload)', 'fb_a': '-i(vfb)',
}
AC_VECTORS = {
    'vout_real': 'real(v(vout))', 'vout_imag': 'imag(v(vout))',
    'fb_real': 'real(v(fb))', 'fb_imag': 'imag(v(fb))',
}
IDENT = re.compile(r'[A-Za-z][A-Za-z0-9_]*')
CIRCUIT_DIRECTIVES = {'.subckt', '.ends', '.param'}


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'spec duplicate key: {key}')
        obj[key] = value
    return obj


def _check_spec(value, expected, path):
    if isinstance(expected, dict):
        if not isinstance(value, dict) or value.keys() != expected.keys():
            raise ValueError(f'{path}: unexpected or missing spec keys')
        for key in expected:
            _check_spec(value[key], expected[key], f'{path}.{key}')
    elif isinstance(expected, list):
        if not isinstance(value, list) or len(value) != len(expected):
            raise ValueError(f'{path}: wrong spec list')
        for i, (item, target) in enumerate(zip(value, expected)):
            _check_spec(item, target, f'{path}[{i}]')
    elif expected is str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{path}: missing rationale')
    elif ((type(value) not in (int, float) if isinstance(expected, float)
           else type(value) is not type(expected)) or value != expected):
        raise ValueError(f'{path}: expected {expected!r}')


def load_spec(path=SPEC_PATH):
    """Read the whole frozen contract, including units and case names."""
    spec = json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
    _check_spec(spec, _SPEC_V1, 'spec')
    return spec


@dataclass(frozen=True)
class Case:
    view: str
    corner: str
    temperature_c: int
    routed_rc: str | None


@dataclass(frozen=True)
class Acquisition:
    kind: str
    load_a: float | None = None


def select_case(spec, view, corner, temperature_c, routed_rc=None):
    if view not in ('schematic', 'extracted'):
        raise ValueError('unknown circuit view')
    for case in spec['cases']:
        if (corner, temperature_c) == (case['corner'], case['temperature_c']):
            expected_rc = case['routed_rc'] if view == 'extracted' else None
            if routed_rc != expected_rc:
                raise ValueError(f'{view} {corner}: expected routed RC {expected_rc!r}')
            return Case(view, corner, case['temperature_c'], expected_rc)
    raise ValueError('unknown LDO corner/temperature pair')


def acquisitions(spec):
    return (*(Acquisition('dc', load) for load in spec['dc']['load_a']),
            Acquisition('dropout', spec['dropout']['load_a']), Acquisition('transient'),
            *(Acquisition('ac', load) for load in spec['ac']['load_a']))


def _add_seconds(start, duration):
    return float(Decimal(str(start)) + Decimal(str(duration)))


def load_knots(spec):
    step = spec['transient']
    start_up, start_down = step['ramp_start_s']
    low, high, final = step['load_a']
    return ((0, low), (start_up, low), (_add_seconds(start_up, step['ramp_duration_s']), high),
            (start_down, high), (_add_seconds(start_down, step['ramp_duration_s']), final),
            (step['stop_s'], final))


def dc_axis(spec, acquisition):
    if acquisition.kind == 'dc':
        return spec['dc']['vin_v']
    sweep = spec['dropout']
    start, stop, step = (Decimal(str(sweep[f'vin_{key}_v'])) for key in ('start', 'stop', 'step'))
    return [float(start + i*step) for i in range(int((stop-start)/step)+1)]


def _subcircuit(text, cell, pins):
    """Keep the DUT inside its subcircuit and the deck controls in the bench."""
    if not isinstance(cell, str) or not IDENT.fullmatch(cell):
        raise ValueError('invalid LDO subcircuit name')
    lines = []
    section = None
    found = False
    for line in text.splitlines():
        words = line.strip().split()
        if not words or words[0].startswith('*'):
            lines.append(line)
            continue
        card = words[0].lower()
        if card == '.end' and section is None:
            continue
        if (line.rstrip().endswith('\\')
                or re.search(r'\b(?:temp|dtemp)\s*=', line, re.I)
                or (card.startswith('.') and card not in CIRCUIT_DIRECTIVES)):
            raise ValueError(f'unsupported DUT card {card!r}')
        if card == '.subckt':
            if section is not None or len(words) < 3:
                raise ValueError('invalid DUT subcircuit declaration')
            section = words[1].lower()
            if section == cell.lower():
                if found or [pin.upper() for pin in words[2:]] != pins:
                    raise ValueError('invalid LDO pin order or duplicate subcircuit')
                found = True
        elif section is None:
            raise ValueError('DUT card outside subcircuit')
        elif card == '.ends':
            if len(words) > 2 or (len(words) == 2 and words[1].lower() != section):
                raise ValueError('invalid DUT subcircuit end')
            section = None
        lines.append(line)
    if section is not None or not found:
        raise ValueError('missing complete LDO subcircuit')
    return '\n'.join(lines)


def _write_vectors(filename, vectors):
    return [*(f'let {column} = {expression}' for column, expression in vectors.items()),
            f'wrdata {filename} ' + ' '.join(vectors)]


def deck(spec, case, acquisition, circuit, cell, library_dir, token):
    """Return a batch deck that reads back the drives at the DUT boundary."""
    select_case(spec, case.view, case.corner, case.temperature_c, case.routed_rc)
    if acquisition not in acquisitions(spec):
        raise ValueError('unknown LDO acquisition or load')
    if not IDENT.fullmatch(token):
        raise ValueError('invalid batch token')
    library_dir = str(Path(library_dir).resolve())
    if any(char in library_dir for char in '"\r\n'):
        raise ValueError('invalid library directory')
    core = 'zpdk45_mc.lib' if case.corner == 'tt' else 'zpdk45_corner.lib'
    libraries = [f'.lib "{library_dir}/{core}" {case.corner}',
                 f'.lib "{library_dir}/zpdk45_passive.lib" typ']
    interface = spec['interface']
    dut = _subcircuit(circuit, cell, interface['pins'])
    kind = acquisition.kind
    load = acquisition.load_a
    control = ['.control', 'set noaskquit', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17']
    if kind in ('dc', 'dropout'):
        axis = dc_axis(spec, acquisition)
        vin = axis[0]
        step = Decimal(str(axis[1])) - Decimal(str(vin))
        control += [f'dc VVIN {vin} {axis[-1]} {step}']
    elif kind == 'transient':
        cfg = spec[kind]
        vin = cfg['vin_v']
        load = 'PWL(' + ' '.join(f'{t} {a}' for t, a in load_knots(spec)) + ')'
        control += [f"tran {cfg['max_step_s']} {cfg['stop_s']} 0 {cfg['max_step_s']}"]
    else:
        cfg = spec['ac']
        vin = cfg['vin_v']
        lo, hi = cfg['frequency_hz']
        control += ['op', 'let op_index = 0', 'setscale op_index',
                    *_write_vectors('op.dat', DC_VECTORS),
                    f"ac dec {cfg['points_per_decade']} {lo} {hi}"]
    control += _write_vectors('wave.dat', AC_VECTORS if kind == 'ac' else DC_VECTORS)
    control += [f'echo LDO_COMPLETE {token}', 'quit 0', '.endc']
    # The zero-volt meters report actual branch currents. The FB source
    # shorts the loop at DC and keeps the FB terminal and output load in
    # circuit during the small-signal voltage injection.
    sources = [
        f"VVSS vss 0 {interface['vss_v']}",
        f'VVIN vin vss {vin}',
        f"VVREF vref vss {interface['vref_v']}",
        f"IEXT vss bias_source {interface['bias_a']}",
        'VBIAS bias_source ibias 0',
        'VLOAD vout load_sink 0',
        f'ILOAD load_sink vss {load}',
        'VFB fb vout DC 0' + (' AC 1' if kind == 'ac' else ''),
        f"RESR vout cap {interface['output_series_ohm']}",
        f"COUT cap vss {interface['output_cap_f']}",
        'XDUT ' + ' '.join(pin.lower() for pin in interface['pins']) + ' ' + cell,
    ]
    return '\n'.join([f'LDO_BATCH {token}', *libraries, f'.temp {case.temperature_c}',
                      dut, *sources, *control, '.end', ''])
