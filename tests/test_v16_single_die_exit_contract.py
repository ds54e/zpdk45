# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the single-die release contract with synthetic native receipts."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checks.mixed.v16_single_die_exit_contract import ExitBundle, ExitVerdict, verify


NATIVE_REPORT_STAGES = ('lvs_schematic', 'lvs_cdl', 'pex')


def digest(label):
    return sha256(label.encode('utf-8')).hexdigest()


def record_digest(record):
    return digest(json.dumps(record, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False))


def seal(receipt):
    receipt['receipt_sha256'] = record_digest({k: v for k, v in receipt.items() if k != 'receipt_sha256'})
    return receipt


def bind_run(bundle):
    live, run = bundle['live'], bundle['run']
    installed_sha = record_digest(live['installed'])
    inputs_sha = record_digest({key: live[key] for key in ('release', 'inputs', 'tool_lock', 'plan')})
    run.update(installed_sha256=installed_sha, inputs_sha256=inputs_sha)
    run_sha = record_digest(run)
    bundle['status'] = dict(release=live['release'], run_sha256=run_sha, installed_sha256=installed_sha,
                            inputs_sha256=inputs_sha)
    for rows in (*bundle['stages'].values(), bundle['faults']):
        for receipt in rows if isinstance(rows, list) else [rows]:
            receipt['run_sha256'] = run_sha
            seal(receipt)


def bind_native_reports(bundle):
    bundle['run']['native_report_sha256'] = {
        stage: record_digest(bundle['stages'][stage]['report']) for stage in NATIVE_REPORT_STAGES
    }
    bind_run(bundle)


