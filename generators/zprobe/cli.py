# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""The zprobe command line of an installed kit: audits, circuit replays and receipt checks.

validate-receipt exits 0 for a valid receipt of any verdict, 2 for an invalid one and 3 for an
unreadable file or capability registry. An audit exits 0 PASS, 1 FAIL, 2 UNSUPPORTED or
3 INCONCLUSIVE; with --expect-verdict it exits 0 on that verdict and 1 on any other. Every
command exits 64 on bad usage and 70 on an internal error; audits also exit 4 on a refused
input or output path and 5 when a required tool is missing, wrong, too slow, crashes or does not
finish its measurement.
The replay commands run the replay.py of the bundle you name: use only bundles you trust.
"""
from env.python_requirement import require_python

require_python()

import argparse
import ast
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import traceback
from types import SimpleNamespace

from env.lock import load_lock
from generators.zprobe import match_audit, sta_audit
from generators.zprobe._runtime import default_capabilities_path, single_thread_env
from generators.zprobe.schema import VERDICTS, validate_receipt
from tools.strict_io import _open_directory, atomic_write_file, canonical_json, parse_strict_json, safe_path

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_UNSUPPORTED = 2
EXIT_INCONCLUSIVE = 3
EXIT_INVALID_INPUT = 4
EXIT_TOOL_ERROR = 5
EXIT_CLI_USAGE = 64
EXIT_INTERNAL = 70
VERDICT_EXITS = {'PASS': EXIT_PASS, 'FAIL': EXIT_FAIL, 'UNSUPPORTED': EXIT_UNSUPPORTED,
                 'INCONCLUSIVE': EXIT_INCONCLUSIVE}
# validate-receipt keeps the codes of the checkout's receipt command.
EXIT_RECEIPT_INVALID, EXIT_RECEIPT_UNREADABLE = 2, 3

ROOT = Path(__file__).resolve().parents[2]
TOOL_SECONDS = 30
OTA_SECONDS = 600
SAR_SECONDS = 1800
NGSPICE_VERSION = re.compile(r'\bngspice-44\.2(?![\w.-])')
OTA_LIBRARY = 'models/lib/v40/zpdk45_v40_corner.lib'
OTA_CASES = ('nominal', 'fault', 'repaired')
OTA_FILES = ('manifest.json', *(name + '.json' for name in OTA_CASES), 'replay.py')
OTA_ROLES = ('pair', 'load', 'tail')
SAR_FILES = ('fixture.py', 'replay.py')
SAR_MODELS = ('zpdk45_mc.lib', 'zpdk45_passive.lib')
# The running kit's own files that admit an input; no receipt may replace one, wherever --pdk points.
REFERENCE_FILES = (OTA_LIBRARY, *('models/lib/' + name for name in SAR_MODELS), 'devices/nfet_core.json',
                   'devices/pfet_core.json', 'tech/rules.json', 'tech/pvt.json', 'env/tools.lock.json')
SAR_STATES = ('nominal', 'injected', 'repaired')
# The coupon protocol, fixed here: no bundle or replay output may redefine it. The fault must be found.
OTA_PROTOCOL = dict(zip(OTA_CASES, ('PASS', 'FAIL', 'PASS')))
SAR_PROTOCOL = dict(zip(SAR_STATES, ('PASS', 'FAIL', 'PASS')))
OTA_METRICS = ('gain_db', 'gbw_hz', 'headroom_v', 'pm_deg')
# Bundle entries that are checked for links even when the bundle turns out to be another kind.
BUNDLE_ENTRIES = (*OTA_FILES, 'fixture.py', 'env', 'env/python_requirement.py')
SAR_HEADER = re.compile(r'\.subckt sar_cdac(?: \w+)+', re.ASCII)
SAR_CARD = re.compile(r'X\w+(?:(?: \w+){2} (?:cap_mom|res_poly)|(?: \w+){4} [np]fet_core_x)(?: \w+=[0-9]+n?)+', re.ASCII)
SAR_NODE = re.compile(r'\w+', re.ASCII)
# Each device's parameters as (required, optional), in lower case: ngspice ignores case.
SAR_PARAMETERS = {'cap_mom': ({'bottom', 'top', 'fingers', 'l'}, set()), 'res_poly': ({'w', 'l'}, set()),
                  **dict.fromkeys(('nfet_core_x', 'pfet_core_x'), ({'w', 'l'}, {'nf', 'm', 'as', 'ad', 'ps', 'pd'}))}


class _InputError(Exception):
    """A flag, path or file that is refused before it can be judged."""


class _ToolError(Exception):
    """A required tool is missing, wrong, too slow or crashed: there is no verdict."""


class _Foreign(Exception):
    """An input outside what this release can judge."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_CLI_USAGE, f'{self.prog}: error: {message}\n')


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f'{option_string} may be given only once')
        setattr(namespace, self.dest, values)


def _input_file(path):
    """A readable regular file reached without links or '..'."""
    if '..' in Path(path).parts:
        raise _InputError(f'Path must not contain "..": {path}')
    try:
        found = sta_audit.input_file(path)
        # An audit would report a file it cannot open as a verdict.
        with found.open('rb'):
            return found
    except (OSError, ValueError) as error:
        raise _InputError(str(error)) from error


def _directory(path, label):
    if '..' in Path(path).parts:
        raise _InputError(f'{label} must not contain "..": {path}')
    try:
        found = safe_path(path)
        if not found.is_dir():
            raise ValueError('not a directory')
    except (OSError, ValueError) as error:
        raise _InputError(f'Invalid {label} {path}: {error}') from error
    return found


