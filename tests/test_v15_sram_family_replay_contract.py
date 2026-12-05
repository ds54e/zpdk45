# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the SRAM family contract without starting an EDA tool."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import sys
from time import perf_counter
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks.sram.v15_family_replay_contract import (  # noqa: E402
    SramFamilyReplayBundle, SramFamilyReplayReport, SramFamilyReplayVerdict, verify,
)


MASTERS = ("4x2", "8x2", "8x4")
CORNERS = ("TT", "SS", "FF")
GRIDS = ("on-grid", "between-grid")
EDGES = ("rise", "fall")
TOOLS = ("OpenSTA", "OpenROAD")
MODES = {"idle": "!CS", "read": "CS & !WE", "write": "CS & WE"}
LOCK = sha256((ROOT / "env" / "tools.lock.json").read_bytes()).hexdigest()
PASS = "SRAM family replay and 8x2 controller handoff passed"
REMOVE = object()


def digest(raw):
    return sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def pins(name, width):
    return [f"{name}[{bit}]" for bit in range(width - 1, -1, -1)]


def readback(bits, word):
    return {f"DOUT[{bit}]": [0.9, 1] if (word >> bit) & 1 else [0, 0.1] for bit in range(bits)}


def legacy_paths():
    paths = {}
    for mode, side, direction in product(("read", "write", "idle-read", "idle-write"), ("min", "max"), EDGES):
        for pin in ("DOUT[0]", "DOUT[1]"):
            paths[f"{mode} output {pin} {side}_{direction} rise"] = mode == "read"
            paths[f"{mode} output {pin} {side}_{direction} fall"] = False
        for index in (0, 1):
            paths[f"{mode} input A[{index}] {side}_{direction}"] = mode in ("read", "write")
            paths[f"{mode} input DIN[{index}] {side}_{direction}"] = mode == "write"
    for side, direction in product(("min", "max"), EDGES):
        paths[f"CS input with WE=0 {side}_{direction}"] = True
        paths[f"CS input with WE=1 {side}_{direction}"] = True
        paths[f"WE input with CS=0 {side}_{direction}"] = False
        paths[f"WE input with CS=1 {side}_{direction}"] = True
    return paths


def drive_point(caps, bits, wire, *, overload=False):
    # Construct in hundredths of a fF so even the exact rated load serializes cleanly.
    other, rating = 23, 6400
    return dict(clock_wire_ff=wire / 100, other_rx_ff=other / 100,
                clock_total_ff={edge: (cap + wire + other) / 100 for edge, cap in caps.items()},
                remaining_clock_wire_ff=(rating - max(caps.values()) - other) / 100,
                clock_slew_ps={"rise": 20, "fall": 160}, propagated=True, sta_path=True,
                dout={pin: dict(wire_ff=0.9, receiver_ff=3.1, total_ff=4) for pin in pins("DOUT", bits)},
                accepted=not overload)


