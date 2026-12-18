# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate exact drawn-device and connectivity LVS; no native imports."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from errno import ENOENT
import hashlib
from fractions import Fraction
import json
import re

from generators.klayout import release
from generators.klayout.netlist_ref import reference_base

ROOT = Path(__file__).resolve().parents[2]
VERSION = '1'
GAPS = ('Bent/serpentine resistor extraction NOT_TESTED', 'MOM native extraction NOT_TESTED',
        'Unlabelled internal reference nets require --mixed-netlist',
        'Hierarchical extraction NOT_SUPPORTED', 'Schematic import NOT_SUPPORTED')


def project_passive_contract(contract, selected):
    name = contract.get('name')
    if selected >= (6, 0) or name not in ('res_poly', 'cap_mom', 'dio_np', 'dio_pn'):
        return contract
    projected = dict(contract, description=f'Geometry-only {name}; no electrical value or model.')
    if name.startswith('dio_'):
        prefix, marker, _ = contract['range_policy'].partition('Diode ID marker remains MISSING')
        projected['range_policy'] = prefix + marker + '; no LVS, electrical junction value or model is assigned.'
    return projected


def load_tech(directory=ROOT / 'tech', *, selected=None):
    from generators.klayout.generate import load_tech as load_effective_tech

    directory = Path(directory)
    devices = directory.parent/'devices'
    marker = directory/'kit.json'
    installed_kit = ((directory.parent/'libs.tech').is_dir()
                     or (marker.is_file() and 'components' not in release.read(marker)))
    for path in (devices, devices/'hvt') if installed_kit else ():
        if not path.is_dir():
            raise FileNotFoundError(ENOENT, 'Missing installed kit directory', str(path))
    # Legacy partial inputs overlay the source contracts and rules.
    base_overlay = (devices.is_dir() and directory != ROOT/'tech'
                    and not (devices/'hvt').exists() and not (directory/'hvt.json').exists())
    projection_dir = ROOT/'tech' if base_overlay else directory
    try:
        selection = release.Projection(projection_dir, selected,
                                       overlay=directory if base_overlay else None)
    except FileNotFoundError as error:
        policy = projection_dir/'thkox.json'
        if installed_kit and error.args == (f'Missing thick-oxide policy: {policy}',):
            raise FileNotFoundError(ENOENT, 'Missing installed kit policy', str(policy)) from error
        raise
    if base_overlay:
        tech = {name: data for name, data in selection.data.items() if name != 'thkox.json'}
    else:
        tech = load_effective_tech(directory, projection=selection)
        tech['rules.json']['rules'] = tech.pop('base_rules')
    devices = devices if devices.is_dir() else ROOT/'devices'
    # The pinned fit reader sees the full source technology or the installed projection.
    reader, _ = release.mos_reader(not installed_kit or selection.oxide)
    try:
        resolved = reader.load_contracts(ROOT if base_overlay else devices.parent)
    except ValueError as error:
        if not installed_kit or str(error) != 'Expected one HVT variant of each core MOS':
            raise
        # Name the absent HVT or base contract when exactly one standard path is missing.
        standard = ('nfet_core.json', 'pfet_core.json', 'hvt/nfet_hvt.json', 'hvt/pfet_hvt.json')
        missing = [devices/name for name in standard if not (devices/name).exists()]
        if len(missing) == 1:
            raise FileNotFoundError(ENOENT, 'Missing installed device', str(missing[0])) from error
        raise
    paths = {p.name: p for p in devices.glob('*.json')}
    required = selection.ownership.installed_non_mos_devices
    if installed_kit and required is not None:
        if missing := sorted({name + '.json' for name in required} - paths.keys()):
            raise FileNotFoundError(ENOENT, 'Missing installed device', str(devices/missing[0]))
    elif installed_kit or base_overlay:
        for source in (ROOT/'devices').glob('*.json'):
            if source.name in paths:
                continue
            declaration = json.loads(source.read_bytes())
            if not selection.includes('devices/' + source.name, declaration):
                continue
            if installed_kit and not declaration.get('spice_model'):
                raise FileNotFoundError(ENOENT, 'Missing installed device', str(devices/source.name))
            if base_overlay:
                paths[source.name] = source
    core, diodes, passives = {}, {}, {}
    for filename, path in sorted(paths.items()):
        contract = json.loads(path.read_bytes())
        if not selection.includes('devices/' + filename, contract):
            continue
        contract = contract if installed_kit else project_passive_contract(contract, selection.version)
        name = contract['name']
        if contract.get('spice_model'):
            core[name] = contract
        elif name.startswith('dio_'):
            diodes[name] = contract
        elif name not in ('tap', 'via_stack', 'guard_ring'):
            passives[name] = contract

    variants = {}
    for name in (name for name, contract in resolved.items() if contract['threshold'] == 'hvt'):
        contract = resolved[name]
        relative = f'devices/hvt/{name}.json'
        path = (ROOT if base_overlay else devices.parent) / relative
        if selection.includes(relative, json.loads(path.read_bytes())):
            variants[name] = {key: contract[key] for key in
                              ('well', 'implant', 'threshold', 'spice_model', 'spice_wrapper')}
    if selection.includes('devices/thkox'):
        io_dir = ROOT/'devices' if base_overlay and not (devices/'thkox').is_dir() else devices
        owners = selection.ownership if io_dir == devices else release.checkout_ownership()
        tech['io_body_modes'] = owners.body_modes(selection.version)
        tech['io_devices'] = io_contracts(io_dir, owners, selection.version)
    return tech | {'devices': core, 'variants': variants, **passives, 'diodes': diodes,
                   'kit_version': selection.version}


def io_contracts(devices, owners, selected):
    result = {}
    for path in sorted((devices/'thkox').glob('*.json')):
        contract = release.read(path)
        relative = 'devices/thkox/'+path.name
        if owners.includes(relative, selected, contract):
            name = release.device_name(relative, contract)
            if name is not None:
                result[name] = contract
    return result


def fingerprint(doc):
    doc = {key: value for key, value in doc.items() if key != 'kit_version'}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def specification(doc):
    """Validate adjacency without inferring a missing cut or body material."""
    entries = doc['layers.json']['layers']
    layers = {v['name']: v for v in entries}
    if len(layers) != len(entries):
        raise ValueError('Duplicate physical layer name')
    for name, item in layers.items():
        if not re.fullmatch('[a-z][a-z0-9_]*', name):
            raise ValueError('Invalid physical layer identifier: ' + name)
        if type(item['gds_layer']) is not int or type(item['purposes'].get('drawing')) is not int:
            raise ValueError('Missing GDS drawing layer/purpose: ' + name)
    rows = doc['stack.json']['rows']
    if len(rows) < 3 or len(rows) % 2 != 1:
        raise ValueError('stack.rows must alternate conductor and cut dielectric')
    conductors, cuts, edges = [], [], []
    for i, row in enumerate(rows):
        key = 'layer' if i % 2 == 0 else 'via_layer'
        if row['type'] != ('conductor' if i % 2 == 0 else 'dielectric') or not row.get(key):
            raise ValueError('Missing ' + key + ' for stack row ' + row['name'])
        name = row[key]
        if name not in layers:
            raise ValueError('Missing physical layer: ' + name)
        (conductors if i % 2 == 0 else cuts).append(name)
        if i % 2:
            if 'layer' not in rows[i+1]:
                raise ValueError('Missing conductor after ' + name)
            edges.extend(((rows[i-1]['layer'], name), (name, rows[i+1]['layer'])))
    if len(set(conductors + cuts)) != len(conductors + cuts):
        raise ValueError('Repeated conductor/cut in stack')
    derived = {v['name']: v['expression'] for v in doc['layers.json']['derived']}
    if len(derived) != len(doc['layers.json']['derived']):
        raise ValueError('Duplicate derived layer name')
    def operands(name, operator):
        if name not in derived:
            raise ValueError('Missing derived layer: ' + name)
        tokens = derived[name].split()
        if (not tokens or len(tokens) % 2 != 1 or any(x != operator for x in tokens[1::2])
                or len(set(tokens[::2])) != len(tokens[::2]) or not set(tokens[::2]) <= layers.keys()):
            raise ValueError('Unsupported derived expression: ' + name)
        return tokens[::2]
    wells, implants = set(operands('well', 'OR')), set(operands('implant', 'OR'))
    taps = {}
    for name in ('ntap', 'ptap'):
        parts = operands(name, 'AND')
        body, implant = set(parts) & wells, set(parts) & implants
        if len(parts) != 3 or len(body) != 1 or len(implant) != 1:
            raise ValueError('Expected one body and implant in ' + name)
        active = set(parts) - body - implant
        if len(active) != 1:
            raise ValueError('Missing active material in ' + name)
        taps[name] = (parts, next(iter(body)), next(iter(active)))
    active_names = {v[2] for v in taps.values()}
    if len(active_names) != 1 or len({v[1] for v in taps.values()}) != 2:
        raise ValueError('Tap expressions need common active and distinct bodies')
    # The bottom dielectric is the contact relation, shared with the active landing.
    edges.append((next(iter(active_names)), cuts[0]))
    return layers, conductors, cuts, edges, taps



def generic_text_guard(doc, *, inductor=False):
    """Preflight geometry only; never let a generic text bridge physical nets."""
    layers, conductors, cuts, edges, taps = specification(doc)
    needed = set(conductors + cuts)
    needed.update(part for parts, _, _ in taps.values() for part in parts)
    labelled = sorted(set(conductors) | {v[2] for v in taps.values()})
    connected = {name for pair in edges for name in pair} | set(taps) | {v[1] for v in taps.values()}
    if 'text' not in layers:
        raise ValueError('Missing text label layer')
    text = layers['text']
    out = ['# Generic labels may touch several conductors only on ONE physical net.',
           '# Detached flat extraction covers every hierarchy instance without label edges.',
           ('def zpdk45_guard_generic_text(input, cuts)' if inductor else 'def zpdk45_guard_generic_text(input)'),
           '  guard_layout = RBA::Layout.new',
           '  guard = nil',
           '  guard_collections = []',
           '  guard_iterators = []',
           '  begin',
           '    guard_layout.read(input)',
           '    guard_tops = guard_layout.top_cells',
           '    raise "Expected exactly one layout top cell" unless guard_tops.size == 1',
           '    guard_top = guard_tops.first',
           f'    guard_text_iterator = RBA::RecursiveShapeIterator.new(guard_layout, guard_top, guard_layout.layer({text["gds_layer"]}, {text["purposes"]["drawing"]}))',
           '    guard_iterators << guard_text_iterator',
           '    guard_texts = RBA::Texts.new(guard_text_iterator)',
           '    guard_collections << guard_texts',
           '    return if guard_texts.is_empty?',
           '    guard = RBA::LayoutToNetlist.new(guard_top.name, guard_layout.dbu)']
    for name in sorted(needed):
        item = layers[name]
        out += [f'    guard_{name}_iterator = RBA::RecursiveShapeIterator.new(guard_layout, guard_top, guard_layout.layer({item["gds_layer"]}, {item["purposes"]["drawing"]}))',
                f'    guard_iterators << guard_{name}_iterator',
                f'    guard_{name} = RBA::Region.new(guard_{name}_iterator)',
                f'    guard_collections << guard_{name}',
                f'    guard.register(guard_{name}, "{name}")']
    for name, (parts, _, _) in taps.items():
        out += [f'    guard_{name}_first = guard_{parts[0]} & guard_{parts[1]}',
                f'    guard_collections << guard_{name}_first',
                f'    guard_{name} = guard_{name}_first & guard_{parts[2]}',
                f'    guard_collections << guard_{name}',
                f'    guard.register(guard_{name}, "{name}")']
    active = taps['ntap'][2]
    poly = conductors[0]
    out += [f'    guard_gate = guard_{poly} & guard_{active}',
            '    guard_collections << guard_gate',
            f'    guard_sd = guard_{active} - guard_gate',
            '    guard_collections << guard_sd',
            '    guard.register(guard_sd, "sd_active")',
            f'    guard_{active} = guard_sd']
    marker = layers.get('polyres')
    if marker:
        out += [f'      guard_polyres_iterator = RBA::RecursiveShapeIterator.new(guard_layout, guard_top, guard_layout.layer({marker["gds_layer"]}, {marker["purposes"]["drawing"]}))',
                '    guard_iterators << guard_polyres_iterator',
                '    guard_polyres = RBA::Region.new(guard_polyres_iterator)',
                '    guard_collections << guard_polyres',
                f'    guard_{poly} = guard_{poly} - guard_polyres',
                f'    guard_collections << guard_{poly}',
                f'    guard.register(guard_{poly}, "conducting_poly")']
    if inductor:
        out += ['    if cuts',
                '      guard_metal10, guard_metal9, guard_via9 = zpdk45_ind_conducting(guard,',
                '        [guard_metal10, guard_metal9, guard_via9], cuts, guard_collections)',
                '    end']
    for name in sorted(connected):
        out.append(f'    guard.connect(guard_{name}) # guard intra')
    out += [f'    guard.connect(guard_{a}, guard_{b}) # guard stack' for a, b in edges]
    for name, (_, body, _) in taps.items():
        out += [f'    guard.connect(guard_{name}, guard_{cuts[0]}) # guard body',
                f'    guard.connect(guard_{name}, guard_{body}) # guard body']
    out += ['    guard.extract_netlist',
            '    guard_texts.each do |generic_text|',
            '      singleton = RBA::Texts.new(generic_text)',
            '      begin',
            '        touched_nets = 0',
            '        guard.netlist.each_circuit do |physical_circuit|',
            '          physical_circuit.each_net do |physical_net|',
            '            touches = false',
            '            [' + ', '.join('guard_'+name for name in labelled) + '].each do |material|',
            '              net_shapes = guard.shapes_of_net(physical_net, material)',
            '              selected_texts = nil',
            '              begin',
            '                selected_texts = singleton.interacting(net_shapes)',
            '                touches ||= !selected_texts.is_empty?',
            '              ensure',
            '                selected_texts._destroy if selected_texts',
            '                net_shapes._destroy',
            '              end',
            '              break if touches',
            '            end',
            '            touched_nets += 1 if touches',
            '            raise "Ambiguous generic text label touches multiple physical nets" if touched_nets > 1',
            '          end',
            '        end',
            '      ensure',
            '        singleton._destroy',
            '      end',
            '    end',
            '  ensure',
            '    guard_collections.reverse_each { |collection| collection._destroy }',
            '    guard._destroy if guard',
            '    guard_iterators.reverse_each { |shape_iterator| shape_iterator._destroy }',
            '    guard_layout._destroy',
            '  end',
            'end']
    return '\n'.join(out) + '\n'

