# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The installed zprobe command on a fictional process, and one cold replay per domain from an empty directory."""
import ast
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from generators.klayout import pdk
from tests.test_zprobe_cli import tree

ROOT = Path(__file__).resolve().parents[1]
FAST = os.environ.get('ZPDK45_TEST_MODE') == 'fast'
NATIVE = 'Runs the pinned OpenSTA and ngspice, which fast mode does not use'
ALIEN = ROOT / 'tests/fixtures/alien_pdk'
FILES = {'README.md', 'alien_std.lib', 'alien_nosigma.lib', 'alien_negsigma.lib', 'alien_top.v', 'alien_top.sdc',
         'alien_top_coupled.spef', 'alien_top_uncoupled.spef', 'alien_roles.json', 'alien_lut.json', 'alien_ms.json'}
OTHER_PDKS = re.compile('sky130|sg13g2|ihp|freepdk|openram|ptm|asap7|gf180', re.I)
CODES = {'PASS': 0, 'FAIL': 1, 'UNSUPPORTED': 2, 'INCONCLUSIVE': 3}
COLD_LIMIT_S = 300
STA_CONTROLS = ('wire_r_1p3x', 'cc_zero', 'ocv_sigma_zero')


def mentions(folder):
    """Every name of another PDK in the paths or the contents below folder."""
    found = []
    for path in sorted(folder.rglob('*')):
        name = path.relative_to(folder).as_posix()
        text = name + '\n' + (path.read_bytes().decode('utf-8', 'replace') if path.is_file() else '')
        found += [(name, match.group()) for match in OTHER_PDKS.finditer(text)]
    return found


def outside(add_cleanup, prefix):
    """Create a temporary directory outside the checkout, including in a disposable checkout's parent."""
    parent = next((base for base in (tempfile.gettempdir(), '/tmp', ROOT.parent)
                   if os.access(base, os.W_OK) and not Path(base).resolve().is_relative_to(ROOT)), None)
    if parent is None:
        raise AssertionError('no writable directory outside the checkout for the cold replay')
    temp = tempfile.TemporaryDirectory(prefix=prefix, dir=parent)
    add_cleanup(temp.cleanup)
    path = Path(temp.name).resolve()
    assert not path.is_relative_to(ROOT), path
    return path


def hops(path):
    """Every path passed on the way to what path names, link by link."""
    parts = list(Path(path).absolute().parts[1:])  # keeps '..', which applies to the target of a link before it
    current, links = Path('/'), 0  # Python keeps a leading '//' as another root; Linux reads it as '/'
    while parts:
        part = parts.pop(0)
        current = current.parent if part == '..' else current / part
        yield current
        if current.is_symlink():
            links += 1
            assert links <= 40, f'Too many links: {path}'
            target = Path(os.readlink(current))
            parts[:0] = target.parts[bool(target.anchor):]
            current = Path('/') if target.anchor else current.parent


def in_checkout(path):
    """Whether a path, or any link on its way, lies inside the checkout."""
    return any(hop.is_relative_to(ROOT) for hop in hops(path))


def checkout_paths(env):
    """The tool prefix and PATH entries that lead into the checkout; if none does, the tool files and links that do."""
    found = [entry for entry in (env['TOOLS_PREFIX'], *env['PATH'].split(os.pathsep)) if in_checkout(entry)]
    if found:
        return found
    files = [shutil.which(name, path=env['PATH']) for name in ('python3', 'sta', 'ngspice')]
    files += [str(path) for path in Path(env['TOOLS_PREFIX']).rglob('*') if path.is_symlink()]
    return sorted({entry for entry in files if entry and in_checkout(entry)})


def snapshot(root):
    """tree(), and the mode and modification time of the root and of every entry."""
    return tree(root), {path.relative_to(root).as_posix(): (path.lstat().st_mode, path.lstat().st_mtime_ns)
                        for path in (root, *root.rglob('*'))}


def cold_env(copy=None):
    """PATH and the pinned tools only, taken from copy (a tool prefix outside the checkout) if one is given."""
    prefix = copy or Path(os.environ.get('TOOLS_PREFIX') or ROOT / 'build/tools').absolute()
    python = Path(sys.executable).parent
    if copy and in_checkout(python):
        python = copy / 'bin'
    entries = [entry for entry in os.environ.get('PATH', os.defpath).split(os.pathsep)
               if os.path.isabs(entry) and not in_checkout(entry)]
    return {'PATH': os.pathsep.join([str(prefix / 'bin'), str(python), *entries]),
            'TOOLS_PREFIX': str(prefix), 'PYTHONPATH': '', 'PYTHONDONTWRITEBYTECODE': '1'}


