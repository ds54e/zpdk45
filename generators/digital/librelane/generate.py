# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Translate existing installed views into LibreLane 3.0.17 configuration."""
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from generators.digital.flow import choices
from generators.digital.liberty.config import CORNERS
from generators.digital.library import EULER_SET, LIBERTY_PATH, LibraryError, read
from generators.digital.platform.choices import SYNTH_DONT_USE, TAP_MASTER, TRACK_OFFSET_GRID_STEPS
from generators.digital.platform.routing import pin_layers, signal_layers
from generators.digital.stdcells.generate import FILLERS
from generators.digital.stdcells.install import LIBRARY, VERILOG_VIEW
from generators.digital.stdcells.lef import SITE
from generators.klayout.generate import xml_text
from generators.sram.timing.view_guard import refuse_power_only

CONFIG_DIR = Path('libs.tech/librelane')
TECH_LEF = Path('libs.tech/lef/zpdk45.tech.lef')
OPENROAD = Path('libs.tech/openroad')
KLAYOUT = Path('libs.tech/klayout/tech')
CORNER_NAMES = {key: values[2] for key, values in CORNERS.items()}
PAIR_REQUIRED = 'ZPDK45 LibreLane requires the paired minimum and maximum Liberty release'
HEADER = '# Generated for LibreLane 3.0.17 from the installed ZPDK45 views.\n'


def _euler_default(libraries):
    """The Euler v2 timing release holds one library per corner, bound to both roles."""
    return libraries.record['cell_set']['name'] == EULER_SET and libraries.record['views'] == ['default']


def _early_late(libraries, corner):
    return libraries.path(corner, 'min'), libraries.path(corner, 'max')


def timing_views(kit, config):
    """Validate the configured roles and contents before selecting a timing view."""
    libraries = read(Path(kit)/LIBERTY_PATH)
    if libraries.record['views'] != ['min', 'max'] and not _euler_default(libraries):
        raise LibraryError(PAIR_REQUIRED)
    configured = config['LIB']
    if (set(configured) != set(CORNER_NAMES.values())
            or tuple(config['STA_CORNERS']) != tuple(CORNER_NAMES.values())
            or config['DEFAULT_CORNER'] != CORNER_NAMES['tt']):
        raise LibraryError('Incorrect LibreLane corner configuration')
    pairs = {}
    for key, corner in CORNER_NAMES.items():
        expected = _early_late(libraries, key)
        paths = tuple(Path(path) for path in configured[corner])
        contents = {}
        for path in paths:
            if path.is_file():
                raw = path.read_bytes()
                try:
                    refuse_power_only(raw.decode('ascii'))
                except ValueError as exc:
                    raise LibraryError(f'{path.name}: {exc}') from exc
                contents[path] = raw
        if paths != expected:
            raise LibraryError(f'Incorrect LibreLane early/late Liberty binding for {corner}')
        for path in expected:
            digest = libraries.record['files'][path.name].get('sha256')
            if path not in contents or sha256(contents[path]).hexdigest() != digest:
                raise LibraryError(f'Incorrect LibreLane Liberty file identity: {path.name}')
        pairs[key] = expected
    return pairs


def _tracks_and_cuts(lef):
    routing = {}
    cuts = set()
    # Fixed VIA blocks reference layers with a terminating semicolon.
    for name, body in re.findall(r'^LAYER (\w+)\n(.*?)^END \1$', lef, re.M | re.S):
        if re.search(r'^  TYPE CUT ;$', body, re.M):
            cuts.add(name)
        elif 'TYPE ROUTING ;' in body:
            pitch = re.search(r'^  PITCH (\S+)(?: (\S+))? ;$', body, re.M)
            if pitch is None:
                raise ValueError(f'Missing LEF track pitch: {name}')
            routing[name] = (pitch[1], pitch[2] or pitch[1])
    if not routing:
        raise ValueError('No routing layers in the installed technology LEF')
    grid = Decimal(re.search(r'^MANUFACTURINGGRID (\S+) ;$', lef, re.M)[1])
    offset = grid * TRACK_OFFSET_GRID_STEPS
    tracks = ''.join(f'{name} {axis} {offset:f} {pitch}\n'
                     for name, pitches in routing.items()
                     for axis, pitch in zip('XY', pitches))
    return routing, tracks, cuts


