# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Bound fixture commands and check the archived HVT bootstrap inputs."""
from concurrent.futures import FIRST_COMPLETED, wait
from contextlib import contextmanager, suppress
import ctypes
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import pickle
from select import POLLHUP, poll
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Lock
from time import monotonic, sleep
import traceback

# The predecessor container and PEX cleanup fixtures allowed ten seconds to reap
# a stopped child. Keep that bound for fixture teardown after sending SIGKILL.
REAP_SECONDS = 10
FIXTURE_LOG = Path(__file__).resolve().parents[1] / 'build' / 'fixture-timings.log'
COMMAND_WATCHDOG = Path(__file__).resolve()
LAUNCH_ACK = b'1'
_adoption_lock = Lock()
_adoption_users = 0
_previous_adoption = ctypes.c_int()


class FixtureHang(subprocess.SubprocessError):
    def __init__(self, operation, timeout, *, output=None, stderr=None):
        super().__init__(f'{operation} hung (timed out after {timeout:g} seconds)')
        self.operation, self.timeout = operation, timeout
        self.stdout, self.stderr = output, stderr


def child_pids():
    children = set()
    for task in Path('/proc/self/task').iterdir():
        with suppress(FileNotFoundError):
            children.update(map(int, (task / 'children').read_text().split()))
    return children


def reset_adoption_after_fork():
    # Linux does not inherit child subreaper status across fork.
    global _adoption_lock, _adoption_users
    _adoption_lock = Lock()
    _adoption_users = 0


os.register_at_fork(after_in_child=reset_adoption_after_fork)


@contextmanager
def adopt_processes(operation):
    """Keep child adoption enabled while any concurrent cleanup needs it."""
    global _adoption_users
    libc = ctypes.CDLL(None, use_errno=True)
    with _adoption_lock:
        if _adoption_users == 0:
            if (libc.prctl(37, ctypes.byref(_previous_adoption), 0, 0, 0) != 0 or
                    libc.prctl(36, 1, 0, 0, 0) != 0):  # Linux child subreaper
                raise OSError(ctypes.get_errno(), f'Cannot adopt {operation} descendants')
        _adoption_users += 1
    try:
        yield
    finally:
        with _adoption_lock:
            _adoption_users -= 1
            if _adoption_users == 0 and libc.prctl(36, _previous_adoption.value, 0, 0, 0) != 0:
                raise OSError(ctypes.get_errno(), f'Cannot restore child adoption after {operation}')


def reap_adopted(pids, deadline, operation):
    for pid in pids:
        # A process already reaped by its original parent need not be reaped here.
        with suppress(ChildProcessError):
            while os.waitpid(pid, os.WNOHANG)[0] == 0:
                if monotonic() >= deadline:
                    raise FixtureHang(f'{operation} cleanup', REAP_SECONDS)
                sleep(.01)


@contextmanager
def fixture_processes(operation):
    """Reap an isolated fixture's processes and their descendants."""
    prior_children = child_pids()
    children = []
    with adopt_processes(operation):
        try:
            yield children
        finally:
            try:
                deadline = monotonic() + REAP_SECONDS
                started = [process for process in children if process.pid is not None]
                for process in started:
                    status = process.poll() if isinstance(process, subprocess.Popen) else process.exitcode
                    if status is None:
                        with suppress(ProcessLookupError):
                            process.kill()
                for process in started:
                    remaining = max(0, deadline - monotonic())
                    if isinstance(process, subprocess.Popen):
                        process.wait(timeout=remaining)
                    else:
                        # A forked descendant can hold the multiprocessing
                        # sentinel open after its parent has already exited.
                        while process.exitcode is None:
                            if monotonic() >= deadline:
                                raise FixtureHang(f'{operation} cleanup', REAP_SECONDS)
                            sleep(.01)

                # Repeat after reaping each generation. An orphan can leave
                # another orphan, including one in a different session.
                while True:
                    adopted = child_pids() - prior_children
                    if not adopted:
                        if prior_children:
                            break
                        # Linux can omit a sibling from /proc/.../children
                        # while another child exits. Verify the kernel has none.
                        try:
                            os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                        except ChildProcessError:
                            break
                        if monotonic() >= deadline:
                            raise FixtureHang(f'{operation} cleanup', REAP_SECONDS)
                        continue
                    for pid in adopted:
                        with suppress(ProcessLookupError):
                            os.kill(pid, signal.SIGKILL)
                    reap_adopted(adopted, deadline, operation)
            except subprocess.TimeoutExpired as error:
                raise FixtureHang(f'{operation} cleanup', REAP_SECONDS) from error


