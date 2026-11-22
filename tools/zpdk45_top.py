# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Place an IO ring and circuit blocks and draw the specified top wires."""
import argparse
from collections import Counter
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from generators.io.cells import SPECS
from generators.io.frame import SUPPLIES
from generators.klayout.netlist_ref import subcircuits
from generators.pcells.tapvia import ROOT
from generators.top.assemble import assemble
from tools import zpdk45_lvs


def supply_pad_mismatches(placements, reference, cell):
    """Compare the placement with pad totals in the LVS-validated reference."""
    definitions, _ = subcircuits(reference)
    yield from _supply_pad_mismatches(placements, definitions, cell)


def _supply_pad_mismatches(placements, definitions, cell):
    supplies = {pad.lower(): pad for pad, (_, _, terminal) in SPECS.items()
                if terminal in SUPPLIES}

    # Count each reachable subcircuit once, after its children.
    hierarchy = TopologicalSorter()
    instances = {}
    pending = [cell.lower()]
    while pending:
        key = pending.pop()
        if key in instances:
            continue
        _, _, body = definitions[key]
        instances[key] = Counter(words[-1].lower() for words in body
                                 if words[0].lower().startswith('x'))
        children = [target for target in instances[key] if target in definitions]
        hierarchy.add(key, *children)
        pending.extend(children)
    try:
        order = list(hierarchy.static_order())
    except CycleError as error:
        # The sorter reports edges from child to parent.
        cycle = ' -> '.join(definitions[key][0] for key in reversed(error.args[1]))
        raise ValueError(f'RECURSIVE_HIERARCHY: {cycle}') from None

    counts = {}
    for key in order:
        totals = Counter()
        for target, multiplicity in instances[key].items():
            if target in supplies:
                totals[target] += multiplicity
            if target in counts:
                for pad, count in counts[target].items():
                    totals[pad] += multiplicity * count
        counts[key] = totals

    expected = counts[cell.lower()]
    placed = Counter(p['cell'].lower() for p in placements)
    for key, pad in supplies.items():
        if expected[key] != placed[key]:
            yield (f'Supply pad count mismatch for {pad}: '
                   f'reference {expected[key]}, placement {placed[key]}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('description', type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--pdk', type=Path, default=ROOT/'build/pdk')
    parser.add_argument('--reference', type=Path, help='Compare the assembled layout with this mixed CDL')
    args = parser.parse_args(argv)
    try:
        if args.reference is not None and not args.reference.is_file():
            raise ValueError(f'Missing reference netlist: {args.reference}')
        cell = assemble(args.description, args.out, args.pdk)
        if args.reference is not None:
            definitions, _ = subcircuits(args.reference.read_text())
            if cell.lower() not in definitions:
                raise ValueError('MISSING_SUBCKT')
            reference_cell = definitions[cell.lower()][0]
            if reference_cell != cell:
                raise ValueError(f'Reference top subcircuit {reference_cell} must match '
                                 f'the case of layout cell {cell}')
            status = zpdk45_lvs.main(['--layout', str(args.out/'top.gds'), '--cell', cell,
                                       '--mixed-netlist', str(args.reference),
                                       '--report', str(args.out/'top.lvsdb')])
            if status not in (0, 1):
                return status
            record = json.loads((args.out/'placement.json').read_text())
            for mismatch in _supply_pad_mismatches(record['placements'], definitions, cell):
                print(mismatch, file=sys.stderr)
                status = 1
            return status
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        print(f'Assembly failed: {error}', file=sys.stderr)
        return 2
    except Exception as error:
        print(f'Internal assembly error ({type(error).__name__}): {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
