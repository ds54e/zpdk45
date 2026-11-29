# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Compare connectivity and drawn device parameters with KLayout or netgen.

Direct MOS, contract-derived guarded MOS subcircuits, and
res_poly/cap_mom/dio_np/dio_pn X<name> SPICE references, or strict JSON references.
Guarded MOS require w, l, nf and m: w is total width over nf fingers, m is
the number of copies. W/L use SPICE metre units. Positional user hierarchy is
supported; routed LVS accepts MOS only and compares W, L and NF exactly.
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

Across the whole top, more than 100 identical transistors in parallel on the
same four nets give OUT_OF_RANGE: M (exit 2) in the mixed CDL reference.
Comparing the inverter example took about four seconds with the pinned tools.
Use --timeout SECONDS to limit each tool invocation. A KLayout timeout gives
"KLayout application could not run" (exit 2).
In all modes LVS does not model the p-substrate as a net.
Separately drawn p-wells in two ground domains stay separate unless wired
together.

Exit codes: 0 match, 1 mismatch, 2 input/tool error.
"""
import argparse
from contextlib import contextmanager
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import json
import os
import re
import resource
from signal import strsignal
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
from tools.zpdk45_drc import CLIError, Parser, add_timeout_argument, invoke, run_tool
from generators.klayout.manifest import check_version, validate_manifest, executable as tool_executable


INVALID_LVS_SOURCE = 'invalid technology, manifest, reference or generated LVS source'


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


def deck(cache, tech=ROOT / 'tech'):
    """Audit every generated source, including the reference helper identity."""
    lvs = generator()
    with technology_diagnostic(Path(tech).absolute().parent):
        doc = lvs.load_tech(tech)
    tools = validate_manifest()['tools']
    identity = dict(python=tools['python'], klayout_version=tools['klayout']['version'],
                    wheel=tools['klayout']['wheel'])
    expected = {'zpdk45_lvs.rb': lvs.render_api(doc), 'zpdk45.lvs': lvs.render(doc),
                'zpdk45_reference.py': lvs.reference_helper(doc).replace('__EXPECTED_TOOLS__', repr(identity))}
    target = Path(cache) / 'libs.tech/klayout/lvs'
    try:
        equal = all((target / name).read_text() == value for name, value in expected.items())
    except OSError:
        equal = False
    if not equal:
        lvs.generate(cache, tech)
    if not all((target / name).read_text() == value for name, value in expected.items()):
        raise CLIError('Generated LVS source audit failed')
    return target / 'zpdk45_lvs.rb'


def reference(path):
    """Use the generated helper's stdlib-only parser before running any tool."""
    helper = generator().REFERENCE_HELPER.replace('__EXPECTED_TOOLS__', '{}')
    namespace = {'__name__': 'zpdk45_reference_validation'}
    exec(compile(helper, 'zpdk45_reference.py', 'exec'), namespace)
    try:
        return namespace['load_reference'](path)
    except json.JSONDecodeError:
        raise CLIError('Reference must be JSON; schematic-netlist LVS is not supported') from None
    except (OSError, ValueError, TypeError, KeyError) as error:
        # Fixed schema tokens expose no reference text or private paths.
        if str(error) in ('OUT_OF_RANGE: M', 'NOT_INTEGER: M', 'UNKNOWN_PARAMETER'):
            raise CLIError(str(error)) from None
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


def run(layout, source, report, application, public=None, *, timeout=None):
    layout, source, report = (Path(p).resolve() for p in (layout, source, report))
    if not layout.is_file():
        raise CLIError('Layout is missing or is not a file')
    if report_aliases_input(report, layout) or report_aliases_input(report, source):
        raise CLIError('Report must differ from layout and reference')
    reference(source)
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
        script = deck(Path(directory))
        native = Path(directory) / 'reference.native'
        command = [app, '-b', '-r', str(script), '-rd', f'input={layout}',
                   '-rd', f'reference_native={native}', '-rd', f'report={report}']
        helper = script.with_name('zpdk45_reference.py')
        if public is None:
            prepare_reference(helper, source, native, tools, timeout=timeout)
        else:
            prepare_reference(helper, source, native, tools, public, timeout=timeout)
            command.extend(['-rd', 'mixed=true'])
        result = lvs_invoke('LVS KLayout device extraction', command, timeout)
    if not report.is_file() or not report.stat().st_size:
        raise CLIError('KLayout did not write a nonempty fresh report')
    code = outcome(result.stdout, mixed=public is not None)
    print('LVS: ' + ('match' if code == 0 else 'mismatch') + ' (connectivity and drawn device parameters)')
    return code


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


