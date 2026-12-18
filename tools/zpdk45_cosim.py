# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run a transistor victim, feedback latches and open-loop loads.

The bsource_ks1 backend calibrates latch delay scaling for local supplies
from 0.70 to 1.10 V and clamps scaling above 1.10 V. A closed latch
regenerates a state captured near the clock aperture to a rail with a bounded
rational-saturated current. The xspice backend uses fixed latch delays
while logic thresholds and output rail amplitude track the local supply.

The CLI takes a JSON specification with victim (SPICE body), cells (named
CellCalibration arguments), latches and events (lists of keyword objects),
and analysis (Transient arguments). Use SI units throughout. Victim circuits
may refer to libraries by absolute path. Equivalence also takes flat, the
flat SPICE body with the same probes. Run consumes the ledger emitted by
equivalence via --ledger and requires the calibrated circuit and analysis,
with waveforms inside the measured kickback, slew and supply envelope.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import asdict, dataclass, replace
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from importlib.metadata import entry_points
import json
import re
import shlex
from time import perf_counter
import warnings

import numpy as np

from tools import zpdk45_mc as spice_io


_VERSION = 1
_TERMINALS = ('timing', 'supply', 'victim', 'kickback', 'slew')
_INCLUDE = re.compile(r'^\s*(\.include|\.inc|\.lib)(?=\s|$)', re.I)
_LIB_SECTION = re.compile(r"""^\.lib\s+(?:"([^"]+)"|'([^']+)'|([^\s"']+))$""", re.I)
_SOURCE_DRAW = re.compile(r'(?<![^\s,=()"])tr(?:noise|random)(?=[\s,=()+*/^"-])', re.I | re.ASCII)
# Look inside the opening parenthesis to distinguish waveform literals from prose labels.
_SOURCE_LITERAL = re.compile(r"""(?<![^\s,=()"])tr(?:noise|random)(?=\s*(?:\(\s*)?(?:[,=+*/^'{\-]|\d|\.\d))""",
                             re.I | re.ASCII)
_PARAM_CARD = re.compile(r'^\.par\S*\s+', re.I | re.ASCII)
_PARAM_NAME = r"""[^\s=,;(){}"']+"""
_PARAM_PREFIX = re.compile(r'[\w\[\]]+')
_QUOTED_VALUE = r'''"(?:\\.|[^"\\])*"|'[^']*'|\{[^}]*\}'''
_INSTANCE_KEY = rf'({_PARAM_PREFIX.pattern})\s*='
_INSTANCE_ARGS = re.compile(rf'(?<!\S)(?:params:\s*|(?=\(?{_INSTANCE_KEY}))', re.ASCII)
_INSTANCE_ASSIGNMENT = re.compile(rf'{_INSTANCE_KEY}\s*({_QUOTED_VALUE})?', re.ASCII)
_INSTANCE_TOKEN = re.compile(rf'{_PARAM_NAME}|[(),]|\s+', re.ASCII)
_INSTANCE_SEPARATOR = re.compile(r',?\s+|$', re.ASCII)
_PARAM_ASSIGNMENT = re.compile(
    rf'("[^"]+"|{_PARAM_NAME})(?:\s*\(([^()]*)\))?\s*=(?!=)\s*', re.ASCII)
_PARAM_REFERENCE = re.compile(r"""([^\s=,;(){}"'+*/^?:<>!&|%\-]+)(\s*\()?""", re.ASCII)
_DRAW_NAMES = r'a?gauss|a?unif|sgauss|sunif|rnd|limit'
_STOCHASTIC = re.compile(rf'\b({_DRAW_NAMES})\s*\(', re.ASCII)
_BARE_DRAW = re.compile(rf'\b(?:{_DRAW_NAMES}|trnoise|trrandom)\b(?!\s*\()', re.ASCII)
_TRANSIENT_NAME = re.compile(r'\btr(?:noise|random)\b', re.ASCII)
_FUNC_NAME_CHARS = r'[\w!$%#?@.\[\]&]'
_FUNC_NAME = re.compile(rf'{_FUNC_NAME_CHARS}+', re.ASCII)
_FUNC_CALL = re.compile(rf'({_FUNC_NAME_CHARS}+)\s*\(', re.ASCII)
_FUNC_CALL_BOUNDARY = re.compile(r'[!?%&]')
_FUNC = re.compile(rf'^(\.func\S*)\s+({_FUNC_NAME_CHARS}+)\s*\(([^()]*)\)\s*(?:=\s*)?(.+)$',
                   re.ASCII)
_CALL_PUNCTUATION = re.compile(r'[(),]')
# ngspice can remove whitespace next to these function-name characters before expansion.
_LIMIT_PREFIX = re.compile(rf'{_FUNC_NAME_CHARS}\s*$', re.ASCII)
_DETERMINISM_ERROR = ('Co-simulation equivalence requires a deterministic SPICE circuit; '
                      'remove stochastic mismatch draws or use pre-sampled deterministic models')
_CARD_PREFIX = re.compile(r'^(?:[vi][^\s,=)"]*(?:[\s,=()"]+[^\s,=()"][^\s,=)"]*){2}|'
                          r'\.(?:subckt|macro)\s+\S+)', re.I | re.ASCII)
_PWL_NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?[a-z]*'
_PWL_SCALAR = rf"""(?:{_PWL_NUMBER}|"\s*{_PWL_NUMBER}\s*"|\(+\s*{_PWL_NUMBER}\s*\)+|\{{[^{{}}]+\}}|'[^']+')"""
_PWL_START = re.compile(r'(?<![^\s,=()"])pwl\s*\(\s*', re.ASCII)
_PWL_FIELD = re.compile(rf'(?:{_PWL_SCALAR}|{_PARAM_NAME})(?=[\s,)])', re.ASCII)
_PWL_GAP = re.compile(r'[\s,]+', re.ASCII)
_PWL_END = re.compile(r'\)|(?:r|td)\s*=', re.ASCII)
_RESERVED = re.compile(r'^(?![^\S\n]*\*).*(?:_zco_|\bzco_(?:level|delay|delay_drop|sat|adc)\b)', re.I | re.M)
_SHA256 = re.compile(r'[0-9a-f]{64}')
_SCALAR, _STRING, _SOURCE_STRING = range(3)
_UNBOUND = (_SCALAR, False)
_PACKET_STOP_ERROR = 'Switching-current packet extends beyond transient stop'


