"""Exact Maxwell matrices for layout extraction. Each matched control has its own key."""
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import fcntl
from functools import partial
import hashlib
from importlib.metadata import distribution
import json
import math
import os
from pathlib import Path
import platform
import sys
from threading import Lock

import numpy as np

from generators.pex import coefficients as coeff
from generators.pex import field_solver


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


SOURCE_SHA256 = digest(Path(__file__).read_bytes())


def solver_identity(sources):
    from numpy._core import _multiarray_umath
    from scipy.sparse import _sparsetools
    from scipy.sparse.linalg._dsolve import _superlu

    binaries = {module.__name__: digest(Path(module.__file__).read_bytes())
                for module in (_multiarray_umath, _sparsetools, _superlu)}
    runtime = {name: os.environ.get(name) for name in
               ('OPENBLAS_CORETYPE', 'OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS',
                'MKL_NUM_THREADS', 'MKL_CBWR', 'NPY_DISABLE_CPU_FEATURES')}
    packages = {}
    for name in ('numpy', 'scipy'):
        package = distribution(name)
        manifest = package.read_text('RECORD')
        packages[name] = (package.version, digest(manifest.encode()) if manifest else None)
    return dict(format=1, sources=sources,
                ordering=field_solver.ORDERING, method=field_solver.SOLVE_METHOD,
                libraries=packages, binaries=binaries, runtime=runtime,
                mesh_policy=dict(coeff.SETTINGS), cpu_features=_multiarray_umath.__cpu_features__,
                python=sys.version, machine=platform.machine(),
                epsilon_0=field_solver.EPSILON_0_F_PER_M)


def unmodified():
    return (field_solver.implementation() == field_solver.ORIGINAL_IMPLEMENTATION and
            coeff.implementation() == coeff.ORIGINAL_IMPLEMENTATION and
            (solve_matrix, getattr(solve_matrix, '__code__', None)) == ORIGINAL_MATRIX_SOLVE)


def matrix_key(identity, mesh):
    x, y, rectangles, bands, boundaries = mesh
    # Axis lengths and byte order are explicit. Boundary order is significant
    # because it sets the order in which the solver accumulates face flux.
    def axis(faces):
        return digest(np.asarray(faces, dtype='<f8').tobytes())
    conductors = [(r.terminal, float(r.left), float(r.bottom), float(r.right), float(r.top))
                  for r in rectangles]
    materials = [tuple(map(float, band)) for band in bands]
    return digest(encoded([identity, axis(x), axis(y), conductors, materials, list(boundaries.items())]))


@dataclass(frozen=True)
class Matrix:
    terminals: tuple
    matrix_F_per_m: np.ndarray
    unknowns: int
    residual: float

    @classmethod
    def unpack(cls, data):
        names, values, unknowns, residual = data
        matrix = np.asarray(values, dtype=float)
        matrix.setflags(write=False)
        return cls(tuple(names), matrix, unknowns, residual)


def read_entry(path, key):
    try:
        try:
            payload = path.read_bytes()
        except FileNotFoundError:
            return None
        envelope = json.loads(payload)
        if not isinstance(envelope, dict) or set(envelope) != {'matrix', 'key', 'sha256'}:
            raise ValueError('invalid entry fields')
        data = envelope['matrix']
        if envelope['key'] != key or envelope['sha256'] != digest(encoded([key, data])):
            raise ValueError('identity or checksum mismatch')
        names, values, unknowns, residual = data
        if (not isinstance(names, list) or not names
                or any(not isinstance(name, str) or not name for name in names)
                or len(set(names)) != len(names)
                or not isinstance(values, list) or len(values) != len(names)
                or any(not isinstance(row, list) or len(row) != len(names)
                       or any(type(value) not in (int, float) or not math.isfinite(value) for value in row)
                       for row in values)
                or type(unknowns) is not int or unknowns < 0
                or type(residual) not in (int, float) or not math.isfinite(residual) or residual < 0):
            raise ValueError('invalid matrix or diagnostic fields')
        return Matrix.unpack(data)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as error:
        raise ValueError(f'Invalid solved section entry {path}') from error


def solve_matrix(mesh):
    solution = field_solver.solve(*mesh)
    return [solution.terminals, solution.matrix_F_per_m.tolist(),
            solution.unknowns, solution.residual]


ORIGINAL_MATRIX_SOLVE = (solve_matrix, solve_matrix.__code__)


