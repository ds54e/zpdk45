# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the routed SRAM controller evidence contract without EDA tools."""

from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks.digital.sram_ctrl.v15_route_physical_contract import SramCtrlRoutePhysicalVerdict, verify


MASTER = "ZPDK45_SRAM_8X2"
PINS = ["CLK", "CS", "WE", "A[2]", "A[1]", "A[0]", "DIN[1]", "DIN[0]", "DOUT[1]", "DOUT[0]", "VDD", "VSS"]
INPUTS = PINS[:8]
SUPPLIES = ("VDD", "VSS")
INSTANCE = "memory"
RUN = "route-run-a"
STAGES = {
    "route": ("rtl", "constraints", "synth_json", "cts_odb", "power_odb", "routed_odb",
              "routed_def", "merged_gds", "routed_verilog"),
    "drc": ("merged_gds",),
    "lvs": ("merged_gds", "intended_cdl"),
    "scoreboard": ("routed_verilog", "scoreboard_bench"),
}
SRAM_LIBRARY = "libs.ref/zpdk45_sram"
INSTALLED = {
    "macro_lef": f"{SRAM_LIBRARY}/lef/{MASTER}.lef",
    "macro_gds": f"{SRAM_LIBRARY}/gds/{MASTER}.gds",
    "macro_cdl": f"{SRAM_LIBRARY}/cdl/{MASTER}.cdl",
    "macro_model": f"{SRAM_LIBRARY}/verilog/{MASTER}.v",
    "macro_blackbox": f"{SRAM_LIBRARY}/verilog/{MASTER}_blackbox.v",
    "macro_contract": f"{SRAM_LIBRARY}/macro.json",
    "std_lef": "libs.ref/zpdk45_std/lef/zpdk45_std.lef",
    "std_cdl": "libs.ref/zpdk45_std/cdl/zpdk45_std.cdl",
    "std_model": "libs.ref/zpdk45_std/verilog/zpdk45_std.v",
    "tech_lef": "libs.tech/lef/zpdk45.tech.lef",
    "rc": "libs.tech/openroad/rc.tcl",
    "drc_deck": "libs.tech/klayout/drc/zpdk45.drc",
    "lvs_deck": "libs.tech/klayout/lvs/zpdk45_lvs.rb",
}
SPACING = "METAL1.2"
DENSITY = "PRJ.DENSITY.1"
OTHER_DENSITY = "PRJ.DENSITY.2"
DELETE = object()


def digest(text):
    return sha256(text.encode("ascii")).hexdigest()


def replace(root, path, value):
    for key in path[:-1]:
        root = root[key]
    if value is DELETE:
        del root[path[-1]]
    else:
        root[path[-1]] = value


def cell(master, pins, inputs):
    return {"master": master, "pins": pins, "inputs": list(inputs)}


def evidence():
    installed = {role: {"path": path, "sha256": digest(path)} for role, path in INSTALLED.items()}
    abstract = digest("installed LEF terminals")
    abstract_geometry = digest("installed LEF geometry")
    geometry, terminals = digest("installed GDS geometry"), digest("installed GDS terminals")
    outline, origin = ["22.5", "17.5"], ["12.30", "24.60"]
    sides = {pin: "left" if pin in INPUTS else "right" for pin in PINS[:-2]}
    words = [0, 1, 3, 2, 2, 3, 1, 0, 3, 0, 2, 1, 1, 2, 0, 3]
    anchor = {
        "schema": 1, "run_id": RUN, "kit_release": "1.5",
        "tool_lock_sha256": sha256((ROOT / "env/tools.lock.json").read_bytes()).hexdigest(),
        "installed": installed, "artifacts": {role: digest(role) for roles in STAGES.values() for role in roles},
        "report_sha256": {},
        "expected": {
            "macro_instance": INSTANCE, "outline_um": outline, "origin_um": origin, "grid_um": "0.005",
            "orientations": ["N", "FN"], "access_sides": sides, "abstract_terminals_sha256": abstract,
            "abstract_geometry_sha256": abstract_geometry,
            "gds_geometry_sha256": geometry, "gds_terminals_sha256": terminals, "clock_source": "clk",
            "clock_drivers": {"CLKBUF_X2": {"resistance_ohm": "125.125", "capacitance_ff": "3.50"}},
            "drc_rules": {SPACING: "error", "PRJ.WELL.TAP.1": "error", DENSITY: "density", OTHER_DENSITY: "density"},
            "scoreboard_words": words,
        },
    }
    placement = {
        "instance": INSTANCE, "master": MASTER, "shapes": 48, "outline_um": list(outline), "origin_um": list(origin),
        "orientation": "N", "terminals_sha256": abstract, "geometry_sha256": abstract_geometry,
        "fixed": True, "legal": True,
    }
    ports = {name: "input" for name in ("clk", "select", "we", "a[2]", "a[1]", "a[0]", "data[1]", "data[0]")}
    ports.update({"q[1]": "output", "q[0]": "output"})
    macro_nets = ["clk", "select", "we", "a[2]", "a[1]", "a[0]", "latched_d1", "data[0]", "q[1]", "q[0]",
                  "VDD", "VSS"]
    synth = {
        "ports": ports,
        "cells": {
            INSTANCE: cell(MASTER, dict(zip(PINS, macro_nets, strict=True)), INPUTS),
            "write_ff": cell("DFF_X1", {"CLK": "clk", "D": "data[1]", "Q": "latched_d1"}, ("CLK", "D")),
        },
    }
    cts = deepcopy(synth)
    cts["cells"].update({
        "cts_memory": cell("CLKBUF_X2", {"A": "clk", "Y": "memory_clk"}, ("A",)),
        "cts_logic": cell("CLKBUF_X1", {"A": "clk", "Y": "logic_clk"}, ("A",)),
    })
    cts["cells"][INSTANCE]["pins"]["CLK"] = "memory_clk"
    cts["cells"]["write_ff"]["pins"]["CLK"] = "logic_clk"
    routed = deepcopy(cts)
    routed["cells"]["row_tap"] = cell("TAPCELL_X1", {"VDD": "VDD", "VSS": "VSS"}, ())
    gds = {key: deepcopy(value) for key, value in placement.items() if key not in {"fixed", "legal"}}
    gds.update(shapes=1783, geometry_sha256=geometry, terminals_sha256=terminals)
    reference_nets = ["memory_clk", *macro_nets[1:]]
    observations = {
        "route": {
            "odb": placement, "def": deepcopy(placement), "gds": gds, "synthesized": synth, "post_cts": cts,
            "routed": routed, "access": {pin: {"side": side, "connected": True} for pin, side in sides.items()},
            "channel_obstructions": {"left": 0, "right": 0},
            "pg": {rail: {"row_rails": 8, "connected_row_rails": 8, "macro_rails": 1, "connected_macro_rails": 1,
                          "straps": 2, "vias": 4} for rail in SUPPLIES},
            "clock": {"driver": "cts_memory", "net": "memory_clk", "propagated": True, "rc_model": "high_rc",
                      "wire_rc": {"resistance_ohm": "125.124", "capacitance_ff": "3.49"}},
            "unwired_nets": 0, "router_violations": 0, "antenna_violations": 0,
        },
        "drc": {"markers": {SPACING: 0, "PRJ.WELL.TAP.1": 0, DENSITY: 2, OTHER_DENSITY: 1}},
        "lvs": {
            "mode": "expanded", "matched": True, "layout_mos": 294, "reference_mos": 294, "black_boxes": [],
            "reference_terminals": list(PINS), "reference_nodes": [*reference_nets, "clk", "logic_clk"],
            "reference_macro_nets": reference_nets, "leaf": None,
            "reference_leaf_sha256": installed["macro_cdl"]["sha256"],
        },
        "scoreboard": {"words": list(words)},
    }
    return anchor, observations


