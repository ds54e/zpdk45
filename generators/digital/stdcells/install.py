# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Install the complete predictive standard-cell library under a PDK root."""
from pathlib import Path
from .generate import ALL_NAMES, build, cdl
from .gds import write_gds
from .lef import generate as cell_lef
from .verilog import write as write_verilog
from generators.digital.techlef.generate import generate as tech_lef

LIBRARY = 'zpdk45_std'
VERILOG_VIEW = Path('verilog')/(LIBRARY+'.v')


def install(out, *, names=ALL_NAMES):
    out = Path(out)
    names = tuple(names)
    library = out/'libs.ref'/LIBRARY
    cells = tuple(build(name) for name in names)
    for view in ('gds', 'lef', 'cdl'):
        (library/view).mkdir(parents=True, exist_ok=True)
    for cell in cells:
        write_gds(cell, library/'gds'/(cell.name+'.gds'))
        (library/'lef'/(cell.name+'.lef')).write_text(cell_lef((cell,)))
        (library/'cdl'/(cell.name+'.cdl')).write_text(cdl(cell))
    (library/'lef'/(LIBRARY+'.lef')).write_text(cell_lef(cells))
    (library/'cdl'/(LIBRARY+'.cdl')).write_text(''.join(cdl(cell) for cell in cells))
    write_verilog(library/VERILOG_VIEW, names)
    tech = out/'libs.tech/lef'
    tech.mkdir(parents=True, exist_ok=True)
    (tech/'zpdk45.tech.lef').write_text(tech_lef())
    return library