def fill_guard(doc):
    layers, _, cuts, edges, _ = specification(doc)
    out = ['def zpdk45_guard_fill(input)', '  layout = RBA::Layout.new',
           '  regions = []', '  begin', '    layout.read(input)',
           '    layout.top_cells.each do |top|']
    for layer in doc['layers.json']['layers']:
        if 'fill' not in layer['purposes']:
            continue
        number = layer['gds_layer']
        adjacent = [cut for cut in cuts if (layer['name'], cut) in edges or (cut, layer['name']) in edges]
        cut_inputs = [f'RBA::Region.new(top.begin_shapes_rec(layout.layer({layers[cut]["gds_layer"]}, {layers[cut]["purposes"]["drawing"]})))'
                      for cut in adjacent]
        out += [f"      drawing = RBA::Region.new(top.begin_shapes_rec(layout.layer({number}, {layer['purposes']['drawing']})))",
                '      regions << drawing',
                f"      fill = RBA::Region.new(top.begin_shapes_rec(layout.layer({number}, {layer['purposes']['fill']})))",
                '      regions << fill']
        for cut in cut_inputs:
            out += [f'      cut = {cut}', '      regions << cut',
                    '      drawing = drawing + cut', '      regions << drawing']
        out += ['      touching = fill.interacting(drawing)',
                '      regions << touching',
                '      unless touching.is_empty?',
                '        warn "ZPDK45_FILL_TOUCH"',
                f'        raise "FILL_TOUCH_{layer["name"]}"', '      end']
    out += ['    end', '  ensure', '    regions.reverse_each { |region| region._destroy }',
            '    layout._destroy', '  end', 'end']
    return '\n'.join(out)+'\n'


def render(doc):
    layers, conductors, cuts, edges, taps = specification(doc)
    needed = set(conductors + cuts)
    for parts, _, _ in taps.values():
        needed.update(parts)
    if 'text' not in layers:
        raise ValueError('Missing text label layer')
    out = ['# zpdk45 project code (Apache-2.0), run by KLayout.',
           '# KLayout is a separate GPL program used by the PDK, not distributed with it.',
           f'# zpdk45 connectivity LVS version {VERSION}', '# tech SHA-256 ' + fingerprint(doc),
           '# Predictive only; no third-party deck text.',
           '# CONNECTIVITY ONLY: this DSL product does not support MOS layouts.',
           '# NOT natively accepted: known KLayout 0.30.7 application cleanup SIGSEGV after compare; use zpdk45_lvs.rb',
           '# Pins use per-conductor label purposes; text labels apply at their drawn point.',
           '# Reference is a device-free API netlist from an explicit expected partition.',
           '# Within-net pin swaps and whole-net renames are outside connectivity detection.']
    out += ['# GAP ' + gap for gap in GAPS]
    out += [fill_guard(doc).rstrip(), generic_text_guard(doc).rstrip(),
            'raise "input, schematic and report are required" unless $input && $schematic && $report',
            'zpdk45_guard_fill($input)',
            'zpdk45_guard_generic_text($input)',
            'source($input)', 'report_lvs($report)', 'flat']
    for name in sorted(needed):
        item = layers[name]
        out.append(f"{name} = input({item['gds_layer']}, {item['purposes']['drawing']})")
    for name, (parts, _, _) in taps.items():
        out.append(name + ' = (' + ' & '.join(parts) + ')')
    out += [f'connect({a}, {b}) # stack' for a, b in edges]
    for name, (_, well, _) in taps.items():
        out += [f'connect({name}, {cuts[0]}) # body', f'connect({name}, {well}) # body']
    # Dedicated text layer labels every conducting material at the label point.
    # Layer-specific metal labels avoid cross-layer ambiguity when desired.
    item = layers['text']
    out.append(f"pin_text = labels({item['gds_layer']}, {item['purposes']['drawing']})")
    for name in sorted(set(conductors) | {v[2] for v in taps.values()}):
        out.append(f'connect({name}, pin_text) # labels')
        if 'label' in layers[name]['purposes']:
            out += [f"{name}_labels = labels({layers[name]['gds_layer']}, {layers[name]['purposes']['label']})",
                    f'connect({name}, {name}_labels) # labels']
    out += ['top_level(true)',
            '# Keep the external schematic input as expected-partition JSON.',
            '# argv-based IO.popen never executes JSON or invokes a shell.',
            'reference_python = $reference_python || "python3"',
            'reference_helper = $reference_helper || File.join(File.dirname(__FILE__), "zpdk45_reference.py")',
            'serialized_reference = IO.popen([reference_python, reference_helper, $schematic], "r") { |pipe| pipe.read }',
            'raise "Expected-partition API helper failed" unless $?.success?',
            'raise "Expected-partition API helper produced no netlist" if serialized_reference.empty?',
            'reference = RBA::Netlist.new',
            'reference.from_s(serialized_reference)',
            'schematic(reference)',
            '# Preserve one outward pin per label, including labels sharing one physical net.',
            '# No simplify/purge or virtual connections: these could erase the tested faults.',
            'netlist.each_circuit do |circuit|',
            '  circuit.each_net do |physical_net|',
            '    next if physical_net.name.empty?',
            '    physical_net.name.split(",").each do |label|',
            '      circuit.connect_pin(circuit.create_pin(label), physical_net)',
            '    end', '  end', 'end',
            'matched = compare', 'matched && flag_missing_ports',
            'puts(matched ? "ZPDK45_LVS_MATCH" : "ZPDK45_LVS_MISMATCH")']
    return '\n'.join(out) + '\n'



# Flat copies provide a spatial search over the same polygons as the input
# regions. Tags belong only to this private collection, never to the layout.
LOOKUP_RUNTIME = r'''
# The caller owns the indexes for an extractor. Scratch regions live only
# through the current polygon, including a skipped island or a refusal.
def zpdk45_each_polygon(layer)
  layer.each_merged.each_with_index do |polygon, ordinal|
    temporary = []
    begin
      yield polygon, ordinal, temporary
    ensure
      temporary.reverse_each { |shape| shape._destroy }
    end
  end
end

class Zpdk45ShapeIndex
  def initialize(owned)
    @shapes = RBA::Shapes.new
    owned << @shapes
    @tags = []
  end

  def insert(polygon, ordinal = nil)
    shape = @shapes.insert(polygon)
    shape.set_property(1, ordinal) unless ordinal.nil?
  end

  def self.material(region, owned)
    index = new(owned)
    # Merging snapped slanted edges can change a subsequent intersection
    # or difference. Keep the original layer for those Boolean operations.
    if region.each.any? { |polygon| !polygon.is_rectilinear? }
      index.use_source(region)
    else
      region.each_merged { |polygon| index.insert(polygon) }
    end
    index
  end

  def use_source(region)
    @source = region
  end

  def self.islands(region, owned)
    index = new(owned)
    region.each_merged.with_index { |polygon, id| index.insert(polygon, id) }
    index
  end

  def self.nets(owner, circuit, material, owned)
    index = new(owned)
    circuit.each_net do |net|
      shapes = owner.shapes_of_net(net, material)
      begin
        index.add_net(net, shapes)
      ensure
        shapes._destroy
      end
    end
    index
  end

  # Build each terminal material on first use. A MOS-only layout, for
  # example, needs no terminal shapes for diode taps or capacitor plates.
  def self.terminal_layers(owner, circuit, layers, owned)
    Hash.new do |cache, name|
      cache[name] = nets(owner, circuit, layers.fetch(name), owned)
    end
  end

  def add_net(net, shapes)
    ordinal = @tags.size
    shapes.each { |polygon| insert(polygon, ordinal) }
    @tags << net
  end

  def local(box, temporary)
    return @source if @source

    region = RBA::Region.new
    temporary << region
    @shapes.each_overlapping(box) { |shape| region.insert(shape.polygon) }
    region
  end

  def hits(probe, cover = false)
    # Several candidate polygons of one net are one terminal hit. Test their
    # union, including holes, just as for the original per-net region.
    candidates = {}
    begin
      @shapes.each_overlapping(probe.bbox) do |shape|
        ordinal = shape.property(1)
        (candidates[ordinal] ||= RBA::Region.new).insert(shape.polygon)
      end
      candidates.filter_map do |ordinal, material|
        part = cover ? probe - material : probe & material
        begin
          ordinal if (cover ? part.is_empty? : !part.is_empty?)
        ensure
          part._destroy
        end
      end
    ensure
      candidates.each_value { |region| region._destroy }
    end
  end

  def net(probe, token, required = false)
    ordinals = hits(probe)
    raise token if ordinals.size > 1 || (required && ordinals.empty?)
    @tags.fetch(ordinals.first) unless ordinals.empty?
  end
end
'''


SPIRAL_PARAMETERS = '  names = %w[DOUT W S N] if kind == "ind_spiral"\n'
SPIRAL_NETS = '  if kind == "ind_spiral"\n    return [kind, *parameters, *%w[A B].map { |term| net_name.call(device.net_for_terminal(term)) }]\n  end\n'
OXIDE_GATE_GUARD = '      raise "UNSUPPORTED_THKOX" if marker != "thkox" && overlaps.call(region, materials.fetch("thkox"))\n'

IO_RUNTIME = r'''
# Use individual drawn markers, even when coincident rectangles have the same union.
def zpdk45_io_markers(layer, gates, owned)
  selected = {}
  return selected unless $mixed && layer && !layer.is_empty?
  gate_index = Zpdk45ShapeIndex.islands(gates, owned)
  layer.each do |polygon|
    temporary = []
    begin
      marker = RBA::Region.new(polygon)
      touched = gate_index.local(polygon.bbox, temporary).overlapping(marker)
      raise "IO_ORPHAN_MARKER" if touched.is_empty?
      raise "IO_SHARED_MARKER" unless touched.count == 1
      key = touched.bbox.to_s
      raise "IO_DUPLICATE_MARKER" if selected.key?(key)
      selected[key] = polygon
    ensure
      temporary.reverse_each { |r| r._destroy }
    end
  end
  selected
end

def zpdk45_io_source(region, sides, d, s, b, host, spec, marker_polygon, local)
  well = local.call(host[:well], region.bbox).overlapping(region)
  active = local.call("active", well.bbox)
  gate = local.call("gate", well.bbox)
  island = active.overlapping(region)
  raise "IO_SHARED_ACTIVE" unless gate.overlapping(island).count == 1
  raise "IO_SHARED_WELL" unless gate.overlapping(well).count == 1
  raise "IO_ACTIVE_WELL" unless (island - well).is_empty?
  other_well = local.call(spec.fetch("other_well"), island.bbox)
  raise "IO_ACTIVE_WELL" unless (island & other_well).is_empty?
  raise "IO_ACTIVE_IMPLANT" unless (island - local.call(host[:implant], island.bbox)).is_empty? &&
                                   (island & local.call(host[:opposite_implant], island.bbox)).is_empty?
  marker = RBA::Region.new(marker_polygon)
  raise "IO_MARKER_OUTSIDE_WELL" unless (marker - well).is_empty?
  raise "IO_MARKER_FOREIGN_ACTIVE" unless active.merged.interacting(marker).count == 1
  taps = local.call(spec.fetch("body_tap"), well.bbox).overlapping(well)
  raise "IO_MISSING_TAP" if taps.is_empty?
  # In a joined seam a tap-only neighbour can short two public rails through
  # the well. Diagnose that physical cluster before interpreting the tap side.
  if taps.count > 1 && b && b.name.split(",").uniq.size > 1
    raise "IO_CONFLICTING_BODY_PORTS " + b.name.split(",").sort.join(",")
  end
  box = region.bbox
  horizontal = sides == [0, 1]
  low, high = horizontal ? [box.left, box.right] : [box.bottom, box.top]
  positions = taps.each.map do |tap|
    edge = tap.bbox
    a, z = horizontal ? [edge.left, edge.right] : [edge.bottom, edge.top]
    if z <= low
      :low
    elsif a >= high
      :high
    elsif a < low && z > high
      raise "IO_STRADDLING_TAP"
    else
      :over_gate
    end
  end
  raise "IO_TAPS_BOTH_SIDES" if positions.include?(:low) && positions.include?(:high)
  raise "IO_MULTIPLE_TAPS" unless positions.size == 1
  tap_island = active.overlapping(taps)
  raise "IO_PARTIAL_TAP" unless (tap_island - taps).is_empty?
  raise "IO_FOREIGN_ACTIVE" unless active.overlapping(well).count == 2
  cuts = local.call(spec.fetch("contact_layer"), taps.bbox).overlapping(taps)
  raise "IO_TAP_CONTACT" if cuts.is_empty?
  raise "IO_TAP_METAL" if cuts.overlapping(local.call(spec.fetch("landing_layer"), cuts.bbox)).is_empty?
  raise "IO_AMBIGUOUS_DIFFUSIONS" unless d && s && b && d.cluster_id != s.cluster_id
  raise "IO_AMBIGUOUS_TAP_SIDE" if positions.first == :over_gate
  drain, source = positions.first == :low ? [s, d] : [d, s]
  raise "IO_STRAP_OPPOSITE_TAP" if drain.cluster_id == b.cluster_id
  if source.cluster_id != b.cluster_id && !spec.fetch("body_modes").include?("separate")
    raise "IO_BODY_MODE_UNAVAILABLE separate"
  end
  [drain, source]
end
'''

