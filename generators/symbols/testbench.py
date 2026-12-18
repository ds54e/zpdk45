# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Deterministic device benches with finite-data and broad project response bounds."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from decimal import Decimal
import json
from pathlib import Path, PureWindowsPath
import re

from generators.klayout import release

from .generate import ROOT, contracts, library_interfaces, number, specifications, symbol
from .bounds import response_bound

# Project values for bench conditions; these are not fitted targets.
CONDITIONS = {
    "temperature_c": {"value": 27, "citation": "project bench conditions: all conditions"},
    "vbs_v": {"value": 0, "citation": "project bench conditions: conventions"},
    "linear_vds_v": {"value": 0.05, "citation": "project bench conditions: Vth,lin"},
    "saturation_vds_v": {"value": 1, "citation": "project bench conditions: Vth,sat, SS, Ioff, Ion"},
    "ion_vgs_v": {"value": 1, "citation": "project bench conditions: Ion"},
    "ioff_vgs_v": {"value": 0, "citation": "project bench conditions: Ioff"},
    "short_nm": {"value": [1000, 50, 1], "citation": "project bench conditions: Geometry, NF"},
    "long_nm": {"value": [1000, 1000, 1], "citation": "project bench conditions: Geometry, NF"},
}
SAMPLING_LABEL = "project bench sampling; not a target value, target or measurement definition"
BENCH_SAMPLING = {
    "vgs_grid_v": {"value": [0, 1, 0.01], "label": SAMPLING_LABEL},
    "vds_grid_v": {"value": [0, 1, 0.01], "label": SAMPLING_LABEL},
    "family_vgs_v": {"value": [0.4, 0.6, 0.8, 1], "label": SAMPLING_LABEL},
    "multi_finger_nm": {"value": [500, 50, 2], "label": SAMPLING_LABEL},
}
BENCHES = ("id_vgs_linear", "id_vgs_saturation", "id_vds_family")
NETS = {"D": "d", "G": "g", "S": "s", "B": "b"}


def validate_attribution(conditions=None, sampling=None):
    conditions = CONDITIONS if conditions is None else conditions
    sampling = BENCH_SAMPLING if sampling is None else sampling
    def finite(value):
        if isinstance(value, list):
            return bool(value) and all(finite(v) for v in value)
        return (not isinstance(value, bool) and isinstance(value, (int, float, Decimal))
                and Decimal(str(value)).is_finite())
    for entry in conditions.values():
        if not finite(entry.get("value")) or "project bench conditions" not in entry.get("citation", ""):
            raise ValueError("Condition lacks finite value or section citation")
    for entry in sampling.values():
        if (not finite(entry.get("value")) or entry.get("label") != SAMPLING_LABEL
                or "citation" in entry):
            raise ValueError("sampling attribution defect")


def library_path(value):
    value = str(value)
    if (not value or Path(value).is_absolute() or PureWindowsPath(value).is_absolute()
            or ".." in value.replace("\\", "/").split("/")
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", value)):
        raise ValueError("library must be a plain relative path without traversal")
    return value


def validated_values(contract, values, root=ROOT):
    specs = specifications(contract, root)
    if set(values) != set(specs):
        raise ValueError("parameter mismatch")
    for name, spec in specs.items():
        value = values[name]
        if spec["type"] == "enum":
            if not isinstance(value, str) or value not in spec["values"]:
                raise ValueError("invalid enum")
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
                raise ValueError("non-numeric geometry")
            v = Decimal(str(value))
            if (not v.is_finite() or not spec["min"] <= v <= spec["max"]
                    or ("values" in spec and v not in spec["values"])
                    or v % spec["grid"]
                    or (spec["type"] == "integer" and v != v.to_integral_value())):
                raise ValueError("out-of-range, off-grid or fractional geometry")
    return specs


def instance_line(contract, values, root=ROOT, nets=None):
    """Expand symbol()'s actual format; no second parameter mapping."""
    validated_values(contract, values, root)
    nets = NETS if nets is None else nets
    pins = [t["name"] for t in contract["terminals"]]
    if set(pins) != set(nets) or len(pins) != len(nets):
        raise ValueError("terminal mismatch")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", v) for v in nets.values()):
        raise ValueError("invalid net")
    fmt = re.search(r'^format="([^"\n]+)"$', symbol(contract, root), re.M).group(1)
    fmt = fmt.replace("@pinlist", " ".join(nets[p] for p in pins)).replace("@name", "X1")
    fmt = re.sub(r"@([A-Za-z_][A-Za-z_0-9]*)",
                 lambda m: values[m[1]] if isinstance(values[m[1]], str) else number(values[m[1]]), fmt)
    fmt = fmt.replace(r"\\\\*", "*")  # Xschem's escaped token terminator.
    def multiply(match):
        result = Decimal(1)
        for factor in match[1].split("*"):
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:e-[0-9]+)?", factor):
                raise ValueError("unsupported symbol expression")
            result *= Decimal(factor)
        return number(result)
    fmt = re.sub(r"'([^']*)'", multiply, fmt)
    if any(c in fmt for c in "{}'@\n\r"):
        raise ValueError("unexpanded format")
    return fmt


