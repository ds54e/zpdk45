#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Dense corner, grid and seeded passive sampling with exact rule controls."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
require_python()

from concurrent.futures import ProcessPoolExecutor
from checks.common import job_budget, main,write_json
from checks.pcells.passive.cases import all_cases,write_layout,DENSITY
from checks.pcells.passive.verify import exact_sets
from checks.drc.runtime import invoke,items,identities
from generators.klayout.generate import generate
from generators.pcells.passive import DiodeInputs


def run_family(entry):
    out, family, deck = entry
    inputs = DiodeInputs()
    cases = all_cases(family)
    path = out/(family+'.gds')
    locations, _ = write_layout(cases, path, inputs)
    invoke(deck, path, out/(family+'.lyrdb'))
    actual = items(out/(family+'.lyrdb'))
    exact_sets(actual, locations)
    return dict(family=family, cases=len(cases), markers=len(actual),
                density_warnings=sum(m['rule'] in DENSITY for m in actual),
                positives=sum(c['kind']=='positive' for c in cases),
                negatives=sum(c['kind']!='positive' for c in cases))


def run(out):
    deck = generate(out)/'drc/zpdk45.drc'
    entries = [(out, family, deck) for family in ('diode','res_var','mom-low','mom-high')]
    with ProcessPoolExecutor(max_workers=job_budget()) as pool:
        rows = list(pool.map(run_family, entries))
    write_json(out/'details.json',rows)
    return dict(counts=dict(positive_layouts=sum(r['positives'] for r in rows),
                           negative_layouts=sum(r['negatives'] for r in rows),
                           density_warnings=sum(r['density_warnings'] for r in rows)),
                tool_versions={'klayout':identities()['tools']['klayout']['version']},
                limits=['Metal density warnings are counted separately for isolated passive layouts.'])


if __name__=='__main__':raise SystemExit(main('pcells/passive',run))
