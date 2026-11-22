<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# First-order passive models

Run `python3 -m models.passive.generate` to regenerate the library. Sections
`typ`, `high` and `low` contain `res_poly A B`, `cap_mom A B`, `dio_np A K` and
`dio_pn A K`. All contract parameters are required, in nm. SPICE MOM `bottom`
is a numeric metal index; the Python interface uses a name such as `metal1`.
The MOS varactor has its own corner library, described below.

The poly resistor uses the kit's layer data and project values. The MOM
capacitor uses layer data and finger geometry. The diodes reuse the fitted
transistor junctions of the same polarity. No third-party model card was
used for these passives.

Bounds and MOM bus clearance are resolved directly from `devices/` and `tech/`.
Missing, invalid, off-grid or out-of-range inputs are refused. The SPICE
subcircuits use instance-time guards so invalid values cannot silently simulate.
Range guards allow relative rounding of 1e-12 (a project value) at inclusive
limits. Passive numeric dimensions remain in nm, regardless of their notation.

The poly resistor is sheet resistance times L/W plus two contact resistances.
Temperature coefficients and section multipliers are project values, emitted
in the library header. They are not measured process distributions. No
substrate terminal or substrate capacitance is supplied.

Select one passive section and one transistor subcircuit section per run
when both are needed. Combining passive sections currently causes a parameter
error. Combining transistor sections can retain the first subcircuit definitions;
pinned ngspice exits zero and prints
`Warning: redefinition of .subckt …, ignored`. Look for that line.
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
no gate-edge capacitance term. MOM and diodes are identical in all three
passive sections. These models are predictive estimates, not extracted or
silicon-validated values.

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
