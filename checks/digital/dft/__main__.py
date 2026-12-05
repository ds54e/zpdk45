# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the opt-in three-corner scan and fault check."""
from env.python_requirement import require_python
require_python()

from .fault_check import main

main()
