# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Select one set of conditions for a guarded core circuit check."""
from dataclasses import dataclass
from pathlib import Path
import re

from examples.analog.schematic import selectors
from generators.klayout import netlist_ref
from generators.symbols.generate import wrapper_name


TEMPERATURES_C = (-40, 27, 125)
CORE_DEVICES = frozenset(('nfet_core', 'pfet_core'))
PASSIVE_DEVICES = frozenset(('res_poly', 'cap_mom'))
REFUSED_MOS = {
    'nfet_hvt': 'HIGH_THRESHOLD_MOS',
    'pfet_hvt': 'HIGH_THRESHOLD_MOS',
    'nfet_thkox': 'THICK_OXIDE_MOS',
    'pfet_thkox': 'THICK_OXIDE_MOS',
}
PLAIN_DECIMAL = re.compile(r'-?[0-9]+(?:\.[0-9]+)?')
REFUSED_CARDS = {
    '.lib': 'CIRCUIT_LIBRARY_SELECTOR',
    '.inc': 'CIRCUIT_INCLUDE',
    '.include': 'CIRCUIT_INCLUDE',
    '.temp': 'CIRCUIT_TEMPERATURE',
    '.model': 'LOCAL_MODEL_DEFINITION',
}


@dataclass(frozen=True)
class Condition:
    corner: str
    temperature_c: int


def _require_section(path, section):
    """Require one complete definition of the selected section."""
    current = None
    seen = False
    label = f'{path.name} {section}'
    with path.open(encoding='utf-8') as library:
        for line in library:
            words = line.lower().split(maxsplit=2)
            if len(words) == 2 and words[0] == '.lib':
                name = words[1]
                if name == section:
                    if seen:
                        raise ValueError(f'DUPLICATE_INSTALLED_SECTION: {label}')
                    if current is not None:
                        raise ValueError(f'INVALID_INSTALLED_SECTION: {label}')
                    seen = True
                if current == section:
                    raise ValueError(f'INVALID_INSTALLED_SECTION: {label}')
                current = name
            elif words and words[0] == '.endl':
                if current == section and words not in (['.endl'], ['.endl', section]):
                    raise ValueError(f'INVALID_INSTALLED_SECTION: {label}')
                current = None
    if current == section:
        raise ValueError(f'INVALID_INSTALLED_SECTION: {label}')
    if not seen:
        raise ValueError(f'MISSING_INSTALLED_SECTION: {label}')


def select(point, kit):
    """Return the two installed-library cards followed by the temperature card."""
    if type(point) is not Condition:
        raise ValueError('EXPECTED_ONE_CONDITION')
    if type(point.corner) is not str:
        raise ValueError('UNSUPPORTED_MOS_CORNER')
    try:
        pair = selectors(point.corner)
    except ValueError:
        raise ValueError('UNSUPPORTED_MOS_CORNER') from None
    if type(point.temperature_c) is not int or point.temperature_c not in TEMPERATURES_C:
        raise ValueError('UNSUPPORTED_TEMPERATURE')

    directory = Path(kit).resolve() / 'libs.tech/ngspice'
    cards = []
    for name, section in pair:
        path = directory / name
        if not path.is_file():
            raise ValueError(f'MISSING_INSTALLED_LIBRARY: {name}')
        if not path.resolve().is_relative_to(directory):
            raise ValueError(f'LIBRARY_OUTSIDE_INSTALLATION: {name}')
        if not str(path).isprintable() or any(c in str(path) for c in "\"'\\;$"):
            raise ValueError(f'INVALID_INSTALLED_LIBRARY_PATH: {name}')
        _require_section(path, section)
        cards.append(f'.lib "{path}" {section}')
    return (*cards, f'.temp {point.temperature_c}')


def _refuse_directive(tag):
    raise ValueError(f'{REFUSED_CARDS.get(tag, "UNSUPPORTED_CIRCUIT_DIRECTIVE")}: {tag}')


