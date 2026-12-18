# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Cross-view consistency audit of standard cells: LEF, GDS, Liberty, CDL and Verilog against 36 named defects.

A cell record holds the five parsed views. A rule runs on a cell only when its applicability test holds, and that test
reads, where it can, a view other than the one the rule judges. Findings outside the 36-defect catalog carry the id D00.
A ViewDialect names the supplies, transistor models and layout layers; without one the ZPDK45 dialect applies. SPEF is
not read, and nothing is simulated: the delay, slew and capacitance rules compare with the sealed library of the same
name, where there is one. A cell with timing and no delay tables to compare with is listed as unreferenced."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
import gzip
import hashlib
import io
from itertools import product
import math
import os
from pathlib import Path
import re
import stat
import struct
import zlib

from generators.digital.flow import kit_select
from generators.digital.liberty import parse as liberty
from generators.digital.liberty.config import CORNERS
from generators.digital.stdcells.lef import difference, intersection
from generators.pcells.tapvia import Inputs, ROOT
from generators.zprobe.schema import validate_receipt
from tools.strict_io import atomic_write_file, canonical_json, parse_strict_json, safe_path

SUPPLIES, PG_TYPES = {'VDD': 'POWER', 'VSS': 'GROUND'}, {'VDD': 'primary_power', 'VSS': 'primary_ground'}
NAME = r'[A-Za-z_]\w*'
# The instance parameters that the project's CDL writers emit. Any other (DELVTO, say) changes the circuit unseen.
CDL_PARAMS = {'W', 'L', 'AS', 'AD', 'PS', 'PD', 'NF', 'M'}
WIRE = r'poly|(m|metal)[1-9][0-9]?'  # conventional conductor names used without technology LEF
ICG_ROLES = ('clock_gate_clock_pin', 'clock_gate_enable_pin', 'clock_gate_test_pin', 'clock_gate_out_pin')
TIMING = ('cell_rise', 'cell_fall', 'rise_transition', 'fall_transition', 'rise_constraint', 'fall_constraint')
CONSTRAINT = ('setup', 'hold', 'recovery', 'removal', 'min_pulse', 'non_seq', 'skew', 'nochange', 'minimum_period')
SPICE_SCALE = {'': 1, 'f': 1e-15, 'p': 1e-12, 'n': 1e-9, 'u': 1e-6, 'm': 1e-3}
SIZE_LIMIT = 16 * 1024 * 1024
LIBERTY = ROOT / 'liberty'
SEALS = ('record.json', 'assembly_manifest.json')  # the record beside released libraries, with their sha256
SEALED_NAME = re.compile(r'zpdk45_(std__|v\d+_)', re.IGNORECASE)  # how the file names of sealed libraries begin
NEAR_ZERO_NS = 0.002  # how far an entry may move from a shipped one that is not positive
# Tables and their slew axes are held in ns and load axes in fF, whatever units a library states.
TIME_NS = {'fs': 1e-6, 'ps': 1e-3, 'ns': 1.0, 'us': 1e3, 'ms': 1e6, 's': 1e9}
DELAYS, SLEWS = ('cell_rise', 'cell_fall'), ('rise_transition', 'fall_transition')
CHECKS = ('setup_', 'hold_', 'recovery_', 'removal_')  # timing types of the constraints of a storage cell
# Pin attributes besides `capacitance` that a timer takes as the load of an input pin.
EDGE_CAPS = ('rise_capacitance', 'fall_capacitance', 'rise_capacitance_range', 'fall_capacitance_range')
# Axis variables that pinned OpenSTA takes in a constraint table and in a delay or transition table.
CHECK_AXES = {'constrained_pin_transition', 'related_pin_transition', 'related_out_total_output_net_capacitance'}
DELAY_AXES = {'input_net_transition', 'input_transition_time', 'total_output_net_capacitance',
              'related_out_total_output_net_capacitance'}
SLEW_AXES = ('input_net_transition', 'input_transition_time')
# Output edges that a combinational timing group of each type gives to a timer.
EDGES = {'combinational': {'rise', 'fall'}, 'combinational_rise': {'rise'}, 'combinational_fall': {'fall'}}
ATOM = r'(?:\w|\[\^?[\w-]+\])\??'  # a dialect pattern: names, [classes], flat groups, `|` and `?`; it matches quickly
SIMPLE = re.compile(rf'(?:{ATOM}|\((?:{ATOM}|\|)*\)\??|\|)+', re.ASCII)
# One whole `always` event control: `*`, or a list of names, each with an optional edge. No expressions.
EVENT = r'(?:(?:posedge|negedge)\s+)?[A-Za-z_]\w*'
CONTROL = re.compile(rf'\balways\s*@\s*(?:\*|\(\s*(?:\*|{EVENT}(?:(?:\s*,|\s+or\b)\s*{EVENT})*)\s*\))')
# Each name of a control with its edge, which is empty for a level term.
TERM = re.compile(r'(?:\b(posedge|negedge)\s+)?\b(?!(?:always|or)\b)([A-Za-z_]\w*)')
# One pass over Verilog: a string, a comment, or outside both what the pinned Yosys reads otherwise (a backslash, ...).
LEXEME = re.compile(r'("(?:\\.|[^"\\\n])*")|(/\*.*?\*/|//[^\n]*)|(\\|"|/\*)', re.DOTALL)
# The directives that are read, each alone on its line: the pinned Yosys swallows the rest of some such lines.
LINE_DIRECTIVE = re.compile(r'`(?:celldefine|endcelldefine|resetall|default_nettype[ \t]+(?:wire|none)|'
    r'timescale[ \t]+10{0,2}[ \t]*[munpf]?s[ \t]*/[ \t]*10{0,2}[ \t]*[munpf]?s)(?=[ \t\r]*$)', re.MULTILINE)
# Outside `specify`, read declarations, assignments and `always` blocks with scalar ports and nets.
# Other constructs (`if`, `case`, instances, gates, `integer`, `signed` and ranges) can change the circuit unseen.
KIND = r'(?:input|output|inout)(?:\s+(?:wire|reg))?'
ITEM = (rf'\s*(?:(?:{KIND}|wire|reg)\s+{NAME}(?:\s*,\s*{NAME})*\s*;|'
        r'assign\s+\w+\s*=[^;,]*;|always\s*@\s*(?:\*|\([^()]*\))'
        r'(?:\s*(?:begin\b|end\b|else\b|(?:if\s*\((?:[^()]|\([^()]*\))*\)\s*)?\w+\s*<?=[^;]*;))+)')
BODY = re.compile(rf'(?:{ITEM})*\s*')
# A plain decimal. Python also takes `2_00` and digits of other scripts, which the tools read otherwise.
DECIMAL = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?'
# The one Liberty value with blanks in it: an arithmetic expression, as an input_voltage group states it.
OPERAND = rf'(?:[A-Za-z_]\w*|{DECIMAL})'
EXPRESSION = re.compile(rf'{OPERAND}(?:\s*[-+*/]\s*{OPERAND})+')
SENSES = {'positive_unate': {1}, 'negative_unate': {-1}, 'non_unate': {1, -1}}
# Limits of table value / shipped value, as used by the calibration runs that name D29 to D31.
DELAY_LOW, SLEW_LOW, TABLE_HIGH = 0.75, 0.65, 1.40
# D32: the factor allowed on a shipped capacitance, and fF per um of pin gate width (shipped ones: 0.44 to 5.1).
CAP_FACTOR, CAP_PER_UM = 3, (0.1, 20)

def _require(condition, message):
    if not condition: raise ValueError(message)

# A SPICE node name with only its ASCII letters in upper case: ngspice keeps other characters apart.
_node = lambda name: name.encode().upper().decode()

def _power_ports(supplies):
    """The one conditional read, as if defined: supply port declarations or names. Others depend on a tool's macros."""
    rail = '(?:%s)' % '|'.join(map(re.escape, supplies))
    return re.compile(rf'`ifdef[ \t]+USE_POWER_PINS\b((?:\s*,?\s*inout(?:\s+wire)?\s+{rail}\b'
                      rf'(?:\s*,\s*{rail}\b)*\s*;?)+\s*,?|(?:\s*,\s*{rail}\b)+)\s*`endif\b')

# Liberty pg_type values that a POWER or a GROUND supply may state.
PG_CLASSES = {'POWER': {'primary_power', 'backup_power', 'internal_power', 'nwell', 'deepnwell'},
              'GROUND': {'primary_ground', 'backup_ground', 'internal_ground', 'pwell', 'deeppwell'}}

@dataclass(frozen=True)
class ViewDialect:
    """The library conventions that the rules read; construction refuses an inconsistent set.

    supplies: rail name -> LEF USE (POWER or GROUND). cdl_rail_order: the rails in the order in which CDL lists them
    after the signal pins (else that of supplies). Only with project_references are timing tables compared with
    the sealed libraries of this project. pg_types: rail name -> the Liberty pg_type, or the types accepted. power_rail
    and ground_rail carry the cell current. pmos_bulk and nmos_bulk are the rails of the transistor bodies (if not
    given: the only rail of that kind, else the one typed nwell or pwell). A model matches just one of nmos_models and
    pmos_models. Patterns, compiled too, must be SIMPLE. With a subckt_suffix, a model that ends with it needs an X
    instance and any other an M instance; with None either is accepted. layers maps active, poly, nimplant and pimplant
    (or only nwell) and every LEF layer name (marker_nplus/marker_pplus may be the implants) to a GDS layer or [layer,
    datatype]; layers and grid_um (micrometres) are given together, or both come from tech/. Only with voltage_in_name
    does a part such as `_1p00V_` of a library name state its voltage. Without hvt_model_mark and hvt_cell_suffix the
    HVT naming rule applies to no cell. require_timing_reference=False states that no sealed library exists: timing
    without one then does not make a verdict INCONCLUSIVE. A well inside the cell needs implant layers and a drawn
    connection from a device contact to the body rail."""
    supplies: dict
    pg_types: dict
    power_rail: str
    ground_rail: str
    nmos_models: object
    pmos_models: object
    nmos_bulk: str = None
    pmos_bulk: str = None
    subckt_suffix: str = None
    sealed_name_re: object = SEALED_NAME
    layers: dict = None
    grid_um: float = None
    polarity_fn: object = None
    hvt_model_mark: str = None
    hvt_cell_suffix: str = None
    require_timing_reference: bool = True
    cdl_rail_order: tuple = None
    project_references: bool = False
    voltage_in_name: bool = False

    def __post_init__(self):
        put = lambda name, value: object.__setattr__(self, name, value)
        _require(isinstance(self.supplies, dict) and isinstance(self.pg_types, dict)
                 and all(isinstance(v, (str, list, tuple, set, frozenset)) for v in self.pg_types.values()),
                 'supplies and pg_types: objects; a pg_type is a name or a list of names')
        rails = dict(self.supplies)
        _require(rails and all(re.fullmatch(NAME, n) and use in PG_CLASSES for n, use in rails.items())
                 and len({_node(n) for n in rails}) == len(rails), 'supplies: distinct names, each POWER or GROUND')
        types = {n: frozenset([v] if isinstance(v, str) else v) for n, v in self.pg_types.items()}
        _require(types.keys() == rails.keys() and all(v and v <= PG_CLASSES[rails[n]] for n, v in types.items()),
                 'pg_types: one entry per supply, of its POWER or GROUND kind')
        put('supplies', rails)
        put('pg_types', types)
        order = tuple(rails) if self.cdl_rail_order is None else self.cdl_rail_order
        _require(isinstance(order, (list, tuple)) and len(order) == len(rails) and set(order) == rails.keys(),
                 'cdl_rail_order: a list with every supply once')
        put('cdl_rail_order', tuple(order))
        for field, use, well in (('power_rail', 'POWER', None), ('ground_rail', 'GROUND', None),
                                 ('pmos_bulk', 'POWER', 'nwell'), ('nmos_bulk', 'GROUND', 'pwell')):
            name = getattr(self, field)
            if name is None and well:
                kind = [n for n in rails if rails[n] == use]
                found = kind if len(kind) == 1 else [n for n in kind if well in types[n]]
                name = found[0] if len(found) == 1 else None
            _require(rails.get(name) == use, f'{field}: name a {use} supply')
            put(field, name)
        for field, flags in (('nmos_models', 0), ('pmos_models', 0), ('sealed_name_re', re.IGNORECASE)):
            value = getattr(self, field)
            text = value.pattern if isinstance(value, re.Pattern) else value
            _require(value is SEALED_NAME or isinstance(text, str) and len(text) <= 128 and SIMPLE.fullmatch(text)
                     and text.count('?') + text.count('|') <= 8, f'{field}: expected a short, simple regex')
            put(field, re.compile(value, flags) if isinstance(value, str) else value)
        words, flags = (self.subckt_suffix, self.hvt_model_mark, self.hvt_cell_suffix), (self.require_timing_reference,
            self.project_references, self.voltage_in_name)
        _require(all(v is None or isinstance(v, str) for v in words) and bool(words[1]) == bool(words[2]) and all(
            type(v) is bool for v in flags), 'suffixes, HVT marks or flags: wrong form')
        _require((self.layers is None) == (self.grid_um is None), 'layers and grid_um are given together')
        if self.layers is not None:
            _require(isinstance(self.layers, dict) and all(type(v) is int or isinstance(v, (
                list, tuple)) for v in self.layers.values()), 'layers: a GDS layer or [layer, datatype] each')
            pairs = {n: (v, 0) if type(v) is int else tuple(v) for n, v in self.layers.items()}
            _require(all(len(v) == 2 and all(type(i) is int and 0 <= i < 32768 for i in v) for v in pairs.values()),
                     'layers: a GDS layer or [layer, datatype] each')
            if {'marker_nplus', 'marker_pplus'} <= pairs.keys() and not {'nimplant', 'pimplant'} & pairs.keys():
                pairs.update(nimplant=pairs['marker_nplus'], pimplant=pairs['marker_pplus'])
            implants = {'nimplant', 'pimplant'} & pairs.keys()
            _require({'active', 'poly'} <= pairs.keys() and (len(implants) == 2 or not implants and 'nwell' in pairs),
                     'layers: need active, poly and either nimplant with pimplant or nwell')
            _require(type(self.grid_um) in (int, float) and 0 < self.grid_um < math.inf, 'grid_um: positive number')
            put('layers', pairs)
        put('power_ports_re', _power_ports(rails))

    def known(self, model):
        return bool(self.nmos_models.fullmatch(model)) != bool(self.pmos_models.fullmatch(model))
    def polarity(self, model):
        """'n' or 'p'; None for a model that the dialect does not place."""
        if self.polarity_fn: return self.polarity_fn(model)
        return ('n' if self.nmos_models.fullmatch(model) else 'p') if self.known(model) else None

ZPDK45_DIALECT = ViewDialect(supplies=SUPPLIES, pg_types=PG_TYPES, power_rail='VDD', ground_rail='VSS',
    nmos_models=r'nfet_(core|hvt)(_x)?', pmos_models=r'pfet_(core|hvt)(_x)?', subckt_suffix='_x', polarity_fn=lambda
    model: model[0], hvt_model_mark='_hvt', hvt_cell_suffix='_HVT', project_references=True, voltage_in_name=True)

def _resolve(dialect):
    dialect = ZPDK45_DIALECT if dialect is None else dialect
    _require(isinstance(dialect, ViewDialect), 'dialect: expected a ViewDialect')
    return dialect
_dialect = lambda c: c.get('dialect') or ZPDK45_DIALECT

def _add(table, name, value, what):
    """Insert once; an identical repeat (per-cell and merged files) is accepted, a different one is refused."""
    _require(table.setdefault(name, value) == value, f'conflicting definitions of {what} {name}')
def _number(token, finite=True):
    """float() of a plain decimal (or, where a rule reports it, nan or inf)."""
    _require(re.fullmatch(rf'\s*(?:{DECIMAL}|[+-]?(?:nan|inf))\s*', str(token), re.IGNORECASE)
             and (not finite or math.isfinite(float(token))), f'unsupported or non-finite number: {token}')
    return float(token)

# A Liberty axis, from a quoted list or its parts.
_axis = lambda value: [_number(v) for v in (','.join(value) if isinstance(value, tuple) else value).split(',')]

def read_file(path):
    """Bytes of a regular file, never through a link and never more than the cap; .gz is expanded within it."""
    with os.fdopen(os.open(safe_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        _require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), f'not a regular file: {path}')
        raw = stream.read(SIZE_LIMIT + 1)
    if str(path).endswith('.gz') and len(raw) <= SIZE_LIMIT:
        try:
            raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read(SIZE_LIMIT + 1)
        except (OSError, EOFError, zlib.error) as error:
            raise ValueError(f'unreadable gzip file {path}: {error}') from error
    _require(len(raw) <= SIZE_LIMIT, f'{path} exceeds {SIZE_LIMIT} bytes')
    return raw

