# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent contract oracle for generated views and native netlists."""
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
import re

from generators.pcells.passive import DiodeInputs, PassiveInputs
from generators.pcells.tapvia import Inputs

ROOT = Path(__file__).resolve().parents[2]

# Generated records have braced fields that can span lines. An escaped closing
# brace is field data, and quotes belong to the property syntax inside K.
_BRACED_FIELD = r'\{(?:[^}\\]|\\[\s\S])*\}'
_RECORD_HEAD = r'(?P<tag>[A-Za-z])(?=[^\S\n]|\{)[^{}\n]*'
_SYMBOL_RECORD = re.compile(
    rf'[^\S\n]*(?:\#[^\n]*|{_RECORD_HEAD}'
    rf'(?P<field>{_BRACED_FIELD})(?:[^{{}}\n]*{_BRACED_FIELD})*[^{{}}\n]*)?(?:\n|\Z)'
)
_EMBEDDED_RECORD = re.compile(rf'\n[^\S\n]*{_RECORD_HEAD}\{{')
_PROPERTY = re.compile(
    r'\s*(?P<name>[^=\s"\\]+)'
    r'(?:\s*=\s*(?P<value>(?:[^\s"\\]|\\[\s\S]|"(?:[^"\\]|\\[\s\S])*")*))?(?=\s|\Z)'
)
_RANGE_ERROR = 'symbol parameter range differs from contract'


def number(value):
    return format(Decimal(str(value)).normalize(), 'f')


def specifications(contract, values=None, root=ROOT):
    if 'connections' in contract:
        bottom = values['bottom'] if values else contract['parameters']['bottom']['values'][0]
        top = values['top'] if values else contract['parameters']['top']['min']
        resolver = PassiveInputs(root, bottom, int(top))
    elif contract['name'].startswith('dio_'):
        resolver = DiodeInputs(root)
    else:
        resolver = Inputs(root)
    result = {}
    for name, spec in contract['parameters'].items():
        if 'reference' in spec:
            ref = spec['reference']
            spec = json.loads((root/'devices'/(ref['device']+'.json')).read_text())['parameters'][ref['parameter']]
        if spec['type'] == 'enum':
            result[name] = {'values': ','.join(spec['values'])}
        else:
            result[name] = {}
            if 'values' in spec:
                result[name]['values'] = ','.join(map(number, spec['values']))
            for key in ('grid',) if 'values' in spec else ('min', 'max', 'grid'):
                value = resolver.resolve(spec[key])
                result[name][key] = number(Decimal(value.numerator)/Decimal(value.denominator))
    return result


def _symbol_properties(text):
    text = text.replace('\r', '')
    fields = []
    offset = 0
    while offset < len(text):
        record = _SYMBOL_RECORD.match(text, offset)
        # A record start on a continuation line means the previous field
        # is missing its closing delimiter.
        if record is None or _EMBEDDED_RECORD.search(record[0]):
            raise ValueError(f'{_RANGE_ERROR}: malformed symbol record')
        if record['tag'] == 'K':
            fields.append(record['field'][1:-1])
        offset = record.end()
    if len(fields) != 1:
        raise ValueError(f'{_RANGE_ERROR}: expected one K record, found {len(fields)}')

    # Decode the enclosing field before reading its quoted property values.
    properties = re.sub(r'\\([\s\S])', r'\1', fields[0]).strip()
    offset = 0
    while offset < len(properties):
        assignment = _PROPERTY.match(properties, offset)
        if assignment is None:
            raise ValueError(f'{_RANGE_ERROR}: malformed K property')
        name = assignment['name']
        if name.startswith('zpdk45_'):
            value = re.sub(r'\\([\s\S])|"', r'\1', assignment['value'] or '')
            yield name.removeprefix('zpdk45_'), value
        offset = assignment.end()


