<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Tapped SRAM tile

Generate the single-site and four-site GDS layouts from the repository root
with the pinned Python and KLayout package.

```sh
"$TOOLS_PREFIX/bin/python" -m examples.sram.tile.layout build/sram-tile
```

Each site contains two cross-coupled inverters and two access devices. All
six use the MOS generator's isolated active, poly, implant, Vt marker,
contacts and metal landings. Two tap PCells tie the continuous well stripes
to the supplies. The wiring between devices, across seams and at the outer
edges is drawn by the tile generator. The layout uses separate diffusions
for the six devices.

The pitch is 2.940 µm along a row and 3.360 µm between rows. Reflect alternate
columns left to right and alternate rows top to bottom. The poly wordline
crosses columns and ends at a metal1 contact on each side. BL and BLB run
on metal2 between rows. The horizontal metal3 supply rails abut along a
row. Mirrored rows share a rail and its via landings. Metal2 straps at the
ends connect all supply rails of the same polarity.

Including taps and outer terminations, the single tile is 4.060 × 3.850 µm
(15.631 µm²). The 2 × 2 coupon is 7.000 × 7.210 µm (50.470 µm²). Sharing
the seams saves 12.054 µm² compared with four separately terminated tiles.

Run the native check to generate both layouts, check their DRC, and compare
the extracted coupon to a four-site schematic. It writes DRC and LVS reports
and `measurements.json` under `build/checks/sram/tile/`. Junction values are
grouped by net and device polarity. Areas use squared database units and
perimeters use database units, including the gate edge. The JSON records
the unit size in nanometres.

```sh
"$TOOLS_PREFIX/bin/python" checks/sram/tile/check.py --out build/checks/sram/tile.json
```
