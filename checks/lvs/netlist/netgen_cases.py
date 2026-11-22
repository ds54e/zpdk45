# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Native audit of model assignments and exact floating property tolerances."""
from fractions import Fraction
from pathlib import Path
import re
import subprocess

from generators.klayout import lvs
from generators.klayout.manifest import executable
from generators.klayout.pdk import netgen_setup


def setup_controls(out):
    out = Path(out).resolve(); out.mkdir(parents=True, exist_ok=True)
    spec = lvs.mos_specification(lvs.load_tech())
    models = spec['devices']
    expected = {(number, name): 'nmos' if c['well'] == 'pwell' else 'pmos'
                for number in (1, 2) for name, c in models.items()}
    # Before setup, this SPICE reader assigns the generic mosfet class. The
    # model queries therefore detect a missing assignment even for equal decks.
    lines = ['.model '+name+' '+kind for (number, name), kind in expected.items() if number == 1]
    lines += ['.subckt TOP D G S B']
    for index, name in enumerate(models):
        lines += [f'M{index} D G S B {name} w=1000n l=1000n nf=1 m=1']
    text = '\n'.join(lines+['.ends', ''])
    (out/'layout.spice').write_text(text)
    # Change each polarity by one technology-grid step, below the former 1%.
    width = 1000 + spec['grid_dbu'] * Fraction(spec['dbu_nm'])
    (out/'reference.spice').write_text(text.replace('w=1000n', f'w={float(width):g}n'))
    queries = ''.join('puts "MODEL_CHECK '+str(number)+' '+name+
        ' [model {-circuit'+str(number)+' '+name+'}]"\n' for number, name in expected)
    setup = netgen_setup()
    # Deliberate regression to the old numeric file selection: circuit 1 is
    # left generic, and the nonexistent file 2 produces an ignored Tcl error.
    broken = re.sub(r'model "-circuit([12]) (\w+)"', r'model {\2 \1}', setup)
    assert broken != setup
    # Integer zero leaves netgen's floating tolerance uninitialized. A mismatch
    # alone can miss this regression; its reported cutoff must be exactly zero.
    integers = setup.replace('{w 0.0} {l 0.0} {nf 0.0}', '{w 0} {l 0} {nf 0}')
    assert integers != setup
    for label, candidate, models_pass, tolerance_pass in [
            ('generated', setup, True, True),
            ('wrong_files', broken, False, None),
            ('integer_tolerances', integers, True, False)]:
        (out/(label+'.tcl')).write_text(candidate+queries)
        report = out/(label+'.report'); report.unlink(missing_ok=True)
        proc = subprocess.run([executable('netgen'), '-batch', 'lvs', 'layout.spice TOP',
            'reference.spice TOP', label+'.tcl', report.name], cwd=out,
            capture_output=True, text=True, timeout=30)
        log = proc.stdout+'\n'+proc.stderr
        (out/(label+'.log')).write_text(log)
        observed = {(int(n), name): kind for n, name, kind in
                    re.findall(r'^MODEL_CHECK ([12]) (\w+) (\w+)$', log, re.M)}
        valid = proc.returncode == 0 and observed == expected and 'No such cell or bad file number' not in log
        assert valid == models_pass, 'Netgen setup model classification: '+label
        if tolerance_pass is not None:
            report_text = report.read_text()
            cutoffs = re.findall(r'^\s*W circuit1:.*\bcutoff=([^)]+)\)', report_text, re.M)
            exact = (len(cutoffs) == len(models) and all(c == '0%' for c in cutoffs)
                     and 'Property errors were found.' in report_text)
            assert exact == tolerance_pass, 'Netgen setup zero width cutoff: '+label
    return dict(netgen_setup_matches=1, netgen_setup_controls=2)
