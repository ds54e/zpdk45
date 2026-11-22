"""Two-dimensional electrostatics, derived from Gauss's law for this kit.

Rectangles and horizontal dielectric interfaces coincide with mesh faces.
Cell-centred finite volumes use epsilon * face length / distance; serial
half-cell dielectric resistances are added at interfaces. A conductor has
zero internal distance. Outer faces are insulating unless named as terminals.
The sparse graph Laplacian is solved once per independent terminal voltage;
terminal flux gives the Maxwell capacitance matrix, including the reference.
Coordinates may use any one consistent length unit: the result is F/m.
No empirical capacitance expression is used here.
"""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import math
import numpy as np
from scipy.sparse import coo_matrix, csc_matrix
from scipy.sparse.linalg import splu

from generators.pex.rules import EPSILON_0_F_PER_M

ORDERING = 'MMD_AT_PLUS_A'
SOLVE_METHOD = 'terminal-by-terminal'


@dataclass(frozen=True)
class Rectangle:
    terminal: str
    left: float
    bottom: float
    right: float
    top: float


@dataclass
class Solution:
    terminals: tuple
    matrix_F_per_m: np.ndarray
    unknowns: int
    residual: float
    _a: np.ndarray
    _b: np.ndarray
    _g: np.ndarray
    _block: csc_matrix
    _coupling: csc_matrix

    def charges(self, voltages):
        """Integrate face flux independently for a supplied terminal voltage vector."""
        v = np.asarray(voltages, dtype=float)
        if v.shape != (len(self.terminals),) or not np.all(np.isfinite(v)):
            raise ValueError('one finite voltage per terminal required')
        potential = np.empty(len(v) + self.unknowns)
        potential[:len(v)] = v
        if self.unknowns:
            factor = splu(self._block, permc_spec=ORDERING)
            potential[len(v):] = factor.solve(-(self._coupling @ v))
        flux = self._g * (potential[self._a] - potential[self._b])
        charge = np.zeros(len(potential))
        np.add.at(charge, self._a, flux)
        np.add.at(charge, self._b, -flux)
        return charge[:len(v)] * EPSILON_0_F_PER_M


def _axis(values):
    a = np.asarray(values, dtype=float)
    if a.ndim != 1 or len(a) < 2 or not np.all(np.isfinite(a)) or np.any(np.diff(a) <= 0):
        raise ValueError('mesh faces must be finite and strictly increasing')
    return a


def graded_axis(anchors, step, growth=1.12):
    """Symmetric cells growing away from each exact anchor (project mesh policy)."""
    if not math.isfinite(step) or step <= 0 or not 1 <= growth <= 1.3:
        raise ValueError('invalid mesh step or growth')
    anchors = _axis(sorted(set(anchors)))
    result = [anchors[0]]
    for left, right in zip(anchors[:-1], anchors[1:]):
        half = (right-left)/2
        distances = [0.0]
        size = step
        while distances[-1]+size < half:
            distances.append(distances[-1]+size)
            size *= growth
        # Stretch the two central cells instead of leaving a tiny remainder.
        if len(distances) > 1 and half-distances[-1] < size/2:
            distances.pop()
        result.extend(left+d for d in distances[1:])
        result.append(left+half)
        result.extend(right-d for d in reversed(distances))
    return np.asarray(result)