class Evidence:
    def __init__(self):
        anchor, self.observations = evidence()
        self.bundle = {
            "anchor": anchor, "reports": {},
            "receipts": {
                stage: {"run_id": anchor["run_id"], "exit_code": 0, "tool_lock_sha256": anchor["tool_lock_sha256"],
                        "installed": deepcopy(anchor["installed"]),
                        "inputs": {role: anchor["artifacts"][role] for role in roles}}
                for stage, roles in STAGES.items()
            },
        }
        self.seal()

    @property
    def anchor(self):
        return self.bundle["anchor"]

    def document(self, stage):
        receipt = {key: value for key, value in self.bundle["receipts"][stage].items() if key != "report_sha256"}
        binding = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("ascii")
        return {"schema": 1, "stage": stage, "run_id": self.anchor["run_id"], "observations": self.observations[stage],
                "receipt_context_sha256": sha256(binding).hexdigest()}

    def set_report(self, stage, raw, *, anchor=True):
        self.bundle["reports"][stage] = raw
        self.bundle["receipts"][stage]["report_sha256"] = sha256(raw).hexdigest()
        if anchor:
            self.anchor["report_sha256"][stage] = sha256(raw).hexdigest()

    def seal(self, *, indent=None):
        for stage in STAGES:
            self.set_report(stage, json.dumps(self.document(stage), indent=indent).encode("utf-8"))

    def fault(self, stage="route"):
        if stage == "route":
            self.observations["route"]["router_violations"] = 1
        else:
            self.observations["drc"]["markers"][SPACING] = 1
        self.seal()

    def add_synthesized_clock_driver(self):
        route = self.observations["route"]
        synth_cells = route["synthesized"]["cells"]
        synth_cells["cts_memory"] = deepcopy(route["routed"]["cells"]["cts_memory"])
        synth_cells[INSTANCE]["pins"]["CLK"] = "memory_clk"

    def hierarchical(self):
        self.observations["lvs"].update(
            mode="hierarchical", black_boxes=[MASTER],
            leaf={"master": MASTER, "gds_sha256": self.anchor["installed"]["macro_gds"]["sha256"],
                  "cdl_sha256": self.anchor["installed"]["macro_cdl"]["sha256"],
                  "expanded": True, "matched": True, "layout_mos": 260, "reference_mos": 260},
        )


