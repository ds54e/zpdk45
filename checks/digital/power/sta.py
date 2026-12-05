# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Pinned OpenSTA power reports and exact annotation coverage checks."""
import math
import os
from pathlib import Path
import re
import subprocess

from generators.digital.liberty.config import ROOT
from generators.digital.power.method import READER, agreement
from . import fixture

TERMS = ('internal', 'switching', 'leakage', 'total')
UNITS = ('time 1ns', 'capacitance 1pF', 'voltage 1v', 'power 1nW')
FLOAT = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'


def binary():
    return Path(os.environ.get('TOOLS_PREFIX', ROOT/'build/tools')).resolve()/'bin/sta'


def tcl(mode, *, scope=fixture.SCOPE, omit_activity=False, no_load=False, asymmetric=False):
    period = fixture.PERIOD_PS/1000
    slew = fixture.TRANSITION_PS/1000
    clock_pin = '' if mode == 'idle' else ' [get_ports ck]'
    inputs = 'a en d ck' if mode == 'idle' else 'a en d'
    lines = [
        'read_liberty power.lib', 'read_verilog fixture.v', 'link_design dut',
        f'create_clock -name core_clock -period {period:g}{clock_pin}',
        f'set_input_transition {slew:g} [get_ports {{{inputs}}}]',
        f'set_load {fixture.LOAD_FF/1000:g} [get_ports {{y q}}]',
    ]
    if asymmetric:
        lines += ['set_assigned_transition -rise 0.01 [get_pins gate1/A]',
                  'set_assigned_transition -fall 0.016 [get_pins gate1/A]']
    else:
        lines.append(f'set_assigned_transition {slew:g} [get_pins gate1/A]')
    if mode != 'idle':
        lines.append(f'set_clock_transition {slew:g} [get_clocks core_clock]')
    if not no_load:
        lines.append(f'set_load -subtract_pin_load {fixture.LOAD_FF/1000:g} [get_nets b]')
    if not omit_activity:
        lines.append(f'read_vcd -scope {scope} fixture.vcd')
    lines += [
        'report_units', 'puts ANNOTATIONS', 'report_activity_annotation -report_annotated',
        'puts END_ANNOTATIONS', 'puts INSTANCES',
        'report_power -digits 12 -instances [get_cells {buf1 gate1 ff1}]',
        'puts END_INSTANCES', 'puts DESIGN', 'report_power -digits 12', 'puts END_DESIGN',
    ]
    return '\n'.join(lines)+'\n'


def block(output, name):
    fields = re.findall(rf'(?ms)^{name}\s*\n(.*?)^END_{name}\s*$', output)
    if len(fields) != 1:
        raise ValueError(f'Missing or duplicate OpenSTA {name} report')
    return fields[0]


def check_annotations(output, pins=fixture.TRACE):
    report = block(output, 'ANNOTATIONS')
    match = re.fullmatch(r'\s*vcd\s+(\d+)\s+unannotated\s+0\s+Annotated pins:\s*\n((?:[^\n]*\n)*)',
                         report)
    if match is None or int(match[1]) != len(pins):
        raise ValueError('Missing or unexpected OpenSTA activity coverage')
    rows = [row.split() for row in match[2].splitlines()]
    if (len(rows) != len(pins) or any(len(row) != 2 or row[0] != 'vcd' for row in rows)
            or {row[1] for row in rows} != set(pins)):
        raise ValueError('Incorrect OpenSTA activity pins or sources')
    return {row[1]: row[0] for row in rows}


def read_power(output, instances=fixture.INSTANCES):
    if not set(UNITS) <= {line.strip() for line in output.splitlines()}:
        raise ValueError('Unexpected OpenSTA report units')
    ins, tot = block(output, 'INSTANCES'), block(output, 'DESIGN')
    if 'Power (Watts)' not in ins or 'Power (Watts)' not in tot:
        raise ValueError('OpenSTA report must be in watts')
    pattern = r'\s*(' + FLOAT + ')' + (r'\s+(' + FLOAT + ')')*3 + r'\s+'
    rows = re.findall(r'(?m)^'+pattern+r'(\S+)\s*$', ins)
    totals = re.findall(r'(?m)^Total'+pattern+r'[\d.]+%\s*$', tot)
    if len(rows) != len(instances) or {row[-1] for row in rows} != set(instances) or len(totals) != 1:
        raise ValueError('OpenSTA power rows incomplete')
    result = {row[-1]: dict(zip(TERMS, map(float, row[:-1]), strict=True)) for row in rows}
    result['Total'] = dict(zip(TERMS, map(float, totals[0]), strict=True))
    for inst, row in result.items():
        if (not all(map(math.isfinite, row.values())) or
                not agreement(row['total'], math.fsum(row[key] for key in TERMS[:-1]), READER)):
            raise ValueError(f'OpenSTA power terms do not reconcile at {inst}')
    if not all(agreement(result['Total'][term], math.fsum(result[inst][term] for inst in instances),
                         READER) for term in TERMS):
        raise ValueError('OpenSTA design and instance power do not reconcile')
    return result


def execute(folder, liberty, mode, activity, **overrides):
    folder.mkdir(parents=True, exist_ok=True)
    (folder/'power.lib').write_text(liberty)
    (folder/'fixture.v').write_text(fixture.verilog())
    (folder/'fixture.vcd').write_text(activity)
    (folder/'run.tcl').write_text(tcl(mode, **overrides))
    proc = subprocess.run([str(binary()), '-exit', 'run.tcl'], cwd=folder, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    (folder/'sta.log').write_text(proc.stdout)
    if proc.returncode:
        raise ValueError('OpenSTA execution or activity coverage failed')
    annotations = check_annotations(proc.stdout)
    if re.search(r'(?m)^(Error|Warning)\s+\d+:', proc.stdout):
        raise ValueError('OpenSTA reported a tool error or warning')
    return read_power(proc.stdout), annotations
