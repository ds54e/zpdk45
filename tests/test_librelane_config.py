# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the relocated configuration without running EDA tools."""
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from generators.digital.flow import scripts
from generators.digital.library import LIBERTY_PATH, LibraryError
from generators.digital.librelane import generate
from generators.digital.platform.generate import install as install_platform
from generators.digital.stdcells.install import install as install_cells
from generators.klayout.generate import generate as install_klayout
from generators.pcells.tapvia import ROOT
from tests.library_fixture import file_inventory

SCALARS = ('STD_CELL_LIBRARY', 'DEFAULT_CORNER', 'PLACE_SITE', 'PDN_CFG', 'FP_TRACKS_INFO',
           'KLAYOUT_TECH', 'KLAYOUT_PROPERTIES', 'KLAYOUT_DEF_LAYER_MAP', 'VDD_PIN', 'GND_PIN',
           'RT_MIN_LAYER', 'RT_MAX_LAYER', 'IO_PIN_H_LAYER', 'IO_PIN_V_LAYER', 'WELLTAP_CELL',
           'SYNTH_EXCLUDED_CELL_FILE', 'KLAYOUT_CONFLICT_RESOLUTION', 'CTS_ROOT_BUFFER',
           'DPL_CELL_PADDING', 'DIODE_CELL', 'DRT_ANTENNA_REPAIR_JUMPER_ONLY')
WORDS = ('STA_CORNERS', 'FILL_CELLS', 'CTS_CLK_BUFFERS', 'SIGNAL_WIRE_RC_LAYERS',
         'CLOCK_WIRE_RC_LAYERS', 'GRT_LAYER_ADJUSTMENTS')
PATH_LISTS = ('CELL_LEFS', 'CELL_GDS', 'CELL_CDLS', 'CELL_VERILOG_MODELS')


def tcl_config(kit):
    # Use the kit's Tcl runtime so the fast suite also works without LibreLane
    # or the optional Python tkinter module.
    script = r'''
if {[catch {
    set directory [file join $::env(PDK_ROOT) $::env(PDK) libs.tech librelane]
    source [file join $directory config.tcl]
    source [file join $directory $::env(STD_CELL_LIBRARY) config.tcl]
    foreach name {@VARIABLES@} {
        puts "$name\t$::env($name)"
    }
    foreach name {TECH_LEFS LIB} {
        dict for {corner value} $::env($name) {
            puts "$name\t$corner\t$value"
        }
    }
    foreach name {LAYERS_RC VIAS_R} {
        dict for {corner layers} $::env($name) {
            dict for {layer row} $layers {
                dict for {quantity value} $row {
                    puts "$name\t$corner\t$layer\t$quantity\t$value"
                }
            }
        }
    }
} message]} {
    puts stderr $message
    exit 1
}
'''.replace('@VARIABLES@', ' '.join(SCALARS + WORDS + PATH_LISTS))
    result = subprocess.run(['tclsh'], input=script, text=True, capture_output=True, check=False,
                            env={**os.environ, 'PDK_ROOT': str(kit.parent), 'PDK': kit.name})
    if result.returncode:
        raise ValueError(result.stderr.strip())
    rows = {}
    for line in result.stdout.splitlines():
        key, *values = line.split('\t')
        rows.setdefault(key, []).append(values)

    def paths(value):
        return value.rstrip(',').split(',')

    config = {key: rows[key][0][0] for key in SCALARS}
    config.update({key: rows[key][0][0].split() for key in WORDS})
    config.update({key: paths(rows[key][0][0]) for key in PATH_LISTS})
    config['TECH_LEFS'] = dict(rows['TECH_LEFS'])
    config['LIB'] = {corner: paths(value) for corner, value in rows['LIB']}
    for key in ('LAYERS_RC', 'VIAS_R'):
        config[key] = {}
        for corner, layer, quantity, value in rows[key]:
            config[key].setdefault(corner, {}).setdefault(layer, {})[quantity] = value
    return config


def pinned_config(kit):
    """Read the same install using the pinned flow's typed configuration API."""
    from librelane.steps.openroad import CTS, Floorplan, IOPlacement
    from generators.digital.librelane.flow import CoreFlow

    class ConfigProbe(CoreFlow):
        config_vars = [var for step in (CTS, Floorplan, IOPlacement) for var in step.config_vars
                       if var.name in {'FP_TRACKS_INFO', 'CTS_ROOT_BUFFER', 'CTS_CLK_BUFFERS',
                                       'IO_PIN_H_LAYER', 'IO_PIN_V_LAYER'}]

    kit = Path(kit)
    design = ROOT/'examples/digital/counter4'
    return ConfigProbe({'DESIGN_NAME': 'counter4', 'VERILOG_FILES': [str(design/'counter4.v')],
                        'PNR_SDC_FILE': str(design/'counter4.sdc')},
                       pdk=kit.name, pdk_root=str(kit.parent), design_dir=str(design)).config


