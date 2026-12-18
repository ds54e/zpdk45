# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify saved-layout wire extraction against separate electrical measurements."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import command, main, write_json
from checks.guide.pages import NUMBER, SHELL
from checks.pex import netlist_oracle
from generators.klayout.manifest import executable
from generators.klayout.netlist_ref import IDENT
from generators.pcells.tapvia import Inputs
from generators.pex import corners, layout_ports

ROOT = Path(__file__).resolve().parents[3]
KIT = ROOT/'build/pdk'
USAGE = 'generators/pex/layout_rc_USAGE.md'
CLI = ROOT/'tools/zpdk45_pex.py'
CORNERS = ('typ', 'low', 'high')
RELATIVE = 1e-9
LEAD_LENGTH_UM = 100
LEAD_CAPACITANCE_F_PER_UM = 0.05189456e-15


@dataclass(frozen=True)
class Deck:
    text: str
    terminals: dict
    capacitors: dict


def expected_header(selector):
    return f'* ZPDK45 predictive wire RC corner={selector} temperature=27C R=ohm C=F'


def read_deck(text, schematic, selector, kit=KIT):
    """Read only the guarded calls and positive two-terminal elements of one deck."""
    cell = schematic.reference['circuit']
    lines = text.splitlines()
    if (len(lines) < 4 or lines[0] != expected_header(selector)
            or lines[1].split() != ['.subckt', cell, *schematic.pins]
            or lines[-1].split() != ['.ends', cell]):
        raise ValueError('extracted header, circuit or ordered pins differ')
    devices, caps, spellings = {}, {}, {}
    seen = set()
    counts = dict(R=0, C=0)
    net_case = {net.lower(): net for net, in schematic.reference['expected_nets']}
    for index in range(2, len(lines) - 1):
        fields = lines[index].split()
        if not fields:
            raise ValueError('empty record inside the extracted subcircuit')
        name, *body = fields
        kind = name[0].upper()
        if not IDENT.fullmatch(name) or name.lower() in seen:
            raise ValueError(f'invalid or duplicate element {name}')
        seen.add(name.lower())
        if kind == 'X':
            if len(body) != 9 or sorted(word.partition('=')[0].lower() for word in body[5:]) != [
                    'l', 'm', 'nf', 'w']:
                raise ValueError(f'invalid guarded call {name}')
            devices[name] = tuple(body[:4])
            nodes = body[:4]
            canonical = 'X' + name[1:]
            spellings[canonical] = name
            lines[index] = ' '.join((canonical, *body))
        elif kind in counts:
            if (len(body) != 3 or name != f'{kind}{counts[kind]}'
                    or not re.fullmatch(NUMBER, body[2], re.ASCII)):
                raise ValueError(f'malformed two-terminal element {name}')
            nodes = body[:2]
            value = float(body[2])
            if not math.isfinite(value) or value <= 0 or nodes[0] == nodes[1]:
                raise ValueError(f'{name} requires distinct terminals and a finite positive value')
            counts[kind] += 1
            if kind == 'C':
                pair = tuple(sorted(nodes))
                if pair in caps:
                    raise ValueError(f'duplicate capacitor pair {pair}')
                caps[pair] = value
        else:
            raise ValueError(f'foreign record {name}')
        for node in nodes:
            if not IDENT.fullmatch(node) or net_case.setdefault(node.lower(), node) != node:
                raise ValueError(f'invalid or case-colliding node {node}')

    nets = {net for net, in schematic.reference['expected_nets']}
    if not caps or not all(set(pair) <= nets for pair in caps):
        raise ValueError('missing capacitors or foreign capacitor nodes')
    shorted = layout_ports.parse_schematic(netlist_oracle.shorted('\n'.join(lines), nets), kit)
    for device in shorted.reference['devices']:
        device['name'] = spellings[device['name']]
    if (shorted.reference != schematic.reference or shorted.pins != schematic.pins
            or shorted.substrate != schematic.substrate):
        raise ValueError('shorted deck differs from the saved schematic')
    return Deck(text, devices, caps)


