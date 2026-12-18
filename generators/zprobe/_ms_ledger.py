# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Own each parasitic by physical shape, terminals and kind, never by name.

An edge is (physical_shape_digest, terminals, parasitic_kind, value_si). The ledger passes only if every extracted edge
was add()ed once with its value and the assembled SPICE block holds each returned line exactly once and no other element.
"""
from env.python_requirement import require_python

require_python()

from collections import Counter
from hashlib import sha256
from math import isfinite
import re
import sys

from tools.strict_io import canonical_json


class LedgerError(ValueError):
    """The assembled netlist does not own the extracted parasitics exactly once."""
    status = 1

    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report


def _node(name):
    """SPICE node names ignore case, and gnd is node 0."""
    if type(name) is not str or not re.fullmatch(r'[A-Za-z0-9_]+', name):
        raise LedgerError(f'invalid terminal {name!r}')
    return '0' if name.lower() == 'gnd' else name.lower()


def _validated_edge(edge):
    """Validate and materialize an edge, preserving its SPICE terminal spelling and order."""
    try:
        digest, terminals, kind, value = edge
        if not isinstance(terminals, (tuple, list)) or len(terminals) != 2:
            raise LedgerError('parasitic terminals must be a tuple or list of two nodes')
        first, second = terminals
    except LedgerError:
        raise
    except (TypeError, ValueError) as exc:
        raise LedgerError(f'malformed parasitic edge {edge!r}') from exc
    nodes = _node(first), _node(second)
    if type(digest) is not str or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise LedgerError(f'invalid physical shape digest {digest!r}')
    if type(kind) is not str or not re.fullmatch(r'(?:[a-z]+_)*(?:capacitance|resistance)', kind):
        raise LedgerError(f'unknown parasitic kind {kind!r}')
    if nodes[0] == nodes[1]:
        raise LedgerError(f'parasitic edge shorts node {first} to itself')
    if type(value) not in (int, float):
        raise LedgerError(f'invalid parasitic value {value!r}')
    # Conversion can round a larger integer down to the largest finite float.
    if type(value) is int and abs(value) > int(sys.float_info.max):
        raise LedgerError('invalid parasitic value outside the finite float range')
    numeric_value = float(value)
    if not isfinite(numeric_value) or numeric_value <= 0:
        raise LedgerError(f'invalid parasitic value {value!r}')
    return digest, (first, second), kind, numeric_value


def _key(digest, terminals, kind):
    return digest, tuple(sorted(map(_node, terminals))), kind


def _checked(edge):
    """Return the physical key and value used by the ownership audit."""
    digest, terminals, kind, value = _validated_edge(edge)
    return _key(digest, terminals, kind), value


def _describe(key):
    return f'{key[2]} between {" and ".join(key[1])} on shape {key[0][:12]}'


class ParasiticOwnershipLedger:
    def __init__(self):
        self.edges = {}  # key -> (element name, value, emitted line)
        self.names = set()
        self.refused = []  # (is a double count, diagnostic); never forgotten

    def add(self, name, edge):
        """Stamp one element and return its SPICE line, or refuse it."""
        digest, terminals, kind, value = _validated_edge(edge)
        prefix = 'C' if kind.endswith('capacitance') else 'R'
        if type(name) is not str or not re.fullmatch(f'(?i:{prefix})[A-Za-z0-9_]*', name):
            raise LedgerError(f'invalid element name {name!r} for {kind}')
        key = _key(digest, terminals, kind)
        if key in self.edges:
            message = f'double-counted parasitic edge: {name} repeats {self.edges[key][0]} ({_describe(key)})'
            self.refused.append((True, message))
            raise LedgerError(message)
        name_key = name.lower()
        if name_key in self.names:
            raise LedgerError(f'duplicate element name {name}')
        line = f'{name} {terminals[0]} {terminals[1]} {value:.17g}'
        self.names.add(name_key)
        self.edges[key] = name, value, line
        return line

    def verify_completeness(self, extracted_edges, block):
        """Return the one-line JSON ledger or raise LedgerError. `block`: add()'s lines, blanks, bare `*` and `* ` ASCII comments."""
        if type(block) is not str:
            raise LedgerError('the assembled parasitic block must be text')
        emitted = Counter(line.strip(' \t\r') for line in block.split('\n'))  # splitlines() would also split at a form feed
        owned = {line for _, _, line in self.edges.values()}
        expected, repeated, diagnostics = {}, 0, [message for _, message in self.refused]
        for key, value in map(_checked, extracted_edges):
            if key in expected:
                repeated += 1
                diagnostics.append(f'double-counted in the extraction: {_describe(key)}')
            expected[key] = value
        diagnostics += [] if expected else ['no extracted edges to verify']
        missing = [k for k, value in expected.items() if k not in self.edges or self.edges[k][1] != value or not emitted[self.edges[k][2]]]
        diagnostics += [f'missing parasitic edge or changed value: {_describe(key)}' for key in missing]
        diagnostics += [f'unextracted edge stamped as {self.edges[k][0]}: {_describe(k)}' for k in self.edges.keys() - expected.keys()]
        for line, count in emitted.items():
            if line in owned and count > 1:
                repeated += count - 1
                diagnostics.append(f'double-counted in the assembled block: {line}')
            elif line not in owned and not re.fullmatch(r'(?:\*(?: [ -~]*)?)?', line):  # ngspice runs `*#`, and `*` CR `#`
                diagnostics.append(f'unowned line in the assembled block: {line!r}')
        records = sorted((*key, value) for key, (_, value, _) in self.edges.items())
        report = canonical_json(dict(
            schema_version=1, verdict='fail' if diagnostics else 'pass', limit_ids=[], edge_count=len(records), missing_edges=len(missing),
            double_counted_edges=repeated + sum(d for d, _ in self.refused), sha256=sha256(canonical_json(records)).hexdigest()))
        if diagnostics:
            raise LedgerError('; '.join(diagnostics), report)
        return report
