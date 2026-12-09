# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise SRAM reduction and the electrical contracts used by its companion views."""
from contextlib import redirect_stdout
from io import StringIO
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.contract_core import ContractResult
from checks.io.shifters import device_domains, reference
from checks.mixed import converter, measurement
from checks.sram.core.family import verify_decoder
from generators.digital import library
from generators.digital.liberty import config
from generators.digital.liberty.prestate import topology
from generators.io import shifters
from generators.pex import closed_form
from generators.sram import verilog
from generators.sram.contract import resolve_member
from generators.sram.core.schematic import render
from generators.sram.timing import sweep
from generators.symbols.generate import all_contracts
from tests.library_fixture import file_inventory
from tools import boundary_fuzzer, io_v16_pex_plan
from tools import sram_reduction_equivalence as reduction


def read_inventory():
    return {'read-tt': [sweep.Case('read', 'tt', word=1)]}


def build_reduction(root):
    """Provide one simulated read observation and its flat reference to the offline reducer."""
    member = '8x2'
    contract = resolve_member('ZPDK45_SRAM_8X2')
    checksum = reduction.digest(b'simulated input')
    inputs = dict.fromkeys(('loaded.spice', 'port-nodes.json', 'loads.json', 'core.gds', 'core.cdl'), checksum)
    inputs['contract'] = contract.sha256
    inventory = read_inventory()
    sealed = {member: dict(cases=1, loaded_spice_sha256=checksum, collection_sha256=checksum,
                           freeze_sha256=checksum, shard_sha256={'read-tt': checksum})}
    jobs = reduction.shard_jobs({member: inventory}, ['tt'], 1, sealed)
    simulator = SimpleNamespace(binary_sha256=checksum, models=dict.fromkeys(reduction.MODELS.values(), b'model'))
    plan = dict(schema=1, members=[member], corners=['tt'], shards_per_job=1, audit_fraction=0.05,
                inputs={member: inputs}, sealed=sealed, tool=reduction.tool_identity(simulator), jobs=jobs)
    document = reduction.sealed_document('plan', plan)
    path = root / 'plan' / 'plan.json'
    path.parent.mkdir(mode=0o700)
    reduction.write_private(path, reduction.canonical(document))

    (job_id, job), = jobs.items()
    trial = dict(offset_ps=None, flat=True, reduced=True)
    metrics = {f'delay_ps/{pin}': 100.0 for pin in contract.port_bits['DOUT']}
    observation = dict(case_id=job['case_ids'][0], trials=[trial], flat=metrics, reduced=metrics)
    shard = reduction.shard_payload(document['plan_sha256'], job_id, job, [observation])
    shards = root / 'shards'
    shards.mkdir(mode=0o700)
    shard_dir = shards / job_id
    shard_dir.mkdir(mode=0o700)
    reduction.write_private(shard_dir / reduction.SHARD_RESULT,
                            reduction.canonical(reduction.sealed_document('shard', shard)))
    output = root / 'out' / 'reduced'
    output.parent.mkdir(mode=0o700)
    return boundary_fuzzer.BoundaryFixture(path, output)


def reduce_and_verify(fixture):
    args = SimpleNamespace(plan=fixture.input, shards_dir=fixture.root / 'shards', out=fixture.output)
    # Limit only the simulated inventory. The reducer reads and verifies the plan,
    # shard, and published receipt through the same paths used by its CLI.
    with patch.object(sweep, 'inventory', return_value=read_inventory()), redirect_stdout(StringIO()):
        try:
            status = reduction.reduce_a2(args)
            return status or reduction.verify(fixture.output)
        except (ValueError, OSError) as exc:
            return ContractResult(2, 'refused', (f'{type(exc).__name__}: {exc}',), {})


def refresh_plan(document, encode=reduction.canonical):
    document['plan_sha256'] = reduction.digest(encode(document['payload']))


def reduction_spec():
    refusals = {
        'duplicate_json_key': "duplicate JSON key 'schema'",
        'json_nan_constant': "non-finite JSON number 'NaN'",
        'json_infinity_constant': "non-finite JSON number 'Infinity'",
        'json_float_overflow_1e999': "non-finite JSON number '1e999'",
        'bool_for_int_field': 'Unknown A2 plan schema',
        'missing_required_field': 'A2 plan: unexpected fields',
        'unexpected_extra_field': '^ValueError: plan: unexpected fields$',
        'stale_sha256_digest': 'plan digest mismatch',
        'symlink_input_leaf': r'Symlink in artifact path: .*/plan/plan\.json$',
        'symlink_input_parent': r'Symlink in artifact path: .*/plan$',
        'dangling_symlink_output': r'Symlink in artifact path: .*/out/reduced$',
        'existing_output_clobber': r'^FileExistsError: .*/out/reduced$',
        'world_writable_parent_0777': 'Untrusted piece-store directory or ancestor',
        'non_canonical_receipt_bytes': r'plan\.json: noncanonical JSON',
    }
    return boundary_fuzzer.ContractSpec(
        build_reduction, reduce_and_verify, refusals, integer_field=('payload', 'schema'),
        required_field=('payload', 'corners'), digest_field=('plan_sha256',),
        number_field=('payload', 'audit_fraction'), encode=reduction.canonical,
        refresh=refresh_plan, refresh_numeric=refresh_plan, refresh_duplicate=refresh_plan,
        directory_output=True,
    )


