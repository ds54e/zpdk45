# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise closure input validation and explicitly run the pinned native verifiers."""

from contextlib import redirect_stderr
from copy import deepcopy
from io import StringIO
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import v16_banked_io_closure as closure
from tools.shard_plan import canonical, parse_json, sha256


RETAINED_INPUTS = (
    ('placement', closure.ACTIVE / 'lef/IO_OUT_IO.lef'),
    ('placement', closure.ACTIVE / 'lef' / f'{closure.active.LIBRARY}.lef'),
    ('verilog', closure.ACTIVE / 'verilog/IO_UP.v'),
    ('verilog', Path('models.v')),
    ('verilog', closure.ACTIVE / 'verilog' / f'{closure.active.LIBRARY}.v'),
)


def pex_cli(out, paths):
    options = ('--liberty', '--characterization', '--extracted', '--sta')
    return ['--out', str(out), *(arg for option, path in zip(options, paths, strict=True)
                                 for arg in (option, str(path)))]


def load_tests(loader, tests, pattern):
    # Discovery stays tool-free. The explicit module or class runs the EDA stages.
    return loader.loadTestsFromTestCase(ClosureInputs) if pattern is not None else tests


class ClosureInputs(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))

    def test_strict_json(self):
        path = self.work / 'record.json'
        closure.write_json(path, {'value': 1.5, 'cell': 'IO_UP'})
        self.assertEqual(path.read_bytes(), b'{"cell":"IO_UP","value":1.5}\n')
        for payload, reason in (
            (b'{"cell":{"view":1,"view":2}}', 'duplicate JSON key'),
            (b'{"number":NaN}', 'non-finite JSON number'),
            (b'{"number":Infinity}', 'non-finite JSON number'),
            (b'{"number":-Infinity}', 'non-finite JSON number'),
            (b'{"number":1e400}', 'non-finite JSON number'),
            (b'{"cell":"\xff"}', 'invalid start byte'),
        ):
            with self.subTest(payload=payload):
                path.write_bytes(payload)
                with self.assertRaisesRegex(ValueError, reason):
                    closure.read_object(path)
        path.write_bytes(b'{"pass":true}\n')
        with self.assertRaises(ValueError):
            closure.write_json(path, {'invalid': float('nan')})
        self.assertEqual(path.read_bytes(), b'{"pass":true}\n')
        self.assertEqual(list(self.work.iterdir()), [path])

    def test_paths_rejected_before_resolution(self):
        target = self.work / 'actual'
        target.mkdir()
        link = self.work / 'linked'
        link.symlink_to(target, target_is_directory=True)
        dangling = self.work / 'dangling'
        dangling.symlink_to(self.work / 'missing')
        for path in (link, link / 'child', link / '..' / 'output', self.work / 'nonexistent/../linked/out', dangling):
            with self.subTest(path=path):
                with patch.object(Path, 'resolve', side_effect=AssertionError('resolved a symlink')):
                    with self.assertRaisesRegex(ValueError, 'symlink path component'):
                        closure.safe_path(path)
        stderr = StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(closure.main(['--out', str(link / 'child')]), 2)
        self.assertIn("symlink path component 'linked'", stderr.getvalue())
        self.assertFalse((target / 'child').exists())

    def test_partial_or_mixed_liberty_flags(self):
        out = self.work / 'out'
        for flags, diagnostic in (
            (['--liberty', 'part.lib'], 'real PEX mode requires all four Liberty input flags'),
            (['--characterization', 'char.json'], 'real PEX mode requires all four Liberty input flags'),
            (['--synthetic-compact-grid', '--liberty', 'both.lib'], 'not allowed with argument'),
        ):
            with self.subTest(flags=flags):
                stderr = StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
                    closure.main(['--out', str(out), *flags])
                self.assertEqual(failure.exception.code, 2)
                self.assertIn(diagnostic, stderr.getvalue())
                self.assertFalse(out.exists())

    def test_existing_pass_preserved_and_failed_run_never_published(self):
        out = self.work / 'out'
        out.mkdir()
        summary = out / 'closure-summary.json'
        closure.write_json(summary, {'status': 'pass'})
        with self.assertRaisesRegex(ValueError, 'empty directory'):
            closure.run(out)
        self.assertEqual(closure.read_object(summary), {'status': 'pass'})
        empty = self.work / 'empty'
        empty.mkdir()
        new = self.work / 'new'
        for destination in (empty, new):
            with self.subTest(destination=destination):
                with (patch.object(closure, 'stage_kit', return_value={}),
                      patch.object(closure, 'die_stage', side_effect=ValueError('first stage failed'))):
                    with self.assertRaisesRegex(ValueError, 'first stage failed'):
                        closure.run(destination)
                self.assertFalse((destination / 'closure-summary.json').exists())
        self.assertEqual(set(self.work.iterdir()), {out, empty})

    def test_master_byte_drift_and_ring_receipts(self):
        library = self.work / closure.ACTIVE
        for cell in closure.lib.ROLES:
            for view in closure.VIEWS:
                path = closure.view_file(library, cell, view)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(f'{cell} {view}'.encode('utf-8'))
        expected = closure.master_digests(library)
        rings = {
            'die': {'masters': closure.master_digests(library, ('gds', 'cdl'))},
            'placement': {'status': 'pass', 'active_digests': closure.master_digests(library, ('gds', 'lef'))},
            'verilog': {'status': 'pass', 'active_digests': closure.master_digests(library, closure.VERILOG_VIEWS)},
        }
        original = deepcopy(rings)
        closure.bridge.check_ring_integration_receipts(rings, expected)
        refused = closure.ring_controls(rings, expected)
        self.assertEqual(rings, original)
        self.assertEqual(refused, {
            'die_bidir_gds': 'die IO_BIDIR_IO gds: view digest mismatch',
            'placement_output_lef': 'placement IO_OUT_IO lef: view digest mismatch',
            'verilog_view_and_status': {
                'verilog': 'verilog IO_UP verilog: view digest mismatch',
                'status': 'verilog: ring receipt did not pass',
            },
            'die_four_masters': 'die IO_BIDIR_IO master digests: expected an object',
        })
        changed = closure.view_file(library, 'IO_UP', 'verilog')
        changed.write_bytes(changed.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'verilog IO_UP verilog: master digest drift'):
            closure.require_digests('verilog', expected, closure.master_digests(library, closure.VERILOG_VIEWS))

    def check_publication_refusal(self, diagnostic, *, before_snapshot=None, after_release=None):
        def verify(work, _kit, _expected):
            work.mkdir()
            result = {}
            if work.name in ('placement', 'verilog'):
                library = work / closure.ACTIVE
                views = ('gds', 'lef') if work.name == 'placement' else closure.VERILOG_VIEWS
                for cell in closure.lib.ROLES:
                    for view in views:
                        path = closure.view_file(library, cell, view)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(f'{cell} {view}'.encode())
                result['active_digests'] = closure.master_digests(library, views)
                combined = b'checked aggregate'
                for stage, relative in RETAINED_INPUTS:
                    if stage == work.name and not (work / relative).exists():
                        (work / relative).write_bytes(combined)
                pin = 'combined_lef_sha256' if work.name == 'placement' else 'combined_verilog_sha256'
                result[pin] = sha256(combined)
            if before_snapshot:
                before_snapshot(work)
            return result, {}, closure.file_digests(work)

        def certify(work, kit, *_args):
            work.mkdir()
            kit.mkdir()
            (kit / 'test.lib').write_bytes(b'installed Liberty')
            (work / 'earlier-kit').mkdir()
            status = work.parent / 'status'
            closure.status_row(status, 'liberty')
            selection = {closure.contract.RELEASE: closure.observe_selection(kit, status),
                         closure.EARLIER_RELEASE: dict(views=[], rows=[])}
            installed = {version: value['views'] for version, value in selection.items()}
            anchors = closure.contract.IoLibertyReleaseAnchors('test', sha256(b'lock'), b'{}', canonical(installed), {})
            report = closure.receipt(anchors, 'release_selection', selection)
            closure.write_json(work / 'release-selection.json', selection)
            verdict = closure.contract.IoLibertyReleaseVerdict(0, 'ok')
            return SimpleNamespace(anchors=anchors, reports={'release_selection': report}), verdict, 'test.lib'

        def release_stage(work, *args):
            result = certify(work, *args)
            if after_release:
                after_release(work)
            return result

        out = Path(self.enterContext(TemporaryDirectory(dir=self.work))) / 'out'
        stderr = StringIO()
        with (patch.object(closure, 'stage_kit', return_value={}),
              patch.object(closure, 'die_stage', verify),
              patch.object(closure, 'openroad_stage', verify),
              patch.object(closure, 'verilog_stage', verify),
              patch.object(closure, 'verilog_readback', return_value={}),
              patch.object(closure, 'release_stage', release_stage),
              redirect_stderr(stderr)):
            self.assertEqual(closure.main(['--out', str(out)]), 1, stderr.getvalue())
        self.assertIn(diagnostic, stderr.getvalue())
        self.assertFalse(out.exists())

    def test_late_drift_in_retained_stage_prevents_publication(self):
        for stage, relative in RETAINED_INPUTS:
            with self.subTest(stage=stage, relative=relative):
                def late_drift(work):
                    with (work.parent / stage / relative).open('ab') as stream:
                        stream.write(b'\n')

                self.check_publication_refusal(f'{stage} publication rehash: file digest drift: [{str(relative)!r}]',
                                               after_release=late_drift)

    def test_drift_before_retained_stage_snapshot_prevents_publication(self):
        diagnostics = (
            'placement publication rehash IO_OUT_IO lef: master digest drift',
            'placement: combined active LEF digest drift',
            'verilog publication rehash IO_UP verilog: master digest drift',
            'verilog: combined Verilog digest drift',
            'verilog: combined Verilog digest drift',
        )
        for (stage, relative), diagnostic in zip(RETAINED_INPUTS, diagnostics, strict=True):
            with self.subTest(stage=stage, relative=relative):
                def drift_before_snapshot(work):
                    if work.name == stage:
                        with (work / relative).open('ab') as stream:
                            stream.write(b'\n')

                self.check_publication_refusal(diagnostic, before_snapshot=drift_before_snapshot)

    def test_status_row_drift_after_release_stage_prevents_publication(self):
        def clear_rows(work):
            closure.write_json(work.parent / 'status/verilog.json', {'rows': []})

        self.check_publication_refusal('liberty publication rehash: 1.6 status rows differ', after_release=clear_rows)

    def test_selection_drift_after_release_stage_prevents_publication(self):
        def clear_rows(work):
            path = work / 'release-selection.json'
            selection = closure.read_object(path)
            selection[closure.contract.RELEASE]['rows'].clear()
            closure.write_json(path, selection)

        self.check_publication_refusal('liberty publication rehash: release selection differs', after_release=clear_rows)

    def test_out_of_tree_command_preserves_native_failure_contract(self):
        work = self.work.resolve()
        log = work / 'tool.log'
        result = subprocess.CompletedProcess(['tool'], 1, 'out\n', 'err\n')
        with patch.object(closure, 'ROOT', work / 'checkout'), \
                patch.object(subprocess, 'run', return_value=result) as command:
            with self.assertRaises(RuntimeError) as failure:
                closure.native_command([Path('tool')], log, cwd=work, timeout=1)
        self.assertEqual(str(failure.exception), f'Native command failed; see {log}')
        self.assertEqual(log.read_text(), 'out\n\nerr\n')
        self.assertEqual(command.call_args.args, (['tool'],))
        self.assertEqual(command.call_args.kwargs['env']['QT_QPA_PLATFORM'], 'offscreen')
        self.assertEqual(command.call_args.kwargs['cwd'], work)
        self.assertEqual(command.call_args.kwargs['timeout'], 1)

    def pex_fixture(self):
        liberty = self.work / 'input.lib'
        liberty.write_bytes(b'liberty fixture')
        char = self.work / 'characterization.json'
        provenance = dict(ngspice_version=closure.lib.NGSPICE_VERSION, thkox_sha256=closure.lib.THKOX_SHA256,
                          decks={cell: dict(layout_sha256=sha256(b'layout'), pex_sha256=sha256(cell.encode()))
                                 for cell in closure.lib.ROLES})
        record = {'provenance': provenance}
        closure.write_json(char, record)
        reports = {}
        lock = sha256(b'tool lock')
        for kind in ('extracted', 'sta'):
            report = self.work / f'{kind}-report.json'
            report.write_bytes(canonical(dict(kind=kind, tool_lock_sha256=lock)))
            descriptor = self.work / f'{kind}.json'
            metadata = dict(report=report.name, sha256=closure.digest(report), exit_code=0)
            if kind == 'extracted':
                metadata.update(run_id='anchored-run', held_out=[[60, 35]],
                                characterization_sha256=closure.digest(char))
            closure.write_json(descriptor, metadata)
            reports[kind] = descriptor
        return (liberty, char, reports['extracted'], reports['sta']), record

    def test_pex_mode_preserves_independent_report_and_characterization_digests(self):
        paths, record = self.pex_fixture()
        inputs = closure.pex_inputs(*paths)
        self.assertEqual(inputs.run_id, 'anchored-run')
        self.assertEqual(inputs.probes, [[60, 35]])
        report = self.work / 'sta-report.json'
        self.assertEqual(inputs.reports['sta'].sha256, closure.digest(report))
        char = paths[1]
        changed = deepcopy(record)
        deck = changed['provenance']['decks']['IO_UP']
        pin = deck['pex_sha256']
        deck['pex_sha256'] = ('1' if pin[0] == '0' else '0') + pin[1:]
        closure.write_json(char, changed)
        with self.assertRaisesRegex(ValueError, 'characterization does not match extraction recipient anchor'):
            closure.pex_inputs(*paths)
        closure.write_json(char, record)
        report.write_bytes(report.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'sta: report does not match recipient anchor'):
            closure.pex_inputs(*paths)
        closure.write_json(char, record | {'liberty_mode': 'synthetic_compact_grid'})
        with self.assertRaisesRegex(ValueError, 'requires the pinned ngspice characterization'):
            closure.pex_inputs(*paths)

    def test_malformed_pex_objects_refused_by_cli(self):
        paths, record = self.pex_fixture()
        out = self.work / 'out'
        for fields, diagnostic in (
            (('provenance',), 'characterization provenance'),
            (('provenance', 'decks'), 'characterization decks'),
            (('provenance', 'decks', 'IO_UP'), 'IO_UP extraction deck'),
        ):
            for value in (None, [], 'invalid'):
                with self.subTest(fields=fields, value=value):
                    altered = deepcopy(record)
                    node = altered
                    for field in fields[:-1]:
                        node = node[field]
                    node[fields[-1]] = value
                    closure.write_json(paths[1], altered)
                    stderr = StringIO()
                    with redirect_stderr(stderr):
                        self.assertEqual(closure.main(pex_cli(out, paths)), 2)
                    self.assertIn(f'{diagnostic}: expected an object', stderr.getvalue())
                    self.assertFalse(out.exists())

    def test_merged_pex_inventory_checks_every_cell_in_every_shard(self):
        paths, record = self.pex_fixture()
        decks = record['provenance']['decks']
        pins = {cell: deck.pop('pex_sha256') for cell, deck in decks.items()}
        record['shard_pex_sha256'] = [pins, pins | {'IO_DOWN': sha256(b'another deck')}]
        closure.write_json(paths[1], record)
        descriptor = closure.read_object(paths[2])
        descriptor['characterization_sha256'] = closure.digest(paths[1])
        closure.write_json(paths[2], descriptor)
        self.assertEqual(closure.pex_inputs(*paths).characterization, record)
        for fault, diagnostic in (
            ({'IO_DOWN': 'invalid'}, 'PEX shard 1 IO_DOWN digest'),
            ({'unexpected': sha256(b'unexpected')}, 'PEX shard 1: expected all active extraction decks'),
            ({'IO_DOWN': sha256(b'switched deck')}, 'characterization does not match extraction recipient anchor'),
        ):
            with self.subTest(fault=fault):
                changes = [pins, record['shard_pex_sha256'][1] | fault]
                closure.write_json(paths[1], record | {'shard_pex_sha256': changes})
                with self.assertRaisesRegex(ValueError, diagnostic):
                    closure.pex_inputs(*paths)


