# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare the spiral guide's placement paragraph with the Python PCell."""

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import re
import unittest

from generators.klayout.release import kit_version


GUIDE = Path(__file__).resolve().parents[1] / 'docs/guide/spiral-inductor.md'
TITLE = 'Place and simulate a spiral inductor'
DEVICE = 'ind_spiral'
INLINE = re.compile(r'<!--.*?(?:-->|\Z)|(?<!`)(`+)(?!`)(.*?)(?<!`)\1(?!`)', re.S)
CODE = r'\x00([0-9]+)\x00'
PLACEMENT_LEAD = re.compile(rf'^Place {CODE} from(?= |$)')
CLAUSES = (
    ('device', r'Place\b', rf'Place {CODE} from .+\.'),
    ('outer winding', r'Pin\b', rf'Pin {CODE} is the outer end of the square (\S+) winding\.'),
    ('inner transition', r'The inner end\b',
     rf'The inner end crosses (\S+) (\S+) to a (\S+) underpass and exits at pin {CODE}\.'),
    ('pin access', r'Connect\b',
     r'Connect at the two pin squares on the (\S+) edge of the winding(?: .+)?\.'),
)
COUNTS = {'one': 1, 'two': 2}


def inline_text(lines):
    """Return prose with comments removed and code spans kept as opaque tokens."""
    spans = []

    def replace(match):
        if match[1] is None:
            return ''
        code = match[2].replace('\n', ' ')
        if code.startswith(' ') and code.endswith(' ') and code.strip(' '):
            code = code[1:-1]
        spans.append(code)
        return f'\0{len(spans) - 1}\0'

    return ' '.join(INLINE.sub(replace, '\n'.join(lines)).split()), spans


def placement_paragraph(page):
    from tests.test_inductor_tank_drive import only, readme_blocks

    sections = []
    section = None
    for heading, block in readme_blocks(page):
        if heading:
            section = None
            if block == TITLE:
                section = []
                sections.append(section)
        elif section is not None:
            section.append(block)

    candidates = []
    for block in only(sections, f'{TITLE} section'):
        prose, spans = inline_text(block)
        lead = PLACEMENT_LEAD.match(prose)
        if lead and spans[int(lead[1])] == DEVICE:
            sentences = re.split(r'(?<=\.) ', prose)
            candidates.append(('\n'.join(block), sentences, spans))
    return only(candidates, 'spiral placement paragraph')


def placement_clauses(page):
    from tests.test_inductor_tank_drive import only

    _, sentences, spans = placement_paragraph(page)
    claims = {label: only([sentence for sentence in sentences if re.match(lead, sentence)], f'{label} claim')
              for label, lead, _ in CLAUSES}
    operands = []
    for label, _, form in CLAUSES:
        match = re.fullmatch(form, claims[label])
        if not match:
            raise ValueError(f'invalid {label} claim in spiral placement paragraph')
        operands.append(match.groups())
    (device,), (outer_pin, winding), (count, cut, underpass, exit_pin), (edge,) = operands
    return spans[int(device)], spans[int(outer_pin)], winding, count, cut, underpass, spans[int(exit_pin)], edge


def pair(rect):
    return rect.layer, rect.datatype


def centre(rect):
    return Fraction(rect.x1 + rect.x2, 2), Fraction(rect.y1 + rect.y2, 2)


def contains(rect, point):
    x, y = point
    return rect.x1 <= x <= rect.x2 and rect.y1 <= y <= rect.y2


def covers(rect, other):
    return contains(rect, (other.x1, other.y1)) and contains(rect, (other.x2, other.y2))


def marker_edges(point, marker):
    x, y = point
    edges = {'left': x == marker.x1, 'right': x == marker.x2,
             'bottom': y == marker.y1, 'top': y == marker.y2}
    return [name for name, on_edge in edges.items() if on_edge and contains(marker, point)]


@dataclass(frozen=True)
class Pin:
    name: str
    metal: str
    rectangle: object


