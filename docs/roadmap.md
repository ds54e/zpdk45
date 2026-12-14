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
| 1.5 | Source-tree tooling and standalone checks for banked 8×2/8×4 SRAM release installation, 53-cell and `CLKBUF_X4` power characterization, native routed digital SPEF extraction (`low`/`typ`/`high`), and a routed SRAM controller example | [1.5 release notes](release-notes.md#15) |
| 1.6 | Source-tree generators, tools and standalone checks for a dual-domain 1.8 V / 1.0 V banked IO ring, level shifters and post-layout IO Liberty views at 25 °C. `make pdk` installs the same base kit as in 1.5. | [1.6 release notes](release-notes.md#16) |
| 1.7 | Source-tree generators, tools and standalone checks for a compact two-row comparator and closed-loop post-extraction simulation of the four-rail converter. `make pdk` installs the same base kit as in 1.6. | [Dual-domain converter limits](limits.md#dual-domain-converter-limits-in-release-17) · [1.7 release notes](release-notes.md#17) |
| 2.0 | Source-tree generators and standalone checks for an abstract banked IO floorplan and DRC and LVS on the routed dual-domain die. Separate fixtures check three-corner IR drop on a representative grid and simulate a stand-alone extracted regulator. `make pdk` installs the same base kit as in 1.7. | [Single-die assembly and supply-grid limits](limits.md#single-die-assembly-and-supply-grid-limits-in-release-20) · [2.0 release notes](release-notes.md#20) |
| 2.1 | Source-tree artifact verification, batched cell DRC and LVS, an adjustable check runner, a device qualification matrix, typical-corner temperature libraries, wire-capacitance correlation, multidomain power checks and a four-terminal Kelvin coupon. `make pdk` installs the same base kit as in 2.0. | [Temperature model limits](limits.md#version-21-typical-corner-temperature-models) · [2.1 release notes](release-notes.md#21) |
| 2.2 | Separate tools for mirrored standard-cell rows, diagonal abutment, voltage drop and electromigration, utility cells and scan insertion, faster timing characterization, unchanged SRAM view checks, OpenRCX rules generation, and analog parasitic extraction through metal6. The planned high-threshold standard-cell variants were deferred. In place of the planned pre-sealed OpenRCX ruleset, the source provides a rules generator and documents the failed qualification of `DIAGMODEL ON`. `make pdk` installs the same base kit as in 2.1. | [Standalone OpenRCX limits](limits.md#version-22-standalone-openrcx-rules-limits) · [2.2 release notes](release-notes.md#22) |
| 3.0 | Separate tools for reduced-path SRAM timing and metal-fill RC reduction on a built-in 100 µm, three-wire test structure using 2D slices. Other tools cover Monte Carlo yield sensitivity, a bandgap simulation with an unfitted stand-alone vertical PNP model and a behavioral amplifier, noise, and transient supply drop. The tiled SRAM compiler generates physical, SPICE and behavioral views. A characterized timing library and other planned items that did not ship in 3.0 remain deferred. `make pdk` installs the same base kit as in 2.2. | [Product decisions](decisions.md) · [3.0 release notes](release-notes.md#30) |
| 4.0 | Six-family transistor models, three-terminal passives, diffusion-shared standard cells and tools for mixed-signal simulation and routed timing | [4.0 preview and timing limits](release-notes.md#40) |
| 4.5 | Installed simulation benches for a 10-bit split-DAC SAR converter, a banked SRAM core and substrate isolation, with their sealed results | [4.5 circuit bench limits](limits.md#release-45-circuit-benches) · [4.5 release notes](release-notes.md#45) |
| 5.0 | Compact standard cells with one timing library per corner, and a routed timing comparison on 20 paths | [5.0 limits](limits.md#release-50-compact-standard-cells) · [5.0 release notes](release-notes.md#50) |
| 5.5 | Measured analog layout, mixed-signal fault and timing table records | [5.5 release notes](release-notes.md#55) · [5.5 limits](limits.md#release-55-evidence-cards) |
| 6.0 (planned) | Fix the leave-one-seed-out tolerance and remeasure with a stimulus that distinguishes the 27 unresolved mixed-signal fault pairs | [Mixed-signal results](limits.md#release-55-evidence-cards) |
| 7.0 (planned) | Add a dedicated, version-gated silicide-blocked sheet resistance for `res_poly` and preserve the shipped 4.5–5.5 models. | Use the dedicated sheet resistance when selecting 7.0 |

Rows marked `(planned)` describe directional targets rather than commitments; each
release ships only what passes its checks in the pinned tool environment.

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
