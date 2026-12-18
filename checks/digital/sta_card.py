# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Static timing evidence card: OpenSTA path arrivals against ngspice arrivals.

For every path the card keeps the raw difference to the STA late arrival and
the interval [early (1 - w), late (1 + w)] with the project widening w = 10%.
A measured SPICE arrival above the widened interval is false optimism and fails
the card, whatever a record declares about its boundary. A design with SRAM
macro paths awaiting SPICE measurements is INCONCLUSIVE unless another path fails.

Two negative controls run on every design, and both must fail. They are
recomputed from the extracted RC network of each path with an exact RC-tree
step response: the true wire resistance is 1.3x the extracted one (SPICE moves,
STA does not), and the extraction lost all coupling capacitance (STA moves,
SPICE does not). To catch one, it must take a passing path over the 10% interval, full-path or wire-only (`wire_rc_witness`).

The evidence has three classes, written to `evidence_mode` of every receipt:
`synthetic-fixture` builds paths from closed-form arithmetic with a fixed seed
and needs no tool; `supplied-paths` reads a JSON list of path records (`--paths`);
`measured-comparison` reads the `comparison.json` files below `--comparison-dir/<design>`.
`checks/digital/paths/compare.sh` writes that file layout for `counter4`, `divider` and `fracn`
only; it neither records coupling capacitance (`coupling_caps` per net) nor macro boundary paths,
and it has no `ramp_ctrl` or `sram_ctrl` flow, so those records come from another producer. The
card refuses a file whose own `design` differs from its directory, counts distinct physical
paths (the capture phases and modes of one timing path are observations of that path), and
requires the designated share of SRAM boundary paths. Entries from `macro_boundary_paths`
in comparison files count toward this share even after measurement. The supplied path count
must equal the declared tier, with the share of every design. Waveforms (`*.raw`, and the `*.dat` traces of
the ngspice `wrdata` command) below every scanned directory are deleted and counted before any
input is read or argument is parsed, so a refused input or option leaves none either.

A symbolic link in the path of a scanned directory, input or `--out`, or below a scanned directory, is
refused and never followed; a link with a waveform name is itself deleted. Inputs are strict JSON in regular files. `--out`
is replaced atomically (mode 0600) in a directory only its owner can write; `/dev/null` writes nothing.

    python3 -c "from checks.digital.sta_card import main; raise SystemExit(main())" --path-tier 20

The exit status is 0 for PASS and INCONCLUSIVE, 1 for FAIL and 2 for UNSUPPORTED or an
input that is incomplete or unreadable.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys

import numpy as np

from env.python_requirement import require_python

require_python()

from checks.digital.paths.results import RELATIVE_TOLERANCE
from checks.evidence_schema import validate_receipt
from tools.strict_io import DIRECTORY_FLAGS, _open_directory, atomic_write_file, parse_strict_json, safe_path

GATE = 'v50-digital-sta-card'
DESIGNS = ('fracn', 'ramp_ctrl', 'sram_ctrl')
TIERS = (20, 60, 100)
# The path count frozen by the path-count probe: 20 paths over the three designs.
DEFAULT_TIER = 20
SHARE = {'fracn': 2, 'ramp_ctrl': 2, 'sram_ctrl': 1}
LIMITS = ['limit.release-40-routed-timing', 'limit.parasitic-extraction']
SRAM_LIMITS = [*LIMITS, 'limit.sram-read-timing']
WIRE_R_SCALE = 1.3
CONTROLS = ('wire_r_1p3x', 'cc_zero')
MODES = ('synthetic-fixture', 'supplied-paths', 'measured-comparison')
ROWS = {'row_near': 'the macro answers like a read near the column periphery',
        'row_far': 'the macro answers like a read at the far end of the column'}
# Elmore of a uniform line and ln 2 for a lumped RC (the STA models).
ELMORE, LN2 = .3465, .693
LADDER_STEPS = 8
WAVEFORM_SUFFIXES = ('.raw', '.dat')
PURGE_ERRORS = (OSError, ValueError, RecursionError)
# The designated share of macro boundary paths among the SRAM paths: one in four (at least one).
SRAM_BOUNDARY_SHARE = 4


def walk(directory, label, refused, refuse_dir_names=()):
    """(parent descriptor, name, lstat result, path) of every entry below the open `directory` that is no directory.

    Each step is relative to a directory descriptor and follows no link, also none that appears during the scan.
    Links and entries that cannot be examined are added to `refused`. A directory whose name is in
    `refuse_dir_names` is added to `refused` instead of descended.
    """
    for name in sorted(os.listdir(directory)):
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if name in refuse_dir_names:
                    refused.append(ValueError(f'not a regular file (is a directory): {label / name}'))
                    continue
                child = os.open(name, DIRECTORY_FLAGS, dir_fd=directory)
                try:
                    yield from walk(child, label / name, refused, refuse_dir_names)
                finally:
                    os.close(child)
                continue
        except OSError as error:
            refused.append(error)
            continue
        if stat.S_ISLNK(info.st_mode):
            refused.append(ValueError(f'Unsafe path component, a symbolic link below a scanned directory: {label / name}'))
        yield directory, name, info, label / name


