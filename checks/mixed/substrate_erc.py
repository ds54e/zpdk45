# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check that grounds with different names do not share one substrate (release 5.0).

A deep n-well (dnwell_iso, 34/0) closed by an nwell ring cuts a pwell tub off from the common
substrate. Two things are checked apart. The rules PRJ.DNW34.1-3 (tech/dnwell_erc.json) are
geometry: dnwell width, a 400 nm nwell band inside every dnwell edge, no pwell over that
ring. The electrical test merges the p-type regions: drawn pwell, the dnwell interior that nwell
leaves open, and the substrate just outside each dnwell edge. A region wholly inside one dnwell is
an isolated tub; any other is the common substrate. Body taps are traced through contacts, metal
and vias to their net labels, and two names in one substrate fail.
Every box is in nm, whatever the database unit of the layout.
"""
from itertools import combinations
import json
from pathlib import Path

from checks.evidence_schema import validate_receipt
from tools.strict_io import atomic_write_file, canonical_json, safe_path

ROOT = Path(__file__).resolve().parents[2]
LIMITS = ('PRJ.DNW34.1', 'PRJ.DNW34.2', 'PRJ.DNW34.3')
LEVERS = {LIMITS[0]: 'Draw every dnwell at least {:g} nm wide.',
          LIMITS[1]: 'Cover the {:g} nm band inside every dnwell edge with nwell, and keep ground names apart.',
          LIMITS[2]: 'Keep pwell and body taps of a tub inside its dnwell, clear of the nwell ring.'}
METALS = tuple(f'metal{n}' for n in range(1, 11))
VIAS = tuple(f'via{n}' for n in range(1, 10))
LAYERS = ('dnwell_iso', 'nwell', 'pwell', 'active', 'pimplant', 'contact', *METALS, *VIAS)
LIMIT_ID = 'limit.mixed-signal-top-assembly'  # LVS there omits the p-type substrate joining the grounds.


def validate(receipt):
    """Apply the shared schema, and require evidence of a pass: no finding, levers and controls."""
    validate_receipt(receipt)
    if receipt['verdict'] == 'PASS' and (receipt['findings'] or not (receipt['levers'] and receipt['negative_controls'])):
        raise ValueError('a passing receipt needs no finding, levers and negative controls')
    return receipt


def load(gds, root=ROOT):
    """Return merged regions and metal labels (text, layer, x, y) in layout units, and the limits.

    The limits hold the three rule values in layout units plus dbu_nm, the nm size of one unit."""
    import klayout.db as db  # Native geometry only; existing pinned package.
    overlay = json.loads((root/'tech/dnwell_erc.json').read_text())
    layers = {row['name']: row for row in json.loads((root/'tech/layers.json').read_text())['layers'] + overlay['layers']}
    rules = {row['id']: row for row in overlay['rules']}
    if set(LIMITS) - set(rules):
        raise ValueError('tech/dnwell_erc.json lacks the PRJ.DNW34 rules')
    layout = db.Layout()
    layout.read(str(safe_path(gds)))
    if len(layout.top_cells()) != 1:
        raise ValueError('expected one top cell')
    scale = layout.dbu * 1000
    cell, regions, labels = layout.top_cell(), {}, []
    for name in LAYERS:
        index = layout.find_layer(layers[name]['gds_layer'], 0)
        # Copy the polygons: a region built from the iterator would dangle once layout is freed.
        regions[name] = db.Region(list(db.Region(cell.begin_shapes_rec(index)).each_merged())) if index is not None else db.Region()
        for datatype in (1, 2) if name in METALS else ():
            index = layout.find_layer(layers[name]['gds_layer'], datatype)
            for text in db.Texts(cell.begin_shapes_rec(index)).each() if index is not None else ():
                labels.append((text.string, name, text.x, text.y))
    return regions, labels, dict({key: round(rules[key]['value'] / scale) for key in LIMITS}, dbu_nm=scale)


def nm(box, scale):
    """Return a box as [x1, y1, x2, y2] in nm, whole numbers kept as int."""
    return [int(v) if v == int(v) else v for v in (box.left*scale, box.bottom*scale, box.right*scale, box.top*scale)]


def pcomps(regions, tubs, ring):
    """Return (region, domain, enclosing dnwell index or None) per connected p-type component: each isolated one is its own domain."""
    import klayout.db as db  # Native geometry only; existing pinned package.
    dnwell, nwell = regions['dnwell_iso'], regions['nwell']
    halo = db.Region(dnwell.bbox().enlarged(ring, ring)) - dnwell - nwell if tubs else db.Region()
    parts = [db.Region(polygon) for polygon in (regions['pwell'] + (dnwell - nwell) + halo).merged().each()]
    inside = [next((i for i, tub in enumerate(tubs) if (part - tub).is_empty()), None) for part in parts]
    return [(part, 'psub' if i is None else f'iso:{n}', i) for n, (part, i) in enumerate(zip(parts, inside))]


def shorts(taps, comps):
    """Yield (box, [a, b], domain) for every two ground names whose body taps sit in one p-type component."""
    import klayout.db as db  # Native geometry only; existing pinned package.
    domains = {}
    for name, polygon in taps:
        home = next((h for region, h, _ in comps if (db.Region(polygon) - region).is_empty()), 'psub')
        domains.setdefault(home, {}).setdefault(name, []).append(polygon.bbox())
    for home, by_name in domains.items():
        for a, b in combinations(sorted(by_name), 2):
            yield min((p + q for p in by_name[a] for q in by_name[b]), key=lambda box: box.area()), [a, b], str(home)


def analyze(regions, labels, limits):
    """Return (findings, metrics, taps, comps); taps lists (ground name, polygon) of every named body tap."""
    import klayout.db as db  # Native geometry only; existing pinned package.
    found, scale = [], limits['dbu_nm']

    def add(kind, rule, shapes, **extra):  # one finding per shape, boxed in nm
        found.extend(dict(extra, kind=kind, rule=rule, bbox_nm=nm(shape.bbox(), scale)) for shape in shapes)

    width, ring = limits['PRJ.DNW34.1'], limits['PRJ.DNW34.2']
    nwell, pwell, dnwell = regions['nwell'], regions['pwell'], regions['dnwell_iso']
    tubs, gap_area = [], 0
    for polygon in dnwell.each():  # Geometry: PRJ.DNW34.1-3
        tub = db.Region(polygon)
        add('dnwell_width', 'PRJ.DNW34.1', tub.width_check(width).each())
        gaps = ((tub - tub.sized(-ring)) - nwell).merged()
        add('ring_gap', 'PRJ.DNW34.2', gaps.each())
        gap_area += gaps.area()
        add('pwell_crosses_dnwell', 'PRJ.DNW34.3', tub.edges().inside_part(pwell).each())  # pwell runs through the dnwell edge
        tubs.append(tub)
    add('pwell_over_nwell', 'PRJ.DNW34.3', (pwell & nwell & dnwell).each())  # both well types drawn on one spot of a tub
    # Electrical: connected p-type regions. A pwell drawn over nwell still conducts, so a bridge fails closed.
    comps = pcomps(regions, tubs, ring)
    ptap = regions['active'] & regions['pimplant'] & pwell
    conductors = {**{name: regions[name] for name in (*METALS, *VIAS, 'contact')}, 'ptap': ptap}
    graph = db.LayoutToNetlist('substrate_erc', scale / 1000)
    for name, region in conductors.items():
        graph.register(region, name)
        graph.connect(region)
    for lower, upper in [(via, metal) for n, via in enumerate(VIAS) for metal in METALS[n:n + 2]] + [('contact', 'metal1'), ('contact', 'ptap')]:
        graph.connect(conductors[lower], conductors[upper])
    graph.extract_netlist()
    nets = {}
    for text, layer, x, y in labels:
        net = graph.probe_net(conductors[layer], db.Point(x, y))
        if net is None or nets.setdefault(net.cluster_id, (text, net))[0] != text:
            add('label_unbound_or_conflicting', 'PRJ.DNW34.2', [db.Box(x, y, x, y)], nets=[text])
    named, taps = db.Region(), []
    for name, net in nets.values():  # only names that reach a body tap count as substrate grounds
        region = db.Region(list(graph.shapes_of_net(net, ptap).each())).merged()
        named += region
        taps += [(name, polygon) for polygon in region.each()]
    add('unlabelled_tap', 'PRJ.DNW34.2', (ptap - named).each())
    for box, pair, home in shorts(taps, comps):
        add('substrate_short', 'PRJ.DNW34.2', [box], nets=pair, domain=home)
    found.sort(key=lambda f: (f['kind'], f['bbox_nm'], f.get('nets', [])))
    metrics = dict(dnwell_tubs=len(tubs), isolated_regions=sum(tub is not None for *_, tub in comps),
                   ring_gaps=sum(f['kind'] == 'ring_gap' for f in found), ring_gap_area_nm2=round(gap_area * scale**2),
                   tap_nets=len({name for name, _ in taps}), shorted_pairs=sum(f['kind'] == 'substrate_short' for f in found))
    return found, metrics, taps, comps


def controls(regions, labels, limits, taps, comps):
    """Run the layout with a through-cut of one tub's nwell barrier and with no dnwell_iso.

    Search tubs in layout order for a cut from a p-type component across the barrier to the common substrate.
    If the ring-wide halos of the other tubs block every cut, retry with each candidate's own ring band
    available to cut. Only the candidate tub may open. Compare ring gaps, shorts (box, nets, domain) and
    the isolated region count predicted from the cut geometry with the new extraction."""
    import klayout.db as db  # Native geometry only; existing pinned package.
    tubs = [db.Region(polygon) for polygon in regions['dnwell_iso'].each()]
    if not tubs:
        return []
    scale, ring, nwell = limits['dbu_nm'], limits['PRJ.DNW34.2'], regions['nwell']
    isolated = sum(i is not None for *_, i in comps)
    area = regions['dnwell_iso'].bbox().enlarged(ring, ring)
    unit = round(1 / scale)  # 1 nm in layout units

    def bare(comp):  # components with a body tap first, so the cut has a short to predict
        return not any((db.Region(polygon) - comp[0]).is_empty() for _, polygon in taps)

    def entry(f):
        return ' '.join(filter(None, [f['kind'], '/'.join(f.get('nets', ())), ','.join(map(str, f['bbox_nm'])), f.get('domain', '')]))

    def through(relax_guard=False):
        for index, tub in enumerate(tubs):
            guard = (regions['dnwell_iso'] - tub).sized(ring)
            if relax_guard:
                guard -= tub - tub.sized(-ring)
            box = tub.bbox()
            reach = min(box.width(), box.height()) // 2
            for comp, home, _ in sorted((c for c in comps if c[2] == index), key=bare):
                edge, mid = comp.bbox(), comp.bbox().center()
                for window in (db.Box(area.left, mid.y - reach, edge.left + unit, mid.y + reach),
                               db.Box(edge.right - unit, mid.y - reach, area.right, mid.y + reach),
                               db.Box(mid.x - reach, edge.top - unit, mid.x + reach, area.top),
                               db.Box(mid.x - reach, area.bottom, mid.x + reach, edge.bottom + unit)):
                    cut = db.Region(window) & nwell - guard
                    after = pcomps(dict(regions, nwell=nwell - cut), tubs, ring)
                    opened = {(h, i) for r, h, i in comps if i is not None
                              and any((r - a).is_empty() for a, _, j in after if j is None)}
                    if ((home, index) in opened and {i for _, i in opened} == {index}
                            and sum(i is not None for *_, i in after) == isolated - len(opened)):
                        return tub, cut

    opening, result = through() or through(relax_guard=True), []
    runs = [('missing_dnwell', dict(regions, dnwell_iso=db.Region()), [])]
    if opening is None:
        result.append(dict(control_id='broken_nwell_ring', expected='FAIL a through-cut that opens one isolated region', passed=False,
                           observed='PASS no edge of any tub opens it alone'))
    else:
        tub, cut = opening
        gaps = [dict(kind='ring_gap', bbox_nm=nm(g.bbox(), scale)) for g in ((tub - tub.sized(-ring)) & cut).merged().each()]
        runs.insert(0, ('broken_nwell_ring', dict(regions, nwell=nwell - cut), gaps))
    for name, changed, gaps in runs:
        after = pcomps(changed, [db.Region(p) for p in changed['dnwell_iso'].each()], ring)
        want = [dict(kind='substrate_short', nets=pair, domain=home, bbox_nm=nm(box, scale)) for box, pair, home in shorts(taps, after)]
        if name == 'missing_dnwell' and not want:
            continue  # one ground name: nothing to short
        found, metrics, _, _ = analyze(changed, labels, limits)
        expected = sorted([*map(entry, gaps + want), f'isolated_regions {sum(i is not None for *_, i in after)}'])
        observed = sorted([*map(entry, found), f'isolated_regions {metrics["isolated_regions"]}'])
        result.append(dict(control_id=name, expected='FAIL ' + '; '.join(expected), passed=expected == observed,
                           observed=('FAIL ' if found else 'PASS ') + '; '.join(observed)))
    return result


def check(gds, root=ROOT):
    regions, labels, limits = load(gds, root)
    findings, metrics, taps, comps = analyze(regions, labels, limits)
    exercised = controls(regions, labels, limits, taps, comps)
    verdict = 'FAIL' if findings or not all(c['passed'] for c in exercised) else 'PASS' if exercised else 'UNSUPPORTED'
    rules = {f['rule'] for f in findings} or set(LIMITS)  # a failed control has no finding of its own
    return validate(dict(
        schema_version=1, case_id='dnwell_substrate_erc', domain='mixed', verdict=verdict,
        summary=f'{verdict}: {len(findings)} finding(s), {sum(c["passed"] for c in exercised)} of {len(exercised)} controls detected',
        metrics=metrics, limit_ids=[LIMIT_ID], indistinguishable_candidates=[], next_best_probe=None,
        levers=[LEVERS[r].format(limits[r] * limits['dbu_nm']) for r in LIMITS if r in rules],
        consumer_gate='substrate isolation of the mixed-signal converter floorplan',
        negative_controls=exercised, findings=findings))


def write_receipt(gds, out):
    """Write the receipt as one canonical line and return it."""
    receipt = check(gds)
    atomic_write_file(out, canonical_json(receipt))
    return receipt
