# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Follow the unloaded coupon's resolved oxide properties to row 04."""

from decimal import Decimal
from itertools import takewhile
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
WIDTH, LENGTH = 1000, 180
NANO = Decimal('1e-9')
POSITIVE_INTEGER = r'[1-9][0-9]*'
# The installed sweep sends widths on the 2.5 nm grid as floats.
NUMBER_SYNTAX = {
    'w': rf'{POSITIVE_INTEGER}(?:\.[05])?n',
    'l': rf'{POSITIVE_INTEGER}n',
    'nf': '1',
    'm': '1',
    'TOXE reference': rf'{POSITIVE_INTEGER}e-9',
    'EPSROX reference': rf'{POSITIVE_INTEGER}\.[0-9]',
}
PROPERTY = r'@xdut:[a-z][a-z0-9_]*\[[a-z][a-z0-9_]*\]'
DIFFERENCE = re.compile(rf'({PROPERTY})[ \t]+-[ \t]+(\S+)')
OXIDE_FIELDS = (('dtox', 'TOXE'), ('deps', 'EPSROX'))


def coupon_number(field, token):
    if not re.fullmatch(NUMBER_SYNTAX[field], token):
        raise ValueError(f'unsupported coupon number for {field}: {token!r}')
    if token.endswith('n'):
        return Decimal(token[:-1]) * NANO
    return Decimal(token)


def only(candidates, description):
    if len(candidates) != 1:
        raise ValueError(f'{description}: expected one, found {len(candidates)}')
    return candidates[0]


def coupon_geometry(text, wrapper):
    """Read the one X call and the commands reached before the first quit."""
    cards = [line.strip() for line in text.splitlines()[1:]
             if line.strip() and not line.lstrip().startswith('*')]
    control = only([i for i, line in enumerate(cards) if line == '.control'],
                   'unloaded coupon .control')
    call = only([line.split() for line in cards[:control]
                 if line[0].lower() in 'xm'], 'guarded Xdut call')
    if call[:6] != ['Xdut', 'd', 'g', 's', 'b', wrapper]:
        raise ValueError(f'guarded Xdut call: expected {wrapper} on d g s b')
    parameters = {}
    for field in call[6:]:
        key, _, token = field.partition('=')
        if key in parameters:
            raise ValueError(f'guarded Xdut call: repeated parameter {key}')
        if key not in ('w', 'l', 'nf', 'm'):
            raise ValueError(f'guarded Xdut call: unexpected parameter {key}')
        parameters[key] = coupon_number(key, token)
    if parameters != dict(w=WIDTH*NANO, l=LENGTH*NANO, nf=1, m=1):
        raise ValueError(f'guarded Xdut call: unexpected coupon geometry {parameters}')

    commands = list(takewhile(
        lambda line: line.split()[0].lower() not in ('quit', '.endc'), cards[control + 1:]))
    writes = []
    definitions = {name: [] for name, _ in OXIDE_FIELDS}
    for index, line in enumerate(commands):
        command, *args = line.split()
        if command.lower() == 'wrdata' and args:
            destination, *vectors = args
            if Path(destination.strip('"\'')).name == 'geometry.dat':
                writes.append((index, destination, vectors))
        if match := re.fullmatch(r'let[ \t]+([a-z][a-z0-9_]*)(.*)', line, re.IGNORECASE | re.ASCII):
            name = match[1].lower()
            if name in definitions:
                definitions[name].append((index, match[2].strip()))

    write_index, destination, vectors = only(writes, 'geometry.dat output')
    if destination != 'geometry.dat':
        raise ValueError(f'geometry.dat output: unexpected destination {destination!r}')
    expressions = {}
    for name, field in OXIDE_FIELDS:
        label = f'{field} acquisition'
        index, assignment = only(definitions[name], f'{label}: active {name} definition')
        if index >= write_index or not assignment.startswith('='):
            raise ValueError(f'{label}: expected {name} assignment before geometry.dat output')
        expressions[name] = assignment[1:].strip()
    return parameters, expressions, vectors


