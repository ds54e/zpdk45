# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""KLayout DRC fragments for release 6.0 and the shared tap reach kernel."""


def active_enclosure(n):
    # Sizing against the union alone would erase a boundary between abutting wells.
    return (f"(((active & nwell).sized({n}) - nwell) | ((active & pwell).sized({n}) - pwell) | "
            f"((active - well).sized({n}) - well))")


def gate_implant(base, n):
    # Keep edge pairs separate from polygon results in the rule's output array.
    return (f"{base}, nimplant.enclosing((gate & nimplant), {n}) + pimplant.enclosing((gate & pimplant), {n}), "
            f"nimplant.separation((gate & pimplant), {n}) + pimplant.separation((gate & nimplant), {n}), "
            "(gate & nimplant).interacting(pimplant), (gate & pimplant).interacting(nimplant), (gate - implant)")


# An opposite-polarity tap can share the diffusion away from the gate.
WRONG_SD_IMPLANT = ("((sd_active & pimplant).interacting(gate & nimplant) | "
                    "(sd_active & nimplant).interacting(gate & pimplant))")

WELL_CONNECTIONS = [
    'well_netter.connect(field_poly - polyres, contact)',
    'contacted_ntap = ntap.overlapping(contact)',
    'contacted_ptap = ptap.overlapping(contact)',
]


def tap_reach(radius, count, band, v60):
    deck = [
        f'# Tap Euclidean coverage: inscribed {count}-gon; axes exact; maximum non-axis over-report band <= {band:.6f} nm, never a false pass outside the radius.',
        f'tap_radius = ({radius} / dbu).round',
        '# Two DBU inward guard on the non-axis kernel; exact axis sweeps preserve the <= radius boundary.',
        'tap_inner_radius = [tap_radius - 2, 0].max',
        f'tap_points = (0...{count}).map do |i|',
        f'  if i % {count//4} == 0',
        f'    [[tap_inner_radius, 0], [0, tap_inner_radius], [-tap_inner_radius, 0], [0, -tap_inner_radius]][i / {count//4}]',
        '  else',
        f'    angle = 2.0 * Math::PI * i / {count}',
        '    x, y = Math.cos(angle), Math.sin(angle)',
        '    [(x.abs * tap_inner_radius).floor * (x < 0 ? -1 : 1), (y.abs * tap_inner_radius).floor * (y < 0 ? -1 : 1)]',
        '  end', 'end',
        'tap_kernel = RBA::Polygon.new(tap_points.map { |x, y| RBA::Point.new(x, y) })',
    ]
    for tap in ('ntap', 'ptap'):
        source = f'contacted_{tap}' if v60 else tap
        deck += [f'{tap}_reach = polygon_layer',
                 f'{tap}_reach.data.insert({source}.data.minkowski_sum(tap_kernel).merged)',
                 f'{tap}_reach.data.insert({source}.data.minkowski_sum(RBA::Edge.new(-tap_radius, 0, tap_radius, 0)))',
                 f'{tap}_reach.data.insert({source}.data.minkowski_sum(RBA::Edge.new(0, -tap_radius, 0, tap_radius)))',
                 f'{tap}_reach.merge']
    return deck


