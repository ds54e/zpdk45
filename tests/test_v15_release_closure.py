# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the closure with synthetic producer receipts and real handoff readers."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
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

from checks.digital.sram_ctrl import physical, routed_power, routed_spef
from generators.digital.library import LIBERTY_PATH
from generators.digital.rcx import routed
from generators.klayout.manifest import executable
from tests import test_clkbuf_handoff, test_sram_ctrl_spef_handoff
from tools import clkbuf_handoff, v15_release_closure as closure

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'tools/v15_release_closure.py'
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


def _write_power(directory, parents, **metadata):
    files = {}
    for name, raw in parents.items():
        candidate = raw.replace(b'\n}', b'\n  power_lut_template (test) {}\n}', 1)
        if candidate == raw:
            raise AssertionError(f'No library group found in {name}')
        write(directory / name, candidate)
        files[name] = dict(timing_sha256=sha256(raw).hexdigest(), candidate_sha256=sha256(candidate).hexdigest())
    record = directory / 'power-record.json'
    write_json(record, dict(schema=1, files=files, **metadata))
    return routed.digest(record), {name: row['candidate_sha256'] for name, row in files.items()}


def _digital_handoffs(paths, environment):
    """Reuse the synthetic route builder, binding it to the real checkout and native readers."""
    clock = test_clkbuf_handoff.ClkbufHandoffTests
    clock.setUpClass()
    source_reader = test_sram_ctrl_spef_handoff.HandoffTests()
    native_sources = (physical.functional.CONTROLLER, physical.functional.SDC)
    native_rating = physical.validate_rating
    openroad = Path(executable('openroad'))
    if not openroad.is_file():
        bin_dir = paths['pdk'].parent / 'fixture-tools' / 'bin'
        openroad = bin_dir / 'openroad'
        write(openroad, b'OpenROAD fixture identity only\n')
        environment['TOOLS_PREFIX'] = str(bin_dir.parent)

    with ExitStack() as stack:
        stack.callback(source_reader.doCleanups)
        source_reader.setUp()
        pdk, kit, route = source_reader.pdk, source_reader.kit, source_reader.route
        timing = clock.timing
        record_path = pdk / LIBERTY_PATH / 'record.json'
        record = read_json(record_path)
        base = {}
        for name, row in record['files'].items():
            base[name] = f'library ({Path(name).stem}) {{\n  cell (INV_X1) {{}}\n}}\n'.encode('ascii')
            write(pdk / LIBERTY_PATH / name, base[name])
            row['sha256'] = sha256(base[name]).hexdigest()
        write_json(record_path, record)
        shutil.copytree(pdk / LIBERTY_PATH, kit / LIBERTY_PATH, dirs_exist_ok=True)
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
        write_json(qualification, dict(
            master=physical.DRIVER, wire_ff=physical.WIRE_LIMIT_FF,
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
            name: routed.digest(kit / name) for name in source_reader.result['sha256']['liberty']
        })
        for corner, cap in zip(routed_spef.CORNERS, (1.25, 2.25, 3.25), strict=True):
            source_reader.write_corner(corner, cap)
        closure.spef_handoff.export_handoff(source_reader.raw, paths['ctrl_spef_handoff'], pdk)
        clkbuf_handoff.export_handoff(clkbuf_source, paths['clkbuf_handoff'], pdk)
        shutil.copytree(pdk, paths['pdk'])

    standard = _write_power(paths['std_power_dir'], base, scope='production', cells=closure.FINAL_CELLS,
                            timing_record_sha256=routed.digest(paths['pdk'] / LIBERTY_PATH / 'record.json'))
    driver = _write_power(paths['driver_power_dir'], timing, master=physical.DRIVER,
                          qualification_sha256=routed.digest(qualification))
    return standard, driver


