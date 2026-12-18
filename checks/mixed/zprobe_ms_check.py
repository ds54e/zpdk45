# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Old import path of the mixed-signal coupling audit; the code is in generators/zprobe/ms_check.py."""
import sys
from generators.zprobe import ms_check as _impl
sys.modules[__name__] = _impl  # The same module object: a patch through either path reaches the code.
