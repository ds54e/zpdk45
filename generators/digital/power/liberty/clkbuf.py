# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Characterize the SRAM clock driver on its qualified timing axes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from itertools import product
import json

from generators.digital.liberty import writer
from generators.digital.liberty.characterize.identity import json_bytes, write
from generators.digital.liberty.config import CORNERS, Grid, contracts
from generators.digital.liberty.parse import parse
from generators.digital.liberty.record import digest
from generators.digital.stdcells.generate import SRAM_CLOCK_PROTOTYPE as MASTER, topology
from .. import bench
from ..inventory import events, states
from . import tables

VIEWS = ('min', 'max')
RECORD = 'power-record.json'
DELAY = 'sram_clock_driver_delay'


@dataclass(frozen=True)
class Timing:
    qualification_sha256: str
    grid: Grid
    views: dict


def filename(corner, view):
    return f'zpdk45_clock_driver__{CORNERS[corner][2]}__{view}.lib'


def contract():
    alias = 'BUF_X4'
    if topology(MASTER) != topology(alias):
        raise ValueError('Clock driver and reference buffer topologies differ')
    return contracts((alias,))[alias]


def timing_grid(text, corner, view):
    lib = parse(text)
    voltage, temp, tag = CORNERS[corner]
    cell, = lib.children('cell')
    output, = (pin for pin in cell.children('pin') if pin.args == ('Y',))
    arc, = output.children('timing')
    template = writer.table_templates(lib)[DELAY]
    axes = writer.table_axes(template)
    if (lib.args != (f'zpdk45_std__{tag}__sram_clock__{view}',)
            or (float(lib.attrs['nom_voltage']), float(lib.attrs['nom_temperature'])) != (voltage, temp)
            or cell.args != (MASTER,) or arc.attrs.get('related_pin') != 'A'
            or arc.attrs.get('timing_sense') != 'positive_unate'
            or [template.attrs[f'variable_{i}'] for i in (1, 2)]
            != ['input_net_transition', 'total_output_net_capacitance']
            or {table.name for table in arc.groups} != {
                'cell_rise', 'rise_transition', 'cell_fall', 'fall_transition'}
            or len(arc.groups) != 4
            or any(table.args != (DELAY,) or writer.table_axes(template, table.attrs) != axes
                   for table in arc.groups)
            or float(output.attrs['max_capacitance'])*1000 != axes[1][-1]):
        raise ValueError(f'{corner}/{view}: invalid qualified clock-driver timing view')
    writer.read_values(text)
    return Grid(*axes)


def read_timing(directory):
    receipt = (directory/'qualification.json').read_bytes()
    qualification = json.loads(receipt)
    names = {filename(corner, view) for corner, view in product(CORNERS, VIEWS)}
    if qualification['master'] != MASTER or qualification['candidates'].keys() != names:
        raise ValueError('Expected six qualified clock-driver timing views')
    grids, views = [], {}
    for corner, view in product(CORNERS, VIEWS):
        name = filename(corner, view)
        raw = (directory/'liberty'/name).read_bytes()
        if digest(raw) != qualification['candidates'][name]:
            raise ValueError(f'{name}: qualified timing view digest differs')
        views[corner, view] = raw.decode('ascii')
        grids.append(timing_grid(views[corner, view], corner, view))
    grid = grids[0]
    if any(item != grid for item in grids):
        raise ValueError('Qualified timing views have different axes')
    return Timing(digest(receipt), grid, views)


def characterize(work, binary, timing, jobs):
    spec = contract()

    def measure(corner):
        folder = work/corner
        bench.prepare(folder, MASTER, corner)
        dynamic = []
        for event, slew, load in product(events(MASTER, spec),
                                         timing.grid.slews_ps, timing.grid.loads_ff):
            try:
                row, _ = bench.simulate(folder, binary, MASTER, spec, corner, event, slew, load)
            except ValueError as exc:
                raise ValueError(f'{corner}/{event.edge} at {slew:g} ps/{load:g} fF: {exc}') from exc
            dynamic.append(row)
        leakage = [bench.static(folder, binary, MASTER, spec, corner, state, output)[0]
                   for state, output in states(MASTER, spec)]
        piece = dict(header=dict(mode='production'), events=dynamic, leakage=leakage)
        write(folder/'measurements.json', json_bytes(piece))
        print(f'{corner}: measured {len(dynamic)} edge energies and {len(leakage)} leakage states',
              flush=True)
        return corner, {MASTER: tables.payload(piece, spec)}

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return dict(pool.map(measure, CORNERS))


def manifest(timing, views):
    return dict(schema=1, master=MASTER, qualification_sha256=timing.qualification_sha256,
                grid=asdict(timing.grid), files={
                    filename(*key): dict(timing_sha256=digest(parent.encode('ascii')),
                                         candidate_sha256=digest(views[key].encode('ascii')))
                    for key, parent in timing.views.items()})


def write_views(directory, timing, views):
    record = directory/RECORD
    record.unlink(missing_ok=True)
    for key, text in views.items():
        write(directory/filename(*key), text.encode('ascii'))
    write(record, json_bytes(manifest(timing, views)))


def assemble(directory, timing, cells):
    views = {}
    for key, parent in timing.views.items():
        data = cells[key[0]]
        text = tables.overlay(parent, data, grid=timing.grid)
        tables.verify(text, data, grid=timing.grid)
        views[key] = text
    write_views(directory, timing, views)
    return read_views(directory, timing)


def timing_structure(text):
    """Compare the complete library after removing the groups owned by power."""
    lib = parse(text)
    lib.groups = [group for group in lib.groups if group.name != 'power_lut_template']
    cell, = lib.children('cell')
    cell.groups = [group for group in cell.groups if group.name != 'leakage_power']
    for pin in cell.children('pin'):
        pin.groups = [group for group in pin.groups if group.name != 'internal_power']
    return lib


def read_views(directory, timing):
    """Check identities, unchanged timing and complete matching power pairs."""
    raw = (directory/RECORD).read_bytes()
    receipt = json.loads(raw)
    if receipt.get('qualification_sha256') != timing.qualification_sha256:
        raise ValueError('Timing qualification digest differs')
    views, power = {}, {}
    for key, parent in timing.views.items():
        name = filename(*key)
        row = receipt['files'].get(name, {})
        if row.get('timing_sha256') != digest(parent.encode('ascii')):
            raise ValueError(f'{name}: power record timing-parent digest differs')
        content = (directory/name).read_bytes()
        if row.get('candidate_sha256') != digest(content):
            raise ValueError(f'{name}: power record candidate digest differs')
        text = content.decode('ascii')
        if timing_structure(text) != timing_structure(parent):
            raise ValueError(f'{name}: candidate timing differs from the qualified view')
        groups, leakage = tables.read(text, (MASTER,), grid=timing.grid)[MASTER]
        if (len(groups) != 1 or (groups[0].owner, groups[0].related, groups[0].when) != ('Y', 'A', '')
                or (groups[0].slews_ps, groups[0].loads_ff) != (timing.grid.slews_ps, timing.grid.loads_ff)
                or tuple(when for when, _ in leakage) != ('!A', 'A')
                or any(power_w < 0 for _, power_w in leakage)):
            raise ValueError(f'{name}: incomplete clock-driver power payload')
        views[key] = text
        power[key] = (groups[0], leakage)
    if raw != json_bytes(manifest(timing, views)):
        raise ValueError('Unexpected power record inventory, schema or grid')
    for corner in CORNERS:
        if power[corner, 'min'] != power[corner, 'max']:
            raise ValueError(f'{corner}: min and max carry different power payloads')
    return views, power