def geometries(contract, root=ROOT):
    specs = specifications(contract, root)
    defaults = {k: s["values"][0] if s["type"] == "enum" else s["min"] for k, s in specs.items()}
    result = {}
    for label, triple in [("short", CONDITIONS["short_nm"]["value"]),
                          ("long", CONDITIONS["long_nm"]["value"]),
                          ("minimum", [specs[k]["min"] for k in ("W", "L", "NF")]),
                          ("nf2", BENCH_SAMPLING["multi_finger_nm"]["value"]),
                          ("maximum", [specs[k]["max"] for k in ("W", "L", "NF")])]:
        values = dict(defaults, **dict(zip(("W", "L", "NF"), triple)))
        validated_values(contract, values, root)
        result[label] = values
    return result


def deck(contract, values, bench, library, section, root=ROOT):
    validate_attribution()
    library = library_path(library)
    if section != "tt":
        raise ValueError("only tt is in bench scope")
    if bench not in BENCHES:
        raise ValueError("unknown bench")
    # The initial baseline supports these declared MOS polarities only.
    sign = {"nfet_core": 1, "pfet_core": -1}.get(contract["name"])
    if sign is None:
        raise ValueError("unsupported MOS polarity")
    line = instance_line(contract, values, root)
    family = bench == "id_vds_family"
    grid = BENCH_SAMPLING["vds_grid_v" if family else "vgs_grid_v"]["value"]
    gates = BENCH_SAMPLING["family_vgs_v"]["value"] if family else [None]
    drain = CONDITIONS["linear_vds_v" if bench == "id_vgs_linear" else "saturation_vds_v"]["value"]
    sweeps = []
    lines = ["* zpdk45 finite-data bench; no model-performance assessment",
             f".lib {library} {section}", f".temp {number(CONDITIONS['temperature_c']['value'])}",
             line, f"VD d 0 {number(sign * drain)}", "VG g 0 0", "VS s 0 0", "VB b 0 0",
             ".control", "set noaskquit", "set wr_singlescale", "set wr_vecnames", "set numdgt=17"]
    for i, gate in enumerate(gates):
        if family:
            lines.append("alter VG " + number(sign * gate))
        axis = "VD" if family else "VG"
        signed_grid = [number(sign * v) for v in grid]
        lines += ["dc " + axis + " " + " ".join(signed_grid),
                  "let vg_out = v(g)", "let vd_out = v(d)",
                  "let id_out = abs(vd#branch)", "let is_out = abs(vs#branch)",
                  "let ig_out = abs(vg#branch)",
                  f"wrdata sweep{i}.dat vg_out vd_out id_out is_out ig_out"]
        sweeps.append({"file": f"sweep{i}.dat", "axis": axis, "grid_v": [float(v) for v in signed_grid],
                       "points": 101, "fixed_v": float(sign * (gate if family else drain))})
    lines += ["quit 0", ".endc", ".end", ""]
    metadata = {"contract": contract["name"], "model": contract["spice_model"] + "_x",
                "geometry": {k: float(v) if not isinstance(v, str) else v for k, v in values.items()},
                "bench": bench, "section": section, "temperature_c": CONDITIONS["temperature_c"]["value"],
                "vbs_v": CONDITIONS["vbs_v"]["value"], "sign": sign, "sweeps": sweeps,
                "instance_line": line, "currents": ["abs(Id)", "abs(Is)", "abs(Ig)"],
                "current_unit": "A", "terminal_convention": "project bench conditions: positive into terminal; report magnitudes",
                "sampling_label": SAMPLING_LABEL}
    metadata['response_bound'] = response_bound(metadata, root)
    return "\n".join(lines), metadata


def generate(out, library, section="tt", root=ROOT, library_file=None):
    """Validate everything before writing. library is relative to simulator cwd.

    library_file is an explicit author-side names-only fixture or a local copy;
    omitted, library is resolved from cwd (never from an implicit model-card path).
    """
    validate_attribution()
    library = library_path(library)
    sections = library_interfaces(Path(library) if library_file is None else Path(library_file))
    if section not in sections or section != "tt":
        raise ValueError("unknown or out-of-scope section")
    cs = [c for c in contracts(root) if c.get("threshold", "svt") == "svt"]
    if not cs or not {c["spice_model"] + "_x" for c in cs} <= sections[section]["subckts"].keys():
        raise ValueError("section lacks guarded contract models")
    contents, manifest = {}, []
    for contract in cs:
        for label, values in geometries(contract, root).items():
            for bench in BENCHES:
                name = f"{contract['name']}__{label}__{bench}.cir"
                text, meta = deck(contract, values, bench, library, section, root)
                contents[name] = text
                manifest.append(dict(meta, file=name, geometry_label=label))
    dest = Path(out) / "libs.tech/ngspice/testbench/zpdk45"
    dest.mkdir(parents=True, exist_ok=True)
    for name, text in contents.items():
        (dest / name).write_text(text, encoding="utf-8")
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2, allow_nan=False) + "\n")
    return dest


