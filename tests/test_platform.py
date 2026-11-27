# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Portable platform contracts and deliberately corrupted inputs; no EDA tools."""
import json
import re
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from generators.digital.library import LIBERTY_PATH, read
from tests.library_fixture import file_inventory
from generators.digital.platform.generate import config, generate, install
from generators.digital.platform.routing import layer_map, nominal_rc, scripts
from generators.digital.stdcells.generate import ALL_NAMES, FILLERS, build, topology
from generators.digital.stdcells.architecture import load
from generators.digital.stdcells.lef import SITE
from generators.digital.platform import choices
from generators.digital.rcx.generate import generate as rcx
from generators.digital.techlef.generate import generate as techlef
from generators.pcells.tapvia import Inputs, ROOT
from checks.digital.platform import fixture, rc


def parse_config(text):
    result = {}
    for line in text.splitlines():
        if not line or line.startswith('#'):
            continue
        key, value = line.removeprefix('export ').split(' = ', 1)
        if key in result:
            raise ValueError('Duplicate platform setting')
        result[key] = value
    return result


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        file_inventory(self.root/LIBERTY_PATH)
        self.libraries = read(self.root/LIBERTY_PATH)

    def test_config_contract(self):
        settings = parse_config(config(libraries=self.libraries))
        self.assertEqual(settings['PLACE_SITE'], SITE)
        self.assertEqual(settings['TAP_CELL_NAME'], choices.TAP_MASTER)
        self.assertEqual(tuple(Path(path).stem for path in settings['GDS_FILES'].split()), ALL_NAMES)
        self.assertTrue(settings['LIB_FILES'].endswith('/recorded-tt-default.lib'))
        self.assertEqual(settings['DONT_USE_CELLS'], 'SDFF_X1')
        metals = [r['layer'] for r in Inputs().stack if r.get('layer','').startswith('metal')]
        self.assertEqual(settings['MIN_ROUTING_LAYER'], metals[1])
        self.assertEqual(settings['MAX_ROUTING_LAYER'], metals[-1])
        self.assertTrue(all(not Path(value).is_absolute() for value in settings.values()))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            parse_config(config(libraries=self.libraries)+'export PLACE_SITE = missing\n')

    def test_generated_files_and_determinism(self):
        with tempfile.TemporaryDirectory() as directory:
            output = generate(directory, libraries=self.libraries)
            expected = scripts('recorded-tt-default.lib')
            self.assertEqual((output/'config.mk').read_text(), config(libraries=self.libraries))
            for name, text in expected.items():
                self.assertEqual((output/name).read_text(), text)
            self.assertEqual(json.loads((output/'def-gds-map.json').read_text()), layer_map(techlef()))
            before = {p.name:p.read_bytes() for p in output.iterdir()}
            generate(directory, libraries=self.libraries)
            self.assertEqual(before, {p.name:p.read_bytes() for p in output.iterdir()})

    def test_layer_map_refuses_unknown_or_missing_layers(self):
        for text in ('', 'LAYER invented\n'):
            with self.assertRaises(ValueError):
                layer_map(text)

    def test_rc_delegation(self):
        self.assertEqual(nominal_rc(), rcx())
        with patch('generators.digital.rcx.generate.generate', return_value='delegated') as call:
            self.assertEqual(nominal_rc(Path('chosen')), 'delegated')
            call.assert_called_once_with(Path('chosen/tech'))

    def test_installed_rc_describes_its_wire_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            install(directory, libraries=self.libraries)
            text = (Path(directory)/'libs.tech/openroad/rc.tcl').read_text()
        self.assertEqual(text, rcx())
        header = '\n'.join(line for line in text.splitlines() if line.startswith('#'))
        for phrase in ('area plus fringe', 'kit field solver', 'Minimum-width isolated wire',
                       'full plane at the next conductor below', 'open above'):
            self.assertIn(phrase, header)

    def test_tap_contract_and_capacity(self):
        i, arch = Inputs(), load()
        logic = fixture.LOGIC
        self.assertEqual(set(logic), set(ALL_NAMES)-set(FILLERS)-{choices.TAP_MASTER})
        tap = build(choices.TAP_MASTER)
        site = arch['site_pitch_nm']/float(i.dbu_nm)
        self.assertEqual(sum(fixture.BATCHES, ()), logic)
        for batch in fixture.BATCHES:
            used, rows = 0, 1
            for name in batch:
                cell = build(name)
                self.assertLessEqual(cell.width, i.rule('PRJ.WELL.TAP.1'))
                width = cell.width+tap.width
                self.assertEqual(width % site, 0)
                if used+width > choices.CORE_SITES*site:
                    rows += 1
                    used = 0
                used += width
            self.assertLessEqual(rows, choices.usable_rows())

    def assert_fixture_connections(self, text, masters):
        bus = re.search(r'^module [^\n]*\boutput (\[\d+:\d+\]) q\b', text, re.M)
        self.assertIsNotNone(bus, 'Missing q bus range in module header')
        self.assertEqual(bus[1], f'[{len(masters) - 1}:0]', 'q bus range')

        instances = re.findall(r'^[ \t]*(?!module\b)(\w+)[ \t]+(\w+)[ \t]*\((.*)\);$',
                               text, re.M)
        self.assertCountEqual([(master, instance) for master, instance, _ in instances],
                              [(master, f'cell_{index:02d}') for index, master in enumerate(masters)])
        for master, instance, connections in instances:
            index = int(instance.removeprefix('cell_'))
            # Topology lists the inputs, then the output, then the two supplies.
            *inputs, output = topology(master)[0][:-2]
            ports = re.findall(r'\.(\w+)\(([^()]*)\)', connections)
            connected_pins = {pin for pin, _ in ports}
            for pin in inputs:
                self.assertIn(pin, connected_pins, f'{master} {instance} input {pin}')
            output_nets = [net.strip() for pin, net in ports if pin == output]
            bit = f'q[{index}]'
            self.assertEqual(output_nets, [bit], f'{master} {instance}.{output} must drive {bit} once')

    def test_fixture_all_pins_and_masters(self):
        text = fixture.generate()
        self.assertEqual(text, fixture.generate())
        self.assert_fixture_connections(text, fixture.LOGIC)
        for index, batch in enumerate(fixture.BATCHES):
            with self.subTest(batch=index):
                text = fixture.generate(batch)
                self.assertEqual(text, fixture.generate(batch))
                self.assert_fixture_connections(text, batch)

    def test_fixture_rejects_wrong_output_bit_and_bus_range(self):
        text = fixture.generate()
        self.assert_fixture_connections(text, fixture.LOGIC)
        redirected = text.replace('.Y(q[1])', '.Y(q[0])', 1)
        with self.assertRaisesRegex(AssertionError, r'NAND2_X1 cell_01\.Y must drive q\[1\] once'):
            self.assert_fixture_connections(redirected, fixture.LOGIC)
        last = len(fixture.LOGIC) - 1
        shortened = text.replace(f'output [{last}:0] q', f'output [{last - 1}:0] q', 1)
        with self.assertRaisesRegex(AssertionError, 'q bus range'):
            self.assert_fixture_connections(shortened, fixture.LOGIC)

    def test_track_and_pdn_sources(self):
        texts = scripts('recorded-tt-default.lib')
        i = Inputs()
        grid_um = float(i.grid*i.dbu_nm)/1000
        self.assertIn('-x_offset '+str(grid_um), texts['tracks.tcl'])
        self.assertIn('-y_offset '+str(grid_um), texts['tracks.tcl'])
        self.assertIn('getLayers', texts['tracks.tcl'])
        self.assertIn('getSiteCount', texts['tapcell.tcl'])
        self.assertIn('Cell wider than tap-distance contract', texts['tapcell.tcl'])
        self.assertIn('check_placement -verbose', texts['route.tcl'])
        self.assertNotIn('filler_placement', '\n'.join(texts.values()))
        self.assertNotIn('clock_tree_synthesis', '\n'.join(texts.values()))


