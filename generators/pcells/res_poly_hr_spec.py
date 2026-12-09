"""Predictive high-resistance field-poly device specification."""

from copy import deepcopy
import json
import os


RES_POLY_HR_SPEC = {
    'schema_version': 1,
    'name': 'res_poly_hr',
    'release': '4.0',
    'description': 'Unsilicided high-resistance field poly with a contacted substrate terminal.',
    'terminals': [
        {'name': 'a', 'role': 'resistor end', 'layer': 'metal1'},
        {'name': 'b', 'role': 'resistor end', 'layer': 'metal1'},
        {'name': 'sub', 'role': 'substrate tap', 'layer': 'metal1'},
    ],
    'parameters': {
        'W': {'type': 'number', 'unit': 'nm', 'min': 100, 'max': 5000, 'grid': {'rule': 'GRID.1'}},
        'L': {'type': 'number', 'unit': 'nm', 'min': 500, 'max': 200000, 'grid': {'rule': 'GRID.1'}},
    },
    'layers': ['poly', 'polyres', 'contact', 'metal1', 'active', 'pwell', 'pimplant'],
    'sblk_layer': 'polyres',
    'rsh_ohm_sq': 1500.0,
    'tc1': 0.001,
    'tc2': 0.000001,
    'corner_multipliers': {'low': 0.8, 'typ': 1.0, 'high': 1.2},
    'bottom_plate': {
        'stack': 'tech/stack.json',
        'reference': 'field_oxide_reference',
        'method': ('Field oxide parallel-plate area plus isolated-poly edge capacitance '
                   'from the project extractor.'),
    },
    'range_policy': ("Project value. Draw the body on the technology's polyres silicide-block "
                     'layer with contacted silicided heads. Dimensions use the supported '
                     'field-poly layout range.'),
    'basis': ('PROJECT_VALUE. A nominal 1500 ohms per square gives megohm-scale resistance in a '
              'compact body for predictive analog design. The temperature coefficients (per '
              'degree Celsius and its square) model a mild positive slope at 27 degrees Celsius. '
              'The corners explore a symmetric 20 percent sheet-resistance spread. These are '
              'engineering assumptions without a process fit.'),
}


def load_res_poly_hr_spec():
    """Return a fresh device contract for parameter validation."""
    return deepcopy(RES_POLY_HR_SPEC)


def write_res_poly_hr_json(path):
    """Export the resistor contract to a new JSON file."""
    data = json.dumps(RES_POLY_HR_SPEC, indent=2) + '\n'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o666), 'w', encoding='utf-8') as stream:
        stream.write(data)
