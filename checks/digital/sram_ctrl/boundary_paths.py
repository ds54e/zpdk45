# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Judge the three SRAM macro boundary paths of the controller, each on its own.

It runs no tool. The SDC and late SRAM Liberty are pinned. The sealed timing handoff covers every
input digest and the path observations, and the caller must state its digest from a separate
trusted source: a seal alone can be recomputed by whoever changes the record.
"""
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory

from checks.digital.paths.results import RELATIVE_TOLERANCE, arrival_interval
from checks.evidence_schema import _number, validate_receipt
from tools.strict_io import _open_directory, atomic_write_file, canonical_json, private_parent, safe_path

# Pins of the unrelaxed constraints in examples/digital/sram_ctrl.
SDC_SHA256, CLOCK_PERIOD_NS = '6a391873e44d7de8e7bc2a11e1990a76c3bb49d7419c65e49b0151159b1e2a07', 2.0
SRAM_LIBERTY = Path(__file__).resolve().parents[3] / 'sram/liberty/zpdk45_sram__tt_1p00V_27C__max.lib'
CORNER, OPENSTA, ROWS = 'tt_1p00V_27C', '3.1.0', ['row_near', 'row_far']
DIGESTS = ('sdc_sha256', 'netlist_sha256', 'stdcell_liberty_sha256', 'sram_liberty_sha256', 'spef_sha256')
CONTROL_PATH = 'ctrl_reg->sram/CS'
BOUNDARY_PATHS = {'DOUT[0]': 'macro_read_output', 'DOUT[1]': 'macro_read_output', CONTROL_PATH: 'macro_control_input'}
MACRO_CELL = 'ZPDK45_SRAM_4X2'
ARTIFACTS = ('netlist', 'stdcell_liberty', 'spef')
# Comments go, escaped names stay, and a string becomes "N" (a list of finite numbers) or "" (anything else).
NOISE = r'(\\\S+)|("(?:\\.|[^"\\\n])*")|//[^\n]*|/\*.*?(?:\*/|\Z)'
LIBERTY_NEEDS = (r'\blibrary\s*\(', r'\bcell\s*\(', r'\btiming\s*\(\s*\)')
LIBERTY_TABLE = r'\b(?:cell_(?:rise|fall)|(?:rise|fall)_constraint)\s*\([^)]*\)\s*\{([^{}]*)'
NUMBER = r'[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?'


def finite(value):
    return type(value) in (int, float) and -1e12 < value < 1e12


def numbers(text):
    """True for a comma-separated list of one or more finite numbers; line continuations are skipped."""
    return all(re.fullmatch(NUMBER, item.strip()) and finite(float(item)) for item in text.replace('\\\n', ' ').split(','))


def next_probe(path_id):
    return f'{path_id} ' + ('launch flip-flop and routed wire SPICE verification of the arrival at sram/CS'
                           if path_id == CONTROL_PATH else 'post-PEX transistor measurement to the capture D pin, both rows')


def required_labels(path_id):
    if path_id == CONTROL_PATH:
        return dict(launch_kind='register', endpoint='sram/CS', setup_check='setup_rising', hold_check='hold_rising')
    return dict(macro_cell=MACRO_CELL, launch_pin='CLK', output_pin=path_id, when='CS & !WE')


def judge_path(path_id, record):
    """Verdict of one path from its own record; None means the path was not supplied."""
    kind = BOUNDARY_PATHS[path_id]
    read, reasons = kind == 'macro_read_output', []
    result = dict(path_id=path_id, kind=kind, verdict='UNSUPPORTED', reasons=reasons)
    if record is None:
        return result
    record = record if isinstance(record, dict) else {}
    reasons += [f'{key} must be {value!r}' for key, value in required_labels(path_id).items() if record.get(key) != value]
    if record.get('read_spef_loaded') is not True or type(nets := record.get('unannotated_nets')) is not int or nets:
        reasons.append('read_spef is not loaded or nets are unannotated')
    early, late = (record.get(key if read else f'arrival_{key}') for key in ('early_ps', 'late_ps'))
    if finite(early) and finite(late) and 0 <= early <= late:
        result.update(early_ps=early, late_ps=late)
    else:
        reasons.append('arrivals must be finite with 0 <= early <= late')
    extra = ('row_near_ps', 'row_far_ps') if read else ('setup_slack_ps', 'hold_slack_ps')
    first, second = (record.get(key) for key in extra)
    if finite(first) and finite(second):
        result.update(zip(extra, (first, second)))
        if read and not 0 <= first <= second:
            reasons.append('row observations must satisfy 0 <= row_near_ps <= row_far_ps')
        if read and 'early_ps' in result and (early < first or late < second):
            reasons.append('macro plus wire arrival is less than the macro read alone')
        if not read and min(first, second) < 0:
            reasons.append('negative setup or hold slack against sram/CLK')
    else:
        reasons.append(f'{extra[0]} and {extra[1]} must both be finite')
    if not read and (record.get('rows') or any(str(key).startswith('row_') for key in record)):
        reasons.append('path-classification defect: read-row labels on a control input')
    spice = record.get('spice_ps')
    result['spice_ps'] = spice if finite(spice) else None
    if spice is not None and not finite(spice):
        reasons.append('spice_ps must be finite or null')
    elif spice is not None and 'early_ps' in result and not arrival_interval(early, late, spice)['passed']:
        reasons.append('SPICE arrival lies outside the STA interval widened by the relative tolerance')
    if not read and finite(spice) and {'early_ps', 'setup_slack_ps'} <= result.keys():
        # STA computed each slack from its own arrival, so a SPICE arrival beyond it uses up that slack.
        setup, hold = first - max(0.0, spice - late), second - max(0.0, early - spice)
        result.update(effective_setup_slack_ps=setup, effective_hold_slack_ps=hold)
        if min(setup, hold) < 0:
            reasons.append('negative setup or hold slack at the SPICE arrival')
    result['verdict'] = 'FAIL' if reasons else 'INCONCLUSIVE' if spice is None else 'PASS'
    if record.get('claimed_verdict') not in (None, result['verdict']):
        reasons.append(f'claimed verdict differs from the computed {result["verdict"]}')
        result['verdict'] = 'FAIL'
    if result['verdict'] == 'INCONCLUSIVE':
        result['next_best_probe'] = next_probe(path_id)
    return result


def macro_nets(text):
    """The nets on CS, DOUT[0] and DOUT[1] of the single 4x2 macro instance of a netlist, or None."""
    found = re.findall(rf'(?<![\w$\\]){MACRO_CELL}\s+(?:\\\S+|[A-Za-z_][\w$]*)\s*\(([^;]*)\)\s*;', text)
    if len(found) != 1 or re.search(r'\bZPDK45_SRAM_8X2\b', text):
        return None
    pins = {pin.lstrip('\\'): net for pin, net in re.findall(r'\.\s*(\\\S+|\w+(?:\[\d+\])?)\s*\(\s*([^()]*?)\s*\)', found[0])}
    bus = pins.get('DOUT', '').strip()
    bits = (bus.strip('{}').split(',') if bus.startswith('{') else [f'{bus}[0]', f'{bus}[1]'] if bus
            else [pins.get('DOUT[0]', ''), pins.get('DOUT[1]', '')])
    # OpenROAD writes a bit of an escaped bus as `\name [0]`; SPEF names that net `name[0]`.
    nets = {re.sub(r'\s+(?=\[\d+\]$)', '', net.strip()).lstrip('\\') for net in (pins.get('CS', ''), *bits)}
    return nets if pins.get('CLK') and len(bits) == 2 and len(nets) == 3 and '' not in nets else None


def element_count(body):
    """CAP (`id node [node] value`) and RES (`id node node value`) records of one D_NET, None if a line is bad."""
    head, *parts = re.split(r'^[ \t]*\*(CAP|RES|INDUC)[ \t]*$', body, flags=re.M)
    rows = [(kind, line.split()) for kind, section in zip(parts[::2], parts[1::2]) if kind != 'INDUC'
            for line in section.split('\n') if line.strip()]
    good = all(len(row) in ((3, 4) if kind == 'CAP' else (4,)) and row[0].isdecimal()
               and re.fullmatch(NUMBER, row[-1]) and 0 <= float(row[-1]) < 1e12 for kind, row in rows)
    stray = any(line.strip() and not line.strip().startswith('*') for line in head.split('\n'))
    return len(rows) if good and not stray else None


def spef_covers(text, nets, minimum):
    """True for `minimum` complete D_NET blocks without a malformed line, with CAP or RES records on each net."""
    names = re.search(r'\*NAME_MAP\b(.*?)(?=^[ \t]*\*[A-Z]|\Z)', text, re.M | re.S)
    mapped = dict(re.findall(r'^[ \t]*(\*\d+)[ \t]+(\S+)', names[1], re.M)) if names else {}
    chunks, blocks = re.split(r'^[ \t]*\*D_NET[ \t]+', text, flags=re.M)[1:], {}
    for chunk in chunks:
        if found := re.match(r'(\S+)[ \t]+\+?\.?\d\S*(.*?)^[ \t]*\*END\b', chunk, re.M | re.S):
            blocks[mapped.get(found[1], found[1]).replace('\\', '')] = element_count(found[2])
    # A broken or repeated block makes the two counts differ.
    return (re.match(r'\s*\*SPEF\b', text) is not None and len(blocks) == len(chunks) >= minimum
            and None not in blocks.values() and all(blocks.get(net) for net in nets))


def canonical_digest(value):
    try:
        return sha256(canonical_json(value)[:-1]).hexdigest()
    except (RecursionError, TypeError, ValueError):
        return None


def check_handoff(binding, paths, expected):
    """Check the handoff against the trusted digest, the inputs, the paths and the artifact files."""
    handoff = h if isinstance(h := binding.get('timing_handoff'), dict) else {}
    seal = canonical_digest({k: v for k, v in handoff.items() if k != 'handoff_sha256'})
    failures = [] if seal and handoff.get('handoff_sha256') == seal else ['timing_handoff is missing or altered']
    if type(expected) is not str or expected != seal:
        failures.append('expected_handoff_sha256 is missing or differs from the timing_handoff')
    if (observed := canonical_digest(paths)) is None or handoff.get('paths_sha256') != observed:
        failures.append('paths differ from the paths_sha256 of the timing_handoff')
    failures += [f'{key} differs from the timing_handoff' for key in DIGESTS
                 if key not in handoff or handoff[key] != binding.get(key)]
    if type(count := handoff.get('spef_annotated_nets')) is not int or count <= 0:
        failures.append('timing_handoff needs a positive spef_annotated_nets')
    texts = {}
    for name in ARTIFACTS:
        try:
            path = safe_path(binding.get(f'{name}_path'))
            if path.is_file() and sha256(data := path.read_bytes()).hexdigest() == binding.get(f'{name}_sha256'):
                plain = data.decode().replace('\r', '')
                texts[name] = re.sub(NOISE, lambda found: found[1] or (
                    ('"N"' if numbers(found[2][1:-1]) else '""') if found[2] else ' '), plain, flags=re.S)
        except (OSError, TypeError, ValueError):
            pass
        if name not in texts:
            failures.append(f'{name}_path is missing, is not text or does not hold the declared bytes')
    wanted = macro_nets(texts.get('netlist', ''))
    if 'netlist' in texts and not wanted:
        failures.append(f'netlist_path must instantiate {MACRO_CELL} once, no 8x2 macro, with CLK, CS and DOUT nets')
    liberty = texts.get('stdcell_liberty', '')
    tables = [re.findall(r'\bvalues\s*\(([^)]*)\)', body) for body in re.findall(LIBERTY_TABLE, liberty)]
    if 'stdcell_liberty' in texts and not (all(re.search(need, liberty) for need in LIBERTY_NEEDS) and tables and all(
            found and all(numbers(value.replace('"N"', ' 0 ')) for value in found) for found in tables)):
        failures.append('stdcell_liberty_path lacks cell timing tables with finite numeric values')
    if 'spef' in texts and not (wanted and spef_covers(texts['spef'], wanted, count if type(count) is int else 0)):
        failures.append('spef_path lacks the declared D_NET count or RC entries on the CS and DOUT nets')
    return failures


def bind_inputs(binding, paths, expected):
    """Return (failures, unsupported conditions, well-formed digests) of the timing inputs."""
    binding = binding if isinstance(binding, dict) else {}
    digests = {key: v for key in DIGESTS if type(v := binding.get(key)) is str and re.fullmatch('[0-9a-f]{64}', v)}
    failures = [f'{key} is not a SHA-256 digest' for key in DIGESTS if key not in digests]
    unsupported = [f'unsupported {key}' for key, wanted in (('corner', CORNER), ('opensta_version', OPENSTA))
                   if binding.get(key) != wanted]
    if digests.get('sdc_sha256') != SDC_SHA256:
        failures.append('sdc_sha256 is not the original controller SDC')
    liberty = sha256(SRAM_LIBERTY.read_bytes()).hexdigest()
    if binding.get('corner') == CORNER and digests.get('sram_liberty_sha256') != liberty:
        failures.append('sram_liberty_sha256 differs from the shipped SRAM Liberty view')
    if not finite(period := binding.get('clock_period_ns')) or period != CLOCK_PERIOD_NS:
        failures.append('clock_period_ns differs from the original SDC period')
    if type(retained := binding.get('waveform_bytes_retained')) is not int or retained != 0:
        failures.append('waveform_bytes_retained must be 0')
    if not (broken := check_handoff(binding, paths, expected)):
        digests['handoff_sha256'] = binding['timing_handoff']['handoff_sha256']
    return failures + broken, unsupported, digests


def negative_controls():
    """Break clean records in each of three ways; a control passes only if every broken one fails."""
    clean = dict(read_spef_loaded=True, unannotated_nets=0, spice_ps=100.0)
    read = dict(clean, early_ps=90.0, late_ps=110.0, row_near_ps=80.0, row_far_ps=90.0)
    control = dict(clean, arrival_early_ps=90.0, arrival_late_ps=110.0, setup_slack_ps=10.0, hold_slack_ps=10.0)
    bases = {key: (control if key == CONTROL_PATH else read) | required_labels(key) for key in BOUNDARY_PATHS}
    unmeasured = {path_id: dict(base, spice_ps=None) for path_id, base in bases.items()}
    cases = {
        'missing_read_spef': [(path_id, base, change) for path_id, base in bases.items()
                              for change in ({'read_spef_loaded': False}, {'unannotated_nets': 1})],
        'cs_misclassified_as_dout_row': [(CONTROL_PATH, bases[CONTROL_PATH], {'rows': ROWS})],
        'forced_pass_on_unmeasured_boundary': [(path_id, base, {'claimed_verdict': 'PASS'})
                                               for path_id, base in unmeasured.items()],
    }
    caught = {name: all(judge_path(key, base)['verdict'] != 'FAIL' and judge_path(key, base | change)['verdict'] == 'FAIL'
                        for key, base, change in trials) for name, trials in cases.items()}
    return [dict(control_id=name, expected='FAIL', observed='FAIL' if ok else 'PASS', passed=ok)
            for name, ok in caught.items()]


def evaluate_sram_ctrl_boundaries(binding, paths, expected_handoff_sha256=None):
    """Validated receipt of `paths`; take `expected_handoff_sha256` from the handoff's producer, not `binding`."""
    failures, unsupported, digests = bind_inputs(binding, paths, expected_handoff_sha256)
    paths = paths if isinstance(paths, dict) else {}
    rows, controls = {key: judge_path(key, paths.get(key)) for key in BOUNDARY_PATHS}, negative_controls()
    failures += [f'{key}: {reason}' for key, row in rows.items() for reason in row['reasons']]
    failures += [f'negative control {c["control_id"]} did not fail' for c in controls if not c['passed']]
    unsupported += [f'{key} was not supplied' for key, row in rows.items() if row['verdict'] == 'UNSUPPORTED']
    unsupported += ['unknown boundary path names were supplied'] if set(paths) - set(BOUNDARY_PATHS) else []
    unmeasured = [key for key, row in rows.items() if row['verdict'] == 'INCONCLUSIVE']
    verdict = ('FAIL' if failures else 'UNSUPPORTED' if unsupported else 'INCONCLUSIVE' if unmeasured else 'PASS')
    levers, candidates, probe = failures or unsupported, [], None
    if verdict == 'INCONCLUSIVE':
        candidates, levers = unmeasured, [next_probe(path_id) for path_id in unmeasured]
        probe = dict(probe_id='sram-boundary-transient', measurement='; '.join(levers), discriminates=unmeasured)
    # A rejected card exports nothing: sta_card judges arrivals only and would drop the other defects.
    export = [dict(path_id=key, early_ps=row['early_ps'], late_ps=row['late_ps'], spice_ps=row['spice_ps'],
                   rows=[] if key == CONTROL_PATH else list(ROWS))
              for key, row in rows.items()] if verdict in ('PASS', 'INCONCLUSIVE') else []
    retained = binding.get('waveform_bytes_retained') if isinstance(binding, dict) else None
    body = dict(
        schema_version=1, case_id='sram_ctrl_3path_boundary', domain='digital', verdict=verdict,
        summary=f'SRAM controller boundary timing {verdict}: ' + ', '.join(f'{k} {r["verdict"]}' for k, r in rows.items()),
        metrics=dict(widen_fraction=RELATIVE_TOLERANCE,
                     waveform_bytes_retained=retained if type(retained) is int and _number(retained) and retained >= 0 else -1,
                     measured_path_count=sum(row.get('spice_ps') is not None for row in rows.values())),
        limit_ids=['limit.release-40-routed-timing', 'limit.parasitic-extraction', 'limit.sram-read-timing'],
        levers=levers, indistinguishable_candidates=candidates, next_best_probe=probe,
        consumer_gate='sram_ctrl 3-path separated boundary timing', negative_controls=controls,
        paths=rows, input_digests=digests, sta_card_macro_boundary_paths=export)
    body['sha256'] = canonical_digest(body)
    return validate_receipt(body)


def publish_receipt(out, receipt):
    """Create a validated receipt in an existing 0700 directory without replacing any entry."""
    out = safe_path(out, allow_missing=True)
    with _open_directory(out.parent) as parent:
        private_parent(parent)
        if stat.S_IMODE(os.fstat(parent).st_mode) != 0o700:
            raise ValueError('Receipt parent must be mode 0700')
        data = canonical_json(validate_receipt(receipt))
        with TemporaryDirectory(dir=out.parent) as directory:
            atomic_write_file(staged := Path(directory) / 'receipt.json', data)
            os.link(staged.relative_to(out.parent), out.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            os.fsync(parent)
    return receipt