def _target(out, inputs=(), roots=()):
    """Check --out before any work is done: it replaces no input and no unreadable file."""
    if out is None:
        return None
    try:
        references = (ROOT / name for name in REFERENCE_FILES)
        target = sta_audit.output_path(out, [*inputs, default_capabilities_path(), *references])
        if target.exists():
            with target.open('rb'):
                pass
            if any(root is not None and target.is_relative_to(root) for root in roots):
                raise ValueError('--out must not overwrite a file below --bundle or --pdk')
        return target
    except (OSError, ValueError) as error:
        raise _InputError(f'Invalid --out: {error}') from error


def _refuse_empty(args):
    values = (item for value in vars(args).values() for item in (value if type(value) is list else [value]))
    if any(type(value) is str and not value.strip() for value in values):
        raise _InputError('An option was given an empty value')


def number(text):
    """A float; an empty value is kept so that it is refused as input rather than as usage."""
    return float(text) if text.strip() else text


# --- match-audit ---------------------------------------------------------------------------------

def _klayout():
    try:
        import klayout
        import klayout.db as db  # the audit imports it lazily
    except ImportError as error:
        raise _ToolError(f'The KLayout Python module is not available: {error}') from error
    pinned = next(pin['version'] for pin in load_lock(ROOT / 'env/tools.lock.json') if pin['name'] == 'klayout-python')
    found = getattr(klayout, '__version__', None)
    if found != pinned:
        raise _ToolError(f'The KLayout Python module {pinned} is required, found {found!r}')
    return db


def _check_gds(db, path, roles):
    """Refuse what is not a GDSII stream or has another database unit than its roles declare.

    A layout the audit cannot judge stays the audit's verdict.
    """
    try:
        if path.stat().st_size > match_audit.MAX_INPUT_BYTES:
            raise ValueError('the file is too large')
        data = path.read_bytes()
        if data[:2] == b'\x1f\x8b':  # compressed: unsupported only if it really holds a layout
            data = sta_audit.decompress_gzip(data)
        for _ in match_audit._records(data):
            pass
        layout = db.Layout()
        match_audit._read_quietly(layout, data)
        if not math.isclose(layout.dbu, float(roles['dbu']), rel_tol=match_audit.DBU_REL_TOL):
            raise ValueError(f'roles.dbu_um {float(roles["dbu"])} differs from the GDS database unit {layout.dbu}')
    except (OSError, ValueError, RuntimeError, match_audit._Refusal) as error:
        raise _InputError(f'Invalid GDS {path}: {error}') from error


def run_match_audit(args):
    sources, layouts, roles, calibration = [], [], [], args.calibrate_zpdk45 or args.calibration_manifest is not None
    if args.calibrate_zpdk45 and args.calibration_manifest is not None:
        raise _InputError('--calibrate-zpdk45 and --calibration-manifest are exclusive')
    if not all(map(math.isfinite, args.gradient or ())):
        raise _InputError('--gradient must be finite')
    if args.max_offset_uv is not None and not 0 <= args.max_offset_uv < math.inf:
        raise _InputError('--max-offset-uv must be finite and not negative')
    if calibration:
        if args.gds is not None or args.roles is not None or (args.calibration_manifest is not None and (
                args.gradient is not None or args.max_offset_uv is not None)):
            raise _InputError('Calibration takes no --gds or --roles; a manifest sets its own gradient and limit')
        if args.calibration_manifest is not None:
            manifest = _input_file(args.calibration_manifest)
            try:
                cases = match_audit.manifest_cases(args.calibration_manifest)
            except (OSError, ValueError, match_audit._Refusal) as error:
                raise _InputError(f'Calibration manifest refused: {error}') from error
            layouts, roles = [_input_file(case.path) for case in cases], [case.roles for case in cases]
            rows = parse_strict_json(manifest.read_bytes(), 'calibration manifest')['cases']
            sources = [manifest, *layouts, *(_input_file(manifest.parent / row['roles']) for row in rows)]
    else:
        if args.gds is None or args.roles is None or args.gradient is None:
            raise _InputError('--gds, --roles and --gradient are required')
        sources = [_input_file(args.gds), _input_file(args.roles)]
        layouts = sources[:1]
        try:
            roles = [match_audit.load_roles(args.roles)]
        except (OSError, ValueError, match_audit._Refusal) as error:
            raise _InputError(f'--roles refused: {error}') from error
    target = _target(args.out, sources)
    db = _klayout()
    for path, declared in zip(layouts, roles):
        _check_gds(db, path, declared)
    try:
        return match_audit._run(args), target
    except ModuleNotFoundError as error:
        if not (args.calibrate_zpdk45 and str(error.name).startswith('generators.analog')):
            raise _ToolError(f'A required module is missing: {error}') from error
        return match_audit._receipt(
            'match-audit-calibration', 'UNSUPPORTED', 'This installed kit has no pair generator for --calibrate-zpdk45',
            {}, ['Pass --calibration-manifest, or run the calibration from a source checkout']), target
    except (match_audit._CliError, match_audit._Refusal, OSError, ValueError, ArithmeticError) as error:
        raise _InputError(str(error)) from error


# --- sta-audit -----------------------------------------------------------------------------------

def _tool_output(argv):
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace',
                              timeout=TOOL_SECONDS, check=False, env=single_thread_env())
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _ToolError(f'{argv[0]} did not run: {error}') from error
    if done.returncode:
        raise _ToolError(f'{argv[0]} exited with status {done.returncode}')
    return done.stdout


def _sta_version():
    return next(pin['components']['opensta']['version'] for pin in load_lock(ROOT / 'env/tools.lock.json')
                if pin['name'] == 'openroad')


