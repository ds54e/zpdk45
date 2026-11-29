#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify installed tools and supervise native check commands."""

import argparse
from contextlib import ExitStack, contextmanager, suppress
import io
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import lock
else:
    import lock


ROOT = Path(__file__).resolve().parents[1]


def checkout_path(path):
    """Describe an output without exposing the checkout or scratch directory."""
    path = Path(path)
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except (OSError, RuntimeError, ValueError):
        return path.name


class NativeHang(subprocess.TimeoutExpired):
    """A native operation that stayed live until its hang guard expired."""

    def __init__(self, operation, command, timeout, output=None, stderr=None):
        super().__init__(command, timeout, output, stderr)
        self.operation = operation

    def __str__(self):
        return f"{self.operation} hung (timed out after {self.timeout:g} seconds)"


class NativeSupervisorError(subprocess.SubprocessError):
    """The supervisor did not report a valid native outcome."""


def _reap_children(native):
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if not pid:
            return False
        if pid == native.pid:
            native.returncode = os.waitstatus_to_exitcode(status)


def _signal_children(sig):
    # Once their parents exit, even children in another session are adopted here.
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    for pid in children.read_text().split():
        with suppress(ProcessLookupError):
            os.kill(int(pid), sig)


def _stop_children(events, native):
    _signal_children(signal.SIGTERM)
    grace = time.monotonic() + 0.2
    limit = grace + 5
    while not _reap_children(native):
        remaining = grace - time.monotonic()
        if remaining > 0:
            events(remaining)
        else:
            _signal_children(signal.SIGKILL)
            if time.monotonic() >= limit:
                raise RuntimeError("Could not reap the native process tree")
            # A killed parent can expose another generation of live children.
            events(0.01)


def _rejected_path(path):
    return path.with_name(path.name + ".rejected")


def rejected_output_notes(*paths, relative_to=None):
    """Describe the rejected copies left by a completed rollback."""
    for path in paths:
        rejected = _rejected_path(path.absolute())
        if os.path.lexists(rejected):
            if relative_to is not None and rejected.is_relative_to(relative_to):
                rejected = rejected.relative_to(relative_to)
            yield f"Rejected output kept at {rejected}"


@contextmanager
def _fresh_outputs(paths):
    """Stage prior files until the caller accepts their replacements."""
    if not paths:
        yield
        return

    def restore(path, backup):
        try:
            if os.path.lexists(path):
                path.replace(_rejected_path(path))
        finally:
            if backup is not None:
                backup.replace(path)

    # The previous files and their replacements stay on the same filesystem.
    with (tempfile.TemporaryDirectory(prefix="previous-", dir=paths[0].parent) as work,
          ExitStack() as rollback):
        for index, path in enumerate(paths):
            rejected = _rejected_path(path)
            if not rejected.is_symlink() and rejected.is_dir():
                shutil.rmtree(rejected)
            else:
                rejected.unlink(missing_ok=True)
            backup = None
            if os.path.lexists(path):
                backup = Path(work) / str(index)
                path.replace(backup)
            rollback.callback(restore, path, backup)
        # Acceptance dismisses the rollback callbacks.
        yield rollback.pop_all


def _supervise(command, status_fd, verdict_fd, caller, deadline, paths):
    """Wait for the native command and its descendants, including detached ones."""
    import ctypes

    cancelled = False

    def cancel(*_):
        nonlocal cancelled
        cancelled = True

    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    libc = ctypes.CDLL(None, use_errno=True)

    def report(record):
        os.write(status_fd, record + b"\n")

    with (selectors.DefaultSelector() as selector,
          _signal_events(selector) as events):
        for sig in signals:
            signal.signal(sig, cancel)
        # Reset inherited SIG_IGN before installing the wakeup handler so native
        # exit statuses remain waitable. A caught SIGCHLD wakes the selector.
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        signal.signal(signal.SIGCHLD, lambda *_: None)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, (*signals, signal.SIGCHLD))
        # Ask Linux to adopt detached descendants and cancel on caller death.
        if (libc.prctl(36, 1, 0, 0, 0) != 0  # PR_SET_CHILD_SUBREAPER
                or libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0):  # PR_SET_PDEATHSIG
            report(f"errno {ctypes.get_errno()}".encode("ascii"))
            return
        if os.getppid() != caller or cancelled:
            return

        with _fresh_outputs(paths) as accept:
            if cancelled:
                return
            try:
                native = subprocess.Popen(command)
            except OSError as error:
                report(f"errno {error.errno}".encode("ascii"))
                return
            try:
                while not _reap_children(native):
                    remaining = deadline - time.monotonic()
                    if cancelled or remaining <= 0:
                        break
                    events(remaining)
            finally:
                # Give kernel completion priority over expiry after a delayed
                # wakeup, including when the leader has already been reaped.
                live = not _reap_children(native)
                if live:
                    _stop_children(events, native)

            if cancelled:
                return
            if live:
                report(b"hung")
                return
            report(f"status {native.returncode}".encode("ascii"))
            if paths:
                selector.register(verdict_fd, selectors.EVENT_READ)
                while not cancelled:
                    if events(None):
                        if os.read(verdict_fd, 16) == b"accept":
                            accept()
                        break
        if paths and not cancelled:
            report(b"settled")


