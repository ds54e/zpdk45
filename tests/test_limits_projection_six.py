# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check release 6.0 limits and the registry against each projected page."""
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from generators.klayout.pdk import RELEASE_60_CAPABILITIES, selected_capabilities
from generators.klayout.release import Projection, read
from models.fit import limits
from tools import zpdk45_cli

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = Path('models/capabilities.json')
PAGE = Path('docs/limits.md')
# Pin the released limits and the projections made with the sealed 5.5 receipts.
BASELINE = {
    (4, 5): '6e069a016ed967a64dce82ed94eaabf503ac515b25c8de72306c51137ddaa88a',
    (5, 0): '2908d7f4cafbe478bd6d1400a69cbe2f4ae15cbd5991e2d3072286a3f13c46e5',
    (5, 5): '5e77a033828210eaa55aab69c726dea9bc4608dbcb484a3103da221f6e8e1419',
}
SIX_BASELINE = '9b10a09c0be2f6bb14beb1d7d7a4d12312512561664c44840967e3735970c2e4'
FORBIDDEN = re.compile(
    r'\bsilicon[-‐‑–\s]+proven\b|\b(?:yield|reliability|lifetime|PLL)\b'
    r'|\b1\s+KiB\b|\bissue\s+#|\bpost[-‐‑–\s]+layout\s+extraction\b', re.IGNORECASE
)


class ReleaseSixProjectionTests(unittest.TestCase):
    def setUp(self):
        self.overlay = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.overlay / PAGE.parent).mkdir()
        (self.overlay / REGISTRY.parent).mkdir()

    def project(self, selected):
        (self.overlay / REGISTRY).write_bytes(selected_capabilities(ROOT, selected=selected))
        with patch.object(limits, 'Projection', side_effect=lambda d: Projection(d, selected=selected)):
            return limits.render()

    def check_capabilities(self, page):
        (self.overlay / PAGE).write_text(page, encoding='utf-8')
        with patch.object(zpdk45_cli, 'ROOT', self.overlay), redirect_stdout(StringIO()) as output:
            result = zpdk45_cli.main(['capabilities', '--check'])
        self.assertEqual(result, 0, output.getvalue())

    def test_earlier_projections_match_baseline_and_validate_links(self):
        for selected, digest in BASELINE.items():
            with self.subTest(selected=selected), patch.object(limits, 'v60_lines') as six:
                page = self.project(selected)
                six.assert_not_called()
                self.assertEqual(sha256(page.encode('utf-8')).hexdigest(), digest)
                self.check_capabilities(page)

    def test_release_six_disclosures_and_capability_links(self):
        page = self.project((6, 0))
        earlier, marker, scope = page.partition('\n---\n\n**Release 6.0 scope**\n')
        self.assertTrue(marker)
        self.assertEqual(sha256(earlier.encode('utf-8')).hexdigest(), SIX_BASELINE)
        prose = ' '.join(scope.split())
        disclosures = (
            'The kit installs six commands in `bin/zprobe` — `match-audit`, `sta-audit`, `lut-size`,'
            ' `ms-check`, `view-audit` and `pex-audit`'
            '|All six run without importing `checks.*`, including `checks.evidence_schema`'
            '|Stage 1 tests exercise all six probes on synthetic inputs for a foreign PDK dialect'
            '|The `view-audit` fixtures use the supply names `VPWR`, `VGND`, `VPB` and `VNB`'
            '|The `ota` and `sar` replays refuse unsupported foreign models'
            '|Porting to a real third-party PDK remains unverified',
            '`METALn.5-.9`|short consecutive jogs that narrow below the wide-metal width threshold'
            '|notches in the same polygon, both tracked for Release 7.0',
            'Stage 2 qualification passed with zero stage failures across 707 corpus layouts, 5,527 complete sections,'
            ' 20,879 groupings and 12,202 preservation checks|The dense layout used fallback extraction',
            'Native SPEF|OpenRCX runs only as a comparison|legacy 2D section-slicer|tools/field_rc.py|generators/pex/'
            '|loss of mutual capacitance|constant `C_total`|floating-shield reduction|C_c == 0|orthogonal crossings'
            '|DIAGMODEL ON|90°-rotation anisotropy|single node|ships no 3D field-solver baseline|`PASS` requires a baseline'
            ' from a 3D field solver|A clean synthetic run returns `UNSUPPORTED`|A detected native fault or failed control returns `FAIL`',
            'ota5t_postpex.py|closed-loop repair|fixed lumped RC parasitics|Pelgrom mismatch'
            '|GDS re-extraction loop is planned for release 7.0|white thermal noise|operating bias|ntnoi',
            '64×32|2,048 bits (256 B)|2 × 4|32×8|placement only|Layout-versus-schematic is pending'
            '|The `256×32` macro is planned for release 8.0|v45_sram_kib|RC-sensitivity baseline data only',
            'HVT|LVF) tables are absent|arc 0 of `BUF_X8_HVT` and `INV_X1_HVT` at three slew/load points'
            '|only at the typical (TT) corner|1.00 V and 27 °C|one HVT-native formula|B1–B3|remain quarantined'
            '|sar_write_closed_loop.py|ideal and behavioral elements|ideal_element_count|zero in release 8.0',
        )
        for disclosure in disclosures:
            for phrase in disclosure.split('|'):
                self.assertIn(phrase, prose)
        self.assertNotRegex(scope, FORBIDDEN)
        self.assertNotRegex((ROOT / REGISTRY).read_text(encoding='utf-8'), FORBIDDEN)
        capabilities = read(self.overlay / REGISTRY)['capabilities']['v60']
        self.assertEqual(capabilities, RELEASE_60_CAPABILITIES)
        self.assertEqual(capabilities['portable_probes_and_pex']['status'], 'installed')
        self.check_capabilities(page)

    def test_forbidden_phrase_negative_controls(self):
        for phrase in ('Silicon-proven', '64×32 (1 KiB)', 'fracn.v is a PLL', 'issue #' + str(12),
                       'yield', 'reliability', 'lifetime', 'Post-Layout extraction'):
            with self.subTest(phrase=phrase):
                self.assertRegex(phrase, FORBIDDEN)
