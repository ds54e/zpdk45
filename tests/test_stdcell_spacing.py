# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Rule-derived rectangle spacing checks, with exhaustive sizes in full mode."""
from dataclasses import replace
from fractions import Fraction
import itertools
import random
import unittest
from unittest.mock import patch

from generators.digital.stdcells.generate import (
    NAMES, C1_NAMES, C2_NAMES, C3_NAMES, C4_NAMES, C5_NAMES, C6_NAMES,
    GROUPED_GATES, SCALED_DRIVES, SCAN_CELL, Cell, abut, build, negative)
from generators.pcells.tapvia import Inputs, Rectangle
from stdcell_spacing import BoxIndex, check, covered, edges, space, subtract, union

GROUPS = (NAMES, C1_NAMES, C2_NAMES, C3_NAMES, C4_NAMES, C5_NAMES, C6_NAMES,
          GROUPED_GATES+SCALED_DRIVES+(SCAN_CELL,))


def row(orientation, names):
    """Independent flat union of tapped cells; each orientation is checked once."""
    if orientation not in ('normal', 'mirrored'):
        raise ValueError('Unknown row orientation')
    cells = [abut(build(n)) if n != 'TAPCELL_X1' else build(n) for n in names]
    shapes = []
    x = 0
    for cell in cells:
        shapes.extend(replace(r, x1=r.x1+x, x2=r.x2+x,
                              y1=cell.height-r.y2 if orientation == 'mirrored' else r.y1,
                              y2=cell.height-r.y1 if orientation == 'mirrored' else r.y2)
                      for r in cell.rectangles)
        x += cell.width
    return replace(cells[0], name='ROW_'+orientation, width=x,
                   rectangles=tuple(shapes), pins=(), labels=(), devices=(), drain_contacts=())


def parallel_control(cell):
    i = Inputs()
    rule = next(r for r in i.rules if r['id'] == 'METAL1.5')
    length = Fraction(str(rule['conditions']['length_gt_nm']))/i.dbu_nm+i.grid
    gap = i.rule('METAL1.5')-i.grid
    width = i.rule('METAL1.1')
    if not (gap >= i.rule('METAL1.2') and length < cell.width):
        raise ValueError('Invalid METAL1.5 control geometry')
    extra = i.rectangle('metal1', (0, -gap-width, length, -gap))
    return replace(cell, name='M1_PARALLEL', rectangles=cell.rectangles+(extra,))


def unfiltered_covered(box, boxes):
    x1,y1,x2,y2=box
    xs=sorted({x1,x2}|{max(x1,min(x2,b[k])) for b in boxes for k in (0,2)})
    return all(not subtract([(y1,y2)],union((b[1],b[3]) for b in boxes
                   if b[0]<=a and c<=b[2])) for a,c in zip(xs,xs[1:]))


def unpruned_findings(cell):
    """Use full rectangle scans with the oracle's rule predicates."""
    def all_boxes(index, _start, _end):
        return index.boxes

    with (patch.object(BoxIndex, 'candidates', all_boxes),
          patch('stdcell_spacing.covered', unfiltered_covered)):
        return check(cell)['findings']


def mutated_cells():
    rng = random.Random(450216)
    inputs = Inputs()
    for name in ('INV_X1', 'NAND2_X1', 'MUX2_X1', 'DFF_X1'):
        cell = build(name)
        for _ in range(3):
            rectangles = list(cell.rectangles)
            for layer in ('active', 'poly', 'contact', 'metal1'):
                gds_layer = inputs.layers[layer]['gds_layer']
                index = rng.choice([k for k, rect in enumerate(rectangles) if rect.layer == gds_layer])
                rect = rectangles[index]
                dx, dy = (rng.choice((-16, -8, -4, 4, 8, 16)) * inputs.grid for _ in range(2))
                rectangles[index] = replace(rect, x1=rect.x1+dx, x2=rect.x2+dx,
                                            y1=rect.y1+dy, y2=rect.y2+dy)
            yield replace(cell, rectangles=tuple(rectangles))
    # The wide run needs coverage from adjoining metal rectangles.
    yield parallel_control(row('normal', NAMES))


