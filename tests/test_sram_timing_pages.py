# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the public SRAM timing text with distinguishable measurements."""
from copy import deepcopy
from dataclasses import asdict
from operator import itemgetter
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.sram.timing.samples import summarize
from generators.digital.liberty.config import CORNERS
from generators.sram.contract import CONTRACT_PATH, load_contract
from generators.sram.install import _view_names
from generators.sram.liberty_release import SYNTHETIC
from generators.sram.timing.liberty import library_name
from generators.sram.timing.sweep import CORNERS_ORDER, GRID, Case, max_load_ff
from models.fit.limits import ROOT, sram_measured_lines, sram_period_lines, sram_timing_lines


PERIOD = 'minimum_period'
DRIVE_RATING = '16 fF maximum for standard-cell outputs with characterized drive'
UNIVERSAL_RATING = '16 fF maximum for every standard-cell output'
LOAD_FLOOR = f'The first sampled load is {min(GRID.loads_ff):g} fF.'
SLEW_CHECK_SCOPE = 'on data pins and propagated clocks.'
IDEAL_CLOCK_COMPARISON = 'For an ideal clock, compare the `Slew` column at `mem/CLK` with the measured range by hand.'


def guide_section():
    text = (ROOT / 'docs/guide/digital-flow.md').read_text(encoding='utf-8')
    return text.split('## Use an explicit SRAM instance', 1)[1].split('\n## ', 1)[0]


def write_receiver_views(root, slow_setup_ns):
    directory = root / 'liberty'
    directory.mkdir(exist_ok=True)
    for corner, (_, _, label) in CORNERS.items():
        setup_ns = slow_setup_ns if corner == 'ss' else 0.04
        setup = '' if setup_ns is None else f'''
      timing () {{
        related_pin : "CLK";
        timing_type : setup_rising;
        rise_constraint (constraint) {{ values ("{setup_ns}"); }}
        fall_constraint (constraint) {{ values ("0.039"); }}
      }}'''
        library = f'''library (zpdk45_std__{label}__max) {{
  time_unit : "1ns";
  lu_table_template (constraint) {{
    index_1 ("0.01");
    index_2 ("0.01");
  }}
  cell (DFF_X1) {{
    pin (D) {{{setup}
    }}
  }}
}}
'''
        (directory / f'zpdk45_std__{label}__max.lib').write_text(library, encoding='utf-8')


def synthetic_collection(contract):
    """Build timing and supply samples using the collector's units and keys."""
    rows = []

    def clock(corner, pin, mode, slew, passing):
        case = Case('clock', corner, row=3, history=1, pin=pin, mode=mode,
                    clock_ps=slew, load_ff=4)
        piece = f'{corner}-{pin}-{mode}-{slew}'
        fail, passed = piece + '-fail', piece + '-pass'
        rows.append(dict(case=asdict(case), fail_ps=passing - 0.5, pass_ps=passing, resolution_ps=1,
                         fail_piece=fail, pass_piece=passed, trials=[fail, passed]))

    pins = [pin for port in contract.data['ports_in_order'] if port['direction'] == 'input'
            for pin in contract.port_bits[port['name']]]
    for index, corner in enumerate(CORNERS_ORDER):
        read_pair = ('read/write', 'write/read', 'read/read')[index]
        base = index * 10
        clock(corner, PERIOD, read_pair, 160, 731.25 + base)
        clock(corner, PERIOD, read_pair, 2, 721.25 + base)
        for slew in GRID.slews_ps:
            clock(corner, PERIOD, 'write/write', slew, 751.5 + base + slew)
            clock(corner, 'min_pulse_width_high', 'write/write', slew, 181 + base + slew)
            clock(corner, 'min_pulse_width_low', 'read/write', slew, 182 + base + slew)
        for pin in pins:
            for edge, capacitance in (('rise', 0.5), ('fall', 0.75)):
                for slew in GRID.slews_ps:
                    case = Case('capacitance', corner, pin=pin, direction=edge, data_ps=slew)
                    rows.append(dict(case=asdict(case), piece=f'{pin}-{edge}-{slew}',
                                     evidence=dict(capacitance_ff=capacitance + index + slew / 1000)))
        for word in range(4):
            case = Case('standby', corner, word=word)
            rows.append(dict(case=asdict(case), piece=f'word-{word}',
                             evidence=dict(leakage_uw=1 + index + word / 10, standby_ua=word + 1)))
        for load, rise, history, row in ((0.25, 1, 0, 0), (4, 2, 1, 3), (8, 3, 0, 0), (16, 4, 1, 3)):
            case = Case('read', corner, row=row, history=history, clock_ps=20, load_ff=load,
                        word=1 if history else 2)
            rows.append(dict(case=asdict(case), piece=f'energy-{load}',
                             evidence=dict(timing={}, energy_fj=dict(read=1 + base + rise,
                                                                    write=3 + base + rise))))
    return dict(complete=True, bounds=summarize(rows, contract), samples=rows)