def command_tree(root):
    """Read the watchdog's tree by parent PID, including detached sessions."""
    states, children = {}, {}
    for path in Path('/proc').glob('[0-9]*/stat'):
        with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
            state, parent, _ = path.read_text(errors='replace').rsplit(')', 1)[1].split(maxsplit=2)
            pid = int(path.parent.name)
            states[pid] = state
            children.setdefault(int(parent), []).append(pid)
    pending = [root]
    tree = {}
    while pending:
        pid = pending.pop()
        if pid in states and pid not in tree:
            tree[pid] = states[pid]
            pending.extend(children.get(pid, ()))
    return tree


def force_reap_command(process, operation):
    """Kill the tree even if neither the watchdog nor the supervisor can act."""
    with adopt_processes(operation):
        deadline = monotonic() + REAP_SECONDS
        recorded = set()
        previous_tree = None
        try:
            process.send_signal(signal.SIGSTOP)
            while True:
                tree = command_tree(process.pid)
                watchdog = tree.get(process.pid)
                descendants = tree.keys() - {process.pid}
                recorded.update(descendants)
                live = [pid for pid in descendants if tree[pid] not in ('Z', 'X')]
                # Leave the stopped watchdog in place to adopt each orphan.
                # Rescan after kills to catch children created during a scan.
                if tree == previous_tree and not live and watchdog in (None, 'T', 't', 'Z', 'X'):
                    break
                previous_tree = tree
                for pid in live:
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)
                if monotonic() >= deadline:
                    raise FixtureHang(f'{operation} cleanup', REAP_SECONDS)
                sleep(.01)
        finally:
            process.kill()
            try:
                process.wait(timeout=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired as error:
                raise FixtureHang(f'{operation} cleanup', REAP_SECONDS) from error
            reap_adopted(recorded, deadline, operation)


@contextmanager
def fixture_timing(operation, log=None):
    start = monotonic()
    status = 'error'
    try:
        yield
        status = 'finished'
    except FixtureHang:
        status = 'hang'
        raise
    finally:
        elapsed = monotonic() - start
        line = f'{operation}: {status} in {elapsed:.3f} seconds\n'
        log = FIXTURE_LOG if log is None else Path(log)
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open('a', encoding='utf-8') as stream:
            stream.write(line)


def guarded_run(argv, *, operation, timeout, capture_output=False, check=False,
                timing_log=None, **kwargs):
    """Run one fixture command with bounded teardown of its entire process tree."""
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # Give each command an independent watchdog that can adopt descendants
    # even if the supervisor stops responding.
    FIXTURE_LOG.parent.mkdir(parents=True, exist_ok=True)
    read_end, write_end = os.pipe()
    with (os.fdopen(read_end, 'rb') as ready, os.fdopen(write_end, 'wb') as started,
          fixture_timing(operation, timing_log), TemporaryFile(dir=FIXTURE_LOG.parent) as report):
        fd = report.fileno()
        command = [sys.executable, '-IS', str(COMMAND_WATCHDOG), '--watchdog',
                   str(REAP_SECONDS), __file__, str(fd), str(write_end), *argv]
        process = subprocess.Popen(command, start_new_session=True, pass_fds=(fd, write_end), **kwargs)
        started.close()

        def reap():
            process.terminate()
            try:
                # The watchdog can spend one interval asking the supervisor to
                # exit and another reaping its processes after a forced stop.
                process.wait(timeout=3 * REAP_SECONDS)
            except subprocess.TimeoutExpired:
                force_reap_command(process, operation)

        try:
            # As with Popen, the command's deadline starts after its launch.
            # Bound the supervisor startup separately using the cleanup allowance.
            startup = poll()
            startup.register(ready, POLLHUP)
            if not startup.poll(REAP_SECONDS * 1000):
                raise FixtureHang(f'{operation} startup', REAP_SECONDS)
            acknowledged = ready.read(1) == LAUNCH_ACK
            if not acknowledged:
                # A launch exception is flushed before the supervisor closes the pipe.
                report.seek(0)
                if payload := report.read():
                    error = pickle.loads(payload)
                    if isinstance(error, (OSError, ValueError)):
                        raise error
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except UnicodeDecodeError:
                if acknowledged:
                    raise
                raise AssertionError(f'{operation}: supervisor exited with status {process.returncode} '
                                     'without acknowledging launch') from None
        except subprocess.TimeoutExpired as error:
            reap()
            raise FixtureHang(operation, timeout, output=error.output, stderr=error.stderr) from None
        except BaseException:
            reap()
            raise
        finally:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        report.seek(0)
        payload = report.read()
        if not payload:
            missing = 'recording tool completion' if acknowledged else 'acknowledging launch'
            raise AssertionError(f'{operation}: supervisor exited with status {process.returncode} without {missing}')
        try:
            outcome = pickle.loads(payload)
        except Exception:
            outcome = None
        if not acknowledged or process.returncode != 0 or type(outcome) is not int:
            raise AssertionError(f'{operation}: invalid tool completion record (supervisor status {process.returncode})')
        result = subprocess.CompletedProcess(argv, outcome, stdout, stderr)
        if check:
            result.check_returncode()
        return result


def interruptible_wait():
    """Defer termination until the caller has registered its child for cleanup."""
    stopping = waiting = False

    def terminate(_signum, _frame):
        nonlocal stopping
        stopping = True
        if waiting:
            raise SystemExit(128 + signal.SIGTERM)

    signal.signal(signal.SIGTERM, terminate)

    def wait_for_exit(process):
        nonlocal waiting
        try:
            waiting = True
            if stopping:
                raise SystemExit(128 + signal.SIGTERM)
            return process.wait()
        finally:
            waiting = False

    return wait_for_exit


def supervisor_status(status):
    if status < 0:
        # The watchdog relays a supervisor failure for diagnostics.
        signum = -status
        if signum != signal.SIGKILL:
            signal.signal(signum, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signum})
        os.kill(os.getpid(), signum)
    return status