def obtain(directory, item):
    key, mesh = item
    if directory is None:
        return Matrix.unpack(solve_matrix(mesh)), 1, None
    if not unmodified():
        return Matrix.unpack(solve_matrix(mesh)), 1, 'solver replaced'
    path = directory / (key + '.json')
    existing = read_entry(path, key)
    if existing is not None:
        return existing, 0, None
    directory.mkdir(parents=True, exist_ok=True)
    # Each lock has a stable inode for the lifetime of the store. Process
    # exit releases it even if a process is killed inside the numerical solve.
    with (directory / (key + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = read_entry(path, key)
        if existing is not None:
            return existing, 0, None
        data = solve_matrix(mesh)
        if not unmodified():
            return Matrix.unpack(data), 1, 'solver replaced'
        payload = encoded(dict(key=key, matrix=data, sha256=digest(encoded([key, data]))))
        # Only the lock holder uses this staging name. An interrupted write
        # is invisible to readers and the next lock holder can reuse it.
        staging = path.with_suffix('.partial')
        try:
            with staging.open('wb') as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)
        return Matrix.unpack(data), 1, None


class SectionStore:
    """The same matrix plan serves memory-only batches and caller-named directories."""

    def __init__(self, directory=None):
        sources = coeff.identities()
        self.identity = solver_identity(sources)
        self.directory = None
        self.requested = directory is not None
        self.bypass_reason = None
        self.memory = {}
        self.memory_lock = Lock()
        if self.requested:
            if not unmodified():
                self.bypass_reason = 'solver replaced'
                return
            # A locally altered solver or technology may be under a deliberate
            # test. Only a qualified source tree may access the shared directory.
            from checks.pex.qualification import load_record
            self.bypass_reason = 'sources differ from the qualification record or the record is invalid'
            try:
                qualified = load_record()['input_sha256']
            except ValueError:
                return
            if (qualified == sources
                    and sources.get('generators/pex/field_solver.py') == field_solver.SOURCE_SHA256
                    and sources.get('generators/pex/coefficients.py') == coeff.SOURCE_SHA256
                    and sources.get('generators/pex/section_store.py') == SOURCE_SHA256):
                self.directory = Path(directory)
                self.bypass_reason = None

    def sections(self, requests, jobs):
        if self.directory is None:
            # One batch can use a process pool. Other threads using this same
            # in-memory store wait for it to publish before planning misses.
            with self.memory_lock:
                return self._sections(requests, jobs)
        return self._sections(requests, jobs)

    def _sections(self, requests, jobs):
        problems = {}
        groups = []
        for env, widths, spacing in requests:
            mesh = coeff.section_mesh(env, widths, spacing, **coeff.SETTINGS)
            x, y, rectangles, bands, boundaries = mesh
            meshes = [mesh]
            if len(widths) == 2:
                meshes.extend((x, y, [r], bands, boundaries) for r in rectangles)
            keys = []
            for problem in meshes:
                key = matrix_key(self.identity, problem)
                keys.append(key)
                problems.setdefault(key, problem)
            groups.append(keys)

        original = unmodified()
        directory = self.directory if original else None
        matrices = self.memory if directory is None and original else {}
        missing = [(key, problem) for key, problem in problems.items() if key not in matrices]
        reason = self.bypass_reason if original else 'solver replaced'

        resolve = partial(obtain, directory)
        def collect(results):
            nonlocal reason
            count = 0
            for (key, _), (matrix, solved, bypass) in zip(missing, results, strict=True):
                matrix.matrix_F_per_m.setflags(write=False)
                matrices[key] = matrix
                count += solved
                if bypass is not None:
                    reason = bypass
            return count

        if jobs > 1 and missing:
            with ProcessPoolExecutor(max_workers=min(jobs, len(missing))) as pool:
                count = collect(pool.map(resolve, missing))
        else:
            count = collect(map(resolve, missing))
        values = []
        for (env, widths, _), (key, *controls) in zip(requests, groups, strict=True):
            value = coeff.section_coefficients(env, widths, matrices[key])
            if controls:
                value['matched_isolated_edge'] = [
                    coeff.isolated_edge(env, width, matrices[control], f'wire{i}')
                    for i, (control, width) in enumerate(zip(controls, widths, strict=True))]
            values.append(value)
        return values, count, tuple(problems), reason
