# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""External Monte Carlo for the core BSIM4 pair.

W, L and coordinates are in metres. Variation supplies correlation_length in
metres and a families object keyed by nfet_core and pfet_core. Each family
supplies avt (V·µm), amu (µm), spatial_vt (V), and spatial_mu (dimensionless).
Mobility is log-normal with median one. The local and die-field streams are
independent. Explicit low-level parameters supply direct pair-difference Pelgrom
coefficients for delvto and log(mulu0), without sensitivity scaling. For a
nonzero wafer gradient, supply wafer_origin_mm, the die origin (x, y) in mm
relative to the wafer center. Missing wafer coordinates raise ValueError.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import dataclass, replace
from functools import cache
from hashlib import sha256
import json
import math
import os
import re
import secrets
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID

import numpy as np

from generators.klayout import release
from models.mc import local_variation
from tech.schemas_v40 import _validate_variation, load_schema


ROOT = Path(__file__).resolve().parents[1]
FAMILIES = ('nfet_core', 'pfet_core')
FEATURES = 32
VECTORS = ('i(v_zmc_n)', 'i(v_zmc_p)', 'i(v_zmc_one)', 'i(v_zmc_four)',
           '@m_zmc_one[delvto]', '@m_zmc_four[delvto]')
BAD_LOG = re.compile(
    r'\bwarning\b|\berror\b|\bfatal\b|\babort(?:ed|ing)?\b|singular matrix|'
    r'timestep too small|no convergence|iteration limit|failed|duplicate|redefinition|'
    r'unknown model|could not find|unrecognized|undefined', re.I)
SOLUTION_TITLES = ('Initial Transient Solution', 'Operating Point')
NODE = re.compile(r'[a-zA-Z0-9_][a-zA-Z0-9_.\[\]:]*')
PROBE = re.compile(r'(?:[vi]\([a-z0-9_.\[\]:]+\)|@[a-z0-9_.]+\[[a-z0-9_]+\])')
# The pinned tool lock identifies all five as PD and excludes table.cm.
PD_MODULES = {
    'analog.cm': b'multi_input_pwl',
    'digital.cm': b'd_dlatch',
    'spice2poly.cm': b'spice2poly',
    'xtradev.cm': b'memristor',
    'xtraevt.cm': b'real_to_v',
}
LIBRARY_NAME = '_zco_library_{}.inc'
_CARD_SPACE = ' \t\v\f'
_OPTION_SPACE = str.maketrans(dict.fromkeys(_CARD_SPACE, ' '))
# Ngspice keeps non-ASCII and non-whitespace control bytes in option words.
_OPTION_BYTES = r'\x00-\x08\x0e-\x1f\x7f-\U0010ffff'


def read_json(path, *, raw=None):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError(f'Duplicate JSON key in {path.name}')
        return result

    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError(f'Nonfinite JSON number in {path.name}')
        return result

    text = (path.read_bytes() if raw is None else raw).decode('utf-8')
    result = json.loads(text, object_pairs_hook=unique_object,
                        parse_float=finite_float, parse_constant=finite_float)
    if not isinstance(result, dict):
        raise ValueError(f'Expected a JSON object in {path.name}')
    return result


def number(value, *, positive=False, signed=False):
    try:
        if (type(value) in (int, float) and math.isfinite(value)
                and (value > 0 if positive else signed or value >= 0)):
            return float(value)
    except OverflowError:
        pass
    raise ValueError(f'Invalid numeric value {value!r}')


def probes(values):
    values = tuple(values)
    if any(not isinstance(v, str) or not PROBE.fullmatch(v) for v in values) or len(set(values)) != len(values):
        raise ValueError('Invalid or duplicate SPICE probes')
    return values


def _lstrip_card(line):
    # Ngspice 44.2's leading scan compares signed UTF-8 bytes to ASCII space.
    for index, char in enumerate(line):
        code = ord(char)
        if code <= 0x20 or code >= 0x80:
            continue
        return line[index:]
    return ''


def _rstrip_card(line):
    return line.rstrip(_CARD_SPACE)


