# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate technology and a plain-text KLayout DRC DSL deck from tech/.

Standard library only. Importing this module never imports a native tool.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET

from generators.klayout import release
from generators.klayout.thin import hvt_rules as thin_rules
from generators.pcells.hvt_rules import effective_rules
from generators.pcells.tapvia import Inputs

ROOT = Path(__file__).resolve().parents[2]
FILES = release.TECH_FILES
KIT_RELEASE = release.kit_version()
GAP_KINDS = {}
GAP_IDS = {}


def tap_kernel_spec(radius_nm, database_unit_nm, maximum_band_nm=100):
    """Conservative regular-polygon reach: cardinal axes exact, <=100 nm band.

    Flooring each absolute vertex coordinate moves it inside the true circle.
    A DBU diagonal bounds that quantization loss in addition to the sagitta.
    """
    count = 4
    while radius_nm * (1-math.cos(math.pi/count)) + (math.sqrt(2)+2)*database_unit_nm > maximum_band_nm:
        count *= 2
    bound = radius_nm*(1-math.cos(math.pi/count)) + (math.sqrt(2)+2)*database_unit_nm
    return count, bound


class _DeckInputs(Inputs):
    """Give the shared threshold reader the base data already read for the deck."""

    def __init__(self, doc):
        layers = doc["layers.json"]
        self.layers = {layer["name"]: layer for layer in layers["layers"]}
        self.derived = layers["derived"]
        self.dbu_nm = Fraction(str(layers["database_unit_nm"]["value"]))
        self.rules = doc["rules.json"]["rules"]
        self.grid = self.rule("GRID.1")


def load_tech(directory=ROOT / "tech", *, projection=None):
    projection = projection or release.Projection(directory)
    doc = dict(projection.data)
    doc["rules.json"] = dict(doc["rules.json"])
    extension = doc["hvt.json"]
    if extension["schema_version"] != 1:
        raise ValueError("Unsupported HVT rule file")
    resolve = effective_rules if projection.oxide else thin_rules.effective_rules
    resolved = resolve(_DeckInputs(doc), doc)
    base = doc["rules.json"]
    doc["base_rules"] = base["rules"]
    # The deck uses effective rows. Preserve the original rows for the
    # input fingerprints, and carry the resolved ownership into the renderer.
    base_ids = {row["id"] for row in base["rules"]}
    base["rules"] = [
        dict(row, applies_from=projection.ownership.row_release("rules", row))
        if row["id"] in base_ids else row for row in resolved.rules.values()
    ]
    # Only the effective coverage rule consumes this policy. Restoring the
    # base rule list must also restore the source snapshot for the other views.
    doc.pop("thkox.json", None)
    if projection.version != KIT_RELEASE:
        doc["kit_version"] = projection.version
    return doc


def oxide_policy(doc):
    return next((rule["io_policy"] for rule in doc["rules.json"]["rules"] if "io_policy" in rule), None)


