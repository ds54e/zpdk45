# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pure recorded method checks: only target JSON and authored code, no native tools/cards."""
import copy
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from env.lock import load_lock
from models.fit import run as fit_runner
from models.fit.config import (ROOT,EPS0,FIXED_INPUTS,BOUNDS,bounds,flavour,
    validate_fixed,input_audit,library,model)
from models.fit.scoring import (targets,interval,assess,row_residual,numeric_residual,
    residual_audit,physical_residual,objective_residuals)
from models.fit.run import (build_starts,validate_start,encode,decode,select_start,
    failed_start,parse_library,pending_result,markdown,report_tables,collect_candidates)
from models.fit.spice import MeasurementError


class ToolVersionTests(unittest.TestCase):
    def setUp(self):
        self.pins = {pin['name']: pin['version'] for pin in load_lock()}
        self.observed = {name: self.pins[name] for name in ('python', 'numpy', 'scipy')}
        self.observed['python'] += '.987'
        self.sim = Mock()
        self.sim.version.return_value = 'simulator banner'

    def read_versions(self, observed):
        packages = {name: SimpleNamespace(__version__=observed[name]) for name in ('numpy', 'scipy')}
        with patch.object(fit_runner, 'python_version', return_value=observed['python']), \
                patch.dict('sys.modules', packages):
            return fit_runner.versions(self.sim)

    def test_accepts_another_python_patch_and_records_full_versions(self):
        self.assertEqual(self.read_versions(self.observed), {'ngspice': 'simulator banner', **self.observed})
        self.sim.version.assert_called_once_with()

    def test_refuses_each_mismatch_with_its_version_message(self):
        major, minor = self.pins['python'].split('.')
        for name, actual in (
                ('python', f'{major}.{int(minor) + 1}.0'),
                ('numpy', self.observed['numpy'] + '+other'),
                ('scipy', self.observed['scipy'] + '+other')):
            with self.subTest(name=name):
                with self.assertRaises(MeasurementError) as failure:
                    self.read_versions({**self.observed, name: actual})
                label = 'Python' if name == 'python' else name
                self.assertEqual(str(failure.exception), f'pinned {label} {self.pins[name]} required (found {actual})')
        self.sim.version.assert_not_called()

    def test_versions_and_match_rules_follow_replacement_lock_pins(self):
        pins = [
            {'name': 'python', 'version': '3.123.1'},
            {'name': 'numpy', 'version': '79.81', 'version_match': 'major_minor'},
            {'name': 'scipy', 'version': '82.84', 'version_match': 'major_minor'},
        ]
        observed = {'python': '3.123.1', 'numpy': '79.81.2', 'scipy': '82.84.3'}
        with patch.object(fit_runner, 'load_lock', return_value=pins):
            self.assertEqual(self.read_versions(observed), {'ngspice': 'simulator banner', **observed})
            with self.assertRaisesRegex(MeasurementError, r'pinned Python 3\.123\.1 required'):
                self.read_versions({**observed, 'python': '3.123.2'})


def synthetic_defaults(p):
    # Deliberately synthetic midpoint defaults test mechanics, never a native seed.
    return {k:math.sqrt(lo*hi) if transform=='log' else (lo+hi)/2
            for k,(lo,hi,transform,_) in bounds(p).items()}


