# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read and validate the shared SRAM macro interface."""
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
from itertools import product
import json
import math
from pathlib import Path
import re
from types import MappingProxyType

from generators.sram.family import FAMILY, Member

CONTRACT_PATH = Path(__file__).with_name('macro.json')
_IDENTIFIER = r'[A-Za-z_][A-Za-z0-9_]*'
_LIBRARY = rf'libs\.ref/{_IDENTIFIER}/'
_LEGACY_SHAPE = (1, 1, 4, 2)
_CONTROL_STATES = tuple(product((0, 1), repeat=2))
_RAIL_ROLES = {'primary_power', 'primary_ground'}

# Digests of the published contracts. Version 2 uses the canonical JSON
# encoding so validation can also accept an equivalent JSON representation.
# Keep these identities in sync with changes to the catalog or its template.
CATALOG_CONTRACT_SHA256 = {
    'ZPDK45_SRAM_4X2': '1f8de942626d3e4b60bd39c14c20fc5e1b4beec0984757058383031e798521de',
    'ZPDK45_SRAM_8X2': 'ac3f2376bc060e7826e5ca0eaa4d351eb1ea9415b35925943d952f2095123fd5',
    'ZPDK45_SRAM_8X4': 'ed5a05d614f87aefab2c8d6e77c4591ba46cd540979a13e0c01133257f95551f',
}


@dataclass(frozen=True)
class MacroContract:
    """The validated JSON data, its scalar port expansion and its file identity."""

    data: Mapping
    port_bits: Mapping[str, tuple[str, ...]]
    terminals: tuple[str, ...]
    sha256: str
    raw: bytes


def _fields(value, label, required, optional=''):
    required = set(required.split())
    if not isinstance(value, dict) or not required <= value.keys() <= required | set(optional.split()):
        raise ValueError(f'{label}: expected fields {", ".join(sorted(required))}'
                         + (f' (optional: {optional})' if optional else ''))


def _array(value, label):
    if not isinstance(value, list):
        raise ValueError(f'{label}: expected an array')
    return value


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _ports(data):
    word_width = data['bits_per_word']
    address_width = (data['words'] - 1).bit_length()
    requirements = {
        'clock': ('input', 1),
        'select': ('input', 1),
        'write_enable': ('input', 1),
        'word_address': ('input', address_width),
        'write_data': ('input', word_width),
        'read_data': ('output', word_width),
        'primary_power': ('inout', 1),
        'primary_ground': ('inout', 1),
    }
    bit_format = data['scalar_bit_format']
    if bit_format == '':
        bit_format = '%s%d'
    if not _matches(bit_format, r'%s[._\[\]<>():-]*%d[._\[\]<>():-]*'):
        raise ValueError(f'Invalid scalar bit format {bit_format!r}')
    closing = {'[': ']', '<': '>', '(': ')'}
    expected = []
    for char in bit_format:
        if char in closing:
            expected.append(closing[char])
        elif char in closing.values() and (not expected or char != expected.pop()):
            raise ValueError(f'Unbalanced brackets in scalar bit format {bit_format!r}')
    if expected:
        raise ValueError(f'Unbalanced brackets in scalar bit format {bit_format!r}')

    by_role, port_bits = {}, {}
    for port in _array(data['ports_in_order'], 'ports_in_order'):
        required = 'name direction width role'
        if isinstance(port, dict) and port.get('role') == 'read_data':
            required += ' max_capacitance_ff'
            limit = port.get('max_capacitance_ff')
            if type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0:
                raise ValueError('Read data requires a positive finite maximum capacitance')
        _fields(port, 'Port', required, 'range active')
        name, role, width = port['name'], port['role'], port['width']
        if not _matches(name, _IDENTIFIER):
            raise ValueError(f'Invalid port name {name!r}')
        if name in port_bits:
            raise ValueError(f'Duplicate port name {name}')
        if not isinstance(role, str) or role not in requirements:
            raise ValueError(f'{name}: unknown port role {role!r}')
        if role in by_role:
            raise ValueError(f'{name}: duplicate port role {role}')

        direction, expected_width = requirements[role]
        if port['direction'] != direction:
            raise ValueError(f'{name}: role {role} requires direction {direction}')
        if type(width) is not int or width != expected_width:
            if role == 'word_address':
                raise ValueError(f'{name}: depth {data["words"]} requires {address_width} address bits')
            raise ValueError(f'{name}: role {role} requires width {expected_width}')
        if role in ('select', 'write_enable'):
            active = port.get('active')
            if type(active) is not int or active not in (0, 1):
                raise ValueError(f'{name}: active level must be 0 or 1')
        elif 'active' in port:
            raise ValueError(f'{name}: active level only applies to select and write-enable pins')

        if width == 1:
            if 'range' in port:
                raise ValueError(f'{name}: scalar port has a bus range')
            bits = (name,)
        else:
            endpoints = port.get('range')
            if (not isinstance(endpoints, list) or any(type(index) is not int for index in endpoints)
                    or endpoints != [width - 1, 0]):
                raise ValueError(f'{name}: bus range must be descending [{width - 1}, 0]')
            left, right = endpoints
            bits = tuple(bit_format % (name, index) for index in range(left, right - 1, -1))
        by_role[role] = port
        port_bits[name] = bits

    missing = requirements.keys() - by_role.keys()
    if missing & _RAIL_ROLES:
        raise ValueError(f'Missing supply rail roles: {", ".join(sorted(missing & _RAIL_ROLES))}')
    if missing:
        raise ValueError(f'Missing port roles: {", ".join(sorted(missing))}')
    terminals = tuple(bit for bits in port_bits.values() for bit in bits)
    if len(set(terminals)) != len(terminals):
        raise ValueError('Duplicate scalar terminal name after bus expansion')
    # CDL readers compare port names case-insensitively.
    seen = {}
    for terminal in terminals:
        key = terminal.lower()
        if key in seen:
            raise ValueError(f'Scalar terminal names {seen[key]!r} and {terminal!r} '
                             'collide case-insensitively after bus expansion')
        seen[key] = terminal
    return by_role, port_bits, terminals


