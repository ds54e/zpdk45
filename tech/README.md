<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Technology data

`layers.json`, `rules.json` and `stack.json` are the single source for physical
views. Tests validate their schemas, source references and geometric consistency.
Lengths are integer nm; the lateral grid rule is in pm. Vertical stack heights
are not restricted to the lateral grid. Missing quantities remain null.

Every fact carries provenance: `SOURCE` names a record and locator,
`PROJECT_VALUE` gives a project justification, `DERIVED` gives a calculation,
and `MISSING` gives the reason a value is unavailable. Source documents and
upstream filenames retain their original names for attribution.

The NCSU FreePDK45 rule tables and metal stack table are primary. OpenRAM's
pinned technology files supply layer identities and implementation references;
no compact-model cards are used. The selected interpretations are described in
[the decisions](../docs/decisions.md).

Grouped rows of the source stack table apply to every metal or dielectric
named in that group. Each interlayer dielectric contains the via connecting
the adjacent metals; the poly dielectric contains the contact. The tabulated
metal permittivity describes the dielectric between lines on that metal level.
Heights start at the silicon surface, z = 0, and add poly, poly dielectric,
metal1, then each dielectric and metal through metal10 without gaps. Gate
oxide, barrier and etch-stop thicknesses are omitted. A via spans its dielectric;
contact spans both poly and poly dielectric, from the surface to metal1.
Resistance derived from geometry uses resistivity times via length divided by
the square of its width. For via9 the stated source resistance is retained;
the geometrically derived alternative remains a sensitivity bound in the data.

Metal density checks report warnings. Use metal fill to meet the limits.
The fill command reports the windows it could not bring within the limits.
The rule data still lists an unused schedule for errors from v0.8.

The pad opening width, metal10 enclosure and opening spacing rules use
placeholder project values. They have no qualification for bonding, probing
or bumps.
