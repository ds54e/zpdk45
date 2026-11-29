# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that each public IO symbol calls a literal guarded subcircuit."""
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
IO_LIBRARY = 'zpdk45_thkox.lib'
WRAPPERS = {'nfet_thkox': 'nfet_thkox_x', 'pfet_thkox': 'pfet_thkox_x'}
PARAMETERS = ['w', 'l', 'nf', 'm']


@unittest.skipUnless(kit_version() >= (1, 2), 'guarded IO wrappers require kit 1.2')
class GuardedWrapperNamesTests(unittest.TestCase):
    def setUp(self):
        from generators.symbols import generate

        self.symbols = generate
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.work / 'source'
        for directory in ('devices', 'tech', 'models/lib'):
            shutil.copytree(ROOT / directory, self.root / directory)
        self.library = self.root / 'models/lib' / IO_LIBRARY
        self.original = self.library.read_bytes()

    def replace_once(self, text, old, new):
        self.assertEqual(text.count(old), 1, old)
        return text.replace(old, new, 1)

    def check_interfaces_and_outputs(self, stage):
        libraries = self.symbols.discover(self.root)
        core = (self.root / 'models/lib/zpdk45.lib').read_bytes()
        for name in (b'nfet_core', b'pfet_core'):
            self.assertIn(b'\n.model ' + name + b'.1 ', core)
        self.assertEqual(libraries['zpdk45.lib']['tt']['models'], {'nfet_core', 'pfet_core'})

        self.assertEqual(set(libraries[IO_LIBRARY]), {'tt'})
        info = libraries[IO_LIBRARY]['tt']
        self.assertEqual(info['models'], set())
        self.assertCountEqual(info['devices'], WRAPPERS)
        self.assertEqual(info['subckts'], {
            wrapper: {'pins': ['d', 'g', 's', 'b'], 'parameters': PARAMETERS}
            for wrapper in WRAPPERS.values()
        })

        dest = self.symbols.generate(self.work / stage, self.root)
        for device, wrapper in WRAPPERS.items():
            text = (dest / f'{device}.sym').read_text()
            fmt, = re.findall(r'^format="([^"]+)"$', text, re.M)
            tokens = fmt.split()
            self.assertEqual(tokens[:3], ['@name', '@pinlist', wrapper])
            assignments = [token.partition('=') for token in tokens[3:]]
            self.assertTrue(all(separator and value for _, separator, value in assignments))
            self.assertCountEqual([name for name, _, _ in assignments], PARAMETERS)
        self.assertTrue((dest / 'model_selector_zpdk45_thkox_tt.sym').is_file())
        return {path.name: path.read_bytes() for path in dest.iterdir()}

    def check_suffix_refusal(self, device):
        wrapper = WRAPPERS[device].encode('ascii')
        shipped = self.check_interfaces_and_outputs('shipped')
        bare = self.replace_once(self.original, b'\n.ends ' + wrapper + b'\n', b'\n.ends\n')
        self.library.write_bytes(bare)
        self.assertEqual(self.check_interfaces_and_outputs('bare-end'), shipped)

        opening = b'\n.subckt ' + wrapper
        self.library.write_bytes(self.replace_once(bare, opening + b' ', opening + b'.1 '))
        token = (wrapper + b'.1').decode('ascii')
        diagnostic = re.escape(f'invalid subckt name: {token!r}')
        out = self.work / 'refused'
        with self.subTest(entry='discover'):
            with self.assertRaisesRegex(ValueError, diagnostic):
                self.symbols.discover(self.root)
        with self.subTest(entry='generate'):
            with self.assertRaisesRegex(ValueError, diagnostic):
                self.symbols.generate(out, self.root)
        with self.subTest(output='refused'):
            self.assertFalse(out.exists())

        shutil.copyfile(ROOT / 'models/lib' / IO_LIBRARY, self.library)
        self.assertEqual(self.check_interfaces_and_outputs('restored'), shipped)

    def test_nmos_wrapper_rejects_model_bin_suffix(self):
        self.check_suffix_refusal('nfet_thkox')

    def test_pmos_wrapper_rejects_model_bin_suffix(self):
        self.check_suffix_refusal('pfet_thkox')

    def test_public_header_refuses_unsupported_defaults(self):
        header, = (line for line in self.original.splitlines(keepends=True)
                   if line.startswith(b'.subckt nfet_thkox_x '))
        for default in ('\u0661', '1_0', '1u', '{1}', 'NaN', ''):
            with self.subTest(default=default):
                changed = self.replace_once(header, b' nf=1 ', f' nf={default} '.encode())
                self.library.write_bytes(self.replace_once(self.original, header, changed))
                with self.assertRaisesRegex(ValueError, 'invalid subckt parameter default'):
                    self.symbols.discover(self.root)
        changed = header.rstrip(b'\n') + b' NF=1\n'
        self.library.write_bytes(self.replace_once(self.original, header, changed))
        with self.assertRaisesRegex(ValueError, 'duplicate subckt or parameter'):
            self.symbols.discover(self.root)

        with self.subTest(header='repeated params:'):
            changed = self.replace_once(header, b' w=', b' params: params: w=')
            self.library.write_bytes(self.replace_once(self.original, header, changed))
            with self.assertRaisesRegex(ValueError, 'unsupported subckt parameter syntax'):
                self.symbols.discover(self.root)

        self.library.write_bytes(self.original)
        self.symbols.discover(self.root)
