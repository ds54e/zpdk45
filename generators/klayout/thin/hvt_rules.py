# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Resolve the installed threshold rules for a kit with only core gate oxides."""
from dataclasses import dataclass
from fractions import Fraction
import json

from .tapvia import Inputs, ROOT


@dataclass
class ThresholdRules:
    grid_nm: Fraction
    markers: dict
    drawings: dict
    rules: dict


def threshold_rules(inputs, extension=None):
    if extension is None:
        extension = json.loads((inputs.root / "tech/hvt.json").read_text())
    markers = extension["markers"]
    drawings = {name: (layer["gds_layer"], layer["purposes"]["drawing"])
                for name, layer in inputs.layers.items()}
    if (extension["schema_version"] != 1 or set(markers) != {"hvt", "svt"}
            or not set(markers.values()) <= drawings.keys()
            or len({drawings[name] for name in markers.values()}) != 2):
        raise ValueError("Invalid threshold marker layers or schema")
    grid = inputs.grid * inputs.dbu_nm
    if grid <= 0 or inputs.grid.denominator != 1:
        raise ValueError("Invalid manufacturing grid")
    rules = {row["id"]: row for row in inputs.rules}
    if len(rules) != len(inputs.rules):
        raise ValueError("Duplicate base rule ID")
    svt, hvt = markers["svt"], markers["hvt"]
    gate = "gate"
    if gate not in {row["name"] for row in inputs.derived}:
        raise ValueError("Missing derived gate")
    scopes = {"width": ([hvt], []), "space": ([hvt], sorted([hvt, svt])),
              "enclosure": ([hvt], [gate]), "whole_gate_single_marker": ([gate], sorted([hvt, svt]))}
    for row in extension["rules"]:
        kind, rid = row["kind"], row["id"]
        if (rid in rules or rid == "PRJ.VTG.1"
                or scopes.pop(kind, None) != (row["layers"], sorted(row.get("relative_to", [])))):
            raise ValueError(f"Invalid threshold rule or layers: {rid}")
        provenance = row.get("provenance", {})
        if provenance.get("class") != "PROJECT_VALUE" or not provenance.get("justification", "").strip():
            raise ValueError(f"Missing project reason for {rid}")
        if kind == "whole_gate_single_marker":
            if (row.get("supersedes") != "PRJ.VTG.1" or row["supersedes"] not in rules
                    or row.get("other_marker_overlap_allowed") is not False
                    or row["value"] is not None or row["unit"] is not None
                    or row.get("device_markers") != {"var_nmos": svt} or row.get("excluded_layers") != []):
                raise ValueError(f"Invalid coverage replacement: {rid}")
            del rules[row["supersedes"]]
        elif (row.get("unit") != "nm" or type(row["value"]) not in (float, int)
              or row["value"] <= 0 or Fraction(str(row["value"])) % grid or "supersedes" in row):
            raise ValueError(f"Expected a positive on-grid dimension in nm for {rid}")
        rules[rid] = row
    if scopes:
        raise ValueError("Incomplete threshold rules")
    return ThresholdRules(grid, markers, drawings, rules)


def effective_rules(inputs, extensions=None):
    return threshold_rules(inputs, extensions["hvt.json"] if extensions is not None else None)


def load_rules(root=ROOT):
    return threshold_rules(Inputs(root))
