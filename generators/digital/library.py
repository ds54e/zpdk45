# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Resolve the timing views of the installed standard-cell release."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil

from generators.digital.flow.kit_select import (EULER_FIRST, LATER_RELEASE_MASTERS, _lef_tokens,
                                                _liberty_tokens)
from generators.digital.liberty.config import ALL_NAMES as SHIPPED_CELLS, CORNERS
from generators.digital.stdcells.generate import ALL_NAMES

LIBERTY_PATH = Path('libs.ref/zpdk45_std/liberty')
PUBLISH = ('python -m generators.digital.liberty.characterize --grid final --cell-set final '
           '--out build/timing-final --publish-final --view default (or --view min --view max)')
# Kit 5.0 installs the Euler v2 cells with their own timing release under liberty/v50.
EULER_NAMES = (*ALL_NAMES, *LATER_RELEASE_MASTERS)
EULER_SET = 'v50_euler_v2'
EULER_GRID = dict(name='v50_euler_v2_7x7', slews_ps=[2, 5, 10, 20, 40, 80, 120],
                  loads_ff=[0.5, 2, 4, 8, 16, 48, 128])
# Table axes of the 5.0 files: the grid above in the files' units of ns and pF.
EULER_AXES = {'input_net_transition': 'slews_ps', 'constrained_pin_transition': 'slews_ps',
              'related_pin_transition': 'slews_ps', 'input_transition_time': 'slews_ps',
              'total_output_net_capacitance': 'loads_ff'}
# The shared templates, with the quantity on each axis in table order.
EULER_TEMPLATES = {
    'delay': ('input_net_transition', 'total_output_net_capacitance'),
    'constraint': ('constrained_pin_transition', 'related_pin_transition'),
    'power_input': ('input_transition_time',),
    'power_output': ('input_transition_time', 'total_output_net_capacitance'),
}
# The group that must declare each template, and the template that each timing table must name.
EULER_DECLARATIONS = {name: 'power_lut_template' if name.startswith('power') else 'lu_table_template'
                      for name in EULER_TEMPLATES}
EULER_TIMING_TABLES = {'cell_rise': 'delay', 'cell_fall': 'delay', 'rise_transition': 'delay',
                       'fall_transition': 'delay', 'rise_constraint': 'constraint', 'fall_constraint': 'constraint'}
EULER_POWER_TABLES = ('rise_power', 'fall_power')
# OpenSTA times an input without these as a smaller load, with no message.
EULER_INPUT_CAPS = frozenset(('capacitance', 'rise_capacitance', 'fall_capacitance'))
# SHA-256 of the timing groups of one 5.0 file: cell, pin, attributes and table names, without the values.
EULER_ARCS_SHA256 = '236bcdcacf0520bc70341325b1bc91e8b05d61cc0cd2c73d371887d29836ce17'
# SHA-256 of the signal pins (cell, pin, direction) that the Euler v2 cell sources declare, not the timing files.
EULER_PORTS_SHA256 = '9597b8cd8264c297e9bbe457d0d7e3a06850eed082efdb771a087765dfadb93a'
# SHA-256 of every group and attribute of a 5.0 file in order, with the words after these names masked.
# Measured numbers and the names of the corner differ between the three files; nothing else does.
EULER_SEMANTICS_SHA256 = '4402efbe5488f330e15127173aea9a8acf68da525776532192b64f38d92aed0e'
EULER_VALUES = frozenset(('area', 'capacitance', 'rise_capacitance', 'fall_capacitance', 'value', 'values',
                          'nom_voltage', 'nom_temperature', 'voltage', 'temperature', 'default_operating_conditions'))
# Areas and table samples have their own checks. `process` and `nom_process` are held by value too.
EULER_NUMBERS = EULER_VALUES - {'area', 'values', 'default_operating_conditions'} | {'process', 'nom_process'}
# The number forms that OpenSTA reads; it drops any other table sample with only a warning.
STA_NUMBER = re.compile(r' *-?(\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)? *', re.ASCII)
LEF_AREA_TOLERANCE_UM2 = Decimal('0.000001')


class LibraryError(ValueError):
    """The installed or publishable release cannot supply the requested views."""