def bucket_boundary_cases():
    """Small cells with a witness in the bucket the narrowed query omits."""
    rng = random.Random(450217)
    inputs = Inputs()
    grid = inputs.grid
    cut = inputs.rule('CONTACT.1')
    span = 4096 * grid
    half_dbu = Fraction(1, 2)
    # The four remote boxes set the x extent to 2 * span. With one to three
    # local boxes, BoxIndex divides by two and adds one DBU to the width.
    boundary = span + 1
    anchors = ((0, 0, cut, cut), (2*span-cut, 0, 2*span, cut),
               (span//2, 0, span//2+cut, cut), (span//2, 5*cut, span//2+cut, 6*cut))

    def left_box(end):
        return end-cut, 0, end, cut

    def right_box(start):
        return start, 0, start+cut, cut

    def gate_shapes(box):
        x1, y1, x2, y2 = box
        return [('active', (x1, y1, x2, y2+cut)), ('poly', (x1, y1-cut, x2, y2))]

    def cases(rule, window, layer, witness, shapes, added_box=None):
        # Strict predicates need the witness just inside the query. Half-DBU
        # coordinates give positive overlap while a one-DBU trim still drops
        # the witness's bucket. These rectangles go straight to the oracle.
        for side in ('left', 'right'):
            y_offset = span + rng.randrange(64) * grid

            def place(box):
                x1, y1, x2, y2 = box
                if side == 'left':
                    # A box ending at the boundary would also occupy its right bucket.
                    x1, x2 = -half_dbu-x2, -half_dbu-x1
                return boundary+x1, y_offset+y1, boundary+x2, y_offset+y2

            rectangles = [Rectangle(inputs.layers[name]['gds_layer'],
                                    inputs.layers[name]['purposes']['drawing'], *place(box))
                          for name, box in shapes]
            if layer != 'metal1':
                # The checker expects a metal1 boundary even in the nonmetal fixtures.
                rectangles.append(inputs.rectangle('metal1', anchors[0]))
            for box in anchors:
                padding = gate_shapes(box) if layer == 'gate' else [(layer, box)]
                rectangles.extend(inputs.rectangle(name, coords) for name, coords in padding)
            cell = Cell(rule, 2*span, 2*span, tuple(rectangles), (), (), (), ())
            edge = boundary - 1 if side == 'left' else boundary + half_dbu
            added = None if added_box is None else dict(rule=rule, box_dbu=place(added_box))
            yield rule, window, side, cell, boundary, edge, place(witness), added

    def coverage_cases(rule, layer, source, outer, shapes):
        # Only the tip covers the final half DBU of the query at these y
        # coordinates. Dropping its bucket adds the source's coverage finding.
        x1, y1, x2, y2 = outer
        body, tip = (x1, y1, 0, y2), (0, y1, x2, y2)
        return cases(rule, f'{layer} coverage', layer, tip,
                     [*shapes, (layer, body), (layer, tip)], added_box=source)

    def expand(box, margin):
        x1, y1, x2, y2 = box
        return x1-margin, y1-margin, x2+margin, y2+margin

    witness = right_box(0)
    margin = inputs.rule('POLY.5')
    poly = left_box(half_dbu-margin)
    yield from cases('POLY.5', 'field spacing', 'active', witness,
                     [('poly', poly), ('active', witness)])

    for rule in ('CONTACT.6', 'CONTACT.7'):
        margin = inputs.rule(rule)
        contact = left_box(half_dbu-margin)
        shapes = [('contact', contact), *gate_shapes(witness)]
        if rule == 'CONTACT.6':
            # A second pair, away from the gate, straddles the same boundary.
            pair = left_box(half_dbu-inputs.rule('CONTACT.2')), witness
            shapes.extend(('contact', (x1, y1+4*cut, x2, y2+4*cut)) for x1, y1, x2, y2 in pair)
        else:
            shapes.append(('poly', contact))
        yield from cases(rule, 'gate spacing', 'gate', witness, shapes)

    source = left_box(half_dbu)
    yield from cases('POLY.3', 'gate intersection', 'active', witness,
                     [('poly', source), ('active', witness)])
    for rule, layer in (('CONTACT.4', 'active'), ('CONTACT.5', 'poly')):
        yield from cases(rule, 'landing intersection', layer, witness,
                         [('contact', source), (layer, witness)])
    gate = left_box(source[0]-inputs.rule('CONTACT.7')+grid)
    yield from cases('CONTACT.7', 'poly contact intersection', 'poly', witness,
                     [('contact', source), ('poly', witness), *gate_shapes(gate)])

    for rule, layer in (('IMPLANT.1', 'gate'), ('IMPLANT.2', 'contact')):
        margin = inputs.rule(rule)
        source = left_box(half_dbu-margin)
        shapes = gate_shapes(source) if layer == 'gate' else [(layer, source)]
        # If an inside hit is missed when enclosure fails, the expanded
        # intersection still emits the same finding. When enclosure passes,
        # at least one rectangle covering the source at a retained x position
        # also intersects its interior. A one-sided trim keeps an endpoint
        # (buckets are closed), and trimming both ends keeps the midpoint.
        yield from cases(rule, 'expanded implant intersection', 'nimplant', witness,
                         [*shapes, ('nimplant', witness)])
        for material in ('nimplant', 'pimplant'):
            yield from coverage_cases(rule, material, source, expand(source, margin), shapes)

    for rule, inner, outer in (('CONTACT.4', 'contact', 'active'),
                               ('CONTACT.5', 'contact', 'poly'),
                               ('ACTIVE.3', 'active', 'nwell')):
        margin = inputs.rule(rule)
        source = left_box(half_dbu-margin)
        yield from coverage_cases(rule, outer, source, expand(source, margin), [(inner, source)])

    source = left_box(half_dbu)
    for layer in ('active', 'poly'):
        yield from coverage_cases('CONTACT.3', layer, source, source, [('contact', source)])
    yield from coverage_cases('PRJ.IMPLANT.1', 'nimplant', source, source, [('active', source)])

    x1, y1, x2, y2 = source
    endcap = inputs.rule('POLY.3')
    # Keep a single gate crossing spanning the bucket boundary. Only its top
    # endcap is split, so dropping the tip cannot change the gate itself.
    yield from coverage_cases('POLY.3', 'poly', source, (x1, y2, x2, y2+endcap),
                              [('active', source), ('poly', (x1, y1-endcap, x2, y2))])
    margin = inputs.rule('POLY.4')
    source = left_box(half_dbu-margin)
    x1, y1, x2, y2 = source
    yield from coverage_cases('POLY.4', 'active', source, (x1-margin, y1, x2+margin, y2),
                              [('poly', (x1, y1-endcap, x2, y2+endcap))])

    rule = 'METAL1.5'
    conditions = next(r['conditions'] for r in inputs.rules if r['id'] == rule)
    width, length = (Fraction(str(conditions[f'{key}_gt_nm']))/inputs.dbu_nm + grid
                     for key in ('width', 'length'))
    gap = inputs.rule(rule)-grid
    wide = (half_dbu-length, 0, half_dbu, width)
    body = (wide[0], 0, 0, width)
    tip = (0, 0, wide[2], width)
    facing = (wide[0], -gap-inputs.rule('METAL1.1'), wide[2], -gap)
    yield from cases(rule, 'wide metal coverage', 'metal1', tip,
                     [('metal1', box) for box in (body, tip, facing)])


def quadratic_space(boundary, limit):
    """Facing parallel edges, with Euclidean corner distance and deduplication."""
    result=[]; corners=set()
    for j,a in enumerate(boundary):
        for b in boundary[j+1:]:
            if a[0]!=b[0] or a[4]==b[4]: continue
            lo,hi=(a,b) if a[1]<b[1] else (b,a)
            gap=hi[1]-lo[1]
            if not 0<gap<limit or lo[4]!=1: continue
            run=min(lo[3],hi[3])-max(lo[2],hi[2])
            if gap*gap+max(0,-run)**2>=limit*limit: continue
            if run<=0:
                ends=(lo[3],hi[2]) if lo[3]<=hi[2] else (lo[2],hi[3])
                points=tuple(sorted(((lo[1],ends[0]),(hi[1],ends[1])) if a[0]==0
                                    else ((ends[0],lo[1]),(ends[1],hi[1]))))
                if points in corners: continue
                corners.add(points)
            result.append((lo,hi))
    return result


def template_points(seed, samples=32):
    rng = random.Random(seed)
    axis = [Fraction(115)+Fraction(5,2)*k for k in range(55)]
    points = set(itertools.product((115,250),repeat=2))
    points.update((w,200) for w in axis)
    points.update((200,w) for w in axis)
    points.update((rng.choice(axis),rng.choice(axis)) for _ in range(samples))
    return sorted(points)


class SpacingTests(unittest.TestCase):
    def test_lower_band_spacing_and_enclosures_over_template_range(self):
        for wn,wp in template_points(1120045,24):
            with self.subTest(Wn=wn,Wp=wp):
                self.assertEqual(check(build('DFF_X1',Wn=wn,Wp=wp))['findings'],[])

    def test_spacing_checker_detects_controls(self):
        self.assertEqual(check(parallel_control(row('normal',NAMES)))['counts'],{'METAL1.5':1})
        self.assertIn('METAL1.2',check(negative(build('DFF_X1'),'m1_spacing'))['counts'])
        self.assertIn('POLY.2',check(negative(build('NAND2_X1'),'poly_spacing'))['counts'])
        i = Inputs()
        cell = build('DFF_X1')
        landing = next(r for r in cell.rectangles if r.layer == i.layers['metal1']['gds_layer']
                       and 0 < r.y1 < r.y2 < cell.height/2
                       and r.x2-r.x1 == i.rule('CONTACT.1')+2*i.rule('METAL1.3'))
        broken = replace(cell,rectangles=tuple(r for r in cell.rectangles if r is not landing))
        self.assertIn('METAL1.3',check(broken)['counts'])
        self.assertTrue(covered((0,0,4,4),[(0,0,2,4),(2,0,4,4)]))
        self.assertFalse(covered((0,0,4,4),[(0,0,1,4),(2,0,4,4)]))
        self.assertEqual(len(edges([(0,0,2,4),(2,0,4,4)])),4)
        self.assertTrue(space(edges([(0,0,10,10),(12,12,22,22)]),3))
        self.assertFalse(space(edges([(0,0,10,10),(12,12,22,22)]),2))

    def test_distance_index_matches_quadratic_reference(self):
        rng = random.Random(450214)
        for _ in range(24):
            boxes = []
            for _ in range(12):
                x,y = (rng.randrange(-20,21) for _ in range(2))
                w,h = (rng.randrange(1,11) for _ in range(2))
                boxes.append((x,y,x+w,y+h))
            boundary = edges(boxes)
            for limit in (1,2,Fraction(5,2),5,20,100):
                self.assertEqual(space(boundary,limit),quadratic_space(boundary,limit))
        # A hand-written diagonal control checks the strict Euclidean threshold.
        boundary = edges([(0,0,10,10),(12,12,22,22)])
        self.assertTrue(space(boundary,3))
        self.assertFalse(space(boundary,2))

    def test_coverage_filter_matches_unfiltered_reference(self):
        rng = random.Random(450215)
        for _ in range(200):
            boxes = []
            for _ in range(12):
                x,y = (rng.randrange(-10,11) for _ in range(2))
                w,h = (rng.randrange(1,15) for _ in range(2))
                boxes.append((x,y,x+w,y+h))
            for box in ((0,0,5,5),(-2,-2,2,2),(0,0,0,5),(0,0,5,0)):
                self.assertEqual(covered(box,boxes),unfiltered_covered(box,boxes))
        self.assertTrue(covered((0,0,4,4),[(0,0,2,4),(2,0,4,4)]))
        self.assertFalse(covered((0,0,4,4),[(0,0,1,4),(2,0,4,4)]))

    def test_cell_pruning_matches_unpruned_findings(self):
        candidates = BoxIndex.candidates

        def midpoint_only(index, start, end):
            midpoint = (start + end) / 2
            return (box for box in candidates(index, start, end) if box[0] <= midpoint <= box[2])

        lost_rules = set()
        for sample, cell in enumerate(mutated_cells()):
            with self.subTest(cell=cell.name, sample=sample):
                expected = unpruned_findings(cell)
                self.assertEqual(check(cell)['findings'], expected)
                with patch.object(BoxIndex, 'candidates', midpoint_only):
                    narrowed = check(cell)['findings']
                lost_rules.update(f['rule'] for f in expected if f not in narrowed)
        self.assertLessEqual({'POLY.5', 'CONTACT.6', 'CONTACT.7', 'METAL1.5'}, lost_rules)

    def test_pruned_windows_preserve_findings_across_bucket_boundary(self):
        candidates = BoxIndex.candidates
        grid = Inputs().grid
        widening = 5

        def widen(index, start, end):
            return candidates(index, start-widening, end+widening)

        for rule, window, side, cell, boundary, edge, witness, added in bucket_boundary_cases():
            with self.subTest(rule=rule, window=window, witness_side=side):
                expected = unpruned_findings(cell)
                self.assertEqual(check(cell)['findings'], expected)
                findings = [f for f in expected if f['rule'] == rule]
                self.assertEqual(len(findings), 1 if added is None else 0)
                if rule == 'CONTACT.6':
                    self.assertIn('CONTACT.2', {f['rule'] for f in expected})
                with patch.object(BoxIndex, 'candidates', widen):
                    self.assertEqual(check(cell)['findings'], expected)

                def narrow(index, start, end):
                    # Cap queries across the witness's bucket boundary at the
                    # fixture's trimmed edge, even if a caller widens its query.
                    if start < boundary <= end and witness in index.boxes:
                        if side == 'left':
                            start = max(start, edge+trim)
                        else:
                            end = min(end, edge-trim)
                    return candidates(index, start, end)

                for trim in (1, grid):
                    with self.subTest(trim_dbu=trim), patch.object(BoxIndex, 'candidates', narrow):
                        narrowed = check(cell)['findings']
                        if added is None:
                            self.assertNotIn(findings[0], narrowed)
                        else:
                            self.assertCountEqual(narrowed, [*expected, added])

    def test_wide_run_pruning_preserves_strict_threshold(self):
        cell = parallel_control(row('normal',NAMES))
        extra = cell.rectangles[-1]
        grid = Inputs().grid
        self.assertEqual(check(cell)['counts'],{'METAL1.5':1})
        for delta in (grid,2*grid):
            short = replace(cell,rectangles=cell.rectangles[:-1]+(replace(extra,x2=extra.x2-delta),))
            self.assertEqual(check(short)['findings'],[])

    def assert_group(self, index):
        for name in GROUPS[index]:
            with self.subTest(cell=name):
                cell = build(name)
                self.assertEqual(check(abut(cell))['findings'],[])
                if name == 'TAPCELL_X1':
                    self.assertEqual(check(cell)['findings'],[])

    def assert_sweep(self, index):
        seeds = (1120045,1200045,1210045,1380045,1390045,1440045,2100045)
        for wn,wp in template_points(seeds[index]):
            for name in GROUPS[index]:
                with self.subTest(cell=name,Wn=wn,Wp=wp):
                    cell = build(name,Wn=wn,Wp=wp)
                    self.assertEqual(check(abut(cell))['findings'],[])
                    if name == 'TAPCELL_X1':
                        self.assertEqual(check(cell)['findings'],[])

    def assert_row(self, orientation):
        from checks.cells.fixtures import row as native_row
        from generators.digital.stdcells.generate import ALL_NAMES
        self.assertEqual(sum(GROUPS, ()), ALL_NAMES)
        cell = row(orientation,ALL_NAMES)
        self.assertEqual(cell.rectangles,native_row(orientation).rectangles)
        self.assertEqual(check(cell)['findings'],[])

    def assert_control(self, index):
        names = sum(GROUPS[:index+1],())
        result = check(parallel_control(row('normal',names)))
        self.assertEqual(result['counts'],{'METAL1.5':1})
        self.assertEqual(len(result['findings']),1)

    def test_cumulative_cells_c0(self):
        self.assert_group(0)

    def test_c0_spacing_template_sweep(self):
        self.assert_sweep(0)

    def test_cumulative_cells_c1(self):
        self.assert_group(1)

    def test_c1_spacing_template_sweep(self):
        self.assert_sweep(1)

    def test_cumulative_cells_c2(self):
        self.assert_group(2)

    def test_c2_spacing_template_sweep(self):
        self.assert_sweep(2)

    def test_cumulative_cells_c3(self):
        self.assert_group(3)

    def test_c3_spacing_template_sweep(self):
        self.assert_sweep(3)

    def test_cumulative_cells_c4(self):
        self.assert_group(4)

    def test_c4_spacing_template_sweep(self):
        self.assert_sweep(4)

    def test_cumulative_cells_c5(self):
        self.assert_group(5)

    def test_c5_spacing_template_sweep(self):
        self.assert_sweep(5)

    def test_cumulative_cells_c6(self):
        self.assert_group(6)

    def test_c6_spacing_template_sweep(self):
        self.assert_sweep(6)

    def test_promoted_cells_at_default_geometry(self):
        self.assert_group(7)

    def test_cumulative_row_normal(self):
        self.assert_row('normal')

    def test_cumulative_row_mirrored(self):
        self.assert_row('mirrored')

    def test_cumulative_control_c2(self):
        self.assert_control(2)

    def test_cumulative_control_c3(self):
        self.assert_control(3)

    def test_cumulative_control_c4(self):
        self.assert_control(4)

    def test_cumulative_control_c5(self):
        self.assert_control(5)

    def test_cumulative_control_c6(self):
        self.assert_control(6)
