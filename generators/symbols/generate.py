# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Contract-derived Xschem views; no native Xschem execution.

For W in nm with NF in counts, BSIM total width is W*NF*1e-9 metres.
Other nm-valued parameters become metres via single-quoted expressions *1e-9.
Four serialized backslashes preserve each token delimiter through Xschem's
symbol/attribute decoding in the pinned Xschem.
Counts (including M, the netlist multiplier) pass through unchanged.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
import json
import re
from decimal import Decimal
from generators.klayout import release

ROOT = Path(__file__).resolve().parents[2]
IDENT = re.compile(r'[A-Za-z_][A-Za-z_0-9]*\Z')
SPICE_DECIMAL = re.compile(
    r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?(?:meg|mil|[tgkmunpfa])?',
    re.IGNORECASE | re.ASCII)
SPICE_FIELD = re.compile(r"""(?:[^\s'";]|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')+|['";]""")


def number(value):
    return format(Decimal(str(value)).normalize(), 'f')


def contracts(root=ROOT):
    """Core transistors that also provide a direct-model interface."""
    return [c for c in all_contracts(root).values() if c.get('spice_model') and 'bench' not in c]


def _spice_cards(source):
    """Yield the fields of each logical card, keeping quoted fields intact."""
    card = []
    for line in source:
        line = line.lstrip()
        if line.startswith('*'):
            continue
        continued = line.startswith('+')
        if continued:
            if not card:
                raise ValueError('orphan SPICE continuation')
            line = line[1:]
        words = []
        for field in SPICE_FIELD.finditer(line):
            word = field.group()
            if word == ';' or word.startswith('$'):
                break
            words.append(word)
        if continued:
            card.extend(words)
        elif words:
            if card:
                yield card
            card = words
    if card:
        yield card


def library_interfaces(path):
    """Retain section-level names/interfaces only, never card values."""
    sections = {}
    current = None
    subckt_stack = []
    with Path(path).open() as source:
        for words in _spice_cards(source):
            tag = words[0].lower()
            if tag == '.lib':
                if len(words) == 3:  # .lib <file> <section> is an include.
                    continue
                if (len(words) != 2 or current is not None or words[1] in sections
                        or not IDENT.fullmatch(words[1])):
                    raise ValueError('unsupported or duplicate library section')
                current = words[1]
                sections[current] = {'models': set(), 'subckts': {}}
            elif tag == '.endl':
                if subckt_stack:
                    raise ValueError('unterminated subckt at library section end')
                if (current is None or len(words) > 2
                        or (len(words) == 2 and words[1] != current)):
                    raise ValueError('unmatched library section end')
                current = None
            elif tag == '.ends':
                if (not subckt_stack or len(words) > 2
                        or (len(words) == 2 and words[1].lower() != subckt_stack[-1])):
                    raise ValueError('unmatched subckt end')
                subckt_stack.pop()
            elif tag in ('.model', '.subckt'):
                if current is None or len(words) < 3:
                    raise ValueError('model or subckt outside section')
                token = words[1]
                name = re.sub(r'\.[0-9]+$', '', token) if tag == '.model' else token
                if not IDENT.fullmatch(name):
                    raise ValueError(f'invalid {tag[1:]} name: {token!r}')
                name = name.lower()
                if subckt_stack:
                    # Local cells/models are private to their enclosing wrapper.
                    if tag == '.subckt':
                        subckt_stack.append(name)
                    continue
                if tag == '.model':
                    sections[current]['models'].add(name)
                    continue
                pins, parameters = [], []
                in_parameters = False
                for word in words[2:]:
                    if word.lower() == 'params:' and not in_parameters:
                        in_parameters = True
                        continue
                    if '=' in word:
                        in_parameters = True
                        word, default = word.split('=', 1)
                        if not SPICE_DECIMAL.fullmatch(default):
                            raise ValueError(f'invalid subckt parameter default: {default!r}')
                        parameters.append(word.lower())
                    elif not in_parameters:
                        pins.append(word.lower())
                    else:
                        raise ValueError('unsupported subckt parameter syntax')
                    if not IDENT.fullmatch(word):
                        raise ValueError('invalid subckt identifier')
                subckts = sections[current]['subckts']
                if name in subckts or len(set(parameters)) != len(parameters):
                    raise ValueError('duplicate subckt or parameter')
                subckts[name] = {'pins': pins, 'parameters': parameters}
                subckt_stack.append(name)
    if subckt_stack:
        raise ValueError('unterminated subckt')
    if current is not None or not sections:
        raise ValueError('missing or unterminated library section')
    return sections


