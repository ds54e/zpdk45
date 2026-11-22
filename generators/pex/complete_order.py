# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Sparse factorization of complete wire sections on their dielectric grid."""
from hashlib import sha256
from pathlib import Path
from types import FunctionType

import numpy as np
from scipy.sparse.linalg import splu

from generators.pex import field_solver, section_store


SOURCE_SHA256 = sha256(Path(__file__).read_bytes()).hexdigest()


def _divide(region, emit):
    height, width = region.shape
    if region.size <= 64:
        emit(region)
    elif width >= height:
        cut = width // 2
        _divide(region[:, :cut], emit)
        _divide(region[:, cut+1:], emit)
        emit(region[:, cut])
    else:
        cut = height // 2
        _divide(region[:cut, :], emit)
        _divide(region[cut+1:, :], emit)
        emit(region[cut, :])


def separator_order(mesh):
    x, y, rectangles = mesh[:3]
    dielectric = np.ones((len(y)-1, len(x)-1), dtype=bool)
    for wire in rectangles:
        dielectric[y.searchsorted(wire.bottom):y.searchsorted(wire.top),
                   x.searchsorted(wire.left):x.searchsorted(wire.right)] = False
    count = np.count_nonzero(dielectric)
    ids = np.full(dielectric.shape, -1, dtype=np.int32)
    ids[dielectric] = np.arange(count, dtype=np.int32)
    order = np.empty(count, dtype=np.int32)
    position = 0

    def emit(region):
        nonlocal position
        values = region[region >= 0]
        order[position:position+len(values)] = values
        position += len(values)

    _divide(ids, emit)
    if position != count:
        raise ValueError('Incomplete dielectric grid permutation')
    return order


class PermutedFactor:
    """Own the native factor and its index map for one field solve."""

    def __init__(self, lu, indices):
        self.lu = lu
        self.indices = indices

    def solve(self, rhs):
        values = np.empty_like(rhs)
        values[self.indices] = self.lu.solve(rhs[self.indices])
        return values


def separator_factorizer(mesh):
    indices = separator_order(mesh)

    def factor(block, permc_spec):
        if block.shape != (len(indices), len(indices)):
            raise ValueError('Permutation differs from the dielectric grid')
        lu = splu(block[indices, :][:, indices], permc_spec='NATURAL')
        return PermutedFactor(lu, indices)

    return factor


def _bind(function, **dependencies):
    """Use a private globals dictionary for a call into pinned numerical code."""
    return FunctionType(function.__code__, {**function.__globals__, **dependencies},
                        function.__name__, function.__defaults__, function.__closure__)


def solve(mesh, *, nested_dissection=True):
    if not nested_dissection:
        return field_solver.solve(*mesh)
    solver = _bind(field_solver.solve, splu=separator_factorizer(mesh))
    return solver(*mesh)


def solve_matrix(mesh):
    result = solve(mesh)
    return [result.terminals, result.matrix_F_per_m.tolist(), result.unknowns, result.residual]


def implementation():
    return tuple((f, getattr(f, '__code__', None)) for f in
                 (_bind, _divide, separator_order, separator_factorizer, PermutedFactor, PermutedFactor.__init__,
                  PermutedFactor.solve, solve, solve_matrix, splu))


_ORIGINAL = implementation()


def unmodified():
    return implementation() == _ORIGINAL and section_store.unmodified()


def identity(present):
    return dict(present, ordering='recursive grid separators', complete_order_sha256=SOURCE_SHA256)


def obtain(directory, item):
    # Use exactly the shared store's locking, verification and publication.
    # Neither the store nor the field solver exposes a factorization callback.
    if not section_store.unmodified():
        return section_store.obtain(None, item)
    resolve = _bind(section_store.obtain, solve_matrix=solve_matrix, unmodified=unmodified)
    return resolve(directory, item)
