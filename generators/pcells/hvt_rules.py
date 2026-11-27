"""Read the effective marker rules from a source tree or installed kit."""

import json
from dataclasses import dataclass
from fractions import Fraction

from .tapvia import Inputs, ROOT


@dataclass
class ThresholdRules:
    grid_nm: Fraction
    markers: dict          # threshold family -> physical layer name
    drawings: dict         # physical layer name -> (GDS layer, drawing datatype)
    rules: dict            # active rule ID -> rule in the base technology schema


def load_rules(root=ROOT):
    """Apply the explicit coverage replacement and retain every other base rule."""
    return effective_rules(Inputs(root))


def threshold_rules(inputs, extension=None):
    """Read only the thin-oxide rules used by the four core/HVT contracts."""
    if extension is None:
        extension = json.loads((inputs.root / "tech/hvt.json").read_text())
    if extension["schema_version"] != 1:
        raise ValueError("Unsupported threshold rule schema")
    drawings = {name: (layer["gds_layer"], layer["purposes"]["drawing"])
                for name, layer in inputs.layers.items()}
    markers = extension["markers"]
    if set(markers) != {"svt", "hvt"} or not set(markers.values()) <= drawings.keys():
        raise ValueError("Unknown threshold marker layer or family")
    svt, hvt = markers["svt"], markers["hvt"]
    if drawings[svt] == drawings[hvt]:
        raise ValueError("Threshold markers share a drawing layer")
    grid_nm = inputs.grid * inputs.dbu_nm
    if grid_nm <= 0 or inputs.grid.denominator != 1:
        raise ValueError("Invalid manufacturing grid")

    rules = {r["id"]: r for r in inputs.rules}
    if len(rules) != len(inputs.rules):
        raise ValueError("Duplicate base rule ID")
    known_layers = drawings.keys() | {row["name"] for row in inputs.derived}
    # Each kind has a different subject and comparison layer. In particular
    # spacing has two pairings, neither of which constrains two SVT regions.
    subjects = {"width": ([hvt], set()), "space": ([hvt], {svt, hvt}),
                "enclosure": ([hvt], {"gate"}),
                "whole_gate_single_marker": (["gate"], {svt, hvt})}
    _add_rules(extension, rules, subjects, known_layers, grid_nm, drawings, svt)
    return ThresholdRules(grid_nm, markers, drawings, rules)


def effective_rules(inputs, extensions=None):
    tech = threshold_rules(inputs, extensions["hvt.json"] if extensions is not None else None)
    oxide = (extensions["thkox.json"] if extensions is not None
             else json.loads((inputs.root / "tech/thkox.json").read_text()))
    rules, drawings = tech.rules, tech.drawings
    svt, hvt = tech.markers["svt"], tech.markers["hvt"]
    if oxide["schema_version"] != 1 or oxide["release"] != "1.2":
        raise ValueError("Unsupported thick-oxide rule file")
    marker = oxide["marker"]
    coverage = rules.get(oxide["extends"], {})
    if (coverage.get("kind") != "whole_gate_single_marker"
            or coverage["excluded_layers"] != [marker]
            or drawings[marker] in (drawings[svt], drawings[hvt])):
        raise ValueError("Invalid IO gate coverage exception")
    # The exception and its rule rows form one DRC policy. Keeping its
    # source here also preserves the original inputs for views using base rules.
    rules[oxide["extends"]] = dict(coverage, io_policy=oxide)
    subjects = {"width": ([marker], set()), "space": ([marker], {marker, svt, hvt}),
                "enclosure": ([marker], {"gate"}),
                "foreign_active_contact": ([marker], {"active", "ptap", "ntap"}),
                "own_well_containment": ([marker], {"pwell", "nwell"}),
                "axis_aligned_rectangle": ([marker], set()), "supported_drawing": ([marker], set())}
    known_layers = drawings.keys() | {row["name"] for row in inputs.derived}
    _add_rules(oxide, rules, subjects, known_layers, tech.grid_nm, drawings, svt)
    return tech


def _add_rules(extension, rules, subjects, known_layers, grid_nm, drawings, svt):
    seen = set()
    for rule in extension["rules"]:
        rid, kind = rule["id"], rule["kind"]
        if rid in rules or rid == "PRJ.VTG.1":
            raise ValueError(f"Duplicate rule ID: {rid}")
        if kind not in subjects or kind in seen:
            raise ValueError(f"Unexpected or repeated threshold rule kind: {kind}")
        seen.add(kind)
        layers, relative = rule["layers"], rule.get("relative_to", [])
        if not set(layers + relative) <= known_layers:
            raise ValueError(f"Unknown layer in {rid}")
        if (layers, set(relative)) != subjects[kind] or len(relative) != len(set(relative)):
            raise ValueError(f"Invalid layer scope for {rid}")
        provenance = rule.get("provenance", {})
        if provenance.get("class") != "PROJECT_VALUE" or not provenance.get("justification", "").strip():
            raise ValueError(f"Missing project reason for {rid}")
        if kind == "whole_gate_single_marker":
            if (rule.get("supersedes") != "PRJ.VTG.1" or "PRJ.VTG.1" not in rules
                    or rule.get("other_marker_overlap_allowed") is not False
                    or rule["value"] is not None or rule["unit"] is not None):
                raise ValueError(f"Invalid coverage replacement: {rid}")
            if (rule.get("device_markers") != {"var_nmos": svt}
                    or rule.get("excluded_layers") != ["thkox"] or "thkox" not in drawings):
                raise ValueError(f"Invalid varactor marker or thick-oxide exclusion: {rid}")
            del rules[rule["supersedes"]]
        elif kind in ("foreign_active_contact", "own_well_containment", "axis_aligned_rectangle", "supported_drawing"):
            if kind == "supported_drawing":
                forms = rule["drawing_forms"]
                required = subjects["space"][1] | {"nimplant", "pimplant", "pwell", "nwell", "active", "poly"}
                if (set(forms["layers"]) != required or forms["database_unit"] != "kit"
                        or forms["array_origins_and_pitches"] != "database_grid"
                        or forms["path_outline"] != "exact_database_grid_polygon"
                        or forms.get("plain_path") != {"extensions": "nonnegative", "repeated_points_allowed": False,
                                                       "turns_back_allowed": False, "minimum_segment_length": "path_width"}
                        or forms["absolute_path_width_allowed"] is not False
                        or forms["absolute_flags_allowed"] is not False or forms["mirror_allowed"] is not True
                        or forms["magnification"] != 1 or forms["rotation_step_degrees"] != 90):
                    raise ValueError(f"Unsupported IO drawing policy for {rid}")
            if rule["value"] is not None or rule["unit"] is not None or "supersedes" in rule:
                raise ValueError(f"Expected a geometric restriction for {rid}")
        else:
            value = rule["value"]
            if (rule["unit"] != "nm" or type(value) not in (int, float)
                    or value <= 0 or Fraction(str(value)) % grid_nm or "supersedes" in rule):
                raise ValueError(f"Expected a positive on-grid dimension in nm for {rid}")
        rules[rid] = rule
    if seen != subjects.keys():
        raise ValueError("Incomplete threshold rules")
