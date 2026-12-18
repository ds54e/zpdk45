# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The IO abstracts and netlists share the ports and dimensions of the GDS."""
from collections import defaultdict
from pathlib import Path
from generators.klayout.release import installed_text, kit_version

from generators.digital.stdcells import gds
from generators.digital.stdcells.junction import decimal
from generators.digital.stdcells.lef import antenna_lines, box, cdl_antenna_areas, difference, intersection
from generators.pcells.tapvia import ROOT

from .catalog import CELLS, LEGACY_CELLS, Kind
from .cells import Diode, SPECS, build
from .frame import CORE_METAL, DIODE_METAL, Frame
from .logic import LOGIC_PORTS

LIBRARY = 'zpdk45_io'
SITE = 'zpdk45_io_site'
CORNER_SITE = 'zpdk45_io_corner_site'
QUARTER_TURN = f'R{90}'
USES = {pin.name: pin.use for spec in LEGACY_CELLS.values() for pin in spec.terminals
        if pin.use != 'SIGNAL'}

def direction(name, pin, *, cell_catalog=CELLS):
    if name in cell_catalog:
        try:
            return cell_catalog[name].terminal(pin).direction.value
        except StopIteration:
            raise ValueError(f'{name}: unknown LEF pin {pin}') from None
    return LOGIC_PORTS.get(name, {}).get(pin, 'INOUT')

def cell_site(name, *, cell_catalog=CELLS):
    if name in cell_catalog and cell_catalog[name].kind == Kind.SHIFTER:
        return None
    return CORNER_SITE if name == 'IO_CORNER' or name.startswith('IO_CORNER_') else SITE

def write_gds(cell, path, *, root=ROOT, library=LIBRARY):
    data = gds.encode(cell, root=root)
    # The standard-cell writer fixes LIBNAME. Change only that GDS record.
    old = gds._string(2, 'zpdk45_std')
    if old not in data:
        raise ValueError('Missing GDS library record')
    Path(path).write_bytes(data.replace(old, gds._string(2, library), 1))

def _wide_pin_access(boxes, drawing, tiers):
    """Keep drawn metal on its pin when clipping it loses a spacing tier."""
    def spacing(bounds):
        x1, y1, x2, y2 = bounds
        width, run = sorted((x2 - x1, y2 - y1))
        return max((gap for w, length, gap in tiers if width > w and run > length), default=0)

    promoted = {}
    for pin in boxes:
        clipped_spacing = spacing(pin)
        for drawn in drawing:
            if intersection(drawn, pin) == pin and spacing(drawn) > clipped_spacing:
                promoted[drawn] = None
    return [pin for pin in boxes if not any(intersection(pin, p) == pin for p in promoted)] + list(promoted)

def wide_spacing_tiers(inputs):
    """Return each routing layer's width, run and spacing thresholds in database units."""
    tiers = defaultdict(list)
    for rule in inputs.rules:
        if rule['kind'] == 'wide_space':
            conditions = rule['conditions']
            spacing = inputs.rule_dbu(rule)
            for layer in rule['layers']:
                tiers[layer].append((conditions['width_gt_nm'] / inputs.dbu_nm,
                                     conditions['length_gt_nm'] / inputs.dbu_nm, spacing))
    return tiers