def _has_temp_option(line):
    rest = re.sub(r'\\(.)', r'\1', re.sub(r'^\.opt[a-z0-9_]*', '', line)).translate(_OPTION_SPACE)
    tokens = list(re.finditer(r"\{[^}]*\}|'[^']*'|[+-]?\d[\d.e+-]*|"
                              rf"\.?[a-z_{_OPTION_BYTES}][a-z0-9_.{_OPTION_BYTES}-]*|[^ ]",
                              rest.replace('"', ' ')))
    names = {'temp', 'tnom'}
    i = 0
    while i < len(tokens):
        token = tokens[i][0]
        following = tokens[i + 1][0] if i + 1 < len(tokens) else ''
        if token == '=' and following == '(':
            depth = 1
            for end in range(i + 2, len(tokens)):
                value = tokens[end][0]
                if value == '=':
                    break
                if value == '(':
                    depth += 1
                elif value == ')':
                    depth -= 1
                    if depth == 0:
                        i = end
                        break
        # A double quote can start a value without grouping the rest of the option list.
        elif (token == '=' and following not in {'', ',', '=', '(', ')', '&', '<', '>'}
                and (i + 2 == len(tokens) or tokens[i + 2][0] != '='
                     or '"' in rest[tokens[i].end():tokens[i + 1].start()])):
            i += 1
        # A braced or single-quoted expression can expand to an entire option assignment.
        elif token.rstrip('\\') in names or token.startswith(('{', "'")):
            return True
        i += 1
    return False


def _has_unsafe_quoted_parameter(line):
    # Ngspice can expand a string parameter into additional option assignments.
    parts = line.split('"')
    return len(parts) % 2 == 0 or any(
        not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?[a-z]*', value, re.ASCII)
        or 'temp' in value or 'tnom' in value for value in parts[1::2]
    )


def _strip_inline_comments(line):
    """Scan a card using ngspice 44.2's quote and comment boundaries."""
    if line.startswith(';'):
        return ''
    i = 0
    while i < len(line):
        char = line[i]
        if char in "\"'":
            i += 1
            while i < len(line) and (line[i] != char or line[i - 1] == '\\'):
                i += 1
            # Advancing past the closing quote skips its semicolon look-ahead.
        else:
            following = line[i + 1:i + 2]
            if char == '/' and following == '/':
                return line[:i]
            # Ngspice recognizes space, tab, and comma before an inline dollar comment.
            if following == ';' or (following == '$' and char in ' \t,'):
                return line[:i + 1]
        i += 1
    return line