def compare_ratio(measured, expected, relative=RELATIVE):
    # An expected zero is an exact equality, including for contracted aliases.
    if (not math.isfinite(measured) or not math.isfinite(expected)
            or abs(measured - expected) > relative * abs(expected)):
        raise ValueError(f'{measured:.17g} differs from {expected:.17g} at {relative:g} relative')


@contextmanager
def check_step(name):
    try:
        yield
    except ValueError as exc:
        raise AssertionError(f'{name}: {exc}') from exc


def compare_capacitances(deck, typical, multiplier):
    if deck.capacitors.keys() != typical.capacitors.keys():
        raise ValueError('capacitor endpoint pairs differ from typ')
    for pair, value in deck.capacitors.items():
        try:
            compare_ratio(value / typical.capacitors[pair], multiplier)
        except ValueError as exc:
            raise ValueError(f'capacitor {pair}: {exc}') from exc


def terminal_pairs(landings):
    """List unordered terminal pairs on each named net."""
    by_net = {}
    for name, ports in sorted(landings.items()):
        for terminal, (net, _) in sorted(ports.items()):
            by_net.setdefault(net, []).append((name, terminal))
    for net, terminals in by_net.items():
        for a, b in combinations(terminals, 2):
            yield net, a, b


def pair_name(a, b):
    return f'{a[0]}.{a[1]} to {b[0]}.{b[1]}'


def compare_resistances(deck, case, expected, *, pairs=None):
    if set(expected) != set(case.devices):
        raise ValueError('native resistance measurement inventory differs')
    for name, (_, _, _, ports) in case.devices.items():
        nodes = dict(zip(('D', 'G', 'S', 'B'), deck.terminals[name], strict=True))
        if expected[name].keys() != ports.keys():
            raise ValueError(f'native terminal resistance measurement inventory differs for {name}')
        for terminal, (net, _) in ports.items():
            try:
                actual = netlist_oracle.resistance(deck.text, net, nodes[terminal])
                compare_ratio(actual, expected[name][terminal])
            except ValueError as exc:
                raise ValueError(f'{case.cell} {name}.{terminal} on {net}: {exc}') from exc
    if pairs is None:
        return
    required = list(terminal_pairs({name: row[3] for name, row in case.devices.items()}))
    if pairs.keys() != {pair_name(a, b) for _, a, b in required}:
        raise ValueError('native terminal-pair resistance measurement inventory differs')
    for net, a, b in required:
        pair = pair_name(a, b)
        first, second = (deck.terminals[name]['DGSB'.index(term)] for name, term in (a, b))
        try:
            compare_ratio(netlist_oracle.resistance(deck.text, first, second), pairs[pair])
        except ValueError as exc:
            raise ValueError(f'{case.cell} {pair} on {net}: {exc}') from exc


def oracle_request(case, inputs):
    grid = int(inputs.grid)
    return dict(gds=str(case.gds), cell=case.cell,
                labels={n: [layer, [x, y, x + grid, y + grid]]
                        for n, (layer, x, y) in case.labels.items()},
                landings={name: {term: [net, rect] for term, (net, rect) in ports.items()}
                          for name, (_, _, _, ports) in case.devices.items()})


def native_port_measurement(geometry, ports, tech):
    """Solve pairs on one native network with all its physical contacts present."""
    import pya
    from generators.pex import extract

    polygons, keys = {}, {}
    for port in ports:
        layer = tech['layers'][port.layer]['id']
        on_layer = polygons.setdefault(layer, [])
        keys[port.key] = (layer, len(on_layer))
        on_layer.append(pya.Polygon(pya.Box(*port.rect)))
    masks = {tech['layers'][layer]['id']: region for layer, region in geometry.items()}
    network = pya.RNetExtractor(tech['dbu_nm'] / 1000).extract(
        extract.native_technology(tech), masks, {}, polygons)
    node_ids = {(node.layer(), node.port_index()): node.object_id() for node in network.each_node()
                if node.type() == pya.RNode.PolygonPort}
    if not set(keys.values()) <= node_ids.keys():
        raise extract.OpenCircuit('native network omitted a port')

    def measure(first, second):
        return extract._network_resistance(network, (node_ids[keys[first]], node_ids[keys[second]]))

    return measure