def _check_sta():
    try:
        sta = sta_audit.sta_executable()
    except OSError as error:
        raise _ToolError(f'OpenSTA cannot be located: {error}') from error
    found, pinned = _tool_output([sta, '-version']).strip(), _sta_version()
    if found != pinned:
        raise _ToolError(f'OpenSTA {pinned} is required, found {found[:80]!r}')


def _watched_run(*args, **kwargs):
    """subprocess.run for OpenSTA: a run that does not complete is a tool error, not a failed audit."""
    try:
        done = subprocess.run(*args, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _ToolError(f'OpenSTA did not finish: {error}') from error
    # Only a run that reached the script's last line has measured anything.
    if done.returncode or not done.stdout.rstrip().endswith('ZPSA_DONE'):
        raise _ToolError(f'OpenSTA did not complete (status {done.returncode}): {done.stdout.strip()[-600:]}')
    return done


def run_sta_audit(args):
    flow = [args.netlist, args.spef, args.lib, args.sdc, args.top]
    tables = [args.si_table, args.lvf_table]
    modes = [args.self_calibrate, any(v is not None for v in tables),
             args.no_read_spef or args.pocv_lib is not None or any(v is not None for v in flow)]
    if sum(modes) != 1 or (modes[2] and None in flow):
        raise _InputError('Choose --self-calibrate, --si-table/--lvf-table, or all of --netlist --spef --lib '
                          '--sdc --top (--pocv-lib and --no-read-spef only with the flow)')
    if args.top is not None and not sta_audit.TOP_NAME.fullmatch(args.top):
        raise _InputError(f'--top must be a plain module name, got {args.top!r}')
    sources = [_input_file(v) for v in (*flow[:4], args.pocv_lib, *tables) if v is not None]
    target = _target(args.out, sources)
    if not modes[1]:
        _check_sta()
    original = sta_audit.subprocess
    sta_audit.subprocess = SimpleNamespace(run=_watched_run, PIPE=original.PIPE, STDOUT=original.STDOUT,
                                           DEVNULL=original.DEVNULL, TimeoutExpired=original.TimeoutExpired)
    try:
        return sta_audit.run_mode(args), target
    except sta_audit.AuditError as error:
        return sta_audit.receipt('sta-audit-failed', 'FAIL', str(error), {'waveform_bytes_retained': 0}), target
    except ArithmeticError as error:
        return sta_audit.receipt('sta-audit-failed', 'FAIL', f'Numeric conversion failed: {error!r}',
                                 {'waveform_bytes_retained': 0}), target
    except (OSError, UnicodeError) as error:
        return sta_audit.receipt('sta-audit-unsupported', 'UNSUPPORTED', f'Unreadable input: {error}',
                                 {'waveform_bytes_retained': 0}), target
    finally:
        sta_audit.subprocess = original


# --- circuit replays -----------------------------------------------------------------------------

def _record(case_id, domain, limit_ids, verdict, summary, metrics, levers=(), controls=()):
    """A replay receipt; controls are (control_id, expected, observed) verdict words."""
    return validate_receipt({
        'schema_version': 1, 'case_id': case_id, 'domain': domain, 'verdict': verdict, 'summary': summary,
        'metrics': metrics, 'limit_ids': list(limit_ids), 'levers': list(levers),
        'indistinguishable_candidates': [], 'next_best_probe': None,
        'consumer_gate': 'v5.5 zprobe installed replay',
        'negative_controls': [{'control_id': c, 'expected': e, 'observed': o, 'passed': e == o}
                              for c, e, o in controls]})


def _unsupported(case_id, domain, limit_ids, summary, lever):
    return _record(case_id, domain, limit_ids, 'UNSUPPORTED', summary, {'waveform_bytes_retained': 0}, [lever])


def _no_links(bundle, names):
    """Refuse a link or special file among these entries, whether or not the bundle is complete."""
    for name in names:
        try:
            info = (bundle / name).lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError) as error:
            raise _InputError(f'Unreadable bundle entry {name}: {error}') from error
        if not (stat.S_ISREG(info.st_mode) or (name == 'env' and stat.S_ISDIR(info.st_mode))):
            raise _InputError(f'Bundle entry is a link or not a regular file: {name}')


def _bundle_files(bundle, names):
    """The named files of a bundle as bytes; a missing one makes the bundle foreign, a link refuses it."""
    _no_links(bundle, names)
    found = {}
    for name in names:
        try:
            found[name] = _read(bundle / name)
        except FileNotFoundError:
            raise _Foreign(f'the bundle has no {name}') from None
        except (OSError, ValueError) as error:
            raise _InputError(f'Unreadable bundle entry {name}: {error}') from error
    return found


def _json(raw, label):
    try:
        return parse_strict_json(raw, label)
    except ValueError as error:
        raise _Foreign(str(error)) from error


def _finite_fields(value, names):
    return type(value) is dict and all(sta_audit.finite(value.get(name)) for name in names)


def _release_model(name, digest):
    """Refuse a model library that is not this kit's own, even when the bundle agrees with it."""
    if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest:
        raise _Foreign(f'the --pdk {Path(name).name} is not the model library of this ZPDK45 release')


def _ota_geometry(device):
    """True if W and L meet the declared MOS contract on GRID.1; an hvt device takes the core interface.

    The replay stamps bare M devices, so no model wrapper would refuse another size.
    """
    contract = parse_strict_json((ROOT / f'devices/{device["model"][0]}fet_core.json').read_bytes(), 'contract')
    rules = parse_strict_json((ROOT / 'tech/rules.json').read_bytes(), 'rules')['rules']
    grid = next(rule['value'] for rule in rules if rule['id'] == 'GRID.1') / 1000  # declared in pm, used in nm
    for name, bounds in ((name, contract['parameters'][name]) for name in 'WL'):
        size = device[name.lower()] * 1e9
        if not (bounds['min'] * (1 - 1e-12) <= size <= bounds['max'] * (1 + 1e-12)
                and abs(size / grid - round(size / grid)) <= 1e-6):
            return False
    return True


