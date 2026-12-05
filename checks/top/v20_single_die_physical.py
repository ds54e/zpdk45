# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the single-die mask, both schematics and deliberate physical faults."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python

if __name__ == '__main__':
    require_python()

from collections import Counter, defaultdict
from functools import cache
from importlib.metadata import version
import re
from tempfile import mkdtemp

from checks.common import CheckFailure, ROOT, main, write_json
from examples.mixed.single_die.assemble import (
    PDK, PLAN, RAILS, RAIL_NETS, SUPPLIES, TOP, assemble, cdl, master_device_inventories, measured,
    read_definitions, read_plan, sha, stage_views, validate_plan,
)
from generators.klayout import generate, lvs
from generators.klayout.manifest import executable, validate_manifest
from generators.klayout.netlist_ref import flatten, subcircuits
from tools.zpdk45_drc import report_complete, report_counts
from tools.zpdk45_lvs import read_netgen_report


REFERENCE = PLAN.with_name('reference.cdl')


def write_reference(path, sources):
    """Resolve the independent top's masters using only the original leaf CDLs."""
    top = REFERENCE.read_text()
    definitions, _ = subcircuits(top)
    masters = {row[-1] for row in definitions[TOP.lower()][2]}
    leaves = {}
    for master in sorted(masters):
        _, source = sources[master]
        cells, _ = read_definitions(source, master)
        for key, cell in cells.items():
            if leaves.setdefault(key, cell) != cell:
                raise ValueError(f'Conflicting reference leaf definition {key}')
    resolved = cdl(leaves.values()) + top
    master_device_inventories(resolved, masters)
    path.write_text(resolved)


def check_positional_wrapper(generated, reference):
    """Connect the same board nets to both decks through one positional call."""
    _, ports, _ = subcircuits(reference)[0][TOP.lower()]
    rails = (*RAIL_NETS, 'VDD_ANALOG', 'AUX')
    if missing := set(rails) - set(ports):
        raise ValueError(f'Reference is missing positional terminals {", ".join(sorted(missing))}')
    board = 'SINGLE_DIE_BOARD'
    board_nets = [f'board_{port}' for port in ports]
    wrapper = cdl([(board, board_nets, [('Xdie', *board_nets, TOP)])])
    rail_labels = {f'board_{rail}': rail for rail in rails}

    def rail_connections(source):
        flat, _ = flatten(source+'\n'+wrapper, board)
        connections = {rail: Counter() for rail in rails}
        for row in subcircuits(flat)[0][board.lower()][2]:
            end = next((i for i, word in enumerate(row) if '=' in word), len(row))
            for position, net in enumerate(row[1:end-1]):
                if net in rail_labels:
                    connections[rail_labels[net]][(row[end-1].lower(), position)] += 1
        return connections

    expected, actual = rail_connections(reference), rail_connections(generated)
    if mismatched := [rail for rail in rails if expected[rail] != actual[rail]]:
        raise ValueError(f'Positional wrapper rail connections differ for {", ".join(mismatched)}')
    if subcircuits(generated)[0][TOP.lower()][1] != ports:
        raise ValueError('Generated and reference CDL terminal orders differ')
    return dict(terminals=ports, rail_device_terminals={rail: counts.total() for rail, counts in actual.items()})


def reference_pad_counts(text):
    definitions, _ = subcircuits(text)
    by_name = {master.lower(): master for master in SUPPLIES}
    counts = Counter()
    for row in definitions[TOP.lower()][2]:
        master = by_name.get(row[-1].lower()) if row[0][0].lower() == 'x' else None
        if master is None:
            continue
        bank, _ = SUPPLIES[master]
        if tuple(pin.upper() for pin in row[1:-1]) != RAILS[bank]:
            raise ValueError(f'{row[0]}: {master} must feed only its bank rails')
        counts[master] += 1
    return counts