def circuit_body(text, *, monte_carlo=False, check_subcircuits=True):
    """Check statement boundaries before adding runner-owned control commands."""
    if not isinstance(text, str) or any(c in text for c in ('\x00', '\r', '\x1a')):
        raise ValueError('Invalid SPICE body')
    subcircuits = set()
    reserved_models = re.compile(r'(?:zpdk45_)?(?:nfet_core|pfet_core)(?:\..+)?$')
    lines = [] if monte_carlo else text.lower().splitlines()
    if monte_carlo:
        # Fold continuations into logical cards before checking their contents.
        double_backslash = single_backslash = False
        for raw in text.split('\n'):
            # A card containing only vertical tab or form feed consumes a pending pair.
            left = raw.lstrip(' \t')
            if not left:
                continue
            raw = _rstrip_card(left)
            # Only the simulator's ASCII whitespace can follow a backslash marker.
            raw_double_backslash = raw.endswith('\\\\')
            raw_single_backslash = raw.endswith('\\') and not raw_double_backslash
            continued, previous_single = double_backslash, single_backslash
            # Ngspice handles raw pairs before stripping inline comments. Without
            # an incoming pair, these comment and title cards cannot start one.
            double_backslash = raw_double_backslash and (
                continued or not raw.lower().startswith(('.title', '*', '$')))
            if raw_double_backslash:
                raw = raw[:-2]
            card = _lstrip_card(raw).lower()
            title = card.startswith('.title')
            # Ngspice processes includes before folding; validate those separately.
            implicit_plus = continued and not card.startswith('.inc')
            # After spaces and tabs, an implicit plus preserves leading $ and non-ASCII bytes.
            line = _strip_inline_comments(raw.lower() if implicit_plus else card).rstrip(_CARD_SPACE)
            ignored = title or card.startswith(('*', '#', '$'))
            # Retain conservative single-backslash validation for a visible suffix.
            single_backslash = raw_single_backslash and not ignored and line.endswith('\\')
            if single_backslash:
                line = line[:-1].rstrip(_CARD_SPACE)
            if implicit_plus:
                # A swallowed card (comment or bare pair) leaves nothing to fold onto, so the
                # continuation would reach the runner's own mismatch cards. A ';' card is [''].
                if not lines:
                    raise ValueError('Continuation card has no preceding SPICE card')
                if lines[-1] and line:
                    lines[-1] += ' ' + (line.replace('.title', '*title', 1) if title else line)
            elif line.startswith('+') or (previous_single and line and not ignored
                                          and not line.startswith(('.', 'codemodel'))):
                if not lines:
                    raise ValueError('Continuation card has no preceding SPICE card')
                if lines[-1]:
                    lines[-1] += ' ' + line.removeprefix('+')
            elif line and not ignored:
                # The runner places this body right after its own mismatch cards, so a
                # leading plus (even behind Unicode whitespace) would fold onto them.
                if not lines and line.lstrip().startswith('+'):
                    raise ValueError('Continuation card has no preceding SPICE card')
                # Ngspice warns and comments out standalone cards with a leading form feed.
                lines.append(('\f' if raw.startswith('\f') else '') + line)
            elif raw.startswith(';'):
                # A standalone semicolon card absorbs subsequent continuations.
                lines.append('')
    for line in lines:
        words = line.split()
        if not words or words[0].startswith('*'):
            continue
        command = words[0]
        if command in {'.control', '.endc', '.end', 'codemodel', '.incpslt'}:
            raise ValueError(f'Reserved SPICE statement {command}')
        external = command.startswith(('.inc', '.lib'))
        if external and command not in {'.inc', '.include', '.lib'}:
            raise ValueError(f'Unsupported SPICE library directive {command}')
        if monte_carlo and (re.match(r'''\.temp(?:[ \t\v\f;,=({"'+-]|$)''', line)
                            or (command.startswith('.par') and _has_unsafe_quoted_parameter(line))
                            or (line.startswith('.opt') and _has_temp_option(line))):
            raise ValueError('Monte Carlo deck fixes temperature at 27 C. Remove .temp or temp/tnom options.')
        # Ngspice recognizes .model by the directive token's prefix.
        if monte_carlo and (external or command in {'.csparam', '.save'}
                            or command.startswith('.if') or command in {'.elseif', '.else', '.endif'}
                            or '_zmc_' in line
                            or (command.startswith('.model') and len(words) >= 2
                                and reserved_models.fullmatch(words[1]))
                            or re.search(r'\b(?:a?gauss|a?unif|limit|rnd|sunif|sgauss)\s*\(', line)):
            raise ValueError('External MC requires a self-contained, deterministic SPICE body')
        if command == '.subckt' and check_subcircuits:
            if len(words) < 2 or words[1] in subcircuits:
                raise ValueError('Invalid or duplicate .subckt')
            subcircuits.add(words[1])
    return text


@cache
def _models(corner):
    if corner not in ('tt', 'ff', 'ss', 'fs', 'sf'):
        raise ValueError(f'Unknown core corner {corner!r}')
    name = 'zpdk45.lib' if corner == 'tt' else 'zpdk45_corner.lib'
    library = (ROOT / 'models/lib' / name).read_text()
    section = re.search(rf'^\.lib {corner}\s*\n(.*?)^\.endl {corner}\s*$',
                        library, re.I | re.S | re.M)
    if section is None:
        raise ValueError(f'Missing model section {corner}')
    cards = {}
    for family, polarity in zip(FAMILIES, ('nmos', 'pmos')):
        match = re.search(rf'^\.model (?:zpdk45_)?{family}\.1 {polarity} \(\n((?:\+[^\n]*\n)+)',
                          section[1], re.M)
        if match is None:
            raise ValueError(f'Missing model card {family}')
        shift = 0.0
        if corner != 'tt':
            instance = re.search(rf'^M1 d g s b zpdk45_{family} .* delvto=([^\s]+)$',
                                 section[1], re.M)
            if instance is None:
                raise ValueError(f'Missing corner threshold shift for {family}')
            shift = float(instance[1])
        cards[family] = (f'.model {family}.1 {polarity} (\n{match[1]}', shift)
    return cards


