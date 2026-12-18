# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Release 5.5 evidence-card section of the limits page, before the kit selects release 5.5."""
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from checks.analog import matching_card, pcell_pair_card
from checks.digital.harvest_replay import body_digest
from checks.mixed import ms_robustness_card
from checks.probes import sta_audit
from docs.guide import generate_reference
from generators.klayout.pdk import selected_capabilities, shipped_50_limits
from generators.klayout.release import Projection
from generators.klayout.set_version import copy_checkout
from models.fit import limits
from tests.release_support import PUBLISHED_LIMITS_SHA256
from tests.test_sta_audit_lvf_si import LVF, SI4
from tests.test_zprobe_sta_audit import proof, si_row
from tools import code_budget_gate as gate

ROOT = Path(__file__).resolve().parents[1]
LIMIT_ID = 'limit.release-55-evidence-cards'
ENTRY = dict(anchor='release-55-evidence-cards', doc_path='docs/limits.md', heading='Release 5.5 evidence cards')
# The page as releases before 5.5 write it.
DEFAULT_BODY_NOTE = 'Body-effect values are unfitted BSIM4 defaults.'
FITTED_BODY_NOTE = ('In the release 1.3 AC cards, `k1` is fitted to the reverse-bias rows at `V_SB` = '
                    '0, +0.325 and +0.65 V for nMOS (`k1` = 0.13626) and 0, −0.375 and −0.75 V for pMOS '
                    '(`k1` = 0.20212), with `k2` fixed at 0.')
FORBIDDEN = (r'(?i)\bsilicon[-‐‑–\s]+proven\b|\b(?:yield|reliability|lifetime|PLL)\b|\b1\s+KiB\b'
             r'|\bissue\s+#|\bpost[-‐‑–\s]+layout\s+extraction\b')


@lru_cache(maxsize=1)
def published_limits():
    with patch.object(limits, 'Projection', lambda directory: Projection(directory, selected=(5, 0))):
        return limits.render()


def signed(record):
    """The record with the digest of its body, as a seal step writes it."""
    return dict(record, sha256=body_digest({key: value for key, value in record.items() if key != 'sha256'}))


def sealed(card):
    """Take the identity from the card itself and add what a sealed record states."""
    control = dict(control_id='fault', expected='FAIL', observed='FAIL', passed=True)
    return dict(card, verdict='PASS', levers=[], indistinguishable_candidates=[], next_best_probe=None,
                metrics={'waveform_bytes_retained': 0}, negative_controls=[control], source_card_sha256='a' * 64)


def timing(**sources):
    """The record that sta_audit writes for these table inputs, plus the hash a sealed record states."""
    with tempfile.TemporaryDirectory() as temp:
        paths = dict(lvf_table=None, si_table=None)
        for kind, data in sources.items():
            paths[f'{kind}_table'] = path = Path(temp).resolve() / f'{kind}.json'
            path.write_text(json.dumps(data))
        return dict(sta_audit.run_mode(SimpleNamespace(self_calibrate=False, **paths)), source_card_sha256='B' * 64)


def records():
    robustness = sealed(ms_robustness_card.robustness_card({}, limit_v=0.01))
    robustness['metrics'].update(held_out_above_limit_outside_range=0, above_limit_trials=1,
                                 above_limit_cells=1, unsupported_trials=0, missed_above_limit_trials=0,
                                 false_alarm_rate=0, detection_rate=1, indistinguishable_fault_pairs=0)
    return {
        'matching.json': sealed(matching_card.matching_card(None, W=1000, L=50, corner='none')),
        'mirror.json': sealed(pcell_pair_card.mirror_pair_card(None, W=-1, L=50)),
        'cascode.json': sealed(pcell_pair_card.cascode_pair_card(None, W=-1, L=50)),
        'robustness.json': robustness | {
            'sar_rtl_verification': dict(verified_by='icarus-verilog', passed=True, codes_verified=1024)},
        'timing.json': timing(lvf=LVF, si=SI4),
    }