@dataclass(frozen=True)
class Drawing:
    ports: dict
    cut_layer: str
    cuts: tuple
    marker: object
    metals: set
    vias: set


def spiral_drawing():
    from generators.inductor.geometry import NM_TO_M
    from generators.klayout.release import Projection
    from generators.pcells.inductor import ind_spiral
    from tests.test_inductor_tank_drive import only

    geometry = ind_spiral(DOUT=80000, W=1600, S=1500, N=4)
    tech = Projection().data
    layers = tech['layers.json']
    decode = {(row['gds_layer'], datatype): (row['name'], purpose)
              for row in layers['layers'] for purpose, datatype in row['purposes'].items()}
    drawings = [(decode[pair(rect)][0], rect) for rect in geometry.rectangles
                if decode[pair(rect)][1] == 'drawing']
    stack = tech['stack.json']['rows']
    metals = {row['layer'] for row in stack if row['type'] == 'conductor'}
    vias = {row['via_layer'] for row in stack if 'via_layer' in row}
    marker = only([rect for layer, rect in drawings if layer == 'inductor'], 'inductor marker')
    scale = float(layers['database_unit_nm']['value']) * NM_TO_M

    def endpoints(segment):
        return tuple(tuple(round(coordinate / scale) for coordinate in point)
                     for point in (segment.start_m, segment.end_m))

    def conductor(start, end, role):
        return only([(layer, rect) for layer, rect in drawings
                     if layer in metals and contains(rect, start) and contains(rect, end)], role)

    outer, first_end = endpoints(geometry.segments[0])
    last_start, inner = endpoints(geometry.segments[-2])
    landing, exit_point = endpoints(geometry.segments[-1])
    winding, first_run = conductor(outer, first_end, 'outer winding run')
    inner_metal, last_run = conductor(last_start, inner, 'inner winding run')
    underpass, underpass_run = conductor(landing, exit_point, 'underpass run')
    if inner != landing or winding != inner_metal or winding == underpass:
        raise ValueError('expected the inner winding and underpass to meet at one transition')

    cuts = [(layer, rect) for layer, rect in drawings if layer in vias]
    cut_layer = only(sorted({layer for layer, _ in cuts}), 'inner cut layer')
    if any(not covers(last_run, rect) or not covers(underpass_run, rect) for _, rect in cuts):
        raise ValueError('expected every inner cut to land on both conductor drawings')

    pins = []
    for name, shapes in geometry.terminals.items():
        rect = only(shapes, f'shape for terminal {name}')
        metal, purpose = decode[pair(rect)]
        if purpose != 'pin' or rect not in geometry.rectangles:
            raise ValueError(f'terminal {name} must reference an emitted pin rectangle')
        pins.append(Pin(name, metal, rect))
    if len(pins) != 2:
        raise ValueError(f'expected two named pins, found {len(pins)}')

    ports = {}
    for role, layer, run, point in (('outer winding', winding, first_run, outer),
                                    ('underpass exit', underpass, underpass_run, exit_point)):
        ports[role] = only([pin for pin in pins if pin.metal == layer and centre(pin.rectangle) == point
                            and covers(run, pin.rectangle)], f'pin at the {role}')
    return Drawing(ports, cut_layer, tuple(rect for _, rect in cuts), marker, metals, vias)


