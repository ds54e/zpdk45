# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Standard-library stub checks; no KLayout application or wheel is executed."""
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


class CLILVS(unittest.TestCase):
    def test_help_keeps_existing_modes_limit_before_mixed_mode(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exit_:
            cli.main(['--help'])
        self.assertEqual(exit_.exception.code, 0)
        self.assertIn('Within-net swaps and whole-net renames cannot be detected.\n\n'
                      'For a top joining routed and analog blocks, --mixed-netlist', output.getvalue())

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
        self.helper = patch.object(cli, 'prepare_reference', side_effect=lambda h,s,d,t: d.write_text('stub native'))
        self.prepared = self.helper.start()
        self.addCleanup(self.helper.stop)

    def stub(self, text=MATCH, report=True, version='KLayout 0.30.7', code=0,
             stderr='', terminate=False):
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

    def test_netlist_application_and_preflight(self):
        self.stub()
        source=self.base/'reference.spice'
        baseline='.subckt TOP D G S B\nM1 D G S B nfet_core W=2u L=1u NF=2 M=1\n.ends\n'
        source.write_text(baseline)
        args=['--layout',str(self.layout),'--netlist',str(source),'--cell','TOP',
              '--report',str(self.report),'--klayout',str(self.app)]
        with patch.object(cli,'invoke',wraps=cli.invoke) as application, contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(args),0)
            self.assertEqual(output.getvalue(), 'LVS: match (connectivity and drawn device parameters)\n')
            self.assertEqual(application.call_count,2)
            self.assertTrue(self.report.is_file())
            self.report.unlink()
            for text in (baseline.replace('M=1','M=101'),baseline.replace('nfet_core','res_poly'),baseline.replace('M1','X1')):
                application.reset_mock();source.write_text(text)
                self.assertEqual(cli.main(args),2)
                application.assert_not_called()
                self.assertFalse(self.report.exists())

    def test_fail_closed_tokens(self):
        for text in ('', MATCH+MATCH, MATCH+'extra\n', MATCH+'ZPDK45_LVS_MISMATCH\n',
                     MATCH.replace('PORTS COMPLETE', 'PORTS MISSING:A'),
                     MATCH.replace('COMPARE MATCH', 'COMPARE MISMATCH'),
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
        def prepare(helper, source, destination, tools):
            prepared.append(netlist_ref.namespace()['load_reference'](source))
            destination.write_text('stub native')
        self.prepared.side_effect = prepare
        args = ['--layout', str(self.layout), '--netlist', str(source),
                '--report', str(self.report), '--klayout', str(self.app)]
        for case in baselines():
            with self.subTest(device=case['reference']['devices'][0]['device']):
                source.write_text(spice(case['reference']))
                self.report.unlink(missing_ok=True)
                with patch.object(cli, 'invoke', wraps=cli.invoke) as application, contextlib.redirect_stdout(io.StringIO()):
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
            for fault, reason in (
                (dict(stderr='[FATAL] failed to allocate memory', code=1), 'failed to allocate memory'),
                (dict(terminate=True), 'stopped by signal 15'),
            ):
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
        for values in (dict(layout=self.base/'missing'), dict(reference=self.base/'missing'),
                       dict(report=self.layout), dict(report=self.source),
                       dict(report=self.base/'missing'/'out')):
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
        with patch.object(cli, 'deck', side_effect=private_deck), patch.object(cli, 'invoke', side_effect=private_invoke):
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
        with patch.dict(os.environ), patch.object(cli, 'tool_executable', return_value=sys.executable), patch.object(cli.subprocess, 'run', side_effect=observe):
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
        baseline = '.subckt TOP D G S B\nX0 D G S B LEAF\n.ends\n.subckt LEAF D G S B\nM0 D G S B nfet_core W=1u L=1u\n.ends\n'
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'hier.cdl'
            source.write_text(baseline)
            args = ['--layout','unused','--netlist',str(source),'--cell','TOP','--report',str(Path(directory)/'out')]
            observed = []
            def run(layout, path, report, app):
                observed.append(n.namespace()['load_reference'](path))
                return 0
            with patch.object(cli,'run',side_effect=run) as native, contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(args), 0)
                self.assertEqual(len(observed[0]['devices']), 1)
                self.assertEqual(observed[0]['expected_nets'],[['D'],['G'],['S'],['B']])
                for text in (baseline.replace('B LEAF','B ABSENT'), baseline.replace('D G S B LEAF','D G S LEAF'), baseline.replace('B LEAF','B TOP'), baseline.replace('TOP D ','TOP H61 ',1)):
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
        wrong=cli.ROUTED_NORMALIZER.replace('if shape.is_text():shape.delete()',
                                           'if shape.is_text():pass',1)
        self.assertNotEqual(wrong,cli.ROUTED_NORMALIZER)
        with self.assertRaisesRegex(AssertionError,'Subcell label retained'):
            self.check_policy(self.fixture(wrong))



