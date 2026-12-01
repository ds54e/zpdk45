# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bind the public LDO extraction to the saved physical and schematic inputs."""
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import sys

from checks.common import write_json
from checks.examples.ldo.views import check as views
from checks.pex import netlist_oracle
from checks.pex.layout_rc import check as wire
from examples.analog.layout.build import write_gds
from examples.analog.ldo import layout
from generators.pcells.tapvia import Inputs
from generators.pex import layout_ports


def read_saved(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f'expected a distinct saved file: {path.name}')
    return path.read_bytes()


def fingerprints(paths):
    return {path: sha256(read_saved(path)).hexdigest() for path in paths}


def verify_files(expected):
    for path, actual in fingerprints(expected).items():
        if actual != expected[path]:
            raise ValueError(f'saved input identity changed: {path.name}')


def relative_ids(identities, work):
    return {str(path.relative_to(work)): digest for path, digest in identities.items()}


@dataclass(frozen=True)
class Drawing:
    gds: Path
    schematic: Path
    placements: Path
    cell: str = views.TOP


def replay_mask(kit, work, env, design, native_schematic, guarded):
    geometry = layout.build(design, kit)
    regenerated = work/'replayed-ldo.gds'
    write_gds(geometry, regenerated, kit)
    gds = kit/views.EXAMPLE/'layout/ldo.gds'
    if read_saved(regenerated) != read_saved(gds):
        raise ValueError('installed mask differs from the fresh saved LDO mask')
    ports = views.check_mask(gds, design, kit)
    placements = work/'placements.json'
    layout.write_placements(geometry, placements)
    drawing = Drawing(gds, guarded, placements)

    inputs = fingerprints((gds, placements, guarded, native_schematic))
    drc_path, lvs_path = work/'ldo.lyrdb', work/'ldo.lvsdb'
    drc = views.check_drc(kit, gds, drc_path, env)
    lvs = views.check_lvs(kit, gds, lvs_path, native_schematic, design, env)
    verify_files(inputs)
    inputs.update(fingerprints((drc_path, lvs_path)))
    return drawing, ports, drc, lvs, inputs


@dataclass(frozen=True)
class Extracted:
    corner: str
    path: Path
    deck: wire.Deck
    identity: dict
    measurements: dict


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate field in extraction report')
    return fields


def verify_output(path, expected, schematic, corner, kit, report_path):
    verify_files(expected)
    text = read_saved(path).decode('ascii')
    deck = wire.read_deck(text, schematic, corner, kit)
    log = read_saved(report_path).decode('utf-8')
    data = json.loads(log, object_pairs_hook=unique_fields)
    # The public layout-RC report has a fixed field contract without an
    # embedded version. The saved binding record below carries a version.
    json.dumps(data, allow_nan=False)
    if type(data['refusals']) is not int or data['connected_poly_components'] != len(deck.terminals):
        raise ValueError('extraction report has an invalid refusal or device count')
    report = wire.verify_report(log, deck, corner, schematic, float(Inputs(kit).dbu_nm))

    resistors = netlist_oracle.elements(text, 'R')
    net_names = {net for net, in schematic.reference['expected_nets']}
    resistor_nodes = {node for _, a, b, _ in resistors for node in (a, b)}
    totals = report['net_totals_F']
    if (not net_names <= resistor_nodes
            or not all(math.isfinite(value) and value > 0 for value in totals.values())):
        raise ValueError('a physical net lacks finite positive interconnect R or C')
    drain, gate, _, _ = deck.terminals['XMPASS']
    routes = {}
    for net, terminal, node in (('VOUT', 'XMPASS.D', drain), ('PASS_GATE', 'XMPASS.G', gate)):
        value = netlist_oracle.resistance(text, net, node)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f'{net} to {terminal} lacks finite positive wire resistance')
        routes[net] = dict(terminal=terminal, node=node, resistance_ohm=value)
    return deck, dict(refusals=report['refusals'], resistor_count=len(resistors),
                      capacitor_count=len(deck.capacitors), net_capacitance_F=totals, routes=routes)


def extract(drawing, schematic, corner, kit, work, env, expected):
    verify_files(expected)
    path = work/f'{corner}.spice'
    report = work/f'{corner}.report.json'
    if any(p.exists() or p.is_symlink() for p in (path, report)):
        raise ValueError(f'{corner}: extraction outputs already exist')
    # KLayout's embedded Python reads installed technology text as UTF-8.
    env = {**env, 'LC_ALL': 'C.UTF-8', 'ZPDK45_JOBS': '1',
           'OPENBLAS_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1',
           'ZPDK45_PEX_SECTION_STORE': str(work/'sections')}
    process = views.invoke([sys.executable, wire.CLI, '--layout', drawing.gds, '--cell', drawing.cell,
                            '--netlist', drawing.schematic, '--placements', drawing.placements,
                            '--output', path, '--rc-corner', corner], work, corner, env)
    if process.returncode != 0 or process.stdout != 'LVS: match (connectivity and drawn device parameters)\n':
        raise ValueError(f'{corner}: public extraction did not complete with a matching mask; see {corner}.log')
    report.write_text(process.stderr, encoding='utf-8')
    output_ids = fingerprints((path, report))
    deck, measurements = verify_output(path, {**expected, **output_ids}, schematic, corner, kit, report)
    identity = {**expected, **output_ids}
    write_json(work/f'{corner}.inputs.json',
               dict(schema_version=1, cell=drawing.cell, rc_corner=corner, sha256=relative_ids(identity, work)))
    return Extracted(corner, path, deck, identity, measurements)


def output_fault(extracted, path):
    """Move the entire extracted VOUT net behind one common series resistor."""
    if path.exists() or path.is_symlink():
        raise ValueError('output fault deck already exists')
    lines = extracted.deck.text.splitlines()
    resistors = netlist_oracle.elements(extracted.deck.text, 'R')
    inside = 'post_layout_output_landing'
    if any(inside in line.lower().split() for line in lines):
        raise ValueError('diagnostic node already exists')
    circuit = '\n'.join([*lines[:2], *(' '.join(inside if token == 'VOUT' else token
                                               for token in line.split()) for line in lines[2:-1]),
                         f'R{len(resistors)} {inside} VOUT 10000', lines[-1], ''])
    before = extracted.measurements['routes']['VOUT']
    drain = before['node'] if before['node'] != 'VOUT' else inside
    after = netlist_oracle.resistance(circuit, 'VOUT', drain)
    wire.compare_ratio(after - before['resistance_ohm'], 10000)
    path.write_text(circuit, encoding='ascii')
    return after


def schematic_reference(path, kit, pins):
    schematic = layout_ports.parse_schematic(read_saved(path).decode('ascii'), kit)
    if schematic.reference['circuit'] != views.TOP or schematic.pins != tuple(pins):
        raise ValueError('extraction source differs from the LDO top and ordered ports')
    return schematic
