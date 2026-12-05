# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fixtures for the regulator circuit, check results and kit ownership."""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks import common
from checks.examples.ldo.views import check
from env.lock import load_lock
from examples.analog import schematic
from examples.analog.ldo import bench, generate, layout
from examples.analog.sim import netlist
from generators.klayout import netlist_ref, pdk, release
from generators.pcells import mos, tap
from generators.pcells.tapvia import Inputs
from generators.pex import layout_ports

ROOT = check.ROOT
SPEC = bench.load_spec()
BUILD = ROOT/'build'


class CircuitTests(unittest.TestCase):
    def setUp(self):
        self.design = generate.load_design(generate.DESIGN, SPEC)
        self.circuit = netlist.render(self.design)
        BUILD.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix='ldo-views-', dir=BUILD)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        for name in ('tech', 'devices'):
            (self.work/name).symlink_to(ROOT/name, target_is_directory=True)
        selectors = self.work/netlist_ref.SELECTOR_INVENTORY_PATH
        selectors.parent.mkdir(parents=True)
        selectors.write_text(json.dumps(pdk.library_selectors()))

    def test_swapped_ordered_ports_rejected(self):
        check.verified_netlist(self.circuit, self.design, ROOT)
        pins = self.design['pins']
        swapped = pins.copy()
        swapped[2], swapped[5] = swapped[5], swapped[2]
        mutated = self.circuit.replace(' '.join(pins), ' '.join(swapped), 1)
        with self.assertRaisesRegex(ValueError, 'ordered ports'):
            check.verified_netlist(mutated, self.design, ROOT)

    def test_off_grid_width_rejected_at_design_input(self):
        design = deepcopy(self.design)
        inputs = Inputs()
        width = design['devices'][0]['parameters']['W']
        design['devices'][0]['parameters']['W'] = float(width + inputs.dbu_nm)
        path = self.work/'design.json'
        path.write_text(json.dumps(design))
        with self.assertRaisesRegex(ValueError, 'W is outside its range or grid'):
            generate.load_design(path, SPEC)

    def test_compact_layout_and_placement_file(self):
        geometry = layout.build(self.design)
        self.assertEqual(layout.build(deepcopy(self.design)), geometry)
        x1, y1, x2, y2 = layout.envelope(geometry.rectangles)
        inputs = Inputs()
        self.assertLess(max(x2-x1, y2-y1) * inputs.dbu_nm, 25_000)
        self.assertEqual([text[2] for text in geometry.pins], self.design['pins'])
        self.assertEqual([text[2] for text in geometry.labels], self.design['nets'])
        labels = {name: (layer, x, y) for layer, _, name, x, y in geometry.labels}
        self.assertTrue(all(labels[name] == (layer, x, y)
                            for layer, _, name, x, y in geometry.pins))

        path = self.work/'placements.json'
        layout.write_placements(geometry, path)
        schematic = layout_ports.parse_schematic(self.circuit)
        placements = layout_ports.parse_placements(path.read_text(), schematic, inputs)
        self.assertEqual(len({placement.tap for placement in placements.values()}), 2)
        drawn = {(r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2) for r in geometry.rectangles}
        for device in self.design['devices']:
            name, kind = device['name'], device['device']
            placed = placements['X'+name]
            transistor = mos(kind, **device['parameters']).rectangles
            tap_kind = 'ptap' if kind == 'nfet_core' else 'ntap'
            body = tap(kind=tap_kind, W=layout.TAP_SIZE_NM, L=layout.TAP_SIZE_NM)
            with self.subTest(device=name):
                for template, transform in ((transistor, placed.mos), (body, placed.tap)):
                    self.assertTrue(all((r.layer, r.datatype, *transform.box(r)) in drawn for r in template))

    def test_compact_layout_accepts_equivalent_numeric_sizes(self):
        design = deepcopy(self.design)
        for device in design['devices']:
            device['parameters'] = {key: float(value) for key, value in device['parameters'].items()}
        self.assertEqual(layout.build(design), layout.build(self.design))

    def test_compact_layout_rejects_changed_device_sizes(self):
        for name, parameter, value in (('MLOAD1', 'L', 100), ('MLOAD2', 'L', 100),
                                       ('MPASS', 'W', 200)):
            with self.subTest(device=name, parameter=parameter, value=value):
                design = deepcopy(self.design)
                device, = (d for d in design['devices'] if d['name'] == name)
                device['parameters'][parameter] = value
                with self.assertRaisesRegex(ValueError, r'parameter sets from design\.json'):
                    layout.build(design)

    def test_compact_layout_rejects_sizes_from_edited_design_file(self):
        design = deepcopy(self.design)
        device, = (d for d in design['devices'] if d['name'] == 'MPASS')
        device['parameters']['W'] = 200
        path = self.work/'design.json'
        path.write_text(json.dumps(design))
        design = generate.load_design(path, SPEC)
        with patch.object(layout, '__file__', str(path.with_name('layout.py'))):
            with self.assertRaisesRegex(ValueError, r'parameter sets from design\.json'):
                layout.build(design)

    def test_swapped_output_and_supply_rejected_by_layout(self):
        design = deepcopy(self.design)
        pass_device, = (d for d in design['devices'] if d['name'] == 'MPASS')
        pass_device['terminals'].update(D='VIN', S='VOUT')
        with self.assertRaisesRegex(ValueError, 'does not match a local LDO port'):
            layout.build(design)

    def test_mask_controls_change_the_output_route(self):
        geometry = layout.build(self.design)
        cut = check.cut_output(geometry)
        self.assertEqual(set(geometry.rectangles) - set(cut.rectangles), set(geometry.output_cuts))
        self.assertEqual(cut.labels, geometry.labels)
        self.assertIn(geometry.pass_drain, cut.rectangles)

        reduced = check.reduce_output_spacing(geometry, ROOT)
        spur, = set(reduced.rectangles) - set(geometry.rectangles)
        inputs = Inputs()
        self.assertEqual(spur.y1 - geometry.pass_source.y2, inputs.rule('METAL1.2') - inputs.grid)
        self.assertEqual(reduced.labels, geometry.labels)

    def test_native_selectors_and_terminal_roles(self):
        # Use the checkout contracts and a temporary selector inventory.
        library = self.work/check.LIBRARIES
        core = f'.lib {library}/zpdk45_mc.lib tt'
        passive = f'.lib {library}/zpdk45_passive.lib typ'
        selected = self.circuit.replace('.ends LDO', f'{core}\n{passive}\n.ends LDO')
        check.verified_netlist(selected, self.design, self.work, 'tt')
        for replacement in (core.replace(str(library), '/wrong-kit'),
                            core.replace(' tt', ' ss'), core+'\n'+core, ''):
            with self.subTest(replacement=replacement):
                with self.assertRaises(ValueError):
                    check.verified_netlist(selected.replace(core, replacement),
                                           self.design, self.work, 'tt')
        reversed_gate_and_drain = selected.replace('XMPASS VOUT PASS_GATE', 'XMPASS PASS_GATE VOUT')
        with self.assertRaisesRegex(ValueError, 'terminal roles'):
            check.verified_netlist(reversed_gate_and_drain, self.design, self.work, 'tt')

    def stub_tool(self, name, script):
        path = self.work/'tools/bin'/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n'+script+'\n')
        path.chmod(0o700)

    def tool_error(self):
        # Supply the installed inputs read before simulation. The release fixture
        # separately exercises real installation and this fixture uses no EDA tools.
        ldo = self.work/check.EXAMPLE
        (ldo/'netlist').mkdir(parents=True, exist_ok=True)
        shutil.copyfile(generate.DESIGN, ldo/'design.json')
        (ldo/'netlist/ldo.spice').write_text(self.circuit)
        (ldo/'netlist/ldo.json').write_text(netlist_ref.dumps(netlist.specification(self.design))+'\n')
        spec = self.work/check.SPEC
        spec.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(bench.SPEC_PATH, spec)
        out = self.work/'row.json'
        with patch.object(common, 'BUILD', self.work/'checks'), \
                patch.object(check, 'relocate', return_value=(self.work, SPEC)), \
                patch.dict(os.environ, TOOLS_PREFIX=str(self.work/'tools')), \
                patch.object(sys, 'argv', ['check.py', '--out', str(out)]), redirect_stdout(io.StringIO()):
            self.assertEqual(check.main(check.CHECK, check.run), 2)
        row = json.loads(out.read_text())
        self.assertEqual(row['status'], 'could not run')
        error = row['error']
        self.assertNotRegex(error, r"""(^|[\s'"(:])/""")
        return error

    def test_unavailable_tools_row_uses_path_free_error(self):
        for tool in ('xschem', 'ngspice', 'klayout'):
            path = self.work/'tools/bin'/tool
            path.parent.mkdir(parents=True, exist_ok=True)
            for state in ('missing', 'non-executable'):
                with self.subTest(tool=tool, state=state):
                    if state == 'non-executable':
                        path.touch(mode=0o600)
                    error = self.tool_error()
                    self.assertTrue(error.startswith(f'pinned {tool} is not executable;'), error)
            self.stub_tool(tool, 'exit 99')

    def test_xschem_failure_row_uses_relative_corner_log(self):
        versions = {pin['name']: pin['version'] for pin in load_lock()}
        self.stub_tool('xschem', f"""if [ "$1" = --version ]; then
    printf '%s\n' 'XSCHEM V{versions["xschem"]}'
    exit 0
fi
exit 1""")
        self.stub_tool('ngspice', 'exit 99')
        self.stub_tool('klayout', 'exit 99')
        error = self.tool_error()
        self.assertTrue(error.startswith('Xschem could not netlist tt; see tt/xschem.log;'), error)

    def test_ngspice_failure_row_uses_relative_corner_directory(self):
        versions = {pin['name']: pin['version'] for pin in load_lock()}
        library = self.work/check.LIBRARIES
        selectors = [f'.lib "{library/name}" {section}' for name, section in schematic.selectors('tt')]
        selected = self.circuit.replace('.ends LDO', '\n'.join([*selectors, '.ends LDO']))
        self.stub_tool('xschem', f"""if [ "$1" = --version ]; then
    printf '%s\n' 'XSCHEM V{versions["xschem"]}'
    exit 0
fi
cat > LDO.spice <<'NETLIST'
{selected}NETLIST""")
        self.stub_tool('ngspice', f"""if [ "$1" = --version ]; then
    printf '%s\n' 'ngspice-{versions["ngspice"]}:'
    exit 0
fi
exit 1""")
        self.stub_tool('klayout', 'exit 99')
        self.assertRegex(self.tool_error(), r'^schematic-tt-[^/]+/0_dc: ngspice_exit_status: 1;')


