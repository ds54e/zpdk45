# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Validate every device contract and symbolic physical dependency."""

import copy
import json
import itertools
import random
import unittest
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_inputs():
    layers = json.loads((ROOT / "tech/layers.json").read_text())
    rules = json.loads((ROOT / "tech/rules.json").read_text())["rules"]
    return ({r["name"] for r in layers["layers"]}, {r["id"]: r for r in rules},
            {r["name"]: r["expression"] for r in layers["derived"]})


def resolve(bound, rules, metals=None):
    """Independent contract interpretation, not the generator's resolver."""
    if type(bound) in (int, float):
        return Fraction(str(bound))
    if isinstance(bound, dict) and set(bound) == {"rule"}:
        rule = rules[bound["rule"]]
        assert rule["unit"] in ("nm", "pm")
        return Fraction(rule["value"], 1000 if rule["unit"] == "pm" else 1)
    def value(kind, layer, relative=None):
        matches = [r["value"] for r in rules.values() if r["kind"] == kind and layer in r["layers"]
                   and (relative is None or relative in r.get("relative_to", []))]
        assert len(matches) == 1
        return matches[0]
    if bound == {"mom_minimum": True}:
        assert metals is not None and len(metals) >= 2
        layers = [f"metal{i}" for i in metals]
        lows, highs = [], []
        for i, layer in enumerate(layers):
            cuts = [f"via{j}" for j in (metals[i]-1, metals[i]) if metals[0] <= j < metals[-1]]
            margin = max((r["value"] for r in rules.values()
                          if r["kind"] in ("enclosure", "enclosure_two_opposite_sides")
                          and layer in r["layers"] and set(cuts) & set(r.get("relative_to", []))), default=0)
            size = max(value("cut_size", cut) for cut in cuts)
            lows.append(-margin)
            highs.append(max(size+margin, -margin+value("width", layer)))
        height = max(highs)-min(lows)
        clearance = max([*(value("space", layer) for layer in layers),
                         *(r["value"] for r in rules.values() if r["kind"] == "wide_space"
                           and set(layers) & set(r["layers"])
                           and height > r["conditions"]["width_gt_nm"])])
        return clearance + max(value("width", layer) for layer in layers)
    if bound == {"tap_reach_maximum": True}:
        reach = resolve({'rule': 'PRJ.WELL.TAP.1'}, rules)
        gap = max(resolve({'rule': key}, rules) for key in ('ACTIVE.2', 'IMPLANT.4'))
        grid = resolve({'rule': 'GRID.1'}, rules)
        return 2*(reach-gap) // grid * grid
    assert bound == {"tap_minimum": True}
    return max(value("width", "active"), value("cut_size", "contact") +
               2 * max(value("enclosure", "active", "contact"), rules["IMPLANT.2"]["value"]))


def tap_layers(kind, layers, derived):
    """Independent interpretation of technology-defined tap body operands."""
    terms = derived[kind].split(" AND ")
    operands = set(terms)
    wells = operands.intersection(derived["well"].split(" OR "))
    implants = operands.intersection(derived["implant"].split(" OR "))
    assert len(terms) == len(operands) == 3 and operands <= set(layers)
    assert len(wells) == len(implants) == 1
    assert operands == {"active"} | wells | implants
    return {"well": wells.pop(), "implant": implants.pop()}


def validate_mom_terminal_layers(terminals, bottoms, connections):
    names = [terminal["name"] for terminal in terminals]
    for name in ("A", "B"):
        count = names.count(name)
        assert count == 1, f"cap_mom requires exactly one terminal {name}, found {count}"
    assert len(names) == 2, f"cap_mom expected only terminals A and B, found {names!r}"

    for bottom in bottoms:
        for top in connections[bottom]:
            selection = {"bottom": bottom, "top": top}
            for terminal in terminals:
                name = terminal["name"]
                if "layer" in terminal:
                    layer = terminal["layer"]
                else:
                    parameter = terminal.get("layer_parameter")
                    assert parameter in selection, (
                        f"cap_mom terminal {name} uses unknown layer parameter {parameter!r}"
                    )
                    layer = terminal.get("layer_prefix", "") + str(selection[parameter])
                assert layer == bottom, (
                    f"cap_mom terminal {name} resolves to {layer} for stack "
                    f"{bottom}-metal{top}, expected {bottom}"
                )


