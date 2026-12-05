# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the shipped interface and reject deliberate contract defects."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from generators.sram.contract import CONTRACT_PATH, load_contract, member_names, resolve_member
from generators.sram.family import FAMILY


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
        self.assertEqual(contract.sha256, '1f8de942626d3e4b60bd39c14c20fc5e1b4beec0984757058383031e798521de')
        self.assertEqual(contract.raw, raw)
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

    def test_named_members_resolve_to_fixed_ordered_interfaces(self):
        cases = (
            ('ZPDK45_SRAM_4X2', 'libs.ref/zpdk45_sram/', 4, 2,
             'A[1] A[0] DIN[1] DIN[0] DOUT[1] DOUT[0]'),
            ('ZPDK45_SRAM_8X2', 'libs.ref/zpdk45_sram_8x2/', 8, 2,
             'A[2] A[1] A[0] DIN[1] DIN[0] DOUT[1] DOUT[0]'),
            ('ZPDK45_SRAM_8X4', 'libs.ref/zpdk45_sram_8x4/', 8, 4,
             'A[2] A[1] A[0] DIN[3] DIN[2] DIN[1] DIN[0] DOUT[3] DOUT[2] DOUT[1] DOUT[0]'),
        )
        legacy = load_contract()
        self.assertEqual(member_names(), tuple(case[0] for case in cases))
        for master, library, words, width, buses in cases:
            with self.subTest(master=master):
                contract = resolve_member(master)
                self.assertEqual(contract.raw, resolve_member(master).raw)
                self.assertEqual(contract.sha256, hashlib.sha256(contract.raw).hexdigest())
                self.assertEqual(contract.terminals, tuple(f'CLK CS WE {buses} VDD VSS'.split()))
                self.assertEqual(contract.data['master'], master)
                self.assertEqual(contract.data['library'], library)
                self.assertEqual(contract.data['words'], words)
                self.assertEqual(contract.data['bits_per_word'], width)
                self.assertEqual(contract.data['ports_in_order'][5]['max_capacitance_ff'], 4)
                for field in ('sample', 'modes', 'timing', 'initial', 'address_encoding', 'data_mapping'):
                    self.assertEqual(contract.data[field], legacy.data[field])
                self.path.write_bytes(contract.raw)
                self.assertEqual(load_contract(self.path), contract)
                self.path.write_bytes(contract.raw + b'\n')
                alternate = load_contract(self.path)
                self.assertEqual(alternate.data, contract.data)
                self.assertEqual(alternate.sha256, hashlib.sha256(contract.raw + b'\n').hexdigest())
                with self.assertRaises(TypeError):
                    contract.data['ports_in_order'][3]['range'][0] = 0
        self.assertEqual(resolve_member('ZPDK45_SRAM_4X2'), legacy)

    def test_rejects_unknown_member_and_defective_catalog(self):
        for master in ('ZPDK45_SRAM_8X3', '8x2', None):
            with self.subTest(master=master), self.assertRaisesRegex(ValueError, 'Unknown SRAM master'):
                resolve_member(master)
        legacy, narrow, wide = FAMILY
        for bad, error in (
            (narrow, 'Duplicate SRAM master'),
            (wide._replace(library=narrow.library), 'Duplicate SRAM library identity'),
            (wide._replace(bits_per_word=2), 'master/shape disagreement'),
        ):
            with self.subTest(error=error), patch('generators.sram.contract.FAMILY', (legacy, narrow, bad)):
                with self.assertRaisesRegex(ValueError, error):
                    resolve_member(narrow.master)

    def test_rejects_hand_authored_resolved_contract_defects(self):
        raw = resolve_member('ZPDK45_SRAM_8X2').raw
        for field, value, error in (
            ('bits_per_word', 3, 'Unsupported SRAM shape'),
            ('banks', 2, 'Unsupported SRAM shape'),
            ('ports', 2, 'Unsupported SRAM shape'),
            ('master', 'ZPDK45_SRAM_8X4', 'master/shape disagreement'),
            ('master', 'NOVEL_SRAM', 'Unknown SRAM master'),
            ('library', 'libs.ref/zpdk45_sram_8x4/', 'differs from catalog member'),
            ('version', 1, 'Unsupported SRAM shape'),
        ):
            with self.subTest(field=field, value=value):
                self.data = json.loads(raw)
                self.data[field] = value
                if field == 'bits_per_word':
                    self.data['master'] = 'ZPDK45_SRAM_8X3'
                    for role in ('write_data', 'read_data'):
                        self.port(role).update(width=3, range=[2, 0])
                self.assert_refused(error)
        self.data = json.loads(raw)
        self.port('word_address')['range'] = [0, 2]
        self.assert_refused('bus range must be descending')
        self.data = json.loads(raw)
        ports = self.data['ports_in_order']
        ports[1], ports[2] = ports[2], ports[1]
        self.assert_refused('differs from catalog member')

    def test_legacy_json_cannot_claim_another_catalog_shape(self):
        self.data['master'] = 'ZPDK45_SRAM_8X2'
        self.assert_refused('master/shape disagreement')
        self.data['master'] = 'ZPDK45_SRAM_8X3'
        self.assert_refused('Unknown SRAM master')
