#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check the printed spiral connection, DC resistance and partial inductance."""
from collections import Counter
from copy import deepcopy
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.common import CheckFailure, ROOT, command, main, write_json
from checks.guide.pages import NUMBER
from checks.pcells.inductor import samples
from checks.schematic.check import Native
from checks.schematic.oracle import check_netlist, device_expected
from checks.schematic.waveforms import ERROR
from examples.inductor.tank import bench as tank_bench, design as tank_design
from generators.pcells.inductor import ind_spiral
from generators.pex.rules import load_stack, number, positive
from generators.symbols import schematic
from generators.symbols.generate import discover
from models.passive.generate import Inputs
from models.passive.inductor import resistance

L_REL = 2e-5
R_REL = 1e-10
LAYOUT_REL = .01
PROBE_HZ = 1_000  # Read Im(Z) in the model's low-frequency uniform-current regime.
LIBRARY = 'zpdk45_inductor.lib'
GUIDE = 'docs/guide/spiral-inductor.md'
GUIDE_LEAD_IN = 'In a SPICE deck, add this `.lib` line for the coil'
GUIDE_CURRENT_A = 1


def guide_cards(text):
    fence = r'^```[^`\n]*\n.*?(?:^```[ \t]*$|\Z)'
    # Ignore comments in the prose while retaining the literal contents of code fences.
    text = re.sub(rf'({fence})|<!--.*?(?:-->|\Z)', lambda match: match[1] or '', text, flags=re.M | re.S)
    heading = r'^ {0,3}#{1,6}(?:[ \t][^\n]*)?$'
    blocks = [block for block in re.split(rf'({fence}|{heading})|^[ \t]*$', text, flags=re.M | re.S)
              if block and block.strip()]
    candidates = []
    for index, block in enumerate(blocks):
        if block.startswith('```'):
            continue
        # Text through a Setext underline belongs to a heading.
        paragraph = re.split(r'^ {0,3}(?:=+|-+)[ \t]*$', block, flags=re.M)[-1]
        if ' '.join(paragraph.split()).startswith(GUIDE_LEAD_IN):
            candidates.append(index)
    assert len(candidates) == 1, f'{GUIDE}: expected one paragraph beginning "{GUIDE_LEAD_IN}"'
    following = candidates[0] + 1
    connection = following < len(blocks) and re.fullmatch(
        r'```spice[ \t]*\n(.*?)^```[ \t]*$', blocks[following], flags=re.M | re.S)
    assert connection, f'{GUIDE}: expected a SPICE fence immediately after "{GUIDE_LEAD_IN}"'
    cards = connection[1].splitlines()
    assert len(cards) == 2, f'{GUIDE}: expected two cards in the coil connection fence'
    return tuple(cards)


def guide_operating_point(native, label, cards):
    folder = native.work / label
    folder.mkdir()
    (folder / 'build').mkdir()
    (folder / 'build/pdk').symlink_to(native.pdk, target_is_directory=True)
    lines = ['Spiral guide operating point', *cards, f'Iguide 0 P {GUIDE_CURRENT_A}',
             '.control', 'set numdgt=17', 'op', 'print v(p)', 'quit', '.endc', '.end', '']
    (folder / 'probe.cir').write_text('\n'.join(lines))
    return native.invoke('ngspice', ['-n', '-Dno_spinit', '-b', 'probe.cir'], folder, 'ngspice')


def guide_voltage(result, label, expected):
    log = result.stdout + '\n' + result.stderr
    error = next((line.strip() for line in log.splitlines() if ERROR.search(line)), None)
    assert result.returncode == 0 and not error, (
        f'{GUIDE} ({label}): {error or f"ngspice exit {result.returncode}"}')
    rows = re.findall(r'(?im)^No\. of Data Rows[ \t]*:[ \t]*(\d+)[ \t]*$', log)
    values = re.findall(rf'(?im)^v\(p\)[ \t]*=[ \t]*({NUMBER})[ \t]*$', log)
    assert rows == ['1'] and len(values) == 1, f'{GUIDE} ({label}): missing a single operating point at P'
    voltage = float(values[0])
    assert math.isfinite(voltage) and voltage > 0, f'{GUIDE} ({label}): invalid V(P) {voltage}'
    compare((voltage / GUIDE_CURRENT_A,), (expected,), (R_REL,))
    return voltage


