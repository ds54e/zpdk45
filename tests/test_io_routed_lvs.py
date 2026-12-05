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
