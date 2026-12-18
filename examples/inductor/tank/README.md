<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Current-driven LC tank

The metal10 spiral and a metal1–metal5 MOM capacitor connect in parallel
between `P` and `RET`. In the bench, `RET` and coil pin `B` are at ground.
The coil uses `typ` from `zpdk45_inductor.lib` and the capacitor uses `typ`
from `zpdk45_passive.lib`, both at 27 °C. A 1 µA AC current
enters `P`. A separate transient analysis uses a single 1 µA pulse and
then measures the free voltage oscillation. The layout places the capacitor
and both via stacks beside the winding.

The four-turn coil has an 80 µm outside span, 1.6 µm traces and 1.5 µm
gaps. The 128 MOM fingers are 50 µm long. The nominal component values
are 21.55 Ω, 2.097 nH and 1.402 pF. These dimensions and bench settings
are project choices. [Build and run the example](../../../docs/guide/spiral-inductor.md)

## Reading the measurements

For series resistance `R` and inductance `L` in parallel with capacitance
`C`, the port impedance is `Z(s) = (R + sL)/(1 + sRC + s²LC)`.
Let `f₀ = 1/(2π√(LC))` and `a = R²C/L`. The peak of the impedance magnitude
is at `f₀ √(√(1 + 2a) − a)`. The damped oscillation period is
`1/(f₀ √(1 − a/4))`, and the amplitude decay time is `2L/R`.
The bench reads the peak inside the sweep. For successive positive voltage
crests after release it divides their time separation by the natural
logarithm of their amplitude ratio to recover the decay time.

The project acceptance band is 1% for impedance magnitude throughout the
sweep, peak frequency, peak impedance, ring-down period and decay time. A separate control uses ideal L and C
with a small series resistance of `0.01 √(L/C)`. Its peak must lie within
0.5% of `f₀`. Opening the underpass leaves a capacitive response. In that
simulation a separate 1 TΩ resistor across the port supplies the DC return. Halving
the MOM finger count moves the peak outside the nominal band. Flat LVS
also detects both changes and a bridge between adjacent turns.

## Nominal simulation

| Quantity | Circuit equation | ngspice |
| --- | ---: | ---: |
| Impedance peak frequency | 2.88007 GHz | 2.87954 GHz |
| Peak impedance magnitude | 79.66451 Ω | 79.66449 Ω |
| Ring-down period | 354.72 ps | 354.87 ps |
| Amplitude decay time | 194.66 ps | 194.75 ps |
| Low-loss peak frequency | 2.93531 GHz | 2.93531 GHz |

The open gives a decreasing capacitive impedance across the sweep. The
64-finger MOM moves the peak to 4.145 GHz. The nominal layout has zero DRC
violations and 19 metal density warnings. Flat LVS matches the Xschem
circuit and rejects an open underpass, a bridged turn and the smaller MOM.

To reproduce the comparison after building the kit, run this command from
the checkout root in the pinned tool environment. The JSON report gives
both the measured and calculated values in SI units.

```sh
python checks/examples/tank/check.py --out build/checks/examples/tank.json
```

## Frequency limits

Before release 6.0, `TANK.gds` connects `cap_mom` through 175 nm `metal1` and
1×1 via stacks. The drawn capacitor branch adds 98.51 Ω of series resistance,
exceeding `R_crit = 77.37 Ω` and overdamping the tank (Q falls from 1.80 to 0.32).

At the predicted peak the model's inductive reactance (about 38 Ω) exceeds
its DC series resistance (21.55 Ω), so the circuit has a clear peak and a
decaying ring-down; this is not a quality factor of a real coil.
The coupon calculations cover straight traces of this width and gap.
Adding 28 fF across the tank (2% of the MOM value) would
already lower the calculated finite-loss peak by about 1.05%. The coupons
give no upper bound for the complete winding's effective capacitance:
the voltage along the turns, bends, ends and crossover fringe are unresolved.
The resonance is a circuit-model demonstration only. The comparison bands
describe numerical agreement at the declared circuit values.
[Capacitance coupon calculations](../capacitance/coupons.py)

## Capacitor routing

Starting in release 6.0, 1.6 µm metal5 straps connect the MOM's top buses
to 4 × 4 via arrays that reach metal10 at `P` and metal9 at `RET`. Using
the stack's sheet and cut resistances, the two straps and their via cuts
contribute 3.79 Ω in total, below the 5 Ω limit. The coil's nominal series
resistance is 21.55 Ω. Earlier releases used the metal1 buses and
single-cut via stacks.