@cache
def _geometry():
    rules = read_json(ROOT / 'tech/rules.json')
    grid = next(rule['value'] for rule in rules['rules'] if rule['id'] == 'GRID.1') * 1e-12
    limits = []
    for family in FAMILIES:
        contract = read_json(ROOT / 'devices' / f'{family}.json')
        limits.append(tuple(tuple(contract['parameters'][dim][end] * 1e-9
                                  for dim in ('W', 'L')) for end in ('min', 'max')))
    return grid, np.array(limits)


def _sensitivity(corner):
    return local_variation.sensitivity(corner, ROOT)


def _variation(parameters, corner):
    explicit = parameters is not None
    try:
        if parameters is None or (isinstance(parameters, dict) and 'schema_version' in parameters):
            if parameters is None:
                path = ROOT / 'tech/variation.json'
                if not path.is_file():
                    raise ValueError('Supply explicit MC parameters without tech/variation.json')
                raw = path.read_bytes()
                parameters = read_json(path, raw=raw)
                if sha256(raw).hexdigest() == local_variation.LEGACY_VARIATION_SHA256:
                    parameters = local_variation.project_variation(parameters, release.kit_version(path.parent))
            if type(parameters.get('schema_version')) is not int or parameters['schema_version'] != 1:
                raise ValueError('Unsupported MC variation schema version')
            if explicit and parameters.get('global') != load_schema('variation', ROOT / 'tech')['global']:
                raise ValueError('Global corner shifts are fixed by the shipped static corner library cards '
                                 'and cannot be overridden via custom parameters["global"]')
            _validate_variation(parameters)
            spatial = parameters['spatial']
            length = number(spatial['correlation_length_um'], positive=True) * 1e-6
            spatial_vt = number(spatial['vt_magnitude_sigma_mv']) * 1e-3
            gains = _sensitivity(corner)
            scales = []
            for family in FAMILIES:
                entry = parameters['local']['mos'][family]
                local = local_variation.coefficients(entry, gains[family[0]])
                scales.append({nm: (*coefficients, spatial_vt, 0.) for nm, coefficients in local.items()})
            return number(length, positive=True), scales, spatial['wafer_gradient']
        length = number(parameters['correlation_length'], positive=True)
        scales = []
        for family in FAMILIES:
            entry = parameters['families'][family]
            scales.append({None: (number(entry['avt']), number(entry['amu']), 0.,
                                  number(entry['spatial_vt']), number(entry['spatial_mu']))})
    except (KeyError, TypeError) as error:
        raise ValueError('Incomplete MC variation parameters') from error
    return length, scales, None


def _digest(*parts):
    # All fields are fixed domain labels, canonical UUID hex, or decimal
    # integers. Delimiters make the encoding injective for variable lengths.
    return sha256('|'.join(map(str, parts)).encode('ascii')).digest()


def _key(design, device, copy):
    if type(copy) is not int or copy < 0:
        raise ValueError('copy_k must be a nonnegative integer')
    try:
        design = design if isinstance(design, UUID) else UUID(design)
        device = device if isinstance(device, UUID) else UUID(device)
        return design.hex, device.hex, copy
    except (ValueError, AttributeError, TypeError) as error:
        raise ValueError('Invalid design or device UUID') from error


def _normal_pair(digest):
    u, v = ((int.from_bytes(digest[i:i + 8], 'big') >> 12) + .5 for i in (0, 8))
    radius = math.sqrt(-2 * math.log(u * 2**-52))
    angle = math.tau * v * 2**-52
    return radius * math.cos(angle), radius * math.sin(angle)


def _field(seed, design, xy, length):
    rng = np.random.Generator(np.random.PCG64(int.from_bytes(_digest('spatial', seed, design), 'big')))
    wave = rng.standard_normal((2, FEATURES))
    phase = rng.uniform(0, math.tau, FEATURES)
    weights = rng.standard_normal((2, FEATURES))
    # Fix the operations and reduction order within each row across batch sizes.
    xy = xy / length
    features = np.cos(xy[:, :1] * wave[0] + xy[:, 1:] * wave[1] + phase)
    return math.sqrt(2 / FEATURES) * np.stack(
        [np.sum(features * weight, axis=1) for weight in weights], axis=1)


@dataclass(frozen=True)
class Draw:
    delvto: float
    mulu0: float


