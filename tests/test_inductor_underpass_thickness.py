# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the rendered spiral inductance with an SI integral on two stacks."""

from copy import deepcopy
from itertools import pairwise
import json
import math
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from generators.klayout.release import includes


ROOT = Path(__file__).resolve().parents[1]
SPIRAL = "devices/ind_spiral.json"


def coils():
    from examples.inductor.tank.design import COIL

    return {"wide-two-turn": dict(DOUT=120000, W=23000, S=1500, N=2),
            "four-turn-tank": COIL}


def stack_rows(stack):
    return {row["name"]: row for row in stack["rows"]}


def faces(row):
    return row["bottom_nm"]["value"], row["top_nm"]["value"]


def private_inputs(parent):
    from models.passive.generate import DEVICES

    paths = ("tech/layers.json", "tech/rules.json", "tech/stack.json",
             "models/lib/zpdk45.lib", *(f"devices/{name}.json" for name in DEVICES))
    roots = {name: parent / name for name in ("intact", "thinned")}
    for root in roots.values():
        for name in paths:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, target)

    path = roots["thinned"] / "tech/stack.json"
    stack = json.loads(path.read_text())
    rows = stack_rows(stack)
    for name, bottom_shift, top_shift in (("ild8", 0, 500), ("metal9", 500, -500), ("ild9", -500, 0)):
        row = rows[name]
        bottom, top = faces(row)
        row["bottom_nm"]["value"] = bottom + bottom_shift
        row["top_nm"]["value"] = top + top_shift
        thickness = top + top_shift - (bottom + bottom_shift)
        row["thickness_nm"]["value"] = thickness
        if row["type"] == "dielectric":
            row["via_length_nm"]["value"] = thickness
    path.write_text(json.dumps(stack, indent=2) + "\n")
    return roots


def reference_inductance(root, params):
    from generators.inductor.geometry import NM_TO_M, Segment
    from generators.inductor.segments import inductance_h
    from generators.pcells.inductor import ind_spiral

    rows = stack_rows(json.loads((root / "tech/stack.json").read_text()))
    drawing = ind_spiral(root=root, **params)
    path = tuple((bar.start_m, bar.end_m) for bar in drawing.segments)
    # Use the directed drawing endpoints and rebuild the cross-sections from faces.
    width = params["W"] * NM_TO_M
    layers = ["metal10"] * (4 * params["N"]) + ["metal9"]
    bars = []
    for (start, end), layer in zip(path, layers, strict=True):
        bottom, top = faces(rows[layer])
        bars.append(Segment(start, end, (bottom + top) / 2 * NM_TO_M,
                            width, (top - bottom) * NM_TO_M))
    return path, inductance_h(bars)


def sixth_primitive(x, y, z):
    """Transcribe zpdc_bar and its two helpers with arguments in micrometres."""
    radius = math.sqrt(x*x + y*y + z*z)
    xx, yy, zz = x*x, y*y, z*z
    radial = radius * (xx*xx + yy*yy + zz*zz - 3 * (xx*yy + yy*zz + zz*xx)) / 60
    logarithms = []
    angles = []
    for a, b, c in ((x, y, z), (y, z, x), (z, x, y)):
        bb, cc = b*b, c*c
        logarithms.append(a * (6*bb*cc - bb*bb - cc*cc)
                          * math.asinh(a / max(1e-30, math.sqrt(bb + cc))))
        angles.append(a**3 * b*c * math.atan(b*c / max(1e-30, a*radius)))
    return radial + sum(logarithms) / 24 - sum(angles) / 6


def grouped_inductance(first_turn, weights, params):
    d, w, s = (params[key] / 1000 for key in ("DOUT", "W", "S"))
    turns = params["N"]
    variables = (d, w, s, (turns - first_turn) * (w + s))

    def coordinate(form):
        return abs(sum(c * v / 2 for c, v in zip(form, variables, strict=True)))

    terms = []
    for (x, y, heights), thresholds in weights.items():
        coefficient = sum(float(weight) for turn, weight in thresholds if turns >= turn)
        if coefficient:
            a, b = coordinate(x), coordinate(y)
            kernel = sum(sign * sixth_primitive(a, b, float(z)) for z, sign in heights)
            terms.append(coefficient * kernel)
    # The primitive and its area weights leave one power of micrometres.
    return math.fsum(terms) * (1e-7 * 1e-6) / (w*w)


