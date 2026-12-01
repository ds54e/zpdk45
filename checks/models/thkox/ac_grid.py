# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Expand the declared loaded AC samples and validate their signed DC bias."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from itertools import product
import json
from math import ceil, tau
from pathlib import Path
from random import Random
from typing import NamedTuple

from checks.models.thkox import criteria

ROOT = Path(__file__).resolve().parents[3]
DECLARATION = "devices/thkox/ac_range.json"


class Refusal(ValueError):
    """An unsupported loaded AC request."""


class ComparisonKey(NamedTuple):
    wrapper: str
    W_nm: Decimal
    L_nm: int
    NF: int
    M: int
    body: str
    VDS_V: Decimal
    VSB_V: Decimal
    total_uA: int
    frequency_Hz: int


@dataclass(frozen=True)
class DrainLoad:
    resistance_ohm: Decimal
    capacitance_F: Decimal
    return_DC_V: Decimal

    def admittance(self, frequency_Hz):
        return complex(1 / self.resistance_ohm, tau * frequency_Hz * float(self.capacitance_F))

    def deembed_YDD(self, loaded_YDD, frequency_Hz):
        return loaded_YDD - self.admittance(frequency_Hz)


@dataclass(frozen=True)
class OperatingPoint:
    comparison_key: ComparisonKey
    temperature_C: int
    use: str
    N: int
    drive_budget_uA: Decimal
    sign: int
    rail: str
    body_V: Decimal
    gate_end_VGS_V: Decimal
    drain_load: DrainLoad

    @property
    def key(self):
        return self.temperature_C, self.comparison_key

    @property
    def unit_uA(self):
        return Fraction(self.comparison_key.total_uA, self.N)

    @property
    def signed_total_uA(self):
        return self.sign * self.comparison_key.total_uA

    @property
    def signed_unit_uA(self):
        return self.sign * self.unit_uA

    @property
    def nets(self):
        return _nets(self.comparison_key.body, self.rail)

    def terminal_volts(self, VGS_V):
        return _terminal_volts(self.body_V, self.comparison_key.VDS_V, self.comparison_key.VSB_V, VGS_V)

    def validate_settled_bias(self, contract, bounds, nets, volts):
        """Validate the recorded re-bias against this row before AC excitation."""
        key = self.comparison_key
        if contract["spice_wrapper"] != key.wrapper:
            raise Refusal("BIAS.device: settled bias must use the row's guarded wrapper")
        actual = validate_bias(contract, bounds, key.body, nets, volts)
        if (actual["VDS_V"], actual["VSB_V"]) != (key.VDS_V, key.VSB_V):
            raise Refusal("BIAS.sample: settled VDS and VSB must match the declared tuple")
        if not 0 <= self.sign * actual["VGS_V"] <= self.sign * self.gate_end_VGS_V:
            raise Refusal("BIAS.window: settled VGS outside the declared gate bracket")
        return actual

    def require_current_bracket(self, off_ID_uA, upper_ID_uA):
        """Use signed, per-unit DC readings from this temperature's gate window."""
        low, high = (self.sign * criteria.number(v) for v in (off_ID_uA, upper_ID_uA))
        if not low < self.unit_uA < high:
            raise Refusal(f"BANK.reach: {self.key} does not bracket {self.signed_unit_uA} uA per unit"
                          f" with N={self.N}")