def mos_runtime(io, *, per_instance_m=False, check_diffusion=False):
    """Render the MOS extractor for the selected device contracts."""
    ordered_terminals = r'''def zpdk45_mos_terminals(spec, nets)
  d, g, s, b = nets
  spec.key?("body_tap") ? nets : [g, b, *[d, s].sort]
end

''' if io else ''
    marker_indexes = r'''    oxide = markers["io"]
    io_markers = oxide ? zpdk45_io_markers(material_layers.fetch(oxide), gate, owned) : {}
    unless io_markers.empty?
      layers = material_layers.merge(wiring).merge("active" => raw_active, "gate" => gate)
      io_indexes = Hash.new { |cache, name| cache[name] = Zpdk45ShapeIndex.islands(layers.fetch(name), owned) }
    end
''' if io else ''
    classify_gate = r'''      io_marker = io_markers[box.to_s]
      if io_marker
        raise "UNSUPPORTED_"+oxide.upcase if [svt, hvt].any? { |m| overlaps.call(region, materials.fetch(m)) }
        raise "IO_PARTIAL_MARKER" unless io_marker.is_box? && covers.call(region, RBA::Region.new(io_marker))
        marker = oxide
      else
        marker = zpdk45_gate_marker(region, materials, svt, hvt, covers, overlaps)
      end
''' if io else r'''      marker = zpdk45_gate_marker(region, materials, svt, hvt, covers, overlaps)
'''
    check_choices = r'''        raise "OUT_OF_RANGE_#{key}" if bounds.key?("values") && !bounds["values"].include?(value)
''' if io else ''
    order_diffusions = r'''      if io_marker
        local = ->(name, area) { io_indexes[name].local(area, temporary) }
        d, s = zpdk45_io_source(region, sides, d, s, b, host, spec, io_marker, local)
      end
''' if io else ''
    parallel_key = r'''      spec = specs.fetch(group[:kind])
      nets = %w[D G S B].map { |t| zpdk45_net_name(terminals[t]) }
      key = [group[:kind], group[:w], group[:l], group[:nf], *zpdk45_mos_terminals(spec, nets)]
      key << topology.first if spec.key?("body_tap") # keep each physical IO island
''' if io else r'''      key = [group[:kind], group[:w], group[:l], group[:nf],
             zpdk45_net_name(terminals["G"]), zpdk45_net_name(terminals["B"]),
             *[zpdk45_net_name(terminals["D"]), zpdk45_net_name(terminals["S"])].sort]
'''
    spec_arg = ', specs' if io else ''
    terminals = ('*zpdk45_mos_terminals(specs.fetch(kind), nets)' if io else
                 'nets[1], nets[3], *[nets[0], nets[2]].sort')
    groups = 'groups.each do |topology, group|' if io else 'groups.values.each do |group|'
    key_nets = 'key[4,4]' if io else 'key[4..-1]'
    diffusion_index = r'''    sd_islands = Zpdk45ShapeIndex.islands(sd, owned)
''' if check_diffusion else ''
    check_polarity = r'''      adjacent = sides.map do |side|
        probe = probes[side]
        hits = sd_islands.hits(probe, true)
        raise "GATE_SD_EDGES" unless hits.size == 1
        [hits.first, sd_islands.local(probe.bbox, temporary, hits.first)]
      end
      unless spec.key?("body_tap") # IO already validates its own active and tap.
        island = islands.local(box, temporary, island_hits.first)
        local_material = ->(name, shape) { material_indexes.fetch(name).local(shape.bbox, temporary) }
        unless covers.call(island, local_material.call(host[:well], island)) &&
               other_wells.none? { |well| overlaps.call(island, local_material.call(well, island)) }
          raise "MOS_ACTIVE_WELL"
        end
        adjacent.each do |_, diffusion|
          unless covers.call(diffusion, local_material.call(host[:implant], diffusion)) &&
                 !overlaps.call(diffusion, local_material.call(host[:opposite_implant], diffusion))
            raise "MOS_SD_IMPLANT"
          end
        end
      end
''' if check_diffusion else ''
    gather = r'''      gate_id, body_id, *diffusion_ids = [g, b, d, s].map { |net| net ? net.cluster_id : -1 }
      topology = [island_hits.first, kind, gate_id, body_id, diffusion_ids.sort]
      (groups[topology] ||= []) << {
        kind: kind, w: w, l: length, sd: adjacent.map(&:first),
        terminals: {"D" => d, "G" => g, "S" => s, "B" => b}
      }
''' if check_diffusion else r'''      pair = [d,s].sort_by { |net| zpdk45_net_name(net) }
      topology = [island_hits.first, kind, zpdk45_net_name(g), zpdk45_net_name(b), pair.map { |net| zpdk45_net_name(net) }]
      if groups.key?(topology)
        previous = groups[topology]
        raise "AMBIGUOUS_GATE_DIMENSIONS" unless previous[:w] == w && previous[:l] == length
        previous[:nf] += 1
      else
        groups[topology] = {kind: kind, w: w, l: length, nf: 1, terminals: {"D" => d, "G" => g, "S" => s, "B" => b}}
      end
'''
    if check_diffusion:
        groups = 'zpdk45_mos_chains(groups) do |topology, group|' if io else 'zpdk45_mos_chains(groups) do |_, group|'
    # Each extracted island contributes one unit to the parallel count.
    check_merged_m = r'''      bounds = specs.fetch(group[:kind])[:parameters].fetch("M")
      raise "OUT_OF_RANGE_M" unless bounds[:min] <= group[:m] && group[:m] <= bounds[:max] && group[:m] % bounds[:grid] == 0
''' if not per_instance_m else ''
    return ((MOS_CHAINS if check_diffusion else '') + r'''
def zpdk45_mos_class(netlist, kind, cache, spec)
  return cache[kind] if cache.key?(kind)
  cls = RBA::DeviceClass.new
  cls.name = kind
  spec.fetch("terminals").each { |terminal| cls.add_terminal(RBA::DeviceTerminalDefinition.new(terminal)) }
  spec.fetch("terminal_equivalence").each do |original, equivalent|
    cls.equivalent_terminal_id(cls.terminal_id(original), cls.terminal_id(equivalent))
  end
  spec.fetch("class_parameters").each { |parameter| cls.add_parameter(RBA::DeviceParameterDefinition.new(parameter)) }
  # Default DeviceClass compares all parameters; no fuzzy comparer is installed.
  netlist.add(cls)
  cache[kind] = cls
end

def zpdk45_net_name(net)
  # In mixed LVS every extracted key refers to a physical cluster, including
  # when the same port text appears on opposite sides of an open. Cluster IDs
  # are unsigned. A missing terminal can never alias a user-named net.
  return (net ? net.cluster_id : -1) if $mixed
  return "UNCONNECTED" unless net
  net.name.empty? ? "UNLABELLED_#{net.cluster_id}" : net.name.split(",").sort.join(",")
end

''' + ordered_terminals + r'''def zpdk45_reference_key(device''' + spec_arg + r''', net_name = method(:zpdk45_net_name))
  kind = device.device_class.name
  names = (kind == "res_poly" || kind.start_with?("dio_")) ? %w[W L] : %w[W L NF M]
  names = %w[bottom top fingers L] if kind == "cap_mom"
''' + SPIRAL_PARAMETERS + r'''  names = %w[W L NF] if kind == "var_nmos"
  parameters = names.map do |name|
    value = device.parameter(name)
    raise "NONINTEGER_REFERENCE_PARAMETER" unless value == value.to_i
    value.to_i
  end
  if kind == "res_poly" || kind == "cap_mom"
    nets = %w[A B].map { |terminal| net_name.call(device.net_for_terminal(terminal)) }
    return [kind, *parameters, *nets.sort]
  end
''' + SPIRAL_NETS + r'''  if kind.start_with?("dio_")
    nets = %w[A K].map { |terminal| net_name.call(device.net_for_terminal(terminal)) }
    return [kind, *parameters.sort, *nets]
  end
  if kind == "var_nmos"
    return [kind, *parameters, *%w[G NW].map { |terminal| net_name.call(device.net_for_terminal(terminal)) }]
  end
  nets = %w[D G S B].map { |terminal| net_name.call(device.net_for_terminal(terminal)) }
  [kind, *parameters, ''' + terminals + r''']
end

# A match needs a one-to-one correspondence for every reference net. Apply
# it to the exact integer records, keeping the same map for every terminal.
def zpdk45_mixed_devices_match(owner, layout, ref, actual_keys''' + spec_arg + r''')
  mapping = {}
  clusters = {}
  owner.xref.each_net_pair(layout) do |pair|
    left, right = pair.first, pair.second
    next unless right
    return false unless left
    return false if right.pin_count > 0 && left.name != right.name
    cluster = left.cluster_id
    return false if mapping.key?(right.name) || clusters.key?(cluster)
    mapping[right.name] = cluster
    clusters[cluster] = true
  end
  return false unless ref.each_net.all? { |net| mapping.key?(net.name) }
  lookup = ->(net) { mapping.fetch(net.name) }
  ref.each_device.map { |device| zpdk45_reference_key(device''' + spec_arg + r''', lookup) }.sort == actual_keys
end

def zpdk45_gate_marker(region, materials, svt, hvt, covers, overlaps)
  if overlaps.call(region, materials.fetch(hvt))
    raise "UNSUPPORTED_VTH" if overlaps.call(region, materials.fetch(svt))
    raise "PARTIAL_VTH" unless covers.call(region, materials.fetch(hvt))
    return hvt
  end
  raise "MISSING_VTG" unless covers.call(region, materials.fetch(svt))
  svt
end

def zpdk45_mos_extract(owner, circuit, raw_active, gate, sd, poly, material_layers, specs, grid, wiring, wiring_edges, dbu, markers)
  specs = specs.reject { |kind, spec| kind.start_with?("dio_") || kind == "cap_mom" }
  owned = []
  wire_owner = nil
  wire_owned = []
  wire_nets = nil
  begin
''' + marker_indexes + r'''    return [] if gate.is_empty?
    terminal_layers = material_layers.merge("poly" => poly, "sd" => sd)
    net_indexes = Zpdk45ShapeIndex.terminal_layers(owner, circuit, terminal_layers, owned)
    find_net = lambda do |shape, material|
      net_indexes[material].net(shape, "AMBIGUOUS_TERMINAL_GEOMETRY")
    end
    covers = lambda do |shape, material|
      difference = shape - material
      begin
        difference.is_empty?
      ensure
        difference._destroy
      end
    end
    overlaps = lambda do |shape, material|
      intersection = shape & material
      begin
        !intersection.is_empty?
      ensure
        intersection._destroy
      end
    end
    islands = Zpdk45ShapeIndex.islands(raw_active, owned)
    sd_index = Zpdk45ShapeIndex.material(sd, owned)
''' + diffusion_index + r'''    material_indexes = material_layers.transform_values { |layer| Zpdk45ShapeIndex.material(layer, owned) }
    hosts = specs.select { |_, spec| spec.key?("class_by_marker") }
    svt, hvt = markers.fetch("svt"), markers.fetch("hvt")
    groups = {}
    zpdk45_each_polygon(gate) do |polygon, _, temporary|
      raise "NONRECTANGULAR_GATE" unless polygon.is_box?
      region = RBA::Region.new(polygon)
      temporary << region
      box = polygon.bbox
      materials = material_indexes.transform_values { |index| index.local(box, temporary) }
      # Classify wells before implants, including partial overlap of a second
      # well. Never select a diagnostic from the first device specification.
      well_names = hosts.values.map { |v| v[:well] }.uniq.sort
      covered_wells = well_names.select { |well| covers.call(region, materials.fetch(well)) }
      raise "GATE_OUTSIDE_WELL" if covered_wells.empty?
      raise "AMBIGUOUS_WELL" unless covered_wells.size == 1
      other_wells = well_names - covered_wells
      raise "AMBIGUOUS_WELL" if other_wells.any? { |well| overlaps.call(region, materials.fetch(well)) }
      well_matches = hosts.select { |kind, spec| spec[:well] == covered_wells.first }
      implant_names = well_matches.values.flat_map { |v| [v[:implant], v[:opposite_implant]] }.uniq.sort
      touched_implants = implant_names.select { |implant| overlaps.call(region, materials.fetch(implant)) }
      raise "BOTH_IMPLANTS" if touched_implants.size > 1
      matches = well_matches.select { |kind, spec| covers.call(region, materials.fetch(spec[:implant])) }
      if matches.empty?
        # Preserve the transistor host's diagnostic for a partial opposite
        # implant (including partial nimplant in nwell), even with a varactor
        # specification in that well. Full implants select the device below.
        host_opposites = well_matches.values.select { |v| v.fetch("terminals").include?("B") }.map { |v| v[:opposite_implant] }.uniq
        raise(host_opposites.any? { |implant| overlaps.call(region, materials.fetch(implant)) } ? "UNSUPPORTED_GATE_CLASS" : "MISSING_IMPLANT")
      end
      # Classify the entire gate before grouping any fingers on this island.
''' + classify_gate + r'''      matches = matches.values.filter_map do |host|
        kind = host.fetch("class_by_marker")[marker]
        [kind, host] if kind
      end
      raise "UNSUPPORTED_GATE_CLASS" unless matches.size == 1
      kind, host = matches.first
      spec = specs.fetch(kind)
''' + OXIDE_GATE_GUARD + r'''      island_hits = islands.hits(region, true)
      local_sd = sd_index.local(box.enlarged(1), temporary)
      # Four one-DBU exterior strips test complete edge adjacency exactly in
      # integer coordinates. They neither resize the gate nor round a length.
      probes = [[box.left-1, box.bottom, box.left, box.top],
                [box.right, box.bottom, box.right+1, box.top],
                [box.left, box.bottom-1, box.right, box.bottom],
                [box.left, box.top, box.right, box.top+1]].map do |coords|
        probe = RBA::Region.new(RBA::Box.new(*coords))
        temporary << probe
        probe
      end
      sides = (0...4).select { |i| covers.call(probes[i], local_sd) }
      touched = (0...4).select { |i| overlaps.call(probes[i], local_sd) }
      raise "GATE_SD_EDGES" unless touched == sides && (sides == [0,1] || sides == [2,3])
      w, length = sides == [0,1] ? [box.height, box.width] : [box.width, box.height]
      raise "OFF_GRID" unless [box.left, box.right, box.bottom, box.top, w, length].all? { |v| v % grid == 0 }
      {"W" => w, "L" => length}.each do |key, value|
        bounds = spec[:parameters].fetch(key)
        raise "OFF_GRID" unless value % bounds[:grid] == 0
        raise "OUT_OF_RANGE_#{key}" unless bounds[:min] <= value && value <= bounds[:max]
''' + check_choices + r'''      end
      raise "AMBIGUOUS_ACTIVE_ISLAND" unless island_hits.size == 1
''' + check_polarity + r'''      if kind == "var_nmos"
        # Require the PCell's explicit S/D conductor join. The n-well alone
        # must not turn an unjoined transistor-shaped island into this device.
        # This second graph omits well/body connections, but retains every
        # declared conductor/cut edge. Build it only when a varactor is found.
        unless wire_owner
          wire_owner = RBA::LayoutToNetlist.new("varactor_wiring", dbu)
          wire_layers = wiring.merge("sd" => sd, "poly" => poly).transform_values do |material|
            # Foreign deep regions belong to the main extraction store.
            # Materialize polygons into a fresh flat region for this graph.
            copy = RBA::Region.new
            material.each_merged { |polygon| copy.insert(polygon) }
            wire_owned << copy
            copy
          end
          wire_layers.each { |name, material| wire_owner.register(material, name); wire_owner.connect(material) }
          wiring_edges.each { |a,b| wire_owner.connect(wire_layers.fetch(a), wire_layers.fetch(b)) }
          wire_owner.extract_netlist
          wire_circuit = wire_owner.netlist.top_circuit
          wire_nets = Zpdk45ShapeIndex.nets(wire_owner, wire_circuit, wire_layers.fetch("sd"), wire_owned)
        end
        explicit = sides.map do |side|
          wire_nets.hits(probes[side], true)
        end
        raise "UNSUPPORTED_GATE_CLASS" unless explicit[0].size == 1 && explicit[0] == explicit[1]
      end
      d = find_net.call(probes[sides[0]], "sd")
      s = find_net.call(probes[sides[1]], "sd")
      g = find_net.call(region, "poly")
      b = find_net.call(region, host[:well])
''' + order_diffusions + r'''      if kind == "var_nmos"
        raise "VARACTOR_WELL_TERMINAL" unless d && s && b && d.cluster_id == s.cluster_id && d.cluster_id == b.cluster_id
      end
''' + gather + r'''    end
    parallel = {}
    varactors = []
    ''' + groups + r'''
      bounds = specs.fetch(group[:kind])[:parameters].fetch("NF")
      raise "OUT_OF_RANGE_NF" unless bounds[:min] <= group[:nf] && group[:nf] <= bounds[:max] && group[:nf] % bounds[:grid] == 0
      terminals = group[:terminals]
      if group[:kind] == "var_nmos"
        varactors << group
        next
      end
      # Retain the per-island record consumed by the M=1 regression oracle.
      puts "MOS_EXTRACTED\t" + [group[:kind], group[:w], group[:l], group[:nf], *%w[D G S B].map { |terminal| zpdk45_net_name(terminals[terminal]) }].join("\t")
''' + parallel_key + r'''      if parallel.key?(key)
        parallel[key][:m] += 1
      else
        parallel[key] = group.merge(m: 1)
      end
    end
    classes = {}
    parallel.values.each_with_index do |group, index|
''' + check_merged_m + r'''      device = circuit.create_device(zpdk45_mos_class(owner.netlist, group[:kind], classes, specs.fetch(group[:kind])), "MOS#{index+1}")
      {"W" => group[:w], "L" => group[:l], "NF" => group[:nf], "M" => group[:m]}.each { |key, value| device.set_parameter(key, value) }
      group[:terminals].each { |terminal, net| device.connect_terminal(terminal, net) if net }
      record = [group[:kind], group[:w], group[:l], group[:nf], group[:m], *%w[D G S B].map { |terminal| zpdk45_net_name(group[:terminals][terminal]) }]
      puts "MOS_MULT_EXTRACTED\t" + record.join("\t")
    end
    var_keys = varactors.each_with_index.map do |group, index|
      device = circuit.create_device(zpdk45_mos_class(owner.netlist, "var_nmos", classes, specs.fetch("var_nmos")), "VAR#{index+1}")
      {"W" => group[:w], "L" => group[:l], "NF" => group[:nf]}.each { |key, value| device.set_parameter(key, value) }
      {"G" => group[:terminals]["G"], "NW" => group[:terminals]["B"]}.each { |terminal, net| device.connect_terminal(terminal, net) }
      record = ["var_nmos", group[:w], group[:l], group[:nf], zpdk45_net_name(group[:terminals]["G"]), zpdk45_net_name(group[:terminals]["B"])]
      puts "VAR_EXTRACTED\t" + record.join("\t")
      record
    end
    # Authoritative keys use integer geometry, never backend floating values.
    parallel.map { |key, group| key[0,4] + [group[:m]] + ''' + key_nets + r''' } + var_keys
  ensure
    wire_owned.reverse_each { |region| region._destroy }
    wire_owner._destroy if wire_owner
    owned.reverse_each { |region| region._destroy }
  end
end
''')