def pad_counts(layout, plan, reference=REFERENCE):
    """Count physical master instances and independently listed schematic calls."""
    import klayout.db as db

    db_layout = db.Layout()
    db_layout.read(str(layout))
    top = db_layout.top_cell()
    if top is None or top.name != TOP:
        raise ValueError(f'Expected exactly one GDS top named {TOP}')
    physical = Counter()
    for instance in top.each_inst():
        if instance.cell.name in SUPPLIES:
            physical[instance.cell.name] += instance.size()
    schematic = reference_pad_counts(Path(reference).read_text())
    expected = Counter(plan['supply_pad_counts'])
    counts = {master: dict(plan=expected[master], reference=schematic[master], layout=physical[master])
              for master in SUPPLIES}
    differences = {master: row for master, row in counts.items() if len(set(row.values())) != 1}
    if differences:
        raise ValueError(f'Banked supply pad count mismatch {differences}')
    return counts


def drc(layout, work, label, *, mismatch=False):
    report = work/(label+'.lyrdb')
    metrics = measured([sys.executable, ROOT/'tools/zpdk45_drc.py', '--layout', layout,
                        '--report', report], work/(label+'.log'))
    if metrics['exit'] not in (0, 1) or not report.is_file():
        raise ValueError(f'DRC did not produce a native report. See {label}.log')
    tech = generate.load_tech()
    report_complete(report, PDK/'libs.tech/klayout/drc/zpdk45.drc', tech)
    counts, warnings = report_counts(report, tech)
    density = {rule: n for rule, n in counts.items() if rule in warnings and 'DENSITY' in rule}
    violations = {rule: n for rule, n in counts.items() if rule not in density and n}
    metrics.update(non_density=sum(violations.values()), violations=violations,
                   density=sum(density.values()), density_by_rule=density)
    if metrics['exit'] != int(mismatch) or bool(violations) != mismatch:
        raise ValueError(f'{label}: DRC exit {metrics["exit"]}, non-density markers {violations}')
    return metrics


@cache
def device_interfaces():
    return lvs.device_specification(lvs.load_tech(ROOT/'tech'))['devices']


def net_key(net):
    """Retain separate physical clusters even when labels on an opened net repeat."""
    return net.name, net.cluster_id


def circuit_data(circuit, public):
    labels = defaultdict(list)
    names = {}
    for index, net in enumerate(circuit.each_net()):
        key = net_key(net)
        if key in names:
            raise ValueError('Native LVS database has an ambiguous net identity')
        names[key] = f'_node{index}'
    for pin in circuit.each_pin():
        label = pin.name()
        if label in public:
            labels[label].append(net_key(circuit.net_for_pin(pin.id())))
    devices = []
    interfaces = device_interfaces()
    for device in circuit.each_device():
        kind = device.device_class()
        interface = interfaces[kind.name]
        pins = tuple(t.name for t in kind.terminal_definitions())
        params = {p.name: device.parameter(p.id()) for p in kind.parameter_definitions()}
        if list(pins) != interface['terminals'] or set(params) != set(interface['class_parameters']):
            raise ValueError(f'{kind.name}: native LVS device interface differs from the kit')
        cls = (kind.name, tuple(sorted(params.items())), pins)
        nodes = [net_key(device.net_for_terminal(t.id())) for t in kind.terminal_definitions()]
        devices.append((cls, nodes))
    if not devices:
        raise ValueError('Native LVS database has no devices')
    return names, labels, devices