def watch_command(supervisor, argv, report_fd, ready_fd, grace_seconds):
    """Own the supervisor and adopt all its descendants during forced cleanup."""
    wait_for_exit = interruptible_wait()
    with fixture_processes('fixture command watchdog') as children:
        with os.fdopen(ready_fd, 'wb'), os.fdopen(report_fd, 'wb'):
            process = subprocess.Popen([sys.executable, '-IS', supervisor,
                                        str(report_fd), str(ready_fd), *argv],
                                       start_new_session=True, pass_fds=(report_fd, ready_fd))
            children.append(process)
        try:
            status = wait_for_exit(process)
        except SystemExit:
            process.terminate()
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=grace_seconds)
            raise
    return supervisor_status(status)


def supervise_command(argv, report_fd, ready_fd):
    """Acknowledge the launch and record the tool's exact status after teardown."""
    wait_for_exit = interruptible_wait()
    with os.fdopen(report_fd, 'wb') as report:
        with fixture_processes('fixture command') as children:
            with os.fdopen(ready_fd, 'wb') as ready:
                try:
                    process = subprocess.Popen(argv, start_new_session=True)
                except (OSError, ValueError) as error:
                    pickle.dump(error, report)
                    report.flush()
                    return 1
                children.append(process)
                ready.write(LAUNCH_ACK)
            status = wait_for_exit(process)
        pickle.dump(status, report)
    return 0


