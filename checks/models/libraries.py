#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise shipped library interfaces with native ngspice; no model fitting."""
from __future__ import annotations
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
require_python()

import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
import itertools
import json
import math
import os
import random
import re
import statistics
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
from checks.common import job_budget, single_thread_env
from checks.mixed.execution import child_process, invocation, timed_run
from models.corner.loader import CORNERS, amplitudes, offsets
from models.mc.generate import CORNERS as MC_CORNERS
from models.fit.junction_geometry import (DEFAULTS, FORWARD, PARAMETERS,
                                         REFUSAL as GEOMETRY_REFUSAL,
                                         geometry_guard, instance_terms)
from models.passive.generate import Inputs, PASSIVE_DEVICES, RES_CORNERS, TC1, TC2, REFERENCE_C
from generators.klayout import release
from models.passive.geometry import Geometry

BUILD = ROOT / 'build/models'
# The slowest load control used 12.12 s in the native matrix.
CASE_HANG_GUARD_S = 40
VERSION_HANG_GUARD_S = 60
SEED = 4701
R_TOL = .001
# Project numerical comparison threshold for printed double-precision currents.
CURRENT_TOL = 1e-12
MOS_LIBRARIES = {'zpdk45.lib': ('tt',),
                 'zpdk45_corner.lib': tuple(CORNERS),
                 'zpdk45_mc.lib': ('tt',) + tuple(c+'_mc' for c in MC_CORNERS)}
PASSIVE_LIBRARY = 'zpdk45_passive.lib'
INDUCTOR_LIBRARY = 'zpdk45_inductor.lib'
LIBRARIES = {**MOS_LIBRARIES, PASSIVE_LIBRARY: tuple(RES_CORNERS)}
if release.includes('models/lib/'+INDUCTOR_LIBRARY):
    LIBRARIES[INDUCTOR_LIBRARY] = tuple(RES_CORNERS)
REFUSAL = re.compile(
    r'unknown subckt|unknown model|could not find a valid modelname|'
    r'unable to find definition of model|could not find (?:library|lib)|'
    r'no such library|section definition \S+ not found|'
    r'parameter.*(?:evaluat|substitut)|cannot compute substitute|'
    r'unknown parameter \(-?nan\)|fatal:|simulation\(s\) aborted', re.I)
ERROR = re.compile(r'\berror\b|\bfatal\b|aborted|unknown (?:parameter|subckt)', re.I)


@dataclass
class Case:
    name: str
    library: Path | None
    section: str
    device: str
    params: dict
    expected: str = 'accepted'
    category: str = 'range'
    temperature: int = 27
    extra_sections: tuple = ()
    commands: tuple = ()
    cwd: Path | None = None
    refusal: str | None = None
    statements: tuple = ()
    statements_after: tuple = ()
    seed: int = SEED


def inventory(root=ROOT):
    """Refuse newly added sections/devices until they have native coverage."""
    for filename, sections in LIBRARIES.items():
        text = (root/'models/lib'/filename).read_text()
        actual = re.findall(r'(?im)^\.lib\s+(\S+)\s*$', text)
        if actual != list(sections):
            raise ValueError(filename + ': section inventory differs')
        for section in sections:
            body, = re.findall(r'(?ms)^\.lib '+section+r'\n(.*?)^\.endl '+section+r'$', text)
            depth, public = 0, []
            for line in body.splitlines():
                words = line.lower().split()
                if words and words[0] == '.subckt':
                    if depth == 0:
                        public.append(words[1])
                    depth += 1
                elif words and words[0] == '.ends':
                    depth -= 1
            expected = {'zpdk45.lib': [], PASSIVE_LIBRARY: list(PASSIVE_DEVICES),
                        INDUCTOR_LIBRARY: ['ind_spiral']}.get(filename, ['nfet_core_x', 'pfet_core_x'])
            if depth or public != expected:
                raise ValueError(filename + '/' + section + ': device inventory differs')


def samples(bounds, rng):
    """All Cartesian extrema, three interior grid points per axis, seeded points."""
    keys = list(bounds)
    base = {k: b['min'] for k, b in bounds.items()}
    points = [dict(zip(keys, values)) for values in
              itertools.product(*[(b['min'], b['max']) for b in bounds.values()])]
    for key, b in bounds.items():
        steps = int((b['max']-b['min'])/b['grid'])
        for fraction in (Fraction(1, 4), Fraction(1, 2), Fraction(3, 4)):
            points.append(dict(base, **{key: b['min']+int(steps*fraction)*b['grid']}))
    for _ in range(4):
        points.append({k: b['min']+rng.randrange(int((b['max']-b['min'])/b['grid'])+1)*b['grid']
                       for k, b in bounds.items()})
    unique = {tuple(p.items()): p for p in points}
    return list(unique.values())


def invalid_samples(bounds):
    base = {k: b['min'] for k, b in bounds.items()}
    for key, b in bounds.items():
        for label, value in [('below', b['min']-b['grid']),
                             ('above', b['max']+b['grid']),
                             ('off_grid', b['min']+b['grid']/2),
                             ('off_grid_close', b['min']+b['grid']/10),
                             ('zero', 0), ('negative', -b['grid'])]:
            yield key+'_'+label, dict(base, **{key: value})


def spice_params(device, params):
    if device.startswith(('nfet', 'pfet')):
        return {'w': float(params['W']*params['NF'])*1e-9,
                'l': float(params['L'])*1e-9, 'nf': params['NF'], 'm': params['M']}
    return {k: int(v[5:]) if k == 'bottom' else v for k, v in params.items()}


def literal(value, suffix):
    """Exact finite-decimal spelling; do not round trip through binary float."""
    value = Fraction(value)
    scale = {'u': 1000000, 'n': 1000000000, 'e': 1}[suffix]
    number = Decimal(value.numerator)*scale/Decimal(value.denominator)
    return format(number, 'f')+suffix if suffix != 'e' else format(number, 'e')


def notation_cases(tag, library, section, device, bounds, fixed):
    transistor = device.endswith('_x')
    base = dict(fixed, **{k: b['min'] for k, b in bounds.items()})
    dimensions = [k for k in ('W', 'L') if k in bounds]
    for key in dimensions:
        for edge in ('min', 'max'):
            # Every finger count at minimum finger width, plus both other edges.
            counts = range(int(bounds['NF']['min']), int(bounds['NF']['max'])+1) if (
                transistor and key == 'W' and edge == 'min') else (1,)
            for nf in counts:
                point = dict(base, **{key: bounds[key][edge]})
                if transistor:
                    point['NF'] = nf
                for suffix in ('u', 'n', 'e'):
                    params = spice_params(device, point)
                    if transistor:
                        value = point[key]*Fraction(1, 10**9)*(nf if key == 'W' else 1)
                    else:
                        value = point[key]  # Passive parameters are numeric nm.
                    params[key.lower() if transistor else key] = literal(value, suffix)
                    yield Case(f'{tag}-notation-{key}-{edge}-{nf}-{suffix}', library,
                               section, device, params, category='notation')
            if not transistor and edge == 'min':
                params = spice_params(device, dict(base, **{key: bounds[key][edge]}))
                params[key] = '{'+literal(bounds[key][edge]*Fraction(1, 10**9), 'e')+'/1n}'
                yield Case(f'{tag}-division-{key}-min', library, section, device,
                           params, category='passive_division')
            if not transistor and edge == 'max':
                params = spice_params(device, dict(base, **{key: bounds[key][edge]}))
                params[key] = '{'+literal(bounds[key][edge]*Fraction(1, 10**9), 'u')+'*1e9}'
                yield Case(f'{tag}-product-{key}-max', library, section, device,
                           params, category='passive_product')


def guard_cases(tag, library, section, device, bounds):
    """One range/grid/count fault per case, as close to a legal point as possible."""
    base = {k: b['min'] for k, b in bounds.items()}
    for key, b in bounds.items():
        label = {'W': 'wf', 'L': 'l', 'NF': 'nf', 'M': 'm'}[key]
        for edge, value in (('below_min', b['min']-b['grid']),
                            ('above_max', b['max']+b['grid']),
                            ('not_integer' if key in ('NF', 'M') else 'off_grid',
                             b['min']+b['grid']/2)):
            guard = label+'_'+edge
            params = spice_params(device, dict(base, **{key: value}))
            if key == 'NF' and value < 1:
                params['w'] = float(base['W'])*1e-9
            elif key == 'NF' and edge == 'not_integer':
                # Keep the rounded per-finger width legal so only the intended
                # whole-count guard can refuse this witness.
                params['w'] = float(base['W']*math.ceil(value))*1e-9
            yield Case(tag+'-'+guard, library, section, device, params, 'refused',
                       refusal='zpdk45_refuse_'+guard)
        if key in ('W', 'L'):
            yield Case(tag+'-'+label+'-off-grid-close', library, section, device,
                       spice_params(device, dict(base, **{key: b['min']+b['grid']/10})),
                       'refused', 'grid_near', refusal='zpdk45_refuse_'+label+'_off_grid')
    # These are outside by more than 1 ppb, but close enough to expose an
    # overly generous numerical allowance in the range guard itself.
    for key in ('W', 'L'):
        for edge, factor in (('min', Fraction(10**9-2, 10**9)),
                             ('max', Fraction(10**9+2, 10**9))):
            guard = ('wf' if key == 'W' else 'l')+('_below_min' if edge == 'min' else '_above_max')
            yield Case(tag+'-ppb-'+guard, library, section, device,
                       spice_params(device, dict(base, **{key: bounds[key][edge]*factor})),
                       'refused', 'range_allowance', refusal='zpdk45_refuse_'+guard)


def direct_limit_samples(root=ROOT):
    """Direct-card contract exceptions, derived from the device declaration."""
    contract = json.loads((root/'devices/nfet_core.json').read_text())['parameters']
    geometry = Geometry(root)
    bounds = {k: {b: geometry.resolve(v[b]) for b in ('min', 'max', 'grid')}
              for k, v in contract.items()}
    base = {k: b['min'] for k, b in bounds.items()}
    # Project probe distance: just inside the direct card's 1 nm bin margin.
    margin_nm = Fraction(999, 1000)
    points = [('width_off_grid', dict(base, W=base['W']+bounds['W']['grid']/2)),
              ('fractional_fingers', dict(base, NF=base['NF']+Fraction(1, 2))),
              ('excess_fingers', dict(base, NF=bounds['NF']['max']+1)),
              ('excess_multiplier', dict(base, M=bounds['M']['max']+1))]
    for key, name in (('W', 'width'), ('L', 'length')):
        for edge, delta, label in (('min', -margin_nm, 'below'), ('max', margin_nm, 'above')):
            points.append((name+'_'+label+'_contract', dict(base, **{key: bounds[key][edge]+delta})))
    return [(label, spice_params('nfet_core', point)) for label, point in points]


