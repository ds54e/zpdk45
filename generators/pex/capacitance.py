# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Local rectangular cross sections for area, edge and nearest-wire capacitance.

Lengths are nm. Geometry is a sequence of (net, layer, rectangle) records.
Same-net geometry remains in the shielding calculation; only emission omits
same-net terms. The edge rule is a local plane approximation, not a 3-D solve.
"""
from collections import defaultdict
from dataclasses import dataclass
import math
from typing import NamedTuple

from generators.pex.rules import field_range_nm


@dataclass(frozen=True)
class Shape:
    net: str
    layer: str
    rect: tuple


@dataclass(frozen=True)
class Edge:
    net: str
    layer: str
    axis: int  # Direction along the edge: x=0, y=1.
    coordinate: float
    low: float
    high: float
    normal: int


def _union_intervals(intervals):
    result=[]
    for a,b in sorted(intervals):
        if result and a<=result[-1][1]: result[-1]=(result[-1][0],max(b,result[-1][1]))
        else: result.append((a,b))
    return result


def tiles(shapes):
    """Disjoint rectangles for a layer; input overlaps on distinct nets fail."""
    shapes=list(shapes)
    for i,a in enumerate(shapes):
        for b in shapes[i+1:]:
            if a.net!=b.net and all(max(a.rect[k],b.rect[k])<=min(a.rect[k+2],b.rect[k+2]) for k in (0,1)):
                raise ValueError('Distinct nets touch or overlap on one conductor layer')
    levels=sorted({v for s in shapes for v in (s.rect[1],s.rect[3])})
    result=[]
    for y0,y1 in zip(levels,levels[1:]):
        mid=(y0+y1)/2
        present=[s for s in shapes if s.rect[1]<mid<s.rect[3]]
        xs=sorted({v for s in present for v in (s.rect[0],s.rect[2])})
        runs=[]
        for x0,x1 in zip(xs,xs[1:]):
            nets={s.net for s in present if s.rect[0]<(x0+x1)/2<s.rect[2]}
            if len(nets)>1: raise ValueError('Distinct nets overlap on one conductor layer')
            if not nets: continue
            net=nets.pop()
            if runs and runs[-1][0]==net and runs[-1][2]==x0: runs[-1]=(net,runs[-1][1],x1)
            else: runs.append((net,x0,x1))
        result.extend(Shape(net,shapes[0].layer,(x0,y0,x1,y1)) for net,x0,x1 in runs)
    return result


def edges(shapes):
    candidates=defaultdict(list)
    for s in shapes:
        if not isinstance(s.net,str) or not s.net:
            raise ValueError('A conductor requires a nonempty net name')
        x0,y0,x1,y1=s.rect
        for axis,coord,lo,hi,normal in ((0,y0,x0,x1,-1),(0,y1,x0,x1,1),
                                       (1,x0,y0,y1,-1),(1,x1,y0,y1,1)):
            candidates[s.net,s.layer,axis,coord].append((lo,hi,normal))
    output=[]
    for (net,layer,axis,coordinate),segments in candidates.items():
        points=sorted({v for a,b,_ in segments for v in (a,b)})
        runs=[]
        for lo,hi in zip(points,points[1:]):
            normal=sum(n for a,b,n in segments if a<(lo+hi)/2<b)
            if not normal: continue
            if abs(normal)!=1: raise ValueError('Invalid overlapping boundary geometry')
            if runs and runs[-1][2]==normal and runs[-1][1]==lo: runs[-1]=(runs[-1][0],hi,normal)
            else: runs.append((lo,hi,normal))
        output.extend(Edge(net,layer,axis,coordinate,a,b,n) for a,b,n in runs)
    return output


def _crossings(shapes,axis,position):
    by_net=defaultdict(list)
    for s in shapes:
        r=s.rect
        if r[axis]<position<r[axis+2]: by_net[s.net].append((r[1-axis],r[3-axis]))
    return sorted((a,b,net) for net,items in by_net.items() for a,b in _union_intervals(items))


def grouped_geometry(shapes, layer_order, device_regions):
    device_regions=tuple(device_regions)
    for rect in device_regions:
        if (len(rect)!=4 or not all(math.isfinite(v) for v in rect)
                or rect[0]>=rect[2] or rect[1]>=rect[3]):
            raise ValueError('Device regions require finite positive Manhattan rectangles')
    order={layer:i for i,layer in enumerate(layer_order)}
    grouped=defaultdict(list)
    for s in shapes:
        if not isinstance(s.net,str) or not s.net:
            raise ValueError('A conductor requires a nonempty net name')
        if s.layer not in order: raise ValueError('Unsupported capacitance conductor layer')
        if len(s.rect)!=4 or not all(math.isfinite(v) for v in s.rect) or s.rect[0]>=s.rect[2] or s.rect[1]>=s.rect[3]:
            raise ValueError('Expected finite positive Manhattan rectangles')
        grouped[s.layer].append(s)
    return {layer:tiles(items) for layer,items in grouped.items()}


class _Piece(NamedTuple):
    """One stretch of an edge with a constant perpendicular extent."""
    low: float
    high: float
    width: float   # Wire width the section model sees behind this piece.
    run: float     # Contiguous same-layer stretch that is at least this wide.
    skipped: bool  # A short end or corner face: outside the 2-D model.

    @property
    def end_face(self):
        return self.width > self.run


def _edge_pieces(items, edge, field_range):
    """Split an edge at its own layer's breakpoints and judge each piece.

    Only same-layer geometry splits the edge, so wires and devices on other
    layers never shorten a run. Adjacent splits with the same perpendicular
    extent merge into one piece. A piece measures its run as the contiguous
    stretch of the edge whose pieces are all at least as deep, so a wide plate
    keeps a long run past a feed wire or jog. A piece that is still deeper
    than that run and shorter than the field range is a bump when shallower
    conductor flanks both ends: the back edge of a crossbar or a tapped rail,
    judged at the width of the flanking wire. Anywhere else it is a short end
    or corner face and is skipped.
    """
    axis = edge.axis
    points = sorted({edge.low, edge.high} | {v for s in items for v in (s.rect[axis], s.rect[axis+2])
                                             if edge.low < v < edge.high})
    spans = []
    for lo, hi in zip(points, points[1:]):
        own = next((a, b) for a, b, n in _crossings(items, axis, (lo+hi)/2) if n == edge.net and
                   (b == edge.coordinate if edge.normal > 0 else a == edge.coordinate))
        if spans and spans[-1][2] == own:
            spans[-1][1] = hi
        else:
            spans.append([lo, hi, own])
    depth = [own[1]-own[0] for _, _, own in spans]

    def stretch(i, floor):
        left = right = i
        while left > 0 and depth[left-1] >= floor:
            left -= 1
        while right < len(spans)-1 and depth[right+1] >= floor:
            right += 1
        return left, right, spans[right][1]-spans[left][0]

    pieces = []
    for i, (lo, hi, _) in enumerate(spans):
        width = depth[i]
        left, right, run = stretch(i, width)
        skipped = False
        while width > run and run < field_range:
            if left == 0 or right == len(spans)-1:
                skipped = True
                break
            # Shallower conductor on both sides: look through to its width.
            width = max(depth[left-1], depth[right+1])
            left, right, run = stretch(i, width)
        pieces.append(_Piece(lo, hi, width, run, skipped))
    return pieces


def _piece_at(pieces, position):
    return next((p for p in pieces if p.low <= position < p.high), None)


def _facing_piece(profile, key, position):
    """The judged piece of the edge that faces an active edge, if one is recorded."""
    return _piece_at(profile.get(key, ()), position)


def _fringe_samples(own, coordinate, normal, boundaries, field_range):
    """Weight plane environments by the covered fraction of the inward strip."""
    lo, hi = own
    depth = min((hi-lo)/2, field_range)
    # Partition both inward strips at the same distances so the two-sided
    # plane clamp compares corresponding fractions of the section.
    stops = sorted({0, depth} | {d for v in boundaries for d in (v-lo, hi-v)
                                 if 0 < d < depth})
    for near, far in zip(stops, stops[1:]):
        yield coordinate-normal*(near+far)/2, (far-near)/depth, near


def _lateral_notices(edge, neighbors, field_range, cutoff, advisories):
    """Flag close same-net runs and the distinct nets hidden by the nearest run."""
    if len(neighbors) < 2:
        return
    nearest, *farther = neighbors if edge.normal > 0 else reversed(neighbors)
    a, b, net = nearest
    c, d, next_net = farther[0]
    gap, next_gap = ((a-edge.coordinate, c-b) if edge.normal > 0
                     else (edge.coordinate-b, a-d))
    recommend = "consider wire_model='complete'"
    if edge.net == net == next_net and max(gap, next_gap) <= field_range:
        advisories.add(f'{edge.layer}: dense same-net comb; {recommend}')
    for a, b, target in farther:
        distance = a-edge.coordinate if edge.normal > 0 else edge.coordinate-b
        if distance > cutoff:
            break
        if target not in (edge.net, net):
            advisories.add(f'{edge.layer}: nearest-neighbor shadowing; {recommend}')
            break


def extract(shapes,provider,substrate_net,layer_order,device_regions=(),*,
            area_tiles=None,substrate_edges=None,ownership=None,
            kit_version=None, wire_model='present'):
    """Return lumped net-pair capacitors and explicit unverified-width notices.

    Vertical projection boundaries partition areas and edge intervals. Each
    physical edge uses its wire's actual transverse width; a partial covering
    plane owns only its covered edge/area. It is approximated as an infinite
    plane for that edge coefficient. Opposite edges can see different planes.
    Directed lateral coefficients from unlike environments are averaged so the
    emitted capacitor is reciprocal; the two plane corrections stay local.
    Layout requests from release 6.0 onward use the field-range cutoff and
    fractionally covered fringe. Direct calls with stack coefficients use
    the selected kit, while unversioned layout requests retain legacy geometry.
    """
    device_regions=tuple(device_regions)
    def device_region(axis,along,across,sign=0):
        return any(r[axis]<along<r[axis+2] and
            (r[1-axis]<across<r[3-axis] or
             sign>0 and across==r[1-axis] or sign<0 and across==r[3-axis])
            for r in device_regions)
    order={layer:i for i,layer in enumerate(layer_order)}
    grouped=grouped_geometry(shapes,layer_order,device_regions)
    all_shapes=[s for items in grouped.values() for s in items]
    caps=defaultdict(float); notices=set(); advisories=set(); sections={}
    if kit_version is None:
        from generators.klayout import release
        from generators.pex.coefficients import Coefficients

        # Standalone coefficient tables need not supply stack thicknesses.
        kit_version = release.kit_version() if isinstance(provider, Coefficients) else (0, 0)
    field_range = {layer: field_range_nm(provider.environment(layer, 'substrate', 'open')[2].thickness)
                   for layer in grouped} if kit_version >= (6, 0) else {}
    owned_bounds = defaultdict(set)

    def emit(a,b,kind,value):
        if not math.isfinite(value): raise ValueError('Nonfinite local capacitance')
        if a!=b: caps[tuple(sorted((a,b)))+(kind,)]+=value

    def covering(layer,axis,along,across,sign=0):
        # At an edge, choose the limit approached from inside the wire.
        for s in grouped.get(layer,[]):
            r=s.rect
            if r[axis]<along<r[axis+2] and ((r[1-axis]<across<r[3-axis]) or
                (sign>0 and across==r[1-axis]) or (sign<0 and across==r[3-axis])):
                return s.net
        return None

    def environment(layer,axis,along,across,sign=0):
        index=order[layer]
        lower,lnet='substrate',substrate_net; upper,unet='open',None
        for name in reversed(layer_order[:index]):
            net=covering(name,axis,along,across,sign)
            if net is not None: lower,lnet=name,net;break
        for name in layer_order[index+1:]:
            net=covering(name,axis,along,across,sign)
            if net is not None: upper,unet=name,net;break
        return lower,lnet,upper,unet

    # Count vertical area once, from each upper conductor to the nearest lower
    # conductor. Lower shapes, including shapes on the same net, shield deeper ones.
    for s in all_shapes:
        x0,y0,x1,y1=s.rect
        owned = ownership.overlaps(s) if ownership is not None else ()
        if field_range and owned:
            owned_bounds[s.layer, s.net].update(tuple(r) for r in owned)
        if any(r[0]<=x0 and r[1]<=y0 and r[2]>=x1 and r[3]>=y1 for r in owned):
            continue
        relevant=[r for r in all_shapes if order[r.layer]<order[s.layer] and
                  r.rect[0]<x1 and r.rect[2]>x0 and r.rect[1]<y1 and r.rect[3]>y0]
        xs=sorted({x0,x1}|{v for r in relevant for v in (r.rect[0],r.rect[2]) if x0<v<x1}|{v for r in device_regions for v in (r[0],r[2]) if x0<v<x1})
        ys=sorted({y0,y1}|{v for r in relevant for v in (r.rect[1],r.rect[3]) if y0<v<y1}|{v for r in device_regions for v in (r[1],r[3]) if y0<v<y1})
        if owned:
            xs=sorted(set(xs)|{v for r in owned for v in (r[0],r[2]) if x0<v<x1})
            ys=sorted(set(ys)|{v for r in owned for v in (r[1],r[3]) if y0<v<y1})
        for a,b in zip(xs,xs[1:]):
            for c,d in zip(ys,ys[1:]):
                if any(r[0] <= a and b <= r[2] and r[1] <= c and d <= r[3] for r in owned):
                    continue
                lower,net,_,_=environment(s.layer,0,(a+b)/2,(c+d)/2)
                if lower=='substrate' and device_region(0,(a+b)/2,(c+d)/2): continue
                _,_,env=provider.environment(s.layer,lower,'open')
                emit(s.net,net,'substrate_area' if lower=='substrate' else 'area',
                     env.plates(b-a)[0]*(d-c)*1e-9)
                if area_tiles is not None and s.net!=net:
                    area_tiles.append(dict(a=s.net,b=net,upper=s.layer,lower=lower,rect=(a,c,b,d)))

    for layer,items in grouped.items():
        range_nm = field_range.get(layer)
        layer_edges = edges(items)
        # Release 6.0: judge every edge piece first so a facing edge can be looked up.
        pieces_of = {edge: _edge_pieces(items, edge, range_nm) for edge in layer_edges} if range_nm else {}
        profile = defaultdict(list)
        for edge, pieces in pieces_of.items():
            profile[edge.axis, edge.coordinate, edge.normal, edge.net].extend(pieces)
        for edge in layer_edges:
            axis=edge.axis
            points=sorted({edge.low,edge.high}|{v for s in all_shapes for v in (s.rect[axis],s.rect[axis+2]) if edge.low<v<edge.high}|{v for r in device_regions for v in (r[axis],r[axis+2]) if edge.low<v<edge.high})
            if range_nm and owned_bounds:
                points = sorted(set(points) | {v for r in owned_bounds.get((layer, edge.net), ())
                                               for v in (r[axis], r[axis+2])
                                               if edge.low < v < edge.high})
            for lo,hi in zip(points,points[1:]):
                mid=(lo+hi)/2
                runs=_crossings(items,axis,mid)
                own=next((a,b) for a,b,n in runs if n==edge.net and
                         (b==edge.coordinate if edge.normal>0 else a==edge.coordinate))
                if ownership is not None and ownership.owns_edge(edge,mid,own):
                    continue
                width=own[1]-own[0]
                if range_nm:
                    # Release 6.0: a short end or corner face is outside the 2-D model.
                    piece = _piece_at(pieces_of[edge], mid)
                    if piece.skipped:
                        continue
                    width, end_face, run = piece.width, piece.end_face, piece.run
                else:
                    run = edge.high-edge.low
                    # A short end face has no translation-invariant wire section.
                    # End/corner corrections are outside this 2-D model.
                    end_face = width > edge.high-edge.low
                    if end_face:
                        continue
                samples = [(edge.coordinate, 1., 0)]
                if range_nm is not None:
                    boundaries = {v for s in all_shapes if s.layer != layer and s.rect[axis]<mid<s.rect[axis+2]
                                  for v in (s.rect[1-axis], s.rect[3-axis])}
                    samples = _fringe_samples(own, edge.coordinate, edge.normal, boundaries, range_nm)
                active=device_region(axis,mid,edge.coordinate,-edge.normal)
                neighbors=[(a,b,n) for a,b,n in runs if (a>edge.coordinate if edge.normal>0 else b<edge.coordinate)]
                if neighbors:
                    a,b,net=min(neighbors,key=lambda r:r[0]-edge.coordinate if edge.normal>0 else edge.coordinate-r[1])
                    gap=a-edge.coordinate if edge.normal>0 else edge.coordinate-b
                    neighbor_width, neighbor_end_face, coupled = b-a, False, True
                    neighbor_run = b-a
                    if range_nm:
                        # Judge the facing edge as it judges itself, so a face skipped
                        # on one side is skipped on the other and the coupling stays reciprocal.
                        facing = (axis, a if edge.normal>0 else b, -edge.normal, net)
                        opposite = _facing_piece(profile, facing, mid)
                        if opposite is not None:
                            neighbor_width, neighbor_end_face = opposite.width, opposite.end_face
                            neighbor_run = opposite.run
                            coupled = not opposite.skipped
                if substrate_edges is not None:
                    lower, lnet, _, _ = environment(layer,axis,mid,edge.coordinate,-edge.normal)
                    if lower=='substrate' and not active and lnet not in (None,edge.net):
                        substrate_edges.append(dict(net=edge.net,layer=layer,axis=axis,
                            coordinate=edge.coordinate,normal=edge.normal,low=lo,high=hi))
                for sample, weight, near in samples:
                    lower,lnet,upper,unet=environment(layer,axis,mid,sample,-edge.normal)
                    if active and lower=='substrate': lnet=None
                    isolated=provider.isolated(layer,width,lower,upper)
                    # An end face hides the width notice only while its run is in range.
                    limit=512*(provider.environment(layer,lower,upper)[0].get('minimum_width') or 0)
                    if isolated['unverified_width'] and (not end_face or (limit and run>limit)): notices.add(f'{layer}: edge width beyond verified extrapolation range')
                    fringe=[v/2 for v in isolated['edge']]
                    if neighbors:
                        item,_,_=provider.environment(layer,lower,upper)
                        if range_nm is not None and wire_model == 'present':
                            _lateral_notices(edge, neighbors, range_nm, item['cutoff'], advisories)
                    if neighbors and coupled:
                        pair=provider.pair(layer,width,neighbor_width,gap,lower,upper)
                        if (limit and neighbor_width>limit and (not end_face or run>limit)
                                and (not neighbor_end_face or neighbor_run>limit)):
                            notices.add(f'{layer}: neighbour width beyond verified extrapolation range')
                        fringe=[v+delta for v,delta in zip(fringe,pair['delta'][0])]
                        emit(edge.net,net,'lateral',pair['mutual']*(hi-lo)*1e-9/2*weight)
                    # The clamp uses the full plane charge on both sides.
                    key=(layer,axis,lo,hi,own,edge.net,near,weight)
                    sections.setdefault(key,[]).append(dict(
                        lower=lower,lnet=lnet,upper=upper,unet=unet,
                        fringe=fringe,neighbor=bool(neighbors and coupled)))
                    for target,value in zip((lnet,unet),fringe):
                        if target is not None: emit(edge.net,target,'fringe',value*(hi-lo)*1e-9*weight)
    clamped=0; clamped_pairs=set()
    for (layer,axis,lo,hi,own,net,near,weight),sides in sections.items():
        if len(sides)!=2 or not all(side['neighbor'] for side in sides): continue
        first,second=sides
        hit=False
        for i,(plane,target) in enumerate((('lower','lnet'),('upper','unet'))):
            if first[target] is None or (first[plane],first[target])!=(second[plane],second[target]): continue
            _,_,env=provider.environment(layer,first['lower'],first['upper'])
            coefficient=env.plates(own[1]-own[0])[i]+sum(s['fringe'][i] for s in sides)
            if coefficient<0:
                emit(net,first[target],'fringe',-coefficient*(hi-lo)*1e-9*weight)
                clamped_pairs.add(tuple(sorted((net,first[target]))))
                hit=True
        clamped+=hit
    contributions=defaultdict(list)
    for (a,b,kind),value in caps.items(): contributions[a,b].append(value)
    totals={pair:math.fsum(values) for pair,values in contributions.items()}
    # Scaling an explicitly zero-clamped coefficient into farads can leave an
    # ulp of cancellation residue between the separately reported area/fringe.
    # Clear only that floating-point residue, only on an approved clamp pair.
    for pair in clamped_pairs:
        if pair in totals and abs(totals[pair])<=8*math.ulp(sum(abs(v) for v in contributions[pair])):
            totals[pair]=0.
    if any(value<0 for value in totals.values()):
        raise ValueError('Local plane approximation produced a negative net capacitance')
    report=dict(clamped_intervals=clamped,notices=sorted(notices),
                components=[dict(a=a,b=b,kind=kind,farads=v) for (a,b,kind),v in sorted(caps.items()) if v])
    # Release 6.0 modelling advisories stay apart from fatal notices.
    if kit_version >= (6, 0): report['advisories']=sorted(advisories)
    return [dict(a=a,b=b,farads=v) for (a,b),v in sorted(totals.items()) if v>0],report


def polygon_rectangles(rings):
    """Exact Manhattan polygon decomposition, with holes; no bbox substitution."""
    segments=[]
    for ring in rings:
        if len(ring)<4: raise ValueError('Capacitance requires Manhattan polygons')
        for a,b in zip(ring,ring[1:]+ring[:1]):
            if a[0]!=b[0] and a[1]!=b[1]:
                raise ValueError('Capacitance solver cannot represent non-Manhattan shapes')
            if a!=b: segments.append((a,b))
    ys=sorted({p[1] for edge in segments for p in edge})
    result=[]
    for lo,hi in zip(ys,ys[1:]):
        mid=(lo+hi)/2
        xs=sorted(a[0] for a,b in segments if a[0]==b[0] and min(a[1],b[1])<mid<max(a[1],b[1]))
        if len(xs)%2: raise ValueError('Invalid Manhattan polygon boundary')
        result.extend((a,lo,b,hi) for a,b in zip(xs[::2],xs[1::2]) if a<b)
    return result
