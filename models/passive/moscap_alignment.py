"""Project-derived p+ gate comparison; no library or transistor-card fitting.

Gate depletion uses a uniform, fully ionized poly depletion layer. Its
accumulation-side voltage drop is neglected (ideal conducting poly). The well
uses the integrated Boltzmann/Poisson solution in moscap. These are project
approximations, not additional facts imported from a compact-model manual.
"""
from dataclasses import dataclass, replace
import math

from models.passive.moscap import Capacitor, EPS0, EPS_SI, K, Q, cards

# Proposed project value for the work-function diagnostic and inversion clamp.
# It is not an extracted card parameter or an adjustable alignment coordinate.
NI_27_M3 = 1e16


@dataclass(frozen=True)
class GateCapacitor(Capacitor):
    gate_doping_m3: float
    gate_type: str = 'p'
    intrinsic_m3: float = NI_27_M3

    def __post_init__(self):
        super().__post_init__()
        if (not math.isfinite(self.gate_doping_m3) or self.gate_doping_m3 <= 0
                or self.gate_type not in ('n', 'p')
                or not math.isfinite(self.intrinsic_m3)
                or not 0 < self.intrinsic_m3 < self.doping_m3):
            raise ValueError('invalid gate or intrinsic density')

    @property
    def inversion_psi(self):
        return -2*self.vt*math.log(self.doping_m3/self.intrinsic_m3)

    def gate_drop(self, charge):
        """Return signed poly voltage drop and dVpoly/dQg.

        A p+ gate depletes for negative gate charge; an n+ gate for positive.
        Gauss: width=abs(Qg)/(q*Ng); integrating its uniform space charge gives
        abs(Vpoly)=Qg**2/(2*epsilonSi*q*Ng). Accumulation is equipotential.
        """
        depletes = charge < 0 if self.gate_type == 'p' else charge > 0
        if not depletes:
            return 0., 0.
        factor = EPS_SI*Q*self.gate_doping_m3
        return charge*abs(charge)/(2*factor), abs(charge)/factor

    def at_surface(self, psi):
        charge, cs = self.surface(psi)
        drop, inverse_cg = self.gate_drop(charge)
        voltage = self.flatband_v+psi+charge/self.cox_f_m2+drop
        cap = 1/(1/self.cox_f_m2+1/cs+inverse_cg)
        return dict(voltage_v=voltage, surface_potential_v=psi,
                    gate_charge_c_m2=charge, capacitance_f_m2=cap,
                    gate_drop_v=drop)

    def point(self, voltage):
        """Equilibrium HF C: hold psi and C at the strong-inversion boundary.

        The returned gate charge below inversion is the onset charge only;
        it is NOT an integral of HF C and must not be used in a SPICE element.
        """
        if not math.isfinite(voltage):
            raise ValueError('nonfinite voltage')
        onset = self.at_surface(self.inversion_psi)
        if voltage <= onset['voltage_v']:
            return {**onset, 'voltage_v': voltage, 'inversion_clamped': True}
        overdrive = voltage-self.flatband_v
        lo, hi = max(self.inversion_psi, min(overdrive, 0.)), max(overdrive, 0.)
        if overdrive > 0:
            hi = min(hi, self.vt*(2*math.log1p(
                self.cox_f_m2*overdrive/math.sqrt(2*EPS_SI*Q*self.doping_m3*self.vt))+2))
        for _ in range(60):
            psi = (lo+hi)/2
            if self.at_surface(psi)['voltage_v'] < voltage:
                lo = psi
            else:
                hi = psi
        return {**self.at_surface((lo+hi)/2), 'voltage_v': voltage,
                'inversion_clamped': False}


