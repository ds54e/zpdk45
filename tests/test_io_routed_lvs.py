# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the public routed report and ordered device evidence without EDA."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.io import routed_prototype
from checks.lvs.io_routed import check
from generators.klayout import pdk, release
from models.fit import limits
from tools import zpdk45_lvs as cli


PORTS = ('D', 'G', 'S', 'B')
IO = {'nfet_thkox', 'pfet_thkox'}
UNIT = ('nfet_thkox', 2000, 360, 1, 1, *PORTS)
MATCH = b"""\
Subcircuit summary:
Circuit 1: TOP |Circuit 2: TOP
Number of devices: 1 |Number of devices: 1
Netlists match uniquely.
Subcircuit pins:
Circuit 1: TOP |Circuit 2: TOP
Cell pin lists are equivalent.
Device classes TOP and TOP are equivalent.
Final result: Circuits match uniquely.
.
"""


class RoutedPEXReportTests(unittest.TestCase):
    report = dict(rc_corner='typ', stack_corner='typ', layout_sha256='layout-digest',
                  reference_sha256='reference-digest', pins=list(routed_prototype.PINS['IO_DOWN']),
                  field_references=routed_prototype.assignments('IO_DOWN'),
                  junction_capacitor_count=0, sections=1)

    def run_pex_with_stderr(self, stderr):
        result = subprocess.CompletedProcess([], 0, stdout='', stderr=stderr)
        with (patch.object(routed_prototype, 'command', return_value=result),
              patch.object(routed_prototype.thkox, 'digest', side_effect=['layout-digest', 'reference-digest'])):
            return routed_prototype.run_pex(Path('io.gds'), Path('io.cdl'), 'IO_DOWN',
                                            Path('io.spice'), 'typ', Path('sections'))

    def test_plain_json_report(self):
        self.assertEqual(self.run_pex_with_stderr(' \n' + json.dumps(self.report, indent=2) + '\n'), self.report)

    def test_polyres_notices_before_json_report(self):
        for count in (1, 2):
            with self.subTest(count=count):
                stderr = (cli.POLYRES_NOTICE + '\n') * count + json.dumps(self.report) + '\n'
                self.assertEqual(self.run_pex_with_stderr(stderr), self.report)

    def test_invalid_stderr_fails_closed(self):
        payload = json.dumps(self.report)
        notice = cli.POLYRES_NOTICE + '\n'
        for stderr in ('unexpected\n' + payload, notice + 'unexpected\n' + payload,
                       cli.POLYRES_NOTICE + ' extra\n' + payload, cli.POLYRES_NOTICE + payload,
                       payload + '\ntrailing junk', payload + '\n' + notice, payload + '\n' + payload,
                       '', notice, notice + payload[:-1], '{"sections":}', '{"sections": NaN}', '[]', 'null'):
            with self.subTest(stderr=stderr), self.assertRaises(ValueError):
                self.run_pex_with_stderr(stderr)