def _ota_envelope(case):
    """True if the supply, input common mode, bias current and temperature suit the declared core corners."""
    corners = parse_strict_json((ROOT / 'tech/pvt.json').read_bytes(), 'pvt')['corners']
    supplies = [corner['core_v'] for corner in corners.values()]
    span, circuit = corners[case['corner']]['temperature_c'], case['circuit']
    return (min(supplies) <= circuit['vdd'] <= max(supplies) and 0 <= circuit['vicm'] <= circuit['vdd']
            and circuit['ibias_a'] > 0 and span['min'] <= case['temperature_c'] <= span['max'])


def _ota_case(case):
    """True if the case holds every device and measurement field the OTA replay reads."""
    if type(case) is not dict or case.get('expect') not in ('PASS', 'FAIL'):
        return False
    circuit, targets, recorded = (case.get(key) for key in ('circuit', 'targets', 'recorded'))
    return (case.get('corner') in ('tt', 'ss', 'ff', 'sf', 'fs') and _finite_fields(case, ['temperature_c'])
            and _finite_fields(circuit, ('vdd', 'ibias_a', 'vicm', 'cload_f')) and len(circuit) == 7
            and circuit['cload_f'] > 0 and _ota_envelope(case)
            and all(_finite_fields(circuit.get(role), 'wl') and len(circuit[role]) == 3
                    and re.fullmatch(r'[np]fet_(core|hvt)', str(circuit[role].get('model')))
                    and _ota_geometry(circuit[role]) for role in OTA_ROLES)
            # ANA-HVT-PVT: a high-threshold device in any role is qualified at tt, 27 C and 1.0 V only.
            and ((case['corner'], case['temperature_c'], circuit['vdd']) == ('tt', 27, 1)
                 or not any(circuit[role]['model'].endswith('_hvt') for role in OTA_ROLES))
            and _finite_fields(targets, (name + '_min' for name in OTA_METRICS)) and len(targets) == len(OTA_METRICS)
            and _finite_fields(recorded, OTA_METRICS) and len(recorded) == len(OTA_METRICS))


def _ota_bundle(bundle, pdk):
    """Recognise a ZPDK45 five-transistor OTA sizing bundle and check it against its manifest.

    Returns the checked bytes of its files, which are what runs, and the paths that were read.
    """
    _no_links(bundle, BUNDLE_ENTRIES)
    files = _bundle_files(bundle, OTA_FILES)
    manifest = _json(files['manifest.json'], 'manifest.json')
    if (type(manifest) is not dict or manifest.keys() != {'files', 'library_sha256', 'schema_version'}
            or type(manifest['schema_version']) is not int or manifest['schema_version'] != 1
            or type(manifest['files']) is not dict or not set(OTA_FILES[1:]) <= manifest['files'].keys()
            or any(name != Path(name).name or name in ('', '.', '..') for name in manifest['files'])):
        raise _Foreign('manifest.json is not a ZPDK45 OTA bundle manifest')
    _no_links(bundle, manifest['files'])
    targets = []
    for name in OTA_CASES:
        case = _json(files[name + '.json'], name + '.json')
        if not _ota_case(case):
            raise _Foreign(f'{name}.json does not describe a ZPDK45 OTA')
        targets.append(case['targets'])
    # Otherwise a stricter target, not the circuit, could make the fault case fail.
    if targets.count(targets[0]) != len(targets):
        raise _Foreign('the three cases are not judged against the same targets')
    try:
        files.update(_bundle_files(bundle, sorted(set(manifest['files']) - files.keys())))
    except _Foreign as error:
        raise _InputError(f'Incomplete bundle: {error}') from None
    for name, digest in manifest['files'].items():
        if hashlib.sha256(files[name]).hexdigest() != digest:
            raise _InputError(f'{name} differs from the bundle manifest')
    library = _input_file(pdk / OTA_LIBRARY)
    if hashlib.sha256(library.read_bytes()).hexdigest() != manifest['library_sha256']:
        raise _InputError('The --pdk model library differs from the bundle manifest')
    _release_model(OTA_LIBRARY, manifest['library_sha256'])
    return files, [*(bundle / name for name in files), library]


def _sar_card(card):
    """True for a card of a known device that names its required parameters, each once, and no unknown one."""
    if not SAR_CARD.fullmatch(card):
        return False
    words = card.split()
    names = [word.partition('=')[0].lower() for word in words if '=' in word]
    required, optional = SAR_PARAMETERS[words[-len(names) - 1]]  # the model precedes the parameters
    return len(set(names)) == len(names) and required <= set(names) <= required | optional