def candidate(oxide, doping):
    """Four maintainer-requested choices, at the measured nominal temperature."""
    if oxide not in ('toxe', 'toxp') or doping not in ('ndep', 'k1'):
        raise ValueError('unknown electrostatic choice')
    well = cards()['pfet_core']
    cox = well['epsrox']*EPS0/well[oxide]
    nd = well['ndep']*1e6 if doping == 'ndep' else (well['k1']*cox)**2/(2*EPS_SI*Q)
    # p+ gate minus n-well work function relative to the common intrinsic level.
    vfb = K*300.15/Q*math.log(well['ngate']*1e6*nd/NI_27_M3**2)
    return GateCapacitor(nd, cox, vfb, 300.15, well['ngate']*1e6)


def align(cap, rows):
    """Minimize the maximum relative error using only a constant voltage shift.

    C(V) for this p+ gate approximation increases monotonically. Thus every
    signed error Cpmos/Csolution-1 increases with Vfb. The minimax shift has
    equal positive and negative extreme errors. Bracketing is expanded until
    those extrema bracket zero; no fitted bounds restrict the voltage shift.
    """
    if cap.gate_type != 'p' or not rows:
        raise ValueError('requires p+ gate and nonempty comparison')
    for row in rows:
        if not math.isfinite(row['gate_v']) or not math.isfinite(row['pmos_cgg_f_m2']) or row['pmos_cgg_f_m2'] <= 0:
            raise ValueError('invalid comparison point')

    def errors(vfb):
        shifted = replace(cap, flatband_v=vfb)
        return [r['pmos_cgg_f_m2']/shifted.point(r['gate_v'])['capacitance_f_m2']-1
                for r in rows]

    def balance(vfb):
        values = errors(vfb)
        return min(values)+max(values)

    low, high = cap.flatband_v-1, cap.flatband_v+1
    for _ in range(20):
        if balance(low) <= 0 <= balance(high):
            break
        low -= high-low
        high += high-low
    else:
        raise ValueError('no finite alignment bracket')
    for _ in range(40):
        middle = (low+high)/2
        if balance(middle) > 0:
            high = middle
        else:
            low = middle
    aligned = replace(cap, flatband_v=(low+high)/2)
    residuals = errors(aligned.flatband_v)
    worst = max(range(len(rows)), key=lambda i: abs(residuals[i]))
    return aligned, dict(flatband_aligned_v=aligned.flatband_v,
        flatband_work_function_v=cap.flatband_v,
        residual_flatband_v=aligned.flatband_v-cap.flatband_v,
        worst_relative_error=abs(residuals[worst]), worst_bias_v=rows[worst]['gate_v'],
        min_signed_relative_error=min(residuals), max_signed_relative_error=max(residuals),
        points=len(rows), doping_m3=cap.doping_m3, cox_f_m2=cap.cox_f_m2,
        inversion_onset_v=aligned.at_surface(aligned.inversion_psi)['voltage_v'])


def monotone_error_bound(rows):
    """Lower bound on relative error of ANY nondecreasing capacitance curve.

    If measured a>b at Va<Vb, a/(1+e) <= Ca <= Cb <= b/(1-e)
    requires e >= (a-b)/(a+b), using the solution as the error denominator.
    This independent obstruction uses neither the Poisson inputs nor alignment.
    """
    if not rows:
        raise ValueError('missing comparison rows')
    ordered = sorted(rows, key=lambda r: r['gate_v'])
    peak = ordered[0]
    result = dict(lower_bound=0., earlier_bias_v=peak['gate_v'],
                  later_bias_v=peak['gate_v'])
    for row in ordered:
        a, b = peak['pmos_cgg_f_m2'], row['pmos_cgg_f_m2']
        if not math.isfinite(b) or b <= 0 or not math.isfinite(row['gate_v']):
            raise ValueError('invalid comparison point')
        bound = (a-b)/(a+b)
        if bound > result['lower_bound']:
            result = dict(lower_bound=bound, earlier_bias_v=peak['gate_v'],
                          later_bias_v=row['gate_v'], earlier_c_f_m2=a, later_c_f_m2=b)
        if b > a:
            peak = row
    return result
