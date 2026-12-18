# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Linux subprocess supervision. Adopt and reap only this invocation's tree."""
import ctypes
import json
import os
from pathlib import Path
import signal
import subprocess
import time


def prctl(option, value):
    if ctypes.CDLL(None, use_errno=True).prctl(option, value, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


CHILDREN = Path('/proc/thread-self/children')


def kill_children():
    # Kill only direct children. Their orphans are then adopted here regardless
    # of process group or session. No other thread reaps PIDs on this list.
    for pid in CHILDREN.read_text().split():
        try:
            os.kill(int(pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def wait_for_tree(leader, deadline, interval, cancelled, *, on_reap=None):
    """Drain the tree, returning the leader's status and usage if reaped here."""
    expired = timed_out = False
    result = (None, None)
    while True:
        try:
            pid, status, usage = os.wait4(-1, os.WNOHANG)
        except ChildProcessError:
            return (*result, timed_out)
        if pid:
            if pid == leader:
                status = os.waitstatus_to_exitcode(status)
                if on_reap is not None:
                    on_reap(status)
                result = status, usage
            continue
        if expired or cancelled():
            timed_out = True
            kill_children()
            time.sleep(interval)
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # Recheck after observing the deadline in case we were descheduled
            # between the last wait4 and the clock read.
            expired = True
        else:
            time.sleep(min(interval, remaining))


def supervise(report, parent, deadline, interval, argv):
    stopping = False

    def cancel(*_):
        nonlocal stopping
        stopping = True

    def cancelled():
        return stopping

    def send(value):
        print(json.dumps(value), file=report, flush=True)

    signal.signal(signal.SIGTERM, cancel)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    prctl(36, 1)  # PR_SET_CHILD_SUBREAPER
    prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    if stopping or os.getppid() != parent:
        return
    CHILDREN.read_text()  # Check that Linux exposes children before launching.
    try:
        child = subprocess.Popen(argv)
    except OSError as exc:
        send({'error': [exc.errno, exc.strerror, exc.filename]})
        return

    def record_status(status):
        child.returncode = status

    drained = False
    try:
        send({'pid': child.pid})
        status, usage, timed_out = wait_for_tree(child.pid, deadline, interval, cancelled, on_reap=record_status)
        drained = True
    finally:
        # An interrupted wait can leave adopted descendants after the leader exits.
        if not drained:
            wait_for_tree(child.pid, time.monotonic(), interval, cancelled, on_reap=record_status)
    if status is None:
        raise ChildProcessError('watchdog did not reap the leader')
    send({'status': status, 'usage': tuple(usage), 'timed_out': timed_out})


def run(args):
    fd, parent_pid, end, poll, *command = args
    with os.fdopen(int(fd), 'w', encoding='ascii') as report:
        supervise(report, int(parent_pid), float(end), float(poll), command)
