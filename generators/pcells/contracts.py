"""Resolve the four thin-oxide MOS interfaces in a source tree or installed kit.

An HVT contract's interface_from inherits the core terminals (including the
external body tap), layout axes and core SPICE convention in devices/README.md.
Resolved W and L bounds and grids are in nm. SPICE w is the total width across
NF in metres, l is drawn length in metres, and m multiplies the instance once.
"""

import json
import re
from fractions import Fraction

from .hvt_rules import threshold_rules
from .tapvia import Inputs, ROOT


def _core(name, devices):
    visited = set()
    while "interface_from" in devices[name]:
        if name in visited:
            raise ValueError(f"Cyclic interface reference at {name}")
        visited.add(name)
        name = devices[name]["interface_from"]
        if name not in devices:
            raise ValueError(f"Unknown interface reference: {name}")
    return devices[name]


def _parameter(devices, name, key, grid_nm):
    """Follow both whole-interface and existing device/parameter references."""
    visited = set()
    while True:
        core = _core(name, devices)
        name = core["name"]
        if name in visited:
            raise ValueError(f"Cyclic parameter reference: {name}.{key}")
        visited.add(name)
        spec = core["parameters"][key]
        if "reference" not in spec:
            break
        ref = spec["reference"]
        if (set(spec) != {"reference"} or set(ref) != {"device", "parameter"}
                or ref["parameter"] != key or ref["device"] not in devices):
            raise ValueError(f"Invalid parameter reference: {name}.{key}")
        name = ref["device"]

    length = key in ("W", "L")
    expected = ("number", "nm", {"rule": "GRID.1"}) if length else ("integer", "count", 1)
    if (spec["type"], spec["unit"], spec["grid"]) != expected or isinstance(spec["grid"], bool):
        raise ValueError(f"Invalid type, unit or grid: {name}.{key}")
    grid = grid_nm if length else 1
    low, high = spec["min"], spec["max"]
    if (any(type(v) not in (int, float) or v <= 0 or Fraction(str(v)) % grid for v in (low, high))
            or high < low):
        raise ValueError(f"Invalid range: {name}.{key}")
    return {**spec, "grid": grid}


def load_contracts(root=ROOT):
    """Return MOS contracts keyed by public device name, with symbolic axes resolved."""
    inputs = Inputs(root)
    tech = threshold_rules(inputs)
    directory = inputs.root / "devices"
    devices = {}
    mos = []
    variants = set()
    for folder in (directory, directory / "hvt"):
        for path in sorted(folder.glob("*.json")):
            doc = json.loads(path.read_text())
            name = doc["name"]
            if name in devices or name != path.stem:
                raise ValueError(f"Duplicate device name or filename mismatch: {name}")
            devices[name] = doc
            if folder != directory:
                if (set(doc) != {"schema_version", "name", "interface_from", "threshold",
                                 "spice_model", "spice_wrapper"} or doc["schema_version"] != 1
                        or doc["threshold"] != "hvt"):
                    raise ValueError(f"Invalid HVT interface declaration: {name}")
                variants.add(name)
            if "spice_model" in doc:
                mos.append(name)

    names = set(devices) - set(mos)
    body_taps = {inputs.tap_layers(tap)["well"]: tap for tap in ("ptap", "ntap")}
    classes = set()
    result = {}
    for name in mos:
        doc = devices[name]
        core = _core(name, devices)
        if (core.get("spice_model") is None or core["width_semantics"] != "per_finger"
                or set(core["parameters"]) != {"W", "L", "NF", "M"}):
            raise ValueError(f"Expected core MOS interface for {name}")
        model = doc["spice_model"]
        wrapper = doc.get("spice_wrapper", model + "_x")
        public = {name, model, wrapper}
        if (names & public or wrapper in (name, model)
                or any(not re.fullmatch("[a-z][a-z0-9_]*", n) for n in public)):
            raise ValueError(f"Invalid or duplicate public MOS name: {name}, {model}, {wrapper}")
        names.update(public)

        terminals = core["terminals"]
        layers = core["layers"]
        if not (set(layers) | {t["layer"] for t in terminals}) <= tech.drawings.keys():
            raise ValueError(f"Unknown layer in {name}")
        if [t["name"] for t in terminals] != ["D", "G", "S", "B"]:
            raise ValueError(f"Invalid MOS terminals in {name}")
        well = terminals[-1]["layer"]
        implants = inputs.operands("implant", "OR") & set(layers)
        if (well not in body_taps or well not in layers or len(implants) != 1
                or set(layers) & set(tech.markers.values()) != {tech.markers["svt"]}):
            raise ValueError(f"Ambiguous core MOS layers in {name}")
        implant = implants.pop()
        threshold = doc.get("threshold", "svt")
        marker = tech.markers[threshold]
        key = (well, implant, marker)
        if key in classes:
            raise ValueError(f"Duplicate MOS class key: {key}")
        classes.add(key)
        result[name] = {
            "name": name, "core": core["name"], "threshold": threshold,
            "well": well, "implant": implant, "marker": marker, "class_key": key,
            "body_tap": body_taps[well],
            "layers": [marker if layer == tech.markers["svt"] else layer for layer in layers],
            "terminals": terminals, "range_policy": core["range_policy"],
            "parameters": {k: _parameter(devices, name, k, tech.grid_nm) for k in core["parameters"]},
            "width_semantics": core["width_semantics"], "spice_model": model, "spice_wrapper": wrapper,
            "spice": {"length_unit": "m", "w_factors": ("W", "NF"), "l_parameter": "L",
                      "metres_per_nm": 1e-9, "multiplier": "M",
                      "optional_junction_totals": ("as", "ad", "ps", "pd")},
        }
    parents = {result[name]["core"] for name in variants}
    if len(parents) != 2 or parents != set(mos) - variants:
        raise ValueError("Expected one HVT variant of each core MOS")
    return result