def placement_errors(page, drawing):
    device, outer_pin, winding, count, cut, underpass, exit_pin, edge = placement_clauses(page)
    pins = {pin.name: pin for pin in drawing.ports.values()}
    for token, allowed, label in (
        (device, {DEVICE}, 'device'), (outer_pin, pins, 'pin'), (exit_pin, pins, 'pin'),
        (winding, drawing.metals, 'winding metal'), (underpass, drawing.metals, 'underpass metal'),
        (cut, drawing.vias, 'cut layer'), (count, COUNTS, 'cut count'),
        (edge, {'left', 'right', 'bottom', 'top'}, 'pin edge'),
    ):
        if token not in allowed:
            raise ValueError(f'unsupported {label} {token!r} in spiral placement paragraph')

    errors = []
    for role, name, metal in (('outer winding', outer_pin, winding), ('underpass exit', exit_pin, underpass)):
        observed = drawing.ports[role]
        if (name, metal) != (observed.name, observed.metal):
            errors.append(f'{role}: guide names pin {name} on {metal}, PCell pin {name} is on {pins[name].metal}. '
                          f'The PCell {role} is pin {observed.name} on {observed.metal}.')

    if (cut, COUNTS[count]) != (drawing.cut_layer, len(drawing.cuts)):
        errors.append(f'inner transition: guide cut layer/count is {cut}/{COUNTS[count]}, '
                      f'PCell cut layer/count is {drawing.cut_layer}/{len(drawing.cuts)}')
    for name, pin in pins.items():
        rect = pin.rectangle
        width, height = rect.x2 - rect.x1, rect.y2 - rect.y1
        if width != height:
            errors.append(f'pin {name}: guide calls for a square, PCell measures {width} by {height} DBU')
        point = centre(rect)
        edges = marker_edges(point, drawing.marker)
        if edge not in edges:
            x, y = (str(coord) for coord in point)
            location = ', '.join(f'{side} edge' for side in edges) or 'no edge'
            errors.append(f'pin {name} centre ({x}, {y}) DBU: guide says {edge} edge, '
                          f'PCell is on {location} of the marker')
    return errors


def guide_page(*blocks):
    """Build a placement section with the control blocks in source order."""
    return '\n\n'.join((f'# {TITLE}', *blocks)) + '\n'