EXTENSION_CHECKS = """extension_errors = ->(layer, other, exterior, limit) {
  outer, boundary = layer.edges, other.edges
  mouths = gate.edges & exterior.edges
  inner = (boundary - boundary.inside_part(layer).not_interacting(outer)) & mouths
  axis_outer = outer.with_angle(ortho)
  short = axis_outer.enclosing(inner.with_angle(ortho), limit, projection) +
    axis_outer.enclosing(inner.without_angle(ortho), limit) + outer.without_angle(ortho).enclosing(inner, limit)
  shared = outer & boundary
  ends = outer.start_segments(0) + outer.end_segments(0)
  clipped = outer.inside_part(other)
  inside = clipped.not_interacting(boundary) | outer.inside(other).not_interacting(shared)
  bends = inside.interacting(layer.corners(-180..0, as_dots)).interacting(layer.corners(0..180, as_dots))
  tips = (inside - bends) + clipped.not_interacting(inside).interacting(ends.not_interacting(boundary))
  continuing, pointed, span = edge_layer, edge_layer, ->(q, u, v) { RBA::Region.new(RBA::Polygon.new([q, q + u, q + u + v, q + v])) }
  exit_count = ->(edges) { (edges.each.map(&:p1) - edges.each.map(&:p2)).size }
  gate.interacting(tips + bends).data.merged(true, 0).each do |polygon|
    body, whole, reach = RBA::Region.new(polygon), RBA::Edges.new(polygon), 2 * (polygon.bbox.width + polygon.bbox.height)
    openings = whole & mouths.data
    next unless exit_count[openings] > 1
    connects_exits = ->(region) { region.merged(true, 0).each.any? { |part| (openings - RBA::Edges.new(part)).is_empty? } }
    (0..polygon.holes).each do |i|
      sides, turn = polygon.each_edge(i).to_a, ->(j) { sides[j - 1].d.vprod_sign(sides[j % sides.size].d) }
      walls, caps = RBA::Edges.new(sides), RBA::Edges.new(sides.each_index.select { |j| turn[j] < 0 && turn[j + 1] < 0 }.map { |j| sides[j] })
      sides.each_index.select { |k| turn[k] > 0 }.each do |k|
        p, (a, s), (b, t) = sides[k].p1, *[k - 1, k].map { |j| [sides[j], sides[j].d * (reach.div(sides[j].length) + 1)] }
        deep = ->(u, w) { ((body & span[p - w, w * 2, u]).edges - whole).each.flat_map { |e| e.contains?(p) ? [e.p1 - p, e.p2 - p] : [] }.find { |x| x.sprod_sign(w) > 0 } }
        [[s, -t, b], [-t, s, a]].each do |u, v, first|
          cap = (body & span[p - u, u * 2, -v]).interacting(RBA::Edges.new([first]))
          cut = ((piece = cap.edges) - whole).each.to_a
          next unless cut.size == 1 && (piece & openings).is_empty? && (n = deep[u, RBA::Vector.new(-u.y, u.x) * u.vprod_sign(v)])
          next unless connects_exits[body - cap]
          gaps, side = (back = span[p, (c = cut[0].p1 == p ? cut[0].d : -cut[0].d), n]) - body, ->(q) { (RBA::Edges.new([RBA::Edge.new(q, q + n)]) & body) - whole }
          unless gaps.sized(-1).is_empty?
            wide, down = [c, n].map { |d| d * (reach.div(d.length) + 1) }
            # Follow the gap past the backing cut even if a leg exits sideways.
            rim = RBA::Edges.new([RBA::Edge.new(p + down, p + down + c)])
            next if (span[p, c, down] - body).interacting(rim + openings).each.any? do |gap|
              head = gap.each_point_hull.min_by { |x| (x - p).sprod(n) }
              roof = (body & span[head - wide, wide * 2, -down]).merged(true, 0).overlapping(cap)
              next false unless (roof.edges & openings).is_empty?
              legs = (body - roof).merged(true, 0)
              next false if connects_exits[legs] || !(legs.not_interacting(RBA::Region.new(gap)).edges & openings).is_empty?
              # Each leg of a turn carries one exit. A fork below the roof carries several.
              next false if legs.each.any? { |leg| exit_count[RBA::Edges.new(leg) & openings] > 1 }
              # A cap that projects farther than its own cut width is a separate spur.
              normal = RBA::Vector.new(-c.y, c.x) * c.vprod_sign(n)
              piece.each.none? { |e| (p - e.p1).sprod(normal) > c.sprod(c) }
            end
            next unless gaps.interacting(side[p] + side[p + c]).is_empty?
            rest, open_gaps = (body - back).merged(true, 0), gaps.interacting(openings)
            next unless [p, p + c].all? { |q| !openings.interacting(rest.interacting(side[q])).is_empty? }
            far, w = gaps - open_gaps, n.length.round
            unless far.sized(w - 2).each.any? { |g| g.inside?(p) || g.inside?(p + c) }
              next unless whole.members_of(piece).enclosing_check(far.edges, w + 2, false, RBA::Metrics::Projection, 1).
                with_distance(w - 1, w + 2, false).is_empty?
              # A wider sloped jog can also contain the entire opposite step in the translated cap.
              ramps = ->(edges) { edges.each.map { |e| e.d.sprod_sign(c) * e.d.vprod_sign(c) }.uniq.sort == [-1, 0, 1] }
              next if ramps[piece] && ramps[far.edges] && (far - cap.transformed(RBA::Trans.new(n))).is_empty?
            end
          end
          (found = caps.members_of(piece)).is_empty? ? pointed.data.insert(walls.members_of(piece)) : walls -= found
        end
      end
      continuing.data.insert(walls)
    end
  end
  [short, (gate.edges & shared).interacting(ends), tips - continuing + pointed.merged] }
field_contacts = field_poly.edges & active.edges"""


