# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Liberty ``test_cell`` groups of scan flip-flops, added without touching measured tables."""
from generators.digital.stdcells.scan import SCAN_CELL, scan_selection
from generators.digital.liberty import writer
from generators.digital.liberty.parse import LEX, unquote

RESET_SCAN_CELL = 'SDFFR_X1'


def test_cell(cell_name=SCAN_CELL):
    """The group text, with pin roles taken from the scan topology of the cell."""
    if cell_name not in (SCAN_CELL, RESET_SCAN_CELL):
        raise ValueError(f'Unsupported scan cell: {cell_name}')
    clear = ' clear : "!RN";' if cell_name == RESET_SCAN_CELL else ''
    reset_pin = '      pin (RN) { direction : input; }\n' if clear else ''
    _, data, serial, enable = scan_selection(SCAN_CELL)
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


def _groups(text):
    """Yield each closed group's path, opening brace end and single-token attribute values."""
    stack, statement = [], []
    for token in LEX.finditer(text):
        value = token[0]
        if value.startswith(('/*', '//', '\\')):
            continue
        if value == '{':
            if len(statement) < 3 or statement[1][0] != '(' or statement[-1][0] != ')':
                raise ValueError('Invalid Liberty group header')
            kind = statement[0][0]
            args, parts = [], []
            for part in statement[2:]:
                if part[0] in (',', ')'):
                    if parts:
                        args.append(unquote(''.join(parts)))
                        parts.clear()
                    elif part[0] == ',':
                        raise ValueError('Empty Liberty argument')
                else:
                    parts.append(part[0])
            if kind == 'cell' and (len(args) != 1 or not args[0]):
                raise ValueError('Expected one Liberty cell name')
            stack.append(((kind, tuple(args)), token.end(), {}))
        elif value == '}':
            if not stack:
                raise ValueError('Unbalanced Liberty braces')
            _, body, attrs = stack[-1]
            yield tuple(group for group, _, _ in stack), body, attrs
            stack.pop()
        elif value == ';':
            if stack and len(statement) == 3 and statement[1][0] == ':':
                stack[-1][2][statement[0][0]] = statement[2]
        else:
            # A complex attribute can end at ')' without a semicolon.
            if statement and statement[-1][0] == ')':
                statement.clear()
            statement.append(token)
            continue
        statement.clear()
    if stack:
        raise ValueError('Unbalanced Liberty braces')


def _locate(text):
    """Index scan headers and their test groups in source order."""
    cells, tests = {}, set()
    have_cell = False
    for path, body, _ in _groups(text):
        kind, args = path[-1]
        if kind == 'cell' and len(path) == 2:
            have_cell = True
            name, = args
            if name in (SCAN_CELL, RESET_SCAN_CELL):
                if name in cells:
                    raise ValueError(f'Expected exactly one {name} cell group')
                cells[name] = body
        elif kind == 'test_cell':
            if len(path) < 3 or path[1][0] != 'cell':
                raise ValueError('Unexpected test_cell outside a cell')
            owner, = path[1][1]
            if owner not in (SCAN_CELL, RESET_SCAN_CELL) or len(path) != 3:
                raise ValueError(f'Unexpected test_cell: {owner} already has a test cell in an invalid scope')
            if owner in tests:
                raise ValueError(f'{owner} already has a test cell group')
            tests.add(owner)
    if not have_cell:
        raise ValueError(f'Expected exactly one {SCAN_CELL} cell group')
    return cells, tests


def _edit(text, remove):
    cells, tests = _locate(text)
    for name, at in reversed(cells.items()):
        if not remove and name in tests:
            raise ValueError(f'{name} already has a test cell group')
        # Inline bodies stay in place. Use the previous line ending at EOF.
        end = text.find('\n', at)
        lf = end if end >= 0 else text.rfind('\n', 0, at)
        newline = '\r\n' if lf > 0 and text[lf-1] == '\r' else '\n'
        # Legacy LF views advance only past an immediate LF. Keep padded CRLF intact.
        if end == at or (end >= 0 and newline == '\r\n' and not text[at:end].strip()):
            at = end + 1
        group = test_cell(name).replace('\n', newline)
        if remove:
            if name not in tests or not text.startswith(group, at):
                raise ValueError(f'Expected one canonical {name} test cell group')
            text = text[:at] + text[at+len(group):]
        else:
            text = text[:at] + group + text[at:]
    return text


def inject(text):
    """Insert one test group per scan cell, rejecting any existing group."""
    return _edit(text, remove=False)


def strip(text):
    """Remove only complete canonical groups immediately after each scan header."""
    return _edit(text, remove=True)


def emit(data, **options):
    """Write the canonical measured library and add the test cell group."""
    return inject(writer.emit(data, **options))
