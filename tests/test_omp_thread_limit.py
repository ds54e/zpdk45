# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check simulator thread caps and preserve the sealed Liberty inputs."""
import ast
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from checks.common import ROOT, guarded_spice_command, single_thread_env
from checks.mixed import check as mixed, execution
from generators.digital.power import inventory, record
from generators.klayout.manifest import executable

THREADS = dict(OMP_NUM_THREADS='1', OMP_THREAD_LIMIT='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')

HASH_FROZEN_EXEMPTIONS = {
    # record.binding() hashes the power bench bytes directly.
    'generators/digital/power/bench.py',
    # The final timing receipt hashed by record.binding() verifies these source bytes.
    'generators/digital/liberty/run.py',
    # checks/pex/complete_record.py:34 pins these bytes in generators/pex/complete_qualification.json.gz.
    'checks/pex/complete_cost.py',
}

# These callbacks accept ngspice argv and select the environment themselves.
SIMULATE_DELEGATES = {('checks/sram/pilot/check.py', 'simulate'), ('generators/sram/timing/power.py', 'simulate'),
                      ('generators/sram/timing/sweep.py', 'simulate'),
                      ('checks/digital/paths/spice.py', 'self.native')}

LAUNCH_APIS = {'run', 'Popen', 'call', 'check_call',
               'check_output', 'guarded_run', 'guarded_command', 'guarded_spice_command', 'command', 'timed_run',
               'timed_command', 'run_process', 'child_process', 'cpu_process', 'simulate', 'native', 'invoke'}
FIT_SIMULATOR_MODULES = {'models.fit.thkox', 'models.fit.thkox.ac13', 'models.fit.thkox.ac13.replay'}


def strings(node):
    return {part.value for part in ast.walk(node) if isinstance(part, ast.Constant) and isinstance(part.value, str)}


def command_arguments(first, second):
    if isinstance(first, (ast.List, ast.Tuple)) and first.elts:
        program, *args = first.elts
    elif isinstance(second, (ast.List, ast.Tuple)):
        program, args = first, second.elts  # Native.invoke(tool, args, ...)
    else:
        return None
    flags = {arg.value for arg in args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)}
    if flags & {'--version', '-v'}:
        return None
    if any(Path(value).name == 'ngspice' for value in strings(program)):
        return args
    if '-m' in flags and flags & FIT_SIMULATOR_MODULES:
        return args
    # Some launchers receive the binary as a parameter. Recognize their
    # batch argv too. KLayout's batch mode uses -r for its script.
    if '-b' in flags and '-r' not in flags:
        return args
    return None


def pinned_env(node):
    if isinstance(node, ast.Call) and ast.unparse(node.func) == 'single_thread_env':
        limit = next((kw.value for kw in node.keywords if kw.arg == 'omp_thread_limit'), ast.Constant(1))
        return isinstance(limit, ast.Constant) and limit.value in (1, '1')
    if isinstance(node, ast.Dict):
        entries = [(key.value, value) for key, value in zip(node.keys, node.values) if isinstance(key, ast.Constant)]
    elif isinstance(node, ast.Call) and ast.unparse(node.func) == 'dict':
        entries = [(kw.arg, kw.value) for kw in node.keywords]
    else:
        return False
    return any(key == 'OMP_THREAD_LIMIT' and isinstance(value, ast.Constant) and value.value == '1'
               for key, value in entries)


def uncapped_launchers(path, source):
    tree = ast.parse(source, filename=path)
    nodes = list(ast.walk(tree))
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}

    def scope(node):
        while node is not tree and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            node = parents[node]
        return node

    definitions = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    definitions.setdefault((scope(node), target.id), []).append(node)

    def resolve(node, call):
        if isinstance(node, ast.Name):
            local = scope(call)
            while True:
                previous = [d for d in definitions.get((local, node.id), ()) if d.lineno < call.lineno]
                if previous:
                    definition = max(previous, key=lambda d: d.lineno)
                    return resolve(definition.value, definition)
                if local is tree:
                    break
                local = scope(parents[local])
        return node

    missing = []
    for call in nodes:
        if not isinstance(call, ast.Call) or not call.args:
            continue
        method = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, 'id', None)
        if method not in LAUNCH_APIS:
            continue
        name = ast.unparse(call.func)
        first = resolve(call.args[0], call)
        second = resolve(call.args[1], call) if len(call.args) > 1 else None
        arguments = command_arguments(first, second)
        # The installed post-simulation recipe is read from Markdown. The
        # live-fit adapter receives argv from the historic fitter.
        recipe = path == 'checks/pex/post_sim/check.py' and {'sh', '-c'} <= strings(first)
        live_fit = path == 'checks/models/live_spice.py' and name == 'run_process'
        if arguments is None and not (recipe or live_fit):
            continue
        if path in HASH_FROZEN_EXEMPTIONS or (path, name) in SIMULATE_DELEGATES or name == 'guarded_spice_command':
            continue
        if name in ('native.invoke', 'self.invoke') and isinstance(first, ast.Constant) and first.value == 'ngspice':
            continue  # Native.invoke selects the child environment.
        if live_fit:
            continue  # Check the adapter with the real fitter entry point below.
        # cpu_process passes env positionally. The other launch APIs pass it
        # as env, or merge extra_env into their own environment.
        env = next((kw.value for kw in call.keywords if kw.arg in ('env', 'extra_env')), None)
        if name == 'cpu_process' and len(call.args) == 4:
            env = call.args[3]
        if not pinned_env(resolve(env, call)):
            missing.append(f'{path}:{call.lineno}')
    return sorted(set(missing))


class ThreadLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT/'build').mkdir(exist_ok=True)

    def assert_capped(self, env):
        self.assertEqual({name: env.get(name) for name in THREADS}, THREADS)

    def test_environment_pins_threads_and_preserves_input(self):
        base = dict(OMP_NUM_THREADS='3', OPENBLAS_NUM_THREADS='4', MKL_NUM_THREADS='5', HOME='bench-home')
        extra = dict(TMPDIR='bench-tmp', LC_ALL='C')
        env = single_thread_env(base, extra=extra)
        self.assert_capped(env)
        self.assertEqual({key: env[key] for key in ('HOME', 'TMPDIR', 'LC_ALL')}, dict(HOME='bench-home', **extra))
        self.assertEqual(base, dict(OMP_NUM_THREADS='3', OPENBLAS_NUM_THREADS='4', MKL_NUM_THREADS='5',
                                    HOME='bench-home'))
        self.assertEqual(extra, dict(TMPDIR='bench-tmp', LC_ALL='C'))

    def test_tighter_inherited_limit_and_explicit_opt_out(self):
        base = {'OMP_THREAD_LIMIT': '1'}
        self.assert_capped(single_thread_env(base, omp_thread_limit=2))
        self.assert_capped(single_thread_env({'OMP_THREAD_LIMIT': '2'}))
        self.assertEqual(single_thread_env({'OMP_THREAD_LIMIT': '2'}, omp_thread_limit=None)['OMP_THREAD_LIMIT'], '2')
        self.assertNotIn('OMP_THREAD_LIMIT', single_thread_env({}, omp_thread_limit=None))

    def test_invalid_thread_limits(self):
        for inherited in (None, '', 'abc', '0', '-1'):
            with self.subTest(inherited=inherited):
                base = {} if inherited is None else {'OMP_THREAD_LIMIT': inherited}
                self.assert_capped(single_thread_env(base))
        for requested in (0, -1):
            with self.subTest(requested=requested), self.assertRaisesRegex(ValueError, 'must be positive'):
                single_thread_env({}, omp_thread_limit=requested)

    def test_mixed_default_reaches_child(self):
        for parent in ({}, {'OMP_THREAD_LIMIT': '8'}):
            with self.subTest(parent=parent), TemporaryDirectory(dir=ROOT/'build') as folder, \
                    patch.dict(os.environ, parent, clear=True), patch.object(mixed, 'child_process') as launch:
                work = Path(folder)
                child = launch.return_value.__enter__.return_value
                child.wait.return_value = SimpleNamespace(ru_maxrss=1), False
                child.returncode = 0
                mixed.simulate(['ngspice', '-b', 'test.cir'], work, work/'spice.log')
                self.assert_capped(launch.call_args.kwargs['env'])

    def test_sram_clock_grid_caps_simulator_and_restores_environment(self):
        from checks.liberty import sram_clock_grid

        def constructor(*args):
            self.assertEqual(os.environ.get('OMP_THREAD_LIMIT'), '1')
            return simulator

        def timing(*args, **kwargs):
            self.assertEqual(os.environ.get('OMP_THREAD_LIMIT'), '1')
            return {'delay': 1e-10, 'transition': 1e-10}

        def measure(*args):
            self.assertEqual(os.environ.get('OMP_THREAD_LIMIT'), '1')
            return []  # Stop collection at the grid completeness check.

        for parent in ({}, {'OMP_THREAD_LIMIT': '8'}):
            with self.subTest(parent=parent), TemporaryDirectory(dir=ROOT/'build') as folder, \
                    patch.dict(os.environ, parent, clear=True), \
                    patch.object(sram_clock_grid, 'read_clock_pins'), \
                    patch.object(sram_clock_grid, 'design_load_ff', return_value=26), \
                    patch.object(sram_clock_grid, 'job_budget', return_value=2), \
                    patch.object(sram_clock_grid, 'executable', return_value='ngspice'), \
                    patch.object(sram_clock_grid, 'Simulator', side_effect=constructor) as launch:
                simulator = Mock(timing=Mock(side_effect=timing), measure=Mock(side_effect=measure))
                with self.assertRaisesRegex(ValueError, 'timing grid is incomplete'):
                    sram_clock_grid.collect(Path(folder), 4)
                launch.assert_called_once()
                self.assertGreater(simulator.timing.call_count, 0)
                self.assertGreater(simulator.measure.call_count, 0)
                self.assertEqual(dict(os.environ), parent)

    def test_power_check_caps_frozen_bench_and_restores_on_error(self):
        from checks.liberty.power import check as power
        original = {'OMP_THREAD_LIMIT': '8', 'OMP_NUM_THREADS': '1'}
        env = original.copy()

        def run(*args):
            self.assertEqual(power.bench.ENV['OMP_THREAD_LIMIT'], '1')
            raise RuntimeError('power campaign failed')

        with (patch.object(power.bench, 'ENV', env),
              patch.object(power.subprocess, 'check_output', return_value='3.1.0'),
              patch.object(power.run, 'run', side_effect=run)):
            with self.assertRaisesRegex(RuntimeError, 'power campaign failed'):
                power.power_check(ROOT/'build')
        self.assertEqual(env, original)

    def test_frozen_sources_keep_power_binding(self):
        # Use fixed simulator bytes so the baseline binding is independent of the local build.
        binary = Mock(spec=Path)
        binary.read_bytes.return_value = b'ngspice fixture'
        expected = {
            (5, 5): 'e4cb51d5532a2e64c4f2e4bc40e1da6f3da4e0741456d7f3f541b5d7f2ab2aa8',
            (6, 0): '70ea0436db673300900dd951be4c34cb8a040f97a32d1657d02a48becd468348',
        }
        for version, digest in expected.items():
            with self.subTest(version=version), patch.object(record, 'kit_version', return_value=version):
                actual = record.binding(ROOT/'liberty', binary, inventory.plan())
                self.assertEqual(record.identity(actual), digest)

    def test_all_unexempt_simulator_launchers_have_a_cap(self):
        files = sorted(path for directory in ('checks', 'generators') for path in (ROOT/directory).rglob('*.py'))
        missing = [line for path in files
                   for line in uncapped_launchers(path.relative_to(ROOT).as_posix(), path.read_text())]
        self.assertEqual(missing, [])

    def test_static_guard_rejects_an_uncapped_launcher(self):
        source = """import subprocess
argv = [executable('ngspice'), '-b', 'fixture.cir']
subprocess.run(argv, env={'OMP_NUM_THREADS': '1'})
subprocess.run(['ngspice', '-b', 'fixture.cir'], env={'OMP_THREAD_LIMIT': '2'})
subprocess.run(['ngspice', '--version'])
subprocess.run(['ngspice', '-b', 'fixture.cir'], env=single_thread_env())
"""
        self.assertEqual(uncapped_launchers('checks/synthetic.py', source),
                         ['checks/synthetic.py:3', 'checks/synthetic.py:4'])

    def test_parallel_tool_jobs_keep_their_thread_count(self):
        for name in ('checks/digital/librelane/check.py', 'checks/digital/tools/check.py',
                     'generators/digital/flow/run.py'):
            with self.subTest(name=name):
                tree = ast.parse((ROOT/name).read_text())
                thread_counts = [ast.unparse(value) for node in ast.walk(tree) if isinstance(node, ast.Dict)
                                 for key, value in zip(node.keys, node.values)
                                 if isinstance(key, ast.Constant) and key.value == 'OMP_NUM_THREADS']
                expected = 'str(jobs)' if name.startswith('generators/') else 'str(job_budget())'
                self.assertEqual(thread_counts, [expected])
                self.assertTrue({'OMP_THREAD_LIMIT', 'single_thread_env'}.isdisjoint(
                    strings(tree) | {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}))

    def test_named_timed_launch_caps_ngspice_only(self):
        with patch.dict(os.environ, {'OMP_THREAD_LIMIT': '8'}), \
                patch.object(execution, 'invocation'), patch.object(execution, 'run_process') as launch:
            for tool in ('ngspice', 'klayout'):
                execution.timed_run([tool, '-b', 'bench.cir'], 'test.log', mode='test', timeout=1, tool=tool)
                if tool == 'ngspice':
                    self.assert_capped(launch.call_args.kwargs['env'])
                else:
                    self.assertNotIn('env', launch.call_args.kwargs)

    def test_guarded_spice_caps_and_validates_before_accepting_outputs(self):
        from env import check_tools
        with TemporaryDirectory(dir=ROOT/'build') as folder, patch.object(check_tools, 'guarded_run') as launch:
            log = Path(folder)/'spice.log'
            wave = Path(folder)/'wave.dat'
            validate = Mock()
            argv = ['ngspice', '-b', 'test.cir']
            guarded_spice_command(argv, log, timeout=5, validate=validate, fresh=(wave,))
            options = launch.call_args.kwargs
            self.assert_capped(options['env'])
            self.assertEqual(options['env']['QT_QPA_PLATFORM'], 'offscreen')
            self.assertEqual(options['fresh'], (wave,))
            result = subprocess.CompletedProcess(argv, 0, stdout='out', stderr='err')
            options['validate'](result)
            self.assertEqual(log.read_text(), 'out\nerr')
            validate.assert_called_once_with(result)

    def test_native_wrappers_cap_ngspice_only(self):
        from checks.digital.paths import compare
        from checks.schematic import check as schematic
        with TemporaryDirectory(dir=ROOT/'build') as folder, patch.dict(os.environ, {'OMP_THREAD_LIMIT': '8'}):
            work = Path(folder)
            native = schematic.Native.__new__(schematic.Native)
            native.env = dict(os.environ, HOME=folder)
            native.executables = {'ngspice': 'ngspice', 'xschem': 'xschem'}
            path_command = compare.NativeCommands(work)
            for tool in native.executables:
                with self.subTest(tool=tool), patch.object(schematic, 'guarded_run') as invoke, \
                        patch.object(compare, 'guarded_run') as launch:
                    result = subprocess.CompletedProcess([tool], 0, stdout='', stderr='')
                    invoke.return_value = launch.return_value = result
                    native.invoke(tool, ['-b', 'test.cir'], work, 'native')
                    path_command([tool, '-b', 'test.cir'], work, work/'paths.log')
                    for child in (invoke, launch):
                        env = child.call_args.kwargs['env']
                        if tool == 'ngspice':
                            self.assert_capped(env)
                        else:
                            self.assertEqual(env['OMP_THREAD_LIMIT'], '8')

    def test_shell_blocks_cap_ngspice_only(self):
        from checks.guide.check import shell_blocks
        with TemporaryDirectory(dir=ROOT/'build') as folder:
            work = Path(folder)
            bin_dir = work/'bin'
            bin_dir.mkdir()
            for name in ('ngspice', 'other-tool'):
                stub = bin_dir/name
                stub.write_text('#!/bin/sh\nprintf "%s\\n" "${OMP_THREAD_LIMIT-unset}"\n')
                stub.chmod(0o755)
            shell_blocks([('probe', 'ngspice -b test.cir\nother-tool\n')], work, work/'logs', work,
                         time.monotonic()+10)
            self.assertEqual((work/'logs/probe.log').read_text().splitlines(), ['1', 'unset'])

    def test_live_fit_adapter_caps_ngspice(self):
        from checks.models import live_spice
        with TemporaryDirectory(dir=ROOT/'build') as folder, patch.dict(os.environ, {'OMP_THREAD_LIMIT': '8'}), \
                patch.object(live_spice, 'run_process') as launch:
            work = Path(folder)
            launch.return_value = subprocess.CompletedProcess(['ngspice'], 0, stdout='', stderr='')
            simulator = live_spice.LiveSimulator(execution_log=work/'executions.jsonl', scratch=work)
            simulator.execute('test deck')
            self.assert_capped(launch.call_args.kwargs['env'])

    def test_pinned_ngspice_waveform_is_bit_exact(self):
        if os.environ.get('ZPDK45_TEST_MODE') == 'fast':
            self.skipTest('The live waveform comparison requires the pinned ngspice tool')
        binary = executable('ngspice')
        banner = subprocess.run([binary, '--version'], check=True, capture_output=True, text=True, timeout=5)
        self.assertRegex(banner.stdout, re.compile(r'\bngspice-44\.2(?![\w.])'))
        library = ROOT/'models/lib/zpdk45_mc.lib'
        deck = f"""Loaded CMOS inverter
.lib "{library}" tt
VDD vdd 0 1
VIN in 0 PULSE(0 1 50p 20p 20p 300p 700p)
Xn out in 0 0 nfet_core_x w=240n l=100n nf=1 m=1
Xp out in vdd vdd pfet_core_x w=480n l=100n nf=1 m=1
Cload out 0 5f
.control
set wr_singlescale
set numdgt=17
tran 1p 1n 0 1p
wrdata waveform.dat v(out)
quit
.endc
.end
"""
        hashes = []
        with TemporaryDirectory(dir=ROOT/'build') as folder:
            work = Path(folder)
            (work/'test.cir').write_text(deck)
            uncapped = single_thread_env(extra={'HOME': folder, 'TMPDIR': folder, 'LC_ALL': 'C'})
            del uncapped['OMP_THREAD_LIMIT']
            for env in (uncapped, single_thread_env(uncapped)):
                result = subprocess.run([binary, '-n', '-Dno_spinit', '-b', 'test.cir'], cwd=work, env=env,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                path = work/'waveform.dat'
                raw = path.read_bytes()
                path.unlink()
                output = [float(line.split()[1]) for line in raw.splitlines()]
                self.assertGreater(len(output), 100)
                self.assertLess(min(output), 0.1)
                self.assertGreater(max(output), 0.9)
                hashes.append(sha256(raw).hexdigest())
        self.assertEqual(*hashes)
    def test_long_hold_and_inverting_scan_clock(self):
        from dataclasses import replace
        from checks.digital.paths import compare, hold, hold_spice, hold_vector, physical, slice, spice, timing
        from generators.digital.stdcells import generate
        cells = dict(launch=physical.Instance('SDFF_X1', dict(D='d', Q='q', CLK='inv_clk', SI='si', SE='se', VDD='VDD', VSS='VSS')),
                     capture=physical.Instance('SDFF_X1', dict(D='d2', Q='out', CLK='inv_clk', SI='q', SE='se', VDD='VDD', VSS='VSS')),
                     inv=physical.Instance('INV_X1', dict(A='q', Y='d2', VDD='VDD', VSS='VSS')),
                     tie=physical.Instance('TIELO', dict(Y='se', VDD='VDD', VSS='VSS')),
                     high=physical.Instance('TIEHI', dict(Y='high', VDD='VDD', VSS='VSS')),
                     select_buf=physical.Instance('BUF_X1', dict(A='se', Y='buffered', VDD='VDD', VSS='VSS')),
                     select_inv=physical.Instance('INV_X1', dict(A='en', Y='scan', VDD='VDD', VSS='VSS')))
        order = {master: generate.topology(master)[0] for master in
                 ('SDFF_X1', 'INV_X1', 'TIELO', 'TIEHI', 'BUF_X1', 'OR2_X1', 'NAND2_X1')}
        design = physical.Design(cells, {'clk', 'q', 'out', 'en'}, order)
        liberty = physical.Liberty((ROOT/'liberty/zpdk45_std__tt_1p00V_27C__min.lib').read_text())
        def point(pin, at=0., cell='SDFF_X1', rising=True, load=None): return timing.Point(pin, cell, rising, at, 0., 30., load)
        spef, ports, stimulus = SimpleNamespace(wires={}), {'q': .75, 'out': 4.}, hold_vector.Stimulus({}, {}, {})
        start = point('launch/Q', 945., rising=False, load=liberty.pin_load_ff('SDFF_X1', 'SI', False)+liberty.pin_load_ff('INV_X1', 'A', False)+ports['q'])
        path = timing.TimingPath('clk', (point('launch/CLK', 920.),), (start, point('capture/SI', 945., rising=False)), (point('capture/CLK', 455.),), 0., 0., 0., 0., 490., mode='min')
        self.assertRaisesRegex(ValueError, 'Capture endpoint must be D', hold_spice.HoldSlice, design, path, liberty, spef, design.terminals(liberty), ports, stimulus)
        for master, side, select, scan, bit in (
                ('OR2_X1', 'se', 'se', 'q', 0), ('OR2_X1', 'se', 'buffered', 'q', 0),
                ('NAND2_X1', 'en', 'se', 'en', 1), ('OR2_X1', 'se', 'q', 'q', 0),
                ('NAND2_X1', 'en', 'en', 'q', 1), ('OR2_X1', 'se', 'high', 'q', 0),
                ('OR2_X1', 'en', 'scan', 'q', 0)):
            gate = physical.Instance(master, dict(cells['inv'].pins, B=side))
            load = liberty.pin_load_ff(master, 'A', False) + ports['q']
            if scan == 'q':
                load += liberty.pin_load_ff('SDFF_X1', 'SI', False)
            if select == 'q':
                load += liberty.pin_load_ff('SDFF_X1', 'SE', False)
            rising = master == 'NAND2_X1'
            data = (replace(start, load_ff=load), point('inv/A', 945., master, False),
                    point('inv/Y', 960., master, rising, liberty.pin_load_ff('SDFF_X1', 'D', rising)),
                    point('capture/D', 960., rising=rising))
            with self.subTest(select=select, scan=scan), patch.dict(cells, inv=gate), patch.dict(cells['capture'].pins, SE=select, SI=scan):
                args = design, replace(path, data=data), liberty, spef
                nets, held = design.terminals(liberty), replace(stimulus, fixed={side: bit})
                if select in ('se', 'buffered'):
                    setup = slice.prepare(*args, ports, nets, clock_branch=False)
                    circuit, nodes = slice.embed(setup, lumped=False)
                    emitted = [line.partition(' ')[2] for line in circuit.lines]
                    if scan == 'q':
                        self.assertEqual([load.kind for load in setup.networks['launch/Q'].loads if load.terminal == 'capture/SI'], ['transistor'])
                        self.assertEqual(nodes['capture/SI'], nodes['launch/Q'])
                    else:
                        self.assertEqual(nodes['capture/SI'], nodes['inv/B'])
                        self.assertIn(f"{nodes['inv/A']} {nodes['capture/SI']} {nodes['inv/Y']} VDD VSS NAND2_X1", emitted)
                    self.assertEqual(nodes['launch/SI'], 'VSS')
                    self.assertIn(f"{nodes['inv/Y']} {nodes['capture/SI']} VSS {nodes['capture/CLK']} {nodes['capture/Q']} VDD VSS SDFF_X1", emitted)
                    hold_spice.HoldSlice(*args, nets, ports, held).circuit(0., False)
                else:
                    error = 'Slice scan select must be tied low at capture/SE'
                    with self.assertRaisesRegex(ValueError, error):
                        slice.prepare(*args, ports, nets, clock_branch=False)
                    with self.assertRaisesRegex(ValueError, error):
                        hold_spice.HoldSlice(*args, nets, ports, held)
        cells.update(inv=replace(cells['inv'], pins=dict(cells['inv'].pins, A='clk', Y='inv_clk')), capture=replace(cells['capture'], pins=dict(cells['capture'].pins, D='q', SI='si')))
        clock = (point('clk', cell='in', rising=False), point('inv/A', cell='INV_X1', rising=False), point('inv/Y', cell='INV_X1'))
        path = replace(path, data=(replace(start, load_ff=liberty.pin_load_ff('SDFF_X1', 'D', False)+ports['q']), point('capture/D', 945., rising=False)), launch_clock=(*clock, *path.launch_clock), capture_clock=(*clock, *path.capture_clock))
        args = design, path, liberty, spef, design.terminals(liberty), ports, stimulus
        self.assertIn('3532p 1', hold_spice.clock_wave(60., 2972., capture=True, stop=3532.))
        with TemporaryDirectory(dir=ROOT/'build') as folder:
            sim = spice.Simulator(Path(folder)/'spice', ROOT/'models/lib/zpdk45_mc.lib', ''.join(generate.cdl(generate.build(name)) for name in design.pin_order), compare.NativeCommands(Path(folder)))
            self.assertAlmostEqual(hold.measure(sim, 'long', hold_spice.HoldSlice(*args))['margin_ps'], 505.625, delta=3.)
            self.assertTrue(hold_spice.captured(sim.trace('inverting', *hold_spice.HoldSlice(*args, clock_branch=True).circuit(0., False), end=3000.), True)['correct'])
    def test_logic_order_tracks_both_adder_outputs(self):
        from checks.digital.paths import physical, vector
        adder = physical.Instance('FA_X1', dict(A='a', B='b', CI='ci', S='sum', CO='carry', VDD='VDD', VSS='VSS'))
        values, _ = vector.snapshot(SimpleNamespace(instances={'adder': adder}), {}, dict(a=1, b=1, ci=0), {})
        self.assertEqual((values['sum'], values['carry']), (0, 1))
