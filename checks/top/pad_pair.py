# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Two identical analog pads wired to distinct inputs of one OTA."""
from generators.top.description import ROTATIONS

DESCRIPTION = dict(
    name='PADPAIR',
    die_dbu=[840000, 480000],
    pads=[
        dict(instance='power', cell='IO_VDD', side='west', slot=0),
        dict(instance='ground', cell='IO_VSS', side='north', slot=0),
        dict(instance='vin', cell='IO_ANA', side='north', slot=1, port='VIN'),
        dict(instance='vramp', cell='IO_ANA', side='west', slot=1, port='VRAMP'),
    ],
    blocks=[dict(instance='ota', cell='OTA5T', gds='ota.gds', netlist='ota.cdl',
                 origin=[275000, 240000], orientation=ROTATIONS[0])],
    open_pins={'ota.OUT': 'The fixture has no analog output load.',
               'ota.IBIAS': 'The fixture has no bias current source.'},
    nets=[
        dict(name='VIN', pins=['vin.ANA', 'ota.INP'], layers=['metal6', 'metal1'],
             paths=[{'from': 'vin.ANA', 'to': 'ota.INP', 'points': [
                 [300065, 361000], [300065, 348000], [272000, 348000],
                 [272000, 230005], [275005, 230005],
             ]}]),
        dict(name='VRAMP', pins=['vramp.ANA', 'ota.INN'], layers=['metal2', 'metal4'],
             paths=[{'from': 'vramp.ANA', 'to': 'ota.INN', 'points': [
                 [119000, 300065], [260000, 300065], [260000, 222005], [275005, 222005],
             ]}]),
        dict(name='VDD', width_multiple=2, via_cuts=2, pins=['power.VDD', 'ota.VDD'],
             layers=['metal1', 'metal5'],
             paths=[{'from': 'power.VDD', 'to': 'ota.VDD', 'points': [
                 [119000, 192065], [275005, 192065], [275005, 220005],
             ]}]),
        dict(name='VSS', width_multiple=2, via_cuts=2, pins=['ground.VSS', 'ota.VSS'],
             layers=['metal3', 'metal5'],
             paths=[{'from': 'ground.VSS', 'to': 'ota.VSS', 'points': [
                 [168065, 361000], [168065, 340000], [268000, 340000],
                 [268000, 226005], [275005, 226005],
             ]}]),
    ],
)
