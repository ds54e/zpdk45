# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Qualify the installed regulator schematic and mask."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from env.python_requirement import require_python
require_python()

from collections import Counter
from dataclasses import replace
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

from checks.common import CheckFailure, ROOT, main, single_thread_env
from checks.examples.ldo import measure
from env.lock import load_lock
from examples.analog import schematic
from examples.analog.layout.build import write_gds
from examples.analog.ldo import bench, generate, layout
from examples.analog.sim import netlist
from generators.klayout import generate as drc_deck, netlist_ref, release
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from models.mc import generate as mc_generate
from models.passive import generate as passive_generate
from tools.zpdk45_drc import report_complete, report_counts
from tools.zpdk45_lvs import extracted_spice

EXAMPLE = Path('examples/analog/ldo')
SPEC = Path('checks/examples/ldo/spec.json')
LIBRARIES = Path('libs.tech/ngspice')
TOP = 'LDO'
CHECK = 'examples/ldo/views'
RELEASE = (1, 4)
SELECTOR = re.compile(r"""(?i)\.lib\s+(?:"([^"]+)"|'([^']+)'|(\S+))\s+(\S+)""")


def verified_netlist(text, design, kit, corner=None):
    """Validate one guarded MOS subcircuit and return its bench-ready cards."""
    definitions, cards = netlist_ref.subcircuits(text, kit, kit=kit)
    if list(definitions) != [TOP.lower()]:
        raise ValueError('expected one LDO subcircuit')
    name, pins, devices = definitions[TOP.lower()]
    if name != TOP or pins != design['pins']:
        raise ValueError('netlist ordered ports differ from the LDO design')
    libraries = []
    for card in cards:
        match = SELECTOR.fullmatch(card)
        if not match:
            raise ValueError('unexpected external card in LDO netlist')
        quoted, single_quoted, bare, section = match.groups()
        libraries.append((Path(quoted or single_quoted or bare), section))
    expected_libs = ([(kit/LIBRARIES/name, section)
                      for name, section in schematic.selectors(corner)] if corner else [])
    if sorted(libraries) != sorted(expected_libs):
        raise ValueError('LDO library selections differ from the selected kit and corner')
    wrappers = netlist_ref.guarded_contracts(kit)
    for words in devices:
        if (len(words) < 6 or not words[0].upper().startswith('XM') or
                words[5].lower() not in wrappers or
                wrappers[words[5].lower()]['name'] not in generate.CORE_MOS or
                {word.partition('=')[0].upper() for word in words[6:]} != {'W', 'L', 'NF', 'M'}):
            raise ValueError('expected a guarded core MOS instance with W, L, NF and M')
    circuit = '\n'.join(['.subckt '+' '.join([name, *pins]),
                         *(' '.join(words) for words in devices), '.ends '+name, ''])
    actual, _ = netlist_ref.parse(circuit, TOP, kit, kit=kit)
    expected = netlist.specification(design)
    if (actual['devices'] != expected['devices'] or
            sorted(actual['expected_nets']) != sorted(expected['expected_nets'])):
        raise ValueError('netlist devices, terminal roles or parameters differ from the LDO design')
    return circuit


def invoke(command, directory, label, env):
    process = subprocess.run(command, cwd=directory, env=env, capture_output=True, text=True)
    (directory/(label+'.log')).write_text(process.stdout+'\n'+process.stderr)
    return process


def kit_environment(kit, work):
    env = dict(os.environ, HOME=str(work), TMPDIR=str(work), PDK_ROOT=str(kit.parent),
               PDK=kit.name, LC_ALL='C', OMP_NUM_THREADS='1', QT_QPA_PLATFORM='offscreen',
               PYTHONDONTWRITEBYTECODE='1')
    env.pop('DISPLAY', None)
    return env


def native_version(work, env, version):
    proc = invoke([executable('xschem'), '--version', '--no_rcload'], work, 'xschem-version', env)
    if proc.returncode not in (0, 1) or f'XSCHEM V{version}' not in proc.stdout.splitlines():
        raise RuntimeError(f'Expected pinned Xschem {version}; see xschem-version.log')