def check_guide_coil(native, data, controls):
    cards = guide_cards((ROOT / GUIDE).read_text(encoding='utf-8'))
    include, coil = cards
    lib = re.fullmatch(r'[ \t]*\.lib[ \t]+"(?P<path>[^"]+)"[ \t]+(?P<section>\S+)[ \t]*', include, re.I)
    assert lib, f'{GUIDE}: expected a quoted .lib path and section'
    path = Path(lib['path'])
    assert path.is_relative_to('build/pdk') and '..' not in path.parts, f'{GUIDE}: expected a path under build/pdk'
    tokens = coil.split()
    assert len(tokens) >= 4, f'{GUIDE}: expected an instance card with two terminals'
    instance, a, b, subckt, *values = tokens
    assert instance[0].lower() == 'x' and (a.lower(), b, subckt.lower()) == ('p', '0', 'ind_spiral'), (
        f'{GUIDE}: expected an ind_spiral instance connected to P and 0')
    parameters = {}
    for value in values:
        match = re.fullmatch(rf'(\w+)=({NUMBER})', value)
        assert match and match[1].upper() not in parameters, f'{GUIDE}: invalid or repeated dimension {value}'
        parameters[match[1].upper()] = Fraction(match[2])
    assert parameters.keys() == data.contracts['ind_spiral']['parameters'].keys(), (
        f'{GUIDE}: expected the declared ind_spiral dimensions')
    try:
        geometry = ind_spiral(root=data.root, **parameters)
    except ValueError as error:
        raise AssertionError(f'{GUIDE}: {error}') from error
    expected = resistance(data, geometry)

    voltage = guide_voltage(guide_operating_point(native, 'guide', cards), 'guide', expected)
    end = lib.end('path')
    passive = include[:end - len(path.name)] + 'zpdk45_passive.lib' + include[end:]
    result = guide_operating_point(native, 'guide-passive-only', (passive, coil))
    log = result.stdout + '\n' + result.stderr
    diagnostic = re.search(rf'(?im)^[ \t]*error: unknown subckt: {re.escape(instance)}'
                           r'[ \t]+\S+[ \t]+\S+[ \t]+ind_spiral(?:[ \t].*)?$', log)
    errors = [line for line in map(str.strip, log.splitlines())
              if ERROR.search(line) and line != 'Simulation interrupted due to error!']
    operating_point = re.search(r'(?im)^[ \t]*(?:No\. of Data Rows\b|v\(p\)[ \t]*=)', log)
    assert result.returncode > 0 and diagnostic and errors == [diagnostic[0].strip()] and not operating_point, (
        f'{GUIDE} (guide-passive-only): expected only an unknown subcircuit refusal for {instance} ind_spiral')
    controls.append('guide-passive-only')
    restored = guide_voltage(guide_operating_point(native, 'guide-restored', cards), 'guide-restored', expected)
    return dict(page=GUIDE, include_card=include, coil_card=coil, library=path.name, section=lib['section'],
                instance=instance, voltage_v=voltage, expected_rdc_ohm=expected, restored_voltage_v=restored,
                passive_only=dict(include_card=passive, exit_code=result.returncode, diagnostic=diagnostic[0].strip()))