MOS_CHAINS = r'''
def zpdk45_mos_chains(groups)
  groups.each do |topology, fingers|
    by_sd = Hash.new { |hash, id| hash[id] = [] }
    fingers.each_with_index { |finger, i| finger[:sd].each { |id| by_sd[id] << i } }
    seen = Array.new(fingers.size, false)
    fingers.each_with_index do |first, i|
      next if seen[i]
      stack = [i]
      seen[i] = true
      nf = 0
      until stack.empty?
        finger = fingers[stack.pop]
        raise "AMBIGUOUS_GATE_DIMENSIONS" unless finger.values_at(:w, :l) == first.values_at(:w, :l)
        nf += 1
        finger[:sd].each do |id|
          # Exhaust each diffusion's adjacency list only once.
          (by_sd.delete(id) || []).each do |neighbor|
            next if seen[neighbor]
            seen[neighbor] = true
            stack << neighbor
          end
        end
      end
      yield topology, first.merge(nf: nf)
    end
  end
end
'''


RES_RUNTIME = r'''
def zpdk45_res_extract(owner, circuit, raw_poly, marker, bodies, conducting, active, contacts, spec, grid)
  owned = []
  begin
    overlaps = lambda do |a, b|
      clip = a & b
      begin
        !clip.is_empty?
      ensure
        clip._destroy
      end
    end
    covers = lambda do |a, b|
      rest = a - b
      begin
        rest.is_empty?
      ensure
        rest._destroy
      end
    end
    return [] if marker.is_empty?
    raise "RES_BODY_ACTIVE" if overlaps.call(marker, active)
    poly_index = Zpdk45ShapeIndex.material(raw_poly, owned)
    zpdk45_each_polygon(marker) do |polygon, _, temporary|
      region = RBA::Region.new(polygon)
      temporary << region
      local_poly = poly_index.local(polygon.bbox, temporary)
      raise "RES_ORPHAN_MARKER" unless overlaps.call(region, local_poly)
      clip = region & local_poly
      temporary << clip
      pieces = clip.each_merged.to_a
      raise "RES_NONRECTANGULAR_BODY" unless pieces.size == 1 && pieces.first.is_box?
    end
    conductors = Zpdk45ShapeIndex.material(conducting, owned)
    contact_index = Zpdk45ShapeIndex.material(contacts, owned)
    net_index = Zpdk45ShapeIndex.nets(owner, circuit, conducting, owned)
    classes = {}
    actual = []
    zpdk45_each_polygon(bodies) do |polygon, index, temporary|
      raise "RES_NONRECTANGULAR_BODY" unless polygon.is_box?
      region = RBA::Region.new(polygon)
      temporary << region
      box = polygon.bbox
      raise "RES_BODY_CONTACT" if overlaps.call(region, contact_index.local(box, temporary))
      local_poly = conductors.local(box.enlarged(1), temporary)
      probes = [[box.left-1, box.bottom, box.left, box.top],
                [box.right, box.bottom, box.right+1, box.top],
                [box.left, box.bottom-1, box.right, box.bottom],
                [box.left, box.top, box.right, box.top+1]].map do |coords|
        probe = RBA::Region.new(RBA::Box.new(*coords))
        temporary << probe
        probe
      end
      sides = (0...4).select { |i| covers.call(probes[i], local_poly) }
      touched = (0...4).select { |i| overlaps.call(probes[i], local_poly) }
      raise "RES_PARTIAL_WIDTH" if sides.size == 4
      raise "RES_EXIT_EDGES" unless touched == sides && (sides == [0,1] || sides == [2,3])
      w, length = sides == [0,1] ? [box.height, box.width] : [box.width, box.height]
      raise "RES_OFF_GRID" unless [box.left, box.right, box.bottom, box.top, w, length].all? { |v| v % grid == 0 }
      {"W" => w, "L" => length}.each do |key, value|
        bounds = spec[:parameters].fetch(key)
        raise "RES_OFF_GRID" unless value % bounds[:grid] == 0
        raise "RES_OUT_OF_RANGE_#{key}" unless bounds[:min] <= value && value <= bounds[:max]
      end
      nets = sides.map do |side|
        net_index.net(probes[side], "RES_AMBIGUOUS_TERMINAL_GEOMETRY", true)
      end
      device = circuit.create_device(zpdk45_mos_class(owner.netlist, "res_poly", classes, spec), "RES#{index+1}")
      device.set_parameter("W", w)
      device.set_parameter("L", length)
      %w[A B].zip(nets).each { |terminal, net| device.connect_terminal(terminal, net) }
      names = nets.map { |net| zpdk45_net_name(net) }
      puts "RES_EXTRACTED\t" + ["res_poly", w, length, *names].join("\t")
      # Authoritative comparison values come directly from integer geometry.
      actual << ["res_poly", w, length, *names.sort]
    end
    actual
  ensure
    owned.reverse_each { |region| region._destroy }
  end
end
'''


DIO_RUNTIME = r'''
def zpdk45_dio_extract(owner, circuit, raw_active, gates, conducting, material_layers, specs, grid)
  owned = []
  begin
    overlaps = lambda do |a, b|
      clip = a & b
      begin
        !clip.is_empty?
      ensure
        clip._destroy
      end
    end
    covers = lambda do |a, b|
      rest = a - b
      begin
        rest.is_empty?
      ensure
        rest._destroy
      end
    end
    return [] if raw_active.is_empty?
    gate_index = Zpdk45ShapeIndex.material(gates, owned)
    implants = specs.values.map { |spec| spec[:implant] }.uniq
    wells = specs.values.map { |spec| spec[:well] }.uniq
    material_indexes = material_layers.slice(*(implants + wells)).transform_values do |layer|
      Zpdk45ShapeIndex.material(layer, owned)
    end
    terminal_layers = material_layers.merge("junction" => conducting)
    net_indexes = Zpdk45ShapeIndex.terminal_layers(owner, circuit, terminal_layers, owned)
    find_net = lambda do |shape, material|
      net_indexes[material].net(shape, "DIO_AMBIGUOUS_TERMINAL_GEOMETRY")
    end
    classes = {}
    actual = []
    zpdk45_each_polygon(raw_active) do |polygon, index, temporary|
      island = RBA::Region.new(polygon)
      temporary << island
      box = polygon.bbox
      gate = gate_index.local(box, temporary)
      # Exclude the entire MOS island, never recognize the subtracted S/D.
      next if overlaps.call(island, gate)
      materials = material_indexes.transform_values { |index| index.local(box, temporary) }
      hits = implants.select { |name| overlaps.call(island, materials.fetch(name)) }
      raise "DIO_MISSING_IMPLANT" if hits.empty?
      raise "DIO_BOTH_IMPLANTS" unless hits.size == 1
      raise "DIO_PARTIAL_IMPLANT" unless covers.call(island, materials.fetch(hits.first))
      touched = wells.select { |name| overlaps.call(island, materials.fetch(name)) }
      raise "DIO_OUTSIDE_WELL" if touched.empty?
      raise "DIO_AMBIGUOUS_WELL" unless touched.size == 1
      raise "DIO_OUTSIDE_WELL" unless covers.call(island, materials.fetch(touched.first))
      match = specs.select { |kind, spec| spec[:well] == touched.first && spec[:implant] == hits.first }
      next if match.empty? # same-type tap, including annular rings
      raise "DIO_AMBIGUOUS_CLASS" unless match.size == 1
      kind, spec = match.first
      raise "DIO_NONRECTANGULAR_JUNCTION" unless polygon.is_box?
      sides = [box.width, box.height]
      raise "DIO_OFF_GRID" unless [box.left,box.bottom,box.right,box.top,*sides].all? { |v| v % grid == 0 }
      valid = [sides, sides.reverse].any? do |pair|
        %w[W L].zip(pair).all? do |key, value|
          bounds = spec[:parameters].fetch(key)
          value % bounds[:grid] == 0 && bounds[:min] <= value && value <= bounds[:max]
        end
      end
      raise "DIO_OUT_OF_RANGE" unless valid
      w, length = sides.sort
      terminals = {spec.fetch("junction_terminal") => find_net.call(island, "junction"),
                   spec.fetch("well_terminal") => find_net.call(island, spec[:well])}
      device = circuit.create_device(zpdk45_mos_class(owner.netlist, kind, classes, spec), "DIO#{index+1}")
      device.set_parameter("W", w)
      device.set_parameter("L", length)
      terminals.each { |name, net| device.connect_terminal(name, net) if net }
      names = %w[A K].map { |terminal| zpdk45_net_name(terminals[terminal]) }
      puts "DIO_EXTRACTED\t" + [kind,w,length,*names].join("\t")
      actual << [kind,w,length,*names]
    end
    actual
  ensure
    owned.reverse_each { |region| region._destroy }
  end
end
'''


def mom_runtime(hardened):
    frame = r'''      # Normalize horizontal fingers by exchanging X and Y in the probes.
      transpose = RBA::Trans.new(1, true, 0, 0)
      has_buses = lambda do |axis|
        b = box.transformed(axis)
        metals.values.any? do |metal|
          next false unless overlaps.call(metal, domain)
          [[b.left,b.bottom-1,b.right,b.bottom], [b.left,b.top,b.right,b.top+1]].all? do |coords|
            covers.call(metal, region.call(coords, axis))
          end
        end
      end
      axis = RBA::Trans.new
      if has_buses.call(transpose)
        raise "MOM_OUTSIDE_MARKER" if has_buses.call(axis)
        axis = transpose
      end
      box = box.transformed(axis)
''' if hardened else ''
    frame_arg = ', axis' if hardened else ''
    region_arg = ', axis = nil' if hardened else ''
    region_box = 'axis ? RBA::Box.new(*coords).transformed(axis) : RBA::Box.new(*coords)' if hardened else 'RBA::Box.new(*coords)'
    finger_box = 'piece.bbox.transformed(axis)' if hardened else 'piece.bbox'
    pitch = r'''      selected.zip(rows).each do |layer, fingers|
        width, space = stack.fetch("pitch").fetch("metal#{layer}")
        raise "MOM_FINGER_WIDTH" unless fingers.all? { |_, _, left, right| right-left == width }
        raise "MOM_FINGER_PITCH" unless fingers.each_cons(2).all? { |a,b| b[2]-a[3] == space }
      end
''' if hardened else ''
    edges = ',b.left,b.right' if hardened else ''
    return r'''
def zpdk45_mom_extract(owner, circuit, marker, metal_layers, active, poly, spec, grid)
  owned = []
  begin
    overlaps = lambda do |a, b|
      clip = a & b
      begin
        !clip.is_empty?
      ensure
        clip._destroy
      end
    end
    covers = lambda do |a, b|
      rest = b - a
      begin
        rest.is_empty?
      ensure
        rest._destroy
      end
    end
    return [] if marker.is_empty?
    metal_indexes = metal_layers.transform_values { |layer| Zpdk45ShapeIndex.material(layer, owned) }
    active_index = Zpdk45ShapeIndex.material(active, owned)
    poly_index = Zpdk45ShapeIndex.material(poly, owned)
    net_indexes = Zpdk45ShapeIndex.terminal_layers(owner, circuit, metal_layers, owned)
    actual = []
    classes = {}
    zpdk45_each_polygon(marker) do |polygon, index, temporary|
      raise "MOM_NONRECTANGULAR_MARKER" unless polygon.is_box?
      region = lambda do |coords''' + region_arg + r'''|
        shape = RBA::Region.new(''' + region_box + r''')
        temporary << shape
        shape
      end
      domain = RBA::Region.new(polygon)
      temporary << domain
      box = polygon.bbox
      if overlaps.call(domain, active_index.local(box, temporary)) ||
         overlaps.call(domain, poly_index.local(box, temporary))
        raise "MOM_MARKER_ACTIVE_POLY"
      end
      raise "MOM_OFF_GRID" unless [box.left,box.right,box.bottom,box.top].all? { |v| v % grid == 0 }
      selected = []
      rows = []
      extremes = []
      terminal_nets = [[],[]]
      probe_box = box.enlarged(1)
      metals = metal_indexes.transform_values { |index| index.local(probe_box, temporary) }
''' + frame + r'''      metals.each do |name, metal|
        clip = metal & domain
        temporary << clip
        pieces = clip.each_merged.to_a
        next if pieces.empty?
        selected << name.delete_prefix("metal").to_i
        # A bus entering the marker occupies a complete inner horizontal strip.
        inner = [[box.left,box.bottom,box.right,box.bottom+1],
                 [box.left,box.top-1,box.right,box.top]]
        raise "MOM_BUS_OVERLAP" if inner.any? { |coords| covers.call(metal, region.call(coords''' + frame_arg + r''')) }
        # With equal left edges, finger diagnostics depend on the tool's
        # original enumeration of the clip. Keep that tie order exactly.
        if pieces.map { |piece| ''' + finger_box + r'''.left }.uniq.size < pieces.size
          original_clip = metal_layers.fetch(name) & domain
          temporary << original_clip
          pieces = original_clip.each_merged.to_a
        end
        pieces = pieces.sort_by { |piece| ''' + finger_box + r'''.left }
        layer_rows = []
        pieces.each do |piece|
          raise "MOM_NONRECTANGULAR_FINGER" unless piece.is_box?
          b = ''' + finger_box + r'''
          raise "MOM_OFF_GRID" unless [b.left,b.right,b.bottom,b.top].all? { |v| v % grid == 0 }
          side_probes = [[b.left-1,b.bottom,b.left,b.top], [b.right,b.bottom,b.right+1,b.top]]
          # Only the marker's outer vertical boundaries need outside probes.
          raise "MOM_OUTSIDE_MARKER" if side_probes.each_with_index.any? { |coords,i| (i == 0 ? b.left == box.left : b.right == box.right) && overlaps.call(metal,region.call(coords''' + frame_arg + r''')) }
          edges = []
          edges << 0 if b.bottom == box.bottom
          edges << 1 if b.top == box.top
          raise "MOM_BUS_CONNECTION" unless edges.size == 1
          side = edges.first
          probe = region.call(side == 0 ? [b.left,b.bottom-1,b.right,b.bottom] : [b.left,b.top,b.right,b.top+1]''' + frame_arg + r''')
          raise "MOM_BUS_CONNECTION" unless covers.call(metal,probe)
          terminal_nets[side] << net_indexes[name].net(probe, "MOM_BUS_CONNECTION", true)
          layer_rows << [side,b.height''' + edges + r''']
          extremes << [b.left,b.right]
        end
        rows << layer_rows
      end
      raise "MOM_ORPHAN_MARKER" if selected.empty?
      bottom, top = selected.minmax
      raise "MOM_NONCONTIGUOUS_STACK" unless selected.sort == (bottom..top).to_a
      stack = spec.fetch("stacks")["metal#{bottom}:#{top}"]
      raise "MOM_UNSUPPORTED_STACK" unless stack
      raise "MOM_UNEQUAL_COUNTS" unless rows.map(&:size).uniq.size == 1
''' + pitch + r'''      lengths = rows.flatten(1).map { |entry| entry[1] }.uniq
      raise "MOM_UNEQUAL_LENGTHS" unless lengths.size == 1
      raise "MOM_NOT_ALTERNATING" unless rows.all? { |row| row.each_cons(2).all? { |a,b| a[0] != b[0] } }
      count, length = rows.first.size, lengths.first
      {"fingers" => count, "L" => length}.each do |key,value|
        bounds = stack.fetch(:parameters).fetch(key)
        raise "MOM_OFF_GRID" unless value % bounds[:grid] == 0
        raise "MOM_OUT_OF_RANGE_#{key.upcase}" unless bounds[:min] <= value && value <= bounds[:max]
      end
      raise "MOM_MARKER_EXTENT" unless extremes.map(&:first).min == box.left && extremes.map(&:last).max == box.right && box.height == length+stack.fetch("gap")
      # Both outer edges must be actual full buses, not clipped finger ends.
      metals.select { |name,metal| selected.include?(name.delete_prefix("metal").to_i) }.each_value do |metal|
        [[box.left,box.bottom-1,box.right,box.bottom], [box.left,box.top,box.right,box.top+1]].each do |coords|
          raise "MOM_OUTSIDE_MARKER" unless covers.call(metal,region.call(coords''' + frame_arg + r'''))
        end
      end
      nets = terminal_nets.map do |items|
        unique = items.uniq { |net| net.cluster_id }
        raise "MOM_BUS_CONNECTION" unless unique.size == 1
        unique.first
      end
      device = circuit.create_device(zpdk45_mos_class(owner.netlist,"cap_mom",classes,spec),"MOM#{index+1}")
      {"bottom" => bottom,"top" => top,"fingers" => count,"L" => length}.each { |key,value| device.set_parameter(key,value) }
      %w[A B].zip(nets).each { |terminal,net| device.connect_terminal(terminal,net) }
      names = nets.map { |net| zpdk45_net_name(net) }
      puts "MOM_EXTRACTED\t"+["cap_mom",bottom,top,count,length,*names].join("\t")
      actual << ["cap_mom",bottom,top,count,length,*names.sort]
    end
    actual
  ensure
    owned.reverse_each { |shape| shape._destroy }
  end
end
'''


