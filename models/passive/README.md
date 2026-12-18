<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# First-order passive models

Run `python3 -m models.passive.generate` to regenerate `zpdk45_passive.lib`
and `zpdk45_inductor.lib`. Both provide `typ`, `high` and `low` sections.
The passive library contains `res_poly A B`, `cap_mom A B`, `dio_np A K`
and `dio_pn A K`. All contract parameters are required. SPICE MOM `bottom`
is a numeric metal index; the Python interface uses a name such as `metal1`.
The MOS varactor has its own corner library, described below.

The poly resistor uses the kit's layer data and project values. The MOM
capacitor uses layer data and finger geometry. The diodes reuse the fitted
transistor junctions of the same polarity. No third-party model card was
used for these passives.

Bounds and MOM bus clearance are resolved directly from `devices/` and `tech/`.
Missing, invalid, off-grid or out-of-range inputs are refused. The SPICE
subcircuits use instance-time guards so invalid values cannot silently simulate.
The resistor, MOM, diode and spiral range guards allow relative rounding of 1e-12
(a project value) at inclusive limits. The spiral checks its resolved
dimensions against the drawing grid and its turn count against whole turns.
Passive numeric dimensions remain in nm, regardless of their notation.

The poly resistor is sheet resistance times L/W plus two contact resistances.
The shipped `res_poly` model uses the generic `poly` sheet resistance of
7.8 ohm/sq from `tech/stack.json` as a placeholder. The source leaves the
silicide status unspecified. A dedicated silicide-blocked sheet resistance is
deferred to v7.0.
Temperature coefficients and section multipliers are project values, emitted
in the library header. They are not measured process distributions. No
substrate terminal or substrate capacitance is supplied.

When you use passives, select one passive section per run. If you use
transistor subcircuits, select one transistor section per run. Combining
transistor sections can retain the first subcircuit definitions. Pinned
ngspice exits zero and prints
`Warning: redefinition of .subckt …, ignored`. Look for that line.

With `zpdk45_mc.lib` or `zpdk45_corner.lib` loaded, combining passive
sections can make pinned ngspice 44.2 print
`Warning: redefinition of .subckt res_poly, ignored`, keep the first section's
definition and exit with status 0. Combining passive sections in a standalone
passive run can give a parameter error. Check the log for redefinition warnings
even if ngspice exits successfully.

The base `zpdk45.lib` may also supply direct instances alongside typical or
global-corner subcircuits. Those direct instances, including digital cells,
always simulate the typical corner without a warning about mixing corners.
Typical, global-corner and mismatch subcircuits work beside top-level
MOS, diode, switch and resistor models, before or after the instance, and
beside the base library in either loading order. Instantiated user
subcircuits with models beside the devices that use them and passive
devices also work. A user's nested MOS subcircuit whose model is defined
only in an enclosing subcircuit fails with `could not find a valid modelname`
when a mismatch section is loaded. The base library or any top-level model
already causes the same error. Keep that model beside its MOS device.
See [model limits](../../docs/limits.md).
The resistor formula is checked within 0.1 %
at -40, 27 and 125 °C. At W=100 nm and L=500 nm in `typ`, it also checks
55.0 Ω at 27 °C and 61.05 Ω at 127 °C; these are project values.

MOM uses a lateral parallel-plate estimate summed over the selected metals,
with facing length equal to drawn finger length minus bus clearance. Thickness,
permittivity and spacing come from the technology data. Fringing, bus, via and
interlayer capacitance are omitted.

Diodes use the same-polarity tt drain junction capacitance and nominal
temperature, plus the stated BSIM4 defaults for omitted junction quantities.
Area is W*L; the gate-free perimeter is entirely isolation sidewall. There is
no gate-edge capacitance term. The legacy diode model gives the same
small-signal capacitance as the corresponding BSIM4 junction at zero and
reverse bias. Its forward-bias capacitance follows ngspice's diode equation.
For a 1 µm × 2 µm junction at +0.4995 V, 27 °C and 1 MHz, `dio_np` gives
3.996 fF versus 3.559 fF from BSIM4, and `dio_pn` gives 3.713 fF versus
3.309 fF. Release 6.0 uses the BSIM4 junction equation and agrees with
those BSIM4 values at this forward-bias point. MOM and diodes are identical
in all three passive sections. All values are predictive estimates.

The typical two-finger M4–M5 `cap_mom_v40` at `L = 280 nm` gives 24.93 aF
differential, 33.0% below the 37.19 aF direct-gap lower bound. Before release 6.0,
typical 1 µm square `dio_np` and `dio_pn` at 27 °C match the small-signal capacitance
of the equal-geometry TT BSIM4 source junction at ≤ 0 V and are 12% higher at +0.5 V.

