# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Versioned comparison records. The fitter cannot open this module or its records."""
import gzip
from hashlib import sha256
import json
import math
from pathlib import Path

from checks.models.thkox import ac_criteria

from . import inputs, search

# REUSE-IgnoreStart
HEADER = ('# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors\n'
          '# SPDX-License-Identifier: Apache-2.0\n')
# REUSE-IgnoreEnd
BASE = Path(inputs.PACKAGE) / 'receipts'
SCHEMA = 1


def encode(data):
    return (HEADER + json.dumps(data, sort_keys=True, allow_nan=False, separators=(',', ':'),
                                indent=1) + '\n').encode()


def decode(raw):
    if not raw.startswith(HEADER.encode()):
        raise ValueError('missing AC receipt header')
    return json.loads(raw[len(HEADER):])


def digest(raw):
    return sha256(raw).hexdigest()


def read(directory, name, polarity):
    raw = (directory / (name + '.yaml')).read_bytes()
    data = decode(raw)
    if (data.get('schema'), data.get('kind'), data.get('polarity')) != (SCHEMA, name, polarity):
        raise ValueError(f'{polarity}MOS {name} receipt identity mismatch')
    return data, digest(raw)


def record(name, polarity, **fields):
    return dict(schema=SCHEMA, kind=name, polarity=polarity, **fields)


def stable_starts(starts):
    return [{k: v for k, v in row.items() if k not in ('seconds', 'seconds_per_evaluation', 'evaluation_journal_sha256', 'evaluation_data_sha256')} for row in starts]


def verify_starts(fit, config):
    """Reconstruct the required tier schedule and winners before trusting a vector."""
    starts = fit['starts']
    if fit['defaults'].keys() != {str(m) for m in config['capmod']}:
        raise ValueError('AC read-back default mode inventory differs')
    stages = {}
    active = {mode: {} for mode in config['capmod']}
    seen = set()
    for stage in ('J', 'S', 'L'):
        next_stage = {}
        for mode, frozen in active.items():
            for tier in ([1] if stage == 'J' else [1, 2]):
                contenders = []
                for index in range(3):
                    key = stage, mode, tier, index
                    matches = [r for r in starts if (r['stage'], r['capmod'], r['tier'], r['start']) == key]
                    if len(matches) != 1:
                        raise ValueError(f'{key}: missing or duplicate AC start')
                    r, = matches
                    seen.add(key)
                    if (not isinstance(r['refusals'], list) or any(
                            not (1 <= e['evaluation'] <= r['evaluation_count'] and e['diagnostic'])
                            for e in r['refusals'])):
                        raise ValueError(f'{key}: invalid counted refusal log')
                    if (r['evaluation_count'] != config['evaluation_caps'][stage]
                            or r['stop_reason'] != 'evaluation cap'):
                        raise ValueError(f'{key}: truncated AC start')
                    initial = search.stage_start(stage, config, fit['defaults'][str(mode)], index, tier_two=tier == 2)
                    if r['initial_vector'] != dict(frozen, **initial):
                        raise ValueError(f'{key}: start differs from defaults or frozen stage')
                    if r['vector'].keys() != frozen.keys() | initial.keys() or any(
                            r['vector'][name] != value for name, value in frozen.items()):
                        raise ValueError(f'{key}: contender changed its coordinate inventory or frozen parameters')
                    for name, spec in search.stage_coordinates(stage, config, tier_two=tier == 2).items():
                        default = search.starting_value(name, fit['defaults'][str(mode)])
                        lo, hi = sorted(search.parameter_value(default, spec['kind'], v) for v in spec['bounds'])
                        if not lo <= r['vector'][name] <= hi:
                            raise ValueError(f'{key}: {name} outside the frozen bounds')
                    if (not math.isfinite(r['max_abs_residual']) or not math.isfinite(r['loss'])
                            or r['frequencies_Hz'] != config['frequency_Hz']['verification']):
                        raise ValueError(f'{key}: invalid three-frequency contender')
                    if search.admissible(r):
                        contenders.append(r)
                if contenders:
                    winner = min(contenders, key=search.rank)
                    stages[f'{stage}-{mode}'] = [winner['start'], tier]
                    next_stage[mode] = winner['vector']
                    break
        active = next_stage
    if len(seen) != len(starts) or fit['stage_selections'] != stages:
        raise ValueError('AC tier schedule or stage selection differs')
    finals = fit['final_candidates']
    if len(finals) != len(active) or {r['capmod'] for r in finals} != active.keys():
        raise ValueError('missing or unexpected final AC contender')
    for r in finals:
        mode = r['capmod']
        if (r['vector'] != active[mode] or r['start'] != stages[f'L-{mode}'][0]
                or r['frequencies_Hz'] != config['frequency_Hz']['verification'] or r['evaluation_count'] != 2):
            raise ValueError('final AC contender differs from the completed start')
    choices = [r for r in finals if search.admissible(r)]
    return min(choices, key=search.rank) if choices else None