def extracted_spice(path, cell):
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
    nodes = _extraction_nodes(Path(path).read_text())
    layout = one(nodes, 'layout')
    if one(layout, 'top') != [cell] or not netlist_ref.IDENT.fullmatch(cell):
        raise ValueError('EXTRACTION_TOP_DIFFERS')
    lvs = generator()
    with technology_diagnostic(ROOT):
        spec = lvs.mos_specification(lvs.load_tech())
    if one(layout, 'unit') != [str(Fraction(spec['dbu_nm'])/1000)]:
        # KLayout writes decimal microns, not a rational fraction string.
        if Fraction(one(layout, 'unit')[0])*1000 != Fraction(spec['dbu_nm']):
            raise ValueError('EXTRACTION_DBU_DIFFERS')
    circuit = one(layout, 'circuit')
    if not circuit or circuit[0] != cell:
        raise ValueError('EXTRACTION_CIRCUIT_DIFFERS')
    if any(not isinstance(v, tuple) or v[0] not in ('rect','net','pin','device') for v in circuit[1:]):
        raise ValueError('NONFLAT_EXTRACTION')
    nets = {}
    for net in rows(circuit, 'net'):
        if not net or not net[0].isdigit() or net[0] in nets:
            raise ValueError('DUPLICATE_OR_INVALID_EXTRACTION_NET')
        nets[net[0]] = 'N'+net[0]
    pins = []
    pin_nets = set()
    for pin in rows(circuit, 'pin'):
        name, = one(pin, 'name')
        if pin[0] not in nets or not netlist_ref.IDENT.fullmatch(name) or name in pins:
            raise ValueError('DUPLICATE_OR_INVALID_EXTRACTION_PORT')
        if pin[0] in pin_nets:
            raise ValueError('ALIASED_EXTRACTION_PORT')
        pin_nets.add(pin[0])
        nets[pin[0]] = name
        pins.append(name)
    if not pins or len(set(nets.values())) != len(nets):
        raise ValueError('EMPTY_OR_COLLIDING_EXTRACTION_PORTS')
    helper = netlist_ref.namespace()
    exact_nm = helper['exact_nm']
    declarations = []
    supported = spec['devices']
    for name, contract in supported.items():
        declarations.append('.model '+name+' '+('nmos' if contract['well']=='pwell' else 'pmos'))
    lines = ['* Written from the layout side of a KLayout LVS database', '.subckt '+cell+' '+' '.join(pins)]
    seen = set()
    devices = rows(circuit, 'device')
    if not devices:
        raise ValueError('EMPTY_EXTRACTION')
    for device in devices:
        identifier, model = device[:2]
        if not identifier.isdigit() or identifier in seen or model not in supported:
            raise ValueError('DUPLICATE_OR_UNSUPPORTED_EXTRACTED_DEVICE')
        seen.add(identifier)
        contract = supported[model]
        params = rows(device, 'param'); terminals = rows(device, 'terminal')
        if (len(params) != len(contract['class_parameters']) or
                {p[0] for p in params} != set(contract['class_parameters']) or
                len(terminals) != len(contract['terminals']) or
                {t[0] for t in terminals} != set(contract['terminals'])):
            raise ValueError('EXTRACTION_DEVICE_FIELDS')
        values = {k:Fraction(v) for k,v in params}
        for key, value in values.items():
            bounds = contract['parameters'][key]
            if value.denominator != 1 or value % bounds['grid'] or not bounds['min'] <= value <= bounds['max']:
                raise ValueError('EXTRACTION_PARAMETER_RANGE')
        terminal_nets = {k:nets[v] for k,v in terminals}
        lines.append(' '.join(['M'+identifier, *(terminal_nets[t] for t in contract['terminals']), model,
            'W='+exact_nm(values['W']*values['NF'])+'n', 'L='+exact_nm(values['L'])+'n',
            'NF='+str(values['NF']), 'M='+str(values['M'])]))
    lines += ['.ends '+cell, '']
    body = '\n'.join(lines)
    with technology_diagnostic(ROOT):
        parsed, _ = netlist_ref.parse(body, cell)
    if len(parsed['devices']) != len(devices):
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
    """Scalarize structural Verilog vectors before the unchanged CDL builder.

    Names are injective hexadecimal encodings of complete bit names. Vector
    direction and index are retained. The original builder still checks every
    declaration, alias, instance, CDL terminal and device range.
    """
    from generators.klayout.cdl_builder import build, NAME
    text = re.sub(r'/\*.*?\*/|//[^\n]*', '', verilog, flags=re.S)
    text = re.sub(r'\\(\S+)\s', r'\1 ', text)
    module = re.fullmatch(r'\s*module\s+'+re.escape(cell)+r'\s*\((.*?)\)\s*;(.*?)\bendmodule\s*',text,re.S)
    if not module:
        raise ValueError('EXPECTED_ONE_STRUCTURAL_MODULE')
    vectors = {}
    pattern = r'\b(input|output|inout|wire)\s+(?:wire\s+)?\[\s*(\d+)\s*:\s*(\d+)\s*\]\s*([^;]+);'
    for declaration in re.finditer(pattern,module[2]):
        high, low = int(declaration[2]), int(declaration[3])
        if abs(high-low) > 100000:
            raise ValueError('VECTOR_TOO_LARGE')
        for name in map(str.strip,declaration[4].split(',')):
            if not re.fullmatch(r'[A-Za-z_$][A-Za-z0-9_$/]*',name):
                raise ValueError('INVALID_VECTOR_NAME')
            bits = [f'{name}[{i}]' for i in range(high,low+(1 if low>=high else -1),1 if low>=high else -1)]
            if name in vectors and vectors[name] != bits:
                raise ValueError('CONFLICTING_DECLARATION')
            vectors[name] = bits
    header = [p.strip() for p in module[1].split(',')]
    ports = [bit for name in header for bit in vectors.get(name,[name])]
    ports += [p for p in ('VDD','VSS') if p not in ports]
    mapping = scalar_port_map(ports,ports)
    all_bits = [bit for bits in vectors.values() for bit in bits]
    all_mapping = scalar_port_map(all_bits,all_bits) if all_bits else {}
    identifiers = set(re.findall(NAME,text))
    if any(value in identifiers for value in all_mapping.values()):
        raise ValueError('SCALAR_PORT_COLLISION')
    def declaration(match):
        names = [n.strip() for n in match[4].split(',')]
        return match[1]+' '+', '.join(all_mapping[b] for n in names for b in vectors[n])+';'
    body = re.sub(pattern,declaration,module[2])
    # Replace whole bit tokens, never substrings of another identifier.
    body = re.sub(NAME,lambda m:all_mapping.get(m[0],m[0]),body)
    scalar_header = [all_mapping.get(bit,bit) for name in header for bit in vectors.get(name,[name])]
    normalized = 'module '+cell+' ('+', '.join(scalar_header)+');\n'+body+'\nendmodule\n'
    return build(normalized,cell_cdls,cell), mapping


