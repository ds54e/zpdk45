# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Small shared result protocol for local native checks."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import traceback

_HERE = Path(__file__).resolve().parents[1]
# The installed copy in <checkout>/build/pdk reports the checkout as ROOT, so checks that load it
# still find the source tree and keep their output out of the kit. Only a genuine ZPDK45 source tree
# qualifies: a relocated kit inside an unrelated `build/pdk` keeps its own root.
def _enclosing_checkout():
    if _HERE.name != 'pdk' or _HERE.parent.name != 'build':
        return None
    top = _HERE.parents[1]
    here = Path(__file__).resolve()
    source = top/'checks/common.py'
    if (all((top/name).is_file() for name in ('Makefile', 'tech/kit.json', 'generators/klayout/release.py'))
            and source.is_file() and source.read_bytes() == here.read_bytes()):
        return top
    return None


ROOT = _enclosing_checkout() or _HERE
if ROOT != _HERE:
    sys.dont_write_bytecode = True
    # The kit ships only part of `models` and `models.fit`; let the rest resolve from the checkout.
    for _pkg_name in ('models', 'models.fit'):
        _rel = Path(*_pkg_name.split('.'))
        if (_HERE/_rel/'__init__.py').is_file() and (ROOT/_rel).is_dir():
            __import__(_pkg_name)
            _pkg = sys.modules[_pkg_name]
            if hasattr(_pkg, '__path__') and str(ROOT/_rel) not in _pkg.__path__:
                _pkg.__path__.append(str(ROOT/_rel))
BUILD = ROOT/'build/checks'
ELASTIC_SLOTS_ENV = 'ZPDK45_ELASTIC_SLOTS'


def single_thread_env(base=None, *, extra=None, omp_thread_limit=1):
    """Pin OpenMP and BLAS threads without loosening an inherited cap."""
    env = dict(os.environ if base is None else base)
    if extra:
        env.update(extra)
    env['OMP_NUM_THREADS'] = '1'
    env['OPENBLAS_NUM_THREADS'] = '1'
    env['MKL_NUM_THREADS'] = '1'
    if omp_thread_limit is not None:
        limit = int(omp_thread_limit)
        if limit <= 0:
            raise ValueError('omp_thread_limit must be positive')
        try:
            inherited = int(env.get('OMP_THREAD_LIMIT', ''))
        except ValueError:
            inherited = limit
        if inherited > 0:
            limit = min(limit, inherited)
        env['OMP_THREAD_LIMIT'] = str(limit)
    return env


@contextmanager
def capped_omp_thread_limit(env=None):
    """Temporarily cap OpenMP for a launcher that reads a shared environment."""
    env = os.environ if env is None else env
    key = 'OMP_THREAD_LIMIT'
    previous = env.get(key)
    env[key] = '1'
    try:
        yield
    finally:
        if previous is None:
            env.pop(key, None)
        else:
            env[key] = previous


def job_budget():
    """Read the shared process limit, respecting the process CPU affinity."""
    value = os.environ.get('ZPDK45_JOBS')
    if value is not None:
        if not value or not value.isascii() or not value.isdecimal():
            raise ValueError('ZPDK45_JOBS must be a whole number from 1 to 64')
        # Bound the conversion too: arbitrarily long input must be refused.
        number = int(value.lstrip('0') or '0') if len(value.lstrip('0')) <= 2 else 65
        if not 1 <= number <= 64:
            raise ValueError('ZPDK45_JOBS must be a whole number from 1 to 64')
        return number
    try:
        available = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        available = os.cpu_count() or 1
    return min(12, max(1, available))


def _read_elastic_grant(path, base):
    error = f'{ELASTIC_SLOTS_ENV} must name a regular JSON file with a valid slot grant'
    try:
        # Open the file once so an atomic replacement cannot change the bytes
        # being validated. Refuse symlinks and avoid blocking on a FIFO.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(error)
            with os.fdopen(fd, encoding='utf-8', closefd=False) as stream:
                grant = json.load(stream)
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        raise ValueError(error) from None
    if not isinstance(grant, dict):
        raise ValueError(error)
    granted, ceiling = grant.get('granted'), grant.get('max')
    if type(granted) is not int or type(ceiling) is not int or not 1 <= base <= granted <= ceiling <= 64:
        raise ValueError(error)
    return granted, ceiling


