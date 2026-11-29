# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the orientation and origin of the IO unit in the guide's saved TOP."""

import ast
from dataclasses import dataclass
from io import StringIO
from itertools import product, takewhile
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import tokenize
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/guide/thick-oxide.md"
HEADING = "Place a unit"
ATX = re.compile(r" {0,3}#{1,6}(?=[ \t]|$)(.*)")
SETEXT = re.compile(r" {0,3}(?:=+|-+)[ \t]*")
FENCE = re.compile(r"( {0,3})(`{3,}|~{3,})(.*)")
INDENTED = re.compile(r" {4}| {0,3}\t")
BLOCK_COMMENT = re.compile(r" {0,3}<!--")
INLINE = re.compile(
    r"\\[\\`<]|(?P<comment><!--[\s\S]*?-->)|"
    r"(?<!`)(?P<ticks>`+)(?!`)(?P<code>[\s\S]*?)(?<!`)(?P=ticks)(?!`)"
)
UNIT_SPAN = "`unit = ...`"
LABEL_SPAN = "`metal1.label`"
OTHER_SPAN = "\x02"
PLACEMENT_LEAD = re.compile(r"\bRun one\b.*?\bexample from the device reference\b", re.IGNORECASE)
WIRING_LEAD = re.compile(r"\bOpen the GDS in the editor to finish wiring\b", re.IGNORECASE)
INSERT_CLAIM = re.compile(r"\binsert\b", re.IGNORECASE)
SIDE_CLAIM = re.compile(r"\b(?:the )?body tap\b", re.IGNORECASE)
PLACEMENT_PREFIX = f"Run one {UNIT_SPAN} example from the device reference, then "
PLACEMENT_DESTINATION = "insert it at the origin and save the masks."
WIRING_FORM = re.compile(
    r"Open the GDS in the editor to finish wiring\. In this orientation "
    r"the body tap is to the (left|right) of the source, and the drain is on the far side of the gate\. "
    rf"Anchor each net name inside its wire or pad on {re.escape(LABEL_SPAN)}, using "
    r"the names from your schematic, and save the GDS again\. Use the reported body landing when wiring the tap\."
)


@dataclass(frozen=True)
class Block:
    kind: str
    text: str | None = ""
    info: str = ""


def fenced_block(lines, opener):
    indent, fence, info = opener.groups()
    closing = re.compile(rf" {{0,3}}{fence[0]}{{{len(fence)},}}[ \t]*")
    body = []
    for line in lines:
        if closing.fullmatch(line):
            return Block("fence", "\n".join(body), info.strip())
        line_indent = len(line) - len(line.lstrip(" "))
        body.append(line[min(len(indent), line_indent):])
    return Block("fence", None, info.strip())


def markdown_blocks(page):
    """Split top-level blocks before looking for inline spans or comments."""
    lines = iter(page.splitlines())
    paragraph = []
    indented = False
    for line in lines:
        if not paragraph and line.strip() and INDENTED.match(line):
            if not indented:
                yield Block("indented")
            indented = True
            continue
        if line.strip():
            indented = False

        heading = ATX.fullmatch(line)
        fence = FENCE.fullmatch(line)
        if fence and fence[2].startswith("`") and "`" in fence[3]:
            fence = None
        comment = BLOCK_COMMENT.match(line)
        if paragraph and SETEXT.fullmatch(line):
            yield Block("heading", "\n".join(paragraph))
            paragraph.clear()
            continue
        if not (heading or fence or comment or not line.strip()):
            paragraph.append(line)
            continue
        if paragraph:
            yield Block("paragraph", "\n".join(paragraph))
            paragraph.clear()
        if heading:
            yield Block("heading", re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]))
        elif fence:
            yield fenced_block(lines, fence)
        elif comment and "-->" not in line[comment.end():]:
            for ignored in lines:
                if "-->" in ignored:
                    break
    if paragraph:
        yield Block("paragraph", "\n".join(paragraph))