def simulate(native, label, deck, count=1, reject=False):
    folder = native.work / label
    folder.mkdir()
    nodes = [f'v(p{i})' for i in range(count)]
    lines = [deck, '.control', 'set numdgt=17', 'set wr_singlescale', 'op',
             'wrdata r.dat ' + ' '.join(nodes), f'ac lin 1 {PROBE_HZ} {PROBE_HZ}',
             *(f'let l{i}=imag({node})/(2*pi*{PROBE_HZ})' for i, node in enumerate(nodes)),
             'wrdata l.dat ' + ' '.join(f'l{i}' for i in range(count)),
             'rusage all', 'quit', '.endc', '.end', '']
    (folder / 'probe.cir').write_text('\n'.join(lines))
    result = native.invoke('ngspice', ['-n', '-b', 'probe.cir'], folder, 'ngspice')
    log = result.stdout + result.stderr
    paths = [folder / name for name in ('r.dat', 'l.dat')]
    if reject:
        # Distinguish a refused device value from a crash or a missing model.
        if label == 'invalid-expression':
            diagnostic = 'Undefined parameter [undefined_width]' in log
        else:
            diagnostic = re.search(r'(?im)^\s*r\.\S+\.r_body\s+[^\n]*-?nan\s*$', log)
        assert result.returncode > 0 and diagnostic, label
        assert 'No. of Data Rows' not in log and not any(p.exists() for p in paths), label
        return label
    assert result.returncode == 0 and 'Error' not in log and log.count('No. of Data Rows : 1') == 2, label
    vectors = [list(map(float, path.read_text().split()[1:])) for path in paths]
    assert all(len(v) == count and all(math.isfinite(x) and x > 0 for x in v) for v in vectors), label
    timing = re.search(r'Subckt and Param expansion time\s*=\s*([\d.eE+-]+)', log)
    assert timing, label
    return list(zip(*vectors)), float(timing[1]) / count


def deck(library, section, parameters):
    lines = ['Spiral one-ampere impedance probes', f'.lib "{library}" {section}']
    for index, params in enumerate(parameters):
        values = ' '.join(f'{key}={value}' for key, value in params.items())
        lines.extend([f'I{index} 0 p{index} 1 AC 1', f'X{index} p{index} 0 ind_spiral {values}'])
    return '\n'.join(lines)


def compare(measured, reference, tolerances):
    errors = tuple(abs(value / target - 1) for value, target in zip(measured, reference, strict=True))
    for error, limit in zip(errors, tolerances, strict=True):
        assert math.isfinite(error) and error <= limit, (error, limit, measured, reference)
    return errors


def symbol_controls(native, sections, params, controls):
    record = dict(name='X1', contract='ind_spiral', symbol='ind_spiral.sym', flavor='passive',
                  values=params, nets={'A': 'outer', 'B': 'inner'})
    for section in sections:
        case = dict(section=section, library=LIBRARY, instances=[record])
        text = native.netlist(case, 'symbol-' + section)
        assert [line for line in text.splitlines() if line.startswith('X1 ')] == [device_expected(record)], section
        assert check_netlist(text, case, native.library_dir), section
    # Freeze the wire labels before swapping the symbol's physical pin positions.
    sch = native.generated / 'coil.sch'
    sch.write_text(schematic.schematic(case, native.symbol_dir))
    symbol = native.symbol_dir / record['symbol']
    original = symbol.read_text()
    boxes = [line.split(' {')[0] for line in original.splitlines() if line.startswith('B 5 ')]
    a, b = boxes
    try:
        symbol.write_text(original.replace(a, 'SWAP').replace(b, a).replace('SWAP', b))
        swapped = native.netlist_file(sch, 'swapped')
        assert not check_netlist(swapped, case, native.library_dir)
        assert check_netlist(swapped, dict(case, instances=[dict(record, nets={'A': 'inner', 'B': 'outer'})]),
                             native.library_dir)
    finally:
        symbol.write_text(original)
    controls.append('swapped-pins')
    extra = f'C {{model_selector_{Path(LIBRARY).stem}_{sections[0]}.sym}} 0 0 0 0 {{name=CONFLICT}}\n'
    native.selector_conflict(native.netlist(case, 'conflict', extra=extra), 'conflict', 'inductor')
    controls.append('conflicting-selectors')
    # A hand-edited schematic can bypass generator validation.
    sch.write_text(sch.read_text().replace(f' N={params["N"]}', ' N=2.5'))
    bad = native.netlist_file(sch, 'invalid-symbol')
    assert 'N=2.5' in bad
    return simulate(native, 'invalid-symbol-refusal', bad.rsplit('.end', 1)[0], reject=True)