def solve(x, y, rectangles, dielectrics, boundaries=None):
    """Solve rectangles in contiguous (bottom, top, eps_r) dielectric bands.

    Boundary keys are left/right/bottom/top and values are terminal names.
    Multiple non-touching rectangles may belong to one terminal. Distinct
    terminals must not touch. Dielectrics cover the entire domain, including
    the space displaced by conductors. Unaligned geometry is rejected.
    """
    x, y = _axis(x), _axis(y)
    boundaries = {} if boundaries is None else dict(boundaries)
    if set(boundaries)-{'left', 'right', 'bottom', 'top'}:
        raise ValueError('unknown boundary')
    rectangles = tuple(rectangles)
    for horizontal in ('left','right'):
        for vertical in ('bottom','top'):
            if horizontal in boundaries and vertical in boundaries and boundaries[horizontal] != boundaries[vertical]:
                raise ValueError('distinct boundary terminals touch at a corner')
    labels_in = [r.terminal for r in rectangles]+list(boundaries.values())
    if any(not isinstance(n, str) or not n for n in labels_in):
        raise ValueError('terminal names must be nonempty strings')
    names = sorted(set(labels_in))
    if len(names) < 2:
        raise ValueError('at least two named terminals required')
    names = tuple(names)
    nt = len(names)
    dx, dy = np.diff(x), np.diff(y)
    xc, yc = (x[1:]+x[:-1])/2, (y[1:]+y[:-1])/2
    shape = len(dy), len(dx)
    labels = np.full(shape, -1, dtype=int)
    for r in rectangles:
        if not (x[0] <= r.left < r.right <= x[-1] and y[0] <= r.bottom < r.top <= y[-1]):
            raise ValueError('invalid rectangle or rectangle outside domain')
        if any(v not in axis for v, axis in ((r.left,x),(r.right,x),(r.bottom,y),(r.top,y))):
            raise ValueError('rectangle must align with mesh faces')
        mask = ((yc[:,None] > r.bottom) & (yc[:,None] < r.top)
                & (xc[None,:] > r.left) & (xc[None,:] < r.right))
        if np.any((labels[mask] >= 0) & (labels[mask] != names.index(r.terminal))):
            raise ValueError('overlapping distinct conductors')
        labels[mask] = names.index(r.terminal)
    for first,second in ((labels[:-1,:-1],labels[1:,1:]),
                         (labels[:-1,1:],labels[1:,:-1])):
        if np.any((first >= 0) & (second >= 0) & (first != second)):
            raise ValueError('distinct terminals touch at a corner')
    eps = np.zeros(len(dy))
    previous = y[0]
    for low, high, epsilon in dielectrics:
        if low != previous or high <= low or high not in y or not math.isfinite(epsilon) or epsilon <= 0:
            raise ValueError('invalid, unaligned or noncontiguous dielectric bands')
        eps[(yc > low) & (yc < high)] = epsilon
        previous = high
    if previous != y[-1] or np.any(eps <= 0):
        raise ValueError('dielectric bands must cover domain')
    eps = np.broadcast_to(eps[:,None], shape)
    dielectric = labels < 0
    ids = labels.copy()
    nu = int(dielectric.sum())
    ids[dielectric] = np.arange(nt, nt+nu)
    # The distance inside an ideal conductor is zero, including its half cell.
    rx = np.where(dielectric, dx[None,:]/(2*eps), 0)
    ry = np.where(dielectric, dy[:,None]/(2*eps), 0)
    edges = []

    def add(a, b, distance, length):
        a, b, distance, length = np.broadcast_arrays(a, b, distance, length)
        mask = a != b
        if np.any(distance[mask] <= 0):
            raise ValueError('distinct terminals touch')
        edges.append((a[mask], b[mask], length[mask]/distance[mask]))

    add(ids[:,:-1], ids[:,1:], rx[:,:-1]+rx[:,1:], dy[:,None])
    add(ids[:-1,:], ids[1:,:], ry[:-1,:]+ry[1:,:], dx[None,:])
    for side, name in boundaries.items():
        cells, distance, length = {
            'left': (ids[:,0], rx[:,0], dy), 'right': (ids[:,-1], rx[:,-1], dy),
            'bottom': (ids[0,:], ry[0,:], dx), 'top': (ids[-1,:], ry[-1,:], dx),
        }[side]
        add(cells, names.index(name), distance, length)
    a, b, g = (np.concatenate([e[k] for e in edges]) for k in range(3))
    n = nt+nu
    lap = coo_matrix((np.concatenate((g,g,-g,-g)),
                      (np.concatenate((a,b,a,b)), np.concatenate((a,b,b,a)))), shape=(n,n)).tocsc()
    block = lap[nt:,nt:]
    coupling = lap[nt:,:nt]
    del lap, edges
    factor = splu(block, permc_spec=ORDERING) if nu else None
    # Derive the bottom-plane voltage last so even tiny screened wire
    # mutuals come from directly excited wire columns.
    reference = names.index(boundaries['bottom']) if 'bottom' in boundaries else nt-1
    excited = [i for i in range(nt) if i != reference]
    potential = np.zeros(n)
    excited_sum = np.zeros(nu)
    matrix = np.empty((nt,nt))
    max_defect = 0.
    rhs_scale = 1.
    # Only terminal faces contribute to the Maxwell matrix. Preserve the
    # original order of flux addition at the two ends of each face.
    terminal_face = (a < nt) | (b < nt)
    left, right, conductance = a[terminal_face], b[terminal_face], g[terminal_face]
    at_left, at_right = left < nt, right < nt
    for terminal in [*excited, reference]:
        potential[:nt] = 0.
        potential[terminal] = 1.
        if nu:
            rhs = -coupling[:,terminal].toarray().ravel()
            if terminal == reference:
                potential[nt:] = 1. - excited_sum
            else:
                potential[nt:] = factor.solve(rhs)
                excited_sum += potential[nt:]
                rhs_scale = max(rhs_scale, np.max(np.abs(rhs)))
            defect = np.max(np.abs(block @ potential[nt:] - rhs))
            if not np.isfinite(defect):
                raise ArithmeticError('field solution residual exceeds project limit')
            max_defect = max(max_defect, defect)
        flux = conductance * (potential[left] - potential[right])
        charge = np.zeros(nt)
        np.add.at(charge, left[at_left], flux[at_left])
        np.add.at(charge, right[at_right], -flux[at_right])
        matrix[:,terminal] = charge * EPSILON_0_F_PER_M
    residual = float(max_defect / rhs_scale)
    if residual > 1e-9:
        raise ArithmeticError('field solution residual exceeds project limit')
    if not np.all(np.isfinite(matrix)) or np.any(np.diag(matrix) <= 0):
        raise ValueError('disconnected terminal or invalid capacitance matrix')
    return Solution(names, matrix, nu, residual, a, b, g, block, coupling)


