# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise kit installation and its consumers against full final-grid fixtures."""
from contextlib import redirect_stdout
from copy import deepcopy
from functools import cache
from io import StringIO
from itertools import product
import json
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from checks.common import CheckFailure
from checks.digital.divider.check import report_reset
from checks.digital.tools import check as digital_tools
from checks.liberty import check, sta
from generators.digital.flow.run import Runner, run
from generators.digital.library import LIBERTY_PATH, LibraryError, read
from generators.digital.liberty import config, record, writer
from generators.digital.liberty.characterize import __main__ as cli, history, independent, pieces, release
from generators.digital.liberty.parse import parse
from generators.klayout.pdk import build
from tests.liberty_piece_fixture import stub_piece
from tests.library_fixture import file_inventory


def create_releases(root):
    work_dir = root/'work'
    selection, sha = history.complete(work_dir/'selection.json', 'final')
    work = pieces.Work(work_dir, 'final', config.FINAL_CELLS, config.CORNERS, selection['selected'], sha)
    for name, corner in product(work.specs, work.corners):
        stub_piece(work, name, corner)
    sample = dict(entries=399, passed=399,
                  per_corner={c: dict(entries=133, passed=133) for c in config.CORNERS})
    interpolation = dict(reference_view='default', failed=0,
                         per_corner={c: dict(samples=96) for c in config.CORNERS})
    # Both assemblies read the same pieces, and build their own view rows.
    read_piece = cache(work.read)
    for views in (('default',), ('min', 'max')):
        with (patch.object(work, 'read', read_piece),
              patch.object(cli, 'check_simulator'),
              patch.object(independent, 'run_samples', return_value=sample),
              patch.object(independent, 'run_interpolation', return_value=interpolation)):
            release.final_release(work, views, check=True, simulator='stub')
        source = root/('+'.join(views))
        source.mkdir()
        (work_dir/'release').rename(source/'liberty')
        yield source, views


def independent_value(_out, corner, _parsed, key, _binary, _index):
    match check.kind(key):
        case 'delay':
            return {'tt': .2, 'ff': .1, 'ss': .3}[corner]
        case 'transition':
            return .3
        case 'setup' | 'hold' | 'recovery' | 'removal':
            return .0315
        case _:
            return .01


def sta_result(_out, texts, *, names, library_suffix, early_texts, check_paths):
    assert names == config.FINAL_CELLS
    controls = []
    cell, pin, arcs = sta.sense_control_pin(sta.conditional_pins(config.contracts(names)))
    for corner, text in texts.items():
        assert parse(text).args[0].endswith(config.CORNERS[corner][2]+library_suffix)
        controls.extend(dict(corner=corner, control=c, detected=True)
                        for c in (sta.VALUE_CONTROL, sta.SYNTAX_CONTROL))
        if check_paths:
            controls.extend(dict(corner=corner, control=c, detected=True,
                                 cell=cell, pin=pin, condition=arcs[0]['when'])
                            for c in sta.sense_mutations(arcs[0]))
    return dict(version='stub', rows=[dict(passed=True)],
                path_rows=[dict(passed=True)] if check_paths else [], controls=controls)


def history_readings(_out, corner, _netlist, _key, _pins, before, starts, _binary):
    delay = {'tt': .2, 'ff': .1, 'ss': .3}[corner]
    return [dict(delay_ns=delay, transition_ns=.3, start=(before,), dwell_ps=1000),
            *(dict(delay_ns=delay-.01, transition_ns=.32, start=start, dwell_ps=500)
              for start in starts)]