def fixture(release='1.6', *, die_label='die'):
    die = dict(top_cell='converter_die', gds_sha256=digest(f'{die_label} geometry'),
               leaves_sha256=digest(f'{die_label} inventory'))
    matrix = [
        dict(point=['tt', 27, 'nominal', 1.8, 1.0, .55], expected=dict(code=3, done=True, done_cycle=3)),
        dict(point=['tt', 27, 'nominal', 1.8, 1.0, .95], expected=dict(code=15, done=True, done_cycle=15)),
        dict(point=['ss', 125, 'high_rc', 1.76, .98, .8577], expected=dict(code=13, done=True, done_cycle=13)),
        dict(point=['ff', -40, 'low_rc', 1.84, 1.02, .625], expected=dict(code=6, done=True, done_cycle=6)),
        dict(point=['ff', -40, 'nominal', 1.84, 1.02, .625], expected=dict(code=6, done=True, done_cycle=6)),
    ]
    rails = {'io': {'supply': 'VDDIO', 'return': 'VSSIO'}, 'core': {'supply': 'VDD', 'return': 'VSS'}}
    ports = {
        name: dict(domain=domain, **rails[domain])
        for name, domain in (('start_pad', 'io'), ('start_pin', 'core'), ('done_pin', 'core'), ('done_pad', 'io'),
                             ('input_pad', 'io'), ('analog_pin', 'core'))
    }
    wiring = dict(rails=rails, ports=ports, crossings={
        'start': dict(source='start_pad', destination='start_pin', shifter='io_to_core'),
        'done': dict(source='done_pin', destination='done_pad', shifter='core_to_io'),
    })
    operating = dict(output_load_pf=2, clock_period_ns=2.5, ramp_slope_v_ns=.02, ramp_v=[.5, .95], bias_ua=20)
    plan = dict(
        top_cell=die['top_cell'],
        matrix=matrix,
        faults=dict(broken_link='drc', crossed_pins='lvs_schematic', wrong_rc='pex',
                    held_done='extracted', changed_sample='replay'),
        wiring=wiring,
        operating=dict(output_load_pf=[1.5, 2.5], clock_period_ns=[2.5, 2.5], ramp_slope_v_ns=[.02, .02],
                       ramp_v=[.5, .95], bias_ua=[18, 25]),
        extraction_boundary='Top wires, routed controller and connected pad and comparator devices',
        replay_boundary='Core-side clock, reset, start and comparator traces',
        omissions=['Package capacitance and bond wires', 'Synchronizer metastability'],
    )
    installed = {
        'package_pins': {'comparator/ports.json': digest('installed pin order')},
        'views': {'comparator/physical.gds': digest('installed geometry'),
                  'comparator/layout.cdl': digest('installed circuit')},
    }
    files = dict(analog_sources=['analog/comparator.sch'], digital_sources=['digital/ramp.v'],
                 routed_views=['route/ramp.cdl'], model_sections=[f'model/io.lib#{c}' for c in ('tt', 'ss', 'ff')],
                 rc_sections=[f'rc/corners.toml#{rc}' for rc in ('nominal', 'high_rc', 'low_rc')],
                 io_ring_cells=['io/pad.gds'], shifter_cells=['io/shifter.cdl'],
                 test_matrix=['stimulus/matrix.json'], checks=['checks/replay.py'])
    inputs = {group: {entry: digest(entry) for entry in entries} for group, entries in files.items()}
    versions = {'klayout': '0.30', 'ngspice': '44.2', 'yosys': '0.59', 'netgen': '1.5'}
    lock = dict(sha256=digest('pinned lock bytes'), versions=versions)
    live = dict(release=release, installed=installed, inputs=inputs, tool_lock=lock, plan=plan)

    run = dict(
        release=release, run_id=f'{die_label}-test', started_ns=100, finished_ns=200, die=die,
        lvs_references=dict(schematic=digest('independent schematic'), cdl=digest('assembly CDL')),
        schematic_sha256=digest('schematic circuit'),
    )

    def receipt(stage, **observations):
        tool = {'schematic': 'ngspice', 'extracted': 'ngspice', 'replay': 'yosys'}.get(stage, 'klayout')
        return dict(
            stage=stage, recorded_ns=120, die=dict(die), tool_lock_sha256=lock['sha256'],
            tool_versions={tool: versions[tool]}, exit_code=0,
            report=dict(top_cell=die['top_cell'], payload=f'Native {stage} report', **deepcopy(observations)),
        )

    decks = {tuple(entry['point'][:3]): digest(f"{die_label} deck {entry['point'][:3]}") for entry in matrix}
    stages = dict(
        drc=receipt('drc', passed=True, violations=0, density_warnings=7),
        lvs_schematic=receipt('lvs_schematic', passed=True, matched=True,
                              reference_sha256=run['lvs_references']['schematic']),
        lvs_cdl=receipt('lvs_cdl', passed=True, matched=True, reference_sha256=run['lvs_references']['cdl']),
        pex=receipt('pex', passed=True, decks=[dict(pvt_rc=list(key), sha256=sha) for key, sha in decks.items()],
                    extraction_boundary=plan['extraction_boundary']),
        schematic=[], extracted=[], replay=[],
    )
    for stage in NATIVE_REPORT_STAGES:
        stages[stage]['report'].update(die)
    results = []
    for i, case in enumerate(matrix):
        point, expected = case['point'], case['expected']
        for stage, circuit in (('schematic', run['schematic_sha256']), ('extracted', decks[tuple(point[:3])])):
            stages[stage].append(receipt(stage, point=point, passed=True, outcome=expected, operating=operating,
                                         circuit_sha256=circuit, waveform_sha256=digest(f'{stage} waveform {i}')))
        stages['replay'].append(receipt('replay', point=point, passed=True, outcome=expected,
                                        replay_boundary=plan['replay_boundary'],
                                        source_waveform_sha256=digest(f'extracted waveform {i}')))
        results.append(dict(point=list(point), schematic=dict(expected), extracted=dict(expected),
                            replay=dict(expected)))
    faults = [receipt(stage, name=name, detected=True) for name, stage in plan['faults'].items()]
    limits = dict(
        nominal_io_v=1.8, nominal_core_v=1.0, io_v=[1.76, 1.84], core_v=[.98, 1.02], input_v=[.55, .95],
        corners=['tt', 'ss', 'ff'], temperatures_c=[27, 125, -40], rc_sections=['nominal', 'high_rc', 'low_rc'],
        operating=dict(output_load_pf=[2, 2], clock_period_ns=[2.5, 2.5], ramp_slope_v_ns=[.02, .02],
                       ramp_v=[.5, .95], bias_ua=[20, 20]),
        extraction_boundary=plan['extraction_boundary'], replay_boundaries=[plan['replay_boundary']],
        results=results, density_warnings=7, omissions=list(plan['omissions']),
        scope=[
            'Predictive only, with no silicon, manufacturing or sign-off validation.',
            'The recorded extraction boundary limits coverage of substrate coupling and isolation.',
            'The IO models provide no ESD, latch-up or bonding qualification.',
        ],
    )
    guide = dict(release=release, steps=['select', 'build', 'assemble', 'check', 'extract', 'simulate', 'inspect'],
                 wiring=deepcopy(wiring))
    bundle = dict(schema_version=1, live=live, run=run, stages=stages, faults=faults, limits=limits, guide=guide)
    bind_native_reports(bundle)
    return bundle