def _backend(backend, paths):
    if backend not in ('auto', 'xspice', 'bsource_ks1'):
        raise ValueError(f'Unsupported latch backend {backend!r}')
    supplied = {}
    for location in paths:
        path = Path(location)
        name = path.name
        if name not in spice_io.PD_MODULES or name in supplied:
            raise ValueError(f'Refusing XSPICE module {name!r}; only the five PD modules are permitted')
        try:
            resolved = path.resolve()
            if resolved.name != name or path.is_symlink() and not resolved.is_file():
                raise ValueError(f'Refusing XSPICE module {name!r}; only the five PD modules are permitted')
            supplied[name] = resolved.read_bytes() if resolved.is_file() else None
            if supplied[name] is None and resolved.exists():
                raise ValueError(f'Expected an XSPICE module file for {name!r}')
        except (OSError, RuntimeError) as error:
            raise ValueError(f'Cannot read XSPICE module {name!r}: {error}') from error
        if supplied[name] is not None:
            spice_io.check_module(name, supplied[name])
    missing = [name for name in spice_io.PD_MODULES if not supplied.get(name)]
    if backend == 'xspice' and missing:
        raise ValueError(f'Explicit xspice backend requires all five PD XSPICE modules; missing {", ".join(missing)}')
    if backend != 'bsource_ks1' and not missing:
        return 'xspice', tuple((name, supplied[name]) for name in spice_io.PD_MODULES)
    return 'bsource_ks1', ()


def _node(value):
    if not isinstance(value, str) or not spice_io.NODE.fullmatch(value) or '_zco_' in value.lower():
        raise ValueError(f'Invalid or reserved SPICE node {value!r}')
    return value


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_]+', value):
        raise ValueError(f'Invalid latch name {value!r}')
    return value.lower()


def _points(waveform):
    points = np.asarray(waveform, dtype=float)
    if (points.ndim != 2 or points.shape[1] != 2 or len(points) < 3
            or not np.isfinite(points).all() or points[0, 0] != 0
            or np.any(np.diff(points[:, 0]) <= 0) or points[0, 1] != 0 or points[-1, 1] != 0):
        raise ValueError('Current table needs increasing times, and zero current at both ends')
    charge = float(np.trapezoid(points[:, 1], points[:, 0]))
    spice_io.number(charge, positive=True)
    return points, charge


@dataclass(frozen=True)
class CellCalibration:
    r_drv: float
    c_in: float
    i_vdd: tuple

    def __post_init__(self):
        spice_io.number(self.r_drv, positive=True)
        spice_io.number(self.c_in)
        points, _ = _points(self.i_vdd)
        object.__setattr__(self, 'i_vdd', tuple(map(tuple, points.tolist())))


@dataclass(frozen=True)
class Latch:
    name: str
    cell: str
    d: str
    clock: str
    q: str
    supply: str
    delay_s: float
    ground: str = '0'


@dataclass(frozen=True)
class Packet:
    cell: str
    at: float
    supply: str
    ground: str = '0'


def charge_packet(index, event, calibration, *, stop=None):
    """Emit the sampled supply current and return its calibrated charge in C."""
    if type(index) is not int or index < 0:
        raise ValueError('Invalid packet index')
    points, charge = _points(calibration.i_vdd)
    times = points[:, 0] + spice_io.number(event.at)
    if stop is not None:
        stop_s = spice_io.number(stop, positive=True)
        if float(times[-1]) > stop_s:
            raise ValueError(_PACKET_STOP_ERROR)
    current = points[:, 1]
    if (not np.isfinite(times).all() or np.any(np.diff(times) <= 0)
            or abs(np.trapezoid(current, times) - charge) > 1e-6 * charge):
        raise ValueError('Packet start time loses charge at SPICE time precision')
    # Continuations keep long current tables below ngspice's line limits.
    supply, ground = map(_node, (event.supply, event.ground))
    if supply.lower() == ground.lower():
        raise ValueError('Packet supply rails must be distinct')
    samples = [f'{t:.17g} {i:.17g}' for t, i in zip(times, current)]
    pwl = '\n+ '.join(' '.join(samples[i:i + 8]) for i in range(0, len(samples), 8))
    return f'I_zco_{index} {supply} {ground} PWL({pwl})', charge


def _latches(group, cell, backend):
    # Identical input/clock/rail/technology connections can share the logical
    # state and ideal driver. Each Q still has its own output resistance.
    latch = group[0]
    tag = '_zco_' + _name(latch.name)
    d, clock, dd, ss = map(_node, (latch.d, latch.clock, latch.supply, latch.ground))
    if dd.lower() == ss.lower():
        raise ValueError('Latch supply rails must be distinct')
    delay = spice_io.number(latch.delay_s, positive=True)
    state = tag + '_state'
    lines = []
    if cell.c_in:
        capacitance = spice_io.number(cell.c_in * len(group), positive=True)
        lines.extend((f'C{tag}_d {d} {ss} {capacitance:.17g}',
                      f'C{tag}_clk {clock} {ss} {capacitance:.17g}'))
    if backend == 'bsource_ks1':
        # The capacitor stores a normalized logic level, so the latch follows
        # its local rails even with a stopped clock. The DC-only pull-down
        # defines startup; a closed latch then regenerates mid-level states
        # to 0 or 1 (unstable at .5) and carries no current at either rail;
        # zco_sat keeps that current finite, with restoring sign, outside the rails
        # and calls no built-in function that a victim .func could shadow.
        conductance = spice_io.number(1e-15 / delay, positive=True)
        gate = f'zco_level(v({clock},{ss}),v({dd},{ss}))'
        data = f'zco_level(v({d},{ss}),v({dd},{ss}))'
        lines.extend((
            f'C{tag}_state {state} 0 1f',
            f'B{tag}_sample 0 {state} I={{{conductance:.17g}/zco_delay(v({dd},{ss}))*'
            f'({gate}*({data}-v({state}))+(1-{gate})*(time <= 0 ? -v({state}) : '
            f'zco_sat(3*v({state})*(1-v({state}))*(2*v({state})-1))))}}',
        ))
    else:
        lines.extend((
            f'B{tag}_data {tag}_d 0 V={{v({d},{ss})/max(v({dd},{ss}),1m)}}',
            f'B{tag}_clk {tag}_clk 0 V={{v({clock},{ss})/max(v({dd},{ss}),1m)}}',
            f'A{tag}_adc [{tag}_d {tag}_clk] [{tag}_data {tag}_enable] zco_adc',
            f'A{tag}_latch {tag}_data {tag}_enable null null {tag}_out null {tag}_latch',
            f'.model {tag}_latch d_dlatch(data_delay={delay/2:.17g} enable_delay={delay/2:.17g}'
            f' rise_delay={delay/2:.17g} fall_delay={delay/2:.17g} data_load=0 enable_load=0)',
            f'A{tag}_dac [{tag}_out] [{state}] {tag}_dac',
            f'.model {tag}_dac dac_bridge(t_rise={delay:.17g} t_fall={delay:.17g})',
        ))
    # Sense each driver current so delivered charge comes from VDD_LOCAL and
    # clips per output, independent of how calibration keys group the latches.
    lines.append(f'B{tag}_rail {tag}_rail {ss} V={{max(0,min(1,v({state})))*v({dd},{ss})}}')
    senses = []
    for output in group:
        q, name = _node(output.q), _name(output.name)
        if q.lower() in (dd.lower(), ss.lower()):
            raise ValueError('Latch output must be distinct from the supply rails')
        senses.append(f'max(0,i(V_zco_{name}_sense))')
        lines.extend((f'V_zco_{name}_sense {tag}_rail _zco_{name}_drive 0',
                      f'R_zco_{name}_out _zco_{name}_drive {q} {cell.r_drv:.17g}'))
    lines.append(f'B{tag}_load {dd} {ss} I={{{"+".join(senses)}}}')
    return '\n'.join(lines)


