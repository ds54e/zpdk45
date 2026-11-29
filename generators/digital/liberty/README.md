<!--
SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
SPDX-License-Identifier: Apache-2.0
-->

# Simulation-derived Liberty

Regenerating the six published libraries starts with measuring all 53 cells
at all three corners. Run this from the checkout root with the pinned tools
installed. Set `TOOLS_PREFIX` if the tools are outside `build/tools`, and
set `PYTHON` to choose a different Python 3.12 or later interpreter.

```sh
export TOOLS_PREFIX="${TOOLS_PREFIX:-build/tools}"
export PYTHON="${PYTHON:-$TOOLS_PREFIX/bin/python}"
"$PYTHON" -m generators.digital.liberty.characterize \
  --grid final --out build/liberty-regeneration --pieces-only &&
make liberty
```

The measurement command uses the complete history selection for the `final`
grid and reuses completed pieces with matching inputs. Both commands use
`build/liberty-regeneration` for the pieces. After measurement succeeds,
`make liberty` assembles a minimum and a maximum library for each corner,
runs the full independent comparison and interior interpolation experiment,
and publishes the six libraries and their record in `liberty/`.

Set `ZPDK45_JOBS` to limit the number of concurrent ngspice processes.
Set `OMP_THREAD_LIMIT=1` to run each simulator with one OpenMP thread.
Raw decks, logs and performance measurements stay under `build/`.
The record contains the cell netlist, model library, configuration and
producer source identities, the grid and axes, file hashes, counts, simulator
version and comparison summaries. Independent check source identities are
informational. The shipped record retains its original source identities
for the exact producer versions that reproduce its decks and libraries. `make pdk` verifies these identities before installing
the files beside the other cell views and refuses stale files or mismatched axes.
The three v0.5 preview libraries were republished from their original values with corrected
conditional arc senses, without new characterization, after verifying the source
hashes, reproducing the original bytes with the previous writer, and checking
that only the affected sense lines changed and that measurement counts and
corner ordering stayed the same.

## Characterize in pieces

The generator writes a piece for each cell and corner under
`pieces/<grid>/<corner>/` in the output directory. Each piece identifies the
cell netlist and timing contract, model libraries, generator sources, tool
recipe, grid and history selection. The piece becomes available for assembly
only when its tables and native-run receipt are complete. Repeating the command skips complete pieces with matching identities.
The measurement hash covers the tables and the recorded starts and extrema.
The run receipt keeps the worker count, elapsed time and log directory. The command names a stale or
incomplete piece and asks for `--redo`. Interrupted runs leave their native logs
under `runs/`. A repeat of an interrupted piece uses a new log directory.

For example, characterize two cells at the fast corner and assemble their
default view in a separate command.

```sh
python -m generators.digital.liberty.characterize --out build/timing \
  --grid shipped --cell XOR2_X1 --cell DFF_X1 --corner ff --pieces-only
python -m generators.digital.liberty.characterize --out build/timing \
  --grid shipped --cell XOR2_X1 --cell DFF_X1 --corner ff --assemble-only
```

Repeat `--cell` or `--corner` to select multiple entries. Omitting them selects
the grid's cell list and all three corners. The `shipped` grid uses the 38
cells of the v0.5 preview. The `final` grid uses those 38 in the same
order, followed by these 15 in order.

```text
NAND2B_X1 NOR2B_X1 AOI31_X1 OAI31_X1 OAI221_X1 AOI221_X1 NOR4_X2 DFFR_X2
DFF_X2 DFF_X4 INV_X8 BUF_X8 NAND2_X4 NOR2_X4 SDFF_X1
```

The final order is fixed across changes to the installed cell list. Omitting both stage flags measures
and assembles. Assembly names any missing or stale piece before writing the
requested libraries and a record under `views/<view>/`. Use a separate output
directory for each assembly you want to retain. To reproduce the full
v0.5 preview under the output directory, use `--reproduce-shipped` with
the `shipped` grid and the default cell, corner and view selections. This
also runs the current independent checks. The reproduced release record
retains the original release's comparison evidence.

