# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Small shared result protocol for local native checks."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT/'build/checks'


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


def command(argv, log, **kwargs):
    result = subprocess.run([str(a) for a in argv], capture_output=True, text=True,
                            env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}, **kwargs)
    Path(log).write_text(result.stdout+'\n'+result.stderr)
    if result.returncode:
        raise RuntimeError('Native command failed; see '+checkout_path(log))
    return result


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
