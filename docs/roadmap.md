<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Roadmap

| Release | Content | A user can |
| --- | --- | --- |
| 0.5 analog | Core nMOS/pMOS BSIM4 models (corners, temperature, mismatch without validation against measured statistics, two fitted noise parameters without a noise check); poly resistor, MOM capacitor, varactor, diodes; PCells; metal1–metal10; KLayout DRC and LVS; parasitic extraction; Xschem library; analog examples; tool-environment recipe; guide | Go from schematic through simulation, layout, DRC, LVS and extraction to post-layout simulation |
| 0.8 digital | Published library of 53 cells (GDS, LEF, CDL and Verilog) and six Liberty libraries with seven-by-seven tables, a minimum and a maximum library at each of three corners. OpenROAD platform files, three digital examples and a complete set of digital flow checks. | Go from RTL through synthesis, place and route, DRC and LVS to timing analysis with the expanded cell library |
| 1.0 | Minimal IO cells, a ramp controller as the fourth digital example, a mixed-signal example and a finished guide | Take a small mixed-signal design from start to finish |
| 1.1 | High-threshold transistors, LibreLane configuration and a four-word SRAM with installed views | [Compare inverter leakage and delay](guide/hvt-inverter.md), [route a digital core](guide/librelane.md) and [simulate the SRAM](guide/sram-views.md) |
| 1.2 | Thick-oxide IO transistors, a spiral inductor and tool commands with no time limit by default | [Place and check the transistor pair](guide/thick-oxide.md) and [simulate an LC tank](guide/spiral-inductor.md) |
| 1.3 | Loaded AC checks | [checked thick-oxide limits][thick-oxide-ac] · [1.3 release notes](release-notes.md#13) |
| 1.4 | Wire extraction corners, routed thick-oxide LVS, analog operating conditions and a regulator example | [Compare regulator circuit views](guide/ldo.md) · [1.4 release notes](release-notes.md#14) |
| Later | Thick-oxide transient and corner checks, larger SRAM macros and power views, routed digital RC extraction and SPEF, and a dual-domain IO ring with level shifters | — |

[thick-oxide-ac]: limits.md#thick-oxide-loaded-ac-in-release-13

The 0.5 digital preview used 38 cells and three-by-three timing tables.
With the published 0.8 libraries, the OpenROAD flow uses the minimum library
for early paths and the maximum library for late paths at each corner. The
scan flip-flop is available for explicit instances. Automatic synthesis
mapping excludes it, and the libraries omit the `test_cell` group needed for
tool-driven scan insertion. [OpenSTA and OpenROAD loading commands](guide/digital-flow.md#load-the-timing-libraries)

In 1.0 the IO cells run at the 1.0 V core supply and carry no qualification
for electrostatic discharge, latch-up, bonding, probing or bumps. The
mixed-signal example is a 4-bit converter, checked by transistor-level
simulation before layout and by DRC and LVS of its die, which a script
assembles from pads and blocks. [Converter](../examples/mixed/converter/README.md)

Each release is done when its checks pass in the pinned tool environment
(`make check`) and the result table in `docs/status.md` is regenerated from
that run.

Out of scope: silicon accuracy, manufacturing, sign-off, and any claim of
equivalence with another PDK.