def seeded_spacing_cases(rows, data):
    # Keep a seeded span, width and turn count. Set the gap in each width
    # band one grid step below its minimum to isolate that tier.
    tiers = sorted((rule['conditions']['width_gt_nm'], rule['id'])
                   for rule in data.geometry.rules.values()
                   if rule['kind'] == 'wide_space' and 'metal10' in rule['layers'])
    upper_widths = [width for width, _ in tiers[1:]] + [math.inf]
    gap_step = data.bounds('ind_spiral')['S']['grid']
    seeded = [row for row in rows if row.category == 'random' and not row.reason]
    for (lower, rule), upper in zip(tiers, upper_widths, strict=True):
        row = next(row for row in seeded if lower < row.parameters['W'] <= upper)
        params = dict(row.parameters, S=float(data.rule(rule) - gap_step))
        try:
            data.validate('ind_spiral', params)
        except ValueError as error:
            assert rule in str(error), (row.name, rule, str(error))
        else:
            raise AssertionError(f'{row.name}: PCell accepted underspacing for {rule}')
        yield f'{row.name}-{rule}', params


def refusal_cases(rows, default, data):
    seeded = Counter()
    for row in rows:
        if not row.reason or not all(type(v) in (float, int) and math.isfinite(v)
                                     for v in row.parameters.values()):
            continue
        if row.category == 'random':
            if seeded[row.reason] >= 2:
                continue
            seeded[row.reason] += 1
        yield row.name, row.parameters
    yield from seeded_spacing_cases(rows, data)
    for key in default:
        yield 'missing-' + key, {k: v for k, v in default.items() if k != key}
    yield 'close-to-grid', dict(default, DOUT=default['DOUT'] + 1e-7)
    # Just beyond the 1e-8 limit on the ratio to the drawing grid or to one turn.
    yield 'span-beyond-grid-rounding', dict(default, DOUT='32002.50000003')
    yield 'width-beyond-grid-rounding', dict(default, W='900.00000003', S=900)
    yield 'gap-beyond-grid-rounding', dict(default, S='802.50000003')
    yield 'almost-integer', dict(default, N='2.000000012')
    # Still within grid rounding, but beyond the relative range allowance.
    yield 'width-below-range-rounding', dict(default, W='799.999999999')
    yield 'gap-above-range-rounding', dict(default, DOUT=240000, S='12000.000000015')
    yield 'turns-below-range-rounding', dict(default, N='1.999999999997')
    yield 'turns-above-range-rounding', dict(default, N='8.00000000001')
    # The raw span clears the landing, but the snapped span does not.
    yield 'snapped-landing', dict(DOUT='49700.00000002', W=1600, S=1500, N=8)
    yield 'invalid-expression', dict(default, W='undefined_width')
    yield 'override', dict(default, N=1, _valid=1, p_n=2, raw_n=2)


def rounding_pairs(default):
    return {
        'span-k': (dict(default, DOUT=32002.5), dict(default, DOUT='32.0025k')),
        'span-expression': (default, dict(default, DOUT='{30u/1n}')),
        'width-u-gap-n': (dict(default, W=900, S=915), dict(default, W='900000000u', S='915000000000n')),
        'span-meg-turns-expression': (dict(default, DOUT=31252.5, N=3),
                                      dict(default, DOUT='0.0312525meg', N='{15n/5n}')),
        'lower-bounds': (default, dict(DOUT='29999.99999998', W='799.9999999995',
                                      S='799.9999999995', N='1.999999999999')),
        'upper-bounds': (dict(default, DOUT=240000, S=12000),
                         dict(default, DOUT='240000.00000002', S='12000.000000009')),
        'whole-turn': (default, dict(default, N='2.000000001')),
        'wide-spacing-threshold': (dict(default, W=900), dict(default, W='900.00000002')),
    }


def check_rounding_pairs(native, library, section, pairs):
    parameters = [params for pair in pairs.values() for params in pair]
    measured, _ = simulate(native, 'rounding-' + section,
                           deck(library, section, parameters), len(parameters))
    for name, plain, rounded in zip(pairs, measured[::2], measured[1::2], strict=True):
        assert plain == rounded, (section, name, plain, rounded)


