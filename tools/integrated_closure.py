# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Capture and replay the four-row mirrored abutment and v2.2 pillar audit."""
import sys

sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

ROOT = Path(__file__).resolve().parents[1]

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stderr
from decimal import Decimal
import grp
from importlib import import_module
from importlib.util import find_spec
from io import StringIO
from itertools import pairwise
import json
import os
import pwd
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree.ElementTree import ParseError

from checks.common import job_budget, single_thread_env
from generators.digital.stdcells import generate as stdcells, rail
from generators.klayout import generate as drc_deck, netlist_ref
from generators.klayout.manifest import check_version, executable, validate_manifest
from generators.pcells.tapvia import Inputs
from tools import artifact_ledger as ledger
from tools import analog_pex_ext as analog
from tools import mirrored_block_closure as mirrored
from tools import mirrored_flow_ir_em as pdn
from tools import multicell_fast_harness as characterization
from tools import utility_cells as utilities
from tools import openrcx_rules as openrcx
from tools import sram_tile_invariance as sram
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs
from tools.shard_plan import parse_json
from tools.release_closure import open_directory, safe_path

BLOCK_NAME = 'v22_diag_abutment_block'
PROFILE = 'mirrored_70nm'
SCHEMA = 1
VIEWS = ('block.gds', 'block.cdl')
TAP = 'TAPCELL_X1'
FILLERS = ('FILL_X1', 'FILL_X2', 'FILL_X4')
UTILITY_NAMES = ('ANTENNA_X1', 'DECAP_X4', 'DECAP_X8', 'DLY1_X1', 'ICG_X1', 'ICG_X2')
PILLARS = ('sram_invariance', 'mirrored_block', 'mirrored_pdn', 'utility_cells',
           'openrcx_rules', 'analog_pex', 'fast_characterization')
DIAGMODEL = 'openrcx_diagmodel'
DIAGMODULE = 'tools.openrcx_diagmodel'
DIAGMANIFEST = 'openrcx-diagmodel.manifest.json'
DIAGRULES = 'openrcx-diagmodel.rules'
IMPLANT_FAULT = 'diagonal_implant4_fault'
WELL_FAULT = 'diagonal_well4_fault'
LVS_FAULT = 'lvs_utility_fault'
TAMPER = 'tampered_pillar_receipt'
HARDENING = 'hardening_probes'
CONTROLS = (IMPLANT_FAULT, WELL_FAULT, LVS_FAULT, TAMPER, HARDENING)
SOURCE_HASHES = {
    'generators/digital/liberty/bench.py': '0db1b2a9d8dcbf3454392beda640106ed16d15c3d5bb27650749a864424e8273',
    'tools/fast_characterization.py': '620452dca0da88cba07881429935aa3308d529b862f8b0556c19bf50ffff5c4f',
}
REGRESSION = sram.Regression

# Origins are in 190 nm placement sites. Match opposite edges at selected
# seams while offsetting row origins and tap intervals. Leave the 150th and
# 300th sites clear for the PDN.
DESIGN = (
    ((0, TAP, ()), (5, 'INV_X1', ('EDGE0', 'EDGE0_Y')),
     (28, 'INV_X1', ('CLK', 'clk_buf')), (95, 'NAND2_X1', ('NA', 'NB', 'NY')),
     (135, 'FILL_X2', ()), (139, TAP, ()), (146, 'FILL_X1', ()), (157, TAP, ()),
     (228, TAP, ()), (291, 'INV_X1', ('TAIL0', 'TAIL0_Y')), (297, TAP, ())),
    ((1, TAP, ()), (5, 'ICG_X1', ('clk_buf', 'EN', 'TE', 'gated')),
     (98, 'FILL_X1', ()), (101, 'ANTENNA_X1', ('gated',)), (142, 'DECAP_X4', ()),
     (153, TAP, ()), (161, 'NAND2_X1', ('NC', 'ND', 'NZ')), (209, TAP, ()),
     (274, TAP, ()), (286, 'FILL_X1', ()), (291, 'INV_X1', ('TAIL1', 'TAIL1_Y')), (298, TAP, ())),
    ((1, 'INV_X1', ('EDGE2', 'EDGE2_Y')), (10, TAP, ()), (99, 'DLY1_X1', ('gated', 'delayed')),
     (135, 'FILL_X2', ()), (138, TAP, ()), (146, 'FILL_X1', ()), (155, TAP, ()),
     (167, 'ICG_X2', ('CLK2', 'EN2', 'TE2', 'GCK2')), (278, 'DECAP_X8', ()),
     (288, TAP, ()), (292, 'INV_X1', ('TAIL2', 'TAIL2_Y')), (297, TAP, ())),
    ((1, TAP, ()), (27, 'INV_X1', ('EDGE3', 'EDGE3_Y')), (81, TAP, ()),
     (135, 'INV_X1', ('delayed', 'OUT')), (156, TAP, ()),
     (206, 'DFF_X1', ('D', 'DCLK', 'Q')), (280, TAP, ()),
     (291, 'INV_X1', ('TAIL3', 'TAIL3_Y')), (298, TAP, ())),
)
ROUTED = {'clk_buf': 1, 'gated': 2, 'delayed': 3}