def selected(directory, polarity):
    raw = (directory / 'chosen.json').read_bytes()
    saved = (directory / 'chosen.sha256').read_text().strip()
    data = json.loads(raw)
    if digest(raw) != saved or data['polarity'] != polarity:
        raise ValueError(f'{polarity}MOS selected vector digest or polarity differs')
    return data, saved


def inventory(directory, polarity):
    inv = json.loads((directory / 'inventory.json').read_bytes())
    hashes = inputs.inventory(polarity)
    if (inv['polarity'] != polarity or inv['inputs_sha256'] != hashes or inv['target_generator_calls']
            or hashes[inputs.METHOD] != search.METHOD_SHA256):
        raise ValueError('AC optimizer inputs differ from the locked inventory')
    # Replace only the three machine-specific argv tokens. Preserve flags and order.
    argv = list(inv['command'])
    argv[0] = '${PYTHON}'
    argv[-2:] = ['${RUN}', '${TOOLS_PREFIX}/bin/ngspice']
    return record('inputs', polarity, **{k: v for k, v in inv.items()
                                        if k not in ('polarity', 'python_executable', 'command')},
                  command=argv)


def verify_journal(directory, start):
    name = f"{start['stage']}-{start['tier']}-{start['capmod']}-{start['start']}"
    path = directory / name / 'evaluations.jsonl.gz'
    raw = path.read_bytes()
    identity = sha256()
    refusals = []
    last = None
    try:
        lines = gzip.decompress(raw).splitlines()
    except (EOFError, OSError) as exc:
        raise ValueError(f'{name}: truncated or corrupt evaluation journal') from exc
    for count, line in enumerate(lines, 1):
        row = json.loads(line)
        expected = start['frequencies_Hz'] if count == start['evaluation_count'] else [search.bench.CENTER]
        if row['evaluation'] != count or row['frequencies_Hz'] != expected:
            raise ValueError(f'{name}: evaluation {count} has unexpected identity or frequencies')
        if count == 1 and row['vector'] != start['initial_vector']:
            raise ValueError(f'{name}: first evaluation differs from the declared start')
        if 'refusal' in row:
            refusals.append(dict(evaluation=count, diagnostic=row['refusal']))
        elif (not row['signed_residuals']
              or not all(math.isfinite(v) for group in row['signed_residuals'].values() for v in group)):
            raise ValueError(f'{name}: missing or nonfinite signed residual at evaluation {count}')
        del row['seconds']
        identity.update((json.dumps(row, sort_keys=True, separators=(',', ':'), allow_nan=False)+'\n').encode())
        last = row
    if (last is None or last['evaluation'] != start['evaluation_count'] or last['vector'] != start['vector']
            or refusals != start['refusals'] or last['max_abs_residual'] != start['max_abs_residual']
            or last['loss'] != start['loss']):
        raise ValueError(f'{name}: truncated or inconsistent evaluation journal')
    start.update(evaluation_journal_sha256=digest(raw), evaluation_data_sha256=identity.hexdigest())