def compare_acquisition(text, contract, oxide):
    _, expressions, vectors = coupon_geometry(text, contract['spice_wrapper'])
    target = (Decimal(str(oxide['value'])) * NANO, Decimal(str(oxide['condition']['EPSROX'])))
    for offset, ((name, field), reference) in enumerate(zip(OXIDE_FIELDS, target, strict=True)):
        slot = len(vectors) - 2 + offset
        output = vectors[slot] if slot >= 0 else None
        if output != name:
            raise ValueError(f'{field} output field: expected {name} in geometry.dat, got {output!r}')
        property_name = f"@xdut:{contract['spice_model']}[{field.lower()}]"
        expression = expressions[name]
        match = DIFFERENCE.fullmatch(expression)
        if (not match or match[1] != property_name
                or coupon_number(f'{field} reference', match[2]) != reference):
            raise ValueError(f'{field} acquisition: expected {property_name} minus {reference}, got {expression!r}')


def resolved_difference(field, expression, resolved):
    """Evaluate only the literal and model-property subtraction used in this coupon."""
    if expression == '0':  # The deliberate constant-zero fault.
        return Decimal(0)
    if match := DIFFERENCE.fullmatch(expression):
        return resolved[match[1]] - coupon_number(f'{field} reference', match[2])
    raise ValueError(f'{field} acquisition: unsupported expression {expression!r}')


def write_data(directory, label, vectors, points):
    lines = [' '.join(['scale', *vectors])]
    lines.extend(' '.join(map(str, (index, *values))) for index, values in enumerate(points))
    (directory / (label + '.dat')).write_text('\n'.join(lines) + '\n')


def replace_line(text, original, replacement):
    lines = text.splitlines()
    index = only([i for i, line in enumerate(lines) if line == original], original)
    lines[index] = replacement
    return '\n'.join(lines) + '\n'