def _condition_states(condition, controls):
    """Resolve a conjunction of control pins or their negations on binary inputs."""
    if condition == 'always':
        return set(_CONTROL_STATES)
    if not isinstance(condition, str):
        raise ValueError(f'Invalid control condition {condition!r}')
    terms = []
    for term in condition.split('&'):
        term = term.strip()
        pin = term.removeprefix('!')
        if pin not in controls:
            raise ValueError(f'Unresolvable control condition {condition!r}: {term!r}')
        terms.append((controls.index(pin), int(not term.startswith('!'))))
    states = {state for state in _CONTROL_STATES
              if all(state[index] == level for index, level in terms)}
    if not states:
        raise ValueError(f'Unsatisfiable control condition {condition!r}')
    return states


def _modes(data, ports, controls):
    address = ports['word_address']['name']
    write_data = ports['write_data']['name']
    output = ports['read_data']['name']
    word = f'word[{address}]'
    actions = {
        'idle': ('hold', 'hold'),
        'write': (f'{word} <- {write_data}', 'hold'),
        'read': ('hold', word),
    }
    if data['address_encoding'] != 'unsigned_binary_lsb0':
        raise ValueError('Unsupported SRAM address encoding')
    if data['data_mapping'] != f'{write_data}[i] -> {word}[i] -> {output}[i]':
        raise ValueError('SRAM data mapping must preserve bit indices')
    if data['initial'] != {'words': 'unknown', output: 'unknown'}:
        raise ValueError('Initial SRAM words and output must be unknown')

    modes, selected = {}, {}
    for mode in _array(data['modes'], 'modes'):
        _fields(mode, 'Mode', f'name when storage {output}')
        name = mode['name']
        if not isinstance(name, str) or name not in actions or name in modes:
            raise ValueError(f'Invalid or duplicate SRAM mode {name!r}')
        if (mode['storage'], mode[output]) != actions[name]:
            raise ValueError(f'Mode {name}: invalid storage or output action')
        modes[name] = _condition_states(mode['when'], controls)
        for state in modes[name]:
            if state in selected:
                raise ValueError(f'Modes {selected[state]} and {name} overlap for {controls}={state}')
            selected[state] = name
    if modes.keys() != actions.keys() or selected.keys() != set(_CONTROL_STATES):
        raise ValueError('Incomplete SRAM modes: idle, read and write must cover all control inputs')
    for state, name in selected.items():
        select, write_enable = state
        expected = 'idle'
        if select == ports['select']['active']:
            expected = 'write' if write_enable == ports['write_enable']['active'] else 'read'
        if name != expected:
            raise ValueError(f'Mode {name} conflicts with control active levels for {controls}={state}')
    return modes


def _endpoint_bits(endpoint, ports, port_bits):
    if isinstance(endpoint, str):
        for port in ports:
            name = port['name']
            bits = port_bits[name]
            if endpoint in bits:
                return (endpoint,)
            if len(bits) > 1 and endpoint == f'{name}[*]':
                return bits
    raise ValueError(f'Unresolvable timing endpoint {endpoint!r}')


def _check_values(values, label, supported):
    if (not isinstance(values, list) or len(values) != len(supported)
            or any(not isinstance(value, str) for value in values) or set(values) != supported):
        raise ValueError(f'{label}: expected {", ".join(sorted(supported))}')


