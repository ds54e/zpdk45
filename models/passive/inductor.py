# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate a rectangular-bar Neumann sum in ngspice numparam syntax."""

from collections import defaultdict
from fractions import Fraction
from itertools import combinations_with_replacement, product
import math

from generators.pcells.inductor import ind_spiral
from generators.pcells.tapvia import Inputs as LayoutInputs


# Vacuum permeability divided by 4*pi in H/m, as in the Neumann integral.
MU0_OVER_4PI = 1e-7
# Project value chosen to match the kit's own layout resistance extraction.
# The formula for a right-angle metal10 bend adds 2*ln(2) - 1 = 0.38629 squares.
# The extractor gave 0.38629 squares on the 1.2 µm bend coupon.
# The correction comes from that formula and has no physical measurement basis.
# A uniform-sheet field solution gives about -0.44 squares relative to the same
# centreline count. The project value accounts for up to about 6% of Rdc.
# Using the field correction would lower Rdc by up to about 13% of the
# model value (120 µm span, 23 µm width, 1.5 µm spacing, two turns).
ELBOW_EXCESS = 0.386


def lift_runs(runs, origin):
    """Recover twice the D, W, S coefficients from unit perturbations in µm."""
    for base, d_run, w_run, s_run in zip(*runs, strict=True):
        points = []
        for end in ("start_m", "end_m"):
            base_point = getattr(base, end)
            coefficients = tuple(
                tuple(round(2e6 * (getattr(run, end)[axis] - base_point[axis]))
                      for run in (d_run, w_run, s_run))
                for axis in range(2)
            )
            for axis, form in enumerate(coefficients):
                if not math.isclose(sum(c * p for c, p in zip(form, origin)) * 0.5e-6,
                                    base_point[axis], abs_tol=1e-17):
                    raise ValueError("expected affine endpoints with no intercept")
            points.append(coefficients)
        axis = base.axis
        direction = 1 if base.start_m[axis] < base.end_m[axis] else -1
        yield (*points, axis, direction, Fraction(str(round(base.z_m * 1e6, 9))),
               Fraction(str(round(base.thickness_m * 1e6, 9))))


def linear(form, variables=("d", "w", "s")):
    return "+".join(f"({coefficient / 2:g}*{variable})"
                    for coefficient, variable in zip(form, variables) if coefficient) or "0"


def subtract(a, b):
    return tuple(x - y for x, y in zip(a, b))


def length_form(run):
    start, end, axis, direction, _, _ = run
    return tuple(direction * c for c in subtract(end[axis], start[axis]))


def length_forms(runs):
    winding = tuple(map(sum, zip(*(length_form(run) for run in runs[:-1]))))
    return winding, length_form(runs[-1])


def in_plane_intervals(run):
    start, end, axis, direction, _, _ = run
    longitudinal = (start[axis], end[axis])[::direction]
    center = start[1 - axis]
    transverse = tuple(tuple(value + (delta if i == 1 else 0) for i, value in enumerate(center))
                       for delta in (-1, 1))
    return longitudinal, transverse


# Let F be the integral of (x-u)(y-v)(z-w)/hypot(u,v,w) over the positive
# box [0,x] × [0,y] × [0,z]. Its sixth mixed derivative is 1/r. Expand
# the numerator into eight moments. By the divergence theorem a volume
# moment of degree k equals its boundary flux divided by k+2. Group the
# terms for each positive face at a, with face coordinates in [0,b] × [0,c].
# The contribution is a²[bc Q00/6 - (c Q10+b Q01)/12 + Q11/20], where
# Qij = integral of u^i v^j / hypot(a,u,v) over that face. Direct integration
# gives
# Q00 = b asinh(c/hypot(a,b)) + c asinh(b/hypot(a,c)) - a atan(bc/(a*r)).
# Q10 = H(hypot(a,b),c) - H(a,c), with H(q,c) = (c hypot(q,c)+q² asinh(c/q))/2.
# Q01 is the interchange of b and c.
# Q11 = [r³ - hypot(a,b)³ - hypot(a,c)³ + a³]/3.
# Six endpoint differences kill terms independent of any axis. Expanding
# the face sum and dropping those terms yields the expression below.
# The zero arguments of the logarithm and arctangent are removable because
# their multiplying polynomials vanish. Clamp the arguments to finite
# arithmetic there, well below the smallest nonzero endpoint on the drawing grid.
PRIMITIVE = (
    ".func zpdc_logterm(x,y,z) "
    "{x*(6*y^2*z^2-y^4-z^4)*asinh(x/max(1e-30,sqrt(y^2+z^2)))}",
    ".func zpdc_angterm(x,y,z,r) {x^3*y*z*atan(y*z/max(1e-30,x*r))}",
    ".func zpdc_bar(x,y,z,r) "
    "{r*(x^4+y^4+z^4-3*(x^2*y^2+y^2*z^2+z^2*x^2))/60"
    "+(zpdc_logterm(x,y,z)+zpdc_logterm(y,z,x)+zpdc_logterm(z,x,y))/24"
    "-(zpdc_angterm(x,y,z,r)+zpdc_angterm(y,z,x,r)+zpdc_angterm(z,x,y,r))/6}",
)


