# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Evidence card: 53-cell HVT catalog, ICG_X1/ICG_X2 clock gates and the ANTENNA_X1 diode.

Exit code: 0 PASS, 1 FAIL, 2 UNSUPPORTED or INCONCLUSIVE (missing ngspice-44.2, no cells,
or a simulator error). Stage A: not registered in checks.run_all, so there is no __main__ block.
"""
import argparse
from concurrent.futures import BrokenExecutor
from decimal import Decimal
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from checks.common import job_budget
from checks.evidence_schema import validate_receipt
from generators.digital.liberty.config import FINAL_CELLS
from generators.digital.stdcells import euler_v2, hvt_catalog, icg_antenna as icg
from generators.digital.stdcells.architecture import load as load_architecture
from tools.strict_io import canonical_json

GATE = 'v5.5 checks/digital/hvt53_icg_card.py'
LIMITS = ['limit.high-threshold-transistors', 'limit.standard-cells-and-technology-lef',
          'limit.liberty-characterization']
SIM_CELLS = ('INV_X1', 'NAND2_X1')
LOAD_FF = 4


def _bench(ports, cdl, name):
    """Input A steps 0-1-0 with every other input high; measure delay and leakage at tt."""
    wiring = ' '.join('IN' if p == 'A' else 'VDD' if p == 'VDD' else 'VSS' if p == 'VSS'
                      else 'OUT' if p == 'Y' else 'VDD' for p in ports)
    return '\n'.join([f'{name} bench', f'.lib "{icg.MODEL}" tt', '.temp 27', cdl, 'VDD VDD 0 1', 'VSS VSS 0 0',
                      'VIN IN 0 ' + icg.pwl([(0, 0), (1, 0), (1.04, 1), (3, 1), (3.04, 0), (5, 0)]),
                      f'XD {wiring} {name}', f'CL OUT 0 {LOAD_FF}f', '.tran 1p 5n',
                      '.meas tran tplh trig v(in) val=0.5 rise=1 targ v(out) val=0.5 fall=1',
                      '.meas tran tphl trig v(in) val=0.5 fall=1 targ v(out) val=0.5 rise=1',
                      '.meas tran ilow avg i(VDD) from=0.7n to=0.95n',
                      '.meas tran ihigh avg i(VDD) from=2.7n to=2.95n', '.end', ''])


def delay_leakage(cell, flavor, ngspice, cwd):
    """(mean propagation delay in s, mean supply leakage in A) of one cell at tt, 27 C."""
    svt = euler_v2.cdl_text(cell, *(lambda p: (p.columns, p.centers))(euler_v2.place(cell)))
    ports, _ = hvt_catalog.as_defect(hvt_catalog.read_cdl, cell, cell, svt)  # a sample may not be in the selection
    cdl, name = (hvt_catalog.hvt_cdl(cell, svt), cell + '_HVT') if flavor == 'hvt' else (svt, cell)
    m = icg.values(icg.run_ngspice(_bench(ports, cdl, name), ngspice, cwd=cwd), ('tplh', 'tphl', 'ilow', 'ihigh'))
    return (m['tplh'] + m['tphl']) / 2, -(m['ilow'] + m['ihigh']) / 2


def _lef_problems(master, arch):
    """Check one LEF macro: name, size, pins, antenna area and rails. Every expected value comes from the
    architecture or the generator's device list, never from the file under check."""
    problems, text = [], icg.lef(master)
    um = euler_v2.um
    header, pins, error = _lef_macro(text, master)
    if error:
        return [f'{master}: LEF {error}']
    size = header.get('SIZE', [])
    numbers = [_number(v) for v in size[::2]]
    if len(size) != 3 or size[1].upper() != 'BY' or None in numbers or not math.isfinite(sum(numbers) * 1000):
        return [f'{master}: LEF has no usable SIZE <width> BY <height> statement']
    width, height = (v * 1000 for v in numbers)
    site = [_number(v) for v in header['LIBRARY SITE']]
    if None in site or not all(map(math.isclose, (v * 1000 for v in site), (arch['site_pitch_nm'], arch['row_height_nm']))):
        problems.append(f'{master}: LEF SITE {icg.SITE} definition is off the architecture site/row')
    euler, columns, antenna = euler_v2.architecture(), icg.columns(master), master.removesuffix('_HVT') == 'ANTENNA_X1'
    w, dbu = columns * euler.pitch, euler.inputs.dbu_nm
    # The width is bounded here: a layout database holds signed 32-bit units, so a huge one wraps when it is read.
    if not math.isclose(height, arch['row_height_nm']) or _units(size[0], dbu) != w:
        problems.append(f'{master}: LEF size {width} x {height} nm off the architecture site/row '
                        f'({columns} sites wide)')
    areas = {pin: _number(v) for pin, v in header['PIN AREAS'].items()}
    if areas != ({'A': icg.ANTENNA_AREA_UM2} if antenna else {}):
        problems.append(f'{master}: LEF ANTENNADIFFAREA is not the one of the protection diode on pin A only')
    wanted = ['CORE', 'ANTENNACELL'] if antenna else ['CORE']
    if [t.upper() for t in header.get('CLASS', [])] != wanted:
        problems.append(f'{master}: LEF macro class is not {" ".join(wanted)}')
    if not _zero_point(header.get('ORIGIN', [])):
        problems.append(f'{master}: LEF ORIGIN is missing, malformed or not 0 0, so the rails leave the cell boundary')
    if 'FOREIGN' in header and not _foreign_ok(header['FOREIGN']):
        problems.append(f'{master}: LEF FOREIGN is not <name> [0 0 [orientation]]')
    if sorted(t.upper() for t in header.get('SYMMETRY', [])) != ['X', 'Y']:
        problems.append(f'{master}: LEF SYMMETRY is not X Y')
    if header.get('SITE') != [icg.SITE]:
        problems.append(f'{master}: LEF site is not {icg.SITE}')
    rails = {'VSS': (0, 0, w, euler.rail), 'VDD': (0, euler.height - euler.rail, w, euler.height)}
    signals = [p for p in pins if p not in rails]
    half_w, half_h = euler.port_width // 2, euler.port_height // 2
    placed = []
    for pin, (ports, shapes, direction, use) in pins.items():
        wanted_use = {'VDD': 'POWER', 'VSS': 'GROUND'}.get(pin, 'SIGNAL')
        if use != wanted_use:
            problems.append(f'{master}: LEF {pin} USE is {use}, not {wanted_use}')
        if pin not in _DIRECTION:
            problems.append(f'{master}: LEF has an unexpected pin {pin}')
        elif direction != _DIRECTION[pin].upper():
            problems.append(f'{master}: LEF {pin} direction is {direction}, not {_DIRECTION[pin].upper()}')
        if pin in rails:
            want = [(euler_v2.pin_layer(pin), tuple(rails[pin]))]
            if ports != 1 or [(l, _dbu(r, dbu)) for l, r in shapes] != want:
                problems.append(f'{master}: LEF {pin} rail is not exactly one metal1 rect {" ".join(map(um, rails[pin]))}')
        else:
            k = signals.index(pin)
            x, y = k * euler.pitch + euler.pitch // 2, euler.pin_tracks[k % len(euler.pin_tracks)]
            want = [('metal2', (x - half_w, y - half_h, x + half_w, y + half_h))]
            have = [(l, _dbu(r, dbu)) for l, r in shapes]
            if ports != 1 or [(l, (r[2] - r[0], r[3] - r[1])) for l, r in have] != [
                    (l, (euler.port_width, euler.port_height)) for l, _ in want]:
                problems.append(f'{master}: LEF {pin} is not exactly one metal2 port rectangle')
            elif have != want:
                problems.append(f'{master}: LEF {pin} port rectangle is off its expected position {" ".join(map(um, want[0][1]))}')
        placed += [(pin, layer, _dbu(rect, dbu)) for layer, rect in shapes]
    for i, (pin, layer, r) in enumerate(placed):
        if not (r[0] >= 0 and r[1] >= 0 and r[2] <= w and r[3] <= euler.height and r[0] < r[2] and r[1] < r[3]):
            problems.append(f'{master}: LEF {pin} rectangle is empty or outside the cell')
        for other, other_layer, o in placed[i + 1:]:
            if other != pin and other_layer == layer and r[0] <= o[2] and o[0] <= r[2] and r[1] <= o[3] and o[1] <= r[3]:
                problems.append(f'{master}: LEF {pin} and {other} rectangles overlap or touch on {layer}')
    return problems