def fixture(inputs):
    names = {name for row in DESIGN for _, name, _ in row} | set(FILLERS)
    cells = {
        name: (utilities.build_utility_cell if name in UTILITY_NAMES else stdcells.build)(
            name, rail_profile=PROFILE)
        for name in sorted(names)
    }
    site = cells['FILL_X1'].width
    width = 303 * site
    height = cells[TAP].height
    outer = rail.profile_rail_width(PROFILE)
    shared = rail.profile_rail_width('full_140nm')
    reach = int(inputs.rule('PRJ.WELL.TAP.1'))
    rows, spans = [], []
    tap_origins = []
    for index, design in enumerate(DESIGN):
        row = []
        x = 0
        for start, name, nets in (*design, (width // site, None, ())):
            for filler in mirrored.fill(start * site - x, cells):
                row.append(mirrored.Placement(filler, x, index))
                x += cells[filler].width
            if name is not None:
                row.append(mirrored.Placement(name, x, index, nets))
                x += cells[name].width
        rows.append(tuple(row))
        taps = [p.x for p in row if p.master == TAP]
        spans.append(mirrored.tap_spans(taps, width, cells[TAP].width, height, reach))
        tap_origins.append(taps[0])
    if any((x // site) % 2 != row % 2 for row, x in enumerate(tap_origins)):
        raise REGRESSION('Odd rows must offset the leading tap by an odd number of sites')
    dbu_um = Decimal(inputs.dbu_nm.numerator) / inputs.dbu_nm.denominator / 1000
    plan = pdn.PlacementPlan(cells, tuple(rows), width, height, outer, shared, 0, reach, dbu_um)
    grid = pdn.power_grid(plan, inputs, strap_pitch_um=float(150 * site * dbu_um))
    for cell in cells.values():
        sram.assert_rails(cell, outer, inputs)
        if cell.height != height or cell.width % site:
            raise REGRESSION(f'{cell.name}: wrong cell envelope')
    if (width <= reach or width % inputs.grid or outer < inputs.rule('METAL1.1')
            or (site * inputs.dbu_nm, height * inputs.dbu_nm) != (190, 1400)
            or (outer * inputs.dbu_nm, shared * inputs.dbu_nm) != (70, 140)):
        raise REGRESSION('Wrong block envelope or rail widths')
    return plan, grid, spans


def diagonal_contacts(plan):
    """Enumerate touching opposite corners at exact shared row boundaries."""
    contacts = {'vss_seam_pairs': [], 'vdd_seam_pairs': []}
    for index, (lower, upper) in enumerate(pairwise(plan.rows), 1):
        key = 'vdd_seam_pairs' if index % 2 else 'vss_seam_pairs'
        for a in lower:
            for b in upper:
                if (a.master in UTILITY_NAMES) == (b.master in UTILITY_NAMES):
                    continue
                a_right = a.x + plan.cells[a.master].width
                b_right = b.x + plan.cells[b.master].width
                if a_right == b.x or b_right == a.x:
                    contacts[key].append(dict(lower=a.master, upper=b.master, lower_x_dbu=a.x, upper_x_dbu=b.x,
                                              corner_dbu=[max(a.x, b.x), index * plan.height]))
    for key, pairs in contacts.items():
        covered = {p[role] for p in pairs for role in ('lower', 'upper')} & set(UTILITY_NAMES)
        if covered != set(UTILITY_NAMES):
            raise REGRESSION(f'{key}: missing diagonal utility contacts for {sorted(set(UTILITY_NAMES) - covered)}')
    counterpart = {p[role] for pairs in contacts.values() for p in pairs for role in ('lower', 'upper')}
    if not {'INV_X1', 'NAND2_X1', 'DFF_X1', TAP}.issubset(counterpart) or not counterpart.intersection(FILLERS):
        raise REGRESSION('Diagonal contacts lack shipped logic, well tap or filler neighbors')
    return contacts


def geometry_record(plan, grid, spans, inputs):
    active_layer = sram.layers(inputs, 'active')
    active_bounds = []
    for row in plan.rows:
        bounds = [(placed.x + r.x1, placed.x + r.x2) for placed in row
                  if placed.master not in (TAP, *FILLERS) for r in plan.cells[placed.master].rectangles
                  if (r.layer, r.datatype) == active_layer]
        left, right = min(a for a, _ in bounds), max(b for _, b in bounds)
        if right - left <= plan.reach:
            raise REGRESSION('Active devices do not span multiple tap intervals')
        active_bounds.append([left, right])
    return dict(width_dbu=plan.width, height_dbu=plan.top, row_height_dbu=plan.height, dbu_nm=str(inputs.dbu_nm),
                orientations=['R0', 'MX', 'R0', 'MX'], site_dbu=plan.cells['FILL_X1'].width,
                outer_rail_dbu=plan.outer_rail, shared_rail_dbu=plan.shared_rail, rail_nets=list(pdn.RAIL_NETS),
                tap_reach_dbu=plan.reach, tap_spans_dbu=spans, active_x_bounds_dbu=active_bounds,
                diagonal_contacts=diagonal_contacts(plan),
                placements=[[dict(master=p.master, x_dbu=p.x, nets=list(p.nets)) for p in row] for row in plan.rows],
                straps=[dict(net=s.net, left_dbu=s.left, right_dbu=s.right, cut_xs_dbu=list(s.cut_xs))
                        for s in grid.straps], rail_cut_ys_dbu=list(grid.rail_ys))


def draw_cells(db, layout, top, plan):
    endpoints = defaultdict(list)
    instances = []
    mos = diodes = 0
    for row in plan.rows:
        for placed in row:
            cell = plan.cells[placed.master]
            xf = mirrored.placement_transform(db, placed, plan.height, None)
            for rect in cell.rectangles:
                shapes = top.shapes(layout.layer(rect.layer, rect.datatype))
                shapes.insert(db.Box(*sram.dimensions(rect)).transformed(xf))
            if placed.master in (TAP, *FILLERS):
                continue
            utility = placed.master in UTILITY_NAMES
            ports = (cell.ports if utility else stdcells.topology(placed.master)[0])[:-2]
            bindings = dict(zip(ports, placed.nets, strict=True))
            instance = f'X{len(instances)}'
            instances.append(f'{instance} {" ".join((*placed.nets, "VDD", "VSS"))} {placed.master}')
            mos += sum(line.startswith('M') for line in cell.cdl.splitlines()) if utility else len(cell.devices)
            diodes += sum(line.startswith('XJ ') for line in cell.cdl.splitlines()) if utility else 0
            accesses = mirrored.ports_at(cell, db)
            for layer, purpose, name, x, y in cell.labels:
                if name in ('VDD', 'VSS'):
                    continue
                point = xf * db.Point(x, y)
                if name in bindings:
                    net = bindings[name]
                    endpoints[net].append((layer, accesses[name].transformed(xf)))
                    if net in ROUTED and len(endpoints[net]) != 1:
                        continue
                    label = netlist_ref.hierarchy_name((), net) if net in ROUTED else net
                else:
                    label = netlist_ref.hierarchy_name((instance.lower(),), name)
                top.shapes(layout.layer(layer, purpose)).insert(db.Text(label, point.x, point.y))
    return endpoints, instances, mos, diodes


def route_signals(db, layout, top, inputs, plan, endpoints):
    numbers = {name: layout.layer(*sram.layers(inputs, name))
               for name in ('metal1', 'metal2', 'metal3', 'via1', 'via2')}
    shapes = {name: top.shapes(number) for name, number in numbers.items()}
    metal1 = db.Region(shapes['metal1']).merged()
    m1_gds, _ = sram.layers(inputs, 'metal1')
    m3_gds, _ = sram.layers(inputs, 'metal3')
    grid = int(inputs.grid)
    r1 = int(inputs.rule('VIA1.1')) // 2
    r2 = int(inputs.rule('VIA2.1')) // 2
    e1 = int(inputs.rule('METAL1.4'))
    e2 = int(inputs.rule('METAL2.4'))
    e3 = int(inputs.rule('METAL3.3'))
    radius = int(inputs.rule('METAL3.1')) // 2

    for net, seam in ROUTED.items():
        track = seam * plan.height
        xs = []
        for layer, access in endpoints[net]:
            y = access.center().y // grid * grid
            if layer == m1_gds:
                x = access.center().x // grid * grid
                cut1 = db.Box(x - r1, y - r1, x + r1, y + r1)
                spacing = int(inputs.rule('METAL1.2'))
                other = metal1 - metal1.interacting(db.Region(cut1))
                for landing in (cut1.enlarged(0, e1), cut1.enlarged(e1, 0)):
                    if (db.Region(landing.enlarged(spacing)) & other).is_empty():
                        shapes['metal1'].insert(landing)
                        break
                else:
                    raise REGRESSION(f'{net}: Via1 enclosure cannot fit {access}')
                shapes['via1'].insert(cut1)
                cut2 = db.Box(x - r2, y - r2, x + r2, y + r2)
                shapes['metal2'].insert(cut2.enlarged(e2))
                shapes['via2'].insert(cut2)
                end = y + (r2 + e3 if y > track else -r2 - e3)
            elif layer == m3_gds:
                # The utility's existing M3 bus is the access. GCK leaves
                # from its far end to clear the adjacent gck_b bus.
                inset = 2 * radius + grid
                x = access.right - inset if net == 'gated' and y < track else access.left + inset
                end = y
            else:
                raise REGRESSION(f'{net}: unexpected signal pin layer {layer}')
            shapes['metal3'].insert(db.Box(x-radius, min(end, track-radius), x+radius, max(end, track+radius)))
            xs.append(x)
        shapes['metal3'].insert(db.Box(min(xs)-radius, track-radius, max(xs)+radius, track+radius))


def plant_corner_fault(db, layout, top, inputs, geometry, fault):
    if fault == IMPLANT_FAULT:
        # Retract the DECAP corner at the shared VDD seam. The cut is
        # narrower than the mandatory spacing between the remaining edges.
        pairs = geometry['diagonal_contacts']['vdd_seam_pairs']
        x, y = next(p['corner_dbu'] for p in pairs if p['upper'] == 'DECAP_X4')
        grid = int(inputs.grid)
        layer = 'pimplant'
        cuts = [db.Box(x-8*grid, y-15*grid, x+8*grid, y+15*grid)]
    else:
        # Leave a narrow seam-facing well projection between two corner cuts.
        pairs = geometry['diagonal_contacts']['vdd_seam_pairs']
        x, y = next(p['corner_dbu'] for p in pairs if p['upper'] == 'ANTENNA_X1' and p['lower'] == 'FILL_X2')
        grid = int(inputs.grid)
        layer = 'nwell'
        cuts = [db.Box(x-180*grid, y-80*grid, x-20*grid, y+80*grid),
                db.Box(x+20*grid, y-80*grid, x+180*grid, y+80*grid)]
    shapes = top.shapes(layout.layer(*sram.layers(inputs, layer)))
    changed = db.Region(shapes) - db.Region(cuts)
    shapes.clear()
    shapes.insert(changed)
    return [x, y]


def build_diagonal_abutment_block(directory, *, fault=None):
    """Write deterministic block GDS and CDL to an existing scratch directory."""
    import klayout.db as db

    if fault not in (None, IMPLANT_FAULT, WELL_FAULT, LVS_FAULT):
        raise ValueError(f'Unknown physical control: {fault}')
    inputs = Inputs()
    plan, grid, spans = fixture(inputs)
    geometry = geometry_record(plan, grid, spans, inputs)
    check_version(db.__version__, validate_manifest()['tools']['klayout']['version'])
    layout = db.Layout()
    layout.dbu = float(plan.dbu_um)
    top = layout.create_cell(BLOCK_NAME)
    endpoints, instances, mos, diodes = draw_cells(db, layout, top, plan)
    route_signals(db, layout, top, inputs, plan, endpoints)
    labels = top.shapes(layout.layer(*sram.layers(inputs, 'metal1', 'label')))
    straps, bands = pdn.draw_straps(db, top, layout, inputs, plan, grid, labels)
    regions = mirrored.row_regions(db, top, layout, inputs)
    lef = pdn.techlef(ROOT/'tech')
    crossing = int(max((box[2] - box[0])*1000/inputs.dbu_nm for _, _, box in rail.via_rectangles(lef)))
    mirrored.check_seams(db, regions, plan.width, plan.height, plan.outer_rail, int(inputs.grid), crossing, lef)
    for first, second in zip(straps[::2], straps[1::2], strict=True):
        mirrored.check_power(db, regions, dict((first, second)), bands)
    if fault in (IMPLANT_FAULT, WELL_FAULT):
        geometry['fault_corner_dbu'] = plant_corner_fault(db, layout, top, inputs, geometry, fault)
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    layout.write(str(directory/VIEWS[0]), options)
    definitions = ''.join(cell.cdl if name in UTILITY_NAMES else stdcells.cdl(cell)
                          for name, cell in plan.cells.items() if name not in (TAP, *FILLERS))
    ports = [net for net in endpoints if net not in ROUTED] + ['VDD', 'VSS']
    if fault == LVS_FAULT:
        index = next(i for i, line in enumerate(instances) if line.endswith(' ICG_X1'))
        instance, ck, enable, *rest = instances[index].split()
        instances[index] = ' '.join((instance, enable, ck, *rest))
    cdl = [f'.subckt {BLOCK_NAME} {" ".join(ports)}', *instances, f'.ends {BLOCK_NAME}', '']
    (directory/VIEWS[1]).write_text(definitions + '\n'.join(cdl), encoding='ascii')
    return dict(geometry, transistors=mos, diodes=diodes, signal_accesses={net: len(endpoints[net]) for net in ROUTED})


def build_sram_members(directory, profile):
    directory.mkdir()
    with patch.object(rail, 'DEFAULT_RAIL_PROFILE', profile):
        members, _ = sram.build_members(directory)
    return members


def audit_v22_pillars(work, supplied=None):
    """Check all local contracts and verify the exact bytes of any supplied evidence."""
    supplied = supplied or {}
    if supplied.keys() - {*PILLARS, DIAGMODEL}:
        raise ValueError('Unknown pillar identifier')

    # Validate submitted bytes before doing the more expensive local replay.
    external = {name: verify_pillar(name, bundle, work) for name, bundle in sorted(supplied.items())}
    inputs = Inputs()
    plan, grid, spans = fixture(inputs)
    geometry_record(plan, grid, spans, inputs)
    widths = {profile: rail.profile_rail_width(profile) * inputs.dbu_nm
              for profile in ('mirrored_70nm', 'full_140nm')}
    if widths != {'mirrored_70nm': 70, 'full_140nm': 140} or pdn.SITE != PROFILE or mirrored.PROFILE != PROFILE:
        raise REGRESSION('Mirrored rail profile changed')
    if (pdn.IR_LIMITS != {'total_ir_drop_pct': 2.5}
            or pdn.EM_LIMITS != {'max_m1_current_density_ma_per_um': 1.0, 'max_via1_current_ma': 0.25}
            or pdn.RAIL_NETS != ('VSS', 'VDD', 'VSS', 'VDD', 'VSS')):
        raise REGRESSION('Mirrored PDN contract changed')
    if utilities.CELL_NAMES != UTILITY_NAMES or set(utilities.PORTS) != set(UTILITY_NAMES):
        raise REGRESSION('Utility cell inventory changed')
    if openrcx.SELECTORS != {'min': 'low', 'typ': 'typ', 'max': 'high'}:
        raise REGRESSION('OpenRCX selector contract changed')
    if (analog.VIA_RELATIVE_TOLERANCE != 0.02 or analog.METALS != tuple(f'metal{i}' for i in range(1, 7))
            or analog.VIAS != tuple(f'via{i}' for i in range(1, 6))):
        raise REGRESSION('Analog PEX contract changed')
    if characterization.SOURCE_PATHS != tuple(SOURCE_HASHES):
        raise REGRESSION('Characterization source inventory changed')
    characterization.verify_sources({'source_hashes': SOURCE_HASHES})

    # These ten promoted v2.2 tools are the fixed inventory for the schema-1 ledger.
    impacts = {}
    for relative in (
        'tools/analog_pex_ext.py', 'tools/fast_characterization.py', 'tools/integrated_closure.py',
        'tools/mirrored_block_closure.py', 'tools/mirrored_flow_ir_em.py', 'tools/multicell_fast_harness.py',
        'tools/openrcx_diagmodel.py', 'tools/openrcx_rules.py', 'tools/sram_tile_invariance.py',
        'tools/utility_cells.py',
    ):
        impact = ledger.affected_artifacts([relative])
        if impact['direct'] != ['release_status'] or impact['transitive']:
            raise REGRESSION(f'{relative}: unexpected artifact ledger impact')
        impacts[relative] = impact['direct']

    with TemporaryDirectory(prefix='sram-', dir=work) as directory:
        folder = Path(directory)
        profiles = (rail.DEFAULT_RAIL_PROFILE, PROFILE)
        if job_budget() >= 2:
            # The two builds run with isolated rail defaults and generator caches.
            with ProcessPoolExecutor(max_workers=2) as pool:
                baseline, migrated = pool.map(build_sram_members, (folder/'baseline', folder/'migrated'), profiles)
        else:
            baseline = build_sram_members(folder/'baseline', profiles[0])
            migrated = build_sram_members(folder/'migrated', profiles[1])
    if baseline != migrated:
        raise REGRESSION('SRAM members changed with the mirrored default')
    local = {
        'sram_invariance': dict(baseline=baseline, mirrored_default=migrated,
                                catalog_contract_sha256=sram.CATALOG_CONTRACT_SHA256),
        'mirrored_block': dict(rails_nm={name: int(width) for name, width in widths.items()}),
        'mirrored_pdn': dict(ir_limits=pdn.IR_LIMITS, em_limits=pdn.EM_LIMITS, rail_nets=list(pdn.RAIL_NETS)),
        'utility_cells': dict(cells=list(utilities.CELL_NAMES)),
        'openrcx_rules': dict(selectors=openrcx.SELECTORS),
        'analog_pex': dict(via_relative_tolerance=analog.VIA_RELATIVE_TOLERANCE),
        'fast_characterization': dict(source_sha256=SOURCE_HASHES),
    }
    pillars = {name: dict(local=record, **external.get(name, {'status': 'not_supplied'}))
               for name, record in local.items()}
    deferred = 'not_supplied' if find_spec(DIAGMODULE) else 'deferred_slot'
    pillars[DIAGMODEL] = external.get(DIAGMODEL, {'status': deferred})
    return dict(pillars=pillars, artifact_ledger=impacts)


def read_pillar(name, path):
    """Snapshot a pillar receipt and the companion files its seal refers to."""
    path = safe_path(path)
    if name not in (*PILLARS, DIAGMODEL):
        raise ValueError(f'Unknown pillar {name}')
    default = {'mirrored_pdn': 'closure.json', 'openrcx_rules': openrcx.MANIFEST,
               'analog_pex': analog.RECEIPT}.get(name, sram.RECEIPT)
    if path.is_dir():
        path /= default
    parent = path.parent
    primary = path.name
    with open_directory(parent) as fd:
        before = os.fstat(fd)

        def read(filename):
            return sram.read_file(fd, filename, limit=sram.ARTIFACT_LIMIT)

        def member_files():
            with sram.pinned_directory(fd, 'members') as members:
                for master in sram.FROZEN_MEMBERS:
                    with sram.pinned_directory(members, master) as member:
                        for file in sram.ARTIFACTS:
                            yield f'{master}.{file}', sram.read_file(member, file, limit=sram.ARTIFACT_LIMIT)

        if name == 'openrcx_rules':
            if primary == openrcx.MANIFEST:
                candidates = [child for child in os.listdir(fd) if child.endswith('.rules')]
                if len(candidates) != 1:
                    raise ValueError('Select the OpenRCX rules file when its directory contains multiple rules')
                primary = candidates[0]
            if not primary.endswith('.rules'):
                raise ValueError('Expected an OpenRCX rules file or its manifest')
            bundle = {openrcx.MANIFEST: read(openrcx.MANIFEST), 'openrcx.rules': read(primary)}
        elif name == DIAGMODEL:
            if primary not in (DIAGMANIFEST, DIAGRULES, sram.RECEIPT):
                raise ValueError('Expected a DIAGMODEL receipt, manifest or rules file')
            bundle = {file: read(file) for file in (DIAGMANIFEST, DIAGRULES)}
            if primary == sram.RECEIPT or sram.RECEIPT in os.listdir(fd):
                bundle[sram.RECEIPT] = read(sram.RECEIPT)
                if find_spec(DIAGMODULE):
                    for file in sorted(import_module(DIAGMODULE).RECEIPT_FILES - bundle.keys()):
                        bundle[file] = read(file)
        else:
            stored_name = primary if name == 'mirrored_pdn' and primary == 'ir-em-receipt.json' else default
            bundle = {stored_name: read(primary)}
            if name == 'sram_invariance':
                bundle.update(member_files())
            if name == 'mirrored_block':
                bundle.update({file: read(file) for file in VIEWS})
        if not sram.unchanged(before, parent.lstat()):
            raise ValueError(f'{name}: pillar directory changed during read')
    return bundle


def verify_diagmodel(bundle, work):
    """Verify the published DIAGMODEL ON schema, including an optional correlation receipt."""
    manifest = parse_json(bundle[DIAGMANIFEST])
    rules = bundle[DIAGRULES]
    inputs = {f'{name}_sha256': sram.digest(raw) for name, raw in openrcx._inputs().items()}
    digests = {**inputs, 'openrcx_rules_sha256': sram.digest(rules)}
    mesh = ('base_mesh_convergence_max_pct', 'diagunder_mesh_convergence_max_pct')
    sram.fields(manifest, (*digests, *mesh, 'corner', 'schema_version'), 'DIAGMODEL manifest')
    if (sram.integer(manifest['schema_version']) != 1 or manifest['corner'] not in tuple(openrcx.SELECTORS)
            or any(manifest[key] != value for key, value in digests.items())
            or any(not pdn.finite_number(manifest[key]) or not 0 <= manifest[key] <= openrcx.MAX_MESH_DELTA
                   for key in mesh)
            or rules.splitlines()[2:3] != [b'DIAGMODEL ON'] or b' DIAGUNDER\n' not in rules):
        raise ValueError('Invalid DIAGMODEL manifest, digest or rules')
    if sram.RECEIPT not in bundle:
        return DIAGMANIFEST

    def native_json(record):
        return (json.dumps(record, sort_keys=True, indent=2, allow_nan=False) + '\n').encode('utf-8')

    receipt = parse_json(bundle[sram.RECEIPT])
    body_keys = ('schema_version', 'status', 'extraction_version', 'files', 'openroad_version', 'corners')
    gate_statuses = ('total_cap_gate_status', 'mutual_cap_gate_status')
    qualification = ('qualification_outcome', *gate_statuses)
    if any(key in receipt for key in qualification):
        body_keys += qualification
    else:
        gate_statuses = ()
    if 'controls' in receipt:
        body_keys += ('controls',)
    sram.fields(receipt, (*body_keys, 'receipt_sha256'), 'DIAGMODEL receipt')
    body = {key: receipt[key] for key in body_keys}
    sram.fields(body['corners'], openrcx.SELECTORS, 'DIAGMODEL corners')
    if (manifest['corner'] != 'typ' or bundle[DIAGMANIFEST] != native_json(manifest)
            or bundle[sram.RECEIPT] != native_json(receipt)
            or body['extraction_version'] != '2.0' or sram.integer(body['schema_version']) != 1
            or sram.integer(body['status']) not in (0, 1)
            or not isinstance(body['openroad_version'], str) or not body['openroad_version']
            or receipt['receipt_sha256'] != sram.digest(native_json(body))
            or body['files'] != {key: sram.digest(raw) for key, raw in bundle.items() if key != sram.RECEIPT}
            or body['corners']['typ'].get('on_rules_sha256') != digests['openrcx_rules_sha256']):
        raise ValueError('Stale or invalid DIAGMODEL correlation receipt')

    if (body['status'] != 0 or body.get('qualification_outcome', 'qualified') != 'qualified'
            or any(sram.integer(body[key]) for key in gate_statuses)):
        raise ValueError('Unsuccessful DIAGMODEL correlation receipt')
    controls = ('corrupted_diagunder_live', 'diagmodel_off_regression_control')
    failures = ('baseline_failures', 'total_cap_failures', 'mutual_cap_failures') if gate_statuses else ('failures',)
    for corner, row in body['corners'].items():
        sram.fields(row.get('live_controls'), controls, f'DIAGMODEL {corner} live controls')
        for mode in ('off', 'on', 'triple'):
            sram.check_digest(row[f'{mode}_rules_sha256'])
        if (not isinstance(row.get('measurements'), dict) or not row['measurements']
                or any(row.get(key) != [] for key in failures) or sram.integer(row['parser_warnings'])
                or any(sram.integer(row[key]) for key in gate_statuses)
                or any(result.get('passed') is not True for result in row['live_controls'].values())):
            raise ValueError(f'Unsuccessful DIAGMODEL correlation at {corner}')
    if 'controls' in body:
        sram.fields(body['controls'], (*controls, 'stale_manifest_digest', 'hardening_probes'), 'DIAGMODEL controls')
        if any(result.get('passed') is not True for result in body['controls'].values()):
            raise ValueError('Unsuccessful DIAGMODEL receipt controls')
    if find_spec(DIAGMODULE):
        with TemporaryDirectory(prefix='diagmodel-', dir=work) as directory:
            snapshot = Path(directory)
            for name, raw in bundle.items():
                sram.write_private_file(snapshot/name, raw)
            import_module(DIAGMODULE).verify_receipt(snapshot)
    return sram.RECEIPT


def verify_block_drc(record):
    sram.fields(record, ('status', 'non_density_errors', 'markers', 'density_warnings'), 'block DRC')
    rules = sram.drc_rules(drc_deck.load_tech())
    markers = record['markers']
    sram.fields(markers, rules, 'block DRC markers')
    errors = warnings = 0
    for rule, severity in rules.items():
        count = sram.integer(markers[rule])
        if severity == 'warning':
            warnings += count
        else:
            errors += count
    if (sram.integer(record['status']) or errors or sram.integer(record['non_density_errors'])
            or sram.integer(record['density_warnings']) != warnings):
        raise ValueError('Unsuccessful or inconsistent block DRC evidence')


def verify_block_lvs(record):
    sram.fields(record, ('status', 'message', 'rail_short', 'extracted_mos', 'reference_mos'), 'block LVS')
    if (sram.integer(record['status']) or sram.integer(record['rail_short'])
            or record['message'] != lvs.lvs_message('match')
            or sram.integer(record['extracted_mos'], minimum=1) != sram.integer(record['reference_mos'], minimum=1)):
        raise ValueError('Unsuccessful or inconsistent block LVS evidence')


def verify_block_controls(controls):
    sram.fields(controls, mirrored.CONTROLS, 'mirrored-block controls')
    taps = controls[mirrored.UNTAPPED]
    sram.fields(taps, ('status', *mirrored.TAP_REMOVALS), 'mirrored-block tap control')
    faults = (controls[mirrored.UNFLIPPED], taps, controls[mirrored.OPEN], controls[mirrored.GAP],
              *(taps[name] for name in mirrored.TAP_REMOVALS))
    if any(not isinstance(result, dict) or result.get('status') != 1 for result in faults):
        raise ValueError('Undetected fault in mirrored-block controls')
    refusals = ('existing_output', 'symlink', 'duplicate_key', 'nan', 'infinity', 'negative_infinity',
                'infinite_exponent', 'boolean_integer', 'world_writable', 'shared_group', 'foreign_owner',
                'named_access_acl', 'named_default_acl')
    if controls['hardening_probes'] != dict.fromkeys(refusals, 2) | {'upg_0775_umask_0002': 0}:
        raise ValueError('Unsuccessful mirrored-block hardening controls')


def verify_pdn_evidence(record):
    if (sram.integer(record['schema']) != 1 or record.get('passed') is not True
            or record.get('limits') != pdn.IR_LIMITS | pdn.EM_LIMITS
            or record.get('reason') is not None or record.get('violations') != []
            or record.get('fault') is not None or record.get('corner') != 'high' or pdn.limit_violations(record)):
        raise ValueError('Invalid or unsuccessful IR/EM measurements')
    sram.fields(record.get('rails'), ('outer', 'shared'), 'measured PDN rails')
    for key, width in (('outer', 0.07), ('shared', 0.14)):
        group = record['rails'][key]
        if group.get('rail_width_um') != width:
            raise ValueError('IR/EM receipt has incompatible rail widths')
        for metric in (*pdn.EM_LIMITS, 'worst_vdd_drop_mv', 'worst_vss_bounce_mv'):
            if not pdn.finite_number(group.get(metric)) or not 0 <= group[metric] <= record[metric]:
                raise ValueError(f'Invalid PDN rail measurement: {metric}')


def verify_flow_evidence(record):
    sram.fields(record, ('passed', 'klayout_version', 'drc', 'lvs', 'ir_em', 'sram', 'controls'), 'flow evidence')
    pin = validate_manifest()['tools']['klayout']['version']
    if record['klayout_version'] != pin:
        raise ValueError(f'Expected KLayout version {pin} in flow evidence')
    if (record['passed'] is not True or sorted(record['sram']['members']) != sorted(sram.FROZEN_MEMBERS)
            or sram.integer(record['sram']['default_cells']) != 54):
        raise ValueError('Unsuccessful mirrored flow evidence')
    verify_block_drc(record['drc'])
    verify_block_lvs(record['lvs'])
    verify_pdn_evidence(record['ir_em'])

    controls = record['controls']
    sram.fields(controls, (pdn.MISSING_TAP, pdn.UNFLIPPED, pdn.MISSING_STRAPS, pdn.OVERLOAD), 'flow controls')
    tap, seam = controls[pdn.MISSING_TAP], controls[pdn.UNFLIPPED]
    if (tap['passed'] is not False or tap['reason'] != pdn.TAP_RULE
            or [sram.integer(row) for row in tap['affected_rows']] != [0, 1, 2, 3]
            or sram.integer(tap['markers']) < 4):
        raise ValueError('Invalid missing-tap control evidence')
    if (seam['passed'] is not False or seam['reason'] != 'rail_polarity_collision'
            or [sram.integer(row) for row in seam['seams']] != [1, 2]
            or sram.integer(seam['lvs']['status']) != 1
            or seam['lvs']['message'] != lvs.lvs_message('mismatch')):
        raise ValueError('Invalid unflipped-row control evidence')
    for fault, reason, required in ((pdn.MISSING_STRAPS, 'ir_drop_exceeded', pdn.IR_LIMITS),
                                    (pdn.OVERLOAD, 'em_limit_exceeded', pdn.EM_LIMITS)):
        result = controls[fault]
        violations = pdn.limit_violations(result)
        if (result['passed'] is not False or result['fault'] != fault or result['reason'] != reason
                or result['limits'] != pdn.IR_LIMITS | pdn.EM_LIMITS or result['violations'] != violations
                or not set(required).issubset(violations)):
            raise ValueError(f'Invalid {fault} control evidence')
    outer = controls[pdn.OVERLOAD]['rails']['outer']['max_m1_current_density_ma_per_um']
    if not pdn.finite_number(outer) or outer <= pdn.EM_LIMITS['max_m1_current_density_ma_per_um']:
        raise ValueError('Invalid overload control outer rail evidence')


def verify_utility_evidence(record):
    sram.fields(record, ('schema_version', 'physical', 'electrical', 'scan', 'controls'), 'utility receipt')
    if (sram.integer(record['schema_version']) != 1
            or record['scan'] != utilities.verify_scan_chain(utilities._SCAN_EXAMPLE)):
        raise ValueError('Invalid utility receipt schema or scan chain')
    profiles = record['physical']['profiles']
    sram.fields(profiles, utilities.RAIL_PROFILES, 'utility physical profiles')
    for cases in profiles.values():
        sram.fields(cases, UTILITY_NAMES, 'utility physical cases')
        for case in cases.values():
            if (case['drc']['report_complete'] is not True
                    or sram.integer(case['drc']['non_density_errors']) != 0
                    or any(sram.integer(value) for value in case['drc']['violations'].values())
                    or case['lvs'] != {'match': True, 'message': lvs.lvs_message('match')}):
                raise ValueError('Unsuccessful utility physical evidence')
    electrical = record['electrical']
    cells = electrical['cells']
    sram.fields(cells, UTILITY_NAMES, 'utility electrical cases')
    x4, x8 = (cells[name]['cap_f'] for name in utilities.DECAPS)
    if (not x8 > 1.8*x4 > 0 or electrical['corner'] != 'tt' or electrical['ngspice'] != utilities.NGSPICE_VERSION
            or any(cells[name]['leakage_a'] >= 1e-5 for name in utilities.DECAPS)
            or any(cells['ICG_X2'][f'{edge}_transition_ps'] >= cells['ICG_X1'][f'{edge}_transition_ps']
                   for edge in ('rise', 'fall'))):
        raise ValueError('Unsuccessful utility electrical evidence')
    sram.fields(record['controls'], utilities.NEGATIVE_CONTROLS, 'utility controls')
    for name in utilities.NEGATIVE_CONTROLS:
        if record['controls'][name].get('refused') is not True:
            raise ValueError('Missing utility negative-control refusal')
    if record['controls']['shorted_decap']['lvs'] != {'match': False, 'message': lvs.lvs_message('mismatch')}:
        raise ValueError('Missing shorted decap LVS mismatch')


def verify_analog_evidence(record):
    fields = ('schema_version', 'tool_versions', 'drc', 'mos', 'kelvin', 'mom', 'controls')
    sram.fields(record, fields, 'analog receipt')
    if (sram.integer(record['schema_version']) != 1 or not record['drc']
            or any(sram.integer(row['violations']) for row in record['drc'].values())):
        raise ValueError('Invalid analog schema or nonzero DRC')
    sram.fields(record['mos'], analog.MOS_DEVICES, 'analog MOS devices')
    for rows in record['mos'].values():
        sram.fields(rows, [str(n) for n in analog.FINGERS], 'analog MOS fingers')
        values = {int(n): row for n, row in rows.items()}
        analog.require_gate_scaling(values)
        analog.require_current_scaling(values)
    sram.fields(record['kelvin'], ('res_poly', 'metal5', 'metal6', 'm1_m6'), 'analog Kelvin coupons')
    for coupon, rows in record['kelvin'].items():
        sram.fields(rows, analog.CORNERS, 'analog Kelvin corners')
        for corner, row in rows.items():
            analog.require_kelvin(row, f'{coupon}/{corner}')
        analog.require_kelvin_order(rows, coupon)
    sram.fields(record['mom'], [str(n) for n in analog.MOM_FINGERS], 'analog MOM fingers')
    analog.require_mom_scaling({int(n): row for n, row in record['mom'].items()})
    expected = {'missing_via5': 'OpenCircuit', 'shorted_cap_mom': 'MomShortError',
                'unscaled_via5_low': 'ViaResidualError', 'wrong_finger_count': 'FingerScalingError'}
    controls = record['controls']
    sram.fields(controls, expected, 'analog controls')
    for name, error in expected.items():
        row = controls[name]
        if row.get('error') != error or not isinstance(row.get('reason'), str) or not row['reason'].strip():
            raise ValueError(f'Invalid analog control evidence: {name}')


def verify_pillar(name, bundle, work):
    """Apply the original verifier or the published receipt schema to a snapshot."""
    try:
        if name == 'openrcx_rules':
            primary = openrcx.MANIFEST
            sram.fields(bundle, (primary, 'openrcx.rules'), 'OpenRCX evidence')
            parse_json(bundle[primary])
            with TemporaryDirectory(prefix='openrcx-', dir=work) as directory:
                for file, raw in bundle.items():
                    sram.write_private_file(Path(directory)/file, raw)
                openrcx.verify_rules_manifest(Path(directory)/'openrcx.rules')
        elif name == DIAGMODEL:
            expected = {DIAGMANIFEST, DIAGRULES}
            if sram.RECEIPT in bundle:
                expected = (import_module(DIAGMODULE).RECEIPT_FILES if find_spec(DIAGMODULE)
                            else expected | {sram.RECEIPT})
            sram.fields(bundle, expected, 'DIAGMODEL evidence')
            primary = verify_diagmodel(bundle, work)
        elif name == 'sram_invariance':
            primary = sram.RECEIPT
            members = {f'{master}.{file}' for master in sram.FROZEN_MEMBERS for file in sram.ARTIFACTS}
            sram.fields(bundle, (primary, *members), 'SRAM evidence')
            tech = drc_deck.load_tech()
            record = sram.validate_receipt(bundle[primary], tech, allow_partial=False)
            for master, member in record['members'].items():
                for file in sram.ARTIFACTS:
                    if sram.digest(bundle[f'{master}.{file}']) != member[file]:
                        raise ValueError(f'SRAM view digest disagrees: {master}/{file}')
            selected_pdk, _ = sram.expected_pdk(tech)
            frozen_inputs = ({path.as_posix(): digest for path, digest in digests.items()}
                             for digests in (selected_pdk, sram.FROZEN_PDK))
            if record['pdk']['files'] not in frozen_inputs:
                raise ValueError('SRAM installed PDK does not match the frozen digests')
        elif name == 'mirrored_block':
            primary = sram.RECEIPT
            sram.fields(bundle, (primary, *VIEWS), 'mirrored block evidence')
            # The producer captures DRC, LVS and its controls independently.
            record = mirrored.decode_receipt(bundle[primary], allow_partial=True)
            if mirrored.artifact_hashes({file: bundle[file] for file in VIEWS}) != record['artifacts']:
                raise ValueError('Mirrored-block artifact digests disagree')
            verify_block_drc(record['drc'])
            verify_block_lvs(record['lvs'])
            verify_block_controls(record['controls'])
            for profile in ('baseline', 'migrated'):
                sram.validate_members(record['invariance'][profile])
            if (record['geometry']['outer_rail_dbu'] != 140 or record['geometry']['shared_rail_dbu'] != 280
                    or record['lvs']['extracted_mos'] != sram.integer(record['geometry']['transistors'], minimum=1)
                    or sram.integer(record['erc']['status'])):
                raise ValueError('Mirrored block receipt contains failing or incompatible measurements')
        else:
            (primary,) = bundle
            record = parse_json(bundle[primary])
            if name == 'mirrored_pdn' and primary == 'closure.json':
                verify_flow_evidence(record)
            elif name == 'mirrored_pdn' and primary == 'ir-em-receipt.json':
                raise ValueError('requires closure.json with the KLayout version and all four controls')
            elif name == 'utility_cells' and primary == sram.RECEIPT:
                verify_utility_evidence(record)
            elif name == 'analog_pex' and primary == analog.RECEIPT:
                verify_analog_evidence(record)
            elif name == 'fast_characterization' and primary == sram.RECEIPT:
                characterization.verify_receipt(record, root=ROOT)
            else:
                raise ValueError('Unexpected pillar receipt name')
    except (AttributeError, KeyError, TypeError, ValueError, AssertionError, ArithmeticError, StopIteration,
            REGRESSION) as error:
        raise ValueError(f'{name}: {error}') from error
    return dict(status='verified', receipt_sha256=sram.digest(bundle[primary]),
                files={file: sram.digest(raw) for file, raw in sorted(bundle.items())})


def bind_decks(pdk, work):
    """Audit the installed decks against the live generator, then stage the audited bytes."""
    tech = drc_deck.load_tech()
    expected_drc = drc_deck.render(tech)['drc/zpdk45.drc'].encode('utf-8')
    expected_lvs = lvs.deck(work/'expected')
    expected = {
        sram.DECK: expected_drc,
        mirrored.LVS_SCRIPT: expected_lvs.read_bytes(),
        mirrored.LVS_HELPER: expected_lvs.with_name(mirrored.LVS_HELPER.name).read_bytes(),
    }
    installed = {}
    with open_directory(safe_path(pdk)) as root_fd:
        with sram.pinned_directory(root_fd, 'libs.tech') as tech_fd:
            with sram.pinned_directory(tech_fd, 'klayout') as klayout_fd:
                for path, content in expected.items():
                    with sram.pinned_directory(klayout_fd, path.parent.name) as directory:
                        raw = sram.read_file(directory, path.name, limit=sram.ARTIFACT_LIMIT)
                    if raw != content:
                        raise ValueError(f'Installed deck or helper does not match the shipped generator: {path}')
                    sram.write_private_file(work/path.name, raw)
                    installed[path.as_posix()] = sram.digest(raw)
    return tech, installed


def drc_result(case, deck, tech, application):
    report = case/'block.lyrdb'
    drc.invoke_deck(application, deck, ['-rd', f'input={case/VIEWS[0]}', '-rd', f'report={report}',
                                      '-rd', f'cell={BLOCK_NAME}'], 120)
    drc.report_complete(report, deck, tech)
    counts, warnings = drc.report_counts(report, tech)
    markers = {rule['id']: counts[rule['id']] for rule in drc_deck.output_rules(tech)}
    errors = sum(n for rule, n in markers.items() if rule not in warnings)
    return dict(status=int(bool(errors)), report_complete=1, non_density_errors=errors, markers=markers,
                density_warnings=sum(counts[rule] for rule in warnings))


def lvs_result(case, work, tools, application):
    import klayout.db as db

    reference = case/'reference.json'
    native, report = case/'reference.native', case/'block.lvsdb'
    reference.write_text(lvs.parse_netlist(case/VIEWS[1], BLOCK_NAME, None), encoding='utf-8')
    lvs.reference(reference)
    lvs.prepare_reference(work/mirrored.LVS_HELPER.name, reference, native, tools, timeout=120)
    command = [application, '-b', '-r', str(work/mirrored.LVS_SCRIPT.name), '-rd', f'input={case/VIEWS[0]}',
               '-rd', f'reference_native={native}', '-rd', f'report={report}']
    result = lvs.lvs_invoke('Integrated block LVS', command, 120)
    code = lvs.outcome(result.stdout)
    database = db.LayoutVsSchematic()
    database.read(str(report))

    def counts(netlist):
        circuit = netlist.circuit_by_name(BLOCK_NAME)
        if circuit is None:
            raise ValueError('LVS report is missing the block circuit')
        mos = [d for d in circuit.each_device() if d.device_class().name in ('nfet_core', 'pfet_core')]
        diode = sum(d.device_class().name == 'dio_np' for d in circuit.each_device())
        supplies = {pin.name(): circuit.net_for_pin(pin.id()).name for pin in circuit.each_pin()
                    if pin.name() in ('VSS', 'VDD')}
        if set(supplies.values()) != {'VDD', 'VSS'}:
            raise REGRESSION('LVS report lacks two distinct supply nets')
        return int(sum(d.parameter('M') for d in mos)), len(mos), diode

    extracted_mos, extracted_classes, extracted_diodes = counts(database.netlist())
    reference_mos, reference_classes, reference_diodes = counts(database.reference)
    message = lvs.lvs_message('mismatch' if code else 'match')
    print(message, file=sys.stderr)
    return dict(status=code, message=message, extracted_mos=extracted_mos, reference_mos=reference_mos,
                extracted_mos_after_combining=extracted_classes, reference_mos_after_combining=reference_classes,
                extracted_diodes=extracted_diodes, reference_diodes=reference_diodes)


def sealed_read(raw, fields, label):
    record = parse_json(raw)
    sram.fields(record, (*fields, 'receipt_sha256'), label)
    if sram.canonical(record) != raw:
        raise ValueError(f'{label} must use canonical UTF-8 JSON')
    stored = record.pop('receipt_sha256')
    sram.check_digest(stored)
    if sram.digest(sram.canonical(record)) != stored:
        raise ValueError(f'{label} SHA-256 disagrees')
    return record


def hardening_probes(work):
    """Exercise the same publication, read and JSON guards as a block receipt."""
    record = {'schema': SCHEMA}

    def publish(path):
        with sram.stage_output(path) as stage:
            sram.write_receipt(stage, record)

    existing = work/'existing'
    publish(existing)
    original = sram.receipt_bytes(existing)
    refused = {'existing_output': sram.require_refusal(lambda: publish(existing), FileExistsError)}
    if original != sram.receipt_bytes(existing):
        raise REGRESSION('No-replace attempt altered the existing receipt')
    alias = work/'alias'
    alias.symlink_to(existing, target_is_directory=True)
    refused['symlink'] = sram.require_refusal(lambda: sram.receipt_bytes(alias/'..'/existing.name))
    path = work/'insecure'
    path.mkdir()
    with open_directory(path) as directory:
        os.fchmod(directory, 0o777)
        refused['world_writable'] = sram.require_refusal(lambda: publish(path/'receipt'))
        os.fchmod(directory, 0o775)
        user = pwd.getpwuid(os.geteuid())
        with patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=['other_member'])):
            refused['shared_group'] = sram.require_refusal(lambda: publish(path/'receipt'))
        with patch.object(os, 'fstat', return_value=SimpleNamespace(st_uid=os.geteuid()+1)):
            refused['foreign_owner'] = sram.require_refusal(lambda: sram.trusted_parent(directory))
        acl_entries = ((1, 7, -1), (2, 7, os.geteuid()), (4, 5, -1), (16, 5, -1), (32, 5, -1))
        acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', tag, rights, uid & 0xffffffff)
                                             for tag, rights, uid in acl_entries)
        for kind in ('access', 'default'):
            attribute = f'system.posix_acl_{kind}'
            os.setxattr(directory, attribute, acl)
            try:
                refused[f'named_{kind}_acl'] = sram.require_refusal(lambda: publish(path/'receipt'))
            finally:
                os.removexattr(directory, attribute)
        os.fchmod(directory, 0o775)
        mask = os.umask(0o002)
        try:
            with (patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=[user.pw_name])),
                  patch.object(pwd, 'getpwall', return_value=[user])):
                publish(path/'private')
                if sram.receipt_bytes(path/'private') != original:
                    raise REGRESSION('Private user group publication altered the receipt')
        finally:
            os.umask(mask)
    malformed = {'duplicate_key': b'{"schema":1,"schema":1}', 'invalid_utf8': b'{"schema":"\xff"}',
                 'nan': b'{"schema":NaN}', 'infinity': b'{"schema":Infinity}',
                 'negative_infinity': b'{"schema":-Infinity}', 'infinite_exponent': b'{"schema":1e999}'}
    for name, raw in malformed.items():
        refused[name] = sram.require_refusal(lambda: parse_json(raw))
    refused['boolean_integer'] = sram.require_refusal(lambda: sram.integer(True))
    return {**refused, 'upg_0775_umask_0002': 0}