def exact_grid_controls(native, library, sections, pairs):
    original = library.read_text()
    tolerant = 'abs(x/step-floor(x/step+0.5))<1e-8'
    exact = 'x==step*floor(x/step+0.5)'
    assert original.count(tolerant) == len(sections)
    mutant = native.work / 'exact-grid.lib'
    mutant.write_text(original.replace(tolerant, exact))
    for name, (plain, rounded) in pairs.items():
        simulate(native, 'exact-grid-plain-' + name, deck(mutant, 'typ', [plain]))
        yield simulate(native, 'exact-grid-' + name, deck(mutant, 'typ', [rounded]), reject=True)


def hierarchical_probe(native, library, default, reference):
    parent = ('Spiral inside a parameterized subcircuit\n'
              f'.lib "{library}" typ\n.subckt parent a b params: span=-1\n'
              f'Xcoil a b ind_spiral DOUT={{span+2.5}} W={default["W"]} S={default["S"]} N={default["N"]}\n'
              '.ends parent\nI0 0 p0 1 AC 1\nX0 p0 0 parent span=')
    hierarchical, _ = simulate(native, 'hierarchical', parent + str(default['DOUT'] - 2.5))
    compare(hierarchical[0], reference, (R_REL, L_REL))
    return simulate(native, 'hierarchical-off-grid', parent + str(default['DOUT'] - 1), reject=True)


def inductance_controls(native, library, sections, default, reference_l):
    for fault, old, new in (('scale', 'L_body mid b {_valid*_lh}', 'L_body mid b {1000*_valid*_lh}'),
                            ('turns', 'raw_n={N}', 'raw_n={N+1}')):
        original = library.read_text()
        assert original.count(old) == len(sections)
        mutant = native.work / (fault + '.lib')
        mutant.write_text(original.replace(old, new))
        measured, _ = simulate(native, fault, deck(mutant, 'typ', [default]))
        try:
            compare(measured[0][1:], (reference_l,), (L_REL,))
        except AssertionError:
            yield fault
        else:
            raise AssertionError(f'Inductance comparison accepted wrong {fault}')


def validate_coupon_controls(result):
    reported = result.get('controls')
    if not isinstance(reported, dict):
        raise AssertionError('controls must be a JSON object')
    required = ('open', 'bridge')
    for name in required:
        record = reported.get(name)
        if not isinstance(record, dict):
            raise AssertionError(f'controls.{name} must be a JSON object')
        if record.get('detected') is not True:
            raise AssertionError(f'controls.{name}.detected must be true')
    return required


def coupon_reader_controls(result):
    missing_open = deepcopy(result)
    del missing_open['controls']['open']
    string_bridge = deepcopy(result)
    string_bridge['controls']['bridge']['detected'] = 'false'
    for name, fault, field in (
            ('layout-reader-missing-open', missing_open, 'controls.open'),
            ('layout-reader-string-bridge', string_bridge, 'controls.bridge.detected')):
        try:
            validate_coupon_controls(fault)
        except AssertionError as error:
            if not str(error).startswith(field + ' '):
                raise AssertionError(f'{name} expected a failure at {field}, got {error}') from error
        else:
            raise AssertionError(f'{name} escaped detection at {field}')
        yield name


def stated_bend_excess(limits):
    limits = re.sub(r'<!--.*?(?:-->|\Z)', '', limits, flags=re.DOTALL)
    blocks = re.split(r'^[ \t]*$|^ {0,3}#{1,6}(?:[ \t].*)?$', limits, flags=re.MULTILINE)
    # A Setext underline makes the preceding lines of its block a heading.
    paragraphs = [' '.join(re.split(r'^ {0,3}(?:=+|-+)[ \t]*$', block, flags=re.MULTILINE)[-1].split())
                  for block in blocks]
    spiral = [paragraph for paragraph in paragraphs if paragraph.startswith('The square spiral ')]
    if len(spiral) != 1:
        raise AssertionError('Expected one square spiral limits paragraph in docs/limits.md')
    sentences = re.split(r'(?<=[.!?])\s+', spiral[0])
    claim = re.compile(r'\bthe extractor gave\b.*\bbend coupon\b.*', re.IGNORECASE)
    claims = [match[0] for sentence in sentences if (match := claim.search(sentence))]
    expected = 'Expected one five-place bend coupon measurement in the spiral limits paragraph'
    if len(claims) != 1:
        raise AssertionError(f'{expected}. Found {len(claims)} extractor claims.')
    figure = re.fullmatch(r'The extractor gave (-?[0-9]+\.[0-9]{5}) squares on the 1\.2 µm bend coupon\.', claims[0])
    if not figure:
        raise AssertionError(f'{expected}. The extractor claim has an invalid number or sentence format.')
    return figure[1]