def wait_for_event(event, operation, timeout):
    with fixture_timing(operation):
        if not event.wait(timeout):
            raise FixtureHang(operation, timeout)


def wait_for_future(future, operation, timeout, *, peer=None):
    with fixture_timing(operation):
        deadline = monotonic() + timeout
        if peer is not None:
            done, _ = wait((future, peer), timeout=timeout, return_when=FIRST_COMPLETED)
            if peer in done:
                peer.result()
        if not future.done():
            wait((future,), timeout=max(0, deadline - monotonic()))
        if peer is not None and peer.done():
            peer.result()
        if not future.done():
            raise FixtureHang(operation, timeout)
        return future.result()


def run_thread_fixture(action, operation, timeout, *, preserve_failure=False):
    """Bound the containing process so an executor's join cannot hang unittest."""
    FIXTURE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=FIXTURE_LOG.parent) as directory:
        report = Path(directory) / 'result.json'
        exception = Path(directory) / 'exception'

        def run():
            os.setsid()
            try:
                action()
            except FixtureHang as error:
                report.write_text(json.dumps(dict(operation=error.operation, timeout=error.timeout)))
            except BaseException as error:
                report.write_text(json.dumps(dict(traceback=traceback.format_exc())))
                if preserve_failure and isinstance(error, Exception):
                    with suppress(Exception):
                        exception.write_bytes(pickle.dumps(error))
            else:
                report.write_text(json.dumps(dict(completed=True)))

        child = multiprocessing.get_context('fork').Process(target=run)
        with fixture_timing(operation):
            try:
                with fixture_processes(operation) as children:
                    children.append(child)
                    child.start()
                    deadline = monotonic() + timeout
                    while (status := child.exitcode) is None:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise FixtureHang(operation, timeout)
                        child.join(min(.02, remaining))
            finally:
                if child.pid is not None and child.exitcode is not None:
                    child.close()

            if status != 0:
                raise AssertionError(f'{operation} exited with status {status}')
            if not report.exists():
                raise AssertionError(f'{operation} exited with status 0 without recording completion')
            result = json.loads(report.read_text())
            if result.get('completed'):
                return
            if 'traceback' not in result:
                raise FixtureHang(result['operation'], result['timeout'])
            if preserve_failure:
                try:
                    error = pickle.loads(exception.read_bytes())
                except Exception:
                    raise AssertionError(result['traceback']) from None
                error.add_note(result['traceback'])
                raise error
            raise AssertionError(result['traceback'])


SLEEPING_TREE = """
import os
from pathlib import Path
import signal
import sys
from time import sleep

if sys.argv[2] == 'ignore-interrupt':
    signal.signal(signal.SIGINT, signal.SIG_IGN)
pid = os.fork()
if pid:
    Path(sys.argv[1]).write_text(f'{os.getpid()} {pid}')
    if len(sys.argv) > 3:
        ready = Path(sys.argv[3])
        ready.parent.mkdir(parents=True, exist_ok=True)
        ready.touch()
sleep(30)
"""


def sleeping_tree(marker, *args, interrupt='default'):
    return [sys.executable, '-c', SLEEPING_TREE, str(marker), interrupt, *map(str, args)]


DETACHED_SLEEPING_TREE = """
import os
from pathlib import Path
import sys
from time import sleep

root = os.getpid()
if os.fork() == 0:
    os.setsid()
    session = os.getpid()
    if os.fork() == 0:
        os.setpgid(0, 0)
        Path(sys.argv[1]).write_text(f'{root} {session} {os.getpid()}')
sleep(30)
"""


def detached_sleeping_tree(marker):
    return [sys.executable, '-c', DETACHED_SLEEPING_TREE, str(marker)]


