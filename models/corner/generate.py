# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Deterministic global Vth corners; no fit; project tt parameters copied mechanically."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from decimal import Decimal
import json
import re
from models.fit.junction_geometry import instance_terms, DEFAULTS, PARAMETERS, geometry_guard

from models.corner.loader import (CARD_SHA256, CORNERS, amplitudes, contracts, offsets,
                                  sha256, tt_section, wrapper_grid, embedded_model)


ROOT = Path(__file__).resolve().parents[2]
_INSTANCE_ARGUMENT = re.compile(
    r'(?<![^\s,(\0])(?:params:\s*)?(?P<key>[^\s,()=\0]+)\s*=(?!=)',
    re.IGNORECASE)


def _instance_cards(netlist):
    """Join ngspice cards; yield (masked card, raw texts of the masked values).

    Quoted and braced values are masked with NUL for key parsing; the raw
    text of the n-th NUL is `spans[n]`.
    """
    card = []
    spans = []
    span = None
    quote = None
    depth = 0
    continued = False
    for raw in netlist.splitlines():
        line = raw.strip()
        if not line:
            continue
        leading = line.startswith('+')
        joins = continued or leading
        # A '*' that continues a `\\` line is a multiplication, not a comment.
        star_comment = line.startswith('*') and not continued
        # ngspice excludes '*' and '$' comment lines from its suffix check.
        continued = not (star_comment or line.startswith('$')) and line.endswith('\\\\')
        if continued:
            line = line[:-2]
        if star_comment or line.startswith((';', '//', '$')):
            continue
        if joins:
            if not card:
                raise ValueError('ORPHAN_CONTINUATION')
            card.append(' ')
            if span is not None:
                span.append(' ')
            if leading:
                line = line[1:]
        else:
            if card:
                yield ''.join(card), [''.join(part) for part in spans]
            card, spans, span, quote, depth = [], [], None, None, 0

        escaped = False
        for i, char in enumerate(line):
            if quote is not None:
                span.append(char)
                if escaped:
                    escaped = False
                elif char == '\\':
                    escaped = True
                elif char == quote:
                    quote = None
                    if not depth:
                        span = None
            elif (char == ';' or line.startswith('//', i)
                  or char == '$' and (i == 0 or line[i - 1].isspace())):
                break
            elif char in ('"', "'"):
                quote = char
                if not depth:
                    card.append('\0')
                    span = []
                    spans.append(span)
                span.append(char)
            elif char == '{':
                if not depth:
                    card.append('\0')
                    span = []
                    spans.append(span)
                span.append(char)
                depth += 1
            elif char == '}' and depth:
                depth -= 1
                span.append(char)
                if not depth:
                    span = None
            elif depth:
                span.append(char)
            else:
                card.append(char)
    if card:
        yield ''.join(card), [''.join(part) for part in spans]


def _referenced_names(expression):
    """Lower-case parameter names referenced by an expression (not functions).

    One pass: numbers (with scale suffixes such as 100m, 1e-6) are consumed
    first so that their letters are never read as identifiers. A name is a
    contiguous run of letters, digits, `_`, `[` and `]`, as in ngspice: the
    brackets do not group across spaces or operators, so `w[0]m` is one
    caller parameter, while `a[0 * w / b]` names `a[0`, `w` and `b]`.
    """
    names = set()
    i, n = 0, len(expression)
    while i < n:
        char = expression[i]
        if char.isdigit() or char == '.' and i + 1 < n and expression[i + 1].isdigit():
            i += 1
            while i < n and (expression[i].isalnum() or expression[i] in '_.'):
                i += 1
        elif char.isascii() and (char.isalpha() or char in '_[]'):
            start = i
            while i < n and expression[i].isascii() and (expression[i].isalnum() or expression[i] in '_[]'):
                i += 1
            if not expression[i:].lstrip().startswith('('):
                names.add(expression[start:i].lower())
        else:
            i += 1
    return names


def check_wrapper_instance_params(netlist, *, root=ROOT, kit_version=(6, 0)):
    """Raise ValueError for undeclared keys, and for values that name another
    formal of the same wrapper, on the kit's guarded X instances.

    ngspice binds the formals one after another, so a caller expression such
    as `l={w/10}` next to `w={2*w}` reads the wrapper's `w`, not the caller's.

    Check the supplied text, including continuation lines. Pass included
    netlist text separately if it also needs checking.
    """
    if kit_version < (6, 0):
        return
    from models.passive.generate import DEVICES

    devices = Path(root) / 'devices'
    allowed = {}
    for name in (*DEVICES, 'var_nmos'):
        contract = json.loads((devices / f'{name}.json').read_text())
        allowed[name] = {key.lower() for key in contract['parameters']}
    for polarity in 'np':
        core = f'{polarity}fet_core'
        thkox = f'{polarity}fet_thkox'
        bulk = json.loads((devices / f'{core}.json').read_text())
        io = json.loads((devices / 'thkox' / f'{thkox}.json').read_text())
        keys = {key.lower() for key in bulk['parameters']} | set(PARAMETERS)
        allowed[f'{core}_x'] = allowed[f'{polarity}fet_hvt_x'] = keys
        allowed[io['spice_wrapper'].lower()] = {key.lower() for key in io['parameters']}

    for line, spans in _instance_cards(netlist):
        if not line.lower().startswith('x'):
            continue
        arguments = list(_INSTANCE_ARGUMENT.finditer(line))
        if not arguments:
            continue
        words = re.split(r'[\s(),]+', line[:arguments[0].start()].strip(' \t(),'))
        if len(words) < 2:
            continue
        instance, wrapper = words[0], words[-1]
        keys = allowed.get(wrapper.lower())
        if keys is not None:
            for match in arguments:
                key = match['key']
                if key.lower() not in keys:
                    raise ValueError(f'{instance} ({wrapper}): unknown parameter {key}')
            for n, match in enumerate(arguments):
                end = arguments[n + 1].start() if n + 1 < len(arguments) else len(line)
                first = line.count('\0', 0, match.end())
                value = line[match.end():end]
                for part in spans[first:first + value.count('\0')]:
                    value = value.replace('\0', part, 1)
                key = match['key']
                for ref in sorted(_referenced_names(value) & (keys - {key.lower()})):
                    raise ValueError(
                        f'{instance} ({wrapper}): parameter {key} expression shadows wrapper formal {ref}')


