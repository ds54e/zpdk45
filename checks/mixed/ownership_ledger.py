# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Old import path of the parasitic ownership ledger; the code is in generators/zprobe/_ms_ledger.py."""
import sys
from generators.zprobe import _ms_ledger as _impl
sys.modules[__name__] = _impl  # The same module object: a patch through either path reaches the code.
