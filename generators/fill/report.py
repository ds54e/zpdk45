# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Print deterministic JSON for a rectangle layout; see README.md in this package."""

import argparse
import json
from pathlib import Path
import sys

# Namespace package: never create a file directly under generators/.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()
from generators.fill import DEFAULT_RULES, FillEngine  # noqa: E402


def _decode_layout(text):
    repeated_name = None

    def decode_object(pairs):
        nonlocal repeated_name
        repeated_name = None
        obj = {}
        for name, value in pairs:
            if repeated_name is None and name in obj:
                repeated_name = name
            obj[name] = value
        return obj

    layout = json.loads(text, object_pairs_hook=decode_object)
    # The hook visits the root object after all its nested objects.
    if isinstance(layout, dict) and repeated_name is not None:
        raise ValueError(f"layout: repeated field {repeated_name!r}")
    return layout


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layout", type=Path)
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    args = parser.parse_args(argv)
    try:
        doc = _decode_layout(args.layout.read_text())
        if not isinstance(doc, dict) or set(doc) - {"layer", "rects", "die", "tile_nm", "gap_nm"}:
            raise ValueError("layout: expected layer, rects, die and optional tile_nm/gap_nm")
        if not {"layer", "rects", "die"} <= set(doc):
            raise ValueError("layout: missing layer, rects or die")
        if ("tile_nm" in doc) != ("gap_nm" in doc):
            raise ValueError("layout: tile_nm and gap_nm must be supplied together")
        engine = FillEngine(args.rules)
        before = engine.density(doc["layer"], doc["rects"], doc["die"])
        tiles, after = [], before
        if "tile_nm" in doc:
            tiles, after = engine.fill(doc["layer"], doc["rects"], doc["die"], doc["tile_nm"], doc["gap_nm"])
        result = {"scope": "geometry_only", "layer": doc["layer"],
                  "parameter_ranges": engine.parameter_ranges(doc["layer"]),
                  "before": before, "fill_rects_nm": tiles, "after": after}
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
        return 0
    except (ValueError, OSError, TypeError) as exc:
        parser.exit(2, f"report: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