class FixedInputTests(unittest.TestCase):
    def test_spice_real_scalar_serialization_and_negative_controls(self):
        from models.fit.config import spice_number
        class WrappedFloat(float):
            def __repr__(self):return 'np.float64('+float.__repr__(self)+')'
        for value in (0.0,-0.0,1.5e-9,-0.7,3.9,1e20):
            wrapped=WrappedFloat(value)
            self.assertNotEqual(repr(wrapped),repr(value))
            self.assertEqual(float(spice_number(wrapped)),value)
            self.assertNotIn('np.',spice_number(wrapped))
            self.assertEqual(model('n',{'u0':wrapped}),model('n',{'u0':value}))
        for value in (0,1,54):self.assertEqual(spice_number(value),repr(value))
        card=model('n',{'igcmod':1,'igbmod':1,'fnoimod':0})
        for token in ('level=54','version=4.8\n','tnom=27','igcmod=1','igbmod=1','fnoimod=0'):
            self.assertIn(token,card)
        self.assertNotIn('version=4.799',card)
        for value in (True,'1.5',None,complex(1,0),math.nan,math.inf,-math.inf):
            with self.assertRaises(ValueError):spice_number(value)

    def test_explicit_numeric_format_roundtrips_oxide_and_extreme_values(self):
        from models.fit.config import spice_number
        import re
        for value in (1.5e-9,3.9,5e-324,1.7976931348623157e308,-0.0,0.1):
            text=spice_number(value)
            self.assertRegex(text,r'^[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$')
            self.assertEqual(float(text),value)
            self.assertEqual(math.copysign(1,float(text)),math.copysign(1,value))
            self.assertNotIn('np.',text)

    def test_input_inventory_independently_from_json(self):
        for p,name in [('n','nmos'),('p','pmos')]:
            rows=json.loads((ROOT/'models/targets'/(name+'.json')).read_text())
            expected=[r['id'] for r in rows if r['tolerance'].get('exact') or r['tolerance']['kind']=='input' or r['tolerance'].get('input')]
            audit=input_audit(p)
            self.assertEqual([r['id'] for r in audit],expected)
            self.assertEqual([r['id'] for r in audit if r['fixed']],['G-01'])
            self.assertTrue(all(r['mapping'] for r in audit))
            g={r['id']:r for r in rows}
            self.assertEqual(FIXED_INPUTS[p]['toxe'],g['G-01']['value']['centre']/1e9)
            self.assertEqual(FIXED_INPUTS[p]['epsrox'],float(g['G-03']['condition'].split()[0]))
            self.assertEqual(set(FIXED_INPUTS[p])&set(bounds(p)),set())
            for key in ('cgso','cgdo','cjs','cjd','cjsws','cjswd','cjswgs','cjswgd'):self.assertIn(key,bounds(p))

    def test_owner_mapping_and_g02_controls_remain_free(self):
        from models.fit.config import G02_FREE_CONTROLS,OXIDE_MAPPING_LIMITATION,OXIDE_MAPPING_REASON
        from models.fit.run import provenance
        for p in ('n','p'):
            spec=bounds(p)
            self.assertEqual(set(G02_FREE_CONTROLS),{'ngate','moin'})
            self.assertTrue(set(G02_FREE_CONTROLS)<=set(spec))
            self.assertEqual(spec['moin'][:3],(5,25,'linear'))
            self.assertEqual({k:FIXED_INPUTS[p][k] for k in ('toxe','toxp','toxm')},{k:1.5e-9 for k in ('toxe','toxp','toxm')})
            defaults=synthetic_defaults(p);defaults['moin']=13.0
            starts=build_starts(defaults,p)
            self.assertEqual(starts[0]['parameters']['moin'],13.0)
            self.assertEqual(starts[1]['parameters']['moin'],13.0)
            self.assertIn('runtime default',starts[0]['reasons']['moin'])
            for coordinate in G02_FREE_CONTROLS:
                start=starts[0]['parameters'];x=encode(start,p);index=list(spec).index(coordinate)
                trial=list(x);trial[index]+=0.01
                changed=decode(trial,p)
                self.assertNotEqual(changed[coordinate],start[coordinate])
                self.assertEqual({k:changed[k] for k in FIXED_INPUTS[p]},FIXED_INPUTS[p])
        self.assertEqual(provenance()['G02_free_controls'],G02_FREE_CONTROLS)
        report=markdown(pending_result())
        self.assertIn(OXIDE_MAPPING_LIMITATION,report)
        self.assertIn(OXIDE_MAPPING_REASON,report)
        self.assertNotIn('pending owner confirmation',report)

    def test_emitted_inputs_and_fixed_relations(self):
        vectors={p:build_starts(synthetic_defaults(p),p)[0]['parameters'] for p in ('n','p')}
        for p,values in parse_library(library(vectors)).items():
            for key,value in FIXED_INPUTS[p].items():self.assertEqual(values[key],value)
            self.assertEqual(values['toxe'],1.5e-9)
            g={r['id']:r for r in targets(p)}
            self.assertEqual(assess(g['G-01'],{'G-01':values['toxe']*1e9})['verdict'],'PASS')
            self.assertEqual(assess(g['G-03'],{'G-03':values['epsrox']*EPS0/values['toxe']*1e3})['verdict'],'PASS')

    def test_negative_free_coordinate_or_mutated_card_refused(self):
        for p in ('n','p'):
            with self.assertRaisesRegex(ValueError,'G-01'):validate_fixed(p,FIXED_INPUTS[p],{**bounds(p),'toxe':(1,2,'linear','negative')})
            for key,value in [('toxe',1.8e-9),('epsrox',4.2)]:
                mutated={**FIXED_INPUTS[p],key:value}
                with self.assertRaisesRegex(ValueError,'G-01'):model(p,mutated,check_fixed=True)

    def test_static_geometry_negative_controls_use_real_checker(self):
        from models.fit.measure import Measurements
        class Fake:
            def ac(self,*args):raise RuntimeError('stop after static geometry')
        for p in ('n','p'):
            row=next(r for r in targets(p) if r['id']=='G-01')
            for change in ({},{'toxe':1.8e-9},{'epsrox':4.2}):
                measurement=Measurements(Fake(),p,{**FIXED_INPUTS[p],**change})
                # geometry imports numpy, so supply an inert module for the static-only path.
                with patch.dict('sys.modules',{'numpy':object()}):
                    with self.assertRaisesRegex(RuntimeError,'stop after static'):measurement.geometry()
                actual=assess(row,measurement.values,measurement.errors)
                self.assertEqual(actual['verdict'],'FAIL' if change else 'PASS')


