#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run local native checks and generate the single user-facing result table.

Each active check reserves a share of the common process budget.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, suppress
from functools import partial
import argparse
import ctypes
from hashlib import sha256
import json
import math
import os
import select
import shutil
import signal
import subprocess
import time
import tempfile
from generators.klayout import release
from checks.common import ROOT, BUILD, ELASTIC_SLOTS_ENV, write_json, job_budget, error_summary
from checks.status_inputs import input_digests

TOOL_LOCK = ROOT/'env/tools.lock.json'
RESULTS_SCHEMA_VERSION = 2

CHECKS = {
    'digital/counter': 'Counter: RTL to routed GDS, DRC, LVS and timing',
    'digital/librelane': 'LibreLane digital examples: tapped placement, routing, timing, DRC and LVS',
    'digital/fracn': 'Fractional-N controller: RTL to routed GDS, DRC, LVS and timing',
    'digital/divider': 'Divider: RTL to routed GDS, DRC, LVS and timing',
    'digital/ramp': 'Ramp controller: RTL to routed GDS, DRC, LVS and timing',
    'mixed': 'Four-bit converter with analog and logic pads, transistor simulation and whole-die DRC and LVS',
    'digital/platform': 'OpenROAD platform: tapped placement, power, routing, DRC and nominal RC',
    'fill': 'Metal fill: persisted geometry, density, isolation and controls',
    'digital/tools': 'Digital tools: synthesis, timing and LEF/netlist reading',
    'liberty': 'Liberty: file identities, independent samples and corner ordering',
    'cells': 'Standard cells: GDS, LEF, CDL, DRC and LVS',
    'io': 'IO pads and ring: GDS, LEF, CDL, DRC, LVS and clamp diodes',
    'io/openroad': 'OpenROAD placement of IO pads, corners and fillers with rail abutment',
    'top': 'Mixed-signal top assembly, whole-chip DRC and LVS',
    'techlef': 'Technology LEF: exact data and KLayout reading',
    'full-tests': 'Complete pure Python assertions, grids and seeded sweeps',
    'drc': 'Design rules, marker locations and metal density',
    'pcells': 'Device layout samples, parameter refusals and connectivity',
    'lvs': 'Extracted devices, connections and deliberate circuit faults',
    'pcells/passive': 'Passive layouts across corners, grid points and seeded samples',
    'pcells/technology': 'Application loading of technology, layer mapping and PCell library',
    'models/libraries': 'Model library interfaces, parameter limits and electrical controls',
    'models/hvt/nominal': 'High-threshold transistor models: typical behavior, geometry and parameter limits',
    'models': 'Reproduction of shipped transistor target measurements',
    'models/thkox/installed': 'Installed thick-oxide transistors: signed DC curves, geometry and limits',
    'models/thkox': 'Nominal thick-oxide thresholds and drive currents at two lengths',
    'models/varactor': 'MOS varactor: charge, capacitance, corners, temperature and layout',
    'models/noise': 'Core transistor noise: flicker, white floor, gate-referred spectra and corners',
    'models/junction': 'Transistor junction capacitance versus drawn diffusion geometry',
    'models/grid': 'Transistor convergence and physical sanity over geometry, corners and temperature',
    'examples': 'Analog inverter, current mirror and five-transistor OTA',
    'examples/hvt_inverter': 'Matched standard- and high-threshold inverters: DRC, LVS, leakage and delay',
    'sram/tile': 'Tapped SRAM tile and mirrored seams: DRC, LVS and junction geometry',
    'sram/functional': 'SRAM Verilog: port agreement, explicit synthesis instance and routed core replay',
    'sram/bit': 'Six-transistor SRAM bit: write, read, hold and margins',
    'sram/abstract': 'Routed SRAM abstract: GDS, LEF and CDL agreement and OpenROAD access',
    'sram/core': 'Routed SRAM core: DRC, LVS, junctions, route loads and synchronous accesses',
    'sram/array': 'SRAM array: eight physical sites, addressed wordlines and both data paths',
    'sram/column': 'Loaded SRAM column: near and far reads, writes and unselected row retention',
    'sram/timing/samples': 'Measured SRAM timing coverage, readback and constraint bounds',
    'sram/pilot': 'Routed SRAM timing pilot: read delays, write timing limits and OpenSTA paths',
    'sram/timing': 'Installed SRAM timing: explicit-instance paths, clock limits and electrical replay',
    'sram/assembled': 'Assembled SRAM example: controller operation and signal connections',
    'guide': ('User guide: installation, nMOS sweep, OTA post-layout simulation, counter, '
              'custom digital design, pad ring, converter and custom analog layout'),
    'schematic': 'Schematic device lines, mixed-threshold selection and characterization benches',
    'pex': 'Parasitic extraction coupons and analog SPICE netlists',
    'pex/complete': 'Complete parallel wire sections, reference cases and refusal controls',
    'pex/field': 'Electrostatic field solver: exact geometries and published capacitance formulas',
    'pex/io': 'Routed thick-oxide IO: ordered devices, wire corners and a settled operating point',
    'pex/layout_ports': 'Saved analog layout: labelled nets and exact MOS terminal locations',
    'pex/layout_rc': 'Saved analog layout: wire corner R and C, open-via refusal and guide replay',
    'pex/post_sim': 'Inverter before and after wire extraction: settled output and delay at three wire corners',
}

