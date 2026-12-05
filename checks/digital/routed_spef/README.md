<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Routed SPEF contract

`generators.digital.rcx.spef.serialize(network, inventory)` takes a version 1
network for one linked top. The independent netlist inventory lists each
logical net as signal, clock, or power/ground and names its top ports and
leaf instance pins with their directions and masters. The network identifies
the extractor, corner, and route. Its geometry uses integer coordinates
with an explicit number of database units per micrometre. Each routed net
names the physical node where each logical terminal lands.

Physical node numbers are positive signed 32-bit integers local to a net.
A point is identified by its layer and coordinates. Sharing a point across
nets is an error. Repeated points within a net need an explicit ideal join.
The caller supplies the graph and ideal joins, including any joins between
different layers. The writer checks this graph without inferring connections
from wire shapes. It contracts the ideal joins and checks that every node
and pin can be reached on its net. Between each pair of distinct nodes that
remain, it sums the conductances of parallel resistors and writes one
resistor with that conductance. This preserves the nodal resistance matrix
and lets OpenSTA read the full conductance. A finite resistor bypassed by an
ideal join is an error. Several terminals on one contracted node retain
separate names and zero-ohm connections to one representative terminal,
with top ports preferred.
Only these deliberate alias connections can have zero resistance.

Every net in the logical inventory is required. Power/ground nets and
one-terminal stubs carry explicit exclusion reasons and have no routed
elements or net sections. Their top ports still appear in the port list.
The writer requires at least one included net and omits `*PORTS` if the
top has no ports.
The `// ZPDK45_ROUTED` comment records the design, schema, database units,
net classifications, exclusions, and provenance. `read_identity(text,
release=True)` requires this comment and extracted provenance. The bundled
fixture is synthetic.

## File format

The writer produces deterministic ASCII rows with explicit names, an empty
date, and no name map. Names are case-sensitive. A name component starts
with an ASCII letter, underscore or dollar sign. The rest of its base can
also contain decimal digits, periods, plus signs and hyphens. Escape
`.`, `$`, `+` and `-` with a preceding backslash. A single final bus index
uses literal brackets and a nonnegative decimal number with no leading
zeroes except `0`. Literal brackets in the base, separators embedded in a
component, and alternate escape spellings are rejected.

| Record | Meaning |
| --- | --- |
| `*DESIGN "top"` | The top Verilog module |
| `*DIVIDER /`, `*DELIMITER :`, `*BUS_DELIMITER [ ]` | Hierarchy, pin and node suffixes, and bus bits |
| `*T_UNIT 1 PS`, `*C_UNIT 1 FF`, `*R_UNIT 1 OHM`, `*L_UNIT 1 HENRY` | Fixed units for this subset |
| `*DESIGN_FLOW "PIN_CAP NONE"` | Wire capacitance only |
| `*PORTS` | Each top port and its direction, using `I`, `O` or `B`, when the top has ports |
| `*D_NET name total` | A routed net and its total capacitance in fF |
| `*CONN` | `*P port direction` or `*I instance/path:pin direction *D master` |
| `*CAP` | Numbered rows with a node and ground capacitance, or two nodes and mutual capacitance |
| `*RES` | Numbered rows with two nodes and resistance |
| `*END` | End of the current net |

An internal node is named `net/path:number`. A port reference is a single
name component. An instance pin reference uses a colon before the pin.
For example, `chain/stage\.1:A` means pin `A` of instance `stage.1` inside `chain`.
The writer keeps ohms and converts farads to femtofarads at the file
boundary. Element amounts and capacitance totals have a decimal point or
an exponent so OpenSTA reads them as real numbers. A number printed as
`2147483648.0` is outside the range of OpenSTA's signed integer tokens.
Ground capacitances on one contracted node are added before conversion.
Positive amounts must stay finite and positive in single precision. For
capacitors and nonzero totals this includes OpenSTA's conversion from the
rounded femtofarad amount and unit scale back to farads.
Liberty pin capacitance and external timing loads are supplied separately
to OpenSTA.

After ideal joins are contracted, each unordered pair of coupled nodes on
distinct included nets occurs once in the physical ledger. In the file,
each incident section has one `*CAP` row for the pair, with identical
capacitance and opposite endpoint order. Each `*D_NET` total contains the
full coupling incident on that net and its ground capacitance. The reader
checks literal reciprocal pairs and detects duplicate physical pairs even
when they use different names for the same zero-ohm landing. OpenSTA uses
`read_spef -coupling_reduction_factor 1.0` to count the full mutual as load
on each incident net.

## Fixture and checks

The routed bus follows two buffers. From the first buffer output to
`tap[0]`, the route is 20 Ω + 30 Ω = 50 Ω. The spur branches after the
20 Ω resistor and has two resistors in parallel. Their equivalent is
40 Ω × 120 Ω / (40 Ω + 120 Ω) = 30 Ω, so the spur is also 50 Ω from the
driver and 60 Ω from the tap. The second buffer input and the top tap
share a landing. The tap has 4 fF of ground capacitance, the adjacent wire
has 3 fF, and the tap junction couples to that wire by 2 fF. The fixture
also includes a branched clock. Corner scale factors belong to the
fixture input.

The independent reader checks sets exactly, nonzero quantities within
`1e-9` relative, and expected zeroes exactly. A fresh OpenSTA process
checks the linked inventory, the complete and partial annotation lists,
the two driver loads and the sink wire delay. A 4 fF external load at the
spur lets OpenSTA timing distinguish the 30 Ω equivalent branch. The native
check also measures a resistance and a capacitance at the signed 32-bit
integer boundary, and checks annotation of a top with no ports. The load
report displays 0.001 fF increments. The original SPEF and each control
have separate tool logs under `build/checks/routed-spef/`.

```sh
python -m unittest tests.test_routed_spef
python checks/digital/routed_spef/check.py --out build/routed-spef.json
```
