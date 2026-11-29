# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify the installed IO PCells by their serialized masks and wrapper values."""

from collections import Counter
from itertools import product
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import NamedTuple
import xml.etree.ElementTree as ET

from checks.common import ROOT, write_json
from checks.drc.runtime import invoke, items
from checks.models.thkox import bench
from checks.pcells.hvt import boxes, expect_failure, new_layout, region
from generators.klayout.generate import load_tech, reached_rules, rule_severity
from generators.klayout.manifest import executable
from generators.klayout.release import selected_body_modes

DEVICES = ('nfet_thkox', 'pfet_thkox')
# Independent terminal and rail expectations from the IO rail convention.
WIRING = {
    'nfet_thkox': ('pwell', 'nimplant', 'pimplant', 'VSS', 'LO_MIRROR_IN'),
    'pfet_thkox': ('nwell', 'pimplant', 'nimplant', 'VDDIO', 'HI_MIRROR_OUT'),
}
ARGS = ('as', 'ps', 'ad', 'pd')


def dimensions(contract, inputs):
    parameters = contract['parameters']
    w = parameters['W']
    start, stop, step = (inputs.resolve(w[key]) for key in ('min', 'max', 'grid'))
    lengths = parameters['L']['values']
    counts = {}
    for name in ('NF', 'M'):
        spec = parameters[name]
        assert spec['min'] == spec['max'], f'{name} must have one drawn value'
        counts[name] = spec['min']
    for length, index in product(lengths, range(int((stop - start) / step) + 1)):
        yield dict(W=float(start + index * step), L=length, **counts)


def _placement_key(device, mode, values):
    return device, mode, values['W'], values['L'], values['NF'], values['M']


def _expected_placements(kit, modes):
    from generators.pcells.tapvia import Inputs

    inputs = Inputs(kit)
    expected = Counter()
    for device in DEVICES:
        contract = json.loads((kit / f'devices/thkox/{device}.json').read_bytes())
        for values, mode in product(dimensions(contract, inputs), modes):
            expected[_placement_key(device, mode, values)] = 1
    return expected


class _PlacementInventoryError(AssertionError):
    def __init__(self, **differences):
        self.differences = differences
        detail = ', '.join(
            f'{name}={dict(sorted(keys.items(), key=lambda item: repr(item[0])))}'
            for name, keys in differences.items()
        )
        super().__init__(f'Drawn placement inventory (device, body mode, W in nm, L in nm, NF, M). {detail}')


def _check_placement_inventory(rows, expected):
    observed = Counter()
    for index, row in enumerate(rows):
        device, mode, values = row['device'], row['mode'], row['values']
        for field, types, description in (
            ('W', (int, float), 'a real number'),
            ('L', (int, float), 'a real number'),
            ('NF', (int,), 'an integer'),
            ('M', (int,), 'an integer'),
        ):
            value = values.get(field)
            if type(value) not in types or (type(value) is float and not math.isfinite(value)):
                raise AssertionError(
                    f'Drawn placement inventory row {index} ({device}, {mode}): '
                    f'{field} must be {description}, got {value!r}'
                )
        observed[_placement_key(device, mode, values)] += 1
    if observed != expected:
        raise _PlacementInventoryError(
            missing=dict(expected - observed),
            unexpected={key: count for key, count in observed.items() if key not in expected},
            repeated={key: count for key, count in observed.items() if count > 1},
        )


def _placement_inventory_control(rows, expected, modes):
    mode = 'separate' if 'separate' in modes else 'tied'
    pmos = [key for key in expected if key[:2] == ('pfet_thkox', mode)]
    longest = max(key[3] for key in pmos)
    neighbor, target = sorted(key for key in pmos if key[3] == longest)[-2:]
    indices = {_placement_key(row['device'], row['mode'], row['values']): index
               for index, row in enumerate(rows)}
    damaged = rows.copy()
    damaged[indices[target]] = rows[indices[neighbor]].copy()
    try:
        _check_placement_inventory(damaged, expected)
    except _PlacementInventoryError as exc:
        diagnostic = str(exc)
        assert exc.differences == dict(missing={target: 1}, unexpected={}, repeated={neighbor: 2}), diagnostic
    else:
        raise AssertionError(f'Drawn placement inventory accepted replacement of {target} with {neighbor}')
    _check_placement_inventory(rows, expected)
    return diagnostic


def invalid_parameters():
    cases = (
        ('W', (997.5, 1252.5, 1001), 'W is outside its range or grid'),
        ('W', (float('nan'),), 'Invalid numeric W'),
        ('L', (175,), 'L is outside its range or grid'),
        ('L', (182.5,), 'L is not a supported discrete length'),
        ('NF', (1.5,), 'NF must be an integer'),
        ('NF', (2,), 'NF is outside its range or grid'),
        ('NF', (True,), 'Invalid numeric NF'),
        ('M', (1.5,), 'M must be an integer'),
        ('M', (2, 0), 'M is outside its range or grid'),
        ('body', ('unknown', None), 'Invalid body:'),
        ('dummies', ('on',), 'Invalid dummies:'),
    )
    for key, values, reason in cases:
        for value in values:
            yield key, dict(dict(W=1000, L=180, NF=1, M=1), **{key: value}), reason


def _mask(layout, cell):
    return {layer: tuple(shape.to_s() for shape in cell.shapes(layer).each())
            for layer in layout.layer_indexes()}


def _material(db, layout, cell, inputs):
    names = ('active', 'poly', 'contact', 'metal1', 'thkox',
             'pwell', 'nwell', 'pimplant', 'nimplant', 'vtg', 'vth')
    return {name: region(db, layout, cell, _pair(inputs, name)) for name in names}


def _pair(inputs, name, purpose='drawing'):
    layer = inputs.layers[name]
    return layer['gds_layer'], layer['purposes'][purpose]


def _channel_box(gate):
    polygons = list(gate.each_merged())
    assert len(polygons) == 1 and polygons[0].is_box(), 'Channel shape must be a single rectangle'
    return polygons[0].bbox()


def _junctions(masks, device):
    well, channel, implant, _, _ = WIRING[device]
    assert len(boxes(masks[well])) == 1, 'Expected one dedicated well'
    other_well = 'nwell' if well == 'pwell' else 'pwell'
    assert masks[other_well].is_empty(), 'Unexpected well type'
    assert masks['vtg'].is_empty() and masks['vth'].is_empty(), 'Unexpected thin-oxide marker'
    active = masks['active']
    island = active & masks[channel]
    tap = active & masks[implant]
    assert len(boxes(active)) == 2 and len(boxes(island)) == len(boxes(tap)) == 1, 'Active island or tap count'
    assert (island & tap).is_empty() and (active - (island | tap)).is_empty(), 'Wrong active implant'
    assert ((active | masks['thkox']) - masks[well]).is_empty(), 'Tap, island or marker outside gate well'
    poly = masks['poly']
    gbox = _channel_box(island & poly)
    assert gbox.left > tap.bbox().right and (tap & poly).is_empty(), 'Tap is not wholly on the S side'
    assert len(boxes(poly)) == 1 and len(boxes(masks['thkox'])) == 1, 'Extra poly or marker'
    sd = (island - poly).merged()
    source, drain = sorted(sd.each(), key=lambda p: p.bbox().left)
    return gbox, dict(B=tap, S=source, D=drain, G=poly)


