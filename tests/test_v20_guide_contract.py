# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the offline guide contract through its public entry point."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

# Isolated discovery without a top-level directory leaves the checkout off sys.path.
CHECKOUT = str(Path(__file__).resolve().parents[1])
if CHECKOUT not in sys.path:
    sys.path.insert(0, CHECKOUT)

from checks.guide.v20_guide_contract import GuideVerdict, digest, verify


GUIDE = "docs/guide/"
INDEX = GUIDE + "README.md"
VERSIONS = GUIDE + "versions.md"
LIMITS = "docs/limits.md"
NOTES = "docs/release-notes.md"
STATUS = "docs/status.md"
TOOL_PATH = "env/tools.lock.json"
REFERENCE = GUIDE + "reference/devices.md"
EXIT_NAME = "mixed/integrated"
MACRO_VIEW = "libs.ref/sram/sram.gds"
LIMIT_STATEMENTS = (
    "Predictive scope: Predictive only. No manufacturing or sign-off.",
    "Warnings: Density windows, optional tclreadline and the ignored LibreLane OUTLINE mapping.",
    "Extraction leaves out: Fill capacitance, substrate coupling, inductance and frequency dependence.",
    "IO qualification: No qualification for ESD, latch-up, bonding, probing or bumps.",
    "PLL: No validated PLL is provided.",
    "Vertical PNP: No validated vertical PNP is provided.",
    "LibreLane hard macros: No supported hard macro flow is provided.",
)
DIAGNOSTICS = {
    "invalid-description": "python tools/zpdk45_top.py examples/bad-description.json --out build/refused\n",
    "physical-mismatch": (
        "python tools/zpdk45_lvs.py --layout build/die.gds --netlist examples/wrong.cdl --report build/lvs.txt\n"
    ),
    "missing-or-stale-extraction": (
        "python tools/zpdk45_pex.py --layout build/die.gds --design examples/stale.json --output build/refused.cir\n"
    ),
}


def marked(label, command):
    return f"<!-- guide: {label} -->\n```sh\n{command}```\n\n"


def artifact_path(chapter, kind):
    return f"build/{chapter}/{kind}.txt"


def add_readback(artifacts, chapter, kind, label, value, unit, **conditions):
    artifacts[artifact_path(chapter, kind)]["readbacks"][label] = {
        "value": value, "unit": unit, "conditions": conditions,
    }


def make_artifacts():
    kinds = {
        "analog": ("drc", "lvs", "rc", "netlist", "waveform"),
        "digital": ("drc", "lvs", "rc", "netlist", "timing", "waveform", "report", "power"),
        "ring": ("drc", "lvs", "rc", "waveform"),
        "die": ("drc", "lvs", "rc", "timing", "bench", "layout", "waveform"),
    }
    artifacts = {
        artifact_path(chapter, kind): {"kind": kind, "data": f"sample {chapter} {kind}\n", "readbacks": {}}
        for chapter, names in kinds.items() for kind in names
    }
    waveforms = {
        "analog": "time_ns,VREG_V\n0,0\n17,0.811\n200,0.812\n",
        "ring": "clock_edge,SENSE_V,CODE,DONE\n8,0.6,0,0\n9,0.44,7,1\n",
        "die": (
            "clock_edge,REGULATED_V,CODE,DONE,DQ,VDDIO_V,SHIFT_V\n"
            "8,0.809,0,0,0,1.8,0\n9,0.809,7,1,0,1.8,1.79\n12,0.809,7,1,0xA,1.8,1.79\n"
        ),
    }
    for chapter, waveform in waveforms.items():
        artifacts[artifact_path(chapter, "waveform")]["data"] = waveform

    def data_digest(chapter, kind):
        return digest(artifacts[artifact_path(chapter, kind)]["data"])

    add_readback(artifacts, "analog", "netlist", "Netlist identity",
                 data_digest("analog", "netlist"), "—", design="LDO")
    add_readback(artifacts, "analog", "waveform", "Local output voltage", "0.812", "V",
                 node="VREG", load="10 µA", sample="200 ns")
    add_readback(artifacts, "analog", "waveform", "Settling time", "12", "ns",
                 load="10 µA", step="5 ns", band="2 mV")
    add_readback(artifacts, "digital", "netlist", "Preserved macro", "SRAM", "—", instance="memory")
    add_readback(artifacts, "digital", "netlist", "Macro port order", "CLK, Q[0]", "—", instance="memory")
    add_readback(artifacts, "digital", "timing", "Clock slew", "91", "ps", clock="CLK", corner="tt")
    add_readback(artifacts, "digital", "timing", "Clock load", "11", "fF", clock="CLK", corner="tt")
    add_readback(artifacts, "digital", "timing", "Timing path", "CLK to Q[0]", "—", corner="tt", analysis="setup")
    add_readback(artifacts, "digital", "waveform", "Stored word", "0xA", "word", address="2", sample="edge 8")
    add_readback(artifacts, "digital", "report", "Scan flow", "Explicit instances only", "—", cell="SDFF_X1")
    add_readback(artifacts, "digital", "power", "Power", "0.31", "µW", activity="one write per cycle", sample="20 ns")
    add_readback(artifacts, "ring", "waveform", "Named plate", "SENSE", "—", domain="analog")
    add_readback(artifacts, "ring", "waveform", "Plate voltage", "0.44", "V",
                 plate="SENSE", load="2 pF", sample="falling crossing")
    add_readback(artifacts, "ring", "waveform", "Crossing direction", "falling", "—", plate="SENSE", threshold="0.5 V")
    for chapter in ("ring", "die"):
        add_readback(artifacts, chapter, "waveform", "Converter code", "7", "code",
                     pad="CODE[0:3]", load="2 pF", sample="completion")
        add_readback(artifacts, chapter, "waveform", "Converter completion edge", "9", "edge",
                     pad="DONE", load="2 pF", clock="CLK")
    add_readback(artifacts, "die", "layout", "Die width", "120", "µm", boundary="outer pad edge")
    add_readback(artifacts, "die", "layout", "Die height", "130", "µm", boundary="outer pad edge")
    add_readback(artifacts, "die", "layout", "Kit identity", "user-kit 2.0", "—", selection="installed")
    add_readback(artifacts, "die", "lvs", "Independent LVS", "match", "—", reference="examples/independent.cdl")
    add_readback(artifacts, "die", "drc", "Density warnings", "4", "warnings", rules="metal density")
    for kind, label in (("rc", "RC input"), ("bench", "Bench input")):
        add_readback(artifacts, "die", kind, label, data_digest("die", kind), "—", file=artifact_path("die", kind))
    add_readback(artifacts, "die", "waveform", "Regulated voltage", "0.809", "V",
                 pad="REGULATED", load="10 µA", sample="200 ns")
    add_readback(artifacts, "die", "waveform", "SRAM pad readback", "0xA", "word",
                 pads="DQ[0:3]", address="2", sample="edge 12")
    add_readback(artifacts, "die", "waveform", "IO ring voltage", "1.8", "V",
                 pad="VDDIO", nominal="1.8 V", sample="edge 12")
    add_readback(artifacts, "die", "waveform", "Level shifter output", "1.79", "V",
                 pad="SHIFT", direction="core to IO", load="2 pF", sample="edge 9")
    return artifacts