def measure_native(job):
    """Measure two-port R in the application from saved shapes and the policy."""
    import pya
    from generators.pex import extract, layout_rc

    extract.application_version(pya.Application.instance().version())
    kit = Path(job['kit'])
    table = json.loads((kit/'libs.tech/pex/rules.json').read_text())
    stack = json.loads((kit/'tech/stack.json').read_text())
    extract.check_consistency(table, stack)
    nominal = extract.technology(table)
    selected = ('metal1', 'metal2', 'metal3', 'via1', 'via2')
    native = pya.Layout()
    native.read(job['gds'])
    top, = native.top_cells()
    assert top.name == job['cell'] and native.dbu * 1000 == nominal['dbu_nm']
    geo = {}
    for layer in selected:
        index = native.find_layer(*nominal['layers'][layer]['gds'])
        if index is not None:
            geo[layer] = pya.Region([shape.box for shape in top.shapes(index).each()]).merged()
    landings = job['landings']
    anchors = {net: dict(net=net, layer=layer,
                         rect=layout_ports._label_rect(pya, geo[layer], rect[0], rect[1], rect[2] - rect[0]))
               for net, (layer, rect) in job['labels'].items()}
    instances = {name: dict(terminals={term: dict(net=net, layer='metal1', rect=rect)
                                       for term, (net, rect) in ports.items()})
                 for name, ports in landings.items()}
    ports_by_net = layout_rc.wire_ports(dict(nets=anchors, instances=instances))
    regions = layout_rc.named_regions(geo, anchors, nominal)

    results = {}
    for selector in CORNERS:
        corner = corners.load_corner(selector, kit_root=kit)
        # Derive per-area via resistivity independently from the installed per-cut table.
        resistances = {}
        for row in table['rows']:
            layer = row['layer']
            if layer in selected:
                if 'sheet_res_ohm_sq' in row:
                    value = row['sheet_res_ohm_sq']['value'] * float(corner.metal_sheet_r_multiplier)
                else:
                    cut_area_um2 = (row['via_size_nm']['value'] / 1000)**2
                    value = row['res_per_cut_ohm']['value'] * float(corner.via_r_per_cut_multiplier) * cut_area_um2
                resistances[layer] = {**nominal['layers'][layer], 'resistance': value}
        tech = {**nominal, 'layers': resistances}
        measure = {net: native_port_measurement(regions[net], ports, tech)
                   for net, ports in ports_by_net.items()}
        expected = {name: {term: measure[net](f'pin.{net}', f'{name}.{term}')
                           for term, (net, _) in ports.items()}
                    for name, ports in landings.items()}
        pairs = {pair_name(a, b): measure[net]('.'.join(a), '.'.join(b))
                 for net, a, b in terminal_pairs(landings)}
        results[selector] = dict(expected=expected, pairs=pairs)
    return results


def native_references(cases, inputs, kit, work):
    script_path, request, output = (work/name for name in ('two-port.py', 'two-port.json', 'two-port-result.json'))
    write_json(request, dict(kit=str(kit), cases=[oracle_request(case, inputs) for case in cases]))
    script_path.write_text(f'''import json
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from checks.pex.layout_rc.check import measure_native
job = json.loads(Path(request).read_text())
result = [measure_native(dict(case, kit=job['kit'])) for case in job['cases']]
Path(output).write_text(json.dumps(result, allow_nan=False))
''')
    output.unlink(missing_ok=True)
    command([executable('klayout'), '-b', '-r', script_path, '-rd', f'request={request}',
             '-rd', f'output={output}'], work/'two-port.log')
    return json.loads(output.read_text())


def extraction_env(kit, work):
    return {**os.environ, 'PDK_ROOT': str(kit.parent), 'PDK': kit.name,
            'QT_QPA_PLATFORM': 'offscreen', 'ZPDK45_JOBS': '1',
            'ZPDK45_PEX_SECTION_STORE': str(work/'sections')}


