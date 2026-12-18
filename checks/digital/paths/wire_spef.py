# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Write and combine uncoupled SPEF for the routed examples."""

import math

from .physical import (_SPEF_INDEX, _SPEF_UNITS, _SpefTokens, _spef_bounded_index, _spef_code,
                       _spef_encode_name, _spef_format_amount, _spef_generated_name,
                       _spef_preamble, _spef_quote_name, _spef_scale, _spef_wires, read_spef)


def preamble(text, *, stripped=False):
    parsed = _spef_preamble(_SpefTokens(text), len(text))
    retained = text[:parsed.net_start]
    return _spef_code(retained) if stripped else retained


def header(text, key):
    tokens = _SpefTokens(text)
    parsed = _spef_preamble(tokens, len(text))
    if tokens.key:
        _spef_wires(text, tokens, parsed)
    return ' '.join(parsed.operands('*' + key))


def label(name, *, port=False):
    return _spef_encode_name(name, literal_divider='/' if port else None)


def _unmapped_label(name, *, port=False):
    if port and ':' in name.text:
        raise ValueError(f'SPEF port {name.text!r} with pin delimiter requires a name-map entry')
    if name.text.startswith('*'):
        raise ValueError(f'Literal-star SPEF label {name.text!r} requires a name-map entry')
    return _spef_encode_name(name)


def net_rows(net, wire, cap_scale, res_scale):
    return _net_rows(net, wire, _spef_scale(cap_scale, cap_scale * 1e-15),
                     _spef_scale(res_scale, res_scale), _unmapped_label, _spef_encode_name)


def _net_rows(net, wire, cap_scale, res_scale, encode, encode_master):
    kinds, terminals = {}, {}
    for terminal in wire.terminals:
        kind, *parts = wire.terminal_identity(terminal)
        kinds[terminal] = kind
        if kind == '*I':
            instance, pin = parts
            suffix = pin.text if _SPEF_INDEX.fullmatch(pin.text) else _spef_encode_name(pin)
            terminals[terminal] = encode(instance) + ':' + suffix
        else:
            terminals[terminal] = encode(parts[0], port=True)
    is_port = kinds.get(net) == '*P'
    net_name = (wire.net_name if wire.net_name and wire.net_name.text == net
                else _spef_generated_name(net, port=is_port))
    raw_net = encode(net_name, port=is_port and net_name == net_name.as_port('/'))

    def node(key):
        if key in terminals:
            return terminals[key]
        index = key.removeprefix(net+'/')
        if index == key or not _SPEF_INDEX.fullmatch(index):
            raise ValueError(f'Invalid internal SPEF node {key} on {net}')
        if net.startswith('*'):
            raise ValueError(f'Literal-star SPEF RC branch {key!r} collides with name-map references')
        index = _spef_bounded_index(index, 'internal node')
        if f'{net}/{index}' in terminals:
            raise ValueError(f'Ambiguous numbered SPEF endpoint {key!r} on {net}')
        return f'{raw_net}:{index}'

    if not terminals:
        raise ValueError(f'Incomplete SPEF net {net}')
    try:
        total = math.fsum(wire.capacitors.values())
    except OverflowError as error:
        raise ValueError('Invalid SPEF net total') from error
    rows = [f'*D_NET {raw_net} {_spef_format_amount(total, cap_scale)}', '*CONN']
    for pin, direction in sorted(wire.terminals.items()):
        if direction not in ('I', 'O', 'B'):
            raise ValueError(f'Invalid SPEF terminal direction {direction!r}')
        master = ''
        if pin in wire.masters:
            name = wire.master_names.get(pin) or _spef_generated_name(wire.masters[pin])
            master = ' *D ' + encode_master(name)
        rows.append(f'{kinds[pin]} {terminals[pin]} {direction}{master}')
    rows.append('*CAP')
    for index, (pin, value) in enumerate(sorted(wire.capacitors.items()), 1):
        rows.append(f'{index} {node(pin)} {_spef_format_amount(value, cap_scale)}')
    rows.append('*RES')
    for index, (a, b, value) in enumerate(wire.resistors, 1):
        rows.append(f'{index} {node(a)} {node(b)} {_spef_format_amount(value, res_scale)}')
    return '\n'.join([*rows, '*END', ''])


