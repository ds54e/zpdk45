# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The IO abstracts and netlists share the ports and dimensions of the GDS."""
from collections import defaultdict
from pathlib import Path
from generators.klayout.release import installed_text

from generators.digital.stdcells import gds
from generators.digital.stdcells.junction import decimal
from generators.digital.stdcells.lef import box, difference
from generators.pcells.tapvia import ROOT

from .cells import Diode, SPECS, build
from .frame import CORE_METAL, DIODE_METAL, Frame
from .logic import LOGIC_PORTS

LIBRARY = 'zpdk45_io'
SITE = 'zpdk45_io_site'
CORNER_SITE = 'zpdk45_io_corner_site'
USES = {'VSS': 'GROUND', 'VDD': 'POWER', 'CVSS': 'GROUND', 'CVDD': 'POWER'}


def direction(name, pin):
    return LOGIC_PORTS.get(name, {}).get(pin, 'INOUT')


def cell_site(name):
    return CORNER_SITE if name == 'IO_CORNER' else SITE


def write_gds(cell, path, *, root=ROOT):
    data = gds.encode(cell, root=root)
    # The standard-cell writer fixes LIBNAME. Change only that GDS record.
    old = gds._string(2, 'zpdk45_std')
    if old not in data:
        raise ValueError('Missing GDS library record')
    Path(path).write_bytes(data.replace(old, gds._string(2, LIBRARY), 1))


def lef(cells, *, root=ROOT):
    cells = tuple(cells)
    frame = Frame(root)
    i = frame.inputs

    def um(dbu):
        return decimal(dbu * i.dbu_nm / 1000)

    def rect(bounds):
        return '      RECT ' + ' '.join(map(um, bounds)) + ' ;'

    metals = {info['gds_layer']: name for name, info in i.layers.items()
              if name.startswith('metal')}
    out = ['# Project-generated predictive IO abstracts.', 'VERSION 5.8 ;',
           'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
           'UNITS', f'  DATABASE MICRONS {int(1000 / i.dbu_nm)} ;', 'END UNITS']
    for site in dict.fromkeys(cell_site(cell.name) for cell in cells):
        out += [f'SITE {site}', '  CLASS PAD ;', '  SYMMETRY R90 ;',
                f'  SIZE {um(frame.pitch)} BY {um(frame.pitch)} ;', f'END {site}']
    for cell in cells:
        _, subclass, _ = SPECS[cell.name]
        out += [f'MACRO {cell.name}', f'  CLASS PAD {subclass} ;', '  ORIGIN 0 0 ;',
                f'  SIZE {um(cell.width)} BY {um(cell.height)} ;',
                '  SYMMETRY R90 ;', f'  SITE {cell_site(cell.name)} ;']
        exposed = defaultdict(list)
        for pin in cell.terminals:
            out += [f'  PIN {pin.name}', f'    DIRECTION {direction(cell.name, pin.name)} ;',
                    f'    USE {USES.get(pin.name, "SIGNAL")} ;']
            if pin.name in ('ANA', 'PAD'):
                diode, = (d for d in cell.devices if d.kind == 'dio_np')
                area = frame.dbu(diode.width_nm) * frame.dbu(diode.length_nm) * (i.dbu_nm / 1000)**2
                out.append(f'    ANTENNADIFFAREA {decimal(area)} LAYER {DIODE_METAL} ;')
            access = defaultdict(list)
            for port in pin.ports:
                access[port.layer].append(box(port.shape))
            for layer, boxes in access.items():
                out.append('    PORT')
                if layer == CORE_METAL:
                    out.append('      CLASS CORE ;')
                out += [f'      LAYER {layer} ;', *map(rect, boxes), '    END']
                exposed[layer].extend(boxes)
            out.append(f'  END {pin.name}')
        blocked = defaultdict(list)
        for shape in cell.rectangles:
            if shape.layer in metals:
                layer = metals[shape.layer]
                blocked[layer].extend(difference([box(shape)], exposed[layer]))
        if any(blocked.values()):
            out.append('  OBS')
            for layer, boxes in blocked.items():
                if boxes:
                    out += [f'    LAYER {layer} ;', *map(rect, dict.fromkeys(boxes))]
            out.append('  END')
        out.append(f'END {cell.name}')
    return '\n'.join(out + ['END LIBRARY', ''])


def cdl(cell):
    pins = ' '.join(pin.name for pin in cell.terminals)
    out = [f'.subckt {cell.name} {pins}']
    for device in cell.devices:
        if isinstance(device, Diode):
            out.append(f'XCLAMP_{device.name} {device.anode} {device.cathode} {device.kind}'
                       f' W={device.width_nm} L={device.length_nm}')
        else:
            d = device
            junction = ' '.join(f'{key}={value}' for key, value in
                                zip(('AS', 'AD', 'PS', 'PD'), d.junction, strict=True))
            out.append(f'M{d.name} {d.drain} {d.gate} {d.source} {d.body} {d.kind}'
                       f' W={d.width_nm*d.fingers}n L={d.length_nm}n NF={d.fingers} M=1 {junction}')
    return '\n'.join(out + [f'.ends {cell.name}', ''])


def verilog(cell):
    pins = ', '.join(pin.name for pin in cell.terminals)
    signals = LOGIC_PORTS[cell.name]
    lines = [f'module {cell.name}({pins});', '  inout VSS, VDD;']
    lines.extend(f'  {role.lower()} {pin};' for pin, role in signals.items())
    if cell.name == 'IO_IN':
        lines.append('  assign Y = PAD;')
    elif cell.name == 'IO_OUT':
        lines.append('  assign PAD = A;')
    else:
        lines += ["  assign PAD = OE ? A : 1'bz;", '  assign Y = PAD;']
    return '\n'.join(lines + ['endmodule', ''])


def install(out):
    library = Path(out) / 'libs.ref' / LIBRARY
    cells = tuple(build(name) for name in SPECS)
    for view in ('gds', 'lef', 'cdl', 'verilog'):
        (library / view).mkdir(parents=True, exist_ok=True)
    for cell in cells:
        write_gds(cell, library / 'gds' / f'{cell.name}.gds')
        (library / 'lef' / f'{cell.name}.lef').write_text(lef((cell,)))
        (library / 'cdl' / f'{cell.name}.cdl').write_text(cdl(cell))
        if cell.name in LOGIC_PORTS:
            (library / 'verilog' / f'{cell.name}.v').write_text(verilog(cell))
    (library / 'lef' / f'{LIBRARY}.lef').write_text(lef(cells))
    (library / 'cdl' / f'{LIBRARY}.cdl').write_text(''.join(map(cdl, cells)))
    (library / 'verilog' / f'{LIBRARY}.v').write_text(
        '\n'.join(verilog(cell) for cell in cells if cell.name in LOGIC_PORTS))
    for name in ('README.md', 'README.logic.md'):
        (library / name).write_text(installed_text('generators/io/'+name))
    return library