def tamper_control(work):
    """Drive a wrong bench digest through the capture entry point."""
    source = work/'characterization.json'
    hashes = dict(SOURCE_HASHES)
    bench = characterization.SOURCE_PATHS[0]
    hashes[bench] = 'f' + hashes[bench][1:]
    candidate = dict(schema_version=1, tool_versions={'ngspice': characterization.NGSPICE_VERSION},
                     omp_thread_limit=1, half_window_ps=8, source_hashes=hashes)
    sram.write_private_file(source, sram.canonical(candidate))
    out = work/'must-not-publish'
    with redirect_stderr(StringIO()) as stderr:
        status = main(['capture', '--out', str(out), '--pillar-receipt', f'fast_characterization={source}'])
    if status != 2 or os.path.lexists(out) or f'Source hash mismatch for {bench}' not in stderr.getvalue():
        raise REGRESSION('Tampered pillar receipt escaped capture refusal')
    return dict(status=status, published=0, source=bench)


def check_marker_location(report, rule, corner, dbu_um):
    import klayout.rdb as rdb

    database = rdb.ReportDatabase()
    database.load(str(report))
    category = next(c for c in database.each_category() if c.name() == rule)
    x, y = (v * dbu_um for v in corner)
    for item in database.each_item_per_category(category.rdb_id()):
        for value in item.each_value():
            if value.is_edge_pair():
                box = value.edge_pair().bbox()
                if box.left <= x <= box.right and box.bottom <= y <= box.top:
                    return
    raise REGRESSION(f'{rule} markers did not intersect the planted seam corner')


