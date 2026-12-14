# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check kit selection instructions and documented thick-oxide support."""

import hashlib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KIT_INSTRUCTIONS = (
    'docs/guide/ldo.md',
    'checks/digital/routed_rc/README.md',
    'docs/guide/templates/docs/guide/thick-oxide.toml',
    'docs/guide/thick-oxide.md',
)
INSTALLED_README_DIGESTS = {
    'examples/analog/ldo/README.md': 'a26c71983faf04bd412c8883ab570ac8de6edc1318c2b9b667e9c430b17ce49f',
    'generators/pex/layout_rc_USAGE.md': '71e4d93f3fd4597657aaa2a26d99b496b6f20abc719ce9f44a4eea6454b2f864',
}


class KitDocumentationTests(unittest.TestCase):
    def test_instructions_do_not_require_kit_14_specifically(self):
        bare_kit = r'kit 1\.4\b(?!\.\d| or later\b)'
        for path in KIT_INSTRUCTIONS:
            with self.subTest(path=path):
                page = (ROOT / path).read_text(encoding='utf-8')
                prose = ' '.join(page.lower().replace('`', '').split())
                self.assertIn('kit 1.4 or later', prose)
                self.assertNotRegex(
                    prose,
                    rf'\b(?:use|build|select) (?:the )?{bare_kit}|\bwith {bare_kit} selected\b',
                )

    def test_installed_readmes_keep_earlier_kit_bytes(self):
        # Release 5.5 carries these files forward byte for byte.
        for path, digest in INSTALLED_README_DIGESTS.items():
            with self.subTest(path=path):
                self.assertEqual(hashlib.sha256((ROOT / path).read_bytes()).hexdigest(), digest)

    def test_thick_oxide_support_distinguishes_extraction_modes(self):
        readme = ' '.join((ROOT / 'devices/README.md').read_text(encoding='utf-8').split())
        self.assertNotRegex(readme, r'(?i)routed LVS and [^.]*refuse thick-oxide layouts')
        self.assertRegex(
            readme,
            r'routed LVS \(`--routed-netlist`\) and cell [^.]*`zpdk45_pex\.py --cell`'
            r' support isolated, on-grid rectangular thick-oxide units\.',
        )
        self.assertRegex(readme, r'`zpdk45_pex\.py --design`[^.]*refuses thick-oxide devices')
        self.assertIn('[thick-oxide placement guide](../docs/guide/thick-oxide.md)', readme)
