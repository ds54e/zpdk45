# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Every subject layer must affect its rule's native result."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from checks.common import job_budget
from checks.drc.fixtures import MULTILAYER_RULES, case, write_layout, contact_support_cases
from checks.drc.runtime import invoke, items
from checks.drc.verify import verify
from generators.klayout.generate import render


def removal_control(entry):
    out, doc, rule, layer = entry
    name = rule['id']+'-'+layer
    work = out/name; work.mkdir(exist_ok=True)
    sample = case(rule, True, .5 if rule['kind']=='grid' else 2.5, doc, subject=layer)
    locations = write_layout([sample], work/'input.gds', doc)
    changed = deepcopy(doc)
    target = next(r for r in changed['rules.json']['rules'] if r['id']==rule['id'])
    target['layers'].remove(layer)
    deck = work/'removed.drc'; deck.write_text(render(changed)['drc/zpdk45.drc'])
    invoke(deck, work/'input.gds', work/'removed.lyrdb')
    actual = items(work/'removed.lyrdb')
    # Require the intended missing category at this case, not a tool failure.
    assert not any(m['rule']==rule['id'] for m in actual), name
    try: verify(actual, locations)
    except AssertionError: return name
    raise AssertionError('Removed subject layer was not detected: '+name)


def verify_layer_removals(out, doc):
    work=out/'layer-removals';work.mkdir(exist_ok=True)
    entries=[(work,doc,r,layer) for r in doc['rules.json']['rules']
             if r['id'] in MULTILAYER_RULES for layer in r['layers']]
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        return list(pool.map(removal_control, entries))


def verify_contact_terms(out, doc):
    """Each missing containment term must add a located, unexpected category."""
    work=out/'contact-terms';work.mkdir(exist_ok=True)
    cases=contact_support_cases(doc)
    locations=write_layout(cases,work/'input.gds',doc)
    rule=next(r for r in doc['rules.json']['rules'] if r['id']=='CONTACT.3')
    detected=[]
    for layer in rule['relative_to']:
        changed=deepcopy(doc)
        target=next(r for r in changed['rules.json']['rules'] if r['id']=='CONTACT.3')
        target['relative_to'].remove(layer)
        deck=work/(layer+'.drc');deck.write_text(render(changed)['drc/zpdk45.drc'])
        report=work/(layer+'.lyrdb')
        invoke(deck,work/'input.gds',report)
        actual=items(report)
        changed_locations=deepcopy(locations)
        location=next(c for c in changed_locations if c['case_id']=='CONTACT.3.support-'+layer)
        location['expected']=sorted(location['expected']+['CONTACT.3'])
        # This also checks that every other category and marker location stays put.
        verify(actual,changed_locations)
        try:verify(actual,locations)
        except AssertionError:detected.append(layer)
        else:raise AssertionError('Missing contact term was not detected: '+layer)
    return detected