def replay_env(add_cleanup):
    """cold_env(); a tool prefix in the checkout (the default build/tools) is first copied outside it."""
    env = cold_env()
    if not in_checkout(env['TOOLS_PREFIX']):
        return env
    copy = outside(add_cleanup, 'zp-tools-') / 'tools'
    shutil.copytree(env['TOOLS_PREFIX'], copy, symlinks=True)
    # ngspice reads its startup file below the prefix it was built for, so the copy's launcher points it at the copy.
    launcher = copy / 'bin/ngspice'
    binary = launcher.rename(launcher.with_name('ngspice.copied'))
    launcher.write_text(f'#!/bin/sh\nSPICE_LIB_DIR={shlex.quote(str(copy / "share/ngspice"))} '
                        f'exec {shlex.quote(str(binary))} "$@"\n')
    launcher.chmod(0o755)
    return cold_env(copy)


def pair(path, order, *, shift_nm=0, draw_gate=True):
    """Write four one-finger units on the fictional layers, in this left-to-right order at a 1 um pitch."""
    import klayout.db as db
    layout = db.Layout()
    layout.dbu = 0.001
    top, count = layout.create_cell('ALN_PAIR_TOP'), {'A': 0, 'B': 0}
    for position, group in enumerate(order):
        name = f'{group}{count[group]}'
        count[group] += 1
        cell = layout.create_cell('ALN_PAIR_' + name)
        shapes = [((110, 0), (-200, -1000, 200, 1000)), ((120, 0), (-250, 1300, 250, 1500)),
                  ((121, 0), (-100, -1600, 100, 1600))]
        if draw_gate:
            shapes.append(((111, 0), (-50, -1200, 50, 1200)))
        for layer, box in shapes:
            cell.shapes(layout.layer(*layer)).insert(db.Box(*box))
        top.insert(db.CellInstArray(cell.cell_index(),
                                    db.Trans(1000 * position + (shift_nm if name == 'A1' else 0), 0)))
    layout.write(str(path))