class SramCtrlRoutePhysicalTests(unittest.TestCase):
    def assert_verdict(self, fixture, status, diagnostic=None):
        verdict = verify(fixture.bundle)
        self.assertIsInstance(verdict, SramCtrlRoutePhysicalVerdict)
        self.assertIs(type(verdict.status), int)
        self.assertEqual(verdict.status, status, verdict.diagnostics)
        if diagnostic is not None:
            self.assertIn(diagnostic, verdict.diagnostics)
        if status == 0:
            self.assertEqual(verdict.diagnostics, ())
        if status == 2:
            self.assertIsNone(verdict.density_markers)
        return verdict

    def assert_bad_observation(self, path, value, diagnostic):
        stage = path[0]
        for paired in (False, True):
            with self.subTest(path=path, paired=paired):
                fixture = Evidence()
                if paired:
                    fixture.fault("drc" if stage == "route" else "route")
                    self.assert_verdict(fixture, 1)
                replace(fixture.observations, path, value)
                fixture.seal()
                self.assert_verdict(fixture, 2, diagnostic)

    def assert_bad_bundle(self, path, value, diagnostic):
        for paired in (False, True):
            with self.subTest(path=path, paired=paired):
                fixture = Evidence()
                if paired:
                    fixture.fault()
                    self.assert_verdict(fixture, 1)
                replace(fixture.bundle, path, value)
                self.assert_verdict(fixture, 2, diagnostic)

    def test_clean_restoration_and_density_measurement(self):
        fixture = Evidence()
        clean = deepcopy(fixture.bundle)
        self.assertEqual(self.assert_verdict(fixture, 0).density_markers, 3)
        fixture.fault()
        self.assert_verdict(fixture, 1, "detailed-router violations")
        fixture.bundle = clean
        self.assertEqual(self.assert_verdict(fixture, 0).density_markers, 3)
        fixture.observations["route"]["router_violations"] = 0
        fixture.observations["drc"]["markers"][DENSITY] = 2**65
        fixture.seal()
        self.assertEqual(self.assert_verdict(fixture, 0).density_markers, 2**65 + 1)
        fixture.observations["drc"]["markers"].update({DENSITY: 0, OTHER_DENSITY: 0})
        fixture.seal()
        self.assertEqual(self.assert_verdict(fixture, 0).density_markers, 0)

    def test_physical_opens_from_severed_metal_and_removed_cut(self):
        for pin, defect in (("DIN[0]", "severed metal"), ("A[2]", "removed cut")):
            with self.subTest(defect=defect):
                fixture = Evidence()
                fixture.observations["route"]["access"][pin]["connected"] = False
                fixture.observations["lvs"]["matched"] = False
                fixture.seal()
                verdict = self.assert_verdict(fixture, 1, "physical open at macro signal terminal")
                self.assertIn("mixed LVS mismatch", verdict.diagnostics)

    def test_physical_routing_and_replay_refusals(self):
        controls = (
            (("route", "odb"), None, "absent macro master or instance in ODB, DEF or GDS"),
            (("route", "def"), None, "absent macro master or instance in ODB, DEF or GDS"),
            (("route", "gds"), None, "absent macro master or instance in ODB, DEF or GDS"),
            (("route", "gds", "shapes"), 0, "empty macro master"),
            (("route", "gds", "master"), "ZPDK45_SRAM_4X2", "substituted macro master or instance"),
            (("route", "def", "instance"), "other_memory", "substituted macro master or instance"),
            (("route", "odb", "outline_um"), ["22.4", "17.5"], "macro outline differs from installed master"),
            (("route", "odb", "fixed"), False, "macro placement is not fixed"),
            (("route", "def", "fixed"), False, "macro placement is not fixed"),
            (("route", "odb", "legal"), False, "illegal fixed macro placement"),
            (("route", "odb", "orientation"), "S", "illegal fixed macro orientation"),
            (("route", "def", "origin_um"), ["12.30000000000000000000000000001", "24.6"],
             "fixed macro origin is off grid"),
            (("route", "gds", "origin_um"), ["12.305", "24.6"],
             "macro transform differs across fixed binding, ODB, DEF or GDS"),
            (("route", "gds", "orientation"), "FN", "macro transform differs across fixed binding, ODB, DEF or GDS"),
            (("route", "def", "terminals_sha256"), digest("other LEF"),
             "ODB or DEF macro terminal geometry differs from installed LEF"),
            (("route", "odb", "geometry_sha256"), digest("other LEF geometry"),
             "ODB or DEF macro geometry differs from installed LEF"),
            (("route", "gds", "terminals_sha256"), digest("other terminals"),
             "merged GDS macro geometry or terminals differ from installed GDS"),
            (("route", "gds", "geometry_sha256"), digest("other geometry"),
             "merged GDS macro geometry or terminals differ from installed GDS"),
            (("route", "access", "A[1]", "side"), "right", "macro terminal access sides differ from installed binding"),
            (("route", "access", "A[1]"), DELETE, "macro terminal access sides differ from installed binding"),
            (("route", "channel_obstructions", "left"), 1, "macro routing channel is obstructed or unmeasured"),
            (("route", "channel_obstructions", "right"), DELETE, "macro routing channel is obstructed or unmeasured"),
            (("route", "unwired_nets"), 1, "unwired required nets"),
            (("route", "router_violations"), 1, "detailed-router violations"),
            (("route", "antenna_violations"), 1, "antenna violations"),
            (("drc", "markers", SPACING), 1, f"non-density DRC markers for {SPACING}"),
            (("drc", "markers", "PRJ.WELL.TAP.1"), DELETE, "incomplete DRC deck coverage"),
            (("drc", "markers", DENSITY), DELETE, "incomplete DRC deck coverage"),
            (("drc", "markers", "UNKNOWN.RULE"), 0, "incomplete DRC deck coverage"),
            (("scoreboard", "words", 0), 3, "routed-Verilog scoreboard mismatch"),
            (("scoreboard", "words"), [], "routed-Verilog scoreboard mismatch"),
        )
        for path, value, diagnostic in controls:
            with self.subTest(path=path, diagnostic=diagnostic):
                fixture = Evidence()
                replace(fixture.observations, path, value)
                fixture.seal()
                self.assert_verdict(fixture, 1, diagnostic)

    def test_pg_requires_both_supplies_and_physical_feeds(self):
        for rail in SUPPLIES:
            controls = (
                ("connected_macro_rails", 0, f"disconnected {rail} macro PG feed"),
                ("connected_row_rails", 7, f"disconnected {rail} row rails"),
                ("row_rails", 0, f"disconnected {rail} row rails"),
                ("straps", 0, f"missing physical {rail} straps or vias"),
                ("vias", 0, f"missing physical {rail} straps or vias"),
            )
            for key, value, diagnostic in controls:
                with self.subTest(rail=rail, key=key):
                    fixture = Evidence()
                    fixture.observations["route"]["pg"][rail][key] = value
                    fixture.seal()
                    self.assert_verdict(fixture, 1, diagnostic)

    def test_unexpected_power_grid_rail(self):
        fixture = Evidence()
        pg = fixture.observations["route"]["pg"]
        pg["VBB"] = deepcopy(pg["VDD"])
        fixture.seal()
        verdict = self.assert_verdict(fixture, 1)
        self.assertEqual(verdict.diagnostics, ("unexpected power grid rail",))

    def test_ordered_binding_and_buffer_equivalence(self):
        fixture = Evidence()
        bindings = fixture.observations["lvs"]["reference_macro_nets"]
        bindings[6], bindings[7] = bindings[7], bindings[6]
        fixture.seal()
        self.assert_verdict(fixture, 1, "ordered Yosys/OpenROAD/CDL macro terminal binding mismatch")
        controls = (
            (("synthesized", "cells", INSTANCE, "pins", "A[1]"), "a[0]",
             "ordered Yosys/OpenROAD/CDL macro terminal binding mismatch"),
            (("post_cts", "cells", INSTANCE, "master"), "ZPDK45_SRAM_4X2",
             "ordered Yosys/OpenROAD/CDL macro terminal binding mismatch"),
            (("post_cts", "cells", "write_ff", "pins", "D"), "data[0]",
             "post-CTS buffer connectivity differs from synthesized logic"),
            (("post_cts", "cells", "cts_logic", "pins", "A"), "logic_clk",
             "post-CTS buffer connectivity differs from synthesized logic"),
            (("post_cts", "cells", "extra"), cell("BUF_X1", {"A": "clk", "Y": "unused"}, ("A",)),
             "post-CTS buffer connectivity differs from synthesized logic"),
            (("routed", "cells", "cts_logic", "pins", "A"), "we",
             "routed buffer connectivity differs from synthesized logic"),
            (("routed", "cells", "write_ff", "pins", "Q"), "memory_clk",
             "routed buffer connectivity differs from synthesized logic"),
        )
        for path, value, diagnostic in controls:
            with self.subTest(path=path):
                fixture = Evidence()
                replace(fixture.observations["route"], path, value)
                fixture.seal()
                self.assert_verdict(fixture, 1, diagnostic)

    def test_duplicate_macro(self):
        fixture = Evidence()
        route = fixture.observations["route"]
        duplicate = deepcopy(route["synthesized"]["cells"][INSTANCE])
        duplicate["pins"].update({"DOUT[1]": "unused[1]", "DOUT[0]": "unused[0]"})
        for stage in ("synthesized", "post_cts", "routed"):
            route[stage]["cells"]["extra_memory"] = deepcopy(duplicate)
        fixture.seal()
        verdict = self.assert_verdict(fixture, 1)
        self.assertEqual(verdict.diagnostics, ("ordered Yosys/OpenROAD/CDL macro terminal binding mismatch",))

    def test_post_cts_changed_input_direction(self):
        fixture = Evidence()
        fixture.observations["route"]["post_cts"]["cells"]["write_ff"]["inputs"].remove("D")
        fixture.seal()
        verdict = self.assert_verdict(fixture, 1)
        self.assertEqual(verdict.diagnostics, ("post-CTS buffer connectivity differs from synthesized logic",))

    def test_post_cts_signal_short_to_supply_or_spice_ground(self):
        for fixed_net in (*SUPPLIES, "0"):
            for through_buffer in (False, True):
                with self.subTest(fixed_net=fixed_net, through_buffer=through_buffer):
                    fixture = Evidence()
                    cells = fixture.observations["route"]["post_cts"]["cells"]
                    cells[INSTANCE]["pins"]["DIN[1]"] = fixed_net
                    if through_buffer:
                        cells["data_repair"] = cell("BUF_X1", {"A": "latched_d1", "Y": fixed_net}, ("A",))
                        output = "data_repair.Y"
                    else:
                        cells["write_ff"]["pins"]["Q"] = fixed_net
                        output = "write_ff.Q"
                    fixture.seal()
                    verdict = self.assert_verdict(fixture, 1)
                    self.assertEqual(verdict.diagnostics, (
                        f"post_cts: active signal output {output} is shorted to fixed net {fixed_net}",
                        "post-CTS buffer connectivity differs from synthesized logic",
                    ))

    def test_synthesized_output_short_to_constant_with_matching_routing_and_cdl(self):
        stages = ("synthesized", "post_cts", "routed")
        for fixed_net in (*SUPPLIES, "0"):
            with self.subTest(fixed_net=fixed_net):
                fixture = Evidence()
                route, lvs = fixture.observations["route"], fixture.observations["lvs"]
                for stage in stages:
                    route[stage]["cells"][INSTANCE]["pins"]["DIN[1]"] = fixed_net
                lvs["reference_macro_nets"][PINS.index("DIN[1]")] = fixed_net
                if fixed_net not in lvs["reference_nodes"]:
                    lvs["reference_nodes"].append(fixed_net)
                fixture.seal()
                self.assert_verdict(fixture, 0)

                for stage in stages:
                    route[stage]["cells"]["write_ff"]["pins"]["Q"] = fixed_net
                lvs["reference_nodes"].remove("latched_d1")
                fixture.seal()
                verdict = self.assert_verdict(fixture, 1)
                self.assertEqual(verdict.diagnostics, tuple(
                    f"{stage}: active signal output write_ff.Q is shorted to fixed net {fixed_net}" for stage in stages
                ))

    def test_legal_orientation_and_data_buffer(self):
        fixture = Evidence()
        route = fixture.observations["route"]
        for view in ("odb", "def", "gds"):
            route[view]["orientation"] = "FN"
            route[view]["origin_um"] = ["12.3000", "24.60000"]
        route["routed"]["cells"]["data_repair"] = cell("BUF_X1", {"A": "data[1]", "Y": "buffered_d1"}, ("A",))
        route["routed"]["cells"]["write_ff"]["pins"]["D"] = "buffered_d1"
        fixture.seal()
        self.assert_verdict(fixture, 0)

    def test_clock_branch_refusals(self):
        controls = (
            (("clock", "driver"), None, "SRAM CLK branch bypasses its physical clock driver"),
            (("clock", "driver"), "cts_logic", "SRAM CLK branch bypasses its physical clock driver"),
            (("clock", "net"), "clk", "SRAM CLK branch bypasses its physical clock driver"),
            (("clock", "propagated"), False, "SRAM CLK branch has no propagated high-RC wire measurement"),
            (("clock", "rc_model"), "ideal", "SRAM CLK branch has no propagated high-RC wire measurement"),
            (("clock", "rc_model"), "nominal", "SRAM CLK branch has no propagated high-RC wire measurement"),
            (("clock", "wire_rc", "resistance_ohm"), 0, "SRAM CLK branch has no propagated high-RC wire measurement"),
            (("routed", "cells", "cts_memory", "master"), "BUF_X1", "unqualified driver on SRAM CLK branch"),
            (("routed", "cells", "write_ff", "pins", "CLK"), "memory_clk", "SRAM CLK wire is not a single-sink branch"),
            (("routed", "cells", "cts_memory", "pins", "A"), "we", "SRAM CLK branch has no valid clock source"),
        )
        for path, value, diagnostic in controls:
            with self.subTest(path=path, value=value):
                fixture = Evidence()
                replace(fixture.observations["route"], path, value)
                fixture.seal()
                self.assert_verdict(fixture, 1, diagnostic)

    def test_synthesized_qualified_clock_driver(self):
        fixture = Evidence()
        fixture.add_synthesized_clock_driver()
        route = fixture.observations["route"]
        fixture.seal()
        self.assert_verdict(fixture, 0)

        for stage in ("synthesized", "post_cts", "routed"):
            route[stage]["cells"]["cts_memory"]["pins"]["A"] = "we"
        fixture.seal()
        verdict = self.assert_verdict(fixture, 1)
        self.assertEqual(verdict.diagnostics, ("SRAM CLK branch has no valid clock source",))

    def test_synthesized_clock_driver_rejects_flip_flop_source(self):
        fixture = Evidence()
        fixture.add_synthesized_clock_driver()
        route = fixture.observations["route"]
        for stage in ("synthesized", "post_cts", "routed"):
            cells = route[stage]["cells"]
            cells["cts_memory"]["pins"]["A"] = cells["write_ff"]["pins"]["Q"]
        fixture.seal()
        verdict = self.assert_verdict(fixture, 1)
        self.assertEqual(verdict.diagnostics, ("SRAM CLK branch has no valid clock source",))

    def test_synthesized_clock_driver_rejects_buffer_path_through_spice_ground(self):
        fixture = Evidence()
        fixture.add_synthesized_clock_driver()
        fixture.seal()
        self.assert_verdict(fixture, 0)

        route = fixture.observations["route"]
        for stage in ("synthesized", "post_cts", "routed"):
            cells = route[stage]["cells"]
            cells["clock_short"] = cell("CLKBUF_X1", {"A": "clk", "Y": "0"}, ("A",))
            cells["cts_memory"]["pins"]["A"] = "0"
        fixture.observations["lvs"]["reference_nodes"].append("0")
        fixture.seal()
        self.assert_verdict(fixture, 1, "SRAM CLK branch has no valid clock source")

    def test_synthesized_clock_driver_rejects_two_buffer_cycle(self):
        fixture = Evidence()
        fixture.add_synthesized_clock_driver()
        route = fixture.observations["route"]
        for stage in ("synthesized", "post_cts", "routed"):
            cells = route[stage]["cells"]
            cells["clock_loop_a"] = cell("CLKBUF_X1", {"A": "loop_b", "Y": "loop_a"}, ("A",))
            cells["clock_loop_b"] = cell("CLKBUF_X1", {"A": "loop_a", "Y": "loop_b"}, ("A",))
            cells["cts_memory"]["pins"]["A"] = "loop_a"
        fixture.seal()
        verdict = self.assert_verdict(fixture, 1)
        self.assertEqual(verdict.diagnostics, ("SRAM CLK branch has no valid clock source",))

    def test_exact_inclusive_clock_wire_limits(self):
        for key, at_limit in (("resistance_ohm", "125.125"), ("capacitance_ff", "3.50")):
            for value, status in ((at_limit, 0), (at_limit + "000000000000000000001", 1)):
                for numeric_json in (False, True):
                    with self.subTest(key=key, value=value, numeric_json=numeric_json):
                        fixture = Evidence()
                        fixture.observations["route"]["clock"]["wire_rc"][key] = value
                        fixture.seal()
                        if numeric_json:
                            raw = fixture.bundle["reports"]["route"].replace(f'"{value}"'.encode(), value.encode())
                            fixture.set_report("route", raw)
                        diagnostic = "SRAM CLK wire RC exceeds single-sink allocation" if status == 1 else None
                        self.assert_verdict(fixture, status, diagnostic)

    def test_expanded_and_hierarchical_lvs(self):
        fixture = Evidence()
        fixture.hierarchical()
        fixture.seal()
        self.assert_verdict(fixture, 0)
        controls = (
            (False, ("mode",), "blackbox", "black-box-only LVS evidence"),
            (False, ("black_boxes",), [MASTER], "black-box-only LVS evidence for expanded comparison"),
            (False, ("layout_mos",), 0, "expanded LVS MOS counts do not match"),
            (False, ("reference_mos",), 293, "expanded LVS MOS counts do not match"),
            (False, ("reference_leaf_sha256",), digest("other leaf"),
             "intended CDL reference uses a different macro leaf"),
            (True, ("leaf",), None, "hierarchical LVS lacks a matched expanded SRAM leaf"),
            (True, ("leaf", "expanded"), False, "LVS lacks a matched expanded SRAM leaf"),
            (True, ("leaf", "matched"), False, "LVS lacks a matched expanded SRAM leaf"),
            (True, ("leaf", "layout_mos"), 0, "LVS lacks a matched expanded SRAM leaf"),
            (True, ("leaf", "master"), "ZPDK45_SRAM_4X2", "LVS lacks a matched expanded SRAM leaf"),
            (True, ("black_boxes",), [MASTER, "OTHER"], "hierarchical LVS lacks a matched expanded SRAM leaf"),
            (True, ("leaf", "gds_sha256"), digest("wrong GDS"), "expanded SRAM leaf GDS/CDL identity mismatch"),
            (True, ("leaf", "cdl_sha256"), digest("wrong CDL"), "expanded SRAM leaf GDS/CDL identity mismatch"),
        )
        for hierarchical, path, value, diagnostic in controls:
            with self.subTest(hierarchical=hierarchical, path=path, value=value):
                fixture = Evidence()
                if hierarchical:
                    fixture.hierarchical()
                replace(fixture.observations["lvs"], path, value)
                fixture.seal()
                self.assert_verdict(fixture, 1, diagnostic)

    def test_hierarchical_lvs_requires_positive_matching_top_level_mos_counts(self):
        for layout, reference in ((294, 295), (0, 0)):
            with self.subTest(layout_mos=layout, reference_mos=reference):
                fixture = Evidence()
                fixture.hierarchical()
                fixture.observations["lvs"].update(layout_mos=layout, reference_mos=reference)
                fixture.seal()
                verdict = self.assert_verdict(fixture, 1)
                self.assertEqual(verdict.diagnostics, ("hierarchical LVS MOS counts do not match",))

    def test_donor_reports_with_identical_inputs_and_rehashed_receipts(self):
        donor = Evidence()
        donor.seal(indent=2)
        self.assert_verdict(donor, 0)
        for stage in STAGES:
            for paired in (False, True):
                with self.subTest(stage=stage, paired=paired):
                    recipient = Evidence()
                    if paired:
                        recipient.fault("drc" if stage == "route" else "route")
                        self.assert_verdict(recipient, 1)
                    left, right = (item.bundle["receipts"][stage] for item in (recipient, donor))
                    self.assertEqual(left["inputs"], right["inputs"])
                    self.assertEqual(left["installed"], right["installed"])
                    self.assertEqual(left["run_id"], right["run_id"])
                    self.assertNotEqual(left["report_sha256"], right["report_sha256"])
                    recipient.set_report(stage, donor.bundle["reports"][stage], anchor=False)
                    self.assert_verdict(recipient, 2, f"{stage}: independent report anchor mismatch")

    def test_installed_path_and_cdl_namespace_conflicts(self):
        macro_lef = INSTALLED["macro_lef"]
        bundle_controls = (
            (("anchor", "installed", "other"), {"path": macro_lef, "sha256": digest("different LEF")},
             "conflicting installed-path digests"),
            (("receipts", "lvs", "installed", "macro_lef", "sha256"), digest("different LEF"),
             "conflicting installed-path digests"),
            (("anchor", "installed", "other"), {"path": macro_lef + "/file", "sha256": digest("file")},
             "installed path ancestor/descendant collision"),
            (("receipts", "scoreboard", "installed", "other"),
             {"path": macro_lef.rsplit("/", 1)[0], "sha256": digest("directory")},
             "installed path ancestor/descendant collision"),
            (("anchor", "installed", "macro_lef", "path"), macro_lef.replace("/lef/", "/./"),
             "unsafe installed path"),
            (("anchor", "installed", "macro_lef", "path"), "/kit/entry", "installed path: invalid token"),
            (("anchor", "installed", "macro_lef", "path"), macro_lef + ".other",
             "installed kit: unexpected path for required role"),
            (("receipts", "route", "installed", "extra"), {"path": "libs.tech/extra", "sha256": digest("extra")},
             "route: installed kit identity mismatch"),
            (("anchor", "installed", "macro_lef"), DELETE, "installed kit: missing roles"),
        )
        for path, value, diagnostic in bundle_controls:
            self.assert_bad_bundle(path, value, diagnostic)
        feed = evidence()[1]["route"]["pg"]["VDD"]
        observations = (
            (("route", "pg", "vdd"), feed, "power grid rails: case-colliding tokens"),
            (("route", "pg", "VDD "), feed, "power grid rails: invalid token"),
            (("lvs", "reference_terminals", 10), "vdd", "CDL macro terminals: case-colliding tokens"),
            (("lvs", "reference_terminals", 6), "DIN[1] ", "CDL macro terminals: invalid token"),
            (("lvs", "reference_terminals", 6), "DIN[0]", "CDL macro terminals: duplicate token"),
            (("lvs", "reference_nodes", 1), "MEMORY_CLK", "CDL nodes: case-colliding tokens"),
            (("lvs", "reference_nodes", 1), "net\twithspace", "CDL nodes: invalid token"),
            (("lvs", "reference_macro_nets", 1), "SELECT", "CDL macro bindings: case-colliding tokens"),
            (("lvs", "reference_macro_nets", 1), " select", "CDL macro bindings: invalid token"),
            (("lvs", "reference_macro_nets", 1), "unused_name", "CDL macro binding outside reference namespace"),
        )
        for path, value, diagnostic in observations:
            self.assert_bad_observation(path, value, diagnostic)

    def test_invalid_electrical_evidence_preempts_spacing_fault(self):
        nets = evidence()[1]["lvs"]["reference_macro_nets"]
        controls = (
            ("master spelling", ((("lvs", "leaf", "master"), MASTER.lower()),), "cell masters: case-colliding tokens"),
            ("routed net spelling", (
                (("route", "routed", "cells", "cts_logic", "pins", "Y"), "MEMORY_CLK"),
                (("route", "routed", "cells", "write_ff", "pins", "CLK"), "MEMORY_CLK"),
            ), "routed nets: case-colliding tokens"),
            ("CDL net spelling", (
                (("lvs", "reference_nodes", -1), "LOGIC_CLK"),
            ), "routed nets: case-colliding tokens"),
            ("truncated CDL", ((("lvs", "reference_macro_nets"), nets[:-1]),),
             "CDL macro bindings: wrong array length"),
            ("extra CDL argument", ((("lvs", "reference_macro_nets"), [*nets, "VSS"]),),
             "CDL macro bindings: wrong array length"),
        )
        for defect, changes, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(defect=defect, paired=paired):
                    fixture = Evidence()
                    fixture.hierarchical()
                    if paired:
                        fixture.fault("drc")
                        self.assert_verdict(fixture, 1, f"non-density DRC markers for {SPACING}")
                    for path, value in changes:
                        replace(fixture.observations, path, value)
                    fixture.seal()
                    self.assert_verdict(fixture, 2, diagnostic)

    def test_case_colliding_cell_pins_preempt_spacing_fault(self):
        for stage in ("synthesized", "post_cts", "routed"):
            pins = evidence()[1]["route"][stage]["cells"]["write_ff"]["pins"]
            pins.update({"VSS": "VSS", "vss": "VSS"})
            self.assert_bad_observation(("route", stage, "cells", "write_ff", "pins"), pins,
                                        f"{stage} cell write_ff pins: case-colliding tokens")

    def test_case_colliding_instance_names_preempt_spacing_fault(self):
        for stage in ("synthesized", "post_cts", "routed"):
            macro = evidence()[1]["route"][stage]["cells"][INSTANCE]
            self.assert_bad_observation(("route", stage, "cells", INSTANCE.upper()), macro,
                                        f"{stage} instances: case-colliding tokens")

    def test_anchor_and_receipt_schema_and_tool_guards(self):
        verdict = verify(object.__new__(SramCtrlRoutePhysicalVerdict))
        self.assertEqual((verdict.status, verdict.diagnostics), (2, ("bundle: expected an object",)))
        controls = (
            (("anchor",), object.__new__(SramCtrlRoutePhysicalVerdict), "recipient anchor: expected an object"),
            (("anchor",), DELETE, "bundle: unexpected or missing fields"),
            (("receipts",), [], "receipts: expected an object"),
            (("reports", "scoreboard"), DELETE, "reports: unexpected or missing fields"),
            (("anchor", "schema"), True, "recipient schema: expected an integer"),
            (("anchor", "schema"), 2, "recipient schema: unsupported schema"),
            (("anchor", "run_id"), "", "recipient run ID: invalid token"),
            (("anchor", "kit_release"), "1.4", "wrong installed kit release"),
            (("anchor", "tool_lock_sha256"), digest("wrong lock"), "wrong recipient tool lock"),
            (("anchor", "artifacts", "routed_odb"), DELETE, "recipient artifacts: unexpected or missing roles"),
            (("anchor", "artifacts", "routed_def"), "z" * 64, "recipient artifacts: invalid token"),
            (("anchor", "report_sha256", "scoreboard"), DELETE, "recipient reports: unexpected or missing roles"),
            (("anchor", "expected", "outline_um"), [0, 1], "invalid expected grid or outline"),
            (("anchor", "expected", "origin_um"), ["12.301", "24.6"], "expected macro placement is off grid"),
            (("anchor", "expected", "grid_um"), Decimal("NaN"), "placement grid: expected a finite exact decimal"),
            (("anchor", "expected", "grid_um"), float("inf"), "placement grid: expected a finite exact decimal"),
            (("anchor", "expected", "grid_um"), Decimal("1E+1001"), "placement grid: decimal out of range"),
            (("anchor", "expected", "grid_um"), 10**4400, "placement grid: oversized integer"),
            (("anchor", "expected", "orientations"), [], "invalid expected orientations"),
            (("anchor", "expected", "access_sides", "CLK"), "center", "expected access side: unsupported value"),
            (("anchor", "expected", "gds_geometry_sha256"), 3, "gds_geometry_sha256: invalid token"),
            (("anchor", "expected", "clock_drivers"), {}, "invalid qualified clock drivers"),
            (("anchor", "expected", "clock_drivers", "CLKBUF_X2", "capacitance_ff"), 0, "invalid clock allocation"),
            (("anchor", "expected", "drc_rules"), {DENSITY: "density"}, "incomplete expected DRC deck categories"),
            (("anchor", "expected", "scoreboard_words"), [], "empty expected scoreboard"),
            (("anchor", "expected", "scoreboard_words", 0), True, "expected scoreboard: expected an integer"),
            (("anchor", "expected", "scoreboard_words", 0), 4, "expected scoreboard: word outside two-bit range"),
            (("receipts", "route", "exit_code"), False, "route exit code: expected an integer"),
            (("receipts", "route", "exit_code"), 10**4400, "route exit code: oversized integer"),
            (("receipts", "route", "exit_code"), 0.0, "route exit code: expected an integer"),
            (("receipts", "route", "run_id"), "different-run", "route: foreign receipt run ID"),
            (("receipts", "route", "inputs", "routed_odb"), digest("stale ODB"), "route: artifact identity mismatch"),
            (("receipts", "lvs", "inputs", "intended_cdl"), digest("derived CDL"), "lvs: artifact identity mismatch"),
            (("receipts", "drc", "inputs", "merged_gds"), DELETE, "drc artifact bindings: unexpected or missing roles"),
            (("receipts", "lvs", "report_sha256"), digest("wrong report"), "lvs: report receipt digest mismatch"),
            (("reports", "drc"), bytearray(b"{}"), "drc: invalid report bytes"),
        )
        for path, value, diagnostic in controls:
            self.assert_bad_bundle(path, value, diagnostic)
        for stage in STAGES:
            self.assert_bad_bundle(("receipts", stage, "exit_code"), 1, f"{stage}: nonzero tool exit code")
            self.assert_bad_bundle(("receipts", stage, "tool_lock_sha256"), digest("wrong lock"),
                                   f"{stage}: wrong tool lock")
        self.assert_bad_bundle(("receipts", "route", "exit_code"), -9, "route: nonzero tool exit code")

    def test_malformed_observations_preempt_physical_failures(self):
        controls = (
            (("route",), [], "route observations: expected an object"),
            (("route", "antenna_violations"), DELETE, "route observations: unexpected or missing fields"),
            (("route", "unwired_nets"), False, "unwired_nets: expected an integer"),
            (("route", "router_violations"), -1, "router_violations: negative count"),
            (("route", "odb", "outline_um"), ["22.5"], "ODB macro: wrong array length"),
            (("route", "odb", "outline_um", 0), True, "ODB macro: expected a finite exact decimal"),
            (("route", "odb", "fixed"), 1, "ODB macro: expected a boolean"),
            (("route", "def", "legal"), 0, "DEF macro: expected a boolean"),
            (("route", "gds", "shapes"), False, "GDS macro: expected an integer"),
            (("route", "gds", "orientation"), "NE", "GDS macro: unsupported value"),
            (("route", "gds", "geometry_sha256"), "a" * 63, "GDS macro: invalid token"),
            (("route", "access", "CLK", "connected"), 0, "macro access connectivity: expected a boolean"),
            (("route", "channel_obstructions", "left"), False, "channel obstructions: expected an integer"),
            (("route", "pg", "VSS", "vias"), None, "power grid vias: expected an integer"),
            (("route", "post_cts", "ports", "clk"), "inout", "post_cts: unsupported value"),
            (("route", "synthesized", "cells", INSTANCE, "inputs"), ["unknown"],
             "synthesized: undeclared signal input"),
            (("route", "routed", "cells", INSTANCE, "pins", "CLK"), None, "routed: invalid token"),
            (("route", "clock", "driver"), {}, "SRAM clock driver: invalid token"),
            (("route", "clock", "propagated"), 1, "SRAM clock propagated: expected a boolean"),
            (("route", "clock", "wire_rc", "resistance_ohm"), -1, "SRAM clock wire RC: negative wire RC"),
            (("route", "clock", "wire_rc", "capacitance_ff"), "1_0", "SRAM clock wire RC: invalid token"),
            (("route", "clock", "wire_rc", "capacitance_ff"), float("nan"), "route: non-finite JSON number"),
            (("route", "clock", "wire_rc", "capacitance_ff"), float("inf"), "route: non-finite JSON number"),
            (("drc", "markers", SPACING), False, "DRC marker count: expected an integer"),
            (("drc", "markers", DENSITY), -1, "DRC marker count: negative count"),
            (("lvs", "mode"), "flat-blackbox", "LVS mode: unsupported value"),
            (("lvs", "matched"), 1, "LVS match: expected a boolean"),
            (("lvs", "layout_mos"), True, "LVS layout MOS count: expected an integer"),
            (("lvs", "leaf"), {}, "LVS leaf: unexpected or missing fields"),
            (("lvs", "leaf"), {"master": MASTER, "cdl_sha256": digest("CDL"), "gds_sha256": digest("GDS"),
                              "expanded": 1, "matched": True, "layout_mos": 1, "reference_mos": 1},
             "LVS leaf expanded: expected a boolean"),
            (("scoreboard", "words", 0), True, "routed scoreboard: expected an integer"),
            (("scoreboard", "words", 0), -1, "routed scoreboard: word outside two-bit range"),
        )
        for path, value, diagnostic in controls:
            self.assert_bad_observation(path, value, diagnostic)

    def test_report_envelope_and_raw_json_guards(self):
        envelopes = (
            ("schema", 2, "scoreboard report schema: unsupported schema"),
            ("stage", "route", "scoreboard: report stage mismatch"),
            ("run_id", "another-run", "scoreboard: foreign run ID"),
            ("receipt_context_sha256", digest("another invocation"), "scoreboard: report receipt context mismatch"),
            ("observations", DELETE, "scoreboard: unexpected or missing fields"),
        )
        for field, value, diagnostic in envelopes:
            for paired in (False, True):
                with self.subTest(field=field, paired=paired):
                    fixture = Evidence()
                    if paired:
                        fixture.fault()
                        self.assert_verdict(fixture, 1)
                    document = fixture.document("scoreboard")
                    replace(document, (field,), value)
                    fixture.set_report("scoreboard", json.dumps(document).encode())
                    self.assert_verdict(fixture, 2, diagnostic)
        controls = (
            (b"", "empty report"),
            (b"  \n \t", "empty report"),
            (b"\xff", "non-UTF-8 report"),
            (rb'{"x":0,"\u0078":1}', "duplicate JSON key"),
            (b'{"value":' + b"9" * 4401 + b"}", "oversized JSON integer"),
            (b'{"value":1e1001}', "JSON number: decimal out of range"),
            (b"[" * 12000 + b"]" * 12000, "JSON nesting limit exceeded"),
            (b'{"value":"' + b'\\"' * 32768, "unterminated JSON string"),
            (b'{"value":}', "malformed JSON"),
            (b"{}", "unexpected or missing fields"),
        )
        for raw, diagnostic in controls:
            for paired in (False, True):
                with self.subTest(diagnostic=diagnostic, paired=paired):
                    fixture = Evidence()
                    if paired:
                        fixture.fault()
                        self.assert_verdict(fixture, 1)
                    fixture.set_report("scoreboard", raw)
                    started = time.monotonic()
                    self.assert_verdict(fixture, 2, f"scoreboard: {diagnostic}")
                    if diagnostic == "unterminated JSON string":
                        self.assertLess(time.monotonic() - started, 1.0)

    def test_oversized_report_refused_before_parsing(self):
        raw = b" " * (16 * 1024 * 1024 + 1)
        for paired in (False, True):
            with self.subTest(paired=paired):
                fixture = Evidence()
                if paired:
                    fixture.fault("drc")
                    self.assert_verdict(fixture, 1, f"non-density DRC markers for {SPACING}")
                fixture.set_report("route", raw)
                self.assert_verdict(fixture, 2, "route: invalid report bytes")
