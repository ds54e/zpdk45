<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Rectangle metal fill

`generators` is a namespace package. From the repository root:

```python
from generators.fill import density, fill, parameter_ranges
report = density("metal1", [[0, 0, 100, 100]], [0, 0, 1000, 1000])
ranges = parameter_ranges("metal1")
tiles, after = fill("metal1", [], [0, 0, 1000, 1000],
                    ranges["tile_nm"][0], ranges["gap_nm"][0])
```

Coordinates are nm; rectangles are `[x0, y0, x1, y1]`, with positive extents
and every vertex on `GRID.1`. Only metal1–metal10 are supported. Values on the
manufacturing grid remain exact internally. Polygon inputs, nonfinite numbers,
booleans, off-grid coordinates and parameters outside the inclusive declared
ranges raise `ValueError`. Density merges overlapping rectangles. Shapes may
extend outside the die; they are clipped for area and still obstruct fill.
Window placement is specified once in the module docstring.

The engine reads the width, base and wide spacing, grid, density thresholds,
window geometry and release severities from `tech/rules.json`. An alternate
rules path or mapping may be supplied through `FillEngine(rules)` or the
functions' `rules=` keyword. Missing mandatory IDs and malformed or unsupported
loaded rule conditions fail closed. The declared gap maximum is 2000 nm;
the fallback tile maximum for a layer with no wide tiers is also 2000 nm.
These are generator policy choices bounding the parameter envelope, not
additional physical rule values. On current layers the tile maximum comes
from the smallest wide-space width threshold. No physical values are copied.

Fill is deterministic, row-major and conservative. It protects against each
original shape's width-dependent spacing when a tile can exceed the rule's
strict parallel-run threshold. The tile side bounds that run length.
With the shipped rules no tile reaches a wide-spacing run-length threshold,
so fill keeps only minimum spacing to wide wires. DRC judges wide spacing
per facing shape pair; a row of separate tiles is not one long neighbour.
No tile overlaps an original shape or another tile. Exact integer area
comparisons protect **every** intersecting window's maximum, including partial
tile intersections. Overfull input windows receive no fill and are marked
unfixable by addition. A satisfied shared window can gain metal while filling
a deficient neighbour; it always remains within maximum.

The regular grid is a greedy construction. A residual low window means there
is no additional admissible tile on this grid after the run; this is not a
proof of infeasibility under another placement or a less conservative
clearance. Pitch, keepouts, tile granularity and overlapping windows' maxima
can all leave a deficit. Input signal DRC is not repaired or certified.

The implementation caps candidates at 2,000,000, windows at 10,000 and input
rectangles at 10,000, raising before a truncated fill is returned. It sweeps blocked candidate-index intervals by row and scans density
windows for each surviving candidate; union area uses an exact x sweep. Large combinations of these limits may be
slow. This is a small-layout reference engine, with no large-layout runtime
claim or streaming/spatial-index implementation.

## Rectangle command

From the repository root, run this example with Python 3.12 or later. It
creates an empty `metal1` layout in a new directory under `build/` and saves
the density report there.

```sh
(
    set -e
    mkdir -p build
    work=$(mktemp -d build/rectangle-density.XXXXXX)
    cat > "$work/layout.json" <<'JSON'
{"layer": "metal1", "rects": [], "die": [0, 0, 1000, 1000]}
JSON
    python generators/fill/report.py "$work/layout.json" > "$work/density.json"
    python - "$work/density.json" <<'PYTHON'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as report:
    windows = json.load(report)["after"]
below = sum(window["below_minimum"] for window in windows)
above = sum(window["above_maximum"] for window in windows)
print(f"{below} below the minimum, {above} above the maximum")
PYTHON
    printf 'Report saved to %s\n' "$work/density.json"
)
```

Exit status `0` means the reporter calculated density successfully, even if
some windows fall outside the limits. The second Python command counts the
`below_minimum` and `above_maximum` flags that are `true` in the report's
`after` windows. If both counts are zero, every window is within the limits.

The empty layout has one window with too little metal and none with too much.
This run adds no metal, so `fill_rects_nm` is empty. The report also
includes the `before` windows, rule IDs and severity by kit version, and the
allowed fill settings. To add fill, include both `tile_nm` and `gap_nm` in
the layout.

## GDS command

```sh
python tools/zpdk45_fill.py --layout build/input.gds --output build/filled.gds \
  --report build/fill.json --layers metal1 metal2 metal3
```

Use the pinned Python and `TOOLS_PREFIX`. The command accepts one flat cell
with rectangular geometry, the technology database unit, and known layer
purposes. `--top` must match that cell. Hierarchy, paths, nonrectangular
polygons, unknown layer purposes and existing fill are refused. Text and pin
shapes are preserved. Selected metal coordinates must lie on the technology
grid. The domain is the shared bounding box of all drawing geometry, exactly
as in the DRC deck; no undrawn die margins are implied. A metal-empty test
region may use a rectangle on the nonconducting text drawing layer to define
that boundary. Fill never extends it.

`--keepouts build/keepouts.json` accepts an array of rectangles in nm.
Keepouts block tile interiors on all requested layers and do not contribute
metal area. Expand them explicitly if extra clearance is desired. The report
lists each window's before/after fraction, residual status, and intersecting
keepouts. A keepout covering a whole window is explicitly identified.
Other residual deficits are greedy placement outcomes, not proofs that a
better placement cannot meet density. Existing above-maximum windows cannot
be repaired by addition.

The command uses the largest permitted tile and smallest permitted gap from
the engine's technology-derived ranges. It adds shapes only on each requested
metal's `fill` purpose. Drawing shapes, pins and text are never changed or
removed. DRC checks physical width, spacing, grid and density on drawing plus
fill, with a separate `FILL.TOUCH` marker for contact with drawn metal. LVS
refuses fill touching drawn metal or its adjacent contacts or vias and otherwise
excludes it from conductors. Resolve `FILL.TOUCH` first: the DRC union merges
touching fill into the wire, so a narrow touching sliver may have no separate
width marker. Parasitic
extraction ignores fill, including its capacitance. Technology LEF and the
OpenROAD platform need no fill datatype; this command does not integrate fill
into place-and-route.

Resource policies are project values: 100 µm per domain axis (10,000 µm²),
10,000 selected input rectangles plus keepouts, 100,000 total input shapes,
and a 16 MiB input file. With the pinned tools, filling all ten layers took
about 0.7 seconds on a 10 µm by 10 µm test layout with 100 rectangles, and
about 21 seconds on a 100 µm by 100 µm layout with 10,000 rectangles.
Fill runs in one process and finishes without a time limit by default.
Use `--timeout SECONDS` to set a time limit.
On input or tool refusal it prints one sentence, exits 2, and publishes no new
GDS or partial fill. It stages output before replacement and retains an
existing output on input, tool or time-limit failure. Exit 0 means all
selected density windows meet the limits; exit 1 publishes a completed
geometric result with residual windows listed in the report. This command
neither repairs input DRC nor certifies a circuit.

Reader refusals include a fixed reason token, such as `HIERARCHY`,
`RECTANGLE`, `EXISTING_FILL`, `UNKNOWN_PURPOSE`, `ZERO_AREA` or `OFF_GRID`.
Zero-area selected metal rectangles are refused before checking the grid.
The GDS is replaced before the report: if GDS replacement fails, the previous report
stays intact. A later report replacement failure can leave the new GDS with
the previous report. The failure message says that the output GDS was already
replaced. Each report records `output_gds_sha256`, the SHA-256 of the output
GDS bytes; compare it with the GDS to detect a stale pair. Rerun the command
to publish a matching pair.