INDUCTOR_RUNTIME = r'''
def zpdk45_ind_markers(top, index)
  return unless index
  raw = RBA::Region.new(top.begin_shapes_rec(index))
  begin
    return if raw.is_empty?
    raise "IND_OVERLAPPING_MARKERS" unless raw.merged(false, 2).is_empty?
    raw.merged
  ensure
    raw._destroy
  end
end

# A frame maps the contract's [0,DOUT] square to the placed square. The
# straight underpass picks the exit side, and the outer cap picks its corner.
def zpdk45_ind_frame(box, underpass, winding)
  span = box.width
  square = RBA::Box.new(0, 0, span, span)
  frames = (0...8).filter_map do |i|
    orient = RBA::Trans.new(i % 4, i >= 4, 0, 0)
    frame = RBA::Trans.new(box.p1 - square.transformed(orient).p1) * orient
    b = underpass.transformed(frame.inverted)
    next unless b.left == 0 && b.right < span && b.bottom > 0 && b.top < span
    width = b.height
    cap = RBA::Box.new(-width / 2, 0, width / 2, width).transformed(frame)
    next unless (RBA::Region.new(cap) - winding).is_empty?
    [frame, b, cap]
  end
  raise "IND_TERMINAL_EXIT" unless frames.size == 1
  frames.first
end

def zpdk45_ind_parameters(span, underpass, spec)
  width = underpass.height
  # The landing is (N-1) pitches from the first left leg and N pitches
  # above the first bottom run. Subtract the offsets to recover one pitch.
  pitch = underpass.bottom - (underpass.right - width)
  raise "IND_UNDERPASS_PITCH" unless pitch > width && underpass.bottom % pitch == 0
  turns = underpass.bottom / pitch
  gap = pitch - width
  values = {"DOUT" => span, "W" => width, "S" => gap, "N" => turns}
  values.each do |key, value|
    bounds = spec.fetch(:parameters).fetch(key)
    raise "IND_OUT_OF_RANGE_#{key}" unless value.between?(bounds[:min], bounds[:max])
    raise "IND_OFF_GRID_#{key}" unless value % bounds[:grid] == 0
  end
  raise "IND_INNER_CLEARANCE" unless span > 2 * width + (2 * turns - 1) * pitch
  spec.fetch("wide_space").each do |w, length, minimum|
    raise "IND_WIDE_SPACE" if width > w && span - 2 * pitch > length && gap < minimum
  end
  values
end

# Reconstruct the metal area in the marker. These are edge coordinates,
# so the proof is independent of input polygon count, order and fracture.
def zpdk45_ind_winding(span, width, pitch, turns)
  expected = RBA::Region.new
  turns.times do |turn|
    lo = turn * pitch
    hi = span - lo
    start = turn == 0 ? 0 : lo - pitch
    expected.insert(RBA::Box.new(start, lo, hi, lo + width))
    expected.insert(RBA::Box.new(hi - width, lo, hi, hi))
    expected.insert(RBA::Box.new(lo, hi - width, hi, hi))
    expected.insert(RBA::Box.new(lo, lo + pitch, lo + width, hi))
  end
  expected
end

def zpdk45_ind_body(box, layers, spec)
  domain = RBA::Region.new(box)
  winding, underpass, vias, lower_vias = layers
  body = winding & domain
  extent = body.bbox
  raise "IND_WINDING_EXTENT" unless extent == box
  run = underpass & domain
  raise "IND_UNDERPASS" if run.is_empty? || !(RBA::Region.new(run.bbox) - run).is_empty?
  frame, b, a_stub = zpdk45_ind_frame(box, run.bbox, winding)
  values = zpdk45_ind_parameters(extent.width, b, spec)
  width, gap, turns = values.values_at("W", "S", "N")
  expected = zpdk45_ind_winding(extent.width, width, width + gap, turns).transformed(frame)
  raise "IND_WINDING" unless (body ^ expected).is_empty?

  cx = b.right - width / 2
  cy = b.bottom + width / 2
  h = spec.fetch("cut_half")
  landing = RBA::Region.new(RBA::Box.new(cx-h, cy-h, cx+h, cy+h).transformed(frame))
  raise "IND_VIA9_LANDING" unless ((vias & domain) ^ landing).is_empty?
  raise "IND_FOREIGN_VIA" unless (lower_vias & domain).interacting(run).is_empty?

  b_stub = RBA::Box.new(-width / 2, b.bottom, width / 2, b.top).transformed(frame)
  raise "IND_TERMINAL_EXIT" unless (RBA::Region.new(b_stub) - underpass).is_empty?
  # Only these two full pin squares may extend the body across its boundary.
  [[winding, body, a_stub], [underpass, run, b_stub]].each do |metal, inside, stub|
    exterior = metal - domain - RBA::Region.new(stub)
    raise "IND_FOREIGN_EXIT" unless exterior.interacting(inside).is_empty?
  end
  # An exterior via can land on the pin but must not tap another body edge.
  inner_top = body - RBA::Region.new(a_stub)
  inner_bottom = run - RBA::Region.new(b_stub)
  raise "IND_FOREIGN_VIA" unless (vias - domain).interacting(inner_top + inner_bottom).is_empty?
  raise "IND_FOREIGN_VIA" unless (lower_vias - domain).interacting(inner_bottom).is_empty?
  [values, a_stub, b_stub]
end

def zpdk45_ind_bodies(markers, raw_layers, spec, grid)
  owned = []
  begin
    indexes = raw_layers.map { |material| Zpdk45ShapeIndex.material(material, owned) }
    bodies = []
    zpdk45_each_polygon(markers) do |polygon, _, temporary|
      box = polygon.bbox
      raise "IND_MARKER_SHAPE" unless polygon.is_box? && box.width == box.height
      raise "IND_MARKER_GRID" unless [box.left, box.bottom, box.right, box.top].all? { |c| c % grid == 0 }
      local = indexes.map { |index| index.local(box.enlarged(1), temporary) }
      bodies << zpdk45_ind_body(box, local, spec)
    end
    bodies
  ensure
    owned.reverse_each { |shape| shape._destroy }
  end
end

def zpdk45_ind_cuts(markers, bodies)
  # All markers have passed recognition. Leave explicit half-stubs inside
  # the marker so labels at the reference planes sit on conducting metal.
  a_stubs, b_stubs = RBA::Region.new, RBA::Region.new
  bodies.each { |_, a, b| a_stubs.insert(a); b_stubs.insert(b) }
  [markers - a_stubs, markers - b_stubs, markers]
end

def zpdk45_ind_conducting(owner, materials, cuts, owned)
  materials.zip(cuts, %w[metal10 metal9 via9]).map do |material, cut, name|
    conductor = material - cut
    owned << conductor
    owner.register(conductor, "conducting_" + name)
    conductor
  end
end

def zpdk45_ind_extract(owner, circuit, bodies, metal10, metal9, spec)
  owned = []
  begin
    classes = {}
    indexes = [metal10, metal9].map { |layer| Zpdk45ShapeIndex.nets(owner, circuit, layer, owned) }
    bodies.each_with_index.map do |(values, a, b), index|
      device = circuit.create_device(zpdk45_mos_class(owner.netlist, "ind_spiral", classes, spec), "IND#{index+1}")
      values.each { |key, value| device.set_parameter(key, value) }
      nets = indexes.zip([a, b]).map { |idx, stub| idx.net(RBA::Region.new(stub), "IND_TERMINAL_NET", true) }
      spec.fetch("terminals").zip(nets).each { |term, net| device.connect_terminal(term, net) }
      record = ["ind_spiral", *values.values_at("DOUT", "W", "S", "N"), *nets.map { |net| zpdk45_net_name(net) }]
      puts "IND_EXTRACTED\t" + record.join("\t")
      record
    end
  ensure
    owned.reverse_each { |shape| shape._destroy }
  end
end
'''


def res_api_setup(doc):
    layers, conductors, _, _, _ = specification(doc)
    if 'res_poly' not in doc:
        return [f'res_raw_poly = {conductors[0]}']
    marker = layers['polyres']
    poly = conductors[0]
    return [f'  polyres = owner.make_polygon_layer(layout.layer({marker["gds_layer"]}, {marker["purposes"]["drawing"]}), "polyres")',
            'collections << polyres', f'res_raw_poly = {poly}',
            f'res_body = {poly} & polyres', 'collections << res_body',
            f'{poly} = res_raw_poly - polyres', f'collections << {poly}',
            f'owner.register({poly}, "conducting_poly")', 'owner.register(res_body, "res_body")']


def ruby_literal(value):
    if isinstance(value, dict):
        return '{'+', '.join(((':'+k) if k in ('well','implant','opposite_implant','parameters','min','max','grid') else json.dumps(k))+' => '+ruby_literal(v) for k,v in value.items())+'}'
    if isinstance(value, list):
        return '['+', '.join(map(ruby_literal,value))+']'
    return json.dumps(value)


def excluded_markers(doc):
    coverage, = (row for row in doc['hvt.json']['rules'] if row['kind'] == 'whole_gate_single_marker')
    return set(coverage['excluded_layers'])


def mos_api_setup(doc):
    spec = mos_specification(doc)
    layers, conductors, _, _, taps = specification(doc)
    active = taps['ntap'][2]
    poly = conductors[0]
    # Extra physical inputs use indentation so the old connectivity text oracle
    # still inspects its original graph; actual extraction retains that graph
    # with active rebound to the tech-derived source/drain material.
    names = set(doc['hvt.json']['markers'].values()) | excluded_markers(doc)
    out = []
    for name in sorted(names):
        item = layers[name]
        out += [f'  {name} = owner.make_polygon_layer(layout.layer({item["gds_layer"]}, {item["purposes"]["drawing"]}), "{name}")', f'collections << {name}']
    out += [f'mos_raw_active = {active}', f'mos_gate = {poly} & mos_raw_active', 'collections << mos_gate',
            f'{active} = mos_raw_active - mos_gate', f'collections << {active}', f'owner.register({active}, "sd_active")',
            'owner.register(mos_gate, "gate")',
            'raise "DBU_MISMATCH" unless Rational(layout.dbu.to_s) == Rational('+json.dumps(spec['dbu_nm'])+') / 1000',
            'mos_grid = '+str(spec['grid_dbu'])]
    return out


def mos_api_extract(doc):
    _, conductors, cuts, edges, taps = specification(doc)
    names = set(doc['hvt.json']['markers'].values()) | excluded_markers(doc) | {t[1] for t in taps.values()}
    names |= {x for t in taps.values() for x in t[0] if x not in (t[1],t[2])}
    markers = dict(doc['hvt.json']['markers'])
    io = 'io_devices' in doc
    if io:
        names.update(taps)
        markers['io'], = excluded_markers(doc)
    material_map = '{'+', '.join(json.dumps(name)+' => '+name for name in sorted(names))+'}'
    active = taps['ntap'][2]
    wire_layers = conductors + cuts
    wiring = '{'+', '.join(json.dumps(name)+' => '+name for name in wire_layers)+'}'
    wire_edges = [[('sd' if a == active else a), ('sd' if b == active else b)] for a,b in edges]
    wire_arguments = wiring+', '+ruby_literal(wire_edges)+', layout.dbu, '+ruby_literal(markers)
    resistor = 'res_actual = []'
    if 'res_poly' in doc:
        resistor = ('res_actual = zpdk45_res_extract(owner, extracted, res_raw_poly, polyres, res_body, '
                    +conductors[0]+', mos_raw_active, '+cuts[0]+', mos_spec.fetch("res_poly"), mos_grid)')
    capacitor = 'mom_actual = []'
    if 'cap_mom' in doc:
        metals = ', '.join(json.dumps(name)+' => '+name for name in doc['cap_mom']['layers']
                           if name.startswith('metal'))
        capacitor = ('mom_actual = zpdk45_mom_extract(owner, extracted, momcap, {'+metals+'}, '
                     'mos_raw_active, res_raw_poly, mos_spec.fetch("cap_mom"), mos_grid)')
    return [resistor,
            'mos_actual = zpdk45_mos_extract(owner, extracted, mos_raw_active, mos_gate, '+active+', '+conductors[0]+', '+material_map+', mos_spec.reject { |kind, spec| kind == "res_poly" }, mos_grid, '+wire_arguments+')',
            'dio_actual = zpdk45_dio_extract(owner, extracted, mos_raw_active, mos_gate, '+active+', '+material_map+', mos_spec.select { |kind, spec| kind.start_with?("dio_") }, mos_grid)',
            capacitor,
            'mos_actual += res_actual + dio_actual + mom_actual',
            *(['mos_actual += zpdk45_ind_extract(owner, extracted, ind_bodies, metal10, metal9, mos_spec.fetch("ind_spiral")) unless ind_bodies.empty?'] if 'ind_spiral' in doc else []),
            'mos_actual = mos_actual.sort',
            'unless $mixed',
            '  mos_expected = reference_top.each_device.map { |device| zpdk45_reference_key(device'+
            (', mos_spec' if io else '')+') }.sort',
            '  mos_equal = mos_expected == mos_actual',
            'end']


