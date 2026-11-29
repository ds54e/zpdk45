# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Post-layout fixture selection and DC offset measurement."""
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from checks.pex import post_layout
from examples.analog.sim.benches import BENCH_SAMPLING


class PostLayoutMeasurementTests(unittest.TestCase):
    def test_runs_both_netlists_for_the_extraction_fixtures(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            for name in ('inv', 'mirror', 'ota5t'):
                for suffix in ('.area-only.spice', '.spice'):
                    (folder/(name+suffix)).write_text(f'* {name}\n')
            with (patch.object(post_layout, 'executable', return_value='ngspice'),
                  patch.object(post_layout, 'guarded_run',
                               return_value=CompletedProcess([], 0, '', '')) as simulate,
                  patch.object(post_layout.waveforms, 'assess',
                               return_value=dict(errors=[], measured={}, failed_checks=[])),
                  patch.object(post_layout.waveforms, 'parse', return_value=[])):
                rows = post_layout.run(folder)

        self.assertEqual([row['bench'] for row in rows],
                         ['inv_dc', 'inv_tran', 'mirror_dc', 'ota5t_op', 'ota5t_ac', 'ota5t_dc'])
        self.assertEqual([call.kwargs['cwd'].name for call in simulate.call_args_list],
                         [f"post-{row['bench']}-{mode}" for row in rows
                          for mode in ('area_only', 'with_edges')])
        self.assertEqual({call.kwargs['timeout'] for call in simulate.call_args_list},
                         {post_layout.POST_LAYOUT_HANG_SECONDS})

    def test_offset_interpolation_and_missing_crossing(self):
        cm=BENCH_SAMPLING['ota_common_mode_v']
        rows=[[0,cm-.02,cm+.1],[1,cm+.02,cm-.3]]
        self.assertAlmostEqual(post_layout.offset(rows),-.01)
        self.assertIsNone(post_layout.offset([[0,cm-.02,cm+.1],[1,cm+.02,cm+.3]]))