`--plan-only` prints the per-piece and total propagation, constraint,
capacitance, leakage and added history runs. The constraint estimate includes
the nominal probes shared by setup and hold and the probes to resolve each
search bracket. Planned counts and hours exclude settling and constraint retries.
Give a single-process run time
with `--seconds-per-run` to estimate hours at the process budget. The estimate
defaults to one second per run. The piece receipt keeps the plan and the
issued count, including retries.

## Select where to measure history

The `final` grid uses the same seven slew and seven load indices as `pilot`.
The topology identifies which internal levels are reachable before each
conditional combinational propagation edge and gives a sequence of inputs
that reaches each state. The generator measures every reachable start at
each point for selected edges. Edges with only one start and edges left out
of a selection use the DC start throughout. Under the bench's initialization
the storage cells' clock and clear propagation edges each have one reachable
signature. Constraint searches use the bench's existing initialization.

### Complete selection

The `final` grid defaults to complete selection. It selects every group
edge with more than one reachable start directly from the topology.
Creating it runs no simulator and records no probe values.

```sh
python -m generators.digital.liberty.characterize --grid final \
  --out build/timing-final --plan-only
```

This writes `build/timing-final/selection.json` if it is missing and
verifies it otherwise. Characterization and assembly use the same file.
Use `--complete-selection` to create the file separately or `--selection`
to read one from another output directory. Both selection modes use the
file's hash in every piece. A stale or edited selection is refused by name.
To replace it explicitly, use the appropriate selection command with
`--redo`. Pieces that depend on the old selection also need `--redo`.

For 53 cells and three corners, complete selection covers 224 group edges
with 1,343 additional starts. Including the DC start on each selected edge
gives 1,567 starts for those edges. The seven-by-seven grid requires 197,421
history runs and 333,345 runs overall. The plan lists each cell and corner
and excludes retries.

For the 38 cells of the v0.5 preview alone, the same selection covers
117 group edges in 21 cells, with 513 additional starts, 75,411 history
runs and 133,410 runs overall before retries. Applying the retry rate of
the five-point probe below to that plan would add about 20,570 runs. This
rate reflects the probe's emphasis on the extreme loads.

### Probed selection

Select by measured gap to limit the number of histories measured on the
full grid. The probe measures all reachable starts and the default DC
start at the four combinations of the smallest and largest slew
and load, and at 20 ps and 2 fF. It visits all five points at each of the
three process corners. At each point the gap is the largest absolute difference from the DC start,
over all histories and both delay and output transition. An edge is selected
if that gap exceeds the threshold at any point or corner. The points are set
by `HISTORY_PROBE_POINTS`. The threshold defaults to 0.2 ps, a project value.
Set `--threshold-ps` when creating a selection to use a different value. When
reading a selection, an explicit threshold must match the file.

```sh
python -m generators.digital.liberty.characterize --grid final \
  --out build/history --probe-selection
python -m generators.digital.liberty.characterize --grid final \
  --out build/timing-final \
  --selection build/history/selection.json --plan-only
```

The selection file records the probe measurements, the selected edges and the
added run counts at 0.1, 0.2, 0.5 and 1.0 ps. Pass the same file with
`--selection` for all pieces and their assembly.

### History dwell and measured gaps

The bench uses 10 ps preconditioning ramps, measured from 20% to 80%.
Successive preconditioning ramps start 500 ps apart. The first attempt
starts the measured ramp 500 ps after the start of the last preconditioning
ramp, at every load and corner. The DC start is the long-dwell reference.
Stack nodes with a path to a supply can approach it through weak conduction.
An isolated node can retain charge from its input history.

The output can also retain the tail of its own previous transition, which
can shift the measured delay while it is still settling. To limit that
effect, the bench checks the output when the measured input ramp starts.
The reference is the DC operating point of the same cell, at the same
corner and pre-edge inputs. The bench reads it from the initial solution
of the DC-start transient and reuses it across slews and loads for that
input state and corner.

Current into stack nodes that are still approaching their DC level can
also hold the output away from its DC level, at any load. The check then
lengthens the dwell of a start whose output has no tail. In the five-point
probe this happened at loads up to 2 fF for 67 starts, all at the slow
corner. A table entry measured after a retry describes the longer dwell
that the bench accepted.