def validate_bias(contract, bounds, body_mode, nets, volts):
    """Check signed voltages and connected nets together at one DC point.

    Terminal voltages are absolute, referred to ground. VSB = 0 denotes
    zero source offset from the assigned body rail for either polarity.
    """
    if nets.keys() != set("DGSB") or volts.keys() != set("DGSB"):
        raise Refusal("BIAS.pins: expected D, G, S and B nets and voltages")
    if not all(isinstance(net, str) and net.strip() for net in nets.values()):
        raise Refusal("BIAS.rails: all four terminal nets must be connected")
    bias = contract["bench"]
    rail = contract["layout"]["source_and_body_net"]
    rails = {"ground", "VDDIO"}
    d, g, s, b = (criteria.number(volts[pin]) for pin in "DGSB")
    if nets["B"] != rail or b != criteria.number(bias["source_and_body_V"]):
        raise Refusal(f"BIAS.rails: B must be fixed to {rail}")
    if body_mode == "tied":
        if nets["S"] != rail or s != b:
            raise Refusal("BIAS.rails: tied S and B require the same rail and voltage")
        dedicated = (nets["D"], nets["G"])
    elif body_mode == "separate":
        dedicated = (nets["D"], nets["G"], nets["S"])
    else:
        raise Refusal(f"BIAS.layout: unsupported body option {body_mode!r}")
    if len(set(dedicated)) != len(dedicated) or rails.intersection(dedicated):
        raise Refusal("BIAS.rails: driven terminals require distinct non-rail nets")

    voltages = dict(VSB_V=s-b, VDS_V=d-s, VDB_V=d-b, VGB_V=g-b, VGS_V=g-s, VGD_V=g-d)
    # As in the loaded DC audit, the gate can extend toward the body rail
    # past VGS = 0. The joint VGB interval limits its other end.
    sign = 1 if contract["polarity"] == "nmos" else -1
    gs_limit = max(map(abs, map(criteria.number, bias["VGS_V"])))
    intervals = {**bounds, "VDS_V": bias["VDS_V"], "VGD_V": bias["VGD_V"],
                 "VGS_V": sorted((-voltages["VSB_V"], sign * gs_limit))}
    for term, value in voltages.items():
        lo, hi = map(criteria.number, intervals[term])
        if not lo <= value <= hi:
            raise Refusal(f"BIAS.{term[:-2]}: {term[:-2]}={value.normalize():f} V outside the signed loaded bounds")
    supply = criteria.number(bias["supply_V"])
    if any(v < 0 or v > supply for v in (d, g, s, b)):
        raise Refusal("BIAS.rails: terminal voltage outside the supply rails")
    return voltages


def _nets(body, rail):
    return dict(D="drain", G="gate", S=rail if body == "tied" else "source", B=rail)


def _terminal_volts(body_V, vds, vsb, vgs):
    source = body_V + vsb
    return dict(D=source + vds, G=source + criteria.number(vgs), S=source, B=body_V)


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


def read_grid(root=ROOT):
    """Load and expand the AC supplement and the contracts it references."""
    declaration = _read(root / DECLARATION)
    contracts = {name: _read(root / device["contract"]) for name, device in declaration["devices"].items()}
    refs = declaration["references"]
    return expand_grid(declaration, contracts, _read(root / refs["layout_option"]),
                       _read(root / refs["loaded_range"]), _read(root / refs["grid"]))


def _distinct(values, label):
    if len(set(values)) != len(values):
        raise Refusal(f"KEY.duplicate: repeated {label} in the operating grid")


def _geometry(geometry, contracts, rules):
    fit = criteria.number(geometry["width_fit_nm"])
    holdout = criteria.number(geometry["width_holdout_nm"])
    interior = geometry["interior"]
    widths = (fit, holdout, *map(criteria.number, interior["widths_nm"]))
    lengths = geometry["lengths_nm"]
    _distinct(widths, "W")
    _distinct(lengths, "L")
    for count in ("NF", "M"):
        if type(geometry[count]) is not int or geometry[count] != 1:
            raise Refusal(f"GEOMETRY.{count}: each guarded X instance requires {count}=1")
    for contract in contracts.values():
        parameters = contract["parameters"]
        for w, length in product(widths, lengths):
            try:
                criteria.validate_geometry(contract, dict(W=w, L=length, NF=1, M=1), rules)
            except ValueError as exc:
                raise Refusal(f"GEOMETRY.{exc}") from exc
        if (fit, holdout) != (parameters["W"]["min"], parameters["W"]["max"]):
            raise Refusal("GEOMETRY.W: fit and holdout widths must be the contract endpoints")
        if set(lengths) != set(parameters["L"]["values"]):
            raise Refusal("GEOMETRY.L: all discrete contract lengths are required")
    grid_rule, = (r for r in rules["rules"] if r["id"] == "GRID.1")
    step = criteria.number(grid_rule["value"]) / 1000
    choices = [fit + i * step for i in range(1, int((holdout - fit) / step))]
    if (not widths[2:] or len(widths[2:]) > len(choices)
            or tuple(sorted(Random(interior["seed"]).sample(choices, len(widths[2:])))) != widths[2:]):
        raise Refusal("GEOMETRY.W: interior widths must match the seeded GRID.1 sample")
    return widths, lengths