def verify_report(log, deck, selector, schematic, dbu):
    lines = log.splitlines()
    if len(lines) != 1:
        raise ValueError('expected one JSON extraction report')
    report = json.loads(lines[0])
    if (report['rc_corner'] != selector or report['reference_temperature_c'] != 27
            or report['units'] != dict(resistance='ohm', capacitance='F', dbu='nm')
            or report['dbu_nm'] != dbu or report['substrate'] != schematic.substrate
            or report['connected_poly_components'] < 1 or report['refusals'] != 0
            or not isinstance(report['notices'], list)
            or not all(isinstance(notice, str) for notice in report['notices'])
            or type(report['resistor_count']) is not int
            or report['resistor_count'] != len(netlist_oracle.elements(deck.text, 'R'))
            or report['scope'] != {
                'sheet_resistance': ['metal1', 'metal2', 'metal3'],
                'cut_resistance': ['via1', 'via2'],
                'wire_capacitance': ['area', 'fringe', 'mutual', 'field_substrate'],
                'device_capacitance': 'guarded device models'}):
        raise ValueError('extraction report does not describe the verified drawing and corner')
    nets = {net for net, in schematic.reference['expected_nets']}
    totals = report['net_totals_F']
    if totals.keys() != nets:
        raise ValueError('reported capacitance nets differ')
    for net in nets:
        compare_ratio(totals[net], math.fsum(value for pair, value in deck.capacitors.items() if net in pair))
    terms = {}
    seen = set()
    for row in report['components']:
        pair = tuple(sorted((row['a'], row['b'])))
        tag = pair, row['kind']
        value = row['farads']
        if (tag in seen or not set(pair) <= nets or pair[0] == pair[1] or not math.isfinite(value)
                or row['kind'] not in ('area', 'substrate_area', 'lateral', 'fringe')):
            raise ValueError('invalid or duplicate reported capacitance contribution')
        seen.add(tag)
        terms.setdefault(pair, []).append(value)
    for pair, value in deck.capacitors.items():
        compare_ratio(value, math.fsum(terms.pop(pair, [])))
    # The solver can omit a clamped pair whose separated terms cancel.
    for values in terms.values():
        if abs(math.fsum(values)) > 8 * math.ulp(sum(abs(value) for value in values)):
            raise ValueError('reported capacitor pair missing from the deck')
    return report


def verify_extraction(result, path, case, selector, kit, inputs):
    if result.returncode != 0 or result.stdout != 'LVS: match (connectivity and drawn device parameters)\n':
        raise ValueError(f'{case.cell} {selector}: unexpected extraction status, see extraction log')
    schematic = layout_ports.parse_schematic(case.schematic.read_text(), kit)
    assert schematic.pins == case.pins
    assert schematic.reference['circuit'] == case.cell
    assert {row['name']: (row['device'], row['parameters'], row['terminals'])
            for row in schematic.reference['devices']} == {
                name: (kind, dict(W=w, L=l, NF=1, M=1), {t: n for t, (n, _) in terms.items()})
                for name, (kind, w, l, terms) in case.devices.items()}
    deck = read_deck(path.read_text(), schematic, selector, kit)
    return deck, verify_report(result.stderr, deck, selector, schematic, float(inputs.dbu_nm))


def invoke(case, path, selector, kit, work, log=None):
    result = subprocess.run([sys.executable, str(CLI), '--layout', str(case.gds), '--cell', case.cell,
                             '--netlist', str(case.schematic), '--placements', str(case.placements),
                             '--output', str(path), '--rc-corner', selector],
                            env=extraction_env(kit, work), text=True, capture_output=True)
    (log or path.with_suffix('.log')).write_text(result.stdout + result.stderr)
    return result


def drawing_layer(layout, inputs, layer, purpose='drawing'):
    row = inputs.layers[layer]
    return layout.layer(row['gds_layer'], row['purposes'][purpose])


