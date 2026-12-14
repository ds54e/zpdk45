# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Old import path of the receipt and case rules; the code is in generators/zprobe/schema.py."""
import sys

from generators.zprobe import schema as _impl

# Hand out the same module object, so patching a name through either path reaches the code.
sys.modules[__name__] = _impl
