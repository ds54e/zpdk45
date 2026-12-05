# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Insert and read an isolated electrical check of the selected core conditions."""
from dataclasses import dataclass
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import mkdtemp

from checks.common import ROOT, single_thread_env
from checks.models import libraries
from examples.analog.schematic import CORNERS
from models.corner.loader import amplitudes, offsets
from models.passive.generate import REFERENCE_C, RES_CORNERS, TC1, TC2


# Biases and comparison bands from docs/decisions.md, Predictive core check.
SUPPLY_V = 1.0
CURRENT_ABS_A = 1e-18
CURRENT_REL = 1e-6
TEMPERATURE_ABS_C = 1e-6
MOS_PARAMS = {'w': 1e-6, 'l': 200e-9, 'nf': 1, 'm': 1, 'as': 0, 'ad': 0, 'ps': 0, 'pd': 0}
RESISTOR_PARAMS = dict(W=100, L=500)

PROBE_PREFIX = 'zpdk45_condition_'
RESERVED = re.compile(rf'\b[a-z]?{PROBE_PREFIX}\w*', re.I)
READBACK = 'conditions.dat'
COLUMNS = tuple(PROBE_PREFIX + name for name in (
    'temperature_c', 'n_current_a', 'p_current_a', 'resistor_current_a'))
DECIMAL = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')
REDEFINITION = re.compile(r'\bredefin(?:e[ds]?|ition|ing)\b|\b(?:model|subckt) .*already defined', re.I)
ANALYSIS_ERROR = re.compile(
    r'singular matrix|timestep too small|doanalyses:|dc solution failed|'
    r'no convergence|not converg|convergence fail|failed to converge|'
    r'(?:gmin|source) step(?:ping)? failed|'
    r'no simulations? run|no data (?:saved|available)|(?:analysis|simulation) (?:failed|interrupted)|'
    r'no such (?:analysis|command|model|vector)|not available or has zero length', re.I)


class ReadbackError(ValueError):
    """The invocation or its operating-point output failed validation."""

    def __init__(self, code, detail=''):
        self.code = code
        super().__init__(f'{code}: {detail}' if detail else code)


@dataclass(frozen=True)
class Reading:
    temperature_c: float
    n_current_a: float
    p_current_a: float
    resistor_current_a: float

    @property
    def currents(self):
        return self.n_current_a, self.p_current_a

    @property
    def resistance_ohm(self):
        if self.resistor_current_a >= 0:
            return None
        resistance = -SUPPLY_V / self.resistor_current_a
        return resistance if math.isfinite(resistance) else None


@dataclass(frozen=True)
class Evaluation:
    matched_corners: tuple[str, ...]
    mismatched_polarities: tuple[str, ...]
    diagnostics: tuple[str, ...]


@dataclass(frozen=True)
class Invocation:
    returncode: int
    log: str
    directory: Path


def insert_probes(deck):
    """Insert top-level probe elements after the title of a selected deck.

    Keep the caller's circuit and analyses. Call `readback_commands()` within
    its control block, before any quit, to capture the isolated operating point.
    """
    title, newline, body = deck.partition('\n')
    if not newline or not title.strip():
        raise ValueError('EXPECTED_DECK_TITLE')
    for line in body.splitlines():
        card = line.lstrip()
        if card.startswith('*') and not card.startswith('*#'):
            continue
        if match := RESERVED.search(card):
            raise ValueError(f'RESERVED_PROBE_NAME: {match[0]}')

    params = ' '.join(f'{k}={v:g}' for k, v in MOS_PARAMS.items())
    resistor = ' '.join(f'{k}={v}' for k, v in RESISTOR_PARAMS.items())
    cards = []
    for polarity, sign in (('n', 1), ('p', -1)):
        node = PROBE_PREFIX + polarity
        cards.extend((f'V{node}_d {node}_d 0 {sign * SUPPLY_V / 2:g}',
                      f'V{node}_g {node}_g 0 {sign * SUPPLY_V:g}',
                      f'X{node} {node}_d {node}_g 0 0 {polarity}fet_core_x {params}'))
    cards.extend((f'B{PROBE_PREFIX}thermometer {PROBE_PREFIX}temp 0 V=temper',
                  f'V{PROBE_PREFIX}resistor {PROBE_PREFIX}res 0 {SUPPLY_V:g}',
                  f'X{PROBE_PREFIX}resistor {PROBE_PREFIX}res 0 res_poly {resistor}'))
    return '\n'.join((title, *cards, body))