def input_files(root, suffixes):
    """Sorted files below root with one of the suffixes; links, special files and '..' are refused."""
    _require('..' not in Path(root).parts, f"'..' in input path: {root}")
    found, pending = [], [safe_path(root)]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                else:
                    _require(entry.is_file(follow_symlinks=False), f'link or special file: {entry.path}')
                    if entry.name.endswith(suffixes): found.append(Path(entry.path))
    return sorted(found)

def write_receipt(out, record):
    """Write the receipt atomically into a directory of mode 0700, which is created if missing."""
    _require('..' not in Path(out).parts, f"'..' in output path: {out}")
    path = safe_path(out, allow_missing=True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _require(stat.S_IMODE(path.parent.stat().st_mode) == 0o700, f'output directory must have mode 0700: {path.parent}')
    atomic_write_file(path, canonical_json(record))
def _table(group, key, templates, reach, ns, ff):
    pin, template = key[0], templates.get(group.args[0] if group.args else '', {})
    axes = {n: group.attrs.get(f'index_{n}', template.get(f'index_{n}')) for n in (1, 2)}
    load = next((n for n in (1, 2) if template.get(f'variable_{n}') == 'total_output_net_capacitance'), None)
    edge = next((n for n in (1, 2) if template.get(f'variable_{n}') in SLEW_AXES), None)
    values = group.attrs.get('values')
    _require(values, f'{pin}: {group.name} has no values')
    rows = [values] if isinstance(values, str) else values
    index, slew = (None if n is None or axes[n] is None else [unit * v for v in _axis(axes[n])]
                   for n, unit in ((load, ff), (edge, ns)))
    # The slew runs down the rows only as the first of two axes; a table of one axis is one row.
    return dict(pin=pin, key=(*key, group.name), kind=group.name, load=load, by_row=edge == 1 and 'variable_2' in
        template, rows=[[ns * _number(v, finite=False) for v in row.split(',')] for row in rows], index=index,
        slew=slew, reach=reach)

def _usable(group, templates):
    """Whether a timer can read it: a template above the cell or `scalar`, fit axis variables and axes, that shape."""
    name = group.args[0] if len(group.args) == 1 else None
    template = templates.get(name, {} if name == 'scalar' else None)
    if template is None: return False
    variables = [template.get(f'variable_{n}') for n in (1, 2, 3)]
    while variables and variables[-1] is None: variables.pop()
    axes = [group.attrs.get(f'index_{n}', template.get(f'index_{n}')) for n in range(1, len(variables) + 1)]
    allowed = CHECK_AXES if group.name.endswith('constraint') else DELAY_AXES
    if len(variables) > 2 or len(set(variables)) < len(variables) or not set(variables) <= allowed or None in axes:
        return False
    axes = [_axis(a) for a in axes]
    n_rows, n_columns = [1] * (2 - len(axes)) + [len(a) for a in axes]
    values = group.attrs.get('values')
    rows = [values] if isinstance(values, str) else values
    return ([len(r.split(',')) for r in rows] == [n_columns] * n_rows
            and all(a < b for axis in axes for a, b in zip(axis, axis[1:])))

def _missing_tables(arc, kind, pin, state):
    """Delay, transition or constraint tables that a timing group of this type needs and lacks."""
    have, both = {g.name for g in arc.groups}, {'rise_constraint', 'fall_constraint'}
    if kind.startswith(CHECKS[:2]): return both - have
    if kind.startswith(CHECKS):
        # Only the release of an asynchronous control is checked: its rise if it is active low.
        controls = {re.sub(r'\s', '', (state or {}).get(k, '')) for k in ('clear', 'preset')}
        if {pin, '!' + pin} & controls:
            return {'rise_constraint' if '!' + pin in controls else 'fall_constraint'} - have
        return set() if both & have else both
    if kind.startswith(CONSTRAINT): return set()
    # Clear arcs and *_fall types only move the output down; preset arcs and *_rise types only move it up.
    unused = {'clear': 'rise', 'preset': 'fall'}.get(kind) or {'_fall': 'rise', '_rise': 'fall'}.get(kind[-5:])
    needed = {n for edge in ('rise', 'fall') if edge != unused for n in (f'cell_{edge}', f'{edge}_transition')}
    return needed - have

def bad_table_entries(tables):
    """(pin, table, value) of every non-finite entry, and of every negative delay or transition entry."""
    return [(t['pin'], t['kind'], v) for t in tables for row in t['rows'] for v in row
            if not math.isfinite(v) or (v < 0 and not t['kind'].endswith('constraint'))]
def impossible_negatives(tables):
    """Negative entries that no measurement explains. A slow input edge can give a small negative 50 % delay, as in the
    shipped fast corner. A transition is never negative; a delay is refused at the fastest input edge, without a slew
    axis, or if the output crosses 50 % before the input ramp starts (delay < -slew * 50 / (upper - lower slew))."""
    found = []
    for t in tables:
        for i, row in enumerate(t['rows']):
            for j, v in enumerate(row):
                if v < 0 and not t['kind'].endswith('constraint'):
                    k, slew = i if t['by_row'] else j, t['slew'] or []
                    if t['kind'].endswith('transition') or not 0 < k < len(slew) or v < -t['reach'] * slew[k]:
                        found.append((t['pin'], t['kind'], v))
    return found

def _unsplit_values(text):
    """Refuse a blank or comment inside a value: the project's reader joins `0.0 003` to 0.0003, a timer stops."""
    value = []
    for match in liberty.LEX.finditer(text):
        if match[0].startswith(('/*', '//', '\\')): continue
        if match[0] not in ';:,(){}':
            value.append(match)
            continue
        if len(value) > 1:
            raw = text[value[0].start():value[-1].end()]
            _require(raw == ''.join(m[0] for m in value) or EXPRESSION.fullmatch(raw), f'split Liberty value: {raw!r}')
        value = []
def _header_model(library, text):
    """The delay_model declared before the first cell group, else None: a timer applies no later one to cells above."""
    depth, word = 0, ''
    for match in liberty.LEX.finditer(text):
        following = match[0]
        if following.startswith(('/*', '//', '\\')): continue
        if depth == 1 and (word, following) == ('cell', '('): return None
        if depth == 1 and (word, following) == ('delay_model', ':'): return library.attrs.get('delay_model')
        depth, word = depth + (following == '{') - (following == '}'), following
    return None
def _unshared_pin_lines(text):
    """Refuse two pin groups of one group that begin on one line: pinned OpenSTA gives both the attributes of one."""
    open_groups, word, line, begun, at = [set()], '', 1, 1, 0
    for match in liberty.LEX.finditer(text):
        line, at, token = line + text.count('\n', at, match.start()), match.start(), match[0]
        if token.startswith(('/*', '//', '\\')): continue
        if token == '{':
            open_groups.append(set())
        elif token == '}':
            open_groups.pop()
        elif (word, token) == ('pin', '('):
            _require(begun not in open_groups[-1], f'line {begun}: two Liberty pin groups begin on one line')
            open_groups[-1].add(begun)
        word, begun = token, line

def parse_liberty_cells(text, dialect=None):
    """Cells of one library (brace-depth parser; pg_pins are no signal pins); the dialect states name voltages."""
    dialect, library = _resolve(dialect), liberty.parse(text)
    _unsplit_values(text)
    _unshared_pin_lines(text)
    lower, upper = (_number(library.attrs.get(f'slew_{end}_threshold_pct_rise', d)) for end, d in
                    (('lower', 20), ('upper', 80)))
    _require(0 <= lower < upper <= 100, 'invalid slew thresholds')
    title, unit = library.args[0], library.attrs.get('capacitive_load_unit', ('', ''))
    scale = {'pf': 1000, 'ff': 1}.get(unit[-1].lower())
    _require(scale, 'capacitive_load_unit in pf or ff is required')
    scale *= _number(unit[0])
    _require(0 < scale < math.inf, 'capacitive_load_unit must be finite and positive')
    stated_time = re.fullmatch(r'(1|10|100)(fs|ps|ns|us|ms|s)', str(library.attrs.get('time_unit')))
    _require(stated_time, 'time_unit of 1, 10 or 100 fs, ps, ns, us, ms or s is required')
    to_ns = int(stated_time[1]) * TIME_NS[stated_time[2]]
    named = dialect.voltage_in_name and re.search(r'_(\d+)p(\d+)V_', title)
    stated = [_number(g.attrs['voltage']) for g in library.children('operating_conditions') if 'voltage' in g.attrs]
    stated += [float(f'{named[1]}.{named[2]}')] if named else []
    nominal = library.attrs.get('nom_voltage')
    volts = dict(nom=math.nan if nominal is None else _number(nominal), stated=stated)
    model, templates, cells = _header_model(library, text), {}, {}
    for cell in library.groups:  # in file order: a timer knows only the templates defined above a cell
        if cell.name == 'lu_table_template': templates[cell.args[0]] = cell.attrs
        if cell.name != 'cell': continue
        name = cell.args[0]
        _require(name not in cells and not cell.children('bus') and not cell.children('bundle'),
                 f'{name}: repeated cell, or bus/bundle pins, which are not supported')
        pins, arcs, typed, tables, partial = {}, [], [], [], []
        state = next(({'kind': g.name, 'names': g.args, **g.attrs} for g in cell.groups if g.name in ('ff', 'latch')),
                     None)
        for pin in cell.children('pin'):
            _require(len(pin.args) == 1 and pin.args[0] not in pins, f'{name}: unsupported or repeated pin')
            attrs, label = pin.attrs, pin.args[0]
            _require('three_state' not in attrs, f'{name} {label}: three_state outputs are not supported')
            pins[label] = dict(direction=attrs.get('direction'), clock=attrs.get('clock') == 'true', capacitance=scale *
                _number(attrs['capacitance']) if 'capacitance' in attrs else None, function=attrs.get('function',
                attrs.get('state_function')), roles=[r for r in ICG_ROLES if attrs.get(r) == 'true'], edge_caps=[(k,
                scale * _number(v)) for k in EDGE_CAPS if k in attrs for v in ([attrs[k]] if isinstance(attrs[k], str)
                else attrs[k])])
            for arc in pin.children('timing'):
                kind, when = arc.attrs.get('timing_type', 'combinational'), arc.attrs.get('when', '')
                source, keyed = arc.attrs.get('related_pin', ''), kind
                clock = re.sub(r'\s', '', (state or {}).get('clocked_on', (state or {}).get('enable', '')))
                if 'timing_type' not in arc.attrs and source.split() == [clock.lstrip('!')]:
                    keyed = 'falling_edge' if clock.startswith('!') else 'rising_edge'  # as a timer infers it
                arcs += [(related, label, arc.attrs.get('timing_sense'), kind, when) for related in source.split()]
                typed += [(related, label, kind) for related in source.split() if 'timing_type' in arc.attrs]
                tables += [_table(g, (label, source, keyed, when), templates, 50 / (upper - lower), to_ns, scale)
                           for g in arc.groups if g.name in TIMING]
                partial += [(source, label, when, name) for name in _missing_tables(arc, kind, label, state)]
                partial += [(source, label, when, f'unusable {g.name}')
                            for g in arc.groups if g.name in TIMING and not _usable(g, templates)]
        test = [{p.args[0]: p.attrs.get('signal_type') for p in g.children('pin')} for g in cell.children('test_cell')]
        cells[name] = dict(library=title, delay_model=model, volts=dict(volts), signal_pins=pins,
            area=_number(cell.attrs['area']) if 'area' in cell.attrs else math.nan, timing_arcs=arcs, typed_arcs=typed,
            tables=tables, partial_arcs=partial, state=state, pg_pins={g.args[0]: g.attrs.get('pg_type') for g in
            cell.children('pg_pin')}, test_cell=test[0] if test else None,
            icg=cell.attrs.get('clock_gating_integrated_cell'), has_ff_or_latch=state is not None, clock_pin=next((p for
            p in pins if pins[p]['clock']), None), nonfinite_or_negative_table_entries=bad_table_entries(tables))
    return cells

def _lef_blocks(keyword, text):
    """(name, body) of every `keyword name` line closed by `END name`; an unclosed one is refused."""
    found = re.findall(rf'(?ms)^[ \t]*{keyword}[ \t]+([^\s;]+)[ \t]*$(.*?)^[ \t]*END[ \t]+\1[ \t]*$', text)
    _require(len(found) == len(re.findall(rf'(?m)^[ \t]*{keyword}[ \t]+[^\s;]+[ \t]*$', text))
             == len({name for name, _ in found}) or keyword == 'SITE', f'unbalanced or repeated LEF {keyword}')
    return found
def _lef_shape(body):
    size = re.search(r'\bSIZE\s+(\S+)\s+BY\s+(\S+)\s*;', body)
    _require(size, 'LEF block has no SIZE')
    site, symmetry = re.search(r'\bSITE\s+(\S+)\s*;', body), re.search(r'\bSYMMETRY\s+([^;]*);', body)
    x, y = map(_number, ' '.join(re.findall(r'\bORIGIN\b([^;]*);', body) or ['0 0']).split())  # one pair, or refused
    return dict(size=(_number(size[1]), _number(size[2])), origin=(x, y), site=site and site[1],
                symmetry=symmetry[1].split() if symmetry else [])
def _lef_shapes(body):
    """(layer, rectangle) pairs of a PORT or OBS body; other geometry forms are refused."""
    _require(not re.search(r'\b(POLYGON|PATH|VIA|ITERATE)\b', body), 'unsupported LEF geometry')
    shapes, layer = [], None
    for key, rest in re.findall(r'\b(LAYER|RECT)\s+([^;]*);', body):
        if key == 'LAYER':
            layer = rest.split()[0]
        else:
            x1, y1, x2, y2 = map(_number, rest.split()[-4:])
            shapes.append((layer, (x1, y1, x2, y2)))
    return shapes
def _lef_without_comments(text):
    return re.sub(r'("[^"]*")|#[^\n]*', lambda m: '""' if m[1] else '', text)
def _lef_layer_types(text):
    """Top-level layer declarations in technology stack order."""
    text = re.sub(r'\bPROPERTYDEFINITIONS\b.*?\bEND\s+PROPERTYDEFINITIONS\b', '', text, flags=re.IGNORECASE | re.DOTALL)
    # A geometry layer selection ends in a semicolon, with optional pin geometry qualifiers.
    starts = [match for match in re.finditer(r'\bLAYER\s+([^\s;]+)\s*([^\s;]+|;)', text, re.IGNORECASE)
              if match[2].upper() not in (';', 'EXCEPTPGNET', 'SPACING', 'DESIGNRULEWIDTH')]
    types = {}
    for i, start in enumerate(starts):
        name = start[1]
        limit = starts[i + 1].start() if i + 1 < len(starts) else len(text)
        body = text[start.start(2):limit]
        end = re.search(rf'\bEND\s+{re.escape(name)}(?=\s|$)', body, re.IGNORECASE)
        _require(end, f'unbalanced LEF layer {name}')
        stated = re.findall(r'\bTYPE\s+(\w+)\s*;', body[:end.start()], re.IGNORECASE)
        _require(len(stated) == 1, f'LEF layer {name}: expected one TYPE')
        _add(types, name, stated[0].upper(), 'LEF layer')
    return types
def _lef_via_stacks(text):
    """Layer names in each VIA, and whether it uses fixed shapes."""
    for name, body in re.findall(r'\bVIA\s+([^\s;]+)(?:\s+(?:DEFAULT|GENERATED))?\s+'
            r'((?:LAYER|VIARULE|RESISTANCE|FOREIGN|PROPERTY|TOPOFSTACKONLY)\b.*?)\bEND\s+\1(?=\s|$)',
            text, re.IGNORECASE | re.DOTALL):
        fixed = re.findall(r'\bLAYER\s+([^\s;]+)\s*;', body, re.IGNORECASE)
        generated = re.findall(r'\bLAYERS\s+([^;]+);', body, re.IGNORECASE)
        if fixed or generated:
            _require(not generated or len(generated) == 1 and not fixed, f'LEF VIA {name}: conflicting layers')
            yield tuple(fixed or generated[0].split()), bool(fixed)

def parse_lef_macros(text, dialect=None):
    """(sites, macros) of a cell LEF. Nothing read here depends on the dialect, which is only checked."""
    _resolve(dialect)
    return _parse_lef_macros(_lef_without_comments(text))
def _parse_lef_macros(text):
    sites, macros = {}, {}
    for name, body in _lef_blocks('SITE', text): _add(sites, name, _lef_shape(body), 'LEF site')
    for name, body in _lef_blocks('MACRO', text):
        pins, blocks = {}, _lef_blocks('PIN', body)
        _require(len(blocks) == len(re.findall(r'(?m)^[ \t]*PIN\b', body)), f'unsupported LEF pin form in {name}')
        for pin, inner in blocks:
            attrs = dict(re.findall(r'\b(DIRECTION|USE|ANTENNAGATEAREA|ANTENNADIFFAREA)\s+([^\s;]+)', inner))
            gate, diff = (_number(attrs[k]) if k in attrs else None for k in ('ANTENNAGATEAREA', 'ANTENNADIFFAREA'))
            pins[pin] = dict(direction=attrs.get('DIRECTION'), use=attrs.get('USE', 'SIGNAL'), gate=gate, diff=diff,
                             shapes=_lef_shapes(inner))
        obs = [s for block in re.findall(r'(?ms)^\s*OBS\s*$(.*?)^\s*END\s*$', body) for s in _lef_shapes(block)]
        outline = _lef_shape(re.sub(r'(?ms)^[ \t]*PIN[ \t]+(\S+)[ \t]*$.*?^[ \t]*END[ \t]+\1[ \t]*$', '', body))
        _add(macros, name, dict(outline, pins=pins, obs=obs), 'LEF macro')
    return sites, macros

_gds_real = lambda d: (-1 if d[0] & 128 else 1) * int.from_bytes(d[1:8], 'big') / 2 ** 56 * 16.0 ** ((d[0] & 127) - 64)

def parse_gds_cells(data):
    """Flat GDSII: boxes per (layer, datatype), (layer, x, y, texttype) per label text; um. Non-rectangles: refused."""
    cells, name, cell, element, unit, at = {}, None, None, None, None, 0
    while at + 4 <= len(data):
        size, kind = struct.unpack_from('>HB', data, at)
        _require(size >= 4 and at + size <= len(data), 'truncated GDS record')
        body, at = data[at + 4:at + size], at + size
        if kind == 3:
            unit = _gds_real(body[8:16]) * 1e6
        elif kind == 5:
            name, cell = None, dict(boxes={}, labels={})
        elif kind == 6:
            name = body.rstrip(b'\0').decode('ascii')
        elif kind in (8, 12):
            element = dict(kind=kind)
        elif kind in (13, 14, 22):
            element[kind] = int.from_bytes(body, 'big', signed=True)
        elif kind == 16:
            _require(len(body) % 8 == 0, 'damaged GDS coordinates')
            element['xy'] = struct.unpack(f'>{len(body) // 4}i', body)
        elif kind == 25:
            element['text'] = body.rstrip(b'\0').decode('ascii')
        elif kind == 17:
            if element['kind'] == 12:
                x, y = (round(v * unit, 7) for v in element['xy'])
                cell['labels'].setdefault(element['text'], set()).add((element[13], x, y, element[22]))
            else:
                xy = element['xy']
                points = list(zip(xy[::2], xy[1::2]))
                _require(unit and len(points) == 5 and points[0] == points[4] and all((a[0] == b[0]) != (a[1] == b[1])
                    for a, b in zip(points, points[1:])), f'{name}: only rectangles are supported')
                box = tuple(round(f(xy[axis::2]) * unit, 7) for f in (min, max) for axis in (0, 1))
                cell['boxes'].setdefault((element[13], element[14]), []).append(box)
            element = None
        elif kind == 7:
            _add(cells, name, cell, 'GDS structure')
            cell = None
        elif kind == 4:
            _require(cell is None and cells, 'incomplete GDS library')
            return cells
        else:
            _require(kind in (0, 1, 2, 23, 26, 27, 28, 43, 44), f'unsupported GDS record {kind}')
    raise ValueError('GDS stream has no end of library')

def _spice_number(token):
    match = re.fullmatch(rf'({DECIMAL})([fpnum]?)', token.lower())  # the whole token, or no number
    return float(match[1]) * SPICE_SCALE[match[2]] if match else math.nan
def parse_cdl_subckts(text, dialect=None):
    """Ports and MOSFETs (M and guarded X cards) per subcircuit; W is the total of NF fingers, M parallel instances."""
    dialect = _resolve(dialect)
    suffix, cells, name, cell = dialect.subckt_suffix, {}, None, None
    for line in re.sub(r'\n[ \t]*\+', ' ', re.sub(r'(?m)^\s*\*.*\n?|\s\$.*$', '', text)).splitlines():
        words = line.split()
        if not words: continue
        key = words[0].lower()
        if key == '.subckt':
            _require(cell is None, 'nested .subckt')
            name, cell, instances = words[1], dict(ports=[w for w in words[2:] if '=' not in w], devices=[]), set()
        elif key == '.ends':
            _require(cell is not None, '.ends without .subckt')
            _add(cells, name, cell, 'subcircuit')
            cell = None
        elif key[0] == '.':  # `.option scale` changes every W and L; `.global` joins a private net of all instances
            _require(key == '.end', f'unsupported CDL card: {line}')
        else:
            plain, params = [w for w in words if '=' not in w], dict(w.upper().split('=', 1) for w in words if '=' in w)
            _require(cell is not None and key[0] in 'mx' and len(plain) == 6, f'unsupported CDL element: {line}')
            _require(key not in instances, f'repeated CDL instance name: {line}')
            instances.add(key)
            width, length = (_spice_number(params.get(k, 'nan')) for k in 'WL')
            _require(all(0 < v < math.inf for v in (width, length)), f'W and L must be finite and positive: {line}')
            nf, m = (params.get(k, '1') for k in ('NF', 'M'))
            _require(all(re.fullmatch(r'[1-9][0-9]{0,5}', v) for v in (nf, m))
                     and len(params) == len(words) - len(plain), f'NF, M: positive integers, given once: {line}')
            _require(params.keys() <= CDL_PARAMS and all(0 <= _spice_number(v) < math.inf for v in params.values()),
                     f'unsupported CDL instance parameter or value: {line}')
            # `0` and an undeclared `gnd` are the SPICE global reference, whose level against the rails no view states.
            _require(not any(n == '0' or n.lower() == 'gnd' and n not in cell['ports'] for n in plain[1:5]),
                     f'SPICE reference node 0 or gnd inside a subcircuit is not supported: {line}')
            prefix, model = key[0], plain[5]  # a guarded `_x` model is a subcircuit, the others are .model cards
            _require(suffix is None or not dialect.known(model) or prefix == ('x' if model.endswith(suffix) else 'm'),
                     f'a `{suffix}` model needs an X instance, a primitive model an M instance: {line}')
            cell['devices'].append(
                dict(prefix=prefix, nodes=plain[1:5], model=model, w=width, l=length, nf=int(nf), m=int(m)))
    _require(cell is None, 'unterminated .subckt')
    return cells

def _branches(body):
    """(condition or None, target, value) of an always if chain; none without `<=`, any other form is refused."""
    if '<=' not in body: return []
    text = re.sub(r'\bspecify\b.*?\bendspecify\b|\b(begin|end)\b', ' ', body, flags=re.DOTALL)
    head = re.search(r'\balways\s*@\s*(\*|\([^)]*\))', text)
    step = re.compile(r'\s*(?:if\s*\(((?:[^()]|\([^()]*\))*)\)\s*)?(\w+)\s*<=\s*([^;]+);\s*')
    found, at = [], head.end() if head else len(text)
    while match := step.match(text, at):
        found.append(match.groups())
        at = match.end()
        if not match[1] or not text.startswith('else', at): break
        at += 4
    _require(found and re.fullmatch(r'(?:\s*assign\s[^;]*;)*\s*', text[at:]), 'unsupported Verilog always block')
    return found

def parse_verilog_modules(text, dialect=None):
    """Ports, storage style, event terms, latch gate, branches and assigned expressions; nothing is simulated."""
    def lex(match):
        string, comment, other = match.groups()
        _require(not other and not re.search(r'(?i)translate_o(?:ff|n)', comment or ''),
                 'unsupported Verilog: backslash, unclosed string or comment, or translate_off / translate_on')
        return '""' if string else ' '
    _require(not re.search(r'\0|\r(?!\n)', text), 'unsupported Verilog character: NUL or lone carriage return')
    text = LEXEME.sub(lex, text)
    text = _resolve(dialect).power_ports_re.sub(r'\1', text)
    _require(not re.search(r'`(?:ifn?def|elsif|else|endif)\b', text), 'unsupported conditional Verilog')
    text = LINE_DIRECTIVE.sub(' ', text)
    _require('`' not in text, 'unsupported Verilog directive or macro use')
    modules = {}
    for name, header, body in re.findall(r'\bmodule\s+(\w+)\s*(?:\((.*?)\))?\s*;(.*?)\bendmodule\b', text, re.DOTALL):
        ansi = re.search(r'\b(input|output|inout)\b', header)
        _require(not ansi or not re.search(r'\b(?:input|output|inout)\b', body),
                 f'{name}: unsupported port declaration in the body of a module with an ANSI header')
        ports, direction = {}, None
        for part in (header.split(',') if ansi else re.findall(r'\b(?:input|output|inout)\b[^;]*;', body)):
            for item in part.rstrip(';').split(','):
                if not item.strip(): continue
                port = re.fullmatch(rf'\s*(?:({KIND})\s+)?({NAME})\s*', item)
                direction = port[1].split()[0] if port and port[1] else direction
                _require(port and direction and port[2] not in ports, f'{name}: unsupported port declaration: {item}')
                ports[port[2]] = direction
        listed = [item.strip() for item in header.split(',')] if header.strip() else []
        _require(ansi or sorted(listed) == sorted(ports), f'{name}: port list differs from the port declarations')
        events = [m.group() for m in CONTROL.finditer(body)]
        _require(len(events) == len(re.findall(r'\balways\b', body)) == body.count('@'),
                 f'{name}: unsupported Verilog event control')
        events, branches = ' '.join(events), _branches(body)
        _require(BODY.fullmatch(re.sub(r'\bspecify\b.*?\bendspecify\b', ' ', body, flags=re.DOTALL)),
                 f'{name}: unsupported Verilog module item')
        assigns = re.findall(r'\bassign\s+(\w+)\s*=\s*([^;]+);', body)
        driven = [target for target, _ in assigns] + list({target for _, target, _ in branches})
        _require(len(driven) == len(set(driven)), f'{name}: a net with two drivers is not supported')
        style = ('posedge' if 'posedge' in events else 'level') if events else None
        gate = re.findall(r'@\s*(?:\*|\(\s*\*\s*\))\s*(?:begin\s*)?if\s*\(([^)]*)\)', body)
        if gate and branches:  # the last branch is the gated one; earlier ones are asynchronous controls
            gate = [branches[-1][0] or '']
        _add(modules, name, dict(ports=ports, style=style, edges=sorted(set(TERM.findall(events))), branches=branches,
            gate=[re.sub(r'\s', '', g).replace('~', '!') for g in gate], assigns=dict(assigns)), 'module')
    _require(len(modules) == len(re.findall(r'\bmodule\b', text)), 'unterminated or unsupported Verilog module')
    return modules

# Rule helpers. c is one cell: its five views, the LEF c['sites'], shipped cell c['ref'] or None, view set c['views'].
@lru_cache(maxsize=None)
def _project_tech():
    tech = Inputs(ROOT)
    layers = {n if role == 'drawing' else f'marker_{n}_pin': (v['gds_layer'], datatype)
              for n, v in tech.layers.items() for role, datatype in v['purposes'].items() if role in ('drawing', 'pin')}
    return layers, float(tech.grid * tech.dbu_nm) / 1000

# GDS (layer, datatype) pairs and the manufacturing grid in micrometres: the dialect's, else from tech/.
_tech = lambda dialect: _project_tech() if dialect.layers is None else (dialect.layers, dialect.grid_um)
_ids = lambda expression: set(re.findall(r'[A-Za-z_]\w*', re.sub(r"1'b[01]", ' ', expression or '')))
_signals = lambda c, pins: [p for p in pins if p not in _dialect(c).supplies]
# A CDL gate finger as (polarity, length, finger width), the form in which a layout draws it.
_finger = lambda polarity, d: (polarity(d['model']) or '?', round(d['l'] * 1e6, 5), round(d['w'] * 1e6 / d['nf'], 5))

def _boolean(text, liberty_syntax):
    """A Liberty or Verilog boolean expression as a function of {name: 0 or 1}; anything else is refused."""
    tokens = re.findall(r"1'b[01]|[A-Za-z_]\w*|\S", text) + ['']
    levels = ('|+', '&*', '^') if liberty_syntax else ('|', '^', '&')
    def take(expected):
        _require(tokens.pop(0) == expected, f'unsupported expression: {text}')
    def binary(level):
        if level == len(levels): return unary()
        node = binary(level + 1)
        while tokens[0] and tokens[0] in levels[level]:
            op, right = tokens.pop(0), binary(level + 1)
            join = int.__or__ if op in '|+' else int.__and__ if op in '&*' else int.__xor__
            node = lambda v, a=node, b=right, f=join: f(a(v), b(v))
        return node
    def unary():
        token = tokens.pop(0)
        if token in ('!', '~'): return lambda v, a=unary(): 1 - a(v)
        if token == '(':
            node = choice()
            take(')')
        elif token in ("1'b0", "1'b1") or (liberty_syntax and token in ('0', '1')):  # Verilog `1` has 32 bits
            node = lambda v, bit=int(token[-1]): bit
        else:
            _require(re.fullmatch(r'[A-Za-z_]\w*', token), f'unsupported expression: {text}')
            node = lambda v, name=token: v[name]
        while liberty_syntax and tokens[0] == "'":
            tokens.pop(0)
            node = lambda v, a=node: 1 - a(v)
        return node
    def choice():
        node = binary(0)
        if tokens[0] != '?': return node
        take('?')
        yes = choice()
        take(':')
        no = choice()
        return lambda v: yes(v) if node(v) else no(v)
    result = choice()
    take('')
    return result

def _assignments(names):
    _require(len(names) <= 16, f'too many variables: {sorted(names)}')
    ordered = sorted(names)
    return [dict(zip(ordered, bits)) for bits in product((0, 1), repeat=len(ordered))]
def _channels(boxes, dialect):
    """(polarity, length, width) per gate drawn (merged active and poly overlaps, a rectangle or refused, running in y),
    then for _extract the diffusion per implant and (that triple, overlaps, strips beside) per gate. Implants give
    polarity, else nwell (inside: p); `-`: implant on a part, against nwell, n off a pwell; with implants a side not all
    under it, or on its island bare active or diffusion at no gate."""
    layers, groups = _tech(dialect)[0], []
    drawn = {name: boxes.get(layers[name], [])
             for name in ('active', 'poly', 'nimplant', 'pimplant', 'nwell', 'pwell') if name in layers}
    for piece in (i for a in drawn['active'] for p in drawn['poly'] if (i := intersection(a, p))):
        near = [g for g in groups if any(_meets(piece, q) for q in g)]
        groups = [g for g in groups if g not in near] + [sum(near, [piece])]
    found, sides = [], {k: difference([i for a in drawn['active'] for m in drawn[k + 'implant'] if (i := intersection(a,
        m))], drawn['poly'] + drawn[other + 'implant']) for k, other in ('np', 'pn') if 'nimplant' in drawn}
    diffusion = difference(drawn['active'], drawn['poly'])
    bare = difference(diffusion, drawn.get('nimplant', []) + drawn.get('pimplant', []))
    dead, gates, pairs = {}, [], [(a, b) for a in drawn['active'] for b in drawn['active'] if _meets(a, b)]
    for k, pieces in sides.items():
        ends = {r for r in pieces for group in groups for q in group if _abuts(r, q)}
        fed = _joined(None, [(None, r) for r in ends] + [(a, b) for a in pieces for b in pieces if _abuts(a, b)])
        dead[k] = bare + [r for r in pieces if r not in fed]
    for group in groups:
        channel = x1, y1, x2, y2 = tuple(f(q[i] for q in group) for i, f in enumerate((min, min, max, max)))
        _require(not difference([channel], group), 'a gate of active and poly that is no rectangle: not supported')
        polarity = well = 'nwell' in drawn and (  # across the well edge a channel is neither
            'n' if not any(intersection(channel, m) for m in drawn['nwell']) else
            'np' if difference([channel], drawn['nwell']) else 'p')
        beside = [(x1 - 1e-4, y1, x1, y2), (x2, y1, x2 + 1e-4, y2)]
        # A corner alone contributes no diffusion interface length.
        _require(not any((top == y1 or bottom == y2) and max(left, x1) < min(right, x2) for left, bottom, right,
                         top in diffusion), 'diffusion touches a channel-width edge of a gate: not supported')
        _require(not difference(beside, diffusion), 'diffusion does not cover both source/drain edges: not supported')
        if 'nimplant' in drawn:
            polarity = ''.join(k for k in 'np' if any(intersection(channel, m) for m in drawn[k + 'implant']))
        if ('nimplant' in drawn and (len(polarity) != 1 or difference(group, drawn[polarity + 'implant']) or well and
            polarity != well or difference(beside, sides[polarity]) or any(intersection(a, r) for r in dead[polarity]
            for a in _joined(next(a for a in drawn['active'] if _meets(a, channel)), pairs))) or polarity == 'n' and
            'pwell' in drawn and difference([channel], drawn['pwell'])):
            polarity = '-'  # still listed, so that _count_errors sees a gate that the CDL may not state
        found.append((polarity, round(x2 - x1, 5), round(y2 - y1, 5)))
        gates.append((found[-1], group, *beside))
    return found, sides, gates

def _declared_pairs(c, kind):
    layers = _tech(_dialect(c))[0]
    return {layers[name] for name, stated in c.get('views', {}).get('lef_layer_types', {}).items()
            if stated == kind and name in layers}
def _wires(c):
    if 'wire_pairs' not in c:
        c['wire_pairs'] = _declared_pairs(c, 'ROUTING') | {
            pair for name, pair in _tech(_dialect(c))[0].items() if re.fullmatch(WIRE, name)}
    return c['wire_pairs']
def _conductor(c, pair):
    """Resolve a LEF layer to its conductor, including dialect names for pin purposes."""
    if pair not in (known := c.setdefault('carried', {})):  # asked for every LEF shape and label
        layers, boxes = _tech(_dialect(c))[0], (c['gds'] or {}).get('boxes', {})
        physical = _wires(c) | _declared_pairs(c, 'CUT') | {
            v for k, v in layers.items() if re.fullmatch(r'active|[np]well|contact|(v|via)\d+', k)}
        same_number = {wire for wire in _wires(c) if wire[0] == pair[0]}
        conductor = pair
        if pair not in physical and same_number:
            # A named pin purpose can use a suffix such as m1a or upper_wire_pin.
            names = {name for name, own in layers.items() if own == pair}
            found = {wire for name, wire in layers.items() if wire in same_number and (f'{name}_pin' in names
                or re.fullmatch(WIRE, name) and any(re.fullmatch(rf'{name}[a-z]', marker) for marker in names))}
            if len(found) > 1:
                found = {w for w in found
                         if any(intersection(q, r) for q in boxes.get(pair, ()) for r in boxes.get(w, ()))}
            _require(len(found) == 1, f'pin-purpose GDS {pair}: conductor is not established')
            conductor = next(iter(found))
        known[pair] = conductor
    return known[pair]
_shapes = lambda c, pin: [(_conductor(c, _tech(_dialect(c))[0].get(n, (None, None))), r) for n, r in pin['shapes']]
def _label_pair(c, text, label):
    """The conductor a (layer, x, y[, texttype]) label names: the only one of its number, else its own, or refused."""
    layers, pins, own = _tech(_dialect(c))[0], c['lef']['pins'], (label[0], *label[3:])
    marks = {layers.get(n): _conductor(c, layers[n]) for p in pins.values() for n, _ in p['shapes'] if n in layers}
    own = marks.get(own, own)
    same = {v for v in _wires(c) | set(marks.values()) if v[0] == label[0]}
    stated = same & {pair for pair, _ in _shapes(c, pins.get(text, {'shapes': ()}))}
    _require(len(same) < 2 or own in (stated or same), f'label {text} on GDS {own}: ambiguous conductor: not supported')
    return own if len(same) > 1 else next(iter(same), None)

def _lef_cut_ends(pair, sources, types, layers):
    explicit, endpoints = sources
    _require(all(upper in layers and types.get(upper) == 'ROUTING' for _, upper in endpoints),
             f'LEF cut on GDS {pair}: unmapped routing layers')
    landings = {layers[upper] for _, upper in endpoints}
    _require(len(landings) == 1, f'LEF cut on GDS {pair}: ambiguous routing layers')
    lowers = {lower for lower, _ in endpoints}
    if all(types.get(lower) == 'ROUTING' for lower in lowers):
        _require(lowers <= layers.keys(), f'LEF cut on GDS {pair}: unmapped routing layers')
        ends = landings | {layers[lower] for lower in lowers}
        _require(len(ends) == 2, f'LEF cut on GDS {pair}: ambiguous routing layers')
    else:
        _require(all(types.get(lower) == 'MASTERSLICE' or lower is None and not explicit for lower in lowers),
                 f'LEF cut on GDS {pair}: ambiguous or unknown device layers')
        device = {'n', 'p', layers['poly']}
        if explicit:
            _require(lowers <= layers.keys(), f'LEF cut on GDS {pair}: unmapped device layers')
            bottom = {layers[lower] for lower in lowers}
            _require(bottom <= {layers['active'], layers['poly']}, f'LEF cut on GDS {pair}: unknown device layers')
            device = (bottom - {layers['active']}) | ({'n', 'p'} if layers['active'] in bottom else set())
        ends = landings | device
    return frozenset(ends)

def _cut_roles(c, layers, boxes):
    """Map each drawn cut layer to the conductors it can join."""
    views = c.get('views', {})
    neighbors, types = views.get('lef_cut_neighbors', {}), views.get('lef_layer_types', {})
    declared = _declared_pairs(c, 'CUT')
    levels, cuts = {}, {}
    for name, pair in layers.items():
        if match := re.fullmatch(r'(m|metal|v|via)([1-9][0-9]?)|contact', name):
            number = int(match[2] or 0)
            if match[1] in ('m', 'metal'): levels.setdefault(number, set()).add(pair)
            elif pair in boxes: cuts[pair] = number
    roles = {}
    for pair in (declared & boxes.keys()) | cuts.keys():
        if pair in neighbors:
            ends = _lef_cut_ends(pair, neighbors[pair], types, layers)
        else:
            _require(pair in cuts, f'LEF cut on GDS {pair}: routing layers are not established')
            number = cuts[pair]
            lower, upper = levels.get(number, set()), levels.get(number + 1, set())
            _require(len(lower) <= 1 and len(upper) <= 1, f'GDS cut {pair}: ambiguous routing layers')
            if number == 0:
                _require(pair not in declared and 'ROUTING' not in types.values() and upper,
                         f'LEF contact on GDS {pair}: landing conductor is not established')
            else:
                _require(pair not in declared or bool(lower and upper),
                         f'LEF cut on GDS {pair}: routing layers are not established')
            ends = frozenset(lower | upper) if number else frozenset({'n', 'p', layers['poly']} | upper)
        _require(pair not in _wires(c), f'GDS layer {pair} is both a cut and a routing conductor')
        roles[pair] = ends
    return roles

def _connectivity(c):
    """Conducting shapes and their components, with and without shapes of unstated use."""
    if 'connectivity' in c: return c['connectivity']
    layers, boxes, (sides, _) = _tech(_dialect(c))[0], c['gds']['boxes'], c['mos']
    wires = _wires(c)
    roles = {pair: pair for pair in wires} | _cut_roles(c, layers, boxes)
    nodes = [(k, r, None) for k, found in sides.items() for r in found] + [
        (roles[pair], r, pair) for pair, found in boxes.items() if pair in roles for r in found]
    quiet = set(layers.values()) - {pair for name, pair in layers.items() if not name.startswith(NO_CURRENT)}
    known = len(nodes)  # then the shapes of unstated use, but not a purpose shape on its own drawn conductor
    pin_layers = {layers[name] for pin in c['lef']['pins'].values() for name, _ in pin['shapes'] if name in layers}
    markers = {pair: conductor for pair in pin_layers if (conductor := _conductor(c, pair)) != pair}
    nodes += [(None, r, None) for pair, found in boxes.items() if pair not in quiet | roles.keys() | {layers['active']}
              for r in found if difference([r], boxes.get(markers.get(pair), ()))]
    edges = [(i, j) for j, (b, s, _) in enumerate(nodes) for i, (a, r, _) in enumerate(nodes[:j]) if _meets(r, s) and (
        a is None or b is None or (_abuts(r, s) if a == b else intersection(r, s) and (
            isinstance(a, frozenset) and b in a or isinstance(b, frozenset) and a in b)))]
    def parts(count):  # a number per connected part of the first nodes
        found = list(range(count))
        for i, j in edges:
            if j < count and found[i] != found[j]: found = [found[i] if v == found[j] else v for v in found]
        return found
    part = parts(known)
    whole = parts(len(nodes)) if known < len(nodes) else part
    c['connectivity'] = nodes[:known], part, whole
    return c['connectivity']

def _extract(c):
    """Drawn transistors as ((polarity, L, W), gate, end, end), with nets named by their CDL pin labels or a number."""
    poly = _tech(_dialect(c))[0]['poly']
    _, gates = c['mos']
    nodes, part, whole = _connectivity(c)
    ports, pins = {_node(p) for p in c['cdl']['ports']}, {}
    for text, a in [(t, a) for t, found in c['gds']['labels'].items() if _node(t) in ports for a in found]:
        pair = _label_pair(c, text, a)
        for i, (k, r, own) in enumerate(nodes):
            if pair and own == pair and not isinstance(k, frozenset) and _meets(a[1:3] * 2, r):
                pins.setdefault(part[i], set()).add(_node(text))
    nets = ['+'.join(sorted(pins[p])) if p in pins else p for p in part]
    at = lambda kind, rect: next(net for net, (k, r, _) in zip(nets, nodes) if k == kind and intersection(r, rect))
    drawn = [(size, at(poly, group[0]), at(size[0], left), at(size[0], right)) for size, group, left, right in gates]
    used = {n for device in drawn for n in device[1:]}
    for w in set(whole):
        found = {n for i, n in enumerate(nets) if whole[i] == w and (n in used or type(n) is str)}
        _require(len(found) < 2 or not found & used, 'transistor nets may join through other GDS layers: not supported')
    terminals = (poly, 'n', 'p')
    c['wired'] = {n for n, (k, r, _) in zip(nets, nodes) if n in used and k in terminals  # under cut or metal
                  and any(intersection(r, q) for kind, q, _ in nodes if kind not in terminals)}
    return drawn

def _same_circuit(circuits, colors):
    """Exactly whether a color-keeping renaming of nets maps one (polarity, gate, end, end) list to the other."""
    classes = 0
    while classes != (classes := len({v for c in colors for v in c.values()})):  # until no class splits
        keys = [[(k, c[g], *sorted((c[a], c[b]))) for k, g, a, b in devices] for devices, c in zip(circuits, colors)]
        marks = [{n: (v, sorted((i > 1, key) for d, key in zip(devices, found) for i in (1, 2, 3) if d[i] == n))
                  for n, v in c.items()} for devices, found, c in zip(circuits, keys, colors)]
        order = sorted(m for side in marks for m in side.values())
        colors = [{n: order.index(m) for n, m in side.items()} for side in marks]
    counts = Counter(colors[0].values())
    tie = next((n for n, v in colors[0].items() if counts[v] > 1), None)
    if counts != Counter(colors[1].values()) or tie is None:
        return counts == Counter(colors[1].values()) and Counter(keys[0]) == Counter(keys[1])
    return any(_same_circuit(circuits, [{**colors[0], tie: -1}, {**colors[1], other: -1}])
               for other, v in colors[1].items() if v == colors[0][tie])

def _net_errors(c):
    """With implant layers and equal transistor counts, whether drawn and CDL nets differ. With a terminal on a pin the
    two circuits must be one, pins by name; else each internal CDL net needs a drawn net with equal kinds of ends, and
    each net under a contact, via or metal an internal CDL net. Sizes count per device, unless a size rule reports."""
    polarity, kinds = _dialect(c).polarity, lambda f: f[0]
    if 'nimplant' not in _tech(_dialect(c))[0] or _tally(c['fets'], kinds) != _tally(c['channels'], kinds):
        return []
    keep = 1 if _geometry_error(c, 1) or _geometry_error(c, 2) else 3  # of (polarity, L, W)
    stated = [(_finger(polarity, d)[:keep], *(_node(d['nodes'][i]) for i in (1, 0, 2)))
              for d in c['cdl']['devices'] for _ in range(d['nf'] * d['m'])]
    drawn, ports = [(k[:keep], *nets) for k, *nets in _extract(c)], sorted(_node(p) for p in c['cdl']['ports'])
    def folded(devices):  # one net for internal nets without a gate that hang alike, as split fingers of a stack do
        inner = {n for d in devices for n in d[2:]} - set(ports) - {d[1] for d in devices}
        kind = dict.fromkeys(inner)
        for _ in inner:
            marks = {n: sorted(f'{k} {g} {kind.get(e, e)}' for k, g, *ends in devices if n in ends
                               for e in [ends[ends[0] == n]]) for n in inner}
            kind = {n: next(m for m in inner if marks[m] == marks[n]) for n in inner}
        return [(k, g, kind.get(a, a), kind.get(b, b)) for k, g, a, b in devices]
    if any(type(n) is str for device in drawn for n in device[1:]):
        circuits = folded(stated), folded(drawn)
        same = _same_circuit(circuits, [{n: ports.index(n) if n in ports else len(ports) + (side and type(n) is str)
            for device in circuit for n in device[1:]} for side, circuit in enumerate(circuits)])
    else:
        used = lambda circuit, nets=None: Counter(tuple(sorted((d[0], i > 1) for d in circuit for i in (1, 2, 3) if d[
            i] == n)) for n in ({n for d in circuit for n in d[1:]} - set(ports) if nets is None else nets))
        same = not (used(stated) - used(drawn) or used(drawn, c.get('wired', ())) - used(stated))
    return [] if same else ['the drawn nets differ from the CDL nets']

def _facts(c):
    """Add what several rules derive from the views of one cell."""
    pins, state, ports = c['lib']['signal_pins'], c['lib']['state'] or {}, _signals(c, c['cdl']['ports'])
    polarity, devices, drawn = _dialect(c).polarity, c['cdl']['devices'], c['gds']
    boxes = [b for found in drawn['boxes'].values() for b in found] if drawn else []
    found, *c['mos'] = _channels(drawn['boxes'], _dialect(c)) if drawn else ([], {}, [])
    c.update(inputs=[p for p, v in pins.items() if v['direction'] == 'input'],
        outputs=[p for p, v in pins.items() if v['direction'] == 'output'],
        gate=[p for p in ports if any(d['nodes'][1] == p for d in devices)],
        # An n-channel source or drain is the diffusion that an antenna diode area describes.
        diff=[p for p in ports if any(polarity(d['model']) == 'n' and p in d['nodes'][:3:2] for d in devices)],
        clocking=_ids(state.get('clocked_on', state.get('enable'))),
        data=_ids(state.get('next_state', state.get('data_in'))) & set(pins), site=c['sites'].get(c['lef']['site']),
        outline=tuple(max(b[i + 2] for b in boxes) - min(b[i] for b in boxes) for i in (0, 1)) if boxes else (0, 0),
        channels=Counter(found),
        fets=sum((Counter({_finger(polarity, d): d['nf'] * d['m']}) for d in devices), Counter()),
        delays=[t for t in c['lib']['tables'] if t['kind'] in TIMING[:4]])
    c['timed'] = next((t for t in c['delays'] if t['load']), None)
    return c

_size_error = lambda c, axis: [] if math.isclose(  # LEF SIZE against the drawn outline
    c['lef']['size'][axis], c['outline'][axis], abs_tol=1e-6) else [c['outline'][axis]]
# Whether two closed rectangles share a point.
_meets = lambda a, b: max(a[0], b[0]) <= min(a[2], b[2]) and max(a[1], b[1]) <= min(a[3], b[3])
# Layers whose shapes join nothing, by the start of their name in the dialect.
NO_CURRENT = ('nimplant', 'pimplant', 'nwell', 'pwell', 'vtg', 'vth', 'thkox', 'marker')
# Whether two rectangles overlap or share a length of edge, not only a corner.
_abuts = lambda a, b: min(d := (min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1]))) >= 0 < max(d)