def range_cases(root=ROOT):
    rng, geometry = random.Random(SEED), Geometry(root)
    data = Inputs(root)
    for filename, sections in LIBRARIES.items():
        if filename == INDUCTOR_LIBRARY:
            # Its coupled geometry is sampled by checks/models/inductor.
            continue
        library = root/'models/lib'/filename
        for section in sections:
            if filename == 'zpdk45.lib':
                # Card limits, rather than the stronger subcircuit contract.
                text = library.read_text()
                for device in ('nfet_core', 'pfet_core'):
                    block = text.split('.model '+device+'.1 ')[1].split('.model')[0]
                    limits = {k: float(v) for k, v in re.findall(
                        r'(?m)^\+ ([wl](?:min|max))=(\S+)', block)}
                    for index, (w, l) in enumerate(itertools.product(
                            (limits['wmin'], limits['wmax']), (limits['lmin'], limits['lmax']))):
                        yield Case(f'{filename}-{section}-{device}-corner-{index}', library,
                                   section, device, dict(w=w, l=l, nf=1, m=1))
                    for key in ('w', 'l'):
                        for edge, factor in (('min', .5), ('max', 2)):
                            params = dict(w=1e-6, l=1e-6, nf=1, m=1)
                            params[key] = limits[key+edge]*factor
                            yield Case(f'{filename}-{device}-{key}-{edge}', library, section,
                                       device, params, 'refused')
                for label, params in direct_limit_samples(root):
                    yield Case(label, library, section, 'nfet_core', params, category='direct_limit')
                yield Case('direct-zero-multiplier', library, section, 'nfet_core',
                           dict(w=1e-6, l=50e-9, nf=1, m=0), 'refused')
                yield Case('direct-wrong-section', library, 'absent_section', 'nfet_core',
                           dict(w=1e-6, l=50e-9, nf=1, m=1), 'refused', 'wrong_section')
                continue
            devices = {name: data.contracts[name] for name in PASSIVE_DEVICES} if filename == PASSIVE_LIBRARY else {
                n+'_x': json.loads((root/'devices'/(n+'.json')).read_text())
                for n in ('nfet_core', 'pfet_core')}
            for device, contract in devices.items():
                selections = [(b, t) for b, ts in contract.get('connections', {}).items() for t in ts]
                for selection in selections or [None]:
                    fixed = dict(bottom=selection[0], top=selection[1]) if selection else {}
                    bounds = {k: {b: geometry.resolve(v[b], selection) for b in ('min', 'max', 'grid')}
                              for k, v in contract['parameters'].items() if k not in fixed}
                    selection_tag = '-'.join(map(str, selection)) if selection else 'default'
                    tag = f'{filename}-{section}-{device}-{selection_tag}'
                    for index, params in enumerate(samples(bounds, rng)):
                        yield Case(tag+'-valid-'+str(index), library, section, device,
                                   spice_params(device, dict(fixed, **params)))
                    yield from notation_cases(tag, library, section, device, bounds, fixed)
                    if filename != 'zpdk45_passive.lib':
                        yield from guard_cases(tag, library, section, device, bounds)
                        yield from geometry_cases(tag, library, section, device, bounds)
                    else:
                        for key in ('W', 'L'):
                            if key in bounds:
                                # Close enough to pass the grid term; only the
                                # range term can refuse this deliberate fault.
                                params = dict(fixed, **{k: b['min'] for k, b in bounds.items()})
                                params[key] *= Fraction(10**12-2, 10**12)
                                yield Case(tag+'-range-only-'+key, library, section, device,
                                           spice_params(device, params), 'refused', 'passive_range_binding')
                        for label, params in invalid_samples(bounds):
                            yield Case(tag+'-'+label, library, section, device,
                                       spice_params(device, dict(fixed, **params)), 'refused',
                                       'grid_near' if label.endswith('_off_grid_close') else 'range')
                    if filename == 'zpdk45_passive.lib':
                        base = spice_params(device, dict(fixed, **{
                            k: b['min'] for k, b in bounds.items()}))
                        for key in base:
                            yield Case(tag+'-missing-'+key, library, section, device,
                                       {k: v for k, v in base.items() if k != key}, 'refused')
                    if selection:
                        base = dict(fixed, **{k: b['min'] for k, b in bounds.items()})
                        for key, values in (('bottom', (0, -1, 1.5, 10)),
                                            ('top', (0, -1, selection[1]+.5, 6, selection[0][5:]))):
                            for index, value in enumerate(values):
                                params = spice_params(device, base)
                                params[key] = value
                                yield Case(tag+f'-{key}-invalid-{index}', library, section,
                                           device, params, 'refused')
                if filename != 'zpdk45_passive.lib':
                    yield Case(f'{filename}-{section}-{device}-direct', library, section,
                               device.removesuffix('_x'), dict(w=1e-6, l=50e-9, nf=1, m=1),
                               'refused', 'direct_in_wrapper_section')
            device = next(iter(devices))
            params = (dict(W=100, L=500) if device == 'res_poly' else
                      dict(w=1e-6, l=50e-9, nf=1, m=1))
            yield Case(filename+'-'+section+'-wrong-section', library, 'absent_section', device,
                       params, 'refused', 'wrong_section')


def geometry_cases(tag, library, section, device, bounds):
    """Totals at range corners and seeded points; every mixed sign mask."""
    explicit = dict(zip(PARAMETERS, (2e-12, 3e-12, 8e-6, 10e-6)))
    for index, point in enumerate(samples(bounds, random.Random(SEED))):
        params = spice_params(device, point)
        for label, values in (('positive', explicit), ('zero', dict.fromkeys(PARAMETERS, 0)),
                              ('negative', dict(zip(PARAMETERS, (-1, -2, -3, -4))))):
            yield Case(f'{tag}-geometry-{label}-{index}', library, section, device,
                       dict(params, **values), category='geometry')
    base = spice_params(device, {k:b['min'] for k,b in bounds.items()})
    for size in (1, 2, 3):
        for subset in itertools.combinations(PARAMETERS, size):
            # Omitted values retain their negative defaults. Both zero and
            # positive supplied values must trigger the same named refusal.
            for label, values in (('positive', explicit), ('zero', dict.fromkeys(PARAMETERS, 0))):
                yield Case(tag+'-geometry-partial-'+label+'-'+'-'.join(subset),
                           library, section, device,
                           dict(base, **{k:values[k] for k in subset}), 'refused',
                           'geometry_partial', refusal='zpdk45_refuse_'+GEOMETRY_REFUSAL)


def deck(case):
    libraries = ([(case.library, case.section)] if case.library else []) + list(case.extra_sections)
    lines = ['library interface probe'] + [f'.lib "{p}" {s}' for p, s in libraries]
    lines += list(case.statements)
    params = ' '.join(f'{k}={v if isinstance(v, str) else format(float(v), ".17g")}' for k, v in case.params.items())
    device = case.device.removeprefix('zpdk45_')
    if case.library is None:
        lines += ['vd d 0 1', 'Rprobe d 0 1000']
    elif device.startswith(('nfet', 'pfet')):
        sign = -1 if device.startswith('p') else 1
        prefix = 'X' if case.device.endswith('_x') else 'M'
        lines += [f'vd d 0 {sign*.5}', f'vg g 0 {sign}',
                  f'{prefix}dut d g 0 0 {case.device} {params}']
    else:
        # Capacitor OP current is zero; the imposed voltage must still exist.
        lines += ['vd d 0 .5' if case.device.startswith('dio') else 'vd d 0 1',
                  f'Xdut d 0 {case.device} {params}']
    lines += list(case.statements_after)
    lines += [f'.temp {case.temperature}', '.end', '']
    return '\n'.join(lines)


def classify(returncode, log):
    """Only explicit refusal evidence counts; crashes and missing data are errors."""
    values = {}
    for key in ('i(vd)', 'v(d)'):
        found = re.findall(r'(?im)^'+re.escape(key)+r'\s*=\s*(\S+)\s*$', log)
        if len(found) == 1:
            try:
                value = float(found[0])
                if math.isfinite(value):
                    values[key] = value
            except ValueError:
                pass
    if returncode >= 0 and REFUSAL.search(log) and len(values) < 2:
        return 'refused', values
    if returncode == 0 and not ERROR.search(log) and not REFUSAL.search(log) and len(values) == 2:
        return 'accepted', values
    return 'error', values


class CouldNotRun(RuntimeError):
    """An execution limit or check defect is not a library finding."""


