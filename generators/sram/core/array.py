# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The terminated storage array. Coordinates and landing points are in site DBU."""
from dataclasses import dataclass

from examples.sram.tile.layout import Drawing, Site
from generators.pcells.tapvia import Inputs
from generators.sram.contract import array_master as array_master
from generators.sram.contract import load_contract, validate_contract


@dataclass(frozen=True)
class Placement:
    row: int
    column: int
    width: int
    height: int

    def point(self, x, y):
        """Transform a site-local point, reflecting alternate columns and rows."""
        return (self.column * self.width + (self.width - x if self.column % 2 else x),
                self.row * self.height + (self.height - y if self.row % 2 else y))


class Array:
    """One tapped master, its placements, edge conductors and named probe points."""
    def __init__(self, contract=None):
        self.contract = load_contract() if contract is None else validate_contract(contract)
        self.master = array_master(self.contract)
        rows, columns = self.contract.data['words'], self.contract.data['bits_per_word']
        self.tech = Inputs()
        site = self.site = Site(self.tech)
        self.placements = tuple(Placement(r, c, site.width, site.height)
                                for r in range(rows) for c in range(columns))
        self.edges = Drawing(self.tech)
        self.pins = {}
        self.probes = {}
        width, height = columns * site.width, rows * site.height
        t = site.track

        for p in self.placements:
            for name, xy in zip(('Q', 'QB'), site.nodes, strict=True):
                self.probes[f'{name}{p.row}{p.column}'] = ('metal1', *p.point(*xy))

        # Extend the poly across both side boundaries to contacted M1 landings.
        left_column = [p for p in self.placements if p.column == 0]
        for p in left_column:
            _, y = p.point(0, site.wordline)
            for edge, x in ((0, -t), (width, width + t)):
                self.edges.wire('poly', (edge, y), (x, y))
                self.edges.cut('poly', 'contact', 'metal1', (x, y))
            self.pins[f'WL{p.row}'] = ('metal1', -t, y)

        # A shared row seam needs only one via on each side. Tie every stripe
        # of the same polarity together with a continuous M2 strap.
        for track, net in enumerate(('VSS', 'VDD'), start=1):
            ys = sorted({p.point(0, site.rails[net])[1] for p in left_column})
            for edge, sign in ((0, -1), (width, 1)):
                x = edge + sign * track * t
                self.edges.wire('metal2', (x, ys[0]), (x, ys[-1]))
                for y in ys:
                    self.edges.wire('metal3', (edge, y), (edge + sign * (5*t//2), y))
                    self.edges.vias((x, y), bottom=2)
            self.pins[net] = ('metal2', -track*t, ys[0])

        for p in self.placements:
            if p.row == 0:
                for net, bx in zip(('BL', 'BLB'), site.bitlines, strict=True):
                    x, _ = p.point(bx, 0)
                    for edge, y in ((0, -t), (height, height + t)):
                        self.edges.wire('metal2', (x, edge), (x, y))
                    self.pins[f'{net}{p.column}'] = ('metal2', x, -t)

    def write_gds(self, path):
        """Write the hierarchical array alone, including the physical node labels."""
        import klayout.db as db

        layout = db.Layout()
        layout.dbu = float(self.tech.dbu_nm / 1000)
        top = layout.create_cell(self.master)
        site = layout.create_cell('SITE')
        for cell, drawing in ((site, self.site), (top, self.edges)):
            for rect in drawing.rectangles:
                cell.shapes(layout.layer(rect.layer, rect.datatype)).insert(
                    db.Box(rect.x1, rect.y1, rect.x2, rect.y2))
        for p in self.placements:
            flip_x, flip_y = p.column % 2, p.row % 2
            trans = db.Trans(2 * flip_x, flip_x != flip_y, *p.point(0, 0))
            top.insert(db.CellInstArray(site.cell_index(), trans))
        self.label_gds(layout, top)
        options = db.SaveLayoutOptions()
        options.gds2_write_timestamps = False
        layout.write(str(path), options)

    def label_gds(self, layout, cell):
        import klayout.db as db

        for name, (layer, x, y) in (self.pins | self.probes).items():
            entry = self.tech.layers[layer]
            labels = cell.shapes(layout.layer(entry['gds_layer'], entry['purposes']['label']))
            labels.insert(db.Text(name, db.Trans(x, y)))