def _dbu(rect, dbu):
    """Rectangle text 'x0 y0 x1 y1' (um) as integer database units, or an impossible box when malformed or when a
    literal is not exactly a whole number of units. Rounding it here could hide a move: the pinned reader rounds
    half a unit away from zero, Python's round() to the even neighbour."""
    units = [_units(token, dbu) for token in rect.split()]
    return tuple(units) if len(units) == 4 and None not in units else (math.nan,) * 4


def _units(token, dbu):
    """The whole number of database units (`dbu` nm, a Fraction) that a LEF micrometre literal states exactly,
    else None."""
    value = _number(token)
    if value is None or not math.isfinite(value * 1000 / float(dbu)):
        return None
    units = round(value * 1000 / float(dbu))
    try:
        exact = Decimal(token) == Decimal(units) * dbu.numerator / (1000 * dbu.denominator)
    except ArithmeticError:  # an exponent outside Decimal's range
        return None
    return units if exact else None


# Operand counts only bound a statement; ORIGIN and FOREIGN forms are judged by _zero_point and _foreign_ok.
_HEADER = {'CLASS': (1, 2), 'ORIGIN': (1, 5), 'FOREIGN': (1, 6), 'SIZE': (3, 3), 'SYMMETRY': (1, 3), 'SITE': (1, 1)}
_STRUCTURE = {'PIN', 'PORT', 'END', 'OBS', 'RECT', 'LAYER', 'MACRO', 'DIRECTION', 'USE'}
_LEF_DIRECTIONS = ('INPUT', 'OUTPUT', 'INOUT')
_ORIENTATIONS = ('N', 'S', 'E', 'W', 'FN', 'FS', 'FE', 'FW')
_NOT_A_NAME = ('(', ')', '*', '+', '&ALIAS')  # the only lexed tokens the pinned reader refuses as a foreign cell name


def _number(token):
    """A finite LEF number as the pinned reader takes it (no leading `+`, no `_`, no nan or inf), else None."""
    if not re.fullmatch(r'-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', token):
        return None
    value = float(token)
    return value if math.isfinite(value) else None


def _zero_point(operands):
    """True for one point, `x y` or `( x y )`, whose two literals are exactly zero. Judged on the digits, so a
    value that is tiny, or underflows to 0.0 as a float, is not zero."""
    if operands[:1] == ['('] and operands[-1:] == [')']:
        operands = operands[1:-1]
    return len(operands) == 2 and all(
        _number(v) is not None and not re.search('[1-9]', re.split('[eE]', v)[0]) for v in operands)


