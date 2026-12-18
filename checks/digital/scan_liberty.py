# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Prototype scan metadata for canonical Liberty views."""
from generators.digital.liberty import writer
from generators.digital.liberty.parse import LEX, unquote
from generators.digital.stdcells.scan import SCAN_CELL, scan_selection


RESET_SCAN_CELL = 'SDFFR_X1'


def test_cell(name=SCAN_CELL):
    if name not in (SCAN_CELL, RESET_SCAN_CELL):
        raise ValueError(f'Unsupported scan test cell: {name}')
    _, data, serial, enable = scan_selection(SCAN_CELL)
    clear = ' clear : "!RN";' if name == RESET_SCAN_CELL else ''
    reset_pin = '      pin (RN) { direction : input; }\n' if clear else ''
    return (
        '    test_cell () {\n'
        f'      ff (IQ, IQN) {{ clocked_on : "CLK"; next_state : "{data}";{clear} }}\n'
        f'      pin ({data}) {{ direction : input; }}\n'
        f'      pin ({serial}) {{ direction : input; signal_type : test_scan_in; }}\n'
        f'      pin ({enable}) {{ direction : input; signal_type : test_scan_enable; }}\n'
        '      pin (CLK) { direction : input; clock : true; }\n'
        f'{reset_pin}'
        '      pin (Q) { direction : output; function : "IQ"; signal_type : test_scan_out; }\n'
        '    }\n'
    )


def _tokens(text):
    return (match for match in LEX.finditer(text)
            if not match[0].startswith(('/*', '//', '\\')))


def _scan_cells(text):
    """Find scan cell header ends in source order and require canonical spelling."""
    cells = {}
    tokens = _tokens(text)
    for token in tokens:
        if token[0] != 'cell':
            continue
        opening = next(tokens, None)
        if opening is None or opening[0] != '(':
            continue
        argument = []
        for part in tokens:
            if part[0] in (')', ',', '{', '}', ';'):
                break
            argument.append(part[0])
        name = unquote(''.join(argument))
        if name not in (SCAN_CELL, RESET_SCAN_CELL):
            continue
        header = f'  cell ({name}) {{\n'
        start = text.rfind('\n', 0, token.start()) + 1
        if name in cells or not text.startswith(header, start):
            raise ValueError(f'Duplicate or noncanonical {name} header for test cell metadata')
        cells[name] = start + len(header)
    if SCAN_CELL not in cells:
        raise ValueError(f'Expected one {SCAN_CELL} for test cell metadata')
    return cells


def add_test_cell(text):
    """Extend the canonical writer's cell block without touching measured tables."""
    cells = _scan_cells(text)
    if 'test_cell' in text:
        tokens = (match[0] for match in _tokens(text))
        if any(token == 'test_cell' and next(tokens, None) == '(' for token in tokens):
            raise ValueError('Expected no existing test cell group')
    for name, offset in reversed(cells.items()):
        text = text[:offset] + test_cell(name) + text[offset:]
    return text


def emit(data, **options):
    return add_test_cell(writer.emit(data, **options))


def strip_test_cell(text):
    """Remove only the exact test group immediately inside each scan cell."""
    plain = text
    for name, offset in reversed(_scan_cells(text).items()):
        group = test_cell(name)
        if not text.startswith(group, offset):
            raise ValueError(f'Expected canonical {name} test cell immediately after its header')
        plain = plain[:offset] + plain[offset + len(group):]
    # Reinsertion also rejects any test cell group outside the removed spans.
    if add_test_cell(plain) != text:
        raise ValueError('Test cell bytes, structure or inventory differ after strip and reinsertion')
    return plain


def read_library(text, corner, **options):
    """Validate the entire prototype, including canonical metadata on writeback."""
    return writer.read_library(strip_test_cell(text), corner, **options)