def fit_result(directory, polarity):
    data = json.loads((directory / 'fit.json').read_bytes())
    if (data['polarity'] != polarity or data['target_generator_calls'] or data.get('mode') != 'fit'
            or data.get('algorithm') != search.ALGORITHM
            or data['inventory_sha256'] != digest((directory / 'inventory.json').read_bytes())):
        raise ValueError('inconsistent AC fit identity, algorithm or inventory digest')
    config = search.method()
    if data['evaluation_caps'] != config['evaluation_caps'] or data['selection_order'] != config['tie_break']:
        raise ValueError('AC fit cap or selection rules differ')
    best = verify_starts(data, config)
    for start in data['starts']:
        verify_journal(directory, start)
        start['seconds_per_evaluation'] = start['seconds'] / start['evaluation_count']
    total = sum(r['evaluation_count'] for r in data['starts']) + 2*(len(config['capmod']) + len(data['final_candidates']))
    if total != data['evaluations']:
        raise ValueError('AC fit evaluation count differs')
    _, dc = ac_criteria.read_fit(polarity+'mos')
    oxide = dict(toxe=float(dc[0]['value'])*1e-9, epsrox=float(dc[0]['condition']['EPSROX']))
    vector = None
    if best:
        vector, saved = selected(directory, polarity)
        card = search.model(oxide, data['defaults'][str(best['capmod'])], best['capmod'], best['vector'])
        if (vector['vector'] != best['vector'] or vector['capmod'] != best['capmod']
                or vector['parameters'] != card or data['chosen_sha256'] != saved):
            raise ValueError('AC selected card differs from the verified winner')
    elif data['chosen_sha256'] is not None or (directory / 'chosen.json').exists():
        raise ValueError('selected vector without a passing AC contender')
    result = {k: v for k, v in data.items() if k not in ('mode', 'polarity', 'inventory_sha256', 'target_generator_calls')}
    result['fixed_parameters'] = dict(config['fixed'], **oxide)
    result['free_coordinates'] = {stage: dict(first=list(search.stage_coordinates(stage, config)),
                                              second=[name for name, spec in config['tier_two']['coordinates'].items()
                                                      if spec['stage'] == stage])
                                  for stage in config['stages']}
    result['simulator_calls'] += sum(r['simulator_calls'] for r in data['starts'])
    result['final_candidates'] = [{k: v for k, v in r.items() if k not in ('observations', 'row_pass', 'signed_residuals')}
                                  for r in result['final_candidates']]
    return record('fit', polarity, **result, chosen=vector), best


def compare_fits(reference, fresh):
    from checks.models.thkox.check import ROUNDOFF

    def check_numbers(label, left, right):
        if left.keys() != right.keys():
            raise ValueError(f'AC refit differs in {label} inventory')
        for name, a in left.items():
            b = right[name]
            if a == b:
                continue
            if a is None or b is None or not math.isclose(a, b, rel_tol=ROUNDOFF, abs_tol=ROUNDOFF):
                raise ValueError(f'AC refit differs in {label} {name}')

    for field in ('polarity', 'defaults', 'fixed_parameters', 'free_coordinates', 'algorithm', 'evaluation_caps', 'evaluations',
                  'selection_order', 'stage_selections', 'chosen', 'chosen_sha256'):
        if reference[field] != fresh[field]:
            raise ValueError(f'AC refit differs in {field}')
    if reference['verified_defaults'].keys() != fresh['verified_defaults'].keys():
        raise ValueError('AC default verification mode inventory differs')
    for mode in reference['verified_defaults']:
        check_numbers('defaults '+mode, reference['verified_defaults'][mode], fresh['verified_defaults'][mode])
    for name in ('starts', 'final_candidates'):
        left, right = stable_starts(reference[name]), stable_starts(fresh[name])
        for i, (a, b) in enumerate(zip(left, right, strict=True)):
            label = f'{name}[{i}]'
            check_numbers(label+' DC', a.pop('dc'), b.pop('dc'))
            scores = ('max_abs_residual', 'loss')
            check_numbers(label, {k: a.pop(k) for k in scores}, {k: b.pop(k) for k in scores})
            if a != b:
                raise ValueError(f'AC refit differs in {label}')


