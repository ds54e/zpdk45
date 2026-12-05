# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the IO PEX plan and real merge without running EDA tool processes."""

from contextlib import nullcontext, redirect_stderr
from dataclasses import asdict
import errno
from io import StringIO
from itertools import product
import os
from pathlib import Path
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.io import liberty_v16_check as check
from tools import io_v16_pex_plan as pex
from tools.io_v16_pex_plan import lib
from tools.shard_plan import parse_json, sha256


FROZEN = '55949e0aa7ee7627e57146ea9dee7ddb5f675561'
RUN_ID = 'banked-io-fixture'
PROBES = [[60, 35]]
HEX = sha256(b'fixture')


def pinned_provenance(cfg):
    return dict(frozen_sha=cfg.frozen_sha, thkox_sha256=lib.THKOX_SHA256, ngspice_version=lib.NGSPICE_VERSION,
                tool_lock_sha256=pex.tool_lock_digest(), core_corner=cfg.core_corner, rc_corner=cfg.rc_corner,
                models={lib.THKOX_MODEL: lib.THKOX_SHA256}, characterizer_sha256=HEX,
                decks={cell: dict(layout_sha256=sha256(cell.encode())) for cell in lib.ROLES})


def fixture_prepare(cfg, _work, _model, *, merge):
    if not merge:
        raise AssertionError('the reducer must use the real merge entry point')
    return SimpleNamespace(provenance=pinned_provenance(cfg))


def write_json(path, value):
    path.write_bytes(pex.json_bytes(value))


def read_json(path):
    return parse_json(path.read_bytes())


def fixture_inputs(root, plan_dir, *, report_corner=None, min_grid_offset=1):
    """Write deterministic shards and independent reports for a plan."""
    plan = read_json(plan_dir / 'plan.json')
    count, grid = plan['shard_count'], pex.GRIDS[plan['grid']]
    shards = root / 'shards'
    for corner, rows in plan['corners'].items():
        cfg = pex.condition(plan, corner)
        provenance = pinned_provenance(cfg)
        offset = min_grid_offset if cfg.rc_corner == 'min' else 0
        for index, row in enumerate(rows):
            destination = shards / row['output_relpath']
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            decks = {cell: deck | {'pex_sha256': sha256(f'{index}:{cell}'.encode())}
                     for cell, deck in provenance['decks'].items()}
            points = []
            for arc, slew, load in lib.points(grid)[index::count]:
                metrics = {name: 10 + offset + metric + arc + slew / 40 + load / 30
                           for metric, name in enumerate((*lib.METRICS, *lib.AUX_METRICS))}
                metrics['peak_thin_voltage_v'] = 1.075
                points.append([arc, slew, load, metrics])
            write_json(destination,
                       dict(shard_index=index, shard_count=count, rails_v=cfg.rails(), grid=grid, points=points,
                            provenance=provenance | {'decks': decks}))
    if report_corner is not None:
        fixture_reports(root, plan_dir, report_corner)


def fixture_reports(root, plan_dir, report_corner, *, held_out_ps=10.0):
    plan = read_json(plan_dir / 'plan.json')
    count, grid = plan['shard_count'], pex.GRIDS[plan['grid']]
    cfg = pex.condition(plan, report_corner)
    core, rc = cfg.core_corner, cfg.rc_corner
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        work = Path(scratch)
        for row in plan['corners'][report_corner]:
            shard = root / 'shards' / row['output_relpath']
            shutil.copyfile(shard, work / shard.name)
        with patch.object(lib, 'prepare', fixture_prepare):
            library = lib.characterize(cfg, work, grid=grid, shard_count=count, merge=True)
        characterization = work / pex.CHARACTERIZATION
        outside = [[core, *arc[:4], metric, float(x), float(y), True]
                   for arc, metric, (x, y) in product(lib.ARCS, lib.METRICS, check.release_contract._outside(*grid))]
        sta = work / 'sta-support.json'
        write_json(sta, dict(kind='sta', run_id=RUN_ID, tool_lock_sha256=pex.tool_lock_digest(),
                             plan_sha256=sha256(b'comparison plan'), kit_sha256=sha256(b'kit manifest'),
                             rc_corner=rc, characterization_sha256=lib.digest(characterization),
                             liberty_sha256=lib.digest(library),
                             data=dict(outside=outside, bidir={core: {}})))
        context = SimpleNamespace(conditions=cfg, provenance=pinned_provenance(cfg))
        observations = {(arc, *point): dict.fromkeys(lib.METRICS, held_out_ps)
                        for arc, point in product(lib.ARCS, PROBES)}
        grid_timings = {(lib.ARCS[index], x, y): {metric: round(metrics[metric]) for metric in lib.METRICS}
                        for index, x, y, metrics in read_json(characterization)['points']}
        verified = work / 'verified'
        verified.mkdir()
        with (patch.object(lib, 'prepare', return_value=context),
              patch.object(check, 'opensta', return_value=({}, grid_timings | observations)),
              patch.object(check, 'replay', return_value=observations)):
            result = check.verify(library, cfg, verified, characterization=characterization, sta_support=sta)
        if result.status:
            raise AssertionError(result.diagnostics)
        for kind, name in result.details['release_reports'].items():
            shutil.copyfile(verified / name, root / f'{kind}-input.json')
        write_json(root / pex.VERIFICATION_RECEIPT, asdict(result))


def plan_args(out, *extra, work_dir=None):
    work_dir = out.parent.absolute() if work_dir is None else work_dir
    return ['plan', '--out', str(out), '--frozen-sha', FROZEN, '--shard-count', '2', '--work-dir', str(work_dir),
            *extra]


def reduce_args(root, plan_dir, out, *extra, reports=False):
    args = ['reduce', '--plan-dir', str(plan_dir), '--shards-dir', str(root / 'shards'), '--out', str(out)]
    if reports:
        args += ['--extracted-report', str(root / 'extracted-input.json'), '--sta-report', str(root / 'sta-input.json'),
                 '--verification-receipt', str(root / pex.VERIFICATION_RECEIPT), '--run-id', RUN_ID,
                 '--held-out', '[[60,35]]']
    return args + list(extra)


def verify_args(plan_dir, reduced=None):
    args = ['verify', '--plan-dir', str(plan_dir)]
    return args if reduced is None else args + ['--reduce-dir', str(reduced)]


def publish_args(source, destination, name='shard-0.json'):
    return ['publish-shard', '--source', str(source), '--destination', str(destination), '--name', name]


