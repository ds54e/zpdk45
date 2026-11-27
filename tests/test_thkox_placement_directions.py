# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the IO guide's wiring directions with its unrotated unit."""

from pathlib import Path
import re
from textwrap import fill
import unittest

from generators.klayout import release


ROOT = Path(__file__).resolve().parents[1]
TECH = ROOT / "tech"
GUIDE = ROOT / "docs/guide/thick-oxide.md"
HEADING = "Place a unit"
LEAD = "Open the GDS in the editor to finish wiring."

# Match from left to right so that a fence or code span owns its literal
# comment markers, and a comment owns any apparent fences within it.
MARKDOWN = re.compile(
    r"(?P<fenced>^ {0,3}(?P<fence>(?P<marker>(?P<backtick>`)|~)(?P=marker){2,})(?!(?P=marker))"
    r"(?(backtick)[^`\n]*|[^\n]*)(?:\n|\Z)"
    r"[\s\S]*?(?:^ {0,3}(?P=fence)(?P=marker)*[ \t]*$|\Z))"
    r"|(?P<comment>^ {0,3}<!--[\s\S]*?(?:-->|\Z)|<!--[\s\S]*?-->)"
    r"|\\[\\`<]"
    r"|(?<!`)(?P<ticks>`+)(?!`)"
    r"(?:[^\n]|\n(?![ \t]*$| {0,3}(?:#{1,6}(?:[ \t]|$)|[`~]{3}|(?:=+|-+)[ \t]*$)))*?"
    r"(?<!`)(?P=ticks)(?!`)",
    re.MULTILINE,
)
ATX = re.compile(r" {0,3}#{1,6}(?=[ \t]|$)[ \t]*(.*?)(?:[ \t]+#+)?[ \t]*$")
SETEXT = re.compile(r" {0,3}(?:=+|-+)[ \t]*$")

CLAIMS = {
    "tap-side": (
        r"\b(?:the )?body tap\b",
        r"the body tap is to the (left|right) of the source(?=[,.])",
    ),
    "drain-side": (
        r"\b(?:the )?drain\b",
        r"the drain is on the (far|near) side of the gate(?=[,.])",
    ),
    "label-layer": (
        r"\bAnchor each net name\b",
        r"Anchor each net name inside its wire or pad on `([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)`(?=[,.])",
    ),
}


def load_tests(loader, suite, pattern):
    # Both IO device bases inherit the thick-oxide technology's release.
    # Decide from that owner before loading any guide or device contracts.
    if release.uses_oxide(TECH, release.kit_version(TECH)):
        return suite
    return unittest.TestSuite()


def visible_markdown(page):
    def visible(match):
        if match["fenced"] is not None:
            return "\n\n"
        if match["comment"] is not None:
            return ""
        return match[0]

    return MARKDOWN.sub(visible, page)


def blocks(page):
    """Yield headings and paragraphs in the guide's top-level Markdown."""
    lines = []
    for line in visible_markdown(page).splitlines():
        heading = ATX.fullmatch(line)
        if lines and SETEXT.fullmatch(line):
            yield "heading", " ".join(" ".join(lines).split())
            lines.clear()
        elif heading or not line.strip():
            if lines:
                yield "paragraph", " ".join(" ".join(lines).split())
                lines.clear()
            if heading:
                yield "heading", " ".join(heading[1].split())
        elif not lines and line.startswith("    "):
            # An indented code block cannot interrupt a paragraph.
            continue
        else:
            lines.append(line)
    if lines:
        yield "paragraph", " ".join(" ".join(lines).split())


def only(candidates, description):
    if len(candidates) != 1:
        raise AssertionError(f"Expected one {description}, found {len(candidates)}")
    return candidates[0]


def wiring_paragraph(page):
    items = list(blocks(page))
    section = only([index for index, item in enumerate(items) if item == ("heading", HEADING)],
                   f"section headed {HEADING!r}")
    paragraphs = []
    for kind, text in items[section + 1:]:
        if kind == "heading":
            break
        if text.startswith(LEAD):
            paragraphs.append(text)
    return only(paragraphs, f"wiring paragraph directly under {HEADING!r}")