def make_snapshot(release, chapter_pages):
    reference_pages = {
        GUIDE + f"reference/{name}.md": f"# Reference\n\n| Item | Release |\n| --- | --- |\n| {name} | {release} |\n"
        for name in ("devices", "models", "rules", "layers", "stack", "standard-cells", "io-cells")
    }
    index_links = "".join(f"- [{path}]({path.removeprefix(GUIDE)})\n"
                          for path in (*chapter_pages, *reference_pages, VERSIONS))
    scope = (
        f"Selected release: {release}\n"
        "Selectable releases: 2.0, 1.7\n"
        "Measured scope: LDO, Digital and SRAM, Ring and converter, Integrated die\n"
    )
    if release != "2.0":
        scope = scope.replace(", Integrated die", "")
    pages = {
        **chapter_pages, **reference_pages,
        INDEX: f"# Guide\n\n{scope}\n{index_links}- [Limits](../limits.md)\n",
        VERSIONS: f"# Versions\n\n{scope}\n[Notes](../release-notes.md)\n",
        NOTES: f"# Release notes\n\n{scope}\n[Guide](guide/README.md#guide)\n",
        LIMITS: f"# Limits\n\n{scope}\n" + "\n".join(LIMIT_STATEMENTS) + "\n",
        STATUS: (
            "# Check results\n\n| Covers | Result | Wall seconds | Key numbers |\n"
            f"| --- | --- | --- | --- |\n| Guide {release} | pass | 1.0 | |\n"
        ),
    }
    files = {
        "tech/layers.json": digest(f"layers for {release}"),
        TOOL_PATH: digest("pinned tool lock"),
        "examples/independent.cdl": digest("independent reference"),
    }
    inputs = {"tech/layers.json": files["tech/layers.json"]}
    checks = {"guide": digest(f"guide replay for {release}")}
    return {
        "checkout": "current/source" if release == "2.0" else "previous/source",
        "release": release, "pages": pages, "files": files,
        "references": {
            "inputs": inputs, "input_digest": digest({"release": release, "files": inputs}),
            "pages": reference_pages, "output_digest": digest(reference_pages),
        },
        "check_inputs": checks,
        "status": {
            "release": release, "inputs": dict(checks), "page_digest": digest(pages[STATUS]),
            "results": {"guide": f"| Guide {release} | pass | 1.0 | |"},
        },
    }


def complete_bundle():
    macro_views = {f"libs.ref/sram/sram.{ext}": digest(f"contents of {ext}") for ext in ("gds", "lef", "cdl")}
    kit = {
        "name": "user-kit", "release": "2.0", "views": {"tech/kit.json": digest("installed 2.0"), **macro_views},
        "macros": {"SRAM": {"ports": ["CLK", "Q[0]"], "views": macro_views}},
    }
    lock = digest("pinned tool lock")
    artifacts = make_artifacts()
    chapters, pages, probes = {}, {}, {}
    for name, release in (("analog", "1.4"), ("digital", "1.5"), ("ring", "1.6–1.7"), ("die", "2.0")):
        path = GUIDE + name + ".md"
        output = {path: item for path, item in artifacts.items() if path.startswith(f"build/{name}/")}
        script = f"python tools/zpdk45_top.py --out build/{name}\n"
        second = f"python tools/zpdk45_pex.py --out build/{name}\n"
        commands = {f"{name}-assemble": script, f"{name}-extract": second}
        chapter = f"# {name.title()} chapter\n\nMilestone: {release}\n\n"
        chapter += "".join(marked(label, command) for label, command in (commands | DIAGNOSTICS).items())
        chapter += "Outputs: " + ", ".join(f"`{path}`" for path in output) + "\n\n"
        chapter += "| Readback | Value | Unit | Conditions | Artifact |\n| --- | --- | --- | --- | --- |\n"
        for artifact, record in output.items():
            for label, reading in record["readbacks"].items():
                conditions = "; ".join(f"{key}={value}" for key, value in reading["conditions"].items())
                chapter += f"| {label} | {reading['value']} | {reading['unit']} | {conditions} | `{artifact}` |\n"
        pages[path] = chapter
        inputs = {"tech/kit.json": kit["views"]["tech/kit.json"]}
        if name in ("digital", "die"):
            inputs.update(macro_views)
        if name == "die":
            inputs["examples/independent.cdl"] = digest("independent reference")
            inputs.update((path, digest(record["data"])) for path, record in output.items()
                          if record["kind"] in {"rc", "bench"})
        macro = "SRAM" if name in ("digital", "die") else None
        fingerprint = digest({"files": inputs, "kit": digest(kit), "macro": macro})
        chapters[name] = {
            "page": path, "inputs": inputs, "input_digest": fingerprint, "tool_lock": lock, "macro": macro,
            "commands": [{"label": label, "script_digest": digest(command), "exit_code": 0}
                         for label, command in commands.items()],
            "artifacts": {path: digest(record) for path, record in output.items()}, "shared": {},
        }
        probes[name] = {
            "label": f"{name}-assemble",
            "present": {
                "script_digest": digest(script), "exit_code": 0, "resolved_kit": "kits/renamed", "reason": "ok",
                "requested_kit": "kits/renamed", "kit_present": True,
            },
            "removed": {
                "script_digest": digest(script), "exit_code": 2, "resolved_kit": None, "reason": "missing-kit",
                "requested_kit": "kits/renamed", "kit_present": False,
            },
        }

    current = make_snapshot("2.0", pages)
    previous = make_snapshot("1.7", {path: page for path, page in pages.items() if path != GUIDE + "die.md"})
    # Share the die waveform from the registered exit while retaining the public run.
    run = chapters["die"]
    path = artifact_path("die", "waveform")
    shared_hash = run["artifacts"].pop(path)
    run["shared"][path] = {
        "exit": EXIT_NAME, "command": "die-assemble", "script_digest": run["commands"][0]["script_digest"],
    }
    current["check_inputs"][EXIT_NAME] = current["status"]["inputs"][EXIT_NAME] = run["input_digest"]
    row = "| Integrated die | pass | 2.0 | density warnings: 4 |"
    current["status"]["results"][EXIT_NAME] = row
    current["pages"][STATUS] += row + "\n"
    current["status"]["page_digest"] = digest(current["pages"][STATUS])
    return {
        "previous_release": "1.7", "selected": kit, "installed": deepcopy(kit), "tool_lock": lock,
        "guide_since": {path: ("1.7" if path in previous["pages"] else "2.0")
                        for path in current["pages"] if path.startswith(GUIDE)},
        "current": current, "previous": previous, "chapters": chapters, "artifacts": artifacts,
        "exits": {EXIT_NAME: {"release": "2.0", "input_digest": run["input_digest"], "tool_lock": lock,
                              "exit_code": 0, "artifacts": {path: {
                                  "digest": shared_hash, "command": "die-assemble",
                                  "script_digest": run["commands"][0]["script_digest"],
                              }}}},
        "relocation": {"checkout": "relocated/source", "intended_kit": "kits/renamed",
                       "kit_digest": digest(kit), "probes": probes},
    }