def library_names(path):
    """Return public model names only, without subcircuit interfaces."""
    return {name: info['models'] for name, info in library_interfaces(path).items()}


def specifications(contract, root=ROOT):
    rules = {r['id']: r for r in json.loads((Path(root) / 'tech/rules.json').read_text())['rules']}
    result = {}
    for name, original in contract['parameters'].items():
        if not IDENT.fullmatch(name):
            raise ValueError('invalid parameter name')
        spec = dict(original)
        if spec['type'] == 'enum':
            if not spec['values'] or any(not IDENT.fullmatch(v) for v in spec['values']):
                raise ValueError('invalid enum')
        else:
            if spec['type'] not in ('number', 'integer') or spec['unit'] not in ('nm', 'count'):
                raise ValueError('unsupported numeric parameter')
            if 'values' in spec:
                values = [Decimal(str(v)) for v in spec['values']]
                if not values or any(not v.is_finite() for v in values):
                    raise ValueError('invalid discrete dimensions')
                spec.update(values=values, min=min(values), max=max(values))
            for key in ('min', 'max', 'grid'):
                value = spec[key]
                if isinstance(value, dict):
                    rule = rules[value['rule']]
                    if rule['unit'] != 'pm':
                        raise ValueError('unsupported rule unit')
                    value = Decimal(str(rule['value'])) / 1000
                spec[key] = Decimal(str(value))
            if (not all(spec[k].is_finite() for k in ('min', 'max', 'grid'))
                    or spec['grid'] <= 0 or not 0 < spec['min'] <= spec['max']
                    or any(v % spec['grid'] for v in spec.get('values', [spec['min'], spec['max']]))
                    or (spec['type'] == 'integer' and any(
                        spec[k] != spec[k].to_integral_value() for k in ('min', 'max', 'grid')))):
                raise ValueError('invalid range')
        result[name] = spec
    if 'NF' in result and ('W' not in result or result['W']['unit'] != 'nm'
                           or result['NF']['unit'] != 'count'
                           or result['NF']['type'] == 'enum'):
        raise ValueError('NF requires W in nm and NF in counts')
    return result


def unchecked_symbol(contract, root=ROOT, *, include_threshold_family=True):
    for value in [contract['name'], contract['spice_model']] + [t['name'] for t in contract['terminals']]:
        if not IDENT.fullmatch(value):
            raise ValueError('invalid contract identifier')
    specs = specifications(contract, root)
    fmt = '@name @pinlist ' + contract['spice_model']
    defaults = ['name=M1']
    for name, spec in specs.items():
        expression = '@' + name
        if spec['unit'] == 'nm':
            # Preserve one token-terminating backslash after both decoding layers.
            # One or two serialized backslashes truncate W/L in native 3.4.7.
            fingers = r'\\\\*@NF' if name == 'W' and 'NF' in specs else ''
            expression = "'@" + name + fingers + r"\\\\*1e-9'"
        fmt += ' ' + name + '=' + expression
        defaults.append(name + '=' + (spec['values'][0] if spec['type'] == 'enum' else number(spec['min'])))
    lines = ['v {xschem version=3.4.7 file_version=1.2}', 'G {}', 'K {type=primitive']
    if include_threshold_family and 'bench' not in contract:
        lines.append('threshold_family=' + contract.get('threshold', 'core'))
    lines += ['format="' + fmt + '"', 'template="' + ' '.join(defaults) + '"}',
              'V {}', 'S {}', 'E {}']
    height = 20 * (len(contract['terminals']) + 1)
    lines += [f'B 4 0 0 100 {height} {{}}', 'T {@name} 10 -20 0 0 0.2 0.2 {}',
              'T {' + contract['name'] + '} 10 ' + str(height + 10) + ' 0 0 0.2 0.2 {}']
    # Contracts describe electrical roles, not digital directions: all are inout.
    for i, terminal in enumerate(contract['terminals']):
        y = 20 * (i + 1)
        lines += [f'L 4 -20 {y} 0 {y} {{}}',
                  f'B 5 -22.5 {y-2.5} -17.5 {y+2.5} {{name={terminal["name"]} dir=inout}}',
                  f'T {{{terminal["name"]}}} 5 {y-5} 0 0 0.2 0.2 {{}}']
    text = '\n'.join(lines) + '\n'
    text = text.replace('T {' + contract['name'] + '}',
                        'T {' + contract['name'] + ' unchecked}')
    return with_ranges(text, specs)


