# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate portable Xschem schematics from contracts and generated symbols.

Range guards apply here, before any output is written. Interactive editing of
the generated .sym/.sch files does not enforce those guards.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from decimal import Decimal
import json
import re

from generators.klayout import release
from models.mc import generate as mc_generate
from models.passive import generate as passive_generate

from . import generate as symbols
from . import testbench

ROOT = symbols.ROOT
HEADER = 'v {xschem version=3.4.7 file_version=1.2}\nG {}\nK {}\nV {}\nS {}\nE {}\n'


def label_symbol():
    return (HEADER.replace('K {}', 'K {type=label\nformat="@lab"\n'
                           'template="name=l1 lab=net"}') +
            'B 5 -2.5 -2.5 2.5 2.5 {name=p dir=inout}\n'
            'T {@lab} 5 -5 0 0 0.2 0.2 {}\n')


def commands_symbol(lines):
    """Generated deck commands, never system symbols or compact-model text."""
    text = '\n'.join(lines)
    if any(c in text for c in '{}"\\'):
        raise ValueError('unsupported command syntax')
    return HEADER.replace('K {}', 'K {type=netlist_commands\nformat="' + text +
                          '"\ntemplate="name=COMMANDS"\nonly_toplevel=true}')


def validated_values(contract, values, root=ROOT):
    connection = ((values.get('bottom'), values.get('top'))
                  if 'connections' in contract else None)
    specs = symbols.resolved_specifications(contract, root, connection)
    if set(values) != set(specs):
        raise ValueError('parameter mismatch')
    for key, spec in specs.items():
        value = values[key]
        if spec['type'] == 'enum':
            if not isinstance(value, str) or value not in spec['values']:
                raise ValueError('invalid enum')
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
                raise ValueError('non-numeric parameter')
            value = Decimal(str(value))
            if (not value.is_finite() or not spec['min'] <= value <= spec['max']
                    or ('values' in spec and value not in spec['values'])
                    or value % spec['grid'] or (spec['type'] == 'integer'
                    and value != value.to_integral_value())):
                raise ValueError('out-of-range, off-grid or fractional parameter')
    if contract['name'] == 'ind_spiral':
        from fractions import Fraction
        from generators.pcells.inductor import ind_spiral
        ind_spiral(root=root, **{k: Fraction(str(v)) for k, v in values.items()})
    return specs