def netlist_schematic(kit, corner, work, env):
    directory = work/corner
    directory.mkdir()
    source = kit/EXAMPLE/'schematic'
    proc = invoke([executable('xschem'), '--rcfile', source/'xschemrc',
                   '-r', '-n', '-s', '-q', '-x', '-o', directory, source/corner/'LDO.sch'],
                  directory, 'xschem', env)
    path = directory/'LDO.spice'
    if proc.returncode or list(directory.glob('*.spice')) != [path]:
        raise RuntimeError(f'Xschem could not netlist {corner}; see {corner}/xschem.log')
    return path


def simulate(circuit, kit, case, work):
    try:
        return measure.run_case(circuit, TOP, view='schematic', corner=case['corner'],
                                temperature_c=case['temperature_c'], library_dir=kit/LIBRARIES,
                                spec_path=kit/SPEC, build=work)
    except ValueError as exc:
        raise ValueError(str(exc).replace(f'{work.resolve()}/', '')) from exc


def qualification(kit, work, env, design, spec, counts, measurements):
    guarded = (kit/EXAMPLE/'netlist/ldo.spice').read_text()
    verified_netlist(guarded, design, kit)
    expected = netlist.specification(design)
    if (kit/EXAMPLE/'netlist/ldo.json').read_text() != netlist_ref.dumps(expected)+'\n':
        raise ValueError('installed independent LVS reference differs from the design')
    native, errors = {}, []
    for condition in spec['cases']:
        corner = condition['corner']
        path = netlist_schematic(kit, corner, work, env)
        circuit = verified_netlist(path.read_text(), design, kit, corner)
        run = simulate(circuit, kit, condition, work)
        if (run.case.corner != corner or run.case.temperature_c != condition['temperature_c'] or
                run.case.view != 'schematic' or run.case.routed_rc is not None or corner in native):
            raise ValueError('unexpected or duplicate LDO schematic case')
        native[corner] = path, circuit
        measurements['schematic'][corner] = dict(
            temperature_c=run.case.temperature_c, **run.score.measured,
            failed_checks=list(run.score.failed_checks),
            wall_seconds={f'{a.kind}/{a.load_a:g}' if a.load_a is not None else a.kind: t
                          for a, t in run.wall_seconds.items()})
        errors.extend(f'{corner}/{condition["temperature_c"]}/{fault}' for fault in run.score.failed_checks)
        counts['schematic_cases'] += 1
        counts['schematic_analyses'] += len(run.wall_seconds)
    if len(native) != len(spec['cases']):
        raise ValueError('incomplete LDO schematic case inventory')
    if counts['schematic_analyses'] != 21:
        raise ValueError(f"expected 21 scored LDO schematic analyses, got {counts['schematic_analyses']}")
    return native, errors


def _expected_library(name, selected_release):
    if selected_release >= (6, 0):
        if name == 'zpdk45_mc.lib':
            return mc_generate.render(root=ROOT, kit_version=selected_release).encode('ascii')
        if name == 'zpdk45_passive.lib':
            return passive_generate.render(root=ROOT, kit_version=selected_release).encode('ascii')
    return (ROOT/'models/lib'/name).read_bytes()


def relocate(source, work):
    selected_release = release.kit_version()
    marker = source/'tech/kit.json'
    error = 'select and install kit 1.4 or later with make pdk'
    try:
        metadata = release.read(marker) if marker.is_file() else None
    except (OSError, ValueError) as exc:
        raise ValueError(error) from exc
    if (selected_release < RELEASE or not isinstance(metadata, dict)
            or metadata.get('version') != '.'.join(map(str, selected_release))):
        raise ValueError(error)
    if 'components' in metadata or 'selectable_versions' in metadata:
        try:
            release.selectable_versions(metadata)
        except ValueError as exc:
            raise ValueError(error) from exc
    owners = release.checkout_ownership()
    required = owners.required_installed(selected_release, source=str(EXAMPLE/'bench.py'))
    required.update(owners.required_installed(selected_release, source=str(EXAMPLE/'generate.py')))
    kit = shutil.copytree(source, work/'relocated-kit')
    for name in sorted(required):
        if not (kit/name).is_file():
            raise ValueError(f'selected kit is missing {name}')
    for path in (SPEC, EXAMPLE/'bench.py', EXAMPLE/'design.json',
                 Path('checks/examples/ldo/measure.py')):
        if (kit/path).read_bytes() != (release.installed_text(path.as_posix(), selected_release).encode() if path.suffix == '.py' else (ROOT/path).read_bytes()):
            raise ValueError(f'installed LDO input differs from the checkout: {path}')
    spec = bench.load_spec(kit/SPEC)
    for condition in spec['cases']:
        for name, _ in schematic.selectors(condition['corner']):
            if (kit/LIBRARIES/name).read_bytes() != _expected_library(name, selected_release):
                raise ValueError(f'installed model library differs from the selected kit: {name}')
    return kit, spec