# The installed thick-oxide check took 394.1 s with one process under 1.3.
THKOX_INSTALLED_SECONDS = 440

# Start-order estimates. The five longest checks use the published wall
# times. The complete-wire entry uses its standalone comparison at two
# processes with a fresh section store.
TYPICAL_SECONDS = {
    'full-tests': 2061.797,
    'pcells': 971.507,
    'lvs': 987.189,
    'liberty': 1502.854,
    'digital/fracn': 360.1,
    'models/libraries': 314.558,
    'pex': 268.794,
    'mixed': 300.78,
    'fill': 188.559,
    'drc': 178.891,
    'pex/complete': 376.216,
    'models/grid': 168.762,
    'pcells/passive': 164.497,
    'cells': 146.387,
    'models': 104.748,
    'models/thkox': 6.987,
    'models/thkox/installed': THKOX_INSTALLED_SECONDS,
    'pex/field': 104.587,
    'pex/io': 61.648,
    'pex/layout_ports': 62.003,
    'pex/layout_rc': 281.364,
    'pex/post_sim': 13.788,
    'digital/divider': 100.896,
    'models/junction': 74.578,
    'models/hvt/nominal': 12.5,
    'models/noise': 25.0,
    'guide': 120.9,
    'digital/platform': 50.182,
    'io': 43.317,
    'io/openroad': 0.988,
    'top': 30.0,
    'examples': 42.236,
    'examples/hvt_inverter': 26.8,
    'sram/bit': 2.0,
    'sram/column': 10.0,
    'sram/core': 180.0,
    'sram/array': 20.0,
    'sram/tile': 30.0,
    'sram/functional': 1.0,
    'sram/abstract': 5.0,
    'sram/pilot': 232.218,
    'sram/timing/samples': 0.274,
    'sram/timing': 2919.395,
    'sram/assembled': 0.149,
    'digital/counter': 26.620,
    'digital/librelane': 400.0,
    'digital/ramp': 25.329,
    'models/varactor': 23.052,
    'schematic': 12.078,
    'pcells/technology': 2.821,
    'digital/tools': 1.240,
    'techlef': 0.172,
}

CHECKS['models/inductor'], TYPICAL_SECONDS['models/inductor'] = (
    'Spiral inductor: layout resistance comparison, partial inductance and schematic pins', 40.734)

CHECKS['examples/tank'], TYPICAL_SECONDS['examples/tank'] = (
    'Passive LC tank: impedance peak, ring-down, DRC and flat LVS', 28.744)

CHECKS['examples/conditions'], TYPICAL_SECONDS['examples/conditions'] = (
    'Core circuit: measured transistor corner, temperature and typical poly resistance', 2.0)

CHECKS['examples/ldo/views'], TYPICAL_SECONDS['examples/ldo/views'] = (
    'Core low-dropout regulator: schematic regulation, routed mask, DRC and LVS', 20.222)

CHECKS['examples/ldo/conditions'], TYPICAL_SECONDS['examples/ldo/conditions'] = (
    'Core low-dropout regulator: schematic regulation with measured corners and temperatures', 1.0)

CHECKS['examples/ldo/post_layout'], TYPICAL_SECONDS['examples/ldo/post_layout'] = (
    'Core low-dropout regulator: wire extraction and schematic-to-layout performance', 126.008)

