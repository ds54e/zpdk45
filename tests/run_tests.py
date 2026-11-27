#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run independent unittest methods in at most four pure-Python processes.

Full mode discovers every test and retains all original assertions and samples.
Fast mode omits only the explicit exhaustive sweeps below; shared range tests
retain every corner and three seeded points per categorical option.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import io
import json
import os
import time
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
EXTRA_TESTS = ROOT/'dev/tests'
EXTRA_JOBS = EXTRA_TESTS.parent/'jobs'
sys.path[:0] = [str(ROOT/'tests'), str(ROOT)]
from checks.common import job_budget
from generators.klayout.release import includes, kit_version
FULL_ONLY = {
    'test_stdcell_spacing.SpacingTests.test_lower_band_spacing_and_enclosures_over_template_range',
    'test_stdcell_spacing.SpacingTests.test_c0_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c1_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c2_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c3_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c4_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c5_spacing_template_sweep',
    'test_stdcell_spacing.SpacingTests.test_c6_spacing_template_sweep',
    'test_stdcells.StdCells.test_template_full_range',
    'test_stdcells.C1Cells.test_c1_full_template_envelope',
    'test_stdcells.C2Cells.test_c2_full_template_envelope',
    'test_stdcells.C3Cells.test_c3_full_template_envelope',
    'test_stdcells.C4Cells.test_c4_full_template_envelope',
    'test_stdcells.C5Cells.test_c5_full_template_envelope',
    'test_stdcells.C6Cells.test_c6_full_template_envelope',
    'test_cell_lef.CellLef.test_full_template_envelope',
    'test_stdcell_gds.StdcellGDS.test_ranges_and_fail_closed',
    'test_stdcell_gds.C6StdcellGDS.test_c6_geometry_over_template_envelope',

    'test_pcell_tapvia.TapViaGeometryTest.test_regular_interior_grid',
    'test_pcell_tapvia.TapViaGeometryTest.test_exhaustive_finite_via_domain',
    'test_pcell_tapvia.TapViaGeometryTest.test_every_tap_dimension_on_each_axis',
}
SHARDED = {'test_pcell_mos.MOSLayoutTests.test_drawn_m_range_and_dummies'}


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def plan(mode):
    ids = [t.id() for t in flatten(unittest.defaultTestLoader.discover(str(ROOT/'tests')))]
    selected = kit_version()
    ids = [name for name in ids if includes('tests/'+name.split('.')[0]+'.py', selected)]
    if EXTRA_TESTS.is_dir():
        extra = unittest.TestLoader().discover(str(EXTRA_TESTS))
        ids.extend(t.id() for t in flatten(extra))
    missing = (FULL_ONLY | SHARDED) - set(ids)
    if missing:
        raise ValueError('Test partition refers to missing tests: '+str(sorted(missing)))
    return [(identity, index, 4 if identity in SHARDED else 1)
            for identity in ids if mode == 'full' or identity not in FULL_ONLY
            for index in range(4 if identity in SHARDED else 1)]


def execute(job, mode):
    identity, index, count = job
    os.environ.update(ZPDK45_TEST_MODE=mode, ZPDK45_TEST_SHARD=str(index), ZPDK45_TEST_SHARDS=str(count))
    output = io.StringIO()
    start = time.monotonic()
    result = unittest.TextTestRunner(stream=output).run(unittest.defaultTestLoader.loadTestsFromName(identity))
    return dict(test=identity, shard=index, status='pass' if result.wasSuccessful() else 'fail',
                wall_seconds=round(time.monotonic()-start,3), output=output.getvalue())


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=('fast','full'), required=True)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    processes = min(4, job_budget())
    start = time.monotonic()
    scratch = ROOT/'build/tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    os.environ['TMPDIR'] = str(scratch)
    tempfile.tempdir = str(scratch)
    jobs = plan(args.mode)
    rows = []
    with ProcessPoolExecutor(max_workers=processes) as pool:
        futures = [pool.submit(execute, job, args.mode) for job in jobs]
        for future in as_completed(futures):
            row = future.result(); rows.append(row)
            print(f"{row['status']}: {row['test']} [{row['shard']}] {row['wall_seconds']:.3f}s", flush=True)
            if row['status'] != 'pass': print(row['output'], flush=True)
    seconds = time.monotonic()-start
    passed = all(r['status']=='pass' for r in rows)
    if args.mode=='fast' and seconds>300:
        print('Fast suite exceeded 300 seconds', flush=True)
    out = args.out or ROOT/f'build/tests-{args.mode}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(dict(name='full-tests' if args.mode=='full' else 'fast-tests',
        status='pass' if passed else 'fail', wall_seconds=round(seconds,3), tool_versions={'python':sys.version.split()[0]},
        counts={'tests':len({r['test'] for r in rows}), 'processes':processes, 'failed_jobs':sum(r['status']!='pass' for r in rows)},
        tests=rows), indent=2)+'\n')
    print(f"{args.mode}: {'pass' if passed else 'fail'}; {seconds:.3f} seconds", flush=True)
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(run())