def _interpolate_coefficients(points, lengths_m):
    """Interpolate each calibrated scale in log length, clamping at the ends."""
    if not points or any(not math.isfinite(nm) or nm <= 0 for nm in points):
        raise ValueError('Expected positive finite MC calibration lengths')
    sorted_nms = sorted(points)
    knots_m = np.array(sorted_nms) * 1e-9
    knot_vals = np.array([points[nm] for nm in sorted_nms], dtype=float)
    log_lengths, log_knots = np.log(lengths_m), np.log(knots_m)
    return np.column_stack([np.interp(log_lengths, log_knots, column) for column in knot_vals.T])


def _sample(devices, corner, seed, parameters, wafer_origin_mm):
    if type(seed) is not int or seed < 0:
        raise ValueError('Seed must be a nonnegative integer')
    cards = _models(corner)
    length, scales, gradient = _variation(parameters, corner)
    rows, seen, by_design = [], set(), {}
    for design, device, copy, family, w, l, x, y in devices:
        key = _key(design, device, copy)
        if key in seen or family not in cards:
            raise ValueError('Duplicate device identity or unsupported MOS family')
        seen.add(key)
        by_design.setdefault(key[0], []).append(len(rows))
        rows.append((key, FAMILIES.index(family), w, l, x, y))
    try:
        geo = np.asarray([row[2:] for row in rows], dtype=float).reshape(-1, 4)
    except (TypeError, OverflowError) as error:
        raise ValueError('Invalid MOS geometry or coordinates') from error
    family = np.array([row[1] for row in rows])
    sizes, xy = geo[:, :2], geo[:, 2:]
    drift = local_variation.wafer_shift(gradient, wafer_origin_mm, xy * 1e3) if gradient is not None else 0.
    if not rows:
        return rows, [], cards
    grid, limits = _geometry()
    ticks = sizes / grid
    smallest, largest = np.moveaxis(limits[family], 1, 0)
    if (not np.isfinite(geo).all() or np.any(sizes < smallest - 1e-18)
            or np.any(sizes > largest + 1e-18) or np.any(abs(ticks - np.rint(ticks)) > 1e-8)):
        raise ValueError('Nonfinite coordinate or MOS geometry outside the device contract')
    sigma = np.empty((len(rows), 5))
    for index, points in enumerate(scales):
        mask = family == index
        if None in points:
            sigma[mask] = points[None]
            continue
        sigma[mask] = _interpolate_coefficients(points, sizes[mask, 1])
    local = np.asarray([_normal_pair(_digest(seed, *row[0])) for row in rows])
    spatial = np.empty_like(local)
    with np.errstate(over='ignore', invalid='ignore', under='ignore'):
        for design, indices in by_design.items():
            spatial[indices] = _field(seed, design, xy[indices], length)
        value = local * sigma[:, :2] / (1e6 * np.sqrt(2 * sizes.prod(axis=1, keepdims=True)))
        value[:, 0] -= sigma[:, 2] * value[:, 1]
        field = spatial * sigma[:, 3:]
        field[:, 0] = (field[:, 0] + drift) * np.where(family == 1, -1., 1.)
        value += field
        value[:, 0] += np.array([cards[name][1] for name in FAMILIES])[family]
        value[:, 1] = np.exp(value[:, 1])
    if not np.isfinite(value).all() or np.any(value[:, 1] <= 0):
        raise ValueError('MC draw outside the numeric range')
    return rows, [Draw(v, u) for v, u in value.tolist()], cards


def draw_devices(devices, corner, seed, parameters=None, *, wafer_origin_mm=None):
    """Return signed delvto and positive mulu0 keyed by canonical UUID hex and copy_k."""
    rows, draws, _ = _sample(devices, corner, seed, parameters, wafer_origin_mm)
    return {row[0]: draw for row, draw in zip(rows, draws)}


def _mos_name(key):
    return '_zmc_' + _digest(*key)[:16].hex()


def mos_line(name, nodes, model, w, l, draw, *, multiplier=1):
    return (f'M{name} {" ".join(nodes)} {model} w={w:.17g} l={l:.17g} m={multiplier} '
            f'delvto={draw.delvto:.17g} mulu0={draw.mulu0:.17g}')


