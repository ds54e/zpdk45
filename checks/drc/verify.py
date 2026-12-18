# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Report oracle: category and geometric location, with no category suppression."""
import json
import math
import re
from collections import Counter, defaultdict
from decimal import Decimal
from checks.drc.expectations import validate_expected

_NUMBER = r'[+-]?(?:\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|(?i:inf(?:inity)?|nan))'
_POINT = re.compile(rf'({_NUMBER}),\s*({_NUMBER})')

# Hand-computed physical facing edges for implementer self-injection regressions.
# These are test oracles, not generator parameters or rule replacements.
REGRESSION_EDGES = {
    ('METAL2.7', Decimal('47.5')): ((('50.5025','50'),('50.5025','51.8025')),
                                 (('50.955','50'),('50.955','51.8025'))),
    ('CONTACT.6', Decimal('10')): ((('50.05','50'),('50.05','50.2')),
                                (('50.075','50.05'),('50.075','50.115'))),
}


def verify_regression_edges(items, rule, delta_nm):
    expected = REGRESSION_EDGES.get((rule,Decimal(str(delta_nm))))
    if expected is None:
        return {'checked':False,'reason':'No fixed hand-computed edge oracle for this rule/delta.'}
    expected = [[tuple(Decimal(c) for c in point) for point in edge] for edge in expected]

    def on_segment(point, edge):
        (x,y),((x1,y1),(x2,y2)) = point,edge
        return ((x==x1==x2 and min(y1,y2)<=y<=max(y1,y2)) or
                (y==y1==y2 and min(x1,x2)<=x<=max(x1,x2)))

    if not items:
        raise AssertionError('Self-injection regression produced no markers')
    for item in items:
        if item['rule']!=rule or len(item['values'])!=1 or not item['values'][0].startswith('edge-pair:'):
            raise AssertionError('Regression expects exactly its rule and edge-pair markers')
        points = [tuple(Decimal(c) for c in pair) for pair in _POINT.findall(item['values'][0])]
        if len(points)!=4 or any(not c.is_finite() for point in points for c in point):
            raise AssertionError('Unreadable regression edge-pair geometry')
        measured = (points[:2],points[2:])
        if not any(all(all(on_segment(point,expected[index]) for point in measured[slot])
                       for slot,index in enumerate(order)) for order in ((0,1),(1,0))):
            raise AssertionError('Regression marker is not on the two hand-computed facing edges: '+str(item))
    return {'checked':True,'markers':len(items),'coordinates':'Exact decimal micrometres; both physical facing edge segments checked.'}


def marker_center(item):
    points = [(Decimal(x), Decimal(y))
              for value in item['values'] for x, y in _POINT.findall(value)]
    if not points or any(not math.isfinite(c) for point in points for c in point):
        raise AssertionError('Native marker has no readable geometric location: ' + str(item))
    # Round only the midpoint, so a point and an edge pair at the same
    # location compare identically with the float box boundaries.
    return tuple(float((min(axis) + max(axis)) / 2) for axis in zip(*points))


def in_box(point, box, *, closed=False):
    x, y = point
    left, bottom, right, top = box
    return (left <= x <= right and bottom <= y <= top if closed
            else left <= x < right and bottom <= y < top)


def verify(items, locations):
    """Check categories, optional exact counts, and marker centers in µm.

    Locations may supply closed exclusion boxes through control_boxes,
    forbidden_boxes, or forbidden_bboxes_um. A closed target_bbox_um
    bounds markers for the location's target rule.
    """
    locations = list(locations)
    if not locations:
        raise AssertionError('No DRC case locations to verify')
    cases = {}
    by_cell = defaultdict(list)
    for location in locations:
        validate_expected(location['expected'])
        identity = location.get('case_id', location['rule'])
        if identity in cases:
            raise AssertionError(f'Duplicate DRC case identity: {identity!r}')
        cases[identity] = []
        if location.get('cell'):
            by_cell[location['cell']].append(location)
    right = max(location['bbox_um'][2] for location in locations)
    top = max(location['bbox_um'][3] for location in locations)
    outside = []
    unreadable = []
    for item in items:
        try:
            point = marker_center(item)
        except AssertionError as error:
            unreadable.append(str(error))
            continue
        named = by_cell.get(item.get('cell'))
        if named:
            matches = [location for location in named if in_box(point, location['bbox_um'], closed=True)]
            # A reused cell name can identify two tiles at their shared edge.
            if len(matches) > 1:
                matches = [location for location in matches if in_box(point, location['bbox_um'])]
        else:
            matches = [location for location in locations if in_box(point, location['bbox_um'])]
            if not matches and (point[0] == right or point[1] == top):
                matches = [location for location in locations if in_box(point, location['bbox_um'], closed=True)]
        if len(matches) != 1:
            outside.append({**item, 'center_um': point})
        else:
            location = matches[0]
            identity = location.get('case_id', location['rule'])
            cases[identity].append({'rule': item['rule'], 'cell': item.get('cell'), 'center_um': point})
    mismatches = []
    seen = {}
    for location in locations:
        identity = location.get('case_id', location['rule'])
        markers = cases[identity]
        counts = Counter(marker['rule'] for marker in markers)
        seen[identity] = sorted(counts)
        expected = set(location['expected'])
        observed = set(counts)
        count_mismatches = {
            rule: {'expected': count, 'observed': counts[rule],
                   'centers_um': [m['center_um'] for m in markers if m['rule'] == rule]}
            for rule, count in location.get('expected_counts', {}).items() if counts[rule] != count
        }
        forbidden = tuple(box for key in ('control_boxes', 'forbidden_boxes', 'forbidden_bboxes_um')
                          for box in location.get(key, ()))
        target = location.get('target_bbox_um')
        misplaced = [m for m in markers
                     if any(in_box(m['center_um'], box, closed=True) for box in forbidden)
                     or (target is not None and m['rule'] == location['rule']
                         and not in_box(m['center_um'], target, closed=True))]
        if observed != expected or count_mismatches or misplaced:
            mismatches.append({'case': identity, 'target': location['rule'], 'expected': sorted(expected),
                               'observed': seen[identity], 'missing': sorted(expected-observed),
                               'unexpected': sorted(observed-expected), 'count_mismatches': count_mismatches,
                               'misplaced_markers': misplaced})
    if outside or unreadable or mismatches:
        # Inspect every item before failing. Keep the complete reports in the build output;
        # bound examples in the short result without suppressing any category.
        raise AssertionError(json.dumps({'outside_count': len(outside),
                             'outside_by_rule': dict(Counter(item['rule'] for item in outside)),
                             'outside_examples': outside[:3], 'unreadable': unreadable,
                             'case_mismatches': mismatches}, sort_keys=True))
    return seen