CHECKS['lvs/io_routed'], TYPICAL_SECONDS['lvs/io_routed'] = (
    'Routed thick-oxide LVS compares ordered terminals and drawn units', 151.397)

CHECKS['kit/inventory'] = 'Installed files, rules, layers and devices for the kit version'
TYPICAL_SECONDS['kit/inventory'] = 1.0

# Allow for shared-host contention using loaded release runs and standalone
# measurements. These allowances are only used by the hang guard.
SECTION_SECONDS = {
    'sram/timing': 12000, 'full-tests': 4400, 'liberty': 5600,
    'pcells': 3800, 'lvs': 3900, 'digital/librelane': 2000,
    'digital/fracn': 1450, 'mixed': 5000, 'sram/pilot': 5000,
    'drc': 1600, 'sram/core': 1800, 'models/libraries': 2800,
    'guide': 1200, 'cells': 850, 'fill': 700,
    'pcells/passive': 575, 'examples': 730, 'io': 600,
    'pex': 117, 'pex/complete': 1882, 'pex/field': 200, 'models/grid': 850,
    'pex/io': 850, 'pex/layout_ports': 850, 'pex/layout_rc': 1600, 'pex/post_sim': 425,
    'examples/conditions': 60, 'examples/ldo/views': 240, 'examples/ldo/conditions': 60,
    'examples/ldo/post_layout': 1000, 'lvs/io_routed': 1000,
    'digital/divider': 300, 'digital/platform': 240, 'top': 475,
    'models/inductor': 330, 'models': 475, 'models/junction': 150,
    'sram/tile': 130, 'digital/ramp': 70, 'examples/hvt_inverter': 28.0,
    'digital/counter': 70, 'models/noise': 325, 'schematic': 180,
    'models/varactor': 70, 'examples/tank': 70, 'kit/inventory': 22.0,
    'sram/abstract': 60, 'models/thkox/installed': THKOX_INSTALLED_SECONDS,
    'sram/array': 40, 'models/hvt/nominal': 60, 'sram/column': 20,
    'models/thkox': 250, 'pcells/technology': 20, 'digital/tools': 10,
    'sram/bit': 10, 'sram/functional': 10, 'io/openroad': 10,
    'sram/timing/samples': 10, 'techlef': 0.126, 'sram/assembled': 10,
}

# Initial limits below 12 slots, at 12–15 slots, and at 16 or more slots.
# Smaller reservations let the longest checks overlap with layout and other work.
CHECK_PROCESS_LIMITS = {
    'sram/timing': (3, 4, 5), 'full-tests': (2, 4, 6), 'liberty': (1, 2, 3),
    'pex/complete': (2, 6, 6), 'pex': (2, 6, 6), 'pex/field': (2, 6, 6),
    'models/thkox/installed': (2, 4, 4),
}
TWO_PROCESS_CHECKS = {
    'pcells', 'lvs', 'models/libraries', 'models/grid', 'digital/counter',
    'digital/divider', 'digital/fracn', 'digital/librelane', 'digital/platform',
    'digital/ramp', 'cells', 'drc', 'guide', 'io', 'pcells/passive',
}
ALL_CHECKS = CHECKS.copy()
SCRIPTS = {name: ('tests/run_tests.py' if name=='full-tests' else
           'checks/models/libraries.py' if name=='models/libraries' else
           'checks/models/thkox/installed.py' if name=='models/thkox/installed' else
           'checks/models/hvt/nominal.py' if name=='models/hvt/nominal' else
           'checks/pex/field.py' if name=='pex/field' else
           'checks/'+name+'/check.py') for name in CHECKS}
SCRIPTS['sram/timing/samples'] = 'checks/sram/timing/samples.py'
for name, path in list(SCRIPTS.items()):
    if not release.includes(path):
        del CHECKS[name], TYPICAL_SECONDS[name], SCRIPTS[name]

# These executable helpers run as part of the named aggregate check.
CHILD_SCRIPTS = {'checks/models/tt_targets.py': 'models',
                 'checks/pcells/application.py': 'pcells/technology'}
