# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the guide table with command source and exercised outcomes."""
import ast
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
from subprocess import CompletedProcess, run as run_shell
import tempfile
import unittest
from unittest.mock import patch

from checks.guide.pages import BLOCK
from generators.fill import FillEngine
from generators.fill import report as fill_report
from generators.klayout import netlist_ref
from generators.klayout.manifest import validate_manifest
from tests.test_user_guide import FENCE
from tools import (
    zpdk45_assume, zpdk45_cli, zpdk45_cosim, zpdk45_drc, zpdk45_f0_die, zpdk45_fill, zpdk45_flow,
    zpdk45_lvs, zpdk45_mc, zpdk45_pdn_synth, zpdk45_pex, zpdk45_top,
)

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT/'docs/guide/exit-codes.md'
VERSION = 'KLayout ' + validate_manifest()['tools']['klayout']['version'] + '\n'
COMMANDS = (zpdk45_assume, zpdk45_cli, zpdk45_cosim, zpdk45_drc, zpdk45_f0_die, zpdk45_fill, zpdk45_flow,
            zpdk45_lvs, zpdk45_mc, zpdk45_pdn_synth, zpdk45_pex, zpdk45_top)
HIDDEN_MARKDOWN = re.compile(rf'{FENCE.pattern}|<!--.*?(?:-->|\Z)', FENCE.flags)
ATX_HEADING = re.compile(r'^ {0,3}(#{1,6})(?=[ \t]|$)', re.M)
COMMAND_TABLE = re.compile(
    r'^ {0,3}\|[ \t]*Command[ \t]*\|(?P<codes>[^\n]+)\|[ \t]*$'
    r'(?P<body>(?:\n {0,3}\|[^\n]*)*)', re.M)


def literal_codes(value):
    if isinstance(value, ast.Constant) and type(value.value) is int:
        return {value.value}
    if isinstance(value, ast.UnaryOp) and isinstance(value.operand, ast.Constant):
        code = value.operand.value
        if type(code) is int and isinstance(value.op, (ast.UAdd, ast.USub)):
            return {-code if isinstance(value.op, ast.USub) else code}
    if isinstance(value, ast.IfExp):
        return literal_codes(value.body) | literal_codes(value.orelse)
    return set()


def source_exit_codes(source, filename):
    codes = set()
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Return):
            codes.update(literal_codes(node.value))
        elif isinstance(node, ast.Call) and node.args:
            target = ast.unparse(node.func)
            if target == 'parser.exit' or (len(node.args) == 1 and target in ('sys.exit', 'SystemExit')):
                codes.update(literal_codes(node.args[0]))
    return codes