class RoutedRunnerControls(unittest.TestCase):
    def test_count_padding_and_exactly_one_count_line(self):
        prefix = ('Subcircuit summary:\nCircuit 1: INV |Circuit 2: INV\n'
                  'Number of devices: 1 |Number of devices: 1\n'
                  'Netlists match uniquely.\nCell pin lists are equivalent.\n'
                  'Device classes INV and INV are equivalent.\n')
        final = 'Final result: Circuits match uniquely.\n.\n'
        for padding in ('\r',' \t\r'):
            raw = prefix.replace('1 |','1'+padding+'|').replace('1\n','1'+padding+'\n')+final
            self.assertTrue(cli.read_netgen_report(raw.encode(),'INV')['matches'])
        for extra in ('Number of devices: 1 |Number of devices: 1\n',
                      'Number of devices: malformed\n'):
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
        self.assertEqual(cli.read_netgen_report(padded,'counter4'),
                         cli.read_netgen_report(removed,'counter4'))

    def test_decorated_device_counts_and_existing_refusals(self):
        raw = (CANDIDATE_ROOT/'tests/fixtures/netgen-counter-removed.rpt').read_bytes()
        self.assertEqual(cli.read_netgen_report(raw, 'counter4'),
                         dict(matches=False, layout_mos=132, reference_mos=114))
        # Undecorated unequal counts remain an accepted mismatch.
        self.assertFalse(cli.read_netgen_report(raw.replace(b' **Mismatch**', b''), 'counter4')['matches'])
        for bad in (raw.replace(b' **Mismatch**', b'', 1),
                    raw.replace(b'**Mismatch**', b'*Mismatch*'),
                    raw.replace(b'114', b'132'), raw.replace(b'132', b'0'),
                    raw+raw, raw[:-1], raw.replace(b'Final result:', b'Result:'),
                    raw.replace(b'Netlists do not match.', b'Unknown result.'),
                    raw.replace(b'Number of devices:', b'Devices:'),
                    raw.replace(b'counter4', b'other')):
            with self.subTest(report=bad), self.assertRaises(ValueError):
                cli.read_netgen_report(bad, 'counter4')
        for count in (b'114', b'132'):
            bad = raw.split(b'Final result:')[0].replace(b'114', count)
            bad += b'Final result: Circuits match uniquely.\n.\n'
            with self.assertRaisesRegex(ValueError, 'CONTRADICTORY_MATCH'):
                cli.read_netgen_report(bad, 'counter4')

    def test_stub_reports_and_refusals(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            layout=root/'layout.gds';layout.write_bytes(b'stub')
            source=root/'reference.cdl'
            source.write_text('.subckt INV D G S B\nM0 D G S B nfet_core W=100n L=50n NF=1 M=1\n.ends INV\n')
            setup=root/'setup.tcl'
            models=cli.generator().mos_specification(cli.generator().load_tech())['devices']
            expected='# Generated from devices; predictive MOS-only netgen setup.\n'
            for name,contract in sorted(models.items()):
                for number in (1,2):
                    expected+='model "-circuit'+str(number)+' '+name+'" '+('nmos' if contract['well']=='pwell' else 'pmos')+'\n'
            expected+='permute default\nproperty default\n'
            for name in sorted(models):
                for number in (1,2):
                    expected+='property "-circuit'+str(number)+' '+name+'" tolerance {w 0.0} {l 0.0} {nf 0.0}\n'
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
                for raw,code,expected_exit in ((match,0,0),(mismatch,0,1),(removed,0,1),
                        (decorated_match,0,2),(removed.replace(' **Mismatch**','',1),0,2),
                        (removed.replace('**Mismatch**','*Mismatch*'),0,2),
                        (match,1,2),(match,2,2),('',0,2)):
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
    def test_contract_corners_and_malformed_extraction(self):
        from generators.klayout import netlist_ref
        header = '#%lvsdb-klayout\nlayout(top(TOP) unit(0.0005) circuit(TOP '
        nets = 'net(1 name(D)) net(2 name(G)) net(3 name(S)) net(4 name(B)) '
        pins = 'pin(1 name(D)) pin(2 name(G)) pin(3 name(S)) pin(4 name(B)) '
        suffix = 'terminal(D 1) terminal(G 2) terminal(S 3) terminal(B 4))))\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'input.lvsdb'
            def database(w,l,nf,m):
                return header+nets+pins+f'device(1 nfet_core param(W {w}) param(L {l}) param(NF {nf}) param(M {m}) '+suffix
            for w in (180,40000):
                for length in (100,40000):
                    for nf in (1,64):
                        for m in (1,100):
                            path.write_text(database(w,length,nf,m))
                            validate_netlist = lambda text: netlist_ref.parse('\n'.join(line for line in text.splitlines() if not line.lower().startswith('.model ')), 'TOP')[0]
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
                    validate_netlist = lambda text: netlist_ref.parse('\n'.join(line for line in text.splitlines() if not line.lower().startswith('.model ')), 'TOP')[0]
                    spec=validate_netlist(cli.extracted_spice(path,'TOP'))
                    self.assertEqual(spec['devices'][0]['parameters'],dict(W=w/2,L=length/2,NF=nf,M=m))
            baseline = database(400,100,1,1)
            for bad in (baseline.replace('param(W 400)','param(W 179)'),
                        baseline.replace('param(W 400)','param(W 181)'),
                        baseline.replace('param(NF 1)','param(NF 0)'),
                        baseline.replace('param(M 1)','param(M 101)'),
                        baseline.replace('param(L 100)','param(L nan)'),
                        baseline.replace('param(M 1)','param(M 1) param(M 1)'),
                        baseline.replace('terminal(G 2)','terminal(D 2)'),
                        baseline.replace('nfet_core','unknown'),
                        baseline.replace('pin(2 name(G))','pin(2 name(D))'),
                        baseline.replace('unit(0.0005)','unit(0.001)'),
                        baseline[:-3], baseline.replace('#%lvsdb-klayout','bad')):
                path.write_text(bad)
                with self.subTest(control=bad),self.assertRaises((ValueError,KeyError)):
                    cli.extracted_spice(path,'TOP')
