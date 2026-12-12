# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Liberty ``test_cell`` group of the scan flip-flop, added without touching measured tables."""
from generators.digital.stdcells.scan import SCAN_CELL, scan_selection
from generators.digital.liberty import writer
from generators.digital.liberty.parse import LEX, unquote


def test_cell():
    """The group text, with pin roles taken from the scan topology of the cell."""
    _, data, serial, enable = scan_selection(SCAN_CELL)
    return (
        '    test_cell () {\n'
        f'      ff (IQ, IQN) {{ clocked_on : "CLK"; next_state : "{data}"; }}\n'
        f'      pin ({data}) {{ direction : input; }}\n'
        f'      pin ({serial}) {{ direction : input; signal_type : test_scan_in; }}\n'
        f'      pin ({enable}) {{ direction : input; signal_type : test_scan_enable; }}\n'
        '      pin (CLK) { direction : input; clock : true; }\n'
        '      pin (Q) { direction : output; function : "IQ"; signal_type : test_scan_out; }\n'
        '    }\n'
    )


def _groups(text):
    """Every group of the text as (name, args, name offset, open-brace end, close-brace end, depth).

    Comments and quoted strings are skipped, so only real groups count, wherever they
    sit on a line.
    """
    tokens = [(m.group(), m.start(), m.end()) for m in LEX.finditer(text)
              if not m.group().startswith(('/*', '//', '\\'))]
    stack, found = [], []
    for index, (token, _, end) in enumerate(tokens):
        if token == '{':
            if index < 2 or tokens[index-1][0] != ')':
                stack.append(None)
                continue
            open_at = next((k for k in range(index-1, -1, -1) if tokens[k][0] == '('), None)
            if open_at is None or open_at == 0:
                stack.append(None)
                continue
            args = tuple(unquote(t) for t, _, _ in tokens[open_at+1:index-1] if t != ',')
            stack.append([tokens[open_at-1][0], args, tokens[open_at-1][1], end, None, len(stack)])
            found.append(stack[-1])
        elif token == '}':
            if not stack:
                raise ValueError('Unbalanced Liberty braces')
            group = stack.pop()
            if group is not None:
                group[4] = end
    if stack:
        raise ValueError('Unbalanced Liberty braces')
    return [tuple(g) for g in found]


def _locate(text):
    """The scan cell group and every test cell group of the library."""
    groups = _groups(text)
    cells = [g for g in groups if g[0] == 'cell' and g[1] == (SCAN_CELL,) and g[5] == 1]
    return cells, [g for g in groups if g[0] == 'test_cell']


def inject(text):
    """Return the Liberty text with one test cell group opening the scan cell.

    Every other byte is preserved. A library without any scan cell is returned unchanged.
    A second call, any text that already holds a test cell group at any position, or more
    than one scan cell raises ValueError instead of doubling the group.
    """
    cells, tests = _locate(text)
    if len(cells) > 1:
        raise ValueError(f'Expected exactly one {SCAN_CELL} cell group')
    if tests:
        raise ValueError(f'{SCAN_CELL} already has a test cell group')
    if not cells:
        if not any(g[0] == 'cell' for g in _groups(text)):
            raise ValueError(f'Expected exactly one {SCAN_CELL} cell group')
        return text
    at = cells[0][3]
    if text[at:at+1] == '\n':  # The canonical writer layout: the group opens the line after the header.
        at += 1
    return text[:at] + test_cell() + text[at:]


def strip(text):
    """Inverse of inject: remove the one canonical group, or nothing from a library without scan cell."""
    cells, tests = _locate(text)
    if not cells and not tests and any(g[0] == 'cell' for g in _groups(text)):
        return text
    if len(cells) != 1 or len(tests) != 1:
        raise ValueError('Expected one canonical test cell group')
    _, _, name_at, _, end, depth = tests[0]
    start = name_at - 4
    after_header = start == cells[0][3] or text.startswith('\n', start-1)
    if depth != 2 or not cells[0][3] < name_at < cells[0][4] or not after_header or text[start:end+1] != test_cell():
        raise ValueError('Expected one canonical test cell group')
    return text[:start] + text[end+1:]


def emit(data, **options):
    """Write the canonical measured library and add the test cell group."""
    return inject(writer.emit(data, **options))
