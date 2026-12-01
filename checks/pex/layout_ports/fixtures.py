# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Saved drawing, schematic and placement fixtures for the layout-port check."""
from dataclasses import dataclass
import json
from pathlib import Path
import random
import sys

from klayout import db

from checks.common import ROOT, command, write_json
from checks.guide import pages
from generators.pcells.tapvia import Inputs
from generators.pex.layout_ports import LayoutPortUnavailable


@dataclass(frozen=True)
class Case:
    gds: Path
    schematic: Path
    placements: Path
    cell: str
    pins: tuple
    devices: dict
    labels: dict


def placement(inputs, transform):
    return dict(origin_nm=[float(value * inputs.dbu_nm) for value in
                           (transform.disp.x, transform.disp.y)],
                rotation=transform.angle, mirror=transform.is_mirror())


def write_placements(path, instances):
    write_json(path, dict(schema_version=1, instances=instances))


def guide(work, kit):
    """Run the guide drawing and schematic blocks verbatim against the kit."""
    work.mkdir(exist_ok=True)
    page = ROOT/'docs/guide'/pages.OWN_LAYOUT
    blocks = dict(pages.blocks(page.read_text(), page.name))
    source = work/'build/own-layout'
    source.mkdir(parents=True, exist_ok=True)
    draw = blocks['own-layout-draw'].split("python - <<'PYTHON'\n", 1)[1].rsplit('PYTHON\n', 1)[0]
    spice = blocks['own-layout-schematic'].split("<<'SPICE'\n", 1)[1].rsplit('SPICE\n', 1)[0]
    gds = source/'inverter.gds'
    gds.unlink(missing_ok=True)
    command(['env', f'PDK_ROOT={kit.parent}', f'PDK={kit.name}', sys.executable, '-B', '-c', draw],
            work/'draw.log', cwd=work)
    if not gds.is_file():
        raise LayoutPortUnavailable(f'guide drawing did not write {gds.relative_to(work)}')
    (source/'inverter.spice').write_text(spice)
    inputs = Inputs(kit)
    origins = dict(XN=(0, -1300, 0, False), XP=(0, -1300, 4000, True))
    instances = {name: dict(mos=placement(inputs, db.Trans(0, mirror, x, y)),
                            tap=placement(inputs, db.Trans(0, mirror, tx, y)))
                 for name, (x, tx, y, mirror) in origins.items()}
    positions = work/'placement.json'
    write_placements(positions, instances)
    # Exact DBU coordinates for the guide's independent drawing.
    nmos = dict(D=('OUT', (610, -20, 880, 250)), G=('IN', (270, 1130, 540, 1400)),
                S=('VSS', (-20, -20, 250, 250)), B=('VSS', (-1320, -20, -770, 530)))
    pmos = dict(D=('OUT', (610, 3750, 880, 4020)), G=('IN', (270, 1800, 540, 2070)),
                S=('VDD', (-20, 3750, 250, 4020)), B=('VDD', (-1320, 3470, -770, 4020)))
    labels = dict(IN=('metal1', 400, 1600), OUT=('metal1', 1460, 1600),
                  VDD=('metal1', -600, 3900), VSS=('metal1', -600, 100))
    devices = dict(XN=('nfet_core', 400, 100, nmos), XP=('pfet_core', 800, 100, pmos))
    return Case(gds, source/'inverter.spice', positions,
                'MY_INV', ('IN', 'OUT', 'VDD', 'VSS'), devices, labels)


def box_tuple(box):
    return box.left, box.bottom, box.right, box.top


def center(box):
    p = box.center()
    return p.x, p.y


def moved(transform, point):
    p = transform * db.Point(*point)
    return p.x, p.y


@dataclass
class Stage:
    cell: db.Cell
    devices: dict
    positions: dict
    anchors: dict


