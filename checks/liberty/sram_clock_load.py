"""Read the measured load and clock limits of the shipped 4×2 SRAM."""
from dataclasses import dataclass
from hashlib import sha256
import json
import math

from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.parse import parse

MASTER = 'ZPDK45_SRAM_4X2'
EDGES = ('rise', 'fall')
MODEL_FILES = ('zpdk45_mc.lib', 'zpdk45_corner.lib')
THRESHOLDS = {'input_threshold': 50, 'output_threshold': 50,
              'slew_lower_threshold': 20, 'slew_upper_threshold': 80}


@dataclass(frozen=True)
class ClockPin:
    rise_ff: float
    fall_ff: float
    capacitance_ff: float
    high_ps: float
    low_ps: float
    period_ps: float
    slew_limits_ps: tuple[float, float]


def clock_model(corner):
    return MODEL_FILES[0 if corner == 'tt' else 1]


def read_clock_pins(directory):
    """Check both views against the recorded CLK charge measurements."""
    record = json.loads((directory/'record.json').read_bytes())
    expected = {(corner, view) for corner in CORNERS for view in ('min', 'max')}
    units = record['units']
    if (record['master'] != MASTER or units['input_capacitance'] != 'fF'
            or units['liberty_capacitance'] != 'pF' or units['time'] != 'ns'
            or units['evidence_time'] != 'ps'):
        raise ValueError('Unexpected SRAM master or record units')
    files = {(row['corner'], row['view']): row for row in record['files']}
    if files.keys() != expected or len(record['files']) != len(expected):
        raise ValueError('Expected one SRAM minimum and maximum view per corner')
    samples = {}
    for row in record['bounds']['power']:
        case = row['case']
        if case['kind'] == 'capacitance' and case['pin'] == 'CLK':
            key = case['corner'], case['direction'], case['data_ps']
            value = row['evidence']['capacitance_ff']
            if key in samples or not math.isfinite(value) or value <= 0:
                raise ValueError(f'SRAM CLK {key}: invalid charge sample')
            samples[key] = value
    slews = record['grid']['slews_ps']
    if (len(slews) < 2 or any(not math.isfinite(s) or s <= 0 for s in slews)
            or sorted(set(slews)) != slews
            or samples.keys() != {(c, e, s) for c in CORNERS for e in EDGES for s in slews}):
        raise ValueError('Incomplete SRAM CLK capacitance grid')
    result = {}
    for corner, (voltage, temperature, tag) in CORNERS.items():
        rise, fall = [max(samples[corner, edge, slew] for slew in slews) for edge in EDGES]
        for view in ('min', 'max'):
            receipt = files[corner, view]
            name = f'zpdk45_sram__{tag}__{view}'
            if receipt['filename'] != name + '.lib':
                raise ValueError(f'{name}: unexpected SRAM view name')
            content = (directory/receipt['filename']).read_bytes()
            lib = parse(content.decode('ascii'))
            cell, = lib.children('cell')
            clk, = (pin for pin in cell.children('pin') if pin.args == ('CLK',))
            if (lib.args != (name,) or cell.args != (MASTER,)
                    or lib.attrs['capacitive_load_unit'] != ('1', 'pf')
                    or lib.attrs['time_unit'] != '1ns'
                    or float(lib.attrs['nom_voltage']) != voltage
                    or float(lib.attrs['nom_temperature']) != temperature
                    or any(float(lib.attrs[f'{key}_pct_{edge}']) != limit
                           for key, limit in THRESHOLDS.items() for edge in EDGES)
                    or clk.attrs.get('direction') != 'input' or clk.attrs.get('clock') != 'true'):
                raise ValueError(f'{name}/CLK: unexpected units, PVT or pin contract')
            caps = {edge: float(clk.attrs[edge+'_capacitance']) for edge in EDGES}
            caps['scalar'] = float(clk.attrs['capacitance'])
            for edge, cap in zip(caps, (rise, fall, max(rise, fall)), strict=True):
                if caps[edge] != cap / 1000:
                    raise ValueError(f'{name}/CLK {edge}: capacitance differs from the record')
            timing, = (arc for arc in clk.children('timing')
                       if arc.attrs.get('timing_type') == 'minimum_period')
            period, = timing.children('rise_constraint')
            period_ns, = period.attrs['values']
            pin = ClockPin(rise, fall, max(rise, fall),
                           float(clk.attrs['min_pulse_width_high']) * 1000,
                           float(clk.attrs['min_pulse_width_low']) * 1000,
                           float(period_ns) * 1000, (slews[0], slews[-1]))
            if corner in result and result[corner] != pin:
                raise ValueError(f'{name}/CLK: clock limits differ between views')
            if sha256(content).hexdigest() != receipt['sha256']:
                raise ValueError(f'{name}: SRAM Liberty digest differs from the record')
            result[corner] = pin
    return result


def design_load_ff(pins, wire_ff):
    if not math.isfinite(wire_ff) or wire_ff < 0:
        raise ValueError('Wire capacitance must be finite and nonnegative')
    return max(pin.capacitance_ff for pin in pins.values()) + wire_ff