ROUTED_IO_CLASS_ERROR = r'''
def zpdk45_routed_io_class_error(oxide, gate, active, wells)
  # Name isolation failures already rejected by the oxide classifier.
  gates = gate.merged
  marked = gates.overlapping(oxide)
  shares_gates = lambda do |material|
    material.merged.overlapping(marked).each.any? do |island|
      gates.overlapping(RBA::Region.new(island)).count > 1
    end
  end
  raise "IO_SHARED_ACTIVE" if shares_gates.call(active)
  raise "IO_SHARED_WELL" if wells.any?(&shares_gates)
  raise "IO_INVALID_MARKER_CLASS"
end
'''


def routed_io_guards(doc, policy):
    """Use the original GDS drawing checks and the selected oxide marker rules."""
    from generators.klayout.generate import KIT_RELEASE, OXIDE_RUNTIME, io_drawing_forms, oxide_expression

    layers, *_ = specification(doc)
    oxide = policy['marker']
    names = {name: name for name in ('active', 'poly', 'pwell', 'nwell', 'nimplant', 'pimplant')}
    names.update({name: role for role, name in {'oxide': oxide, **doc['hvt.json']['markers']}.items()})
    forms = next(rule['drawing_forms'] for rule in policy['rules'] if rule['kind'] == 'supported_drawing')
    dbu = doc['layers.json']['database_unit_nm']['value']
    spacing = next(rule['value'] for rule in policy['rules'] if rule['kind'] == 'space')
    spacing_dbu = int(Fraction(str(spacing)) / Fraction(str(dbu)))
    drawing_layers = ', '.join(
        f'[{layers[name]["gds_layer"]}, {layers[name]["purposes"]["drawing"]}] => :{names[name]}'
        for name in forms['layers'])
    materials = ', '.join(f':{role} => '+('mos_raw_active' if name == 'active' else name)
                          for name, role in names.items())
    checks = [
        f'forms = Zpdk45DrawingForms.new({{{drawing_layers}}}, layout.dbu, {spacing_dbu}, '
        f'{forms["magnification"]}, {forms["rotation_step_degrees"]})',
        'raise "IO_UNVERIFIABLE_STREAM" unless forms.read($routed_input, top.name)',
        'forms.check(top.name)',
        'raise "IO_UNSUPPORTED_DRAWING_FORM" unless forms.region.is_empty?',
        'mask_layer = Struct.new(:data)',
        f'io_masks = {{{materials}}}.to_h do |name, mask|',
        '  [name, Zpdk45Oxide::Mask.flat(mask_layer.new(mask), name == :oxide)]',
        'end',
        f'io_geometry = Zpdk45Oxide::Layout.new(io_masks, {oxide}.each.map(&:bbox), forms.region)',
        'unless io_geometry.local_errors.is_empty?',
        f'  zpdk45_routed_io_class_error({oxide}, mos_gate, mos_raw_active, [pwell, nwell])',
        'end',
        'io_check = io_geometry.method(:errors)',
    ]
    for rule in policy['rules']:
        if rule['kind'] != 'supported_drawing':
            check = oxide_expression(rule, names, dbu)
            checks.append(f'raise "IO_INVALID_MARKER" unless {check}.is_empty?')
    return [OXIDE_RUNTIME.rstrip(), io_drawing_forms(doc.get('kit_version', KIT_RELEASE) >= (6, 0)).rstrip(), ROUTED_IO_CLASS_ERROR.rstrip()], checks


ROUTED_IO_TAP_GUARD = r'''
  rectangular = [well, island, tap_island].all? { |mask| mask.count == 1 && mask.each.all?(&:is_box?) }
  raise "IO_NONRECTANGULAR_UNIT" unless rectangular
  raise "IO_TAP_IMPLANT" unless (tap_island & local.call(host[:implant], tap_island.bbox)).is_empty?
  raise "IO_TAP_WELL" unless (well & local.call(spec.fetch("other_well"), well.bbox)).is_empty?
'''

ROUTED_IO_LANDING_GUARD = r'''
  landing = local.call(spec.fetch("landing_layer"), cuts.bbox)
  raise "IO_TAP_LANDING" unless (cuts - tap_island).is_empty? && (cuts - landing).is_empty?
'''


def render_api(doc, *, routed_policy=None):
    """Plain Ruby API product. Reference facts: admitted class-page captures."""
    layers, conductors, cuts, edges, taps = specification(doc)
    needed = set(conductors + cuts)
    needed.update(part for parts, _, _ in taps.values() for part in parts)
    if 'text' not in layers:
        raise ValueError('Missing text label layer')
    out = ['# zpdk45 project code (Apache-2.0), run by KLayout.',
           '# KLayout is a separate GPL program used by the PDK, not distributed with it.',
           f'# zpdk45 connectivity API LVS version {VERSION}',
           '# tech SHA-256 ' + fingerprint(doc),
           '# Predictive only; independently authored; no third-party deck text.']
    out += ['# GAP ' + gap for gap in GAPS]
    spiral = 'ind_spiral' in doc
    io = 'io_devices' in doc
    hardened = doc.get('kit_version', ()) >= (6, 0)
    runtime = mos_runtime(io, per_instance_m=hardened, check_diffusion=hardened)
    lookup = LOOKUP_RUNTIME
    if hardened:
        lookup = lookup.replace('def local(box, temporary)', 'def local(box, temporary, ordinal = nil)').replace(
            'region.insert(shape.polygon) }',
            'region.insert(shape.polygon) if ordinal.nil? || shape.property(1) == ordinal }')
    if not excluded_markers(doc):
        runtime = runtime.replace(OXIDE_GATE_GUARD, '')
    if not spiral:
        runtime = runtime.replace(SPIRAL_PARAMETERS, '').replace(SPIRAL_NETS, '')
    out += [lookup.rstrip(), runtime.rstrip()]
    if io:
        io_runtime = IO_RUNTIME
        if routed_policy is not None:
            io_runtime = (io_runtime
                          .replace('  cuts = local.call', ROUTED_IO_TAP_GUARD + '  cuts = local.call')
                          .replace('  raise "IO_AMBIGUOUS_DIFFUSIONS"',
                                   ROUTED_IO_LANDING_GUARD + '  raise "IO_AMBIGUOUS_DIFFUSIONS"'))
        out.append(io_runtime.rstrip())
    routed_checks = []
    if routed_policy is not None:
        if not io:
            raise ValueError('Missing selected IO contracts for routed LVS')
        guards, routed_checks = routed_io_guards(doc, routed_policy)
        out.extend(guards)
        # The mixed recognizer provides ordered IO devices. Only the saved
        # layout side is used by the routed comparison.
        out.append('$mixed = true')
    if spiral:
        out.append(INDUCTOR_RUNTIME.rstrip())
    resistor = RES_RUNTIME.rstrip()
    if hardened:
        resistor = resistor.replace('pieces.size == 1 && pieces.first.is_box?', '!pieces.empty? && pieces.all?(&:is_box?)')
    out += [
            *([resistor] if 'res_poly' in doc else []), DIO_RUNTIME.rstrip(),
            *([mom_runtime(hardened).rstrip()] if 'cap_mom' in doc else []),
            fill_guard(doc).rstrip(), generic_text_guard(doc, inductor=spiral).rstrip(),
            'raise "input, reference_native and report are required" unless $input && $reference_native && $report',
            'layout = RBA::Layout.new',
            'iterator = owner = reference = comparer = nil',
            'collections = []',
            'begin',
            'layout.read($input)',
            'raise "DBU_MISMATCH" unless Rational(layout.dbu.to_s) == Rational('+json.dumps(mos_specification(doc)['dbu_nm'])+') / 1000',
            'zpdk45_guard_fill($input)',
            'tops = layout.top_cells',
            'raise "Expected exactly one layout top cell" unless tops.size == 1',
            'top = tops.first']
    if hardened:
        out += ['# Same contract as --mixed-netlist: subcell text stays local, then the hierarchy is flattened.',
            'layout.each_cell { |cell| layout.layer_indexes.each { |l| cell.shapes(l).each(RBA::Shapes::STexts).to_a.each(&:delete) } unless cell.cell_index == top.cell_index }',
            'top.flatten(-1, true)']
    if spiral:
        out += [f'ind_layer = layout.find_layer({layers["inductor"]["gds_layer"]}, {layers["inductor"]["purposes"]["drawing"]})',
            'ind_markers = zpdk45_ind_markers(top, ind_layer)',
            'ind_cuts = nil',
            'ind_bodies = []',
            'if ind_markers',
            '  collections << ind_markers',
            *([] if hardened else ['  top.flatten(-1, true) # flat analog recognition in placed coordinates']),
            'else',
            '  zpdk45_guard_generic_text($input, nil) # release preflight geometry before building the main netlist',
            'end']
    else:
        out.append('zpdk45_guard_generic_text($input)')
    out += ['mos_spec = '+ruby_literal(device_specification(doc)['devices']),
            'reference_native = File.read($reference_native)']
    if spiral:
        out += ['# Preserve the class table of unmarked layouts. A missing marker still needs its reference class.',
            r'mos_spec.delete("ind_spiral") unless ind_markers || reference_native.match?(/\bdevice\s+ind_spiral\b/)']
    out += ['reference = RBA::Netlist.new',
            'reference_classes = {}',
            'mos_spec.each do |kind, spec|',
            '  zpdk45_mos_class(reference, kind, reference_classes, spec)',
            'end',
            'reference.from_s(reference_native)',
            'reference_native = nil',
            'raise "Expected exactly one reference top circuit" unless reference.top_circuit_count == 1',
            'reference_top = reference.top_circuit',
            'raise "Layout/reference circuit identity mismatch" unless top.name == reference_top.name',
            'iterator = RBA::RecursiveShapeIterator.new(layout, top, [])',
            'owner = RBA::LayoutVsSchematic.new(iterator)']
    for name in sorted(needed):
        item = layers[name]
        out += [f'{name} = owner.make_polygon_layer(layout.layer({item["gds_layer"]}, {item["purposes"]["drawing"]}), "{name}")',
                f'collections << {name}']
    for name, (parts, _, _) in taps.items():
        # Keep intermediate regions visible for deterministic destruction.
        out += [f'{name}_first = {parts[0]} & {parts[1]}',
                f'collections << {name}_first',
                f'{name} = {name}_first & {parts[2]}',
                f'collections << {name}', f'owner.register({name}, "{name}")']
    out += res_api_setup(doc)
    out += mos_api_setup(doc)
    out += routed_checks
    if spiral:
        out += ['if ind_markers',
            '  ind_bodies = zpdk45_ind_bodies(ind_markers, [metal10, metal9, via9, via8], mos_spec.fetch("ind_spiral"), mos_grid)',
            '  ind_cuts = zpdk45_ind_cuts(ind_markers, ind_bodies)',
            '  collections.concat(ind_cuts.take(2))',
            '  metal10, metal9, via9 = zpdk45_ind_conducting(owner, [metal10, metal9, via9], ind_cuts, collections)',
            '  zpdk45_guard_generic_text($input, ind_cuts)',
            'end']
    if 'cap_mom' in doc:
        marker = layers['momcap']
        out += [f'  momcap = owner.make_polygon_layer(layout.layer({marker["gds_layer"]}, {marker["purposes"]["drawing"]}), "momcap")',
                'collections << momcap']
    # Intra-layer connectivity is explicit in the API; DSL connect supplies it.
    connected = {name for pair in edges for name in pair} | set(taps) | {v[1] for v in taps.values()}
    for name in sorted(connected):
        out.append(f'owner.connect({name}) # intra')
    out += [f'owner.connect({a}, {b}) # stack' for a, b in edges]
    for name, (_, body, _) in taps.items():
        out += [f'owner.connect({name}, {cuts[0]}) # body',
                f'owner.connect({name}, {body}) # body']
    item = layers['text']
    out += [f'pin_text = owner.make_text_layer(layout.layer({item["gds_layer"]}, {item["purposes"]["drawing"]}), "pin_text")',
            'collections << pin_text']
    for name in sorted(set(conductors) | {v[2] for v in taps.values()}):
        out.append(f'owner.connect({name}, pin_text) # labels')
        if 'label' in layers[name]['purposes']:
            item = layers[name]
            out += [f'{name}_labels = owner.make_text_layer(layout.layer({item["gds_layer"]}, {item["purposes"]["label"]}), "{name}_labels")',
                    f'collections << {name}_labels',
                    f'owner.connect({name}, {name}_labels) # labels']
    out += ['owner.extract_netlist',
            'extracted = owner.netlist.circuit_by_name(top.name)',
            'raise "Extracted top circuit missing" unless extracted',
            'extracted.each_net do |physical_net|',
            '  next if physical_net.name.empty?',
            '  physical_net.name.split(",").each do |label|',
            '    extracted.connect_pin(extracted.create_pin(label), physical_net)',
            '  end', 'end',
            *mos_api_extract(doc),
            'required = reference_top.each_pin.map { |pin| pin.name }',
            'actual = extracted.each_pin.map { |pin| pin.name }',
            'missing = required.select { |name| actual.count(name) != 1 || required.count(name) != 1 }.uniq.sort',
            '# reference= transfers ownership; never destroy borrowed circuits or this netlist separately.',
            'owner.reference = reference',
            'reference = nil',
            'comparer = RBA::NetlistComparer.new',
            'if $mixed',
            '  matched = owner.compare(comparer) && owner.flag_missing_ports(reference_top)',
            '  matched &&= missing.empty? && zpdk45_mixed_devices_match(owner, extracted, reference_top, mos_actual'+
            (', mos_spec' if io else '')+')',
            'else',
            '  matched = owner.compare(comparer) && mos_equal',
            *(['  partition = ->(circuit) { circuit.each_net.map { |net| net.each_pin.map { |item| item.pin.name }.sort }.reject(&:empty?).sort }',
               '  matched &&= partition.call(extracted) == partition.call(reference_top)'] if hardened else []),
            'end',
            'owner.write($report)',
            'rescue => error',
            *(['warn "MOS_CAUSE #{error.message}" if error.message.start_with?("IO_")'] if io else []),
            *(['warn "MOS_CAUSE #{error.message}" if %w[MOS_ACTIVE_WELL MOS_SD_IMPLANT].include?(error.message)'] if hardened else []),
            'warn "MOS_CAUSE #{error.message}" if %w[DBU_MISMATCH NONRECTANGULAR_GATE GATE_OUTSIDE_WELL AMBIGUOUS_WELL BOTH_IMPLANTS UNSUPPORTED_GATE_CLASS MISSING_IMPLANT MISSING_VTG PARTIAL_VTH UNSUPPORTED_VTH'+(' UNSUPPORTED_THKOX' if excluded_markers(doc) else '')+' GATE_SD_EDGES OFF_GRID OUT_OF_RANGE_W OUT_OF_RANGE_L AMBIGUOUS_ACTIVE_ISLAND AMBIGUOUS_TERMINAL_GEOMETRY AMBIGUOUS_GATE_DIMENSIONS OUT_OF_RANGE_NF OUT_OF_RANGE_M VARACTOR_WELL_TERMINAL].include?(error.message)',
            'warn "RES_CAUSE #{error.message.sub(/^RES_/, "")}" if error.message.start_with?("RES_")',
            *(['warn "IND_CAUSE #{error.message}" if error.message.start_with?("IND_")'] if spiral else []),
            'warn "MOM_CAUSE #{error.message.sub(/^MOM_/, "") }" if error.message.start_with?("MOM_")',
            'warn "DIO_CAUSE #{error.message.sub(/^DIO_/, "")}" if error.message.start_with?("DIO_")',
            'raise',
            'ensure',
            '# Release wrappers first; registered layer data persists in owner.',
            'collections.reverse_each { |collection| collection._destroy }',
            'comparer._destroy if comparer',
            '# Owner owns both netlists and cross-reference; release before iterator/layout.',
            'owner._destroy if owner',
            'reference._destroy if reference',
            'iterator._destroy if iterator',
            'layout._destroy',
            'end',
            '# Last body action: output only after successful explicit cleanup.',
            'puts "ZPDK45_LVS_COMPARE #{matched ? \'MATCH\' : \'MISMATCH\'}"',
            'port_status = missing.empty? ? "COMPLETE" : "MISSING:" + missing.join(",")',
            'port_status = "INCOMPLETE" if $mixed && !missing.empty?',
            'puts "ZPDK45_LVS_PORTS #{port_status}"',
            'puts(matched && missing.empty? ? "ZPDK45_LVS_MATCH" : "ZPDK45_LVS_MISMATCH")',
            '$stdout.flush']
    return '\n'.join(out) + '\n'

