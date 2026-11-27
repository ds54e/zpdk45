# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Spiral geometry, winding topology and limits on resistance contributions."""

import ast
from collections import Counter
from dataclasses import replace
from itertools import combinations
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch

from checks.pcells.inductor import DEVICE, samples
from generators.inductor.segments import Segment, inductance_h
from generators.klayout.pdk import install_inputs
from generators.pcells import zpdk45_pcells as api
from generators.pcells.inductor import ind_spiral
from generators.pcells.tapvia import Inputs, ROOT
from models.passive.generate import Inputs as ModelInputs
from models.passive.inductor import ELBOW_EXCESS, length_forms, pcell_runs, resistance
from tests.test_pcell_library import Cell, DB, Layout


INSTALLED_SPIRAL_DRAW = dedent('''\
    from pathlib import Path
    import sys

    root = Path.cwd()
    sys.path.insert(0, str(root))
    from generators.pcells import zpdk45_pcells as api
    from generators.pcells.tapvia import Inputs

    device = sys.argv[1]
    contract = api.contracts(root)[device]
    defaults = api.defaults(root, device, contract)
    rectangles = api.geometry(root, device, defaults)
    assert rectangles, 'The default spiral drawing is empty'

    for name in (api.__name__, 'generators.pcells.inductor', 'generators.inductor.geometry'):
        path = Path(sys.modules[name].__file__).resolve()
        assert path.is_relative_to(root), f'{name} was loaded from {path}'

    layers = Inputs(root).layers
    drawn = {(r.layer, r.datatype) for r in rectangles}
    purposes = [('via9', 'drawing')]
    purposes.extend((terminal['layer'], 'pin') for terminal in contract['terminals'])
    for layer, purpose in purposes:
        spec = layers[layer]
        assert (spec['gds_layer'], spec['purposes'][purpose]) in drawn, (layer, purpose)
    assert 'via9' in contract['layers'], f'{device} is missing the via9 layer declaration'
    ''')


def draw_installed_spiral(bundle):
    return subprocess.run(
        [sys.executable, '-I', '-S', '-B', '-c', INSTALLED_SPIRAL_DRAW, DEVICE],
        cwd=bundle, capture_output=True, text=True, timeout=30,
    )


def bounds(rectangle):
    return rectangle.x1, rectangle.y1, rectangle.x2, rectangle.y2


def touches(a, b, *, cut=False):
    overlap_x = min(a.x2, b.x2) - max(a.x1, b.x1)
    overlap_y = min(a.y2, b.y2) - max(a.y1, b.y1)
    return min(overlap_x, overlap_y) > 0 if cut else min(overlap_x, overlap_y) >= 0


def winding_path(rectangles, layers, terminals):
    """Check graph connectivity and require degree two within a single path."""
    m9, via, m10 = (layers[name]['gds_layer'] for name in ('metal9', 'via9', 'metal10'))
    drawings = {(layers[name]['gds_layer'], layers[name]['purposes']['drawing'])
                for name in ('metal9', 'via9', 'metal10')}
    nodes = [r for r in rectangles if (r.layer, r.datatype) in drawings]
    if sum(node.layer == via for node in nodes) != 1:
        raise ValueError('expected one via9 landing')
    graph = {n: set() for n in range(len(nodes))}
    legs = [{m9, via}, {m10, via}]
    for (i, a), (j, b) in combinations(enumerate(nodes), 2):
        via_contact = {a.layer, b.layer} in legs
        if (a.layer == b.layer or via_contact) and touches(a, b, cut=via_contact):
            graph[i].add(j)
            graph[j].add(i)
    ports = []
    for name in ('A', 'B'):
        (pin,) = terminals[name]
        access = [i for i, r in enumerate(nodes) if r.layer == pin.layer and touches(pin, r, cut=True)]
        if len(access) != 1:
            raise ValueError('each port must touch exactly one run')
        ports.extend(access)
    if any(len(neighbors) > 2 or (i in ports and len(neighbors) > 1)
           for i, neighbors in graph.items()):
        raise ValueError('winding path has a branch or short')
    seen = set()
    remaining = [ports[0]]
    while remaining:
        i = remaining.pop()
        if i not in seen:
            seen.add(i)
            remaining.extend(graph[i] - seen)
    if ports[1] not in seen or len(seen) != len(nodes):
        raise ValueError('winding path is open')
    return len(seen)