def _timing(data, ports, port_bits, controls, modes):
    clock = ports['clock']['name']
    sample = data['sample']
    _fields(sample, 'Sample', 'pin edge')
    edge = sample['edge']
    if sample['pin'] != clock or edge not in ('rising', 'falling'):
        raise ValueError('Sample must use the clock pin and a valid edge')
    timing = data['timing']
    _fields(timing, 'Timing', 'related_pin propagation input_checks input_check_types '
            'input_transitions clock_limits')
    if timing['related_pin'] != clock:
        raise ValueError('Timing related pin must resolve to the sample clock')
    _check_values(timing['input_check_types'], 'Input check types', {f'setup_{edge}', f'hold_{edge}'})
    _check_values(timing['input_transitions'], 'Input transitions', {'rise', 'fall'})
    _check_values(timing['clock_limits'], 'Clock limits',
                  {'min_pulse_width_high', 'min_pulse_width_low', 'minimum_period'})

    output = ports['read_data']
    covered = set()
    for arc in _array(timing['propagation'], 'Propagation arcs'):
        _fields(arc, 'Propagation arc', 'to type mode tables')
        bits = _endpoint_bits(arc['to'], (output,), port_bits)
        if arc['mode'] != 'read':
            raise ValueError(f'Output arc {arc["to"]} is only allowed in read mode, got {arc["mode"]!r}')
        if arc['type'] != f'{edge}_edge':
            raise ValueError(f'Output arc {arc["to"]} must use the sample edge')
        _check_values(arc['tables'], 'Propagation tables',
                      {'cell_rise', 'cell_fall', 'rise_transition', 'fall_transition'})
        if covered.intersection(bits):
            raise ValueError(f'Duplicate output arc for {arc["to"]}')
        covered.update(bits)
    if covered != set(port_bits[output['name']]):
        raise ValueError('Propagation arcs must cover every output bit')

    inputs = tuple(port for role, port in ports.items()
                   if port['direction'] == 'input' and role != 'clock')
    checked_states = {}
    for check in _array(timing['input_checks'], 'Input checks'):
        _fields(check, 'Input check', 'pin', 'modes when')
        if ('modes' in check) == ('when' in check):
            raise ValueError('An input check needs exactly one of modes or when')
        bits = _endpoint_bits(check['pin'], inputs, port_bits)
        if 'modes' in check:
            names = _array(check['modes'], 'Input check modes')
            if (not names or any(not isinstance(name, str) or name not in modes for name in names)
                    or len(names) != len(set(names))):
                raise ValueError(f'Unresolvable input check modes {names!r}')
            states = set().union(*(modes[name] for name in names))
        else:
            states = _condition_states(check['when'], controls)
        for bit in bits:
            previous = checked_states.setdefault(bit, set())
            if previous.intersection(states):
                raise ValueError(f'Duplicate or conflicting input check for {bit}')
            previous.update(states)
    if checked_states.keys() != {bit for port in inputs for bit in port_bits[port['name']]}:
        raise ValueError('Input checks must cover every data and control input bit')


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON field {key!r}')
        result[key] = value
    return result


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(map(_freeze, value))
    return value


def _catalog():
    members, libraries = {}, set()
    for member in FAMILY:
        if member.master in members:
            raise ValueError(f'Duplicate SRAM master {member.master}')
        if member.library in libraries:
            raise ValueError(f'Duplicate SRAM library identity {member.library}')
        if (type(member.words) is not int or type(member.bits_per_word) is not int
                or member.master != f'ZPDK45_SRAM_{member.words}X{member.bits_per_word}'):
            raise ValueError(f'SRAM master/shape disagreement for {member.master}')
        if not _matches(member.library, _LIBRARY):
            raise ValueError(f'Invalid SRAM library path {member.library!r}')
        members[member.master] = member
        libraries.add(member.library)
    return members


def member_names() -> tuple[str, ...]:
    """Return the fixed master names in catalog order."""
    return tuple(_catalog())


def array_master(contract):
    """Return the storage array name used in the generated layout and CDL."""
    words, bits = contract.data['words'], contract.data['bits_per_word']
    return 'SRAM_ARRAY' if (words, bits) == _LEGACY_SHAPE[2:] else f'SRAM_ARRAY_{words}X{bits}'


def _read_json(raw):
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)


def _encode_resolved(data):
    return (json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + '\n').encode('utf-8')


