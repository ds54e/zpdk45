# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Render ZPDK45 user pages and reference tables for the selected kit."""
import argparse
import json
from pathlib import Path
import re
import tomllib

from generators.digital import library
from generators.digital.liberty.config import CORNERS, truth_table
from generators.digital.liberty.parse import parse
from generators.digital.flow.kit_select import uses_euler, EULER_ONLY_CELLS
from generators.digital.stdcells.euler_v2 import source_cell
from generators.digital.platform.choices import SYNTH_DONT_USE, TAP_MASTER
from generators.digital.stdcells.generate import ALL_NAMES, FILLERS, topology
from generators.digital.stdcells.install import LIBRARY, VERILOG_VIEW
from generators.digital.stdcells.verilog import expression
from generators.io.cells import Diode, SPECS, build as build_io
from generators.io.frame import CORE_METAL, PAD_METAL, RAIL_METAL, SUPPLIES, Frame
from generators.io.logic import LOGIC_PORTS, Mos
from generators.io.views import LIBRARY as IO_LIBRARY, direction as io_direction
from generators.klayout.generate import rule_release
from generators.klayout.release import Projection, device_contracts
from generators.pcells.tapvia import Inputs
from generators.symbols import generate as symbols
from models.fit.config import TEMPERATURES as FIT_TEMPERATURES
from models.fit.limits import (
    loaded_ac_guidance, loaded_bias_ranges, loaded_dc_conditions, loaded_range_scope,
    selected_loaded_ac_range, selected_loaded_range, selected_thkox_layout, thkox_layout_scope,
)
from models.passive.generate import REFERENCE_C
from models.passive.varactor import TEMPERATURES as VARACTOR_TEMPERATURES

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = 'docs/guide/reference'
IO_MEASUREMENTS = 'docs/guide/io-measurements.md'
TEMPLATE_DIRECTORY = Path('docs/guide/templates')
USER_PAGES = (
    'README.md', 'docs/roadmap.md', 'docs/release-notes.md', 'docs/guide/README.md',
    'docs/guide/versions.md', 'docs/guide/io-ring.md', 'docs/guide/spiral-inductor.md',
    'docs/guide/thick-oxide.md', 'docs/guide/analog-flow.md',
    'docs/guide/corners-and-monte-carlo.md', 'docs/guide/own-layout.md',
)
RELEASE_15_REFERENCE = re.compile(r'(?<![\w.])v?1\.5(?![\w]|\.\d)|release-notes\.md#15', re.I)
RELEASE_16_REFERENCE = re.compile(
    r'(?<![\w.])(?:v1\.6\.0|v?1\.6)(?![\w]|\.\d)'
    r'|release-notes\.md#16|(?<![\w./-])#16(?![\w-]|\.\w)',
    re.I,
)
RELEASE_17_REFERENCE = re.compile(
    r'(?<![\w.])(?:v1\.7\.0|v?1\.7)(?![\w]|\.\d)'
    r'|release-notes\.md#17|(?<![\w./-])#17(?![\w-]|\.\w)'
    r'|limits\.md#[\w-]*release-17|converter_closure',
    re.I,
)
RELEASE_20_REFERENCE = re.compile(
    r'(?<![\w.])(?<!Apache-)(?:v2\.0\.0|v?2\.0)(?![\w]|\.\d)'
    r'|release-notes\.md#20|(?<![\w./-])#20(?![\w-]|\.\w)'
    r'|limits\.md#[\w-]+-release-20\b|\bsingle_die_closure\b',
    re.I,
)
RELEASE_21_REFERENCE = re.compile(
    r'(?<![\w.])v?2\.1(?:\.0)?(?![\w]|\.\d)'
    r'|release-notes\.md#21|(?<![\w./-])#21(?![\w-]|\.\w)'
    r'|\bversion-21-typical-corner-temperature-models\b|\bv21_\w+'
    r'|\b(?:pex_correlation_ladder|temp_autofit|temp_qualification_diag)\b',
    re.I,
)
RELEASE_22_REFERENCE = re.compile(
    r'(?<![\w.])v?2\.2(?:\.0)?(?![\w]|\.\d)'
    r'|release-notes\.md#22|(?<![\w./-])#22(?![\w-]|\.\w)'
    r'|\bversion-22-standalone-openrcx-rules-limits\b|\bv22_\w+'
    r'|\b(?:analog_pex_ext|fast_characterization|integrated_closure|mirrored_block_closure|mirrored_flow_ir_em'
    r'|multicell_fast_harness|openrcx_diagmodel|openrcx_rules|sram_tile_invariance|utility_cells)\b',
    re.I,
)
RELEASE_30_REFERENCE = re.compile(
    r'(?<![\w.])v?3\.0(?:\.0)?(?![\w]|\.\d)'
    r'|release-notes\.md#30|(?<![\w./-])#30(?![\w-]|\.\w)|\bv30_\w+'
    r'|\b(?:mc_yield_sensitivity|noise_transient_ir|pex_sparse_schur|pnp_bandgap'
    r'|sram_reduction_equivalence|sram_tiled_compiler)\b',
    re.I,
)
RELEASE_40_REFERENCE = re.compile(
    r'(?<![\w.])v?4\.0(?![\w]|\.\d)|release-notes\.md#40|\bv40\b|\b(?:cap_mom_v40|res_poly_hr)\b',
    re.I,
)
RELEASE_45_REFERENCE = re.compile(
    r'(?<![\w.])v?4\.5(?![\w%]|\.\d)|release-notes\.md#45|limits\.md#release-45|\bv45_\w+',
    re.I,
)
RELEASE_50_REFERENCE = re.compile(
    r'(?<![\w.])v?5\.0(?![\w%]|\.\d)|release-notes\.md#50|limits\.md#release-50|\bv50_\w+',
    re.I,
)
# Each row names the release flag, its reference pattern and the roadmap flag that allows one planned row.
LATER_RELEASES = (
    ('release_15', RELEASE_15_REFERENCE, None, ''), ('release_16', RELEASE_16_REFERENCE, 'release_15_only', '1.6'),
    ('release_17', RELEASE_17_REFERENCE, 'release_15_to_16', '1.7'),
    ('release_20', RELEASE_20_REFERENCE, 'release_15_to_17', '2.0'),
    ('release_21', RELEASE_21_REFERENCE, 'release_15_to_20', '2.1'),
    ('release_22', RELEASE_22_REFERENCE, 'release_15_to_21', '2.2'),
    ('release_30', RELEASE_30_REFERENCE, 'release_15_to_22', '3.0'),
    ('release_40', RELEASE_40_REFERENCE, 'release_30_only', '4.0'),
    ('release_45', RELEASE_45_REFERENCE, None, ''), ('release_50', RELEASE_50_REFERENCE, None, ''),
)
# REUSE-IgnoreStart
SPDX_HEADER = '<!--\nSPDX-FileCopyrightText: 2026 The ZPDK45 contributors\nSPDX-License-Identifier: Apache-2.0\n-->'
# REUSE-IgnoreEnd
GENERATED = '<!-- Generated by python -m docs.guide.generate_reference. -->'
DASH = '—'
SOURCE_ATTRIBUTION = 'Source attribution is in [NOTICE](../../../NOTICE).'