@dataclass(frozen=True)
class Libraries:
    directory: Path
    record: dict
    files: dict

    def path(self, corner, view='max'):
        if corner not in CORNERS or view not in ('min', 'max'):
            raise ValueError('Unknown Liberty corner or timing mode')
        selected = 'default' if self.record['views'] == ['default'] else view
        return self.directory/self.files[corner, selected]

    def timing(self, corner):
        late = self.path(corner, 'max')
        early = self.path(corner, 'min')
        return (late,) if early == late else (early, late)


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise LibraryError(f'Duplicate JSON key {key!r} in the Liberty release record.')
        fields[key] = value
    return fields


def _read_inventory(directory):
    try:
        receipt = json.loads((directory/'record.json').read_text(), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        raise LibraryError(f'Missing Liberty release record. Publish with {PUBLISH}, then run make pdk.') from None
    except LibraryError:
        raise
    except (OSError, ValueError) as exc:
        raise LibraryError('Cannot read the Liberty release record.') from exc
    try:
        schema = receipt['schema']
        names = SHIPPED_CELLS if schema == 2 else tuple(receipt['cell_set']['cells'])
        euler = schema != 2 and receipt['cell_set'].get('name') == EULER_SET
        expected = EULER_NAMES if euler else ALL_NAMES
        if names != expected:
            if len(names) == len(expected) and set(names) == set(expected):
                raise LibraryError(
                    'Liberty release inventory and standard-cell views contain the same '
                    f'{len(names)} cells in a different order. Publish with {PUBLISH}.')
            missing = ', '.join(n for n in expected if n not in names) or 'none'
            extra = ', '.join(n for n in names if n not in expected) or 'none'
            raise LibraryError(
                f'Liberty release inventory ({len(names)} cells) differs from standard-cell views '
                f'({len(expected)} cells). Missing from Liberty: {missing}. '
                f'Extra in Liberty: {extra}. Publish with {PUBLISH}.')
    except LibraryError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise LibraryError(f'Invalid Liberty release record: {exc}.') from exc
    return receipt


def _statements(text, label):
    """Yield the enclosing groups and attribute words. A group opening has no words."""
    words, groups = [], []
    for token in _liberty_tokens(text):
        if token not in ('{', '}', ';'):
            words.append(token)
            continue
        if token == '{':
            if len(words) < 3 or words[1] != '(' or words[-1] != ')':
                raise LibraryError(f'{label}: malformed Liberty group header {words}')
            groups.append((words[0], ' '.join(word.strip('"') for word in words[2:-1])))
            yield groups, []
        else:
            # OpenSTA also reads an attribute that a closing brace ends without a semicolon.
            if words:
                if len(words) < 3 or (words[1] != ':' and (words[1] != '(' or words[-1] != ')')):
                    raise LibraryError(f'{label}: malformed Liberty attribute {words}')
                yield groups, [word.strip('"') for word in words]
            if token == '}':
                if not groups:
                    raise LibraryError(f'{label}: unmatched Liberty closing brace')
                groups.pop()
        words = []
    if groups:
        raise LibraryError(f'{label}: unclosed Liberty group')
    if words:
        raise LibraryError(f'{label}: unterminated Liberty statement')


def _sta_float(text):
    """Whether OpenSTA reads `text` as a 32-bit float: neither too large nor, unless zero, too small."""
    match = STA_NUMBER.fullmatch(text)
    return bool(match) and (1.2e-38 <= abs(float(text)) <= 3.4e38 or not match[1].strip('0.'))


def _sealed(depth, group, words):
    """One entry of the structure digest: a group opening or an attribute, without numbers and corner names.

    Only a plain name or number is masked; any other word stays, so a damaged value does not pass as a measured one.
    """
    if words:
        start = 1 if words[0] in EULER_VALUES else len(words)
    else:
        words, start = ['{', *group], 2 if group[0] in ('library', 'operating_conditions') else 3
    masked = ('#' if re.fullmatch(r'\w+', word) or all(map(_sta_float, word.split(','))) else word
              for word in words[start:])
    return (depth, *words[:start], *masked)


def _check_masked(statements, corner, label):
    """Check what the structure digest masks, table samples apart (the table rule reads those).

    The names and conditions must be those of `corner`; without it, the default operating condition names it.
    OpenSTA reports other power for an undefined condition, another supply or a value that is not a number.
    """
    names, conditions = {}, {}
    for inside, argument, words in statements:
        if not words:
            if inside in ('library', 'operating_conditions'):
                names[inside] = argument
        elif words[0] == 'default_operating_conditions':
            names[words[0]] = ' '.join(words[2:])
        elif words[0] in EULER_NUMBERS:
            name = words[0]
            if len(words) != 3 or not _sta_float(words[2]):
                raise LibraryError(f'{label}: {name} of {inside} is not one 32-bit float')
            number = float(words[2])
            # The load rule holds the capacitances above zero; the conditions are compared below.
            if name == 'value' and number < 0:
                raise LibraryError(f'{label}: {name} of {inside} is out of range')
            if name.endswith(('process', 'voltage', 'temperature')):
                conditions[name] = number
    corner = corner or names.get('default_operating_conditions')
    if corner not in CORNERS:
        raise LibraryError(f'{label}: unknown operating condition {corner}')
    voltage, temperature, identity = CORNERS[corner]
    if names != {'library': f'zpdk45_v50_{identity}', 'default_operating_conditions': corner,
                 'operating_conditions': corner}:
        raise LibraryError(f'{label}: library or operating condition names differ from the {corner} corner')
    expected = dict(process=1, voltage=voltage, temperature=temperature)
    if conditions != {prefix+name: number for prefix in ('', 'nom_') for name, number in expected.items()}:
        raise LibraryError(f'{label}: process, voltage or temperature differ from the {corner} corner')


def check_euler_arcs(arcs, directions, max_caps, sealed, statements, corner, label):
    """Refuse a missing, added or changed timing group (with its set of rise and fall tables), signal pin,
    maximum load, or any other group or attribute, such as a logic function or a flip-flop statement.

    OpenSTA reports no error for an absent arc; the paths through it only disappear from the report.
    So do the paths through an input that is declared as output.
    """
    ports = sorted((*key, direction) for key, direction in directions.items())
    if sha256(repr(ports).encode()).hexdigest() != EULER_PORTS_SHA256:
        raise LibraryError(f'{label}: signal pins or their directions differ from the Euler v2 cell ports')
    found = sorted((*arc[:2], *sorted(arc[2:])) for arc in arcs)
    if sha256(repr(found).encode()).hexdigest() != EULER_ARCS_SHA256:
        raise LibraryError(f'{label}: timing groups or their tables differ from the Euler v2 arcs')
    # OpenSTA judges an output load against the end of the grid, in the validated units.
    limit = Decimal(str(max(EULER_GRID['loads_ff']))).scaleb(-3)
    outputs = {key for key, direction in directions.items() if direction == 'output'}
    for cell, pin in sorted(outputs | max_caps.keys()):
        value = max_caps.get((cell, pin), '')
        if not _sta_float(value) or Decimal(value) != limit:
            raise LibraryError(f'{label}: max_capacitance of {cell}/{pin} is not the largest load of the grid')
    if sha256(repr(sealed).encode()).hexdigest() != EULER_SEMANTICS_SHA256:
        raise LibraryError(f'{label}: logic functions or other cell and pin attributes differ from the Euler v2 release')
    _check_masked(statements, corner, label)


def check_euler_timing(text, areas=None, label='liberty/v50', corner=None):
    """Refuse a 5.0 timing file with other units, axes, templates, arcs, tables, pins, loads, attributes, operating
    conditions (of `corner`) or (with `areas`) areas.

    Constraints are unitless, so a file in ps and fF would change every clock period without a message.
    """
    units, templates, found = [], {}, {}
    declared, directions, power, tables, arcs, pins, loads, sealed = set(), {}, [], [], [], [], set(), []
    statements, max_caps = [], {}
    try:
        for groups, words in _statements(text, label):
            inside, argument = groups[-1]
            sealed.append(_sealed(len(groups), groups[-1], words))
            statements.append((inside, argument, words))
            if not words:
                enclosing = [kind for kind, _ in groups[1:-1]]
                if inside.endswith('_template'):
                    if enclosing or EULER_DECLARATIONS.get(argument) != inside or argument in declared:
                        raise LibraryError(f'{label}: {inside} ({argument}) is not the declaration of a shared template')
                    declared.add(argument)
                elif (inside in EULER_TIMING_TABLES or inside in EULER_POWER_TABLES
                      or enclosing[-1:] in (['timing'], ['internal_power'])):
                    if enclosing == ['cell', 'pin', 'internal_power'] and inside in EULER_POWER_TABLES:
                        power.append((groups[1][1], groups[2][1], inside, argument))
                    elif enclosing != ['cell', 'pin', 'timing'] or EULER_TIMING_TABLES.get(inside) != argument:
                        raise LibraryError(f'{label}: unsupported table or table template {inside} ({argument})')
                    else:
                        arcs[-1].append(inside)
                    tables.append((groups[1][1], groups[2][1], inside, argument, []))
                # In OpenSTA these can redefine a signal pin: a bus or bundle, or a supply pin of its name.
                elif inside in ('bus', 'bundle') or inside == 'pg_pin' and argument not in ('VDD', 'VSS'):
                    raise LibraryError(f'{label}: unsupported {inside} ({argument})')
                elif inside == 'timing' and enclosing == ['cell', 'pin']:
                    arcs.append([groups[1][1], groups[2][1]])
                elif inside == 'pin' and enclosing == ['cell']:
                    pins.append((groups[1][1], argument))
                continue
            name = words[0]
            if name == 'direction' and inside == 'pin' and len(groups) == 3:
                directions[groups[1][1], argument] = words[2]
            elif name == 'values' and (inside in EULER_TIMING_TABLES or inside in EULER_POWER_TABLES):
                tables[-1][-1].append(words)
            elif name in ('time_unit', 'capacitive_load_unit', 'voltage_unit'):
                units.append((len(groups), *words))
            elif name.startswith(('variable_', 'index_')):
                if len(groups) != 2 or not inside.endswith('_template'):
                    raise LibraryError(f'{label}: a table axis outside the shared templates')
                entries = templates.setdefault(groups[-1][1], {})
                if name in entries:
                    raise LibraryError(f'{label}: repeated {name} of the {groups[-1][1]} table axis template')
                entries[name] = words[2:-1] if words[1] == '(' else words[2:]
            elif name == 'area':
                if len(words) != 3 or not _sta_float(words[2]):
                    raise LibraryError(f'{label}: area of {inside} is not one 32-bit float')
                area = Decimal(words[2])
                if area <= 0:
                    raise LibraryError(f'{label}: area of {inside} is out of range')
                if len(groups) == 2 and inside == 'cell':
                    if argument in found:
                        raise LibraryError(f'{label}: repeated area of {argument}')
                    found[argument] = area
            elif name.endswith(('capacitance', 'capacitance_range')) and inside == 'pin':
                # OpenSTA lets a range replace the load; the 5.0 files hold none.
                if name.endswith('_range'):
                    raise LibraryError(f'{label}: unsupported {name} of a pin')
                if name == 'max_capacitance':
                    max_caps[groups[1][1], argument] = words[2]
                elif not (_sta_float(words[2]) and float(words[2]) > 0.0):
                    raise LibraryError(f'{label}: {name} of a pin is not a 32-bit float above zero')
                load = (groups[1][1], argument, name)
                if load in loads:
                    raise LibraryError(f'{label}: repeated {name} of {groups[1][1]}/{argument}')
                loads.add(load)
            elif inside == 'timing' and len(groups) == 4:
                arcs[-1].append(' '.join(words))
        # A second group of a pin drops its loads in OpenSTA, and so does the loss of its direction here.
        if sorted(pins) != sorted(directions) or not set(directions.values()) <= {'input', 'output'}:
            raise LibraryError(f'{label}: a pin is repeated or is not declared as input or output')
        for (cell, pin), direction in directions.items():
            if direction == 'input' and not all((cell, pin, name) in loads for name in EULER_INPUT_CAPS):
                raise LibraryError(f'{label}: input {cell}/{pin} lacks one of its three capacitances')
        # Only the power tables of an output pin have a load axis.
        for cell, pin, table, template in power:
            if template != ('power_output' if directions[cell, pin] == 'output' else 'power_input'):
                raise LibraryError(f'{label}: wrong table template {table} ({template}) of {cell}/{pin}')
        # OpenSTA only warns about a short or absent table, and then times the arc with zero delay.
        for cell, pin, table, template, values in tables:
            sizes = [len(EULER_GRID[EULER_AXES[axis]]) for axis in EULER_TEMPLATES[template]]
            count, size = sizes if len(sizes) == 2 else (1, *sizes)
            words = values[0] if len(values) == 1 else []
            rows = [row.split(',') for row in words[2:-1:2]]
            if (len(words) != 2*count+2 or words[1::2] != ['(', *[',']*(count-1), ')']
                    or any(len(row) != size or not all(map(_sta_float, row)) for row in rows)):
                raise LibraryError(f'{label}: {table} of {cell}/{pin} is not {count} rows of {size} values')
            # A transition time is a duration (other tables may be signed); OpenSTA clamps a negative one to zero.
            if table in ('rise_transition', 'fall_transition') and any(float(v) <= 0.0 for row in rows for v in row):
                raise LibraryError(f'{label}: {table} of {cell}/{pin} has a transition time that is not above zero')
        if any((f'cell_{edge}' in arc) != (f'{edge}_transition' in arc) for arc in arcs for edge in ('rise', 'fall')):
            raise LibraryError(f'{label}: a timing group lacks the delay or the transition table of an edge')
        # The power engine reads energy in voltage_unit squared times the capacitance unit, here 1 pJ.
        if sorted(units) != [(1, 'capacitive_load_unit', '(', '1', ',', 'pf', ')'), (1, 'time_unit', ':', '1ns'),
                             (1, 'voltage_unit', ':', '1V')]:
            raise LibraryError(f'{label}: units differ from 1ns, 1pF and 1V')
        if set(templates) != set(EULER_TEMPLATES):
            raise LibraryError(f'{label}: table axis templates are missing or extra')
        for template, axes in EULER_TEMPLATES.items():
            entries = templates[template]
            if set(entries) != {f'{kind}_{i}' for kind in ('variable', 'index') for i in range(1, len(axes)+1)}:
                raise LibraryError(f'{label}: table axis count of {template} differs')
            for i, axis in enumerate(axes, 1):
                if entries[f'variable_{i}'] != [axis]:
                    raise LibraryError(f'{label}: table axis {i} of {template} is not {axis}')
                points = ''.join(entries[f'index_{i}']).split(',')
                grid = [Decimal(str(point)).scaleb(-3) for point in EULER_GRID[EULER_AXES[axis]]]
                if not all(map(_sta_float, points)) or [Decimal(v) for v in points] != grid:
                    raise LibraryError(f'{label}: table axis of {template} differs from the recorded grid')
    except (IndexError, KeyError, InvalidOperation) as exc:
        raise LibraryError(f'{label}: unreadable units, axes, tables or areas: {exc!r}') from exc
    if areas is not None:
        if set(found) != set(areas):
            raise LibraryError(f'{label}: cells with an area differ from the LEF macros')
        wrong = sorted(name for name in areas if not abs(found[name]-areas[name]) <= LEF_AREA_TOLERANCE_UM2)
        if wrong:
            raise LibraryError(f'{label}: area differs from the LEF for ' + ', '.join(wrong))
    check_euler_arcs(arcs, directions, max_caps, sealed, statements, corner, label)


def lef_areas(lef):
    """Cell areas of the installed LEF; refuse any inventory other than the Euler v2 cells.

    A later SIZE statement of a macro replaces an earlier one, as in the LEF reader of the router.
    """
    words, areas, macro = _lef_tokens(lef), {}, None
    try:
        for position, word in enumerate(words):
            if word == 'MACRO' and macro is None:
                macro = words[position+1]
            elif word == 'END' and words[position+1:position+2] == [macro]:
                macro = None
            elif word == 'SIZE' and macro is not None:
                width, by, height, end = words[position+1:position+5]
                if (by, end) != ('BY', ';'):
                    raise LibraryError(f'The installed LEF has a malformed SIZE of {macro}.')
                areas[macro] = Decimal(width)*Decimal(height)
    except (IndexError, InvalidOperation, ValueError) as exc:
        raise LibraryError(f'Cannot read the cell sizes of the installed LEF: {exc}') from exc
    if set(areas) != set(EULER_NAMES):
        raise LibraryError('The installed LEF does not hold the Euler v2 cells.')
    return areas


def check_euler_areas(out):
    """Require each installed 5.0 timing file to state the installed LEF area of all cells."""
    target = Path(out)/LIBERTY_PATH
    areas = lef_areas((target.parent/'lef/zpdk45_std.lef').read_text())
    for (corner, _), name in read(target).files.items():
        check_euler_timing((target/name).read_text(), areas, name, corner)


def install(out, *, root, selected=None):
    """Check cell order before the generator verifies and installs the release."""
    from generators.digital.liberty import record

    if selected is not None and selected >= EULER_FIRST:
        return _install_euler(Path(out)/LIBERTY_PATH, Path(root))
    _read_inventory(Path(root)/'liberty')
    try:
        target = record.install(out, root=root)
    except ValueError as exc:
        if str(exc) != record.STALE:
            raise
        raise LibraryError(f'{exc} Publish with {PUBLISH}.') from exc
    # A 5.0 build into the same directory leaves its own timing files.
    for path in target.glob('zpdk45_v50_*.lib'):
        path.unlink()
    return target


def _install_euler(target, root):
    """Install the Euler v2 timing release after checking every recorded file."""
    source = root/'liberty/v50'
    libraries = read(source)
    receipt = libraries.record
    if receipt['cell_set']['name'] != EULER_SET:
        raise LibraryError('liberty/v50 does not hold the Euler v2 timing release.')
    try:
        bound = {source/name: entry['sha256'] for name, entry in receipt['files'].items()}
        bound.update((root/'liberty/v40'/name, digest)
                     for name, digest in receipt['provenance']['v40_source_sha256'].items())
        for path, digest in bound.items():
            if sha256(path.read_bytes()).hexdigest() != digest:
                raise LibraryError(f'{path.name} differs from the Liberty release record.')
        for name, entry in receipt['files'].items():
            check_euler_timing((source/name).read_text(), label=name, corner=entry['corner'])
    except (AttributeError, KeyError, OSError, TypeError) as exc:
        raise LibraryError(f'Cannot verify the Euler v2 timing release: {exc!r}.') from exc
    target.mkdir(parents=True, exist_ok=True)
    for name in ('record.json', *receipt['files']):
        shutil.copyfile(source/name, target/name)
    # Only the listed libraries may remain beside the record.
    for path in target.glob('zpdk45_*.lib'):
        if path.name not in receipt['files']:
            path.unlink()
    return target


def read(directory):
    """Read and validate the inventory and file map before a consumer starts."""
    directory = Path(directory)
    receipt = _read_inventory(directory)
    try:
        views = receipt['views']
        if (receipt['schema'] != 4 or receipt['cell_set']['name'] not in ('final', EULER_SET)
                or views not in (['default'], ['min', 'max'])):
            raise ValueError('Unsupported release schema or views')
        from generators.digital.liberty.characterize.config import GRIDS
        grid = GRIDS['final']
        final = dict(name='final', slews_ps=list(grid.slews_ps), loads_ff=list(grid.loads_ff))
        if receipt['cell_set']['name'] == EULER_SET:
            if receipt['grid'] != EULER_GRID or views != ['default']:
                raise ValueError('Invalid Euler v2 grid or views')
        elif receipt['grid'] != final:
            raise ValueError('Invalid final grid')
        files = {}
        for name, entry in receipt['files'].items():
            key = entry['corner'], entry['view']
            if (key in files or not re.fullmatch(r'[A-Za-z0-9_.-]+\.lib', name)
                    or not (directory/name).is_file()):
                raise ValueError('Duplicate, unsafe or missing library file')
            files[key] = name
        if files.keys() != {(corner, view) for corner in CORNERS for view in views}:
            raise ValueError('Incomplete corner and view inventory')
    except (KeyError, TypeError, ValueError) as exc:
        raise LibraryError(f'Invalid Liberty release record: {exc}.') from exc
    return Libraries(directory, receipt, files)