def _foreign_ok(operands):
    """`FOREIGN name [point [orientation]]` of the LEF grammar, with the point exactly zero when present. The name
    is any token the reader takes there (`ICG-X2-HVT`, `icg.gds`, a number, a keyword), not only an identifier."""
    if not operands or operands[0].upper() in _NOT_A_NAME:
        return False
    rest = operands[1:]
    if not rest:
        return True
    return _zero_point(rest[:-1] if rest[-1].upper() in _ORIENTATIONS else rest)


def _lef_tokens(text):
    """(tokens, error) from one left-to-right pass with the pinned reader's rules: only space, tab, CR and LF
    separate tokens, `#` comments out the rest of the line only where a token would start, and `;` ends a statement
    only as a token of its own. The token after FOREIGN is a cell name: any ASCII, `"` and `;` included, unless it
    opens a quoted string. Any other token is printable ASCII with no `"` and no attached `;`. A NUL byte is refused
    anywhere, comments included."""
    tokens = []
    if '\0' in text:  # the reader's C strings end there: `&ALIAS\0J` is the reserved word to it
        return tokens, 'has a NUL byte'
    for found in re.finditer(r'#[^\n]*|[^ \t\r\n]+', text):
        token = found[0]
        if token[0] == '#':
            continue
        if tokens and tokens[-1].upper() == 'FOREIGN':
            taken = token.isascii() and token[0] != '"'
        else:
            taken = re.fullmatch(r'[!-~]+', token) and '"' not in token and (';' not in token or token == ';')
        if not taken:
            return tokens, f'has a token this LEF check cannot take: {token[:40]!r}'
        tokens.append(token)
    return tokens, None


def _library_site(tokens):
    """[width, height] operands of the one site definition when the text before MACRO is exactly the generator's
    preamble (keywords in any case, the site name exact), else None."""
    want = ['VERSION', '5.8', ';', 'SITE', icg.SITE, 'CLASS', 'CORE', ';', 'SYMMETRY', 'Y', ';',
            'SIZE', None, 'BY', None, ';', 'END', icg.SITE]
    if len(tokens) != len(want) or any(
            w is not None and (t if w == icg.SITE else t.upper()) != w for t, w in zip(tokens, want)):
        return None
    return [tokens[12], tokens[14]]


def _lef_pins(text, master):
    """(pins, error) of `_lef_macro`: the pin part of the one unified macro parse."""
    _, pins, error = _lef_macro(text, master)
    return pins, error


def _lef_macro(text, master):
    """({header statement: operand tokens}, {pin: (port count, [(layer, 'x0 y0 x1 y1')], DIRECTION, USE)} in file
    order, error). The text is lexed by `_lef_tokens`. Before the macro only the library preamble of
    `_library_site` is allowed; its site size is returned as header['LIBRARY SITE'], and each pin's ANTENNADIFFAREA
    literal in header['PIN AREAS']. The one `MACRO <master>` block,
    from its opening to `END <master>` and `END LIBRARY`, is read as one token stream. LEF keywords are matched
    case-insensitively, names (pins, layers, the macro) keep their case. Inline and multi-line PORT clauses are
    equal. Header statements are CLASS/ORIGIN/FOREIGN/SIZE/SYMMETRY/SITE, each at most once, operands with their
    case (the FOREIGN cell name may be spelled like a keyword); a pin holds DIRECTION (INPUT, OUTPUT or INOUT,
    required), USE, ANTENNADIFFAREA (a positive number) and PORT (LAYER, RECT). Any other statement, including OBS,
    or a stray statement between pins, is an error."""
    tokens, error = _lef_tokens(text)
    if error:
        return {}, {}, error
    up = [t.upper() for t in tokens]
    start = next((i for i in range(len(tokens) - 1) if up[i] == 'MACRO' and tokens[i + 1] == master), None)
    if start is None or sum(w == 'MACRO' and up[i - 1] != 'FOREIGN' for i, w in enumerate(up)) != 1:
        return {}, {}, 'has no single macro of that name'
    site = _library_site(tokens[:start])
    if site is None:
        return {}, {}, f'has a library preamble other than VERSION 5.8 and the one SITE {icg.SITE} definition'
    pos, pins, header = start + 2, {}, {'LIBRARY SITE': site, 'PIN AREAS': {}}

    def statement(at, count):
        end = tokens.index(';', at) if ';' in tokens[at:] else None
        return None if end is None or end - at != count else tokens[at:end]

    while up[pos:pos + 1] not in (['PIN'], ['END'], []):
        end = tokens.index(';', pos) if ';' in tokens[pos:] else None
        low, high = _HEADER.get(up[pos], (0, -1))
        operands_from = pos + (2 if up[pos] == 'FOREIGN' else 1)  # a foreign cell name is never structure
        if end is None or not low <= end - pos - 1 <= high or _STRUCTURE & set(up[operands_from:end]):
            return header, pins, f'has an unsupported macro header statement near {" ".join(tokens[pos:pos + 3])!r}'
        if up[pos] in header:
            return header, pins, f'has a repeated {up[pos]} statement'
        header[up[pos]], pos = tokens[pos + 1:end], end + 1
    while up[pos:pos + 1] == ['PIN']:
        name = tokens[pos + 1] if pos + 1 < len(tokens) else ''
        if not name or name in pins:
            return header, pins, f'pin {name or "?"} is missing or duplicated'
        pos, ports, shapes, seen, direction, use = pos + 2, 0, [], set(), None, None
        while up[pos:pos + 1] not in (['END'], []):
            word = up[pos]
            if word in ('DIRECTION', 'USE', 'ANTENNADIFFAREA') and word not in seen and statement(pos + 1, 1) \
                    and (word != 'ANTENNADIFFAREA' or (_number(tokens[pos + 1]) or 0) > 0):
                seen.add(word)
                if word == 'ANTENNADIFFAREA':
                    header['PIN AREAS'][name] = tokens[pos + 1]
                direction = up[pos + 1] if word == 'DIRECTION' else direction
                use = up[pos + 1] if word == 'USE' else use
                pos += 3
            elif word == 'PORT':
                ports, pos, layer = ports + 1, pos + 1, None
                while up[pos:pos + 1] != ['END']:
                    if up[pos:pos + 1] == ['LAYER'] and statement(pos + 1, 1):
                        layer, pos = tokens[pos + 1], pos + 3
                    elif up[pos:pos + 1] == ['RECT'] and layer and statement(pos + 1, 4):
                        shapes.append((layer, ' '.join(tokens[pos + 1:pos + 5])))
                        pos += 6
                    else:
                        return header, pins, f'pin {name} has an unsupported statement in its PORT near {" ".join(tokens[pos:pos + 3])!r}'
                pos += 1
            else:
                return header, pins, f'pin {name} has an unsupported statement near {" ".join(tokens[pos:pos + 3])!r}'
        if up[pos:pos + 1] != ['END'] or tokens[pos + 1:pos + 2] != [name]:
            return header, pins, f'pin {name} is not closed by END {name}'
        if direction not in _LEF_DIRECTIONS:
            return header, pins, f'pin {name} has a missing or unknown DIRECTION'
        pins[name], pos = (ports, shapes, direction, use), pos + 2
    if not pins:
        return header, pins, 'has no pin'
    if up[pos:pos + 1] != ['END'] or tokens[pos + 1:pos + 2] != [master] or up[pos + 2:] != ['END', 'LIBRARY']:
        return header, pins, f'has a statement after the pins that is not END {master}'
    return header, pins, None


