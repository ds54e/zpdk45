# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check saved core MOS terminal locations with the pinned KLayout tools."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

ROOT = Path(__file__).resolve().parents[3]
KIT = ROOT/'build/pdk'
sys.path.insert(0, str(KIT))

from contextlib import redirect_stdout
from dataclasses import replace
import io
import json
import re

from checks.common import command, main, write_json
from generators.pex import layout_ports
from generators.pcells.tapvia import Inputs


def read(case, work, name, kit):
    log = io.StringIO()
    try:
        with redirect_stdout(log):
            return layout_ports.read_layout_ports(case.gds, case.schematic, case.placements,
                                                  report=work/f'{name}.lvsdb', root=kit)
    finally:
        (work/f'{name}.lvs.log').write_text(log.getvalue())


def verify(case, work, name, kit, inputs):
    actual = read(case, work, name, kit)
    assert actual.cell == case.cell, name
    assert actual.dbu_nm == inputs.dbu_nm, name
    assert actual.pins == case.pins, (name, actual.pins, case.pins)
    assert actual.substrate == 'VSS', name
    grid = int(inputs.grid)
    expected = {net: (net, layer, (x, y, x + grid, y + grid))
                for net, (layer, x, y) in case.labels.items()}
    assert {n: (p.net, p.layer, p.rect) for n, p in actual.nets.items()} == expected, name
    assert actual.instances.keys() == case.devices.keys(), name
    for instance, (kind, w, l, terms) in case.devices.items():
        matched = actual.instances[instance]
        assert matched.device == kind, (name, instance)
        assert matched.parameters == dict(W=w, L=l, NF=1, M=1), (name, instance)
        expected = {t: (net, 'metal1', rect) for t, (net, rect) in terms.items()}
        received = {t: (port.net, port.layer, port.rect) for t, port in matched.terminals.items()}
        assert received == expected, (name, instance, received, expected)
    return actual


def assert_refused(case, work, name, diagnostic, kit, *, lvs):
    try:
        read(case, work, name, kit)
    except layout_ports.LayoutPortError as error:
        assert re.search(diagnostic, str(error)), (name, str(error))
    else:
        raise AssertionError(f'accepted {name}')
    log = (work/f'{name}.lvs.log').read_text()
    if lvs is None:
        assert not log, (name, log)
    else:
        assert log == f'LVS: {lvs} (connectivity and drawn device parameters)\n', (name, log)


def mutate_gds(db, case, work, name, mutate):
    native = db.Layout()
    native.read(str(case.gds))
    mutate(native, native.top_cell())
    gds = work/(name + '.gds')
    native.write(str(gds))
    return replace(case, gds=gds)


def purpose_layer(native, inputs, layer, purpose):
    item = inputs.layers[layer]
    return native.layer(item['gds_layer'], item['purposes'][purpose])


def with_pin_text(db, case, work, name, inputs, *texts):
    def insert(native, top):
        for pin, layer, x, y in texts:
            top.shapes(purpose_layer(native, inputs, layer, 'pin')).insert(db.Text(pin, x, y))

    return mutate_gds(db, case, work, name, insert)


def verify_pin_extraction(case, work, kit):
    output = work/'with-pin-text.spice'
    output.unlink(missing_ok=True)
    try:
        command(['env', f'PDK_ROOT={kit.parent}', f'PDK={kit.name}', sys.executable,
                 ROOT/'tools/zpdk45_pex.py', '--layout', case.gds, '--cell', case.cell,
                 '--netlist', case.schematic, '--placements', case.placements,
                 '--rc-corner', 'typ', '--output', output], work/'with-pin-text-pex.log')
    except RuntimeError as error:
        raise AssertionError(str(error)) from error
    header, subckt, *_ = output.read_text().splitlines()
    assert 'corner=typ' in header, header
    assert subckt.split() == ['.subckt', case.cell, *case.pins], subckt