def wire_section(width, thickness, height, eps_r, spacing=None, resolution=24, extent=32):
    """Homogeneous coupon with bottom ground; remote sides/top are insulating.

    Project numerical values: smallest feature / resolution near boundaries,
    mesh growth 1 + 2/resolution (at most 1.2), remote distance extent times
    max(height, thickness, width, spacing). Neither is a process parameter.
    """
    vals = [width, thickness, height, eps_r]+([] if spacing is None else [spacing])
    if any(not math.isfinite(v) or v <= 0 for v in vals):
        raise ValueError('positive finite geometry and permittivity required')
    if isinstance(resolution, bool) or not isinstance(resolution, int) or resolution < 4:
        raise ValueError('resolution must be an integer at least four')
    if not math.isfinite(extent) or extent < 4:
        raise ValueError('extent must be at least four')
    geometry = [width,thickness,height]+([] if spacing is None else [spacing])
    distance = extent*max(geometry)
    if spacing is None:
        wires = [Rectangle('wire0', -width/2, height, width/2, height+thickness)]
    else:
        wires = [Rectangle('wire0', -spacing/2-width,height,-spacing/2,height+thickness),
                 Rectangle('wire1',spacing/2,height,spacing/2+width,height+thickness)]
    left, right = wires[0].left-distance, wires[-1].right+distance
    top = height+thickness+distance
    step = min(geometry)/resolution
    growth = min(1.2, 1+2/resolution)
    x = graded_axis([left,right]+[v for r in wires for v in (r.left,r.right)], step,growth)
    y = graded_axis([0,height,height+thickness,top],step,growth)
    return solve(x,y,wires,[(0,top,eps_r)],{'bottom':'ground'})


# A check replacing a numerical function must exercise that replacement.
# Capture these at definition time, including replacements made before the
# caller first imports the store.
def implementation():
    functions = (solve, _axis, graded_axis, splu)
    return (tuple((fn, getattr(fn, '__code__', None)) for fn in functions),
            np, coo_matrix, csc_matrix, Rectangle, Solution, EPSILON_0_F_PER_M, ORDERING, SOLVE_METHOD)


ORIGINAL_IMPLEMENTATION = implementation()
SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
