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
from generators.io.frame import CORE_SUPPLIES
from generators.klayout.netlist_ref import subcircuits
from generators.pcells.tapvia import ROOT
from generators.top.assemble import assemble
from tools import zpdk45_lvs


def supply_pad_mismatches(placements, reference, cell):
    """Compare the placement with pad totals in the LVS-validated reference."""
    definitions, _ = subcircuits(reference)
    yield from _supply_pad_mismatches(placements, definitions, cell)


def _reference_pad_counts(definitions, cell, supplies):
    # Count each reachable subcircuit once, after its children.
    hierarchy = TopologicalSorter()
    instances = {}
    pending = [cell.lower()]
    while pending:
        key = pending.pop()
        if key in instances:
            continue
        _, _, body = definitions[key]
        instances[key] = [words for words in body if words[0].lower().startswith('x')
                          and words[-1].lower() in definitions]
        children = [words[-1].lower() for words in instances[key]]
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
        _, ports, body = definitions[key]
        names = {port.lower(): port for port in ports}
        if key == cell.lower():
            # Mixed LVS also exposes top wires by their first spelling, including
            # wires first mentioned on a device or a block with no supply pads.
            for words in body:
                end = next((i for i, word in enumerate(words) if '=' in word), len(words))
                nodes = words[1:5] if words[0].lower().startswith('m') else words[1:end-1]
                for node in nodes:
                    names.setdefault(node.lower(), node)
        if key in supplies and key != cell.lower():
            pad = supplies[key]
            plate = SPECS[pad][2]
            if plate in CORE_SUPPLIES and plate.lower() not in names:
                raise ValueError(f'{pad}: missing plate terminal {plate} in reference')
            # Ring pads have a fixed rail. Only core pads carry a net up the hierarchy.
            totals[pad, (plate,) if plate in CORE_SUPPLIES else ()] = 1
        for words in instances[key]:
            target = words[-1].lower()
            if not counts[target]:
                continue
            bindings = {formal.lower(): names.setdefault(node.lower(), node)
                        for formal, node in zip(definitions[target][1], words[1:-1], strict=True)}
            for (pad, net), count in counts[target].items():
                if len(net) == 1 and net[0].lower() in bindings:
                    net = (bindings[net[0].lower()],)
                elif net:
                    # A child-local net stays private even if a parent port has the same name.
                    net = (words[0], *net)
                totals[pad, net] += count
        counts[key] = totals
    return counts[cell.lower()]


def _supply_pad_mismatches(placements, definitions, cell):
    supplies = {pad.lower(): pad for pad, (_, kind, _) in SPECS.items() if kind == 'POWER'}
    expected = _reference_pad_counts(definitions, cell, supplies)
    placed = Counter()
    for entry in placements:
        pad = supplies.get(entry['cell'].lower())
        if pad:
            net = (entry['port'],) if SPECS[pad][2] in CORE_SUPPLIES else ()
            placed[pad, net] += 1
    for pad, net in sorted(expected.keys() | placed.keys()):
        reference_count, placement_count = expected[pad, net], placed[pad, net]
        if reference_count != placement_count:
            connection = ' on ' + '/'.join(net) if net else ''
            yield (f'Supply pad count mismatch for {pad}{connection}: '
                   f'reference {reference_count}, placement {placement_count}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('description', type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--pdk', type=Path, default=ROOT/'build/pdk')
    parser.add_argument('--reference', type=Path, help='Compare the assembled layout with this mixed CDL')
    args = parser.parse_args(argv)
    try:
        if args.reference is None:
            assemble(args.description, args.out, args.pdk)
            return 0
        if not args.reference.is_file():
            raise ValueError(f'Missing reference netlist: {args.reference}')

        definitions, _ = subcircuits(args.reference.read_text())

        def check_reference_top(cell):
            if cell.lower() not in definitions:
                raise ValueError('MISSING_SUBCKT')
            reference_cell = definitions[cell.lower()][0]
            if reference_cell != cell:
                raise ValueError(f'Reference top subcircuit {reference_cell} must match '
                                 f'the case of layout cell {cell}')

        cell = assemble(args.description, args.out, args.pdk, check_top_name=check_reference_top)
        status = zpdk45_lvs.main(['--layout', str(args.out/'top.gds'), '--cell', cell,
                                  '--mixed-netlist', str(args.reference),
                                  '--report', str(args.out/'top.lvsdb')])
        if status not in (0, 1):
            return status
        record = json.loads((args.out/'placement.json').read_text())
        pads = record['pads'] if 'pads' in record else record['placements']
        for mismatch in _supply_pad_mismatches(pads, definitions, cell):
            print(mismatch, file=sys.stderr)
            status = 1
        return status
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        print(f'Assembly failed: {error}', file=sys.stderr)
        return 2
    except Exception as error:
        print(f'Internal assembly error ({type(error).__name__}): {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