# These checks are invoked separately and do not publish kit status rows.
STANDALONE_SCRIPTS = {
    'checks/digital/routed_power/check.py',
    'checks/digital/routed_rc/check.py',
    'checks/digital/routed_spef/check.py',
    'checks/digital/sram_ctrl/functional.py',
    'checks/digital/sram_ctrl/physical.py',
    'checks/digital/sram_ctrl/routed_power.py',
    'checks/digital/sram_ctrl/routed_spef.py',
    'checks/digital/sram_ctrl/score.py',
    'checks/io/banked_verilog.py',
    'checks/io/dual_domain_switching.py',
    'checks/io/liberty_v16_check.py',
    'checks/io/openroad/banked_active_ring.py',
    'checks/io/pvt_matrix_contract.py',
    'checks/io/routed_prototype.py',
    'checks/io/v16_pex_closure.py',
    'checks/liberty/power/check.py',
    'checks/liberty/power/clkbuf.py',
    'checks/liberty/power/production.py',
    'checks/mixed/comparator_compact_pex_check.py',
    'checks/mixed/comparator_package.py',
    'checks/mixed/comparator_pex_check.py',
    'checks/mixed/comparator_route.py',
    'checks/mixed/dual_domain_conversion_check.py',
    'checks/mixed/dual_domain_die_lvs.py',
    'checks/sram/pilot/family.py',
    'checks/sram/power/coupon.py',
    'checks/top/banked_ring_check.py',
    'checks/top/v20_floorplan_check.py',
    'checks/top/v20_power_ir_check.py',
    'checks/top/v20_preflight.py',
    'checks/top/v20_single_die_physical.py',
}


def unregistered(root=ROOT):
    import ast
    found = set()
    for path in (root/'checks').rglob('*.py'):
        tree = ast.parse(path.read_text())
        is_entry = path.name=='check.py' or any(
            isinstance(n, ast.If) and '__name__' in ast.unparse(n.test)
            and '__main__' in ast.unparse(n.test) for n in tree.body)
        if is_entry and path.name!='run_all.py': found.add(path.relative_to(root).as_posix())
    found.update(path for path in CHILD_SCRIPTS if (root/path).is_file())
    registered = {path for name, path in SCRIPTS.items() if name in CHECKS}
    registered.update(path for path, owner in CHILD_SCRIPTS.items() if owner in CHECKS)
    registered.update(STANDALONE_SCRIPTS)
    return sorted(path for path in found-registered if release.includes(path))


def missing_children(root=ROOT):
    return sorted(path for path in CHILD_SCRIPTS if not (root/path).is_file())


def check_order():
    return sorted(CHECKS, key=lambda name: (-TYPICAL_SECONDS.get(name, math.inf), name))



def exit_code(rows):
    return 0 if all(r['status']=='pass' for r in rows) else 1


def validate_result(row, name, code):
    statuses = {0: ('pass',), 1: ('fail',), 2: ('fail', 'could not run')}
    if (code not in statuses or not isinstance(row,dict) or row.get('name')!=name
            or row.get('status') not in statuses[code]
            or not isinstance(row.get('counts'),dict) or not isinstance(row.get('tool_versions'),dict)
            or type(row.get('wall_seconds')) not in (int,float)
            or not math.isfinite(row['wall_seconds']) or row['wall_seconds']<0
            or ('error' in row and not isinstance(row['error'], str))):
        raise ValueError('Invalid result or exit code')
    return dict(row, status='could not run') if code==2 else row


def summary(row):
    reason = error_summary(row.get('error', ''))
    return row['name']+': '+row['status']+(': '+reason if reason else '')


def division(budget):
    """Limit the number of checks that can run at once."""
    return min(12, budget)


