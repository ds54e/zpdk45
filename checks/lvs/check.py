#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Device and connection matrices with independently checked extracted parameters."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
import re
import subprocess
from checks.common import job_budget, ROOT,main,write_json,CheckFailure
from checks.drc.runtime import identities
from generators.klayout import release
from checks.lvs import fixtures as wiring, gate_diagnostics, inductor
from checks.lvs.devices import fixtures as mos,res_fixtures as res,dio_fixtures as dio,mom_fixtures as mom
from checks.lvs.devices import records as mos_records,res_records,dio_records,mom_records
from checks.lvs.devices import var_fixtures as var, var_records
from checks.lvs.devices import hvt, slanted_fixtures
from checks.lvs.mult import fixtures as mult
from checks.lvs.netlist import mixed_cases
from checks.lvs.netlist.passive_cases import registered_cases
from checks.lvs.netlist.mos_cases import registered_cases as mos_cli_cases
from checks.lvs.netlist.guarded_cases import registered_cases as guarded_cli_cases, mode_cases, routed_dimension_cases
from checks.lvs.netlist.xschem_cases import command_cases as xschem_cases
from checks.lvs.netlist.netgen_cases import setup_controls
from generators.klayout import lvs
from generators.klayout.manifest import executable
from tools.zpdk45_lvs import prepare_reference


def parse_outcome(stdout):
    lines=stdout.splitlines(); tokens=[l for l in lines if l.startswith('ZPDK45_LVS_')]
    assert len(tokens)==3 and lines[-3:]==tokens, 'Missing or nonterminal tokens'
    comparison=tokens[0].removeprefix('ZPDK45_LVS_COMPARE ')
    ports=tokens[1].removeprefix('ZPDK45_LVS_PORTS ')
    assert comparison in ('MATCH','MISMATCH') and (ports=='COMPLETE' or ports.startswith('MISSING:'))
    final='MATCH' if comparison=='MATCH' and ports=='COMPLETE' else 'MISMATCH'
    assert tokens[2]=='ZPDK45_LVS_'+final
    return comparison,ports