def sweep(top, label, remove, refused):
    """Bytes of the waveform entries below the open `top` directory, which are deleted when `remove` is set."""
    total = 0
    for directory, name, info, _ in walk(top, label, refused):
        if name.lower().endswith(WAVEFORM_SUFFIXES):
            try:
                if remove:
                    os.unlink(name, dir_fd=directory)  # the entry itself, also when it is a link
                total += info.st_size
            except OSError as error:
                refused.append(error)
    return total


def purge_raw(root):
    """Delete transient waveforms below root; return (bytes purged, bytes still retained).

    A missing or non-directory root holds nothing. A link in its path raises at once, one below it after the purge.
    """
    root = safe_path(root, allow_missing=True)
    if not root.is_dir():
        return 0, 0
    refused = []
    with _open_directory(root) as directory:
        purged = sweep(directory, root, True, refused)
        retained = sweep(directory, root, False, refused)
    if refused:
        raise refused[0]
    return purged, retained


def purge_all(run_dirs):
    """Purge every directory, also after one of them is refused; then raise the first refusal."""
    outcome, refused = [], []
    for directory in run_dirs:
        try:
            outcome.append(purge_raw(directory))
        except PURGE_ERRORS as error:
            refused.append(error)
    if refused:
        raise refused[0]
    return sum(o[0] for o in outcome), sum(o[1] for o in outcome)


def reachable_nodes(source, resistors):
    """Nodes connected to the source by resistor edges."""
    reached = {source}
    while new := {y for a, b, _ in resistors for x, y in ((a, b), (b, a)) if x in reached} - reached:
        reached |= new
    return reached


def rc_delay(network, wire_scale=1.0, coupling=True):
    """50% step delay in ps of an RC tree, the slowest of its sinks.

    `network` has the driver node `root`, an optional series `driver_r_ohm`, wire `resistors`
    [node, node, ohm], `node_caps_ff` to ground, `coupling_ff` per node (counted as ground
    capacitance, as the extraction does) and the `sinks`. The step response is exact.
    A sink at the ideal driver switches at 0 ps.
    """
    root, rdrv = network['root'], network.get('driver_r_ohm', 0.0)
    edges = [(a, b, r * wire_scale) for a, b, r in network['resistors']]
    source = root
    if rdrv > 0:
        source = '\0source'
        edges.append((source, root, rdrv))
    caps = dict(network['node_caps_ff'])
    for node, value in (network.get('coupling_ff', {}) if coupling else {}).items():
        caps[node] = caps.get(node, 0.0) + value
    caps.pop(source, None)  # an ideal driver holds its own node
    if not edges:
        return 0.0
    reached = reachable_nodes(source, edges) - {source}
    nodes = sorted({node for a, b, _ in edges for node in (a, b)} - {source})
    sinks = [sink for sink in network['sinks'] if rdrv > 0 or sink != root]
    if {*nodes, *caps, *sinks} - reached:
        raise ValueError('a capacitor, resistor or sink lies on a node that the resistors do not reach')
    if network['sinks'] and not sinks:
        raise ValueError('an ideal-driver RC network needs a downstream sink')
    index = {node: i for i, node in enumerate(nodes)}
    conductance = np.zeros((len(nodes), len(nodes)))
    for a, b, r in edges:
        if not r > 0:
            raise ValueError('a wire resistor must be positive')
        for x, y in ((a, b), (b, a)):
            if x in index:
                conductance[index[x], index[x]] += 1 / r
                if y in index:
                    conductance[index[x], index[y]] -= 1 / r
    root_caps = np.array([caps.get(node, 0.0) + 1e-6 for node in nodes])
    scale = np.sqrt(root_caps)
    rate, modes = np.linalg.eigh(conductance / scale[:, None] / scale[None, :])
    if rate[0] <= 0:
        raise ValueError('the network is not connected to its driver')
    weight = -(modes.T @ scale)
    slowest = 0.0
    for sink in sinks:
        row = modes[index[sink]] / scale[index[sink]] * weight
        low, high = 0.0, 60 / rate[0]
        for _ in range(80):
            middle = (low + high) / 2
            low, high = (middle, high) if 1 + (row * np.exp(-rate * middle)).sum() < .5 else (low, middle)
        slowest = max(slowest, high)
    return float(slowest) * 1e-3