class Fixture:
    def __init__(self):
        self.inventory = dict(version=1, relocation_id=digest(b"relocated kit"), files=[])
        self.run_id = digest(b"recipient run")
        self.plan = {name: [] for name in ("reads", "constraints", "power", "sta", "driver", "guide")}
        self.plan["grids"] = {master: dict(clock_ps=[2, 20, 40, 160], data_ps=[2, 20, 40, 160],
                                          load_ff=[0.25, 2, 4]) for master in MASTERS}
        self.data = dict(timing=dict(reads=[], constraints=[]), power=dict(power=[]),
                         sta=dict(coexistence={corner: list(MASTERS) for corner in CORNERS}, sta=[]),
                         driver=dict(driver=[]), legacy=dict(queries=[], decks=[]), guide=dict(guide=[]),
                         handoff=dict(master="8x2", files={}, ports={}, clock_budget={}))
        self.timing()
        self.power_sta_driver()
        self.handoff_and_guide()
        trials = ("read", "setup-fail", "setup-pass", "hold-fail", "hold-pass")
        self.data["legacy"]["decks"] = [dict(corner=c, grid=g, trial=t, passed=True)
                                        for c, g, t in product(CORNERS, GRIDS, trials)]
        self.data["legacy"]["queries"] = [dict(tool=t, corner=c, paths=legacy_paths())
                                          for t, c in product(TOOLS, CORNERS)]

    def file(self, path):
        reference = dict(path=path, sha256=digest(path.encode()))
        if reference not in self.inventory["files"]:
            self.inventory["files"].append(reference)
        return reference

    def add(self, name, row, additions, *, section=None):
        self.plan[name].append(row)
        self.data[section or name][name].append(deepcopy(row) | additions)

    def timing(self):
        for master, corner, grid in product(MASTERS, CORNERS, GRIDS):
            words, bits = map(int, master.split("x"))
            identity = dict(master=master, corner=corner, grid=grid)
            on_grid = grid == "on-grid"
            row, before, after = words - 1, (1 << bits) - 3, 2
            neighbor = after if on_grid else before
            stimulus = dict(row=row, neighbor_row=row ^ 1, history="matching" if on_grid else "complementary",
                            before=before, after=after, neighbor=neighbor, clock_ps=160 if on_grid else 30,
                            data_ps=160 if on_grid else 30, load_ff=4 if on_grid else 3, period_ps=1000, step_ps=0.2)
            saved = {pin: dict(delay_ps=100, transition_ps=18) for pin in pins("DOUT", bits)}
            self.add("reads", dict(**identity, stimulus=stimulus, saved=saved),
                     dict(fresh=deepcopy(saved), target=readback(bits, after), neighbor=readback(bits, neighbor)),
                     section="timing")
            trial = stimulus | dict(row=0, neighbor_row=1, clock_ps=2 if on_grid else 11,
                                    data_ps=2 if on_grid else 11, load_ff=2)
            for kind, endpoint in product(("setup", "hold"), ("fail", "pass")):
                passed = endpoint == "pass"
                offset = (-5 if passed else -4) if kind == "setup" else (0.25 if passed else -0.25)
                self.add("constraints", dict(**identity, check=kind, endpoint=endpoint, stimulus=trial,
                                             pin="DIN[0]", direction="rise", mode="write",
                                             applied_offset_ps=offset, saved_offset_ps=offset),
                         dict(fresh_offset_ps=offset, saved_passed=passed, fresh_passed=passed,
                              target=readback(bits, after if passed else before), neighbor=readback(bits, neighbor)),
                         section="timing")

    def power_sta_driver(self):
        for index, (master, corner) in enumerate(product(MASTERS, CORNERS)):
            bits = int(master[-1])
            identity = dict(master=master, corner=corner)
            for mode, condition in MODES.items():
                workload = dict(trace_sha256=digest(f"{master} {corner} {mode}".encode()),
                                cycles=8, period_ps=1000, clock_ps=20, load_ff=2)
                self.add("power", dict(**identity, mode=mode, band=[2, 3], workload=workload),
                         dict(condition=condition, total_load_ff=bits * 2, measured=2.5,
                              gross_supply=True, unit="uW" if mode == "idle" else "fJ/access"))
                del self.data["power"]["power"][-1]["band"]
            library = f"libs.ref/zpdk45_sram/liberty/sram_{master}_{corner}"
            sides = dict(early=self.file(f"{library}_min.lib"), late=self.file(f"{library}_max.lib"))
            self.add("sta", dict(**identity, **sides),
                     dict(paths={pin: dict(early=True, late=True) for pin in pins("DOUT", bits)}))
            caps = dict(rise=2530 + 31 * index, fall=2610 + 47 * index)
            if index == 8:
                caps["rise"], caps["fall"] = caps["fall"], caps["rise"]
            maximum_wire = 6400 - max(caps.values()) - 23
            self.add("driver", dict(**identity, cell="CLKBUF_SRAM", rated_ff=[0.25, 64],
                                    clk_ff={edge: cap / 100 for edge, cap in caps.items()},
                                    liberty=self.file(f"libs.ref/zpdk45_std/liberty/driver_{corner}.lib"),
                                    slew_ps=[2, 160], dout_limit_ff=dict.fromkeys(pins("DOUT", bits), 4)),
                     dict(points={"operating": drive_point(caps, bits, 511),
                                  "legal-max": drive_point(caps, bits, maximum_wire),
                                  "overload": drive_point(caps, bits, maximum_wire + 1, overload=True)}))
            for field in ("slew_ps", "dout_limit_ff"):
                del self.data["driver"]["driver"][-1][field]

    def handoff_and_guide(self):
        base = "libs.ref/zpdk45_sram"
        roles = dict(macro="macro.json", views="views.json", gds="gds/sram_8x2.gds", lef="lef/sram_8x2.lef",
                     cdl="cdl/sram_8x2.cdl", functional_verilog="verilog/sram_8x2.v",
                     blackbox_verilog="verilog/sram_8x2_blackbox.v", timing_record="liberty/record.json",
                     power_record="power/record.json", driver_record="clock/record.json",
                     controller_constraints="examples/controller.sdc")
        files = {name: self.file(f"{base}/{path}") for name, path in roles.items()}
        files["loader"] = self.file("libs.tech/openroad/zpdk45_sram.tcl")
        files.update({f"{row['corner']}-{side}": row[side] for row in self.plan["sta"]
                      if row["master"] == "8x2" for side in ("early", "late")})
        self.plan["handoff"] = files
        self.data["handoff"]["files"] = deepcopy(files)
        for master in MASTERS:
            words, bits = map(int, master.split("x"))
            cdl = ["CLK", "CS", "WE", *pins("A", words.bit_length() - 1),
                   *pins("DIN", bits), *pins("DOUT", bits), "VDD", "VSS"]
            self.data["handoff"]["ports"][master] = dict(rails=["VDD", "VSS"], cdl=cdl)
        for row in self.data["driver"]["driver"]:
            if row["master"] == "8x2":
                point = row["points"]["operating"]
                self.data["handoff"]["clock_budget"][row["corner"]] = dict(
                    cell=row["cell"], wire_ff=point["clock_wire_ff"], other_rx_ff=point["other_rx_ff"],
                    remaining_ff=point["remaining_clock_wire_ff"])
        for tool, corner in product(TOOLS, CORNERS):
            views = [row[side] for row in self.plan["sta"] if row["corner"] == corner for side in ("early", "late")]
            row = dict(tool=tool, corner=corner, command_sha256=digest(f"guide Tcl {tool} {corner}".encode()),
                       files=[files["loader"], *views])
            self.add("guide", row, dict(early=True, late=True))

    def envelope(self, name):
        return dict(version=1, kind=name, run_id=self.run_id, kit_sha256=digest(encode(self.inventory)),
                    tool_lock_sha256=LOCK, exit_code=0, data=self.data[name])

    def bundle(self, bodies=None):
        bodies = bodies or {}
        reports = {}
        for name in self.data:
            body = bodies[name] if name in bodies else encode(self.envelope(name))
            reports[name] = SramFamilyReplayReport(0, digest(body), body)
        inventory = encode(self.inventory)
        anchors = dict(version=1, run_id=self.run_id, kit_sha256=digest(inventory), tool_lock_sha256=LOCK,
                       reports={name: report.sha256 for name, report in reports.items()}, plan=self.plan)
        return SramFamilyReplayBundle(encode(anchors), inventory, reports)