def run_controls(work, tech, app, tools):
    controls = {}
    for fault, rule in ((IMPLANT_FAULT, 'IMPLANT.4'), (WELL_FAULT, 'WELL.4')):
        case = work/fault
        case.mkdir()
        geometry = build_diagonal_abutment_block(case, fault=fault)
        result = drc_result(case, work/sram.DECK.name, tech, app)
        if result['status'] != 1 or not result['markers'][rule]:
            raise REGRESSION(f'{fault} escaped live KLayout DRC')
        corner = geometry['fault_corner_dbu']
        check_marker_location(case/'block.lyrdb', rule, corner, float(Inputs().dbu_nm/1000))
        controls[fault] = dict(status=1, rule=rule, violations=result['markers'][rule], corner_dbu=corner)
    case = work/LVS_FAULT
    case.mkdir()
    build_diagonal_abutment_block(case, fault=LVS_FAULT)
    result = lvs_result(case, work, tools, app)
    if result['status'] != 1 or result['message'] != lvs.lvs_message('mismatch'):
        raise REGRESSION(f'{LVS_FAULT} escaped live KLayout LVS')
    for name, probe in ((TAMPER, tamper_control), (HARDENING, hardening_probes)):
        folder = work/name
        folder.mkdir()
        controls[name] = probe(folder)
    return {**controls, LVS_FAULT: result}