def table(headers, rows):
    def row(values):
        return '| ' + ' | '.join(str(value).replace('|', r'\|') for value in values) + ' |'
    return [row(headers), row(['---'] * len(headers)), *(row(values) for values in rows), '']

def page(title, lines):
    return '\n'.join([SPDX_HEADER, '', f'# {title}', '', GENERATED, '', *lines]).rstrip() + '\n'

def names(items):
    return ', '.join(f'`{item}`' for item in items) or DASH

def display_value(quantity, unit=''):
    value = f"{quantity['value']} {unit}".rstrip()
    if quantity['provenance']['class'] == 'PROJECT_VALUE':
        return value + ' (project value)'
    return value

def device_specs(contract, root, connection=None):
    if contract['name'] != 'via_stack':
        return symbols.resolved_specifications(contract, root, connection)
    # The via stack uses the same bound resolver as the layout generator.
    inputs = Inputs(root)
    return {name: spec if spec['type'] == 'enum' else {
        **spec, **{key: inputs.resolve(spec[key]) for key in ('min', 'max', 'grid')}
    } for name, spec in contract['parameters'].items()}

def device_description(declaration, contract):
    if ('description' not in declaration and 'interface_from' in declaration and 'threshold' in declaration):
        threshold = declaration['threshold']
        family = {'hvt': 'High-threshold', 'svt': 'Standard-Vt'}[threshold]
        description = (f"{family} MOS. It uses the same layout geometry and terminals "
                       f"as `{declaration['interface_from']}`.")
        if threshold == 'hvt':
            description += ' Its threshold magnitude exceeds the core device’s by a project-chosen amount.'
        return description
    return contract['description']

def thkox_placements(name, specs, layout):
    modes = [None] if layout is None else [layout['default'], *layout['options']]
    dimensions = (f"W={specs['W']['min']}, L={specs['L']['values'][0]}, "
                  f"NF={specs['NF']['min']}, M={specs['M']['min']}")
    lines = ['Use the setup and save steps in the [placement guide](../thick-oxide.md#place-a-unit).', '']
    for mode in modes:
        description = 'with the default strap' if mode is None else f'with `body={mode}`'
        body_arg = '' if mode is None else f', body={mode!r}'
        lines.extend([
            f'Place one unit {description}.', '',
            '```python',
            'unit = zpdk45_pcells.create(',
            f'    layout, {name!r}, dict({dimensions}{body_arg})',
            ')',
            '```', '',
        ])
    return lines

def device_page(root, libraries, declarations, loaded, layout, loaded_scope, ac=None):
    sections = [info for library in libraries.values() for info in library.values()]
    subckts = set().union(*(info['subckts'] for info in sections))
    direct = set().union(*(info['models'] for info in sections))
    lines = [
        ('Terminal order and geometry come from [the device definitions](../../../devices/).'
         if {'zpdk45_inductor.lib', 'zpdk45_thkox.lib'} <= libraries.keys() else
         'Terminal order and geometry come from the definitions in `devices/` in the installed kit.'),
        'The ranges below are inclusive. Device size and count bounds are project values.',
        'Use whole numbers for counts and metal indices.', '',
        ('For the core and thick-oxide MOS devices' if 'zpdk45_thkox.lib' in libraries else 'For the core MOS devices')
        + ', drawn width `W` is per finger. In the SPICE',
        'subcircuits `W` is the total over all fingers and `W` and `L` are in metres.',
        'For the passives and varactor, SPICE dimensions are in nm. Varactor width',
        'is per finger in both layout and SPICE.',
        'Use metal indices for both MOM layer parameters in SPICE.', '',
    ]
    if loaded is not None:
        lines += ['## Thick-oxide simulation checks', '', *loaded_scope,
                  'See the [thick-oxide bias limits](../../limits.md#thick-oxide-transistors).', '',
                  *loaded_ac_guidance(ac)]
    for name, contract in symbols.resolve_interfaces(declarations).items():
        lines.extend([f'## {name}', ''])
        if 'bench' in contract:
            bench = contract['bench']
            voltage = bench['source_and_body_V']
            rail = f'the {voltage} V supply' if voltage else 'ground'
            lines.extend([
                f"Thick-oxide {contract['polarity'][0]}MOS. Tie the body to {rail}.",
                'For the unloaded slices, tie the source to the same rail and exclude external drive.',
            ])
            if loaded is not None and name in loaded['devices']:
                lines.extend([*loaded_dc_conditions(loaded, bench),
                              ('Inclusive off-rail source limits are ' if layout is None
                               else 'Inclusive voltage limits relative to the body are ')
                              + ', '.join(loaded_bias_ranges(loaded['devices'][name])) + '.'])
            lines.extend(['The kit provides the guarded model and Xschem symbol. KLayout checks the design rules',
                          'for the thick-oxide marker around IO transistors.', *thkox_layout_scope(layout)])
        elif 'spice_model' in contract:
            lines.append(device_description(declarations[name], contract))
        if 'bench' not in contract and contract.get('width_semantics') == 'per_finger':
            lines.append('Use a separate body tap. `M` multiplies the simulated instance.')
        model = contract.get('spice_model', name)
        devices = [f'`{n}` subcircuit' for n in (model, model+'_x') if n in subckts]
        if model in direct:
            devices.append(f'`{model}` direct model')
        lines.extend(['SPICE provides ' + ' and '.join(devices) + '.' if devices else 'This device is for layout.', ''])
        if name == 'ind_spiral':
            library, = (library for library, sections in libraries.items()
                        if any(model in info['subckts'] for info in sections.values()))
            lines.extend([f'Load a section of `{library}` to simulate this device.', ''])
        role_heading = 'Default role' if 'bench' in contract else 'Role'
        lines.extend(table(('Terminal', role_heading, 'Layer'), (
            (f"`{t['name']}`", t['role'].replace('; connect', '. Connect'),
             t['layer'] if 'layer' in t else (t.get('layer_prefix', '')+f"`{t['layer_parameter']}`"))
            for t in contract['terminals'])))
        connections = [(bottom, top) for bottom, tops in contract.get('connections', {}).items() for top in tops]
        specs = device_specs(contract, root, connections[0] if connections else None)
        rows = []
        for key, spec in specs.items():
            if spec['type'] == 'enum':
                rows.append((f'`{key}`', DASH, names(spec['values']), DASH))
                continue
            varies = contract['parameters'][key].get('min') == {'mom_minimum': True}
            bound = 'See layer pairs below' if varies else str(spec['min'])
            allowed = f"{bound} (max {spec['max']})" if varies else f"{bound} to {spec['max']}"
            if 'values' in spec:
                allowed = ' or '.join(map(str, spec['values']))
            elif 'bench' in contract and spec['min'] == spec['max']:
                allowed = str(spec['min'])
            rows.append((f'`{key}`', contract['parameters'][key].get('unit', spec['unit']).replace('_', ' '),
                         allowed, spec['grid']))
        lines.extend(table(('Parameter', 'Unit', 'Allowed values', 'Grid step'), rows))
        if 'bench' in contract:
            lines.extend(thkox_placements(name, specs, layout))
        if name == 'cap_mom':
            lines.extend(table(('Bottom', 'Top', 'Minimum finger length (nm)'), (
                (f'`{bottom}`', f'`metal{top}`', device_specs(contract, root, (bottom, top))['L']['min'])
                for bottom, top in connections)))
        elif connections:
            lines.extend(table(('Bottom', 'Allowed top layers'), (
                (f'`{b}`', names(f'metal{top}' for top in tops))
                for b, tops in contract['connections'].items())))
    if 'zpdk45_inductor.lib' not in libraries and 'zpdk45_thkox.lib' not in libraries:
        # Existing links from descriptions of the later source devices land on
        # the availability statement when the corresponding tables are absent.
        lines += ['<a name="ind_spiral"></a><a name="nfet_thkox"></a><a name="pfet_thkox"></a>',
                  'For devices available in later releases, see the [kit limits](../../limits.md#thick-oxide-transistors).']
    return page('Devices', lines)