If the output differs from its DC level by more than 0.5 mV, the bench
extends the final dwell by 250 ps and tries again. It takes the first
settled attempt through 4000 ps. An unsettled launch at 4000 ps reports
the cell, pin, condition, grid point and input history. The probe and
piece record the DC level, accepted dwell and launch error. They also
record the dwell and launch error of each failed attempt against that
same level. Issued-run counts include these retries. The preconditioning
slew, dwell, retry step, dwell limit and launch tolerance are project
values.

The table gives history delay minus DC delay in ps. The history vectors
use input pin order. The NOR4 and NAND4 stack-node gaps shrink as dwell
increases. The isolated-node gaps for XOR2 and MUX2 persist at the fast
corner. The slow-corner XOR2 gap also shrinks over this range. A different
dwell can move an edge across the probed selection's threshold. The
AOI211 example takes three retries to settle at 16 fF.

| Corner | Edge | Condition | Slew (ps) | Load (fF) | History | 250 ps | 500 ps | 1000 ps | 2000 ps | 8000 ps | First settled attempt |
| --- | --- | --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| Fast | NOR4_X1 A rise | `!B & !C & !D` | 40 | 16 | 0000 → 1000 | Unsettled | -1.1150 | -0.6749 | -0.3509 | -0.0291 | 500 ps |
| Fast | NAND4_X1 A fall | `B & C & D` | 40 | 16 | 1110 → 0111 | Unsettled | -0.9384 | -0.7442 | -0.5738 | -0.2789 | 500 ps |
| Fast | XOR2_X1 B rise | `A` | 160 | 1 | 10 → 11 | -6.8501 | -6.8425 | -6.8324 | -6.8173 | -6.7380 | 500 ps |
| Fast | MUX2_X1 S fall | `!A & B` | 160 | 4 | 000 → 011 | -5.4639 | -5.4634 | -5.4624 | -5.4604 | -5.4487 | 500 ps |
| Slow | XOR2_X1 B rise | `A` | 160 | 1 | 10 → 11 | Unsettled | -9.2928 | -8.6329 | -7.4718 | -2.9252 | 500 ps |
| Fast | AOI211_X1 B fall | `!A1 & !A2 & !C` | 2 | 16 | 0101 → 0000 | — | Unsettled | Unsettled | — | — | 1250 ps, -0.00518 ps |

A dash marks a dwell outside the experiment.

The five-point probe on the 38 cells of the v0.5 preview issued 11,549
runs across 117 group edges and three corners, including 2,099 settling
retries. Of 7,695 history launches, 1,139 needed more than 500 ps. The
longest accepted dwell was 2500 ps and the largest accepted launch error
was 0.4998 mV. Every launch settled within the dwell limit.

The 38-cell plans below exclude retries. The gaps bordering each
threshold are the largest strictly below it and the smallest strictly
above it across all probe points and corners.

| Threshold (ps) | Selected edges | Cells | Added history runs | Gap below (ps) | Gap above (ps) | Planned runs |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0.1 | 100 | 16 | 67,620 | 0.0982 | 0.1039 | 125,619 |
| 0.2 | 59 | 16 | 44,688 | 0.1971 | 0.2064 | 102,687 |
| 0.5 | 20 | 11 | 19,404 | 0.4700 | 0.5357 | 77,403 |
| 1 | 8 | 5 | 8,526 | 0.8796 | 1.4105 | 66,525 |

The ratio of full-grid gaps to probed gaps for unselected edges was measured with the earlier
5 mV launch rule. Full-grid coverage of probed selection is unverified
with the DC-relative launch rule.

## Liberty views

Use `--view default`, `--view min` or `--view max` during assembly, repeating
the flag to emit multiple views. The default view uses DC-start values. The
min and max views take the smallest and largest measured delay and transition
at each grid point. The piece keeps the start that supplied each value.
Constraint, capacitance and leakage values are shared across views. With no
selected edges the views differ only in their library names.

## Assemble and publish the final libraries

Assemble the named `final` cell set from one complete selection and all three
corners. The release record in `build/timing-final/release/` lists the cells
in order, the grid, selection hash, dwell and tolerance values, views, and
library names and hashes.

```sh
python -m generators.digital.liberty.characterize --grid final --cell-set final \
  --out build/timing-final --assemble-release --view default
```