@dataclass(frozen=True)
class Circuit:
    body: str
    backend: str
    modules: tuple = ()
    packet_stop_s: float = 0.0
    diagnostic: str | None = None


def _spice_characters(line, quotes):
    quote = ''
    for i, char in enumerate(line):
        yield i, char, quote
        if char in quotes and (not quote or line[i - 1] != '\\'):
            quote = '' if quote == char else quote or char


def _spice_text(line, *, semicolon=True, mask_values=False):
    depth, text = 0, []
    # Double quotes delimit source fields. Single quotes delimit expressions.
    for i, char, quote in _spice_characters(line, "'" if mask_values else "\"'"):
        if not quote and not mask_values and (char == ';' and semicolon or line.startswith('//', i)
                                               or char == '$' and (not i or line[i - 1] in ' \t,')):
            return line[:i]
        if mask_values:
            depth = max(0, depth + (not quote and char == '{') - (not quote and char == '}'))
            text.append(' ' if quote or depth or char in "}'" else char)
    return ''.join(text) if mask_values else line


def _rhs_references(value):
    if not value.startswith('"'):
        yield from (name for name, call in _PARAM_REFERENCE.findall(value) if not call)


def _eval_rhs(value, lookup):
    if value.startswith('"'):
        if _SOURCE_DRAW.search(value):
            return _SOURCE_STRING
        return _SCALAR if re.fullmatch(_PWL_NUMBER, value[1:-1].strip(' \t'), re.ASCII) else _STRING
    return max((lookup(name) for name in _rhs_references(value)), default=_SCALAR)


def _parameter_bindings(assignments):
    for name, bare, value in assignments:
        bare = bare and not name.startswith('"')
        name = name.strip('"')
        if value.startswith('"') and _SOURCE_LITERAL.search(value):
            raise ValueError(_DETERMINISM_ERROR)
        yield name, (value, bare)
        # ngspice can bind just the prefix before punctuation such as a dot.
        prefix = _PARAM_PREFIX.match(name)
        if prefix and prefix[0] != name:
            yield prefix[0], (value, False)


def _parameter_assignments(text, *, header=False):
    """Read assignments outside quotes and grouped expressions on a card."""
    assignment, depth, start = None, 0, 0
    for i, char, quote in _spice_characters(text, "\"'"):
        if quote or i < start:
            continue
        if not depth and (not i or text[i - 1].isspace() or text[i - 1] == ','):
            name_start = i + len('params:') if header and text.startswith('params:', i) else i
            if match := _PARAM_ASSIGNMENT.match(text, name_start):
                if assignment:
                    yield *assignment, text[start:i].rstrip(' \t\v\f,')
                # An attached comma survives in ngspice's parameter name,
                # outside the bare-name substitution pass.
                assignment = (*match.groups(), not i or text[i - 1] != ',')
                start = match.end()
                continue
        depth += (char in '({') - (char in ')}')
    if assignment:
        yield *assignment, text[start:].rstrip(' \t\v\f,')


def _scalar_bindings(assignments):
    return dict(_parameter_bindings((name, bare, value) for name, args, bare, value in assignments if args is None))


def _bare_value_end(args, start):
    """Commas and whitespace separate assignments only outside the expression."""
    end, depth, previous = start, 0, None
    while token := _INSTANCE_TOKEN.match(args, end):
        part = token[0]
        if not depth and (part == ',' or part.isspace()):
            break
        if previous == ')' and not part.isspace() and part[0] not in ',)+-*/^%?:<>&|!':
            raise ValueError(_DETERMINISM_ERROR)
        if part == '(':
            depth += 1
        elif part in (',', ')'):
            if not depth or previous in ('(', ','):
                raise ValueError(_DETERMINISM_ERROR)
            if part == ')':
                depth -= 1
        if not part.isspace():
            previous = part
        end = token.end()
    if depth or end == start:
        raise ValueError(_DETERMINISM_ERROR)
    return end


def _instance_call(statement):
    """Separate the literal subcircuit name from the entire argument list."""
    boundary = _INSTANCE_ARGS.search(statement)
    head = statement[:boundary.start()] if boundary else statement
    fields = head.split()
    if '=' in head or len(fields) < 2 or not re.fullmatch(_PARAM_NAME, fields[-1], re.ASCII):
        raise ValueError(_DETERMINISM_ERROR)
    if not boundary:
        return fields[-1], {}

    args = statement[boundary.end():]
    grouped = args.startswith('(')
    if grouped:
        if not args.endswith(')'):
            raise ValueError(_DETERMINISM_ERROR)
        args = args[1:-1].rstrip()
    assignments = []
    offset = 0
    while True:
        assignment = _INSTANCE_ASSIGNMENT.match(args, offset)
        if not assignment:
            raise ValueError(_DETERMINISM_ERROR)
        offset = assignment.end()
        name, value = assignment.groups()
        if value is None:
            end = _bare_value_end(args, offset)
            value, offset = args[offset:end], end
        assignments.append((name, True, value))
        separator = _INSTANCE_SEPARATOR.match(args, offset)
        if not separator:
            raise ValueError(_DETERMINISM_ERROR)
        offset = separator.end()
        if offset == len(args):
            break
    # In ngspice 44.2 the opening '(' stays attached to the first key.
    # Its default survives, but later whitespace-separated overrides apply.
    return fields[-1], dict(_parameter_bindings(assignments[1:] if grouped else assignments))