def fingerprint(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def um(value, unit="nm"):
    """Emit a Ruby float in micrometres; integer Ruby arguments mean DBU."""
    number = Decimal(str(value)) / {"nm": Decimal(1000), "pm": Decimal(1000000)}[unit]
    text = format(number, "f")
    return text if "." in text else text + ".0"


def rule_release(rule, ownership=None):
    if "release" in rule or "applies_from" in rule:
        return rule.get("release", rule.get("applies_from"))
    return (ownership or release.checkout_ownership()).row_release("rules", rule)


def release_rules(doc):
    """The extension declares its release once for all its rows."""
    releases = {r["id"]: "v" + source["release"] for source in (doc["hvt.json"], oxide_policy(doc))
                if source for r in source["rules"]}
    return (dict(rule, applies_from=releases[rule["id"]]) if rule["id"] in releases else rule
            for rule in doc["rules.json"]["rules"])


def rules_v05(doc):
    """The v0.5 rules used by the PCell batch fixtures."""
    return [r for r in release_rules(doc) if rule_release(r) == "v0.5"]


def parse_release(tag):
    return release.version(tag) if isinstance(tag, str) and tag.startswith("v") else None


def rule_is_reached(rule, selected=None):
    return release.reached(rule_release(rule), selected or KIT_RELEASE)


def rule_severity(rule):
    """Use the newest severity, defaulting to error."""
    latest = None
    severity = "error"
    for tag, value in rule.get("severity", {}).items():
        release = parse_release(tag)
        if release is not None and (latest is None or release > latest):
            latest = release
            severity = value
    return severity


def reached_rules(doc):
    return [rule for rule in release_rules(doc) if rule_is_reached(rule, doc.get("kit_version"))]


def output_rules(doc):
    """Physical rules plus the isolation check implied by a fill purpose."""
    rules = [r for r in reached_rules(doc) if not gap_reason(r)]
    if any('fill' in l['purposes'] for l in doc['layers.json']['layers']):
        rules.append(dict(id='FILL.TOUCH', kind='fill_touch'))
    return rules


def gap_reason(rule):
    return GAP_IDS.get(rule["id"]) or GAP_KINDS.get(rule["kind"])


def union(names):
    return "(" + " | ".join(names) + ")"


# A Manhattan polygon contained in a slab no wider than both thresholds
# cannot contribute: edges along the slab have width <= the width threshold;
# transverse edges have projected length <= the run threshold. Keep every
# non-Manhattan polygon, and keep the complete original layer as spacing peer.
WIDE_CANDIDATES = """def wide_candidates(metal, width, run)
  candidates = polygon_layer
  bound = ([width, run].min / dbu).floor
  metal.data.merged.each do |polygon|
    box = polygon.bbox
    unless polygon.is_rectilinear? && [box.width, box.height].min <= bound
      candidates.data.insert(polygon)
    end
  end
  candidates
end"""


def check_expression(rule, name, database_unit_nm):
    kind, value = rule["kind"], rule["value"]
    n = um(value, rule["unit"]) if rule["unit"] in ("nm", "pm") else None
    relative = union(rule.get("relative_to", []))
    if kind == "width":
        return f"{name}.width({n})"
    if kind == "space":
        if rule['id'] == 'POLY.5':
            return f"{name}.separation({relative}, {n}, without_touching_edges)"
        if rule['id'] in ('IMPLANT.1', 'IMPLANT.2'):
            # DRC checks return edge-pair layers: concatenate with +; boolean
            # | is defined only for polygon/edge layers in KLayout's DSL.
            return f"({name}.separation({relative}, {n}) + {name}.enclosing({relative}, {n}))"
        return f"{name}.separation({relative}, {n})" if rule.get("relative_to") else f"{name}.space({n})"
    if kind in ('space_same_potential', 'space_different_potential'):
        constraint = 'props_eq' if kind == 'space_same_potential' else 'props_ne'
        return f"well.nets(well_netter).space({n}, {constraint})"
    if kind == "cut_size":
        return f"({name} - {name}.rectangles.with_bbox_width({n}).with_bbox_height({n}))"
    if kind == 'inside_any':
        # A complete cut must fit one allowed landing; coverage assembled
        # from fragments of different landing materials is insufficient.
        return name + ''.join(f'.not_inside({other})' for other in rule['relative_to'])
    if kind in ("inside", "marker_required"):
        return f"({name} - {relative})"
    if kind == "overlap_forbidden":
        return f"({name} & {relative})"
    if kind == "grid":
        return f"{name}.ongrid({n})"
    if kind == "enclosure":
        if rule['id'] == 'PRJ.POLYRES.1':
            return f"(polyres.edges.enclosing(polyres_width_edges, {n}, projection).edges + polyres_exit_errors)"
        if rule['id'] == 'POLY.4':
            # Check the active sides against the original poly, not against
            # the clipped gate (which shares the active endcap boundary).
            return f"{name}.enclosing(poly, {n})"
        # Contact enclosure applies only to contacts landing on that material.
        inner = f"{relative}.interacting({name})" if rule["id"] in ("CONTACT.4", "CONTACT.5") else relative
        return f"({inner}.sized({n}) - {name})"
    if kind == 'extension':
        # The other polygon may extend outside poly laterally. enclosing
        # checks only nested, equally oriented edges, selecting the endcaps.
        return f"{name}.enclosing({relative}, {n})"
    if kind == 'wide_space':
        c = rule['conditions']
        return (f"wide_candidates({name}, {um(c['width_gt_nm'])}, {um(c['length_gt_nm'])})"
                f".drc(width > {um(c['width_gt_nm'])}).first_edges.separation("
                f"{name}.edges, {n}, projection, projecting > {um(c['length_gt_nm'])})")
    if kind == 'antenna_ratio':
        return f"antenna_check({relative}, {name}, {float(value)}, antenna_diode)"
    if kind == 'max_distance':
        return '(((sd_active & nwell) - ntap_reach) | ((sd_active & pwell) - ptap_reach))'
    if kind == 'well_island_tap':
        return '(nwell.merged.interacting(sd_active).not_interacting(ntap) | pwell.merged.interacting(sd_active).not_interacting(ptap))'
    if kind == "enclosure_two_opposite_sides":
        # Cuts are square (cut_size); either the X or Y pair must enclose.
        if value == 0:
            return f"({relative}.sized(0.0) - {name})"
        x = f"{relative}.sized({n}, 0.0).not_inside({name}).sized(-{n}, 0.0)"
        y = f"{relative}.sized(0.0, {n}).not_inside({name}).sized(0.0, -{n})"
        return f"(({relative} - {name}) | ({x} & {y}))"
    if kind in ("density_min", "density_max"):
        return f'{kind}_{name}'
    raise ValueError(f"Unsupported rule kind: {kind}")


def threshold_expression(rule, markers):
    kind = rule["kind"]
    hvt, svt = markers["hvt"], markers["svt"]
    if kind == "whole_gate_single_marker":
        # ntap is the var_nmos gate stack (active in nwell with nimplant).
        return "*gate_identity_errors"
    n = um(rule["value"], rule["unit"])
    if kind == "width":
        return f"{hvt}.width({n})"
    if kind == "space":
        # isolated measures gaps between distinct merged polygons. The
        # interaction check includes unlike markers touching at one point.
        return f"{hvt}.isolated({n}), {hvt}.separation({svt}, {n}), {hvt}.interacting({svt})"
    if kind == "enclosure":
        return f"(hvt_gates.sized({n}) - {hvt})"
    raise ValueError(f"Unsupported threshold rule kind: {kind}")


OXIDE_RUNTIME = r"""
module Zpdk45Oxide
  # Split a vertex-free slab wherever two slanted edges change order.
  # Each wall gives its left and right ordinates and signed winding increment.
  def self.slab_cuts(walls)
    cuts = [0, 1]
    # Walls are sorted at the left boundary, breaking ties by the right.
    return cuts unless walls.each_cons(2).any? { |a, b| a[1] > b[1] }
    walls.combination(2) do |a, b|
      left, right = b[0]-a[0], b[1]-a[1]
      cuts << left.quo(left-right) if left > 0 && right < 0
    end
    cuts.uniq.sort
  end

  # Keep every strip with nonzero winding. A folded path can cover the same
  # strip twice, and an oppositely oriented hole cancels the winding there.
  def self.parts(polygon)
    if polygon.is_box?
      b = polygon.bbox
      return [] if b.area.zero?
      return [[[b.left, b.bottom], [b.right, b.bottom], [b.right, b.top], [b.left, b.top]]]
    end
    edges = polygon.each_edge.reject { |e| e.x1 == e.x2 }
    xs = edges.flat_map { |e| [e.x1, e.x2] }.uniq.sort
    ordinate = lambda { |e, x| e.y1 + (x-e.x1).quo(e.x2-e.x1)*(e.y2-e.y1) }
    xs.each_cons(2).flat_map do |left, right|
      walls = edges.filter_map do |e|
        next unless [e.x1, e.x2].min <= left && right <= [e.x1, e.x2].max
        [ordinate.call(e, left), ordinate.call(e, right), e.x2 <=> e.x1]
      end.sort
      slab_cuts(walls).each_cons(2).flat_map do |start, stop|
        x1, x2 = left + start*(right-left), left + stop*(right-left)
        ordered = walls.map do |y, z, direction|
          [y+start*(z-y), y+stop*(z-y), direction]
        end.sort
        winding = 0
        ordered.each_cons(2).filter_map do |lo, hi|
          winding += lo[2]
          next if winding.zero? || (lo[0] == hi[0] && lo[1] == hi[1])
          [[x1, lo[0]], [x2, lo[1]], [x2, hi[1]], [x1, hi[0]]].uniq
        end
      end
    end
  end

  def self.side(a, b, p)
    (b[0]-a[0])*(p[1]-a[1]) - (b[1]-a[1])*(p[0]-a[0])
  end

  # Separating-axis theorem for two closed convex polygons. Strict separation
  # distinguishes a shared point/edge from positive common area.
  def self.meet?(one, other, boundary)
    [[one, other], [other, one]].all? do |p, q|
      p.each_index.all? do |i|
        q.any? do |vertex|
          s = side(p[i-1], p[i], vertex)
          boundary ? s >= 0 : s > 0
        end
      end
    end
  end

  def self.related?(parts, others, boundary=false)
    parts.any? { |p| others.any? { |q| meet?(p, q, boundary) } }
  end

  # Retain the positive-area portion on the left of an oriented line. All
  # intersections stay rational, including derived poly/active gate vertices.
  def self.clip(polygon, a, b)
    result = []
    polygon.each_index do |i|
      p, q = polygon[i-1], polygon[i]
      u, v = side(a, b, p), side(a, b, q)
      if u*v < 0
        t = u.quo(u-v)
        result << [p[0]+t*(q[0]-p[0]), p[1]+t*(q[1]-p[1])]
      end
      result << q if v >= 0
    end
    return [] if result.size < 3 || result.all? { |p| side(result[0], result[1], p) == 0 }
    result
  end

  def self.intersection(p, q)
    q.each_index do |i|
      p = clip(p, q[i-1], q[i])
      break if p.empty?
    end
    p
  end

  # Subtract each cover trapezoid in turn. At each clip, the rejected half
  # lies outside this cover; only the retained half needs its remaining edges.
  def self.covered?(parts, covers)
    parts.all? do |p|
      remaining = [p]
      covers.each do |q|
        remaining = remaining.flat_map do |piece|
          next [piece] unless meet?(piece, q, false)
          outside = []
          q.each_index do |i|
            rejected = clip(piece, q[i], q[i-1])
            outside << rejected unless rejected.empty?
            piece = clip(piece, q[i-1], q[i])
            break if piece.empty?
          end
          outside
        end
        break if remaining.empty?
      end
      remaining.empty?
    end
  end

  def self.near_edge?(point, a, b, limit2)
    x, y = point[0]-a[0], point[1]-a[1]
    dx, dy = b[0]-a[0], b[1]-a[1]
    projected, length2 = x*dx+y*dy, dx*dx+dy*dy
    return x*x+y*y < limit2 if projected <= 0
    return (x-dx)**2+(y-dy)**2 < limit2 if projected >= length2
    (x*dy-y*dx)**2 < limit2*length2
  end

  def self.short_gap?(p, q, limit)
    return true if meet?(p, q, true)
    [[p, q], [q, p]].any? do |vertices, face|
      vertices.any? do |v|
        face.each_index.any? { |i| near_edge?(v, face[i-1], face[i], limit*limit) }
      end
    end
  end

  class Drawing
    attr_reader :box
    def initialize(polygon, oxide_marker)
      # Remove redundant vertices, retaining spikes and every original edge
      # locus. A repeated closing point does not change a rectangle's shape.
      @polygon = polygon
      unless polygon.is_box?
        @polygon = polygon.dup
        @polygon.compress(false)
      end
      @box = @polygon.bbox
      # A path can trace a zero-width seam inside its rectangular fill.
      # Keep it as one drawn marker and measure spacing from the whole box.
      if oxide_marker && !@polygon.is_box? && @box.area > 0
        rectangle = RBA::Polygon.new(@box)
        box_parts = Zpdk45Oxide.parts(rectangle)
        if Zpdk45Oxide.covered?(box_parts, parts)
          @polygon, @parts = rectangle, box_parts
        end
      end
    end
    def rectangle?
      @polygon.is_box?
    end
    def bounds
      [@box.left, @box.bottom, @box.right, @box.top]
    end
    def parts
      @parts ||= Zpdk45Oxide.parts(@polygon)
    end
    def report(region)
      region.insert(@polygon)
    end
  end

  def self.report_parts(region, parts, box)
    display = RBA::Region.new
    parts.each do |part|
      p = RBA::Polygon.new(part.map { |x, y| RBA::Point.new(x.round, y.round) })
      display.insert(p) if p.area2 > 0
    end
    display.is_empty? ? region.insert(box) : region.insert(display.merged)
  end

  # Only bounding boxes go through the native spatial index. Coincident GDS
  # records have distinct ordinals, and a touching box is always a candidate.
  class Mask
    attr_reader :drawings
    def initialize
      @boxes, @drawings, @islands = RBA::Shapes.new, [], {}
    end
    def add(drawing)
      @boxes.insert(drawing.box).set_property(1, @drawings.length)
      @drawings << drawing
    end
    def self.flat(layer, oxide_marker)
      mask = new
      layer.data.each do |p|
        drawing = Drawing.new(p, oxide_marker)
        # Oppositely wound lobes may have equal area. Only discard the
        # contour if its nonzero-winding decomposition really is empty.
        mask.add(drawing) unless p.area2 == 0 && drawing.parts.empty?
      end
      mask
    end
    def near(box)
      @boxes.each_touching(box).map { |s| @drawings.fetch(s.property(1)) }
    end
    def island(seed)
      return @islands[seed] if @islands.key?(seed)
      found = [seed]
      @islands[seed] = found
      found.each do |p|
        near(p.box).each do |q|
          next if @islands.key?(q) || !Zpdk45Oxide.related?(p.parts, q.parts, true)
          @islands[q] = found
          found << q
        end
      end
      found
    end
  end

  class Gate
    attr_reader :parts, :island, :box
    def initialize(parts, island)
      @parts, @island = parts, island
      xs, ys = parts.flatten(1).transpose
      # Outward rounding is for the broad-phase index only.
      @box = RBA::Box.new(xs.min.floor, ys.min.floor, xs.max.ceil, ys.max.ceil)
    end
    def margin(marker)
      l, b, r, t = marker.bounds
      @parts.flatten(1).map { |x, y| [x-l, r-x, y-b, t-y].min }.min
    end
    def report(region)
      Zpdk45Oxide.report_parts(region, @parts, @box)
    end
  end

  class Layout
    attr_reader :local_errors, :local_hvt, :remote_active
    def initialize(masks, seed_boxes, refused)
      @refused = RBA::Shapes.new
      refused.each { |polygon| @refused.insert(polygon.bbox) }
      @masks = masks
      @oxide = @masks.fetch(:oxide)
      @gate_cache, @marker_gates, @selected = {}.compare_by_identity, {}, []
      @local_errors, @local_hvt, @remote_active = Array.new(3) { RBA::Region.new }
      active = @masks.fetch(:active)
      local = {}
      local_gates = []
      seed_boxes.each do |box|
        active.near(box).each do |drawing|
          next if local.key?(drawing)
          island = active.island(drawing)
          island.each { |member| local[member] = true }
          local_gates.concat(gates_on(island))
        end
      end
      active.drawings.each { |d| d.report(@remote_active) unless local.key?(d) }
      @oxide.drawings.each do |marker|
        next if refused?(marker)
        gates = gates_at(marker.box).select { |g| Zpdk45Oxide.related?(g.parts, marker.parts) }
        @marker_gates[marker] = gates
        marker.report(@local_errors) if gates.empty?
      end
      local_gates.each { |gate| classify(gate) }
    end

    def gates_on(island)
      @gate_cache[island] ||= begin
        # Form the exact connected components of (drawn poly AND drawn active).
        # Group fragments only after intersection; a concave drawing can cross
        # one diffusion in two disjoint places.
        parts = []
        island.each do |active|
          @masks[:poly].near(active.box).each do |poly|
            active.parts.product(poly.parts) do |a, b|
              clipped = Zpdk45Oxide.intersection(a, b)
              parts << clipped unless clipped.empty?
            end
          end
        end
        gates = []
        until parts.empty?
          component = [parts.pop]
          component.each do |p|
            neighbors, parts = parts.partition { |q| Zpdk45Oxide.meet?(p, q, true) }
            component.concat(neighbors)
          end
          gates << Gate.new(component, island)
        end
        gates
      end
    end

    def gates_at(box)
      active = @masks[:active]
      active.near(box).flat_map { |a| gates_on(active.island(a)) }.uniq
    end

    def owner(gate, well, opposite, implant, wrong)
      active = gate.island
      active.each do |a|
        [opposite, wrong].each do |layer|
          return if @masks[layer].near(a.box).any? { |p| Zpdk45Oxide.related?(a.parts, p.parts) }
        end
        return unless Zpdk45Oxide.covered?(a.parts, @masks[implant].near(a.box).flat_map(&:parts))
      end
      wells = @masks[well]
      seed = wells.near(gate.box).find { |w| Zpdk45Oxide.related?(gate.parts, w.parts) }
      return unless seed
      island = wells.island(seed)
      covers = island.flat_map(&:parts)
      return unless active.all? { |a| Zpdk45Oxide.covered?(a.parts, covers) }
      dedicated = island.all? do |w|
        gates_at(w.box).none? { |g| g != gate && Zpdk45Oxide.related?(g.parts, w.parts) }
      end
      covers if dedicated
    end

    def refused?(drawing)
      @refused.each_touching(drawing.box).any?
    end

    def classify(gate)
      return if refused?(gate)
      oxide, svt, hvt = [:oxide, :svt, :hvt].map do |layer|
        @masks[layer].near(gate.box).select { |p| Zpdk45Oxide.related?(gate.parts, p.parts) }
      end
      if oxide.empty?
        return if hvt.empty? && Zpdk45Oxide.covered?(gate.parts, svt.flat_map(&:parts))
        if svt.empty? && Zpdk45Oxide.covered?(gate.parts, hvt.flat_map(&:parts))
          gate.report(@local_hvt)
          return
        end
      elsif oxide.size == 1 && svt.empty? && hvt.empty?
        marker = oxide.first
        if marker.rectangle? && @marker_gates[marker] == [gate] &&
            gate.margin(marker) >= 0 && gates_on(gate.island).size == 1
          well_parts = owner(gate, :pwell, :nwell, :nimplant, :pimplant) ||
                       owner(gate, :nwell, :pwell, :pimplant, :nimplant)
          if well_parts
            @selected << [marker, gate, well_parts]
            return
          end
        end
      end
      gate.report(@local_errors)
    end

    def errors(kind, limit=nil, peers=nil)
      result = RBA::Region.new
      if kind == :axis_aligned_rectangle
        @oxide.drawings.each { |m| m.report(result) unless refused?(m) || m.rectangle? }
        return result
      end
      @selected.each do |m, g, well_parts|
        failed = case kind
        when :width
          l, b, r, t = m.bounds
          [r-l, t-b].min < limit
        when :enclosure
          g.margin(m) < limit
        when :own_well_containment
          !Zpdk45Oxide.covered?(m.parts, well_parts)
        when :foreign_active_contact
          # Correct polarity on the entire owning island excludes any tap
          # there. Every tap elsewhere is a subset of a foreign active island.
          @masks[:active].near(m.box).any? do |a|
            !g.island.include?(a) && Zpdk45Oxide.related?(m.parts, a.parts, true)
          end
        when :space
          peers.any? do |layer|
            @masks[layer].near(m.box.enlarged(limit)).any? do |peer|
              peer != m && peer.parts.any? { |p| Zpdk45Oxide.short_gap?(m.parts.first, p, limit) }
            end
          end
        else
          raise "Unknown oxide rule kind"
        end
        m.report(result) if failed
      end
      result
    end
  end
end
"""


IO_DRAWING_FORMS = r"""
require "zlib"
# Inspect original GDS records. Importers may discard STRANS flags, round the
# pitch of an AREF, or polygonize a PATH before a layout iterator sees it.
class Zpdk45DrawingForms
  Ref = Struct.new(:name, :origin, :pitches, :counts, :flags, :mag, :angle, :issues)
  Cell = Struct.new(:shapes, :refs)
  Drawing = Struct.new(:layer, :box, :issues, :outline, :imported_outline, :absolute_path, :marker)
  attr_reader :reasons, :region

  def initialize(layer_map, dbu, space, mag, rotation)
    @layers, @dbu, @space, @mag, @rotation = layer_map, dbu, space, mag, rotation
    @cells, @reasons, @region = {}, [], RBA::Region.new
    @region.enable_properties
    @has_unsupported_form = false
    @import_changes_placement = false
  end

  # GDS real8 has a sign bit, an excess-64 base-16 exponent and a 56-bit fraction.
  def real(bytes)
    bits = bytes.unpack1("Q>")
    sign = bits[63] == 0 ? 1 : -1
    sign * (bits % (1 << 56)) * 16r**(((bits >> 56) & 127)-64-14)
  end

  # Read bounded chunks. A GDS record may straddle any number of gzip
  # members. Consume each trailer (including CRC) and return lookahead bytes
  # to the file before opening the next member.
  def chunks(file)
    gzip = file.read(2) == "\x1f\x8b".b
    file.rewind
    until file.eof?
      input = gzip ? Zlib::GzipReader.new(file) : file
      while (chunk = input.read(65536))
        yield chunk
      end
      if gzip
        lookahead = input.unused.to_s.bytesize
        input.finish
        file.seek(-lookahead, IO::SEEK_CUR)
      end
    end
  end

  def records(file)
    first = true
    ended = false
    tail = "".b
    chunks(file) do |chunk|
      if ended
        return false unless chunk.count("^\0") == 0
        next
      end
      buffer = tail.empty? ? chunk : tail + chunk
      pos = 0
      while buffer.bytesize - pos >= 4
        length, kind, type = buffer.byteslice(pos, 4).unpack("nCC")
        return false if length < 4 || length.odd?
        return false if first && [length, kind, type] != [6, 0, 2]
        break if buffer.bytesize - pos < length
        first = false
        bytes = buffer.byteslice(pos, length)
        pos += length
        yield kind, bytes, bytes.byteslice(4..-1)
        if kind == 0x04
          return false unless length == 4 && type == 0
          ended = true
          break
        end
      end
      tail = buffer.byteslice(pos..-1)
      return false if ended && tail.count("^\0") != 0
    end
    ended
  end

  def read(file, top)
    cell = element = ref_bytes = nil
    # Import only the hierarchy to locate native array members. Attach the
    # original reference index as an instance property. KLayout carries it
    # to each subarray when it splits a fractional AREF.
    @hierarchy = "".b
    complete = File.open(file, "rb") do |raw|
      records(raw) do |record, bytes, data|
        @hierarchy << bytes if record <= 0x07
        case record
        when 0x03  # UNITS, metres per database unit
          return false unless data.bytesize == 16
          unit = real(data.byteslice(8, 8))
          target = @dbu.to_s.to_r / 1_000_000
          exponent = (data.getbyte(8) & 127)-64
          quantum = 16r**(exponent-14)
          @different_unit = [target, target.to_f.to_r].none? { |u| (unit-u).abs <= quantum/2 }
          @ratio = @different_unit ? unit / target : 1
        when 0x04  # ENDLIB
          return false unless element.nil? && cell.nil?
        when 0x06  # STRNAME
          cell = @cells[data.delete_suffix("\0")] = Cell.new([], [])
        when 0x07  # ENDSTR
          return false if element
          cell = nil
        when 0x08..0x0c, 0x14, 0x15, 0x2d  # shapes and references
          return false unless cell && element.nil?
          element = {kind: record}
          ref_bytes = bytes if [0x0a, 0x0b].include?(record)
        when 0x11  # ENDEL
          return false unless cell && element
          if ref_bytes
            id = cell.refs.size.to_s
            id << "\0" if id.bytesize.odd?
            @hierarchy << ref_bytes << [6, 0x2b, 2, 1].pack("nCCn")  # PROPATTR 1
            @hierarchy << [id.bytesize+4, 0x2c, 6].pack("nCC") << id << bytes  # PROPVALUE, ENDEL
            ref_bytes = nil
          end
          return false unless store(cell, element)
          element = nil
        else
          next unless element
          ref_bytes << bytes if ref_bytes && ![0x2b, 0x2c].include?(record)
          if record == 0x10 && element.key?(record)
            element[record] << data  # continued XY record
          else
            element[record] = data
          end
        end
      end
    end
    complete && !@ratio.nil? && references_defined?(top)
  rescue Zlib::Error, IOError, SystemCallError
    false
  end

  # KLayout creates placeholders for missing SNAME targets. Check the
  # original STRNAME inventory even if every placement uses supported forms.
  def references_defined?(top)
    pending, seen = [top], {}
    until pending.empty?
      name = pending.pop
      next if seen[name]
      cell = @cells[name]
      return false unless cell
      seen[name] = true
      cell.refs.each { |ref| pending << ref.name }
    end
    true
  end

  def store(cell, e)
    kind = e[:kind]
    if [0x0a, 0x0b].include?(kind)
      cell.refs << reference(e)
      return true
    end
    # DATATYPE, TEXTTYPE, NODETYPE and BOXTYPE all identify the purpose.
    purpose = e[0x0e] || e[0x16] || e[0x2a] || e[0x2e]
    layer = @layers[[e.fetch(0x0d).unpack1("n"), purpose.unpack1("n")]]
    return true unless layer
    points = e.fetch(0x10).unpack("l>*").each_slice(2).to_a
    # KLayout closes an open BOUNDARY on import. Check the original endpoints
    # after the reader has joined any continued XY records.
    return false if kind == 0x08 && layer == :oxide && points.first != points.last
    xs, ys = points.transpose
    box = RBA::Box.new(xs.min, ys.min, xs.max, ys.max)
    issues = []
    outline = imported_outline = absolute_path = nil
    region_shape = [0x08, 0x09, 0x2d].include?(kind)
    unless region_shape
      issues << (kind == 0x0c ? "text on a drawing layer" : "node on a drawing layer")
    end
    if kind == 0x09
      signed_width = e[0x0f]&.unpack1("l>") || 0
      width = signed_width.abs
      cap = e[0x21]&.unpack1("n") || 0
      half = width.quo(2)
      ends = [0x30, 0x31].map { |r| cap == 4 ? (e[r]&.unpack1("l>") || 0) : ([1, 2].include?(cap) ? half : 0) }
      # GDS import truncates the half-width end extension for an odd width.
      path = RBA::Path.new(points.map { |x, y| RBA::Point.new(x, y) }, width, *ends.map(&:to_i), cap == 1)
      imported = path.polygon
      imported_outline = imported.each_point_hull.map { |p| Complex(p.x, p.y) }
      reason = plain_path_error(points, width, ends)
      issues << "this path form cannot be used around IO devices (#{reason})" if reason
      ideal = path_outline(points, half, ends) if [0, 2, 4].include?(cap)
      if ideal && exact_polygon?(ideal, imported)
        box = imported.bbox
        outline = ideal
      else
        issues << "path without an exact database-grid polygon" unless reason || signed_width < 0
        # These vertices locate a refusal only. Include the unrounded sides,
        # bends and caps, and the integer outline produced by import.
        outline = unrounded_outline(points, width, ends, cap)
        outline.concat(imported_outline)
        box = RBA::DBox.new
        outline.each { |p| box += RBA::DPoint.new(p.real, p.imag) }
      end
      if signed_width < 0
        issues << "absolute path width"
        absolute_path = [points, width, cap, ends]
      end
    else
      # An oblique placement can rotate an empty corner of the local box
      # into the IO well. Bound the placed vertices of the drawing itself.
      outline = points.map { |x, y| Complex(x, y) }
    end
    @has_unsupported_form ||= !issues.empty?
    marker = layer == :oxide && region_shape
    cell.shapes << Drawing.new(layer, box, issues, outline, imported_outline || outline, absolute_path, marker)
    true
  end

  def plain_path_error(points, width, ends)
    return "negative end extension" if ends.any?(&:negative?)
    return "repeated point" if points.length < 2 || points.uniq.length != points.length
    segments = points.each_cons(2).map { |a, b| Complex(b[0]-a[0], b[1]-a[1]) }
    return "segment shorter than the path width" if segments.any? { |v| v.abs2 < width*width }
    return "turn back on the previous segment" if segments.each_cons(2).any? { |u, v| (u.conjugate*v).real < 0 }
    nil
  end

  def unrounded_outline(points, width, ends, cap)
    axis = points.map { |x, y| RBA::DPoint.new(x, y) }
    RBA::DPath.new(axis, width, *ends, cap == 1).polygon.each_point_hull.map { |p| Complex(p.x, p.y) }
  end

  # Construct the ideal parallel sides and intersect consecutive offset lines
  # exactly, including both caps in the frame in which the path was drawn.
  def path_outline(points, half, ends)
    points = points.chunk_while { |a, b| a == b }.map(&:first)
    return if points.empty? || half.zero?
    if points.size == 1
      return unless ends == [half, half]
      center = Complex(*points.first)
      return [-1-1i, -1+1i, 1+1i, 1-1i].map { |corner| center + half*corner }
    end
    directions = points.each_cons(2).map do |a, b|
      v = Complex(b[0]-a[0], b[1]-a[1])
      length = Integer.sqrt(v.abs2)
      return unless length*length == v.abs2
      v.quo(length)
    end
    axis = points.map { |x, y| Complex(x, y) }
    cross = lambda { |a, b| (a.conjugate*b).imag }
    sides = [-1, 1].map do |sign|
      offset = sign * 1i * half
      corners = [axis.first + directions.first*(offset-ends.first)]
      directions.each_cons(2).with_index(1) do |(u, v), i|
        turn = cross.call(u, v)
        if turn.zero?
          return unless u == v
          next
        end
        corners << axis[i] + offset*u + u*cross.call(offset*(v-u), v).quo(turn)
      end
      corners << axis.last + directions.last*(offset+ends.last)
    end
    sides.first + sides.last.reverse
  end

  def exact_polygon?(outline, imported)
    return false unless outline.all? { |p| p.real.denominator == 1 && p.imag.denominator == 1 }
    expected = RBA::Polygon.new(outline.map { |p| RBA::Point.new(p.real, p.imag) })
    return true if expected == imported
    # A width-equal bend may duplicate or retrace an inner corner. Compare
    # the two nonzero-winding fills exactly when their vertex lists differ.
    ideal_parts = Zpdk45Oxide.parts(expected)
    imported_parts = Zpdk45Oxide.parts(imported)
    Zpdk45Oxide.covered?(ideal_parts, imported_parts) && Zpdk45Oxide.covered?(imported_parts, ideal_parts)
  end

  def reference(e)
    points = e.fetch(0x10).unpack("l>*").each_slice(2).map { |x, y| Complex(x, y) }
    origin = points.first
    counts = e[0x13] ? e[0x13].unpack("n2") : [1, 1]
    pitches = counts.each_with_index.map { |count, i| (points.fetch(i+1, origin)-origin).quo(count) }
    fractional = pitches.any? { |p| p.real.denominator != 1 || p.imag.denominator != 1 }
    flags = e[0x1a]&.unpack1("n") || 0
    mag = e[0x1b] ? real(e[0x1b]) : 1
    angle = e[0x1c] ? real(e[0x1c]) : 0
    issues = []
    issues << "absolute magnification flag" if flags & 4 != 0
    issues << "absolute rotation flag" if flags & 2 != 0
    issues << "magnification other than #{@mag}" unless mag == @mag
    issues << "rotation outside quarter turns" unless angle % @rotation == 0
    issues << "fractional array pitch" if fractional
    @has_unsupported_form ||= !issues.empty?
    @import_changes_placement ||= !issues.empty?
    Ref.new(e.fetch(0x12).delete_suffix("\0"), origin, pitches, counts, flags, mag, angle, issues)
  end

  # These bounds locate form refusals. The exact classifier measures devices
  # only after the form check passes.
  def drawing_box(drawing, transform, mag, angle, native)
    vertices = drawing.outline if angle % 90 != 0
    if drawing.absolute_path && !native && mag != @ratio
      # Negative GDS widths stay in file units even in a scaled child.
      points, width, cap, ends = drawing.absolute_path
      local_width = (width * @ratio).quo(mag)
      caps = [1, 2].include?(cap) ? [local_width/2, local_width/2] : ends
      vertices = unrounded_outline(points, local_width, caps, cap)
    end
    b = drawing.box
    vertices ||= [b.left, b.right].product([b.bottom, b.top]).map { |x, y| Complex(x, y) }
    corners = vertices.map(&transform)
    if native
      # Flatten the actual integer vertices with the importer's rounding in
      # file DBU. Rounding an enclosing box or an ideal path can invent reach.
      drawing.imported_outline.each do |p|
        placed = native * RBA::Point.new(p.real, p.imag)
        corners << @ratio * Complex(placed.x, placed.y)
      end
    end
    xs, ys = corners.map { |p| [p.real, p.imag] }.transpose
    Bounds.new(xs.min.to_r, ys.min.to_r, xs.max.to_r, ys.max.to_r)
  end

  # Search on the integer DBU grid, then compare the original extents. A
  # slanted side can clear the well by less than one DBU in both images. Keep
  # rational placement coordinates intact until constructing the report box.
  Bounds = Struct.new(:left, :bottom, :right, :top) do
    def index_box
      box = RBA::Box.new(left.floor, bottom.floor, right.ceil, top.ceil)
      box.area.zero? ? box.enlarged(1) : box
    end
    def enlarged(d)
      self.class.new(left-d, bottom-d, right+d, top+d)
    end
    def touches?(b)
      left <= b.right && b.left <= right && bottom <= b.top && b.bottom <= top
    end
  end

  class BoundsIndex
    def initialize
      @boxes, @entries = RBA::Shapes.new, []
    end
    def add(bounds, value)
      @boxes.insert(bounds.index_box).set_property(1, @entries.size)
      @entries << [bounds, value]
    end
    def touching(bounds)
      @boxes.each_touching(bounds.index_box).filter_map do |entry|
        box, value = @entries.fetch(entry.property(1))
        value if box.touches?(bounds)
      end
    end
  end

  def walk(name, origin, mag, angle, mirror, inherited, native=nil)
    cell = @cells.fetch(name)
    turn = angle % 90 == 0 ? 1i**((angle/90).to_i % 4) : Complex.polar(1, (angle % 360).to_f*Math::PI/180)
    transform = lambda { |p| origin + mag*turn*(mirror ? p.conjugate : p) }
    cell.shapes.each do |drawing|
      box = drawing_box(drawing, transform, mag, angle, native)
      layer = drawing.layer
      @markers << box if drawing.marker
      @neighbors[layer].add(box, box) if @neighbors.key?(layer)
      (inherited + drawing.issues).each do |reason|
        @faults.add(box, reason)
      end
    end
    if native
      @imported.cell(name).each_inst do |instance|
        ref = cell.refs.fetch(Integer(instance.property(1)))
        instance.cell_inst.each_cplx_trans do |member|
          t = native * member
          displacement = @ratio * Complex(t.disp.x, t.disp.y)
          walk(ref.name, displacement, @ratio*t.mag.to_r, t.angle.to_r, t.is_mirror?,
               inherited | ref.issues, t)
        end
      end
      return
    end
    cell.refs.each do |ref|
      errors = inherited | ref.issues
      next_mag = ref.flags & 4 != 0 ? @ratio*ref.mag : mag*ref.mag
      next_angle = ref.flags & 2 != 0 ? ref.angle : angle + (mirror ? -ref.angle : ref.angle)
      a, b = ref.pitches
      ref.counts[0].times do |i|
        ref.counts[1].times do |j|
          offset = ref.origin + i*a + j*b
          walk(ref.name, transform.call(offset), next_mag, next_angle, mirror ^ (ref.flags & 0x8000 != 0),
               errors)
        end
      end
    end
  end

  def check(top)
    return unless @has_unsupported_form || @different_unit
    @markers, @faults = [], BoundsIndex.new
    @neighbors = [:active, :pwell, :nwell].to_h { |layer| [layer, BoundsIndex.new] }
    walk(top, 0, @ratio, 0, false, [])
    # A discarded flag can move a remote shape into the imported well or an
    # actual neighbor out of it. Neither image may certify an IO measurement.
    if @import_changes_placement
      @imported = RBA::Layout.new
      @imported.read_bytes(@hierarchy)
      walk(top, 0, @ratio, 0, false, [], RBA::ICplxTrans.new)
    end
    @markers.uniq.each do |marker|
      boxes = [marker.enlarged(@space)]
      @neighbors.each_value do |shapes|
        # Follow touching parts of the same well or diffusion, including
        # hierarchy seams. Keep the two well polarities separate.
        island = shapes.touching(marker).uniq
        seen = island.to_h { |b| [b, true] }
        island.each do |b|
          shapes.touching(b).each do |neighbor|
            next if seen[neighbor]
            seen[neighbor] = true
            island << neighbor
          end
        end
        boxes.concat(island)
      end
      issues = boxes.flat_map { |b| @faults.touching(b) }.uniq
      issues << "different layout database unit" if @different_unit
      record(marker.index_box, issues) unless issues.empty?
    end
  end

  def record(box, issues)
    polygon = RBA::PolygonWithProperties.new(RBA::Polygon.new(box), { "drawing form" => issues.sort.join(", ") })
    @region.insert(polygon)
    @reasons |= issues
  end

  def unverifiable(cell, oxide_index)
    shapes = cell.begin_shapes_rec(oxide_index)
    shapes.shape_flags = RBA::Shapes::SRegions
    scale = RBA::ICplxTrans.new(cell.layout.dbu / @dbu)
    until shapes.at_end?
      box = (scale * shapes.itrans) * shapes.shape.bbox
      record(box.area == 0 ? box.enlarged(1) : box, ["unverifiable input stream"])
      shapes.next
    end
  end
end
"""


def oxide_classification(oxide, svt, hvt, layers, policy):
    # Outside an IO or slanted-mask neighborhood all relevant gate boundaries
    # are Manhattan. Keep the native whole-gate path for those parts of a chip.
    names = dict(oxide=oxide, svt=svt, hvt=hvt)
    names.update((name, name) for name in ("poly", "active", "pwell", "nwell", "pimplant", "nimplant"))
    drawings = {row["name"]: (row["gds_layer"], row["purposes"]["drawing"]) for row in layers["layers"]}
    forms = next(rule["drawing_forms"] for rule in policy["rules"] if rule["kind"] == "supported_drawing")
    keys = {name: key for key, name in names.items()}
    stream_layers = ", ".join(f"[{drawings[name][0]}, {drawings[name][1]}] => :{keys[name]}"
                              for name in forms["layers"])
    space_nm = next(r["value"] for r in policy["rules"] if r["kind"] == "space")
    spacing = Fraction(str(space_nm)) / Fraction(str(layers["database_unit_nm"]["value"]))
    return [
        *OXIDE_RUNTIME.splitlines(),
        *IO_DRAWING_FORMS.splitlines(),
        f"io_forms = Zpdk45DrawingForms.new({{{stream_layers}}}, dbu, {int(spacing)}, "
        f"{forms['magnification']}, {forms['rotation_step_degrees']})",
        "io_form_errors = polygon_layer.raw",
        "io_form_errors.data.enable_properties",
        f"oxide_index = source.layout.find_layer({drawings[oxide][0]}, {drawings[oxide][1]})",
        "io_layout = nil",
        "oxide_shapes = source.cell_obj.begin_shapes_rec(oxide_index) if oxide_index",
        "oxide_shapes.shape_flags = RBA::Shapes::SRegions if oxide_shapes",
        "if oxide_shapes && !oxide_shapes.at_end?",
        "  if io_forms.read($input, source.cell_obj.name)",
        "    io_forms.check(source.cell_obj.name)",
        "  else",
        "    io_forms.unverifiable(source.cell_obj, oxide_index)",
        "  end",
        "  io_forms.region.each { |p| io_form_errors.data.insert(p) }",
        f"  io_boxes = {oxide}.data.each.map(&:bbox)",
        f"  [poly, active, {svt}, {hvt}].each do |layer|",
        "    layer.data.each { |p| io_boxes << p.bbox unless p.is_rectilinear? }",
        "  end",
        "  io_identity_errors = polygon_layer",
        "  local_hvt = polygon_layer",
        f"  io_layers = {{oxide: {oxide}, svt: {svt}, hvt: {hvt}, poly: poly, active: active,",
        "               pwell: pwell, nwell: nwell, pimplant: pimplant, nimplant: nimplant}",
        "  masks = io_layers.to_h { |name, layer| [name, Zpdk45Oxide::Mask.flat(layer, name == :oxide)] }",
        "  io_layout = Zpdk45Oxide::Layout.new(masks, io_boxes, io_forms.region)",
        "  io_identity_errors.data.insert(io_layout.local_errors)",
        "  local_hvt.data.insert(io_layout.local_hvt)",
        "  remote_active = polygon_layer",
        "  remote_active.data.insert(io_layout.remote_active)",
        "  remote_gates = (poly & remote_active).merged",
        f"  svt_gates = remote_gates.inside({svt}).not_overlapping({hvt}.dup.raw)",
        f"  remote_hvt = remote_gates.inside({hvt}).not_overlapping({svt}.dup.raw)",
        "  hvt_gates = remote_hvt | local_hvt",
        "  gate_identity_errors = [remote_gates - (svt_gates | remote_hvt), io_identity_errors,",
        "                          hvt_gates.overlapping(ntap)]",
        "else",
        "  # Preserve the native thin-oxide classifier and its merged error geometry.",
        f"  svt_gates = gate.merged.inside({svt}).not_overlapping({hvt})",
        f"  hvt_gates = gate.merged.inside({hvt}).not_overlapping({svt})",
        f"  gate_identity_errors = [(gate - (svt_gates | hvt_gates)) | hvt_gates.overlapping(ntap) | gate.overlapping({oxide})]",
        "end",
        "io_check = lambda do |*args|",
        "  errors = polygon_layer",
        "  errors.data.insert(io_layout.errors(*args)) if io_layout",
        "  errors",
        "end",
    ]


def oxide_expression(rule, names, dbu_nm):
    if rule["kind"] == "supported_drawing":
        return "io_form_errors"
    args = [":" + rule["kind"]]
    if rule["unit"] is not None:
        limit = Fraction(str(rule["value"])) / Fraction(str(dbu_nm))
        if limit.denominator != 1:
            raise ValueError("Oxide dimension is not representable in database units")
        # Keep the physical dimension visible in the executable check. Ruby's
        # rational literals give the exact integer quotient validated above.
        args.append(f'({um(rule["value"])}r / {um(dbu_nm)}r).numerator')
    if rule["kind"] == "space":
        args.append("[" + ", ".join(":" + names[p] for p in rule["relative_to"]) + "]")
    return "io_check.call(" + ", ".join(args) + ")"


def xml_text(root):
    ET.indent(root, space="  ")
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<!-- zpdk45 project code (Apache-2.0), run by KLayout.\n'
            'KLayout is a separate GPL program used by the PDK, not distributed with it. -->\n'
            + ET.tostring(root, encoding="unicode") + "\n")