def with_ranges(text, specs):
    """Expose resolved contract bounds for inspection, not editable limits."""
    fields = []
    for name, spec in specs.items():
        keys = ('values', 'grid') if 'values' in spec else ('min', 'max', 'grid')
        for key in (('values',) if spec['type'] == 'enum' else keys):
            value = ','.join(map(str, spec[key])) if key == 'values' else number(spec[key])
            fields.append('zpdk45_' + name + '_' + key + '=' + value)
    return text.replace('K {type=primitive\n', 'K {type=primitive\n' + '\n'.join(fields) + '\n')


def all_contracts(root=ROOT):
    return resolve_interfaces(release.device_contracts(root))


def resolve_interfaces(devices):
    from generators.pcells.contracts import _core
    return {name: {**_core(name, devices), **doc} if 'interface_from' in doc else doc
            for name, doc in devices.items()}


def metal_indices(contract):
    """The contract enum, rather than a second layer list, defines the mapping."""
    values = contract['parameters']['bottom']['values']
    if any(not re.fullmatch(r'metal[1-9][0-9]*', v) for v in values):
        raise ValueError('bottom must name a metal index')
    result = {v: int(v[5:]) for v in values}
    if len(result) != len(values) or len(set(result.values())) != len(values):
        raise ValueError('bottom mapping is not bijective')
    return result


def resolved_specifications(contract, root=ROOT, connection=None):
    """Resolve passive/reference bounds through the geometry generators, in nm."""
    # Only geometry resolution needs the passive and tap input classes.
    from generators.pcells.passive import DiodeInputs, PassiveInputs
    from generators.pcells.tapvia import Inputs
    cs = all_contracts(root)
    if 'connections' in contract:
        metal_indices(contract)
        bottom = contract['parameters']['bottom']['values'][0]
        top = contract['parameters']['top']['min']
        bottom, top = connection or (bottom, top)
        if top not in contract['connections'].get(bottom, []):
            raise ValueError('illegal default or requested connection')
        inputs = PassiveInputs(root, bottom, int(top))
    else:
        inputs = DiodeInputs(root) if any(
            s.get('max') == {'tap_reach_maximum': True}
            for s in contract['parameters'].values()) else Inputs(root)
    resolved = dict(contract, parameters={})
    for name, original in contract['parameters'].items():
        spec = dict(original)
        if 'reference' in spec:
            ref = spec['reference']
            spec = dict(cs[ref['device']]['parameters'][ref['parameter']])
        if spec['type'] != 'enum':
            for key in ('grid',) if 'values' in spec else ('min', 'max', 'grid'):
                value = inputs.resolve(spec[key])
                spec[key] = Decimal(value.numerator) / Decimal(value.denominator)
            if spec['unit'] == 'metal_index':
                spec['unit'] = 'count'  # same integer/grid validation
        resolved['parameters'][name] = spec
    return specifications(resolved, root)


def check_interface(contract, interface, optional_parameters=()):
    if interface['pins'] != [t['name'].lower() for t in contract['terminals']]:
        raise ValueError('subckt pin order disagrees with contract: ' + contract['name'])
    parameters = set(interface['parameters'])
    optional = set(optional_parameters)
    if (parameters - optional != {n.lower() for n in contract['parameters']}
            or parameters & optional not in (set(), optional)):
        raise ValueError('subckt parameters disagree with contract: ' + contract['name'])