class ReceiptTests(unittest.TestCase):
    def result(self,text,code=0):
        from subprocess import CompletedProcess
        return CompletedProcess(['openroad'],code,text,'')

    def test_power_connectivity_requires_both_receipts_and_clean_diagnostics(self):
        from checks.digital.platform.check import route_diagnostics
        text = ''.join(f'[INFO PSM-0040] All shapes on net {n} are connected.\nPOWER_GRID_OK {n}\n'
                       for n in ('VDD', 'VSS'))
        self.assertEqual(route_diagnostics(self.result(text)), 2)
        for bad in (text+'[WARNING other] unexplained\n', text+text,
                    text.replace('POWER_GRID_OK VDD\n', ''),
                    text.replace('[INFO PSM-0040] All shapes on net VSS are connected.\n', ''),
                    text+'[ERROR PSM-0025] VDD does not contain any terminals\n',
                    text+'Failed to load tclreadline.tcl\n'):
            with self.subTest(text=bad), self.assertRaises(AssertionError):
                route_diagnostics(self.result(bad))
        with self.assertRaises(AssertionError):
            route_diagnostics(self.result(text, 1))

    def test_limits_follow_measured_routing_coverage(self):
        from checks.digital.platform.check import routing_coverage
        from models.fit.limits import platform_lines
        observed=fixture.routing_layers()
        routing_coverage(observed)
        metals,cuts=observed['routing_metals_used'],observed['routing_cuts_used']
        sentence=f'The fixture uses {metals[0]} through {metals[-1]} and {cuts[0]} through {cuts[-1]} for routing'
        self.assertIn(sentence,platform_lines())
        for key in observed:
            with self.assertRaisesRegex(AssertionError,'Documented routing coverage differs'):
                routing_coverage({**observed,key:observed[key][:-1]})
        changed=dict(routing_metals_used=['metal1','metal5'],routing_cuts_used=['via1','via4'])
        with patch.object(fixture,'routing_layers',return_value=changed):
            routing_coverage(changed)
            self.assertIn('The fixture uses metal1 through metal5 and via1 through via4 for routing',platform_lines())

    def test_power_def_readback_changes_only_input_for_control(self):
        from checks.digital.platform.check import power_grid_readback
        pdk=Path('kit')
        baseline=power_grid_readback(pdk,'pdn.def')
        self.assertIn('read_def pdn.def',baseline)
        self.assertEqual(baseline.replace('pdn.def','disconnected.def'),
                         power_grid_readback(pdk,'disconnected.def'))
        self.assertIn('check_power_grid -net $net',baseline)
        self.assertIn('POWER_GRID_OK $net',baseline)

    def test_power_control_requires_clean_baseline_and_disconnection_verdicts(self):
        from checks.digital.platform import check
        good=''.join(f'[INFO PSM-0040] All shapes on net {n} are connected.\nPOWER_GRID_OK {n}\n'
                     for n in ('VDD','VSS'))
        broken=''.join(f'[ERROR PSM-0069] Check connectivity failed on {n}.\nDISCONNECTED {n} PSM-0069\n'
                       for n in ('VDD','VSS'))
        with tempfile.TemporaryDirectory() as directory:
            out=Path(directory)
            (out/'pdn.def').write_text('SPECIALNETS 2 ;\n   NEW metal1 0 + SHAPE STRIPE ( 0 0 ) VIA1_X\nEND SPECIALNETS\n')
            for baseline in (self.result(good),self.result(''),self.result(broken),self.result(good,1)):
                counts={}
                with patch.object(check,'native',side_effect=[baseline,self.result(broken)]) as native:
                    if baseline.stdout==good and baseline.returncode==0:
                        check.power_grid_control(out,Path('kit'),counts)
                        self.assertEqual(counts['power_grid_readback_checks_passed'],2)
                        self.assertEqual(counts['power_grid_disconnection_controls'],2)
                        self.assertEqual(counts['removed_power_via1_instances'], 1)
                        self.assertEqual(native.call_count,2)
                    else:
                        with self.assertRaises(AssertionError):
                            check.power_grid_control(out,Path('kit'),counts)
                        self.assertEqual(native.call_count,1)

            for net in ('VDD', 'VSS'):
                tool_connected = f'[INFO PSM-0040] All shapes on net {net} are connected.'
                script_connected = f'POWER_GRID_OK {net}'
                tool_disconnected = f'[ERROR PSM-0069] Check connectivity failed on {net}.'
                script_disconnected = f'DISCONNECTED {net} PSM-0069'
                for reason, verdict, log in (
                    ('conflicting', tool_connected, broken + tool_connected + '\n'),
                    ('conflicting', script_connected, broken + script_connected + '\n'),
                    ('repeated', tool_disconnected, broken + tool_disconnected + '\n'),
                    ('repeated', script_disconnected, broken + script_disconnected + '\n'),
                    ('missing', tool_disconnected, broken.replace(tool_disconnected + '\n', '')),
                    ('missing', script_disconnected, broken.replace(script_disconnected + '\n', '')),
                ):
                    with self.subTest(net=net, reason=reason, verdict=verdict):
                        counts = {}
                        with (patch.object(check, 'native', side_effect=[self.result(good), self.result(log)]),
                              self.assertRaises(AssertionError) as error):
                            check.power_grid_control(out, Path('kit'), counts)
                        self.assertIn(net, str(error.exception))
                        self.assertIn(reason, str(error.exception))
                        self.assertIn(verdict, str(error.exception))
                        self.assertEqual(counts, {'power_grid_readback_checks_passed': 2})

            counts = {}
            with (patch.object(check, 'native', side_effect=[self.result(good), self.result(broken, 1)]),
                  self.assertRaisesRegex(AssertionError, 'Disconnected-grid control did not finish')):
                check.power_grid_control(out, Path('kit'), counts)
            self.assertEqual(counts, {'power_grid_readback_checks_passed': 2})

    def test_missing_digital_tool_is_not_a_pass(self):
        from checks.digital.platform.check import run
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdk = root/'build/pdk'
            file_inventory(pdk/LIBERTY_PATH)
            rc_file = pdk/'libs.tech/openroad/rc.tcl'
            rc_file.parent.mkdir(parents=True)
            rc_file.touch()
            with (patch('checks.digital.platform.check.ROOT', root),
                  patch('checks.digital.platform.check.os.access', return_value=False),
                  patch('checks.digital.platform.check.executable', return_value=Path('missing')),
                  self.assertRaisesRegex(FileNotFoundError, 'missing digital tool')):
                run(Path('unused'))

    def test_wrong_tracks_changes_database_offsets_only(self):
        from checks.digital.platform.check import wrong_tracks
        text = scripts('recorded-tt-default.lib')['tracks.tcl']
        mutated = wrong_tracks(text)
        self.assertTrue(mutated.startswith(text))
        for axis in ('X','Y'):
            self.assertIn('addGridPattern'+axis+' [expr {$origin+1}] $count $step',mutated)
        self.assertNotIn('dbWire',mutated)
        self.assertNotIn('dbBPin',mutated)


