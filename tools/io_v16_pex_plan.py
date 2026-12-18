#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Plan banked IO timing shards and verify the plan; generators.io.liberty_v16 runs and merges them."""
import argparse
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
from tempfile import NamedTemporaryFile, mkdtemp

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from generators.io import liberty_v16 as lib
from tools.shard_plan import SHA, canonical, fields, integer, matches, parse_json, sha256, without_holdout
from tools.strict_io import atomic_publish_dir, atomic_write_file, safe_path

GRIDS = {'smoke': lib.SMOKE_GRID, 'full': lib.FULL_GRID}
PLAN_FILES = ('plan.json', 'wq-shards.jsonl', 'plan-manifest.json')
OUTPUT_GUARD = ('import sys; from tools.strict_io import safe_path; '
                '[safe_path(path, allow_missing=True) for path in sys.argv[1:]]')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def guarded(path):
    """Refuse .. components and any symlink in a path or its parents."""
    require('..' not in Path(path).parts, 'paths must contain no .. components')
    return safe_path(path, allow_missing=True)


def json_bytes(value):
    return canonical(value) + b'\n'


def tool_lock_digest():
    return sha256((lib.ROOT / 'env/tools.lock.json').read_bytes())


def publish_shard(source, destination, name):
    """Add a shard to its corner directory. An identical retry passes; a differing one is refused."""
    require(re.fullmatch(r'shard-[0-9]+\.json', name), 'invalid shard filename')
    flags = os.O_NOFOLLOW | os.O_NONBLOCK  # Opening a pipe must not wait for a writer.
    with open(guarded(source), 'rb', opener=lambda path, mode: os.open(path, mode | flags)) as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), f'{name}: source is not a regular file')
        raw = stream.read()
    destination = guarded(destination)
    destination.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination, prefix='.io-pex-shard-') as pending:  # Removed on exit.
        pending.write(raw)
        pending.flush()
        os.fchmod(pending.fileno(), 0o644)
        os.fsync(pending.fileno())
        try:
            os.link(pending.name, destination / name)  # Never replaces an existing entry.
        except FileExistsError:
            existing = guarded(destination / name)
            require(existing.is_file() and existing.read_bytes() == raw, f'{name}: existing shard differs')


def shard_command(cfg, grid, index, shard_count, work_dir, destination, threads):
    """Characterize one shard in a scratch directory, then publish it for --merge-shards."""
    shard = f'shard-{index}.json'
    arguments = ['--frozen-sha', cfg.frozen_sha, '--core-corner', cfg.core_corner, '--rc-corner', cfg.rc_corner,
                 '--temp', str(cfg.temp), '--v-core', str(cfg.v_core), '--v-io', str(cfg.v_io),
                 '--shard-index', str(index), '--shard-count', str(shard_count),
                 *(['--full-grid'] if grid == 'full' else [])]
    return '; '.join((
        'set -eu', 'unset OMP_NUM_THREADS', 'export OMP_THREAD_LIMIT=1',
        f'export ZPDK45_JOBS="${{WQ_THREADS:-{threads}}}"',
        ': "${TOOLS_PREFIX:?Set TOOLS_PREFIX to the pinned tool prefix}"',
        'export TOOLS_PREFIX PATH="$TOOLS_PREFIX/bin:$PATH"',
        '"$TOOLS_PREFIX/bin/python" -B -c ' + shlex.join((OUTPUT_GUARD, str(work_dir), str(destination))),
        'make pdk PYTHON="$TOOLS_PREFIX/bin/python"',
        'scratch=$(mktemp -d)',
        """trap 'rm -rf -- "$scratch"' EXIT""",
        '"$TOOLS_PREFIX/bin/python" -m generators.io.liberty_v16 --out "$scratch" ' + shlex.join(arguments),
        f'"$TOOLS_PREFIX/bin/python" -m tools.io_v16_pex_plan publish-shard --source "$scratch/{shard}" '
        + shlex.join(('--destination', str(destination), '--name', shard)),
    ))