def write_netgen_decks(work, result):
    """Transport native mixed extraction and the parsed schematic to Netgen.

    Model each distinct drawn parameter tuple as a separate primitive class.
    Preserve the contract's terminal permutations and anchor each named top
    wire with a uniquely typed one-pin instance on both sides.
    """
    layout, reference = result.netlist().top_circuit(), result.reference.top_circuit()
    public = tuple(pin.name() for pin in reference.each_pin())
    if len(public) != len(set(public)):
        raise ValueError('Duplicate schematic public net')
    data = [circuit_data(circuit, public) for circuit in (layout, reference)]
    classes = sorted({cls for _, _, devices in data for cls, _ in devices})
    models = {cls: f'd_{cls[0]}_{index}' for index, cls in enumerate(classes)}
    anchors = {name: f'wire_{index}' for index, name in enumerate(public)}
    definitions = []
    equivalents = []
    for cls, model in models.items():
        kind, _, pins = cls
        definitions.extend([' '.join(('.subckt', model, *pins)), '.ends '+model])
        for left, right in device_interfaces()[kind]['terminal_equivalence']:
            equivalents.append(f'    permute "$side {model}" {left} {right}')
    for model in anchors.values():
        definitions.extend([f'.subckt {model} N', f'.ends {model}'])
    setup = ['foreach side {-circuit1 -circuit2} {', *equivalents, '}', '']
    (work/'setup.tcl').write_text('\n'.join(setup))
    counts = []
    for deck, (names, labels, devices) in zip(('mask.spice', 'schematic.spice'), data, strict=True):
        # Keep port names visible in the native report. Any extra cluster
        # for that label gets its own node and another anchor of the same class.
        named = {}
        for label in public:
            if labels[label]:
                named.setdefault(labels[label][0], label)
        names.update(named)
        ports = tuple(dict.fromkeys(names[labels[label][0]] if labels[label] else label
                                   for label in public))
        body = [' '.join((f'Xdev{index}', *(names[node] for node in nodes), models[cls]))
                for index, (cls, nodes) in enumerate(devices)]
        for index, label in enumerate(public):
            for number, key in enumerate(labels[label]):
                body.append(f'Xwire{index}_{number} {names[key]} {anchors[label]}')
        lines = [*definitions, ' '.join(('.subckt', TOP, *ports)), *body, '.ends '+TOP, '']
        (work/deck).write_text('\n'.join(lines))
        counts.append(len(devices))
    return counts


@cache
def netgen_version():
    import subprocess

    pin = validate_manifest()['tools']['netgen']
    probe = subprocess.run([executable('netgen'), '-batch'], input='', text=True, capture_output=True,
                           timeout=30, check=True)
    match = re.search(r'^Netgen (\d+\.\d+\.\d+) compiled\b', probe.stdout+probe.stderr, re.M)
    if not match or match[1] != pin['version']:
        raise ValueError('Native Netgen version differs from the pinned tool')
    return match[1]


def netgen(work, result, mismatch):
    work.mkdir()
    version = netgen_version()
    counts = write_netgen_decks(work, result)
    metrics = measured([executable('netgen'), '-batch', 'lvs', f'mask.spice {TOP}',
                        f'schematic.spice {TOP}', 'setup.tcl', 'native.rpt'], work/'native.log', cwd=work)
    report = work/'native.rpt'
    if metrics['exit'] or not report.is_file() or 'LVS Done.' not in (work/'native.log').read_text().splitlines():
        raise ValueError(f'{work.name}: Netgen did not finish its native comparison')
    # Earlier report sections describe the parameter-class primitives. Reuse
    # the kit parser for the single top comparison that follows their sections.
    raw = report.read_bytes()
    summary = b'Subcircuit summary:\n'
    if raw.count(summary) != 1:
        raise ValueError(f'{work.name}: ambiguous Netgen top summary')
    parsed = read_netgen_report(summary+raw.split(summary, 1)[1], TOP, native=True, expect_ordered=True)
    if parsed['matches'] == mismatch:
        raise ValueError(f'{work.name}: unexpected Netgen verdict')
    metrics.update(verdict='mismatch' if mismatch else 'match', version=version,
                   mask_devices=counts[0], schematic_devices=counts[1])
    return metrics