def edit(document, path, value=REMOVE):
    for key in path[:-1]:
        document = document[key]
    if value is REMOVE:
        del document[path[-1]]
    else:
        document[path[-1]] = value


class SramFamilyReplayContractTests(unittest.TestCase):
    def assert_verdict(self, bundle, status, diagnostic):
        result = verify(bundle)
        self.assertIs(type(result), SramFamilyReplayVerdict)
        self.assertIs(type(result.status), int)
        self.assertEqual(result.status, status, result.diagnostic)
        self.assertIn(diagnostic, result.diagnostic)

    def test_pass_failure_and_clean_restoration(self):
        fixture = Fixture()
        self.assertEqual(len(fixture.data["timing"]["reads"]), 18)
        self.assertEqual(len(fixture.data["timing"]["constraints"]), 72)
        self.assertEqual(len(fixture.data["power"]["power"]), 27)
        self.assertEqual(sum(len(row["paths"]) for row in fixture.data["legacy"]["queries"]), 864)
        self.assertEqual(len(fixture.data["legacy"]["decks"]), 30)
        clean = fixture.bundle()
        self.assert_verdict(clean, 0, PASS)
        row = fixture.data["timing"]["reads"][0]
        saved = row["saved"]["DOUT[0]"]["delay_ps"]
        row["saved"]["DOUT[0]"]["delay_ps"] = -saved
        self.assert_verdict(fixture.bundle(), 1, "4x2 TT on-grid DOUT[0]: saved read timing differs")
        row["saved"]["DOUT[0]"]["delay_ps"] = saved
        self.assertEqual(fixture.bundle(), clean)
        self.assert_verdict(fixture.bundle(), 0, PASS)

    def test_timing_and_power_failures(self):
        cases = (
            ("timing", ("reads", 0, "stimulus", "row"), 0, "4x2 TT on-grid DOUT[0]: read stimulus row/history"),
            ("timing", ("reads", 0, "stimulus", "history"), "complementary", "4x2 TT on-grid DOUT[0]: read stimulus"),
            ("timing", ("reads", 0, "stimulus", "neighbor_row"), 1, "4x2 TT on-grid DOUT[0]: read stimulus"),
            ("timing", ("reads", 0, "target", "DOUT[0]"), [0.2, 0.4], "DOUT[0]: unsettled target readback"),
            ("timing", ("reads", 0, "neighbor", "DOUT[1]"), [0, 0.1], "DOUT[1]: wrong neighbor readback"),
            ("timing", ("reads", 0, "fresh", "DOUT[0]", "transition_ps"), 18.5,
             "DOUT[0]: transition_ps replay error is at least 0.5 ps"),
            ("timing", ("constraints", 0, "fresh_passed"), True,
             "4x2 TT on-grid setup fail DIN[0]: signed constraint verdict differs"),
            ("timing", ("constraints", 3, "saved_passed"), False,
             "4x2 TT on-grid hold pass DIN[0]: signed constraint verdict differs"),
            ("timing", ("constraints", 0, "applied_offset_ps"), 4, "DIN[0]: constraint stimulus or signed endpoint"),
            ("timing", ("constraints", 0, "saved_offset_ps"), 4, "DIN[0]: saved signed offset differs"),
            ("timing", ("constraints", 1, "target", "DOUT[1]"), [0, 0.1], "DOUT[1]: wrong target readback"),
            ("power", ("power", 0, "condition"), REMOVE, "4x2 TT idle: missing or wrong power condition"),
            ("power", ("power", 1, "condition"), "CS & WE", "4x2 TT read: missing or wrong power condition"),
            ("power", ("power", 18, "total_load_ff"), 4, "8x4 TT idle: power load accounting differs"),
            ("power", ("power", 0, "workload", "period_ps"), 2000, "4x2 TT idle: power workload differs"),
            ("power", ("power", 0, "gross_supply"), False, "4x2 TT idle: power supply accounting or unit differs"),
            ("power", ("power", 0, "unit"), "fJ/access", "4x2 TT idle: power supply accounting or unit differs"),
            ("power", ("power", 0, "measured"), 3.001, "4x2 TT idle: power holdout outside the agreed band"),
        )
        for name, path, value, diagnostic in cases:
            with self.subTest(path=(name, *path)):
                fixture = Fixture()
                edit(fixture.data[name], path, value)
                self.assert_verdict(fixture.bundle(), 1, diagnostic)

    def test_exact_replay_thresholds(self):
        for number, status, diagnostic in (
            (b"100.5", 1, "at least 0.5 ps"),
            (b"100.499999999999999999999", 0, PASS),
        ):
            with self.subTest(value=number):
                fixture = Fixture()
                fixture.data["timing"]["reads"][0]["fresh"]["DOUT[0]"]["delay_ps"] = "exact number"
                body = encode(fixture.envelope("timing")).replace(b'"exact number"', number)
                self.assert_verdict(fixture.bundle({"timing": body}), status, diagnostic)

    def test_exact_constraint_offset_thresholds(self):
        cases = (
            (-4.025, b"-3.975", 1, "signed offset replay error is at least 0.05 ps"),
            (-4.025, b"-3.975000000000000000001", 0, PASS),
            (-3.951, b"-3.902", 1, "fresh signed offset differs from applied stimulus by at least 0.05 ps"),
            (-3.951, b"-3.95", 1, "fresh signed offset differs from applied stimulus by at least 0.05 ps"),
            (-3.951, b"-3.950000000000000000001", 0, PASS),
        )
        for saved, fresh, status, diagnostic in cases:
            with self.subTest(saved=saved, fresh=fresh):
                fixture = Fixture()
                fixture.plan["constraints"][0]["saved_offset_ps"] = saved
                row = fixture.data["timing"]["constraints"][0]
                row.update(saved_offset_ps=saved, fresh_offset_ps="exact number")
                body = encode(fixture.envelope("timing")).replace(b'"exact number"', fresh)
                self.assert_verdict(fixture.bundle({"timing": body}), status, diagnostic)

    def test_fresh_signed_bracket_must_be_strictly_ordered(self):
        for check, start, fail, passed, midpoint in (
            ("setup", 0, -4, -4.02, -4.01),
            ("hold", 2, 0.25, 0.27, 0.26),
        ):
            fixture = Fixture()
            report = fixture.data["timing"]["constraints"][start:start + 2]
            for pinned, row, offset in zip(fixture.plan["constraints"][start:start + 2], report, (fail, passed)):
                pinned.update(applied_offset_ps=offset, saved_offset_ps=offset)
                row.update(applied_offset_ps=offset, saved_offset_ps=offset)
            for fresh, status in (((fail, passed), 0), ((midpoint, midpoint), 1), ((passed, fail), 1)):
                with self.subTest(check=check, fresh=fresh):
                    for row, offset in zip(report, fresh):
                        row["fresh_offset_ps"] = offset
                    diagnostic = f"4x2 TT on-grid {check} pass DIN[0]: collapsed or reversed fresh signed bracket"
                    self.assert_verdict(fixture.bundle(), status, diagnostic if status else PASS)

    def test_invalid_saved_signed_bracket_preempts_missing_read(self):
        for check, start, fail, passed, midpoint in (
            ("setup", 0, -4, -4.02, -4.01),
            ("hold", 2, 0.25, 0.27, 0.26),
        ):
            for saved in ((midpoint, midpoint), (passed, fail)):
                with self.subTest(check=check, saved=saved):
                    fixture = Fixture()
                    for index, applied, offset in zip((start, start + 1), (fail, passed), saved):
                        fixture.plan["constraints"][index].update(applied_offset_ps=applied, saved_offset_ps=offset)
                        fixture.data["timing"]["constraints"][index].update(
                            applied_offset_ps=applied, saved_offset_ps=offset, fresh_offset_ps=offset)
                    diagnostic = f"anchors.plan.constraints 4x2 TT on-grid {check} pass: "
                    diagnostic += "collapsed or reversed saved signed bracket"
                    self.assert_verdict(fixture.bundle(), 2, diagnostic)
                    fixture.data["timing"]["reads"].pop()
                    self.assert_verdict(fixture.bundle(), 2, diagnostic)

    def test_observed_constraint_pin_must_be_declared_by_its_master(self):
        for pin, status in (("DIN[3]", 2), ("A[2]", 2), ("DIN[1]", 1)):
            with self.subTest(pin=pin):
                fixture = Fixture()
                timing = fixture.data["timing"]
                timing["constraints"][0]["pin"] = pin
                if status == 2:
                    isolated = paired = f"constraints 4x2 TT on-grid setup fail {pin}: undeclared input pin"
                else:
                    isolated = "4x2 TT on-grid setup fail DIN[0]: constraint stimulus or signed endpoint differs"
                    paired = "family timing reads: expected 18, got 17"
                with self.subTest(missing_read=False):
                    self.assert_verdict(fixture.bundle(), status, isolated)
                timing["reads"].pop()
                with self.subTest(missing_read=True):
                    self.assert_verdict(fixture.bundle(), status, paired)

    def test_reversed_liberty_sides(self):
        fixture = Fixture()
        row = fixture.data["sta"]["sta"][3]
        row["early"], row["late"] = row["late"], row["early"]
        self.assert_verdict(fixture.bundle(), 1, "8x2 TT DOUT[0]: OpenSTA early/late Liberty sides differ")

    def test_standalone_and_handoff_reused_overloaded_clock_source(self):
        fixture = Fixture()
        row = fixture.data["driver"]["driver"][3]
        row.update(cell="BUF_X1", rated_ff=[0.25, 16])
        self.assert_verdict(fixture.bundle(), 1, "8x2 TT CLK: driver source or rating differs")
        fixture.plan["driver"][3].update(cell="BUF_X1", rated_ff=[0.25, 16])
        row["points"]["operating"]["remaining_clock_wire_ff"] = -11.74
        self.assert_verdict(fixture.bundle(), 1, "8x2 TT operating CLK: clock load outside the driver rating")

        fixture = Fixture()
        fixture.data["handoff"]["clock_budget"]["TT"]["cell"] = "BUF_X1"
        self.assert_verdict(fixture.bundle(), 1, "8x2 TT CLK: handoff clock budget differs")

    def test_electrical_and_sta_failures(self):
        cases = (
            ("sta", ("coexistence", "TT", 2), REMOVE, "4x2 TT DOUT[0]: OpenSTA multi-master coexistence missing"),
            ("sta", ("sta", 8, "paths", "DOUT[3]", "early"), False, "8x4 FF DOUT[3]: missing OpenSTA early path"),
            ("sta", ("sta", 3, "paths", "DOUT[1]", "late"), REMOVE, "8x2 TT DOUT[1]: missing OpenSTA late path"),
            ("sta", ("sta", 0, "paths", "DOUT[0]"), REMOVE, "OpenSTA DOUT path coverage differs"),
            ("driver", ("driver", 0, "clk_ff", "fall"), 16, "4x2 TT CLK: rise/fall input capacitance differs"),
            ("driver", ("driver", 0, "points", "overload"), REMOVE, "4x2 TT overload CLK: missing standalone probe"),
            ("driver", ("driver", 0, "points", "operating", "clock_total_ff", "rise"), 64,
             "4x2 TT operating CLK: driver load accounting differs"),
            ("driver", ("driver", 0, "points", "operating", "remaining_clock_wire_ff"), 37.68,
             "4x2 TT operating CLK: remaining clock-wire C allowance differs"),
            ("driver", ("driver", 4, "points", "operating", "clock_slew_ps", "fall"), 160.000000001,
             "8x2 SS operating CLK: fall pin slew outside the qualified range"),
            ("driver", ("driver", 5, "points", "operating", "clock_slew_ps", "rise"), 1.99999,
             "8x2 FF operating CLK: rise pin slew outside the qualified range"),
            ("driver", ("driver", 0, "points", "operating", "propagated"), False,
             "4x2 TT operating CLK: missing propagated pin slew"),
            ("driver", ("driver", 0, "points", "operating", "sta_path"), False,
             "4x2 TT operating CLK: no OpenSTA path"),
            ("driver", ("driver", 0, "points", "legal-max", "accepted"), False,
             "4x2 TT legal-max CLK: expected probe acceptance"),
            ("driver", ("driver", 0, "points", "overload", "accepted"), True,
             "4x2 TT overload CLK: expected probe refusal"),
            ("driver", ("driver", 0, "points", "operating", "dout", "DOUT[0]"), REMOVE,
             "4x2 TT operating DOUT[0]: missing or unexpected DOUT load"),
            ("driver", ("driver", 0, "points", "operating", "dout", "DOUT[1]", "total_ff"), 3.1,
             "4x2 TT operating DOUT[1]: DOUT load accounting differs"),
            ("driver", ("driver", 0, "points", "operating", "dout", "DOUT[0]"),
             dict(wire_ff=0.900000000001, receiver_ff=3.1, total_ff=4.000000000001),
             "4x2 TT operating DOUT[0]: load exceeds the rated output limit"),
        )
        for name, path, value, diagnostic in cases:
            with self.subTest(path=(name, *path)):
                fixture = Fixture()
                edit(fixture.data[name], path, value)
                self.assert_verdict(fixture.bundle(), 1, diagnostic)

    def test_undeclared_report_output_pins_preempt_missing_read(self):
        cases = [
            ("sta", ("sta", 0, "paths"), "4x2 TT", dict(early=True, late=True)),
            *(("driver", ("driver", 3, "points", point, "dout"), f"8x2 TT {point}",
               dict(wire_ff=0.9, receiver_ff=3.1, total_ff=4))
              for point in ("operating", "legal-max", "overload")),
        ]
        for name, path, label, value in cases:
            with self.subTest(path=(name, *path)):
                fixture = Fixture()
                edit(fixture.data[name], (*path, "DOUT[3]"), value)
                diagnostic = f"{name} report {label} DOUT[3]: undeclared output pin"
                self.assert_verdict(fixture.bundle(), 2, diagnostic)
                fixture.data["timing"]["reads"].pop()
                self.assert_verdict(fixture.bundle(), 2, diagnostic)

    def test_clock_probe_points_check_physical_load_despite_sta_path(self):
        cases = (
            ("operating", "overload", True, "operating CLK: clock load outside the driver rating"),
            ("legal-max", "operating", True, "legal-max CLK: legal-max probe misses the rated load"),
            ("overload", "legal-max", False, "overload CLK: overload probe does not exceed the driver rating"),
        )
        for point, source, accepted, diagnostic in cases:
            with self.subTest(point=point):
                fixture = Fixture()
                points = fixture.data["driver"]["driver"][0]["points"]
                points[point] = points[source] | dict(accepted=accepted)
                self.assertTrue(points[point]["sta_path"])
                self.assert_verdict(fixture.bundle(), 1, diagnostic)

        fixture = Fixture()
        rating = fixture.plan["driver"][0]["rated_ff"]
        row = fixture.data["driver"]["driver"][0]
        rating[0] = row["rated_ff"][0] = 30.64
        row["points"]["operating"]["clock_slew_ps"]["rise"] = 2
        self.assert_verdict(fixture.bundle(), 0, PASS)
        rating[0] = row["rated_ff"][0] = 31
        self.assert_verdict(fixture.bundle(), 1, "4x2 TT operating CLK: clock load outside the driver rating")

    def test_coverage_and_handoff_failures(self):
        cases = (
            ("timing", ("reads", -1), REMOVE, "family timing reads: expected 18, got 17"),
            ("timing", ("constraints", -1), REMOVE, "family signed constraint endpoints: expected 72, got 71"),
            ("power", ("power", -1), REMOVE, "family power holdouts: expected 27, got 26"),
            ("legacy", ("queries", 0, "paths", "read output DOUT[0] min_rise rise"), REMOVE,
             "4x2 legacy path queries: expected 864, got 863"),
            ("legacy", ("decks", -1), REMOVE, "4x2 legacy timing decks: expected 30, got 29"),
            ("legacy", ("queries", 0, "paths", "read output DOUT[0] min_rise rise"), False,
             "legacy path verdict differs for read output DOUT[0] min_rise rise"),
            ("legacy", ("decks", 0, "passed"), False, "4x2 TT on-grid read: legacy timing deck failed"),
            ("sta", ("sta", -1), REMOVE, "OpenSTA master/corner observations: expected 9, got 8"),
            ("driver", ("driver", -1), REMOVE, "standalone driver probes: expected 9, got 8"),
            ("handoff", ("files", "functional_verilog"), REMOVE,
             "8x2 handoff: missing or incorrect functional_verilog"),
            ("handoff", ("files", "FF-late"), REMOVE, "8x2 handoff: missing or incorrect FF-late"),
            ("handoff", ("master",), "8x4", "8x2 handoff: wrong controller macro"),
            ("handoff", ("ports", "8x2", "cdl", 2), REMOVE,
             "8x2 handoff: inconsistent SPICE rails or CDL terminal order"),
            ("handoff", ("clock_budget", "FF"), REMOVE, "8x2 FF CLK: handoff clock budget differs"),
            ("guide", ("guide", -1), REMOVE, "relocated-kit guide replays: expected 6, got 5"),
            ("guide", ("guide", 0, "late"), False, "OpenSTA TT: relocated-kit guide replay failed"),
            ("guide", ("guide", 0, "files"), [], "OpenSTA TT: relocated-kit guide replay failed"),
            ("guide", ("guide", 0, "command_sha256"), digest(b"changed command"),
             "OpenSTA TT: relocated-kit guide replay failed"),
        )
        for name, path, value, diagnostic in cases:
            with self.subTest(path=(name, *path)):
                fixture = Fixture()
                edit(fixture.data[name], path, value)
                self.assert_verdict(fixture.bundle(), 1, diagnostic)

    def paired_fixture(self, name):
        fixture = Fixture()
        if name == "timing":
            fixture.data["guide"]["guide"][0]["late"] = False
        else:
            fixture.data["timing"]["reads"][0]["fresh"]["DOUT[0]"]["delay_ps"] = 101
        return fixture

    def test_donor_report_swaps_with_recipient_anchors_fixed(self):
        donor = Fixture()
        donor.data["timing"]["reads"][0]["fresh"]["DOUT[0]"]["delay_ps"] = 100.01
        donor.data["power"]["power"][0]["measured"] = 2.75
        donor.data["sta"]["coexistence"]["TT"].reverse()
        donor.data["driver"]["driver"][0]["points"]["operating"]["clock_slew_ps"]["rise"] = 30
        rail = donor.data["handoff"]["ports"]["8x2"]
        rail["rails"][0] = rail["cdl"][-2] = "vdd"
        donor.data["guide"]["guide"].reverse()
        donor.data["legacy"]["decks"].reverse()
        donor_bundle = donor.bundle()
        self.assert_verdict(donor_bundle, 0, PASS)

        for name, receipt in donor_bundle.reports.items():
            for paired in (False, True):
                with self.subTest(report=name, paired=paired):
                    recipient = self.paired_fixture(name) if paired else Fixture()
                    bundle = recipient.bundle()
                    self.assertEqual(donor.run_id, recipient.run_id)
                    self.assertEqual(donor_bundle.installed, bundle.installed)
                    self.assertEqual(donor.plan, recipient.plan)
                    self.assertNotEqual(receipt.body, bundle.reports[name].body)
                    replacement = SramFamilyReplayReport(0, digest(receipt.body), receipt.body)
                    swapped = replace(bundle, reports=bundle.reports | {name: replacement})
                    self.assert_verdict(swapped, 2, f"{name} report: recipient report anchor mismatch")

    def test_refused_anchors_paths_tokens_and_exit_codes_alone_and_paired(self):
        cases = (
            ("handoff", ("files", "cdl", "sha256"), digest(b"unrelated file"), "conflicting installed digest"),
            ("handoff", ("files", "cdl", "path"), "libs.ref/zpdk45_sram/cdl", "ancestor/descendant path collision"),
            ("handoff", ("ports", "8x2", "rails", 0), " VDD", "invalid SPICE rail/CDL token"),
            ("handoff", ("ports", "8x2", "rails", 1), "vDd", "case-colliding SPICE rail/CDL tokens"),
            ("handoff", ("ports", "8x2", "cdl", 1), "CLK\tCS", "invalid SPICE rail/CDL token"),
            ("handoff", ("ports", "8x2", "cdl", 1), "clk", "case-colliding SPICE rail/CDL tokens"),
            ("handoff", ("ports", "8x2", "cdl", -2), "vdd", "case-colliding SPICE rail/CDL tokens"),
        )
        for paired in (False, True):
            for name, path, value, diagnostic in cases:
                with self.subTest(path=(name, *path), paired=paired):
                    fixture = self.paired_fixture(name) if paired else Fixture()
                    edit(fixture.data[name], path, value)
                    self.assert_verdict(fixture.bundle(), 2, diagnostic)
            with self.subTest(check="tool lock", paired=paired):
                bundle = (self.paired_fixture("anchors") if paired else Fixture()).bundle()
                anchors = json.loads(bundle.anchors)
                anchors["tool_lock_sha256"] = digest(b"wrong tool lock")
                self.assert_verdict(replace(bundle, anchors=encode(anchors)), 2, "anchors: wrong tool lock")
            for name in Fixture().data:
                with self.subTest(check="tool exit", report=name, paired=paired):
                    fixture = self.paired_fixture(name) if paired else Fixture()
                    bundle = fixture.bundle()
                    receipt = replace(bundle.reports[name], exit_code=1)
                    changed = replace(bundle, reports=bundle.reports | {name: receipt})
                    self.assert_verdict(changed, 2, f"{name} report: nonzero tool exit code")
                    body = encode(fixture.envelope(name) | {"exit_code": 1})
                    self.assert_verdict(fixture.bundle({name: body}), 2, f"{name} report: nonzero tool exit code")

    def test_spice_token_length_boundary(self):
        fixture = Fixture()
        report = fixture.data["driver"]["driver"][0]
        fixture.plan["driver"][0]["cell"] = report["cell"] = "C" * 64
        self.assert_verdict(fixture.bundle(), 0, PASS)
        report["cell"] += "C"
        diagnostic = "driver report.data.driver[0].cell: invalid SPICE rail/CDL token"
        self.assert_verdict(fixture.bundle(), 2, diagnostic)
        fixture.data["timing"]["reads"].pop()
        self.assert_verdict(fixture.bundle(), 2, diagnostic)

    def test_invalid_shapes_and_sizes_preempt_electrical_failure(self):
        cases = (
            ("power", ("power", 0, "measured"), True, "expected bounded number"),
            ("power", ("power", 0, "workload", "cycles"), True, "expected integer"),
            ("power", ("power", 0, "workload", "cycles"), 1000001, "expected integer"),
            ("power", ("power", 0, "workload", "cycles"), 8.0, "expected integer"),
            ("power", ("power", 0, "workload", "period_ps"), 0, "expected positive number"),
            ("power", ("power", 0, "total_load_ff"), -1, "expected nonnegative number"),
            ("power", ("power", 0, "measured"), 1e30, "expected bounded number"),
            ("power", ("power", 0, "gross_supply"), 1, "expected boolean"),
            ("power", ("power", 0, "condition"), [], "invalid power condition"),
            ("power", ("power", 0, "mode"), "standby", "unexpected value"),
            ("power", ("power", 0, "measured"), REMOVE, "missing or unexpected fields"),
            ("power", ("power", 0, "new_field"), True, "missing or unexpected fields"),
            ("power", ("power",), {}, "invalid inventory size"),
            ("power", ("power",), [None] * 37, "invalid inventory size"),
            ("power", ("power", 0, "workload", "trace_sha256"), "z" * 64, "invalid SHA-256"),
            ("timing", ("reads", 0, "neighbor", "DOUT[0]"), [1, 0], "reversed bounds"),
            ("timing", ("reads", 0, "neighbor", "DOUT[0]"), [0], "invalid inventory size"),
            ("timing", ("reads", 0, "neighbor", "DOUT[0]"), REMOVE, "missing or unexpected DOUT evidence"),
            ("timing", ("reads", 0, "stimulus", "row"), 8, "expected integer"),
            ("sta", ("coexistence", "TT", 2), "8x2", "duplicate linked master"),
            ("driver", ("driver", 0, "points", "legal-max", "clock_slew_ps", "fall"), REMOVE,
             "missing or unexpected fields"),
            ("driver", ("driver", 0, "rated_ff"), [64, 0.25], "reversed bounds"),
            ("legacy", ("queries", 0, "paths", "extra query"), True, "invalid inventory size"),
            ("legacy", ("decks",), [None] * 31, "invalid inventory size"),
            ("handoff", ("files", "cdl", "path"), "", "invalid installed path"),
            ("handoff", ("files", "cdl", "path"), "/kit/cdl", "invalid installed path"),
            ("handoff", ("files", "cdl", "path"), "kit/./cdl", "invalid installed path"),
            ("handoff", ("files", "cdl", "path"), "kit/../cdl", "invalid installed path"),
            ("handoff", ("files", "cdl", "path"), "kit\\cdl", "invalid installed path"),
            ("handoff", ("files", "cdl", "path"), "kit//cdl", "invalid installed path"),
            ("handoff", ("files", "cdl", "path"), "k" * 241, "invalid installed path"),
            ("handoff", ("files", "cdl", "path"), "part/" * 16 + "cdl", "invalid installed path"),
            ("handoff", ("files", "cdl", "path"), "unbound.cdl", "unbound installed path"),
        )
        for name, path, value, diagnostic in cases:
            with self.subTest(path=(name, *path), diagnostic=diagnostic):
                fixture = self.paired_fixture(name)
                edit(fixture.data[name], path, value)
                self.assert_verdict(fixture.bundle(), 2, diagnostic)
        fixture = self.paired_fixture("timing")
        fixture.data["timing"]["reads"][1] = fixture.data["timing"]["reads"][0]
        self.assert_verdict(fixture.bundle(), 2, "duplicate observation 4x2 TT on-grid")
        fixture = self.paired_fixture("guide")
        files = fixture.data["guide"]["guide"][0]["files"]
        files.append(files[0])
        self.assert_verdict(fixture.bundle(), 2, "duplicate installed file reference")

    def test_invalid_plan_preempts_electrical_failure(self):
        cases = (
            (("reads", -1), REMOVE, "incomplete comparison plan"),
            (("grids", "4x2", "clock_ps", 1), 2, "grid axis must increase"),
            (("reads", 0, "stimulus", "neighbor_row"), 3, "invalid neighbor row"),
            (("reads", 0, "stimulus", "neighbor"), 1, "invalid neighbor history"),
            (("reads", 0, "stimulus", "row"), 4, "invalid target row or words"),
            (("reads", 0, "stimulus", "step_ps"), 81, "invalid replay step or period"),
            (("reads", 0, "stimulus", "clock_ps"), 30,
             "anchors.plan.reads 4x2 TT on-grid: stimulus does not match grid"),
            (("reads", 1, "stimulus", "clock_ps"), 40, "stimulus does not match grid"),
            (("constraints", 0, "pin"), "A[2]", "invalid constraint input arc"),
            (("constraints", 0, "saved_offset_ps"), -6, "saved offset outside applied stimulus"),
            (("constraints", 0, "direction"), "fall", "bracket endpoints must share the same stimulus"),
            (("driver", 0, "dout_limit_ff", "DOUT[0]"), REMOVE, "missing or unexpected DOUT limits"),
            (("driver", 0, "clk_ff", "rise"), 0, "invalid pinned CLK capacitance or driver rating"),
            (("guide", 0, "files", 0), REMOVE, "missing installed loader or 8x2 Liberty side"),
        )
        for path, value, diagnostic in cases:
            with self.subTest(path=path):
                fixture = self.paired_fixture("anchors")
                edit(fixture.plan, path, value)
                self.assert_verdict(fixture.bundle(), 2, diagnostic)

        fixture = self.paired_fixture("anchors")
        row = fixture.plan["constraints"][1]
        row["applied_offset_ps"] = row["saved_offset_ps"] = -3
        self.assert_verdict(fixture.bundle(), 2, "reversed signed bracket")

        fixture = self.paired_fixture("anchors")
        for row in fixture.plan["sta"][:2]:
            row["late"] = row["early"]
        self.assert_verdict(fixture.bundle(), 2, "early and late must be distinct installed views")

        fixture = self.paired_fixture("anchors")
        fixture.plan["handoff"]["TT-early"] = fixture.plan["handoff"]["TT-late"]
        self.assert_verdict(fixture.bundle(), 2, "Liberty view differs from the 8x2 STA plan")

        fixture = self.paired_fixture("anchors")
        fixture.plan["handoff"]["gds"] = fixture.plan["handoff"]["lef"]
        self.assert_verdict(fixture.bundle(), 2, "package roles must name distinct files")

    def test_invalid_bundle_receipts_and_cross_bindings(self):
        fixture = self.paired_fixture("guide")
        bundle = fixture.bundle()
        receipt = bundle.reports["guide"]
        self.assert_verdict(object.__new__(SramFamilyReplayBundle), 2, "uninitialized bundle")
        self.assert_verdict({}, 2, "expected SramFamilyReplayBundle")
        invalid_receipts = (
            (object.__new__(SramFamilyReplayReport), "uninitialized report receipt"),
            ({"body": receipt.body}, "invalid report receipt"),
            (replace(receipt, exit_code=True), "expected integer"),
            (replace(receipt, exit_code=10**4400), "expected integer"),
            (replace(receipt, sha256="a" * 63), "invalid SHA-256"),
            (replace(receipt, sha256=digest(b"different")), "receipt SHA-256 mismatch"),
            (replace(receipt, body=bytearray(receipt.body)), "expected report bytes"),
        )
        for index, (invalid, diagnostic) in enumerate(invalid_receipts):
            with self.subTest(receipt=index):
                swapped = replace(bundle, reports=bundle.reports | {"guide": invalid})
                self.assert_verdict(swapped, 2, diagnostic)
        self.assert_verdict(replace(bundle, reports={}), 2, "reports: missing or unexpected fields")
        self.assert_verdict(replace(bundle, installed=bundle.installed + b" "), 2, "inventory anchor mismatch")
        bundle_with_bad_anchor = replace(bundle, anchors=bundle.anchors.replace(b'"version":1', b'"version":true', 1))
        self.assert_verdict(bundle_with_bad_anchor, 2, "anchors.version: expected integer")
        cases = (
            ("run_id", digest(b"foreign run"), "recipient run identity mismatch"),
            ("kit_sha256", digest(b"unrelocated kit"), "relocated kit identity mismatch"),
            ("tool_lock_sha256", digest(b"wrong tools"), "guide report: wrong tool lock"),
            ("kind", "driver", "guide report.kind: unexpected value"),
            ("exit_code", True, "guide report.exit_code: expected integer"),
        )
        for field, value, diagnostic in cases:
            with self.subTest(header=field):
                body = encode(fixture.envelope("guide") | {field: value})
                self.assert_verdict(fixture.bundle({"guide": body}), 2, diagnostic)

    def test_installed_inventory_guards_preempt_electrical_failure(self):
        cases = (
            ([], "invalid inventory size"),
            ([None] * 4097, "invalid inventory size"),
            ([{"path": "kit/data", "sha256": digest(b"file")}] * 2, "duplicate installed path"),
            ([{"path": "kit", "sha256": digest(b"file")}, {"path": "kit/data", "sha256": digest(b"nested")}],
             "ancestor/descendant path collision"),
            ([{"path": "kit/data", "sha256": digest(b"file")}, {"path": "kit/data", "sha256": digest(b"other")}],
             "conflicting installed digest"),
        )
        for files, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                fixture = self.paired_fixture("installed")
                fixture.inventory["files"] = files
                self.assert_verdict(fixture.bundle(), 2, diagnostic)

    def test_hostile_json_preempts_electrical_failure(self):
        cases = (
            (b"", "empty or oversized JSON bytes"),
            (b" \n", "empty JSON document"),
            (b" " * ((1 << 20) + 1), "empty or oversized JSON bytes"),
            (b"\xff", "invalid UTF-8"),
            (b'{"version":1,"version":1}', "duplicate JSON key"),
            (b'{"value":1,"\x5cu0076alue":2}', "duplicate JSON key"),
            (b'{"value":NaN}', "non-finite JSON number"),
            (b'{"value":Infinity}', "non-finite JSON number"),
            (b'{"value":-Infinity}', "non-finite JSON number"),
            (b'{"value":1' + b"0" * 4400 + b"}", "oversized JSON integer"),
            (b'{"value":1e-1000000}', "oversized JSON number"),
            (b"[" * 12000 + b"0" + b"]" * 12000, "JSON nesting limit exceeded"),
            (b'{"value":"' + rb'\"' * (1 << 15), "unclosed JSON string"),
            (b"}", "unbalanced JSON"),
            (b"{", "unbalanced JSON"),
            (b"{,}", "malformed JSON"),
            (encode({str(index): 0 for index in range(1025)}), "oversized JSON object"),
        )
        fixture = self.paired_fixture("guide")
        for raw, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic, byte_count=len(raw)):
                bundle = fixture.bundle({"guide": raw})
                start = perf_counter()
                self.assert_verdict(bundle, 2, f"guide report: {diagnostic}")
                if diagnostic == "unclosed JSON string":
                    self.assertLess(perf_counter() - start, 1.0)