def _sar_case(source):
    """The CASE and DIGEST of a fixture that holds nothing else, in the ZPDK45 SAR-write card dialect."""
    body = ast.parse(source).body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # the docstring
    if [[target.id for target in node.targets] for node in body] != [['CASE'], ['DIGEST']]:
        raise ValueError('fixture.py must assign CASE and DIGEST and do nothing else')
    case, digest = (node.value.value for node in body)
    data = parse_strict_json(case.encode(), 'CASE')
    cards, masks = data['cards'], data['reference_masks_v']
    if data['models_sha256'].keys() != set(SAR_MODELS):
        raise ValueError('unexpected model libraries')
    if not (type(cards) is list and len(cards) > 2 and SAR_HEADER.fullmatch(cards[0]) and cards[-1] == '.ends sar_cdac'
            and all(map(_sar_card, cards[1:-1]))):
        raise ValueError('unsupported device cards')
    # The replay keys a capacitance by its written node pair: another spelling or order of one pair would add a
    # second capacitor. Rows take the ownership ledger's form: lower case, no gnd alias, sorted, once, positive.
    for rows in (data['nominal'], data['aggressor_delta']):
        if not (type(rows) is list and rows and all(
                type(row) is list and len(row) == 3
                and all(SAR_NODE.fullmatch(node) and node == node.lower() != 'gnd' for node in row[:2])
                and row[0] < row[1] and sta_audit.finite(row[2]) and row[2] > 0 for row in rows)
                and len({(row[0], row[1]) for row in rows}) == len(rows)):
            raise ValueError('unsupported capacitance rows')
    if not (_finite_fields(masks, (f'{index:03b}' for index in range(8))) and len(masks) == 8):
        raise ValueError('unsupported reference masks')
    return case, digest, data['models_sha256']


