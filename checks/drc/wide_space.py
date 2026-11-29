# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare bounded polygon selection with unfiltered width checks."""
import os
import random
import re
import subprocess

from generators.klayout.generate import check_expression, um, WIDE_CANDIDATES
from generators.klayout.manifest import executable


_COMPLETION_TAG = 'ZPDK45_WIDE_SPACING_COMPLETE'


def _read_completions(returncode, stdout, rules):
    if returncode != 0:
        raise AssertionError(f'Wide-spacing comparison exited with status {returncode}. See wide-seams.log')

    expected = {rule['id'] for rule in rules}
    completed = set()
    for line in stdout.split('\n'):
        if not line.lstrip().startswith(_COMPLETION_TAG):
            continue
        match = re.fullmatch(rf'{_COMPLETION_TAG} ([A-Za-z0-9_.]+)', line)
        if match is None:
            raise AssertionError(f'Malformed wide-spacing completion line: {line!r}')
        rule_id = match[1]
        if rule_id not in expected:
            raise AssertionError(f'Unexpected wide-spacing completion ID: {rule_id}')
        if rule_id in completed:
            raise AssertionError(f'Repeated wide-spacing completion ID: {rule_id}')
        completed.add(rule_id)

    missing = expected - completed
    if missing:
        raise AssertionError('Missing wide-spacing completion IDs: ' + ', '.join(sorted(missing)))
    return len(completed)


def verify_wide_space(out, doc):
    import klayout.db as db
    rules=[r for r in doc['rules.json']['rules'] if r['kind']=='wide_space']
    ly=db.Layout();ly.dbu=doc['layers.json']['database_unit_nm']['value']/1000
    cell=ly.create_cell('WIDTH_SEAMS')
    # Project test values: translated threshold cases and seeded rectangles
    # spanning both axes, including intersecting and long polygons.
    rng=random.Random(451003)
    for index,r in enumerate(rules):
        layer=ly.layer(index+1,0);c=r['conditions']
        w=c['width_gt_nm'];length=c['length_gt_nm'];space=r['value']
        for n,(dw,dl,ds) in enumerate(((-.5,0,0),(0,0,0),(.5,.5,-.5),(.5,0,-.5),(.5,.5,0))):
            x=10000*(n-2)-w/2;y=10000*(n-2)-length/2
            for dx in (0,w+dw+space+ds):
                box=(x+dx,y,x+dx+w+dw,y+length+dl)
                cell.shapes(layer).insert(db.Box(*(round(v/(ly.dbu*1000)) for v in box)))
        for n in range(30):
            x=rng.randint(-40,40)*1000;y=rng.randint(-40,40)*1000
            box=(x,y,x+rng.randint(1,4)*w,y+rng.randint(1,8)*length)
            cell.shapes(layer).insert(db.Box(*(round(v/(ly.dbu*1000)) for v in box)))
        # Triangles compare non-Manhattan input handling. They produce no
        # markers in isolation and do not prove the rectilinear guard necessary.
        # The guard is retained because the slab proof assumes Manhattan edges.
        for n in range(3):
            x=60000+n*10000
            cell.shapes(layer).insert(db.Polygon([db.Point(round(a/(ly.dbu*1000)),round(b/(ly.dbu*1000)))
                for a,b in ((x,0),(x+w/2,length*2),(x-w/2,length*2))]))
        def polygon(points):
            return db.Polygon([db.Point(round(x/(ly.dbu*1000)),round(y/(ly.dbu*1000))) for x,y in points])
        x,y=100000,100000
        cell.shapes(layer).insert(polygon([(x,y),(x+4*w,y),(x+4*w,y+2*length),
            (x+2*w,y+2*length),(x+2*w,y+4*length),(x,y+4*length)]))
        gap=space-2.5
        # The facing lower arm must contribute markers, even if the other
        # polygon remains available as a spacing peer after a bad selection.
        cell.shapes(layer).insert(polygon([(x+4*w+gap,y),(x+6*w+gap,y),
            (x+6*w+gap,y+2*length),(x+4*w+gap,y+2*length)]))
        x+=10*w+3*space
        hole=polygon([(x,y),(x+6*w,y),(x+6*w,y+6*length),(x,y+6*length)])
        hole.insert_hole([db.Point(round(a/(ly.dbu*1000)),round(b/(ly.dbu*1000)))
                         for a,b in [(x+2*w,y+2*length),(x+2*w+gap,y+2*length),
                                     (x+2*w+gap,y+4*length),(x+2*w,y+4*length)]])
        cell.shapes(layer).insert(hole)
    layout=out/'wide-seams.gds';ly.write(str(layout))
    lines=['source($input)',WIDE_CANDIDATES]
    for index,r in enumerate(rules):
        c=r['conditions'];name='m'
        lines += [f'm=input({index+1},0)',
            f'expected=m.drc(width > {um(c["width_gt_nm"])}).first_edges.separation(m.edges, {um(r["value"])}, projection, projecting > {um(c["length_gt_nm"])})',
            'actual='+check_expression(r,name,doc['layers.json']['database_unit_nm']['value']),
            # Compare exact ordered edge-pair geometry, not just counts/areas.
            'a=actual.data.each.map { |e| e.to_s }.sort',
            'b=expected.data.each.map { |e| e.to_s }.sort',
            f'raise "Filtered spacing differs: {r["id"]}" unless a==b',
            f'raise "Empty spacing negative control: {r["id"]}" if b.empty?',
            # Removing a known marker must change the exact comparison.
            'raise "Removed marker control failed" if a[1..-1]==b']
        for label, predicate in (('boxes only','polygon.is_box?'),
                                 ('no holes','polygon.holes == 0')):
            lines += ['wrong=polygon_layer',
                'm.data.merged.each { |polygon| wrong.data.insert(polygon) if '+predicate+' }',
                f'fault=wrong.drc(width > {um(c["width_gt_nm"])}).first_edges.separation(m.edges, {um(r["value"])}, projection, projecting > {um(c["length_gt_nm"])})',
                'f=fault.data.each.map { |e| e.to_s }.sort',
                f'raise "Undetected {label} filter: {r["id"]}" if f==b']
        lines.append(f'puts "{_COMPLETION_TAG} {r["id"]}"')
    deck=out/'wide-seams.drc';deck.write_text('\n'.join(lines)+'\n')
    result=subprocess.run([executable('klayout'),'-b','-r',str(deck),'-rd','input='+str(layout)],
                          capture_output=True,text=True,env={**os.environ,'QT_QPA_PLATFORM':'offscreen'})
    (out/'wide-seams.log').write_text(result.stdout+'\n'+result.stderr)
    count = _read_completions(result.returncode, result.stdout, rules)

    # Remove one completion from the verified transcript to exercise the reader.
    if rules:
        removed_id = rules[0]['id']
        stdout_lines = result.stdout.split('\n')
        stdout_lines.remove(f'{_COMPLETION_TAG} {removed_id}')
        try:
            _read_completions(result.returncode, '\n'.join(stdout_lines), rules)
        except AssertionError as exc:
            if str(exc) != f'Missing wide-spacing completion IDs: {removed_id}':
                raise
        else:
            raise AssertionError(f'Wide-spacing control accepted missing ID: {removed_id}')
    return count