def check_share(name, budget):
    default = 2 if name in TWO_PROCESS_CHECKS else 1
    small, medium, large = CHECK_PROCESS_LIMITS.get(name, (default, default, default))
    if budget >= 16:
        limit = large
    elif budget >= 12:
        limit = medium
    else:
        limit = small
    return min(limit, max(1, budget // 2))


def section_timeout(name, jobs):
    # Keep the loaded allowance at higher allocations and double the time
    # basis for one process. Give an unmeasured section the longest known basis.
    measured = (max(SECTION_SECONDS.get(name, 0), TYPICAL_SECONDS.get(name, 0))
                or max(*SECTION_SECONDS.values(), *TYPICAL_SECONDS.values()))
    seconds = measured * max(1, 2 / jobs)
    # The guide basis leaves room beyond its phase and handoff limits so the
    # guide can report its own hang. The guide retains its higher startup floor.
    minimum = 1350 if name == 'guide' else 300
    return max(minimum, 5 * math.ceil(3 * seconds / 5))


def enable_child_reaping():
    # The publisher also has a subreaper that owns the checkout lock. The
    # runner adopts children orphaned by its watchdog so it can reap them here.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # Linux PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'Cannot adopt orphaned check processes')


def process_children(pid):
    children = set()
    for task in Path(f'/proc/{pid}/task').glob('*/children'):
        with suppress(FileNotFoundError, ProcessLookupError):
            children.update(map(int, task.read_text().split()))
    return children


def stop_process_trees(roots, *, reap_roots=False):
    """Stop launched processes and their descendants, including new sessions."""
    with ExitStack() as opened:
        tree = {}
        pending = list(roots)
        deadline = time.monotonic() + 10
        while pending and time.monotonic() < deadline:
            pid = pending.pop()
            if pid in tree:
                continue
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            opened.callback(os.close, fd)
            tree[pid] = fd
            # Freeze parents before collecting their children so they cannot
            # keep spawning work during cleanup.
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(fd, signal.SIGSTOP)
            pending.extend(process_children(pid))

        poll = select.poll()
        waiting = {fd: pid for pid, fd in tree.items()}
        for fd in waiting:
            poll.register(fd, select.POLLIN)
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(fd, signal.SIGKILL)

        while waiting:
            for fd, _ in poll.poll(math.ceil(1000 * max(0, deadline - time.monotonic()))):
                poll.unregister(fd)
                del waiting[fd]
            if waiting and time.monotonic() >= deadline:
                raise TimeoutError(f'Could not reap stopped processes {sorted(waiting.values())}')
        for pid, fd in tree.items():
            # Reap after reparenting. Popen or the executor owns the roots.
            if reap_roots or pid not in roots:
                with suppress(ChildProcessError):
                    os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG)


def stop_adopted_children(exclude=()):
    stop_process_trees(process_children(os.getpid()).difference(exclude), reap_roots=True)


class CheckHang(TimeoutError):
    def __init__(self, message, seconds):
        super().__init__(message)
        self.seconds = seconds


def watch_check(timeout, report, argv):
    """Supervise a single check in its own adoption scope."""
    enable_child_reaping()
    started = time.monotonic()
    process = subprocess.Popen(argv)
    report.write(f'{process.pid}\n')
    report.flush()
    try:
        process.wait(timeout=max(0, timeout - (time.monotonic() - started)))
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            cleanup_error = ''
            try:
                stop_process_trees({process.pid})
                process.wait(timeout=5)
                # Children orphaned before the timeout were adopted here.
                stop_adopted_children()
            except (OSError, subprocess.TimeoutExpired) as exc:
                cleanup_error = str(exc)
            json.dump({'hang': round(time.monotonic() - started, 3),
                       'cleanup_error': cleanup_error}, report)
            return
    # Any surviving children belong to the watchdog after the check exits.
    # Reap them before reporting completion, regardless of the exit status.
    deadline = time.monotonic() + 10
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError('Could not reap check descendants')
        if not pid:
            stop_adopted_children()
    json.dump({'returncode': process.returncode}, report)


CHECK_WATCHDOG = """
import sys
sys.path.insert(0, sys.argv[1])
from checks.run_all import watch_check
with open(int(sys.argv[2]), 'w') as report:
    watch_check(float(sys.argv[3]), report, sys.argv[4:])
"""


def launch_check(argv, *, name, env, log, timeout):
    # Files let us keep partial output and wait for the check itself even if
    # an outliving descendant inherited its output descriptors.
    log.parent.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryFile(dir=log.parent) as stdout,
          tempfile.TemporaryFile(dir=log.parent) as stderr,
          tempfile.TemporaryFile(dir=log.parent) as report):
        fd = report.fileno()
        command = [sys.executable, '-c', CHECK_WATCHDOG, str(Path(__file__).resolve().parents[1]),
                   str(fd), str(timeout), *argv]
        started = time.monotonic()
        diagnostic = ''
        try:
            result = subprocess.run(command, stdout=stdout, stderr=stderr, env=env,
                                    timeout=timeout + 30, pass_fds=(fd,))
            report.seek(0)
            launched = report.readline()
            if not launched:
                return result.returncode
            try:
                receipt = json.loads(report.read())
                if not isinstance(receipt, dict):
                    raise ValueError('Expected a watchdog receipt object')
                if receipt.keys() == {'returncode'} and type(receipt['returncode']) is int:
                    return receipt['returncode']
                hang, cleanup_error = receipt.get('hang'), receipt.get('cleanup_error')
                if (receipt.keys() != {'hang', 'cleanup_error'} or type(cleanup_error) is not str
                        or type(hang) not in (int, float) or not 0 <= hang < math.inf):
                    raise ValueError('Invalid watchdog receipt fields')
            except (OSError, ValueError, RecursionError) as exc:
                diagnostic = f'{name} watchdog exited without confirming check cleanup'
                raise RuntimeError(diagnostic) from exc
            diagnostic = f'{name} hung after {timeout:g} seconds'
            if cleanup_error:
                diagnostic += f'; {cleanup_error}'
            raise CheckHang(diagnostic, hang)
        except subprocess.TimeoutExpired:
            diagnostic = f'{name} watchdog hung during launch or cleanup'
            report.seek(0)
            launched = report.readline().strip()
            if launched.isdigit() and int(launched) in process_children(os.getpid()):
                try:
                    stop_process_trees({int(launched)}, reap_roots=True)
                except OSError as exc:
                    diagnostic += f'; {exc}'
            raise CheckHang(diagnostic, round(time.monotonic() - started, 3)) from None
        finally:
            stdout.seek(0)
            stderr.seek(0)
            with log.open('wb') as stream:
                shutil.copyfileobj(stdout, stream)
                stream.write(b'\n')
                shutil.copyfileobj(stderr, stream)
                if diagnostic:
                    stream.write(f'\n{diagnostic}\n'.encode())


