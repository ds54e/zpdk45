# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Symbol syntax and contract checks without running Xschem."""
import copy
import itertools
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from generators.klayout import release
from unittest.mock import patch
from decimal import Decimal

from generators.symbols.generate import (generate, unchecked_symbol as symbol, selector, library_names,
                                         discover, passive_symbol, all_contracts,
                                         resolved_specifications, metal_indices,
                                         library_interfaces, x_symbol, MIXED_LIBRARIES, MIXED_SYMBOL)
from generators.pcells.passive import DiodeInputs, PassiveInputs
from generators.pcells.tapvia import Inputs
from checks.models.libraries import LIBRARIES as SECTIONS
from models.fit.thkox.library import LIBRARY as IO_LIBRARY

ROOT = Path(__file__).resolve().parents[1]


def read_contracts():
    result = []
    for path in sorted((ROOT / 'devices').glob('*.json')):
        contract = json.loads(path.read_text())
        if 'spice_model' in contract:
            result.append(contract)
    for path in sorted((ROOT / 'devices/hvt').glob('*.json')):
        variant = json.loads(path.read_text())
        core = next(c for c in result if c['name'] == variant['interface_from'])
        result.append({**core, **variant})
    return result


def specs(contract, connection=None, root=ROOT):
    # Independent contract resolution; expected lines never use generator specs.
    if 'connections' in contract:
        connection = connection or (contract['parameters']['bottom']['values'][0],
                                    contract['parameters']['top']['min'])
        bottom, top = connection
        if top not in contract['connections'].get(bottom, []):
            raise ValueError('illegal connection')
        resolver = PassiveInputs(root, bottom, int(top))
    elif contract['name'].startswith('dio_'):
        resolver = DiodeInputs(root)
    else:
        resolver = Inputs(root)
    result = copy.deepcopy(contract['parameters'])
    for name, spec in result.items():
        if 'reference' in spec:
            ref = spec['reference']
            parent = json.loads((root/'devices'/ (ref['device']+'.json')).read_text())
            spec = result[name] = parent['parameters'][ref['parameter']]
        if spec['type'] != 'enum':
            if 'values' in spec:
                spec.update(min=min(spec['values']), max=max(spec['values']))
            for key in ('min', 'max', 'grid'):
                value = resolver.resolve(spec[key])
                spec[key] = Decimal(value.numerator) / Decimal(value.denominator)
            if not spec['min'] <= spec['max'] or spec['grid'] <= 0:
                raise ValueError('empty range')
    return result


def reuse_specifications(resolve):
    """Share resolved bounds for the same contract, source and connection."""
    references = {}

    def reuse(contract, connection=None, root=ROOT):
        stack = None if connection is None else tuple((type(value), value) for value in connection)
        key = (json.dumps(contract), root, stack)
        if key not in references:
            references[key] = resolve(contract, connection=connection, root=root)
        return references[key]

    return reuse


def connections(contract):
    if 'connections' in contract:
        return [(b, t) for b, ts in contract['connections'].items() for t in ts]
    return [None]


def parse(text):
    # Deliberately independent of the generator; a minimal parser for its subset.
    fmt = re.search(r'^format="([^"]+)"$', text, re.M).group(1)
    template = re.search(r'^template="([^"]+)"', text, re.M).group(1)
    pins = [tuple(re.search(r'\{name=(\w+) dir=(\w+)\}', line).groups())
            for line in text.splitlines() if line.startswith('B 5 ')]
    return fmt, dict(item.split('=') for item in template.split()), pins


def dec(value):
    return format(Decimal(str(value)).normalize(), 'f')


def validate(contract, values):
    connection = ((values.get('bottom'), values.get('top'))
                  if 'connections' in contract else None)
    specifications = specs(contract, connection)
    if set(values) != set(specifications):
        raise ValueError('parameter mismatch')
    for name, spec in specifications.items():
        value = values[name]
        if spec['type'] == 'enum':
            if value not in spec['values']:
                raise ValueError('invalid enum')
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
                raise ValueError('non-numeric value')
            v = Decimal(str(value))
            if (not v.is_finite() or not spec['min'] <= v <= spec['max'] or v % spec['grid']
                    or ('values' in spec and v not in spec['values'])):
                raise ValueError('out of range or off grid')
            if spec['type'] == 'integer' and v != v.to_integral_value():
                raise ValueError('fractional count')


def template_values(text, contract):
    _, defaults, _ = parse(text)
    result = {}
    for name, value in defaults.items():
        if name == 'name':
            continue
        spec = contract['parameters'].get(name, {})
        if spec.get('type') == 'enum':
            if name == 'bottom' and 'connections' in contract:
                mapping = {str(int(v[5:])): v for v in spec['values']}
                if value not in mapping:
                    raise ValueError('invalid numeric bottom')
                value = mapping[value]
            result[name] = value
        else:
            result[name] = Decimal(value)
    validate(contract, result)
    return result