def grouped_sum(lines, name, terms, size=16):
    """Use short parameter lines and a balanced hierarchy for longer sums."""
    terms = list(terms)
    level = 0
    while len(terms) > size:
        chunks = []
        for i in range(0, len(terms), size):
            chunk = f"{name}p{level}_{i // size}"
            lines.append(f".param {chunk}={{" + "+".join(terms[i:i + size]) + "}")
            chunks.append(chunk)
        terms = chunks
        level += 1
    lines.append(f".param {name}={{" + ("+".join(terms) or "0") + "}")


def select_turn(values):
    return "".join(f"(p_n=={turns})?({value}):" for turns, value in values.items()) + "0"


def movable_underpass(runs, first):
    """Lift the shift of the last via and underpass end with each turn."""
    base = runs[first][-1]
    following = runs[first + 1][-1]
    points = []
    for before, after in zip(base[:2], following[:2]):
        point = []
        for form, next_form in zip(before, after):
            difference = subtract(next_form, form)
            if difference[0] != 0 or difference[1] != difference[2]:
                raise ValueError("expected the underpass endpoints to shift by pitch")
            point.append((*form, difference[1]))
        points.append(tuple(point))
    for turns, bars in runs.items():
        for forms, endpoint in zip(points, bars[-1][:2]):
            for (d, w, s, shift), actual in zip(forms, endpoint):
                offset = shift * (turns - first)
                if actual != (d, w + offset, s + offset):
                    raise ValueError("underpass endpoint shift varies with turn count")
        if bars[-1][2:] != base[2:]:
            raise ValueError("underpass direction or cross-section varies with turn count")
    return (*points, *base[2:])


def height_kernel(a, b):
    """Group the two vertical interval differences before emitting x/y terms."""
    a0, a1 = a[4] - a[5]/2, a[4] + a[5]/2
    b0, b1 = b[4] - b[5]/2, b[4] + b[5]/2
    heights = defaultdict(int)
    for z, sign in ((a1-b0, 1), (a0-b1, 1), (a1-b1, -1), (a0-b0, -1)):
        heights[abs(z)] += sign
    return tuple(sorted((z, weight) for z, weight in heights.items() if weight))


def dynamic_weights(runs_by_turn):
    """Combine equal corners of every pair after selecting its first turn."""
    turn_counts = sorted(runs_by_turn)
    longest = runs_by_turn[max(turn_counts)][:-1]
    first_turn = []
    for turns in turn_counts:
        prefix = runs_by_turn[turns][:-1]
        if prefix != longest[:len(prefix)] or len(prefix) < len(first_turn):
            raise ValueError("expected each turn to extend the existing winding")
        first_turn.extend([turns] * (len(prefix) - len(first_turn)))
    first_turn.append(min(turn_counts))  # Every geometry has an underpass.
    winding = []
    for start, end, *bar in longest:
        winding.append((tuple((*axis, 0) for axis in start), tuple((*axis, 0) for axis in end), *bar))
    runs = [*winding, movable_underpass(runs_by_turn, min(turn_counts))]
    weights = defaultdict(lambda: defaultdict(Fraction))
    for (i, a), (j, b) in combinations_with_replacement(enumerate(runs), 2):
        if a[2] != b[2]:
            continue
        turn = max(first_turn[i], first_turn[j])
        sign = 1 if i == j else 2 * a[3] * b[3]
        intervals = zip(in_plane_intervals(a), in_plane_intervals(b))
        deltas = []
        for (alo, ahi), (blo, bhi) in intervals:
            deltas.append(((subtract(ahi, blo), 1), (subtract(alo, bhi), 1),
                           (subtract(ahi, bhi), -1), (subtract(alo, blo), -1)))
        kind = height_kernel(a, b)
        for (x, sx), (y, sy) in product(*deltas):
            # The primitive is even in all axes and symmetric under x/y.
            x = min(x, tuple(-c for c in x))
            y = min(y, tuple(-c for c in y))
            weights[(*sorted((x, y)), kind)][turn] += Fraction(sign * sx * sy, a[5] * b[5])
    return {key: tuple(sorted((n, weight) for n, weight in coeff.items() if weight))
            for key, coeff in weights.items() if any(coeff.values())}