def build_record(work, pdk, supplied, *, run_drc, run_lvs, controls):
    audit = audit_v22_pillars(work, supplied)
    case = work/'block'
    case.mkdir()
    geometry = build_diagonal_abutment_block(case)
    views = {name: (case/name).read_bytes() for name in VIEWS}
    record = dict(schema=SCHEMA, block=BLOCK_NAME, rail_profile=PROFILE, geometry=geometry, audit=audit,
                  artifacts=mirrored.artifact_hashes(views), kit=None, drc=None, lvs=None, controls=None)
    if not (run_drc or run_lvs or controls):
        return record, views

    tools = validate_manifest()['tools']
    version = tools['klayout']['application']['version']
    app = executable('klayout')
    tech, record['kit'] = bind_decks(pdk, work)
    env = single_thread_env(extra={'RUBYOPT': '--disable-gems', 'QT_QPA_PLATFORM': 'offscreen'})
    with patch.dict(os.environ, env):
        check_version(drc.invoke([app, '-b', '-v'], 120).stdout.strip(), f'KLayout {version}')
        record['klayout_version'] = version
        if run_drc:
            result = drc_result(case, work/sram.DECK.name, tech, app)
            if result['status']:
                errors = {key: n for key, n in result['markers'].items() if n and not key.startswith('PRJ.DENSITY.')}
                raise REGRESSION(f'KLayout DRC failed: {errors}')
            record['drc'] = result
        if run_lvs:
            result = lvs_result(case, work, tools, app)
            if (result['status'] or result['extracted_mos'] != result['reference_mos']
                    or result['reference_mos'] != geometry['transistors']
                    or result['extracted_diodes'] != result['reference_diodes']
                    or result['reference_diodes'] != geometry['diodes']):
                raise REGRESSION(f'KLayout LVS failed: {result}')
            record['lvs'] = result
        if controls:
            record['controls'] = run_controls(work, tech, app, tools)
    return record, views


