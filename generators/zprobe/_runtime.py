# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Standard-library helpers that Z-Probe modules need inside an installed kit."""
import os
from pathlib import Path


def single_thread_env(base=None, *, extra=None, omp_thread_limit=1):
    """Pin OpenMP and BLAS threads without loosening an inherited cap."""
    env = dict(os.environ if base is None else base)
    if extra:
        env.update(extra)
    for name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
        env[name] = '1'
    if omp_thread_limit is not None:
        limit = int(omp_thread_limit)
        if limit <= 0:
            raise ValueError('omp_thread_limit must be positive')
        try:
            inherited = int(env.get('OMP_THREAD_LIMIT', ''))
        except ValueError:
            inherited = limit
        if inherited > 0:
            limit = min(limit, inherited)
        env['OMP_THREAD_LIMIT'] = str(limit)
    return env


def default_capabilities_path():
    """Return the capability registry of the tree that holds this package."""
    return Path(__file__).resolve().parents[2] / 'models/capabilities.json'