def check_ranges(text, contract, root=ROOT):
    actual = list(_symbol_properties(text))
    expected = {name+'_'+key: value for name, spec in specifications(contract, root=root).items()
                for key, value in spec.items()}
    for key, count in Counter(key for key, _ in actual).items():
        if count > 1:
            raise ValueError(f'{_RANGE_ERROR}: duplicate zpdk45_{key} ({count} occurrences)')
    actual = dict(actual)
    for key, value in expected.items():
        if key not in actual:
            raise ValueError(f'{_RANGE_ERROR}: missing zpdk45_{key} (expected {value!r})')
        if actual[key] != value:
            raise ValueError(f'{_RANGE_ERROR}: zpdk45_{key}={actual[key]!r} (expected {value!r})')
    for key in actual.keys() - expected.keys():
        raise ValueError(f'{_RANGE_ERROR}: unexpected zpdk45_{key}={actual[key]!r}')


def device_expected(record, root=ROOT):
    path = Path('devices') / (record['contract'] + '.json')
    if (root / 'devices/thkox' / path.name).is_file():
        path = Path('devices/thkox') / path.name
    if (root / path).is_file():
        contract = json.loads((root / path).read_text())
    else:
        from generators.pcells.contracts import load_contracts
        contract = load_contracts(root)[record['contract']]
    flavor, values = record['flavor'], record['values']
    parts = [record['name']] + [record['nets'][t['name']] for t in contract['terminals']]
    model = contract.get('spice_model', contract['name'])
    parts.append(contract.get('spice_wrapper', model + '_x') if flavor == 'X' else model)
    for name, spec in contract['parameters'].items():
        if 'reference' in spec:
            ref = spec['reference']
            spec = json.loads((root/'devices'/(ref['device']+'.json')).read_text())['parameters'][ref['parameter']]
        value = values[name]
        if flavor in ('M', 'X') and spec['unit'] == 'nm':
            value = Decimal(str(value)) / Decimal(1000000000)
            if name == 'W':
                value *= Decimal(str(values['NF']))
        elif name == 'bottom' and 'connections' in contract:
            value = int(value[5:])
        value = value if isinstance(value, str) and spec['type'] == 'enum' else number(value)
        parts.append((name.lower() if flavor == 'X' else name) + '=' + value)
    return ' '.join(parts)


def normalize_device_line(line):
    if any(token in line for token in ('@', '{', '}', 'tcleval')):
        raise ValueError('unexpanded native expression')
    def expression(match):
        value = Decimal(1)
        for factor in match[1].split('*'):
            if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:e-[0-9]+)?', factor):
                raise ValueError('unsupported numeric expression')
            value *= Decimal(factor)
        return number(value)
    line = re.sub(r"'([^']*)'", expression, line)
    if "'" in line:
        raise ValueError('unexpanded quote')
    return line


def active_lines(text):
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith('*')]


def check_netlist(text, case, library_dir, root=ROOT, commands=()):
    """Expected selectors come from the case, never the symbol under test."""
    lines = active_lines(text)
    expected = [device_expected(record, root) for record in case['instances']]
    expected += ['.lib ' + str(Path(library_dir)/case['library']) + ' ' + case['section'], '.end']
    expected += list(commands)
    try:
        actual = [normalize_device_line(line) if line[0].upper() in ('M', 'X') else line for line in lines]
    except ValueError:
        return False
    return sorted(actual) == sorted(expected)


def swap_pins(text, first, second):
    lines = text.splitlines(keepends=True)
    d, s = [next(i for i, line in enumerate(lines) if line.startswith('B 5 ') and '{name='+pin+' ' in line)
            for pin in (first, second)]
    dbox, dattrs = lines[d].split(' {', 1)
    sbox, sattrs = lines[s].split(' {', 1)
    lines[d], lines[s] = sbox+' {'+dattrs, dbox+' {'+sattrs
    return ''.join(lines)


def swap_ds(text):
    return swap_pins(text, 'D', 'S')
