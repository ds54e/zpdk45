<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Routed LVS

Start at the root of the ZPDK45 source checkout and use the Python
interpreter from the pinned tool environment. `make pdk` builds the kit
in `build/pdk`.

Follow the [fractional-N example](../../examples/digital/fracn/) to run
the RTL-to-layout flow. A successful run writes the layout `merged.gds`
and its netlist `routed.cdl` to the chosen output directory, `build/fracn`
in the example. If you already routed the example, reuse both files from
that run.

Run the comparison below. If you chose a different output directory,
adjust the two input paths and the report path.

```sh
python tools/zpdk45_lvs.py --layout build/fracn/merged.gds \
  --routed-netlist build/fracn/routed.cdl --cell fracn --report build/fracn/lvs.rpt
```

KLayout extracts the devices and their connections. For each gate, terminal or
passive marker, the deck uses bounding boxes to find nearby polygons, then
tests their exact geometry. A terminal touching two separate nets across a
positive area is ambiguous. Polygons on the same net count as one hit.
One slanted shape on a tested layer, such as a well, implant, marker, poly,
contact or capacitor metal layer, makes each device that uses it test the
whole drawn layer. This preserves the result when
merging slanted polygons would round their intersections.
The deck groups fingers on each active island and combines matching parallel
transistors. Netgen compares the resulting circuit with the CDL.

With the published libraries the fractional-N controller matched its CDL
with 2,907 synthesized cells and 17,846 grouped MOS devices per side, or
20,132 transistors counting parallel copies.
The v0.5 preview fractional-N controller matched its CDL with 2,935
synthesized cells and 18,058 grouped devices per side, or 19,982 transistors
counting parallel copies. A layout with two separate copies of the
controller (5,870 synthesized cells) also matched, with 36,116 grouped
devices per side. Routed LVS with two jobs used up to 0.609 GB of resident
memory per process for the single layout and 1.112 GB for the two-copy
layout. These measurements apply to those v0.5 preview layouts with
axis-parallel shapes and the pinned tools.

On an earlier v0.5 preview route of the fractional-N controller using
area-only wire capacitance, adding a single 45° triangle on the n-well
layer made the run slow enough that it was stopped while KLayout was still
working. The largest process used 0.590 GB of resident memory with two jobs.
