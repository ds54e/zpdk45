# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare connectivity and drawn device parameters with KLayout or netgen.

Direct MOS, contract-derived guarded MOS subcircuits, and
res_poly/cap_mom/dio_np/dio_pn X<name> SPICE references, or strict JSON references.
Guarded MOS require w, l, nf and m: w is total width over nf fingers, m is
the number of copies. W/L use SPICE metre units. Positional user hierarchy is
supported. Routed LVS compares W, L and NF exactly. Its standard mode
accepts MOS only. The opt-in IO prototype also compares poly resistors
and clamp diodes in flat layouts with named routes.
For Xschem enable top_is_subckt (top level as a subcircuit).
Inside a subcircuit, --netlist and --mixed-netlist accept .lib <file> <section>
selectors only when the kit library filename and section are listed in the
inventory of the kit selected by PDK_ROOT and PDK (default: build/pdk).
Both modes ignore these selectors when comparing connectivity and never open
the selected files. Other dot cards and embedded
library definitions are refused. Outside subcircuits, both modes ignore
.include and .lib selectors. Routed LVS refuses all selectors, including kit
selectors inside the top subcircuit. Remove them for routed LVS.
Passive parameters are required decimals in
nm; MOM bottom is a numeric metal index. The X prefix is removed from reference
names when the remaining name is a valid schema identifier.
Within-net swaps and whole-net renames cannot be detected.

For a top joining routed and analog blocks, --mixed-netlist reads positional CDL
with scalar bus bits. Put labels in the layout top for its ports and each net
wired there. Match the CDL spelling, including case. Other top labels are
ignored. A missing or misplaced required label gives exit 1. Net names appear
only in the report file. Block internals are matched by connectivity.
This mode ignores --netgen and --netgen-setup. Moves within a net,
consistent whole-net renames, equivalent terminal swaps and exchanges of
unlabeled branches that preserve all top connections and device parameters
cannot be detected.

Starting with kit 6.0, the M limit applies to each input MOS instance.
Earlier kits also apply the limit to the sum of identical parallel devices.
Comparing the inverter example took about four seconds with the pinned tools.
Use --timeout SECONDS to limit each tool invocation. A KLayout timeout gives
"KLayout application could not run" (exit 2).
In all modes LVS does not model the p-substrate as a net.
Separately drawn p-wells in two ground domains stay separate unless wired
together.

Exit codes: 0 match, 1 mismatch, 2 input/tool error.
Batch mode takes an array of {id, layout, netlist, cell, report} objects, with
paths relative to the working directory. It uses the connectivity and drawn
device comparison of --netlist and records match, mismatch or error for each
entry, in manifest order.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import gzip
import json
import os
import re
import resource
from signal import strsignal
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
from tools.zpdk45_drc import CLIError, Parser, add_timeout_argument, batch_manifest, invoke, run_batch, run_tool
from generators.klayout.manifest import check_version, validate_manifest, executable as tool_executable


INVALID_LVS_SOURCE = 'invalid technology, manifest, reference or generated LVS source'
POLYRES_NOTICE = ('Notice: Legacy polyres mask LVS matches only 2-terminal res_poly. '
                  'It cannot distinguish the sheet resistance of 3-terminal res_poly_hr '
                  'or validate its SUB terminal.')


def warn_polyres_schematic(text):
    """Recognize the target of an X card without accepting it for comparison."""
    if 'res_poly_hr' not in text.lower():
        return
    parser = netlist_parser()
    try:
        lines = parser.logical_lines(text)
    except ValueError:
        return  # The reference reader reports the syntax error.
    for line in lines:
        if line[0].lower() != 'x':
            continue
        words = parser.card_words(line)
        end = next((i for i, word in enumerate(words) if '=' in word or word.lower() == 'params:'),
                   len(words))
        if end > 1 and words[end-1].lower() == 'res_poly_hr':
            print(POLYRES_NOTICE, file=sys.stderr)
            return


def warn_extracted_polyres(report):
    """Look for a placed resistor in the layout half of the native database."""
    try:
        with report.open('rb') as raw:
            compressed = raw.peek(2).startswith(b'\x1f\x8b')
            with (gzip.GzipFile(fileobj=raw) if compressed else raw) as stream:
                if stream.readline().rstrip() != b'#%lvsdb-klayout':
                    return
                for line in stream:
                    if line.startswith(b'reference('):
                        break
                    if line.startswith(b'  device(') and re.match(
                            rb"  device\([0-9]+ (?:res_poly|'res_poly')(?=\s|\))", line):
                        print(POLYRES_NOTICE, file=sys.stderr)
                        break
    except (OSError, EOFError):
        return  # The comparison verdict does not depend on this diagnostic.


@contextmanager
def technology_diagnostic(root):
    """Name missing kit inputs when loading rules or device contracts."""
    devices = root/'devices'
    try:
        yield
    except FileNotFoundError as error:
        if error.filename:
            missing = Path(os.path.abspath(error.filename))
            if missing.is_relative_to(root/'tech') or missing.is_relative_to(devices):
                relative = missing.relative_to(root).as_posix()
                raise CLIError(f'{INVALID_LVS_SOURCE} (missing {relative!r})') from None
        raise
    except ValueError as error:
        message = str(error)
        missing = None
        if message == 'Expected one HVT variant of each core MOS':
            required = ('nfet_core.json', 'pfet_core.json', 'hvt/nfet_hvt.json', 'hvt/pfet_hvt.json')
            absent = [devices/name for name in required if not (devices/name).exists()]
            if len(absent) == 1:
                missing = absent[0]
        else:
            # The interface error names its target. The parameter error names
            # the contract declaring that parameter.
            reference = (re.fullmatch(r'Unknown interface reference: ([a-z][a-z0-9_]*)', message)
                         or re.fullmatch(r'Invalid parameter reference: ([a-z][a-z0-9_]*)\.(?:W|L|NF|M)', message))
            if reference is None:
                raise
            name = reference[1]
            core = devices/(name+'.json')
            hvt = devices/'hvt'/core.name
            if not core.exists() and not hvt.exists():
                core_relative = core.relative_to(root).as_posix()
                hvt_relative = hvt.relative_to(root).as_posix()
                raise CLIError(f'{INVALID_LVS_SOURCE} (missing device contract {name!r}, '
                               f'searched {core_relative!r} and {hvt_relative!r})') from None
        if missing is None:
            raise CLIError(message) from None
        relative = missing.relative_to(root).as_posix()
        raise CLIError(f'{INVALID_LVS_SOURCE} (missing {relative!r})') from None


def generator():
    with technology_diagnostic(ROOT):
        from generators.klayout import lvs
    return lvs


def netlist_parser():
    with technology_diagnostic(ROOT):
        from generators.klayout import netlist_ref
    return netlist_ref


def selected_kit():
    """Return the selected kit, or None when both variables are unset."""
    parent = os.environ.get('PDK_ROOT')
    name = os.environ.get('PDK')
    if parent is None and name is None:
        return None
    if parent is None:
        raise ValueError(f'PDK={name!r} is set. Set PDK_ROOT too.')
    if name is None:
        raise ValueError(f'PDK_ROOT={parent!r} is set. Set PDK too.')
    return (Path(parent)/name).absolute()


def comparison_kit(kit):
    """Keep legacy checkout comparisons and honor the selected release for 6.0."""
    if kit is not None and (kit/'tech/kit.json').is_file():
        release = generator().release
        if max(release.kit_version(kit/'tech'), release.kit_version(ROOT/'tech')) >= (6, 0):
            return kit
    return None


def deck(cache, tech=ROOT / 'tech', *, routed=False):
    """Audit every generated source, including the reference helper identity."""
    lvs = generator()
    with technology_diagnostic(Path(tech).absolute().parent):
        doc = lvs.load_tech(tech)
    tools = validate_manifest()['tools']
    identity = dict(python=tools['python'], klayout_version=tools['klayout']['version'],
                    wheel=tools['klayout']['wheel'])
    policy = lvs.release.read(Path(tech)/'thkox.json') if routed else None
    expected = {'zpdk45_lvs.rb': lvs.render_api(doc, routed_policy=policy), 'zpdk45.lvs': lvs.render(doc),
                'zpdk45_reference.py': lvs.reference_helper(doc).replace('__EXPECTED_TOOLS__', repr(identity))}
    target = Path(cache) / 'libs.tech/klayout/lvs'
    try:
        equal = all((target / name).read_text() == value for name, value in expected.items())
    except OSError:
        equal = False
    if not equal:
        lvs.generate(cache, tech, routed_policy=policy)
    if not all((target / name).read_text() == value for name, value in expected.items()):
        raise CLIError('Generated LVS source audit failed')
    return target / 'zpdk45_lvs.rb'


