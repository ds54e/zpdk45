# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exact symmetric permutation for the wide whole-layout reference process."""
from contextlib import contextmanager
from unittest.mock import patch

from generators.pex import field_solver
from generators.pex.complete_order import separator_factorizer, separator_order


@contextmanager
def reference_order(mesh):
    with patch.object(field_solver, 'splu', separator_factorizer(mesh)):
        yield