class LibreLaneConfigTests(unittest.TestCase):
    def relocated_kit(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old = directory/'original'
        shutil.copytree(ROOT/'tech', old/'tech')
        shutil.copytree(ROOT/'liberty', old/LIBERTY_PATH)
        install_cells(old)
        install_platform(old)
        install_klayout(old)
        generate.install(old)
        relocated = directory/'relocated install'/'renamed_pdk'
        relocated.parent.mkdir()
        old.rename(relocated)
        return relocated

    def pinned(self, kit):
        python = os.environ['ZPDK45_LIBRELANE_PYTHON']
        code = ('import json, sys; from tests.test_librelane_config import pinned_config; '
                'print(json.dumps(pinned_config(sys.argv[1]).to_raw_dict(), default=str))')
        return subprocess.run([python, '-B', '-c', code, str(kit)], cwd=ROOT,
                              text=True, capture_output=True, check=False)

    def assert_views(self, kit, config):
        self.assertEqual(config['STD_CELL_LIBRARY'], 'zpdk45_std')
        rtl, = map(Path, config['CELL_VERILOG_MODELS'])
        cdl, = map(Path, config['CELL_CDLS'])
        lef, = map(Path, config['CELL_LEFS'])
        record = json.loads((kit/LIBERTY_PATH/'record.json').read_text())
        cells = record['cell_set']['cells']
        self.assertEqual(re.findall(r'^MACRO (\w+)$', lef.read_text(), re.M), cells)
        self.assertEqual(re.findall(r'^\.subckt (\w+) ', cdl.read_text(), re.M), cells)
        self.assertEqual(re.findall(r'^module (\w+)\s*\(', rtl.read_text(), re.M), cells)
        gds = list(map(Path, config['CELL_GDS']))
        self.assertEqual([view.stem for view in gds], cells)
        self.assertTrue(all(view.is_file() and view.is_relative_to(kit) for view in [lef, cdl, rtl, *gds]))
        self.assertIn(f'\nSITE {config["PLACE_SITE"]}\n', lef.read_text())
        self.assertRegex(lef.read_text(), rf'(?m)^  SITE {config["PLACE_SITE"]} ;$')
        technology = set(map(Path, config['TECH_LEFS'].values()))
        self.assertEqual(technology, {kit/'libs.tech/lef/zpdk45.tech.lef'})
        self.assertEqual(set(config['TECH_LEFS']), set(config['STA_CORNERS']))
        self.assertEqual(config['FILL_CELLS'], ['FILL_X1', 'FILL_X2', 'FILL_X4'])
        self.assertEqual(config['WELLTAP_CELL'], 'TAPCELL_X1')
        self.assertEqual(config['CTS_CLK_BUFFERS'], ['CLKBUF_X1', 'CLKBUF_X2'])
        self.assertEqual(config['CTS_ROOT_BUFFER'], 'CLKBUF_X2')
        self.assertEqual(Path(config['SYNTH_EXCLUDED_CELL_FILE']).read_text().split(), ['SDFF_X1'])

        pairs = generate.timing_views(kit, config)
        for corner, (early, late) in pairs.items():
            for view, path in (('min', early), ('max', late)):
                with self.subTest(corner=corner, view=view):
                    text = path.read_text()
                    self.assertIn(f'library ({path.stem}) {{', text)
                    self.assertIn(f'default_operating_conditions : {corner};', text)
                    self.assertIn('pulling_resistance_unit : "1kohm";', text)
                    self.assertIn('capacitive_load_unit (1, pf);', text)
                    self.assertEqual(re.findall(r'^  cell \((\w+)\) \{', text, re.M), cells)
                    self.assertEqual(record['files'][path.name]['view'], view)
            self.assertEqual(scripts.read_liberty((early, late)).splitlines(),
                             [f'read_liberty -min {{{early}}}', f'read_liberty -max {{{late}}}'])
        return pairs

    def assert_platform(self, kit, config):
        tech = (kit/'libs.tech/lef/zpdk45.tech.lef').read_text()
        tracks = [line.split() for line in Path(config['FP_TRACKS_INFO']).read_text().splitlines()]
        pitches = re.findall(r'^LAYER (metal\d+)\n  TYPE ROUTING ;.*?^  PITCH (\S+) ;', tech, re.M | re.S)
        self.assertEqual(tracks, [[name, axis, '0.0025', pitch] for name, pitch in pitches for axis in 'XY'])
        self.assertEqual([Decimal(v) for v in config['GRT_LAYER_ADJUSTMENTS']], [0] * len(pitches))
        self.assertEqual(int(config['DPL_CELL_PADDING']), 0)
        self.assertEqual(config['DIODE_CELL'], 'TIELO/Y')
        self.assertEqual(int(config['DRT_ANTENNA_REPAIR_JUMPER_ONLY']), 1)
        self.assertEqual((config['RT_MIN_LAYER'], config['RT_MAX_LAYER']), ('metal2', 'metal10'))
        self.assertEqual((config['IO_PIN_H_LAYER'], config['IO_PIN_V_LAYER']), ('metal3', 'metal2'))
        for key in ('SIGNAL_WIRE_RC_LAYERS', 'CLOCK_WIRE_RC_LAYERS'):
            self.assertEqual(config[key], ['metal2'])

        platform = kit/'libs.tech/openroad'
        native = (platform/'rc.tcl').read_text()
        self.assertIn('set_cmd_units -resistance ohm -capacitance pF -distance um', native)
        rc = {name: {'res': Decimal(r)/1000, 'cap': Decimal(c)}
              for name, r, c in re.findall(r'-layer (\w+) -resistance (\S+) -capacitance (\S+)', native)}
        vias = {name: {'res': Decimal(r)/1000}
                for name, r in re.findall(r'-via (\w+) -resistance (\S+)', native)}
        cuts = set(re.findall(r'^LAYER (\w+)\n  TYPE CUT ;$', tech, re.M))
        self.assertEqual(len(cuts), 10)
        self.assertIn('contact', cuts)
        self.assertEqual(config['VIAS_R']['*'].keys(), cuts)
        for key, expected in (('LAYERS_RC', rc), ('VIAS_R', vias)):
            actual = {layer: {quantity: Decimal(value) for quantity, value in row.items()}
                      for layer, row in config[key]['*'].items()}
            self.assertEqual(actual, expected)

        self.assertEqual(Path(config['PDN_CFG']), platform/'pdn.tcl')
        pdn = Path(config['PDN_CFG']).read_text()
        self.assertIn('pdngen -failed_via_report', pdn)
        self.assertEqual((config['VDD_PIN'], config['GND_PIN']), ('VDD', 'VSS'),
                         'Configured supply pin roles')
        commands = [line.split() for line in pdn.splitlines()]
        connections = [' '.join(command) for command in commands
                       if command and command[0] == 'add_global_connection']
        self.assertCountEqual(connections, [
            'add_global_connection -net VDD -pin_pattern {^VDD$} -power',
            'add_global_connection -net VSS -pin_pattern {^VSS$} -ground',
        ], 'PDN supply connections')
        self.assertIn('-pins {metal4}', pdn)

        reader = ET.parse(config['KLAYOUT_TECH'])
        dbu = Decimal(reader.findtext('reader-options/lefdef/dbu'))
        self.assertEqual(dbu * int(re.search(r'DATABASE MICRONS (\d+)', tech)[1]), 1)
        self.assertEqual(reader.findtext('reader-options/common/layer-map'), 'layer_map()')
        self.assertEqual(reader.findtext('reader-options/common/create-other-layers'), 'true')
        self.assertTrue(Path(config['KLAYOUT_PROPERTIES']).is_file())
        self.assertEqual(config['KLAYOUT_CONFLICT_RESOLUTION'], 'AddToCell')
        mapping = json.loads((platform/'def-gds-map.json').read_text())
        all_layers = json.loads((kit/'tech/layers.json').read_text())['layers']
        expected = {f'{name} PIN,NET,SPNET,VIA {v["layer"]} {v["datatype"]}' for name, v in mapping.items()}
        expected.update(f'NAME {i["name"]}/PIN {i["gds_layer"]} {i["purposes"]["label"]}'
                        for i in all_layers if i['name'] in rc)
        self.assertCountEqual(Path(config['KLAYOUT_DEF_LAYER_MAP']).read_text().splitlines(), expected)

    def test_relocated_install_and_faults(self):
        kit = self.relocated_kit()
        config = tcl_config(kit)
        early, late = self.assert_views(kit, config)['tt']
        self.assert_platform(kit, config)
        use_pinned = bool(os.environ.get('ZPDK45_LIBRELANE_PYTHON'))
        if use_pinned:
            parsed = self.pinned(kit)
            self.assertEqual(parsed.returncode, 0, parsed.stderr)
            typed = json.loads(parsed.stdout)
            self.assert_views(kit, typed)
            self.assert_platform(kit, typed)
            steps = subprocess.run([os.environ['ZPDK45_LIBRELANE_PYTHON'], '-B', '-c',
                                    'from tests.librelane_steps import (check_design_command, '
                                    'check_fracn_resident_memory, check_refusals); '
                                    'from tests.test_librelane_config import pinned_config; '
                                    'from pathlib import Path; import sys; '
                                    'kit = Path(sys.argv[1]); check_refusals(pinned_config(kit)); '
                                    'check_fracn_resident_memory(); '
                                    'check_design_command(Path("examples/digital/counter4/librelane.yaml"), kit)',
                                    str(kit)],
                                   cwd=ROOT, text=True, capture_output=True)
            self.assertEqual(steps.returncode, 0, steps.stdout + steps.stderr)

        rc_path = generate.OPENROAD/'rc.tcl'
        native_rc = (kit/rc_path).read_text()
        via3, = re.findall(r'^set_layer_rc -via via3 -resistance \S+\n', native_rc, re.M)
        for fault, replacement, error in (
            ('missing cut', '', 'Missing cut resistance: via3'),
            ('unknown cut', via3.replace(' via3 ', ' via99 '), 'Unexpected cut resistance: via99'),
            ('repeated cut', via3 * 2, 'Repeated cut resistance: via3'),
        ):
            with self.subTest(fault=fault):
                faulty_kit = kit.parent/fault/kit.name
                shutil.copytree(kit, faulty_kit)
                (faulty_kit/rc_path).write_text(native_rc.replace(via3, replacement, 1))
                with self.assertRaisesRegex(ValueError, error):
                    generate.install(faulty_kit)

        with self.subTest(fault='swapped supply pins'):
            faulty_kit = kit.parent/'swapped supply pins'/kit.name
            shutil.copytree(kit, faulty_kit)
            faulty_config = tcl_config(faulty_kit)
            faulty_config['VDD_PIN'], faulty_config['GND_PIN'] = (
                faulty_config['GND_PIN'], faulty_config['VDD_PIN'])
            with self.assertRaisesRegex(AssertionError, 'Configured supply pin roles'):
                self.assert_platform(faulty_kit, faulty_config)

        pdn = Path(config['PDN_CFG']).read_text()
        power_connection, = (line for line in pdn.splitlines()
                             if line.startswith('add_global_connection -net VDD '))
        for fault, replacement in (
            ('wrong power role', power_connection.removesuffix('-power') + '-ground'),
            ('duplicate power connection', f'{power_connection}\n{power_connection}'),
        ):
            with self.subTest(fault=fault):
                faulty_kit = kit.parent/fault/kit.name
                shutil.copytree(kit, faulty_kit)
                faulty_config = tcl_config(faulty_kit)
                Path(faulty_config['PDN_CFG']).write_text(pdn.replace(power_connection, replacement, 1))
                with self.assertRaisesRegex(AssertionError, 'PDN supply connections'):
                    self.assert_platform(faulty_kit, faulty_config)

        original_bytes = early.read_bytes()
        early.unlink()
        with self.assertRaisesRegex(LibraryError, 'missing library file'):
            generate.timing_views(kit, config)
        if use_pinned:
            rejected = self.pinned(kit)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn(early.name + "' does not exist", rejected.stderr)

        early.write_bytes(late.read_bytes())
        with self.assertRaisesRegex(LibraryError, 'Liberty file identity'):
            generate.timing_views(kit, config)
        early.write_bytes(original_bytes)

        scl = kit/generate.CONFIG_DIR/config['STD_CELL_LIBRARY']/'config.tcl'
        settings = scl.read_text()
        swapped = settings.replace(early.name, '@early@').replace(late.name, early.name)
        scl.write_text(swapped.replace('@early@', late.name))
        with self.assertRaisesRegex(LibraryError, 'early/late Liberty binding'):
            generate.timing_views(kit, tcl_config(kit))
        if use_pinned:
            parsed = self.pinned(kit)
            self.assertEqual(parsed.returncode, 0, parsed.stderr)
            with self.assertRaisesRegex(LibraryError, 'early/late Liberty binding'):
                generate.timing_views(kit, json.loads(parsed.stdout))

        for name in ('sram.power.lib', early.name):
            with self.subTest(power_view=name):
                path = early.with_name(name)
                path.write_text('library (example) { cell (macro) { '
                                'ff (IQ, IQN) { next_state : "IQ"; } } }')
                power_config = dict(config, LIB={**config['LIB'],
                                                config['DEFAULT_CORNER']: [str(path), str(late)]})
                with self.assertRaisesRegex(LibraryError, 'SRAM power-only Liberty'):
                    generate.timing_views(kit, power_config)
        early.write_bytes(original_bytes)

    def test_shared_view_release_cannot_supply_a_pair(self):
        kit = Path(self.enterContext(tempfile.TemporaryDirectory()))
        file_inventory(kit/LIBERTY_PATH)
        generate.install(kit)
        with self.assertRaisesRegex(ValueError, 'requires the paired minimum and maximum'):
            tcl_config(kit)
        with self.assertRaisesRegex(LibraryError, 'requires the paired minimum and maximum'):
            generate.timing_views(kit, {})
