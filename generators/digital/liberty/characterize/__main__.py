# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Characterize Liberty pieces, report a plan or assemble complete results."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import job_budget
from ..config import ALL_NAMES, CORNERS, FINAL_CELLS, ROOT
from . import history, views
from .config import CELL_SETS, COMPLETE_SELECTION_GRIDS, GRIDS, HISTORY_THRESHOLD_PS
from .pieces import Work


def binary():
    return Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()/'bin/ngspice'


def check_simulator(path):
    try:
        version = subprocess.check_output([str(path), '--version'], timeout=900).decode()
        if not re.search(r'\bngspice-44\.2(?![\w.])', version):
            raise ValueError('Wrong simulator version')
    except (OSError, subprocess.SubprocessError, ValueError):
        raise OSError('Liberty simulator version probe could not run with pinned ngspice 44.2') from None


def main(argv=None):
    require_python()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT/'build/liberty-regeneration')
    parser.add_argument('--grid', choices=tuple(GRIDS), default='shipped')
    parser.add_argument('--cell', choices=FINAL_CELLS, action='append')
    parser.add_argument('--corner', choices=CORNERS, action='append')
    parser.add_argument('--view', choices=views.VIEWS, action='append')
    parser.add_argument('--selection', type=Path, help='Use an existing history selection file')
    parser.add_argument('--threshold-ps', type=float)
    parser.add_argument('--cell-set', choices=('final',), help='Named cell set for a final release')
    parser.add_argument('--seconds-per-run', type=float, default=1.0,
                        help='Estimated seconds per native run on one process')
    parser.add_argument('--redo', action='store_true', help='Replace pieces or a selection being created')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--pieces-only', action='store_true')
    modes.add_argument('--assemble-only', action='store_true')
    modes.add_argument('--plan-only', action='store_true',
                       help='Print the run plan without simulation. On the final grid, writes '
                            'selection.json under --out if missing and --selection is omitted.')
    modes.add_argument('--probe-selection', action='store_true', help='Select edges by measured history gaps')
    modes.add_argument('--complete-selection', action='store_true',
                       help='Select all edges with multiple starts without simulation')
    release = parser.add_mutually_exclusive_group()
    release.add_argument('--reproduce-shipped', action='store_true',
                         help='Verify a complete shipped build against the published release, under --out')
    release.add_argument('--publish-shipped', action='store_true',
                         help='Run the full independent checks and write the shipped release')
    release.add_argument('--assemble-release', action='store_true',
                         help='Assemble a final release under --out without running simulations')
    release.add_argument('--check-release', action='store_true',
                         help='Assemble and independently check a final release under --out')
    release.add_argument('--publish-final', action='store_true',
                         help='Assemble, independently check and publish the final release')
    args = parser.parse_args(argv)
    # The Makefile's reproduction command follows the publication on disk.
    if args.publish_shipped and not args.reproduce_shipped:
        from .release import published_final
        if (current := published_final(ROOT/'liberty')) is not None:
            args.publish_shipped = False
            args.publish_final = True
            args.grid = 'final'
            args.view = args.view or current['views']
    final_release = args.assemble_release or args.check_release or args.publish_final
    if args.cell_set and not final_release:
        parser.error('--cell-set requires a final release command')
    if final_release and (args.grid != 'final' or args.cell or args.corner or args.redo
                          or args.pieces_only or args.plan_only or args.probe_selection
                          or args.complete_selection):
        parser.error('A final release assembles the named final cell set at all three corners')
    if not args.out.resolve().is_relative_to(ROOT/'build') or args.out.resolve().is_relative_to(ROOT/'build/pdk'):
        parser.error('Use an output directory under build/ outside the installed kit')
    if not math.isfinite(args.seconds_per_run) or args.seconds_per_run <= 0:
        parser.error('The estimate must be finite and positive')
    names = tuple(dict.fromkeys(args.cell or CELL_SETS[args.grid]))
    if not set(names) <= set(FINAL_CELLS if args.grid == 'final' else ALL_NAMES):
        parser.error(f'Candidate cells require the final grid')
    corners = tuple(dict.fromkeys(args.corner or CORNERS))
    requested = tuple(dict.fromkeys(args.view or ('default',)))
    if args.publish_shipped or args.reproduce_shipped:
        if (args.grid != 'shipped' or names != ALL_NAMES or corners != tuple(CORNERS)
                or requested != ('default',) or args.selection is not None
                or args.pieces_only or args.plan_only or args.probe_selection or args.complete_selection):
            parser.error('A shipped release requires all cells and corners in the shipped default view')
    sim = binary()
    try:
        jobs = job_budget()
        if (args.probe_selection or args.complete_selection) and (args.cell or args.corner or args.selection):
            parser.error('A selection covers the full grid inventory and all corners')
        selection_path = args.out/'selection.json'
        if args.probe_selection:
            check_simulator(sim)
            result = history.probe(selection_path, args.grid, sim, jobs,
                                   threshold=(HISTORY_THRESHOLD_PS if args.threshold_ps is None else args.threshold_ps),
                                   redo=args.redo)
            print(json.dumps(result['thresholds'], indent=2))
            return 0
        if args.complete_selection or (args.grid in COMPLETE_SELECTION_GRIDS and args.selection is None):
            if args.threshold_ps is not None:
                parser.error('--threshold-ps requires a probed selection')
            data, sha = history.complete(selection_path, args.grid, redo=args.complete_selection and args.redo)
            if args.complete_selection:
                print(f'{selection_path}: {len(data["selected"])} history group edges (complete)')
                return 0
        elif args.selection is not None:
            data, sha = history.load(args.selection, args.grid, threshold=args.threshold_ps)
        else:
            data, sha = {'selected': []}, None
        work = Work(args.out, args.grid, names, corners, data['selected'], sha)
        if final_release:
            from .release import final_release as build_final_release, release_views
            release_views(requested)
            check = args.check_release or args.publish_final
            # Work.assemble verifies every piece before native publication checks.
            build_final_release(work, requested, check=check,
                                destination=ROOT/'liberty' if args.publish_final else None,
                                simulator=sim, jobs=jobs)
            return 0
        if args.plan_only:
            print(json.dumps(work.plan(args.seconds_per_run, jobs), indent=2))
            return 0
        if not args.assemble_only:
            if not args.redo:
                for corner in corners:
                    for cell in names:
                        if work.path(cell, corner).exists():
                            work.read(cell, corner)
            # An entirely cached batch can be resumed without launching a tool.
            if args.redo or any(not work.path(cell, corner).exists() for cell in names for corner in corners):
                check_simulator(sim)
            for corner in corners:
                for cell in names:
                    work.measure(cell, corner, sim, jobs, redo=args.redo)
        if not args.pieces_only:
            work.assemble(requested)
        if args.reproduce_shipped or args.publish_shipped:
            from .release import checked_release
            checked_release(args.out, args.out/'shipped' if args.reproduce_shipped else ROOT/'liberty',
                            reproduce=args.reproduce_shipped)
    except (OSError, subprocess.SubprocessError) as exc:
        print('Liberty characterization could not run: '+' '.join(str(exc).split()), flush=True)
        return 2
    except ValueError as exc:
        print('Liberty characterization failed: '+' '.join(str(exc).split()), flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