def _rc(kit, routing, cuts):
    commands = [line for line in (kit/OPENROAD/'rc.tcl').read_text().splitlines()
                if line and not line.startswith('#')]
    if not commands or commands[0] != 'set_cmd_units -resistance ohm -capacitance pF -distance um':
        raise ValueError('Unexpected native RC units')
    layers, vias = {}, {}
    for line in commands[1:]:
        if match := re.fullmatch(r'set_layer_rc -layer (\w+) -resistance (\S+) -capacitance (\S+)', line):
            layers[match[1]] = {'res': Decimal(match[2])/1000, 'cap': Decimal(match[3])}
        elif match := re.fullmatch(r'set_layer_rc -via (\w+) -resistance (\S+)', line):
            cut = match[1]
            if cut not in cuts:
                raise ValueError(f'Unexpected cut resistance: {cut}')
            if cut in vias:
                raise ValueError(f'Repeated cut resistance: {cut}')
            vias[cut] = {'res': Decimal(match[2])/1000}
        else:
            raise ValueError(f'Unexpected native RC command: {line}')
    missing = cuts - vias.keys()
    if missing:
        raise ValueError(f'Missing cut resistance: {", ".join(sorted(missing))}')
    if layers.keys() != routing.keys() or not vias:
        raise ValueError('Incomplete nominal RC data')
    # Nominal RC is shared by all PVT corners. The wildcard also works with
    # the pinned OpenROAD step's VIAS_R filter, which iterates its input string.
    return ''.join(f'dict set ::env({variable}) * {layer} {quantity} {value}\n'
                   for variable, rows in (('LAYERS_RC', layers), ('VIAS_R', vias))
                   for layer, values in rows.items()
                   for quantity, value in values.items())


def _stream_out(kit, routing):
    mapping = json.loads((kit/OPENROAD/'def-gds-map.json').read_text())
    layers = json.loads((kit/'tech/layers.json').read_text())['layers']
    labels = {row['name']: row['purposes']['label'] for row in layers if row['name'] in routing}
    layer_map = ''.join(f'{name} PIN,NET,SPNET,VIA {row["layer"]} {row["datatype"]}\n'
                        for name, row in mapping.items())
    layer_map += ''.join(f'NAME {name}/PIN {mapping[name]["layer"]} {label}\n'
                         for name, label in labels.items())
    tech = ET.parse(kit/KLAYOUT/'zpdk45.lyt').getroot()
    tech.find('layer-properties_file').text = '../klayout/tech/zpdk45.lyp'
    # Copy imported GDS layer/datatype pairs verbatim.
    tech.find('reader-options/common/layer-map').text = 'layer_map()'
    tech.find('reader-options/common/create-other-layers').text = 'true'
    reader = ET.SubElement(tech.find('reader-options'), 'lefdef')
    ET.SubElement(reader, 'dbu').text = tech.findtext('dbu')
    for key in ('labels', 'pins', 'routing', 'special-routing', 'via-geometry'):
        ET.SubElement(reader, 'produce-'+key).text = 'true'
    for key in ('lef-pins', 'lef-labels', 'cell-outlines', 'obstructions',
                'placement-blockages', 'regions', 'blockages', 'fills'):
        ET.SubElement(reader, 'produce-'+key).text = 'false'
    return layer_map, xml_text(tech)


def _path(path):
    return f'[file join $kit {Path(path).as_posix()}]'


def _path_list(paths):
    # The pinned parser splits path lists on commas or whitespace. A trailing
    # comma preserves a single path when the installation root contains spaces.
    return '[join [list ' + ' '.join(map(_path, paths)) + '] ,],'


def _env(values):
    return ''.join(f'set ::env({key}) {value}\n' for key, value in values.items())