def validate(device, stem, layers, rules, derived):
    common = {"schema_version", "name", "description", "terminals", "parameters", "layers", "range_policy"}
    assert common <= set(device) <= common | {"connections", "spice_model", "width_semantics"}
    assert type(device["schema_version"]) is int and device["schema_version"] == 1
    assert device["name"] == stem
    for key in ("description", "range_policy"):
        assert isinstance(device[key], str) and device[key]
    used = device["layers"]
    assert used and len(used) == len(set(used)) and set(used) <= layers
    specs = device["parameters"]
    assert isinstance(specs, dict) and specs
    for parameter, spec in specs.items():
        for field in ('min', 'max', 'grid'):
            bound = spec.get(field)
            if isinstance(bound, dict) and 'tap_reach_maximum' in bound:
                assert set(bound) == {'tap_reach_maximum'} and bound['tap_reach_maximum'] is True
                assert stem in ('dio_np', 'dio_pn') and parameter == 'W' and field == 'max'
        if "reference" in spec:
            assert stem == "var_nmos" and set(spec) == {"reference"}
            ref = spec["reference"]
            assert set(ref) == {"device", "parameter"} and ref["device"] == "nfet_core"
            assert ref["parameter"] in ("W", "L", "NF")
            target = json.loads((ROOT / "devices/nfet_core.json").read_text())
            spec = target["parameters"][ref["parameter"]]
        if spec["type"] == "enum":
            assert set(spec) == {"type", "unit", "values"} and spec["unit"] is None
            values = spec["values"]
            assert values and len(values) == len(set(values))
            assert all(type(v) is str and v for v in values)
        else:
            assert set(spec) == {"type", "unit", "min", "max", "grid"}
            assert spec["type"] in ("integer", "number")
            assert spec["unit"] in ("nm", "count", "metal_index")
            contexts = [None]
            if spec['min'] == {'mom_minimum': True}:
                assert stem == 'cap_mom'
                contexts = [tuple(range(int(bottom[5:]), top+1))
                            for bottom, tops in device['connections'].items() for top in tops]
            low, high, grid = (resolve(spec[k], rules, contexts[0]) for k in ("min", "max", "grid"))
            for context in contexts:
                minimum = resolve(spec['min'], rules, context)
                assert 0 < minimum <= high and not minimum % grid
            assert 0 < low <= high and grid > 0 and not low % grid and not high % grid
            if spec["type"] == "integer":
                assert all(Fraction(v).denominator == 1 for v in (low, high, grid))
            else:
                assert spec["unit"] == "nm" and spec["grid"] == {"rule": "GRID.1"}
    if stem == "var_nmos":
        assert specs == {k: {"reference": {"device": "nfet_core", "parameter": k}} for k in ("W", "L", "NF")}
    terminals = device["terminals"]
    if stem == "cap_mom":
        validate_mom_terminal_layers(terminals, specs["bottom"]["values"], device["connections"])
    assert terminals and len({t["name"] for t in terminals}) == len(terminals)
    for terminal in terminals:
        assert terminal["name"] and terminal["role"]
        if "layer" in terminal:
            assert set(terminal) == {"name", "role", "layer"} and terminal["layer"] in used
        else:
            assert set(terminal) <= {"name", "role", "layer_parameter", "layer_prefix"}
            spec = specs[terminal["layer_parameter"]]
            choices = spec.get("values") or range(int(resolve(spec["min"], rules)), int(resolve(spec["max"], rules)) + 1)
            assert all(terminal.get("layer_prefix", "") + str(v) in used for v in choices)
    if stem in ("tap", "guard_ring"):
        for kind in specs["kind"]["values"]:
            variant = tap_layers(kind, layers, derived)
            assert {"active", *variant.values()} <= set(used)
    if stem in ("nfet_core", "pfet_core"):
        assert type(device.get("width_semantics")) is str
        assert device["width_semantics"] == "per_finger"
        assert device["spice_model"] == stem
        assert [t["name"] for t in terminals] == ["D", "G", "S", "B"]
        assert "vtg" in used
    else:
        assert "spice_model" not in device
        assert "width_semantics" not in device
    if stem == 'cap_mom':
        assert set(specs) == {'bottom', 'top', 'fingers', 'L'}
        assert device['connections'] == {f'metal{i}': list(range(i+1, 6)) for i in range(1, 5)}
        assert specs['L']['min'] == {'mom_minimum': True}
        assert set(used) == {*(f'metal{i}' for i in range(1, 6)),
                             *(f'via{i}' for i in range(1, 5)), 'momcap'}
    if stem in ('dio_np', 'dio_pn'):
        assert set(specs) == {'W', 'L'}
        assert all(v['min'] == {'tap_minimum': True} for v in specs.values())
        assert specs['W']['max'] == {'tap_reach_maximum': True}
        assert specs['L']['max'] == 100000
        assert all(t['layer'] == 'metal1' for t in terminals)
        terminal_names = [t["name"] for t in terminals]
        assert terminal_names == ["A", "K"], (
            f"{stem} terminal order is {terminal_names!r}, expected ['A', 'K']"
        )
    if stem == "via_stack":
        assert isinstance(device.get("connections"), dict), "via_stack connections must be a map"
    if "connections" in device:
        connections = device["connections"]
        assert set(connections) == set(specs["bottom"]["values"])
        for bottom, tops in connections.items():
            assert bottom in used and tops and len(set(tops)) == len(tops)
            assert all(type(t) is int and resolve(specs["top"]["min"], rules) <= t <= resolve(specs["top"]["max"], rules)
                       and f"metal{t}" in used for t in tops)
        if stem == "via_stack":
            highest_metal = int(resolve(specs["top"]["max"], rules))
            expected_connections = {
                "active": {1},
                "poly": {1},
                "metal1": set(range(2, highest_metal + 1)),
            }
            assert {bottom: set(tops) for bottom, tops in connections.items()} == expected_connections, (
                "via_stack connections must match the contact and metal stack policy"
            )


