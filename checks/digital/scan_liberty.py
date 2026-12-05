# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Prototype scan metadata for canonical Liberty views."""
import re

from generators.digital.liberty import writer
from generators.digital.stdcells.scan import SCAN_CELL, scan_selection


def test_cell():
    _, data, serial, enable = scan_selection(SCAN_CELL)
    return (
        '    test_cell () {\n'
        f'      ff (IQ, IQN) {{ clocked_on : "CLK"; next_state : "{data}"; }}\n'
        f'      pin ({data}) {{ direction : input; }}\n'
        f'      pin ({serial}) {{ direction : input; signal_type : test_scan_in; }}\n'
        f'      pin ({enable}) {{ direction : input; signal_type : test_scan_enable; }}\n'
        '      pin (CLK) { direction : input; clock : true; }\n'
        '      pin (Q) { direction : output; function : "IQ"; signal_type : test_scan_out; }\n'
        '    }\n'
    )


def add_test_cell(text):
    """Extend the canonical writer's cell block without touching measured tables."""
    header = f'  cell ({SCAN_CELL}) {{\n'
    if text.count(header) != 1 or re.search(r'^\s*test_cell\s*\(', text, re.M):
        raise ValueError('Expected one scan cell and no existing test cell group')
    return text.replace(header, header + test_cell(), 1)


def emit(data, **options):
    return add_test_cell(writer.emit(data, **options))


def strip_test_cell(text):
    groups = list(re.finditer(r'^    test_cell \(\) \{\n.*?^    \}\n', text, re.M | re.S))
    if len(groups) != 1:
        raise ValueError('Expected one canonical test cell group')
    group, = groups
    return text[:group.start()] + text[group.end():]


def read_library(text, corner, **options):
    """Validate the entire prototype, including canonical metadata on writeback."""
    original = strip_test_cell(text)
    data = writer.read_library(original, corner, **options)
    if add_test_cell(original) != text:
        raise ValueError('Test cell bytes, structure or inventory differ after parse/write')
    return data
