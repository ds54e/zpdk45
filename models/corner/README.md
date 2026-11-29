<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Global threshold corners

The global corners use a threshold band defined by the typical transistor
model's own target tolerances. No third-party model card was used.

The five global corners are tt, ss, ff, fs and sf. Each shifted section embeds
a private copy of the project tt model inside its subcircuit, preserving every
parameter.
Use `.lib models/lib/zpdk45_corner.lib ff` and
`X1 d g s b nfet_core_x w=1u l=50n nf=1 m=1`, or `pfet_core_x`.
A direct core transistor instance has no public model in a shifted section
alone and fails. Loading the base library as well makes it use the typical
corner, as described below.

To check that the four shifted sections can be regenerated, run these commands
from the checkout root with the selected kit Python as `python`.

```sh
mkdir -p build &&
python -m models.corner.generate --output build/zpdk45_corner.lib &&
cmp build/zpdk45_corner.lib models/lib/zpdk45_corner.lib
```

If the files match, `cmp` prints nothing. If they differ, it reports the
difference and exits with an error. To replace the shipped library, run
`python -m models.corner.generate` without `--output`.

The typical-corner transistor subcircuits are in `zpdk45_mc.lib`, section
`tt`. It also embeds private models, so a stale `zpdk45.lib` in the run
directory cannot replace the intended typical model.
Select one transistor subcircuit section and one passive section per run
when both are needed. Loading two transistor sections retains the first
subcircuit definitions: pinned ngspice exits zero and prints
`Warning: redefinition of .subckt …, ignored`. Look for that line.

The base `zpdk45.lib` may also be loaded for direct instances. There is no
warning about mixing corners: direct instances always stay at the typical
corner while subcircuits use the selected global corner. Digital cells using
direct instances in a mixed netlist therefore remain typical during a corner
run.
Typical, global-corner and mismatch subcircuits work beside top-level
MOS, diode, switch and resistor models, before or after the instance, and
beside the base library in either loading order. Instantiated user
subcircuits with models beside the devices that use them and passive
devices also work. A user's nested MOS subcircuit whose model is defined
only in an enclosing subcircuit fails with `could not find a valid modelname`
when a mismatch section is loaded. The base library or any top-level model
already causes the same error. Keep that model beside its MOS device.
See [model limits](../../docs/limits.md).
Direct instances also accept width or length up to about 1 nm below the minimum
or above the maximum and do not enforce the grid, whole counts or maximum finger/multiplier counts.

Each subcircuit instance carries its own model copy. Load time grows roughly
with the square of the instance count; measured times and conditions are in
[model limits](../../docs/limits.md).

The shift magnitude comes from the N-S-02 and P-S-02 target tolerances, divided
by the recorded threshold response gain and rounded to 0.1 mV. Gains were
measured at per-finger W=1 µm, L=200 nm, NF=M=1 and 27 °C, averaged over both
shift signs and linear/saturated threshold extractions. ff lowers both
threshold magnitudes, ss raises both, fs makes nMOS fast and pMOS slow, and sf
reverses that combination. The measured mean shift is matched by construction.

The X interface takes total width `w = W_per_finger * NF`, in metres. Device
contracts supply inclusive bounds; off-grid, fractional-count and out-of-range
inputs produce errors. Dimension range guards allow relative rounding of
1e-12 (a project value) so equivalent unit and exponent spellings work at
the inclusive limits. Calibration and embedded-model identities are checked
before generation. Interface references are recorded in `sources/`.

These are predictive target-tolerance corners, not a measured process spread.
They add no global mobility, oxide or resistance shifts. Temperature and local
mismatch remain separate assumptions.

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