def wiring_claims(paragraph):
    starts = {
        name: only(list(re.finditer(prefix, paragraph, re.IGNORECASE)), f"{name} instruction").start()
        for name, (prefix, _) in CLAIMS.items()
    }
    claims = {}
    for name, (_, form) in CLAIMS.items():
        match = re.compile(form).match(paragraph, starts[name])
        if match is None:
            raise AssertionError(f"Malformed {name} instruction")
        claims[name] = match[1]
    return claims


def edit_wiring_operand(page, original, replacement):
    """Change one operand in a page copy, preserving its examples and comments."""
    token = re.compile(rf"(?<!\w){re.escape(original)}(?!\w)")
    paragraph = wiring_paragraph(page)
    expected, count = token.subn(replacement, paragraph)
    if count != 1:
        raise AssertionError(f"Expected one {original!r} in the wiring paragraph, found {count}")
    copies = []
    for match in token.finditer(page):
        changed = page[:match.start()] + replacement + page[match.end():]
        if wiring_paragraph(changed) == expected:
            copies.append(changed)
    return only(copies, f"page copy with the visible {original!r} changed")


def layer_pair(layer, purpose):
    return layer["gds_layer"], layer["purposes"][purpose]


def placed_units():
    from generators.pcells.thkox import DEVICES, thkox

    projection = release.Projection(TECH)
    layers = {row["name"]: row for row in projection.data["layers.json"]["layers"]}
    modes = projection.body_modes
    for device in DEVICES:
        for body in modes:
            # The reference placements use these parameters. The guide's
            # identity transform leaves the returned coordinates at the origin.
            yield device, body, layers, thkox(device, W=1000, L=180, NF=1, M=1, body=body, root=ROOT)


def channel_gate(rectangles, layers):
    active_pair = layer_pair(layers["active"], "drawing")
    poly_pair = layer_pair(layers["poly"], "drawing")
    actives = [r for r in rectangles if (r.layer, r.datatype) == active_pair]
    return only([
        r for r in rectangles if (r.layer, r.datatype) == poly_pair
        and any(r.y1 <= a.y1 < a.y2 <= r.y2 and a.x1 < r.x1 < r.x2 < a.x2 for a in actives)
    ], "channel-crossing poly rectangle")


def x_side(rectangle, reference):
    if rectangle.x2 <= reference.x1:
        return "left"
    if reference.x2 <= rectangle.x1:
        return "right"
    return "overlapping"


def placement_differences(claims, geometry, layers):
    body, source, drain = (
        only(geometry.terminals[pin], f"{pin} landing") for pin in ("B", "S", "D")
    )
    gate = channel_gate(geometry.rectangles, layers)
    tap_side = x_side(body, source)
    source_side, drain_side = x_side(source, gate), x_side(drain, gate)
    drain_relation = "near" if source_side == drain_side else "far"
    if "overlapping" in (source_side, drain_side):
        drain_relation = "overlapping the gate"

    landing_pairs = {(r.layer, r.datatype) for r in (body, source, drain)}
    metal = only([
        row for row in layers.values() if "label" in row["purposes"]
        and {layer_pair(row, "drawing")} == landing_pairs
    ], "common labeled drawing layer for B, S and D")
    expected_pair = layer_pair(metal, "label")
    name, purpose = claims["label-layer"].split(".")
    printed_pair = None
    if name in layers and purpose in layers[name]["purposes"]:
        printed_pair = layer_pair(layers[name], purpose)

    differences = {}
    if claims["tap-side"] != tap_side:
        differences["tap-side"] = f"guide says {claims['tap-side']}, B is {tap_side} relative to S"
    if claims["drain-side"] != drain_relation:
        differences["drain-side"] = (
            f"guide says {claims['drain-side']}, D is {drain_relation} relative to S and the gate"
        )
    if name != metal["name"] or purpose != "label" or printed_pair != expected_pair:
        differences["label-layer"] = (
            f"guide says {claims['label-layer']} {printed_pair or '(unmapped)'}, "
            f"landings use {metal['name']}.label {expected_pair}"
        )
    return differences


