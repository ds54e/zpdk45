# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run diagnostic SRAM write constraints on interior rows."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from itertools import product
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile, mkdtemp

sys.dont_write_bytecode = True

from env.python_requirement import require_python

require_python()

from checks.common import job_budget
from generators.klayout.manifest import executable
from generators.sram.contract import resolve_member
from generators.sram.timing import sweep


def constraint_cases(contract, rows, corner, slew_ps):
    return tuple(
        sweep.Case(kind, corner, row, history=0, pin='DIN[0]', mode='write',
                   direction=edge, clock_ps=slew_ps, data_ps=slew_ps,
                   load_ff=sweep.max_load_ff(contract))
        for row, kind, edge in product(rows, ('setup', 'hold'), ('rise', 'fall'))
    )


def plan_spot_cases(contract, rows, corner, slew_ps):
    """Plan one setup and hold bracket per data edge on each selected row."""
    if contract.data['version'] == 1 or contract.data['master'] not in ('ZPDK45_SRAM_8X2', 'ZPDK45_SRAM_8X4'):
        raise ValueError('Interior spots require ZPDK45_SRAM_8X2 or ZPDK45_SRAM_8X4')
    rows = tuple(rows)
    if (not rows or any(type(row) is not int or not 0 < row < contract.data['words'] - 1 for row in rows)
            or len(rows) != len(set(rows))):
        raise ValueError('Choose distinct interior SRAM rows')
    if corner not in sweep.CORNERS_ORDER:
        raise ValueError(f'Unknown SRAM corner {corner!r}')
    if slew_ps not in sweep.GRID.slews_ps:
        raise ValueError(f'Slew {slew_ps} ps is outside the SRAM characterization grid')
    return constraint_cases(contract, rows, corner, slew_ps)


def write_report(path, report):
    data = sweep.canonical(report) + b'\n'
    with NamedTemporaryFile(dir=path.parent, prefix=f'{path.name}.tmp.{os.getpid()}.',
                            delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(data)
            temp.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def compare_brackets(interior, endpoints):
    """Compare same-kind, same-edge passing bounds in signed picoseconds."""
    max_end = {}
    for result in endpoints:
        case = result['case']
        key = case['kind'], case['direction']
        passing = result['pass_ps']
        max_end[key] = max(passing, max_end.get(key, passing))
    comparisons = []
    for result in interior:
        case = result['case']
        passing = result['pass_ps']
        baseline = max_end[case['kind'], case['direction']]
        comparisons.append(dict(case=case, interior_ps=passing, max_end_ps=baseline,
                                excess_ps=passing - baseline))
    return comparisons, max(row['excess_ps'] for row in comparisons)


def run_spot(out, contract, core, qualification, interior, endpoints, plan):
    path = out/'spot-result.json'
    write_report(path, dict(plan, status='incomplete'))
    parallel_cases = job_budget()
    work = Path(mkdtemp(prefix='spot-run-', dir=out))
    qualified = sweep.read_json(qualification)
    inputs = sweep.handoff(core, qualified, contract, work)
    binary = sweep.digest(Path(executable('ngspice')).read_bytes())

    def run(case):
        # Each case owns its probe evidence and uses the sweep's
        # single-threaded ngspice launcher.
        directory = work / f'r{case.row}-{case.kind}-{case.direction}'
        directory.mkdir()
        result = sweep.run_case(sweep.Store(directory, contract, inputs, binary=binary), case)
        if not 0 < result['pass_ps'] - result['fail_ps'] <= 1.0:
            raise ValueError(f'Invalid constraint bracket for {case.label}')
        return result

    report = dict(plan, work=work.name, ngspice_binary_sha256=binary)
    brackets = []
    with ThreadPoolExecutor(max_workers=parallel_cases) as pool:
        pending = [(case, pool.submit(run, case)) for case in interior + endpoints]
        for case, future in pending:
            try:
                brackets.append(future.result())
            except sweep.CaseRefusal as error:
                write_report(path, dict(report, status='fail', **sweep.case_refusal(case, error)))
                raise
            except ValueError as error:
                write_report(path, dict(report, status='fail', case=asdict(case), error=str(error)))
                raise
    report.update(status='pass', brackets=brackets)
    if endpoints:
        comparisons, maximum = compare_brackets(brackets[:len(interior)], brackets[len(interior):])
        report.update(comparisons=comparisons, max_interior_excess_ps=maximum)
    write_report(path, report)


def disjoint_input(out, option, path):
    resolved = path.resolve()
    error = f'--out must be disjoint from {option}'
    if out.is_relative_to(resolved) or resolved.is_relative_to(out):
        raise ValueError(error)

    pending = [path.absolute()]
    checked = set()
    while pending:
        alias = pending.pop()
        if alias in checked or alias == alias.parent:
            continue
        checked.add(alias)
        pending.append(alias.parent)
        # Check the directory entry before following its symlink, then inspect the target path too.
        entry = alias.parent.resolve()/alias.name
        if entry.is_relative_to(out):
            raise ValueError(error)
        if entry.is_symlink():
            pending.append(entry.parent/entry.readlink())
    return resolved


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--master', required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--core', type=Path, help='Directory from the routed-core check')
    parser.add_argument('--qualification', type=Path, help='Passing routed-core result JSON')
    parser.add_argument('--rows', default='2,5', help='Comma-separated interior rows')
    parser.add_argument('--corner', default='ss')
    parser.add_argument('--slew-ps', type=int, default=160)
    parser.add_argument('--compare-endpoints', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    contract = resolve_member(args.master)
    rows = tuple(int(row) for row in args.rows.split(','))
    interior = plan_spot_cases(contract, rows, args.corner, args.slew_ps)
    out = args.out.resolve()
    if args.core is None:
        core, default_qualification = sweep.core_paths(contract)
    else:
        core, default_qualification = args.core, None
    core = disjoint_input(out, '--core', core)
    qualification = args.qualification or default_qualification or core.with_suffix('.json')
    qualification = disjoint_input(out, '--qualification', qualification)

    endpoints = ()
    if args.compare_endpoints:
        endpoints = constraint_cases(contract, sweep.end_rows(contract), args.corner, args.slew_ps)
    cases = interior + endpoints
    for case in cases:
        for offset in sweep.search_range(case):
            sweep.probe_plan(contract, case, offset)
    case_list = [asdict(case) for case in cases]
    plan = dict(master=args.master, contract_sha256=contract.sha256,
                cases=case_list, cases_sha256=sweep.digest(sweep.canonical(case_list)),
                interior_cases=len(interior), endpoint_cases=len(endpoints))
    out.mkdir(parents=True, exist_ok=True)
    if args.dry_run:
        write_report(out/'spot-plan.json', plan)
    else:
        run_spot(out, contract, core, qualification, interior, endpoints, plan)
    return 0