def plan_documents(frozen_sha, shard_count, grid, corners, conditions, queue, tool_lock):
    matches(frozen_sha, SHA, 'frozen SHA')
    require(type(grid) is str and grid in GRIDS, 'unknown characterization grid')
    points = lib.points(GRIDS[grid])
    integer(shard_count, 'shard count', 2, len(points))
    fields(conditions, {'temp', 'v_core', 'v_io'}, 'conditions')
    require(all(type(value) in (float, int) and -math.inf < value < math.inf for value in conditions.values()),
            'conditions must be finite numbers')
    fields(queue, {'threads', 'mem_gb', 'hours', 'priority', 'work_dir', 'output_root'}, 'queue')
    for key in ('threads', 'mem_gb', 'hours'):
        integer(queue[key], key, 1)
    integer(queue['priority'], 'priority', 1, 3)
    for path in (queue['work_dir'], queue['output_root']):
        require(type(path) is str and path.strip() and path.isprintable(), 'invalid queue path')
        without_holdout(path, 'queue path')
        require('holdout' not in path.casefold() and 'tools/heavy' not in path, 'forbidden queue path')
        require('..' not in Path(path).parts, 'queue paths must contain no .. components')
    work_dir = Path(queue['work_dir'])
    require(work_dir.is_absolute(), '--work-dir must be absolute')
    output_root = work_dir / queue['output_root']
    staging, target_root = (Path('/') / os.path.normpath(path).lstrip('/')
                            for path in (work_dir / 'wq-auto', output_root))
    require('wq-auto' not in target_root.parts and not staging.is_relative_to(target_root),
            'output root must not overlap wq-auto staging directory')
    require(corners and all(type(corner) is str for corner in corners) and len(set(corners)) == len(corners),
            'expected unique, non-empty corner pairs')
    header = dict(schema_version=2, frozen_sha=frozen_sha, tool_lock_sha256=tool_lock, thkox_sha256=lib.THKOX_SHA256,
                  ngspice_version=lib.NGSPICE_VERSION, thin_max_v=lib.THIN_MAX_V, grid=grid, conditions=conditions,
                  queue=queue, shard_count=shard_count)
    key_pin = sha256(canonical(dict(header, corners=sorted(corners))))[:16]
    table, rows = {}, []
    for corner in sorted(corners):
        core, separator, rc = corner.partition(':')
        require(separator and core and rc, f'invalid corner pair: {corner!r}')
        cfg = lib.Conditions(**conditions, core_corner=core, rc_corner=rc, frozen_sha=frozen_sha)
        cfg.validate()
        target = f'{core}_{rc}'
        table[corner] = []
        for index in range(shard_count):
            name = f'io-v16-pex-{core}-{rc}-{index}'
            key = f'p{queue["priority"]}:io-v16-pex:{key_pin}:{target}-{index}'
            cmd = shard_command(cfg, grid, index, shard_count, work_dir, output_root / key_pin / target,
                                queue['threads'])
            table[corner].append(dict(key=key, point_count=len(points[index::shard_count]),
                                      output_relpath=f'{key_pin}/{target}/shard-{index}.json', cmd=cmd))
            rows.append(dict(key=key, cmd=cmd, purpose='Characterize extracted banked IO timing', host='any',
                             name=name, dir=str(work_dir / 'wq-auto' / key_pin / name), archive_sha=frozen_sha,
                             **{item: queue[item] for item in ('priority', 'threads', 'mem_gb', 'hours')}))
    return dict(header, corners=table), rows


def plan_manifest(files, tool_lock):
    hashes = {name: sha256(raw) for name, raw in files.items()}
    return dict(schema_version=1, tool_lock_sha256=tool_lock, plan_sha256=hashes['plan.json'],
                jsonl_sha256=hashes['wq-shards.jsonl'], files=hashes)


