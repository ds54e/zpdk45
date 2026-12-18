#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Retired command: the wire-capacitance correlation report is no longer shipped here."""
import argparse
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

NOTICE = ('pex_correlation_ladder is retired: nothing was compared, verified or written. '
          'The capacitance models and field solver remain in generators/pex.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=NOTICE)
    parser.parse_known_args(argv)  # Earlier options are accepted and ignored, then refused.
    print(NOTICE, file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
