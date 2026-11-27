"""Square spiral geometry and ordered metal centrelines at its port planes."""

from dataclasses import dataclass, replace
from types import MappingProxyType

from generators.inductor.geometry import NM_TO_M, Segment
from generators.pex.rules import number

from .tapvia import Inputs, ROOT


@dataclass(frozen=True)
class SpiralGeometry:
    rectangles: tuple
    terminals: MappingProxyType
    segments: tuple


def _square(point, half):
    x, y = point
    return x - half, y - half, x + half, y + half


def _trace(start, end, half):
    """Square ends overlap at each bend and back the two square pin shapes."""
    x1, y1 = start
    x2, y2 = end
    return (min(x1, x2) - half, min(y1, y2) - half,
            max(x1, x2) + half, max(y1, y2) + half)


def _validate_geometry(inputs, span, width, gap, turns):
    """Check constraints shared by the drawing and the segment list."""
    pitch = width + gap
    if span <= 2 * (width + (turns - 1) * pitch):
        raise ValueError("Winding closes the inner opening")

    cut_half = inputs.value("cut_size", "via9") / 2
    cut = _square((0, 0), cut_half)
    landings = [inputs.landing(metal, [("via9", cut)]) for metal in ("metal10", "metal9")]
    if any(abs(edge) > width / 2 for box in landings for edge in box):
        raise ValueError("Trace width cannot contain the via9 landing")
    if span - width - (2 * turns - 1) * pitch <= width:
        raise ValueError("Inner landing has no clearance from the upper bend")
    if width / 2 % inputs.grid or cut_half % inputs.grid:
        raise ValueError("Centered via9 and port squares require half-widths on the drawing grid")

    # Along the right side, the outside edge of the second turn faces the
    # inside edge of the first over the full second turn's right side.
    facing = (span - 2 * pitch) * inputs.dbu_nm
    for rule in inputs.rules:
        if rule["kind"] != "wide_space" or "metal10" not in rule["layers"]:
            continue
        tier = rule["conditions"]
        if (width * inputs.dbu_nm > tier["width_gt_nm"]
                and facing > tier["length_gt_nm"] and gap < inputs.rule(rule["id"])):
            rule_id = rule["id"]
            raise ValueError(f"Turn spacing violates {rule_id}")
    return cut_half


def ind_spiral(*, DOUT, W, S, N, root=ROOT):
    """Return rectangle bounds in DBU and ordered A-to-B Segment objects in SI."""
    inputs = Inputs(root)
    contract, params = inputs.parameters("ind_spiral", dict(DOUT=DOUT, W=W, S=S, N=N))
    span, width, gap, turns = (params[key] for key in ("DOUT", "W", "S", "N"))
    cut_half = _validate_geometry(inputs, span, width, gap, turns)
    half = width / 2
    pitch = width + gap
    points = [(0, half)]
    for turn in range(turns):
        low = half + turn * pitch
        high = span - low
        points.extend(((high, low), (high, high), (low, high), (low, low + pitch)))

    landing = points[-1]
    exit_point = (0, landing[1])
    runs = [("metal10", start, end) for start, end in zip(points, points[1:])]
    runs.append(("metal9", landing, exit_point))
    rectangles = [inputs.rectangle(layer, _trace(start, end, half))
                  for layer, start, end in runs]
    rectangles.extend((
        inputs.rectangle("via9", _square(landing, cut_half)),
        inputs.rectangle("inductor", (0, 0, span, span)),
    ))
    terminals = {}
    for term, point in zip(contract["terminals"], (points[0], exit_point)):
        layer = term["layer"]
        square = inputs.rectangle(layer, _square(point, half))
        pin = replace(square, datatype=inputs.layers[layer]["purposes"]["pin"])
        rectangles.append(pin)
        terminals[term["name"]] = (pin,)

    scale = float(inputs.dbu_nm) * NM_TO_M
    stack = {row["layer"]: row for row in inputs.stack if row["type"] == "conductor"}
    dimensions = {}
    for layer in ("metal10", "metal9"):
        row = stack[layer]
        thickness = number(row["thickness_nm"], f"{layer}.thickness_nm")
        bottom = number(row["bottom_nm"], f"{layer}.bottom_nm")
        dimensions[layer] = (bottom + thickness / 2) * NM_TO_M, thickness * NM_TO_M
    segments = tuple(Segment(tuple(c * scale for c in start), tuple(c * scale for c in end),
                             dimensions[layer][0], width * scale, dimensions[layer][1])
                     for layer, start, end in runs)
    return SpiralGeometry(tuple(rectangles), MappingProxyType(terminals), segments)
