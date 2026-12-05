# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the opt-in scan-insertion prototype."""
from env.python_requirement import require_python
require_python()

from .qualify import main

main()