def move_label(db, native, top, inputs, net, old, new):
    labels = top.shapes(drawing_layer(native, inputs, old[0], 'label'))
    original, = (shape for shape in labels.each() if shape.text.string == net)
    assert (original.text.x, original.text.y) == old[1:]
    original.delete()
    top.shapes(drawing_layer(native, inputs, new[0], 'label')).insert(db.Text(net, *new[1:]))


def add_lead(db, guide, work, inputs, extra_um):
    """Draw the isolated minimum-width segment for the absolute comparison."""
    from checks.pex.layout_ports.check import mutate_gds
    from generators.pex.coefficients import Coefficients

    width = int(inputs.value('width', 'metal1'))
    grid = int(inputs.grid)
    layer, x, _ = guide.labels['OUT']
    # Continue the drain route above the cell, outside the x extent of the
    # other nets. With the lead running straight, a perpendicular approach
    # from a nearby wire cannot see the length as a transverse width.
    y = int(2000 / inputs.dbu_nm)
    end = y + int((40 + extra_um) * 1000 / inputs.dbu_nm)
    anchor = (layer, x, end - grid)
    box = db.Box(x, y, x + width, end)
    cutoff = Coefficients().environment(layer)[0]['cutoff']

    def extend(native, top):
        if not extra_um:
            assert (end - top.bbox().top) * inputs.dbu_nm > cutoff
        top.shapes(drawing_layer(native, inputs, layer)).insert(box)
        move_label(db, native, top, inputs, 'OUT', guide.labels['OUT'], anchor)

    lead = mutate_gds(db, guide, work, f'lead-{extra_um}', extend)
    return replace(lead, labels=dict(guide.labels, OUT=anchor))


def add_coupled_pair(db, guide, work, inputs):
    from checks.pex.layout_ports.check import mutate_gds

    def draw(native, top):
        metal = top.shapes(drawing_layer(native, inputs, 'metal1'))
        # Extend both supply nets 10 µm to the left in parallel into open field.
        scale = int(1 / inputs.dbu_nm)
        width = int(inputs.value('width', 'metal1'))
        for name in ('VSS', 'VDD'):
            _, x, y = guide.labels[name]
            metal.insert(db.Box(x - 10_000 * scale, y, x, y + width))

    return mutate_gds(db, guide, work, 'coupled-pair', draw)


def add_signal_via(db, guide, work, inputs):
    from checks.pex.layout_ports.check import mutate_gds

    _, x, y = guide.labels['OUT']
    anchor = ('metal2', x, y)

    def add(native, top):
        half_cut = int(inputs.value('cut_size', 'via1') / 2)
        top.shapes(drawing_layer(native, inputs, 'via1')).insert(
            db.Box(x - half_cut, y - half_cut, x + half_cut, y + half_cut))
        top.shapes(drawing_layer(native, inputs, 'metal2')).insert(db.Box(x - 200, y - 200, x + 200, y + 200))
        move_label(db, native, top, inputs, 'OUT', guide.labels['OUT'], anchor)

    via = mutate_gds(db, guide, work, 'single-via', add)
    return replace(via, labels=dict(guide.labels, OUT=anchor))


def compare_lead(short, long, kit, inputs):
    stack = json.loads((kit/'tech/stack.json').read_text())
    metal1, = (row for row in stack['rows'] if row.get('layer') == 'metal1')
    sheet = metal1['sheet_res_ohm_sq']['value']
    width = float(inputs.value('width', 'metal1') * inputs.dbu_nm)
    measured = {}
    for selector in CORNERS:
        corner = corners.load_corner(selector, kit_root=kit)
        before, after = short[selector], long[selector]
        delta_r = (netlist_oracle.resistance(after.text, 'OUT', after.terminals['XN'][0])
                   - netlist_oracle.resistance(before.text, 'OUT', before.terminals['XN'][0]))
        pair = ('OUT', 'VSS')
        delta_c = after.capacitors[pair] - before.capacitors[pair]
        expected_r = sheet * float(corner.metal_sheet_r_multiplier) * LEAD_LENGTH_UM * 1000 / width
        expected_c = LEAD_LENGTH_UM * LEAD_CAPACITANCE_F_PER_UM * float(corner.interconnect_c_multiplier)
        compare_ratio(delta_r, expected_r, .01)
        compare_ratio(delta_c, expected_c, .15)
        measured[selector] = dict(delta_ohm=delta_r, expected_ohm=expected_r, delta_F=delta_c,
                                  expected_F=expected_c)
    return measured