def plan(out, *, frozen_sha, shard_count, work_dir, grid='smoke', corners=('tt:typ',), temp=float(lib.TEMPERATURE_C),
         v_core=lib.Conditions.v_core, v_io=lib.Conditions.v_io, threads=4, mem_gb=8, hours=4, priority=2,
         output_root='build/io-liberty-v16'):
    """Build a deterministic plan and queue inventory in a new directory."""
    tool_lock = tool_lock_digest()
    document, rows = plan_documents(
        frozen_sha, shard_count, grid, tuple(corners), dict(temp=temp, v_core=v_core, v_io=v_io),
        dict(threads=threads, mem_gb=mem_gb, hours=hours, priority=priority, work_dir=work_dir,
             output_root=output_root), tool_lock)
    files = {'plan.json': json_bytes(document), 'wq-shards.jsonl': b''.join(map(json_bytes, rows))}
    files['plan-manifest.json'] = json_bytes(plan_manifest(files, tool_lock))
    guarded(work_dir)  # An absolute output root drops the work directory from the next path.
    guarded(Path(work_dir) / output_root)
    out = guarded(out)
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = Path(mkdtemp(prefix='.io-pex-plan-', dir=out.parent))  # Mode 0700.
    try:
        for name, raw in files.items():
            atomic_write_file(staged / name, raw)
            (staged / name).chmod(0o644)
        parent = os.open(out.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            atomic_publish_dir(parent, staged.name, out.name)  # An existing entry is never replaced.
        finally:
            os.close(parent)
    except BaseException:
        shutil.rmtree(staged)
        raise


def verify_plan(plan_dir):
    """Rebuild the plan from its own parameters and require identical files."""
    plan_dir, tool_lock = guarded(plan_dir), tool_lock_digest()
    paths = [plan_dir / name for name in PLAN_FILES]
    require(sorted(os.listdir(plan_dir)) == sorted(PLAN_FILES)
            and all(path.is_file() and not path.is_symlink() for path in paths), 'plan inventory differs')
    files = {path.name: path.read_bytes() for path in paths}
    manifest = files.pop('plan-manifest.json')
    require(manifest == json_bytes(plan_manifest(files, tool_lock)), 'plan manifest or tool lock differs')
    document = parse_json(files['plan.json'])
    keys = ('frozen_sha', 'shard_count', 'grid', 'corners', 'conditions', 'queue')
    expected, rows = plan_documents(*(document[key] for key in keys), tool_lock)
    require(files == {'plan.json': json_bytes(expected), 'wq-shards.jsonl': b''.join(map(json_bytes, rows))},
            'plan or queue rows differ from a rebuild')
    return document, sha256(files['plan.json'])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    retired = ('reduce is retired. Merge a corner directory with generators.io.liberty_v16 '
               '--merge-shards and the shard command options. No command here verifies merged results.')
    if argv[:1] == ['reduce']:
        print(retired, file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description=__doc__, epilog=retired, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    planning = commands.add_parser('plan', allow_abbrev=False)
    for name in ('out', 'frozen-sha', 'shard-count', 'work-dir'):
        planning.add_argument('--' + name, required=True, type=int if name == 'shard-count' else str)
    for name, kind in dict(grid=str, temp=float, v_core=float, v_io=float, threads=int, mem_gb=int, hours=int,
                           priority=int, output_root=str, corners=lambda value: value.split(',')).items():
        planning.add_argument('--' + name.replace('_', '-'), type=kind, default=argparse.SUPPRESS)  # plan() defaults
    commands.add_parser('verify', allow_abbrev=False).add_argument('--plan-dir', required=True)
    publishing = commands.add_parser('publish-shard', allow_abbrev=False)
    for name in ('source', 'destination', 'name'):
        publishing.add_argument('--' + name, required=True)
    args = vars(parser.parse_args(argv))
    command = args.pop('command')
    try:
        {'plan': plan, 'verify': verify_plan, 'publish-shard': publish_shard}[command](**args)
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        print(f'IO PEX {command} refused: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