def _contacts(db, cuts, junctions):
    result = {}
    for pin, material in junctions.items():
        cut, = boxes(cuts.inside(db.Region(material) if pin in 'SD' else material))
        result[pin] = cut
    assert len(boxes(cuts)) == len(result), 'Unexpected contact'
    return result


def _net_names(device, mode):
    _, _, _, rail, source = WIRING[device]
    return dict(B=rail, S=rail if mode == 'tied' else source, G='G', D='D')


def _label(db, layout, cell, inputs, device, mode, terminals, trans):
    names = _net_names(device, mode)
    assert set(terminals) == set(names), 'Advertised terminal names differ from D/G/S/B'
    labels = cell.shapes(layout.layer(*_pair(inputs, 'metal1', 'label')))
    landings = {}
    for pin, net in names.items():
        pad, = terminals[pin]
        assert (pad.layer, pad.datatype) == _pair(inputs, 'metal1'), f'{pin} landing is not metal1'
        box = db.Box(pad.x1, pad.y1, pad.x2, pad.y2)
        landings[pin] = box
        point = trans * box.center()
        # The pin prefix distinguishes the two anchors on a tied rail.
        labels.insert(db.Text(f'{pin}:{net}', db.Trans(point.x, point.y)))
    return landings


def _check_layers(layout, cell, inputs, contract):
    drawing = {_pair(inputs, name) for name in contract['layers']}
    label = _pair(inputs, 'metal1', 'label')
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        pair = (info.layer, info.datatype)
        shapes = cell.shapes(index)
        if pair == label:
            assert all(shape.is_text() for shape in shapes.each()), 'Unexpected geometry on metal1 label layer'
        elif pair not in drawing:
            assert shapes.is_empty(), f'Unexpected drawn layer {info.layer}/{info.datatype}'


def _metal_nets(metal, points):
    polygons = list(metal.each_merged())
    result = {}
    for pin, point in points.items():
        hits = [index for index, p in enumerate(polygons) if p.inside(point)]
        assert len(hits) == 1, f'{pin} lacks metal1 access'
        result[pin] = hits[0]
    return result


def _check_landing_contact(pin, pad, cuts):
    enclosed = [name for name, cut in cuts.items() if cut.inside(pad)]
    assert enclosed == [pin], f'{pin} landing does not match its traced contact'


def inspect(db, layout, cell, inputs, contract, mode, values, trans, landings):
    """Trace every labeled landing through a physical cut to its own material."""
    device = contract['name']
    cell.flatten(True)
    _check_layers(layout, cell, inputs, contract)
    inverse = trans.inverted()
    masks = {name: r.transformed(inverse) for name, r in _material(db, layout, cell, inputs).items()}
    gbox, junctions = _junctions(masks, device)
    assert gbox.width() * inputs.dbu_nm == values['L'], 'Gate length mismatch'
    assert gbox.height() * inputs.dbu_nm == values['W'], 'Gate width mismatch'
    layer = layout.find_layer(*_pair(inputs, 'metal1', 'label'))
    labels = [(s.text.string, inverse * s.text.trans.disp) for s in cell.shapes(layer).each()]
    wanted = _net_names(device, mode)
    assert Counter(name for name, _ in labels) == Counter(f'{pin}:{net}' for pin, net in wanted.items())
    points = {name.split(':', 1)[0]: p for name, p in labels}
    nets = _metal_nets(masks['metal1'], points)
    body_cuts = masks['contact'].inside(junctions['B'])
    assert not body_cuts.is_empty(), 'Body rail open at tap contact'
    cuts = _contacts(db, masks['contact'], junctions)
    assert (masks['contact'] - masks['metal1']).is_empty(), 'Contact lacks its metal1 landing'
    for pin, pad in landings.items():
        _check_landing_contact(pin, pad, cuts)
        assert (db.Region(pad) - masks['metal1']).is_empty(), f'{pin} pad is outside drawn metal1'
    contacts = _metal_nets(masks['metal1'], {p: c.center() for p, c in cuts.items()})
    assert nets == contacts, 'Metal1 label does not reach its contact'
    assert (nets['S'] == nets['B']) == (mode == 'tied'), (
        'S/B short on metal1' if mode == 'separate' else 'Missing tied S/B strap on metal1')
    assert len(set(nets.values())) == (3 if mode == 'tied' else 4), 'D or G short'
    scale = float(inputs.dbu_nm) * 1e-9
    return {key + pin.lower(): measure * scale ** exp
            for pin in 'SD'
            for key, measure, exp in (('a', junctions[pin].area(), 2), ('p', junctions[pin].perimeter(), 1))}


def _write_gds(db, layout, path):
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    options.write_context_info = False
    layout.write(str(path), options)


def _read_static_gds(db, path):
    loaded = db.Layout()
    loaded.read(str(path))
    assert not any(cell.is_pcell_variant() for cell in loaded.each_cell()), 'GDS restored live PCell geometry'
    return loaded


def _round_trip(db, layout, path):
    _write_gds(db, layout, path)
    loaded = _read_static_gds(db, path)
    assert loaded.dbu == layout.dbu
    assert loaded.top_cell().name == layout.top_cell().name
    return loaded


def _replace(layout, layer, material):
    cell = layout.top_cell()
    cell.flatten(True)
    shapes = cell.shapes(layout.layer(*layer))
    shapes.clear()
    shapes.insert(material)


def _placement(db, api, thkox, inputs, device, mode, values):
    layout = new_layout(db, inputs)
    parameters = dict(values, body=mode)
    variant = api.create(layout, device, parameters)
    top = layout.create_cell('FAULT')
    trans = db.Trans()
    top.insert(db.CellInstArray(variant.cell_index(), trans))
    terminals = thkox(device, root=inputs.root, **parameters).terminals
    landings = _label(db, layout, top, inputs, device, mode, terminals, trans)
    return layout, top, trans, terminals, landings


def _swapped_landing(db, layout, inputs, contract, mode, values, trans, terminals, landings, out):
    device = contract['name']
    stem = f'{device}_{mode}_landing'
    clean = _round_trip(db, layout, out / f'{stem}_base.gds')
    inspect(db, clean, clean.top_cell(), inputs, contract, mode, values, trans, landings)

    # Only the label and advertised pad move. The tied strap still joins S and B.
    swapped = layout.dup()
    top = swapped.top_cell()
    top.shapes(swapped.layer(*_pair(inputs, 'metal1', 'label'))).clear()
    pads = _label(db, swapped, top, inputs, device, mode, dict(terminals, B=terminals['S']), trans)
    stream = _round_trip(db, swapped, out / f'{stem}_swapped.gds')
    diagnostic = 'B landing does not match its traced contact'
    expect_failure(diagnostic, inspect, db, stream, stream.top_cell(), inputs, contract, mode, values, trans, pads)
    return diagnostic


