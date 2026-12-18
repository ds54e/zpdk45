# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify saved SRAM and A2 evidence through the receipt commands."""
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.test_v30_sram_reduction_equivalence import RecordingSimulator, comparison, fixture, stamps, timing_evidence
from tools import sram_reduction_equivalence as harness


class ReceiptSchemaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        members, corners = list(harness.A2_MEMBERS), ['tt']
        self.case = harness.sweep.Case('read', 'tt')
        self.inventory = {'read-tt': [self.case]}
        self.case_id = harness.sweep.case_path(Path(), self.case).stem
        self.enterContext(patch.object(harness.sweep, 'inventory', return_value=self.inventory))
        probes = [harness.Probe(member, 'tt', 0, 0, 0) for member in members]
        self.enterContext(patch.object(harness, 'inventory_report',
                                       return_value=[('calibration', probe) for probe in probes]))
        tool = harness.tool_identity(RecordingSimulator())
        payload = dict(schema=3, sffs_matrix=False, band_policy=harness.BAND_POLICY, members=members,
                       corners=corners, ran_controls=False, tool=tool, inputs={}, slices={}, stamps=[],
                       slice_control=None, comparisons={'calibration': []}, a2={})
        for probe in probes:
            member = probe.member
            bundle = fixture(member)
            row = comparison(probe)
            payload['comparisons']['calibration'].append(row)
            circuit = row['trials'][0]['flat']['circuit_sha256']
            payload['inputs'][member] = {
                name: circuit for name in ('loaded.spice', 'port-nodes.json', 'loads.json', 'core.gds', 'core.cdl')
            } | {'contract': bundle.contract.sha256}
            payload['slices'][member] = dict(digests=[circuit] * bundle.bits, isomorphic=True)
            for q in (0, 1):
                table = stamps(bundle, states=(q,), model_sha256=tool['models'][harness.MODELS['tt']])
                payload['stamps'].append(dict(member=member, values=list(map(asdict, table.values()))))
            evidence = timing_evidence(bundle.contract, 100.) | {'energy_fj': dict(write=100., read=200.)}
            metrics = harness.a2_metrics(bundle.contract, self.case, evidence)
            access = dict(case_id=self.case_id, flat=metrics.copy(), reduced=metrics.copy(),
                          trials=[dict(offset_ps=None, flat=True, reduced=True)])
            payload['a2'][member] = dict(freeze_sha256='3'*64, collection_sha256='4'*64, loaded_spice_sha256=circuit,
                                         cases=1, shard_sha256={'read-tt': '5'*64}, audit_fraction=.05,
                                         comparisons=[access])
        payload['summary'] = harness.summarize(payload)
        self.payload = payload

    def verify_saved(self, payload):
        receipt = self.root/harness.RECEIPT
        receipt.write_bytes(harness.seal(payload))
        return harness.verify(receipt)

    def test_complete_receipt_passes(self):
        self.assertEqual(self.verify_saved(self.payload), 0)

    def test_summaries_and_controls_fail_without_comparisons(self):
        self.assertEqual(harness.a2_summary({})['status'], 1)
        report = deepcopy(self.payload['a2'])
        for data in report.values():
            data['comparisons'] = []
            self.assertEqual(harness.a2_summary(report)['status'], 1)
        self.assertEqual(harness.aggregate([])['status'], 1)
        for control in ('coupling', harness.UNRETAINED_CONTROL, harness.SKEW_CONTROL):
            with self.subTest(control=control):
                self.assertFalse(harness.control_detected(control, []))

    def test_single_bit_receipt_is_rejected(self):
        legacy = deepcopy(self.payload)
        legacy['schema'] = 2
        for row in legacy['comparisons']['calibration']:
            del row['retained_rows']
            for side in ('flat', 'reduced'):
                for stage in row['trials'][0][side]['readbacks'].values():
                    stage['bit'] = stage.pop('word') & 1
                    if stage['read'] is not None:
                        stage['read'] &= 1
        with self.assertRaisesRegex(ValueError, 'Unknown receipt schema'):
            self.verify_saved(legacy)
        legacy['schema'] = 3
        with self.assertRaisesRegex(ValueError, 'comparison: unexpected fields'):
            self.verify_saved(legacy)
        for row in legacy['comparisons']['calibration']:
            row['retained_rows'] = [0, 1, 7]
        with self.assertRaisesRegex(ValueError, 'readback: unexpected fields'):
            self.verify_saved(legacy)

    def test_current_receipt_requires_all_rows_and_all_output_bits(self):
        row = self.payload['comparisons']['calibration'][-1]
        row['retained_rows'].remove(1)
        with self.assertRaisesRegex(ValueError, 'Invalid retained row evidence'):
            self.verify_saved(self.payload)
        row['retained_rows'].insert(1, 1)
        row['trials'][0]['reduced']['readbacks']['5']['read'] ^= 2
        with self.assertRaisesRegex(ValueError, 'passes despite a failed readback'):
            self.verify_saved(self.payload)

    def test_a2_receipt_requires_both_phases_even_with_a_recomputed_summary(self):
        for sides in (('flat',), ('reduced',), ('flat', 'reduced')):
            for phase in ('write', 'read'):
                with self.subTest(sides=sides, phase=phase):
                    payload = deepcopy(self.payload)
                    row, = payload['a2']['8x4']['comparisons']
                    for side in sides:
                        del row[side][f'{phase}_energy_fj']
                    payload['summary'] = harness.summarize(payload)
                    self.assertEqual(payload['summary']['status'], int(len(sides) == 1))
                    with self.assertRaisesRegex(ValueError, 'missing or invalid A2 phase energy'):
                        self.verify_saved(payload)

    def test_a2_metric_keys_by_case_kind_and_trial_side(self):
        member = '8x4'
        contract = harness.resolve_member(harness.MEMBERS[member])
        case = harness.sweep.Case
        timing = {f'{metric}_ps/{pin}': 40. for pin in contract.port_bits['DOUT'] for metric in ('delay', 'slew')}
        neighbor = {f'{key}/neighbor': value for key, value in timing.items()}
        energy = dict.fromkeys(harness.ACTIVE_ENERGY_METRICS, 10.)
        read = timing | energy
        standby = {'standby_energy_fj': 1.}
        capacitance = {'input_edge_energy_fj': 1.}
        fixtures = [
            (self.case, None, read, [{}, energy, read | standby]),
            (case('read', 'tt', load_ff=harness.sweep.max_load_ff(contract) + 1), None,
             read | neighbor, [{}, timing, read | neighbor | standby]),
            (case('standby', 'tt'), None, standby, [{}, capacitance, standby | capacitance]),
            (case('capacitance', 'tt', pin='CLK'), None, capacitance, [{}, standby, capacitance | standby]),
            (case('replay', 'tt', pin='read', mode='on-grid'), None, timing, [{}, neighbor, timing | energy]),
            (case('replay', 'tt', pin='setup-pass', mode='on-grid'), 10., {}, [timing]),
        ]
        cases = [probe for probe, _, _, _ in fixtures]
        rows = [dict(case_id=harness.sweep.case_path(Path(), probe).stem, flat=metrics.copy(),
                     reduced=metrics.copy(), trials=[dict(offset_ps=offset, flat=True, reduced=True)])
                for probe, offset, metrics, _ in fixtures]
        for kind, pin in (('setup', 'CLK'), ('hold', 'CLK'), ('clock', 'minimum_period')):
            constraint = case(kind, 'tt', pin=pin, mode='write/write' if kind == 'clock' else 'write')
            cases.append(constraint)
            low, high = harness.sweep.search_range(constraint)
            crossing = (low + high) / 2
            predicate = lambda at: at >= crossing
            saved = harness.bisect_constraint(predicate, low, high)
            rows.append(harness.constraint_comparison(harness.sweep.case_path(Path(), constraint).stem,
                                                      constraint, saved, predicate, .05))

        self.inventory['read-tt'] = cases
        source = self.payload['a2'][member]
        sealed = {member: {key: source[key] for key in harness.A2_METADATA_FIELDS.split()} | {'cases': len(cases)}}
        jobs = harness.shard_jobs({member: self.inventory}, ['tt'], 1, sealed)
        plan = dict(schema=1, members=[member], corners=['tt'], tool=self.payload['tool'],
                    inputs={member: self.payload['inputs'][member]}, sealed=sealed, shards_per_job=1,
                    audit_fraction=.05, jobs=jobs)
        document = harness.sealed_document('plan', plan)

        def verify(comparisons):
            report = {member: dict(sealed[member], audit_fraction=.05, comparisons=comparisons)}
            hashes = {job_id: harness.digest(harness.canonical(
                harness.shard_payload(document['plan_sha256'], job_id, job, comparisons)))
                      for job_id, job in jobs.items()}
            return harness.verify_a2_payload(dict(schema=3, kind='a2-equivalence', band_policy=harness.BAND_POLICY,
                                                  plan=document, shard_sha256=hashes, a2=report,
                                                  summary=harness.a2_summary(report)))

        harness.validate_a2_cases(rows, cases, .05, member, contract)
        self.assertEqual(verify(rows), 0)
        for index, (probe, _, _, invalid) in enumerate(fixtures):
            for metrics in invalid:
                for sides in (('flat',), ('reduced',), ('flat', 'reduced')):
                    with self.subTest(case=probe.label, sides=sides, keys=tuple(metrics)):
                        broken = deepcopy(rows)
                        for side in sides:
                            broken[index][side] = metrics
                        if not metrics and len(sides) == 2:
                            self.assertEqual(harness.a2_summary({member: dict(comparisons=broken)})['status'], 1)
                        with self.assertRaisesRegex(ValueError, 'missing or invalid A2'):
                            harness.validate_a2_cases(broken, cases, .05, member, contract)
                        with self.assertRaisesRegex(ValueError, 'missing or invalid A2'):
                            verify(broken)

        for index in (0, 4):
            with self.subTest(failed_reduced=cases[index].label):
                broken = deepcopy(rows)
                broken[index]['trials'][0]['reduced'] = False
                with self.assertRaisesRegex(ValueError, 'missing or invalid A2 metric keys on reduced'):
                    verify(broken)
                broken[index]['reduced'] = {}
                harness.validate_a2_cases(broken, cases, .05, member, contract)
                self.assertEqual(verify(broken), 1)

        broken = deepcopy(rows)
        replay = broken[4]
        replay['trials'][0].update(flat=False, reduced=False)
        replay['reduced'] = {}
        harness.validate_a2_cases(broken, cases, .05, member, contract)
        replay['flat'] = {}
        self.assertEqual(harness.a2_summary({member: dict(comparisons=broken)})['status'], 1)
        with self.assertRaisesRegex(ValueError, 'missing or invalid A2 read timing on flat'):
            harness.validate_a2_cases(broken, cases, .05, member, contract)
        with self.assertRaisesRegex(ValueError, 'missing or invalid A2 read timing on flat'):
            verify(broken)

    def test_a2_shards_cannot_pass_on_matching_active_energy_alone(self):
        report = self.payload['a2']
        members = self.payload['members']
        inventories = dict.fromkeys(members, self.inventory)
        sealed = {member: {key: report[member][key] for key in harness.A2_METADATA_FIELDS.split()}
                  for member in members}
        jobs = harness.shard_jobs(inventories, ['tt'], 1, sealed)
        plan = dict(schema=1, members=members, corners=['tt'], tool=self.payload['tool'], inputs=self.payload['inputs'],
                    sealed=sealed, shards_per_job=1, audit_fraction=.05, jobs=jobs)
        document = harness.sealed_document('plan', plan)
        plan_path = self.root/'plan.json'
        harness.write_private(plan_path, harness.canonical(document))
        shard_dir = self.root/'shards'
        shard_dir.mkdir(mode=0o700)
        for job_id, job in jobs.items():
            path = shard_dir/job_id
            path.mkdir(mode=0o700)
            shard = harness.shard_payload(document['plan_sha256'], job_id, job, report[job['member']]['comparisons'])
            harness.write_private(path/harness.SHARD_RESULT, harness.canonical(harness.sealed_document('shard', shard)))
        # Alter the last shard and reseal it so verification reaches the evidence checks.
        result = path/harness.SHARD_RESULT
        out = self.root/'reduced'
        args = ['reduce-a2', '--plan', str(plan_path), '--shards-dir', str(shard_dir), '--out', str(out)]

        def replace(payload):
            result.write_bytes(harness.canonical(harness.sealed_document('shard', payload)))

        record, = shard['comparisons']
        legacy = dict(shard, schema=1, comparisons=[
            dict(record, flat={'active_energy_fj': 300.}, reduced={'active_energy_fj': 300.})])
        replace(legacy)
        self.assertEqual(harness.main(args), 2)
        replace(dict(legacy, schema=3))
        self.assertEqual(harness.main(args), 2)
        self.assertFalse(out.exists())
        record['reduced'].update(write_energy_fj=111., read_energy_fj=189.)
        replace(shard)
        self.assertEqual(harness.main(args), 1)
        self.assertEqual(harness.verify(out), 1)
        summary = harness.parse((out/harness.RECEIPT).read_bytes())['payload']['summary']
        self.assertEqual(summary['band_failures'], [f'8x4/{self.case_id}/read_energy_fj',
                                                    f'8x4/{self.case_id}/write_energy_fj'])
