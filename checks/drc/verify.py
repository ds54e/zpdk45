# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Report oracle: category and geometric location, with no category suppression."""
import re
import json
from collections import Counter
from decimal import Decimal
from checks.drc.expectations import validate_expected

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
        points = [tuple(Decimal(c) for c in pair) for pair in re.findall(r'(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)',item['values'][0])]
        if len(points)!=4:
            raise AssertionError('Unreadable regression edge-pair geometry')
        measured = (points[:2],points[2:])
        if not any(all(all(on_segment(point,expected[index]) for point in measured[slot])
                       for slot,index in enumerate(order)) for order in ((0,1),(1,0))):
            raise AssertionError('Regression marker is not on the two hand-computed facing edges: '+str(item))
    return {'checked':True,'markers':len(items),'coordinates':'Exact decimal micrometres; both physical facing edge segments checked.'}


def marker_center(item):
    points = []
    for value in item['values']:
        points += [(float(x), float(y)) for x, y in re.findall(r'(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?),\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)', value)]
    if not points:
        raise AssertionError('Native marker has no readable geometric location: ' + str(item))
    return ((min(x for x, _ in points)+max(x for x, _ in points))/2,
            (min(y for _, y in points)+max(y for _, y in points))/2)


def verify(items, locations):
    seen = {}
    for location in locations:
        validate_expected(location['expected'])
        identity = location.get('case_id', location['rule'])
        if identity in seen:
            raise AssertionError(f'Duplicate DRC case identity: {identity!r}')
        seen[identity] = set()
    outside = []
    unreadable = []
    for item in items:
        try:
            x, y = marker_center(item)
        except AssertionError as error:
            unreadable.append(str(error))
            continue
        matches = [location for location in locations if location['bbox_um'][0] <= x < location['bbox_um'][2]
                   and location['bbox_um'][1] <= y < location['bbox_um'][3]]
        if len(matches) != 1:
            outside.append(item)
        else:
            identity = matches[0].get('case_id', matches[0]['rule'])
            seen[identity].add(item['rule'])
    mismatches = []
    for location in locations:
        identity = location.get('case_id', location['rule'])
        expected = set(location['expected'])
        if seen[identity] != expected:
            mismatches.append({'case': identity, 'target': location['rule'], 'expected': sorted(expected),
                               'observed': sorted(seen[identity]),
                               'missing': sorted(expected-seen[identity]),
                               'unexpected': sorted(seen[identity]-expected)})
    if outside or unreadable or mismatches:
        # Inspect every item before failing. Keep the complete reports in the build output;
        # bound examples in the short result without suppressing any category.
        raise AssertionError(json.dumps({'outside_count': len(outside),
                             'outside_by_rule': dict(Counter(item['rule'] for item in outside)),
                             'outside_examples': outside[:3], 'unreadable': unreadable,
                             'case_mismatches': mismatches}, sort_keys=True))
    return {rule: sorted(ids) for rule, ids in seen.items()}
