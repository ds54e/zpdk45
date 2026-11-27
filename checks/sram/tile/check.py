#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check terminated layouts and identify each deliberate fault in native reports."""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import main, write_json
from checks.sram.tile.measure import accesses, footprint, junctions
from examples.sram.tile.layout import write_gds
from generators.klayout.generate import load_tech
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs

SCHEMATIC = Path(__file__).with_name('coupon.cdl')


def run(work):
    import klayout.db as db

    app = executable('klayout')
    drc_results = {}
    dimensions = {}
    controls = []
    nominal_layouts = ('tile', 'coupon', 'coupon_3x3')
    for name in (*nominal_layouts, 'missing_tap', 'wrong_flip', 'swapped_access'):
        layout = work/(name+'.gds')
        write_gds(layout, coupon=name not in ('tile','missing_tap'),
                  fault=None if name in nominal_layouts else name,
                  coupon_size=3 if name == 'coupon_3x3' else 2)
        report = work/(name+'.lyrdb')
        code = drc.run(layout, report, app)
        counts, warnings = drc.report_counts(report, load_tech())
        violations = {k:v for k,v in counts.items() if k not in warnings}
        assert code == int(name == 'missing_tap'), f'{name} DRC: {violations}'
        if name == 'missing_tap':
            assert set(violations) == {'PRJ.WELL.TAP.1', 'PRJ.WELL.TAP.2'}, f'{name} DRC: {violations}'
            controls.append(name)
        else:
            assert not violations, f'{name} DRC: {violations}'
        drc_results[name] = dict(violations=violations, density={k:counts[k] for k in warnings if counts[k]})
        if name in nominal_layouts:
            dimensions[name] = footprint(layout)
    tile, coupon = dimensions['tile'], dimensions['coupon']
    large_coupon = dimensions['coupon_3x3']
    assert (tile['sites'], coupon['sites']) == (1,4)
    assert large_coupon['sites'] == 9 and large_coupon['pitch_dbu'] == coupon['pitch_dbu']
    assert coupon['pitch_dbu'] == [coupon[k]-tile[k] for k in ('width_dbu','height_dbu')]
    assert coupon['area_dbu2'] < 4*tile['area_dbu2']

    transistor_counts = {}
    for name in (*nominal_layouts[1:], 'wrong_flip', 'swapped_access'):
        report = work/(name+'.lvsdb')
        cell = 'COUPON_3X3' if name == 'coupon_3x3' else 'COUPON'
        code = lvs.run_mixed(work/(name+'.gds'), SCHEMATIC, report, app, cell)
        assert code == int(name not in nominal_layouts), name+' LVS verdict'
        database = db.LayoutVsSchematic()
        database.read(str(report))
        circuit = database.netlist().top_circuit()
        transistors = sum(1 for _ in circuit.each_device())
        assert transistors == 6*dimensions.get(name, coupon)['sites'], name+' transistor count'
        if name in nominal_layouts:
            transistor_counts[name] = transistors
        if name == 'coupon_3x3':
            continue
        pairs = accesses(circuit)
        assert pairs.total() == 8
        if name == 'coupon':
            nominal = pairs
            geometry = junctions(database)
            assert len(geometry) == 16
        elif name == 'wrong_flip':
            short = {n.name for n in circuit.each_net() if ',' in n.name}
            assert len(short) == 1 and set(short.pop().split(',')) == {'BL1', 'BLB1', 'VDD'}, 'Wrong seam short'
            controls.append(name)
        else:
            assert list((nominal-pairs).elements()) == [('WL0','BL0','Q00')]
            assert list((pairs-nominal).elements()) == [('WL0','BLB0','Q00')]
            # The displaced access lobe must also move between the two
            # extracted bitline totals; every other net keeps its junctions.
            changed = junctions(database)
            assert {net for net in geometry if changed[net] != geometry[net]} == {'BL0','BLB0'}
            controls.append(name)
    assert controls == ['missing_tap', 'wrong_flip', 'swapped_access'], f'Controls detected: {controls}'
    violations = sum(sum(drc_results[name]['violations'].values()) for name in nominal_layouts)
    data = dict(dbu_nm=float(Inputs().dbu_nm), dimensions=dimensions, transistors=transistor_counts,
                junctions=geometry, drc=drc_results, negative_controls=controls)
    write_json(work/'measurements.json', data)
    return dict(counts=dict(storage_sites=coupon['sites'], transistors=transistor_counts['coupon'],
                            junction_nets=len(geometry), violations=violations,
                            tile_density_warnings=sum(drc_results['tile']['density'].values()),
                            coupon_density_warnings=sum(drc_results['coupon']['density'].values()),
                            coupon_3x3_density_warnings=sum(drc_results['coupon_3x3']['density'].values()),
                            negative_controls=len(controls)),
                measurements=data, tool_versions=dict(klayout=db.__version__))


if __name__ == '__main__':
    sys.exit(main('sram/tile', run))
