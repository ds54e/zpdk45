# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run pinned Xschem with default device symbols and both kit selectors."""
from pathlib import Path
import json
import os
import re
from env.check_tools import guarded_run

from checks.common import ROOT
from checks.lvs.netlist.guarded_cases import baselines
from generators.klayout.manifest import executable
from generators.symbols import generate as symbols, schematic


# Xschem version and guarded netlist fixtures took up to 0.028 s per call.
XSCHEM_HANG_SECONDS = 60


def schematic_text(case, symbol_dir):
    contracts = symbols.all_contracts()
    text = schematic.HEADER
    for index, device in enumerate(case['reference']['devices']):
        name = device['device']+'.sym'
        text += schematic.instance(contracts[device['device']], device['parameters'],
            device['terminals'], (symbol_dir/name).read_text(), name, 'X'+device['name'], y=index*200)
    # Port symbols make Xschem itself write the subcircuit terminal list.
    for index, group in enumerate(case['reference']['expected_nets']):
        text += f'C {{port.sym}} 800 {index*100} 0 0 {{name=p{index} lab={group[0]}}}\n'
    libraries = symbols.discover()
    for index, family in enumerate(('X-form MOS', 'passive:')):
        library, section = next((lib, sec) for lib, sections in libraries.items()
            for sec, info in sections.items() if info['family'].startswith(family))
        name = 'model_selector_'+Path(library).stem+'_'+section+'.sym'
        text += f'C {{{name}}} 1000 {index*200} 0 0 {{name=SELECTOR{index}}}\n'
    return text


def command_cases(out):
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    symbol_dir = out/'symbols'; symbol_dir.mkdir(exist_ok=True)
    (symbol_dir/'port.sym').write_text(schematic.label_symbol().replace('type=label', 'type=iopin'))
    installed = ROOT/'build/pdk/libs.tech/xschem/zpdk45'
    home = out/'home'; home.mkdir(exist_ok=True)
    env = dict(os.environ, HOME=str(home), XSCHEM_TMP_DIR=str(home),
               PDK_ROOT=str(ROOT/'build'), PDK='pdk', OMP_NUM_THREADS='1')
    env.pop('DISPLAY', None)
    rc = out/'xschemrc'
    rc.write_text('set XSCHEM_TMP_DIR $env(XSCHEM_TMP_DIR)\n'
                  'set XSCHEM_LIBRARY_PATH {'+str(symbol_dir)+':'+str(installed)+'}\n'
                  'set top_is_subckt 1\n')
    def invoke(args, log, *, fresh=()):
        proc = guarded_run([executable('xschem'), *args], cwd=out, operation=f'Xschem {log}',
                           env=env, capture_output=True, text=True, timeout=XSCHEM_HANG_SECONDS, fresh=fresh)
        (out/log).write_text(proc.stdout+'\n'+proc.stderr)
        assert proc.returncode == 0, 'Xschem failed; see '+log
        return proc.stdout+proc.stderr
    version = invoke(['--version', '--no_rcload'], 'version.log')
    pin = next(row['version'] for row in json.loads((ROOT/'env/tools.lock.json').read_text())['inputs']
               if row['name'] == 'xschem')
    assert re.search(r'XSCHEM V'+re.escape(pin)+r'\b', version), 'Wrong Xschem version'
    case = baselines()[0]
    path = out/(case['name']+'.sch')
    path.write_text(schematic_text(case, installed))
    netlist = path.with_suffix('.spice')
    invoke(['--rcfile', rc, '-r', '-n', '-s', '-q', '-x', '-o', out, path], 'xschem.log', fresh=(netlist,))
    text = netlist.read_text()
    # Keep the native netlist intact, including its comments and selector cards.
    body = text.lower().split('.subckt '+case['name'].lower(), 1)[1].split('.ends', 1)[0]
    assert len(re.findall(r'^\.lib ', body, re.M)) == 2, 'Selectors must be inside the top subcircuit'
    assert 'nfet_core_x' in body and 'pfet_core_x' in body
    changed, count = re.subn(r"(nfet_core_x\s+w=')1000(\*)", r'\g<1>1002.5\2', text, flags=re.I)
    assert count == 1, 'Expected exactly one Xschem device-width edit'
    return [('xschem_inverter', case, text, 0, None, 'netlist'),
            ('xschem_width', case, changed, 1, None, 'netlist')]