def _bank(profile, currents):
    budget = criteria.number(profile.get("budget_uA", 0))
    counts = profile.get("N", {})
    if budget <= 0:
        raise Refusal("BANK.budget: positive per-unit drive budget required")
    for total in currents:
        count = counts.get(str(total))
        if type(count) is not int or count != ceil(Fraction(total) / Fraction(budget)):
            raise Refusal(f"BANK.count: {total} uA requires the frozen N from its per-unit drive budget")
        yield total, count, budget
    if counts.keys() != {str(total) for total in currents}:
        raise Refusal("BANK.count: unexpected current in the frozen bank inventory")


def _fixture(declaration):
    load = declaration["drain_load"]
    if (load["topology"], load["reference_plane"], load["return"], load["subtract_from"]) != (
            "parallel R and C", "DUT drain port", "ideal AC ground", "YDD"):
        raise Refusal("LOAD.port: require parallel R and C at the DUT drain port for YDD subtraction")
    fixture = DrainLoad(*(criteria.number(load[field]) for field in
                          ("resistance_ohm", "capacitance_F", "return_DC_V")))
    if fixture.resistance_ohm <= 0 or fixture.capacitance_F <= 0:
        raise Refusal("LOAD.values: resistance and shunt capacitance must be positive")
    return fixture


def _check_observables(observables):
    directions = {"gm": ("G", "D"), "gds": ("D", "D"), "Cgs": ("S", "G"),
                  "Cgd": ("D", "G"), "Cdb": ("D", "B")}
    if observables.keys() != directions.keys():
        raise Refusal("OBSERVABLE.inventory: expected gm, gds, Cgs, Cgd and Cdb")
    for name, (drive, sense) in directions.items():
        spec = observables[name]
        entry = f"Y{sense}{drive}"
        conductance = name in {"gm", "gds"}
        extract = f"Re({entry})" if conductance else f"-Im({entry})/omega"
        if (spec.get("drive"), spec.get("sense"), spec.get("extract")) != (drive, sense, extract):
            raise Refusal(f"OBSERVABLE.{name}: require {sense}<-{drive} using {extract}")
        if (set(spec.get("ac_clamps", [])) != set("DGSB") - {drive}
                or spec.get("unit") != ("S" if conductance else "F")
                or (conductance and spec.get("expected_sign") != "positive")):
            raise Refusal(f"OBSERVABLE.{name}: invalid clamps, unit or sign convention")
    cdb = observables["Cdb"]
    if cdb.get("off_reference") != {
            "VGS_V": 0, "match": ["instance", "VDS", "VSB", "VDB", "temperature", "frequency"]}:
        raise Refusal("OBSERVABLE.Cdb: require the matched same-instance VGS=0 reference")
    for field in ("intrinsic_body_charge", "reverse_direction"):
        note = cdb.get(field)
        if not isinstance(note, str) or not note.strip():
            raise Refusal(f"OBSERVABLE.Cdb: require non-empty {field} text")


def _bias_inventory(seen, contract, bounds, drains, modes):
    sign = 1 if contract["polarity"] == "nmos" else -1
    lo, hi = map(criteria.number, bounds["VSB_V"])
    limit = hi if sign == 1 else lo
    interior = {vsb for _, _, vsb in seen if 0 < sign * vsb < abs(limit)}
    if len(interior) != 1:
        raise Refusal("BIAS.inventory: require one interior reverse VSB")
    db_lo, db_hi = map(criteria.number, bounds["VDB_V"])
    wanted = {(body, sign * drain, vsb)
              for body, drain, vsb in product(modes, drains, {0, limit, *interior})
              if (body == "separate" or vsb == 0) and db_lo <= sign * drain + vsb <= db_hi}
    if seen != wanted:
        raise Refusal("BIAS.inventory: require all jointly legal tied and separate drain/body samples")


