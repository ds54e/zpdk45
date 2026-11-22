# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run every original layout in separated, geometry-verified DRC batches."""
from collections import Counter
from fractions import Fraction
import math
from checks.common import write_json
from checks.drc.runtime import invoke, items
from checks.drc.verify import verify
from generators.klayout.generate import rules_v05

# Project execution value, not a geometry rule or sampling limit.
BATCH_SIZE = 12


def partition(entries, size=BATCH_SIZE):
    if type(size) is not int or size < 1:
        raise ValueError('Positive batch size required')
    identities = [row['id'] for row, path, expected in entries]
    if len(set(identities)) != len(identities):
        raise ValueError('Duplicate layout identity')
    return [entries[n:n+size] for n in range(0,len(entries),size)]


def clearance(doc):
    """Twice the largest generated physical rule distance, on the drawn grid."""
    rules = rules_v05(doc)
    values = {r['id']: Fraction(str(r['value'])) / (1000 if r['unit']=='pm' else 1)
              for r in rules if r['unit'] in ('nm','pm') and type(r['value']) in (int,float)}
    grid = values['GRID.1']
    nm = 2*math.ceil(max(values.values())/grid)*grid
    dbu = nm/Fraction(str(doc['layers.json']['database_unit_nm']['value']))
    if dbu.denominator != 1:
        raise ValueError('Batch clearance is not representable in DBU')
    return int(dbu)


def regions(layout, cell):
    import klayout.db as db
    return {(layout.get_info(layer).layer,layout.get_info(layer).datatype):
            db.Region(cell.begin_shapes_rec(layer)) for layer in layout.layer_indexes()}


def same_geometry(expected, actual):
    import klayout.db as db
    for pair in set(expected) | set(actual):
        if (expected.get(pair,db.Region()) ^ actual.get(pair,db.Region())).area():
            raise AssertionError('Batch copy changed physical geometry: '+str(pair))


def write_batch(entries, path, doc):
    import klayout.db as db
    ly=db.Layout(); ly.dbu=doc['layers.json']['database_unit_nm']['value']/1000
    top=ly.create_cell('PCELL_BATCH')
    gap=clearance(doc); cursor=gap
    locations=[]
    for row,source,expected in entries:
        original=db.Layout(); original.read(str(source))
        if original.dbu!=ly.dbu or len(original.top_cells())!=1:
            raise ValueError('Batch input must have one top cell and the declared DBU')
        before=regions(original,original.top_cell())
        copied=ly.create_cell(row['id']);copied.copy_tree(original.top_cell())
        after=regions(ly,copied)
        same_geometry(before,after)
        if not locations:
            # The copy oracle must detect a deliberately removed physical layer.
            layer=next(pair for pair,region in before.items() if not region.is_empty())
            bad=dict(after);bad[layer]=db.Region()
            try:same_geometry(before,bad)
            except AssertionError:pass
            else:raise AssertionError('Removed-layer batch control was accepted')
        bounds=copied.bbox()
        dx,dy=cursor-bounds.left,gap-bounds.bottom
        top.insert(db.CellInstArray(copied.cell_index(),db.Trans(dx,dy)))
        locations.append(dict(case_id=row['id'],rule=row['id'],expected=expected,
            bbox_um=[v*ly.dbu for v in (cursor-gap//2,gap//2,
                         cursor+bounds.width()+gap//2,gap+bounds.height()+gap//2)]))
        cursor+=bounds.width()+gap
    ly.write(str(path))
    return locations


def prepare_batch(index, entries, out, doc):
    stem=out/f'batch_{index:03d}'
    locations=write_batch(entries,stem.with_suffix('.gds'),doc)
    write_json(stem.with_suffix('.json'),locations)
    return stem, locations


def check_batch(stem, locations, deck, doc):
    invoke(deck,stem.with_suffix('.gds'),stem.with_suffix('.lyrdb'))
    markers=items(stem.with_suffix('.lyrdb'))
    warnings={r['id'] for r in rules_v05(doc) if r['kind'] in ('density_min','density_max')}
    verify([m for m in markers if m['rule'] not in warnings],locations)
    return Counter(clean=sum(not row['expected'] for row in locations),
                   negative=sum(bool(row['expected']) for row in locations),
                   density_warnings=sum(m['rule'] in warnings for m in markers),
                   batches=1,copy_negative_controls=1)
