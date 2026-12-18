# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Place the accepted sites and cells, and route the macro in integer DBU."""
from collections import defaultdict
from functools import lru_cache
from itertools import count
from math import ceil
from statistics import median_low

from examples.sram.tile.layout import Drawing, center
from generators.digital.stdcells.generate import build
from generators.klayout.netlist_ref import subcircuits
from generators.klayout.release import kit_version
from generators.pcells.mos import mos
from generators.pcells.tapvia import tap
from generators.sram.contract import load_contract
from generators.sram.core.array import Array
from generators.sram.core.schematic import READ_BUFFER, render

# Non-process GDS annotation used by the fixed-block abstract.
OUTLINE_LAYER = (1000, 0)


@lru_cache(None)
def standard(name):
    return build(name, rail_profile='full_140nm')


@lru_cache(None)
def signal_pins(name):
    cell = standard(name)
    pins = {}
    for _, _, label, x, y in cell.labels:
        for rect in cell.pins:
            if rect.x1 <= x <= rect.x2 and rect.y1 <= y <= rect.y2:
                pins[label] = center(rect)
    return pins


class Core(Drawing):
    """M1 clock links, M2 pin escapes, M3 row channels and M4 trunks."""
    def __init__(self, contract=None, *, selected=None):
        self.array = Array(load_contract() if contract is None else contract)
        super().__init__(self.array.tech)
        self.t = self.array.site.track
        self.contract = self.array.contract
        self.legacy = self.array.master == 'SRAM_ARRAY'
        if not self.legacy and (kit_version() if selected is None else selected) >= (6, 0):
            # Both bitline stripes enclose via1 vertically. Keep the pair uniform
            # and avoid facing square pads at every mirrored BL seam.
            site = self.array.site
            metal = self.tech.layers['metal2']['gds_layer']
            for row, x in enumerate(site.bitlines, 1):
                pad, = (r for r in site.rectangles if r.layer == metal and center(r) == (x, row*self.t))
                site.rectangles.remove(pad)
        self.pitch = 2 * self.t
        if not self.legacy:
            # Reserve a track even where two adjacent trunks have via landings.
            cut = int(self.tech.value('cut_size', 'via3'))
            pad = self.tech.landing('metal4', [('via3', (0, 0, cut, cut))])
            spacing = max(self.tech.value('width', 'metal4'), pad[2] - pad[0])
            self.pitch = self.track_span(spacing + self.tech.value('space', 'metal4'))
        defs, _ = subcircuits(render(self.contract))
        calls = defs[self.contract.data['master'].lower()][2]
        columns = [c for c in calls if c[-1] == 'SRAM_COLUMN']
        _, pins, devices = defs['sram_column']
        words = self.contract.data['words']
        bits = self.contract.data['bits_per_word']
        decoder = standard('AND3_X1')
        tap_width = standard('TAPCELL_X1').width
        self.labels = {}
        self.channel = defaultdict(list)
        self.rows = []
        self.fixed = defaultdict(list)
        self.wl_landings = {}
        self.contacts = {}
        self.logic = {}
        self.instances = []
        self.y = 0

        banks = {}
        for sensing in (False, True):
            for kind in ('nfet_core', 'pfet_core'):
                banks[sensing, kind] = [
                    d for d in devices if d[5] == kind and
                    (d[0].startswith(('Mtail', 'Minput', 'Mlatch', 'Mreset')) == sensing)]
        self.mos_pitch = 3*self.t
        if self.legacy:
            array_x = 100*self.t
            column_pitch = 24*self.t
            decoder_x = array_x - decoder.width - 9*self.t
        else:
            # Account for isolated devices, the tap and its well surround,
            # and the widest logic group assigned to one column.
            shapes = [r for d in devices for r in self.device_geometry(d).rectangles]
            clearance = max(self.tech.value('space', 'metal1'),
                            self.tech.value('space', 'active'))
            self.mos_pitch = self.track_span(max(r.x2 for r in shapes) -
                                             min(r.x1 for r in shapes) + clearance)
            bank_span = (max(map(len, banks.values())) + 1)*self.mos_pitch + 2*self.t
            hold_span = (2*standard('NAND2_X1').width + standard(READ_BUFFER).width +
                         tap_width + self.tech.rule('WELL.3'))
            column_pitch = self.track_span(max(
                self.array.site.width, bank_span,
                standard('AND2_X1').width + tap_width, hold_span))
            # Leave room for the decoder fan-in tracks on the outer side and
            # for the WL escapes and supply straps on the array side.
            decoder_x = (len(signal_pins(decoder.name)) - 1)*self.pitch
            array_x = self.track_span(decoder_x + decoder.width + tap_width + 6*self.t)

        # Short local clock nets stay on one row. The two devices of each
        # differential pair use the same orientation and routing layers.
        gates = {call[0][1:]:call for call in calls if not call[-1].startswith('SRAM_')}
        def logic(names, x=0, **kwargs):
            self.logic_row([gates.pop(name) for name in names], defs, x, **kwargs)

        logic(('sample_CS', 'sample_WE', 'invert_WE'))
        for bus, width in (('A', len(self.contract.port_bits['A'])), ('D', bits)):
            logic([f'{op}_{bus}{bit}' for bit in range(width) for op in ('sample', 'invert')])

        for op in ('write_zero', 'write_one'):
            logic([f'{op}{bit}' for bit in range(bits)],
                  90*self.t if self.legacy else array_x,
                  group_pitch=None if self.legacy else column_pitch)

        self.y += self.pitch  # Well spacing between the logic and column rows.
        for sensing in (False, True):
            if sensing:
                # Place the two delay paths next to their control gates and
                # SENSE next to its devices. Keep a well contact per group.
                phases = [gates.pop(name) for name in tuple(gates)
                          if name.startswith(('phase', 'sense_delay'))]
                taps = {'CK5'} if self.legacy else {net for call in gates.values() for net in call[1:-3]}
                self.logic_row(phases, defs, 0, tap_interval=3, clock_taps=taps)
                if words == 8:
                    # Keep ACCESS and READ_WINDOW near their consumers and
                    # place the precharge gate beside its clock tap.
                    controls = ('write', 'select_gate', 'select', 'read_window',
                                'release_precharge', 'sense_gate', 'evaluate')
                else:
                    controls = ('write', 'select', 'evaluate', 'release_precharge')
                logic(controls,
                      20*self.t if self.legacy else decoder_x)
            for polarity in ('nfet_core', 'pfet_core'):
                cards = banks[sensing, polarity]
                left = (98*self.t if self.legacy else array_x)
                for bit, call in enumerate(columns):
                    self.mos_bank(call[0], dict(zip(pins, call[1:-1])), cards,
                                  left+bit*column_pitch)
                self.finish_row(self.y+4*self.t)
        hold_cells = ('set', 'reset') if self.legacy else ('set', 'reset', 'output')
        holds = [f'{op}{bit}' for bit in range(bits) for op in hold_cells]
        if self.legacy:
            logic(holds, 96*self.t)
        else:
            logic(holds, array_x, tap_interval=len(hold_cells), group_pitch=column_pitch)
            logic(('qualify_ACCESS_LO', 'bank_ACCESS_LO', 'qualify_ACCESS_HI', 'bank_ACCESS_HI'),
                  decoder_x)

        self.array_origin = (array_x, self.y + (2*bits+3)*self.pitch)
        self.array_routes()
        # Align each decoder's output with the WL termination. Keep its M3
        # fan-in on the left of the array, clear of the storage feedback.
        for row in range(words):
            _, _, wy = self.array.pins[f'WL{row}']
            self.y = self.array_origin[1] + wy - signal_pins(decoder.name)['Y'][1]
            logic([f'decode{row}'], decoder_x)
        if gates:
            raise ValueError('Unplaced standard cells: '+', '.join(gates))
        self.finish_trunks()

    def track_span(self, size):
        return ceil(size / self.t)*self.t

    def stack(self, point, bottom, top):
        for i in range(bottom, top):
            cut = f'via{i}'
            size = int(self.tech.value('cut_size', cut))
            x, y = point
            h = size//(2*self.tech.grid)*self.tech.grid
            box = (x-h, y-h, x-h+size, y-h+size)
            self.box(cut, *box)
            for layer in (f'metal{i}', f'metal{i+1}'):
                left, low, right, high = self.tech.landing(layer, [(cut, box)])
                # Put the opposite-side enclosures along the routing axis.
                if layer == 'metal3':
                    low, high = box[1], box[3]
                if layer == 'metal2' and i == 2:
                    left, right = box[0], box[2]
                self.box(layer, left, low, right, high)

    def pin(self, net, xy, ident, *, cell_pin=False):
        self.contacts[ident] = (net, 'metal1', xy)
        if cell_pin:
            # Cell signal pins are on horizontal M1 buses. Use the required
            # two opposite enclosures along the bus, preserving its width.
            size = self.tech.rule('VIA1.1')
            h = size // 2
            enc = self.tech.rule('METAL1.4')
            x, y = xy
            box = (x-h, y-h, x+h, y+h)
            self.box('via1', *box)
            self.box('metal1', x-h-enc, y-h, x+h+enc, y+h)
            self.box('metal2', *self.tech.landing('metal2', [('via1', box)]))
        else:
            self.stack(xy, 1, 2)
        self.channel[net].append(xy)

    def finish_row(self, top):
        # Route over the devices. Track assignment follows trunk selection,
        # so disjoint spans can share a track without a long pin escape.
        self.rows.append((self.y, dict(self.channel)))
        tracks = 9 if self.legacy else len(self.channel)+1
        self.y = max(top+2*self.t, self.y+tracks*self.t)
        self.channel.clear()

    def logic_row(self, row, defs, x, tap_interval=1, group_pitch=None, clock_taps=()):
        tapcell = standard('TAPCELL_X1')
        clock_outputs = {}
        group_start = x
        first = row[0][0]
        for index, (instance, *connections, name) in enumerate(row, 1):
            cell = standard(name)
            self.instances.append((name, x, self.y))
            binding = dict(zip(defs[name.lower()][1], connections))
            self.logic[instance] = (cell, x, self.y, binding)
            for pin, (dx, dy) in signal_pins(name).items():
                if pin in ('VDD', 'VSS'):
                    continue
                xy = (int(x + dx//self.tech.grid*self.tech.grid), int(self.y + dy//self.tech.grid*self.tech.grid))
                net = binding[pin]
                if name == 'CLKBUF_X1':
                    if pin == 'Y' and index % tap_interval and index < len(row):
                        clock_outputs[net] = xy
                    if net in clock_outputs:
                        # Adjacent clock cells expose Y and A on the same M1
                        # track. Cross tap cells above M1 and lift external taps.
                        self.contacts[instance, pin] = (net, 'metal1', xy)
                        if pin == 'A':
                            self.wire('metal1', clock_outputs[net], xy)
                            self.labels[net] = ('metal1', *xy)
                        if pin != 'Y' or net not in clock_taps:
                            continue
                self.pin(net, xy, (instance, pin), cell_pin=True)
                if net in self.wl_landings:
                    self.channel[net].append(self.wl_landings[net])
            x += cell.width
            if index % tap_interval == 0 or index == len(row):
                self.instances.append((tapcell.name, x, self.y))
                x += tapcell.width
                if group_pitch is not None:
                    self.tap_rail_pins(first, tapcell, x)
                    if index != len(row):
                        group_start += group_pitch
                        x = group_start
                        first = row[index][0]
        if group_pitch is None:
            self.tap_rail_pins(first, tapcell, x)
        self.finish_row(self.y + tapcell.height)

    def tap_rail_pins(self, first, tapcell, x):
        for i, pin in enumerate(('VSS', 'VDD')):
            r = tapcell.pins[i]
            xy = (x - (i+1)*self.t, self.y + center(r)[1])
            self.pin(pin, xy, (first, pin))

    @staticmethod
    def device_geometry(card):
        _, _, _, _, _, kind, *params = card
        values = dict(p.lower().split('=') for p in params)
        return mos(kind, W=int(values['w'][:-1]), L=int(values['l'][:-1]),
                   NF=int(values['nf']), M=int(values['m']))

    def mos_bank(self, instance, binding, cards, left):
        t = self.t
        x, y = left, self.y
        for card in cards:
            name, drain, gate, source, body, *_ = card
            geom = self.device_geometry(card)
            self.place(geom.rectangles, x, y)
            for pin, local, escape in [('S', source, -t//4), ('D', drain, t//4), ('G', gate, 0)]:
                net = binding.get(local, instance + '_' + local)
                dx, dy = center(geom.terminals[pin][0])
                a = x+dx, y+dy
                b = a[0]+escape, a[1]
                self.wire('metal1', a, b)
                self.pin(net, b, (instance, name, pin))
                self.contacts[instance, name, pin] = (net, 'metal1', a)
            x += self.mos_pitch
        size = self.tech.resolve({'tap_minimum': True})
        kind = 'ptap' if cards[0][5] == 'nfet_core' else 'ntap'
        shapes = tap(kind=kind, W=size, L=size)
        self.place(shapes, x, y)
        dx, dy = center(next(r for r in shapes if r.layer == self.tech.layers['metal1']['gds_layer']))
        self.pin(binding[body], (x+dx, y+dy), (instance, kind))
        well = self.tech.tap_layers(kind)['well']
        self.box(well, left-t, y-t, x+2*t, y+3*t)

    def array_routes(self):
        ox, oy = self.array_origin
        t = self.t
        for name, (layer, dx, dy) in self.array.pins.items():
            start = (ox+dx, oy+dy)
            self.contacts['Xarray', name] = (name, layer, start)
            if name.startswith('BL'):
                y = oy - (2 + len(self.channel))*self.pitch
                self.wire('metal2', start, (start[0], y))
                self.stack((start[0], y), 2, 3)
                self.channel[name].append((start[0], y))
            else:
                x = ox - 4*t
                if name.startswith('WL'):
                    self.wire('metal1', start, (x, start[1]))
                    self.stack((x, start[1]), 1, 2)
                    self.wl_landings[name] = (x, start[1])
                    continue
                else:
                    # Existing M2/M3 via at the edge of the supply strap.
                    self.wire('metal3', start, (x, start[1]))
                self.fixed[name].append((start[1], [x]))
        for net, [(x, y)] in self.channel.items():
            self.fixed[net].append((y, [x]))
        self.channel.clear()

    def finish_trunks(self):
        spans = defaultdict(list)
        for bottom, nets in self.rows:
            for net, points in nets.items():
                xs = [x for x,_ in points]
                spans[net].append((bottom, min(xs), max(xs)))
        for net, landings in self.fixed.items():
            for y, (x,) in landings:
                spans[net].append((y,x,x))
        if not self.legacy:
            # The last permissible lane of each row bounds its M4 span.
            row_ends = {bottom: above for (bottom, _), (above, _) in
                        zip(self.rows, self.rows[1:])}
            row_ends[self.rows[-1][0]] = self.y
        # Choose the nearest available trunk to the median of the row spans.
        # Different nets may reuse an M4 column over disjoint row bands.
        trunks = {}
        occupied = defaultdict(list)
        for net, rows in sorted(spans.items(), key=lambda item:-len(item[1])):
            if len(rows)==1 and net not in self.contract.terminals:
                continue
            boundaries = sorted(x for _,a,b in rows for x in (a,b))
            preferred = boundaries[len(rows)-1]
            below_array = net.startswith('WL') or net in (
                'ACCESS','A0_Q','A1_Q','A0_B','A1_B','VDD','VSS')
            if not self.legacy:
                below_array = any(y >= self.array_origin[1] for y, _, _ in rows)
            ceiling = self.array_origin[0]-5*self.t if below_array else None
            if ceiling is not None:
                preferred = min(preferred,ceiling)
            base = round(preferred/self.pitch)
            ymin = -self.pitch if net in self.contract.terminals else min(r[0] for r in rows)
            ymax = max(r[0] for r in rows) + 20*self.t
            if not self.legacy:
                ymax = max(row_ends.get(y, y) for y, _, _ in rows) + self.t
            for distance in count():
                choices = (base,) if distance==0 else (base-distance, base+distance)
                free = [i for i in choices if (ceiling is None or i*self.pitch<=ceiling)
                        and not any(ymin<=hi and lo<=ymax for lo,hi in occupied[i])]
                if free:
                    track = free[0]
                    break
            occupied[track].append((ymin,ymax))
            trunks[net] = track*self.pitch

        landings = defaultdict(list)
        for index, (bottom, nets) in enumerate(self.rows):
            ceiling = self.rows[index+1][0] if index+1 < len(self.rows) else None
            lanes = defaultdict(list)
            for net, points in nets.items():
                xs = [x for x,_ in points]
                if net in trunks:
                    xs.append(trunks[net])
                a,b = min(xs),max(xs)
                # At most one lane per net is needed, even for complete overlap.
                levels = [bottom+j*self.t for j in range(1, len(nets)+1)
                          if ceiling is None or bottom+j*self.t < ceiling]
                target = median_low(sorted(y for _,y in points))
                y = next(y for y in sorted(levels,key=lambda v:abs(v-target))
                         if all(b+self.pitch<lo or hi+self.pitch<a for lo,hi in lanes[y]))
                lanes[y].append((a,b))
                for px,py in points:
                    self.wire('metal2',(px,py),(px,y))
                    self.stack((px,y),2,3)
                landings[net].append((y,xs))
        for net, pins in self.fixed.items():
            landings[net].extend((y,[*xs,trunks[net]]) for y,xs in pins)

        for net, rows in landings.items():
            for y, xs in rows:
                self.wire('metal3',(min(xs),y),(max(xs),y))
                if net in trunks:
                    self.stack((trunks[net],y),3,4)
            if net in trunks:
                x = trunks[net]
                ys = [y for y,_ in rows]
                low = -self.pitch if net in self.contract.terminals else min(ys)
                self.wire('metal4',(x,low),(x,max(ys)))
                self.labels[net] = ('metal4',x,low)
            else:
                y,xs = rows[0]
                self.labels[net] = ('metal3',xs[0],y)

    def write_gds(self, path, fault=None):
        import klayout.db as db

        if fault not in (None, 'crossed_wordline', 'removed_via'):
            raise ValueError('Unknown routing fault')
        layout = db.Layout()
        layout.dbu = float(self.tech.dbu_nm / 1000)
        top = layout.create_cell(self.contract.data['master'])

        def draw(cell, rects):
            for r in rects:
                cell.shapes(layout.layer(r.layer, r.datatype)).insert(db.Box(r.x1, r.y1, r.x2, r.y2))

        site = layout.create_cell('SITE')
        draw(site, self.array.site.rectangles)
        array = layout.create_cell(self.array.master)
        draw(array, self.array.edges.rectangles)
        for p in self.array.placements:
            mx, my = p.column % 2, p.row % 2
            trans = db.Trans(2*mx, mx != my, *p.point(0, 0))
            array.insert(db.CellInstArray(site.cell_index(), trans))
        if not self.legacy:
            self.array.label_gds(layout, array)
        top.insert(db.CellInstArray(array.cell_index(), db.Trans(*self.array_origin)))
        for name, x, y in self.instances:
            master = layout.cell(name)
            if master is None:
                master = layout.create_cell(name)
                draw(master, standard(name).rectangles)
            top.insert(db.CellInstArray(master.cell_index(), db.Trans(x, y)))
        draw(top, self.rectangles)

        if fault:
            self.apply_fault(layout, fault)
        for name, (layer, x, y) in self.labels.items():
            info = self.tech.layers[layer]
            top.shapes(layout.layer(info['gds_layer'], info['purposes']['label'])).insert(
                db.Text(name, x, y))
            if name in self.contract.terminals:
                half = int(self.tech.value('width', layer))//2
                top.shapes(layout.layer(info['gds_layer'], info['purposes']['pin'])).insert(
                    db.Box(x-half, y-half, x+half, y+half))
        bounds = top.bbox()
        top.shapes(layout.layer(*OUTLINE_LAYER)).insert(bounds)
        options = db.SaveLayoutOptions()
        options.gds2_write_timestamps = False
        layout.write(str(path), options)

    def apply_fault(self, layout, fault):
        """Mutate one layout in memory to exercise the LVS check."""
        import klayout.db as db

        top = layout.top_cell()
        if fault == 'crossed_wordline':
            bridge = Drawing(self.tech)
            x = self.array_origin[0]-4*self.t
            ys = [self.contacts['Xarray', n][2][1] for n in ('WL0', 'WL1')]
            bridge.wire('metal1', (x, ys[0]), (x, ys[1]))
            for r in bridge.rectangles:
                top.shapes(layout.layer(r.layer, r.datatype)).insert(db.Box(r.x1, r.y1, r.x2, r.y2))
        elif fault == 'removed_via':
            _, _, (x, y) = self.contacts['Xsample_CS', 'D']
            layer = self.tech.layers['via1']
            cuts = top.shapes(layout.layer(layer['gds_layer'], layer['purposes']['drawing']))
            cut, = [s for s in cuts.each() if s.bbox().contains(db.Point(x, y))]
            cut.delete()
        else:
            raise ValueError('Unknown routing fault')
