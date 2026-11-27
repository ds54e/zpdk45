# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""One OTA fed by two core power plates and one core ground plate."""
from copy import deepcopy

from checks.top.pad_pair import DESCRIPTION as PAD_PAIR
from generators.io.frame import Frame

input_routes = {net['name']: net for net in PAD_PAIR['nets']}

DESCRIPTION = dict(
    name='CORESUPPLY',
    die_dbu=PAD_PAIR['die_dbu'],
    pads=[
        dict(instance='power', cell='IO_VDD', side='north', slot=2),
        dict(instance='ground', cell='IO_VSS', side='east', slot=1),
        dict(instance='west', cell='IO_CVDD', side='west', slot=0, port='CVDD'),
        dict(instance='east', cell='IO_CVDD', side='east', slot=0, port='CVDD'),
        dict(instance='coreg', cell='IO_CVSS', side='north', slot=0, port='CVSS'),
        *[pad for pad in PAD_PAIR['pads'] if pad['cell'] == 'IO_ANA'],
    ],
    blocks=PAD_PAIR['blocks'],
    open_pins=PAD_PAIR['open_pins'],
    nets=[
        input_routes['VIN'],
        # Overlap the OTA's metal2 input strip across its full minimum width.
        dict(input_routes['VRAMP'], width_multiple=2),
        dict(name='CVDD', pins=['west.CVDD', 'ota.VDD', 'east.CVDD'], layers=['metal1', 'metal5'],
             paths=[{'from': 'west.CVDD', 'to': 'ota.VDD', 'points': [
                 [119000, 192065], [270000, 192065], [270000, 220005], [275005, 220005],
             ]}, {'from': 'west.CVDD', 'to': 'east.CVDD', 'points': [
                 [119000, 192065], [400000, 192065], [400000, 287935], [721000, 287935],
             ]}]),
        dict(name='CVSS', pins=['coreg.CVSS', 'ota.VSS'], layers=['metal3', 'metal1'],
             paths=[{'from': 'coreg.CVSS', 'to': 'ota.VSS', 'points': [
                 [168065, 361000], [168065, 340000], [268000, 340000],
                 [268000, 226005], [275005, 226005],
             ]}]),
    ],
)


def exchanged_core_pads(single_pair):
    """Exchange the west and north pad cells, keeping the OTA on the same named nets."""
    changed = deepcopy(single_pair)
    frame = Frame()
    for instance, terminal, other, axis in (('west', 'CVDD', 'CVSS', 1),
                                            ('coreg', 'CVSS', 'CVDD', 0)):
        pad, = (p for p in changed['pads'] if p['instance'] == instance)
        pad['cell'] = 'IO_' + other
        net, = (n for n in changed['nets'] if n['name'] == terminal)
        path, = net['paths']
        index = net['pins'].index(path['from'])
        net['pins'][index] = path['from'] = f'{instance}.{other}'
        # The two pad masters put their contacts at different positions along the side.
        shift = frame.core_x[other.removeprefix('C')] - frame.core_x[terminal.removeprefix('C')]
        for point in path['points'][:2]:
            point[axis] += shift
    return changed