def model_page(libraries, declarations, loaded, layout, loaded_scope, ac=None):
    rows = []
    for library, sections in libraries.items():
        for section, info in sections.items():
            family = info['family']
            # Show only names that are valid device interfaces, excluding the
            # simulator recognition placeholders in mismatch sections.
            interfaces = info['models'] if family == 'M-form' else info['subckts']
            rows.append((f'`{library}`', f'`{section}`', names(sorted(interfaces)),
                         f'`model_selector_{Path(library).stem}_{section}.sym`'))
    spiral = 'zpdk45_inductor.lib' in libraries
    mixed = []
    if all(library in libraries and 'tt' in libraries[library] for library in symbols.MIXED_LIBRARIES):
        model_dir = '' if spiral else 'libs.tech/ngspice/'
        selector_dir = '' if spiral else 'libs.tech/xschem/zpdk45/'
        mixed = [
            f'Use `{selector_dir}{symbols.MIXED_SYMBOL}` with the guarded MOS symbols to place',
            'standard- and high-threshold transistors in the same schematic. It loads',
            'the `tt` sections of ' + ' and '.join(f'`{model_dir}{library}`' for library in symbols.MIXED_LIBRARIES) + '.',
            'Use it as the only transistor selector. The high-threshold pair is',
            'qualified at 27 °C and 1.0 V. See the [inverter example](../hvt-inverter.md).', '',
        ]
    return page('Model libraries and selectors', [
        'The kit is built in `build/pdk` by default.',
        'SPICE libraries are in `$PDK_ROOT/$PDK/libs.tech/ngspice/`.',
        'Select a section with `.lib "path/to/library.lib" section` or use its Xschem',
        'selector symbol.',
        'The selector symbols are in `$PDK_ROOT/$PDK/libs.tech/xschem/zpdk45/`.', '',
        *table(('Library', 'Section', 'Device interfaces', 'Xschem selector'), rows),
        *(['Use the thick-oxide selector with `nfet_thkox.sym` and `pfet_thkox.sym`.',
        'The selector loads guarded models. KLayout checks the design rules for the',
        'thick-oxide marker around IO transistors.', *thkox_layout_scope(layout), '',
        'The only thick-oxide section is `tt`. You can use it alongside any core selector,',
        *(['including the mixed-threshold selector. Core corner and Monte Carlo sections',
           'give no thick-oxide variation. Threshold and drive targets are project values.', '']
          if ac is not None else
          ['including the mixed-threshold selector. Core corner and Monte Carlo runs',
           'leave both thick-oxide devices on their 27 °C nominal models without a',
           'warning. The models use project-chosen threshold and drive targets.',
           'There are no measurements of this pair at 1.8 V.', '']),
        *([*loaded_dc_conditions(loaded, declarations[next(iter(loaded['devices']))]['bench']),
           'The unloaded slices exclude external drive.',
           'The declared voltage intervals are inclusive.', '',
           *table(('Device', 'Source to body', 'Gate to body', 'Drain to body'), (
               (f'`{name}`', *loaded_bias_ranges(bounds)) for name, bounds in loaded['devices'].items())),
           *loaded_scope, ''] if loaded is not None else []),
        *loaded_ac_guidance(ac),
        '[Bias and geometry limits](../../limits.md#thick-oxide-transistors)', '']
          if 'zpdk45_thkox.lib' in libraries else []),
        *(['Use one core transistor selector and, if needed, one passive selector and',
           'one inductor selector per schematic. The varactor has its own library,'] if spiral else
          ['Use one core transistor selector and, if needed, one passive selector.',
           'The varactor has its own library,']),
        'with one section per corner.',
        'When using both the passive library and the varactor in Xschem, add one',
        'library with a selector and include the other with an explicit `.lib` directive.', '',
        *mixed,
        '`tt` is typical. In `ff`, `ss`, `fs` and `sf`, the first letter is for nMOS',
        'and the second is for pMOS. The letters f and s mean fast and slow.',
        'These corners shift threshold voltage. Sections ending in `_mc` add local',
        'mismatch. Direct `nfet_core` and `pfet_core` instances always use the',
        'typical model. Use the `_x` subcircuits for geometry checks or corner runs.', '',
        'See the [core MOS noise spectra and flicker corners](../../mos-noise.md) for typical devices.', '',
        'Set the simulation temperature in °C with `.temp`.',
        f"The typical MOS fit samples {', '.join(map(str, FIT_TEMPERATURES))} °C.",
        f"The varactor temperature samples are {', '.join(map(str, VARACTOR_TEMPERATURES))} °C.",
        f'The poly resistor is referenced to {REFERENCE_C} °C. Passive sections',
        'change the resistor value. The MOM capacitor and diodes use the same model',
        'in each passive section.' + (' All inductor sections use the same coil model.' if spiral else ''),
        'These temperatures and corners describe project',
        'models and checks. See the [model limits](../../limits.md).',
    ])

