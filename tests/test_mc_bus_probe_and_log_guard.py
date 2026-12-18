# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check quoted bus probes, sweep continuation invariance and the solution-table log filter."""
import re
import unittest

from tools.zpdk45_mc import FAMILIES, _deck, build_deck, check_log, probes, run, spice_output

PARAMETERS = dict(correlation_length=1e-6, families={
    family: dict(avt=0, amu=0, spatial_vt=0, spatial_mu=0) for family in FAMILIES})
HEAD = ('Initial Transient Solution\n--------------------------\n\n'
        'Node                                   Voltage\n----                                   -------\n')
ROWS = ('in                                           1\nerror                                     0.75\n'
        'failed                                     0.5\nwarning                                  -1.5e-05\n'
        'v1#branch                             -0.00075\n')


def log(rows=ROWS, tail=''):
    return ('** ngspice-44.2 : Circuit level simulation program\nUsing KLU as Direct Linear Solver\n'
            + HEAD + rows + '\n' + tail + 'ZPDK45_BATCH_COMPLETE\n')


def transient_log(first='first', extra=''):
    """Run a real ngspice transient so the log carries the Initial Transient Solution table."""
    text = _deck(f'V1 in 0 1\nRa in {first} 1k\nRb {first} error 1k\nRc error failed 1k\n'
                 f'Rd failed warning 1k\nRe warning 0 1k\n{extra}\n.options klu',
                 ['tran 1n 3n', 'wrdata transient.dat v(in)'])
    return spice_output('ngspice', text, lambda work, log: log)


def simulate(circuit, sweep=(.25, .5, .75, 1.), **kwargs):
    deck = build_deck([], 'tt', 0, PARAMETERS, terminals={}, circuit=circuit, sweep=sweep,
                      sweep_node='in', **kwargs)
    return deck, run(deck)


