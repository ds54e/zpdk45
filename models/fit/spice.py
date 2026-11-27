# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline ngspice adapter. Only session-authored decks are executed."""
import math
import json
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from .config import model, model_spec


class MeasurementError(RuntimeError):
    pass


class ExtractionError(MeasurementError):
    """Finite simulator data do not support the requested physical extraction."""


class DependencyError(ExtractionError):
    """A required upstream physical extraction is unavailable."""


class Deadline(TimeoutError):
    pass


class Simulator:
    def __init__(self, deadline=None, *, execution_log=None, option='svt', scratch=None):
        if option not in ('svt', 'hvt'):
            raise ValueError(f'unknown threshold option {option}')
        self.option = option
        self.scratch = scratch
        self.executable = os.environ.get('NGSPICE', 'ngspice')
        self.deadline = deadline
        self.calls = 0
        self.last_excerpt = ''
        if execution_log is None:
            directory = 'build/mod-tt-fixed-inputs' if option == 'svt' else 'build/model-fit/hvt'
            execution_log = Path(directory) / 'ngspice-executions.jsonl'
        self.execution_log = Path(execution_log)
        self._session = str(time.time_ns())
        self._invocations = 0

    def remaining(self, cap=90):
        if self.deadline is None:
            return cap
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Deadline('job wall cap reached')
        return min(cap, remaining)

    def _record_execution(self, kind, exit_code, stderr, outcome):
        if isinstance(stderr,bytes):stderr=stderr.decode('utf-8',errors='replace')
        stderr=stderr or ''
        lines=stderr.splitlines()
        first=next((line.strip() for line in lines if re.search(
            r'(?i)\berror\b|\bfatal\b|unknown parameter|unrecognized parameter|no such (?:vector|device|model)',line)),None)
        record={'execution_id':self._session+'-'+str(self._invocations),
                'kind':kind,'exit_code':exit_code,'outcome':outcome,
                'first_stderr_error_line':first,'stderr_line_count':len(lines),
                'stderr_sha256':hashlib.sha256(stderr.encode('utf-8')).hexdigest()}
        # Raw first lines may contain simulator temporary paths: job-local build only.
        self.execution_log.parent.mkdir(parents=True,exist_ok=True)
        with self.execution_log.open('a') as handle:
            handle.write(json.dumps(record,sort_keys=True,separators=(',',':'))+'\n')

    def _invoke(self, command, *, kind, **kwargs):
        self._invocations+=1
        try:
            result=subprocess.run(command,stderr=subprocess.PIPE,**kwargs)
        except subprocess.TimeoutExpired as exc:
            self._record_execution(kind,None,getattr(exc,'stderr',None),'TIMEOUT')
            raise
        except subprocess.CalledProcessError as exc:
            self._record_execution(kind,exc.returncode,getattr(exc,'stderr',None),'NONZERO')
            raise
        except OSError:
            self._record_execution(kind,None,None,'LAUNCH_ERROR')
            raise
        self._record_execution(kind,result.returncode,getattr(result,'stderr',None),
                               'EXIT_ZERO' if result.returncode==0 else 'NONZERO')
        return result

    def version(self):
        p = self._invoke([self.executable, '-n', '-Dno_spinit', '--version'], kind='version', text=True,
                           stdout=subprocess.PIPE,
                           timeout=self.remaining(10), check=True)
        output=p.stdout
        stderr=getattr(p,'stderr','') or ''
        if stderr:output+=('\n' if output and not output.endswith('\n') else '')+stderr
        if not re.search(r'ngspice[-\s]+44\.2\b', output, re.I):
            raise MeasurementError('ngspice 44.2 required: ' + output[:300])
        return output.strip()

    def execute(self, deck, outputs=(), allow_error=False):
        with tempfile.TemporaryDirectory(prefix='r1-', dir=self.scratch) as temp:
            path = Path(temp)
            (path/'bench.cir').write_text(deck)
            self.calls += 1
            try:
                p = self._invoke([self.executable, '-n', '-Dno_spinit', '-b', 'bench.cir'], kind='bench', cwd=path,
                                   text=True, stdout=subprocess.PIPE,
                                   timeout=self.remaining(180))
            except subprocess.TimeoutExpired as exc:
                if self.deadline and time.monotonic() >= self.deadline:
                    raise Deadline('job wall cap reached') from exc
                raise MeasurementError('ngspice bench timed out') from exc
            output=p.stdout
            stderr=getattr(p,'stderr','') or ''
            if stderr:output+=('\n' if output and not output.endswith('\n') else '')+stderr
            self.last_excerpt = output[-2500:]
            failed = p.returncode != 0 or bool(re.search(
                r'(?im)^\s*(?:error\b|fatal\b)|unknown parameter|unrecognized parameter|no such (?:vector|device|model)', output))
            if allow_error:
                return failed, self.last_excerpt
            if failed:
                raise MeasurementError(self.last_excerpt)
            if not outputs:
                return output
            import numpy as np
            result = {}
            for name in outputs:
                file = path/name
                if not file.is_file():
                    raise MeasurementError('missing bench output ' + name + ': ' + self.last_excerpt)
                try:
                    # wr_vecnames emits one header line; all other fields are numbers.
                    array = np.loadtxt(file, skiprows=1, ndmin=2)
                except ValueError as exc:
                    raise MeasurementError('unparseable output ' + name) from exc
                if not array.size or not np.all(np.isfinite(array)):
                    raise MeasurementError('empty or nonfinite output ' + name)
                result[name] = array
            return result

    def default_deck(self, polarity):
        # No process values supplied: the runtime is the default-value authority.
        name, _ = model_spec(polarity, self.option)
        bias = -1 if self.option == 'hvt' and polarity == 'p' else 1
        return ('BSIM4 default parameters\n' + model(polarity, {}, binned=False, option=self.option)
                + f'vg g 0 {bias}\nvd d 0 {bias}\nvs s 0 0\n'
                + 'm0 d g s 0 ' + name
                + ' l=1u w=1u ad=0 as=0 pd=0 ps=0\n'
                + '.control\nop\nshowmod\nquit\n.endc\n.end\n')

    def defaults(self, polarity, *, deck_path=None):
        deck = self.default_deck(polarity)
        if deck_path is not None:
            Path(deck_path).write_text(deck)
        output = self.execute(deck)
        values = {}
        for line in output.splitlines():
            match = re.fullmatch(r'\s*([a-zA-Z][\w]*)\s+([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*', line)
            if match:
                values[match[1].lower()] = float(match[2])
        if not values:
            raise MeasurementError('showmod default table could not be parsed: ' + output[-1500:])
        return values, output

    def diagnostics(self, polarity, parameters):
        """Standard OP device summaries of this session's own model; no model changes."""
        lines=self.circuit(polarity,parameters,[{'l':0.05e-6},{'l':1e-6}],vg=1,vd=1)
        lines += ['op','show m0','show m1','showmod']
        return self.execute(self.finish(lines))

    def circuit(self, polarity, parameters, devices, vg=0, vd=0, temp=27,
                gate_ac=0, drain_ac=0, save_split=False, exchanged=False):
        sign = 1 if polarity == 'n' else -1
        name, _ = model_spec(polarity, self.option)
        lines = ['Transistor terminal measurements', model(polarity, parameters, option=self.option),
                 '.options reltol=1e-7 abstol=1e-18 vntol=1e-9',
                 '.temp ' + str(temp),
                 f'vg g 0 dc {sign*vg:.15g} ac {gate_ac}',
                 f'vd d 0 dc {sign*vd:.15g} ac {drain_ac}']
        for i, device in enumerate(devices):
            length, width = device['l'], device.get('w', 1e-6)
            pins = f's{i} g{i} d{i}' if exchanged else f'd{i} g{i} s{i}'
            geometry = dict(device)
            if exchanged:
                for drain, source in (('ad', 'as'), ('pd', 'ps')):
                    geometry[drain], geometry[source] = device.get(source, 0), device.get(drain, 0)
            # Independent zero-volt probes measure each terminal, including Ig.
            lines += [f'vg{i} g{i} g 0', f'vd{i} d{i} d 0', f'vs{i} s{i} 0 0',
                      f'm{i} {pins} 0 {name} l={length:.15g} w={width:.15g} nf=1 '
                      + ' '.join(f'{k}={geometry.get(k,0):.15g}' for k in ('ad','as','pd','ps'))]
        lines += ['.control', 'set noaskquit', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17']
        if save_split:
            lines += ['save all ' + ' '.join(f'@m{i}[igcs] @m{i}[igcd]' for i in range(len(devices)))]
        return lines

    @staticmethod
    def finish(lines):
        return '\n'.join(lines + ['quit', '.endc', '.end', ''])

    def dc(self, polarity, parameters, devices, vd=1, temp=27, mesh=False,
           maximum=1, step=0.005, split=False):
        sign = 1 if polarity == 'n' else -1
        lines = self.circuit(polarity, parameters, devices, vd=vd, temp=temp, save_split=split)
        command = f'dc vg 0 {sign*maximum:.15g} {sign*step:.15g}'
        if mesh:
            command += f' vd 0 {sign*maximum:.15g} {sign*step:.15g}'
        lines += [command]
        vectors = []
        for i in range(len(devices)):
            vectors += [f'i(vs{i})', f'i(vd{i})', f'i(vg{i})']
            if split:
                vectors += [f'@m{i}[igcs]', f'@m{i}[igcd]']
        # Explicit Vd makes the ordering and full-mesh extent independently checkable.
        lines += ['wrdata dc.dat v(g) v(d) ' + ' '.join(vectors)]
        return self.execute(self.finish(lines), ['dc.dat'])['dc.dat'][:,1:]

    def point(self, polarity, parameters, devices, vg, vd, temp=27):
        lines = self.circuit(polarity, parameters, devices, vg, vd, temp)
        lines += ['op', 'wrdata op.dat ' + ' '.join(
            f'i(vs{i}) i(vd{i}) i(vg{i})' for i in range(len(devices)))]
        return self.execute(self.finish(lines), ['op.dat'])['op.dat'][0,1:]

    def ac(self, polarity, parameters, devices, biases, excitation='gate', *, exchanged=False):
        lines = self.circuit(polarity, parameters, devices,
                             gate_ac=int(excitation == 'gate'), drain_ac=int(excitation == 'drain'),
                             exchanged=exchanged)
        sign = 1 if polarity == 'n' else -1
        files = []
        for j, (vg, vd) in enumerate(biases):
            name = f'ac{j}.dat'; files.append(name)
            lines += [f'alter vg dc={sign*vg:.15g}', f'alter vd dc={sign*vd:.15g}',
                      'ac lin 1 1e6 1e6']
            vectors = []
            for i in range(len(devices)):
                for terminal in ('g','d'):
                    variable = f'y{terminal}{i}'
                    # Probe branch is opposite to the positive device-terminal current.
                    lines += [f'let {variable} = imag(-i(v{terminal}{i})) / (2*pi*1e6)']
                    vectors.append(variable)
            lines += ['wrdata ' + name + ' ' + ' '.join(vectors), 'destroy $curplot']
        outputs = self.execute(self.finish(lines), files)
        return [outputs[name][0,1:] for name in files]

    def noise(self, polarity, parameters, biases, spectrum=False):
        """Current noise via ideal noiseless transimpedance, all device noise on."""
        sign = 1 if polarity == 'n' else -1
        outputs = []
        for v in biases:
            lines = self.circuit(polarity, parameters, [{'l':1e-6}],
                                 vg=v, vd=v, gate_ac=1)
            # vd0 senses drain current; H is an ideal noiseless current-controlled source.
            lines.insert(lines.index('.control'), 'hnoise out 0 vd0 1')
            lines += [('noise v(out) vg dec 10 1 5e4' if spectrum else 'noise v(out) vg lin 1 10 10'),
                      'setplot noise1',
                      'let sid = onoise_spectrum * onoise_spectrum',
                      'wrdata noise.dat sid']
            outputs.append(self.execute(self.finish(lines), ['noise.dat'])['noise.dat'][:, :2])
        return outputs