def run(out):
    data=identities();deck=lvs.generate(out)
    gate_counts = gate_diagnostics.run(out/'gate_diagnostics', deck, data['tools'])
    setup_counts = setup_controls(out/'netgen_setup')
    entries=[]
    def add(identity,case,writer,expected='match',cause=None,oracle=None):
        directory=out/identity;directory.mkdir(exist_ok=True)
        path=directory/'layout.gds';writer(case,path)
        reference=case.get('reference') or wiring.reference_spec(case)
        source=directory/'reference.json';write_json(source,reference)
        entries.append((identity,case,directory,expected,cause,oracle))
    for case in wiring.cases():add('wire_'+case['name'],case,wiring.write_layout,'match' if case['positive'] else 'mismatch')
    for module,oracle,label in ((mos,mos_records,'mos'),(res,res_records,'res'),(dio,dio_records,'dio'),(mom,mom_records,'mom'),(var,var_records,'var')):
        positives=[c for k in ('nfet_core','pfet_core') for c in module.positive_cases(k)] if module is mos else module.positive_cases()
        for n,case in enumerate(positives):add(label+'_positive_'+str(n),case,module.write_layout,oracle=oracle)
        for n,row in enumerate(module.fault_cases()):
            add(label+'_baseline_'+str(n),row['baseline'],module.write_layout,oracle=oracle)
            add(label+'_negative_'+str(n),row['fault'],module.write_layout,row['expected'],row['cause'],oracle)
    for case, cause in slanted_fixtures.cases():
        add(case['name'], case, mos.write_layout, 'recognition' if cause else 'match', cause, mos_records)
    # M is physically drawn as distinct parallel groups, over the full contract.
    for row in mult.samples():add('mult_'+row['id'],mult.fixture(row),mult.write_layout)
    for kind in ('nfet_core','pfet_core'):
        for m in (2,100):
            row=dict(id=kind+str(m),device=kind,parameters=dict(W=90,L=50,NF=1,M=m))
            case=mult.fixture(row)
            add('mult_base_'+row['id'],case,mult.write_layout)
            for key,value in (('M',m-1),('W',95),('NF',2)):
                changed=dict(case,reference=deepcopy(case['reference']))
                changed['reference']['devices'][0]['parameters'][key]=value
                add('mult_bad_'+row['id']+key,changed,mult.write_layout,'mismatch')
    positive_layouts = sum(e[3] == 'match' for e in entries)
    negative_layouts = len(entries) - positive_layouts
    for name, case, cause in hvt.recognition_cases():
        add('hvt_'+name, case, mos.write_layout, 'recognition' if cause else 'match', cause)
    def execute(entry):
        identity,case,directory,expected,cause,oracle=entry
        native=directory/'reference.native'
        prepare_reference(deck.with_name('zpdk45_reference.py'),directory/'reference.json',native,data['tools'])
        report=directory/'result.lvsdb';report.unlink(missing_ok=True)
        result=subprocess.run([executable('klayout'),'-b','-r',str(deck),'-rd','input='+str(directory/'layout.gds'),
            '-rd','reference_native='+str(native),'-rd','report='+str(report)],capture_output=True,text=True,
            env={**os.environ,'QT_QPA_PLATFORM':'offscreen'})
        (directory/'native.log').write_text(result.stdout+'\n'+result.stderr)
        if expected=='recognition':
            causes=re.findall(r'^(?:MOS|RES|DIO|MOM)_CAUSE ([A-Z0-9_]+)$',result.stderr,re.M)
            assert result.returncode!=0 and not report.exists() and causes==[cause], identity+': wrong recognition refusal '+str(causes)
        else:
            assert result.returncode==0 and report.is_file() and report.stat().st_size, identity+': native error'
            comparison,ports=parse_outcome(result.stdout)
            assert comparison==expected.upper() and ports=='COMPLETE', identity+': '+comparison+' '+ports
            if expected=='match' and oracle:
                assert sorted(map(oracle.key,oracle.records(result.stdout)))==sorted(map(oracle.key,oracle.expected_records(case))), identity+': integer extraction differs'
        return expected
    errors=[];observed=Counter();hvt_counts=Counter()
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        futures=[(e[0],pool.submit(execute,e)) for e in entries]
        for identity,future in futures:
            counts = hvt_counts if identity.startswith('hvt_') else observed
            try:counts[future.result()]+=1
            except Exception as exc:errors.append(identity+': '+str(exc))
    # Public SPICE CLI: valid passive references, changed parameters and pins,
    # unsupported devices and malformed values. Exit 2 is distinct from mismatch.
    flat_cases = registered_cases()+mos_cli_cases()+[
        ('guarded_'+identity, case, text, expected, diagnostic)
        for identity, case, text, expected, diagnostic in guarded_cli_cases()]
    cli_cases = [(*row, 'netlist') for row in flat_cases]+[
        ('guarded_'+identity, case, text, expected, diagnostic, mode)
        for identity, case, text, expected, diagnostic, mode in mode_cases()+routed_dimension_cases()]+xschem_cases(out/'xschem')
    for identity,case,text,expected,diagnostic,mode in [*cli_cases, *hvt.cli_cases()]:
        directory=out/('cli_'+identity);directory.mkdir(exist_ok=True)
        res.write_layout(case,directory/'layout.gds')
        (directory/'reference.spice').write_text(text)
        report = directory/'result.lvsdb'
        report.unlink(missing_ok=True)
        result=subprocess.run([sys.executable,str(ROOT/'tools/zpdk45_lvs.py'),'--layout',str(directory/'layout.gds'),
            '--'+mode,str(directory/'reference.spice'),'--cell',case['name'],'--report',str(report)],capture_output=True,text=True)
        (directory/'cli.log').write_text(result.stdout+'\n'+result.stderr)
        if result.returncode!=expected or diagnostic and diagnostic not in result.stderr:
            errors.append('cli_'+identity+': exit '+str(result.returncode))
        if expected in (0, 1) and (not report.is_file() or not report.stat().st_size):
            errors.append('cli_'+identity+': missing comparison report')
        if expected == 2 and report.exists():
            errors.append('cli_'+identity+': unexpected comparison report')
        counts = hvt_counts if identity.startswith('hvt_') else observed
        counts['cli_cases']+=1
    mixed_counts = mixed_cases.run(out/'mixed')
    if release.includes('devices/thkox'):
        from checks.lvs import thkox_body
        mixed_counts['thkox_body'] = thkox_body.run(out/'thkox_body')
    if release.includes('checks/lvs/inductor.py'):
        mixed_counts['inductor'] = inductor.run(out/'inductor')
    counts=dict(**mixed_counts, hvt=dict(hvt_counts), completed=dict(observed),positive_layouts=positive_layouts,negative_layouts=negative_layouts,
                mos_samples=len(mos.samples()),resistor_samples=len(res.samples()),diode_samples=len(dio.samples()),
                varactor_samples=sum(len(c['reference']['devices']) for c in var.positive_cases()),mom_samples=len(mom.samples()),multiplier_samples=len(mult.samples()),cli_cases=observed['cli_cases'], **setup_counts, **gate_counts)
    write_json(out/'details.json',dict(counts=counts,observed=dict(observed),errors=errors))
    if errors: raise CheckFailure(errors,counts,{'klayout':data['tools']['klayout']['version']})
    return dict(counts=counts,tool_versions={'klayout':data['tools']['klayout']['version']},
                limits=['LVS compares connectivity and drawn device parameters, including the two-terminal MOS varactor.'])


if __name__=='__main__':raise SystemExit(main('lvs',run))