def _antenna_area_problems(name, cdl, areas):
    """LEF ANTENNADIFFAREA of pin A (um2) must equal the CDL junction areas (m2) on node A: AD of a drain and AS of a
    source (`read_cdl` admits M=1 only). Compared in decimal, so the unit conversion adds no tolerance."""
    try:
        _, devices = hvt_catalog.read_cdl(name, name, cdl)  # ngspice would read any other form differently
    except ValueError:  # audit_pair reports what is wrong with the text
        return [f'{name}: the junction areas on pin A cannot be read from the CDL']
    total = Decimal(0)
    for fields, params in devices:
        for node, key in zip(fields[1:4:2], ('AD', 'AS')):
            if node.upper() == 'A':
                total += Decimal(params[key])
    stated = areas.get('A')
    if stated is not None and _number(stated) is not None and Decimal(stated) == total.scaleb(12):
        return []
    return [f'{name}: LEF ANTENNADIFFAREA {stated} um2 differs from the CDL junction area on pin A '
            f'{total.scaleb(12).normalize():f} um2']


def _finger_problems(name, cdl):
    """The longer transistor row of the CDL must fill the LEF macro: one site per gate finger and one to spare."""
    try:
        _, devices = hvt_catalog.read_cdl(name, name, cdl)
    except ValueError:  # audit_pair reports what is wrong with the text
        return [f'{name}: the gate fingers cannot be counted from the CDL']
    row = max(sum(int(params['NF']) for fields, params in devices if fields[5].lower().startswith(kind))
              for kind in 'np')
    if row + 1 == icg.columns(name):
        return []
    return [f'{name}: CDL puts {row} gate fingers in a row, the LEF macro has {icg.columns(name)} sites']


def artifact_problems():
    """Check ICG/antenna CDL, LEF and Verilog (SVT and HVT) against the contract and architecture.json."""
    arch, problems = load_architecture(), []
    for cell in ('ICG_X1', 'ICG_X2'):
        svt, hvt = icg.icg_cdl(cell), icg.icg_cdl(cell, 'hvt')
        try:
            hvt_catalog.audit_pair(cell, svt, hvt)
        except ValueError as error:
            problems.append(str(error))
        for flavor, name in (('svt', cell), ('hvt', cell + '_HVT')):
            if 'clock_gating_integrated_cell' not in icg.icg_verilog(cell, flavor):
                problems.append(f'{name}: missing clock gating contract metadata')
    try:
        hvt_catalog.audit_pair('ANTENNA_X1', icg.antenna_cdl(), icg.antenna_cdl('hvt'))
    except ValueError as error:
        problems.append(str(error))
    for master in ('ICG_X1', 'ICG_X2', 'ANTENNA_X1'):
        for flavor, name in (('svt', master), ('hvt', master + '_HVT')):
            problems += _lef_problems(name, arch)
            cdl = icg.antenna_cdl(flavor) if master == 'ANTENNA_X1' else icg.icg_cdl(master, flavor)
            verilog = icg.antenna_verilog(flavor) if master == 'ANTENNA_X1' else icg.icg_verilog(master, flavor)
            header, pins, _ = _lef_macro(icg.lef(name), name)
            lef_pins = list(pins)
            if master == 'ANTENNA_X1':
                problems += _antenna_area_problems(name, cdl, header.get('PIN AREAS', {}))
            cdl_pins = re.search(rf'(?m)^\.subckt {name} (.*)$', cdl)
            if not cdl_pins or cdl_pins[1].split() != lef_pins:
                problems.append(f'{name}: pins differ between CDL and LEF')
            else:
                signals = [p for p in lef_pins if p not in ('VDD', 'VSS')]
                for power, pins in ((True, lef_pins), (False, signals)):
                    if _verilog_header(verilog, name, power) != [(_DIRECTION[p], p) for p in pins]:
                        problems.append(f'{name}: Verilog module name, ports or directions differ from the CDL and '
                                        f'LEF pins (USE_POWER_PINS {"defined" if power else "undefined"})')
            problems += _model_problems(name, cdl, flavor) + _finger_problems(name, cdl)
    return problems