def run_one(name, jobs=None, section_store=None, *, elastic_slots=None):
    if jobs is None: jobs = job_budget()
    path=BUILD/(name+'.json')
    script=ROOT/SCRIPTS[name]
    argv=[sys.executable,str(script),'--out',str(path)]
    if name=='full-tests':
        script=ROOT/'tests/run_tests.py'
        argv=[sys.executable,str(script),'--mode','full','--out',str(path)]
    try:
        path.unlink(missing_ok=True)
        if not script.is_file():
            raise OSError('Check script is missing')
        print('Running '+name,flush=True)
        env = {**os.environ, 'ZPDK45_JOBS':str(jobs)}
        env.pop('ZPDK45_PEX_SECTION_STORE', None)
        env.pop('ZPDK45_CHECK_SECTION_STORE', None)
        env.pop(ELASTIC_SLOTS_ENV, None)
        if name == 'sram/timing' and elastic_slots is not None:
            env[ELASTIC_SLOTS_ENV] = str(elastic_slots)
        if section_store is not None and name in ('pex', 'pex/field', 'guide'):
            env['ZPDK45_CHECK_SECTION_STORE'] = str(section_store)
        code = launch_check(argv, name=name, env=env, log=BUILD/(name+'.log'),
                            timeout=section_timeout(name, jobs))
        if code not in (0, 1, 2):
            raise ValueError('Unexpected check exit status '+str(code))
        try:
            row=validate_result(json.loads(path.read_text()),name,code)
        except (OSError, ValueError) as exc:
            raise ValueError('Missing or invalid result; see build/checks logs') from exc
        if row['status']=='could not run' and not row.get('error'):
            row['error']='Check exited with status 2; see build/checks logs'
    except CheckHang as exc:
        reason = str(exc)
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            reason += f'; could not remove the unfinished result: {error.strerror}'
        row = dict(name=name, status='could not run', counts={}, tool_versions={},
                   wall_seconds=exc.seconds, error=reason)
    except (OSError,ValueError) as exc:
        row=dict(name=name,status='could not run',counts={},error=' '.join(str(exc).split()))
    timing = f" ({row['wall_seconds']:.1f} seconds)" if 'wall_seconds' in row else ''
    print(summary(row)+timing,flush=True)
    return row


