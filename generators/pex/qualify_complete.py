# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the complete wire model's qualification stages with the pinned Python."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()
from checks.pex.complete_proof import main


if __name__ == '__main__':
    main()