class CleanRoom(unittest.TestCase):
    def test_fixtures_are_the_listed_files_and_name_no_other_pdk(self):
        self.assertEqual({p.relative_to(ALIEN).as_posix() for p in ALIEN.rglob('*')}, FILES)
        self.assertEqual(mentions(ALIEN), [])
        for path in ALIEN.iterdir():
            self.assertIsNone(re.search(r'\b(VDD|VSS)\b', path.read_text()), path.name)

    def test_the_scan_finds_a_planted_name(self):
        folder = outside(self.addCleanup, 'zp-scan-')
        for word in OTHER_PDKS.pattern.split('|'):
            with self.subTest(word=word):
                (folder / 'a.lib').write_text(f'/* from {word.upper()} */\n')
                self.assertEqual(mentions(folder), [('a.lib', word.upper())])
        (folder / 'a.lib').rename(folder / 'sky130.lib')
        self.assertIn(('sky130.lib', 'sky130'), mentions(folder))

    def test_tool_paths_in_the_checkout_are_found(self):
        folder = outside(self.addCleanup, 'zp-prefix-')
        (folder / 'link').symlink_to(ROOT)
        (folder / 'tools/bin').mkdir(parents=True)
        local = ROOT / 'build/tools'
        with mock.patch.dict(os.environ), mock.patch.object(sys, 'executable', '/usr/bin/python3'):
            os.environ.pop('TOOLS_PREFIX', None)
            self.assertEqual(checkout_paths(cold_env()), [str(local), str(local / 'bin')])
            for prefix, found in ((folder / 'link', 2), (folder / 'tools', 0)):
                os.environ['TOOLS_PREFIX'] = str(prefix)
                self.assertEqual(len(checkout_paths(cold_env())), found, prefix)
            sys.executable = str(local / 'bin/python')
            self.assertEqual(checkout_paths(cold_env()), [str(local / 'bin')])
            sys.executable = '/usr/bin/python3'
            (folder / 'tools/bin/sta').symlink_to(ROOT / 'README.md')
            self.assertEqual(checkout_paths(cold_env()), [str(folder / 'tools/bin/sta')])

    def test_a_default_tool_prefix_is_replayed_from_a_copy_outside_the_checkout(self):
        checkout = outside(self.addCleanup, 'zp-checkout-')
        local, names = checkout / 'build/tools', ('python3', 'sta', 'ngspice')
        (local / 'bin').mkdir(parents=True)
        (local / 'libexec').mkdir()
        for name in names:
            (local / 'libexec' / name).write_text('#!/bin/sh\n')
            (local / 'libexec' / name).chmod(0o755)
            (local / 'bin' / name).symlink_to('../libexec/' + name)
        alias = outside(self.addCleanup, 'zp-alias-') / 'active-bin'
        alias.symlink_to(local / 'bin')
        doubled = alias.with_name('double-bin')
        doubled.symlink_to(f'/{local}/bin')  # a target that starts with '//'
        envs = []
        with mock.patch.dict(os.environ), mock.patch.object(sys, 'executable', str(local / 'bin/python3')), \
                mock.patch.dict(globals(), ROOT=checkout):
            # The default, a link followed by '..' that leads to the same place, and both again spelled with '//'.
            for prefix in ('', f'{alias}/..', f'/{local}', f'{doubled}/..'):
                os.environ['TOOLS_PREFIX'] = prefix
                env = cold_env()
                self.assertIn(env['TOOLS_PREFIX'], checkout_paths(env), prefix)
                envs.append(replay_env(self.addCleanup))
                self.assertEqual(checkout_paths(envs[-1]), [], prefix)
        shutil.rmtree(checkout / 'build')
        for env in envs:
            for name in names:
                self.assertEqual(subprocess.run([name], env=env, timeout=60).returncode, 0, name)
                found = Path(shutil.which(name, path=env['PATH'])).resolve()
                self.assertTrue(found.is_relative_to(env['TOOLS_PREFIX']), found)

    def test_a_link_that_passes_through_the_checkout_is_found(self):
        folder = outside(self.addCleanup, 'zp-hop-')
        local = folder / 'checkout/build/tools'
        (local / 'bin').mkdir(parents=True)
        (local / 'bin/ngspice').write_text('')
        (folder / 'sta').write_text('')
        (local / 'hop').symlink_to(folder / 'sta')
        (local / 'bin/sta').symlink_to(local / 'hop')  # ends outside, but only by way of the checkout
        with mock.patch.dict(os.environ), mock.patch.dict(globals(), ROOT=folder / 'checkout'):
            os.environ.pop('TOOLS_PREFIX', None)
            env = replay_env(self.addCleanup)
            self.assertEqual(checkout_paths(env), [str(Path(env['TOOLS_PREFIX']) / 'bin/sta')])

    @unittest.skipIf(FAST, NATIVE)
    def test_the_copied_ngspice_reads_the_startup_file_of_the_copy(self):
        checkout = outside(self.addCleanup, 'zp-spinit-')
        pinned = Path(cold_env()['TOOLS_PREFIX']) / 'bin/ngspice'  # built for a prefix that is not the copy
        (checkout / 'build/tools/bin').mkdir(parents=True)
        shutil.copy2(pinned, checkout / 'build/tools/bin/ngspice')
        with mock.patch.dict(os.environ), mock.patch.dict(globals(), ROOT=checkout):
            os.environ.pop('TOOLS_PREFIX', None)
            env = replay_env(self.addCleanup)
        scripts = Path(env['TOOLS_PREFIX']) / 'share/ngspice/scripts'
        scripts.mkdir(parents=True)
        (scripts / 'spinit').write_text('echo ZP_STARTUP_OF_THE_COPY\nquit\n')
        done = subprocess.run(['ngspice', '-b', '-n'], input='', cwd=checkout, env=env, capture_output=True,
                              text=True, timeout=60)
        self.assertIn('ZP_STARTUP_OF_THE_COPY', done.stdout, done.stderr)

    def test_the_kit_snapshot_sees_a_timestamp_only_write(self):
        folder = outside(self.addCleanup, 'zp-mtime-')
        (folder / 'a').write_text('a')
        for path in (folder / 'a', folder):
            with self.subTest(path=path.name):
                before, old = snapshot(folder), path.stat()
                os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 10 ** 9))
                after = snapshot(folder)
                self.assertEqual(after[0], before[0])
                self.assertNotEqual(after, before)

    def test_python39_grammar(self):
        ast.parse(Path(__file__).read_text(), feature_version=(3, 9))


