# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate guarded MOS circuits using the existing symbol and LVS contracts."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from copy import deepcopy
import json
import re
import tempfile

from generators.klayout import netlist_ref
from generators.symbols import generate as symbols
from generators.symbols.testbench import instance_line

ROOT = Path(__file__).resolve().parents[3]
# The parasitic-extraction qualification imports this fixed inventory.
NAMES = ("inv", "mirror", "ota5t")
DESIGN_NAMES = (*NAMES, "comparator")


def circuit_name(name):
    """Match the existing GDS writer's case-sensitive uppercase cell identity."""
    if not isinstance(name,str) or not netlist_ref.IDENT.fullmatch(name):
        raise ValueError("Invalid circuit name")
    return name.upper()


def specification(design):
    """Project design metadata onto the strict existing schema, without mutation."""
    if design.get("schema_version") != 1 or design.get("units") != "nm":
        raise ValueError("INVALID_DESIGN_SCHEMA_OR_UNITS")
    if not isinstance(design.get("pins"), list) or not design["pins"]:
        raise ValueError("INVALID_DESIGN_PINS")
    if len(set(design["pins"])) != len(design["pins"]):
        raise ValueError("DUPLICATE_PORT")
    spec = dict(schema_version=2, circuit=circuit_name(design["name"]),
                expected_nets=[[n] for n in design["nets"]],
                devices=[{k: deepcopy(d[k]) for k in
                          ("name", "device", "terminals", "parameters")}
                         for d in design["devices"]])
    # This is the parser's own strict validator, before any parser/LVS call.
    with tempfile.TemporaryDirectory(prefix="zpdk45-exa-ref-") as temp:
        path = Path(temp) / "circuit.json"
        path.write_text(netlist_ref.dumps(spec), encoding="utf-8")
        checked = netlist_ref.namespace()["load_reference"](path)
    if any(p not in design["nets"] for p in design["pins"]):
        raise ValueError("PORT_NOT_IN_NETS")
    if any(not re.fullmatch(r"M[A-Za-z0-9_]*", d["name"], re.I)
           for d in checked["devices"]):
        raise ValueError("MOS_INSTANCE_NAME_REQUIRED")
    used = {n for d in checked["devices"] for n in d["terminals"].values()}
    if used != set(design["nets"]):
        raise ValueError("UNUSED_DESIGN_NET")
    return checked


def render(design, root=ROOT):
    """Refuse all invalid inputs before creating any output file."""
    expected = specification(design)
    contracts = {c["name"]: c for c in symbols.contracts(root)}
    lines = ["* Generated circuit; guarded devices from the shared design source",
             ".subckt " + " ".join([expected["circuit"]] + design["pins"])]
    for device in expected["devices"]:
        contract = contracts.get(device["device"])
        if contract is None:
            raise ValueError("NO_SPICE_MODEL_IN_CONTRACT")
        # instance_line expands symbol()'s actual W/NF/L mapping.
        line = instance_line(contract, device["parameters"], root,
                             device["terminals"])
        lines.append("X" + device["name"] + line[len("X1"):])
    lines.extend([".ends " + expected["circuit"], ""])
    text = "\n".join(lines)
    actual, ignored = netlist_ref.parse(text, expected["circuit"], root)
    normalize = lambda s: (s["circuit"], sorted(tuple(n) for n in s["expected_nets"]), s["devices"])
    if ignored or normalize(actual) != normalize(expected):
        raise ValueError("ROUND_TRIP_MISMATCH")
    return text


def load(name, root=ROOT):
    if name not in DESIGN_NAMES:
        raise ValueError("UNKNOWN_DESIGN")
    return json.loads((Path(root) / "examples/analog/design" / (name + ".json")).read_text())


def generate(out, root=ROOT):
    contents = {name + ".spice": render(load(name, root), root) for name in DESIGN_NAMES}
    destination = Path(out)
    destination.mkdir(parents=True, exist_ok=True)
    for name, text in contents.items():
        (destination / name).write_text(text, encoding="utf-8")
    return contents


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    generate(args.out)


if __name__ == "__main__":
    main()