def synthetic_record(collection):
    """Keep the data and endpoint indexes used by the compact record renderer."""
    bounds = deepcopy(collection['bounds'])
    energy = {}
    for row in bounds['access_energy']:
        case = row['case']
        group = 'overload' if case['load_ff'] > 4 else 'legal'
        point = case['corner'], row['access'], group
        energy.setdefault(point, []).append(row)
    key = itemgetter('energy_fj')
    bounds['access_energy'] = [dict(point=point, minimum=min(rows, key=key), maximum=max(rows, key=key))
                               for point, rows in sorted(energy.items())]
    brackets, endpoints = {}, {}
    for clock in (row for row in collection['samples'] if row['case']['kind'] == 'clock'):
        passed, failed = clock['pass_piece'], clock['fail_piece']
        brackets[passed] = {field: clock[field] for field in ('fail_piece', 'fail_ps', 'pass_ps')}
        words = dict.fromkeys((str(cycle) for cycle in range(4, 10)), 1)
        settled = {cycle: {'DOUT[0]': [0.95, 1], 'DOUT[1]': [0, 0.05]} for cycle in words}
        endpoints[passed] = dict(interval_ps=clock['pass_ps'], readback=settled, expected_words=words,
                                 clipped_clock_edges=[], failures=[])
        unsettled = dict(settled)
        unsettled['8'] = {'DOUT[0]': [0.7, 0.95], 'DOUT[1]': [0, 0.05]}
        endpoints[failed] = dict(endpoints[passed], interval_ps=clock['fail_ps'], readback=unsettled,
                                 failures=['8: follow-up read at row 3 could not resolve expected word 1'])
    return dict(provenance=SYNTHETIC, bounds=bounds, brackets=brackets, clock_endpoints=endpoints)