def capture(out, pdk=ROOT/'build/pdk', *, run_drc=False, run_lvs=False, run_controls=False, pillar_receipts=None):
    """Publish a new private closure directory atomically after all requested gates pass."""
    out = safe_path(out)
    with sram.stage_output(out) as stage, TemporaryDirectory(prefix='v22-integrated-') as scratch:
        if os.path.lexists(out):
            raise FileExistsError('Closure output already exists')
        supplied = {name: read_pillar(name, path) for name, path in (pillar_receipts or {}).items()}
        record, views = build_record(Path(scratch), pdk, supplied, run_drc=run_drc, run_lvs=run_lvs,
                                     controls=run_controls)
        for name, raw in views.items():
            sram.write_private_file(stage/name, raw)
        if supplied:
            sram.make_private_directory(stage/'pillars')
            for name, files in supplied.items():
                target = stage/'pillars'/name
                sram.make_private_directory(target)
                for file, raw in files.items():
                    sram.write_private_file(target/file, raw)
                sram.sync_directory(target)
            sram.sync_directory(stage/'pillars')
        sram.write_receipt(stage, record)
    return record


def read_publication(path, *, allow_partial):
    with sram.receipt_directory(path) as directory:
        raw = sram.read_file(directory, sram.RECEIPT, limit=sram.RECEIPT_LIMIT, private=True)
        keys = ('schema', 'block', 'rail_profile', 'geometry', 'audit', 'artifacts', 'kit', 'drc', 'lvs', 'controls')
        if 'klayout_version' in parse_json(raw):
            keys += ('klayout_version',)
        record = sealed_read(raw, keys, 'integrated closure receipt')
        if (sram.integer(record['schema']) != SCHEMA or record['block'] != BLOCK_NAME
                or record['rail_profile'] != PROFILE):
            raise ValueError('Invalid integrated closure schema or block identity')
        for key in ('drc', 'lvs', 'controls'):
            if record[key] is None:
                if not allow_partial:
                    raise ValueError(f'Missing {key} evidence; partial verification requires --allow-partial')
            elif not isinstance(record[key], dict):
                raise ValueError(f'Invalid {key} evidence')
        views = {name: sram.read_file(directory, name, limit=sram.ARTIFACT_LIMIT, private=True) for name in VIEWS}
        if mirrored.artifact_hashes(views) != record['artifacts']:
            raise ValueError('Block GDS or CDL digest differs from the receipt')
        supplied = read_companions(directory, record['audit'])
        if set(os.listdir(directory)) != {sram.RECEIPT, *VIEWS, *(['pillars'] if supplied else [])}:
            raise ValueError('Unexpected integrated closure directory contents')
    return record, views, supplied