def assert_stopped(test, *pids):
    for pid in pids:
        test.assertGreater(pid, 0)
        deadline = monotonic() + REAP_SECONDS
        path = Path('/proc') / str(pid) / 'status'
        while True:
            try:
                status = dict(line.split(':', 1) for line in path.read_text().splitlines())
            except (FileNotFoundError, ProcessLookupError):
                break
            # A zombie has exited. A thread that reused the PID is a different process.
            if not status or status['State'].split()[0] in ('Z', 'X') or int(status['Tgid']) != pid:
                break
            test.assertLess(monotonic(), deadline, f'Fixture process {pid} is still running')
            sleep(.02)


def assert_reaped(test, *pids):
    for pid in pids:
        test.assertGreater(pid, 0)
        test.assertFalse((Path('/proc') / str(pid)).exists(),
                         f'Fixture process {pid} is still in the process table')


def assert_guarded_command(test, marker, module, setting, production, operation, invoke):
    """Substitute only the command at the real fixture's guarded launch."""
    from unittest.mock import patch

    test.assertEqual(getattr(module, setting), production)
    short = .5

    def run_sleeping(_argv, **options):
        test.assertEqual(options['timeout'], short)
        return guarded_run(detached_sleeping_tree(marker), **options)

    with (patch.object(module, setting, short), patch.object(module, 'guarded_run', run_sleeping),
          test.assertRaisesRegex(FixtureHang, operation + r'.*hung')):
        invoke()
    assert_detached_tree_reaped(test, marker)


def assert_detached_tree_reaped(test, marker):
    pids = tuple(map(int, marker.read_text().split()))
    test.assertEqual(len(set(pids)), 3)
    assert_reaped(test, *pids)


# Earlier rounds pinned these versions. Their original bytes are absent from the tree.
# Keep checking their original digests when reading the archived inventories.
ARCHIVED_INPUT_DIGESTS = {
    'generators/pcells/contracts.py': '68e8a9d8144ccbf14a18737bb578468d3587147fd5c38523fc22aae062c32935',
    'generators/pcells/hvt_rules.py': 'a99c72616936b20b5f9990721689f528629ce3e9acdebf2dce585ed921746e56',
    'generators/pcells/mos.py': 'd185704e035f20ab0290ef8aab57ac6473a853c0867c801ab4639d3f48e7dfe6',
    'generators/pcells/tapvia.py': 'a164c2a2654f05a9619a10f63f026246d28b42f25dda14ea6b08b7c15ed6ebdb',
    'models/fit/hvt/__main__.py': '3fa0f4719b449ab0490c11d23ce339c16bf443074e78e8b5fac28eeb5109387e',
    'models/fit/hvt/inputs.py': '905338e9a56677b2518aaf3fefd362d6aa57046652797278d2bfeeb26187fff9',
    'models/fit/spice.py': 'a9c4d089c1da5c8115197b80bdc1525a310f5249620fb6c9a37ae7097f3a6cb3',
    'tech/layers.json': 'dbc676dc2784b55fc593b6fc7ab77ed73417a6a64bf9c58760619aa840e616e9',
    'tech/rules.json': '4ca26413f99d0ec16a96168db05e0c1cb57228a91697fb4f7b085e843ad81370',
}