@unittest.skipUnless(kit_version() >= (1, 2), 'spiral inductor requires kit 1.2')
class InductorGuidePinLayersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = GUIDE.read_text(encoding='utf-8')
        cls.drawing = spiral_drawing()
        cls.paragraph, _, _ = placement_paragraph(cls.page)
        cls.commented_decoy = f'<!--\n# {TITLE}\n\n{cls.paragraph}\n-->'

    def test_guide_matches_pcell(self):
        self.assertEqual(placement_errors(self.page, self.drawing), [])

    def test_independent_changes_to_placement_facts(self):
        paragraph = self.paragraph
        changes = (
            ('pin names', re.sub(r'`([AB])`', lambda m: {'A': '`B`', 'B': '`A`'}[m[1]], paragraph), [
                'outer winding: guide names pin B on metal10, PCell pin B is on metal9. '
                'The PCell outer winding is pin A on metal10.',
                'underpass exit: guide names pin A on metal9, PCell pin A is on metal10. '
                'The PCell underpass exit is pin B on metal9.',
            ]),
            ('metal names', re.sub(r'metal(?:10|9)', lambda m: {'metal10': 'metal9', 'metal9': 'metal10'}[m[0]],
                                   paragraph), [
                'outer winding: guide names pin A on metal9, PCell pin A is on metal10. '
                'The PCell outer winding is pin A on metal10.',
                'underpass exit: guide names pin B on metal10, PCell pin B is on metal9. '
                'The PCell underpass exit is pin B on metal9.',
            ]),
            ('cut count', re.sub(r'\bone(?=\s+via9\b)', 'two', paragraph), [
                'inner transition: guide cut layer/count is via9/2, PCell cut layer/count is via9/1',
            ]),
            ('cut layer', paragraph.replace('via9', 'via8'), [
                'inner transition: guide cut layer/count is via8/1, PCell cut layer/count is via9/1',
            ]),
            ('pin edge', paragraph.replace('left edge', 'right edge'), [
                'pin A centre (0, 1600) DBU: guide says right edge, PCell is on left edge of the marker',
                'pin B centre (0, 26400) DBU: guide says right edge, PCell is on left edge of the marker',
            ]),
        )
        for edit, changed, expected in changes:
            with self.subTest(edit=edit):
                edited = guide_page(self.commented_decoy, changed)
                self.assertEqual(placement_errors(edited, self.drawing), expected)
        restored = guide_page(self.commented_decoy, paragraph)
        self.assertEqual(placement_clauses(restored), placement_clauses(self.page))
        self.assertEqual(placement_errors(restored, self.drawing), [])

    def test_count_candidates_before_reading_operands(self):
        paragraph = self.paragraph
        unrelated = 'Place other routes away from the winding.'
        self.assertEqual(placement_errors(guide_page(unrelated, paragraph), self.drawing), [])
        for page, diagnostic in (
            (guide_page(paragraph.replace('Pin `A`', 'Pin unreadable. Pin `A`', 1)),
             'expected one outer winding claim, found 2'),
            (guide_page(f'Place `{DEVICE}` from', paragraph), 'expected one spiral placement paragraph, found 2'),
            (guide_page(f'{TITLE}\n===', paragraph), f'expected one {TITLE} section, found 2'),
        ):
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(ValueError, diagnostic):
                    placement_errors(page, self.drawing)

    def test_child_heading_ends_placement_section(self):
        for heading in ('## Example placement', 'Example placement\n-----------------'):
            with self.subTest(heading=heading):
                moved = guide_page(heading, self.paragraph)
                with self.assertRaisesRegex(ValueError, 'expected one spiral placement paragraph, found 0'):
                    placement_errors(moved, self.drawing)

    def test_decoys_and_comment_markers_stay_in_their_blocks(self):
        paragraph = self.paragraph
        for decoy in (
            f'````markdown\n# {TITLE}\n\n{paragraph}\n```\n````',
            f'~~~markdown `literal`\n# {TITLE}\n\n{paragraph}\n~~~',
            self.commented_decoy,
            '\n'.join(f'    {line}' for line in paragraph.splitlines()),
            '\n'.join(f'> {line}' for line in paragraph.splitlines()),
        ):
            with self.subTest(decoy=decoy.splitlines()[0]):
                page = guide_page(decoy, paragraph)
                self.assertEqual(placement_errors(page, self.drawing), [])

        annotated = paragraph.replace('Pin `A`', 'Pin <!-- Pin ???. -->`A`')
        page = guide_page(f'{annotated} A literal `<!--`. <!-- comment -->')
        self.assertEqual(placement_errors(page, self.drawing), [])
        repeated = guide_page(f'{annotated} A literal `<!--`. Pin unreadable. <!-- comment -->')
        with self.assertRaisesRegex(ValueError, 'expected one outer winding claim, found 2'):
            placement_errors(repeated, self.drawing)

    def test_block_boundaries_precede_inline_markup(self):
        for boundary in ('\n\n', '\n## Another heading\n', '\n~~~\n~~~\n', '\n<!-- note -->\n'):
            with self.subTest(boundary=boundary):
                split = self.paragraph.replace('`A`', f'`{boundary}A`', 1)
                with self.assertRaisesRegex(ValueError, 'expected one inner transition claim, found 0'):
                    placement_errors(guide_page(split), self.drawing)

        bad_fence = guide_page('```not a fence with `', self.paragraph)
        self.assertEqual(placement_errors(bad_fence, self.drawing), [])

    def test_refuses_unsupported_spellings_and_bare_operands(self):
        for before, after, diagnostic in (
            ('`ind_spiral`', '`IND_SPIRAL`', 'expected one spiral placement paragraph, found 0'),
            ('`A`', '`a`', "unsupported pin 'a'"),
            ('`A`', 'A', 'invalid outer winding claim'),
            ('metal10', 'metal010', "unsupported winding metal 'metal010'"),
            ('via9', 'Via9', "unsupported cut layer 'Via9'"),
            ('one', '02', "unsupported cut count '02'"),
        ):
            with self.subTest(after=after):
                changed = self.paragraph.replace(before, after, 1)
                with self.assertRaisesRegex(ValueError, diagnostic):
                    placement_errors(guide_page(self.commented_decoy, changed), self.drawing)
