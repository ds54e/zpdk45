# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Batch CLI validation, native report equivalence and fault isolation."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from checks.cells import check
from checks.cells.fixtures import swapped_input
from checks.common import ROOT, job_budget, write_json
from env.check_tools import guarded_run
from generators.digital.stdcells.generate import abut, build, cdl, negative
from generators.digital.stdcells.gds import write_gds
from generators.klayout.manifest import executable
from tools import zpdk45_drc as drc, zpdk45_lvs as lvs


class BatchWorkspace(unittest.TestCase):
    def setUp(self):
        build_dir = ROOT/'build'
        build_dir.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix='test-cell-batch-', dir=build_dir)
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)


class BatchArguments(BatchWorkspace):
    def setUp(self):
        super().setUp()
        self.manifest = self.work/'manifest.json'
        self.summary = self.work/'summary.json'
        self.layout = self.work/'test.gds'
        self.layout.touch()
        self.netlist = self.work/'test.cdl'
        self.netlist.touch()

    def assert_rejected(self, runner, extra=()):
        args = ['--batch', str(self.manifest), '--summary', str(self.summary), *extra]
        with patch.object(runner, 'run_batch') as run, redirect_stderr(StringIO()) as stderr:
            self.assertEqual(runner.main(args), 2)
        run.assert_not_called()
        self.assertIn('Error:', stderr.getvalue())
        self.assertFalse(self.summary.exists())

    def test_strict_manifest(self):
        for runner, suffix in ((drc, '.lyrdb'), (lvs, '.lvsdb')):
            report = self.work/('test'+suffix)
            entry = dict(id='first', layout=str(self.layout), report=str(report))
            if runner is lvs:
                entry.update(netlist=str(self.netlist), cell='INV_X1')
            missing = dict(entry)
            del missing['cell' if runner is lvs else 'layout']
            alias = str(self.work/'..'/self.work.name/report.name)
            invalid = {
                'malformed': '[',
                'mapping': json.dumps(entry),
                'empty': '[]',
                'missing field': json.dumps([missing]),
                'unknown field': json.dumps([dict(entry, extra='unknown')]),
                'wrong type': json.dumps([dict(entry, layout=12)]),
                'duplicate key': json.dumps([entry]).replace('"id":', '"id": "second", "id":', 1),
                'duplicate id': json.dumps([entry, dict(entry, report=str(report.with_suffix('.other')))]),
                'duplicate report': json.dumps([entry, dict(entry, id='second', report=alias)]),
                'report overlapping summary': json.dumps([dict(entry, report=str(self.summary))]),
                'report overwriting input': json.dumps([dict(entry, report=str(self.layout))]),
            }
            for label, content in invalid.items():
                with self.subTest(runner=runner.__name__, invalid=label):
                    self.manifest.write_text(content)
                    self.assert_rejected(runner)

    def test_cli_modes_cannot_mix(self):
        self.manifest.write_text('[]')
        for runner in (drc, lvs):
            with self.subTest(runner=runner.__name__):
                self.assert_rejected(runner, ('--layout', str(self.layout)))
                self.assert_rejected(runner, ('--report', str(self.work/'report')))

    def test_symlinks_nonregular_inputs_and_hardlink_aliases(self):
        linked_layout = self.work/'linked.gds'
        linked_layout.symlink_to(self.layout)
        linked_directory = self.work/'linked-dir'
        linked_directory.symlink_to(self.work, target_is_directory=True)
        fifo = self.work/'pipe'
        os.mkfifo(fifo)
        report = self.work/'result.lyrdb'
        hardlink = self.work/'input-alias.lyrdb'
        hardlink.hardlink_to(self.layout)
        linked_report = self.work/'linked.lyrdb'
        linked_report.symlink_to(report)
        entry = dict(id='one', layout=str(self.layout), report=str(report))
        for invalid in (
            dict(entry, layout=str(linked_layout)),
            dict(entry, layout=str(linked_directory/self.layout.name)),
            dict(entry, layout=str(fifo)),
            dict(entry, layout=str(self.work)),
            dict(entry, report=str(hardlink)),
            dict(entry, report=str(linked_report)),
        ):
            with self.subTest(invalid=invalid):
                write_json(self.manifest, [invalid])
                self.assert_rejected(drc)
        write_json(self.manifest, [dict(entry, netlist=str(fifo), cell='INV_X1')])
        self.assert_rejected(lvs)

    def test_worker_partition_order_and_cap(self):
        jobs = [('drc', identity) for identity in 'dbca'] + [('lvs', 'b'), ('lvs', 'a')]
        self.assertEqual(list(check.layout_batches(jobs, 3)), [
            ('drc', 0, [('drc', 'a'), ('drc', 'd')]), ('drc', 1, [('drc', 'b')]), ('drc', 2, [('drc', 'c')]),
            ('lvs', 0, [('lvs', 'a')]), ('lvs', 1, [('lvs', 'b')]),
        ])

    def test_driver_loads_no_ruby_libraries(self):
        self.assertNotRegex(drc.BATCH_DRIVER, r'\brequire\b')

    def test_optimized_check_rejects_interrupted_worker(self):
        if __debug__:
            result = subprocess.run(
                [sys.executable, '-O', '-B', '-m', 'unittest',
                 'tests.test_batched_cell_layout.BatchArguments.test_optimized_check_rejects_interrupted_worker'],
                cwd=ROOT, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return

        jobs = [('lvs', identity, 'INV_X1', self.layout, self.netlist, control)
                for identity, control in (('cell', False), ('control', True), ('unrun', False))]
        script = (
            'import os, signal, sys\n'
            'from pathlib import Path\n'
            'Path(sys.argv[1]).write_text(sys.argv[2])\n'
            'if sys.argv[3] == "killed":\n'
            '    os.kill(os.getpid(), signal.SIGKILL)\n'
            'sys.exit(2)\n'
        )

        def launch(argv, **options):
            entries = json.loads(Path(argv[-3]).read_text())
            statuses = ['match', 'mismatch', 'error']
            rows = [dict(id=entry['id'], report=entry['report'], status=status, returncode=code,
                         error='batch interrupted' if code == 2 else None)
                    for code, (entry, status) in enumerate(zip(entries, statuses, strict=True))]
            return guarded_run([sys.executable, '-B', '-c', script, argv[-1], json.dumps(rows), mode], **options)

        with patch.object(check, 'guarded_run', side_effect=launch):
            mode = 'killed'
            with self.assertRaisesRegex(RuntimeError, 'unexpected batch exit'):
                check.execute_layout_batch('lvs', 0, jobs, self.work, None, None)
            mode = 'reported interruption'
            records = check.execute_layout_batch('lvs', 0, jobs, self.work, None, None)
        self.assertEqual([record.get('error') for record in records],
                         ['cell: missing report', 'control: missing report', 'unrun: batch interrupted'])


@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires the pinned KLayout application')
class NativeBatches(BatchWorkspace):
    def setUp(self):
        super().setUp()
        self.assertTrue(Path(executable('klayout')).is_file(), 'Set TOOLS_PREFIX to the pinned tool environment')
        self.deck, self.doc = drc.deck(self.work/'deck')
        self.cells = {name: build(name) for name in ('INV_X1', 'NAND2_X1', 'DFF_X1', 'TAPCELL_X1')}
        self.jobs = []
        for name, cell in self.cells.items():
            layout, netlist = self.work/f'{name}.gds', self.work/f'{name}.cdl'
            write_gds(cell if name == 'TAPCELL_X1' else abut(cell), layout)
            netlist.write_text(cdl(cell))
            self.jobs.extend([('drc', name, name, layout, None, False), ('lvs', name, name, layout, netlist, False)])
        broken = self.work/'poly-spacing.gds'
        write_gds(negative(abut(self.cells['NAND2_X1']), 'poly_spacing'), broken)
        aoi, swapped = self.work/'AOI211_X1.gds', self.work/'swapped-input.cdl'
        write_gds(abut(build('AOI211_X1')), aoi)
        swapped.write_text(swapped_input())
        self.faults = [('drc', 'poly-spacing', 'NAND2_X1', broken, None, True),
                       ('lvs', 'swapped-input', 'AOI211_X1', aoi, swapped, True)]

    def report_evidence(self, job, out):
        kind, identity, _, _, _, control = job
        if kind == 'lvs':
            return (out/f'{identity}.lvsdb').read_bytes()
        report = out/f'{identity}.lyrdb'
        drc.report_complete(report, self.deck, self.doc)
        counts, warnings = drc.report_counts(report, self.doc)
        self.assertEqual(set(counts) - warnings, {'POLY.2'} if control else set())
        # Native DRC embeds the audited deck's invocation-private filename.
        document = ET.parse(report).getroot()
        document.remove(document.find('generator'))
        return ET.tostring(document), counts, sum(counts[rule] for rule in warnings)

    def counts(self, records):
        counts = Counter()
        for record in records:
            check.count_completed(counts, record, self.cells)
        return counts

    def test_single_mixed_reverse_and_clean_are_equivalent(self):
        single = self.work/'single'
        single.mkdir()
        with ThreadPoolExecutor(max_workers=min(4, job_budget())) as pool:
            records = pool.map(lambda job: check.execute_layout(job, single, self.deck, self.doc),
                               self.faults + self.jobs)
            baseline = {(row['kind'], row['identity']): row for row in records}
        evidence = {(job[0], job[1]): self.report_evidence(job, single) for job in self.faults + self.jobs}
        for name, jobs in (('mixed', self.faults + self.jobs), ('reverse', list(reversed(self.faults + self.jobs))),
                           ('clean', self.jobs)):
            with self.subTest(order=name):
                out = self.work/name
                out.mkdir()
                records = []
                for kind in ('drc', 'lvs'):
                    subset = [job for job in jobs if job[0] == kind]
                    batch = check.execute_layout_batch(kind, 0, subset, out, self.deck, self.doc)
                    results = json.loads((out/f'{kind}-batch-0-summary.json').read_text())
                    self.assertEqual([row['returncode'] for row in results], [int(job[-1]) for job in subset])
                    self.assertEqual(batch, [baseline[kind, job[1]] for job in subset])
                    for job in subset:
                        self.assertEqual(self.report_evidence(job, out), evidence[kind, job[1]], job[1])
                    records.extend(batch)
                self.assertEqual(self.counts(records), self.counts(baseline[job[0], job[1]] for job in jobs))
                self.assertEqual(self.counts(records), Counter(
                    DRC_clean=4, rows_DRC_clean=0, LVS_cells_with_devices_matched=3, LVS_rail_only_cells_matched=1,
                    controls_detected=0 if name == 'clean' else 2,
                    density_warnings=sum(row['density_warnings'] for row in records if not row['control'])))

    def test_selected_kit_plain_netlist_lvs_equivalence(self):
        import klayout.db as db

        from checks.lvs import inductor
        from generators.klayout import netlist_ref, pdk, release

        projected = self.work/'projected-1.1'
        pdk.install_inputs(projected, release.Projection(selected=(1, 1)))
        inventory_only = self.work/'inventory-only'
        for kit in (projected, inventory_only):
            inventory = kit/netlist_ref.SELECTOR_INVENTORY_PATH
            inventory.parent.mkdir(parents=True, exist_ok=True)
            write_json(inventory, {'batch-selection-test.lib': ['tt']})

        spiral = self.work/'spiral.gds'
        inductor.api.register(db, ROOT)
        inductor.write_single(db, inductor.Inputs(), spiral)
        inverter = self.work/'INV_X1.gds'
        inverter_cdl = (self.work/'INV_X1.cdl').read_text()
        for kit, cell, layout, reference in (
            (projected, 'INV_X1', inverter, inverter_cdl),
            (projected, 'TOP', spiral, inductor.REFERENCE),
            (inventory_only, 'INV_X1', inverter, inverter_cdl),
        ):
            with self.subTest(kit=kit.name, layout=layout.name):
                case = self.work/f'{kit.name}-{layout.stem}'
                case.mkdir()
                netlist, manifest, summary = case/'input.cdl', case/'manifest.json', case/'summary.json'
                single_report, batch_report = case/'single.lvsdb', case/'batch.lvsdb'
                # Require the selected inventory without needing any model library on disk.
                netlist.write_text(reference.replace('.ends', '.lib batch-selection-test.lib tt\n.ends', 1))
                write_json(manifest, [dict(id=cell, cell=cell, layout=str(layout), netlist=str(netlist),
                                           report=str(batch_report))])
                command = [executable('python'), '-B', ROOT/'tools/zpdk45_lvs.py']
                options = dict(operation=f'{kit.name} {layout.stem} LVS', timeout=60, capture_output=True, text=True,
                               env={**os.environ, 'PDK_ROOT': str(kit.parent), 'PDK': kit.name,
                                    'QT_QPA_PLATFORM': 'offscreen', 'OMP_NUM_THREADS': '1'})
                single = guarded_run([*command, '--layout', layout, '--netlist', netlist, '--cell', cell,
                                      '--report', single_report], **options)
                batch = guarded_run([*command, '--batch', manifest, '--summary', summary], **options)
                self.assertEqual(single.returncode, 0, single.stderr)
                self.assertEqual(batch.returncode, single.returncode, batch.stderr)
                row, = json.loads(summary.read_text())
                self.assertEqual(row['returncode'], single.returncode)
                self.assertEqual(batch_report.read_bytes(), single_report.read_bytes())

    def test_native_error_removes_prior_report_and_continues(self):
        broken = self.work/'broken.gds'
        broken.write_text('not a layout stream')
        invalid_cdl = self.work/'broken.cdl'
        invalid_cdl.write_text('not a cell reference')
        layout = self.work/'cell "\n\t$` ü.gds'
        layout.write_bytes((self.work/'INV_X1.gds').read_bytes())
        for kind, suffix in (('drc', '.lyrdb'), ('lvs', '.lvsdb')):
            with self.subTest(kind=kind):
                manifest, summary = self.work/f'{kind}.json', self.work/f'{kind}-result.json'
                good = self.work/('good "\n\t$` ü'+suffix)
                stale = self.work/('prior report'+suffix)
                job = next(job for job in self.jobs if job[:2] == (kind, 'INV_X1'))
                check.execute_layout(job, self.work, self.deck, self.doc)
                clean = (self.work/('INV_X1'+suffix)).read_bytes()
                stale.write_bytes(clean)
                entry = dict(id='good', layout=str(layout), report=str(good))
                if kind == 'lvs':
                    entry.update(netlist=str(self.work/'INV_X1.cdl'), cell='INV_X1')
                unwritable = self.work/'missing'/good.name
                jobs = [dict(entry, id='bad-stream', layout=str(broken), report=str(stale)),
                        dict(entry, id='unwritable-report', report=str(unwritable)), entry]
                if kind == 'lvs':
                    (self.work/'invalid.lvsdb').write_bytes(clean)
                    jobs.insert(0, dict(entry, id='bad-netlist', netlist=str(invalid_cdl),
                                        report=str(self.work/'invalid.lvsdb')))
                write_json(manifest, jobs)
                result = guarded_run(
                    [executable('python'), ROOT/'tools'/f'zpdk45_{kind}.py', '--batch', manifest, '--summary', summary],
                    operation=f'{kind} infrastructure control', timeout=60, capture_output=True, text=True,
                    env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen', 'OMP_NUM_THREADS': '1',
                         'RUBYOPT': '--disable-gems'})
                self.assertEqual(result.returncode, 2, result.stderr)
                rows = json.loads(summary.read_text())
                self.assertEqual([row['id'] for row in rows], [job['id'] for job in jobs])
                self.assertEqual([row['returncode'] for row in rows], [2]*(len(jobs)-1)+[0])
                for row in rows[:-1]:
                    self.assertEqual(row['status'], 'error')
                    self.assertTrue(row['error'])
                self.assertIsNone(rows[-1]['error'])
                self.assertFalse(stale.exists())
                self.assertFalse((self.work/'invalid.lvsdb').exists())
                self.assertFalse(unwritable.exists())
                self.assertTrue(good.stat().st_size)
                if kind == 'drc':
                    drc.report_complete(good, self.deck, self.doc)
                    counts, density = drc.report_counts(good, self.doc)
                    self.assertEqual(set(counts) - density, set())

    def test_native_interruption_removes_prior_reports_without_publishing_unreceipted_reports(self):
        # Kill KLayout after it writes the second report and before it commits that entry's receipt.
        driver = drc.BATCH_DRIVER.replace(
            '  File.rename(candidate, receipt)',
            '  Process.kill("KILL", Process.pid) if File.basename(receipt) == "1.receipt"\n'
            '  File.rename(candidate, receipt)')
        for runner, kind, suffix in ((drc, 'drc', '.lyrdb'), (lvs, 'lvs', '.lvsdb')):
            with self.subTest(kind=kind):
                manifest, summary = self.work/f'{kind}.json', self.work/f'{kind}-result.json'
                job = next(job for job in self.jobs if job[:2] == (kind, 'INV_X1'))
                check.execute_layout(job, self.work, self.deck, self.doc)
                clean = (self.work/('INV_X1'+suffix)).read_bytes()
                entries = []
                for identity in ('complete', 'interrupted', 'unrun'):
                    report = self.work/(identity+suffix)
                    report.write_bytes(clean)
                    entry = dict(id=identity, layout=str(job[3]), report=str(report))
                    if kind == 'lvs':
                        entry.update(netlist=str(job[4]), cell='INV_X1')
                    entries.append(entry)
                write_json(manifest, entries)
                with (patch.object(drc, 'BATCH_DRIVER', driver),
                      patch.dict(os.environ, {'RUBYOPT': '--disable-gems', 'OMP_NUM_THREADS': '1'})):
                    code = runner.main(['--batch', str(manifest), '--summary', str(summary), '--timeout', '60'])
                self.assertEqual(code, 2)
                rows = json.loads(summary.read_text())
                self.assertEqual([row['returncode'] for row in rows], [0, 2, 2])
                self.assertTrue((self.work/('complete'+suffix)).stat().st_size)
                self.assertFalse((self.work/('interrupted'+suffix)).exists())
                self.assertFalse((self.work/('unrun'+suffix)).exists())