def visible_prose(text):
    def inline(match):
        if match["comment"] is not None:
            return ""
        if match["code"] is None:
            return match[0]
        code = match["code"].replace("\n", " ")
        if code.startswith(" ") and code.endswith(" "):
            code = code[1:-1]
        span = f"`{code}`"
        return span if span in (UNIT_SPAN, LABEL_SPAN) else OTHER_SPAN

    return " ".join(INLINE.sub(inline, text).split())


def only(candidates, description):
    if len(candidates) != 1:
        raise AssertionError(f"Expected one {description}, found {len(candidates)}")
    return candidates[0]


def guide_placement(page):
    blocks = list(markdown_blocks(page))
    section = only([
        i for i, block in enumerate(blocks)
        if block.kind == "heading" and visible_prose(block.text) == HEADING
    ], f"section headed {HEADING!r}")
    section_blocks = list(takewhile(lambda block: block.kind != "heading", blocks[section + 1:]))
    paragraphs = [(i, visible_prose(block.text)) for i, block in enumerate(section_blocks)
                  if block.kind == "paragraph"]

    placement_index, placement = only([
        (i, text) for i, text in paragraphs for _ in PLACEMENT_LEAD.finditer(text)
    ], f"placement lead-in directly under {HEADING!r}")
    wiring = only([
        text for _, text in paragraphs for _ in WIRING_LEAD.finditer(text)
    ], f"wiring lead-in directly under {HEADING!r}")
    only(list(INSERT_CLAIM.finditer(placement)), "placement claim")
    only(list(SIDE_CLAIM.finditer(wiring)), "body/source side claim")
    following = list(takewhile(lambda block: block.kind == "fence",
                               section_blocks[placement_index + 1:]))
    example = only([block for block in following if block.info == "python"],
                   "Python example immediately following the placement paragraph")

    if example != following[0] or example.text is None:
        raise AssertionError("Expected the placement paragraph to be followed by a closed Python fence")
    if not placement.startswith(PLACEMENT_PREFIX):
        raise AssertionError(f"Malformed reference unit or lead-in in the placement paragraph {placement!r}")
    if placement.removeprefix(PLACEMENT_PREFIX) != PLACEMENT_DESTINATION:
        raise AssertionError(f"Malformed destination or extra text in the placement paragraph {placement!r}")
    relation = WIRING_FORM.fullmatch(wiring)
    if relation is None:
        raise AssertionError(f"Malformed wiring paragraph {wiring!r}")
    return (0, 0), relation[1], example.text


SAVE_BOILERPLATE = (
    'out = Path("build/thick-oxide")',
    'out.mkdir(parents=True, exist_ok=True)',
    'layout.write(str(out / "unit.gds"))',
)
SAVE_STATEMENTS = tuple(ast.dump(ast.parse(line).body[0]) for line in SAVE_BOILERPLATE)


def finite_displacement(node):
    sign = 1
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        sign, node = -1, node.operand
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        try:
            if math.isfinite(node.value):
                return sign * node.value
        except OverflowError:
            pass
    raise AssertionError("Expected a finite numeric literal for each DTrans displacement")


def save_operations(example):
    """Allow only the guide's path setup, write, and literal KLayout insert."""
    try:
        statements = ast.parse(example).body
    except SyntaxError as exc:
        raise AssertionError(f"Invalid Python in the placement example: {exc.msg}") from exc

    boilerplate = []
    operations = []
    for statement in statements:
        match statement:
            case ast.Expr(value=ast.Call(
                func=ast.Attribute(value=ast.Name(id="top"), attr="insert"),
                args=[ast.Call(
                    func=ast.Attribute(value=ast.Name(id="db"), attr="DCellInstArray"),
                    args=[
                        ast.Call(func=ast.Attribute(value=ast.Name(id="unit"), attr="cell_index"),
                                 args=[], keywords=[]),
                        ast.Call(func=ast.Attribute(value=ast.Name(id="db"), attr="DTrans"),
                                 args=[ast.Constant(value=turn), ast.Constant(value=mirror), x, y],
                                 keywords=[]),
                    ],
                    keywords=[],
                )],
                keywords=[],
            )):
                if type(turn) is not int or turn not in range(4) or type(mirror) is not bool:
                    raise AssertionError("Expected a DTrans quarter-turn from 0 through 3 and a Boolean mirror")
                operations.append(("insert", (turn, mirror, finite_displacement(x), finite_displacement(y))))
            case _:
                signature = ast.dump(statement)
                if signature not in SAVE_STATEMENTS:
                    source = ast.get_source_segment(example, statement)
                    raise AssertionError(f"Unsupported placement example statement on line {statement.lineno} ({source})")
                boilerplate.append(signature)
                if signature == SAVE_STATEMENTS[-1]:
                    filename = statement.value.args[0].args[0].right
                    operand = ast.get_source_segment(example, filename)
                    tokens = tokenize.generate_tokens(StringIO(f"({operand})").readline)
                    if sum(token.type == tokenize.STRING for token in tokens) != 1:
                        raise AssertionError(f"Expected one string token for the unit.gds filename operand, found {operand!r}")
                    operations.append(("write", ()))
    if tuple(boilerplate) != SAVE_STATEMENTS:
        raise AssertionError("Expected the guide's output path setup and one layout.write to unit.gds in order")
    return operations