def _wells(dialect, boxes, drawn, cell):
    """(taps, bodies) of the substrate, each n-well and each stated pwell inside the cell box: the drawn active it ties,
    then (CDL body rail, gated, active that may bias it, for a well inside the cell the areas where a contact taps it,
    else None). A tap is active under its implant, else a gateless island; without implants any may bias, without nwell
    only a gateless. In a well inside the cell only implants tell a tap from a diode: without them there is no area."""
    layers = _tech(dialect)[0]
    active, poly, nwell, pwell, *plus = (
        boxes.get(layers.get(n), []) for n in 'active poly nwell pwell nimplant pimplant'.split())
    island = lambda box, among: _joined(box, [(a, b) for a in among for b in among if _meets(a, b)])
    bare = lambda found: [a for a in found if not any(intersection(b, p) for b in island(a, found) for p in poly)]
    cut = lambda masks: [i for a in active for m in masks if (i := intersection(a, m))]
    n_may, p_may = map(cut, plus) if 'nimplant' in layers else (active, active)
    ntaps, ptaps = (n_may, p_may) if {'nwell', 'nimplant'} <= layers.keys() else [bare(active)] * 2
    wells = [island(box, nwell) for box in nwell]
    if 'nwell' not in layers:
        n_may, p_may, wells = bare(n_may), bare(p_may), [[(-math.inf, -math.inf, math.inf, math.inf)]]
    within = lambda found, well: [a for a in found if any(intersection(a, w) for w in well)]
    on = lambda found: {s for s in drawn if s[0] == layers['active'] and within([s[1]], found)}
    inner = lambda well: all(  # no abutting neighbour can bias it, so its rail must reach a tap of its own
        min(w[i] for w in well) > cell[i] + 1e-6 and max(w[i + 2] for w in well) < cell[i + 2] - 1e-6 for i in (0, 1))
    spots = lambda own, other, well: difference(  # in the well, under its own implant, not the other and not poly
        [i for a in own for w in well if (i := intersection(a, w))], other + poly) if 'nimplant' in layers else []
    regions = [(dialect.nmos_bulk, *(below := [difference(v, nwell) for v in (cut(poly), ptaps, p_may)]),
        None)] + [(dialect.pmos_bulk, *(within(v, well) for v in (cut(poly), ntaps, n_may)), spots(n_may, plus[1], well)
        if inner(well) else None) for well in wells] + [(dialect.nmos_bulk, *(within(v, well) for v in below),
        spots(p_may, plus[0] + nwell, well)) for well in (island(box, pwell) for box in pwell) if inner(well)]
    return [on(r[2]) for r in regions], [(rail, bool(gates), on(may), tips) for rail, gates, _, may, tips in regions]