BOOTSTRAP_PROBE = """
import os
import sys

launcher, polarity = sys.argv[1:]
sys.argv[1:] = []

def reject_early_import(event, args):
    if event == 'import' and args[0] in (
            'argparse', 'pathlib', 'tempfile', 'shutil', 'bz2', 'lzma', 'numpy', 'scipy'):
        raise AssertionError('optional import before Landlock: ' + args[0])

sys.addaudithook(reject_early_import)
scope = {'__file__': launcher, '__name__': 'bootstrap_probe'}
with open(launcher, 'rb') as handle:
    exec(compile(handle.read(), launcher, 'exec'), scope)
restrict = scope['restrict']

def check_restriction(files, output, *args):
    assert os.stat(output).st_mode & 0o777 == 0o700, output
    if polarity == 'p':
        # Stand in for the bind mount. Landlock still confines the real scratch path.
        mount = os.environ['HVT_PRIVATE_TMP']
        os.path.samefile = lambda left, right: (left, right) == (mount, '/tmp')
    restrict(files, output, *args)
    sys.path.insert(0, os.getcwd())
    try:
        import unlisted_hvt_probe
    except PermissionError:
        raise SystemExit(0)
    raise AssertionError('unlisted import succeeded')

scope['restrict'] = check_restriction
if polarity == 'n':
    scope['main']()
else:
    with open(os.path.join(os.path.dirname(launcher), 'inputs.json'), 'rb') as handle:
        scope['main'](scope['json'].load(handle))
raise AssertionError('bootstrap exited before the Landlock probe')
"""


def probe_bootstrap(directory, launcher, *, cache_prefix='/dev/null',
                    python=sys.executable):
    root = Path(directory)
    polarity = launcher.parent.name
    relative = Path('models/fit/log/hvt') / polarity / launcher.name
    target = root / relative
    target.parent.mkdir(parents=True)
    source = launcher.read_bytes()
    target.write_bytes(source)
    (root / 'unlisted_hvt_probe.py').write_text('value = 4\n')
    environment = {**os.environ, 'TOOLS_PREFIX': str(root)}
    launcher_digest = hashlib.sha256(source).hexdigest()
    # Both manifests keep the original binary digests. Copy a simulator
    # with different bytes and use the real strict preflight up to Landlock.
    original = root / 'original-simulator'
    original.write_bytes(b'#!/bin/sh\necho ngspice-44.2\n')
    executable = root / 'bin/ngspice'
    executable.parent.mkdir()
    executable.write_bytes(original.read_bytes() + b'# other build\n')
    executable.chmod(0o755)
    sim_digest = hashlib.sha256(original.read_bytes()).hexdigest()
    interpreter_digest = '0' * 64
    if polarity == 'n':
        shim = root / 'probe-shim.so'
        shim.write_bytes(b'bootstrap fixture, never loaded')
        environment['ZPDK45_TMPFILE_SHIM'] = str(shim)
        linker = root / 'ld-linux-probe'
        linker.touch()
        (target.parent / 'inputs.toml').write_text(
            f'[repo]\n"{relative}" = "{launcher_digest}"\n'
            f'[system]\n"usr/bin/python3.12" = "{interpreter_digest}"\n'
            f'[prefix]\n"bin/ngspice" = "{sim_digest}"\n"{linker.name}" = "{hashlib.sha256(b"").hexdigest()}"\n'
            f'[runtime]\n"{shim.name}" = "{hashlib.sha256(shim.read_bytes()).hexdigest()}"\n')
    else:
        scratch = root / 'build/model-fit/hvt/p/scratch'
        scratch.mkdir(parents=True)
        environment['HVT_PRIVATE_TMP'] = str(scratch)
        (target.parent / 'inputs.json').write_text(
            json.dumps({'sha256': {str(relative): launcher_digest, '$TOOLS_PREFIX/bin/ngspice': sim_digest,
                                   '$SYSTEM/usr/bin/python3.12': interpreter_digest}}))
    arguments = ['-c', BOOTSTRAP_PROBE, str(target), polarity]
    return subprocess.run(
        [python, '-ISB', '-X', f'pycache_prefix={cache_prefix}', *arguments], cwd=root, env=environment,
        text=True, capture_output=True, timeout=10)


if __name__ == '__main__':
    if sys.argv[1] == '--watchdog':
        _, _, grace, supervisor, report, ready, *command = sys.argv
        sys.exit(watch_command(supervisor, command, int(report), int(ready), float(grace)))
    sys.exit(supervise_command(sys.argv[3:], int(sys.argv[1]), int(sys.argv[2])))