def _append_rows(text, parsed, wires):
    if parsed.operands('*DELIMITER') != (':',) or parsed.operands('*DIVIDER') != ('/',):
        raise ValueError('Expected routed SPEF separators / and :')
    cap_scale, res_scale = parsed.wire_units()
    aliases = {name: '*' + index for index, name in parsed.names.items()}
    new_names = []
    next_index = 1

    def encode(name, *, network=False, port=False):
        nonlocal next_index
        literal_divider = port and '/' in name.text
        port_delimiter = port and ':' in name.text
        try:
            operand = _spef_encode_name(name)
        except ValueError:
            if not name.text:
                raise
            operand = None
        if operand is None or (port_delimiter and not literal_divider):
            # OpenSTA splits a direct RC port reference even at an escaped colon.
            operand = _spef_quote_name(name, parsed.divider)
        elif not (network and (name.text.startswith('*') or port_delimiter)):
            # OpenSTA can treat a leading escaped star as a map lookup in RC endpoints.
            return operand
        if name not in aliases:
            while str(next_index) in parsed.names:
                next_index += 1
            alias = f'*{next_index}'
            next_index += 1
            aliases[name] = alias
            new_names.append(f'{alias} {operand}\n')
        return aliases[name]

    def encode_network(name, *, port=False):
        return encode(name, network=True, port=port)

    rows = '\n'.join(_net_rows(net, wire, cap_scale, res_scale, encode_network, encode)
                     for net, wire in sorted(wires.items()))
    if new_names:
        text = parsed.insert_names(text, new_names)
    return text + '\n\n' + rows if rows else text


def _disjoint(first, second):
    overlap = first.keys() & second.keys()
    if overlap:
        raise ValueError(f'Duplicate SPEF nets: {", ".join(sorted(overlap))}')


def append_wires(text, wires):
    tokens = _SpefTokens(text)
    parsed = _spef_preamble(tokens, len(text))
    if tokens.key:
        _disjoint(_spef_wires(text, tokens, parsed).wires, wires)
    return _append_rows(text, parsed, wires)


def _check_written_networks(text, expected, action):
    written = read_spef(text).wires
    if written.keys() != expected.keys():
        raise ValueError(f'{action} SPEF net names differ from input')
    for net, wire in expected.items():
        actual = written[net]
        if wire.net_name is not None and actual.net_name != wire.net_name:
            raise ValueError(f'{action} SPEF net spelling differs from input on {net}')
        if actual.terminals.keys() != wire.terminals.keys() or any(
                actual.terminal_identity(key) != wire.terminal_identity(key)
                for key in wire.terminals):
            raise ValueError(f'{action} SPEF terminal identities differ from input on {net}')


def write_clock_spef(reference, wires):
    """Keep the design and ports and write the supplied routed networks."""
    text = append_wires(preamble(reference), wires)
    _check_written_networks(text, wires, 'Written routed')
    return text


def _unit(parsed, key):
    if key in parsed.headers:
        magnitude, symbol = parsed.headers[key]
        return float(magnitude), symbol.upper()
    return None


def merge_spef(placement, routed):
    """Preserve the placement rows and add disjoint routed RC in the same units."""
    first_tokens, second_tokens = _SpefTokens(placement), _SpefTokens(routed)
    first_header = _spef_preamble(first_tokens, len(placement))
    second_header = _spef_preamble(second_tokens, len(routed))
    for key in ('*DESIGN', '*DIVIDER', '*DELIMITER', '*BUS_DELIMITER', *_SPEF_UNITS):
        if key in _SPEF_UNITS:
            compatible = _unit(first_header, key) == _unit(second_header, key)
        else:
            compatible = first_header.operands(key) == second_header.operands(key)
        if not compatible:
            raise ValueError(f'Incompatible SPEF {key[1:]} headers')
    first = _spef_wires(placement, first_tokens, first_header)
    second = _spef_wires(routed, second_tokens, second_header)
    _disjoint(first.wires, second.wires)
    merged = _append_rows(placement, first_header, second.wires)
    _check_written_networks(merged, first.wires | second.wires, 'Merged')
    return merged
