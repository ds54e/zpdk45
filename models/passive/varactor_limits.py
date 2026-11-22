# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate the MOS-varactor limits from its electrical inputs and observations."""
import json
from pathlib import Path
from models.passive import varactor as v
from models.passive.moscap import cards, ROOT


def lines(root=ROOT):
    root=Path(root)
    record=json.loads((root/'models/passive/varactor_observation.json').read_text())
    if record['library_sha256'] != v.identities(root) or record['physics_sha256'] != v.physics_identities(root):
        raise ValueError('stale varactor transistor comparison')
    cf=v.cf_record(root)
    values=cards(root)
    well,gate=values['pfet_core'],values['nfet_core']
    result=NOTE.strip().splitlines()+['',
        '| Electrical input | Value | Source |',
        '| --- | ---: | --- |',
        f"| Physical oxide | {well['toxp']*1e9:.10g} nm | pMOS TOXP |",
        f"| Oxide relative permittivity | {well['epsrox']:.10g} | pMOS EPSROX |",
        f"| Well donors | {well['ndep']:.10g} /cm³ | pMOS NDEP |",
        f"| Gate donors | {gate['ngate']:.10g} /cm³ | nMOS NGATE |",
        f"| Overlap, each edge | {gate['cgso']:.10g}, {gate['cgdo']:.10g} F/m | nMOS CGSO, CGDO |",
        f"| Fringe, each edge | {cf['value_f_m']:.12g} F/m | Pinned ngspice resolved nMOS CF |", '',
        'The sampled capacitance extrema below are per drawn gate area, without',
        'the edge contribution. They come from the one-dimensional solution on',
        'a 10 mV voltage grid, also including flat band and inversion onset.',
        'The electrical check compares native C(V) against this solution within',
        '1e-5 relative and requires each sine cycle to return its delivered charge within',
        '4e-6 of absolute transferred charge. These are project numerical',
        'allowances, not physical model accuracy claims.', '',
        '| Corner | Temperature (°C) | Cmin (fF/µm²) | Cmax (fF/µm²) | Cmax/Cmin |',
        '| --- | ---: | ---: | ---: | ---: |']
    for corner in v.corner_shifts(root):
        for temperature in v.TEMPERATURES:
            cap=v.capacitor(temperature,corner,root)
            biases=[-2+n*.01 for n in range(301)]
            biases += [cap.flatband_v,cap.at_surface(cap.inversion_psi)['voltage_v']]
            samples=[cap.point(bias)['capacitance_f_m2'] for bias in biases]
            lo,hi=min(samples),max(samples)
            result.append(f'| {corner} | {temperature} | {lo*1e3:.6f} | {hi*1e3:.6f} | {hi/lo:.6f} |')
    result += ['', 'Gate depletion makes the capacitance peak and then decrease on the',
        'positive-bias side; strong accumulation need not reach the oxide limit.', '',
        '### Comparison with pMOS gate capacitance', '',
        record['statement'],
        'The following observation compares the varactor with the pMOS gate',
        'capacitance after shifting the latter by the nondegenerate p+ minus n+',
        f"gate work-function difference ({record['gate_work_function_difference_v']:.9g} V at 27 °C).",
        'Only pMOS samples above its reported inversion threshold are included.',
        'Relative difference uses the one-dimensional varactor as denominator.',
        'This comparison is an observation, not an acceptance requirement or fit.', '',
        '| Corner | Worst difference | pMOS bias (V) | Shifted varactor bias (V) |',
        '| --- | ---: | ---: | ---: |']
    for corner,row in record['corners'].items():
        worst=row['worst']
        result.append(f"| {corner} | {worst['relative_error']*100:.6f}% | {worst['pmos_gate_v']:.3f} | {worst['varactor_gate_v']:.9f} |")
    return result+['',
        'At the worst points (pMOS +0.74 to +0.80 V), the card is close to',
        'accumulation while the shifted varactor is still depleted. Most of that',
        'difference is a flat-band offset between the card and the work-function',
        'estimate, rather than a difference in the depletion level.', '']


NOTE = """
## MOS varactor

`zpdk45_varactor.lib` provides `var_nmos G NW` in tt, ff, ss, fs and sf.
W and L are per-finger dimensions in nm; NF is a whole finger count. All three
are required and checked against the referenced core-transistor contract.
The library defines no M parameter of its own. ngspice's instance multiplier
M=n gives n parallel devices. LVS compares separate drawn instances and does
not merge them into M. The
unchanged layout has n+ diffusions in an n-well, joined at NW, and an n+ gate.
Place the caller-owned well tap and connect it to NW.

The model uses the integrated one-dimensional Poisson solution for a uniform,
fully ionized well. Oxide capacitance is pMOS EPSROX times epsilon0 divided
by physical TOXP; well density is pMOS NDEP; n+ gate density is nMOS NGATE.
With u=psi/(kT/q), the integrated well charge is
Qg=sign(u)*sqrt(2*epsilonSi*q*Nd*(kT/q)*(exp(u)-u-1)). Gate voltage obeys
V=Vfb+psi+Qg/Cox+Vpoly; the pre-inversion capacitance is dQg/dV.
The gate depletes for positive gate charge. Its uniform depletion layer adds
Qg*abs(Qg)/(2*epsilonSi*q*NGATE) to the gate voltage; the accumulating gate is
ideal. The silicon permittivity is 11.7 epsilon0, a project value. The
nondegenerate work-function approximation gives Vfb=-kT/q*ln(NGATE/NDEP),
with common electron affinity and zero fixed/interface charge as project assumptions. There is no
alignment to the transistor capacitance curve.

The pMOS global-corner DELVTO adds directly to Vfb, shifting the curve in the
same gate-voltage direction. Oxide, well density and gate density are unchanged
by corner. Temperature enters kT/q and the Fermi levels through ni(T). The
accepted project values are ni(27 C)=1e10 /cm³ and constant Eg=1.12 eV, with
ni proportional to T^1.5 exp(-Eg/(2kT)); complete ionization is assumed.

The project validation interval is -2 to +1 V, chosen to include
strong-inversion onset. Temperatures outside -40 to 125 C are refused, with native
checks at -40, 27 and 125 C. The 1 MHz probe is a project setting, not a
validated operating-frequency band: majority carriers follow the signal and
minority carriers do not. There is no p+ hole reservoir, but thermal minority
carriers can form during a long hold. At psi=-2*phiF the equilibrium
high-frequency curve clamps to Cmin instead of continuing into deep depletion.

Transient checks use second-order Gear integration. The subcircuit integrates
that capacitance using one internal charge state
and copies its current between G and NW with a behavioral current source.
The sensed storage current already includes ngspice's instance multiplier;
the behavioral copy adds no further multiplier. Its charge is not the physical gate
charge in inversion; a slow drive at negative bias can see more capacitance
than this model gives. The well series resistance is zero, a project value.
No noise, mismatch, gate leakage, breakdown, quality factor, distributed
resistance, quantum centroid, degenerate statistics, nonuniform doping or
validated minimum-geometry accuracy is supplied. C/A uses drawn W*L*NF;
effective-area corrections and gate-end fringe are omitted.
No substrate terminal or well-to-substrate capacitance is supplied.

Each diffusion-facing edge contributes its nMOS CGSO or CGDO and resolved CF,
for total edge capacitance (CGSO+CGDO+2*CF)*W*NF. The simulator readback and
library identities are recorded in models/passive/varactor_cf.json before
library generation. It is not a fitted fringe parameter. No p+/well junction
capacitance is assigned to the n+/n-well contact.
"""