def _op_commands(columns, expressions):
    assignments = [f'let {name} = {value}' for name, value in zip(columns, expressions, strict=True)]
    # wrdata always writes a scale. Use the first measurement as that column.
    return ('op', 'set numdgt=17', 'set wr_vecnames', 'set wr_singlescale',
            'unset appendwrite', *assignments, f'setscale {columns[0]}',
            ' '.join(('wrdata', READBACK, *columns[1:])))


def readback_commands():
    """Write the four named measurements from a new operating-point plot.

    Later commands inherit that plot with the thermometer as its scale,
    numdgt=17, wr_vecnames and wr_singlescale set, and appendwrite unset.
    """
    return _op_commands(COLUMNS, (f'v({PROBE_PREFIX}temp)', f'i(v{PROBE_PREFIX}n_d)',
                                  f'i(v{PROBE_PREFIX}p_d)', f'i(v{PROBE_PREFIX}resistor)'))


def with_operating_point(deck, commands):
    """Add a control block to a deck ending with a bare .end card."""
    body, end = deck.rstrip().rsplit('\n', 1)
    if end.strip().lower() != '.end':
        raise ValueError('EXPECTED_DECK_END')
    return '\n'.join((body, '.control', *commands, 'quit', '.endc', '.end', ''))


def pinned_ngspice():
    """Resolve and verify the simulator from the project's tool prefix."""
    prefix = os.environ.get('TOOLS_PREFIX')
    if not prefix:
        raise RuntimeError('TOOLS_PREFIX is not set')
    executable = Path(prefix).resolve() / 'bin/ngspice'
    pins = json.loads((ROOT / 'env/tools.lock.json').read_text())['inputs']
    pin = next(item['version'] for item in pins if item['name'] == 'ngspice')
    version = subprocess.run([executable, '--version'], check=True, capture_output=True, text=True)
    match = re.search(r'\bngspice-([\d.]+)\b', version.stdout)
    if not match or match[1] != pin:
        raise RuntimeError('pinned ngspice is required')
    return executable, pin


def simulate(executable, work, label, deck):
    """Run one deck in a fresh directory under the caller's build directory."""
    directory = Path(mkdtemp(prefix=label+'-', dir=Path(work).resolve()))
    payload = directory / 'circuit.cir'
    payload.write_text(deck, encoding='utf-8')
    log = directory / 'ngspice.log'
    try:
        process = subprocess.run([executable, '-n', '-Dno_spinit', '-b', payload.name],
                                 cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, text=True, timeout=300,
                                 env=single_thread_env(extra={'TMPDIR': str(directory), 'LC_ALL': 'C'}))
    except subprocess.TimeoutExpired as exc:
        log.write_bytes(exc.stdout or b'')
        raise ReadbackError('SIMULATOR_TIMEOUT', label) from exc
    log.write_text(process.stdout)
    return Invocation(process.returncode, process.stdout, directory)


def require_success(returncode, log):
    """Reject pinned ngspice diagnostics even when the process exits zero."""
    lines = [line.strip() for line in log.splitlines() if not line.startswith('Circuit:')]
    for code, patterns in (
        ('SIMULATOR_REDEFINITION', (REDEFINITION,)),
        ('SIMULATOR_ERROR', (libraries.REFUSAL, libraries.ERROR, ANALYSIS_ERROR)),
    ):
        for line in lines:
            if any(pattern.search(line) for pattern in patterns):
                raise ReadbackError(code, line)
    if returncode != 0:
        raise ReadbackError('SIMULATOR_EXIT', str(returncode))


def read_operating_point(text, columns=COLUMNS):
    """Read exactly one finite row beneath the fixed ordered column names."""
    lines = text.splitlines()
    if len(lines) != 2:
        raise ReadbackError('READBACK_ROW_COUNT')
    if tuple(lines[0].split()) != columns:
        raise ReadbackError('READBACK_COLUMNS')
    fields = lines[1].split()
    if len(fields) != len(columns):
        raise ReadbackError('READBACK_COLUMN_COUNT')
    try:
        values = tuple(float(field) for field in fields)
    except ValueError:
        raise ReadbackError('READBACK_NUMBER') from None
    if not all(map(math.isfinite, values)):
        raise ReadbackError('READBACK_NONFINITE')
    if not all(DECIMAL.fullmatch(field) for field in fields):
        raise ReadbackError('READBACK_NUMBER')
    return values