def controls(db, via, deck, path, kit, inputs, work):
    from checks.pex.layout_ports.check import mutate_gds

    original = path.read_bytes()

    def remove_cut(native, top):
        shapes = top.shapes(drawing_layer(native, inputs, 'via1'))
        cut, = tuple(shapes.each())
        cut.delete()

    missing = mutate_gds(db, via, work, 'missing-via', remove_cut)
    result = invoke(missing, path, 'typ', kit, work, log=work/'missing-via.log')
    assert result.returncode == 2 and 'native LVS circuit mismatch' in result.stderr, result
    assert path.read_bytes() == original, 'failed extraction changed existing output'

    schematic = layout_ports.parse_schematic(via.schematic.read_text(), kit)
    capacitor, *_ = (line for line in deck.text.splitlines() if line.startswith('C'))
    damaged = deck.text.replace(capacitor, capacitor.rsplit(' ', 1)[0] + ' 0', 1)
    (work/'zero-wire-cap.spice').write_text(damaged)
    try:
        read_deck(damaged, schematic, 'typ', kit)
    except ValueError as exc:
        assert 'finite positive' in str(exc)
    else:
        raise AssertionError('accepted zero wire capacitance')

    def add_plate(native, top):
        _, x, y = via.labels['OUT']
        width = int(inputs.value('width', 'metal1'))
        side = int(40_000 / inputs.dbu_nm)
        assert side > 512 * width
        # Join the plate to OUT with a narrow lead beyond the original drawing.
        edge = x + side
        metal = top.shapes(drawing_layer(native, inputs, 'metal1'))
        metal.insert(db.Box(x, y, edge + int(inputs.grid), y + width))
        metal.insert(db.Box(edge, y, edge + side, y + side))

    wide = mutate_gds(db, via, work, 'overwide-metal1', add_plate)
    result = invoke(wide, path, 'typ', kit, work, log=work/'overwide-metal1.log')
    assert result.returncode == 2 and 'width beyond verified extrapolation range' in result.stderr, (
        f'expected overwide metal1 refusal (exit 2), got exit {result.returncode}. See overwide-metal1.log.')
    assert path.read_bytes() == original, 'width refusal changed existing output'

    with check_step('negative control restoration'):
        assert read_deck(deck.text, schematic, 'typ', kit) == deck
        restored, _ = verify_extraction(invoke(via, path, 'typ', kit, work), path, via, 'typ', kit, inputs)
        assert restored == deck and path.read_bytes() == original
    return 3


def recipe(guide, cwd, kit, work):
    page = (kit/USAGE).read_text()
    assert page == (ROOT/USAGE).read_text(), 'installed extraction recipe differs'
    commands = SHELL.findall(page)
    assert len(commands) == 1, 'expected one complete user extraction recipe'
    expected = re.findall(r'^\x60\x60\x60spice\n(.*?)^\x60\x60\x60$', page, re.M | re.S)
    header, = expected
    assert header.splitlines() == [expected_header('typ'), '.subckt MY_INV IN OUT VDD VSS']
    if not (cwd/'tools').exists():
        (cwd/'tools').symlink_to(ROOT/'tools', target_is_directory=True)
    env = extraction_env(kit, work)
    env['PATH'] = os.pathsep.join((str(Path(sys.executable).parent), env['PATH']))
    saved = guide.gds.with_name('inverter-rc.spice')
    saved.unlink(missing_ok=True)
    result = subprocess.run(['sh', '-eu', '-c', commands[0]], cwd=cwd, env=env,
                            text=True, capture_output=True)
    (work/f'recipe-{kit.name}.log').write_text(result.stdout + result.stderr)
    assert saved.is_file() and saved.read_text().startswith(header)
    positions = saved.with_name('inverter-placements.json')
    assert json.loads(positions.read_text()) == json.loads(guide.placements.read_text())
    case = replace(guide, placements=positions)
    deck, _ = verify_extraction(result, saved, case, 'typ', kit, Inputs(kit))
    return deck