def ladder(rdrv, r, cg, cc):
    """Uniform line of LADDER_STEPS sections (pi ends) behind a driver resistance."""
    nodes = [f'n{i}' for i in range(LADDER_STEPS + 1)]
    share = [.5 / LADDER_STEPS, *[1 / LADDER_STEPS] * (LADDER_STEPS - 1), .5 / LADDER_STEPS]
    return dict(root=nodes[0], driver_r_ohm=rdrv, sinks=[nodes[-1]],
                resistors=[[nodes[i], nodes[i + 1], r / LADDER_STEPS] for i in range(LADDER_STEPS)],
                node_caps_ff={n: cg * s for n, s in zip(nodes, share)},
                coupling_ff={n: cc * s for n, s in zip(nodes, share)})


def fixture_paths(tier=DEFAULT_TIER):
    """Deterministic synthetic paths: STA arrivals, SPICE arrival and the extracted RC network."""
    if tier not in TIERS:
        raise ValueError(f'path tier must be one of {TIERS}')
    state, paths = 20240601, []

    def pick(low, high):
        nonlocal state
        state = (state * 1103515245 + 12345) % 2**31
        return low + (state >> 8) % (high - low + 1)

    for design in DESIGNS:
        count = tier // 5 * SHARE[design]
        for index in range(count):
            # Short, medium and long routes. Long ones have a strong driver and little cell delay.
            kind = index % 4
            length = pick(*((20, 120), (120, 400), (20, 120), (400, 1000))[kind])
            cell, rdrv = (pick(30, 70), pick(150, 400)) if kind == 3 else (pick(40, 160), pick(400, 1200))
            r, cg, cc = 3.57 * length, .0268 * length, .0725 * length
            bias = pick(-30, 50) / 1000
            network = ladder(rdrv, r, cg, cc)
            sta_wire = ELMORE * 1e-3 * r * (cg + cc)
            sta_load = LN2 * 1e-3 * rdrv * (cg + cc)
            paths.append(dict(
                design=design, path_id=f'{design}/p{index:02d}', boundary=False,
                early_ps=.92 * cell + sta_load + sta_wire, late_ps=1.05 * cell + sta_load + sta_wire,
                spice_ps=cell * (1 + bias) + rc_delay(network), networks=[network]))
        if design == 'sram_ctrl':
            # The macro read arcs end at the SRAM boundary, where no transistor-level model exists.
            for path in paths[-count:][:max(1, count // 4)]:
                path.update(boundary=True, spice_ps=None, networks=[], rows=list(ROWS))
    return paths


def node_caps(net):
    """Wire capacitance of a `network_audit` net plus the receiver loads at their terminals."""
    caps = dict(net['wire_caps'])
    for load in net['loads']:
        if type(load['ff']) not in (int, float) or not 0 <= load['ff'] < math.inf:  # before the sum can hide it
            raise ValueError('a receiver load must be a non-negative number of fF')
        caps[load['terminal']] = caps.get(load['terminal'], 0.0) + load['ff']
    return caps


POINT_LISTS = ('launch_clock', 'data', 'capture_clock')
# Without point lists, a record names its physical path by these text fields and by nothing else.
PATH_NAMES = ('startpoint', 'endpoint')


def token(text):
    """A nonempty text without any whitespace, the grammar of a pin or master in a timing report."""
    return isinstance(text, str) and bool(text) and not any(ch.isspace() for ch in text)


def point_identity(point, key):
    """The (pin, master, edge) of one point of a path: nonempty pin and master texts and a Boolean edge, as `Point` has them."""
    if not isinstance(point, dict):
        raise ValueError(f'a {key} point must be an object')
    pin, master, edge = point.get('pin'), point.get('master'), point.get('rising')
    if not (token(pin) and token(master) and isinstance(edge, bool)):
        raise ValueError(f'a {key} point needs a pin and master token without whitespace and a Boolean rising edge')
    return [pin, master, edge]


def path_structure(timing):
    """The physical path of a `timing_path` record: its ordered (pin, master, edge) points only.

    Timing observations (slack, arrival, delay, slew, time, however they are nested) change between
    runs of one path and are never part of its identity. A record without point lists is identified
    by both its `startpoint` and `endpoint` texts.
    """
    if not isinstance(timing, dict):
        raise ValueError('a timing_path must be an object')
    if any(key in timing for key in POINT_LISTS):
        if not all(isinstance(timing.get(key) or [], list) for key in POINT_LISTS):
            raise ValueError('the point lists of a timing_path must be lists')
        structure = {key: [point_identity(point, key) for point in timing.get(key) or ()] for key in POINT_LISTS}
        if not structure['data']:
            raise ValueError('a timing_path with point lists needs a nonempty data list')
        return structure
    names = {key: timing.get(key) for key in PATH_NAMES}
    if not all(isinstance(value, str) and value.strip() for value in names.values()):
        raise ValueError('a timing_path needs point lists or nonblank startpoint and endpoint texts')
    return names


def read_entry(directory, name, path):
    """Strict JSON of the regular file `name` in the open `directory`; a link there is not followed."""
    opener = lambda entry, _: os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with open(name, 'rb', opener=opener) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f'the input is not a regular file: {path}')
        return parse_strict_json(stream.read(), str(path))


def read_json(path):
    """Strict JSON of a file whose path has no symbolic link, also none that appears after the check."""
    path = safe_path(path)
    with _open_directory(path.parent) as directory:
        return read_entry(directory, path.name, path)


def comparison_paths(directory, design):
    """Paths of the `comparison.json` files below `directory/design`: each mode and capture phase.

    The file must be a measured comparison of that design (`design` and `status`). Its timing path is the
    physical path (see `path_structure`): the modes and capture phases are observations of it and share
    its `physical_id`.
    The extracted network of a mode is its `network_audit`. A net may add `coupling_caps` (node to fF)
    and `driver_r_ohm` (zero for an ideal driver).
    A file may list `macro_boundary_paths` (path_id, early_ps, late_ps, the open `rows` and, when the
    boundary was measured, `spice_ps`, which is kept and judged like any other arrival).
    """
    paths, documents, refused = [], [], []
    base = safe_path(Path(directory) / design, allow_missing=True)
    if base.is_dir():  # listed and read through descriptors, so that a link that appears now is not followed
        with _open_directory(base) as top:
            documents = [(file, read_entry(parent, name, file)) for parent, name, info, file in walk(top, base, refused, ('comparison.json',))
                         if name == 'comparison.json' and not stat.S_ISLNK(info.st_mode)]
    if refused:
        raise refused[0]
    for file, data in documents:
        label = f'{design}/{file.parent.relative_to(base).as_posix()}'
        if data.get('design') != design or data.get('status') != 'measured':
            raise ValueError(f'{label}: the comparison is of design {data.get("design")!r} with status '
                             f'{data.get("status")!r}, not a measured {design}')
        timing = data.get('timing_path')
        modes = data.get('modes', {})
        if modes and not (isinstance(timing, dict) and timing):
            raise ValueError(f'{label}: a comparison with modes needs its timing_path')
        physical = f'{design}/' + hashlib.sha256(json.dumps(path_structure(timing), sort_keys=True).encode()).hexdigest()[:16] \
            if modes else None
        for mode, body in modes.items():
            networks = [dict(root=net['driver'], driver_r_ohm=net.get('driver_r_ohm', 0.0),
                             sinks=[load['terminal'] for load in net['loads']],
                             resistors=net['resistors'],
                             node_caps_ff=node_caps(net), wire_caps_ff=net['wire_caps'],
                             **({'coupling_ff': net['coupling_caps']} if 'coupling_caps' in net else {}))
                        for net in body.get('network_audit', [])]
            for phase, run in body['capture_phases'].items():
                if 'arrival_interval' in run:
                    interval = run['arrival_interval']
                    paths.append(dict(design=design, path_id=f'{label}/{mode}/{phase}', boundary=False,
                                      physical_id=physical,
                                      early_ps=interval['early_ps'], late_ps=interval['late_ps'],
                                      spice_ps=interval['spice_ps'], networks=networks))
        for item in data.get('macro_boundary_paths', []):
            spice = item.get('spice_ps')
            paths.append(dict(design=design, path_id=f'{label}/{item["path_id"]}', boundary=spice is None,
                              physical_id=f'{design}/boundary/{item["path_id"]}', spice_ps=spice, macro_boundary=True,
                              networks=[], early_ps=item['early_ps'], late_ps=item['late_ps'],
                              rows=item['rows']))
    return paths


def check_networks(name, networks):
    """Refuse a malformed or disconnected network, whichever paths the controls solve; a NaN would blind both."""
    for net in networks:
        if not isinstance(net, dict):
            raise ValueError(f'{name}: a network must be an object')
        caps = [net.get(key, {}) for key in ('node_caps_ff', 'coupling_ff', 'wire_caps_ff')]
        resistors, sinks, root, driver = (net.get(k, d) for k, d in (('resistors', []), ('sinks', []), ('root', None), ('driver_r_ohm', 0.0)))
        if not (all(isinstance(c, dict) for c in caps) and isinstance(resistors, list) and isinstance(sinks, list)):
            raise ValueError(f'{name}: network capacitances must be objects of node to fF, resistors and sinks lists')
        values = [driver, *(r[2] for r in resistors if len(r) == 3), *(v for c in caps for v in c.values())]
        if not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in values) or any(len(r) != 3 or r[2] == 0 for r in resistors):
            raise ValueError(f'{name}: network values must be finite numbers, not negative, wire resistances positive')
        reached = reachable_nodes(root, resistors)
        solved = bool(resistors) or driver > 0
        used = {*caps[1], *caps[2], *(caps[0] if solved else ()), *(node for a, b, _ in resistors for node in (a, b))}
        if used - reached or solved and set(sinks) - reached:
            raise ValueError(f'{name}: a capacitor, resistor or sink lies on a node that the driver does not reach')
        if solved and driver == 0 and set(sinks) == {root}:
            raise ValueError(f'{name}: an ideal-driver RC network needs a downstream sink')