class IoV16PexPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'outputs'
        self.root.mkdir(mode=0o700)
        self.temp_base = self.root.with_name('temp')
        self.temp_base.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, TMPDIR=str(self.temp_base)))
        self.plan = self.root / 'plan'
        self.reduced = self.root / 'reduced'
        self.corner = self.reduced / 'tt_typ'

    def shard_path(self, index):
        plan = read_json(self.plan / 'plan.json')
        return self.root / 'shards' / plan['corners']['tt:typ'][index]['output_relpath']

    @property
    def shard(self):
        return self.shard_path(1)

    def cli(self, args, expected=0, diagnostic=''):
        message = StringIO()
        with redirect_stderr(message):
            try:
                status = pex.main(args)
            except SystemExit as error:
                status = error.code
        self.assertEqual(status, expected, message.getvalue())
        self.assertIn(diagnostic, message.getvalue())

    def prepare_inputs(self, *, corners=('tt:typ',), count=2, grid='smoke', min_grid_offset=1):
        self.cli(plan_args(self.plan, '--corners', ','.join(corners), '--shard-count', str(count), '--grid', grid,
                           work_dir=self.root))
        fixture_inputs(self.root, self.plan, report_corner=corners[0], min_grid_offset=min_grid_offset)

    def reduce_cli(self, *extra, reports=False, expected=0, diagnostic=''):
        with patch.object(lib, 'prepare', fixture_prepare):
            self.cli(reduce_args(self.root, self.plan, self.reduced, *extra, reports=reports), expected, diagnostic)

    def refuse_before_merge(self, diagnostic):
        destination = self.root / 'refused-reduction'
        with patch.object(lib, 'characterize') as characterize:
            self.cli(reduce_args(self.root, self.plan, destination), 2, diagnostic)
        characterize.assert_not_called()
        self.assertFalse(destination.exists())
        self.assertEqual(list(self.root.glob('.io-pex-*')), [])

    def refresh_plan_manifest(self):
        files = {name: (self.plan / name).read_bytes() for name in pex.PLAN_FILES[:2]}
        write_json(self.plan / 'plan-manifest.json', pex.plan_manifest(files, pex.tool_lock_digest()))

    def refresh_reduce_manifest(self):
        location = self.reduced / pex.MANIFEST
        manifest = read_json(location)
        manifest['files'] = {file.relative_to(self.reduced).as_posix(): sha256(file.read_bytes())
                             for file in self.reduced.rglob('*') if file.is_file() and file != location}
        write_json(location, manifest)

    def test_invalid_plan_arguments(self):
        for args in (('--temp', '27'), ('--v-io', '1.9'), ('--v-core', '1.01'), ('--frozen-sha', 'abcd'),
                     ('--frozen-sha', FROZEN.upper()), ('--shard-count', '1'), ('--shard-count', '73'),
                     ('--corners', 'bad:typ'), ('--corners', 'tt:typ,'), ('--corners', 'tt:typ,tt:typ'),
                     ('--threads', '0'), ('--mem-gb', '0'), ('--hours', '-1'), ('--priority', '4')):
            with self.subTest(args=args):
                self.cli(plan_args(self.plan, *args), 2)
                self.assertFalse(self.plan.exists())

    def test_work_dir_must_be_explicit_absolute_and_traversal_free(self):
        self.cli(plan_args(self.plan)[:-2], 2, 'required: --work-dir')
        for path in ('.', 'rel/path', str(Path('/tmp') / '..' / 'escape')):
            with self.subTest(path=path):
                self.cli(plan_args(self.plan, work_dir=path), 2, '--work-dir must be absolute')
        for path in ('build/../escape', Path('/tmp') / 'build' / '..' / 'escape'):
            with self.subTest(output_root=path):
                self.cli(plan_args(self.plan, '--output-root', str(path)), 2, '--output-root must contain no ..')
                self.assertFalse(self.plan.exists())

    def test_output_root_must_be_disjoint_from_queue_staging(self):
        work = Path('/tmp') / 'x'
        staging = work / 'wq-auto'
        for work_dir, output_root in (
            (staging, None),
            (work, 'wq-auto'),
            (work, 'wq-auto/shards'),
            (work, staging / 'shards'),
            (work, work / 'other' / 'wq-auto' / 'shards'),
            (work, work),
            (work, work.parent),
            (work, Path('/')),
            (work, '.'),
            ('/' + str(work), work),
        ):
            with self.subTest(work_dir=work_dir, output_root=output_root):
                extra = () if output_root is None else ('--output-root', str(output_root))
                self.cli(plan_args(self.plan, *extra, work_dir=work_dir), 2, 'must not overlap wq-auto')
                self.assertFalse(self.plan.exists())

        self.cli(plan_args(self.plan, '--output-root', str(work / 'wq-auto-other'), work_dir=work))
        self.cli(verify_args(self.plan))

    def test_1046_style_72_shard_plan_and_receipts_match_baseline(self):
        # Fixed logical paths and tool-lock digest make the baseline byte hashes portable.
        work = Path('/tmp') / 'x'
        output = work / 'piece-store' / 'io-v16-pex-1046'
        expected = {
            'plan.json': '6f3bc82376a0b7017f821b1bfc6df27659fc805cdf09a71af69c688f5aa34e7a',
            'wq-shards.jsonl': '5543fe7c8b73d58d40ba5c35cf36c561b5ef6bd6fa51b6e68bd9313bf8c1c455',
            'plan-manifest.json': '4dfb663034724a39358e65cc36e589274f4dba675d1eeccc372f7a8dadac99cd',
        }
        with patch.object(pex, 'tool_lock_digest', return_value=HEX):
            self.cli(plan_args(self.plan, '--grid', 'full', '--shard-count', '24',
                               '--corners', 'tt:typ,ss:max,ff:min', '--output-root', str(output), work_dir=work))
            self.assertEqual({name: sha256((self.plan / name).read_bytes()) for name in pex.PLAN_FILES}, expected)
            self.assertEqual(len((self.plan / 'wq-shards.jsonl').read_bytes().splitlines()), 72)
            self.cli(verify_args(self.plan))
            fixture_inputs(self.root, self.plan)
            self.reduce_cli()
            self.cli(verify_args(self.plan, self.reduced))

        for receipt in (self.plan / 'plan.json', self.plan / 'plan-manifest.json', self.reduced / pex.MANIFEST):
            self.assertEqual(read_json(receipt)['schema_version'], 1)
        # The reduction manifest binds the raw shard bytes for all 72 receipts.
        self.assertEqual(sha256((self.reduced / pex.MANIFEST).read_bytes()),
                         'bc89f1041acddd02c17b0cab41421c7a6077f211b998470a2ea177a68f7e986e')

    def test_full_grid_and_queue_fields(self):
        work = self.root / 'checkout'
        self.cli(plan_args(self.plan, '--grid', 'full', '--shard-count', '11', '--corners', 'tt:typ,ff:min',
                           '--priority', '3', '--threads', '5', '--mem-gb', '9', '--hours', '7', work_dir=work))
        self.cli(verify_args(self.plan))
        plan = read_json(self.plan / 'plan.json')
        rows = [parse_json(line) for line in (self.plan / 'wq-shards.jsonl').read_bytes().splitlines()]
        self.assertEqual(list(plan['corners']), ['ff:min', 'tt:typ'])
        for corner, shards in plan['corners'].items():
            self.assertEqual(sum(shard['point_count'] for shard in shards), 504)
            for index, shard in enumerate(shards):
                pin = shard['key'].split(':')[2]
                self.assertEqual(shard['output_relpath'], f'{pin}/{pex.corner_dir(corner)}/shard-{index}.json')
                self.assertIn(f'--shard-index {index} --shard-count 11 --full-grid', shard['cmd'])
        self.assertEqual(len({row['key'] for row in rows}), 22)
        self.assertEqual(len({row['dir'] for row in rows}), 22)
        for row in rows:
            self.assertEqual(row.keys(), {'key', 'priority', 'purpose', 'host', 'name', 'dir', 'threads',
                                          'mem_gb', 'hours', 'archive_sha', 'cmd'})
            self.assertEqual((row['priority'], row['threads'], row['mem_gb'], row['hours']), (3, 5, 9, 7))
            folder = Path(row['dir'])
            self.assertEqual(folder.relative_to(work).parts, ('wq-auto', row['key'].split(':')[2], row['name']))
            self.assertEqual(folder.name, row['name'])
            self.assertEqual((row['archive_sha'], row['host']), (FROZEN, 'any'))
            shard = f"shard-{row['name'].rsplit('-', 1)[-1]}.json"
            command = row['cmd']
            self.assertIn('unset OMP_NUM_THREADS; export OMP_THREAD_LIMIT=1;', command)
            self.assertLess(command.index('make pdk'), command.index('-m generators.io.liberty_v16'))
            self.assertIn('scratch=$(mktemp -d)', command)
            self.assertIn("""trap 'rm -rf -- "$scratch"' EXIT""", command)
            self.assertIn('"$TOOLS_PREFIX/bin/python" -m tools.io_v16_pex_plan publish-shard '
                          f'--source "$scratch/{shard}" --destination "$destination" --name {shard}', command)

    def test_distinct_plans_reduce_from_the_same_shard_root(self):
        shards = self.root / 'shards'
        output_paths, plans = set(), {}
        variants = (('smoke', 'smoke', 'tt:typ'), ('full', 'full', 'tt:typ'),
                    ('multiple-corners', 'smoke', 'tt:typ,ss:max'))
        for label, grid, corners in variants:
            with self.subTest(plan=label):
                plan = self.root / f'plan-{label}'
                plans[label] = plan
                self.cli(plan_args(plan, '--grid', grid, '--corners', corners, '--output-root', str(shards)))
                fixture_inputs(self.root, plan)
                rows = read_json(plan / 'plan.json')['corners']
                for entries in rows.values():
                    for row in entries:
                        path = Path(row['output_relpath'])
                        self.assertEqual(path.parts[0], row['key'].split(':')[2])
                        self.assertNotIn(path, output_paths)
                        output_paths.add(path)
                        self.assertIn(f'destination={shlex.quote(str(shards / path.parent))};', row['cmd'])

        for label, plan in plans.items():
            with self.subTest(plan=label):
                out = self.root / f'reduced-{label}'
                with patch.object(lib, 'prepare', fixture_prepare):
                    self.cli(reduce_args(self.root, plan, out))
                self.cli(verify_args(plan, out))

        # A resealed plan cannot redirect reduction to another plan's shard path.
        self.plan = plans['smoke']
        second = read_json(plans['full'] / 'plan.json')
        document = read_json(self.plan / 'plan.json')
        document['corners']['tt:typ'][0]['output_relpath'] = second['corners']['tt:typ'][0]['output_relpath']
        write_json(self.plan / 'plan.json', document)
        self.refresh_plan_manifest()
        self.refuse_before_merge('plan fields or shard table differ')

    def test_queue_commands_publish_and_clean_up(self):
        work = self.root / 'queue'
        tools = self.root / 'pinned tools' / 'bin'
        tools.mkdir(parents=True)
        make = tools / 'make'
        make.write_text('#!/bin/sh\nset -eu\n'
                        'test "$1" = pdk\n'
                        'test "$2" = "PYTHON=$TOOLS_PREFIX/bin/python"\n'
                        'test -z "${OMP_NUM_THREADS+x}"\n'
                        'test "$OMP_THREAD_LIMIT" = 1\n'
                        'test "$ZPDK45_JOBS" = "${WQ_THREADS:-1}"\n'
                        'touch kit-ready\n')
        python = tools / 'python'
        python.write_text('#!/bin/sh\nset -eu\n'
                          'test -f kit-ready\n'
                          'test -z "${OMP_NUM_THREADS+x}"\n'
                          'test "$OMP_THREAD_LIMIT" = 1\n'
                          'if [ "$2" = tools.io_v16_pex_plan ]; then\n'
                          f'    exec {shlex.quote(sys.executable)} -B "$@"\n'
                          'fi\n'
                          'test "$#" -gt 4 && test "$1 $2 $3" = "-m generators.io.liberty_v16 --out"\n'
                          'scratch=$4\n'
                          'while [ "$1" != --shard-index ]; do shift; done\n'
                          'printf "%s\\n" "$ZPDK45_JOBS" > "$scratch/shard-$2.json"\n')
        for executable in (make, python):
            executable.chmod(0o700)
        self.cli(plan_args(self.plan, '--threads', '1', '--output-root', "output's shards", work_dir=work))
        self.cli(verify_args(self.plan))
        rows = [parse_json(line) for line in (self.plan / 'wq-shards.jsonl').read_bytes().splitlines()]
        env = dict(os.environ, TOOLS_PREFIX=str(tools.parent), PYTHONPATH=str(lib.ROOT),
                   OMP_THREAD_LIMIT='8', OMP_NUM_THREADS='2')
        env.pop('WQ_THREADS', None)
        output = work / "output's shards" / rows[0]['key'].split(':')[2] / 'tt_typ'
        for index, (row, expected_jobs) in enumerate(zip(rows, ('1', '5'), strict=True)):
            stage = Path(row['dir'])
            stage.mkdir(parents=True)
            result = subprocess.run(['sh', '-c', row['cmd']], cwd=stage, env=env, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual((output / f'shard-{index}.json').read_text(), f'{expected_jobs}\n')
            self.assertEqual(sorted(path.name for path in output.iterdir()),
                             [f'shard-{number}.json' for number in range(index + 1)])
            self.assertEqual(list(self.temp_base.iterdir()), [])
            env['WQ_THREADS'] = '5'

        row = rows[0]
        shard = output / 'shard-0.json'
        original, identity = shard.read_bytes(), shard.stat()
        for jobs, status in (('1', 0), ('7', 2)):
            with self.subTest(jobs=jobs):
                env['WQ_THREADS'] = jobs
                result = subprocess.run(['sh', '-c', row['cmd']], cwd=row['dir'], env=env,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, status, result.stderr.decode())
                if status:
                    self.assertIn(b'existing shard differs', result.stderr)
                self.assertEqual(shard.read_bytes(), original)
                self.assertTrue(os.path.samestat(shard.stat(), identity))
                self.assertEqual(sorted(path.name for path in output.iterdir()), ['shard-0.json', 'shard-1.json'])
                self.assertEqual(list(self.temp_base.iterdir()), [])

    def test_publish_shard_refuses_existing_symlink_and_non_regular_entries(self):
        source = self.root / 'source'
        source.write_bytes(b'identical bytes\n')
        source_identity = source.stat()
        destination = self.root / 'shards'
        destination.mkdir(mode=0o700)
        shard = destination / 'shard-0.json'
        for kind, create, diagnostic in (
            ('symlink', lambda: shard.symlink_to(source), os.strerror(errno.ELOOP)),
            ('directory', shard.mkdir, 'expected a regular file'),
            ('fifo', lambda: os.mkfifo(shard), 'expected a regular file'),
        ):
            with self.subTest(kind=kind):
                create()
                before = shard.lstat()
                self.cli(publish_args(source, destination), 2, diagnostic)
                self.assertEqual(list(destination.iterdir()), [shard])
                self.assertTrue(os.path.samestat(before, shard.lstat()))
                self.assertEqual(shard.lstat().st_mode, before.st_mode)
                if kind == 'symlink':
                    self.assertEqual(shard.readlink(), source)
                self.assertEqual(source.read_bytes(), b'identical bytes\n')
                self.assertTrue(os.path.samestat(source_identity, source.stat()))
                if kind == 'directory':
                    shard.rmdir()
                else:
                    shard.unlink()

    def test_publish_shard_refuses_intermediate_symlink(self):
        source = self.root / 'source'
        source.write_bytes(b'shard\n')
        outside = self.root / 'outside'
        outside.mkdir(mode=0o700)
        intermediate = self.root / 'intermediate'
        destination = intermediate / 'shards'
        intermediate.symlink_to(outside, target_is_directory=True)
        self.cli(publish_args(source, destination), 2, 'symlink path component')
        self.assertEqual(list(outside.iterdir()), [])
        intermediate.unlink()
        intermediate.mkdir(mode=0o700)
        moved = self.root / 'moved'
        safe_path = pex.safe_path

        def swap_after_path_check(path):
            checked = safe_path(path)
            if checked == destination:
                intermediate.rename(moved)
                intermediate.symlink_to(outside, target_is_directory=True)
            return checked

        with patch.object(pex, 'safe_path', side_effect=swap_after_path_check):
            self.cli(publish_args(source, destination), 2)
        self.assertEqual(intermediate.readlink(), outside)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(list(moved.iterdir()), [])

    def test_publish_shard_rejects_invalid_name_before_creating_destination(self):
        source = self.root / 'source'
        source.write_bytes(b'shard\n')
        destination = self.root / 'shards'
        for name in ('../shard-0.json', 'nested/shard-0.json', 'shard-..json', 'shard--1.json', 'shard-1.json\n'):
            with self.subTest(name=name):
                self.cli(publish_args(source, destination, name), 2, 'invalid shard filename')
                self.assertFalse(destination.exists())

    def test_publish_shard_removes_temporary_file_on_sync_failure(self):
        source = self.root / 'source'
        source.write_bytes(b'shard\n')
        destination = self.root / 'shards'
        destination.mkdir(mode=0o700)
        fsync = os.fsync
        failures = []

        def fail_file_sync(fd):
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                fsync(fd)
                return
            temporary, = destination.iterdir()
            self.assertTrue(temporary.name.startswith('.shard-0.json.'))
            self.assertEqual(temporary.read_bytes(), source.read_bytes())
            self.assertTrue(os.path.samestat(info, temporary.stat()))
            failures.append(temporary)
            raise OSError('shard sync failed')

        with patch.object(os, 'fsync', side_effect=fail_file_sync):
            self.cli(publish_args(source, destination), 2, 'shard sync failed')
        self.assertEqual(len(failures), 1)
        self.assertEqual(list(destination.iterdir()), [])

    def test_publish_shard_retries_sync_of_new_directory_entry(self):
        source = self.root / 'source'
        source.write_bytes(b'shard\n')
        destination = self.root / 'shards'
        shard = destination / 'shard-0.json'
        parent = self.root.stat()
        fsync = os.fsync
        events = []

        def fail_mkdir_parent_sync(fd):
            if os.path.samestat(os.fstat(fd), parent):
                self.assertEqual(list(destination.iterdir()), [])
                events.append('sync directory entry')
                raise OSError(errno.EIO, 'shard directory entry sync failed')
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_mkdir_parent_sync):
            self.cli(publish_args(source, destination), 2, 'shard directory entry sync failed')
        self.assertEqual(events, ['sync directory entry'])
        self.assertEqual(list(destination.iterdir()), [])
        identity = destination.stat()
        events.clear()

        def record_retry_sync(fd):
            info = os.fstat(fd)
            if os.path.samestat(info, parent):
                self.assertEqual(list(destination.iterdir()), [])
                events.append('sync directory entry')
            elif stat.S_ISREG(info.st_mode):
                temporary, = destination.iterdir()
                self.assertTrue(os.path.samestat(info, temporary.stat()))
                self.assertEqual(temporary.read_bytes(), source.read_bytes())
                events.append('sync shard file')
            elif os.path.samestat(info, identity):
                self.assertEqual(list(destination.iterdir()), [shard])
                events.append('sync destination')
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=record_retry_sync):
            self.cli(publish_args(source, destination))
        self.assertEqual(events, ['sync directory entry', 'sync shard file', 'sync destination'])
        self.assertTrue(os.path.samestat(identity, destination.stat()))
        self.assertEqual(shard.read_bytes(), source.read_bytes())

    def test_publish_shard_parent_sync_failure_leaves_only_complete_shard(self):
        source = self.root / 'source'
        source.write_bytes(b'shard\n')
        destination = self.root / 'shards'
        destination.mkdir(mode=0o700)
        shard = destination / 'shard-0.json'
        fsync = os.fsync
        events = []

        def fail_parent_sync(fd):
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode):
                events.append('sync shard file')
            elif os.path.samestat(info, destination.stat()):
                self.assertEqual(list(destination.iterdir()), [shard])
                events.append('sync shard parent')
                raise OSError('shard parent sync failed')
            fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_parent_sync):
            self.cli(publish_args(source, destination), 2, 'shard parent sync failed')
        self.assertEqual(events, ['sync shard file', 'sync shard parent'])
        self.assertEqual(list(destination.iterdir()), [shard])
        self.assertEqual(shard.read_bytes(), source.read_bytes())
        original = shard.stat()
        self.cli(publish_args(source, destination))
        self.assertTrue(os.path.samestat(original, shard.stat()))

    def test_publish_shard_sync_order_for_new_directory_existing_directory_and_retry(self):
        source = self.root / 'source'
        source.write_bytes(b'shard\n')
        destination = self.root / 'shards'
        events = []
        fsync, link, unlink = os.fsync, os.link, os.unlink

        def sync(fd):
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode):
                temporary, = destination.glob('.shard-*')
                self.assertTrue(os.path.samestat(info, temporary.stat()))
                self.assertEqual(temporary.read_bytes(), source.read_bytes())
                self.assertEqual(stat.S_IMODE(info.st_mode), 0o644)
                events.append('sync shard file')
            elif os.path.samestat(info, self.root.stat()):
                self.assertTrue(destination.is_dir())
                events.append('sync directory entry')
            elif destination.is_dir() and os.path.samestat(info, destination.stat()):
                self.assertEqual(list(destination.glob('.shard-*')), [])
                events.append('sync shard parent')
            fsync(fd)

        def record_link(*args, **kwargs):
            events.append('link')
            link(*args, **kwargs)

        def record_unlink(*args, **kwargs):
            unlink(*args, **kwargs)
            events.append('unlink')

        with (patch.object(os, 'fsync', side_effect=sync),
              patch.object(os, 'link', side_effect=record_link),
              patch.object(os, 'unlink', side_effect=record_unlink)):
            expected = ['sync directory entry', 'sync shard file', 'link', 'unlink', 'sync shard parent']
            for case, name in (
                ('new directory', 'shard-0.json'),
                ('existing directory', 'shard-1.json'),
                ('identical retry', 'shard-0.json'),
            ):
                with self.subTest(case=case):
                    events.clear()
                    shard = destination / name
                    original = shard.stat() if shard.exists() else None
                    self.cli(publish_args(source, destination, name))
                    self.assertEqual(events, expected)
                    self.assertEqual(shard.read_bytes(), source.read_bytes())
                    if original is not None:
                        self.assertTrue(os.path.samestat(original, shard.stat()))

    def test_identical_retry_succeeds_while_first_publisher_removes_temporary_link(self):
        source = self.root / 'source'
        source.write_bytes(b'shard\n')
        destination = self.root / 'shards'
        destination.mkdir(mode=0o700)
        first_temporary = destination / '.shard-0.json.first'
        first_temporary.write_bytes(source.read_bytes())
        shard = destination / 'shard-0.json'
        os.link(first_temporary, shard)
        original = shard.stat()
        fstat = os.fstat

        def finish_first_publication(fd):
            info = fstat(fd)
            if os.path.samestat(info, original) and info.st_nlink == 2:
                first_temporary.unlink()
            return info

        with patch.object(pex.os, 'fstat', side_effect=finish_first_publication):
            self.cli(publish_args(source, destination))
        self.assertEqual(list(destination.iterdir()), [shard])
        self.assertEqual(shard.read_bytes(), source.read_bytes())
        self.assertTrue(os.path.samestat(original, shard.stat()))

    def test_publish_shard_pins_destination_through_ancestor_rename(self):
        source = self.root / 'source'
        source.write_bytes(b'new shard\n')
        link = os.link
        for occupied in (False, True):
            with self.subTest(occupied=occupied):
                outer = self.root / f'outer-{occupied}'
                moved = self.root / f'moved-{occupied}'
                destination = outer / 'shards'
                outer.mkdir(mode=0o700)
                destination.mkdir(mode=0o700)
                shard = destination / 'shard-0.json'
                if occupied:
                    shard.write_bytes(b'original shard\n')
                    original = shard.stat()
                replacements = []

                def swap_outer(temporary, name, **kwargs):
                    outer.rename(moved)
                    outer.mkdir(mode=0o700)
                    destination.mkdir(mode=0o700)
                    replacement = destination / temporary
                    replacement.write_bytes(b'unrelated file\n')
                    replacements.append(replacement)
                    self.assertEqual((moved / 'shards' / temporary).read_bytes(), source.read_bytes())
                    link(temporary, name, **kwargs)

                with patch.object(pex.os, 'link', side_effect=swap_outer) as publish:
                    self.cli(publish_args(source, destination), 2 if occupied else 0,
                             'existing shard differs' if occupied else '')
                    publish.assert_called_once()
                original_dir = moved / 'shards'
                published, = original_dir.iterdir()
                self.assertEqual(published.name, shard.name)
                self.assertEqual(published.read_bytes(), b'original shard\n' if occupied else source.read_bytes())
                if occupied:
                    self.assertTrue(os.path.samestat(original, published.stat()))
                replacement, = replacements
                self.assertEqual(list(destination.iterdir()), [replacement])
                self.assertEqual(replacement.read_bytes(), b'unrelated file\n')

    def test_missing_and_overlapping_shards(self):
        self.prepare_inputs()
        good = self.shard.read_bytes()
        self.shard.unlink()
        self.refuse_before_merge('shard-1.json')
        for fault in ('duplicate', 'shifted', 'boolean'):
            with self.subTest(fault=fault):
                shard = parse_json(good)
                if fault == 'boolean':
                    shard['points'][0][0] = False
                elif fault == 'duplicate':
                    shard['points'][0] = shard['points'][1]
                else:
                    shard['points'][0][0] = 3
                write_json(self.shard, shard)
                self.refuse_before_merge('point coverage differs')

    def test_drifting_shard_provenance(self):
        self.prepare_inputs()
        good = self.shard.read_bytes()
        for field in ('layout_sha256', 'thkox_sha256', 'ngspice_version', 'tool_lock_sha256', 'decks', 'pex_sha256',
                      'characterizer_sha256', 'frozen_sha', 'rc_corner', 'core_corner'):
            with self.subTest(field=field):
                shard = parse_json(good)
                source = shard['provenance']
                deck = source['decks']['IO_UP']
                if field == 'layout_sha256':
                    deck[field] = ('1' if deck[field][0] == '0' else '0') + deck[field][1:]
                elif field == 'decks':
                    del source['decks']['IO_UP']
                elif field == 'pex_sha256':
                    deck[field] = 'invalid'
                else:
                    source[field] += '0'
                write_json(self.shard, shard)
                self.refuse_before_merge('SHA-256' if field == 'pex_sha256' else
                                         'extraction deck set' if field == 'decks' else 'provenance')

    def test_thin_oxide_limit_and_metric_types(self):
        self.prepare_inputs()
        good = self.shard.read_bytes()
        for value in (1.1001, -0.01, True):
            with self.subTest(value=value):
                shard = parse_json(good)
                shard['points'][0][3]['peak_thin_voltage_v'] = value
                write_json(self.shard, shard)
                self.refuse_before_merge('thin-oxide' if value == 1.1001 else 'characterization value')

    def test_round_trip_with_independent_reports(self):
        self.prepare_inputs()
        with patch.object(pex.closure, 'pex_inputs', wraps=pex.closure.pex_inputs) as intake:
            self.reduce_cli(reports=True)
            self.cli(verify_args(self.plan, self.reduced))
        self.assertEqual(intake.call_count, 2)
        paths = tuple(self.corner / name for name in (pex.LIBERTY, pex.CHARACTERIZATION, 'extracted.json', 'sta.json'))
        accepted = pex.closure.pex_inputs(*paths)
        self.assertEqual(accepted.run_id, RUN_ID)
        self.assertEqual(accepted.probes, PROBES)
        self.assertEqual(accepted.characterization['liberty_sha256'], sha256(accepted.liberty))
        self.assertEqual(len(accepted.characterization['shard_pex_sha256']), 2)
        decks = accepted.characterization['provenance']['decks']
        self.assertTrue(all('pex_sha256' not in deck for deck in decks.values()))
        for kind in pex.REPORT_KINDS:
            source = self.root / f'{kind}-input.json'
            expected = {key: value for key, value in read_json(source).items() if key in check.RELEASE_REPORT_FIELDS}
            self.assertEqual(parse_json(accepted.reports[kind].payload), expected)
            self.assertEqual((self.corner / pex.BOUND_REPORTS[kind]).read_bytes(), source.read_bytes())
        self.assertEqual((self.corner / pex.VERIFICATION_RECEIPT).read_bytes(),
                         (self.root / pex.VERIFICATION_RECEIPT).read_bytes())
        self.assertEqual(set(path.name for path in self.corner.iterdir()),
                         {*pex.REPORT_FILES, pex.LIBERTY, pex.CHARACTERIZATION, 'shard-0.json', 'shard-1.json'})
        self.assertEqual(read_json(self.reduced / pex.MANIFEST)['descriptors_status'], pex.VERIFIED)

    def test_descriptor_tampering_and_partial_flags(self):
        self.prepare_inputs()
        with patch.object(lib, 'characterize') as characterize:
            args = reduce_args(self.root, self.plan, self.reduced, reports=True)
            index = args.index('--verification-receipt')
            del args[index:index + 2]
            self.cli(args, 2, 'all five')
            self.reduce_cli('--held-out', 'null', expected=2, diagnostic='--held-out')
        characterize.assert_not_called()
        self.reduce_cli(reports=True)
        for name, anchor in (('extracted.json', 'characterization_sha256'), ('sta.json', 'sha256')):
            with self.subTest(name=name):
                path = self.corner / name
                original = read_json(path)
                changed = '1' if original[anchor][0] == '0' else '0'
                write_json(path, original | {anchor: changed + original[anchor][1:]})
                self.refresh_reduce_manifest()
                self.cli(verify_args(self.plan, self.reduced), 2, 'descriptor differs')
                write_json(path, original)

    def test_verification_receipt_requires_pass_and_exact_target(self):
        self.prepare_inputs()
        self.reduce_cli(reports=True)
        source = self.root / pex.VERIFICATION_RECEIPT
        stored = self.corner / pex.VERIFICATION_RECEIPT
        original = read_json(source)
        refused = self.root / 'refused-reduction'
        faults = [(original | {'status': False}, 'expected a passing native check'),
                  (original | {'status': 2, 'code': 'invalid_evidence'}, 'expected a passing native check'),
                  (original | {'code': 'semantic_failure'}, 'expected a passing native check')]
        for field in sorted(check.REPORT_BINDING_FIELDS):
            details = original['details'].copy()
            del details[field]
            faults.append((original | {'details': details}, f'{field} differs from reduced corner'))
        for receipt, diagnostic in faults:
            with self.subTest(diagnostic=diagnostic):
                write_json(source, receipt)
                self.reduce_cli('--out', str(refused), reports=True, expected=2, diagnostic=diagnostic)
                self.assertFalse(refused.exists())
                write_json(stored, receipt)
                self.refresh_reduce_manifest()
                self.cli(verify_args(self.plan, self.reduced), 2, diagnostic)
        stored.unlink()
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced), 2, 'inventory differs')

    def test_report_corner_and_anchors(self):
        self.prepare_inputs(corners=('tt:typ', 'ss:typ'))
        self.reduce_cli(reports=True, expected=2, diagnostic='single target corner')
        report = self.root / 'sta-input.json'
        original = report.read_bytes()
        for field in ('kind', 'run_id', 'tool_lock_sha256', 'plan_sha256', 'kit_sha256', 'data',
                      'core_corner', 'grid_value'):
            with self.subTest(field=field):
                payload = parse_json(original)
                diagnostic = ''
                if field == 'core_corner':
                    for row in payload['data']['grid']:
                        row[0] = 'ss'
                    diagnostic = 'report core corner differs'
                elif field == 'grid_value':
                    payload['data']['grid'][0][-1] += 1
                    diagnostic = 'report grid observations differ'
                else:
                    payload[field] = {} if field == 'data' else HEX
                write_json(report, payload)
                self.reduce_cli('--corner', 'tt:typ', reports=True, expected=2, diagnostic=diagnostic)
                self.assertFalse(self.reduced.exists())
        report.write_bytes(original)
        self.reduce_cli('--corner', 'tt:typ', reports=True)
        self.cli(verify_args(self.plan, self.reduced))

    def test_typ_reports_cannot_verify_min_reduction(self):
        self.prepare_inputs(corners=('tt:typ', 'tt:min'))
        sources = {kind: self.root / f'{kind}-input.json' for kind in pex.REPORT_KINDS}
        typ_reports = {kind: path.read_bytes() for kind, path in sources.items()}
        fixture_reports(self.root, self.plan, 'tt:min')
        self.reduce_cli('--corner', 'tt:min', reports=True)
        self.cli(verify_args(self.plan, self.reduced))
        self.assertEqual(read_json(self.reduced / pex.MANIFEST)['descriptors_status'], pex.VERIFIED)

        refused = self.root / 'refused-reduction'
        corner = self.reduced / 'tt_min'
        for kind, source in sources.items():
            good = source.read_bytes()
            typ = typ_reports[kind]
            min_fields = {key: value for key, value in parse_json(good).items() if key in check.REPORT_BINDING_FIELDS}
            typ_legacy = {key: value for key, value in parse_json(typ).items() if key in check.RELEASE_REPORT_FIELDS}
            typ_payload = pex.json_bytes(typ_legacy)
            forged_outer = pex.json_bytes(min_fields | {'report': typ_payload.decode()})
            forged_report = pex.json_bytes(parse_json(typ) | min_fields)
            bound = corner / pex.BOUND_REPORTS[kind]
            release_report = corner / f'{kind}-report.json'
            descriptor = corner / f'{kind}.json'
            original_release, original_descriptor = release_report.read_bytes(), descriptor.read_bytes()
            faults = ((typ, 'rc_corner differs'), (forged_outer, 'unknown keys'),
                      (forged_report, 'report grid observations differ'))
            for payload, diagnostic in faults:
                with self.subTest(kind=kind, diagnostic=diagnostic):
                    source.write_bytes(payload)
                    self.reduce_cli('--corner', 'tt:min', '--out', str(refused), reports=True, expected=2,
                                    diagnostic=diagnostic)
                    self.assertFalse(refused.exists())
                    bound.write_bytes(payload)
                    release_report.write_bytes(typ_payload)
                    write_json(descriptor, parse_json(original_descriptor) | {'sha256': sha256(typ_payload)})
                    self.refresh_reduce_manifest()
                    self.cli(verify_args(self.plan, self.reduced), 2, diagnostic)
            source.write_bytes(good)
            bound.write_bytes(good)
            release_report.write_bytes(original_release)
            descriptor.write_bytes(original_descriptor)
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced))

    def test_independent_report_requires_exact_target_digests_and_corner(self):
        self.prepare_inputs()
        self.reduce_cli(reports=True)
        refused = self.root / 'refused-reduction'
        for kind in pex.REPORT_KINDS:
            source = self.root / f'{kind}-input.json'
            bound = self.corner / pex.BOUND_REPORTS[kind]
            original = read_json(source)
            faults = [(field, None) for field in ('rc_corner', 'characterization_sha256', 'liberty_sha256')]
            for field in ('characterization_sha256', 'liberty_sha256'):
                digest = original[field]
                faults.append((field, ('1' if digest[0] == '0' else '0') + digest[1:]))
            for field, value in faults:
                with self.subTest(kind=kind, field=field, value=value):
                    altered = original.copy()
                    if value is None:
                        del altered[field]
                    else:
                        altered[field] = value
                    diagnostic = (f'{kind} native report has missing keys [{field!r}]' if value is None
                                  else f'{kind} native report: {field} differs')
                    write_json(source, altered)
                    self.reduce_cli('--out', str(refused), reports=True, expected=2, diagnostic=diagnostic)
                    self.assertFalse(refused.exists())
                    write_json(bound, altered)
                    self.refresh_reduce_manifest()
                    self.cli(verify_args(self.plan, self.reduced), 2, diagnostic)
            write_json(source, original)
            write_json(bound, original)
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced))

    def test_rebound_typ_reports_with_identical_grid_fail_receipt_binding(self):
        self.prepare_inputs(corners=('tt:typ', 'tt:min'), min_grid_offset=0)
        sources = {kind: self.root / f'{kind}-input.json' for kind in pex.REPORT_KINDS}
        typ_reports = {kind: read_json(path) for kind, path in sources.items()}
        fixture_reports(self.root, self.plan, 'tt:min', held_out_ps=12.0)
        self.reduce_cli('--corner', 'tt:min', reports=True)
        self.cli(verify_args(self.plan, self.reduced))
        refused = self.root / 'refused-reduction'
        corner = self.reduced / 'tt_min'
        for kind, source in sources.items():
            with self.subTest(kind=kind):
                original = source.read_bytes()
                minimum = parse_json(original)
                typical = typ_reports[kind]
                self.assertEqual(len(typical['data']['grid']), 288)
                self.assertEqual(typical['data']['grid'], minimum['data']['grid'])
                for report, expected in ((typical, 10.0), (minimum, 12.0)):
                    rows = report['data']['held_out']
                    self.assertEqual(len(rows), 32)
                    self.assertEqual({row[-1] for row in rows}, {expected})
                forged = typical | {field: minimum[field] for field in check.REPORT_BINDING_FIELDS}
                write_json(source, forged)
                diagnostic = f'{kind}_report_sha256 differs from report bytes'
                self.reduce_cli('--corner', 'tt:min', '--out', str(refused), reports=True, expected=2,
                                diagnostic=diagnostic)
                self.assertFalse(refused.exists())

                bound = corner / pex.BOUND_REPORTS[kind]
                release = corner / f'{kind}-report.json'
                descriptor = corner / f'{kind}.json'
                original_release, original_descriptor = release.read_bytes(), descriptor.read_bytes()
                write_json(bound, forged)
                write_json(release, {key: forged[key] for key in check.RELEASE_REPORT_FIELDS})
                write_json(descriptor, read_json(descriptor) | {'sha256': sha256(release.read_bytes())})
                self.refresh_reduce_manifest()
                self.cli(verify_args(self.plan, self.reduced), 2, diagnostic)
                source.write_bytes(original)
                bound.write_bytes(original)
                release.write_bytes(original_release)
                descriptor.write_bytes(original_descriptor)
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced))

    def test_held_out_probes_are_unique_interior_and_off_grid(self):
        self.prepare_inputs()
        faults = (
            ([[60, 35], [60, 35]], 'duplicate held-out probes'),
            ([[80, 50]], 'invalid held-out coordinates'),
            ([[40, 35]], 'invalid held-out coordinates'),
            ([[60, 101]], 'invalid held-out coordinates'),
        )
        for probes, diagnostic in faults:
            with self.subTest(probes=probes):
                self.reduce_cli('--held-out', pex.json_bytes(probes).decode(), reports=True,
                                expected=2, diagnostic=diagnostic)
                self.assertFalse(self.reduced.exists())
                self.assertEqual(list(self.root.glob('.io-pex-*')), [])

        self.reduce_cli(reports=True)
        path = self.corner / 'extracted.json'
        descriptor = read_json(path)
        for probes, diagnostic in faults:
            with self.subTest(probes=probes):
                write_json(path, descriptor | {'held_out': probes})
                self.refresh_reduce_manifest()
                self.cli(verify_args(self.plan, self.reduced), 2, diagnostic)

    def test_held_out_coordinates_match_each_report(self):
        self.prepare_inputs(grid='full')
        # A probe can use an axis value as long as the pair is off grid.
        self.reduce_cli(reports=True)
        self.cli(verify_args(self.plan, self.reduced))
        refused = self.root / 'refused-reduction'
        for kind in pex.REPORT_KINDS:
            source = self.root / f'{kind}-input.json'
            bound = self.corner / pex.BOUND_REPORTS[kind]
            original = source.read_bytes()
            for fault in ('missing', 'changed', 'extra', 'missing-row', 'duplicate-row', 'different-table',
                          'exact-decimal', 'boolean-coordinate', 'non-finite', 'duplicate-key'):
                with self.subTest(kind=kind, fault=fault):
                    altered = parse_json(original)
                    rows = altered['data']['held_out']
                    self.assertEqual(len(rows), 32)
                    diagnostic = f'{kind}: report held-out coordinates differ'
                    if fault == 'missing':
                        rows.clear()
                    elif fault == 'changed':
                        for row in rows:
                            row[7] = 36
                    elif fault == 'extra':
                        rows.append(rows[0][:7] + [36, rows[0][8]])
                    elif fault == 'missing-row':
                        rows.pop()
                        diagnostic = f'{kind}: report held-out observations differ'
                    elif fault == 'duplicate-row':
                        rows.append(rows[0])
                        diagnostic = f'{kind}.held_out: duplicate observation'
                    elif fault == 'different-table':
                        rows[0][5] = 'unexpected_metric'
                        diagnostic = f'{kind}: report held-out observations differ'
                    elif fault == 'boolean-coordinate':
                        rows[0][7] = True
                        diagnostic = f'{kind}.held_out: expected a finite decimal number'
                    elif fault == 'non-finite':
                        rows[0][7] = 'coordinate'
                        diagnostic = f'{kind}: non-finite JSON number'
                    elif fault == 'exact-decimal':
                        rows[0][7] = 'coordinate'
                    raw = pex.json_bytes(altered)
                    if fault == 'exact-decimal':
                        raw = raw.replace(b'"coordinate"', b'35.000000000000001')
                    elif fault == 'non-finite':
                        raw = raw.replace(b'"coordinate"', b'Infinity')
                    elif fault == 'duplicate-key':
                        raw = b'{"kind":null,' + raw[1:]
                        diagnostic = f'{kind}: duplicate JSON key'
                    source.write_bytes(raw)
                    with patch.object(lib, 'prepare', fixture_prepare):
                        self.cli(reduce_args(self.root, self.plan, refused, reports=True), 2, diagnostic)
                    self.assertFalse(refused.exists())
                    bound.write_bytes(raw)
                    self.refresh_reduce_manifest()
                    self.cli(verify_args(self.plan, self.reduced), 2, diagnostic)
            source.write_bytes(original)
            bound.write_bytes(original)
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced))

    def test_exact_decimal_probe_survives_descriptor_round_trip(self):
        self.prepare_inputs()
        probe = '35.000000000000001'
        self.reduce_cli('--held-out', f'[[60,{probe}]]', reports=True, expected=2,
                        diagnostic='extracted: report held-out coordinates differ')
        receipt_path = self.root / pex.VERIFICATION_RECEIPT
        receipt = read_json(receipt_path)
        for kind in pex.REPORT_KINDS:
            source = self.root / f'{kind}-input.json'
            report = read_json(source)
            for row in report['data']['held_out']:
                row[7] = 'coordinate'
            payload = pex.json_bytes(report).replace(b'"coordinate"', probe.encode())
            source.write_bytes(payload)
            receipt['details'][f'{kind}_report_sha256'] = sha256(payload)
        write_json(receipt_path, receipt)
        self.reduce_cli('--held-out', f'[[60,{probe}]]', reports=True)
        self.assertIn(f'[[60,{probe}]]'.encode(), (self.corner / 'extracted.json').read_bytes())
        for kind in pex.REPORT_KINDS:
            self.assertIn(probe.encode(), (self.corner / f'{kind}-report.json').read_bytes())
        self.cli(verify_args(self.plan, self.reduced))

    def test_multi_corner_merge_and_pending_reports(self):
        self.prepare_inputs(corners=('tt:typ', 'ss:max'), count=3)
        missing = self.shard_path(2)
        original = missing.read_bytes()
        missing.unlink()
        self.refuse_before_merge('shard-2.json')
        missing.write_bytes(original)
        self.reduce_cli()
        self.cli(verify_args(self.plan, self.reduced))
        manifest = read_json(self.reduced / pex.MANIFEST)
        self.assertEqual(manifest['corners'], ['ss:max', 'tt:typ'])
        self.assertEqual(manifest['descriptors_status'], pex.PENDING)
        self.assertEqual(len(manifest['files']), 10)

    def test_three_corner_plan_accepts_only_one_or_all_corners(self):
        corners = ['ff:min', 'ss:max', 'tt:typ']
        self.prepare_inputs(corners=corners)
        single = self.root / 'single'
        with patch.object(lib, 'prepare', fixture_prepare):
            self.cli(reduce_args(self.root, self.plan, single, '--corner', 'ss:max'))
        self.assertEqual(read_json(single / pex.MANIFEST)['corners'], ['ss:max'])
        self.cli(verify_args(self.plan, single))

        self.reduce_cli()
        manifest_path = self.reduced / pex.MANIFEST
        manifest = read_json(manifest_path)
        self.assertEqual(manifest['corners'], corners)
        self.cli(verify_args(self.plan, self.reduced))

        shutil.rmtree(self.reduced / 'ff_min')
        write_json(manifest_path, manifest | {'corners': corners[1:]})
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced), 2, 'invalid reduction corners')

    def test_refreshed_manifest_cannot_rebind_liberty_or_queue(self):
        self.prepare_inputs()
        self.reduce_cli()
        liberty = self.corner / pex.LIBERTY
        original = liberty.read_bytes()
        altered = original.replace(b'Predictive', b'predictive', 1)
        self.assertNotEqual(altered, original)
        liberty.write_bytes(altered)
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced), 2, 'merged Liberty digest differs')
        char_path = self.corner / pex.CHARACTERIZATION
        record = read_json(char_path)
        write_json(char_path, record | {'liberty_sha256': sha256(liberty.read_bytes())})
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced), 2, 'merged Liberty content differs')

        queue = self.plan / 'wq-shards.jsonl'
        rows = [parse_json(line) for line in queue.read_bytes().splitlines()]
        rows[0]['threads'] += 1
        queue.write_bytes(b''.join(map(pex.json_bytes, rows)))
        self.refresh_plan_manifest()
        self.cli(verify_args(self.plan), 2, 'queue rows differ')

    def test_extra_files_even_with_refreshed_inventories(self):
        self.prepare_inputs()
        self.reduce_cli()
        extra = self.plan / 'extra.json'
        extra.write_bytes(b'{}')
        manifest_path = self.plan / 'plan-manifest.json'
        manifest = read_json(manifest_path)
        manifest['files'][extra.name] = sha256(extra.read_bytes())
        write_json(manifest_path, manifest)
        self.cli(verify_args(self.plan), 2, 'inventory differs')
        extra.unlink()
        del manifest['files'][extra.name]
        write_json(manifest_path, manifest)
        (self.corner / 'extra.json').write_bytes(b'{}')
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced), 2, 'inventory differs')
        (self.corner / 'extra.json').unlink()
        (self.corner / 'empty').mkdir()
        self.refresh_reduce_manifest()
        self.cli(verify_args(self.plan, self.reduced), 2, 'inventory differs')

    def test_symlinks_and_special_files_are_refused(self):
        self.prepare_inputs()
        self.reduce_cli()
        link = self.root / 'link'
        link.symlink_to(self.plan, target_is_directory=True)
        self.cli(verify_args(link / '..' / self.plan.name), 2, 'symlink path component')
        for path, args, diagnostic in ((self.plan / 'plan.json', verify_args(self.plan), 'plan.json'),
                                       (self.shard, reduce_args(self.root, self.plan, self.root / 'other'), 'shard-1'),
                                       (self.corner / pex.LIBERTY, verify_args(self.plan, self.reduced), pex.LIBERTY)):
            original = path.with_suffix('.original')
            # Keep the symlink's target outside the sealed directory inventory.
            displaced = self.root / original.name
            path.rename(displaced)
            path.symlink_to(displaced)
            self.cli(args, 2, diagnostic)
            path.unlink()
            os.mkfifo(path)
            self.cli(args, 2, 'regular file')
            path.unlink()
            displaced.rename(path)

    def test_existing_and_concurrent_destinations_preserved(self):
        self.prepare_inputs()
        original = (self.plan / 'plan.json').read_bytes()
        with self.assertRaises(FileExistsError):
            pex.plan(self.plan, frozen_sha=FROZEN, shard_count=3, work_dir=str(self.root))
        self.assertEqual((self.plan / 'plan.json').read_bytes(), original)
        rename = pex.rename_noreplace

        def concurrent_destination(source_parent, source, destination_parent, destination):
            os.mkdir(destination, dir_fd=destination_parent)
            (self.root / destination / 'retained').write_bytes(b'other writer')
            rename(source_parent, source, destination_parent, destination)

        with patch.object(pex, 'rename_noreplace', side_effect=concurrent_destination):
            self.reduce_cli(expected=2, diagnostic='File exists')
        self.assertEqual(list(self.reduced.iterdir()), [self.reduced / 'retained'])
        self.assertEqual((self.reduced / 'retained').read_bytes(), b'other writer')
        self.assertEqual(list(self.root.glob('.io-pex-*')), [])

    def test_existing_reduction_preserved_when_outer_root_moves_during_merge(self):
        self.prepare_inputs()
        parent = self.root / 'outer'
        out = parent / 'reduced'
        previous = out / 'tt_typ'
        parent.mkdir(mode=0o700)
        out.mkdir(mode=0o700)
        previous.mkdir(mode=0o700)
        for shard in self.shard.parent.iterdir():
            shutil.copyfile(shard, previous / shard.name)
        sealed = {pex.LIBERTY: b'previous Liberty', pex.CHARACTERIZATION: b'previous characterization'}
        for name, raw in sealed.items():
            (previous / name).write_bytes(raw)
        moved = self.temp_base / 'moved-stage'
        merge_roots = []

        def move_outer(cfg, work, model, *, merge):
            # characterize has resolved its output path by the time it calls prepare.
            merge_roots.append((work.parent, stat.S_IMODE(work.parent.stat().st_mode)))
            self.assertEqual(list(parent.iterdir()), [out])
            stage, = self.temp_base.glob('.io-pex-*')
            stage.rename(moved)
            (stage / 'payload').mkdir(parents=True)
            (stage / 'payload' / 'tt_typ').symlink_to(previous, target_is_directory=True)
            return fixture_prepare(cfg, work, model, merge=merge)

        with patch.object(lib, 'prepare', side_effect=move_outer):
            self.cli(reduce_args(self.root, self.plan, out), 2, 'staging directory changed')
        self.assertEqual({name: (previous / name).read_bytes() for name in sealed}, sealed)
        (work, mode), = merge_roots
        self.assertFalse(work.is_relative_to(parent))
        self.assertEqual(mode, 0o700)
        self.assertFalse(work.exists())
        self.assertFalse(moved.exists())
        replacement, = self.temp_base.glob('.io-pex-*')
        self.assertEqual((replacement / 'payload' / 'tt_typ').readlink(), previous)

    def test_successful_reduction_survives_outer_root_replacement_during_cleanup(self):
        self.prepare_inputs()
        rmdir = os.rmdir
        moved = self.temp_base / 'moved-stage'
        foreign = []

        def replace_before_rmdir(name, *, dir_fd=None):
            if dir_fd is not None and name.startswith('.io-pex-'):
                self.assertTrue(self.reduced.is_dir())
                with pex.directory(self.root) as other:
                    with self.assertRaises(BlockingIOError):
                        pex.fcntl.flock(other, pex.fcntl.LOCK_EX | pex.fcntl.LOCK_NB)
                stage = self.temp_base / name
                stage.rename(moved)
                stage.mkdir()
                retained = stage / 'retained'
                retained.write_bytes(b'other writer')
                foreign.append(retained)
            rmdir(name, dir_fd=dir_fd)

        with patch.object(pex.os, 'rmdir', side_effect=replace_before_rmdir):
            self.reduce_cli()
        retained, = foreign
        self.assertEqual(retained.read_bytes(), b'other writer')
        self.assertEqual(list(moved.iterdir()), [])
        self.cli(verify_args(self.plan, self.reduced))

    def test_publication_cleanup_preserves_empty_foreign_directory_and_payload_inode(self):
        self.prepare_inputs()
        rmdir = os.rmdir
        rename = pex.rename_noreplace
        displaced = self.root / 'displaced'
        foreign, published = [], []

        def capture_payload(source_parent, source, destination_parent, destination):
            published.append(os.stat(source, dir_fd=source_parent, follow_symlinks=False))
            rename(source_parent, source, destination_parent, destination)

        def install_foreign(name, *, dir_fd=None):
            if dir_fd is not None and name.startswith('.io-pex-'):
                self.assertTrue(self.reduced.is_dir())
                location = self.root / name
                if location.exists():
                    location.rename(displaced)
                location.mkdir()
                foreign.append((location, location.stat()))
            rmdir(name, dir_fd=dir_fd)

        with (patch.object(pex, 'rename_noreplace', side_effect=capture_payload),
              patch.object(pex.os, 'rmdir', side_effect=install_foreign)):
            self.reduce_cli()
        (location, identity), = foreign
        payload, = published
        self.assertTrue(os.path.samestat(identity, location.stat()))
        self.assertEqual(list(location.iterdir()), [])
        self.assertTrue(os.path.samestat(payload, self.reduced.stat()))
        self.assertFalse(displaced.exists())
        self.assertEqual(list(self.temp_base.iterdir()), [])
        self.cli(verify_args(self.plan, self.reduced))

    def test_cross_filesystem_staging_cleans_inside_pinned_private_base(self):
        self.prepare_inputs()
        self.root.chmod(stat.S_ISGID | 0o700)
        fstat = os.fstat
        rmdir = os.rmdir
        rename = pex.rename_noreplace
        temp = self.temp_base.stat()
        displaced = self.root / 'displaced'
        foreign, published = [], []

        def different_temp_device(fd):
            info = fstat(fd)
            if os.path.samestat(info, temp):
                fields = list(info)
                fields[2] += 1
                return os.stat_result(fields)
            return info

        def capture_payload(source_parent, source, destination_parent, destination):
            published.append(os.stat(source, dir_fd=source_parent, follow_symlinks=False))
            rename(source_parent, source, destination_parent, destination)

        def replace_private_base(name, *, dir_fd=None):
            if dir_fd is not None and name.startswith('.io-pex-'):
                base, = self.root.glob('.io-pex-*')
                self.assertTrue(os.path.samestat(base.stat(), fstat(dir_fd)))
                self.assertEqual(stat.S_IMODE(base.stat().st_mode), 0o700)
                base.rename(displaced)
                base.mkdir()
                foreign.append((base, base.stat()))
            rmdir(name, dir_fd=dir_fd)

        with (patch.object(pex.os, 'fstat', new=different_temp_device),
              patch.object(pex, 'rename_noreplace', side_effect=capture_payload),
              patch.object(pex.os, 'rmdir', side_effect=replace_private_base)):
            self.reduce_cli()
        (location, identity), = foreign
        payload, = published
        self.assertTrue(os.path.samestat(identity, location.stat()))
        self.assertEqual(list(location.iterdir()), [])
        self.assertEqual(list(displaced.iterdir()), [])
        self.assertTrue(os.path.samestat(payload, self.reduced.stat()))
        self.cli(verify_args(self.plan, self.reduced))

    def test_equal_device_distinct_mounts_stage_next_to_destination(self):
        temp = self.temp_base.stat()
        self.assertEqual(temp.st_dev, self.root.stat().st_dev)

        def mount_id(fd):
            return '2' if os.path.samestat(os.fstat(fd), temp) else '1'

        with patch.object(pex, 'mount_id', side_effect=mount_id):
            self.prepare_inputs()
            self.reduce_cli()
        base, = self.root.glob('.io-pex-staging-*')
        self.assertEqual(list(base.iterdir()), [])
        self.assertEqual(list(self.temp_base.iterdir()), [])
        self.cli(verify_args(self.plan, self.reduced))

    def test_persistent_staging_base_cannot_be_the_output_parent(self):
        self.prepare_inputs()
        self.temp_base.chmod(0o755)
        parent = self.temp_base / f'.io-pex-staging-{os.geteuid()}'
        parent.mkdir(mode=0o700)
        out = parent / 'reduced'
        displaced = parent / 'displaced'
        rmdir = os.rmdir
        rename = pex.rename_noreplace
        bases, foreign, published = [], [], []

        def capture_payload(source_parent, source, destination_parent, destination):
            verified_parent, verified_name, payload = check.call_args.args
            self.assertEqual((verified_parent, verified_name), (source_parent, source))
            published.append(payload)
            rename(source_parent, source, destination_parent, destination)

        def install_foreign(name, *, dir_fd=None):
            if dir_fd is not None and name.startswith('.io-pex-'):
                self.assertTrue(out.is_dir())
                bases.append(os.fstat(dir_fd))
                location = parent / name
                if location.exists():
                    location.rename(displaced)
                location.mkdir(mode=0o700)
                foreign.append((location, location.stat()))
            rmdir(name, dir_fd=dir_fd)

        with (patch.object(lib, 'prepare', fixture_prepare),
              patch.object(pex, 'staging_identity', wraps=pex.staging_identity) as check,
              patch.object(pex, 'rename_noreplace', side_effect=capture_payload),
              patch.object(pex.os, 'rmdir', side_effect=install_foreign)):
            self.cli(reduce_args(self.root, self.plan, out))
        base, = bases
        self.assertFalse(os.path.samestat(base, parent.stat()))
        (location, identity), = foreign
        self.assertTrue(os.path.samestat(identity, location.stat()))
        self.assertEqual(list(location.iterdir()), [])
        payload, = published
        self.assertTrue(os.path.samestat(payload, out.stat()))
        self.assertFalse(displaced.exists())
        self.cli(verify_args(self.plan, out))

    def test_sticky_temp_base_preserves_occupied_staging_name(self):
        self.prepare_inputs()
        for kind in ('file', 'symlink', 'public-directory'):
            with self.subTest(kind=kind):
                base = self.temp_base / kind
                base.mkdir(mode=0o700)
                base.chmod(0o1777)
                occupied = base / f'.io-pex-staging-{os.geteuid()}'
                target = base / 'target'
                target.write_bytes(b'other writer')
                if kind == 'file':
                    occupied.write_bytes(b'occupied')
                elif kind == 'symlink':
                    occupied.symlink_to(target)
                else:
                    occupied.mkdir(mode=0o755)
                identity = occupied.lstat()
                plan = self.root / f'plan-{kind}'
                out = self.root / f'reduced-{kind}'
                with (patch.dict(os.environ, TMPDIR=str(base)), patch.object(lib, 'prepare', fixture_prepare),
                      patch.object(pex, 'sticky_staging_base', wraps=pex.sticky_staging_base) as fallback):
                    self.cli(plan_args(plan))
                    self.cli(reduce_args(self.root, plan, out))
                self.assertEqual(fallback.call_count, 2)
                self.cli(verify_args(plan, out))
                self.assertEqual(set(base.iterdir()), {occupied, target})
                self.assertTrue(os.path.samestat(identity, occupied.lstat()))
                self.assertEqual(identity.st_mode, occupied.lstat().st_mode)
                self.assertEqual(target.read_bytes(), b'other writer')
                if kind == 'file':
                    self.assertEqual(occupied.read_bytes(), b'occupied')
                elif kind == 'symlink':
                    self.assertEqual(occupied.readlink(), target)
                else:
                    self.assertEqual(list(occupied.iterdir()), [])

    def test_sticky_temp_base_cannot_be_an_output_parent(self):
        self.prepare_inputs()
        self.temp_base.chmod(0o1777)
        occupied = self.temp_base / f'.io-pex-staging-{os.geteuid()}'
        occupied.write_bytes(b'occupied')
        identity = occupied.stat()
        plan = self.temp_base / 'plan'
        out = self.temp_base / 'reduced'
        args = reduce_args(self.root, self.plan, out)
        self.cli(args, 2, 'set TMPDIR outside the output parent for merge')
        with (patch.dict(os.environ, TMPDIR=str(self.root)), patch.object(lib, 'characterize') as characterize,
              patch.object(pex, 'rename_noreplace', wraps=pex.rename_noreplace) as rename):
            self.cli(plan_args(plan), 2, 'untrusted output parent')
            self.cli(args, 2, 'untrusted output parent')
            characterize.assert_not_called()
            rename.assert_not_called()
        self.assertEqual(list(self.temp_base.iterdir()), [occupied])
        self.assertTrue(os.path.samestat(identity, occupied.stat()))
        self.assertEqual(occupied.read_bytes(), b'occupied')

    def test_scratch_base_and_ancestors_must_have_trusted_permissions(self):
        self.prepare_inputs()
        for mode in (0o775, 0o777, 0o700, 0o1777):
            with self.subTest(mode=oct(mode)):
                base = self.temp_base / f'base-{mode:o}'
                base.mkdir(mode=0o700)
                base.chmod(mode)
                with patch.dict(os.environ, TMPDIR=str(base)):
                    if mode in (0o775, 0o777):
                        with patch.object(pex, 'is_private_upg', return_value=False):
                            self.refuse_before_merge(f'untrusted temporary directory component: {base.name}')
                    else:
                        out = self.root / base.name
                        with patch.object(lib, 'prepare', fixture_prepare):
                            self.cli(reduce_args(self.root, self.plan, out))
                        self.cli(verify_args(self.plan, out))

        ancestor = self.temp_base / 'group-writable-ancestor'
        base = ancestor / 'private'
        ancestor.mkdir(mode=0o700)
        base.mkdir(mode=0o700)
        ancestor.chmod(0o775)
        with patch.dict(os.environ, TMPDIR=str(base)), patch.object(pex, 'is_private_upg', return_value=False):
            self.refuse_before_merge(f'untrusted temporary directory component: {ancestor.name}')

        ancestor.chmod(0o700)
        owner = ancestor.stat()
        fstat = os.fstat

        def foreign_owner(fd):
            info = fstat(fd)
            if os.path.samestat(info, owner):
                fields = list(info)
                fields[4] = os.geteuid() + 1
                return os.stat_result(fields)
            return info

        with (patch.dict(os.environ, TMPDIR=str(base)), patch.object(pex.os, 'fstat', new=foreign_owner)):
            self.refuse_before_merge(f'untrusted temporary directory component: {ancestor.name}')

    def test_output_parent_must_be_owned_and_protected(self):
        for mode in (0o775, 0o777, 0o1777):
            with self.subTest(mode=oct(mode)):
                self.root.chmod(mode)
                out = self.root / f'plan-{mode:o}'
                with patch.object(pex, 'is_private_upg', return_value=False):
                    self.cli(plan_args(out), 2, 'untrusted output parent')
                self.assertFalse(out.exists())
                self.assertEqual(list(self.root.glob('.io-pex-*')), [])

    def test_output_parent_ancestors_must_be_trusted(self):
        self.prepare_inputs()
        ancestor = self.root / 'ancestor'
        parent = ancestor / 'private'
        ancestor.mkdir(mode=0o700)
        parent.mkdir(mode=0o700)
        identity = ancestor.stat()
        fstat = os.fstat

        def foreign_owner(fd):
            info = fstat(fd)
            if os.path.samestat(info, identity):
                fields = list(info)
                fields[4] = os.geteuid() + 1
                return os.stat_result(fields)
            return info

        for mode, owner in ((0o775, patch.object(pex, 'is_private_upg', return_value=False)),
                            (0o777, nullcontext()), (0o1777, nullcontext()),
                            (0o700, patch.object(pex.os, 'fstat', new=foreign_owner))):
            with self.subTest(mode=oct(mode)):
                ancestor.chmod(mode)
                missing = ancestor / 'missing'
                diagnostic = f'untrusted output parent component: {ancestor.name}'
                with owner, patch.object(lib, 'characterize') as characterize:
                    for destination in (parent, missing):
                        for args in (plan_args(destination / f'plan-{mode:o}'),
                                     reduce_args(self.root, self.plan, destination / f'reduced-{mode:o}')):
                            with self.subTest(command=args[0], parent=destination.name):
                                self.cli(args, 2, diagnostic)
                characterize.assert_not_called()
                self.assertEqual(list(parent.iterdir()), [])
                self.assertFalse(missing.exists())

    def test_group_writable_umask_allows_new_private_parents(self):
        previous_umask = os.umask(0o002)
        try:
            self.plan = self.root / 'new-plan-parent' / 'nested' / 'plan'
            self.reduced = self.root / 'new-reduce-parent' / 'nested' / 'reduced'
            self.prepare_inputs()
            self.reduce_cli()
            self.cli(verify_args(self.plan, self.reduced))
            for out in (self.plan, self.reduced):
                for parent in (out.parent, out.parent.parent):
                    self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o700, str(parent))

        finally:
            os.umask(previous_umask)

    def test_published_files_have_exact_permissions_under_permissive_and_restrictive_umask(self):
        (self.root / 'shards').mkdir(mode=0o700)
        for mask in (0o000, 0o077):
            with self.subTest(umask=oct(mask)):
                self.plan = self.root / f'plan-{mask:o}'
                self.reduced = self.root / f'reduced-{mask:o}'
                previous = os.umask(mask)
                try:
                    self.cli(plan_args(self.plan))
                    shard = self.shard_path(0)
                    shard.parent.parent.mkdir(mode=0o700, exist_ok=True)
                    fixture_inputs(self.root, self.plan)
                    source = self.root / 'source'
                    shard.rename(source)
                    self.cli(publish_args(source, shard.parent))
                    self.reduce_cli()
                finally:
                    os.umask(previous)
                self.cli(verify_args(self.plan, self.reduced))
                corner = self.reduced / 'tt_typ'
                self.assertEqual(stat.S_IMODE(corner.stat().st_mode), 0o755 & ~mask)
                published = [shard, *self.plan.iterdir(), *[file for file in self.reduced.rglob('*') if file.is_file()]]
                self.assertEqual(len(published), 9)
                for path in published:
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644, str(path))

    def test_private_group_writable_parent_and_ancestor(self):
        gid = os.getegid()
        user = SimpleNamespace(pw_name='caller', pw_uid=os.geteuid(), pw_gid=gid)
        ancestor = self.root / 'group-ancestor'
        parent = ancestor / 'group-parent'
        previous_umask = os.umask(0o002)
        try:
            ancestor.mkdir()
            parent.mkdir()
        finally:
            os.umask(previous_umask)
        for path in (ancestor, parent, self.temp_base):
            os.chown(path, -1, gid)
            path.chmod(0o775)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o775)
        self.plan, self.reduced = parent / 'plan', parent / 'reduced'
        with (patch.object(pex.pwd, 'getpwuid', return_value=user),
              patch.object(pex.pwd, 'getpwall', return_value=[user]),
              patch.object(pex.grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=[user.pw_name]))):
            self.prepare_inputs()
            self.reduce_cli(reports=True)
            self.cli(verify_args(self.plan, self.reduced))

            other = SimpleNamespace(pw_name='other', pw_uid=user.pw_uid + 1, pw_gid=gid)
            with patch.object(pex.pwd, 'getpwall', return_value=[user, other]):
                self.assertFalse(pex.is_private_upg(user.pw_uid, gid))
            with patch.object(pex.grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=[other.pw_name])):
                self.assertFalse(pex.is_private_upg(user.pw_uid, gid))

    def test_overflow_owner_only_allowed_on_protected_system_ancestors(self):
        root, home, system_temp = Path('/'), Path('/home'), Path('/tmp')
        missing = self.root.parent.name
        identities = {path: path.stat() for path in (root, home, system_temp, self.root)}
        fstat = os.fstat
        cases = (
            (home / missing, home, 65534, 0o755, FileNotFoundError, ''),
            (home / missing, home, 65534, 0o775, ValueError, 'component: home'),
            (home / missing, home, 65534, 0o1777, ValueError, 'component: home'),
            (home / missing, home, 12345, 0o755, ValueError, 'component: home'),
            (home / missing, root, 65534, 0o775, ValueError, 'ancestor: /'),
            (root, root, 65534, 0o755, ValueError, 'ancestor: /'),
            (home, home, 65534, 0o755, ValueError, 'component: home'),
            (self.root / missing, self.root, 65534, 0o755, ValueError, 'component: outputs'),
            (system_temp, system_temp, 65534, 0o1777, ValueError, 'component: tmp'),
            (system_temp / missing, system_temp, 65534, 0o1777, ValueError, 'component: tmp'),
            (system_temp / missing, system_temp, 0, 0o1777, FileNotFoundError, ''),
        )
        for path, changed, owner, mode, error, diagnostic in cases:
            with self.subTest(path=path, changed=changed, owner=owner, mode=oct(mode)):
                metadata = {root: (65534, 0o755), home: (65534, 0o755), changed: (owner, mode)}

                def fstat_with_fixture(fd):
                    info = fstat(fd)
                    for location, (uid, permissions) in metadata.items():
                        if os.path.samestat(info, identities[location]):
                            fields = list(info)
                            fields[0], fields[4] = stat.S_IFDIR | permissions, uid
                            return os.stat_result(fields)
                    return info

                with (patch.object(os, 'fstat', new=fstat_with_fixture),
                      self.assertRaisesRegex(error, diagnostic),
                      pex.directory(path, trusted='temporary directory')):
                    self.fail(f'unexpectedly opened {path}')

    def test_system_temp_path_requires_protected_ancestors(self):
        root, caller, overflow = Path('/'), 65532, 65534
        open_at, fstat, lstat = os.open, os.fstat, Path.lstat

        for system_temp in (Path('/tmp'), Path('/var/tmp'), Path('/dev/shm')):
            first = root / system_temp.parts[1]
            child = system_temp / 'private'

            def fixture(path):
                return self.root / path.relative_to(root)

            fixture(child).mkdir(parents=True, mode=0o700)
            identities = {root: root.stat(),
                          **{path: fixture(path).stat() for path in {first, system_temp, child}}}

            def open_fixture(name, flags, *, dir_fd=None):
                if name == first.name and dir_fd is not None and os.path.samestat(fstat(dir_fd), identities[root]):
                    return open_at(fixture(first), flags)
                return open_at(name, flags, dir_fd=dir_fd)

            def lstat_fixture(path):
                return lstat(fixture(path) if path.is_relative_to(first) else path)

            cases = (
                (child, system_temp, 0, 0o1777, None),
                (child, system_temp, caller, 0o755, None),
                (child, system_temp, 0, 0o777, system_temp),
                (child, system_temp, 12345, 0o1777, system_temp),
                (child, system_temp, overflow, 0o1777, system_temp),
                (child, system_temp, overflow, 0o755, system_temp),
                (system_temp, system_temp, 0, 0o1777, system_temp),
                (system_temp, system_temp, caller, 0o755, system_temp),
            )
            if first != system_temp:
                cases += (
                    (child, first, 0, 0o755, None),
                    (child, first, overflow, 0o755, None),
                    (child, first, overflow, 0o775, first),
                    (child, first, overflow, 0o1777, first),
                    (child, first, 12345, 0o755, first),
                )
            for target, changed, owner, mode, refused in cases:
                with self.subTest(target=target, changed=changed, owner=owner, mode=oct(mode)):
                    metadata = {root: (overflow, 0o755), first: (overflow, 0o755),
                                system_temp: (0, 0o1777), child: (caller, 0o700)}
                    metadata[changed] = (owner, mode)

                    def fstat_fixture(fd):
                        info = fstat(fd)
                        for location, (uid, permissions) in metadata.items():
                            if os.path.samestat(info, identities[location]):
                                fields = list(info)
                                fields[0], fields[4] = stat.S_IFDIR | permissions, uid
                                return os.stat_result(fields)
                        return info

                    with (patch.object(os, 'open', new=open_fixture), patch.object(Path, 'lstat', new=lstat_fixture),
                          patch.object(os, 'fstat', new=fstat_fixture),
                          patch.object(os, 'geteuid', return_value=caller)):
                        for label in ('shard destination', 'output parent'):
                            with self.subTest(label=label):
                                destination = pex.directory(target, trusted=label, owned=True)
                                if refused is None:
                                    with destination as fd:
                                        self.assertTrue(os.path.samestat(fstat(fd), identities[target]))
                                else:
                                    diagnostic = f'^untrusted {label} component: {refused.name}$'
                                    with self.assertRaisesRegex(ValueError, diagnostic), destination:
                                        self.fail(f'unexpectedly opened {target}')
                        if refused is None or target == system_temp:
                            with patch.dict(os.environ, TMPDIR=str(target)), pex.temporary_base() as (path, fd):
                                self.assertEqual(path, target)
                                self.assertTrue(os.path.samestat(fstat(fd), identities[target]))

    def test_container_sticky_workdir_requires_a_trusted_owner_and_exact_path(self):
        opt, caller, overflow = Path('/opt'), 65532, 65534
        project = opt / 'zpdk45'
        check = project / 'check'
        other = project / 'other' / 'check'

        def fixture(path):
            return self.root / path.relative_to('/')

        for workdir in (check, other):
            (fixture(workdir) / 'build' / 'tmp').mkdir(parents=True, mode=0o700)
        paths = (opt, project, project / 'other', check, other,
                 *(workdir / child for workdir in (check, other) for child in ('build', 'build/tmp')))
        identities = {Path('/'): Path('/').stat(), **{path: fixture(path).stat() for path in paths}}
        open_at, fstat, lstat, getxattr = os.open, os.fstat, Path.lstat, os.getxattr

        def open_fixture(name, flags, *, dir_fd=None):
            if name == 'opt' and dir_fd is not None and os.path.samestat(fstat(dir_fd), identities[Path('/')]):
                return open_at(fixture(opt), flags)
            return open_at(name, flags, dir_fd=dir_fd)

        def lstat_fixture(path):
            return lstat(fixture(path) if path.is_relative_to(opt) else path)

        cases = (
            (check, 0, 0, 0o1777, 0o755, False, None),
            (check, overflow, overflow, 0o1777, 0o755, False, None),
            (check, overflow, caller, 0o1777, 0o755, False, 'check'),
            (check, overflow, 12345, 0o1777, 0o755, False, 'check'),
            (check, overflow, overflow, 0o777, 0o755, False, 'check'),
            (check, overflow, overflow, 0o1777, 0o775, False, 'zpdk45'),
            (check, overflow, overflow, 0o1777, 0o755, True, 'check'),
            (other, overflow, 0, 0o1777, 0o755, False, 'check'),
        )
        for workdir, root_uid, owner, mode, parent_mode, hostile_acl, refused in cases:
            with self.subTest(workdir=workdir, root_uid=root_uid, owner=owner, mode=oct(mode),
                              parent_mode=oct(parent_mode), hostile_acl=hostile_acl):
                build, tmp = workdir / 'build', workdir / 'build' / 'tmp'
                metadata = {Path('/'): (root_uid, 0o755), opt: (root_uid, 0o755),
                            project: (root_uid, parent_mode), workdir: (owner, mode),
                            project / 'other': (caller, 0o700), build: (caller, 0o700), tmp: (caller, 0o700)}

                def fstat_fixture(fd):
                    info = fstat(fd)
                    for location, (uid, permissions) in metadata.items():
                        if os.path.samestat(info, identities[location]):
                            fields = list(info)
                            fields[0], fields[4] = stat.S_IFDIR | permissions, uid
                            return os.stat_result(fields)
                    return info

                def getxattr_fixture(fd, name):
                    if hostile_acl and os.path.samestat(fstat(fd), identities[workdir]):
                        entries = ((0x01, 7, 0xffffffff), (0x02, 7, 12345), (0x04, 7, 0xffffffff),
                                   (0x10, 7, 0xffffffff), (0x20, 7, 0xffffffff))
                        return struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
                    return getxattr(fd, name)

                with (patch.object(os, 'open', new=open_fixture), patch.object(Path, 'lstat', new=lstat_fixture),
                      patch.object(os, 'fstat', new=fstat_fixture), patch.object(os, 'geteuid', return_value=caller),
                      patch.object(os, 'getxattr', new=getxattr_fixture), patch.dict(os.environ, TMPDIR=str(tmp))):
                    output = pex.directory(build, trusted='output parent', owned=True)
                    if refused:
                        with self.assertRaisesRegex(ValueError, f'component: {refused}$'), output:
                            self.fail('unexpectedly opened output parent')
                        with self.assertRaisesRegex(ValueError, f'component: {refused}$'), pex.temporary_base():
                            self.fail('unexpectedly opened TMPDIR')
                    else:
                        with output as fd:
                            self.assertTrue(os.path.samestat(fstat(fd), identities[build]))
                        with pex.temporary_base() as (path, fd):
                            self.assertEqual(path, tmp)
                            self.assertTrue(os.path.samestat(fstat(fd), identities[tmp]))
                        with (self.assertRaisesRegex(ValueError, 'component: check$'),
                              pex.directory(workdir, trusted='output parent', owned=True)):
                            self.fail('unexpectedly opened the sticky workdir as an output parent')

    def test_owned_and_group_writable_directories_check_access_acl(self):
        identity = self.root.stat()
        getxattr = os.getxattr
        acl_user = (0x01, 7, 0xffffffff)
        acl_group = (0x04, 5, 0xffffffff)
        acl_mask = (0x10, 7, 0xffffffff)
        acl_other = (0x20, 5, 0xffffffff)
        cases = (
            (0o775, (acl_user, acl_group, acl_mask, acl_other), 0),
            (0o755, (acl_user, (0x02, 5, 12345), acl_group, acl_mask, acl_other), 2),
            (0o775, (acl_user, acl_group, (0x08, 7, 12345), acl_mask, acl_other), 2),
            (0o755, (acl_user, acl_group, (0x20, 7, 0xffffffff)), 2),
            (0o755, errno.EOPNOTSUPP, 0),
            (0o775, errno.ENOSYS, 2),
        )
        for index, (mode, acl, status) in enumerate(cases):
            with self.subTest(mode=oct(mode), acl=acl):
                self.root.chmod(mode)
                out = self.root / f'plan-acl-{index}'

                def access_acl(fd, name):
                    if not os.path.samestat(os.fstat(fd), identity):
                        return getxattr(fd, name)
                    if name == 'system.posix_acl_default':
                        raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))
                    self.assertEqual(name, 'system.posix_acl_access')
                    if isinstance(acl, int):
                        raise OSError(acl, os.strerror(acl))
                    return struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in acl)

                with (patch.object(os, 'getxattr', new=access_acl),
                      patch.object(pex, 'is_private_upg', return_value=True)):
                    self.cli(plan_args(out), status, 'untrusted output parent' if status else '')
                self.assertEqual(out.is_dir(), status == 0)

    def test_owned_directories_check_default_acl(self):
        identity = self.root.stat()
        getxattr = os.getxattr
        user = (0x01, 7, 0xffffffff)
        group = (0x04, 5, 0xffffffff)
        mask = (0x10, 5, 0xffffffff)
        other = (0x20, 5, 0xffffffff)
        group_write = (0x04, 7, 0xffffffff)
        mask_write = (0x10, 7, 0xffffffff)

        def encode(*entries):
            return struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)

        minimal = encode(user, group, other)
        cases = (
            ('missing', 0o775, True, errno.ENODATA, 0),
            ('minimal', 0o755, False, minimal, 0),
            ('named user', 0o755, False, encode(user, (0x02, 5, 12345), group, mask, other), 2),
            ('named group', 0o755, False, encode(user, group, (0x08, 5, 12345), mask, other), 2),
            ('world write', 0o755, True, encode(user, group, (0x20, 7, 0xffffffff)), 2),
            ('group write', 0o755, False, encode(user, group_write, other), 2),
            ('mask write', 0o755, False, encode(user, group, mask_write, other), 2),
            ('private group and mask write', 0o755, True, encode(user, group_write, mask_write, other), 0),
            ('short header', 0o755, False, b'\x02', 2),
            ('wrong version', 0o755, False, struct.pack('<I', 1) + minimal[4:], 2),
            ('trailing byte', 0o755, False, minimal + b'\x00', 2),
            ('unordered', 0o755, False, encode(group, user, other), 2),
            ('duplicate', 0o755, False, encode(user, group, group, other), 2),
            ('missing base tag', 0o755, False, encode(user, other), 2),
            ('unknown tag', 0o755, False, encode(user, group, (0x11, 5, 0xffffffff), other), 2),
            ('invalid permission', 0o755, False, encode(user, (0x04, 8, 0xffffffff), other), 2),
            ('invalid identifier', 0o755, False, encode(user, (0x04, 5, 0), other), 2),
            ('no xattr support', 0o755, False, errno.EOPNOTSUPP, 0),
            ('no xattr support with group-write mode', 0o775, True, errno.EOPNOTSUPP, 2),
            ('no syscall', 0o755, False, errno.ENOSYS, 0),
            ('no syscall with group-write mode', 0o775, True, errno.ENOSYS, 2),
            ('permission error', 0o755, False, errno.EACCES, 2),
        )
        for index, (case, mode, private_upg, acl, status) in enumerate(cases):
            with self.subTest(case=case):
                self.root.chmod(mode)
                out = self.root / f'plan-default-acl-{index}'
                attrs = []

                def default_acl(fd, name):
                    if not os.path.samestat(os.fstat(fd), identity):
                        return getxattr(fd, name)
                    attrs.append(name)
                    if name == 'system.posix_acl_access':
                        raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))
                    self.assertEqual(name, 'system.posix_acl_default')
                    if isinstance(acl, int):
                        raise OSError(acl, os.strerror(acl))
                    return acl

                with (patch.object(os, 'getxattr', new=default_acl),
                      patch.object(pex, 'is_private_upg', return_value=private_upg)):
                    self.cli(plan_args(out), status, 'untrusted output parent' if status else '')
                self.assertEqual(attrs, ['system.posix_acl_access', 'system.posix_acl_default'])
                self.assertEqual(out.is_dir(), status == 0)

    def test_plan_refuses_hostile_acl_on_private_staging_base(self):
        prefix = f'.io-pex-staging-{os.geteuid()}'
        entries = ((0x01, 7, 0xffffffff), (0x02, 5, 12345), (0x04, 5, 0xffffffff),
                   (0x10, 5, 0xffffffff), (0x20, 5, 0xffffffff))
        acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *entry) for entry in entries)
        getxattr = os.getxattr
        access, default = 'system.posix_acl_access', 'system.posix_acl_default'
        for case, fallback, hostile in (('reuse-access', False, access), ('reuse-default', False, default),
                                        ('fallback-default', True, default)):
            with self.subTest(case=case):
                base = self.temp_base / case
                base.mkdir(mode=0o700)
                base.chmod(0o1777)
                occupied = base / prefix
                if fallback:
                    occupied.write_bytes(b'occupied')
                else:
                    occupied.mkdir(mode=0o700)
                attrs = []

                def staging_acl(fd, name):
                    location = Path(os.readlink(f'/proc/self/fd/{fd}'))
                    if location.parent != base or not location.name.startswith(prefix):
                        return getxattr(fd, name)
                    self.assertEqual(location != occupied, fallback)
                    self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o700)
                    self.assertEqual(os.listdir(fd), [])
                    attrs.append(name)
                    if name == hostile:
                        return acl
                    raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))

                with (patch.dict(os.environ, TMPDIR=str(base)),
                      patch.object(os, 'getxattr', side_effect=staging_acl),
                      patch.object(pex, 'staged_root', wraps=pex.staged_root) as stage):
                    self.cli(plan_args(self.plan), 2, 'untrusted private staging directory ACL')
                    stage.assert_not_called()
                self.assertEqual(attrs, [access] if hostile == access else [access, default])
                self.assertFalse(self.plan.exists())
                self.assertEqual(list(base.iterdir()), [occupied])

    def test_plan_syncs_files_and_payload_before_rename_and_destination_parent_after(self):
        parent = self.root / 'new-parent'
        out = parent / 'plan'
        events = []
        fsync, rename = os.fsync, pex.rename_noreplace

        def sync(fd):
            info = os.fstat(fd)
            path = Path(os.readlink(f'/proc/self/fd/{fd}'))
            if stat.S_ISREG(info.st_mode):
                self.assertGreater(info.st_size, 0)
                self.assertEqual(stat.S_IMODE(info.st_mode), 0o644)
                self.assertFalse(out.exists())
                events.append(('sync file', path.name))
            elif path == self.root:
                self.assertTrue(parent.is_dir())
                events.append(('sync mkdir parent', self.root.name))
            elif path.name == 'payload' and path.is_relative_to(self.temp_base):
                self.assertFalse(out.exists())
                self.assertEqual(set(os.listdir(fd)), set(pex.PLAN_FILES))
                events.append(('sync payload', path.name))
            elif path == parent:
                self.assertEqual({path.name for path in out.iterdir()}, set(pex.PLAN_FILES))
                events.append(('sync publish parent', parent.name))
            fsync(fd)

        def record_rename(source_parent, source, destination_parent, destination):
            self.assertTrue(os.path.samestat(os.fstat(destination_parent), parent.stat()))
            rename(source_parent, source, destination_parent, destination)
            events.append(('rename', destination))

        with (patch.object(os, 'fsync', side_effect=sync),
              patch.object(pex, 'rename_noreplace', side_effect=record_rename)):
            self.cli(plan_args(out))
        self.assertEqual(events, [('sync mkdir parent', self.root.name),
                                  *(('sync file', name) for name in pex.PLAN_FILES),
                                  ('sync payload', 'payload'), ('rename', out.name),
                                  ('sync publish parent', parent.name)])
        self.cli(verify_args(out))

    def test_reduce_syncs_corner_files_then_corner_directories_before_publication(self):
        self.cli(plan_args(self.plan, '--corners', 'ff:min,tt:typ'))
        fixture_inputs(self.root, self.plan)
        corners = ('ff_min', 'tt_typ')
        corner_files = ('shard-0.json', 'shard-1.json', pex.LIBERTY, pex.CHARACTERIZATION)
        payload_files = {pex.MANIFEST, *corners}
        events = []
        fsync, rename = os.fsync, pex.rename_noreplace

        def sync(fd):
            path = Path(os.readlink(f'/proc/self/fd/{fd}'))
            if path.is_relative_to(self.temp_base):
                _, *parts = path.relative_to(self.temp_base).parts
                if parts[:1] == ['payload']:
                    self.assertFalse(self.reduced.exists())
                    relative = Path(*parts[1:]).as_posix()
                    info = os.fstat(fd)
                    if stat.S_ISDIR(info.st_mode):
                        self.assertEqual(set(os.listdir(fd)), payload_files if relative == '.' else set(corner_files))
                        events.append(('sync directory', relative))
                    else:
                        self.assertTrue(stat.S_ISREG(info.st_mode))
                        self.assertGreater(info.st_size, 0)
                        events.append(('sync file', relative))
            elif path == self.root and self.reduced.exists():
                self.assertEqual({path.name for path in self.reduced.iterdir()}, payload_files)
                events.append(('sync publish parent', path.name))
            fsync(fd)

        def record_rename(source_parent, source, destination_parent, destination):
            self.assertEqual((source, destination), ('payload', self.reduced.name))
            self.assertTrue(os.path.samestat(os.fstat(destination_parent), self.root.stat()))
            rename(source_parent, source, destination_parent, destination)
            events.append(('rename', destination))

        with (patch.object(os, 'fsync', side_effect=sync),
              patch.object(pex, 'rename_noreplace', side_effect=record_rename)):
            self.reduce_cli()
        expected = []
        for corner in corners:
            expected.extend(('sync file', f'{corner}/{name}') for name in corner_files)
            expected.append(('sync directory', corner))
        expected.extend((('sync file', pex.MANIFEST), ('sync directory', '.'), ('rename', self.reduced.name),
                         ('sync publish parent', self.root.name)))
        self.assertEqual(events, expected)

    def test_staging_directory_identity_checked_under_lock(self):
        flock = pex.fcntl.flock
        displaced = self.temp_base / 'moved-stage'

        def swap(parent, operation):
            flock(parent, operation)
            stage, = self.temp_base.glob('.io-pex-*')
            stage.rename(displaced)
            stage.mkdir()
            (stage / 'retained').write_bytes(b'other writer')

        with patch.object(pex.fcntl, 'flock', side_effect=swap):
            self.cli(plan_args(self.plan), 2, 'staging directory changed')
        self.assertFalse(self.plan.exists())
        self.assertFalse(displaced.exists())
        replacement, = self.temp_base.glob('.io-pex-*')
        self.assertEqual((replacement / 'retained').read_bytes(), b'other writer')

    def test_publication_uses_verified_payload_after_outer_rename(self):
        rename = pex.rename_noreplace
        for occupied in (False, True):
            with self.subTest(occupied=occupied):
                parent = self.root / str(occupied)
                parent.mkdir(mode=0o700)
                parent.chmod(stat.S_ISGID | 0o700)
                out = parent / 'plan'
                moved = self.temp_base / 'moved-stage'
                verified = []
                if occupied:
                    out.mkdir(mode=0o700)
                    (out / 'retained').write_bytes(b'previous output')
                    original = out.stat()

                def swap_outer(source_parent, source, destination_parent, destination):
                    stage, = self.temp_base.glob('.io-pex-*')
                    self.assertEqual(stat.S_IMODE(os.fstat(source_parent).st_mode), 0o700)
                    verified_parent, verified_name, payload = check.call_args.args
                    self.assertEqual((verified_parent, verified_name), (source_parent, source))
                    self.assertTrue(os.path.samestat(payload, (stage / 'payload').stat()))
                    verified.append(payload)
                    stage.rename(moved)
                    (stage / 'payload').mkdir(parents=True)
                    (stage / 'payload' / 'retained').write_bytes(b'other writer')
                    rename(source_parent, source, destination_parent, destination)

                with (patch.object(pex, 'staging_identity', wraps=pex.staging_identity) as check,
                      patch.object(pex, 'rename_noreplace', side_effect=swap_outer) as publish):
                    self.cli(plan_args(out), 2 if occupied else 0, 'File exists' if occupied else '')
                    publish.assert_called_once()
                payload, = verified
                self.assertFalse(moved.exists())
                replacement, = self.temp_base.glob('.io-pex-*')
                self.assertEqual((replacement / 'payload' / 'retained').read_bytes(), b'other writer')
                shutil.rmtree(replacement)
                self.assertTrue(os.path.samestat(original if occupied else payload, out.stat()))
                if occupied:
                    self.assertEqual(list(out.iterdir()), [out / 'retained'])
                    self.assertEqual((out / 'retained').read_bytes(), b'previous output')
                else:
                    self.cli(verify_args(out))

    def test_strict_json_and_boolean_integers(self):
        self.prepare_inputs()
        self.reduce_cli(reports=True)
        shard = self.shard
        paths = (shard, self.plan / 'plan.json', self.corner / 'sta.json')
        for path in paths:
            good = path.read_bytes()
            for malformed in (b'{"same":0,"same":1}', b'{"value":NaN}', b'{"value":Infinity}',
                              b'{"value":1e9999}', b'{"value":"\xff"}'):
                with self.subTest(path=path.name, malformed=malformed):
                    path.write_bytes(malformed)
                    if path == shard:
                        self.refuse_before_merge('')
                    elif path.parent == self.plan:
                        self.refresh_plan_manifest()
                        self.cli(verify_args(self.plan), 2)
                    else:
                        self.refresh_reduce_manifest()
                        self.cli(verify_args(self.plan, self.reduced), 2)
            path.write_bytes(good)
            self.refresh_plan_manifest()
            self.refresh_reduce_manifest()

        for field in ('shard_index', 'shard_count'):
            with self.subTest(field=field):
                write_json(self.shard, read_json(self.shard) | {field: True})
                self.refuse_before_merge('must be an integer')
        manifest = self.plan / 'plan-manifest.json'
        write_json(manifest, read_json(manifest) | {'schema_version': True})
        self.cli(verify_args(self.plan), 2, 'manifest')

    def test_forbidden_queue_commands_and_resealed_plan(self):
        self.prepare_inputs()
        plan_path = self.plan / 'plan.json'
        queue_path = self.plan / 'wq-shards.jsonl'
        original = read_json(plan_path)
        rows = [parse_json(line) for line in queue_path.read_bytes().splitlines()]
        for command in ('tools/heavy python -m generators.io.liberty_v16', 'python holdout.py'):
            with self.subTest(command=command):
                document = read_json(plan_path)
                document['corners']['tt:typ'][0]['cmd'] = command
                rows[0]['cmd'] = command
                queue_path.write_bytes(b''.join(map(pex.json_bytes, rows)))
                self.refresh_plan_manifest()
                self.cli(verify_args(self.plan), 2, 'queue rows differ')
                write_json(plan_path, document)
                self.refresh_plan_manifest()
                self.cli(verify_args(self.plan), 2, 'plan fields or shard table differ')
                write_json(plan_path, original)

    def test_tool_lock_read_once_and_refuses_symlink(self):
        lock = self.root / 'tools.lock.json'
        shutil.copyfile(pex.TOOL_LOCK, lock)
        with patch.object(pex, 'TOOL_LOCK', lock), patch.object(pex, 'read_file', wraps=pex.read_file) as read:
            self.cli(plan_args(self.plan))
            self.assertEqual([call.args[1] for call in read.call_args_list], [lock.name])
            read.reset_mock()
            self.cli(verify_args(self.plan))
            self.assertEqual([call.args[1] for call in read.call_args_list], [lock.name, *pex.PLAN_FILES])
            lock.unlink()
            lock.symlink_to(self.root / 'another-lock.json')
            self.cli(verify_args(self.plan), 2, 'symlink path component')

    def test_hash_seed_determinism(self):
        self.prepare_inputs()
        script = """
import sys
from pathlib import Path
from unittest.mock import patch
from tests.test_io_v16_pex_plan import fixture_prepare, plan_args, reduce_args, verify_args
from tools import io_v16_pex_plan as pex
root, plan, reduced = map(Path, sys.argv[1:])
assert pex.main(plan_args(plan, work_dir=root)) == 0
with patch.object(pex.lib, 'prepare', fixture_prepare):
    assert pex.main(reduce_args(root, plan, reduced, reports=True)) == 0
assert pex.main(verify_args(plan, reduced)) == 0
"""
        for seed in ('1', '42'):
            directory = self.root / seed
            directory.mkdir(mode=0o700)
            env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONPATH=str(lib.ROOT))
            result = subprocess.run([sys.executable, '-B', '-c', script, str(self.root), 'plan', 'reduced'],
                                    cwd=directory, env=env, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
        first, second = self.root / '1', self.root / '42'
        files = sorted(path.relative_to(first) for path in first.rglob('*') if path.is_file())
        self.assertEqual(files, sorted(path.relative_to(second) for path in second.rglob('*') if path.is_file()))
        for relative in files:
            with self.subTest(relative=relative):
                self.assertEqual((first / relative).read_bytes(), (second / relative).read_bytes())