class ThickOxidePlacementDirections(unittest.TestCase):
    def setUp(self):
        self.page = GUIDE.read_text(encoding="utf-8")

    def test_guide_matches_the_placed_units(self):
        claims = wiring_claims(wiring_paragraph(self.page))
        for device, body, layers, geometry in placed_units():
            with self.subTest(device=device, body=body):
                self.assertEqual(placement_differences(claims, geometry, layers), {})

    def test_each_prose_change_disagrees_independently(self):
        for name, original, replacement in (
            ("tap-side", "left", "right"),
            ("drain-side", "far", "near"),
            ("label-layer", "metal1.label", "metal2.label"),
        ):
            with self.subTest(claim=name):
                changed = edit_wiring_operand(self.page, original, replacement)
                claims = wiring_claims(wiring_paragraph(changed))
                for device, body, layers, geometry in placed_units():
                    with self.subTest(device=device, body=body):
                        differences = placement_differences(claims, geometry, layers)
                        self.assertEqual(set(differences), {name}, differences)

    def test_rewrapping_comments_and_fences_preserve_visible_directions(self):
        paragraph = wiring_paragraph(self.page)
        page = (
            f"<!--\n## {HEADING}\n\n{paragraph}\n-->\n\n"
            f"{HEADING}\n------------\n\n"
            f"~~~markdown\n## {HEADING}\n\n{paragraph}\n<!--\n~~~~\n\n"
            f"{paragraph.replace('finish wiring.', 'finish\nwiring.')} "
            "<!-- the drain is somewhere else.\n"
            "Anchor each net name on an invalid layer. -->\n"
        )
        self.assertEqual(wiring_claims(wiring_paragraph(page)), wiring_claims(paragraph))

    def test_rejects_wrong_section_paragraph_and_instruction_counts(self):
        paragraph = wiring_paragraph(self.page)
        indented = fill(paragraph, initial_indent="    ", subsequent_indent="    ")
        section = f"## {HEADING}\n\n"
        for page, reason in (
            (f"{section}{paragraph}\n\n### {HEADING}\n", "section headed 'Place a unit', found 2"),
            (f"{section}{paragraph}\n\n{paragraph}\n", "wiring paragraph directly under 'Place a unit', found 2"),
            (f"{section}{paragraph}\n\n```<!--```\n\n{paragraph}\n",
             "wiring paragraph directly under 'Place a unit', found 2"),
            (f"{section}{indented}\n", "wiring paragraph directly under 'Place a unit', found 0"),
            (f"{section}### Child\n\n{paragraph}", "wiring paragraph directly under 'Place a unit', found 0"),
            (f"{section}Child\n-----\n\n{paragraph}", "wiring paragraph directly under 'Place a unit', found 0"),
            (f"{section}{paragraph.replace(' Anchor each net name', '\n\nAnchor each net name')}",
             "label-layer instruction, found 0"),
            (f"{section}{paragraph} The body tap is somewhere else.", "tap-side instruction, found 2"),
            (f"{section}{paragraph} The drain is somewhere else.", "drain-side instruction, found 2"),
            (f"{section}{paragraph} Anchor each net name somewhere else.", "label-layer instruction, found 2"),
            (f"{section}{paragraph} The marker is `<!--`. The drain is somewhere else.",
             "drain-side instruction, found 2"),
            (f"{section}{paragraph} The marker is `<!--`.\n\n{paragraph}",
             "wiring paragraph directly under 'Place a unit', found 2"),
            (f"{section}{paragraph.replace('`metal1.label`', '`Metal1.label`')}", "Malformed label-layer"),
        ):
            with self.subTest(reason=reason, page=page), self.assertRaisesRegex(AssertionError, reason):
                wiring_claims(wiring_paragraph(page))
