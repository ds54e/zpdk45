# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify release selection and live junction capacitance for direct HVT models."""
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.models.junction import check
from checks.schematic import installed
from generators.klayout import pdk, release
from generators.klayout.manifest import executable
from generators.symbols import schematic
from models.fit.hvt import library

ROOT = library.ROOT
SHIPPED = ROOT/'models/lib'
RELEASE = (6, 0)
DISTANCES = rb'(?m)^\+ (?:dmcg|dmci)=\S+\n'


class HVTDirectJunctionGeometryTests(unittest.TestCase):
    def scratch(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        return Path(self.enterContext(TemporaryDirectory(dir=build)))

    def test_legacy_bytes_and_projection_boundary(self):
        shipped = {name: (SHIPPED/name).read_bytes() for name in (library.DIRECT, library.GUARDED)}
        self.assertNotRegex(shipped[library.DIRECT], DISTANCES)
        for selected in (None, (4, 5), (5, 0), (5, 5), (5, 99)):
            with self.subTest(selected=selected):
                self.assertEqual({name: text.encode('ascii') for name, text in
                                  library.render(kit_version=selected).items()}, shipped)
        for selected in (RELEASE, (6, 1)):
            with self.subTest(selected=selected):
                projected = library.render(kit_version=selected)
                direct = projected[library.DIRECT].encode('ascii')
                self.assertEqual(len(re.findall(DISTANCES, direct)), 4)
                self.assertEqual(re.sub(DISTANCES, b'', direct), shipped[library.DIRECT])
                self.assertEqual(projected[library.GUARDED].encode('ascii'), shipped[library.GUARDED])

    def test_live_zero_bias_capacitance(self):
        spice = executable('ngspice')
        banner = subprocess.run([spice, '--version'], check=True, capture_output=True, text=True, timeout=60)
        self.assertRegex(banner.stdout, r'\bngspice-44\.2(?![\w.-])')
        work = self.scratch()
        controls = check.hvt_cases(spice, work, RELEASE)
        self.assertTrue(all(controls.values()), controls)
        measurements = json.loads((work/'measurements.json').read_text())
        for model, target in (('nfet_hvt', 5.044e-16), ('pfet_hvt', 4.879e-16)):
            with self.subTest(model=model):
                legacy = measurements['legacy'][model]
                direct = measurements['projected'][model]
                checked = measurements['projected'][model+'_x']
                for values in (legacy, direct, checked):
                    self.assertEqual(values['D'], values['S'])
                for terminal in ('D', 'S'):
                    self.assertTrue(math.isclose(legacy[terminal], 2.80e-16, rel_tol=1e-4), legacy)
                    self.assertTrue(math.isclose(checked[terminal], target, rel_tol=1e-4), checked)
                    self.assertTrue(math.isclose(direct[terminal], checked[terminal], rel_tol=1e-6), direct)

    def test_native_check_rejects_bad_distances_and_capacitance(self):
        projected = library.render(kit_version=RELEASE)
        text = projected[library.DIRECT]
        for broken, diagnosis in (
            (check.variant(text, distance=True), 'dmcg distance differs'),
            (re.sub(r'(?m)^\+ cjs=\S+', '+ cjs=0', text, count=1), 'nfet_hvt junction capacitance differs'),
        ):
            with (self.subTest(diagnosis=diagnosis),
                  patch.object(library, 'render', return_value={**projected, library.DIRECT: broken}),
                  self.assertRaisesRegex(AssertionError, diagnosis)):
                check.hvt_cases(executable('ngspice'), self.scratch(), RELEASE)

    def test_install_projection(self):
        scratch = self.scratch()
        source = (SHIPPED/library.DIRECT).read_bytes()
        projected = library.render(kit_version=RELEASE)[library.DIRECT].encode('ascii')
        for selected, out, expected in (((4, 5), scratch/'legacy', source),
                                        (RELEASE, scratch/'projected', projected)):
            with self.subTest(selected=selected):
                schematic.install(out, selected=selected)
                installed = out/'libs.tech/ngspice'
                self.assertEqual((installed/library.DIRECT).read_bytes(), expected)
                self.assertEqual((installed/library.GUARDED).read_bytes(), (SHIPPED/library.GUARDED).read_bytes())
        self.assertNotEqual(projected, source)

    def test_validate_installed_libraries_by_release(self):
        scratch = self.scratch()
        versions = ('4.5', '6.0')
        libraries = (library.DIRECT, 'zpdk45_mc.lib', 'zpdk45_passive.lib')
        for version in versions:
            source = scratch/version
            for name in ('devices', 'models', 'tech'):
                shutil.copytree(ROOT/name, source/name, ignore=shutil.ignore_patterns('__pycache__'))
            marker = source/'tech/kit.json'
            config = release.read(marker)
            config.update(version=version, selectable_versions=list(versions))
            marker.write_text(json.dumps(config))
            kit = source/'build/pdk'
            pdk.install_inputs(kit, projection=release.Projection(source/'tech'))
            schematic.install(kit, source)

        for version, other in (versions, versions[::-1]):
            source = scratch/version
            kit = source/'build/pdk'
            verified = source/'build/verified'
            with self.subTest(version=version):
                self.assertTrue(installed.validate_kit(source, source/'build/validation', copy_to=verified))
                for name in libraries:
                    with self.subTest(library=name):
                        relative = installed.LIBRARIES/name
                        path = kit/relative
                        original = path.read_bytes()
                        self.assertEqual((verified/relative).read_bytes(), original)
                        if version == versions[0]:
                            self.assertEqual(original, (SHIPPED/name).read_bytes())
                        alternate = (scratch/other/'build/pdk'/relative).read_bytes()
                        self.assertNotEqual(alternate, original)
                        path.write_bytes(alternate)
                        try:
                            diagnosis = f'Installed kit file differs from source: build/pdk/{relative.as_posix()}'
                            with self.assertRaisesRegex(AssertionError, re.escape(diagnosis) + '$'):
                                installed.validate_kit(source, source/'build'/name)
                        finally:
                            path.write_bytes(original)