def electrical_failure(bundle):
    row = bundle['stages']['replay'][0]
    row['report']['passed'] = False
    seal(row)


class SingleDieExitTests(unittest.TestCase):
    def assert_status(self, expected, bundle, message=None):
        verdict = verify(bundle)
        self.assertIs(type(verdict.status), int)
        self.assertEqual(verdict.status, expected, verdict.issues)
        if message is not None:
            self.assertIn(message, ' '.join(verdict.issues))
        return verdict

    def assert_refused(self, change, message=None, *, exact=False):
        for with_failure in (False, True):
            with self.subTest(with_replay_failure=with_failure):
                bundle = fixture()
                if with_failure:
                    electrical_failure(bundle)
                change(bundle)
                verdict = self.assert_status(2, bundle, message)
                if exact:
                    self.assertEqual(verdict.issues, (message,))

    def assert_fields_refused(self, cases):
        for path, value, issue in cases:
            self.assert_updated_fields_refused((path,), value, issue)

    def assert_updated_fields_refused(self, paths, value, issue):
        with self.subTest(paths=paths, value=value):
            def change(bundle):
                for path in paths:
                    record = bundle
                    for key in path[:-1]:
                        record = record[key]
                    record[path[-1]] = value
                bind_native_reports(bundle)

            self.assert_refused(change, issue, exact=True)

    def test_full_bundle_in_both_releases_and_serializations(self):
        for release in ('1.6', '1.7'):
            bundle = fixture(release)
            raw = json.dumps(bundle)
            for data in (bundle, ExitBundle(**bundle), raw, raw.encode()):
                with self.subTest(release=release, input_type=type(data)):
                    self.assertEqual(verify(data), ExitVerdict(0))

    def test_pass_is_restored_after_mutations(self):
        bundle = fixture()
        self.assert_status(0, bundle)
        stage = bundle['stages']['extracted'][0]
        pristine = deepcopy(stage)
        stage['report']['passed'] = False
        seal(stage)
        self.assert_status(1, bundle)
        stage['die']['gds_sha256'] = digest('foreign die')
        seal(stage)
        self.assert_status(2, bundle)
        stage.update(pristine)
        self.assert_status(0, bundle)

    def test_foreign_lvs_die_same_top(self):
        for stage in ('lvs_schematic', 'lvs_cdl'):
            with self.subTest(stage=stage):
                def change(bundle):
                    receipt = bundle['stages'][stage]
                    receipt['die'].update(gds_sha256=digest('other geometry'), leaves_sha256=digest('other leaves'))
                    seal(receipt)

                self.assert_refused(change, 'foreign die')

    def test_foreign_lvs_reference_same_die(self):
        def change(bundle):
            receipt = bundle['stages']['lvs_cdl']
            receipt['report']['reference_sha256'] = bundle['run']['lvs_references']['schematic']
            bind_native_reports(bundle)

        self.assert_refused(change, 'foreign LVS reference')

    def test_foreign_pex_die_same_top(self):
        def change(bundle):
            receipt = bundle['stages']['pex']
            receipt['die']['gds_sha256'] = digest('a second die called converter_die')
            seal(receipt)

        self.assert_refused(change, 'foreign die')

    def test_foreign_native_report_with_recipient_run_and_status(self):
        donor = fixture(die_label='donor die')
        self.assert_status(0, donor)
        for stage in NATIVE_REPORT_STAGES:
            with self.subTest(stage=stage):
                def change(bundle):
                    run, status = deepcopy((bundle['run'], bundle['status']))
                    receipt = bundle['stages'][stage]
                    report = deepcopy(donor['stages'][stage]['report'])
                    self.assertEqual(report['top_cell'], receipt['die']['top_cell'])
                    self.assertNotEqual(report['gds_sha256'], receipt['die']['gds_sha256'])
                    self.assertNotEqual(report['leaves_sha256'], receipt['die']['leaves_sha256'])
                    receipt['report'] = report
                    seal(receipt)
                    if stage == 'pex':
                        decks = {tuple(row['pvt_rc']): row['sha256'] for row in report['decks']}
                        for extracted in bundle['stages']['extracted']:
                            case = extracted['report']
                            deck = decks[tuple(case['point'][:3])]
                            self.assertNotEqual(case['circuit_sha256'], deck)
                            case['circuit_sha256'] = deck
                            seal(extracted)
                    self.assertEqual((bundle['run'], bundle['status']), (run, status))

                self.assert_refused(change, f'{stage}: native report digest mismatch', exact=True)

    def test_bound_native_report_must_name_run_gds_and_leaves(self):
        for stage in NATIVE_REPORT_STAGES:
            for field in ('gds_sha256', 'leaves_sha256'):
                with self.subTest(stage=stage, field=field):
                    def change(bundle):
                        bundle['stages'][stage]['report'][field] = digest(f'foreign {field}')
                        bind_native_reports(bundle)

                    self.assert_refused(change, f'{stage}: foreign report GDS or leaf inventory', exact=True)

    def test_foreign_leaf_inventory_same_gds(self):
        def change(bundle):
            receipt = bundle['stages']['replay'][-1]
            receipt['die']['leaves_sha256'] = digest('second leaf inventory')
            seal(receipt)

        self.assert_refused(change, 'leaf inventory')

    def test_run_cannot_select_a_different_top_than_the_plan(self):
        self.assert_refused(lambda bundle: bundle['run']['die'].update(top_cell='other_converter'), 'wrong run top')

    def test_foreign_rc_deck_and_replay_waveform(self):
        for stage, field in (('schematic', 'circuit_sha256'), ('extracted', 'circuit_sha256'),
                             ('replay', 'source_waveform_sha256')):
            with self.subTest(stage=stage):
                def change(bundle):
                    receipt = bundle['stages'][stage][-1]
                    receipt['report'][field] = digest('foreign artifact for the same cell')
                    seal(receipt)

                self.assert_refused(change, 'foreign')

    def test_missing_duplicate_and_foreign_extraction_points(self):
        for action in ('missing', 'duplicate', 'foreign'):
            with self.subTest(action=action):
                def change(bundle):
                    receipt = bundle['stages']['pex']
                    decks = receipt['report']['decks']
                    if action == 'missing':
                        decks.pop()
                    elif action == 'duplicate':
                        decks.append(deepcopy(decks[0]))
                    else:
                        decks[-1]['pvt_rc'][1] = -41
                    bind_native_reports(bundle)

                self.assert_refused(change, 'extraction point')

    def test_extraction_deck_must_match_temperature_even_with_same_rc_section(self):
        def change(bundle):
            cases = bundle['stages']['extracted']
            self.assertEqual(cases[-1]['report']['point'][2], cases[0]['report']['point'][2])
            cases[-1]['report']['circuit_sha256'] = cases[0]['report']['circuit_sha256']
            seal(cases[-1])

        self.assert_refused(change, 'foreign schematic circuit or RC deck')

    def test_missing_case_in_each_matrix_stage(self):
        for stage in ('schematic', 'extracted', 'replay'):
            with self.subTest(stage=stage):
                self.assert_refused(lambda bundle: bundle['stages'][stage].pop(), 'missing matrix point')

    def test_duplicate_case(self):
        def change(bundle):
            cases = bundle['stages']['extracted']
            cases.append(deepcopy(cases[0]))

        self.assert_refused(change, 'duplicate matrix point')

    def test_unapproved_tuple_with_same_number_of_cases(self):
        def change(bundle):
            case = bundle['stages']['replay'][-1]
            case['report']['point'][1] = -41
            seal(case)

        self.assert_refused(change, 'foreign or duplicate matrix point')

    def test_duplicate_point_in_live_plan(self):
        def change(bundle):
            matrix = bundle['live']['plan']['matrix']
            matrix.append(deepcopy(matrix[0]))

        self.assert_refused(change, 'duplicate approved matrix point')

    def test_invalid_approved_matrix_and_control_stage(self):
        matrix = ('live', 'plan', 'matrix')
        off_nominal = [row for row in fixture()['live']['plan']['matrix'] if row['point'][3:5] != [1.8, 1.0]]
        voltages = 'live.plan: invalid matrix voltages'
        outcome = 'live.plan: expected an approved code and completion cycle'
        self.assert_fields_refused((
            (matrix + (0, 'point', 3), 0, voltages),
            (matrix + (0, 'point', 4), 0, voltages),
            (matrix + (0, 'point', 5), -.01, voltages),
            (matrix + (0, 'expected', 'code'), -1, outcome),
            (matrix + (0, 'expected', 'code'), 16, outcome),
            (matrix + (0, 'expected', 'code'), None, outcome),
            (matrix + (0, 'expected', 'done'), False, outcome),
            (matrix + (0, 'expected', 'done_cycle'), -1, outcome),
            (matrix + (0, 'expected', 'done_cycle'), None, outcome),
            (matrix, off_nominal, 'live.plan: nominal supply pair missing'),
            (('live', 'plan', 'faults', 'broken_link'), 'assemble', 'live.plan: invalid control stage'),
        ))

    def test_invalid_approved_supply_and_return_rails(self):
        cases = (('supply', 'VDD'), ('supply', 'VdD'), ('supply', 'VDD '),
                 ('return', 'VS\tSIO'), ('return', 'vddio'), ('return', 'vdd'))
        for field, name in cases:
            with self.subTest(field=field, name=name):
                def change(bundle):
                    wiring = bundle['live']['plan']['wiring']
                    wiring['rails']['io'][field] = name
                    for port in wiring['ports'].values():
                        if port['domain'] == 'io':
                            port[field] = name
                    bundle['guide']['wiring'] = deepcopy(wiring)
                    bind_run(bundle)

                self.assert_refused(change, 'live.plan: invalid supply and return rails', exact=True)

    def test_invalid_approved_port_rails_and_crossings(self):
        wiring = ('live', 'plan', 'wiring')
        port = wiring + ('ports', 'start_pad')
        crossing = wiring + ('crossings', 'start')
        port_issue = 'live.plan: invalid approved port rail mapping'
        crossing_issue = 'live.plan: invalid approved level-shifter crossing'
        self.assert_fields_refused((
            (port + ('domain',), 'unknown', port_issue),
            (port + ('supply',), 'VDD', port_issue),
            (port + ('return',), 'VSS', port_issue),
            (crossing + ('source',), 'unknown', crossing_issue),
            (crossing + ('destination',), 'unknown', crossing_issue),
            (crossing + ('destination',), 'input_pad', crossing_issue),
            (crossing + ('shifter',), '', 'live.plan: expected nonempty text'),
        ))

    def test_incomplete_fault_coverage(self):
        self.assert_refused(lambda bundle: bundle['faults'].pop(), 'missing named control')

    def test_extra_and_duplicate_fault_names(self):
        for name in ('held_done', 'unapproved_control'):
            with self.subTest(name=name):
                def change(bundle):
                    fault = deepcopy(bundle['faults'][-2])
                    fault['report']['name'] = name
                    bundle['faults'].append(seal(fault))

                self.assert_refused(change, 'foreign or duplicate fault name')

    def test_undetected_named_fault_is_a_design_failure(self):
        bundle = fixture()
        fault = bundle['faults'][-1]
        fault['report']['detected'] = False
        seal(fault)
        self.assert_status(1, bundle, 'planned fault escaped detection')

    def test_post_run_install_mutations(self):
        for group in ('package_pins', 'views'):
            with self.subTest(group=group):
                def change(bundle):
                    entries = bundle['live']['installed'][group]
                    entries[next(iter(entries))] = digest('modified installed file')

                self.assert_refused(change, 'installed manifest digest mismatch')

    def test_post_run_missing_or_extra_installed_path(self):
        self.assert_refused(lambda bundle: bundle['live']['installed']['views'].pop('comparator/layout.cdl'))
        self.assert_refused(lambda bundle: bundle['live']['installed']['views'].update({'extra.gds': digest('extra')}))

    def test_installed_groups_must_agree_on_repeated_path_digest(self):
        path = 'comparator/ports.json'
        bundle = fixture()
        installed = bundle['live']['installed']
        installed['views'][path] = installed['package_pins'][path]
        bind_run(bundle)
        self.assert_status(0, bundle)

        def change(bundle):
            bundle['live']['installed']['views'][path] = digest('conflicting pin order')
            bind_run(bundle)

        self.assert_refused(change, f'live.installed: conflicting digests for {path}', exact=True)

    def test_all_earlier_releases_refuse_inheritance(self):
        for release in ('1.2', '1.3', '1.4', '1.5'):
            with self.subTest(release=release):
                self.assert_status(2, fixture(release), 'release must be 1.6 or 1.7')
                self.assert_refused(lambda bundle: bundle['live'].update(release=release), 'release must be')

    def test_supported_release_cannot_reuse_other_release_run_status_or_receipt(self):
        other = fixture('1.7')
        for field in ('run', 'status'):
            with self.subTest(field=field):
                self.assert_refused(lambda bundle: bundle.update({field: other[field]}))
        self.assert_refused(lambda bundle: bundle['stages'].update(drc=other['stages']['drc']), 'run identity')
        self.assert_refused(lambda bundle: bundle['faults'].__setitem__(0, other['faults'][0]), 'run identity')

    def test_changed_bound_inputs_and_frozen_plan(self):
        for group in fixture()['live']['inputs']:
            with self.subTest(group=group):
                def change(bundle):
                    records = bundle['live']['inputs'][group]
                    records[next(iter(records))] = digest('modified input')

                self.assert_refused(change, 'bound inputs digest mismatch')
        self.assert_refused(lambda bundle: bundle['live']['tool_lock'].update(sha256=digest('another lock')),
                            'bound inputs digest mismatch')
        self.assert_refused(lambda bundle: bundle['live']['plan']['matrix'].pop(), 'bound inputs digest mismatch')

    def test_stale_status_companion_and_install_bindings(self):
        for field in ('inputs_sha256', 'installed_sha256', 'run_sha256', 'release'):
            with self.subTest(field=field):
                self.assert_refused(lambda bundle: bundle['status'].update({field: digest('stale status binding')}))

    def test_missing_required_tool_pins(self):
        for tool in ('klayout', 'ngspice', 'yosys'):
            with self.subTest(tool=tool):
                def change(bundle):
                    del bundle['live']['tool_lock']['versions'][tool]
                    bind_run(bundle)

                self.assert_refused(change, 'live.tool_lock: required native tool pins missing', exact=True)

    def test_invalid_run_header(self):
        self.assert_fields_refused((
            (('run', 'started_ns'), 0, 'run: invalid run interval'),
            (('run', 'finished_ns'), 99, 'run: invalid run interval'),
            (('run', 'release'), '1.7', 'run.release: selected release mismatch'),
        ))

    def test_wrong_stage_lock_and_versions(self):
        for field, value in (('tool_lock_sha256', digest('old lock')),
                             ('tool_versions', {'ngspice': '43'}),
                             ('tool_versions', {'klayout': '0.30'}),
                             ('tool_versions', {'ngspice': '44.2', 'foreign': '1'})):
            with self.subTest(field=field, value=value):
                def change(bundle):
                    receipt = bundle['stages']['extracted'][0]
                    receipt[field] = value
                    seal(receipt)

                self.assert_refused(change, 'tool')

    def test_receipt_from_wrong_run_stage_or_timestamp(self):
        for field, value in (('run_sha256', digest('old run')), ('stage', 'replay'), ('recorded_ns', 99),
                             ('recorded_ns', 201), ('recorded_ns', True)):
            with self.subTest(field=field, value=value):
                def change(bundle):
                    receipt = bundle['stages']['extracted'][0]
                    receipt[field] = value
                    seal(receipt)

                self.assert_refused(change)

    def test_native_payload_is_covered_by_receipt_digest(self):
        self.assert_refused(lambda bundle: bundle['stages']['drc']['report'].update(payload='altered report'),
                            'receipt digest mismatch')

    def test_clean_native_exit_with_failure_at_every_stage(self):
        for stage in fixture()['stages']:
            with self.subTest(stage=stage):
                bundle = fixture()
                row = bundle['stages'][stage]
                receipt = row[0] if type(row) is list else row
                receipt['report']['passed'] = False
                bind_native_reports(bundle)
                self.assert_status(1, bundle, stage)

    def test_drc_markers_and_explicit_lvs_mismatch(self):
        for stage, field, value in (('drc', 'violations', 1), ('lvs_schematic', 'matched', False),
                                    ('lvs_cdl', 'matched', False)):
            with self.subTest(stage=stage):
                bundle = fixture()
                receipt = bundle['stages'][stage]
                receipt['report'][field] = value
                bind_native_reports(bundle)
                self.assert_status(1, bundle, stage)

    def test_negative_marker_counts_and_unknown_schema_version(self):
        drc = ('stages', 'drc', 'report')
        self.assert_fields_refused((
            (drc + ('violations',), -1, 'drc: negative marker count'),
            (drc + ('density_warnings',), -1, 'drc: negative marker count'),
            (('limits', 'density_warnings'), -1, 'limits.density_warnings: negative marker count'),
            (('schema_version',), 2, 'bundle: unknown schema version'),
        ))

    def test_code_done_and_cycle_checked_independently_of_publication(self):
        for field, value in (('code', 15), ('done', False), ('done_cycle', 9)):
            with self.subTest(field=field):
                bundle = fixture()
                receipt = bundle['stages']['extracted'][0]
                receipt['report']['outcome'][field] = value
                bundle['limits']['results'][0]['extracted'][field] = value
                seal(receipt)
                self.assertEqual(len(self.assert_status(1, bundle, 'extracted').issues), 1)

    def test_failed_process_empty_payload_and_wrong_top(self):
        for field, value in (('exit_code', 1), ('exit_code', -9), ('exit_code', False),
                             ('payload', ''), ('payload', '  \n'), ('top_cell', 'wrong_top')):
            with self.subTest(field=field, value=value):
                def change(bundle):
                    receipt = bundle['stages']['lvs_cdl']
                    record = receipt if field == 'exit_code' else receipt['report']
                    record[field] = value
                    seal(receipt)

                self.assert_refused(change)

    def test_invalid_fault_receipt_preempts_electrical_failure(self):
        def change(bundle):
            fault = bundle['faults'][0]
            fault['exit_code'] = 2
            seal(fault)

        self.assert_refused(change, 'native tool did not exit cleanly')

    def test_guide_workflow_order_release_ports_and_crossings(self):
        for field in ('release', 'steps', 'pad', 'pin', 'crossing', 'missing_port'):
            with self.subTest(field=field):
                bundle = fixture()
                guide = bundle['guide']
                if field == 'release':
                    guide['release'] = '1.7'
                elif field == 'steps':
                    guide['steps'][3:5] = ['extract', 'check']
                elif field == 'pad':
                    guide['wiring']['ports']['start_pad']['supply'] = 'VDD'
                elif field == 'pin':
                    guide['wiring']['ports']['done_pin']['domain'] = 'io'
                elif field == 'crossing':
                    guide['wiring']['crossings']['done']['source'] = 'start_pad'
                else:
                    del guide['wiring']['ports']['input_pad']
                self.assert_status(1, bundle, 'guide')

    def test_malformed_guide_preempts_electrical_failure(self):
        self.assert_refused(lambda bundle: bundle['guide']['wiring']['ports']['start_pad'].update(domain=True), 'guide')

    def test_guide_only_rail_difference_is_a_claim_failure(self):
        issue = 'guide: rail, port or level-shifter mapping differs from the approved plan'
        for name in ('VdD', 'VDD '):
            with self.subTest(name=name):
                bundle = fixture()
                bundle['guide']['wiring']['rails']['io']['supply'] = name
                self.assertEqual(verify(bundle), ExitVerdict(1, (issue,)))

    def test_missing_containers_and_malformed_receipt_types(self):
        self.assert_refused(lambda bundle: bundle.pop('status'), 'bundle')
        self.assert_refused(lambda bundle: bundle['stages'].pop('lvs_cdl'), 'stages')
        self.assert_refused(lambda bundle: bundle['stages'].update(replay={}), 'expected an array')
        self.assert_refused(lambda bundle: bundle['stages']['lvs_cdl'].update(report=[]), 'expected fields')

        def wrong_pass_type(bundle):
            row = bundle['stages']['replay'][-1]
            row['report']['passed'] = 1
            seal(row)

        self.assert_refused(wrong_pass_type, 'expected a boolean')

    def test_malformed_evidence_guards(self):
        live = fixture()['live']
        views = ('live', 'installed', 'views')
        cdl = 'comparator/layout.cdl'
        renamed_views = dict(live['installed']['views'])
        renamed_views['comparator/../outside.cdl'] = renamed_views.pop(cdl)
        ramp = ('stages', 'extracted', 0, 'report', 'operating', 'ramp_v')
        pvt_rc = ('stages', 'pex', 'report', 'decks', 0, 'pvt_rc')

        # Keep the altered point consistent across the plan, receipts and limits.
        matrix_points = (
            ('live', 'plan', 'matrix', -1, 'point'),
            *(('stages', stage, -1, 'report', 'point') for stage in ('schematic', 'extracted', 'replay')),
            ('limits', 'results', -1, 'point'),
        )
        long_point = [*live['plan']['matrix'][-1]['point'], 0]
        range_length_issue = 'extracted[0].ramp_v: expected a two-endpoint range'
        cases = (
            ((views + (cdl,),), 'abc', 'live.installed.views: expected a SHA-256 digest'),
            ((ramp,), [.95, .5], 'extracted[0].ramp_v: range endpoints out of order'),
            ((ramp,), [.5], range_length_issue),
            ((ramp,), [.5, .7, .95], range_length_issue),
            ((views,), renamed_views, 'live.installed.views: invalid artifact name'),
            ((pvt_rc,), ['tt', 27, 'nominal', 'extra'], 'pex.decks: expected a corner, temperature and RC section'),
            (matrix_points, long_point, 'live.plan: expected a six-field matrix point'),
        )
        for paths, value, issue in cases:
            self.assert_updated_fields_refused(paths, value, issue)

    def test_limits_claim_fields_match_checked_values(self):
        changes = {
            'nominal_io_v': 1.0, 'nominal_core_v': 1.8, 'io_v': [1.8, 1.84], 'core_v': [.98, 1.0],
            'input_v': [.54, .95], 'corners': ['tt'], 'temperatures_c': [27], 'rc_sections': ['nominal'],
            'extraction_boundary': 'Top only', 'replay_boundaries': ['Pad-side signals'],
            'density_warnings': 0, 'omissions': [], 'results': [],
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                bundle = fixture()
                bundle['limits'][field] = value
                self.assert_status(1, bundle, f'limits.{field}')

    def test_limits_operating_and_code_done_claims(self):
        for field in ('output_load_pf', 'clock_period_ns', 'ramp_slope_v_ns', 'ramp_v', 'bias_ua'):
            with self.subTest(field=field):
                bundle = fixture()
                bundle['limits']['operating'][field] = [0, 100]
                self.assert_status(1, bundle, 'limits.operating')
        for field, value in (('code', 4), ('done', False), ('done_cycle', 4)):
            with self.subTest(field=field):
                bundle = fixture()
                bundle['limits']['results'][0]['replay'][field] = value
                self.assert_status(1, bundle, 'limits.results')

    def test_all_scope_statements_required(self):
        for index in range(3):
            with self.subTest(index=index):
                bundle = fixture()
                bundle['limits']['scope'].pop(index)
                self.assert_status(1, bundle, 'limits.scope')

    def test_measured_boundaries_and_operating_range_must_obey_plan(self):
        bundle = fixture()
        bundle['stages']['pex']['report']['extraction_boundary'] = 'Top only'
        bundle['limits']['extraction_boundary'] = 'Top only'
        bind_native_reports(bundle)
        self.assertEqual(verify(bundle), ExitVerdict(1, ('pex: extraction boundary differs from the approved plan',)))

        bundle = fixture()
        receipt = bundle['stages']['replay'][0]
        receipt['report']['replay_boundary'] = 'Pad-side signals'
        bundle['limits']['replay_boundaries'].append('Pad-side signals')
        seal(receipt)
        point = tuple(receipt['report']['point'])
        issue = f'replay {point}: replay boundary differs from the approved plan'
        self.assertEqual(verify(bundle), ExitVerdict(1, (issue,)))

        bundle = fixture()
        receipt = bundle['stages']['extracted'][0]
        receipt['report']['operating']['output_load_pf'] = 90
        seal(receipt)
        self.assert_status(1, bundle, 'outside the approved plan')

    def test_verdict_does_not_depend_on_receipt_or_limits_row_order(self):
        bundle = fixture()
        electrical_failure(bundle)
        expected = verify(bundle)
        self.assertEqual(expected.status, 1)
        for stage in ('schematic', 'extracted', 'replay'):
            bundle['stages'][stage].reverse()
        bundle['limits']['results'].reverse()
        bundle['faults'].reverse()
        self.assertEqual(verify(bundle), expected)
        self.assertEqual(verify(json.dumps(bundle, sort_keys=True)), expected)

    def test_object_boundary_controls_preempt_electrical_failure(self):
        deep = {}
        for _ in range(12_100):
            deep = {'nested': deep}
        cycle = []
        cycle.append(cycle)
        cases = (
            ('uninitialized bundle', object.__new__(ExitBundle)),
            ('uninitialized verdict', object.__new__(ExitVerdict)),
            ('nan', float('nan')), ('positive infinity', float('inf')), ('negative infinity', -float('inf')),
            ('oversized integer', 10**4400), ('deep dictionary', deep), ('cyclic list', cycle),
            ('bad UTF-8', b'\xff'), ('unpaired surrogate', '\ud800'), ('non-string key', {1: 'value'}),
        )
        for label, value in cases:
            with self.subTest(label=label):
                self.assert_refused(lambda bundle: bundle['limits'].update(density_warnings=value))
        self.assert_status(2, object.__new__(ExitBundle))

    def test_malformed_json_preempts_electrical_failure(self):
        bundle = fixture()
        electrical_failure(bundle)
        serialized = json.dumps(bundle)
        self.assert_status(1, serialized)
        cases = (
            ('duplicate key', serialized.replace('"schema_version":', '"schema_version": 1, "schema_version":', 1)),
            ('nan', serialized.replace('"density_warnings": 7', '"density_warnings": NaN')),
            ('infinity', serialized.replace('"density_warnings": 7', '"density_warnings": 1e400')),
            ('oversized integer', serialized[:-1] + ', "oversized": ' + '9' * 4401 + '}'),
            ('deep JSON', serialized[:-1] + ', "deep": ' + '[' * 12_100 + '0' + ']' * 12_100 + '}'),
            ('bad UTF-8', serialized.encode().replace(b'Native drc report', b'Native \xff report')),
        )
        for label, malformed in cases:
            with self.subTest(label=label):
                self.assert_status(2, malformed)