def reference(path, *, kit=None):
    """Use the generated helper's stdlib-only parser before running any tool."""
    root = kit or ROOT
    with technology_diagnostic(root):
        namespace = netlist_parser().namespace(root)
    try:
        return namespace['load_reference'](path)
    except json.JSONDecodeError:
        raise CLIError('Reference must be JSON; schematic-netlist LVS is not supported') from None
    except (OSError, ValueError, TypeError, KeyError) as error:
        # Fixed schema tokens expose no reference text or private paths.
        if str(error) in ('OUT_OF_RANGE: M', 'NOT_INTEGER: M', 'UNKNOWN_PARAMETER'):
            raise CLIError(str(error)) from None
        if str(error) == 'UNKNOWN_DEVICE':
            # The strict reader parsed the JSON before rejecting the device.
            spec = json.loads(Path(path).read_text())
            if any(isinstance(row, dict) and row.get('device') == 'res_poly_hr'
                   for row in spec['devices']):
                print(POLYRES_NOTICE, file=sys.stderr)
        raise CLIError('Invalid reference schema, circuit, empty net or duplicate/invalid label') from None


def outcome(stdout, mixed=False):
    lines = stdout.splitlines()
    tokens = [line for line in lines if line.startswith('ZPDK45_LVS_')]
    if len(tokens) != 3 or lines[-3:] != tokens:
        raise CLIError('Missing, duplicate or nonterminal LVS result tokens')
    if tokens[0] not in ('ZPDK45_LVS_COMPARE MATCH', 'ZPDK45_LVS_COMPARE MISMATCH'):
        raise CLIError('Invalid LVS comparison token')
    if (mixed and tokens[0] == 'ZPDK45_LVS_COMPARE MISMATCH' and
            tokens[1] == 'ZPDK45_LVS_PORTS INCOMPLETE' and
            tokens[2] == 'ZPDK45_LVS_MISMATCH'):
        return 1
    if tokens[1] != 'ZPDK45_LVS_PORTS COMPLETE':
        raise CLIError('Missing required ports or invalid LVS ports token')
    matched = tokens[0] == 'ZPDK45_LVS_COMPARE MATCH'
    if tokens[2] != ('ZPDK45_LVS_MATCH' if matched else 'ZPDK45_LVS_MISMATCH'):
        raise CLIError('Inconsistent LVS result tokens')
    return 0 if matched else 1


def tool_interruption(stage, returncode, stderr):
    """Report a resource failure without echoing tool output or command arguments."""
    reasons = []
    if returncode < 0:
        number = -returncode
        reasons.append(f'stopped by signal {number} ({strsignal(number)})')
    if re.search(r'failed to allocate memory|cannot allocate memory|out of memory|'
                 r'\bMemoryError\b|std::bad_alloc', stderr or '', re.I):
        reasons.append('failed to allocate memory')
    if not reasons:
        return None
    limit, _ = resource.getrlimit(resource.RLIMIT_AS)
    cap = f' under a {limit / 1024**3:g} GiB address-space cap' if limit != resource.RLIM_INFINITY else ''
    return f'{stage} {" and ".join(reasons)}{cap}'


def lvs_invoke(stage, command, timeout=None):
    try:
        return invoke(command, timeout)
    except CLIError as error:
        cause = error.__cause__
        if isinstance(cause, subprocess.CalledProcessError):
            detail = tool_interruption(stage, cause.returncode, cause.stderr)
            if detail:
                raise CLIError(detail) from None
        raise