def _instance_order(declarations, overrides):
    # ngspice orders the defaults by dependency level, breaking ties in
    # declaration order, before substituting the instance arguments.
    dependencies = {name: {ref for ref in _rhs_references(value) if ref in declarations and ref != name}
                    for name, (value, _) in declarations.items()}
    levels = {}
    try:
        for name in TopologicalSorter(dependencies).static_order():
            levels[name] = 1 + max((levels[ref] for ref in dependencies[name]), default=0)
    except CycleError:
        # An override can break a cycle. Check the effective bindings below.
        pass
    # Numeric arguments are available before any expressions are evaluated.
    for name, (value, _) in (declarations | overrides).items():
        if re.fullmatch(_PWL_NUMBER, value.strip("{}'"), re.ASCII):
            levels[name] = 0
    return {name: (levels[name], index) for index, name in enumerate(declarations) if name in levels}


def _resolve_parameters(bindings, inherited, *, shadowed=None, overrides=None):
    overrides = overrides or {}
    order = _instance_order(bindings, overrides) if overrides else {}
    bindings = bindings | overrides
    local = {(name, False): value for name, (value, _) in bindings.items()}
    # A self-read can use an inherited value or a shadowed header default.
    for name, (value, _) in (shadowed or {}).items():
        if name not in inherited and name in _rhs_references(bindings[name][0]):
            local[name, True] = value
    graph = TopologicalSorter()
    dependencies = {}
    for binding, value in local.items():
        name, _ = binding
        reads = {}
        for reference in _rhs_references(value):
            # An argument that reads a later expression still sees the caller.
            later = (name in overrides and name in order and reference in order
                     and order[reference] > order[name])
            if reference in inherited and (reference == name or later):
                continue
            target = reference, reference == name and (name, True) in local
            if target in local:
                reads[reference] = target
        graph.add(binding, *reads.values())
        dependencies[binding] = reads
    resolved = {}
    try:
        for binding in graph.static_order():
            reads = dependencies[binding]
            resolved[binding] = _eval_rhs(local[binding], lambda name: (
                resolved[reads[name]] if name in reads else inherited.get(name, _UNBOUND)[0]))
    except CycleError as error:
        raise ValueError(_DETERMINISM_ERROR) from error
    return inherited | {name: (resolved[name, False], bare) for name, (_, bare) in bindings.items()}


def _call_arguments(text, start):
    arguments, depth = [], 0
    for token in _CALL_PUNCTUATION.finditer(text, start):
        symbol = token[0]
        if not depth and symbol in ',)':
            value = text[start:token.start()].strip()
            if symbol == ',' or value or arguments:
                arguments.append(value)
            if symbol == ')':
                return arguments
            start = token.end()
        else:
            depth += (symbol == '(') - (symbol == ')')
    raise ValueError(_DETERMINISM_ERROR)


def _function_suffixes(name):
    return tuple(name[boundary.end():] for boundary in _FUNC_CALL_BOUNDARY.finditer(name)
                 if boundary.end() < len(name))


def _function_calls(text):
    for call in _FUNC_CALL.finditer(text):
        # ngspice accepts these operator characters in literal function names
        # and also substitutes formal arguments immediately after them.
        yield call[1], _function_suffixes(call[1]), call.end()


def _check_calls(text, functions, *, source=False):
    for call in _STOCHASTIC.finditer(text):
        if call[1] != 'limit' or functions.get('limit') is None or _LIMIT_PREFIX.search(text[:call.start()]):
            raise ValueError(_DETERMINISM_ERROR)
        args = _call_arguments(text, call.end())
        if len(args) != functions['limit'] or not all(args):
            raise ValueError(_DETERMINISM_ERROR)
    if source and functions and _TRANSIENT_NAME.search(text):
        masked = _spice_text(text, mask_values=True)
        if not _TRANSIENT_NAME.search(masked):
            return
        for native, suffixes, start in _function_calls(masked):
            if any(name in functions for name in (native, *suffixes)) and any(
                    _TRANSIENT_NAME.search(arg) for arg in _call_arguments(masked, start)):
                raise ValueError(_DETERMINISM_ERROR)


def _check_bound_functions(pending, calls, targets, environments):
    # An actual argument can name a helper that is invisible until the
    # caller substitutes it. Keep the scope where each name became available.
    dependencies = {}
    while pending:
        invocation = pending.pop()
        if invocation in dependencies:
            continue
        (binding, scopes), arguments = invocation
        children = dependencies[invocation] = set()
        for native, suffixes, start, body, formals in calls[binding]:
            # A declaration can forward a formal before an invocation binds it.
            bound = dict.fromkeys(formals, (None, ()))
            bound.update(zip(formals, arguments))
            refs = targets(native, suffixes, scopes)
            formal = next((name for name in (native, *suffixes) if name in bound), None)
            actual, origin = bound.get(formal, (None, ()))
            if not refs and actual is None:
                continue
            actuals = tuple(bound.get(arg, (arg, ())) for arg in _call_arguments(body, start))
            if actual is not None:
                name = native.removesuffix(formal) + actual
                contexts = (origin, *(scope for scope in scopes if len(scope) > len(origin)))
                substituted = targets(name, _function_suffixes(name), contexts) if _FUNC_NAME.fullmatch(actual) else ()
                if _BARE_DRAW.search(actual):
                    if name != 'limit' or not substituted:
                        raise ValueError(_DETERMINISM_ERROR)
                    _, context = substituted[0]
                    if environments[context].get(name) != len(actuals) or any(arg == '' for arg, _ in actuals):
                        raise ValueError(_DETERMINISM_ERROR)
                elif not substituted and any(arg and _BARE_DRAW.search(arg) for arg, _ in actuals):
                    raise ValueError(_DETERMINISM_ERROR)
                refs = (*refs, *substituted)
            for target, context in refs:
                supplied = tuple((arg, max(context, origin, key=len)) for arg, origin in actuals)
                children.add((target, supplied))
        pending.extend(children)
    try:
        TopologicalSorter(dependencies).prepare()
    except CycleError as error:
        raise ValueError(_DETERMINISM_ERROR) from error


