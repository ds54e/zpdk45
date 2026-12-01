# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fast public IO refusal tests."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from checks.lvs.thkox_body import CDL
from checks.pex import check as pex_check
from generators.klayout import lvs
from tests.release_support import NEWER, OLDER_NUMBER, THIN_NUMBER, THIN_RELEASE
from tools import zpdk45_lvs, zpdk45_pex


class RoutedRefusals(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.layout = self.folder/'layout.gds'
        self.layout.touch()

    def test_routed_reference_names_the_class_before_netgen(self):
        setup = self.folder/'setup.tcl'
        setup.touch()
        report = self.folder/'comparison.rpt'
        for polarity in 'np':
            for mode in ('gate', 'tied'):
                cell = f'body_{polarity}_{mode}'
                with (self.subTest(cell=cell), redirect_stderr(io.StringIO()) as message,
                      patch.dict(os.environ, clear=True),
                      patch.object(zpdk45_lvs.subprocess, 'run') as native):
                    status = zpdk45_lvs.main(['--layout', str(self.layout), '--routed-netlist', str(CDL),
                                              '--cell', cell, '--netgen-setup', str(setup),
                                              '--report', str(report)])
                    self.assertEqual(status, 2)
                    self.assertEqual(message.getvalue(),
                                     f'Error: ROUTED_UNSUPPORTED_THICK_OXIDE_IO: {polarity}fet_thkox\n')
                    native.assert_not_called()
                    self.assertFalse(report.exists())

    def test_routed_reader_cannot_supply_an_arbitrary_class_diagnostic(self):
        setup = self.folder/'setup.tcl'
        setup.touch()
        report = self.folder/'comparison.rpt'
        with (patch.dict(os.environ, clear=True), redirect_stderr(io.StringIO()) as message,
              patch.object(zpdk45_lvs, 'netgen_reference_spice',
                           side_effect=ValueError('ROUTED_UNSUPPORTED_THICK_OXIDE_IO: private_CDL_name'))):
            status = zpdk45_lvs.main(['--layout', str(self.layout), '--routed-netlist', str(CDL),
                                      '--cell', 'TOP', '--netgen-setup', str(setup), '--report', str(report)])
        self.assertEqual(status, 2)
        self.assertEqual(message.getvalue(), 'Error: Invalid routed CDL or device parameters\n')
        self.assertFalse(report.exists())

    def test_routed_reference_uses_the_selected_kit_across_releases(self):
        from generators.klayout import pdk, release

        checkout = self.folder/'checkout'
        for name in ('tools', 'env', 'tech', 'devices', 'generators/klayout', 'generators/pcells'):
            shutil.copytree(zpdk45_lvs.ROOT/name, checkout/name)
        marker = checkout/'tech/kit.json'
        # Exercise opposing reader boundaries even after both selections include thick oxide.
        config = dict(release.read(marker), selectable_versions=[THIN_RELEASE, NEWER])
        report = self.folder/'comparison.rpt'
        for version, selected, expected in (
                (THIN_RELEASE, OLDER_NUMBER, 'ROUTED_UNSUPPORTED_THICK_OXIDE_IO: nfet_thkox'),
                (NEWER, THIN_NUMBER, 'NO_SPICE_MODEL_IN_CONTRACT')):
            with self.subTest(checkout=version, selected=selected):
                marker.write_text(json.dumps(dict(config, version=version)))
                kit = self.folder/f'kit-{selected[0]}.{selected[1]}'
                pdk.install_inputs(kit, release.Projection(selected=selected))
                setup = kit/'libs.tech/klayout/lvs/zpdk45_setup.tcl'
                setup.parent.mkdir(parents=True)
                setup.touch()
                result = subprocess.run(
                    [sys.executable, '-I', str(checkout/'tools/zpdk45_lvs.py'),
                     '--layout', str(self.layout), '--routed-netlist', str(CDL),
                     '--cell', 'body_n_tied', '--report', str(report)],
                    env=dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name),
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stderr, f'Error: {expected}\n')
                self.assertFalse(report.exists())

    def test_pex_design_names_the_class_before_opening_the_layout(self):
        path = self.folder/'design.json'
        output = self.folder/'netlist.spice'
        for model in ('nfet_thkox', 'pfet_thkox'):
            for source in ('B', 'S'):
                with (self.subTest(model=model, source=source), redirect_stderr(io.StringIO()) as message,
                      patch.object(zpdk45_pex.subprocess, 'run') as native):
                    pins = ['D', 'G', 'B'] if source == 'B' else ['D', 'G', 'S', 'B']
                    device = dict(name='M1', device=model, terminals=dict(D='D', G='G', S=source, B='B'),
                                  parameters=dict(W=1000, L=180, NF=1, M=1))
                    design = dict(name='TOP', schema_version=1, units='nm', nets=pins, pins=pins,
                                  devices=[device])
                    path.write_text(json.dumps(design))
                    status = zpdk45_pex.main(['--layout', str(self.layout), '--design', str(path),
                                              '--output', str(output)])
                    self.assertEqual(status, 2)
                    self.assertEqual(message.getvalue(), f'Extraction failed: Design input {path}: '
                                     f'PEX_UNSUPPORTED_THICK_OXIDE_IO: {model}\n')
                    native.assert_not_called()
                    self.assertFalse(output.exists())

    def test_pex_marker_refusal_requires_exit_diagnostic_and_absent_output(self):
        design = self.folder/'inv.json'
        output = self.folder/'inv.cli.spice'
        prefix = f'Extraction failed: Layout input {self.layout} with design {design}: '
        cause = 'PEX_UNSUPPORTED_THICK_OXIDE_IO_MASK: thkox'
        diagnostic = prefix + cause + '\n'

        def errors(returncode=2, stderr=diagnostic):
            result = subprocess.CompletedProcess([], returncode, stderr=stderr)
            return pex_check.marker_refusal_errors(result, self.layout, design, output)

        self.assertEqual(errors(), [])
        self.assertEqual(errors(returncode=0), ['Expected CLI exit 2, got 0'])
        self.assertEqual(errors(stderr=f'Note: {cause}\n{prefix}unknown GDS layer/purpose\n'),
                         ['Final stderr diagnostic did not match the named thkox mask refusal'])
        output.touch()
        self.assertEqual(errors(), ['CLI left an output directory entry'])
        output.unlink()
        output.symlink_to(self.folder/'missing.spice')
        self.assertEqual(errors(), ['CLI left an output directory entry'])
        output.unlink()
        self.assertEqual(errors(), [])

    def test_registered_pex_skips_marked_cases_without_thick_oxide_devices(self):
        mutations = {
            'sheet_resistance_plus_10_percent': 'recorded measurement changed',
            'sheet_resistance_plus_10_percent_metal3': 'recorded measurement changed',
            'one_square_removed': 'coupon outcome changed',
        }
        controls = {name: dict(detected=True) for name in
                    ('removed_via_cut', 'half_overlap_shield', 'writer_removed_cut',
                     'writer_missing_label', 'writer_unknown_layer', 'writer_sheet_resistance')}
        for name, reason in mutations.items():
            controls[name] = dict(detected=True, observation=dict(id=name, error=f'{name}: {reason}'))
        native = dict(coupons=[dict(id=name) for name in mutations],
                      circuits=[dict(name=name) for name in pex_check.NAMES],
                      native_regressions=dict(run=5, failures=0, errors=0, ok=True),
                      negative_controls=controls)
        spice = '* extracted netlist\n.end\n'
        cli_report = json.dumps(dict(section_store=dict(status='used'), section_solves=0))

        def invoke(argv, log, **kwargs):
            if log.name == 'version.log':
                return subprocess.CompletedProcess(argv, 0, stdout='KLayout 0.30.7\n')
            if log.name == 'native.log':
                (log.parent/'native.json').write_text(json.dumps(native))
                for name in pex_check.NAMES:
                    (log.parent/(name+'.spice')).write_text(spice)
                return subprocess.CompletedProcess(argv, 0)
            self.assertIn(log.name, {name+'.cli.log' for name in pex_check.NAMES})
            argv[argv.index('--output') + 1].write_text(spice)
            return subprocess.CompletedProcess(argv, 0, stderr=cli_report)

        def assess(coupons, observations, expected):
            return [row['error'] for row in observations if 'error' in row], {}

        with (patch.object(pex_check.release, 'kit_version', return_value=THIN_NUMBER),
              patch.object(pex_check.layouts, 'write_gds'),
              patch.object(pex_check, 'command', side_effect=invoke),
              patch.object(pex_check, 'assess', side_effect=assess),
              patch.object(pex_check, 'repeatability_errors', return_value=[]),
              patch.object(pex_check, 'subprocess') as cli,
              patch.object(pex_check, 'write_marked_inverters') as write_marked,
              redirect_stdout(io.StringIO()) as log):
            cli.run.return_value = subprocess.CompletedProcess(
                [], 2, stdout='', stderr='writer_unknown_layer.gds: unknown GDS layer/purpose\n')
            result = pex_check.run(self.folder)

        self.assertEqual(log.getvalue(),
                         'Skipping inv-marked.gds and inv-marked-child.gds (devices/thkox not selected)\n')
        write_marked.assert_not_called()
        self.assertEqual(cli.run.call_count, 2)
        self.assertEqual(result['counts']['cli_cases'], 5)
        self.assertEqual(list(self.folder.rglob('*marked*')), [])

    def test_pex_runs_mask_check_before_native_extraction(self):
        app = self.folder/'klayout'
        app.touch()
        design = zpdk45_pex.ROOT/'examples/analog/design/inv.json'

        def invoke(argv, **kwargs):
            if '-v' in argv:
                return subprocess.CompletedProcess(argv, 0, stdout='KLayout 0.30.7\n')
            request = Path(argv[argv.index('-rd') + 1].removeprefix('request='))
            self.assertIn('-rm', argv)
            startup = argv.index('-rm')
            main = argv.index('-r')
            self.assertLess(startup + 1, main)
            script = Path(argv[startup + 1])
            self.assertEqual(script, request.parent/'check_io_mask.py')
            self.assertTrue(script.is_file())
            self.assertEqual(Path(argv[main + 1]), zpdk45_pex.ROOT/'generators/pex/command.py')
            Path(json.loads(request.read_text())['output']).write_text('* inverter\n.end\n')
            return subprocess.CompletedProcess(argv, 0)

        output = self.folder/'inv.spice'
        with patch.object(zpdk45_pex.subprocess, 'run', side_effect=invoke):
            self.assertEqual(zpdk45_pex.run(self.layout, design, output, app), 0)
        self.assertTrue(output.is_file())

    def test_pex_mask_check_reads_only_drawn_markers_in_each_cell(self):
        tech = lvs.load_tech()
        row = next(row for row in tech['layers.json']['layers'] if row['name'] == 'thkox')
        flag, script = zpdk45_pex.io_mask_check(self.folder, tech)
        self.assertEqual(flag, '-rm')
        job = self.folder/'request.json'
        error = self.folder/'error.json'
        job.write_text(json.dumps(dict(layout=str(self.layout), error=str(error))))
        for marked in (False, True):
            with self.subTest(marked=marked):
                api = Mock()
                options = api.LoadLayoutOptions.return_value
                layout = api.Layout.return_value
                top, child = Mock(), Mock()
                layout.each_cell.return_value = [top, child]
                top.shapes.return_value.is_empty.return_value = True
                child.shapes.return_value.is_empty.return_value = not marked
                with patch.dict(sys.modules, pya=api):
                    exec(compile(Path(script).read_text(), script, 'exec'), {'request': str(job)})
                api.LayerInfo.assert_called_once_with(row['gds_layer'], row['purposes']['drawing'])
                api.LayerMap.return_value.map.assert_called_once_with(api.LayerInfo.return_value, 0)
                options.set_layer_map.assert_called_once_with(api.LayerMap.return_value, False)
                self.assertIs(options.text_enabled, False)
                layout.read.assert_called_once_with(str(self.layout), options)
                child.shapes.assert_called_once_with(layout.find_layer.return_value)
                stop = api.Application.instance.return_value.exit
                if marked:
                    self.assertEqual(json.loads(error.read_text())['error'],
                                     'PEX_UNSUPPORTED_THICK_OXIDE_IO_MASK: thkox')
                    stop.assert_called_once_with(2)
                else:
                    self.assertFalse(error.exists())
                    stop.assert_not_called()

    def test_pex_early_kit_preflight_still_checks_the_io_marker(self):
        from generators.klayout import release

        early = release.Projection(selected=(1, 1)).data
        self.assertFalse(lvs.excluded_markers(early))
        flag, script = zpdk45_pex.io_mask_check(self.folder, early)
        self.assertEqual(flag, '-rm')
        job, error = self.folder/'request.json', self.folder/'error.json'
        job.write_text(json.dumps(dict(layout=str(self.layout), error=str(error))))
        api = Mock()
        layout = api.Layout.return_value
        top, child = Mock(), Mock()
        layout.each_cell.return_value = [top, child]
        top.shapes.return_value.is_empty.return_value = True
        child.shapes.return_value.is_empty.return_value = False
        with patch.dict(sys.modules, pya=api):
            exec(compile(Path(script).read_text(), script, 'exec'), {'request': str(job)})
        self.assertEqual(json.loads(error.read_text())['error'], 'PEX_UNSUPPORTED_THICK_OXIDE_IO_MASK: thkox')
        api.Application.instance.return_value.exit.assert_called_once_with(2)