class Drawing:
    def __init__(self, kit, name):
        from generators.pcells import zpdk45_pcells

        self.inputs = Inputs(kit)
        self.pcells = zpdk45_pcells
        self.pcells.register(db, kit)
        self.layout = db.Layout()
        self.layout.dbu = float(self.inputs.dbu_nm / 1000)
        self.top = self.layout.create_cell(name)
        self.stages = []

    def layer(self, name, purpose='drawing'):
        layer = self.inputs.layers[name]
        return self.layout.layer(layer['gds_layer'], layer['purposes'][purpose])

    def box(self, cell, layer, box):
        cell.shapes(self.layer(layer)).insert(box)

    def draw_wire(self, cell, layer, start, end, half=150):
        x, y = start
        u, v = end
        assert x == u or y == v, 'fixture wires must be orthogonal'
        self.box(cell, layer, db.Box(min(x, u) - half, min(y, v) - half,
                                    max(x, u) + half, max(y, v) + half))

    def label(self, name, layer, point):
        self.top.shapes(self.layer(layer, 'label')).insert(db.Text(name, *point))

    def drop(self, via, point):
        x, y = point
        half = int(self.inputs.value('cut_size', via) / 2)
        self.box(self.top, via, db.Box(x - half, y - half, x + half, y + half))

    def place(self, cell, kind, parameters, at):
        pcell = self.pcells.create(self.layout, kind, parameters)
        cell.insert(db.CellInstArray(pcell.cell_index(), at))
        return pcell

    def stage(self, suffix, sizes, input_net, output_net, *, separate_sources=False):
        cell = self.layout.create_cell('STAGE_' + suffix)
        nw, pw = (int(w / self.inputs.dbu_nm) for w, _ in sizes)
        p_y = nw + pw + 2200
        devices, positions, pads, anchors = {}, {}, {}, {}
        for prefix, kind, size, y, mirror, tap_kind, well, supply in (
            ('XN', 'nfet_core', sizes[0], 0, False, 'ptap', 'pwell', 'VSS'),
            ('XP', 'pfet_core', sizes[1], p_y, True, 'ntap', 'nwell', 'VDD'),
        ):
            name = prefix + suffix
            width, length = size
            at = db.Trans(0, mirror, 0, y)
            tap_at = db.Trans(0, mirror, -1600, y)
            mos = self.place(cell, kind, dict(W=width, L=length, NF=1, M=1), at)
            body = self.place(cell, 'tap', dict(kind=tap_kind, W=300, L=300), tap_at)
            pwell = mos.bbox(self.layer(well))
            twell = body.bbox(self.layer(well))
            self.box(cell, well, pwell.transformed(at) + twell.transformed(tap_at))

            # Identify access shapes directly on the native PCell variant.
            # S and D sit at the channel base and G is above both.
            metal = self.layer('metal1')
            source, drain, gate = sorted((s.box for s in mos.shapes(metal).each()),
                                         key=lambda b: (b.bottom, b.left))
            body_pad, = (s.box for s in body.shapes(metal).each())
            local = {terminal: box.transformed(at)
                     for terminal, box in (('D', drain), ('G', gate), ('S', source))}
            local['B'] = body_pad.transformed(tap_at)
            source_net = supply
            if separate_sources:
                source_net = prefix[1] + 'SRC'
                anchors[source_net] = center(local['S'])
            else:
                self.draw_wire(cell, 'metal1', (center(local['B'])[0], center(local['S'])[1]),
                               center(local['S']))
            pads[prefix] = local
            positions[name] = at, tap_at
            terminals = dict(zip(('D', 'G', 'S', 'B'),
                                 (output_net, input_net, source_net, supply), strict=True))
            devices[name] = kind, width, length, {t: (n, local[t]) for t, n in terminals.items()}

        ng, pg = (center(pads[name]['G']) for name in ('XN', 'XP'))
        self.draw_wire(cell, 'metal1', ng, pg)
        nd, pd = (center(pads[name]['D']) for name in ('XN', 'XP'))
        drain_x = max(nd[0], pd[0]) + 1400
        for drain in (nd, pd):
            self.draw_wire(cell, 'metal1', drain, (drain_x, drain[1]))
        self.draw_wire(cell, 'metal1', (drain_x, nd[1]), (drain_x, pd[1]))
        middle = (ng[1] + pg[1]) // (2 * int(self.inputs.grid)) * int(self.inputs.grid)
        anchors.update({input_net: (ng[0], middle), output_net: (drain_x, middle),
                        'VSS': center(pads['XN']['B']), 'VDD': center(pads['XP']['B'])})
        return Stage(cell, devices, positions, anchors)

    def add_stage(self, stage, at):
        self.top.insert(db.CellInstArray(stage.cell.cell_index(), at))
        self.stages.append((stage, at))
        return {name: moved(at, point) for name, point in stage.anchors.items()}

    def save(self, work, pins, labels, *, reverse=False):
        work.mkdir(exist_ok=True)
        devices, instances = {}, {}
        for stage, transform in self.stages:
            for name, (mos_at, tap_at) in stage.positions.items():
                instances[name] = dict(mos=placement(self.inputs, transform * mos_at),
                                       tap=placement(self.inputs, transform * tap_at))
            for name, (kind, width, length, terminals) in stage.devices.items():
                devices[name] = kind, width, length, {
                    t: (n, box_tuple(box.transformed(transform))) for t, (n, box) in terminals.items()}
        for name, (layer, x, y) in labels.items():
            self.label(name, layer, (x, y))
        cell = self.top.name
        self.top.flatten(True)
        gds, spice, positions = (work/name for name in ('layout.gds', 'schematic.spice', 'placement.json'))
        self.layout.write(str(gds))
        names = tuple(devices)
        schematic_order = tuple(reversed(names)) if reverse else names
        placement_order = names[1:] + names[:1] if reverse else names
        cards = [f'.subckt {cell} {" ".join(pins)}']
        for name in schematic_order:
            kind, w, l, terminals = devices[name]
            nodes = ' '.join(terminals[t][0] for t in ('D', 'G', 'S', 'B'))
            cards.append(f'{name} {nodes} {kind}_x w={w}n l={l}n nf=1 m=1')
        spice.write_text('\n'.join([*cards, f'.ends {cell}', '']))
        write_placements(positions, {name: instances[name] for name in placement_order})
        return Case(gds, spice, positions, cell, pins, devices, labels)


