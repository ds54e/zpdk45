# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read thin-only kit inputs with the same MOS modules used in its PCell library."""
from pathlib import Path

# Resolve the relative imports of the pinned contracts and geometry readers
# against the same threshold implementation the installer selects.
__path__.append(str(Path(__file__).resolve().parents[2] / "pcells"))