def _write_routed_power(paths, standard, driver):
    std_sha, std_views = standard
    driver_sha, driver_views = driver
    manifest = read_json(paths['ctrl_spef_handoff'] / 'handoff-manifest.json')
    write_json(paths['counter4_power'] / 'result.json', dict(
        schema_version=1, status='pass', top='counter4', power_record_sha256=std_sha,
        timing_record_sha256=routed.digest(paths['pdk'] / LIBERTY_PATH / 'record.json'),
        candidate_liberties_sha256=std_views))
    corners = {}
    for corner, label in routed_power.WIRE_CORNER.items():
        logic = dict(internal=0.1, switching=0.2, leakage=0.3, total=0.6)
        clock = dict(internal=0.2, switching=0.3, leakage=0.4, total=0.9)
        combined = {key: value + clock[key] for key, value in logic.items()}
        deltas = {'buffer': dict(opensta_w=0.1, independent_w=0.11), 'driver': dict(opensta_w=0.2, independent_w=0.19)}
        modes = {mode: dict(controller_logic_w=logic, clock_driver_w=clock, characterized_w=combined,
                            instance_switching_delta_w=deltas,
                            switching_delta_w=math.fsum(row['opensta_w'] for row in deltas.values()),
                            independent_delta_w=math.fsum(row['independent_w'] for row in deltas.values()))
                 for mode in physical.functional.MODES}
        corners[corner] = dict(spef_corner=label, spef_sha256=manifest['corner_spef_sha256'][label], modes=modes)
    write_json(paths['sram_ctrl_power'], dict(
        status='pass', power_record_sha256=std_sha, driver_record_sha256=driver_sha, corners=corners,
        sha256=dict(standard_power=std_views | {'power-record.json': std_sha},
                    clock_driver_power=driver_views | {'power-record.json': driver_sha},
                    clock_driver_qualification=manifest['clock_driver_qualification_sha256'],
                    routed_spef_result=manifest['spef_result_sha256'], tool_lock=routed.digest(paths['tools_lock']))))


def _write_member(root, master, shards, cases, path_queries):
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
    entries = []
    for (corner, view), name in closure._member_views(master).items():
        raw = f'library ({Path(name).stem}) {{}}\n'.encode('ascii')
        write(root / 'published' / name, raw)
        entries.append(dict(corner=corner, view=view, filename=name, sha256=sha256(raw).hexdigest()))
    write_json(root / closure.RECORD, dict(schema='zpdk45-sram-liberty-v2', provenance='measured', master=master,
                                          freeze_sha256=freeze, collection_sha256=collection_sha, files=entries))
    record_sha = routed.digest(root / closure.RECORD)
    qualification = dict(master=master, liberty_views=6, path_queries=path_queries, negative_controls=2,
                         opensta_version='3.1.0', diagnostics={'warnings': []})
    stages = dict(reduce=dict(freeze_sha256=freeze, collection_sha256=collection_sha, **coverage),
                  publish=dict(freeze_sha256=freeze, collection_sha256=collection_sha, record_sha256=record_sha),
                  install=dict(legacy_verified=True, record_sha256=record_sha),
                  opensta=dict(record_sha256=record_sha, qualification=qualification))
    for stage in stages.values():
        stage['status'] = 'pass'
    write_json(root / closure.PIPELINE, dict(schema_version=1, status='pass', mode='run', master=master,
                                            freeze_sha256=freeze, collection_sha256=collection_sha,
                                            record_sha256=record_sha, stages=stages))