def _notched_channel(db, api, thkox, inputs, contract, mode, values, out):
    device = contract['name']
    stem = f'{device}_{mode}_channel'
    layout, _, trans, _, landings = _placement(db, api, thkox, inputs, device, mode, values)
    path = out / f'{stem}_base.gds'
    clean = _round_trip(db, layout, path)

    def inspect_stream(stream):
        return inspect(db, stream, stream.top_cell(), inputs, contract, mode, values, trans, landings)

    original = inspect_stream(clean)
    base = _material(db, clean, clean.top_cell(), inputs)
    channel = WIRING[device][1]
    gbox = (base['active'] & base[channel] & base['poly']).bbox()
    step = int(inputs.grid)
    assert gbox.width() > 2 * step and gbox.height() > step, f'{stem}: gate is too small for notch'
    cut = db.Box(gbox.left + step, gbox.top - step, gbox.right - step, gbox.top)
    notch = db.Region(cut)
    changed = clean.dup()
    _replace(changed, _pair(inputs, 'active'), base['active'] - notch)
    loaded = _round_trip(db, changed, out / f'{stem}_notched.gds')

    fault = _material(db, loaded, loaded.top_cell(), inputs)
    gate = fault['active'] & fault[channel] & fault['poly']
    assert boxes(gate) == [gbox], f'{stem}: notch changed gate count or bounds'
    assert gate.area() == gbox.area() - cut.area(), f'{stem}: wrong channel area removed'
    assert ((base['active'] ^ fault['active']) ^ notch).is_empty(), f'{stem}: unexpected active change'
    for name in base.keys() - {'active'}:
        assert (base[name] ^ fault[name]).is_empty(), f'{stem}: {name} changed'
    label = _pair(inputs, 'metal1', 'label')
    clean_labels, fault_labels = (
        sorted(s.to_s() for s in stream.top_cell().shapes(stream.find_layer(*label)).each())
        for stream in (clean, loaded)
    )
    assert fault_labels == clean_labels, f'{stem}: labels changed'

    diagnostic = 'Channel shape must be a single rectangle'
    expect_failure(diagnostic, inspect_stream, loaded)
    restored = inspect_stream(_read_static_gds(db, path))
    assert restored == original, f'{stem}: restored junction values differ'
    return dict(bounds_dbu=[gbox.width(), gbox.height()], removed_dbu2=cut.area(),
                clean=original, fault=diagnostic, restored=restored)


def _controls(db, api, thkox, inputs, contract, out, values, modes):
    device = contract['name']
    mode = 'separate' if 'separate' in modes else 'tied'
    layout, top, trans, terminals, landings = _placement(db, api, thkox, inputs, device, mode, values)
    base = _material(db, layout, top, inputs)
    _, junctions = _junctions(base, device)
    cuts = _contacts(db, base['contact'], junctions)
    source, body = (cuts[pin].center() for pin in 'SB')
    grid = int(inputs.grid)
    strap = db.Box(body.x - grid, body.y - grid, source.x + grid, source.y + grid)
    marker = base['thkox'].bbox()
    # Keep the marker a rectangle of the same width, and clip just one
    # enclosure edge by one manufacturing grid step.
    clipped = db.Box(marker.left, marker.bottom, marker.right, marker.top - grid)
    active = (base['active'] & base[WIRING[device][1]]).bbox()
    pin = 'S' if device == 'nfet_thkox' else 'D'
    edge = active.left if pin == 'S' else active.right
    extension = db.Box(edge - grid, active.bottom, edge + grid, active.top)
    moved = pin.lower()

    def inspect_stream(stream, pads=landings):
        return inspect(db, stream, stream.top_cell(), inputs, contract, mode, values, trans, pads)

    # Edit a leaf in the written hierarchy while the originating library is
    # still registered. The second read must preserve the missing cut.
    stream = _round_trip(db, layout, out / f'{device}_fault_base.gds')
    instance, = stream.top_cell().each_inst()
    contact = stream.find_layer(*_pair(inputs, 'contact'))
    tap_cut, = (shape for shape in instance.cell.shapes(contact).each() if shape.bbox() == cuts['B'])
    tap_cut.delete()
    opened = _round_trip(db, stream, out / f'{device}_tap_open.gds')
    tap_open = 'Body rail open at tap contact'
    expect_failure(tap_open, inspect_stream, opened)

    diagnostics = dict(tap_open=tap_open)
    if mode == 'separate':
        # Land two via1 cuts on the independent S and B pads and join them only
        # in metal2. This leaves the original metal1 geometry untouched.
        upper = layout.dup()
        via = int(inputs.value('cut_size', 'via1'))
        via_cuts = []
        via_mask = db.Region()
        for point in (source, body):
            x, y = point.x - via // 2, point.y - via // 2
            box = (x, y, x + via, y + via)
            cut = ('via1', box)
            via_cuts.append(cut)
            via_mask.insert(db.Box(*box))
            lower = db.Box(*map(int, inputs.landing('metal1', [cut])))
            assert (db.Region(lower) - base['metal1']).is_empty(), 'Upper short lacks a via1 landing'
        _replace(upper, _pair(inputs, 'via1'), via_mask)
        bridge = inputs.landing('metal2', via_cuts)
        _replace(upper, _pair(inputs, 'metal2'), db.Region(db.Box(*map(int, bridge))))
        bridged = _round_trip(db, upper, out / f'{device}_sb_upper_short.gds')
        via_layer, via_datatype = _pair(inputs, 'via1')
        upper_short = f'Unexpected drawn layer {via_layer}/{via_datatype}'
        expect_failure(upper_short, inspect_stream, bridged)

        swapped_landing = _swapped_landing(db, layout, inputs, contract, 'separate', values, trans,
                                           terminals, landings, out)
        diagnostics.update(sb_upper_short=upper_short, swapped_landing=swapped_landing)
    tied, _, tied_trans, tied_terminals, tied_landings = _placement(db, api, thkox, inputs, device, 'tied', values)
    tied_landing = _swapped_landing(db, tied, inputs, contract, 'tied', values, tied_trans,
                                    tied_terminals, tied_landings, out)

    faults = [
        ('marker_edge', 'thkox', db.Region(clipped), None),
        ('diffusion_edge', 'active', base['active'] | db.Region(extension), None),
    ]
    if mode == 'separate':
        faults.append(('sb_short', 'metal1', base['metal1'] | db.Region(strap), 'S/B short on metal1'))
    diagnostics['tied_swapped_landing'] = tied_landing
    measured = None
    for name, layer, material, diagnostic in faults:
        changed = layout.dup()
        _replace(changed, _pair(inputs, layer), material)
        if name == 'diffusion_edge':
            channel = WIRING[device][1]
            # Preserve the original implant and all contacts. The existing
            # S/D implant overhang already covers the shifted active edge.
            assert (db.Region(extension) - base[channel]).is_empty()
        loaded = _round_trip(db, changed, out / f'{device}_{name}.gds')
        if diagnostic:
            expect_failure(diagnostic, inspect_stream, loaded)
        else:
            observed = inspect_stream(loaded)
            if name == 'diffusion_edge':
                measured = observed
        diagnostics[name] = diagnostic or ('PRJ.THKOX.3' if name == 'marker_edge' else f'a{moved} and p{moved}')
    channel_values = dict(W=1000, L=180, NF=1, M=1)
    diagnostics['channel_shape'] = {
        mode: _notched_channel(db, api, thkox, inputs, contract, mode, channel_values, out) for mode in modes
    }
    write_json(out / f'{device}_faults.json', diagnostics)
    return dict(pin=moved, values=values, junctions=measured)


