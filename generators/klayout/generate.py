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
import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
FILES = ("layers.json", "rules.json", "stack.json")
KIT_RELEASE = (1, 0)
# Later entries would make every unfilled layout fail and will be removed
# from the rule data when the extraction model is next qualified.
SEVERITY_RELEASE = (0, 5)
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


def load_tech(directory=ROOT / "tech"):
    return {name: json.loads((Path(directory) / name).read_text()) for name in FILES}


def fingerprint(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def um(value, unit="nm"):
    """Emit a Ruby float in micrometres; integer Ruby arguments mean DBU."""
    number = Decimal(str(value)) / {"nm": Decimal(1000), "pm": Decimal(1000000)}[unit]
    text = format(number, "f")
    return text if "." in text else text + ".0"


def rule_release(rule):
    return rule.get("applies_from", "v0.5")


def rules_v05(doc):
    """The v0.5 rules used by the PCell batch fixtures."""
    return [r for r in doc["rules.json"]["rules"] if rule_release(r) == "v0.5"]


def parse_release(tag):
    if not isinstance(tag, str):
        return None
    match = re.fullmatch(r"v([0-9]+)\.([0-9]+)", tag)
    return tuple(map(int, match.groups())) if match else None


def rule_is_reached(rule):
    release = parse_release(rule_release(rule))
    return release is not None and release <= KIT_RELEASE


def rule_severity(rule):
    """Use the newest severity through SEVERITY_RELEASE, defaulting to error."""
    latest = None
    severity = "error"
    for tag, value in rule.get("severity", {}).items():
        release = parse_release(tag)
        if release is not None and release <= SEVERITY_RELEASE and (latest is None or release > latest):
            latest = release
            severity = value
    return severity


def reached_rules(doc):
    return [rule for rule in doc["rules.json"]["rules"] if rule_is_reached(rule)]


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
    for rule in doc["rules.json"]["rules"]:
        if not rule_is_reached(rule):
            deck.append(f"# DEFERRED {rule['id']}: applies_from {rule_release(rule)!r}")
    deck.append("# Implementation gaps (not checked):")
    # The sole occurrence of each omitted rule ID is in this header.
    rules = reached_rules(doc)
    for rule in rules:
        if gap_reason(rule):
            deck.append(f"# UNIMPLEMENTED {rule['id']}: {gap_reason(rule)}")
    release = 'v' + '.'.join(map(str, KIT_RELEASE))
    deck += ["# Density checks report warnings. Use metal fill to meet the limits. The rule data still lists an unused schedule for errors from v0.8.",
             '# Density D is the shared bounding box of all drawing layers; intended undrawn die margins are not checked.',
             '# Density windows stay inside D, include far edges, and span a short axis; merged Manhattan area uses exact inclusive integer limits.',
             '# Tap reach is Euclidean by own well TYPE, including separate same-type islands; inscribed approximation may over-report <=100 nm and never under-reports.',
             '# Poly resistor enclosure checks width and exit margins only, on Manhattan geometry.',
             '# Every rule that applies to this release must be implemented before a complete PASS.',
             'raise "input and report are required" unless $input && $report',
             'source($input)', f'report("zpdk45 {release} DRC", $report)', 'flat',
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
                deck += [f'{var} = polygon_layer.raw',
                         f'{var}.data.insert(r2_density_markers({name+'_with_fill' if name in fill_names else name}.data.merged, density_domain, ({um(conditions["window_nm"])} / dbu).round, ({um(conditions["step_nm"])} / dbu).round, {rule["value"]}, {str(rule["kind"]=="density_min").lower()}))']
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
        exprs = ", ".join(check_expression(rule,
            name+'_with_fill' if name in fill_names and rule['kind'] in ('width','space','wide_space','grid') else name,
            layers['database_unit_nm']['value']) for name in subjects)
        severity = rule_severity(rule)
        deck.append(f'[{exprs}].each {{ |errors| errors.output("{rule["id"]}", "{severity}: {rule["kind"]}") }}')
    for filename in FILES:
        deck.append(f"# INPUT_SHA256 {filename} {fingerprint(doc[filename])}")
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


def generate(out="build", tech=ROOT / "tech"):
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
