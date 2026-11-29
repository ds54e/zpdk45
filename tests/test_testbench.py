# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Contract-derived device benches tested without EDA tools."""
import copy
from decimal import Decimal
import hashlib
import itertools
import json
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

# Discovery may be launched from the main checkout: use this test's candidate.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from generators.symbols import testbench as tb
from generators.symbols.generate import symbol, specifications
from checks.schematic import waveforms as h

# Diagnostic-only samples; no model data.
TITLE_ECHO = "Circuit: * zpdk45 finite-data bench; no model-performance assessment"
UNKNOWN_DIAGNOSTICS = ("could not find a valid modelname",
                       "warning, can't find model 'nfet_core_unknown'")


def oracle(contract, values):
    """Independent test-side symbol parser/expander, not production helpers."""
    text = symbol(contract)
    fmt = re.search(r'^format="(.*)"$', text, re.M)[1]
    pins = re.findall(r'^B 5 .*?name=(\w+) dir=inout', text, re.M)
    fmt = fmt.replace("@name", "X1").replace("@pinlist", " ".join(tb.NETS[p] for p in pins))
    fmt = re.sub(r"@(\w+)", lambda m: format(Decimal(str(values[m[1]])).normalize(), "f"), fmt)
    fmt = fmt.replace(r"\\\\*", "*")
    def product(match):
        total = Decimal(1)
        for part in match[1].split("*"):
            total *= Decimal(part)
        return format(total.normalize(), "f")
    return re.sub(r"'([^']+)'", product, fmt)


def waveform(spec, bad=None):
    rows = [" ".join(h.HEADER)]
    start, stop, step = spec["grid_v"]
    for i in range(101):
        value = start + step*i
        gate, drain = (value, spec["fixed_v"]) if spec["axis"] == "VG" else (spec["fixed_v"], value)
        rows.append(" ".join(str(v) for v in [value, gate, drain, 1e-4, 1e-4, 1e-12]))
    if bad == "nonfinite":
        rows[40] = rows[40].replace("0.39", "nan", 1)
    if bad == "truncated":
        rows.pop()
    return "\n".join(rows) + "\n"


class BenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.root = self.work / "inputs"
        (self.root / "devices").mkdir(parents=True)
        (self.root / "tech").mkdir()
        (self.root / 'models/targets').mkdir(parents=True)
        for name in ('nmos', 'pmos'):
            (self.root/'models/targets'/f'{name}.json').write_bytes(
                (ROOT/'models/targets'/f'{name}.json').read_bytes())
        self.contracts = []
        for name in ("nfet_core", "pfet_core"):
            text = (ROOT / "devices" / (name + ".json")).read_text()
            (self.root / "devices" / (name + ".json")).write_text(text)
            self.contracts.append(json.loads(text))
        # Declared temporary authorized-data root: GRID.1 only, 2500 pm.
        (self.root / "tech/rules.json").write_text(json.dumps({"rules": [{"id": "GRID.1", "value": 2500, "unit": "pm"}]}))
        self.library = self.root / "names.lib"
        self.library.write_text(".lib tt\n.subckt nfet_core_x d g s b w=1 l=1 nf=1 m=1\n.ends\n"
                                ".subckt pfet_core_x d g s b w=1 l=1 nf=1 m=1\n.ends\n.endl tt\n")

    def generate(self, name="out", **kwargs):
        return tb.generate(self.work / name, "models/lib/zpdk45.lib", root=self.root,
                           library_file=self.library, **kwargs)

    def test_candidate_imports_resolve_to_own_root(self):
        self.assertEqual(Path(tb.__file__).resolve(), ROOT / "generators/symbols/testbench.py")
        self.assertEqual(Path(sys.modules[symbol.__module__].__file__).resolve(),
                         ROOT / "generators/symbols/generate.py")
        self.assertEqual(Path(h.__file__).resolve(), ROOT / "checks/schematic/waveforms.py")

    def assert_current_topology(self, text, contract):
        # Independent element parser: source sensing must exclude body return.
        elements = [line.split() for line in text.split(".control", 1)[0].splitlines()
                    if line.strip() and not line.lstrip().startswith(("*", "."))]
        self.assertCountEqual([words[0] for words in elements], ["X1", "VD", "VG", "VS", "VB"])
        instance = next(words for words in elements if words[0] == "X1")
        pins = instance[1:1+len(contract["terminals"])]
        source_index = [t["name"] for t in contract["terminals"]].index("S")
        self.assertEqual(pins[source_index], "s")
        self.assertEqual(pins.count("s"), 1)
        source_uses = [(words[0], i) for words in elements if words[0] != "X1"
                       for i, node in enumerate(words[1:3]) if node == "s"]
        self.assertEqual(source_uses, [("VS", 0)])
        self.assertEqual(next(words for words in elements if words[0] == "VS"), ["VS", "s", "0", "0"])
        self.assertEqual(next(words for words in elements if words[0] == "VB"), ["VB", "b", "0", "0"])

    def assert_current_sweeps(self, text, sweep_files, deck):
        """Check each write against the assignments after its own dc command."""
        outputs = {
            "vg_out": ("v", "g"),
            "vd_out": ("v", "d"),
            "id_out": ("abs", "vd#branch"),
            "is_out": ("abs", "vs#branch"),
            "ig_out": ("abs", "vg#branch"),
        }
        vectors = list(outputs)
        settings = {"noaskquit", "wr_singlescale", "wr_vecnames", "numdgt=17"}
        number = r"-?[0-9]+(?:\.[0-9]+)?"
        control_start = None
        in_control = False
        assignments = None
        written = 0
        for line_number, line in enumerate(text.split("\n"), 1):
            words = line.split()
            if not words:
                continue
            command = words[0].lower()
            location = f"{deck}:{line_number}: {line.strip()!r}"
            if not in_control:
                if command == ".control":
                    self.assertEqual(len(words), 1, f"{location}: invalid .control")
                    self.assertIsNone(control_start, f"{location}: repeated .control")
                    control_start = line_number
                    in_control = True
                continue

            arguments = " ".join(words[1:])
            sweep = f"sweep {written + 1}"
            if written < len(sweep_files):
                sweep += f" ({sweep_files[written]})"
            context = f"{location}: {sweep}"
            if command == ".endc":
                self.assertFalse(arguments, f"{location}: invalid .endc")
                self.assertIsNone(assignments, f"{context} is missing wrdata before .endc")
                self.assertEqual(written, len(sweep_files), f"{location}: number of completed sweeps")
                in_control = False
            elif command == "dc":
                self.assertIsNotNone(
                    re.fullmatch(rf"V[DG] {number} {number} {number}", arguments),
                    f"{context} requires a complete dc command",
                )
                self.assertIsNone(assignments, f"{context} is missing wrdata before the next dc")
                self.assertLess(written, len(sweep_files), f"{context} has an unexpected dc")
                assignments = dict.fromkeys(vectors, 0)
            elif command == "let":
                name, equals, expression = arguments.partition("=")
                vector = name.strip()
                self.assertTrue(equals and vector in outputs, f"{context} has an invalid let target {vector!r}")
                self.assertIsNotNone(assignments, f"{context} has let without a preceding dc")
                expression = expression.strip()
                self.assertTrue(expression, f"{context} has an empty {vector} assignment")
                function, signal = outputs[vector]
                self.assertIsNotNone(
                    re.fullmatch(rf"{function}\s*\(\s*{signal}\s*\)", expression),
                    f"{context} must assign {vector} from {function}({signal}), got {expression!r}",
                )
                assignments[vector] += 1
            elif command == "wrdata":
                self.assertIsNotNone(assignments, f"{context} has wrdata without a preceding dc")
                filename = sweep_files[written]
                destination = words[1] if len(words) > 1 else None
                columns = words[2:]
                self.assertEqual(destination, filename, f"{context} wrdata destination is {destination!r}")
                self.assertEqual(columns, vectors, f"{context} wrdata columns are {' '.join(columns)!r}")
                for vector, count in assignments.items():
                    self.assertEqual(count, 1, f"{context} must assign {vector} once, got {count}")
                written += 1
                assignments = None
            elif command == "set" and arguments in settings:
                continue
            elif command == "alter" and re.fullmatch(rf"VG {number}", arguments):
                continue
            elif command == "quit" and arguments == "0":
                self.assertEqual(written, len(sweep_files), f"{context} has quit before all writes")
            else:
                self.fail(f"{context} has an unexpected control command")
        self.assertIsNotNone(control_start, f"{deck}: missing .control")
        self.assertFalse(in_control, f"{deck}:{control_start}: '.control' has no .endc")

    def test_all_deck_current_topology_and_sweep_outputs(self):
        dest = self.generate()
        manifest = json.loads((dest / "manifest.json").read_text())
        self.assertEqual(len(manifest), 30)
        sweep_count = 0
        for meta in manifest:
            contract = next(c for c in self.contracts if c["name"] == meta["contract"])
            text = (dest / meta["file"]).read_text()
            with self.subTest(deck=meta["file"]):
                self.assert_current_topology(text, contract)
                sweep_files = [spec["file"] for spec in meta["sweeps"]]
                self.assert_current_sweeps(text, sweep_files, meta["file"])
                sweep_count += len(sweep_files)
                old = text.replace("VB b 0 0", "VB b s 0")
                self.assertNotEqual(old, text)
                with self.assertRaises(AssertionError):
                    self.assert_current_topology(old, contract)
        self.assertEqual(sweep_count, 60)

    def test_last_sweep_current_and_write_negative_controls(self):
        dest = self.generate()
        manifest = json.loads((dest / "manifest.json").read_text())
        deck = "nfet_core__short__id_vds_family.cir"
        meta = next(meta for meta in manifest if meta["file"] == deck)
        sweep_files = [spec["file"] for spec in meta["sweeps"]]
        self.assertEqual(len(sweep_files), 4)
        text = (dest / deck).read_text()
        self.assert_current_sweeps(text, sweep_files, deck)
        before_last, dc, last = text.rpartition("\ndc ")
        self.assertEqual(before_last.count("\ndc "), 3)
        source = "\nlet is_out = abs(vs#branch)\n"
        columns = "vg_out vd_out id_out is_out ig_out"
        swapped_columns = "vg_out vd_out is_out id_out ig_out"
        previous_file, last_file = sweep_files[-2:]
        write = f"\nwrdata {last_file} {columns}\n"
        sweep_pattern = rf"sweep 4 \({re.escape(last_file)}\) "
        for fault, before, after, diagnostic in (
            ("drain branch for source", source, source.replace("vs#branch", "vd#branch"),
             "must assign is_out from abs(vs#branch), got 'abs(vd#branch)'"),
            ("missing source assignment", source, "\n", "must assign is_out once, got 0"),
            ("duplicate source assignment", source, source + source.lstrip("\n"),
             "must assign is_out once, got 2"),
            ("swapped current columns", write, f"\nwrdata {last_file} {swapped_columns}\n",
             f"wrdata columns are {swapped_columns!r}"),
            ("previous sweep destination", write, f"\nwrdata {previous_file} {columns}\n",
             f"wrdata destination is {previous_file!r}"),
        ):
            with self.subTest(fault=fault):
                self.assertEqual(last.count(before), 1)
                self.assertNotEqual(before, after)
                mutated = before_last + dc + last.replace(before, after, 1)
                with self.assertRaisesRegex(AssertionError, sweep_pattern + re.escape(diagnostic)):
                    self.assert_current_sweeps(mutated, sweep_files, deck)

        last_sweep = dc + last
        dc_line = last_sweep.splitlines()[1]
        for before, after, bad_line, diagnostic in (
            (source, source + "unlet is_out\n", "unlet is_out", "unexpected control command"),
            (write, "\nif 0" + write + "end\n", "if 0", "unexpected control command"),
            (source, source + "+ + 1\n", "+ + 1", "unexpected control command"),
            (f"\n{dc_line}\n", "\ndc\n", "dc", "requires a complete dc command"),
            (source, source + "let is_out[0] = abs(vd#branch)\n",
             "let is_out[0] = abs(vd#branch)", "invalid let target 'is_out[0]'"),
        ):
            with self.subTest(command=bad_line):
                self.assertEqual(last_sweep.count(before), 1)
                self.assertNotIn(bad_line, text.splitlines())
                mutated = before_last + last_sweep.replace(before, after, 1)
                lines = mutated.splitlines()
                self.assertEqual(lines.count(bad_line), 1)
                line_number = lines.index(bad_line) + 1
                location = re.escape(f"{deck}:{line_number}: {bad_line!r}: ")
                with self.assertRaisesRegex(AssertionError, location + sweep_pattern + ".*" + re.escape(diagnostic)):
                    self.assert_current_sweeps(mutated, sweep_files, deck)

    def test_thirty_deterministic_decks_and_complete_metadata(self):
        first, second = self.generate(), self.generate("second")
        self.assertEqual({p.name: p.read_bytes() for p in first.iterdir()},
                         {p.name: p.read_bytes() for p in second.iterdir()})
        manifest = json.loads((first / "manifest.json").read_text())
        self.assertEqual(len(manifest), 30)
        self.assertEqual(len(list(first.glob("*.cir"))), 30)
        cases = set()
        for meta in manifest:
            contract = next(c for c in self.contracts if c["name"] == meta["contract"])
            cases.add((meta["contract"], meta["geometry_label"], meta["bench"]))
            self.assertEqual(meta["instance_line"], oracle(contract, meta["geometry"]))
            text = (first / meta["file"]).read_text()
            self.assertIn(meta["instance_line"] + "\n", text)
            self.assertIn(".temp 27\n", text)
            self.assertEqual(meta["current_unit"], "A")
            self.assertEqual(meta["temperature_c"], 27)
            self.assertEqual(meta["vbs_v"], 0)
            self.assertEqual(meta["model"], contract["spice_model"] + "_x")
            self.assertEqual(meta["section"], "tt")
            self.assertEqual(meta["sign"], 1 if contract["name"] == "nfet_core" else -1)
            self.assertEqual(meta["currents"], ["abs(Id)", "abs(Is)", "abs(Ig)"])
            self.assertIn("project bench conditions", meta["terminal_convention"])
            self.assertEqual(meta["sampling_label"], tb.SAMPLING_LABEL)
            self.assertEqual(sum(s["points"] for s in meta["sweeps"]), 404 if meta["bench"] == "id_vds_family" else 101)
            for spec in meta["sweeps"]:
                self.assertIn(spec["file"], text)
                h.parse_sweep(waveform(spec), spec)
        self.assertEqual(len(cases), 30)
        maximum = [m for m in manifest if m["geometry_label"] == "maximum"]
        self.assertEqual(len(maximum), 6)
        self.assertTrue(all(m["geometry"] == {"W": 20000, "L": 20000, "NF": 64, "M": 1} for m in maximum))

    def test_range_corners_interior_and_seeded_random_mapping(self):
        for contract in self.contracts:
            specs = specifications(contract, self.root)
            names = list(specs)
            bounds, grid = [], []
            for s in specs.values():
                lo, hi, step = (s[k] for k in ("min", "max", "grid"))
                bounds.append([lo, hi])
                grid.append([lo, ((lo+hi)/2 // step)*step, hi])
            points = list(itertools.product(*bounds)) + list(itertools.product(*grid))
            self.assertEqual(len(points), 16+81)
            rng = random.Random(37)
            for _ in range(50):
                points.append(tuple(s["min"] + rng.randrange(int((s["max"]-s["min"])/s["grid"])+1)*s["grid"] for s in specs.values()))
            for point in points:
                values = dict(zip(names, point))
                self.assertEqual(tb.instance_line(contract, values, self.root), oracle(contract, values))

    def test_invalid_geometries_fail_before_write(self):
        contract = self.contracts[0]
        base = tb.geometries(contract, self.root)["short"]
        specs = specifications(contract, self.root)
        for name, spec in specs.items():
            bads = [spec["min"]-spec["grid"], spec["max"]+spec["grid"], spec["min"]+Decimal("0.1"),
                    True, "90", None, float("nan"), float("inf")]
            if name == "NF":
                bads.append(1.5)
            for bad in bads:
                with self.subTest(name=name, bad=bad), self.assertRaises(ValueError):
                    tb.instance_line(contract, dict(base, **{name: bad}), self.root)
        self.assertFalse((self.work / "out").exists())
        broken = copy.deepcopy(contract)
        broken["parameters"]["W"]["min"] = 91
        (self.root / "devices/nfet_core.json").write_text(json.dumps(broken))
        with self.assertRaises(ValueError):
            self.generate()
        self.assertFalse((self.work / "out").exists())

    def test_swapped_terminals_and_old_width_mapping_controls(self):
        for contract in self.contracts:
            values = tb.geometries(contract, self.root)["nf2"]
            actual = tb.instance_line(contract, values, self.root)
            swapped = copy.deepcopy(contract)
            swapped["terminals"][0], swapped["terminals"][1] = swapped["terminals"][1], swapped["terminals"][0]
            with self.assertRaises(AssertionError):
                self.assertEqual(actual, oracle(swapped, values))
            self.assertIn("w=0.000001 ", actual)
            with self.assertRaises(AssertionError):
                self.assertEqual(actual, actual.replace("w=0.000001 ", "w=0.0000005 "))

    def test_library_sections_models_and_paths_fail_before_write(self):
        for section in ("ff", "MC", "absent"):
            with self.assertRaises(ValueError):
                self.generate(section=section)
            self.assertFalse((self.work / "out").exists())
        for path in ("/absolute.lib", "a b.lib", "a/../b.lib", "../b.lib", "C:/x.lib", "a\\..\\x", "x\n.lib"):
            with patch.object(tb, "library_interfaces") as names:
                with self.assertRaises(ValueError):
                    tb.generate(self.work / "out", path, root=self.root, library_file=self.library)
                names.assert_not_called()
            self.assertFalse((self.work / "out").exists())
        self.library.write_text(".lib tt\n.model nfet_core nmos\n.endl tt\n")
        with self.assertRaisesRegex(ValueError, "lacks"):
            self.generate()
        self.assertFalse((self.work / "out").exists())

    def test_attribution_controls_fail_before_write(self):
        tb.validate_attribution()
        u2 = copy.deepcopy(tb.CONDITIONS)
        del u2["temperature_c"]["citation"]
        sample = copy.deepcopy(tb.BENCH_SAMPLING)
        sample["vgs_grid_v"]["citation"] = "project bench conditions"
        for key, invalid in (("CONDITIONS", u2), ("BENCH_SAMPLING", sample)):
            with patch.object(tb, key, invalid), self.assertRaises(ValueError):
                self.generate()
            self.assertFalse((self.work / "out").exists())

    def test_parser_nonfinite_truncated_grid_and_scan_controls(self):
        meta = tb.deck(self.contracts[0], tb.geometries(self.contracts[0], self.root)["short"],
                       "id_vgs_saturation", "names.lib", "tt", self.root)[1]
        good = waveform(meta["sweeps"][0])
        self.assertEqual(h.assess(0, "", [good], meta), [])
        for text in (good.replace("1e-12", "nan", 1), good.replace("1e-12", "inf", 1),
                     "\n".join(good.splitlines()[:-1]), good.replace("0.01", "0.123", 1),
                     good.replace("1e-12", "-1e-12", 1), good.replace("ig_out", "wrong")):
            self.assertTrue(h.assess(0, "", [text], meta))
        for output in ("Warning: unknown parameter foo", "Warning: unrecognized parameter (foo) - ignored",
                       "could not find a valid modelname", "Fatal error", "Error: missing bin", "No such vector"):
            result = h.assess(0, output, [good], meta)
            self.assertIn("simulator_diagnostic", result)
        self.assertTrue(h.assess(1, "", [good], meta))
        self.assertTrue(h.assess(0, "", [], meta))
        self.assertTrue(h.assess(None, "", [], meta))


    def test_unknown_diagnostics_exclude_comments_and_titles(self):
        meta = tb.deck(self.contracts[0], tb.geometries(self.contracts[0], self.root)['short'],
                       'id_vgs_saturation', 'names.lib', 'tt', self.root)[1]
        good = waveform(meta['sweeps'][0])
        for output in (TITLE_ECHO, '* no model available: comment', 'Circuit: * unknown model in title',
                       '* missing bin in comment'):
            self.assertFalse(h.UNKNOWN.search(output))
            self.assertEqual(h.assess(0, output, [good], meta), [])
        for output in (*UNKNOWN_DIAGNOSTICS, "Warning: unknown model 'absent'", 'unknown subckt: x1 a b absent',
                       'Error: model absent not found', 'Error: no model available', 'no matching model found',
                       'no model for device', 'Error: missing bin', 'Warning: no valid bin', 'cannot find model absent'):
            self.assertTrue(h.UNKNOWN.search(output), output)
            self.assertIn('simulator_diagnostic', h.assess(0, output, [good], meta))
        self.assertFalse(h.UNKNOWN.search('Fatal error: unrelated solver failure'))

    def test_passive_waveform_bounds_and_controls(self):
        for _, meta in tb.all_benches():
            if meta['flavor'] != 'passive':
                continue
            spec = meta['sweeps'][0]
            start, _, step = spec['grid_v']
            text = spec['axis']+' value_out\n'
            nominal = str(meta['response_bound']['nominal'])
            text += '\n'.join(f'{start+i*step} {nominal}' for i in range(spec['points']))+'\n'
            self.assertEqual(h.assess(0, '', [text], meta), [])
            for bad in (text.replace(nominal, 'nan', 1), text.replace(nominal, 'inf', 1),
                        text.replace(nominal, '-1e-12', 1), text.replace(nominal, '0'),
                        text.replace(nominal, '1e-30'), text.replace(nominal, '1e30'),
                        '\n'.join(text.splitlines()[:-1]), text.replace('value_out', 'wrong'),
                        text.replace(text.splitlines()[3], '999999 1e-12')):
                self.assertTrue(h.assess(0, '', [bad], meta))

    def test_every_bench_rejects_dead_and_gross_response(self):
        for _, meta in tb.all_benches():
            bound = meta['response_bound']
            self.assertIn('project bench bound', bound['label'])
            self.assertGreater(bound['minimum'], 0)
            def traces(value):
                texts = []
                for index, spec in enumerate(meta['sweeps']):
                    if meta['flavor']=='X':
                        text = waveform(spec)
                        rows = [line.split() for line in text.splitlines()]
                    else:
                        start, _, step = spec['grid_v']
                        rows = [[spec['axis'], 'value_out']] + [
                            [str(start+i*step), str(bound['nominal'])] for i in range(101)]
                    if index == bound['sweep']:
                        rows[-1][bound['column']] = str(value)
                    texts.append('\n'.join(' '.join(row) for row in rows)+'\n')
                return texts
            with self.subTest(contract=meta['contract'], geometry=meta['geometry_label'], bench=meta['bench']):
                for value in (bound['nominal'], bound['minimum'], bound['maximum']):
                    self.assertEqual(h.assess(0, '', traces(value), meta), [])
                for value in (1e-30, bound['minimum']/2, bound['maximum']*2):
                    self.assertEqual(h.assess(0, '', traces(value), meta), ['response_bound'])

    def test_transistor_bound_tracks_targets_geometry_and_bias(self):
        from generators.symbols.bounds import response_bound
        for contract, polarity in zip(self.contracts, ('n', 'p')):
            metas = {}
            for label, geometry in tb.geometries(contract, self.root).items():
                for bench in tb.BENCHES:
                    metas[label, bench] = tb.deck(contract, geometry, bench, 'names.lib', 'tt', self.root)[1]
            targets = json.loads((self.root/'models/targets'/f'{polarity}mos.json').read_text())
            for label, group in (('short', 'S'), ('long', 'L')):
                nominal = next(r['value']['centre'] for r in targets if r['id']==polarity.upper()+f'-{group}-03')*1e-6
                self.assertAlmostEqual(metas[label, 'id_vgs_saturation']['response_bound']['nominal'], nominal)
                self.assertAlmostEqual(metas[label, 'id_vgs_linear']['response_bound']['nominal'], nominal*.05)
                self.assertAlmostEqual(metas[label, 'id_vds_family']['response_bound']['nominal'], nominal)
            short = metas['short', 'id_vgs_saturation']
            doubled = copy.deepcopy(short)
            doubled['geometry']['M'] *= 2
            self.assertAlmostEqual(response_bound(doubled, self.root)['nominal'], short['response_bound']['nominal']*2)
            self.assertAlmostEqual(metas['nf2', 'id_vgs_saturation']['response_bound']['nominal'], short['response_bound']['nominal'])
            # Changing only the input target changes the derived bound, without
            # altering any acceptance tolerance or observing simulator output.
            path = self.root/'models/targets'/f'{polarity}mos.json'
            for row in targets:
                if row['id']==polarity.upper()+'-S-03': row['value']['centre'] *= 2
            path.write_text(json.dumps(targets))
            self.assertAlmostEqual(response_bound(short, self.root)['nominal'], short['response_bound']['nominal']*2)

    def test_passive_bound_uses_contract_nominals(self):
        from models.passive.generate import Inputs, RES_CORNERS
        import math
        data = Inputs(ROOT)
        for _, meta in tb.all_benches():
            p = {k: v if isinstance(v, str) else float(v) for k,v in meta['geometry'].items()}
            name = meta['contract']
            if name == 'res_poly':
                expected = 1/(data.resistance(**p)*RES_CORNERS[meta['section']])
            elif name == 'cap_mom':
                expected = data.capacitance(**p)
            elif name.startswith('dio_'):
                j = data.junctions[name]
                saturation = j.get('jsd', 1e-4)*p['W']*p['L']*1e-18 + j.get('jswd', 0)*2*(p['W']+p['L'])*1e-9
                expected = saturation*math.expm1(1.602176634e-19/(j.get('njd', 1)*1.380649e-23*300.15))
            else:
                continue
            self.assertAlmostEqual(meta['response_bound']['nominal']/expected, 1)
            self.assertEqual(meta['response_bound']['factor'], 10)
