# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare siblings using persisted candidate and installed CDL."""
from checks.common import ROOT
from generators.digital.stdcells.generate import topology
from .measure import combinational, storage


def compare(name, views, work):
    base = name.split('_')[0]
    sibling_drive = {'INV': 4, 'BUF': 4, 'NAND2': 2, 'NOR2': 2}.get(base, 1)
    sibling = f'{base}_X{sibling_drive}'
    library = ROOT/'build/pdk/libs.ref/zpdk45_std/cdl'
    results = {}
    for load in (2, 8):
        pair = {}
        for master, folder in ((name, views), (sibling, library)):
            netlist = (folder/(master+'.cdl')).read_text()
            path = work/'drive'/master/f'{load}fF'
            if master.startswith('DFF'):
                result = storage(master, netlist, load, path)
            else:
                result = combinational(master, netlist, topology(master)[0], load, 'tt', path)
            pair[master] = result
        def ratios(a, b):
            if isinstance(a, dict):
                return {k: ratios(v, b[k]) for k, v in a.items()}
            return a/b
        pair['ratios'] = {k: ratios(pair[name][k], pair[sibling][k]) for k in ('timing', 'input_ff')}
        results[load] = pair
    return results