def expand_grid(declaration, contracts, layout, loaded_range, rules):
    """Validate the declarations and return immutable rows in deterministic order."""
    if (declaration.get("schema_version"), declaration.get("release"), declaration.get("mode")) != (
            1, "1.3", "loaded settled AC"):
        raise Refusal("AC.schema: expected the release 1.3 loaded AC supplement")
    frequency = declaration["frequency"]
    if frequency.get("mode") != "discrete" or frequency.get("interpolation") is not False:
        raise Refusal("FREQUENCY.discrete: continuous interpolation is unsupported")
    frequencies = frequency["samples_Hz"]
    currents = declaration["currents_uA"]
    for axis, label in ((frequencies, "frequency"), (currents, "total current")):
        _distinct(axis, label)
        if not axis or any(type(value) is not int or value <= 0 for value in axis):
            raise Refusal(f"AC.samples: positive integer {label} samples required")
    temperatures = declaration["temperatures_C"]
    if temperatures != {"fit": 25, "nominal": 27}:
        raise Refusal("TEMPERATURE.pair: require both 25 C fit and 27 C nominal samples")
    _check_observables(declaration["observables"])
    load = _fixture(declaration)

    criteria.validate_classes(contracts.values())
    devices = declaration["devices"]
    loaded = loaded_range["devices"]
    modes = [layout["default"], *layout["options"]]
    if (devices.keys() != contracts.keys() or devices.keys() != loaded.keys()
            or devices.keys() != set(layout["bases"])
            or {c["polarity"] for c in contracts.values()} != {"nmos", "pmos"}):
        raise Refusal("AC.devices: require both device contracts, loaded bounds and layout bases")
    if modes != ["tied", "separate"] or layout["unit"] != {
            "wells": 1, "transistor_islands": 1, "contacted_taps": 1,
            "B": "tap metal1", "parallel_connections": "metal"}:
        raise Refusal("BIAS.layout: require both body options and separately wired isolated units")
    widths, lengths = _geometry(declaration["geometry"], contracts, rules)
    fit, holdout, *_ = widths
    drains = list(map(criteria.number, declaration["drain_magnitudes_V"]))
    _distinct(drains, "drain magnitude")
    gate = declaration["gate_window"]
    gate_end = criteria.number(gate["end_abs_VGB_V"])
    if gate["start_VGS_V"] != 0:
        raise Refusal("BIAS.window: gate bracket must start at VGS=0")

    rows = []
    for name, device in devices.items():
        contract, bounds = contracts[name], loaded[name]
        bias = contract["bench"]
        sign = 1 if contract["polarity"] == "nmos" else -1
        rail = contract["layout"]["source_and_body_net"]
        body_V = criteria.number(bias["source_and_body_V"])
        if not 0 <= load.return_DC_V <= criteria.number(bias["supply_V"]):
            raise Refusal("LOAD.rails: drain-load return must be within the DC rails")
        seen = set()
        for sample in device["biases"]:
            vds, vsb = (criteria.number(sample[k]) for k in ("VDS_V", "VSB_V"))
            upper = sign * gate_end - vsb
            for body in sample["body_modes"]:
                site = body, vds, vsb
                if site in seen:
                    raise Refusal("KEY.duplicate: repeated body and bias tuple in the operating grid")
                seen.add(site)
                for vgs in (0, upper):
                    validate_bias(contract, bounds, body, _nets(body, rail),
                                  _terminal_volts(body_V, vds, vsb, vgs))
                if sign * upper <= 0:
                    raise Refusal("BIAS.window: gate bracket must extend beyond VGS=0")
                for length in lengths:
                    profile = sample.get("banks", {}).get(str(length), {})
                    for (total, count, budget), width, f, t in product(
                            _bank(profile, currents), widths, frequencies, sorted(temperatures.values())):
                        key = ComparisonKey(contract["spice_wrapper"], width, length, 1, 1, body,
                                            vds, vsb, total, f)
                        use = "holdout" if width == holdout else "check"
                        if width == fit:
                            use = "fit" if t == temperatures["fit"] else "nominal"
                        rows.append(OperatingPoint(key, t, use, count, budget, sign, rail, body_V, upper, load))
        _bias_inventory(seen, contract, bounds, drains, modes)
    _distinct([point.key for point in rows], "operating key")
    return tuple(rows)
