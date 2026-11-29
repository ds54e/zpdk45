<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Extraction APIs

Run native extraction in the pinned KLayout application 0.30.7. The modules
import without KLayout so their input contracts can be tested in pure Python.
The application and its APIs are covered by `sources/klayout-0.30.7.json`
and attributed in `NOTICE`; no tool code is redistributed.

`technology()` validates the generated rule table against `tech/stack.json`.
Layer numbers, drawing datatypes, grid, database unit and widths come from
`tech/`. Sheet resistance is ohms per square; via area resistance is the
stated per-cut resistance times the cut area in square micrometres. Contact
joins poly to metal1. All conductors use SquareCounting; via merge distances
are zero. The stated via9 nominal is retained, with its formula value kept
only as a sensitivity bound in the rule table.

- `net_resistance(geo, ports, tech)` accepts a mapping from layer names to
  database-unit Regions and two `(layer_name, Polygon)` ports. It returns
  ohms or raises `OpenCircuit`. The network solver includes parallel and
  zero-ohm edges, using a one-ampere source.
- `plate_capacitance_regions(a, b, shields, coeff)` returns farads from
  overlapping Regions after subtracting all shields. `plate_coefficient`
  derives the stack coefficient in F/µm². The caller supplies intermediate
  conductor shields in stack order.
- `write_gds` validates generated rectangles. `read_gds` refuses unknown
  layers and mismatched database units. Both check geometry. Input rectangles
  use nm; native Regions and Polygons use database units. Ports must lie
  within their conductors.

The native check writes and rereads all 66 evaluable coupon layouts. Each
wire has its prescribed body and external W-by-W ports. Sampling the port
centres adds one square: 2% on the 50-square bodies, exceeding the unchanged
1% project tolerance. This error is recorded without correction. Via chains
alternate landing straps; the cut-only term subtracts separately extracted
strap resistance from the complete native network. No analytic strap
resistance is subtracted.

The 45 plate pairs check geometry and units using the same coefficients as
their analytic calculation. They do not validate capacitance physics. The two older
substrate coupons remain unevaluable because sourced field-oxide inputs are
missing. They are unchanged by the separately declared project substrate model.

`capacitance.extract` accepts net/layer Manhattan rectangles in nm, a
`Coefficients` provider, the substrate net, the conductor order and optional
active-region rectangles. `solve_layout.calculate` first collects distinct
sections, enforces the section limit, solves them within the process budget,
then emits the capacitors and report. `spice_writer.write` recovers drawn poly
connectivity and active masks natively and calls this path through pinned
Python. See [wire capacitance](README.md#wire-capacitance) for the model and
[the limits](../../docs/limits.md#parasitic-extraction) for its measured scope.

## Measure a wire after reopening its GDS

The GDS carries the conductor shapes. Keep the two port rectangles from
`coupon_geometry` with their layer names and coordinates in nm. After reading
the GDS, use `polygon` with the same technology mapping to convert each
rectangle to a polygon in database units.

From the checkout root, create the `build/` directory and save this macro as
`build/wire_coupon_resistance.py`.

```python
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from generators.pex import extract

coupons = json.loads(Path("generators/pex/coupons.json").read_text())["coupons"]
coupon = next(coupon for coupon in coupons if coupon["id"] == "wire_metal1")
tech = extract.technology()
geometry = extract.coupon_geometry(coupon, tech)
port_rectangles = geometry["ports"]

gds = Path("build/wire_metal1.gds")
extract.write_gds(geometry, gds, tech)
reopened = extract.read_gds(gds, tech)
ports = [(layer, extract.polygon(rect, tech)) for layer, rect in port_rectangles]
resistance = extract.net_resistance(reopened, ports, tech)
print(f"{resistance:.6g} ohms")
```

Run the macro from the checkout root with `TOOLS_PREFIX` set to the pinned
tool installation.

```sh
QT_QPA_PLATFORM=offscreen "$TOOLS_PREFIX/bin/klayout" -b -r build/wire_coupon_resistance.py
```

The macro prints `19.38 ohms`.
