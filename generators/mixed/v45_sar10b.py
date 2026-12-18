# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Predictive ten-bit split-DAC SAR transient bench.

Emit writes a standalone ngspice deck (run it in a fresh directory for sar.raw).
Simulate measures one PVT corner and the inverted MSB plate on the same sine.
Verify checks the sealed JSON against the current decks and recorded codes.

Clock timing, loading, resolution windows and transistor sizes are project
values. One 56 ns conversion comprises a bootstrapped acquisition and ten
StrongARM comparisons. The sine spans 99% of the converter input range.
"""
import sys
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import math
import os
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np

from checks.common import job_budget
from examples.analog.schematic import selectors
from generators.digital.liberty.config import corner_conditions
from tools import strict_io
from tools.strict_io import Spice, output_parent

ROOT = Path(__file__).resolve().parents[2]
CORNERS = ('tt', 'ss', 'ff')
FAULT = 'cdac_bottom_plate_inverted'
TONE = 128
BIN = 7
RAMP = 4096
GUARD = 32  # ramp samples beyond either end of the nominal span
FRAME = 56  # ns: acquisition followed by ten four-ns trials
TEN_EVAL_RELEASE = (5, 5)


def selected_kit_version():
    marker = ROOT / 'tech/kit.json'
    metadata = strict_io.parse_strict_json(marker.read_bytes(), str(marker))
    version = metadata.get('version') if isinstance(metadata, dict) else None
    if not isinstance(version, str) or not re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', version):
        raise ValueError(f'{marker}: expected a kit version in major.minor form')
    return tuple(map(int, version.split('.')))


def library_sections(corner, *, historical_models=False):
    """Inline the selected shipped sections so emitted decks are relocatable."""
    sections = []
    for name, section in selectors(corner):
        library = ROOT / 'models/lib' / name
        archived = library.parent / 'sar_replay'
        if (historical_models and archived.is_dir()
                and name in ('zpdk45_mc.lib', 'zpdk45_passive.lib')):
            library = archived / name
        contents = library.read_text('ascii')
        start = contents.index(f'.lib {section}\n') + len(f'.lib {section}\n')
        stop = contents.index(f'.endl {section}\n', start)
        sections.extend([f'* {name} [{section}]', contents[start:stop]])
    return '\n'.join(sections)


def deck(corner, stimulus='sine', fault=None, start=0, count=TONE, *, kit_version=None, historical_models=False):
    """One warm-up frame precedes each contiguous measurement block."""
    if corner not in CORNERS or fault not in (None, FAULT):
        raise ValueError('unknown corner or circuit fault')
    if stimulus not in ('sine', 'ramp'):
        raise ValueError('unknown stimulus')
    first, last = (0, TONE) if stimulus == 'sine' else (-GUARD, RAMP + GUARD)
    if not first <= start < start + count <= last:
        raise ValueError('invalid stimulus block')
    vdd, temp, _ = corner_conditions(corner)
    vbase, vspan = .52 * vdd, .44 * vdd
    # The sample aperture closes at 9 ns. Start one frame earlier to establish
    # charge history. Ramp sample centers divide the input range uniformly.
    if stimulus == 'sine':
        phase = 360 * BIN * (start - 1 - 9 / FRAME) / TONE
        vin = (f'SIN({vbase + vspan/2} {.495*vspan} '
               f'{1e9*BIN/(FRAME*TONE)} 0 0 {phase})')
    else:
        step = vspan / RAMP
        first = vbase + (start - .5 - 9 / FRAME) * step
        vin = f'PWL(0 {first} {(count+1)*FRAME}n {first+(count+1)*step})'

    def pulse(node, delay, width, period=FRAME):
        return f'V{node} {node} 0 PULSE(0 1 {delay}n .02n .02n {width}n {period}n)'

    # Give the transient solver breakpoints during regeneration, when a small
    # input difference sends the cross-coupled outputs to opposite rails.
    settling = ' '.join(f'{1+i*.012:.3f}n 1' for i in range(2, 22))
    selected = selected_kit_version() if kit_version is None else kit_version
    evaluate = f'{vdd}*v(clock)*v(convert)'
    lines = [
        'ZPDK45 10-bit bootstrapped SAR ADC', library_sections(corner, historical_models=historical_models),
        f'.temp {temp}', '.options method=gear reltol=0.0002',
        f'Vdd dd 0 {vdd}', f'Vbase base 0 {vbase}', f'Vsrc src 0 {vspan}',
        f'Vin vin 0 {vin}', 'Rref src ref 4', 'Cref ref 0 5p',
        '.model contact sw(ron=2 roff=1e14 vt=.5 vh=.05)',
        # A floating precharged capacitor lifts the MOS sampling gate by Vin.
        pulse('track', 2, 6.98), pulse('convert', 10, 44),
        'Bpark park 0 v=1-v(track)', 'Scharge boot dd park 0 contact',
        'Szero foot 0 park 0 contact', 'Slift foot vin track 0 contact',
        'Cboot boot foot 2p', 'Sgate gate boot track 0 contact',
        'Soff gate 0 park 0 contact', 'Xsample held gate vin 0 nfet_core_x w=2u l=50n',
        'Chold held 0 1p',
        # Reset both summing nodes to the comparator common mode before MSB trial.
        'Breset reset 0 v=1-v(convert)', 'Smsb dac base reset 0 contact',
        'Slsb fine base reset 0 contact',
        # The fine bank contains 31 switched units and a unit dummy. The bridge
        # is 32/31 units, making the attenuation from fine to coarse exactly 1/32.
        'Xbridge dac fine cap_mom bottom=1 top=2 fingers=33 L=10090',
        'Xdummy fine 0 cap_mom bottom=1 top=2 fingers=32 L=10090',
        f'Vclock clock 0 PWL(0 0 1n 0 1.02n 1 {settling} 2.96n 1 2.98n 0 4n 0 r=0)',
        'Cq q 0 4f', 'Cqb qb 0 4f',
    ]
    if selected >= TEN_EVAL_RELEASE:
        lines.append(pulse('eval_en', 11.5, 40.5))
        evaluate += '*v(eval_en)'
    lines.extend([
        f'Beval eval 0 v={evaluate}',
        'Xtail tail eval 0 0 nfet_core_x w=2u l=50n',
        'Xin1 a held tail 0 nfet_core_x w=1u l=50n',
        'Xin2 b dac tail 0 nfet_core_x w=1u l=50n',
        'Xreg1 q qb a 0 nfet_core_x w=.5u l=50n',
        'Xreg2 qb q b 0 nfet_core_x w=.5u l=50n',
        'Xpull1 q qb dd dd pfet_core_x w=.75u l=50n',
        'Xpull2 qb q dd dd pfet_core_x w=.75u l=50n',
    ])
    for node in ('a', 'b', 'q', 'qb'):
        lines.append(f'Xpre{node} {node} eval dd dd pfet_core_x w=.5u l=50n')
    # A resolved pair stores 0 or 1. The middle level exposes an unresolved
    # decision in the raw ten-bit register, including near a code transition.
    lines.append(f'Bdecision decision 0 v=v(qb,q)>{.6*vdd} ? 1 : (v(q,qb)>{.6*vdd} ? 0 : .5)')
    for bit in reversed(range(10)):
        delay = 12 + 4*(9-bit)
        lines.extend([
            pulse(f'try{bit}', delay, 2.85), pulse(f'store{bit}', delay+2.55, .22),
            f'Sstore{bit} h{bit} decision store{bit} 0 contact',
            f'Ch{bit} h{bit} 0 20f', f'Sclear{bit} h{bit} 0 reset 0 contact',
            f'Bbit{bit} bit{bit} 0 v=max(v(try{bit}),v(h{bit}))',
        ])
        connect = f'v(bit{bit})'
        if fault == FAULT and bit == 9:
            connect = f'v(convert)*(1-{connect})'
        lines.extend([
            f'Bhi{bit} hi{bit} 0 v={connect}', f'Blo{bit} lo{bit} 0 v=1-v(hi{bit})',
            f'Shi{bit} p{bit} ref hi{bit} 0 contact', f'Slo{bit} p{bit} 0 lo{bit} 0 contact',
            f'Xcap{bit} {"dac" if bit >= 5 else "fine"} p{bit} cap_mom '
            f'bottom=1 top=2 fingers=32 L=10090 m={1 << (bit%5)}',
        ])
    probes = ' '.join(f'v(h{i})' for i in range(10))
    stop = (count + 1)*FRAME
    lines.extend([f'.save v(dac) v(held) v(ref) {probes}', '.control', 'set filetype=binary',
                  f'tran .25n {stop}n', 'write sar.raw all', 'quit', '.endc', '.end'])
    return '\n'.join(lines) + '\n'


def observe(wave, count, vdd):
    """Read resolved SAR bits and node excursions from native transient samples."""
    time = wave['time'] * 1e9
    stop = (count + 1)*FRAME
    if (time.ndim != 1 or len(time) < 2 or time[0] > .01 or
            not math.isclose(time[-1], stop, abs_tol=.001) or not np.all(np.diff(time) > 0)):
        raise ValueError('incomplete transient time axis')
    frame = np.arange(1, count + 1) * FRAME
    end = np.searchsorted(time, frame + 52.5)
    codes = np.zeros(count, dtype=int)
    for bit in range(10):
        voltage = wave[f'v(h{bit})'][end]
        if not np.all((np.abs(voltage) < .1) | (np.abs(voltage - 1) < .1)):
            raise ValueError(f'unresolved SAR decision at bit {bit}')
        codes += (voltage > .5).astype(int) << bit
    # Peak disturbance of the held comparator input during regeneration.
    # All plate trials have settled before this window and the hold switch is off.
    held = wave['v(held)']
    kick = 0.
    droop = 0.
    for begin in frame:
        ref = wave['v(ref)'][time.searchsorted(begin+10):time.searchsorted(begin+53)]
        droop = max(droop, .44*vdd - ref.min())
        for edge in begin + 13 + 4*np.arange(10):
            left, right = time.searchsorted([edge, edge + 1.5])
            kick = max(kick, np.max(np.abs(held[left:right] - held[left-1])))
    return codes.tolist(), float(1000*kick), float(1000*droop)


def code_record(codes, count, stimulus):
    data = np.asarray(codes)
    if data.shape != (count,) or data.dtype.kind not in 'iu' or np.any((data < 0) | (data > 1023)):
        raise ValueError(f'expected a complete ten-bit {stimulus} record')
    return data


def spectrum(codes):
    """Coherent rectangular-window SINAD and SFDR, excluding DC only."""
    data = code_record(codes, TONE, 'sine')
    power = abs(np.fft.rfft(data - data.mean()))**2
    power[1:-1] *= 2  # one-sided power, including Nyquist only once
    signal = power[BIN]
    power[[0, BIN]] = 0
    if signal <= 0 or power.sum() <= 0:
        raise ValueError('degenerate sine record')
    sinad = 10*math.log10(signal / power.sum())
    return (sinad - 1.76)/6.02, 10*math.log10(signal / power.max())


def ramp_histogram(codes):
    """Bin the full acquisition record only after checking adjacent samples."""
    data = code_record(codes, RAMP + 2*GUARD, 'ramp')
    if np.any(data[1:] < data[:-1]):
        raise ValueError('nonmonotonic response to rising ramp')
    return np.bincount(data.astype(np.intp, copy=False), minlength=1024)


def linearity(histogram):
    """Endpoint-fit INL/DNL between first and last transitions of the overdriven ramp."""
    hits = np.asarray(histogram)
    if (hits.shape != (1024,) or hits.dtype.kind not in 'iu' or
            np.any(hits < 0) or np.any(hits > RAMP + 2*GUARD) or
            int(hits.sum()) != RAMP + 2*GUARD or min(hits[0], hits[-1]) == 0):
        raise ValueError('expected a complete ramp spanning both endpoint codes')
    interior = hits[1:-1]
    if not interior.any():
        raise ValueError('no interior code transitions')
    # The two saturation bins have unbounded widths. Normalize the 1022
    # interior widths to the measured span T[1023] - T[1] in ramp steps.
    dnl = interior / interior.mean() - 1
    return float(np.max(np.abs(dnl.cumsum()))), float(np.max(np.abs(dnl)))


def blocks(corner, *, kit_version=None, historical_models=False):
    selected = selected_kit_version() if kit_version is None else kit_version
    for stimulus, fault, first, last in (
        ('sine', None, 0, TONE), ('sine', FAULT, 0, TONE),
        ('ramp', None, -GUARD, 0), ('ramp', None, 0, RAMP), ('ramp', None, RAMP, RAMP + GUARD),
    ):
        for start in range(first, last, 64):
            count = min(64, last - start)
            yield stimulus, fault, start, count, deck(corner, stimulus, fault, start, count,
                                                      kit_version=selected, historical_models=historical_models)


def input_digest(decks):
    return sha256(strict_io.canonical_json({
        'ngspice': '44.2', 'decks': [sha256(row[-1].encode('ascii')).hexdigest() for row in decks]
    })).hexdigest()


def measure_block(row, corner, work):
    stimulus, fault, start, count, circuit = row
    with TemporaryDirectory(dir=work) as directory:
        sim = Spice(Path(directory))
        if sim.version != '44.2':
            raise ValueError('SAR bench requires ngspice-44.2')
        try:
            sim.run(circuit)
            return observe(sim.raw('sar.raw'), count, corner_conditions(corner)[0])
        except (ValueError, KeyError) as exc:
            raise ValueError(f'{corner} {stimulus} {fault or "nominal"} sample {start}: {exc}') from exc


def derived(evidence):
    enob, sfdr = spectrum(evidence['sine_codes'])
    faulty, _ = spectrum(evidence['fault_codes'])
    hits = ramp_histogram(evidence['ramp_codes'])
    inl, dnl = linearity(hits)
    if enob - faulty < 2:
        raise ValueError(f'{FAULT}: ENOB drop {enob-faulty:.4f} below 2.0 bits')
    return dict(evidence=dict(evidence, ramp_histogram=hits.tolist()),
                enob_bits=enob, sfdr_db=sfdr, inl_max_lsb=inl, dnl_max_lsb=dnl,
                fault_enob_bits=faulty, enob_drop_bits=enob-faulty)


def simulate(corner, jobs):
    if type(jobs) is not int or not 1 <= jobs <= job_budget():
        raise ValueError('jobs exceeds available worker budget')
    plan = list(blocks(corner))
    work = strict_io.safe_path(ROOT/'build', allow_missing=True)
    work.mkdir(mode=0o700, exist_ok=True)
    records = {('sine', None): [], ('sine', FAULT): [], ('ramp', None): []}
    kickback = droop = 0.
    pool = ThreadPoolExecutor(jobs)
    try:
        results = pool.map(lambda row: measure_block(row, corner, work), plan)
        for row, (codes, kick, sag) in zip(plan, results, strict=True):
            records[row[:2]].extend(codes)
            if row[1] is None:
                kickback, droop = max(kickback, kick), max(droop, sag)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    evidence = dict(sine_codes=records['sine', None], fault_codes=records['sine', FAULT],
                    ramp_codes=records['ramp', None])
    vdd, temp, _ = corner_conditions(corner)
    result = dict(corner=corner, temp_c=temp, vdd_v=vdd, ngspice_version='44.2', fault=FAULT,
                  input_digest=input_digest(plan), kickback_mv=kickback, vref_droop_mv=droop,
                  **derived(evidence))
    return dict(result, sha256=sha256(strict_io.canonical_json(result)).hexdigest())


def verify(report):
    if not isinstance(report, dict):
        raise ValueError('expected a sealed metrics object')
    payload = dict(report)
    if payload.pop('sha256', None) != sha256(strict_io.canonical_json(payload)).hexdigest():
        raise ValueError('metrics SHA-256 mismatch')
    corner = payload.get('corner')
    if corner not in CORNERS:
        raise ValueError('invalid process corner')
    vdd, temp, _ = corner_conditions(corner)
    selected = selected_kit_version()
    digest = input_digest(blocks(corner, kit_version=selected))
    if selected >= TEN_EVAL_RELEASE and payload.get('input_digest') != digest:
        # Newer kits still install the sealed 4.5 measurements.
        digest = input_digest(blocks(corner, kit_version=(4, 5), historical_models=True))
    expected = dict(corner=corner, vdd_v=vdd, temp_c=temp, ngspice_version='44.2', fault=FAULT,
                    input_digest=digest)
    evidence = payload.get('evidence')
    fields = {'sine_codes', 'fault_codes', 'ramp_codes', 'ramp_histogram'}
    if not isinstance(evidence, dict) or set(evidence) != fields:
        raise ValueError('incomplete measurement evidence')
    for record in evidence.values():
        if not isinstance(record, list) or not all(type(v) is int for v in record):
            raise ValueError('invalid code evidence')
    for field in ('kickback_mv', 'vref_droop_mv'):
        value = payload.get(field)
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f'invalid {field}')
        expected[field] = value
    expected.update(derived(evidence))
    if strict_io.canonical_json(expected) != strict_io.canonical_json(payload):
        raise ValueError('metrics, corner or simulation inputs differ')


def publish(parent, name, data):
    """Link a complete private file into place. A concurrent creator wins."""
    strict_io.private_parent(parent)
    staged = '.sar-' + uuid4().hex
    fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(staged, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
    finally:
        os.unlink(staged, dir_fd=parent)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    emit = commands.add_parser('emit', help='write a standalone ngspice transient deck')
    emit.add_argument('--stimulus', choices=('sine', 'ramp'), default='sine')
    emit.add_argument('--fault', choices=(FAULT,))
    sim = commands.add_parser('simulate', help='measure a corner and its paired fault control')
    sim.add_argument('--jobs', type=int, default=1)
    for command in (emit, sim):
        command.add_argument('--corner', choices=CORNERS, default='tt')
        command.add_argument('--out', type=Path, required=True, help='new file in an existing directory')
    check = commands.add_parser('verify', help='check the seal, inputs, code metrics and fault response')
    check.add_argument('--input', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'verify':
            source = strict_io.safe_path(args.input)
            with strict_io._open_directory(source.parent) as parent:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(source.name, flags, dir_fd=parent), 'rb') as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise ValueError('expected a regular metrics file')
                    verify(strict_io.parse_strict_json(stream.read(), 'SAR metrics'))
            return 0
        with output_parent(strict_io.safe_path(args.out, allow_missing=True)) as (parent, name):
            strict_io.private_parent(parent)
            if args.command == 'emit':
                start, count = (0, TONE) if args.stimulus == 'sine' else (-GUARD, RAMP + 2*GUARD)
                data = deck(args.corner, args.stimulus, args.fault, start, count).encode('ascii')
            else:
                report = simulate(args.corner, args.jobs)
                verify(report)
                data = strict_io.canonical_json(report)
            publish(parent, name, data)
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
