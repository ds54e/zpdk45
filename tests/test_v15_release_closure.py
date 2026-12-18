# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the closure with synthetic producer receipts and real handoff readers."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.digital.routed_power import native as counter_native
from checks.digital.routed_power.check import compare as counter_compare
from checks.digital.sram_ctrl import physical, power, routed_power, routed_spef, score
from checks.sram.timing.check import fixture as timing_fixture
from generators.digital.library import LIBERTY_PATH
from generators.digital.power.liberty import clkbuf
from generators.digital.rcx import routed
from generators.klayout.manifest import executable
from generators.sram.contract import resolve_member
from generators.sram.timing.liberty import emit_release_pair
from tests import test_clkbuf_handoff, test_sram_ctrl_spef_handoff
from tools import clkbuf_handoff, release_closure as closure

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'tools/release_closure.py'
WRONG_SHA = '0' * 64


def write(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def write_json(path, value):
    write(path, routed.json_text(value).encode('utf-8'))


def read_json(path):
    return json.loads(path.read_bytes())


def fixture_args(paths):
    return [word for name, path in paths.items() for word in ('--' + name.replace('_', '-'), str(path))]


def _write_standard_power(directory, parents, timing_record):
    files = {}
    for name, raw in parents.items():
        candidate = raw.replace(b'\n}', b'\n  power_lut_template (test) {}\n}', 1)
        if candidate == raw:
            raise AssertionError(f'No library group found in {name}')
        write(directory / name, candidate)
        files[name] = dict(timing_sha256=sha256(raw).hexdigest(), candidate_sha256=sha256(candidate).hexdigest())
    record = directory / 'power-record.json'
    write_json(record, dict(schema=1, files=files, scope='production', cells=closure.FINAL_CELLS,
                            timing_record_sha256=routed.digest(timing_record)))
    return routed.digest(record), {name: row['candidate_sha256'] for name, row in files.items()}


def _digital_handoffs(paths, environment):
    """Reuse the synthetic route builder, binding it to the real checkout and native readers."""
    clock = test_clkbuf_handoff.ClkbufHandoffTests
    clock.setUpClass()
    source_reader = test_sram_ctrl_spef_handoff.HandoffTests()
    native_sources = (physical.functional.CONTROLLER, physical.functional.SDC)
    native_rating, openroad = physical.validate_rating, Path(executable('openroad'))
    if not openroad.is_file():
        bin_dir = paths['pdk'].parent / 'fixture-tools' / 'bin'
        openroad = bin_dir / 'openroad'
        write(openroad, b'OpenROAD fixture identity only\n')
        environment['TOOLS_PREFIX'] = str(bin_dir.parent)
    with ExitStack() as stack:
        stack.callback(source_reader.doCleanups)
        source_reader.setUp()
        pdk, kit, route = source_reader.pdk, source_reader.kit, source_reader.route
        timing, record_path = clock.timing, pdk / LIBERTY_PATH / 'record.json'
        record = read_json(record_path)
        base = {}
        for name, row in record['files'].items():
            base[name] = f'library ({Path(name).stem}) {{\n  cell (INV_X1) {{}}\n}}\n'.encode('ascii')
            write(pdk / LIBERTY_PATH / name, base[name])
            row['sha256'] = sha256(base[name]).hexdigest()
        write_json(record_path, record)
        shutil.copytree(pdk / LIBERTY_PATH, kit / LIBERTY_PATH, dirs_exist_ok=True)
        for key, (master, _, _) in closure.MEMBERS.items():
            installed = Path(resolve_member(master).data['library']) / 'liberty'
            for directory in (pdk, kit):
                shutil.copytree(paths[key] / 'published', directory / installed)
        for name, raw in timing.items():
            write(kit / closure.spef_handoff.CLOCK_LIBRARY / 'liberty' / name, raw)
        clkbuf_source = paths['pdk'].parent / 'clock-qualification'
        for kind, raw in clock.physical.items():
            write(clkbuf_source / clkbuf_handoff.PHYSICAL_VIEWS[kind], raw)
        for name, raw in timing.items():
            write(clkbuf_source / 'liberty' / name, raw)
        physical_result = clkbuf_source / clkbuf_handoff.PHYSICAL_RESULT
        write_json(physical_result, dict(master=physical.DRIVER, tapped_drc='pass', lvs='match',
                                         junction_geometry='match', truth_table='pass',
                                         netlist_sha256=sha256(clock.physical['cdl']).hexdigest()))
        qualification = clkbuf_source / clkbuf_handoff.QUALIFICATION
        write_json(qualification, dict(master=physical.DRIVER, wire_ff=physical.WIRE_LIMIT_FF,
            observations=[dict(corner=corner, design={'violations': []}) for corner in physical.CORNERS],
            evidence_sha256={'physical/result.json': routed.digest(physical_result)},
            base_liberty_sha256={name: sha256(raw).hexdigest() for name, raw in base.items()},
            candidates={name: sha256(raw).hexdigest() for name, raw in timing.items()}))
        write(kit / closure.spef_handoff.QUALIFICATION, qualification.read_bytes())
        flow_path = route / 'flow.json'
        flow = read_json(flow_path)
        write_json(route / 'pin-map.json', {})
        pin_map_sha = routed.digest(route / 'pin-map.json')
        source_reader.result['sha256']['route']['pin-map.json'] = pin_map_sha
        physical_report = read_json(source_reader.source / 'result.json')
        physical_report['digest']['pin-map.json'] = pin_map_sha
        write_json(source_reader.source / 'result.json', physical_report)
        old_kit = Path(read_json(route / 'merge.json')['pdk'])
        source_pins = {path.name: routed.digest(path) for path in native_sources}
        openroad_sha = routed.digest(openroad)
        for stage in flow['stages']:
            stage['executable_sha256'] = openroad_sha
            if 'pin-map.json' in stage['outputs']:
                stage['outputs']['pin-map.json'] = pin_map_sha
            for name in stage['inputs']:
                path = Path(name)
                if path.is_relative_to(old_kit):
                    stage['inputs'][name] = routed.digest(kit / path.relative_to(old_kit))
                elif path.name in source_pins:
                    stage['inputs'][name] = source_pins[path.name]
        write_json(flow_path, flow)
        stack.enter_context(patch.object(routed_spef, 'ROOT', ROOT))
        stack.enter_context(patch.multiple(physical.functional, CONTROLLER=native_sources[0], SDC=native_sources[1]))
        stack.enter_context(patch.object(routed.manifest, 'executable', return_value=str(openroad)))
        stack.enter_context(patch.object(physical, 'validate_rating', native_rating))
        source_reader.binding = routed_spef.bind_physical(source_reader.source, pdk)
        source_reader.result['sha256'].update(constraints=source_pins[native_sources[1].name],
                                              flow_receipt=source_reader.binding[1],
                                              physical_result=source_reader.binding[3])
        source_reader.result['sha256']['liberty'].update({
            name: routed.digest(kit / name) for name in source_reader.result['sha256']['liberty']})
        for corner, cap in zip(routed_spef.CORNERS, (1.25, 2.25, 3.25), strict=True):
            source_reader.write_corner(corner, cap)
        closure.spef_handoff.export_handoff(source_reader.raw, paths['ctrl_spef_handoff'], pdk)
        clkbuf_handoff.export_handoff(clkbuf_source, paths['clkbuf_handoff'], pdk)
        shutil.copytree(pdk, paths['pdk'])
    standard = _write_standard_power(paths['std_power_dir'], base, paths['pdk'] / LIBERTY_PATH / 'record.json')
    directory = paths['driver_power_dir']
    qualified = clkbuf.read_timing(paths['clkbuf_handoff'])
    _, candidates = test_clkbuf_handoff.generated_power(timing)
    clkbuf.write_views(directory, qualified, {key: candidates[clkbuf.filename(*key)] for key in qualified.views})
    driver = routed.digest(directory / clkbuf.RECORD), {name: routed.digest(directory / name) for name in candidates}
    return standard, driver


COUNTER_OUTPUT_NETS = tuple(f'out{bit}' for bit in range(4))


def _placement_loads(*, swapped=False, output_pin_pf=(.004, .004)):
    # Pinned OpenSTA 3.1.0 report_net on a two-net inverter with the Counter4 SDC.
    small, large = .002599999774247, .015399998985231
    clk_wire, data_wire = (small, large) if swapped else (large, small)
    clk_total = [.002900172490627, .002900312654674] if swapped else [.015700172632933, .015700310468674]
    data_total = .019399998709559 if swapped else .006599999964237
    output_wire = .001
    return {
        'clk': dict(pin_pf=[.000300172629068, .000300312705804], wire_pf=[clk_wire] * 2, total_pf=clk_total),
        'data': dict(pin_pf=[.004000000189990] * 2, wire_pf=[data_wire] * 2, total_pf=[data_total] * 2),
        **{net: dict(pin_pf=list(output_pin_pf), wire_pf=[output_wire] * 2,
                     total_pf=[pin + output_wire for pin in output_pin_pf])
           for net in COUNTER_OUTPUT_NETS},
    }


def _counter_reading(corner, loads, per_net, *, switching_scale=Decimal(1)):
    voltage = closure.CORNERS[corner][0]
    # Sum ½ C V² per edge over 64 ns, excluding the external clock driver.
    rates = {net: Decimal(trace['rises'] + trace['falls']).scaleb(-12) / (2 * Decimal('64e-9'))
             for net, trace in per_net.items() if net != 'clk'}
    bounds = [sum(rate * Decimal(str(loads[net]['total_pf'][end])) for net, rate in rates.items())
              * Decimal(str(voltage))**2 for end in range(2)]
    switching = Decimal(f'{sum(bounds)/2:.{power.POWER_DIGITS}e}')
    watts = dict(internal=Decimal('0.000002'), switching=switching * switching_scale, leakage=Decimal('0.000001'))
    watts['total'] = sum(watts.values())
    groups = {name: dict.fromkeys(watts, 0) for name in power.NATIVE_GROUPS}
    groups.update(Sequential=watts, Total=watts)
    pins = dict(clk=['clk', 'counter_bit/CK'], data=['counter_bit/Q', 'counter_bit/D'])
    pins.update({net: [f'q[{bit}]', f'counter_bit/Q{bit}'] for bit, net in enumerate(COUNTER_OUTPUT_NETS)})
    return dict(power=counter_native.quantities(watts), voltage_v=voltage,
                coverage=dict(pins_by_net=pins),
                native_power_groups_w=groups,
                vcd_switching_bounds_w={'counter_bit': [bound * switching_scale for bound in bounds]},
                native_capacitance_pf=loads)


def _counter_measurements(*, swapped_placement=False, switching_scale=Decimal(1), per_net=None,
                          output_pin_pf=(.004, .004)):
    if per_net is None:
        counts = dict(clk=32, data=32)
        counts.update(zip(COUNTER_OUTPUT_NETS, (16, 8, 4, 2)))
        per_net = {net: dict(rises=count, falls=count, initial=0, final=0) for net, count in counts.items()}

    def capacitance(total_ff, coupling_ff, data_ff, output_ff='1'):
        coupling = Decimal(coupling_ff).scaleb(-15)
        ground = Decimal(total_ff).scaleb(-15) - coupling
        data = Decimal(data_ff).scaleb(-15)
        mutual = {('clk', 'data'): coupling} if coupling else {}
        outputs = dict.fromkeys(COUNTER_OUTPUT_NETS, Decimal(output_ff).scaleb(-15))
        grounds = dict(clk=ground - data, data=data) | outputs
        return closure.counter_inputs.Wires(None, None, {}, {}, grounds, mutual)

    wires = {'low': capacitance(12, '2.1', '1.3'),
             'typ': capacitance(14, '3.2', '1.30000000000000001', '1.00000000000000001'),
             'high': capacitance(16, '4.3', '1.30000000000000002', '1.00000000000000002')}
    # Distinct Decimal ground readings can become equal in the JSON receipt.
    closure.counter_inputs.check_capacitance(wires)
    wire_cap = {wire: reading.capacitance() for wire, reading in wires.items()}
    placement_cap = capacitance(18, '0', '15.4' if swapped_placement else '2.6').capacitance()
    placement_loads = _placement_loads(swapped=swapped_placement, output_pin_pf=output_pin_pf)
    # OpenSTA readings for the same inverter plus fixed wire loads on the four outputs.
    routed_loads = {
        wire: placement_loads | {
            'clk': dict(pin_pf=placement_loads['clk']['pin_pf'], wire_pf=[clk_wire] * 2, total_pf=clk_total),
            'data': dict(pin_pf=placement_loads['data']['pin_pf'], wire_pf=[data_wire] * 2, total_pf=[data_total] * 2),
        }
        for wire, clk_wire, clk_total, data_wire, data_total in (
            ('low', .010699999518692, [.011000172235072, .011000312864780], .003400000045076, .007400000002235),
            ('typ', .012699999846518, [.013000171631575, .013000312261283], .004499999340624, .008499999530613),
            ('high', .014699999243021, [.015000172890723, .015000311657786], .005600000265986, .009600000455976),
        )
    }
    measurements = {}
    for corner, wire in closure.counter_inputs.CELL_WIRE.items():
        routed = _counter_reading(corner, routed_loads[wire], per_net, switching_scale=switching_scale)
        placement = _counter_reading(corner, placement_loads, per_net, switching_scale=switching_scale)
        capacitance_ff = wire_cap[wire]['total_ff'] - placement_cap['total_ff']
        measurements[corner] = {view: dict(wire_corner=wire, routed=routed, placement=placement,
                                          routed_minus_placement=dict(power=counter_compare(routed, placement),
                                                                      capacitance_ff=capacitance_ff))
                                for view in closure.counter_inputs.VIEWS}
    return score.json_value(dict(
        activity=dict(interval_ps=[0, 64000], clock_period_ps=2000, clock_cycles=32, duration_s=64e-9,
                      per_net=per_net),
        measurements=measurements,
        tt_switching_over_wire_corners={
            view: {wire: _counter_reading('tt', loads, per_net, switching_scale=switching_scale)
                   for wire, loads in routed_loads.items()}
            for view in closure.counter_inputs.VIEWS},
        routed_spef={wire: dict(wire_capacitance=value) for wire, value in wire_cap.items()},
        placement_spef=dict(wire_capacitance=placement_cap)))


def _write_routed_power(paths, standard, driver):
    std_sha, std_views = standard
    driver_sha, driver_views = driver
    manifest = read_json(paths['ctrl_spef_handoff'] / 'handoff-manifest.json')
    write_json(paths['counter4_power'] / 'result.json', dict(
        schema_version=1, status='pass', top='counter4', power_record_sha256=std_sha,
        timing_record_sha256=routed.digest(paths['pdk'] / LIBERTY_PATH / 'record.json'),
        candidate_liberties_sha256=std_views, **_counter_measurements()))
    corners = {}
    for corner, label in routed_power.WIRE_CORNER.items():
        scale = {'ss': 0.9, 'tt': 1.0, 'ff': 1.1}[corner]
        logic = dict(internal=0.1 * scale, switching=0.2 * scale, leakage=0.3 / scale)
        clock = dict(internal=0.2 * scale, switching=0.3 * scale, leakage=0.4 / scale)
        for group in (logic, clock):
            group['total'] = math.fsum(group.values())
        combined = {key: value + clock[key] for key, value in logic.items()}
        deltas = {'buffer': dict(opensta_w=0.1, independent_w=0.11), 'driver': dict(opensta_w=0.2, independent_w=0.19)}
        modes = {mode: dict(controller_logic_w=logic, clock_driver_w=clock, characterized_w=combined,
                            annotated_signal_pins=12, duration_ps=64000,
                            operations={name: 8 if name == mode else 0 for name in physical.functional.MODES},
                            vcd_sha256=sha256(mode.encode('ascii')).hexdigest(),
                            instance_switching_delta_w=deltas,
                            switching_delta_w=math.fsum(row['opensta_w'] for row in deltas.values()),
                            independent_delta_w=math.fsum(row['independent_w'] for row in deltas.values()))
                 for mode in physical.functional.MODES}
        corners[corner] = dict(spef_corner=label, spef_sha256=manifest['corner_spef_sha256'][label], modes=modes)
    write_json(paths['sram_ctrl_power'], dict(
        status='pass', power_record_sha256=std_sha, driver_record_sha256=driver_sha, corners=corners,
        counts=dict(signal_pins=12),
        sha256=dict(standard_power=std_views | {'power-record.json': std_sha},
                    clock_driver_power=driver_views | {'power-record.json': driver_sha},
                    clock_driver_qualification=manifest['clock_driver_qualification_sha256'],
                    routed_spef_result=manifest['spef_result_sha256'], tool_lock=routed.digest(paths['tools_lock']))))


def _write_member(root, master, shards, cases, path_queries, *, reverse_tt=False):
    freeze = sha256(master.encode('ascii')).hexdigest()
    coverage = dict(present_count=shards, expected_count=shards, missing_shards=[], invalid_shards=[])
    case_counts = dict(completed_cases=cases, expected_cases=cases)
    # The producer places shard counts in the reducer and cases in the collection.
    samples = [dict(case=dict(kind='setup', corner='tt', row=index)) for index in range(cases)]
    write_json(root / closure.COLLECTION, dict(complete=True, missing=[], refused=[], samples=samples,
                                              verified_replay_bounds=['read/tt/min', 'read/tt/max'], **case_counts))
    collection_sha = routed.digest(root / closure.COLLECTION)
    write_json(root / closure.REDUCE, dict(status='complete', complete=True, collection_json_sha256=collection_sha,
                                         **case_counts, **coverage))
    contract = resolve_member(master)
    caps = {pin: (.005, .006) for port in contract.data['ports_in_order'] if port['direction'] == 'input'
            for pin in contract.port_bits[port['name']]}

    def measured(corner, view):
        fixture = timing_fixture(contract, corner, view)
        tables = {arc: {kind: ((values[0][0],),) if kind.endswith('_constraint') else values
                        for kind, values in kinds.items()} for arc, kinds in fixture.tables.items()}
        return replace(fixture, tables=tables, input_capacitance=caps, leakage_power=1.0)

    rendered = {name: raw for corner in closure.CORNERS for name, raw in
                emit_release_pair(measured(corner, 'min'), measured(corner, 'max'), contract=contract).items()}
    names = closure._member_views(master)
    if reverse_tt:
        early, late = (names['tt', view] for view in ('min', 'max'))
        early_group, late_group = (f'library ({Path(name).stem})' for name in (early, late))
        rendered[early], rendered[late] = (rendered[late].replace(late_group, early_group, 1),
                                           rendered[early].replace(early_group, late_group, 1))
    entries = []
    for (corner, view), name in names.items():
        raw = rendered[name].encode('ascii')
        write(root / 'published' / name, raw)
        entries.append(dict(corner=corner, view=view, filename=name, sha256=sha256(raw).hexdigest()))
    write_json(root / closure.RECORD, dict(schema='zpdk45-sram-liberty-v2', provenance='measured', master=master,
                                          freeze_sha256=freeze, collection_sha256=collection_sha, files=entries))
    record_sha = routed.digest(root / closure.RECORD)
    qualification = dict(master=master, liberty_views=6, path_queries=path_queries, negative_controls=2,
                         opensta_version='3.1.0')
    stages = dict(reduce=dict(freeze_sha256=freeze, collection_sha256=collection_sha, **coverage),
                  publish=dict(freeze_sha256=freeze, collection_sha256=collection_sha, record_sha256=record_sha),
                  install=dict(legacy_verified=True, record_sha256=record_sha),
                  opensta=dict(record_sha256=record_sha, qualification=qualification))
    for stage in stages.values():
        stage['status'] = 'pass'
    write_json(root / closure.PIPELINE, dict(schema_version=1, status='pass', mode='run', master=master,
                                            freeze_sha256=freeze, collection_sha256=collection_sha,
                                            record_sha256=record_sha, stages=stages))


def build_fixture(root, *, reverse_sram_tt=False):
    """Build portable synthetic input trees and return the CLI options and tool environment."""
    paths = {name: root / name.replace('_', '-') for name in closure.INPUTS}
    paths.update(tools_lock=root / 'tools.lock.json', sram_ctrl_power=root / 'controller' / 'result.json')
    shutil.copyfile(routed_spef.TOOL_LOCK, paths['tools_lock'])
    environment = os.environ.copy()
    queries = {'sram_8x2': 480, 'sram_8x4': 768}
    for name, (master, shards, cases) in closure.MEMBERS.items():
        _write_member(paths[name], master, shards, cases, queries[name],
                      reverse_tt=reverse_sram_tt and name == 'sram_8x4')
    standard, driver = _digital_handoffs(paths, environment)
    _write_routed_power(paths, standard, driver)
    return paths, standard[0], environment


class ReleaseClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = Path(cls.enterClassContext(TemporaryDirectory(prefix='v15-fixture-')))
        cls.fixture_paths, cls.pin, cls.environment = build_fixture(cls.fixture)
        paths = {name: closure.safe_path(path) for name, path in cls.fixture_paths.items()}
        with patch.dict(os.environ, cls.environment):
            cls.manifest = closure._live_manifest(paths, cls.pin)

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='v15-test-')))
        self.paths = {name: self.root / path.relative_to(self.fixture) for name, path in self.fixture_paths.items()}
        shutil.copytree(self.fixture, self.root, dirs_exist_ok=True)
        if 'TOOLS_PREFIX' in self.environment:
            self.enterContext(patch.dict(os.environ, {'TOOLS_PREFIX': self.environment['TOOLS_PREFIX']}))
        self.out = self.root / 'closure'
        self.live = [*fixture_args(self.paths), '--std-power-record-sha256', self.pin]

    def _invoke(self, argv, status, message=None):
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            self.assertEqual(closure.main(argv), status, stderr.getvalue())
        if message:
            self.assertIn(message, stderr.getvalue())
        return stdout.getvalue()

    def seal(self, status=0, message=None, *, out=None, live=None):
        self._invoke(['seal', '--out', str(out or self.out), *(self.live if live is None else live)], status, message)

    def verify(self, status=0, message=None, *, live=()):
        self._invoke(['verify', '--closure', str(self.out), *live], status, message)

    def _run(self, command, env):
        run = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run

    def _publish_fixture(self):
        closure._publish(self.out, self.manifest)

    def _verify_rebound_power(self, receipt, path, message):
        manifest = self.manifest | {receipt + '_sha256': routed.digest(path)}
        del manifest['manifest_sha256']
        manifest['manifest_sha256'] = sha256(closure._canonical(manifest)).hexdigest()
        rebound = self.root / 'rebound-power'
        closure._publish(rebound, manifest)
        self._invoke(['verify', '--closure', str(rebound), '--std-power-record-sha256', self.pin], 0)
        self._invoke(['verify', '--closure', str(rebound), *self.live], 2, message)

    def _edit(self, path, keys, value):
        raw = path.read_bytes()
        self.addCleanup(path.write_bytes, raw)
        data = read_json(path)
        node = data
        for key in keys[:-1]:
            node = node[key]
        node[keys[-1]] = value
        write_json(path, data)
        return raw

    def _reject_edits(self, edits):
        for path, keys, value, message in edits:
            with self.subTest(path=path.name, keys=keys, value=value):
                original = self._edit(path, keys, value)
                try:
                    self.seal(2, message)
                    self.assertFalse(self.out.exists())
                finally:
                    path.write_bytes(original)

    def test_round_trip_manifest_and_live_inputs(self):
        self.seal()
        pin_args = ['--std-power-record-sha256', self.pin]
        self.verify(live=pin_args)
        self.verify(live=self.live)
        self.verify(2, 'requires all artifact inputs', live=[*pin_args, '--pdk', str(self.paths['pdk'])])
        manifest = read_json(self.out / closure.MANIFEST)
        self.assertEqual(manifest['inventory'], [closure.MANIFEST])
        self.assertEqual(manifest['sram_shards'], 534)
        self.assertEqual([x['shards'] for x in manifest['sram_members'].values()], [255, 279])
        self.assertEqual([x['cases'] for x in manifest['sram_members'].values()], [9318, 9918])
        self.assertEqual(set(manifest['corner_spef_sha256']), {'low', 'typ', 'high'})
        self.assertEqual(manifest['std_power_record_sha256'], self.pin)
        self.assertNotIn(str(self.root), (self.out / closure.MANIFEST).read_text())
        counter = self.paths['counter4_power'] / 'result.json'
        counter.write_bytes(counter.read_bytes() + b'\n')
        self.verify(2, 'Sealed closure and live artifacts', live=self.live)

    def test_verify_defaults_to_the_production_power_pin(self):
        self._publish_fixture()
        for live in ((), fixture_args(self.paths), ['--std-power-record-sha256', WRONG_SHA]):
            self.verify(2, 'Sealed standard-cell power record pin', live=live)

    def test_01_file_and_directory_symlinks_and_special_files(self):
        pdk = self.paths['pdk']
        alias = pdk / 'alias'
        for target in (pdk / LIBERTY_PATH, pdk / LIBERTY_PATH / 'record.json'):
            with self.subTest(target=target.name):
                alias.symlink_to(target, target_is_directory=target.is_dir())
                self.seal(2, 'Symlink')
                alias.unlink()
        os.mkfifo(alias)
        self.seal(2, 'special file')

    def test_02_extra_entries_in_handoffs_and_sealed_closure(self):
        for key in ('clkbuf_handoff', 'ctrl_spef_handoff'):
            for directory in (False, True):
                with self.subTest(handoff=key, directory=directory):
                    extra = self.paths[key] / 'extra'
                    if directory:
                        extra.mkdir()
                    else:
                        extra.write_bytes(b'extra')
                    try:
                        self.seal(2, 'unexpected' if directory or key == 'clkbuf_handoff' else 'digest inventory')
                    finally:
                        (extra.rmdir if directory else extra.unlink)()
        self._publish_fixture()
        extra = self.out / 'extra'
        extra.write_bytes(b'extra')
        self.verify(2, 'unexpected')
        extra.unlink()
        extra.mkdir()
        self.verify(2, 'unexpected')
        extra.rmdir()
        extra.symlink_to(self.out / closure.MANIFEST)
        self.verify(2, 'Symlink')

    def test_03_pdk_mismatch_in_each_handoff(self):
        self._reject_edits([(self.paths[key] / closure.HANDOFF, ('pdk_sha256',), WRONG_SHA, 'PDK SHA-256')
                            for key in ('clkbuf_handoff', 'ctrl_spef_handoff')])

    def test_04_each_qualification_link_is_required(self):
        self._reject_edits(((self.paths['clkbuf_handoff'] / closure.HANDOFF, ('qualification_sha256',), WRONG_SHA,
             'Clock driver handoff qualification SHA-256'),
            (self.paths['driver_power_dir'] / closure.POWER_RECORD, ('qualification_sha256',), WRONG_SHA,
             'Power-view qualification SHA-256'),
            (self.paths['ctrl_spef_handoff'] / closure.HANDOFF, ('clock_driver_qualification_sha256',), WRONG_SHA,
             'Controller SPEF qualification SHA-256'),
            (self.paths['sram_ctrl_power'], ('sha256', 'clock_driver_qualification'), WRONG_SHA,
             'SRAM controller routed power clock_driver_qualification')))

    def test_05_standard_power_pin_and_both_routed_receipts(self):
        self.assertEqual(closure.POWER_RECORD_SHA256,
                         '0bd4ae77cc3e0249c4eabcb166a84d4ee933dcf399932b0f3ecd26b1ce65cb1b')
        self.seal(2, 'Standard-cell power record SHA-256', live=fixture_args(self.paths))
        self._reject_edits(((self.paths['counter4_power'] / 'result.json', ('power_record_sha256',), WRONG_SHA,
                             'Counter4 power record SHA-256'),
                            (self.paths['sram_ctrl_power'], ('power_record_sha256',), WRONG_SHA,
                             'SRAM controller power record SHA-256')))
        record = self.paths['std_power_dir'] / 'power-record.json'
        record.write_bytes(record.read_bytes()[:-1] + b' ')
        self.seal(2, 'Standard-cell power record SHA-256')

    def test_06_tool_lock_is_bound_to_spef(self):
        lock = self.paths['tools_lock']
        lock.write_bytes(lock.read_bytes() + b'\n')
        self.seal(2, 'Controller SPEF tool lock SHA-256')

    def test_live_verify_opens_checkout_tool_lock_once(self):
        self._publish_fixture()
        live = fixture_args(self.paths | {'tools_lock': ROOT / 'env' / 'tools.lock.json'})
        audit = """\
import json
import os
import runpy
import sys

opens = []

def audit(event, args):
    if event == 'open':
        path, _, flags = args
        if isinstance(path, str) and os.path.basename(path) == 'tools.lock.json':
            opens.append((path, flags))

sys.addaudithook(audit)
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name='__main__')
finally:
    print(json.dumps(opens))
"""
        args = [sys.executable, '-B', '-c', audit, str(SCRIPT), 'verify', '--closure', str(self.out),
                *live, '--std-power-record-sha256', self.pin]
        run = self._run(args, self.environment)
        self.assertEqual(json.loads(run.stdout.splitlines()[-1]),
                         [['tools.lock.json', closure.FILE_FLAGS | os.O_CLOEXEC]])

    def test_07_both_sram_members_require_complete_passing_receipts(self):
        member = self.paths['sram_8x2']
        pipeline = member / closure.PIPELINE
        self._reject_edits(((member / closure.REDUCE, ('present_count',), 254, 'present_count'),
            (pipeline, ('mode',), 'plan', 'pipeline mode'),
            (pipeline, ('stages', 'opensta', 'status'), 'unavailable', 'opensta status'),
            (pipeline, ('stages', 'install', 'status'), 'fail', 'install status'),
            (pipeline, ('stages', 'install', 'legacy_verified'), False, 'legacy installation'),
            (pipeline, ('stages', 'install', 'legacy_verified'), 1, 'legacy installation'),
            (pipeline, ('stages', 'opensta', 'qualification', 'liberty_views'), 5, 'Liberty views'),
            (pipeline, ('stages', 'opensta', 'qualification', 'path_queries'), 1, 'incomplete path queries'),
            (self.paths['sram_8x4'] / closure.PIPELINE, ('stages', 'opensta', 'qualification', 'path_queries'),
             480, 'incomplete path queries'),
            (pipeline, ('stages', 'opensta', 'qualification', 'negative_controls'), 1, 'negative controls'),
            (pipeline, ('stages', 'opensta', 'qualification', 'opensta_version'), 'wrong', 'tool version'),
            (pipeline, ('stages', 'publish', 'record_sha256'), WRONG_SHA, 'publish record SHA-256'),
            (pipeline, ('stages', 'publish', 'freeze_sha256'), WRONG_SHA, 'publish freeze SHA-256'),
            (member / closure.COLLECTION, ('missing',), ['case'], 'collection missing')))
        repeated = self.paths | {'sram_8x4': member}
        self.seal(2, 'pipeline master', live=[*fixture_args(repeated), '--std-power-record-sha256', self.pin])
        collection = member / closure.COLLECTION
        collection.write_bytes(collection.read_bytes() + b'\n')
        self.seal(2, 'collection SHA-256')

    def test_sram_case_inventory_and_replay_bounds(self):
        path = self.paths['sram_8x4'] / closure.COLLECTION
        original = path.read_bytes()
        for fault, message in (('empty samples', 'collection sample case'),
                               ('empty case', 'collection sample case is empty'),
                               ('duplicate case', 'duplicate collection sample cases'),
                               ('missing replay bounds', 'invalid verified replay bounds'),
                               ('duplicate replay bounds', 'invalid verified replay bounds')):
            with self.subTest(fault=fault):
                collection = json.loads(original)
                samples = collection['samples']
                if fault == 'empty samples':
                    collection['samples'] = [{}] * len(samples)
                elif fault == 'empty case':
                    samples[0]['case'] = {}
                elif fault == 'duplicate case':
                    samples[0]['case'] = samples[1]['case']
                elif fault == 'missing replay bounds':
                    del collection['verified_replay_bounds']
                else:
                    collection['verified_replay_bounds'].append(collection['verified_replay_bounds'][0])
                write_json(path, collection)
                self.seal(2, message)
                self.assertFalse(self.out.exists())

    def test_08_strict_utf8_json_exact_types_and_finite_numbers(self):
        pipeline = self.paths['sram_8x2'] / closure.PIPELINE
        raw = pipeline.read_bytes()
        for value, message in ((b'{"status":"pass","status":"pass"}', 'Duplicate JSON key'),
                               (b'{"x":{"digest":"a","digest":"b"}}', 'Duplicate JSON key'),
                               (b'{"schema_version":NaN}', 'Nonfinite JSON number'),
                               (b'{"schema_version":Infinity}', 'Nonfinite JSON number'),
                               (b'{"schema_version":-Infinity}', 'Nonfinite JSON number'),
                               (b'{"schema_version":1e999}', 'Nonfinite JSON number'),
                               (b'{"status":"\xff"}', 'utf-8')):
            with self.subTest(value=value):
                pipeline.write_bytes(value)
                self.seal(2, message)
        pipeline.write_bytes(raw)
        self._reject_edits(((pipeline, ('schema_version',), True, 'pipeline schema version'),
                            (pipeline, ('schema_version',), 1.0, 'pipeline schema version'),
                            (self.paths['sram_8x2'] / closure.REDUCE, ('complete',), 1, 'incomplete coverage'),
                            (self.paths['sram_8x2'] / closure.REDUCE, ('present_count',), True, 'present_count')))

    def test_09_existing_output_and_racing_publication_are_left_intact(self):
        self.out.mkdir()
        existing = self.out / 'keep'
        existing.write_bytes(b'keep untouched')
        with patch.object(clkbuf_handoff, '_rename_noreplace', wraps=clkbuf_handoff._rename_noreplace) as rename:
            self.seal(2, 'Output already exists')
            rename.assert_called_once()
        self.assertEqual(existing.read_bytes(), b'keep untouched')
        self.assertEqual(list(self.out.iterdir()), [existing])
        self.assertEqual(list(self.out.parent.glob('.v15-closure-*')), [])
        raced = self.out.with_name('raced')
        rename = clkbuf_handoff._rename_noreplace
        def claim_destination(parent_fd, staged_name, out_name):
            self.assertTrue((raced.parent / staged_name / closure.MANIFEST).is_file())
            os.mkdir(out_name, dir_fd=parent_fd)
            return rename(parent_fd, staged_name, out_name)
        with (patch.object(closure, '_live_manifest', return_value=self.manifest),
              patch.object(clkbuf_handoff, '_rename_noreplace', side_effect=claim_destination)):
            self.seal(2, 'Output already exists', out=raced)
        self.assertEqual(list(raced.iterdir()), [])
        self.assertEqual(list(raced.parent.glob('.v15-closure-*')), [])

    def test_staging_entry_must_still_match_its_descriptor(self):
        canonical = closure._canonical
        displaced = self.root / 'displaced'
        def swap_staging(manifest):
            stage, = self.root.glob('.v15-closure-*')
            stage.rename(displaced)
            stage.mkdir()
            return canonical(manifest)
        with (patch.object(closure, '_canonical', side_effect=swap_staging),
              patch.object(clkbuf_handoff, '_rename_noreplace') as rename):
            self.assertRaisesRegex(ValueError, 'staging entry changed', self._publish_fixture)
            rename.assert_not_called()
        self.assertFalse(self.out.exists())
        self.assertEqual(list(self.root.glob('.v15-closure-*')), [])
        self.assertTrue((displaced / closure.MANIFEST).is_file())

    def test_10_hash_seed_determinism(self):
        sealed = []
        for seed in ('1', '42'):
            out = self.root / ('seal-' + seed)
            environment = self.environment | {'PYTHONHASHSEED': seed}
            for args in (['seal', '--out', str(out), *self.live],
                         ['verify', '--closure', str(out), '--std-power-record-sha256', self.pin],
                         ['verify', '--closure', str(out), *self.live]):
                with self.subTest(seed=seed, mode=args[0], arg_count=len(args)):
                    self._run([sys.executable, '-B', str(SCRIPT), *args], environment)
            sealed.append((out / closure.MANIFEST).read_bytes())
        self.assertEqual(*sealed)

    def test_closure_requires_canonical_bytes_and_integrity(self):
        self._publish_fixture()
        path = self.out / closure.MANIFEST
        good = path.read_bytes()
        for raw, message in ((good + b'\n', 'Canonical closure'),
                             (good.replace(b'"release": "1.5"', b'"release":"1.5","release":"1.5"'),
                              'Duplicate JSON key'),
                             (good.replace(b'"release": "1.5"', b'"release": NaN'), 'Nonfinite JSON number')):
            with self.subTest(message=message):
                path.write_bytes(raw)
                self.verify(2, message)
        data = json.loads(good)
        data['pdk_sha256'] = WRONG_SHA
        write_json(path, data)
        self.verify(2, 'Closure manifest SHA-256')

    def test_lexical_and_normalized_symlink_guards_and_output_overlap(self):
        pdk, link = self.paths['pdk'], self.root / 'link'
        link.symlink_to(pdk, target_is_directory=True)
        for path in (link / '..' / 'output', self.root / 'missing' / '..' / 'link' / 'output'):
            self.seal(2, 'Symlink in artifact path', out=path)
        for path in (pdk / 'output', self.root, self.paths['tools_lock']):
            self.seal(2, 'must be separate', out=path)

    def test_rejects_replaced_entry_and_uses_captured_bytes_for_native_checks(self):
        path = self.paths['clkbuf_handoff'] / closure.HANDOFF
        original, saved = path.read_bytes(), self.root / 'original-manifest'
        open_file = os.open
        def swap(name, flags, *args, **kwargs):
            if name == path.name and not saved.exists():
                path.rename(saved)
                path.write_bytes(original)
            return open_file(name, flags, *args, **kwargs)
        with patch.object(closure.os, 'open', side_effect=swap):
            self.seal(2, 'path changed during capture')
        saved.replace(path)
        native = closure._verify_native
        def overwrite_after_capture(*captures):
            path.write_bytes(b'invalid replacement')
            return native(*captures)
        with patch.object(closure, '_verify_native', side_effect=overwrite_after_capture):
            self.seal()
        manifest = read_json(self.out / closure.MANIFEST)
        self.assertEqual(manifest['clkbuf_handoff_manifest_sha256'], sha256(original).hexdigest())
        self.verify(2, 'handoff-manifest.json', live=self.live)

    def test_driver_ast_spef_and_exact_power_totals(self):
        controller = self.paths['sram_ctrl_power']
        modes = ('corners', 'tt', 'modes', 'idle')
        total = read_json(controller)['corners']['tt']['modes']['idle']['characterized_w']['internal']
        self._reject_edits(((controller, ('sha256', 'routed_spef_result'), WRONG_SHA, 'routed_spef_result'),
                            (controller, ('driver_record_sha256',), WRONG_SHA, 'driver record SHA-256'),
                            (controller, (*modes, 'characterized_w', 'internal'), math.nextafter(total, math.inf),
                             'characterized internal'),
                            (controller, (*modes, 'clock_driver_w', 'internal'), True, 'finite number')))
        power = self.paths['driver_power_dir']
        record_path = power / closure.POWER_RECORD
        record = read_json(record_path)
        view = sorted(record['files'])[0]
        path = power / view
        changed = path.read_bytes().replace(b'cell (CLKBUF_X4)', b'cell (BUF_X4)')
        self.assertNotEqual(changed, path.read_bytes())
        path.write_bytes(changed)
        record['files'][view]['candidate_sha256'] = routed.digest(path)
        write_json(record_path, record)
        result = read_json(controller)
        result['driver_record_sha256'] = routed.digest(record_path)
        result['sha256']['clock_driver_power']['power-record.json'] = result['driver_record_sha256']
        result['sha256']['clock_driver_power'][view] = routed.digest(path)
        write_json(controller, result)
        self.seal(2, 'power payloads differ')

    def test_controller_power_map_requires_all_seven_digests(self):
        controller = self.paths['sram_ctrl_power']
        hashes = read_json(controller)['sha256']
        for field in ('standard_power', 'clock_driver_power'):
            good = hashes[field]
            liberty = next(name for name in good if name.endswith('.lib'))
            for name in ('power-record.json', liberty):
                self._reject_edits((
                    (controller, ('sha256', field), {key: value for key, value in good.items() if key != name}, field),
                    (controller, ('sha256', field), good | {name: WRONG_SHA}, field)))
            self._reject_edits(((controller, ('sha256', field), good | {'extra.lib': WRONG_SHA}, field),))

    def test_controller_power_rejects_cross_reading_drift(self):
        controller = self.paths['sram_ctrl_power']
        corners = read_json(controller)['corners']
        keys = ('corners', 'ff', 'modes', 'idle')
        row = corners['ff']['modes']['idle']
        delta = row['instance_switching_delta_w']
        renamed = dict(other=delta['buffer'], driver=delta['driver'])
        tt_logic = corners['tt']['modes']['idle']['controller_logic_w']
        changed_logic = row['controller_logic_w'] | {'internal': tt_logic['internal']}
        changed_logic['total'] = math.fsum(changed_logic[key] for key in ('internal', 'switching', 'leakage'))
        combined = {key: value + row['clock_driver_w'][key] for key, value in changed_logic.items()}
        changes = (
            ((*keys, 'operations', 'idle'), 7, 'Controller power ff/idle operations differs'),
            ((*keys, 'duration_ps'), row['duration_ps'] + 1, 'Controller power ff/idle duration_ps differs'),
            ((*keys, 'annotated_signal_pins'), row['annotated_signal_pins'] - 1, 'ff/idle annotated signal pins'),
            ((*keys, 'instance_switching_delta_w'), renamed, 'ff/idle instance switching inventory'),
            (keys, row | dict(controller_logic_w=changed_logic, characterized_w=combined),
             'Expected SS < TT < FF controller_logic_w internal power in idle'),
        )
        self._reject_edits((controller, path, value, message) for path, value, message in changes)
        message = 'Controller power ff/idle vcd_sha256 differs'
        self._edit(controller, (*keys, 'vcd_sha256'), WRONG_SHA)
        self.seal(2, message)
        self.assertFalse(self.out.exists())
        self._verify_rebound_power('sram_ctrl_power', controller, message)

    def test_counter4_timing_record_digest_is_required(self):
        counter = self.paths['counter4_power'] / 'result.json'
        self._reject_edits(((counter, ('timing_record_sha256',), WRONG_SHA, 'Counter4 timing record SHA-256'),))
        result = read_json(counter)
        del result['timing_record_sha256']
        write_json(counter, result)
        self.seal(2, 'Counter4 timing record SHA-256')

    def test_sram_liberty_is_parsed_even_with_matching_digests(self):
        key = 'sram_8x2'
        master, _, _ = closure.MEMBERS[key]
        member = self.paths[key]
        record = read_json(member / closure.RECORD)
        entry = record['files'][0]
        raw = b'NOT A LIBERTY FILE\n'
        entry['sha256'] = sha256(raw).hexdigest()
        write(member / 'published' / entry['filename'], raw)
        write_json(member / closure.RECORD, record)
        pipeline = read_json(member / closure.PIPELINE)
        record_sha = routed.digest(member / closure.RECORD)
        pipeline['record_sha256'] = record_sha
        for stage in ('publish', 'install', 'opensta'):
            pipeline['stages'][stage]['record_sha256'] = record_sha
        write_json(member / closure.PIPELINE, pipeline)
        installed = self.paths['pdk'] / resolve_member(master).data['library'] / 'liberty'
        write(installed / entry['filename'], raw)
        write_json(installed / 'record.json', record)
        self._refresh_digital_pdk_bindings()
        self.seal(2, 'invalid published Liberty')
        self._publish_fixture()
        self.verify(2, 'invalid published Liberty', live=self.live)

    def _refresh_digital_pdk_bindings(self):
        pdk = closure.capture_tree(self.paths['pdk'])
        digest = closure._hash(closure._canonical(pdk.hashes))
        for key in ('clkbuf_handoff', 'ctrl_spef_handoff'):
            self._edit(self.paths[key] / closure.HANDOFF, ('pdk_sha256',), digest)

    def test_sram_liberty_rejects_reversed_early_and_late_read_delays(self):
        self.seal()
        invalid = self.root / 'reversed-sram-timing'
        invalid.mkdir()
        # Build every downstream binding from the inverted publication.
        paths, pin, environment = build_fixture(invalid, reverse_sram_tt=True)
        live = [*fixture_args(paths), '--std-power-record-sha256', pin]
        rejected = invalid / 'closure'
        message = 'min delay exceeds max delay'
        with patch.dict(os.environ, environment):
            with self.subTest(command='seal'):
                self.seal(2, message, out=rejected, live=live)
                self.assertFalse(rejected.exists())
            with self.subTest(command='verify'):
                self.verify(2, message, live=live)

    def test_sram_publication_must_match_installed_pdk(self):
        key = 'sram_8x4'
        master, _, _ = closure.MEMBERS[key]
        installed = self.paths['pdk'] / resolve_member(master).data['library'] / 'liberty'
        filename = closure._member_views(master)['ss', 'max']
        library = installed / filename
        original = library.read_bytes()
        write(library, original + b'\n')
        self._refresh_digital_pdk_bindings()
        self.seal(2, 'installed Liberty SHA-256')
        write(library, original)
        self._edit(installed / 'record.json', ('freeze_sha256',), WRONG_SHA)
        self._refresh_digital_pdk_bindings()
        self.seal(2, 'installed publication record SHA-256')

    def test_sram_qualification_refuses_extra_status(self):
        pipeline = self.paths['sram_8x2'] / closure.PIPELINE
        self._reject_edits(((pipeline, ('stages', 'opensta', 'qualification', 'status'), 'fail',
                             "OpenSTA qualification: missing [], unexpected ['status']"),))

    def test_power_result_directories_require_exact_inventory(self):
        for key in ('counter4_power', 'sram_ctrl_power'):
            result = self.paths[key]
            folder = result if result.is_dir() else result.parent
            live = [*fixture_args(self.paths | {key: folder}), '--std-power-record-sha256', self.pin]
            for name in ('untracked.txt', 'empty'):
                with self.subTest(key=key, name=name):
                    extra = folder / name
                    extra.mkdir() if name == 'empty' else extra.write_text('untracked')
                    try:
                        self.seal(2, f"unexpected ['{name}']", live=live)
                    finally:
                        extra.rmdir() if extra.is_dir() else extra.unlink()
        self.seal(live=live)
        self.verify(live=live)

    def test_counter4_measurements_are_checked(self):
        counter = self.paths['counter4_power'] / 'result.json'
        measurement = ('measurements', 'tt', 'max')
        routed = (*measurement, 'routed')
        self._reject_edits((
            (counter, ('measurements',), {}, 'Counter4 measurement corners'),
            (counter, (*measurement, 'wire_corner'), 'high', 'Counter4 tt/max wire corner'),
            (counter, (*routed, 'power', 'w', 'switching'), -1, 'negative measurement'),
            (counter, (*routed, 'power', 'w', 'leakage'), True, 'expected a finite number'),
            (counter, (*routed, 'native_power_groups_w', 'Sequential', 'total'), 1, 'component sum'),
            (counter, (*routed, 'vcd_switching_bounds_w', 'counter_bit'), [1, 0], 'invalid bounds'),
            (counter, (*routed, 'native_capacitance_pf', 'clk', 'wire_pf'), [-.01, .01], 'invalid bounds'),
            (counter, (*measurement, 'routed_minus_placement', 'power', 'w', 'switching'), 0, 'delta w differs'),
            (counter, (*measurement, 'routed_minus_placement', 'capacitance_ff'), 0, 'capacitance delta differs'),
            (counter, ('tt_switching_over_wire_corners', 'min', 'typ', 'voltage_v'), 0, 'typical measurement'),
        ))
        original = counter.read_bytes()
        self.addCleanup(counter.write_bytes, original)
        counter.write_bytes(original.replace(b'1e-06', b'1e999', 1))
        self.seal(2, 'Nonfinite JSON number')

    def test_counter4_measurement_bounds_reconcile_with_power_and_capacitance(self):
        counter = self.paths['counter4_power'] / 'result.json'
        placement = ('measurements', 'ss', 'min', 'placement')
        self.seal()
        self.verify(live=self.live)
        for keys, value, message in (
            (('vcd_switching_bounds_w', 'counter_bit'), [0, 0], 'VCD switching differs from power'),
            (('native_capacitance_pf', 'clk', 'total_pf'), [0, 0], 'total capacitance differs'),
        ):
            with self.subTest(keys=keys):
                rejected = self.root / keys[-1]
                original = self._edit(counter, (*placement, *keys), value)
                try:
                    self.seal(2, message, out=rejected)
                    self.assertFalse(rejected.exists())
                    self.verify(2, message, live=self.live)
                finally:
                    counter.write_bytes(original)

    def test_counter4_detects_balanced_zero_design_power(self):
        counter = self.paths['counter4_power'] / 'result.json'
        keys = ('tt_switching_over_wire_corners', 'min', 'low')
        row = read_json(counter)[keys[0]][keys[1]][keys[2]]
        zeros = dict.fromkeys(row['power']['w'], 0)
        row.update(power=dict.fromkeys(row['power'], zeros),
                   native_power_groups_w=dict.fromkeys(row['native_power_groups_w'], zeros),
                   vcd_switching_bounds_w={'counter_bit': [0, 0]})
        self.seal()
        self._edit(counter, keys, row)
        rejected = self.root / 'zero-power'
        message = 'Counter4 tt/min switching sweep low: design power must be positive'
        self.seal(2, message, out=rejected)
        self.assertFalse(rejected.exists())
        self.verify(2, message, live=self.live)

    def test_counter4_rejects_vcd_bounds_inconsistent_with_activity_and_loads(self):
        readings = _counter_measurements()
        high = readings['tt_switching_over_wire_corners']['max']['high']
        keys = ('tt_switching_over_wire_corners', 'max', 'high')
        # Keep every OpenSTA power unit, group and component sum consistent.
        watts = dict(internal=Decimal('2e-6'), switching=Decimal('12e-6'), leakage=Decimal('1e-6'))
        watts['total'] = sum(watts.values())
        inflated = dict(high, power=counter_native.quantities(watts),
                        native_power_groups_w=dict(high['native_power_groups_w'], Sequential=watts, Total=watts),
                        vcd_switching_bounds_w={'counter_bit': [watts['switching']] * 2})
        low, upper = high['vcd_switching_bounds_w']['counter_bit']
        message = 'VCD switching bound differs from activity and total loads'
        self._reject_counter_capacitance_edits((
            (keys, score.json_value(inflated), message),
            ((*keys, 'vcd_switching_bounds_w', 'counter_bit'), [low/2, upper], message),
            ((*keys, 'vcd_switching_bounds_w', 'counter_bit'), [low, upper*2], message),
            (('activity', 'per_net', 'data', 'rises'), 31, 'data: invalid binary transition history'),
            (('activity', 'per_net', 'data'), dict(rises=31, falls=31, initial=0, final=0), message),
            (('activity', 'duration_s'), 128e-9, 'Counter4 VCD activity duration differs'),
        ))

    def test_counter4_rejects_rescaled_switching_with_doubled_duration(self):
        self.seal()
        counter = self.paths['counter4_power'] / 'result.json'
        result = read_json(counter)
        # Scale the switching bounds, power groups, unit conversions and deltas together.
        halved = _counter_measurements(switching_scale=Decimal('0.5'))
        halved['activity']['duration_s'] = 128e-9
        write_json(counter, result | halved)
        rejected = self.root / 'doubled-duration'
        message = 'Counter4 VCD activity duration differs'
        self.seal(2, message, out=rejected)
        self.assertFalse(rejected.exists())
        self.verify(2, message, live=self.live)

    def test_counter4_rejects_substituted_output_history_with_matching_power(self):
        self.seal()
        self.verify(live=self.live)
        counter = self.paths['counter4_power'] / 'result.json'
        result = read_json(counter)
        per_net = result['activity']['per_net']
        bit0, bit1, *_ = COUNTER_OUTPUT_NETS
        per_net[bit0] = per_net[bit1].copy()
        # Recompute switching bounds, power groups, unit conversions and deltas for every row.
        write_json(counter, result | _counter_measurements(per_net=per_net))
        rejected = self.root / 'substituted-output-history'
        message = f'Counter4 VCD activity q[0] on {bit0} summary differs'
        self.seal(2, message, out=rejected)
        self.assertFalse(rejected.exists())
        self.verify(2, message, live=self.live)

    def test_counter4_requires_consistent_output_net_coverage(self):
        placement = ('measurements', 'ss', 'min', 'placement')
        routed = ('measurements', 'tt', 'max', 'routed')
        sweep = ('tt_switching_over_wire_corners', 'min', 'high')
        pins = ('coverage', 'pins_by_net')
        bit0, bit1, *_ = COUNTER_OUTPUT_NETS
        measurements = _counter_measurements()['measurements']
        mapping = measurements['ss']['min']['placement']['coverage']['pins_by_net']
        routed_bounds = measurements['tt']['max']['routed']['vcd_switching_bounds_w']
        swapped = mapping | {bit0: mapping[bit1], bit1: mapping[bit0]}
        self._reject_counter_capacitance_edits((
            ((*placement, 'coverage'), {}, 'placement coverage.pins_by_net: expected a JSON object'),
            ((*routed, *pins, bit0), ['counter_bit/Q0'], "Counter4 output pins: missing ['q[0]']"),
            ((*routed, *pins, bit1), ['q[0]', *mapping[bit1]], 'duplicate output pin q[0]'),
            ((*sweep, *pins), swapped, 'sweep high Counter4 output pin mapping differs'),
            ((*placement, *pins, 'data'), ['counter_bit/Q', 'counter_bit/renamed'],
             'placement Counter4 pin coverage differs'),
            ((*routed, 'vcd_switching_bounds_w'), {'renamed': routed_bounds['counter_bit']},
             'routed VCD instance inventory'),
        ))

    def test_counter4_requires_external_load_on_both_output_pin_bounds(self):
        counter = self.paths['counter4_power'] / 'result.json'
        result = read_json(counter)
        write_json(counter, result | _counter_measurements(output_pin_pf=(.004, .006)))
        self.seal()
        self.verify(live=self.live)
        for bounds in ((0, 0), (0, .004)):
            with self.subTest(pin_pf=bounds):
                # Recompute switching bounds, power groups, unit conversions and deltas for every row.
                write_json(counter, result | _counter_measurements(output_pin_pf=bounds))
                rejected = self.root / 'missing-output-load'
                message = f'{COUNTER_OUTPUT_NETS[0]}: pin capacitance below Counter4 external load of 0.004 pF'
                self.seal(2, message, out=rejected)
                self.assertFalse(rejected.exists())
                # Bind the sealed manifest to the altered receipt before live verification.
                manifest = dict(self.manifest, counter4_power_sha256=routed.digest(counter))
                del manifest['manifest_sha256']
                manifest['manifest_sha256'] = sha256(closure._canonical(manifest)).hexdigest()
                forged = self.root / f'forged-output-load-{bounds[1]}'
                closure._publish(forged, manifest)
                self._invoke(['verify', '--closure', str(forged), *self.live], 2, message)

    def test_counter4_rejects_invalid_vcd_window_and_histories(self):
        self._reject_counter_capacitance_edits((
            (('activity', 'interval_ps'), [2000, 66000], 'interval must span 32 clock cycles from zero'),
            (('activity', 'clock_period_ps'), 4000, 'clock period: expected integer 2000'),
            (('activity', 'clock_cycles'), 16, 'clock cycles: expected integer 32'),
            (('activity', 'per_net', 'clk'), dict(rises=0, falls=0, initial=0, final=0),
             'clk: invalid binary transition history'),
            (('activity', 'per_net', 'clk'), dict(rises=31, falls=31, initial=0, final=0), 'clock summary differs'),
            (('activity', 'per_net', 'data'), dict(rises=0, falls=64, initial=0, final=0),
             'data: invalid binary transition history'),
            (('activity', 'per_net', 'data', 'initial'), True, 'data: expected binary endpoints'),
            (('activity', 'per_net', COUNTER_OUTPUT_NETS[0]), dict(rises=16, falls=16, initial=1, final=1),
             f'Counter4 VCD activity q[0] on {COUNTER_OUTPUT_NETS[0]} summary differs'),
        ))

    def _reject_counter_capacitance_edits(self, edits):
        counter = self.paths['counter4_power'] / 'result.json'
        self.seal()
        self.verify(live=self.live)
        for index, (keys, value, message) in enumerate(edits):
            with self.subTest(keys=keys, message=message):
                original = self._edit(counter, keys, value)
                try:
                    rejected = self.root / f'invalid-capacitance-{index}'
                    self.seal(2, message, out=rejected)
                    self.assertFalse(rejected.exists())
                    self.verify(2, message, live=self.live)
                finally:
                    counter.write_bytes(original)

    def test_counter4_reconciles_spef_totals(self):
        low = ('routed_spef', 'low', 'wire_capacitance')
        placement = ('placement_spef', 'wire_capacitance')
        self._reject_counter_capacitance_edits((
            ((*low, 'total_f'), 0, 'Counter4 low SPEF: total_f capacitance differs'),
            ((*placement, 'total_ff'), 0, 'Counter4 placement SPEF: total_ff capacitance differs'),
            ((*low, 'incident_total_ff'), 0, 'Counter4 low SPEF: incident_total_ff capacitance differs'),
            ((*placement, 'incident_total_ff'), 0, 'Counter4 placement SPEF: incident_total_ff capacitance differs'),
            ((*low, 'ground_by_net_f', 'clk'), 0, 'Counter4 low SPEF: ground_f net sum differs'),
            ((*placement, 'ground_by_net_f', 'data'), 0, 'Counter4 placement SPEF: ground_f net sum differs'),
            ((*low, 'ground_by_net_f', 'data'), -1.3e-15, 'ground_by_net_f data: negative capacitance'),
            ((*low, 'ground_by_net_f', 'data'), True, 'ground_by_net_f data: expected a finite number'),
        ))

    def test_counter4_rejects_reversed_spef_corners_with_matching_deltas(self):
        counter = self.paths['counter4_power'] / 'result.json'
        self.seal()
        self.verify(live=self.live)
        result = read_json(counter)
        wires = result['routed_spef']
        wires['low']['wire_capacitance'], wires['high']['wire_capacitance'] = (
            wires['high']['wire_capacitance'], wires['low']['wire_capacitance'])
        for corner, delta in (('ff', -2), ('ss', -6)):
            for row in result['measurements'][corner].values():
                row['routed_minus_placement']['capacitance_ff'] = delta
        write_json(counter, result)
        rejected = self.root / 'reversed-corners'
        message = 'Counter4 routed SPEF: ground capacitance for clk decreases from low to typ'
        self.seal(2, message, out=rejected)
        self.assertFalse(rejected.exists())
        self.verify(2, message, live=self.live)

    def test_counter4_rejects_zero_routed_capacitance_with_matching_deltas(self):
        counter = self.paths['counter4_power'] / 'result.json'
        self.seal()
        self.verify(live=self.live)
        original = counter.read_bytes()
        for zero_ground, message in (
            (True, 'ground capacitance for clk must be positive at typ'),
            (False, 'coupling capacitance must be positive at typ'),
        ):
            with self.subTest(zero_ground=zero_ground):
                result = json.loads(original)
                placement_ff = result['placement_spef']['wire_capacitance']['total_ff']
                for wire in result['routed_spef'].values():
                    caps = wire['wire_capacitance']
                    if zero_ground:
                        caps.update(ground_f=0, ground_by_net_f=dict.fromkeys(caps['ground_by_net_f'], 0))
                    ff = caps['ground_f'] * 1e15
                    caps.update(coupling_f=0, total_f=caps['ground_f'], total_ff=ff, incident_total_ff=ff)
                for corner, wire in closure.counter_inputs.CELL_WIRE.items():
                    ff = result['routed_spef'][wire]['wire_capacitance']['total_ff']
                    for row in result['measurements'][corner].values():
                        row['routed_minus_placement']['capacitance_ff'] = ff - placement_ff
                try:
                    write_json(counter, result)
                    rejected = self.root / f'zero-routed-{zero_ground}'
                    self.seal(2, message, out=rejected)
                    self.assertFalse(rejected.exists())
                    self.verify(2, message, live=self.live)
                finally:
                    counter.write_bytes(original)

    def test_counter4_requires_same_placement_nets_and_zero_coupling(self):
        counter = self.paths['counter4_power'] / 'result.json'
        placement = ('placement_spef', 'wire_capacitance')
        original = read_json(counter)['placement_spef']['wire_capacitance']['ground_by_net_f']
        renamed = original | dict(phantom=original['clk'])
        del renamed['clk']
        # Keep the physical total at 22 fF while moving ground capacitance into coupling.
        ground = dict(clk=Decimal('7.4e-15'), data=Decimal('2.6e-15'))
        ground.update(dict.fromkeys(COUNTER_OUTPUT_NETS, Decimal('1e-15')))
        coupling = {('clk', 'data'): Decimal('8e-15')}
        coupled = closure.counter_inputs.Wires(None, None, {}, {}, ground, coupling).capacitance()
        self._reject_counter_capacitance_edits((
            ((*placement, 'ground_by_net_f'), renamed, 'Counter4 placement SPEF ground net inventory'),
            (placement, score.json_value(coupled), 'Counter4 placement SPEF: coupling capacitance must be zero'),
        ))

    def test_counter4_compares_routed_net_inventory_and_capacitance(self):
        counter = self.paths['counter4_power'] / 'result.json'
        low = ('routed_spef', 'low', 'wire_capacitance')
        original = read_json(counter)['routed_spef']['low']['wire_capacitance']['ground_by_net_f']
        # Preserve the ground sum in both cases.
        renamed = original | dict(other=original['data'])
        del renamed['data']
        swapped = original | dict(clk=original['data'], data=original['clk'])
        # Keep the physical total at 16 fF and the ground nets in order.
        ground = dict(clk=Decimal('7.4e-15'), data=Decimal('1.3e-15'))
        ground.update(dict.fromkeys(COUNTER_OUTPUT_NETS, Decimal('1e-15')))
        coupling = {('clk', 'data'): Decimal('3.3e-15')}
        coupled = closure.counter_inputs.Wires(None, None, {}, {}, ground, coupling).capacitance()
        self._reject_counter_capacitance_edits((
            ((*low, 'ground_by_net_f'), renamed, 'Counter4 routed SPEF low/typ ground net inventory'),
            ((*low, 'ground_by_net_f'), swapped, 'ground capacitance for data decreases from low to typ'),
            (low, score.json_value(coupled), 'coupling capacitance decreases from low to typ'),
        ))

    def test_counter4_binds_placement_wire_loads_to_each_net(self):
        counter = self.paths['counter4_power'] / 'result.json'
        keys = ('placement_spef', 'wire_capacitance', 'ground_by_net_f')
        result = read_json(counter)
        ground = result[keys[0]][keys[1]][keys[2]]
        swapped = ground | dict(clk=ground['data'], data=ground['clk'])
        placement = ('measurements', 'ss', 'min', 'placement', 'native_capacitance_pf')
        high = _placement_loads()['data']
        high['wire_pf'][1] = .003
        high['total_pf'][1] = .007
        self._reject_counter_capacitance_edits((
            (keys, swapped, 'placement clk: wire capacitance differs from SPEF ground'),
            ((*placement, 'data'), high, 'placement data: wire capacitance differs from SPEF ground'),
        ))

        # The same inventory and total remain valid with the matching OpenSTA readings.
        result.update(_counter_measurements(swapped_placement=True))
        write_json(counter, result)
        out = self.root / 'swapped-placement'
        self.seal(out=out)
        self._invoke(['verify', '--closure', str(out), *self.live], 0)

    def test_counter4_requires_all_native_loads_in_measurements_and_sweep(self):
        loads = _placement_loads()
        missing = {net: load for net, load in loads.items() if net != 'data'}
        extra = loads | {'other': loads['data']}
        placement = ('measurements', 'tt', 'max', 'placement', 'native_capacitance_pf')
        routed = ('measurements', 'ss', 'min', 'routed', 'native_capacitance_pf')
        sweep = ('tt_switching_over_wire_corners', 'min', 'high', 'native_capacitance_pf')
        self._reject_counter_capacitance_edits((
            (placement, missing, "native load net inventory: missing ['data']"),
            (routed, extra, "native load net inventory: missing [], unexpected ['other']"),
            (sweep, missing, "native load net inventory: missing ['data']"),
        ))

    def test_counter4_rejects_zero_native_loads_with_positive_switching(self):
        zeroed = dict.fromkeys(_placement_loads(), dict.fromkeys(('pin_pf', 'wire_pf', 'total_pf'), [0, 0]))
        placement = ('measurements', 'tt', 'max', 'placement', 'native_capacitance_pf')
        routed = ('measurements', 'ss', 'max', 'routed', 'native_capacitance_pf')
        self._reject_counter_capacitance_edits((
            (placement, zeroed, 'placement clk: wire capacitance differs from SPEF ground'),
            (routed, zeroed, 'routed: positive switching power requires a positive total load'),
        ))

    def test_counter4_binds_routed_wire_loads_to_selected_spef(self):
        rows = _counter_measurements()['tt_switching_over_wire_corners']['max']
        low, high = (rows[wire]['native_capacitance_pf'] for wire in ('low', 'high'))
        pin_only = {net: dict(pin_pf=row['pin_pf'], wire_pf=[0, 0], total_pf=row['pin_pf'])
                    for net, row in high.items()}
        # Preserve both wire sums while moving coupling to a net already at its maximum.
        shifted = high | {net: dict(row, wire_pf=[value + delta for value in row['wire_pf']],
                                    total_pf=[value + delta for value in row['total_pf']])
                          for net, row, delta in (('clk', high['clk'], .0005), ('data', high['data'], -.0005))}
        routed = ('measurements', 'ss', 'max', 'routed', 'native_capacitance_pf')
        sweep = ('tt_switching_over_wire_corners', 'max', 'high', 'native_capacitance_pf')
        self._reject_counter_capacitance_edits((
            (sweep, low, 'sweep high: wire capacitance sum differs from SPEF incident total'),
            (routed, low, 'routed: wire capacitance sum differs from SPEF incident total'),
            (routed, pin_only, 'routed clk: wire capacitance outside SPEF ground and coupling bounds'),
            (routed, shifted, 'routed clk: wire capacitance outside SPEF ground and coupling bounds'),
        ))

    def test_counter4_rejects_wire_capacitance_transfer_between_nets(self):
        self.seal()
        self.verify(live=self.live)
        counter = self.paths['counter4_power'] / closure.RESULT
        result = read_json(counter)
        rows = result['tt_switching_over_wire_corners']['max']
        loads = rows['high']['native_capacitance_pf']
        # Move one mutual capacitor while preserving the incident sum and per-net bounds.
        for net, delta_pf in (('clk', -.0043), ('out0', .0043)):
            for field in ('wire_pf', 'total_pf'):
                loads[net][field] = [value + delta_pf for value in loads[net][field]]
        rows['high'] = score.json_value(_counter_reading('tt', loads, result['activity']['per_net']))
        write_json(counter, result)

        rejected = self.root / 'transferred-wire-load'
        message = 'Counter4 tt/max switching sweep high clk: wire capacitance differs for the same SPEF'
        self.seal(2, message, out=rejected)
        self.assertFalse(rejected.exists())
        self._verify_rebound_power('counter4_power', counter, message)

    def _transfer_counter4_high_coupling(self, shifts):
        result = read_json(self.paths['counter4_power'] / closure.RESULT)
        activity = result['activity']['per_net']
        sweep = result['tt_switching_over_wire_corners']
        loads = sweep['max']['high']['native_capacitance_pf']
        for net, delta_pf in shifts:
            for field in ('wire_pf', 'total_pf'):
                loads[net][field] = [value + delta_pf for value in loads[net][field]]
        for view in closure.counter_inputs.VIEWS:
            row = result['measurements']['ss'][view]
            routed = _counter_reading('ss', loads, activity)
            placement = _counter_reading('ss', row['placement']['native_capacitance_pf'], activity)
            row['routed'] = score.json_value(routed)
            row['routed_minus_placement']['power'] = score.json_value(counter_compare(routed, placement))
            sweep[view]['high'] = score.json_value(_counter_reading('tt', loads, activity))
        return result

    def test_counter4_rejects_coupling_disappearing_across_wire_corners(self):
        self.seal()
        self.verify(live=self.live)
        counter = self.paths['counter4_power'] / closure.RESULT
        result = self._transfer_counter4_high_coupling((('clk', -.0043), ('out0', .0043)))
        write_json(counter, result)
        rejected = self.root / 'disappearing-coupling'
        message = 'Counter4 typ/high clk: incident coupling capacitance decreases'
        self.seal(2, message, out=rejected)
        self.assertFalse(rejected.exists())
        self._verify_rebound_power('counter4_power', counter, message)

    def test_counter4_rejects_coupling_growth_above_design_increase(self):
        # Both donor nets still gain coupling, but out0 gains 1.6 fF of the 1.1 fF design increase.
        result = self._transfer_counter4_high_coupling((('clk', -.0008), ('data', -.0008), ('out0', .0016)))
        message = 'Counter4 typ/high out0: incident coupling capacitance grows beyond the design increase'
        with self.assertRaisesRegex(ValueError, message):
            closure._counter_power_totals(result)

    def test_counter4_compares_both_wire_bound_endpoints(self):
        result = _counter_measurements()
        sweep = result['tt_switching_over_wire_corners']['min']['low']
        routed = result['measurements']['ss']['max']['routed']
        changes = (
            (('tt_switching_over_wire_corners', 'min', 'low'), sweep, 0, -2e-8),
            (('measurements', 'ss', 'max', 'routed'), routed, 1, 2e-8),
        )
        edits = []
        for keys, reading, endpoint, delta in changes:
            load = reading['native_capacitance_pf']['clk']
            # Only one endpoint drifts, within the allowance for the overall SPEF sum.
            for field in ('wire_pf', 'total_pf'):
                load[field][endpoint] += delta
            edits.append(((*keys, 'native_capacitance_pf', 'clk'), load,
                          'clk: wire capacitance differs for the same SPEF'))
        self._reject_counter_capacitance_edits(edits)

    def test_counter4_rejects_pin_load_drift_at_fixed_cell_view(self):
        rows = _counter_measurements()['tt_switching_over_wire_corners']['max']
        high = rows['high']['native_capacitance_pf']['data']
        low = rows['low']['native_capacitance_pf']['data']
        placement = _placement_loads()['data']
        # Preserve the wire loads and keep total = pin + wire at each bound.
        unloaded = dict(high, pin_pf=[0, 0], total_pf=high['wire_pf'])
        upper = dict(low, pin_pf=[low['pin_pf'][0], .005], total_pf=[low['total_pf'][0], low['wire_pf'][1] + .005])
        lower = dict(placement, pin_pf=[0, placement['pin_pf'][1]],
                     total_pf=[placement['wire_pf'][0], placement['total_pf'][1]])
        loads = ('native_capacitance_pf', 'data')
        sweep = 'tt_switching_over_wire_corners'
        self._reject_counter_capacitance_edits((
            ((sweep, 'max', 'high', *loads), unloaded, 'sweep high/typ data: pin capacitance differs'),
            ((sweep, 'min', 'low', *loads), upper, 'sweep low/typ data: pin capacitance differs'),
            (('measurements', 'ss', 'min', 'placement', *loads), lower,
             'ss/min routed/placement data: pin capacitance differs'),
        ))

    def test_counter4_accepts_pin_load_report_rounding(self):
        counter = self.paths['counter4_power'] / 'result.json'
        keys = ('tt_switching_over_wire_corners', 'max', 'high')
        result = _counter_measurements()
        loads = result[keys[0]][keys[1]][keys[2]]['native_capacitance_pf']
        high = loads['data']
        # Advance the upper pin and wire readings by one single-precision step each.
        upper = .004000000655651
        wire_upper = high['wire_pf'][1] + 2**-31
        loads['data'] = dict(pin_pf=[high['pin_pf'][0], upper], wire_pf=[high['wire_pf'][0], wire_upper],
                             total_pf=[high['total_pf'][0], wire_upper + upper])
        row = score.json_value(_counter_reading('tt', loads, result['activity']['per_net']))
        low, high = row['vcd_switching_bounds_w']['counter_bit']
        self.assertLess(low, high)
        self._edit(counter, keys, row)
        self.seal()
        self.verify(live=self.live)

    def test_counter4_native_component_sum_matches_producer_rounding(self):
        result = _counter_measurements()
        caps = result['routed_spef']['typ']['wire_capacitance']
        spef = (caps['total_ff'], Decimal(str(caps['coupling_f'])), caps['ground_by_net_f'],
                Decimal(str(caps['incident_total_ff'])))
        for offset, accepted in ((Decimal('1e-11'), True), (Decimal('3e-11'), False)):
            with self.subTest(offset=offset):
                row = _counter_measurements()['measurements']['tt']['max']['routed']
                watts = {key: Decimal(str(value)) for key, value in row['power']['w'].items()}
                watts['total'] += offset
                row['power'] = score.json_value(counter_native.quantities(watts))
                for group in ('Sequential', 'Total'):
                    row['native_power_groups_w'][group] = row['power']['w']
                printed = ' '.join(f'{value:.{power.POWER_DIGITS}e}' for value in watts.values())
                report = f'Power Power Power Power (Watts)\n{printed} counter_bit\n'
                if accepted:
                    power.power_table(report, instances=True)
                    self.assertEqual(closure._counter_measurement(row, 'tt', 'Counter4', spef), watts)
                else:
                    with self.assertRaisesRegex(ValueError, 'component sum'):
                        power.power_table(report, instances=True)
                    with self.assertRaisesRegex(ValueError, 'component sum'):
                        closure._counter_measurement(row, 'tt', 'Counter4', spef)

    def test_counter4_native_group_sum_checks_report_rounding(self):
        result = _counter_measurements()
        row = result['measurements']['tt']['max']['routed']
        caps = result['routed_spef']['typ']['wire_capacitance']
        spef = (caps['total_ff'], Decimal(str(caps['coupling_f'])), caps['ground_by_net_f'],
                Decimal(str(caps['incident_total_ff'])))
        watts = closure._counter_measurement(row, 'tt', 'Counter4', spef)
        group = row['native_power_groups_w']['Sequential']
        group.update({key: float(watts[key] + Decimal('1e-11')) for key in ('switching', 'total')})
        self.assertEqual(closure._counter_measurement(row, 'tt', 'Counter4', spef), watts)

        group.update({key: float(watts[key] + Decimal('2e-11')) for key in ('switching', 'total')})
        with self.assertRaisesRegex(ValueError, 'switching group sum'):
            closure._counter_measurement(row, 'tt', 'Counter4', spef)