def dynamic_lines(runs_by_turn):
    weights = dynamic_weights(runs_by_turn)
    forms = sorted({term for x, y, _ in weights for term in (x, y)})
    names = {form: f"_x{i}" for i, form in enumerate(forms)}
    lines = [*PRIMITIVE, f".param g={{(p_n-{min(runs_by_turn)})*(w+s)}}"]
    lines.extend(f".param {name}={{abs({linear(form, ('d', 'w', 's', 'g'))})}}"
                 for form, name in names.items())
    kernels = {kind: f"zpdc_k{i}" for i, kind in enumerate(sorted({key[2] for key in weights}))}
    for kind, name in kernels.items():
        terms = (f"({weight}*zpdc_bar(x,y,{float(z):g},sqrt(x^2+y^2+({float(z):g})^2)))"
                 for z, weight in kind)
        lines.append(f".func {name}(x,y) {{" + "+".join(terms) + "}")
    groups = defaultdict(list)
    for (x, y, kind), turns in sorted(weights.items()):
        groups[turns].append(f"{kernels[kind]}({names[x]},{names[y]})")
    sums = []
    for i, (turns, terms) in enumerate(sorted(groups.items())):
        name = f"_sum{i}"
        grouped_sum(lines, name, terms, size=12)
        coefficient = "+".join(f"({float(weight):.17g}*(p_n>={n}))" for n, weight in turns)
        sums.append(f"(({coefficient})*{name})")
    grouped_sum(lines, "_bar", sums)
    # Endpoints are in micrometres. Each corner has length dimension five
    # and the area product has dimension four.
    lines.append(f".param _lh={{_bar*{MU0_OVER_4PI * 1e-6:.17g}/max(w^2,1e-30)}}")
    return lines


def pcell_runs(root, turns, via):
    # Four legal, linearly independent probes. A 1 µm increment makes the
    # derivative of an endpoint equal to its difference between probes.
    origin = (230, 2, 2)
    probes = [origin, (231, 2, 2), (230, 3, 2), (230, 2, 3)]
    layouts = [ind_spiral(DOUT=d * 1000, W=w * 1000, S=s * 1000, N=turns, root=root)
               for d, w, s in probes]
    counts = {sum((r.layer, r.datatype) == via for r in layout.rectangles)
              for layout in layouts}
    if len(counts) != 1 or 0 in counts:
        raise ValueError("expected a fixed number of parallel cuts at the spiral transition")
    return tuple(lift_runs([layout.segments for layout in layouts], origin)), counts.pop()


def predicate(data, layout, bounds):
    """Check the supplied values first, then check the snapped geometry."""
    terms = []
    for name, bound in bounds.items():
        raw = f'raw_{name}'
        step = float(bound['grid'])
        terms.extend((f"{raw}>={float(bound['min']):.17g}*(1-1e-12)",
                      f"{raw}<={float(bound['max']):.17g}*(1+1e-12)",
                      f"zpdc_on_grid({raw},{step:.17g})"))

    cut_half = layout.value('cut_size', 'via9') / 2
    if cut_half % layout.grid:
        raise ValueError("centered via9 cut is off grid")
    cut = ('via9', (-cut_half, -cut_half, cut_half, cut_half))
    half_width = max(abs(edge) for layer in ('metal10', 'metal9')
                     for edge in layout.landing(layer, [cut]))
    width_step = float(2 * layout.grid * layout.dbu_nm)
    terms.extend((f"p_w>={float(2 * half_width * layout.dbu_nm):g}",
                  f"zpdc_on_grid(p_w,{width_step:.17g})",
                  # The last down run must clear a full width at its landing.
                  # This also leaves a positive inner opening.
                  "p_d-2*p_w>(2*p_n-1)*(p_w+p_s)"))
    for rule in layout.rules:
        if rule['kind'] == 'wide_space' and 'metal10' in rule['layers']:
            tier = rule['conditions']
            terms.append(f"p_w<={tier['width_gt_nm']} || p_d-2*(p_w+p_s)<={tier['length_gt_nm']} "
                         f"|| p_s>={float(data.rule(rule['id'])):g}")
    return ' && '.join(f'({term})' for term in terms)


