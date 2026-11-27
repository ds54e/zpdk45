# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Installed kits require their own LVS and corner inputs."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest

from generators.klayout import lvs, pdk
from generators.symbols import schematic
from models.corner.loader import CARD_SHA256, verify_base


class InstalledInputTests(unittest.TestCase):
    def test_lvs_requires_installed_inputs(self):
        with tempfile.TemporaryDirectory() as scratch:
            kit = Path(scratch)/'pdk'
            lvs.generate(kit)
            pdk.install_inputs(kit)
            tech = kit/'tech'
            self.assertEqual(lvs.fingerprint(lvs.load_tech(tech)),
                             lvs.fingerprint(lvs.load_tech()))

            for missing in (('devices/hvt',), ('tech/hvt.json',),
                            ('devices/hvt', 'tech/hvt.json'), ('devices',),
                            ('devices/res_poly.json',)):
                with self.subTest(missing=missing), ExitStack() as restore:
                    for index, name in enumerate(missing):
                        original = kit/name
                        saved = Path(scratch)/f'removed-{index}'
                        original.rename(saved)
                        restore.callback(saved.rename, original)
                    with self.assertRaises(FileNotFoundError) as refusal:
                        lvs.load_tech(tech)
                    self.assertEqual(Path(refusal.exception.filename), kit/missing[0])

    def test_corner_requires_installed_base_card(self):
        with tempfile.TemporaryDirectory() as scratch:
            kit = Path(scratch)/'pdk'
            schematic.install(kit)
            directory = kit/'libs.tech/ngspice'
            card = directory/'zpdk45.lib'
            libraries = [directory/name for name in ('zpdk45_corner.lib', 'zpdk45_mc.lib')]
            for library in libraries:
                self.assertEqual(verify_base(library), CARD_SHA256)

            card.unlink()
            for library in libraries:
                for working_directory in (None, lvs.ROOT/'models/lib'):
                    with self.subTest(library=library.name, working_directory=working_directory):
                        with self.assertRaises(FileNotFoundError) as refusal:
                            verify_base(library, working_directory)
                        self.assertEqual(Path(refusal.exception.filename), card)
