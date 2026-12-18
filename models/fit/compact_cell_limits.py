# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Render the published compact standard-cell limits and timing comparison records."""


V50_CELL_LINES = (
    '## Release 5.0 compact standard cells', '',
    '`make pdk` installs 56 standard cells with shared diffusion and one Liberty file per corner',
    '(typical, slow and fast). There are no separate minimum and maximum files: each file holds an',
    'arc for each input state, and the kit loads the same file for early and for late analysis.',
    'Each timing value starts from a settled state without earlier input history. The values',
    'are predictive simulations and give no lower bound for early (hold) timing. In a fast-corner',
    'spot check, `XOR2_X1` was 3.0 ps (6%) faster than its table value. The 4.5 minimum libraries',
    'cover [history-aware early timing](#liberty-characterization) for their cells.', '',
    '**Timing model.** The 53 base cell tables come from the 4.0 tables in `liberty/v40/`,',
    'converted to ns, pF and pJ. The 4.0 tables used the',
    '[models from `models/lib/v40/`](#release-40-transistor-library-fit) in place of the default',
    '`libs.tech/ngspice/` models, and none of the 54 [routed 4.0 timing cases](#release-40-routed-timing)',
    'passed the full gate.', '',
    '**Units.** The 5.0 files are in ns, pF, pJ and kohm. This matches the installed 4.5 files,',
    'so a unitless constraint such as `create_clock -period 2.0` still means 2 ns. The archived',
    '4.0 files in `liberty/v40/` are in ps and fF: do not read them with the same constraint files.',
    '`make pdk`, and the flow when it selects an installed 5.0 kit, refuse a timing file with units',
    'other than 1 ns, 1 pF and 1 V, with other table axes or with a cell area that differs from the',
    'LEF.', '',
    '**Power tables.** These input pins have no `internal_power` table of their own: `D`, `SI`,',
    '`SE` and `RN` of `SDFFR_X1`, `A` of `CLKBUF_X4`, and `A`, `B` and `CI` of `FA_X1`. The files',
    'hold the clock-pin power of `SDFFR_X1` and the output switching energy of all three cells.',
    'A power estimate therefore leaves out what these pins draw while no output changes.', '',
    'The standard-cell check covers the 56 cells with DRC and LVS beside a well tap, agreement of',
    'GDS, LEF, CDL and Verilog, and routing of each signal cell between inverters. It does not',
    'check timing or power; complete release 5.0 check results are recorded in docs/status.md.', '',
)

V60_TIMING_LINES = (
    '**Standard-cell timing checks.** The six min/max views in `libs.ref/zpdk45_std/liberty_qualification/`',
    'include minimum high and low clock pulse widths and `DLH_X1` setup and hold bounds from simulation.',
    'Their characterization covers loads up to 16 fF. The digital flow loads the three Euler corner libraries',
    'from `libs.ref/zpdk45_std/liberty/`. Those libraries extend to 128 fF and omit the pulse-width limits',
    'and the measured `DLH_X1` capture bounds. Applying these checks in the digital flow requires separate',
    'characterization on the Euler timing grid.', '',
)


def v50_lines(receipts):
    """Quote the timing comparisons sealed for release 5.0."""
    lines = [
        '## Release 5.0 evidence cards', '',
        'The table quotes the records in `models/lib/v50_receipts/`; building this page does not',
        'rerun them. Each routed path compares static timing arrivals with a transistor simulation.',
        'A path passes if the simulated arrival lies between the early arrival less 10% and the',
        'late arrival plus 10%. The static arrivals alone do not bound the simulation: a positive',
        'difference means that the circuit was slower than the late arrival. The records do not',
        'name the timing libraries behind the static arrivals, so they do not qualify the 5.0 files.', '',
        '| Design | Result | Paths | Judged | Slower than late arrival | Simulated minus late (ps) '
        '| Smallest margin to the 10% upper bound (ps) |',
        '| --- | --- | ---: | ---: | ---: | --- | ---: |',
    ]
    for design, record in receipts.items():
        value, delta = record['metrics'], record['metrics']['delta_raw_ps']
        lines.append(
            f"| `{design}` | {record['verdict']} | {value['path_count']} | {value['judged_path_count']} "
            f"| {value['raw_false_optimism_count']} | {delta['lower']:+.2f} to {delta['upper']:+.2f} "
            f"| {value['min_optimism_margin_ps']:.2f} |")
    memory = receipts['sram_ctrl']
    return lines + [
        '',
        f"{memory['metrics']['boundary_path_count']} `sram_ctrl` paths cross the memory macro and have no",
        'simulated arrival, so that design is not decided. These explanations remain open:', '',
        *(f'- {item}' for item in memory['indistinguishable_candidates']), '',
        f"Next measurement: {memory['next_best_probe']['measurement']}", '',
        f"SHA-256 of the combined card: `{memory['source_card_sha256']}`.", '',
    ]