class EvidenceCardLines(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.folder = self.root / 'models/lib/v55_receipts'
        self.folder.mkdir(parents=True)
        (self.root / 'models/capabilities.json').write_bytes((ROOT / 'models/capabilities.json').read_bytes())
        self.records = records()
        self.write(self.records)

    def write(self, values):
        for path in self.folder.iterdir():
            path.unlink()
        for name, value in values.items():
            (self.folder / name).write_text(value if type(value) is str else json.dumps(signed(value)))

    def refused(self, message, values):
        self.write(values)
        self.assertRaisesRegex(ValueError, message, limits.v55_lines, self.root)

    def changed(self, name, **fields):
        return self.records | {name: self.records[name] | fields}

    def test_complete_records_render_the_same_lines_in_any_write_order(self):
        lines = limits.v55_lines(self.root)
        text = '\n'.join(lines)
        compact = text.split('### Additional simulation and layout limits', 1)[0]
        _, body, oxide, hvt, width = ' '.join(compact.split()).split('### Compact-model limits', 1)[1].split(' - ')
        self.assertRegex(body, r'base cards .*50 nm.*0 to 1 V at .*31%.*63%.*0\.1 V.*rises 5×.*0\.36 V.*1 µm.*4\.2 mV.*0\.5 V.*0\.8 mV.*0\.75 to 1 V')
        self.assertRegex(oxide, r'180 nm.*about −0.10.*W = 1 µm.*V_SB = 0.*V_DS\| = 1\.8 V.*steepens.*nMOS .*2\.7×.*1\.0 to 1\.8 V')
        self.assertRegex(hvt, r'dmcg.*dmci.*base cards.*W = 1 µm.*L = 50 nm.*NF = 1.*AS/AD/PS/PD.*43–44% lower zero-bias drain')
        self.assertRegex(width, r'K3 = 80.*W0 = 2\.5 µm.*1–1\.25 µm.*base .*50 mV.*V_SB = 0.*3\.7 µm.*8 µm total width.*NF = 40.*0\.33×.*NF = 1')
        self.assertNotRegex(text, FORBIDDEN)
        self.write(dict(reversed(self.records.items())))
        self.assertEqual(limits.v55_lines(self.root), lines)
        rows = [line for line in lines if '.json`' in line]
        self.assertEqual([row.split('`')[1] for row in rows], list(self.records))
        self.assertEqual(rows[0], f'| Common-centroid pair matching | `matching.json` | PASS | 1 | `{"a" * 64}` |')
        self.assertEqual([title for level, title, _ in gate.limit_sections(text) if level == 2], [ENTRY['heading']])
        # A second corner of one card and a collected-table identity are further records.
        self.write(self.changed('timing.json', case_id='sta-audit:lvf:0a') | {'matching_ss.json': self.records['matching.json']})
        self.assertEqual(sum('.json`' in line for line in limits.v55_lines(self.root)), 6)

    def test_follow_up_disclosures(self):
        text = ' '.join(' '.join(limits.v55_lines(self.root)).split())
        bullets = text.split('### Additional simulation and layout limits', 1)[1].split('- **')[1:]
        expected = (
            ('MOS body bias', '23.7×', '`W = L = 1 µm`', '`nfet_core` (`k2 = +0.206`) gives `Cgb ≈ −0.22 × Cgg`',
             '`nfet_hvt` (`k2 = +0.0775`) gives `Cgb ≈ −0.087 × Cgg`', '0.809', '12–15%'),
            ('Diode temperature', 'diode-to-BSIM4 drain junction ratio of saturation-current temperature multipliers',
             'from 27 °C is 0.41× at 125 °C and 2.4× at −40 °C', '7% higher capacitance at 125 °C and 4% lower at −40 °C',
             '1 µm square diodes at 27 °C', '12% higher at +0.5 V'),
            ('Passive layouts', 'two-finger M4–M5', '24.93 aF differential', '37.19 aF', '8.26 Ω', '46.4%',
             '30.06 aF single-ended with the other terminal and substrate grounded'),
            ('Macro and utility-cell abstracts', '41,040 dbu', 'mirrored_70nm', '+2.87 ps'),
            ('Co-simulation latch delay', '0.425 V', '813–1,010 fC'),
            ('DRC, LVS and F0 benchmark', '64.5 nm', '91.888 ns', 'From 1 to 16 banks, `|S|` rises only 6.8%'),
            ('Wire extraction', '45.4%', '0.6071 fF', '0.22×–2.0×'),
            ('Standard-cell Liberty timing and power', 'min_pulse_width', '0.590 fF', '3.720 nW'),
            ('Release 5.0 scan-input capacitance',),
            ('Release 5.0 internal power',),
            ('Release 4.5 filler abutment', '53-cell library', '47 logic cells', '485 nm', '520 nm',
             '190 × 35 nm', '`WELL.4` (200 nm)', '2,209 of 2,809 ordered neighbour pairs',
             '`FILL_X2` or `FILL_X4`', '`TAPCELL_X1`, `INV_X1`, `NAND2_X1` or another filler',
             '56-cell library', 'all 56 cells'),
            ('SAR CDAC extraction fixture', 'releases 5.0 and 5.5', 'fails DRC', '`tools/zpdk45_drc.py`',
             '`VIA1.1` flags 128 merged cuts', '`METAL4.2` flags 18 riser gaps of 132.5 nm',
             '`METAL5.6` reports 36 markers across 18 rail pairs', '200 nm', '270 nm',
             'DRC-clean re-layout and re-measurement', 'release 6.0'),
            ('SRAM timing', '55.75 ns', 'extra=()', 'For column 0, `pair_probe` omits columns 2–3 on `adj` and `far`', '1.126 V'),
            ('Optional models and example operating limits', '1.178 V', '1.3 ms', '98.51 Ω'),
            ('Optional v40 model cards and corners', 'igcmod=0', 'igbmod must be 1', 'nfet_core_x', '-34.9%', '33.88 mV'),
            ('Power-grid and circuit benches', 'm2_gated=False', '80 Ω', 'v45_sram_kib', 'v45_dnwell_sub',
             '`Brow` subtraction leaves 0.3 V at the selected row inverter input',
             'At `VDD = 0.45 V`, the fixed 0.5 V `bank_mux` threshold keeps both switches off, leaving bitlines floating'),
        )
        for bullet, (heading, *details) in zip(bullets, expected, strict=True):
            self.assertTrue(bullet.startswith(heading), heading)
            self.assertEqual([detail for detail in details if detail not in bullet], [], heading)
        self.assertNotRegex(text, FORBIDDEN)
        self.assertIn('[Release numbering policy](decisions.md#release-numbering)', text)
        decisions = (ROOT / 'docs/decisions.md').read_text('utf-8')
        _, heading, policy = decisions.partition('\n## Release numbering\n')
        self.assertTrue(heading)
        policy = policy.split('\n## ', 1)[0]
        self.assertNotRegex(policy, FORBIDDEN)
        self.assertIn('`#10` still points to `1.0` and `#100` points to `10.0`', policy)

    def test_a_missing_card_or_table_is_refused(self):
        for name in self.records:
            with self.subTest(name=name):
                self.refused('v55_receipts: missing', {k: v for k, v in self.records.items() if k != name})
        self.write({})
        self.assertRaisesRegex(ValueError, 'v55_receipts: missing', limits.v55_lines, self.root, development=True)
        self.folder.rmdir()
        self.assertRaisesRegex(ValueError, 'v55_receipts: missing', limits.v55_lines, self.root)
        preview = '\n'.join(limits.v55_lines(self.root, development=True))
        self.assertIn('no published 5.5 evidence-card receipts yet', preview)
        self.assertIn('### Compact-model limits', preview)
        self.assertNotIn('| Record | Verdict |', preview)

    def test_each_table_needs_a_collected_source_on_a_timing_record(self):
        lvf, si, closed = timing(lvf=LVF), timing(si=SI4), proof(si_row())
        self.write(self.records | {'timing.json': lvf, 'timing_si.json': si})
        self.assertEqual(sum('.json`' in line for line in limits.v55_lines(self.root)), 6)
        mixed = timing(lvf=LVF, si=closed)
        self.assertEqual((mixed['verdict'], 'source_sha256' in mixed), ('PASS', True))
        both = self.records['timing.json']
        # Complete coverage from other records does not let an uncollected or malformed one onto the page.
        for extra in (mixed, timing(si=closed), both | {'source_sha256_0': int('1' * 64)},
                      both | {'source_sha256_1': 'xyz'}):
            self.refused('collected source', self.records | {'timing.json': lvf, 'timing_si.json': si, 'x.json': extra})
        # A table control and a source on an analog record count for nothing.
        controls = self.records['matching.json']['negative_controls'] + si['negative_controls'][:1]
        misplaced = self.changed('matching.json', negative_controls=controls, source_sha256=si['source_sha256'],
                                 source_case_id=si['source_case_id'])
        self.refused('missing si_table result', misplaced | {'timing.json': lvf})

    def test_renamed_robustness_record_requires_rtl_and_disclosure_metrics(self):
        record = self.records.pop('robustness.json')
        name = 'renamed.json'
        renamed = self.records | {name: record}
        self.write(renamed)
        self.assertIn('zero-margin leave-one-seed-out', '\n'.join(limits.v55_lines(self.root)))
        self.refused(f'{name}: invalid SAR RTL verification',
                     renamed | {name: {k: v for k, v in record.items() if k != 'sar_rtl_verification'}})
        for metric in ('detection_rate', 'held_out_above_limit_outside_range', 'above_limit_trials',
                       'above_limit_cells', 'unsupported_trials', 'missed_above_limit_trials',
                       'false_alarm_rate', 'indistinguishable_fault_pairs'):
            with self.subTest(metric=metric):
                metrics = {k: v for k, v in record['metrics'].items() if k != metric}
                self.refused(f'{name}: missing robustness metrics.*{metric}', renamed | {name: record | {'metrics': metrics}})

    def test_exact_zero_and_classifying_fields(self):
        text = json.dumps(self.records['matching.json'])
        tiny = text.replace('"waveform_bytes_retained": 0', '"waveform_bytes_retained": 1e-400')
        self.refused('integer 0', self.records | {'matching.json': tiny})
        self.write(self.changed('matching.json', summary='The synthetic-fixture comparison is excluded.'))
        self.assertTrue(limits.v55_lines(self.root))
        word = 'synthetic-fixture'
        self.write(self.changed('robustness.json', evaluation_mode='leave-one-seed-out'))
        self.assertTrue(limits.v55_lines(self.root))
        self.refused(word, self.changed('robustness.json', evaluation_mode=word))
        for fields in (dict(evidence_mode=word), dict(mode=word), dict(source=word), dict(classification=word),
                       dict(provenance={'mode': 'Synthetic-Fixture'}), dict(provenance=[{'kind': word}])):
            self.refused('synthetic-fixture', self.changed('matching.json', **fields))

    def test_unsound_records_are_refused(self):
        failed = dict(control_id='fault', expected='FAIL', observed='PASS', passed=False)
        for message, fields in (
                ('waveform_bytes_retained', dict(metrics={'waveform_bytes_retained': 1})),
                ('waveform_bytes_retained', dict(metrics={'waveform_bytes_retained': {'lower': 0, 'upper': 0}})),
                ('waveform_bytes_retained', dict(metrics={})),
                ('every one must pass', dict(verdict='FAIL', levers=['x'], negative_controls=[failed])),
                ('at least one negative control', dict(negative_controls=[])),
                ('a PASS verdict cannot carry', dict(negative_controls=[failed])),
                ('64-hex', dict(source_card_sha256='a' * 63)), ('64-hex', dict(source_card_sha256='g' * 64)),
                ('not a record', dict(case_id='soa_card')), ('not a record', dict(domain='digital')),
                ('64-hex', dict(source_sha256=None)), ('unknown limit.none', dict(limit_ids=['limit.none']))):
            with self.subTest(fields=fields):
                self.refused(message, self.changed('matching.json', **fields))
        bare = {k: v for k, v in self.records['matching.json'].items() if k != 'source_card_sha256'}
        self.refused('64-hex', self.records | {'matching.json': bare})
        self.refused('duplicate key', self.records | {'matching.json': '{"a":1,"a":1}'})
        self.refused('unsupported record name', self.records | {'a|b.json': self.records['matching.json']})
        self.write(self.records)
        (self.folder / 'link.json').symlink_to(self.folder / 'matching.json')
        self.assertRaisesRegex(ValueError, 'regular file', limits.v55_lines, self.root)

    def test_only_an_allowed_verdict_with_its_exact_body_digest_is_quoted(self):
        probe = dict(probe_id='p', measurement='m', discriminates=['x'])
        for verdict in ('FAIL', 'UNSUPPORTED', 'INCONCLUSIVE'):
            fields = dict(verdict=verdict, levers=['x'], indistinguishable_candidates=['x'], next_best_probe=probe)
            for name in self.records:
                with self.subTest(name=name, verdict=verdict):
                    records = self.changed(name, **fields)
                    if name == 'robustness.json' and verdict in ('INCONCLUSIVE', 'UNSUPPORTED'):
                        self.write(records)
                        text = '\n'.join(limits.v55_lines(self.root)).split('### Compact-model limits', 1)[0]
                        self.assertIn(f'| `robustness.json` | {verdict} |', text)
                    else:
                        self.refused(f'a {verdict} verdict cannot be quoted', records)
        body = signed(self.records['matching.json'] | {'offset_v': 1.0000000000000002})
        text, digest = json.dumps(body), body['sha256']
        self.write(self.records | {'matching.json': text})
        self.assertTrue(limits.v55_lines(self.root))
        # No digest, another spelling of it, one edited metric, and an edit that keeps the binary float.
        for edited in (json.dumps(self.records['matching.json']), text.replace(digest, digest.upper()),
                       text.replace('"waveform_bytes_retained": 0', '"waveform_bytes_retained": 0, "offset_v": 1'),
                       text.replace('1.0000000000000002', '1.0000000000000003')):
            self.assertNotEqual(edited, text)
            self.refused('exact record body', self.records | {'matching.json': edited})

    def test_release_55_discloses_measured_counts_and_timing_scope(self):
        pages = generate_reference.user_pages(ROOT, Projection(ROOT / 'tech', selected=(5, 5)))
        release_notes = pages[Path('docs/release-notes.md')]
        notes = release_notes.split('## 5.5\n', 1)[1].split('\n## ', 1)[0]
        summary = '\n'.join(limits.v55_lines(ROOT))
        for page in (summary, notes):
            page = ' '.join(page.split())
            for detail in (
                    '240 of 4,320 trials', '120 corner–fault cells',
                    '58 fell outside every fault’s interval', 'UNSUPPORTED', '182 fell inside another fault’s interval',
                    '98.66% (4,262/4,320)', 'zero false alarms and zero threshold misses',
                    'All 7 negative controls passed', 'Icarus Verilog cycle parity on all 1,024 codes',
                    '27 fault pairs indistinguishable', 'Release 6.0 plans to correct the leave-one-seed-out margin',
                    'remeasure with stimuli that distinguish those pairs',
                    '1 routed-SI case (`metal1 L50 tt`) and 1 sequential LVF case (`DLH_X1 tt`)',
                    'excludes 71 of 106 LVF records, all combinational, including 4 with negative values tracked for 6.0'):
                self.assertIn(detail, page)
        self.assertIn('2 extremes in each of 120 corner–fault cells', ' '.join(notes.split()))
        self.assertIn('0.506–283.297 µV, yielding UNSUPPORTED', ' '.join(notes.split()))

    def test_robustness_summary_uses_the_receipt_metrics(self):
        path = ROOT / 'models/lib/v55_receipts/robustness.json'
        record = json.loads(path.read_bytes())
        record['metrics'].update(held_out_above_limit_outside_range=50, above_limit_trials=200,
                                 above_limit_cells=25, unsupported_trials=6, missed_above_limit_trials=4,
                                 detection_rate=0.95, false_alarm_rate=0.02, indistinguishable_fault_pairs=3)
        record.update(verdict='INCONCLUSIVE', indistinguishable_candidates=['fault:a', 'fault:b'],
                      next_best_probe=dict(probe_id='separate_faults', measurement='repeat the measurement',
                                           discriminates=['fault:a', 'fault:b']))
        record['negative_controls'] = record['negative_controls'][:2]
        self.write(self.records | {path.name: record})
        summary = '\n'.join(limits.v55_lines(self.root))
        for detail in ('50 of 200 trials', '25 corner–fault cells', '6 fell outside', '44 fell inside',
                       'verdict is INCONCLUSIVE', '95.00% (190/200)', '2.00% false-alarm rate and 4 threshold misses',
                       'All 2 negative controls', '1,024 codes', '3 fault pairs'):
            self.assertIn(detail, summary)
        for field, value in (('codes_verified', 512), ('passed', 1), ('verified_by', 'python-golden-model')):
            sar_rtl = record['sar_rtl_verification'] | {field: value}
            self.refused('invalid SAR RTL verification', self.records | {path.name: dict(record, sar_rtl_verification=sar_rtl)})

    def test_shipped_50_limits_rejects_corruption_without_a_release_55_heading(self):
        page = self.root / 'docs/limits.md'
        page.parent.mkdir()
        data = published_limits().encode()
        self.assertNotIn(b'Release 5.5 evidence cards', data)
        page.write_bytes(data)
        self.assertEqual(shipped_50_limits(self.root), data)
        page.write_bytes(data + b'\ncorruption\n')
        with self.assertRaisesRegex(ValueError, 'release 5.0 limits differ from the shipped file'):
            shipped_50_limits(self.root)

    def test_only_release_55_and_later_read_the_records(self):
        earlier = published_limits()
        for release in ((4, 5), (5, 0), (5, 5)):
            selected = lambda directory: Projection(directory, selected=release)
            with self.subTest(release=release), patch.object(limits, 'Projection', selected), \
                    patch.object(limits, 'v55_lines', return_value=['', 'marker']) as lines:
                page = limits.render()
                if release < (5, 5):
                    self.assertEqual(sha256(page.encode('utf-8')).hexdigest(), PUBLISHED_LIMITS_SHA256[release])
                    self.assertEqual(lines.call_count, 0)
                    continue
                self.assertEqual(lines.call_count, 1)
                self.assertTrue(page.endswith('\n\nmarker'))
                body = page.removesuffix('\n\nmarker')
                for heading, following, phrase in (
                    ('Library section selection', 'Loading the base library beside a global-corner section',
                     'Warning: redefinition of .subckt res_poly, ignored'),
                    ('Passive and multiplier checks', 'The square spiral is a nominal series',
                     'The shipped `res_poly` model uses the generic `poly` sheet resistance of 7.8 ohm/sq'),
                ):
                    start, end = f'\n## {heading}\n\n', '\n\n' + following
                    prefix, remainder = body.split(start, 1)
                    changed, suffix = remainder.split(end, 1)
                    self.assertIn(phrase, changed)
                    frozen = earlier.split(start, 1)[1].split(end, 1)[0]
                    body = prefix + start + frozen + end + suffix
                self.assertEqual(body, earlier.replace(DEFAULT_BODY_NOTE, FITTED_BODY_NOTE, 1))

    def test_release_55_projects_the_frozen_liberty_disclosures(self):
        with patch.object(limits, 'Projection', lambda directory: Projection(directory, selected=(5, 5))):
            page = ' '.join(limits.render().split())
        self.assertIn('`SDFFR_X1` pin `SI` capacitance is about 0.22 fF at all three corners with scan deselected (`SE=0`).'
                      ' With scan selected (`SE=1`), the load is about 2.27 fF', page)
        self.assertIn('`internal_power` tables for `CLKBUF_X4`, `FA_X1` and `SDFFR_X1` contain scattered negative entries', page)
        self.assertIn('-49.6 fJ (`ff`). At `ff`, `CLKBUF_X4` `fall_power` differs by up to 10.5 fJ from `BUF_X4`', page)

    def test_fitted_body_note_requires_release_opt_in_and_ac_selection(self):
        for ac, opt_in in ((False, False), (False, True), (True, False), (True, True)):
            scope = limits.loaded_range_scope((), ac_selected=ac, fitted_body_note=opt_in)
            self.assertIn(f'its magnitude. {FITTED_BODY_NOTE if ac and opt_in else DEFAULT_BODY_NOTE}', scope)
        with patch.object(generate_reference, 'Projection', lambda directory: Projection(directory, selected=(5, 5))):
            guide = generate_reference.render()
        for name in ('devices.md', 'models.md'):
            self.assertIn(FITTED_BODY_NOTE, guide[name])
            self.assertNotRegex(guide[name], FORBIDDEN + r'|unfitted BSIM4 defaults')

    def test_registry_entry_needs_the_release_55_section(self):
        registry = json.loads((ROOT / 'models/capabilities.json').read_bytes())
        registry['limits'][LIMIT_ID] = ENTRY
        (self.root / 'models/capabilities.json').write_text(json.dumps(registry))
        (self.root / 'docs').mkdir()
        page = self.root / 'docs/limits.md'
        earlier = published_limits()
        page.write_text(earlier, 'utf-8')
        self.assertEqual(gate.limit_report(self.root)['missing_limit_ids'], [LIMIT_ID])
        page.write_text(earlier + '\n' + '\n'.join(limits.v55_lines(self.root)), 'utf-8')
        self.assertEqual(set(map(len, gate.limit_report(self.root).values())), {0})
        check = subprocess.run([sys.executable, '-B', str(ROOT / 'tools/zpdk45_cli.py'), 'capabilities', '--check'],
                               capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_source_registry_follows_release_selection(self):
        checkout = copy_checkout(ROOT, self.root / 'checkout')
        registry = checkout / 'models/capabilities.json'

        def select(tag):
            result = subprocess.run([sys.executable, '-B', '-m', 'generators.klayout.set_version', tag],
                                    cwd=checkout, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, f'{tag}: {result.stdout}{result.stderr}')

        select('5.5')
        original = registry.read_bytes()
        self.assertIn(LIMIT_ID.encode(), original)
        select('5.0')
        projected = registry.read_bytes()
        self.assertNotIn(LIMIT_ID.encode(), projected)
        self.assertEqual(set(map(len, gate.limit_report(checkout).values())), {0})
        select('4.5')
        registry_45 = registry.read_bytes()
        status = checkout / 'docs/status.md'
        archive = checkout / 'build/release-status'
        status_45 = status.read_bytes()
        evidence_45 = (archive / '4.5.toml').read_bytes()
        select('5.5')
        self.assertEqual(registry.read_bytes(), original)

        before = {path: path.read_bytes() for path in (registry, status, checkout / 'tech/kit.json',
                                                       archive / '5.5.md', archive / '5.5.toml')}
        fail_switch = ('from unittest.mock import patch\n'
                       'from generators.klayout import set_version\n'
                       'with patch.object(set_version, "generated_pages", side_effect=ValueError("forced page failure")):\n'
                       '    set_version._set_version("4.5")\n')
        failed = subprocess.run([sys.executable, '-B', '-c', fail_switch], cwd=checkout, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('ValueError: forced page failure', failed.stderr)
        self.assertEqual({path: path.read_bytes() for path in before}, before)

        select('4.5')
        self.assertNotIn(LIMIT_ID, json.loads(registry.read_bytes())['limits'])
        self.assertEqual(registry.read_bytes(), registry_45)
        check = subprocess.run([sys.executable, '-B', 'tools/zpdk45_cli.py', 'capabilities', '--check'],
                               cwd=checkout, capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertEqual(sha256((checkout / 'docs/limits.md').read_bytes()).hexdigest(), PUBLISHED_LIMITS_SHA256[4, 5])
        self.assertEqual(status.read_bytes(), status_45)
        self.assertEqual((archive / '4.5.toml').read_bytes(), evidence_45)
        self.assertEqual(selected_capabilities(checkout, selected=(5, 0)), projected)
        select('5.5')
        self.assertEqual(registry.read_bytes(), original)