@dataclass(frozen=True)
class SavedPlacement:
    origin: tuple[int, int]
    body: tuple[int, int]
    source: tuple[int, int]
    side: str


def read_saved_placement(db, stream, dbu, unit_name, landings):
    saved = db.Layout()
    saved.read(str(stream))
    if saved.dbu != dbu:
        raise AssertionError(f"Saved GDS DBU is {saved.dbu}, expected {dbu}")
    top = saved.cell("TOP")
    instances = list(top.each_inst()) if top is not None else []
    instance = only(instances, "selected unit instance in saved TOP")
    cell = instance.cell
    if cell.name != unit_name or instance.is_regular_array() or instance.is_complex():
        raise AssertionError(f"Saved TOP must reference one {unit_name} unit, found {cell.name}")
    if cell.is_pcell_variant() or cell.is_library_cell():
        raise AssertionError(f"Saved TOP restored a live library cell {cell.name}")

    transform = instance.trans
    body, source = (db.Box(r.x1, r.y1, r.x2, r.y2).transformed(transform) for r in landings)
    side = "overlapping"
    if body.right <= source.left:
        side = "left"
    elif source.right <= body.left:
        side = "right"
    origin, b, s = transform.disp, body.center(), source.center()
    return SavedPlacement((origin.x, origin.y), (b.x, b.y), (s.x, s.y), side)


def save_placement(db, operations, device, mode):
    from generators.pcells import thkox, zpdk45_pcells
    from generators.pcells.tapvia import Inputs

    # The device reference's creation examples are covered separately.
    parameters = dict(W=1000, L=180, NF=1, M=1, body=mode)
    geometry = thkox.thkox(device, root=ROOT, **parameters)
    landings = [only(geometry.terminals[pin], f"{pin} landing") for pin in ("B", "S")]
    layout = db.Layout()
    layout.dbu = float(Inputs(ROOT).dbu_nm / 1000)
    top = layout.create_cell("TOP")
    unit = zpdk45_pcells.create(layout, device, parameters)

    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="saved-io-placement-", dir=build) as directory:
        stream = Path(directory) / "unit.gds"
        for operation, operands in operations:
            if operation == "insert":
                top.insert(db.DCellInstArray(unit.cell_index(), db.DTrans(*operands)))
            else:
                # Keep the stored masks and references readable without the
                # context metadata that would restore a registered library cell.
                options = db.SaveLayoutOptions()
                options.write_context_info = False
                layout.write(str(stream), options)
        return read_saved_placement(db, stream, layout.dbu, unit.name, landings)


def placement_differences(origin, side, actual):
    landings = f"B at {actual.body} and S at {actual.source} DBU"
    differences = {}
    if actual.origin != origin:
        differences["origin"] = (f"Saved TOP origin {actual.origin} DBU, guide says {origin} DBU. "
                                 f"B is {actual.side} of S ({landings})")
    if actual.side != side:
        differences["side"] = (f"Guide says {side}, B is {actual.side} of S in saved TOP "
                               f"(origin {actual.origin} DBU, {landings})")
    return differences


