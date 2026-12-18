# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Verify the routed converter's supply bounds and release-specific layout figures."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from checks.common import ROOT
from checks.mixed import converter, layout_report
from checks.status_inputs import installed_digest
from examples.mixed.converter import layout, supply_budget as budget
from generators.klayout import pdk


class ConverterLayoutTests(unittest.TestCase):
    def test_strap_and_record_selection(self):
        old = budget.RECORD.with_name('currents-v50.toml')
        for version, cuts, record in (((5, 0), 6, old), ((5, 5), 6, old),
                                      ((6, 0), 8, old.with_name('currents-v60.toml'))):
            with self.subTest(version=version), patch.object(layout, 'kit_version', return_value=version), \
                    patch.object(budget, 'kit_version', return_value=version):
                spec = layout.description(converter.connections())
                vdd, = (net for net in spec['nets'] if net['name'] == 'VDD')
                self.assertEqual((vdd['width_multiple'], vdd['via_cuts']), (8, cuts))
                selected = budget.read_record(old)
                self.assertEqual(selected, tomllib.loads(record.read_text()))
                for pin in ('comparator.VDD', 'controller.VDD'):
                    path = selected['top_paths'][pin]
                    self.assertEqual((path['width_multiple'], path['via_cuts']), (8, cuts))

    def test_routed_current_bounds(self):
        record = budget.read_record(budget.RECORD.with_name('currents-v60.toml'))
        budget.verify_record_digest(record)
        hashes = record['input_hashes']
        self.assertEqual(hashes['supply_budget'], sha256(Path(budget.__file__).read_bytes()).hexdigest())
        self.assertIn('analog_benches', hashes)
        self.assertIn('comparator_bias', hashes)
        for model, _ in converter.selectors(converter.CORNER):
            self.assertIn('model_' + model, hashes)
        self.assertEqual((budget.SUPPLY_DROP_BUDGET_MV, budget.CONTROLLER_PEAK_MV), (6.25, 50.0))
        paths, pads = record['top_paths'], record['pad_paths']
        bounds = budget.current_bounds(record)
        drops = budget.supply_drops(bounds, paths, pads)
        self.assertLess(drops['comparator.VDD']['plate_peak_mv'], 6.25)
        old = tomllib.loads(budget.RECORD.with_name('currents-v50.toml').read_text())
        with self.assertRaisesRegex(AssertionError, 'comparator.VDD plate-to-block peak drop'):
            budget.supply_drops(bounds, old['top_paths'], pads)
        with self.assertRaisesRegex(AssertionError, 'Current record values were edited'):
            budget.verify_record_digest(dict(record, values_sha256='0'*64))
        # The controller shares the pad landing with the comparator.
        record['runs'][0]['currents']['controller.VDD']['peak_ua'] = 1250
        with self.assertRaisesRegex(AssertionError, 'comparator.VDD plate-to-block peak drop'):
            budget.supply_drops(budget.current_bounds(record), paths, pads)

    def test_published_layout(self):
        def alter_paragraph(document, release, old, new):
            prefix = f'With the {release} controller,'
            before, after = document.split(prefix)
            paragraph, separator, rest = after.partition('\n\n')
            self.assertIn(old, paragraph)
            return before + prefix + paragraph.replace(old, new, 1) + separator + rest

        analog = dict(vin=dict(length_um={'metal1': 6.5025, 'metal5': 27.470}, wire_ff=2.563, margin_ff=1.453),
                      vramp=dict(length_um={'metal1': 6.5025, 'metal6': 28.530}, wire_ff=2.640, margin_ff=1.376))
        result = dict(devices=dict(nfet_core=366, pfet_core=364, dio_np=12, dio_pn=12),
                      layout_devices=754, die_width_um=480, die_height_um=300, die_instances=24,
                      pad_slots=14, drc_violations=0, density_warnings=433, analog=analog)
        documents = [budget.RECORD.with_name('README.md').read_text(), (ROOT/'docs/limits.md').read_text()]
        with patch.object(layout_report, 'kit_version', return_value=(6, 0)):
            layout_report.require_published_layout(result, *documents, release_50=True)
            for index in range(2):
                bad = documents.copy()
                bad[index] = bad[index].replace('730 MOSFETs', '722 MOSFETs')
                with self.subTest(index=index), self.assertRaisesRegex(AssertionError, 'Stale converter device count'):
                    layout_report.require_published_layout(result, *bad, release_50=True)
                bad[index] = alter_paragraph(documents[index], '6.0', '433 density', '432 density')
                with self.subTest(index=index), self.assertRaisesRegex(AssertionError, 'Stale converter die figures'):
                    layout_report.require_published_layout(result, *bad, release_50=True)
            bad_limits = alter_paragraph(documents[1], '6.0', '2.563 and 2.640 fF', '9.999 and 8.888 fF')
            with self.subTest(wires='6.0'), self.assertRaisesRegex(AssertionError, 'Stale converter die figures in limits'):
                layout_report.require_published_layout(result, documents[0], bad_limits, release_50=True)
        result.update(devices=dict(nfet_core=361, pfet_core=361, dio_np=12, dio_pn=12), layout_devices=746)
        bad_readme = alter_paragraph(documents[0], '5.0', '433 density', '432 density')
        for version in ((5, 0), (5, 5)):
            with self.subTest(version=version), patch.object(layout_report, 'kit_version', return_value=version):
                layout_report.require_published_layout(result, *documents, release_50=True)
                with self.assertRaisesRegex(AssertionError, 'Stale converter die figures in README'):
                    layout_report.require_published_layout(result, bad_readme, documents[1], release_50=True)

    def test_shipped_limits(self):
        self.assertEqual(sha256(pdk.shipped_50_limits(ROOT)).hexdigest(),
                         '2908d7f4cafbe478bd6d1400a69cbe2f4ae15cbd5991e2d3072286a3f13c46e5')
        self.assertEqual(sha256(pdk.shipped_55_limits(ROOT)).hexdigest(),
                         '5e77a033828210eaa55aab69c726dea9bc4608dbcb484a3103da221f6e8e1419')

    def test_shipped_kits(self):
        build = ROOT/'build'
        build.mkdir(exist_ok=True)
        for version, expected in (
                ((4, 5), 'c86a7f8c76bc11932219d19212601df665ec1c3add4d13ca07d7e26cb6709d20'),
                ((5, 0), 'bcba925f824c351981d0d896b733d5045dbce717d12fd124b9783b653c9164a1'),
                ((5, 5), 'f3332dc43b71cbade44d756f3f1617df224464a7cf038016ccfd8bd3bb7223cb')):
            with self.subTest(version=version), TemporaryDirectory(dir=build) as work:
                kit = pdk.build(Path(work)/'kit', selected=version)
                self.assertEqual(installed_digest(kit), expected)