# Release 6.0 wide-metal spacing. The earlier deck selects wide edges with a
# Euclidean width check and measures each facing fragment alone. A narrow stub or
# branch hides the wide edge beside it, and any jog, pad or width step splits the
# parallel run. Here the wide body is the union of squares larger than the width
# limit, so it keeps whole outer edges and drops narrow legs. The run is the union
# of the projected overlaps of one polygon pair on one side of the wide polygon;
# facing edges of a single polygon are never summed.
WIDE_SPACE = """def wide_space_v60(metal, width_um, run_um, space_um, condition = 'limits')
  wide, run, space = [width_um, run_um, space_um].map { |value| (value / dbu).round }
  raise "wide_space_v60 needs positive limits: #{condition}" unless wide > 0 && run > 0 && space > 0
  found = edge_pairs
  merged = metal.data.merged
  # Opening on a doubled grid: an odd width limit stays exact and width == limit is empty.
  twice, half = RBA::ICplxTrans.new(2.0), RBA::ICplxTrans.new(0.5)
  body = wide_candidates(metal, width_um, run_um).data.transformed(twice)
  body = body.sized(-wide, -wide, 2).sized(wide, wide, 2).transformed(half) & merged
  pairs = ((body.edges & merged.edges).separation_check(merged.edges, space, false, RBA::Metrics::Projection, nil, 1, nil) unless body.is_empty?)
  return found if pairs.nil? || pairs.is_empty?
  index = RBA::Layout.new
  holder, plane = index.create_cell('wide_space'), index.insert_layer(RBA::LayerInfo.new(0, 0))
  merged.interacting(pairs.edges).each.with_index { |polygon, i| holder.shapes(plane).insert(polygon, index.properties_id({ 0 => i })) }
  owner = ->(point) {
    id = nil
    holder.shapes(plane).each_touching(RBA::Box.new(point, point)) do |shape|
      id = shape.prop_id if shape.polygon.each_edge.any? { |edge| edge.contains?(point) }
    end
    id
  }
  groups = Hash.new { |hash, key| hash[key] = [] }
  pairs.each do |pair|
    a, b = pair.first, pair.second
    dx, dy = (a.dx < 0 || (a.dx == 0 && a.dy < 0)) ? [-a.dx, -a.dy] : [a.dx, a.dy]
    next if dx == 0 && dy == 0
    step = dx.gcd(dy)
    ux, uy = dx / step, dy / step
    low, high = [a, b].map { |edge| [ux * edge.p1.x + uy * edge.p1.y, ux * edge.p2.x + uy * edge.p2.y].minmax }.transpose
    from, to = low.max, high.min
    first, second = owner[a.p1], owner[b.p1]
    next unless to > from && first && second
    side = (ux * (b.p1.y - a.p1.y) - uy * (b.p1.x - a.p1.x)) <=> 0
    # Fragments of one polygon are judged one by one; only distinct polygons sum their runs.
    lone = first == second ? groups.size : nil
    groups[[first, second, ux, uy, side, lone]] << [from, to, pair]
  end
  groups.each do |key, parts|
    reach, covered = nil, 0
    parts.sort_by { |from, to, _| [from, to] }.each do |from, to, _|
      start = reach ? [from, reach].max : from
      covered += to - start if to > start
      reach = reach ? [reach, to].max : to
    end
    parts.each { |_, _, pair| found.data.insert(pair) } if covered / Math.hypot(key[2], key[3]) > run
  end
  found
end"""