_DIRECTION = {'GCLK': 'output', 'VDD': 'inout', 'VSS': 'inout', 'CLK': 'input', 'EN': 'input', 'TE': 'input',
              'A': 'input'}


# One left-to-right pass; the lexical rules follow the pinned Yosys. `open` is a comment that never ends and `bad` any
# other character (an unfinished string included) that is not accepted outside a comment or string.
_VERILOG_TOKEN = re.compile(
    r"""(?s)(?P<space>[ \t]+)|(?P<newline>\n)|(?P<comment>//[^\n]*|/\*.*?\*/)|(?P<open>/\*)"""
    r"""|(?P<string>"(?:\\.|[^"\\\n])*")|(?P<escaped>\\[^ \t\n]+)|(?P<continuation>\\(?=\n))"""
    r"""|(?P<directive>`[A-Za-z_][A-Za-z0-9_$]*)|(?P<word>[A-Za-z0-9_$]+)|(?P<punct>[!#-/:-@\[\]^{-~])|(?P<bad>.)""")
_HOT_COMMENT = re.compile(r'(?i)(?:synopsys|synthesis)\s*translate_(?:off|on)')  # the pinned reader skips such regions
_TOOL_MACROS = {'YOSYS', 'SYNTHESIS', 'FORMAL', 'VERILATOR', '__ICARUS__'}  # defined by a tool, not by the text
# The rest of the line each ignored directive may have: the pinned reader swallows it, a module included.
_LINE_DIRECTIVES = {'celldefine': '', 'endcelldefine': '', 'resetall': '', 'default_nettype': r'[ \t]+(?:wire|none)',
                    'timescale': r'[ \t]+10{0,2}[ \t]*[munpf]?s[ \t]*/[ \t]*10{0,2}[ \t]*[munpf]?s'}
_DIRECTIVES = {'ifdef', 'ifndef', 'elsif', 'else', 'endif', 'define', 'undef', 'include', *_LINE_DIRECTIVES}


def _verilog_tokens(text, power):
    """The code tokens left after comments and compiler directives, with USE_POWER_PINS defined or not, or None for
    anything not supported. A `define body is not code. A macro use, `include or a test of a tool's own macro in an
    active region is refused, because the text alone does not say what the reader then sees."""
    text = text.replace('\r\n', '\n')
    if '\r' in text or '\0' in text:  # tools disagree about both
        return None
    found = [(m.lastgroup, m[0]) for m in _VERILOG_TOKEN.finditer(text)]
    for kind, token in found:
        if kind in ('open', 'bad') or (kind == 'comment' and _HOT_COMMENT.search(token)) \
                or (kind == 'escaped' and (not re.fullmatch(r'\\[!-~]+', token) or '`' in token)):
            return None
    defined, code, stack, at = {'USE_POWER_PINS'} if power else set(), [], [], 0  # stack: [outer, taken, on, else]

    def operand():
        """The identifier after a directive, or None; moves past it. Only blanks may come before it: the pinned
        reader takes a comment or newline there as the name."""
        nonlocal at
        pair = found[at:at + 2]
        at += 2
        named = len(pair) == 2 and pair[0][0] == 'space' and pair[1][0] == 'word' and re.match('[A-Za-z_]', pair[1][1])
        return pair[1][1] if named else None

    def rest_of_line():
        """The tokens up to the next newline; a backslash directly before a newline joins the next line."""
        nonlocal at
        line = []
        while at < len(found) and found[at][0] != 'newline':
            step = 2 if found[at][0] == 'continuation' else 1
            line += found[at:at + step][:1]
            at += step
        return line

    while at < len(found):
        kind, token = found[at]
        at += 1
        active = not stack or stack[-1][2]
        if kind in ('space', 'newline', 'comment'):
            continue
        if kind != 'directive':
            code += [token] if active else []
            continue
        word = token[1:]
        if word in ('ifdef', 'ifndef', 'elsif'):
            name = operand()
            if name is None or name in _TOOL_MACROS or (found[at:at + 1] and found[at][0] not in ('space', 'newline')) \
                    or (word == 'elsif' and (not stack or stack[-1][3])):
                return None
            true = (name in defined) != (word == 'ifndef')
            if word == 'elsif':
                outer, taken = stack[-1][:2]
                stack[-1] = [outer, taken or true, outer and not taken and true, False]
            else:
                stack.append([active, true, active and true, False])
        elif word == 'else':
            if not stack or stack[-1][3]:
                return None
            stack[-1] = [stack[-1][0], True, stack[-1][0] and not stack[-1][1], True]
        elif word == 'endif':
            if not stack:
                return None
            stack.pop()
        elif not active:
            continue  # the reader still obeys conditionals written after any other directive here
        elif word in ('define', 'undef'):
            name = operand()
            if name is None or name in _DIRECTIVES:
                return None
            if word == 'undef':
                defined.discard(name)
                continue
            for part, body in rest_of_line():  # where the end of the definition is unclear, refuse
                if (part in ('comment', 'string') and '\n' in body) or (body[:2] == '//' and body.endswith('\\')) \
                        or (part == 'escaped' and body.endswith('\\')):
                    return None
            defined.add(name)
        elif word in _LINE_DIRECTIVES:
            tail = ''.join(body for _, body in rest_of_line())
            if not re.fullmatch(_LINE_DIRECTIVES[word] + r'[ \t]*(?://[^\n]*)?', tail):
                return None
        else:
            return None  # `include or a macro use
    return None if stack else code