def bend_coupon_ohms(result):
    try:
        bend = result['coupons']['bend']
        native = bend['native_ohm']
        total = bend['squares_count']['total_ohm']
    except (KeyError, TypeError) as error:
        raise AssertionError('coupon/resistance.json requires coupons.bend.native_ohm '
                             'and coupons.bend.squares_count.total_ohm') from error
    return positive(native, 'coupons.bend.native_ohm'), positive(total, 'coupons.bend.squares_count.total_ohm')


def bend_coupon_mismatch(stated, computed):
    if stated != computed:
        return (f'docs/limits.md gives {stated} squares for the bend coupon. '
                f'The coupon measured {computed} squares.')


def compare_bend_coupon(result, limits, sheet):
    stated = stated_bend_excess(limits)
    native, total = bend_coupon_ohms(result)
    excess = (native - total) / sheet
    if not math.isfinite(excess):
        raise AssertionError('Bend coupon excess must be finite')
    computed = f'{excess:.5f}'
    measurement = dict(native_ohm=native, total_ohm=total, sheet_ohm_per_square=sheet,
                       stated_squares=stated, computed_squares=computed)
    return measurement, bend_coupon_mismatch(stated, computed)


def check_bend_coupon(result, limits, sheet, controls):
    native, _ = bend_coupon_ohms(result)
    changed = deepcopy(result)
    changed['coupons']['bend']['native_ohm'] = native + 0.001 * sheet
    probe, probe_error = compare_bend_coupon(changed, limits, sheet)
    measured, error = compare_bend_coupon(result, limits, sheet)
    measured['raw_resistance_control'] = dict(probe, diagnostic=probe_error)
    if error:
        return measured, [error]
    expected = bend_coupon_mismatch(measured['stated_squares'], probe['computed_squares'])
    if not expected or probe_error != expected:
        return measured, ['bend-coupon-raw-resistance escaped detection']
    controls.append('bend-coupon-raw-resistance')
    return measured, []


def check_published_bend(work, controls):
    report = work / 'coupon/resistance.json'
    try:
        result = json.loads(report.read_text())
    except (OSError, ValueError) as error:
        raise AssertionError(f'Could not read coupon/resistance.json: {error}') from error
    metals = [row for row in load_stack()['rows']
              if row['type'] == 'conductor' and row['layer'] == 'metal10']
    if len(metals) != 1:
        raise AssertionError('Expected one metal10 conductor in tech/stack.json')
    sheet = number(metals[0]['sheet_res_ohm_sq'], 'metal10.sheet_res_ohm_sq')
    limits = (ROOT / 'docs/limits.md').read_text()
    return check_bend_coupon(result, limits, sheet, controls)


def extract_layouts(work, legal, nominal):
    layout_rows = [row for row in legal if row.category == 'corner']
    layout_rows += [row for row in legal if row.category == 'random'][:4]
    write_json(work / 'layout-input.json', [dict(name=r.name, parameters=r.parameters) for r in layout_rows])
    tool = Path(os.environ['TOOLS_PREFIX']).resolve() / 'bin/klayout'
    command([tool, '-b', '-r', ROOT/'checks/models/inductor/layout.py', '-rd', 'spiral_output='+str(work)],
            work / 'klayout.log', cwd=work)
    result = json.loads((work / 'layout.json').read_text())
    differences = []
    for row in layout_rows:
        model = nominal[row.name]
        value = result['ohms'][row.name]
        differences.append(dict(parameters=row.parameters, native_ohm=value, model_ohm=model,
                                delta_ohm=value-model, relative=abs(value/model-1)))
    worst = max(differences, key=lambda row: row['relative'])
    return result, differences, worst


