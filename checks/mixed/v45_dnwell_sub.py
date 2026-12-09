# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Simulate three predictive substrate return paths or replay their sealed report.

Isolation is the minimum -20 log10(|Vvictim/Vdigital|) on the AC grid. Gain is
the minimum improvement at matching frequencies. victim_peak_mv measures the
isolated body voltage excursion from its initial value during digital switching.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
from contextlib import contextmanager, suppress
from hashlib import sha256
import math
import os
import re
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory

from checks.common import ROOT, single_thread_env
from examples.sram.bit.measure import load_samples
from generators.klayout.manifest import executable
from tools.single_die_closure import open_regular_file
from tools.strict_io import (DIRECTORY_FLAGS, SEARCH_FLAGS, atomic_write_file, canonical_json,
                             parse_strict_json, private_parent, safe_path)

sys.path.pop(0)

PATHS = ('psub', 'guard', 'dnwell')
FAULTS = ('none', 'dnwell_removed', 'kelvin_return_shorted')
STEPS_PER_DECADE = 20  # Project value for the AC sample density.
MIN_GAIN_DB = 12.0
DEFAULT_REPORT = ROOT / 'build/v45-dnwell-sub/report.json'


def deck(fault, psub_v, dnwell_v):
    if fault not in FAULTS:
        raise ValueError('unknown substrate fault')
    if not all(type(v) in (float, int) and math.isfinite(v) for v in (psub_v, dnwell_v)):
        raise ValueError('bias must be a finite voltage')
    if dnwell_v <= psub_v:
        raise ValueError('ERC requires V_dnwell > V_psub for reverse bias')
    bridge = {'none': '', 'dnwell_removed': 'Rshort tub sub_d 1m',
              'kelvin_return_shorted': 'Rshort kelvin sub_g 1m'}[fault]
    return f"""Predictive substrate coupling coupon
* All fixture elements, biases and pulse timings are project values.
Vpsub ref 0 {psub_v:.17g}
Vbias bias 0 {dnwell_v:.17g}
Vdigital digital 0 DC 0 AC 1 PULSE(0 1 1n 100p 100p 4n 10n)
* Identical drain-to-substrate injection and bulk contact in each coupon.
.subckt injection digital sub ref
Cdrain digital sub 2p
Rbulk sub ref 10
.ends
Xbulk_p digital sub_p ref injection
Xbulk_g digital sub_g ref injection
Xbulk_d digital sub_d ref injection
* Identical analog body taps and input loads in all three coupons.
.subckt victim local body ref
Rspread local body 500
Rtap body ref 1k
Cload body ref 100f
.ends
Xp sub_p body_p ref victim
Xg sub_g body_g ref victim
Rring body_g kelvin 5
Rkelvin kelvin ref 50
* Both p regions are diode anodes. CJO supplies the voltage-dependent
* junction capacitance. Rwell and the tub spreading resistance in Xd
* put finite resistance between each junction and its bias contact.
Douter sub_d well junction
Dinner tub well junction
.model junction D(IS=1e-15 CJO=500f VJ=0.8 M=0.5)
Rwell well bias 200
* Local p-well contact returns displacement current to the quiet body bias.
Rpwell tub ref 100
Xd tub body_d ref victim
{bridge}
.control
set wr_vecnames
set wr_singlescale
set numdgt=17
ac dec {STEPS_PER_DECADE} 10Meg 1G
let psub = -db(v(body_p)/v(digital))
let guard = -db(v(body_g)/v(digital))
let dnwell = -db(v(body_d)/v(digital))
wrdata ac.dat psub guard dnwell
tran 5p 20n
let psub = v(body_p)-v(ref)
let guard = v(body_g)-v(ref)
let dnwell = v(body_d)-v(ref)
let outer_bias = v(well)-v(sub_d)
let inner_bias = v(well)-v(tub)
wrdata tran.dat psub guard dnwell v(digital) outer_bias inner_bias
quit
.endc
.end
"""


def summarize(work):
    freq, db = load_samples(work / 'ac.dat', 'frequency', PATHS, 1e7, 1e9)
    grid = [1e7 * 10**(i / STEPS_PER_DECADE) for i in range(2 * STEPS_PER_DECADE + 1)]
    if len(freq) != len(grid) or any(not math.isclose(f, g) for f, g in zip(freq, grid)):
        raise ValueError('incomplete 10 MHz to 1 GHz grid')
    metrics = {f'isolation_{name}_db': min(db[name]) for name in PATHS}
    for name in ('guard', 'dnwell'):
        metrics[f'{name}_gain_db'] = min(a - b for a, b in zip(db[name], db['psub']))

    vectors = (*PATHS, 'v(digital)', 'outer_bias', 'inner_bias')
    _, tran = load_samples(work / 'tran.dat', 'time', vectors, 0, 20e-9)
    if min(tran['outer_bias']) <= 0 or min(tran['inner_bias']) <= 0:
        raise ValueError('ERC lost reverse junction bias during switching')
    if min(tran['v(digital)']) != 0 or max(tran['v(digital)']) != 1:
        raise ValueError('missing digital switching excursion')
    peaks = {name: 1000 * max(abs(v - tran[name][0]) for v in tran[name]) for name in PATHS}
    if not all(peak > 0 for peak in peaks.values()):
        raise ValueError('missing switched victim response')
    return dict(metrics, victim_peak_mv=peaks['dnwell'], path_peak_mv=peaks)


