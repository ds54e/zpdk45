# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the release-specific filament disclosure and its geometry contract."""
from functools import partial
from hashlib import sha256
import unittest
from unittest.mock import patch

from generators.inductor.geometry import Segment
from generators.klayout.release import Projection
from models.fit import limits
from tests.release_support import PUBLISHED_LIMITS_SHA256
from tests.test_limits_projection_six import BASELINE

FILAMENT_FUNCTION = '`filament_inductance_h()`'


def render_release(release):
    with patch.object(limits, 'Projection', partial(Projection, selected=release)):
        return limits.render()


class FilamentLimitsTests(unittest.TestCase):
    def test_release_60_page_discloses_the_kernel_contract(self):
        page = render_release((6, 0))
        self.assertEqual((limits.ROOT / 'docs/limits.md').read_bytes(), page.encode('utf-8'))
        paragraph = next((p for p in page.split('\n\n') if FILAMENT_FUNCTION in p), '')
        prose = ' '.join(paragraph.split())
        for phrase in ('`generators/inductor/filaments.py`', 'internal DC numerical kernel',
                       'Callers must supply validated Manhattan (axis-aligned) segments',
                       'positive length, width, and thickness', '`Segment`', '`generators/inductor/geometry.py`'):
            self.assertIn(phrase, prose)

    def test_earlier_pages_match_frozen_digests_and_omit_the_disclosure(self):
        # The published digest table predates the frozen 5.5 projection.
        digests = {**PUBLISHED_LIMITS_SHA256, (5, 5): BASELINE[5, 5]}
        for release, digest in digests.items():
            with self.subTest(release=release):
                page = render_release(release)
                self.assertEqual(sha256(page.encode('utf-8')).hexdigest(), digest)
                self.assertNotIn(FILAMENT_FUNCTION, page)

    def test_segment_rejects_invalid_geometry(self):
        for end, width, thickness in (
            ((1e-6, 1e-6), 1e-7, 1e-7),  # Diagonal.
            ((0, 0), 1e-7, 1e-7),  # Zero length.
            ((1e-6, 0), 0, 1e-7),
            ((1e-6, 0), -1e-7, 1e-7),
            ((1e-6, 0), 1e-7, 0),
            ((1e-6, 0), 1e-7, -1e-7),
        ):
            with self.subTest(end=end, width=width, thickness=thickness), self.assertRaises(ValueError):
                Segment((0, 0), end, z_m=0, width_m=width, thickness_m=thickness)