def rule_conditions(row):
    labels = {'width_gt_nm': 'width > {} nm', 'length_gt_nm': 'parallel run > {} nm',
              'window_nm': 'window {} nm', 'step_nm': 'step {} nm'}
    return ', '.join(labels[key].format(value) for key, value in row.get('conditions', {}).items())

def omitted_rule(item):
    origins = {'tech.py': 'OpenRAM technology file', 'lydrc': 'OpenRAM DRC deck'}
    # The technology data retains implementation locators for provenance.
    item = re.sub(r'(tech\.py|lydrc):\d+(?:-\d+)?(?:, \d+(?:-\d+)?)*', lambda match: origins[match[1]], item)
    if item.startswith('lydrc '):
        title = item.removeprefix('lydrc ')
        if title.endswith(')'):
            item = f"{title[:-1]}, {origins['lydrc']})"
        else:
            item = f"{title} ({origins['lydrc']})"
    return item.replace('; ', ' and ')

def rule_page(data, source_titles, *, extensions=(), oxide=True, ownership=None):
    cited_sources = {r['provenance']['source'] for r in data['rules'] if r['provenance']['class'] == 'SOURCE'}
    origins = {source: source_titles.get(source, source) for source in cited_sources}
    origin_note = SOURCE_ATTRIBUTION
    if cited_sources - source_titles.keys():
        origin_note = '[NOTICE](../../../NOTICE) explains the source identifiers in the Origin column.'
    replacements = {rule['supersedes']: rule['id'] for rule in extensions if 'supersedes' in rule}

    def requirement(rule):
        if rule['id'] in replacements:
            return f"Superseded by `{replacements[rule['id']]}`"
        return rule['kind'].replace('_', ' ') + (' (warning)' if rule.get('severity') == 'warning' else '')

    introduction = [
        'These values come from [the rule definitions](../../../tech/rules.json).',
        'See [technology notes](../../../tech/README.md) and the [model and flow limits](../../limits.md)',
        f'for rule coverage. {origin_note}', '',
        'Design rule checking also applies the [high-threshold marker rules](../../../tech/hvt.json)',
        '(`PRJ.VTH.*`) and the [thick-oxide marker rules](../../../tech/thkox.json) (`PRJ.THKOX.*`).', '',
    ] if oxide else [
        'The installed kit lists the base rules in `tech/rules.json` and the',
        'high-threshold marker rules (`PRJ.VTH.*`) in `tech/hvt.json`.',
        f'See the [model and flow limits](../../limits.md) for coverage. {origin_note}', '',
    ]
    return page('Design rules', [
        *introduction,
        *table(('Rule', 'Layers', 'Relative to', 'Requirement', 'Value', 'Conditions', 'Applies from', 'Origin'),
               ((f"`{r['id']}`", names(r['layers']), names(r.get('relative_to', [])),
                 requirement(r),
                 f"{r['value']} {r['unit']}" if r['value'] is not None else DASH,
                 rule_conditions(r) or DASH, rule_release(r, ownership),
                 origins[r['provenance']['source']] if r['provenance']['class'] == 'SOURCE' else 'project value')
                for r in data['rules'])),
        '## Missing rules', '',
        *table(('Layers', 'Rule'), ((names(r['layers']), r['kind']) for r in data['missing'])),
        '## Rules ZPDK45 leaves out', '',
        *(f"- {omitted_rule(entry['item'])}" for entry in data['not_adopted']),
    ])

def layer_page(data, *, ownership, link_source):
    def role(row):
        description = row['role'].replace(', docs/decisions.md', '').replace(' (docs/decisions.md)', '')
        for suffix in (' (multi-Vt is v1.x)', ' (IO devices are v1.x)'):
            description = description.removesuffix(suffix)
        return description.replace('; ', ', ')

    def applies_from(row):
        tag = ownership.row_release('layers', row)
        if link_source and row.get('release') == 'v1.x':
            return 'v' + tag.removeprefix('v')
        return tag

    return page('GDS layers', [
        f"The GDS database unit is {display_value(data['database_unit_nm'], 'nm')}.",
        ('The mapping comes from the [layer definitions](../../../tech/layers.json).' if link_source else
         'The installed kit lists the layer definitions in `tech/layers.json`.'),
        SOURCE_ATTRIBUTION, '',
        *table(('Datatype', 'Purpose', 'Origin'),
               ((number, d['purpose'], d['provenance']['class'].lower().replace('_', ' '))
                for number, d in data['datatypes'].items())),
        *table(('Layer', 'GDS layer', 'Purpose / datatype', 'Use', 'Applies from', 'Origin'),
               ((f"`{r['name']}`", r['gds_layer'], ', '.join(f'{p} / {n}' for p, n in r['purposes'].items()),
                 role(r), applies_from(r),
                 r['provenance']['class'].lower().replace('_', ' '))
                for r in data['layers'])),
        '## Derived layers', '',
        *table(('Layer', 'Expression'), ((f"`{r['name']}`", f"`{r['expression']}`")
                                         for r in data['derived'])),
        '## Missing layers', '',
        *(f"- {entry['name']}" for entry in data['missing']), '',
        '## Mapping notes', '',
        *(note.removesuffix('; reported to the reviewer.').replace('; ', ', ').rstrip('.') + '.'
          for note in data['notes']),
    ])