# The reader body is the validated implementation; the check harness
# imports it too, so checks and the public command use the same parser.
def read_netgen_report(raw, cell):
    """Read a single flat comparison, never stdout or the tool's exit status."""
    text=raw.decode('utf-8',errors='strict')
    marker='Final result: '
    if text.count(marker)!=1 or text.count('Subcircuit summary:\n')!=1:
        raise ValueError('MISSING_OR_AMBIGUOUS_COMPARISON')
    prefix,final=text.split(marker)
    pairs=re.findall(r'^Circuit 1: (\S+)\s*\|Circuit 2: (\S+)\s*$',prefix,re.M)
    if not pairs or any(pair!=(cell,cell) for pair in pairs):
        raise ValueError('COMPARISON_TOP_DIFFERS')
    lines=re.findall(r'^Number of devices:.*$',prefix,re.M)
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
        if (left!=right or prefix.count('Netlists match uniquely.\n')!=1 or
                prefix.count('Cell pin lists are equivalent.\n')!=1 or
                prefix.count(f'Device classes {cell} and {cell} are equivalent.\n')!=1 or
                re.search(r'property errors|do not match|failed pin|mismatches',prefix,re.I)):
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
    return dict(matches=matched,layout_mos=left,reference_mos=right)

def scalar_cdl(text):
    """Encode scalar bus-bit tokens outside the unchanged reference parser."""
    bits = sorted(set(re.findall(r'(?<!\S)[A-Za-z_$][A-Za-z0-9_$/]*\[\d+\](?!\S)', text)))
    if not bits:
        return text
    mapping = scalar_port_map(bits, bits)
    tokens = {t.lower() for t in text.split()}
    if any(n.lower() in tokens for n in mapping.values()):
        raise ValueError('SCALAR_PORT_COLLISION')
    return re.sub(r'(?<!\S)[A-Za-z_$][A-Za-z0-9_$/]*\[\d+\](?!\S)',lambda m:mapping[m[0]],text)