# This literal table is the reviewed project policy, independent of the generator.
RECORDED_CHOICES = {
    'CORE_SITES': 200, 'CORE_ROWS': 18, 'MARGIN_SITES': 20, 'MARGIN_ROWS': 3,
    'STRAP_WIDTHS': 2, 'STRAP_PITCH_ROWS': 4, 'STRAP_SPACING_ROWS': 1,
    'STRAP_OFFSET_ROWS': (0.5, 1), 'STRAP_METAL_INDICES': (2, 3),
    'TRACK_OFFSET_GRID_STEPS': 1, 'SIGNAL_METAL_INDICES': (1, 9),
    'TAP_MASTER': 'TAPCELL_X1', 'SYNTH_DONT_USE': ('SDFF_X1',),
    'CRITICAL_NETS_PERCENTAGE': 0, 'ROUTE_VIA_PREFIX': 'ZPDK45_ROUTE_VIA_',
}


class DerivedPlatformTests(unittest.TestCase):
    """Compute expectations from source data, never from platform helpers."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        file_inventory(root/LIBERTY_PATH)
        self.libraries = read(root/LIBERTY_PATH)
        self.texts = scripts(self.libraries.path('tt').name)
        self.arch = json.loads((ROOT/'generators/digital/stdcells/architecture.json').read_text(),
                               parse_float=Decimal)
        self.rules = {r['id']: Decimal(str(r['value'])) for r in
                      json.loads((ROOT/'tech/rules.json').read_text())['rules']
                      if isinstance(r['value'], (int, float))}
        self.layers = json.loads((ROOT/'tech/layers.json').read_text(), parse_float=Decimal)
        stack = json.loads((ROOT/'tech/stack.json').read_text())['rows']
        self.metals = [r['layer'] for r in stack if r.get('layer', '').startswith('metal')]
        self.lef = techlef()
        self.routing = {name: body for name, body in re.findall(
            r'^LAYER (\w+)\n(.*?)^END \1$', self.lef, re.M | re.S)
            if 'TYPE ROUTING ;' in body}

    def command(self, filename, prefix):
        lines = [line for line in self.texts[filename].splitlines() if line.startswith(prefix)]
        self.assertEqual(len(lines), 1, prefix)
        return lines[0]

    def number(self, text, flag):
        return Decimal(re.search(r'(?<!\S)'+re.escape(flag)+r' (\S+)', text)[1])

    def test_recorded_choices(self):
        actual = {name: value for name, value in vars(choices).items() if name.isupper()}
        self.assertEqual(actual, RECORDED_CHOICES)

    def test_die_core_rows_and_orientation(self):
        c = RECORDED_CHOICES
        pitch = self.arch['site_pitch_nm']/1000
        height = self.arch['row_height_nm']/1000
        x, y = c['MARGIN_SITES']*pitch, c['MARGIN_ROWS']*height
        w, h = c['CORE_SITES']*pitch, c['CORE_ROWS']*height
        line = self.command('floorplan.tcl', 'initialize_floorplan ')
        self.assertIn('-site '+SITE+' ', line)
        for flag, expected in [('die_area', (0, 0, w+2*x, h+2*y)),
                               ('core_area', (x, y, x+w, y+h))]:
            actual = tuple(Decimal(n) for n in re.search('-'+flag+r' \{([^}]+)\}', line)[1].split())
            self.assertEqual(actual, expected)
        normal = 'R'+str(0)
        self.assertIn('if {[$row getOrient] ne "'+normal+'"} {odb::dbRow_destroy $row}',
                      self.texts['floorplan.tcl'])
        # Count the unmirrored members of the alternating row sequence.
        expected_rows = len(range(0, c['CORE_ROWS'], 2))
        self.assertEqual(choices.usable_rows(), expected_rows)
        self.assertIn(f'getRows]] != {expected_rows}', self.texts['floorplan.tcl'])
        for instance in ('inst', 'tap'):
            self.assertIn(f'${instance} setOrient [$row getOrient]', self.texts['tapcell.tcl'])

    def test_straps_followpins_terminals_and_connections(self):
        c = RECORDED_CHOICES
        height = self.arch['row_height_nm']/1000
        straps = [self.metals[n] for n in c['STRAP_METAL_INDICES']]
        for layer, offset in zip(straps, c['STRAP_OFFSET_ROWS']):
            line = self.command('pdn.tcl', f'add_pdn_stripe -grid core -layer {layer} ')
            for flag, expected in {
                '-width': c['STRAP_WIDTHS']*self.rules[layer.upper()+'.1']/1000,
                '-pitch': c['STRAP_PITCH_ROWS']*height,
                '-spacing': c['STRAP_SPACING_ROWS']*height,
                '-offset': Decimal(str(offset))*height,
            }.items():
                self.assertEqual(self.number(line, flag), expected, (layer, flag))
        # Independently find the transverse extents of the fixed LEF stack vias.
        heights = []
        for name, body in re.findall(r'^VIA (VIA[1-3]_[HV])\n(.*?)^END \1$', self.lef, re.M | re.S):
            for coords in re.findall(r'RECT ([^;]+) ;', body):
                x1, y1, x2, y2 = map(Decimal, coords.split())
                heights.append(y2-y1)
        grid = self.rules['GRID.1']/1000000  # pm to um
        rail = (max(heights)/grid).to_integral_value(rounding='ROUND_CEILING')*grid
        line = self.command('pdn.tcl', f'add_pdn_stripe -grid core -layer {self.metals[0]} ')
        self.assertEqual(self.number(line, '-width'), rail)
        self.assertTrue(line.endswith(' -followpins'))
        self.assertEqual(self.command('pdn.tcl', 'define_pdn_grid '),
                         f'define_pdn_grid -name core -voltage_domains {{CORE}} -pins {{{straps[-1]}}}')
        connects = [line for line in self.texts['pdn.tcl'].splitlines() if line.startswith('add_pdn_connect ')]
        self.assertEqual(connects, [f'add_pdn_connect -grid core -layers {{{bottom} {straps[-1]}}}'
                                    for bottom in (self.metals[0], straps[0])])
        self.assertEqual(self.texts['pdn.tcl'].count('add_pdn_stripe '), 3)

    def test_tap_distance_from_rule_in_database_units(self):
        limit = self.rules['PRJ.WELL.TAP.1']/self.layers['database_unit_nm']['value']
        actual = re.search(r'if \{\$width > (\d+)\}', self.texts['tapcell.tcl'])
        self.assertEqual(Decimal(actual[1]), limit)
        self.assertIn('findMaster '+RECORDED_CHOICES['TAP_MASTER'], self.texts['tapcell.tcl'])

    def test_pin_directions_and_shared_routing_range(self):
        first, last = RECORDED_CHOICES['SIGNAL_METAL_INDICES']
        allowed = self.metals[first:last+1]
        expected = [next(layer for layer in allowed if f'DIRECTION {direction} ;' in self.routing[layer])
                    for direction in ('HORIZONTAL', 'VERTICAL')]
        self.assertEqual(self.command('route.tcl', 'place_pins '),
                         f'place_pins -hor_layers {expected[0]} -ver_layers {expected[1]}')
        self.assertEqual(self.command('tracks.tcl', 'set_routing_layers '),
                         f'set_routing_layers -signal {allowed[0]}-{allowed[-1]} -clock {allowed[0]}-{allowed[-1]}')
        settings = parse_config(config(libraries=self.libraries))
        self.assertEqual(settings['MIN_ROUTING_LAYER'], allowed[0])
        self.assertEqual(settings['MAX_ROUTING_LAYER'], allowed[-1])

    def test_pin_layers_follow_changed_lef_directions(self):
        from generators.digital.techlef import generate as module
        direction = 'VERTICAL' if module.METAL1_DIRECTION == 'HORIZONTAL' else 'HORIZONTAL'
        with patch.object(module, 'METAL1_DIRECTION', direction):
            self.setUp()
            self.test_pin_directions_and_shared_routing_range()

    def test_track_pitch_delegates_to_lef_and_offset_is_recorded(self):
        # make_tracks with no pitch overrides inherits each LEF PITCH.
        # Check the whole command so a new override cannot evade this oracle.
        lines = [line.strip() for line in self.texts['tracks.tcl'].splitlines() if 'make_tracks ' in line]
        self.assertEqual(len(lines), 1)
        grid = self.rules['GRID.1']/1000000
        offset = RECORDED_CHOICES['TRACK_OFFSET_GRID_STEPS']*grid
        self.assertEqual(lines[0].split(), ['make_tracks', '[$layer', 'getName]',
                         '-x_offset', str(offset), '-y_offset', str(offset)])
        self.assertIn('foreach layer [[[ord::get_db] getTech] getLayers]', self.texts['tracks.tcl'])
        self.assertIn('if {[$layer getType] eq "ROUTING"}', self.texts['tracks.tcl'])
        for layer, body in self.routing.items():
            pitch = Decimal(re.search(r'PITCH (\S+) ;', body)[1])
            expected = (self.rules[layer.upper()+'.1']+self.rules[layer.upper()+'.2'])/1000
            self.assertEqual(pitch, expected)
