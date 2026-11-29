<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Parasitic extraction

Predictive metal and via resistance with area, lateral, fringe and field-region
substrate capacitance, using the pinned
KLayout application. See [the user limits](../../docs/limits.md#parasitic-extraction).

From the repository root, with `TOOLS_PREFIX` selecting the pinned tools:

```sh
make pdk &&
"$TOOLS_PREFIX/bin/python" -m examples.analog.layout.build inv build/pex/inv.gds &&
"$TOOLS_PREFIX/bin/python" tools/zpdk45_pex.py \
  --layout build/pex/inv.gds \
  --design examples/analog/design/inv.json \
  --output build/pex/inv.spice
```

Use the corresponding design and layout for `mirror` or `ota5t`. The writer
supports the flat rectangular analog example placements and labelled nets.
Resistance coverage is metal1, metal2 and via1; capacitance also includes
drawn poly connected through contacts. This is not a general layout
device recognizer. `--klayout` can select the pinned application explicitly.
Exit status is 0 on success and 2 on input or tool failure. Invalid input
leaves an existing output unchanged. The output is a subcircuit; simulation
requires a suitable bench and model-library selection.

By default, solved sections live only for the current invocation. To reuse them
across extractions, give the command `--section-store DIRECTORY` or set
`ZPDK45_PEX_SECTION_STORE` to that directory. Use a directory you control.
Each entry holds one Maxwell matrix, including its terminal order and numerical
diagnostics. The key covers the mesh faces, conductor and dielectric geometry,
boundaries, solver implementation and numerical libraries. Concurrent callers
share completed matrices. Each layout still counts every requested section
against its own limit. A named store only grows. Entries from other versions
stay on disk and are ineligible for reuse. The report counts only newly
performed solves. When a store is named, the report includes its status and any
reason for bypassing it.
The numerical process checks for solver replacements and source mismatches
with the qualification record. Replacement detection covers a fixed set of
objects, so the checks isolate deliberate faults by giving those runs no store.
For a deliberately altered input, leave the directory and environment setting
unset.

A complete `make check` at the usual total budget of six compares the extended
example netlists byte for byte at one and two processes, first with six matrices
missing and then with all matrices available. It records that the six-process
comparison exceeds the extraction check's allocation. Running the parasitic
extraction check alone with a budget of six exercises all three process counts.

- [Extraction APIs and analytic coupons](extract_USAGE.md)
- [SPICE writer conventions](spice_writer_USAGE.md)

`rules.py` generates the rule table and 66 evaluable analytic coupons from
`tech/stack.json`. `make pdk` writes these views under `build/pdk/libs.tech/pex`.
The generated copies beside the source are checked for consistency. A further
two substrate coupons explicitly record missing inputs. Coupon dimensions
and comparison tolerances are project values. The native comparison uses
1% relative tolerance and zero absolute tolerance; all eleven wire failures
remain visible in the expected outcome file and generated limits.

`closed_form.py` provides separate analytic single-wire and two-wire
capacitances and 30 in-domain coupons for independent comparison with the
solver and extraction. Formula facts come from
[`sources/sakurai-spn-20000471-capacitance.json`](../../sources/sakurai-spn-20000471-capacitance.json)
and are attributed in `NOTICE`. Inspection and use are restricted to PDF
pages 44–45; all other pages, including the teaching compact-model example,
are excluded. No document text, figures or PDF are redistributed. The 15%
closed-form comparison criterion is a project value, separate from the
native plate-coupon tolerance.

`field_solver.py` is a separate two-dimensional electrostatic calculation for
rectangular conductors and horizontal dielectric bands. Extraction calls it
for each missing local cross section. A named store can supply earlier solves.
Coordinates use any single length unit and the returned Maxwell capacitance
matrix is in F/m, including the named reference conductor. Each column is the
charge response to one terminal at one volt. Off-diagonal entries are negative
mutual capacitances. The solver integrates electric displacement across cell
faces and solves the resulting sparse, symmetric finite-volume equations with
NumPy and SciPy from the pinned environment. For the present model it orders the dielectric block
with symmetric minimum degree on the pattern of A + Aᵀ, factors it once and
solves one excited terminal at a time. The bottom reference potential is
reconstructed from the excited solutions. It reads no external solver data.

Conductor boundaries and dielectric interfaces must coincide with mesh faces.
Dielectric half-cell distances are combined in series at an interface; the
distance inside an ideal conductor is zero. Unspecified outer faces have zero
normal flux. Rectangles that overlap or touch distinct terminals, missing
permittivities, unaligned geometry and nonpositive dimensions are errors.
Remote insulating faces approximate an open domain; they are not extra ground
conductors. Accuracy of a new geometry requires its own refinement check.

The verification command uses project mesh settings: smallest feature divided
by 24 at interfaces, grading by at most `1 + 2/24` away from interfaces, and
outer boundaries 32 times the largest feature away. It repeats each coupon
with 48 divisions and with twice the outer distance. The acceptance limits
are 1% change on refinement and 0.2% on domain enlargement, independently of
the fixed 15% comparison with the published formulas. It checks both pair
total and mutual capacitance, and isolated total and fringe capacitance.
Exact checks include uniform and layered parallel plates, a rectangular
staircase approximation to coaxial cylinders at three resolutions, and charge
conservation and reciprocity. Tests also exercise an intervening full plate,
invalid inputs, scale invariance and deliberately corrupted charge accounting.

```sh
"$TOOLS_PREFIX/bin/python" -m checks.pex.field --out build/pex-field/result.json
```

The command is registered as `pex/field` for `make check`. It writes a small
check result to the selected JSON file and measurements, timings and input hashes to
`build/pex-field/result.measurements.json` and returns a failing status if any
acceptance condition or deliberate-fault control fails. Optional explicit
`--proposed-field-oxide-nm` and `--proposed-field-oxide-eps-r` arguments evaluate
a substrate sensitivity proposal. They do not set technology values, generate
extraction coefficients or change extracted netlists. The comparisons qualify the stated extraction approximations, not silicon accuracy.


## Wire capacitance

`coefficients.py` describes each cross section by conductor thickness, lower
and upper distances, exact widths and spacing in nm, and dielectric bands.
Geometry comes from `tech/`. Mirrored pairs request the same canonical section. The pinned Python, NumPy and SciPy solve them at
24 divisions and extent 32 with at most six processes within `ZPDK45_JOBS`.
No coefficient tables, interpolation or table-generation step are needed.

The default limit is 5,000 distinct sections, checked before parallel solving.
Use `--section-limit 10000` to raise it. The command prints a JSON extraction
report with section and solve counts, elapsed time, clamped intervals, net
totals and notices for widths beyond the verified range. Measured solve counts and time for the three analog layouts are given in
[the generated limits](../../docs/limits.md#parasitic-extraction); actual time
depends on geometry and hardware. Each pair also
uses two isolated controls on the same mesh, counted as separate solves.

The substrate reference lies 300 nm below the silicon surface; the field
oxide has eps_r 3.9. Both are unsourced project values recorded in technology.
The substrate capacitor endpoint is the single net named by **every nMOS body**
in the design file (VSS in the examples). Zero or multiple such nets cause a
one-sentence refusal. Same-net capacitors are omitted; same-net conductors
still shield other nets. Routed metal over diffusion has neither a substrate
term nor a junction term. Device models retain their capacitances over drawn
active regions. Poly remains a connected conductor and shield there.

Conductors on different layers couple only where their projections overlap.
There is no fringe coupling between non-overlapping projections. Projection
boundaries divide area and edge intervals. The nearest visible conductor above
or below is treated locally as a plane. Uncovered portions see the next
conductor.

The listed error figures apply to the qualified geometries for isolated wires
and same-layer arrays, including those over or under wide planes. Several wires
on neighbouring layers fall outside those figures, including a bus under a wide
conductor with another bus below.
A project comparison against complete finite-section solves covered 272
two-layer and 412 three-layer layouts. It used three- and five-wire buses,
one wire over or under a bus, flanked stacks and side-by-side stacked nets,
with widths of 1 and 4 times the minimum in the two-layer sweep.
No layout was refused.

Extracted netlists are unreliable for dense multi-layer routing because the
capacitance errors go in both directions. Most wire totals were too high.
The largest underestimates were 49% in two-layer layouts and
56% in three-layer layouts.
The extraction omits the nearest inter-layer mutual entirely (−100%) wherever
upper and lower wires have no overlap in projection.
This affected 547 of the 684 measured layouts.

In the two-layer layouts, a wire total was up to 98% high, a same-layer
adjacent mutual up to 157% high (390% with a common pitch), the nearest
inter-layer mutual up to 440% high, and stacked-net substrate capacitance
up to 63% low. In the three-layer layouts, the corresponding worst errors
were +154%, +220%, +530% and +116%.
In the three-layer layouts with a wide upper conductor, wire totals were
up to 63% high.
The generated limits give the worst errors by layout family and the six
observations repeated by the field check. The check uses a band of two
percentage points around each recorded error.

End faces carry no edge term. An end-on neighbour receives half the lateral
term. For facing edges with different vertical environments, the two lateral
estimates are averaged to give one reciprocal capacitor.

Each edge sees only its nearest same-layer neighbour within 32 H, where H
is the larger of thickness and the nearer plane gap (lower gap for open tops).
Pair plane corrections and lateral mutuals come from the same Maxwell matrix;
fringe is not added again on a facing edge. With two neighbours the plane
coefficient adds their independent corrections and clamps a negative result
to zero. Every clamped interval is counted; lateral mutuals stay unchanged.
In the full-solver flanked-wire comparison, 545 of 10,152 cases were exceptions
to the mutual bound. The cut-off accounts for 279. The other 266 exceeded
the 20% bound within range, with a worst in-range error of +42.54%.

Widths through 64 minimum widths are solved directly. Above that endpoint,
each edge coefficient is extrapolated linearly in log width from direct
solves at 32 and 64 minimum widths; the plate term stays analytic.
Continuation was verified up to eight times the endpoint for isolated and
paired metal1 wires over poly, with an open top or metal2 above. Other
environments are outside that verification. Beyond eight times the endpoint,
extraction still extrapolates and emits an unverified-width notice.

`qualification.json.gz` stores full-solver reference measurements for long
array, flanked-wire, extrapolation and tail sweeps. It is not read to obtain
extraction coefficients. `make pdk` checks the solver, coefficient code, section store and
technology identities and refuses a stale record with a regeneration command.
The driver hash in the embedded solver report is informational and reflects
the driver used when that report was generated. New qualification records
omit it.
The registered field check reruns a live subset, the fixed formula coupons,
fault controls and all three analog layouts. To regenerate the record, run
the following command in the pinned tool environment.

```sh
"$TOOLS_PREFIX/bin/python" -m generators.pex.qualify \
  --work build/pex-qualification --jobs 6
```

Non-Manhattan shapes are refused. There is no well/junction coupling network,
inductance or frequency dependence. Above metal10 the medium continues with
eps_r 2.5; physical passivation remains missing. The digital platform uses a
separate per-length estimate with field-solved area and fringe capacitance.
See the [generated limits](../../docs/limits.md#parasitic-extraction) for the
measured accuracy, substrate sensitivity, omitted tail and scope of the
comparisons.

## Experimental complete parallel sections

Use `wire_model='complete'` in the Python writer’s `write` or `write_many` for sections of up to a few dozen parallel wires on one to five layers. It adds capacitance between conductors on different layers whose projections do not overlap, and coupling beyond the nearest same-layer neighbour. On the inverter, mirror and OTA examples, signal-net totals changed by at most 0.15% and ground-net totals fell by 2.2–4.6%. Dense buses and sections over wide planes can exceed the window limits and use the present model. The default is `'present'`.

Each section has a constant transverse cross section. The solver uses the actual widths and dielectric bands down to the substrate. Conductors of the same net remain separate terminals during the solve. The mesh uses whichever of the original 16-division and physical-separation 24-division grids has fewer cells, with the original grid on ties. Each wire supplies its own substrate flux. The writer averages the two directed mutual capacitances, merges capacitors by net and rebuilds each diagonal from the emitted terms. A negative term stops extraction. For a mutual at least 1% of the smaller wire total, disagreement above 10% of the mean also stops extraction.

### Where a coupling can be lost

A window includes a neighbour only if its transverse edge-to-edge gap is within **both** layer cut-offs. Overlapping projections have zero gap. The distances below apply to a wire above the substrate. The mid-heights `h` in the table come from averaging each conductor’s top and bottom heights and adding the 0.300 µm depth of the field-oxide reference plane below the silicon surface ([`tech/stack.json`](../../tech/stack.json)).

| Layer | Cut-off (µm) | `h` (µm) | Layer | Cut-off (µm) | `h` (µm) |
| --- | ---: | ---: | --- | ---: | ---: |
| Poly | 9.60 | 0.34 | Metal6 | 76.16 | 2.52 |
| Metal1 | 15.04 | 0.54 | Metal7 | 94.40 | 3.35 |
| Metal2 | 23.04 | 0.79 | Metal8 | 146.24 | 4.97 |
| Metal3 | 31.36 | 1.05 | Metal9 | 198.08 | 7.19 |
| Metal4 | 39.68 | 1.38 | Metal10 | 326.08 | 11.19 |
| Metal5 | 57.92 | 1.95 | | | |

Any lower conductor beyond its layer’s cut-off but within the upper layer’s cut-off can lose its entire mutual. A metal1 wire only 0.3 µm wide lost a mutual equal to 1.31% of a metal10 wire’s total at a gap of 15.1 µm. The missing capacitance goes to substrate. In the two-conductor comparisons, totals stayed within 0.25% of the whole-layout reference. The present model omits non-overlapping inter-layer capacitors at every distance.

For upper-wire mid-height `h` above the substrate, lower-conductor width `W` and edge gap `s`, estimate the lost fraction of the upper-wire total as `(atan((s+W)/h) − atan(s/h)) / π`. Use the same length units throughout and radians for the angles. Against sixteen references beyond the cut-off, this estimate was within 0.7 percentage points for 30 µm planes and the poly plate. It underestimated the share by 1.0–1.2 points for 0.3–10 µm metal1 strips beside metal10.

| Lower conductor | Upper conductor | Edge gap | Lost mutual / smaller total |
| --- | --- | ---: | ---: |
| 30 µm metal1 | 0.8 µm metal10 | 15.1 µm | 13.1687% |
| 30 µm metal1 | 100 µm metal10 | 15.1 µm | 3.4070% |
| 30 µm metal1 | 50 µm metal9 | 15.1 µm | 3.4232% |
| 40 µm metal2 | 60 µm metal8 | 23.1 µm | 1.7078% |

All four emitted mutuals are zero. With a third conductor, two interacting windows can include different neighbours and the asymmetry check can stop a section inside the size limits. Adding a 140 nm metal4 wire at the metal1 edge in the 100 µm metal10 example gave 14.58% disagreement. Moving that wire 1 µm inward gave 20.93%. Both drawings stopped at the 10% limit. The finite-bus comparisons cover minimum-width metal4 through metal6. The densest pitches qualified on one, two and three layers were 4.445, 11.895 and 19.466 times the 280 nm minimum. The sparse pitch was 64.5 times the minimum. Wide minimum-pitch buses use the present rules.

### Window size and fallback

The complete model orders dielectric cells with recursive grid separators and releases the factor and its index array after each solve. Both grids have a cap of **888,480 dielectric unknowns**. The conductor limits for one through five occupied layers are 63, 58, 63, 128 and 128, respectively.

The cap bounds memory on the measured admitted windows. In 391 comparisons, each ordering solved the same grid in its own fresh process. On those grids, all above 168,000 unknowns, the separator ordering used 1,665–2,014 bytes per unknown. The allowance of 2,179 bytes per unknown adds 10% to the highest rate in the paired calibration runs (1,980.4) and rounds up to a whole byte. The highest calibration rate in the installed record was 1,944.4 bytes per unknown. On smaller windows, the Python process's starting memory can push the rate above the allowance. One solve with 34,056 unknowns used 3,440 bytes per unknown and peaked at 117 MB, well below the guard.

In one reused process per bus, all 79 windows from two dense buses stayed below the allowance, including the process's starting memory. The size-ordered replays used 133 windows near the previous caps plus the current grid choice for 22 of those windows originally measured on an older grid. Each direction admitted 134 solves and rejected 21 at the unknown cap. The highest resident memory was 1.627 GB in ascending order and 1.609 GB in descending order. Both replays and the full qualification completed with zero stops at the normal guard.

Above a cap, all interacting stretches on that interval use the present rules together. For an admitted solve, the layout reader monitors the numerical process, with 64 MB of sampling headroom below 2 GB. Reaching the guard stops the solve and transfers its group to the present rules. When a test replaces the shared solver, the complete model uses the present ordering under the same cap and resident guard. The report lists the named sections and counts memory-guard fallback separately from geometry fallback. Standard error and a SPICE comment give the fallback count. Crossings, ends, pads, squares, active regions and device poly retain the present rules. The report also counts otherwise parallel stretches retained beside a crossing, end or pad. Those counts were 147 for the inverter, 106 for the mirror and 778 for the OTA. The complete model handled 113, 90 and 552 stretches, respectively.

### Accuracy comparisons

The finest-grid, whole-bus and corpus references use the same solver with a finer mesh or a larger window, so these comparisons test the mesh and window choices. The panel calculations and formula coupons provide independent comparisons.

The wire-total comparisons use a 15% relative limit. For a stacked net, substrate capacitance below 1% of its reference net total is exempt from the relative comparison. At that threshold a 15% substrate error changes the total by 0.15%. Flux beneath a screen can decay exponentially, so no fixed grid can give uniform relative accuracy at arbitrary screening depths. A 24-division grid missed 15% in the same geometry with wider planes (+18.4% at 4.5 µm half-width and +47.5% at 6 µm). A composite screen gave +120% on the ordinary grid. The affected terms were roughly one billionth of the wire total or less. The floor affects comparisons only. The writer emits the computed substrate flux. In the finest-grid and corpus comparisons, the floor exempted 965 of 17,111 stacked substrate terms, of which 946 were within 15%, and the largest change in a net total due to an exempt term was 0.0017%.

All five screen drawings were admitted on their ordinary grids. The table compares their substrate flux with the finest original grid solved. For the paired planes the term is the substrate of the two joined central wires. For the composite screens it is the covered central wire’s substrate. The last column covers every wire in the drawing.

| Screen | Reference divisions | Substrate error | Reference substrate / total | Largest wire-total error |
| --- | ---: | ---: | ---: | ---: |
| Planes, 3 µm half-width | 64 | +16.00% | 1.17 × 10⁻⁹ | −0.193% |
| Planes, 4.5 µm half-width | 48 | +42.30% | 7.77 × 10⁻¹³ | −0.177% |
| Planes, 6 µm half-width | 64 | +207.55% | 5.03 × 10⁻¹⁶ | −0.193% |
| Composite, 0.35 µm overlap | 64 | +13.22% | 3.36 × 10⁻⁸ | −0.366% |
| Composite, 0.88 µm overlap | 64 | +120.30% | 1.04 × 10⁻¹⁴ | −0.259% |

The 3 µm stacked term remains unconverged. Its ordinary-grid value is 4.00394 × 10⁻¹⁹ F/m. Original 48 and 64 divisions gave 3.47613 and 3.45173 × 10⁻¹⁹ F/m, a further decrease of 0.702%. Wire totals stayed within 15% in the compared cases.

Across the finest-grid windows, whole-bus references, corpus and two-wire shorts, the largest non-exempt stacked substrate error was +0.5816%, on the 3-layer bus at 5.4505 µm pitch. That leaves 14.42 percentage points to the 15% line.

Comparisons with whole-bus references cover windows above the earlier original-grid caps on one to three occupied layers. On four and five layers, the largest original-grid windows compared for accuracy had 253,552 and 338,480 unknowns, respectively. Measurements of larger original-grid windows on those layers cover memory use only.

The corpus includes 671 GDS layouts, with a common translation of less than one 0.5 nm database unit applied to all vertices in each drawing as needed, and 36 numerical requests that retain their exact sub-grid coordinates. The complete model handled 706 of 707 layouts, 14,735 of 20,879 two-wire shorts and 12,202 of 12,202 cases from the present qualification. The other layout and the other 6,144 two-wire shorts used the present rules on at least one stretch. All 24 wide-plane reference cases fit. Larger windows over wide planes can still exceed admission. Twelve separate straight-panel calculations test totals and non-exempt mutuals against the grounded-film image solution.

The extracted lateral capacitance of the metal7 near pair was 5.73538 × 10⁻¹¹ F/m. It differed by −10.39% from the closed-form coupon (6.40035 × 10⁻¹¹ F/m) and by −0.31% from the 48-division field solution (5.75322 × 10⁻¹¹ F/m). The largest difference among the formula coupons was −10.54% for the metal9 near pair, within the formula’s stated 15% accuracy.

### Regeneration

In the pinned tool environment, allow six processes and 24 GB. Large reference solves run separately in fresh processes with an 8 GB ceiling. On a shared machine with that allocation, regeneration took 2 h 48 min 42 s. It started with an empty section store and requested 19,478 distinct keys. To reuse solved sections, set `ZPDK45_PEX_SECTION_STORE` to a directory containing entries from the same solver, materials and grids.

```sh
export ZPDK45_JOBS=6 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
"$TOOLS_PREFIX/bin/python" -m generators.pex.qualify_complete --stage all --work build/complete-qualification
```

The command publishes a compressed record after the numerical comparisons and controls pass. Run `make pdk` to install it. A stale, incomplete or missing complete-model record leaves the default kit available. Selecting the complete model then reports the reason and the regeneration command. The live check validates the installed record, uses a private store and lists the drawings it leaves out.

For cold writer costs and simulation forecasts, install the kit and use a fresh output directory.

```sh
"$TOOLS_PREFIX/bin/python" -m generators.pex.qualify_complete --stage cost --work build/complete-cost
```

The 128-wire four-layer block has 1,192,576 unknowns, above its grid cap of 888,480. The cost command exits 1 while the block takes the present model. Its work directory’s `cost-lines.json` lists the missed complete-model coverage line. Either writer can emit up to 999,999 encoded bytes per netlist.
