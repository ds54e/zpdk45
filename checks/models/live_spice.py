# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Record live checks using the authenticated fit simulator's measurement code."""
from hashlib import sha256
import subprocess

from checks.common import single_thread_env
from checks.mixed.execution import InvocationTimeout, invocation, run_process
from models.fit.spice import Deadline, MeasurementError, Simulator


class LiveSimulator(Simulator):
    VERSION_HANG_GUARD_S = 60

    def _invoke(self, command, *, kind, **kwargs):
        if kind == 'version':
            kwargs['timeout'] = self.remaining(self.VERSION_HANG_GUARD_S)
        number = self._invocations + 1
        case = f'{self.option}-{kind}-{number:04d}'
        timings = self.execution_log.parent / f'timings-{self._session}'
        with invocation(timings/f'{case}.json', command, case=case, mode=self.option,
                        timeout=kwargs['timeout'], tool='ngspice') as row:
            if kind == 'bench':
                kwargs['env'] = single_thread_env(kwargs.get('env'))
                row['deck_sha256'] = sha256((kwargs['cwd']/'bench.cir').read_bytes()).hexdigest()
            # Keep the fit's execution records while using the live check's
            # process watchdog for the command itself.
            self._invocations += 1
            try:
                result = run_process(command, stderr=subprocess.PIPE, **kwargs)
            except subprocess.TimeoutExpired as exc:
                self._record_execution(kind, None, exc.stderr, 'TIMEOUT')
                raise
            except subprocess.CalledProcessError as exc:
                self._record_execution(kind, exc.returncode, exc.stderr, 'NONZERO')
                raise
            except OSError:
                self._record_execution(kind, None, None, 'LAUNCH_ERROR')
                raise
            self._record_execution(kind, result.returncode, result.stderr,
                                   'EXIT_ZERO' if result.returncode == 0 else 'NONZERO')
            row['exit_status'] = result.returncode
        if result.returncode < 0:
            raise subprocess.CalledProcessError(result.returncode, command, result.stdout, result.stderr)
        return result

    def execute(self, deck, outputs=(), allow_error=False):
        try:
            return super().execute(deck, outputs, allow_error)
        except Deadline as exc:
            if isinstance(exc.__cause__, InvocationTimeout):
                raise Deadline(f'{exc.__cause__.case}: {exc}') from exc
            raise
        except MeasurementError as exc:
            # The historical fit treats a timed-out deck as a measurement error.
            # A live check needs the named infrastructure failure from the launcher.
            if isinstance(exc.__cause__, InvocationTimeout):
                raise exc.__cause__ from None
            raise