class Runner:
    def __init__(self, executable, scratch, timeout=CASE_HANG_GUARD_S):
        self.executable, self.scratch, self.timeout = executable, scratch, timeout
        self.rows = []
        self.load_rows = []
        self.could_not_run = []
        self.planned = set()
        self.plan_complete = False

    def run(self, case):
        directory = self.scratch/case.name
        directory.mkdir(parents=True, exist_ok=True)
        if any(c.isspace() for c in str(directory)):
            raise RuntimeError('ngspice source driver requires a workspace path without spaces')
        (directory/'payload.cir').write_text(deck(case))
        (directory/'driver.cir').write_text(
            'seeded library probe\n.control\nsetseed '+str(case.seed)+'\nsource '+
            str(directory/'payload.cir')+'\nset numdgt=17\n'+
            '\n'.join(case.commands)+'\nop\nprint i(vd) v(d)\nquit\n.endc\n.end\n')
        started = time.monotonic()
        try:
            process = timed_run([str(self.executable), '-n', '-b', str(directory/'driver.cir')],
                                directory/'ngspice.log', case=case.name, mode=case.category, tool='ngspice',
                                cwd=case.cwd or directory, text=True, capture_output=True,
                                env=single_thread_env(extra={'TMPDIR': str(directory)}), timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise CouldNotRun(f'could not run {case.name}: simulator timeout after {self.timeout:g} s') from exc
        log = process.stdout+process.stderr
        (directory/'ngspice.log').write_text(log)
        observed, values = classify(process.returncode, log)
        return dict(name=case.name, library=case.library.name if case.library else '', section=case.section,
                    device=case.device, category=case.category, expected=case.expected,
                    observed=observed, exit_code=process.returncode, values=values,
                    wall_seconds=time.monotonic()-started,
                    parameter_literals={k: v for k, v in case.params.items() if isinstance(v, str)},
                    seed=case.seed,
                    required_refusal=case.refusal,
                    refusal_bound=case.refusal is None or bool(re.search(
                        r'(?<![a-z0-9_])'+re.escape(case.refusal)+r'(?![a-z0-9_])', log, re.I)),
                    model_lookup_refusal=bool(re.search(
                        r'could not find a valid modelname', log, re.I)),
                    redefinition_warning=bool(re.search(
                        r'Warning: redefinition of \.subckt .*?, ignored', log, re.I)))

    def batch(self, cases, jobs):
        cases = list(cases)
        if self.plan_complete:
            unexpected = {c.name for c in cases}-self.planned
            if unexpected:
                raise CouldNotRun('unplanned simulator cases: '+', '.join(sorted(unexpected)))
        else:
            self.planned.update(c.name for c in cases)
        completed, errors = {}, []
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = {pool.submit(self.run, c): index for index, c in enumerate(cases)}
            for future in as_completed(futures):
                if future.cancelled():
                    continue
                index = futures[future]
                try:
                    completed[index] = future.result()
                except Exception as exc:
                    errors.append(exc)
                    self.could_not_run.append(cases[index].name)
                    for pending in futures:
                        pending.cancel()
        # Preserve every completed case, including successes after an exception.
        rows = [completed[i] for i in sorted(completed)]
        self.rows.extend(rows)
        if errors:
            raise next((e for e in errors if isinstance(e, CouldNotRun)), errors[0])
        return rows


def case_failures(rows):
    return [r['name']+': expected '+r['expected']+', observed '+r['observed']
            for r in rows if r['expected'] != r['observed']] + [
                r['name']+': missing refusal '+r['required_refusal']
                for r in rows if not r['refusal_bound']]


def current(row):
    if row['observed'] != 'accepted':
        raise ValueError(row['name'] + ': no finite operating point')
    return row['values']['i(vd)']


def same_current(a, b):
    return math.isclose(a, b, rel_tol=CURRENT_TOL, abs_tol=1e-18)


def resistance(row):
    amps = current(row)
    if amps >= 0:
        raise ValueError(row['name'] + ': nonpositive resistance')
    return -row['values']['v(d)']/amps


def resistor_matches(row, expected):
    return row['observed'] == 'accepted' and abs(resistance(row)/expected-1) <= R_TOL


def measurements(runner, root, jobs, *, plan=False):
    lib = root/'models/lib/zpdk45_passive.lib'
    data = Inputs(root)
    params = {k: b['min'] for k, b in data.bounds('res_poly').items()}
    cases, expected = [], []
    for section, factor in RES_CORNERS.items():
        for temp in (-40, 27, 125, 127):
            cases.append(Case(f'resistor-{section}-{temp}', lib, section, 'res_poly', params,
                              category='resistance', temperature=temp))
            dt = temp-REFERENCE_C
            expected.append(data.resistance(**params)*factor*(1+TC1*dt+TC2*dt*dt))
    if plan:
        return cases
    rows = runner.batch(cases, jobs)
    failures = [r['name']+': resistance formula differs' for r, value in zip(rows, expected)
                if not resistor_matches(r, value)]
    measured = [dict(section=r['section'], temperature=c.temperature,
                     expected_ohm=value, measured_ohm=resistance(r))
                for r, c, value in zip(rows, cases, expected)]
    for temp in (-40, 27, 125, 127):
        by_section = {r['section']: r['measured_ohm'] for r in measured if r['temperature'] == temp}
        if not by_section['low'] < by_section['typ'] < by_section['high']:
            failures.append('resistor corner ordering differs')
    return failures, measured


def multipliers(runner, root, jobs, *, plan=False):
    cases = []
    for filename, sections in MOS_LIBRARIES.items():
        for section in sections:
            for polarity in 'np':
                device = polarity+'fet_core'+('' if filename == 'zpdk45.lib' else '_x')
                contract = json.loads((root/f'devices/{polarity}fet_core.json').read_text())
                for count in (1, 3, contract['parameters']['M']['max']):
                    commands = ()
                    if section.endswith('_mc'):
                        # Each MC copy has independent mismatch. Neutralize the
                        # instance offsets after parsing to isolate its wiring.
                        commands = tuple(command for k in range(1, count+1) for command in
                                         (f'alter @m.xdut.m.xc{k}.mc1[delvto] = 0',
                                          f'alter @m.xdut.m.xc{k}.mc1[mulu0] = 1'))
                    cases.append(Case(f'multiplier-{filename}-{section}-{polarity}-{count}',
                                      root/'models/lib'/filename, section, device,
                                      dict(w=1e-6, l=200e-9, nf=1, m=count), category='multiplier',
                                      commands=commands))
    if plan:
        return cases
    rows = runner.batch(cases, jobs)
    failures, measured = [], []
    for index in range(0, len(rows), 3):
        base = current(rows[index])
        if base == 0:
            failures.append(rows[index]['name']+': zero baseline current')
            continue
        for row, case in zip(rows[index:index+3], cases[index:index+3]):
            ratio = current(row)/base
            if not same_current(current(row), base*case.params['m']):
                failures.append(row['name']+': multiplier current differs')
            measured.append(dict(library=row['library'], section=row['section'],
                                 device=row['device'], multiplier=case.params['m'], ratio=ratio,
                                 mismatch_neutralized=bool(case.commands)))
    return failures, measured


def delete_guard(text, case):
    """Remove only the selected public device's guard in the selected section."""
    section = re.search(r'(?ms)^\.lib '+re.escape(case.section)+r'\n(.*?)^\.endl '+
                        re.escape(case.section)+r'$', text)
    if section is None or case.refusal is None:
        raise ValueError('guard mutation lacks a section or refusal name')
    body = section[1]
    device = re.search(r'(?m)^\.subckt '+re.escape(case.device)+r' .*$', body)
    if device is None:
        raise ValueError('guard mutation lacks a device')
    label = case.refusal.removeprefix('zpdk45_refuse_')
    ending = re.search(r'(?m)^\.ends '+re.escape(case.device)+r'\s*$', body[device.end():])
    if ending is None:
        raise ValueError('guard mutation lacks a device end')
    guard = re.search(r'(?m)^\.if [^\n]+\nMref_'+re.escape(label)+
                      r' [^\n]+\n\.endif\n', body[device.end():device.end()+ending.start()])
    if guard is None:
        raise ValueError('range-guard mutation did not match')
    offset = section.start(1)+device.end()
    return text[:offset+guard.start()]+text[offset+guard.end():]


def guard_deletion_controls(runner, root, jobs, *, plan=False):
    cases = [c for c in range_cases(root) if c.refusal and
             (c.category == 'range' or (c.category == 'geometry_partial' and
                                       c.name.endswith('-positive-as')))]
    mutations = []
    for case in cases:
        path = runner.scratch/(case.name+'-deleted.lib')
        path.write_text(delete_guard(case.library.read_text(), case))
        mutations.append(replace(case, name=case.name+'-deleted', library=path,
                                 category='guard_deletion'))
    if plan:
        return mutations
    original = {r['name']: r for r in runner.rows}
    rows = runner.batch(mutations, jobs)
    return [dict(library=c.library.name, section=c.section, device=c.device,
                 guard=c.refusal, original_bound=original[c.name]['refusal_bound'],
                 mutated_observed=r['observed'], mutated_bound=r['refusal_bound'],
                 differences=case_failures([r]),
                 detected=not case_failures([original[c.name]]) and
                 r['observed'] in ('accepted', 'refused') and not r['refusal_bound'] and bool(case_failures([r])))
            for c, r in zip(cases, rows)]


def neutralize_random(text):
    """Build-only copy: replace complete agauss calls, retaining all shifts/wiring."""
    return map_random_calls(text, lambda call: '0')


def map_random_calls(text, transform):
    position = 0
    while 'agauss(' in text[position:]:
        start = text.index('agauss(', position)
        end, depth = start+len('agauss('), 1
        while depth and end < len(text):
            depth += (text[end] == '(') - (text[end] == ')')
            end += 1
        if depth:
            raise ValueError('unterminated random expression')
        replacement = transform(text[start:end])
        text = text[:start]+replacement+text[end:]
        position = start+len(replacement)
    return text


def section_body(text, section, transform):
    pattern = r'(?ms)(^\.lib '+re.escape(section)+r'\n)(.*?)(^\.endl '+re.escape(section)+r'$)'
    changed, count = re.subn(pattern, lambda m: m[1]+transform(m[2])+m[3], text)
    if count != 1:
        raise ValueError('electrical mutation lacks a section')
    return changed


def electrical_mutation(text, section, polarity, kind):
    def transform(body):
        if kind == 'threshold':
            pattern = r'(?m)(^\.model zpdk45_'+polarity+r'fet_core\.1 [^\n]+\n(?:\+[^\n]*\n)*?\+ vth0=)(\S+)'
            body, count = re.subn(pattern, lambda m: m[1]+format(float(m[2])+.05, '.17g'), body)
        elif kind == 'length':
            # Mutate every device/copy line of this polarity, leaving guard l intact.
            pattern = r'(?m)(^M(?:1|c1) d g s b zpdk45_'+polarity+r'fet_core .*? l=)\{l\}'
            body, count = re.subn(pattern, lambda m: m[1]+'200n', body)
        elif kind == 'corner':
            pattern = r'(?m)(^M(?:1|c1) d g s b zpdk45_'+polarity+r'fet_core .*? delvto=)(?:\{\([^)]*\)|[^\s{]+)'
            body, count = re.subn(pattern, lambda m: m[1]+('{' if m[0].endswith(')') else '')+'0', body)
        else:
            raise ValueError('unknown electrical mutation')
        if count != 1:
            raise ValueError('electrical mutation did not match once: '+kind)
        return body
    return section_body(text, section, transform)


def section_comparison(runner, root, jobs, *, plan=False):
    """Every section at two lengths vs the base plus its independently derived shift.

    Random calls alone are zeroed in a build copy of mismatch sections. This
    preserves their actual global shifts, embedded models and dimension wiring.
    Other probes retain the shipped random expressions.
    """
    magnitudes = offsets(amplitudes(root))
    cases, references = [], []
    for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
        library = root/'models/lib'/filename
        path = runner.scratch/('mean-'+filename)
        path.write_text(neutralize_random(library.read_text()))
        for section in LIBRARIES[filename]:
            corner = section.removesuffix('_mc')
            for polarity in 'np':
                signs = CORNERS.get(corner, (0, 0))
                shift = float(magnitudes[polarity])*signs['np'.index(polarity)]*(1 if polarity == 'n' else -1)
                for length in (120e-9, 200e-9):
                    tag = f'comparison-{filename}-{section}-{polarity}-{length:g}'
                    params = dict(w=1e-6, l=length, nf=1, m=1)
                    reference = Case(tag+'-base', root/'models/lib/zpdk45.lib', 'tt',
                                     polarity+'fet_core', dict(params, delvto=shift),
                                     category='section_comparison')
                    wrapper = replace(reference, name=tag+'-wrapper', library=path,
                                      section=section, device=polarity+'fet_core_x', params=params)
                    cases += [reference, wrapper]
                    references.append((filename, section, polarity, shift, wrapper))
    mutations = []
    for filename, section, polarity, shift, case in references:
        for kind in ('threshold', 'length') + (('corner',) if shift else ()):
            path = runner.scratch/(case.name+'-'+kind+'.lib')
            path.write_text(electrical_mutation(case.library.read_text(), section, polarity, kind))
            mutations.append(replace(case, name=case.name+'-'+kind, library=path,
                                     category='electrical_control'))
    if plan:
        return cases+mutations
    rows = runner.batch(cases, jobs)
    failures, measured, controls = [], [], []
    for (filename, section, polarity, shift, case), a, b in zip(references, rows[::2], rows[1::2]):
        equal = same_current(current(a), current(b))
        if not equal:
            failures.append(b['name']+': base-model current differs')
        measured.append(dict(library=filename, section=section, device=b['device'],
                             length_m=case.params['l'], expected_delvto_V=shift,
                             base_current_A=current(a), subcircuit_current_A=current(b), equal=equal,
                             random_calls_zeroed=section.endswith('_mc')))
        for kind in ('threshold', 'length') + (('corner',) if shift else ()):
            controls.append(dict(library=filename, section=section, device=b['device'],
                                 length_m=case.params['l'], mutation=kind,
                                 reference_current_A=current(a), original_equal=equal))
    mutated = runner.batch(mutations, jobs)
    for control, row in zip(controls, mutated):
        control.update(observed=row['observed'], measured_current_A=row['values'].get('i(vd)'),
                       differs=row['observed'] == 'accepted' and not same_current(
                           control['reference_current_A'], current(row)))
    # A constant length may coincide with one sample; each mutation must differ
    # at at least one length, with all its unmodified comparisons passing.
    groups = {}
    for control in controls:
        key = '/'.join(control[k] for k in ('library', 'section', 'device', 'mutation'))
        groups.setdefault(key, []).append(control)
    detected = {key: all(c['original_equal'] and c['observed'] == 'accepted' for c in group)
                and any(c['differs'] for c in group) for key, group in groups.items()}
    return failures, measured, dict(detected=all(detected.values()), by_mutation=detected,
                                    observations=controls)


def numerical_controls(runner, root, jobs, *, plan=False):
    """Mutation witnesses for passive rounding/ranges and close grid faults."""
    cases = list(range_cases(root))
    passive = root/'models/lib/zpdk45_passive.lib'
    stripped = runner.scratch/'passive-no-allowance.lib'
    stripped.write_text(passive.read_text().replace('*(1-1e-12)', '').replace('*(1+1e-12)', ''))
    widened = runner.scratch/'passive-wide-allowance.lib'
    widened.write_text(passive.read_text().replace('1e-12', '1e-6'))
    paths = {}
    for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib', 'zpdk45_passive.lib'):
        path = runner.scratch/('loose-grid-'+filename)
        path.write_text((root/'models/lib'/filename).read_text().replace('> 1e-6', '> 0.4')
                        .replace('< 1e-8', '< 0.4'))
        paths[filename] = path
    probes, expectations = [], []
    for case in cases:
        if case.category in ('passive_division', 'passive_product'):
            # Require the pinned double-arithmetic result at both edges:
            # only outward rounding is refused after removing the allowance.
            expected = passive_rounding_verdict(case)
            probes.append(replace(case, name=case.name+'-stripped', library=stripped,
                                  category='numerical_control'))
            expectations.append(('passive_allowance_removed', case, expected))
        elif case.category == 'passive_range_binding':
            probes.append(replace(case, name=case.name+'-widened', library=widened,
                                  category='numerical_control'))
            expectations.append(('passive_allowance_widened', case, 'accepted'))
        elif case.category == 'grid_near':
            probes.append(replace(case, name=case.name+'-loose', library=paths[case.library.name],
                                  category='numerical_control'))
            expectations.append(('grid_loosened', case, 'accepted'))
    if plan:
        return probes
    original = {r['name']: r for r in runner.rows}
    rows = runner.batch(probes, jobs)
    observations = [dict(mutation=kind, name=case.name, expected_in_copy=expected,
                         original_observed=original[case.name]['observed'],
                         mutated_observed=row['observed'],
                         detected=not case_failures([original[case.name]]) and row['observed'] == expected,
                         changes_verdict=bool(case_failures([row])))
                    for (kind, case, expected), row in zip(expectations, rows)]
    return dict(detected=all(c['detected'] for c in observations) and
                all(any(c['changes_verdict'] for c in observations if
                        c['mutation'] == 'passive_allowance_removed' and
                        ('-division-' if kind == 'min' else '-product-') in c['name'])
                    for kind in ('min', 'max')),
                observations=observations)


def passive_rounding_verdict(case):
    """Which exact edge witnesses round outward in pinned double arithmetic?"""
    product = case.category == 'passive_product'
    marker = '*1e9}' if product else '/1n}'
    expression = next(v for v in case.params.values() if isinstance(v, str) and marker in v)
    operand = expression[1:].split('*' if product else '/')[0]
    metres = Fraction(operand[:-1])/10**6 if product else Fraction(operand)
    exact = float(metres*10**9)
    computed = float(operand[:-1])*1e-6*1e9 if product else float(metres)/1e-9
    outward = computed > exact if product else computed < exact
    return 'refused' if outward else 'accepted'


def controls_and_limits(runner, root, jobs, *, plan=False):
    """Actual simulator mutations, including positive witnesses for each hazard."""
    scratch = runner.scratch
    base = root/'models/lib/zpdk45.lib'
    mc = root/'models/lib/zpdk45_mc.lib'
    passive = root/'models/lib/zpdk45_passive.lib'
    text = mc.read_text()
    shadow = scratch/'shadow'
    shadow.mkdir(exist_ok=True)
    shifted, n = re.subn(r'(?m)^(\+ vth0=)(\S+)',
                         lambda m: m[1]+format(float(m[2])+.05, '.17g'), base.read_text(), count=1)
    if n != 1:
        raise ValueError('threshold mutation did not match')
    stale = shadow/'zpdk45.lib'
    stale.write_text(shifted)
    params = dict(w=1e-6, l=50e-9, nf=1, m=1)
    witness = Case('stale-direct-original', base, 'tt', 'nfet_core', params,
                   category='negative_control')
    direct_cases = [witness, replace(witness, name='stale-direct-shifted', library=stale)]
    # Reintroduce the previous include in a build-only copy: the same stale
    # file must make the old wrapper select a different electrical model.
    tt, = re.findall(r'(?ms)^\.lib tt\n(.*?)^\.endl tt$', text)
    legacy = re.sub(r'(?m)^\.model zpdk45_[np]fet_core\.1 [^\n]+\n(?:\+[^\n]*\n)+', '', tt)
    legacy = legacy.replace('.options wnflag=1\n', '.lib zpdk45.lib tt\n')
    legacy = legacy.replace('d g s b zpdk45_', 'd g s b ')
    legacy_path = scratch/'legacy.lib'
    legacy_path.write_text('.lib tt\n'+legacy+'.endl tt\n')
    (scratch/'zpdk45.lib').write_bytes(base.read_bytes())
    witness = replace(witness, name='legacy-include-original', library=legacy_path, device='nfet_core_x')
    legacy_cases = [witness, replace(witness, name='legacy-include-stale', cwd=shadow)]
    shadow_cases = []
    for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
        for section in LIBRARIES[filename]:
            for polarity in 'np':
                case = Case(f'shadow-{filename}-{section}-{polarity}', root/'models/lib'/filename,
                            section, polarity+'fet_core_x', params, category='negative_control')
                shadow_cases += [case, replace(case, name=case.name+'-stale', cwd=shadow)]

    # Swap whole sections, preserving syntax and guards; formula must catch it.
    swapped = passive.read_text().replace('.lib low\n', '.lib swap\n').replace('.endl low\n', '.endl swap\n')
    swapped = swapped.replace('.lib high\n', '.lib low\n').replace('.endl high\n', '.endl low\n')
    swapped = swapped.replace('.lib swap\n', '.lib high\n').replace('.endl swap\n', '.endl high\n')
    swapped_path = scratch/'swapped.lib'
    swapped_path.write_text(swapped)
    data = Inputs(root)
    rp = {k: b['min'] for k, b in data.bounds('res_poly').items()}
    case = Case('swapped-original', passive, 'low', 'res_poly', rp, category='negative_control')
    swapped_cases = [case, replace(case, name='swapped-control', library=swapped_path)]
    expected = data.resistance(**rp)*RES_CORNERS['low']

    # Duplicate section definitions have no reliable library-local state with
    # which to reject the next .lib. Freeze both orderings as a stated limit.
    cases = []
    for filename, first, second, device, p in (
        ('zpdk45_corner.lib', 'ff', 'ss', 'nfet_core_x', params),
        ('zpdk45_mc.lib', 'tt', 'ss_mc', 'nfet_core_x', params),
        ('zpdk45_passive.lib', 'low', 'high', 'res_poly', rp)):
        library = root/'models/lib'/filename
        for a, b in ((first, second), (second, first)):
            case = Case(f'duplicate-{filename}-{a}', library, a, device, p, category='section_limit')
            cases += [case, replace(case, name=case.name+'-then-'+b, extra_sections=((library, b),))]
    if plan:
        return direct_cases+legacy_cases+shadow_cases+swapped_cases+cases
    a, b = runner.batch(direct_cases, jobs)
    stale_effective = not same_current(current(a), current(b))
    a, b = runner.batch(legacy_cases, jobs)
    legacy_detected = not same_current(current(a), current(b))
    rows = runner.batch(shadow_cases, jobs)
    stale_safe = all(rows[i+1]['observed'] == 'refused' or
                     (rows[i]['observed'] == rows[i+1]['observed'] == 'accepted' and
                      same_current(current(rows[i]), current(rows[i+1])))
                     for i in range(0, len(rows), 2))
    a, b = runner.batch(swapped_cases, jobs)
    swapped_detected = resistor_matches(a, expected) and not resistor_matches(b, expected)
    controls = dict(stale_threshold_changes_direct_witness=stale_effective,
                    legacy_include_hazard_detected=legacy_detected,
                    stale_include_cannot_change_wrappers=stale_safe,
                    swapped_resistor_corner_detected=swapped_detected)
    rows = runner.batch(cases, jobs)
    duplicates = []
    for i in range(0, len(rows), 4):
        distinct = not same_current(current(rows[i]), current(rows[i+2]))
        for j in (i, i+2):
            refused = rows[j+1]['observed'] == 'refused'
            unchanged = (rows[j+1]['observed'] == 'accepted' and
                         same_current(current(rows[j]), current(rows[j+1])))
            duplicates.append(dict(library=rows[j]['library'], first_section=rows[j]['section'],
                                   second_section=cases[j+1].extra_sections[0][1],
                                   observed='refused' if refused else 'first definitions retained',
                                   redefinition_warning=rows[j+1]['redefinition_warning'],
                                   reproduced=distinct and (refused or (unchanged and
                                       rows[j+1]['redefinition_warning']))))
    return controls, duplicates


def mixed_direct_and_subcircuit(runner, root, jobs, *, plan=False):
    base = root/'models/lib/zpdk45.lib'
    cases = []
    for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
        for section in LIBRARIES[filename]:
            library = root/'models/lib'/filename
            for p in 'np':
                tag = f'mixed-{filename}-{section}-{p}'
                params = dict(w=1e-6, l=200e-9, nf=1, m=1)
                direct = Case(tag+'-direct', base, 'tt', p+'fet_core', params,
                              category='mixed_section_limit')
                wrapper = replace(direct, name=tag+'-wrapper', library=library,
                                  section=section, device=p+'fet_core_x')
                cases += [direct, replace(direct, name=tag+'-direct-mixed',
                                           extra_sections=((library, section),)),
                          wrapper, replace(wrapper, name=tag+'-wrapper-base-last',
                                           extra_sections=((base, 'tt'),)),
                          replace(wrapper, name=tag+'-wrapper-base-first', library=base,
                                  section='tt',
                                  extra_sections=((library, section),))]
    if plan:
        return cases
    rows = runner.batch(cases, jobs)
    observations = []
    for i in range(0, len(rows), 5):
        a, b, c, last, first = rows[i:i+5]
        reproduced = (same_current(current(a), current(b)) and
                      all(r['observed'] == r['expected'] and not r['redefinition_warning']
                          for r in (last, first)))
        reproduced = reproduced and all(same_current(current(c), current(r))
                                         for r in (last, first))
        observations.append(dict(library=c['library'], section=c['section'], device=c['device'],
                                 direct_current_A=current(b), standalone_subcircuit_current_A=current(c),
                                 base_first_observed=first['observed'], base_last_observed=last['observed'],
                                 expected_with_base=last['expected'],
                                 model_lookup_refusal_both_orders=all(
                                     r['model_lookup_refusal'] for r in (last, first)),
                                 redefinition_warning=any(r['redefinition_warning'] for r in (b, last, first)),
                                 reproduced=reproduced))
    return observations


def outcome(result):
    if result.get('execution') != 'RUN' or result.get('verdict') not in ('PASS', 'FAIL'):
        return 2
    if result.get('verdict') == 'PASS' and result.get('cases_planned') != result.get('cases_ran'):
        return 2
    return 0 if result.get('verdict') == 'PASS' else 1


def preflight(runner):
    """Prove the simulator can source and solve a circuit without any library."""
    row, = runner.batch([Case('simulator-preflight', None, '', '', {}, category='preflight')], job_budget())
    if row['observed'] != 'accepted' or not same_current(current(row), -.001):
        log = (runner.scratch/row['name']/'ngspice.log').read_text()
        raise RuntimeError('simulator preflight failed (no library), exit '+
                           str(row['exit_code'])+': '+log[-1200:].strip())
    return dict(observed=row['observed'], current_A=current(row), wall_seconds=row['wall_seconds'])


def top_level_models(runner, root, jobs, *, plan=False):
    """Outer and instantiated inner models, with placeholder-removal controls."""
    cases = []
    no_placeholder = runner.scratch/'no-placeholder.lib'
    no_placeholder.write_text(remove_placeholders((root/'models/lib/zpdk45_mc.lib').read_text()))
    passive = root/'models/lib/zpdk45_passive.lib'
    rp = {k: b['min'] for k, b in Inputs(root).bounds('res_poly').items()}
    for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
        for section in LIBRARIES[filename]:
            for polarity in 'np':
                tag = f'outer-model-{filename}-{section}-{polarity}'
                case = Case(tag, root/'models/lib'/filename, section, polarity+'fet_core_x',
                            dict(w=1e-6, l=200e-9, nf=1, m=1), category='model_compatibility')
                for kind in ('D', 'SW', 'R', 'NMOS'):
                    for order in ('before', 'after'):
                        statement = ('.model unused '+kind,)
                        probe = replace(case, name=tag+'-'+kind+'-'+order,
                                        statements=statement if order == 'before' else (),
                                        statements_after=statement if order == 'after' else ())
                        cases.append(probe)
                        if section.endswith('_mc'):
                            base = root/'models/lib/zpdk45.lib'
                            cases += [replace(probe, name=probe.name+'-base-last',
                                              extra_sections=((base, 'tt'),)),
                                      replace(probe, name=probe.name+'-base-first', library=base,
                                              section='tt', extra_sections=((case.library, section),)),
                                      replace(probe, name=probe.name+'-no-placeholder', library=no_placeholder,
                                              expected='refused', category='model_scope_control')]
                cases.append(replace(case, name=tag+'-nested-passive',
                    extra_sections=((passive, 'typ'),), statements=(
                        '.subckt user_cell a b', '.model local_d D', 'Dlocal a b local_d',
                        '.ends user_cell', 'Vlocal local 0 0.1', 'Xlocal local 0 user_cell',
                        'Vpass pass 0 1', f'Xpass pass 0 res_poly W={rp["W"]} L={rp["L"]}',
                        '.subckt mc_copy a b', 'Ruser a b 1k', '.ends mc_copy',
                        'Xuser local 0 mc_copy')))
                # The library's recognition placeholders have the same documented
                # effect as any top-level model on a user's enclosing MOS model.
                cases.append(replace(case, name=tag+'-user-enclosing-mos',
                    expected='refused' if section.endswith('_mc') else 'accepted',
                    statements=('.subckt user_outer a b', '.model user_m NMOS',
                        '.subckt user_inner a b', 'Muser a a b b user_m w=1u l=200n',
                        '.ends user_inner', 'Xinner a b user_inner', '.ends user_outer',
                        'Vlocal local 0 0.1', 'Xlocal local 0 user_outer')))
    if plan:
        return cases
    rows = runner.batch(cases, jobs)
    return [dict(name=r['name'], section=r['section'], expected=r['expected'], observed=r['observed'],
                 model_lookup_refusal=r['model_lookup_refusal'],
                 reproduced=not case_failures([r]) and
                 (r['expected'] != 'refused' or r['model_lookup_refusal'])) for r in rows]


def remove_placeholders(text):
    """Remove only the two recognition models per mismatch section."""
    for polarity in 'np':
        line = f'.model zpdk45_{polarity}fet_core.0 {polarity}mos level=54 version=4.8\n'
        if text.count(line) != len(MC_CORNERS):
            raise ValueError('placeholder mutation did not match every section')
        text = text.replace(line, '')
    return text


def private_model_bindings(runner, root, jobs, *, plan=False):
    """Private base names must refuse; unsuffixed placeholders expose a device."""
    library = root/'models/lib/zpdk45_mc.lib'
    text = library.read_text()
    remove_placeholders(text)  # Validate the exact ten mutation sites.
    for polarity in 'np':
        text = text.replace(f'.model zpdk45_{polarity}fet_core.0 ',
                            f'.model zpdk45_{polarity}fet_core ')
    unsafe = runner.scratch/'bindable-placeholders.lib'
    unsafe.write_text(text)
    cases = []
    for section in LIBRARIES[library.name]:
        for polarity in 'np':
            case = Case(f'private-model-{section}-{polarity}', library, section,
                        f'zpdk45_{polarity}fet_core', dict(w=1e-6, l=200e-9, nf=1, m=1),
                        'refused', 'private_model_binding')
            cases += [case, replace(case, name=case.name+'-unsuffixed', library=unsafe,
                                   expected='accepted' if section.endswith('_mc') else 'refused',
                                   category='private_model_control')]
    if plan:
        return cases
    rows = runner.batch(cases, jobs)
    failures = case_failures(rows)
    failures += [r['name']+': missing model-name refusal' for r in rows
                 if r['expected'] == 'refused' and not r['model_lookup_refusal']]
    controls = [r for r in rows if r['category'] == 'private_model_control' and
                r['expected'] == 'accepted']
    # An accepted control has a finite OP and must fail the shipped refusal probe.
    detected = len(controls) == 2*len(MC_CORNERS) and all(
        r['observed'] == 'accepted' and case_failures([dict(r, expected='refused')])
        for r in controls)
    return failures, dict(observations=rows, unsuffixed_control_detected=detected)


def per_copy_model_scope(text):
    """Recreate the slow placement, with one full card per expanded copy."""
    pattern = (r'(?ms)(^\.subckt [np]fet_core_x [^\n]+\n)'
               r'(^\.param [^\n]+\n)'
               r'(^\.model zpdk45_[np]fet_core\.1 [^\n]+\n(?:\+[^\n]*\n)+)'
               r'(.*?)'
               r'(^\.subckt zpdk45_mc_copy [^\n]+\n)')
    def transform(body):
        changed, count = re.subn(pattern, lambda m: m[1]+m[2]+m[4]+m[5]+m[3], body)
        if count != 2:
            raise ValueError('per-copy model mutation did not match both polarities')
        return changed
    for corner in MC_CORNERS:
        text = section_body(text, corner+'_mc', transform)
    return text


def strict_count_guards(text):
    """Remove only the count tolerance, keeping normalization and other guards."""
    for key in ('nf', 'm'):
        text, count = re.subn(re.escape(f'!(abs({key}-nint({key})) <= 1e-9*max(abs(nint({key})),1))'),
                              f'{key} <> floor({key})', text)
        if count == 0:
            raise ValueError('count mutation did not match: '+key)
    return text


def previous_mc_library(text):
    """Reconstruct the pre-repair interface with the current shipped model card."""
    text = text.replace(' '+DEFAULTS, '').replace('\n'.join(geometry_guard())+'\n', '')
    text = text.replace(' '+FORWARD, '')
    for nf in ('nf', 'nf_count'):
        text = text.replace(instance_terms(nf=nf, optional=True), instance_terms(nf=nf))
    text = strict_count_guards(remove_placeholders(text)).replace('zpdk45_mc_copy', 'mc_copy')
    # Regenerated for symmetric channel capacitances; retains an exact pin
    # on the entire pre-repair interface with the current electrical card.
    text = text.replace('.param nf_count={nint(nf)} m_count={nint(m)}\n', '')
    text = text.replace('nf_count', 'nf').replace('m_count', 'm')
    digest = hashlib.sha256(text.encode()).hexdigest()
    if digest != '751baae5932b81206946b4ae1f7b3db37c0d02520f3ec9acdb08e8d3b18d5244':
        raise ValueError('pre-repair mismatch library identity differs')
    return text


def count_cases(root=ROOT):
    """Division and both sides of the relative whole-count allowance."""
    for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
        for section in LIBRARIES[filename]:
            for polarity in 'np':
                contract = json.loads((root/f'devices/{polarity}fet_core.json').read_text())['parameters']
                for key in ('nf', 'm'):
                    hi, lo = (contract[key.upper()][edge] for edge in ('max', 'min'))
                    counts = sorted({lo, 6, 7, 13, 38, hi} & set(range(lo, hi+1)))
                    unit = Fraction(str(contract['W']['min']))/10**9
                    for count in counts:
                        expression = '{'+literal(unit*count, 'u')+'/'+literal(unit, 'n')+'}'
                        yield count_case(filename, section, polarity, key, count, expression,
                                         'division', contract, root)
                    for expression in ('{0/0}', '{sqrt(-1)}'):
                        case = count_case(filename, section, polarity, key, lo, expression,
                                          'nan-'+expression[1:-1].replace('/', '-'), contract, root)
                        yield replace(case, expected='refused',
                                      refusal='zpdk45_refuse_'+key+'_not_integer')
                    # Equivalent division whose denominator also uses micro units.
                    yield count_case(filename, section, polarity, key, 6,
                                     '{'+literal(unit*6, 'u')+'/'+literal(unit, 'u')+'}',
                                     'division-micro', contract, root)
                    for count in sorted({lo, min(lo+2, hi), hi}):
                        for side in (-1, 1):
                            for ppb, accepted in (('0.99', True), ('1.01', False)):
                                expression = f'{{{count}*(1+({side}*{ppb}e-9))}}'
                                case = count_case(filename, section, polarity, key, count, expression,
                                                  f'ppb-{side}-{ppb}', contract, root)
                                if not accepted:
                                    case = replace(case, expected='refused',
                                                   refusal='zpdk45_refuse_'+key+'_not_integer')
                                yield case


def count_case(filename, section, polarity, key, count, expression, tag, contract, root):
    params = dict(w=contract['W']['min']*(count if key == 'nf' else 1)*1e-9,
                  l=200e-9, nf=1, m=1)
    params[key] = expression
    return Case(f'count-{filename}-{section}-{polarity}-{key}-{count}-{tag}',
                root/'models/lib'/filename, section, polarity+'fet_core_x', params,
                category='computed_count')


def computed_counts(runner, root, jobs, *, plan=False):
    cases = list(count_cases(root))
    probes, pairs = [], []
    strict = {}
    for filename in ('zpdk45_corner.lib', 'zpdk45_mc.lib'):
        path = runner.scratch/('strict-'+filename)
        path.write_text(strict_count_guards((root/'models/lib'/filename).read_text()))
        strict[filename] = path
    for case in cases:
        probes.append(case)
        if case.expected == 'accepted':
            key = 'nf' if '-nf-' in case.name else 'm'
            # Count comes from the expression's exact rational value for division,
            # or its leading whole number for the near-integer samples.
            expr = case.params[key][1:-1]
            if '/' in expr:
                parts = [Fraction(s.replace('u', 'e-6').replace('n', 'e-9')) for s in expr.split('/')]
                value = round(parts[0]/parts[1])
            else:
                value = int(expr.split('*')[0])
            reference = replace(case, name=case.name+'-integer', params=dict(case.params, **{key: value}))
            probes.append(reference)
            pairs.append((case.name, reference.name))
            if '-division' in case.name:
                probes.append(replace(case, name=case.name+'-strict', library=strict[case.library.name],
                                      category='count_control', refusal='zpdk45_refuse_'+key+'_not_integer'))
    if plan:
        return probes
    rows = runner.batch(probes, jobs)
    lookup = {r['name']: r for r in rows}
    failures = case_failures([r for r in rows if r['category'] != 'count_control'])
    comparisons = [dict(name=a, equal=lookup[a]['observed'] == lookup[b]['observed'] == 'accepted' and
                        same_current(current(lookup[a]), current(lookup[b]))) for a, b in pairs]
    failures += [r['name']+': rounded-count current differs' for r in comparisons if not r['equal']]
    controls = [r for r in rows if r['category'] == 'count_control']
    # Some divisions are exact; require the strict-copy failure for every
    # expression that rounds off an integer in pinned double arithmetic.
    detected = []
    for case, row in zip([c for c in probes if c.category == 'count_control'], controls):
        expr = next(v for v in case.params.values() if isinstance(v, str) and '/' in v)
        a, b = [float(s[:-1])*{'u': 1e-6, 'n': 1e-9}[s[-1]]
                for s in expr[1:-1].split('/')]
        expected = 'accepted' if a/b == math.floor(a/b) else 'refused'
        detected.append(dict(name=row['name'], expected=expected, observed=row['observed'],
                             detected=row['observed'] == expected and
                             (expected == 'accepted' or row['refusal_bound'])))
    mutation_detected = all(c['detected'] for c in detected) and any(
        c['expected'] == 'refused' for c in detected)
    return failures, dict(comparisons=comparisons, off_integer_refusals=sum(
        c.expected == 'refused' for c in cases), strict_controls=detected,
        tolerance_removal_detected=mutation_detected)


def spread_matches(before, after):
    """Three combined standard errors of log(s) for two Gaussian samples.

    This project comparison allowance tests preservation, not the accuracy of
    the physical distribution. Exact paired equality determines the verdict.
    """
    a, b = statistics.stdev(before), statistics.stdev(after)
    allowance = 3*math.sqrt(1/(2*(len(before)-1))+1/(2*(len(after)-1)))
    return dict(before_std_A=a, after_std_A=b, std_ratio=b/a if a else None,
                log_std_allowance=allowance,
                within_statistical_error=a > 0 and b > 0 and abs(math.log(b/a)) <= allowance)


def mismatch_statistics(runner, root, jobs, *, plan=False):
    """Nominal and seeded spread against the byte-pinned pre-repair library."""
    text = (root/'models/lib/zpdk45_mc.lib').read_text()
    previous = previous_mc_library(text)
    libraries = {}
    for name, body in (('before', previous), ('after', text),
                       ('before-neutral', neutralize_random(previous)),
                       ('after-neutral', neutralize_random(text)),
                       ('double-random', map_random_calls(text, lambda call: '(2*'+call+')'))):
        path = runner.scratch/('statistics-'+name+'.lib')
        path.write_text(body)
        libraries[name] = path
    cases, groups = [], []
    sample_size = 32
    for corner in MC_CORNERS:
        section = corner+'_mc'
        for polarity in 'np':
            ps = json.loads((root/f'devices/{polarity}fet_core.json').read_text())['parameters']
            for geometry, params in (
                    ('nominal', dict(w=1e-6, l=200e-9, nf=1, m=1)),
                    ('copies', dict(w=1e-6, l=200e-9, nf=1, m=3)),
                    ('small', dict(w=ps['W']['min']*1e-9, l=ps['L']['min']*1e-9, nf=1, m=1)),
                    ('large', dict(w=ps['W']['max']*1e-9, l=ps['L']['max']*1e-9, nf=1, m=1)),
                    ('fingers', dict(w=16e-6, l=1e-6, nf=8, m=5))):
                tag = f'statistics-{section}-{polarity}-{geometry}'
                case = Case(tag, libraries['before'], section, polarity+'fet_core_x',
                            params, category='mismatch_statistics')
                for stage in ('before-neutral', 'after-neutral'):
                    cases.append(replace(case, name=tag+'-'+stage, library=libraries[stage]))
                control = corner == 'tt' and polarity == 'n' and geometry == 'nominal'
                for stage in ('before', 'after')+(('double-random',) if control else ()):
                    for sample in range(sample_size):
                        cases.append(replace(case, name=f'{tag}-{stage}-{sample}',
                                             library=libraries[stage], seed=SEED+sample))
                groups.append((tag, section, polarity, geometry, params, control))
    if plan:
        return cases
    rows = runner.batch(cases, jobs)
    lookup = {r['name']: r for r in rows}
    failures = case_failures(rows)
    comparisons, negative = [], {}
    for tag, section, polarity, geometry, params, control in groups:
        before, after = [[current(lookup[f'{tag}-{stage}-{sample}']) for sample in range(sample_size)]
                         for stage in ('before', 'after')]
        a, b = [current(lookup[tag+'-'+stage+'-neutral']) for stage in ('before', 'after')]
        spread = spread_matches(before, after)
        nominal_equal = a == b
        paired_equal = before == after
        comparisons.append(dict(section=section, polarity=polarity, geometry=geometry, params=params,
            sample_size=sample_size, before_nominal_A=a, after_nominal_A=b,
            nominal_equal=nominal_equal, before_mean_A=statistics.mean(before),
            after_mean_A=statistics.mean(after), paired_currents_equal=paired_equal, **spread))
        if not nominal_equal or not paired_equal:
            failures.append(tag+': mismatch nominal or paired current changed')
        if control:
            doubled = [current(lookup[f'{tag}-double-random-{s}']) for s in range(sample_size)]
            negative = spread_matches(before, doubled)
            negative['detected'] = before != doubled and nominal_equal
    return failures, dict(baseline_sha256=hashlib.sha256(previous.encode()).hexdigest(),
                          comparisons=comparisons, doubled_random_control=negative)


LOAD_INSTANCES = 200
PASSIVE_LOAD_PROBES = {'passive-load': (False, False)}
if INDUCTOR_LIBRARY in LIBRARIES:
    PASSIVE_LOAD_PROBES.update({'inductor-load': (True, True), 'inductor-missing-library': (True, False)})


def passive_timing_intervals(log):
    # Count interval lines before parsing so an extra malformed line also fails.
    records = list(re.finditer(r'(?m)^[ \t]*(elapsed|CPU) time since last call\b(.*)$', log))
    if len(records) != 2:
        return None
    # The source timer precedes the analysis, and the op timer follows the
    # analysis and its printed current and voltage.
    start, stop = records[0].end(), records[1].start()
    for marker in (r'Doing analysis at TEMP\b', r'No\. of Data Rows[ \t]*:[ \t]*1[ \t]*$'):
        matches = list(re.finditer(rf'(?m)^[ \t]*{marker}', log))
        if len(matches) != 1 or not start < matches[0].start() < stop:
            return None
        start = matches[0].end()
    for vector in ('i(vd)', 'v(d)'):
        readings = list(re.finditer(rf'(?mi)^[ \t]*{re.escape(vector)}[ \t]*=', log))
        if len(readings) != 1 or not start < readings[0].start() < stop:
            return None
    times = []
    for match in records:
        clock, record = match.groups()
        field = re.fullmatch(r' \(seconds\) = (\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)'
                             r'(?:[eE][+-]?[0-9]+)?)[ \t]*', record)
        if field is None:
            return None
        seconds = float(field[1])
        if not math.isfinite(seconds):
            return None
        times.append((seconds, clock))
    return times


def passive_load_times(runner, library_dir):
    """Measure source and op separately with ngspice's own rusage timer."""
    failures, observations = [], {}
    for name, (place_coil, load_coil) in PASSIVE_LOAD_PROBES.items():
        directory = runner.scratch/name
        directory.mkdir(parents=True, exist_ok=True)
        lines = ['Passive library operating point', f'.lib "{library_dir/PASSIVE_LIBRARY}" typ',
                 'Vd d 0 1', 'Xload d 0 res_poly W=100 L=200000',
                 # An .if prevents early pruning of unused subcircuits.
                 '.if (0)', 'Runused d 0 1e12', '.endif']
        if load_coil:
            lines.append(f'.lib "{library_dir/INDUCTOR_LIBRARY}" typ')
        if place_coil:
            lines.append('Xcoil d 0 ind_spiral DOUT=80000 W=1600 S=1500 N=4')
        missing_library = place_coil and not load_coil
        entry = 'payload.cir' if missing_library else 'driver.cir'
        if missing_library:
            lines += ['.op', '.print op v(d)']
        else:
            (directory/'driver.cir').write_text(
                'Passive library read timer\n.control\nrusage cputime\nsource payload.cir\n'
                'rusage cputime\nop\nprint i(vd) v(d)\nrusage cputime\nquit\n.endc\n.end\n')
        (directory/'payload.cir').write_text('\n'.join([*lines, '.end', '']))
        try:
            result = timed_run([str(runner.executable), '-n', '-Dno_spinit', '-b', entry],
                               directory/'ngspice.log', case=name, mode='passive-source-op', tool='ngspice',
                               cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, timeout=runner.timeout,
                               env=single_thread_env(extra={'TMPDIR': str(directory)}))
        except subprocess.TimeoutExpired as exc:
            runner.could_not_run.append(name)
            raise CouldNotRun(f'could not run {name}: simulator timeout after {runner.timeout:g} s') from exc
        log = result.stdout
        (directory/'ngspice.log').write_text(log)
        row = dict(name=name, exit_code=result.returncode)
        if missing_library:
            diagnostic = re.search(r'(?im)^\s*error: unknown subckt: xcoil\b[^\n]*\bind_spiral\b[^\n]*', log)
            row['missing_subcircuit_detected'] = (result.returncode > 0 and diagnostic is not None
                                                  and 'No. of Data Rows' not in log)
            if diagnostic:
                row['diagnostic'] = diagnostic[0].strip()
            if not row['missing_subcircuit_detected']:
                failures.append(name+': expected ngspice to report an unknown ind_spiral subcircuit')
        elif classify(result.returncode, log)[0] != 'accepted':
            failures.append(name+': missing a successful ngspice source and operating point timing')
        elif (times := passive_timing_intervals(log)) is None:
            failures.append(name+': unusable ngspice source and operating point timing')
        else:
            (row['source_seconds'], row['source_clock']), (row['op_seconds'], row['op_clock']) = times
        observations[name] = row
        runner.load_rows.append(row)
    return failures, observations


def cpu_process(argv, log_path, timeout, env):
    """Measure this child's user+system CPU, never aggregate concurrent children.

    File output avoids pipe backpressure while wait4 supplies per-process usage.
    Set Popen's return code after reaping so its context manager cannot reap twice.
    """
    started = time.monotonic()
    with invocation(log_path.with_suffix('.execution.json'), argv, case=log_path.parent.name,
                    mode='paired-source-cpu', tool='ngspice', timeout=timeout, started=started) as row, \
            log_path.open('w') as output, child_process(
                argv, started=started, timeout=timeout, stdout=output, stderr=subprocess.STDOUT, env=env) as process:
        usage, timed_out = process.wait()
        row['exit_status'] = process.returncode
        if timed_out:
            raise subprocess.TimeoutExpired(argv, timeout)
    return process.returncode, usage.ru_utime+usage.ru_stime, time.monotonic()-started


def timed_load(runner, library, section, name):
    """Measure one complete source operation, serially, with child CPU usage."""
    directory = runner.scratch/name
    directory.mkdir(parents=True, exist_ok=True)
    payload = directory/'payload.cir'
    payload.write_text('load-time probe\n.lib "'+str(library)+'" '+section+
        '\nvd d 0 .5\nvg g 0 1\n'+''.join(
            f'X{k} d g 0 0 nfet_core_x w=1u l=200n nf=1 m=1\n'
            for k in range(LOAD_INSTANCES))+'.end\n')
    driver = directory/'driver.cir'
    driver.write_text('load-time driver\n.control\nsource '+str(payload)+
                      '\necho zpdk45_load_complete\nquit\n.endc\n.end\n')
    try:
        code, cpu, wall = cpu_process([str(runner.executable), '-n', '-b', str(driver)],
            directory/'ngspice.log', runner.timeout, single_thread_env(extra={'TMPDIR': str(directory)}))
    except subprocess.TimeoutExpired as exc:
        runner.could_not_run.append(name)
        raise CouldNotRun(f'could not run {name}: simulator timeout after {runner.timeout:g} s') from exc
    log = (directory/'ngspice.log').read_text()
    clean = not ERROR.search(log) and not REFUSAL.search(log)
    row = dict(name=name, cpu_seconds=cpu, wall_seconds=wall,
               completed=code == 0 and clean and 'zpdk45_load_complete' in log,
               clean=clean, exit_code=code)
    runner.load_rows.append(row)
    return row


def load_pairs():
    """Three interleaved pairs per comparison; reverse order in the middle."""
    for repeat in range(3):
        for variant in ('previous', 'mismatch', 'per-copy-control'):
            pair = [('typical', f'load-typical-{variant}-{repeat}'),
                    (variant, f'load-{variant}-{repeat}')]
            yield variant, pair if repeat % 2 == 0 else pair[::-1]


def mismatch_load_time(runner, root):
    """Compare paired child CPU costs; a timeout can never detect the control."""
    text = (root/'models/lib/zpdk45_mc.lib').read_text()
    before, slow = [runner.scratch/(name+'.lib') for name in ('load-before', 'load-per-copy')]
    before.write_text(previous_mc_library(text))
    slow.write_text(per_copy_model_scope(text))
    library = root/'models/lib/zpdk45_mc.lib'
    sources = dict(typical=(library, 'tt'), previous=(before, 'tt_mc'),
                   mismatch=(library, 'tt_mc'), **{'per-copy-control': (slow, 'tt_mc')})
    timings = {kind: [] for kind in sources}
    ratios = {kind: [] for kind in sources if kind != 'typical'}
    failures = []
    for variant, pair in load_pairs():
        measured = {}
        for kind, name in pair:
            row = timed_load(runner, *sources[kind], name)
            timings[kind].append(row)
            measured[kind] = row
            if not row['completed']:
                failures.append(name+': load failed')
            if row['cpu_seconds'] <= 0:
                raise CouldNotRun('could not measure simulator CPU time: '+name)
        ratios[variant].append(measured[variant]['cpu_seconds']/measured['typical']['cpu_seconds'])
    reference = statistics.median(r['cpu_seconds'] for r in timings['typical'])
    # Preserve the contract-derived allowance: up to M_max typical source costs.
    ratio_limit = json.loads((root/'devices/nfet_core.json').read_text())['parameters']['M']['max']
    actual_ratio = statistics.median(ratios['mismatch'])
    if actual_ratio > ratio_limit:
        failures.append('mismatch load exceeds typical-derived bound')
    detected = all(r['completed'] for r in timings['per-copy-control']) and (
        statistics.median(ratios['per-copy-control']) > ratio_limit)
    if not detected:
        failures.append('per-copy model load-time control not detected')
    return failures, dict(instances=LOAD_INSTANCES, measurement='child user + system CPU seconds',
        typical=timings['typical'], typical_median_cpu_seconds=reference,
        ratio_limit=ratio_limit, bound_cpu_seconds=ratio_limit*reference,
        previous=timings['previous'], mismatch=timings['mismatch'],
        per_copy_control=timings['per-copy-control'], paired_ratios=ratios,
        mismatch_typical_ratio=actual_ratio, control_detected=detected)


def case_plan(runner, root):
    """Prepare the full native matrix using the same builders as execution.

    Planning creates only build copies and case descriptions, with no fabricated
    simulator observations or verdicts. It finishes before any library case runs.
    """
    cases = list(range_cases(root))
    for stage in (measurements, multipliers, section_comparison, numerical_controls,
                  guard_deletion_controls, controls_and_limits, mixed_direct_and_subcircuit,
                  top_level_models, private_model_bindings, computed_counts, mismatch_statistics):
        cases.extend(stage(runner, root, job_budget(), plan=True))
    names = ['simulator-preflight']+[c.name for c in cases]
    names += [name for _, pair in load_pairs() for _, name in pair]
    names += list(PASSIVE_LOAD_PROBES)
    if len(names) != len(set(names)):
        raise CouldNotRun('duplicate case names in simulator plan')
    return set(names)


def main(argv=None):
    budget = job_budget()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--jobs', type=int, default=budget, choices=range(1, 65),
                        help='number of processes, capped by the ZPDK45_JOBS budget')
    args = parser.parse_args(argv)
    args.jobs = min(args.jobs, budget)
    started = time.monotonic()
    result = dict(check='models/libraries', execution='NOT_RUN', verdict='ERROR', seed=SEED,
                  cases_planned=0, cases_ran=0, plan_complete=False)
    failures = result['failures'] = []
    runner = None
    try:
        BUILD.mkdir(parents=True, exist_ok=True)
        prefix = os.environ.get('TOOLS_PREFIX')
        if not prefix:
            raise RuntimeError('TOOLS_PREFIX is not set')
        executable = Path(prefix)/'bin/ngspice'
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise RuntimeError('TOOLS_PREFIX/bin/ngspice is not executable')
        version = timed_run([str(executable), '--version'], BUILD/'libraries-ngspice-version.log',
                            mode='version', capture_output=True, text=True,
                            timeout=VERSION_HANG_GUARD_S, check=True).stdout
        match = re.search(r'ngspice-([^\s:]+)', version)
        if not match or match[1] != '44.2':
            raise RuntimeError('pinned ngspice 44.2 is required')
        result['tool_versions'] = {'ngspice': match[1]}
        runner = Runner(executable, BUILD/'libraries')
        runner.scratch.mkdir(exist_ok=True)
        result['simulator_preflight'] = preflight(runner)
        # Keep startup-based headroom on a slower or shared machine.
        # Every matrix case has its own guard.
        runner.timeout = max(CASE_HANG_GUARD_S, 3000*result['simulator_preflight']['wall_seconds'])
        result['case_timeout_seconds'] = runner.timeout
        result['execution'] = 'RUN'
        inventory()
        runner.planned = case_plan(runner, ROOT)
        runner.plan_complete = True
        rows = runner.batch(list(range_cases()), args.jobs)
        failures += case_failures(rows)
        direct_limits = [dict(name=r['name'], observed=r['observed'],
                              current_A=r['values'].get('i(vd)'))
                         for r in rows if r['category'] == 'direct_limit']
        errors, result['resistor_measurements'] = measurements(runner, ROOT, args.jobs)
        failures += errors
        errors, result['multiplier_measurements'] = multipliers(runner, ROOT, args.jobs)
        failures += errors
        errors, result['section_comparison'], shifted = section_comparison(runner, ROOT, args.jobs)
        failures += errors
        result['electrical_controls'] = shifted
        numerical = numerical_controls(runner, ROOT, args.jobs)
        result['numerical_controls'] = numerical
        deletions = guard_deletion_controls(runner, ROOT, args.jobs)
        result['guard_deletion_controls'] = deletions
        controls, duplicates = controls_and_limits(runner, ROOT, args.jobs)
        controls['every_guard_deletion_detected'] = all(r['detected'] for r in deletions)
        controls['shifted_embedded_copy_detected'] = shifted['detected']
        controls['numerical_mutations_detected'] = numerical['detected']
        result['negative_controls'] = controls
        failures += [k+': negative control not detected' for k, detected in controls.items() if not detected]
        failures += [r['library']+': duplicate-section behaviour changed' for r in duplicates if not r['reproduced']]
        mixed = mixed_direct_and_subcircuit(runner, ROOT, args.jobs)
        failures += [r['library']+'/'+r['section']+': mixed-instance behaviour changed'
                     for r in mixed if not r['reproduced']]
        outer_models = top_level_models(runner, ROOT, args.jobs)
        failures += [r['name']+': top-level model behaviour changed'
                     for r in outer_models if not r['reproduced']]
        errors, private_models = private_model_bindings(runner, ROOT, args.jobs)
        failures += errors
        controls['unsuffixed_placeholder_binding_detected'] = private_models['unsuffixed_control_detected']
        if not controls['unsuffixed_placeholder_binding_detected']:
            failures.append('unsuffixed placeholder binding control not detected')
        errors, counts = computed_counts(runner, ROOT, args.jobs)
        failures += errors
        result['computed_counts'] = counts
        errors, result['passive_load_times'] = passive_load_times(runner, ROOT/'models/lib')
        failures += errors
        errors, load_time = mismatch_load_time(runner, ROOT)
        failures += errors
        result['mismatch_load_time'] = load_time
        controls['per_copy_load_cost_detected'] = load_time['control_detected']
        errors, mismatch = mismatch_statistics(runner, ROOT, args.jobs)
        failures += errors
        result['mismatch_statistics'] = mismatch
        controls['count_tolerance_removal_detected'] = counts['tolerance_removal_detected']
        controls['doubled_random_spread_detected'] = mismatch['doubled_random_control']['detected']
        failures += [k+': negative control not detected' for k in (
            'count_tolerance_removal_detected', 'doubled_random_spread_detected') if not controls[k]]
        result['model_compatibility'] = dict(base_beside_subcircuits=mixed, top_level_models=outer_models,
                                           private_models=private_models)
        result['documented_limits'] = dict(direct_instances=dict(
            status='DOCUMENTED_LIMIT', observations=direct_limits,
            behaviour_unchanged=all(r['observed'] == 'accepted' for r in direct_limits)),
            two_sections=dict(status='DOCUMENTED_LIMIT', observations=duplicates),
            monte_carlo_multiplier='Independent random copies; exact scaling measured with instance mismatch neutralized.')
        failures += [r['name']+': unclassified simulator output' for r in runner.rows
                     if r['observed'] == 'error']
        result['failures'] = failures
        result['verdict'] = 'FAIL' if failures else 'PASS'
    except ValueError as exc:
        failures.append(str(exc))
        result['verdict'] = 'FAIL'
    except Exception as exc:
        result.update(verdict='ERROR', error=str(exc))
    if runner:
        rows = runner.rows
        completed = [r['name'] for r in rows+runner.load_rows]
        result.update(cases_planned=len(runner.planned), cases_ran=len(completed),
                      plan_complete=runner.plan_complete, could_not_run=runner.could_not_run)
        if result['verdict'] == 'PASS' and (not runner.plan_complete or
                len(completed) != len(runner.planned) or set(completed) != runner.planned):
            result.update(verdict='ERROR', error='could not run the complete simulator case plan')
        result['instances_tried'] = len(rows)
        result['accepted'] = sum(r['observed'] == 'accepted' for r in rows)
        result['refused'] = sum(r['observed'] == 'refused' for r in rows)
        result['unclassified'] = sum(r['observed'] == 'error' for r in rows)
        coverage = {}
        for row in rows:
            if row['category'] != 'range':
                continue
            key = row['library']+'/'+row['section']+'/'+row['device']
            counts = coverage.setdefault(key, dict(accepted=0, refused=0, error=0))
            counts[row['observed']] += 1
        result['range_coverage'] = coverage
        result['geometry_accepted'] = sum(r['category'] == 'geometry' and
                                          r['observed'] == 'accepted' for r in rows)
        result['geometry_partial_refused'] = sum(r['category'] == 'geometry_partial' and
                                                r['observed'] == 'refused' and r['refusal_bound']
                                                for r in rows)
        result['notation_samples'] = sum(r['category'] == 'notation' for r in rows)
        result['passive_dimension_divisions'] = sum(r['category'] == 'passive_division' for r in rows)
        result['passive_dimension_products'] = sum(r['category'] == 'passive_product' for r in rows)
        result['range_allowance_samples'] = sum(r['category'] in (
            'range_allowance', 'passive_range_binding') for r in rows)
        bound = [r for r in rows if r['required_refusal'] and r['category'] not in (
            'guard_deletion', 'numerical_control', 'count_control')]
        binding_coverage = {}
        for row in bound:
            key = '/'.join((row['library'], row['section'], row['device'], row['required_refusal']))
            counts = binding_coverage.setdefault(key, dict(samples=0, matched=0))
            counts['samples'] += 1
            counts['matched'] += int(row['refusal_bound'])
        result['guard_binding'] = dict(samples=len(bound), by_guard=binding_coverage,
            matched=sum(r['refusal_bound'] for r in bound),
            missing=[r['name'] for r in bound if not r['refusal_bound']])
        (runner.scratch/'observations.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
        (runner.scratch/'load-observations.jsonl').write_text(
            ''.join(json.dumps(r)+'\n' for r in runner.load_rows))
    result['elapsed_seconds'] = round(time.monotonic()-started, 3)
    code = outcome(result)
    result['exit_code'] = code
    try:
        (BUILD/'libraries.json').write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
    except OSError as exc:
        print('ERROR: could not write library result: '+str(exc), file=sys.stderr)
        return 2
    if args.out:
        from checks.common import write_json
        counts = {key: result[key] for key in ('cases_planned','cases_ran',
                  'instances_tried','accepted','refused','unclassified',
                  'notation_samples','range_allowance_samples',
                  'geometry_accepted','geometry_partial_refused') if key in result}
        counts['detected_controls'] = sum(result.get('negative_controls',{}).values())
        write_json(args.out, dict(name='models/libraries', status={0:'pass', 1:'fail', 2:'could not run'}[code],
            counts=counts, tool_versions=result.get('tool_versions',{}), wall_seconds=result['elapsed_seconds'],
            limits=[result['documented_limits']['monte_carlo_multiplier']] if 'documented_limits' in result else [],
            **({'error':' '.join(result.get('error', 'Library checks failed').split())+
                       '; see build/models/libraries.json'} if code else {})))
    print(result['verdict']+f": {result['cases_ran']}/{result['cases_planned']} cases ran; "+
          'build/models/libraries.json')
    if 'error' in result:
        print(result['error'])
    return code


if __name__ == '__main__':
    raise SystemExit(main())