class ReleaseTests(unittest.TestCase):
    def test_run_reports_the_selected_release(self):
        BUILD.mkdir(exist_ok=True)
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BUILD)))
        kit = work/'relocated-kit'
        marker = kit/'tech/kit.json'
        marker.parent.mkdir(parents=True)
        with (patch.object(check, 'executable', return_value=sys.executable),
              patch.object(check, 'relocate', return_value=(kit, SPEC)),
              patch.object(generate, 'load_design'),
              patch.object(check, 'native_version'),
              patch.object(check, 'qualification', return_value=({}, ['stub qualification failure']))):
            for version in ('1.4', '1.5'):
                with self.subTest(version=version):
                    marker.write_text(json.dumps({'version': version}))
                    with self.assertRaisesRegex(common.CheckFailure, 'stub qualification failure') as failure:
                        check.run(work)
                    self.assertEqual(failure.exception.measurements['release'], version)

    def test_relocation_requires_a_canonical_matching_installed_release(self):
        BUILD.mkdir(exist_ok=True)
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=BUILD)))
        source = work/'source'
        marker = source/'tech/kit.json'
        marker.parent.mkdir(parents=True)
        error = '^select and install kit 1.4 or later with make pdk$'

        with patch.object(check.shutil, 'copytree', side_effect=RuntimeError('copy selected kit')) as copy:
            for selected, invalid in (
                ((1, 4), ('v1.4', '1.04', '01.4', '１.４', '1.5')),
                ((1, 5), ('v1.5', '1.05', '01.5', '１.５', '1.4')),
            ):
                with patch.object(release, 'kit_version', return_value=selected):
                    marker.write_text(json.dumps({'version': '.'.join(map(str, selected))}))
                    with self.subTest(accepted=selected), self.assertRaisesRegex(RuntimeError, '^copy selected kit$'):
                        check.relocate(source, work)
                    copy.assert_called_once_with(source, work/'relocated-kit')
                    copy.reset_mock()

                    documents = ([], 123, None, {}, *({'version': value} for value in (*invalid, 1.4, None, True)))
                    for document in documents:
                        with self.subTest(selected=selected, document=document), self.assertRaisesRegex(ValueError, error):
                            marker.write_text(json.dumps(document))
                            check.relocate(source, work)
                    with self.assertRaisesRegex(ValueError, error):
                        marker.write_bytes(b'{')
                        check.relocate(source, work)
                    marker.unlink()
                    with self.assertRaisesRegex(ValueError, error):
                        check.relocate(source, work)
                    marker.mkdir()
                    with self.assertRaisesRegex(ValueError, error):
                        check.relocate(source, work)
                    marker.rmdir()

            with patch.object(release, 'kit_version', return_value=(1, 4)):
                for raw in (
                    '{"version": "1.4", "selectable_versions": ["1.2", "1.3"]}',
                    '{"version": "1.4", "components": []}',
                    '{"version": "1.4", "selectable_versions": ["1.4", "1.04"]}',
                    '{"version": "1.4", "selectable_versions": ["1.4", "1.3"]}',
                    '{"version": "1.5", "version": "1.4"}',
                    '{"version": "1.4", "version": "1.4"}',
                    '{"version": "1.4", "interface": {"name": "first", "name": "second"}}',
                    '{"version":"1.4","x":NaN}',
                    '{"version":"1.4","x":Infinity}',
                    '{"version":"1.4","x":-Infinity}',
                ):
                    with self.subTest(marker=raw), self.assertRaisesRegex(ValueError, error):
                        marker.write_text(raw)
                        check.relocate(source, work)

            with patch.object(release, 'kit_version', return_value=(1, 3)), self.assertRaisesRegex(ValueError, error):
                marker.write_text('{"version":"1.3"}')
                check.relocate(source, work)
            copy.assert_not_called()

    def test_regulator_views_are_installed_and_removed_at_the_selected_release(self):
        owners = release.checkout_ownership()
        generator = 'examples/analog/ldo/generate.py'
        source_paths = (generator, 'examples/analog/ldo/design.json',
                        'examples/analog/ldo/README.md', 'checks/examples/ldo/views/check.py',
                        'examples/analog/ldo/layout.py', 'tests/test_ldo_views.py')
        for path in source_paths:
            with self.subTest(path=path):
                self.assertEqual(owners.files[path], '1.4')
                self.assertTrue(owners.includes(path, (1, 4)))
                self.assertFalse(owners.includes(path, (1, 3)))
                self.assertFalse(owners.includes(path, (1, 1)))

        expected = {f'examples/analog/ldo/{path}' for path in (
            'README.md', 'design.json', 'layout/ldo.gds', 'netlist/ldo.json', 'netlist/ldo.spice',
            'schematic/analog_port.sym', 'schematic/xschemrc', 'schematic/tt/LDO.sch',
            'schematic/ss/LDO.sch', 'schematic/ff/LDO.sch')}
        self.assertEqual(owners.required_installed((1, 4), source=generator), expected)
        self.assertFalse(owners.required_installed((1, 3), source=generator))

        BUILD.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='ldo-kit-', dir=BUILD) as work:
            work = Path(work)
            source = work/'source'
            shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(
                '.*', 'build', 'logs', 'reviews', '__pycache__', '*.pyc'))
            marker = source/'tech/kit.json'
            config = dict(json.loads(marker.read_text()), selectable_versions=['1.3', '1.5'])
            kit = source/'build/pdk'
            installed_marker = kit/'tech/kit.json'
            kit_version = release.kit_version
            for version, installed in (('1.5', True), ('1.3', False)):
                with self.subTest(version=version):
                    marker.write_text(json.dumps(config | {'version': version}))
                    result = subprocess.run(['make', 'pdk', f'PYTHON={sys.executable}'], cwd=source,
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                    for path in expected:
                        self.assertEqual((kit/path).is_file(), installed, path)
                    with patch.object(check, 'ROOT', source), patch.object(
                            release, 'kit_version',
                            side_effect=lambda directory=source/'tech': kit_version(directory)):
                        if installed:
                            # The base install has the same LDO inputs in all three releases.
                            # Exercise relocation with each matching pair of version markers.
                            original = installed_marker.read_bytes()
                            installed_config = json.loads(original)
                            try:
                                for matching, pair in (('1.4', ['1.4', '1.5']), ('1.6', ['1.5', '1.6']),
                                                       ('1.5', ['1.5', '1.6'])):
                                    with self.subTest(matching=matching):
                                        marker.write_text(json.dumps(dict(
                                            config, version=matching, selectable_versions=pair)))
                                        installed_marker.write_text(json.dumps(installed_config | {'version': matching}))
                                        relocated, spec = check.relocate(kit, work/matching)
                                        self.assertEqual(kit_version(relocated/'tech'), release.version(matching))
                                        self.assertEqual(spec, SPEC)
                                for rejected in ('1.4', 'v1.5', '1.05', '01.5', '１.５'):
                                    with self.subTest(rejected=rejected):
                                        installed_marker.write_text(json.dumps(installed_config | {'version': rejected}))
                                        with self.assertRaisesRegex(ValueError, 'select and install kit 1.4 or later'):
                                            check.relocate(kit, work/f'rejected-{rejected}')
                            finally:
                                installed_marker.write_bytes(original)
                                marker.write_text(json.dumps(config | {'version': version}))
                        else:
                            with self.assertRaisesRegex(ValueError, 'select and install kit 1.4 or later'):
                                check.relocate(kit, work)
                    result = subprocess.run(
                        [sys.executable, '-B', '-c', 'from checks.run_all import CHECKS; '
                         f'assert ({check.CHECK!r} in CHECKS) is {installed!r} and "examples" in CHECKS'],
                        cwd=source, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