class DeviceContractsTest(unittest.TestCase):
    def test_all_entries(self):
        layers, rules, derived = load_inputs()
        entries = sorted((ROOT / "devices").glob("*.json"))
        self.assertTrue(entries)
        for path in entries:
            with self.subTest(device=path.stem):
                validate(json.loads(path.read_text()), path.stem, layers, rules, derived)

    def test_mom_terminal_layers(self):
        inputs = load_inputs()
        original = json.loads((ROOT / "devices/cap_mom.json").read_text())
        validate(original, "cap_mom", *inputs)

        fixed_a = copy.deepcopy(original)
        terminal_a = next(terminal for terminal in fixed_a["terminals"] if terminal["name"] == "A")
        del terminal_a["layer_parameter"]
        terminal_a["layer"] = "metal1"

        upper_b = copy.deepcopy(original)
        terminal_b = next(terminal for terminal in upper_b["terminals"] if terminal["name"] == "B")
        terminal_b.update(layer_parameter="top", layer_prefix="metal")

        missing_b = copy.deepcopy(original)
        missing_b["terminals"] = [terminal for terminal in missing_b["terminals"] if terminal["name"] != "B"]

        bottoms = original["parameters"]["bottom"]["values"]
        connections = original["connections"]
        for name, bad in (("A", fixed_a), ("B", upper_b)):
            with self.subTest(terminal=name):
                with self.assertRaises(AssertionError) as error:
                    validate(bad, "cap_mom", *inputs)
                expected = []
                for bottom in bottoms:
                    for top in connections[bottom]:
                        layer = "metal1" if name == "A" else f"metal{top}"
                        if layer != bottom:
                            expected.append(
                                f"cap_mom terminal {name} resolves to {layer} for stack "
                                f"{bottom}-metal{top}, expected {bottom}"
                            )
                self.assertIn(str(error.exception), expected)

        with self.assertRaisesRegex(AssertionError, "cap_mom requires exactly one terminal B, found 0"):
            validate(missing_b, "cap_mom", *inputs)

    def test_diode_terminal_order_negative_controls(self):
        inputs = load_inputs()
        for name in ("dio_np", "dio_pn"):
            with self.subTest(device=name):
                original = json.loads((ROOT / f"devices/{name}.json").read_text())
                validate(original, name, *inputs)
                reversed_order = copy.deepcopy(original)
                reversed_order["terminals"].reverse()
                missing_cathode = copy.deepcopy(original)
                missing_cathode["terminals"].pop()

                for mutation, bad, observed_order in (
                    ("reversed order", reversed_order, ["K", "A"]),
                    ("missing cathode", missing_cathode, ["A"]),
                ):
                    with self.subTest(mutation=mutation):
                        with self.assertRaises(AssertionError) as error:
                            validate(bad, name, *inputs)
                        self.assertEqual(
                            str(error.exception),
                            f"{name} terminal order is {observed_order!r}, expected ['A', 'K']",
                        )

    def test_via_stack_connections(self):
        inputs = load_inputs()
        original = json.loads((ROOT / "devices/via_stack.json").read_text())
        validate(original, "via_stack", *inputs)
        reversed_destinations = copy.deepcopy(original)
        reversed_destinations["connections"]["metal1"].reverse()
        validate(reversed_destinations, "via_stack", *inputs)

        missing_map = copy.deepcopy(original)
        del missing_map["connections"]
        same_layer = copy.deepcopy(original)
        same_layer["connections"]["metal1"].append(1)
        contact_above_metal1 = copy.deepcopy(original)
        contact_above_metal1["connections"]["active"].append(2)
        missing_interior = copy.deepcopy(original)
        metal1_tops = missing_interior["connections"]["metal1"]
        metal1_tops.remove(sorted(metal1_tops)[1])

        for mutation, bad in (
            ("missing map", missing_map),
            ("same-layer stack", same_layer),
            ("contact above metal1", contact_above_metal1),
            ("missing interior destination", missing_interior),
        ):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(AssertionError, "via_stack connections"):
                validate(bad, "via_stack", *inputs)

    def test_width_semantics_negative_controls(self):
        layers, rules, derived = load_inputs()
        for name in ('nfet_core', 'pfet_core'):
            original = json.loads((ROOT / f'devices/{name}.json').read_text())
            for value in (None, 'total', 'other', 1, True, [], {}):
                bad = copy.deepcopy(original)
                bad['width_semantics'] = value
                with self.subTest(name=name, value=value), self.assertRaises(AssertionError):
                    validate(bad, name, layers, rules, derived)
            del original['width_semantics']
            with self.assertRaises(AssertionError):
                validate(original, name, layers, rules, derived)
        for path in sorted((ROOT / 'devices').glob('*.json')):
            if path.stem in ('nfet_core', 'pfet_core'):
                continue
            bad = json.loads(path.read_text())
            bad['width_semantics'] = 'per_finger'
            with self.subTest(name=path.stem), self.assertRaises(AssertionError):
                validate(bad, path.stem, layers, rules, derived)


    def test_passive_reference_negative_controls(self):
        layers, rules, derived = load_inputs()
        original = json.loads((ROOT / "devices/var_nmos.json").read_text())
        for reference in ({"device": "pfet_core", "parameter": "W"},
                          {"device": "nfet_core", "parameter": "M"},
                          {"device": "nfet_core", "parameter": "L"}):
            bad = copy.deepcopy(original)
            bad["parameters"]["W"] = {"reference": reference}
            with self.assertRaises(AssertionError):
                validate(bad, "var_nmos", layers, rules, derived)

    def test_passive_bound_negative_controls(self):
        layers, rules, derived = load_inputs()
        original = json.loads((ROOT / 'devices/cap_mom.json').read_text())
        for mutation in ('unknown_minimum', 'missing_connection', 'unknown_via', 'missing_marker', 'missing_via'):
            bad = copy.deepcopy(original)
            if mutation == 'unknown_minimum':
                bad['parameters']['L']['min'] = {'unknown_minimum': True}
            elif mutation == 'missing_connection':
                bad['connections']['metal1'].remove(5)
            elif mutation == 'missing_marker':
                bad['layers'].remove('momcap')
            elif mutation == 'missing_via':
                bad['layers'].remove('via4')
            else:
                bad['layers'].append('undefined_via')
            with self.assertRaises((AssertionError, KeyError)):
                validate(bad, 'cap_mom', layers, rules, derived)

    def test_tap_reach_symbolic_context_negative_controls(self):
        layers,rules,derived=load_inputs()
        for name in ('dio_np','dio_pn','res_poly','cap_mom','tap','nfet_core'):
            original=json.loads((ROOT/f'devices/{name}.json').read_text())
            for key,spec in original['parameters'].items():
                if spec.get('type') not in ('number','integer'):continue
                for field in ('min','max','grid'):
                    if name in ('dio_np','dio_pn') and key=='W' and field=='max':continue
                    bad=copy.deepcopy(original)
                    bad['parameters'][key][field]={'tap_reach_maximum':True}
                    with self.subTest(name=name,key=key,field=field),self.assertRaises(AssertionError):
                        validate(bad,name,layers,rules,derived)
        for value in (False,1,None):
            bad=json.loads((ROOT/'devices/dio_np.json').read_text())
            bad['parameters']['W']['max']={'tap_reach_maximum':value}
            with self.assertRaises(AssertionError):validate(bad,'dio_np',layers,rules,derived)

    def test_mos_model_negative_control(self):
        layers, rules, derived = load_inputs()
        bad = json.loads((ROOT / "devices/nfet_core.json").read_text())
        bad["spice_model"] = "pfet_core"
        with self.assertRaises(AssertionError):
            validate(bad, "nfet_core", layers, rules, derived)

    def test_contract_negative_controls(self):
        layers, rules, derived = load_inputs()
        original = json.loads((ROOT / "devices/tap.json").read_text())
        for mutation in ("unknown_layer", "inverted_range", "unknown_rule", "duplicate_terminal", "duplicated_tap_mapping"):
            bad = copy.deepcopy(original)
            if mutation == "unknown_layer":
                bad["layers"].append("undefined_layer")
            elif mutation == "inverted_range":
                bad["parameters"]["W"]["max"] = 0
            elif mutation == "unknown_rule":
                bad["parameters"]["W"]["grid"] = {"rule": "UNDEFINED"}
            elif mutation == "duplicate_terminal":
                bad["terminals"] *= 2
            else:
                bad["variants"] = {"ntap": {"well": "nwell", "implant": "pimplant"}}
            with self.subTest(mutation=mutation), self.assertRaises((AssertionError, KeyError)):
                validate(bad, "tap", layers, rules, derived)
