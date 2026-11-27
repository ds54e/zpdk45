# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Light structural, scoring, clean-room and orchestration checks; no simulator."""
import math
import copy
from pathlib import Path
import re
import tempfile
import subprocess
import sys
from types import SimpleNamespace
import argparse
import unittest
from unittest.mock import patch

from models.fit.config import RANGE, FIXED_INPUTS, bounds, flavour, library
from models.fit.run import parse_library, pending_result, physical_names
from models.fit.scoring import RESIDUAL_DEFINITION, assess, assess_all, targets, numeric_residual
from models.fit.spice import Deadline, MeasurementError, ExtractionError, DependencyError, Simulator
from models.fit.measure import Measurements, threshold, ft_peak

ROOT=Path(__file__).resolve().parents[1]
FORBIDDEN=re.compile(r'\b(?:ptm|freepdk|ncsu|openram)\b',re.I)


def contaminated(paths):
    return [str(p) for p in paths if FORBIDDEN.search(p.read_text(errors='ignore'))]


class ModelLibraryTests(unittest.TestCase):
    def test_generated_four_terminal_bsim4_and_range(self):
        text=(ROOT/'models/lib/zpdk45.lib').read_text()
        self.assertRegex(text,r'(?m)^\.lib tt$')
        self.assertRegex(text,r'(?m)^\.endl tt$')
        parameters=parse_library(text)
        self.assertEqual(set(parameters),{'n','p'})
        for p,values in parameters.items():
            self.assertEqual(values['level'],54)
            self.assertEqual(values['version'],4.8)
            self.assertEqual(values['tnom'],27)
            self.assertEqual({k:values[k] for k in RANGE},RANGE)
            self.assertEqual(values['igcmod'],1)
            self.assertEqual(values['igbmod'],1)
        self.assertNotRegex(text,r'(?im)^\.subckt')
        self.assertEqual(set(re.findall(r'(?im)^\.model\s+(\S+)',text)),{'nfet_core.1','pfet_core.1'})

    def test_generator_matches_declared_range(self):
        vectors={p:{**{k:v for k,(v,_) in flavour(p).items()},**FIXED_INPUTS[p]} for p in ('n','p')}
        for values in parse_library(library(vectors)).values():
            for key,value in RANGE.items():self.assertEqual(values[key],value)

    def test_clean_room_scan(self):
        paths=list((ROOT/'models/lib').glob('*'))
        paths += [p for p in (ROOT/'models/fit').rglob('*.py') if 'log' not in p.relative_to(ROOT/'models/fit').parts]
        self.assertEqual(contaminated([p for p in paths if p.is_file()]),[])

    def test_scan_negative_control(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'bad.txt';p.write_text('prefix OpenRAM suffix')
            self.assertEqual(contaminated([p]),[str(p)])
            p.write_text('innocuous words')
            self.assertEqual(contaminated([p]),[])

    def test_scope_and_missing_measurements_fail(self):
        all_ids=set()
        for p in ('n','p'):
            rows=targets(p)
            self.assertEqual(len(rows),30)
            self.assertEqual(len(assess_all(p,{})),30)
            self.assertTrue(all(r['verdict']=='FAIL' and 'measurement error' in r['cause'] for r in assess_all(p,{})))
            all_ids.update(r['id'] for r in rows)
        self.assertEqual(len(all_ids),56)
        pending=pending_result()
        self.assertEqual(pending['execution'],'NOT_RUN')
        self.assertTrue(all(r['verdict']=='NOT_TESTED' and r['value'] is None for r in pending['rows']))

    def test_scoring_original_tolerances(self):
        rows={r['id']:r for r in targets('n')}
        cases=[('N-S-01',0.32,True),('N-S-01',0.351,False),
               ('N-S-03',680,True),('N-S-03',880,True),('N-S-03',679,False),
               ('N-S-04',10,True),('N-S-04',40,True),('N-S-04',41,False),
               ('N-S-08',199.9,False),('N-S-08',200,True),('N-S-08',500.1,False),
               ('N-S-09',135,True),('N-S-09',180.1,False),
               ('N-L-04',-1,False),('N-L-04',0.05,True),('N-L-04',0.051,False),
               ('N-P-01',3*10**0.5,True),('N-P-01',220,False),
               ('N-L-09',-0.8,True),('N-L-09',0.8,False),
               ('G-01',1.5,True),('G-01',1.8,False)]
        for identifier,value,passed in cases:
            with self.subTest(row=identifier,value=value):
                self.assertEqual(assess(rows[identifier],{identifier:value})['verdict'],'PASS' if passed else 'FAIL')
        for bad in (math.nan,math.inf,None,'bad',True):
            self.assertEqual(assess(rows['N-S-01'],{'N-S-01':bad})['verdict'],'FAIL')

    def test_owner_approved_g03_revision_without_editing_targets(self):
        old=copy.deepcopy(next(row for row in targets('n') if row['id']=='G-03'))
        old['value']={'text':'23.0','centre':23.0}
        old['tolerance']={'text':'Derived (exact)','kind':'derived','exact':True}
        self.assertEqual(assess(old,{'G-03':23.02})['verdict'],'FAIL')
        revised=copy.deepcopy(old)
        revised['value']={'text':'23.02','centre':23.02}
        revised['tolerance']={'text':'± 0.01 %','kind':'rel','amount':0.01,'unit':'%'}
        for value in (23.02,23.02*(1-0.0001),23.02*(1+0.0001)):
            self.assertEqual(assess(revised,{'G-03':value})['verdict'],'PASS')
        for value in (23.0,23.02*(1-0.000101),23.02*(1+0.000101)):
            self.assertEqual(assess(revised,{'G-03':value})['verdict'],'FAIL')

    def test_derived_and_flicker_components(self):
        rows={r['id']:r for r in targets('n')}
        self.assertEqual(assess(rows['N-L-02'],{'N-L-01':0.35,'N-L-02':0.34})['verdict'],'PASS')
        self.assertEqual(assess(rows['N-L-02'],{'N-L-01':0.35,'N-L-02':0.33})['verdict'],'FAIL')
        for value,verdict in [({'S_fb':4e-12,'omega':1.2},'PASS'),
                ({'S_fb':9e-12,'omega':1.2},'FAIL'),({'S_fb':4e-12,'omega':2},'FAIL')]:
            result=assess(rows['N-L-10'],{'N-L-10':value})
            self.assertEqual(result['verdict'],verdict)
            self.assertEqual(len(result['residuals']),2)

    def test_bounds_do_not_freeze_flavour(self):
        for p in ('n','p'):
            for name,(lo,hi,transform,reason) in bounds(p).items():
                self.assertLess(lo,hi,name)
                self.assertTrue(reason)
                self.assertIn(transform,('log','linear'))
                if transform=='log':self.assertGreater(lo,0)
            for name,(value,reason) in flavour(p).items():
                self.assertTrue(reason)
                if name not in ('igcmod','igbmod','fnoimod'):self.assertIn(name,bounds(p))
        self.assertEqual(bounds('n')['vsat'][1],1.6e5)
        self.assertEqual(bounds('p')['vsat'][1],1e5)
        self.assertEqual(len(physical_names()),22)

    def test_default_parser_and_empty_default_negative(self):
        simulator=Simulator()
        with patch.object(simulator,'execute',return_value=' BSIM4 models\n toxe 3e-09\n vth0 -0.7\n ngate 0\n'):
            values,_=simulator.defaults('p')
            self.assertEqual(values,{'toxe':3e-9,'vth0':-0.7,'ngate':0})
        with patch.object(simulator,'execute',return_value='unexpected output'):
            with self.assertRaises(RuntimeError):simulator.defaults('n')

    def test_deadline_and_polarity_deck(self):
        with patch('models.fit.spice.time.monotonic',return_value=20):
            with self.assertRaises(Deadline):Simulator(deadline=19).remaining()
            self.assertEqual(Simulator(deadline=21).remaining(),1)
        simulator=Simulator()
        deck='\n'.join(simulator.circuit('p',{},[{'l':0.05e-6}],vg=0.5,vd=1))
        self.assertIn('vg g 0 dc -0.5',deck)
        self.assertIn('vd d 0 dc -1',deck)
        self.assertIn('m0 d0 g0 s0 0 pfet_core',deck)
        self.assertIn('ad=0 as=0 pd=0 ps=0',deck)

    def test_bench_failures_do_not_skip_other_benches(self):
        measurement=Measurements(Simulator(),'n',{})
        order=[]
        operations=('gate_check','geometry','iv','ft','parasitics','resistance','flicker','spectral_exponent','physical','analog')
        patches=[]
        for name in operations:
            def operation(name=name):
                order.append(name)
                if name in ('gate_check','flicker'):
                    raise MeasurementError('deliberate bench failure')
            patches.append(patch.object(measurement,name,side_effect=operation))
        for item in patches:item.start()
        try:result=measurement.run()
        finally:
            for item in reversed(patches):item.stop()
        self.assertEqual(order,list(operations))
        self.assertEqual(result['physical']['GATE-1']['verdict'],'FAIL')
        self.assertIn('N-L-10',result['errors'])
        self.assertNotIn('N-L-11',result['errors'])

    def test_adapter_disables_init_files_and_detects_errors(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        simulator=Simulator(execution_log=Path(scratch.name)/'executions.jsonl')
        with patch.dict(sys.modules,{'numpy':SimpleNamespace()}):
            with patch('models.fit.spice.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='ok')) as run:
                self.assertEqual(simulator.execute('session authored deck'), 'ok')
                self.assertEqual(run.call_args.args[0][1:], ['-n', '-Dno_spinit', '-b', 'bench.cir'])
            with patch('models.fit.spice.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='Error: deliberate failure')):
                with self.assertRaises(MeasurementError):simulator.execute('negative control')
            with patch('models.fit.spice.subprocess.run',side_effect=subprocess.TimeoutExpired('mock',1)):
                with self.assertRaises(MeasurementError):simulator.execute('timeout control')

    def test_ac_and_noise_decks_use_terminal_currents(self):
        class Table:
            def __getitem__(self,key):return [1.0,2.0]
        simulator=Simulator()
        decks=[]
        def execute(deck,outputs):
            decks.append(deck)
            return {name:Table() for name in outputs}
        with patch.object(simulator,'execute',side_effect=execute):
            simulator.ac('n',{},[{'l':1e-6}],[(0.5,1)])
            simulator.noise('p',{},[0.7],spectrum=True)
        self.assertIn('vg g 0 dc 0 ac 1',decks[0])
        self.assertIn('vd d 0 dc 0 ac 0',decks[0])
        self.assertIn('imag(-i(vg0)) / (2*pi*1e6)',decks[0])
        self.assertIn('noise v(out) vg dec 10 1 5e4',decks[1])
        self.assertIn('hnoise out 0 vd0 1',decks[1])
        self.assertIn('vg g 0 dc -0.7 ac 1',decks[1])
        self.assertIn('onoise_spectrum * onoise_spectrum',decks[1])

    def test_threshold_stays_inside_defined_window_and_reports_endpoints(self):
        self.assertAlmostEqual(threshold([0,0.5,1],[1e-9,1e-7,1e-5],1e-6),0.75)
        for source in ([1e-12,1e-11,1e-10],[1e-3,1e-2,1e-1]):
            with self.assertRaisesRegex(ExtractionError,'first=.*last=.*no extrapolation'):
                threshold([0,0.5,1],source,1e-6)

    def test_nonnominal_threshold_failure_never_overwrites_nominal_row(self):
        result=Measurements(Simulator(),'n',{})
        result.cache_threshold('S',27,1,[0,0.5,1],[1e-9,1e-6,1e-3])
        nominal=result.values['N-S-02']
        result.cache_threshold('S',125,1,[0,0.5,1],[1e-3,1e-2,1e-1])
        self.assertEqual(result.values['N-S-02'],nominal)
        self.assertNotIn('N-S-02',result.errors)
        with self.assertRaisesRegex(DependencyError,r'requires S Vth at T=125 C'):
            result.required_iv('S',125,1)
        result.safe(['N-L-10'],lambda:result.required_value('N-L-01'))
        self.assertEqual(result.error_kinds['N-L-10'],'DEPENDENCY_FAIL')
        self.assertIn('requires N-L-01',result.errors['N-L-10'])
        self.assertEqual(result.execution_errors,[])


    def test_ft_peak_does_not_abort_on_off_region_negative_gm(self):
        value=ft_peak([(0.2,-1e-9,1e-15),(0.5,1e-3,1e-15),(1,5e-4,1e-15)])
        self.assertAlmostEqual(value,1e-3/(2*math.pi*1e-15)*1e-9)
        with self.assertRaisesRegex(ExtractionError,'no positive peak'):
            ft_peak([(0.2,-1e-9,1e-15),(1,0,1e-15)])
        with self.assertRaisesRegex(ExtractionError,'Cgg=0'):
            ft_peak([(0.2,1e-3,0)])



    def test_positive_log_band_tangent_is_continuous_with_matching_derivative(self):
        for lo,hi in ((0.6,1.8),(10,40)):
            scale=math.log(hi/lo)/2
            h=lo*1e-6
            at=numeric_residual(lo,lo,hi)
            left=numeric_residual(lo-h,lo,hi)
            right=numeric_residual(lo+h,lo,hi)
            self.assertAlmostEqual(at,-1,places=12)
            self.assertLess(abs(at-left),2e-6/scale)
            self.assertLess(abs(right-at),2e-6/scale)
            derivative=1/(lo*scale)
            self.assertAlmostEqual((at-left)/h,derivative,delta=derivative*2e-6)
            self.assertAlmostEqual((right-at)/h,derivative,delta=derivative*2e-6)

    def test_positive_log_band_negative_domain_has_finite_monotone_gradient(self):
        for lo,hi in ((0.6,1.8),(10,40)):
            values=[-10*lo,-3*lo,-lo,0,lo/2,lo,math.sqrt(lo*hi),hi,2*hi]
            residuals=[numeric_residual(value,lo,hi) for value in values]
            self.assertTrue(all(math.isfinite(value) for value in residuals))
            self.assertTrue(all(a<b for a,b in zip(residuals,residuals[1:])))
            expected=1/(lo*math.log(hi/lo)/2)
            h=lo*1e-5
            for value in (-3*lo,-lo,0):
                jac=(numeric_residual(value+h,lo,hi)-numeric_residual(value-h,lo,hi))/(2*h)
                self.assertTrue(math.isfinite(jac))
                self.assertGreater(jac,0)
                self.assertAlmostEqual(jac,expected,delta=expected*1e-8)

    def test_positive_log_band_normal_domain_and_row_verdicts_are_unchanged(self):
        for lo,hi in ((0.6,1.8),(10,40)):
            scale=math.log(hi/lo)/2
            for value in (lo,math.sqrt(lo*hi),hi,2*hi):
                old=math.log(value/math.sqrt(lo*hi))/scale
                self.assertAlmostEqual(numeric_residual(value,lo,hi),old,places=12)
        rows={row['id']:row for row in targets('n')}
        omega_lo=rows['N-L-10']['value']['omega']*(1-50/100)
        omega_hi=rows['N-L-10']['value']['omega']*(1+50/100)
        for omega in (-3,-1,0,0.599,omega_lo,1.2,omega_hi,1.8,1.801,3):
            result=assess(rows['N-L-10'],{'N-L-10':{'S_fb':4e-12,'omega':omega}})
            self.assertEqual(result['verdict'],'PASS' if omega_lo<=omega<=omega_hi else 'FAIL')
            self.assertTrue(all(math.isfinite(value) for value in result['residuals']))
        for value in (-20,0,9.999,10,20,40,40.001,80):
            result=assess(rows['N-S-04'],{'N-S-04':value})
            self.assertEqual(result['verdict'],'PASS' if 10<=value<=40 else 'FAIL')
            self.assertTrue(all(math.isfinite(value) for value in result['residuals']))
        from models.fit.run import provenance
        self.assertEqual(provenance()['residual_definition'],RESIDUAL_DEFINITION)
        self.assertEqual(RESIDUAL_DEFINITION['id'],'fixed-inputs-unit-tolerance-v2')



    def test_flagged_current_diagnostic_does_not_change_pass_or_fail(self):
        row=next(r for r in targets('n') if r['id']=='N-S-01')
        point={'Ig_A':2e-9,'I_A':1e-7,'terminal':'source','Vg_V':0.3,'Vd_V':0.05}
        passed=assess(row,{'N-S-01':0.32},gate_points=[point])
        failed=assess(row,{'N-S-01':0.4},gate_points=[point])
        self.assertEqual(passed['verdict'],'PASS')
        self.assertEqual(passed['gate']['status'],'FLAGGED')
        self.assertIn('Ig/I=0.02',passed['cause'])
        self.assertIn('exceeds 1% by 0.01',passed['cause'])
        self.assertEqual(failed['verdict'],'FAIL')
        self.assertIn('above upper bound 0.35 by 0.05',failed['cause'])
        self.assertIn('FLAGGED',failed['cause'])
        low=assess(row,{'N-S-01':0.2},gate_points=[point])
        self.assertIn('below lower bound 0.29 by 0.09',low['cause'])
        self.assertEqual(passed['residuals'],assess(row,{'N-S-01':0.32})['residuals'])

    def test_physical_flag_and_numeric_cause_are_independent_of_verdict(self):
        measurement=Measurements(Simulator(),'n',{})
        points=[measurement.record_gate([],1e-6,0.005,1,[1e-7,1e-7,2e-9])]
        measurement.check('gm-over-Is-synthetic',False,gate_points=points,maximum_per_V=50)
        check=measurement.checks['gm-over-Is-synthetic']
        self.assertEqual(check['verdict'],'FAIL')
        self.assertEqual(check['gate']['status'],'FLAGGED')
        self.assertIn('above upper bound',check['cause'])
        self.assertIn('FLAGGED',check['cause'])
        measurement.check('monotonic-synthetic',True,gate_points=points)
        self.assertEqual(measurement.checks['monotonic-synthetic']['verdict'],'PASS')
        self.assertIn('Ig/I=0.02',measurement.checks['monotonic-synthetic']['cause'])



    def test_emitted_upper_bounds_follow_the_single_range_and_are_not_below_it(self):
        synthetic={**RANGE,'lmax':21e-6,'wmax':22e-6}
        vectors={p:{**{key:value for key,(value,_) in flavour(p).items()},**FIXED_INPUTS[p]} for p in ('n','p')}
        with patch('models.fit.config.RANGE',synthetic):
            generated=parse_library(library(vectors))
        for model in generated.values():
            self.assertEqual(model['lmax'],synthetic['lmax'])
            self.assertEqual(model['wmax'],synthetic['wmax'])
            self.assertGreaterEqual(model['lmax'],RANGE['lmax'])
            self.assertGreaterEqual(model['wmax'],RANGE['wmax'])

    def test_native_control_list_contains_all_four_declared_corners(self):
        import models.fit.run as runner
        corners=[]
        class Fake:
            def circuit(self,p,vector,devices,**kwargs):
                device=devices[0];corners.append((p,device['l'],device['w']))
                self.bad=device['l']<RANGE['lmin'] or device['l']>RANGE['lmax'] or device['w']<RANGE['wmin']
                return []
            def finish(self,lines):return 'synthetic deck'
            def execute(self,deck,allow_error=False):return self.bad,'could not find a valid modelname' if self.bad else 'OP completed'
        with tempfile.TemporaryDirectory() as d,patch.object(runner,'EVIDENCE',Path(d)),              patch.object(runner,'measure',return_value={'rows':[{'id':'G-01','value':1.8,'verdict':'FAIL','cause':'synthetic mutation'}]}):
            result=runner.negative_controls(Fake(),{'n':dict(FIXED_INPUTS['n']),'p':dict(FIXED_INPUTS['p'])})
        for p in ('n','p'):
            for l,w in [(RANGE['lmin'],RANGE['wmin']),(RANGE['lmax'],RANGE['wmax']),
                        (RANGE['lmin'],RANGE['wmax']),(RANGE['lmax'],RANGE['wmin'])]:
                self.assertIn((p,l,w),corners)
        self.assertEqual(len(result),16)
        self.assertTrue(all(v['verdict']=='PASS' for v in result.values()))


class WidthContractLibraryTests(unittest.TestCase):
    """Synthetic-only option/layout checks; never inspect a fitted model card."""

    def vectors(self):
        return {p: {**{k: value for k, (value, _) in flavour(p).items()},
                    **FIXED_INPUTS[p]} for p in ('n', 'p')}

    def assert_width_layout(self, text, baseline):
        option = '.options wnflag=1\n'
        self.assertEqual(text.count(option), 1)
        self.assertIn('.lib tt\n' + option + '.model ', text)
        self.assertEqual(text.replace(option, '', 1), baseline)

    def test_single_option_and_unchanged_synthetic_body(self):
        import hashlib
        from models.fit.config import model
        vectors = self.vectors()
        baseline = ('* Project-authored predictive BSIM4; D G S B; generated by models/fit/run.py\n'
                    '* Geometry in metres; single bin rejects geometry outside declared range.\n'
                    '.lib tt\n' + ''.join(model(p, vectors[p], check_fixed=True) for p in ('n', 'p'))
                    + '.endl tt\n')
        self.assertEqual(hashlib.sha256(baseline.encode()).hexdigest(),
                         'a0e621dfb249bfd910d61f8ff784bf18feaef51c2e140efd90366bad18dab449')
        generated = library(vectors)
        self.assert_width_layout(generated, baseline)
        self.assertEqual(parse_library(generated), parse_library(baseline))
        self.assertEqual(library(parse_library(baseline)), generated)
        option = '.options wnflag=1\n'
        no_option = generated.replace(option, '')
        mutations = {
            'duplicate': generated.replace(option, option * 2),
            'after_model': no_option.replace('.endl tt\n', option + '.endl tt\n'),
            'before_lib': no_option.replace('.lib tt\n', option + '.lib tt\n'),
            'after_endl': no_option + option,
            'value_zero': generated.replace('wnflag=1', 'wnflag=0'),
            'singular_spelling': generated.replace('.options ', '.option '),
            'altered_body': generated.replace('+ level=54', '+ level=53'),
        }
        for name, text in mutations.items():
            with self.subTest(mutation=name), self.assertRaises(AssertionError):
                self.assert_width_layout(text, baseline)

    def test_contract_validation_before_model_emission(self):
        import json
        import models.fit.config as config
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            devices = root / 'devices'
            devices.mkdir()
            def write(n='per_finger', p='per_finger'):
                for name, value in (('nfet_core', n), ('pfet_core', p)):
                    contract = {} if value == '__missing__' else {'width_semantics': value}
                    (devices / (name + '.json')).write_text(json.dumps(contract))
            with patch.object(config, 'ROOT', root):
                write()
                self.assertIn('.lib tt\n.options wnflag=1\n', library(self.vectors()))
                for name in ('nfet_core', 'pfet_core'):
                    for value in ('__missing__', 'total', 'other', None, 1, True, [], {}):
                        values = {'nfet_core': 'per_finger', 'pfet_core': 'per_finger', name: value}
                        write(values['nfet_core'], values['pfet_core'])
                        with self.subTest(name=name, value=value), patch.object(config, 'model') as emit:
                            with self.assertRaises(ValueError):
                                library({})
                            emit.assert_not_called()
                write()
                (devices / 'pfet_core.json').unlink()
                with patch.object(config, 'model') as emit:
                    with self.assertRaises(ValueError):
                        library({})
                    emit.assert_not_called()
                write()
                (devices / 'tap.json').write_text('{"width_semantics":"per_finger"}')
                with patch.object(config, 'model') as emit:
                    with self.assertRaises(ValueError):
                        library({})
                    emit.assert_not_called()
