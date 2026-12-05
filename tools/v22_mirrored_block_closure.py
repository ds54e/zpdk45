# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build a four-row mirrored standard-cell block and capture its physical closure."""
import sys

sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import grp
from itertools import pairwise
import os
import pwd
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree.ElementTree import ParseError

ROOT = Path(__file__).resolve().parents[1]

from checks.lvs import power_erc
from generators.digital.stdcells import generate as stdcells, rail
from generators.digital.techlef.generate import generate as techlef
from generators.klayout import generate as drc_deck, netlist_ref
from generators.klayout.manifest import check_version, executable, validate_manifest
from generators.pcells.tapvia import Inputs
from tools import v22_sram_tile_invariance as sram, zpdk45_drc as drc, zpdk45_lvs as lvs
from tools.clkbuf_handoff import _rename_noreplace
from tools.shard_plan import parse_json
from tools.v15_release_closure import open_directory, open_entry, output_lock, safe_path

BLOCK_NAME = 'mirrored_4row_block'
BASE_COMMIT = 'b388b9683cad5cceff69fe11cca8807f13deed64'
PROFILE = 'mirrored_70nm'
SCHEMA = 1
VIEWS = ('block.gds', 'block.cdl')
DEFAULT_CELLS = '31131e348f80d25ec254f4e27cef946dce63a7473e8a63c12a7d2fa1b21ef516'
LVS_DIR = Path('libs.tech/klayout/lvs')
LVS_SCRIPT = LVS_DIR/'zpdk45_lvs.rb'
LVS_HELPER = LVS_DIR/'zpdk45_reference.py'
PIN_ENV = {'RUBYOPT': '--disable-gems', 'QT_QPA_PLATFORM': 'offscreen', 'OMP_THREAD_LIMIT': '1'}
PORTS = ('IN', 'B1', 'B2', 'AO_A2', 'AO_B', 'OI_A2', 'OI_B', 'CLK', 'OUT', 'VDD', 'VSS')
# The cascade snakes through both ends of each row. Entries are in placement order.
DESIGN = (
    (('INV_X1', ('IN', 'link0')), ('AOI21_X1', ('link0', 'AO_A2', 'AO_B', 'link1'))),
    (('NAND2_X1', ('link2', 'B1', 'link3')), ('OAI21_X1', ('OI_B', 'OI_A2', 'link1', 'link2'))),
    (('NOR2_X1', ('link3', 'B2', 'link4')), ('INV_X1', ('link4', 'link5'))),
    (('DFF_X1', ('link6', 'CLK', 'OUT')), ('BUF_X1', ('link5', 'link6'))),
)
LINKS = tuple(f'link{index}' for index in range(2 * len(DESIGN) - 1))
UNFLIPPED = 'unflipped_row_polarity'
UNTAPPED = 'missing_well_tap'
TAP_REMOVALS = {'remove_left': 0, 'remove_right': -1}
OPEN = 'inter_row_signal_fault'
GAP = 'shared_seam_rail_gap'
CONTROLS = (UNFLIPPED, UNTAPPED, OPEN, GAP, 'hardening_probes')
Regression = sram.Regression


@dataclass(frozen=True)
class Placement:
    master: str
    x: int
    row: int
    nets: tuple = ()


def fill(width, cells):
    if width < 0:
        raise Regression('Row width cannot fit its active cells')
    names = []
    for master in ('FILL_X4', 'FILL_X2', 'FILL_X1'):
        count, width = divmod(width, cells[master].width)
        names.extend([master] * count)
    if width:
        raise Regression('Row width cannot be tiled by standard fillers')
    return names


