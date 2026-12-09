# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the clock-driver handoff with generated views and deliberately broken bindings."""

from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.liberty.sram_clock_grid import candidate_grid
from checks.liberty.sram_clock_views import render_view
from generators.digital.liberty.config import CORNERS
from generators.digital.library import LIBERTY_PATH
from generators.digital.rcx.routed import digest, json_text
from generators.digital.stdcells.gds import encode
from generators.digital.stdcells.generate import build, cdl
from generators.digital.stdcells.lef import generate as lef
from tests.test_sram_clock_load import clock_piece
from tools import clkbuf_handoff as handoff


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write_json(path, value):
    write(path, json_text(value).encode('utf-8'))


class ClkbufHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cell = build('CLKBUF_X4')
        cls.physical = {'gds': encode(cell), 'lef': lef((cell,)).encode(), 'cdl': cdl(cell).encode()}
        cls.base_liberties, cls.timing = {}, {}
        grid = candidate_grid(26.0)
        for corner, (_, _, tag) in CORNERS.items():
            piece = clock_piece(corner, grid)
            for mode in ('min', 'max'):
                cls.base_liberties[f'zpdk45_std__{tag}__{mode}.lib'] = f'base {tag} {mode}\n'.encode()
                cls.timing[f'zpdk45_clock_driver__{tag}__{mode}.lib'] = render_view(piece, mode).encode('ascii')

    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.pdk = self.root / 'build/pdk'
        self.source = self.root / 'work'
        self.out = self.root / 'sealed'
        self.view = f'zpdk45_clock_driver__{CORNERS["ss"][2]}__max.lib'
        self.timing_path = Path('liberty') / self.view
        self.physical_paths = {kind: Path('physical/pdk') / LIBERTY_PATH.parent / kind / f'CLKBUF_X4.{kind}'
                               for kind in self.physical}
        for name, data in self.base_liberties.items():
            write(self.pdk / LIBERTY_PATH / name, data)
        write(self.pdk / 'technology.txt', b'base technology\n')
        for kind, path in self.physical_paths.items():
            write(self.source / path, self.physical[kind])
        for name, data in self.timing.items():
            write(self.source / 'liberty' / name, data)
        self.physical_result = dict(master='CLKBUF_X4', tapped_drc='pass', lvs='match', junction_geometry='match',
                                    truth_table='pass', netlist_sha256=sha256(self.physical['cdl']).hexdigest())
        write_json(self.source / 'physical/result.json', self.physical_result)
        write_json(self.source / 'electrical/result.json', {'master': 'CLKBUF_X4'})
        write_json(self.source / 'grid/summary.json', {'master': 'CLKBUF_X4'})
        write(self.source / 'grid/scratch.log', b'unsealed simulation output\n')
        self.qualification = dict(
            master='CLKBUF_X4', wire_ff=4,
            observations=[dict(corner=corner, design={'violations': []}) for corner in CORNERS],
            evidence_sha256={name: digest(self.source / name)
                             for name in ('physical/result.json', 'electrical/result.json', 'grid/summary.json')},
            base_liberty_sha256={name: sha256(data).hexdigest() for name, data in self.base_liberties.items()},
            candidates={name: sha256(data).hexdigest() for name, data in self.timing.items()},
        )
        write_json(self.source / 'qualification.json', self.qualification)

    def export(self, **kwargs):
        return handoff.export_handoff(self.source, self.out, self.pdk, **kwargs)

    def verify(self, **kwargs):
        return handoff.verify_handoff(self.out, self.pdk, **kwargs)

    def test_exact_inventory_manifest_and_cli(self):
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(handoff.main(['export', '--source', str(self.source), '--out', str(self.out),
                                           '--pdk', str(self.pdk)]), 0)
            self.assertEqual(handoff.main(['verify', '--handoff-dir', str(self.out), '--pdk', str(self.pdk)]), 0)
        manifest = self.verify()
        files = {path.relative_to(self.out).as_posix() for path in self.out.rglob('*') if path.is_file()}
        expected = {'qualification.json', 'physical/result.json', *(p.as_posix() for p in self.physical_paths.values()),
                    *(f'liberty/{name}' for name in self.timing)}
        self.assertEqual(files, expected | {'handoff-manifest.json'})
        self.assertEqual(len(files), 12)
        base = {path.relative_to(self.pdk).as_posix(): digest(path)
                for path in self.pdk.rglob('*') if path.is_file()}
        self.assertEqual(manifest, dict(
            schema_version=1, master='CLKBUF_X4', wire_ff=4, driver_rating_ff=32,
            pdk_sha256=sha256(json_text(base).encode()).hexdigest(),
            qualification_sha256=digest(self.source / 'qualification.json'),
            physical_result_sha256=digest(self.source / 'physical/result.json'),
            netlist_sha256=sha256(self.physical['cdl']).hexdigest(),
            timing_views_sha256=self.qualification['candidates'],
            files={name: digest(self.source / name) for name in expected},
        ))
        self.assertEqual((self.out / handoff.MANIFEST).read_bytes(), json_text(manifest).encode())
        for line in stdout.getvalue().splitlines():
            self.assertIn('12 files', line)
            self.assertIn(manifest['qualification_sha256'], line)
            self.assertIn(digest(self.out / handoff.MANIFEST), line)

    def test_missing_slow_max_view_in_export_and_verify(self):
        self.export()
        (self.source / self.timing_path).unlink()
        (self.out / self.timing_path).unlink()
        with self.assertRaisesRegex(ValueError, self.view):
            handoff.export_handoff(self.source, self.root / 'second', self.pdk)
        with self.assertRaisesRegex(ValueError, self.view):
            self.verify()