@contextmanager
def _signal_events(selector):
    """Make caught signals wake the supervisor even during blocking I/O."""
    read_fd, write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    old_wakeup = signal.set_wakeup_fd(write_fd)

    def events(timeout):
        ready = False
        for key, _ in selector.select(timeout):
            if key.fd == read_fd:
                with suppress(BlockingIOError):
                    os.read(read_fd, 4096)
            else:
                ready = True
        return ready

    try:
        selector.register(read_fd, selectors.EVENT_READ)
        yield events
    finally:
        signal.set_wakeup_fd(old_wakeup)
        os.close(read_fd)
        os.close(write_fd)


def guarded_run(command, *, operation, timeout, fresh=(), expected_exit=0,
                require_outputs=True, validate=None, **options):
    """Run a native command and retain its outputs only after acceptance."""
    return _run_native(command, operation, timeout, fresh=fresh, expected_exit=expected_exit,
                       require_outputs=require_outputs, validate=validate, **options)


def _run_native(command, operation, timeout, *, capture_output=False, input=None, check=False,
                fresh=(), expected_exit=0, require_outputs=True, validate=None,
                text=False, encoding=None, errors=None, **options):
    command = list(map(str, command))
    paths = [Path(path).absolute() for path in fresh]
    text = text or encoding is not None or errors is not None
    if capture_output:
        if options.get('stdout') is not None or options.get('stderr') is not None:
            raise ValueError("stdout and stderr cannot be used with capture_output")
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def failure():
        return NativeSupervisorError(f"{operation}: missing or invalid native supervisor status")

    def output(name, *, binary_fallback=False):
        stream = captured.get(name)
        if stream is None:
            return None
        stream.seek(0)
        try:
            return stream.read()
        except UnicodeDecodeError:
            if not binary_fallback:
                raise
            stream.buffer.seek(0)
            return stream.buffer.read()

    with ExitStack() as files:
        def pipe():
            read_fd, write_fd = os.pipe()
            return (files.enter_context(os.fdopen(read_fd, "rb")),
                    files.enter_context(os.fdopen(write_fd, "wb", buffering=0)))

        def spool():
            root = Path(__file__).resolve().parents[1] / "build"
            root.mkdir(exist_ok=True)
            stream = files.enter_context(tempfile.TemporaryFile(dir=root))
            if text:
                stream = files.enter_context(io.TextIOWrapper(stream, encoding=encoding, errors=errors))
            return stream

        # Buffered files allow the supervisor to report the verdict while it
        # still owns the prior outputs. Native stdout and stderr stay separate
        # from the control channel and cannot block a child on a full pipe.
        captured = {}
        for name in ("stdout", "stderr"):
            if options.get(name) == subprocess.PIPE:
                captured[name] = options[name] = spool()
        if input is not None:
            if options.get("stdin") is not None:
                raise ValueError("stdin cannot be used with input")
            stdin = options["stdin"] = spool()
            stdin.write(input)
            stdin.seek(0)
        elif options.get("stdin") == subprocess.PIPE:
            options["stdin"] = subprocess.DEVNULL

        status_reader, status_writer = pipe()
        verdict_reader, verdict_writer = pipe()
        status_fd, verdict_fd = status_writer.fileno(), verdict_reader.fileno()
        supervisor = [
            sys.executable, "-IB", "-c",
            "import json, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from check_tools import _supervise; "
            "_supervise(sys.argv[7:], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), "
            "float(sys.argv[5]), [Path(path) for path in json.loads(sys.argv[6])])",
            str(Path(__file__).resolve().parent), str(status_fd), str(verdict_fd), str(os.getpid()),
            str(time.monotonic() + timeout), json.dumps(list(map(str, paths))), *command,
        ]
        with subprocess.Popen(supervisor, pass_fds=(status_fd, verdict_fd),
                              start_new_session=True, **options) as process:
            status_writer.close()
            verdict_reader.close()
            try:
                record = status_reader.readline(128)
                if not record.endswith(b"\n"):
                    raise failure()
                if record == b"hung\n":
                    status = None
                else:
                    try:
                        kind, field = record.split()
                        status = int(field)
                    except ValueError:
                        raise failure() from None
                    if kind == b"errno" and status > 0:
                        raise OSError(status, os.strerror(status), command[0])
                    if kind != b"status" or not -signal.NSIG < status <= 255:
                        raise failure()
                stdout = output("stdout", binary_fallback=status is None)
                stderr = output("stderr", binary_fallback=status is None)
                if status is None:
                    raise NativeHang(operation, command, timeout, stdout, stderr)
                result = subprocess.CompletedProcess(command, status, stdout, stderr)
                if check:
                    result.check_returncode()
                if validate is not None:
                    validate(result)
                if paths:
                    accepted = status >= 0 and (expected_exit is None or status == expected_exit)
                    if accepted and require_outputs:
                        for path in paths:
                            if not path.is_file():
                                raise AssertionError(f"{operation}: missing fresh output {path.name}")
                    verdict_writer.write(b"accept" if accepted else b"restore")
                    if status_reader.readline(16) != b"settled\n":
                        raise failure()
                return result
            except BaseException as error:
                # EOF rejects staged files. SIGTERM also cancels live native
                # work when the caller is interrupted before a verdict.
                verdict_writer.close()
                process.terminate()
                process.wait()
                if isinstance(error, NativeSupervisorError):
                    stderr = output("stderr", binary_fallback=True)
                    if isinstance(stderr, bytes):
                        stderr = stderr.decode(errors="replace")
                    if stderr and stderr.strip():
                        error.args = (f"{error}\n{stderr.rstrip()}",)
                for note in rejected_output_notes(*paths):
                    error.add_note(note)
                raise