def _check_functions(cards, parameters, defaults):
    environments, visible, calls, direct = {}, {}, {}, set()

    def expansion(binding, scopes):
        declaration = binding[0]
        return binding, scopes if declaration == scopes[0] else (declaration, *scopes)

    for scope, statements in cards.items():
        definitions = []
        for line in statements:
            if line.startswith('.func'):
                if not (match := _FUNC.fullmatch(line)):
                    raise ValueError(_DETERMINISM_ERROR)
                definitions.append(match.groups())
        assignments = parameters[scope] + defaults.get(scope, ())
        definitions.extend(('.param', name, args, body) for name, args, _, body in assignments if args is not None)
        # ngspice removes braces and whitespace before expanding function bodies.
        definitions = [(directive, name, args, re.sub(r'[\s{}]+', '', body, flags=re.ASCII))
                       for directive, name, args, body in definitions]
        local = {name: len(parameters.split(',')) if parameters.strip() else 0
                 for _, name, parameters, _ in definitions}
        # ngspice accepts other function directives. Require .func for limit.
        if any(name == 'limit' and directive != '.func' for directive, name, _, _ in definitions):
            local['limit'] = None
        functions = environments[scope] = environments.get(scope[:-1], {}) | local
        bindings = visible[scope] = visible.get(scope[:-1], {}) | {name: (scope, name) for name in local}
        for _, name, formals, body in definitions:
            caller = bindings[name]
            sites = calls.setdefault(caller, [])
            arguments = tuple(map(str.strip, formals.split(','))) if formals.strip() else ()
            for native, suffixes, start in _function_calls(body):
                # Formal substitution can occur before literal macro expansion.
                if any(name in arguments for name in (native, *suffixes)):
                    direct.add(caller)
                sites.append((native, suffixes, start, body, arguments))
        # ngspice expands known calls in the declaration scope. Unresolved
        # calls can expand in the scope that first uses the inherited body.
        roots = {name: expansion(binding, (scope,)) for name, binding in bindings.items()}

        def targets(native, suffixes, scopes):
            for index, context in enumerate(scopes):
                if target := visible[context].get(native):
                    return ((expansion(target, scopes[index:]), context),)
            return tuple((roots[name], scope) for name in suffixes if name in roots)

        edges, pending = {}, list(roots.values())
        while pending:
            caller = pending.pop()
            if caller in edges:
                continue
            binding, scopes = caller
            edges[caller] = []
            for native, suffixes, start, body, _ in calls[binding]:
                refs = tuple(target for target, _ in targets(native, suffixes, scopes))
                edges[caller].append((refs, start, body))
                pending.extend(refs)
        dependencies = {caller: {ref for refs, _, _ in sites for ref in refs} for caller, sites in edges.items()}
        callable_expansions = set()
        try:
            for caller in TopologicalSorter(dependencies).static_order():
                if caller[0] in direct:
                    callable_expansions.add(caller)
                for refs, start, body in edges[caller]:
                    if callable_expansions.intersection(refs):
                        callable_expansions.add(caller)
                        if _BARE_DRAW.search(body) and any(
                                _BARE_DRAW.search(arg) for arg in _call_arguments(body, start)):
                            raise ValueError(_DETERMINISM_ERROR)
        except CycleError as error:
            raise ValueError(_DETERMINISM_ERROR) from error
        bound_calls = [(caller, ()) for caller in callable_expansions]

        def check_calls(text, *, source=False):
            _check_calls(text, functions, source=source)
            if callable_expansions:
                for native, suffixes, start in _function_calls(text):
                    for target, context in targets(native, suffixes, (scope,)):
                        if target in callable_expansions:
                            args = _call_arguments(text, start)
                            if any(_BARE_DRAW.search(arg) for arg in args):
                                raise ValueError(_DETERMINISM_ERROR)
                            bound_calls.append((target, tuple((arg, context) for arg in args)))

        for _, _, _, body in definitions:
            if _TRANSIENT_NAME.search(body):
                raise ValueError(_DETERMINISM_ERROR)
            _check_calls(body, functions)
        for _, args, _, value in assignments:
            if args is None:
                check_calls(value)
        for line in statements:
            if not (line.startswith('.func') or _PARAM_CARD.match(line)):
                check_calls(_CARD_PREFIX.sub('', line, count=1), source=line.startswith(('v', 'i')))
        _check_bound_functions(bound_calls, calls, targets, environments)


def _mask_pwl_parameters(values, env, bare_names):
    """Keep scalar PWL fields distinct from keywords the source parser can see."""
    masked = list(values)
    for pwl in _PWL_START.finditer(values):
        offset, fields, keywords = pwl.end(), 0, []
        while field := _PWL_FIELD.match(values, offset):
            scalar = field[0]
            if scalar.startswith(('{', "'")):
                expression = scalar[1:-1]
                if re.search(r"""["']""", expression) or _eval_rhs(expression, lambda name: env.get(name, _UNBOUND)[0]):
                    break
            elif (not re.fullmatch(_PWL_NUMBER, scalar.strip('"() \t'), re.ASCII)
                  and (scalar not in bare_names or env.get(scalar) != (_SCALAR, True))):
                break
            if _TRANSIENT_NAME.fullmatch(scalar):
                if fields == 0:
                    break
                keywords.append(field.span())
            fields += 1
            offset = field.end()
            if not (gap := _PWL_GAP.match(values, offset)):
                break
            offset = gap.end()
        if fields >= 4 and fields % 2 == 0 and _PWL_END.match(values, offset):
            for start, end in keywords:
                masked[start:end] = '0' * (end - start)
    return ''.join(masked)


def _check_determinism(statements):
    """Validate each reachable subcircuit in its instance parameter environment."""
    scope = ()
    cards, headers = {scope: []}, {}
    for statement in statements:
        line = statement.strip().lower()
        if not line:
            continue
        fields = line.split(None, 2)
        if fields[0] in ('.subckt', '.macro') and len(fields) > 1:
            scope += (fields[1],)
            headers[scope] = line if scope not in headers else None
            cards.setdefault(scope, [])
        elif fields[0] in ('.ends', '.eom') and scope:
            scope = scope[:-1]
        else:
            cards[scope].append(line)

    parameters = {scope: tuple(assignment for line in statements if (card := _PARAM_CARD.match(line))
                               for assignment in _parameter_assignments(line[card.end():]))
                  for scope, statements in cards.items()}
    defaults = {scope: tuple(_parameter_assignments(_CARD_PREFIX.sub('', line, count=1), header=True))
                for scope, line in headers.items() if line}
    _check_functions(cards, parameters, defaults)
    checked, active, bare_names = set(), set(), {}

    def eval_scope(scope, inherited, overrides):
        if scope in active:
            raise ValueError(_DETERMINISM_ERROR)
        header = _scalar_bindings(defaults.get(scope, ()))
        body = _scalar_bindings(parameters[scope])
        bindings = {key: value for key, value in header.items() if key not in body} | body
        # Bare-name substitution happens in the declaration scope before
        # expansion. Braced expressions can also read caller-local values.
        lexical_names = bare_names.get(scope[:-1], set()) | {name for name, (_, bare) in bindings.items() if bare}
        bare_names[scope] = lexical_names
        overrides = {name: (value, bindings[name][1]) for name, (value, _) in overrides.items() if name in bindings}
        shadowed = {name: header[name] for name in header.keys() & body.keys() if name not in overrides}
        env = _resolve_parameters(bindings, inherited, shadowed=shadowed, overrides=overrides)
        key = scope, frozenset(env.items())
        if key in checked:
            return
        active.add(scope)
        for statement in cards[scope]:
            if statement.startswith(('v', 'i')) and (prefix := _CARD_PREFIX.match(statement)):
                values = statement[prefix.end():]
                masked = _mask_pwl_parameters(values, env, lexical_names)
                if (_SOURCE_DRAW.search(_spice_text(masked, mask_values=True))
                        or any(env.get(name, _UNBOUND)[0] == _SOURCE_STRING
                               for name, _ in _PARAM_REFERENCE.findall(values))):
                    raise ValueError(_DETERMINISM_ERROR)
            if not statement.startswith('x'):
                continue
            name, overrides = _instance_call(statement)
            parent = scope
            while parent and parent + (name,) not in headers:
                parent = parent[:-1]
            target = parent + (name,)
            if not headers.get(target):
                raise ValueError(_DETERMINISM_ERROR)
            eval_scope(target, env, overrides)
        active.remove(scope)
        checked.add(key)

    eval_scope((), {}, {})