def build_fixture(root):
    """Build portable synthetic input trees and return the CLI options and tool environment."""
    paths = {name: root / name.replace('_', '-') for name in closure.INPUTS}
    paths.update(tools_lock=root / 'tools.lock.json', sram_ctrl_power=root / 'controller' / 'result.json')
    shutil.copyfile(routed_spef.TOOL_LOCK, paths['tools_lock'])
    environment = os.environ.copy()
    standard, driver = _digital_handoffs(paths, environment)
    _write_routed_power(paths, standard, driver)
    queries = {'sram_8x2': 480, 'sram_8x4': 768}
    for name, (master, shards, cases) in closure.MEMBERS.items():
        _write_member(paths[name], master, shards, cases, queries[name])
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

    def _publish_fixture(self):
        closure._publish(self.out, self.manifest)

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
        self.verify(2, 'Sealed standard-cell power record pin')
        self.verify(2, 'Sealed standard-cell power record pin', live=fixture_args(self.paths))
        self.verify(2, 'Sealed standard-cell power record pin', live=['--std-power-record-sha256', WRONG_SHA])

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
        self._reject_edits((
            (self.paths['clkbuf_handoff'] / closure.HANDOFF, ('qualification_sha256',), WRONG_SHA,
             'Clock driver handoff qualification SHA-256'),
            (self.paths['driver_power_dir'] / closure.POWER_RECORD, ('qualification_sha256',), WRONG_SHA,
             'Power-view qualification SHA-256'),
            (self.paths['ctrl_spef_handoff'] / closure.HANDOFF, ('clock_driver_qualification_sha256',), WRONG_SHA,
             'Controller SPEF qualification SHA-256'),
            (self.paths['sram_ctrl_power'], ('sha256', 'clock_driver_qualification'), WRONG_SHA,
             'SRAM controller routed power clock_driver_qualification'),
        ))

    def test_05_standard_power_pin_and_both_routed_receipts(self):
        self.assertEqual(closure.POWER_RECORD_SHA256,
                         '0bd4ae77cc3e0249c4eabcb166a84d4ee933dcf399932b0f3ecd26b1ce65cb1b')
        self.seal(2, 'Standard-cell power record SHA-256', live=fixture_args(self.paths))
        self._reject_edits((
            (self.paths['counter4_power'] / 'result.json', ('power_record_sha256',), WRONG_SHA,
             'Counter4 power record SHA-256'),
            (self.paths['sram_ctrl_power'], ('power_record_sha256',), WRONG_SHA,
             'SRAM controller power record SHA-256'),
        ))
        record = self.paths['std_power_dir'] / 'power-record.json'
        raw = record.read_bytes()
        record.write_bytes(raw[:-1] + b' ')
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
        run = subprocess.run(args, cwd=self.root, env=self.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout.splitlines()[-1]),
                         [['tools.lock.json', closure.FILE_FLAGS | os.O_CLOEXEC]])

    def test_07_both_sram_members_require_complete_passing_receipts(self):
        member = self.paths['sram_8x2']
        pipeline = member / closure.PIPELINE
        self._reject_edits((
            (member / closure.REDUCE, ('present_count',), 254, 'present_count'),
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
            (member / closure.COLLECTION, ('missing',), ['case'], 'collection missing'),
        ))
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
        self._reject_edits((
            (pipeline, ('schema_version',), True, 'pipeline schema version'),
            (pipeline, ('schema_version',), 1.0, 'pipeline schema version'),
            (self.paths['sram_8x2'] / closure.REDUCE, ('complete',), 1, 'incomplete coverage'),
            (self.paths['sram_8x2'] / closure.REDUCE, ('present_count',), True, 'present_count'),
        ))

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
            with self.assertRaisesRegex(ValueError, 'staging entry changed'):
                self._publish_fixture()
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
                    run = subprocess.run([sys.executable, '-B', str(SCRIPT), *args], cwd=self.root, env=environment,
                                         capture_output=True, text=True, timeout=30)
                    self.assertEqual(run.returncode, 0, run.stderr)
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
        pdk = self.paths['pdk']
        link = self.root / 'link'
        link.symlink_to(pdk, target_is_directory=True)
        for path in (link / '..' / 'output', self.root / 'missing' / '..' / 'link' / 'output'):
            self.seal(2, 'Symlink in artifact path', out=path)
        for path in (pdk / 'output', self.root, self.paths['tools_lock']):
            self.seal(2, 'must be separate', out=path)

    def test_rejects_replaced_entry_and_uses_captured_bytes_for_native_checks(self):
        path = self.paths['clkbuf_handoff'] / closure.HANDOFF
        original = path.read_bytes()
        saved = self.root / 'original-manifest'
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
        row = read_json(controller)['corners']['tt']['modes']['idle']
        total = row['characterized_w']['internal']
        self._reject_edits((
            (controller, ('sha256', 'routed_spef_result'), WRONG_SHA, 'routed_spef_result'),
            (controller, ('driver_record_sha256',), WRONG_SHA, 'driver record SHA-256'),
            (controller, (*modes, 'characterized_w', 'internal'), math.nextafter(total, math.inf),
             'characterized internal'),
            (controller, (*modes, 'clock_driver_w', 'internal'), True, 'finite number'),
        ))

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
                    (controller, ('sha256', field), good | {name: WRONG_SHA}, field),
                ))
            self._reject_edits(((controller, ('sha256', field), good | {'extra.lib': WRONG_SHA}, field),))

    def test_counter4_timing_record_digest_is_required(self):
        counter = self.paths['counter4_power'] / 'result.json'
        self._reject_edits(((counter, ('timing_record_sha256',), WRONG_SHA, 'Counter4 timing record SHA-256'),))
        result = read_json(counter)
        del result['timing_record_sha256']
        write_json(counter, result)
        self.seal(2, 'Counter4 timing record SHA-256')
