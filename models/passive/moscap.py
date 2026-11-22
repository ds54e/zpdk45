"""Integrated majority-carrier electrostatics used by the shipped MOS varactor.

Project assumptions: uniform fully ionized n-well, Boltzmann electrons,
equipotential n+ gate, no fixed oxide/interface charge and no minority carriers.
The shipped varactor extends this core with gate depletion and a high-frequency
inversion clamp. Its work function uses nMOS NGATE; the well and physical oxide
use pMOS NDEP, EPSROX and TOXP. The first-round evidence also evaluates TOXE.
No parameter is fitted to a capacitance curve.
"""
from dataclasses import dataclass
import math
from pathlib import Path
import re

from models.passive.generate import EPS0

ROOT = Path(__file__).resolve().parents[2]
Q = 1.602176634e-19  # SI constant, also used by checks.models.grid.readers.
K = 1.380649e-23  # SI constant, also used by checks.models.grid.readers.
EPS_SI = 11.7 * EPS0  # Existing project value: models.fit.run.build_starts.


def cards(root=ROOT):
    """Read only the project's shipped typical cards, never fit checkpoints."""
    text = (Path(root) / 'models/lib/zpdk45.lib').read_text()
    result = {}
    for name in ('nfet_core', 'pfet_core'):
        blocks = re.findall(r'(?ms)^\.model ' + name + r'\.1 [np]mos \((.*?)^\+ \)', text)
        if len(blocks) != 1:
            raise ValueError('requires one shipped card per polarity')
        values = {key: float(value) for key, value in re.findall(r'(?m)^\+ (\w+)=(\S+)', blocks[0])}
        if any(not math.isfinite(v) for v in values.values()):
            raise ValueError('nonfinite card input')
        result[name] = values
    return result


@dataclass(frozen=True)
class Capacitor:
    doping_m3: float
    cox_f_m2: float
    flatband_v: float
    temperature_k: float

    def __post_init__(self):
        if (any(not math.isfinite(v) or v <= 0 for v in
                (self.doping_m3, self.cox_f_m2, self.temperature_k))
                or not math.isfinite(self.flatband_v)):
            raise ValueError('invalid electrostatic input')

    @property
    def vt(self):
        return K * self.temperature_k / Q

    def surface(self, psi):
        """Return gate charge density and dQg/dpsi from integrated Poisson.

        rho=q*Nd*(1-exp(psi/Vt)); E(infinity)=psi(infinity)=0.
        Qg=sign(u)*sqrt(2*epsilon*q*Nd*Vt*(exp(u)-u-1)).
        A Taylor expansion removes cancellation at flat band.
        """
        u = psi / self.vt
        scale = math.sqrt(2 * EPS_SI * Q * self.doping_m3 * self.vt)
        if abs(u) < 1e-4:
            # sqrt(2*(exp(u)-u-1)/u**2) through fourth order.
            f = 1 + u/6 + u*u/36 + u**3/270 + u**4/2592
            df = 1/6 + u/18 + u*u/90 + u**3/648
            return scale / math.sqrt(2) * u * f, scale / (math.sqrt(2)*self.vt) * (f+u*df)
        radicand = math.expm1(u)-u
        charge = math.copysign(scale*math.sqrt(radicand), u)
        slope = scale * abs(math.expm1(u)) / (2*self.vt*math.sqrt(radicand))
        return charge, slope

    def point(self, voltage):
        """Solve V-Vfb=psi+Qg/Cox; C=dQg/dV, all per unit area."""
        if not math.isfinite(voltage):
            raise ValueError('nonfinite voltage')
        overdrive = voltage-self.flatband_v
        lo, hi = min(overdrive, 0.), max(overdrive, 0.)
        # For positive bias, bound u to avoid exp overflow even on oxide-limit probes.
        if overdrive > 0:
            hi = min(hi, self.vt * (2*math.log1p(
                self.cox_f_m2*overdrive/math.sqrt(2*EPS_SI*Q*self.doping_m3*self.vt))+2))
        for _ in range(100):
            psi = (lo+hi)/2
            charge, _ = self.surface(psi)
            if psi+charge/self.cox_f_m2 < overdrive:
                lo = psi
            else:
                hi = psi
        psi = (lo+hi)/2
        charge, cs = self.surface(psi)
        return dict(voltage_v=voltage, surface_potential_v=psi,
                    gate_charge_c_m2=charge, capacitance_f_m2=1/(1/self.cox_f_m2+1/cs))


def from_cards(temperature_c=27, *, root=ROOT, physical_oxide=False):
    values = cards(root)
    well, gate = values['pfet_core'], values['nfet_core']
    temperature_k = temperature_c + 273.15
    # Proposed project mapping: same electron affinity, zero oxide charge,
    # nondegenerate work-function difference. Degenerate-poly corrections omitted.
    vfb = -K*temperature_k/Q*math.log(gate['ngate']/well['ndep'])
    return Capacitor(well['ndep']*1e6,
                     well['epsrox']*EPS0/well['toxp' if physical_oxide else 'toxe'],
                     vfb, temperature_k)