def _snapshot(circuit):
    """Bind the deck to the library bytes that ngspice will actually read."""
    libraries, contents, active = {}, {}, set()

    def section_lines(lines, section):
        first = None
        for index, line in enumerate(lines):
            code = _spice_text(line).strip().lower()
            if first is None:
                if (match := _LIB_SECTION.fullmatch(code)) and section in match.groups():
                    first = index
            elif re.match(r'^\.endl(?=\s|$)', code):
                return range(first, index + 1)
        raise ValueError(f'Missing or unterminated SPICE library section {section!r}')

    def rewrite(body, directory=None, section=None):
        # A library can repeat subcircuit names in separate corner sections.
        # ngspice's log checks apply to its expanded, selected netlist.
        spice_io.circuit_body(body, check_subcircuits=directory is None)
        if directory is not None and circuit.backend != 'flat' and _RESERVED.search(body):
            raise ValueError('Reserved co-simulation identifiers in SPICE library')
        lines = body.split('\n')
        selected = range(len(lines)) if section is None else section_lines(lines, section)
        for index, line in enumerate(lines):
            if index not in selected:
                # ngspice reads .inc directives eagerly, even in unused sections.
                if line.lstrip().lower().startswith('.inc'):
                    lines[index] = '* ' + line
                continue
            if directive := _INCLUDE.match(line):
                command = directive[1].lower()
                arguments = _spice_text(line[directive.end():], semicolon=False)
                lexer = shlex.shlex(arguments, posix=True)
                lexer.escape = ''  # Backslashes in SPICE paths are literal.
                lexer.whitespace_split = True
                lexer.commenters = ';'
                args = list(lexer)
                if command == '.lib' and len(args) == 1:  # Library section definition.
                    lines[index] = line[:directive.end()] + arguments
                    continue
                if len(args) != (2 if command == '.lib' else 1):
                    raise ValueError(f'Invalid {command} in SPICE body')
                path = Path(args[0])
                if directory is None and not path.is_absolute():
                    raise ValueError('SPICE library paths in the circuit must be absolute')
                chosen = args[1].lower() if command == '.lib' else None
                name = capture(path if directory is None else directory / path, chosen)
                lines[index] = ' '.join((command, name, *args[1:]))
        return '\n'.join(lines)

    def capture(path, section):
        try:
            resolved = path.resolve(strict=True)
            target = resolved, section
            if target in active:
                raise ValueError(f'Cyclic SPICE library {path.name!r}')
            key = (*target, path.parent)
            if key not in libraries:
                if resolved not in contents:
                    if not resolved.is_file():
                        raise ValueError(f'Expected a SPICE library file for {path.name!r}')
                    contents[resolved] = resolved.read_text(encoding='utf-8')
                raw = contents[resolved]
                name = spice_io.LIBRARY_NAME.format(len(libraries))
                libraries[key] = (name, raw, '')
                active.add(target)
                libraries[key] = (name, raw, rewrite(raw, path.parent, section))
                active.remove(target)
        except (OSError, RuntimeError) as error:
            raise ValueError(f'Cannot read SPICE library {path.name!r}: {error}') from error
        return libraries[key][0]

    def expand(body, section=None):
        lines = body.split('\n')
        if section is not None:
            selected = section_lines(lines, section)
            lines = lines[selected.start + 1:selected.stop - 1]
        forced, trailing, directive = False, False, False
        for line in filter(None, map(str.strip, lines)):
            joined, forced = forced, line.endswith('\\\\') and (forced or not line.lower().startswith(('*', '$', '.title')))
            if not (code := _spice_text(line).rstrip()) or code.startswith(('*', '#')) and not joined:
                continue
            command, *args = code.lower().split()
            if command in ('.include', '.inc') and len(args) == 1 or command == '.lib' and len(args) == 2:
                yield from expand(staged_libraries[args[0]], args[1] if command == '.lib' else None)
            elif joined or not command.startswith('.title'):
                new_card = code[0] in '.VvIi' or directive and code[0] in 'Xx'
                continuation = joined or code.startswith('+') or trailing and not new_card
                yield (' ' if continuation else '\n') + code.removeprefix('+').rstrip('\\')
                trailing = code.endswith('\\')
                if not continuation:
                    directive = code.startswith('.')

    body = rewrite(circuit.body)
    staged_libraries = {name: text for name, _, text in libraries.values()}
    _check_determinism(''.join(expand(body)).split('\n'))
    modules = tuple(circuit.modules)
    if bool(modules) != (circuit.backend == 'xspice'):
        raise ValueError('XSPICE modules and circuit backend disagree')
    payload = (circuit.body, body, [(raw, staged) for _, raw, staged in libraries.values()],
               [(name, sha256(data).hexdigest()) for name, data in modules])
    fingerprint = sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
    return replace(circuit, body=body, modules=modules), tuple(row[2] for row in libraries.values()), fingerprint