class InstalledLiberty(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_shipped_inventory_stops_before_installation_or_tool_discovery(self):
        def assert_message(error):
            for text in ('Liberty release inventory (38 cells)', 'standard-cell views (53 cells)',
                         'SDFF_X1', '--publish-final --view default', '--view min --view max'):
                self.assertIn(text, str(error))
        source = self.root/'source'
        (source/'liberty').mkdir(parents=True)
        (source/'liberty/record.json').write_text('{"schema": 2}')
        target = self.root/'kit'
        for action, error in ((lambda: build(target, liberty_root=source), LibraryError),
                              (lambda: check.validate_release(target, source/'liberty'), LibraryError)):
            with patch.object(record, 'verify') as verify, self.assertRaises(error) as rejected:
                action()
            verify.assert_not_called()
            assert_message(rejected.exception)
            self.assertFalse(target.exists())

    def test_reordered_inventory_has_its_own_publication_message(self):
        directory = self.root/'liberty'
        receipt = file_inventory(directory)
        receipt['cell_set']['cells'].reverse()
        (directory/'record.json').write_text(json.dumps(receipt))
        target = self.root/'kit'
        with patch.object(record, 'verify') as verify, self.assertRaises(LibraryError) as rejected:
            build(target, liberty_root=self.root)
        verify.assert_not_called()
        self.assertFalse(target.exists())
        self.assertIn('same 53 cells in a different order. Publish with ', str(rejected.exception))
        self.assertIn('--publish-final --view default (or --view min --view max).', str(rejected.exception))
        with patch.object(record, 'verify') as verify, self.assertRaisesRegex(
                LibraryError, 'same 53 cells in a different order'):
            check.validate_release(target, directory)
        verify.assert_not_called()

    def test_stale_release_keeps_generator_message_and_adds_publication_help(self):
        directory = self.root/'liberty'
        receipt = file_inventory(directory)
        target = self.root/'kit'
        for reason in ('Final release inputs or selection changed', 'Invalid final release file inventory'):
            if reason == 'Invalid final release file inventory':
                (directory/'recorded-tt-default.lib').unlink()
            with (self.subTest(reason=reason),
                  patch.object(release, 'verify_final', side_effect=ValueError(reason)) as verify,
                  self.assertRaises(LibraryError) as rejected):
                build(target, liberty_root=self.root)
            verify.assert_called_once_with(directory, receipt)
            self.assertFalse(target.exists())
            self.assertTrue(str(rejected.exception).startswith(
                'Liberty files are stale or incomplete; run make liberty. Publish with '))
            self.assertIn('--publish-final --view default (or --view min --view max).', str(rejected.exception))

    def test_single_max_view_is_refused_even_with_a_complete_file_map(self):
        directory = self.root/'liberty'
        file_inventory(directory, ('max',))
        with self.assertRaisesRegex(LibraryError, 'Unsupported release schema or views'):
            read(directory)

    def test_registered_check_requires_the_stale_input_control_to_fail_verification(self):
        directory = self.root/'liberty'
        receipt = file_inventory(directory)
        receipt['inputs'] = dict(common=dict(configuration='1'*64))
        with (patch.object(record, 'verify', return_value=receipt),
              patch.object(release, 'verify_final', return_value=receipt) as verify,
              patch.object(check, 'validate_final_views') as tables,
              self.assertRaisesRegex(CheckFailure, 'stale input control escaped')):
            check.validate_release(self.root/'check', directory)
        self.assertEqual(verify.call_args.args[1]['inputs']['common']['configuration'], '0'*64)
        self.assertEqual(receipt['inputs']['common']['configuration'], '1'*64)
        tables.assert_not_called()

    def test_registered_check_names_the_affected_views_and_files(self):
        directory = self.root/'liberty'
        file_inventory(directory, ('min', 'max'))
        name = 'recorded-ss-min.lib'
        for reason, affected in ((f'Changed final Liberty file {name}', [f'min view {name}']),
                                 ('Final release inputs or selection changed',
                                  [f'{view} view recorded-{corner}-{view}.lib'
                                   for view in ('min', 'max') for corner in config.CORNERS])):
            with (self.subTest(reason=reason),
                  patch.object(release, 'verify_final', side_effect=ValueError(reason)),
                  self.assertRaises(CheckFailure) as rejected):
                check.validate_release(self.root/'check', directory)
            message = str(rejected.exception)
            self.assertIn(reason, message)
            self.assertIn('--publish-final --view min --view max.', message)
            for file in affected:
                self.assertIn(file, message)
            if len(affected) == 1:
                self.assertNotIn('max view', message)

    def test_file_roles_come_from_record_and_bad_inventory_is_refused(self):
        directory = self.root/'liberty'
        receipt = file_inventory(directory, ('min', 'max'))
        libraries = read(directory)
        self.assertEqual([p.name for p in libraries.timing('ss')],
                         ['recorded-ss-min.lib', 'recorded-ss-max.lib'])
        self.assertEqual(libraries.path('tt').name, 'recorded-tt-max.lib')
        for altered in ({**receipt, 'grid': {**receipt['grid'], 'name': 'pilot'}},
                        {**receipt, 'cell_set': {**receipt['cell_set'],
                                                'cells': list(reversed(config.FINAL_CELLS))}}):
            (directory/'record.json').write_text(json.dumps(altered))
            with self.assertRaises(LibraryError):
                read(directory)
        file_inventory(directory, ('min', 'max'))
        (directory/'recorded-ss-min.lib').unlink()
        with self.assertRaisesRegex(LibraryError, 'missing library file'):
            read(directory)

    def test_history_bounds_check_independent_dc_with_the_same_tolerance(self):
        compare = check.compare_release_value
        self.assertTrue(compare('delay', .1, .11, 'min')['passed'])
        self.assertFalse(compare('delay', .1, .11, 'max')['passed'])
        self.assertTrue(compare('transition', .1, .09, 'max')['passed'])
        self.assertFalse(compare('transition', .1, .09, 'min')['passed'])
        self.assertFalse(compare('delay', .1, .09, 'default')['passed'])
        self.assertFalse(compare('hold', .1, .102, 'min')['passed'])
        self.assertFalse(compare('leakage', .1, .2, 'min')['passed'])
        self.assertFalse(compare('delay', .1, float('inf'), 'min')['passed'])
        for view in ('min', 'max'):
            self.assertTrue(compare('delay', .1, .101, view)['passed'])

    def test_all_readers_accept_both_complete_final_releases(self):
        # Release verification, installation and the checks read identical
        # table bytes. Cache by text and reader arguments, and give each reader
        # a fresh result. Mutated library bytes still go through the reader.
        read_library = cache(writer.read_library)
        read_values = cache(writer.read_values)

        def library_copy(*args, **kwargs):
            data = read_library(*args, **kwargs)
            return {**data, 'cells': deepcopy(data['cells']),
                    'slews_ps': data['slews_ps'].copy(), 'loads_ff': data['loads_ff'].copy(),
                    'values': [row.copy() for row in data['values']]}

        def values_copy(text):
            return read_values(text).copy()

        self.enterContext(patch.object(writer, 'read_library', library_copy))
        self.enterContext(patch.object(writer, 'read_values', values_copy))
        kit = self.root/'kit'
        for source, views in create_releases(self.root):
            with self.subTest(views=views):
                build(kit, liberty_root=source)
                directory = kit/LIBERTY_PATH
                libraries = read(directory)
                self.assertEqual(tuple(libraries.record['views']), views)
                self.assertEqual({p.name for p in directory.iterdir()},
                                 {'record.json', *libraries.record['files']})
                self.assertEqual(len(libraries.record['cell_set']['cells']), 53)
                self.assertEqual(len(list((directory.parent/'gds').glob('*.gds'))), 53)
                scan_lib = libraries.path('tt').read_text()
                cell = re.search(r'^  cell \(SDFF_X1\) \{.*?^  \}', scan_lib, re.M | re.S)
                self.assertIsNotNone(cell)
                self.assertIn('next_state : "(!SE & D) | (SE & SI)";', cell[0])
                mutated = cell[0].replace('when : "SE";', 'when : "!SE";', 1)
                self.assertNotEqual(cell[0], mutated)
                broken = scan_lib[:cell.start()]+mutated+scan_lib[cell.end():]
                with self.assertRaisesRegex(ValueError, 'Incomplete or extra sequential timing groups: SDFF_X1'):
                    check.sequential_timing_groups(parse(broken))
                platform = kit/'libs.tech/openroad'
                typical = libraries.path('tt')
                self.assertIn(typical.name, (platform/'config.mk').read_text())
                self.assertIn(typical.name, (platform/'route.tcl').read_text())
                self.assertIn('export DONT_USE_CELLS = SDFF_X1', (platform/'config.mk').read_text())
                with (patch.object(sta, 'program'),
                      patch.object(sta, 'evaluate', side_effect=sta_result) as sta_evaluate,
                      patch.object(check.subprocess, 'check_output', return_value=b'ngspice-44.2'),
                      patch.object(independent, 'measure_key', side_effect=independent_value) as measure,
                      patch.object(check, 'measure_history_point', side_effect=history_readings) as histories,
                      patch.object(check, 'check_liberty_truth', return_value=334) as logic,
                      redirect_stdout(StringIO())):
                    result = check.validate_release(source/'check', directory)
                counts = result['counts']
                self.assertEqual(counts['libraries'], 3*len(views))
                self.assertEqual(counts['stale_input_controls'], 1)
                self.assertEqual(sta_evaluate.call_count, len(views))
                for view, call in zip(views, sta_evaluate.call_args_list, strict=True):
                    expected = {c: libraries.path(c, 'min' if view == 'min' else 'max').read_text()
                                for c in config.CORNERS}
                    self.assertEqual(call.args[1], expected)
                    self.assertIs(call.kwargs['check_paths'], view != 'min')
                    self.assertEqual(call.kwargs['early_texts'],
                                     {c: libraries.path(c, 'min').read_text() for c in config.CORNERS}
                                     if view == 'max' else None)
                self.assertEqual(logic.call_count, len(views))
                self.assertGreater(measure.call_count, 0)
                for view in views:
                    self.assertEqual(counts[f'{view}_sequential_timing_groups'], 3*35)
                    self.assertEqual(counts[f'{view}_scan_terminal_orders'], 3)
                    self.assertEqual(counts[f'{view}_sensitizing_states'], 3*180)
                    self.assertEqual(counts[f'{view}_liberty_truth_vectors_matched'], 334)
                    self.assertGreater(counts[f'{view}_negative_controls'], 0)
                    controls = json.loads((source/'check'/view/'controls.json').read_text())['rows']
                    for corner in config.CORNERS:
                        detected = {r['control'] for r in controls if r['corner'] == corner and r['detected']}
                        required = {'conditional_arc', 'sequential_arc', 'double_drive_removal',
                                    'scan_terminal_order', 'scan_next_state', 'scan_clock_mode',
                                    'scan_constraint_D', 'scan_constraint_SI', 'scan_constraint_SE'}
                        if view != 'min':
                            required.update(('sta_flipped_sense', 'sta_non_unate_sense'))
                        self.assertLessEqual(required, detected)
                if views == ('default',):
                    histories.assert_not_called()
                else:
                    self.assertGreater(histories.call_count, 0)
                    self.assertEqual(counts['history_controls_detected'], 6)
                    self.assertEqual(counts['history_comparisons'], 4*histories.call_count)
                    self.assertEqual(counts['history_passed'], counts['history_comparisons'])
                    report = json.loads((source/'check/dc-intervals.json').read_text())
                    self.assertEqual(len(report), 12)
                    values = {(corner, view): check.writer.read_values(libraries.path(corner, view).read_text())
                              for corner in config.CORNERS for view in views}
                    for row in report:
                        for view in views:
                            self.assertEqual(row[view+'_ns'], values[row['corner'], view][tuple(row['key'])])
                        self.assertAlmostEqual(row['width_ps'], 1000*(row['max_ns']-row['min_ns']))
                self.check_examples(source, kit, libraries)

    def check_examples(self, source, pdk, libraries):
        for top in ('counter4', 'divider', 'fracn'):
            folder = config.ROOT/'examples/digital'/top
            sdc = folder/(top+'.sdc')
            out = source/top
            with patch.object(Runner, 'stage', return_value=''):
                run(top, [folder/(top+'.v')], sdc, out, pdk, 1)
            typical = libraries.path('tt')
            synthesis = (out/'synthesis.ys').read_text()
            self.assertIn(f'read_liberty -lib "{typical}"\n', synthesis)
            for command in ('dfflibmap', 'abc'):
                self.assertIn(f'{command} -liberty "{typical}" -dont_use SDFF_X1\n', synthesis)
            def reads(stage):
                return [line for line in (out/(stage+'.tcl')).read_text().splitlines()
                        if line.startswith('read_liberty ')]

            for stage in ('placement', 'post-clock-repair'):
                self.assertEqual(reads(stage), [f'read_liberty {{{libraries.path("ss")}}}'])
            self.assertIn('BUF_X8', (out/'placement.tcl').read_text())
            self.assertNotIn('BUF_X8', (out/'hold-repair.tcl').read_text())
            self.assertEqual(reads('hold-repair'), [f'read_liberty {{{libraries.path("ff", "min")}}}'])
            for corner in config.CORNERS:
                paths = libraries.timing(corner)
                expected = ([f'read_liberty {{{paths[0]}}}'] if len(paths) == 1 else
                            [f'read_liberty -min {{{paths[0]}}}', f'read_liberty -max {{{paths[1]}}}'])
                self.assertEqual(reads(f'timing-{corner}'), expected)
                if top == 'divider':
                    with patch.object(Runner, 'openroad', return_value='') as openroad:
                        with self.assertRaisesRegex(ValueError, 'Missing reset'):
                            report_reset(Runner(out, [], 1), pdk, sdc, corner, 5)
                    text = openroad.call_args.args[1]
                    self.assertEqual(text.splitlines()[:len(expected)], expected)
                    self.assertIn('report_checks -from [get_ports rst_n]', text)

    def test_tool_check_links_the_recorded_views(self):
        pdk = self.root/'pdk'
        directory = pdk/LIBERTY_PATH
        for views in (('default',), ('min', 'max')):
            file_inventory(directory, views)
            libraries = read(directory)
            out = self.root/('+'.join(views))
            out.mkdir()
            masters = digital_tools.platform_fixture.LOGIC

            def native(tool, _args, label):
                from subprocess import CompletedProcess
                if tool == 'yosys':
                    cells = {name: {'type': name} for name in masters}
                    (out/f'{label}.json').write_text(json.dumps(dict(
                        modules={'route_fixture': {'cells': cells}})))
                    log = ''
                else:
                    log = f'LINKED {len(masters)}' if tool == 'sta' else f'LINKED 53 {len(masters)}'
                return CompletedProcess([], 0, log+'\n', '')

            result = digital_tools.installed_smoke(out, native, pdk, libraries)
            self.assertEqual(result, dict(installed_lef_cells=53, installed_linked_signal_cells=49))
            self.assertIn(str(libraries.path('tt')), (out/'installed-liberty.ys').read_text())
            self.assertIn('zpdk45_std.v', (out/'installed-verilog.ys').read_text())
            for file in ('installed-sta.tcl', 'installed-road.tcl'):
                text = (out/file).read_text()
                if len(views) == 2:
                    self.assertIn(f'read_liberty -min {{{libraries.path("tt", "min")}}}', text)
                    self.assertIn(f'read_liberty -max {{{libraries.path("tt", "max")}}}', text)
                else:
                    self.assertIn(f'read_liberty {{{libraries.path("tt")}}}', text)
