# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Deterministic rectangle metal fill; coordinates and public lengths are nm.

Windows start at the die lower-left and advance by the rule's step. A final
window is aligned to each far edge if needed; an axis shorter than a window
uses the die's full extent. Rectangles outside the die are clipped for density,
but their complete geometry still blocks fill. Overlaps count only once.

The geometry engine is also used by tools/zpdk45_fill.py for GDS input. Signal geometry
need not already satisfy width/space rules. Returned tiles do satisfy the
loaded width/space rules relative to the supplied rectangles and other tiles.
"""

from decimal import Decimal, InvalidOperation
from pathlib import Path

from tools.strict_io import parse_strict_json


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RULES = ROOT / "tech" / "rules.json"

# Generator policy, not physical design rules. Two micrometres caps the gap
# search envelope and the fallback tile size for a layer with no wide tiers.
# The lower bounds and all actual physical clearances always come from tech/.
PROJECT_GAP_MAX_NM = 2000
PROJECT_TILE_MAX_NM = 2000
# Explicit resource limits: reject before enumerating an unbounded tile grid.
# No candidate truncation and no successful partial reports on limit failure.
MAX_CANDIDATES = 2_000_000
MAX_WINDOWS = 10_000
MAX_INPUT_RECTS = 10_000


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{name}: expected a finite number")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{name}: expected a finite number") from exc
    if not result.is_finite():
        raise ValueError(f"{name}: expected a finite number")
    return result


def _nm(units, grid_pm):
    value = units * grid_pm
    return value // 1000 if value % 1000 == 0 else value / 1000


def _clip(a, b):
    rect = (max(a[0], b[0]), max(a[1], b[1]),
            min(a[2], b[2]), min(a[3], b[3]))
    return rect if rect[0] < rect[2] and rect[1] < rect[3] else None


def _area(rect):
    return (rect[2] - rect[0]) * (rect[3] - rect[1])


def _union_area(rects, window):
    """Exact x sweep with merged y intervals; all arithmetic is integer."""
    events = {}
    for index, rect in enumerate(rects):
        clipped = _clip(rect, window)
        if clipped:
            x0, y0, x1, y1 = clipped
            events.setdefault(x0, []).append((index, (y0, y1)))
            events.setdefault(x1, []).append((index, None))
    active = {}
    total = 0
    previous = None
    for x in sorted(events):
        if active:
            length = 0
            end = None
            for lo, hi in sorted(active.values()):
                if end is None or lo > end:
                    length += hi - lo
                    end = hi
                elif hi > end:
                    length += hi - end
                    end = hi
            total += (x - previous) * length
        for index, interval in events[x]:
            if interval is None:
                active.pop(index)
            else:
                active[index] = interval
        previous = x
    return total


class FillEngine:
    """Load a rules JSON path (or an in-memory JSON mapping) without caches.

    Parameters lie on GRID.1. Tile side: [METALn.1, smallest wide-space
    width threshold], inclusive (the rule uses strict >); a layer without
    wide-space rules uses PROJECT_TILE_MAX_NM. Gap: [METALn.2,
    PROJECT_GAP_MAX_NM]. Project maxima are algorithm policy, not tech values.
    """

    def __init__(self, rules=DEFAULT_RULES):
        if isinstance(rules, (str, Path)):
            rules = parse_strict_json(Path(rules).read_bytes(), "rules")
        if not isinstance(rules, dict) or not isinstance(rules.get("rules"), list):
            raise ValueError("rules: expected a rules list")
        self.rules = {}
        for rule in rules["rules"]:
            if not isinstance(rule, dict) or not isinstance(rule.get("id"), str):
                raise ValueError("rules: each rule needs an id")
            if rule["id"] in self.rules:
                raise ValueError(f"duplicate rule {rule['id']}")
            self.rules[rule["id"]] = rule
        grid = self._rule("GRID.1", "grid", "pm")
        val = grid.get("value")
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise ValueError("GRID.1: expected positive integer pm")
        self.grid_pm = val

    def _rule(self, rid, kind, unit, layer=None):
        rule = self.rules.get(rid)
        if rule is None:
            raise ValueError(f"missing required rule {rid}")
        if rule.get("kind") != kind or rule.get("unit") != unit:
            raise ValueError(f"{rid}: expected {kind} in {unit}")
        if not isinstance(rule.get("layers"), list) or (layer and layer not in rule["layers"]):
            raise ValueError(f"{rid}: missing layer {layer}")
        return rule

    def _units(self, value, name, positive=False):
        pm = _number(value, name) * 1000
        if pm != pm.to_integral_value() or pm % self.grid_pm:
            raise ValueError(f"{name}: off GRID.1")
        result = int(pm) // self.grid_pm
        if positive and result <= 0:
            raise ValueError(f"{name}: expected a positive length")
        return result

    def _config(self, layer):
        if not isinstance(layer, str) or layer not in {f"metal{i}" for i in range(1, 11)}:
            raise ValueError(f"unsupported fill layer {layer!r}; expected metal1–metal10")
        if layer not in self.rules["GRID.1"]["layers"]:
            raise ValueError(f"GRID.1: missing layer {layer}")
        prefix = layer.upper()
        width = self._rule(prefix + ".1", "width", "nm", layer)
        space = self._rule(prefix + ".2", "space", "nm", layer)
        width_u = self._units(width.get("value"), width["id"], True)
        space_u = self._units(space.get("value"), space["id"], True)
        spaces = []
        for rule in self.rules.values():
            if layer not in rule.get("layers", []) or rule.get("kind") not in ("space", "wide_space"):
                continue
            rid = rule["id"]
            if rule.get("unit") != "nm" or "relative_to" in rule:
                raise ValueError(f"{rid}: unsupported spacing semantics")
            value = self._units(rule.get("value"), rid, True)
            conditions = rule.get("conditions", {})
            if rule["kind"] == "wide_space":
                if set(conditions) != {"width_gt_nm", "length_gt_nm"}:
                    raise ValueError(f"{rid}: unsupported wide-space conditions")
                threshold = self._units(conditions["width_gt_nm"], rid, True)
                run = self._units(conditions["length_gt_nm"], rid, True)
                spaces.append((value, threshold, run))
            elif conditions:
                raise ValueError(f"{rid}: unsupported space conditions")
            else:
                space_u = max(space_u, value)
        if width.get("conditions") or "relative_to" in width:
            raise ValueError(f"{width['id']}: unsupported width semantics")
        minimum = self._rule("PRJ.DENSITY.1", "density_min", "percent", layer)
        maximum = self._rule("PRJ.DENSITY.2", "density_max", "percent", layer)
        for rule in (minimum, maximum):
            rid = rule["id"]
            val = rule.get("value")
            if isinstance(val, bool) or not isinstance(val, int) or not 0 <= val <= 100:
                raise ValueError(f"{rid}: expected integer percent in [0, 100]")
            if set(rule.get("conditions", {})) != {"window_nm", "step_nm"}:
                raise ValueError(f"{rid}: expected window_nm and step_nm")
            if not isinstance(rule.get("severity"), dict) or not rule["severity"]:
                raise ValueError(f"{rid}: missing severity per release")
            if any(not isinstance(k, str) or v not in ("warning", "error")
                   for k, v in rule["severity"].items()):
                raise ValueError(f"{rid}: unsupported severity per release")
        if minimum["value"] > maximum["value"]:
            raise ValueError("PRJ.DENSITY.1/PRJ.DENSITY.2: inverted limits")
        if minimum["conditions"] != maximum["conditions"]:
            raise ValueError("PRJ.DENSITY.1/PRJ.DENSITY.2: incompatible windows")
        window = self._units(minimum["conditions"]["window_nm"], "PRJ.DENSITY.1 window_nm", True)
        step = self._units(minimum["conditions"]["step_nm"], "PRJ.DENSITY.1 step_nm", True)
        if step > window:
            raise ValueError("PRJ.DENSITY.1: step_nm must not exceed window_nm")
        tile_max = min((threshold for _, threshold, _ in spaces),
                       default=self._units(PROJECT_TILE_MAX_NM, "project tile maximum", True))
        gap_max = self._units(PROJECT_GAP_MAX_NM, "project gap maximum", True)
        if tile_max < width_u or gap_max < space_u:
            raise ValueError(f"{prefix}.1/{prefix}.2: empty generator parameter range")
        return width_u, space_u, tile_max, gap_max, spaces, minimum, maximum, window, step

    def parameter_ranges(self, layer):
        lo, gap, hi, gap_hi, *_ = self._config(layer)
        return {"tile_nm": [_nm(lo, self.grid_pm), _nm(hi, self.grid_pm)],
                "gap_nm": [_nm(gap, self.grid_pm), _nm(gap_hi, self.grid_pm)],
                "grid_nm": _nm(1, self.grid_pm),
                "policy": "inclusive bounds; grid aligned; project maxima are generator policy"}

    def _rectangle(self, rect, name):
        if not isinstance(rect, (list, tuple)) or len(rect) != 4:
            raise ValueError(f"{name}: expected Manhattan rectangle [x0, y0, x1, y1]")
        out = tuple(self._units(value, name) for value in rect)
        if out[0] >= out[2] or out[1] >= out[3]:
            raise ValueError(f"{name}: expected positive Manhattan rectangle")
        return out

    def _inputs(self, rects, die):
        die = self._rectangle(die, "die")
        if not isinstance(rects, (list, tuple)):
            raise ValueError("rects: expected a sequence of rectangles")
        if len(rects) > MAX_INPUT_RECTS:
            raise ValueError(f"rects: exceeds resource limit {MAX_INPUT_RECTS}")
        return [self._rectangle(rect, f"rects[{i}]") for i, rect in enumerate(rects)], die

    @staticmethod
    def _starts(lo, hi, window, step):
        if hi - lo <= window:
            return [lo]
        final = hi - window
        count = (final - lo) // step + 1
        if count > MAX_WINDOWS:
            raise ValueError(f"density windows exceed resource limit {MAX_WINDOWS}")
        starts = list(range(lo, final + 1, step))
        if starts[-1] != final:
            starts.append(final)
        return starts

    def _windows(self, die, size, step):
        xs = self._starts(die[0], die[2], size, step)
        ys = self._starts(die[1], die[3], size, step)
        if len(xs) * len(ys) > MAX_WINDOWS:
            raise ValueError(f"density windows exceed resource limit {MAX_WINDOWS}")
        return [(x, y, min(x + size, die[2]), min(y + size, die[3]))
                for y in ys for x in xs]

    def _report(self, layer, windows, areas, minimum, maximum, initial=None):
        reports = []
        for i, (window, area) in enumerate(zip(windows, areas)):
            total = _area(window)
            below = area * 100 < total * minimum["value"]
            above = area * 100 > total * maximum["value"]
            entry = {"layer": layer, "window_nm": [_nm(v, self.grid_pm) for v in window],
                     "metal_area_nm2": area * self.grid_pm ** 2 / 1_000_000,
                     "fraction": area / total, "below_minimum": below,
                     "above_maximum": above,
                     "rules": [{"id": r["id"], "limit_percent": r["value"],
                                "severity": dict(r["severity"])} for r in (minimum, maximum)]}
            if initial is not None:
                entry["unfixable_by_fill"] = initial[i] * 100 > total * maximum["value"]
                entry["fill_status"] = ("unfixable_above_maximum" if entry["unfixable_by_fill"]
                                        else "below_minimum_no_admissible_grid_tile" if below
                                        else "minimum_reached")
            reports.append(entry)
        return reports

    def density(self, layer, rects, die):
        *_, minimum, maximum, size, step = self._config(layer)
        rects, die = self._inputs(rects, die)
        windows = self._windows(die, size, step)
        areas = [_union_area(rects, window) for window in windows]
        return self._report(layer, windows, areas, minimum, maximum)

    def fill(self, layer, rects, die, tile_nm, gap_nm, *, keepouts=()):
        """Return (new square rectangles, final density report).

        Row-major grid is anchored at the die lower-left. A tile is added only
        if it helps a deficient window and every intersected window remains
        <= maximum. Already overfull windows receive no fill. Once all windows
        intersecting a candidate meet minimum, that candidate is skipped;
        shared windows may gain metal while helping a deficient neighbour.

        Original-shape keepouts use the largest width-dependent spacing that
        could apply to either rectangle span. A parallel run cannot exceed
        the square tile side; longer strict run thresholds cannot apply.
        Square expansion also conservatively protects diagonal clearances.
        Tile side never exceeds the first strict wide-width threshold, so a
        regular grid with gap >= base spacing needs no tile-pair search.

        Exhausting the grid gives a maximal greedy result, not an optimal
        packing or proof that arbitrary free area can meet density. Residual
        lows include grid pitch, conservative keepouts, tile granularity and
        other windows' maximum constraints; they are explicitly reported.
        """
        lo, gap_lo, hi, gap_hi, spaces, minimum, maximum, size, step = self._config(layer)
        tile = self._units(tile_nm, "tile_nm", True)
        gap = self._units(gap_nm, "gap_nm", True)
        if not lo <= tile <= hi:
            raise ValueError(f"tile_nm: outside declared range {self.parameter_ranges(layer)['tile_nm']}")
        if not gap_lo <= gap <= gap_hi:
            raise ValueError(f"gap_nm: outside declared range {self.parameter_ranges(layer)['gap_nm']}")
        rects, die = self._inputs(rects, die)
        windows = self._windows(die, size, step)
        initial = [_union_area(rects, window) for window in windows]
        areas = initial.copy()
        totals = [_area(w) for w in windows]
        pitch = tile + gap
        nx = max(0, (die[2] - die[0] - tile) // pitch + 1)
        ny = max(0, (die[3] - die[1] - tile) // pitch + 1)
        if nx * ny > MAX_CANDIDATES:
            raise ValueError(f"fill candidate grid exceeds resource limit {MAX_CANDIDATES}")
        if not isinstance(keepouts, (list, tuple)):
            raise ValueError("keepouts: expected a sequence of rectangles")
        if len(keepouts) + len(rects) > MAX_INPUT_RECTS:
            raise ValueError("rectangles and keepouts exceed resource limit")
        blocks = [self._rectangle(r, "keepout") for r in keepouts]
        for rect in rects:
            span = max(rect[2] - rect[0], rect[3] - rect[1])
            clearance = max([gap_lo] + [s for s, threshold, run in spaces
                                      if span > threshold and tile > run])
            blocks.append((rect[0] - clearance, rect[1] - clearance,
                             rect[2] + clearance, rect[3] + clearance))
        # Convert blocked rectangles to candidate-index intervals. Exact strict
        # overlap preserves legal edge clearances and the original row order.
        events = {}
        for index, (left, bottom, right, top) in enumerate(blocks):
            first_col = max(0, (left - die[0] - tile) // pitch + 1)
            last_col = min(nx, -(-(right - die[0]) // pitch))
            first_row = max(0, (bottom - die[1] - tile) // pitch + 1)
            last_row = min(ny, -(-(top - die[1]) // pitch))
            if first_col < last_col and first_row < last_row:
                events.setdefault(first_row, []).append((index, (first_col, last_col)))
                events.setdefault(last_row, []).append((index, None))
        active = {}
        tiles = []
        for row in range(ny):
            for index, interval in events.get(row, ()):
                if interval is None:
                    active.pop(index)
                else:
                    active[index] = interval
            blocked = []
            for left, right in sorted(active.values()):
                if blocked and left <= blocked[-1][1]:
                    blocked[-1][1] = max(right, blocked[-1][1])
                else:
                    blocked.append([left, right])
            blocked_index = 0
            y = die[1] + row * pitch
            for col in range(nx):
                x = die[0] + col * pitch
                candidate = (x, y, x + tile, y + tile)
                while blocked_index < len(blocked) and col >= blocked[blocked_index][1]:
                    blocked_index += 1
                if blocked_index < len(blocked) and col >= blocked[blocked_index][0]:
                    continue
                touched = [(i, _area(hit)) for i, window in enumerate(windows)
                           if (hit := _clip(candidate, window)) is not None]
                if not any(areas[i] * 100 < totals[i] * minimum["value"] for i, _ in touched):
                    continue
                if any((areas[i] + added) * 100 > totals[i] * maximum["value"]
                       for i, added in touched):
                    continue
                tiles.append(candidate)
                for i, added in touched:
                    areas[i] += added
            if all(area * 100 >= total * minimum["value"] for area, total in zip(areas, totals)):
                break
        return ([[ _nm(v, self.grid_pm) for v in rect] for rect in tiles],
                self._report(layer, windows, areas, minimum, maximum, initial))


def parameter_ranges(layer, *, rules=DEFAULT_RULES):
    return FillEngine(rules).parameter_ranges(layer)


def density(layer, rects, die, *, rules=DEFAULT_RULES):
    return FillEngine(rules).density(layer, rects, die)


def fill(layer, rects, die, tile_nm, gap_nm, *, rules=DEFAULT_RULES, keepouts=()):
    return FillEngine(rules).fill(layer, rects, die, tile_nm, gap_nm, keepouts=keepouts)
