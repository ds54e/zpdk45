# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the wrapper fixture and validate the inventory of exported data."""
import math
import re
import subprocess

from checks.common import single_thread_env
from checks.mixed.execution import timed_run
from .equations import PROBE_OHM

DECK_HANG_GUARD_S = 60
OP = ('id', 'gm', 'gds', 'vth', 'vgsteff', 'leff', 'qinv', 'igs', 'igd', 'igcs', 'igcd', 'igb')
INACTIVE = ('rd', 'rs', 'rg', 'rbps', 'rbpd', 'rbpb', 'rbsb', 'rbdb', 'igs', 'igb', 'corl')
SOURCES = ('1overf', 'id', 'igd', *INACTIVE)
SPECTRA = ('onoise_spectrum', 'inoise_spectrum', *('onoise.m.xdut.m1.' + s for s in SOURCES))


def table(path, columns, count):
    """Check vector names, shape and finiteness before any numerical verdict."""
    with path.open() as stream:
        header = stream.readline().split()
        if header != list(columns):
            raise ValueError(f'{path.name}: unexpected columns {header}')
        rows = [tuple(map(float, line.split())) for line in stream]
    if len(rows) != count or any(len(row) != len(columns) for row in rows):
        raise ValueError(f'{path.name}: incomplete or extra data')
    if any(not math.isfinite(x) for row in rows for x in row):
        raise ValueError(f'{path.name}: nonfinite data')
    return rows


def execute(exe, directory, name, library, case, commands):
    directory.mkdir(parents=True, exist_ok=True)
    text = f"""Core MOS noise
.lib "{library}" tt
.temp {case.temp_c}
.options reltol=1e-7 abstol=1e-18 vntol=1e-9
Vd supply 0 {case.sign * case.vds:.17g}
Vsense supply d 0
Vs s 0 0
Vg g 0 dc {case.sign * case.vgs:.17g} ac 1
Xdut d g s s {case.polarity}fet_core_x w={case.width_um}u l={case.length_nm}n nf={case.nf} m={case.m}
Hprobe out 0 Vsense {PROBE_OHM:g}
.control
set wr_singlescale
set wr_vecnames
set numdgt=16
"""
    deck = directory/(name + '.cir')
    deck.write_text(text + '\n'.join(commands) + '\nquit\n.endc\n.end\n')
    log = deck.with_suffix('.log')
    result = timed_run([exe, '-n', '-b', deck.name], log, case='/'.join((*directory.parts[-2:], name)),
                       mode='noise', tool='ngspice', cwd=directory, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=DECK_HANG_GUARD_S, env=single_thread_env())
    log.write_text(result.stdout)
    if result.returncode or re.search(r'(?im)\berror\b|\bfatal\b|aborted|no such vector|unknown parameter|'
                                      r'unrecognized parameter|redefinition of', result.stdout):
        raise RuntimeError(f'ngspice failed at {directory.name}/{deck.name}')


def operating_point(exe, directory, library, case):
    vectors = ['@m.xdut.m1[' + key + ']' for key in OP]
    terminals = ('v(g)', 'v(d)', 'v(s)', 'i(vsense)')
    commands = ['op', 'wrdata op.dat ' + ' '.join([*vectors, *terminals])]
    for label, delta in (('plus', 0.0005), ('minus', -0.0005)):
        commands += [f'alter vg dc={case.sign * (case.vgs + delta):.17g}', 'op',
                     f'wrdata {label}.dat i(vsense)']
    execute(exe, directory, 'operating-point', library, case, commands)
    drain_supply = case.sign * case.vds

    def read_sample(name, columns):
        supply, *values = table(directory/name, ('supply', *columns), 1)[0]
        try:
            check_scale(supply, drain_supply)
        except ValueError as exc:
            raise ValueError(f'{name}: {exc}') from exc
        return values

    row = read_sample('op.dat', (*vectors, *terminals))
    op = dict(zip((*OP, 'gate_v', 'drain_v', 'source_v', 'terminal_id'), row, strict=True))
    check_scale(op['gate_v'] - op['source_v'], case.sign * case.vgs)
    check_scale(op['drain_v'] - op['source_v'], drain_supply)
    plus, = read_sample('plus.dat', ('i(vsense)',))
    minus, = read_sample('minus.dat', ('i(vsense)',))
    op['terminal_gm'] = case.sign * (plus - minus) / 0.001
    if op['leff'] <= 0 or op['gm'] <= 0 or op['terminal_gm'] <= 0:
        raise ValueError('invalid effective length or transconductance')
    return op


def sweep(kind, steps, start, end):
    """Specify both the ngspice sweep and the exact frequency inventory."""
    if kind == 'lin':
        grid = [start + (end-start)*i/max(1, steps-1) for i in range(steps)]
    else:
        count = math.floor(steps*math.log10(end/start) + 1e-9) + 1
        grid = [start*10**(i/steps) for i in range(count)]
    return f'{kind} {steps} {start:.17g} {end:.17g}', grid


def check_scale(actual, expected):
    if not math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-14):
        raise ValueError(f'wrong sample coordinate {actual:g}, expected {expected:g}')


def acquire(exe, directory, library, case, sweeps):
    commands = []
    for i, (command, _) in enumerate(sweeps):
        commands += [f'ac {command}', f'wrdata ac{i}.dat mag(i(vsense))',
                     f'noise v(out) vg {command} 1', f'setplot noise{2*i+1}',
                     f'wrdata noise{i}.dat ' + ' '.join(SPECTRA)]
    execute(exe, directory, 'spectra', library, case, commands)
    result = []
    for i, (_, grid) in enumerate(sweeps):
        ac = table(directory/f'ac{i}.dat', ('frequency', 'mag(i(vsense))'), len(grid))
        noise = table(directory/f'noise{i}.dat', ('frequency', *SPECTRA), len(grid))
        for expected, (fa, gain), (fn, *amplitudes) in zip(grid, ac, noise, strict=True):
            check_scale(fa, expected)
            check_scale(fn, expected)
            if gain <= 0 or any(x < 0 for x in amplitudes):
                raise ValueError('invalid transfer or spectral amplitude')
            if any(amplitudes[5:]):
                raise ValueError('unexpected drain contribution from a clamped or inactive source')
            result.append((expected, gain, *amplitudes[:5]))
    return result
