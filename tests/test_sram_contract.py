# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the shipped interface and reject deliberate contract defects."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from generators.sram.contract import CONTRACT_PATH, load_contract


class SramContractTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory())
        self.path = Path(scratch) / 'macro.json'
        self.data = json.loads(CONTRACT_PATH.read_bytes())

    def load_copy(self):
        self.path.write_text(json.dumps(self.data), encoding='utf-8')
        return load_contract(self.path)

    def assert_refused(self, error):
        with self.assertRaisesRegex(ValueError, error):
            self.load_copy()

    def port(self, role):
        return next(port for port in self.data['ports_in_order'] if port['role'] == role)

    def pin(self, role):
        return self.port(role)['name']

    def mode(self, name):
        return next(mode for mode in self.data['modes'] if mode['name'] == name)

    def expected_bits(self, port, bit_format):
        name = port['name']
        if port['width'] == 1:
            return (name,)
        return tuple(bit_format % (name, index) for index in reversed(range(port['width'])))

    def test_shipped_interface_and_digest(self):
        contract = load_contract()
        self.assertEqual(contract.data['version'], 1)
        expected = {port['name']: self.expected_bits(port, self.data['scalar_bit_format'])
                    for port in self.data['ports_in_order']}
        self.assertEqual(contract.port_bits, expected)
        self.assertEqual(contract.terminals, tuple(bit for bits in expected.values() for bit in bits))
        self.assertEqual(len(contract.terminals), 11)
        raw = CONTRACT_PATH.read_bytes()
        self.assertEqual(contract.sha256, hashlib.sha256(raw).hexdigest())
        self.path.write_bytes(raw + b'\n')
        copy = load_contract(self.path)
        self.assertEqual(copy.data, contract.data)
        self.assertNotEqual(copy.sha256, contract.sha256)

    def test_terminal_order_and_bit_spelling_come_from_the_file(self):
        ports = self.data['ports_in_order']
        old_format = self.data['scalar_bit_format']
        bit_format = '%s[%d]' if old_format == '%s<%d>' else '%s<%d>'
        replacements = {old: new for port in ports
                        for old, new in zip(self.expected_bits(port, old_format),
                                            self.expected_bits(port, bit_format), strict=True)}
        timing = self.data['timing']
        for entries, key in ((timing['propagation'], 'to'), (timing['input_checks'], 'pin')):
            for entry in entries:
                entry[key] = replacements.get(entry[key], entry[key])
        self.port('primary_power')['name'] += '_alternate'
        ports.reverse()
        self.data['scalar_bit_format'] = bit_format
        contract = self.load_copy()
        self.assertEqual(contract.terminals, tuple(
            bit for port in ports for bit in self.expected_bits(port, bit_format)
        ))

    def test_sampling_and_timing_share_the_declared_edge(self):
        edge = 'falling' if self.data['sample']['edge'] == 'rising' else 'rising'
        self.data['sample']['edge'] = edge
        timing = self.data['timing']
        for arc in timing['propagation']:
            arc['type'] = f'{edge}_edge'
        timing['input_check_types'] = [f'setup_{edge}', f'hold_{edge}']
        self.assertEqual(self.load_copy().data['sample']['edge'], edge)

    def test_unsupported_revision(self):
        for value in (2, True, 1.0, '1'):
            with self.subTest(value=value):
                self.data['version'] = value
                self.assert_refused('Unsupported SRAM contract revision')

    def test_unsupported_shape(self):
        for key, value in (('banks', 2), ('ports', 2), ('words', 8), ('bits_per_word', 1)):
            with self.subTest(key=key):
                original = self.data[key]
                self.data[key] = value
                self.assert_refused('Unsupported SRAM shape')
                self.data[key] = original

    def test_duplicate_port_name(self):
        name = self.pin('select')
        self.port('write_enable')['name'] = name
        self.assert_refused(f'Duplicate port name {name}')

    def test_duplicate_port_role(self):
        self.port('write_enable')['role'] = 'select'
        self.assert_refused('duplicate port role select')

    def test_duplicate_expanded_terminal(self):
        self.port('clock')['name'] = f'{self.pin("word_address")}0'
        self.data['scalar_bit_format'] = '%s%d'
        self.assert_refused('Duplicate scalar terminal')

    def test_read_data_requires_a_positive_finite_load_limit(self):
        output = self.port('read_data')
        self.assertEqual(output.pop('max_capacitance_ff'), 4)
        self.assert_refused('maximum capacitance')
        for value in (True, '4', 0, -2, float('inf'), float('nan')):
            with self.subTest(value=value):
                output['max_capacitance_ff'] = value
                self.assert_refused('maximum capacitance')

    def test_bad_bus_endpoints(self):
        for endpoints in ([0, 1], [2, 0], [2, 1], [1, 0, 0], [True, False], None):
            with self.subTest(endpoints=endpoints):
                self.port('write_data')['range'] = endpoints
                self.assert_refused('bus range must be descending')

    def test_bad_address_width(self):
        self.port('word_address').update(width=3, range=[2, 0])
        self.assert_refused('depth 4 requires 2 address bits')

    def test_missing_rail(self):
        for role in ('primary_power', 'primary_ground'):
            with self.subTest(role=role):
                ports = self.data['ports_in_order']
                index = ports.index(self.port(role))
                removed = ports.pop(index)
                self.assert_refused(f'Missing supply rail roles: {role}')
                ports.insert(index, removed)

    def test_overlapping_modes(self):
        self.mode('read')['when'] = self.mode('write')['when']
        self.assert_refused('Modes .* overlap')

    def test_incomplete_modes(self):
        self.mode('idle')['when'] += f' & {self.pin("write_enable")}'
        self.assert_refused('Incomplete SRAM modes')

    def test_swapped_read_and_write_predicates(self):
        read, write = self.mode('read'), self.mode('write')
        read['when'], write['when'] = write['when'], read['when']
        self.assert_refused('conflicts with control active levels')

    def test_unresolved_mode_condition(self):
        self.mode('read')['when'] += ' & NO-SUCH-PIN'
        self.assert_refused('Unresolvable control condition')

    def test_output_arc_in_write_mode(self):
        arcs = self.data['timing']['propagation']
        arcs.append(dict(arcs[0], mode='write'))
        self.assert_refused('Output arc .* only allowed in read mode.*write')

    def test_unresolvable_output_endpoint(self):
        output = self.pin('read_data')
        out_of_range = self.data['scalar_bit_format'] % (output, self.port('read_data')['width'])
        for endpoint in (out_of_range, f'{output}-unknown[*]', output, f'{self.pin("write_data")}[*]'):
            with self.subTest(endpoint=endpoint):
                self.data['timing']['propagation'][0]['to'] = endpoint
                self.assert_refused('Unresolvable timing endpoint')

    def test_partial_output_coverage(self):
        arc = self.data['timing']['propagation'][0]
        bits = self.expected_bits(self.port('read_data'), self.data['scalar_bit_format'])
        self.data['timing']['propagation'] = [dict(arc, to=bits[0])]
        self.assert_refused('Propagation arcs must cover every output bit')

    def test_unresolvable_input_endpoint(self):
        output_bit = self.expected_bits(self.port('read_data'), self.data['scalar_bit_format'])[0]
        for endpoint in ('NO-SUCH-PIN', f'{self.pin("select")}[*]', output_bit, self.pin('clock')):
            with self.subTest(endpoint=endpoint):
                self.data['timing']['input_checks'][0]['pin'] = endpoint
                self.assert_refused('Unresolvable timing endpoint')

    def test_unresolvable_timing_clock(self):
        self.data['timing']['related_pin'] = self.pin('select')
        self.assert_refused('Timing related pin must resolve to the sample clock')

    def test_unresolvable_input_check_mode(self):
        check = self.data['timing']['input_checks'][0]
        self.data['timing']['input_checks'][0] = {'pin': check['pin'], 'modes': ['read', 'WRITE']}
        self.assert_refused('Unresolvable input check modes')

    def test_unknown_input_check_predicate(self):
        check = self.data['timing']['input_checks'][0]
        self.data['timing']['input_checks'][0] = {'pin': check['pin'], 'when': self.pin('word_address')}
        self.assert_refused('Unresolvable control condition')

    def test_unsatisfiable_input_check_predicate(self):
        check = self.data['timing']['input_checks'][0]
        select = self.pin('select')
        self.data['timing']['input_checks'][0] = {'pin': check['pin'], 'when': f'{select} & !{select}'}
        self.assert_refused('Unsatisfiable control condition')

    def test_ambiguous_input_check_condition(self):
        check = self.data['timing']['input_checks'][0]
        check.update(when='always', modes=['read'])
        self.assert_refused('exactly one of modes or when')

    def test_arc_edge_must_match_sampling(self):
        wrong_edge = 'falling_edge' if self.data['sample']['edge'] == 'rising' else 'rising_edge'
        self.data['timing']['propagation'][0]['type'] = wrong_edge
        self.assert_refused('Output arc .* must use the sample edge')

    def test_duplicate_json_field(self):
        raw = json.dumps(self.data)
        self.path.write_text('{"version": 1, ' + raw[1:], encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Duplicate JSON field.*version'):
            load_contract(self.path)