def check_relocated_bench(kit, circuit, work, env):
    """Exercise the installed bench and scorer with their own default paths."""
    program = """
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from checks.examples.ldo import measure

case, = (row for row in measure.bench.load_spec()['cases'] if row['corner'] == 'tt')
run = measure.run_case(Path(sys.argv[1]).read_text(), sys.argv[2], view='schematic',
                       corner=case['corner'], temperature_c=case['temperature_c'],
                       build=Path(sys.argv[3]))
if run.score.failed_checks:
    sys.exit(str(run.score.failed_checks))
"""
    path = work/'relocated-tt.spice'
    path.write_text(circuit)
    proc = subprocess.run([sys.executable, '-I', '-B', '-c', program, path, TOP, work],
                          cwd=kit, env=single_thread_env(env), capture_output=True, text=True)
    (work/'relocated-bench.log').write_text(proc.stdout+'\n'+proc.stderr)
    if proc.returncode:
        raise RuntimeError('installed bench could not qualify its own kit; see relocated-bench.log')


def check_mask(path, design, root):
    """Reopen the saved mask and verify its top and the pin/label attachments."""
    import klayout.db as db

    inputs = Inputs(root)
    database = db.Layout()
    database.read(str(path))
    tops = database.top_cells()
    if len(tops) != 1 or tops[0].name != TOP or database.cells() != 1:
        raise ValueError('expected a single flat LDO mask top')
    if database.dbu != float(inputs.dbu_nm)/1000:
        raise ValueError('LDO mask database unit differs from the selected kit')
    cell, = tops
    layer = inputs.layers['metal2']

    def read_text(purpose):
        index = database.find_layer(layer['gds_layer'], layer['purposes'][purpose])
        if index is None:
            raise ValueError(f'LDO mask has no M2 {purpose} layer')
        actual = {}
        for shape in cell.shapes(index).each():
            if not shape.is_text():
                raise ValueError(f'LDO mask has non-text on M2 {purpose}')
            text = shape.text
            if (text.string in actual or text.x % inputs.grid or text.y % inputs.grid):
                raise ValueError(f'LDO mask has duplicate or off-grid M2 {purpose}')
            actual[text.string] = text.trans.disp
        return actual

    pins, labels = read_text('pin'), read_text('label')
    if (pins.keys() != set(design['pins']) or labels.keys() != set(design['nets']) or
            any(labels[pin] != point for pin, point in pins.items())):
        raise ValueError('LDO mask pins or net labels differ from the design')
    drawing = database.find_layer(layer['gds_layer'], layer['purposes']['drawing'])
    if drawing is None:
        raise ValueError('LDO mask has no M2 drawing layer')
    boxes = [shape.box for shape in cell.shapes(drawing).each() if shape.is_box()]
    if not all(any(box.contains(point) for box in boxes) for point in labels.values()):
        raise ValueError('LDO mask label is off its M2 conductor')
    return design['pins']


def public_check(tool, gds, report, args, env):
    command = [sys.executable, ROOT/f'tools/zpdk45_{tool}.py',
               '--layout', gds, '--report', report, *args]
    start = time.monotonic()
    proc = invoke(command, report.parent, report.stem+'-'+tool, env)
    seconds = time.monotonic()-start
    if proc.returncode not in (0, 1) or not report.is_file() or not report.stat().st_size:
        raise RuntimeError(f'{tool.upper()} input/tool error; see {report.stem}-{tool}.log')
    return proc.returncode, seconds