def discover(root=ROOT):
    """Classify from declared names; section lists are never hard-coded."""
    from models.fit.junction_geometry import PARAMETERS
    cs = all_contracts(root)
    mos = [c for c in cs.values() if c.get('spice_model')]
    m_names = {c['spice_model'] for c in mos}
    pairs = {}
    io = [c for c in mos if 'bench' in c]
    for c in mos:
        if 'bench' in c:
            continue
        pairs.setdefault(c.get('threshold', 'svt'), []).append(c)
    # An inherited family must cover the same core polarities as SVT.
    core_models = {c['spice_model'] for c in pairs.get('svt', [])}
    for threshold, pair in pairs.items():
        if threshold == 'svt':
            continue
        parents = [cs[c['interface_from']]['spice_model'] for c in pair]
        if len(parents) != len(core_models) or set(parents) != core_models:
            raise ValueError(f'{threshold} contracts require one variant of each core polarity')
    tech = Path(root) / 'tech'
    owners = release.ownership(tech)
    selected = release.kit_version(tech)
    libraries = {p.name: library_interfaces(p) for p in sorted((Path(root) / 'models/lib').glob('*.lib'))
                 if owners.includes('models/lib/'+p.name, selected)}
    if not libraries:
        raise ValueError('no libraries')
    for library, sections in libraries.items():
        if library == 'zpdk45_thkox.lib':
            if set(sections) != {'tt'}:
                raise ValueError('only nominal thick-oxide models are supported')
            info = sections['tt']
            if ({c['polarity'] for c in io} != {'nmos', 'pmos'} or len(io) != 2 or info['models']
                    or set(info['subckts']) != {wrapper_name(c) for c in io}):
                raise ValueError('expected only the two guarded thick-oxide interfaces')
            for c in io:
                check_interface(c, info['subckts'][wrapper_name(c)])
            info.update(family='guarded IO transistors', devices=[c['name'] for c in io])
            continue
        # Every section in a library must serve that library's whole family.
        passive_names = set().union(*(set(s['subckts']) & (cs.keys() - m_names)
                                      for s in sections.values()))
        for info in sections.values():
            models, subckts = info['models'], info['subckts']
            families = []
            for threshold, pair in pairs.items():
                for family, available in [('M-form', models), ('X-form MOS', subckts.keys())]:
                    guarded = family == 'X-form MOS'
                    names = {c['name']: wrapper_name(c) if guarded else c['spice_model']
                             for c in pair}
                    expected = set(names.values())
                    if not expected & available:
                        continue
                    missing = expected - available
                    if missing:
                        label = 'MOS wrappers' if guarded else 'contract models'
                        raise ValueError(f'{threshold} section lacks {label}: ' + ', '.join(sorted(missing)))
                    if guarded:
                        for c in pair:
                            check_interface(c, subckts[names[c['name']]], PARAMETERS)
                    families.append(family)
                    info.update(threshold=threshold, devices=list(names))
            if passive_names:
                if not passive_names <= subckts.keys():
                    raise ValueError('section lacks passive subckts')
                for name in sorted(passive_names):
                    check_interface(cs[name], subckts[name])
                families.append('passive: ' + ', '.join(sorted(passive_names)))
            if len(families) != 1:
                raise ValueError('empty, unsupported or mixed section family')
            info['family'] = families[0]
    return libraries