def prepare_reference(helper, source, destination, tools, public=None, *, timeout=None):
    command = [tool_executable('python'), '-I', str(helper), str(source)]
    if public is not None:
        command.append(str(public))
    try:
        result = run_tool(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise CLIError('Reference helper could not run') from None
    if result.returncode:
        detail = tool_interruption('LVS reference preparation', result.returncode, result.stderr)
        if detail:
            raise CLIError(detail)
    identities = re.findall(r'^ZPDK45_REFERENCE_IDENTITY (.+)$', result.stderr, re.M)
    if result.returncode or not result.stdout.strip() or len(identities) != 1:
        raise CLIError('Reference helper failed or pinned identity is missing')
    try:
        identity = json.loads(identities[0])
    except ValueError:
        raise CLIError('Invalid reference helper identity') from None
    if (not isinstance(identity, dict) or '.'.join(identity.get('python_version', '').split('.')[:2]) != tools['python']['version'] or
            identity.get('distribution_version') != tools['klayout']['version'] or
            identity.get('admitted_wheel') != tools['klayout']['wheel']):
        raise CLIError('Reference helper identity mismatch')
    destination.write_text(result.stdout)


def report_aliases_input(report, source):
    try:
        return report == source or report.samefile(source)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        raise CLIError('Report is not writable') from None


def run(layout, source, report, application, public=None, *, kit=None, routed_input=None, timeout=None):
    layout, source, report = (Path(p).resolve() for p in (layout, source, report))
    if not layout.is_file():
        raise CLIError('Layout is missing or is not a file')
    if any(report_aliases_input(report, path) for path in (layout, source, routed_input) if path is not None):
        raise CLIError('Report must differ from layout and reference')
    reference(source, kit=comparison_kit(kit))
    if not application or application == 'wheel':
        raise CLIError('Set TOOLS_PREFIX or specify --klayout')
    app = Path(application).expanduser()
    if not app.is_file():
        raise CLIError('KLayout application is missing')
    app = str(app.resolve())
    tools = validate_manifest()['tools']
    pin = tools['klayout']['application']
    if pin is None:
        raise CLIError('No pinned KLayout application is available')
    version = lvs_invoke('LVS KLayout version probe', [app, '-b', '-v'], timeout)
    match = re.fullmatch(r'KLayout\s+(\d+\.\d+\.\d+)\s*', version.stdout)
    if not match:
        raise CLIError('Unrecognized KLayout application version')
    try:
        check_version(match[1], pin['version'])
    except ValueError:
        raise CLIError(f"KLayout version mismatch: expected {pin['version']}, got {match[1]}") from None
    try:
        with report.open('w'):
            pass
        report.unlink()
    except OSError:
        raise CLIError('Report is not writable') from None
    # Never execute from a shared report-directory cache: source audit and
    # application reads must occur inside one private, invocation-owned tree.
    with tempfile.TemporaryDirectory(prefix='zpdk45-lvs-') as directory:
        script = (deck(Path(directory), kit/'tech', routed=routed_input is not None)
                  if kit is not None else deck(Path(directory)))
        native = Path(directory) / 'reference.native'
        command = [app, '-b', '-r', str(script), '-rd', f'input={layout}',
                   '-rd', f'reference_native={native}', '-rd', f'report={report}']
        helper = script.with_name('zpdk45_reference.py')
        if public is None:
            prepare_reference(helper, source, native, tools, timeout=timeout)
        else:
            prepare_reference(helper, source, native, tools, public, timeout=timeout)
            command.extend(['-rd', 'mixed=true'])
        if routed_input is not None:
            command.extend(['-rd', f'routed_input={routed_input}'])
        result = lvs_invoke('LVS KLayout device extraction', command, timeout)
    if not report.is_file() or not report.stat().st_size:
        raise CLIError('KLayout did not write a nonempty fresh report')
    warn_extracted_polyres(report)
    code = outcome(result.stdout, mixed=public is not None or routed_input is not None)
    print(lvs_message('match' if code == 0 else 'mismatch'))
    return code


def lvs_message(status):
    return f'LVS: {status} (connectivity and drawn device parameters)'


def _read_netlist_text(path):
    """Preserve physical line endings for the netlist parser."""
    try:
        with Path(path).open(encoding='utf-8', newline='') as stream:
            return stream.read()
    except (OSError, UnicodeDecodeError):
        raise CLIError(INVALID_LVS_SOURCE) from None


def parse_netlist(netlist, cell, kit):
    netlist_ref = netlist_parser()
    root = comparison_kit(kit) or ROOT
    try:
        text = _read_netlist_text(netlist)
        with technology_diagnostic(root):
            warn_polyres_schematic(text)
            spec, ignored = netlist_ref.parse_hierarchical(text, cell, root, kit=kit)
    except ValueError as error:
        raise CLIError(str(error)) from None
    for line in ignored:
        # Print the ignored card kind only: include paths may be private.
        print('Ignored external card: '+line.split()[0].lower(), file=sys.stderr)
    return netlist_ref.dumps(spec)


def lvs_batch_setup(work, tools, *, kit, timeout):
    selected = comparison_kit(kit)
    script = deck(work, selected/'tech') if selected is not None else deck(work)
    helper = script.with_name('zpdk45_reference.py')

    def prepare(entry, case):
        source, native = case/'reference.json', case/'reference.native'
        source.write_text(parse_netlist(entry['netlist'], entry['cell'], kit))
        reference(source, kit=selected)
        prepare_reference(helper, source, native, tools, timeout=timeout)
        return native

    def verify(report, failed, stdout, _stderr):
        if failed:
            raise CLIError('KLayout application failed')
        if not report.is_file() or not report.stat().st_size:
            raise CLIError('KLayout did not write a nonempty fresh report')
        warn_extracted_polyres(report)
        code = outcome(stdout)
        return code, 'mismatch' if code else 'match'

    return script, prepare, verify


def _extraction_nodes(text):
    """Read the persisted KLayout text grammar (as the project report reader does)."""
    if not text.startswith('#%lvsdb-klayout\n'):
        raise ValueError('INVALID_EXTRACTION_HEADER')
    tokens = re.findall(r"\s+|\#[^\n]*|'(?:\\.|[^'\\])*'|[^\s()'#]+\(|[()]|[^\s()'#]+", text)
    if ''.join(tokens) != text:
        raise ValueError('INVALID_EXTRACTION_SYNTAX')
    tokens = [t for t in tokens if not t.isspace() and not t.startswith('#')]
    index = 0
    def group(nested=False):
        nonlocal index
        values = []
        while index < len(tokens):
            token = tokens[index]; index += 1
            if token == ')':
                if not nested:
                    raise ValueError('INVALID_EXTRACTION_SYNTAX')
                return values
            if token == '(':
                values.append(('', group(True)))
            elif token.endswith('('):
                values.append((token[:-1], group(True)))
            else:
                if token.startswith("'"):
                    if '\\' in token:
                        raise ValueError('ESCAPED_EXTRACTION_IDENTIFIER')
                    token = token[1:-1]
                values.append(token)
        if nested:
            raise ValueError('TRUNCATED_EXTRACTION')
        return values
    return group()


def spice_mos(name, nodes, model, values, exact_nm, maximum):
    """Serialize a parallel count as contract-sized MOS instances."""
    w, length = exact_nm(values['W']*values['NF']), exact_nm(values['L'])
    fields = (*nodes, model, 'W='+w+'n', 'L='+length+'n', 'NF='+str(values['NF']))
    multiplicity = int(values['M'])
    for offset in range(0, multiplicity, maximum):
        instance = name if offset == 0 else f'{name}_{offset}'
        yield ' '.join((instance, *fields, 'M='+str(min(maximum, multiplicity-offset))))


def extracted_spice(path, cell, *, kit=None, include_io=False):
    """Write only layout-side MOS, retaining DBU lengths, NF, M and terminal roles.

    This is independent of the database comparison verdict and reference side.
    Only flat MOS extraction is supported. All device ranges use the unchanged
    generated contract validator; no expected devices are used as writer input.
    """
    from fractions import Fraction
    from generators.klayout import netlist_ref
    def rows(values, tag):
        return [v for item in values if isinstance(item, tuple) for k, v in [item] if k == tag]
    def one(values, tag):
        found = rows(values, tag)
        if len(found) != 1:
            raise ValueError('MISSING_OR_DUPLICATE_EXTRACTION_'+tag.upper())
        return found[0]
    root = kit or ROOT
    nodes = _extraction_nodes(Path(path).read_text())
    layout = one(nodes, 'layout')
    if one(layout, 'top') != [cell] or not netlist_ref.IDENT.fullmatch(cell):
        raise ValueError('EXTRACTION_TOP_DIFFERS')
    lvs = generator()
    with technology_diagnostic(root):
        tech = lvs.load_tech(root/'tech')
        spec = lvs.mos_specification(tech, include_io=include_io)
    per_instance_m = tech['kit_version'] >= (6, 0)
    unit, = one(layout, 'unit')
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', unit) or Fraction(unit)*1000 != Fraction(spec['dbu_nm']):
        raise ValueError('EXTRACTION_DBU_DIFFERS')
    circuit = one(layout, 'circuit')
    if not circuit or circuit[0] != cell:
        raise ValueError('EXTRACTION_CIRCUIT_DIFFERS')
    if any(not isinstance(v, tuple) or v[0] not in ('rect','net','pin','device') for v in circuit[1:]):
        raise ValueError('NONFLAT_EXTRACTION')
    net_ids = set()
    for net in rows(circuit, 'net'):
        if not net or not re.fullmatch(r'[1-9][0-9]*', net[0]) or net[0] in net_ids:
            raise ValueError('DUPLICATE_OR_INVALID_EXTRACTION_NET')
        net_ids.add(net[0])
    pins = []
    nets = {}
    for pin in rows(circuit, 'pin'):
        name, = one(pin, 'name')
        if pin[0] not in net_ids or not netlist_ref.IDENT.fullmatch(name) or name in pins:
            raise ValueError('DUPLICATE_OR_INVALID_EXTRACTION_PORT')
        if pin[0] in nets:
            raise ValueError('ALIASED_EXTRACTION_PORT')
        nets[pin[0]] = name
        pins.append(name)
    reserved = {name.lower() for name in pins}
    for net_id in sorted(net_ids - nets.keys()):
        base = name = 'N' + net_id
        suffix = 0
        while name.lower() in reserved:
            name = f'{base}_{suffix}'
            suffix += 1
        nets[net_id] = name
        reserved.add(name.lower())
    if not pins or len({n.lower() for n in nets.values()}) != len(nets):
        raise ValueError('EMPTY_OR_COLLIDING_EXTRACTION_PORTS')
    helper = netlist_ref.namespace(root)
    exact_nm = helper['exact_nm']
    declarations = []
    supported = spec['devices']
    for name, contract in supported.items():
        declarations.append('.model '+name+' '+('nmos' if contract['well']=='pwell' else 'pmos'))
    lines = ['* Written from the layout side of a KLayout LVS database', '.subckt '+cell+' '+' '.join(pins)]
    header_lines = len(lines)
    seen = set()
    devices = rows(circuit, 'device')
    if not devices:
        raise ValueError('EMPTY_EXTRACTION')
    if include_io:
        classes = set()
        for record in rows(layout, 'class'):
            model = record[0]
            if model not in supported or model in classes:
                raise ValueError('DUPLICATE_OR_UNSUPPORTED_EXTRACTION_CLASS')
            contract = supported[model]
            if ([p[0] for p in rows(record, 'param')] != contract['class_parameters'] or
                    rows(record, 'terminal') != [[role] for role in contract['terminals']]):
                raise ValueError('EXTRACTION_CLASS_FIELDS')
            classes.add(model)
        if classes != {device[1] for device in devices}:
            raise ValueError('EXTRACTION_CLASS_INVENTORY')
        names = [tuple(one(device, 'name')) for device in devices]
        if len(set(names)) != len(names) or any(len(name) != 1 or not netlist_ref.IDENT.fullmatch(name[0])
                                               for name in names):
            raise ValueError('DUPLICATE_OR_INVALID_EXTRACTED_DEVICE_NAME')
    for device in devices:
        identifier, model = device[:2]
        if not re.fullmatch(r'[1-9][0-9]*', identifier) or identifier in seen or model not in supported:
            raise ValueError('DUPLICATE_OR_UNSUPPORTED_EXTRACTED_DEVICE')
        seen.add(identifier)
        contract = supported[model]
        params = rows(device, 'param'); terminals = rows(device, 'terminal')
        if (len(params) != len(contract['class_parameters']) or
                {p[0] for p in params} != set(contract['class_parameters']) or
                len(terminals) != len(contract['terminals']) or
                {t[0] for t in terminals} != set(contract['terminals'])):
            raise ValueError('EXTRACTION_DEVICE_FIELDS')
        if any(not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?', value, re.I)
               for _, value in params):
            raise ValueError('EXTRACTION_PARAMETER_FORMAT')
        values = {key: Fraction(value) for key, value in params}
        for key, value in values.items():
            bounds = contract['parameters'][key]
            merged_m = per_instance_m and key == 'M' and 'body_tap' not in contract
            if (value.denominator != 1 or value % bounds['grid'] or
                    value < bounds['min'] or (not merged_m and value > bounds['max']) or
                    ('values' in bounds and value not in bounds['values'])):
                if 'body_tap' in contract and key in ('NF', 'M'):
                    raise ValueError('EXTRACTION_PARAMETER_RANGE: '+key)
                raise ValueError('EXTRACTION_PARAMETER_RANGE')
        terminal_nets = {k:nets[v] for k,v in terminals}
        lines.extend(spice_mos('M'+identifier, (terminal_nets[t] for t in contract['terminals']),
                              model, values, exact_nm, contract['parameters']['M']['max']))
    written = len(lines) - header_lines
    lines += ['.ends '+cell, '']
    body = '\n'.join(lines)
    with technology_diagnostic(root):
        parsed, _ = netlist_ref.parse(body, cell, root)
    if len(parsed['devices']) != written:
        raise ValueError('EXTRACTION_WRITER_COUNT')
    return '\n'.join(declarations)+'\n'+body


def scalar_port_map(reference_ports, layout_ports):
    """Require a bijection, including every bus bit exactly once on both sides."""
    from generators.klayout import netlist_ref
    reference_ports, layout_ports = list(reference_ports), list(layout_ports)
    if (not reference_ports or len(set(reference_ports)) != len(reference_ports) or
            len(set(layout_ports)) != len(layout_ports) or set(reference_ports) != set(layout_ports)):
        raise ValueError('MISSING_OR_DUPLICATE_BUS_PORT')
    mapping = {}
    for name in reference_ports:
        if netlist_ref.IDENT.fullmatch(name):
            mapping[name] = name
        elif re.fullmatch(r'[A-Za-z_$][A-Za-z0-9_$/]*\[\d+\]', name):
            mapping[name] = 'B'+name.encode('utf-8').hex()
        else:
            raise ValueError('INVALID_BUS_PORT')
    if len({n.lower() for n in mapping.values()}) != len(mapping):
        raise ValueError('SCALAR_PORT_COLLISION')
    return mapping


def routed_reference(verilog, cell_cdls, cell):
    """Build the routed CDL using the same parser and supply rules as plain CDL."""
    from generators.klayout.cdl_builder import build_with_port_map

    return build_with_port_map(verilog, cell_cdls, cell,
                               scalarize=lambda names: scalar_port_map(names, names))


# The reader body is the validated implementation; the check harness
# imports it too, so checks and the public command use the same parser.
ORDERED_RECORD = 'ZPDK45 ordered MOS: '


def read_netgen_report(raw, cell, *, native=False, expect_ordered=False):
    """Read one pinned comparison and the ordered verdict, when published."""
    text=raw.decode('utf-8',errors='strict')
    ordered = None
    if ORDERED_RECORD in text:
        if native or text.count(ORDERED_RECORD) != 1:
            raise ValueError('INVALID_ORDERED_RECORD')
        text, record = text.split(ORDERED_RECORD)
        if not text.endswith('\n') or record not in ('MATCH\n', 'MISMATCH\n'):
            raise ValueError('INVALID_ORDERED_RECORD')
        ordered = record == 'MATCH\n'
    ordered_comparison = ordered is not None or (native and expect_ordered)
    marker='Final result: '
    summaries = (len(re.findall(r'^Subcircuit summary:$', text, re.M)) if ordered_comparison
                 else text.count('Subcircuit summary:\n'))
    if text.count(marker)!=1 or summaries != 1:
        raise ValueError('MISSING_OR_AMBIGUOUS_COMPARISON')
    prefix,final=text.split(marker)
    # The final record must begin its own line, never trail other text.
    if prefix and not prefix.endswith('\n'):
        raise ValueError('MISSING_OR_AMBIGUOUS_COMPARISON')
    # Every line that carries a record label is validated; a malformed line is
    # never skipped just because it fails the exact record syntax.
    labelled = lambda label: [ln for ln in prefix.split('\n') if re.search(label, ln)]
    if ordered_comparison:
        circuit_pair = r'^Circuit 1: (\S+)[ \t]*\|Circuit 2: (\S+)[ \t\r]*$'
        headings = (r'^((?:NET mismatches: Class fragments follow \(with fanout counts\):|'
                    r'DEVICE mismatches: Class fragments follow \(with node fanout counts\):|'
                    r'Subcircuit pins:)\n)')
        sections = re.split(headings, prefix, flags=re.M)
        if len(sections[1::2]) != len(set(sections[1::2])):
            raise ValueError('MISSING_OR_AMBIGUOUS_COMPARISON')
        for section in sections[::2]:
            pairs = re.findall(circuit_pair, section, re.M)
            if pairs != [(cell, cell)] or len(re.findall(r'^Circuit 1:', section, re.M)) != 1:
                raise ValueError('COMPARISON_TOP_DIFFERS')
    else:
        circuit_pair = r'^Circuit 1: (\S+)\s*\|Circuit 2: (\S+)\s*$'
        pairs = re.findall(circuit_pair, prefix, re.M)
        if not pairs or any(pair != (cell, cell) for pair in pairs):
            raise ValueError('COMPARISON_TOP_DIFFERS')
        for title in labelled(r'Circuit\s*[12]\s*:'):
            title_match = re.fullmatch(circuit_pair, title)
            if not title_match or title_match.groups() != (cell, cell):
                raise ValueError('COMPARISON_TOP_DIFFERS')
    lines=labelled(r'(?i:Number\s+of\s+devices)')
    counts=re.findall(r'^Number of devices: (\d+)( \*\*Mismatch\*\*)?[ \t\r]*'
                      r'\|Number of devices: (\d+)( \*\*Mismatch\*\*)?[ \t\r]*$',prefix,re.M)
    if len(lines)!=1 or len(counts)!=1:
        raise ValueError('MISSING_OR_AMBIGUOUS_DEVICE_COUNTS')
    left,decoration_left,right,decoration_right=counts[0]
    left,right=int(left),int(right)
    if decoration_left!=decoration_right:
        raise ValueError('INVALID_DEVICE_COUNT_DECORATION')
    if not left or not right:
        raise ValueError('EMPTY_COMPARISON')
    if final=='Circuits match uniquely.\n.\n':
        # Netgen states a unique match, or a plural symmetry count for interchangeable
        # internal nets. Exactly one such statement may appear, never both.
        # Every line naming a netlist match is a candidate and must be that one statement.
        statements = labelled(r'(?i:Netlists\s+match)')
        plural = r'with ([2-9]|[1-9][0-9]+) symmetries'
        singular = r'with 1 symmetry'
        allowed = r'(?:uniquely|' + singular + '|' + plural + ')'
        unique_or_ordered = len(statements) == 1 and bool(
            re.fullmatch(r'Netlists match ' + allowed + r'\.', statements[0]))
        # The core path treats `1 symmetry` like a plural count; the ordered path keeps its own rule.
        counted = plural if ordered_comparison else '(?:' + singular + '|' + plural + ')'
        symmetric = len(statements) == 1 and bool(re.fullmatch(r'Netlists match ' + counted + r'\.', statements[0]))
        # Sections: the summary, then at most one pin table that has its own title pair.
        pin_heading = r'^Subcircuit pins:\n'
        parts = re.split(pin_heading, prefix, flags=re.M)
        title = re.compile(r'Circuit 1: (\S+)[ \t]*\|Circuit 2: (\S+)[ \t\r]*')
        pin_lines = parts[1].split('\n') if len(parts) == 2 else []
        if len(parts) > 2 or len(labelled(r'(?i:Subcircuit\s+pins)')) != len(parts) - 1:
            raise ValueError('MISSING_OR_AMBIGUOUS_COMPARISON')
        for index, section in enumerate(parts):
            titled = [ln for ln in section.split('\n') if re.search(r'Circuit\s*[12]\s*:', ln)]
            found = title.fullmatch(titled[0]) if len(titled) == 1 else None
            if not found or found.groups() != (cell, cell) or (index and titled != pin_lines[:1]):
                raise ValueError('COMPARISON_TOP_DIFFERS')
        # Native pin-table rows pair two names, never a failure record; names stay data.
        pin_row = re.compile(r'(\S+)[ \t]*\|(\S+)[ \t\r]*')
        rule = re.compile(r'-+(?:\|-+)?[ \t\r]*')
        pin_equivalent, equivalence = 'Cell pin lists are equivalent.', f'Device classes {cell} and {cell} are equivalent.'
        rows = []
        for line in pin_lines[1:]:
            if line == pin_equivalent:
                break
            if line and not rule.fullmatch(line):
                paired = pin_row.fullmatch(line)
                # Netgen compares pin names case-insensitively; a crossed row is a mismatch.
                if not paired or paired[1].casefold() != paired[2].casefold():
                    raise ValueError('CONTRADICTORY_MATCH')
                rows.append(line)
        # Every line naming either equivalence must be the exact standalone statement, once.
        verdicts = labelled(r'(?i:pin\s+lists|device\s+classes)')
        # Every paired net count that is present must be well formed, equal and positive.
        net_count = (r'Number of nets: (\d+)( \*\*Mismatch\*\*)?[ \t\r]*'
                     r'\|Number of nets: (\d+)( \*\*Mismatch\*\*)?[ \t\r]*')
        net_lines = labelled(r'(?i:Number\s+of\s+nets)')
        for net_line in net_lines:
            net_match = re.fullmatch(net_count, net_line)
            if not net_match or int(net_match[1]) != int(net_match[3]) or not int(net_match[1]):
                raise ValueError('CONTRADICTORY_MATCH')
        if (len(net_lines) > 1 or re.search(r'(?i)Number\s+of\s+nets', ''.join(parts[1:])) or
                sorted(verdicts) != sorted([pin_equivalent, equivalence]) or
                (pin_lines and not {pin_equivalent, equivalence} <= set(pin_lines)) or
                (symmetric and (len(net_lines) != 1 or not pin_lines or not rows))):
            raise ValueError('CONTRADICTORY_MATCH')
        # Failure records of the pinned Netgen; the multi-word phrases cannot be cell or net names.
        errors = (r'property errors|do not match|does not match|failed pin|^(?:NET|DEVICE) mismatches:|'
                  r'\*\*Mismatch\*\*|\*\*\* MISMATCH \*\*\*|port errors|failed matching|no matching |altered to match|'
                  r'has no property match|has no match|no match in circuit|Mismatch: Circuit|mismatched instances|'
                  r'no pin, node is|match locally but not globally|subcells failed to match|different length|'
                  r'cannot match pins|circuit[12](?::| instance)|property type mismatch|pin count mismatch|'
                  r'list mismatch|circuits? match')
        # Exclude the validated titles, the exact equivalence lines, pin-table rows and disconnected-node cell fields.
        diagnostics = '\n'.join([parts[0]] + [ln for ln in pin_lines[1:] if ln not in rows])
        diagnostics = re.sub(r'^' + title.pattern + '$', '', diagnostics, flags=re.M)
        diagnostics = re.sub('^(?:' + re.escape(equivalence) + '|' + re.escape(pin_equivalent) + ')$', '', diagnostics, flags=re.M)
        # Disconnected nodes are plain data, but the same names (case-insensitively) must appear on both sides.
        disconnected = [sorted(n.casefold() for n in re.findall(
            r'^Cell ' + re.escape(cell) + rf' \({side}\) disconnected node: (\S+)[ \t\r]*$', diagnostics, re.M))
            for side in '01']
        stray = [ln for ln in diagnostics.split('\n') if re.search(r'(?i)disconnected\s+node', ln) and not re.fullmatch(
            r'Cell ' + re.escape(cell) + r' \([01]\) disconnected node: \S+[ \t\r]*', ln)]
        diagnostics = re.sub(r'^Cell ' + re.escape(cell) + r'(?= \([01]\) disconnected node: )',
                             'Cell', diagnostics, flags=re.M)
        if (left!=right or not unique_or_ordered or disconnected[0] != disconnected[1] or stray or
                re.search(errors, diagnostics, re.I | re.M)):
            raise ValueError('CONTRADICTORY_MATCH')
        matched=True
    elif final in ('Top level cell failed pin matching.\n',
                   'Netlists do not match.\nPort matching may fail to disambiguate symmetries.\n',
                   'Circuits match uniquely.\nProperty errors were found.\n\n'
                   'The following cells had property errors:\n '+cell+'\n'):
        matched=False
    else:
        raise ValueError('TRUNCATED_OR_UNKNOWN_FINAL_RECORD')
    if decoration_left and left==right:
        raise ValueError('CONTRADICTORY_MATCH' if matched else 'INVALID_DEVICE_COUNT_DECORATION')
    result = dict(matches=matched, layout_mos=left, reference_mos=right)
    if ordered is not None:
        result.update(matches=matched and ordered, ordered_matches=ordered)
    return result


def ordered_mos_match(layout, reference, ports, io_classes):
    """Compare DBU device tuples under a single, port-anchored net bijection."""
    def graph(rows, pins):
        colors = {('net', name): ('port', name) for name in pins}
        edges = defaultdict(list)
        for index, (kind, w, length, nf, m, d, g, s, b) in enumerate(rows):
            device = ('device', index)
            colors[device] = (kind, w, length, nf, m)
            roles = ('D', 'G', 'S', 'B') if kind in io_classes else ('DS', 'G', 'DS', 'B')
            for name, role in zip((d, g, s, b), roles):
                net = ('net', name)
                colors.setdefault(net, ('internal',))
                edges[device].append((role, net))
                edges[net].append((role, device))
        return colors, edges

    if set(ports[0]) != set(ports[1]):
        return False
    left, left_edges = graph(layout, ports[0])
    right, right_edges = graph(reference, ports[1])

    def classify(left, right):
        # Assign the same color to the same signature on both sides.
        palette = {}
        return tuple({node: palette.setdefault(sig, len(palette)) for node, sig in colors.items()}
                     for colors in (left, right))

    def refine(colors, edges):
        return {node: (color, tuple(sorted((role, colors[neighbor]) for role, neighbor in edges[node])))
                for node, color in colors.items()}

    pending = [classify(left, right)]
    while pending:
        left, right = pending.pop()
        while Counter(left.values()) == Counter(right.values()):
            next_left, next_right = classify(refine(left, left_edges), refine(right, right_edges))
            if Counter(next_left.values()) != Counter(next_right.values()):
                break
            if len(set(next_left.values())) != len(set(left.values())):
                left, right = next_left, next_right
                continue
            # The partition is stable. Individualize one of the still
            # interchangeable nets and explore its possible partners.
            buckets = defaultdict(list)
            for node, color in left.items():
                if node[0] == 'net':
                    buckets[color].append(node)
            ambiguous = [nodes for nodes in buckets.values() if len(nodes) > 1]
            if not ambiguous:
                return True
            node = min(ambiguous, key=len)[0]
            unique = max(left.values()) + 1
            for partner, color in right.items():
                if color == left[node]:
                    pending.append((left | {node: unique}, right | {partner: unique}))
            break
    return False


def ordered_spice_devices(spice, cell, kit):
    """Recover exact tuples from the validated MOS decks sent to Netgen."""
    from generators.klayout import netlist_ref

    body = '\n'.join(line for line in spice.splitlines() if not line.startswith('.model '))
    spec, _ = netlist_ref.parse(body, cell, kit)
    helper = netlist_ref.namespace(kit)
    rows = []
    for device, values in helper['combined_reference_devices'](spec):
        rows.append((device['device'], *(values[key] for key in ('W', 'L', 'NF', 'M')),
                     *(device['terminals'][key] for key in 'DGSB')))
    ports = next(line.split()[2:] for line in body.splitlines() if line.startswith('.subckt '))
    return rows, ports

def scalar_cdl(text):
    """Fold continuation cards and encode bus bits for the reference parser."""
    lines, cards = [], []
    for raw in text.splitlines(keepends=True):
        line = raw.lstrip()
        if line.startswith('+'):
            if not cards:
                raise ValueError('ORPHAN_CONTINUATION')
            index = cards[-1]
            card = lines[index].rstrip('\r\n')
            lines[index] = card + ' ' + line[1:].strip() + lines[index][len(card):]
        else:
            if line and not line.startswith('*'):
                cards.append(len(lines))
            lines.append(raw)

    bus = re.compile(r'[A-Za-z_$][A-Za-z0-9_$/]*\[\d+\]')
    literals, encoded = set(), set()
    for index in cards:
        card = lines[index]
        start = copied = 0
        quote, parts = '', []
        for end, char in enumerate(card + ' '):
            if quote:
                quote = '' if char == quote else quote
            elif end == start and char in "'\"":
                quote = char
            elif char == '=':  # All net names precede the parameter tail.
                break
            elif char.isspace():
                token = card[start:end]
                if bus.fullmatch(token):
                    name = 'B' + token.lower().encode('utf-8').hex()
                    encoded.add(name.lower())
                    parts.extend((card[copied:start], name))
                    copied = end
                literals.add(token.lower())
                start = end + 1
        lines[index] = ''.join(parts) + card[copied:]
    if encoded & literals:
        raise ValueError('SCALAR_PORT_COLLISION')
    return ''.join(lines)


def mixed_reference(text, cell, *, kit=None):
    """Resolve top wiring by its CDL spelling; only descendant nets are private."""
    from generators.klayout import netlist_ref
    root = comparison_kit(kit) or ROOT
    # Positional expansion checks recursion, node counts and unsupported cards.
    # Child-local names (including CDL bus bits) are already scoped by flatten.
    flat, ignored = netlist_ref.flatten(text, cell, root, kit=kit)
    definitions, _ = netlist_ref.subcircuits(text, root, kit=kit)
    _, ports, body = definitions[cell.lower()]
    wires, seen = list(ports), {p.lower() for p in ports}
    for words in body:
        if words[0][0].lower() == 'm':
            nodes = words[1:5]
        else:
            end = next((i for i, word in enumerate(words) if '=' in word), len(words))
            nodes = words[1:end-1]
        for node in nodes:
            if node.lower() not in seen:
                seen.add(node.lower())
                wires.append(node)
    # flatten keeps each top wire's first spelling on device terminals, so the
    # public label is that spelling (bus bits scalarized like the reference).
    # This also validates names and bus-bit/scalar collisions on every top wire.
    public = scalar_port_map(wires, wires)
    # Only node positions are renamed; the circuit name is a separate namespace.
    folded, cards = {k.lower(): v for k, v in public.items()}, []
    for card in flat.splitlines():
        words = card.split()
        end = next((i for i, word in enumerate(words) if '=' in word), len(words))
        first, last = (2, len(words)) if words[0] == '.subckt' else (1, 5 if words[0][0] == 'M' else end-1)
        if words[0] != '.ends':
            words[first:last] = [folded.get(node.lower(), node) for node in words[first:last]]
        cards.append(' '.join(words))
    spec, _ = netlist_ref.parse('\n'.join(cards) + '\n', cell, root, kit=kit)
    present = {name for name, in spec['expected_nets']}
    # A wire to unused formal pins still needs a distinct physical label.
    spec['expected_nets'].extend([name] for name in public.values() if name not in present)
    return spec, public, ignored


def netgen_reference_spice(text, cell, *, kit=None):
    """Flatten validated hierarchical CDL, with contract terminal order and units."""
    from generators.klayout import netlist_ref
    root = kit or ROOT
    # Strip inline comments before joining continuation cards so a comment
    # on one physical line cannot consume the rest of the logical card.
    text = scalar_cdl('\n'.join(netlist_ref.logical_lines(text)) + '\n')
    definitions, ignored = netlist_ref.subcircuits(text, root, kit=kit)
    if ignored:
        raise ValueError('EXTERNAL_ROUTED_REFERENCE_CARD')
    spec, _ = netlist_ref.parse_hierarchical(text, cell, root, kit=kit)
    ports = definitions[cell.lower()][1]
    helper = netlist_ref.namespace(root)
    devices = helper['combined_reference_devices'](spec)
    lvs = generator()
    tech = lvs.load_tech(root/'tech')
    io_enabled = lvs.routed_io_enabled(kit)
    for device in spec['devices']:
        model = device['device']
        if model in tech.get('io_devices', {}) and not io_enabled:
            # Only a class from the selected contracts can reach the diagnostic.
            raise CLIError('ROUTED_UNSUPPORTED_THICK_OXIDE_IO: '+model)
    if not devices:
        raise ValueError('EMPTY_ROUTED_REFERENCE')
    models = lvs.mos_specification(tech, include_io=io_enabled)['devices']
    if cell.lower() in models:
        raise ValueError('AMBIGUOUS_ROUTED_TOP')
    # Declare the additional classes in the written CDL only when used in it.
    used = {device['device'] for device, _ in devices}
    lines = ['.model '+name+' '+('nmos' if contract['well']=='pwell' else 'pmos')
             for name, contract in models.items() if 'body_tap' not in contract or name in used]
    lines.append('.subckt '+cell+' '+' '.join(ports))
    for index,(device,values) in enumerate(devices):
        model = device['device']
        if model not in models:
            raise ValueError('ROUTED_MODE_MOS_ONLY')
        contract = models[model]
        lines.extend(spice_mos('M'+str(index), (device['terminals'][t] for t in contract['terminals']),
                              model, values, helper['exact_nm'], contract['parameters']['M']['max']))
    return '\n'.join(lines+['.ends '+cell,'']), ports


ROUTED_NORMALIZER = r'''
import importlib.metadata,json,sys
source,target,identity,*extra=sys.argv[1:]
from pathlib import Path
casefold_buses = bool(extra and extra[-1] == '--casefold-buses')
if casefold_buses:
    extra.pop()
policy = json.loads(extra[1]) if extra and extra[0] == '--routed' else None
public = set(json.loads(Path(extra[0]).read_text())) if extra and policy is None else None
expected=json.loads(identity)
if '.'.join(sys.version.split()[0].split('.')[:2])!=expected['python'] or importlib.metadata.version('klayout')!=expected['klayout']:
    raise ValueError('ROUTED_WHEEL_IDENTITY')
import klayout.db as db
layout=db.Layout();layout.read(source)
if len(layout.top_cells())!=1:raise ValueError('EXPECTED_ONE_LAYOUT_TOP')
original=layout.top_cells()[0]
if policy is not None:
    marker = layout.find_layer(*policy['marker'])
    marked = marker is not None and any(not cell.shapes(marker).is_empty() for cell in layout.each_cell())
    if marked and not policy['enabled']:
        print('ZPDK45_ROUTED_IO_UNAVAILABLE')
        sys.exit(0)
    if marked:
        drawings = {tuple(pair) for pair in policy['drawings']}
        labels = {tuple(pair) for pair in policy['labels']}
        grid = policy['grid']
        for cell in layout.each_cell():
            for instance in cell.each_inst():
                trans = instance.cplx_trans
                if (trans.mag != 1 or trans.angle % 90 or trans.disp.x % grid or trans.disp.y % grid
                        or (instance.is_regular_array() and
                            any(value % grid for vector in (instance.a, instance.b)
                                for value in (vector.x, vector.y)))):
                    raise ValueError('UNSUPPORTED_ROUTED_IO_PLACEMENT')
            for index in layout.layer_indexes():
                layer = layout.get_info(index)
                pair = layer.layer, layer.datatype
                for shape in cell.shapes(index).each():
                    if shape.is_text() and pair in labels:
                        continue
                    if pair not in drawings or not (shape.is_box() or shape.is_polygon() or shape.is_path()):
                        raise ValueError('UNSUPPORTED_ROUTED_IO_LAYER_OR_SHAPE')
                    polygon = shape.polygon
                    contours = [polygon.each_point_hull(),
                                *(polygon.each_point_hole(i) for i in range(polygon.holes()))]
                    if (not polygon.is_rectilinear() or polygon.area() == 0 or
                            any(p.x % grid or p.y % grid for contour in contours for p in contour)):
                        raise ValueError('UNSUPPORTED_ROUTED_IO_GEOMETRY')
flat=db.Layout();flat.dbu=layout.dbu
top=flat.create_cell(original.name);top.copy_tree(original)
# Public labels are drawn in the top cell. Subcell pin text is local to the
# cell and must not become a public net name when hierarchy is flattened.
for cell in flat.each_cell():
    if cell.cell_index()==top.cell_index():continue
    for layer in flat.layer_indexes():
        for shape in list(cell.shapes(layer).each()):
            if shape.is_text():shape.delete()
top.flatten(True)
import re
for layer in flat.layer_indexes():
    for shape in list(top.shapes(layer).each()):
        if shape.is_text():
            text=shape.text
            if public is not None:
                if text.string not in public:
                    shape.delete()
            elif re.fullmatch(r'[A-Za-z_$][A-Za-z0-9_$/]*\[\d+\]',text.string):
                label = text.string.lower() if casefold_buses else text.string
                text.string='B'+label.encode('utf-8').hex()
                shape.text=text
options=db.SaveLayoutOptions();options.gds2_write_timestamps=False
flat.write(target,options)
if policy is not None:
    print('ZPDK45_ROUTED_IO_MARKED' if marked else 'ZPDK45_ROUTED_IO_UNMARKED')
'''


def run_mixed(layout, source, report, application, cell, *, kit=None, timeout=None):
    layout, source, report = (Path(p).resolve() for p in (layout, source, report))
    if report_aliases_input(report, layout) or report_aliases_input(report, source):
        raise CLIError('Report must differ from layout and reference')
    if not layout.is_file() or not source.is_file():
        raise CLIError('Mixed layout or netlist is missing')
    netlist_ref = netlist_parser()
    try:
        if kit is None:
            kit = selected_kit()
        text = _read_netlist_text(source)
        with technology_diagnostic(comparison_kit(kit) or ROOT):
            warn_polyres_schematic(text)
            spec, public, ignored = mixed_reference(text, cell, kit=kit)
    except ValueError as error:
        raise CLIError(str(error)) from None
    for line in ignored:
        print('Ignored external card: '+line.split()[0].lower(), file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix='zpdk45-mixed-') as directory:
        work = Path(directory)
        names = work/'public.json'
        names.write_text(json.dumps(public))
        normalized = work/'layout.gds'
        tools = validate_manifest()['tools']
        identity = json.dumps(dict(python=tools['python']['version'], klayout=tools['klayout']['version']))
        lvs_invoke('LVS layout normalization', [tool_executable('python'), '-I', '-c', ROUTED_NORMALIZER,
                   str(layout), str(normalized), identity, str(names)], timeout)
        reference_json = work/'reference.json'
        reference_json.write_text(netlist_ref.dumps(spec))
        return run(normalized, reference_json, report, application, public=names, kit=comparison_kit(kit), timeout=timeout)


def routed_layout_policy(tech, enabled, *, prototype=False):
    lvs = generator()
    layers, conductors, cuts, _edges, _taps = lvs.specification(tech)
    selected = lvs.excluded_markers(tech)
    if selected:
        marker, = selected
    else:
        # Detect the known marker so an older installed kit can refuse it.
        marker = lvs.release.read(ROOT/'tech/thkox.json')['marker']
        layers[marker] = next(row for row in lvs.release.read(ROOT/'tech/layers.json')['layers']
                              if row['name'] == marker)

    def pair(name, purpose='drawing'):
        return layers[name]['gds_layer'], layers[name]['purposes'][purpose]

    wiring = set(conductors[:3] + cuts[:2])
    materials = set(tech['hvt.json']['markers'].values())
    for contract in (*tech['devices'].values(), *tech.get('io_devices', {}).values()):
        materials.update(contract['layers'])
    if prototype:
        wiring.update(conductors + cuts)
        materials.update(tech['res_poly']['layers'])
        for contract in tech['diodes'].values():
            materials.update(contract['layers'])
        materials.add('pad')
    # Standard cells use metal1 for rail pins and metal2 for signal pins.
    pin_layers = sorted(wiring) if prototype else ('metal1', 'metal2')
    extra_drawings = [pair(name, 'pin') for name in pin_layers
                      if 'pin' in layers[name]['purposes']]
    return dict(enabled=enabled, marker=pair(marker),
                grid=lvs.mos_specification(tech)['grid_dbu'],
                drawings=[pair(name) for name in sorted(wiring | materials)] + extra_drawings,
                labels=[pair('text'), *(pair(name, 'label') for name in sorted(wiring)
                                        if 'label' in layers[name]['purposes'])])


def routed_comparison(raw, cell, *, layout=None, reference=None, io_classes=()):
    """Return the complete report and the verdict to publish."""
    result = read_netgen_report(raw, cell, native=True, expect_ordered=layout is not None)
    if layout is not None:
        left, left_ports = layout
        right, right_ports = reference
        for count, devices in [(result['layout_mos'], left), (result['reference_mos'], right)]:
            if not sum(row[0] in io_classes for row in devices) <= count <= len(devices):
                raise ValueError('COMPARISON_DEVICE_COUNTS_DIFFER_FROM_EXTRACTION')
        ordered = ordered_mos_match(left, right, (left_ports, right_ports), io_classes)
        raw += (ORDERED_RECORD + ('MATCH' if ordered else 'MISMATCH') + '\n').encode()
        result.update(matches=result['matches'] and ordered, ordered_matches=ordered)
    return raw, result


def mos_classes(spice):
    return set(re.findall(r'^M\S+\s+(?:\S+\s+){4}(\S+)', spice, re.M))


def run_netgen(layout, source, report, application, cell, binary=None, setup=None, *, kit=None,
               timeout=None):
    """Compare flat layout extraction against hierarchical CDL through netgen."""
    import contextlib
    import io

    netlist_ref = netlist_parser()
    lvs = generator()
    layout, source, report = (Path(p).resolve() for p in (layout, source, report))
    if not cell or not netlist_ref.IDENT.fullmatch(cell):
        raise CLIError('Specify a valid --cell for routed LVS')
    default_kit = ROOT/'build/pdk'
    base_setup = 'libs.tech/klayout/lvs/zpdk45_setup.tcl'
    if kit is None:
        kit = selected_kit()
    explicit_setup = Path(setup).resolve() if setup else None
    if kit is None and explicit_setup in (None, default_kit/base_setup, default_kit/lvs.ROUTED_IO_SETUP):
        if (default_kit/'tech/kit.json').is_file():
            kit = default_kit
    root = kit or ROOT
    setup_path = (kit or default_kit)/base_setup
    installed_io_setup = (kit or default_kit)/lvs.ROUTED_IO_SETUP
    inputs = [layout, source, setup_path, installed_io_setup]
    if explicit_setup is not None:
        inputs.append(explicit_setup)
    if any(report_aliases_input(report, path) for path in inputs):
        raise CLIError('Report must differ from routed inputs')
    report.unlink(missing_ok=True)
    if explicit_setup is None and kit is not None and not setup_path.is_file():
        raise CLIError(f'Netgen setup is missing from the selected kit: {setup_path}')
    setup = explicit_setup or setup_path
    if not layout.is_file() or not source.is_file() or not setup.is_file():
        raise CLIError('Routed layout, CDL or netgen setup is missing')
    try:
        text = _read_netlist_text(source)
        with technology_diagnostic(root):
            warn_polyres_schematic(text)
            spice, ports = netgen_reference_spice(text, cell, kit=kit)
    except netlist_ref.LibrarySelectorInventoryError as error:
        raise CLIError(str(error)) from None
    except ValueError as error:
        # Reader diagnostics are fixed tokens; never echo arbitrary CDL text.
        if (re.fullmatch(r'[A-Z_]+(?:: [A-Z_/]+)?', str(error)) or
                str(error) in {'WRONG_NODE_COUNT: '+c['name'] for c in netlist_ref.contracts(root)}):
            raise CLIError(str(error)) from None
        raise CLIError('Invalid routed CDL or device parameters') from None
    except (KeyError,TypeError):
        raise CLIError('Invalid routed CDL or device parameters') from None
    with technology_diagnostic(root):
        from generators.klayout import pdk

        tech = lvs.load_tech(root/'tech')
        io_enabled = lvs.routed_io_enabled(kit)
        io_classes = tech.get('io_devices', {}).keys() if io_enabled else ()
        selected = netlist_ref.reference_kit_version(kit=kit)
        core_setup = pdk.netgen_setup(tech, selected=selected)
        io_setup = pdk.netgen_setup(tech, include_io=True, selected=selected) if io_enabled else None
    setup_text = setup.read_text()
    if setup_text != core_setup and setup_text != io_setup:
        raise CLIError('Netgen setup differs from the contract-generated setup')
    tools = validate_manifest()['tools']
    pin = tools['netgen']
    executable = Path(binary or pin['binary']).expanduser().resolve()
    try:
        probe = run_tool([str(executable), '-batch'], input='', capture_output=True, text=True,
                         timeout=timeout)
        if probe.returncode:
            detail = tool_interruption('LVS Netgen version probe', probe.returncode, probe.stderr)
            if detail:
                raise CLIError(detail)
        version = re.search(r'(?m)^Netgen\s+(\d+\.\d+\.\d+)\s+compiled\b', probe.stdout+probe.stderr)
        if probe.returncode or not version or version[1] != pin['version']:
            raise ValueError('identity')
    except (OSError, ValueError, subprocess.SubprocessError):
        raise CLIError('Pinned netgen version differs or could not run') from None
    with tempfile.TemporaryDirectory(prefix='zpdk45-routed-') as directory:
        directory = Path(directory)
        normalized = directory/'layout.gds'
        identity = json.dumps(dict(python=tools['python']['version'],klayout=tools['klayout']['version']))
        command = [tool_executable('python'), '-I', '-c', ROUTED_NORMALIZER, str(layout), str(normalized), identity]
        if kit is not None:
            command.extend(['--routed', json.dumps(routed_layout_policy(tech, io_enabled))])
        command.append('--casefold-buses')
        normalization = lvs_invoke('LVS layout normalization', command, timeout)
        marked = False
        if kit is not None:
            token = normalization.stdout.strip()
            if token == 'ZPDK45_ROUTED_IO_UNAVAILABLE':
                raise CLIError('ROUTED_UNSUPPORTED_THICK_OXIDE_IO_MASK')
            if token not in ('ZPDK45_ROUTED_IO_UNMARKED', 'ZPDK45_ROUTED_IO_MARKED'):
                raise CLIError('Invalid routed layout normalization result')
            marked = token == 'ZPDK45_ROUTED_IO_MARKED'
        with_io = marked or bool(set(io_classes) & mos_classes(spice))
        if with_io and explicit_setup is None:
            setup = installed_io_setup
        expected_setup = io_setup if with_io else core_setup
        if not setup.is_file() or setup.read_text() != expected_setup:
            raise CLIError('Netgen setup differs from the contract-generated setup for this layout and CDL')
        # Only the audited bytes may be executed, even if the kit is rebuilt.
        private_setup = directory/'setup.tcl'
        private_setup.write_text(expected_setup)
        reference_json = directory/'ports.json'
        reference_json.write_text(json.dumps(dict(schema_version=1,circuit=cell,expected_nets=[[p] for p in ports])))
        database = directory/'layout.lvsdb'
        # The original comparison is extraction transport only; its ports-only
        # reference intentionally has no devices. Its result is not reported.
        with contextlib.redirect_stdout(io.StringIO()):
            if kit is None:
                run(normalized, reference_json, database, application, timeout=timeout)
            else:
                run(normalized, reference_json, database, application, kit=kit,
                    routed_input=layout if marked else None, timeout=timeout)
        try:
            extracted = (extracted_spice(database, cell) if kit is None else
                         extracted_spice(database, cell, kit=kit, include_io=with_io))
        except (ValueError, KeyError, TypeError, IndexError) as error:
            if str(error)=='ALIASED_EXTRACTION_PORT':
                raise CLIError('ALIASED_EXTRACTION_PORT') from None
            raise CLIError('Invalid layout extraction for routed LVS') from None
        physical = directory/'layout.spice';physical.write_text(extracted)
        reference = directory/'reference.spice';reference.write_text(spice)
        # Use private relative names in netgen's written report. No private
        # paths or external netlist text are echoed in user diagnostics.
        native_report = directory/'netgen.rpt'
        try:
            result = run_tool([str(executable),'-batch','lvs','layout.spice '+cell,
                'reference.spice '+cell, private_setup.name, native_report.name], cwd=directory,
                capture_output=True,text=True,timeout=timeout)
        except (OSError,subprocess.SubprocessError):
            raise CLIError('Netgen comparison could not run') from None
        if result.returncode:
            detail = tool_interruption('LVS Netgen comparison', result.returncode, result.stderr)
            if detail:
                raise CLIError(detail)
        if with_io and (result.returncode or result.stderr.strip() or
                        re.search(r'^Error(?:\s|:)', result.stdout, re.M)):
            raise CLIError('Netgen comparison failed')
        if result.returncode or not native_report.is_file() or not native_report.stat().st_size:
            raise CLIError('Netgen did not write a fresh comparison report')
        try:
            evidence = dict(layout=ordered_spice_devices(extracted, cell, root),
                            reference=ordered_spice_devices(spice, cell, root),
                            io_classes=io_classes) if with_io else {}
            published, parsed = routed_comparison(native_report.read_bytes(), cell, **evidence)
        except (ValueError, KeyError, TypeError):
            raise CLIError('Invalid netgen comparison report') from None
        with tempfile.NamedTemporaryFile(prefix='.zpdk45-report-', dir=report.parent, delete=False) as staged:
            candidate = Path(staged.name)
            try:
                staged.write(published)
                staged.close()
                candidate.replace(report)
            finally:
                candidate.unlink(missing_ok=True)
    print('LVS: '+('match' if parsed['matches'] else 'mismatch')+
          (' (Netgen and ordered MOS connectivity and parameters; ' if with_io
           else ' (netgen MOS connectivity and parameters; ') + str(parsed['layout_mos'])+
          ' / '+str(parsed['reference_mos'])+' devices)')
    return 0 if parsed['matches'] else 1


def main(argv=None):
    parser = Parser(description=__doc__, prog='zpdk45_lvs.py',
                    formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--layout')
    mode.add_argument('--batch', metavar='MANIFEST', help='Compare a JSON manifest of layouts (requires --summary)')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--reference')
    group.add_argument('--netlist')
    group.add_argument('--mixed-netlist',
                       help='Hierarchical mixed CDL with labeled top wiring and unlabeled block internals')
    group.add_argument('--routed-netlist', help='Hierarchical MOS CDL compared by netgen')
    parser.add_argument('--routed-io-prototype', action='store_true',
                        help='Compare mixed IO devices and the full pad stack with --routed-netlist')
    parser.add_argument('--netgen', help='Pinned netgen executable for routed LVS')
    parser.add_argument('--netgen-setup', help='Shipped setup for the selected routed MOS classes')
    parser.add_argument('--cell')
    parser.add_argument('--report')
    parser.add_argument('--summary', metavar='OUT', help='Write ordered batch outcomes to this JSON file')
    parser.add_argument('--klayout', default=tool_executable('klayout'))
    add_timeout_argument(parser)
    try:
        args = parser.parse_args(argv)
        references = (args.reference, args.netlist, args.mixed_netlist, args.routed_netlist)
        if args.batch is not None:
            incompatible = (*references, args.report, args.cell, args.netgen, args.netgen_setup)
            if args.summary is None or args.routed_io_prototype or any(value is not None for value in incompatible):
                parser.error('Invalid batch arguments')
            entries, summary = batch_manifest(args.batch, args.summary, lvs=True)

            def setup(work, tools):
                return lvs_batch_setup(work, tools, kit=selected_kit(), timeout=args.timeout)

            return run_batch(entries, summary, args.klayout, setup, timeout=args.timeout)
        elif args.report is None or args.summary is not None or all(value is None for value in references):
            parser.error('Invalid single-layout arguments')
        try:
            kit = selected_kit()
        except ValueError as error:
            raise CLIError(str(error)) from None
        if args.routed_io_prototype:
            if not args.routed_netlist or args.netgen or args.netgen_setup:
                raise CLIError('--routed-io-prototype requires --routed-netlist and uses KLayout')
            from generators.klayout.routed_io import compare
            if Path(args.routed_netlist).is_file():
                warn_polyres_schematic(_read_netlist_text(args.routed_netlist))
            return compare(args.layout, args.routed_netlist, args.report, args.klayout, args.cell, kit=kit)
        if args.mixed_netlist:
            return run_mixed(args.layout, args.mixed_netlist, args.report, args.klayout, args.cell,
                             kit=kit, timeout=args.timeout)
        if args.routed_netlist:
            return run_netgen(args.layout,args.routed_netlist,args.report,args.klayout,
                              args.cell,args.netgen,args.netgen_setup,kit=kit,timeout=args.timeout)
        options = dict(timeout=args.timeout)
        selected = comparison_kit(kit)
        if selected is not None:
            options['kit'] = selected
        if args.netlist:
            if report_aliases_input(Path(args.report).resolve(), Path(args.netlist).resolve()):
                raise CLIError('Report must differ from netlist')
            prepared = parse_netlist(args.netlist, args.cell, kit)
            with tempfile.TemporaryDirectory(prefix='zpdk45-spice-') as directory:
                source = Path(directory)/'reference.json'
                source.write_text(prepared)
                return run(args.layout, source, args.report, args.klayout, **options)
        return run(args.layout, args.reference, args.report, args.klayout, **options)
    except CLIError as error:
        print(f'Error: {error}', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        print(f'Error: {INVALID_LVS_SOURCE}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