def _mos_hosts_and_classes(doc, *, include_io=False):
    """Resolve DBU parameters once for each physical host and its threshold variants."""
    layers, conductors, cuts, _, taps = specification(doc)
    derived = {v['name']: v['expression'] for v in doc['layers.json']['derived']}
    active = taps['ntap'][2]
    if derived.get('gate') != conductors[0]+' AND '+active:
        raise ValueError('Unsupported gate expression')
    if derived.get('sd_active') != active+' NOT gate':
        raise ValueError('Missing or unsupported sd_active derivation')
    markers = doc['hvt.json']['markers']
    if (set(markers) != {'svt', 'hvt'} or len(set(markers.values())) != 2
            or not (set(markers.values()) | excluded_markers(doc)) <= layers.keys()):
        raise ValueError('Missing MOS recognition marker')
    dbu = Fraction(str(doc['layers.json']['database_unit_nm']['value']))
    grid_rule = [r for r in doc['rules.json']['rules'] if r['id'] == 'GRID.1']
    if len(grid_rule) != 1 or grid_rule[0]['unit'] not in ('nm', 'pm') or dbu <= 0:
        raise ValueError('Invalid DBU or GRID.1')
    grid_nm = Fraction(str(grid_rule[0]['value'])) / (1000 if grid_rule[0]['unit'] == 'pm' else 1)
    def integer(value):
        if value.denominator != 1 or value <= 0:
            raise ValueError('Nonintegral DBU specification')
        return int(value)
    result = dict(dbu_nm=str(dbu), grid_dbu=integer(grid_nm/dbu), devices={})
    io = doc.get('io_devices', {}) if include_io else {}
    for name, contract in [*sorted(doc['devices'].items()), *sorted(io.items())]:
        body_well = next(t['layer'] for t in contract['terminals'] if t['name']=='B')
        body_tap = next(t for t,parts in taps.items() if parts[1]==body_well)
        implant_tap = next(t for t in taps if t!=body_tap)
        if (contract['name'] != name or set(contract['parameters']) != {'W','L','NF','M'}
                or {t['name'] for t in contract['terminals']} != {'D','G','S','B'}):
            raise ValueError('Unsupported MOS contract: '+name)
        params = {}
        for key, item in contract['parameters'].items():
            unit = 'nm' if key in ('W','L') else 'count'
            if item['unit'] != unit or item['type'] != ('number' if unit == 'nm' else 'integer'):
                raise ValueError('Unsupported MOS parameter: '+key)
            def resolve(value):
                if isinstance(value, dict):
                    if value != {'rule':'GRID.1'}:
                        raise ValueError('Unsupported MOS bound')
                    return grid_nm
                if type(value) not in (int, float):
                    raise ValueError('Invalid MOS bound')
                return Fraction(str(value))
            choices = item.get('values')
            limits = (min(choices), max(choices)) if choices else (item['min'], item['max'])
            scale = dbu if unit == 'nm' else 1
            bounds = [resolve(v)/scale for v in (*limits, item['grid'])]
            params[key] = dict(zip(('min','max','grid'), map(integer,bounds)))
            if choices:
                params[key]['values'] = [integer(resolve(v)/scale) for v in choices]
            if params[key]['max'] < params[key]['min']:
                raise ValueError('Empty MOS range')
        own_body = taps[body_tap][1]
        implant = next(x for x in taps[implant_tap][0]
                       if x not in (taps[implant_tap][1], active))
        opposite_implant = next(x for x in taps[body_tap][0] if x not in (own_body, active))
        marker = markers['svt']
        if name in io:
            marker, = excluded_markers(doc)
            if (contract['layout']['well'], contract['layout']['channel_implant'],
                    contract['layout']['tap_implant']) != (own_body, implant, opposite_implant):
                raise ValueError('Unsupported IO recognition layers: '+name)
        if not {own_body, implant, marker} <= set(contract['layers']):
            raise ValueError('Unsupported MOS recognition layers: '+name)
        classes = {marker: name}
        interface = dict(parameters=params, terminals=[t['name'] for t in contract['terminals']],
                         class_parameters=list(contract['parameters']), terminal_equivalence=[['S','D']])
        if name in io:
            hosts = [s for s in result['devices'].values()
                     if (s.get('well'), s.get('implant')) == (own_body, implant)]
            if len(hosts) != 1 or marker in hosts[0]['class_by_marker']:
                raise ValueError('Missing or ambiguous IO host: '+name)
            hosts[0]['class_by_marker'][marker] = name
            result['devices'][name] = dict(interface, terminal_equivalence=[], body_tap=body_tap,
                                          body_modes=doc['io_body_modes'], other_well=taps[implant_tap][1],
                                          contact_layer=cuts[0], landing_layer=conductors[1])
            continue
        result['devices'][name] = dict(interface, well=own_body, implant=implant,
                                      opposite_implant=opposite_implant, class_by_marker=classes)
        for variant, declaration in doc['variants'].items():
            if (declaration['well'], declaration['implant']) != (own_body, implant):
                continue
            marker = markers[declaration['threshold']]
            if marker in classes or variant in result['devices']:
                raise ValueError('Duplicate MOS class: '+variant)
            classes[marker] = variant
            result['devices'][variant] = dict(interface)
    if doc['variants'].keys() - result['devices'].keys():
        raise ValueError('Missing host for MOS threshold class')
    return result


ROUTED_IO_SETUP = 'libs.tech/klayout/lvs/zpdk45_io_setup.tcl'


def routed_io_enabled(kit):
    return (kit is not None and (kit/'tech/kit.json').is_file()
            and release.includes(ROUTED_IO_SETUP, release.kit_version(kit/'tech')))


def mos_specification(doc, *, include_io=False):
    """The MOS-only netgen view needs the well polarity of every named class."""
    result = _mos_hosts_and_classes(doc, include_io=include_io)
    for host in result['devices'].values():
        for name in host.get('class_by_marker', {}).values():
            result['devices'][name]['well'] = host['well']
    return result


def device_specification(doc):
    """Extend the accepted MOS interface with the two-terminal drawn body."""
    result = _mos_hosts_and_classes(doc, include_io=True)
    if 'res_poly' in doc:
        result['devices']['res_poly'] = resistor_specification(doc, result)
    result['devices'].update(diode_specification(doc, result))
    if 'cap_mom' in doc:
        result['devices']['cap_mom'] = mom_specification(doc, result)
    if 'var_nmos' in doc:
        result['devices']['var_nmos'] = varactor_specification(doc, result)
    if 'ind_spiral' in doc:
        result['devices']['ind_spiral'] = inductor_specification(doc, result)
    return result


def resistor_specification(doc, result):
    layers, conductors, _, _, _ = specification(doc)
    contract = doc['res_poly']
    if ('polyres' not in layers or conductors[0] != 'poly'
            or contract['name'] != 'res_poly' or set(contract['parameters']) != {'W','L'}
            or {t['name'] for t in contract['terminals']} != {'A','B'}
            or set(contract['layers']) != {'poly','polyres','contact','metal1'}):
        raise ValueError('Unsupported resistor contract or polyres layer')
    params = {}
    for key, item in contract['parameters'].items():
        if item['unit'] != 'nm' or item['type'] != 'number' or item['grid'] != {'rule':'GRID.1'}:
            raise ValueError('Unsupported resistor parameter: '+key)
        values = [Fraction(str(item[k]))/Fraction(result['dbu_nm']) for k in ('min','max')]
        if any(v.denominator != 1 or v <= 0 for v in values) or values[0] > values[1]:
            raise ValueError('Invalid resistor range')
        params[key] = dict(min=int(values[0]), max=int(values[1]), grid=result['grid_dbu'])
    return dict(parameters=params,
        terminals=[t['name'] for t in contract['terminals']],
        class_parameters=list(contract['parameters']), terminal_equivalence=[['A','B']])


def varactor_specification(doc, result):
    contract = doc['var_nmos']
    if (contract['name'] != 'var_nmos' or set(contract['parameters']) != {'W','L','NF'}
            or [t['name'] for t in contract['terminals']] != ['G','NW']):
        raise ValueError('Unsupported varactor contract')
    params = {}
    for key, spec in contract['parameters'].items():
        reference = spec.get('reference', {})
        if (set(reference) != {'device','parameter'} or reference['parameter'] != key
                or reference['device'] not in doc['devices']):
            raise ValueError('Unsupported varactor parameter reference')
        params[key] = dict(result['devices'][reference['device']]['parameters'][reference['parameter']])
    _, _, _, _, taps = specification(doc)
    wells = {v[1] for v in taps.values()}
    implants = {part for parts, well, active in taps.values() for part in parts if part not in (well, active)}
    selected_well = wells & set(contract['layers'])
    selected_implant = implants & set(contract['layers'])
    if len(selected_well) != 1 or len(selected_implant) != 1 or len(implants-selected_implant) != 1:
        raise ValueError('Unsupported varactor recognition layers')
    return dict(parameters=params,
        terminals=[t['name'] for t in contract['terminals']],
        class_parameters=list(contract['parameters']), terminal_equivalence=[],
        well=next(iter(selected_well)), implant=next(iter(selected_implant)),
        opposite_implant=next(iter(implants-selected_implant)),
        class_by_marker={next(rule['device_markers']['var_nmos'] for rule in doc['hvt.json']['rules']
                              if rule['kind'] == 'whole_gate_single_marker'): 'var_nmos'})


def inductor_specification(doc, common):
    """Resolve the spiral contract and the PCell's centered landing in integer DBU."""
    from math import lcm
    from generators.pcells.tapvia import Inputs

    layers, _, _, edges, _ = specification(doc)
    contract = doc['ind_spiral']
    terminals = [t['name'] for t in contract['terminals']]
    if (contract['name'] != 'ind_spiral' or terminals != ['A', 'B']
            or [t['layer'] for t in contract['terminals']] != ['metal10', 'metal9']
            or set(contract['parameters']) != {'DOUT', 'W', 'S', 'N'}
            or set(contract['layers']) != {'metal10', 'metal9', 'via9', 'inductor'}
            or not set(contract['layers']) <= layers.keys()
            or not {('metal9', 'via9'), ('via9', 'metal10'), ('via8', 'metal9')} <= set(edges)):
        raise ValueError('Unsupported spiral contract or inductor layers')

    resolver = Inputs.__new__(Inputs)
    resolver.rules = doc['rules.json']['rules']
    resolver.dbu_nm = Fraction(common['dbu_nm'])
    grid = common['grid_dbu']

    def exact(value):
        if value.denominator != 1 or value <= 0:
            raise ValueError('Invalid spiral DBU bound')
        return int(value)

    params = {}
    for key, item in contract['parameters'].items():
        count = key == 'N'
        if (item['type'], item['unit']) != (('integer', 'count') if count else ('number', 'nm')):
            raise ValueError('Unsupported spiral parameter: '+key)
        scale = 1 if count else resolver.dbu_nm
        params[key] = {k: exact(resolver.resolve(item[k])/scale) for k in ('min', 'max', 'grid')}
    half = resolver.value('cut_size', 'via9') / 2
    if half % grid:
        raise ValueError('Centered via9 is off grid')
    cuts = [('via9', (-half, -half, half, half))]
    landing = max(abs(edge) for metal in ('metal9', 'metal10')
                  for edge in resolver.landing(metal, cuts))
    params['W']['min'] = max(params['W']['min'], exact(2 * landing))
    params['W']['grid'] = lcm(params['W']['grid'], 2 * grid)
    if any(v['min'] > v['max'] for v in params.values()):
        raise ValueError('Empty spiral parameter range')
    tiers = []
    for rule in resolver.rules:
        if rule['kind'] == 'wide_space' and 'metal10' in rule['layers']:
            limits = rule['conditions']
            tiers.append([exact(Fraction(str(limits[k])) / resolver.dbu_nm)
                          for k in ('width_gt_nm', 'length_gt_nm')] + [exact(resolver.rule_dbu(rule))])
    return dict(parameters=params, terminals=terminals, class_parameters=['DOUT', 'W', 'S', 'N'],
                terminal_equivalence=[], cut_half=exact(half), wide_space=tiers)


