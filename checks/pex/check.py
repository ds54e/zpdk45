# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run all analytic coupons and the bounded SPICE writer with pinned tools."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from copy import deepcopy
import json
import os
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
from checks.common import CheckFailure, command, job_budget, main, write_json
from checks.pex.expectations import assess
from generators.klayout import release
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from generators.pex.extract import application_version
from examples.analog.layout import build as layouts
from examples.analog.sim.netlist import NAMES


def marker_refusal_errors(result, layout, design, output):
    expected = (f'Extraction failed: Layout input {layout} with design {design}: '
                'PEX_UNSUPPORTED_THICK_OXIDE_IO_MASK: thkox')
    diagnostics = [line for line in result.stderr.splitlines() if line.strip()]
    errors = []
    if result.returncode != 2:
        errors.append(f'Expected CLI exit 2, got {result.returncode}')
    if diagnostics[-1:] != [expected]:
        errors.append('Final stderr diagnostic did not match the named thkox mask refusal')
    if os.path.lexists(output):
        errors.append('CLI left an output directory entry')
    return errors


def write_marked_inverters(source, flat_path, child_path):
    import klayout.db as db

    marker = Inputs(ROOT).rectangle('thkox', (0, 0, 100, 100))
    drawing = db.LayerInfo(marker.layer, marker.datatype)
    box = db.Box(marker.x1, marker.y1, marker.x2, marker.y2)
    child_name = 'THKOX_MARKER'

    def read(path):
        layout = db.Layout()
        layout.read(str(path))
        return layout

    def other_shapes(layout, cell):
        marker_index = layout.find_layer(drawing)
        return {str(layout.get_info(index)): sorted(map(str, cell.shapes(index).each()))
                for index in layout.layer_indexes()
                if index != marker_index and not cell.shapes(index).is_empty()}

    original = read(source)
    inverter_shapes = other_shapes(original, original.cell('INV'))
    options = db.SaveLayoutOptions()
    options.gds2_write_timestamps = False
    regions = []
    for path, in_child in ((flat_path, False), (child_path, True)):
        layout = original.dup()
        top = layout.cell('INV')
        marked = top
        if in_child:
            marked = layout.create_cell(child_name)
            top.insert(db.CellInstArray(marked.cell_index(), db.Trans()))
        marked.shapes(layout.layer(drawing)).insert(box)
        layout.write(str(path), options)

        saved = read(path)
        if saved.dbu != original.dbu or [cell.name for cell in saved.top_cells()] != ['INV']:
            raise AssertionError(f'{path.name}: changed the inverter DBU or sole top cell')
        top = saved.cell('INV')
        if other_shapes(saved, top) != inverter_shapes:
            raise AssertionError(f'{path.name}: changed the inverter masks, labels or pins')
        index = saved.find_layer(drawing)
        counts = {cell.name: cell.shapes(index).size() if index is not None else 0
                  for cell in saved.each_cell()}
        expected = {'INV': 0, child_name: 1} if in_child else {'INV': 1}
        if counts != expected:
            raise AssertionError(f'{path.name}: marker counts {counts}, expected {expected}')
        marked = saved.cell(child_name) if in_child else top
        shape, = marked.shapes(index).each()
        if not shape.is_box() or shape.box != box:
            raise AssertionError(f'{path.name}: changed the drawing marker box')
        if in_child:
            instances = list(top.each_inst())
            if (other_shapes(saved, marked) or len(instances) != 1
                    or instances[0].cell.name != child_name or instances[0].is_regular_array()
                    or instances[0].cplx_trans != db.ICplxTrans()):
                raise AssertionError(f'{path.name}: expected one marker-only child at identity placement')
        regions.append(db.Region(top.begin_shapes_rec(index)).flatten())

    flat_region, child_region = regions
    if not (flat_region ^ child_region).is_empty():
        raise AssertionError(f'{child_path.name}: placed marker region differs from the flat control')


