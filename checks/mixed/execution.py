# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Time native invocations without applying an elapsed-time acceptance test."""
from contextlib import ExitStack, contextmanager
from functools import cache
import io
import os
from pathlib import Path
import resource
import subprocess
import sys
from tempfile import TemporaryFile
import time

from checks.common import ROOT, checkout_path, single_thread_env, write_json
from env.lock import load_lock
from tools.strict_io import parse_strict_json


_WATCHDOG_BOOTSTRAP = """
import sys
sys.path.insert(0, sys.argv[1])
from env.python_requirement import require_python
require_python()
from checks.mixed.process_watchdog import run
run(sys.argv[2:])
"""


@cache
def pinned_versions():
    pins = {pin['name']: pin for pin in load_lock()}
    digital = pins['openroad']['components']
    return {name: pins[name]['version'] for name in ('ngspice', 'klayout')} | {
        'sta': digital['opensta']['version'], 'openroad': digital['openroad']['version'],
        'yosys': digital['yosys']['version'],
    }


class InvocationTimeout(subprocess.TimeoutExpired):
    """A subprocess timeout with the check's case and execution record."""

    def __init__(self, case, error, receipt):
        super().__init__(error.cmd, error.timeout, output=error.output, stderr=error.stderr)
        self.case = case
        self.receipt = receipt

    def __str__(self):
        case = checkout_path(self.case) if Path(self.case).is_absolute() else self.case
        return f'{case}: timed out after {self.timeout:g} s, see {checkout_path(self.receipt)}'


@contextmanager
def invocation(receipt, argv, *, case, mode, timeout, tool=None, started=None):
    """Write one receipt even when a child cannot launch, times out or is interrupted."""
    tool = tool or Path(argv[0]).name
    row = dict(case=case, mode=mode, tool=tool, pinned_version=pinned_versions().get(tool),
               hang_guard_s=timeout, exit_status=None, outcome='interrupted')
    timeout_error = None
    if started is None:
        started = time.monotonic()
    try:
        yield row
        status = row['exit_status']
        row['outcome'] = 'exit' if status is None or status >= 0 else 'signal'
    except subprocess.TimeoutExpired as exc:
        row['outcome'] = 'timeout'
        timeout_error = InvocationTimeout(case, exc, receipt)
        raise timeout_error from exc
    except subprocess.CalledProcessError as exc:
        row['exit_status'] = exc.returncode
        row['outcome'] = 'signal' if exc.returncode < 0 else 'exit'
        raise
    except OSError:
        row['outcome'] = 'launch_error'
        raise
    finally:
        row['wall_seconds'] = time.monotonic() - started
        try:
            write_json(receipt, row)
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            message = f'Could not write execution record {checkout_path(receipt)}: {reason}'
            if timeout_error is None:
                raise OSError(message) from exc
            timeout_error.add_note(message)


class _Invocation:
    def __init__(self, report, argv, supervisor_pid):
        self.report, self.argv = report, argv
        self.supervisor_pid = supervisor_pid
        self.returncode = None
        start = self._read()
        if 'error' in start:
            code, reason, _ = start['error']
            raise OSError(code, reason, Path(self.argv[0]).name)
        self.pid = start['pid']

    def _read(self):
        line = self.report.readline()
        tool = Path(self.argv[0]).name
        if not line:
            raise OSError(f'No result from the watchdog for {tool}')
        try:
            return parse_strict_json(line.encode('ascii'), 'watchdog report')
        except ValueError as exc:
            raise OSError(f'Invalid result from the watchdog for {tool}') from exc

    def wait(self):
        result = self._read()
        self.returncode = result['status']
        return resource.struct_rusage(result['usage']), result['timed_out']


@contextmanager
def child_process(argv, *, started, timeout, interval=.01, **kwargs):
    # The supervisor owns all simulator descendants, including processes
    # that leave its session. Callers can launch supervisors concurrently.
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, encoding='ascii') as report:
        try:
            supervisor = subprocess.Popen(
                [sys.executable, '-I', '-S', '-B', '-c', _WATCHDOG_BOOTSTRAP,
                 str(ROOT), str(write_fd), str(os.getpid()),
                 str(started + timeout), str(interval), *argv],
                pass_fds=(write_fd,), start_new_session=True, **kwargs)
        finally:
            os.close(write_fd)
        process = None
        try:
            if supervisor.stdin is not None:
                supervisor.stdin.close()  # There is no input to send to a piped child.
            process = _Invocation(report, argv, supervisor.pid)
            yield process
        finally:
            if process is None or process.returncode is None:
                supervisor.terminate()
            supervisor.wait()


def run_process(argv, *, timeout, capture_output=False, check=False, stdout=None, stderr=None,
                text=False, encoding=None, errors=None, **kwargs):
    """Capture output after the watchdog reaps the last possible writer."""
    if capture_output:
        stdout = stderr = subprocess.PIPE
    started = time.monotonic()
    with ExitStack() as stack:
        # File-backed capture needs no pipe drain, even after a timeout.
        streams = [stack.enter_context(TemporaryFile()) if stream == subprocess.PIPE else None
                   for stream in (stdout, stderr)]
        with child_process(argv, started=started, timeout=timeout, stdout=streams[0] or stdout,
                           stderr=streams[1] or stderr, **kwargs) as process:
            _, timed_out = process.wait()
        output = []
        for stream in streams:
            if stream is None:
                output.append(None)
                continue
            stream.seek(0)
            if text or encoding or errors:
                stream = stack.enter_context(io.TextIOWrapper(
                    stream, encoding=encoding, errors=errors or ('replace' if timed_out else None)))
            output.append(stream.read())
    if timed_out:
        raise subprocess.TimeoutExpired(argv, timeout, *output)
    result = subprocess.CompletedProcess(argv, process.returncode, *output)
    if check:
        result.check_returncode()
    return result


def timed_run(argv, log, *, mode, timeout, case=None, tool=None, **kwargs):
    if tool == 'ngspice' and '--version' not in argv and 'env' not in kwargs:
        kwargs['env'] = single_thread_env()
    log = Path(log)
    with invocation(log.with_suffix('.execution.json'), argv, case=case or log.stem,
                    mode=mode, timeout=timeout, tool=tool) as row:
        result = run_process(argv, timeout=timeout, **kwargs)
        row['exit_status'] = result.returncode
    return result


def timed_command(argv, log, *, mode, timeout, case=None, extra_env=None, **kwargs):
    """Run a native check command with the check protocol's combined text log."""
    log = Path(log)
    env = kwargs.pop('env', None)
    base = os.environ if env is None else env
    merged_env = {**base, 'QT_QPA_PLATFORM': 'offscreen', **(extra_env or {})}
    try:
        result = timed_run([str(arg) for arg in argv], log, mode=mode, timeout=timeout, case=case,
                           capture_output=True, text=True, env=merged_env, **kwargs)
    except InvocationTimeout as exc:
        cause = exc.__cause__
        encoding = kwargs.get('encoding') or 'utf-8'
        output = [part.decode(encoding, errors='replace') if isinstance(part, bytes) else part or ''
                  for part in (cause.stdout, cause.stderr)]
        try:
            log.write_text('\n'.join(output), encoding='utf-8', errors='backslashreplace')
        except OSError as error:
            exc.add_note(f'Could not write timeout log {checkout_path(log)}: {error.strerror or type(error).__name__}')
        raise
    log.write_text(result.stdout+'\n'+result.stderr)
    if result.returncode:
        raise RuntimeError('Native command failed; see '+checkout_path(log))
    return result
