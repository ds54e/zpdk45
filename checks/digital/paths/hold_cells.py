# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Measure isolated input cooperation over the specified slew and load grid."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from itertools import combinations, product
import re

from checks.common import write_json
from generators.digital.liberty.config import truth_table
from generators.digital.stdcells.generate import topology
from .hold import machine, model_for
from .slice import Circuit
from .spice import Simulator, wave

SKEWS = (0, 5, 10, 20)


@dataclass(frozen=True)
class Edge:
    before: tuple[int, ...]
    pins: tuple[int, ...]
    rising: bool


def cases(cell, order):
    """Only combine alternative inputs that each suffice from the same state."""
    if 'Y' not in order:
        return (), ()
    table = dict(truth_table(cell))
    single, together = [], []
    for bits, y in table.items():
        def flips(indices):
            return table[tuple(bit ^ int(i in indices) for i, bit in enumerate(bits))] != y

        active = tuple(i for i in range(len(bits)) if flips((i,)))
        single.extend(Edge(bits, (i,), not y) for i in active)
        for size in range(2, len(active)+1):
            together.extend(Edge(bits, group, not y)
                            for group in combinations(active, size) if flips(group))
    return single, together


def delay(sim, label, cell, order, edge, slew, load, offsets):
    center = 200.
    end = 500.
    circuit = Circuit()
    inputs = tuple(pin for pin in order if pin not in ('VDD', 'VSS', 'Y'))
    changes = dict(zip(edge.pins, offsets, strict=True))
    for i, (pin, bit) in enumerate(zip(inputs, edge.before, strict=True)):
        circuit.voltage(pin, wave(bit, [(center+changes[i], not bit)], slew, end)
                        if i in changes else bit)
    circuit.cell(cell, order)
    circuit.cap('Y', load)
    direction = 'rise' if edge.rising else 'fall'
    text = sim.run(label, circuit, [
        f'.meas tran crossing when v(Y)={sim.voltage/2:g} {direction}=1 td=120p',
        '.meas tran initial find v(Y) at=100p', '.meas tran final find v(Y) at=490p',
    ], .2, end)
    values = {key: float(value) for key, value in re.findall(
        r'^\s*(crossing|initial|final)\s*=\s*(\S+)', text, re.M)}
    if set(values) != {'crossing', 'initial', 'final'}:
        raise ValueError(f'{label}: incomplete isolated measurements')
    low, high = (values['initial'], values['final']) if edge.rising else (values['final'], values['initial'])
    if low > .2*sim.voltage or high < .8*sim.voltage:
        raise ValueError(f'{label}: isolated output did not settle')
    return dict(delay_ps=values['crossing']*1e12-center, edge=asdict(edge), offsets_ps=offsets)


def cell_grid(sim, cell, order, slew, load):
    singles, groups = cases(cell, order)
    if not groups:
        return []
    runs = {}

    def run(edge, offsets):
        key = edge, offsets
        if key not in runs:
            label = f'{cell}-{slew}ps-{load}fF-{len(runs):03d}'
            runs[key] = delay(sim, label, cell, order, edge, slew, load, offsets)
        return runs[key]

    def fastest(candidates):
        return min(candidates, key=lambda row: row['delay_ps'])

    rows = []
    for rising in (False, True):
        active = [edge for edge in groups if edge.rising == rising]
        if not active:
            continue
        width = max(len(edge.pins) for edge in active)
        one = fastest(run(edge, (0,)) for edge in singles if edge.rising == rising)
        all_inputs = fastest(run(edge, (0,)*width) for edge in active if len(edge.pins) == width)
        pairs = [edge for edge in active if len(edge.pins) == 2]
        pair_results = [fastest(run(edge, offsets) for edge in pairs
                                for offsets in {(0, skew), (skew, 0)})
                        for skew in SKEWS]
        rows.append(dict(cell=cell, corner=sim.corner, slew_ps=slew, load_ff=load,
                         output_edge='rise' if rising else 'fall', all_width=width, single=one,
                         all_inputs=all_inputs, pairs=dict(zip(SKEWS, pair_results, strict=True))))
    return rows


def render(rows, run_machine, classification):
    lines = [
        '# Isolated simultaneous input switching', '',
        f'Saved from {run_machine}. Slews use 20–80% of the supply voltage.', '',
        '| Corner | Cell | Output edge | Slew (ps) | Load (fF) | Single (ps) | Two (ps) | All (pins / ps) | Gain at 0 / 5 / 10 / 20 ps skew (ps) |',
        '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |',
    ]
    for row in rows:
        one, pairs = row['single']['delay_ps'], row['pairs']
        gains = ' / '.join(f'{one-pairs[skew]["delay_ps"]:.3f}' for skew in SKEWS)
        lines.append(f"| {row['corner']} | {row['cell']} | {row['output_edge']} | {row['slew_ps']} | "
                     f"{row['load_ff']} | {one:.3f} | {pairs[0]['delay_ps']:.3f} | "
                     f"{row['all_width']} / {row['all_inputs']['delay_ps']:.3f} | {gains} |")
    groups = {}
    for cell, info in classification.items():
        if not info['included']:
            groups.setdefault(info['reason'], []).append(cell)
    lines += ['', 'Every cell in the table has multiple individually sufficient changes '
              'for the same output transition.', '']
    lines += [f"- {', '.join(cells)} ({reason})." for reason, cells in groups.items()]
    return '\n'.join(lines)+'\n'


def characterize(out, pdk, native, corners, selected_cells, *, jobs):
    cdl = (pdk/'libs.ref/zpdk45_std/cdl/zpdk45_std.cdl').read_text()
    orders = dict((name, tuple(pins.split())) for name, pins in re.findall(
        r'(?m)^\.subckt (\S+) (.+)$', cdl))
    if selected_cells and set(selected_cells) - orders.keys():
        raise ValueError('Unknown shipped cell')
    cells = [name for name in sorted(orders) if not selected_cells or name in selected_cells]
    classification = {}
    for cell in cells:
        _, groups = cases(cell, orders[cell])
        if groups:
            reason = 'multiple individually sufficient input changes for a common output transition'
        elif 'Y' not in orders[cell]:
            reason = 'sequential or no logic output'
        elif len(topology(cell)[0][:-3]) < 2:
            reason = 'fewer than two logic inputs'
        else:
            reason = 'joint changes never preserve the individually triggered output transition'
        classification[cell] = dict(included=bool(groups), reason=reason)
    run_machine = machine()
    all_rows = []

    def write_reports():
        write_json(out/'cells.json', dict(machine=run_machine, classification=classification,
                                         measure=all_rows))
        (out/'cells.md').write_text(render(all_rows, run_machine, classification))

    included = [cell for cell in cells if classification[cell]['included']]
    if not included:
        write_reports()
        return

    for corner in dict.fromkeys(corners):
        sim = Simulator(out/corner, model_for(pdk, corner), cdl, native, corner=corner)
        grid = product(included, (10, 40), (1, 4))
        with ThreadPoolExecutor(max_workers=jobs) as executor:
            results = executor.map(lambda item: cell_grid(sim, item[0], orders[item[0]], *item[1:]), grid)
            for rows in results:
                all_rows.extend(rows)
                write_reports()