def guarded_command(command, log, *, timeout, operation=None, validate=None, **options):
    """Write the completed command's log and require success."""
    log = Path(log)

    def check_result(result):
        log.write_text(result.stdout + "\n" + result.stderr)
        if result.returncode:
            raise RuntimeError("Native command failed; see " + checkout_path(log))
        if validate is not None:
            validate(result)

    return guarded_run(command, operation=operation or log.stem, timeout=timeout, capture_output=True,
                       text=True, env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
                       validate=check_result, **options)


COMMANDS = {
    "klayout": (["-b", "-v"], r"(?m)^KLayout\s+(\d+\.\d+\.\d+)\s*$", None),
    "ngspice": (["--version"], r"\bngspice-(\d+\.\d+(?:\.\d+)?)\b", None),
    "xschem": (["--version", "--no_rcload"], r"(?m)^[ \t]*XSCHEM[ \t]+V([0-9]\S*)", None),
    "netgen": (["-batch"], r"(?m)^Netgen\s+(\d+\.\d+\.\d+)\s+compiled\b", None),
}

# With the isolated scratch environment, all executable, package and Tk
# probes finished within 0.133 s. KLayout was the slowest.
VERSION_HANG_SECONDS = 60

PYTHON_VERSIONS = """
import importlib.metadata
import json
import platform
print(json.dumps(dict(python=platform.python_version(), **{
    name: importlib.metadata.version(name) for name in ('numpy', 'scipy', 'klayout')
})))
"""

TK_VERSION = """
import tkinter
result = tkinter.Tcl().eval('expr {2+3}')
if result != '5':
    raise SystemExit(f"unexpected Tcl evaluation result {result!r}, expected '5'")
print(tkinter.TkVersion)
"""


def capture(command, stdin=None):
    environment = os.environ.copy()
    environment["QT_QPA_PLATFORM"] = "offscreen"
    # Version checks must not use an interactive display or hang at a prompt.
    environment.pop("DISPLAY", None)
    build = Path(__file__).resolve().parents[1] / "build"
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="version-", dir=build) as scratch:
        # Xschem initializes its per-user directory even for --version. Give
        # only the child process a disposable home; never alter the caller's
        # environment or initialize the user's real configuration.
        environment["HOME"] = scratch
        environment["TMPDIR"] = scratch
        result = guarded_run(command, operation=Path(command[0]).name + " version probe",
                             input=stdin or "", text=True, capture_output=True,
                             timeout=VERSION_HANG_SECONDS, env=environment, cwd=scratch)
    if result.returncode:
        raise ValueError((result.stdout + result.stderr).strip() or
                         "command exited " + str(result.returncode))
    # Keep the first stderr line separate even if stdout lacks a final newline.
    return result.stdout + "\n" + result.stderr


def compare(name, actual, pin):
    expected = pin["version"]
    observed = ".".join(actual.split(".")[:2]) if pin.get("version_match") == "major_minor" else actual
    matched = observed == expected
    print(f'{name}: {actual} (expected {expected}) {"OK" if matched else "FAIL"}')
    return matched


