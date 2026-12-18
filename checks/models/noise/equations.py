# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""One-sided drain PSD for the shipped TT cards at 1 µm per finger and Vbs=0."""
from dataclasses import dataclass
from itertools import product
import json
import math

from checks.common import ROOT
from models.corner.loader import tt_section
from models.fit.run import parse_library

# Numerical conventions of the pinned implementation. See the noise source record.
BOLTZMANN = 1.38064852e-23
CHARGE = 1.6021766208e-19
EPS0 = 8.85418e-12
FINGER_WIDTH_UM = 1
PROBE_OHM = 1.0
COMPONENT_RTOL = 0.02
CORNER_RTOL = 0.05


@dataclass(frozen=True)
class Case:
    role: str
    polarity: str
    length_nm: int
    vgs: float  # Source-referenced magnitudes. The fixture applies the sign.
    vds: float
    temp_c: int
    nf: int = 1
    m: int = 1

    @property
    def width_um(self):
        return FINGER_WIDTH_UM * self.nf  # Total SPICE width of one copy.

    @property
    def sign(self):
        return 1 if self.polarity == 'n' else -1


def cases():
    biases = (0.1, 0.35, 0.6)
    temperatures = (-40, 27, 105)
    for args in product('np', (90, 180), biases, biases, temperatures):
        yield Case('pair', *args)
    for args in product((500, 1000), (0.45, 0.55), (0.15, 0.25), temperatures):
        yield Case('tail', 'n', *args)
    for p in 'np':
        for nf, m in ((1, 60), (60, 1)):
            yield Case('width', p, 90, 0.6, 0.6, 27, nf, m)


def canonical_cards():
    cards = parse_library(tt_section(ROOT/'models/lib/zpdk45.lib'))
    for p, card in cards.items():
        fit = json.loads((ROOT/f'models/fit/log/shipped/{p}-S2.json').read_text())['parameters']
        for key in ('kf', 'af', 'ef'):
            if card[key] != fit[key]:
                raise AssertionError(f'{p}MOS {key} differs from shipped fit')
        if card.get('fnoimod') != 0:
            raise ValueError(f'{p}MOS must explicitly select the current-power flicker law')
        for key, expected in dict(level=54, version=4.8, tnoimod=0, mobmod=0,
                                  tempmod=0, rdsmod=0, mtrlmod=0, prwb=0, ud=0, up=0,
                                  rsh=0, dwj=0).items():
            if card.get(key, 0) != expected:
                raise ValueError(f'unsupported TT {key} for {p}MOS')
    return cards


@dataclass(frozen=True)
class Reference:
    flicker_1hz: float
    ef: float
    channel: float
    shot: float

    @property
    def floor(self):
        return self.channel + self.shot

    @property
    def corner(self):
        return (self.flicker_1hz / self.floor) ** (1 / self.ef)


def reference(case, card, op):
    kelvin = case.temp_c + 273.15
    ratio = kelvin / (card['tnom'] + 273.15)
    length = op['leff']
    coxe = EPS0 * card['epsrox'] / card['toxe']
    # ngspice exports id and qinv summed over M. The noise law acts on
    # one copy, whose channel already includes all NF fingers.
    current = max(abs(op['id']) / case.m, 1e-38)
    flicker = case.m * card['kf'] * current**card['af'] / (length**2 * coxe)

    # MOBMOD=0. At zero body bias Vbseff vanishes, as do the UC and PRWB terms.
    field = (op['vgsteff'] + 2 * op['vth']) / card['toxe']
    ua = card['ua'] + card.get('ua1', 1e-9) * (ratio - 1)
    ub = card['ub'] + card.get('ub1', -1e-18) * (ratio - 1)
    degradation = field * (ua + ub * field)
    denominator = (1 + degradation if degradation >= -0.8
                   else (0.6 + degradation) / (7 + 10 * degradation))
    mobility = card['u0'] * ratio**card['ute'] / denominator
    u = mobility * abs(op['qinv']) / case.m

    width_factor = FINGER_WIDTH_UM**card.get('wr', 1) * case.nf
    shift = card.get('prt', 0) * (ratio - 1)
    inverse = 1 / (1 + card['prwg'] * op['vgsteff'])
    resistance = (card.get('rdswmin', 0) + shift + 0.5 * (card['rdsw'] + shift) *
                  (inverse + math.hypot(inverse, 0.1))) / width_factor
    channel = (4 * BOLTZMANN * kelvin * case.m * card.get('ntnoi', 1) * u
               / (length**2 + u * max(0, resistance)))
    shot = 2 * CHARGE * abs(op['igd'] + op['igcd'])
    return Reference(flicker, card['ef'], channel, shot)


def psd(amplitude, transimpedance=1.0):
    """Square density once. Divide by the probe gain only for output spectra."""
    if not math.isfinite(amplitude) or amplitude < 0 or not math.isfinite(transimpedance) or transimpedance <= 0:
        raise ValueError('invalid spectral amplitude')
    return (amplitude / transimpedance)**2


def measured_corner(samples):
    """Find the unity crossing of decreasing F/B, interpolating in log space."""
    high = 0
    crossing = None
    previous = None
    for hz, ratio in sorted(samples):
        if not (math.isfinite(hz) and hz > 0 and math.isfinite(ratio) and ratio > 0):
            raise ValueError('invalid measured flicker/white ratio')
        if previous is not None:
            last_hz, last_ratio = previous
            if last_hz == hz:
                raise ValueError('repeated frequency in crossing')
            if ratio >= last_ratio:
                raise ValueError('measured flicker/white ratios must strictly decrease')
            if last_ratio > 1 > ratio:
                fraction = -math.log(last_ratio) / math.log(ratio / last_ratio)
                crossing = last_hz * (hz / last_hz)**fraction
        if ratio == 1:
            crossing = hz
        if crossing is not None and hz > crossing and ratio <= 0.05:
            high += 1
        previous = hz, ratio
    if crossing is None:
        raise AssertionError('missing measured flicker/white crossing')
    if high < 2:
        raise AssertionError('unresolved measured white floor')
    return crossing