def _cards(text):
    """Read card boundaries using the flat parser's plus continuation syntax."""
    cards = []
    for raw in text.replace('\r\n', '\n').split('\n'):
        line = raw.strip(' \t')
        if not line:
            continue
        if not line.replace('\t', '').isprintable():
            raise ValueError('UNSUPPORTED_CIRCUIT_TEXT')
        if line.endswith('\\'):
            raise ValueError('UNSUPPORTED_CONTINUATION')
        if line.startswith('*#'):
            raise ValueError('UNSUPPORTED_CIRCUIT_DIRECTIVE: *#')
        if line.startswith('*'):
            continue
        if not line.isascii():
            raise ValueError('UNSUPPORTED_CIRCUIT_TEXT')
        if line.startswith('+'):
            continued = line[1:].split()
            if continued and continued[0].startswith('.'):
                _refuse_directive(continued[0].lower())
            if not cards or not continued:
                raise ValueError('ORPHAN_OR_EMPTY_CONTINUATION')
            cards[-1].extend(continued)
        else:
            cards.append(line.split())
    return cards


def _check_instance(words, models, guarded):
    form = words[0][0]
    if form == 'x':
        raise ValueError(f'LOWERCASE_INSTANCE_PREFIX: {words[0]}')
    parameter_start = next((i for i, word in enumerate(words) if '=' in word), len(words))
    if form == 'X':
        model = words[parameter_start - 1]
    elif form in ('M', 'm') and len(words) >= 6:
        model = words[5]
    else:
        raise ValueError(f'UNSUPPORTED_CIRCUIT_DEVICE: {words[0]}')

    spelling = model.lower()
    contract = guarded.get(spelling) or models.get(spelling)
    if contract is not None:
        device = contract['name']
        if device in REFUSED_MOS:
            raise ValueError(f'{REFUSED_MOS[device]}: {model}')
        if device in CORE_DEVICES:
            if form in ('M', 'm') and spelling in models:
                raise ValueError(f'DIRECT_TYPICAL_MOS: {model}')
            if form != 'X' or model != wrapper_name(contract):
                raise ValueError(f'GUARDED_CORE_MOS_REQUIRED: {model}')
    if form != 'X' or (model not in PASSIVE_DEVICES and
                       (contract is None or contract['name'] not in CORE_DEVICES)):
        raise ValueError(f'UNSUPPORTED_CIRCUIT_DEVICE: {model}')

    for token in words[parameter_start:]:
        key, _, value = token.partition('=')
        if not netlist_ref.IDENT.fullmatch(key):
            raise ValueError('UNSUPPORTED_DEVICE_PARAMETER')
        if contract is not None:
            if key.upper() not in contract['parameters']:
                raise ValueError(f'UNSUPPORTED_DEVICE_PARAMETER: {key}')
            if not key.islower():
                raise ValueError(f'NONLOWERCASE_MOS_PARAMETER: {key}')
        if not PLAIN_DECIMAL.fullmatch(value):
            raise ValueError(f'EXPECTED_LITERAL_DEVICE_VALUE: {key}')


def validate_circuit(text, *, root=netlist_ref.ROOT):
    """Return the flat reference for one selector-free, generated-form subcircuit."""
    models = {c['spice_model'].lower(): c for c in netlist_ref.contracts(root)}
    guarded = netlist_ref.guarded_contracts(devices=models.values())
    cell = None
    for words in _cards(text):
        tag = words[0].lower()
        if tag == '.subckt':
            if len(words) < 3 or not netlist_ref.IDENT.fullmatch(words[1]):
                raise ValueError('INVALID_SUBCKT')
            name = words[1].lower()
            if name in guarded or name in PASSIVE_DEVICES:
                raise ValueError(f'LOCAL_WRAPPER_SHADOW: {words[1]}')
            if cell is not None:
                raise ValueError('EXPECTED_ONE_SUBCKT')
            cell = words[1]
        elif tag == '.ends':
            if len(words) != 2:
                raise ValueError('INVALID_ENDS')
        elif tag.startswith('.'):
            _refuse_directive(tag)
        else:
            _check_instance(words, models, guarded)
    if cell is None:
        raise ValueError('EXPECTED_ONE_SUBCKT')

    reference, ignored = netlist_ref.parse(text, cell, root)
    if ignored:
        raise ValueError('UNSUPPORTED_CIRCUIT_DIRECTIVE')
    if not any(device['device'] in CORE_DEVICES for device in reference['devices']):
        raise ValueError('EXPECTED_GUARDED_CORE_MOS')
    return reference


def select_for_circuit(point, kit, text, *, root=netlist_ref.ROOT):
    """Return the condition cards after validating the supplied circuit."""
    cards = select(point, kit)
    validate_circuit(text, root=root)
    return cards