def negatives(db, guide, chain, work, kit, inputs):
    def layer(native, name, purpose):
        return purpose_layer(native, inputs, name, purpose)

    def remove_cut(native, top):
        _, _, y = chain.labels['MID']
        drops = [shape for shape in top.shapes(layer(native, 'via1', 'drawing')).each()
                 if shape.box.center().y == y]
        assert len(drops) == 2, 'expected the two via1 cuts on MID'
        min(drops, key=lambda s: s.box.left).delete()

    def swap_labels(native, top):
        swaps = {'IN': 'OUT', 'OUT': 'IN'}
        changed = set()
        for shape in top.shapes(layer(native, 'metal1', 'label')).each():
            text = shape.text
            if text.string in swaps:
                changed.add(text.string)
                shape.text = db.Text(swaps[text.string], text.trans)
        assert changed == swaps.keys()

    def remove_landing(native, top):
        _, rect = guide.devices['XN'][3]['G']
        shapes = top.shapes(layer(native, 'metal1', 'drawing'))
        pad, = (shape for shape in shapes.each() if shape.box == db.Box(*rect))
        pad.delete()

    def unknown_layer(native, top):
        top.shapes(native.layer(250, 0)).insert(db.Box(0, 0, 100, 100))

    def unlabelled_island(native, top):
        top.shapes(layer(native, 'metal3', 'drawing')).insert(db.Box(10000, 10000, 10300, 10300))

    def duplicate_anchor(native, top):
        _, x, y = guide.labels['IN']
        top.shapes(layer(native, 'metal1', 'label')).insert(db.Text('IN', x + 10, y))

    mismatch = r'^native LVS circuit mismatch \(exit 1\)$'
    drawing_faults = (
        (chain, 'missing-signal-via', remove_cut, mismatch, 'mismatch'),
        (guide, 'swapped-labels', swap_labels, mismatch, 'mismatch'),
        (guide, 'unknown-layer', unknown_layer, 'unknown or unsupported GDS layer', None),
        (guide, 'missing-landing', remove_landing, 'missing explicit metal1 rectangle', 'match'),
        (guide, 'unlabelled-island', unlabelled_island, 'one labelled component per schematic net', 'match'),
        (guide, 'duplicate-anchor', duplicate_anchor, 'ambiguous label IN', 'match'),
    )
    for case, name, mutation, diagnostic, lvs in drawing_faults:
        damaged = mutate_gds(db, case, work, name, mutation)
        assert_refused(damaged, work, name, diagnostic, kit, lvs=lvs)

    def bad_placement(name, modify, diagnostic, lvs):
        records = json.loads(chain.placements.read_text())['instances']
        modify(records)
        path = work/(name + '.json')
        write_json(path, dict(schema_version=1, instances=records))
        assert_refused(replace(chain, placements=path), work, name, diagnostic, kit, lvs=lvs)

    bad_placement('other-mos', lambda entries: entries['XN1'].update(entries['XN2']),
                  r'\Abad landing: placements overlap or claim the same MOS\Z', 'match')
    bad_placement('wrong-tap', lambda entries: entries['XN1'].update(tap=entries['XP1']['tap']),
                  r'bad landing for XN1\.B', 'match')
    bad_placement('off-grid-origin', lambda entries: entries['XN1']['mos'].update(origin_nm=[1, 0]),
                  r'off-grid transform at XN1\.mos', None)

    # LVS intentionally allows an interchangeable diffusion pair. The layout
    # binding must still identify the PCell's actual drain and source pads.
    reversed_ds = work/'reversed-diffusions.spice'
    original = guide.schematic.read_text()
    changed = original.replace('XN OUT IN VSS VSS', 'XN VSS IN OUT VSS')
    assert changed != original
    reversed_ds.write_text(changed)
    assert_refused(replace(guide, schematic=reversed_ds), work, 'reversed-diffusions',
                   r'bad landing for XN\.D', kit, lvs='match')
    return len(drawing_faults) + 4


def pin_negatives(db, chain, work, kit, inputs):
    layer, x, y = chain.labels['VDD']
    vdd = ('VDD', layer, x, y)
    text_faults = (
        ('unknown-pin', (('UNKNOWN', layer, x, y),), 'pin text UNKNOWN does not name an external', 'match'),
        ('internal-pin', (('MID', *chain.labels['MID']),), 'pin text MID does not name an external', 'match'),
        ('floating-pin', (('VDD', 'metal2', -10000, -10000),), 'misplaced pin text VDD on metal2', 'match'),
        ('wrong-net-pin', (('VSS', layer, x, y),), 'pin text VSS on metal2 touches net VDD', 'match'),
        ('duplicate-pin', (vdd, vdd), 'duplicate pin text VDD', 'match'),
        ('off-grid-pin', (('VDD', layer, x + 1, y),), 'off-grid pin anchor VDD', None),
    )
    for name, texts, diagnostic, lvs in text_faults:
        damaged = with_pin_text(db, chain, work, name, inputs, *texts)
        assert_refused(damaged, work, name, diagnostic, kit, lvs=lvs)

    shape_faults = (
        ('fill-purpose', 'fill', db.Text('VDD', x, y), 'unsupported GDS purpose'),
        ('pin-box', 'pin', db.Box(0, 0, 100, 100), r'expected text on metal2\.pin'),
        ('pin-polygon', 'pin', db.Polygon([db.Point(0, 0), db.Point(100, 0), db.Point(0, 100)]),
         r'expected text on metal2\.pin'),
        ('pin-path', 'pin', db.Path([db.Point(0, 0), db.Point(100, 0)], 50), 'unsupported GDS element'),
    )
    for name, purpose, shape, diagnostic in shape_faults:
        def insert(native, top):
            top.shapes(purpose_layer(native, inputs, layer, purpose)).insert(shape)

        damaged = mutate_gds(db, chain, work, name, insert)
        assert_refused(damaged, work, name, diagnostic, kit, lvs=None)
    return len(text_faults) + len(shape_faults)