def resistance(data, geometry, corner=None):
    """Count squares between the drawn pin planes and cuts at the landing."""
    winding, underpass = geometry.segments[:-1], geometry.segments[-1]
    via = LayoutInputs(data.root).layers['via9']
    cuts = sum((r.layer, r.datatype) == (via['gds_layer'], via['purposes']['drawing'])
               for r in geometry.rectangles)
    via_row, = (row['name'] for row in data.stack.values() if row.get('via_layer') == 'via9')
    if corner is None:
        sheet_scale, via_scale, excess = 1, 1, ELBOW_EXCESS
    else:
        sheet_scale = float(corner.metal_sheet_r_multiplier)
        via_scale = float(corner.via_r_per_cut_multiplier)
        excess = float(corner.metal10_elbow_excess_squares)
    metal10 = data.quantity('metal10', 'sheet_res_ohm_sq') * (
        math.fsum(run.length_m / run.width_m for run in winding) + excess * (len(winding) - 1))
    metal9 = data.quantity('metal9', 'sheet_res_ohm_sq') * underpass.length_m / underpass.width_m
    return sheet_scale * (metal10 + metal9) + via_scale * data.quantity(via_row, 'via_res_ohm') / cuts


def body_lines(data, corner=None):
    """Build a private series R–L body from the legal turn counts and stack."""
    layout = LayoutInputs(data.root)
    via = layout.layers['via9']
    contract_bounds = data.bounds('ind_spiral')
    bounds = {name: contract_bounds[key] for name, key in
              (('d', 'DOUT'), ('w', 'W'), ('s', 'S'), ('n', 'N'))}
    snapped = []
    for name, bound in bounds.items():
        step = float(bound['grid'])
        snapped.append(f'.param p_{name}={{{step:.17g}*floor(raw_{name}/{step:.17g}+0.5)}}')
    turns = bounds['n']
    runs_by_turn, rdc_by_turn = {}, {}
    via_row, = (r['name'] for r in layout.stack if r.get('via_layer') == 'via9')
    rs10 = data.quantity('metal10', 'sheet_res_ohm_sq')
    rs9 = data.quantity('metal9', 'sheet_res_ohm_sq')
    via_ohm = data.quantity(via_row, 'via_res_ohm')
    excess = ELBOW_EXCESS if corner is None else 'rc_elbow'
    for n in range(int(turns['min']), int(turns['max']) + 1):
        runs, cuts = pcell_runs(data.root, n, (via['gds_layer'], via['purposes']['drawing']))
        runs_by_turn[n] = runs
        winding, underpass = length_forms(runs)
        elbows = len(runs) - 2
        metal = (f'{rs10:g}*(({linear(winding)})/max(w,1e-30)+{excess}*{elbows})'
                 f'+{rs9:g}*({linear(underpass)})/max(w,1e-30)')
        if corner is None:
            rdc_by_turn[n] = f'{metal}+{via_ohm/cuts:.17g}'
        else:
            rdc_by_turn[n] = f'rc_sheet*({metal})+rc_via*({via_ohm:.17g}/{cuts})'

    if corner is None:
        description = '* Nominal spiral, no corners. Length parameters in nm, N in turns.'
        scales = []
    else:
        description = f'* Spiral wire corner {corner.selector}. Length parameters in nm, N in turns.'
        scales = [f'.param rc_sheet={corner.metal_sheet_r_multiplier}',
                  f'.param rc_via={corner.via_r_per_cut_multiplier}',
                  f'.param rc_elbow={corner.metal10_elbow_excess_squares}']

    # ngspice permits instance overrides of .param in a public subcircuit.
    # All computed quantities live inside this private, fixed call.
    return [
        description,
        '.subckt spiral_body a b params: raw_d=-1 raw_w=-1 raw_s=-1 raw_n=-1',
        # Match the other passive guards' tolerance on the grid ratio.
        '.func zpdc_on_grid(x,step) {abs(x/step-floor(x/step+0.5))<1e-8}',
        *snapped,
        '.param d={p_d/1000} w={p_w/1000} s={p_s/1000}',
        *scales,
        *dynamic_lines(runs_by_turn),
        '.param _rdc={' + select_turn(rdc_by_turn) + '}',
        '.param _valid={(' + predicate(data, layout, bounds)
        + ' && (_lh>0) && (_lh-_lh==0) && (_rdc>0) && (_rdc-_rdc==0)) ? 1 : sqrt(-1)}',
        'R_body a mid {_valid*_rdc}',
        'L_body mid b {_valid*_lh}',
        '.ends spiral_body',
        'X_body A B spiral_body raw_d={DOUT} raw_w={W} raw_s={S} raw_n={N}',
    ]