## Square spiral inductor

Use `ind_spiral A B DOUT=<nm> W=<nm> S=<nm> N=<turns>` with one section of
`zpdk45_inductor.lib`. In Xschem, add the matching inductor selector.
Enter the outside span, trace width and edge spacing in nm and a
whole number of turns. The winding must fit with a clear inner landing.
The model body is identical in `typ`, `high` and `low`. All three sections
use the same nominal series resistance and inductance at DC and low frequency.

In ngspice, a positive instance multiplier `m` divides both the series
resistance and inductance by `m`. This gives the impedance of `m` identical
uncoupled coils in parallel for a positive integer `m`.

Resistance counts squares on metal10 and the metal9 underpass between the
drawn pin centres and includes the nominal via9 resistance per cut. The
addition of 0.386 squares per metal10 elbow is a project value chosen to
match the kit's own layout resistance extraction. The extractor's formula for a
right-angle metal10 bend adds 2·ln(2) − 1 = 0.38629 squares. The extractor gave
0.38629 squares on the 1.2 µm bend coupon. The correction comes from that formula
and has no physical measurement basis. A field solution for a uniform-sheet
right-angle bend gives about −0.44 squares relative to the same centreline
count. The elbow term accounts for up to about 6% of the model's DC
resistance. Using the field correction would lower the modeled DC resistance
by up to about 13% of the model value, as for a two-turn coil with 120 µm
span, 23 µm width and 1.5 µm spacing.

Inductance is the partial inductance of the open path from `A` to `B`,
calculated by integrating over straight rectangular bars with uniform current.

The model omits winding and substrate capacitance, bend and via fields,
external leads, the return path, and skin and proximity effects. It gives
no RF quality factor or self-resonance prediction and has no silicon
validation.

## MOS varactor

The MOS varactor comes from device electrostatics and parameters from the
kit's fitted transistors. It also uses three silicon constants. The library
lists the intrinsic carrier density at 27 °C, the band gap and the
permittivity as project values. The model was developed under an explicit
rule against reading third-party varactor cards, and no third-party model
card was used.

Use `zpdk45_varactor.lib` and one section from `tt`, `ff`, `ss`, `fs`, `sf`.
The subcircuit is `var_nmos G NW W=<nm> L=<nm> NF=<count>`. W is per finger;
all three parameters are required and use the core-transistor ranges referenced
by the varactor contract. The library defines no M parameter of its own;
ngspice's instance multiplier `M=n` gives n parallel devices. LVS compares
separate drawn instances and does not merge them into M.
The generated symbol and selectors use this same interface.

The model follows a uniform n-well Poisson solution, with physical pMOS TOXP,
pMOS NDEP, and nMOS NGATE for gate depletion. Flat band comes from the
nondegenerate work-function difference without alignment; pMOS DELVTO shifts
flat band at the global corners. The accepted project values for intrinsic
carrier density and its temperature law, the full equations, capacitance
extrema and the observed disagreement with the transistor's depletion
capacitance are in [model limits](../../docs/limits.md#mos-varactor).
No transistor card is changed or fitted by this generator.

Capacitance is checked from -2 to +1 V, including the high-frequency inversion
clamp, at -40, 27 and 125 °C with a 1 MHz probe. This probe does not establish a
frequency band. Charge is the integral of that capacitance and is conserved in
transient analysis. A behavioral current source copies the storage current,
which already includes ngspice's instance multiplier, without multiplying it
again. In inversion it is not the physical gate charge. A slow
negative-bias drive can see more capacitance. Well series resistance is zero (a project value);
noise, mismatch, leakage, breakdown and quality factor are not modelled.

Regenerate the resolved CF record before using changed library inputs, with the
pinned simulator available through `TOOLS_PREFIX`:

```sh
python -m models.passive.varactor_generate --read-cf
python -m models.passive.varactor_generate
python -m models.passive.varactor_observation
python -m models.fit.limits
```

`varactor_cf.json` records the simulator readback and all input library hashes.
Generation refuses a stale record. The electrical check independently reproduces
that readback, measures terminal AC current, verifies the inversion boundary and
charge returned over sine cycles, exercises geometry bounds and deliberate
faults, and checks a tapped PCell with DRC and two-terminal LVS. Raw curves and
cycle data are written under `build/checks/models/varactor/`. The shifted pMOS
comparison is observational and is reproduced under `build/varactor-observation/`.