def read_companions(directory, audit):
    sram.fields(audit, ('pillars', 'artifact_ledger'), 'pillar audit')
    sram.fields(audit['pillars'], (*PILLARS, DIAGMODEL), 'pillar audit results')
    supplied = {}
    expected = {name: row['files'] for name, row in audit['pillars'].items() if row['status'] == 'verified'}
    if expected:
        with sram.pinned_directory(directory, 'pillars', private=True) as parent:
            if set(os.listdir(parent)) != expected.keys():
                raise ValueError('Unexpected pillar directories')
            for name, files in expected.items():
                with sram.pinned_directory(parent, name, private=True) as child:
                    if not isinstance(files, dict) or set(os.listdir(child)) != files.keys():
                        raise ValueError(f'Unexpected files in pillar {name}')
                    supplied[name] = {file: sram.read_file(child, file, limit=sram.ARTIFACT_LIMIT, private=True)
                                      for file in files}
                if mirrored.artifact_hashes(supplied[name]) != files:
                    raise ValueError(f'Bound receipt artifact digest differs for pillar {name}')
    return supplied


def verify(path, pdk=ROOT/'build/pdk', *, allow_partial=False):
    """Verify private bytes and replay all recorded checks against the current tree."""
    record, views, supplied = read_publication(path, allow_partial=allow_partial)
    with TemporaryDirectory(prefix='v22-integrated-verify-') as folder:
        actual, rebuilt = build_record(Path(folder), pdk, supplied, run_drc=record['drc'] is not None,
                                       run_lvs=record['lvs'] is not None, controls=record['controls'] is not None)
    audit = actual['audit']
    impacts = audit['artifact_ledger']
    legacy_names = {path: 'tools/v22_' + Path(path).name for path in impacts}
    saved_ledger = record['audit']['artifact_ledger']
    if isinstance(saved_ledger, dict) and saved_ledger.keys() == set(legacy_names.values()):
        # Replay the complete old spelling on the rebuilt payload, after checking the original seal.
        audit['artifact_ledger'] = {legacy_names[path]: impact for path, impact in impacts.items()}
        local = audit['pillars']['fast_characterization']['local']
        local['source_sha256'] = {legacy_names.get(path, path): digest
                                  for path, digest in local['source_sha256'].items()}
    if rebuilt != views or sram.canonical(record) != sram.canonical(actual):
        raise REGRESSION('Live checks or deterministic views disagree with the closure receipt')
    return record