def rendered_inductance(root, parameters):
    from models.passive import generate, inductor

    captured = []
    original = inductor.dynamic_weights

    def capture(runs_by_turn):
        weights = original(runs_by_turn)
        captured.append((min(runs_by_turn), weights))
        return weights

    with patch.object(inductor, "dynamic_weights", side_effect=capture):
        generate.render_inductor(root)
    (first_turn, weights), = captured
    if not weights or not all(weights.values()):
        raise AssertionError("Expected nonempty grouped coefficients from the renderer")
    return {name: grouped_inductance(first_turn, weights, params) for name, params in parameters.items()}


def l_disagreements(measured, reference):
    from checks.models.inductor.check import L_REL

    if measured.keys() != reference.keys():
        raise AssertionError("Expected the same stack and coil names in both comparisons")
    errors = {}
    for (stack, coil), expected in reference.items():
        value = measured[stack, coil]
        relative = abs(value / expected - 1)
        if not math.isfinite(relative) or relative > L_REL:
            errors[f"{stack}/{coil} L"] = (
                f"{value * 1e12:.9f} pH versus {expected * 1e12:.9f} pH, relative error {relative:.6g}")
    return errors


class UnderpassThicknessTests(unittest.TestCase):
    def setUp(self):
        if not includes(SPIRAL):
            self.skipTest("Spiral inductor is outside the selected release")

    def assert_stack_pair(self, roots):
        from generators.pex.rules import load_stack, validate_stack

        intact, thinned = (load_stack(roots[name] / "tech/stack.json") for name in ("intact", "thinned"))
        for stack in (intact, thinned):
            validate_stack(stack)
        before, after = stack_rows(intact), stack_rows(thinned)
        bottom, top = faces(before["metal9"])
        self.assertEqual(faces(after["metal9"]), (bottom + 500, top - 500))
        self.assertEqual(after["metal9"]["thickness_nm"]["value"], 1000)
        self.assertEqual(sum(faces(after["metal9"])), bottom + top)
        self.assertEqual(faces(after["metal10"]), faces(before["metal10"]))
        self.assertEqual(before["metal9"]["thickness_nm"], before["metal10"]["thickness_nm"])

        # Read back both dielectric joins and via lengths. Undo only the allowed
        # fields in a copy so the equality also checks every sheet and cut resistance.
        restored = deepcopy(thinned)
        for name, face, outer_face in (("ild8", "top_nm", "bottom_nm"), ("ild9", "bottom_nm", "top_nm")):
            row = after[name]
            self.assertEqual(row[outer_face], before[name][outer_face])
            self.assertEqual(row["via_length_nm"]["value"], row["thickness_nm"]["value"])
            stack_rows(restored)[name].update({key: before[name][key] for key in
                                              (face, "thickness_nm", "via_length_nm")})
        stack_rows(restored)["metal9"].update({key: before["metal9"][key] for key in
                                               ("bottom_nm", "top_nm", "thickness_nm")})
        self.assertEqual(restored, intact)

    def test_renderer_uses_metal9_thickness(self):
        from models.passive import inductor

        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        work = Path(subprocess.check_output(["mktemp", "-d", str(build / "underpass-XXXXXX")], text=True).strip())
        self.addCleanup(shutil.rmtree, work)
        roots = private_inputs(work)
        self.assert_stack_pair(roots)
        parameters = coils()
        references = {}
        for coil, params in parameters.items():
            intact_path, references["intact", coil] = reference_inductance(roots["intact"], params)
            thin_path, references["thinned", coil] = reference_inductance(roots["thinned"], params)
            self.assertEqual(intact_path, thin_path, coil)
            self.assertTrue(all(left[1] == right[0] for left, right in pairwise(intact_path)), coil)

        def render_both():
            return {(stack, coil): value for stack, root in roots.items()
                    for coil, value in rendered_inductance(root, parameters).items()}

        clean = render_both()
        self.assertEqual(l_disagreements(clean, references), {})

        pcell_runs = inductor.pcell_runs

        def use_winding_thickness(root, turns, via):
            bars, cuts = pcell_runs(root, turns, via)
            # Endpoints (including width terms), axis, direction and midplane stay fixed.
            return (*bars[:-1], (*bars[-1][:-1], bars[0][-1])), cuts

        with patch.object(inductor, "pcell_runs", side_effect=use_winding_thickness):
            faulty = render_both()
        errors = l_disagreements(faulty, references)
        self.assertEqual(set(errors), {f"thinned/{coil} L" for coil in parameters}, errors)

        restored = render_both()
        self.assertEqual(l_disagreements(restored, references), {})
        self.assertEqual(restored, clean)