def stack_page(data):
    dimensions = ('bottom_nm', 'top_nm', 'thickness_nm', 'eps_r', 'sheet_res_ohm_sq')
    via = ('via_size_nm', 'via_length_nm', 'via_res_ohm')
    return page('Physical stack', [
        'The [stack definitions](../../../tech/stack.json) list layers from bottom to top.',
        data['z_reference'].replace('; gate', '. Gate'),
        'The heights are cumulative. For conductor rows, relative',
        'permittivity describes the dielectric between lines on that layer.',
        SOURCE_ATTRIBUTION, '',
        *table(('Layer', 'Type', 'Bottom (nm)', 'Top (nm)', 'Thickness (nm)', 'Relative permittivity',
                'Sheet resistance (Ω/□)'),
               ((f"`{r['name']}`", r['type'], *(display_value(r[k]) if k in r else DASH for k in dimensions))
                for r in data['rows'])),
        '## Contacts and vias', '',
        *table(('Cut', 'Dielectric', 'Width (nm)', 'Length (nm)', 'Resistance (Ω)'),
               ((f"`{r['via_layer']}`", f"`{r['name']}`", *(display_value(r[k]) for k in via))
                for r in data['rows'] if 'via_layer' in r)),
        f"Via resistivity is {display_value(data['via_resistivity_ohm_nm'], 'Ω·nm')}.", '',
        'ZPDK45 uses the stated resistance for the following exception.', '',
        *table(('Via', 'Stated resistance (Ω)', 'Resistance from the formula (Ω)'),
               ((f"`{r['via_layer']}`", r['stated_ohm'], r['note2_ohm'])
                for r in data['via_resistance_exceptions'])),
        '## Quantities missing from the stack', '',
        *table(('Layer or property', 'Missing quantities'),
               ((f"`{r['name']}`", r['quantities']) for r in data['missing'])),
        '## Field oxide used in extraction', '',
        f"Depth below the silicon surface is {display_value(data['field_oxide_reference']['depth_nm'], 'nm')}.",
        f"Relative permittivity is {display_value(data['field_oxide_reference']['eps_r'])}.",
        data['field_oxide_reference']['region'].replace('; device', '. Device'), '',
        'See the [extraction limits](../../limits.md#parasitic-extraction) for scope.',
    ])

def cell_function(name, inputs, outputs, liberty):
    if name == TAP_MASTER:
        return 'Well and substrate tap'
    if name in FILLERS:
        return 'Row filler'
    if len(outputs) > 1:
        driven = {pin.args[0]: pin.attrs.get('function') for pin in liberty.children('pin')}
        return ', '.join(f'`{output} = {driven[output]}`' for output in outputs)
    if latch := liberty.children('latch'):
        attrs = latch[0].attrs
        return f"`{outputs[0]}` follows `{attrs['data_in']}` while `{attrs['enable']}` is high"
    if ff := liberty.children('ff'):
        attrs = ff[0].attrs
        capture = f"`{outputs[0]} = {attrs['next_state']}` on rising `{attrs['clocked_on']}`"
        if 'clear' in attrs:
            capture += f", with asynchronous clear when `{attrs['clear']}`"
        return capture
    logic = expression(inputs, truth_table(name)).removesuffix(" | 1'b0")
    logic = logic.removeprefix("1'b").replace('~', '!')
    return f'`{outputs[0]} = {logic}`'

def cell_page(root, compact=False):
    """List the cells of the installed library; `compact` selects the 5.0 cells and their timing."""
    timing = library.read(root/('liberty/v50' if compact else 'liberty'))
    cells = {cell.args[0]: cell for cell in parse(timing.path('tt').read_text()).children('cell')}
    if tuple(cells) != (library.EULER_NAMES if compact else ALL_NAMES):
        raise ValueError('Published Liberty cells differ from the cell generator')

    # dfflibmap picks the smallest matching flip-flop for each state function.
    flip_flops = {}
    for name, cell in cells.items():
        if name not in SYNTH_DONT_USE and (ff := cell.children('ff')):
            state = tuple(sorted(ff[0].attrs.items()))
            best = flip_flops.get(state, name)
            flip_flops[state] = min((best, name), key=lambda n: float(cells[n].attrs['area']))

    rows = []
    for name, cell in cells.items():
        pins = source_cell(name).ports if name in EULER_ONLY_CELLS else topology(name)[0]
        directions = {pin.args[0]: pin.attrs['direction'] for pin in cell.children('pin')}
        supplies = {pin.args[0] for pin in cell.children('pg_pin')}
        if set(pins) != directions.keys() | supplies:
            raise ValueError(f'{name}: published pins differ from the cell generator')
        inputs = [pin for pin in pins if directions.get(pin) == 'input']
        outputs = [pin for pin in pins if directions.get(pin) == 'output']
        drive = re.search(r'_X(\d+)$', name) if outputs else None
        # Yosys selects neither the full adder (two outputs) nor the scan flip-flop with reset.
        if name in (*SYNTH_DONT_USE, *EULER_ONLY_CELLS) or (outputs and not inputs):
            mapping = 'Explicit instance'
        elif name in flip_flops.values():
            mapping = 'Flip-flop mapping'
        elif cell.children('ff') or cell.children('latch'):
            mapping = 'Explicit instance'
        else:
            mapping = 'Combinational mapping' if outputs else 'Physical only'
        rows.append((f'`{name}`', cell_function(name, inputs, outputs, cell), names(inputs),
                     names(outputs), cell.attrs['area'], f'X{drive[1]}' if drive else DASH, mapping))

    return page('Standard cells', [
        f'The kit installs {len(rows)} standard cells. See the',
        '[standard-cell limits](../../limits.md#standard-cells-and-technology-lef) for what the views cover.',
        '',
        'Each cell has `VDD` and `VSS` supply pins. The functional Verilog exposes',
        f"them when read with `USE_POWER_PINS` defined. The typical{'' if compact else ' maximum'} Liberty",
        'library gives the cell areas. In the functions below, `!`',
        'means NOT, `&` means AND and `|` means OR'
        + (', and `^` means exclusive OR' if compact else '') + '. Drive labels give the nominal',
        'size within a cell family. A dash in the drive column means the cell has no',
        'drive suffix or no signal output. Use the',
        '[Liberty tables](../../limits.md#liberty-characterization) to compare timing and loads.',
        '',
        'Combinational mapping lists the cells available to ABC, which can choose',
        'among equivalent functions and drive sizes. Flip-flop mapping lists the',
        'cells selected by Yosys for the published flip-flop types. Physical cells',
        'have no signal pins. See [RTL inputs](../own-digital-design.md#write-rtl)',
        'for how the flow handles explicit instances and constants.',
        '',
        *table(('Cell', 'Function', 'Inputs', 'Output', 'Area (µm²)', 'Drive', 'Automatic synthesis'), rows),
        '## View files', '',
        f'Paths below are relative to `build/pdk/libs.ref/{LIBRARY}/` after',
        '[building the kit](../install.md#build-the-kit). Each cell has its own GDS',
        '(layout), LEF (placement and routing abstract) and CDL (transistor netlist).',
        '',
        *table(('Cell', 'GDS', 'LEF', 'CDL'), (
            (f'`{name}`', *(f'`{view}/{name}.{view}`' for view in ('gds', 'lef', 'cdl')))
            for name in cells)),
        f'All cells also appear in `lef/{LIBRARY}.lef`, `cdl/{LIBRARY}.cdl`',
        f'and the functional simulation file `{VERILOG_VIEW}`.',
        'Each of the timing libraries below contains the full cell inventory.',
        *(['One file at each corner serves both early and late timing. See the',
           '[limits of the compact cells](../../limits.md#release-50-compact-standard-cells).'] if compact else []), '',
        *table(('Corner', 'Early timing', 'Late timing'), (
            (f'`{corner}`', *(f'`liberty/{timing.path(corner, view).name}`' for view in ('min', 'max')))
            for corner in CORNERS)),
    ])