def _sentinels(shifts, nonce):
    # A 50–150 mV project test stimulus moves the on-current measurably.
    poison = .05 + .1 * (int(nonce[:13], 16) * 2**-52)
    elements = ['V_zmc_gate _zmc_gate 0 0', 'E_zmc_pg _zmc_pg 0 _zmc_gate 0 -1',
                '* ECF reference nMOS and pMOS, followed by the PoisonCanary multiplier pair']
    for label, index, extra, multiplier in (
        ('n', 0, 0., 1), ('p', 1, 0., 1), ('one', 0, poison, 1), ('four', 0, poison, 4),
    ):
        drain = f'_zmc_{label}'
        gate = '_zmc_pg' if index else '_zmc_gate'
        elements.extend((f'V{drain} {drain} 0 {-.6 if index else .6}',
                         mos_line(drain, (drain, gate, '0', '0'), FAMILIES[index], 400e-9, 50e-9,
                                  Draw(shifts[index] + extra, 1.), multiplier=multiplier)))
    return '\n'.join(elements), shifts[0] + poison


def _deck(body, commands):
    return '\n'.join(('ZPDK45 external simulation', body, '.control', 'set numdgt=17',
                      'set wr_singlescale', 'set wr_vecnames', *commands, 'version',
                      'echo ZPDK45_BATCH_COMPLETE', '.endc', '.end', ''))


@dataclass(frozen=True)
class Deck:
    text: str
    reference: str
    nonce: str
    sweep: tuple
    vectors: tuple
    poison: float

    @property
    def echoes(self):
        return tuple(f'ZMC {self.nonce} {index} {voltage:.17g}'
                     for index, voltage in enumerate(self.sweep))


def build_deck(devices, corner, seed, parameters=None, *, terminals, circuit='', wafer_origin_mm=None,
               sweep=(.25, .5, .75, 1.), sweep_node=None, save=()):
    """Insert table MOS instances into a SPICE body (no title or .end).

    Each row represents one MOS instance. terminals maps the identity tuple
    (design_uuid, device_uuid, copy_k) to four nodes in D,G,S,B order.
    sweep specifies sentinel gate biases in V. If sweep_node is supplied it
    receives the same bias relative to ground. save lists additional SPICE
    vectors returned at each DC point in precisely that order.
    """
    rows, draws, cards = _sample(devices, corner, seed, parameters, wafer_origin_mm)
    circuit_body(circuit, monte_carlo=True)
    connections = {_key(*identity): nodes for identity, nodes in terminals.items()}
    if len(connections) != len(terminals) or connections.keys() != {row[0] for row in rows}:
        raise ValueError('Terminal table must contain exactly the MC device identities')
    elements = []
    names = set()
    for (key, family, w, l, *_), draw in zip(rows, draws):
        nodes = connections[key]
        if (isinstance(nodes, str) or len(nodes) != 4
                or any(not NODE.fullmatch(node) or '_zmc_' in node.lower() for node in nodes)):
            raise ValueError('Expected four unreserved SPICE terminal nodes')
        name = _mos_name(key)
        if name in names:
            raise ValueError('MC device name collision')
        names.add(name)
        elements.append(mos_line(name, nodes, FAMILIES[family], float(w), float(l), draw))
    sweep = tuple(number(v) for v in sweep)
    ordered = sorted(sweep)
    if (len(ordered) < 2 or not .75 <= ordered[-1] <= 1
            or any(b - a <= 8 * math.ulp(b) for a, b in zip(ordered, ordered[1:]))):
        raise ValueError('Expected distinct DC biases in [0, 1] V including an on-current point')
    nonce = secrets.token_hex(16)
    sentinel, poison = _sentinels([shift for _, shift in cards.values()], nonce)
    preamble = '\n'.join(('.options wnflag=1 klu', '.temp 27', *(card for card, _ in cards.values()), sentinel))
    if sweep_node is not None:
        if (not isinstance(sweep_node, str) or not NODE.fullmatch(sweep_node)
                or '_zmc_' in sweep_node.lower() or sweep_node == '0'):
            raise ValueError('Invalid or reserved DUT sweep node')
        elements.append(f'E_zmc_dut {sweep_node} 0 _zmc_gate 0 1')
    vectors = probes((*VECTORS, *save))
    # Independent operating points keep each bias invariant to later sweep points.

    def commands(columns):
        signals = ' '.join(f'"{c}"' if c[0] != '@' and ('[' in c or ']' in c) else c for c in columns)
        yield f'save v(_zmc_gate) {signals}'
        for index, voltage in enumerate(sweep):
            yield f'alter V_zmc_gate {voltage:.17g}'
            yield 'op'
            yield 'setscale v(_zmc_gate)'
            yield f'wrdata dc{index}.dat ' + signals
            yield f'echo ZMC {nonce} {index} {voltage:.17g}'

    return Deck(_deck('\n'.join((preamble, *elements, circuit)), commands(vectors)),
                _deck(preamble, commands(VECTORS)), nonce, sweep, vectors, poison)