def simulate(fault='none', psub_v=0.0, dnwell_v=1.0):
    circuit = deck(fault, psub_v, dnwell_v)
    binary = executable('ngspice')
    env = single_thread_env(extra={'LC_ALL': 'C'})
    command = [binary, '-n', '-Dno_spinit']
    with TemporaryDirectory(prefix='dnwell-') as scratch:
        work = Path(scratch)
        opts = dict(cwd=work, capture_output=True, text=True, timeout=30)
        version = subprocess.run([*command, '--version'], env=env, check=True, **opts)
        if not re.search(r'^\*\* ngspice-44\.2\s', version.stdout, re.M):
            raise ValueError('expected pinned ngspice 44.2')
        atomic_write_file(work / 'coupon.cir', circuit.encode('ascii'))
        result = subprocess.run([*command, '-b', 'coupon.cir'], env=env, check=True, **opts)
        log = result.stdout + result.stderr
        if re.search(r'^\s*(error|fatal|doanalyses|.*aborted)\b', log, re.I | re.M):
            raise ValueError(f'ngspice failed: {log[-1200:]}')
        metrics = summarize(work)
    inputs = dict(deck=circuit, harness_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                  ngspice_sha256=sha256(Path(binary).read_bytes()).hexdigest(), omp_thread_limit=1)
    passed = metrics['dnwell_gain_db'] >= MIN_GAIN_DB and metrics['guard_gain_db'] > 0
    report = dict(metrics, status='pass' if passed else 'fail', ngspice_version='44.2',
                  fault=fault, psub_v=psub_v, dnwell_v=dnwell_v,
                  input_digest=sha256(canonical_json(inputs)).hexdigest())
    report['sha256'] = sha256(canonical_json(report)).hexdigest()
    return report


def verify(path):
    with open_regular_file(safe_path(path)) as stream:
        report = parse_strict_json(stream.read(), 'substrate report')
    if not isinstance(report, dict):
        raise ValueError('expected a report object')
    seal = report.pop('sha256', None)
    if seal != sha256(canonical_json(report)).hexdigest():
        raise ValueError('report SHA-256 mismatch')
    replay = simulate(report.get('fault'), report.get('psub_v'), report.get('dnwell_v'))
    if replay['sha256'] != seal:
        raise ValueError('report differs from live replay')
    return replay


@contextmanager
def report_parent(path):
    """Open or create the output directory one no-follow component at a time."""
    fd = os.open(path.anchor, SEARCH_FLAGS)
    try:
        for component in path.parts[1:]:
            try:
                child = os.open(component, SEARCH_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                with suppress(FileExistsError):
                    os.mkdir(component, 0o700, dir_fd=fd)
                child = os.open(component, SEARCH_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        directory = os.open('.', DIRECTORY_FLAGS, dir_fd=fd)
        try:
            private_parent(directory)
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(fd)


def publish_report(path, data):
    """Link the complete report into its pinned parent only if the name is free."""
    with report_parent(path.parent) as parent:
        prefix = '.stage-' if not path.name.startswith('.stage-') else '.report-'
        with NamedTemporaryFile(dir=f'/proc/self/fd/{parent}', prefix=prefix) as staged:
            os.fchmod(staged.fileno(), 0o600)
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
            os.link(Path(staged.name).name, path.name, src_dir_fd=parent, dst_dir_fd=parent,
                    follow_symlinks=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    sim = commands.add_parser('simulate', help='measure and publish a sealed JSON report')
    sim.add_argument('--fault', choices=FAULTS, default='none')
    sim.add_argument('--psub-v', type=float, default=0.0)
    sim.add_argument('--dnwell-v', type=float, default=1.0)
    sim.add_argument('--out', type=Path, default=DEFAULT_REPORT, help='new output JSON file')
    check = commands.add_parser('verify', help='check the seal and reproduce the measurements')
    check.add_argument('--report', '--out', type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args(argv)
    try:
        if args.command == 'simulate':
            path = safe_path(args.out, allow_missing=True)
            report = simulate(args.fault, args.psub_v, args.dnwell_v)
            publish_report(path, canonical_json(report))
        else:
            report = verify(args.report)
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as error:
        print(f'Substrate isolation check failed: {error}', file=sys.stderr)
        return 1
    print(canonical_json(report).decode(), end='')
    return int(report['status'] != 'pass')