def io_measurement_lines(record):
    conditions = record['conditions']
    corners = record['corners']
    typical = corners['tt']
    core_load = conditions['core_load_ff']
    pad_load = conditions['pad_load_pf']
    supply = conditions['vdd_v']
    input_edge = conditions['input_edge_ps']
    drive_current = conditions['drive_current_ua']

    def pair(values, keys, scale=1, precision=3):
        return ' / '.join(f'{values[key]*scale:.{precision}f}' for key in keys)

    def span(values, scale=1, precision=3):
        return f'{min(values)*scale:.{precision}f}–{max(values)*scale:.{precision}f}'

    delay = ('delay_rise_ns', 'delay_fall_ns')
    enable = typical['enable']
    pull = conditions['enable_pull_ohm']/1_000
    resistance = conditions['clamp_source_resistance_ohm']
    # Recover the applied voltage from the pad voltage and resistor drop.
    clamp_below, clamp_above = (typical['clamps']['IO_IN'][side] for side in ('below', 'above'))
    source_low, source_high = (row['pad_v'] + resistance * row['source_a'] for row in (clamp_below, clamp_above))
    clamp_digits = {'IO_IN': (4, 1), 'IO_OUT': (2, 5), 'IO_BIDIR': (2, 3)}
    clamp_rows = []
    for name, clamps in typical['clamps'].items():
        if name not in clamp_digits:
            raise ValueError(f'No clamp current precision for {name}')
        low, high = (clamps[side] for side in ('below', 'above'))
        diode = [row['diode_a']*1e9 for row in (low, high)]
        current_digits, diode_digits = clamp_digits[name]
        clamp_rows.append((f'`{name}`', f"{low['pad_v']:.4f} / {high['pad_v']:.4f}",
                           f"{low['source_a']*1e6:+.{current_digits}f} / {high['source_a']*1e6:+.{current_digits}f}",
                           ' / '.join('<0.00001' if value < 1e-5 else f'{value:.{diode_digits}f}'
                                      for value in diode)))
    other_corners = [data for name, data in corners.items() if name != 'tt']
    other_rx = [values for data in other_corners for values in data['receivers'].values()]
    other_tx = [values for data in other_corners for values in data['drivers'].values()]
    other_leakage = [abs(value) for data in other_corners for value in data['leakage'].values()]
    releases = [values['enable'][key] for values in corners.values()
                for key in ('pull_high_to_low_ns', 'pull_low_to_high_ns')]
    band_low, band_high = conditions['io_in_clamp_tt_current_band_na']
    return [
        '## Signal-pad simulations', '',
        f'These are circuit simulations at {supply:.1f} V and {conditions["temp_c"]} °C with ideal wires',
        f'and the kit’s MOS and `{conditions["passive"]}` diode models. The input edges take',
        f'{input_edge} ps from rail to rail. The largest transient step is {conditions["max_step_ps"]} ps.',
        'Loads, drive currents and pull resistances are project values.', '',
        '### Drivers and receivers at the typical corner', '',
        f'The drivers have {pad_load} pF on `PAD`. The bidirectional driver is enabled',
        f'with {core_load} fF on `Y`. To measure the DC levels, the test puts {drive_current} µA',
        'into the low pad and draws the same current from the high pad.',
        'Delays use the 50% points of the input and output.',
        'Pad edge times use 10% to 90% for rise and 90% to 10% for fall.', '',
        *table(('Driver', 'Low / high (V)', 'Delay from A, rise / fall (ns)', 'Pad edge, rise / fall (ns)'), (
            (f'`{name}`', pair(values, ('vol_v', 'voh_v'), precision=4), pair(values, delay),
             pair(values, ('edge_rise_ns', 'edge_fall_ns')))
            for name, values in typical['drivers'].items())),
        f'The receiver switches at the rising DC pad voltage where `Y` reaches {supply/2:g} V.',
        f'Receiver delays use {core_load} fF on `Y` and the same 50% points. The',
        'bidirectional driver is disabled for both receiver tests.', '',
        *table(('Receiver', 'Switching voltage (V)', 'Delay from PAD, rise / fall (ps)'), (
            (f'`{name}`', f"{values['threshold_v']:.3f}", pair(values, delay, 1_000, 1))
            for name, values in typical['receivers'].items())),
        '### Bidirectional driver enable and release', '',
        f'With `OE` low, an ideal source forces the pad to 0 V or {supply:g} V.',
        'Positive current flows into the pad. The two currents at each rail use',
        '`A` low and high, respectively.', '',
        *table(('Corner', 'Current at VSS (nA)', 'Current at VDD (nA)'), [
            ('Typical', *(pair(typical['leakage'], (f'a0_pad{rail}_a', f'a1_pad{rail}_a'), 1e9, 1)
                          for rail in (0, 1)))]),
        f'With {pad_load} pF on `PAD`, {core_load} fF on `Y` and a {pull:g} kΩ pull',
        'to the opposite rail, enable delay runs from 50% of rising `OE` to 50% of `PAD`.',
        f'The same pull and pad load set the pad’s 50% return time after `OE` falls,',
        f'{span(releases, precision=2)} ns across all the MOS corners.', '',
        'For turn-off, an ideal source holds the pad at VSS with `A` high or',
        f'at VDD with `A` low. With {core_load} fF on `Y` and a {input_edge} ps',
        f'falling `OE` edge, delay runs from 50% of `OE` to {conditions["turn_off_current_fraction"]:.0%}',
        'of the enabled pad current.', '',
        *table(('Delay', 'Typical', 'Range across MOS corners'), (
            (label, f'{enable[key]*scale:.{digits}f} {unit}',
             f'{span([value["enable"][key] for value in corners.values()], scale, digits)} {unit}')
            for label, key, scale, digits, unit in (
                ('Enable high', 'drive_high_ns', 1, 3, 'ns'),
                ('Enable low', 'drive_low_ns', 1, 3, 'ns'),
                ('Turn off pull-up', 'turn_off_pull_up_ns', 1_000, 1, 'ps'),
                ('Turn off pull-down', 'turn_off_pull_down_ns', 1_000, 1, 'ps')))),
        '### Clamp current at the typical corner', '',
        f'An ideal source at {source_low:.1f} V or {source_high:.1f} V drives `PAD` through',
        f'{resistance/1_000:g} kΩ. `IO_OUT` drives toward the nearest rail and the bidirectional',
        'driver is disabled. Positive source current flows into the pad. Diode',
        'current is the forward current of the clamp for the rail being exceeded.', '',
        *table(('Cell', 'Pad voltage below / above (V)', 'Source current below / above (µA)',
                'Diode current below / above (nA)'), clamp_rows),
        f'The `IO_IN` test uses a {band_low}–{band_high} nA project band for each diode.',
        'In disabled `IO_BIDIR`, the pad current beyond the tabulated clamp diode',
        'current flows through the output transistors. That remainder includes any',
        'channel and junction currents together.', '',
        '### Other MOS corners', '',
        f'These ranges use the same voltage, temperature and loads at {names(name for name in corners if name != "tt")}.', '',
        *table(('Measurement', 'Observed values'), [
            ('Receiver switching voltage', f"{span([row['threshold_v'] for row in other_rx])} V"),
            ('Receiver delay', f'{span([row[key] for row in other_rx for key in delay], 1_000, 1)} ps'),
            ('Data-to-pad delay', f'{span([row[key] for row in other_tx for key in delay])} ns'),
            ('Largest disabled pad current magnitude', f'{max(other_leakage)*1e9:.1f} nA'),
        ]),
        'See the [recorded values](../io-measurements.md) and the',
        '[IO limits](../../limits.md#io-signal-pads) for what these simulations cover.',
    ]