def _add_core(db, api, layout, top, inputs, device, x, y):
    well, _, _, _, _ = WIRING[device]
    core = api.create(layout, device.replace('_thkox', '_core'), {})
    kind = 'ptap' if well == 'pwell' else 'ntap'
    stack = api.create(layout, 'tap', dict(kind=kind))
    gap = int(max(inputs.rule(k) for k in ('ACTIVE.2', 'IMPLANT.4', 'METAL1.2')))
    core_transform = db.Trans(x - core.bbox().left, y)
    tap_transform = db.Trans(x - core.bbox().left, y + core.bbox().top + gap - stack.bbox().bottom)
    for cell, placement in ((core, core_transform), (stack, tap_transform)):
        top.insert(db.CellInstArray(cell.cell_index(), placement))
    layer = layout.layer(*_pair(inputs, well))
    combined = region(db, layout, top, _pair(inputs, well)).bbox()
    # Form one core well enclosing just this transistor and its own tap.
    core_well = region(db, layout, core, _pair(inputs, well)).bbox().transformed(core_transform)
    local_well = core_well + stack.bbox().transformed(tap_transform)
    assert local_well.left > combined.left, 'Core well is not beside IO'
    top.shapes(layer).insert(local_well)


def _parallel(db, api, inputs, device, mode, values, out):
    layout = new_layout(db, inputs)
    variant = api.create(layout, device, dict(values, body=mode))
    top = layout.create_cell('PARALLEL')
    gap = int(max(inputs.rule('WELL.2'), inputs.rule('METAL1.9')))
    pitch = variant.bbox().height() + gap
    unit = _material(db, layout, variant, inputs)
    _, junctions = _junctions(unit, device)
    cuts = _contacts(db, unit['contact'], junctions)
    for y in (0, pitch):
        top.insert(db.CellInstArray(variant.cell_index(), db.Trans(0, y)))
    width = int(inputs.rule('METAL1.1'))
    enclosure = int(inputs.rule('METAL1.3'))
    for pin, cut in cuts.items():
        if mode == 'tied' and pin == 'S':
            continue
        # The S and G runs pass facing landings. Use opposite edges of
        # their respective pads so both passes preserve METAL1.2.
        offset = {'S': -enclosure, 'G': enclosure}.get(pin, 0)
        left, bottom = cut.left + offset, cut.bottom
        top.shapes(layout.layer(*_pair(inputs, 'metal1'))).insert(
            db.Box(left, bottom, left + width, bottom + pitch + width))
    _add_core(db, api, layout, top, inputs, device, top.bbox().right + gap, 0)
    path = out / f'{device}_{mode}_parallel.gds'
    loaded = _round_trip(db, layout, path)
    masks = _material(db, loaded, loaded.top_cell(), inputs)
    well, channel, implant, _, _ = WIRING[device]
    for material, count in ((masks[well], 3), (masks['active'] & masks[channel], 3),
                            (masks['active'] & masks[implant], 3), (masks['thkox'], 2)):
        assert len(boxes(material)) == count, 'Parallel or core/IO placement shares physical isolation'
    points = {pin + str(copy): cut.center() + db.Vector(0, y)
              for copy, y in enumerate((0, pitch)) for pin, cut in cuts.items()}
    nets = _metal_nets(masks['metal1'], points)
    assert all(nets[pin + '0'] == nets[pin + '1'] for pin in cuts), 'Open parallel metal1 rail'
    assert (nets['B0'] == nets['S0']) == (mode == 'tied'), 'Parallel S/B connectivity mismatch'
    assert len(set(nets.values())) == (3 if mode == 'tied' else 4), 'Parallel terminal short'
    return path


# Installed mixed LVS. The circuit plan supplies the CDL and the routing
# assignments. Only the layout writer consults the PCell's landing coordinates.
class _MixedUnit(NamedTuple):
    device: str
    width: float
    length: float
    nets: tuple[str, str, str, str]


_MIXED_RAILS = ('LO_MIRROR_IN', 'HI_MIRROR_OUT', 'VSS', 'VDDIO', 'VCORE')
_MIXED_GRID_FRAMES = {
    f'grid_{frame}' + ('_flat' if flat else ''): (frame, flat)
    for frame, flat in product(range(8), (False, True))
}
_MIXED_THIN = tuple(
    _MixedUnit(f'{pol.lower()}fet_{kind.lower()}', 1000, 180,
               (f'{pol}{kind}_D', f'{pol}{kind}_G', f'{pol}{kind}_S', rail))
    for pol, rail in (('N', 'THIN_VSS'), ('P', 'VCORE'))
    for kind in ('CORE', 'HVT')
)


def _mixed_io(device, mode, values):
    pol = device[0].upper()
    _, _, _, body, mirror_source = WIRING[device]
    source = body if mode == 'tied' else mirror_source
    return _MixedUnit(device, values['W'], values['L'], ('D' + pol, 'G' + pol, source, body))


def _mixed_grid(inputs, body_modes):
    banks = [[] for _ in range(8)]
    for device in DEVICES:
        contract = json.loads((inputs.root / f'devices/thkox/{device}.json').read_bytes())
        for index, values in enumerate(dimensions(contract, inputs)):
            for mode in body_modes:
                banks[index % len(banks)].append(_mixed_io(device, mode, values))
    return [tuple(bank) + _MIXED_THIN for bank in banks]


def _mixed_grid_streams(banks):
    for name, (frame, flat) in _MIXED_GRID_FRAMES.items():
        yield frame, flat, name, banks[frame]


def _mixed_ports(units):
    # Reserve the mirror-side ports even on coupons where an omitted body
    # choice leaves a mirror port unused. Keep the three rails distinct.
    return tuple(sorted(set(_MIXED_RAILS).union(*(unit.nets for unit in units))))


def _mixed_cdl(units, reverse_thin=False):
    lines, calls, definitions = [], [], {}
    for index, unit in enumerate(units):
        model, w, length, nets = unit
        key = model, w, length
        if key not in definitions:
            name = definitions[key] = f'MOS_{index}'
            pins = 'S G D B' if reverse_thin and model not in DEVICES else 'D G S B'
            lines.extend((f'.subckt {name} D G S B',
                          f'M1 {pins} {model} W={w:g}n L={length:g}n NF=1 M=1',
                          f'.ends {name}'))
        calls.append(f'X{index} {" ".join(nets)} {definitions[key]}')
    return '\n'.join([*lines, '.subckt TOP ' + ' '.join(_mixed_ports(units)), *calls, '.ends TOP', ''])


def _mixed_records(units, dbu_nm):
    result = Counter()
    for device, w, length, (d, g, s, b) in units:
        if device not in DEVICES:
            d, s = sorted((d, s))
        result[(device, w / dbu_nm, length / dbu_nm, 1, 1, d, g, s, b)] += 1
    return result


def _create_recorded_variant(layout, device, parameters):
    passed = dict(parameters)
    return layout.create_cell(device, 'ZPDK45', passed), passed


def _assert_omitted_body(device, parameters):
    assert 'body' not in parameters, f'{device}: default PCell call included body: {parameters}'