DIGITAL_COMMANDS = {
    "openroad": (["-version"], r"(?m)^([^\s]+)\s*$", "openroad"),
    "sta": (["-version"], r"(?m)^(\d+\.\d+\.\d+)\s*$", "opensta"),
    "yosys": (["-V"], r"(?m)^Yosys\s+(\S+)\s+\(git sha1 [^)]+\)", "yosys"),
}


def digital_pins(inputs):
    pin = next(item for item in inputs if item['name'] == 'openroad')
    record = json.loads((Path(__file__).resolve().parents[1] / pin['source']).read_text())
    if (not pin.get('install') or pin['sha256'] != record['sha256']
            or pin.get('components') != record['components']):
        raise ValueError('digital lock and source record disagree')
    return pin['components']


def check_digital(prefix, inputs, mode='required'):
    from digital_tools import verify_programs

    if mode == 'omit':
        present = [name for name in (*DIGITAL_COMMANDS, 'yosys-abc')
                   if (prefix / 'bin' / name).exists() or (prefix / 'bin' / name).is_symlink()]
        print('digital tools: ' + ('FAIL: present with digital=omit' if present else
                                  'absent (explicit digital=omit; analog checks still required)'))
        return not present
    pins = digital_pins(inputs)
    try:
        identity = next(item['sha256'] for item in inputs if item['name'] == 'openroad')
        verify_programs(prefix, identity)
        print('digital image files: SHA-256 verified')
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('digital image files: FAIL: ' + str(error))
        return False
    success = True
    for name, (arguments, pattern, component) in DIGITAL_COMMANDS.items():
        try:
            output = capture([prefix / 'bin' / name] + arguments)
            matches = set(re.findall(pattern, output))
            if len(matches) != 1:
                raise ValueError('no unambiguous version in output: ' + output.strip())
            success = compare(name, matches.pop(), pins[component]) and success
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(name + ': FAIL: ' + str(error))
            success = False
    if not os.access(prefix / 'bin/yosys-abc', os.X_OK):
        print('yosys-abc: FAIL: missing executable')
        success = False
    return success


def check(prefix, inputs, digital='required'):
    pins = {item["name"]: item for item in inputs}
    python = prefix / "bin" / "python"
    success = True
    try:
        wheels = lock.librelane_wheel_inputs(inputs, lock.load_lock(lock.LIBRELANE_LOCK))
        wheel_dir = prefix / lock.LIBRELANE_WHEEL_DIR
        expected = {wheel["filename"] for wheel in wheels}
        unexpected = {path.name for path in wheel_dir.iterdir()} - expected
        if unexpected:
            raise ValueError("unexpected directory entries: " + ", ".join(sorted(unexpected)))
        for wheel in wheels:
            lock.verify_input(wheel, wheel_dir / wheel["filename"])
        print("LibreLane wheels: SHA-256 verified")
    except (OSError, ValueError, KeyError) as error:
        print("LibreLane wheels: FAIL: " + str(error))
        success = False
    if (prefix / "share" / "doc" / "xschem").exists():
        print("xschem documentation/examples: FAIL: unwanted installed files")
        success = False
    try:
        versions = json.loads(capture([python, "-I", "-c", PYTHON_VERSIONS]))
        for name, distribution in (("python", "python"), ("numpy", "numpy"),
                                   ("scipy", "scipy"), ("klayout-python", "klayout")):
            success = compare(name, versions[distribution], pins[name]) and success
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print("Python/packages: FAIL: " + str(error))
        success = False
    try:
        version = capture([python, "-I", "-c", TK_VERSION]).strip()
        print(f"Tk: {version} OK")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("Tk: FAIL: LibreLane requires tkinter from python3.12-tkinter. " + str(error))
        success = False
    for name, (arguments, pattern, stdin) in COMMANDS.items():
        try:
            output = capture([prefix / "bin" / name] + arguments, stdin)
            matches = set(re.findall(pattern, output))
            if len(matches) != 1:
                raise ValueError("no unambiguous version in output: " + output.strip())
            success = compare(name, matches.pop(), pins[name]) and success
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(name + ": FAIL: " + str(error))
            success = False
    try:
        success = check_digital(prefix, inputs, digital) and success
    except (OSError, ValueError, KeyError) as error:
        print("digital tools: FAIL: " + str(error))
        success = False
    return success


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--lock", default=lock.DEFAULT_LOCK, type=Path)
    parser.add_argument("--digital", choices=("required", "omit"),
                        default=os.environ.get("TOOLS_DIGITAL", "required"))
    args = parser.parse_args()
    if args.digital not in ("required", "omit"):
        parser.error("TOOLS_DIGITAL must be required or omit")
    return 0 if check(args.prefix.resolve(), lock.load_lock(args.lock), args.digital) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError) as error:
        sys.exit("version check failed: " + str(error))