Use `--view min --view max` for a pair of libraries per corner. The pair's
library and file names end in `__min` or `__max`. Both views use the same
pieces. The generator checks the table structure and rounded values and
checks that the minimum and maximum bound each other.

Use `--check-release` in place of `--assemble-release` to add the
independent sample, corner ordering and interpolation checks in the build
directory. The independent simulations compare against the DC tables for
either release choice. Interior slew and load points come from adjacent
indices on the final grid. The interpolation results describe differences
against independent DC simulations. Use `--publish-final` to run those
checks and write the resulting libraries and record into `liberty/`.
The published libraries use the `final` grid and both the `min` and `max` views.

## How the final pieces were made

The published libraries were measured in pieces, one per cell and corner,
split between two machines and then merged. The job that ran and merged them
is not part of the kit. The merge required all 159
pieces and the same complete selection on both sides, and duplicate
measurements had to agree. `liberty/record.json` records the grid, the
cells, the views, the inputs and the published files with their hashes.

## Measurement conventions

The standard cells come from the cell generator. Combinational functions
are canonical sums of products derived by resolving the transistor switch
network. Arc direction and sensitizing side inputs come from that truth
table. Every sensitizing side-input state has its own conditional arc and sense.
A separate switch-network solver in the check requires exactly that set of
conditions and senses.
Supply-only cells have areas and supply pins, with no invented measurements.

| Grid | Input slew | Output load |
| --- | --- | --- |
| Published (`final`) | 2, 5, 10, 20, 40, 80, 160 ps | 0.25, 0.5, 1, 2, 4, 8, 16 fF |
| Older preview (`--grid shipped`) | 10, 40, 160 ps | 1, 4, 16 fF |

The grid points and corner conditions are project values. Input slew is the
20% to 80% time of a linear ramp. Output transition uses the same thresholds. The
load is one capacitor to ground. Delay uses the input and output 50% crossings.
Every corner uses checked transistor subcircuits.
The typical model selector is the `tt` section of `zpdk45_mc.lib` without
random mismatch; the other corners use `zpdk45_corner.lib`.

Setup, hold, recovery and removal use the project's 20% delay-increase
criterion, 4 fF load, 512 ps partner margin and a 1 ps search bracket.
The nominal 256 ps and 512 ps margins must agree within 1 ps. A missing
boundary or an unsettled nominal measurement is an error. Constraint
entries are bracket midpoints, in nanoseconds, with resolution ±0.5 ps. Hold refers to the returning
data edge. Leakage uses initialized storage, not every possible internal
state at each input vector. Clock capacitance uses a captured low state for a rising edge and a captured
high state for a falling edge. Input capacitance is the charge into the pin
during a 40 ps edge divided by the voltage step, with the output switching
into 4 fF. It includes charge coupled from the output. For a pin with sensitizing
states, only its first sensitizing state is measured. Leakage is supply current
times supply voltage only.

The larger drive cells have the same pin functions and timing groups as
their unit-drive versions. The combinational cells with new functions use
the same truth-table rule, including the positive sense on the bubbled
input of NAND2B_X1 and NOR2B_X1. DFFR_X2 has a falling Q arc on assertion
of its active-low clear and rising recovery and removal arcs when clear is
released. Its asynchronous clear and the other drive flip-flops' storage
use the existing initialization.

SDFF_X1 has the extra scan data input SI and scan enable SE. The captured
state is `(!SE & D) | (SE & SI)` at the rising clock edge. There are clock
arcs for each mode, setup and hold on D in normal mode and SI in scan mode,
and setup and hold on SE with opposing values on D and SI. Each of the two
opposing input assignments has both selector edge measurements. This scan
multiplexer and its conditional constraint groups are specific to SDFF_X1.
Clock, clear and scan-mode propagation edges of the storage cells each
have one reachable start under the measurement initialization.

The writer emits nine significant digits. Parse-back compares every rounded
measurement and the entire group structure, including units, pins, states,
functions, conditional arcs, index order and operating conditions. Internal
power is not emitted. Design limits are the upper timing-table indices.