class GuideExitCodes(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.layout = self.work/'input.gds'
        self.layout.touch()
        self.app = self.work/'klayout'
        self.app.touch()
        self.report = self.work/'report'
        self.args = ['--layout', str(self.layout), '--report', str(self.report)]
        self.native_args = self.args + ['--klayout', str(self.app)]
        self.reference = self.work/'ref.json'
        self.reference.write_text('{"schema_version":1,"circuit":"TOP","expected_nets":[["A"]]}')
        self.output = self.work/'output.gds'
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))

    def opening_table(self, guide):
        # Keep source offsets and line boundaries when hiding Markdown blocks.
        visible = HIDDEN_MARKDOWN.sub(lambda block: re.sub(r'[^\n]', ' ', block[0]), guide)
        headings = ATX_HEADING.finditer(visible)
        boundary = next(headings, None)
        # A leading level-one heading is the page title.
        if boundary and boundary[1] == '#' and not visible[:boundary.start()].strip():
            boundary = next(headings, None)
        end = boundary.start() if boundary else len(visible)
        table = COMMAND_TABLE.search(visible, 0, end)
        if table is None:
            self.fail('Missing exit-code table header')
        return table

    def table_rows(self, guide=None):
        if guide is None:
            guide = GUIDE.read_text(encoding='utf-8')
        table = self.opening_table(guide)
        codes = [int(field) for field in table['codes'].split('|')]
        self.assertEqual(len(codes), len(set(codes)), 'Duplicate exit-code column')

        lines = iter(table['body'].removeprefix('\n').splitlines())
        delimiter = next(lines, '')
        self.assertRegex(delimiter, r'^ {0,3}\|(?:[ \t]*:?-+:?[ \t]*\|)+[ \t]*$')
        self.assertEqual(delimiter.count('|'), len(codes) + 2, 'Wrong exit-code delimiter width')

        rows = {}
        for line in lines:
            row = re.fullmatch(r' {0,3}\|[ \t]*`(zpdk45_\w+\.py)`[ \t]*\|(.*)\|[ \t]*', line)
            self.assertIsNotNone(row, f'Invalid exit-code table row {line!r}')
            name = row[1]
            self.assertNotIn(name, rows, f'Duplicate command row for {name}')
            meanings = [field.strip() for field in row[2].split('|')]
            self.assertEqual(len(meanings), len(codes), f'Wrong exit-code row width for {name}')
            rows[name] = {code: meaning for code, meaning in zip(codes, meanings, strict=True)
                          if meaning != '—'}
        return rows

    def assert_source_codes_documented(self, name, source, documented):
        collected = source_exit_codes(source, name)
        unexpected = collected - documented.keys()
        if unexpected:
            self.fail(f'{name}: undocumented exit codes {sorted(unexpected)}')
        return collected

    def assert_public_command_rows(self, rows):
        public = sorted(p.name for p in (ROOT/'tools').glob('zpdk45_*.py'))
        missing = sorted(set(public) - rows.keys())
        if missing:
            self.fail(f'Missing exit-code table rows for {", ".join(missing)}')
        self.assertEqual(list(rows), public)

    def test_table_matches_all_public_commands(self):
        rows = self.table_rows()
        self.assert_public_command_rows(rows)
        self.assertIn('](exit-codes.md)', (ROOT/'docs/guide/README.md').read_text())
        for command, (name, documented) in zip(COMMANDS, rows.items(), strict=True):
            with self.subTest(command=name):
                source = Path(command.__file__)
                self.assertEqual(name, source.name)
                collected = self.assert_source_codes_documented(name, source.read_text(), documented)

                # The static pass misses statuses computed or stored in a variable.
                # cases_fill covers computed 0 and 1 with passing and residual
                # density windows. cases_top covers 0, 1 and 2 from LVS.
                cases = getattr(self, 'cases_' + Path(name).stem.removeprefix('zpdk45_'))
                seen = set()
                for meaning, status in cases():
                    self.assertNotIn(status, seen)
                    self.assertIn(status, documented, f'Undocumented exit code {status}')
                    self.assertEqual(documented[status], meaning)
                    seen.add(status)
                unverified = documented.keys() - (collected | seen)
                self.assertEqual(unverified, set(), 'Documented exit codes missing from source and stubs')
                with self.assertRaises(SystemExit) as help_exit:
                    command.main(['--help'])
                self.assertEqual(help_exit.exception.code, 0)
                try:
                    status = command.main([])
                except SystemExit as exc:
                    status = exc.code
                self.assertEqual(status, 2)

    def test_table_reports_command_missing_when_its_row_is_outside_the_table(self):
        guide = GUIDE.read_text(encoding='utf-8')
        start, end = self.opening_table(guide).span()
        table = guide[start:end]
        without_last_row, _, row = table.rpartition('\n')
        prefix = guide[:start] + without_last_row
        suffix = guide[end:]
        copies = {
            'fenced example': f'{prefix}{suffix}\n```text\n{row}\n```\n',
            'after a blank line': f'{prefix}\n\n{row}{suffix}',
            'preceding HTML comment': f'<!--\n{table}\n-->\n\n{prefix}{suffix}',
        }
        for location, copy in copies.items():
            with self.subTest(location=location):
                rows = self.table_rows(copy)
                with self.assertRaisesRegex(AssertionError,
                                            r'^Missing exit-code table rows for zpdk45_top\.py$'):
                    self.assert_public_command_rows(rows)

    def test_table_ignores_a_preceding_fenced_copy_with_a_wrong_meaning(self):
        guide = GUIDE.read_text(encoding='utf-8')
        start, end = self.opening_table(guide).span()
        table = guide[start:end]
        example = table.replace('Invalid input or tool or report error', 'Wrong exit-2 meaning', 1)
        self.assertNotEqual(example, table)
        expected = self.table_rows(guide)
        rows = self.table_rows(f'```text\n{example}\n```\n\n{guide}')
        self.assert_public_command_rows(rows)
        self.assertEqual(rows, expected)

    def test_table_stops_at_the_next_atx_heading(self):
        guide = GUIDE.read_text(encoding='utf-8')
        start = self.opening_table(guide).start()
        copy = f'{guide[:start]}# Later section\n\n{guide[start:]}'
        with self.assertRaisesRegex(AssertionError, '^Missing exit-code table header$'):
            self.table_rows(copy)

    def test_source_collects_literal_codes_and_both_conditional_arms(self):
        source = ('def main(flag):\n'
                  '    if flag:\n'
                  '        sys.exit(3 if flag else -4)\n'
                  '    return 5 if flag else 6 if flag else +7\n'
                  'raise SystemExit(8 if flag else 9)\n'
                  'parser.exit(10, "reason")\n')
        self.assertEqual(source_exit_codes(source, 'example.py'), {3, -4, 5, 6, 7, 8, 9, 10})

    def test_source_rejects_undocumented_timeout_and_value_error_codes(self):
        rows = self.table_rows()
        timeout = '            except subprocess.TimeoutExpired as exc:\n'
        flow_error = '    except (CLIError,StageFailure,ValueError,OSError) as error:\n'
        mutations = (
            (zpdk45_pex, timeout,
             timeout + '                if exc.timeout is not None:\n                    return 3\n', 3),
            (zpdk45_flow, flow_error, '    except ValueError:\n        return 1\n' + flow_error, 1),
        )
        for command, original, replacement, code in mutations:
            path = Path(command.__file__)
            with self.subTest(command=path.name):
                source = path.read_text()
                self.assertEqual(source.count(original), 1)
                changed = source.replace(original, replacement, 1)
                message = re.escape(f'{path.name}: undocumented exit codes [{code}]')
                with self.assertRaisesRegex(AssertionError, rf'^{message}$'):
                    self.assert_source_codes_documented(path.name, changed, rows[path.name])

    @staticmethod
    def command_status(command, args, **kwargs):
        try:
            status = command.main(args, **kwargs)
        except SystemExit as exc:
            return exc.code
        return 0 if status is None else status

    def cases_assume(self):
        inventory = self.work/'inventory.json'
        spec = self.work/'spec.json'
        inventory.write_text('{"gain": []}')
        spec.write_text('{"nominal":{"x":1},"assumptions":{"x":[0.5,1.5]},"defaults":{}}')
        args = ['--inventory', str(inventory), str(spec), 'evaluate']
        def evaluate(argv, *, input, **kwargs):
            result = dict(metrics={'gain': json.loads(input)['x']}, inventory={'gain': []},
                          circuit_sha256='0' * 64)
            return CompletedProcess(argv, 0, json.dumps(result).encode())
        with patch.object(zpdk45_assume, 'guarded_run', side_effect=evaluate):
            yield 'Assumption audit passed', self.command_status(zpdk45_assume, args)
        spec.unlink()
        yield ('Invalid audit input, evaluator failure or an undeclared dominant default',
               self.command_status(zpdk45_assume, args))
        yield 'Invalid command arguments', self.command_status(zpdk45_assume, [])

    def cases_cli(self):
        receipt = self.work/'receipt.json'
        receipt.write_text(json.dumps(dict(
            schema_version=1, case_id='guide', domain='devices', verdict='PASS', summary='Guide case',
            metrics={}, limit_ids=[], levers=[], indistinguishable_candidates=[], next_best_probe=None,
            consumer_gate='ngspice simulation', negative_controls=[])))
        args = ['validate-receipt', str(receipt)]
        yield 'Budget, registry, receipt or bundle check passed', self.command_status(zpdk45_cli, args)
        bundle = self.work/'bundle'
        bundle.mkdir()
        (bundle/'verify.py').write_text('raise SystemExit(7)\n')
        yield ('Budget exceeded, registry mismatch or bundle refused',
               self.command_status(zpdk45_cli, ['verify-bundle', str(bundle)]))
        receipt.write_text('{}')
        yield 'Invalid command arguments or receipt', self.command_status(zpdk45_cli, args)
        receipt.unlink()
        yield 'Input missing or unreadable', self.command_status(zpdk45_cli, args)

    def cases_cosim(self):
        args = ['counterfactual', str(self.reference)]
        yield ('Simulation or comparison result written',
               self.command_status(zpdk45_cosim, args, counterfactual=lambda spec: spec))
        yield 'Invalid input or simulation error', self.command_status(zpdk45_cosim, args)

    def cases_f0_die(self):
        args = ['verify', '--receipt', str(self.work/'receipt')]
        with patch.object(zpdk45_f0_die, 'verify_receipt') as verify:
            yield 'Experiment receipt written or verified', self.command_status(zpdk45_f0_die, args)
            verify.assert_called_once_with(self.work/'receipt')
        yield ('Invalid input, simulation failure or invalid receipt',
               self.command_status(zpdk45_f0_die, args))

    def cases_mc(self):
        import numpy as np

        spec = self.work/'mc.json'
        parameters = dict(correlation_length=1e-6, families={
            name: dict(avt=0, amu=0, spatial_vt=0, spatial_mu=0) for name in zpdk45_mc.FAMILIES})
        spec.write_text(json.dumps(dict(terminals=[], devices=[], corner='tt', seed=1,
                                        parameters=parameters)))
        with patch.object(zpdk45_mc, 'run', return_value=np.zeros((4, 7))):
            yield 'Monte Carlo samples written', self.command_status(zpdk45_mc, [str(spec)])
        yield 'Invalid input or simulation error', self.command_status(zpdk45_mc, [str(self.reference)])

    def cases_pdn_synth(self):
        spec = self.work/'budget.json'
        spec.write_text(json.dumps(dict(die=dict(width_um=100, height_um=100), domains={
            port: dict(I_max_ma=5, ir_max_mv=5) for port in zpdk45_pdn_synth.PORTS})))
        args = ['synthesize', str(spec)]
        yield 'Supply network sized or verified', self.command_status(zpdk45_pdn_synth, args)
        spec.write_text('{}')
        yield 'Invalid current budget, network report or output', self.command_status(zpdk45_pdn_synth, args)
        yield 'Invalid command arguments', self.command_status(zpdk45_pdn_synth, [])

    def cases_drc(self):
        import klayout.db as db

        layout = db.Layout()
        layout.dbu = 0.0005
        layout.create_cell('TOP')
        layout.write(str(self.layout))

        def invoke(argv, timeout=300, *, stream_rule=None):
            if '-v' in argv:
                return CompletedProcess(argv, 0, VERSION, '')
            self.report.touch()

        with (patch.object(zpdk45_drc, 'invoke', side_effect=invoke),
              patch.object(zpdk45_drc, 'report_complete'),
              patch.object(zpdk45_drc, 'report_counts') as counts):
            counts.return_value = Counter({'PRJ.DENSITY.1': 2}), {'PRJ.DENSITY.1'}
            yield 'No violations, possibly with density warnings', zpdk45_drc.main(self.native_args)
            counts.return_value = Counter({'METAL1.1': 1}), set()
            yield 'Rule violations', zpdk45_drc.main(self.native_args)
            counts.side_effect = zpdk45_drc.CLIError('Invalid DRC report structure')
            yield 'Invalid input or tool or report error', zpdk45_drc.main(self.native_args)

    def cases_fill(self):
        import klayout.db as db

        args = self.args + ['--output', str(self.output), '--layers', 'metal1']
        layout = db.Layout()
        layout.dbu = 0.0005
        shapes = layout.create_cell('TOP').shapes
        boundary = shapes(layout.layer(239, 0))
        metal = shapes(layout.layer(11, 0))
        zero_height = db.Box(4000, -20000, 30000, -20000)
        boundary.insert(db.Box(0, 0, 40000, 40000))
        boundary.insert(zero_height)
        metal.insert(db.Box(0, 0, 6000, 6000))
        layout.write(str(self.layout))
        yield 'All selected density windows meet the limits', zpdk45_fill.main(args)
        self.assertEqual(json.loads(self.report.read_text())['region_nm'], [0.0, 0.0, 20000.0, 20000.0])
        drc_args = ['--layout', str(self.output), '--report', str(self.work/'fill-drc.lyrdb')]
        self.assertEqual(zpdk45_drc.main(drc_args), 0)
        self.assertIn('PRJ.DENSITY.1: 9 (warning)', self.stdout.getvalue().splitlines())  # Nine empty metals.
        self.assertNotIn('PRJ.DENSITY.2:', self.stdout.getvalue())

        def produce(argv, **kwargs):
            job = json.loads(Path(argv[-1]).read_text())
            Path(job['output']).touch()
            Path(job['report']).write_text(json.dumps({'layers': [
                {'layer': 'metal1', 'fill_shapes': 1,
                 'after': [{'fraction': 0.0, 'below_minimum': True, 'above_maximum': False}]}
            ]}))
            return CompletedProcess(argv, 0, b'', b'')

        with patch.object(zpdk45_fill.subprocess, 'run', side_effect=produce):
            yield 'Output written with density windows still outside the limits', zpdk45_fill.main(args)
            self.assertTrue(self.output.is_file() and self.report.is_file())
        self.assertEqual(zpdk45_fill.main([*args, 'poly']), 2)
        metal.insert(zero_height)
        layout.write(str(self.layout))
        yield 'Input refused or resource or tool failure', zpdk45_fill.main(args)
        self.assertIn('ZERO_AREA', self.stderr.getvalue())

    def cases_flow(self):
        args = ['--top', 'TOP', '--verilog', 'design.v', '--sdc', 'timing.sdc',
                '--out', str(self.work/'flow')]
        with patch.object(zpdk45_flow, 'run') as run:
            yield 'All stages completed. Post-route slack can be negative', zpdk45_flow.main(args)
            run.side_effect = zpdk45_flow.StageFailure('Routing failed')
            yield 'Invalid input or flow failure', zpdk45_flow.main(args)

    def test_flow_timing_example_shows_both_modes_at_all_corners(self):
        guide = GUIDE.read_text(encoding='utf-8')
        commands = [script for label, script in BLOCK.findall(guide)
                    if label == 'counter-timing-summary']
        self.assertEqual(len(commands), 1)
        command, = commands

        timings = {
            'tt': (('1.200', '0.000'), ('0.090', '0.000')),
            'ss': (('-3.187', '-12.730'), ('0.120', '0.000')),
            'ff': (('1.550', '0.000'), ('-0.020', '-0.045')),
        }
        counter = Path('build/counter4')
        (self.work/counter).mkdir(parents=True)
        expected = []
        for corner, readings in timings.items():
            report = counter/f'timing-{corner}.log'
            lines = []
            for mode, (slack, tns) in zip(('max', 'min'), readings, strict=True):
                summary = [f'SUMMARY {mode}', f'worst slack {mode} {slack}', f'tns {mode} {tns}']
                expected.extend(f'{report}:{line}' for line in summary)
                lines.extend([*summary, 'Startpoint: clk', 'Endpoint: q[0]'])
            (self.work/report).write_text('\n'.join([*lines, 'TIMING_COMPLETE']) + '\n', encoding='utf-8')

        def assert_summaries(script):
            result = run_shell(['sh', '-c', script], cwd=self.work, capture_output=True,
                               text=True, check=True, timeout=10)
            self.assertCountEqual(result.stdout.splitlines(), expected)

        assert_summaries(command)
        slow_report = str(counter/'timing-ss.log')
        self.assertEqual(command.count(slow_report), 1)
        with self.assertRaises(AssertionError) as missing:
            assert_summaries(command.replace(slow_report, '', 1))
        self.assertIn(f'{slow_report}:SUMMARY max', str(missing.exception))
        self.assertIn(f'{slow_report}:SUMMARY min', str(missing.exception))

    def cases_lvs(self):
        args = self.native_args + ['--reference', str(self.reference)]
        result = 'MATCH'

        def invoke(stage, argv, timeout=300):
            if '-v' in argv:
                return CompletedProcess(argv, 0, VERSION, '')
            self.report.write_text('report')
            tokens = f'ZPDK45_LVS_COMPARE {result}\nZPDK45_LVS_PORTS COMPLETE\nZPDK45_LVS_{result}\n'
            return CompletedProcess(argv, 0, tokens, '')

        with (patch.object(zpdk45_lvs, 'lvs_invoke', side_effect=invoke),
              patch.object(zpdk45_lvs, 'prepare_reference')):
            yield 'Layout matches the reference', zpdk45_lvs.main(args)
            result = 'MISMATCH'
            yield 'Comparison found a mismatch', zpdk45_lvs.main(args)
            result = 'INVALID'
            yield 'Invalid input or tool error', zpdk45_lvs.main(args)

    def cases_pex(self):
        args = ['--layout', str(self.layout), '--design', str(ROOT/'examples/analog/design/inv.json'),
                '--output', str(self.work/'extracted.spice'), '--klayout', str(self.app)]

        def extract(argv, **kwargs):
            if '-v' in argv:
                return CompletedProcess(argv, 0, VERSION, '')
            job = json.loads(Path(argv[-1].removeprefix('request=')).read_text())
            Path(job['output']).write_text('* extracted\n')
            return CompletedProcess(argv, 0, '', '')

        with patch.object(zpdk45_pex.subprocess, 'run', side_effect=extract):
            yield 'Extracted SPICE written', zpdk45_pex.main(args)
            yield 'Input refused or tool or output error', zpdk45_pex.main([*args, '--section-limit', '0'])

    def cases_top(self):
        self.reference.write_text('.subckt TOP VDD VSS\n.ends TOP\n')
        (self.work/'placement.json').write_text('{"placements": []}')
        args = ['chip.json', '--out', str(self.work)]
        with (patch.object(zpdk45_top, 'assemble', return_value='TOP'),
              patch.object(zpdk45_lvs, 'run_mixed', return_value=0) as lvs):
            self.assertEqual(zpdk45_top.main(args), 0)
            args += ['--reference', str(self.reference)]
            yield 'Assembly completed and any requested LVS passed', zpdk45_top.main(args)
            lvs.return_value = 1
            yield 'Requested LVS or supply pad counts did not match', zpdk45_top.main(args)
            lvs.return_value = 2
            yield 'Invalid input or assembly or LVS error', zpdk45_top.main(args)

    def test_top_reference_uses_relocated_kit_for_all_checks(self):
        kit = self.work/'installations'/'custom_pdk'
        inventory = kit/netlist_ref.SELECTOR_INVENTORY_PATH
        inventory.parent.mkdir(parents=True)
        inventory.write_text('{"models.lib":["tt"]}')
        for directory in ('tech', 'devices'):
            (kit/directory).symlink_to(ROOT/directory, target_is_directory=True)
        default = self.work/'build/pdk'/netlist_ref.SELECTOR_INVENTORY_PATH
        reference = ('.subckt TOP D G S B\nM1 D G S B nfet_core W=1u L=1u\n'
                     '.lib models.lib tt\n.ends TOP\n')
        self.reference = self.work/'ref.cdl'
        self.reference.write_text(reference)
        (self.work/'top.gds').touch()
        (self.work/'placement.json').write_text('{"pads": []}')
        args = ['chip.json', '--out', str(self.work), '--pdk', os.path.relpath(kit),
                '--reference', str(self.reference)]
        ambient = {'PDK_ROOT': str(self.work), 'PDK': 'ambient-kit'}

        def compare(*args, **kwargs):
            self.assertEqual({key: os.environ[key] for key in ambient}, ambient)
            self.assertEqual(kwargs['kit'], kit)
            return 0

        with (patch.dict(os.environ, ambient), patch.object(zpdk45_top, 'ROOT', self.work),
              patch.object(netlist_ref, 'SELECTOR_INVENTORY', default),
              patch.object(zpdk45_top, 'assemble', return_value='TOP') as assemble,
              patch.object(zpdk45_lvs, 'run_mixed', wraps=zpdk45_lvs.run_mixed) as mixed,
              patch.object(zpdk45_lvs, 'lvs_invoke') as normalize,
              patch.object(zpdk45_lvs, 'run', side_effect=compare),
              redirect_stderr(io.StringIO()) as errors):
            self.assertFalse((self.work/'build/pdk').exists())
            self.assertEqual(zpdk45_top.main(args), 0, errors.getvalue())
            self.assertEqual(assemble.call_args.args[2], kit)
            self.assertEqual(mixed.call_args.kwargs['kit'], kit)
            self.assertIn('Ignored external card: .lib', errors.getvalue())
            self.assertEqual(list(zpdk45_top.supply_pad_mismatches([], reference, 'TOP', kit=kit)), [])
            self.assertEqual({key: os.environ[key] for key in ambient}, ambient)

            del os.environ['PDK']
            normalize.side_effect = RuntimeError('normalization failed')
            self.assertEqual(zpdk45_top.main(args), 2)
            self.assertIn('normalization failed', errors.getvalue())
            self.assertEqual(os.environ['PDK_ROOT'], ambient['PDK_ROOT'])
            self.assertNotIn('PDK', os.environ)

            self.reference.write_text(reference.replace('.lib models.lib tt', '.lib models.lib ff'))
            assemble.reset_mock()
            mixed.reset_mock()
            self.assertEqual(zpdk45_top.main(args), 2)
            self.assertIn('UNSUPPORTED_LIBRARY_SELECTOR', errors.getvalue())
            assemble.assert_not_called()
            mixed.assert_not_called()

    def test_fill_layout_rejects_duplicate_fields_at_each_depth(self):
        for raw in ('{"layer":"metal1","layer":"metal2"}',
                    '{"rects":[{"nested":[{"layer":1,"layer":2}]},{}]}',
                    '[{"layer":1,"layer":2}]'):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "layout: repeated field 'layer'"):
                fill_report._decode_layout(raw)
        self.assertEqual(fill_report._decode_layout('[{"layer":1},{"layer":2}]'),
                         [{'layer': 1}, {'layer': 2}])

    def test_fill_rules_reject_duplicate_and_nonfinite_fields(self):
        rules = self.work/'rules.json'
        grid = '{"id":"GRID.1","kind":"grid","unit":"pm","layers":[],"value":1}'
        rules.write_text(f'{{"rules":[{grid}]}}')
        self.assertEqual(FillEngine(rules).grid_pm, 1)
        self.reference.write_text('{"layer":"metal1","rects":[],"die":[0,0,100,100]}')
        duplicate_grid = grid.replace('"value":1', '"value":2,"value":1')
        for raw, diagnostic in (
                (f'{{"rules":[],"rules":[{grid}]}}', "duplicate key 'rules'"),
                (f'{{"rules":[{duplicate_grid}]}}', "duplicate key 'value'"),
                (f'{{"rules":[{grid}],"extra":NaN}}', 'non-standard constant NaN'),
                (f'{{"rules":[{grid}],"extra":Infinity}}', 'non-standard constant Infinity')):
            with self.subTest(raw=raw):
                rules.write_text(raw)
                with self.assertRaisesRegex(ValueError, f'rules: invalid JSON .*{diagnostic}'):
                    FillEngine(rules)
                self.assertEqual(self.command_status(fill_report, [str(self.reference), '--rules', str(rules)]), 2)

    def test_fill_keepouts_reject_duplicate_and_nonfinite_fields_before_runner(self):
        keepouts = self.work/'keepouts.json'
        args = ['--layout', str(self.layout), '--output', str(self.output),
                '--report', str(self.report), '--layers', 'metal1', '--keepouts', str(keepouts)]
        with patch.object(zpdk45_fill, 'run_tool') as runner:
            for raw, diagnostic in (('[{"nested":{"x":1,"x":2}}]', "duplicate key 'x'"),
                                    ('[[0,0,NaN,1]]', 'non-standard constant NaN'),
                                    ('[[0,0,Infinity,1]]', 'non-standard constant Infinity')):
                with self.subTest(raw=raw):
                    keepouts.write_text(raw)
                    with self.assertRaisesRegex(ValueError, f'keepouts: invalid JSON .*{diagnostic}'):
                        zpdk45_fill.run(self.layout, self.output, self.report, ['metal1'], keepouts=keepouts)
                    self.assertEqual(zpdk45_fill.main(args), 2)
            runner.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertFalse(self.report.exists())

    def test_top_reference_checks_ring_supply_bindings(self):
        definitions = '.subckt IO_VDD VSS VDD\n.ends\n.subckt IO_VSS VSS VDD\n.ends\n'
        calls = 'Xpower VSS VDD IO_VDD\nXground VSS VDD IO_VSS\n'
        top = '.subckt TOP VSS VDD\n{}.ends\n'
        reference = definitions + top.format(calls)
        nested = (definitions + '.subckt SUPPLY LOW HIGH\n'
                  + calls.replace(' VSS VDD ', ' LOW HIGH ') + '.ends\n'
                  + top.format('Xbank VSS VDD SUPPLY\n'))
        pads = [dict(cell='IO_VDD', port='VDD'), dict(cell='IO_VSS', port='VSS')]
        (self.work/'placement.json').write_text(json.dumps({'pads': pads}))
        marker = self.work/'tech/kit.json'
        marker.parent.mkdir()
        args = ['chip.json', '--out', str(self.work), '--pdk', str(self.work), '--reference', str(self.reference)]
        short = reference.replace('Xpower VSS VDD', 'Xpower VSS VSS')
        with (patch.object(zpdk45_top, 'assemble', return_value='TOP'),
              patch.object(zpdk45_lvs, 'run_mixed', return_value=0),
              patch.dict('os.environ', PDK_ROOT=str(self.work.parent), PDK=self.work.name)):
            for label, text, status, diagnostic in (
                ('legacy short', short, 0, ''),
                ('flat', reference, 0, ''),
                ('nested', nested, 0, ''),
                ('short', short, 1, 'IO_VDD on VSS, VSS'),
                ('swapped', reference.replace('Xground VSS VDD', 'Xground VDD VSS'), 1, 'IO_VSS on VDD, VSS'),
                ('private', nested.replace('Xpower LOW HIGH', 'Xpower LOW VDD'), 1, 'IO_VDD on VSS, Xbank/VDD'),
                ('missing pin', reference.replace('IO_VDD VSS VDD', 'IO_VDD VSS'), 2, 'IO_VDD: expected reference pins'),
                ('swapped pins', reference.replace('IO_VSS VSS VDD', 'IO_VSS VDD VSS'), 2, 'IO_VSS: expected reference pins'),
            ):
                with self.subTest(label=label), redirect_stderr(io.StringIO()) as errors:
                    marker.write_text(json.dumps({'version': '5.0' if label == 'legacy short' else '5.5'}))
                    self.reference.write_text(text)
                    self.assertEqual(zpdk45_top.main(args), status)
                    self.assertEqual(bool(errors.getvalue()), bool(diagnostic))
                    self.assertIn(diagnostic, errors.getvalue())
                    mismatches = zpdk45_top.supply_pad_mismatches(pads, text, 'TOP')
                    if status == 2:
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            list(mismatches)
                    else:
                        self.assertEqual(list(mismatches), errors.getvalue().splitlines())