class AlienAndColdReplay(unittest.TestCase):
    """Every audit runs the command installed in a release 5.5 kit outside the checkout, on copied inputs."""

    @classmethod
    def setUpClass(cls):
        cls.kit = outside(cls.addClassCleanup, 'zp-cold-pdk-') / 'pdk'
        pdk.build(cls.kit, selected=(5, 5))
        cls.pristine = snapshot(cls.kit)

    def setUp(self):
        self.work = outside(self.addCleanup, 'zp-alien-')
        shutil.copytree(ALIEN, self.work / 'inputs')

    def zprobe(self, *argv, cwd=None, env=None):
        return subprocess.run([str(self.kit / 'bin/zprobe'), *map(str, argv)], cwd=cwd or self.work,
                              env=env or cold_env(), capture_output=True, text=True, timeout=COLD_LIMIT_S)

    def judge(self, verdict, *argv):
        """One audit: exit code, valid receipt, and --expect-verdict for this verdict and for another."""
        out = self.work / 'receipt.json'
        out.unlink(missing_ok=True)
        done = self.zprobe(*argv, '--out', out)
        self.assertEqual(done.returncode, CODES[verdict], done.stdout + done.stderr)
        record = json.loads(out.read_bytes())
        self.assertEqual(record['verdict'], verdict)
        checked = self.zprobe('validate-receipt', out)
        self.assertEqual((checked.returncode, checked.stdout), (0, f'Receipt is valid: {verdict}\n'), checked.stderr)
        for expected, code in ((verdict, 0), ('FAIL' if verdict == 'PASS' else 'PASS', 1)):
            self.assertEqual(self.zprobe(*argv, '--expect-verdict', expected).returncode, code, expected)
        return record

    def match_argv(self, gradient=('75', '0'), roles='alien_roles.json'):
        return ('match-audit', '--gds', self.work / 'pair.gds', '--roles', self.work / 'inputs' / roles,
                '--gradient', *gradient)

    @unittest.skipUnless(importlib.util.find_spec('klayout'), 'Requires the pinned klayout wheel')
    def test_match_audit_normal_defect_repair(self):
        def balanced():
            pair(self.work / 'pair.gds', 'ABBA')
            record = self.judge('PASS', *self.match_argv())
            self.assertEqual([record['metrics'][k] for k in ('n_fingers_a', 'n_fingers_b', 'dx_um')], [2, 2, 0])
            self.assertEqual([c['passed'] for c in record['negative_controls']], [True] * 3)

        balanced()
        # AABB with the A units on the high side of the gradient, and ABBA with the last unit moved by 0.5 um.
        for order, shift, offset_uv in (('BBAA', 0, 150.0), ('ABBA', 500, 18.75)):
            with self.subTest(order=order, shift=shift):
                pair(self.work / 'pair.gds', order, shift_nm=shift)
                record = self.judge('FAIL', *self.match_argv())
                self.assertEqual(record['metrics']['abs_dvt_uv'], offset_uv)
                self.assertIn('exceeds', record['summary'])
                self.assertEqual([c['passed'] for c in record['negative_controls']], [True] * 3)
                balanced()

    @unittest.skipUnless(importlib.util.find_spec('klayout'), 'Requires the pinned klayout wheel')
    def test_match_audit_out_of_scope(self):
        pair(self.work / 'pair.gds', 'ABBA', draw_gate=False)
        record = self.judge('UNSUPPORTED', *self.match_argv())
        self.assertIn('0 channels', record['summary'])
        # A role map without a gate layer and a non-finite gradient are refused input (4), never a verdict.
        pair(self.work / 'pair.gds', 'ABBA')
        (self.work / 'inputs/no_gate.json').write_text('{"active": [110, 0], "dbu_um": 0.001}')
        for argv in (self.match_argv(roles='no_gate.json'), self.match_argv(gradient=('nan', '0'))):
            done = self.zprobe(*argv, '--expect-verdict', 'UNSUPPORTED')
            self.assertEqual((done.returncode, done.stdout), (4, ''), done.stderr)

    def sta_argv(self, lib='alien_std.lib', spef='alien_top_coupled.spef', sdc='alien_top.sdc'):
        folder = self.work / 'inputs'
        return ('sta-audit', '--netlist', folder / 'alien_top.v', '--spef', folder / spef, '--lib', folder / lib,
                '--sdc', folder / sdc, '--top', 'alien_top')

    def controls(self, record):
        return {c['control_id']: c['observed'] for c in record['negative_controls']}

    @unittest.skipIf(FAST, NATIVE)
    def test_sta_audit_normal_defect_repair(self):
        inputs = self.work / 'inputs'
        lib, spef = inputs / 'design.lib', inputs / 'design.spef'
        argv = self.sta_argv(lib=lib.name, spef=spef.name)

        def repaired():
            shutil.copyfile(inputs / 'alien_std.lib', lib)
            shutil.copyfile(inputs / 'alien_top_coupled.spef', spef)
            record = self.judge('PASS', *argv)
            self.assertEqual(self.controls(record),
                             dict.fromkeys(STA_CONTROLS, 'PASS'))
            metrics = record['metrics']
            self.assertEqual([metrics[k] for k in ('spef_resistors', 'spef_coupling_caps', 'ocv_sigma_nonzero_values',
                                                   'waveform_bytes_retained')], [8, 2, 12, 0])
            for key in ('delta_r13_ps', 'delta_cc0_ps', 'delta_lvf_ps'):
                self.assertGreater(metrics[key], 0, key)

        repaired()
        shutil.copyfile(inputs / 'alien_negsigma.lib', lib)
        self.assertIn('Negative ocv_sigma value', self.judge('FAIL', *argv)['summary'])
        repaired()
        shorted, count = re.subn(r'(?m)^(\*RES\n1 \S+ \S+) \S+$', r'\1 0.0', spef.read_text())
        self.assertEqual(count, 8)
        spef.write_text(shorted)
        self.assertEqual(self.controls(self.judge('FAIL', *argv))['wire_r_1p3x'], 'FAIL')
        repaired()
        seen = self.controls(self.judge('FAIL', *argv, '--no-read-spef'))
        self.assertEqual((seen['wire_r_1p3x'], seen['cc_zero']), ('FAIL', 'FAIL'))

    @unittest.skipIf(FAST, NATIVE)
    def test_sta_audit_out_of_scope(self):
        (self.work / 'inputs/no_clock.sdc').write_text('# no clock, so no timed path\n')
        record = self.judge('UNSUPPORTED', *self.sta_argv(sdc='no_clock.sdc'))
        self.assertEqual(record['metrics']['timed_paths'], 0)
        # Missing only one kind of data leaves the other controls proven: INCONCLUSIVE, never PASS.
        for change, control in (({'lib': 'alien_nosigma.lib'}, 'ocv_sigma_zero'),
                                ({'spef': 'alien_top_uncoupled.spef'}, 'cc_zero')):
            with self.subTest(control=control):
                seen = self.controls(self.judge('INCONCLUSIVE', *self.sta_argv(**change)))
                self.assertEqual(seen, dict.fromkeys(STA_CONTROLS, 'PASS') | {control: 'UNSUPPORTED'})

    def test_unmigrated_probes_refuse_the_other_process(self):
        for command, flag, name, domain in (('lut-size', '--lut', 'alien_lut.json', 'analog'),
                                            ('ms-check', '--calibration', 'alien_ms.json', 'mixed_signal')):
            with self.subTest(command=command):
                record = self.judge('UNSUPPORTED', command, flag, self.work / 'inputs' / name)
                self.assertEqual((record['case_id'], record['domain']), (f'zprobe-{command}-unsupported', domain))

    @unittest.skipIf(FAST, NATIVE)
    def test_cold_replay_of_three_domains_from_an_empty_directory(self):
        env = replay_env(self.addCleanup)
        self.assertEqual(checkout_paths(env), [], 'The tools or Python of the replay lead into the checkout')
        self.assertFalse(self.kit.resolve().is_relative_to(ROOT))
        self.assertFalse([path for path in self.kit.rglob('*') if path.is_symlink()])
        probe = subprocess.run(['python3', '-c', 'import generators'], cwd=outside(self.addCleanup, 'zp-import-'),
                               env=env, capture_output=True, text=True, timeout=COLD_LIMIT_S)
        self.assertIn('ModuleNotFoundError', probe.stderr)
        examples = self.kit / 'examples'
        commands = (
            ('digital', ('sta-audit', '--self-calibrate')),
            ('analog', ('lut-size', '--bundle', examples / 'analog/bundle_sizing', '--pdk', self.kit)),
            ('mixed', ('ms-check', '--bundle', examples / 'mixed/bundle_sar_write', '--pdk', self.kit)),
            ('alien-digital', self.sta_argv()))
        for domain, argv in commands:
            with self.subTest(domain=domain):
                empty = outside(self.addCleanup, 'zp-empty-')
                self.assertEqual(os.listdir(empty), [])
                out = empty / f'{domain}.receipt.json'
                start = time.monotonic()
                done = self.zprobe(*argv, '--out', out, cwd=empty, env=env)
                elapsed = time.monotonic() - start
                print(f'\ncold replay {domain}: {elapsed:.2f} s', file=sys.stderr)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertLess(elapsed, COLD_LIMIT_S)
                record = json.loads(out.read_bytes())
                self.assertEqual((record['verdict'], record['metrics']['waveform_bytes_retained']), ('PASS', 0))
                self.assertEqual(self.zprobe('validate-receipt', out, cwd=empty, env=env).returncode, 0)
                self.assertEqual(os.listdir(empty), [out.name])
        self.assertEqual(snapshot(self.kit), self.pristine)
