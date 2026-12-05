# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Manually qualify candidate cells after make pdk."""
import argparse
from pathlib import Path

from env.python_requirement import require_python
require_python()

from generators.digital.library import LibraryError
from generators.digital.stdcells.candidate_topology import CANDIDATES
from .delay import study
from .qualify import qualify
from .scan import measure_scan
from .scan_counter import demonstrate_scan

# A main guard would make the registered-check detector flag this opt-in entry point.
parser = argparse.ArgumentParser(description=__doc__)
mode = parser.add_mutually_exclusive_group()
mode.add_argument('--delay-study', action='store_true')
mode.add_argument('--scan-timing', action='store_true')
mode.add_argument('--scan-counter', type=Path, metavar='BUILD_DIR')
mode.add_argument('--sram-clock-pilot', type=float, metavar='WIRE_FF')
mode.add_argument('--sram-clock-physical', action='store_true')
mode.add_argument('--sram-clock-grid', type=float, metavar='WIRE_FF')
mode.add_argument('--sram-clock-electrical', type=float, metavar='WIRE_FF')
mode.add_argument('--qualify-sram-clock', type=float, metavar='WIRE_FF',
                  help='qualify the project-confirmed SRAM clock envelope from native pieces')
mode.add_argument('--cell', choices=CANDIDATES)
args = parser.parse_args()
if args.delay_study:
    study()
elif args.scan_timing:
    measure_scan()
elif args.sram_clock_pilot is not None:
    from checks.liberty.sram_clock_sta import baseline as clock_baseline
    from .sram_clock import pilot as clock_pilot

    work = Path('build/clock-driver')
    clock_baseline(work/'baseline', args.sram_clock_pilot)
    clock_pilot(work/'pilot', args.sram_clock_pilot)
elif args.sram_clock_physical:
    from .sram_clock_physical import physical as clock_physical

    clock_physical(Path('build/clock-driver/physical'))
elif args.sram_clock_grid is not None:
    from checks.liberty.sram_clock_grid import collect as clock_grid

    clock_grid(Path('build/clock-driver/grid'), args.sram_clock_grid)
elif args.sram_clock_electrical is not None:
    from checks.liberty.sram_clock_electrical import driven_sram

    driven_sram(Path('build/clock-driver/electrical'), args.sram_clock_electrical)
elif args.qualify_sram_clock is not None:
    from checks.liberty.sram_clock_qualification import qualify_clock

    qualify_clock(Path('build/clock-driver'), args.qualify_sram_clock)
elif args.scan_counter is not None:
    try:
        demonstrate_scan(args.scan_counter)
    except LibraryError as exc:
        parser.exit(2, str(exc)+'\n')
else:
    for name in (args.cell,) if args.cell else CANDIDATES:
        qualify(name)