def expand(text, contract, values, nets):
    """Test-only contract oracle, not native Xschem range enforcement."""
    fmt, defaults, pins = parse(text)
    template_values(text, contract)
    validate(contract, values)
    if set(nets) != {p[0] for p in pins}:
        raise ValueError('terminal mismatch')
    fmt = fmt.replace('@pinlist', ' '.join(nets[p[0]] for p in pins))
    fmt = fmt.replace('@name', defaults['name'])
    def replace(match):
        value = values[match.group(1)]
        if match.group(1) == 'bottom' and 'connections' in contract:
            value = int(value.removeprefix('metal'))
        return value if isinstance(value, str) else dec(value)
    # Model only the emitted subset: two escape-decoding passes followed by
    # attribute substitution. Four serialized backslashes preserve delimiters.
    for _ in range(2):
        fmt = re.sub(r'\\(.)', r'\1', fmt)
    # The pinned manual defines tokens through whitespace, another @, or an
    # escaped delimiter. In particular @W* is not the W attribute.
    def attribute(match):
        if match.group(1) not in values:
            raise ValueError('unknown Xschem attribute token')
        return replace(match)
    fmt = re.sub(r'@([^\s@\\]+)', attribute, fmt)
    fmt = fmt.replace(r'\*', '*')
    # Evaluate only single-quoted multiplication of finite numeric literals.
    def expression(match):
        factors = match.group(1).split('*')
        if not all(re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:e-[0-9]+)?', f) for f in factors):
            raise ValueError('unsupported numeric expression')
        value = Decimal(1)
        for factor in factors:
            value *= Decimal(factor)
        return dec(value)
    fmt = re.sub(r"'([^']*)'", expression, fmt)
    if any(c in fmt for c in "{}'@\\"):
        raise ValueError('unexpanded expression')
    return fmt


def expected(contract, values, nets, flavor='M'):
    model = contract.get('spice_model', contract['name'])
    if flavor == 'X':
        model += '_x'
    parts = ['M1' if flavor == 'M' else 'X1']
    parts += [nets[t['name']] for t in contract['terminals']] + [model]
    for name, spec in specs(contract, (values['bottom'], values['top'])
                            if 'connections' in contract else None).items():
        value = values[name] if spec['type'] == 'enum' else dec(values[name])
        if flavor in ('M', 'X') and spec['unit'] == 'nm':
            fingers = Decimal(str(values['NF'])) if name == 'W' else Decimal(1)
            value = dec(Decimal(value) * fingers / Decimal(1000000000))
        elif name == 'bottom' and 'connections' in contract:
            value = str(int(value[5:]))
        parts.append((name.lower() if flavor == 'X' else name) + '=' + value)
    return ' '.join(parts)


