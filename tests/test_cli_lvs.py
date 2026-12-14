# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise LVS command controls, reference parsing and routed comparisons."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
# Discovery may start in another checkout: candidate sources come first.
CANDIDATE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE_ROOT))

from tools import zpdk45_lvs as cli

MATCH = 'ZPDK45_LVS_COMPARE MATCH\nZPDK45_LVS_PORTS COMPLETE\nZPDK45_LVS_MATCH\n'
MISMATCH = MATCH.replace('MATCH', 'MISMATCH')
LOADER_ERROR = 'Error: invalid technology, manifest, reference or generated LVS source'
MOS_TOP = '.subckt TOP D G S B\nM1 D G S B nfet_core W=1u L=1u\n'


class CLILVS(unittest.TestCase):
    def help_text(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exit_:
            cli.main(['--help'])
        self.assertEqual(exit_.exception.code, 0)
        return output.getvalue()

    def test_help_keeps_existing_modes_limit_before_mixed_mode(self):
        self.assertIn('Within-net swaps and whole-net renames cannot be detected.\n\n'
                      'For a top joining routed and analog blocks, --mixed-netlist', self.help_text())

    def test_help_covers_library_selectors_in_mixed_mode(self):
        help_text = ' '.join(self.help_text().split())
        self.assertIn('Inside a subcircuit, --netlist and --mixed-netlist accept .lib <file> <section> selectors',
                      help_text)
        self.assertIn('Routed LVS refuses all selectors, including kit selectors inside the top subcircuit', help_text)

    def test_mixed_reference_ignores_listed_library_selector(self):
        from generators.klayout import netlist_ref
        library = self.base/'absent'/'zpdk45.lib'
        self.assertFalse(library.exists())
        inventory = self.base/'selectors.json'
        inventory.write_text(json.dumps({library.name: ['tt']}))
        baseline = MOS_TOP + '.ends TOP\n'
        selector = f'.lib "{library}" tt'
        with_selector = baseline.replace('.ends TOP', selector+'\n.ends TOP')
        with patch.object(netlist_ref, 'SELECTOR_INVENTORY', inventory):
            expected, expected_public, _ = cli.mixed_reference(baseline, 'TOP')
            actual, public, ignored = cli.mixed_reference(with_selector, 'TOP')
            self.assertEqual(actual['devices'], expected['devices'])
            self.assertEqual(actual['expected_nets'], expected['expected_nets'])
            self.assertEqual(public, expected_public)
            self.assertEqual(ignored, [selector])
            with self.assertRaisesRegex(ValueError, '^UNSUPPORTED_LIBRARY_SELECTOR$'):
                cli.mixed_reference(with_selector.replace(selector, f'.lib "{library}" unknown'), 'TOP')

    def test_cli_uses_selected_inventory_for_spice_and_mixed_cdl(self):
        from generators.klayout import netlist_ref
        kit = self.base/'installations'/'renamed-kit'
        moved = kit/netlist_ref.SELECTOR_INVENTORY_PATH
        moved.parent.mkdir(parents=True)
        default = self.base/'default-selectors.json'
        default.write_text(json.dumps({'models.lib': ['tt', 'fallback']}))
        self.source.write_text(MOS_TOP + '.lib /private/models.lib SECTION\n.ends TOP\n')
        reference = self.source.read_text()
        for mode in ('--netlist', '--mixed-netlist'):
            args = ['--layout', str(self.layout), mode, str(self.source), '--cell', 'TOP',
                    '--report', str(self.report)]
            with (self.subTest(mode=mode), patch.dict(os.environ),
                  patch.object(netlist_ref, 'SELECTOR_INVENTORY', default),
                  patch.object(cli, 'run', return_value=0) as run,
                  patch.object(cli, 'lvs_invoke'), contextlib.redirect_stderr(io.StringIO()) as errors):
                os.environ.pop('PDK_ROOT', None)
                os.environ.pop('PDK', None)
                self.source.write_text(reference.replace('SECTION', 'tt'))
                self.assertEqual(cli.main(args), 0)
                os.environ.update(PDK_ROOT=str(kit.parent), PDK=kit.name)
                moved.write_text(json.dumps({'models.lib': ['tt']}))
                self.assertEqual(cli.main(args), 0)
                self.assertEqual(run.call_count, 2)
                run.reset_mock()
                moved.unlink()
                self.assertEqual(cli.main(args), 2)
                self.assertIn('MISSING_LIBRARY_SELECTOR_INVENTORY', errors.getvalue())
                self.assertIn(str(moved), errors.getvalue())
                self.assertNotIn('/private/models.lib', errors.getvalue())
                errors.truncate(0)
                errors.seek(0)
                moved.write_text(json.dumps({'models.lib': ['tt']}))
                self.source.write_text(reference.replace('SECTION', 'fallback'))
                self.assertEqual(cli.main(args), 2)
                self.assertEqual(errors.getvalue(), 'Error: UNSUPPORTED_LIBRARY_SELECTOR\n')
                run.assert_not_called()

    def test_routed_lvs_names_the_missing_selected_inventory(self):
        from generators.klayout import netlist_ref
        kit = self.base/'installations'/'renamed-kit'
        inventory = kit/netlist_ref.SELECTOR_INVENTORY_PATH
        inventory.parent.mkdir(parents=True)
        (inventory.parent/'zpdk45_setup.tcl').touch()
        self.source.write_text(MOS_TOP + '.lib /private/models.lib tt\n.ends TOP\n')
        args = ['--layout', str(self.layout), '--routed-netlist', str(self.source),
                '--cell', 'TOP', '--report', str(self.report)]
        with (patch.dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(cli.main(args), 2)
            self.assertIn('MISSING_LIBRARY_SELECTOR_INVENTORY', errors.getvalue())
            self.assertIn(str(inventory), errors.getvalue())
            self.assertNotIn('/private/models.lib', errors.getvalue())
        inventory.write_text(json.dumps({'models.lib': ['tt']}))
        with (patch.dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(cli.main(args), 2)
            self.assertEqual(errors.getvalue(), 'Error: EXTERNAL_ROUTED_REFERENCE_CARD\n')
        self.assertFalse(self.report.exists())

    def test_incomplete_kit_selection_refuses_before_reading_checkout_kit(self):
        from generators.klayout import netlist_ref
        kit = self.base/'build/pdk'
        inventory = kit/netlist_ref.SELECTOR_INVENTORY_PATH
        inventory.parent.mkdir(parents=True)
        inventory.write_text(json.dumps({'models.lib': ['tt']}))
        self.source.write_text(MOS_TOP + '.lib /private/models.lib tt\n.ends TOP\n')
        args = ['--layout', str(self.layout), '--netlist', str(self.source),
                '--cell', 'TOP', '--report', str(self.report)]
        for supplied, value, missing in (('PDK_ROOT', str(kit.parent), 'PDK'), ('PDK', kit.name, 'PDK_ROOT')):
            with (self.subTest(supplied=supplied), patch.dict(os.environ), patch.object(cli, 'ROOT', self.base),
                    patch.object(netlist_ref, 'SELECTOR_INVENTORY', inventory),
                    patch.object(netlist_ref, 'parse_hierarchical', wraps=netlist_ref.parse_hierarchical) as parse,
                    patch.object(cli, 'run', return_value=0) as run,
                    contextlib.redirect_stderr(io.StringIO()) as errors):
                os.environ.pop(missing, None)
                os.environ[supplied] = value
                self.assertEqual(cli.main(args), 2)
                self.assertIn(f'{supplied}={value!r}', errors.getvalue())
                self.assertIn(f'Set {missing} too', errors.getvalue())
                parse.assert_not_called()
                run.assert_not_called()

    def test_candidate_module_sources(self):
        self.assertEqual(Path(cli.__file__).resolve(), CANDIDATE_ROOT/'tools/zpdk45_lvs.py')
        self.assertEqual(Path(cli.generator().__file__).resolve(), CANDIDATE_ROOT/'generators/klayout/lvs.py')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.layout = self.base / 'input.gds'
        self.layout.write_bytes(b'fake layout')
        self.source = self.base / 'reference.json'
        self.spec = dict(schema_version=1, circuit='TOP', expected_nets=[['A', 'B']])
        self.source.write_text(json.dumps(self.spec))
        self.report = self.base / 'out.lvsdb'
        self.app = self.base / 'klayout'
        self.helper = patch.object(cli, 'prepare_reference', side_effect=lambda h,s,d,t,*,
            timeout=None: d.write_text('stub native'))
        self.prepared = self.helper.start()
        self.addCleanup(self.helper.stop)

    def stub(self, text=MATCH, report=True, version='KLayout 0.30.7', code=0, stderr='', terminate=False):
        self.app.write_text(f'''#!{sys.executable}
import os,pathlib,signal,sys
if '-v' in sys.argv:
    print({version!r})
    sys.exit(0)
values = dict(x.split('=',1) for x in sys.argv if '=' in x)
assert pathlib.Path(sys.argv[sys.argv.index('-r')+1]).name == 'zpdk45_lvs.rb'
assert 'reference_native' in values and 'schematic' not in values
if {report!r}:
    pathlib.Path(values['report']).write_text('native report')
print({text!r}, end='')
print('private /secret/path host.example', file=sys.stderr)
print({stderr!r}, file=sys.stderr)
if {terminate!r}:
    os.kill(os.getpid(), signal.SIGTERM)
sys.exit({code})
''')
        self.app.chmod(0o755)

    def call(self, **changes):
        values = dict(layout=self.layout, reference=self.source, report=self.report, klayout=self.app)
        values.update(changes)
        args = [item for key,value in values.items() for item in ('--'+key, str(value))]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(args)
        self.assertNotIn(str(self.base), out.getvalue())
        self.assertNotIn('host.example', out.getvalue())
        return code, out.getvalue()

    def test_match_and_mismatch(self):
        for text, expected, outcome in ((MATCH, 0, 'match'), (MISMATCH, 1, 'mismatch')):
            with self.subTest(expected=expected):
                self.stub(text)
                self.assertEqual(self.call(),
                                 (expected, f'LVS: {outcome} (connectivity and drawn device parameters)\n'))

    def copy_kit(self):
        from generators.klayout.pdk import install_inputs
        kit = self.base/'kit'
        (kit/'libs.tech').mkdir(parents=True)
        install_inputs(kit)
        return kit

    def kit_error(self, kit):
        self.stub()
        args = ['--layout', str(self.layout), '--reference', str(self.source),
                '--report', str(self.report), '--klayout', str(self.app)]
        deck = cli.deck
        with (patch.object(cli, 'ROOT', kit),
              patch.object(cli, 'deck', side_effect=lambda cache: deck(cache, kit/'tech')),
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(cli.main(args), 2)
        return stderr.getvalue()

    def assert_loader_requires(self, relative, *, without):
        """Loading a copied kit that lacks `without` names the missing contract file."""
        kit = self.copy_kit()
        if without == 'libs.tech':
            (kit/without).rmdir()
        else:
            (kit/without).unlink()
        missing = kit/relative
        missing.unlink()
        with self.assertRaises(FileNotFoundError) as refusal:
            cli.generator().load_tech(kit/'tech')
        self.assertEqual(Path(refusal.exception.filename), missing)

    def edit_json(self, path, **changes):
        path.write_text(json.dumps(dict(json.loads(path.read_text()), **changes)))

    def test_missing_kit_devices_names_the_path(self):
        kit = self.copy_kit()
        (kit/'devices').rename(self.base/'removed-devices')
        self.assertIn("(missing 'devices')", self.kit_error(kit))

    def test_kit_without_views_does_not_fall_back_to_checkout_devices(self):
        kit = self.copy_kit()
        lvs = cli.generator()
        tech = kit/'tech'
        complete = lvs.fingerprint(lvs.load_tech(tech))
        (kit/'libs.tech').rmdir()
        self.assertEqual(lvs.fingerprint(lvs.load_tech(tech)), complete)
        (kit/'devices').rename(self.base/'removed-devices')
        with self.assertRaises(FileNotFoundError) as refusal:
            lvs.load_tech(tech)
        self.assertEqual(Path(refusal.exception.filename), kit/'devices')

    def test_kit_without_views_requires_each_passive_contract(self):
        self.assert_loader_requires('devices/res_poly.json', without='libs.tech')

    def test_kit_without_marker_requires_each_passive_contract(self):
        self.assert_loader_requires('devices/res_poly.json', without='tech/kit.json')

    def test_kit_without_views_names_missing_hvt_contract(self):
        self.assert_loader_requires('devices/hvt/pfet_hvt.json', without='libs.tech')

    def test_missing_passive_contract_names_the_relative_path(self):
        kit = self.copy_kit()
        (kit/'devices/res_poly.json').unlink()
        self.assertEqual(self.kit_error(kit), f"{LOADER_ERROR} (missing 'devices/res_poly.json')\n")

    def test_missing_oxide_policy_names_the_relative_path(self):
        from generators.klayout import pdk, release
        kit = self.base/'kit'
        pdk.install_inputs(kit, release.Projection(selected=(1, 2)))
        (kit/'tech/thkox.json').unlink()
        self.assertEqual(self.kit_error(kit), f"{LOADER_ERROR} (missing 'tech/thkox.json')\n")

    def test_missing_mos_contract_names_the_path(self):
        kit = self.copy_kit()
        for name in ('nfet_core.json', 'pfet_core.json', 'hvt/nfet_hvt.json', 'hvt/pfet_hvt.json'):
            with self.subTest(name=name):
                missing = kit/'devices'/name
                if missing.parent == kit/'devices':
                    detail = (f'missing device contract {missing.stem!r}, '
                              f"searched 'devices/{name}' and 'devices/hvt/{name}'")
                else:
                    detail = f"missing 'devices/{name}'"
                original = missing.read_bytes()
                missing.unlink()
                try:
                    self.assertEqual(self.kit_error(kit), f'{LOADER_ERROR} ({detail})\n')
                finally:
                    missing.write_bytes(original)

    def test_ambiguous_missing_hvt_contract_keeps_loader_error(self):
        kit = self.copy_kit()
        hvt = kit/'devices/hvt'
        nfet = hvt/'nfet_hvt.json'
        spec = json.loads(nfet.read_text())
        spec['name'] = 'renamed_nfet_hvt'
        nfet.unlink()
        (hvt/'renamed_nfet_hvt.json').write_text(json.dumps(spec))
        (hvt/'pfet_hvt.json').unlink()
        self.assertEqual(self.kit_error(kit), 'Error: Expected one HVT variant of each core MOS\n')

    def test_unknown_interface_reference_names_the_referenced_file(self):
        kit = self.copy_kit()
        self.edit_json(kit/'devices/hvt/nfet_hvt.json', interface_from='missing_core')
        expected = self.kit_error(kit)
        (kit/'devices/hvt/pfet_hvt.json').unlink()
        self.assertEqual(self.kit_error(kit), expected)
        self.assertIn("'devices/missing_core.json'", expected)

    def test_missing_referenced_core_with_hvt_suffix_names_both_locations(self):
        kit = self.copy_kit()
        core = kit/'devices/nfet_core.json'
        custom = kit/'devices/custom_hvt.json'
        spec = json.loads(core.read_text())
        spec.update(name='custom_hvt', release='1.1')
        core.unlink()
        custom.write_text(json.dumps(spec))
        self.edit_json(kit/'devices/hvt/nfet_hvt.json', interface_from='custom_hvt')
        self.assertIn('custom_hvt', cli.generator().load_tech(kit/'tech')['devices'])
        custom.unlink()
        self.assertEqual(self.kit_error(kit), f"{LOADER_ERROR} (missing device contract 'custom_hvt', "
                         "searched 'devices/custom_hvt.json' and 'devices/hvt/custom_hvt.json')\n")

    def test_invalid_parameter_reference_keeps_loader_error(self):
        kit = self.copy_kit()
        nfet = kit/'devices/nfet_core.json'
        spec = json.loads(nfet.read_text())
        spec['parameters']['W'] = {'reference': {'device': 'pfet_core', 'parameter': 'L'}}
        nfet.write_text(json.dumps(spec))
        (kit/'devices/hvt/pfet_hvt.json').unlink()
        self.assertEqual(self.kit_error(kit), 'Error: Invalid parameter reference: nfet_core.W\n')

    def test_missing_user_netlist_keeps_generic_error(self):
        missing = self.base/'tech'/'user.spice'
        args = ['--layout', str(self.layout), '--netlist', str(missing), '--cell', 'TOP',
                '--report', str(self.report), '--klayout', str(self.app)]
        with (patch.object(cli, 'ROOT', self.base), contextlib.redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(cli.main(args), 2)
        self.assertEqual(stderr.getvalue(), LOADER_ERROR + '\n')

    def test_netlist_application_and_preflight(self):
        self.stub()
        source=self.base/'reference.spice'
        baseline='.subckt TOP D G S B\nM1 D G S B nfet_core W=2u L=1u NF=2 M=1\n.ends\n'
        source.write_text(baseline)
        args=['--layout',str(self.layout),'--netlist',str(source),'--cell','TOP',
              '--report',str(self.report),'--klayout',str(self.app)]
        with patch.object(cli,'invoke',wraps=cli.invoke) as application, contextlib.redirect_stdout(
                io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(args),0)
            self.assertEqual(output.getvalue(), 'LVS: match (connectivity and drawn device parameters)\n')
            self.assertEqual(application.call_count,2)
            self.assertTrue(self.report.is_file())
            self.report.unlink()
            for text in (baseline.replace('M=1','M=101'),baseline.replace('nfet_core','res_poly'),
                    baseline.replace('M1','X1')):
                application.reset_mock();source.write_text(text)
                self.assertEqual(cli.main(args),2)
                application.assert_not_called()
                self.assertFalse(self.report.exists())

    def test_fail_closed_tokens(self):
        for text in ('', MATCH+MATCH, MATCH+'extra\n', MATCH+'ZPDK45_LVS_MISMATCH\n',
                MATCH.replace('PORTS COMPLETE', 'PORTS MISSING:A'), MATCH.replace('COMPARE MATCH', 'COMPARE MISMATCH'),
                MATCH.replace('PORTS COMPLETE', 'PORTS COMPLETE extra')):
            with self.subTest(text=text):
                self.stub(text)
                self.assertEqual(self.call()[0], 2)

    def test_passive_netlists_reach_application(self):
        from checks.lvs.netlist.passive_cases import baselines, spice
        from generators.klayout import netlist_ref
        self.stub()
        source = self.base/'passive.spice'
        prepared = []
        def prepare(helper, source, destination, tools, *, timeout=None):
            prepared.append(netlist_ref.namespace()['load_reference'](source))
            destination.write_text('stub native')
        self.prepared.side_effect = prepare
        args = ['--layout', str(self.layout), '--netlist', str(source),
                '--report', str(self.report), '--klayout', str(self.app)]
        for case in baselines():
            with self.subTest(device=case['reference']['devices'][0]['device']):
                source.write_text(spice(case['reference']))
                self.report.unlink(missing_ok=True)
                with patch.object(cli, 'invoke', wraps=cli.invoke) as application, contextlib.redirect_stdout(
                        io.StringIO()):
                    self.assertEqual(cli.main(args+['--cell', case['name']]), 0)
                    self.assertEqual(application.call_count, 2)
                self.assertTrue(self.report.is_file())
                self.assertEqual(prepared[-1], case['reference'])

    def test_nonzero_after_match(self):
        for code in (1, 11, 139, -11):
            self.stub(code=code)
            self.assertEqual(self.call()[0], 2)

    def test_extraction_resource_failures_distinguished_from_missing_tool(self):
        cap = 4 * 1024**3
        with patch.object(cli.resource, 'getrlimit', return_value=(cap, cap)):
            for fault, reason in ((dict(stderr='[FATAL] failed to allocate memory', code=1),
                    'failed to allocate memory'), (dict(terminate=True), 'stopped by signal 15')):
                with self.subTest(reason=reason):
                    self.stub(report=False, **fault)
                    code, message = self.call()
                    self.assertEqual(code, 2)
                    self.assertIn('LVS KLayout device extraction '+reason, message)
                    self.assertIn('under a 4 GiB address-space cap', message)
                    self.assertFalse(self.report.exists())
            self.app.unlink()
            self.assertEqual(self.call(), (2, 'Error: KLayout application is missing\n'))

    def test_missing_and_stale_report(self):
        self.stub(report=False)
        self.report.write_text('stale')
        self.assertEqual(self.call()[0], 2)
        self.assertFalse(self.report.exists())

    def test_versions_and_routes(self):
        for version in ('KLayout 0.30.6', 'other /secret/path host.example'):
            self.stub(version=version)
            self.assertEqual(self.call()[0], 2)
        for route in ('wheel', 'nonexistent-klayout'):
            self.assertEqual(self.call(klayout=route)[0], 2)

    def test_input_and_destination(self):
        self.stub()
        for values in (dict(layout=self.base/'missing'), dict(reference=self.base/'missing'), dict(report=self.layout),
                dict(report=self.source), dict(report=self.base/'missing'/'out')):
            self.assertEqual(self.call(**values)[0], 2)
        self.assertEqual(self.layout.read_bytes(), b'fake layout')

    def test_reference_controls_before_application(self):
        self.stub()
        variants = [('.subckt TOP A B', 'schematic-netlist LVS is not supported'),
                    ('{"schema_version":1,"schema_version":1}', 'Invalid reference'),
                    (json.dumps({**self.spec, 'schema_version':2}), 'Invalid reference'),
                    (json.dumps({**self.spec, 'schema_version':True}), 'Invalid reference'),
                    (json.dumps({**self.spec, 'expected_nets':[['A'],['A']]}), 'duplicate/invalid label'),
                    (json.dumps({**self.spec, 'expected_nets':[[]]}), 'empty net'),
                    (json.dumps({**self.spec, 'expected_nets':[['invalid-label']]}), 'duplicate/invalid label'),
                    (json.dumps({**self.spec, 'circuit':'invalid-name'}), 'circuit')]
        with patch.object(cli, 'invoke', wraps=cli.invoke) as invoke:
            self.assertEqual(self.call()[0], 0)
            self.assertEqual(invoke.call_count, 2)
            for value, cause in variants:
                with self.subTest(reference=value):
                    invoke.reset_mock()
                    self.source.write_text(value)
                    code, message = self.call()
                    self.assertEqual(code, 2)
                    self.assertIn(cause, message)
                    invoke.assert_not_called()

    def test_private_generated_execution(self):
        self.stub()
        seen = []
        real_deck = cli.deck
        def private_deck(directory):
            directory = Path(directory)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            self.assertNotEqual(directory, self.report.parent)
            self.assertEqual(directory.parent, Path(tempfile.gettempdir()))
            self.assertTrue(directory.is_dir())
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            script = real_deck(directory)
            self.assertTrue(script.is_relative_to(directory))
            self.assertTrue(script.with_name('zpdk45_reference.py').is_file())
            seen.append((directory, script))
            return script
        real_invoke = cli.invoke
        def private_invoke(command, *args):
            if '-r' in command:
                directory, script = seen[-1]
                self.assertEqual(Path(command[command.index('-r')+1]), script)
                self.assertTrue(script.is_file())
                values = dict(arg.split('=',1) for arg in command if '=' in arg)
                self.assertTrue(Path(values['reference_native']).is_relative_to(directory))
            return real_invoke(command, *args)
        with patch.object(cli, 'deck', side_effect=private_deck), patch.object(cli, 'invoke',
                side_effect=private_invoke):
            for _ in range(2):
                self.assertEqual(self.call()[0], 0)
                self.assertFalse(seen[-1][0].exists())
        self.assertNotEqual(seen[0][0], seen[1][0])
        self.assertFalse((self.report.parent/'.zpdk45-lvs-cache').exists())

    def test_helper_ignores_planted_modules(self):
        self.helper.stop()
        helper_dir = self.base/'helper'
        helper_dir.mkdir()
        helper = helper_dir/'zpdk45_reference.py'
        helper.write_text('import sys\nsys.modules.pop("json", None)\nsys.modules.pop("re", None)\n' +
                          cli.generator().REFERENCE_HELPER.replace('__EXPECTED_TOOLS__', '{}'))
        marker = self.base/'imported-marker'
        for module in ('json', 're'):
            (helper_dir/(module+'.py')).write_text(
                'from pathlib import Path\nPath('+repr(str(marker))+').write_text("imported")\n'
                'raise RuntimeError("planted module imported")\n')
        self.source.write_text('.subckt TOP A B')
        destination = self.base/'native'
        # Real helper subprocess, rejected before identity/native-package import.
        # A missing -I imports the planted json.py and makes this test fail.
        observed = []
        real_run = cli.subprocess.run
        def observe(command, **kwargs):
            result = real_run(command, **kwargs)
            observed.append((command, result))
            return result
        with patch.dict(os.environ), patch.object(cli, 'tool_executable',
                return_value=sys.executable), patch.object(cli.subprocess, 'run', side_effect=observe):
            # Do not let an inherited safe-path setting mask a missing -I.
            os.environ.pop('PYTHONSAFEPATH', None)
            with self.assertRaisesRegex(cli.CLIError, 'Reference helper failed'):
                cli.prepare_reference(helper,self.source,destination,cli.validate_manifest()['tools'])
        self.assertEqual(observed[0][0][:2], [sys.executable, '-I'])
        self.assertIn('JSONDecodeError', observed[0][1].stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(destination.exists())

    def test_environment_and_private_arguments(self):
        self.stub()
        out = io.StringIO()
        (self.base/'bin').mkdir(exist_ok=True)
        (self.base/'bin/klayout').symlink_to(self.app)
        with patch.dict(os.environ, {'TOOLS_PREFIX':str(self.base)}), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['--layout',str(self.layout),'--reference',str(self.source),
                                       '--report',str(self.report)]),0)
        with contextlib.redirect_stderr(out):
            self.assertEqual(cli.main(['--bad','/secret/path']),2)
        self.assertNotIn('/secret/path',out.getvalue())

    def test_cache_stack_mutation_and_tampering(self):
        tech = self.base/'tech'
        shutil.copytree(cli.ROOT/'tech',tech)
        cache = self.base/'cache'
        path = cli.deck(cache,tech)
        original = path.read_text()
        lvs = cli.generator()
        with patch.object(lvs,'generate',wraps=lvs.generate) as generate:
            cli.deck(cache,tech)
            generate.assert_not_called()
            stack = tech/'stack.json'
            data = json.loads(stack.read_text())
            data['cli_audit_probe'] = True
            stack.write_text(json.dumps(data))
            cli.deck(cache,tech)
            self.assertEqual(generate.call_count,1)
            self.assertNotEqual(path.read_text(),original)
            path.write_text('tampered')
            cli.deck(cache,tech)
            self.assertEqual(generate.call_count,2)

    def test_helper_pinned_identity(self):
        self.helper.stop()
        tools=cli.validate_manifest()['tools']
        identity=dict(python_version=tools['python']['version'],
                      distribution_version=tools['klayout']['version'],admitted_wheel=tools['klayout']['wheel'])
        destination=self.base/'native'
        def result(identity=identity,code=0,stdout='serialized',twice=False):
            line='ZPDK45_REFERENCE_IDENTITY '+json.dumps(identity)+'\n'
            return __import__('subprocess').CompletedProcess([],code,stdout,line*(2 if twice else 1))
        with patch.object(cli.subprocess,'run',return_value=result()) as run:
            cli.prepare_reference(Path('helper'),self.source,destination,tools)
            self.assertEqual(destination.read_text(),'serialized')
            self.assertEqual(run.call_args.args[0][:2], [cli.tool_executable('python'), '-I'])
        for bad in (result(code=1),result(stdout=''),result(twice=True),
                    result(identity={**identity,'python_version':'0.0.0'}),
                    result(identity={**identity,'admitted_wheel':{}})):
            with patch.object(cli.subprocess,'run',return_value=bad):
                with self.assertRaises(cli.CLIError):
                    cli.prepare_reference(Path('helper'),self.source,destination,tools)


class HierarchicalCLI(unittest.TestCase):

    def test_hierarchy_prepared_and_errors_before_native(self):
        from generators.klayout import netlist_ref as n
        baseline = ('.subckt TOP D G S B\nX0 D G S B LEAF\n.ends\n'
                    '.subckt LEAF D G S B\nM0 D G S B nfet_core W=1u L=1u\n.ends\n')
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'hier.cdl'
            source.write_text(baseline)
            args = ['--layout','unused','--netlist',str(source),'--cell','TOP','--report',str(Path(directory)/'out')]
            observed = []
            def run(layout, path, report, app, *, timeout=None):
                observed.append(n.namespace()['load_reference'](path))
                return 0
            with patch.object(cli,'run',side_effect=run) as native, contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(args), 0)
                self.assertEqual(len(observed[0]['devices']), 1)
                self.assertEqual(observed[0]['expected_nets'],[['D'],['G'],['S'],['B']])
                for text in (baseline.replace('B LEAF','B ABSENT'), baseline.replace('D G S B LEAF','D G S LEAF'),
                        baseline.replace('B LEAF','B TOP'), baseline.replace('TOP D ','TOP H61 ',1)):
                    native.reset_mock(); source.write_text(text)
                    self.assertEqual(cli.main(args), 2)
                    native.assert_not_called()


class RoutedBusNames(unittest.TestCase):
    def test_bus_bijection_and_missing_duplicate_controls(self):
        ports = ['clk', *(f'q[{i}]' for i in range(3,-1,-1)), 'VDD','VSS']
        mapping = cli.scalar_port_map(ports,list(reversed(ports)))
        self.assertEqual(len(set(mapping.values())),7)
        self.assertTrue(all('[' not in n for n in mapping.values()))
        for bad in (ports[:-1],ports+['q[0]'],ports[:-3]+['q[1]']+ports[-2:]):
            with self.assertRaisesRegex(ValueError,'MISSING_OR_DUPLICATE_BUS_PORT'):
                cli.scalar_port_map(ports,bad)
        with self.assertRaisesRegex(ValueError,'SCALAR_PORT_COLLISION'):
            cli.scalar_port_map(['q[0]','B715b305d'],['q[0]','B715b305d'])


class RoutedNormalizerHierarchy(unittest.TestCase):
    def fixture(self, program):
        """Execute the actual embedded program on a two-level native-API stub."""
        import copy,importlib.metadata,types
        class Shape:
            def __init__(self,owner,name=None):
                self.owner=owner;self.text=types.SimpleNamespace(string=name)
            def is_text(self):return self.text.string is not None
            def delete(self):self.owner.items.remove(self)
        class Shapes:
            def __init__(self):self.items=[]
            def each(self):return iter(self.items)
            def add(self,name=None):self.items.append(Shape(self,name))
        class Cell:
            def __init__(self,layout,name):
                self.layout=layout;self.name=name;self.collection=Shapes()
            def cell_index(self):return self.layout.cells.index(self)
            def shapes(self,layer):return self.collection
            def copy_tree(self,original):
                for source in original.layout.cells:
                    target=self if source is original else self.layout.create_cell(source.name)
                    for shape in source.collection.items:target.collection.add(shape.text.string)
            def flatten(self,prune):
                for child in list(self.layout.cells):
                    if child is self:continue
                    for shape in child.collection.items:self.collection.add(shape.text.string)
                self.layout.cells=[self]
        outputs=[]
        class Layout:
            def __init__(self):self.cells=[];self.dbu=0.0005
            def create_cell(self,name):
                cell=Cell(self,name);self.cells.append(cell);return cell
            def read(self,path):
                top=self.create_cell('TOP');top.collection.add('q[1]');top.collection.add('clk');top.collection.add()
                child=self.create_cell('LEAF');child.collection.add('A');child.collection.add()
            def top_cells(self):return self.cells[:1]
            def each_cell(self):return iter(self.cells)
            def layer_indexes(self):return [0]
            def write(self,path,options):
                outputs.extend(s.text.string for s in self.cells[0].collection.items)
        db=types.ModuleType('klayout.db');db.Layout=Layout;db.SaveLayoutOptions=types.SimpleNamespace
        package=types.ModuleType('klayout');package.__path__=[];package.db=db
        identity=json.dumps(dict(python='.'.join(sys.version.split()[0].split('.')[:2]),klayout='0.30.7'))
        with patch.dict(sys.modules,{'klayout':package,'klayout.db':db}), \
             patch.object(importlib.metadata,'version',return_value='0.30.7'), \
             patch.object(sys,'argv',['normalize','source','target',identity]):
            exec(compile(program,'routed-normalizer','exec'),{'__name__':'__main__'})
        return outputs

    def check_policy(self,output):
        self.assertEqual({name for name in output if name is not None},{'B715b315d','clk'},
                         'Subcell label retained or public bus label not encoded')
        self.assertEqual(output.count(None),2,'Geometry must survive text filtering')

    def test_actual_normalizer_drops_child_text_and_encodes_top_bus(self):
        self.check_policy(self.fixture(cli.ROUTED_NORMALIZER))

    def test_kept_subcell_label_is_detected(self):
        wrong=cli.ROUTED_NORMALIZER.replace('if shape.is_text():shape.delete()', 'if shape.is_text():pass',1)
        self.assertNotEqual(wrong,cli.ROUTED_NORMALIZER)
        with self.assertRaisesRegex(AssertionError,'Subcell label retained'):
            self.check_policy(self.fixture(wrong))


class RoutedRunnerControls(unittest.TestCase):
    def test_unequal_parallel_lengths_match_in_both_reference_orders(self):
        from subprocess import CompletedProcess
        from generators.klayout import pdk, release

        binary = shutil.which(cli.validate_manifest()['tools']['netgen']['binary'])
        if binary is None:
            self.skipTest('The pinned Netgen executable is unavailable')
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            layout, report, setup, kit = (work/name for name in ('layout.gds', 'netgen.rpt', 'setup.tcl', 'kit'))
            pdk.install_inputs(kit, release.Projection(selected=(5, 5)))
            layout.touch()
            for frozen in ((4, 0), (4, 5), (5, 0)):
                self.assertNotIn('parallel disable', pdk.netgen_setup(selected=frozen))
            setup.write_text(pdk.netgen_setup(selected=(5, 5)))
            short = 'M1 D G S B nfet_core W=240n L=100n NF=1 M=1\n'
            long = 'M2 D G S B nfet_core W=240n L=200n NF=1 M=1\n'
            template = '.subckt TOP D G S B\n{}.ends TOP\n'
            drawn = '.model nfet_core nmos\n' + template.format(long + short)
            args = ['--layout', str(layout), '--cell', 'TOP', '--report', str(report),
                    '--netgen', binary, '--netgen-setup', str(setup)]
            normalized = CompletedProcess([], 0, 'ZPDK45_ROUTED_IO_UNMARKED\n', '')
            with (patch.object(cli, 'selected_kit', return_value=kit),
                  patch.object(cli, 'lvs_invoke', return_value=normalized),
                  patch.object(cli, 'run'),
                  patch.object(cli, 'extracted_spice', return_value=drawn)):
                for order, cards in [('ab', short + long), ('ba', long + short)]:
                    for expected in (0, 1):
                        with self.subTest(order=order, expected=expected):
                            source = work/f'{order}.cdl'
                            source.write_text(template.format(cards if expected == 0 else
                                                              cards.replace('L=200n', 'L=180n')))
                            with contextlib.redirect_stdout(io.StringIO()):
                                self.assertEqual(cli.main([*args, '--routed-netlist', str(source)]), expected)
                            verdict = cli.read_netgen_report(report.read_bytes(), 'TOP')
                            self.assertEqual(verdict, dict(matches=expected == 0, layout_mos=2, reference_mos=2))

    def test_default_netgen_setup_comes_from_selected_kit(self):
        with tempfile.TemporaryDirectory() as directory:
            kit = Path(directory)/'renamed-kit'
            layout = Path(directory)/'layout.gds'
            source = Path(directory)/'reference.cdl'
            report = Path(directory)/'report'
            layout.touch()
            source.touch()
            args = ['--layout', str(layout), '--routed-netlist', str(source), '--cell', 'TOP', '--report', str(report)]
            with (patch.dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name),
                  patch.object(cli, 'netgen_reference_spice', side_effect=ValueError('INVALID_SUBCKT')) as parse,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(cli.main(args), 2)
                self.assertIn(str(kit/'libs.tech/klayout/lvs/zpdk45_setup.tcl'), errors.getvalue())
                parse.assert_not_called()
                setup = kit/'libs.tech/klayout/lvs/zpdk45_setup.tcl'
                setup.parent.mkdir(parents=True)
                setup.touch()
                self.assertEqual(cli.main(args), 2)
                parse.assert_called_once_with('', 'TOP', kit=kit)
                self.assertIn('Error: INVALID_SUBCKT\n', errors.getvalue())

    def test_count_padding_and_exactly_one_count_line(self):
        prefix = ('Subcircuit summary:\nCircuit 1: INV |Circuit 2: INV\n'
                  'Number of devices: 1 |Number of devices: 1\n'
                  'Netlists match uniquely.\nCell pin lists are equivalent.\n'
                  'Device classes INV and INV are equivalent.\n')
        final = 'Final result: Circuits match uniquely.\n.\n'
        for padding in ('\r',' \t\r'):
            raw = prefix.replace('1 |','1'+padding+'|').replace('1\n','1'+padding+'\n')+final
            self.assertTrue(cli.read_netgen_report(raw.encode(),'INV')['matches'])
        for extra in ('Number of devices: 1 |Number of devices: 1\n', 'Number of devices: malformed\n'):
            with self.assertRaisesRegex(ValueError,'MISSING_OR_AMBIGUOUS_DEVICE_COUNTS'):
                cli.read_netgen_report((prefix+extra+final).encode(),'INV')
        # A decorated match with all other match evidence intact is contradictory.
        decorated = prefix.replace('devices: 1','devices: 1 **Mismatch**')
        with self.assertRaisesRegex(ValueError,'CONTRADICTORY_MATCH'):
            cli.read_netgen_report((decorated+final).encode(),'INV')
        for bad in (prefix.replace('devices: 1\n','devices: 2\n'),
                    decorated.replace('devices: 1 **Mismatch**\n','devices: 2 **Mismatch**\n')):
            with self.assertRaisesRegex(ValueError,'CONTRADICTORY_MATCH'):
                cli.read_netgen_report((bad+final).encode(),'INV')
        removed = (CANDIDATE_ROOT/'tests/fixtures/netgen-counter-removed.rpt').read_bytes()
        padded = removed.replace(b'**Mismatch**\n',b'**Mismatch**\r\n')
        self.assertEqual(cli.read_netgen_report(padded,'counter4'), cli.read_netgen_report(removed,'counter4'))

    def test_decorated_device_counts_and_existing_refusals(self):
        raw = (CANDIDATE_ROOT/'tests/fixtures/netgen-counter-removed.rpt').read_bytes()
        self.assertEqual(cli.read_netgen_report(raw, 'counter4'),
                         dict(matches=False, layout_mos=132, reference_mos=114))
        self.assertFalse(cli.read_netgen_report(raw.replace(b'counter4', b'edge_mismatches'),
                                               'edge_mismatches')['matches'])
        # Undecorated unequal counts remain an accepted mismatch.
        self.assertFalse(cli.read_netgen_report(raw.replace(b' **Mismatch**', b''), 'counter4')['matches'])
        for bad in (raw.replace(b' **Mismatch**', b'', 1), raw.replace(b'**Mismatch**', b'*Mismatch*'),
                raw.replace(b'114', b'132'), raw.replace(b'132', b'0'), raw+raw, raw[:-1],
                raw.replace(b'Final result:', b'Result:'), raw.replace(b'Netlists do not match.', b'Unknown result.'),
                raw.replace(b'Number of devices:', b'Devices:'), raw.replace(b'counter4', b'other')):
            with self.subTest(report=bad), self.assertRaises(ValueError):
                cli.read_netgen_report(bad, 'counter4')
        for count in (b'114', b'132'):
            bad = raw.split(b'Final result:')[0].replace(b'114', count)
            bad += b'Final result: Circuits match uniquely.\n.\n'
            with self.assertRaisesRegex(ValueError, 'CONTRADICTORY_MATCH'):
                cli.read_netgen_report(bad, 'counter4')

    def test_netgen_cell_name_is_not_a_diagnostic(self):
        for cell in ('edge_mismatches', 'EDGE_MISMATCHES'):
            report = (f'Cell {cell} (0) disconnected node: NC\nCell {cell} (1) disconnected node: NC\n'
                      f'Subcircuit summary:\nCircuit 1: {cell} \t|Circuit 2: {cell} \t\nNumber of devices: 1 |'
                      'Number of devices: 1\nNetlists match uniquely.\nCell pin lists are equivalent.\n'
                      f'Device classes {cell} and {cell} are equivalent.\nFinal result: Circuits match uniquely.\n.\n')
            for record in ('', 'ZPDK45 ordered MOS: MATCH\n'):
                self.assertTrue(cli.read_netgen_report((report + record).encode(), cell)['matches'], (cell, record))
                for diagnostic in ('Property errors were found.', 'Number of nets: 4 **Mismatch**',
                                   f'Cell {cell} (1) disconnected node: {cell}'):
                    with self.assertRaisesRegex(ValueError, 'CONTRADICTORY_MATCH', msg=(cell, record, diagnostic)):
                        cli.read_netgen_report((diagnostic + '\n' + report + record).encode(), cell)

    def test_stub_reports_and_refusals(self):
        from generators.klayout import pdk, release

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            layout=root/'layout.gds';layout.write_bytes(b'stub')
            source=root/'reference.cdl'
            source.write_text('.subckt INV D G S B\nM0 D G S B nfet_core W=100n L=50n NF=1 M=1\n.ends INV\n')
            setup=root/'setup.tcl'
            slots = [(f'"-circuit{number} {polarity}fet_{variant}"', polarity+'mos')
                     for polarity in ('n', 'p') for variant in ('core', 'hvt') for number in (1, 2)]
            header = '# Generated from devices; predictive MOS-only netgen setup.\n'
            defaults = ''.join(f'model {slot} {model}\n' for slot, model in slots) + 'permute default\nproperty default\n'
            tolerance = 'property {slot} tolerance {{w 0.0}} {{l 0.0}} {{nf 0.0}}\n'
            legacy, modern = (header + defaults + ''.join((tolerance + disable).format(slot=slot) for slot, _ in slots)
                              for disable in ('', 'property {slot} parallel disable\n'))
            self.assertEqual(pdk.netgen_setup(selected=(5, 5)), modern)
            expected = modern if release.kit_version() >= (5, 5) else legacy
            setup.write_text(expected)
            binary=root/'netgen';report=root/'report'
            pin=cli.validate_manifest()['tools']['netgen']['version']
            prefix=('Subcircuit summary:\nCircuit 1: INV |Circuit 2: INV\n'
                    'Number of devices: 1 |Number of devices: 1\n')
            match=(prefix+'Netlists match uniquely.\nCell pin lists are equivalent.\n'
                   'Device classes INV and INV are equivalent.\nFinal result: Circuits match uniquely.\n.\n')
            mismatch=prefix+'Final result: Top level cell failed pin matching.\n'
            removed=(CANDIDATE_ROOT/'tests/fixtures/netgen-counter-removed.rpt').read_text().replace('counter4','INV')
            def stub(raw=match,version=pin,code=0):
                binary.write_text('#!'+sys.executable+'\nimport pathlib,sys\n'
                    'if len(sys.argv)==2:\n print('+repr('Netgen '+version+' compiled fixture')+');sys.exit(0)\n'
                    'pathlib.Path(sys.argv[-1]).write_text('+repr(raw)+')\nsys.exit('+str(code)+')\n')
                binary.chmod(0o755)
            args=['--layout',str(layout),'--routed-netlist',str(source),'--cell','INV',
                  '--report',str(report),'--netgen',str(binary),'--netgen-setup',str(setup)]
            with patch.object(cli,'invoke') as normalize,patch.object(cli,'run') as extract, \
                 patch.object(cli,'extracted_spice',return_value=source.read_text()), \
                 contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                decorated_match=removed.split('Final result:')[0]+'Final result: Circuits match uniquely.\n.\n'
                for raw,code,expected_exit in ((match,0,0),(mismatch,0,1),(removed,0,1), (decorated_match,0,2),
                        (removed.replace(' **Mismatch**','',1),0,2),
                        (removed.replace('**Mismatch**','*Mismatch*'),0,2), (match,1,2),(match,2,2),('',0,2)):
                    stub(raw,code=code)
                    self.assertEqual(cli.main(args),expected_exit)
                for fault in ('setup','version','missing'):
                    normalize.reset_mock();extract.reset_mock();stub()
                    if fault=='setup':setup.write_text(expected+'# altered\n')
                    elif fault=='version':stub(version='0.0.0')
                    else:binary.unlink()
                    self.assertEqual(cli.main(args),2)
                    normalize.assert_not_called();extract.assert_not_called()
                    setup.write_text(expected)


class ExtractedSpiceWriter(unittest.TestCase):
    def test_guarded_mos_junction_defaults(self):
        from generators.klayout import netlist_ref
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kit = root/'build/pdk'
        guarded = '.subckt TOP D G S B\nX1 D G S B nfet_core_x W=240n L=100n NF=1 M=1 {}\n.ends TOP\n'
        plain = guarded.replace('X1', 'M1').replace('nfet_core_x', 'nfet_core')
        sentinel = 'as=-1 ad=-1 ps=-1 pd=-1'
        with patch.dict(os.environ, clear=True), patch.object(netlist_ref, 'ROOT', root):
            for versions in (('5.5', '5.0'), ('5.0', '5.5')):
                for path, version in zip((root, kit), versions, strict=True):
                    (path/'tech').mkdir(parents=True, exist_ok=True)
                    (path/'tech/kit.json').write_text(json.dumps({'version': version}))
                self.assertEqual(netlist_ref.reference_kit_version(root), netlist_ref.reference_kit_version(root, kit=kit))
        self.assertEqual(cli.mixed_reference(guarded.format(sentinel), 'TOP', kit=kit),
                         cli.mixed_reference(guarded.format(''), 'TOP', kit=kit))
        invalid = ((root, guarded, sentinel, 'AS'), (kit, plain, sentinel, 'AS'),
                   (kit, guarded, 'as=-1 ad=0 ps=0 pd=0', 'AS'), (kit, guarded, 'pd=-2 ps=-2 ad=-2 as=-2', 'AS'),
                   (kit, guarded, 'ad=-1 ps=-1 pd=-1', 'AD'), (kit, guarded, 'ps=-1e-12', 'PS'))
        for selected, card, junctions, key in invalid:
            with self.subTest(junctions=junctions), self.assertRaisesRegex(ValueError, f'^NEGATIVE_JUNCTION_PARAMETER: {key}$'):
                cli.mixed_reference(card.format(junctions), 'TOP', kit=selected)

    def test_contract_corners_and_malformed_extraction(self):
        from generators.klayout import netlist_ref
        header = '#%lvsdb-klayout\nlayout(top(TOP) unit(0.0005) circuit(TOP '
        nets = 'net(1 name(D)) net(2 name(G)) net(3 name(S)) net(4 name(B)) '
        pins = 'pin(1 name(D)) pin(2 name(G)) pin(3 name(S)) pin(4 name(B)) '
        suffix = 'terminal(D 1) terminal(G 2) terminal(S 3) terminal(B 4))))\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'input.lvsdb'
            def database(w,l,nf,m):
                return (header+nets+pins
                        + f'device(1 nfet_core param(W {w}) param(L {l}) param(NF {nf}) param(M {m}) '+suffix)
            for w in (180,40000):
                for length in (100,40000):
                    for nf in (1,64):
                        for m in (1,100):
                            path.write_text(database(w,length,nf,m))
                            validate_netlist = lambda text: netlist_ref.parse(
                                '\n'.join(line for line in text.splitlines()
                                if not line.lower().startswith('.model ')), 'TOP')[0]
                            spec = validate_netlist(cli.extracted_spice(path,'TOP'))
                            self.assertEqual(spec['devices'][0]['parameters'],dict(W=w/2,L=length/2,NF=nf,M=m))
            # Cover every NF and M count, with seeded W/L grid samples for
            # both device contracts; width conversion remains per finger.
            import random
            rng=random.Random(192)
            for model in ('nfet_core','pfet_core'):
                for index in range(100):
                    w=180+5*rng.randrange((40000-180)//5+1)
                    length=100+5*rng.randrange((40000-100)//5+1)
                    nf=index%64+1; m=index+1
                    path.write_text(database(w,length,nf,m).replace('nfet_core',model))
                    validate_netlist = lambda text: netlist_ref.parse(
                        '\n'.join(line for line in text.splitlines() if not line.lower().startswith('.model ')),
                        'TOP')[0]
                    spec=validate_netlist(cli.extracted_spice(path,'TOP'))
                    self.assertEqual(spec['devices'][0]['parameters'],dict(W=w/2,L=length/2,NF=nf,M=m))
            baseline = database(400,100,1,1)
            for bad in (baseline.replace('param(W 400)','param(W 179)'),
                    baseline.replace('param(W 400)','param(W 181)'), baseline.replace('param(NF 1)','param(NF 0)'),
                    baseline.replace('param(M 1)','param(M 101)'), baseline.replace('param(L 100)','param(L nan)'),
                    baseline.replace('param(M 1)','param(M 1) param(M 1)'),
                    baseline.replace('terminal(G 2)','terminal(D 2)'), baseline.replace('nfet_core','unknown'),
                    baseline.replace('pin(2 name(G))','pin(2 name(D))'),
                    baseline.replace('unit(0.0005)','unit(0.001)'), baseline[:-3],
                    baseline.replace('#%lvsdb-klayout','bad')):
                path.write_text(bad)
                with self.subTest(control=bad),self.assertRaises((ValueError,KeyError)):
                    cli.extracted_spice(path,'TOP')