def display_counts(row):
    counts = dict(row.get('counts', {}))
    if row['name']=='pcells':
        drc=counts.get('completed_drc', {}); lvs=counts.get('completed_lvs', {})
        return {'sampled layouts': counts.get('samples',0),
                'DRC clean': drc.get('clean',0), 'detected DRC faults': drc.get('negative',0),
                'LVS matches': lvs.get('match',0), 'detected LVS faults': lvs.get('negative',0),
                'rejected parameters': counts.get('refusals',0),
                'density warnings': drc.get('density_warnings',0),
                'detected geometry transfer faults': drc.get('copy_negative_controls',0)}
    if row['name']=='lvs':
        completed=counts.get('completed',{})
        return {'matched circuits': completed.get('match',0),
                'detected circuit mismatches': completed.get('mismatch',0),
                'rejected device geometries': completed.get('recognition',0),
                **{k.replace('_',' '):v for k,v in counts.items() if k.endswith('_samples')},
                'command cases': completed.get('cli_cases',0)}
    labels={'positives':'positive layouts','negatives':'deliberate faults',
            'negative_controls':'detected deliberate faults','negative_layouts':'detected layout faults',
            'cli_cases':'command cases','layer_removal_controls':'detected omitted rule layers',
            'instances_tried':'simulated instances','unclassified':'unclassified simulator outcomes',
            'detected_controls':'detected deliberate fault groups','refused':'rejected instances'}
    return {labels.get(k,k).replace('_',' '):v for k,v in counts.items()}


def render(rows, seconds, budget):
    return render_page(rows, seconds, budget)


def render_legacy(rows, seconds, budget, budget_seconds):
    return render_page(rows, seconds, budget, legacy_budget=budget_seconds)


def render_page(rows, seconds, budget, *, legacy_budget=None):
    def duration(value):
        if legacy_budget is not None or seconds is None:
            return f'{value:.1f}'
        return f'{value}.0' if type(value) is int else str(value)

    digest = sha256(TOOL_LOCK.read_bytes()).hexdigest()
    lines=['<!--',
           # REUSE-IgnoreStart
           'SPDX-FileCopyrightText: 2026 The ZPDK45 contributors',
           'SPDX-License-Identifier: Apache-2.0',
           # REUSE-IgnoreEnd
           '-->', '', '# Check results','',
           'Predictive checks with the pinned tools. Generated by `make check`.','',
           f'Tool lock SHA-256 ([env/tools.lock.json](../env/tools.lock.json)) is `{digest}`.','',
           '| Covers | Result | Wall seconds | Key numbers |','| --- | --- | --- | --- |']
    for row in rows:
        status = row['status']
        counts = {} if status == 'not run' and not row['counts'] else display_counts(row)
        if status == 'pass' and any(key.startswith('known') and type(value) in (int, float) and value != 0
                                    for key, value in counts.items()):
            status = 'pass (known failures listed)'
        values=[]
        for key,value in counts.items():
            if isinstance(value,dict):value=', '.join(f'{k}: {v}' for k,v in value.items())
            values.append(key.replace('_',' ')+': '+str(value))
        if row.get('error'):
            reason = error_summary(row['error'])
            if len([line for line in row['error'].splitlines() if line.strip()])>1:
                reason += '; see build/checks/'+row['name']+'.log'
            values.append(reason.replace('|', '\\|'))
        label = CHECKS.get(row['name'], row['name'])
        wall_seconds = duration(row['wall_seconds']) if 'wall_seconds' in row else '—'
        lines.append(f"| {label} | {status} | {wall_seconds} | {'; '.join(values)} |")
    if seconds is not None:
        lines += ['', f'- Total wall time: {duration(seconds)} seconds; process budget: {budget}.']
        if legacy_budget is not None:
            lines.append(f'- Run time budget ({legacy_budget} seconds): '
                         + ('within budget.' if seconds <= legacy_budget else 'over budget.'))
        lines.append('')
    for row in rows:
        if row.get('tool_versions'):
            versions = ', '.join(k+' '+str(v).splitlines()[0] for k,v in row['tool_versions'].items())
            lines.append('- '+CHECKS.get(row['name'], row['name'])+': '+versions+'.')
        lines.extend('- '+limit for limit in row.get('limits',[]))
    return '\n'.join(lines)+'\n'