def _mixed_leaf(db, api, thkox, inputs, layout, unit, index, omit_body, *, expect_default=False):
    from generators.pcells.mos import mos

    device, w, length, (_, _, source, body) = unit
    values = dict(W=w, L=length, NF=1, M=1)
    leaf = layout.create_cell(f'UNIT_{index}')
    if device in DEVICES:
        if not omit_body:
            values['body'] = 'tied' if source == body else 'separate'
        pads = thkox(device, root=inputs.root, **values).terminals
    else:
        pads = mos(device, root=inputs.root, **values).terminals
    variant, passed = _create_recorded_variant(layout, device, values)
    if expect_default:
        _assert_omitted_body(device, passed)
    assert variant is not None, f'No installed PCell for {device}'
    leaf.insert(db.CellInstArray(variant.cell_index(), db.Trans()))
    points = {pin: db.Box(pad.x1, pad.y1, pad.x2, pad.y2).center()
              for pin, (pad,) in pads.items()}
    if device not in DEVICES:
        # Thin PCells advertise their well for B. Place a separate contacted
        # tap and extend that well over it.
        kind = 'ptap' if device.startswith('n') else 'ntap'
        well = inputs.tap_layers(kind)['well']
        tap = api.create(layout, 'tap', dict(kind=kind))
        gap = int(max(inputs.rule(k) for k in ('ACTIVE.2', 'IMPLANT.4', 'METAL1.2')))
        trans = db.Trans(variant.bbox().left - tap.bbox().right - gap, 0)
        leaf.insert(db.CellInstArray(tap.cell_index(), trans))
        mos_well = region(db, layout, variant, _pair(inputs, well)).bbox()
        tap_well = region(db, layout, tap, _pair(inputs, well)).bbox().transformed(trans)
        leaf.shapes(layout.layer(*_pair(inputs, well))).insert(mos_well + tap_well)
        points['B'] = trans * region(db, layout, tap, _pair(inputs, 'metal1')).bbox().center()
    return leaf, points


def _mixed_layout(db, api, thkox, inputs, units, path, *, frame=0, flat=False,
                  omit_body=False, expect_default=False):
    layout = new_layout(db, inputs)
    bank = layout.create_cell('BANK')
    gap = int(max(inputs.rule(k) for k in ('WELL.2', 'WELL.3', 'METAL1.9')))
    drops = []
    x = 0
    for index, unit in enumerate(units):
        leaf, points = _mixed_leaf(db, api, thkox, inputs, layout, unit, index, omit_body and index == 0,
                                   expect_default=expect_default and index == 0)
        trans = db.Trans(x - leaf.bbox().left, 0)
        bank.insert(db.CellInstArray(leaf.cell_index(), trans))
        for pin, net in zip('DGSB', unit.nets):
            # Only B reaches the external rail on a tied unit. LVS must
            # observe the PCell's own strap to recover the source net.
            if pin == 'S' and unit.nets[2] == unit.nets[3]:
                continue
            drops.append((trans * points[pin], net))
        x += leaf.bbox().width() + gap

    def cut(layer, point):
        size = int(inputs.value('cut_size', layer))
        left, bottom = point.x - size // 2, point.y - size // 2
        coords = (left, bottom, left + size, bottom + size)
        bank.shapes(layout.layer(*_pair(inputs, layer))).insert(db.Box(*coords))
        return layer, coords

    top = layout.create_cell('TOP')
    orient = db.Trans(frame % 4, frame >= 4, 0, 0)
    top.insert(db.CellInstArray(bank.cell_index(), orient))
    pitch = int(inputs.rule('METAL3.1') + inputs.rule('METAL3.2') + gap)
    height = bank.bbox().top + pitch
    rails = {net: height + index * pitch for index, net in enumerate(_mixed_ports(units))}
    metal2 = bank.shapes(layout.layer(*_pair(inputs, 'metal2')))
    metal3 = bank.shapes(layout.layer(*_pair(inputs, 'metal3')))
    labels = top.shapes(layout.layer(*_pair(inputs, 'metal3', 'label')))
    for point, net in drops:
        lower = cut('via1', point)
        upper = cut('via2', db.Point(point.x, rails[net]))
        metal2.insert(db.Box(*map(int, inputs.landing('metal2', [lower, upper]))))
    # Each rail has one top anchor, even when there is no device drop.
    margin = pitch // 4
    for net, y in rails.items():
        metal3.insert(db.Box(-gap, y - margin, x + gap, y + margin))
        point = orient * db.Point(0, y)
        labels.insert(db.Text(net, db.Trans(point.x, point.y)))
    if flat:
        top.flatten(True)
    loaded = _round_trip(db, layout, path)
    assert bool(loaded.top_cell().child_instances()) != flat, path.name
    return loaded


def _mixed_control(device, mode):
    return _mixed_io(device, mode, dict(W=1000, L=180))


def _mixed_io_leaf(layout):
    instance, = layout.cell('UNIT_0').each_inst()
    return instance.cell