def _tap_contacts(c, pin_shapes):
    """Areas where a device contact lands on a conductor connected to the pin."""
    nodes, parts, _ = _connectivity(c)
    wires = _wires(c)
    routing = wires - {_tech(_dialect(c))[0]['poly']}
    rail = {part for (kind, rect, _), part in zip(nodes, parts)
            if kind in wires and any(pair == kind and intersection(rect, pin) for pair, pin in pin_shapes)}
    if len(rail) != 1: return []
    metals = [(kind, rect) for (kind, rect, _), part in zip(nodes, parts) if part in rail and kind in routing]
    return [overlap for (ends, cut, _), part in zip(nodes, parts) if part in rail and isinstance(ends, frozenset)
            and ends & {'n', 'p'} for kind, rect in metals if kind in ends and (overlap := intersection(cut, rect))]

def _routed(c, name):
    """Follow routing, possible bridges and well taps. A pin that may bias a transistor body must be its CDL rail."""
    pins, layers, boxes = c['lef']['pins'], _tech(_dialect(c))[0], c['gds']['boxes']
    cuts = _cut_roles(c, layers, boxes) if _dialect(c) is ZPDK45_DIALECT else {}
    own = {layers.get(n) for p in pins.values() for n, _ in p['shapes']} | {layers['active'], layers['poly']}
    own |= _declared_pairs(c, 'ROUTING') | {pair for p in pins.values() for pair, _ in _shapes(c, p)}
    if 'drawn' not in c:  # (GDS pair, rectangle) of every shape that may carry current, listed once for the cell
        silent = set(layers.values()) - own - {pair for name, pair in layers.items() if not name.startswith(NO_CURRENT)}
        plus = boxes.get(layers.get('nimplant'), []) + boxes.get(layers.get('pimplant'), [])
        bare = difference(boxes.get(layers['active'], []) * ('nimplant' in layers), plus)  # it joins nothing
        c['drawn'] = [(pair, box) for pair, found in boxes.items() if pair not in silent for box in (
            difference(found, boxes.get(layers['poly'], []) + bare) if pair == layers['active'] else found)]
        (width, height), (x, y) = c['lef']['size'], c['lef'].get('origin', (0, 0))
        _require(_size_error(c, 0) or _size_error(c, 1) or all(  # a size error is a finding of its own
            abs(min(b[i] for found in boxes.values() for b in found) + (x, y)[i]) < 1e-6 for i in (0, 1)),
            'the GDS shapes are not where LEF ORIGIN and SIZE put the cell: not supported')
        c['wells'], c['bodies'] = _wells(_dialect(c), boxes, c['drawn'], (-x, -y, width - x, height - y))
    pin_shapes = _shapes(c, pins[name])
    pending, metal = c['drawn'], pin_shapes.copy()
    for pair, rect in metal:  # the list grows while it is read
        rest, tied = [], set().union(*(well for well in c['wells'] if (pair, rect) in well))
        for shape in pending:
            other, bounds = shape
            cut, wire = (cuts[pair], other) if pair in cuts else (cuts.get(other), pair)
            meet = _meets(rect, bounds) and (other == pair or pair not in own or other not in own)
            if cut and wire in own:
                meet = intersection(rect, bounds) and (wire in cut or wire == layers['active'] and cut & {'n', 'p'})
            (metal if meet or shape in tied else rest).append(shape)
        pending = rest
    joined = sorted(other for other, pin in pins.items() if other != name and any(
        pair == its and _meets(rect, q) for its, rect in _shapes(c, pin) for pair, q in metal))
    needs_tap = any(rail == name and gated and tips for rail, gated, _, tips in c['bodies'])
    taps = _tap_contacts(c, pin_shapes) if needs_tap else ()
    bias = [(rail, gated, not may.isdisjoint(metal), tips is not None and not any(
        intersection(k, t) for k in taps for t in tips)) for rail, gated, may, tips in c['bodies']]
    own = any(hit for rail, _, hit, _ in bias if rail == name)  # then the pin must bias each well of its transistors
    wrong = any(gated and (rail != name and hit or rail == name and (lone or own and not hit))
                for rail, gated, hit, lone in bias)
    dialect, blind = _dialect(c), 'nimplant' not in layers
    let = blind and name not in dialect.supplies and not any(  # a source looks like a tap: no separate body is let by
        hit and gated and rail not in (dialect.power_rail, dialect.ground_rail) for rail, gated, hit, _ in bias)
    _require(joined or let or not wrong, f'pin {name}: ' + (
        'verifying contacted wells and taps of separate body rails needs implant masks (nimplant and pimplant)' if blind
        else 'a transistor body may float or be on another rail than the CDL states') + ': not supported')
    return joined