def run_core_with_export(name, jobs, section_store):
    from checks.sram.functional.check import CORE_RECEIPT, record_core_export

    receipt = BUILD/'sram/functional'/CORE_RECEIPT
    receipt.unlink(missing_ok=True)
    started_ns = time.time_ns()
    core = run_one(name, jobs, section_store)
    if core['status'] == 'pass':
        try:
            record_core_export(BUILD/'sram/core', BUILD/'sram/core.json', receipt, started_ns)
        except (OSError, ValueError) as exc:
            print(f'SRAM core export receipt: {exc}', flush=True)
    return core


def _write_slot_grant(path, granted, capacity):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(dict(granted=granted, max=capacity), stream)
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def run_checks(budget, per_check=None):
    """Run checks within one budget, with optional uniform shares for direct callers."""
    if per_check is None:
        concurrent = division(budget)
        capacity = budget
    else:
        # Direct callers can supply a thread count and a uniform process share.
        concurrent = budget
        capacity = concurrent * per_check
    available = capacity
    names = check_order()
    pending = {name: check_share(name, budget) if per_check is None else per_check for name in names}
    paired = {'sram/core', 'sram/functional'} <= CHECKS.keys()
    with tempfile.TemporaryDirectory(prefix='pex-sections-', dir=BUILD) as store:
        with ThreadPoolExecutor(max_workers=concurrent) as pool:
            futures = {}
            active = {}
            grant = Path(store)/'sram-timing-slots.json' if per_check is None and 'sram/timing' in pending else None

            def replay_after_core(producer, name, jobs, section_store):
                if producer is None:
                    return dict(name=name, status='could not run', counts={},
                                error='SRAM replay requires sram/core to be submitted first')
                producer.result()
                return run_one(name, jobs, section_store)

            while pending or active:
                for name, share in tuple(pending.items()):
                    if len(active) == concurrent:
                        break
                    if share > available:
                        continue
                    check = run_one
                    if paired and name == 'sram/core':
                        check = run_core_with_export
                    elif name == 'sram/functional':
                        if ('sram/core' in pending
                                and names.index('sram/core') < names.index(name)):
                            continue
                        check = partial(replay_after_core, futures.get('sram/core'))
                    if name == 'sram/timing' and grant is not None:
                        _write_slot_grant(grant, share, capacity)
                        check = partial(check, elastic_slots=grant)
                    future = futures[name] = pool.submit(check, name, share, store)
                    active[future] = share
                    available -= share
                    del pending[name]
                timing = futures.get('sram/timing')
                if grant is not None and timing in active:
                    # Keep enough slots in reserve for every pending check,
                    # including checks blocked on the core export or pool size.
                    surplus = available - sum(pending.values())
                    delta = min(surplus, capacity - active[timing])
                    if delta > 0:
                        available -= delta
                        active[timing] += delta
                        _write_slot_grant(grant, active[timing], capacity)
                if not active:
                    raise RuntimeError(f'No pending check fits in the {capacity}-slot budget: {pending}')
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()  # A watchdog failure must abort before any slot is reused.
                available += sum(active.pop(future) for future in done)
            assert available == capacity, 'Check scheduler did not return all reserved slots'
            return [futures[name].result() for name in names]


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.parse_args(argv)
    budget = job_budget()
    enable_child_reaping()
    BUILD.mkdir(parents=True,exist_ok=True)
    scratch=BUILD/'tmp';scratch.mkdir(exist_ok=True)
    os.environ['TMPDIR']=str(scratch)
    start=time.monotonic()
    inputs = input_digests(ROOT, CHECKS)
    rows = run_checks(budget)
    rows += [dict(name=p, status='not run', counts={}, error='Check script is unregistered') for p in unregistered()]
    rows += [dict(name=p, status='not run', counts={}, error='Registered child script is missing')
             for p in missing_children()]
    seconds = round(time.monotonic() - start, 3)
    table = render(rows,seconds,budget).encode()
    (BUILD/'status.md').write_bytes(table)
    code = exit_code(rows)
    write_json(BUILD/'results.json',dict(schema_version=RESULTS_SCHEMA_VERSION, results=rows,
               wall_seconds=seconds, process_budget=budget, exit_code=code,
               input_digests=inputs, status_sha256=sha256(table).hexdigest()))
    print('\n'.join(summary(r) for r in rows))
    print(f'Wall time: {seconds:.1f} seconds')
    return code


if __name__=='__main__':raise SystemExit(run())