def primitive(contract, fmt, defaults):
    for value in [contract['name']] + [t['name'] for t in contract['terminals']]:
        if not IDENT.fullmatch(value):
            raise ValueError('invalid contract identifier')
    lines = ['v {xschem version=3.4.7 file_version=1.2}', 'G {}',
             'K {type=primitive', 'format="' + fmt + '"',
             'template="' + ' '.join(defaults) + '"}', 'V {}', 'S {}', 'E {}']
    height = 20 * (len(contract['terminals']) + 1)
    lines += [f'B 4 0 0 100 {height} {{}}', 'T {@name} 10 -20 0 0 0.2 0.2 {}',
              'T {' + contract['name'] + '} 10 ' + str(height + 10) + ' 0 0 0.2 0.2 {}']
    for i, terminal in enumerate(contract['terminals']):
        y = 20 * (i + 1)
        lines += [f'L 4 -20 {y} 0 {y} {{}}',
                  f'B 5 -22.5 {y-2.5} -17.5 {y+2.5} {{name={terminal["name"]} dir=inout}}',
                  f'T {{{terminal["name"]}}} 5 {y-5} 0 0 0.2 0.2 {{}}']
    return '\n'.join(lines) + '\n'


def wrapper_name(contract):
    return contract.get('spice_wrapper', contract['spice_model'] + '_x')


def x_symbol(contract, root=ROOT, *, default_threshold='svt'):
    text = unchecked_symbol(contract, root, include_threshold_family=False)
    text = text.replace('@pinlist ' + contract['spice_model'],
                        '@pinlist ' + wrapper_name(contract))
    text = text.replace('name=M1', 'name=X1')
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.startswith('format='):
            for name in contract['parameters']:
                line = line.replace(' ' + name + '=', ' ' + name.lower() + '=')
            lines[i] = line
    text = ''.join(lines)
    if 'bench' not in contract:
        text = text.replace('K {type=primitive\n',
                            'K {type=primitive\nthreshold_family=' +
                            contract.get('threshold', default_threshold) + '\n')
    return text.replace('T {' + contract['name'] + ' unchecked}',
                        'T {' + contract['name'] + '}')


def symbol(contract, root=ROOT, *, selected=None):
    """The public default always uses the guarded subcircuit."""
    if selected is None:
        selected = release.kit_version(Path(root)/'tech')
    return x_symbol(contract, root, default_threshold='core' if selected >= (6, 0) else 'svt')


def passive_symbol(contract, libraries, root=ROOT):
    name = contract['name']
    found = [s['subckts'][name] for sections in libraries.values()
             for s in sections.values() if name in s['subckts']]
    if not found:
        raise ValueError('no library subckt for contract: ' + name)
    for interface in found:
        check_interface(contract, interface)
    specs = resolved_specifications(contract, root)
    fmt, defaults = '@name @pinlist ' + name, ['name=X1']
    for key, spec in specs.items():
        default = spec['values'][0] if spec['type'] == 'enum' else number(spec['min'])
        expression = '@' + key
        if key == 'bottom' and 'connections' in contract:
            indices = metal_indices(contract)
            default = str(indices[default])
        fmt += ' ' + key + '=' + expression
        defaults.append(key + '=' + default)
    return with_ranges(primitive(contract, fmt, defaults), specs)


def selector(sections, section=None, library_path='zpdk45.lib', family='M-form'):
    if not sections:
        raise ValueError('empty sections')
    chosen = section if section is not None else next(iter(sections))
    if not isinstance(chosen, str) or not IDENT.fullmatch(chosen) or chosen not in sections:
        raise ValueError('requested library section does not exist')
    info = sections[chosen]
    if not info or (isinstance(info, dict) and not (info.get('models') or info.get('subckts'))):
        raise ValueError('empty section')
    # A basename only: no absolute, repository, traversal or Tcl-injection path.
    if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*\.lib', library_path):
        raise ValueError('library path must be a library basename')
    if any(c in family for c in '{}"\n\r'):
        raise ValueError('invalid family label')
    return _selector_symbol((library_path,), chosen, family)