def check_paths(paths, tier, *, comparison=False):
    """Refuse a record set that is malformed or does not hold the tier's paths of every design.

    A record may name its `physical_id`; records that share one observe the same path and count once.
    For comparison files, `comparison_paths` also identifies measured macro paths for coverage.
    """
    if tier not in TIERS:
        raise ValueError(f'path tier must be one of {TIERS}')
    if not isinstance(paths, list) or not all(isinstance(p, dict) for p in paths):
        raise ValueError('the path records must be a list of objects')
    seen = set()
    for path in paths:
        name = path.get('path_id')
        if path.get('design') not in DESIGNS or not isinstance(name, str) or not name or name in seen:
            raise ValueError(f'path {name!r}: needs a known design and a unique path_id')
        seen.add(name)
        if not isinstance(path.get('physical_id', name), str) or not path.get('physical_id', name):
            raise ValueError(f'{name}: physical_id must be a nonempty string')
        times = [path.get(key) for key in ('early_ps', 'late_ps')]
        if not all(type(t) in (int, float) and math.isfinite(t) for t in times) or times[0] > times[1]:
            raise ValueError(f'{name}: early_ps and late_ps must be finite with early <= late')
        check_networks(name, path.get('networks') or [])
        if not (isinstance(rows := path.get('rows', []), list) and all(isinstance(row, str) and row for row in rows)):
            raise ValueError(f'{name}: rows must be a list of row condition names')
        spice = path.get('spice_ps')
        if spice is None:
            if not path.get('boundary'):
                raise ValueError(f'{name}: a path without a SPICE arrival must be declared a macro boundary path')
        elif type(spice) not in (int, float) or not math.isfinite(spice):
            raise ValueError(f'{name}: spice_ps must be a finite number or null')
    for design in DESIGNS:
        mine = [p for p in paths if p['design'] == design]
        want, have = tier // 5 * SHARE[design], len({p.get('physical_id', p['path_id']) for p in mine})
        if want != have:
            raise ValueError(f'{design}: {have} distinct paths supplied, the tier {tier} needs {want}')
        boundary = len({p.get('physical_id', p['path_id']) for p in mine
                        if p.get('spice_ps') is None or (comparison and p.get('macro_boundary'))})
        if design == 'sram_ctrl' and boundary < max(1, want // SRAM_BOUNDARY_SHARE):
            raise ValueError(f'sram_ctrl: {boundary} macro boundary paths supplied, the designated share is '
                             f'{max(1, want // SRAM_BOUNDARY_SHARE)}')
    return paths


def judge(paths, widen=RELATIVE_TOLERANCE):
    """Raw and widened comparison of every path that has a measured SPICE arrival.

    A path is a boundary path only when it has no SPICE arrival: a declared boundary never
    hides a measured arrival.
    """
    rows = []
    for path in paths:
        measured = path['spice_ps'] is not None
        row = dict(path_id=path['path_id'], physical_id=path.get('physical_id', path['path_id']),
                   boundary=not measured, early_ps=path['early_ps'],
                   late_ps=path['late_ps'], spice_ps=path['spice_ps'])
        if measured:
            low, high = path['early_ps'] * (1 - widen), path['late_ps'] * (1 + widen)
            row.update(delta_raw_ps=path['spice_ps'] - path['late_ps'], t_min_wide_ps=low, t_max_wide_ps=high,
                       raw_false_optimism=path['spice_ps'] > path['late_ps'],
                       widened_false_optimism=path['spice_ps'] > high, widened_pessimism=path['spice_ps'] < low)
        rows.append(row)
    judged = [row for row in rows if not row['boundary']]
    # Coverage and violations are counted per physical path; each mode and capture phase of it is an observation.
    distinct = lambda selected: len({row['physical_id'] for row in selected})
    observed = lambda key: sum(row[key] for row in judged)
    physical = lambda key: distinct(row for row in judged if row[key])
    stats = dict(rows=rows, path_count=distinct(rows), judged_path_count=distinct(judged),
                 boundary_path_count=distinct(row for row in rows if row['boundary']),
                 observation_count=len(rows), judged_observation_count=len(judged),
                 raw_false_optimism_count=physical('raw_false_optimism'),
                 widened_false_optimism_count=physical('widened_false_optimism'),
                 widened_pessimism_count=physical('widened_pessimism'),
                 raw_false_optimism_observation_count=observed('raw_false_optimism'),
                 widened_false_optimism_observation_count=observed('widened_false_optimism'),
                 widened_pessimism_observation_count=observed('widened_pessimism'))
    stats['verdict'] = ('FAIL' if stats['widened_false_optimism_count'] or stats['widened_pessimism_count']
                        else 'INCONCLUSIVE' if stats['boundary_path_count'] else 'PASS')
    return stats


def shift_ps(path, name):
    """Delay change in ps that the control's defect causes in the extracted network of a path.

    None when the path carries no network (or, for `cc_zero`, no coupling data) to recompute it from.
    """
    networks = path.get('networks') or []
    if not networks or (name == 'cc_zero' and any('coupling_ff' not in net for net in networks)):
        return None
    if name == 'wire_r_1p3x':
        return sum(rc_delay(net, WIRE_R_SCALE) - rc_delay(net) for net in networks)
    return sum(rc_delay(net) - rc_delay(net, coupling=False) for net in networks)


def delayed_sinks(net):
    """Sinks below 50% just after the input step (capacitors at 0 V); a driver resistance leaves the root free to be one."""
    source = '\0source' if (driver := net.get('driver_r_ohm', 0.0)) > 0 else net['root']
    volts, links, order = {**{n: 0.0 for key in ('node_caps_ff', 'coupling_ff') for n, ff in net.get(key, {}).items() if ff > 0}, source: 1.0}, {}, []
    edges = [*net['resistors'], *([[source, net['root'], driver]] if driver > 0 else [])]
    for x, y, r in ((x, y, r) for a, b, r in edges if a != b for x, y in ((a, b), (b, a))):
        links.setdefault(x, {})[y] = links.get(x, {}).get(y, 0.0) + 1 / r
    for node in sorted(set(links) - set(volts), key=lambda node: (len(links[node]), node)):  # leaves first: little fill
        total = sum((near := links.pop(node)).values())  # elimination without any subtraction keeps the precision
        for x, g in near.items():
            del links[x][node]
            links[x].update({y: links[x].get(y, 0.0) + g * (h / total) for y, h in near.items() if y != x})
        order.append((node, near, total))
    for node, near, total in reversed(order):
        volts[node] = sum(g * volts[x] for x, g in near.items()) / total
    return [s for s in net['sinks'] if volts.get(s, 1.0) < .5 - 1e-9]  # 1e-9: rounding


def wire_rc_witness(path, name):
    """Whether the defect fails `judge` on the wire-only RC delay (no pin loads) at the `delayed_sinks`. None, no credit:
    no such delay, the defect does not raise (`wire_r_1p3x`) or lower it, or `cc_zero` changes it by 10% or less."""
    nets = [{**net, 'node_caps_ff': net.get('wire_caps_ff', net['node_caps_ff'])} for net in path['networks']]
    wires = [{**net, 'sinks': sinks} for net in nets if (sinks := delayed_sinks(net))]
    moved = [net for net in wires if name == 'cc_zero' or any(ff and node != net['root']  # all capacitance at the root:
             for key in ('node_caps_ff', 'coupling_ff') for node, ff in net.get(key, {}).items())]  # wire R moves only the solver floor
    base, shift = sum(rc_delay(net) for net in wires), shift_ps({'networks': moved}, name) if moved else 0.0
    if not (0 < base < math.inf and (RELATIVE_TOLERANCE * base if name == 'cc_zero' else 0.0) < shift < math.inf):
        return None
    low, high = (base, base + shift) if name == 'wire_r_1p3x' else (max(base - shift, 0.0), base)
    return judge([{**path, 'early_ps': low, 'late_ps': low, 'spice_ps': high}])['verdict'] == 'FAIL'


def control_observed(paths, name, *, comparison=False):
    """Verdict word of the checker on a path that carries the control's defect, or UNSUPPORTED.

    FAIL only when a measured path that passes on its own, with a `wire_rc_witness` that is not None, is moved over the
    same interval by the defect, full-path or wire-only. A macro comparison arrival without a network is judged
    for timing alone. With no measurement eligible for the control, the verdict is UNSUPPORTED.
    """
    witness, measured = False, False
    for path in paths:
        if path['spice_ps'] is None or (comparison and path.get('macro_boundary') and not path.get('networks')):
            continue
        measured = True
        shift = shift_ps(path, name)
        if shift is None:
            return 'UNSUPPORTED'
        if name == 'wire_r_1p3x':
            moved = {**path, 'spice_ps': path['spice_ps'] + shift}
        else:
            moved = {**path, 'early_ps': path['early_ps'] - shift, 'late_ps': path['late_ps'] - shift}
        witness = witness or ((wire := wire_rc_witness(path, name)) is not None and judge([path])['verdict'] != 'FAIL'
                              and (judge([moved])['verdict'] == 'FAIL' or wire))  # None: no credit in either delay
    return 'FAIL' if witness else 'PASS' if measured else 'UNSUPPORTED'


def candidates_of(paths):
    """Row conditions that the constraints leave open on the boundary paths, from the records."""
    rows = sorted({row for p in paths if p['spice_ps'] is None for row in p.get('rows', ())})
    if len(rows) < 2:
        raise ValueError('boundary paths must name at least two macro row conditions left open')
    return [f'Macro read arc when {row}: ' + ROWS.get(row, 'the macro answers for that row condition') for row in rows], rows


def receipt(design, paths, tier, mode, waveform):
    stats = judge(paths)
    controls = [dict(control_id=name, expected='FAIL',
                     observed=(observed := control_observed(paths, name, comparison=mode == 'measured-comparison')),
                     passed=observed == 'FAIL') for name in CONTROLS]
    unsupported = [c['control_id'] for c in controls if c['observed'] == 'UNSUPPORTED']
    blind = [c['control_id'] for c in controls if not c['passed'] and c['observed'] != 'UNSUPPORTED']
    deltas = [row['delta_raw_ps'] for row in stats['rows'] if not row['boundary']]
    margins = [row['t_max_wide_ps'] - row['spice_ps'] for row in stats['rows'] if not row['boundary']]
    verdict, levers, candidates, probe = stats['verdict'], [], [], None
    if verdict == 'FAIL' or blind:
        verdict = 'FAIL'
        levers = ['Re-extract the failing nets (wire resistance and coupling) and rerun; the 10% interval is not widened.']
    elif unsupported:
        verdict = 'UNSUPPORTED'
        levers = [f'Supply measured SPICE arrivals and the extracted RC network of the paths, with their coupling '
                  f'capacitance, so that the control {unsupported[0]} can run.']
    elif verdict == 'INCONCLUSIVE':
        candidates, rows = candidates_of(paths)
        levers = ['Constrain the address so that one macro row condition reaches the endpoint.',
                  'Lengthen the clock period by the closing delta of the slower row arc.']
        probe = dict(probe_id='macro-boundary-row-transient', discriminates=rows,
                     measurement='Transient of the macro output pin after the clock edge for a read of the '
                                 'first and of the last row with the routed bit-line RC, against both Liberty arcs.')
    metrics = dict(path_tier=tier, path_count=stats['path_count'], judged_path_count=stats['judged_path_count'],
                   boundary_path_count=stats['boundary_path_count'], widen_fraction=RELATIVE_TOLERANCE,
                   raw_false_optimism_count=stats['raw_false_optimism_count'],
                   widened_false_optimism_count=stats['widened_false_optimism_count'],
                   widened_pessimism_count=stats['widened_pessimism_count'],
                   observation_count=stats['observation_count'], judged_observation_count=stats['judged_observation_count'],
                   raw_false_optimism_observation_count=stats['raw_false_optimism_observation_count'],
                   widened_false_optimism_observation_count=stats['widened_false_optimism_observation_count'],
                   widened_pessimism_observation_count=stats['widened_pessimism_observation_count'],
                   waveform_bytes_purged=waveform[0], waveform_bytes_retained=waveform[1])
    if deltas:
        metrics.update(delta_raw_ps=dict(lower=min(deltas), upper=max(deltas)), min_optimism_margin_ps=min(margins))
    summary = (f'{design} ({mode}): {stats["judged_path_count"]} of {stats["path_count"]} distinct physical paths compared '
               f'({stats["judged_observation_count"]} of {stats["observation_count"]} observations); '
               f'{stats["widened_false_optimism_count"]} paths with false optimism outside the widened interval '
               f'({stats["raw_false_optimism_count"]} outside the raw interval).')
    return validate_receipt(dict(
        schema_version=1, case_id=f'sta_card_{design}_tier{tier}', domain='digital', verdict=verdict,
        summary=summary, metrics=metrics, limit_ids=SRAM_LIMITS if design == 'sram_ctrl' else LIMITS,
        levers=levers, indistinguishable_candidates=candidates, next_best_probe=probe, consumer_gate=GATE,
        negative_controls=controls, paths=stats['rows'], evidence_mode=mode))


def sta_card(tier=DEFAULT_TIER, paths=None, run_dirs=(), mode=None, waveform=None):
    """Return one validated receipt per design; `paths` default to the synthetic fixture.

    Every waveform below `run_dirs` is deleted before the mode or the records are examined, so a refusal leaves none;
    a caller that purged them already passes the `waveform` (purged, retained) it got from `purge_all`.
    """
    waveform = purge_all(run_dirs) if waveform is None else waveform  # first: a refusal below leaves none
    mode = mode or ('synthetic-fixture' if paths is None else 'supplied-paths')
    if mode not in MODES or (paths is None) != (mode == 'synthetic-fixture'):
        raise ValueError('the evidence mode does not match the path source')
    if waveform[1]:
        raise ValueError(f'{waveform[1]} bytes of waveforms retained')
    paths = fixture_paths(tier) if paths is None else check_paths(paths, tier, comparison=mode == 'measured-comparison')
    receipts = {design: receipt(design, [p for p in paths if p['design'] == design], tier, mode, waveform)
                for design in DESIGNS}
    verdicts = {r['verdict'] for r in receipts.values()}
    overall = next((v for v in ('FAIL', 'UNSUPPORTED', 'INCONCLUSIVE') if v in verdicts), 'PASS')
    return dict(tier=tier, verdict=overall, evidence_mode=mode, receipts=receipts)


DESIGNATED = ('--run-dir', '--comparison-dir')


def build_parser():
    parser = argparse.ArgumentParser(prog='checks.digital.sta_card', description=__doc__.split('\n\n')[0], allow_abbrev=False)
    parser.add_argument('--path-tier', default=str(DEFAULT_TIER), help=f'one of {TIERS}')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--run-dir', type=Path, action='append', default=[],
                        help='an extra directory whose .raw waveforms are deleted (repeatable)')
    parser.add_argument('--paths', type=Path, help='JSON list of measured path records')
    parser.add_argument('--comparison-dir', type=Path,
                        help='directory with one subdirectory of comparison.json files per design')
    return parser