def _mixed_fault(db, inputs, device, base, path, *, bridge=False):
    # Apply each edit to a fresh read of the passing GDS.
    layout = _read_static_gds(db, base)
    leaf = _mixed_io_leaf(layout)
    masks = _material(db, layout, leaf, inputs)
    _, junctions = _junctions(masks, device)
    cuts = _contacts(db, masks['contact'], junctions)
    if bridge:
        body, source = (cuts[pin].center() for pin in 'BS')
        width = int(inputs.rule('METAL1.1'))
        strap = db.Box(body.x, body.y - width // 2, source.x, body.y + width // 2)
        leaf.shapes(layout.layer(*_pair(inputs, 'metal1'))).insert(strap)
    else:
        contact = leaf.shapes(layout.find_layer(*_pair(inputs, 'contact')))
        tap, = (shape for shape in contact.each() if shape.bbox() == cuts['B'])
        tap.delete()
    _round_trip(db, layout, path)


def _compare_tied_cut(db, inputs, device, good, faulty, cuts):
    restored = faulty.dup()
    leaf = _mixed_io_leaf(restored)
    pair = _pair(inputs, 'contact')
    contacts = region(db, restored, leaf, pair)
    body, source = cuts['B'], cuts['S']
    assert (contacts & db.Region(body)).is_empty(), f'{device}: tied-cut layout retains B contact {body}'
    leaf.shapes(restored.layer(*pair)).insert(body)

    diff = db.LayoutDiff()
    location = ''

    def shape_difference():
        nonlocal location
        if not location:
            if diff.layer_index_b() >= 0:
                cell, layer = diff.cell_b(), diff.layer_info_b()
            else:
                cell, layer = diff.cell_a(), diff.layer_info_a()
            location = f' in cell {cell.name} on layer {layer.layer}/{layer.datatype}'

    for shape in ('box', 'polygon', 'path', 'text', 'edge', 'edge_pair'):
        setattr(diff, f'on_begin_{shape}_differences', shape_difference)
    # Compare the complete hierarchy, with per-cell events even for layers present on just one side.
    if not diff.compare(good, restored, db.LayoutDiff.DontSummarizeMissingLayers, 0):
        assert (db.Region(source) - contacts).is_empty(), f'{device}: tied-cut layout missing S contact {source}'
        raise AssertionError(f'{device}: tied-cut layout differs beyond B contact removal{location}')


def _tied_cut_shape_controls(db, inputs, faulty):
    extra_label = faulty.dup()
    top = extra_label.top_cell()
    label = _pair(inputs, 'metal1', 'label')
    top.shapes(extra_label.layer(*label)).insert(db.Text('EXTRA_TIED_CUT_LABEL', db.Trans()))
    yield extra_label, top.name, label

    extra_box = faulty.dup()
    leaf = _mixed_io_leaf(extra_box)
    drawing = _pair(inputs, 'metal1')
    x, y = leaf.bbox().right + 1, leaf.bbox().top + 1
    leaf.shapes(extra_box.layer(*drawing)).insert(db.Box(x, y, x + 1, y + 1))
    yield extra_box, leaf.name, drawing


def _check_tied_cut_pair(db, inputs, device, base, path):
    good = _read_static_gds(db, base)
    faulty = _read_static_gds(db, path)
    masks = _material(db, good, _mixed_io_leaf(good), inputs)
    _, junctions = _junctions(masks, device)
    cuts = _contacts(db, masks['contact'], junctions)
    assert len({str(cut) for cut in cuts.values()}) == len(cuts), f'{device}: expected distinct D/G/S/B contacts'
    _compare_tied_cut(db, inputs, device, good, faulty, cuts)

    extra_cut = faulty.dup()
    contacts = _mixed_io_leaf(extra_cut).shapes(extra_cut.find_layer(*_pair(inputs, 'contact')))
    source, = (shape for shape in contacts.each() if shape.is_box() and shape.box == cuts['S'])
    source.delete()
    expect_failure(f"{device}: tied-cut layout missing S contact {cuts['S']}",
                   _compare_tied_cut, db, inputs, device, good, extra_cut, cuts)
    for altered, cell, (layer, datatype) in _tied_cut_shape_controls(db, inputs, faulty):
        expect_failure(f'{device}: tied-cut layout differs beyond B contact removal'
                       f' in cell {cell} on layer {layer}/{datatype}',
                       _compare_tied_cut, db, inputs, device, good, altered, cuts)
    _compare_tied_cut(db, inputs, device, good, faulty, cuts)


def _place_mixed_lvs(db, api, thkox, inputs, out, body_modes):
    out.mkdir(exist_ok=True)
    for name in _MIXED_GRID_FRAMES:
        (out / f'{name}.gds').unlink(missing_ok=True)
    for frame, flat, name, units in _mixed_grid_streams(_mixed_grid(inputs, body_modes)):
        _mixed_layout(db, api, thkox, inputs, units, out / f'{name}.gds', frame=frame, flat=flat)
    for device in DEVICES:
        mode = 'separate' if 'separate' in body_modes else 'tied'
        unit = _mixed_control(device, mode)
        _mixed_layout(db, api, thkox, inputs, (unit, unit, *_MIXED_THIN), out / f'{device}_parallel.gds')
        # The expectation stays active if the placement stops omitting the key.
        default = out / f'{device}_default.gds'
        _mixed_layout(db, api, thkox, inputs, (_mixed_control(device, 'tied'), *_MIXED_THIN),
                      default, omit_body=True, expect_default=True)
        tied_cut = out / f'{device}_tied_cut.gds'
        _mixed_fault(db, inputs, device, default, tied_cut)
        _check_tied_cut_pair(db, inputs, device, default, tied_cut)
        if mode == 'separate':
            separate = out / f'{device}_separate.gds'
            _mixed_layout(db, api, thkox, inputs, (unit, *_MIXED_THIN), separate)
            _mixed_fault(db, inputs, device, separate, out / f'{device}_cut.gds')
            _mixed_fault(db, inputs, device, separate, out / f'{device}_bridge.gds', bridge=True)


def _mixed_compare(out, kit, inputs, name, mask, reference, physical=None, *,
                   reverse_thin=False, cause=None):
    import klayout.db as db
    from checks.lvs.thkox_body import records
    from tools import zpdk45_lvs as cli

    layout = out / (mask + '.gds')
    source = out / (name + '.cdl')
    report = out / (name + '.lvsdb')
    log = out / (name + '.log')
    source.write_text(_mixed_cdl(reference, reverse_thin))
    report.unlink(missing_ok=True)
    if cause:
        # The executable abbreviates native failures. Its mixed entry point
        # retains the stderr needed to check the recognition cause.
        try:
            cli.run_mixed(layout, source, report, executable('klayout'), 'TOP', kit=kit)
        except cli.CLIError as error:
            native = error.__cause__
            assert isinstance(native, subprocess.CalledProcessError), (name, error)
            log.write_text(native.stderr)
            causes = [line for line in native.stderr.splitlines() if line.startswith('MOS_CAUSE ')]
            assert causes == ['MOS_CAUSE ' + cause] and not report.exists(), (name, causes)
            return
        raise AssertionError(f'{name}: invalid mask reached LVS comparison')

    code = int(physical is not None)
    actual_records = _mixed_records(reference if physical is None else physical, inputs.dbu_nm)
    reference_records = _mixed_records(reference, inputs.dbu_nm)
    assert (actual_records != reference_records) == bool(code), f'{name}: circuit plan has no wiring difference'
    env = dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name)
    result = subprocess.run(
        [sys.executable, str(ROOT / 'tools/zpdk45_lvs.py'), '--layout', str(layout),
         '--mixed-netlist', str(source), '--cell', 'TOP', '--report', str(report)],
        env=env, capture_output=True, text=True)
    log.write_text(result.stdout + '\n' + result.stderr)
    assert result.returncode == code and report.is_file(), f'{name}: expected LVS exit {code}, see {log.name}'
    comparison = db.LayoutVsSchematic()
    comparison.read(str(report))
    for side, circuit, expected in (
            ('layout', comparison.netlist().top_circuit(), actual_records),
            ('CDL', comparison.reference.top_circuit(), reference_records)):
        pins = tuple(sorted(pin.name() for pin in circuit.each_pin()))
        assert pins == _mixed_ports(reference), (name, side, pins)
        observed = records(circuit)
        assert observed == expected, (
            name, side, 'unexpected records', observed - expected, 'missing records', expected - observed)