def _verilog_modules(code):
    """[(name, index of the token after it)] of every module declaration, an escaped name without its backslash, or
    None when a declaration is not `module <name>` followed by `(`, `#` or `;` and closed by its `endmodule`."""
    modules, inside = [], False
    for at, token in enumerate(code):
        if token == 'macromodule':
            return None  # the pinned reader refuses it
        if token == 'module':
            name = code[at + 1] if at + 1 < len(code) else ''
            if inside or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*|\\.+', name) \
                    or code[at + 2:at + 3] not in (['('], ['#'], [';']):
                return None
            modules.append((name.removeprefix('\\'), at + 2))
            inside = True
        elif token == 'endmodule':
            if not inside:
                return None
            inside = False
    return None if inside else modules


def _verilog_header(text, name, power):
    """[(direction, port)] of the one `module <name>(...)` with USE_POWER_PINS defined or not, or None for a missing
    module, any module name defined twice, or syntax this parser does not support. A macro the text does not define
    is undefined, so a misspelled guard drops the power pins. Module bodies are not checked."""
    code = _verilog_tokens(text, power)
    modules = None if code is None else _verilog_modules(code)
    if modules is None or len(dict(modules)) != len(modules):  # any redefinition makes the file unreadable
        return None
    starts = [at for found, at in modules if found == name]
    if not starts or code[starts[0]] != '(' or ')' not in code[starts[0]:]:
        return None
    close = code.index(')', starts[0])
    if code[close + 1:close + 2] != [';']:
        return None
    items, ports, direction = [[]], [], None
    for token in code[starts[0] + 1:close]:
        if token == ',':
            items.append([])
        else:
            items[-1].append(token)
    for item in items:
        if item and item[0] in ('input', 'output', 'inout'):
            direction, item = item[0], item[1:]
            if len(item) == 2 and (item[0] == 'wire' or (item[0] == 'reg' and direction == 'output')):
                item = item[1:]
        if len(item) != 1 or not direction or not re.fullmatch(r'\\?\w+', item[0]):
            return None  # unsupported syntax (range, empty item, no direction): never accepted
        ports.append((direction, item[0].removeprefix('\\')))
    return ports


def _verilog_ports(text, name):
    """Every port name of `module <name>(...)` in order, power pins included; None when unsupported."""
    ports = _verilog_header(text, name, True)
    return ports and [port for _, port in ports]


def shipped_models():
    """Transistor model names defined by the shipped model library."""
    return set(re.findall(r'(?m)^\.model (\w+)\.\d+ ', icg.MODEL.read_text()))


def _model_problems(name, cdl, flavor):
    """The whole CDL inventory: one subcircuit of that name holding only shipped MOS models of the cell's flavor; no
    `.model`, diode or other device, and no second definition."""
    tokens, other = [], []
    statements = [fields for fields in map(str.split, cdl.splitlines()) if fields and fields[0][0] != '*']
    words = [fields[0].lower() for fields in statements]
    whole = (words[:1] == ['.subckt'] and words[-1:] == ['.ends'] and words.count('.subckt') == words.count('.ends') == 1
             and statements[0][1:2] == [name] and statements[-1][1:] in ([], [name]))
    for fields in statements:
        if fields[0][0] in 'mM':
            tokens.append(fields[5] if len(fields) > 5 else '')
        elif fields[0].lower() not in ('.subckt', '.ends'):
            other.append(fields[0])
    allowed = set(icg.MODELS[flavor]) & shipped_models()
    bad = sorted({t for t in tokens if t not in allowed})
    if not tokens:
        return [f'{name}: no transistor in the CDL']
    out = [f'{name}: model token(s) {bad} are not the shipped {flavor} models'] if bad else []
    out += [] if whole else [f'{name}: CDL is not one .subckt {name} ... .ends block']
    return out + ([f'{name}: CDL statement(s) {other} are not a shipped MOS instance'] if other else [])


def _receipt(verdict, summary, metrics, controls, levers=(), inconclusive=False, candidates=None, probe=None):
    candidates = candidates or ['simulator fault', 'design fault']
    probe = probe or {'probe_id': 'rerun_single_cell', 'measurement': 'Re-run one cell bench under the pinned ngspice',
                      'discriminates': candidates}
    probe = probe if inconclusive else None
    return validate_receipt({
        'schema_version': 1, 'case_id': 'hvt53_icg', 'domain': 'digital', 'verdict': verdict,
        'summary': summary, 'metrics': metrics, 'limit_ids': list(LIMITS),
        'levers': list(dict.fromkeys(levers)),  # two audits may say the same; the receipt schema refuses a repeat
        'indistinguishable_candidates': candidates if inconclusive else [],
        'next_best_probe': probe, 'consumer_gate': GATE, 'negative_controls': controls})


def _control(control_id, observed):
    return {'control_id': control_id, 'expected': 'FAIL', 'observed': observed, 'passed': observed == 'FAIL'}


def run(names=FINAL_CELLS, *, jobs=None, ngspice=None, sim_cells=SIM_CELLS):
    """Build the receipt. Simulations run in one scratch directory that is purged on every exit path."""
    names, sim_cells, metrics, fails, controls = tuple(names), tuple(sim_cells), {}, [], []
    ngspice = icg.resolve_ngspice(ngspice)
    if not names or not sim_cells or ngspice is None:
        return _receipt('UNSUPPORTED', 'No cells or comparison cells selected, or ngspice-44.2 is not available',
                        {'cells_selected': len(names), 'comparison_cells': len(sim_cells), 'retained_waveform_bytes': 0}, [],
                        ['Select cells and use the pinned ngspice-44.2'])
    if set(names) <= set(FINAL_CELLS) and not set(names) & set(hvt_catalog.ACTIVE):
        return _receipt('UNSUPPORTED', 'The selection holds only utility cells, which carry no transistor to audit',
                        {'cells_selected': len(names), 'active_cells_selected': 0, 'retained_waveform_bytes': 0}, [],
                        ['Select at least one transistor-bearing cell'])
    jobs = jobs or job_budget()
    with tempfile.TemporaryDirectory() as work:
        try:
            try:
                catalog = hvt_catalog.build_catalog(names, jobs)
                _catalog_metrics(catalog, names, metrics, fails)
                _simulate(catalog, ngspice, work, sim_cells, metrics, fails, controls)
            finally:
                for path in Path(work).rglob('*'):
                    if path.suffix in ('.raw', '.dat'):
                        path.unlink()
                metrics['retained_waveform_bytes'] = sum(
                    p.stat().st_size for p in Path(work).rglob('*') if p.suffix in ('.raw', '.dat'))
        except (ValueError, OSError, KeyError, ArithmeticError, subprocess.SubprocessError, BrokenExecutor) as error:
            # A defect already found stays a defect when a later netlist or bench stops the run.
            if fails or isinstance(error, hvt_catalog.CellDefect):
                found = [*fails, str(error)]
                return _receipt('FAIL', '; '.join(found)[:400], metrics, controls, found)
            return _receipt('INCONCLUSIVE', f'Evidence could not be gathered: {error}', metrics, controls,
                            ['Repair the reported failure and re-run'], inconclusive=True)
    fails += [f'negative control {c["control_id"]} did not fail' for c in controls if not c['passed']]
    if metrics['retained_waveform_bytes'] != 0:
        fails.append('waveform bytes retained')
    # Coverage comes from the entries actually audited, never from the requested names.
    missing = len(set(FINAL_CELLS) - set(catalog))
    metrics['cells_missing'] = missing
    if missing and not fails:
        # Fail closed: a sample is evidence for the sample, not for the 53-cell catalog.
        return _receipt('INCONCLUSIVE', f'Partial coverage: {len(catalog)} of {len(FINAL_CELLS)} cells audited',
                        metrics, controls, ['Run all 53 cells'], inconclusive=True,
                        candidates=['sampled cells representative', 'unsampled cell defect'],
                        probe={'probe_id': 'full_catalog_run', 'measurement': 'Audit all 53 FINAL_CELLS',
                               'discriminates': ['sampled cells representative', 'unsampled cell defect']})
    verdict = 'FAIL' if fails else 'PASS'
    summary = ('HVT catalog, clock gates and protection diode verified' if not fails else '; '.join(fails)[:400])
    return _receipt(verdict, summary, metrics, controls, fails)


def _catalog_metrics(catalog, names, metrics, fails):
    if set(catalog) != set(names):
        fails.append(f'catalog audited {len(catalog)} cells, not the {len(names)} requested: '
                     f'missing {sorted(set(names) - set(catalog))[:5]}, unexpected {sorted(set(catalog) - set(names))[:5]}')
    for key, entry in catalog.items():
        kind = 'utility' if key in hvt_catalog.UTILITY else 'active'
        if entry.get('name') != key or entry.get('kind') != kind or key not in FINAL_CELLS:
            fails.append(f'{key}: catalog entry is not a {kind} FINAL_CELLS entry')
        elif kind == 'active' and not (entry.get('transistors', 0) > 0 and entry.get('hvt_cdl')
                                       and math.isfinite(entry.get('edge_inset_nm', math.nan))
                                       and entry.get('fingers', 0) >= entry['transistors']):
            fails.append(f'{key}: active catalog entry has no audited transistor, CDL, gate fingers or marker')
        elif not {'gate_count', 'excluded_gate'} <= set(entry.get('violations', {})):
            fails.append(f'{key}: catalog entry lacks the drawn-gate and excluded-layer audit')
        elif kind == 'active' and 'layout_problems' not in entry:
            fails.append(f'{key}: catalog entry lacks the netlist and layout audit')
        fails.extend(entry.get('layout_problems', ()))
    active = [e for e in catalog.values() if e['kind'] == 'active']
    utility = [e for e in catalog.values() if e['kind'] == 'utility']
    violations = sum(sum(e['violations'].values()) for e in catalog.values())
    metrics.update(cells_audited=len(catalog), cells_hvt=len(active), cells_utility=len(utility),
                   transistors_hvt=sum(e['transistors'] for e in active), vth_violations=violations,
                   min_vth_edge_inset_nm=min((e['edge_inset_nm'] for e in active), default=0.0))
    if not active:
        fails.append('no active cell audited')
    if violations:
        fails.append(f'{violations} PRJ.VTH/coverage violations')
    fails.extend(artifact_problems())


def _load_netlists(catalog, ngspice, work):
    """Instantiate every audited HVT netlist, and the HVT diode that no bench simulates, in one operating point of the
    pinned ngspice. The text audits cannot know all it refuses (a width past the model bins, say). Returns the count."""
    texts = {f'{key}_HVT': entry['hvt_cdl'] for key, entry in catalog.items() if entry['hvt_cdl']}
    texts['ANTENNA_X1_HVT'] = icg.antenna_cdl('hvt')
    netlists = [(name, hvt_catalog.as_defect(hvt_catalog.read_cdl, name, name, text)[0], text)
                for name, text in texts.items()]

    def load(selected):
        deck = ['netlist load check', f'.lib "{icg.MODEL}" tt', '.temp 27', f'VDD VDD 0 {icg.VDD}']
        for k, (name, ports, text) in enumerate(selected):
            deck += [text, f'X{k} ' + ' '.join('VDD' if p == 'VDD' else '0' for p in ports) + f' {name}']
        icg.run_ngspice('\n'.join([*deck, '.control', 'op', 'quit', '.endc', '.end', '']), ngspice, cwd=work)

    try:
        load(netlists)
    except icg.Refused:
        for netlist in netlists:  # one at a time, to name the cell
            try:
                load([netlist])
            except icg.Refused as error:
                raise hvt_catalog.CellDefect(f'{netlist[0]}: pinned ngspice refuses the netlist ({error})') from error
        raise
    return len(netlists)


def _simulate(catalog, ngspice, work, sim_cells, metrics, fails, controls):
    metrics['netlists_loaded'] = _load_netlists(catalog, ngspice, work)
    ratios = []
    for cell in sim_cells:
        (d_s, i_s), (d_h, i_h) = (delay_leakage(cell, f, ngspice, work) for f in ('svt', 'hvt'))
        if not all(map(math.isfinite, (d_s, i_s, d_h, i_h))) or min(d_s, d_h, i_s, i_h) <= 0:
            raise ValueError(f'{cell}: non-positive or non-finite delay/leakage')
        ratios.append((d_h / d_s, i_h / i_s))
        metrics[f'{cell}_delay_ratio_hvt_over_svt'], metrics[f'{cell}_leak_ratio_hvt_over_svt'] = ratios[-1]
    if not ratios:
        raise ValueError('no HVT/SVT comparison was measured')
    if not all(d > 1 and i < 1 for d, i in ratios):
        fails.append('HVT is not slower and lower-leakage than SVT')
    tpd = {}
    for cell in ('ICG_X1', 'ICG_X2'):
        for flavor in ('svt', 'hvt'):
            m = icg.measure_clock_gate(cell, flavor, ngspice, cwd=work)
            tpd[cell, flavor] = m['tpd']
            metrics[f'{cell}_{flavor}_tpd_ps'] = m['tpd'] * 1e12
            metrics[f'{cell}_{flavor}_glitch_max_v'] = m['glitch_max']
            metrics[f'{cell}_{flavor}_off_max_v'] = m['off_max']
            metrics[f'{cell}_{flavor}_fall_hold_min_v'] = m['fall_hold']
            metrics[f'{cell}_{flavor}_dip_min_v'] = m['dip_min']
            if icg.icg_verdict(m) != 'PASS':
                fails.append(f'{cell} {flavor} failed the gating criteria')
    if not all(tpd['ICG_X2', f] < tpd['ICG_X1', f] for f in ('svt', 'hvt')):
        fails.append('ICG_X2 is not faster than ICG_X1 at 16 fF')
    naive = icg.measure_clock_gate('ICG_X1', 'svt', ngspice, naive=True, cwd=work)['glitch_max']
    metrics['naive_and_glitch_max_v'] = naive
    anti = icg.antenna_metrics(icg.measure_antenna(ngspice, cwd=work))
    bad = icg.antenna_metrics(icg.measure_antenna(ngspice, reversed_polarity=True, cwd=work))
    metrics.update(antenna_leak_max_a=anti['leak_max_a'], antenna_clamp_0p8v_a=anti['clamp_0p8_a'],
                   antenna_reversed_forward_vdd_a=bad['forward_vdd_a'])
    if icg.antenna_verdict(anti) != 'PASS':
        fails.append('ANTENNA_X1 leakage or clamp out of range')
    controls += [_control('svt_model_in_hvt_cell', _svt_in_hvt_observed(catalog)),
                 _control('unlatched_icg_glitch', 'FAIL' if naive > .8 * icg.VDD else 'PASS'),
                 _control('reversed_antenna_diode', 'FAIL' if bad['forward_vdd_a'] > 100e-6 else 'PASS'),
                 _control('thin_vth_marker', _thin_marker_observed())]


def _svt_in_hvt_observed(catalog):
    name = next((n for n, e in catalog.items() if e['kind'] == 'active'), None)
    if name is None:
        raise ValueError('no active cell for the SVT-model control')
    placed = euler_v2.place(name)
    svt = euler_v2.cdl_text(name, placed.columns, placed.centers)
    broken = re.sub(r'([np]fet)_hvt', r'\1_core', catalog[name]['hvt_cdl'], count=1)
    try:
        hvt_catalog.audit_pair(name, svt, broken)
    except ValueError:
        return 'FAIL'
    return 'PASS'


def _thin_marker_observed():
    """A vth marker grown by only 5 nm must trip PRJ.VTH.3."""
    rules = hvt_catalog.hvt_rules()
    cell = euler_v2.place('INV_X1').cell
    kept, _, layer, dbu_nm = hvt_catalog.hvt_rectangles(cell, rules)
    grow = int(5 / dbu_nm)
    thin = tuple((r.x1 - grow, r.y1 - grow, r.x2 + grow, r.y2 + grow)
                 for r in cell.rectangles if (r.layer, r.datatype) == layer['vtg'])
    found = hvt_catalog.marker_violations(kept, thin, layer, rules, dbu_nm)
    return 'FAIL' if found['PRJ.VTH.3'] else 'PASS'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cells', help='comma-separated subset of FINAL_CELLS (default all 53; empty selects none)')
    args = parser.parse_args(argv)
    names = FINAL_CELLS if args.cells is None else tuple(n for n in map(str.strip, args.cells.split(',')) if n)
    receipt = run(names)
    sys.stdout.write(canonical_json(receipt).decode())
    return {'PASS': 0, 'FAIL': 1}.get(receipt['verdict'], 2)