def run(work):
    try:
        return qualify(work)
    except layout_ports.LayoutPortError as error:
        raise AssertionError(str(error)) from error
    except OSError as error:
        raise layout_ports.LayoutPortUnavailable('layout-port check could not access its inputs or outputs') from error


def qualify(work):
    try:
        from klayout import db
    except ImportError as error:
        raise layout_ports.LayoutPortUnavailable('KLayout Python module is unavailable') from error
    from checks.pex.layout_ports import fixtures
    from generators import pex
    pex.__path__.append(str(ROOT/'generators/pex'))
    from generators.pex.generate import layout_ports_bytes
    kit = KIT
    for module, relative in ((layout_ports, 'generators/pex/layout_ports.py'),
                             (fixtures, 'checks/pex/layout_ports/fixtures.py')):
        installed = kit/relative
        if (Path(module.__file__).resolve() != installed.resolve() or not installed.is_file() or
                installed.read_bytes() != (layout_ports_bytes(root=ROOT) if module is layout_ports
                                           else (ROOT/relative).read_bytes())):
            raise layout_ports.LayoutPortUnavailable('run make pdk for kit 1.4')
    inputs = Inputs(kit)
    guide = fixtures.guide(work/'guide', kit)
    chain = fixtures.two_stage(work/'two-stage', kit)
    moved = fixtures.two_stage(work/'two-stage-moved', kit, move=True)
    original = verify(guide, work, 'guide', kit, inputs)
    two_stage = verify(chain, work, 'two-stage', kit, inputs)
    # VDD's pin and label coincide on metal2. VSS's pin is on metal1
    # at a via to the labelled metal2 rail.
    with_pins = with_pin_text(db, chain, work, 'with-pin-text', inputs,
                              ('IN', *chain.labels['IN']), ('VDD', *chain.labels['VDD']),
                              ('VSS', 'metal1', *chain.labels['VSS'][1:]))
    assert verify(with_pins, work, 'with-pin-text', kit, inputs) == two_stage
    verify_pin_extraction(with_pins, work, kit)
    relocated = verify(moved, work, 'two-stage-moved', kit, inputs)
    assert original.nets['IN'].layer == 'metal1'
    assert relocated.nets['MID'].layer == 'metal3'
    assert two_stage.pins == relocated.pins
    assert tuple(two_stage.instances) == tuple(reversed(relocated.instances))
    for name, device in two_stage.instances.items():
        changed = relocated.instances[name]
        assert changed.device == device.device and changed.parameters == device.parameters
        for terminal, port in device.terminals.items():
            new = changed.terminals[terminal]
            assert new.net == port.net and new.layer == port.layer
            assert (new.rect != port.rect) == name.endswith('2'), (name, terminal)
    samples = list(fixtures.range_cases(work, kit))
    for sample in samples:
        verify(sample, work, sample.cell.lower(), kit, inputs)

    refused = negatives(db, guide, chain, work, kit, inputs)
    refused += pin_negatives(db, chain, work, kit, inputs)
    assert verify(guide, work, 'guide-replay', kit, inputs) == original
    assert verify(chain, work, 'two-stage-replay', kit, inputs) == two_stage
    positive = (guide, chain, with_pins, moved, *samples)
    return dict(counts={'saved layouts': len(positive), 'orientation and dimension samples': len(samples),
                        'terminal landings': sum(4 * len(case.devices) for case in positive),
                        'named metal components': sum(len(case.labels) for case in positive),
                        'negative controls': refused},
                tool_versions={'klayout': db.__version__})


if __name__ == '__main__':
    raise SystemExit(main('pex/layout_ports', run))
