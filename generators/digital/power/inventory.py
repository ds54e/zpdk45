# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reachable single-input events and the axes of the installed timing record."""
from dataclasses import dataclass
from itertools import product

from generators.digital.liberty.characterize.config import GRIDS
from generators.digital.liberty.config import CORNERS, FINAL_CELLS, ROOT, contracts, logic_value

GRID = GRIDS['final']
PILOT = ('BUF_X1', 'NAND2_X1', 'DFF_X1', 'SDFF_X1')
INPUT_LOAD_FF = 4
TIES = ('TIEHI', 'TIELO')


@dataclass(frozen=True)
class Event:
    pin: str
    before: tuple
    q0: int
    q1: int
    edge: str
    kind: str

    @property
    def switching(self):
        return self.q0 != self.q1

    @property
    def table_edge(self):
        return ('rise' if self.q1 else 'fall') if self.switching else self.edge

    def after(self):
        return {pin: 1-bit if pin == self.pin else bit for pin, bit in self.before}

    def condition(self, spec):
        sides = [(pin, bit) for pin, bit in self.before if pin != self.pin]
        # Before-state selector. Its applicability to a statistical reader is
        # a separate check from inventory coverage.
        if 'sequential' in spec:
            sides.append((spec['output'], self.q0))
        return condition(sides)


def condition(bits):
    return ' & '.join(('' if bit else '!') + pin for pin, bit in bits)


def selected_data(spec, inputs):
    if scan := spec.get('scan'):
        low, high, select = scan
        return inputs[high if inputs[select] else low]
    return inputs['D']


def states(name, spec):
    if spec['output'] is None:
        return
    for bits in product((0, 1), repeat=len(spec['inputs'])):
        inputs = dict(zip(spec['inputs'], bits, strict=True))
        if 'sequential' not in spec:
            values = (logic_value(name, inputs),)
        elif inputs.get('RN') == 0:
            values = (0,)
        elif inputs.get('G') == 1:
            values = (inputs['D'],)
        else:
            values = (0, 1)
        yield from ((inputs, q) for q in values)


def sequential_transition(spec, q0, pin, before, after):
    clock = spec['clock'].split()[1]
    if not after.get('RN', 1):
        return 0
    if spec['sequential'] == 'latch':
        return selected_data(spec, after) if after[clock] else q0
    if pin == clock and not before[clock]:
        return selected_data(spec, after)
    return q0


def events(name, spec):
    for before, q0 in states(name, spec):
        for pin, bit in before.items():
            after = dict(before, **{pin: 1-bit})
            if 'sequential' in spec:
                q1 = sequential_transition(spec, q0, pin, before, after)
                control = spec['clock'].split()[1]
                role = ({control: 'gate' if control == 'G' else 'clock',
                         'RN': 'reset_release' if bit == 0 else 'reset_assertion'}
                        .get(pin, 'data'))
            else:
                q1 = logic_value(name, after)
                role = 'logic'
            yield Event(pin, tuple(before.items()), q0, q1, 'fall' if bit else 'rise',
                        role + ('_output' if q0 != q1 else '_input'))


def loads(event):
    return GRID.loads_ff if event.switching else (INPUT_LOAD_FF,)


def classification(name, spec):
    if spec['output'] is None:
        return 'physical_only'
    return 'static_tie' if name in TIES else 'active'


def plan(names=FINAL_CELLS):
    return contracts(names)