def compose(victim, cells, latches=(), events=(), *, backend='auto', modules=(), stop=None):
    """Combine the three tiers as one KLU circuit with shared analog nodes."""
    spice_io.circuit_body(victim)
    if _RESERVED.search(victim):
        raise ValueError('Reserved co-simulation identifiers')
    mode, libraries = _backend(backend, modules)
    if mode == 'bsource_ks1':
        # Fit the acquisition slowdown to the relative D-to-Q delay of the
        # project flat latch at 1.10, 1.00, 0.85 and 0.70 V, with Rdrv and load
        # in place. The speedup above 1.00 V is clamped at 1.10 V.
        definitions = '\n'.join((
            '.func zco_level(s,dd) {max(0,min(1,(s/max(dd,1m)-.45)/.1))}',
            '.func zco_delay_drop(x) {1+1.18*x+(x<0?-5.2:10)*x*x}',
            '.func zco_delay(dd) {zco_delay_drop(max(-.1,1-dd))}',
            '.func zco_sat(u) {u/(1+(u<0?-u:u))}',
        ))
    else:
        definitions = '.model zco_adc adc_bridge(in_low=.45 in_high=.55 rise_delay=1p fall_delay=1p)'
    names, groups = set(), {}
    for latch in latches:
        name = _name(latch.name)
        if name in names:
            raise ValueError('Duplicate latch name')
        names.add(name)
        spice_io.number(latch.delay_s, positive=True)
        key = (latch.cell, latch.delay_s, *(_node(node).lower()
               for node in (latch.d, latch.clock, latch.supply, latch.ground)))
        groups.setdefault(key, []).append(latch)
    packets = []
    packet_stop_s = 0.0
    try:
        logic = [_latches(group, cells[group[0].cell], mode) for group in groups.values()]
        for i, event in enumerate(events):
            calibration = cells[event.cell]
            line, _ = charge_packet(i, event, calibration, stop=stop)
            packets.append(line)
            end = float(calibration.i_vdd[-1][0]) + spice_io.number(event.at)
            packet_stop_s = max(packet_stop_s, end)
    except KeyError as error:
        raise ValueError(f'Missing cell calibration {error}') from error
    diagnostic = None
    if mode == 'xspice' and groups:
        warnings.warn('xspice latch propagation delay does not track supply droop',
                      UserWarning, stacklevel=2)
        diagnostic = 'xspice_fixed_latch_delay'
    return Circuit('\n'.join((victim, definitions, *logic, *packets)), mode, libraries,
                   packet_stop_s=packet_stop_s, diagnostic=diagnostic)


@dataclass(frozen=True)
class Transient:
    step: float
    stop: float
    probes: dict
    threshold: float
    nominal_vdd: float

    def __post_init__(self):
        spice_io.number(self.step, positive=True)
        spice_io.number(self.stop, positive=True)
        supply = spice_io.number(self.nominal_vdd, positive=True)
        if self.step >= self.stop or not 0 < spice_io.number(self.threshold) < supply:
            raise ValueError('Invalid transient span or crossing threshold')
        if not isinstance(self.probes, dict) or self.probes.keys() != set(_TERMINALS):
            raise ValueError(f'Expected probes {", ".join(_TERMINALS)}')
        if any(not isinstance(value, str) for value in self.probes.values()):
            raise ValueError('Invalid SPICE probe')
        spice_io.probes(dict.fromkeys(self.probes.values()))

    def fingerprint(self):
        plan = json.dumps(asdict(self), sort_keys=True, separators=(',', ':'), allow_nan=False)
        return sha256(plan.encode()).hexdigest()

    @property
    def vectors(self):
        return tuple(dict.fromkeys(self.probes[signal] for signal in _TERMINALS))


def _simulate(circuit, analysis, spice, *, libraries=()):
    vectors = analysis.vectors
    quoted = tuple(f'"{v}"' if '[' in v or ']' in v else v for v in vectors)
    saved = ' '.join(quoted)
    commands = (f'tran {analysis.step:.17g} {analysis.stop:.17g} 0 {analysis.step:.17g}',
                f'wrdata transient.dat {saved}')
    body = f'{circuit.body}\n.options klu\n.save {saved}'
    deck = spice_io._deck(body, commands)

    def receive(work, _):
        data = spice_io.read_table(work / 'transient.dat', 'time', vectors)
        time = data[:, 0]
        if len(time) < 2 or not np.isclose(time[-1], analysis.stop, rtol=2e-15, atol=0) or time[-2] >= time[-1]:
            raise ValueError('Incomplete or unordered transient')
        time[-1] = analysis.stop
        if time[0] != 0 or np.any(np.diff(time) <= 0):
            raise ValueError('Incomplete or unordered transient')
        return time, dict(zip(vectors, data[:, 1:].T))

    start = perf_counter()
    time, columns = spice_io.spice_output(spice, deck, receive, modules=circuit.modules, libraries=libraries)
    return time, {name: columns[vector] for name, vector in analysis.probes.items()}, perf_counter() - start


def _crossings(time, signal, threshold):
    y = signal - threshold
    # Consecutive off-threshold samples are adjacent or bound a threshold plateau.
    off_threshold = np.flatnonzero(y)
    left, right = off_threshold[:-1], off_threshold[1:]
    before, after = y[left], y[right]
    rising = (before < 0) & (after > 0)
    falling = (before > 0) & (after < 0)
    changes = rising | falling
    left, right = left[changes], right[changes]
    adjacent = right == left + 1
    i = left[adjacent]
    crossings = np.empty(len(left), dtype=float)
    crossings[adjacent] = time[i] - y[i] * (time[i + 1] - time[i]) / (y[i + 1] - y[i])
    crossings[~adjacent] = 0.5 * (time[left[~adjacent] + 1] + time[right[~adjacent] - 1])
    return rising[changes], crossings


def _domain(time, signals):
    return (float(np.max(abs(signals['kickback']))),
            float(np.max(abs(np.diff(signals['slew']) / np.diff(time)))))


def _supply(signals):
    supply = signals['supply']
    return float(np.min(supply)), float(np.max(supply))


def _delay_diagnostic(circuit, nominal_vdd, supply_max_v, *, stacklevel):
    if (circuit.backend == 'bsource_ks1'
            and (nominal_vdd > 1.1 or supply_max_v > 1.1 + 1e-6)):
        warnings.warn('bsource_ks1 delay scaling is clamped above 1.1 V',
                      UserWarning, stacklevel=stacklevel)
        return 'bsource_ks1_delay_clamped'
    return circuit.diagnostic


@dataclass(frozen=True)
class EquivalenceLedger:
    """Measured error maxima and operating envelope in SI units."""
    timing_s: float
    droop_v: float
    victim_v: float
    kickback_a: float
    slew_v_per_s: float
    backend: str
    observation_sha256: str
    circuit_sha256: str
    reference_sha256: str
    supply_min_v: float
    supply_max_v: float
    schema_version: int = _VERSION
    diagnostic: str | None = None

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != _VERSION:
            raise ValueError('Unsupported EquivalenceLedger version')
        hashes = (self.observation_sha256, self.circuit_sha256, self.reference_sha256)
        if (self.backend not in ('xspice', 'bsource_ks1')
                or any(not isinstance(value, str) or not _SHA256.fullmatch(value) for value in hashes)):
            raise ValueError('Invalid EquivalenceLedger backend or fingerprint')
        for value in (self.timing_s, self.droop_v, self.victim_v, self.kickback_a, self.slew_v_per_s):
            spice_io.number(value)
        if spice_io.number(self.supply_min_v, signed=True) > spice_io.number(self.supply_max_v, signed=True):
            raise ValueError('Invalid EquivalenceLedger supply envelope')

    def require_domain(self, kickback_a, slew_v_per_s):
        if (spice_io.number(kickback_a) > self.kickback_a
                or spice_io.number(slew_v_per_s) > self.slew_v_per_s):
            raise ValueError('EquivalenceLedger out-of-domain: kickback or slew exceeds calibration')