@unittest.skipUnless(kit_version() >= (1, 2), 'requires the 1.2 thick-oxide devices')
class DielectricReadbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from checks.models.thkox import bench, criteria
        from models.fit.thkox import inputs

        cls.bench, cls.criteria = bench, criteria
        cls.contracts = {p: inputs.contract(p) for p in 'np'}
        cls.tables = {p: json.loads((ROOT / inputs.frozen(p)[0]).read_bytes()) for p in 'np'}
        cls.oxide = {p: criteria.fit_rows(table)[0] for p, table in cls.tables.items()}

    def deck(self, polarity, *, width=WIDTH):
        bench = self.bench
        contract = self.contracts[polarity]
        devices = bench.circuit(contract, width, LENGTH, bench.libraries(ROOT / 'models/lib'))
        return bench.deck(contract, devices, self.oxide[polarity])

    def compare(self, polarity, text):
        compare_acquisition(text, self.contracts[polarity], self.oxide[polarity])

    def measure(self, polarity, text, shifted=None):
        bench = self.bench
        contract = self.contracts[polarity]
        oxide = self.oxide[polarity]
        resolved = {}
        for p, device in self.contracts.items():
            address = f"@xdut:{device['spice_model']}"
            resolved[address + '[toxe]'] = Decimal('3e-9')
            resolved[address + '[epsrox]'] = Decimal('4.1' if p == shifted else '3.9')

        def execute(_executable, directory, issued):
            parameters, expressions, vectors = coupon_geometry(issued, contract['spice_wrapper'])
            directory.mkdir()
            geometry = dict(parameters)
            totals = bench.measure_junctions(polarity + 'fet_core', WIDTH, 1, length=LENGTH)['totals']
            for pin, group in totals.items():
                geometry['a' + pin.lower()] = group['area_um2'] * 1e-12
                geometry['p' + pin.lower()] = (group['gate_um'] + group['isolation_um']) * 1e-6
            values = {f'@m.xdut.m1[{name}]': value for name, value in geometry.items()}
            values.update((name, resolved_difference(field, expressions[name], resolved))
                          for name, field in OXIDE_FIELDS)
            write_data(directory, 'geometry', vectors, [[values[name] for name in vectors]])

            # Supply valid nominal bias points outside the oxide measurement.
            bias = contract['bench']
            supply = Decimal(str(bias['supply_V']))
            source = Decimal(str(bias['source_and_body_V']))
            other_vectors = bench.VOLTAGES + bench.BRANCHES + bench.DYNAMIC
            for label, _, points in bench.sweeps(contract):
                rows = ([source + d, source + g, source, source, supply, bias['temperature_C'],
                         *([0] * (len(bench.BRANCHES) + len(bench.DYNAMIC)))] for g, d in points)
                write_data(directory, label, other_vectors, rows)
            return 0, ''

        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='oxide-readback-', dir=build) as scratch:
            with patch.object(bench, 'execute', side_effect=execute):
                _, settings, _ = bench.measure(None, Path(scratch) / 'coupon', contract, text,
                                               WIDTH, LENGTH, oxide)
        return self.criteria.check_nominal(self.tables[polarity], {}, settings, {})

    def assert_row04(self, polarity, rows, epsrox, status):
        identity = polarity.upper() + '-TO-04'
        self.assertEqual(rows[identity, None, None],
                         dict(status=status, values=dict(TOXE_nm=Decimal('3'), EPSROX=Decimal(epsrox))),
                         identity)

    def test_generated_coupon_observes_both_resolved_properties(self):
        for p in 'np':
            with self.subTest(polarity=p):
                self.compare(p, self.deck(p))
                self.compare(p, self.deck(p, width=float(WIDTH)))

    def test_resolved_permittivity_shift_fails_only_its_own_row(self):
        decks = {p: self.deck(p) for p in 'np'}
        for shifted in (None, 'n', 'p', None):
            for p, text in decks.items():
                with self.subTest(shifted=shifted, polarity=p):
                    if shifted == p:
                        epsrox, status = '4.1', 'fail'
                    else:
                        epsrox, status = '3.9', 'pass'
                    self.assert_row04(p, self.measure(p, text, shifted), epsrox, status)

    def test_zero_acquisition_hides_shift_but_fails_comparison(self):
        for p in 'np':
            with self.subTest(polarity=p):
                text = self.deck(p)
                _, expressions, _ = coupon_geometry(text, self.contracts[p]['spice_wrapper'])
                original = 'let deps = ' + expressions['deps']
                changed = replace_line(text, original, '* ' + original + '\nlet deps = 0')
                self.assert_row04(p, self.measure(p, changed, p), '3.9', 'pass')
                model = self.contracts[p]['spice_model']
                property_name = re.escape(f'@xdut:{model}[epsrox]')
                diagnostic = rf"^EPSROX acquisition: expected {property_name} minus .+, got '0'$"
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.compare(p, changed)
                self.compare(p, text)
                self.assert_row04(p, self.measure(p, text, p), '4.1', 'fail')

    def test_second_thickness_vector_fails_permittivity_output_comparison(self):
        for p in 'np':
            with self.subTest(polarity=p):
                text = self.deck(p)
                _, _, vectors = coupon_geometry(text, self.contracts[p]['spice_wrapper'])
                output = 'wrdata geometry.dat ' + ' '.join(vectors)
                changed = replace_line(text, output, 'wrdata geometry.dat ' + ' '.join([*vectors[:-1], 'dtox']))
                with self.assertRaisesRegex(ValueError, r"EPSROX output field: expected deps.*got 'dtox'"):
                    self.compare(p, changed)
                with self.assertRaisesRegex(ValueError, 'geometry: missing points or vectors'):
                    self.measure(p, changed, p)
                self.compare(p, text)
                self.assert_row04(p, self.measure(p, text), '3.9', 'pass')

    def test_active_definition_and_geometry_output_must_be_unique_and_ordered(self):
        text = self.deck('n')
        _, expressions, vectors = coupon_geometry(text, self.contracts['n']['spice_wrapper'])
        definition = 'let deps = ' + expressions['deps']
        output = 'wrdata geometry.dat ' + ' '.join(vectors)
        for changed, diagnostic in (
            (replace_line(text, definition, '* ' + definition), 'EPSROX acquisition:.*found 0'),
            (replace_line(text, definition, definition + '\nlet deps = 0'), 'EPSROX acquisition:.*found 2'),
            (replace_line(text, definition, '* ' + definition).replace('quit\n', 'quit\n' + definition + '\n'),
             'EPSROX acquisition:.*found 0'),
            (replace_line(replace_line(text, definition, '* ' + definition), output, output + '\n' + definition),
             'EPSROX acquisition:.*before geometry.dat output'),
            (replace_line(text, output, output + '\nwrdata geometry.dat'), 'geometry.dat output:.*found 2'),
            (replace_line(text, output, '* ' + output + '\nwrdata transfer.dat ' + ' '.join(vectors)),
             'geometry.dat output:.*found 0'),
        ):
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(ValueError, diagnostic):
                self.compare('n', changed)

    def test_refuses_wrong_model_and_thickness_reference(self):
        text = self.deck('n')
        own, other = (self.contracts[p]['spice_model'] for p in 'np')
        _, expressions, _ = coupon_geometry(text, self.contracts['n']['spice_wrapper'])
        deps = 'let deps = ' + expressions['deps']
        dtox = 'let dtox = ' + expressions['dtox']
        for original, replacement, diagnostic in (
            (deps, deps.replace(own, other), 'EPSROX acquisition'),
            (deps, deps.replace('[epsrox]', '[toxe]'), 'EPSROX acquisition'),
            (deps, deps.rsplit(' ', 1)[0] + ' 4.1', 'EPSROX acquisition'),
            (dtox, dtox.rsplit(' ', 1)[0] + ' 4e-9', 'TOXE acquisition'),
        ):
            with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, diagnostic):
                self.compare('n', replace_line(text, original, replacement))

    def test_refuses_duplicate_calls_and_non_emitted_parameter_spellings(self):
        text = self.deck('n')
        call = only([line for line in text.splitlines() if line.startswith('Xdut ')], 'Xdut')
        with self.assertRaisesRegex(ValueError, 'guarded Xdut call:.*found 2'):
            self.compare('n', replace_line(text, call, call + '\n' + call))
        with self.assertRaisesRegex(ValueError, 'guarded Xdut call: repeated parameter w'):
            self.compare('n', replace_line(text, call, call + ' w=1000n'))
        for field, original, spellings in (
            ('w', '1000n', ('1_000n', '１０００n', '1000nm', '{1000n}', 'NaN', '1000.',
                             '1000e0n', '+1000n', '1e3n', '0001000n', '1.000E-6')),
            ('l', '180n', ('180.0n',)),
            ('nf', '1', ('1.0',)),
            ('m', '1', ('01',)),
        ):
            for spelling in spellings:
                diagnostic = f'unsupported coupon number for {field}: {spelling!r}'
                with self.subTest(field=field, spelling=spelling), self.assertRaisesRegex(
                        ValueError, '^' + re.escape(diagnostic) + '$'):
                    changed = call.replace(f'{field}={original}', f'{field}={spelling}')
                    self.compare('n', replace_line(text, call, changed))

    def test_refuses_non_emitted_difference_references(self):
        text = self.deck('n')
        _, expressions, _ = coupon_geometry(text, self.contracts['n']['spice_wrapper'])
        for name, field, spelling in (('dtox', 'TOXE', '3.0e-9'), ('deps', 'EPSROX', '3.90')):
            original = 'let ' + name + ' = ' + expressions[name]
            changed = original.rsplit(' ', 1)[0] + ' ' + spelling
            diagnostic = f'unsupported coupon number for {field} reference: {spelling!r}'
            with self.subTest(field=field, spelling=spelling), self.assertRaisesRegex(
                    ValueError, '^' + re.escape(diagnostic) + '$'):
                self.compare('n', replace_line(text, original, changed))