def io_purpose(name, pitches, role, plate):
    if plate is None:
        if name == 'IO_CORNER':
            return 'Turns both rails through 90°'
        count = 'one pitch' if pitches == 1 else f'{pitches} pitches'
        return f'Continues both rails across {count}'
    if role == 'POWER':
        if plate not in SUPPLIES:
            return f'Feeds the core pin `{plate}` while both ring rails pass through separately'
        return f'Connects the pad plate to `{plate}`'
    if plate == 'ANA':
        return 'Connects the pad plate directly to the core'
    return {
        'INPUT': 'Buffers `PAD` to `Y`',
        'OUTPUT': 'Drives `PAD` from `A`',
        'INOUT': 'Reads `PAD` on `Y`. Drives `PAD` from `A` when `OE` is high',
    }[role]

def rail_joins(cell):
    rails = [[port.shape for port in pin.ports if port.layer == RAIL_METAL]
             for pin in cell.terminals if pin.name in SUPPLIES]
    edges = (('left', 'x1', 0), ('right', 'x2', cell.width), ('bottom', 'y1', 0), ('top', 'y2', cell.height))
    # A join must expose both rails on the same edge.
    return ' and '.join(edge for edge, coordinate, boundary in edges
                        if all(any(getattr(shape, coordinate) == boundary for shape in rail)
                               for rail in rails))

def io_page(root, measurements, selection=None):
    if selection is None:
        selection = Projection(root/'tech')
    frame = Frame(root)

    def um(value):
        return f'{float(value * frame.inputs.dbu_nm / 1_000):g}'

    rows, view_rows, sizes = [], [], set()
    for name, (pitches, role, plate) in SPECS.items():
        cell = build_io(name, root=root)
        access = {CORE_METAL: [], PAD_METAL: [], RAIL_METAL: []}
        for pin in cell.terminals:
            direction = io_direction(name, pin.name).lower()
            label = f'`{pin.name}`'
            if direction != 'inout':
                label += f' ({direction})'
            for layer in dict.fromkeys(port.layer for port in pin.ports):
                access[layer].append(label)
        rail_ports = ', '.join(access[RAIL_METAL])
        joins = rail_joins(cell)
        if joins:
            rail_ports += f' ({joins} joins)'
        clamp = [f'`{d.kind}` (`{d.anode}` → `{d.cathode}`)' for d in cell.devices if isinstance(d, Diode)]
        rows.append((f'`{name}`', io_purpose(name, pitches, role, plate), f'{um(cell.width)} × {um(cell.height)}',
                     ', '.join(access[CORE_METAL]) or DASH, ', '.join(access[PAD_METAL]) or DASH,
                     rail_ports, ', '.join(clamp) or DASH))
        view_rows.append((f'`{name}`', *(f'`{view}/{name}.{view}`' for view in ('gds', 'lef', 'cdl')),
                          f'`verilog/{name}.v`' if name in LOGIC_PORTS else DASH))
        sizes.update((d.fingers, d.width_nm) for d in cell.devices if isinstance(d, Mos) and d.drain == 'PAD')

    output_sizes = ', '.join(f'{count} fingers, each {width/1_000:.2f} µm wide' for count, width in sorted(sizes))
    return page('IO cells', [
        ('[Supply and analog pad notes](../../../generators/io/README.md) ·'
         if selection.includes('devices/ind_spiral.json') else
         f'Supply and analog pad notes are installed at `libs.ref/{IO_LIBRARY}/README.md`.'),
        '[Signal pad notes](../../../generators/io/README.logic.md) ·',
        '[Build a pad ring](../io-ring.md)', '',
        f'The cells are for a {measurements["conditions"]["vdd_v"]:.1f} V core. The pitch and height are {um(frame.pitch)} µm.',
        f'Each rail is {um(frame.rail_width)} µm wide on {RAIL_METAL}. In the unrotated straight cells,',
        '`VSS` is along the bottom (core edge) and `VDD` is along the top (outer edge).',
        'The unrotated corner goes at the upper left, with VSS inside the turn and',
        'VDD outside. The plate sits toward the outside of the ring.',
        f'The square opening is {um(frame.opening)} µm on a side, with {um(frame.enclosure)} µm',
        f'{PAD_METAL} enclosure and {um(frame.opening_space)} µm minimum opening spacing.',
        'All of these dimensions are project values.', '',
        'The plate and other accesses with the same name belong to one LEF pin.',
        'Diode arrows run from anode to cathode. The clamp diodes have contacted',
        'guard rings. Wells of nMOS and pMOS devices connect to VSS and VDD, respectively.',
        f'Each output transistor has {output_sizes} (project dimensions).', '',
        *table(('Cell', 'Purpose', 'Width × height (µm)', f'Core edge ({CORE_METAL})', f'Plate ({PAD_METAL})',
                'Rail pins (VSS inner, VDD outer)', 'Clamp diodes'), rows),
        '## View files', '',
        f'Paths are relative to `build/pdk/libs.ref/{IO_LIBRARY}/` after [building the kit](../install.md#build-the-kit).',
        'GDS holds the drawn layout, LEF gives the outline and routing access,',
        'and CDL lists the connections and drawn devices.', '',
        *table(('Cell', 'GDS', 'LEF', 'CDL', 'Functional Verilog'), view_rows),
        f'The combined files are `lef/{IO_LIBRARY}.lef`, `cdl/{IO_LIBRARY}.cdl` and',
        f'`verilog/{IO_LIBRARY}.v`. The Verilog describes logic and high impedance.',
        'The library has no Liberty timing view or Verilog power-state behavior.', '',
        *io_measurement_lines(measurements),
    ])

