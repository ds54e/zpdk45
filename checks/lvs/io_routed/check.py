#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare saved two-metal IO layouts to independently wired MOS CDL."""
from collections import Counter
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import ROOT, main
from checks.drc.thkox import body_cases
from checks.lvs.mult import fixtures as mult
from checks.lvs.netlist import guarded_cases
from checks.lvs.thkox_body import CDL, coupon
from checks.pcells import thkox as fixtures
from generators.klayout import generate, lvs, pdk, release
from generators.klayout.manifest import executable, validate_manifest
from tools import zpdk45_lvs as cli


def route_units(db, api, thkox, inputs, units, path, *, frame=0, flat=False, internal=()):
    """Use M1 drops crossing M2 rails with a via only at the assigned rail."""
    layout = fixtures.new_layout(db, inputs)
    bank = layout.create_cell('BANK')
    top = layout.create_cell('TOP')
    orient = db.Trans(frame % 4, frame >= 4, 0, 0)
    top.insert(db.CellInstArray(bank.cell_index(), orient))
    grid = int(inputs.grid)
    gap = int(max(inputs.rule(key) for key in ('WELL.2', 'WELL.3', 'METAL1.9')))
    drops = []
    x = 0
    for index, unit in enumerate(units):
        leaf, points = fixtures._mixed_leaf(db, api, thkox, inputs, layout, unit, index, False)
        trans = db.Trans(x - leaf.bbox().left, 0)
        bank.insert(db.CellInstArray(leaf.cell_index(), trans))
        for pin, net in zip('DGSB', unit.nets):
            if pin == 'S' and unit.nets[2] == unit.nets[3]:
                continue  # A tied unit must supply its own S/B strap.
            point = trans * points[pin]
            drops.append((db.Point(point.x // grid * grid, point.y // grid * grid), net))
        x += leaf.bbox().width() + gap

    def shapes(cell, layer, purpose='drawing'):
        return cell.shapes(layout.layer(*fixtures._pair(inputs, layer, purpose)))

    ports = sorted({net for unit in units for net in unit.nets} - set(internal))
    nets = sorted({net for _, net in drops})
    width = int(max(inputs.rule('METAL1.1'), inputs.rule('METAL2.1')))
    size = int(inputs.value('cut_size', 'via1'))
    pitch = width + int(inputs.rule('METAL2.2')) + gap
    height = bank.bbox().top + pitch
    rails = {net: height + index * pitch for index, net in enumerate(nets)}
    metal1, metal2, via1 = (shapes(bank, name) for name in ('metal1', 'metal2', 'via1'))
    labels = shapes(top, 'metal2', 'label')
    for point, net in drops:
        y = rails[net]
        cut = (point.x, y, point.x + size, y + size)
        via1.insert(db.Box(*cut))
        metal1.insert(db.Box(*map(int, inputs.landing('metal1', [('via1', cut)]))))
        metal1.insert(db.Box(point.x, point.y, point.x + int(inputs.rule('METAL1.1')), y + size))
        metal2.insert(db.Box(*map(int, inputs.landing('metal2', [('via1', cut)]))))
    for net, y in rails.items():
        metal2.insert(db.Box(-gap, y, x + gap, y + width))
        if net in ports:
            point = orient * db.Point(0, y + grid)
            labels.insert(db.Text(net, point.x, point.y))
    if flat:
        top.flatten(True)
    loaded = fixtures._round_trip(db, layout, path)
    assert bool(loaded.top_cell().child_instances()) != flat, path.name
    return ports


def routed_cdl(units, ports, *, rename=None):
    text = fixtures._mixed_cdl(units, reverse_thin=True)
    text = '\n'.join('.subckt TOP ' + ' '.join(ports) if line.startswith('.subckt TOP ') else line
                     for line in text.splitlines()) + '\n'
    if rename:
        old, new = rename
        text = text.replace(f' {old} ', f' {new} ')
    return text


def installed_fixtures(out, kit):
    import pya as db

    macro = kit/'libs.tech/klayout/pymacros/zpdk45.lym'
    code = ET.parse(macro).getroot().findtext('text')
    exec(compile(code, str(macro), 'exec'), {'__file__': str(macro)})
    from generators.pcells import thkox, zpdk45_pcells as api
    from generators.pcells.tapvia import Inputs

    assert Path(thkox.__file__).resolve() == kit/'generators/pcells/thkox.py'
    assert Path(api.__file__).resolve() == kit/'generators/pcells/zpdk45_pcells.py'
    inputs = Inputs(kit)
    modes = thkox.body_modes(kit)
    assert modes == ['tied', 'separate']
    rng = random.Random(668)
    samples = []
    for device in fixtures.DEVICES:
        contract = json.loads((kit/f'devices/thkox/{device}.json').read_text())
        dimensions = list(fixtures.dimensions(contract, inputs))
        for length in contract['parameters']['L']['values']:
            points = [p for p in dimensions if p['L'] == length]
            middle = len(points) // 2
            choices = [points[0], points[middle], points[-1]]
            choices += rng.sample(points[1:middle] + points[middle+1:-1], 2)
            samples.append([fixtures._mixed_io(device, mode, point) for point in choices for mode in modes])
    for frame, sample in zip((0, 1, 4, 5), samples):
        path = out/f'pcell_{frame}.gds'
        # Share an unlabeled internal net between IO and thin MOS.
        sample[0] = sample[0]._replace(nets=(sample[0].nets[0], 'INNER', *sample[0].nets[2:]))
        thin = fixtures._MIXED_THIN[2]._replace(nets=('CORE_D', 'INNER', 'CORE_S', 'VCORE'))
        units = (*sample, thin, thin)
        ports = route_units(db, api, thkox.thkox, inputs, units, path, frame=frame,
                            flat=frame == 0, internal=('INNER',))
        path.with_suffix('.cdl').write_text(routed_cdl(units, ports, rename=('INNER', 'SCHEMATIC_NET')))

    for device in fixtures.DEVICES:
        unit = fixtures._mixed_control(device, 'separate')
        thin = fixtures._MIXED_THIN[2]
        units = (unit, unit, thin)
        path = out/f'{device}_parallel.gds'
        ports = route_units(db, api, thkox.thkox, inputs, units, path, frame=5)
        path.with_suffix('.cdl').write_text(routed_cdl(units, ports))
        path.with_suffix('.removed.cdl').write_text(routed_cdl((unit, thin), ports))
        if device == 'nfet_thkox':
            layout = fixtures._read_static_gds(db, path)
            child = layout.cell('UNIT_0')
            x, y = child.bbox().right + 20 * int(inputs.grid), child.bbox().top
            size = 2 * int(inputs.rule('POLY.1'))
            marker = layout.layer(*fixtures._pair(inputs, 'thkox'))
            child.shapes(marker).insert(db.Box(x, y, x + size, y + size))
            fixtures._round_trip(db, layout, out/'orphan_marker.gds')
            layout = fixtures._read_static_gds(db, path)
            upper = layout.layer(*fixtures._pair(inputs, 'metal3'))
            layout.top_cell().shapes(upper).insert(db.Box(x, y, x + size, y + size))
            fixtures._round_trip(db, layout, out/'upper_metal.gds')
            data = path.read_bytes()
            assert data.endswith(b'\x00\x04\x04\x00')
            (out/'truncated.gds').write_bytes(data[:-4])
            layout = fixtures._read_static_gds(db, path)
            bank = layout.cell('BANK')
            bank.flatten(True)
            # Preserve both active islands, taps, markers and rail connections.
            well = layout.layer(*fixtures._pair(inputs, 'pwell'))
            left, right = sorted(bank.shapes(well).each(), key=lambda shape: shape.box.left)
            assert left.box.right < right.box.left
            left.box = db.Box(left.box.left, left.box.bottom,
                              right.box.left + int(inputs.grid), left.box.top)
            assert left.box.overlaps(right.box)
            fixtures._round_trip(db, layout, out/'overlapping_wells.gds')
    return sum(map(len, samples))


def check_native_refusal(log, layout, source, report, cell, kit, diagnostic):
    # The CLI gives a short public error. Recover the native stderr from the
    # same routed entry point, including normalization and extraction.
    try:
        cli.run_netgen(layout, source, report, executable('klayout'), cell, kit=kit)
    except cli.CLIError as error:
        native = error.__cause__
        assert isinstance(native, subprocess.CalledProcessError), (log.name, error)
        log.write_text(native.stderr)
        assert re.search(diagnostic, native.stderr, re.M), (log.name, diagnostic, native.stderr)
        assert not report.exists(), f'{log.name}: refusal left a report'
    else:
        raise AssertionError(f'{log.name}: compared an invalid mask')


def compare(out, name, layout, source, cell, kit, code=0, *, mode='routed-netlist', checkout=ROOT,
            ordered=None, diagnostic=None, native_diagnostic=None):
    report = out/(name+'.rpt')
    report.write_text('Stale report\n')
    result = subprocess.run(
        [sys.executable, '-B', str(checkout/'tools/zpdk45_lvs.py'), '--layout', str(layout),
         '--'+mode, str(source), '--cell', cell, '--report', str(report)],
        env={**os.environ, 'PDK_ROOT': str(kit.parent), 'PDK': kit.name},
        capture_output=True, text=True)
    (out/(name+'.log')).write_text(result.stdout + '\n' + result.stderr)
    assert result.returncode == code, (name, code, result.returncode, result.stdout, result.stderr)
    if code == 2:
        assert not report.exists(), f'{name}: refusal left a report'
        if diagnostic:
            assert f'Error: {diagnostic}' in result.stderr.splitlines(), (name, result.stderr)
        if native_diagnostic:
            check_native_refusal(out/(name+'.native.log'), layout, source, report, cell, kit,
                                 native_diagnostic)
        return
    raw = report.read_bytes()
    if mode == 'mixed-netlist':
        assert raw.startswith(b'#%lvsdb-klayout\n'), f'{name}: missing KLayout report'
        return
    verdict = cli.read_netgen_report(raw, cell)
    assert verdict['matches'] == (code == 0), f'{name}: report disagrees with command'
    assert verdict.get('ordered_matches') == ordered, f'{name}: ordered verdict differs'
    return raw


def hand_drawn(out, kit, counts):
    from generators.pcells.tapvia import Inputs

    doc = generate.load_tech(kit/'tech')
    rules = {r['id']: r for r in doc['rules.json']['rules']}
    cases = {row['case_id']: row for row in body_cases(doc, False, rules)}
    text = CDL.read_text()
    inputs = Inputs(kit)
    width = f'{float(1000 + inputs.grid * inputs.dbu_nm):g}n'
    for pol, mirror_net, rail in [('n', 'LO_MIRROR_IN', 'VSS'), ('p', 'HI_MIRROR_OUT', 'VDDIO')]:
        for mode in ('gate', 'tied'):
            name = f'body_{pol}_{mode}'
            path = out/(name+'.gds')
            coupon(path, doc, cases[name])
            compare(out, name, path, CDL, name, kit, ordered=True)
            counts['hand_drawn_matches'] += 1
            compare(out, name+'_mixed', path, CDL, name, kit, mode='mixed-netlist')
            counts['mixed_mode_matches'] += 1
        name = f'body_{pol}_gate'
        path = out/(name+'.gds')
        unit = f'{pol.upper()}FET_BODY_UNIT'
        model = f'{pol}fet_thkox'
        head, tail = text.split(f'.subckt {name} ', 1)
        body, rest = tail.split('.ends '+name, 1)
        call = f'X1 D G {mirror_net} {rail} {unit}'
        assert body.count(call) == 1
        for fault, pins in [('drain_source', f'{mirror_net} G D {rail}'),
                            ('source_body', f'D G {rail} {mirror_net}')]:
            changed = body.replace(call, f'X1 {pins} {unit}')
            source = out/f'{name}_{fault}.cdl'
            source.write_text(head + f'.subckt {name} ' + changed + '.ends '+name + rest)
            raw = compare(out, source.stem, path, source, name, kit, 1, ordered=False)
            counts['mismatches'] += 1
            if fault == 'drain_source':
                native = raw.split(cli.ORDERED_RECORD.encode())[0]
                assert cli.read_netgen_report(native, name, native=True, expect_ordered=True)['matches'], (
                    'Netgen D/S control did not exercise the ordered verdict')
        for fault, old, new in [('class', f'{model} W=', f'{pol}fet_core W='),
                                ('width', f'{model} W=1000n', f'{model} W={width}')]:
            assert text.count(old) == 1
            source = out/f'{name}_{fault}.cdl'
            source.write_text(text.replace(old, new))
            compare(out, source.stem, path, source, name, kit, 1, ordered=False)
            counts['mismatches'] += 1
        row = f'{model} W=1000n L=180n NF=1 M=1'
        assert text.count(row) == 1
        # W is total width in CDL. Preserve the drawn width of each finger.
        for parameter, change in [('NF', f'{model} W=2000n L=180n NF=2 M=1'),
                                  ('M', row.replace('M=1', 'M=2'))]:
            source = out/f'{name}_{parameter}.cdl'
            source.write_text(text.replace(row, change))
            compare(out, source.stem, path, source, name, kit, 2, diagnostic=f'OUT_OF_RANGE: {parameter}')
            counts['schematic_refusals'] += 1
        for fault, cause in [('cut', 'IO_TAP_CONTACT'), ('intermediate_length', 'OUT_OF_RANGE_L')]:
            bad = out/f'{name}_{fault}.gds'
            coupon(bad, doc, cases[name], fault)
            compare(out, bad.stem, bad, CDL, name, kit, 2, native_diagnostic=f'^MOS_CAUSE {cause}$')
            counts['layout_refusals'] += 1


def finger_control(out, kit, counts):
    import klayout.db as db
    from generators.pcells.tapvia import Inputs

    inputs = Inputs(kit)
    oxide = release.read(kit/'tech/thkox.json')
    rule, = (rule for rule in oxide['rules'] if rule['kind'] == 'enclosure')
    margin = int(inputs.rule_dbu(rule))
    unit = fixtures._mixed_control('nfet_thkox', 'separate')._replace(nets=('D', 'G', 'S', 'VSS'))
    source = out/'finger_control.cdl'
    source.write_text(routed_cdl((unit,), unit.nets))
    for fingers in (1, 2):
        # Reuse the routed MOS fixture so both gates of the two-finger unit
        # share a gate contact and the diffusions are wired to the same S/D nets.
        name = f'io_fingers_{fingers}'
        path = out/(name+'.gds')
        case = mult.fixture(dict(id='TOP', device='nfet_core',
                                 parameters=dict(W=unit.width, L=unit.length, NF=fingers, M=1)))
        case['labels'] = [(layer, 'VSS' if pin == 'B' else pin, x, y)
                          for layer, pin, x, y in case['labels']]
        guarded_cases.write_layout(case, path)
        layout = fixtures._read_static_gds(db, path)
        top = layout.top_cell()
        poly, active = (fixtures.region(db, layout, top, fixtures._pair(inputs, layer))
                        for layer in ('poly', 'active'))
        gates = (poly & active).merged()
        assert gates.count() == fingers
        top.shapes(layout.layer(*fixtures._pair(inputs, 'vtg'))).clear()
        top.shapes(layout.layer(*fixtures._pair(inputs, oxide['marker']))).insert(gates.bbox().enlarged(margin))
        fixtures._round_trip(db, layout, path)
        if fingers == 1:
            compare(out, name, path, source, 'TOP', kit, ordered=True)
            counts['finger_control_matches'] += 1
        else:
            compare(out, name, path, source, 'TOP', kit, 2, native_diagnostic=r'^MOS_CAUSE IO_SHARED_ACTIVE$')
            counts['layout_refusals'] += 1


def select_early_checkout(checkout):
    marker = checkout/'tech/kit.json'
    marker.write_text(json.dumps(release.read(marker) | {
        'version': '1.3', 'selectable_versions': ['1.3', '1.4']}))


def release_cases(out, kit, counts):
    early_kit = out/'early-kit'
    pdk.install_inputs(early_kit, release.Projection(selected=(1, 3)))
    pdk.install_netgen_setups(early_kit, early_kit/'tech')
    assert not (early_kit/lvs.ROUTED_IO_SETUP).exists()
    early_checkout = out/'early-checkout'
    for folder in ('tools', 'env', 'tech', 'devices', 'generators/klayout', 'generators/pcells',
                   'generators/symbols'):
        shutil.copytree(ROOT/folder, early_checkout/folder, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('__pycache__'))
    select_early_checkout(early_checkout)
    inverter = guarded_cases.baselines()[0]
    path, source = out/'core.gds', out/'core.cdl'
    guarded_cases.write_layout(inverter, path)
    source.write_text(guarded_cases.spice(inverter))
    compare(out, 'core_late_checkout', path, source, inverter['name'], early_kit)
    compare(out, 'core_early_checkout', path, source, inverter['name'], kit, checkout=early_checkout)
    compare(out, 'io_early_checkout', out/'body_n_tied.gds', CDL, 'body_n_tied', kit,
            checkout=early_checkout, ordered=True)
    compare(out, 'io_early_kit', out/'body_n_tied.gds', CDL, 'body_n_tied', early_kit, 2)
    compare(out, 'marker_early_kit', out/'body_n_tied.gds', source, inverter['name'], early_kit, 2)
    core_symmetry(out, early_kit, kit, counts)


def core_symmetry(out, early_kit, kit, counts):
    # Separate internal nodes make the two identical series paths exchangeable.
    hidden = ('LEFT', 'RIGHT')
    stacks = guarded_cases.circuit('CORE_STACKS', [
        ('pfet_core', 2000, 100, 1, 1, nets)
        for internal in hidden
        for nets in (('OUT', 'A', internal, 'VDD'), (internal, 'B', 'VDD', 'VDD'))
    ])
    stacks['labels'] = [label for label in stacks['labels'] if label[1] not in hidden]
    stacks['reference']['expected_nets'] = [[net] for net in ('OUT', 'A', 'B', 'VDD')]
    path, source = out/'core_stacks.gds', out/'core_stacks.cdl'
    guarded_cases.write_layout(stacks, path)
    source.write_text(guarded_cases.spice(stacks))
    # Return the right stack to OUT instead of VDD in the reference alone.
    broken = out/'core_stacks_miswired.cdl'
    stacks['reference']['devices'][-1]['terminals']['S'] = 'OUT'
    broken.write_text(guarded_cases.spice(stacks))
    for installed in (early_kit, kit):
        version = '_'.join(map(str, release.kit_version(installed/'tech')))
        raw = compare(out, 'core_symmetry_'+version, path, source, stacks['name'], installed)
        assert re.search(rb'^Netlists match with \d+ symmetries\.$', raw, re.M), version
        assert b'Final result: Circuits match uniquely.\n' in raw, version
        counts['core_symmetry_matches'] += 1
        compare(out, 'core_miswired_'+version, path, broken, stacks['name'], installed, 1)
        counts['mismatches'] += 1


def run(out):
    out = out.resolve()
    kit = ROOT/'build/pdk'
    for name in ('python', 'klayout', 'netgen'):
        if not os.access(executable(name), os.X_OK):
            raise FileNotFoundError('Missing pinned tool: '+name)
    if not (kit/lvs.ROUTED_IO_SETUP).is_file():
        raise FileNotFoundError('Install the selected routed IO kit with make pdk')
    assert lvs.routed_io_enabled(kit), 'Installed kit does not support routed IO LVS'

    script = """\
from pathlib import Path
import sys
out, kit, root = map(Path, sys.argv[1:])
sys.path[:0] = [str(kit), str(root)]
import generators.pcells
from checks.lvs.io_routed.check import installed_fixtures
print(installed_fixtures(out, kit))
"""
    result = subprocess.run([sys.executable, '-IB', '-c', script, str(out), str(kit), str(ROOT)],
                            capture_output=True, text=True)
    (out/'placement.log').write_text(result.stdout + '\n' + result.stderr)
    assert result.returncode == 0, 'Installed PCell placement failed'
    counts = Counter(sampled_units=int(result.stdout))
    for frame in (0, 1, 4, 5):
        path = out/f'pcell_{frame}.gds'
        compare(out, path.stem, path, path.with_suffix('.cdl'), 'TOP', kit, ordered=True)
        counts['pcell_matches'] += 1
    for device in fixtures.DEVICES:
        path = out/f'{device}_parallel.gds'
        compare(out, path.stem, path, path.with_suffix('.cdl'), 'TOP', kit, ordered=True)
        counts['pcell_matches'] += 1
        compare(out, path.stem+'_removed', path, path.with_suffix('.removed.cdl'), 'TOP', kit, 1, ordered=False)
        counts['mismatches'] += 1
    source = out/'nfet_thkox_parallel.cdl'
    for name, diagnostic in [
            ('orphan_marker', r'^MOS_CAUSE IO_INVALID_MARKER_CLASS$'),
            ('upper_metal', r'^ValueError: UNSUPPORTED_ROUTED_IO_LAYER_OR_SHAPE$'),
            ('truncated', r'^RuntimeError: .*end[ -]of[ -]file'),
            ('overlapping_wells', r'^MOS_CAUSE IO_SHARED_WELL$')]:
        compare(out, name, out/(name+'.gds'), source, 'TOP', kit, 2, native_diagnostic=diagnostic)
        counts['layout_refusals'] += 1
    hand_drawn(out, kit, counts)
    finger_control(out, kit, counts)
    release_cases(out, kit, counts)
    tools = validate_manifest()['tools']
    return dict(counts=dict(counts, cross_release_matches=3, cross_release_refusals=2),
                tool_versions={name: tools[name]['version'] for name in ('klayout', 'netgen')})


if __name__ == '__main__':
    raise SystemExit(main('lvs/io_routed', run))
