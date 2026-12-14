<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Device contracts

Device contracts declare each device's name, terminals, layers, parameters and
range policy. They are the single source for device interfaces.
Physical rules and stack quantities are resolved from `tech/`.

Numeric bounds are inclusive and grids are absolute. Booleans, nonfinite
values, unknown parameters and values outside a range or grid are errors.
Symbolic bounds refer to physical rules, tap geometry or the selected MOM
metal stack. Numeric implementation limits without a source are project values.

Core MOS W is per-finger width and L is drawn gate length, both in nm. NF is
the finger count; M is a parallel multiplier. The SPICE X wrappers take total
width in metres, so callers pass `w = W * NF * 1e-9`. D, G, S and B are the
terminal order. The explicit per-finger contract is required for model emission.

Passive contracts specify resistance geometry, MOM layer selections and
junction dimensions. Tap and via contracts describe interconnect geometry.
Their availability as data does not imply that every layout or electrical
view has been implemented.

The 4.0 installed kit keeps `devices/res_poly.json` byte for byte, including
its historical pending `PROJECT_VALUE` note on sheet resistance. The shipped
`res_poly` model uses the generic `poly` sheet resistance of 7.8 ohm/sq from
`tech/stack.json` as a placeholder. The source leaves the silicide status
unspecified. A dedicated, version-gated silicide-blocked `polyres` sheet
resistance is deferred to v7.0.

| Device | Terminals | Drawn parameters |
| --- | --- | --- |
| [Thick-oxide nMOS](thkox/nfet_thkox.json) | D, G, S, B. Tie B to ground in simulation. | W, L in nm, NF and M each 1 |
| [Thick-oxide pMOS](thkox/pfet_thkox.json) | D, G, S, B. Tie B to the 1.8 V supply in simulation. | W, L in nm, NF and M each 1 |
| [Square spiral inductor](ind_spiral.json) | A on metal10, B on metal9 | Outside winding span DOUT, trace width W, edge gap S and turn count N |

The spiral's SPICE subcircuit is in `zpdk45_inductor.lib`. Select `typ`,
`high` or `low` to use the same nominal coil model.

The thick-oxide pair has two predictive, guarded SPICE models and their
Xschem symbols for settled DC at 1.8 V, 27 °C, in the `tt` section. Tie S
and B to the same rail for the unloaded checks. The loaded DC declaration
gives the limits for simulating a source away from its rail with the body
still on its rail. The loaded checks solve both polarities of a resistive
load with a 0 V or 1 V latch input. Within the stated
reverse source-to-body voltage ranges, the sweeps
checked only the direction and monotonicity of the threshold shift, the sign
of the body current and an upper bound on its magnitude. The simulator's
minimum conductance sets the body current seen in these sweeps. Body-effect
values are unfitted BSIM4 defaults.
[Loaded DC declaration](thkox/loaded_range.json) ·
[Thick-oxide limits](../docs/limits.md#thick-oxide-transistors)

The KLayout layout cells strap the source to the local body tap in the
default tied placement. If the device reference lists separate-body
placement, you can wire the source and body independently. The installed
KLayout design-rule checks cover the thick-oxide marker around IO
transistors. Mixed layout-versus-schematic comparison (LVS) compares saved
masks with four-pin CDL in drain, gate, source and body order.

Starting with kit 1.4, routed LVS (`--routed-netlist`) and cell parasitic
extraction (PEX) with `zpdk45_pex.py --cell` support isolated, on-grid
rectangular thick-oxide units. The legacy `zpdk45_pex.py --design` mode
still refuses thick-oxide devices.

See the device reference for the selected kit's placement choices.
[nMOS device reference](../docs/guide/reference/devices.md#nfet_thkox) ·
[pMOS device reference](../docs/guide/reference/devices.md#pfet_thkox)
See the [thick-oxide placement guide](../docs/guide/thick-oxide.md) for
placement, LVS and extraction steps.