SPIRAL_CLAUSES = {
    'field correction': (
        r'A field solution',
        r'A field solution for a uniform-sheet right-angle bend gives about '
        r'−((?:0|[1-9][0-9]*)\.[0-9]{2}) squares relative to the same centreline count\.(?= |$)',
    ),
    'elbow contribution': (
        r'The elbow term',
        r"The elbow term accounts for up to about (0|[1-9][0-9]*)% of the model's DC resistance\.(?= |$)",
    ),
    'resistance reduction': (
        r'Using the field correction',
        r'Using the field correction would lower the modeled DC resistance by up to about '
        r'(0|[1-9][0-9]*)% of the model value(?=,|\.(?: |$))',
    ),
}


def spiral_paragraph(page):
    # Remove comment-only lines without inserting paragraph breaks.
    visible = re.sub(r'^[ \t]*(?:<!--(?:(?!-->).)*-->[ \t]*)+(?:\n|$)|<!--.*?-->',
                     '', page, flags=re.M | re.S)
    paragraphs = []
    for block in re.split(r'^[ \t]*$|^ {0,3}#{1,6}(?:[ \t].*)?$', visible, flags=re.M):
        # A Setext underline makes the text above it a heading.
        block = re.split(r'^ {0,3}(?:=+|-+)[ \t]*$', block, flags=re.M)[-1]
        paragraph = ' '.join(block.split())
        if re.match(r'The square spiral\b', paragraph):
            paragraphs.append(paragraph)
    if len(paragraphs) != 1:
        raise ValueError(f'expected one square spiral paragraph, found {len(paragraphs)}')
    return paragraphs[0]


def spiral_claims(page):
    paragraph = spiral_paragraph(page)
    # Count the claim leads even if their amounts or denominators are malformed.
    candidates = {}
    for label, (lead, _) in SPIRAL_CLAUSES.items():
        starts = [m.start() for m in re.finditer(rf'\b{lead}\b', paragraph, flags=re.I)]
        if len(starts) != 1:
            raise ValueError(f'expected one {label} claim, found {len(starts)}')
        candidates[label], = starts

    claims = {}
    for label, (_, form) in SPIRAL_CLAUSES.items():
        match = re.compile(form).match(paragraph, candidates[label])
        if not match:
            raise ValueError(f'malformed {label} claim')
        claims[label] = match[1]
    correction = -float(claims['field correction'])
    if not correction < 0:
        raise ValueError('expected a negative field correction')
    return correction, int(claims['elbow contribution']), int(claims['resistance reduction'])


def length_in_squares(form, turns):
    """Substitute DOUT/W = 2 + (2N-1)(1+s) + t into the doubled length form."""
    d, w, gap = form
    clearance = 2 * turns - 1
    return (d * (2 + clearance) + w) / 2, (d * clearance + gap) / 2, d / 2


def spiral_claim_failures(page, witness_factor, bound_factor):
    correction, elbow, reduction = spiral_claims(page)
    witness_failures, bound_failures = {}, {}
    for label, printed, squares in (
        ('elbow contribution', elbow, ELBOW_EXCESS),
        ('resistance reduction', reduction, ELBOW_EXCESS - correction),
    ):
        lower, upper = printed - 0.5, printed + 0.5
        witness_share = squares * witness_factor
        bound_share = squares * bound_factor
        if not lower <= witness_share < upper:
            witness_failures[label] = f'legal witness gives {witness_share:.4f}% outside [{lower:g}%, {upper:g}%)'
        if not bound_share < upper:
            bound_failures[label] = f'upper bound {bound_share:.4f}% reaches {upper:g}%'
    return witness_failures, bound_failures


class InductorPCellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = Inputs()
        cls.layers = cls.inputs.layers
        cls.rows = list(samples())
        cls.default = cls.rows[0].parameters

    def test_range_coverage_and_all_drawing_constraints(self):
        legal = [row for row in self.rows if not row.reason]
        counts = Counter(row.category for row in legal)
        self.assertEqual(counts['default'], 1)
        self.assertEqual(counts['random'], 24)
        self.assertEqual(sum(row.category == 'corner' for row in self.rows), 16)
        self.assertGreater(counts['grid'], 7)
        self.assertTrue(any(row.category == 'random' and row.reason for row in self.rows))
        specs = api.contracts(ROOT)[DEVICE]['parameters']
        for key, spec in specs.items():
            values = {row.parameters[key] for row in legal}
            self.assertLessEqual({self.inputs.resolve(spec['min']), self.inputs.resolve(spec['max'])}, values)
        n_spec = specs['N']
        self.assertEqual({row.parameters['N'] for row in legal}, set(range(n_spec['min'], n_spec['max'] + 1)))
        self.assertEqual([(p['name'], p['layer']) for p in api.contracts(ROOT)[DEVICE]['terminals']],
                         [('A', 'metal10'), ('B', 'metal9')])
        for row in legal:
            with self.subTest(row=row.name):
                self.check_geometry(row.parameters)

    def test_spiral_limits_claims_stay_within_the_visible_paragraph(self):
        field = ('A field solution for a uniform-sheet right-angle bend gives about −0.44\n'
                 'squares relative to the same centreline count.')
        elbow = "The elbow term accounts for up to about 6% of the model's DC resistance."
        reduction = ('Using the field correction would lower the modeled DC resistance by up to about '
                     '13% of the model value, as for the example coil.')
        lead = 'The square spiral has a DC model.'
        paragraph = '\n'.join((lead, field, elbow, reduction))
        page = f'<!--\n{paragraph}\n-->\n## Spiral\n{lead}\n{field}\n<!--\n{elbow}\n-->\n{elbow}\n{reduction}'
        self.assertEqual(spiral_claims(page), (-0.44, 6, 13))
        with self.assertRaisesRegex(ValueError, 'expected one square spiral paragraph, found 2'):
            spiral_claims(f'{paragraph}\n\n{lead} Other text.')

        for label, claim, old, new in (
            ('field correction', field, '−0.44', '-0.44'),
            ('elbow contribution', elbow, '6%', '6 %'),
            ('resistance reduction', reduction, 'model value', 'corrected value'),
        ):
            with self.subTest(claim=label):
                malformed = claim.replace(old, new)
                with self.assertRaisesRegex(ValueError, f'expected one {label} claim, found 2'):
                    spiral_claims(f'{paragraph}\n{malformed}')
                with self.assertRaisesRegex(ValueError, f'malformed {label} claim'):
                    spiral_claims(paragraph.replace(claim, malformed))
                missing = paragraph.replace(f'\n{claim}', '')
                for boundary in ('\n\n', '\n## Next\n'):
                    with self.assertRaisesRegex(ValueError, f'expected one {label} claim, found 0'):
                        spiral_claims(f'{missing}{boundary}{claim}')

    def test_spiral_resistance_percentages_cover_the_legal_range(self):
        page = (ROOT / 'docs/limits.md').read_text(encoding='utf-8')
        data = ModelInputs(ROOT)
        turns = data.bounds(DEVICE)['N']
        via = self.layers['via9']
        via_drawing = via['gds_layer'], via['purposes']['drawing']
        via_row, = (row['name'] for row in data.stack.values() if row.get('via_layer') == 'via9')
        rs10 = data.quantity('metal10', 'sheet_res_ohm_sq')
        rs9 = data.quantity('metal9', 'sheet_res_ohm_sq')
        via_ohm = data.quantity(via_row, 'via_res_ohm')
        self.assertGreater(ELBOW_EXCESS, 0)

        bound_factors = []
        for n in range(int(turns['min']), int(turns['max']) + 1):
            runs, cuts = pcell_runs(data.root, n, via_drawing)
            winding, underpass = (length_in_squares(form, n) for form in length_forms(runs))
            # S/W is nonnegative and the landing clearance gives t > 0.
            # Setting both to zero minimizes each affine length over this relaxation.
            for layer, (_, gap, clearance) in (('metal10', winding), ('metal9', underpass)):
                self.assertGreaterEqual(gap, 0, f'{n} turns, {layer}: coefficient of s')
                self.assertGreaterEqual(clearance, 0, f'{n} turns, {layer}: coefficient of t')
            elbows = len(runs) - 2
            min_r = rs10 * (winding[0] + ELBOW_EXCESS * elbows) + rs9 * underpass[0] + via_ohm / cuts
            self.assertGreater(min_r, 0, f'{n} turns: relaxed resistance')
            bound_factors.append(100 * rs10 * elbows / min_r)
        bound_factor = max(bound_factors)

        # This drawing is close to the two-turn clearance limit at maximum width.
        geometry = ind_spiral(DOUT=204502.5, W=40000, S=1500, N=2, root=data.root)
        witness_factor = 100 * rs10 * (len(geometry.segments) - 2) / resistance(data, geometry)
        self.assertLessEqual(witness_factor, bound_factor)
        self.assertEqual(spiral_claim_failures(page, witness_factor, bound_factor), ({}, {}))

        paragraph = spiral_paragraph(page)
        for old, new, label in (
            ('−0.44 squares', '−0.49 squares', 'resistance reduction'),
            ('about 6%', 'about 5%', 'elbow contribution'),
        ):
            with self.subTest(altered=label):
                self.assertEqual(paragraph.count(old), 1)
                altered = paragraph.replace(old, new)
                witness_failures, bound_failures = spiral_claim_failures(altered, witness_factor, bound_factor)
                self.assertEqual(set(witness_failures), {label}, (witness_failures, bound_failures))
                self.assertEqual(set(bound_failures), {label}, bound_failures)
        self.assertEqual(spiral_claim_failures(page, witness_factor, bound_factor), ({}, {}))

    def check_geometry(self, parameters):
        g = ind_spiral(**parameters)
        dbu = float(self.inputs.dbu_nm)
        span, w, s = [round(parameters[key] / dbu) for key in ('DOUT', 'W', 'S')]
        n = parameters['N']
        shapes = {name: [r for r in g.rectangles if
                         (r.layer, r.datatype) == (layer['gds_layer'], layer['purposes']['drawing'])]
                  for name, layer in self.layers.items()}
        self.assertEqual(len(shapes['metal10']), 4 * n)
        self.assertEqual(len(shapes['metal9']), 1)
        self.assertEqual(len(shapes['inductor']), 1)
        (marker,) = shapes['inductor']
        self.assertEqual(bounds(marker), (0, 0, span, span))
        self.assertEqual(min(r.x1 for r in shapes['metal10']), -w // 2)
        self.assertEqual(min(r.y1 for r in shapes['metal10']), 0)
        self.assertEqual(max(r.x2 for r in shapes['metal10']), span)
        self.assertEqual(max(r.y2 for r in shapes['metal10']), span)
        self.assertTrue(all(not (coordinate % self.inputs.grid)
                            for r in g.rectangles for coordinate in bounds(r)))
        self.assertEqual(winding_path(g.rectangles, self.layers, g.terminals), 4 * n + 2)

        self.assertEqual(list(g.terminals), ['A', 'B'])
        for term, layer, y in (('A', 'metal10', w // 2), ('B', 'metal9', w // 2 + n * (w + s))):
            (pin,) = g.terminals[term]
            self.assertIn(pin, g.rectangles)
            self.assertEqual((pin.layer, pin.datatype),
                             (self.layers[layer]['gds_layer'], self.layers[layer]['purposes']['pin']))
            self.assertEqual(bounds(pin), (-w // 2, y - w // 2, w // 2, y + w // 2))

        stack = {row['layer']: row for row in self.inputs.stack if row['type'] == 'conductor'}
        drawn_runs = shapes['metal10'] + shapes['metal9']
        self.assertEqual(len(g.segments), len(drawn_runs))
        directions = ((1, 0), (0, 1), (-1, 0), (0, -1)) * n + ((-1, 0),)
        previous = (0.0, parameters['W'] / 2 * 1e-9)
        for index, (run, segment, direction) in enumerate(zip(drawn_runs, g.segments, directions)):
            self.assertIsInstance(segment, Segment)
            self.assertAlmostEqual(segment.width_m, parameters['W'] * 1e-9, places=16)
            row = stack['metal9' if index == len(drawn_runs) - 1 else 'metal10']
            thick = row['thickness_nm']['value']
            self.assertEqual(segment.thickness_m, thick * 1e-9)
            self.assertEqual(segment.z_m, (row['bottom_nm']['value'] + thick / 2) * 1e-9)
            for a, b in zip(previous, segment.start_m):
                self.assertAlmostEqual(a, b, places=16)
            previous = segment.end_m
            start = tuple(round(value / (dbu * 1e-9)) for value in segment.start_m)
            end = tuple(round(value / (dbu * 1e-9)) for value in segment.end_m)
            delta = tuple(b - a for a, b in zip(start, end))
            self.assertEqual(delta, tuple(axis * max(map(abs, delta)) for axis in direction))
            start_cap = (start[0] - w // 2, start[1] - w // 2)
            end_cap = (end[0] - w // 2, end[1] - w // 2)
            self.assertEqual(bounds(run),
                             (*map(min, zip(start_cap, end_cap)), *(max(a, b) + w for a, b in zip(start_cap, end_cap))))
            if 4 <= index < 4 * n:
                outer = drawn_runs[index - 4]
                axis = 1 - segment.axis
                self.assertEqual(abs(bounds(run)[axis] - bounds(outer)[axis]), w + s)
        self.assertEqual(previous[0], 0.0)
        self.assertAlmostEqual(previous[1], (w / 2 + n * (w + s)) * dbu * 1e-9, places=16)

        (cut,) = shapes['via9']
        size = self.inputs.value('cut_size', 'via9')
        last_run = shapes['metal10'][-1]
        underpass = shapes['metal9'][0]
        cx = last_run.x1 + w // 2
        cy = last_run.y1 + w // 2
        self.assertEqual(bounds(cut), (cx - size / 2, cy - size / 2, cx + size / 2, cy + size / 2))
        for layer, r in (('metal10', last_run), ('metal9', underpass)):
            landing = self.inputs.landing(layer, [('via9', bounds(cut))])
            self.assertLessEqual(r.x1, landing[0])
            self.assertLessEqual(r.y1, landing[1])
            self.assertGreaterEqual(r.x2, landing[2])
            self.assertGreaterEqual(r.y2, landing[3])

    def test_negative_dimensions_stop_all_entry_points_before_shapes(self):
        lib = api.register(DB, ROOT)
        declaration = lib.declarations[DEVICE]
        for row in self.rows:
            if not row.reason:
                continue
            with self.subTest(row=row.name, reason=row.reason):
                with self.assertRaisesRegex(ValueError, row.reason):
                    ind_spiral(**row.parameters)
                with self.assertRaisesRegex(ValueError, row.reason):
                    api.create(Layout(), DEVICE, row.parameters)
                declaration.layout, declaration.cell = Layout(), Cell()
                for key, value in row.parameters.items():
                    setattr(declaration, key, value)
                with self.assertRaisesRegex(ValueError, row.reason):
                    declaration.produce_impl()
                self.assertEqual(declaration.cell.rectangles, [])

    def test_cut_size_rule_refusal_is_distinct_from_opening(self):
        original = Inputs.value

        def larger_cut(inputs, kind, layer, relative_to=None):
            result = original(inputs, kind, layer, relative_to)
            return result + 2 * inputs.grid if (kind, layer) == ('cut_size', 'via9') else result

        with patch.object(Inputs, 'value', larger_cut):
            with self.assertRaisesRegex(ValueError, 'cannot contain the via9 landing'):
                ind_spiral(**self.default)

    def test_winding_detects_missing_via_and_bridged_turns(self):
        g = ind_spiral(**self.default)
        cut = self.layers['via9']['gds_layer']
        missing = tuple(r for r in g.rectangles if r.layer != cut)
        with self.assertRaisesRegex(ValueError, 'expected one via9 landing'):
            winding_path(missing, self.layers, g.terminals)
        outer, inner = g.rectangles[0], g.rectangles[4]
        width = outer.y2 - outer.y1
        bridge = replace(outer, x1=inner.x1 + 2 * width, x2=inner.x1 + 3 * width,
                         y1=outer.y1, y2=inner.y2)
        with self.assertRaisesRegex(ValueError, 'branch or short'):
            winding_path(g.rectangles + (bridge,), self.layers, g.terminals)

    def test_winding_detects_open_underpass(self):
        g = ind_spiral(**self.default)
        self.assertEqual(winding_path(g.rectangles, self.layers, g.terminals), 4 * self.default['N'] + 2)
        underpass, via = g.rectangles[-5:-3]
        shortened = replace(underpass, x2=via.x1 - int(self.inputs.grid))
        broken = tuple(shortened if r == underpass else r for r in g.rectangles)
        with self.assertRaisesRegex(ValueError, '^winding path is open$'):
            winding_path(broken, self.layers, g.terminals)

    def test_winding_detects_port_touching_two_runs(self):
        g = ind_spiral(**self.default)
        self.assertEqual(winding_path(g.rectangles, self.layers, g.terminals), 4 * self.default['N'] + 2)
        outer, inner = g.rectangles[0], g.rectangles[4]
        (pin,) = g.terminals['A']
        grid = int(self.inputs.grid)
        width = inner.y2 - inner.y1
        # Overlap both bottom runs at a point clear of either left bend.
        moved = replace(pin, x1=inner.x1 + 2 * width, x2=inner.x1 + 3 * width,
                        y1=outer.y2 - grid, y2=inner.y1 + grid)
        self.assertEqual([r for r in g.rectangles if (r.layer, r.datatype) == (outer.layer, outer.datatype)
                          and touches(moved, r, cut=True)], [outer, inner])
        rectangles = tuple(moved if r == pin else r for r in g.rectangles)
        with self.assertRaisesRegex(ValueError, '^each port must touch exactly one run$'):
            winding_path(rectangles, self.layers, dict(g.terminals, A=(moved,)))

    def test_segment_model_consumes_the_layout_path(self):
        self.assertGreater(inductance_h(ind_spiral(**self.default).segments), 0)

    def test_installed_readers_draw_default_spiral(self):
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='inductor-readers-', dir=build) as directory:
            scratch = Path(directory)
            clean = scratch / 'clean'
            install_inputs(clean)
            result = draw_installed_spiral(clean)
            self.assertEqual(result.returncode, 0, result.stderr)

            missing_geometry = scratch / 'missing-geometry'
            shutil.copytree(clean, missing_geometry)
            (missing_geometry / 'generators/inductor/geometry.py').unlink()

            with_numpy = scratch / 'with-numpy'
            shutil.copytree(clean, with_numpy)
            spiral = with_numpy / 'generators/pcells/inductor.py'
            source = spiral.read_text()
            function = next(node for node in ast.parse(source).body
                            if isinstance(node, ast.FunctionDef) and node.name == DEVICE)
            lines = source.splitlines(keepends=True)
            lines.insert(function.body[0].lineno - 1, '    import numpy\n')
            spiral.write_text(''.join(lines))

            for bundle, missing in ((missing_geometry, 'generators.inductor.geometry'),
                                    (with_numpy, 'numpy')):
                with self.subTest(missing=missing):
                    result = draw_installed_spiral(bundle)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stderr.rstrip().rsplit('\n', 1)[-1],
                                     f"ModuleNotFoundError: No module named '{missing}'", result.stderr)

            with self.subTest(missing='via9 declaration'):
                missing_via9 = scratch / 'missing-via9'
                shutil.copytree(clean, missing_via9)
                contract_path = missing_via9 / 'devices' / f'{DEVICE}.json'
                contract = json.loads(contract_path.read_text())
                contract['layers'].remove('via9')
                contract_path.write_text(json.dumps(contract, indent=2) + '\n')

                result = draw_installed_spiral(missing_via9)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.rstrip().rsplit('\n', 1)[-1],
                                 f'AssertionError: {DEVICE} is missing the via9 layer declaration',
                                 result.stderr)

            result = draw_installed_spiral(clean)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_klayout_import_tree_parses_as_python_39(self):
        files = sorted((ROOT / 'generators/pcells').glob('*.py'))
        files.extend(ROOT / name for name in (
            'generators/inductor/geometry.py', 'generators/pex/__init__.py',
            'generators/pex/rules.py', 'env/python_requirement.py'))
        for path in files:
            with self.subTest(path=path.name):
                ast.parse(path.read_text(), filename=str(path), feature_version=(3, 9))
