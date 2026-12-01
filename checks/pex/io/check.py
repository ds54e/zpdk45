# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify thick-oxide wiring through the public saved-layout extractor."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import ROOT, main
from checks.pex.io import fixtures, oracle, simulation
from generators.klayout import lvs
from generators.klayout.manifest import executable, validate_manifest
from generators.pcells.tapvia import Inputs
from generators.pex import corners, layout_rc, thkox
from tools import zpdk45_lvs, zpdk45_pex


CLI = ROOT/'tools/zpdk45_pex.py'
KIT = ROOT/'build/pdk'
CORNERS = ('typ', 'low', 'high')


def environment(kit):
    return dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name, QT_QPA_PLATFORM='offscreen')


def command(args, log, kit):
    result = subprocess.run(args, capture_output=True, text=True, env=environment(kit))
    log.write_text(result.stdout + result.stderr)
    return result


def extraction_args(case, output, corner, store):
    return ['--layout', str(case.gds), '--cell', 'TOP', '--netlist', str(case.schematic),
            '--output', str(output), '--rc-corner', corner, '--section-store', str(store)]


def lvs_evidence(case, kit, work):
    report = work/f'{case.gds.stem}.rpt'
    result = command([sys.executable, str(ROOT/'tools/zpdk45_lvs.py'), '--layout', str(case.gds),
                      '--routed-netlist', str(case.schematic), '--cell', 'TOP', '--report', str(report)],
                     report.with_suffix('.lvs.log'), kit)
    if result.returncode != 0 or not report.is_file():
        raise ValueError(f'IO_PEX_LVS: fixture failed routed LVS ({case.gds.stem})')
    evidence = thkox.LvsEvidence('TOP', thkox.digest(case.gds), thkox.digest(case.schematic),
                                 thkox.digest(report))
    return report, evidence


def verify_extraction(case, output, selector, kit, store, schematic, report, evidence, dbu):
    result = command([sys.executable, str(CLI), *extraction_args(case, output, selector, store)],
                     output.with_suffix('.pex.log'), kit)
    if result.returncode != 0 or result.stdout.strip() or not output.is_file():
        raise ValueError(f'IO_PEX_COMMAND: {output.stem} failed public extraction. See {output.stem}.pex.log')
    deck = oracle.parse_deck(output.read_text(), schematic, selector, kit)
    verdict = evidence.require_match(case.gds, case.schematic, report, 'TOP', len(case.units))
    witness = oracle.report_for(result.stderr, deck, selector, schematic, dbu, asdict(evidence), verdict)
    return deck, witness


def expect_failure(call, diagnostic):
    try:
        call()
    except ValueError as exc:
        if diagnostic not in str(exc):
            raise AssertionError(f'expected {diagnostic}, observed {exc}') from exc
    else:
        raise AssertionError(f'negative control accepted, expected {diagnostic}')


def mutate_gds(source, target, mutate):
    from klayout import db

    layout = db.Layout()
    layout.read(str(source))
    mutate(db, layout, layout.top_cell())
    fixtures.save(db, layout, target)
    return target


def refusal(case, kit, work, store, name, diagnostic, selector='typ', invoke=None):
    output = work/f'{name}-refused.spice'
    log = work/f'{name}.log'
    args = extraction_args(case, output, selector, store)
    if invoke is None:
        invoke = lambda: command([sys.executable, str(CLI), *args], log, kit)
    else:
        native = invoke
        invoke = lambda: native(args, log)
    for prior in (None, b'existing extracted netlist\n'):
        if prior is not None:
            output.write_bytes(prior)
        result = invoke()
        if result.returncode != 2 or diagnostic not in result.stderr:
            raise AssertionError(f'{name}: expected exit 2 and {diagnostic}, see {log.name}')
        if prior is None:
            assert not os.path.lexists(output), f'{name}: refusal left a new output'
        else:
            assert output.read_bytes() == prior, f'{name}: refusal replaced the previous output'


