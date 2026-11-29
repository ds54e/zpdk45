# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Gate class diagnostics from the generated LVS deck in native KLayout."""
import os
from pathlib import Path
import re
import subprocess
import time

from generators.klayout import release
from checks.common import write_json
from checks.lvs.fixtures import write_layout
from generators.klayout import lvs
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs
from tools.zpdk45_lvs import prepare_reference


def layouts(out):
    inputs = Inputs()
    grid = int(inputs.grid)
    circuit = 'GATE_DIAGNOSTIC'
    full = (-30, -30, 30, 30)
    partial = (-30, -30, 0, 30)
    common = {'active': (-50, -20, 50, 20), 'poly': (-10, -40, 10, 40),
              'vtg': full, 'metal1': (70, 0, 90, 20)}
    second_well = dict(nwell=full, pwell=partial, pimplant=full)
    cases = [
        ('outside_well', dict(nwell=partial), 'GATE_OUTSIDE_WELL'),
        ('both_implants_outside_well', dict(pimplant=full, nimplant=full), 'GATE_OUTSIDE_WELL'),
        ('full_second_well', dict(nwell=full, pwell=full, pimplant=full), 'AMBIGUOUS_WELL'),
        ('partial_second_well', dict(second_well, nimplant=partial), 'AMBIGUOUS_WELL'),
        ('second_well_without_vtg', dict(second_well, vtg=None), 'AMBIGUOUS_WELL'),
        ('second_well_with_vth', dict(second_well, vth=full), 'AMBIGUOUS_WELL'),
        ('second_well_with_thkox', dict(second_well, thkox=full), 'AMBIGUOUS_WELL'),
        ('nonrectangular_second_well', second_well, 'NONRECTANGULAR_GATE'),
        ('both_implants', dict(nwell=full, pimplant=full, nimplant=partial), 'BOTH_IMPLANTS'),
        ('partial_nimplant', dict(nwell=full, nimplant=partial), 'UNSUPPORTED_GATE_CLASS'),
        ('partial_pimplant', dict(nwell=full, pimplant=partial), 'MISSING_IMPLANT'),
        ('no_implant', dict(nwell=full), 'MISSING_IMPLANT'),
    ]
    if not release.includes('devices/thkox'):
        cases = [case for case in cases if 'thkox' not in case[1]]
    for name, layers, _ in cases:
        shapes = [inputs.rectangle(layer, [coord*grid for coord in box])
                  for layer, box in (common | layers).items() if box is not None]
        if name == 'nonrectangular_second_well':
            # Extend the poly sideways inside active so the gate itself is not rectangular.
            shapes.append(inputs.rectangle('poly', (10*grid, 0, 20*grid, 10*grid)))
        write_layout(dict(name=circuit, shapes=shapes, labels=[('metal1', 'P', 80*grid, 10*grid)]),
                     out/(name+'.gds'))
    write_json(out/'reference.json', dict(schema_version=1, circuit=circuit, expected_nets=[['P']]))
    return {name: cause for name, _, cause in cases}


def replace_line(deck, old, new):
    assert deck.count(old+'\n') == 1, f'Expected one generated LVS line {old.strip()}'
    return deck.replace(old+'\n', new+'\n' if new else '')


def run(out, deck, tools):
    start = time.monotonic()
    out.mkdir(exist_ok=True)
    causes = layouts(out)
    native = out/'reference.native'
    prepare_reference(deck.with_name('zpdk45_reference.py'), out/'reference.json', native, tools)

    source = deck.read_text()
    devices = lvs.device_specification(lvs.load_tech())['devices']
    definition = 'mos_spec = '+lvs.ruby_literal(devices)
    reversed_definition = 'mos_spec = '+lvs.ruby_literal(dict(reversed(list(devices.items()))))
    reversed_deck = out/'reversed_specs.rb'
    reversed_deck.write_text(replace_line(source, definition, reversed_definition))

    # A missing guard leaves the control deck unchanged. The normal cases
    # then expose the missing diagnostic when the native results are compared.
    without_well_guard = out/'without_second_well_guard.rb'
    without_well_guard.write_text(re.sub(
        r'^ +raise "AMBIGUOUS_WELL" if other_wells[^\n]*\n', '', source, flags=re.M))
    without_rectangle_guard = out/'without_rectangle_guard.rb'
    without_rectangle_guard.write_text(re.sub(
        r'^ +raise "NONRECTANGULAR_GATE"[^\n]*\n', '', source, flags=re.M))

    expected = {}
    expected_controls = {}
    cases = []
    for order, script, diagnostics, outcomes in (
        ('normal', deck, causes, expected),
        ('reversed', reversed_deck, causes, expected),
        ('without_second_well_guard', without_well_guard, {
            'partial_second_well': 'BOTH_IMPLANTS',
            'second_well_without_vtg': 'MISSING_VTG',
            'second_well_with_vth': 'UNSUPPORTED_VTH',
            **({'second_well_with_thkox': 'UNSUPPORTED_THKOX'} if 'second_well_with_thkox' in causes else {}),
        }, expected_controls),
        ('without_rectangle_guard', without_rectangle_guard, {
            'nonrectangular_second_well': 'AMBIGUOUS_WELL',
        }, expected_controls),
    ):
        for name, cause in diagnostics.items():
            identity = order+'/'+name
            report = out/(order+'-'+name+'.lvsdb')
            report.unlink(missing_ok=True)
            cases.append([identity, str(script), str(out/(name+'.gds')), str(report)])
            outcomes[identity] = cause

    # Load the same generated deck entry point for each layout in one process.
    runner = out/'matrix.rb'
    runner.write_text(f'$reference_native = {lvs.ruby_literal(str(native))}\n'
                      f'{lvs.ruby_literal(cases)}.each do |identity, script, input, report|\n' + r'''
  $input, $report = input, report
  begin
    load script
    cause = "ACCEPTED"
  rescue => error
    cause = error.message
  end
  cause = "UNEXPECTED_COMPARISON_REPORT" if File.exist?(report)
  puts "GATE_DIAGNOSTIC #{identity} #{cause}"
end
''' + 'load '+lvs.ruby_literal(str(Path(__file__).with_name('local_lookup.rb')))+'\n')
    # The native gate diagnostic fixture batch took 2.895 s.
    result = subprocess.run([executable('klayout'), '-b', '-r', str(runner)], capture_output=True,
                            text=True, env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}, timeout=60)
    (out/'native.log').write_text(result.stdout+'\n'+result.stderr)
    assert result.returncode == 0, 'Native gate diagnostic run failed'
    observed = re.findall(r'^GATE_DIAGNOSTIC (\S+) (.*)$', result.stdout, re.M)
    assert observed[:len(expected)] == list(expected.items()), f'Wrong gate diagnostics: {observed}'
    assert observed[len(expected):] == list(expected_controls.items()), (
        f'Wrong gate diagnostic control outcomes: {observed[len(expected):]}')
    assert all(cause != expected['normal/'+identity.split('/')[1]]
               for identity, cause in expected_controls.items()), 'Guard removal did not change the diagnostic'
    seconds = round(time.monotonic()-start, 3)
    write_json(out/'details.json', dict(expected=expected, observed=dict(observed),
                                      control_expected=expected_controls, wall_seconds=seconds))
    return dict(gate_diagnostics=len(expected), gate_diagnostic_controls=len(expected_controls),
                gate_diagnostic_seconds=seconds)