def _sar_bundle(bundle, pdk):
    """Recognise a ZPDK45 SAR-write bundle without running any of it; see _ota_bundle for the result."""
    _no_links(bundle, BUNDLE_ENTRIES)
    files = _bundle_files(bundle, SAR_FILES)
    try:
        case, digest, models = _sar_case(files['fixture.py'])
        computed = hashlib.sha256(case.encode()).hexdigest()
    except (SyntaxError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise _Foreign(f'fixture.py does not hold a ZPDK45 SAR-write case ({type(error).__name__})') from None
    if computed != digest:
        raise _InputError('The extracted case differs from its digest')
    libraries = [_input_file(pdk / 'libs.tech/ngspice' / name) for name in SAR_MODELS]
    for path in libraries:
        if hashlib.sha256(path.read_bytes()).hexdigest() != models[path.name]:
            raise _InputError(f'The --pdk {path.name} differs from the bundle case')
    for name in SAR_MODELS:
        _release_model('models/lib/' + name, models[name])
    # The bundle's own guard is imported ahead of the kit's, so it belongs to what runs.
    if os.path.lexists(bundle / 'env'):
        files.update(_bundle_files(bundle, ['env/python_requirement.py']))
    return files, [*(bundle / name for name in files), *libraries]


def _ngspice():
    prefix = os.environ.get('TOOLS_PREFIX')
    named = os.environ.get('NGSPICE') or (f'{prefix}/bin/ngspice' if prefix else 'ngspice')
    found = shutil.which(named)
    if not found:
        raise _ToolError(f'ngspice 44.2 is required; {named} was not found')
    found = str(Path(found).absolute())
    if not NGSPICE_VERSION.search(_tool_output([found, '-n', '-Dno_spinit', '--version'])):
        raise _ToolError(f'ngspice 44.2 is required; {found} reports another version')
    return found


def _replay(files, arguments, kit, seconds, ngspice):
    """Run a private copy of the checked bytes in its own process group and scratch directory.

    With a kit, PYTHONPATH is that copy and then the kit; without one it is empty.
    """
    with tempfile.TemporaryDirectory(prefix='zprobe-replay-') as scratch:
        copy = Path(scratch) / 'bundle'
        for name, data in files.items():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            (copy / name).write_bytes(data)
        if kit is not None and any(os.pathsep in str(path) for path in (copy, kit)):
            raise _InputError(f'--pdk and the temporary directory must not contain {os.pathsep!r}')
        env = single_thread_env(extra={'PYTHONPATH': '' if kit is None else f'{copy}{os.pathsep}{kit}',
                                       'TMPDIR': scratch, 'LC_ALL': 'C', 'NGSPICE': ngspice})
        try:
            command = [sys.executable, '-B', str(copy / 'replay.py'), *arguments]
            with subprocess.Popen(command, cwd=scratch, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, errors='replace', start_new_session=True) as process:
                try:
                    out, err = process.communicate(timeout=seconds)
                finally:
                    # Stop the replay and any simulator it left running.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        except subprocess.TimeoutExpired as error:
            raise _ToolError(f'The replay exceeded {seconds} seconds') from error
        except OSError as error:
            raise _ToolError(f'The replay did not run: {error}') from error
        retained = sta_audit.purge_waveforms(scratch)
    return process.returncode, out, err, retained


def _unfinished(status, err):
    return _ToolError(f'The replay gave no verdict (status {status}): {err.strip()[-600:]}')


def _ota_results(status, out, err):
    """The three reported cases; the exit status must agree with what they say."""
    try:
        rows = [line.split(' ', 1) for line in out.splitlines()]
        if [row[0] for row in rows] != list(OTA_CASES):
            raise ValueError('cases')
        results = {name: parse_strict_json(text.encode(), name) for name, text in rows}
        if any(type(r['reproduced']) is not bool or r['verdict'] not in ('PASS', 'FAIL') for r in results.values()):
            raise ValueError('fields')
    except (ValueError, KeyError, TypeError, IndexError):
        raise _unfinished(status, err) from None
    return results


def run_lut_size(args):
    case, domain = 'zprobe-lut-size', 'analog'
    limits = ('limit.analog-examples', 'limit.checked-transistor-instances')
# zprobe-v60-start
    if args.cdl is not None or args.role_map is not None:
        return _audit_circuit(args, args.cdl, '--cdl', _audit_cdl, case, domain, limits, (args.lut,))
# zprobe-v60-end
    bundle, pdk, foreign = _replay_inputs(args, args.lut, '--lut')
    if foreign is None:
        try:
            files, inputs = _ota_bundle(bundle, pdk)
        except _Foreign as error:
            foreign = str(error)
    if foreign is not None:
        return _unsupported(case + '-unsupported', domain, limits, f'Not a ZPDK45 OTA sizing bundle: {foreign}',
                            'Only the ZPDK45 five-transistor OTA bundle runs; lut-size for another PDK is deferred '
                            'to v6.0'), _target(args.out, [args.lut] if args.lut is not None else [], (bundle, pdk))
    target = _target(args.out, inputs, (bundle, pdk))
    ngspice = _ngspice()
    status, out, err, retained = _replay(files, ['--pdk', str(pdk)], None, OTA_SECONDS, ngspice)
    results = _ota_results(status, out, err)
    declared = {name: parse_strict_json(files[name + '.json'], name)['expect'] for name in OTA_CASES}
    # The exit status follows the bundle's own expectations; the verdict follows the fixed protocol.
    if status != (0 if all(r['reproduced'] and r['verdict'] == declared[n] for n, r in results.items()) else 1):
        raise _unfinished(status, err)
    agreed = sum(r['reproduced'] and r['verdict'] == declared[n] == OTA_PROTOCOL[n] for n, r in results.items())
    verdict = 'PASS' if agreed == len(OTA_CASES) and not retained else 'FAIL'
    return _record(case + '-ota-replay', domain, limits, verdict,
                   f'{agreed} of {len(OTA_CASES)} OTA cases reproduced their recorded values and verdicts',
                   {'cases': len(OTA_CASES), 'cases_agreed': agreed, 'waveform_bytes_retained': retained},
                   [] if verdict == 'PASS' else ['Replay with the kit and bundle that were recorded together'],
                   [('fault', OTA_PROTOCOL['fault'], results['fault']['verdict'])]), target


def run_ms_check(args):
    case, domain = 'zprobe-ms-check', 'mixed_signal'
    limits = ('limit.mixed-signal-top-assembly', 'limit.release-45-circuit-benches')
# zprobe-v60-start
    if args.role_map is not None:
        return _audit_circuit(args, args.calibration, '--calibration', _audit_calibration, case, domain, limits)
# zprobe-v60-end
    bundle, pdk, foreign = _replay_inputs(args, args.calibration, '--calibration')
    if foreign is None:
        try:
            files, inputs = _sar_bundle(bundle, pdk)
        except _Foreign as error:
            foreign = str(error)
    if foreign is not None:
        return _unsupported(case + '-unsupported', domain, limits, f'Not a ZPDK45 SAR-write bundle: {foreign}',
                            'Only the ZPDK45 SAR-write replay bundle runs; ms-check for another PDK is deferred '
                            'to v6.0'), _target(args.out, [args.calibration] if args.calibration is not None else [],
                                                (bundle, pdk))
    target = _target(args.out, inputs, (bundle, pdk))
    ngspice = _ngspice()
    status, out, err, retained = _replay(files, ['--pdk', str(pdk), '--ngspice', ngspice], pdk, SAR_SECONDS, ngspice)
    try:
        rows = [parse_strict_json(line.encode(), 'replay') for line in out.splitlines()]
        states = [row['state'] for row in rows]
        words = [(row['verdict'], row['expected']) for row in rows]
        if any(word not in ('PASS', 'FAIL') for pair in words for word in pair):
            raise ValueError('verdict words')
    except (ValueError, KeyError, TypeError):
        raise _unfinished(status, err) from None
    # The exit status follows the replay's own expectations; the verdict follows the fixed protocol.
    own = [observed == expected for observed, expected in words]
    complete = status == 0 and states == list(SAR_STATES) and all(own)
    refuted = (status == 1 and bool(rows) and states == list(SAR_STATES[:len(rows)])
               and all(own[:-1]) and not own[-1])
    if not (complete or refuted):
        raise _unfinished(status, err)
    agreed = sum(observed == expected == SAR_PROTOCOL[state] for state, (observed, expected) in zip(states, words))
    verdict = 'PASS' if agreed == len(SAR_STATES) and not retained else 'FAIL'
    return _record(case + '-sar-write-replay', domain, limits, verdict,
                   f'{agreed} of {len(rows)} SAR-write states run, out of {len(SAR_STATES)}, gave the verdicts the '
                   'coupon protocol requires',
                   {'states': len(SAR_STATES), 'states_run': len(rows), 'states_agreed': agreed,
                    'waveform_bytes_retained': retained},
                   [] if verdict == 'PASS' else ['Replay with the kit and bundle that were recorded together'],
                   [(state, SAR_PROTOCOL[state], observed) for state, (observed, _) in zip(states, words)
                    if state == 'injected']), target


def _replay_inputs(args, alien, flag):
    """(bundle, pdk, None) for a bundle run, or the reason another PDK's file cannot be judged."""
    if alien is not None:
        if args.bundle is not None:
            raise _InputError(f'{flag} and --bundle are exclusive')
        _input_file(alien)
        pdk = None if args.pdk is None else _directory(args.pdk, '--pdk')
        return None, pdk, f'{flag} input of another PDK'
    if args.bundle is None or args.pdk is None:
        raise _InputError(f'Give --bundle with --pdk, or {flag}')
    return _directory(args.bundle, '--bundle'), _directory(args.pdk, '--pdk'), None


# --- receipts and the command line ---------------------------------------------------------------

def _read(path):
    """Read a regular file, one directory at a time, following no link."""
    if '..' in path.parts:
        raise OSError(f'Path must not contain "..": {path}')
    with _open_directory(path.parent.absolute()) as directory:
        # O_NONBLOCK keeps a named pipe from stalling the command before it is refused.
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError(f'Not a regular file: {path}')
            return stream.read()


def check_receipt(path):
    try:
        raw = _read(path)
        registry = parse_strict_json(_read(default_capabilities_path()), 'capability registry')
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return EXIT_RECEIPT_UNREADABLE
    try:
        record = validate_receipt(parse_strict_json(raw, 'receipt'), registry)
    except ValueError as error:
        print(f'Receipt refused: {error}', file=sys.stderr)
        return EXIT_RECEIPT_INVALID
    print(f'Receipt is valid: {record["verdict"]}', flush=True)
    return EXIT_PASS


# zprobe-v60-start
def validate_receipt(receipt, *registry):
    from generators.zprobe.schema import validate_receipt as validate
    record = validate(receipt, *registry)
    if registry and 'sha256' in record:
        if type(seal := record['sha256']) is not str or not re.fullmatch(r'[0-9a-f]{64}', seal):
            raise ValueError('sha256: expected a 64-character lowercase hex digest')
        data = canonical_json({key: value for key, value in record.items() if key != 'sha256'})
        if seal not in (hashlib.sha256(data[:-1]).hexdigest(), hashlib.sha256(data).hexdigest()):
            raise ValueError('sha256: receipt body digest does not match seal')
    return record


def _audit_input(path):
    try:
        return _read(path)
    except OSError as error:
        raise _InputError(f'Cannot read {path}: {error}') from error


def _audit_circuit(args, source, flag, audit, case, domain, limits, other_inputs=()):
    if source is None or args.role_map is None or any(v is not None for v in (args.bundle, args.pdk, *other_inputs)):
        raise _InputError(f'Use {flag} with --role-map and without the replay or legacy input flags')
    source, role_map = map(_input_file, (source, args.role_map))
    target = _target(args.out, (source, role_map))
    try:
        roles = parse_strict_json(_audit_input(role_map), 'role map')
        if not isinstance(roles, dict):
            raise ValueError('The role map must be a JSON object')
        return audit(_audit_input(source), roles), target
    except (ValueError, KeyError, TypeError) as error:
        return _unsupported(case + '-unsupported', domain, limits, str(error),
                            f'Supply a supported {flag} input and a complete role map'), target


def _audit_cdl(raw, roles):
    from generators.zprobe import lut_size
    return lut_size.audit_cdl_roles(raw.decode('utf-8'), roles)


def _audit_calibration(raw, roles):
    from generators.zprobe import _ms_ledger, ms_check
    data = parse_strict_json(raw, 'calibration bundle')
    case = data['case']
    if not isinstance(case, dict) or not isinstance(case.get('stamps'), dict):
        raise ValueError('The calibration bundle needs a case object with stamps keyed by element name')
    ledger = _ms_ledger.ParasiticOwnershipLedger()
    for name, edge in case.pop('stamps').items():
        refusals = len(ledger.refused)
        try:
            ledger.add(name, edge)
        except _ms_ledger.LedgerError:
            # Let the checker judge a recorded double count. Malformed stamps still raise here.
            if len(ledger.refused) == refusals or not ledger.refused[-1][0]:
                raise
        except OverflowError as error:
            raise ValueError(f'Stamp {name}: parasitic value is out of range') from error
    return ms_check.check(canonical_json(data['calibration']), ledger=ledger, role_map=roles, **case)


def run_view_audit(args):
    from generators.zprobe import view_audit
    if args.dir is None:
        raise _InputError('Give --dir with the five cell views')
    folder = _directory(args.dir, '--dir')
    dialect = None if args.dialect is None else _input_file(args.dialect)
    inputs = [] if dialect is None else [dialect]
    if dialect is None and args.out is not None:
        installed, liberty = ROOT / 'libs.ref/zpdk45_std/liberty', ROOT / 'liberty'
        libraries = (*installed.glob('*.lib'), *liberty.glob('zpdk45_std__*.lib'), *liberty.glob('v*/*.lib'))
        inputs.extend(libraries)
        for directory in sorted({installed, *(path.parent for path in libraries)}):
            inputs.extend((directory / 'record.json', directory / 'assembly_manifest.json'))
        inputs.extend((ROOT / 'tech/layers.json', ROOT / 'tech/stack.json'))
    target = _target(args.out, inputs, (folder,))
    return view_audit.audit_directory(folder, dialect=dialect), target


def _spef_files(folder, flag):
    if folder is None:
        return []
    return [_input_file(path) for path in sorted(_directory(folder, flag).glob('*.spef'))]


def run_pex_audit(args):
    from generators.zprobe import pex_audit
    inputs = (args.reference, args.spef, args.native_spef_dir, args.shadow_spef_dir)
    if args.spef is not None and args.native_spef_dir is not None:
        raise _InputError('--spef and --native-spef-dir are exclusive')
    if args.self_check and any(value is not None for value in inputs):
        raise _InputError('--self-check takes no reference or SPEF inputs')
    reference = None if args.reference is None else _input_file(args.reference)
    native = ([_input_file(args.spef)] if args.spef is not None
              else _spef_files(args.native_spef_dir, '--native-spef-dir'))
    shadow = _spef_files(args.shadow_spef_dir, '--shadow-spef-dir')
    target = _target(args.out, [pex_audit.STACK, *native, *shadow, *([reference] if reference is not None else [])])
    try:
        native_spefs, shadow_spefs = ({p.stem: _audit_input(p).decode('utf-8') for p in paths}
                                     for paths in (native, shadow))
        record = pex_audit.score_extractors(None if reference is None else _audit_input(reference), native_spefs,
                                            None if args.shadow_spef_dir is None else shadow_spefs)
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError) as error:
        raise _InputError(f'Reference or SPEF input refused: {error}') from error
    metrics = record['metrics']
    if metrics['controls_measured'] != metrics['controls_total']:
        raise _ToolError('A PEX defect control did not finish')
    if args.self_check:
        passed, total = metrics['controls_passed'], metrics['controls_total']
        record.pop('sha256')
        record.update(case_id='zprobe-pex-self-check', summary=f'{passed} of {total} fixture controls passed',
                      verdict='PASS' if total and passed == total else 'FAIL',
                      levers=[] if total and passed == total else ['Repair the fixture controls'])
    return record, target