class SramAndElectricalContracts(unittest.TestCase):
    def test_sram_reduction_boundaries(self):
        self.assertEqual(boundary_fuzzer.run(reduction_spec()), 14)

    def test_sram_member_views(self):
        for words, bits in ((4, 2), (8, 2), (8, 4)):
            master = f'ZPDK45_SRAM_{words}X{bits}'
            with self.subTest(master=master):
                contract = resolve_member(master)
                address = [f'A[{i}]' for i in reversed(range((words - 1).bit_length()))]
                data = [f'{pin}[{i}]' for pin in ('DIN', 'DOUT') for i in reversed(range(bits))]
                self.assertEqual(contract.terminals, ('CLK', 'CS', 'WE', *address, *data, 'VDD', 'VSS'))
                behavior = verilog.render(contract)
                stub = verilog.render(contract, blackbox=True)
                for view in (behavior, stub):
                    self.assertIn(f'module {master}(', view)
                self.assertIn(f'reg [{bits - 1}:0] stored_words [0:{words - 1}]', behavior)
                self.assertIn('always @(posedge CLK)', behavior)
                self.assertIn('(* blackbox *)', stub)
                self.assertNotIn('always @', stub)
                table = verify_decoder(render(contract), contract)
                self.assertEqual(table, [[[] for _ in range(words)], [[f'WL{i}'] for i in range(words)]])

    def test_sram_timing_shard_coverage(self):
        for shape, shards, cases in (('4X2', 189, 4680), ('8X2', 255, 9318), ('8X4', 279, 9918)):
            with self.subTest(shape=shape):
                contract = resolve_member(f'ZPDK45_SRAM_{shape}')
                inventory = sweep.inventory(contract)
                observations = [case for group in inventory.values() for case in group]
                self.assertEqual((len(inventory), len(observations), len(set(observations))), (shards, cases, cases))
                self.assertEqual({case.corner for case in observations}, {'tt', 'ff', 'ss'})
                with self.assertRaisesRegex(ValueError, 'Unknown read mode'):
                    sweep.plan_for(contract, sweep.Case('read', 'ss', mode='unknown'))

    def test_liberty_corner_and_view_inventory(self):
        for views in (('default',), ('min', 'max')):
            with self.subTest(views=views), TemporaryDirectory() as folder:
                directory = Path(folder)
                record = file_inventory(directory, views)
                libraries = library.read(directory)
                for corner in ('tt', 'ss', 'ff'):
                    expected = tuple(directory / f'recorded-{corner}-{view}.lib' for view in views)
                    self.assertEqual(libraries.timing(corner), expected)
                    self.assertEqual(libraries.path(corner, 'min'), expected[0])
                    self.assertEqual(libraries.path(corner, 'max'), expected[-1])
                path = directory / 'record.json'
                raw = path.read_text()
                path.write_text(raw.replace('"schema": 4', '"schema": 4, "schema": 4'))
                with self.assertRaisesRegex(library.LibraryError, "Duplicate JSON key 'schema'"):
                    library.read(directory)
                del record['files'][f'recorded-ff-{views[-1]}.lib']
                path.write_text(json.dumps(record))
                with self.assertRaisesRegex(library.LibraryError, 'Incomplete corner and view inventory'):
                    library.read(directory)

    def test_liberty_nand_precharge_histories(self):
        cell = 'NAND2_X1'
        arcs = config.contracts((cell,))[cell]['arcs']
        for pin, side, rising, levels in (('A', 'B', True, {'?+h', 'L+h'}),
                                          ('A', 'B', False, set()), ('B', 'A', True, set())):
            with self.subTest(pin=pin, rising=rising):
                arc = next(a for a in arcs if a['source'] == pin and a['side'] == {side: 1})
                self.assertEqual({s.levels for s in topology.pre_states(cell, arc, rising)},
                                 {(level,) for level in levels})

    def test_io_shifter_domains_and_pin_order(self):
        contracts = all_contracts()
        for name, count, input_bank, output_bank in (('IO_UP', 10, 'core', 'io'), ('IO_DOWN', 4, 'io', 'core')):
            with self.subTest(shifter=name):
                circuit = shifters.CIRCUITS[name]
                self.assertEqual((circuit.domains['A'].value, circuit.domains['Y'].value), (input_bank, output_bank))
                spice = shifters.render(circuit, contracts)
                cdl = shifters.render(circuit, contracts, cdl=True)
                self.assertEqual(len(device_domains(spice, circuit)), count)
                self.assertEqual(reference(spice, circuit), reference(cdl, circuit))
                swapped = spice.replace('VSSC VDDC VSSIO VDDIO A Y', 'VSSC VDDC VSSIO VDDIO Y A')
                with self.assertRaisesRegex(ValueError, 'port order'):
                    reference(swapped, circuit)

    def test_io_pex_shard_plan(self):
        build = Path(__file__).resolve().parents[1] / 'build'
        build.mkdir(exist_ok=True)
        corners = ('tt:typ', 'ff:min')
        for grid, shard_count, point_count in (('smoke', 2, 72), ('full', 11, 504)):
            with self.subTest(grid=grid), TemporaryDirectory(dir=build) as folder:
                root = Path(folder)
                destination = root / 'outputs' / 'plan'
                with patch.dict(os.environ, TMPDIR=folder):
                    io_v16_pex_plan.plan(destination, frozen_sha='a' * 40, shard_count=shard_count,
                                         work_dir=str(root), grid=grid, corners=corners)
                plan, _ = io_v16_pex_plan.verify_plan(destination)
                paths = []
                for corner in corners:
                    shards = plan['corners'][corner]
                    self.assertEqual(len(shards), shard_count)
                    self.assertEqual(sum(row['point_count'] for row in shards), point_count)
                    paths.extend(row['output_relpath'] for row in shards)
                self.assertEqual(len(set(paths)), len(corners) * shard_count)
                with (destination / 'wq-shards.jsonl').open('ab') as queue:
                    queue.write(b'\n')
                with self.assertRaisesRegex(ValueError, 'plan manifest or tool lock differs'):
                    io_v16_pex_plan.verify_plan(destination)

    def test_pex_capacitance_and_open_spacing_bounds(self):
        for height, dielectric in ((1.0, 2.5), (1000.0, 3.9)):
            with self.subTest(height=height, dielectric=dielectric):
                epsilon = closed_form.EPSILON_0_F_PER_M * dielectric
                single = closed_form.single_wire(height, height, height, dielectric)
                pair = closed_form.parallel_pair(height, height, height, height, dielectric)
                self.assertAlmostEqual(single['total_F_per_m'] / epsilon, 3.95, places=13)
                self.assertAlmostEqual(pair['total_F_per_m'] / epsilon, 4.74, places=13)
                self.assertAlmostEqual(pair['lateral_F_per_m'] / epsilon, 2.82 / 1.43**1.38, places=13)
        for limit in (0.5, 3.0):
            with self.subTest(limit=limit):
                inside = math.nextafter(limit, 1.0)
                self.assertGreater(closed_form.parallel_pair(1, 1, 1, inside, 2.5)['total_F_per_m'], 0)
                with self.assertRaises(ValueError):
                    closed_form.parallel_pair(1, 1, 1, limit, 2.5)

    def test_converter_capture_window_and_timeout(self):
        period = converter.PERIOD_PS
        edges = [i * period for i in range(18)]
        for cycle, offset, codes in ((4, -41, {5: 6}), (4, -40, {5: 6, 6: 7}),
                                     (4, 10, {5: 6, 6: 7}), (4, 11, {6: 7}),
                                     (13, 1, {14: 15, 15: 15}), (14, 11, {15: 15})):
            with self.subTest(cycle=cycle, offset=offset):
                edge = edges[cycle]
                equality = edge - 500
                self.assertEqual(measurement.expected(edges, equality, equality, edge + offset), codes)
        for trip in (edges[4] - 1, edges[5]):
            with self.subTest(trip=trip), self.assertRaisesRegex(AssertionError, 'within one clock period'):
                measurement.expected(edges, edges[4], edges[4], trip)

    def test_converter_supply_continuity(self):
        converter.verify_supplies(converter.connections())
        for rail in ('VSS', 'VDD'):
            with self.subTest(rail=rail):
                design = converter.connections()
                design['blocks']['controller']['nets'][rail] = 'open'
                with self.assertRaisesRegex(AssertionError, 'disconnected'):
                    converter.verify_supplies(design)