def main(argv=None, *, announce=True):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    live = actions.add_parser('capture', allow_abbrev=False)
    live.add_argument('--out', required=True, type=Path)
    live.add_argument('--run-drc', action='store_true')
    live.add_argument('--run-lvs', action='store_true')
    live.add_argument('--run-controls', action='store_true')
    pillar_names = (*PILLARS, DIAGMODEL)
    live.add_argument('--pillar-receipt', action='append', metavar='NAME=PATH', default=[],
                      help=f'attach a receipt for one of {", ".join(pillar_names)} (repeatable)')
    replay = actions.add_parser('verify', allow_abbrev=False)
    replay.add_argument('--receipt', required=True, type=Path)
    replay.add_argument('--allow-partial', action='store_true')
    for action in (live, replay):
        action.add_argument('--pdk', type=Path, default=ROOT/'build/pdk')
    args = parser.parse_args(argv)
    try:
        if args.action == 'capture':
            receipts = {}
            for entry in args.pillar_receipt:
                name, separator, path = entry.partition('=')
                if not separator or not path or name in receipts or name not in pillar_names:
                    raise ValueError('Expected a unique --pillar-receipt NAME=PATH for a known pillar')
                receipts[name] = path
            capture(args.out, args.pdk, run_drc=args.run_drc, run_lvs=args.run_lvs, run_controls=args.run_controls,
                    pillar_receipts=receipts)
        else:
            verify(args.receipt, args.pdk, allow_partial=args.allow_partial)
    except REGRESSION as error:
        if announce:
            print(f'Integrated closure regression: {error}', file=sys.stderr)
        return 1
    except (drc.CLIError, AttributeError, ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError,
            ParseError) as error:
        if announce:
            print(f'Integrated closure refused: {error}', file=sys.stderr)
        return 2
    if announce:
        print(f'Integrated closure {args.action}: pass')
    return 0


if __name__ == '__main__':
    sys.exit(main())