def mask_controls(case, kit, work, store, prior_report, prior_evidence):
    inputs = Inputs(kit)
    width_dbu = int(inputs.rule('METAL1.1'))

    def remove_lead(db, layout, top):
        shapes = top.shapes(fixtures.layer(layout, inputs, 'metal1'))
        lead, = (shape for shape in shapes.each()
                 if (shape.box.width(), shape.box.height()) == (width_dbu, 20 * width_dbu))
        lead.delete()

    def extend_junction(db, layout, top):
        active = top.shapes(fixtures.layer(layout, inputs, 'active'))
        # The measured nMOS is at the origin, on the low-x side of the coupon.
        body = max((shape for shape in active.each() if shape.box.left == 0),
                   key=lambda shape: shape.box.width())
        box = body.box
        body.box = db.Box(box.left, box.bottom, box.right + int(inputs.grid), box.top)

    def drop_unit(db, layout, top):
        midpoint = top.bbox().center().x
        for name in ('active', 'poly', 'contact', 'nwell', 'nimplant', 'pimplant', 'thkox'):
            shapes = top.shapes(fixtures.layer(layout, inputs, name))
            for shape in list(shapes.each()):
                if shape.box.center().x > midpoint:
                    shape.delete()

    gds = mutate_gds(case.gds, work/'open-landing.gds', remove_lead)
    refusal(replace(case, gds=gds), kit, work, store, 'open-landing', 'IO_PEX_LVS')

    gds = mutate_gds(case.gds, work/'incompatible-junction.gds', extend_junction)
    changed = replace(case, gds=gds)
    lvs_evidence(changed, kit, work)
    refusal(changed, kit, work, store, 'junction', 'IO_PEX_JUNCTION_GEOMETRY')

    gds = mutate_gds(case.gds, work/'missing-unit.gds', drop_unit)
    refusal(replace(case, gds=gds), kit, work, store, 'missing-unit', 'IO_PEX_LVS')
    refusal(case, kit, work, store, 'unknown-corner', 'unknown wire corner', selector='unknown')

    def inject_stale(gds, reference, report, cell, selected, app, *, timeout):
        shutil.copyfile(prior_report, report)
        return prior_evidence

    def invoke_stale(args, log):
        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, environment(kit)),
              patch.object(thkox, 'compare_lvs', side_effect=inject_stale),
              redirect_stderr(err), redirect_stdout(out)):
            code = zpdk45_pex.main(args)
        result = subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())
        log.write_text(result.stdout + result.stderr)
        return result

    refusal(case, kit, work, store, 'stale-lvs', 'IO_PEX_STALE_LVS', invoke=invoke_stale)
    return 5


def core_markers(kit, work):
    from checks.pex.check import write_marked_inverters, marker_refusal_errors
    from examples.analog.layout import build as layouts

    unmarked = work/'core.gds'
    top, child = work/'marked-top.gds', work/'marked-child.gds'
    layouts.write_gds(layouts.build(layouts.load('inv')), unmarked)
    write_marked_inverters(unmarked, top, child)
    design = ROOT/'examples/analog/design/inv.json'
    for gds in (top, child):
        output = gds.with_suffix('.spice')
        args = [sys.executable, str(CLI), '--layout', str(gds), '--design', str(design), '--output', str(output)]
        result = command(args, gds.with_suffix('.log'), kit)
        assert not marker_refusal_errors(result, gds, design, output)
        output.write_bytes(b'existing extracted netlist\n')
        result = command(args, gds.with_suffix('.protected.log'), kit)
        assert result.returncode == 2 and 'PEX_UNSUPPORTED_THICK_OXIDE_IO_MASK' in result.stderr
        assert output.read_bytes() == b'existing extracted netlist\n'
    return 2


def edit_card(deck, name, update):
    lines = deck.text.splitlines()
    index, = (i for i, line in enumerate(lines) if line.startswith(name + ' '))
    lines[index] = ' '.join(update(lines[index].split()))
    return '\n'.join(lines) + '\n'


def deck_controls(work, bank, bank_ref, decks, schematics, compare, kit):
    separate = next(device for device in bank_ref.reference['devices']
                    if device['terminals']['S'] != device['terminals']['B'])

    def swap(fields):
        fields[3], fields[4] = fields[4], fields[3]
        return fields

    changed = edit_card(bank, separate['name'], swap)
    (work/'swapped-source-body.spice').write_text(changed)
    expect_failure(lambda: oracle.parse_deck(changed, bank_ref, 'typ', kit), 'IO_PEX_TOPOLOGY')

    short, long = decks[20]['typ'], decks[70]['typ']
    via_edge = compare(short, long, 'typ')['via1'][0]['element']
    opened = '\n'.join(line for line in short.text.splitlines() if not line.startswith(via_edge + ' ')) + '\n'
    (work/'opened-written-landing.spice').write_text(opened)
    expect_failure(lambda: oracle.parse_deck(opened, schematics[20], 'typ', kit), 'IO_PEX_TOPOLOGY')

    cap_name, = (line.split()[0] for line in long.text.splitlines() if line.startswith('C')
                 and tuple(sorted(line.split()[1:3])) == oracle.CAP_PAIR)
    scaled = edit_card(long, cap_name, lambda fields: [*fields[:3], str(10 * float(fields[3]))])
    (work/'scaled-wire-c.spice').write_text(scaled)
    damaged = oracle.parse_deck(scaled, schematics[70], 'typ', kit)
    expect_failure(lambda: compare(short, damaged, 'typ'), 'IO_PEX_WIRE_C')

    wrong = edit_card(short, fixtures.MEASURED, lambda row: [*row[:5], 'pfet_thkox_x', *row[6:]])
    (work/'wrong-wrapper.spice').write_text(wrong)
    expect_failure(lambda: oracle.parse_deck(wrong, schematics[20], 'typ', kit), 'IO_PEX_TOPOLOGY')
    return 4


def simulation_controls(values, bias, geometry):
    out_of_slice = values.copy()
    out_of_slice[2] += 1e-6
    expect_failure(lambda: simulation.verify_point(out_of_slice, bias, geometry), 'IO_PEX_DC')
    exchanged = values.copy()
    fields = simulation.bench.GEOMETRY
    area, perimeter = (6 + fields.index(key) for key in ('ad', 'pd'))
    exchanged[area], exchanged[perimeter] = exchanged[perimeter], exchanged[area]
    expect_failure(lambda: simulation.verify_point(exchanged, bias, geometry), 'IO_PEX_DC_GEOMETRY')
    return 2


