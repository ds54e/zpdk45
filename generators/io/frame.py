# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Shared frame. Plain cells abut along x, with the core on the y=0 side."""
from fractions import Fraction

from generators.pcells.tapvia import Inputs, ROOT

PITCH_NM = 60_000  # Project value. A 44 µm plate leaves 16 µm to the next plate.
RAIL_METAL = 'metal3'  # Leaves metal1 for core and well access, metal2 for crossings.
CORE_METAL = 'metal1'
DIODE_METAL = 'metal2'
PAD_METAL = 'metal10'
SUPPLIES = ('VSS', 'VDD')
CORE_SUPPLIES = ('CVSS', 'CVDD')


class Frame:
    def __init__(self, root=ROOT):
        self.inputs = Inputs(root)
        self.pitch = self.dbu(PITCH_NM)
        self.rail_width = self.dbu(2_000)  # Project value, with room for via landings.
        self.pin_depth = self.dbu(1_000)  # Core-side pin extends into the cell.
        self.rail_y = {'VSS': 0, 'VDD': self.pitch - self.rail_width}
        # The two rails run on opposite edges so they can turn without crossing.
        # Core-side metal1 accesses have independent space for each net's vias.
        self.core_x = dict(zip(('VSS', 'ANA', 'VDD'),
                               map(self.dbu, (24_000, 30_000, 36_000)), strict=True))
        self.stack_y = self.dbu(19_000)
        # Separate wells from each other and from the core. Center the local
        # diode contacts on the metal2 strap, clear of the metal1 supply runs.
        self.diode_x = {'VSS': self.dbu(26_000), 'VDD': self.dbu(34_000)}
        self.opening = self.rule_dbu('width', 'pad')
        self.enclosure = self.rule_dbu('enclosure', PAD_METAL, 'pad')
        self.opening_space = self.rule_dbu('space', 'pad')
        plate = self.opening + 2 * self.enclosure
        left = (self.pitch - plate) // 2
        top = self.pitch - self.dbu(1_000)
        self.plate_box = left, top - plate, left + plate, top
        if (self.pitch - self.opening < self.opening_space or left < 0
                or top < plate or not top - plate < self.stack_y < top):
            raise ValueError('Pad rules do not fit the IO frame')

    def dbu(self, nm):
        value = Fraction(nm) / self.inputs.dbu_nm
        if value.denominator != 1 or value % self.inputs.grid:
            raise ValueError('IO frame dimension is outside the manufacturing grid')
        return int(value)

    def rule_dbu(self, kind, layer, relative_to=None):
        return self.dbu(self.inputs.value(kind, layer, relative_to) * self.inputs.dbu_nm)

    @property
    def opening_box(self):
        left, bottom, right, top = self.plate_box
        e = self.enclosure
        return left + e, bottom + e, right - e, top - e

    def rail_center(self, net):
        return self.rail_y[net] + self.rail_width // 2

    def rail_boxes(self, net, width, *, corner=False):
        y = self.rail_y[net]
        end = y + self.rail_width
        if corner:
            # Local NW corner. Right edge mates with R0, bottom with R90.
            x = self.pitch - end
            horizontal = (x, y, width, end)
            return (horizontal, (x, 0, x + self.rail_width, end)) if y else (horizontal,)
        return ((0, y, width, end),)