def _check_mixed_lvs(out, kit, body_modes):
    from generators.pcells.tapvia import Inputs
    from tools import zpdk45_lvs as cli

    inputs = Inputs(kit)
    with tempfile.TemporaryDirectory(dir=out) as directory:
        generated = cli.deck(Path(directory)).parent
        installed = kit / 'libs.tech/klayout/lvs'
        for name in ('zpdk45_lvs.rb', 'zpdk45.lvs', 'zpdk45_reference.py'):
            assert (generated / name).read_bytes() == (installed / name).read_bytes(), (
                f'Mixed CLI deck source differs from the installed kit: {name}')

    counts = Counter()
    compared_grid = Counter()
    expected_modes = set(product(DEVICES, body_modes))

    def compare(name, reference, physical=None, *, mask=None, reverse_thin=False, cause=None, grid_frame=None):
        _mixed_compare(out, kit, inputs, name, mask or name, reference, physical,
                       reverse_thin=reverse_thin, cause=cause)
        outcome = 'refusals' if cause else 'matches' if physical is None else 'mismatches'
        counts[outcome] += 1
        if grid_frame is not None:
            frame, flat = grid_frame
            modes = {(unit.device, 'tied' if unit.nets[2] == unit.nets[3] else 'separate')
                     for unit in reference if unit.device in DEVICES}
            assert modes == expected_modes, (name, 'grid body mode coverage', modes, expected_modes)
            compared_grid[name, frame, flat] += 1
            counts['grid_flat_frames' if flat else 'grid_hierarchical_frames'] += 1

    banks = _mixed_grid(inputs, body_modes)
    for frame, flat, name, units in _mixed_grid_streams(banks):
        compare(name, units, grid_frame=(frame, flat))
    expected_grid = Counter((name, frame, flat) for name, (frame, flat) in _MIXED_GRID_FRAMES.items())
    assert compared_grid == expected_grid, ('grid stream coverage',
                                            'missing', dict(expected_grid - compared_grid),
                                            'unexpected', dict(compared_grid - expected_grid))
    compare('thin_ds', banks[0], mask='grid_0', reverse_thin=True)

    for device in DEVICES:
        mode = 'separate' if 'separate' in body_modes else 'tied'
        unit = _mixed_control(device, mode)
        clean = (unit, *_MIXED_THIN)
        parallel = (unit, *clean)
        compare(f'{device}_parallel', parallel)
        compare(f'{device}_omit_one', clean, parallel, mask=f'{device}_parallel')
        tied = (_mixed_control(device, 'tied'), *_MIXED_THIN)
        compare(f'{device}_default', tied)
        compare(f'{device}_tied_cut', tied, cause='IO_TAP_CONTACT')

        if mode == 'separate':
            compare(f'{device}_separate', clean)
            compare(f'{device}_cut', clean, cause='IO_TAP_CONTACT')
            d, g, s, b = unit.nets
            joined = ','.join(sorted((s, b)))
            bridged = unit._replace(nets=(d, g, joined, joined))
            compare(f'{device}_bridge', clean, (bridged, *_MIXED_THIN))
            compare(f'{device}_default_vs_separate', clean, tied, mask=f'{device}_default')
            for fault, nets in (('swap_ds', (s, g, d, b)), ('swap_sb', (d, g, b, s))):
                swapped = unit._replace(nets=nets)
                compare(f'{device}_{fault}', (swapped, *_MIXED_THIN), clean, mask=f'{device}_separate')

    return dict(lvs_grid_placements=sum(len(bank) - len(_MIXED_THIN) for bank in banks),
                **{'lvs_' + name: count for name, count in counts.items()})