def mixed_reference(text, cell, *, kit=None):
    """Resolve top wiring by its CDL spelling; only descendant nets are private."""
    from generators.klayout import netlist_ref
    # Positional expansion checks recursion, node counts and unsupported cards.
    # Child-local names (including CDL bus bits) are already scoped by flatten.
    flat, ignored = netlist_ref.flatten(text, cell, kit=kit)
    definitions, _ = netlist_ref.subcircuits(text, kit=kit)
    _, ports, body = definitions[cell.lower()]
    public = scalar_port_map(ports, ports)
    seen = {p.lower() for p in ports}
    for words in body:
        if words[0][0].lower() == 'm':
            nodes = words[1:5]
        else:
            end = next((i for i, word in enumerate(words) if '=' in word), len(words))
            nodes = words[1:end-1]
        for node in nodes:
            if node.lower() not in seen:
                seen.add(node.lower())
                public[node] = netlist_ref.hierarchy_name((), node)
    # Validate all public names and refuse a literal scalar colliding with
    # the encoding of a bus bit, including on a non-port top wire.
    scalar_port_map(public, public)
    spec, _ = netlist_ref.parse(scalar_cdl(flat), cell)
    present = {name for name, in spec['expected_nets']}
    # A wire to unused formal pins still needs a distinct physical label.
    spec['expected_nets'].extend([name] for name in public.values() if name not in present)
    return spec, public, ignored


def netgen_reference_spice(text, cell, *, kit=None):
    """Flatten validated hierarchical CDL, with contract terminal order and units."""
    from generators.klayout import netlist_ref
    root = kit or ROOT
    text = scalar_cdl(text)
    definitions, ignored = netlist_ref.subcircuits(text, root, kit=kit)
    if ignored:
        raise ValueError('EXTERNAL_ROUTED_REFERENCE_CARD')
    spec, _ = netlist_ref.parse_hierarchical(text, cell, root, kit=kit)
    ports = definitions[cell.lower()][1]
    helper = netlist_ref.namespace(root)
    devices = helper['combined_reference_devices'](spec)
    tech = generator().load_tech(root/'tech')
    for device in spec['devices']:
        model = device['device']
        if model in tech.get('io_devices', {}):
            # Only a class from the selected contracts can reach the diagnostic.
            raise CLIError('ROUTED_UNSUPPORTED_THICK_OXIDE_IO: '+model)
    models = generator().mos_specification(tech)['devices']
    lines = ['.model '+name+' '+('nmos' if contract['well']=='pwell' else 'pmos')
             for name, contract in models.items()]
    lines.append('.subckt '+cell+' '+' '.join(ports))
    for index,(device,values) in enumerate(devices):
        model = device['device']
        if model not in models:
            raise ValueError('ROUTED_MODE_MOS_ONLY')
        lines.append(' '.join(['M'+str(index), *(device['terminals'][t] for t in models[model]['terminals']), model,
            'W='+helper['exact_nm'](values['W']*values['NF'])+'n',
            'L='+helper['exact_nm'](values['L'])+'n','NF='+str(values['NF']),'M='+str(values['M'])]))
    return '\n'.join(lines+['.ends '+cell,'']), ports