def mixed_lvs(layout, source, work, label, *, mismatch=False):
    import klayout.db as db

    report = work/(label+'.lvsdb')
    log = work/(label+'.log')
    metrics = measured([sys.executable, ROOT/'tools/zpdk45_lvs.py', '--layout', layout,
                        '--mixed-netlist', source, '--cell', TOP, '--report', report], log)
    verdict = 'mismatch' if mismatch else 'match'
    token = f'LVS: {verdict} (connectivity and drawn device parameters)'
    if metrics['exit'] != int(mismatch) or token not in log.read_text().splitlines() or not report.is_file():
        raise ValueError(f'{label}: expected native mixed LVS {verdict}, exit {metrics["exit"]}. See {log.name}')
    result = db.LayoutVsSchematic()
    result.read(str(report))
    layout_top, reference_top = result.netlist().top_circuit(), result.reference.top_circuit()
    if layout_top.name != TOP or reference_top.name != TOP:
        raise ValueError(f'{label}: native mixed LVS report has the wrong circuit')
    physical, schematic = (Counter(d.device_class().name for d in top.each_device())
                           for top in (layout_top, reference_top))
    required = {'nfet_core', 'pfet_core', 'nfet_thkox', 'pfet_thkox', 'res_poly',
                'cap_mom', 'dio_np', 'dio_pn'}
    if not mismatch and (not required <= physical.keys() or physical != schematic):
        raise ValueError(f'{label}: native matched device counts disagree or omit a required class')
    metrics.update(verdict=verdict, mask_devices=dict(physical), schematic_devices=dict(schematic))
    return result, metrics


def compare(layout, source, work, label, *, mismatch=False):
    result, metrics = mixed_lvs(layout, source, work, label, mismatch=mismatch)
    return result, {'klayout': metrics, 'netgen': netgen(work/(label+'-netgen'), result, mismatch)}


def run(work):
    # The explicit unittest and this native entry point exercise the same faults.
    from tests.test_v20_single_die_physical import run_controls

    work = Path(mkdtemp(dir=work, prefix='run-'))
    plan = read_plan()
    validate_plan(plan)
    evidence = dict(work=work.relative_to(ROOT).as_posix())
    try:
        sources, timing = stage_views(work, PDK)
        nominal = work/'die'
        record = assemble(plan, sources, nominal)
        record['controller_wait4'] = timing
        write_json(nominal/'placement.json', record)
        reference = nominal/'reference.cdl'
        write_reference(reference, sources)
        repeated = work/'repeat'
        repeat = assemble(plan, sources, repeated)
        repeated_gds, repeated_cdl = (sha(repeated/name) for name in ('top.gds', 'top.cdl'))
        if (repeated_gds, repeated_cdl) != (record['sha256']['top.gds'], record['sha256']['top.cdl']):
            raise ValueError('A second assembly from the same inputs wrote different GDS or CDL bytes')
        for key in (record.keys() & repeat.keys()) - {'assembly_wall_seconds', 'assembly_peak_rss_kib'}:
            if record[key] != repeat[key]:
                raise ValueError(f'A second assembly changed placement field {key}')
        evidence.update(die_um=record['die_um'], sha256=record['sha256'], subsystems=record['subsystems'],
                        master_devices=record['master_devices'],
                        slots_by_side=record['slots_by_side'], assembly_wall_seconds=record['assembly_wall_seconds'],
                        assembly_peak_rss_kib=record['assembly_peak_rss_kib'], controller_wait4=timing)
        gds = nominal/'top.gds'
        evidence['positional_wrapper'] = check_positional_wrapper((nominal/'top.cdl').read_text(), reference.read_text())
        evidence['pad_counts'] = pad_counts(gds, plan)
        evidence['drc'] = drc(gds, work, 'nominal-drc')
        _, evidence['self_lvs'] = compare(gds, nominal/'top.cdl', work, 'self')
        _, evidence['reference_lvs'] = compare(gds, reference, work, 'reference')
        evidence['controls'] = run_controls(work, nominal, plan, sources, record)
    except (OSError, ValueError, AssertionError) as error:
        raise CheckFailure([str(error)], {}, {}, measurements=evidence) from error
    evidence['counts'] = dict(non_density_drc=evidence['drc']['non_density'],
                              controls=len(evidence['controls']),
                              extracted_devices=sum(evidence['self_lvs']['klayout']['mask_devices'].values()))
    evidence['tool_versions'] = dict(klayout=version('klayout'), netgen=netgen_version())
    return evidence


if __name__ == '__main__':
    raise SystemExit(main('top/v20-single-die-physical', run))