def _outside_tables(log):
    """Drop only finite numeric rows of ngspice's titled Node/Voltage tables, which echo user node names."""
    lines, table = log.splitlines(), False
    for index, line in enumerate(lines):
        row = re.fullmatch(r'(\S+)\s+([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)', line, re.I)
        if (table and row and math.isfinite(float(row[2]))
                and not (row[1][-1] == ':' and BAD_LOG.fullmatch(row[1][:-1]))):
            continue
        table = (index >= 4 and line.split() == ['----', '-------'] and lines[index - 1].split() == ['Node', 'Voltage']
                 and not lines[index - 2].strip() and set(lines[index - 3].strip()) == {'-'}
                 and lines[index - 4].strip() in SOLUTION_TITLES)
        yield line


def check_log(returncode, log):
    scanned = '\n'.join(_outside_tables(log))
    match = BAD_LOG.search(scanned)
    if returncode or match or 'Using KLU as Direct Linear Solver' not in log:
        line = next((line for line in scanned.splitlines() if BAD_LOG.search(line)), '')
        raise ValueError(f'ngspice rejected (exit {returncode}) {line}')
    if (not re.search(r'^\*\* ngspice-44\.2 :', log, re.M)
            or log.splitlines().count('ZPDK45_BATCH_COMPLETE') != 1):
        raise ValueError('Missing ngspice-44.2 completion')


def check_module(name, data):
    if (name not in PD_MODULES or not isinstance(data, bytes) or not data.startswith(b'\x7fELF')
            or PD_MODULES[name] + b'\x00' not in data
            or b'table2d\x00' in data.lower() or b'table3d\x00' in data.lower()):
        raise ValueError(f'Refusing invalid or non-PD XSPICE module {name!r}')


def spice_output(spice, text, read, *, modules=(), libraries=()):
    """Run a batch without user initialization and read only this run's outputs."""
    with TemporaryDirectory(prefix='zpdk45-spice-') as name:
        work = Path(name)
        (work / 'payload.cir').write_text(text)
        for index, library in enumerate(libraries):
            (work / LIBRARY_NAME.format(index)).write_text(library, encoding='utf-8')
        filename = 'payload.cir'
        if modules:
            if len(modules) != len(PD_MODULES) or {module for module, _ in modules} != PD_MODULES.keys():
                raise ValueError('Expected exactly the five PD XSPICE modules')
            filename = 'driver.cir'
            for module, content in modules:
                check_module(module, content)
                (work / module).write_bytes(content)
            body, controls = text.split('\n.control\n', 1)
            (work / 'payload.cir').write_text(body + '\n.end\n')
            commands = [f'codemodel ./{module}' for module, _ in modules]
            # Exit via batch mode. Explicit quit can crash during XSPICE
            # teardown in ngspice 44.2.
            (work / filename).write_text('\n'.join(('ZPDK45 XSPICE driver', '.control',
                                                   *commands, 'source payload.cir', controls)))
        executable = str(spice)
        if os.sep in executable:
            executable = str(Path(executable).absolute())
        elif prefix := os.environ.get('TOOLS_PREFIX'):
            pinned = Path(prefix) / 'bin' / executable
            if pinned.is_file():
                executable = str(pinned.absolute())
        try:
            result = subprocess.run([executable, '-n', '-Dno_spinit', '-b', filename], cwd=work,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    env={**os.environ, 'LC_ALL': 'C', 'TMPDIR': name,
                                         'OMP_NUM_THREADS': '1', 'OMP_THREAD_LIMIT': '1'}, timeout=120)
            log = result.stdout + '\n' + result.stderr
            check_log(result.returncode, log)
            return read(work, log)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(f'ngspice did not yield complete results: {error}') from error