def _mislabelled(c, name):
    """Whether, on a GDS layer of the pin, no GDS label of its name is on the metal joined to the pin's rectangles, that
    metal meets a LEF rectangle of another pin, or such a label is elsewhere on a GDS layer of the cell's LEF shapes.
    LEF layer names of one GDS pair are one layer. A join that only other layers could make (_routed) is refused."""
    pins, layers, labels = c['lef']['pins'], _tech(_dialect(c))[0], c['gds']['labels'].get(name, ())
    used = {layers.get(layer, (None,))[0] for pin in pins.values() for layer, _ in pin['shapes']}
    named, silent, shapes = set(), False, _shapes(c, pins[name])
    for pair in {own for own, _ in shapes}:
        metal = [rect for own, rect in shapes if own == pair]
        while grown := [b for b in c['gds']['boxes'].get(pair, []) if b not in metal
                        and any(_meets(b, q) for q in metal)]: metal += grown
        if any(other != name and any(own == pair and _meets(rect, q) for own, rect in _shapes(c, pin) for q in metal)
               for other, pin in pins.items()): return True
        here = {a for a in labels if _label_pair(c, name, a) == pair and any(_meets(a[1:3] * 2, q) for q in metal)}
        named, silent = named | here, silent or not here
    if silent or any(a[0] in used and a not in named for a in labels): return True
    joined = [] if _count_errors(c) else _routed(c, name)  # a wrong gate count fails the cell: no refusal hides it
    _require(not joined, f'pins {name} and {", ".join(joined)} may be joined through other GDS layers: not supported')
    return False

def _unbacked(c, pins):
    """LEF pins with no shape, no label on their metal (_mislabelled), or a rectangle their layer does not cover."""
    found, layers = [], _tech(_dialect(c))[0]
    for name in pins:
        pin = c['lef']['pins'].get(name)
        if not pin or not pin['shapes'] or _mislabelled(c, name) or any((x2 - x1) * (y2 - y1) > 1e-9 for layer, rect in
            pin['shapes'] for pair in [layers.get(layer, (None, None))] for q in {pair, _conductor(c, pair)}
            for x1, y1, x2, y2 in difference([rect], c['gds']['boxes'].get(q, []))): found.append(name)
    return found
_wrong_layers = lambda c: [
    (p, layer) for layers in [_tech(_dialect(c))[0]] for p, v in c['lef']['pins'].items() if p in c['gds']['labels']
    for layer, _ in v['shapes'] if layers.get(layer, (None,))[0] not in {a[0] for a in c['gds']['labels'][p]}]
_blocked = lambda c: [(p, rect) for layers in [_tech(_dialect(c))[0]] for p in _signals(c, c['lef']['pins'])
    for layer, rect in c['lef']['pins'][p]['shapes'] for other, obstruction in c['lef']['obs']
    if len({_conductor(c, layers.get(n, n)) for n in (layer, other)}) == 1 and intersection(rect, obstruction)]
_off_grid = lambda c: [(p, value) for grid in [_tech(_dialect(c))[1]] for p, v in c['lef']['pins'].items()
    for _, rect in v['shapes'] for value in rect if abs(value / grid - round(value / grid)) > 1e-4]
_tally = lambda fingers, key: sum((Counter({key(finger): count}) for finger, count in fingers.items()), Counter())

def _joined(net, switches):
    """Nets that conducting switches join to this one, itself included."""
    found = {net}
    while grown := {n for pair in switches if found & set(pair) for n in pair} - found: found |= grown
    return found

# SPICE names of the supplies of one kind, the current-carrying rail first.
_rails = lambda dialect, use: [_node(n) for n in sorted(dialect.supplies, key=lambda n: n != (
    dialect.power_rail if use == 'POWER' else dialect.ground_rail)) if dialect.supplies[n] == use]
def _supply_errors(c):
    """Transistors that bridge the supplies or have a wrong body rail, then the static short."""
    dialect = _dialect(c)
    power, ground = set(_rails(dialect, 'POWER')), set(_rails(dialect, 'GROUND'))
    n_body, p_body = _node(dialect.nmos_bulk), _node(dialect.pmos_bulk)
    return [d['nodes'] for d in c['cdl']['devices']
            if (ends := {_node(d['nodes'][0]), _node(d['nodes'][2])}) & power and ends & ground
            or _node(d['nodes'][3]) != (n_body if dialect.polarity(d['model']) == 'n' else p_body)] + _static_short(c)
def _reached(net, arcs):
    """Nets that current from this one can reach along (from, to, ...) arcs, itself included."""
    found = {net}
    while grown := {b for a, b, *_ in arcs if a in found} - found: found |= grown
    return found
def _conducts(arcs, source, target):
    """Whether (from, to, gate, on level) arcs lead from source to target, no unknown gate contradicted: potential falls
    along them (a path-net n gate lies above the net it feeds, a p gate below its feeder), or after 10000 steps."""
    stack = [(source, {source}, set())]
    for _ in range(10000):
        if not stack: return False
        net, path, barred = stack.pop()
        for x, y, gate, level in arcs:
            if x != net or y in path or y in barred or level == 1 and gate == y or level == 0 and gate in path:
                continue
            if y == target: return True
            stack.append((y, path | {y}, barred | {gate} if level == 1 and gate not in path else barred))
    return True
def _possible(unknown, on, sources, full):
    """(from, to, gate, on level) arcs for current: both ways through a conducting switch (gate, level None) and through
    a (gate, on level, channel) of unknown level while these arcs can pull its gate on. A gate on an end of its channel
    makes a diode: n conducts from it only, p towards it. A gate that on switches lead to one channel end only, by n and
    by p switches alone (full: the nets so reached), has the same potential and is named as that end."""
    both = [arc for a, b in on for arc in ((a, b, None, None), (b, a, None, None))]
    tied = lambda fet: _joined(fet[0], on) & set(fet[2])
    while True:
        arcs = both + [(x, y, fet[0], fet[1]) for fet in unknown for x, y in (fet[2], fet[2][::-1])
                       if len(tied(fet)) != 1 or (x if fet[1] else y) in tied(fet)]
        fed = [fet for fet in unknown if tied(fet) or any(value == fet[1] and (fet[0] in _reached(net, arcs) if value
            else net in _reached(fet[0], arcs)) for net, value in sources.items())]
        if fed == unknown:
            ends = set(sources).union(*(fet[2] for fet in fed))
            onward = [(a, b) for pair in on for a, b in (pair, pair[::-1]) if a not in ends]
            return [(x, y, min(end) if len(end := _reached(gate, onward) & ends) == 1 and end <= full(gate)
                     else gate, level) for x, y, gate, level in arcs]
        unknown = fed
def _switch_states(c, power, ground, held=()):
    """(inputs, sources, nets joined to each, possible arcs) as values spread per input state. The last is None while
    unsettled, then _possible arcs. Given rails and inputs are sources; other rails set gates. held always conducts."""
    dialect = _dialect(c)
    rails = {**dict.fromkeys(_rails(dialect, 'POWER'), 1), **dict.fromkeys(_rails(dialect, 'GROUND'), 0)}
    fets = [(_node(d['nodes'][1]), int(kind == 'n'), [_node(n) for n in d['nodes'][:3:2]])
            for d in c['cdl']['devices'] if (kind := dialect.polarity(d['model']))]
    for inputs in _assignments(set(map(_node, c['inputs'])) - rails.keys()):
        sources = {**dict.fromkeys(power, 1), **dict.fromkeys(ground, 0), **inputs}
        value, new = dict(rails), sources
        while new:
            value.update(new)
            on = [pair for gate, level, pair in fets if value.get(gate) == level] + list(held)
            reached, levels = {source: _joined(source, on) for source in sources}, {}
            for source, nets in reached.items():
                for net in nets: levels.setdefault(net, set()).add(sources[source])
            new = {net: min(found) for net, found in levels.items() if net not in value and len(found) == 1}
            n, p = ({frozenset(pair) for gate, level, pair in fets if value.get(gate) == level == k} for k in (1, 0))
            yield inputs, sources, reached, None if new else _possible(
                [fet for fet in fets if fet[0] not in value], on, sources, lambda g: _joined(g, n) & _joined(g, p))
def _static_short(c):
    """The first input state in which conducting transistors (n at 1, p at 0) tie a POWER to a GROUND supply (main rails
    first); values spread from supplies and inputs, a body rail at its kind's level. A gate of unknown value conducts
    only if self-biased (_possible), reported as possible. Names ignore case as SPICE does. Not judged: state cells and
    clock gates; refused: more than 16 inputs."""
    if c['lib']['state'] or c['lib']['icg']: return []
    power, ground = _rails(_dialect(c), 'POWER'), _rails(_dialect(c), 'GROUND')
    for inputs, _, reached, possible in _switch_states(c, power, ground):
        if short := next(((p, g) for p in power for g in ground if g in reached[p]), None):
            return [f'{short[0]} joined to {short[1]} at {inputs}']
        if possible and (short := next(((p, g) for p in power for g in ground
                                        if g in _reached(p, possible) and _conducts(possible, p, g)), None)):
            return [f'{short[0]} may reach {short[1]} through self-biased transistors at {inputs}']
    return []
def _misdriven(c):
    """Outputs that in some input state are not joined to the level of their Liberty function alone. Only power_rail,
    ground_rail and inputs drive. A diode-connected transistor from an internal net to its main rail conducts (tie
    cell). State cells and clock gates are not judged; an output without a function is left to the function rule."""
    if c['lib']['state'] or c['lib']['icg']: return []
    dialect = _dialect(c)
    power, ground = _rails(dialect, 'POWER')[:1], _rails(dialect, 'GROUND')[:1]
    main, ports = dict(n=ground[0], p=power[0]), set(map(_node, c['cdl']['ports']))
    held = [(gate, main[kind]) for d in c['cdl']['devices'] if (kind := dialect.polarity(d['model'])) and (gate :=
        _node(d['nodes'][1])) not in ports and {_node(n) for n in d['nodes'][:3:2]} == {gate, main[kind]}]
    functions = {p: f for p in c['outputs'] if (f := c['lib']['signal_pins'][p]['function']) is not None}
    logic, found = {p: _boolean(f, True) for p, f in functions.items()}, {}
    for inputs, sources, reached, possible in _switch_states(c, power, ground, held) if functions else ():
        if possible is None: continue
        values = {p: inputs[_node(p)] for p in c['inputs'] if _node(p) in inputs}
        for out, function in functions.items():
            driven = {sources[source] for source, nets in reached.items() if _node(out) in nets}
            if out not in found and (not _ids(function) <= values.keys() or driven != {logic[out](values)}):
                found[out] = f'{out} is not driven as {function} at {inputs}'
    return list(found.values())

def _count_errors(c):
    """(CDL, drawn) numbers of gate fingers, if they differ or a drawn one is no transistor."""
    counts = tuple(sum(c[k].values()) for k in ('fets', 'channels'))
    return [] if counts[0] == counts[1] and all(f[0] != '-' for f in c['channels']) else [counts]
def _geometry_error(c, index):
    """Length (1) or width (2) of the CDL gate fingers against the drawn ones, when the counts agree."""
    if _count_errors(c): return []
    paired = _tally(c['fets'], lambda f: f[0]) == _tally(c['channels'], lambda f: f[0])
    have, drawn = (_tally(c[k], lambda f: (f[0] if paired else '', f[index])) for k in ('fets', 'channels'))
    return [] if have == drawn else [sorted(have.items())]
