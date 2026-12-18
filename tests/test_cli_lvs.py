# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""CLI stub checks, native resistor controls and relocated PCell smoke."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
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

    def test_refuses_implicit_subcircuit_ground_in_every_mode(self):
        flat = MOS_TOP.replace(' S B nfet_core', ' gnd B nfet_core') + '.ends\n'
        passive = '.subckt TOP a y\nXload y gnd res_poly W=1000 L=1000\n.ends\n'
        mos = 'Ma (y a vdd GND) nfet_core W=400n L=100n'
        paren = f'.subckt TOP a y vdd\n{mos}\n.ends\n'
        hierarchical = ('.subckt TOP a y vdd\nXa a y vdd child\n.ends\n'
                        + paren.replace('.subckt TOP', '.subckt child'))
        continued = tuple(
            f'Mn y a GND{marker}body\n+ GND{marker}body\n+ nfet_core W=400n L=100n'
            for marker in ('//', ';', ' $ ')
        )
        mixed_case = paren.replace('Ma (y a vdd GND)', 'Mn y a GND gnd')
        with tempfile.TemporaryDirectory() as directory:
            layout, source, report, setup = (Path(directory)/name for name in ('layout', 'cdl', 'out', 'setup'))
            layout.touch()
            setup.touch()
            args = ['--layout', str(layout), '--cell', 'TOP', '--report', str(report)]
            prototype = ('--routed-io-prototype',)
            for mode, extra, decks in (('--netlist', (), (flat, passive, paren, hierarchical)),
                                       ('--mixed-netlist', (), (flat, passive, hierarchical)),
                                       ('--routed-netlist', ('--netgen-setup', str(setup)), (flat, hierarchical)),
                                       ('--routed-netlist', prototype, (flat, passive, mixed_case))):
                fixtures = (paren,) if extra == prototype else (paren, hierarchical)
                annotated = (fixture.replace(mos, card) for fixture in fixtures for card in continued)
                for deck in (*decks, *annotated):
                    for text in dict.fromkeys((deck, deck.replace('gnd', 'GND'))):
                        source.write_text(text)
                        kit = CANDIDATE_ROOT if extra == prototype else None
                        with (self.subTest(mode=mode, extra=extra, text=text),
                              patch.object(cli, 'selected_kit', return_value=kit),
                              patch.object(cli, 'run') as native, patch.object(cli, 'lvs_invoke') as invoke,
                              contextlib.redirect_stderr(io.StringIO()) as errors):
                            self.assertEqual(cli.main([*args, mode, str(source), *extra]), 2)
                            self.assertEqual(errors.getvalue(), 'Error: IMPLICIT_SUBCKT_GND\n')
                            native.assert_not_called()
                            invoke.assert_not_called()

    def test_explicit_ground_ports_and_unsupported_spice_ground(self):
        from generators.klayout import netlist_ref
        flat = '.subckt TOP a y vdd gnd\nMa (y, a, GND, gnd) nfet_core W=1u L=1u\n.ends\n'
        hierarchy = ('.subckt TOP a y vdd gnd\nXa a y vdd GND CHILD\n.ends\n'
                     + flat.replace('.subckt TOP', '.subckt CHILD'))
        for text, reader in ((flat, netlist_ref.parse), (hierarchy, netlist_ref.parse_hierarchical)):
            spec, _ = reader(text, 'TOP')
            self.assertEqual(spec['devices'][0]['terminals']['S'], 'gnd')
            spice, ports = cli.netgen_reference_spice(text, 'TOP')
            self.assertEqual(ports, ['a', 'y', 'vdd', 'gnd'])
            self.assertIn('y a gnd gnd nfet_core', spice)
            include = '.include "models//local;tt $ typical.lib" ; comment'
            _, ignored = reader(include + '\n' + text, 'TOP')
            self.assertEqual(ignored, ['.include "models//local;tt $ typical.lib"'])
        for text, token in ((flat + '.global gnd\n', 'UNSUPPORTED_OUTSIDE_CARD'),
                            (flat.replace('.ends', '.global gnd\n.ends'), 'UNSUPPORTED_DOT_CARD')):
            for reader in (netlist_ref.parse, netlist_ref.flatten):
                with self.assertRaisesRegex(ValueError, f'^{token}$'):
                    reader(text, 'TOP')
        with self.assertRaisesRegex(ValueError, '^UNSUPPORTED_SPICE_GROUND$'):
            netlist_ref.flatten(hierarchy.replace('GND CHILD', '0 CHILD'), 'TOP')
        with self.assertRaisesRegex(ValueError, '^IMPLICIT_SUBCKT_GND$'):
            netlist_ref.flatten(hierarchy.replace('vdd gnd\n', 'vdd vss\n', 1), 'TOP')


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