def repeatability_errors(result, budget):
    if not isinstance(result, dict):
        return ['Section store repeatability measurements are missing']
    counts = (1, 2, 6)
    expected = [(jobs, state) for jobs in counts if jobs <= budget for state in ('cold', 'warm')]
    rows = result.get('rows', [])
    skipped = [dict(jobs=jobs, reason='exceeds the allocated process budget')
               for jobs in counts if jobs > budget]
    errors = []
    if (result.get('process_budget') != budget or result.get('skipped') != skipped
            or [(row['jobs'], row['state']) for row in rows] != expected):
        errors.append('Section store repeatability process counts differ from the allocated budget')
    for row in rows:
        label = f"{row['jobs']} processes, {row['state']} store"
        if row['identical_bytes'] is not True or row['different_netlists']:
            errors.append(f"Extended netlist bytes differ at {label}: {row['different_netlists']}")
        if row['section_solves'] != (6 if row['state'] == 'cold' else 0):
            errors.append(f'Unexpected section solve count at {label}')
    keys = result.get('cold_keys', [])
    faults = result.get('fault_controls', [])
    if len(set(keys)) != 6 or [fault['key'] for fault in faults] != keys:
        errors.append('Cold section byte-comparison control inventory differs')
    for fault in faults:
        if (fault['relative_change'] != 1e-10 or fault['section_solves'] != 0
                or fault['different_netlists'] != ['inv']):
            errors.append(f"Byte comparison missed the warm inverter matrix fault for {fault['key']}")
    return errors