class GuideContractTests(unittest.TestCase):
    def setUp(self):
        self.bundle = complete_bundle()

    def assert_status(self, status, bundle=None, finding=None):
        verdict = verify(self.bundle if bundle is None else bundle)
        self.assertIsInstance(verdict, GuideVerdict)
        self.assertIs(type(verdict.status), int)
        self.assertEqual(verdict.status, status, verdict.findings)
        if finding:
            self.assertTrue(any(finding in issue for issue in verdict.findings), verdict.findings)
        return verdict

    def edit(self, page, old, new, release="current"):
        pages = self.bundle[release]["pages"]
        self.assertIn(old, pages[page])
        pages[page] = pages[page].replace(old, new, 1)

    def claim_defect(self):
        self.edit(GUIDE + "analog.md", "| 0.812 |", "| 0.750 |")

    def rebind_artifact(self, chapter, kind):
        path = artifact_path(chapter, kind)
        sha = digest(self.bundle["artifacts"][path])
        run = self.bundle["chapters"][chapter]
        if path in run["shared"]:
            name = run["shared"][path]["exit"]
            self.bundle["exits"][name]["artifacts"][path]["digest"] = sha
        else:
            run["artifacts"][path] = sha

    def remove_printed_readback(self, chapter, label):
        page = self.bundle["chapters"][chapter]["page"]
        lines = self.bundle["current"]["pages"][page].splitlines()
        row = next(line for line in lines if line.startswith(f"| {label} |"))
        self.edit(page, row + "\n", "")

    def test_complete_bundle_and_utf8_json(self):
        before = deepcopy(self.bundle)
        self.assertEqual(self.assert_status(0), GuideVerdict(0))
        serialized = json.dumps(self.bundle, ensure_ascii=False)
        self.assert_status(0, serialized)
        self.assert_status(0, serialized.encode("utf-8"))
        self.assertEqual(self.bundle, before)

    def test_regulated_voltage_claim_and_restoration(self):
        original = self.bundle["current"]["pages"][GUIDE + "analog.md"]
        self.claim_defect()
        self.assert_status(1, finding="Local output voltage")
        self.bundle["current"]["pages"][GUIDE + "analog.md"] = original
        self.assert_status(0)

    def test_converter_completion_edge_claim_and_restoration(self):
        for chapter in ("ring", "die"):
            with self.subTest(chapter=chapter):
                page = GUIDE + chapter + ".md"
                self.edit(page, "Converter completion edge | 9", "Converter completion edge | 8")
                self.assert_status(1, finding="Converter completion edge")
                self.edit(page, "Converter completion edge | 8", "Converter completion edge | 9")
                self.assert_status(0)

    def test_integrated_subsystem_observation_missing(self):
        for label in ("SRAM pad readback", "Regulated voltage", "Converter code", "IO ring voltage",
                      "Level shifter output"):
            with self.subTest(label=label):
                self.bundle = complete_bundle()
                self.remove_printed_readback("die", label)
                self.assert_status(1, finding=f"missing readback {label}")

    def test_missing_chapter_and_artifact_pointer(self):
        del self.bundle["current"]["pages"][GUIDE + "analog.md"]
        self.assert_status(1, finding="missing milestone chapter")
        self.bundle = complete_bundle()
        self.edit(GUIDE + "ring.md", f"`{artifact_path('ring', 'rc')}`", "an RC file")
        self.assert_status(1, finding="missing artifact pointer")

    def test_milestone_and_printed_readback_rules(self):
        cases = (
            ("analog", "Milestone: 1.4\n", "", "missing or wrong milestone"),
            ("analog", "Milestone: 1.4", "Milestone: 2.0", "missing or wrong milestone"),
            ("analog", "| 0.812 | V |", "| 0.812 | mV |", "Local output voltage differs from artifact"),
            ("analog", "; sample=200 ns", "", "Local output voltage differs from artifact"),
            ("analog", "| Readback | Value |", "| Reading | Value |", "malformed measured readback table"),
        )
        for chapter, old, new, finding in cases:
            with self.subTest(old=old, new=new):
                self.bundle = complete_bundle()
                self.edit(GUIDE + chapter + ".md", old, new)
                self.assert_status(1, finding=finding)
        self.bundle = complete_bundle()
        self.bundle["guide_since"][GUIDE + "die.md"] = "1.8"
        self.assert_status(1, finding="integrated die belongs to release 2.0")

    def test_readback_power_activity_units_timing_and_port_order(self):
        for old, new in (("activity=one write per cycle", "load=1 pF"),
                         ("0.31 | µW", "0.31 | mW"), ("CLK to Q[0]", "CLK to Q[1]"),
                         ("CLK, Q[0]", "Q[0], CLK")):
            with self.subTest(old=old):
                self.bundle = complete_bundle()
                self.edit(GUIDE + "digital.md", old, new)
                self.assert_status(1, finding="differs from artifact")

    def test_captured_readbacks_are_checked_before_printed_claims(self):
        label = "Local output voltage"
        cases = (
            ("sample", f"captured {label}: missing sampling conditions"),
            ("readback", f"missing captured readback {label}"),
            ("kind", f"captured {label}: wrong artifact kind or units"),
            ("unit", f"captured {label}: wrong artifact kind or units"),
        )
        for paired in (False, True):
            for change, finding in cases:
                with self.subTest(change=change, paired=paired):
                    self.bundle = complete_bundle()
                    if paired:
                        self.claim_defect()
                    artifacts = self.bundle["artifacts"]
                    waveform = artifacts[artifact_path("analog", "waveform")]["readbacks"]
                    if change == "sample":
                        del waveform[label]["conditions"]["sample"]
                    elif change == "readback":
                        del waveform[label]
                    elif change == "kind":
                        artifacts[artifact_path("analog", "drc")]["readbacks"][label] = waveform.pop(label)
                        self.rebind_artifact("analog", "drc")
                    else:
                        waveform[label]["unit"] = "A"
                    self.rebind_artifact("analog", "waveform")
                    self.assert_status(2, finding=finding)

        self.bundle = complete_bundle()
        self.remove_printed_readback("analog", label)
        self.assert_status(1, finding=f"missing readback {label}")

    def test_captured_values_must_support_the_bound_design(self):
        cases = (
            ("die", "lvs", "Independent LVS", "match", "mismatch", "independent reference match is missing"),
            ("die", "layout", "Kit identity", "user-kit 2.0", "other-kit 2.0", "kit identity differs"),
            ("digital", "netlist", "Macro port order", "CLK, Q[0]", "Q[0], CLK", "port order differs"),
        )
        for chapter, kind, label, old, value, finding in cases:
            with self.subTest(label=label):
                self.bundle = complete_bundle()
                self.bundle["artifacts"][artifact_path(chapter, kind)]["readbacks"][label]["value"] = value
                self.rebind_artifact(chapter, kind)
                self.edit(GUIDE + chapter + ".md", f"| {label} | {old} |", f"| {label} | {value} |")
                self.assert_status(2, finding=finding)

    def test_remaining_verifier_rules(self):
        def change_readback(chapter, kind, label, value, *, condition=None, print_value=False):
            reading = self.bundle["artifacts"][artifact_path(chapter, kind)]["readbacks"][label]
            record, key = (reading["conditions"], condition) if condition else (reading, "value")
            old = record[key]
            record[key] = value
            self.rebind_artifact(chapter, kind)
            if print_value:
                prefix = f"{condition}=" if condition else f"| {label} | "
                self.edit(GUIDE + chapter + ".md", prefix + old, prefix + value)

        def add_unbound_artifact():
            self.bundle["artifacts"]["build/unbound.txt"] = {"kind": "report", "data": "Report", "readbacks": {}}

        diagnostic = DIAGNOSTICS["physical-mismatch"]
        cases = (
            ("unitless load", 2, "captured Local output voltage: load needs an explicit unit",
             lambda: change_readback("analog", "waveform", "Local output voltage", "10", condition="load")),
            ("unselected macro", 2, "captured Preserved macro: macro identity differs from selected view",
             lambda: change_readback("digital", "netlist", "Preserved macro", "OTHER", print_value=True)),
            ("scan cell", 2, "captured Scan flow: scan support differs from the installed flow",
             lambda: change_readback("digital", "report", "Scan flow", "DFF_X1", condition="cell", print_value=True)),
            ("different plate", 2, "captured Plate voltage refers to a different plate",
             lambda: change_readback("ring", "waveform", "Plate voltage", "OTHER", condition="plate",
                                     print_value=True)),
            ("unprinted power", 1, "missing printed readback Power",
             lambda: self.remove_printed_readback("digital", "Power")),
            ("unbound artifact", 2, "artifact without a replay or exit binding", add_unbound_artifact),
            ("release checkout reused", 2, "invalid relocated installation",
             lambda: self.bundle["relocation"].update(checkout=self.bundle["previous"]["checkout"])),
            ("wrong exit release", 2, "unregistered or stale release exit",
             lambda: self.bundle["exits"][EXIT_NAME].update(release="1.7")),
            ("different RC file", 2, "RC input differs from replay input",
             lambda: change_readback("die", "rc", "RC input", "build/other-rc.txt", condition="file")),
            ("unexpected probe reason", 2, "relocated replay did not use the intended kit",
             lambda: self.bundle["relocation"]["probes"]["analog"]["present"].update(reason="fallback")),
            ("contradictory non-promise", 1, "missing or incomplete pll statement",
             lambda: self.edit(LIMITS, LIMIT_STATEMENTS[-3], LIMIT_STATEMENTS[-3] + " A validated PLL is provided.")),
            ("quoted heredoc marker", 1, "shell block contains a non-public command",
             lambda: self.edit(VERSIONS, "# Versions\n",
                               "# Versions\n\n" + marked("example", "echo 'a <<END b'\nunlisted-guide-helper\nEND\n"))),
            ("diagnostic help", 1, "diagnostic physical-mismatch lacks a relevant public invocation",
             lambda: self.edit(GUIDE + "analog.md", diagnostic, diagnostic.rstrip("\n") + " --help\n")),
        )
        for name, status, finding, mutate in cases:
            for paired in (False, True) if status == 2 else (False,):
                with self.subTest(rule=name, paired=paired):
                    self.bundle = complete_bundle()
                    if paired:
                        self.claim_defect()
                    mutate()
                    self.assert_status(status, finding=finding)

    def test_integrated_io_observations_must_be_captured(self):
        path = artifact_path("die", "waveform")
        for label, finding in (
            ("IO ring voltage", "IO ring readback needs the nominal 1.8 V condition"),
            ("Level shifter output", "missing captured readback Level shifter output"),
        ):
            with self.subTest(label=label):
                self.bundle = complete_bundle()
                readings = self.bundle["artifacts"][path]["readbacks"]
                if label == "IO ring voltage":
                    readings[label]["conditions"]["nominal"] = "1.0 V"
                else:
                    del readings[label]
                self.rebind_artifact("die", "waveform")
                self.assert_status(2, finding=finding)

    def test_measured_values_in_prose_match_the_capture(self):
        examples = (
            ("The **local output voltage** is `0.735 V`.", "Local output voltage"),
            ("The measured output settles at 0.735 V.", "Local output voltage"),
            ("0.735 V is the local output voltage.", "Local output voltage"),
            ("0.735 V at 200 ns is the local output voltage.", "Local output voltage"),
            ("0.735 V at 200 ns with a 1.0 V supply was measured as the local output voltage.",
             "Local output voltage"),
            ("At 200 ns with a 10 µA load, 0.735 V was measured as the local output voltage at VREG.",
             "Local output voltage"),
            ("The local output voltage is 0.735 V at 200 ns with a 1.0 V supply.", "Local output voltage"),
            ("0.735 V", "Local output voltage"),
            ("Settling time was\n13 ns under load.", "Settling time"),
            ("Settling time is 5 ns after the step.", "Settling time"),
        )
        for text, label in examples:
            with self.subTest(label=label, text=text):
                self.bundle = complete_bundle()
                self.edit(GUIDE + "analog.md", "Outputs: ", f"{text}\n\nOutputs: ")
                self.assert_status(1, finding=f"prose {label} differs")
        self.bundle = complete_bundle()
        explanation = (
            "At a 1.0 V supply, the local output voltage is 0.8120 V at 200 ns.\n"
            "Settling time was 12 ns after a 5 ns step."
        )
        self.edit(GUIDE + "analog.md", "Outputs: ", explanation + "\n\nOutputs: ")
        explanation = "Regulated voltage is 0.809 V and IO ring voltage is 1.8 V."
        self.edit(GUIDE + "die.md", "Outputs: ", explanation + "\n\nOutputs: ")
        self.assert_status(0)
        for explanation in (
            "With a 1.0 V supply, the local output voltage is 0.812 V at 200 ns.",
            "The local output voltage is 0.812 V at 200 ns with a 1.0 V supply.",
            "0.812 V at 200 ns is the local output voltage.",
            "0.812 V at 200 ns with a 1.0 V supply was measured as the local output voltage.",
            "With a 10 µA load, 0.812 V was measured as the local output voltage at VREG with a 1.0 V supply.",
        ):
            with self.subTest(explanation=explanation):
                self.bundle = complete_bundle()
                self.edit(GUIDE + "analog.md", "Outputs: ", explanation + "\n\nOutputs: ")
                self.assert_status(0)
        self.edit(GUIDE + "die.md", "Outputs: ",
                  "Regulated voltage is 0.809 V and 1.8 V is the IO ring voltage.\n\nOutputs: ")
        self.assert_status(0)

    def test_required_diagnostics(self):
        for label, command in DIAGNOSTICS.items():
            with self.subTest(label=label):
                self.bundle = complete_bundle()
                self.edit(GUIDE + "analog.md", marked(label, command), "")
                self.assert_status(1, finding="command or diagnostic")
                self.bundle = complete_bundle()
                self.edit(GUIDE + "analog.md", command, "python tools/zpdk45_top.py --help\n")
                self.assert_status(1, finding="lacks a relevant public invocation")

    def test_marked_commands_are_ordered_and_exact(self):
        for old, new, finding in (
            ("analog-extract", "analog-assemble", "missing, unmarked or out-of-order command"),
            ("--out build/analog", "--output build/analog", "printed command differs from replay"),
        ):
            with self.subTest(old=old):
                self.bundle = complete_bundle()
                self.edit(GUIDE + "analog.md", old, new)
                self.assert_status(1, finding=finding)
        self.bundle = complete_bundle()
        self.bundle["current"]["pages"][GUIDE + "analog.md"] += "\n<!-- guide: dangling -->\n"
        self.assert_status(1, finding="missing, unmarked or out-of-order command")

    def test_short_script_uses_the_immediately_preceding_marker(self):
        original = "python tools/zpdk45_top.py --out build/analog\n"
        script = "make pdk\n"
        self.edit(GUIDE + "analog.md", original, script)
        self.bundle["chapters"]["analog"]["commands"][0]["script_digest"] = digest(script)
        for state in ("present", "removed"):
            self.bundle["relocation"]["probes"]["analog"][state]["script_digest"] = digest(script)
        self.assert_status(0)

    def test_diagnostics_require_target_inputs(self):
        label = "physical-mismatch"
        for args in ("--version", "--layout --netlist", "--layout build/die.gds --report build/lvs.txt",
                     "--layout; echo --layout build/die.gds --netlist examples/wrong.cdl"):
            with self.subTest(args=args):
                self.bundle = complete_bundle()
                self.edit(GUIDE + "analog.md", DIAGNOSTICS[label], f"python tools/zpdk45_lvs.py {args}\n")
                self.assert_status(1, finding=f"diagnostic {label} lacks a relevant public invocation")
        self.bundle = complete_bundle()
        self.edit(GUIDE + "analog.md", DIAGNOSTICS[label], DIAGNOSTICS[label].replace("--netlist ", "--netlist="))
        self.assert_status(0)

    def test_changed_kit_or_macro_is_refused_before_content(self):
        view = MACRO_VIEW
        cases = (
            ("kit", "selected kit or macro view is unavailable"),
            ("macro", "missing selected macro before replay"),
            ("missing-view", "macro inventory disagrees with installed views"),
            ("different-view", "macro inventory disagrees with installed views"),
            ("port-order", "selected kit or macro view is unavailable"),
        )
        for with_claim in (False, True):
            for mutation, finding in cases:
                with self.subTest(with_claim=with_claim, mutation=mutation):
                    self.bundle = complete_bundle()
                    if with_claim:
                        self.claim_defect()
                    if mutation == "kit":
                        self.bundle["selected"]["name"] = "different-kit"
                    elif mutation == "macro":
                        self.bundle["chapters"]["digital"]["macro"] = "OTHER"
                    elif mutation == "missing-view":
                        del self.bundle["installed"]["views"][view]
                    elif mutation == "different-view":
                        self.bundle["installed"]["views"][view] = digest("different GDS")
                    else:
                        self.bundle["installed"]["macros"]["SRAM"]["ports"].reverse()
                    verdict = self.assert_status(2, finding=finding)
                    self.assertNotIn("Local output voltage", str(verdict.findings))

    def test_replay_input_cannot_use_a_conflicting_checkout_view(self):
        for paired in (False, True):
            with self.subTest(paired=paired):
                self.bundle = complete_bundle()
                if paired:
                    self.claim_defect()
                checkout_hash = digest("different checkout view")
                self.bundle["current"]["files"][MACRO_VIEW] = checkout_hash
                run = self.bundle["chapters"]["digital"]
                self.assert_status(int(paired), finding="Local output voltage" if paired else None)
                run["inputs"][MACRO_VIEW] = checkout_hash
                run["input_digest"] = digest({"files": run["inputs"], "kit": digest(self.bundle["selected"]),
                                              "macro": run["macro"]})
                self.assert_status(2, finding="replay input differs from selected or installed view")

    def test_digital_replay_requires_every_selected_macro_view(self):
        views = tuple(sorted(self.bundle["selected"]["macros"]["SRAM"]["views"]))
        for missing in (*((view,) for view in views), views):
            for paired in (False, True):
                with self.subTest(missing=missing, paired=paired):
                    self.bundle = complete_bundle()
                    if paired:
                        self.claim_defect()
                    run = self.bundle["chapters"]["digital"]
                    for path in missing:
                        del run["inputs"][path]
                    run["input_digest"] = digest({"files": run["inputs"], "kit": digest(self.bundle["selected"]),
                                                  "macro": run["macro"]})
                    self.assert_status(2, finding=f"digital: missing selected macro replay input {missing[0]}")

    def test_manifest_and_previous_input_requirements(self):
        cases = (
            ("kit", "missing installed kit identity"),
            ("macro", "macro inventory disagrees with installed views"),
            ("previous missing", "release 1.7 needs its own guide check input"),
            ("previous reused", "previous release needs an independent checkout and guide status"),
        )
        for defect, finding in cases:
            with self.subTest(defect=defect):
                self.bundle = complete_bundle()
                previous = self.bundle["previous"]
                if defect == "kit":
                    del self.bundle["selected"]["views"]["tech/kit.json"]
                elif defect == "macro":
                    del self.bundle["selected"]["views"][MACRO_VIEW]
                elif defect == "previous missing":
                    previous["check_inputs"]["analog"] = previous["check_inputs"].pop("guide")
                    previous["status"]["inputs"] = dict(previous["check_inputs"])
                    previous["status"]["results"]["analog"] = previous["status"]["results"].pop("guide")
                else:
                    sha = self.bundle["current"]["check_inputs"]["guide"]
                    previous["check_inputs"]["guide"] = previous["status"]["inputs"]["guide"] = sha
                self.assert_status(2, finding=finding)

    def test_each_chapter_requires_its_artifact_types(self):
        for chapter, kind in (("analog", "drc"), ("digital", "timing"), ("ring", "rc"), ("die", "bench")):
            with self.subTest(chapter=chapter, kind=kind):
                self.bundle = complete_bundle()
                path = artifact_path(chapter, kind)
                del self.bundle["chapters"][chapter]["artifacts"][path]
                del self.bundle["artifacts"][path]
                self.assert_status(2, finding=f"{chapter}: required replay artifacts are missing")

    def test_relocated_fallback_is_refused_before_content(self):
        for with_claim in (False, True):
            for fallback in ("success", "default-path", "wrong-refusal"):
                with self.subTest(with_claim=with_claim, fallback=fallback):
                    self.bundle = complete_bundle()
                    if with_claim:
                        self.claim_defect()
                    probe = self.bundle["relocation"]["probes"]["analog"]["removed"]
                    if fallback == "success":
                        probe["exit_code"] = 0
                    elif fallback == "default-path":
                        probe["resolved_kit"] = self.bundle["relocation"]["checkout"] + "/build/pdk"
                    else:
                        probe["reason"] = "tool-crash"
                    self.assert_status(2, finding="removed kit")

    def test_present_relocation_needs_the_same_command_and_kit(self):
        for field, value in (("script_digest", digest("wrong command")), ("resolved_kit", "another/kit"),
                             ("requested_kit", "another/kit"), ("kit_present", False)):
            with self.subTest(field=field):
                self.bundle = complete_bundle()
                self.claim_defect()
                self.bundle["relocation"]["probes"]["die"]["present"][field] = value
                self.assert_status(2, finding="relocat")

    def test_intended_kit_is_outside_both_release_checkouts(self):
        for release in ("current", "previous"):
            for paired in (False, True):
                with self.subTest(release=release, paired=paired):
                    self.bundle = complete_bundle()
                    if paired:
                        self.claim_defect()
                    inside = self.bundle[release]["checkout"] + "/build/pdk"
                    relocation = self.bundle["relocation"]
                    relocation["intended_kit"] = inside
                    for probe in relocation["probes"].values():
                        probe["present"]["requested_kit"] = probe["present"]["resolved_kit"] = inside
                        probe["removed"]["requested_kit"] = inside
                    self.assert_status(2, finding="intended relocated kit lies inside a release checkout")

    def test_shared_exit_needs_matching_inputs_tools_and_exercised_command(self):
        cases = (
            ("input_digest", "shared measurement uses different inputs or tools"),
            ("tool_lock", "unregistered or stale release exit"),
            ("receipt", "shared measurement differs from its producing invocation"),
            ("printed-script", "shared measurement did not exercise the printed public command"),
            ("registration", "shared measurement has no registered artifact"),
            ("exit_code", "unsuccessful release exit"),
        )
        for defect, finding in cases:
            with self.subTest(defect=defect):
                self.bundle = complete_bundle()
                self.claim_defect()
                registered = self.bundle["exits"][EXIT_NAME]
                if defect in {"input_digest", "tool_lock"}:
                    registered[defect] = digest("other evidence")
                    if defect == "input_digest":
                        current = self.bundle["current"]
                        current["check_inputs"][EXIT_NAME] = current["status"]["inputs"][EXIT_NAME] = registered[defect]
                elif defect == "receipt":
                    self.bundle["chapters"]["die"]["shared"][artifact_path("die", "waveform")]["command"] = "unrun"
                elif defect == "printed-script":
                    self.edit(GUIDE + "die.md", "--out build/die", "--output build/die")
                elif defect == "registration":
                    del self.bundle["exits"][EXIT_NAME]
                else:
                    registered["exit_code"] = 1
                self.assert_status(2, finding=finding)

    def test_shared_artifact_is_bound_to_its_producing_invocation(self):
        for paired in (False, True):
            for changed in ("shared receipt", "public replay"):
                with self.subTest(paired=paired, changed=changed):
                    self.bundle = complete_bundle()
                    if paired:
                        self.claim_defect()
                    run = self.bundle["chapters"]["die"]
                    if changed == "shared receipt":
                        other = run["commands"][1]
                        run["shared"][artifact_path("die", "waveform")].update(
                            command=other["label"], script_digest=other["script_digest"],
                        )
                        self.assert_status(2, finding="shared measurement differs from its producing invocation")
                    else:
                        run["commands"][0]["script_digest"] = digest("make pdk\n")
                        self.assert_status(2, finding="shared measurement producing invocation was not replayed")

    def test_exit_only_artifact_requires_a_valid_invocation(self):
        path = "build/die/extra-report.txt"
        artifact = {"kind": "report", "data": "Additional report", "readbacks": {}}
        self.bundle["artifacts"][path] = artifact
        record = {"digest": digest(artifact), "command": "report", "script_digest": digest("cat results.txt\n")}
        self.bundle["exits"][EXIT_NAME]["artifacts"][path] = record
        self.assert_status(0)
        for paired in (False, True):
            with self.subTest(paired=paired):
                if paired:
                    self.claim_defect()
                record["command"] = "physical-mismatch"
                self.assert_status(2, finding="invalid release exit artifact invocation")

    def test_stale_report_and_failed_replay_preempt_content(self):
        cases = (
            ("changed-waveform", "guide replay: missing or stale artifact"),
            ("missing-timing", "guide replay: missing or stale artifact"),
            ("stale-replay-input", "missing or stale replay input"),
            ("exit-code", "unsuccessful replay"),
            ("boolean-exit-code", "unsuccessful replay"),
        )
        for defect, finding in cases:
            with self.subTest(defect=defect):
                self.bundle = complete_bundle()
                self.claim_defect()
                if defect == "changed-waveform":
                    self.bundle["artifacts"][artifact_path("analog", "waveform")]["data"] += "changed sample"
                elif defect == "missing-timing":
                    del self.bundle["artifacts"][artifact_path("digital", "timing")]
                elif defect == "stale-replay-input":
                    self.bundle["current"]["files"]["examples/independent.cdl"] = digest("changed bench input")
                else:
                    self.bundle["chapters"]["ring"]["commands"][0]["exit_code"] = 1 if defect == "exit-code" else False
                self.assert_status(2, finding=finding)

    def test_generated_row_and_producer_binding(self):
        self.edit(REFERENCE, "| devices | 2.0 |", "| devices | 1.7 |")
        self.assert_status(1, finding="generated reference differs")
        self.bundle["current"]["references"]["pages"][REFERENCE] += "\n"
        self.assert_status(2, finding="invalid reference producer output")

    def test_published_reference_requires_generated_output(self):
        path = GUIDE + "reference/handwritten.md"
        self.bundle["guide_since"][path] = "1.7"
        for release in ("current", "previous"):
            self.bundle[release]["pages"][path] = "# Handwritten\n\nA manually maintained reference.\n"
        self.assert_status(1, finding="reference page has no generated output for release 2.0")
        self.assert_status(1, finding="reference page has no generated output for release 1.7")

    def test_broken_markdown_anchor(self):
        self.edit(NOTES, "README.md#guide", "README.md#bad")
        self.assert_status(1, finding="broken link")

    def test_reference_links_setext_and_duplicate_anchors(self):
        path = GUIDE + "anchor-example.md"
        page = (
            "# Anchors\n\nTwo words\n---------\n\n## Repeated heading\n\n## Repeated heading\n\n"
            '<a id="extra"></a>\n\n[good][named]\n\n[named]: #repeated-heading-1\n'
            "\n[setext](#two-words) [html](#extra)\n\n`[literal](#ignored)`\n"
        )
        self.bundle["guide_since"][path] = "2.0"
        self.bundle["current"]["pages"][path] = page
        self.assert_status(0)
        self.edit(path, "#repeated-heading-1", "#not-a-heading")
        self.assert_status(1, finding="broken link")

    def test_literal_html_anchors_do_not_resolve_links(self):
        for example in (
            '`<a id="nowhere"></a>`',
            '``<a id="nowhere"></a>``',
            '``<a\nid="nowhere"></a>``',
            '~~~html\n<a id="nowhere"></a>\n~~~',
            '    <a id="nowhere"></a>',
            '\t<a id="nowhere"></a>',
            '    Nowhere\n    --------',
        ):
            with self.subTest(example=example):
                self.bundle = complete_bundle()
                self.bundle["current"]["pages"][VERSIONS] += f"\n[Jump](#nowhere)\n\n{example}\n"
                self.assert_status(1, finding="broken link #nowhere")

    def test_indented_code_does_not_supply_a_required_index_link(self):
        path = GUIDE + "die.md"
        for indent in ("    ", "\t"):
            with self.subTest(indent=indent):
                self.bundle = complete_bundle()
                self.edit(INDEX, f"- [{path}](die.md)\n", "")
                pages = self.bundle["current"]["pages"]
                pages[INDEX] += f"\nSee also\n\n{indent}[Integrated die](die.md)\n"
                self.assert_status(1, finding=f"release 2.0 does not link to {path}")
                self.edit(INDEX, "See also\n\n", "See also\n")
                self.assert_status(0)
        for item, status in (
            ("- Design flows\n\n    [Integrated die](die.md)\n", 0),
            ("- Design flows\n\n      [Integrated die](die.md)\n", 1),
            ("- Design flows\n\n    ```md\n    [Integrated die](die.md)\n    ```\n", 1),
            ("<!--\n- Design flows -->\n\n    [Integrated die](die.md)\n", 1),
            ("- <!--\n  - Design flows -->\n\n      [Integrated die](die.md)\n", 1),
        ):
            with self.subTest(item=item):
                self.bundle = complete_bundle()
                self.edit(INDEX, f"- [{path}](die.md)\n", "")
                self.bundle["current"]["pages"][INDEX] += "\n" + item
                finding = f"release 2.0 does not link to {path}" if status else None
                self.assert_status(status, finding=finding)

    def test_release_chapters_have_content_and_rendered_index_links(self):
        for release, chapter in (("previous", "analog"), ("current", "die")):
            page = GUIDE + chapter + ".md"
            version = "1.7" if release == "previous" else "2.0"
            for content in ("", " \n", "# Chapter\n\nMilestone: 1.4\n\n<!-- Still empty. -->\n"):
                with self.subTest(release=release, content=content):
                    self.bundle = complete_bundle()
                    self.bundle[release]["pages"][page] = content
                    self.assert_status(1, finding=f"missing milestone chapter content for release {version}")
            original = f"- [{page}]({chapter}.md)\n"
            for replacement in ("", f"[unused]: {chapter}.md\n", f"![Image]({chapter}.md)\n",
                                f"![Image][ref]\n\n[ref]: {chapter}.md\n",
                                f"[Chapter][ref]\n\n[ref]: {chapter}.md trailing words\n",
                                f"[Chapter][ref]\n[ref]: {chapter}.md\n",
                                f"`[Literal]({chapter}.md)`\n", f"Text]({chapter}.md)\n"):
                with self.subTest(release=release, replacement=replacement):
                    self.bundle = complete_bundle()
                    self.edit(INDEX, original, replacement, release)
                    self.assert_status(1, finding=f"release {version} does not link to {page}")
            self.bundle = complete_bundle()
            self.edit(INDEX, original, f"- [`{chapter}`][chapter]\n\n[Chapter]: {chapter}.md\n", release)
            self.assert_status(0)

    def test_scope_agreement_and_selected_releases(self):
        for page in (INDEX, VERSIONS, NOTES, LIMITS):
            with self.subTest(page=page):
                self.bundle = complete_bundle()
                self.edit(page, "Ring and converter, Integrated die", "Ring and converter")
                self.assert_status(1, finding="measured scope")
        self.bundle = complete_bundle()
        self.edit(VERSIONS, "Selectable releases: 2.0, 1.7", "Selectable releases: 2.0, 1.6")
        self.assert_status(1, finding="selectable releases")

    def test_non_promises_and_limits_are_required(self):
        for line in LIMIT_STATEMENTS:
            with self.subTest(line=line):
                self.bundle = complete_bundle()
                self.edit(LIMITS, line + "\n", "")
                self.assert_status(1, finding="missing or incomplete")

    def test_non_promise_prefix_does_not_allow_a_contradiction(self):
        for line in LIMIT_STATEMENTS[-3:]:
            label = line.split(":")[0]
            with self.subTest(label=label):
                self.bundle = complete_bundle()
                changed = f"{label}: No supported feature is excluded. The feature is validated."
                self.edit(LIMITS, line, changed)
                self.assert_status(1, finding=f"missing or incomplete {label.lower()} statement")

    def test_private_identifiers_paths_and_hosts_on_any_guide_page(self):
        # Build the synthetic private path so the archived test source passes the release scan.
        private_path = "/".join(("de" + "v", "tasks", "example.md"))
        fragments = (
            "Task " + str(123), "W-" + str(123), "Read " + private_path,
            "Located at " + "/".join(("", "home", "user", "kit")), "Host" + ": buildbox",
            "See the " + "/".join(("reviews", "notes.md")), "buildbox." + "example",
        )
        for text in fragments:
            with self.subTest(text=text):
                self.bundle = complete_bundle()
                self.bundle["current"]["pages"][VERSIONS] += text
                self.assert_status(1, finding="private path, host or internal reference")

    def test_status_hygiene_in_both_releases(self):
        fragments = ("Task " + str(123), "/".join(("", "home", "user", "kit")))
        for release in ("current", "previous"):
            for fragment in fragments:
                with self.subTest(release=release, fragment=fragment):
                    self.bundle = complete_bundle()
                    snapshot = self.bundle[release]
                    snapshot["pages"][STATUS] += f"\n{fragment}\n"
                    snapshot["status"]["page_digest"] = digest(snapshot["pages"][STATUS])
                    self.assert_status(1, finding=f"{STATUS}: private path, host or internal reference")

    def test_public_check_links_and_long_prose_pass_hygiene(self):
        path = "checks/example.py"
        current = self.bundle["current"]
        current["files"][path] = digest("example source")
        current["pages"][VERSIONS] += f"\n[Check source](../../{path})\n\n" + "a" * 160_000 + "\n"
        current["pages"][VERSIONS] += "\nThe task" + " " * 160_000 + "is complete.\n"
        self.assert_status(0)

    def test_public_command_hygiene_on_non_milestone_page(self):
        for command in ("private-run", "python -m private.run", "cat input | private-run", "bash private.sh"):
            with self.subTest(command=command):
                self.bundle = complete_bundle()
                self.bundle["current"]["pages"][VERSIONS] += f"\n```sh\n{command}\n```\n"
                self.assert_status(1, finding="non-public command")

    def test_public_shell_constructs_and_local_functions(self):
        script = (
            "read_report() (\n  cat \"$1\"\n)\n"
            "for corner in tt ss ff; do\n  read_report \"build/timing-$corner.txt\"\ndone\n"
            'yosys -p "read_verilog example.v;\n  synth -top example"\n'
        )
        self.bundle["current"]["pages"][VERSIONS] += marked("read-public-timing", script)
        self.bundle["current"]["pages"][VERSIONS] += marked("reuse-public-timing", "read_report build/timing.txt\n")
        self.assert_status(0)
        self.edit(VERSIONS, 'cat "$1"', 'private-run "$1"')
        self.assert_status(1, finding="non-public command")

    def test_only_a_real_heredoc_redirection_hides_data_lines(self):
        for command in ("echo '<<END'", 'echo "<<END"', r"echo \<<END", 'echo "first line\n<<END"'):
            with self.subTest(command=command):
                self.bundle = complete_bundle()
                script = f"{command}\nunlisted-guide-helper\n"
                self.bundle["current"]["pages"][VERSIONS] += marked("example", script)
                self.assert_status(1, finding="shell block contains a non-public command")
        self.bundle = complete_bundle()
        script = "cat <<-'END'\n\tunlisted-guide-helper\n\tEND\necho done\n"
        self.bundle["current"]["pages"][VERSIONS] += marked("example", script)
        self.assert_status(0)

    def test_previous_release_links_pages_and_status_are_isolated(self):
        self.edit(NOTES, "#guide", "#missing", "previous")
        self.assert_status(1, finding="broken link")
        self.bundle = complete_bundle()
        path = GUIDE + "die.md"
        self.bundle["previous"]["pages"][path] = self.bundle["current"]["pages"][path]
        self.assert_status(1, finding="guide page inventory disagrees")
        self.bundle = complete_bundle()
        self.bundle["previous"]["pages"][STATUS] = self.bundle["current"]["pages"][STATUS]
        self.assert_status(1, finding="published page differs from status record")
        self.bundle["previous"]["status"] = deepcopy(self.bundle["current"]["status"])
        self.assert_status(2, finding="status publication belongs to different release or inputs")

    def test_previous_release_scope_must_describe_its_own_selection(self):
        self.bundle["previous"]["pages"][LIMITS] = self.bundle["current"]["pages"][LIMITS]
        self.assert_status(1, finding="selected release disagrees with release 1.7")

    def test_previous_release_cannot_rebind_current_status_page(self):
        previous, current = self.bundle["previous"], self.bundle["current"]
        previous["pages"][STATUS] = current["pages"][STATUS]
        previous["status"]["page_digest"] = digest(previous["pages"][STATUS])
        self.assert_status(2, finding="previous release inherited")

    def test_previous_status_rejects_a_current_result_after_page_is_rehashed(self):
        original = self.bundle["current"]["status"]["results"][EXIT_NAME]
        variants = (original, original.strip("| "), original[2:], original[:-2])
        for separator, rows in (("", (*variants, "Extra check | fail")), ("\n\nPublication notes.\n\n", variants)):
            for row in rows:
                with self.subTest(row=row, separator=separator):
                    self.bundle = complete_bundle()
                    previous = self.bundle["previous"]
                    previous["pages"][STATUS] += separator + row + "\n"
                    previous["status"]["page_digest"] = digest(previous["pages"][STATUS])
                    self.assert_status(1, finding="published rows differ from registered results for release 1.7")

    def test_published_status_rows_allow_missing_outer_pipes(self):
        current = self.bundle["current"]
        row = current["status"]["results"][EXIT_NAME]
        self.edit(STATUS, row, row.strip("| "))
        self.edit(STATUS, "| Guide 2.0 | pass | 1.0 | |", "Guide 2.0 | pass | 1.0")
        current["status"]["page_digest"] = digest(current["pages"][STATUS])
        self.assert_status(0)

    def test_uninitialized_objects_and_bad_dict_values_preempt_content(self):
        class Record:
            pass

        self.claim_defect()
        self.assert_status(2, object.__new__(Record))
        self.assert_status(2, object.__new__(GuideVerdict))
        deep = []
        for _ in range(12_001):
            deep = [deep]
        cycle = {}
        cycle["loop"] = cycle
        for value in (object.__new__(Record), float("nan"), float("inf"), -float("inf"), 10**4400, deep, cycle):
            with self.subTest(kind=type(value)):
                self.bundle["artifacts"][artifact_path("ring", "waveform")]["data"] = value
                self.assert_status(2)

    def test_malformed_json_and_utf8_preempt_content(self):
        self.claim_defect()
        serialized = json.dumps(self.bundle)
        for bad in (
            serialized.encode()[:-1] + b' , "unknown":"\xff"}',
            serialized[:-1] + ', "previous_release":"1.7"}',
            serialized[:-1] + ', "unknown":' + "[" * 12_001 + "0" + "]" * 12_001 + "}",
            serialized[:-1] + ', "unknown":' + "9" * 4401 + "}",
            serialized[:-1] + ', "unknown":NaN}',
            serialized[:-1] + ', "unknown":Infinity}',
            serialized[:-1] + ', "unknown":1e999}',
            serialized[:-1] + r', "unknown":"\ud800"}',
        ):
            with self.subTest(length=len(bad)):
                self.assert_status(2, bad)