def render(doc):
    layers = doc["layers.json"]
    tech = ET.Element("technology")
    for key, value in (("name", "zpdk45"), ("description", "Predictive zpdk45 (not manufacturable)"),
                       ("dbu", um(layers["database_unit_nm"]["value"])),
                       ("layer-properties_file", "zpdk45.lyp"), ("add-other-layers", "false")):
        ET.SubElement(tech, key).text = value
    options = ET.SubElement(tech, "reader-options")
    common = ET.SubElement(options, "common")
    entries = []
    props = ET.Element("layer-properties")
    for layer in layers["layers"]:
        for purpose, datatype in layer["purposes"].items():
            name, number = f"{layer['name']}_{purpose}", layer["gds_layer"]
            entries.append(f"{number}/{datatype} : {name} ({number}/{datatype})")
            item = ET.SubElement(props, "properties")
            for key, value in (("name", f"{layer['name']}.{purpose}"), ("source", f"{number}/{datatype}@1"),
                               ("visible", "true"), ("valid", "true")):
                ET.SubElement(item, key).text = value
    # Technology's XML stores the internal layer_map(...) value, distinct
    # from LayerMap's public mapping-file/newline representation. Pinned
    # dbStreamLayers.cc serializes quoted expressions separated by semicolons.
    quoted = ["'" + entry.replace('\\', '\\\\').replace("'", "\\'") + "'" for entry in entries]
    ET.SubElement(common, "layer-map").text = "layer_map(" + ";".join(quoted) + ")"
    ET.SubElement(common, "create-other-layers").text = "false"
    deck = ['# zpdk45 project code (Apache-2.0), run by KLayout.',
            '# KLayout is a separate GPL program used by the PDK, not distributed with it.',
            "# Generated from tech/; predictive only. No third-party deck text.",
            "# Missing rules (not checked):"]
    for item in doc["rules.json"]["missing"]:
        deck.append(f"# MISSING {item['id']}: {item['provenance']['reason']}")
    deck.append("# Rules for other releases (not checked):")
    for rule in release_rules(doc):
        if not rule_is_reached(rule, doc.get("kit_version")):
            deck.append(f"# DEFERRED {rule['id']}: applies_from {rule_release(rule)!r}")
    deck.append("# Implementation gaps (not checked):")
    # The sole occurrence of each omitted rule ID is in this header.
    rules = reached_rules(doc)
    for rule in rules:
        if gap_reason(rule):
            deck.append(f"# UNIMPLEMENTED {rule['id']}: {gap_reason(rule)}")
    release = 'v' + '.'.join(map(str, doc.get('kit_version', KIT_RELEASE)))
    deck += ["# Density checks report warnings in every release. Use metal fill to meet the limits.",
             '# Density D is the shared bounding box of all drawing layers; intended undrawn die margins are not checked.',
             '# Density windows stay inside D, include far edges, and span a short axis; merged Manhattan area uses exact inclusive integer limits.',
             '# Tap reach is Euclidean by own well TYPE, including separate same-type islands; inscribed approximation may over-report <=100 nm and never under-reports.',
             '# Poly resistor enclosure checks width and exit margins only, on Manhattan geometry.',
             '# Every rule that applies to this release must be implemented before a complete PASS.',
             'raise "input and report are required" unless $input && $report',
             'begin', '  $selected_layout ? source($selected_layout) : source($input)',
             'rescue RuntimeError => error',
             '  $stderr.puts "ZPDK45_UNREADABLE_STREAM" if error.message.include?("in Layout::read")',
             '  raise', 'end', f'report("zpdk45 {release} DRC", $report)', 'flat',
             'dbu(' + um(layers["database_unit_nm"]["value"]) + ')']
    for layer in layers["layers"]:
        deck.append(f"{layer['name']} = input({layer['gds_layer']}, {layer['purposes']['drawing']})")
    fill_names = []
    for layer in layers['layers']:
        if 'fill' not in layer['purposes']:
            continue
        name = layer['name']
        fill_names.append(name)
        deck += [f"{name}_fill = input({layer['gds_layer']}, {layer['purposes']['fill']})",
                 f"{name}_with_fill = {name}_fill.data.is_empty? ? {name} : ({name} | {name}_fill)"]
    if fill_names:
        deck += ['# Resolve FILL.TOUCH first: the union merges touching fill into drawn metal,',
                 '# so a narrow touching sliver may have no separate width marker.']
        touches = ', '.join(f'{name}_fill.interacting({name})' for name in fill_names)
        deck.append(f'[{touches}].each {{ |errors| errors.output("FILL.TOUCH", "error: fill touches drawn metal") }}')
    known = {l["name"] for l in layers["layers"]}
    for derived in layers["derived"]:
        tokens = derived["expression"].split()
        if not set(tokens[::2]) <= known or not set(tokens[1::2]) <= {"AND", "OR", "NOT"}:
            raise ValueError("Invalid derived layer expression")
        # Explicit left association preserves the tech expression order.
        expr = tokens[0]
        for op, arg in zip(tokens[1::2], tokens[2::2]):
            expr = f"({expr} { {'AND':'&', 'OR':'|', 'NOT':'-'}[op]} {arg})"
        deck.append(f"{derived['name']} = {expr}")
        known.add(derived["name"])
    threshold_ids = {rule["id"] for rule in doc["hvt.json"]["rules"]}
    markers = doc["hvt.json"]["markers"]
    svt, hvt = markers["svt"], markers["hvt"]
    policy = oxide_policy(doc)
    oxide_ids = set()
    if policy:
        oxide = policy["marker"]
        oxide_ids = {rule["id"] for rule in policy["rules"]}
        deck += oxide_classification(oxide, svt, hvt, layers, policy)
    else:
        deck += [f"svt_gates = gate.merged.inside({svt}).not_overlapping({hvt})",
                 f"hvt_gates = gate.merged.inside({hvt}).not_overlapping({svt})",
                 "gate_identity_errors = [(gate - (svt_gates | hvt_gates)) | hvt_gates.overlapping(ntap)]"]
    # The exemption expression is specified in the antenna rule notes. This
    # project-authored recognition uses drawn inputs, not third-party code.
    deck.append('antenna_diode = (nimplant & active) - nwell')
    deck += [
        *WIDE_CANDIDATES.splitlines(),
        'def r2_axis_windows(a, b, width, step)',
        '  return [] if b <= a',
        '  return [[a, b]] if b - a < width',
        '  starts = []',
        '  position = a',
        '  while position + width <= b',
        '    starts << [position, position + width]',
        '    position += step',
        '  end',
        '  starts << [b - width, b] if starts[-1][1] != b',
        '  starts',
        'end',
        'def r2_density_markers(metal, domain, width, step, limit, minimum)',
        '  errors = RBA::Region.new',
        '  errors.merged_semantics = false',
        '  return errors if domain.empty?',
        '  r2_axis_windows(domain.left, domain.right, width, step).each do |x1, x2|',
        '    r2_axis_windows(domain.bottom, domain.top, width, step).each do |y1, y2|',
        '      window = RBA::Box.new(x1, y1, x2, y2)',
        '      covered = (metal & RBA::Region.new(window)).area',
        '      window_area = (x2 - x1) * (y2 - y1)',
        '      violates = minimum ? covered * 100 < limit * window_area : covered * 100 > limit * window_area',
        '      errors.insert(window) if violates',
        '    end',
        '  end',
        '  errors',
        'end',
        'density_domain = ' + union([layer['name'] for layer in layers['layers']]) + '.data.bbox',
    ]
    # Keep well-potential extraction separate from staged antenna extraction.
    deck += ['well_netter = netter', 'well_netter.connect(well, ntap)',
             'well_netter.connect(well, ptap)', 'well_netter.connect(ntap, contact)',
             'well_netter.connect(ptap, contact)', 'well_netter.connect(contact, metal1)']
    stack_rows = doc['stack.json']['rows']
    for index in range(3, len(stack_rows), 2):
        below, dielectric, above = stack_rows[index-1], stack_rows[index], stack_rows[index+1]
        deck += [f"well_netter.connect({below['layer']}, {dielectric['via_layer']})",
                 f"well_netter.connect({dielectric['via_layer']}, {above['layer']})"]
    for rule in rules:
        if gap_reason(rule):
            continue
        if not set(rule["layers"] + rule.get("relative_to", [])) <= known:
            raise ValueError("Unknown layer in rule")
        meta = {k: rule[k] for k in ("kind", "value", "unit", "conditions") if k in rule}
        if rule['kind'] == 'max_distance':
            count, bound = tap_kernel_spec(rule['value'], layers['database_unit_nm']['value'])
            deck += [
                f'# Tap Euclidean coverage: inscribed {count}-gon; axes exact; maximum non-axis over-report band <= {math.ceil(bound*1e6)/1e6:.6f} nm, never a false pass outside the radius.',
                f'tap_radius = ({um(rule["value"])} / dbu).round',
                '# Two DBU inward guard on the non-axis kernel; exact axis sweeps preserve the <= radius boundary.',
                'tap_inner_radius = [tap_radius - 2, 0].max',
                f'tap_points = (0...{count}).map do |i|',
                f'  if i % {count//4} == 0',
                f'    [[tap_inner_radius, 0], [0, tap_inner_radius], [-tap_inner_radius, 0], [0, -tap_inner_radius]][i / {count//4}]',
                '  else',
                f'    angle = 2.0 * Math::PI * i / {count}',
                '    x, y = Math.cos(angle), Math.sin(angle)',
                '    [(x.abs * tap_inner_radius).floor * (x < 0 ? -1 : 1), (y.abs * tap_inner_radius).floor * (y < 0 ? -1 : 1)]',
                '  end',
                'end',
                'tap_kernel = RBA::Polygon.new(tap_points.map { |x, y| RBA::Point.new(x, y) })',
                'ntap_reach = polygon_layer',
                'ntap_reach.data.insert(ntap.data.minkowski_sum(tap_kernel).merged)',
                'ntap_reach.data.insert(ntap.data.minkowski_sum(RBA::Edge.new(-tap_radius, 0, tap_radius, 0)))',
                'ntap_reach.data.insert(ntap.data.minkowski_sum(RBA::Edge.new(0, -tap_radius, 0, tap_radius)))',
                'ntap_reach.merge',
                'ptap_reach = polygon_layer',
                'ptap_reach.data.insert(ptap.data.minkowski_sum(tap_kernel).merged)',
                'ptap_reach.data.insert(ptap.data.minkowski_sum(RBA::Edge.new(-tap_radius, 0, tap_radius, 0)))',
                'ptap_reach.data.insert(ptap.data.minkowski_sum(RBA::Edge.new(0, -tap_radius, 0, tap_radius)))',
                'ptap_reach.merge',
            ]
        if rule['id'] == 'PRJ.POLYRES.1':
            deck += [
                'polyres_body = poly & polyres',
                'polyres_body.edges.data.each { |edge| raise "Poly resistor body geometry must be Manhattan" unless edge.x1 == edge.x2 || edge.y1 == edge.y2 }',
                'polyres_width_edges = polyres_body.edges & poly.edges',
                'polyres_exit_edges = polyres_body.edges - poly.edges',
                'polyres_boundary_edges = []',
                'polyres.edges.data.each { |edge| polyres_boundary_edges << edge }',
                'polyres_exit_errors = edge_layer',
                f'polyres_margin = ({um(rule["value"])} / dbu).round',
                'polyres_exit_edges.data.each do |edge|',
                '  if edge.y1 == edge.y2',
                '    low, high = [edge.x1, edge.x2].minmax',
                '    covered = polyres_boundary_edges.any? { |b| b.y1 == edge.y1 && b.y2 == edge.y2 && [b.x1, b.x2].min <= low - polyres_margin && [b.x1, b.x2].max >= high + polyres_margin }',
                '  elsif edge.x1 == edge.x2',
                '    low, high = [edge.y1, edge.y2].minmax',
                '    covered = polyres_boundary_edges.any? { |b| b.x1 == edge.x1 && b.x2 == edge.x2 && [b.y1, b.y2].min <= low - polyres_margin && [b.y1, b.y2].max >= high + polyres_margin }',
                '  else',
                '    raise "Poly resistor exit geometry must be Manhattan"',
                '  end',
                '  polyres_exit_errors.data.insert(edge) unless covered',
                'end',
            ]
        if rule['kind'] in ('density_min', 'density_max'):
            conditions = rule['conditions']
            for name in rule['layers']:
                var = rule['kind']+'_'+name
                density_layer = name+'_with_fill' if name in fill_names else name
                deck += [f'{var} = polygon_layer.raw',
                         f'{var}.data.insert(r2_density_markers({density_layer}.data.merged, density_domain, '
                         f'({um(conditions["window_nm"])} / dbu).round, ({um(conditions["step_nm"])} / dbu).round, '
                         f'{rule["value"]}, {str(rule["kind"]=="density_min").lower()}))']
        if rule['kind'] == 'antenna_ratio':
            # Incremental fabrication-stage connectivity, per metal; never
            # connect a higher metal before checking a lower one.
            deck += ['clear_connections', 'connect(gate, poly)', 'connect(antenna_diode, contact)']
            rows = doc['stack.json']['rows']
            target_metal = rule['layers'][0]
            for index in range(1, len(rows), 2):
                below, dielectric, above = rows[index-1], rows[index], rows[index+1]
                deck.append(f"connect({below['layer']}, {dielectric['via_layer']})")
                deck.append(f"connect({dielectric['via_layer']}, {above['layer']})")
                if above['layer'] == target_metal:
                    break
        deck.append("# CHECK " + json.dumps(meta, sort_keys=True))
        # Different result types cannot be unioned (e.g. polygons/edge pairs),
        # but one array iteration emits exactly one category declaration.
        subjects = ['well'] if rule['kind'] in ('space_same_potential', 'space_different_potential') else rule['layers']
        if rule["id"] in threshold_ids:
            exprs = threshold_expression(rule, markers)
        elif rule["id"] in oxide_ids:
            exprs = oxide_expression(rule, {oxide: "oxide", svt: "svt", hvt: "hvt"},
                                     layers["database_unit_nm"]["value"])
        else:
            exprs = ", ".join(check_expression(rule,
                name+'_with_fill' if name in fill_names and rule['kind'] in ('width','space','wide_space','grid') else name,
                layers['database_unit_nm']['value']) for name in subjects)
        severity = rule_severity(rule)
        # Emit rule text literally inside the Ruby double-quoted string.
        message = json.dumps(f'{severity}: {rule.get("message", rule["kind"])}',
                             ensure_ascii=False).replace("#", r"\#")
        if rule["kind"] == "supported_drawing":
            message += ' + (io_forms.reasons.empty? ? "" : ": " + io_forms.reasons.sort.join(", "))'
        deck.append(f'[{exprs}].each {{ |errors| errors.output("{rule["id"]}", {message}) }}')
    for filename in FILES:
        if filename == "thkox.json" and not policy:
            continue
        source_data = policy if filename == "thkox.json" else doc[filename]
        if filename == "rules.json":
            source_data = dict(source_data, rules=doc["base_rules"])
        deck.append(f"# INPUT_SHA256 {filename} {fingerprint(source_data)}")
    return {"tech/zpdk45.lyt": xml_text(tech), "tech/zpdk45.lyp": xml_text(props),
            "drc/zpdk45.drc": "\n".join(deck) + "\n"}


def audit(outputs, doc):
    """Check complete deterministic artifacts, including executable numeric text.

    Mutated data cannot validate an older artifact, and edited artifacts cannot
    validate against unchanged tech. This is not a native DSL execution claim.
    """
    expected = render(doc)
    if outputs != expected:
        raise ValueError("Generated technology/deck differs from supplied tech data")
    deck = outputs["drc/zpdk45.drc"]
    for rule in doc["rules.json"]["rules"]:
        if len(re.findall(r'(?<![A-Za-z0-9_.])' + re.escape(rule["id"]) + r'(?![A-Za-z0-9_.])', deck)) != 1:
            raise ValueError(f"Rule ID occurrence is not unique: {rule['id']}")


def generate(out="build", tech=ROOT / "tech", *, doc=None):
    if doc is None:
        doc = load_tech(tech)
    outputs = render(doc)
    audit(outputs, doc)
    target = Path(out) / "libs.tech/klayout"
    for name, text in outputs.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="build")
    parser.add_argument("--tech", type=Path, default=ROOT / "tech")
    args = parser.parse_args()
    print(generate(args.out, args.tech))