# zprobe-v60-end
def _expect_option(parser, dest):
    parser.add_argument('--expect-verdict', dest=dest, choices=VERDICTS, action=_Once,
                        help='exit 0 if the audit gives this verdict and 1 if it gives another')


def _parser():
    parser = _Parser(prog='zprobe', description=__doc__, allow_abbrev=False,
                     formatter_class=argparse.RawDescriptionHelpFormatter)
    _expect_option(parser, 'expect_before')
    commands = parser.add_subparsers(dest='command', required=True)

    def command(name, run, help_text, flags):
        sub = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        for flag in flags:
            sub.add_argument('--' + flag)
        _expect_option(sub, 'expect_after')
        sub.set_defaults(run=run)
        return sub

    sub = command('match-audit', run_match_audit, 'audit the matching of a transistor pair',
                  ('gds', 'roles', 'out', 'calibration-manifest'))
    sub.add_argument('--gradient', nargs=2, type=number, metavar=('GX_MV_PER_MM', 'GY_MV_PER_MM'))
    sub.add_argument('--max-offset-uv', type=number)
    sub.add_argument('--calibrate-zpdk45', action='store_true')
    sub = command('sta-audit', run_sta_audit, 'check that a timing flow uses wire and variation data',
                  ('netlist', 'spef', 'lib', 'sdc', 'top', 'pocv-lib', 'si-table', 'lvf-table', 'out'))
    sub.add_argument('--self-calibrate', action='store_true')
    sub.add_argument('--no-read-spef', action='store_true', help='negative control: omit read_spef')
    command('lut-size', run_lut_size, 'replay a ZPDK45 OTA sizing bundle (runs its replay.py)',
            ('bundle', 'pdk', 'lut', 'out'))
    command('ms-check', run_ms_check, 'replay a ZPDK45 SAR-write bundle (runs its replay.py)',
            ('bundle', 'pdk', 'calibration', 'out'))