class RoutedIOReportTests(unittest.TestCase):
    def test_early_checkout_selects_kit_1_3_from_kit_1_5(self):
        with TemporaryDirectory() as directory:
            checkout = Path(directory)
            tech = checkout/'tech'
            tech.mkdir()
            marker = tech/'kit.json'
            marker.write_text(json.dumps(release.read(release.ROOT/'tech/kit.json') | {
                'version': '1.5', 'selectable_versions': ['1.4', '1.5']}))

            check.select_early_checkout(checkout)
            self.assertEqual(release.kit_version(tech), (1, 3))

            marker.write_text(json.dumps(release.read(marker) | {'version': '1.5'}))
            with self.assertRaisesRegex(ValueError, r"Kit version '1\.5' is unavailable\. Select 1\.3 or 1\.4\."):
                release.kit_version(tech)

    def test_kit_1_3_limits_keep_ac_and_omit_routed_io(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copytree(release.ROOT/'tech', root/'tech')
            for name in ('checks', 'devices', 'docs', 'env', 'examples', 'generators',
                         'liberty', 'models', 'sources', 'sram', 'NOTICE'):
                (root/name).symlink_to(release.ROOT/name)
            marker = root/'tech/kit.json'
            marker.write_text(json.dumps(release.read(marker) | {
                'version': '1.3', 'selectable_versions': ['1.3', '1.4']}))
            page = limits.render(root)
        self.assertIn('### Thick-oxide loaded AC in release 1.3', page)
        self.assertNotIn('Kit 1.4', page)
        self.assertNotIn('### Wire extraction for thick-oxide IO units', page)
        self.assertNotIn('The source tree includes ', page)

    def test_layout_records_supply_the_ordered_tuple(self):
        net = ' '.join(f'net({i} name({pin})) pin({i} name({pin}))'
                       for i, pin in enumerate(PORTS, 1))
        terminals = ' '.join(f'terminal({pin} {i})' for i, pin in enumerate(PORTS, 1))
        params = ' '.join(f'param({key} {value})'
                          for key, value in zip(('W', 'L', 'NF', 'M'), UNIT[1:5]))
        cls = "class(nfet_thkox '' " + ' '.join(
            [f'param({key} 1 0)' for key in ('W', 'L', 'NF', 'M')]
            + [f'terminal({pin})' for pin in PORTS]) + ')'
        raw = ('#%lvsdb-klayout\nlayout(top(TOP) unit(0.0005) ' + cls
               + f' circuit(TOP {net} device(1 nfet_thkox name(MOS1) {params} {terminals})))\n')
        with TemporaryDirectory() as directory:
            path = Path(directory)/'layout.lvsdb'
            path.write_text(raw)
            spice = cli.extracted_spice(path, 'TOP', include_io=True)
            rows, ports = cli.ordered_spice_devices(spice, 'TOP', cli.ROOT)
            self.assertEqual(rows, [UNIT])
            self.assertEqual(ports, list(PORTS))
            for damaged in (raw.replace('0.0005', '0.001'),
                            raw.replace(cls, ''),
                            raw.replace(cls, cls + ' ' + cls),
                            raw.replace('terminal(D 1)', 'terminal(D 1) terminal(D 1)'),
                            raw.replace('param(L 360)', 'param(L 365)'),
                            raw.replace('pin(2 name(G))', 'pin(1 name(G))')):
                path.write_text(damaged)
                with self.subTest(damaged=damaged), self.assertRaises(ValueError):
                    cli.extracted_spice(path, 'TOP', include_io=True)
            for key in ('NF', 'M'):
                path.write_text(raw.replace(f'param({key} 1)', f'param({key} 2)'))
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, f'EXTRACTION_PARAMETER_RANGE: {key}$'):
                    cli.extracted_spice(path, 'TOP', include_io=True)

    def test_ordered_inventory_controls_the_verdict(self):
        def compare(unit):
            return cli.routed_comparison(MATCH, 'TOP', layout=([UNIT], PORTS),
                                         reference=([unit], PORTS), io_classes=IO)

        raw, verdict = compare(UNIT)
        self.assertEqual(cli.read_netgen_report(raw, 'TOP'), verdict)
        self.assertTrue(verdict['matches'])
        swapped = (*UNIT[:5], 'S', 'G', 'D', 'B')
        self.assertTrue(cli.read_netgen_report(MATCH, 'TOP', native=True)['matches'])
        for device in (swapped, (*UNIT[:5], 'D', 'G', 'B', 'S'),
                       ('nfet_core', *UNIT[1:]), (UNIT[0], UNIT[1]+5, *UNIT[2:])):
            with self.subTest(device=device):
                raw, verdict = compare(device)
                self.assertFalse(verdict['matches'])
                self.assertFalse(verdict['ordered_matches'])
                self.assertEqual(cli.read_netgen_report(raw, 'TOP'), verdict)
        with self.assertRaisesRegex(ValueError, 'COUNTS_DIFFER_FROM_EXTRACTION'):
            cli.routed_comparison(MATCH, 'TOP', layout=([UNIT, UNIT], PORTS),
                                  reference=([UNIT], PORTS), io_classes=IO)

    def test_net_mapping_is_shared_with_thin_mos(self):
        thin = ('nfet_core', 2000, 360, 1, 2, 'D', 'G', 'COMMON', 'B')
        drawn = [(*UNIT[:7], 'COMMON', 'B'), thin]
        reference = [(*UNIT[:7], 'LOCAL', 'B'), (*thin[:5], 'LOCAL', 'G', 'D', 'B')]
        ports = ('D', 'G', 'B')
        self.assertTrue(cli.ordered_mos_match(drawn, reference[::-1], (ports, ports), IO))
        # Both nets have plausible names. They cannot both map to COMMON.
        reference[1] = (*thin[:5], 'OTHER', 'G', 'D', 'B')
        self.assertFalse(cli.ordered_mos_match(drawn, reference, (ports, ports), IO))

    def test_ambiguous_internal_nets_use_one_exact_mapping(self):
        def circuit(cycles):
            return [(*UNIT[:5], nodes[index-1], 'G', name, 'B')
                    for nodes in cycles for index, name in enumerate(nodes)]

        drawn = circuit([('a', 'b', 'c', 'd', 'e', 'f')])
        ports = (('G', 'B'), ('G', 'B'))
        self.assertTrue(cli.ordered_mos_match(drawn, circuit([tuple('fedcba')]), ports, IO))
        self.assertFalse(cli.ordered_mos_match(drawn, circuit([tuple('abc'), tuple('def')]), ports, IO))

    def test_native_report_declines_corrupted_records(self):
        for raw in (
            MATCH[:-2],
            MATCH.replace(b'Circuit 2: TOP', b'Circuit 2: OTHER', 1),
            MATCH.replace(b'Number of devices: 1', b'Number of devices: 0'),
            MATCH.replace(b'Number of devices: 1 |Number of devices: 1\n', b'', 1),
            MATCH.replace(b'Subcircuit pins:', b'Subcircuit summary:', 1),
            MATCH.replace(b'Circuit 1: TOP |Circuit 2: TOP\n',
                          b'Circuit 1: TOP |Circuit 2: TOP\n'*2, 1),
            MATCH + b'ZPDK45 ordered MOS: MATCH\n',
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                cli.read_netgen_report(raw, 'TOP', native=True, expect_ordered=True)

    def test_pinned_symmetry_record_for_parallel_units(self):
        raw = MATCH.replace(b'Netlists match uniquely.', b'Netlists match with 1 symmetry.')
        raw = raw.replace(b'Number of devices: 1', b'Number of devices: 2')
        with self.assertRaisesRegex(ValueError, 'CONTRADICTORY_MATCH'):
            cli.routed_comparison(raw, 'TOP')
        report, verdict = cli.routed_comparison(raw, 'TOP', layout=([UNIT, UNIT], PORTS),
                                                reference=([UNIT, UNIT], PORTS), io_classes=IO)
        self.assertTrue(verdict['matches'])
        self.assertEqual(cli.read_netgen_report(report, 'TOP'), verdict)
        with self.assertRaisesRegex(ValueError, 'CONTRADICTORY_MATCH'):
            cli.read_netgen_report(report.replace(b'1 symmetry.', b'2 symmetry.'), 'TOP')

    def test_public_exit_and_report_follow_both_verdicts(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            kit = work/'kit'
            pdk.install_inputs(kit, release.Projection(selected=(1, 4)))
            pdk.install_netgen_setups(kit, kit/'tech')
            layout, source, report = (work/name for name in ('unit.gds', 'unit.cdl', 'comparison.rpt'))
            layout.touch()
            spine = '.subckt TOP D G S B\nM1 {} nfet_thkox W=1000n L=180n NF=1 M=1\n.ends TOP\n'
            drawn = spine.format('D G S B')
            version = cli.validate_manifest()['tools']['netgen']['version']
            argv = ['--layout', str(layout), '--routed-netlist', str(source),
                    '--cell', 'TOP', '--report', str(report), '--timeout', '2.5']

            def native(command, **kwargs):
                self.assertEqual(kwargs['timeout'], 2.5)
                if len(command) == 2:
                    return subprocess.CompletedProcess(command, 0, f'Netgen {version} compiled test\n', '')
                (kwargs['cwd']/command[-1]).write_bytes(record)
                return subprocess.CompletedProcess(command, status, '', error)

            for marked, expected, terminals, record, status, error in (
                (True, 0, 'D G S B', MATCH, 0, ''),
                (True, 1, 'S G D B', MATCH, 0, ''),
                (True, 2, 'D G S B', MATCH[:-2], 0, ''),
                (True, 2, 'D G S B', MATCH.replace(b'Circuit 2: TOP', b'Circuit 2: OTHER'), 0, ''),
                (True, 2, 'D G S B', MATCH.replace(b'Number of devices: 1', b'Number of devices: 0'), 0, ''),
                (True, 2, 'D G S B', MATCH, 1, ''),
                (True, 2, 'D G S B', MATCH, 0, 'Unexpected setup error\n'),
                (False, 0, 'D G S B', MATCH, 0, 'Legacy setup diagnostic\n'),
            ):
                model = 'nfet_thkox' if marked else 'nfet_core'
                token = 'MARKED' if marked else 'UNMARKED'
                with (self.subTest(marked=marked, expected=expected, terminals=terminals, status=status),
                      patch.dict(os.environ, PDK_ROOT=str(work), PDK=kit.name),
                      patch.object(cli, 'lvs_invoke', return_value=subprocess.CompletedProcess(
                          [], 0, f'ZPDK45_ROUTED_IO_{token}\n', '')) as normalize,
                      patch.object(cli, 'run') as extract,
                      patch.object(cli, 'extracted_spice', return_value=drawn.replace('nfet_thkox', model)),
                      patch.object(cli, 'run_tool', side_effect=native),
                      redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO())):
                    source.write_text(spine.format(terminals).replace('nfet_thkox', model))
                    report.write_bytes(MATCH)
                    self.assertEqual(cli.main(argv), expected)
                    self.assertEqual(normalize.call_args.args[-1], 2.5)
                    self.assertEqual(extract.call_args.kwargs['timeout'], 2.5)
                    if expected == 2:
                        self.assertFalse(report.exists())
                    else:
                        parsed = cli.read_netgen_report(report.read_bytes(), 'TOP')
                        self.assertEqual(parsed['matches'], expected == 0)
                        self.assertEqual(parsed.get('ordered_matches'), expected == 0 if marked else None)


class CDLAndIOSymbolTests(unittest.TestCase):
    def test_builder_preserves_bus_bits_and_single_hex_ports(self):
        from generators.klayout import cdl_builder, netlist_ref

        h_ports = [f'H{i:X}' for i in range(16)]
        header = ', '.join(['A', 'Y', *h_ports])
        verilog = (f'module TOP({header}); input [1:0] A; output [0:1] Y; '
                   f'input {", ".join(h_ports)}; wire [1:0] link; '
                   'LEAF a(.D(link[0]), .G(A[1])); LEAF b(.D(Y[0]), .G(link[0])); '
                   'LEAF c(.D(Y[1]), .G(A[0])); endmodule')
        leaf = '.subckt LEAF D G VDD VSS\nM1 D G VSS VSS nfet_core W=1u L=1u\n.ends LEAF\n'
        cdl = cdl_builder.build(verilog, [leaf], 'TOP')
        ports = ['A[1]', 'A[0]', 'Y[0]', 'Y[1]', *h_ports, 'VDD', 'VSS']
        self.assertEqual(cdl.splitlines()[0].split()[2:], ports)
        spec, ignored = netlist_ref.parse_hierarchical(cdl, 'TOP')
        self.assertEqual(ignored, [])
        self.assertEqual(spec['expected_nets'][:len(ports)], [[p] for p in ports])
        a, b, c = [device['terminals'] for device in spec['devices']]
        self.assertEqual((a['G'], b['G'], c['G']), ('A[1]', a['D'], 'A[0]'))
        self.assertEqual((b['D'], c['D']), ('Y[0]', 'Y[1]'))
        self.assertNotIn(a['D'], ports)
        with self.assertRaisesRegex(ValueError, 'Invalid or duplicate reference label'):
            netlist_ref.parse_hierarchical(cdl.replace('A[1]', 'A[bad]'), 'TOP')

    def test_continued_hierarchy_retains_external_cards(self):
        from generators.klayout import netlist_ref

        with TemporaryDirectory() as directory:
            kit = Path(directory)
            inventory = kit/netlist_ref.SELECTOR_INVENTORY_PATH
            inventory.parent.mkdir(parents=True)
            inventory.write_text(json.dumps({'models.lib': ['tt']}))
            cdl = ('.include\n+ "ordinary;\n+ path.cdl"\n.subckt\n+ TOP D G\n'
                   '* power ports\n  + S B\nX1 (D G ; MOS pair pins\n'
                   '+ S B)\n+ LEAF\n.lib\n+ "user;\n+ path/models.lib"\n+ tt\n.ends TOP\n'
                   '.subckt LEAF D G\n+ S B\nM1 D G S B nfet_core\n+ W=1u L=1u\n.ends LEAF\n')
            definitions, ignored = netlist_ref.subcircuits(cdl, kit=kit)
            self.assertEqual(definitions['top'][1:], (list(PORTS), [['X1', *PORTS, 'LEAF']]))
            self.assertEqual(ignored, ['.include "ordinary; path.cdl"', '.lib "user; path/models.lib" tt'])
            spec, parsed_ignored = netlist_ref.parse_hierarchical(cdl, 'TOP', kit=kit)
            self.assertEqual(spec['devices'][0]['terminals'], dict(zip(PORTS, PORTS)))
            self.assertEqual(parsed_ignored, ignored)
            with self.assertRaisesRegex(ValueError, '^UNSUPPORTED_LIBRARY_SELECTOR$'):
                netlist_ref.parse_hierarchical(cdl.replace('+ tt', '+ wrong'), 'TOP', kit=kit)
        recursive = '.subckt TOP A B\nX1 A B\n+ TOP\n.ends TOP\n'
        with self.assertRaisesRegex(ValueError, '^RECURSIVE_HIERARCHY$'):
            netlist_ref.parse_hierarchical(recursive, 'TOP')
        with self.assertRaisesRegex(ValueError, '^UNSUPPORTED_PARAMETER$'):
            netlist_ref.parse_hierarchical(recursive.replace('+ TOP', '+ TOP\n+ P=1'), 'TOP')

    def test_selector_poison_is_refused_before_ignoring_includes(self):
        from generators.klayout import netlist_ref

        diagnostic = '^ZPDK45 (selector conflict|unsupported mixed Vt)'
        for poison in ('ZPDK45 selector conflict: select only one transistor section',
                       'ZPDK45 unsupported mixed Vt section zpdk45.lib tt'):
            continued = poison.replace('ZPDK45 ', 'ZPDK45\n+ ', 1)
            for card in (f'.include "{poison}"\n', f".INCLUDE\n  + '{continued}'\n"):
                for start, end in (('', '.subckt TOP A B\n.ends TOP\n'),
                                   ('.subckt TOP A B\n', '.ends TOP\n')):
                    cdl = start + card + end
                    with self.subTest(card=card, inside=bool(start)):
                        for read in (netlist_ref.parse, netlist_ref.parse_hierarchical):
                            with self.assertRaisesRegex(ValueError, diagnostic):
                                read(cdl, 'TOP')
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            netlist_ref.subcircuits(cdl)
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            netlist_ref.parse_hierarchical(cdl + '.subckt LEAF A B\n.ends LEAF\n', 'TOP')

    def test_generated_symbols_follow_the_kit_and_io_pin_order(self):
        from generators.io.catalog import CELLS, Direction, Kind
        from generators.symbols import generate, schematic

        with TemporaryDirectory() as directory:
            root = Path(directory)
            legacy_symbols = {}
            for selected in ((4, 5), (5, 0), (5, 5)):
                dest = generate.generate(root/f'{selected}', selected=selected)
                self.assertEqual(list(dest.glob('IO_*.sym')), [])
                for polarity in ('n', 'p'):
                    for family, threshold in (('core', 'svt'), ('hvt', 'hvt')):
                        name = f'{polarity}fet_{family}'
                        with self.subTest(release=selected, device=name):
                            unchecked = (dest/f'{name}_unchecked.sym').read_bytes()
                            self.assertNotIn(b'\nthreshold_family=', unchecked)
                            for suffix in ('', '_x'):
                                guarded = (dest/f'{name}{suffix}.sym').read_bytes()
                                self.assertIn(f'\nthreshold_family={threshold}\n'.encode(), guarded)
                if selected == (5, 0):
                    legacy_symbols = {p.name: p.read_bytes() for p in dest.glob('*.sym')}
                elif selected == (5, 5):
                    self.assertEqual({p.name: p.read_bytes() for p in dest.glob('*.sym')}, legacy_symbols)
            dest = generate.generate(root/'current', selected=(6, 0))
            for polarity in ('n', 'p'):
                for family in ('core', 'hvt'):
                    for suffix in ('', '_x', '_unchecked'):
                        path = dest/f'{polarity}fet_{family}{suffix}.sym'
                        self.assertEqual([line for line in path.read_text().splitlines()
                                          if line.startswith('threshold_family=')],
                                         [f'threshold_family={family}'])
            expected = {name for name, cell in CELLS.items() if cell.kind in (Kind.PAD, Kind.SHIFTER)}
            self.assertEqual({p.stem for p in dest.glob('IO_*.sym')}, expected)
            directional = {name for name in expected
                           if any(pin.direction != Direction.INOUT for pin in CELLS[name].terminals)}
            self.assertEqual(len(directional), 11)
            for name in sorted(directional):
                pins = CELLS[name].pin_order
                contract = dict(name=name, parameters={}, terminals=[dict(name=pin) for pin in pins])
                nets = {pin: f'net_{pin}' for pin in pins}
                path = dest/f'{name}.sym'
                with self.subTest(symbol=name):
                    rendered = schematic.instance(contract, {}, nets, path.read_text(), path.name, 'X1')
                    self.assertEqual([line.split('lab=')[1][:-1] for line in rendered.splitlines()[1:]],
                                     list(nets.values()))
            custom_symbol = dest/'IO_CUSTOM.sym'
            custom_symbol.write_text('custom symbol')
            rebuilt = generate.generate(root/'current', selected=(5, 5))
            self.assertEqual(list(rebuilt.glob('IO_*.sym')), [custom_symbol])
            self.assertEqual({p.name: p.read_bytes() for p in rebuilt.glob('*.sym') if p != custom_symbol},
                             legacy_symbols)

    def test_guarded_public_symbols_share_the_installed_selector_family(self):
        from generators.symbols import generate

        contracts = generate.all_contracts()
        with TemporaryDirectory() as directory:
            kit = Path(directory)
            dest = generate.generate(kit, selected=(6, 0))
            tech = kit/'tech'
            tech.mkdir()
            (tech/'kit.json').write_text('{"version": "6.0"}')
            (tech/'rules.json').symlink_to(release.ROOT/'tech/rules.json')
            library = kit/'libs.tech/ngspice/zpdk45_mc.lib'
            library.parent.mkdir()
            library.touch()

            def threshold(text):
                return next(line.removeprefix('threshold_family=') for line in text.splitlines()
                            if line.startswith('threshold_family='))

            direct = [threshold(generate.symbol(contracts[name], kit)) for name in ('nfet_core', 'pfet_core')]
            installed = [threshold((dest/f'{name}.sym').read_text())
                         for name in ('nfet_core', 'pfet_core', 'pfet_hvt')]
            pairs = [(direct[0], installed[1]), (installed[0], direct[1]), (direct[0], installed[2])]
            script = '''
source [file join $env(PDK_ROOT) $env(PDK) libs.tech xschem zpdk45 selector.tcl]
proc xschem {command args} {
    if {$command eq "get"} {return 3}
    set index [lindex $args 1]
    switch [lindex $args 2] {
        cell::threshold_family {return [lindex $::thresholds $index]}
        cell::zpdk45_selector {return [lindex {{} {} transistor} $index]}
        cell::selector_library {return zpdk45_mc.lib}
    }
}
'''
            script += 'foreach thresholds {' + ' '.join('{' + ' '.join(pair) + '}' for pair in pairs) + '} {\n'
            script += '    puts [zpdk45_select zpdk45_mc.lib tt]\n}\n'
            output = subprocess.check_output(['tclsh'], input=script, text=True, timeout=5,
                                             env=dict(os.environ, PDK_ROOT=str(kit.parent), PDK=kit.name))
            self.assertEqual(output.splitlines(), [f'.lib {library} tt'] * 2 + [
                '.include "ZPDK45 unsupported mixed Vt section zpdk45_mc.lib tt"'])

            (tech/'kit.json').write_text('{"version": "5.5"}')
            for name in ('nfet_core', 'pfet_core'):
                contract = contracts[name]
                self.assertEqual(generate.symbol(contract, kit), generate.x_symbol(contract, kit))
                self.assertEqual(generate.symbol(contract, kit, selected=(6, 0)), (dest/f'{name}.sym').read_text())

    def test_installed_reference_validates_bracketed_labels_only_in_six(self):
        from generators.klayout import lvs

        spec = dict(schema_version=2, circuit='TOP', expected_nets=[['A[0]']], devices=[])
        with TemporaryDirectory() as directory:
            path = Path(directory)/'reference.json'
            path.write_text(json.dumps(spec))
            for selected in ((4, 5), (5, 0), (5, 5), (6, 0)):
                with self.subTest(release=selected):
                    ns = {'__name__': 'reference_test'}
                    helper = lvs.reference_helper(lvs.load_tech(selected=selected))
                    exec(helper.replace('__EXPECTED_TOOLS__', '{}'), ns)
                    if selected >= (6, 0):
                        self.assertEqual(ns['load_reference'](path), spec)
                    else:
                        with self.assertRaisesRegex(ValueError, '^Invalid or duplicate reference label$'):
                            ns['load_reference'](path)

    def test_builder_keeps_escaped_scalars_distinct_from_bit_selects(self):
        from generators.klayout import cdl_builder, netlist_ref

        leaf = '.subckt LEAF D G VDD VSS\nM1 D G VSS VSS nfet_core W=1u L=1u\n.ends LEAF\n'
        verilog = (r'module TOP(A,Y,Z); input [BOUNDS] A; output Y,Z; wire \A[0] ; '
                   r'LEAF a(.D(\A[0] ), .G(A[1])); LEAF b(.D(Y), .G(\A[0] )); '
                   'LEAF c(.D(Z), .G(A[0])); endmodule')
        for bounds in ('1:0', '0:1'):
            for scalar in (r'\A[0]', r'\a[0]'):
                with self.subTest(bounds=bounds, scalar=scalar):
                    source = verilog.replace('BOUNDS', bounds).replace(r'\A[0]', scalar)
                    cdl = cdl_builder.build(source, [leaf], 'TOP')
                    spec, _ = netlist_ref.parse_hierarchical(cdl, 'TOP')
                    a, b, c = [device['terminals'] for device in spec['devices']]
                    self.assertEqual(a['D'], b['G'])
                    self.assertNotEqual(b['G'], 'A[0]')
                    self.assertEqual(c['G'], 'A[0]')
                    self.assertEqual(a['G'], 'A[1]')

        source = verilog.replace('BOUNDS', '1:0').replace(r'\A[0]', r'\link[0]')
        cdl = cdl_builder.build(source, [leaf], 'TOP')
        spec, _ = netlist_ref.parse_hierarchical(cdl, 'TOP')
        a, b, c = [device['terminals'] for device in spec['devices']]
        self.assertEqual((a['G'], b['G'], c['G']), ('A[1]', a['D'], 'A[0]'))
        self.assertNotEqual(b['G'], c['G'])
        with self.assertRaisesRegex(ValueError, '^UNDECLARED_NET$'):
            cdl_builder.build(source.replace(r'.G(\link[0] )', '.G(link[0])'), [leaf], 'TOP')

    def test_builder_rejects_comment_delimiters_in_escaped_ports(self):
        from generators.klayout import cdl_builder, netlist_ref

        leaf = ('.subckt LEAF D G VDD VSS $ leaf pins\n'
                'M1 D G VSS VSS nfet_core W=1u L=1u ; MOS\n.ends LEAF // end\n')
        verilog = (r'module TOP(A,\$B ,Y); input [1:0] A; input [1:0] \$B ; output Y; '
                   'LEAF a(.D(Y), .G(A[0])); endmodule')
        for port in (r'\$B', r'\B;C', r'\B//C'):
            with self.subTest(port=port):
                cdl = cdl_builder.build(verilog.replace(r'\$B', port), [leaf], 'TOP')
                header = cdl.splitlines()[0]
                self.assertTrue(header.startswith('.subckt TOP '))
                self.assertNotRegex(header, r'[$;]|//')
                ports = netlist_ref.subcircuits(cdl)[0]['top'][1]
                self.assertEqual(len(ports), 7)
                encoded = ports[2].removesuffix('[1]')
                self.assertRegex(encoded, r'^[A-Za-z][A-Za-z0-9_]*$')
                self.assertEqual(ports, ['A[1]', 'A[0]', f'{encoded}[1]', f'{encoded}[0]', 'Y', 'VDD', 'VSS'])
        source = verilog.replace(r'\$B', r'\B')
        cdl = cdl_builder.build(source, [leaf], 'TOP')
        ports = ['A[1]', 'A[0]', 'B[1]', 'B[0]', 'Y', 'VDD', 'VSS']
        self.assertEqual(netlist_ref.subcircuits(cdl)[0]['top'][1], ports)

        subcircuits = netlist_ref.subcircuits

        def drop_supply(text):
            return subcircuits(text.replace('Y VDD VSS\n', 'Y VDD\n', 1))

        with patch.object(netlist_ref, 'subcircuits', side_effect=drop_supply):
            with self.assertRaisesRegex(ValueError, '^CDL_PORTS_DIFFER$'):
                cdl_builder.build(source, [leaf], 'TOP')

    def test_schematic_rejects_malformed_pin_records(self):
        from generators.io.catalog import CELLS
        from generators.symbols import io, schematic

        name = 'IO_IN'
        pins = CELLS[name].pin_order
        contract = dict(name=name, parameters={}, terminals=[dict(name=pin) for pin in pins])
        nets = {pin: f'net_{pin}' for pin in pins}
        symbol = io.pad(name)
        for record in ('B 5 -2.5 77.5 2.5 82.5 {name=EXTRA dir=bogus}',
                       'B 5 --2 77.5 2.5 82.5 {name=EXTRA dir=in}', 'B 5'):
            with self.subTest(record=record), self.assertRaisesRegex(ValueError, '^malformed symbol pin record$'):
                schematic.instance(contract, {}, nets, symbol + record + '\n', f'{name}.sym', 'X1')


class CDLVectorSupplyTests(unittest.TestCase):
    leaf = ('.subckt LEAF D G VDD VSS\n'
            'MN D G VSS VSS nfet_core W=1u L=1u\n'
            'MP D G VDD VDD pfet_core W=1u L=1u\n.ends LEAF\n')

    def assert_supply_connections(self, source, ports, vdd, vss):
        from generators.klayout import cdl_builder, netlist_ref

        cdl = cdl_builder.build(source, [self.leaf], 'TOP')
        self.assertEqual(netlist_ref.subcircuits(cdl)[0]['top'][1], ports)
        spec, _ = netlist_ref.parse_hierarchical(cdl, 'TOP')
        self.assertEqual(spec['expected_nets'][:len(ports)], [[p] for p in ports])
        rails = [(d['device'], d['terminals']['D'], d['terminals']['S'], d['terminals']['B'])
                 for d in spec['devices']]
        self.assertCountEqual(rails, [(device, output, rail, rail) for output in ('Y', 'Z')
                                     for device, rail in (('nfet_core', vss), ('pfet_core', vdd))])

    def test_single_bit_supply_references_and_defaults_share_the_declared_bits(self):
        from generators.klayout import cdl_builder

        for index, vdd, vss in ((0, 'VDD', 'VSS'), (7, 'vdd', 'VsS')):
            power, ground = f'{vdd}[{index}]', f'{vss}[{index}]'
            source = (f'module TOP({vss}, A, Y, {vdd}, Z); input A; output Y,Z; '
                      f'input [{index}:{index}] {vdd},{vss}; wire rail; assign rail={vdd}; '
                      f'LEAF a(.D(Y), .G(A), .VDD(rail), .VSS({vss})); '
                      f'LEAF b(.D(Z), .G(A), .VDD({power}), .VSS({ground})); endmodule')
            explicit = f', .VDD({power}), .VSS({ground})'
            for b_supplies in (explicit, ''):
                with self.subTest(index=index, b_supplies=b_supplies):
                    self.assert_supply_connections(source.replace(explicit, b_supplies),
                                                   [ground, 'A', 'Y', power, 'Z'], power, ground)
            for assignment, error in ((f'assign {vdd}=A;', 'ALIASED_PUBLIC_PORT'),
                                      (f'assign {vdd}=A; assign {power}=A;', 'DUPLICATE_ALIAS')):
                with self.subTest(assignment=assignment), self.assertRaisesRegex(ValueError, f'^{error}$'):
                    cdl_builder.build(source.replace('wire rail;', f'wire rail; {assignment}'),
                                      [self.leaf], 'TOP')

    def test_multibit_supplies_require_bit_selects(self):
        from generators.klayout import cdl_builder

        for first, last, bits in ((0, 3, range(4)), (3, 0, range(3, -1, -1))):
            source = (f'module TOP(A, VDD, Y, Z, VSS); input A; output Y,Z; '
                      f'input [{first}:{last}] VDD,VSS; wire rail; assign rail=VDD[2]; '
                      'LEAF a(.D(Y), .G(A), .VDD(rail), .VSS(VSS[2])); '
                      'LEAF b(.D(Z), .G(A), .VDD(VDD[2]), .VSS(VSS[2])); endmodule')
            with self.subTest(first=first, last=last):
                ports = ['A', *(f'VDD[{bit}]' for bit in bits),
                         'Y', 'Z', *(f'VSS[{bit}]' for bit in bits)]
                self.assert_supply_connections(source, ports, 'VDD[2]', 'VSS[2]')
                for supply in ('VDD', 'VSS'):
                    explicit = f', .{supply}({supply}[2])'
                    for replacement in (f', .{supply}({supply})', ''):
                        with self.subTest(supply=supply, replacement=replacement):
                            with self.assertRaisesRegex(ValueError, f'^AMBIGUOUS_VECTOR_SUPPLY: {supply}$'):
                                cdl_builder.build(source.replace(explicit, replacement), [self.leaf], 'TOP')
                with self.assertRaisesRegex(ValueError, '^AMBIGUOUS_VECTOR_SUPPLY: VDD$'):
                    cdl_builder.build(source.replace('assign rail=VDD[2]', 'assign rail=VDD'), [self.leaf], 'TOP')