def mom_specification(doc, common):
    """Resolve symbolic per-stack bounds from the caller's authoritative inputs."""
    from generators.pcells.passive import PassiveInputs, _mom_plan
    layers, _, _, _, _ = specification(doc)
    contract = doc['cap_mom']
    if ('momcap' not in layers or contract['name'] != 'cap_mom'
            or set(contract['parameters']) != {'bottom','top','fingers','L'}
            or [t['name'] for t in contract['terminals']] != ['A','B']
            or set(contract['parameters']['bottom']['values']) != set(contract['connections'])):
        raise ValueError('Unsupported MOM contract or momcap layer')
    resolver = PassiveInputs.__new__(PassiveInputs)
    resolver.rules = doc['rules.json']['rules']
    resolver.dbu_nm = Fraction(common['dbu_nm'])
    resolver.grid = Fraction(common['grid_dbu'])
    stacks = {}
    def exact(value):
        if value.denominator != 1 or value <= 0:
            raise ValueError('Nonintegral MOM DBU bound')
        return int(value)
    top_spec = contract['parameters']['top']
    if top_spec['type'] != 'integer' or top_spec['unit'] != 'metal_index':
        raise ValueError('Unsupported MOM top parameter')
    top_bounds = [resolver.resolve(top_spec[k]) for k in ('min','max','grid')]
    if any(v.denominator != 1 or v <= 0 for v in top_bounds):
        raise ValueError('Invalid MOM top bounds')
    for bottom, tops in contract['connections'].items():
        if not re.fullmatch(r'metal[1-9][0-9]*', bottom) or not tops or len(tops) != len(set(tops)):
            raise ValueError('Unsupported MOM connection')
        for top in tops:
            start = int(bottom[5:])
            if (type(top) is not int or not start < top <= top_bounds[1]
                    or not top_bounds[0] <= top <= top_bounds[1] or top % top_bounds[2]):
                raise ValueError('Unsupported MOM connection')
            resolver.metals = tuple(range(start,top+1))
            if not all('metal'+str(i) in layers for i in resolver.metals):
                raise ValueError('Missing MOM metal')
            params = {}
            for key in ('fingers','L'):
                item = contract['parameters'][key]
                if item['type'] != ('number' if key == 'L' else 'integer') or item['unit'] != ('nm' if key == 'L' else 'count'):
                    raise ValueError('Unsupported MOM parameter')
                scale = resolver.dbu_nm if key == 'L' else 1
                params[key] = dict(zip(('min','max','grid'),
                    [exact(resolver.resolve(item[k])/scale) for k in ('min','max','grid')]))
                if params[key]['min'] > params[key]['max']:
                    raise ValueError('Empty MOM range')
            metals, widths, spaces, _, _, _, _, _, gap = _mom_plan(resolver, resolver.metals)
            stack = stacks[bottom+':'+str(top)] = dict(parameters=params, gap=exact(gap))
            if doc.get('kit_version', ()) >= (6, 0):
                stack['pitch'] = {metal: [exact(widths[metal]), exact(spaces[metal])] for metal in metals}
    if not stacks:
        raise ValueError('Empty MOM connection set')
    # Stack-dependent L bounds are selected before reference conversion.
    return dict(parameters=dict(bottom={},top={},fingers={},L={}),
                terminals=['A','B'], class_parameters=['bottom','top','fingers','L'],
                terminal_equivalence=[['A','B']], stacks=stacks)


def diode_specification(doc, common):
    """Resolve contracts without constructing PCells or electrical devices."""
    from generators.pcells.passive import DiodeInputs
    # Reuse only the contract resolver; use the caller's documents, including
    # isolated mutated tech inputs, rather than reading a second tree.
    resolver = DiodeInputs.__new__(DiodeInputs)
    resolver.rules = doc['rules.json']['rules']
    resolver.dbu_nm = Fraction(common['dbu_nm'])
    resolver.grid = Fraction(common['grid_dbu'])
    _, _, _, _, taps = specification(doc)
    result = {}
    active = taps['ntap'][2]
    for kind, contract in doc['diodes'].items():
        if (contract['name'] != kind or set(contract['parameters']) != {'W','L'}
                or [t['name'] for t in contract['terminals']] != ['A','K']):
            raise ValueError('Unsupported diode contract')
        ring_roles = [t['role'] for t in contract['terminals'] if 'guard ring' in t['role']]
        body_taps = [name for name in taps if len(ring_roles) == 1 and re.search(r'\b'+name+r'\b', ring_roles[0])]
        if len(body_taps) != 1:
            raise ValueError('Unsupported diode guard ring role')
        own = body_taps[0]
        other = next(name for name in taps if name != own)
        well = taps[own][1]
        implant = next(x for x in taps[other][0] if x not in (taps[other][1],active))
        same_implant = next(x for x in taps[own][0] if x not in (well,active))
        if not {well,implant,same_implant,active} <= set(contract['layers']):
            raise ValueError('Unsupported diode contract layers')
        params = {}
        for key, item in contract['parameters'].items():
            if item['type'] != 'number' or item['unit'] != 'nm' or item['grid'] != {'rule':'GRID.1'}:
                raise ValueError('Unsupported diode parameter')
            values = [resolver.resolve(item[k])/resolver.dbu_nm for k in ('min','max','grid')]
            if any(v.denominator != 1 or v <= 0 for v in values) or values[0] > values[1]:
                raise ValueError('Invalid diode range')
            params[key] = dict(zip(('min','max','grid'), map(int,values)))
        # Contract roles decide asymmetric terminal polarity. The material
        # identities themselves are resolved exclusively from tap expressions.
        junction = [t['name'] for t in contract['terminals'] if 'junction contact' in t['role']]
        body = [t['name'] for t in contract['terminals'] if 'guard ring' in t['role']]
        if len(junction) != 1 or len(body) != 1 or junction == body:
            raise ValueError('Unsupported diode terminal roles')
        result[kind] = dict(parameters=params,terminals=[t['name'] for t in contract['terminals']],
                            class_parameters=['W','L'],terminal_equivalence=[],well=well,
                            implant=implant,opposite_implant=same_implant,
                            junction_terminal=junction[0],well_terminal=body[0])
    return result


# Embedded independently of the helper's filesystem location. This preserves
# the CLI's single __EXPECTED_TOOLS__ replacement and stdlib-only preflight.
SPIRAL_REFERENCE = r'''    if instance['device'] == 'ind_spiral':
        span, width, gap, turns = (values[k] for k in ('DOUT', 'W', 'S', 'N'))
        pitch = width + gap
        # The last down run must exceed W. This also guarantees an open center.
        if span <= 2 * width + (2 * turns - 1) * pitch:
            raise ValueError('IND_INNER_CLEARANCE')
        if any(width > w and span - 2 * pitch > length and gap < minimum
               for w, length, minimum in contract['wide_space']):
            raise ValueError('IND_WIDE_SPACE')
'''

def device_reference(io, *, per_instance_m=False):
    choices = " or ('values' in bounds and value not in bounds['values'])" if io else ''
    parallel_test = r'''        contract = MOS_SPEC['devices'][instance['device']]
        if 'body_tap' in contract or not {'W','L','NF','M'} <= contract['parameters'].keys():
''' if io else r'''        if not {'W','L','NF','M'} <= MOS_SPEC['devices'][instance['device']]['parameters'].keys():
'''
    # canonical_parameters checks each input M before it can enter a group.
    check_merged_m = r'''        bounds = MOS_SPEC['devices'][instance['device']]['parameters']['M']
        if not bounds['min'] <= groups[key][1]['M'] <= bounds['max']:
            raise ValueError('OUT_OF_RANGE: M')
''' if not per_instance_m else ''
    return (r'''

def numeric(value, key):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError('NON_NUMERIC: '+key)
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError('NON_NUMERIC: '+key)
    return Fraction(value)


def parameter_dbu(value, key, bounds):
    value = numeric(value, key)
    if key in ('W','L','DOUT','S'):
        value /= Fraction(MOS_SPEC['dbu_nm'])
        if value.denominator != 1:
            raise ValueError('NOT_DBU: '+key)
    elif value.denominator != 1:
        raise ValueError('NOT_INTEGER: '+key)
    if value % bounds['grid']:
        raise ValueError('OFF_GRID: '+key)
    if not bounds['min'] <= value <= bounds['max']''' + choices + r''':
        raise ValueError('OUT_OF_RANGE: '+key)
    return int(value)


def canonical_parameters(instance):
    contract = MOS_SPEC['devices'][instance['device']]
    supplied = instance['parameters']
    if instance['device'] == 'cap_mom':
        bottom = supplied['bottom']
        if not isinstance(bottom, str):
            raise ValueError('UNSUPPORTED_MOM_STACK')
        top = numeric(supplied['top'], 'top')
        if top.denominator != 1:
            raise ValueError('NOT_INTEGER: top')
        stack = contract['stacks'].get(bottom+':'+str(int(top)))
        if stack is None:
            raise ValueError('UNSUPPORTED_MOM_STACK')
        return dict(bottom=int(bottom[5:]), top=int(top),
                    **{k:parameter_dbu(supplied[k],k,bounds) for k,bounds in stack['parameters'].items()})
    if instance['device'].startswith('dio_'):
        values = {}
        for key in ('W','L'):
            value = numeric(supplied[key], key)/Fraction(MOS_SPEC['dbu_nm'])
            if value.denominator != 1:
                raise ValueError('NOT_DBU: '+key)
            if value % contract['parameters'][key]['grid']:
                raise ValueError('OFF_GRID: '+key)
            values[key] = int(value)
        assignments = [(values['W'],values['L']), (values['L'],values['W'])]
        if not any(all(contract['parameters'][k]['min'] <= v <= contract['parameters'][k]['max']
                       for k,v in zip(('W','L'),pair)) for pair in assignments):
            raise ValueError('OUT_OF_RANGE: diode side pair')
        return dict(zip(('W','L'),sorted(values.values())))
    values = {k: parameter_dbu(supplied.get(k, 1), k, bounds)
              for k, bounds in contract['parameters'].items()}
''' + SPIRAL_REFERENCE + r'''    return values


def exact_nm(value_dbu):
    # Fraction arithmetic avoids Decimal context precision or binary floats.
    value = Fraction(value_dbu)*Fraction(MOS_SPEC['dbu_nm'])
    numerator, denominator = value.numerator, value.denominator
    places = 0
    while denominator != 1:
        if denominator % 2 == 0:
            denominator //= 2
        elif denominator % 5 == 0:
            denominator //= 5
        else:
            raise ValueError('Nondecimal DBU size')
        places += 1
    scale = 10**places
    scaled = value*scale
    if scaled.denominator != 1:
        raise ValueError('Nondecimal length')
    sign = '-' if scaled < 0 else ''
    digits = str(abs(int(scaled))).zfill(places+1)
    return sign + (digits[:-places]+'.'+digits[-places:] if places else digits)


def validate_devices(spec, labels, identifier):
    if not isinstance(spec['devices'], list):
        raise ValueError('INVALID_DEVICES')
    names = set()
    for instance in spec['devices']:
        if not isinstance(instance, dict) or set(instance) != {'name','device','terminals','parameters'}:
            raise ValueError('INVALID_DEVICE_FIELDS')
        name = instance['name']
        if not isinstance(name, str) or not identifier.fullmatch(name) or name in names:
            raise ValueError('DUPLICATE_OR_INVALID_DEVICE_NAME')
        names.add(name)
        kind = instance['device']
        if not isinstance(kind, str) or kind not in MOS_SPEC['devices']:
            raise ValueError('UNKNOWN_DEVICE')
        contract = MOS_SPEC['devices'][kind]
        terminals = instance['terminals']
        if not isinstance(terminals, dict) or set(terminals) != set(contract['terminals']):
            raise ValueError('UNKNOWN_OR_MISSING_TERMINAL')
        if any(not isinstance(label, str) or label not in labels for label in terminals.values()):
            raise ValueError('TERMINAL_LABEL_NOT_IN_PARTITION')
        supplied = instance['parameters']
        if not isinstance(supplied, dict) or set(supplied)-contract['parameters'].keys():
            raise ValueError('UNKNOWN_PARAMETER')
        if contract['parameters'].keys()-supplied.keys() != ({'M'} if 'M' in contract['parameters'] and 'M' not in supplied else set()):
            raise ValueError('MISSING_PARAMETER')
        canonical_parameters(instance)
    combined_reference_devices(spec)


def combined_reference_devices(spec):
    """Combine MOS only, using exact parameters and physical net partitions."""
    groups = {}
    result = []
    nets = {label: tuple(sorted(group)) for group in spec['expected_nets'] for label in group}
    for instance in spec.get('devices', []):
        values = canonical_parameters(instance)
''' + parallel_test + r'''            result.append((instance, values))
            continue
        t = instance['terminals']
        key = (instance['device'], values['W'], values['L'], values['NF'],
               nets[t['G']], nets[t['B']], *sorted((nets[t['D']], nets[t['S']])))
        if key in groups:
            groups[key][1]['M'] += values['M']
        else:
            groups[key] = (instance, values)
            result.append(groups[key])
''' + check_merged_m + r'''    return result


def add_reference_devices(spec, reference, circuit, db, by_label):
    classes = {}
    for instance, values in combined_reference_devices(spec):
        kind = instance['device']
        if kind not in classes:
            cls = db.DeviceClass()
            cls.name = kind
            for terminal in MOS_SPEC['devices'][kind]['terminals']:
                cls.add_terminal(db.DeviceTerminalDefinition(terminal))
            for original, equivalent in MOS_SPEC['devices'][kind]['terminal_equivalence']:
                cls.equivalent_terminal_id(cls.terminal_id(original), cls.terminal_id(equivalent))
            for key in MOS_SPEC['devices'][kind]['class_parameters']:
                cls.add_parameter(db.DeviceParameterDefinition(key))
            reference.add(cls)
            classes[kind] = cls
        device = circuit.create_device(classes[kind], instance['name'])
        for key, value in values.items():
            device.set_parameter(key, value)
        for terminal, label in instance['terminals'].items():
            device.connect_terminal(terminal, by_label[label])
''')


def reference_helper(doc, *, allow_bus_labels=None):
    hardened = doc.get('kit_version', ()) >= (6, 0)
    base = reference_base(allow_bus_labels=hardened if allow_bus_labels is None else allow_bus_labels)
    position = base.index("if __name__ == '__main__':")
    device_reader = device_reference('io_devices' in doc, per_instance_m=hardened)
    if 'ind_spiral' not in doc:
        device_reader = device_reader.replace(SPIRAL_REFERENCE, '')
    return f'{base[:position]}MOS_SPEC = {device_specification(doc)!r}\n{device_reader}\n{base[position:]}'


REFERENCE_HELPER = reference_helper(load_tech(), allow_bus_labels=True)


def generate(out, tech=ROOT / 'tech', *, routed_policy=None):
    path = Path(out) / 'libs.tech/klayout/lvs/zpdk45.lvs'
    doc = load_tech(tech)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(doc))
    path.with_name('zpdk45_lvs.rb').write_text(render_api(doc, routed_policy=routed_policy))
    from generators.klayout.manifest import validate_manifest
    tools = validate_manifest()['tools']
    identity = dict(python=tools['python'], klayout_version=tools['klayout']['version'],
                    wheel=tools['klayout']['wheel'])
    helper = reference_helper(doc).replace('__EXPECTED_TOOLS__', repr(identity))
    path.with_name('zpdk45_reference.py').write_text(helper)
    return path.with_name('zpdk45_lvs.rb')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    generate(parser.parse_args().out)


if __name__ == '__main__':
    main()
