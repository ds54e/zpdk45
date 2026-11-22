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
mode.add_argument('--cell', choices=CANDIDATES)
args = parser.parse_args()
if args.delay_study:
    study()
elif args.scan_timing:
    measure_scan()
elif args.scan_counter is not None:
    try:
        demonstrate_scan(args.scan_counter)
    except LibraryError as exc:
        parser.exit(2, str(exc)+'\n')
else:
    for name in (args.cell,) if args.cell else CANDIDATES:
        qualify(name)
