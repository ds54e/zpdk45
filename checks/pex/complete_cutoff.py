# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Known limits of the smaller-of-two cut-off for wide conductors."""
import json
import re
import subprocess

from checks.pex.complete_dense_proof import reference_attempt
from checks.pex.complete_mesh_proof import emitted
from checks.pex.complete_proof import native


def known_misses(work):
    work.mkdir(parents=True,exist_ok=True)
    layouts = [('m1-m10-wire','metal1',30000,'metal10',800,15100),
               ('m1-m10-wide','metal1',30000,'metal10',100000,15100),
               ('m1-m9-wide','metal1',30000,'metal9',50000,15100),
               ('m2-m8-wide','metal2',40000,'metal8',60000,23100)]
    cases = [dict(name=name,wires=[(lower,-width,0),(upper,gap,gap+span)],length_nm=400000)
             for name,lower,width,upper,span,gap in layouts]
    products = native(cases,work/'drawn',work/'store')
    rows = []
    for case,product in zip(cases,products,strict=True):
        plan = work/(case['name']+'-plan.json')
        plan.write_text(json.dumps(dict(case,symmetric_reference=True)))
        truth = reference_attempt(plan,work/(case['name']+'-whole.json'),24,False,8_000_000_000)
        actual = emitted(case,product)
        expected = truth['mutual'][0][1]
        share = expected/min(truth['total'])
        if (share < .01 or actual['mutual'][0][1] != 0 or product['report']['fallback_count']
                or product['report']['complete_stretches']!=2):
            raise ValueError(f"{case['name']}: changed cut-off mutual outcome")
        rows.append(dict(case=case,expected='non-exempt mutual dropped',actual=actual,whole_reference=truth,
                         relative=actual['mutual'][0][1]/expected-1,share_of_smaller_total=share))
    case = dict(name='one-sided-0',length_nm=400000,wires=[
        ('metal1',-30000,0),('metal4',-140,0),('metal10',15100,115100)])
    shifted = dict(case,name='one-sided-1000',wires=[
        ('metal1',-30000,0),('metal4',-1140,-1000),('metal10',15100,115100)])
    for case in (case, shifted):
        folder = work/case['name']
        try:
            native([case],folder)
        except subprocess.CalledProcessError:
            log = (folder/'native.log').read_text()
            match = re.search(r'asymmetric mutual n2/n1: ([\d.eE+-]+), ([\d.eE+-]+)',log)
            if not match or (folder/(case['name']+'.spice')).exists():
                raise ValueError('One-sided cut-off: missing named asymmetry refusal') from None
            a,b = map(float,match.groups())
            if 2*abs(a-b)/(a+b) <= .10:
                raise ValueError('One-sided cut-off: refusal below the specified line')
            rows.append(dict(case=case,expected='extraction stopped for asymmetric mutual',nets=['n2','n1'],
                             directed=[a,b],relative=2*abs(a-b)/(a+b),error=match.group()))
        else:
            raise ValueError('One-sided cut-off: expected asymmetric mutual refusal')

    inside = dict(name='inside-cutoff',length_nm=400000,wires=[
        ('metal1',-30000,0),('metal4',-140,0),('metal10',14980,114980)])
    control, = native([inside],work/'inside')
    report = control['report']
    if report['complete_stretches']!=3 or report['fallback_count'] or report['worst_reciprocity']['relative']>.10:
        raise ValueError('Moving the plate inside the cut-off did not restore both directions')
    rows[-1]['inside_cutoff_control'] = dict(case=inside,worst=report['worst_reciprocity'],caps=control['caps'])
    (work/'known-misses.json').write_text(json.dumps(rows,indent=2))
    return rows
