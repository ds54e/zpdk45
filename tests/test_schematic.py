# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Portable schematic generation and strict netlist checker controls."""
import copy
from contextlib import redirect_stdout
from decimal import Decimal
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from generators.klayout import pdk, release
from unittest.mock import Mock, patch

from generators.symbols import schematic
from generators.symbols import generate as symbols
from checks.schematic.installed import validate_kit
from checks.schematic.oracle import check_netlist, device_expected, swap_ds, check_ranges
from tests.test_symbols import points, connections, validate, parse, reuse_specifications

ROOT = Path(__file__).resolve().parents[1]


def shared_schematic_specifications():
    resolve = reuse_specifications(symbols.resolved_specifications)

    def specifications(contract, root=ROOT, connection=None):
        return resolve(contract, connection=connection, root=root)

    return patch.object(symbols, 'resolved_specifications', specifications)


class SchematicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        with shared_schematic_specifications():
            self.cases, self.symbol_dir = schematic.generate(self.root/'out')

    def test_inventory_and_determinism_privacy(self):
        counts = {'M': 0, 'X': 0, 'passive': 0}
        coil = release.includes('devices/ind_spiral.json')
        oxide = release.includes('devices/thkox')
        self.assertEqual(len(self.cases), 21 + 3 * coil + oxide)
        for case in self.cases:
            for record in case['instances']:
                counts[record['flavor']] += 1
                validate(symbols.all_contracts()[record['contract']], record['values'])
        self.assertEqual(counts, {'M': 20, 'X': 220 + 8 * oxide, 'passive': 34 + 6 * coil})
        schematic.generate(self.root/'other')
        for path in (self.root/'out').rglob('*'):
            if path.is_file():
                self.assertEqual(path.read_bytes(), (self.root/'other'/path.relative_to(self.root/'out')).read_bytes())
                text = path.read_text()
                for forbidden in (str(ROOT), str(self.root), '/'+ 'home'+'/', '/'+ 'tmp'+'/', 'localhost', 'http://', 'https://'):
                    self.assertNotIn(forbidden, text)
                self.assertNotRegex(text, r'\b(?:\d{1,3}\.){3}\d{1,3}\b')

    def test_range_samples_and_negative_controls(self):
        self.enterContext(shared_schematic_specifications())
        cs = symbols.all_contracts()
        for device in ('nfet_core', 'pfet_core', 'nfet_hvt', 'pfet_hvt', 'res_poly', 'cap_mom', 'dio_np', 'dio_pn', 'var_nmos'):
            contract = cs[device]
            for connection in connections(contract):
                for values in points(contract, connection):
                    schematic.validated_values(contract, values)
                specs = symbols.resolved_specifications(contract, connection=connection)
                values = {k: s['values'][0] if s['type'] == 'enum' else s['min'] for k, s in specs.items()}
                if connection:
                    values.update(bottom=connection[0], top=connection[1])
                for key, spec in specs.items():
                    bad = ['absent', None, True] if spec['type'] == 'enum' else [
                        spec['min']-spec['grid'], spec['max']+spec['grid'],
                        spec['min']+spec['grid']/2, Decimal('NaN'), Decimal('Infinity'), True, '90', None]
                    for value in bad:
                        with self.subTest(device=device, parameter=key, connection=connection, value=value):
                            with self.assertRaises((ValueError, TypeError)):
                                schematic.validated_values(contract, dict(values, **{key: value}))
                with self.assertRaises(ValueError):
                    schematic.validated_values(contract, dict(values, unknown=1))
                for key in values:
                    with self.assertRaises((ValueError, TypeError)):
                        schematic.validated_values(contract, {k: v for k, v in values.items() if k != key})

    def test_cli_width_above_maximum_no_schematic(self):
        spec = symbols.specifications(symbols.all_contracts()['nfet_core'])['W']
        output = self.root/'invalid'
        proc = subprocess.run([sys.executable, '-m', 'generators.symbols.schematic', '--out', str(output),
                               '--nfet-width', str(spec['max']+spec['grid'])], capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('out-of-range', proc.stderr)
        self.assertFalse(list(output.rglob('*.sch')))
        self.assertFalse(output.exists())

    def test_pin_labels_and_mutation(self):
        case = self.cases[0]
        text = (self.root/'out'/case['file']).read_text()
        for record in case['instances']:
            for net in record['nets'].values():
                self.assertEqual(text.count('lab='+net+'}'), 1)
        original = (self.symbol_dir/'nfet_core.sym').read_text()
        changed = swap_ds(original)
        self.assertNotEqual(changed, original)
        self.assertEqual(swap_ds(changed), original)
        self.assertEqual([line for line in changed.splitlines() if not line.startswith('B 5 ')],
                         [line for line in original.splitlines() if not line.startswith('B 5 ')])


    def test_strict_checker_and_faults(self):
        library_dir = self.root/'libraries'
        for case in self.cases:
            lines = [device_expected(r) for r in case['instances']]
            lib = '.lib '+str(library_dir/case['library'])+' '+case['section']
            text = '\n'.join(lines+[lib, '.end'])+'\n'
            self.assertTrue(check_netlist(text, case, library_dir))
            first = case['instances'][0]
            changed = copy.deepcopy(first)
            a, b = list(changed['nets'])[:2]
            changed['nets'][a], changed['nets'][b] = changed['nets'][b], changed['nets'][a]
            for bad in (text.replace(lines[0], device_expected(changed)),
                        text.replace(lines[0], lines[0].replace('=', '=@', 1)),
                        text.replace(lib, lib+'wrong'), text+lib+'\n',
                        text+lines[0]+'\n', text+'Rbad a b 1\n', text.replace('.end\n', ''),
                        text.replace(lines[0]+'\n', '')):
                self.assertFalse(check_netlist(bad, case, library_dir))
            if first['flavor'] in ('M', 'X'):
                width = re.search(r'\b[Ww]=(\S+)', lines[0])[1]
                quoted = text.replace('='+width+' ', "='"+width+"*1' ", 1)
                self.assertTrue(check_netlist(quoted, case, library_dir))
                self.assertFalse(check_netlist(text.replace('='+width+' ', "='exec*1' ", 1), case, library_dir))

    def test_range_metadata_is_contract_derived(self):
        cs = symbols.all_contracts()
        for case in self.cases:
            for record in case['instances']:
                text = (self.symbol_dir/record['symbol']).read_text()
                check_ranges(text, cs[record['contract']])
                changed = re.sub(r'(zpdk45_\w+_max=)\S+', r'\g<1>999999', text, count=1)
                self.assertNotEqual(text, changed)
                with self.assertRaisesRegex(ValueError, 'range differs'):
                    check_ranges(changed, cs[record['contract']])
                missing = re.sub(r'zpdk45_\w+_max=\S+\n', '', text, count=1)
                with self.assertRaises(ValueError):
                    check_ranges(missing, cs[record['contract']])

    def test_default_symbols_are_guarded_and_direct_form_named_unchecked(self):
        for c in symbols.contracts():
            default = (self.symbol_dir/(c['name']+'.sym')).read_text()
            self.assertIn('@pinlist '+c['spice_model']+'_x ', default)
            self.assertIn('name=X1', default)
            self.assertEqual(default, (self.symbol_dir/(c['name']+'_x.sym')).read_text())
            direct = (self.symbol_dir/(c['name']+'_unchecked.sym')).read_text()
            self.assertIn(' unchecked}', direct)
            self.assertIn('@pinlist '+c['spice_model']+' ', direct)
            self.assertIn('name=M1', direct)

    def test_bench_commands_and_package(self):
        from generators.symbols.schematic import bench_cases, install
        cases = bench_cases(self.symbol_dir)
        coil = release.includes('devices/ind_spiral.json')
        benches_expected = 64 + 6 * coil
        self.assertEqual(len(cases), benches_expected)
        passive = {}
        for case, meta, command in cases:
            self.assertEqual(len(case['instances']), 1)
            text = schematic.schematic(case, self.symbol_dir, commands=command)
            self.assertIn('name=X1', text)
            commands = (self.symbol_dir/command).read_text()
            self.assertIn('.control\n', commands)
            self.assertIn('.endc', commands)
            self.assertNotIn(meta['instance_line'], commands)
            self.assertNotIn('.lib ', commands)
            self.assertNotRegex(commands, r'(?m)^\.end$')
            if meta['flavor']=='passive':
                passive.setdefault(meta['contract'], set()).add(meta['section'])
                if meta['contract'] == 'ind_spiral':
                    self.assertEqual(meta['library'], 'zpdk45_inductor.lib')
        self.assertEqual(set(passive), {'res_poly', 'cap_mom', 'dio_np', 'dio_pn', 'var_nmos'} | ({'ind_spiral'} if coil else set()))
        self.assertEqual(passive.pop('var_nmos'), {'tt','ff','ss','fs','sf'})
        self.assertTrue(all(s == {'typ', 'high', 'low'} for s in passive.values()))
        if coil:
            build = ROOT/'build'
            build.mkdir(exist_ok=True)
            checkout = Path(self.enterContext(tempfile.TemporaryDirectory(dir=build, prefix='schematic-package-')))
            for name in ('tech', 'devices', 'models'):
                (checkout/name).symlink_to(ROOT/name, target_is_directory=True)
            out = checkout/'build/pdk'
            pdk.install_inputs(out, release.Projection(checkout/'tech'))
            installed = install(out, checkout)
        else:
            out = self.root/'pdk'
            installed = install(out)
        self.assertTrue((installed/'selector.tcl').is_file())
        benches = out/'libs.tech/ngspice/testbench/zpdk45'

        def assert_packaged_benches():
            self.assertEqual(len(list(benches.glob('*.sch'))), benches_expected)
            self.assertEqual(len(list(benches.glob('*.cir'))), benches_expected)
            for path in benches.glob('*.cir'):
                text = path.read_text()
                self.assertNotIn(str(ROOT), text)
                if coil:
                    self.assertNotIn(str(checkout), text)
                library = re.search(r'^\.lib (\S+)', text, re.M)[1]
                self.assertTrue((out/library).is_file())

        assert_packaged_benches()
        if not coil:
            return

        def validate():
            with tempfile.TemporaryDirectory(dir=out.parent, prefix='validate-') as folder:
                work = Path(folder)
                validate_kit(checkout, work, copy_to=work/'staged')

        def refuse(*paths):
            with self.assertRaises(AssertionError) as error:
                validate()
            diagnoses = ['Installed kit file differs from source: build/pdk/' + path.relative_to(out).as_posix()
                         for path in paths]
            self.assertIn(str(error.exception), diagnoses)

        validate()

        default = benches/'ind_spiral__typ__default__dc_current.cir'
        maximum = benches/'ind_spiral__typ__maximum_span_turns__dc_current.cir'
        original_default, original_maximum = default.read_bytes(), maximum.read_bytes()
        self.assertNotEqual(original_default, original_maximum)
        try:
            default.write_bytes(original_maximum)
            maximum.write_bytes(original_default)
            assert_packaged_benches()
            refuse(default, maximum)
            default.write_bytes(original_default)
            refuse(maximum)
            maximum.write_bytes(original_maximum)
            default.write_bytes(original_maximum)
            refuse(default)
        finally:
            default.write_bytes(original_default)
            maximum.write_bytes(original_maximum)
        validate()

        instance = next(line for line in original_default.splitlines() if line.startswith(b'X1 '))
        turns = re.search(rb'\bN=[0-9]+\b', instance)[0]
        high = benches/'ind_spiral__high__default__dc_current.cir'
        original_high = high.read_bytes()
        high_instance = next(line for line in original_high.splitlines() if line.startswith(b'X1 '))
        high_turns = re.search(r'\bN=[0-9]+\b', high_instance.decode('ascii'))[0]
        unicode_turns = high_turns.translate(str.maketrans('0123456789', '٠١٢٣٤٥٦٧٨٩'))
        unicode_instance = high_instance.replace(high_turns.encode('ascii'), unicode_turns.encode('utf-8'))
        for path, clean, damaged in (
                (default, original_default, original_default.replace(instance, instance + b' ' + turns)),
                (high, original_high, original_high.replace(high_instance, unicode_instance))):
            with self.subTest(deck=path.name):
                self.assertNotEqual(damaged, clean)
                try:
                    path.write_bytes(damaged)
                    refuse(path)
                finally:
                    path.write_bytes(clean)
        validate()

    def test_mixed_tt_selector_with_inductor_selector(self):
        case = dict(selector=symbols.MIXED_SYMBOL, instances=[])
        text = schematic.schematic(case, self.symbol_dir,
                                   extra_selectors=[('zpdk45_inductor.lib', 'typ')])
        self.assertEqual([line for line in text.splitlines() if line.startswith('C ')], [
            'C {model_selector_mixed_tt.sym} 500 0 0 0 {name=MODEL_SELECTOR}',
            'C {model_selector_zpdk45_inductor_typ.sym} 850 0 0 0 {name=MODEL_SELECTOR1}',
        ])

    def test_missing_tool_result_protocol_and_pinned_versions(self):
        from checks.schematic import check
        from unittest.mock import patch, Mock
        out = self.root/'result.json'
        output = io.StringIO()
        with patch.dict('os.environ', {}, clear=True), patch.object(check, 'ROOT', self.root), \
                redirect_stdout(output):
            self.assertEqual(check.main(['--out', str(out)]), 2)
        self.assertEqual(output.getvalue().strip(), 'schematic: fail')
        result = json.loads(out.read_text())
        self.assertEqual(result['status'], 'fail')
        self.assertEqual(result['counts']['benches'], 0)
        native = check.Native.__new__(check.Native)
        native.work = self.root
        native.invoke = Mock(side_effect=[Mock(returncode=0, stdout='', stderr='XSCHEM V3.4.7'),
                                         Mock(returncode=0, stdout='ngspice-44.2', stderr='')])
        self.assertEqual(native.preflight(), {'xschem':'3.4.7', 'ngspice':'44.2'})
        native.invoke = Mock(return_value=Mock(returncode=0, stdout='XSCHEM V0.0.0', stderr=''))
        with self.assertRaises(check.Unavailable):
            native.preflight()


class SchematicResultTests(unittest.TestCase):
    def setUp(self):
        from checks.schematic import check, hvt, thkox

        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.out = Path(temp)/'result.json'
        self.enterContext(patch.object(check, 'ROOT', Path(temp)))
        native = self.enterContext(patch.object(check, 'Native')).return_value
        native.preflight.return_value = {}
        self.enterContext(patch.object(check, 'run', side_effect=self.run_general))
        self.enterContext(patch.object(hvt, 'run', return_value={'negative_controls': 2}))
        self.run_thkox = self.enterContext(patch.object(thkox, 'run'))

    @staticmethod
    def run_general(_native, counts):
        counts['negative_controls'] += 6

    def assemble(self, version):
        from checks.schematic import check

        with patch.object(release, 'kit_version', return_value=version), redirect_stdout(io.StringIO()):
            code = check.main(['--out', str(self.out)])
        return code, json.loads(self.out.read_text())

    def test_counts_each_completed_loaded_control_once(self):
        controls = dict(core_body='steer_p_plus: body_rail: core',
                        swap_sb='steer_p_plus: ordered D/G/S/B mismatch:',
                        narrowed_vsb=dict(interval_V=[-.10, .50], failures=[
                            dict(rule='reverse_source', state='negative', device=f'steer_n_{bank}')
                            for bank in ('plus', 'minus')]))
        p_control = dict(interval_V=[-.40, .10], failures=[
            dict(rule='reverse_source', state=state, device=f'steer_p_{bank}')
            for state in ('negative', 'positive') for bank in ('plus', 'minus')])

        for completed, expected_count in ((controls, 3), (dict(controls, narrowed_p_vsb=p_control), 4)):
            with self.subTest(loaded_count=expected_count):
                self.run_thkox.return_value = dict(loaded=dict(controls=completed))
                code, result = self.assemble((1, 2))
                self.assertEqual(code, 0)
                self.assertEqual(result['status'], 'pass')
                self.assertEqual(result['counts']['negative_controls'], 6 + expected_count)
                self.assertEqual(result['counts']['loaded_negative_controls'], expected_count)
                self.assertEqual(result['thkox']['loaded']['controls'], completed)

    def test_selected_loaded_controls_must_be_a_nonempty_mapping(self):
        invalid_results = (
            [],
            None,
            {'loaded': {'controls': {}}},
            {'loaded': {}},
            {'loaded': {'controls': ['core_body']}},
            {'loaded': {'controls': {'core_body': 'body_rail'}.keys()}},
        )
        for phase_result in invalid_results:
            with self.subTest(phase_result=phase_result):
                self.run_thkox.return_value = phase_result
                code, result = self.assemble((1, 2))
                self.assertEqual(code, 1)
                self.assertEqual(result['status'], 'fail')
                self.assertEqual(result['counts']['negative_controls'], 6)
                self.assertNotIn('loaded_negative_controls', result['counts'])
                self.assertNotIn('thkox', result)
                self.assertIn('thkox.loaded.controls must be a non-empty mapping', result['error'])

    def test_unselected_loaded_phase_keeps_general_count(self):
        code, result = self.assemble((1, 1))
        self.assertEqual(code, 0)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(result['counts']['negative_controls'], 6)
        self.assertNotIn('loaded_negative_controls', result['counts'])
        self.assertNotIn('thkox', result)
        self.run_thkox.assert_not_called()
