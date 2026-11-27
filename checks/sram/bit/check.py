#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native test of the six-transistor SRAM bit bench."""

from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from checks.common import main
from examples.sram.bit.bench import run, spice_command


if __name__ == "__main__":
    sys.exit(main("sram/bit", lambda work: run(work, spice_command())))