def verified(polarity, root=inputs.ROOT):
    """Validate the input/fit/replay chain before rendering or checking a card."""
    from checks.models.thkox.ac_replay import validate_coverage

    directory = root / BASE / polarity
    inv, ih = read(directory, 'inputs', polarity)
    fit, fh = read(directory, 'fit', polarity)
    inputs.verify(polarity, root)
    if (inv['inputs_sha256'].keys() != set(inputs.declared(polarity, root))
            or any(digest((root / name).read_bytes()) != value for name, value in inv['inputs_sha256'].items())
            or inv['method_sha256'] != search.METHOD_SHA256
            or inv['inputs_sha256'][inputs.METHOD] != search.METHOD_SHA256
            or fit['inputs_receipt_sha256'] != ih):
        raise ValueError('AC fit, replay or input digest differs')
    config = search.method()
    if (fit['algorithm'] != search.ALGORITHM or fit['evaluation_caps'] != config['evaluation_caps']
            or fit['selection_order'] != config['tie_break']):
        raise ValueError('versioned AC fit method differs')
    best = verify_starts(fit, config)
    if not best:
        rejected = fit['rejected_contenders']
        detail = min(rejected, key=lambda r: r['max_abs_residual']) if rejected else None
        message = f'{polarity}MOS has no eligible AC fit'
        if detail:
            message += f" (stage {detail['stage']}, CAPMOD {detail['capmod']}, peak {detail['max_abs_residual']})"
        raise ValueError(message)
    holdout = fit['holdout']
    if holdout['evaluations'] != 1 or 'observed' not in holdout:
        raise ValueError(f'{polarity}MOS requires a completed single-evaluation AC holdout')
    fit['known_limit_rows'] = validate_coverage(fit, root)
    if not (directory / 'replay.yaml').is_file():
        raise ValueError(f'{polarity}MOS AC default-start replay has no completed receipt')
    replay, _ = read(directory, 'replay', polarity)
    if replay.get('outcome') != 'reproduced':
        raise ValueError(f"{polarity}MOS AC default-start replay outcome: {replay.get('outcome')}")
    from checks.models.thkox.check import ROUNDOFF
    differences = replay['maximum_relative_difference']
    if (differences.keys() != {'gm', 'gds', 'Cgs', 'Cgd', 'Cdb', 'on_Cdb'}
            or not all(0. <= value <= ROUNDOFF for value in differences.values())
            or replay['fit_receipt_sha256'] != fh or replay['default_start'] is not True or replay['starts_reproduced'] != len(fit['starts'])
            or replay['refit_evaluations'] != fit['evaluations'] or replay['row_count'] != inv['fit_rows']
            or replay['reference_rows_sha256'] != digest(encode(fit['rows']['observed']))
            or replay['restored_rows'] != inv['fit_rows'] or not replay['raw_edit']
            or not math.isfinite(replay['changed_overlap']['signed_residual'])
            or abs(replay['changed_overlap']['signed_residual']) <= 1.
            or replay['chosen_sha256'] != fit['chosen_sha256']):
        raise ValueError(f'{polarity}MOS requires passing fit, holdout and default-start replay')
    chosen = fit['chosen']
    raw = (json.dumps(chosen, sort_keys=True, indent=2, allow_nan=False)+'\n').encode()
    if (digest(raw) != fit['chosen_sha256'] or best['vector'] != chosen['vector']
            or chosen['polarity'] != polarity or best['capmod'] != chosen['capmod']):
        raise ValueError('AC chosen vector digest or selection differs')
    _, dc = ac_criteria.read_fit(polarity+'mos', root)
    oxide = dict(toxe=float(dc[0]['value'])*1e-9, epsrox=float(dc[0]['condition']['EPSROX']))
    mode = chosen['capmod']
    if chosen['parameters'] != search.model(oxide, fit['defaults'][str(mode)], mode, chosen['vector']):
        raise ValueError('selected card differs from its frozen and free coordinates')
    return fit