class ResidualTests(unittest.TestCase):
    def edge_check(self,fn,lo,hi):
        self.assertAlmostEqual(fn(lo),-1,delta=1e-12)
        self.assertAlmostEqual(fn(hi),1,delta=1e-12)
        step=(hi-lo)*1e-5
        self.assertLess(fn(lo-step),-1)
        self.assertGreater(fn(hi+step),1)

    def test_all_tolerance_edges_acceptance_and_negative_scale(self):
        for p in ('n','p'):
            measurements={p.upper()+'-L-01':0.35}
            for row in targets(p):
                identifier=row['id'];kind=row['tolerance']['kind']
                if identifier in ('G-01','G-03'):continue
                if row['tolerance'].get('components'):
                    for audit in (a for a in residual_audit(p) if a['id']==identifier):
                        lo,hi=audit['interval'];self.edge_check(lambda x:numeric_residual(x,lo,hi),lo,hi)
                    continue
                lo,hi=interval(row,measurements)
                fn=lambda x:row_residual(row,x,measurements)
                if kind=='bound':
                    for x in (0,hi/2,hi):self.assertEqual(fn(x),0)
                    self.assertGreater(fn(hi*1.01),0);self.assertLess(fn(-hi),0)
                elif kind=='derived':
                    self.assertEqual(fn(lo),0);self.assertEqual(fn(lo+0.01),0)
                    self.assertAlmostEqual(fn(lo-0.015),1)
                else:self.edge_check(fn,lo,hi)
                values=[lo-(abs(lo)+1)*1e-5,lo,(lo+hi)/2 if math.isfinite(hi) else lo+0.01,hi if math.isfinite(hi) else lo+1]
                for x in values:
                    assessed=assess(row,{**measurements,identifier:x})
                    residual=fn(x)
                    accepted=(residual==0 if kind=='derived' else residual==0 if kind=='bound' else abs(residual)<=1+1e-12)
                    self.assertEqual(assessed['verdict']=='PASS',accepted,(identifier,x))
            lo,hi=0.32-0.03,0.32+0.03
            with self.assertRaises(AssertionError):self.edge_check(lambda x:2*numeric_residual(x,lo,hi),lo,hi)

    def test_audit_and_objective_inventory(self):
        for p in ('n','p'):
            audit=residual_audit(p)
            self.assertEqual(len(audit),31)
            self.assertTrue(all(r['weight']==1 for r in audit))
            self.assertEqual({r['id'] for r in audit if not r['objective']},{'G-01','G-03'})
            result={'rows':[assess(r,{}) for r in targets(p)]}
            self.assertEqual(len(objective_residuals(result)),29)

    def test_physical_margins_continuous_at_limits(self):
        cases=[('GATE-1','maximum_ceiling_ratio',1,{}),
               ('gm-over-Is-1e-06','maximum_per_V',1.602176634e-19/(1.380649e-23*300.15),{}),
               ('derivative-continuity-1e-06','maximum_relative_refinement_error',0.01,{}),
               ('source-drain-zero-1e-06','maximum_difference_A',1e-15,{'ceiling_A':1e-15}),
               ('OFF-1-S','excess_nA',0.52,{'ceiling_nA':0.52}),
               ('injection-velocity','value_cm_s',1.6e7,{'ceiling_cm_s':1.6e7})]
        for name,key,limit,extra in cases:
            self.assertEqual(physical_residual(name,{'verdict':'PASS',key:limit,**extra},'n'),0)
            self.assertAlmostEqual(physical_residual(name,{'verdict':'FAIL',key:limit*(1+1e-8),**extra},'n'),1e-8,delta=1e-14)
        self.assertEqual(physical_residual('temperature-sign-S',{'verdict':'PASS','slope_mV_K':-1e-8},'n'),0)
        self.assertAlmostEqual(physical_residual('temperature-sign-S',{'verdict':'FAIL','slope_mV_K':1e-8},'n'),1e-8/0.15)
        self.assertAlmostEqual(physical_residual('monotonic-1e-06',{'verdict':'FAIL','current_floor_A':1e-15,'minimum_dIs_dVg_step_A':-1e-15*(1+1e-8),'minimum_dIs_dVd_step_A':0},'n'),1e-8,delta=1e-14)