# zprobe-v60-start
    commands.choices['lut-size'].add_argument('--cdl', help='audit the roles of a flat OTA CDL subcircuit')
    commands.choices['lut-size'].add_argument('--role-map', help='JSON map of models, supplies and device roles')
    commands.choices['ms-check'].add_argument('--role-map',
        help='JSON role map for --calibration containing calibration and case objects (including case.stamps)')
    command('view-audit', run_view_audit, 'audit consistency across standard-cell views', ('dir', 'dialect', 'out'))
    sub = command('pex-audit', run_pex_audit, 'score coupon SPEFs against a sealed reference',
                  ('reference', 'native-spef-dir', 'spef', 'shadow-spef-dir', 'out'))
    sub.add_argument('--self-check', action='store_true', help='run fixture controls without scoring an extractor')
# zprobe-v60-end
    sub = commands.add_parser('validate-receipt', help='check a receipt JSON file', allow_abbrev=False)
    sub.add_argument('path', type=Path)
    return parser


def _dispatch(args, expected):
    if args.command == 'validate-receipt':
        return check_receipt(args.path)
    _refuse_empty(args)
    record, target = args.run(args)
# zprobe-v60-start
    if record['metrics'].setdefault('waveform_bytes_retained', 0) != 0:
        raise _ToolError('The audit left waveform data in its scratch directory')
    if 'sha256' not in record:
        record['sha256'] = hashlib.sha256(canonical_json(record)[:-1]).hexdigest()
# zprobe-v60-end
    data = canonical_json(validate_receipt(record))
    if target is not None:
        try:
            atomic_write_file(target, data)
        except (OSError, ValueError) as error:
            raise _InputError(f'Cannot write --out: {error}') from error
    sys.stdout.write(data.decode('utf-8'))
    sys.stdout.flush()
    if expected is None:
        return VERDICT_EXITS[record['verdict']]
    return EXIT_PASS if record['verdict'] == expected else EXIT_FAIL


def main(argv=None):
    """Run one command and return its exit code; no failure of the program itself returns 0 to 3."""
    try:
        parser = _parser()
        try:
            args = parser.parse_args(argv)
            before, after = getattr(args, 'expect_before', None), getattr(args, 'expect_after', None)
            if before is not None and args.command == 'validate-receipt':
                parser.error('--expect-verdict does not apply to validate-receipt')
            if before is not None and after is not None:
                parser.error('--expect-verdict may be given only once')
        except SystemExit as stop:  # argparse: 0 after --help, 64 after a usage error
            return stop.code
        return _dispatch(args, before or after)
    except _InputError as error:
        print(f'zprobe: invalid input: {error}', file=sys.stderr)
        return EXIT_INVALID_INPUT
    except _ToolError as error:
        print(f'zprobe: tool error: {error}', file=sys.stderr)
        return EXIT_TOOL_ERROR
    except BaseException:  # includes SystemExit and KeyboardInterrupt from inside an audit
        traceback.print_exc()
        return EXIT_INTERNAL