def _read_invocation(invocation, columns):
    require_success(invocation.returncode, invocation.log)
    try:
        text = (invocation.directory / READBACK).read_text(encoding='ascii')
    except FileNotFoundError:
        raise ReadbackError('READBACK_MISSING') from None
    except UnicodeDecodeError:
        raise ReadbackError('READBACK_ENCODING') from None
    return read_operating_point(text, columns)


def read_probe(invocation):
    """Read the guarded-probe measurements from the invocation's fresh directory."""
    return Reading(*_read_invocation(invocation, COLUMNS))


def reference_shifts(root=ROOT):
    """Get signed DELVTO values independently of the selected wrapper libraries."""
    magnitudes = offsets(amplitudes(root))
    shifts = {'tt': (0.0, 0.0)}
    for corner in CORNERS:
        if corner == 'tt':
            continue
        shifts[corner] = tuple(float(magnitudes[p]) * (-1 if letter == 'f' else 1) * sign
                               for p, letter, sign in zip('np', corner, (1, -1), strict=True))
    return shifts


def reference_current(executable, work, kit, point, polarity, shift):
    """Use the existing direct-device DELVTO reference deck at the selected temperature."""
    libdir = Path(kit).resolve() / 'libs.tech/ngspice'
    library = libdir / 'zpdk45.lib'
    if (not library.is_file() or not library.resolve().is_relative_to(libdir)
            or not str(library).isprintable() or any(c in str(library) for c in "\"'\\;$")):
        raise ValueError('INVALID_DIRECT_REFERENCE_LIBRARY')
    name = f'reference-{point.corner}-{point.temperature_c}-{polarity}'
    case = libraries.Case(name, library, 'tt', polarity+'fet_core',
                          dict(MOS_PARAMS, delvto=shift), temperature=point.temperature_c)
    columns = (PROBE_PREFIX+'reference_scale', PROBE_PREFIX+'reference_current_a')
    commands = _op_commands(columns, ('v(d)', 'i(vd)'))
    invocation = simulate(executable, work, name, with_operating_point(libraries.deck(case), commands))
    _, current_a = _read_invocation(invocation, columns)
    return current_a


def expected_resistance(data, temperature_c):
    """Compute the typical resistor value using the passive generator inputs."""
    dt = temperature_c - REFERENCE_C
    return data.resistance(**RESISTOR_PARAMS) * RES_CORNERS['typ'] * (1 + TC1*dt + TC2*dt**2)


def _interval(current):
    band = max(CURRENT_ABS_A, CURRENT_REL * abs(current))
    return current - band, current + band


def reference_intervals(references):
    """Require a complete, pairwise distinguishable set at one temperature."""
    if references.keys() != set(CORNERS):
        raise ValueError('INCOMPLETE_CORNER_REFERENCES')
    intervals = {}
    for corner, currents in references.items():
        if len(currents) != 2 or not all(map(math.isfinite, currents)):
            raise ValueError(f'INVALID_CORNER_REFERENCE: {corner}')
        intervals[corner] = tuple(map(_interval, currents))
    for (left, a), (right, b) in combinations(intervals.items(), 2):
        if all(max(lo_a, lo_b) <= min(hi_a, hi_b) for (lo_a, hi_a), (lo_b, hi_b) in zip(a, b)):
            raise ValueError(f'AMBIGUOUS_CORNER_REFERENCES: {left}, {right}')
    return intervals


def evaluate(point, reading, references, resistance_ohm):
    """Score an invocation against all references at its requested temperature."""
    intervals = reference_intervals(references)
    if not all(map(math.isfinite, (*reading.currents, reading.temperature_c, reading.resistor_current_a))):
        raise ValueError('NONFINITE_PROBE_READING')
    if not math.isfinite(resistance_ohm) or resistance_ohm <= 0:
        raise ValueError('INVALID_RESISTOR_REFERENCE')

    outside = {corner: tuple(p for p, current, (lo, hi) in zip('np', reading.currents, bounds)
                             if not lo <= current <= hi)
               for corner, bounds in intervals.items()}
    matches = tuple(corner for corner in CORNERS if not outside[corner])
    diagnostics = []
    if matches != (point.corner,):
        diagnostics.append('MOS_CORNER_MISMATCH')
    if abs(reading.temperature_c - point.temperature_c) > TEMPERATURE_ABS_C:
        diagnostics.append('TEMPERATURE_MISMATCH')
    resistance = reading.resistance_ohm
    if resistance is None or abs(resistance / resistance_ohm - 1) > libraries.R_TOL:
        diagnostics.append('RESISTOR_MISMATCH')
    return Evaluation(matches, outside[point.corner], tuple(diagnostics))
