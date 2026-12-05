# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the provisional SRAM clock buffer's layout, netlist and logic."""
from hashlib import sha256

from checks.cells.junction_geometry import compare as compare_junctions
from checks.cells.oracle import check_lef
from checks.cells.views import read_gds
from checks.cells.verilog import compare_truth, expect_mismatch, read_truth, truth_script, yosys
from checks.common import write_json
from generators.digital.stdcells.gds import write_gds
from generators.digital.stdcells.generate import ALL_NAMES, SRAM_CLOCK_PROTOTYPE, abut, build, negative, topology
from generators.digital.stdcells.install import install
from generators.digital.stdcells.verilog import render

from .qualify import check_abstract, drc, lvs, row
from .routing import route


def physical(work):
    work = work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    (work/'result.json').unlink(missing_ok=True)
    name = SRAM_CLOCK_PROTOTYPE
    library = install(work/'pdk', names=(*ALL_NAMES, name))
    cell = build(name)
    lef = (library/'lef'/(name+'.lef')).read_text()
    cdl = library/'cdl'/(name+'.cdl')
    gds = library/'gds'/(name+'.gds')
    check_abstract(gds, lef, cdl.read_text(), cell, work)
    compare_junctions(read_gds(gds, cell), cdl.read_text())
    check_lef((library/'lef/zpdk45_std.lef').read_text(), tuple(map(build, (*ALL_NAMES, name))))

    tapped = work/'tapped.gds'
    write_gds(abut(cell), tapped)
    drc(tapped, work)
    lvs(tapped, work, cdl)
    for mirror in (False, True):
        for reverse in (False, True):
            path = work/f'row-mirror-{int(mirror)}-reverse-{int(reverse)}.gds'
            write_gds(row(cell, mirrored=mirror, reverse_candidate=reverse), path)
            drc(path, work)

    path = work/'missing-finger.gds'
    ports, _ = topology(name)
    write_gds(abut(negative(cell, 'missing_drain')), path)
    lvs(path, work, cdl, mismatch=True)

    path = work/'row-poly-spacing.gds'
    write_gds(row(cell, right_logic=negative(build('NAND2_X1'), 'poly_spacing')), path)
    drc(path, work, expected={'POLY.2'})

    access = route(name, work/'route', library=library)
    table = {name: (('A',), {(0,): 0, (1,): 1})}
    expected = {name: table[name][1]}
    verilog = work/(name+'.v')
    verilog.write_text(render((name,)))
    truth = truth_script(table)
    actual = read_truth(yosys(work, 'noninverting', f'read_verilog "{verilog}"\n'+truth), table)
    compare_truth(actual, expected)
    faulty = work/'inverting.v'
    faulty.write_text(f'module {name}(input A, output Y); assign Y = ~A; endmodule\n')
    inverted = read_truth(yosys(work, 'inverting', f'read_verilog "{faulty}"\n'+truth), table)
    expect_mismatch(lambda: compare_truth(inverted, expected), f'{name}: functional truth table differs')
    write_json(work/'result.json', dict(master=name, ports=ports, devices=len(cell.devices),
              netlist_sha256=sha256(cdl.read_bytes()).hexdigest(),
              tapped_drc='pass', abutted_orientations=4, lvs='match', junction_geometry='match',
              routing=access, truth_table='pass', controls=['moved pin', 'missing output finger drain',
                                                           'row poly spacing', 'inverting function']))
    print(f'{name} provisional physical checks passed', flush=True)