@unittest.skipUnless(kit_version() >= (1, 2), "Saved IO placement requires kit 1.2")
class ThickOxideSavedGuidePlacement(unittest.TestCase):
    def setUp(self):
        self.page = GUIDE.read_text(encoding="utf-8")

    def reference_cases(self):
        from klayout import db
        from generators.pcells import thkox, zpdk45_pcells

        zpdk45_pcells.register(db, ROOT)
        return db, product(thkox.DEVICES, ("tied", "separate"))

    def assert_guide_placement(self, page, side_fault=None):
        origin, side, example = guide_placement(page)
        operations = save_operations(example)
        db, cases = self.reference_cases()
        for device, mode in cases:
            with self.subTest(device=device, body=mode):
                actual = save_placement(db, operations, device, mode)
                differences = placement_differences(origin, side, actual)
                if side_fault is None:
                    self.assertEqual(differences, {})
                else:
                    self.assertEqual(set(differences), {"side"}, differences)
                    self.assertRegex(differences["side"], side_fault)

    def test_guide_matches_saved_placement(self):
        self.assert_guide_placement(self.page)

    def test_save_time_placement_faults(self):
        origin, side, example = guide_placement(self.page)
        turn = re.compile(r"(\bDTrans\s*\(\s*)0(?=\s*,)")
        turned_example = turn.sub(r"\g<1>2", example, count=1)
        self.assertNotEqual(turned_example, example)
        # Change the selected fence even if its text also appears in a comment.
        page_copies = []
        for match in turn.finditer(self.page):
            changed = self.page[:match.start()] + match.expand(r"\g<1>2") + self.page[match.end():]
            if guide_placement(changed)[2] == turned_example:
                page_copies.append(changed)
        turned_page = only(page_copies, "page copy with a half-turn in the placement example")
        self.assert_guide_placement(turned_page, r"B is right of S in saved TOP .*origin \(0, 0\)")
        self.assert_guide_placement(self.page)

        original = save_operations(example)
        # Format the selected snippet for the edits independently of fence
        # indentation, line wrapping, or copies hidden in guide comments.
        snippet = ast.unparse(ast.parse(example))
        insertion = only([line for line in snippet.splitlines() if line.startswith("top.insert(")],
                         "insert line for the control")
        edits = (
            ("origin", snippet.replace("False, 0, 0", "False, 1, 0", 1),
             r"Saved TOP origin \(2000, 0\) DBU.*B is left of S"),
            ("missing", snippet.replace(insertion + "\n", "", 1) + "\n" + insertion,
             r"Expected one selected unit instance in saved TOP, found 0"),
        )
        db, cases = self.reference_cases()
        for device, mode in cases:
            for fault, edit, reason in edits:
                with self.subTest(device=device, body=mode, fault=fault):
                    self.assertNotEqual(edit, snippet)
                    operations = save_operations(edit)
                    if fault == "missing":
                        with self.assertRaisesRegex(AssertionError, reason):
                            save_placement(db, operations, device, mode)
                    else:
                        actual = save_placement(db, operations, device, mode)
                        differences = placement_differences(origin, side, actual)
                        self.assertEqual(set(differences), {fault}, differences)
                        self.assertRegex(differences[fault], reason)
                    restored = save_placement(db, original, device, mode)
                    self.assertEqual(placement_differences(origin, side, restored), {})

    def test_counts_instructions_before_reading_operands(self):
        origin, side, example = guide_placement(self.page)
        placement = "Run one `unit = ...` example from the device reference, then insert it at the origin and save the masks."
        wiring = ("Open the GDS in the editor to finish wiring. In this orientation "
                  "the body tap is to the left of the source, and the drain is on the far side of the gate. "
                  "Anchor each net name inside its wire or pad on `metal1.label`, using "
                  "the names from your schematic, and save the GDS again. Use the reported body "
                  "landing when wiring the tap.")
        fence = f"```python\n{example}\n```"
        section = f"## {HEADING}\n\n"
        wrong = placement.replace("the origin", "a convenient spot")
        for body, reason in (
            (f"{placement}\n\n{wrong}\n\n{fence}\n\n{wiring}", "placement lead-in.*found 2"),
            (f"{placement} Insert it at a convenient spot.\n\n{fence}\n\n{wiring}", "placement claim, found 2"),
            (f"{placement}\n\n{fence}\n\n{fence}\n\n{wiring}", "Python example.*found 2"),
            (f"{placement}\n\n{wiring}\n\n### Child\n\n{fence}", "Python example.*found 0"),
            (f"{placement}\n\n{wiring}\n\nChild\n-----\n\n{fence}", "Python example.*found 0"),
            (f"<!--\n{placement}\n-->\n\n{fence}\n\n{wiring}", "placement lead-in.*found 0"),
            (f"{placement}\n\n{fence}\n\n{wiring}\n\n### {HEADING}", "section headed.*found 2"),
            (f"{placement}\n\n```<!--```\n\n{wrong}\n\n{fence}\n\n{wiring}",
             "placement lead-in.*found 2"),
            (f"{placement}\n\n{fence}\n\n{wiring} The body tap is elsewhere.", "side claim, found 2"),
            (f"{wrong}\n\n{fence}\n\n{wiring}", "Malformed destination"),
            (f"{placement.replace('`unit = ...`', 'unit = ...')}\n\n{fence}\n\n{wiring}",
             "Malformed reference unit"),
            (f"Ignore this obsolete instruction. {placement}\n\n{fence}\n\n{wiring}",
             r"placement paragraph .*Ignore this obsolete instruction\."),
            (f"{placement}\n\n{fence}\n\nIgnore this obsolete instruction. {wiring}",
             r"wiring paragraph .*Ignore this obsolete instruction\."),
            (f"{placement}\n\n{fence}\n\n{wiring.replace('In this orientation', 'It is false that')}",
             "wiring paragraph .*It is false that the body tap"),
            (f"{placement} Rotate it half a turn first.\n\n{fence}\n\n{wiring}",
             r"placement paragraph .*Rotate it half a turn first\."),
            (f"{placement}\n\n{fence}\n\n{wiring} Rotate it half a turn first.",
             r"wiring paragraph .*Rotate it half a turn first\."),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(AssertionError, reason):
                guide_placement(section + body)

        decoys = (f"<!--\n{section}{wrong}\n-->\n\n"
                  f"~~~~markdown\n{section}{wrong}\n<!--\n~~~~\n\n"
                  f"    {wrong}\n\n")
        visible = (f"{HEADING}\n============\n\n{decoys}"
                   f"{placement.replace('from the device', 'from the\n device')}\n\n"
                   f"~~~python\n{example}\n~~~~\n\n{wiring} "
                   "<!-- The body tap is elsewhere. -->")
        self.assertEqual(guide_placement(visible), (origin, side, example))
        self.assertEqual(visible_prose("The literal `<!--` is code. <!-- Hidden. -->"),
                         f"The literal {OTHER_SPAN} is code.")

    def test_rejects_other_python_operations(self):
        _, _, example = guide_placement(self.page)
        snippet = ast.unparse(ast.parse(example))
        for original, replacement in (
            ("top.insert", "other.insert"),
            ("unit.cell_index()", "other.cell_index()"),
            ("DTrans(0,", "DTrans(1 + 1,"),
            ("False, 0, 0", "False, 1 / 2, 0"),
            ("False,", "0,"),
            ("layout.write", "other.write"),
            ("'unit.gds'", "'other.gds'"),
        ):
            with self.subTest(original=original, replacement=replacement):
                changed = snippet.replace(original, replacement, 1)
                self.assertNotEqual(changed, snippet)
                with self.assertRaises(AssertionError):
                    save_operations(changed)

        adjacent = snippet.replace("'unit.gds'", '"unit." "gds"', 1)
        with self.assertRaisesRegex(AssertionError, r'filename operand.*"unit\." "gds"'):
            save_operations(adjacent)
        cleared = snippet.replace("layout.write", "layout.clear(); layout.write", 1)
        with self.assertRaisesRegex(AssertionError, r"Unsupported placement example statement .*layout\.clear\(\)"):
            save_operations(cleared)
