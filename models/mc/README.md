<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Typical corner and local mismatch

No third-party model card was used. The room-temperature mismatch coefficients
come from the [characterization paper](../../sources/hart-2020-cryo-mismatch.json).
The [subthreshold mismatch paper](../../sources/hart-2020-subthreshold-mismatch.json)
supplies qualitative evidence on temperature and no numerical inputs. The
model's mismatch coefficients have no temperature dependence.

Regenerate with `python3 -m models.mc.generate --out models/lib/zpdk45_mc.lib`.
The sections are `tt`, `tt_mc`, `ss_mc`, `ff_mc`, `fs_mc` and `sf_mc`.
Each supplies `nfet_core_x d g s b` and `pfet_core_x d g s b`, embedding
private models so a stale `zpdk45.lib` in the run directory has no effect.
Direct core transistor instances have no public model in these sections alone.

The checked interface uses total width `w = W_per_finger * NF` and length `l`
in metres, with `nf` and `m` as whole counts. Bounds and grid come from
`devices/` and `tech/`; invalid values are refused. Dimension range guards
allow relative rounding of 1e-12 (a project value), accepting equivalent unit
and exponent spellings at the inclusive limits.

The library's `tt_mc` and other `_mc` sections interpolate the Pelgrom
mismatch targets linearly in `log(L)` between 50, 120 and 400 nm and hold
them at their 400 nm values for longer devices. The sensitivity and mixing
corrections continue to vary with length up to 1 µm and stay fixed beyond
that point.

In release 6.0, the default mode of `tools/zpdk45_mc.py` interpolates the
already corrected instance coefficients linearly in `log(L)` between 50,
120 and 400 nm and holds them at their 400 nm values for longer devices.
Both paths use the actual drawn length `L` in the area factor `1/sqrt(W*L)`
over the full valid range (50 nm to 20 µm on the 2.5 nm grid).

Select one transistor subcircuit section and one passive section per run
when both are needed. Two transistor sections retain the first subcircuit
definitions: pinned ngspice exits zero and prints
`Warning: redefinition of .subckt …, ignored`. Look for that line.

The base `zpdk45.lib` may also supply direct instances alongside the typical
subcircuits or global-corner subcircuits. No warning reports the mixed corners:
direct instances, including digital cells, always stay typical while global
subcircuits take the selected corner.

Typical, global-corner and mismatch subcircuits work beside top-level
MOS, diode, switch and resistor models, before or after the instance, and
beside the base library in either loading order. Instantiated user
subcircuits with models beside the devices that use them and passive
devices also work. A user's nested MOS subcircuit whose model is defined
only in an enclosing subcircuit fails with `could not find a valid modelname`
when a mismatch section is loaded. The base library or any top-level model
already causes the same error. Keep that model beside its MOS device.
See [model limits](../../docs/limits.md).
Direct instances accept width or length up to about 1 nm below the minimum
or above the maximum and do not enforce the grid, whole counts or maximum
finger/multiplier counts.

Each subcircuit instance carries its own model copy. Load time grows roughly
with the square of the instance count; measured times and conditions are in
[model limits](../../docs/limits.md).

Monte Carlo `m` makes independent random copies. Their currents need not
equal `m` times one random sample. The native library check tests exact
scaling with each instance's mismatch offsets neutralized at run time, and
tests the shipped random expressions separately. It seeds the simulator
before reading the circuit, making the stale-library comparison repeatable.
It also requires exact equality of paired seeded currents and nominal
currents against the previous library at small, large and multi-finger
geometries, including independent multiplier copies. The check identifies
the previous library by its SHA-256 digest. Each
wrapper holds one private model; section-level recognition placeholders
allow nested copies to expand beside top-level models. Devices use the
wrapper model. These binned-style placeholders have no bin limits, so a
direct instance naming the private model is refused. The random draws and
their scaling are unchanged.

Sensitivity nodes, interpolation, end clamping and room-temperature mismatch
coefficients describe predictive assumptions; this check does not establish
statistical accuracy or silicon validation. The generation inputs and their
identities remain unchanged.

Finger and multiplier counts within a relative 1e-9 of the nearest whole
number are accepted and rounded to that whole number everywhere they are
used. This is a project numerical allowance: `nf={1.17u/90n}` uses 13.
Values farther from a whole number are refused.

A guard refusal prints `could not find a valid modelname`; the line above
names `zpdk45_refuse_<reason>`. In a `.control` sweep using `alterparam` and
`reset`, a refused value prints the error while ngspice keeps the previous
circuit and exits 0. Every later point repeats the last good result because
later `alterparam` commands are ignored. Source the netlist again to continue.
Inspect the messages as well as the exit status.

The checked subcircuits accept optional `as`, `ad`, `ps` and `pd` in every
section. Areas are in square metres; perimeters are in metres and include
the gate edge. These are totals for the whole instance across all fingers;
`m` applies on top (each independent mismatch copy receives the same totals).
All four negative means compute the existing stand-alone transistor layout
geometry; each defaults to -1 (a project sentinel). All four zero or positive
means use the supplied values, including zero. Any mixed negative/nonnegative
combination is refused as `zpdk45_refuse_junction_geometry_partial` through
the existing missing-model guard mechanism. Give all four or none when the
diffusions differ from the stand-alone layout, for example inside a standard
cell. The kit does not check supplied values against any layout. Width,
length, grid and count guards still apply. Schematic symbols retain the
computed defaults.

A subcircuit of your own that passes these terms on must not exchange them
under the same names (`as={ad} ad={as}`): the simulator substitutes them one
after another, so both end up with one value and no message is printed. Use
other parameter names in the calling subcircuit when source and drain are
exchanged.

The same holds for every wrapper formal (`w`, `l`, `nf`, `m`, `as`, `ad`, `ps`,
`pd`): do not use one of these names in a caller `.param` expression that
sets another formal of the same instance. With `.param w=1u wf=1u`,
`Xb b g 0 0 nfet_core_x w={2*w} l={w/10} nf=2 m=1` evaluates `l` against the
wrapper's newly bound `w=2u` and gives 200 nm instead of 100 nm, with no
warning; `w={2*wf} l={wf/10}` gives 100 nm. Name the caller's own parameters
differently. In release 6.0 `check_wrapper_instance_params` rejects such
cross-formal references (`w={2*w}` alone is fine), including a reference that
starts a `\\` continuation line (`l={0.1 \\` then `*w}`). As in
ngspice, `[` and `]` are ordinary name characters: `w[0]`, `width[0]w` and
`[w]` are single caller parameters and are not rejected, but brackets do not
group across spaces or operators, so `a[0 * w / b]` still names the formal `w`.