class ExecutionLogTests(unittest.TestCase):
    def test_fit_simulator_skips_startup_script(self):
        from models.fit.spice import Simulator

        deck = 'Startup script test\n.end\n'
        bench_output = 'v(out) = 1.000000e+00\n'
        marker = 'ZPDK45_SPINIT_MARKER'
        legacy_command = ['ngspice', '-n', '-b', 'bench.cir']

        def simulate(command, *, cwd=None, **kwargs):
            # Model the pinned tool's startup behavior without requiring ngspice.
            if '--version' in command:
                return subprocess.CompletedProcess(command, 0, 'ngspice-44.2\n', '')
            stdout = bench_output
            spinit = Path(os.environ['SPICE_SCRIPTS']) / 'spinit'
            if '-Dno_spinit' not in command and spinit.is_file():
                stdout = spinit.read_text().removeprefix('echo ') + stdout
            if cwd is not None:
                self.assertEqual((cwd / 'bench.cir').read_text(), deck)
            return subprocess.CompletedProcess(command, 0, stdout, '')

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            scripts = path / 'scripts'
            scripts.mkdir()
            with patch.dict(os.environ, {'NGSPICE': 'ngspice', 'SPICE_SCRIPTS': str(scripts)}), \
                    patch('models.fit.spice.subprocess.run', side_effect=simulate) as launch:
                sim = Simulator(execution_log=path / 'executions.jsonl', scratch=path)
                baseline = sim.execute(deck)
                self.assertEqual(baseline, bench_output)
                (scripts / 'spinit').write_text(f'echo {marker}\n')
                self.assertIn(marker, simulate(legacy_command).stdout)
                self.assertEqual(sim.version(), 'ngspice-44.2')
                self.assertEqual(sim.execute(deck), baseline)
                self.assertEqual([call.args[0] for call in launch.call_args_list], [
                    ['ngspice', '-n', '-Dno_spinit', '-b', 'bench.cir'],
                    ['ngspice', '-n', '-Dno_spinit', '--version'],
                    ['ngspice', '-n', '-Dno_spinit', '-b', 'bench.cir'],
                ])

    def test_stdout_error_is_not_relabelled_as_stderr(self):
        from types import SimpleNamespace
        from models.fit.spice import Simulator
        with tempfile.TemporaryDirectory() as d:
            log=Path(d)/'executions.jsonl';sim=Simulator(execution_log=log)
            result=SimpleNamespace(returncode=1,stdout='Error: console-only failure',stderr='')
            with patch.dict('sys.modules',{'numpy':object()}),patch('models.fit.spice.subprocess.run',return_value=result):
                failed,excerpt=sim.execute('synthetic deck',allow_error=True)
            self.assertTrue(failed);self.assertIn('console-only failure',excerpt)
            row=json.loads(log.read_text())
            self.assertIsNone(row['first_stderr_error_line'])
            self.assertEqual(row['stderr_line_count'],0)

    def test_every_invocation_records_stderr_error_exit_timeout_and_version(self):
        import hashlib
        from types import SimpleNamespace
        from models.fit.spice import Simulator,MeasurementError
        with tempfile.TemporaryDirectory() as d:
            log=Path(d)/'build'/'executions.jsonl';sim=Simulator(execution_log=log)
            cases=[(SimpleNamespace(returncode=0,stdout='ngspice-44.2',stderr=''),lambda:sim.version()),
                   (SimpleNamespace(returncode=0,stdout='ok',stderr='warning only'),lambda:sim.execute('synthetic deck')),
                   (SimpleNamespace(returncode=1,stdout='stdout',stderr='warning\nError: first failure\nFatal: later failure\n'),lambda:sim.execute('synthetic bad deck',allow_error=True))]
            with patch.dict('sys.modules',{'numpy':object()}):
                for result,operation in cases:
                    with patch('models.fit.spice.subprocess.run',return_value=result) as run:
                        operation()
                        self.assertEqual(run.call_args.kwargs['stderr'],subprocess.PIPE)
                timeout=subprocess.TimeoutExpired('mock',1,stderr=b'Error: timeout detail\n')
                with patch('models.fit.spice.subprocess.run',side_effect=timeout):
                    with self.assertRaises(MeasurementError):sim.execute('synthetic timeout deck')
                failed=subprocess.CalledProcessError(7,'mock',stderr='Error: version failure')
                with patch('models.fit.spice.subprocess.run',side_effect=failed):
                    with self.assertRaises(subprocess.CalledProcessError):sim.version()
                with patch('models.fit.spice.subprocess.run',side_effect=FileNotFoundError('mock launch')):
                    with self.assertRaises(FileNotFoundError):sim.execute('synthetic launch failure')
            rows=[json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(len(rows),6)
            self.assertEqual(len({r['execution_id'] for r in rows}),6)
            self.assertEqual([r['exit_code'] for r in rows],[0,0,1,None,7,None])
            self.assertEqual(rows[2]['first_stderr_error_line'],'Error: first failure')
            self.assertEqual(rows[2]['stderr_line_count'],3)
            self.assertEqual(rows[2]['stderr_sha256'],hashlib.sha256(cases[2][0].stderr.encode()).hexdigest())
            self.assertIsNone(rows[0]['first_stderr_error_line'])
            self.assertIsNone(rows[1]['first_stderr_error_line'])
            self.assertEqual(rows[3]['outcome'],'TIMEOUT')
            self.assertEqual(rows[3]['first_stderr_error_line'],'Error: timeout detail')
            self.assertEqual(rows[4]['kind'],'version')
            self.assertEqual(rows[5]['outcome'],'LAUNCH_ERROR')


class StartTests(unittest.TestCase):
    def test_default_derived_independent_seeded_starts(self):
        for p in ('n','p'):
            defaults=synthetic_defaults(p);defaults['k1']=0;defaults['kf']=0
            starts=build_starts(defaults,p)
            self.assertEqual(starts,build_starts(defaults,p))
            self.assertEqual([s['id'] for s in starts],['S0','S1','S2'])
            for start in starts:
                validate_start(start,defaults,p)
                self.assertTrue(set(bounds(p))<=set(start['parameters']))
                self.assertEqual({k:start['parameters'][k] for k in FIXED_INPUTS[p]},FIXED_INPUTS[p])
                for key,value in start['parameters'].items():
                    if defaults.get(key)!=value:self.assertTrue(start['reasons'][key])
            self.assertNotEqual(starts[0]['parameters'],starts[1]['parameters'])
            self.assertNotEqual(starts[0]['parameters'],starts[2]['parameters'])
            coordinates=encode(starts[2]['parameters'],p)
            self.assertTrue(all(0.02-1e-12<=x<=0.98+1e-12 for x in coordinates))
            bad=copy.deepcopy(starts[1]);bad['reasons'].pop('u0')
            with self.assertRaisesRegex(ValueError,'departure without reason'):validate_start(bad,defaults,p)

    def test_failed_start_ties_and_unfitted_fallback(self):
        s0={'synthetic':1}
        failed=failed_start('n','S0','synthetic crash')
        records=[failed,{'start':'S1','status':'COMPLETED','final_loss':2,'parameters':{'winner':1}},
                 {'start':'S2','status':'COMPLETED','final_loss':2,'parameters':{'winner':2}}]
        self.assertEqual(select_start(records,s0)['id'],'S1')
        fallback=select_start([failed],s0)
        self.assertTrue(fallback['unfitted']);self.assertEqual(fallback['parameters'],s0)
        self.assertEqual(failed['status'],'FAILED')

    def test_physical_report_order_survives_permutation_and_json_roundtrip(self):
        baseline=pending_result()
        checks={'monotonic-synthetic':{'verdict':'PASS','value':1},
                'OFF-1-L':{'verdict':'FAIL','value':2},'GATE-1':{'verdict':'PASS','value':3}}
        baseline['polarities']={'n':{'physical':checks,'reported':{}}}
        expected=[line for line in markdown(baseline).splitlines() if line.startswith('|')]
        permuted=copy.deepcopy(baseline)
        permuted['polarities']['n']['physical']=dict(reversed(list(checks.items())))
        roundtrip=json.loads(json.dumps(baseline,sort_keys=True))
        for variant in (permuted,roundtrip):
            self.assertEqual([line for line in markdown(variant).splitlines() if line.startswith('|')],expected)
        physical=[line for line in expected if line.startswith('| n |') and any(name in line for name in checks)]
        self.assertEqual([line.split('|')[2].strip() for line in physical],sorted(checks))

    def test_report_sources_are_checkpoint_specific_never_evaluation_defaults(self):
        import hashlib
        import models.fit.run as runner
        records=[]
        for identifier,source in [('S0','synthetic-fit-source-A'),('S1','synthetic-fit-source-B')]:
            checkpoint={'start':identifier,'status':'COMPLETED','best_evaluation':200 if identifier=='S0' else 432,
                'accepted_solver_steps':4,'start_loss':10,'final_loss':5,
                'provenance':{'source_commit':source,'target_revision_commit':'synthetic-target',
                              'residual_definition':{'id':'synthetic-scheme'}}}
            raw=json.dumps(checkpoint).encode()
            checkpoint['_checkpoint_metadata']=runner.checkpoint_metadata(checkpoint,raw,'n',identifier)
            summary=runner.start_summary(checkpoint)
            self.assertEqual(summary['fit_source_commit'],source)
            self.assertEqual(summary['checkpoint_sha256'],hashlib.sha256(raw).hexdigest())
            self.assertEqual(summary['retained_evaluation_phase'],'NOT_RECORDED')
            records.append(summary)
        missing={'start':'S2','status':'NOT_RUN','provenance':{'source_commit':'controller-must-not-be-fit-source'}}
        records.append(runner.start_summary(missing))
        self.assertEqual(records[-1]['fit_source_commit'],'NOT_RECORDED')
        absent=runner.checkpoint_metadata({'start':'S0'},b'own synthetic bytes','p','S0')
        self.assertEqual(absent['fit_source_commit'],'NOT_RECORDED')
        self.assertEqual(absent['fit_residual_scheme'],'NOT_RECORDED')
        result=pending_result();result['provenance']['source_commit']='synthetic-J7-evaluation-source'
        result['starts']={'n':records};result['selection']={'n':{'id':'S0','unfitted':False}}
        report=markdown(result)
        self.assertIn('Evaluation source: synthetic-J7-evaluation-source',report)
        self.assertIn('synthetic-fit-source-A',report);self.assertIn('synthetic-fit-source-B',report)
        self.assertNotIn('controller-must-not-be-fit-source',report)
        tables=report_tables(result)
        reproduced={**pending_result(),'report_tables':json.loads(json.dumps(tables))}
        self.assertEqual([line for line in markdown(reproduced).splitlines() if line.startswith('|')],
                         [line for line in report.splitlines() if line.startswith('|')])

    def test_missing_checkpoints_recorded_and_report_generated_without_old_inputs(self):
        import models.fit.run as runner
        with tempfile.TemporaryDirectory() as d,patch.object(runner,'FINAL',Path(d)):
            for p in ('n','p'):
                defaults=synthetic_defaults(p)
                runner.write_json(Path(d)/f'defaults-{p}.json',{'values':defaults,'starts':build_starts(defaults,p),'provenance':runner.provenance()})
                records,selected=collect_candidates(p)
                self.assertEqual([r['status'] for r in records],['NOT_RUN']*3)
                self.assertTrue(selected['unfitted'])
        pending=pending_result();report=markdown(pending)
        self.assertIn('NOT_RUN',report);self.assertIn('Optimization residual audit',report)
        self.assertEqual(len(report_tables(pending)['input_audit']['n']),5)


class OrchestrationTests(unittest.TestCase):
    def fake_measurement(self,sim,p,parameters,analog=True):
        from models.fit.scoring import assess_all
        values={}
        for row in targets(p):
            if row['tolerance'].get('components'):values[row['id']]={'S_fb':row['value']['centre'],'omega':row['value']['omega']}
            elif row['tolerance']['kind']=='bound':values[row['id']]=row['value']['max']/2
            elif row['tolerance']['kind']=='derived':values[row['id']]=0.35
            else:values[row['id']]=row['value'].get('centre',(row['value'].get('min',0)+row['value'].get('max',0))/2)
        values['G-01']=parameters['toxe']*1e9
        values['G-03']=parameters['epsrox']*EPS0/parameters['toxe']*1e3
        return {'rows':assess_all(p,values),'physical':{'synthetic':{'verdict':'PASS'}},'errors':{},'details':{},'reported':{}}

    def test_k0_publishes_six_starts_and_repeat_noise_before_fit(self):
        import models.fit.run as runner
        from types import SimpleNamespace
        fake=SimpleNamespace(defaults=lambda p:(synthetic_defaults(p),'not retained'))
        with tempfile.TemporaryDirectory() as d,patch.object(runner,'FINAL',Path(d)),patch.object(runner,'Simulator',return_value=fake),patch.object(runner,'versions',return_value={'mock':True}),patch.object(runner,'measure',side_effect=self.fake_measurement),patch.object(runner,'centroid_witness',return_value={'status':'MEASURED','synthetic':True}):
            self.assertEqual(runner.starts(SimpleNamespace(wall_minutes=15)),0)
            for p in ('n','p'):
                data=json.loads((Path(d)/f'defaults-{p}.json').read_text())
                self.assertEqual(set(data['evaluations']),{'S0','S1','S2'})
                self.assertEqual(data['repeat_noise_floor'],0)
                self.assertEqual(data['finite_difference_step'],0.005)
                self.assertEqual(data['status'],'complete')

    def test_centroid_witness_records_real_effect_and_zero_effect_without_new_start(self):
        import models.fit.run as runner
        from types import SimpleNamespace
        start=build_starts(synthetic_defaults('n'),'n')[0]['parameters']
        baseline={'rows':[{'id':'G-02','value':2.15},{'id':'G-04','value':16.1}]}
        for effect,status in [(0.01,'MEASURED'),(0,'NO_OBSERVABLE_EFFECT')]:
            probe=SimpleNamespace(values={'G-02':2.15+effect,'G-04':16.1},errors={},geometry=lambda:None)
            probe.safe=lambda ids,operation:operation()
            with patch.object(runner,'Measurements',return_value=probe) as constructor:
                record=runner.centroid_witness(SimpleNamespace(remaining=lambda:90),'n',start,baseline,baseline)
            self.assertEqual(record['status'],status)
            changed=constructor.call_args.args[2]
            self.assertEqual({k for k in changed if changed[k]!=start[k]},{'moin'})
            self.assertIn('not a fourth start',record['purpose'])
            if not effect:self.assertIn('No native coordinate sensitivity established',record['limitation'])
        for bad in (math.nan,math.inf):
            defaults=synthetic_defaults('n');defaults['moin']=bad
            from models.fit.spice import MeasurementError
            with self.assertRaisesRegex(MeasurementError,'moin'):build_starts(defaults,'n')
        defaults=synthetic_defaults('n');del defaults['moin']
        with self.assertRaisesRegex(MeasurementError,'moin'):build_starts(defaults,'n')

    def test_fit_callback_checkpoint_and_independent_start(self):
        import models.fit.run as runner
        from types import SimpleNamespace,ModuleType
        class Vector(list):
            def __matmul__(self,other):return sum(a*b for a,b in zip(self,other))
            def copy(self):return Vector(self)
        numpy=ModuleType('numpy')
        numpy.asarray=lambda values,**kwargs:Vector(values)
        numpy.zeros=lambda count:Vector([0]*count)
        numpy.ones=lambda count:Vector([1]*count)
        numpy.isfinite=lambda values:[math.isfinite(v) for v in values]
        numpy.all=all
        optimize=ModuleType('scipy.optimize')
        def least_squares(objective,x,**kwargs):
            self.assertEqual(kwargs['x_scale'],1.0)
            trial=x.copy();trial[list(bounds('n')).index('vth0')]-=0.02
            residual=objective(trial)
            kwargs['callback'](SimpleNamespace(cost=(residual@residual)/2))
            return SimpleNamespace(message='synthetic solver complete')
        optimize.least_squares=least_squares
        scipy=ModuleType('scipy');scipy.optimize=optimize
        fake=SimpleNamespace(remaining=lambda:100)
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);defaults=synthetic_defaults('n')
            runner.write_json(folder/'defaults-n.json',{'values':defaults,'starts':build_starts(defaults,'n'),'finite_difference_step':0.005,'provenance':runner.provenance()})
            def measurement(sim,p,parameters,analog=False):
                return {'rows':[],'physical':{},'scalar':parameters['vth0']}
            with patch.object(runner,'FINAL',folder),patch.object(runner,'Simulator',return_value=fake),patch.object(runner,'versions',return_value={'mock':True}),patch.object(runner,'measure',side_effect=measurement),patch.object(runner,'residual_vector',side_effect=lambda result,p:[result['scalar']]),patch.dict('sys.modules',{'numpy':numpy,'scipy':scipy,'scipy.optimize':optimize}):
                self.assertEqual(runner.fit(SimpleNamespace(polarity='n',start='S0',wall_minutes=40)),0)
            result=json.loads((folder/'fit-n-S0.json').read_text())
            self.assertEqual(result['status'],'COMPLETED')
            self.assertEqual(result['accepted_solver_steps'],1)
            self.assertLess(result['final_loss'],result['start_loss'])
            self.assertEqual(result['evaluations'],2)
            self.assertLessEqual(len(result['trace']),50)
            self.assertEqual(result['start_vector'],build_starts(defaults,'n')[0]['parameters'])
            for key in ('start_reasons','seed','measurement_error_counts','stop_reason'):self.assertIn(key,result)
            def all_failed(sim,p,parameters,analog=False):
                rows=[{'id':r['id'],'cause':'measurement error: synthetic failure'} for r in targets(p) if r['id'] not in ('G-01','G-03')]
                return {'rows':rows,'physical':{},'scalar':100.0,'error_kinds':{r['id']:'EXECUTION_ERROR' for r in rows},'execution_errors':['redacted backend text']}
            with patch.object(runner,'FINAL',folder),patch.object(runner,'Simulator',return_value=fake),patch.object(runner,'versions',return_value={'mock':True}),patch.object(runner,'measure',side_effect=all_failed),patch.object(runner,'residual_vector',return_value=[100.0]*51),patch.dict('sys.modules',{'numpy':numpy,'scipy':scipy,'scipy.optimize':optimize}),patch.object(optimize,'least_squares') as solver:
                self.assertEqual(runner.fit(SimpleNamespace(polarity='n',start='S0',wall_minutes=40)),2)
                solver.assert_not_called()
            failed=json.loads((folder/'fit-n-S0.json').read_text())
            self.assertEqual(failed['status'],'FAILED')
            self.assertEqual(failed['evaluations'],1)
            self.assertIsNone(failed['final_loss'])
            self.assertEqual(len(failed['initial_measurement_failure']['rows']),28)
            self.assertEqual(failed['initial_measurement_failure']['execution_error_count'],1)
            self.assertNotIn('redacted backend text',json.dumps(failed))


    def test_j7_all_failed_fallback_and_report_reproduction_use_only_synthetic_data(self):
        import models.fit.run as runner
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);logs=root/'log';logs.mkdir()
            for p in ('n','p'):
                defaults=synthetic_defaults(p)
                runner.write_json(logs/f'defaults-{p}.json',{'values':defaults,'starts':build_starts(defaults,p),'provenance':runner.provenance()})
            with patch.object(runner,'FINAL',logs),patch.object(runner,'LIBRARY',root/'library.lib'),patch.object(runner,'REPORT',root/'report.md'),patch.object(runner,'EVIDENCE',root/'evidence'),patch.object(runner,'Simulator',return_value=object()),patch.object(runner,'versions',return_value={'mock':True}),patch.object(runner,'measure',side_effect=self.fake_measurement),patch.object(runner,'negative_controls',return_value={'synthetic':{'verdict':'PASS'}}):
                args=SimpleNamespace(wall_minutes=20,committed=False,output=None,tables=None)
                self.assertEqual(runner.evaluate(args),0)
                expected=json.loads((logs/'evaluation.json').read_text())
                self.assertEqual(len(expected['rows']),56)
                self.assertEqual(expected['verdict'],'FAIL')
                self.assertTrue(all(v['unfitted'] for v in expected['selection'].values()))
                args=SimpleNamespace(wall_minutes=14,committed=True,output=str(root/'reproduction.json'),tables=str(logs/'report-tables.json'))
                self.assertEqual(runner.evaluate(args),0)
                actual=json.loads((root/'reproduction.json').read_text())
                self.assertEqual(actual['report_tables'],expected['report_tables'])
                self.assertEqual(actual['card_sha256'],expected['card_sha256'])
                self.assertEqual(actual['verdict'],expected['verdict'])
                self.assertEqual([line for line in markdown(actual).splitlines() if line.startswith('|')],[line for line in (root/'report.md').read_text().splitlines() if line.startswith('|')])
