# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Execute the two IO benches without importing the core model configuration."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from . import inputs

ERROR_LINE = re.compile(
    r'^\s*(?:error\b|fatal\b)|unknown parameter|unrecognized parameter|no such (?:vector|device|model)',
    re.IGNORECASE | re.MULTILINE,
)


class MeasurementError(RuntimeError):
    pass


def showmod_values(trace):
    values = {name.lower(): float(value) for name, value in re.findall(
        r'^\s*([a-zA-Z]\w*)[ \t]+([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*$', trace, re.MULTILINE)}
    if not values:
        raise MeasurementError('showmod default table could not be parsed')
    return values


class Simulator:
    def __init__(self, scratch, executable, *, execution_log=None):
        self.scratch, self.execution_log = inputs.run_paths(scratch, execution_log)
        self.executable = executable
        self.invocations = 0

    def _invoke(self, kind, args, directory, timeout):
        self.invocations += 1
        code = None
        stderr = ''
        outcome = 'LAUNCH_ERROR'
        try:
            proc = subprocess.run([self.executable, '-n', '-Dno_spinit', *args], cwd=directory,
                                  capture_output=True, text=True, timeout=timeout)
            code, stderr = proc.returncode, proc.stderr
            outcome = 'NONZERO' if code else 'EXIT_ZERO'
        except subprocess.TimeoutExpired as exc:
            outcome = 'TIMEOUT'
            stderr = (exc.stderr or b'').decode(errors='replace')
            raise MeasurementError(f'ngspice {kind} timed out') from exc
        finally:
            lines = stderr.splitlines()
            record = dict(execution_id=f'{self.scratch.name}-{self.invocations}', kind=kind,
                          outcome=outcome, exit_code=code, stderr_line_count=len(lines),
                          first_stderr_error_line=next((s.strip() for s in lines if ERROR_LINE.search(s)), None),
                          stderr_sha256=hashlib.sha256(stderr.encode()).hexdigest())
            with self.execution_log.open('a') as handle:
                print(json.dumps(record, sort_keys=True), file=handle)
        trace = proc.stdout
        if stderr:
            trace += ('' if trace.endswith('\n') else '\n') + stderr
        if kind == 'bench':
            (directory / 'showmod.log').write_text(trace)
        if code or ERROR_LINE.search(trace):
            raise MeasurementError(f'ngspice {kind} failed (exit {code}): {trace[-2500:]}')
        return trace

    def version(self):
        return self._invoke('version', ['--version'], self.scratch, 10).strip()

    def _bench(self, deck, directory):
        (directory / 'bench.cir').write_text(deck)
        return self._invoke('bench', ['-b', 'bench.cir'], directory, 180)

    def defaults(self, polarity, *, deck_path):
        from .nominal import default_deck
        self.require_polarity(polarity)
        if Path(deck_path).resolve().parent != self.scratch:
            raise ValueError('default deck outside thick-oxide run')
        deck = default_deck(polarity)
        Path(deck_path).write_text(deck)
        with tempfile.TemporaryDirectory(prefix='default-', dir=self.scratch) as directory:
            trace = self._bench(deck, Path(directory))
        return showmod_values(trace), trace

    def require_polarity(self, polarity):
        if self.scratch.parent != inputs.run_parent(polarity):
            raise ValueError('polarity differs from thick-oxide output')

    def nominal(self, polarity, vector=None):
        from .nominal import _nominal_deck
        self.require_polarity(polarity)
        deck = _nominal_deck(polarity, vector)
        directory = self.scratch / ('nominal' if vector is None else f'point-{self.invocations + 1:04d}')
        directory.mkdir()
        trace = self._bench(deck, directory)
        return directory, trace