ROUTED_NORMALIZER = r'''
import importlib.metadata,json,sys
source,target,identity,*public_file=sys.argv[1:]
from pathlib import Path
public = set(json.loads(Path(public_file[0]).read_text())) if public_file else None
expected=json.loads(identity)
if '.'.join(sys.version.split()[0].split('.')[:2])!=expected['python'] or importlib.metadata.version('klayout')!=expected['klayout']:
    raise ValueError('ROUTED_WHEEL_IDENTITY')
import klayout.db as db
layout=db.Layout();layout.read(source)
if len(layout.top_cells())!=1:raise ValueError('EXPECTED_ONE_LAYOUT_TOP')
original=layout.top_cells()[0]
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
                text.string='B'+text.string.encode('utf-8').hex()
                shape.text=text
options=db.SaveLayoutOptions();options.gds2_write_timestamps=False
flat.write(target,options)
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
        text = source.read_text()
        with technology_diagnostic(ROOT):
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
        return run(normalized, reference_json, report, application, public=names, timeout=timeout)


def run_netgen(layout, source, report, application, cell, binary=None, setup=None, *, kit=None,
               timeout=None):
    """Compare flat layout extraction against hierarchical CDL through netgen."""
    import contextlib
    import hashlib
    import io
    netlist_ref = netlist_parser()
    layout,source,report = (Path(p).resolve() for p in (layout,source,report))
    if not cell or not netlist_ref.IDENT.fullmatch(cell):
        raise CLIError('Specify a valid --cell for routed LVS')
    if kit is None:
        kit = selected_kit()
    setup_path = (kit or ROOT/'build/pdk')/'libs.tech/klayout/lvs/zpdk45_setup.tcl'
    if not setup and kit is not None and not setup_path.is_file():
        raise CLIError(f'Netgen setup is missing from the selected kit: {setup_path}')
    setup = Path(setup or setup_path).resolve()
    if not layout.is_file() or not source.is_file() or not setup.is_file():
        raise CLIError('Routed layout, CDL or netgen setup is missing')
    if report in (layout,source,setup):
        raise CLIError('Report must differ from routed inputs')
    try:
        text = source.read_text()
        with technology_diagnostic(kit or ROOT):
            spice,ports = netgen_reference_spice(text, cell, kit=kit)
    except netlist_ref.LibrarySelectorInventoryError as error:
        raise CLIError(str(error)) from None
    except ValueError as error:
        # Reader diagnostics are fixed tokens; never echo arbitrary CDL text.
        if (re.fullmatch(r'[A-Z_]+(?:: [A-Z_/]+)?', str(error)) or
                str(error) in {'WRONG_NODE_COUNT: '+c['name'] for c in netlist_ref.contracts(kit or ROOT)}):
            raise CLIError(str(error)) from None
        raise CLIError('Invalid routed CDL or device parameters') from None
    except (KeyError,TypeError):
        raise CLIError('Invalid routed CDL or device parameters') from None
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
    # These defaults are the shipped setup, generated from the MOS contracts.
    with technology_diagnostic(ROOT):
        from generators.klayout.pdk import netgen_setup
    setup_text = setup.read_text()
    with technology_diagnostic(ROOT):
        expected_setup = netgen_setup()
    if setup_text != expected_setup:
        raise CLIError('Netgen setup differs from the contract-generated setup')
    report.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix='zpdk45-routed-') as directory:
        directory = Path(directory)
        normalized = directory/'layout.gds'
        identity = json.dumps(dict(python=tools['python']['version'],klayout=tools['klayout']['version']))
        lvs_invoke('LVS layout normalization',
                   [tool_executable('python'),'-I','-c',ROUTED_NORMALIZER,str(layout),str(normalized),identity],
                   timeout)
        reference_json = directory/'ports.json'
        reference_json.write_text(json.dumps(dict(schema_version=1,circuit=cell,expected_nets=[[p] for p in ports])))
        database = directory/'layout.lvsdb'
        # The original comparison is extraction transport only; its ports-only
        # reference intentionally has no devices. Its result is not reported.
        with contextlib.redirect_stdout(io.StringIO()):
            run(normalized,reference_json,database,application,timeout=timeout)
        try:
            extracted = extracted_spice(database,cell)
        except ValueError as error:
            if str(error)=='ALIASED_EXTRACTION_PORT':
                raise CLIError('ALIASED_EXTRACTION_PORT') from None
            raise CLIError('Invalid layout extraction for routed LVS') from None
        physical = directory/'layout.spice';physical.write_text(extracted)
        reference = directory/'reference.spice';reference.write_text(spice)
        # Use private relative names in netgen's written report. No private
        # paths or external netlist text are echoed in user diagnostics.
        report.unlink(missing_ok=True)
        try:
            result = run_tool([str(executable),'-batch','lvs','layout.spice '+cell,
                'reference.spice '+cell,str(setup),str(report)],cwd=directory,
                capture_output=True,text=True,timeout=timeout)
        except (OSError,subprocess.SubprocessError):
            raise CLIError('Netgen comparison could not run') from None
        if result.returncode:
            detail = tool_interruption('LVS Netgen comparison', result.returncode, result.stderr)
            if detail:
                raise CLIError(detail)
        if result.returncode or not report.is_file() or not report.stat().st_size:
            raise CLIError('Netgen did not write a fresh comparison report')
        try:
            parsed = read_netgen_report(report.read_bytes(),cell)
        except ValueError:
            raise CLIError('Invalid netgen comparison report') from None
    print('LVS: '+('match' if parsed['matches'] else 'mismatch')+
          ' (netgen MOS connectivity and parameters; '+str(parsed['layout_mos'])+
          ' / '+str(parsed['reference_mos'])+' devices)')
    return 0 if parsed['matches'] else 1


def main(argv=None):
    parser = Parser(description=__doc__, prog='zpdk45_lvs.py',
                    formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--layout', required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--reference')
    group.add_argument('--netlist')
    group.add_argument('--mixed-netlist', help='Hierarchical mixed CDL with labeled top wiring and unlabeled block internals')
    group.add_argument('--routed-netlist', help='Hierarchical MOS CDL compared by netgen')
    parser.add_argument('--netgen', help='Pinned netgen executable for routed LVS')
    parser.add_argument('--netgen-setup', help='Shipped zpdk45_setup.tcl for routed LVS')
    parser.add_argument('--cell')
    parser.add_argument('--report', required=True)
    parser.add_argument('--klayout', default=tool_executable('klayout'))
    add_timeout_argument(parser)
    try:
        args = parser.parse_args(argv)
        try:
            kit = selected_kit()
        except ValueError as error:
            raise CLIError(str(error)) from None
        if args.mixed_netlist:
            return run_mixed(args.layout, args.mixed_netlist, args.report, args.klayout, args.cell,
                             kit=kit, timeout=args.timeout)
        if args.routed_netlist:
            return run_netgen(args.layout,args.routed_netlist,args.report,args.klayout,
                              args.cell,args.netgen,args.netgen_setup,kit=kit,timeout=args.timeout)
        if args.netlist:
            if report_aliases_input(Path(args.report).resolve(), Path(args.netlist).resolve()):
                raise CLIError('Report must differ from netlist')
            netlist_ref = netlist_parser()
            try:
                text = Path(args.netlist).read_text()
                with technology_diagnostic(ROOT):
                    spec, ignored = netlist_ref.parse_hierarchical(text, args.cell, kit=kit)
            except ValueError as error:
                raise CLIError(str(error)) from None
            for line in ignored:
                # Print the ignored card kind only: include paths may be private.
                print('Ignored external card: '+line.split()[0].lower(), file=sys.stderr)
            with tempfile.TemporaryDirectory(prefix='zpdk45-spice-') as directory:
                source = Path(directory)/'reference.json'
                source.write_text(netlist_ref.dumps(spec))
                return run(args.layout, source, args.report, args.klayout, timeout=args.timeout)
        return run(args.layout, args.reference, args.report, args.klayout, timeout=args.timeout)
    except CLIError as error:
        print(f'Error: {error}', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        print(f'Error: {INVALID_LVS_SOURCE}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