class SramTimingPages(unittest.TestCase):
    def setUp(self):
        self.contract = load_contract()
        build = ROOT / 'build'
        build.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(TemporaryDirectory(prefix='sram-timing-pages-', dir=build)))
        contract_path = self.work / CONTRACT_PATH.relative_to(ROOT)
        contract_path.parent.mkdir(parents=True)
        contract_path.write_bytes(CONTRACT_PATH.read_bytes())
        write_receiver_views(self.work, 0.0498)
        self.collection = synthetic_collection(self.contract)
        self.path = self.work / 'sram/liberty/record.json'
        self.path.parent.mkdir(parents=True)
        self.record = synthetic_record(self.collection)

    def render_record(self):
        self.path.write_text(json.dumps(self.record), encoding='utf-8')
        record = json.loads(self.path.read_bytes())
        return '\n'.join(sram_measured_lines(record, self.contract)).encode('utf-8')

    def test_period_and_per_slew_rows_match_the_collection(self):
        page = self.render_record()
        self.assertEqual(page, self.render_record())
        summary = '\n'.join(sram_period_lines(self.collection)).encode('utf-8')
        self.assertTrue(page.startswith(summary))
        content = page.decode('utf-8')
        self.assertIn('| TT | 731.25 | read/write | 911.5 |', content)
        self.assertIn('| TT | 341 | 342 |', content)
        self.assertIn('| TT | Read-inclusive period | read/write | 160 | 3 | 730.75 | 731.25 | '
                      'cycle 8, expected `01` (unsettled) |', content)
        bounds = self.collection['bounds']
        by_point = {row['point']: row['most_restrictive']['value'] for row in bounds['write_only_periods']}
        for slew in GRID.slews_ps:
            periods = ' | '.join(f'{by_point[corner, PERIOD, slew]:.12g}' for corner in CORNERS_ORDER)
            self.assertIn(f'| {slew} | {periods} |', content)

    def test_changed_read_winner_and_overload_energy_change_only_their_rows(self):
        page = self.render_record().decode('utf-8')
        bounds = self.record['bounds']
        read = next(row['most_restrictive'] for row in bounds['minimum_period'] if row['point'] == ('tt',))
        bracket = self.record['brackets'][read['piece']]
        read['value'] = bracket['pass_ps'] = 731.5
        self.assertEqual(self.render_record().decode('utf-8'), page.replace('731.25', '731.5'))
        read['value'] = bracket['pass_ps'] = 731.25
        overload = next(row for row in bounds['access_energy'] if row['point'] == ('tt', 'read', 'overload'))
        overload['maximum']['energy_fj'] = 6.25
        self.assertEqual(self.render_record().decode('utf-8'),
                         page.replace('| TT | read | Overload | 4–5 |',
                                      '| TT | read | Overload | 4–6.25 |'))

    def test_energy_load_history_and_power_values(self):
        content = self.render_record().decode('utf-8')
        self.assertIn('| TT | read | Legal | 2–3 | 0.25 fF, 20 ps, row 0, complementary, word `10` | '
                      '4 fF, 20 ps, row 3, matching, word `01` |', content)
        self.assertIn('| SS | write | Overload | 16–17 |', content)
        self.assertIn('| `CLK` | 0.66 / 0.91 | 1.66 / 1.91 | 2.66 / 2.91 |', content)
        self.assertIn('| FF | 3.3 | 4 | `11` |', content)
        self.assertIn('as `cell_leakage_power` in µW', content)
        self.assertIn('`bounds.access_energy` entries give gross energy', content)
        self.assertIn('[Measurement record](../sram/liberty/record.json)', content)

    def test_replay_scope_uses_record_counts(self):
        self.record['cases'] = dict(completed_cases=1234, verified_decks=5678,
                                    verified_replay_bounds=['read', 'write'])
        plain = ' '.join(self.render_record().decode('utf-8').split())
        self.assertIn('2 independent electrical replay decks from the original collection of 1,234 cases', plain)
        self.assertIn('The samples check verifies that inventory, the compact record’s 5,678 deck receipts', plain)

    def test_record_free_page_and_explicit_collection_path(self):
        content = '\n'.join(sram_timing_lines(self.work))
        self.assertIn('Release timing remains unqualified.', content)
        self.assertNotIn('| Liberty minimum (ps) |', content)
        self.render_record()
        with self.assertRaisesRegex(ValueError, 'require measured provenance'):
            sram_timing_lines(self.work)
        explicit = '\n'.join(sram_timing_lines(self.work, self.collection))
        self.assertTrue(explicit.endswith('\n'.join(sram_period_lines(self.collection))))

    def test_receiver_setup_uses_the_liberty_views_in_each_tree(self):
        other = self.work / 'other'
        contract_path = other / CONTRACT_PATH.relative_to(ROOT)
        contract_path.parent.mkdir(parents=True)
        contract_path.write_bytes(CONTRACT_PATH.read_bytes())
        write_receiver_views(other, 0.0482)
        for root, setup_ps in ((self.work, 49.8), (other, 48.2)):
            with self.subTest(setup_ps=setup_ps):
                self.assertIn(f'DFF_X1 setup, rounded up from {setup_ps:g} ps',
                              '\n'.join(sram_timing_lines(root)))

    def test_receiver_setup_requires_the_slow_view_setup_arc(self):
        write_receiver_views(self.work, None)
        slow_label = CORNERS['ss'][2]
        with self.assertRaisesRegex(ValueError, rf'{slow_label}.*DFF_X1.*setup'):
            sram_timing_lines(self.work)

    def test_receiver_setup_reports_the_configured_view_count(self):
        with patch.dict(CORNERS, tt=CORNERS['tt'], ff=CORNERS['ff'], clear=True):
            content = '\n'.join(sram_timing_lines(self.work))
        self.assertIn('40 ps across the two maximum timing libraries', content)

    def test_guide_shows_the_installed_views_and_explicit_ports(self):
        section = guide_section()
        base = self.contract.data['library']
        for name in _view_names(self.contract):
            self.assertIn(f'`{base}{name}`', section)
        for view in ('min', 'max'):
            self.assertIn(f'`{base}liberty/{library_name(self.contract, "tt", view)}.lib`', section)
        for _, _, tag in CORNERS.values():
            self.assertIn(tag, section)
        verilog, = re.findall(r'^\x60\x60\x60verilog\n(.*?)^\x60\x60\x60$', section, flags=re.M | re.S)
        self.assertIn(f'{self.contract.data["master"]} mem (', verilog)
        self.assertEqual(re.findall(r'\.(\w+)\(', verilog),
                         [port['name'] for port in self.contract.data['ports_in_order']])
        self.assertIn('source [file join $env(ZPDK45_KIT) libs.tech openroad zpdk45_sram.tcl]', section)
        self.assertIn('zpdk45::load_sram tt', section)
        self.assertIn(f'set_max_transition {max(GRID.slews_ps) / 1000:g} [current_design]', section)

    def assert_pin_limit_text(self, plain):
        self.assertIn(DRIVE_RATING, plain, 'rating scope must name characterized drive')
        self.assertNotIn(UNIVERSAL_RATING, plain)
        self.assertIn(LOAD_FLOOR, plain, 'the sampled load floor must be stated')
        self.assertIn('There is no lower load check.', plain)
        self.assertIn(SLEW_CHECK_SCOPE, plain, 'the upper slew check must identify the pins it covers')
        self.assertIn(IDEAL_CLOCK_COMPARISON, plain, 'an ideal clock needs a manual slew comparison')

    def test_published_pages_state_sram_input_limits(self):
        limits = '\n'.join(sram_timing_lines(ROOT))
        guide = guide_section()
        notes = (ROOT/'docs/release-notes.md').read_text(encoding='utf-8')
        record = json.loads((ROOT/'sram/liberty/record.json').read_bytes())
        self.assertEqual(tuple(record['grid']['loads_ff']), GRID.loads_ff)
        self.assertEqual(tuple(record['grid']['slews_ps']), GRID.slews_ps)
        legal_load = max(row['point'][4] for row in record['bounds']['propagation']
                         if not row['beyond_maximum_load'])
        self.assertEqual(legal_load, max_load_ff(self.contract))
        slew_min, slew_max = min(GRID.slews_ps), max(GRID.slews_ps)
        for page in (limits, guide):
            plain = ' '.join(page.split())
            self.assert_pin_limit_text(plain)
            self.assertIn(f'{slew_min:g}–{slew_max:g} ps', plain)
            self.assertIn('extrapolates the read tables without a warning', plain)
            self.assertIn('`TIEHI/Y` and `TIELO/Y`', plain)
        guide_plain = ' '.join(guide.split())
        self.assertIn(f'{slew_min / 1000:.3f}–{slew_max / 1000:.3f} ns', guide_plain)
        self.assertIn(f'checks the {slew_max / 1000:.3f} ns upper bound', guide_plain)
        self.assertIn(f'Liberty sets a {legal_load:g} fF maximum per `DOUT` bit', guide_plain)
        self.assertIn(f'set_load {min(GRID.loads_ff) / 1000:.5f} [all_outputs]', guide)
        clock_pin = self.contract.data['sample']['pin']
        cap_rows = [row for row in record['bounds']['power'] if row['case']['pin'] == clock_pin]
        clock_caps = [max(row['evidence']['capacitance_ff'] for row in cap_rows if row['case']['corner'] == corner)
                      for corner in CORNERS_ORDER]
        clock_loads = ', '.join(f'{cap:.2f} fF at {corner.upper()}'
                                for corner, cap in zip(CORNERS_ORDER, clock_caps, strict=True))
        for page in (limits, guide, notes):
            plain = ' '.join(page.split())
            self.assertIn(f'{round(max(clock_caps))} fF ({clock_loads})', plain)
            self.assertIn('release 1.1 has no characterized kit driver for this load', plain.lower())
        notes_plain = ' '.join(notes.split())
        self.assertIn(f'{DRIVE_RATING} (`TIEHI/Y` and `TIELO/Y` have no rating)', notes_plain)
        self.assertNotIn(UNIVERSAL_RATING, notes_plain)
        self.assertIn('The timing was measured in circuit simulations.', limits)
        self.assertIn('marks that the raw data file was written during collection.', limits)
        self.assertNotIn('cases.provisional', limits)
        self.assertIn('report_checks -path_delay min_max -format full_clock_expanded -fields {slew}', guide)
        self.assertIn('report_slews -digits 3 {mem/A[0]}', guide)
        self.assertIn('report_check_types -max_slew -violators -max_count 10', guide)
        self.assertIn('report_net -digits 5 {dout[0]}\n    report_net -digits 5 {dout[1]}', guide)
        self.assertIn('report_net -digits 5 clk_net', guide)
        self.assertIn('report_check_types -max_capacitance -max_count 10 -digits 5', guide)
        self.assertIn('    make pdk\n    python checks/sram/timing/check.py --out build/sram-timing.json', guide)

    def test_pin_limit_prose_rejects_wrong_scopes_and_missing_bounds(self):
        pages = {'guide': guide_section(), 'limits': '\n'.join(sram_timing_lines(ROOT))}
        for name, section in pages.items():
            page = ' '.join(section.split())
            self.assert_pin_limit_text(page)
            for original, change, diagnostic in (
                (DRIVE_RATING, UNIVERSAL_RATING, 'rating scope must name characterized drive'),
                (LOAD_FLOOR, '', 'the sampled load floor must be stated'),
                (SLEW_CHECK_SCOPE, 'on all pins.', 'the upper slew check must identify the pins it covers'),
                (IDEAL_CLOCK_COMPARISON, '', 'an ideal clock needs a manual slew comparison'),
            ):
                with self.subTest(page=name, diagnostic=diagnostic), self.assertRaisesRegex(AssertionError, diagnostic):
                    self.assert_pin_limit_text(page.replace(original, change))