def elastic_job_ceiling():
    """Read the largest reservation the scheduler may grant this check."""
    base = job_budget()
    path = os.environ.get(ELASTIC_SLOTS_ENV)
    return base if path is None else _read_elastic_grant(path, base)[1]


def elastic_slot_reader(base, ceiling):
    """Return a reader for the current reservation, refusing a revoked grant."""
    path = os.environ.get(ELASTIC_SLOTS_ENV)
    granted = base

    def current():
        nonlocal granted
        if path is None:
            return base
        slots, maximum = _read_elastic_grant(path, base)
        if maximum != ceiling or slots < granted:
            raise ValueError(f'{ELASTIC_SLOTS_ENV} changed its ceiling or reduced its slot grant')
        granted = slots
        return granted

    return current


class CheckFailure(AssertionError):
    """A failed check with completed counts and optional measurements."""
    def __init__(self, errors, counts, versions, *, measurements=None):
        super().__init__('\n'.join(errors))
        self.counts, self.versions = counts, versions
        self.measurements = measurements


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, allow_nan=False)+'\n')


def checkout_path(path):
    """Describe an output without exposing the checkout or scratch directory."""
    path = Path(path)
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except (OSError, RuntimeError, ValueError):
        return path.name


def error_summary(error):
    """Keep the first error and the count of further nonempty error lines."""
    lines = [' '.join(line.split()) for line in error.splitlines() if line.strip()]
    if not lines:
        return ''
    # Omit command lines with absolute paths from plain subprocess timeouts.
    # Older results can include checkout-relative arguments in their rows.
    first = lines[0]
    timeout = re.search(r"\bCommand '(.*)' (timed out after [0-9.eE+-]+ seconds)\b", first)
    if timeout and re.search(r"""(?:^|[\s'"=])(?:/|[A-Za-z]:[/\\]|\\\\)""", timeout[1]):
        first = first[:timeout.start()] + f'Command {timeout[2]}' + first[timeout.end():]
    return first + (f'; {len(lines)-1} further errors' if len(lines)>1 else '')


def _log_command(log, result):
    Path(log).write_text(result.stdout+'\n'+result.stderr)
    if result.returncode:
        raise RuntimeError('Native command failed; see '+checkout_path(log))


def command(argv, log, *, extra_env=None, **kwargs):
    result = subprocess.run([str(a) for a in argv], capture_output=True, text=True,
                            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen', **(extra_env or {})}, **kwargs)
    _log_command(log, result)
    return result


def guarded_spice_command(argv, log, *, timeout, operation=None, validate=None, **options):
    """Run ngspice with the watchdog and validate its outputs before accepting them."""
    from env.check_tools import guarded_run

    def check_result(result):
        _log_command(log, result)
        if validate is not None:
            validate(result)

    return guarded_run(argv, operation=operation or Path(log).stem, timeout=timeout, capture_output=True,
                       text=True, env=single_thread_env(extra={'QT_QPA_PLATFORM': 'offscreen'}),
                       validate=check_result, **options)


def main(name, run):
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    job_budget()  # Refuse invalid settings before doing any check work.
    start = time.monotonic()
    work = BUILD/name
    work.mkdir(parents=True, exist_ok=True)
    (work/'error.log').unlink(missing_ok=True)
    result = dict(name=name, status='could not run', counts={}, tool_versions={})
    code = 2
    try:
        result.update(run(work))
        result['status'] = 'pass'
        code = 0
    except Exception as exc:
        if isinstance(exc, AssertionError):
            result['status'] = 'fail'
            code = 1
        if isinstance(exc, CheckFailure):
            result.update(counts=exc.counts, tool_versions=exc.versions)
            if exc.measurements is not None:
                result['measurements'] = exc.measurements
        (work/'error.log').write_text(traceback.format_exc())
        reason = error_summary(str(exc)) or type(exc).__name__
        result['error'] = reason+'; see build/checks/'+name+'/error.log'
    result['wall_seconds'] = round(time.monotonic()-start, 3)
    write_json(args.out, result)
    print(name+': '+result['status'], flush=True)
    return code