def run(work):
    import shutil
    import tempfile

    from klayout import db
    from checks.pex.layout_ports import fixtures
    from generators.pex.generate import layout_ports_bytes

    kit = KIT
    assert (kit/'generators/pex/layout_ports.py').read_bytes() == layout_ports_bytes(), 'stale installed layout-port reader'
    inputs = Inputs(kit)
    guide_work = work/'guide'
    guide = fixtures.guide(guide_work, kit)
    chain = fixtures.two_stage(work/'two-stage', kit)
    short = add_lead(db, guide, work, inputs, 0)
    long = add_lead(db, guide, work, inputs, LEAD_LENGTH_UM)
    coupled = add_coupled_pair(db, guide, work, inputs)
    via = add_signal_via(db, guide, work, inputs)

    cases = (('guide', guide, CORNERS), ('two-stage', chain, CORNERS), ('via', via, CORNERS),
             ('short', short, CORNERS), ('long', long, CORNERS), ('coupled', coupled, ('typ',)))
    references = native_references((case for _, case, _ in cases), inputs, kit, work)
    results = {}
    resistance_comparisons = 0
    for (name, case, selectors), measurements in zip(cases, references, strict=True):
        decks, reports = {}, {}
        for selector in selectors:
            path = work/f'{name}-{selector}.spice'
            result = invoke(case, path, selector, kit, work)
            try:
                decks[selector], reports[selector] = verify_extraction(result, path, case, selector, kit, inputs)
                corner = corners.load_corner(selector, kit_root=kit)
                compare_capacitances(decks[selector], decks['typ'], float(corner.interconnect_c_multiplier))
                reference = measurements[selector]
                compare_resistances(decks[selector], case, **reference)
                resistance_comparisons += len(reference['pairs']) + sum(
                    len(terminals) for terminals in reference['expected'].values())
            except ValueError as exc:
                raise AssertionError(f'{name} {selector}: {exc}. See {path.with_suffix(".log").name}.') from exc
        results[name] = decks, reports
    with check_step('isolated lead comparison'):
        lead = compare_lead(results['short'][0], results['long'][0], kit, inputs)
    pair = ('VDD', 'VSS')
    def mutual(name):
        return math.fsum(row['farads'] for row in results[name][1]['typ']['components']
                         if (row['a'], row['b']) == pair and row['kind'] == 'lateral')
    assert mutual('coupled') > mutual('guide') and pair in results['coupled'][0]['typ'].capacitors
    refused = controls(db, via, results['via'][0]['typ'], work/'via-typ.spice', kit, inputs, work)

    with check_step('installed kit recipe replay'):
        assert recipe(guide, guide_work, kit, work) == results['guide'][0]['typ']
    with tempfile.TemporaryDirectory(prefix='relocated-', dir=work) as folder:
        relocated = Path(folder)/'selected kit'
        shutil.copytree(kit, relocated)
        relocated_work = work/'relocated-guide'
        relocated_case = fixtures.guide(relocated_work, relocated)
        with check_step('relocated kit recipe replay'):
            assert recipe(relocated_case, relocated_work, relocated, work) == results['guide'][0]['typ']
    return dict(counts={'saved layouts': len(results), 'corners': len(CORNERS),
                        'two-port resistance comparisons': resistance_comparisons,
                        'recipe replays': 2, 'negative controls': refused},
                measurements=dict(isolated_lead=lead, coupled_pair_F=mutual('coupled')),
                tool_versions={'klayout': db.__version__})


if __name__ == '__main__':
    raise SystemExit(main('pex/layout_rc', run))