def _model_swap(c):
    dialect, counts = _dialect(c), [_tally(c[k], lambda f: f[0]) for k in ('fets', 'channels')]
    unknown = [d['model'] for d in c['cdl']['devices'] if not dialect.known(d['model'])]
    # Names exchanged both ways keep the totals; the bodies then sit on each other's rails.
    bulk = {_node(dialect.nmos_bulk): 'n', _node(dialect.pmos_bulk): 'p'}
    crossed = {kind for d in c['cdl']['devices'] if (kind := dialect.polarity(d['model']))
               and bulk.get(_node(d['nodes'][3]), kind) != kind}
    return (unknown + (['polarity'] if not _count_errors(c) and counts[0] != counts[1] else [])
            + (['bodies exchanged'] if crossed == {'n', 'p'} else []))
def _port_errors(c):
    ports, expected = c['cdl']['ports'], [*c['lib']['signal_pins'], *_dialect(c).cdl_rail_order]
    wrong = sorted(ports) != sorted(expected) and (sorted(set(ports) ^ set(expected)) or ['repeated port'])
    return wrong or ([] if ports == expected else ['order'])
_wrong_directions = lambda c, other: [p for mine in [c['lib']['signal_pins']] for p in _signals(c, other)
                                      if p in mine and (other[p] or '').lower() != mine[p]['direction']]

def _state_differs(c, out):
    """Whether the Verilog branches give `out` another value than the Liberty state group (clear 0, preset 1, both as
    clear_preset_var1, or var2 for the complemented state, says; neither: the next state), for some inputs."""
    state, branches, source = c['lib']['state'], c['v']['branches'], c['lib']['signal_pins'][out]['function']
    data, targets = state.get('next_state', state.get('data_in')), {out, c['v']['assigns'].get(out, '').strip()}
    if source not in state['names'] or data is None or not branches or any(t not in targets for _, t, _ in branches):
        return True
    side = state['names'].index(source)
    chain = [(None if cond is None else _boolean(cond, False), _boolean(value, False)) for cond, _, value in branches]
    if state['kind'] == 'latch':
        chain[-1] = (None, chain[-1][1])  # that condition is the gate, which D28 judges
    clear, preset, after = (_boolean(t, True) for t in (state.get('clear', '0'), state.get('preset', '0'), data))
    names = set().union(*map(_ids, (data, state.get('clear'), state.get('preset'))),
                        *(_ids(text) for cond, _, value in branches for text in (cond, value)))
    for v in _assignments(names):
        if clear(v) and preset(v):
            both = state.get(f'clear_preset_var{side + 1}')
            if both == 'X': continue
            want = {'L': 0, 'H': 1}.get(both)
        elif clear(v) or preset(v):
            want = preset(v) ^ side
        else:
            want = after(v) ^ side
        if want != next((value(v) for cond, value in chain if cond is None or cond(v)), None): return True
    return False

def _function_errors(c):
    """Outputs whose Verilog logic (state and asynchronous controls, for a storage cell) differs from Liberty."""
    found = [pin for pin in c['inputs'] if pin in c['v']['assigns']]  # an input that the Verilog drives
    for out in c['outputs']:
        if c['lib']['state']:
            found += [out] if _state_differs(c, out) else []
            continue
        source, mine = c['lib']['signal_pins'][out]['function'], c['v']['assigns'].get(out)
        if source is None or mine is None:
            found.append(out)
            continue
        want, have = _boolean(source, True), _boolean(mine, False)
        if any(want(v) != have(v) for v in _assignments(_ids(source) | _ids(mine))): found.append(out)
    return found
def _sense_errors(c):
    """Combinational arcs (one-edge types too) whose timing_sense differs from the Verilog logic under their `when`."""
    found = []
    for related, out, sense, kind, when in c['lib']['timing_arcs']:
        expression = c['v']['assigns'].get(out)
        if kind in EDGES and expression is not None:
            logic, holds = _boolean(expression, False), _boolean(when or '1', True)
            others = _assignments((_ids(expression) | _ids(when)) - {related})
            moves = {logic({**v, related: 1}) - logic({**v, related: 0})
                     for v in others if holds({**v, related: 0})} - {0}
            if SENSES.get(sense) != moves: found.append((related, out, str(sense)))
    return found

def _sources(c, output):
    """Pins that must each drive a delay arc to the output; None when the library does not say."""
    state, pin = c['lib']['state'], c['lib']['signal_pins'][output]
    if c['lib']['icg']: return {p for p, v in c['lib']['signal_pins'].items() if v['clock']}
    if state:
        keys = ('clocked_on', 'clear', 'preset') + (('data_in', 'enable') if state['kind'] == 'latch' else ())
        return set().union(*(_ids(state.get(k)) for k in keys))
    return None if pin['function'] is None else _ids(pin['function']) & set(c['lib']['signal_pins'])
def _arc_errors(c, extra):
    found = []
    for out in c['outputs']:
        want = _sources(c, out)
        have = {a[0] for a in c['lib']['timing_arcs'] if a[1] == out and not a[3].startswith(CONSTRAINT)}
        if want is None: found += [] if extra else [f'{out} has no function']
        else: found += [f'{source}->{out}' for source in sorted(have - want if extra else want - have)]
    return found
def _lost_edges(c):
    """Combinational output edges that no timing group gives, in any state of the side inputs where the input moves the
    output (groups whose `when` holds). Latches and clock gates: only group types; an edge type serves latch enables."""
    state, found = c['lib']['state'], set()
    if state and state['kind'] != 'latch': return []
    for out in c['outputs']:
        function = c['lib']['signal_pins'][out]['function']
        for source in (_sources(c, out) or set()) - _controls(c):
            arcs = [(kind, when) for related, pin, _, kind, when in c['lib']['timing_arcs']
                    if (related, pin) == (source, out)]
            if state or c['lib']['icg']:
                edge = ('rising_edge', 'falling_edge') if source in _ids((state or {}).get('enable')) else ()
                have = set().union(*({'rise', 'fall'} if k in edge else EDGES.get(k, set()) for k, _ in arcs))
                found |= {(source, out, f'no {lost} arc') for lost in {'rise', 'fall'} - have}
                continue
            logic = _boolean(function, True)
            groups = [(EDGES.get(kind, set()), _boolean(when or '1', True)) for kind, when in arcs]
            names = _ids(function).union(*(_ids(when) for _, when in arcs))
            for v in _assignments(names - {source}):
                low = {**v, source: 0}
                if logic(low) != logic({**v, source: 1}):
                    have = set().union(*(edges for edges, holds in groups if holds(low)))
                    found |= {(source, out, f'no {lost} arc') for lost in {'rise', 'fall'} - have}
    return sorted(found)

# Pins of the asynchronous clear and preset of the state group.
_controls = lambda c: set().union(*(_ids((c['lib']['state'] or {}).get(k)) for k in ('clear', 'preset')))
def _constraint_errors(c):
    have = {(a[1], a[3].split('_')[0]) for a in c['lib']['timing_arcs'] if a[0] in c['clocking']}
    wanted = ((c['data'], ('setup', 'hold')), (_controls(c), ('recovery', 'removal')))
    return [(p, k) for pins, kinds in wanted for p in sorted(pins) for k in kinds if (p, k) not in have]
def _edge_errors(c):
    """Constraints off the capture edge of their clock (of a latch or clock gate: its closing edge; checks between two
    asynchronous controls are not judged), delay arcs from a flip-flop or latch clock that start at another edge than
    the updating one, and any timing_type but that edge on a stated arc from a flip-flop clock to its output."""
    state, icg, launch, flop = c['lib']['state'], str(c['lib']['icg']), {}, {}
    if state:
        latch = state['kind'] == 'latch'
        clock = re.sub(r'\s', '', state.get('enable' if latch else 'clocked_on', ''))
        capture = {clock.lstrip('!'): 'falling' if latch != clock.startswith('!') else 'rising'}
        launch = {clock.lstrip('!'): 'falling_edge' if clock.startswith('!') else 'rising_edge'}
        flop = {} if latch else launch
    elif icg.startswith('latch_'):
        edge = 'rising' if 'posedge' in icg else 'falling'
        capture = {p: edge for p, v in c['lib']['signal_pins'].items() if v['clock']}
    else:
        return []
    controls = _controls(c)
    found = {(pin, related, kind) for related, pin, _, kind, _ in c['lib']['timing_arcs']
             if kind.startswith(CHECKS) and related not in controls and kind.rsplit('_', 1)[1] != capture.get(related)
             or kind in ('rising_edge', 'falling_edge') and kind != launch.get(related, kind)}
    return list(found | {(pin, related, kind) for related, pin, kind in c['lib']['typed_arcs']
                         if pin in c['outputs'] and kind != flop.get(related, kind)})
def _clock_errors(c):
    """The Verilog clock edges, latch gate and storage style against the Liberty state or clock-gate group."""
    state, icg, edges, gate = c['lib']['state'], c['lib']['icg'], [], []
    if icg:
        gate = [('!' if 'posedge' in icg else '') + p for p, v in c['lib']['signal_pins'].items() if v['clock']]
    elif state and state['kind'] == 'latch':
        gate = [re.sub(r'\s', '', state.get('enable', ''))]
    elif state:
        edges = sorted(('negedge' if state[k].startswith('!') else 'posedge', state[k].lstrip('!'))
                       for k in ('clocked_on', 'clear', 'preset') if k in state)
    want, have = (edges, gate, bool(state or icg)), (c['v']['edges'], c['v']['gate'], c['v']['style'] is not None)
    return [] if want == have else [str(have)]

def _same_axis(a, b):
    """Equal axes up to the rounding of a unit conversion."""
    if a is None or b is None: return a is b
    return len(a) == len(b) and all(math.isclose(x, y, rel_tol=1e-9) for x, y in zip(a, b))
def _arc_key(key):
    """The key to the shipped table: a one-edge combinational group is combinational, its other edge no table (None)."""
    pin, source, kind, when, name = key
    if kind not in EDGES: return key
    edge = 'rise' if 'rise' in name else 'fall'
    return (pin, source, 'combinational', when, name) if edge in EDGES[kind] else None

# Rows by slew and columns by load, whichever of the two the template names first.
_by_slew = lambda t: [list(row) for row in zip(*t['rows'])] if t['load'] == 1 and t['slew'] else t['rows']
# Tables by arc key, without those that a timer ignores.
_keyed = lambda tables: {key: t for t in tables if (key := _arc_key(t['key']))}
def _absent_tables(c, kinds):
    """Shipped tables of these kinds, `when` groups included, that the candidate cell does not have."""
    have = _keyed(c['lib']['tables'])
    return [(*t['key'], 'shipped table missing') for key, t in _keyed(c['ref']['tables']).items()
            if t['kind'] in kinds and key not in have] if c['ref'] else []
def _off_reference(v, b, low, high):
    """Whether v leaves [low, high] x shipped b; for b <= 0, whether it moves by that part of |b| or NEAR_ZERO_NS."""
    if b > 0: return not low <= v / b <= high
    return (math.isfinite(low) and not v >= b - max(NEAR_ZERO_NS, (1 - low) * -b)
            or math.isfinite(high) and not v <= b + max(NEAR_ZERO_NS, (high - 1) * -b))
def _reference_errors(c, kinds, low, high):
    """Entries too far from the shipped value (see _off_reference); a table that only one of the two has is listed."""
    shipped, found = _keyed(c['ref']['tables']), _absent_tables(c, kinds)
    for t in (t for t in c['lib']['tables'] if t['kind'] in kinds and _arc_key(t['key'])):
        base = shipped.get(_arc_key(t['key']))
        mine, theirs = _by_slew(t), _by_slew(base) if base else []
        if not base or [len(r) for r in theirs] != [len(r) for r in mine] or not all(
                _same_axis(base[k], t[k]) for k in ('index', 'slew')):
            found.append((t['pin'], t['kind'], 'no comparable shipped table'))
        elif any(_off_reference(v, b, low, high) for row, other in zip(mine, theirs) for v, b in zip(row, other)):
            found.append((t['pin'], t['kind'], 'differs from the shipped table'))
    return found

def _slew_errors(c):
    tables = [t for t in c['lib']['tables'] if t['kind'] in SLEWS]
    bad = [(t['pin'], t['kind'], 'not a positive time') for t in tables
           if not all(0 < v < math.inf for row in t['rows'] for v in row)]
    bad += [] if tables else ['no transition table']
    return bad + (_reference_errors(c, SLEWS, SLEW_LOW, TABLE_HIGH) if c['ref'] else [])
def _capacitance_errors(c):
    """Input loads (`capacitance`, its rise, fall and range forms) against transistor width and shipped value."""
    found = []
    for pin in c['inputs']:
        record = c['lib']['signal_pins'][pin]
        width = 1e6 * sum(d['w'] * d['m'] for d in c['cdl']['devices'] if pin in d['nodes'][:3])
        shipped = (c['ref'] or {}).get('signal_pins', {}).get(pin) or {}
        stated = dict(shipped.get('edge_caps', ()))
        for key, value in (('capacitance', record['capacitance']), *record['edge_caps']):
            base = stated.get(key, shipped.get('capacitance'))
            if (value is None or not 0 < value < math.inf or (width and not CAP_PER_UM[0] <= value / width <=
                CAP_PER_UM[1]) or (base and not base / CAP_FACTOR <= value <= base * CAP_FACTOR)):
                found.append((pin, key))
    return found
def _load_errors(c):
    bad = []
    for t in c['lib']['tables']:
        if t['load'] is not None and not t['kind'].endswith('constraint'):
            lines, index = t['rows'] if t['load'] == 2 else list(zip(*t['rows'])), t['index'] or []
            if (any(a >= b for a, b in zip(index, index[1:])) or any(len(v) != len(index) for v in lines) or t['slew']
                    and len(lines) != len(t['slew']) or any(a > b for row in lines for a, b in zip(row, row[1:]))):
                bad.append((t['pin'], t['kind']))
    return bad
def _voltage_errors(c):
    volts = c['lib']['volts']
    if not 0 < volts['nom'] < math.inf: return ['no nom_voltage']
    return [v for v in volts['stated'] if not math.isclose(v, volts['nom'], abs_tol=1e-3)]
def _scan_roles(c):
    """Roles that the next_state multiplexer (!SE & D) | (SE & SI) implies."""
    match = re.fullmatch(r'\(!(\w+)&(\w+)\)\|\(\1&(\w+)\)', re.sub(r'\s', '', c['lib']['state']['next_state']))
    if not match: return {}
    return {match[1]: 'test_scan_enable', match[3]: 'test_scan_in', **dict.fromkeys(c['outputs'], 'test_scan_out')}
def _icg_errors(c):
    pins = c['lib']['signal_pins']
    roles = {role: [p for p in pins if role in pins[p]['roles']] for role in ICG_ROLES}
    bad = [r for r, found in roles.items() if len(found) != 1 and r != 'clock_gate_test_pin']
    bad += [r for r in ICG_ROLES for p in roles[r]
            if pins[p]['direction'] != ('output' if r == 'clock_gate_out_pin' else 'input')]
    return bad + ([] if c['lib']['icg'] else ['clock_gating_integrated_cell'])

_outside = lambda c: [r for (w, h), (x, y) in [(c['lef']['size'], c['lef'].get('origin', (0, 0)))]
    for _, r in c['lef']['obs'] if min(r[0] + x, r[1] + y) < 0 or max(r[2] + x - w, r[3] + y - h) > 1e-9]
_multiple = lambda value, unit: unit > 0 and value > 0 and abs(value / unit - round(value / unit)) < 1e-6
_first = lambda c: c['lef']['pins'][_signals(c, c['lef']['pins'])[0]]

def _shift(c, pin):
    """Move a LEF pin one cell width to the right, off its drawn metal."""
    pin['shapes'] = [(n, (a + w, b, x + w, y)) for w in [c['lef']['size'][0]] for n, (a, b, x, y) in pin['shapes']]
def _swap_ports(c):
    ports, signals = c['cdl']['ports'], _signals(c, c['cdl']['ports'])
    if len(signals) < 2: return ports.append('EXTRA')
    a, b = (ports.index(p) for p in signals[:2])
    ports[a], ports[b] = ports[b], ports[a]
def _open_output(c):
    for device in c['cdl']['devices']:
        device['nodes'] = [n + '_float' if i != 1 and n == c['outputs'][0] else n
                           for i, n in enumerate(device['nodes'])]
def _rename_port(c):
    name = _signals(c, c['v']['ports'])[0]
    c['v']['ports'][name + '_BAD'] = c['v']['ports'].pop(name)
def _drop_arcs(c):
    if not any(_sources(c, p) for p in c['outputs']):
        return c['lib']['signal_pins'][c['outputs'][0]].update(function=None)
    c['lib']['timing_arcs'] = [a for a in c['lib']['timing_arcs'] if a[3].startswith(CONSTRAINT)]