def check_drc(kit, gds, report, env):
    code, seconds = public_check('drc', gds, report, ['--top', TOP], env)
    tech = drc_deck.load_tech(kit/'tech')
    deck = kit/'libs.tech/klayout/drc/zpdk45.drc'
    markers, warnings = report_counts(report, tech)
    report_complete(report, deck, tech)
    root = ET.parse(report).getroot()
    if ([node.text for node in root.findall('top-cell')] != [TOP] or
            any(item.findtext('cell') != TOP for item in root.findall('./items/item'))):
        raise ValueError('DRC report does not cover the LDO mask top')
    violations = {k: v for k, v in markers.items() if k not in warnings}
    density = {k: v for k, v in markers.items() if k in warnings}
    if code != int(bool(violations)) or not density.keys() <= {'PRJ.DENSITY.1', 'PRJ.DENSITY.2'}:
        raise ValueError('DRC report and exit status disagree or report non-density warnings')
    return dict(violations_by_rule=violations, density_by_rule=density, wall_seconds=seconds)


def drawn_devices(reference):
    """Use the same interchangeable diffusion terminals as MOS LVS."""
    return Counter((d['device'], tuple(sorted(d['parameters'].items())),
                    tuple(sorted((d['terminals']['D'], d['terminals']['S']))),
                    d['terminals']['G'], d['terminals']['B']) for d in reference['devices'])


def check_lvs(kit, gds, report, source, design, env):
    code, seconds = public_check('lvs', gds, report,
                                 ['--netlist', source, '--cell', TOP], env)
    spice = extracted_spice(report, TOP)
    body = spice[spice.index('.subckt '):]
    extracted, _ = netlist_ref.parse(body, TOP, kit, kit=kit)
    (report.with_suffix('.extracted.spice')).write_text(body)
    wanted = netlist.specification(design)
    def dimensions(spec):
        return Counter((d['device'], tuple(sorted(d['parameters'].items())))
                       for d in spec['devices'])

    same_sizes = dimensions(extracted) == dimensions(wanted)
    same_connections = (sorted(extracted['expected_nets']) == sorted(wanted['expected_nets']) and
                        drawn_devices(extracted) == drawn_devices(wanted))
    return dict(match=code == 0, dimensions_match=same_sizes, connectivity_match=same_connections,
                device_classes=dict(Counter(device['device'] for device in extracted['devices'])),
                wall_seconds=seconds)


def pass_gate_off(circuit, design):
    """Tie the single pass transistor's gate to VIN in the simulated netlist."""
    device, = (d for d in design['devices']
               if d['device'] == 'pfet_core' and d['terminals']['D'] == 'VOUT'
               and d['terminals']['S'] == 'VIN')
    lines = circuit.splitlines(keepends=True)
    index, = (i for i, line in enumerate(lines) if line.split()[:1] == ['X'+device['name']])
    words = lines[index].split()
    if words[1:5] != [device['terminals'][role] for role in 'DGSB']:
        raise ValueError('pass-gate control did not find the declared terminal roles')
    words[2] = 'VIN'
    lines[index] = ' '.join(words)+'\n'
    return ''.join(lines)


def cut_output(geometry):
    """Open the output by removing its via cuts, leaving the device intact."""
    cuts = set(geometry.output_cuts)
    return replace(geometry, rectangles=tuple(rect for rect in geometry.rectangles if rect not in cuts))


def reduce_output_spacing(geometry, root):
    """Extend the pass drain metal toward its source to one grid below M1 spacing."""
    inputs = Inputs(root)
    edge = geometry.pass_source.y2 + int(inputs.rule('METAL1.2') - inputs.grid)
    drain = geometry.pass_drain
    if edge >= drain.y1:
        raise ValueError('pass terminals have no space for the M1 spacing control')
    spur = replace(drain, y1=edge)
    return replace(geometry, rectangles=geometry.rectangles+(spur,))