def two_stage(work, kit, *, move=False):
    sizes = ((400, 100), (800, 100))
    drawing = Drawing(kit, 'TWO_STAGE')
    a = drawing.add_stage(drawing.stage('1', sizes, 'IN', 'MID'), db.Trans())
    at = db.Trans(2, True, 21000, 0) if move else db.Trans(0, False, 12000, 0)
    b = drawing.add_stage(drawing.stage('2', sizes, 'MID', 'OUT'), at)
    for supply in ('VSS', 'VDD'):
        drawing.draw_wire(drawing.top, 'metal2', a[supply], b[supply])
        for point in (a[supply], b[supply]):
            drawing.drop('via1', point)
    for point in (a['MID'], b['MID']):
        drawing.drop('via1', point)
        drawing.drop('via2', point)
        drawing.draw_wire(drawing.top, 'metal2', point, point)
    drawing.draw_wire(drawing.top, 'metal3', a['MID'], b['MID'])
    middle = tuple((a_coord + b_coord) // 10 * 5 for a_coord, b_coord in zip(a['MID'], b['MID']))
    labels = dict(IN=('metal1', *a['IN']), OUT=('metal1', *b['OUT']),
                  VSS=('metal2', *a['VSS']), VDD=('metal2', *a['VDD']),
                  MID=('metal3', *middle))
    return drawing.save(work, ('VSS', 'OUT', 'IN', 'VDD'), labels, reverse=move)


def range_cases(work, kit):
    """Check all orientations, all W/L corners and seeded interior grid points."""
    inputs = Inputs(kit)
    randomizer = random.Random(671)
    for rotation in range(4):
        for mirror in (False, True):
            index = 2 * rotation + mirror
            sizes = []
            for kind in ('nfet_core', 'pfet_core'):
                contract = json.loads((kit/'devices'/f'{kind}.json').read_text())
                pair = []
                for axis, bit in (('W', 1), ('L', 2)):
                    bounds = contract['parameters'][axis]
                    grid_nm = inputs.resolve(bounds['grid'])
                    low, high = (int(inputs.resolve(bounds[key]) / grid_nm) for key in ('min', 'max'))
                    point = ((high if index & bit else low) if index < 4
                             else randomizer.randrange(low + 1, high))
                    # The kit grid is exactly representable in the SPICE literals.
                    pair.append(float(point * grid_nm))
                sizes.append(tuple(pair))
            drawing = Drawing(kit, f'RANGE_{index}')
            at = db.Trans(rotation, mirror, (index + 1) * 2530, -1870)
            separate = index == 7
            stage = drawing.stage('1', sizes, 'IN', 'OUT', separate_sources=separate)
            anchors = drawing.add_stage(stage, at)
            labels = {name: ('metal1', *point) for name, point in anchors.items()}
            pins = ('IN', 'VDD', 'OUT', 'VSS') + (('PSRC', 'NSRC') if separate else ())
            yield drawing.save(work/f'range-{index}', pins, labels)