def _selector_symbol(libraries, section, family):
    # Source a relocatable helper on each evaluation. It counts selectors in
    # the schematic, so repeated netlisting has no persistent counter state.
    helper = '$env(PDK_ROOT)/$env(PDK)/libs.tech/xschem/zpdk45/selector.tcl'
    if 'zpdk45_inductor.lib' in libraries:
        group = 'inductor'
    elif 'zpdk45_thkox.lib' in libraries:
        group = 'thkox'
    else:
        group = 'passive' if family.startswith('passive:') else 'transistor'
    label = {'X-form MOS': 'guarded transistors',
             'M-form': 'unchecked transistors (direct model)'}.get(family, family)
    first, *rest = libraries
    arguments = ' '.join([first, section, *rest])
    expression = f'[source {helper}][zpdk45_select {arguments}]'
    title = ' + '.join(libraries) + ' ' + section
    return '\n'.join(['v {xschem version=3.4.7 file_version=1.2}', 'G {}',
        'K {type=netlist_commands', 'zpdk45_selector=' + group, 'selector_library=' + first,
        f'format="tcleval({expression})"',
        'template="name=MODEL_SELECTOR"', 'only_toplevel=true}', 'V {}', 'S {}', 'E {}',
        'B 4 0 0 300 80 {}', 'T {' + title + '} 5 10 0 0 0.2 0.2 {}',
        'T {' + label + '} 5 35 0 0 0.2 0.2 {}', ''])


MIXED_LIBRARIES = ('zpdk45_mc.lib', 'zpdk45_hvt_x.lib')
MIXED_SYMBOL = 'model_selector_mixed_tt.sym'


def mixed_selector(libraries, section='tt'):
    if section != 'tt':
        raise ValueError(f'unsupported mixed Vt section: {section}')
    for library, threshold in zip(MIXED_LIBRARIES, ('svt', 'hvt')):
        info = libraries.get(library, {}).get(section, {})
        if info.get('family') != 'X-form MOS' or info.get('threshold') != threshold:
            raise ValueError(f'missing guarded {threshold} pair in {library}')
    return _selector_symbol(MIXED_LIBRARIES, section, 'guarded mixed-Vt transistors')


def generate(out, root=ROOT, *, selected=None):
    from generators.symbols.io import cell_symbols

    if selected is None:
        selected = release.kit_version(Path(root)/'tech')
    modern_symbols = selected >= (6, 0)
    libraries = discover(root)
    cs = all_contracts(root)
    contents = {c['name'] + '_unchecked.sym':
                unchecked_symbol(c, root, include_threshold_family=modern_symbols)
                for c in contracts(root)}
    for library, sections in libraries.items():
        for section, info in sections.items():
            name = 'model_selector_' + library[:-4] + '_' + section + '.sym'
            if name in contents:
                raise ValueError('symbol filename collision')
            contents[name] = selector(sections, section, library, info['family'])
            if info['family'] == 'X-form MOS':
                for c in (cs[n] for n in info['devices']):
                    guarded = symbol(c, root, selected=selected)
                    contents[c['name'] + '.sym'] = guarded
                    contents[c['name'] + '_x.sym'] = guarded
            elif info['family'] == 'guarded IO transistors':
                for name in info['devices']:
                    contents[name + '.sym'] = symbol(cs[name], root, selected=selected)
            elif info['family'].startswith('passive:'):
                for device in sorted(info['subckts'].keys() & cs.keys()):
                    contents[device + '.sym'] = passive_symbol(cs[device], libraries, root)
    if MIXED_LIBRARIES[1] in libraries:
        contents[MIXED_SYMBOL] = mixed_selector(libraries)
    dest = Path(out) / 'libs.tech/xschem/zpdk45'
    if modern_symbols and {'nfet_thkox', 'pfet_thkox'} <= cs.keys():
        contents.update(cell_symbols())
    elif dest.is_dir():
        # A kit rebuild can reuse the output after selecting an earlier release.
        for name, generated in cell_symbols():
            path = dest/name
            if path.is_file() and path.read_bytes() == generated.encode():
                path.unlink()
    dest.mkdir(parents=True, exist_ok=True)
    for name, data in sorted(contents.items()):
        (dest / name).write_text(data)
    groups = ['transistor', 'passive']
    groups.extend(name for name in ('inductor', 'thkox') if 'zpdk45_'+name+'.lib' in libraries)
    helper = Path(__file__).with_name('selector.tcl').read_text()
    (dest / 'selector.tcl').write_text(helper.replace('@GROUPS@', ' '.join(groups)))
    return dest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    generate(args.out)


if __name__ == '__main__':
    import sys
    sys.path.insert(0, str(ROOT))
    main()