def _place(out, kit):
    import pya as db

    macro = kit / 'libs.tech/klayout/pymacros/zpdk45.lym'
    code = ET.parse(macro).getroot().findtext('text')
    exec(compile(code, str(macro), 'exec'), {'__file__': str(macro)})
    from generators.pcells import thkox, zpdk45_pcells as api
    from generators.pcells.tapvia import Inputs
    assert Path(thkox.__file__).resolve() == kit / 'generators/pcells/thkox.py'
    assert Path(api.__file__).resolve() == kit / 'generators/pcells/zpdk45_pcells.py'

    modes = thkox.body_modes(kit)
    inputs = Inputs(kit)
    layout = new_layout(db, inputs)
    top = layout.create_cell('IO_GRID')
    masks = {}
    for mode in ('default', 'tied'):
        mask_layout = new_layout(db, inputs)
        masks[mode] = mask_layout, mask_layout.create_cell('IO_TIED_MASKS')
    samples, refusals, raw_refusals, faults, parallel = [], 0, 0, {}, []
    for device in DEVICES:
        contract = json.loads((kit / f'devices/thkox/{device}.json').read_bytes())
        points = list(dimensions(contract, inputs))
        # Keep every transformed device farther from its neighbors than
        # the widest applicable spacing.
        site = int(4 * (max(points[-1]['L'], points[-1]['W']) / inputs.dbu_nm
                        + inputs.rule('METAL1.9')))
        invalid = list(invalid_parameters())
        if 'separate' not in modes:
            invalid.append(('body', dict(points[0], body='separate'), "Invalid body: 'separate'"))
        for key, bad, reason in invalid:
            refused = new_layout(db, inputs)
            try:
                api.create(refused, device, bad)
            except ValueError as exc:
                assert str(exc).startswith(reason), (bad, reason, str(exc))
                assert refused.cells() == 0, bad
                refusals += 1
            else:
                raise AssertionError(f'{device} accepted bad {key}: {bad}')
            value = bad[key]
            # Use the checked API for values KLayout coerces.
            if value is not None and type(value) is not bool:
                raw = refused.create_cell(device, 'ZPDK45', bad)
                assert raw is not None and raw.child_instances() == 0 and not any(
                    _mask(refused, raw).values()), (device, bad)
                raw_refusals += 1
        for index, values in enumerate(points):
            default, passed = _create_recorded_variant(layout, device, values)
            _assert_omitted_body(device, passed)
            tied = layout.create_cell(device, 'ZPDK45', dict(values, body='tied'))
            assert default is not None and tied is not None and _mask(layout, default) == _mask(layout, tied)
            ordinal = len(samples) // len(modes)
            for mode, (mask_layout, mask_top) in masks.items():
                params = values if mode == 'default' else dict(values, body='tied')
                variant, passed = _create_recorded_variant(mask_layout, device, params)
                if mode == 'default':
                    _assert_omitted_body(device, passed)
                mask_top.insert(db.CellInstArray(variant.cell_index(),
                                                db.Trans((ordinal % 29) * site, (ordinal // 29) * site)))
            for mode in modes:
                variant = tied if mode == 'tied' else layout.create_cell(
                    device, 'ZPDK45', dict(values, body=mode))
                sample = len(samples)
                trans = db.Trans(index % 4, bool((index // 4) % 2), 0, 0)
                cell = layout.create_cell(f'IO_{sample:03}')
                cell.insert(db.CellInstArray(variant.cell_index(), trans))
                terminals = thkox.thkox(device, root=kit, **values, body=mode).terminals
                landings = _label(db, layout, cell, inputs, device, mode, terminals, trans)
                envelope = variant.bbox().transformed(trans)
                assert max(map(abs, (envelope.left, envelope.right, envelope.bottom, envelope.top))) * 2 < site
                top.insert(db.CellInstArray(cell.cell_index(), db.Trans((sample % 29) * site, (sample // 29) * site)))
                samples.append((cell.name, contract, mode, values, trans, landings))
        faults[device] = _controls(db, api, thkox.thkox, inputs, contract, out, points[0], modes)
        for mode in modes:
            parallel.append(_parallel(db, api, inputs, device, mode, points[-1], out).name)

    for mode, (mask_layout, mask_top) in masks.items():
        mask_top.flatten(True)
        _write_gds(db, mask_layout, out / f'{mode}_masks.gds')
    assert (out / 'default_masks.gds').read_bytes() == (out / 'tied_masks.gds').read_bytes(), 'Default and tied GDS bytes differ'
    loaded = _round_trip(db, layout, out / 'grid.gds')
    measurements = []
    for name, contract, mode, values, trans, landings in samples:
        device = contract['name']
        try:
            observed = inspect(db, loaded, loaded.cell(name), inputs, contract, mode, values, trans, landings)
        except (AssertionError, ValueError) as exc:
            raise AssertionError(f'{name} {device} {mode} {values}: {exc}') from exc
        measurements.append(dict(device=device, mode=mode, values=values, junctions=observed))
    _place_mixed_lvs(db, api, thkox.thkox, inputs, out / 'mixed_lvs', modes)
    return dict(grid=measurements, junction_faults=faults, pcell_refusals=refusals,
                raw_pcell_refusals=raw_refusals, parallel=parallel)


def junction_mismatches(draw, resolved):
    return [name for name in ARGS if not math.isclose(draw[name], resolved[name], rel_tol=1e-12, abs_tol=0)]


def _resolve_wrapper(out, kit, rows):
    """Measure the frozen installed wrapper with ngspice for every W/L pair."""
    library = kit / 'libs.tech/ngspice/zpdk45_thkox.lib'
    resolved = {}
    for device in DEVICES:
        contract = json.loads((kit / f'devices/thkox/{device}.json').read_bytes())
        selector = contract['spice_wrapper']
        assert selector == device + '_x', 'Unexpected installed wrapper'
        tied = [r['values'] for r in rows if r['device'] == device and r['mode'] == 'tied']
        for length in sorted({p['L'] for p in tied}):
            grid = [p['W'] for p in tied if p['L'] == length]
            directory = out / f'{device}_{length}_wrapper'
            lines = ['Installed wrapper junction dimensions', f'.lib "{library}" tt',
                     f"Vrail rail 0 {contract['bench']['source_and_body_V']}"]
            probes = {}
            for n, width in enumerate(grid):
                label = f'q{n}'
                lines.append(f'X{label} rail rail rail rail {selector} w={width}n l={length}n nf=1 m=1')
                hierarchy = f'm.x{label}.m1'
                probes[label] = width, [f'@{hierarchy}[{arg}]' for arg in ARGS]
            lines.extend(('.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17', 'op'))
            for label, (_, vectors) in probes.items():
                lines.append(f'wrdata {label}.dat ' + ' '.join(vectors))
            code, log = bench.execute(executable('ngspice'), directory,
                                      '\n'.join(lines + ['quit', '.endc', '.end', '']))
            assert code == 0 and 'error:' not in log.lower(), f'{directory.name}: ngspice error'
            for label, (width, vectors) in probes.items():
                values, = bench.data(directory, label, vectors, 1)
                resolved[device, width, length] = dict(zip(ARGS, values))
    return resolved


def _spice_refusals(out, kit):
    library = kit / 'libs.tech/ngspice/zpdk45_thkox.lib'
    count = 0
    for device in DEVICES:
        for key, bad, _ in invalid_parameters():
            value = bad[key]
            if key not in ('W', 'L', 'NF', 'M') or type(value) is bool or not math.isfinite(value):
                continue
            if key == 'L' and value == 175:
                continue
            guard = {'W': 'width_grid' if value == 1001 else 'width', 'L': 'length'}.get(key, key.lower())
            model = 'zpdk45_refuse_thkox_' + guard
            text = (f'Installed wrapper parameter guard\n.lib "{library}" tt\n'
                    f"Xdut 0 0 0 0 {device}_x w={bad['W']}n l={bad['L']}n nf={bad['NF']} m={bad['M']}\n"
                    '.op\n.end\n')
            code, log = bench.execute(executable('ngspice'), out / f'{device}_{key}_{value}', text)
            assert code > 0 and re.search(r'\b' + model + r'\b', log) and 'No. of Data Rows' not in log, (
                f'{device}: bad {key}={value} did not report {model}')
            count += 1
    return count


def check(out):
    """Use a fresh interpreter for the installed macro and the installed full deck."""
    kit = ROOT / 'build/pdk'
    out = (out / 'thkox').resolve()
    out.mkdir(parents=True, exist_ok=True)
    script = """\
import json
from pathlib import Path
import sys
kit, root, out = map(Path, sys.argv[1:])
sys.path[:0] = [str(kit), str(root)]
from checks.pcells.thkox import _place
print(json.dumps(_place(out, kit)))
"""
    result = subprocess.run([sys.executable, '-IB', '-c', script, str(kit), str(ROOT), str(out)],
                            capture_output=True, text=True)
    (out / 'placement.log').write_text(result.stderr)
    assert result.returncode == 0, 'Installed thick-oxide placement failed; see thkox/placement.log'
    installed = json.loads(result.stdout)
    write_json(out / 'placement.json', installed)
    modes = selected_body_modes(kit / 'tech')
    rows = installed['grid']
    expected_placements = _expected_placements(kit, modes)
    _check_placement_inventory(rows, expected_placements)
    diagnostic = _placement_inventory_control(rows, expected_placements, modes)
    (out / 'placement-inventory-control.log').write_text(diagnostic + '\n')
    mixed = _check_mixed_lvs(out / 'mixed_lvs', kit, modes)
    doc = load_tech(kit / 'tech')
    warnings = {r['id'] for r in reached_rules(doc) if rule_severity(r) == 'warning'}
    deck = kit / 'libs.tech/klayout/drc/zpdk45.drc'
    drc_warnings = 0
    marker_faults = [f'{device}_marker_edge.gds' for device in DEVICES]
    upper_shorts = [f'{device}_sb_upper_short.gds' for device in DEVICES if 'separate' in modes]
    for name in ['grid.gds', *installed['parallel'], *marker_faults, *upper_shorts]:
        path = out / name
        report = path.with_suffix('.lyrdb')
        invoke(deck, path, report)
        markers = items(report)
        errors = [m['rule'] for m in markers if m['rule'] not in warnings]
        expected = ['PRJ.THKOX.3'] if name in marker_faults else []
        assert errors == expected, f'{name}: DRC errors {Counter(errors)}, expected {expected}'
        drc_warnings += len(markers) - len(errors)

    spice = Path(tempfile.mkdtemp(prefix='wrappers-', dir=out))
    resolved = _resolve_wrapper(spice, kit, rows)
    for row in rows:
        key = (row['device'], row['values']['W'], row['values']['L'])
        mismatch = junction_mismatches(row['junctions'], resolved[key])
        assert not mismatch, f"{key} {row['mode']}: junction mismatch {mismatch}"
    for device, fault in installed['junction_faults'].items():
        values = fault['values']
        mismatch = junction_mismatches(fault['junctions'], resolved[device, values['W'], values['L']])
        pin = fault['pin']
        assert mismatch == ['a' + pin, 'p' + pin], f'{device}: shifted diffusion edge mismatches {mismatch}'
    return dict(grid_placements=len(rows), tied_default_comparisons=len(rows) // len(modes),
                placement_inventory_controls=1,
                parallel_core_coupons=len(installed['parallel']), drc_errors=0, drc_warnings=drc_warnings,
                marker_controls=len(marker_faults), body_controls=len(DEVICES) + 2 * len(upper_shorts),
                landing_controls=len(DEVICES) * len(modes),
                channel_shape_controls=len(DEVICES) * len(modes),
                junction_comparisons=len(rows) * len(ARGS), junction_controls=len(DEVICES),
                pcell_refusals=installed['pcell_refusals'], raw_pcell_refusals=installed['raw_pcell_refusals'],
                spice_refusals=_spice_refusals(spice, kit), **mixed)