def _resolved_data(data, member: Member):
    data.update(version=2, master=member.master, library=member.library,
                words=member.words, bits_per_word=member.bits_per_word)
    bus_widths = {'word_address': (member.words - 1).bit_length(),
                  'write_data': member.bits_per_word, 'read_data': member.bits_per_word}
    for port in data['ports_in_order']:
        role = port['role']
        if role in bus_widths:
            width = bus_widths[role]
            port.update(width=width, range=[width - 1, 0])
        if role == 'read_data':
            port['max_capacitance_ff'] = member.output_load_ff
    return data


def _validate_shape(data):
    version = data['version']
    if type(version) is not int or version not in (1, 2):
        raise ValueError(f'Unsupported SRAM contract revision {version!r}')
    shape = tuple(data[key] for key in ('banks', 'ports', 'words', 'bits_per_word'))
    members = _catalog()
    sizes = {_LEGACY_SHAPE[2:]} if version == 1 else {
        (member.words, member.bits_per_word) for member in members.values()
    }
    if any(type(size) is not int for size in shape) or shape[:2] != (1, 1) or shape[2:] not in sizes:
        raise ValueError(f'Unsupported SRAM shape (banks, ports, words, bits per word): {shape}')
    master = data['master']
    if not _matches(master, _IDENTIFIER):
        raise ValueError(f'Invalid SRAM master {master!r}')
    member = members.get(master)
    if member and shape[2:] != (member.words, member.bits_per_word):
        raise ValueError(f'SRAM master/shape disagreement for {member.master}')
    if member is None and (version == 2 or _matches(master, r'ZPDK45_SRAM_[0-9]+X[0-9]+')):
        raise ValueError(f'Unknown SRAM master {master!r}')
    if version == 2 and shape == _LEGACY_SHAPE:
        raise ValueError(f'Unsupported SRAM contract revision {version} for {member.master}')
    return member


def _load_contract(raw):
    data = _read_json(raw)
    _fields(data, 'SRAM contract', 'version master library banks ports words bits_per_word '
            'ports_in_order scalar_bit_format address_encoding data_mapping sample initial modes timing')
    member = _validate_shape(data)
    if not _matches(data['library'], _LIBRARY):
        raise ValueError(f'Invalid SRAM library path {data["library"]!r}')

    ports, port_bits, terminals = _ports(data)
    controls = (ports['select']['name'], ports['write_enable']['name'])
    modes = _modes(data, ports, controls)
    _timing(data, ports, port_bits, controls, modes)
    if data['version'] == 2:
        output = ports['read_data']
        limit = output['max_capacitance_ff']
        # The template comparison allowed equal integer and float limits.
        output['max_capacitance_ff'] = member.output_load_ff
        identity = hashlib.sha256(_encode_resolved(data)).hexdigest()
        output['max_capacitance_ff'] = limit
        if limit != member.output_load_ff or identity != CATALOG_CONTRACT_SHA256.get(member.master):
            raise ValueError(f'Resolved SRAM contract differs from catalog member {member.master}')
    return MacroContract(_freeze(data), MappingProxyType(port_bits), terminals,
                         hashlib.sha256(raw).hexdigest(), raw)


def load_contract(path: str | Path = CONTRACT_PATH) -> MacroContract:
    """Load a legacy or resolved contract and hash the exact validated bytes."""
    return _load_contract(Path(path).read_bytes())


def validate_contract(contract: MacroContract) -> MacroContract:
    """Check the supplied fields against the bytes and return the validated snapshot."""
    _validate_shape(contract.data)
    if not isinstance(contract.raw, bytes):
        raise ValueError('SRAM contract raw data must be bytes')
    validated = _load_contract(contract.raw)
    if contract.sha256 != validated.sha256:
        raise ValueError('SRAM contract SHA-256 differs from its raw bytes')
    if contract.data != validated.data:
        raise ValueError('SRAM contract data differs from its raw bytes')
    if (tuple(contract.port_bits.items()) != tuple(validated.port_bits.items())
            or contract.terminals != validated.terminals):
        raise ValueError('SRAM contract scalar ports differ from its raw bytes')
    return validated


def resolve_member(master: str) -> MacroContract:
    """Resolve one catalog master to its immutable interface and JSON bytes."""
    members = _catalog()
    if not isinstance(master, str) or master not in members:
        raise ValueError(f'Unknown SRAM master {master!r}')
    member = members[master]
    raw = CONTRACT_PATH.read_bytes()
    template = _read_json(raw)
    if master == template['master']:
        contract = _load_contract(raw)
        output = next(port for port in contract.data['ports_in_order'] if port['role'] == 'read_data')
        if (template['library'], template['words'], template['bits_per_word'], output['max_capacitance_ff']) != (
                member.library, member.words, member.bits_per_word, member.output_load_ff):
            raise ValueError(f'Legacy SRAM contract differs from catalog member {master}')
        return contract
    return _load_contract(_encode_resolved(_resolved_data(template, member)))
