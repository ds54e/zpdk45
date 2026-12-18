# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shift versus functional equivalence of the scan flip-flop, with a broken-wire control.

Three independent layers must agree that the next state is D when SE is low and SI when
SE is high, for every (D, SI) pair: the switch-level logic of the scan topology, an
ngspice run of the transistor netlist, and the Liberty text after the test cell group is
added. The Liberty layer also requires every measured table byte to be unchanged, the
test cell pin roles to match the scan selection, and the setup and hold conditions of
D, SI and SE to follow from the same state function.
"""
from itertools import product
from math import isfinite
from pathlib import Path
import re
import tempfile

from checks.common import single_thread_env
from checks.evidence_schema import validate_receipt
from checks.liberty import validation
from generators.digital.stdcells import euler_v2, scan_attr
from generators.digital.liberty.config import corner_cdl, switch_value
from generators.digital.liberty.parse import numbers, parse, unquote
from generators.digital.stdcells.generate import build, cdl, topology
from generators.digital.stdcells.scan import SCAN_CELL, scan_selection
from generators.klayout.manifest import executable
from generators.pcells.tapvia import ROOT
from tools.zpdk45_drc import run_tool

CONSUMER_GATE = 'v50-digital-scan-test-cell'
LIMIT_IDS = ['limit.standard-cells-and-technology-lef', 'limit.liberty-characterization']
SHIPPED = ROOT/'liberty/zpdk45_std__tt_1p00V_27C__max.lib'
BROKEN = ('broken_scan_wire', 'open_si_wire')
PERIOD, EDGE = 4e-9, 50e-12
_, DATA, SERIAL, ENABLE = scan_selection(SCAN_CELL)
VECTORS = list(product((0, 1), repeat=3))  # (SE, D, SI)


def expected(se, d, si):
    return si if se else d


def _swapped(wire):
    """Net renames that model the wiring fault, applied to the netlist and to the metadata."""
    return {'broken_scan_wire': {SERIAL: ENABLE, ENABLE: SERIAL}, 'open_si_wire': {SERIAL: SERIAL+'_OPEN'}}.get(wire, {})


def switch_level(wire):
    """Mismatches of the scan multiplexer, from the transistor rows of the real topology."""
    rows = [(i, p, *(_swapped(wire).get(n, n) for n in (d, g, s))) for i, p, d, g, s in topology(SCAN_CELL)[1]]
    node = next(row[2] for row in rows if row[0] == 'SCAN0N')
    bad = []
    for se, d, si in VECTORS:
        try:
            value = switch_value(rows, {DATA: d, SERIAL: si, ENABLE: se}, node)
        except ValueError:  # a floating or shorted node is a mismatch as well
            value = None
        if value != expected(se, d, si):
            bad.append(f'switch level SE={se} D={d} SI={si}: got {value}')
    return bad


def _pwl(events):
    points, level = [(0, 0)], 0
    for time, value in events:
        if value != level:
            points += [(time, level), (time+EDGE, value)]
            level = value
    return 'PWL(' + ' '.join(f'{t:.6g} {v}' for t, v in points) + ')'


def spice_deck(wire, work):
    """Each vector is clocked twice: first the opposite of the expected state, then the vector."""
    waves = {pin: [] for pin in (DATA, SERIAL, ENABLE, 'CLK')}
    measures = []
    for k, (se, d, si) in enumerate(VECTORS):
        for cycle, (pin_se, pin_d, pin_si) in enumerate(((0, 1-expected(se, d, si), 0), (se, d, si))):
            start = (2*k+cycle)*PERIOD
            for pin, value in ((ENABLE, pin_se), (DATA, pin_d), (SERIAL, pin_si)):
                waves[pin].append((start+.2e-9, value))
            waves['CLK'] += [(start+1e-9, 1), (start+3e-9, 0)]
        measures.append(f'.meas tran q{k} find v(Q) at={(2*k+1)*PERIOD+2.8e-9:.6g}')
    connection = {DATA: DATA, SERIAL: SERIAL, ENABLE: ENABLE, **_swapped(wire)}
    lines = ['Scan flip-flop shift equivalence', f'.include {Path(work)/"SDFF_X1.cdl"}',
             f'.lib "{ROOT/"models/lib/zpdk45_mc.lib"}" tt', 'VDD VDD 0 1.0', 'VSS VSS 0 0.0', '.temp 27',
             '.options tnom=27']
    lines += [f'V{pin} {pin} 0 {_pwl(events)}' for pin, events in waves.items()]
    lines += [f'Xdut {connection[DATA]} {connection[SERIAL]} {connection[ENABLE]} CLK Q VDD VSS {SCAN_CELL}',
              'Cload Q 0 2f', 'Ropen SI_OPEN 0 1G', f'.tran 2p {2*len(VECTORS)*PERIOD:.6g} 0 2p', *measures, '.end', '']
    return '\n'.join(lines)


def spice(wire):
    """Mismatches of the clocked next state in the transistor-level netlist."""
    with tempfile.TemporaryDirectory() as work:
        (Path(work)/'SDFF_X1.cdl').write_text(corner_cdl(cdl(build(SCAN_CELL)), 'tt'))
        (Path(work)/'deck.sp').write_text(spice_deck(wire, work))
        run = run_tool([executable('ngspice'), '-n', '-Dno_spinit', '-b', 'deck.sp'], timeout=120, cwd=work,
                       env=single_thread_env(), capture_output=True, text=True)
        raw = list(Path(work).rglob('*.raw'))
    found = dict(re.findall(r'(?m)^(\w+)\s*=\s*(\S+)', run.stdout))
    if run.returncode or raw or any(f'q{k}' not in found for k in range(len(VECTORS))):
        raise ValueError('ngspice did not produce every next-state measurement')
    samples = [float(found[f'q{k}']) for k in range(len(VECTORS))]
    return [f'spice SE={se} D={d} SI={si}: Q={sample:.3f} V'
            for (se, d, si), sample in zip(VECTORS, samples)
            if not isfinite(sample) or abs(sample - expected(se, d, si)) > .1]


def sensitising(target, pins=(DATA, SERIAL, ENABLE)):
    """Conditions on the other pins under which the next state follows `target`."""
    others = [p for p in pins if p != target]
    cubes = set()
    for bits in product('01', repeat=len(others)):
        env = {p: int(b) for p, b in zip(others, bits)}
        low, high = (expected(*(dict(env, **{target: v})[p] for p in (ENABLE, DATA, SERIAL))) for v in (0, 1))
        if low != high:
            cubes.add(bits)
    while True:
        merged, used = set(), set()
        for a, b in product(cubes, repeat=2):
            diff = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
            if len(diff) == 1 and '-' not in (a[diff[0]], b[diff[0]]):
                merged.add(a[:diff[0]] + ('-',) + a[diff[0]+1:])
                used |= {a, b}
        if not merged:
            break
        cubes = (cubes - used) | merged
    return {' & '.join(('' if bit == '1' else '!')+p for p, bit in zip(others, cube) if bit != '-') for cube in cubes}


def _faults():
    """Change one real attribute of the outer flip-flop or the selected timing arc."""
    def fault(attribute, old, new, pin=None, timing=None):
        target = (('pin', (pin,)), ('timing', ())) if pin else (('ff', ('IQ', 'IQN')),)

        def mutate(text):
            for path, _, attrs in scan_attr._groups(text):
                if path[1:] != (('cell', (SCAN_CELL,)), *target):
                    continue
                values = {key: unquote(token[0]) for key, token in attrs.items()}
                if values.get('timing_type') == timing and values.get(attribute) == old:
                    token = attrs[attribute]
                    return text[:token.start()] + f'"{new}"' + text[token.end():]
            raise ValueError(f'Missing Liberty control target: {attribute}')

        return mutate

    return {
        'liberty_next_state_ignores_si': fault('next_state', '(!SE & D) | (SE & SI)', DATA),
        'liberty_setup_arc_from_si': fault('related_pin', 'CLK', SERIAL, DATA, 'setup_rising'),
        'liberty_clock_to_q_mode': fault('when', ENABLE, '!' + ENABLE, 'Q', 'rising_edge'),
    }


def _liberty_boolean(expression, pins):
    """Evaluate a Liberty expression with AND, XOR and OR in decreasing precedence."""
    if not isinstance(expression, str):
        raise ValueError('Expected a Liberty boolean expression')
    tokens = []
    end = 0
    for match in re.finditer(r'\w+|\S', expression):
        tokens.append((match.start() > end, match.group()))
        end = match.end()
    tokens.append((False, ''))
    atoms = {'0': 0, '1': 1, **pins}
    index = 0

    def primary():
        nonlocal index
        invert = 0
        while tokens[index][1] == '!':
            invert ^= 1
            index += 1
        token = tokens[index][1]
        index += 1
        if token == '(':
            value = parse_or()
            if tokens[index][1] != ')':
                raise ValueError('Expected closing parenthesis')
            index += 1
        elif token in atoms:
            value = atoms[token]
        else:
            raise ValueError('Expected a Liberty boolean operand')
        return value ^ invert

    def parse_and():
        nonlocal index
        value = primary()
        while True:
            spaced, token = tokens[index]
            if token in ('*', '&'):
                index += 1
            elif not (spaced and (token in atoms or token in ('(', '!'))):
                return value
            value &= primary()

    def parse_xor():
        nonlocal index
        value = parse_and()
        while tokens[index][1] == '^':
            index += 1
            value ^= parse_and()
        return value

    def parse_or():
        nonlocal index
        value = parse_xor()
        while tokens[index][1] in ('+', '|'):
            index += 1
            value |= parse_xor()
        return value

    value = parse_or()
    if tokens[index][1]:
        raise ValueError('Unexpected token in Liberty boolean expression')
    return value


def _state_mismatches(cell):
    """Evaluate the outer flip-flop next_state expression for all eight vectors."""
    states = cell.children('ff')
    if len(states) != 1 or 'next_state' not in states[0].attrs:
        return ['liberty outer ff has no single next_state']
    expression = states[0].attrs['next_state']
    bad = []
    for se, d, si in VECTORS:
        try:
            value = _liberty_boolean(expression, {ENABLE: se, DATA: d, SERIAL: si})
        except (ValueError, RecursionError):
            return [f'liberty next_state {expression!r} cannot be evaluated']
        if value != expected(se, d, si):
            bad.append(f'liberty next_state SE={se} D={d} SI={si}: got {value}')
    return bad


def _table_problems(lib, cell):
    """Required scan arcs: Q drives IQ in both modes and every table holds finite data of its template size."""
    out = [p for p in cell.children('pin') if p.args == ('Q',)]
    problems = []
    if len(out) != 1 or out[0].attrs.get('function') != 'IQ' or 'three_state' in out[0].attrs:
        return ['liberty outer pin Q does not drive IQ in both scan modes']
    dims = {t.args[0]: tuple(len(numbers(t.attrs.get(i, ()))) if i in t.attrs else 0 for i in ('index_1', 'index_2'))
            for t in lib.children('lu_table_template')}
    wanted = [(out[0], 'rising_edge', ('cell_rise', 'cell_fall', 'rise_transition', 'fall_transition'), mode)
              for mode in ('SE', '!SE')]
    wanted += [(p, kind, ('rise_constraint', 'fall_constraint'), None) for p in cell.children('pin')
               if p.args in ((DATA,), (SERIAL,), (ENABLE,)) for kind in ('setup_rising', 'hold_rising')]
    for pin, kind, tables, mode in wanted:
        arcs = [g for g in pin.children('timing') if g.attrs.get('timing_type') == kind
                and (mode is None or g.attrs.get('when') == mode)]
        if not arcs:
            problems.append(f'liberty {pin.args[0]} {kind} {mode or ""} arc is missing')
        for arc in arcs:
            for name in tables:
                found = arc.children(name)
                if len(found) != 1 or not _table_ok(found[0], dims):
                    problems.append(f'liberty {pin.args[0]} {kind} {arc.attrs.get("when")} {name} has no numeric table')
    return problems


def _table_ok(group, dims):
    rows = group.attrs.get('values')
    shape = dims.get(group.args[0] if group.args else None)
    try:
        if shape:  # A local index_1 or index_2 overrides the axis of the template.
            shape = tuple(len(numbers(group.attrs[i])) if i in group.attrs else n
                          for i, n in zip(('index_1', 'index_2'), shape))
        # Only a complex values("row", ...) attribute is a table; a simple `values : "..."` is not (OpenSTA rejects it).
        return isinstance(rows, (list, tuple)) and bool(rows) and bool(shape) and all(shape) and len(rows) == shape[0] and all(
            len(numbers(row)) == shape[1] for row in rows)
    except ValueError:
        return False


def _views(text):
    """Return measured and annotated views, accepting only canonical existing groups."""
    try:
        return text, scan_attr.inject(text)
    except ValueError:
        return scan_attr.strip(text), text


def liberty(wire, text=None):
    """Mismatches in the injected Liberty text; measured bytes outside the group must stay."""
    source = SHIPPED.read_bytes().decode() if text is None else text
    plain, clean = _views(source)
    restored = scan_attr.strip(clean) if source == plain else scan_attr.inject(plain)
    bad = [] if restored == source else ['measured Liberty bytes changed by injection']
    lib = parse(clean)
    cells = [c for c in lib.children('cell') if c.args == (SCAN_CELL,)]
    if len(cells) != 1:
        return bad + [f'liberty has {len(cells)} {SCAN_CELL} cells, expected one']
    cell, = cells
    test, = cell.children('test_cell')
    for pin in test.children('pin'):
        if wire == 'open_si_wire' and pin.args == (SERIAL,):
            test.groups.remove(pin)
        elif wire == 'broken_scan_wire' and pin.args in ((SERIAL,), (ENABLE,)):
            pin.attrs['signal_type'] = 'test_scan_enable' if pin.args == (SERIAL,) else 'test_scan_in'
    netlist = cdl(build(SCAN_CELL))
    reset = scan_attr.RESET_SCAN_CELL
    if any(c.args == (reset,) for c in lib.children('cell')):
        placed = euler_v2.place(reset)
        netlist += euler_v2.cdl_text(reset, placed.columns, placed.centers)
    try:  # Test cell, pin and supply inventory, and every sequential state and timing arc of the library.
        validation.scan_structure(lib, netlist)
    except ValueError as error:
        bad.append(f'liberty structure: {error}')
    bad += _state_mismatches(cell) + _table_problems(lib, cell)
    want = {DATA: None, SERIAL: 'test_scan_in', ENABLE: 'test_scan_enable', 'CLK': None, 'Q': 'test_scan_out'}
    have = {pin.args[0]: pin.attrs.get('signal_type') for pin in test.children('pin')}
    if have != want:
        bad.append(f'liberty roles {have} differ from the scan selection {want}')
    for pin in (DATA, SERIAL, ENABLE):
        timing = [g for p in cell.children('pin') if p.args == (pin,) for g in p.children('timing')]
        arcs = {kind: {g.attrs.get('when') for g in timing if g.attrs.get('timing_type') == kind}
                for kind in ('setup_rising', 'hold_rising')}
        if any(found != sensitising(pin) for found in arcs.values()):
            bad.append(f'liberty timing arcs of {pin} {arcs} differ from {sorted(sensitising(pin))}')
        if any(g.attrs.get('related_pin') != 'CLK' for g in timing):
            bad.append(f'liberty timing arcs of {pin} are not all related to CLK')
    return bad


def evaluate(wire=None, text=None):
    """Mismatches of every layer for the given wiring: none is the pass condition."""
    return switch_level(wire) + spice(wire) + liberty(wire, text)


def _control(name, mismatches):
    observed = 'FAIL' if mismatches else 'PASS'
    return dict(control_id=name, expected='FAIL', observed=observed, passed=observed == 'FAIL')


def _liberty_control(name, fault, text):
    """A Liberty-only control; one whose target is absent from the text under test is inconclusive, not fatal."""
    try:
        return _control(name, liberty(None, fault(text)))
    except ValueError:
        return dict(control_id=name, expected='FAIL', observed='INCONCLUSIVE', passed=False)


def run(wire=None):
    """Validated receipt for the correct wiring or, with `wire`, for one broken wiring."""
    mismatches = evaluate(wire)
    controls = []
    if wire is None:
        controls = [_control(name, evaluate(name)) for name in BROKEN]
        shipped, clean = _views(SHIPPED.read_bytes().decode())
        try:
            scan_attr.inject(clean)
            twice = []
        except ValueError:
            twice = ['a second injection raised ValueError']
        controls.append(_control('duplicate_test_cell', twice))
        controls += [_liberty_control(name, fault, shipped) for name, fault in _faults().items()]
        mismatches += [f'negative control {c["control_id"]} escaped' for c in controls if not c['passed']]
    verdict = 'FAIL' if mismatches else 'PASS'
    return validate_receipt(dict(
        schema_version=1, case_id='scan_shift_equiv' + (f'_{wire}' if wire else ''), domain='digital',
        verdict=verdict,
        summary=(f'{SCAN_CELL}: next state is D for SE=0 and SI for SE=1 in the switch-level, transistor and '
                 'Liberty layers.' if verdict == 'PASS' else f'{SCAN_CELL}: {len(mismatches)} mismatches, '
                 f'first: {mismatches[0]}'),
        metrics=dict(vectors=len(VECTORS), layers=3, mismatches=len(mismatches)),
        limit_ids=LIMIT_IDS, levers=mismatches[:5], indistinguishable_candidates=[], next_best_probe=None,
        consumer_gate=CONSUMER_GATE, negative_controls=controls))

