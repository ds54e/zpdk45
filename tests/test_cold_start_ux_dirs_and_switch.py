# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Folders in the cold-start digest, pruning of newer-only folders, and read-only files in a staged switch."""
import os
from pathlib import Path
import py_compile
import stat
import tempfile
import unittest
from unittest.mock import patch

from checks.evidence_schema import validate_receipt
from checks.kit import cold_start_ux as ux
from tests.test_kit50_euler_selection import LIBRARY, stage_kit, without_arc_rule

FIVE_ONLY = LIBRARY/'five_only/deep/er'         # a folder tree that exists in the 5.0 overlay only


class DirectoriesAndSwitch(unittest.TestCase):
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

    def five_only_dirs(self):
        stage_kit(self.root)
        (self.root/ux.VARIANTS/'5.0'/FIVE_ONLY).mkdir(parents=True)
        (self.root/FIVE_ONLY).mkdir(parents=True)

    def test_an_empty_folder_changes_the_digest(self):
        stage_kit(self.root)
        before = ux.digest(self.root)
        for relative in ('examples/repro_bundles/extra_dir', 'a/b/c', 'top'):
            with self.subTest(relative=relative):
                (self.root/relative).mkdir(parents=True)
                after = ux.digest(self.root)
                self.assertNotEqual(after, before)
                self.assertIn(relative, ux._compare(before, after))
                self.assertEqual(after[relative], 'dir')
        self.assertEqual(ux._compare(before, ux.digest(self.root)), ['a', 'a/b', 'a/b/c', 'examples',
                                                                     'examples/repro_bundles',
                                                                     'examples/repro_bundles/extra_dir', 'top'])

    def test_a_link_to_a_folder_is_a_link_and_a_type_swap_is_seen(self):
        stage_kit(self.root)
        (self.root/'real').mkdir()
        os.symlink('real', self.root/'alias')
        table = ux.digest(self.root)
        self.assertEqual(table['real'], 'dir')
        self.assertTrue(table['alias'].startswith('link:real:'))
        before = ux.digest(self.root)
        path = self.root/LIBRARY/'gds/INV_X1.gds'
        path.unlink()
        path.mkdir()                                           # a file replaced by an empty folder of the same name
        self.assertEqual(ux._compare(before, ux.digest(self.root)), [path.relative_to(self.root).as_posix()])

    def test_the_switch_prunes_newer_only_folders_and_the_round_trip_matches(self):
        self.five_only_dirs()
        start = ux.digest(self.root)
        ux.staged_switch(self.root, '4.5')
        self.assertFalse((self.root/LIBRARY/'five_only').exists())
        self.assertTrue((self.root/LIBRARY/'gds').is_dir())    # a folder both releases hold stays
        ux.staged_switch(self.root, '5.0')
        self.assertEqual(ux._compare(start, ux.digest(self.root)), [])
        receipt = ux.run_cold_start(self.root)
        validate_receipt(receipt)
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 1)

    def test_a_newer_only_folder_that_held_files_is_pruned_and_its_shell_fails_the_audit(self):
        stage_kit(self.root)
        held = LIBRARY/'five_files/inner'
        (self.root/ux.VARIANTS/'5.0'/held).mkdir(parents=True)
        (self.root/ux.VARIANTS/'5.0'/held/'only.txt').write_text('five')
        (self.root/held).mkdir(parents=True)
        (self.root/held/'only.txt').write_text('five')
        ux.staged_switch(self.root, '4.5')
        self.assertFalse((self.root/LIBRARY/'five_files').exists())     # file gone, then both folders, deepest first

        def lazy(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/held).mkdir(parents=True)                         # the emptied shell is left behind
        receipt = ux.run_cold_start(self.root, switch=lazy)
        validate_receipt(receipt)
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_folder_that_holds_a_kept_entry_is_not_pruned(self):
        self.five_only_dirs()
        (self.root/LIBRARY/'five_only/stray.txt').write_text('user data')
        ux.staged_switch(self.root, '4.5')
        self.assertEqual((self.root/LIBRARY/'five_only/stray.txt').read_text(), 'user data')

    def test_a_leftover_newer_only_folder_in_the_older_tree_fails(self):
        self.five_only_dirs()

        def lazy(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/FIVE_ONLY).mkdir(parents=True)
        receipt = ux.run_cold_start(self.root, switch=lazy)
        validate_receipt(receipt)
        self.assertEqual(receipt['verdict'], 'FAIL')
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_a_read_only_shared_file_is_replaced(self):
        stage_kit(self.root)
        path = self.root/LIBRARY/'gds/INV_X1.gds'
        staged = self.root/ux.VARIANTS/'4.5'/LIBRARY/'gds/INV_X1.gds'
        staged.write_bytes(b'legacy bytes')
        os.chmod(path, 0o444)
        ux.staged_switch(self.root, '4.5')
        self.assertEqual(path.read_bytes(), b'legacy bytes')
        os.chmod(staged, 0o755)
        ux.staged_switch(self.root, '4.5')
        self.assertTrue(path.stat().st_mode & 0o100)           # the mode of the release file is kept
        self.assertEqual(ux.read_marker(self.root)['version'], '4.5')

    def test_a_read_only_file_that_is_hard_linked_to_the_overlay_leaves_the_overlay_alone(self):
        stage_kit(self.root)
        path = self.root/LIBRARY/'gds/INV_X1.gds'
        staged = self.root/ux.VARIANTS/'5.0'/LIBRARY/'gds/INV_X1.gds'
        path.unlink()
        os.link(staged, path)
        os.chmod(path, 0o444)
        before = staged.read_bytes()
        ux.staged_switch(self.root, '5.0')
        self.assertEqual(staged.read_bytes(), before)
        self.assertEqual(path.read_bytes(), before)

    def audit(self, switch, **options):
        receipt = ux.run_cold_start(self.root, switch=switch, **options)
        validate_receipt(receipt)
        return receipt

    def test_a_declared_file_path_is_not_excused_by_a_populated_folder_planted_there(self):
        stage_kit(self.root)
        declared, empty = Path('extras/declared.tbl'), Path('extras/empty')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/empty).mkdir(parents=True)
            (base/declared).write_text('newer release data')

        def switcher(plant):
            def switch(tree, tag):
                if tag == '5.0' and (tree/declared).is_dir():
                    (tree/declared/'old.txt').unlink()
                    (tree/declared).rmdir()
                ux.staged_switch(tree, tag)
                if tag == '4.5':
                    (tree/empty).mkdir(parents=True)                  # a newer-only shell is left behind
                    if plant:
                        (tree/declared).mkdir()                      # and a folder holds the declared path
                        (tree/declared/'old.txt').write_text('kept data')
            return switch
        for plant in (False, True):
            with self.subTest(plant=plant):
                receipt = self.audit(switcher(plant), five_only=[declared.as_posix()])
                self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0, receipt['summary'])

    def test_newer_only_module_bytecode_does_not_excuse_its_folder(self):
        stage_kit(self.root)
        module = Path('examples/bundles/report.py')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/module).parent.mkdir(parents=True)
            (base/module).write_text('version = "5.0"\n')

        def switch(tree, tag):
            ux.staged_switch(tree, tag)
            compiled = (tree/module).with_suffix('.pyc')
            if tag == '4.5':
                compiled.parent.mkdir(parents=True, exist_ok=True)
                py_compile.compile(str(tree/ux.VARIANTS/'5.0'/module), cfile=str(compiled), doraise=True)
            else:
                compiled.unlink(missing_ok=True)
        self.assertEqual(self.audit(ux.staged_switch)['verdict'], 'PASS')
        bad = self.audit(switch)
        self.assertEqual((bad['verdict'], bad['metrics']['check.older_has_no_newer_only_files']), ('FAIL', 0))

    def test_user_content_keeps_a_newer_only_folder_without_failing_the_audit(self):
        self.five_only_dirs()
        (self.root/FIVE_ONLY/'user.txt').write_text('mine')
        receipt = self.audit(ux.staged_switch)
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])

    def test_a_switch_refuses_to_prune_through_a_linked_parent(self):
        stage_kit(self.root)
        for version in ('4.5', '5.0'):
            (self.root/ux.VARIANTS/version/'alias').mkdir()
        (self.root/ux.VARIANTS/'5.0/alias/inner').mkdir()
        (self.root/'kept/inner').mkdir(parents=True)
        (self.root/'alias').symlink_to('kept', target_is_directory=True)
        with self.assertRaises(ValueError):
            ux.staged_switch(self.root, '4.5')
        self.assertTrue((self.root/'kept/inner').is_dir())
        self.assertEqual(ux.read_marker(self.root)['version'], '5.0')

    def test_a_directory_link_is_recorded_without_reading_what_it_points_at(self):
        stage_kit(self.root)
        (self.root/'sibling').mkdir()
        (self.root/'alias').symlink_to('sibling', target_is_directory=True)
        before = ux.digest(self.root)
        self.assertTrue(before['alias'].startswith('link:sibling:'))
        (self.root/'sibling/sentinel').write_text('changed')
        after = ux.digest(self.root)
        self.assertEqual(before['alias'], after['alias'])
        self.assertEqual(ux._compare(before, after), ['sibling/sentinel'])     # the folder is listed under its own path

    @unittest.skipIf(os.geteuid() == 0, 'a superuser ignores the read-only mode')
    def test_a_read_only_parent_is_opened_for_the_switch_and_closed_again(self):
        stage_kit(self.root)
        overlays = ((self.root, 'five'), (self.root/ux.VARIANTS/'5.0', 'five'), (self.root/ux.VARIANTS/'4.5', 'legacy'))
        for base, text in overlays:
            (base/'common').mkdir()
            (base/'common/shared.txt').write_text(text)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/'examples/sub/leaf').mkdir(parents=True)
        view, sub = self.root/'common/shared.txt', self.root/'examples/sub'
        os.chmod(self.root/ux.VARIANTS/'4.5/common/shared.txt', 0o444)
        os.chmod(view, 0o444)
        os.chmod(view.parent, 0o555)
        os.chmod(sub, 0o555)
        try:
            ux.staged_switch(self.root, '4.5')
            self.assertEqual(view.read_bytes(), b'legacy')
            self.assertEqual(stat.S_IMODE(view.stat().st_mode), 0o444)
            self.assertEqual(stat.S_IMODE(view.parent.stat().st_mode), 0o555)
            self.assertFalse((self.root/'examples').exists())
            self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
        finally:
            for folder in (view.parent, sub):
                if folder.exists():
                    os.chmod(folder, 0o755)

    def test_a_cleanup_failure_stops_the_switch_before_the_marker_changes(self):
        stage_kit(self.root)
        (self.root/ux.VARIANTS/'5.0/examples/sub').mkdir(parents=True)
        (self.root/'examples/sub').mkdir(parents=True)
        with patch.object(Path, 'rmdir', side_effect=PermissionError(13, 'denied')):
            with self.assertRaises(PermissionError):
                ux.staged_switch(self.root, '4.5')
        self.assertEqual(ux.read_marker(self.root)['version'], '5.0')

    def test_a_symlinked_tech_directory_is_refused_before_pruning_starts(self):
        stage_kit(self.root)
        (self.root/ux.VARIANTS/'5.0'/'extras').mkdir()
        (self.root/ux.VARIANTS/'5.0'/'extras/only50.txt').write_text('5.0 only')
        (self.root/'extras').mkdir()
        (self.root/'extras/only50.txt').write_text('5.0 only')
        tech_content = (self.root/'tech/kit.json').read_text()
        (self.root/'tech/kit.json').unlink()
        (self.root/'tech').rmdir()
        kept = self.root/'kept'
        kept.mkdir()
        (kept/'kit.json').write_text(tech_content)
        (self.root/'tech').symlink_to('kept', target_is_directory=True)
        with self.assertRaises(ValueError):
            ux.staged_switch(self.root, '4.5')
        self.assertEqual((kept/'kit.json').read_text(), tech_content)   # not modified
        self.assertTrue((self.root/'extras/only50.txt').exists())       # not pruned

    @unittest.skipIf(os.geteuid() == 0, 'a superuser ignores the read-only mode')
    def test_a_read_only_tech_directory_is_opened_for_the_marker_write(self):
        stage_kit(self.root)
        os.chmod(self.root/'tech/kit.json', 0o444)
        os.chmod(self.root/'tech', 0o555)
        try:
            ux.staged_switch(self.root, '4.5')
            self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
            self.assertEqual(stat.S_IMODE((self.root/'tech').stat().st_mode), 0o555)
        finally:
            if (self.root/'tech').is_dir():
                os.chmod(self.root/'tech', 0o755)

    def test_a_hard_linked_marker_is_replaced_without_mutating_the_link_target(self):
        stage_kit(self.root)
        target = self.root/'saved_kit.json'
        target.write_bytes((self.root/'tech/kit.json').read_bytes())
        (self.root/'tech/kit.json').unlink()
        os.link(str(target), str(self.root/'tech/kit.json'))
        original = target.read_bytes()
        ux.staged_switch(self.root, '4.5')
        self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
        self.assertEqual(target.read_bytes(), original)

    def test_a_directory_at_a_declared_module_path_fails_even_without_a_second_newer_only_folder(self):
        stage_kit(self.root)
        pyc_path = Path('examples/bundles/report.pyc')
        module = Path('examples/bundles/report.py')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/pyc_path).parent.mkdir(parents=True, exist_ok=True)
            (base/pyc_path).write_bytes(b'fake compiled bytecode')

        def switch(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/module).mkdir(parents=True, exist_ok=True)
                (tree/module/'note.txt').write_text('planted content')

        receipt = self.audit(switch, five_only=[module.as_posix()])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0, receipt['summary'])

    def test_newer_only_dir_overlapping_a_module_path_is_not_excused_by_planted_content(self):
        """5.0 ships BOTH report.pyc (file) AND an empty report.py/ (dir); planted content inside MUST still fail."""
        stage_kit(self.root)
        pyc = Path('examples/bundles/report.pyc')
        module = Path('examples/bundles/report.py')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/pyc).parent.mkdir(parents=True, exist_ok=True)
            (base/pyc).write_bytes(b'fake compiled')
            (base/module).mkdir(parents=True, exist_ok=True)   # empty dir at the module path

        def switch_plant(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/module).mkdir(parents=True, exist_ok=True)   # plant the dir back with content
                (tree/module/'note.txt').write_text('planted')

        # Planted content inside report.py/ must NOT excuse the module-path violation
        receipt = self.audit(switch_plant, five_only=[module.as_posix()])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0, receipt['summary'])
        # A clean switch (no planting) must pass
        stage_kit(self.root)
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/pyc).parent.mkdir(parents=True, exist_ok=True)
            (base/pyc).write_bytes(b'fake compiled')
            (base/module).mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.audit(ux.staged_switch, five_only=[module.as_posix()])['verdict'], 'PASS')

    @unittest.skipIf(os.geteuid() == 0, 'a superuser ignores the read-only mode')
    def test_both_overlays_ship_a_read_only_marker_and_it_is_replaced_last(self):
        """Both overlays have tech/kit.json (0o444 hard-linked in 0o555 parent); switch succeeds, modes restored."""
        stage_kit(self.root)
        # Place a 5.0-only file so the removal loop runs before the marker publish
        extra = Path('extras/only50.txt')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/extra).parent.mkdir(parents=True, exist_ok=True)
            (base/extra).write_text('5.0 only')
        # Both overlays ship tech/kit.json
        marker_content = (self.root/'tech/kit.json').read_bytes()
        for overlay in (self.root/ux.VARIANTS/'5.0', self.root/ux.VARIANTS/'4.5'):
            (overlay/'tech').mkdir(parents=True, exist_ok=True)
            (overlay/'tech/kit.json').write_bytes(marker_content)
        # Hard-link the 5.0 overlay's marker to a saved copy (must not be mutated)
        saved = self.root/'saved_marker.json'
        saved.write_bytes(marker_content)
        (self.root/ux.VARIANTS/'5.0'/'tech/kit.json').unlink()
        os.link(str(saved), str(self.root/ux.VARIANTS/'5.0'/'tech/kit.json'))
        os.chmod(self.root/'tech/kit.json', 0o444)
        os.chmod(self.root/'tech', 0o555)
        try:
            ux.staged_switch(self.root, '4.5')
            self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
            self.assertEqual(stat.S_IMODE((self.root/'tech').stat().st_mode), 0o555)
            self.assertEqual(saved.read_bytes(), marker_content)   # hard-link target untouched
            self.assertFalse((self.root/extra).exists())            # ordinary removal happened first
        finally:
            for path in (self.root/'tech',):
                if path.is_dir():
                    os.chmod(path, 0o755)
            for path in (self.root/'tech/kit.json',):
                if path.exists():
                    try:
                        os.chmod(path, 0o644)
                    except OSError:
                        pass

    def test_a_copy_failure_before_the_final_marker_write_leaves_the_old_version_intact(self):
        """A failure in the ordinary copy loop leaves the recorded version unchanged (marker published last)."""
        stage_kit(self.root)
        # Both overlays ship tech/kit.json so the target overlay's config would be used
        marker_content = (self.root/'tech/kit.json').read_bytes()
        for overlay in (self.root/ux.VARIANTS/'5.0', self.root/ux.VARIANTS/'4.5'):
            (overlay/'tech').mkdir(parents=True, exist_ok=True)
            (overlay/'tech/kit.json').write_bytes(marker_content)
        # A file that the 4.5 overlay ships (so copy loop runs)
        target_file = Path('commons/shared.txt')
        (self.root/ux.VARIANTS/'4.5'/target_file).parent.mkdir(parents=True, exist_ok=True)
        (self.root/ux.VARIANTS/'4.5'/target_file).write_text('legacy')
        original_write = Path.write_bytes

        def failing_write(self_path, data):
            if target_file.name in self_path.name:
                raise OSError(13, 'Permission denied', str(self_path))
            return original_write(self_path, data)

        from unittest.mock import patch
        with patch.object(Path, 'write_bytes', failing_write):
            with self.assertRaises(OSError):
                ux.staged_switch(self.root, '4.5')
        # The marker must still advertise 5.0 (the old version), never prematurely 4.5
        self.assertEqual(ux.read_marker(self.root)['version'], '5.0')

    # --- Round 8 additions ---

    def test_invalid_target_marker_metadata_refuses_before_mutation(self):
        """Invalid selectable_versions in the target overlay raises ValueError before any files change."""
        stage_kit(self.root)
        extra = Path('extras/only50.txt')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/extra).parent.mkdir(parents=True, exist_ok=True)
            (base/extra).write_text('5.0 only')
        invalid_config = ux.read_marker(self.root)
        invalid_config['selectable_versions'] = ['4.5', False]   # False is not a version string
        import json as _json
        invalid_bytes = (_json.dumps(invalid_config, indent=2) + '\n').encode('utf-8')
        (self.root/ux.VARIANTS/'4.5'/'tech').mkdir(parents=True, exist_ok=True)
        (self.root/ux.VARIANTS/'4.5'/'tech/kit.json').write_bytes(invalid_bytes)
        with self.assertRaises((ValueError, LookupError)):
            ux.staged_switch(self.root, '4.5')
        self.assertTrue((self.root/extra).exists())              # no mutation happened
        self.assertEqual(ux.read_marker(self.root)['version'], '5.0')

    @unittest.skipIf(os.geteuid() == 0, 'a superuser ignores the read-only mode')
    def test_target_overlay_marker_mode_is_applied_on_write(self):
        """When the 4.5 overlay ships a 0o444 marker in a 0o555 parent, the published marker gets 0o444."""
        stage_kit(self.root)
        marker_bytes = (self.root/'tech/kit.json').read_bytes()
        (self.root/ux.VARIANTS/'4.5'/'tech').mkdir(parents=True, exist_ok=True)
        target_marker = self.root/ux.VARIANTS/'4.5'/'tech/kit.json'
        target_marker.write_bytes(marker_bytes)
        os.chmod(target_marker, 0o444)
        os.chmod(self.root/'tech/kit.json', 0o644)
        os.chmod(self.root/'tech', 0o555)
        try:
            ux.staged_switch(self.root, '4.5')
            self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
            self.assertEqual(stat.S_IMODE((self.root/'tech/kit.json').stat().st_mode), 0o444)
            self.assertEqual(stat.S_IMODE((self.root/'tech').stat().st_mode), 0o555)
        finally:
            if (self.root/'tech').is_dir():
                os.chmod(self.root/'tech', 0o755)
            if (self.root/'tech/kit.json').exists():
                try:
                    os.chmod(self.root/'tech/kit.json', 0o644)
                except OSError:
                    pass

    def test_file_dir_type_swap_switches_and_round_trip(self):
        """A path that is a file in 5.0 and a dir in 4.5 is switched correctly and the round trip matches."""
        stage_kit(self.root)
        payload = Path('payload/bundle')
        # 5.0 overlay has payload/bundle as a file
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/payload).parent.mkdir(parents=True, exist_ok=True)
            (base/payload).write_text('bundle data')
        # 4.5 overlay has payload/bundle/ as an empty directory
        (self.root/ux.VARIANTS/'4.5'/payload).mkdir(parents=True)
        start = ux.digest(self.root)
        ux.staged_switch(self.root, '4.5')
        self.assertTrue((self.root/payload).is_dir())
        self.assertFalse((self.root/payload).is_file())
        ux.staged_switch(self.root, '5.0')
        self.assertTrue((self.root/payload).is_file())
        self.assertEqual((self.root/payload).read_text(), 'bundle data')
        self.assertEqual(ux._compare(start, ux.digest(self.root)), [])

    def test_leftover_5_0_dir_absent_from_4_5_fails_audit_after_type_swap(self):
        """A leftover 5.0 dir is detected: 5.0 has bundle/ as a dir, 4.5 has no bundle path."""
        stage_kit(self.root)
        bundle = Path('payload/bundle')
        # 5.0 overlay has payload/bundle/ as an empty dir; 4.5 overlay has nothing there
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/bundle).mkdir(parents=True)

        def lazy(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/bundle).mkdir(parents=True, exist_ok=True)   # leave the shell behind

        receipt = self.audit(lazy)
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)

    def test_declared_glob_path_with_planted_dir_fails_audit(self):
        """A directory at a path matching a declared glob cannot be excused by planted content."""
        stage_kit(self.root)
        main_file = Path('extras/main.tbl')
        leftover_dir = Path('extras/leftover.tbl')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/main_file).parent.mkdir(parents=True, exist_ok=True)
            (base/main_file).write_text('table data')
            (base/leftover_dir).mkdir(parents=True, exist_ok=True)

        def switch_plant(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/leftover_dir).mkdir(parents=True, exist_ok=True)
                (tree/leftover_dir/'note.txt').write_text('planted')

        receipt = self.audit(switch_plant, five_only=['extras/*.tbl'])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0, receipt['summary'])

    def test_module_path_sibling_dir_with_planted_content_fails_audit(self):
        """A dir at a module-normalized path (report.pyc/ alongside declared report.py) is not excused."""
        stage_kit(self.root)
        pyfile = Path('examples/bundles/report.py')
        sibling_dir = Path('examples/bundles/report.pyc')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/pyfile).parent.mkdir(parents=True, exist_ok=True)
            (base/pyfile).write_text('version = "5.0"\n')
            (base/sibling_dir).mkdir(parents=True, exist_ok=True)

        def switch_plant(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/sibling_dir).mkdir(parents=True, exist_ok=True)
                (tree/sibling_dir/'note.txt').write_text('planted')

        receipt = self.audit(switch_plant, five_only=[pyfile.as_posix()])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0, receipt['summary'])

    # --- Round 9 additions ---

    def test_reselect_same_version_is_idempotent_after_pruning(self):
        """Re-selecting the already-active version succeeds even when pruned dirs or type-swapped paths exist."""
        stage_kit(self.root)
        abc = Path('a/b/c')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/abc).mkdir(parents=True)
        ux.staged_switch(self.root, '4.5')
        self.assertFalse((self.root/'a').exists())
        ux.staged_switch(self.root, '4.5')       # idempotent: a/ already gone, lstat skips missing dirs
        self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
        # 4.5 overlay has dir bundle/, 5.0 overlay has file bundle; re-select 5.0 when bundle is a file
        stage_kit(self.root)
        bundle = Path('payload/bundle')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/bundle).parent.mkdir(parents=True, exist_ok=True)
            (base/bundle).write_text('bundle data')
        (self.root/ux.VARIANTS/'4.5'/bundle).mkdir(parents=True)
        ux.staged_switch(self.root, '5.0')       # 4.5 overlay has bundle/ dir but live tree has file → lstat skips
        self.assertTrue((self.root/bundle).is_file())
        self.assertEqual(ux.read_marker(self.root)['version'], '5.0')

    def test_type_swap_audit_pass_and_leftover_dir_at_file_path_fails(self):
        """Clean file->dir swap passes; a leftover 5.0 dir at a 4.5 file path fails the audit."""
        stage_kit(self.root)
        bundle = Path('payload/bundle')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/bundle).parent.mkdir(parents=True, exist_ok=True)
            (base/bundle).write_text('bundle data')
        (self.root/ux.VARIANTS/'4.5'/bundle).mkdir(parents=True)
        # Clean switch (5.0 file → 4.5 dir) must pass
        receipt = self.audit(ux.staged_switch, five_only=[bundle.as_posix()])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 1, receipt['summary'])
        # Leftover: 5.0 had dir view/, 4.5 overlay has file view; plant the 5.0 dir back after downgrade
        stage_kit(self.root)
        view = Path('payload/view')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/view).mkdir(parents=True, exist_ok=True)
        (self.root/ux.VARIANTS/'4.5'/view).parent.mkdir(parents=True, exist_ok=True)
        (self.root/ux.VARIANTS/'4.5'/view).write_text('legacy')
        (self.root/view).rmdir()
        (self.root/view).write_text('legacy')

        def plant_leftover(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                if (tree/view).is_file():
                    (tree/view).unlink()
                (tree/view).mkdir(parents=True, exist_ok=True)

        receipt = self.audit(plant_leftover)
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0, receipt['summary'])

    def test_declared_module_path_as_planted_dir_fails_audit(self):
        """A 5.0-only file at extras/old.pyc, planted as a dir in the downgraded tree, fails audit."""
        stage_kit(self.root)
        pyc = Path('extras/old.pyc')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/pyc).parent.mkdir(parents=True, exist_ok=True)
            (base/pyc).write_bytes(b'fake compiled')

        def switch_plant(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/pyc).mkdir(parents=True, exist_ok=True)
                (tree/pyc/'note.txt').write_text('planted')

        receipt = self.audit(switch_plant, five_only=['extras/*.py'])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0, receipt['summary'])

    def test_target_marker_version_not_in_selectable_refuses_before_mutation(self):
        """Target overlay marker whose selectable_versions excludes tag raises before any tree mutation."""
        stage_kit(self.root)
        extra = Path('extras/only50.txt')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/extra).parent.mkdir(parents=True, exist_ok=True)
            (base/extra).write_text('5.0 only')
        config = ux.read_marker(self.root)
        config['selectable_versions'] = ['5.0', '5.5']   # does not include '4.5'
        import json as _json
        (self.root/ux.VARIANTS/'4.5'/'tech').mkdir(parents=True, exist_ok=True)
        (self.root/ux.VARIANTS/'4.5'/'tech/kit.json').write_bytes(
            (_json.dumps(config, indent=2) + '\n').encode('utf-8'))
        with self.assertRaises(ValueError):
            ux.staged_switch(self.root, '4.5')
        self.assertTrue((self.root/extra).exists())       # no mutation
        self.assertEqual(ux.read_marker(self.root)['version'], '5.0')

    @unittest.skipIf(os.geteuid() == 0, 'a superuser ignores the read-only mode')
    def test_target_overlay_marker_mode_0o640_is_applied(self):
        """Target overlay marker with 0o640 mode is published at 0o640 (0o444 → 0o640 transition)."""
        stage_kit(self.root)
        marker_bytes = (self.root/'tech/kit.json').read_bytes()
        (self.root/ux.VARIANTS/'4.5'/'tech').mkdir(parents=True, exist_ok=True)
        target_marker = self.root/ux.VARIANTS/'4.5'/'tech/kit.json'
        target_marker.write_bytes(marker_bytes)
        os.chmod(target_marker, 0o640)
        os.chmod(self.root/'tech/kit.json', 0o444)
        try:
            ux.staged_switch(self.root, '4.5')
            self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
            self.assertEqual(stat.S_IMODE((self.root/'tech/kit.json').stat().st_mode), 0o640)
        finally:
            if (self.root/'tech/kit.json').exists():
                try:
                    os.chmod(self.root/'tech/kit.json', 0o644)
                except OSError:
                    pass

    # --- Round 10 additions ---

    def test_reselect_idempotent_with_descendant_path_and_type_swap(self):
        """Re-selecting a version succeeds when a former-dir ancestor is now a file (NotADirectoryError case)."""
        stage_kit(self.root)
        # 5.0 has payload/bundle/nested/view.tbl and payload/bundle/nested/; 4.5 has file payload/bundle
        bundle = Path('payload/bundle')
        nested = bundle/'nested'
        view = nested/'view.tbl'
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/view).parent.mkdir(parents=True, exist_ok=True)
            (base/view).write_text('table data')
        (self.root/ux.VARIANTS/'4.5'/bundle).parent.mkdir(parents=True, exist_ok=True)
        (self.root/ux.VARIANTS/'4.5'/bundle).write_text('legacy bundle')
        before = ux.digest(self.root)
        ux.staged_switch(self.root, '4.5')
        self.assertTrue((self.root/bundle).is_file())
        self.assertFalse((self.root/nested).exists())
        digest_first_45 = ux.digest(self.root)
        # Re-select 4.5: view.tbl and nested/ are gone; lstat raises NotADirectoryError for nested when bundle is a file
        ux.staged_switch(self.root, '4.5')
        self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
        self.assertTrue((self.root/bundle).is_file())
        self.assertEqual(ux.digest(self.root), digest_first_45)
        ux.staged_switch(self.root, '5.0')
        self.assertEqual(ux._compare(before, ux.digest(self.root)), [])

    def test_staged_dir_at_installer_file_path_does_not_fail_audit(self):
        """5.0 overlay has empty dir payload/bundle/; 4.5 installer has file payload/bundle — clean audit passes.

        The 4.5 overlay has nothing at bundle; the file is supplied exclusively by the custom install=
        callback so _newer_only() exercises the clean-reference installer branch (not the staged short-circuit).
        The initial live tree is consistent with 5.0 (bundle/ as a dir), so entry_unchanged == 1.
        """
        stage_kit(self.root)
        bundle = Path('payload/bundle')
        # 5.0 overlay: bundle/ as an empty dir; 4.5 overlay: nothing at bundle (completely absent)
        (self.root/ux.VARIANTS/'5.0'/bundle).mkdir(parents=True, exist_ok=True)
        # Initial live tree: bundle/ as a dir, consistent with the active 5.0 overlay → entry_unchanged == 1
        (self.root/bundle).parent.mkdir(parents=True, exist_ok=True)
        (self.root/bundle).mkdir(parents=True, exist_ok=True)

        def make_switch():
            """Return a switch function that removes a stale bundle file before staging to 5.0."""
            def switch(tree, tag):
                b = Path(tree) / bundle
                if tag == '5.0' and b.is_file():
                    b.unlink()
                ux.staged_switch(tree, tag)
            return switch

        def clean_install(tree, tag):
            """Replace bundle dir with a regular file for 4.5; leave 5.0 alone."""
            b = Path(tree) / bundle
            if tag == '4.5' and not b.is_file():
                b.parent.mkdir(parents=True, exist_ok=True)
                if b.is_dir():
                    b.rmdir()
                b.write_text('legacy bundle')
            return Path(tree)

        # Clean control: installer supplies a regular file for 4.5 → audit must pass
        receipt = self.audit(make_switch(), install=clean_install)
        self.assertEqual(receipt['verdict'], 'PASS', receipt['summary'])
        self.assertEqual(receipt['metrics'].get('check.entry_unchanged'), 1)
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 1)
        self.assertEqual(receipt['metrics']['check.round_trip_identical'], 1)

        # Faulty negative control: first 4.5 install (measured tree) leaves the 5.0 dir behind;
        # second 4.5 install (clean reference copy) correctly writes a file → audit must fail
        install_45_calls = [0]

        def faulty_install(tree, tag):
            b = Path(tree) / bundle
            if tag == '4.5':
                install_45_calls[0] += 1
                b.parent.mkdir(parents=True, exist_ok=True)
                if install_45_calls[0] == 1:
                    b.mkdir(parents=True, exist_ok=True)   # leave the 5.0 dir behind (buggy installer)
                else:
                    if b.is_dir():
                        b.rmdir()
                    b.write_text('legacy bundle')           # clean reference: supply the file
            return Path(tree)

        receipt = self.audit(make_switch(), install=faulty_install)
        self.assertEqual(receipt['verdict'], 'FAIL', receipt['summary'])
        self.assertEqual(receipt['metrics'].get('check.entry_unchanged'), 1)
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0)
        self.assertEqual(receipt['metrics']['check.round_trip_identical'], 1)

    def test_declared_glob_matches_dir_at_module_path_via_norm_decl_hits(self):
        """five_only=['extras/*.py'], 5.0 has extras/main.py + empty dir extras/old.pyc/; planting fails."""
        stage_kit(self.root)
        main_file = Path('extras/main.py')
        old_pyc_dir = Path('extras/old.pyc')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/main_file).parent.mkdir(parents=True, exist_ok=True)
            (base/main_file).write_text('version = "5.0"\n')
            (base/old_pyc_dir).mkdir(parents=True, exist_ok=True)   # a dir at the pyc path, NOT a file

        def switch_plant(tree, tag):
            ux.staged_switch(tree, tag)
            if tag == '4.5':
                (tree/old_pyc_dir).mkdir(parents=True, exist_ok=True)
                (tree/old_pyc_dir/'note.txt').write_text('planted content')

        receipt = self.audit(switch_plant, five_only=['extras/*.py'])
        self.assertEqual(receipt['metrics']['check.older_has_no_newer_only_files'], 0, receipt['summary'])

    def test_target_marker_stored_version_invalid_refuses_before_mutation(self):
        """Target overlay marker with invalid stored version raises before any files change."""
        stage_kit(self.root)
        extra = Path('extras/only50.txt')
        for base in (self.root, self.root/ux.VARIANTS/'5.0'):
            (base/extra).parent.mkdir(parents=True, exist_ok=True)
            (base/extra).write_text('5.0 only')
        import json as _json
        (self.root/ux.VARIANTS/'4.5'/'tech').mkdir(parents=True, exist_ok=True)
        for bad_version in (False, True, '5.5'):
            with self.subTest(version=bad_version):
                config = ux.read_marker(self.root)
                config['version'] = bad_version
                (self.root/ux.VARIANTS/'4.5'/'tech/kit.json').write_bytes(
                    (_json.dumps(config, indent=2) + '\n').encode('utf-8'))
                digest_before = ux.digest(self.root)
                with self.assertRaises(ValueError):
                    ux.staged_switch(self.root, '4.5')
                self.assertTrue((self.root/extra).exists())       # no mutation
                self.assertEqual(ux.read_marker(self.root)['version'], '5.0')
                self.assertEqual(ux._compare(digest_before, ux.digest(self.root)), [])

    @unittest.skipIf(os.geteuid() == 0, 'a superuser ignores the read-only mode')
    def test_target_marker_mode_0o444_to_0o640_with_hard_linked_live_marker(self):
        """0o444 hard-linked live marker in 0o555 parent; target overlay has 0o640 marker — succeeds, modes correct."""
        stage_kit(self.root)
        # Hard-link live marker to a saved copy
        saved = self.root/'saved_kit.json'
        saved.write_bytes((self.root/'tech/kit.json').read_bytes())
        (self.root/'tech/kit.json').unlink()
        os.link(str(saved), str(self.root/'tech/kit.json'))
        os.chmod(self.root/'tech/kit.json', 0o444)
        os.chmod(self.root/'tech', 0o555)
        # 4.5 overlay has marker with 0o640 mode
        marker_bytes = saved.read_bytes()
        (self.root/ux.VARIANTS/'4.5'/'tech').mkdir(parents=True, exist_ok=True)
        target_marker = self.root/ux.VARIANTS/'4.5'/'tech/kit.json'
        target_marker.write_bytes(marker_bytes)
        os.chmod(target_marker, 0o640)
        try:
            ux.staged_switch(self.root, '4.5')
            self.assertEqual(ux.read_marker(self.root)['version'], '4.5')
            self.assertEqual(stat.S_IMODE((self.root/'tech/kit.json').stat().st_mode), 0o640)
            self.assertEqual(stat.S_IMODE((self.root/'tech').stat().st_mode), 0o555)
            self.assertEqual(saved.read_bytes(), marker_bytes)   # hard-link target untouched
        finally:
            if (self.root/'tech').is_dir():
                os.chmod(self.root/'tech', 0o755)
            if (self.root/'tech/kit.json').exists():
                try:
                    os.chmod(self.root/'tech/kit.json', 0o644)
                except OSError:
                    pass
