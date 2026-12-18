# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native MOS controls for rounding at intersections of drawn polygons."""
from checks.lvs.devices.fixtures import fixture
from generators.klayout import release
from generators.pcells.tapvia import Inputs


# Coordinates relative to the upper right gate corner. The two shapes touch
# the gate separately. The snapped union has a one-DBU wedge in the gate.
PAIR = (
    ((5, -5), (-5, 5), (45, 5), (55, -5)),
    ((0, -5), (5, 0), (65, -5)),
)
SNAPPED_OUTLINE = ((0, -5), (2, -3), (-5, 5), (45, 5), (54, -4), (65, -5))

# This pair gives a positive-area clip before merging. The snapped outline
# loses the part of the second triangle that intersects the gate.
LOST_OVERLAP = (
    ((60, -15), (-15, 30), (0, 40)),
    ((50, 35), (25, 15), (-10, -15)),
)


def with_polygons(name, device, layer, polygons):
    case = fixture(name, [dict(device=device, parameters=dict(W=100, L=50, NF=1, M=1))])
    inputs = Inputs()
    active = next(r for r in case['shapes'] if r.layer == inputs.layers['active']['gds_layer'])
    poly = next(r for r in case['shapes'] if r.layer == inputs.layers['poly']['gds_layer'])
    x, y = min(active.x2, poly.x2), min(active.y2, poly.y2)
    case['polygons'] = [(layer, [(x + dx, y + dy) for dx, dy in polygon])
                        for polygon in polygons]
    return case


def cases():
    selected = release.kit_version()
    for device, layer, gate_cause, diffusion_cause in (
            ('nfet_core', 'vth', 'UNSUPPORTED_VTH', None),
            ('nfet_core', 'thkox', 'UNSUPPORTED_THKOX', None),
            ('nfet_core', 'nwell', 'AMBIGUOUS_WELL', 'MOS_ACTIVE_WELL'),
            ('pfet_core', 'pwell', 'AMBIGUOUS_WELL', 'MOS_ACTIVE_WELL'),
            ('nfet_core', 'pimplant', 'BOTH_IMPLANTS', 'MOS_SD_IMPLANT')):
        if layer == 'thkox' and not release.includes('devices/thkox', selected):
            continue
        # The separate polygons touch the gate but overlap adjacent diffusion.
        touch_cause = diffusion_cause if selected >= (6, 0) else None
        for label, polygons, expected in (
                ('pair', PAIR, touch_cause), ('single', PAIR[:1], touch_cause),
                ('outline', (SNAPPED_OUTLINE,), gate_cause)):
            name = f'slanted_{layer}_{label}'
            yield with_polygons(name, device, layer, polygons), expected
    yield with_polygons('slanted_lost_overlap', 'nfet_core', 'vth', LOST_OVERLAP), 'UNSUPPORTED_VTH'