`checks/liberty/check.py --out build/checks/liberty.json` is registered in
`make check`. It checks file and input identities, canonical byte-for-byte parse/write and inventory,
all delay ordering entries and descriptive leakage counts, seven table/function/arc corruptions at each corner
and a stale-input control. OpenSTA reads all six libraries without diagnostics
(except the smoke check's allowed startup notice), checks every cell and pin, and
evaluates 12 seeded grid-point values per corner: eight delays, two setup and
two hold values. It also checks every sensitizing state of the 21 pins with
multiple conditions, using both tie cells and case analysis. It checks the
delay for the possible edge pairing and requires no path for the impossible
pairing. With free side inputs it compares minimum and maximum path delays
to the fastest and slowest eligible tables. Flipping a conditional sense or
declaring it non-unate changes those results. Functions and sequential groups
are read, not exercised beyond these checks. A separate independent state check
requires the exact timing groups for each sequential cell kind, including related
pins, timing types, conditions, senses and table edges. Removing the latch's
data-to-output group is a negative control. Its changed-value and syntax
controls run at every corner. For each view and corner, its short independent
sample selects one entry each for delay, transition, setup, hold, recovery,
removal, capacitance and leakage. The hashes of the three library files for
that view and the corner name seed the selection.
`make check` runs this sample; `make liberty` uses the full sample (at least 133 per
corner), covering every cell with modeled devices.

The independent bench has its own netlist conversion, deck text, waveform
capture, integration and crossing/search code. The benches share cell circuits,
model libraries, corner voltage and temperature, measurement conventions and
the Liberty reader; they do not share deck text, waveform capture or searches.
Both converters pass each transistor's
four explicit diffusion terms to the checked interface. The independent
maximum timestep is 0.05 ps. The shipped and propagation benches use 0.1 ps.
For the pilot and final characterization, the constraint probe print and
maximum steps are `min(1 ps, min(data slew, clock slew)/8)`. A native
`Timestep too small` abort on a constraint probe gets one retry at half
step. Any other native failure, or a failure of the retry, prevents a
complete library. Comparison bounds remain 2% for continuous quantities
and 1 ps for constraint midpoints.

The generator saves a constraint retry list with the native logs for each
piece. The piece receipt includes the list, the number of history retries,
the total retries and the number of constraint table entries that used a
retried probe. Each constraint search receipt
counts its own native runs, including both attempts on a retry, and names
any retried probes it used. A shared probe is charged to one search, and all
searches that use its retry name it. The shipped grid issues no retries.

Delay must follow slow >= typical >= fast. Leakage must be finite and positive;
slow and fast versus typical are counted without an ordering criterion.
The record lists minority states and their three values. These are timing
corners; fast process at high temperature is absent, so none establishes
worst-case leakage. Ordering exceptions fail the check.

A seeded interpolation experiment selects 12 arcs at each corner and rotates
through the timed cells. It takes interior slew and load points from adjacent
table indices and compares simulated delay and transition with bilinear
interpolation. These interpolation numbers cover
delay and transition at interior points only. Relative differences use the
simulated value as denominator. Distributions are descriptive, with no bound;
the largest and median differences appear in the generated user limits.

For the separate grid experiment, run:

```sh
python -m generators.digital.liberty.characterize --grid pilot --out build/liberty-grid7
```

This measures INV_X1, NOR4_X1, DFF_X1 and DFFR_X1 at 2, 5, 10, 20, 40, 80
and 160 ps by 0.25, 0.5, 1, 2, 4, 8 and 16 fF at all three corners.
Constraint tables use the slew axis for data and clock. The pilot writes to
build output with the counts and timings per cell and corner.

These are pre-layout predictive measurements with no silicon correlation,
external physical sequential timing reference, routed parasitics or internal power.
OpenSTA verifies table use, not the physical accuracy of the tables.

OpenSTA reports nine decimal places in nanoseconds. The comparison bound is
eight single-precision machine epsilons relative plus half a reported digit
(0.0000000005 ns), covering its floating-point storage and unit conversion.
Grid points require no intended interpolation; the tool reports small rounding
differences between converted input slew and stored indices.

Each simulation has a 900-second limit. A timeout or inability to start a
simulator makes the check "could not run" and stops regeneration with that
reason; it is not a failed numerical comparison.

The independent check probes simulator identity as bytes with the same
900-second limit. Missing, unexecutable, failing, undecodable or wrong-version
probes report one sentence and classify the check as "could not run".