def live_routed_run(binary, paths, drawn_default=None):
    """Run the CLI with live Netgen, or with a stub that replays a report; mocks only the extraction."""
    from subprocess import CompletedProcess
    layout, report, setup, kit, source, stub = paths
    pin = cli.validate_manifest()['tools']['netgen']['version']
    normalized = CompletedProcess([], 0, 'ZPDK45_ROUTED_IO_UNMARKED\n', '')

    def run(reference, drawn=None, replay=None):
        source.write_text(reference)
        executable = binary
        if replay is not None:
            stub.write_text('#!'+sys.executable+'\nimport pathlib,sys\n'
                            'if len(sys.argv)==2:\n print('+repr('Netgen '+pin+' compiled fixture')+');'
                            'sys.exit(0)\n'
                            'pathlib.Path(sys.argv[-1]).write_text('+repr(replay)+')\n')
            stub.chmod(0o755)
            executable = stub
        output = io.StringIO()
        with (patch.object(cli, 'selected_kit', return_value=kit),
              patch.object(cli, 'lvs_invoke', return_value=normalized),
              patch.object(cli, 'run'),
              patch.object(cli, 'extracted_spice', return_value='.model nfet_core nmos\n' + (drawn or drawn_default)),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
            code = cli.main(['--layout', str(layout), '--cell', 'TOP', '--report', str(report),
                             '--routed-netlist', str(source), '--netgen-setup', str(setup),
                             '--netgen', str(executable)])
        return code, output.getvalue()
    return run


def routed_workspace(directory, selected):
    """Return live_routed_run paths with the kit and Netgen setup of one release installed."""
    from generators.klayout import pdk, release
    names = ('layout.gds', 'netgen.rpt', 'setup.tcl', 'kit', 'reference.cdl', 'netgen')
    paths = tuple(Path(directory)/name for name in names)
    pdk.install_inputs(paths[3], release.Projection(selected=selected))
    paths[0].touch()
    paths[2].write_text(pdk.netgen_setup(selected=selected))
    return paths


class RoutedRunnerControls(unittest.TestCase):
    def test_unequal_parallel_lengths_match_in_both_reference_orders(self):
        from generators.klayout import pdk

        binary = shutil.which(cli.validate_manifest()['tools']['netgen']['binary'])
        if binary is None:
            self.skipTest('The pinned Netgen executable is unavailable')
        with tempfile.TemporaryDirectory() as directory:
            paths = routed_workspace(directory, (5, 5))
            report = paths[1]
            for frozen in ((4, 0), (4, 5), (5, 0)):
                self.assertNotIn('parallel disable', pdk.netgen_setup(selected=frozen))
            short = 'M1 D G S B nfet_core W=240n L=100n NF=1 M=1\n'
            long = 'M2 D G S B nfet_core W=240n L=200n NF=1 M=1\n'
            template = '.subckt TOP D G S B\n{}.ends TOP\n'
            run = live_routed_run(binary, paths, template.format(long + short))
            for order, cards in [('ab', short + long), ('ba', long + short)]:
                for expected in (0, 1):
                    with self.subTest(order=order, expected=expected):
                        code, text = run(template.format(cards if expected == 0 else cards.replace('L=200n', 'L=180n')))
                        self.assertEqual(code, expected, text)
                        verdict = cli.read_netgen_report(report.read_bytes(), 'TOP')
                        self.assertEqual(verdict, dict(matches=expected == 0, layout_mos=2, reference_mos=2))

    def test_core_symmetry_match_is_live_and_controls_refuse(self):
        from subprocess import CompletedProcess
        binary = shutil.which(cli.validate_manifest()['tools']['netgen']['binary'])
        if binary is None:
            self.skipTest('The pinned Netgen executable is unavailable')
        card = 'M{} {} {} {} B nfet_core W=240n L=100n NF=1 M=1\n'
        def netlist(second_leg, cell='TOP', pins='D G S B'):
            rows = [card.format(1, 'D', 'G', 'mida'), card.format(2, 'mida', 'G', 'S'),
                    card.format(3, *second_leg[:1], 'G', second_leg[1]),
                    card.format(4, second_leg[1], 'G', second_leg[2])]
            return f'.subckt {cell} {pins}\n' + ''.join(rows) + f'.ends {cell}\n'
        drawn = '.model nfet_core nmos\n' + netlist(('D', 'midb', 'S'))
        with tempfile.TemporaryDirectory() as directory:
            layout, report, setup, kit, source, stub = routed_workspace(directory, (5, 5))
            args = ['--layout', str(layout), '--cell', 'TOP', '--report', str(report),
                    '--routed-netlist', str(source), '--netgen-setup', str(setup)]
            normalized = CompletedProcess([], 0, 'ZPDK45_ROUTED_IO_UNMARKED\n', '')
            def run(netgen, cdl, cell='TOP'):
                source.write_text(cdl)
                output = io.StringIO()
                layout_spice = drawn if cell == 'TOP' else '.model nfet_core nmos\n' + netlist(('D', 'midb', 'S'), cell)
                with (patch.object(cli, 'selected_kit', return_value=kit),
                      patch.object(cli, 'lvs_invoke', return_value=normalized),
                      patch.object(cli, 'run'),
                      patch.object(cli, 'extracted_spice', return_value=layout_spice),
                      contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
                    return cli.main([*args, '--cell', cell, '--netgen', str(netgen)]) if cell != 'TOP' else \
                        cli.main([*args, '--netgen', str(netgen)]), output.getvalue()
            code, text = run(binary, netlist(('D', 'midb', 'S')))
            raw = report.read_bytes()
            self.assertEqual(code, 0, text)
            self.assertIn(b'Netlists match with 3 symmetries.\n', raw)
            self.assertIn(b'Final result: Circuits match uniquely.\n', raw)
            self.assertEqual(cli.read_netgen_report(raw, 'TOP'),
                             dict(matches=True, layout_mos=4, reference_mos=4))
            # A real connectivity difference is a mismatch, not a refused report.
            code, text = run(binary, netlist(('D', 'midb', 'D')))
            self.assertEqual(code, 1, text)
            self.assertFalse(cli.read_netgen_report(report.read_bytes(), 'TOP')['matches'])
            # Damaged or contradictory reports are refused with exit 2.
            # Cell names that look like diagnostics stay data on a clean live report.
            code, text = run(binary, netlist(('D', 'midb', 'S'), 'edge_mismatches'), 'edge_mismatches')
            self.assertEqual(code, 0, text)
            # A live extra reference pin is a mismatch; its pin evidence must not be transplanted.
            code, text = run(binary, netlist(('D', 'midb', 'S'), pins='D G S B X'))
            self.assertEqual(code, 1, text)
            failed_pins = report.read_text()
            self.assertIn('Netlists match with 3 symmetries.', failed_pins)
            pin = cli.validate_manifest()['tools']['netgen']['version']
            symmetric = raw.decode()
            equivalent = 'Cell pin lists are equivalent.\n'
            unpaired = next(s for s in failed_pins.splitlines() if '(no matching pin)' in s)
            altered = next(s for s in failed_pins.splitlines() if 'altered to match.' in s)
            rule = symmetric.split(equivalent)[0].splitlines()[-1]
            final = 'Final result: Circuits match uniquely.\n.\n'
            statement = 'Netlists match with 3 symmetries.\n'
            summary_part, pin_part = symmetric.split('Subcircuit pins:\n')
            pin_marker = 'Subcircuit pins:\n'
            for damaged in (symmetric.replace(final, 'Circuits match uniquely with port errors.\n' + final),
                            symmetric.replace(final, 'Subcell(s) failed matching.\n' + final),
                            symmetric.replace(statement, 'Netlists match with 1 symmetries.\nNote: Netlists match uniquely.\n'),
                            symmetric.replace(statement, statement + 'Netlists match\tuniquely.\n'),
                            symmetric.replace(final, 'Unexpected text ' + final),
                            summary_part + pin_marker + re.sub(r'^Circuit 1: TOP[ \t]*\|Circuit 2: TOP', 'Circuit 1: OTHER | Circuit 2: TOP',
                                                               pin_part, count=1, flags=re.M),
                            symmetric.replace(equivalent, unpaired + '\n' + equivalent),
                            symmetric.replace(rule + '\n' + equivalent, unpaired + '\n' + rule + '\n' + equivalent),
                            symmetric.replace(equivalent, altered + '\n' + equivalent),
                            failed_pins.split('Device classes ')[0] + symmetric[symmetric.index(equivalent):],
                            symmetric.replace(statement, statement + ' Netlists match with 2 symmetries.\n'),
                            re.sub(r'\|Circuit 2: TOP', '|Circuit 2: OTHER extra', summary_part, count=1) + pin_marker + pin_part,
                            symmetric.replace('|Number of nets: 6', '|Number of nets: 5'),
                            symmetric.replace('Number of devices: 4', ' Number of devices: 4', 1),
                            symmetric.replace('Number of nets: 6', 'Number of  nets: 6', 1),
                            symmetric.replace('with 3 symmetries.', 'with 3 symmetry.'),
                            symmetric.replace('with 3 symmetries.', 'with 1 symmetries.'),
                            symmetric.replace('with 3 symmetries.', 'with 03 symmetries.'),
                            symmetric.replace('Netlists match with 3', 'Netlists match uniquely.\nNetlists match with 3'),
                            symmetric.replace('Netlists match with 3', 'Netlists match with 2 symmetries.\nNetlists match with 3'),
                            symmetric.replace('with 3 symmetries.', 'with 3 symmetries.\nProperty errors were found.'),
                            symmetric.replace('Cell pin lists are equivalent.\n', ''),
                            symmetric.replace('Final result: Circuits match uniquely.\n.\n',
                                              'Final result: Circuits match uniquely.\n'),
                            re.sub(r'(\|Number of devices: )4', r'\g<1>5', symmetric),
                            symmetric.replace('TOP', 'OTHER'),
                            symmetric[:-3]):
                stub.write_text('#!'+sys.executable+'\nimport pathlib,sys\n'
                                'if len(sys.argv)==2:\n print('+repr('Netgen '+pin+' compiled fixture')+');sys.exit(0)\n'
                                'pathlib.Path(sys.argv[-1]).write_text('+repr(damaged)+')\n')
                stub.chmod(0o755)
                with self.subTest(damaged=damaged[-120:]):
                    self.assertNotEqual(damaged, symmetric)
                    code, text = run(stub, netlist(('D', 'midb', 'S')))
                    self.assertEqual(code, 2, text)
                    self.assertFalse(report.exists(), 'A damaged report must not be published')

    def test_native_failure_records_and_structure_are_refused_without_publication(self):
        binary = shutil.which(cli.validate_manifest()['tools']['netgen']['binary'])
        if binary is None:
            self.skipTest('The pinned Netgen executable is unavailable')
        def netlist(gate='G', pins='D G S B', width='240n'):
            ports = pins.replace(' G ', f' {gate} ')
            legs = (('M1', 'D', 'mida', width), ('M2', 'mida', 'S', '240n'),
                    ('M3', 'D', 'midb', '240n'), ('M4', 'midb', 'S', '240n'))
            return f'.subckt TOP {ports}\n' + ''.join(
                f'{name} {drain} {gate} {source} B nfet_core W={w} L=100n NF=1 M=1\n'
                for name, drain, source, w in legs) + '.ends TOP\n'
        with tempfile.TemporaryDirectory() as directory:
            paths = routed_workspace(directory, (5, 5))
            report, source, stub = paths[1], paths[4], paths[5]
            run = live_routed_run(binary, paths, netlist())
            code, text = run(netlist())
            self.assertEqual(code, 0, text)
            good = report.read_text()
            # A legal pin identifier that looks like a diagnostic is data on a genuine symmetry match.
            code, text = run(netlist(gate='edge_mismatches'), drawn=netlist(gate='edge_mismatches'))
            self.assertEqual(code, 0, text)
            self.assertIn('Netlists match with 3 symmetries.', report.read_text())
            self.assertIn('edge_mismatches', report.read_text())
            # Real faults stay ordinary mismatches with their native evidence.
            code, text = run(netlist(pins='D G S B midb'))
            self.assertEqual(code, 1, text)
            exposed = report.read_text()
            code, text = run(netlist(pins='G S B'))
            self.assertEqual(code, 1, text)
            missing = report.read_text()
            self.assertIn('(no pin, node is D)', missing)
            code, text = run(netlist(width='250n'))
            self.assertEqual(code, 1, text)
            first_width = report.read_text()
            code, text = run(netlist().replace('240n', '260n'))
            self.assertEqual(code, 1, text)
            wide = report.read_text()
            self.assertIn('delta=8%', wide)
            self.assertFalse(cli.read_netgen_report(wide.encode(), 'TOP')['matches'])
            equivalent, classes = 'Cell pin lists are equivalent.', 'Device classes TOP and TOP are equivalent.'
            final = 'Final result: Circuits match uniquely.\n.\n'
            nets = next(row for row in good.splitlines() if row.startswith('Number of nets:'))
            midpoint = next(row for row in exposed.splitlines() if '(no pin, node is ' in row)
            width_row = next(row for row in first_width.splitlines() if 'circuit1:' in row)
            table = good.split('Subcircuit pins:\n')[1].split(equivalent)[0]
            left, right = good.split('Subcircuit pins:\n')
            cases = {
                'right-column missing pin': good.replace(equivalent, 'D' + ' '*20 + '|(no pin, node is D)\n' + equivalent),
                'left-column missing pin': good.replace(equivalent, midpoint + '\n' + equivalent),
                'unpaired pin': good.replace(equivalent, '(no matching pin)  |X\n' + equivalent),
                'missing port with clean footer': missing.split('Cell pin lists for ')[0] + good[good.index(equivalent):],
                'wrong width with clean verdicts': wide.split('Final result:')[0].replace(' with property errors.', '.') + good[good.index(final):],
                'width failure record': good.replace(final, width_row + '\n' + final),
                'property type record': good.replace(final, '(property type mismatch)\n' + final),
                'global failure banner': good.replace(final, '   Networks match locally but not globally.\n' + final),
                'subcell failure list': good.replace(final, 'The following subcells failed to match:\n TOP(1)\n' + final),
                'pin length failure': good.replace(final, 'Pin lists are different length, cannot match pins!\n' + final),
                'altered pin lists': good.replace(equivalent, 'Cell pin lists for TOP and TOP altered to match.\n' + equivalent),
                'competing verdict': good.replace(final, 'Circuits match with 2 symmetries.\n' + final),
                'competing plural verdict': good.replace(final, 'Circuits match with 3 symmetries.\n' + final),
                'inline pin verdict': good.replace(equivalent, 'Unexpected text ' + equivalent),
                'noted pin verdict': good.replace(equivalent, 'Note: ' + equivalent),
                'inline class verdict': good.replace(classes, 'Note: ' + classes),
                'competing class verdict': good.replace(classes, 'Device classes TOP and OTHER are equivalent.\n' + classes),
                'duplicate class verdict': good.replace(classes, classes + '\n' + classes),
                'pin table deleted': good.replace('Subcircuit pins:\n' + table, ''),
                'pin table without rows': good.replace(table, table.splitlines()[0] + '\n'),
                'pin title deleted': left + 'Subcircuit pins:\n' + '\n'.join(right.split('\n')[1:]),
                'net count deleted': good.replace(nets + '\n', ''),
                'net count repeated with another total': good.replace(nets, nets + '\n' + nets.replace('6', '5')),
                'net count zero': good.replace(nets, nets.replace('6', '0')),
                'net count unequal': good.replace('|Number of nets: 6', '|Number of nets: 5'),
                'net count in the pin section': good.replace(nets + '\n', '').replace(equivalent, nets + '\n' + equivalent),
            }
            for label, damaged in cases.items():
                with self.subTest(label=label):
                    self.assertNotEqual(damaged, good)
                    code, text = run(netlist(pins='G S B') if label == 'missing port with clean footer' else
                                     netlist().replace('240n', '260n') if label.startswith('wrong width') else
                                     netlist(), replay=damaged)
                    self.assertEqual(code, 2, text)
                    self.assertFalse(report.exists(), 'A damaged report must not be published')

    def test_crossed_pin_rows_and_unmatched_ports_are_refused_without_publication(self):
        binary = shutil.which(cli.validate_manifest()['tools']['netgen']['binary'])
        if binary is None:
            self.skipTest('The pinned Netgen executable is unavailable')
        # Scalarized 41-character bus-port names fill Netgen's fixed-width pin columns.
        data, gate = (cli.routed_reference.__globals__['re'].sub(r'^', 'B', name.encode().hex())
                      for name in ('data_bus_segment[10]', 'gate_bus_segment[10]'))
        self.assertEqual((len(data), len(gate)), (41, 41))
        def netlist(drain=data, gate_pin=gate, extra='', spare=''):
            legs = (('M1', drain, 'mida'), ('M2', 'mida', 'S'), ('M3', drain, 'midb'), ('M4', 'midb', 'S'))
            return f'.subckt TOP {drain} {gate_pin} S B{extra}\n' + ''.join(
                f'{name} {a} {gate_pin} {b} B nfet_core W=240n L=100n NF=1 M=1\n' for name, a, b in legs) + '.ends TOP\n'
        with tempfile.TemporaryDirectory() as directory:
            paths = routed_workspace(directory, (5, 5))
            report, source, stub = paths[1], paths[4], paths[5]
            run = live_routed_run(binary, paths, '')
            code, text = run(netlist(), netlist())
            self.assertEqual(code, 0, text)
            good = report.read_text()
            self.assertIn('Netlists match with 3 symmetries.', good)
            # Netgen compares pin names case-insensitively; a case difference is still a match.
            code, text = run(netlist(extra=' X1'), netlist(extra=' x1'))
            self.assertEqual(code, 0, text)
            self.assertRegex(report.read_text(), r'(?m)^x1 +\|X1 +$')
            # An intact swap of the two long ports is an ordinary mismatch.
            code, text = run(netlist(), netlist(drain=gate, gate_pin=data))
            self.assertEqual(code, 1, text)
            swapped = report.read_text()
            # Different unused ports are an ordinary mismatch with native unmatched-pin records.
            code, text = run(netlist(extra=' X1'), netlist(extra=' Y1'))
            self.assertEqual(code, 1, text)
            unused = report.read_text()
            self.assertIn('(no matching pin)', unused)
            self.assertIn('disconnected node: Y1', unused)
            self.assertFalse(cli.read_netgen_report(unused.encode(), 'TOP')['matches'])
            equivalent, final = 'Cell pin lists are equivalent.\n', 'Final result: Circuits match uniquely.\n.\n'
            pins = lambda text: text.split('Subcircuit pins:\n')[1].split('-----------', 1)[1].split('\n', 1)[1]
            crossed_table = pins(swapped).split('---')[0]
            good_table = pins(good).split('---')[0]
            self.assertNotEqual(crossed_table, good_table)
            head, tail = good.split(good_table)
            disconnected = ''.join(row + '\n' for row in unused.splitlines() if 'disconnected node' in row)
            row = lambda a, b: f'{a:<43}|{b:<43}\n'
            cases = {
                'crossed 41-character rows with a clean footer': head + crossed_table + tail,
                'one crossed row': good.replace(row(data, data), row(data, gate)),
                'crossed rows in the other order': good.replace(row(data, data), row(gate, data)),
                'different pins in one row': good.replace(row(data, data), row(data, 'X1')),
                'native unmatched-pin table with a clean footer':
                    disconnected + head + good_table + row('(no matching pin)', 'X1') + row('Y1', '(no matching pin)') + tail,
                'disconnected ports with a clean pin table': disconnected + good,
                'one-sided disconnected port': 'Cell TOP (1) disconnected node: X1\n' + good,
                'differing disconnected ports with matching rows':
                    disconnected + head + good_table + row('X1', 'X1') + row('Y1', 'Y1') + tail,
                'unmatched pin without a disconnected record': good.replace(equivalent, row('Y1', '(no matching pin)') + equivalent),
                'unmatched-pin sentence': good.replace(final, 'Pin Y1 has no matching pin in circuit 2.\n' + final),
            }
            for label, damaged in cases.items():
                with self.subTest(label=label):
                    self.assertNotEqual(damaged, good)
                    with self.assertRaisesRegex(ValueError, 'CONTRADICTORY_MATCH'):
                        cli.read_netgen_report(damaged.encode(), 'TOP')
                    code, text = run(netlist(), netlist(), replay=damaged)
                    self.assertEqual(code, 2, text)
                    self.assertFalse(report.exists(), 'A damaged report must not be published')

    def test_single_symmetry_match_is_live_and_controls_refuse(self):
        binary = shutil.which(cli.validate_manifest()['tools']['netgen']['binary'])
        if binary is None:
            self.skipTest('The pinned Netgen executable is unavailable')
        # A through leg, two dangling stubs and a floating chain give Netgen exactly one tie to break.
        def bank(legs):
            cards = (f'M{i} {a} G {b} B nfet_core W=240n L=100n NF=1 M=50\n' for i, (a, b) in enumerate(legs))
            return '.subckt TOP D G S B\n' + ''.join(cards) + '.ends TOP\n'
        legs = (('D', 'S'), ('b', 'D'), ('a', 'c'), ('D', 'd'))
        with tempfile.TemporaryDirectory() as directory:
            paths = routed_workspace(directory, (5, 5))
            report = paths[1]
            run = live_routed_run(binary, paths, bank(legs))
            code, text = run(bank(legs))
            self.assertEqual(code, 0, text)
            good = report.read_text()
            self.assertIn('Netlists match with 1 symmetry.\n', good)
            self.assertIn('Final result: Circuits match uniquely.\n', good)
            verdict = cli.read_netgen_report(good.encode(), 'TOP')
            self.assertEqual(verdict, dict(matches=True, layout_mos=4, reference_mos=4))
            # One device moved to another net is an ordinary mismatch, not a refused report.
            self.assertEqual(run(bank(legs), bank(legs[:3] + (('S', 'd'),)))[0], 1)
            self.assertFalse(cli.read_netgen_report(report.read_bytes(), 'TOP')['matches'])
            # Only the exact singular spelling is accepted; damage is exit 2 and nothing is published.
            one = 'Netlists match with 1 symmetry.\n'
            nets = next(r for r in good.splitlines() if r.startswith('Number of nets:'))
            replaced = [(one, 'Netlists match with 1 symmetries.\n'), (one, 'Netlists match with 0 symmetry.\n'),
                        (one, 'Netlists match with 2 symmetry.\n'), (one, 'Netlists match with 01 symmetry.\n'),
                        (one, one + 'Netlists match uniquely.\n'), (one, one + one),
                        (one, one + 'Property errors were found.\n'), (nets + '\n', ''),
                        ('Cell pin lists are equivalent.\n', ''), ('TOP', 'OTHER')]
            for damaged in [good.replace(old, new) for old, new in replaced] + [good[:-3]]:
                with self.subTest(damaged=damaged[-60:]):
                    code, text = run(bank(legs), replay=damaged)
                    self.assertEqual(code, 2, text)
                    self.assertFalse(report.exists(), 'A damaged report must not be published')

    def test_release_six_splits_parallel_multiplicity_and_mismatch_is_exit_one(self):
        binary = shutil.which(cli.validate_manifest()['tools']['netgen']['binary'])
        binary or self.skipTest('The pinned Netgen executable is unavailable')

        def bank(*counts):
            cards = (f'M{i} D G S B nfet_core W=240n L=100n NF=1 M={m}\n' for i, m in enumerate(counts))
            return '.subckt TOP D G S B\n' + ''.join(cards) + '.ends TOP\n'
        four = bank(50, 50, 50, 50)
        with tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as directory:
            # Release 5.5 bounds the combined count, so four M=50 cards are refused before Netgen runs.
            paths = routed_workspace(old, (5, 5))
            code, text = live_routed_run(binary, paths, bank(100, 100))(four)
            self.assertEqual((code, 'OUT_OF_RANGE: M' in text, paths[1].exists()), (2, True, False), text)
            # Release 6.0 bounds M per input card: four M=50 cards are 200 devices, split as 100 + 100.
            paths = routed_workspace(directory, (6, 0))
            run = live_routed_run(binary, paths, bank(100, 100))
            code, text = run(four)
            self.assertEqual(code, 0, text)
            self.assertIn('Netlists match with 1 symmetry.\n', paths[1].read_text())
            code, text = run(four, bank(100, 99))
            self.assertEqual(code, 1, text)
            self.assertIn('M circuit1: 99   circuit2: 100', paths[1].read_text())
            self.assertFalse(cli.read_netgen_report(paths[1].read_bytes(), 'TOP')['matches'])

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
        from generators.klayout import netlist_ref, pdk, release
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
        for path, version in ((root, (5, 0)), (kit, (5, 5))):
            pdk.install_inputs(path, release.Projection(selected=version))
        self.assertEqual(cli.mixed_reference(guarded.format(sentinel), 'TOP', kit=kit),
                         cli.mixed_reference(guarded.format(''), 'TOP', kit=kit))
        invalid = ((root, guarded, sentinel, 'AS'), (kit, plain, sentinel, 'AS'),
                   (kit, guarded, 'as=-1 ad=0 ps=0 pd=0', 'AS'), (kit, guarded, 'pd=-2 ps=-2 ad=-2 as=-2', 'AS'),
                   (kit, guarded, 'ad=-1 ps=-1 pd=-1', 'AD'), (kit, guarded, 'ps=-1e-12', 'PS'))
        for selected, card, junctions, key in invalid:
            with self.subTest(junctions=junctions), self.assertRaisesRegex(ValueError, f'^NEGATIVE_JUNCTION_PARAMETER: {key}$'):
                cli.mixed_reference(card.format(junctions), 'TOP', kit=selected)

    def test_contract_corners_and_malformed_extraction(self):
        from generators.klayout import netlist_ref, pdk, release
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
            legacy = Path(directory)/'legacy'
            pdk.install_inputs(legacy, release.Projection(selected=(5, 5)))
            path.write_text(baseline.replace('param(M 1)', 'param(M 101)'))
            with self.assertRaisesRegex(ValueError, 'EXTRACTION_PARAMETER_RANGE'):
                cli.extracted_spice(path, 'TOP', kit=legacy)
            if release.kit_version() >= (6, 0):
                self.assertEqual([device['parameters']['M'] for device in
                                  validate_netlist(cli.extracted_spice(path, 'TOP'))['devices']], [100, 1])
            for bad in (baseline.replace('param(W 400)','param(W 179)'),
                    baseline.replace('param(W 400)','param(W 181)'), baseline.replace('param(NF 1)','param(NF 0)'),
                    baseline.replace('param(L 100)','param(L nan)'),
                    baseline.replace('param(M 1)','param(M 1) param(M 1)'),
                    baseline.replace('terminal(G 2)','terminal(D 2)'), baseline.replace('nfet_core','unknown'),
                    baseline.replace('pin(2 name(G))','pin(2 name(D))'),
                    baseline.replace('unit(0.0005)','unit(0.001)'), baseline[:-3],
                    baseline.replace('#%lvsdb-klayout','bad')):
                path.write_text(bad)
                with self.subTest(control=bad),self.assertRaises((ValueError,KeyError)):
                    cli.extracted_spice(path,'TOP')


class SharedPolyresLVS(unittest.TestCase):
    sizes = ((450, 1000), (700, 1000))

    @classmethod
    def setUpClass(cls):
        from generators.klayout import pdk, release
        from generators.klayout.manifest import executable

        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.kit = cls.work / 'kit'
        pdk.install_inputs(cls.kit, release.Projection(selected=(6, 0)))
        cls.app = executable('klayout')

    def fixture(self, spacing, fault=None):
        import klayout.db as db
        from generators.pcells.passive import res_poly
        from generators.pcells.tapvia import Inputs

        inputs = Inputs(self.kit)
        layout = db.Layout()
        layout.dbu = float(inputs.dbu_nm / 1000)
        top = layout.create_cell('TOP')

        def layer(name, purpose='drawing'):
            info = inputs.layers[name]
            return layout.layer(info['gds_layer'], info['purposes'][purpose])

        spacing_dbu = int(spacing / inputs.dbu_nm)
        dy = 0
        for index, (width, length) in enumerate(self.sizes, 1):
            geometry = res_poly(W=width, L=length, root=self.kit)
            for r in geometry.rectangles:
                box = db.Box(r.x1, r.y1 + dy, r.x2, r.y2 + dy)
                if r.layer == inputs.layers['poly']['gds_layer'] and index == 2 and fault == 'notch':
                    notch = db.Box(200, box.bottom - 200, 400, box.bottom + 200)
                    top.shapes(layer('poly')).insert(db.Region(box) - db.Region(notch))
                else:
                    top.shapes(layout.layer(r.layer, r.datatype)).insert(box)
            for terminal, (pad,) in geometry.terminals.items():
                top.shapes(layer('metal1', 'label')).insert(
                    db.Text(f'{terminal}{index}', db.Trans(pad.x1 + 20, pad.y1 + dy + 20)))
            dy += int(width / inputs.dbu_nm) + spacing_dbu

        marks = top.shapes(layer('polyres'))
        self.assertEqual(len(list(db.Region(marks).each_merged())), 1)
        bodies = db.Region(marks) & db.Region(top.shapes(layer('poly')))
        self.assertEqual(sorted(piece.is_box() for piece in bodies.each_merged()),
                         [fault != 'notch', True])
        if fault == 'orphan':
            marks.insert(db.Box(10000, 0, 11000, 1000))
        if fault in ('active', 'contact'):
            top.shapes(layer(fault)).insert(db.Box(500, 100, 600, 200))
        gds = self.work / 'resistors.gds'
        layout.write(str(gds))
        return gds, inputs.dbu_nm

    def compare(self, gds):
        from tools import zpdk45_drc as drc

        source = self.work / 'resistors.spice'
        source.write_text('.subckt TOP A1 B1 A2 B2\n' + ''.join(
            f'Xpair{index} A{index} B{index} res_poly W={width} L={length}\n'
            for index, (width, length) in enumerate(self.sizes, 1)) + '.ends TOP\n')
        report = self.work / 'resistors.lvsdb'
        native_results = []
        run_tool = drc.run_tool

        def capture(command, **kwargs):
            result = run_tool(command, **kwargs)
            if '-r' in command:
                native_results.append(result)
            return result

        output = io.StringIO()
        with (patch.dict(os.environ, PDK_ROOT=str(self.kit.parent), PDK=self.kit.name),
              patch.object(drc, 'run_tool', side_effect=capture),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
            code = cli.main(['--layout', str(gds), '--netlist', str(source), '--cell', 'TOP',
                             '--report', str(report), '--klayout', self.app, '--timeout', '60'])
        self.assertEqual(len(native_results), 1, output.getvalue())
        return code, native_results[0], report

    def test_drc_clean_pairs_match_with_independent_terminals(self):
        from checks.lvs.devices.res_records import records
        from tools import zpdk45_drc as drc

        for spacing in (100, 150):
            with self.subTest(spacing_nm=spacing):
                gds, dbu_nm = self.fixture(spacing)
                deck = drc.deck
                output = io.StringIO()
                with (patch.object(drc, 'deck', side_effect=lambda cache: deck(cache, self.kit/'tech')),
                      contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
                    drc_code = drc.main(['--layout', str(gds), '--klayout', self.app, '--timeout', '60',
                                         '--report', str(self.work / 'resistors.lyrdb')])
                self.assertEqual(drc_code, 0, output.getvalue())
                code, native, report = self.compare(gds)
                self.assertEqual(code, 0, native.stdout + native.stderr)
                self.assertTrue(report.is_file())
                self.assertCountEqual(records(native.stdout), [
                    dict(device='res_poly', W_dbu=width / dbu_nm, L_dbu=length / dbu_nm,
                         terminals=dict(A=f'A{index}', B=f'B{index}'))
                    for index, (width, length) in enumerate(self.sizes, 1)])

    def test_refuses_malformed_bodies_and_orphan_markers(self):
        for fault, diagnostic in (('notch', 'RES_NONRECTANGULAR_BODY'), ('orphan', 'RES_ORPHAN_MARKER'),
                                  ('active', 'RES_BODY_ACTIVE'), ('contact', 'RES_BODY_CONTACT')):
            with self.subTest(fault=fault):
                gds, _ = self.fixture(100, fault)
                code, native, report = self.compare(gds)
                self.assertEqual(code, 2, native.stdout + native.stderr)
                self.assertIn(diagnostic, native.stderr)
                self.assertFalse(report.exists())


class RelocatedPCellSmoke(unittest.TestCase):
    def test_inverter_drc_lvs_and_shorted_control(self):
        from checks.guide import pages
        from generators.klayout import generate, netlist_ref, pdk
        from generators.klayout.manifest import executable
        from tools.zpdk45_drc import report_complete, report_counts

        app = shutil.which(executable('klayout')) or shutil.which('klayout')
        if app is None and os.environ.get('ZPDK45_TEST_MODE') != 'full':
            self.skipTest('KLayout application is missing')
        self.assertIsNotNone(app, 'KLayout application is missing')
        base_tmp = next((base for base in (tempfile.gettempdir(), os.getenv('TEMP'))
                         if base and Path(base).is_dir() and os.access(base, os.W_OK)
                         and not Path(base).resolve().is_relative_to(CANDIDATE_ROOT)), '/tmp')
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base_tmp))).resolve()
        work, kit = root/'work', root/'relocated_pdk'
        work.mkdir()
        self.assertFalse(work.is_relative_to(CANDIDATE_ROOT))
        pdk.build(root/'build/pdk').rename(kit)
        env = dict(os.environ, PDK_ROOT=str(root), PDK=kit.name, QT_QPA_PLATFORM='offscreen',
                   KLAYOUT_HOME=str(work/'klayout-home'))
        env.pop('PYTHONPATH', None)
        env.pop('KLAYOUT_PATH', None)

        def run(*command):
            result = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        page = CANDIDATE_ROOT/'docs/guide'/pages.OWN_LAYOUT
        blocks = dict(pages.blocks(page.read_text(), page.name))
        draw = blocks['own-layout-draw'].split("python - <<'PYTHON'\n", 1)[1].rsplit('PYTHON\n', 1)[0]
        spice = blocks['own-layout-schematic'].split("<<'SPICE'\n", 1)[1].rsplit('SPICE\n', 1)[0]
        output = work/'build/own-layout'
        drawn = run(sys.executable, '-IB', '-c', 'from pathlib import Path\n'
                    'Path("build/own-layout").mkdir(parents=True)\n' + draw +
                    'metal.insert(db.DBox(0.2, 0.735, 0.73, 0.87))  # Bridge IN to OUT.\n'
                    'layout.write("shorted.gds")\n')
        self.assertIn(f'Loaded PCells from {kit}/generators/pcells/zpdk45_pcells.py', drawn.splitlines())
        gds, decks = output/'inverter.gds', kit/'libs.tech/klayout'
        drc_deck, drc_report = decks/'drc/zpdk45.drc', work/'inverter.lyrdb'
        run(app, '-b', '-r', drc_deck, '-rd', f'input={gds}', '-rd', f'report={drc_report}')
        doc = generate.load_tech(kit/'tech')
        report_complete(drc_report, drc_deck, doc)
        counts, warnings = report_counts(drc_report, doc)
        self.assertEqual(counts.keys() - (warnings & {'PRJ.DENSITY.1'}), set(), counts)

        reference, native = work/'reference.json', work/'reference.native'
        reference.write_text(netlist_ref.dumps(netlist_ref.parse(spice, 'MY_INV', root=kit)[0]))
        native.write_text(run(sys.executable, '-IB', decks/'lvs/zpdk45_reference.py', reference))
        for layout, verdict, code in ((gds, 'MATCH', 0), (work/'shorted.gds', 'MISMATCH', 1)):
            with self.subTest(layout=layout.name):
                report = work/f'{layout.stem}.lvsdb'
                result = run(app, '-b', '-r', decks/'lvs/zpdk45_lvs.rb', '-rd', f'input={layout}',
                             '-rd', f'reference_native={native}', '-rd', f'report={report}')
                self.assertGreater(report.stat().st_size, 0)
                self.assertIn(f'ZPDK45_LVS_COMPARE {verdict}', result.splitlines())
                self.assertEqual(cli.outcome(result), code, result)