def run(work):
    work = Path(work).resolve()
    version = command([executable('klayout'), '-b', '-v'], work/'version.log')
    versions = {'klayout': application_version(version.stdout.strip())}
    # Unique output folders ensure controls cannot inherit stale successes.
    folder = Path(tempfile.mkdtemp(prefix='run-', dir=work))
    for name in NAMES:
        layouts.write_gds(layouts.build(layouts.load(name)), folder/(name+'.gds'))
    store = os.environ.get('ZPDK45_CHECK_SECTION_STORE',str(folder/'sections'))
    runner = folder/'run.py'
    runner.write_text('import sys\nsys.path.insert(0, '+repr(str(ROOT))+')\n'
                      'from checks.pex.native import run\nrun('+repr(str(folder))+', '+repr(store)+')\n')
    # The complete PEX check took 104.156 s, including the native batch and CLI calls.
    command([executable('klayout'), '-b', '-r', runner], folder/'native.log', timeout=1700)
    result = json.loads((folder/'native.json').read_text())
    write_json(work/'measurements.json', result)
    coupons = json.loads((ROOT/'generators/pex/coupons.json').read_text())['coupons']
    expected = json.loads((ROOT/'checks/pex/expected.json').read_text())
    errors, families = assess(coupons, result['coupons'], expected)
    errors.extend(repeatability_errors(result.get('section_store_repeatability'), job_budget()))
    control_names = {'sheet_resistance_plus_10_percent', 'one_square_removed',
                     'sheet_resistance_plus_10_percent_metal3',
                     'removed_via_cut', 'half_overlap_shield', 'writer_removed_cut',
                     'writer_missing_label', 'writer_unknown_layer', 'writer_sheet_resistance'}
    if set(result['negative_controls']) != control_names:
        errors.append('Negative-control inventory differs')
    if [row['name'] for row in result['circuits']] != list(NAMES):
        errors.append('Writer circuit inventory differs')
    regressions = result['native_regressions']
    if regressions != dict(run=5, failures=0, errors=0, ok=True):
        errors.append('Native API regressions failed or inventory differs')
    for name in ('sheet_resistance_plus_10_percent', 'sheet_resistance_plus_10_percent_metal3'):
        observation = result['negative_controls'][name]['observation']
        changed = [observation if row['id'] == observation['id'] else row for row in result['coupons']]
        control_errors, _ = assess(coupons, changed, expected)
        if observation['id']+': recorded measurement changed' not in control_errors:
            errors.append(name + ': mutation did not trip the recorded-measurement check')
    changed = deepcopy(result['coupons'])
    observation = result['negative_controls']['one_square_removed']['observation']
    changed = [observation if row['id'] == observation['id'] else row for row in changed]
    control_errors, _ = assess(coupons, changed, expected)
    if not any('outcome changed' in error for error in control_errors):
        errors.append('One-square removal did not trip the expected-outcome check')
    for name, control in result['negative_controls'].items():
        if not control['detected']:
            errors.append(name + ': deliberate fault was not detected')
    cli_cases = 0
    repeatability = []
    # The positive and refusal CLI calls all fit within the 104.156 s PEX check.
    for name in NAMES:
        path = folder/(name+'.cli.spice')
        extracted = command([sys.executable,
                 ROOT/'tools/zpdk45_pex.py', '--layout', folder/(name+'.gds'),
                 '--design', ROOT/'examples/analog/design'/(name+'.json'), '--output', path,
                 '--section-store', store],
                folder/(name+'.cli.log'), timeout=950)
        identical = path.read_bytes() == (folder/(name+'.spice')).read_bytes()
        report = json.loads(extracted.stderr)
        read_store = (report.get('section_store') == dict(status='used')
                      and report['section_solves'] == 0)
        if not identical:
            errors.append(name + ': CLI netlist differs')
        if not read_store:
            errors.append(name + ': CLI did not reuse the solved sections')
        repeatability.append(dict(name=name, read_section_store=read_store,
                                  section_solves=report['section_solves'], identical_bytes=identical))
        cli_cases += 1
    result['extended_netlist_repeatability'] = repeatability
    write_json(work/'measurements.json', result)
    protected = folder/'protected.spice'
    protected.write_text('existing output\n')
    fault_env = {k:v for k,v in os.environ.items() if k != 'ZPDK45_PEX_SECTION_STORE'}
    refused = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_pex.py'),
        '--layout', str(folder/'writer_unknown_layer.gds'),
        '--design', str(ROOT/'examples/analog/design/inv.json'), '--output', str(protected)],
        capture_output=True, text=True, timeout=950, env=fault_env)
    (folder/'cli-refusal.log').write_text(refused.stdout+'\n'+refused.stderr)
    if (refused.returncode != 2 or protected.read_text() != 'existing output\n'
            or 'writer_unknown_layer.gds' not in refused.stderr
            or 'unknown GDS layer/purpose' not in refused.stderr):
        errors.append('Invalid CLI input was accepted or overwrote the output')
    cli_cases += 1
    fresh_parent = folder/'failed-output'/'nested'
    refused = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_pex.py'),
        '--layout', str(folder/'writer_unknown_layer.gds'),
        '--design', str(ROOT/'examples/analog/design/inv.json'),
        '--output', str(fresh_parent/'out.spice')], capture_output=True, text=True, timeout=950, env=fault_env)
    (folder/'cli-new-output-refusal.log').write_text(refused.stdout+'\n'+refused.stderr)
    if refused.returncode != 2 or (folder/'failed-output').exists():
        errors.append('Failed CLI extraction left output directories or accepted invalid input')
    cli_cases += 1
    if release.includes('devices/thkox'):
        flat_layout = folder/'inv-marked.gds'
        child_layout = folder/'inv-marked-child.gds'
        design = layouts.DESIGNS/'inv.json'
        write_marked_inverters(folder/'inv.gds', flat_layout, child_layout)
        for layout, log in ((flat_layout, 'cli-marked-inverter-refusal.log'),
                            (child_layout, 'cli-marked-inverter-child-refusal.log')):
            output = folder/(layout.stem+'.cli.spice')
            refused = subprocess.run([sys.executable, str(ROOT/'tools/zpdk45_pex.py'),
                '--layout', str(layout), '--design', str(design), '--output', str(output)],
                capture_output=True, text=True, timeout=950, env=fault_env)
            (folder/log).write_text(f'exit {refused.returncode}\n{refused.stdout}\n{refused.stderr}')
            case_errors = marker_refusal_errors(refused, layout, design, output)
            errors.extend(f'{layout.name}: {error}' for error in case_errors)
            if not case_errors:
                cli_cases += 1
    else:
        print('Skipping inv-marked.gds and inv-marked-child.gds (devices/thkox not selected)')
    counts = dict(coupons_run=sum(v['run'] for v in families.values()),
                  passing=sum(v['passing'] for v in families.values()),
                  known_failures=sum(v['known_failures'] for v in families.values()),
                  not_evaluable=sum(v['not_evaluable'] for v in families.values()),
                  native_regressions=regressions['run'],
                  negative_controls=len(result['negative_controls']), cli_cases=cli_cases)
    write_json(work/'families.json', families)
    if errors:
        raise CheckFailure(errors, counts, versions)
    return dict(counts=counts, tool_versions=versions, limits=[
        'Extraction matches the recorded values and outcomes, including eleven wire errors of one extra square (2% for these test wires).',
        'SPICE writer coverage is metal1, metal2 and via1 on the flat analog examples. Wire capacitance includes poly shielding, lateral, fringe and field-region substrate terms; results are predictive.'])


if __name__ == '__main__':
    raise SystemExit(main('pex', run))