def designated_dirs(argv):
    """Directories that the arguments designate, read without the argument parser.

    The parser may refuse any argument (a malformed value, conflicting options, an unknown option) and exit
    before the program runs: the directories are therefore taken from the raw words, so that they are cleaned first.
    """
    found, words, parser = [], list(argv), build_parser()
    for index, word in enumerate(words):
        name, equals, value = word.partition('=')
        if name in DESIGNATED and equals:
            found.append(value)
        # the parser's own rule for a value: not an option, so `-1`, `-` and a word with a space are values
        elif word in DESIGNATED and index + 1 < len(words) and parser._parse_optional(words[index + 1]) is None:
            found.append(words[index + 1])
    return [Path(item) for item in found if item]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    # First of all, before an argument is parsed or checked, so that no refusal of the input leaves a waveform.
    try:
        waveform = purge_all(designated_dirs(argv)) if not {'-h', '--help'} & set(argv) else (0, 0)
    except PURGE_ERRORS as error:
        print(f'STA card refused: {error!r}', file=sys.stderr)
        return 2
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        if stop.code not in (0, None):  # a refusal (a help request alone is side-effect free) cleans the designated directories
            try:
                purge_all(designated_dirs(argv))
            except PURGE_ERRORS as error:
                print(f'STA card refused: {error!r}', file=sys.stderr)
        raise
    try:
        paths, run_dirs, mode = None, list(args.run_dir), None
        if args.comparison_dir:
            run_dirs.append(args.comparison_dir)
        late = purge_all(run_dirs)  # any directory that the raw words did not show (none, normally)
        waveform = (waveform[0] + late[0], waveform[1] + late[1])
        if args.paths and args.comparison_dir:
            raise ValueError('--paths and --comparison-dir are alternatives')
        try:
            tier = int(args.path_tier)
        except ValueError:
            raise ValueError(f'path tier {args.path_tier!r} is not an integer; one of {TIERS}') from None
        if tier not in TIERS:
            raise ValueError(f'path tier must be one of {TIERS}')
        if args.paths:
            paths, mode = read_json(args.paths), 'supplied-paths'
        elif args.comparison_dir:
            paths = [p for design in DESIGNS for p in comparison_paths(args.comparison_dir, design)]
            mode = 'measured-comparison'
        card = sta_card(tier, paths, run_dirs, mode, waveform)
        text = json.dumps(card, indent=1, sort_keys=True) + '\n'
        if not args.out:
            print(text, end='')
        elif args.out != Path(os.devnull):  # nothing to write to the null device, which is no regular file
            atomic_write_file(args.out, text.encode('utf-8'))
    # IndexError: a network without a free node; ArithmeticError: out of float range; RecursionError: too deep a tree.
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError, RecursionError) as error:
        print(f'STA card refused: {error!r}', file=sys.stderr)
        return 2
    print(f'STA card {card["verdict"]} ({card["evidence_mode"]}): '
          + ', '.join(f'{d} {r["verdict"]}' for d, r in card['receipts'].items()), file=sys.stderr)
    return {'FAIL': 1, 'UNSUPPORTED': 2}.get(card['verdict'], 0)