def _flip_sense(c):
    arcs = c['lib']['timing_arcs']
    i = next(i for i, a in enumerate(arcs) if a[3] in EDGES)
    arcs[i] = (*arcs[i][:2], 'negative_unate' if arcs[i][2] == 'positive_unate' else 'positive_unate', *arcs[i][3:])
def _flip_clock(c):
    module = c['v']
    if module['gate']: module['gate'] = [g[1:] if g.startswith('!') else '!' + g for g in module['gate']]
    else: module['edges'] = [('negedge' if e == 'posedge' else 'posedge', n) for e, n in module['edges']]
def _scale(c, kind, factor):
    table = next(t for t in c['lib']['tables'] if t['kind'] == kind)
    table['rows'] = [[v * factor for v in row] for row in table['rows']]
def _scale_capacitance(c):
    # Tenfold shows against a shipped value; without one, a pF/fF mix-up shows against the transistor width.
    c['lib']['signal_pins'][c['inputs'][0]]['capacitance'] *= 10 if c['ref'] else 1000
def _swap_model(c):
    """Give the first transistor a model of the other polarity from this cell, else one that nothing declares."""
    first, polarity = c['cdl']['devices'][0], _dialect(c).polarity
    first['model'] = next((d['model'] for d in c['cdl']['devices']
                           if polarity(d['model']) != polarity(first['model'])), 'other_' + first['model'])
_flavor_errors = lambda c: [d['model'] for d in c['cdl']['devices'] if (
    _dialect(c).hvt_model_mark in d['model']) != c['name'].endswith(_dialect(c).hvt_cell_suffix)]
def _swap_flavor(c):
    device, mark = c['cdl']['devices'][0], _dialect(c).hvt_model_mark
    device['model'] = device['model'].replace(mark, '') if mark in device['model'] else device['model'] + mark
def _rename_macro(c):
    macros = c['views']['lef']
    macros[c['name'] + '_WRONG'] = macros.pop(c['name'])

# Whether a rule applies to a cell.
_always = lambda c: True
_has_signals = lambda c: bool(_signals(c, c['cdl']['ports']))
_has_devices = lambda c: bool(c['cdl']['devices'])
_laid_out = lambda c: c['gds'] is not None
_laid_out_signals = lambda c: _laid_out(c) and _has_signals(c)
_laid_out_devices = lambda c: _laid_out(c) and _has_devices(c)
_combinational = lambda c: not c['lib']['state'] and not c['lib']['icg'] and bool(c['outputs'] and c['inputs'])
_referenced = lambda c: bool(c['ref']) and any(t['kind'] == 'cell_rise' for t in c['ref']['tables'])
# Storage, clock-gate or latch evidence from either view; a cell without any has no clock edge to judge.
_clocked = lambda c: bool(c['lib']['state'] or c['lib']['icg'] or c['v']['style'] or c['v']['edges'] or c['v']['gate'])

# (id, slug, applies, offending items, injected fault). The slug starts with the pair of views it is filed under.
RULES = (
    ('D01', 'lef_gds_size_width_mismatch', _laid_out, lambda c: _size_error(c, 0),
     lambda c: c['lef'].update(size=(c['lef']['size'][0] + 0.19, c['lef']['size'][1]))),
    ('D02', 'lef_gds_size_height_mismatch', _laid_out, lambda c: _size_error(c, 1),
     lambda c: c['lef'].update(size=(c['lef']['size'][0], c['lef']['size'][1] + 0.2))),
    ('D03', 'lef_gds_pin_missing_in_lef', _has_signals,
     lambda c: (set(c['lib']['signal_pins']) | (set((c['gds'] or {}).get('labels', ())) & set(
         _signals(c, c['cdl']['ports'])))) - set(c['lef']['pins']),
     lambda c: c['lef']['pins'].pop(_signals(c, c['lef']['pins'])[0])),
    ('D04', 'lef_gds_pin_rect_outside_gds', _laid_out_signals,
     lambda c: _unbacked(c, _signals(c, c['lef']['pins'])), lambda c: _shift(c, _first(c))),
    ('D05', 'lef_gds_pin_layer_mismatch', _laid_out_signals, _wrong_layers,
     lambda c: _first(c).update(shapes=[('undeclared_layer', r) for _, r in _first(c)['shapes']])),
    ('D06', 'lef_gds_obs_overlaps_signal_pin', _has_signals, _blocked,
     lambda c: c['lef']['obs'].append(_first(c)['shapes'][0])),
    ('D07', 'lef_gds_power_rail_missing_shape', _laid_out, lambda c: _unbacked(c, _dialect(c).supplies),
     lambda c: _shift(c, c['lef']['pins'][_dialect(c).power_rail])),
    ('D08', 'lef_gds_offgrid_pin_coord', _has_signals, _off_grid,
     lambda c: _first(c).update(shapes=[(layer, (r[0] + min(0.0001, _tech(_dialect(c))[1] / 2), *r[1:]))
                                        for layer, r in _first(c)['shapes']])),
    ('D09', 'lef_lib_pin_direction_swap', _has_signals,
     lambda c: _wrong_directions(c, {p: v['direction'] for p, v in c['lef']['pins'].items()}),
     lambda c: c['lef']['pins'][(c['inputs'] or c['outputs'])[0]].update(
         direction='OUTPUT' if c['inputs'] else 'INPUT')),
    ('D10', 'lef_lib_missing_pin_in_lib', _has_signals,
     lambda c: set(_signals(c, c['lef']['pins'])) & set(c['cdl']['ports']) - set(c['lib']['signal_pins']),
     lambda c: c['lib']['signal_pins'].pop((c['inputs'] or c['outputs'])[0])),
    ('D11', 'lef_lib_extra_phantom_pin_in_lef', _always,
     lambda c: set(_signals(c, c['lef']['pins'])) - set(c['lib']['signal_pins']) - set(c['cdl']['ports']),
     lambda c: c['lef']['pins'].update(EXTRA=dict(direction='INPUT', use='SIGNAL', gate=None, diff=None, shapes=[]))),
    ('D12', 'lef_lib_pg_use_mismatch', _always,
     lambda c: [p for p, v in c['lef']['pins'].items() if _dialect(c).supplies.get(p, 'other') != (
         v['use'] if v['use'] in PG_CLASSES else 'other')]
     + [p for p in c['lib']['signal_pins'] if p in _dialect(c).supplies]
     + [p for p, kinds in _dialect(c).pg_types.items() if c['lib']['pg_pins'].get(p) not in kinds],
     lambda c: c['lef']['pins'][_dialect(c).power_rail].update(use='SIGNAL')),
    ('D13', 'lef_lib_antenna_area_zeroed', lambda c: c['gate'] or c['diff'],
     lambda c: [(p, k) for k in ('gate', 'diff') for p in c[k]
                if p in c['lef']['pins'] and c['lef']['pins'][p][k] is None]
     + [p for p, v in c['lef']['pins'].items() for a in (v['gate'], v['diff'])
        if a is not None and not 0 < a < math.inf],
     lambda c: c['lef']['pins'][(c['gate'] or c['diff'])[-1]].update(gate=0.0)),
    # A cell found in only one of LEF and Liberty is reported by audit_views itself, before any rule runs.
    ('D14', 'lef_lib_cell_name_mismatch', _always, lambda c: [], _rename_macro),
    ('D15', 'gds_cdl_transistor_width_mismatch', _laid_out_devices, lambda c: _geometry_error(c, 2),
     lambda c: c['cdl']['devices'][0].update(w=c['cdl']['devices'][0]['w'] * 1.4)),
    ('D16', 'gds_cdl_transistor_length_mismatch', _laid_out_devices, lambda c: _geometry_error(c, 1),
     lambda c: c['cdl']['devices'][0].update(l=c['cdl']['devices'][0]['l'] + 20e-9)),
    ('D17', 'gds_cdl_missing_transistor_in_cdl', lambda c: _laid_out(c) and bool(c['channels'] or c['fets']),
     lambda c: _count_errors(c) or _net_errors(c), lambda c: c['cdl']['devices'].pop(0)),
    ('D18', 'gds_cdl_swapped_input_pins_cdl', _always, _port_errors, _swap_ports),
    ('D19', 'gds_cdl_nfet_pfet_model_swap', _laid_out_devices, _model_swap, _swap_model),
    ('D20', 'gds_cdl_supply_short_in_cdl', _has_devices, _supply_errors,
     lambda c: c['cdl']['devices'][0].update(nodes=[_dialect(c).power_rail, c['cdl']['devices'][0]['nodes'][1],
                                                    _dialect(c).ground_rail, c['cdl']['devices'][0]['nodes'][3]])),
    ('D21', 'gds_cdl_open_output_net_in_cdl', lambda c: c['outputs'],
     lambda c: [p for p in c['outputs'] if not any(p in d['nodes'][:3:2] for d in c['cdl']['devices'])]
     + _misdriven(c), _open_output),
    ('D22', 'lib_v_function_inverted', lambda c: c['outputs'] and not c['lib']['icg'], _function_errors,
     lambda c: c['lib']['signal_pins'][c['outputs'][0]].update(
         function=f"!({c['lib']['signal_pins'][c['outputs'][0]]['function']})")),
    ('D23', 'lib_v_pin_name_mismatch', _has_signals,
     lambda c: set(_signals(c, c['v']['ports'])) - set(c['lib']['signal_pins']), _rename_port),
    ('D24', 'lib_v_direction_mismatch', _has_signals,
     lambda c: _wrong_directions(c, c['v']['ports'])
     + [p for p in _dialect(c).supplies if c['v']['ports'].get(p, 'inout') != 'inout'],
     lambda c: c['v']['ports'].update({_signals(c, c['v']['ports'])[0]: 'inout'})),
    ('D25', 'lib_v_missing_port_in_verilog', _always,
     lambda c: [p for p in _dialect(c).supplies if p not in c['v']['ports']] + (
         sorted(set(c['lib']['signal_pins']) - set(c['v']['ports']))
         if len(_signals(c, c['v']['ports'])) < len(c['lib']['signal_pins']) else []),
     lambda c: c['v']['ports'].pop((_signals(c, c['v']['ports']) or [_dialect(c).power_rail])[0])),
    ('D26', 'lib_v_timing_sense_flipped', _combinational, _sense_errors, _flip_sense),
    ('D27', 'lib_v_missing_timing_arc', lambda c: c['outputs'],
     lambda c: _arc_errors(c, False) + _constraint_errors(c) + c['lib']['partial_arcs']
     + _absent_tables(c, TIMING) + _lost_edges(c), _drop_arcs),
    ('D28', 'lib_v_clock_edge_inverted', _clocked, lambda c: _clock_errors(c) + _edge_errors(c), _flip_clock),
    ('D29', 'lib_cdl_delay_table_halved', _referenced,
     lambda c: _reference_errors(c, DELAYS, DELAY_LOW, math.inf), lambda c: _scale(c, 'cell_rise', 0.5)),
    ('D30', 'lib_cdl_delay_table_doubled', _referenced,
     lambda c: _reference_errors(c, DELAYS, -math.inf, TABLE_HIGH), lambda c: _scale(c, 'cell_rise', 2.0)),
    ('D31', 'lib_cdl_slew_table_corrupted', lambda c: c['timed'], _slew_errors,
     lambda c: _scale(c, 'rise_transition', 0.4 if c['ref'] else -1)),
    ('D32', 'lib_cdl_input_cap_wrong_order', lambda c: c['inputs'], _capacitance_errors, _scale_capacitance),
    ('D33', 'lib_cdl_svt_hvt_model_mismatch', lambda c: _has_devices(c) and _dialect(c).hvt_model_mark,
     _flavor_errors, _swap_flavor),
    ('D34', 'lib_cdl_negative_delay_entry', lambda c: c['delays'],
     lambda c: impossible_negatives(c['lib']['tables']), lambda c: c['delays'][0]['rows'][0].__setitem__(0, -1.0)),
    ('D35', 'lib_cdl_non_monotone_load_axis', lambda c: len((c['timed'] or {}).get('index') or []) > 1,
     _load_errors, lambda c: c['timed']['index'].reverse()),
    ('D36', 'lib_cdl_wrong_voltage_corner', _always, _voltage_errors,
     lambda c: c['lib']['volts'].update(nom=c['lib']['volts']['nom'] + 0.2)),
)
# Further consistency checks, outside the 36-defect catalog.
EXTRA_RULES = (('D00', 'lef_lib_area_mismatch', _always, lambda c: [] if math.isclose(c['lib']['area'],
    math.prod(c['lef']['size']), rel_tol=1e-6) else ['area'], lambda c: c['lib'].update(area=c['lib']['area'] + 1)),
    ('D00', 'lef_site_mismatch', _always, lambda c: [] if c['site'] else [str(c['lef']['site'])],
    lambda c: c['lef'].update(site='other_site')), ('D00', 'lef_symmetry_mismatch', _always,
    lambda c: c['lef']['symmetry'] and (set(c['lef']['symmetry']) - {'X', 'Y'} | set((c['site'] or {}).get('symmetry',
    [])) - set(c['lef']['symmetry'])), lambda c: c['lef'].update(symmetry=['other_symmetry'])), ('D00',
    'lef_row_height_mismatch', lambda c: c['site'], lambda c: [] if math.isclose(c['lef']['size'][1],
    c['site']['size'][1]) else ['height'], lambda c: c['lef'].update(size=(c['lef']['size'][0],
    c['lef']['size'][1] * 2))), ('D00', 'lef_width_off_site_pitch', lambda c: c['site'], lambda c: []
    if _multiple(c['lef']['size'][0], c['site']['size'][0]) else ['width'],
    lambda c: c['lef'].update(size=(c['lef']['size'][0] + c['site']['size'][0] / 2, c['lef']['size'][1]))), ('D00',
    'lef_obstruction_outside_cell', lambda c: bool(c['lef']['obs']), _outside,
    lambda c: c['lef']['obs'].append(('metal1', (0.0, 0.0, c['lef']['size'][0] + 1, 0.1)))), ('D00',
    'lib_clock_attribute_missing', lambda c: c['clocking'], lambda c: [p for p in c['clocking']
    if not c['lib']['signal_pins'].get(p, {}).get('clock')],
    lambda c: c['lib']['signal_pins'][min(c['clocking'])].update(clock=False)), ('D00', 'lib_scan_attribute_mismatch',
    lambda c: c['lib']['test_cell'] is not None and c['lib']['state'] and _scan_roles(c), lambda c: [p for p,
    role in _scan_roles(c).items() if c['lib']['test_cell'].get(p) != role],
    lambda c: c['lib']['test_cell'].update({next(iter(_scan_roles(c))): None})), ('D00', 'lib_timing_arc_extra',
    lambda c: c['outputs'], lambda c: _arc_errors(c, True), lambda c: c['lib']['timing_arcs'].append(('EXTRA',
    c['outputs'][0], None, 'combinational', ''))), ('D00', 'lib_nonfinite_table_entry',
    lambda c: bool(c['lib']['tables']), lambda c: [e for e in bad_table_entries(c['lib']['tables'])
    if not math.isfinite(e[2])], lambda c: c['lib']['tables'][0]['rows'][0].__setitem__(0, math.nan)), ('D00',
    'lib_icg_attribute_mismatch', lambda c: c['name'].startswith('ICG_') or bool(c['lib']['icg']), _icg_errors,
    lambda c: next(v for v in c['lib']['signal_pins'].values() if v['roles']).update(roles=[])),)
# The six categories of the specification, by defect number. A slug names the pair of views a defect is filed under.
CATEGORIES = {'LEF-Liberty': (9, 10, 11, 12, 14), 'CDL-Liberty': (18, 20, 21, 32, 33),
              'Verilog-CrossView': (22, 23, 24, 25, 26), 'Antenna-Physical': (*range(1, 9), 13, 15, 16, 17, 19),
              'Timing-NLDM': (27, 29, 30, 31, 34, 35, 36), 'Seq-Scan-ICG': (28,)}
DEFECT_CATALOG = {r[0]: dict(slug=r[1], category=next(k for k, v in CATEGORIES.items() if int(r[0][1:]) in v),
                             applicable_cells=r[2]) for r in RULES}
SLUGS, ALL_RULES = tuple(r[1] for r in RULES), RULES + EXTRA_RULES
VIEWS = ('lef', 'gds', 'lib', 'cdl', 'v')

def _view_dialect(views, dialect):
    """The dialect of a view set; one that differs from the dialect it was loaded with is refused."""
    loaded = views.get('dialect')
    _require(loaded is None or dialect is None or loaded == dialect, 'views were loaded with another dialect')
    return _resolve(loaded if dialect is None else dialect)

_cell = lambda views, name, dialect: _facts(dict(name=name, views=views, sites=views['sites'], dialect=dialect,
    ref=views.get('ref', {}).get(name), **{v: views[v][name] for v in VIEWS}))