def install(out):
    kit = Path(out)
    libraries = read(kit/LIBERTY_PATH)
    target = kit/CONFIG_DIR
    scl = target/LIBRARY
    scl.mkdir(parents=True, exist_ok=True)
    if libraries.record['views'] != ['min', 'max'] and not _euler_default(libraries):
        (target/'config.tcl').write_text(HEADER + _env(dict(STD_CELL_LIBRARY=LIBRARY)))
        (scl/'config.tcl').write_text(HEADER + f'error {{{PAIR_REQUIRED}}}\n')
        return target

    routing, tracks, cuts = _tracks_and_cuts((kit/TECH_LEF).read_text())
    layer_map, reader = _stream_out(kit, routing)
    first, *_, last = signal_layers(kit)
    horizontal, vertical = pin_layers(kit)
    library = LIBERTY_PATH.parent
    cell_lef = library/'lef'/f'{LIBRARY}.lef'
    supplies = re.findall(r'^  PIN (\w+)\n    DIRECTION INOUT ;\n    USE (POWER|GROUND) ;$',
                          (kit/cell_lef).read_text(), re.M)
    power, = {pin for pin, use in supplies if use == 'POWER'}
    ground, = {pin for pin, use in supplies if use == 'GROUND'}
    base = HEADER + 'set kit [file join $::env(PDK_ROOT) $::env(PDK)]\n'
    pdk = base + _env(dict(
        STD_CELL_LIBRARY=LIBRARY,
        VDD_PIN=power, GND_PIN=ground,
        PRIMARY_GDSII_STREAMOUT_TOOL='klayout',
        DEFAULT_CORNER=CORNER_NAMES['tt'],
        STA_CORNERS='{'+' '.join(CORNER_NAMES.values())+'}',
        RT_MIN_LAYER=first, RT_MAX_LAYER=last,
        GRT_LAYER_ADJUSTMENTS='{' + ' '.join('0' for _ in routing) + '}',
        FP_TRACKS_INFO=_path(CONFIG_DIR/'tracks.info'),
        IO_PIN_H_LAYER=horizontal, IO_PIN_V_LAYER=vertical,
        SIGNAL_WIRE_RC_LAYERS=first, CLOCK_WIRE_RC_LAYERS=first,
        KLAYOUT_TECH=_path(CONFIG_DIR/'streamout.lyt'),
        KLAYOUT_PROPERTIES=_path(KLAYOUT/'zpdk45.lyp'),
        KLAYOUT_DEF_LAYER_MAP=_path(CONFIG_DIR/'def.map'),
        KLAYOUT_CONFLICT_RESOLUTION='AddToCell',
        PDN_CFG=_path(OPENROAD/'pdn.tcl'),
    ))
    for corner in CORNER_NAMES.values():
        pdk += f'dict set ::env(TECH_LEFS) {corner} {_path(TECH_LEF)}\n'
    pdk += _rc(kit, routing, cuts)

    std = base + _env(dict(
        SCL_POWER_PINS=power, SCL_GROUND_PINS=ground,
        CELL_LEFS=_path_list([cell_lef]),
        CELL_CDLS=_path_list([library/'cdl'/f'{LIBRARY}.cdl']),
        CELL_GDS=_path_list(library/'gds'/f'{name}.gds' for name in libraries.record['cell_set']['cells']),
        CELL_VERILOG_MODELS=_path_list([library/VERILOG_VIEW]),
        SYNTH_EXCLUDED_CELL_FILE=_path(CONFIG_DIR/LIBRARY/'synth-exclude.txt'),
        PNR_EXCLUDED_CELL_FILE=_path(CONFIG_DIR/LIBRARY/'pnr-exclude.txt'),
        PLACE_SITE=SITE, WELLTAP_CELL=TAP_MASTER,
        DPL_CELL_PADDING=0, DIODE_CELL='TIELO/Y', DRT_ANTENNA_REPAIR_JUMPER_ONLY=1,
        FILL_CELLS='{'+' '.join(FILLERS)+'}', DECAP_CELLS='{}',
        CELL_PAD_EXCLUDE='{'+' '.join((TAP_MASTER, *FILLERS))+'}',
        CTS_ROOT_BUFFER=choices.CLOCK_ROOT, CTS_CLK_BUFFERS='{'+' '.join(choices.CLOCK_BUFFERS)+'}',
        SYNTH_TIEHI_CELL='TIEHI/Y', SYNTH_TIELO_CELL='TIELO/Y',
        SYNTH_DRIVING_CELL=f'{choices.WIRE_BUFFERS[0]}/Y',
        SYNTH_BUFFER_CELL=f'{choices.WIRE_BUFFERS[0]}/A/Y',
    ))
    # Required LibreLane schema values. The native steps take an explicit SDC
    # for design constraints. Output load and transition match the kit examples.
    std += _env(dict(OUTPUT_CAP_LOAD=4, MAX_FANOUT_CONSTRAINT=0,
                     CLOCK_UNCERTAINTY_CONSTRAINT=0, CLOCK_TRANSITION_CONSTRAINT='0.04',
                     TIME_DERATING_CONSTRAINT=0, IO_DELAY_CONSTRAINT=0))
    for key, corner in CORNER_NAMES.items():
        paths = _path_list(path.relative_to(kit) for path in _early_late(libraries, key))
        std += f'dict set ::env(LIB) {corner} {paths}\n'
    (target/'tracks.info').write_text(tracks)
    (target/'def.map').write_text(layer_map)
    (target/'streamout.lyt').write_text(reader)
    (scl/'synth-exclude.txt').write_text('\n'.join(SYNTH_DONT_USE)+'\n')
    (scl/'pnr-exclude.txt').write_text('')
    (scl/'config.tcl').write_text(std)
    (target/'config.tcl').write_text(pdk)
    return target