def controls(kit, work, env, spec, design, geometry, source, circuit, counts, measurements):
    case, = (condition for condition in spec['cases'] if condition['corner'] == 'tt')
    off = simulate(pass_gate_off(circuit, design), kit, case, work)
    full_load = spec['dropout']['load_a']
    dc = off.score.measured['dc']
    output = dc['vout_v'][dc['load_a'].index(full_load)]
    reference = spec['interface']['vref_v']
    if ('dc_accuracy' not in off.score.failed_checks or
            not all(reference - v > spec['dc']['accuracy_v'] for v in output)):
        raise AssertionError('pass-gate control did not fail full-load DC regulation after a completed solve')
    measurements['pass_gate_off'] = dict(load_a=full_load, vin_v=dc['vin_v'], vout_v=output,
                                         failed_checks=list(off.score.failed_checks),
                                         wall_seconds=sum(off.wall_seconds.values()))
    counts['negative_controls'] += 1

    spacing = work/'m1-spacing.gds'
    write_gds(reduce_output_spacing(geometry, kit), spacing, kit)
    drc = check_drc(kit, spacing, work/'m1-spacing.lyrdb', env)
    if set(drc['violations_by_rule']) != {'METAL1.2'}:
        raise AssertionError('M1 spacing control did not produce the expected METAL1.2 violation')
    measurements['m1_spacing'] = drc
    counts['negative_controls'] += 1

    opened = work/'output-open.gds'
    write_gds(cut_output(geometry), opened, kit)
    lvs = check_lvs(kit, opened, work/'output-open.lvsdb', source, design, env)
    if lvs['match'] or not lvs['dimensions_match'] or lvs['connectivity_match']:
        raise AssertionError('output cut did not produce an LVS connectivity mismatch with unchanged devices')
    measurements['output_open'] = lvs
    counts['negative_controls'] += 1


def run(work):
    tools = ('xschem', 'ngspice', 'klayout')
    for name in tools:
        path = Path(executable(name))
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RuntimeError(f'pinned {name} is not executable')
    work = Path(tempfile.mkdtemp(prefix='run-', dir=work)).resolve()
    kit, spec = relocate(ROOT/'build/pdk', work)
    design = generate.load_design(kit/EXAMPLE/'design.json', spec, kit)
    env = kit_environment(kit, work)
    versions = {pin['name']: pin['version'] for pin in load_lock() if pin['name'] in tools}
    counts = dict(schematic_cases=0, schematic_analyses=0, mask_ports=0,
                  drc_violations=0, density_warnings=0, layout_devices=0, negative_controls=0)
    measurements = dict(release='.'.join(map(str, release.kit_version(kit/'tech'))), schematic={})
    native_version(work, env, versions['xschem'])
    native, errors = qualification(kit, work, env, design, spec, counts, measurements)
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    source, circuit = native['tt']
    check_relocated_bench(kit, circuit, work, env)

    geometry = layout.build(design, kit)
    gds = kit/EXAMPLE/'layout/ldo.gds'
    regenerated = work/'regenerated.gds'
    write_gds(geometry, regenerated, kit)
    if regenerated.read_bytes() != gds.read_bytes():
        raise ValueError('installed GDS differs from the deterministic regulator layout')
    layout.write_placements(geometry, work/'placements.json')
    ports = check_mask(gds, design, kit)
    counts['mask_ports'] = len(ports)

    drc = check_drc(kit, gds, work/'ldo.lyrdb', env)
    lvs = check_lvs(kit, gds, work/'ldo.lvsdb', source, design, env)
    measurements.update(mask_ports=ports, drc=drc, lvs=lvs)
    counts.update(drc_violations=sum(drc['violations_by_rule'].values()),
                  density_warnings=sum(drc['density_by_rule'].values()),
                  layout_devices=sum(lvs['device_classes'].values()))
    if counts['drc_violations']:
        errors.append('LDO mask has DRC violations')
    if not (lvs['match'] and lvs['dimensions_match'] and lvs['connectivity_match']):
        errors.append('LDO mask does not exactly match the native schematic')
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)

    try:
        controls(kit, work, env, spec, design, geometry, source, circuit, counts, measurements)
    except AssertionError as exc:
        raise CheckFailure([str(exc)], counts, versions, measurements=measurements) from exc
    return dict(counts=counts, tool_versions=versions, measurements=measurements)


if __name__ == '__main__':
    raise SystemExit(main(CHECK, run))
