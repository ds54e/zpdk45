# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Render the published compact standard-cell limits and timing comparison records."""
from hashlib import sha256
import json


# Sealed 20-path timing comparisons: verdict, paths, paths at a macro boundary.
V50_STA_RECEIPTS={'fracn':('PASS',8,0),'ramp_ctrl':('PASS',8,0),'sram_ctrl':('INCONCLUSIVE',4,3)}
# SHA-256 of the combined card that held the three receipts.
V50_STA_CARD_SHA256='c8e4c80198d7083dcf4a2c26d9ddc045024a4d2cdd65915962df2bdae685ebf2'


def v50_receipts(root):
    """Read the sealed timing comparisons; refuse anything but the complete measured 20-path set.

    Every counted or quoted number is recomputed from the observations. The three receipts together
    are the combined card without their added digest field, so its bytes are rebuilt and hashed.
    """
    from checks.digital.sta_card import CONTROLS, GATE, judge
    from checks.evidence_schema import validate_receipt
    from tools.strict_io import parse_strict_json

    receipts, sources = {}, set()
    for design, (verdict, paths, boundary) in V50_STA_RECEIPTS.items():
        name = f'models/lib/v50_receipts/sta_card_{design}.json'
        try:
            record = parse_strict_json((root/name).read_bytes(), name)
            validate_receipt(record)
            metrics, rows, source = record['metrics'], record['paths'], record['source_card_sha256']
            stats = judge(rows)
            judged = [row for row in stats['rows'] if not row['boundary']]
            observed = {key: value for key, value in stats.items() if key not in ('rows', 'verdict')}
            observed.update(
                delta_raw_ps=dict(lower=min(row['delta_raw_ps'] for row in judged),
                                  upper=max(row['delta_raw_ps'] for row in judged)),
                min_optimism_margin_ps=min(row['t_max_wide_ps']-row['spice_ps'] for row in judged))
            expected = dict(path_tier=20, path_count=paths, boundary_path_count=boundary,
                            judged_path_count=paths-boundary, widen_fraction=0.1, waveform_bytes_retained=0,
                            widened_false_optimism_count=0, widened_pessimism_count=0)
            accepted = (
                record['evidence_mode'] == 'measured-comparison' and record['verdict'] == verdict == stats['verdict']
                and record['consumer_gate'] == GATE and record['case_id'] == f'sta_card_{design}_tier20'
                # A row is a boundary row exactly when it has no simulated arrival.
                and stats['rows'] == rows
                and all(metrics[key] == value for key, value in (*expected.items(), *observed.items()))
                and [item['control_id'] for item in record['negative_controls']] == list(CONTROLS)
                and all(item['passed'] is True for item in record['negative_controls'])
                and (not boundary or bool(record['indistinguishable_candidates'] and record['next_best_probe'])))
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ValueError(f'{name}: unreadable or incomplete timing receipt: {error!r}') from error
        if not accepted:
            raise ValueError(f'{name}: not the sealed measured 20-path timing receipt')
        receipts[design] = record
        sources.add(source)
    # Field set and serialization of checks.digital.sta_card.sta_card and main.
    verdicts = {record['verdict'] for record in receipts.values()}
    card = dict(tier=20, evidence_mode='measured-comparison',
                verdict=next((v for v in ('FAIL', 'UNSUPPORTED', 'INCONCLUSIVE') if v in verdicts), 'PASS'),
                receipts={design: {key: value for key, value in record.items() if key != 'source_card_sha256'}
                          for design, record in receipts.items()})
    digest = sha256((json.dumps(card, indent=1, sort_keys=True)+'\n').encode()).hexdigest()
    if not sources == {digest} == {V50_STA_CARD_SHA256}:
        raise ValueError('The timing receipts are not the contents of the one combined card they name')
    return receipts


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


def v50_lines(root):
    """Quote the timing comparisons sealed for release 5.0."""
    receipts = v50_receipts(root)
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