def read_table(path, axis, vectors):
    with path.open() as stream:
        if stream.readline().replace('"', '').split() != [axis, *vectors]:
            raise ValueError('Missing or unexpected ngspice columns')
        rows = [line.split() for line in stream]
    if not rows or any(len(row) != 1 + len(vectors) for row in rows):
        raise ValueError('Incomplete ngspice rows')
    data = np.asarray(rows, dtype=float)
    if not np.isfinite(data).all():
        raise ValueError('Nonfinite ngspice data')
    return data


def _check_sweep(deck, data):
    biases = np.asarray(deck.sweep)
    # Ngspice can round decimal alter arguments differently from Python.
    if (data.shape != (len(biases), len(deck.vectors) + 1)
            or not np.isfinite(data).all()
            or np.any(abs(data[:, 0] - biases) > 4 * np.spacing(biases))):
        raise ValueError('Wrong MC sweep size, values, or order')
    return data[:, 1:]


def _check_canary(currents, shift):
    gate_on = int(np.argmax(abs(currents[:, 0])))
    if (not np.allclose(currents[:, 4:6], shift, rtol=0, atol=1e-12)
            or abs(currents[gate_on, 2]) < 1e-9
            or not np.allclose(currents[:, 3], 4 * currents[:, 2], rtol=1e-9, atol=1e-15)):
        raise ValueError('PoisonCanary threshold or multiplier mismatch')


def verify_run(deck, returncode, log, data, reference):
    """Require independent pristine reference currents and the exact run-specific echoes."""
    check_log(returncode, log)
    if tuple(line for line in log.splitlines() if line.startswith('ZMC ')) != deck.echoes:
        raise ValueError('PoisonCanary nonce or sweep echo mismatch')
    values = _check_sweep(deck, data)
    _check_canary(values, deck.poison)
    if reference.shape != (len(deck.sweep), 4) or not np.isfinite(reference).all():
        raise ValueError('Missing reference fingerprint')
    if not np.allclose(values[:, :2], reference[:, :2], rtol=1e-8, atol=1e-15):
        raise ValueError('ECF nMOS/pMOS DC fingerprint mismatch')
    if not np.allclose(values[:, 2:4], reference[:, 2:4], rtol=1e-8, atol=1e-15):
        raise ValueError('PoisonCanary nonce current mismatch')
    return data


def run(deck, *, spice='ngspice'):
    def read(columns):
        def receive(work, log):
            points = [read_table(work / f'dc{index}.dat', '_zmc_gate', columns)
                      for index in range(len(deck.sweep))]
            if any(len(point) != 1 for point in points):
                raise ValueError('Expected one operating point per sweep tag')
            return log, np.concatenate(points)
        return receive

    ref_log, ref = spice_output(spice, deck.reference, read(VECTORS))
    nominal = replace(deck, vectors=VECTORS)
    if tuple(line for line in ref_log.splitlines() if line.startswith('ZMC ')) != nominal.echoes:
        raise ValueError('Reference sweep echo mismatch')
    currents = _check_sweep(nominal, ref)
    _check_canary(currents, deck.poison)
    if (np.min(currents[:, 0]) > -1e-9 or np.max(currents[:, 1]) < 1e-9
            or np.max(currents[:, 2] - currents[:, 0]) < 1e-9):
        raise ValueError('Reference fingerprint or canary has no on-current contrast')
    log, actual = spice_output(spice, deck.text, read(deck.vectors))
    return verify_run(deck, 0, log, actual, currents[:, :4])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('spec', type=Path, help='JSON arguments to build_deck (terminal rows end in D G S B)')
    parser.add_argument('--spice', default='ngspice')
    args = parser.parse_args(argv)
    try:
        spec = read_json(args.spec)
        terminals = spec.pop('terminals')
        spec['terminals'] = {tuple(row[:3]): row[3:] for row in terminals}
        if len(spec['terminals']) != len(terminals):
            raise ValueError('Duplicate terminal row')
        deck = build_deck(**spec)
        result = run(deck, spice=args.spice)
        print(json.dumps({'nonce': deck.nonce, 'columns': ['bias', *deck.vectors],
                          'samples': result.tolist()}, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
