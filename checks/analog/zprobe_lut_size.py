# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Old import path of the gm/Id table audit and sizing card; the code is in generators/zprobe/lut_size.py."""
import sys
from generators.zprobe import lut_size as _impl
sys.modules[__name__] = _impl  # The same module object: a patch through either path reaches the code.
