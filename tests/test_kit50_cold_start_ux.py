# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Cold-start receipts and release transitions on staged kits."""
import json
import os
from pathlib import Path
import shutil
import signal
import struct
import tempfile
import unittest
from unittest.mock import patch

from checks.evidence_schema import validate_receipt
from checks.kit import cold_start_ux as ux
from generators.digital.flow import kit_select
from generators.digital.stdcells.gds import _real
from tests.test_kit50_euler_selection import (
    EULER_CELLS, EULER_ONLY, LEGACY_CELLS, LIBRARY, PDK, PIN_MACRO, SET_VERSION, SIX,
    add_cli, as_min_max, gds_text, lef_macro, liberty, record, rewrite_liberty, stage_kit,
    with_comma, with_orphan, without_arc_rule, without_cell,
)


def drop(path):
    """What an installer that keeps its destination removes: a file, or a folder once it is empty."""
    try:
        path.rmdir() if path.is_dir() else path.unlink()
    except OSError:
        pass


class ColdStart(unittest.TestCase):
    def setUp(self):
        without_arc_rule(self)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)/'kit'
        self.scratch = Path(self.dir.name)/'tmp'
        self.scratch.mkdir()
        patcher = patch('tempfile.tempdir', str(self.scratch))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_ux(self, **kw):
        receipt = ux.run_cold_start(self.root, **kw)
        validate_receipt(receipt)
        self.assertEqual(receipt['consumer_gate'], 'v50-rc-ux-gate')
        self.assertEqual(list(self.scratch.iterdir()), [], 'temporary files left behind')
        self.assertEqual((receipt['metrics']['leftover_bytes'], receipt['metrics']['leftover_entries']), (0, 0))
        return receipt

    def failing(self, summary=None, **kw):
        receipt = self.run_ux(**kw)
        self.assertEqual(receipt['verdict'], 'FAIL', receipt['summary'])
        if summary:
            self.assertIn(summary, receipt['summary'])
        return receipt

    def test_round_trip_is_identical_and_excludes_newer_only_files(self):
        stage_kit(self.root)
        before = ux.digest(self.root)
        receipt = self.run_ux()
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual(receipt['metrics']['newer_only_files'], 3)
        self.assertGreater(receipt['metrics']['checked_files'], 0)
        self.assertEqual({k: v for k, v in receipt['metrics'].items() if k.startswith('check.')},
                         {f'check.{n}': 1 for n in (*SIX, 'entry_unchanged', 'source_follows_switch')})
        self.assertEqual(ux.digest(self.root), before)             # the caller's tree is untouched
        copy = Path(self.dir.name)/'copy'
        copy.mkdir()
        ux.staged_switch(stage_kit(copy), '4.5')
        self.assertFalse((copy/LIBRARY/'gds/FA_X1.gds').exists())
        self.assertTrue((copy/LIBRARY/'gds/INV_X1.gds').exists())

    def test_one_corrupted_byte_after_the_round_trip_fails(self):
        stage_kit(self.root)
        calls = []

        def corrupting(tree, tag):
            ux.staged_switch(tree, tag)
            calls.append(tag)
            if len(calls) == 3:
                path = tree/LIBRARY/'gds/INV_X1.gds'
                path.write_bytes(path.read_bytes().replace(b'5.0', b'5.1'))
        receipt = self.run_ux(switch=corrupting)
        self.assertEqual(calls, ['5.0', '4.5', '5.0'])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.round_trip_identical']), ('FAIL', 0))
        self.assertIn(LIBRARY.as_posix() + '/gds/INV_X1.gds', receipt['summary'])

    def test_a_switch_that_keeps_newer_only_files_fails(self):
        stage_kit(self.root)

        def lazy(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/LIBRARY/'gds/FA_X1.gds').write_bytes(b'left over')
        receipt = self.run_ux(switch=lazy)
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_vacuous_empty_or_unknown_input_never_passes(self):
        self.root.mkdir()
        self.assertEqual(self.run_ux()['verdict'], 'FAIL')              # empty kit root
        missing = Path(self.dir.name)/'absent'
        self.assertEqual(ux.run_cold_start(missing)['verdict'], 'FAIL')
        stage_kit(self.root)
        for versions in ({'newer': 'banana'}, {'older': 'x.y'}, {'older': '5.0'}, {'older': '4.5', 'newer': '4.5'}):
            self.assertEqual(self.run_ux(**versions)['verdict'], 'FAIL', versions)
        self.assertEqual(self.run_ux(newer='9.9')['verdict'], 'UNSUPPORTED')   # a canonical version the kit lacks
        marker = ux.read_marker(self.root)
        marker['components'] = [{'release': '4.5', 'files': ['x']}]      # no newer-only declaration
        ux.write_marker(self.root, marker)
        self.assertEqual(self.run_ux()['verdict'], 'FAIL')
        marker.update(components=[], selectable_versions=['4.0', '4.5'], version='4.5')
        ux.write_marker(self.root, marker)
        unsupported = self.run_ux()
        self.assertEqual(unsupported['verdict'], 'UNSUPPORTED')
        self.assertTrue(unsupported['levers'])

    def test_missing_or_zeroed_euler_view_in_the_kit_fails_the_gate(self):
        stage_kit(self.root)
        (self.root/ux.VARIANTS/'5.0'/LIBRARY/'cdl/zpdk45_std.cdl').unlink()
        (self.root/LIBRARY/'cdl/zpdk45_std.cdl').unlink()
        self.failing('Euler v2')
        for relative in (LIBRARY/'gds/FA_X1.gds', LIBRARY/'liberty/zpdk45_std__tt.lib'):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):       # both copies are empty
                (base/relative).write_bytes(b'')
            with self.subTest(view=relative.name):
                self.failing('Euler v2')

    def test_the_kit_as_received_is_judged_before_any_switch_repairs_it(self):
        stage_kit(self.root)
        path = self.root/LIBRARY/'gds/INV_X1.gds'                     # one byte differs, the overlay is intact
        path.write_bytes(path.read_bytes().replace(b'5.0', b'5.1'))
        receipt = self.failing()
        self.assertEqual(receipt['metrics'].get('check.entry_unchanged'), 0)
        stage_kit(self.root)
        marker = ux.read_marker(self.root)
        marker['version'] = 'banana'
        ux.write_marker(self.root, marker)
        self.failing('banana')
        marker['version'] = '4.0'                                      # real, but not one of the pair
        ux.write_marker(self.root, marker)
        self.failing('not one of its selectable')
        shutil.rmtree(self.root)
        stage_kit(self.root, active='4.5')                             # a 4.5 entry is judged too
        (self.root/LIBRARY/'gds/INV_X1.gds').write_bytes(b'')
        self.failing()
        shutil.rmtree(self.root)
        stage_kit(self.root, active='4.5')
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_newer_only_declarations_are_resolved_against_the_installed_files(self):
        stage_kit(self.root, declare=[(LIBRARY/'gds/FA_*.gds').as_posix(), (LIBRARY/'gds/SDFFR_X1.gds').as_posix()])
        receipt = self.run_ux()
        self.assertEqual((receipt['verdict'], receipt['metrics']['newer_only_files']), ('PASS', 3), receipt['summary'])

        def keeps(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/LIBRARY/'gds/FA_X1.gds').write_bytes(b'left over')
        self.assertEqual(self.run_ux(switch=keeps)['metrics']['check.older_has_no_newer_only_files'], 0)
        for declare in ([(LIBRARY/'gds/ABSENT_*.gds').as_posix()], ['libs.ref/zpdk45_std/gds/NOPE.gds'],
                        [(LIBRARY/'gds/FA_X1.gds').as_posix(), 'libs.ref/zpdk45_std/gds/NOPE.gds']):
            stage_kit(self.root, declare=declare)
            with self.subTest(declare=declare):
                self.failing('match no installed file')

    def test_capabilities_are_the_kits_own(self):
        stage_kit(self.root)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')
        (self.root/'models/capabilities.json').write_text('{not json')    # the review tree's registry is fine
        receipt = self.failing()
        self.assertEqual(receipt['metrics'].get('check.capabilities_clean'), 0)
        stage_kit(self.root, cli=False)
        shutil.rmtree(self.root/'tools')
        self.failing('capability inputs')
        add_cli(self.root)
        (self.root/'docs/limits.md').write_text('# Limits\n')
        self.assertEqual(self.failing()['metrics'].get('check.capabilities_clean'), 0)

    def test_malformed_markers_give_a_failed_receipt(self):
        stage_kit(self.root)
        marker = ux.read_marker(self.root)
        for change in ({'components': [None]}, {'components': 'x'}, {'components': [{'release': 'zz'}]},
                       {'components': [{'release': '5.0', 'installed': 'a'}]}, {'components': [{}]},
                       {'selectable_versions': 'x'}, {'selectable_versions': ['broken', '4.5']},
                       {'selectable_versions': [None, '5.0']}):
            ux.write_marker(self.root, {**marker, **change})
            with self.subTest(change=change):
                self.failing()
        (self.root/'tech/kit.json').write_text('[]')
        self.failing('not an object')
        (self.root/'tech/kit.json').unlink()
        (self.root/'tech/kit.json').mkdir()
        self.failing('marker')

    def test_a_truncated_stream_or_a_relabelled_timing_set_fails_the_gate(self):
        for relative in (LIBRARY/'gds/INV_X1.gds', LIBRARY/'gds/FA_X1.gds'):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                (base/relative).write_bytes((base/relative).read_bytes()[:-1])
            with self.subTest(view=relative.name):
                self.failing('GDSII')
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):          # the legacy libraries under Euler views
            for lib in (base/LIBRARY/'liberty').glob('*.lib'):
                lib.write_bytes(liberty(LEGACY_CELLS, 'legacy'))
        self.failing()

    def test_the_older_leg_needs_legacy_views(self):
        switch, install = self.installed_only_kit()

        def marker_only(tree, tag):
            out = install(tree, tag)
            if tag == '4.5':
                shutil.rmtree(out/'libs.ref')
            return out
        receipt = self.failing(switch=switch, install=marker_only)
        self.assertNotIn('check.profile_older', receipt['metrics'])
        self.assertIn('legacy', receipt['summary'])

    def test_the_exclusion_list_covers_known_and_marker_declared_files(self):
        def keeps(name):
            def lazy(tree, tag):
                ux.staged_switch(tree, tag)
                if tag == '4.5':
                    (tree/LIBRARY/'gds'/name).write_bytes(b'left over')
            return lazy
        for retained in ('FA_X1.gds', 'SDFFR_X1.gds'):
            stage_kit(self.root)
            for five_only in ([(LIBRARY/'gds/FA_X1.gds').as_posix()], [(LIBRARY/'gds/SDFFR_X1.gds').as_posix()]):
                with self.subTest(retained=retained, five_only=five_only):
                    receipt = self.run_ux(switch=keeps(retained), five_only=five_only)
                    self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
        # Only one file is declared by the marker; the other Euler-only cell is still known.
        stage_kit(self.root, declare=[(LIBRARY/'gds/FA_X1.gds').as_posix()])
        self.assertEqual(self.run_ux(switch=keeps('SDFFR_X1.gds'))['verdict'], 'FAIL')
        stage_kit(self.root, declare=[(LIBRARY/'gds/FA_X1.gds').as_posix()])
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_components_owned_by_a_technology_declaration_are_resolved(self):
        extra = LIBRARY/'extra/five.txt'
        for owner, tech, tag in (('policy.json', ('policy.json', {'release': '5.0'}), '5.0'),
                                 ('layer', ('layers.json', {'layers': [{'name': 'layer', 'release': 'v5.0'}]}), '5.0')):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                (base/extra).parent.mkdir(parents=True, exist_ok=True)
                (base/extra).write_text('x')
            (self.root/'tech').mkdir(exist_ok=True)
            (self.root/'tech'/tech[0]).write_text(json.dumps(tech[1]))
            marker = ux.read_marker(self.root)
            marker['components'] = [{'technology': owner, 'installed': [extra.as_posix()]}]
            ux.write_marker(self.root, marker)
            with self.subTest(owner=owner):
                self.assertEqual(self.run_ux()['verdict'], 'PASS')   # the known Euler-only cells are excluded too

                def keeps(tree, tag):
                    ux.staged_switch(tree, tag)
                    if tag == '4.5':
                        (tree/extra).parent.mkdir(parents=True, exist_ok=True)
                        (tree/extra).write_text('x')
                receipt = self.run_ux(switch=keeps)
                self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
        marker['components'] = [{'technology': 'absent', 'installed': ['x']}]    # unresolvable: fail closed
        ux.write_marker(self.root, marker)
        self.failing('absent')
        marker['components'] = [{'technology': 'layer', 'release': '5.0', 'installed': ['x']}]
        ux.write_marker(self.root, marker)
        (self.root/'tech/layers.json').write_text(json.dumps({'layers': [{'name': 'layer', 'release': 'v1.x'}]}))
        self.failing('MAJOR.MINOR')

    def test_a_directory_link_added_on_return_is_a_difference(self):
        stage_kit(self.root)
        table = ux.digest(self.root)
        os.symlink('gds', self.root/LIBRARY/'alias')
        self.assertTrue(ux.digest(self.root)[(LIBRARY/'alias').as_posix()].startswith('link:gds:'))
        self.assertEqual(len(ux.digest(self.root)), len(table) + 1)
        shutil.rmtree(self.root)
        stage_kit(self.root)
        calls = []

        def linking(tree, tag):
            ux.staged_switch(tree, tag)
            calls.append(tag)
            if len(calls) == 3:
                os.symlink('gds', tree/LIBRARY/'alias')
        receipt = self.failing(switch=linking)
        self.assertEqual(receipt['metrics']['changed_files'], 1)
        self.assertIn('alias', receipt['summary'])

    def test_a_malformed_capability_report_is_not_clean(self):
        stage_kit(self.root)
        stub = ("import sys\nsys.stdout.write(%r)\n")
        good = '{"missing_limit_ids": [], "unmapped_limit_sections": [], "registry_errors": []}'
        for text, clean in ((good, 1), ('{"missing_limit_ids": null, "unmapped_limit_sections": false, "registry_errors": 0}', 0),
                            ('{"missing_limit_ids": {}, "unmapped_limit_sections": "", "registry_errors": []}', 0),
                            ('{"missing_limit_ids": [], "unmapped_limit_sections": [], "registry_errors": [1]}', 0),
                            ('{"missing_limit_ids": [], "unmapped_limit_sections": []}', 0), ('[]', 0), ('', 0)):
            (self.root/'tools/zpdk45_cli.py').write_text(stub % text)
            with self.subTest(report=text[:50]):
                receipt = self.run_ux()
                self.assertEqual(receipt['metrics']['check.capabilities_clean'], clean, receipt['summary'])
                self.assertEqual(receipt['verdict'], 'PASS' if clean else 'FAIL')

    def test_a_read_only_copied_directory_is_still_removed(self):
        stage_kit(self.root)
        folder = self.root/'extra'
        folder.mkdir()
        (folder/'note.txt').write_bytes(b'abc')
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        receipt = self.run_ux()                  # run_ux asserts that the scratch directory is gone
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])

    def test_a_link_leaving_the_kit_is_refused(self):
        stage_kit(self.root)
        outside = Path(self.dir.name)/'outside.txt'
        outside.write_text('x')
        os.symlink(outside, self.root/'escape')
        self.failing('link leaves')

    def test_a_switch_that_leaves_the_source_unchanged_fails(self):
        switch, install = self.installed_only_kit()
        receipt = self.failing('left the source marker', switch=lambda tree, tag: None, install=install)
        self.assertEqual(receipt['metrics']['check.source_follows_switch'], 0)
        # Only the 4.5 leg is a no-op: the source marker still reads 5.0 although the installer builds 4.5.
        def stuck(tree, tag):
            if tag != '4.5':
                switch(tree, tag)
        receipt = self.failing('left the source marker', switch=stuck, install=install)
        self.assertEqual(receipt['metrics']['check.source_follows_switch'], 0)
        self.assertEqual(self.run_ux(switch=switch, install=install)['metrics']['check.source_follows_switch'], 1)

    def test_files_introduced_between_the_selected_releases_must_leave_with_the_downgrade(self):
        early = 'share/early-feature.txt'
        for base in (self.root, ):
            stage_kit(base)
        for variant in (self.root, self.root/ux.VARIANTS/'5.0'):
            (variant/early).parent.mkdir(parents=True, exist_ok=True)
            (variant/early).write_text('x')
        marker = ux.read_marker(self.root)
        marker['components'].append({'release': '4.6', 'installed': [early]})
        ux.write_marker(self.root, marker)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')              # the downgrade removes it

        def keeps(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/early).parent.mkdir(parents=True, exist_ok=True)       # the switch pruned the emptied folder
                (tree/early).write_text('x')
        receipt = self.run_ux(switch=keeps)
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']), ('FAIL', 0))

    def test_gds_without_a_layer_record_fails_the_gate_in_both_views(self):
        stage_kit(self.root)
        layer = record(13, 2, b'\x00\x01')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'gds/INV_X1.gds'
            path.write_bytes(path.read_bytes().replace(layer, record(14, 2, b'\x00\x01')))
        self.failing('GDSII')

    def test_malformed_liberty_or_an_orphan_cell_fails_the_gate_with_matching_hashes(self):
        for label, change, text in (('comma', with_comma, 'Liberty'), ('orphan', with_orphan, 'ORPHAN_X1')):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                rewrite_liberty(base, 'zpdk45_std__tt.lib', change)
            with self.subTest(label):
                self.failing(text)
        for refresh in (True, False):                                   # the older leg reads the 4.5 overlay
            stage_kit(self.root)
            rewrite_liberty(self.root/ux.VARIANTS/'4.5', 'zpdk45_std__tt.lib', with_comma, refresh=refresh)
            with self.subTest(older_refresh=refresh):
                receipt = self.failing('legacy')
                self.assertNotIn('check.profile_older', receipt['metrics'])
        stage_kit(self.root)
        rewrite_liberty(self.root/ux.VARIANTS/'4.5', 'zpdk45_std__tt.lib', lambda data: data + b'\n/* x */\n',
                        refresh=False)
        self.failing('recorded digest')                                  # a genuine record over an altered file

    def test_malformed_cdl_fails_the_gate(self):
        for label, old, new in (('endx', '.ENDS', '.ENDX'), ('comment', '.SUBCKT FA_X1 A Y\n.ENDS',
                                                                '.SUBCKT FA_X1 A Y\n*ENDS')):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                path = base/LIBRARY/'cdl/zpdk45_std.cdl'
                path.write_text(path.read_text().replace(old, new, 1))
            with self.subTest(label):
                self.failing('SPICE view is malformed')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'cdl/zpdk45_std.cdl'
        path.write_text(path.read_text().replace('.ENDS', '.ENDX', 1))
        self.failing('SPICE view is malformed')                          # the older leg is judged alike
        for header in ('.SUBCKT FA_X1 A Y params:', '.SUBCKT FA_X1 A PARAMS:'):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                path = base/LIBRARY/'cdl/zpdk45_std.cdl'
                path.write_text(path.read_text().replace('.SUBCKT FA_X1 A Y', header, 1))
            with self.subTest(header):
                self.failing('invalid ports of .SUBCKT FA_X1')

    def test_a_corrupt_pin_or_exchanged_macro_terminators_fail_the_gate_with_the_views_otherwise_intact(self):
        def exchanged(text):
            return text.replace('END FA_X1', 'END @').replace('END SDFFR_X1', 'END FA_X1').replace('END @', 'END SDFFR_X1')
        for label, change in (('pin keyword', lambda text: text.replace(lef_macro('INV_X1'), PIN_MACRO.replace(
                'DIRECTION', 'D!RECTION'))), ('terminators', exchanged)):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                path = base/LIBRARY/'lef/zpdk45_std.lef'
                path.write_text(change(path.read_text()))
            with self.subTest(label):
                self.failing('LEF is malformed')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'lef/zpdk45_std.lef'
        path.write_text(path.read_text().replace(lef_macro('INV_X1'), PIN_MACRO.replace('DIRECTION', 'D!RECTION')))
        self.failing('legacy')                                                   # the older leg is judged alike

    def test_a_legacy_timing_cell_without_a_physical_master_fails_the_gate_with_matching_hashes(self):
        stage_kit(self.root)
        rewrite_liberty(self.root/ux.VARIANTS/'4.5', 'zpdk45_std__tt.lib', with_orphan)
        receipt = self.failing('ORPHAN_X1')
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_a_newer_only_path_behind_a_directory_link_is_found_whatever_the_first_inventory_held(self):
        declared = 'share/feature/*.tbl'
        stage_kit(self.root)
        self.add_five('share/feature/timing.tbl', b'table')

        def relink(tree, tag, number):
            if tag == '4.5':                                  # the switch removed the file; the bytes stay behind a link
                (tree/'share/kept').mkdir(parents=True)
                (tree/'share/kept/kept.tbl').write_bytes(b'table')
                (tree/'share/feature').mkdir()                    # the switch pruned the emptied folder
                os.symlink('../kept', tree/'share/feature/older_link')
        receipt = self.run_ux(switch=self.switching(relink), five_only=[declared])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                         ('FAIL', 0))
        shutil.rmtree(self.root)
        stage_kit(self.root)
        self.add_five('share/feature/timing.tbl', b'table')
        self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')

    def test_the_reachable_inventory_enters_links_and_refuses_a_cycle(self):
        top = Path(self.dir.name)/'tree'
        (top/'a/inner').mkdir(parents=True)
        (top/'a/inner/file.txt').write_text('x')
        os.symlink('inner', top/'a/twin')                     # a second path to the same folder
        os.symlink('../b', top/'a/b_link')
        (top/'b').mkdir()
        (top/'b/leaf').write_text('y')
        names = ux.reachable_paths(top, ())
        self.assertLessEqual({'a/inner/file.txt', 'a/twin/file.txt', 'a/b_link/leaf'}, names)
        self.assertEqual(ux.inventory(top, ()) & {'a/twin/file.txt'}, set())     # the plain inventory never enters
        for label, link, target in (('an ancestor', 'a/inner/up', '..'), ('the tree itself', 'a/self', '.'),
                                    ('a cycle through two links', 'b/a_link', '../a')):
            os.symlink(target, top/link)
            with self.subTest(label), self.assertRaisesRegex(ValueError, 'directory link back to an ancestor'):
                ux.reachable_paths(top, ())
            (top/link).unlink()
        self.assertEqual(ux.reachable_paths(top, ()), names)
        with patch.object(ux.os, 'listdir', side_effect=PermissionError):
            with self.assertRaises(OSError):
                ux.reachable_paths(top, ())

    def test_a_timing_file_only_the_newer_record_selects_must_leave_with_the_downgrade(self):
        stage_kit(self.root)
        old, new = 'zpdk45_std__tt.lib', 'zpdk45_euler__tt.lib'
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            directory = base/LIBRARY/'liberty'
            (directory/old).rename(directory/new)
            table = json.loads((directory/'record.json').read_text())
            table['files'][new] = table['files'].pop(old)
            (directory/'record.json').write_text(json.dumps(table))
        stale = (self.root/ux.VARIANTS/'5.0'/LIBRARY/'liberty'/new).read_bytes()

        def keeping(tree, tag, number):
            if tag == '4.5':                                  # a complete 4.5 timing set, and the extra library
                (tree/LIBRARY/'liberty'/new).write_bytes(stale)
        receipt = self.run_ux(switch=self.switching(keeping))
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                         ('FAIL', 0))
        self.assertEqual(receipt['metrics']['newer_only_files'], 4)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_the_executable_bit_is_part_of_the_round_trip_digest(self):
        stage_kit(self.root)
        cli = self.root/'tools/zpdk45_cli.py'
        cli.chmod(0o755)

        def dropping(tree, tag, number):
            if number == 3:
                (tree/'tools/zpdk45_cli.py').chmod(0o644)
        receipt = self.run_ux(switch=self.switching(dropping))
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.round_trip_identical']), ('FAIL', 0))
        self.assertIn('tools/zpdk45_cli.py', receipt['summary'])
        before = ux.digest(self.root)
        cli.chmod(0o644)
        self.assertNotEqual(ux.digest(self.root)['tools/zpdk45_cli.py'], before['tools/zpdk45_cli.py'])
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_a_special_file_in_the_installed_tree_fails_at_once_instead_of_blocking(self):
        stage_kit(self.root)

        def fifo(tree, tag, number):
            if number == 1:
                os.mkfifo(tree/'share_pipe')

        def expire(*_):
            raise AssertionError('the inventory waited for a pipe')
        previous = signal.signal(signal.SIGALRM, expire)
        signal.alarm(60)
        try:
            receipt = self.failing('unsupported special file', switch=self.switching(fifo))
            pipe = Path(self.dir.name)/'pipe'
            os.mkfifo(pipe)
            with self.assertRaises(ValueError):
                ux._readable(pipe)
            os.symlink(pipe, Path(self.dir.name)/'pipe_link')
            with self.assertRaises(ValueError):
                ux._readable(Path(self.dir.name)/'pipe_link')
            self.assertFalse(ux._readable(self.dir.name))                           # a folder is no file
            self.assertFalse(ux._readable(Path(self.dir.name)/'absent'))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_compiled_modules_of_a_removed_source_stay_visible_to_the_downgrade_check(self):
        import importlib.util
        source = 'share/euler.py'
        for label, leftover in (('beside the source', 'share/euler.pyc'),
                                ('in a cache folder', importlib.util.cache_from_source(source))):
            stage_kit(self.root)
            for base in (self.root, self.root/ux.VARIANTS/'5.0'):
                (base/source).parent.mkdir(parents=True, exist_ok=True)
                (base/source).write_text('x = 1\n')

            def compiling(tree, tag):
                ux.staged_switch(tree, tag)
                if tag == '4.5':
                    (tree/leftover).parent.mkdir(parents=True, exist_ok=True)
                    (tree/leftover).write_bytes(b'\0bytecode')
            with self.subTest(label):
                self.assertEqual(ux.module_path(leftover), source)
                receipt = self.run_ux(switch=compiling, five_only=[source])
                self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                                 ('FAIL', 0))
            shutil.rmtree(self.root)
        stage_kit(self.root)                                              # the same declaration passes without bytecode
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/source).parent.mkdir(parents=True, exist_ok=True)
            (base/source).write_text('x = 1\n')
        self.assertEqual(self.run_ux(five_only=[source])['verdict'], 'PASS')

    def test_a_directory_link_keeps_a_newer_only_file_reachable_after_the_downgrade(self):
        declared = 'share/only/timing.tbl'
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/declared).parent.mkdir(parents=True, exist_ok=True)
            (base/declared).write_text('table')

        def relocating(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':                                              # the file moves, its folder becomes a link
                (tree/'share/retained').mkdir(parents=True)
                (tree/'share/retained/timing.tbl').write_text('table')
                shutil.rmtree(tree/'share/only', ignore_errors=True)       # the switch already pruned it
                os.symlink('retained', tree/'share/only')
        receipt = self.run_ux(switch=relocating, five_only=[declared])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                         ('FAIL', 0))
        shutil.rmtree(self.root)
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/declared).parent.mkdir(parents=True, exist_ok=True)
            (base/declared).write_text('table')
        self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')

    def add_five(self, relative, data=b'x'):
        """A file that exists in the 5.0 views of the kit and in its 5.0 overlay."""
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/relative).parent.mkdir(parents=True, exist_ok=True)
            (base/relative).write_bytes(data)

    def switching(self, after):
        """A staged switch that calls `after(tree, tag, number)` once the switch of the `number`th leg is done."""
        calls = []

        def switch(tree, tag):
            ux.staged_switch(tree, tag)
            calls.append(tag)
            after(tree, tag, len(calls))
        return switch

    def test_a_link_made_by_the_switch_or_the_install_must_stay_inside_the_kit(self):
        outside = Path(self.dir.name)/'outside.gds'
        stage_kit(self.root)
        outside.write_bytes((self.root/LIBRARY/'gds/INV_X1.gds').read_bytes())

        def linking(tree, tag, number):
            if tag == '5.0':                                    # the link appears only after the first copy was checked
                target = tree/LIBRARY/'gds/INV_X1.gds'
                target.unlink()
                os.symlink(outside, target)
        self.failing('link leaves', switch=self.switching(linking))
        switch, install = self.installed_only_kit()

        def installing(tree, tag):
            out = install(tree, tag)
            if tag == '5.0':
                (out/LIBRARY/'gds/INV_X1.gds').unlink()
                os.symlink(outside, out/LIBRARY/'gds/INV_X1.gds')
            return out
        self.failing('link leaves', switch=switch, install=installing)
        self.assertEqual(self.run_ux(switch=switch, install=install)['verdict'], 'PASS')     # the same adapter, no link

    def test_the_manifest_covers_the_bytes_behind_a_link(self):
        stage_kit(self.root)
        extra = LIBRARY/'doc/notes.txt'
        self.add_five(extra, b'notes')
        target = self.root/extra
        shutil.copyfile(target, self.root/'copy.txt')
        target.unlink()
        os.symlink('../../../copy.txt', target)
        first = ux.digest(self.root)[extra.as_posix()]
        (self.root/'copy.txt').write_bytes(b'other bytes')
        self.assertNotEqual(ux.digest(self.root)[extra.as_posix()], first)
        # A link whose target sits where the manifest does not look (the overlay folder) is still read through.
        stage_kit(self.root)
        self.add_five(extra, b'notes')

        def retarget(tree, tag, number):
            if tag == '5.0':
                view = tree/ux.VARIANTS/'5.0'/extra
                (tree/extra).unlink(missing_ok=True)
                os.symlink(os.path.relpath(view, tree/extra.parent), tree/extra)
                if number == 3:
                    view.write_bytes(b'other notes')                                 # same name, other bytes
        receipt = self.failing(switch=self.switching(retarget))
        self.assertEqual(receipt['metrics']['check.round_trip_identical'], 0, receipt['summary'])
        self.assertIn('notes.txt', receipt['summary'])

    def test_scratch_names_are_excluded_only_at_the_top_of_the_copy(self):
        stage_kit(self.root)
        for relative in ('build/pdk/x.txt', 'share/build/y.txt', '.git/config', 'share/.git/z.txt'):
            (self.root/relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root/relative).write_text('x')
        table = ux.digest(self.root)
        self.assertFalse({'build/pdk/x.txt', '.git/config'} & set(table))
        self.assertLessEqual({'share/build/y.txt', 'share/.git/z.txt'}, set(table))
        self.assertLessEqual({'share/build/y.txt', 'share/.git/z.txt'}, ux.inventory(self.root))
        self.assertFalse({'build/pdk/x.txt', '.git/config'} & ux.inventory(self.root))
        copy = Path(self.dir.name)/'copy'
        shutil.copytree(self.root, copy, symlinks=True, ignore=ux._ignored(self.root))
        self.assertFalse((copy/'build').exists() or (copy/'.git').exists())
        self.assertTrue((copy/'share/build/y.txt').is_file() and (copy/'share/.git/z.txt').is_file())
        self.assertEqual(sorted(p.name for p in copy.rglob('*') if p.name == 'build'), ['build'])

    def test_a_declared_file_moved_into_a_nested_build_folder_is_still_a_leftover(self):
        declared = 'share/feature/timing.tbl'
        stage_kit(self.root)
        self.add_five(declared, b'table')

        def moving(tree, tag, number):
            if tag == '4.5':
                (tree/'share/feature/build').mkdir(parents=True)
                (tree/'share/feature/build/timing.tbl').write_bytes(b'table')
        receipt = self.run_ux(switch=self.switching(moving), five_only=['share/feature/*.tbl'])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']), ('FAIL', 0))
        self.assertEqual(self.run_ux(five_only=['share/feature/*.tbl'])['verdict'], 'PASS')    # removed for real

    def test_a_per_cell_file_of_a_cell_only_the_euler_inventory_has_must_leave_with_the_downgrade(self):
        from generators.digital.stdcells.euler_v2 import NAMES
        self.assertEqual(sorted(set(NAMES) - set(LEGACY_CELLS)), sorted(EULER_ONLY))
        stage_kit(self.root)
        for name in EULER_ONLY:
            def keeping(tree, tag, number, name=name):
                if tag == '4.5':
                    (tree/LIBRARY/'gds'/(name + '.gds')).write_bytes(b'left over')
            with self.subTest(name):
                receipt = self.run_ux(switch=self.switching(keeping))
                self.assertEqual((receipt['verdict'], receipt['metrics']['check.older_has_no_newer_only_files']),
                                 ('FAIL', 0))
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_the_round_trip_digest_covers_installed_bytecode(self):
        source, compiled = 'share/model_release.py', 'share/model_release.pyc'
        stage_kit(self.root)
        self.add_five(source, b'RELEASE = 5.0\n')
        self.add_five(compiled, b'\0compiled 5.0')

        def corrupting(tree, tag, number):
            if tag == '5.0' and number == 3:
                (tree/compiled).write_bytes(b'\0compiled 4.0')
        receipt = self.run_ux(switch=self.switching(corrupting), five_only=[source])
        self.assertEqual((receipt['verdict'], receipt['metrics']['check.round_trip_identical']), ('FAIL', 0))
        self.assertIn('model_release.pyc', receipt['summary'])
        self.assertEqual(self.run_ux(five_only=[source])['verdict'], 'PASS')
        cache = 'share/__pycache__/model_release.cpython-312.pyc'
        self.add_five(cache, b'\0cached')
        self.assertLessEqual({compiled, cache}, set(ux.digest(self.root)))        # bytecode and cache folders are listed

    def test_a_root_cache_folder_and_an_explicit_bytecode_declaration_follow_their_modules(self):
        import importlib.util
        source, leftover = 'release_module.py', importlib.util.cache_from_source('release_module.py')
        self.assertEqual(ux.module_path(leftover), source)           # the cache folder at the root has no slash before it
        self.assertEqual(ux.module_path('a/__pycache__/m.cpython-312.pyc'), 'a/m.py')
        stage_kit(self.root)
        self.add_five(source, b'x = 1\n')

        def compiling(tree, tag, number):
            if number == 2:
                (tree/leftover).parent.mkdir(exist_ok=True)
                (tree/leftover).write_bytes(b'\0bytecode')
            elif number == 3:
                (tree/leftover).unlink()
        receipt = self.failing(switch=self.switching(compiling), five_only=[source])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
        compiled = 'share/kit_util.pyc'                              # declared as the file it is, not as a module
        self.add_five(compiled, b'\0bytecode')
        receipt = self.run_ux(five_only=[compiled])
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])

        def kept(tree, tag, number):
            if number == 2:
                (tree/compiled).parent.mkdir(parents=True, exist_ok=True)     # the switch pruned the emptied folder
                (tree/compiled).write_bytes(b'\0bytecode')
        self.assertEqual(self.failing(switch=self.switching(kept), five_only=[compiled])
                         ['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_an_explicit_cache_folder_payload_is_staged_and_an_undeclared_cache_is_not(self):
        stage_kit(self.root)
        cache = 'share/__pycache__/payload.cpython-312.pyc'
        self.add_five(cache, b'\0payload')
        self.add_five('share/__pycache__/other.cpython-312.pyc', b'\0cache')
        copy = Path(self.dir.name)/'copy'
        shutil.copytree(self.root, copy, symlinks=True, ignore=ux._ignored(self.root, ux._explicit(self.root, [cache])))
        self.assertEqual(sorted(path.name for path in (copy/'share/__pycache__').iterdir()), ['payload.cpython-312.pyc'])
        self.assertTrue((copy/ux.VARIANTS/'5.0'/cache).is_file())
        self.assertEqual(self.run_ux(five_only=[cache])['verdict'], 'PASS')

    def test_cache_payloads_are_kept_by_the_inventory_rules_of_every_declaration(self):
        stage_kit(self.root)
        cache = 'share/__pycache__/'
        self.add_five(cache + 'payload.cpython-312.pyc', b'\0payload')
        self.add_five(cache + 'other.cpython-312.pyc', b'\0cache')

        def copied(keep):
            copy = Path(self.dir.name)/'copy'
            shutil.rmtree(copy, ignore_errors=True)
            shutil.copytree(self.root, copy, symlinks=True, ignore=ux._ignored(self.root, keep))
            return sorted(path.name for path in (copy/'share/__pycache__').iterdir()) \
                if (copy/'share/__pycache__').exists() else []
        for declared in (cache + 'payload.cpython-*.pyc', 'share/payload.py'):          # a glob; the module of the bytecode
            with self.subTest(declared):
                self.assertEqual(copied(ux._explicit(self.root, [declared])), ['payload.cpython-312.pyc'])
                self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')
        self.assertEqual(copied(ux._explicit(self.root, [])), [])
        shared = self.root/cache/'shared.dat'                                            # kept by an inherited entry
        shared.write_bytes(b'shared')
        config = ux.read_marker(self.root)
        ux.write_marker(self.root, {**config, 'inherited': [{'files': [cache + 'shared.dat']}]})
        self.assertEqual(copied(ux._explicit(self.root, [])), ['shared.dat'])
        self.assertEqual(self.run_ux()['verdict'], 'PASS')
        nested = cache + 'sub/__pycache__/payload.cpython-312.pyc'          # the module sits beside the inner cache
        self.add_five(nested, b'\0nested')

        def corrupting(tree, tag, number):
            if number == 3 and (tree/nested).exists():        # a pruned payload would pass unseen
                (tree/nested).write_bytes(b'\0other')
        for declared in (nested, cache + 'sub/payload.py', 'share/*.pyc', 'share/**'):
            ux.write_marker(self.root, {**config, 'inherited': [{'files': [declared]}]})
            with self.subTest(declared):
                self.assertIn('payload.cpython-312.pyc', self.failing(switch=self.switching(corrupting))['summary'])

    def test_a_declaration_iterator_is_read_once(self):
        stage_kit(self.root)
        self.failing('match no installed file', five_only=iter(['share/absent.index']))

    def test_an_unrelated_cache_folder_is_not_listed(self):
        if os.geteuid() == 0:
            self.skipTest('a privileged user can list any folder')
        stage_kit(self.root)
        (self.root/'random/__pycache__').mkdir(parents=True)
        (self.root/'random/__pycache__/x.cpython-312.pyc').write_bytes(b'\0x')
        (self.root/'random/__pycache__').chmod(0)
        (self.root/'random/data').mkdir()
        self.add_five('random/data/t.index', b'index')
        self.add_five('share/__pycache__/p.cpython-312.pyc', b'\0p')
        self.add_five('random/table.index', b'index')
        try:
            self.assertEqual(self.run_ux()['verdict'], 'PASS')
            for declared in ('[s]hare/__pycache__/p.cpython-*.pyc', 'random/data/*.index', 'random/data/t.inde?',
                             'random/table.index', 'random/table.inde[x]', 'random/table.inde?'):
                with self.subTest(declared):
                    self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')
            for declared in ('random/__pycache__/x.dat', '[r]andom/x.py', 'random/*.dat',     # reachable: still read
                             'random/x.p?', 'random/x.p[y]'):
                with self.subTest(declared):
                    self.failing('Permission denied', five_only=[declared])
        finally:
            (self.root/'random/__pycache__').chmod(0o755)

    def test_a_cache_is_reached_only_by_a_pattern_that_can_match_a_file_in_it_or_its_module(self):
        cache = 'random/__pycache__'
        for pattern in ('random/x.py', 'random/x.p?', 'random/x.p[y]', 'random/x.?y', 'random/x[.]py', 'random/x?py',
                        'random/[!/]*[y]', 'random/?.py', '*.py', 'random/[,-0].py', 'random/__pycache__/x.dat'):
            with self.subTest(reached=pattern):
                self.assertTrue(ux._reaches(pattern, cache))
        for pattern in ('random/table.index', 'random/table.inde[x]', 'random/table.inde?', 'random/x.p[x]',
                        'random/a.b.py', 'random/[.].py', 'random/[/]x.py', 'random/sub/x.p?', 'random/x.pyc'):
            with self.subTest(unreached=pattern):             # `a.b.<tag>.pyc` never stands for `a.b.py`
                self.assertFalse(ux._reaches(pattern, cache))
        self.assertTrue(ux._reaches('x.p?', '__pycache__'))
        self.assertFalse(ux._reaches('x.inde?', '__pycache__'))

    def test_an_unreadable_regular_file_on_the_downgraded_leg_fails(self):
        if os.geteuid() == 0:
            self.skipTest('a privileged user can read any file')
        stage_kit(self.root)
        (self.root/'share').mkdir(exist_ok=True)
        (self.root/'share/shared.txt').write_text('x\n')

        def locked(mode):
            def switch(tree, tag, number):
                if number in (2, 3):
                    (tree/'share/shared.txt').chmod(mode if number == 2 else 0o644)
            return self.switching(switch)
        self.assertEqual(self.run_ux(switch=locked(0o644))['verdict'], 'PASS')
        try:
            self.failing('PermissionError', switch=locked(0))
        finally:
            (self.root/'share/shared.txt').chmod(0o644)

    def test_a_special_file_on_the_downgraded_leg_fails_at_once(self):
        stage_kit(self.root)

        def fifo(tree, tag, number):
            if number == 2:
                os.mkfifo(tree/'share_pipe')
            elif number == 3:
                (tree/'share_pipe').unlink()                         # the round trip alone would not notice it

        def expire(*_):
            raise AssertionError('the inventory waited for a pipe')
        previous = signal.signal(signal.SIGALRM, expire)
        signal.alarm(60)
        try:
            self.failing('unsupported special file', switch=self.switching(fifo))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def test_a_declared_file_must_resolve_to_an_installed_file_not_a_folder(self):
        declared = 'share/euler/timing.tbl'

        def folder(tree, tag, number):
            if tag == '5.0':
                (tree/declared).mkdir(parents=True, exist_ok=True)
            elif (tree/declared).is_dir():
                (tree/declared).rmdir()                          # it disappears on the downgrade
        stage_kit(self.root)
        receipt = self.failing('match no installed file', switch=self.switching(folder), five_only=[declared])
        self.assertIn(declared, receipt['summary'])
        self.assertNotIn('check.older_has_no_newer_only_files', receipt['metrics'])
        self.assertTrue(ux._readable(self.root/LIBRARY/'gds/INV_X1.gds'))
        self.assertFalse(ux._readable(self.root/LIBRARY))                        # a folder
        os.symlink('absent', self.root/'dangling')
        self.assertFalse(ux._readable(self.root/'dangling'))
        self.add_five(declared)                                                 # the same declaration with a file passes
        self.assertEqual(self.run_ux(five_only=[declared])['verdict'], 'PASS')

    def test_the_gate_applies_the_installed_flows_version_rule(self):
        stage_kit(self.root, '5.0', pair=('4.5', '5.0'))
        marker = ux.read_marker(self.root)
        ux.write_marker(self.root, {**marker, 'version': '5.1', 'selectable_versions': ['4.5', '5.1']})
        for newer in ('5.1', '5.0'):
            self.failing(newer=newer)
        switch, install = self.installed_only_kit()                    # a projected marker above 5.0 is refused alike
        with self.assertRaisesRegex(ValueError, 'unknown'):
            kit_select.installed_profile(self.root_of_projected(install, '5.1'))

    def root_of_projected(self, install, tag):
        out = Path(self.dir.name)/'projected'
        out.mkdir()
        ux.write_marker(out, {'version': tag})
        return out

    def test_the_gate_judges_the_installed_marker_as_the_flow_does(self):
        switch, install = self.installed_only_kit()

        def wrong(tree, tag):
            out = install(tree, tag)
            (out/'tech/kit.json').write_text(json.dumps({'version': '4.99'}))
            return out
        self.failing(switch=switch, install=wrong)

    def test_an_unlistable_directory_fails_the_inventory_and_is_still_cleaned_up(self):
        stage_kit(self.root)
        real_scandir = os.scandir
        blocked = []

        def unlistable(path='.'):
            if blocked and str(path).endswith(blocked[0]):
                raise PermissionError(13, 'denied', str(path))
            return real_scandir(path)
        nested = (LIBRARY/'gds').as_posix()

        def lister(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                blocked.append(nested)
        with patch('os.scandir', unlistable):
            receipt = self.failing('PermissionError', switch=lister)
        self.assertNotIn('check.older_has_no_newer_only_files', receipt['metrics'])
        self.assertNotIn('check.profile_older', receipt['metrics'])       # the walk of the installed tree fails first
        with patch('os.scandir', unlistable):
            blocked[:] = ['gds']
            with self.assertRaises(PermissionError):
                ux.digest(self.root)
            with self.assertRaises(PermissionError):
                ux._files(self.root)
        if os.geteuid() == 0:
            self.skipTest('a privileged user can list any directory')
        folder = self.root/LIBRARY/'gds'
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        with self.assertRaises(PermissionError):
            ux.digest(self.root)
        folder.chmod(0o700)

    def installed_only_kit(self):
        """Source tree with the marker only; each install builds `build/pdk` from the overlay of its version."""
        stage_kit(self.root, installed_only=True)

        def switch(tree, tag):                                      # like set_version.py: the marker only
            config = ux.read_marker(tree)
            config['version'] = tag
            ux.write_marker(tree, config)

        def install(tree, tag, built=None):
            out = Path(tree)/'build/pdk'
            ux._force_remove(out)
            shutil.copytree(Path(tree)/ux.VARIANTS/(built or tag), out)
            (out/'tech').mkdir(exist_ok=True)
            (out/'tech/kit.json').write_text(json.dumps({'version': built or tag}))   # projected marker
            return out
        return switch, install

    def test_installed_views_are_built_and_compared_after_each_switch(self):
        switch, install = self.installed_only_kit()
        receipt = self.run_ux(switch=switch, install=install)
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual(receipt['metrics']['newer_only_files'], 3)
        # An install that ignores the selection is caught.
        self.failing(switch=switch, install=lambda tree, tag: install(tree, tag, built='5.0'))
        # An install that produces nothing is caught.
        self.failing('produced no directory', switch=switch, install=lambda tree, tag: Path(tree)/'absent')
        # An install whose result changes between two builds of the same version is caught.
        count = []

        def drifting(tree, tag):
            out = install(tree, tag)
            count.append(tag)
            if tag == '5.0' and count.count('5.0') == 2:
                (out/LIBRARY/'gds/INV_X1.gds').write_bytes(b'drift')
            return out
        self.assertEqual(self.run_ux(switch=switch, install=drifting)['verdict'], 'FAIL')

    def test_a_kit_marker_without_selectable_versions_is_unsupported(self):
        stage_kit(self.root)
        ux.write_marker(self.root, {'version': '5.0'})               # the marker an installation carries
        self.assertEqual(self.run_ux()['verdict'], 'UNSUPPORTED')

    def test_a_cdl_master_spelled_differently_from_its_macro_fails_the_gate_in_both_views(self):
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'cdl/zpdk45_std.cdl'
            path.write_text(path.read_text().replace('.SUBCKT INV_X1 A Y', '.SUBCKT iNV_X1 A Y', 1))
        self.failing('spells INV_X1 differently')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'cdl/zpdk45_std.cdl'
        path.write_text(path.read_text().replace('.SUBCKT INV_X1 A Y', '.SUBCKT iNV_X1 A Y', 1))
        receipt = self.failing('legacy SPICE view spells INV_X1 differently')
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_an_invalid_lef_mask_fails_the_gate_in_both_views(self):
        broken = PIN_MACRO.replace('RECT 0.1', 'RECT MASK E 0.1')
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'lef/zpdk45_std.lef'
            path.write_text(path.read_text().replace(lef_macro('INV_X1'), broken))
        self.failing('LEF is malformed')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'lef/zpdk45_std.lef'
        path.write_text(path.read_text().replace(lef_macro('INV_X1'), broken))
        self.failing('legacy LEF is malformed')

    def test_a_marker_component_list_that_turns_malformed_on_the_downgrade_leg_fails(self):
        stage_kit(self.root)

        def malformed(tree, tag, number):
            if tag == '4.5':
                config = ux.read_marker(tree)
                config['components'] = 42
                ux.write_marker(tree, config)
        receipt = self.failing('components must be a list of objects', switch=self.switching(malformed))
        self.assertNotIn('check.profile_older', receipt['metrics'])
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def test_a_directory_link_back_to_an_ancestor_cannot_hide_a_retained_file(self):
        stage_kit(self.root)
        self.add_five('share/feature/older_link/genuine.tbl', b'table')

        def hiding(tree, tag, number):
            if number == 2:                                   # under 4.5 the bytes stay, under another name
                (tree/'share/feature').mkdir(parents=True, exist_ok=True)    # the switch pruned the emptied folders
                (tree/'share/feature/kept.tbl').write_bytes(b'table')
                os.symlink('.', tree/'share/feature/older_link')
        receipt = self.failing('directory link back to an ancestor', switch=self.switching(hiding),
                               five_only=['share/feature/older_link/*.tbl'])
        self.assertNotEqual(receipt['metrics'].get('check.older_has_no_newer_only_files'), 1)
        shutil.rmtree(self.root)
        stage_kit(self.root)
        self.add_five('share/feature/older_link/genuine.tbl', b'table')
        self.assertEqual(self.run_ux(five_only=['share/feature/older_link/*.tbl'])['verdict'], 'PASS')

    def test_a_release_specific_output_without_a_declaration_must_leave_with_the_downgrade(self):
        extra = 'share/zpdk45/euler-v2-manifest.json'
        stage_kit(self.root)
        self.add_five(extra, b'{}')
        stock = self.run_ux()
        self.assertEqual((stock['verdict'], stock['metrics']['newer_only_files']), ('PASS', 4), stock['summary'])

        def restoring(tree, tag, number):
            if number == 2:                                   # the downgrade restores the same bytes under 4.5
                (tree/extra).parent.mkdir(parents=True, exist_ok=True)
                (tree/extra).write_bytes(b'{}')
        receipt = self.failing('older_has_no_newer_only_files', switch=self.switching(restoring))
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_clean_older_install_decides_what_an_unstaged_downgrade_may_keep(self):
        extra = 'share/zpdk45/euler-v2-manifest.json'
        stage_kit(self.root, installed_only=True)
        (self.root/ux.VARIANTS).rename(self.root/'.variants')         # no overlays: the gate must install again
        for relative in (extra, 'share/zpdk45/other.json'):
            (self.root/'.variants/5.0'/relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root/'.variants/5.0'/relative).write_bytes(b'{}')

        def switch(tree, tag):
            config = ux.read_marker(tree)
            config['version'] = tag
            ux.write_marker(tree, config)

        def installing(forgotten):
            def install(tree, tag):                           # keeps its destination, like `make pdk`
                out = tree/'build/pdk'
                shutil.copytree(tree/'.variants'/tag, out, dirs_exist_ok=True)
                mine = ux._files(tree/'.variants'/tag, True)
                for relative in sorted(ux._files(tree/'.variants/5.0', True) - mine,
                                       key=lambda p: len(p.parts), reverse=True):
                    if relative.as_posix() != forgotten:
                        drop(out/relative)
                (out/'tech').mkdir(exist_ok=True)
                (out/'tech/kit.json').write_text(json.dumps({'version': tag}))
                return out
            return install
        receipt = self.run_ux(switch=switch, install=installing(None))
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        receipt = self.failing('older_has_no_newer_only_files', switch=switch, install=installing(extra))
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_staged_switch_keeps_the_executable_bit_of_a_script_that_returns(self):
        script = 'bin/euler-report'
        stage_kit(self.root)
        self.add_five(script, b'#!/bin/sh\n')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/script).chmod(0o755)
        for tag in ('4.5', '5.0'):
            ux.staged_switch(self.root, tag)
        self.assertEqual((self.root/script).stat().st_mode & 0o777, 0o755)
        receipt = self.run_ux(five_only=[script])
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual(receipt['metrics']['check.round_trip_identical'], 1)

    def test_a_declaration_through_a_directory_link_matches_on_the_first_leg(self):
        stage_kit(self.root)
        (self.root/'share/real').mkdir(parents=True)
        (self.root/'share/real/terms.tbl').write_bytes(b'terms')
        os.symlink('real', self.root/'share/euler')

        def relink(tree, tag, number):
            link = tree/'share/euler'
            if number == 2:                                   # the downgrade removes the link
                link.unlink()
            elif number == 3 and not link.is_symlink():       # the return restores it
                os.symlink('real', link)
        receipt = self.run_ux(switch=self.switching(relink), five_only=['share/euler/terms.tbl'])
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertGreaterEqual(receipt['metrics']['newer_only_files'], 1)
        self.failing('match no installed file', five_only=['share/euler/absent.tbl'])      # a regular file is still required
        (self.root/'share/real/terms.tbl').unlink()
        (self.root/'share/real/terms.tbl').mkdir()                                       # a folder is no file
        self.failing('match no installed file', switch=self.switching(relink), five_only=['share/euler/terms.tbl'])

    def test_a_legacy_leg_with_swapped_timing_corners_fails_the_gate(self):
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'liberty/record.json'
        table = json.loads(path.read_text())
        files = table['files']
        files['zpdk45_std__ss.lib']['corner'], files['zpdk45_std__ff.lib']['corner'] = 'ff', 'ss'
        path.write_text(json.dumps(table))
        receipt = self.failing('is not characterized at the')
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def breaking(self, tag, change):
        """A switch that applies `change(config)` to the marker once it has switched to `tag`."""
        def after(tree, current, number):
            if current == tag:
                config = ux.read_marker(tree)
                change(config)
                ux.write_marker(tree, config)
        return self.switching(after)

    def test_the_tap_cell_missing_from_every_euler_view_fails_the_gate(self):
        stage_kit(self.root)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            without_cell(base, EULER_CELLS, 'TAPCELL_X1', '5.0')
        self.failing('lacks cells TAPCELL_X1')

    def test_a_cdl_header_the_merge_cannot_read_fails_the_gate_on_both_legs(self):
        good = '.SUBCKT INV_X1 A Y\n'
        for bad in ('.SUBCKT\tINV_X1 A Y\n', '.SUBCKT INV_X1 A\n+ Y\n'):
            for tag in ('4.5', '5.0'):
                stage_kit(self.root)
                paths = [self.root/ux.VARIANTS/tag/LIBRARY/'cdl/zpdk45_std.cdl']
                paths += [self.root/LIBRARY/'cdl/zpdk45_std.cdl'] * (tag == '5.0')
                for path in paths:
                    path.write_text(path.read_text().replace(good, bad, 1))
                with self.subTest(header=bad, tag=tag):
                    receipt = self.failing('single-line form')
                    self.assertNotIn('check.profile_newer_again', receipt['metrics'])
                shutil.rmtree(self.root)

    def test_a_required_view_replaced_by_a_pipe_fails_at_once_on_the_downgrade_leg(self):
        stage_kit(self.root)

        def pipe(tree, tag, number):
            if tag == '4.5':
                lef = tree/LIBRARY/'lef/zpdk45_std.lef'
                lef.unlink()
                os.mkfifo(lef)

        def expire(*_):
            raise AssertionError('the gate waited for a pipe')
        previous = signal.signal(signal.SIGALRM, expire)
        signal.alarm(60)
        try:
            receipt = self.failing('legacy view missing or unreadable', switch=self.switching(pipe))     # leftovers are 0
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_the_marker_as_received_binds_every_leg_and_its_declared_fields_are_validated(self):
        stage_kit(self.root)
        original = ux.read_marker(self.root)
        cases = (('differ from the config', lambda c: c.update(selectable_versions=['3.0', '4.5'])),
                 ('non_mos_devices', lambda c: c.update(non_mos_devices=None)),
                 ('release', lambda c: c['components'][0].update(release='bad')))
        for message, change in cases:
            with self.subTest(message=message, leg='downgrade'):
                receipt = self.failing(message, switch=self.breaking('4.5', change))
                self.assertNotIn('check.profile_older', receipt['metrics'])
            if message != 'differ from the config':
                config = json.loads(json.dumps(original))              # the marker as received is judged at selection
                change(config)
                ux.write_marker(self.root, config)
                with self.subTest(message=message, leg='entry'):
                    self.failing(message)
                ux.write_marker(self.root, original)
        self.assertEqual(self.run_ux()['verdict'], 'PASS')

    def installing_extra(self, retained):
        """An installer that keeps its destination, like `make pdk`, and writes an index no overlay names on 5.0."""
        extra = 'share/euler-v2-index.json'

        def install(tree, tag):
            out = tree/'build/pdk'
            shutil.copytree(tree/ux.VARIANTS/tag, out, dirs_exist_ok=True)
            gone = ux._files(tree/ux.VARIANTS/'5.0', True) - ux._files(tree/ux.VARIANTS/tag, True)
            for relative in sorted(gone, key=lambda p: len(p.parts), reverse=True):
                drop(out/relative)
            if tag == '5.0':
                (out/extra).parent.mkdir(parents=True, exist_ok=True)
                (out/extra).write_bytes(b'{}')
            elif not retained:
                drop(out/extra)
                drop((out/extra).parent)                          # and its folder once it is empty
            (out/'tech').mkdir(exist_ok=True)
            (out/'tech/kit.json').write_text(json.dumps({'version': tag}))
            return out
        return install

    def test_an_output_of_the_installer_that_no_overlay_names_must_leave_with_the_downgrade(self):
        switch, _ = self.installed_only_kit()                          # overlays present; the installer writes the rest
        receipt = self.run_ux(switch=switch, install=self.installing_extra(retained=False))
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        receipt = self.failing('older_has_no_newer_only_files', switch=switch, install=self.installing_extra(retained=True))
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_gds_units_of_zero_fail_the_gate_in_both_views(self):
        good = record(3, 5, _real(0.001) + _real(1e-9))
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'gds/INV_X1.gds'
            path.write_bytes(path.read_bytes().replace(good, record(3, 5, bytes(16))))
        self.failing('UNITS')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'gds/INV_X1.gds'
        path.write_bytes(path.read_bytes().replace(good, record(3, 5, bytes(16))))
        self.failing('UNITS')

    def test_an_unreadable_lef_symmetry_fails_the_gate_in_both_views(self):
        broken = lef_macro('INV_X1').replace('  PIN A', f'  SYMMETRY R{91} ;\n  PIN A')
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            path = base/LIBRARY/'lef/zpdk45_std.lef'
            path.write_text(path.read_text().replace(lef_macro('INV_X1'), broken))
        self.failing('LEF is malformed')
        stage_kit(self.root)
        path = self.root/ux.VARIANTS/'4.5'/LIBRARY/'lef/zpdk45_std.lef'
        path.write_text(path.read_text().replace(lef_macro('INV_X1'), broken))
        self.failing('legacy LEF is malformed')

    def test_the_euler_cdl_under_a_legacy_leg_fails_the_gate(self):
        stage_kit(self.root)
        cdl = LIBRARY/'cdl/zpdk45_std.cdl'
        (self.root/ux.VARIANTS/'4.5'/cdl).write_bytes((self.root/ux.VARIANTS/'5.0'/cdl).read_bytes())
        receipt = self.failing('later-release masters')
        self.assertNotIn('check.profile_older', receipt['metrics'])

    def test_declared_projected_marker_fields_fail_the_gate_unless_valid_or_omitted(self):
        switch, install = self.installed_only_kit()

        def projecting(extra):
            def build(tree, tag):
                out = install(tree, tag)
                (out/'tech/kit.json').write_text(json.dumps({'version': tag, **extra}))
                return out
            return build
        for extra in ({'thkox_body_modes': None}, {'extended_reader_from': 'bad'}, {'thkox_body_modes': ['separate']}):
            with self.subTest(extra):
                self.failing(next(iter(extra)), switch=switch, install=projecting(extra))
        for extra in ({}, {'thkox_body_modes': ['tied']}, {'extended_reader_from': '4.5'}):
            with self.subTest(extra):
                receipt = self.run_ux(switch=switch, install=projecting(extra))
                self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        for change in (lambda c: c.update(thkox_body_modes=None), lambda c: c.update(extended_reader_from='bad')):
            self.failing(switch=self.breaking('4.5', change))      # a source marker is judged alike

    def test_the_source_pair_is_validated_on_every_leg_even_with_a_version_only_installed_marker(self):
        switch, install = self.installed_only_kit()
        self.assertEqual(self.run_ux(switch=switch, install=install)['verdict'], 'PASS')
        for leg in ('4.5', '5.0'):
            def mutating(tree, tag):
                switch(tree, tag)
                if tag == leg and tree.name != 'clean':
                    config = ux.read_marker(tree)
                    config['selectable_versions'] = ['3.0', leg]
                    ux.write_marker(tree, config)
            with self.subTest(leg):
                self.failing('differ from the config', switch=mutating, install=install)

    def test_the_clean_reference_install_must_itself_be_the_older_release(self):
        switch, _ = self.installed_only_kit()
        install = self.installing_extra(retained=True)               # 5.0 writes an index, and the downgrade keeps it
        stuck = lambda tree, tag: None if tree.name == 'clean' else switch(tree, tag)     # the reference stays at 5.0
        self.failing('left the source marker at', switch=stuck, install=install)

        def wrong_pair(tree, tag):
            switch(tree, tag)
            if tree.name == 'clean':
                config = ux.read_marker(tree)
                config['selectable_versions'] = ['3.0', '4.5']
                ux.write_marker(tree, config)
        self.failing('differ from the config', switch=wrong_pair, install=install)
        newer_install = lambda tree, tag: install(tree, '5.0' if tree.name == 'clean' else tag)   # builds the 5.0 views
        self.failing('does not match', switch=switch, install=newer_install)

    def test_exact_installed_names_decide_before_module_names(self):
        switch, _ = self.installed_only_kit()

        def installing(retained):
            def install(tree, tag):
                out = tree/'build/pdk'
                shutil.copytree(tree/ux.VARIANTS/tag, out, dirs_exist_ok=True)
                for relative in ux._files(tree/ux.VARIANTS/'5.0') - ux._files(tree/ux.VARIANTS/tag):
                    (out/relative).unlink(missing_ok=True)
                (out/'share').mkdir(exist_ok=True)
                (out/'share/kit_util.py').write_text('x = 1\n')       # both releases ship the source
                if tag == '5.0':
                    (out/'share/kit_util.pyc').write_bytes(b'\0bytecode')     # only 5.0 compiles it
                elif not retained:
                    (out/'share/kit_util.pyc').unlink(missing_ok=True)
                (out/'tech').mkdir(exist_ok=True)
                (out/'tech/kit.json').write_text(json.dumps({'version': tag}))
                return out
            return install
        receipt = self.run_ux(switch=switch, install=installing(retained=False))
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        receipt = self.failing('older_has_no_newer_only_files', switch=switch, install=installing(retained=True))
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_broken_gds_colrow_lef_number_site_or_files_list_fails_the_gate(self):
        tail = record(7, 0) + record(4, 0)
        aref = (record(11, 0) + record(18, 6, gds_text('INV_X1')) + record(19, 2, b'\x00\x01')
                + record(16, 3, struct.pack('>6i', 0, 0, 200, 0, 0, 200)) + record(17, 0))
        macro = b'MACRO INV_X1\n'
        for label, path, change, text in (
                ('truncated COLROW', 'gds/INV_X1.gds', lambda d: d[:-len(tail)] + aref + tail, 'COLROW'),
                ('infinite SIZE', 'lef/zpdk45_std.lef', lambda d: d.replace(macro, macro + b'  SIZE 1e309 BY 1.4 ;\n'),
                 'LEF is malformed'),
                ('partial FOREIGN', 'lef/zpdk45_std.lef', lambda d: d.replace(macro, macro + b'  FOREIGN INV_X1 1 ;\n'),
                 'LEF is malformed'),
                ('renamed SITE', 'lef/zpdk45_std.lef', lambda d: d.replace(b'zpdk45_core', b'zpdk45_corf'), 'SITE zpdk45_core')):
            for bases in ((self.root, self.root/ux.VARIANTS/'5.0'), (self.root/ux.VARIANTS/'4.5',)):
                stage_kit(self.root)
                for base in bases:
                    (base/LIBRARY/path).write_bytes(change((base/LIBRARY/path).read_bytes()))
                with self.subTest(f'{label} {bases[-1].name}'):
                    self.failing(text)
                shutil.rmtree(self.root)
        stage_kit(self.root)
        config = ux.read_marker(self.root)
        config['components'][0]['files'] = None
        ux.write_marker(self.root, config)
        self.failing('files must be a list of relative path strings')

    def test_a_failed_negative_control_gives_a_failed_receipt_not_a_crash(self):
        stage_kit(self.root)
        control = {'control_id': 'byte-corruption', 'expected': 'FAIL', 'observed': 'PASS', 'passed': False}
        receipt = self.failing(negative_controls=[control])
        self.assertEqual(receipt['negative_controls'], [control])
        self.assertIn('negative control', receipt['summary'])

    def source_beside_bytecode(self, installed, retain):
        """5.0 ships `share/kit_util.py`, 4.5 only `share/kit_util.pyc`; `retain` keeps the source on the downgrade."""
        if installed:
            switch, install = self.installed_only_kit()
        else:
            stage_kit(self.root)
            switch, install = ux.staged_switch, ux.staged_install
        for tag, name in (('5.0', 'kit_util.py'), ('4.5', 'kit_util.pyc')):
            for base in (self.root/ux.VARIANTS/tag, *([self.root] if tag == '5.0' and not installed else [])):
                (base/'share').mkdir(parents=True, exist_ok=True)
                (base/'share'/name).write_bytes(b'x = 1\n' if name.endswith('.py') else b'\0bytecode')
        inner_switch, inner_install = switch, install
        if retain:
            def switch(tree, tag):
                inner_switch(tree, tag)
                if tag == '4.5' and not installed:
                    (tree/'share/kit_util.py').write_bytes(b'x = 1\n')

            def install(tree, tag):
                out = Path(inner_install(tree, tag))
                if tag == '4.5' and installed and tree.name != 'clean':      # the clean reference stays correct
                    (out/'share/kit_util.py').write_bytes(b'x = 1\n')
                return out
        return switch, install

    def test_an_exact_source_path_only_the_newer_release_ships_must_leave_beside_a_kept_bytecode(self):
        for installed in (False, True):
            for retain, verdict in ((False, 'PASS'), (True, 'FAIL')):
                with self.subTest(installed=installed, retain=retain):
                    switch, install = self.source_beside_bytecode(installed, retain)
                    receipt = self.run_ux(switch=switch, install=install)
                    self.assertEqual(receipt['verdict'], verdict, receipt['summary'])
                    if retain:
                        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
                shutil.rmtree(self.root)

    def min_max(self, swap_in=None):
        """Give every view of the staged kit (both overlays and the active views) a min and max Liberty release."""
        for base, tag, cells in ((self.root/ux.VARIANTS/'4.5', '4.5', LEGACY_CELLS),
                                 (self.root/ux.VARIANTS/'5.0', '5.0', EULER_CELLS), (self.root, '5.0', EULER_CELLS)):
            as_min_max(base, tag, cells, swap=tag == swap_in)

    def test_swapped_min_and_max_views_fail_the_gate_in_both_libraries(self):
        stage_kit(self.root)
        self.min_max()
        self.assertEqual(self.run_ux()['verdict'], 'PASS')
        for tag, leg in (('4.5', 'check.profile_older'), ('5.0', 'check.profile_newer')):
            shutil.rmtree(self.root)
            stage_kit(self.root)
            self.min_max(swap_in=tag)
            with self.subTest(tag=tag):
                receipt = self.failing('view library')
                self.assertNotIn(leg, receipt['metrics'])

    def test_real_switch_and_install_commands_run_in_the_copied_tree(self):
        stage_kit(self.root, installed_only=True)
        for relative, text in (('generators/klayout/set_version.py', SET_VERSION),
                               ('generators/klayout/pdk.py', 'PRUNE = True\n' + PDK)):
            (self.root/relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root/relative).write_text(text)
        receipt = self.run_ux(switch=ux.real_switch, install=ux.real_install)
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertFalse((self.root/'build').exists())                   # the caller's tree is untouched
        # The destination is reused, so a builder that forgets to prune later-release files is caught.
        (self.root/'generators/klayout/pdk.py').write_text('PRUNE = False\n' + PDK)
        lazy = self.failing(switch=ux.real_switch, install=ux.real_install)
        self.assertEqual(lazy['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_child_that_times_out_is_killed_with_its_group(self):
        pid_file = Path(self.dir.name)/'pid'
        code = ("import subprocess,sys,time;"
                "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
                f"open({str(pid_file)!r},'w').write(str(c.pid));time.sleep(60)")
        with patch.object(ux, 'TIMEOUT', 2), self.assertRaises(ux.subprocess.TimeoutExpired):
            ux._child([ux.sys.executable, '-c', code], self.dir.name)
        pid = int(pid_file.read_text())
        for _ in range(100):                                # up to 10 s, for a loaded host
            if not self._alive(pid):
                break
            ux.time.sleep(0.1)
        else:
            self.fail('grandchild still running')

    @staticmethod
    def _alive(pid):
        """True while the process runs; gone only when it is absent or a confirmed zombie.

        A status that cannot be read or parsed is indeterminate and raises: it never counts as termination.
        """
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        text = Path(f'/proc/{pid}/stat').read_text()
        fields = text.rsplit(')', 1)[1].split()
        if not fields or len(fields[0]) != 1 or not fields[0].isalpha():
            raise AssertionError(f'unparsable process status for {pid}: {text[:80]!r}')
        return fields[0] != 'Z'

    def test_an_unreadable_process_status_is_indeterminate(self):
        self.assertTrue(self._alive(os.getpid()))
        with patch.object(Path, 'read_text', side_effect=PermissionError(13, 'denied')):
            with self.assertRaises(PermissionError):
                self._alive(os.getpid())
        with patch.object(Path, 'read_text', return_value='1 (x)'):
            with self.assertRaises(AssertionError):
                self._alive(os.getpid())
