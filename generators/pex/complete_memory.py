# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Supervise admitted window solves from the waiting layout reader on Linux."""
import json
import os
from pathlib import Path
import signal
import subprocess


PROCESS_LIMIT = 2_000_000_000
HEADROOM = 64_000_000


class GuardReached(ValueError):
    """Only a measured resident-memory stop may transfer a group to the present rules."""

    def __init__(self, section, key, peak, limit):
        super().__init__(section, key, peak, limit)
        self.section, self.key, self.peak, self.limit = self.args

    def __str__(self):
        return (f'{self.section}: admitted section reached resident memory guard '
                f'({self.peak} bytes, limit {self.limit} bytes)')


def guard_threshold(limit):
    return limit - min(HEADROOM, limit // 20)


def check_peak(section, key, peak, limit):
    if peak >= guard_threshold(limit):
        raise GuardReached(section, key, peak, limit)


def resident_bytes(fields):
    return next((int(line.split()[1])*1024 for line in fields if line.startswith('VmRSS:')), 0)


def obtain(directory, activity, item):
    """Publish the executing section before entering native sparse factorization."""
    from generators.pex import complete_order
    name, key, mesh = item
    active = Path(activity)/str(os.getpid()) if activity else None
    if active:
        staging = active.with_suffix('.tmp')
        staging.write_text(json.dumps([name,key]))
        staging.replace(active)
    try:
        status = Path('/proc/self/status')
        check_peak(name, key, resident_bytes(status.read_text().splitlines()), PROCESS_LIMIT)
        result = complete_order.obtain(directory, (key, mesh))
        check_peak(name, key, resident_bytes(status.read_text().splitlines()), PROCESS_LIMIT)
        return result
    except (MemoryError, RuntimeError) as exc:
        if isinstance(exc, RuntimeError) and 'memory' not in str(exc).lower():
            raise
        raise ValueError(f'{name}: allocation failed inside the admitted section '
                         f'(resident limit {PROCESS_LIMIT} bytes)') from exc
    finally:
        if active:
            active.unlink(missing_ok=True)


def monitored_run(argv, folder, activity, env, cwd):
    """Sample active solves from the existing reader, including during native calls."""
    with (folder/'messages').open('w+') as messages, subprocess.Popen(
            argv, cwd=cwd, env=env, stdout=messages, stderr=messages, start_new_session=True) as child:
        while child.poll() is None:
            for marker in activity.iterdir():
                if not marker.name.isdecimal():
                    continue
                try:
                    section, key = json.loads(marker.read_text())
                    fields = (Path('/proc')/marker.name/'status').read_text().splitlines()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                pid = int(marker.name)
                parent = next((int(v.split()[1]) for v in fields if v.startswith('PPid:')), None)
                if pid != child.pid and parent != child.pid:
                    continue
                try:
                    check_peak(section, key, resident_bytes(fields), PROCESS_LIMIT)
                except GuardReached:
                    # Terminate this invocation and its pool before replanning.
                    # The committed store entries remain valid after termination.
                    os.killpg(child.pid, signal.SIGKILL)
                    raise
            try:
                child.wait(timeout=.01)
            except subprocess.TimeoutExpired:
                pass
        messages.seek(0)
        return subprocess.CompletedProcess(argv, child.returncode, stderr=messages.read())