def check_layout(result, differences, worst, controls):
    coupon_controls = result.get('controls')
    if not isinstance(coupon_controls, dict):
        coupon_controls = {}

    errors = []
    try:
        detections = validate_coupon_controls(result)
        reader_controls = list(coupon_reader_controls(result))
    except AssertionError as error:
        errors.append(str(error))
    else:
        controls.extend(reader_controls)
        controls.extend(detections)

    if not all(math.isfinite(row['relative']) and row['relative'] <= LAYOUT_REL for row in differences):
        errors.append(str(worst))
    return coupon_controls, errors


def run(out):
    work = Path(subprocess.check_output(['mktemp', '-d'], text=True,
                                        env={**os.environ, 'TMPDIR': str(out)}).strip())
    native = Native(work)
    versions = native.preflight()
    data = Inputs()
    controls = []
    guide_coil = check_guide_coil(native, data, controls)
    from generators.inductor.segments import inductance_h
    library = native.library_dir / LIBRARY
    sections = list(discover()[LIBRARY])
    rows = list(samples())
    legal = [row for row in rows if not row.reason]
    expected = []
    for row in legal:
        geometry = ind_spiral(**row.parameters)
        expected.append((resistance(data, geometry), inductance_h(geometry.segments)))
    # Override every default, including a fractional-nm drawing coordinate.
    symbol_sample = next(r for r in legal if r.category == 'random'
                         and all(r.parameters[k] != v for k, v in legal[0].parameters.items())
                         and any(v % 1 for v in r.parameters.values()))
    refused = [symbol_controls(native, sections, symbol_sample.parameters, controls)]

    default = legal[0].parameters
    pairs = rounding_pairs(default)
    peaks = [0., 0.]
    expansion = {}
    nominal = {}
    for section in sections:
        measured, expansion[section] = simulate(native, 'screen-' + section,
            deck(library, section, [r.parameters for r in legal]), len(legal))
        for row, values, reference in zip(legal, measured, expected, strict=True):
            errors = compare(values, reference, (R_REL, L_REL))
            peaks = list(map(max, peaks, errors))
            if section == 'typ':
                nominal[row.name] = values[0]
        check_rounding_pairs(native, library, section, pairs)

    (tank_coil,), _ = simulate(native, 'tank-coil', deck(library, 'typ', [tank_design.COIL]))
    tank_reference = tank_bench.components()
    compare(tank_coil, (tank_reference.r, tank_reference.l), (R_REL, L_REL))

    refused.extend(simulate(native, name, deck(library, 'typ', [params]), reject=True)
                   for name, params in refusal_cases(rows, default, data))
    refused.append(hierarchical_probe(native, library, default, expected[0]))
    controls.extend(inductance_controls(native, library, sections, default, expected[0][1]))
    controls.extend(exact_grid_controls(native, library, sections, pairs))
    result, differences, worst = extract_layouts(work, legal, nominal)
    versions['klayout'] = result['klayout']
    coupon_controls, errors = check_layout(result, differences, worst, controls)
    bend_coupon = None
    try:
        bend_coupon, bend_errors = check_published_bend(work, controls)
    except (AssertionError, OSError, ValueError) as error:
        errors.append(str(error))
    else:
        errors.extend(bend_errors)
    measurements = dict(max_relative_rdc=peaks[0], max_relative_l=peaks[1],
                        expansion_seconds_per_instance=expansion, worst_layout=worst,
                        guide_coil=guide_coil,
                        tank_coil=dict(rdc_ohm=tank_coil[0], inductance_h=tank_coil[1]),
                        layout=differences, coupon_controls=coupon_controls, bend_coupon=bend_coupon,
                        refusals=refused, negative_controls=controls, rounding_pairs=list(pairs))
    write_json(out / 'measurements.json', measurements)
    counts = dict(simulated_coils=len(legal)*len(sections), extracted_layouts=len(differences),
                  refused=len(refused), negative_controls=len(controls), rounding_pairs=len(pairs)*len(sections))
    if errors:
        raise CheckFailure(errors, counts, versions, measurements=measurements)
    return dict(tool_versions=versions, counts=counts, measurements=measurements)


if __name__ == '__main__':
    raise SystemExit(main('models/inductor', run))