def equivalence(circuit, flat, analysis, *, spice='ngspice'):
    """Calibrate against the flat reference using linearly interpolated traces."""
    if circuit.packet_stop_s > analysis.stop:
        raise ValueError(_PACKET_STOP_ERROR)
    circuit, libraries, circuit_hash = _snapshot(circuit)
    flat, flat_libraries, reference_hash = _snapshot(Circuit(flat, 'flat'))
    analysis = replace(analysis, probes=dict(analysis.probes))
    t, reduced, reduced_seconds = _simulate(circuit, analysis, spice, libraries=libraries)
    reference_t, reference, flat_seconds = _simulate(flat, analysis, spice, libraries=flat_libraries)
    reduced_min, reduced_max = _supply(reduced)
    flat_min, flat_max = _supply(reference)
    supply_max = max(reduced_max, flat_max)
    diagnostic = _delay_diagnostic(circuit, analysis.nominal_vdd, supply_max, stacklevel=3)
    threshold = analysis.threshold
    edges, crossings = _crossings(t, reduced['timing'], threshold)
    flat_edges, flat_crossings = _crossings(reference_t, reference['timing'], threshold)
    endpoints = reduced['timing'][[0, -1]]
    flat_endpoints = reference['timing'][[0, -1]]
    if (not len(edges) or not np.array_equal(edges, flat_edges)
            or np.any(endpoints == threshold) or np.any(flat_endpoints == threshold)
            or not np.array_equal(endpoints > threshold, flat_endpoints > threshold)):
        raise ValueError('Closed-loop and flat SPICE have different timing edges')
    timing = float(np.max(abs(crossings - flat_crossings)))
    axis = np.union1d(t, reference_t)
    reduced_droop = analysis.nominal_vdd - np.interp(axis, t, reduced['supply'])
    flat_droop = analysis.nominal_vdd - np.interp(axis, reference_t, reference['supply'])
    droop = float(np.max(abs(reduced_droop - flat_droop)))
    victim = float(np.max(abs(np.interp(axis, t, reduced['victim'])
                              - np.interp(axis, reference_t, reference['victim']))))
    kickback, slew = map(max, zip(_domain(t, reduced), _domain(reference_t, reference)))
    ledger = EquivalenceLedger(timing, droop, victim, kickback, slew, circuit.backend,
                               analysis.fingerprint(), circuit_hash, reference_hash,
                               min(reduced_min, flat_min), supply_max, diagnostic=diagnostic)
    return ledger, flat_seconds / reduced_seconds


def run(circuit, analysis, ledger, *, spice='ngspice'):
    """Run all tiers and fail closed before returning an out-of-domain result."""
    time, signals, _ = _run(circuit, analysis, ledger, spice=spice)
    return time, signals


def _run(circuit, analysis, ledger, *, spice):
    if circuit.packet_stop_s > analysis.stop:
        raise ValueError(_PACKET_STOP_ERROR)
    analysis = replace(analysis, probes=dict(analysis.probes))
    if circuit.backend != ledger.backend or analysis.fingerprint() != ledger.observation_sha256:
        raise ValueError('EquivalenceLedger out-of-domain: backend or observations differ from calibration')
    circuit, libraries, circuit_hash = _snapshot(circuit)
    if circuit_hash != ledger.circuit_sha256:
        raise ValueError('EquivalenceLedger out-of-domain: circuit differs from calibration')
    time, signals, _ = _simulate(circuit, analysis, spice, libraries=libraries)
    low, high = _supply(signals)
    diagnostic = _delay_diagnostic(circuit, analysis.nominal_vdd, high, stacklevel=4)
    ledger.require_domain(*_domain(time, signals))
    if low < ledger.supply_min_v or high > ledger.supply_max_v:
        raise ValueError('EquivalenceLedger out-of-domain: supply exceeds calibration')
    return time, signals, diagnostic


def _load(spec):
    transient = Transient(**spec['analysis'])
    cell_specs = spec.get('cells', {})
    if not isinstance(cell_specs, dict):
        raise ValueError('Expected a cells object')
    cells = {name: CellCalibration(**value) for name, value in cell_specs.items()}
    circuit = compose(spec['victim'], cells, [Latch(**row) for row in spec.get('latches', ())],
                      [Packet(**row) for row in spec.get('events', ())],
                      backend=spec.get('backend', 'auto'), modules=spec.get('modules', ()),
                      stop=transient.stop)
    return circuit, transient


def main(argv=None, *, counterfactual=None):
    """The counterfactual handler accepts a JSON spec dict and returns a JSON result."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('run', 'equivalence', 'counterfactual'):
        command = commands.add_parser(name)
        command.add_argument('spec', type=Path)
        if name != 'counterfactual':
            command.add_argument('--spice', default='ngspice')
        if name == 'run':
            command.add_argument('--ledger', type=Path, required=True)
        if name == 'counterfactual':
            command.add_argument('--plugin', help='zpdk45_cosim.counterfactual entry point name')
    args = parser.parse_args(argv)
    try:
        spec = spice_io.read_json(args.spec)
        if args.command == 'counterfactual':
            if args.plugin:
                matches = list(entry_points(group='zpdk45_cosim.counterfactual', name=args.plugin))
                if len(matches) != 1:
                    raise ValueError('Expected exactly one installed counterfactual entry point')
                counterfactual = matches[0].load()
            if counterfactual is None:
                raise ValueError('A counterfactual handler is required')
            result = counterfactual(spec)
        else:
            circuit, transient = _load(spec)
            if args.command == 'equivalence':
                ledger, _ = equivalence(circuit, spec['flat'], transient, spice=args.spice)
                result = asdict(ledger)
            else:
                ledger = EquivalenceLedger(**spice_io.read_json(args.ledger))
                if 'flat' in spec and _snapshot(Circuit(spec['flat'], 'flat'))[2] != ledger.reference_sha256:
                    raise ValueError('EquivalenceLedger out-of-domain: flat reference differs from calibration')
                time, signals, diagnostic = _run(circuit, transient, ledger, spice=args.spice)
                result = {'time': time.tolist(), **{key: values.tolist() for key, values in signals.items()},
                          'diagnostic': diagnostic}
            if result['diagnostic'] is None:
                del result['diagnostic']
        print(json.dumps(result, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