def instance(contract, values, nets, symbol_text, symbol_name, name, x=200, y=0, root=ROOT):
    validated_values(contract, values, root)
    if (set(nets) != {t['name'] for t in contract['terminals']}
            or not all(symbols.IDENT.fullmatch(v) for v in nets.values())
            or not symbols.IDENT.fullmatch(name)
            or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*\.sym', symbol_name)):
        raise ValueError('invalid instance, symbol or nets')
    attributes = ['name=' + name]
    for key, value in values.items():
        if key == 'bottom' and 'connections' in contract:
            value = symbols.metal_indices(contract)[value]
        attributes.append(key + '=' + (value if isinstance(value, str) else symbols.number(value)))
    lines = [f'C {{{symbol_name}}} {x} {y} 0 0 {{' + ' '.join(attributes) + '}']
    pins = {}
    coord = r'(-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))'
    for line in symbol_text.splitlines():
        if line.split(maxsplit=2)[:2] != ['B', '5']:
            continue
        match = re.fullmatch(rf'B 5 {coord} {coord} {coord} {coord} '
                             r'\{name=(\w+) dir=(?:in|out|inout)\}', line)
        if not match:
            raise ValueError('malformed symbol pin record')
        a, b, c, d = map(Decimal, match.groups()[:4])
        pin = match[5]
        if pin in pins:
            raise ValueError('duplicate symbol pin')
        pins[pin] = (symbols.number(x + (a+c)/2), symbols.number(y + (b+d)/2))
    if pins.keys() != nets.keys():
        raise ValueError('symbol terminal mismatch')
    for index, (pin, (px, py)) in enumerate(pins.items()):
        lines.append(f'C {{net_label.sym}} {px} {py} 0 0 '
                     f'{{name=l_{name}_{index} lab={nets[pin]}}}')
    return '\n'.join(lines) + '\n'


def cases(root=ROOT):
    """Section inventory comes from library interfaces; parameters from devices/."""
    cs = symbols.all_contracts(root)
    result = []
    for library, sections in symbols.discover(root).items():
        for section, info in sections.items():
            records = []
            flavor = ('M' if info['family'] == 'M-form' else
                      'X' if 'devices' in info else 'passive')
            names = (info['devices'] if flavor != 'passive'
                     else sorted(info['subckts'].keys() & cs.keys()))
            for device in names:
                contract = cs[device]
                if flavor == 'passive':
                    specs = symbols.resolved_specifications(contract, root)
                    defaults = {k: s['values'][0] if s['type'] == 'enum' else s['min']
                                for k, s in specs.items()}
                    maximum = {k: s['values'][-1] if s['type'] == 'enum' else s['max']
                               for k, s in specs.items()}
                    if 'connections' in contract:
                        # The bench fixes the default connection at both geometries.
                        maximum.update({k: defaults[k] for k in ('bottom', 'top')})
                    if device == 'ind_spiral':
                        # The widest trace cannot fit at maximum turn count.
                        wide_span = dict(defaults, DOUT=maximum['DOUT'], N=maximum['N'])
                        geometries = {'default': defaults, 'maximum_span_turns': wide_span}
                    else:
                        geometries = {'default': defaults, 'maximum': maximum}
                elif 'bench' in contract:
                    specs = symbols.specifications(contract, root)
                    geometries = {f'{w}_{l}': dict(W=w, L=l, NF=specs['NF']['min'], M=specs['M']['min'])
                                  for l in specs['L']['values']
                                  for w in (specs['W']['min'], specs['W']['max'])}
                else:
                    geometries = testbench.geometries(contract, root)
                for label, values in geometries.items():
                    name = ('M' if flavor == 'M' else 'X') + str(len(records)+1)
                    records.append(dict(contract=device, geometry_label=label, values=values,
                                        flavor=flavor, name=name,
                                        symbol=device + ('_unchecked' if flavor == 'M' else '') + '.sym',
                                        nets={t['name']: 'n_' + name + '_' + t['name']
                                              for t in contract['terminals']}))
            # Exercise the explicit guarded aliases as well as the defaults.
            if info['family'] == 'X-form MOS':
                for record in list(records):
                    record = dict(record, name='X' + str(len(records)+1),
                                  symbol=record['contract'] + '_x.sym')
                    record['nets'] = {t: 'n_' + record['name'] + '_' + t for t in record['nets']}
                    records.append(record)
            result.append(dict(file=Path(library).stem + '_' + section + '.sch',
                               library=library, section=section, instances=records))
    return result


def schematic(case, symbol_dir, root=ROOT, commands=None, *, extra_selectors=()):
    cs = symbols.all_contracts(root)
    # The symbol writer uses the contract name for guarded IO defaults.
    io_owners = {c['name'] + '.sym': c['name'] for c in cs.values()
                 if c.get('spice_model') and 'bench' in c}
    text = HEADER
    for i, record in enumerate(case['instances']):
        device, filename = record['contract'], record['symbol']
        if device in io_owners.values() and filename in io_owners and io_owners[filename] != device:
            raise ValueError(f"{record['name']}: requested {device}, conflicting symbol {filename}")
        text += instance(cs[device], record['values'], record['nets'],
                         (Path(symbol_dir)/filename).read_text(), filename,
                         record['name'], y=i*200, root=root)
    selector = case.get('selector') or ('model_selector_' + Path(case['library']).stem
                                        + '_' + case['section'] + '.sym')
    selectors = [selector, *(f'model_selector_{Path(library).stem}_{section}.sym'
                             for library, section in extra_selectors)]
    for index, selector in enumerate(selectors):
        name = 'MODEL_SELECTOR' if index == 0 else f'MODEL_SELECTOR{index}'
        text += f'C {{{selector}}} {500 + 350*index} 0 0 0 {{name={name}}}\n'
    if commands:
        text += f'C {{{commands}}} 500 200 0 0 {{name=COMMANDS}}\n'
    return text


def bench_cases(symbol_dir, root=ROOT, *, selected=None):
    """Use the device symbol for each bench; keep only stimuli in commands."""
    result = []
    for deck, meta in testbench.all_benches(root, selected=selected):
        stem = '__'.join(meta[k] for k in ('contract', 'section', 'geometry_label', 'bench'))
        commands = [line for line in deck.splitlines() if line and not line.startswith('*')
                    and not line.startswith('.lib ') and line != meta['instance_line'] and line != '.end']
        command = 'commands_' + stem + '.sym'
        (Path(symbol_dir)/command).write_text(commands_symbol(commands))
        record = dict(contract=meta['contract'], values=meta['values'], nets=meta['nets'],
                      flavor=meta['flavor'], name='X1', symbol=meta['contract'] + '.sym')
        case = dict(file=stem + '.sch', library=meta['library'], section=meta['section'], instances=[record])
        result.append((case, dict(meta, file=stem + '.cir'), command))
    return result


def thkox_library_source(root=ROOT):
    root = Path(root)
    tech = root/'tech'
    selected = release.kit_version(tech)
    if release.ownership(tech).includes(release.AC_RANGE, selected):
        if not (root/release.AC_RANGE).is_file():
            raise FileNotFoundError('Missing selected thick-oxide AC declaration')
        return root/'models/fit/thkox/ac13/zpdk45_thkox.lib'
    if selected == (1, 3):
        raise ValueError('Release 1.3 requires the thick-oxide AC supplement')
    return root/'models/lib/zpdk45_thkox.lib'


def install(out, root=ROOT, *, selected=None):
    """Package relocatable symbols, library files, decks and schematic benches."""
    import shutil
    out = Path(out)
    if selected is None:
        selected = release.kit_version(Path(root)/'tech')
    symbol_dir = symbols.generate(out, root, selected=selected)
    (symbol_dir/'net_label.sym').write_text(label_symbol())
    library_dir = out/'libs.tech/ngspice'
    library_dir.mkdir(parents=True, exist_ok=True)
    for name in symbols.discover(root):
        if name == 'zpdk45_passive.lib' and selected >= (6, 0):
            projected = passive_generate.render(root=root, kit_version=selected)
            (library_dir/name).write_text(projected, encoding='ascii')
            continue
        if name == 'zpdk45_mc.lib' and selected >= (6, 0):
            calibrated = mc_generate.render(data=mc_generate.load(root), root=root, kit_version=selected)
            (library_dir/name).write_text(calibrated, encoding='ascii')
            continue
        if name == 'zpdk45_hvt.lib' and selected >= (6, 0):
            from models.fit.hvt import library as hvt_library
            direct = hvt_library.render(Path(root), kit_version=selected)[name]
            (library_dir/name).write_bytes(direct.encode('ascii'))
            continue
        source = thkox_library_source(root) if name == 'zpdk45_thkox.lib' else Path(root)/'models/lib'/name
        shutil.copyfile(source, library_dir/name)
    benches = library_dir/'testbench/zpdk45'
    benches.mkdir(parents=True, exist_ok=True)
    cases = bench_cases(symbol_dir, root, selected=selected)
    for case, meta, command in cases:
        (benches/case['file']).write_text(schematic(case, symbol_dir, root, command))
    manifest = []
    for (deck, meta), (_, saved, _) in zip(testbench.all_benches(root, selected=selected), cases):
        deck = deck.replace('.lib ' + meta['library'] + ' ', '.lib libs.tech/ngspice/' + meta['library'] + ' ')
        (benches/saved['file']).write_text(deck)
        manifest.append(saved)
    (benches/'manifest.json').write_text(json.dumps(manifest, indent=2, default=str) + '\n')
    return symbol_dir


def generate(out, root=ROOT, overrides=None):
    """Validate the entire request before creating any .sch (including CLI controls)."""
    records = cases(root)
    cs = symbols.all_contracts(root)
    if overrides:
        for case in records:
            for record in case['instances']:
                record['values'] = dict(record['values'], **overrides.get(record['contract'], {}))
    for case in records:
        for record in case['instances']:
            validated_values(cs[record['contract']], record['values'], root)
    dest = Path(out)
    symbol_dir = symbols.generate(dest/'symbols', root)
    contents = {case['file']: schematic(case, symbol_dir, root) for case in records}
    (symbol_dir/'net_label.sym').write_text(label_symbol())
    for name, text in contents.items():
        (dest/name).write_text(text)
    (dest/'manifest.json').write_text(json.dumps(records, indent=2, default=str) + '\n')
    return records, symbol_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--nfet-width', type=Decimal)
    args = parser.parse_args()
    overrides = {'nfet_core': {'W': args.nfet_width}} if args.nfet_width is not None else None
    generate(args.out, overrides=overrides)


if __name__ == '__main__':
    main()