def lef(cells, *, root=ROOT, specs=SPECS, uses=USES, cdls=None, cell_catalog=CELLS, selected=None):
    cells = tuple(cells)
    frame = Frame(root)
    i = frame.inputs
    selected = kit_version(Path(root) / 'tech') if selected is None else selected

    def um(dbu):
        return decimal(dbu * i.dbu_nm / 1000)

    def rect(bounds):
        return '      RECT ' + ' '.join(map(um, bounds)) + ' ;'

    metals = {info['gds_layer']: name for name, info in i.layers.items()
              if name.startswith('metal')}
    tiers = wide_spacing_tiers(i) if selected >= (6, 0) else {}
    out = ['# Project-generated predictive IO abstracts.', 'VERSION 5.8 ;',
           'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;',
           'UNITS', f'  DATABASE MICRONS {int(1000 / i.dbu_nm)} ;', 'END UNITS']
    sites = {cell.name: cell_site(cell.name, cell_catalog=cell_catalog) for cell in cells}
    for site in dict.fromkeys(site for site in sites.values() if site is not None):
        out += [f'SITE {site}', '  CLASS PAD ;', f'  SYMMETRY {QUARTER_TURN} ;',
                f'  SIZE {um(frame.pitch)} BY {um(frame.pitch)} ;', f'END {site}']
    for cell in cells:
        _, subclass, _ = specs[cell.name]
        site = sites[cell.name]
        out += [f'MACRO {cell.name}', f'  CLASS PAD {subclass} ;' if site else '  CLASS BLOCK ;',
                '  ORIGIN 0 0 ;', f'  SIZE {um(cell.width)} BY {um(cell.height)} ;',
                f'  SYMMETRY {QUARTER_TURN} ;']
        if site:
            out.append(f'  SITE {site} ;')
        areas = {}
        if selected >= (6, 0):
            signals = [pin.name for pin in cell.terminals
                       if pin.name not in ('PAD', 'ANA') and uses.get(pin.name, 'SIGNAL') == 'SIGNAL']
            if signals:
                text = cdl(cell) if cdls is None else cdls[cell.name]
                areas = cdl_antenna_areas(text, cell.name, signals, root=Path(root))
        drawing, exposed = defaultdict(list), defaultdict(list)
        for shape in cell.rectangles:
            if shape.layer in metals:
                drawing[metals[shape.layer]].append(box(shape))
        for pin in cell.terminals:
            pin_direction = direction(cell.name, pin.name, cell_catalog=cell_catalog)
            out += [f'  PIN {pin.name}', f'    DIRECTION {pin_direction} ;',
                    f'    USE {uses.get(pin.name, "SIGNAL")} ;']
            if pin.name in ('ANA', 'PAD'):
                diode, = (d for d in cell.devices if d.kind == 'dio_np')
                area = frame.dbu(diode.width_nm) * frame.dbu(diode.length_nm) * (i.dbu_nm / 1000)**2
                out.append(f'    ANTENNADIFFAREA {decimal(area)} LAYER {DIODE_METAL} ;')
            elif pin.name in areas:
                out += antenna_lines(areas[pin.name], pin.ports[0].layer)
            access = defaultdict(list)
            for port in pin.ports:
                access[port.layer].append(box(port.shape))
            for layer, boxes in access.items():
                if layer in tiers:
                    boxes = _wide_pin_access(boxes, drawing[layer], tiers[layer])
                out.append('    PORT')
                if layer == CORE_METAL:
                    out.append('      CLASS CORE ;')
                out += [f'      LAYER {layer} ;', *map(rect, boxes), '    END']
                exposed[layer].extend(boxes)
            out.append(f'  END {pin.name}')
        blocked = defaultdict(list)
        for layer, boxes in drawing.items():
            blocked[layer].extend(difference(boxes, exposed[layer]))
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

def install(out, *, selected=None):
    library = Path(out) / 'libs.ref' / LIBRARY
    cells = tuple(build(name) for name in SPECS)
    for view in ('gds', 'lef', 'cdl', 'verilog'):
        (library / view).mkdir(parents=True, exist_ok=True)
    for cell in cells:
        write_gds(cell, library / 'gds' / f'{cell.name}.gds')
        (library / 'lef' / f'{cell.name}.lef').write_text(lef((cell,), selected=selected))
        (library / 'cdl' / f'{cell.name}.cdl').write_text(cdl(cell))
        if cell.name in LOGIC_PORTS:
            (library / 'verilog' / f'{cell.name}.v').write_text(verilog(cell))
    (library / 'lef' / f'{LIBRARY}.lef').write_text(lef(cells, selected=selected))
    (library / 'cdl' / f'{LIBRARY}.cdl').write_text(''.join(map(cdl, cells)))
    (library / 'verilog' / f'{LIBRARY}.v').write_text(
        '\n'.join(verilog(cell) for cell in cells if cell.name in LOGIC_PORTS))
    for name in ('README.md', 'README.logic.md'):
        (library / name).write_text(installed_text('generators/io/'+name, selected=selected))
    return library