def number(value):
    value = Decimal(str(value))
    return "0" if value == 0 else str(value)


def wrapper(contract, grid, delvto, base=None, root=ROOT, *, kit_version=None):
    params = contract["parameters"]
    if contract["width_semantics"] != "per_finger":
        raise ValueError("per-finger contract required")
    bounds = {key.lower(): (Decimal(str(value["min"])), Decimal(str(value["max"])))
              for key, value in params.items()}
    for key in ("w", "l"):
        bounds[key] = tuple(v * Decimal("1e-9") for v in bounds[key])
    model = contract["spice_model"]
    w, l = (-1, -1) if kit_version is not None and kit_version >= (6, 0) else (bounds['w'][0], bounds['l'][0])
    lines = [f".subckt {model}_x d g s b w={w} l={l} nf={bounds['nf'][0]} m={bounds['m'][0]}"]
    lines[0] += ' '+DEFAULTS
    lines.append('.param nf_count={nint(nf)} m_count={nint(m)}')

    if base is not None:
        lines.extend(base.rstrip("\n").splitlines())

    def refuse(condition, label):
        lines.extend((f".if ({condition})",
                      f"Mref_{label} d g s b zpdk45_refuse_{label} w=1u l=1u", ".endif"))

    for key, expression, label in (("l", "l", "l"),
                                    ("w", "w", "wf"),
                                    ("nf", "nf_count", "nf"), ("m", "m_count", "m")):
        lo, hi = bounds[key]
        factor = "*max(nf_count,1)" if key == "w" else ""
        # Project numerical allowance for equivalent SPICE dimension spellings.
        low_slack = "*(1-1e-12)" if key in ("w", "l") else ""
        high_slack = "*(1+1e-12)" if key in ("w", "l") else ""
        refuse(f"{expression} < ({lo}{factor}){low_slack}", f"{label}_below_min")
        refuse(f"{expression} > ({hi}{factor}){high_slack}", f"{label}_above_max")
        if key in ("nf", "m"):
            refuse(f"!(abs({key}-nint({key})) <= 1e-9*max(abs(nint({key})),1))", f"{label}_not_integer")
    for expression, label in (("(w/max(nf_count,1))", "wf"), ("l", "l")):
        refuse(f"abs({expression}/{grid}-nint({expression}/{grid})) > 1e-6",
               f"{label}_off_grid")
    inner = model if base is None else "zpdk45_" + model
    lines.extend(geometry_guard())
    lines.extend((f"M1 d g s b {inner} w={{w}} l={{l}} nf={{nf_count}} m={{m_count}} {instance_terms(root, optional=True)} delvto={number(delvto)}",
                  f".ends {model}_x"))
    return "\n".join(lines) + "\n"


def render(root, amounts=None, sections=None, *, kit_version=None):
    root = Path(root)
    if sha256(root / "models/lib/zpdk45.lib") != CARD_SHA256:
        raise ValueError("tt card SHA-256 mismatch")
    values = amplitudes(root) if amounts is None else amounts
    values = {p: Decimal(str(values[p])) for p in ("n", "p")}
    if any(not v.is_finite() or v < 0 for v in values.values()):
        raise ValueError("corner amplitudes must be finite and nonnegative")
    values = offsets(values)
    rules = json.loads((root/'tech/rules.json').read_text())['rules']
    rule, = [r for r in rules if r['id']=='GRID.1']
    if rule['unit'] != 'pm':
        raise ValueError('GRID.1 must be in pm')
    grid = Decimal(str(rule['value']))*Decimal('1e-12')
    devices = contracts(root)
    selected = CORNERS if sections is None else sections
    lines = ["* Generated by python3 -m models.corner.generate; do not edit.\n",
             f"* Required tt SHA-256: {CARD_SHA256}\n",
             "* docs/decisions.md: target-tolerance Vth band; no measured process spread.\n",
             "* Source records: ngspice-44.2-mc-interface, ngspice-44.2-bin-selection.\n"]
    for name, signs in selected.items():
        lines.append(f".lib {name}\n.options wnflag=1\n")
        for p, sign in zip(("n", "p"), signs):
            # delvto is signed in the model's terminal convention. PMOS fast
            # therefore needs a positive offset to its negative threshold.
            offset = values[p] * sign * (1 if p == "n" else -1)
            lines.append(wrapper(devices[p], grid, offset,
                                 embedded_model(root / "models/lib/zpdk45.lib", devices[p]["spice_model"]),
                                 root=root, kit_version=kit_version))
        lines.append(f".endl {name}\n")
    return "".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or args.root / "models/lib/zpdk45_corner.lib"
    output.write_text(render(args.root))


if __name__ == "__main__":
    main()
