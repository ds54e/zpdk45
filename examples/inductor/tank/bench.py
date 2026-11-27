# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Current-driven parallel tank, analytical response and waveform readback."""
from dataclasses import dataclass
from math import isfinite, log, pi, sqrt
from pathlib import Path

from generators.pcells.inductor import ind_spiral
from models.passive.generate import Inputs
from models.passive.inductor import resistance
from . import design

# Project comparison bands (relative error) and excitation, fixed before simulation.
PEAK_LIMIT = 0.005
RESPONSE_LIMIT = 0.01
DRIVE_A = 1e-6


@dataclass(frozen=True)
class RLC:
    r: float
    l: float
    c: float

    @property
    def f0(self):
        return 1 / (2*pi*sqrt(self.l*self.c))

    def impedance(self, hz):
        s = 2j*pi*hz
        return (self.r + s*self.l) / (1 + s*self.r*self.c + s*s*self.l*self.c)

    def response(self):
        # Z = (R + jwL) / (1 - w²LC + jwRC). Differentiate |Z|² in w²LC.
        loss = self.r**2 * self.c / self.l
        peak = self.f0 * sqrt(sqrt(1+2*loss) - loss)
        return dict(peak_hz=peak, peak_ohm=abs(self.impedance(peak)),
                    period_s=1/(self.f0*sqrt(1-loss/4)), decay_s=2*self.l/self.r)


def components(mom=None):
    from generators.inductor.segments import inductance_h
    data = Inputs()
    coil = ind_spiral(**design.COIL)
    return RLC(resistance(data, coil), inductance_h(coil.segments),
               data.capacitance(**(design.MOM if mom is None else mom)))


def ac_sweep(f0):
    return 1201, 0.45*f0, 1.65*f0


def transient_request(f0):
    period = 1/f0
    return 0, 4*period, period/600


def deck(circuit, rlc, library_dir, *, low_loss=False, transient=True):
    period = 1/rlc.f0
    points, start_hz, stop_hz = ac_sweep(rlc.f0)
    lines = ['Parallel LC tank with grounded coil B', '.temp 27',
             '.options reltol=1e-6 vntol=1e-12 abstol=1e-15']
    if low_loss:
        # Ideal capacitor and a series resistance of 1% of sqrt(L/C).
        lines += [f'Rseries p mid {0.01*sqrt(rlc.l/rlc.c):.17g}', f'Lcoil mid 0 {rlc.l:.17g}',
                  f'Cideal p 0 {rlc.c:.17g}']
    else:
        lines.extend(f'.lib "{Path(library_dir)/library}" {design.SECTION}' for library in design.LIBRARIES)
        lines += [circuit.rstrip(), 'Xdut p 0 TANK']
    # A single short current pulse releases the tank to ring freely.
    lines += [f'Iprobe 0 p DC 0 AC {DRIVE_A} PULSE(0 {DRIVE_A} {period/10} {period/500} '
              f'{period/500} {period/30} {10*period})',
              '.control', 'set numdgt=16', 'set wr_singlescale',
              f'ac lin {points} {start_hz} {stop_hz}',
              f'let z = mag(v(p))/{DRIVE_A}', 'wrdata impedance.dat z']
    if transient:
        start_s, stop_s, max_step_s = transient_request(rlc.f0)
        lines += [f'tran {max_step_s} {stop_s} {start_s} {max_step_s}', 'wrdata ring.dat v(p)']
    return '\n'.join([*lines, 'quit', '.endc', '.end', ''])


def read_curve(path):
    points = []
    for line in path.read_text().splitlines():
        x, y = map(float, line.split())
        if not isfinite(x) or not isfinite(y) or (points and x <= points[-1][0]):
            raise ValueError(f'Invalid sample in {path.name}')
        points.append((x, y))
    if len(points) < 3:
        raise ValueError(f'Incomplete curve in {path.name}')
    return points


def peak(curve):
    index = max(range(len(curve)), key=lambda i: curve[i][1])
    if index in (0, len(curve)-1):
        raise ValueError('No interior impedance peak')
    return curve[index]


def ringdown_crests(curve, released):
    return [(t, v) for (_, left), (t, v), (_, right) in zip(curve, curve[1:], curve[2:])
            if t > released and v > 0 and left < v >= right]


def ringdown(curve, released):
    # Compare successive positive crests after removing the current drive.
    crests = ringdown_crests(curve, released)
    if len(crests) < 2:
        raise ValueError('Fewer than two positive ring-down crests')
    (t1, v1), (t2, v2) = crests[:2]
    if v2 >= v1:
        raise ValueError('Ring-down envelope did not decay')
    return t2-t1, (t2-t1)/log(v1/v2)