def points(contract, connection=None):
    specifications = specs(contract, connection)
    names = list(specifications)
    bounds, interior = [], []
    for name, spec in specifications.items():
        if connection and name in ('bottom', 'top'):
            choice = connection[0 if name == 'bottom' else 1]
            bounds.append([choice]); interior.append([choice])
        elif spec['type'] == 'enum':
            bounds.append(spec['values']); interior.append(spec['values'])
        else:
            lo, hi, grid = (spec[k] for k in ('min', 'max', 'grid'))
            bounds.append([lo, hi])
            interior.append(sorted({lo, ((lo + hi) / 2 // grid) * grid, hi}))
    for axis in (bounds, interior):
        for values in itertools.product(*axis):
            yield dict(zip(names, values))
    rng = random.Random(55)
    for _ in range(50):
        values = {}
        for name, spec in specifications.items():
            if connection and name in ('bottom', 'top'):
                values[name] = connection[0 if name == 'bottom' else 1]
            elif spec['type'] == 'enum':
                values[name] = rng.choice(spec['values'])
            else:
                lo, hi, grid = (spec[k] for k in ('min', 'max', 'grid'))
                values[name] = lo + rng.randrange(int((hi-lo)/grid)+1) * grid
        yield values


def independent_libraries(root=ROOT):
    """Read names/interfaces only; do not use the generator's library parser."""
    libraries = {}
    for path in sorted((root/'models/lib').glob('*.lib')):
        if not release.includes('models/lib/'+path.name):
            continue
        sections = libraries[path.name] = {}
        current = None
        depth = 0
        with path.open() as source:
            for line in source:
                tokens = line.split()
                if not tokens:
                    continue
                tag = tokens[0].casefold()
                if tag == '.lib' and len(tokens) == 2:
                    current = tokens[1]
                    sections[current] = {'models': set(), 'subckts': {}}
                elif tag == '.endl':
                    current = None
                elif tag == '.ends':
                    depth -= 1
                elif tag == '.model' and depth == 0:
                    sections[current]['models'].add(re.sub(r'\.\d+$', '', tokens[1]).lower())
                elif tag == '.subckt':
                    depth += 1
                    if depth != 1:
                        continue
                    tail = [t for t in tokens[2:] if t.lower() != 'params:']
                    pins = [t.lower() for t in tail if '=' not in t]
                    params = [t.partition('=')[0].lower() for t in tail if '=' in t]
                    sections[current]['subckts'][tokens[1].lower()] = (pins, params)
    return libraries


def expand_selector(text, env, libraries):
    fmt, defaults, pins = parse(text)
    if pins or defaults != {'name': 'MODEL_SELECTOR'}:
        raise ValueError('invalid selector attributes')
    match = re.fullmatch(r'tcleval\(\[source \$env\(PDK_ROOT\)/\$env\(PDK\)/'
                         r'libs\.tech/xschem/zpdk45/selector\.tcl\]'
                         r'\[zpdk45_select ([A-Za-z_][A-Za-z_0-9]*\.lib) (\w+)\]\)', fmt)
    if not match:
        raise ValueError('invalid selector path or syntax')
    library, section = match.groups()
    if library not in libraries or section not in libraries[library]:
        raise ValueError('absent library section')
    for key in ('PDK_ROOT', 'PDK'):
        if not env.get(key) or any(c.isspace() for c in env[key]):
            raise ValueError('unset or whitespace environment variable')
    path = Path(env['PDK_ROOT'])/env['PDK']/'libs.tech/ngspice'/library
    if not path.is_file():
        raise ValueError('missing installed library')
    return '.lib ' + str(path) + ' ' + section


class LibraryInterfacesTests(unittest.TestCase):
    def parse_library(self, text):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'interfaces.lib'
            path.write_text(text)
            return library_interfaces(path)

    def test_committed_mc_library_exposes_only_wrappers(self):
        sections = library_interfaces(ROOT/'models/lib/zpdk45_mc.lib')
        self.assertEqual(set(sections['tt_mc']['subckts']),
                         {'nfet_core_x', 'pfet_core_x'})
        self.assertEqual(sections['tt_mc']['models'], {'zpdk45_nfet_core', 'zpdk45_pfet_core'})

    def test_same_named_cells_in_different_wrappers(self):
        sections = self.parse_library(
            '.lib test\n'
            '.subckt first d g s b params: w=1\n'
            '.subckt mc_copy d g s b\n'
            '.model local_model nmos\n'
            '.subckt inner a b\n.ends inner\n'
            '.ends mc_copy\n.ends first\n'
            '.subckt second a b\n'
            '.subckt mc_copy a b params: z=0\n'
            '.ends\n.ends second\n.endl test\n')
        self.assertEqual(sections, {'test': {
            'models': set(), 'subckts': {
                'first': {'pins': ['d', 'g', 's', 'b'], 'parameters': ['w']},
                'second': {'pins': ['a', 'b'], 'parameters': []},
            }}})

    def test_duplicate_top_level_subckt_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'duplicate subckt'):
            self.parse_library('.lib test\n.subckt wrapper a b\n.ends\n'
                               '.subckt wrapper a b\n.ends\n.endl test\n')

    def test_unterminated_nested_subckt_is_rejected(self):
        prefix = '.lib test\n.subckt wrapper a b\n.subckt mc_copy a b\n'
        for ending in ('', '.endl test\n', '.ends wrapper\n.endl test\n',
                       '.ends mc_copy\n.endl test\n'):
            with self.subTest(ending=ending):
                with self.assertRaisesRegex(ValueError, 'unterminated subckt|unmatched subckt end'):
                    self.parse_library(prefix + ending)


class SymbolsTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name)
        self.dest = generate(self.output)
        self.contracts = read_contracts()

    def assert_contract(self, text, contract, flavor='M'):
        fmt, defaults, pins = parse(text)
        self.assertEqual(pins, [(t['name'], 'inout') for t in contract['terminals']])
        model = contract.get('spice_model', contract['name']) + ('_x' if flavor == 'X' else '')
        self.assertEqual(fmt.split()[2], model)
        self.assertEqual(set(defaults) - {'name'}, set(contract['parameters']))
        self.assertEqual(defaults['name'], 'M1' if flavor == 'M' else 'X1')
        # Missing format parameters and broken references must be visible.
        names = [p.split('=', 1)[0] for p in fmt.split()[3:]]
        self.assertEqual(names, [n.lower() if flavor == 'X' else n for n in contract['parameters']])
        default_values = template_values(text, contract)
        for name, spec in specs(contract).items():
            self.assertEqual(default_values[name], spec['values'][0] if spec['type']=='enum' else spec['min'])
        nets = {t['name']: 'net_' + t['name'] for t in contract['terminals']}
        for connection in connections(contract):
            for values in points(contract, connection):
                self.assertEqual(expand(text, contract, values, nets), expected(contract, values, nets, flavor))

    def cases(self):
        for contract in self.contracts:
            yield contract['name'] + '_unchecked', contract, 'M'
            yield contract['name'], contract, 'X'
            yield contract['name'] + '_x', contract, 'X'
        for name in ('res_poly', 'cap_mom', 'dio_np', 'dio_pn', 'var_nmos', 'ind_spiral'):
            if release.includes('devices/'+name+'.json'):
                yield name, all_contracts()[name], 'passive'

    def test_parse_back_and_range_netlists(self):
        self.enterContext(patch.object(sys.modules[__name__], 'specs', reuse_specifications(specs)))
        libraries = independent_libraries()
        self.assertEqual(len(list(self.dest.glob('*.sym'))),
                         39 + 4 * release.includes('devices/ind_spiral.json') + 3 * release.includes('devices/thkox'))
        for name, contract, flavor in self.cases():
            with self.subTest(symbol=name):
                text = (self.dest/(name+'.sym')).read_text()
                self.assert_contract(text, contract, flavor)
                for library, sections in libraries.items():
                    passive_library = {'var_nmos': 'zpdk45_varactor.lib',
                                       'ind_spiral': 'zpdk45_inductor.lib'}.get(contract['name'], 'zpdk45_passive.lib')
                    serves = (library == 'zpdk45.lib' if flavor == 'M' else
                              library in ('zpdk45_mc.lib', 'zpdk45_corner.lib') if flavor == 'X' else
                              library == passive_library)
                    if contract.get('threshold') == 'hvt':
                        serves = library == ('zpdk45_hvt.lib' if flavor == 'M' else 'zpdk45_hvt_x.lib')
                    if not serves:
                        continue
                    for info in sections.values():
                        if flavor == 'M':
                            self.assertIn(contract['spice_model'], info['models'])
                        else:
                            pins, params = info['subckts'][contract.get('spice_model', contract['name']) + ('_x' if flavor == 'X' else '')]
                            self.assertEqual(pins, [t['name'].lower() for t in contract['terminals']])
                            optional = {'as', 'ad', 'ps', 'pd'} if flavor == 'X' else set()
                            self.assertEqual(set(params), {n.lower() for n in contract['parameters']} | optional)

    def test_selector_names_and_absence(self):
        libraries = independent_libraries()
        actual = {lib: tuple(sections) for lib, sections in libraries.items()}
        self.assertEqual(actual, {**SECTIONS, **({'zpdk45_thkox.lib': ('tt',)} if release.includes('devices/thkox') else {}),
                                  'zpdk45_hvt.lib': ('tt',),
                                  'zpdk45_hvt_x.lib': ('tt',), 'zpdk45_varactor.lib':('tt','ff','ss','fs','sf')})
        self.assertEqual({lib: tuple(sections) for lib, sections in discover().items()}, actual)
        self.assertEqual(library_names(ROOT/'models/lib/zpdk45.lib'),
                         {n: s['models'] for n, s in libraries['zpdk45.lib'].items()})
        installed = self.output/'installation'/'zpdk45'/'libs.tech/ngspice'
        installed.mkdir(parents=True)
        for path in (ROOT/'models/lib').glob('*.lib'):
            shutil.copyfile(path, installed/path.name)
        env = {'PDK_ROOT': str(self.output/'installation'), 'PDK': 'zpdk45'}
        selectors = list(self.dest.glob('model_selector_*.sym'))
        self.assertEqual(len(selectors), 1 + sum(map(len, libraries.values())))
        mixed = self.dest/'model_selector_mixed_tt.sym'
        selectors.remove(mixed)
        self.assertIn('[zpdk45_select zpdk45_mc.lib tt zpdk45_hvt_x.lib]', mixed.read_text())
        emitted = set()
        for path in selectors:
            text = path.read_text()
            line = expand_selector(text, env, libraries)
            _, library, section = line.split()
            emitted.add((Path(library).name, section))
            family = discover()[Path(library).name][section]['family']
            label = {'X-form MOS': 'guarded transistors',
                     'M-form': 'unchecked transistors (direct model)'}.get(family, family)
            self.assertIn('T {'+label+'}', text)
            if Path(library).name == 'zpdk45_inductor.lib':
                self.assertIn('zpdk45_selector=inductor\n', text)
            for key in env:
                with self.assertRaises(ValueError):
                    expand_selector(text, {k: v for k, v in env.items() if k != key}, libraries)
                with self.assertRaises(ValueError):
                    expand_selector(text, dict(env, **{key: ''}), libraries)
        self.assertEqual(emitted, {(lib, sec) for lib, sections in libraries.items() for sec in sections})
        for bad in ('absent', 'tt mc', '', '/tt'):
            with self.assertRaises(ValueError):
                selector({'tt': {'nfet_core'}}, bad)
        for empty in ({}, {'tt': set()}, {'tt': {'models': set(), 'subckts': {}}}):
            with self.assertRaises(ValueError):
                selector(empty)

    def relocate_selector_kit(self, library_names):
        kit = self.output/'relocated'/'renamed_pdk'
        symbols = kit/'libs.tech/xschem/zpdk45'
        shutil.copytree(self.dest, symbols)
        libraries = kit/'libs.tech/ngspice'
        libraries.mkdir()
        for name in library_names:
            shutil.copyfile(ROOT/'models/lib'/name, libraries/name)

        (self.output/'evaluate-selector.tcl').write_text('''
set count [lindex $argv 0]
set expressions [lrange $argv 1 $count]
set instances {}
foreach {family group library} [lrange $argv [expr {$count + 1}] end] {
    dict set instances [dict size $instances] [dict create \\
        cell::threshold_family $family cell::zpdk45_selector $group cell::selector_library $library]
}
proc xschem {args} {
    if {$args eq {get instances}} {
        return [dict size $::instances]
    }
    lassign $args command target index property
    if {[llength $args] == 4 && $command eq "getprop" && $target eq "instance"} {
        return [dict get $::instances $index $property]
    }
    error "unexpected xschem call: $args"
}
set i 0
foreach expression $expressions {
    puts "evaluation [incr i]"
    puts [subst $expression]
}
''')
        return kit

    def evaluate_selectors(self, kit, instances, evaluations):
        symbols = kit/'libs.tech/xschem/zpdk45'
        texts = {name: (symbols/(name+'.sym')).read_text() for name in instances}
        expressions = []
        for name in evaluations:
            fmt, _, _ = parse(texts[name])
            expression = re.fullmatch(r'tcleval\((.+)\)', fmt)
            self.assertIsNotNone(expression, fmt)
            expressions.append(expression[1])
        keys = ('threshold_family', 'zpdk45_selector', 'selector_library')
        properties = []
        for name in instances:
            values = dict(re.findall(r'^(' + '|'.join(keys) + r')=(.*)$', texts[name], re.M))
            properties.extend(values.get(key, '') for key in keys)
        return subprocess.run(
            ['tclsh', str(self.output/'evaluate-selector.tcl'), str(len(expressions)),
             *expressions, *properties],
            env={**os.environ, 'PDK_ROOT': str(kit.parent), 'PDK': kit.name},
            capture_output=True, text=True)

    def test_mixed_tt_selector_tcl(self):
        kit = self.relocate_selector_kit(('zpdk45_mc.lib', 'zpdk45_hvt_x.lib'))
        libraries = kit/'libs.tech/ngspice'
        devices = ('nfet_core', 'nfet_hvt')
        mixed = 'model_selector_mixed_tt'
        core = 'model_selector_zpdk45_mc_tt'
        cards = f'.lib {libraries}/zpdk45_mc.lib tt\n.lib {libraries}/zpdk45_hvt_x.lib tt'
        conflict = 'ZPDK45 selector conflict: select only one transistor section'
        unsupported = 'ZPDK45 unsupported mixed Vt section zpdk45_mc.lib tt'
        cases = (
            ('mixed TT', (mixed,), (mixed, mixed), [cards, cards], ''),
            ('duplicate transistor selector', (mixed, mixed), (mixed,),
             [f'.include "{conflict}"'], conflict+'\n'),
            ('mixed families with core selector', (core,), (core,), [f'.include "{unsupported}"'], ''),
        )
        for case, selectors, evaluations, expected, expected_stderr in cases:
            with self.subTest(case=case):
                result = self.evaluate_selectors(kit, devices + selectors, evaluations)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, ''.join(
                    f'evaluation {i}\n{output}\n' for i, output in enumerate(expected, 1)))
                self.assertEqual(result.stderr, expected_stderr)

    def test_thkox_selector_tcl(self):
        io_stem = f'model_selector_{Path(IO_LIBRARY).stem}'
        io_devices = ('nfet_thkox', 'pfet_thkox')
        if not release.includes('models/lib/'+IO_LIBRARY):
            self.assertEqual(list(self.dest.glob(f'{io_stem}_*.sym')), [])
            for name in io_devices:
                self.assertFalse((self.dest/(name+'.sym')).exists())
            return

        sections = independent_libraries()
        io_section, = sections[IO_LIBRARY]
        io_selector = f'{io_stem}_{io_section}'
        svt_library, hvt_library = MIXED_LIBRARIES
        mixed_section, = sections[svt_library].keys() & sections[hvt_library].keys()

        guarded = ('nfet_core', 'pfet_core')
        devices_by_library = {
            'zpdk45.lib': ('nfet_core_unchecked', 'pfet_core_unchecked'),
            'zpdk45_corner.lib': guarded,
            'zpdk45_mc.lib': guarded,
        }
        cases = {
            f'model_selector_{Path(library).stem}_{section}': (devices, ((library, section),))
            for library, devices in devices_by_library.items() for section in SECTIONS[library]
        }
        cases[Path(MIXED_SYMBOL).stem] = (
            guarded + ('nfet_hvt', 'pfet_hvt'),
            tuple((library, mixed_section) for library in MIXED_LIBRARIES))
        kit = self.relocate_selector_kit(devices_by_library.keys() | set(MIXED_LIBRARIES) | {IO_LIBRARY})
        libraries = kit/'libs.tech/ngspice'

        def evaluate(core_selector):
            devices, _ = cases[core_selector]
            selectors = (core_selector, io_selector)
            return self.evaluate_selectors(kit, devices + io_devices + selectors, selectors)

        def check(result, core_selector):
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs = re.fullmatch(r'evaluation 1\n(.*?)evaluation 2\n(.*)', result.stdout, re.S)
            self.assertIsNotNone(outputs, result.stdout)
            core_output, io_output = outputs.groups()
            self.assertEqual(io_output, f'.lib {libraries/IO_LIBRARY} {io_section}\n',
                             'unexpected IO section cards')
            _, cards = cases[core_selector]
            self.assertEqual(core_output, ''.join(f'.lib {libraries/library} {section}\n'
                                                 for library, section in cards),
                             'unexpected core section cards')
            self.assertEqual(result.stderr, '', 'unexpected stderr')

        for core_selector in cases:
            with self.subTest(core_selector=core_selector):
                check(evaluate(core_selector), core_selector)

        core_selector = 'model_selector_zpdk45_mc_ff_mc'
        helper = kit/'libs.tech/xschem/zpdk45/selector.tcl'
        original = helper.read_text()
        marker = '    set lines {}\n'
        self.assertEqual(original.count(marker), 1)
        controls = (
            ('set section tt', '', 'unexpected core section cards'),
            ('puts stderr "unexpected warning for IO with ff_mc"', 'unexpected warning for IO with ff_mc\n',
             'unexpected stderr'),
        )
        try:
            for command, stderr, diagnostic in controls:
                with self.subTest(control=command):
                    helper.write_text(original.replace(marker, f'''
    if {{$library eq "zpdk45_mc.lib" && $section eq "ff_mc" && $counts(thkox) == 1}} {{
        {command}
    }}
''' + marker))
                    result = evaluate(core_selector)
                    self.assertEqual(result.stderr, stderr)
                    with self.assertRaisesRegex(AssertionError, diagnostic):
                        check(result, core_selector)
        finally:
            helper.write_text(original)
        with self.subTest(control='restored helper'):
            check(evaluate(core_selector), core_selector)

    def test_generated_mixed_tt_and_inductor_selectors_have_distinct_groups(self):
        for name, group, library in (
                ('mixed_tt', 'transistor', 'zpdk45_mc.lib'),
                ('zpdk45_inductor_typ', 'inductor', 'zpdk45_inductor.lib')):
            with self.subTest(selector=name):
                path = self.dest / f'model_selector_{name}.sym'
                if not release.includes('models/lib/'+library):
                    self.assertFalse(path.exists())
                    continue
                text = path.read_text()
                self.assertIn(f'zpdk45_selector={group}\n', text)
                self.assertIn(f'selector_library={library}\n', text)

    def test_negative_controls(self):
        contract = self.contracts[0]
        text = (self.dest/(contract['name']+'_unchecked.sym')).read_text()
        swapped = copy.deepcopy(contract)
        swapped['terminals'][0], swapped['terminals'][1] = swapped['terminals'][1], swapped['terminals'][0]
        with self.assertRaises(AssertionError):
            self.assert_contract(text, swapped)
        removed = copy.deepcopy(contract)
        del removed['parameters']['W']
        with self.assertRaisesRegex(ValueError, 'NF requires W'):
            symbol(removed)
        values = next(points(contract))
        nets = {t['name']: 'net_'+t['name'] for t in contract['terminals']}
        for bad in (specs(contract)['W']['max'] + specs(contract)['W']['grid'],
                    specs(contract)['W']['min'] + Decimal('0.1'), True, '90', None,
                    float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                expand(text, contract, dict(values, W=bad), nets)
        with self.assertRaises(ValueError):
            expand(text, contract, dict(values, NF=Decimal('1.5')), nets)
        # A fixture contains names only, never copied parameter cards.
        root = self.output/'fixture'
        shutil.copytree(ROOT/'devices', root/'devices')
        shutil.copytree(ROOT/'tech', root/'tech')
        (root/'models/lib').mkdir(parents=True)
        (root/'models/lib/zpdk45.lib').write_text('.lib tt\n.model nfet_core nmos\n.model wrong_name pmos\n.endl tt\n')
        with self.assertRaisesRegex(ValueError, 'lacks contract models'):
            generate(self.output/'bad-model', root=root)

    def test_total_width_and_old_format_negative(self):
        for contract in self.contracts:
            for flavor, render in (('M', symbol), ('X', x_symbol)):
                text = render(contract)
                values = dict(next(points(contract)), W=90, NF=2)
                nets = {t['name']: 'net_'+t['name'] for t in contract['terminals']}
                line = expand(text, contract, values, nets)
                width = 'W' if flavor == 'M' else 'w'
                self.assertIn(width+'=0.00000018 ', line)
                self.assertEqual(line, expected(contract, values, nets, flavor))
                missing_nf = text.replace(r'\\\\*@NF', '')
                self.assertNotEqual(text, missing_nf)
                self.assertNotEqual(expand(missing_nf, contract, values, nets),
                                    expected(contract, values, nets, flavor))
                with self.assertRaises(AssertionError):
                    self.assert_contract(missing_nf, contract, flavor)
                # Main's original quoted products must not gain fictitious
                # substitutions from the portable oracle.
                for old in (text.replace(r'\\\\*', '*'),
                            text.replace(r'\\\\*', r'\*'),
                            text.replace(r'\\\\*', r'\\*')):
                    with self.assertRaisesRegex(ValueError, 'attribute token'):
                        expand(old, contract, values, nets)
                with self.assertRaises(ValueError):
                    expand(text, contract, dict(values, W=Decimal('20002.5')), nets)

    def test_k_record_has_no_nested_braces(self):
        def check(text):
            record = re.search(r'^K \{(.*?)^V \{', text, re.M | re.S).group(1).rstrip()
            self.assertTrue(record.endswith('}'))
            self.assertNotRegex(record[:-1], r'(?<!\\)[{}]')
        for path in self.dest.glob('*.sym'):
            check(path.read_text())
        text = (self.dest/(self.contracts[0]['name']+'_unchecked.sym')).read_text()
        bad = text.replace(r"L='@L\\\\*1e-9'", 'L={@L*1e-9}')
        self.assertNotEqual(text, bad)
        with self.assertRaises(AssertionError):
            check(bad)

    def test_determinism_and_privacy(self):
        import socket
        first = {p.name: p.read_bytes() for p in self.dest.glob('*.sym')}
        for run in ('cli-one', 'cli-two'):
            subprocess.run([sys.executable, 'generators/symbols/generate.py',
                            '--out', str(self.output/run)], cwd=ROOT, check=True,
                           capture_output=True)
            dest = self.output/run/'libs.tech/xschem/zpdk45'
            self.assertEqual(first, {p.name: p.read_bytes() for p in dest.glob('*.sym')})
        for data in first.values():
            text = data.decode()
            for private in (str(ROOT), str(self.output), socket.gethostname()):
                self.assertNotIn(private, text)
            self.assertNotRegex(text, r'(?<![\w)$])/(?:home|tmp|Users|etc|var)/')
            self.assertNotRegex(text, r'\b(?:\d{1,3}\.){3}\d{1,3}\b')
            self.assertNotIn('models/', text)


    def fixture(self):
        root = self.output/'interfaces'
        shutil.copytree(ROOT/'devices', root/'devices')
        shutil.copytree(ROOT/'tech', root/'tech')
        (root/'models/lib').mkdir(parents=True)
        for library, sections in independent_libraries().items():
            lines = []
            for section, info in sections.items():
                lines.append('.lib ' + section)
                lines += ['.model ' + name + ' nmos' for name in sorted(info['models'])]
                for name, (pins, params) in info['subckts'].items():
                    lines.append('.subckt ' + name + ' ' + ' '.join(pins) +
                                 ' params: ' + ' '.join(n+'=1' for n in params))
                    lines.append('.ends ' + name)
                lines.append('.endl ' + section)
            (root/'models/lib'/library).write_text('\n'.join(lines)+'\n')
        return root

    def test_each_bound_and_invalid_values(self):
        self.enterContext(patch.object(sys.modules[__name__], 'specs', reuse_specifications(specs)))
        for name, contract, flavor in self.cases():
            text = (self.dest/(name+'.sym')).read_text()
            nets = {t['name']: 'net_'+t['name'] for t in contract['terminals']}
            for connection in connections(contract):
                values = next(points(contract, connection))
                for parameter, spec in specs(contract, connection).items():
                    if spec['type'] == 'enum':
                        invalid = ['unknown', None]
                    else:
                        low, high, grid = (spec[k] for k in ('min', 'max', 'grid'))
                        invalid = [low-grid, high+grid, low+grid/2,
                                   high-grid/2, True, None, '1',
                                   float('nan'), float('inf')]
                        if spec['type'] == 'integer':
                            invalid.append(low+Decimal('0.5'))
                        # At each bound and one grid step inward, legal values
                        # must agree too (MOM connections may constrain top).
                        for value in (low, low+grid, high-grid, high):
                            candidate = dict(values, **{parameter: value})
                            if ('connections' in contract and candidate['top'] not in
                                    contract['connections'][candidate['bottom']]):
                                with self.assertRaises(ValueError):
                                    expand(text, contract, candidate, nets)
                                continue
                            if 'connections' in contract and parameter == 'top':
                                # Changing a legal stack can raise its L minimum.
                                candidate['L'] = specs(contract, (candidate['bottom'], value))['L']['min']
                            self.assertEqual(expand(text, contract, candidate, nets),
                                             expected(contract, candidate, nets, flavor))
                    for value in invalid:
                        with self.subTest(symbol=name, connection=connection, parameter=parameter, bad=value):
                            with self.assertRaises(ValueError):
                                expand(text, contract, dict(values, **{parameter: value}), nets)
                with self.assertRaises(ValueError):
                    expand(text, contract, dict(values, unknown=1), nets)
                for parameter in values:
                    with self.assertRaises(ValueError):
                        expand(text, contract, {k: v for k, v in values.items() if k != parameter}, nets)
        mom = all_contracts()['cap_mom']
        text = (self.dest/'cap_mom.sym').read_text()
        for bottom in mom['parameters']['bottom']['values']:
            for top in range(1, 7):
                if top not in mom['connections'][bottom]:
                    with self.assertRaises(ValueError):
                        expand(text, mom, dict(bottom=bottom, top=top, fingers=2, L=50000),
                               {'A': 'a', 'B': 'b'})

    def test_symbol_mutation_controls(self):
        for name, contract, flavor in self.cases():
            text = (self.dest/(name+'.sym')).read_text()
            first, second = [t['name'] for t in contract['terminals'][:2]]
            swapped = text.replace('name='+first+' dir=', 'name=SWAP dir=')
            swapped = swapped.replace('name='+second+' dir=', 'name='+first+' dir=')
            swapped = swapped.replace('name=SWAP dir=', 'name='+second+' dir=')
            with self.assertRaises(AssertionError):
                self.assert_contract(swapped, contract, flavor)
            # Drop one emitted parameter while retaining its template default.
            fmt, _, _ = parse(text)
            shortened = ' '.join(fmt.split()[:-1])
            with self.assertRaises(AssertionError):
                self.assert_contract(text.replace('format="'+fmt+'"', 'format="'+shortened+'"'),
                                     contract, flavor)
        contract = all_contracts()['res_poly']
        text = (self.dest/'res_poly.sym').read_text().replace('template="name=X1 W=100',
                                                            'template="name=X1 W=97.5')
        with self.assertRaises(ValueError):
            template_values(text, contract)

    def test_library_interface_mutation_controls(self):
        root = self.fixture()
        generate(self.output/'fixture-valid', root)
        mutations = [
            ('zpdk45_mc.lib', 'as=1', 'unknown=1'),
            ('zpdk45_mc.lib', 'as=1 ', ''),
            ('zpdk45_passive.lib', 'params: w=1 l=1', 'params: w=1 l=1 as=1 ad=1 ps=1 pd=1'),
            ('zpdk45_passive.lib', '.subckt res_poly a b', '.subckt res_poly b a'),
            ('zpdk45_passive.lib', 'params: w=1 l=1', 'params: w=1'),
            ('zpdk45_mc.lib', '.subckt nfet_core_x d g s b', '.subckt nfet_core_x g d s b'),
            ('zpdk45_corner.lib', 'params: w=1 l=1 nf=1 m=1', 'params: w=1 l=1 nf=1'),
            ('zpdk45_mc.lib', '.subckt pfet_core_x ', '.subckt missing_wrapper '),
            ('zpdk45.lib', '.model pfet_core ', '.model absent_model '),
        ]
        for library, old, new in mutations:
            path = root/'models/lib'/library
            original = path.read_text()
            self.assertIn(old, original)
            path.write_text(original.replace(old, new, 1))
            with self.subTest(library=library, mutation=new):
                with self.assertRaises(ValueError):
                    generate(self.output/'bad-interface', root)
            path.write_text(original)
        path = root/'devices/res_poly.json'
        contract = json.loads(path.read_text())
        contract['parameters']['W']['min'] = contract['parameters']['W']['max']+100
        path.write_text(json.dumps(contract))
        with self.assertRaises(ValueError):
            generate(self.output/'empty-range', root)
        self.assertFalse((self.output/'empty-range').exists())

    def test_optional_geometry_leaves_symbols_and_selectors_identical(self):
        root = self.fixture()
        current = generate(self.output/'geometry-interface', root)
        for library in ('zpdk45_mc.lib', 'zpdk45_corner.lib'):
            path = root/'models/lib'/library
            path.write_text(path.read_text().replace(' as=1 ad=1 ps=1 pd=1', ''))
        previous = generate(self.output/'previous-interface', root)
        self.assertEqual({p.name: p.read_bytes() for p in current.glob('*.sym')},
                         {p.name: p.read_bytes() for p in previous.glob('*.sym')})

    def test_selector_path_mutation_controls(self):
        for path in ('/absolute/zpdk45.lib', '../../../models/lib/zpdk45.lib',
                     'models/lib/zpdk45.lib', 'zpdk45 lib', 'zpdk45.lib\n',
                     '$env(OTHER)', 'zpdk45.lib;exec', '../zpdk45.lib'):
            with self.assertRaises(ValueError):
                selector({'tt': {'nfet_core'}}, 'tt', path)
        text = (self.dest/'model_selector_zpdk45_tt.sym').read_text()
        good = '$env(PDK_ROOT)/$env(PDK)/libs.tech/xschem/zpdk45/selector.tcl'
        for path in ('/absolute/zpdk45.lib', '../../../models/lib/zpdk45.lib'):
            with self.assertRaises(ValueError):
                expand_selector(text.replace(good, path), {}, independent_libraries())
        with self.assertRaises(ValueError):
            expand_selector(text.replace('zpdk45.lib tt]', 'zpdk45.lib absent]'), {}, independent_libraries())

    def test_symbolic_bounds_and_bottom_mapping(self):
        cs = all_contracts()
        for name in ('dio_np', 'dio_pn'):
            resolved = resolved_specifications(cs[name])
            self.assertEqual(resolved['W']['max'], specs(cs[name])['W']['max'])
            maximum = DiodeInputs().resolve({'tap_reach_maximum': True})
            self.assertEqual(resolved['W']['max'], Decimal(maximum.numerator)/maximum.denominator)
        mom = cs['cap_mom']
        mapping = metal_indices(mom)
        self.assertEqual(len(mapping), len(set(mapping.values())))
        self.assertEqual(mapping, {v: int(v.removeprefix('metal'))
                                   for v in mom['parameters']['bottom']['values']})
        self.assertEqual(len(connections(mom)), 10)
        for connection in connections(mom):
            resolved = resolved_specifications(mom, connection=connection)
            self.assertEqual(resolved['L']['min'], specs(mom, connection)['L']['min'])
            resolver = PassiveInputs(ROOT, *connection)
            minimum = resolver.resolve({'mom_minimum': True})
            self.assertEqual(resolved['L']['min'], Decimal(minimum.numerator)/minimum.denominator)
        invalid = copy.deepcopy(mom)
        invalid['parameters']['bottom']['values'].append('metal1')
        with self.assertRaises(ValueError):
            metal_indices(invalid)
        invalid = copy.deepcopy(mom)
        invalid['connections']['metal1'].remove(2)
        with self.assertRaises(ValueError):
            resolved_specifications(invalid)

    def test_section_discovery_and_empty_section_control(self):
        root = self.fixture()
        path = root/'models/lib/zpdk45_mc.lib'
        original = path.read_text()
        path.write_text(original + '.lib added\n.lib zpdk45.lib tt\n'
                        '.subckt nfet_core_x d g s b w=1 l=1 nf=1 m=1\n.ends\n'
                        '.subckt pfet_core_x d g s b w=1 l=1 nf=1 m=1\n.ends\n.endl added\n')
        dest = generate(self.output/'added-section', root)
        self.assertTrue((dest/'model_selector_zpdk45_mc_added.sym').is_file())
        self.assertEqual(set(discover(root)['zpdk45_mc.lib']), {'tt', 'tt_mc', 'ss_mc', 'ff_mc', 'fs_mc', 'sf_mc', 'added'})
        path.write_text(original + '.lib empty\n.endl empty\n')
        with self.assertRaises(ValueError):
            generate(self.output/'empty-section', root)

    def test_var_nmos_interface_and_missing_library_control(self):
        var = all_contracts()['var_nmos']
        self.assert_contract((self.dest/'var_nmos.sym').read_text(), var, 'passive')
        root = self.fixture()
        (root/'models/lib/zpdk45_varactor.lib').unlink()
        with self.assertRaisesRegex(ValueError, 'no library subckt'):
            passive_symbol(var, discover(root), root)
        dest = generate(self.output/'var-missing', root)
        self.assertFalse((dest/'var_nmos.sym').exists())

    def test_new_contract_and_enum_are_discovered(self):
        root = self.output/'new-input'
        shutil.copytree(ROOT/'devices', root/'devices')
        shutil.copytree(ROOT/'tech', root/'tech')
        (root/'models/lib').mkdir(parents=True)
        (root/'models/lib/zpdk45.lib').write_text('.lib present\n.model nfet_core.1 nmos\n.model pfet_core.1 pmos\n.endl present\n')
        contract = copy.deepcopy(self.contracts[0])
        contract.update(name='synthetic_contract', release='v0.5')
        contract['parameters']['variant'] = {'type':'enum','unit':None,'values':['first','second']}
        (root/'devices/synthetic_contract.json').write_text(json.dumps(contract))
        dest = generate(self.output/'new-output', root=root)
        self.assert_contract((dest/'synthetic_contract_unchecked.sym').read_text(), contract)
        for invalid in ('.lib tt\n', '.model stray nmos\n', '.lib tt\n.lib tt\n'):
            path = self.output/'malformed.lib'; path.write_text(invalid)
            with self.assertRaises(ValueError):
                library_names(path)