def read_io_measurements(root):
    source = (root/IO_MEASUREMENTS).read_text(encoding='utf-8')
    data = source.split('\n```json\n', 1)[1].split('\n```\n', 1)[0]
    return json.loads(data)

def release_flags(selection):
    """Name every release condition that a template block can test."""
    version = selection.version
    flags = {
        'spiral': selection.includes('devices/ind_spiral.json'), 'oxide': selection.oxide,
        'oxide_before_14': selection.oxide and version < (1, 4), 'release_10': version < (1, 1),
        'release_11': (1, 1) <= version < (1, 2), 'release_12_to_14': (1, 2) <= version < (1, 5),
        'release_15_to_16': (1, 5) <= version < (1, 7), 'release_15_to_17': (1, 5) <= version <= (1, 7),
        'release_15_to_20': (1, 5) <= version < (2, 1), 'release_15_to_21': (1, 5) <= version < (2, 2),
        'release_15_to_22': (1, 5) <= version < (3, 0),
    }
    for number in ('12', '13', '14', '15', '16', '17', '20', '21', '22', '30', '40', '45', '50', '55', '60'):
        flags[f'release_{number}'] = version >= (int(number[0]), int(number[1]))
    for number in ('12', '13', '14', '15', '16', '17', '20', '21', '22', '30', '40', '45', '55'):
        flags[f'release_{number}_only'] = version == (int(number[0]), int(number[1]))
    return flags

def user_pages(root, selection):
    """Render Markdown blocks in order for the selected release."""
    available = release_flags(selection)
    pages = {}
    for name in USER_PAGES:
        path = Path(name)
        template = TEMPLATE_DIRECTORY/path.with_suffix('.toml')
        with (root/template).open('rb') as source:
            blocks = tomllib.load(source).get('blocks')
        if not isinstance(blocks, list):
            raise ValueError(f'{template}: blocks must be a list')
        body = []
        for number, block in enumerate(blocks, 1):
            location = f'{template}: block {number}'
            if not isinstance(block, dict):
                raise ValueError(f'{location}: expected a table')
            unknown = block.keys() - {'text', 'when', 'otherwise'}
            if unknown:
                keys = ', '.join(repr(key) for key in sorted(unknown))
                raise ValueError(f'{location}: unknown key(s) {keys}')
            if not isinstance(block.get('text'), str):
                raise ValueError(f'{location}: text must be a string')
            if 'otherwise' in block:
                if 'when' not in block:
                    raise ValueError(f'{location}: otherwise requires when')
                if not isinstance(block['otherwise'], str):
                    raise ValueError(f'{location}: otherwise must be a string')
            if 'when' in block:
                condition = block['when']
                if not isinstance(condition, str) or condition not in available:
                    raise ValueError(f'{location}: unknown when condition {condition!r}')
                if not available[condition]:
                    body.append(block.get('otherwise', ''))
                    continue
            body.append(block['text'])
        text = ''.join(body)
        for flag, pattern, roadmap_flag, planned in LATER_RELEASES:
            if available[flag]:
                continue
            references = text
            if roadmap_flag and available[roadmap_flag] and name == 'docs/roadmap.md':
                # Earlier roadmaps announce the next release in one planned row.
                references = text.replace(f'\n| {planned} (planned) |', '\n| (planned) |', 1)
            if match := pattern.search(references):
                raise ValueError(f'{path}: later release reference {match[0]!r}')
        pages[path] = SPDX_HEADER + '\n\n' + text
    return pages

def render(root=ROOT, *, io_measurements=None, include_user_pages=False):
    libraries = symbols.discover(root)
    selection = Projection(root/'tech')
    declarations = device_contracts(root)
    loaded = selected_loaded_range(selection, declarations)
    layout = selected_thkox_layout(selection)
    ac = selected_loaded_ac_range(selection, loaded, layout)
    loaded_scope = loaded_range_scope(
        selection.body_modes, ac_selected=ac is not None, fitted_body_note=selection.version >= (5, 5),
    ) if loaded is not None else []
    tech = {name.removesuffix('.json'): value for name, value in selection.data.items()}
    notice = (root/'NOTICE').read_text(encoding='utf-8')
    source_titles = {source: title for title, source in
                     re.findall(r'^([^\n]+) \(sources/([\w-]+)\.json\)$', notice, re.M)}
    if io_measurements is None:
        io_measurements = read_io_measurements(root)
    references = {
        'devices.md': device_page(root, libraries, declarations, loaded, layout, loaded_scope, ac),
        'models.md': model_page(libraries, declarations, loaded, layout, loaded_scope, ac),
        'rules.md': rule_page(tech['rules'], source_titles, extensions=tech['hvt']['rules'],
                              oxide=selection.oxide, ownership=selection.ownership),
        'layers.md': layer_page(tech['layers'], ownership=selection.ownership, link_source=selection.oxide),
        'stack.md': stack_page(tech['stack']),
        'standard-cells.md': cell_page(root, uses_euler(selection.version)),
        'io-cells.md': io_page(root, io_measurements, selection),
    }
    if include_user_pages:
        return {**{Path(DIRECTORY)/name: text for name, text in references.items()}, **user_pages(root, selection)}
    return references


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--io-results', type=Path, help='refresh the measurement record from a passing IO check JSON')
    args = parser.parse_args()
    record = None
    if args.io_results:
        result = json.loads(args.io_results.read_text(encoding='utf-8'))
        if result.get('name') != 'io' or result.get('status') != 'pass':
            parser.error('--io-results requires a passing IO check result')
        data = result['measurements']['logic_pads']
        record = {key: data[key] for key in ('conditions', 'corners')}
    rendered = render(io_measurements=record, include_user_pages=True)
    if record is not None:
        data = page('IO simulation data', [
            'These values come from circuit simulations of the IO cells.',
            'See the [IO cell catalog](reference/io-cells.md) for the test conditions',
            'and summary tables.', '',
            '```json', json.dumps(record, indent=2, allow_nan=False), '```',
        ])
        (ROOT/IO_MEASUREMENTS).write_text(data, encoding='utf-8')
    for filename, contents in rendered.items():
        (ROOT/filename).write_text(contents, encoding='utf-8')
