# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Draw the wide plate-to-core and plate-to-rail paths in the supply pads."""
from .frame import CORE_METAL, PAD_METAL, RAIL_METAL

STRAP_METAL = 'metal9'
VIA_COLUMNS = 9  # Project choice. Spread the cuts across the supply contact.


def place_supply(frame, net, add):
    """Return the drawn metal1 rectangle facing the core."""
    inputs = frame.inputs
    stack = inputs.stack
    levels = {row['layer']: i for i, row in enumerate(stack) if row['type'] == 'conductor'}
    top_cut = stack[levels[PAD_METAL] - 1]['via_layer']
    size = frame.rule_dbu('cut_size', top_cut)
    pitch = size + frame.rule_dbu('space', top_cut)
    # The assembler uses the old label at the center of the single-cut
    # landing, to the right of the stack's origin by half a cut.
    first_cut = stack[levels[CORE_METAL] + 1]['via_layer']
    offset = frame.rule_dbu('cut_size', first_cut) // (2 * inputs.grid) * inputs.grid
    x = frame.core_x[net.removeprefix('C')] + int(offset)
    span = VIA_COLUMNS // 2 * pitch
    half_width = span + size // 2
    # Keep each column on the same x coordinate all the way down the stack.
    columns = range(x - span, x + span + 1, pitch)
    # Only the ring ground pad shares its core drop with the inner rail.
    core_y = frame.rail_center('VSS') if net == 'VSS' else frame.rail_width + frame.dbu(2_000)
    plate_y = (frame.plate_box[1] + frame.plate_box[3]) // 2
    strap_cuts = []

    def drop(bottom, top, y, *, rail=False):
        cuts_by_metal = {}
        for i in range(levels[bottom] + 1, levels[top], 2):
            via = stack[i]['via_layer']
            size = frame.rule_dbu('cut_size', via)
            half = (size // 2) // inputs.grid * inputs.grid
            for cx in columns:
                cut = (cx - half, y - half, cx - half + size, y - half + size)
                add(via, cut)
                for j in (i - 1, i + 1):
                    cuts_by_metal.setdefault(stack[j]['layer'], []).append((via, cut))
        for metal, cuts in cuts_by_metal.items():
            if metal == CORE_METAL:
                continue
            left, low, right, high = inputs.landing(metal, cuts)
            if metal == STRAP_METAL:
                strap_cuts.extend(cuts)
            elif metal == PAD_METAL or (metal == RAIL_METAL and rail):
                bounds = frame.plate_box if metal == PAD_METAL else frame.rail_boxes(net, frame.pitch)[0]
                if not (bounds[0] <= left < right <= bounds[2] and bounds[1] <= low < high <= bounds[3]):
                    raise ValueError(f'{net}: via landing outside {metal} contact')
            else:
                add(metal, (left, low, right, high))
        return cuts_by_metal

    drop(STRAP_METAL, PAD_METAL, plate_y)
    core_cuts = drop(CORE_METAL, STRAP_METAL, core_y, rail=net == 'VSS')[CORE_METAL]
    if net == 'VDD':
        drop(RAIL_METAL, STRAP_METAL, frame.rail_center(net), rail=True)
    add(STRAP_METAL, inputs.landing(STRAP_METAL, strap_cuts))
    left, _, right, high = inputs.landing(CORE_METAL, core_cuts)
    return add(CORE_METAL, (min(left, x - half_width), 0,
                            max(right, x + half_width), max(high, frame.pin_depth)))