class NativeClosure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(TemporaryDirectory(prefix='banked-closure-test-')))
        cls.out = cls.work / 'closure'
        cls.out.mkdir()  # An existing empty output is accepted.
        cls.result = cls.cli('--out', str(cls.out), '--run-controls')
        if cls.result.returncode != 0:
            raise AssertionError(cls.result.stdout + cls.result.stderr)

    @staticmethod
    def cli(*args):
        return subprocess.run(
            [sys.executable, '-m', 'tools.v16_banked_io_closure', *args],
            cwd=closure.ROOT, capture_output=True, text=True, timeout=600,
        )

    def test_real_tools_and_all_closure_controls(self):
        self.assertFalse(self.out.is_relative_to(closure.ROOT))
        self.assertIn('passed with synthetic (analytic) timing', self.result.stdout)
        self.check_publication(self.out)

    def test_master_drift_control_uses_openroad_stage_boundary(self):
        kit = self.out / 'kit'
        expected = closure.master_digests(kit / closure.ACTIVE)
        with (patch.object(closure, 'openroad_stage', wraps=closure.openroad_stage) as read_stage,
              patch.object(closure.banked_active_ring, 'run', side_effect=AssertionError('drift reached OpenROAD'))):
            controls = closure.path_controls(self.work / 'drift-control', self.work / 'partial-out', kit, expected)
        read_stage.assert_called_once_with(self.work / 'drift-control/drift', kit, expected)
        self.assertEqual(controls['drift'], 'placement before IO_BIDIR_IO gds: master digest drift')

    def test_release_selection_rejects_earlier_leak_and_missing_current_row(self):
        rings = {stage: closure.read_object(self.out / f'{stage}-receipt.json') for stage in closure.STAGES}
        expected = closure.read_object(self.out / 'closure-summary.json')['canonical_digests']
        readback = rings['verilog']['verilog_readback']
        install = closure.stage_selection

        def leaking_install(kit, version, pdk=None):
            install(kit, version, pdk)
            if version == closure.EARLIER_RELEASE:
                relative = closure.ACTIVE / 'lef/IO_OUT_IO.lef'
                leaked = kit / relative
                leaked.parent.mkdir(parents=True)
                leaked.write_bytes((self.out / 'kit' / relative).read_bytes())

        for fault, diagnostic in (
            ('leak', 'earlier selection leaks a 1.6-owned view'),
            ('missing-row', '1.6 selection omits a new check row'),
        ):
            with self.subTest(fault=fault):
                work = self.work / fault
                kit, status = work / 'kit', work / 'status'
                self.assertEqual(closure.stage_kit(kit, None), expected)
                copytree(self.out / 'status', status)
                if fault == 'missing-row':
                    (status / 'verilog.json').unlink()
                with patch.object(closure, 'stage_selection', leaking_install if fault == 'leak' else install):
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        closure.release_stage(work / 'liberty', kit, expected, rings, readback, None)

    def test_merged_shards_producer_output_passes_cli(self):
        source = self.out / 'liberty'
        record = closure.read_object(source / 'compact-grid/characterization.json')
        provenance = record['provenance'] | {'ngspice_version': closure.lib.NGSPICE_VERSION}
        cfg = closure.lib.Conditions()
        work = self.work / 'merged'

        def prepare(_cfg, _work, _model, *, merge):
            return SimpleNamespace(provenance=provenance if merge else shard_provenance)

        def sweep(_context, _work, _grid, index, count):
            return record['points'][index::count]

        # Use the actual producer and merger with fixed timing and PEX digest fixtures.
        with patch.object(closure.lib, 'prepare', prepare), patch.object(closure.lib, 'sweep', sweep):
            for index in range(2):
                decks = {cell: deck | {'pex_sha256': sha256(f'{index} {cell}'.encode())}
                         for cell, deck in provenance['decks'].items()}
                shard_provenance = provenance | {'decks': decks}
                closure.lib.characterize(cfg, work, shard_index=index, shard_count=2)
            liberty = closure.lib.characterize(cfg, work, shard_count=2, merge=True)
        char = work / 'characterization.json'
        merged = closure.read_object(char)
        self.assertEqual(len(merged['shard_pex_sha256']), 2)
        self.assertEqual(merged['provenance']['decks'], provenance['decks'])
        self.assertNotEqual(merged['shard_pex_sha256'][0], merged['shard_pex_sha256'][1])

        plan = closure.read_object(source / 'plan.json')
        plan.update(sta_bound_ps=dict(absolute=0.5, relative=0), grid_bound_ps=dict(absolute=0.5, relative=0),
                    interpolation_bound_ps=dict(absolute=closure.ABSOLUTE_PS, relative=0))
        installed = closure.read_object(source / 'installed.json')
        lib_path, = plan['liberty_files'].values()
        manifest = dict(installed[closure.contract.RELEASE]) | {lib_path: closure.digest(liberty)}
        installed[closure.contract.RELEASE] = sorted(manifest.items())
        anchors = closure.contract.IoLibertyReleaseAnchors(
            'merged-shard-fixture', provenance['tool_lock_sha256'], canonical(plan), canonical(installed), {},
        )
        readback = closure.read_object(self.out / 'verilog-receipt.json')['verilog_readback']
        descriptors = {}
        for kind, data in closure.compact_observations(readback[closure.BIDIR]['vectors']).items():
            report = closure.receipt(anchors, kind, data)
            path = work / f'{kind}-report.json'
            path.write_bytes(report.payload)
            descriptor = dict(report=path.name, sha256=report.sha256, exit_code=0)
            if kind == 'extracted':
                descriptor.update(run_id=anchors.run_id, held_out=[closure.COMPACT_PROBE],
                                  characterization_sha256=closure.digest(char))
            descriptors[kind] = work / f'{kind}.json'
            closure.write_json(descriptors[kind], descriptor)
        out = self.work / 'real-pex'
        result = self.cli(*pex_cli(out, (liberty, char, descriptors['extracted'], descriptors['sta'])))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('passed with real (extracted/STA) timing', result.stdout)
        summary = closure.read_object(out / 'closure-summary.json')
        self.assertEqual(summary['liberty_mode'], 'real_pex')
        self.assertEqual(summary['stages']['liberty']['verify_status'], 0)

    def check_publication(self, out):
        summary = closure.read_object(out / 'closure-summary.json')
        self.assertEqual(summary['status'], 'pass')
        self.assertEqual(summary['liberty_mode'], 'synthetic_compact_grid')
        stages = summary['stages']
        self.assertEqual(stages['die'],
                         dict(drc_violations=0, lvs_match=True, five_master_drc_violations=0, controls=6))
        self.assertEqual(stages['placement']['rail_seams'], 44)
        self.assertEqual(stages['placement']['drc_violations'], 0)
        self.assertEqual(stages['placement']['controls'], 4)
        self.assertEqual(stages['verilog']['cells'], 5)
        self.assertEqual(stages['verilog']['views'], 5)
        self.assertEqual(stages['verilog']['controls'], 4)
        for bench in ('standalone', 'chained', 'floating'):
            self.assertEqual(stages['verilog'][f'{bench}_cycles'], 16)
        self.assertGreater(stages['verilog']['high_z_cycles'], 0)
        self.assertGreater(stages['verilog']['unknown_drive_cycles'], 0)
        self.assertEqual(stages['liberty']['verify_status'], 0)
        self.assertEqual(closure.read_object(out / 'liberty-verdict.json')['status'], 0)
        selection = closure.read_object(out / 'liberty/release-selection.json')
        self.assertEqual(selection['1.6']['rows'], list(closure.STAGE_ROWS.values()))
        self.assertIn('IO pads and ring: GDS, LEF, CDL, DRC, LVS and clamp diodes', selection['1.4']['rows'])

        canonical_digests = closure.master_digests(out / 'kit' / closure.ACTIVE)
        self.assertEqual(summary['canonical_digests'], canonical_digests)
        rings = {stage: closure.read_object(out / f'{stage}-receipt.json') for stage in closure.STAGES}
        self.assertEqual(rings['die'], closure.read_object(out / 'die/five-master/placement.json'))
        closure.bridge.check_ring_integration_receipts(rings, canonical_digests)
        readback = rings['verilog']['verilog_readback']
        self.assertEqual({cell: row['sha256'] for cell, row in readback.items()},
                         {cell: views['verilog'] for cell, views in canonical_digests.items()})
        bidir = readback['IO_BIDIR_IO']['vectors']
        self.assertEqual(len(bidir), 8)
        self.assertEqual({row['outputs']['PAD'] for row in bidir}, {'0', '1', 'z'})
        for path in ('closure-summary.json', 'die-receipt.json', 'placement-receipt.json',
                     'verilog-receipt.json', 'liberty-verdict.json'):
            payload = (out / path).read_bytes()
            self.assertEqual(payload, canonical(parse_json(payload)) + b'\n')

        controls = summary['negative_controls']
        ring_faults = closure.ring_controls(rings, canonical_digests)
        self.assertEqual(set(controls),
                         ring_faults.keys() | {'composite_threshold', 'composite_components', 'cli_and_master_paths'})
        self.assertEqual({name: controls[name] for name in ring_faults}, ring_faults)
        threshold = controls['composite_threshold']
        self.assertEqual(threshold['status'], 1)
        self.assertIn('IO_BIDIR_IO PAD: input_rise threshold differs from local rail swing', threshold['diagnostic'])
        self.assertEqual(controls['composite_components'],
                         dict(status=2, diagnostic='IO_BIDIR_IO: incorrect composite shifter roles'))
        paths = controls['cli_and_master_paths']
        self.assertEqual(paths['symlink'], "symlink path component 'linked-parent'")
        self.assertEqual(paths['drift'], 'placement before IO_BIDIR_IO gds: master digest drift')
        self.assertEqual(paths['partial_liberty']['exit_code'], 2)
        self.assertIn('real PEX mode requires all four Liberty input flags', paths['partial_liberty']['diagnostic'])
