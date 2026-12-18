# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Attach MOS and wire loads to physical nodes of the LVS-matched macro.

R uses KLayout SquareCounting on persisted poly, contacts, metal and vias.
C uses the column's isolated-wire envelope: area over the next lower plane
plus fringe along the boundaries. Distributed ports represent routed nets.
Within a standard cell or the two feedback nets of a site, wire C is lumped.
Supplies and body ties are equipotential. The external DOUT load is a bench
component. No process-specific directory or example-design JSON is needed.
"""
from collections import defaultdict
from functools import lru_cache


@lru_cache(None)
def diffusion(kind, width, length):
    """Integrate the isolated OD lobes including narrow-device contact flares."""
    import klayout.db as db
    from generators.pcells.mos import mos
    from generators.pcells.tapvia import Inputs

    tech = Inputs()
    device = mos(kind, W=width, L=length, NF=1, M=1)

    def region(layer):
        return db.Region([db.Box(r.x1, r.y1, r.x2, r.y2) for r in device.rectangles
                          if r.layer == tech.layers[layer]['gds_layer']])

    lobes = sorted((p.area(), p.perimeter()) for p in (region('active')-region('poly')).merged().each())
    if len(lobes) != 2 or lobes[0] != lobes[1]:
        raise ValueError('Expected symmetric isolated diffusion')
    scale = tech.dbu_nm / 10**9
    return lobes[0][0]*scale**2, lobes[0][1]*scale


class Circuit:
    """Flatten the schematic while retaining local-to-physical port bindings."""
    def __init__(self, core):
        from examples.sram.bit.bench import ACCESS
        from examples.sram.tile.layout import center
        from generators.klayout.netlist_ref import subcircuits
        from generators.pcells.mos import mos
        from generators.sram.core.schematic import render

        self.points = defaultdict(dict)
        self.cards = []
        self.master = core.contract.data['master']
        self.terminals = core.contract.terminals
        self.defs = subcircuits(render(core.contract))[0]
        for net, (layer, x, y) in core.labels.items():
            self.points[net][net] = (layer, x, y)
        for ident, (net, layer, (x, y)) in core.contacts.items():
            if net not in ('VDD', 'VSS') and ident[0] != 'Xarray':
                self.points[net]['_'.join(ident)] = (layer, x, y)
        for instance, (cell, x, y, binding) in core.logic.items():
            for _, _, pin, dx, dy in cell.labels:
                if pin not in binding:
                    net = instance + '_' + pin
                    self.points[net][net] = ('metal1', x+dx, y+dy)
            self.add_devices(instance, cell.name, binding)
        for instance, *values, name in self.defs[self.master.lower()][2]:
            if name == 'SRAM_COLUMN':
                self.add_devices(instance, name, dict(zip(self.defs[name.lower()][1], values)))

        # Locate the access devices from both physical gate contacts. Recover
        # their source landings and channel centres before applying reflections.
        site = core.array.site
        size = mos('nfet_core', W=ACCESS[0], L=ACCESS[1], NF=1, M=1)
        gx, gy = center(size.terminals['G'][0])
        sx, sy = center(size.terminals['S'][0])
        poly = core.tech.layers['poly']['gds_layer']
        finger = next(r for r in size.rectangles if r.layer == poly)
        channel = ((finger.x1+finger.x2)//2, int(ACCESS[0]/core.tech.dbu_nm)//2)
        cut = core.tech.layers['contact']['gds_layer']
        gates = sorted(center(r) for r in site.rectangles if r.layer == cut and center(r)[1] == site.wordline)
        if len(gates) != 2:
            raise ValueError('Missing physical access gate contact')
        ox, oy = core.array_origin
        for placement in core.array.placements:
            row, col = placement.row, placement.column
            instance = f'Xsite{row}{col}'
            binding = dict(WL=f'WL{row}', BL=f'BL{col}', BLB=f'BLB{col}', VDD='VDD', VSS='VSS')
            for local in ('Q', 'QB'):
                net = binding[local] = f'{local}{row}{col}'
                layer, x, y = core.array.probes[net]
                self.points[net][net] = (layer, ox+x, oy+y)
            for bitline, name, (x, y) in zip(('BL','BLB'), ('Mqaccess','Mqbaccess'), gates):
                for local, term, layer, (dx, dy) in (
                        (bitline, 'S', 'metal1', (sx, sy)), ('WL', 'G', 'poly', channel)):
                    px, py = placement.point(x-gx+dx, y-gy+dy)
                    self.points[binding[local]][f'{instance}_{name}_{term}'] = (layer, ox+px, oy+py)
            self.add_devices(instance, 'SRAM_BIT', binding)

    def add_devices(self, instance, master, binding):
        from generators.digital.stdcells.junction import decimal

        for name, d, g, s, b, model, *params in self.defs[master.lower()][2]:
            params = [p.split('=')[0].upper()+'='+p.split('=')[1] for p in params]
            values = dict(p.split('=') for p in params)
            if values['NF'] != '1' or values['M'] != '1':
                raise ValueError('Unexpected finger count or multiplicity')
            if 'AS' not in values:
                area, perimeter = diffusion(model, int(values['W'][:-1]), int(values['L'][:-1]))
                for term in ('S', 'D'):
                    params.extend(['A'+term+'='+decimal(area), 'P'+term+'='+decimal(perimeter)])
            nets, ports = [], []
            for local, term in zip((d,g,s,b), 'DGSB'):
                net = binding.get(local, instance+'_'+local)
                options = self.points.get(net, {})
                key = next((k for k in (f'{instance}_{name}_{term}', f'{instance}_{local}', net)
                            if k in options), None)
                if key is None:
                    raise ValueError(f'Missing physical port for {instance}/{name}/{term}: {net}')
                nets.append(net)
                ports.append(key)
            self.cards.append((instance+'_'+name, nets, ports, model, params))

    def junction_cdl(self):
        return '\n'.join(' '.join(['M'+name, *nets, model, *params])
                         for name, nets, _, model, params in self.cards)

    def loaded(self, networks):
        from generators.digital.liberty.config import corner_cdl

        lines = ['.subckt '+self.master+' '+' '.join(self.terminals)]
        aliases = {}
        for i, (net, points) in enumerate(self.points.items()):
            if net in ('VDD', 'VSS'):
                aliases.update(dict.fromkeys(points, net))
                continue
            network = networks[net]
            ids = network['ports']
            names = {n: f'rc{i}_{n}' for n in ids.values()}
            names[ids[net]] = net
            for j, (a, b, ohms) in enumerate(network['edges']):
                left, right = (names.setdefault(n, f'rc{i}_{n}') for n in (a,b))
                lines.append(f'R{i}_{j} {left} {right} {ohms:.12g}')
            for j, (node, ff) in enumerate(network['caps_ff']):
                lines.append(f'C{i}_{j} {names[node]} VSS {ff:.12g}f')
            aliases.update({key: names[ids[key]] for key in points})
        for name, _, ports, model, params in self.cards:
            lines.append(' '.join(['M'+name, *(aliases[key] for key in ports), model, *params]))
        lines.append('.ends '+self.master)
        return corner_cdl('\n'.join(lines)+'\n', 'tt'), aliases


def cap_coefficients(core):
    """Plate fF/DBU² and edge fF/DBU, for the nominal isolated cross section."""
    from generators.pex.coefficients import Coefficients, coefficients, SETTINGS

    provider = Coefficients()
    dbu = float(core.tech.dbu_nm)
    result = {}
    for layer, below in zip(('poly','metal1','metal2','metal3','metal4'),
                            ('substrate','poly','metal1','metal2','metal3')):
        env = provider.environment(layer, below)[2]
        width = float(core.tech.value('width', layer))*dbu
        total = coefficients(env, [width], **SETTINGS)['total'][0]
        plate = env.plates(width)[0]
        result[layer] = [plate*1e6*dbu**2/width, (total-plate)*1e6*dbu/2]
    return result


def capacitance_tiles(region, active, layer, coeff, pitch):
    """Distribute area and exposed perimeter once over merged GDS geometry."""
    import pya
    # Split on route length even when the shape has no intermediate via.
    # A perimeter belongs to the merged polygon, never to a partition seam.
    boundary = region.edges()
    field = region - active if layer == 'poly' else region
    for poly in region.decompose_trapezoids_to_region().each():
        box = poly.bbox()
        if not poly.is_box():
            raise ValueError('Nonrectangular wire decomposition')
        horizontal = box.width() >= box.height()
        lo, hi = (box.left, box.right) if horizontal else (box.bottom, box.top)
        for start in range(lo, hi, pitch):
            end = min(start+pitch, hi)
            piece = (pya.Box(start, box.bottom, end, box.top) if horizontal
                     else pya.Box(box.left, start, box.right, end))
            area = (pya.Region(piece) & field).area()
            # Intersect the physical outline with the tile edges. A box edge
            # on an internal decomposition seam contributes no physical edge.
            edge = (boundary & pya.Edges(piece)).length()
            ff = area*coeff[0] + edge*coeff[1]
            if ff:
                yield piece, ff


def native_loads(request, report):
    """Runs in KLayout's Python 3.9 interpreter on the matched LVS database."""
    import pya
    from generators.pex import extract
    from generators.pex.spice_writer import Port, native_network

    tech = extract.technology()
    database = pya.LayoutVsSchematic()
    database.read(str(report))
    layers = {n:database.layer_by_name('conducting_poly' if n == 'poly' else n)
              for n in ('poly','contact','metal1','via1','metal2','via2','metal3','via3','metal4')}
    # Gate area is absent from sd_active; read drawn OD to avoid counting
    # the intrinsic channel plate as wire capacitance.
    gds = pya.Layout()
    gds.read(request['gds'])
    active = pya.Region(gds.top_cell().begin_shapes_rec(gds.layer(*request['active_layer']))).merged()
    result = {}
    grid = int(tech['grid_nm']/tech['dbu_nm'])
    for net, points in request['points'].items():
        if net in ('VDD', 'VSS'):
            continue
        layer, x, y = points[net]
        physical = database.probe_net(layers[layer], pya.Point(x, y))
        if physical is None:
            raise ValueError('Unconnected '+net)
        for key, (layer, x, y) in points.items():
            probe = database.probe_net(layers[layer], pya.Point(x, y))
            if probe is None or probe.cluster_id != physical.cluster_id:
                raise ValueError(f'{net}: {key} is not connected to its physical net')
        geo = {}
        for layer, native in layers.items():
            region = database.shapes_of_net(physical, native).merged()
            if not region.is_empty():
                geo[layer] = region
        if 'contact' in geo:
            geo['contact'] = geo['contact'].interacting(geo.get('poly', pya.Region()))
        ports = {}
        weights = defaultdict(float)

        def port(key, layer, rect):
            ports[key] = Port(key, net, layer, rect)

        def square(x, y):
            return (x, y, x+grid, y+grid)

        for key, (layer,x,y) in points.items():
            port(key, layer, square(x,y))
        for layer, coeff in request['coefficients'].items():
            if layer not in geo:
                continue
            for box, ff in capacitance_tiles(geo[layer], active, layer, coeff, request['pitch']):
                key = net
                if len(points) > 1:
                    x = max(box.left, min(box.right-grid, box.center().x//grid*grid))
                    y = max(box.bottom, min(box.top-grid, box.center().y//grid*grid))
                    key = f'cap_{layer}_{x}_{y}'
                    port(key, layer, square(x, y))
                weights[key] += ff
        if len(points) == 1:
            edges, ids = [], {net:0}
        else:
            try:
                edges, ids = native_network(geo, list(ports.values()), tech, kit_version=(5, 5))
            except ValueError as exc:
                raise ValueError(f'{net}: {exc}') from exc
        caps = defaultdict(float)
        for key, value in weights.items():
            caps[ids[key]] += value
        result[net] = dict(edges=edges, ports={key: ids[key] for key in points},
                           caps_ff=sorted(caps.items()))
        # Retain the physical ends selected for an independent two-port solve.
        for path, start, end in request.get('compare', {}).get(net, []):
            probe = [(p.layer, pya.Polygon(pya.Box(*p.rect))) for p in (ports[start], ports[end])]
            result[net].setdefault('two_port', {})[path] = extract.net_resistance(geo, probe, tech, kit_version=(5, 5))
    return result

