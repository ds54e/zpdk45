# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Both registered high-threshold checks reject defective installed views."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from checks import common
from checks.models.hvt import nominal
from checks.schematic import check as schematic_check
from generators.klayout import pdk, release
from generators.symbols import schematic

ROOT = Path(__file__).resolve().parents[1]
LIBRARIES = Path('libs.tech/ngspice')
DIRECT = LIBRARIES/'zpdk45_hvt.lib'
GUARDED = LIBRARIES/'zpdk45_hvt_x.lib'
SYMBOL = Path('libs.tech/xschem/zpdk45/nfet_hvt.sym')
BENCH = LIBRARIES/'testbench/zpdk45/nfet_core__tt__minimum__id_vgs_linear.sch'


class InstalledHvtChecks(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ('tech', 'devices', 'models/lib', 'models/passive', 'models/targets'):
            shutil.copytree(ROOT/name, self.root/name)
        if release.includes('models/lib/zpdk45_thkox.lib'):
            relative = schematic.thkox_library_source(ROOT).relative_to(ROOT)
            target = self.root/relative
            if not target.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT/relative, target)
        self.build = self.root/'build'
        self.kit = self.build/'pdk'
        pdk.install_inputs(self.kit, release.Projection(self.root/'tech'))
        schematic.install(self.kit, self.root)
        tools = self.root/'tools/bin'
        tools.mkdir(parents=True)
        for name in ('xschem', 'ngspice'):
            (tools/name).touch(mode=0o700)
        self.enterContext(patch.dict('os.environ', TOOLS_PREFIX=str(tools.parent), ZPDK45_JOBS='2'))
        self.enterContext(patch.object(schematic_check, 'ROOT', self.root))
        self.enterContext(patch.object(nominal, 'ROOT', self.root))
        self.enterContext(patch.object(common, 'BUILD', self.build/'checks'))

    def assert_kit_failure(self, diagnostic):
        out = self.build/'result.json'
        for name, entry, preflight, downstream in (
            ('schematic', schematic_check.main,
             patch.object(schematic_check.Native, 'preflight', return_value={}),
             patch.object(schematic_check, 'run', side_effect=RuntimeError('unexpected netlist check'))),
            ('models/hvt/nominal', lambda: nominal.main('models/hvt/nominal', nominal.run),
             patch.object(nominal.LibrarySimulator, 'version'),
             patch.object(nominal, 'load_contracts', side_effect=RuntimeError('unexpected model check'))),
        ):
            with self.subTest(check=name), preflight, downstream as model_check, redirect_stdout(io.StringIO()):
                with patch('sys.argv', [name, '--out', str(out)]):
                    code = entry()
                result = json.loads(out.read_text())
                self.assertEqual((code, result['name'], result['status']), (1, name, 'fail'))
                self.assertIn(diagnostic, result['error'])
                model_check.assert_not_called()

    def test_missing_kit(self):
        self.kit.rename(self.root/'removed-kit')
        self.assert_kit_failure('Missing installed kit at build/pdk')

    def test_missing_guarded_library(self):
        (self.kit/GUARDED).unlink()
        self.assert_kit_failure(f'Missing installed kit file: build/pdk/{GUARDED}')

    def test_missing_high_threshold_symbol(self):
        (self.kit/SYMBOL).unlink()
        self.assert_kit_failure(f'Missing installed kit file: build/pdk/{SYMBOL}')

    def assert_changed_byte_fails(self, relative):
        path = self.kit/relative
        data = path.read_bytes()
        path.write_bytes(data[:1] + bytes([data[1] ^ 1]) + data[2:])
        self.assert_kit_failure(f'Installed kit file differs from source: build/pdk/{relative}')

    def test_changed_library_byte(self):
        self.assert_changed_byte_fails(GUARDED)

    def test_changed_symbol_byte(self):
        self.assert_changed_byte_fails(SYMBOL)

    def test_missing_bench(self):
        (self.kit/BENCH).unlink()
        self.assert_kit_failure(f'Missing installed kit file: build/pdk/{BENCH}')

    def test_changed_bench_byte(self):
        self.assert_changed_byte_fails(BENCH)

    def test_library_symlink_outside_kit(self):
        path = self.kit/DIRECT
        path.unlink()
        path.symlink_to(self.root/'models/lib'/DIRECT.name)
        self.assert_kit_failure(f'Installed kit file resolves outside kit: build/pdk/{DIRECT}')

    def test_library_directory_symlink_outside_kit(self):
        path = self.kit/LIBRARIES
        external = self.root/'external-libraries'
        path.rename(external)
        path.symlink_to(external, target_is_directory=True)
        self.assert_kit_failure('Installed kit file resolves outside kit: build/pdk/' + str(LIBRARIES))

    def test_library_missing_from_source_and_kit(self):
        for relative in (DIRECT, LIBRARIES/'zpdk45_corner.lib'):
            with self.subTest(library=relative):
                source = self.root/'models/lib'/relative.name
                installed = self.kit/relative
                data = source.read_bytes()
                source.unlink()
                installed.unlink()
                try:
                    self.assert_kit_failure(f'Missing installed kit file: build/pdk/{relative}')
                finally:
                    source.write_bytes(data)
                    installed.write_bytes(data)

    def test_cannot_inspect_installed_library(self):
        # Inject the directory search error even when the tests run as root.
        blocked = self.kit.resolve()/DIRECT
        stat = Path.stat

        def deny_search(path, *args, **kwargs):
            if path == blocked:
                raise PermissionError('search permission denied')
            return stat(path, *args, **kwargs)

        with patch.object(Path, 'stat', deny_search):
            self.assert_kit_failure(f'Cannot read installed kit file: build/pdk/{DIRECT}')