def passive_deck(contract, values, library, section, root=ROOT, *, selected=None):
    """Project sampling at 27 C, including the low-bias intrinsic diode sweep from 6.0.

    Acceptance includes finite, nonnegative magnitudes on the specified grid
    and a broad contract-derived response bound, not electrical target scoring.
    """
    from . import generate as symbols
    from .schematic import validated_values
    validated_values(contract, values, root)
    library = library_path(library)
    if not symbols.IDENT.fullmatch(section):
        raise ValueError('invalid section')
    name = contract['name']
    if name not in ('res_poly', 'cap_mom', 'dio_np', 'dio_pn', 'var_nmos', 'ind_spiral'):
        raise ValueError('no passive bench for contract')
    nets = {t['name']: n for t, n in zip(contract['terminals'], ('a', 'b'))}
    params = dict(values)
    if 'connections' in contract:
        params['bottom'] = symbols.metal_indices(contract)[params['bottom']]
    line = 'X1 ' + ' '.join(nets[t['name']] for t in contract['terminals']) + ' ' + name
    line += ''.join(' ' + k + '=' + number(v) for k, v in params.items())
    capacitor = name in ('cap_mom', 'var_nmos')
    intrinsic = False
    if name in ('dio_np', 'dio_pn'):
        if selected is None:
            selected = release.kit_version(Path(root)/'tech')
        intrinsic = selected >= (6, 0)
    axis = 'frequency' if capacitor else 'v-sweep'
    # Project sampling for the bare junction, with 100 intervals as in the other benches.
    grid = ([1, 1000000, 9999.99] if capacitor else
            [0, 0.5, 0.005] if intrinsic else [0, 1, .01])
    analysis = 'ac lin 101 1 1000000' if capacitor else 'dc VD ' + ' '.join(map(number, grid))
    quantity = 'real(imag(-vd#branch)/(2*pi*frequency))' if capacitor else 'abs(vd#branch)'
    lines = ['* zpdk45 passive finite-data bench; project sampling',
             f'.lib {library} {section}', '.temp 27', line,
             'VD a 0 0 AC 1', 'VB b 0 0', '.control', 'set noaskquit',
             'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17', analysis,
             'let value_out = ' + quantity, 'wrdata sweep0.dat value_out',
             'quit 0', '.endc', '.end', '']
    metadata = dict(contract=name, model=name, geometry=values, bench='ac_capacitance' if capacitor else 'dc_current',
                    section=section, instance_line=line, temperature_c=27,
                    sampling_label=SAMPLING_LABEL, sweeps=[dict(file='sweep0.dat', axis=axis,
                    grid_v=grid, points=101)])
    if intrinsic:
        lines[0] = '* zpdk45 intrinsic-junction-only smoke bench; project sampling'
        metadata['device_scope'] = 'intrinsic junction only'
    metadata['response_bound'] = response_bound(metadata, root)
    return '\n'.join(lines), metadata


def all_benches(root=ROOT, *, selected=None):
    """Thirty guarded typical MOS decks and both sizes of every passive section."""
    from . import generate as symbols
    from .schematic import cases
    libraries = symbols.discover(root)
    typical = next((lib for lib, sections in libraries.items()
                    if sections.get('tt', {}).get('family') == 'X-form MOS'
                    and sections['tt']['threshold'] == 'svt'), None)
    if typical is None:
        raise ValueError('no guarded typical section')
    records = []
    for contract in (c for c in contracts(root) if c.get("threshold", "svt") == "svt"):
        for label, values in geometries(contract, root).items():
            for bench in BENCHES:
                text, meta = deck(contract, values, bench, typical, 'tt', root)
                records.append((text, dict(meta, library=typical, values=values,
                                          geometry_label=label, flavor='X', nets=NETS)))
    cs = symbols.all_contracts(root)
    for case in cases(root):
        for record in case['instances']:
            if record['flavor'] != 'passive':
                continue
            contract = cs[record['contract']]
            text, meta = passive_deck(contract, record['values'], case['library'], case['section'],
                                      root, selected=selected)
            records.append((text, dict(meta, library=case['library'], values=record['values'],
                                      geometry_label=record['geometry_label'], flavor='passive',
                                      nets={t['name']: n for t, n in zip(contract['terminals'], ('a', 'b'))})))
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--library", required=True)
    parser.add_argument("--section", default="tt")
    args = parser.parse_args()
    generate(args.out, args.library, args.section)


if __name__ == "__main__":
    main()
