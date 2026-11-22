# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Scan multiplexer at the input of the master latch."""

SCAN_CELL = 'SDFF_X1'


def scan_selection(name):
    """Return the base cell, low and high data pins, and selector."""
    if name == SCAN_CELL:
        return 'DFF_X1', 'D', 'SI', 'SE'
    return None


def scan_topology(selection):
    from .generate import topology as unit_topology

    unit, data, scan, enable = selection
    ports, original = unit_topology(unit)
    selected, inverted = 'SCAN_DATA', enable + 'B'
    # Both data switches share the existing master input clock switch.
    # The clock inverter and both storage loops retain all their connections.
    switches = [
        ('SELN', 'n', inverted, enable, 'VSS'),
        ('SELP', 'p', inverted, enable, 'VDD'),
        ('SCAN0N', 'n', selected, inverted, data),
        ('SCAN0P', 'p', selected, enable, data),
        ('SCAN1N', 'n', selected, enable, scan),
        ('SCAN1P', 'p', selected, inverted, scan),
    ]
    return (data, scan, enable, *ports[1:]), switches + [
        (*row[:4], selected) if row[4] == data else row for row in original
    ]