def audit_views(views, *, clean=False, dialect=None):
    """Run every applicable rule. With clean=True the views are known good, so any finding is a false positive."""
    dialect, names = _view_dialect(views, dialect), sorted(set().union(*(views[v] for v in VIEWS)))
    _require(names, 'no cells to audit')
    findings, applicable, unreferenced = [], {rule[1]: [] for rule in ALL_RULES}, []
    for key, slug in (('misnamed', 'lib_file_name_mismatch'), ('bad_model', 'lib_delay_model_unsupported')):
        if views.get(key):  # findings on a supplied library file as a whole
            findings.append(dict(defect_id='D00', defect_slug=slug, cell='*', detail=views[key]))
    for name in names:
        absent = [v for v in VIEWS if name not in views[v]]
        if absent:
            ident, slug = ('D14', SLUGS[13]) if ('lef' in absent) != ('lib' in absent) else ('D00', 'cell_view_missing')
            findings.append(dict(defect_id=ident, defect_slug=slug, cell=name, detail=f'absent from {absent}'))
            continue
        cell = _cell(views, name, dialect)
        if (cell['lib']['tables'] or cell['lib']['timing_arcs']) and not _referenced(cell):
            unreferenced.append(name)
        for ident, slug, applies, offending, _ in ALL_RULES:
            if applies(cell):
                applicable[slug].append(name)
                if found := offending(cell):
                    findings.append(dict(defect_id=ident, defect_slug=slug, cell=name,
                                         detail=str(sorted(found, key=str))))
    return dict(findings=findings, false_positives=findings if clean else [], applicable=applicable, n_cells=len(names),
                unreferenced=unreferenced, detected_slugs=sorted({f['defect_slug'] for f in findings}))

def run_defect_controls(views, slugs=tuple(r[1] for r in ALL_RULES), *, dialect=None):
    """Inject each named defect into a private copy of every applicable cell; require exact slug attribution."""
    unknown = sorted(set(slugs) - {r[1] for r in ALL_RULES})
    _require(slugs and not unknown, f'no or unknown defect slugs: {unknown}')
    dialect = _view_dialect(views, dialect)
    clean, rows = audit_views(views, clean=True, dialect=dialect), {}
    for _, slug, _, _, inject in (r for r in ALL_RULES if r[1] in slugs):
        detected = 0
        for name in clean['applicable'][slug]:
            copy = deepcopy(dict(sites=views['sites'], **{v: {name: views[v][name]} for v in VIEWS}))
            for key in ('lef_layer_types', 'lef_cut_neighbors'):
                if key in views: copy[key] = views[key]
            copy['ref'] = {name: views.get('ref', {}).get(name)}  # shared: nothing injects into the reference
            inject(_cell(copy, name, dialect))
            detected += slug in audit_views(copy, dialect=dialect)['detected_slugs']
        rows[slug] = dict(detected=detected, total=len(clean['applicable'][slug]))
    return dict(rows=rows, false_positives=clean['false_positives'],
                detected=sum(r['detected'] for r in rows.values()), expected=sum(r['total'] for r in rows.values()),
                passed=not clean['false_positives'] and all(r['detected'] == r['total'] > 0 for r in rows.values()))

def shipped_library(name):
    """Cells of an unambiguous sealed library from the checkout or the installed kit.

    A versioned name in the checkout must come from its own release folder. Each file needs an adjacent
    byte-for-byte seal and matching name, library group, nominal voltage, temperature, corner and view.
    A record.json entry states sha256, corner and view, while an assembly_manifest.json entry is a digest.
    """
    installed = ROOT / 'libs.ref/zpdk45_std/liberty'
    paths = sorted((*LIBERTY.glob('zpdk45_std__*.lib'), *LIBERTY.glob('v*/*.lib')))
    found, digests = [], set()
    release = re.match(r'zpdk45_(v\d+)_', name)
    for path in (*paths, *installed.glob('*.lib')):
        if path.stem != name or (release and path.parent != installed and path.parent.name != release[1]):
            continue
        raw, entry = read_file(path), None
        digest = hashlib.sha256(raw).hexdigest()
        for record in (path.parent / seal for seal in SEALS):
            if record.is_file():
                entry = parse_strict_json(read_file(record), str(record))['files'].get(path.name)
                break
        digest_only = record.name == 'assembly_manifest.json'  # the file name of the seal fixes the entry form
        _require(isinstance(entry, str if digest_only else dict)
                 and (entry if digest_only else entry.get('sha256')) == digest,
                 f'{path}: not the file that its record seals, in the entry form of {record.name}')
        text, view = raw.decode('utf-8'), kit_select._published_view(path.name)
        corner = next((c for c, (_, _, tag) in CORNERS.items() if tag in name), None)
        kit_select._require_corner(text, corner, str(path))
        kit_select._require_view(text, view, path.name)
        _require(digest_only or (entry.get('corner'), entry.get('view')) == (corner, view),
                 f'{path}: its record does not state corner {corner} and view {view}')
        cells = parse_liberty_cells(text)
        _require(all(c['library'] == name for c in cells.values()), f'{path}: library group of another name')
        # A sealed installed copy of a checkout file adds no ambiguity.
        if path.parent != installed or digest not in digests:
            found.append(cells)
            digests.add(digest)
    return found[0] if len(found) == 1 else {}

def _reference(label, cells, dialect):
    """The reference of one supplied library file, as a sealed file name states it; another library group name, or a
    delay_model other than table_lookup (or none before the first cell: a timer reads tables otherwise), is told."""
    first = next(iter(cells.values()))
    name, title, model = Path(label).stem, first['library'], first['delay_model']
    bad_model = (None if model == 'table_lookup'
                 else f'{label}: delay_model {model} before the first cell, need table_lookup')
    lookup = shipped_library if dialect.project_references else lambda _: {}
    if not dialect.sealed_name_re.match(name): return dict(ref=lookup(title), bad_model=bad_model)
    return dict(ref=lookup(name), bad_model=bad_model,
                misnamed=None if title == name else f'{label} holds library {title}')

def _lef_cut_neighbors(stacks, vias, types, layers):
    """Prefer explicit VIA endpoints, then infer neighbors in each technology stack."""
    ordered, explicit = {}, {}
    contact = layers.get('contact')
    for names in stacks:
        for lower, cut, upper in zip([None, *names], names, names[1:]):
            if (types[cut] == 'CUT' and cut in layers and types[upper] == 'ROUTING'
                    and (lower is not None or layers[cut] == contact)):
                ordered.setdefault(layers[cut], set()).add((lower, upper))
    for names, fixed in vias:
        cuts = [name for name in names if types.get(name) == 'CUT' and name in layers]
        if cuts:
            _require(len(set(names)) == len(names) == 3 and len(cuts) == 1,
                     'LEF VIA: expected one CUT and two endpoints')
            cut = cuts[0]
            lower, upper = (name for name in names if name != cut)
            if not fixed:
                _require(names[1] == cut, 'LEF VIA: expected the CUT between its endpoints')
            elif types.get(upper) == 'MASTERSLICE':
                lower, upper = upper, lower
            elif types.get(lower) == types.get(upper) == 'ROUTING':
                orders = {stack.index(lower) < stack.index(upper)
                          for stack in stacks if lower in stack and upper in stack}
                _require(len(orders) == 1, f'LEF VIA on {cut}: routing layer order is not established')
                if False in orders: lower, upper = upper, lower
            explicit.setdefault(layers[cut], set()).add((lower, upper))
    # A routing-only stack may omit the conventional contact below its first metal.
    starts = {names[0] for names in stacks if names}
    if (contact is not None and starts and starts <= {'m1', 'metal1'}
            and all(types[name] == 'ROUTING' for name in starts) and 'MASTERSLICE' not in types.values()):
        if not any(kind == 'CUT' and layers.get(name) == contact for name, kind in types.items()):
            ordered[contact] = {(None, name) for name in starts}
    return {**{pair: (False, ends) for pair, ends in ordered.items()},
            **{pair: (True, ends) for pair, ends in explicit.items()}}

def load_views(directory, *, dialect=None):
    """One view set per Liberty file below the directory, all sharing its LEF, GDS, CDL and Verilog."""
    dialect, sites, lef, gds, cdl, verilog, libraries = _resolve(dialect), {}, {}, {}, {}, {}, {}
    layers = _tech(dialect)[0]
    layer_types, stacks, vias = {}, [], []
    for path in input_files(directory, ('.lef', '.gds', '.lib', '.cdl', '.v')):
        raw = read_file(path)
        if path.suffix == '.gds':
            for name, value in parse_gds_cells(raw).items(): _add(gds, name, value, 'GDS structure')
            continue
        text = raw.decode('utf-8')
        if path.suffix == '.lef':
            text = _lef_without_comments(text)
            stack = _lef_layer_types(text)
            for name, kind in stack.items():
                _require(layer_types.setdefault(name, kind) == kind, f'conflicting LEF TYPE for {name}')
            stacks.append([name for name, kind in stack.items() if kind in ('MASTERSLICE', 'CUT', 'ROUTING')])
            vias.extend(_lef_via_stacks(text))
            for table, found in zip((sites, lef), _parse_lef_macros(text)):
                for name, value in found.items(): _add(table, name, value, 'LEF block')
        elif path.suffix == '.lib':
            libraries[path.relative_to(safe_path(directory)).as_posix()] = parse_liberty_cells(text, dialect)
        else:
            table, parse = (cdl, parse_cdl_subckts) if path.suffix == '.cdl' else (verilog, parse_verilog_modules)
            for name, value in parse(text, dialect).items(): _add(table, name, value, path.suffix)
    _require(lef and gds and cdl and verilog and libraries and all(libraries.values()),
             f'{directory}: need LEF, GDS, Liberty, CDL and Verilog views with cells')
    routing = {name for name, kind in layer_types.items() if kind == 'ROUTING'}
    cut_neighbors = _lef_cut_neighbors(stacks, vias, layer_types, layers)
    mapped = [layers[name] for name in routing if name in layers]
    _require(len(mapped) == len(set(mapped)), 'distinct LEF routing layers share one GDS pair')
    for macro in lef.values():
        for name, _ in macro['obs'] + [s for pin in macro['pins'].values() for s in pin['shapes']]:
            _require(name not in routing or name in layers, f'unmapped LEF routing layer {name}')
    return {label: dict(sites=sites, lef=lef, gds=gds, lib=cells, cdl=cdl, v=verilog, dialect=dialect,
                        lef_layer_types=layer_types, lef_cut_neighbors=cut_neighbors,
                        **_reference(label, cells, dialect)) for label, cells in libraries.items()}

# The built-in clock gate: the project ships no Liberty or GDS for it and its LEF placeholder has no antenna areas.
ICG_LIBERTY = '''library (icg_fixture) { time_unit : "1ns"; capacitive_load_unit (1, ff); nom_voltage : 1;
 operating_conditions (tt) { voltage : 1; }
 cell (ICG_X1) { area : %r; clock_gating_integrated_cell : "latch_posedge_precontrol";
 pg_pin (VDD) { pg_type : primary_power; } pg_pin (VSS) { pg_type : primary_ground; }
 pin (CLK) { direction : input; capacitance : 1; clock : true; clock_gate_clock_pin : true; }
 pin (EN) { direction : input; capacitance : 1; clock_gate_enable_pin : true; }
 pin (TE) { direction : input; capacitance : 1; clock_gate_test_pin : true; }
 pin (GCLK) { direction : output; clock_gate_out_pin : true;
  timing () { related_pin : "CLK"; cell_rise (scalar) { values ("1"); } cell_fall (scalar) { values ("1"); }
   rise_transition (scalar) { values ("1"); } fall_transition (scalar) { values ("1"); } } } } }'''
FIXTURE_CELLS = ('INV_X1', 'NAND2_X1', 'DFF_X1', 'DFFR_X1', 'DLH_X1', 'SDFF_X1', 'TIEHI', 'TAPCELL_X1')

def fixture_views():
    """Known-good views from the project's own generators and shipped Liberty; no external tool is used."""
    from generators.digital.stdcells import gds, generate, icg_antenna, lef, scan_attr, verilog
    cells = tuple(generate.build(name) for name in FIXTURE_CELLS)
    (sites, macros), title = parse_lef_macros(lef.generate(cells)), 'zpdk45_std__tt_1p00V_27C__max'
    library = parse_liberty_cells(scan_attr.inject(read_file(LIBERTY / f'{title}.lib').decode('utf-8')))
    shipped, gate = shipped_library(title), parse_lef_macros(icg_antenna.lef('ICG_X1'))[1]['ICG_X1']
    for pin, record in gate['pins'].items():
        if pin not in SUPPLIES: record.update(diff=0.01) if pin == 'GCLK' else record.update(gate=0.01)
    return dict(sites=sites, lef={**macros, 'ICG_X1': gate}, ref={n: shipped[n] for n in FIXTURE_CELLS},
        gds={**{c.name: parse_gds_cells(gds.encode(c))[c.name] for c in cells}, 'ICG_X1': None},
        lib={**{n: library[n] for n in FIXTURE_CELLS}, **parse_liberty_cells(ICG_LIBERTY % math.prod(gate['size']))},
        cdl=parse_cdl_subckts(''.join(map(generate.cdl, cells)) + icg_antenna.icg_cdl('ICG_X1')),
        v=parse_verilog_modules(verilog.render(FIXTURE_CELLS) + icg_antenna.icg_verilog('ICG_X1')))

def _receipt_row(raw, path):
    """Check one harvested receipt; integrity errors raise, unmet detection results are returned as failures."""
    receipt = validate_receipt(parse_strict_json(raw, str(path)))
    ident, slug = receipt.get('defect_id'), receipt.get('defect_slug')
    _require(isinstance(ident, str) and ident in DEFECT_CATALOG and isinstance(slug, str)
             and slug == DEFECT_CATALOG[ident]['slug'], f'{path}: {ident} {slug} is not in the catalog')
    body = {k: v for k, v in receipt.items() if k != 'sha256'}
    _require('sha256' not in receipt or receipt['sha256'] == hashlib.sha256(canonical_json(body)[:-1]).hexdigest(),
             f'{path}: sha256 differs')
    metrics = receipt['metrics']
    keys = ('cells_tested', 'defect_true_positives', 'clean_false_positives', 'waveform_bytes_retained')
    _require(all(type(metrics.get(k)) is int and metrics[k] >= 0 for k in keys), f'{path}: missing counts')
    total, detected, false, waveform = (metrics[k] for k in keys)
    if (rows := receipt.get('rows')) is not None:
        _require(type(rows) is list and all(type(r) is dict and type(r.get('cell')) is str and all(type(r.get(k)) is
            bool for k in ('clean_pass', 'defect_detected')) and all(type(r.get(k)) is list and all(type(f) is str for f
            in r[k]) for k in ('defect_findings', 'clean_findings')) for r in rows), f'{path}: malformed rows')
        dirty = sum(not r['clean_pass'] for r in rows)
        _require(len(rows) == total == len({r['cell'] for r in rows}) and all(
            r['clean_pass'] == (not r['clean_findings']) for r in rows) and detected == sum(
            r['defect_detected'] and slug in r['defect_findings'] for r in rows) and (
            false >= dirty > 0 or false == dirty == 0), f'{path}: counts differ from rows')
    # The card's own metric names, where a receipt also carries them, must say the same.
    aliases = (('false_positive_count', false), ('detected_count', detected))
    _require(all(metrics.get(k, v) == v for k, v in aliases), f'{path}: metrics disagree')
    failed = [text for bad, text in ((receipt['verdict'] != 'PASS', f"verdict {receipt['verdict']}"), (
        total == 0 or detected != total, f'detected {detected} of {total}'), (false, f'false positives {false}'),
        (waveform, f'waveform bytes {waveform}')) if bad]
    return dict(defect_id=ident, total=total, detected=detected, false=false, waveform=waveform,
                cells={r['cell'] for r in rows or ()}, failures=[f'{ident}: {text}' for text in failed])

def collect_harvested_receipts(directory, *, require_all=False):
    """Aggregate .json and .json.gz defect receipts; identical copies count once, differing copies raise."""
    seen, rows = {}, []
    for path in input_files(directory, ('.json', '.json.gz')):
        raw = read_file(path)
        row = _receipt_row(raw, path)
        if row['defect_id'] not in seen: rows.append(row)
        _add(seen, row['defect_id'], hashlib.sha256(raw).hexdigest(), 'receipt for defect')
    _require(rows, f'{directory}: no receipts')
    missing, failures = sorted(set(DEFECT_CATALOG) - set(seen)), [f for row in rows for f in row['failures']]
    return dict(n_defects_covered=len(seen), missing_defects=missing, failures=failures,
        n_cells=len(set().union(*(r['cells'] for r in rows))), **{key: sum(r[key] for r in rows) for key in ('total',
        'detected', 'false', 'waveform')}, verdict='FAIL' if failures or (require_all and missing) else 'PASS')