class McBusProbeAndLogGuardTest(unittest.TestCase):
    def test_bus_bit_probes_run_in_live_ngspice(self):
        circuit = ('Rtop in out[0] 1k\nRbot out[0] 0 1k\nRbus in bus[15] 1k\nRb2 bus[15] 0 3k\n'
                   'Rp in plain 1k\nRp2 plain 0 1k')
        deck, data = simulate(circuit, save=['v(out[0])', 'v(bus[15])', 'v(plain)'])
        self.assertEqual(deck.vectors[-3:], ('v(out[0])', 'v(bus[15])', 'v(plain)'))
        self.assertIn(' @m_zmc_four[delvto] "v(out[0])" "v(bus[15])" v(plain)\n', deck.text)
        for index, bias in enumerate(deck.sweep):
            self.assertAlmostEqual(data[index, -3], bias / 2, places=9)
            self.assertAlmostEqual(data[index, -2], bias * .75, places=9)
            self.assertAlmostEqual(data[index, -1], bias / 2, places=9)

    def test_generated_save_and_wrdata_quote_every_bracketed_probe(self):
        for node in ('out[0]', 'out]', 'a[0', 'sub.x[1]:y', 'a[0][1]'):
            with self.subTest(node=node):
                probe = f'v({node})'
                deck, data = simulate(f'Ra in {node} 1k\nRb {node} 0 1k', save=[probe, 'v(in)'])
                for command in ('save', 'wrdata'):
                    lines = [line for line in deck.text.splitlines() if line.startswith(command + ' ')]
                    self.assertTrue(lines and all(f'"{probe}"' in line.split() for line in lines), lines)
                    self.assertNotIn('"v(in)"', ' '.join(lines))
                self.assertEqual(data[:, -2].tolist(), [bias / 2 for bias in deck.sweep])

    def test_invalid_probe_syntax_is_rejected_before_ngspice(self):
        for probe in ('v(out[0])" ; shell id', 'v(out[0', 'v(a b)', 'v(out[0])\nquit', 'v("a")'):
            with self.subTest(probe=probe):
                with self.assertRaisesRegex(ValueError, 'SPICE probes'):
                    probes([probe])
                with self.assertRaisesRegex(ValueError, 'SPICE probes'):
                    build_deck([], 'tt', 0, PARAMETERS, terminals={}, save=[probe])

    def test_earlier_bias_points_ignore_appended_sweep_points(self):
        # Positive feedback gives a bistable node whose branch depends on the path.
        circuit = 'Bx x 0 I=v(x)-(.5+.5*tanh(8*(v(x)-.5)+6*(v(in)-.5)))\nRx x 0 1G'
        grid = [i / 8 for i in range(8, -1, -1)]
        _, first = simulate(circuit, sweep=grid, save=['v(x)'])
        _, second = simulate(circuit, sweep=grid[:-1] + [.1, 0.], save=['v(x)'])
        count = len(grid) - 1  # Nonce-keyed canary columns differ by run, so compare bias and v(x).
        self.assertEqual(first[:count, [0, -1]].tolist(), second[:count, [0, -1]].tolist())
        self.assertGreater(abs(first[0, -1] - first[count // 2, -1]), .1)

    def test_user_nodes_named_like_diagnostics_pass_live_ngspice(self):
        circuit = 'Ra in error 1k\nRb error failed 1k\nRc failed warning 1k\nRd warning 0 1k'
        _, data = simulate(circuit, save=['v(error)', 'v(failed)', 'v(warning)'])
        for index, bias in enumerate((.25, .5, .75, 1.)):
            for column, share in zip((-3, -2, -1), (.75, .5, .25)):
                self.assertAlmostEqual(data[index, column], bias * share, places=9)

    def test_check_log_ignores_only_numeric_table_rows(self):
        check_log(0, log())
        for line in ('Error: no convergence in transient', 'Warning: singular matrix',
                     'doAnalyses: TRAN:  Timestep too small; failed'):
            with self.subTest(after=line), self.assertRaisesRegex(ValueError, 'ngspice rejected'):
                check_log(0, log(tail=line + '\n'))
            with self.subTest(inside=line), self.assertRaisesRegex(ValueError, 'ngspice rejected'):
                check_log(0, log(rows=ROWS.replace('failed', line + '\nfailed')))

    def test_check_log_rejects_spoofed_table_rows(self):
        for row in ('error   failed to converge', 'error   nan', 'error   inf', 'Error:   1',
                    'error   1 failed', 'error   0.5 extra', 'singular matrix   1x'):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, 'ngspice rejected'):
                check_log(0, log(rows=ROWS + row + '\n'))
        with self.assertRaisesRegex(ValueError, 'ngspice rejected'):  # row outside any table
            check_log(0, log(tail='error                           0.000000e+00\n'))
        with self.assertRaisesRegex(ValueError, 'ngspice rejected'):  # table has ended
            check_log(0, log(tail='error   0.5\n'))

    def test_check_log_requires_a_titled_table_and_finite_values(self):
        columns = HEAD.split('\n\n', 1)[1]
        prefix = '** ngspice-44.2 : Circuit level simulation program\nUsing KLU as Direct Linear Solver\n'
        done = 'ZPDK45_BATCH_COMPLETE\n'
        for name, text in (
                ('untitled table', prefix + columns + ROWS + '\n' + done),
                ('other title', log().replace('Initial Transient Solution', 'Unrelated Output')),
                ('title not adjacent', log().replace('\n\nNode', '\nnote\n\nNode', 1)),
                ('index wraps to the last line', '---- -------\nwarning 0\n' + prefix + done + 'Node Voltage\n'),
                ('float overflow', log(rows=ROWS + 'error 1e309\n')),
                ('overflow ends the table', log(rows=ROWS + 'in -1.8e308\nwarning 0\n')),
                ('blank line ends the table', log().replace('\n\nZPDK45', '\n\nerror 0\nZPDK45'))):
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'ngspice rejected'):
                check_log(0, text)
        check_log(0, log(rows=ROWS + 'a/b 1\nn-1 -2.5e-3\n'))

    def test_colon_terminated_node_names_stay_in_the_table_but_diagnostics_do_not(self):
        check_log(0, log(rows=ROWS.replace('error', 'tap:   ').replace('failed', 'bus:  ') + 'tap: 0.6\nerror 0.6\n'))
        for name in ('duplicate_count:', 'unfailed:', 'tap.warning:'):
            with self.subTest(name=name):
                check_log(0, log(rows=ROWS + f'{name} 0.1\nerror 0.6\n'))
        for row in ('Error: 0', 'Error: 1', 'Warning: 0.0', 'Fatal: 1', 'Failed: 2', 'warning: -1e-3',
                    'Abort: 0'):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, 'ngspice rejected'):
                check_log(0, log(rows='tap: 0.6\n' + row + '\nerror 0.6\n'))

    def test_valid_transient_node_names_pass_live_ngspice(self):
        for first in ('first', 'ordinary-node', 'a/b', 'n_1', 'sub.x[1]:y', 'tap:', 'bus:',
                      'duplicate_count:', 'unfailed:', 'tap.warning:'):
            with self.subTest(node=first):
                text = transient_log(first)
                self.assertIn('Initial Transient Solution', text)
                self.assertRegex(text, rf'(?m)^{re.escape(first)} +0\.8$')
        with self.assertRaisesRegex(ValueError, 'Timestep too small'):
            transient_log(extra='Bbad bad 0 V=time<0.5n?0:(v(bad)>0.5?0:1)')

    def test_check_log_still_requires_klu_version_and_completion(self):
        good = log()
        for text in (good.replace('Using KLU as Direct Linear Solver', ''),
                     good.replace('ngspice-44.2', 'ngspice-44.1'),
                     good.replace('ZPDK45_BATCH_COMPLETE\n', ''), good + 'ZPDK45_BATCH_COMPLETE\n'):
            with self.subTest(text=text[:60]), self.assertRaises(ValueError):
                check_log(0, text)
        with self.assertRaises(ValueError):
            check_log(1, good)