def measure(work, kit, executable_ngspice):
    inputs = Inputs(kit)
    cases = fixtures.fixtures(work, kit)
    wire = fixtures.wire_only_pair(work, kit)
    store = Path(os.environ.get('ZPDK45_CHECK_SECTION_STORE', work/'sections'))
    schematics, evidence, decks, reports = {}, {}, {}, {}
    for name, case in cases.items():
        schematic = thkox.read_reference(case.schematic.read_text(), 'TOP', kit)
        assert schematic.pins == case.pins
        expected = {u.name: (u.device, dict(W=u.width, L=u.length, NF=1, M=1),
                             dict(zip(thkox.TERMINALS, u.nets, strict=True))) for u in case.units}
        observed = {d['name']: (d['device'], d['parameters'], d['terminals'])
                    for d in schematic.reference['devices']}
        assert observed == expected, 'IO_PEX_TOPOLOGY: saved reference inventory differs'
        schematics[name] = schematic
        evidence[name] = lvs_evidence(case, kit, work)
        decks[name] = {}
        reports[name] = {}
        for corner in ('typ',) if name == 'bank' else CORNERS:
            output = work/f'{case.gds.stem}-{corner}.spice'
            decks[name][corner], reports[name][corner] = verify_extraction(
                case, output, corner, kit, store, schematic, *evidence[name], float(inputs.dbu_nm))

    table = json.loads((kit/'libs.tech/pex/rules.json').read_bytes())
    m1, = (row for row in table['rows'] if row['layer'] == 'metal1')
    via, = (row for row in table['rows'] if row['layer'] == 'via1')
    sheet, cut = m1['sheet_res_ohm_sq']['value'], via['res_per_cut_ohm']['value']
    width = float(inputs.rule('METAL1.1') * inputs.dbu_nm)
    geometry = {n: oracle.wire_capacitances(path, cases[n].gds, n, kit, store) for n, path in wire.items()}

    def compare(short, long, selector):
        corner = corners.load_corner(selector, kit_root=kit)
        multiplier = float(corner.interconnect_c_multiplier)
        return oracle.compare_extensions(short, long, geometry[20][0] * multiplier,
                                         geometry[70][0] * multiplier, sheet, cut, corner, width)

    extensions = {corner: compare(decks[20][corner], decks[70][corner], corner) for corner in CORNERS}
    for corner, extension in extensions.items():
        for n, via_row in zip(fixtures.LENGTHS, extension['via1'], strict=True):
            element = oracle.verify_via_ports(decks[n][corner], reports[n][corner], geometry[n][1])
            assert via_row['element'] == element, 'IO_PEX_VIA: measured R belongs to a different branch'
    dc = work/'dc'
    dc.mkdir()
    op, values, bias, junctions = simulation.run(executable_ngspice, dc, cases[20].gds, decks[20]['typ'],
                                                 schematics[20], kit)
    controls = deck_controls(work, decks['bank']['typ'], schematics['bank'], decks, schematics, compare, kit)
    controls += simulation_controls(values, bias, junctions)
    controls += mask_controls(cases[20], kit, work, store, *evidence[70])
    controls += core_markers(kit, work)
    return dict(counts={'saved layouts': len(cases), 'sampled units': len(cases['bank'].units),
                        'wire corners': len(CORNERS), 'DC operating points': 1, 'negative controls': controls},
                measurements=dict(extensions=extensions, operating_point=op))


def run(work):
    kit = KIT
    tools = (*validate_manifest()['tools'], 'ngspice')
    for name in tools:
        if not os.access(executable(name), os.X_OK):
            raise FileNotFoundError('missing pinned tool: ' + name)
    required = (thkox.LIBRARY, thkox.MODULE, lvs.ROUTED_IO_SETUP, corners.INSTALLED, *layout_rc.READERS)
    if not all((kit/path).is_file() for path in required):
        raise FileNotFoundError('missing installed IO extraction inputs, run make pdk')
    pin = next(r['version'] for r in json.loads((ROOT/'env/tools.lock.json').read_bytes())['inputs']
               if r['name'] == 'ngspice')
    ngspice = executable('ngspice')
    version = subprocess.check_output([ngspice, '--version'], text=True)
    if not re.search(r'\bngspice-' + re.escape(pin) + r'\b', version):
        raise RuntimeError('pinned ngspice is required')
    work = Path(tempfile.mkdtemp(prefix='run-', dir=work))
    try:
        result = measure(work, kit, ngspice)
    except (ValueError, KeyError, TypeError, IndexError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise AssertionError(str(exc)) from exc
    versions = validate_manifest()['tools']
    return {**result, 'tool_versions': dict(ngspice=pin, **{name: versions[name]['version']
                                                          for name in ('klayout', 'netgen')})}


if __name__ == '__main__':
    raise SystemExit(main('pex/io', run))