def place_rows(cells, reach):
    tap = cells['TAPCELL_X1']
    site = cells['FILL_X1'].width
    content_width = (4 * reach // (3 * site)) * site
    edge = (reach // (12 * site)) * site
    left_width = edge + max(cells[left[0]].width for left, _ in DESIGN)
    right_width = content_width - left_width
    rows = []
    for index, logic in enumerate(DESIGN):
        bindings = dict(logic)
        left, right = bindings
        middle_left = fill(left_width - edge - cells[left].width, cells)
        middle_right = fill(right_width - cells[right].width, cells)
        # Group from the middle towards the outer edges so the end groups
        # place their taps next to the active logic.
        left_group = sram.tap_groups([cells[name] for name in [*middle_left, left]], tap, reach)
        right_group = sram.tap_groups([cells[name] for name in [*middle_right, right]], tap, reach)
        row = []
        x = 0
        edge_fill = [cells[name] for name in fill(edge, cells)]
        for cell in [*edge_fill, *reversed(left_group), *right_group]:
            row.append(Placement(cell.name, x, index, bindings.get(cell.name, ())))
            x += cell.width
        rows.append((row, x))
    widths = {width for _, width in rows}
    if len(widths) != 1:
        raise Regression('Tap groups produce unequal row widths')
    return [row for row, _ in rows], widths.pop()


def tap_spans(taps, width, tap_width, height, reach):
    """Bound reach to the nearest tap, including both perimeter remainders."""
    if len(taps) < 2:
        raise Regression('Row lacks multiple rule-derived tap intervals')
    gaps = [b - a - tap_width for a, b in pairwise(taps)]
    spans = [taps[0], *((gap + 1)//2 for gap in gaps), width - taps[-1] - tap_width]
    if min(gaps) < 0 or min(spans) < 0 or any((span + tap_width)**2 + height**2 > reach**2 for span in spans):
        raise Regression('Row extends beyond rule-derived tap reach')
    return spans


def placement_transform(db, placed, height, fault):
    flip = placed.row % 2 == 1 and (placed.row != 1 or fault != UNFLIPPED)
    return db.Trans(db.Trans.M0 if flip else db.Trans.R0, placed.x, height * (placed.row + flip))


def ports_at(cell, db):
    """Match shipped port labels to their access rectangles by coordinate."""
    ports = {}
    for pin in cell.pins[2:]:
        box = db.Box(*sram.dimensions(pin))
        names = [name for _, _, name, x, y in cell.labels if box.contains(db.Point(x, y))]
        if len(names) != 1 or names[0] in ports:
            raise Regression(f'{cell.name}: ambiguous pin geometry')
        ports[names[0]] = box
    return ports


def row_regions(db, top, layout, inputs):
    return {name: db.Region(top.begin_shapes_rec(layout.layer(*sram.layers(inputs, name))))
            for name in ('metal1', 'nwell', 'pwell', 'metal2', 'via1')}


def check_seams(db, regions, width, height, half, grid, snapped_crossing, lef):
    rail.check_crossing(2 * half, snapped_crossing, lef)
    for index in range(5):
        y = index * height
        low, high = max(0, y - half), min(4 * height, y + half)
        if not (db.Region(db.Box(0, low, width, high)) - regions['metal1']).is_empty():
            raise Regression(f'Discontinuous rail at seam {index}')
        low, high = max(0, y - grid), min(4 * height, y + grid)
        strip = db.Region(db.Box(0, low, width, high))
        own, other = ('nwell', 'pwell') if index % 2 else ('pwell', 'nwell')
        if not (strip - regions[own]).is_empty() or not (strip & regions[other]).is_empty():
            raise Regression(f'Wrong well polarity at seam {index}')


def check_power(db, regions, straps, bands):
    """Require each rail band to belong to one strapped net of the right polarity."""
    metal1 = [db.Region(polygon) for polygon in regions['metal1'].each_merged()]
    metal2 = [db.Region(polygon) for polygon in regions['metal2'].each_merged()]
    cuts = regions['via1'].merged()
    used = set()
    for supply, strap in straps.items():
        connected = [region for region in metal2 if (db.Region(strap) - region).is_empty()]
        if len(connected) != 1:
            raise Regression(f'Missing continuous M2 strap for {supply}')
        strap_cuts = cuts & connected[0]
        feeds = {index for index, region in enumerate(metal1) if not (region & strap_cuts).is_empty()}
        expected = [box for net, box in bands if net == supply]
        if len(feeds) != len(expected) or any(
                sum((db.Region(box) - metal1[index]).is_empty() for index in feeds) != 1 for box in expected):
            raise Regression(f'Missing or shorted rail feeds for {supply}')
        if used & feeds:
            raise Regression('Power straps share an M1 component')
        used.update(feeds)


def route(db, top, layout, inputs, endpoints, labels, width, height, half, crossing, fault):
    layer = {name: top.shapes(layout.layer(*sram.layers(inputs, name)))
             for name in ('metal1', 'metal2', 'via1')}
    size = int(inputs.rule('VIA1.1'))
    enc1 = int(inputs.rule('METAL1.4'))
    enc2 = int(inputs.rule('METAL2.3'))
    metal = db.Region(top.begin_shapes_rec(layout.layer(*sram.layers(inputs, 'metal1')))).merged()
    spacing = int(inputs.rule('METAL1.2'))

    def cut_at(x, y):
        return db.Box(x - size//2, y - size//2, x + size//2, y + size//2)

    for net in PORTS[:-2]:
        (pin,) = endpoints[net]
        labels.insert(db.Text(net, pin.center().x, pin.center().y))
    for index, net in enumerate(LINKS):
        first, second = endpoints[net]
        link_name = netlist_ref.hierarchy_name((), net)
        labels.insert(db.Text(link_name, first.center().x, first.center().y))
        for access in (first, second):
            cut = cut_at(access.center().x, access.center().y)
            landings = (cut.enlarged(enc1, 0), cut.enlarged(0, enc1))
            if not any((db.Region(landing) - metal).is_empty() for landing in landings):
                pin_metal = metal.interacting(db.Region(cut))
                other_metal = metal - pin_metal
                for landing in landings:
                    keepout = db.Region(landing.enlarged(spacing))
                    if (keepout & other_metal).is_empty():
                        layer['metal1'].insert(landing)
                        break
                else:
                    raise Regression(f'{net}: via cannot reach M1 at {cut}')
            if not (fault == OPEN and index == 1 and access == second):
                layer['via1'].insert(cut)
        x1, y1 = first.center().x, first.center().y
        x2, y2 = second.center().x, second.center().y
        row, track = divmod(index, 2)
        if track:
            track_y = (row + 1) * height
        else:
            # Cross below the outgoing left via in row 1 and above the
            # incoming right via in row 3. Rows 0 and 2 use their center.
            numerator, denominator = ((1, 2), (1, 6), (1, 2), (9, 10))[row]
            grid = int(inputs.grid)
            track_y = row*height + (numerator*height//(denominator*grid))*grid
        radius = size//2 + enc2
        for x, y in ((x1, y1), (x2, y2)):
            layer['metal2'].insert(db.Box(x - radius, min(y, track_y) - radius,
                                         x + radius, max(y, track_y) + radius))
        layer['metal2'].insert(db.Box(min(x1, x2) - radius, track_y - radius,
                                     max(x1, x2) + radius, track_y + radius))

    bands = []
    for index in range(5):
        y = index * height
        bands.append(('VDD' if index % 2 else 'VSS',
                      db.Box(0, max(0, y - half), width, min(4 * height, y + half))))
    straps = {}
    for net, x in (('VDD', width - 4*crossing), ('VSS', width - 2*crossing)):
        ys = [band.center().y for supply, band in bands if net == supply]
        for y in ys:
            layer['via1'].insert(cut_at(x, y))
        strap = db.Box(x - crossing//2, max(0, ys[0] - crossing//2),
                       x + crossing//2, min(4 * height, ys[-1] + crossing//2))
        layer['metal2'].insert(strap)
        straps[net] = strap
        labels.insert(db.Text(net, x, ys[0]))
    return straps, bands


def build_mirrored_block(directory, *, fault=None):
    """Write deterministic GDS and CDL and return the measured fixture geometry."""
    import klayout.db as db

    if fault not in (None, UNFLIPPED, OPEN, GAP, *TAP_REMOVALS):
        raise ValueError('Unknown layout control')
    inputs = Inputs()
    lef = techlef(ROOT/'tech')
    half = rail.profile_rail_width(PROFILE, lef=lef)
    crossing = int(max((box[2] - box[0])*1000/inputs.dbu_nm for _, _, box in rail.via_rectangles(lef)))
    reach = int(inputs.rule('PRJ.WELL.TAP.1'))
    names = {'TAPCELL_X1', 'FILL_X1', 'FILL_X2', 'FILL_X4'} | {name for row in DESIGN for name, _ in row}
    cells = {name: stdcells.build(name, rail_profile=PROFILE) for name in sorted(names)}
    height = cells['TAPCELL_X1'].height
    rows, width = place_rows(cells, reach)
    if (width <= reach or width % inputs.grid or half < inputs.rule('METAL1.1')
            or height * inputs.dbu_nm != 1400):
        raise Regression('Wrong block envelope')
    layout = db.Layout()
    layout.dbu = float(inputs.dbu_nm/1000)
    top = layout.create_cell(BLOCK_NAME)
    labels = top.shapes(layout.layer(*sram.layers(inputs, 'metal1', 'label')))
    masters = {}
    accesses = {}
    for name, cell in cells.items():
        sram.assert_rails(cell, half, inputs)
        if cell.height != height:
            raise Regression(f'{name}: wrong row height')
        child = layout.create_cell(name)
        masters[name] = child
        accesses[name] = ports_at(cell, db)
        for rect in cell.rectangles:
            child.shapes(layout.layer(rect.layer, rect.datatype)).insert(db.Box(*sram.dimensions(rect)))

    endpoints = {net: [] for net in (*PORTS[:-2], *LINKS)}
    instances = []
    taps = []
    spans = []
    active_bounds = []
    active_layer = layout.layer(*sram.layers(inputs, 'active'))
    mos = 0
    for row in rows:
        row_taps = [p.x for p in row if p.master == 'TAPCELL_X1']
        spans.append(tap_spans(row_taps, width, cells['TAPCELL_X1'].width, height, reach))
        taps.append([x for x in row_taps if fault not in TAP_REMOVALS or x != row_taps[TAP_REMOVALS[fault]]])
        bounds = db.Box()
        for placed in row:
            xf = placement_transform(db, placed, height, fault)
            if placed.master == 'TAPCELL_X1' and placed.x not in taps[-1]:
                for name in fill(cells[placed.master].width, cells):
                    top.insert(db.CellInstArray(masters[name].cell_index(), xf))
                    xf.disp = db.Vector(xf.disp.x + cells[name].width, xf.disp.y)
                continue
            top.insert(db.CellInstArray(masters[placed.master].cell_index(), xf))
            if placed.nets:
                bounds += masters[placed.master].bbox(active_layer).transformed(xf)
                pins = stdcells.topology(placed.master)[0][:-2]
                for pin, net in zip(pins, placed.nets, strict=True):
                    endpoints[net].append(accesses[placed.master][pin].transformed(xf))
                instance = f'X{len(instances)}'
                for _, _, name, x, y in cells[placed.master].labels:
                    if name not in (*pins, 'VDD', 'VSS'):
                        local = netlist_ref.hierarchy_name((instance.lower(),), name)
                        point = xf * db.Point(x, y)
                        labels.insert(db.Text(local, point.x, point.y))
                instances.append(f'{instance} {" ".join(placed.nets)} VDD VSS {placed.master}')
                mos += len(cells[placed.master].devices)
        if bounds.width() <= reach:
            raise Regression('Transistor active span does not exceed well tap reach')
        active_bounds.append([bounds.left, bounds.bottom, bounds.right, bounds.top])
    straps, bands = route(db, top, layout, inputs, endpoints, labels, width, height, half, crossing, fault)
    if fault == GAP:
        top.flatten(True)
        layer = top.shapes(layout.layer(*sram.layers(inputs, 'metal1')))
        gap_x = width - 8*crossing
        gap = db.Box(gap_x, height - half, gap_x + int(2*inputs.grid), height + half)
        metal = db.Region(layer) - db.Region(gap)
        layer.clear()
        layer.insert(metal)
    regions = row_regions(db, top, layout, inputs)
    seam_error = None
    try:
        check_seams(db, regions, width, height, half, int(inputs.grid), crossing, lef)
    except Regression as error:
        if fault not in (UNFLIPPED, GAP):
            raise
        seam_error = str(error)
    if fault is None:
        check_power(db, regions, straps, bands)

    # The shipped CDL parser expands instance scopes into one reference circuit.
    # Flatten the placed masks to give the extraction deck the same circuit boundary.
    if fault != GAP:
        top.flatten(True)
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    options.select_cell(top.cell_index())
    layout.write(str(directory/VIEWS[0]), options)
    definitions = ''.join(stdcells.cdl(cell) for cell in cells.values() if cell.devices)
    top_cdl = [f'.subckt {BLOCK_NAME} {" ".join(PORTS)}', *instances, f'.ends {BLOCK_NAME}', '']
    (directory/VIEWS[1]).write_text(definitions + '\n'.join(top_cdl), encoding='utf-8')
    return dict(width_dbu=width, height_dbu=4*height, row_height_dbu=height, dbu_nm=str(inputs.dbu_nm),
                orientations=['R0', 'R0' if fault == UNFLIPPED else 'MX', 'R0', 'MX'],
                tap_reach_dbu=reach, tap_origins_dbu=taps, tap_spans_dbu=spans, active_bounds_dbu=active_bounds,
                transistors=mos, seam_error=seam_error,
                outer_rail_dbu=half, shared_rail_dbu=2*half, strap_width_dbu=crossing,
                signal_vias=regions['via1'].count() - len(bands))


def bind_kit(pdk, work, tech):
    """Read each installed view once and stage the exact audited native inputs."""
    installed_lvs = lvs.deck(work/'expected')
    lef_path = Path('libs.tech/lef/zpdk45.tech.lef')
    frozen_pdk, expected_deck = sram.expected_pdk(tech)
    expected = {
        **frozen_pdk,
        LVS_SCRIPT: sram.digest(installed_lvs.read_bytes()),
        LVS_HELPER: sram.digest(installed_lvs.with_name(LVS_HELPER.name).read_bytes()),
        lef_path: sram.digest(techlef(ROOT/'tech').encode('utf-8')),
    }
    installed = {}
    pdk = safe_path(pdk)
    with open_directory(pdk) as root:
        before = os.fstat(root)
        for path, frozen in expected.items():
            with ExitStack() as stack:
                directory = root
                for part in path.parent.parts:
                    directory = stack.enter_context(sram.pinned_directory(directory, part))
                raw = sram.read_file(directory, path.name, limit=sram.ARTIFACT_LIMIT)
            installed[path.as_posix()] = sram.match_artifact(raw, frozen, frozen, path)
            if path == sram.DECK and raw != expected_deck:
                raise ValueError('Installed DRC deck differs from the selected technology')
            if path in (sram.DECK, LVS_SCRIPT, LVS_HELPER):
                sram.write_private_file(work/path.name, raw)
        if not sram.unchanged(before, pdk.lstat()):
            raise ValueError('Installed PDK changed during read')
    return installed


def drc_result(case, deck, tech, application):
    report = case/'block.lyrdb'
    drc.invoke_deck(application, deck, ['-rd', f'input={case/VIEWS[0]}', '-rd', f'report={report}',
                                      '-rd', f'cell={BLOCK_NAME}'], 120)
    counts, warnings = drc.report_counts(report, tech)
    drc.report_complete(report, deck, tech)
    markers = {rule['id']: counts[rule['id']] for rule in drc_deck.output_rules(tech)}
    errors = sum(count for rule, count in markers.items() if rule not in warnings)
    return dict(status=int(bool(errors)), non_density_errors=errors, markers=markers,
                density_warnings=sum(counts[rule] for rule in warnings))


def uncovered_active(report, geometry, marker_count, removed):
    """Summarize live well-tap marker geometry in each affected transistor row."""
    import klayout.db as db
    import klayout.rdb as rdb

    database = rdb.ReportDatabase()
    database.load(str(report))
    category = next((entry for entry in database.each_category() if entry.name() == 'PRJ.WELL.TAP.1'), None)
    if category is None:
        raise ValueError('Missing well tap category in DRC report')
    active_bounds = [db.Box(*bounds) for bounds in geometry['active_bounds_dbu']]
    row_height = geometry['row_height_dbu']
    midpoint = geometry['width_dbu']//2
    dbu_um = float(Inputs().dbu_nm/1000)
    bounds = [db.Box() for _ in active_bounds]
    counts = [0 for _ in active_bounds]
    for item in database.each_item_per_category(category.rdb_id()):
        (value,) = item.each_value()
        if not value.is_polygon():
            raise ValueError('Well tap marker missing its active polygon')
        box = value.polygon().bbox().to_itype(dbu_um)
        row = box.bottom//row_height
        wrong_side = box.right > midpoint if removed == 'remove_left' else box.left < midpoint
        if row not in range(len(bounds)) or not box.inside(active_bounds[row]) or wrong_side:
            raise Regression('Well tap marker is outside the expected transistor active region')
        bounds[row] += box
        counts[row] += 1
    if sum(counts) != marker_count or not all(counts):
        raise Regression('Well tap control did not expose uncovered active in every row')
    return [dict(row=row, markers=count, bounds_dbu=[box.left, box.bottom, box.right, box.top])
            for row, (box, count) in enumerate(zip(bounds, counts, strict=True))]


def lvs_result(case, work, tools, application):
    import klayout.db as db

    reference = case/'reference.json'
    native = case/'reference.native'
    report = case/'block.lvsdb'
    reference.write_text(lvs.parse_netlist(case/VIEWS[1], BLOCK_NAME, None), encoding='utf-8')
    lvs.reference(reference)
    lvs.prepare_reference(work/LVS_HELPER.name, reference, native, tools, timeout=120)
    command = [application, '-b', '-r', str(work/LVS_SCRIPT.name), '-rd', f'input={case/VIEWS[0]}',
               '-rd', f'reference_native={native}', '-rd', f'report={report}']
    result = lvs.lvs_invoke('Block LVS device extraction', command, 120)
    status = lvs.outcome(result.stdout)
    database = db.LayoutVsSchematic()
    database.read(str(report))
    extracted = database.netlist().circuit_by_name(BLOCK_NAME)
    schematic = database.reference.circuit_by_name(BLOCK_NAME)
    if extracted is None or schematic is None:
        raise ValueError('LVS report is missing the block circuit')
    mos_classes = {'nfet_core', 'pfet_core'}

    def count_mos(circuit):
        return sum(device.device_class().name in mos_classes for device in circuit.each_device())

    supplies = {pin.name(): extracted.net_for_pin(pin.id()).cluster_id for pin in extracted.each_pin()
                if pin.name() in ('VDD', 'VSS')}
    if supplies.keys() != {'VDD', 'VSS'}:
        raise ValueError('LVS report is missing the supply pins')
    message = lvs.lvs_message('mismatch' if status else 'match')
    print(message, file=sys.stderr)
    return dict(status=status, message=message, extracted_mos=count_mos(extracted),
                reference_mos=count_mos(schematic), rail_short=int(supplies['VDD'] == supplies['VSS']))


def erc_result(raw_cdl, mos):
    manifest = '{"domains":{"CORE":{"power":"VDD","ground":"VSS","nominal_v":1.0,"max_v":1.0}}}'
    status, result = power_erc.audit(raw_cdl.decode('utf-8'), BLOCK_NAME, manifest)
    if status == 2:
        raise ValueError('power_erc refused the block CDL')
    if status or result['devices_checked'] != mos:
        raise Regression(f'power_erc did not close: {result}')
    return {'status': status, 'violations': len(result['violations']),
            'devices_checked': result['devices_checked'], 'nets_checked': result['nets_checked']}


def default_cells_sha256():
    names = (*stdcells.ALL_NAMES, stdcells.SRAM_CLOCK_PROTOTYPE)
    if len(set(names)) != 54:
        raise Regression('Default standard-cell inventory changed')
    identities = {}
    inputs = Inputs()
    full = rail.profile_rail_width(sram.FROZEN_PROFILE)
    for name in names:
        cell = stdcells.build(name)
        sram.assert_rails(cell, full, inputs)
        identities[name] = (sram.digest(cell.canonical_bytes()), sram.digest(stdcells.cdl(cell).encode('utf-8')))
    return sram.digest(sram.canonical(identities))


def invariance(work):
    base = work/'sram-base'
    migrated = work/'sram-migrated'
    for path in (base, migrated):
        sram.make_private_directory(path)
    original, _ = sram.build_members(base)
    defaults = default_cells_sha256()

    def migrated_build(name, **kwargs):
        # Emulate a migrated implicit default at the SRAM call site too.
        kwargs.setdefault('rail_profile', rail.DEFAULT_RAIL_PROFILE)
        return stdcells.build(name, **kwargs)

    with patch.object(rail, 'DEFAULT_RAIL_PROFILE', PROFILE):
        with patch.object(sram.layout, 'build', migrated_build):
            patched, _ = sram.build_members(migrated)
        patched_defaults = default_cells_sha256()
    if original != patched or defaults != DEFAULT_CELLS or patched_defaults != DEFAULT_CELLS:
        raise Regression('SRAM members or default standard cells changed under the rail-profile patch')
    return dict(baseline=original, migrated=patched, default_cells=54,
                default_cells_sha256=defaults, patched_default_cells_sha256=patched_defaults)


def receipt_raw(record):
    return sram.canonical({**record, 'receipt_sha256': sram.digest(sram.canonical(record))})


def record_types(value):
    """Receipt numbers are integer measurements, including all status fields."""
    if isinstance(value, dict):
        for item in value.values():
            record_types(item)
    elif isinstance(value, list):
        for item in value:
            record_types(item)
    elif value is not None and type(value) not in (str, int):
        raise ValueError('Receipt contains a non-integer measurement or boolean')


def decode_receipt(raw, *, allow_partial):
    record = parse_json(raw)
    sram.fields(record, ('schema', 'baseline', 'rail_profile', 'geometry', 'artifacts', 'kit',
                         'drc', 'lvs', 'erc', 'invariance', 'controls', 'receipt_sha256'), 'receipt')
    record_types(record)
    if (sram.integer(record['schema']) != SCHEMA or record['baseline'] != BASE_COMMIT
            or record['rail_profile'] != PROFILE or raw != sram.canonical(record)):
        raise ValueError('Unsupported or noncanonical block receipt')
    sram.fields(record['artifacts'], VIEWS, 'artifacts')
    for digest in record['artifacts'].values():
        sram.check_digest(digest)
    if not isinstance(record['kit'], dict):
        raise ValueError('Invalid kit digest inventory')
    for digest in record['kit'].values():
        sram.check_digest(digest)
    for name in ('geometry', 'erc', 'invariance', 'drc', 'lvs', 'controls'):
        result = record[name]
        if result is None and (allow_partial and name in ('drc', 'lvs', 'controls')):
            continue
        if not isinstance(result, dict):
            raise ValueError(f'Missing or invalid {name} evidence')
    checksum = record.pop('receipt_sha256')
    sram.check_digest(checksum)
    if checksum != sram.digest(sram.canonical(record)):
        raise Regression('Receipt SHA-256 mismatch')
    return record


def read_publication(path, *, allow_partial):
    """Pin the receipt directory and check each published inode against one read."""
    with sram.receipt_directory(path) as directory:
        return read_published_views(directory, allow_partial=allow_partial)


def read_published_views(directory, *, allow_partial):
    if set(os.listdir(directory)) != {sram.RECEIPT, *VIEWS}:
        raise ValueError('Unexpected block receipt directory contents')
    raw = sram.read_file(directory, sram.RECEIPT, limit=sram.RECEIPT_LIMIT, private=True)
    record = decode_receipt(raw, allow_partial=allow_partial)
    views = {name: sram.read_file(directory, name, limit=sram.ARTIFACT_LIMIT, private=True) for name in VIEWS}
    if artifact_hashes(views) != record['artifacts']:
        raise Regression('Published block GDS or CDL digest differs from the receipt')
    return record, views


def descriptor_path(fd):
    # Native tools run in subprocesses and follow this process's held descriptor.
    return Path(f'/proc/{os.getpid()}/fd/{fd}')


@contextmanager
def private_workspace(parent, prefix, *, publish=None):
    with TemporaryDirectory(prefix=prefix, dir=descriptor_path(parent)) as scratch:
        name = Path(scratch).name
        with open_entry(parent, name, directory=True) as directory:
            os.fchmod(directory, 0o700)
            info = os.fstat(directory)
            sram.private_entry(info, 0o700)
            yield directory
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(info, current):
                raise ValueError('Private workspace directory changed during use')
            sram.private_entry(current, 0o700)
            if publish is not None:
                sram.trusted_parent(parent)
                os.fsync(directory)
                _rename_noreplace(parent, name, publish)
                os.fsync(parent)


@contextmanager
def publication_stage(parent, name):
    with output_lock(parent):
        sram.trusted_parent(parent)
        with private_workspace(parent, '.v22-block-', publish=name) as stage:
            yield stage


def check_parent(path, parent):
    with open_directory(path) as current:
        if not os.path.samestat(os.fstat(parent), os.fstat(current)):
            raise ValueError('Receipt parent changed during use')


def hardening_probes(parent, record):
    directory = descriptor_path(parent)

    def publish(fd, name):
        with publication_stage(fd, name) as stage:
            sram.write_private_file(descriptor_path(stage)/sram.RECEIPT, receipt_raw(record))

    def read(fd, name):
        sram.trusted_parent(fd)
        with sram.pinned_directory(fd, name, private=True) as entry:
            return sram.read_file(entry, sram.RECEIPT, limit=sram.RECEIPT_LIMIT, private=True)

    publish(parent, 'existing')
    original = read(parent, 'existing')
    refusals = {'existing_output': sram.require_refusal(lambda: publish(parent, 'existing'), FileExistsError)}
    if read(parent, 'existing') != original:
        raise Regression('No-replace publication changed an existing receipt')
    (directory/'alias').symlink_to('existing', target_is_directory=True)
    refusals['symlink'] = sram.require_refusal(lambda: read(parent, 'alias'))
    malformed = {
        'duplicate_key': b'{"schema":1,"schema":1}',
        'nan': b'{"schema":NaN}',
        'infinity': b'{"schema":Infinity}',
        'negative_infinity': b'{"schema":-Infinity}',
        'infinite_exponent': b'{"schema":1e999}',
        'boolean_integer': receipt_raw({**record, 'geometry': {**record['geometry'], 'transistors': True}}),
    }
    for name, raw in malformed.items():
        refusals[name] = sram.require_refusal(lambda: decode_receipt(raw, allow_partial=True))
    insecure = directory/'insecure'
    insecure.mkdir()
    with open_entry(parent, insecure.name, directory=True) as fd:
        os.fchmod(fd, 0o777)
        refusals['world_writable'] = sram.require_refusal(lambda: publish(fd, 'receipt'))
        os.fchmod(fd, 0o775)
        user = pwd.getpwuid(os.geteuid())
        with patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=[user.pw_name, 'another_member'])):
            refusals['shared_group'] = sram.require_refusal(lambda: publish(fd, 'receipt'))
        with patch.object(os, 'fstat', return_value=SimpleNamespace(st_uid=os.geteuid() + 1)):
            refusals['foreign_owner'] = sram.require_refusal(lambda: sram.trusted_parent(fd))

        # Use the caller's mapped UID for a real named ACL in a single-UID namespace.
        entries = ((1, 7, -1), (2, 7, os.geteuid()), (4, 5, -1), (16, 5, -1), (32, 5, -1))
        acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', tag, perm, uid & 0xffffffff)
                                             for tag, perm, uid in entries)
        # Exercise ACL refusal with a non-group-writable parent so a shared
        # group cannot mask the ACL check.
        os.fchmod(fd, 0o755)
        for kind in ('access', 'default'):
            attribute = f'system.posix_acl_{kind}'
            os.setxattr(fd, attribute, acl)
            try:
                refusals[f'named_{kind}_acl'] = sram.require_refusal(lambda: publish(fd, 'receipt'))
            finally:
                os.removexattr(fd, attribute)
                os.fchmod(fd, 0o755)
        os.fchmod(fd, 0o775)
        old_umask = os.umask(0o002)
        try:
            with (patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=[user.pw_name])),
                  patch.object(pwd, 'getpwall', return_value=[user])):
                publish(fd, 'private')
                if read(fd, 'private') != original:
                    raise Regression('UPG publication did not preserve the receipt bytes')
        finally:
            os.umask(old_umask)
    return {**refusals, 'upg_0775_umask_0002': 0}


def tap_removal_results(work, tech, application):
    results = {}
    for removed in TAP_REMOVALS:
        case = work/removed
        sram.make_private_directory(case)
        geometry = build_mirrored_block(case, fault=removed)
        result = drc_result(case, work/sram.DECK.name, tech, application)
        rule = 'PRJ.WELL.TAP.1'
        count = result['markers'][rule]
        if result['status'] != 1 or count < 1:
            raise Regression(f'{removed} escaped KLayout DRC rule {rule}')
        result['uncovered_active'] = uncovered_active(case/'block.lyrdb', geometry, count, removed)
        result['remaining_tap_origins_dbu'] = geometry['tap_origins_dbu']
        result['markers'] = {rule: count for rule, count in result['markers'].items() if count}
        results[removed] = result
    return {'status': 1, **results}


def control_results(work_fd, record, tech, tools, application):
    work = descriptor_path(work_fd)
    results = {}
    for fault in (UNFLIPPED, OPEN, GAP):
        case = work/fault
        sram.make_private_directory(case)
        geometry = build_mirrored_block(case, fault=fault)
        if fault in (UNFLIPPED, OPEN):
            result = lvs_result(case, work, tools, application)
            if result['status'] != 1:
                raise Regression(f'{fault} escaped KLayout LVS')
        else:
            result = drc_result(case, work/sram.DECK.name, tech, application)
            rule = 'METAL1.2'
            if result['status'] != 1 or result['markers'][rule] < 1:
                raise Regression(f'{fault} escaped KLayout DRC rule {rule}')
            result = {key: count for key, count in result.items() if key != 'markers'} | {
                'markers': {rule: count for rule, count in result['markers'].items() if count}}
        if fault in (UNFLIPPED, GAP):
            if geometry['seam_error'] is None:
                raise Regression(f'{fault} escaped the seam gate')
            result['seam_error'] = geometry['seam_error']
        if fault == OPEN:
            result['signal_vias'] = geometry['signal_vias']
        results[fault] = result
    results[UNTAPPED] = tap_removal_results(work, tech, application)
    with private_workspace(work_fd, 'hardening-') as parent:
        results['hardening_probes'] = hardening_probes(parent, record)
    return results


def artifact_hashes(views):
    return {name: sram.digest(raw) for name, raw in views.items()}


def build_record(work_fd, pdk, *, run_drc, run_lvs, run_controls, published=None):
    import klayout.db as db

    tools = validate_manifest()['tools']
    version = tools['klayout']['version']
    check_version(db.__version__, version)
    tech = drc_deck.load_tech()
    work = descriptor_path(work_fd)
    installed = bind_kit(pdk, work, tech)
    case = work/'case'
    sram.make_private_directory(case)
    geometry = build_mirrored_block(case)
    with open_entry(work_fd, case.name, directory=True) as case_fd:
        views = {name: sram.read_file(case_fd, name, limit=sram.ARTIFACT_LIMIT) for name in VIEWS}
    if published is not None:
        if views != published:
            raise Regression('Published block differs from the deterministic placed design')
        for name, raw in published.items():
            # Replay the native gates on a private copy of the exact published bytes.
            (case/name).write_bytes(raw)
    mos = geometry['transistors']
    record = dict(schema=SCHEMA, baseline=BASE_COMMIT, rail_profile=PROFILE, geometry=geometry,
                  artifacts=artifact_hashes(views), kit=installed, drc=None, lvs=None, controls=None,
                  erc=erc_result(views[VIEWS[1]], mos), invariance=invariance(work))

    with patch.dict(os.environ, PIN_ENV):
        application = executable('klayout')
        if run_drc or run_lvs or run_controls:
            native_version = drc.invoke([application, '-b', '-v'], 120).stdout.strip()
            check_version(native_version, f'KLayout {version}')
        if run_drc:
            result = drc_result(case, work/sram.DECK.name, tech, application)
            if result['status']:
                errors = {rule: count for rule, count in result['markers'].items() if count}
                raise Regression(f'KLayout DRC failed: {errors}')
            record['drc'] = result
        if run_lvs:
            result = lvs_result(case, work, tools, application)
            if result['status'] or result['rail_short']:
                raise Regression(f'KLayout LVS failed: {result}')
            if result['reference_mos'] != mos or result['extracted_mos'] != mos:
                raise Regression(f'KLayout LVS MOS count failed: {result}')
            record['lvs'] = result
        if run_controls:
            record['controls'] = control_results(work_fd, record, tech, tools, application)
    return record, views


def capture(out, pdk, *, run_drc=False, run_lvs=False, run_controls=False):
    out = safe_path(out)
    with open_directory(out.parent) as parent, publication_stage(parent, out.name) as stage:
        if os.path.lexists(descriptor_path(parent)/out.name):
            raise FileExistsError('Output directory already exists')
        with private_workspace(stage, 'block-') as directory:
            record, views = build_record(directory, pdk, run_drc=run_drc, run_lvs=run_lvs, run_controls=run_controls)
        for name, raw in views.items():
            sram.write_private_file(descriptor_path(stage)/name, raw)
        sram.write_private_file(descriptor_path(stage)/sram.RECEIPT, receipt_raw(record))
        check_parent(out.parent, parent)
    return record


def verify(path, pdk, *, allow_partial=False):
    path = safe_path(path)
    with open_directory(path.parent) as parent:
        sram.trusted_parent(parent)
        with sram.pinned_directory(parent, path.name, private=True) as receipt:
            record, views = read_published_views(receipt, allow_partial=allow_partial)
        with private_workspace(parent, 'block-verify-') as directory:
            actual, _ = build_record(directory, pdk, run_drc=record['drc'] is not None,
                                     run_lvs=record['lvs'] is not None, run_controls=record['controls'] is not None,
                                     published=views)
        check_parent(path.parent, parent)
    if sram.canonical(record) != sram.canonical(actual):
        changed = ', '.join(key for key in actual if sram.canonical(record[key]) != sram.canonical(actual[key]))
        raise Regression(f'Live verification differs from the receipt: {changed}')
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    live = actions.add_parser('capture', allow_abbrev=False)
    live.add_argument('--out', required=True, type=Path)
    live.add_argument('--run-drc', action='store_true')
    live.add_argument('--run-lvs', action='store_true')
    live.add_argument('--run-controls', action='store_true')
    replay = actions.add_parser('verify', allow_abbrev=False)
    replay.add_argument('--dir', required=True, type=Path)
    replay.add_argument('--allow-partial', action='store_true')
    for action in (live, replay):
        action.add_argument('--pdk', type=Path, default=ROOT/'build/pdk', help='installed kit (default: build/pdk)')
    args = parser.parse_args(argv)
    try:
        if args.action == 'capture':
            capture(args.out, args.pdk, run_drc=args.run_drc, run_lvs=args.run_lvs, run_controls=args.run_controls)
        else:
            verify(args.dir, args.pdk, allow_partial=args.allow_partial)
    except Regression as error:
        print(f'Block closure regression: {error}', file=sys.stderr)
        return 1
    except (drc.CLIError, ImportError, OSError, RuntimeError, ValueError, ParseError) as error:
        print(f'Block closure refused: {error}', file=sys.stderr)
        return 2
    print(f'Block closure {args.action}: pass')
    return 0


if __name__ == '__main__':
    sys.exit(main())
