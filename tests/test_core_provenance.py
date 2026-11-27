# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Retained model derivation, unchanged inputs and generated user limits."""
import copy
import hashlib
import json
from pathlib import Path
import unittest
from models.fit.run import parse_library
from models.fit.physical_oxide import validate_card, build_starts, decode, encode
from models.fit.config import RANGE
from models.fit.junction_geometry import apply
from models.fit.shipped import symmetric_channel_capacitances, render as render_card
from models.fit.limits import render

ROOT=Path(__file__).resolve().parents[1]
LOG=ROOT/'models/fit/log/shipped'


class ProvenanceTests(unittest.TestCase):
    def test_svt_verification_pins_the_simulator_adapter(self):
        ledger = json.loads((LOG/'provenance.json').read_text())
        adapter = 'models/fit/spice.py'
        digest = hashlib.sha256((ROOT/adapter).read_bytes()).hexdigest()
        self.assertEqual(ledger['verification_inputs'][adapter], digest)

    def test_selected_checkpoints_reproduce_every_shipped_parameter(self):
        vectors=parse_library((ROOT/'models/lib/zpdk45.lib').read_text())
        ledger=json.loads((LOG/'provenance.json').read_text())
        for p in ('n','p'):
            name=p+'-S2.json';blob=(LOG/name).read_bytes();fit=json.loads(blob)
            self.assertEqual(hashlib.sha256(blob).hexdigest(),ledger['selected_logs'][name]['sha256'])
            self.assertEqual(fit['status'],'COMPLETED')
            self.assertEqual(fit['start'],'S2')
            parameters, changes = symmetric_channel_capacitances(fit['parameters'])
            expected={'level':54,'version':4.8,'tnom':27,**apply(parameters),**RANGE,'binunit':1}
            self.assertEqual(vectors[p],expected)
            self.assertEqual(ledger['post_fit_steps'][0]['changes'][p], changes)
            validate_card(fit['parameters'])
        for name,digest in ledger['targets'].items():
            self.assertEqual(hashlib.sha256((ROOT/'models/targets'/name).read_bytes()).hexdigest(),digest)
        for name in ('read-log.md','method-read-log.md'):
            text=(LOG/name).read_text()
            self.assertIn('models/targets/nmos.json',text)
            self.assertIn('models/fit/measure.py',text)
        text, step = render_card()
        self.assertEqual(text, (ROOT/'models/lib/zpdk45.lib').read_text())
        self.assertEqual(ledger['post_fit_steps'], step)

    def test_default_derived_starts_and_oxide_refusals(self):
        records=json.loads((LOG/'starts.json').read_text())
        for p in ('n','p'):
            stored=records['starts'][p]
            generated=build_starts(stored['defaults'],p)
            for a,b in zip(generated,stored['starts']):
                self.assertEqual(a['parameters'],b['parameters'])
                self.assertEqual(a['seed'],b['seed'])
                self.assertEqual(a.get('draw'),b.get('draw'))
            parameters=generated[0]['parameters']
            for field,value in [('toxp',1.6e-9),('epsrox',4),('toxe',3e-9),('toxm',0),('dtox',0),('vth0',float('nan'))]:
                with self.subTest(field=field),self.assertRaises(ValueError):
                    validate_card(dict(parameters,**{field:value}))
            coordinates=encode(parameters,p)
            with self.assertRaises(ValueError):decode(coordinates[:-1],p)

    def test_completed_losses_explain_selected_starts(self):
        ledger = json.loads((LOG/'provenance.json').read_text())
        losses = ledger['completed_fit_losses']
        self.assertEqual(set(losses), {p+'-S'+str(i) for p in 'np' for i in range(3)})
        for p in 'np':
            candidates = {name: row for name, row in losses.items() if name.startswith(p+'-')}
            self.assertTrue(all(row['status'] == 'COMPLETED' for row in candidates.values()))
            self.assertEqual(min(candidates, key=lambda name: candidates[name]['final_loss']), p+'-S2')
            fit = json.loads((LOG/(p+'-S2.json')).read_text())
            self.assertEqual(losses[p+'-S2']['final_loss'], fit['final_loss'])

    def test_limits_generated_from_data(self):
        self.assertEqual((ROOT/'docs/limits.md').read_text(),render())

    def test_leakage_currents_are_outside_the_digital_preview(self):
        section = render().split('## Leakage currents\n', 1)[1].split('\n## ', 1)[0]
        self.assertNotIn('digital preview', section)

    def test_limits_describe_model_scope_and_dimension_rounding(self):
        text = render()
        for phrase in ('user `.model` statements before or after the instance',
                       'Models beside their',
                       'relative 1e-9',
                       'nearest whole',
                       'zpdk45_refuse_<reason>',
                       'keeps the previous circuit and exits',
                       'Every later point repeats the last good result',
                       'Source the netlist again to continue',
                       'only in an enclosing',
                       'sourcing 200 instances',
                       'for every sample',
                       'minimum or above',
                       '`nf={1.17u/90n}`',
                       '`Warning: redefinition of .subckt …, ignored`'):
            self.assertIn(phrase, text)
        self.assertNotIn('exactly one section', text)
        self.assertNotIn('retains probes of both loading orders', text)

    def test_library_readmes_describe_model_compatibility(self):
        for name in ('mc', 'corner', 'fit', 'passive'):
            with self.subTest(readme=name):
                text = (ROOT/'models'/name/'README.md').read_text()
                for phrase in ('mismatch subcircuits work beside top-level',
                               'MOS, diode, switch and resistor',
                               'only in an enclosing subcircuit fails',
                               'Keep that model beside its MOS device'):
                    self.assertIn(phrase, text)
                self.assertNotIn('causes a Monte Carlo mismatch subcircuit to fail', text)
