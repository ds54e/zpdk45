# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the SRAM install contract with isolated observations and fault pairs."""
from copy import deepcopy
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from shutil import copytree
from struct import pack
import sys
from tempfile import TemporaryDirectory
from time import process_time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks.sram import v15_family_install_contract as install_contract
from checks.sram.v15_family_install_contract import InstallVerdict, verify
from generators.digital.stdcells.generate import ALL_NAMES
from generators.digital.stdcells.lef import generate as standard_lef
from generators.digital.techlef.generate import generate as technology_lef
from generators.sram.contract import load_contract
from generators.sram.install import _loader_bytes
from generators.sram.liberty_release import read_release_pairs


MEMBERS = ('4x2', '8x2', '8x4')
TAGS = {'tt': 'tt_1p00V_27C', 'ss': 'ss_0p90V_125C', 'ff': 'ff_1p10V_m40C'}
MASTER = {m: 'ZPDK45_SRAM_' + m.upper() for m in MEMBERS}
LIB = {'4x2': 'zpdk45_sram', '8x2': 'zpdk45_sram_8x2', '8x4': 'zpdk45_sram_8x4'}
DIR = {m: 'libs.ref/' + name for m, name in LIB.items()}
TECH_LEF = 'libs.tech/lef/zpdk45.tech.lef'
STD_LEF = 'libs.ref/zpdk45_std/lef/zpdk45_std.lef'
LOADER = 'libs.tech/openroad/zpdk45_sram.tcl'
UNKNOWN = 'ZPDK45_SRAM_UNKNOWN'
LOCATIONS = dict(kit='/captured/relocated', checkout='/sources/current',
                 previous_checkout='/sources/previous', roundtrip_kit='/captured/disposable')


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')


def digest(data):
    return sha256(data).hexdigest()


def liberty(library, corner, side):
    return f'libs.ref/{library}/liberty/{library}__{TAGS[corner]}__{side}.lib'


def views(member):
    name = MASTER[member]
    return dict(gds=f'gds/{name}.gds', lef=f'lef/{name}.lef', cdl=f'cdl/{name}.cdl',
                behavior=f'verilog/{name}.v', blackbox=f'verilog/{name}_blackbox.v')


def artifact(member, kind):
    return f'{DIR[member]}/{views(member)[kind]}'


def project_contract(member):
    contract = json.loads((ROOT / 'generators/sram/macro.json').read_bytes())
    words, bits = (int(number) for number in member.split('x'))
    contract.update(master=MASTER[member], library=DIR[member] + '/', words=words, bits_per_word=bits)
    for port, width in zip(contract['ports_in_order'][3:6], ((words - 1).bit_length(), bits, bits), strict=True):
        port.update(width=width, range=[width - 1, 0])
    return contract


def pins(member):
    result = []
    for port in project_contract(member)['ports_in_order']:
        name = port['name']
        if 'range' in port:
            result.extend(f'{name}[{i}]' for i in range(port['range'][0], -1, -1))
        else:
            result.append(name)
    return result


def gds_cell(name):
    def record(kind, dtype=0, payload=b''):
        return pack('>HBB', 4 + len(payload), kind, dtype) + payload

    cell = name.encode('ascii')
    cell += b'\0' * (len(cell) % 2)
    return b''.join((record(0, 2, pack('>H', 600)), record(1, 2, bytes(24)),
                     record(2, 6, b'fixture\0'), record(3, 5, bytes(16)), record(5, 2, bytes(24)),
                     record(6, 6, cell), record(7), record(4)))


def family_liberty(path, corner, master):
    name = Path(path).stem
    return (f'library ({name}) {{\n'
            f'  operating_conditions ({corner}) {{ voltage : 1; }}\n'
            f'  cell ({master}) {{\n'
            '    pg_pin (VDD) { pg_type : primary_power; }\n'
            '    pg_pin (VSS) { pg_type : primary_ground; }\n'
            '    pin ("CLK") { internal_power () { when : "CS & WE"; } }\n'
            '  }\n'
            '}\n').encode()


def original_loader():
    with TemporaryDirectory() as directory:
        kit = Path(directory).resolve()
        copytree(ROOT / 'tech', kit / 'tech')
        copytree(ROOT / 'liberty', kit / Path(STD_LEF).parents[1] / 'liberty')
        macro = kit / DIR['4x2']
        copytree(ROOT / 'sram/liberty', macro / 'liberty')
        for path, raw in ((TECH_LEF, technology_lef().encode()), (STD_LEF, b'')):
            target = kit / path
            target.parent.mkdir(parents=True)
            target.write_bytes(raw)
        contract = load_contract()
        pairs = read_release_pairs(macro / 'liberty', contract)
        return _loader_bytes(kit, macro, contract, pairs)


def family_loader(files, legacy_loader):
    # Reuse the kit-relative root and Liberty hash command from the original loader.
    helpers = legacy_loader.split(b'proc zpdk45::load_sram ', 1)[0]
    lines = [
        'proc zpdk45::load_sram {corner {masters {' + MASTER['4x2'] + '}}} {',
        '  variable sram_kit',
        '  set timing {',
    ]
    libraries = {'standard': 'zpdk45_std', **{MASTER[member]: LIB[member] for member in MEMBERS}}
    for corner in TAGS:
        lines.append(f'    {corner} {{')
        for name, library in libraries.items():
            lines.append(f'      {name} {{')
            for side in ('min', 'max'):
                path = liberty(library, corner, side)
                lines.append(f'        {side} {path} {digest(files[path])}')
            lines.append('      }')
        lines.append('    }')
    lines += ['  }', '  set lefs {']
    lines.extend(f'    {MASTER[member]} {artifact(member, "lef")}' for member in MEMBERS)
    lines += [
        '  }',
        '  set shared [dict get $timing $corner standard]',
        '  set selected {}',
        '  set macro_lefs {}',
        '  foreach master $masters {',
        '    if {![dict exists $lefs $master]} { error "Unknown SRAM master: $master" }',
        '    lappend selected {*}[dict get $timing $corner $master]',
        '    lappend macro_lefs [dict get $lefs $master]',
        '  }',
        '  foreach {side path checksum} [concat $shared $selected] {',
        '    check_sram_liberty [file join $sram_kit $path] $checksum',
        '  }',
        '  foreach {side path checksum} $shared { read_liberty -$side [file join $sram_kit $path] }',
        '  set openroad [llength [info commands ::read_lef]]',
        '  if {$openroad} {',
        f'    read_lef [file join $sram_kit {TECH_LEF}]',
        f'    read_lef [file join $sram_kit {STD_LEF}]',
        '  }',
        '  foreach {side path checksum} $selected { read_liberty -$side [file join $sram_kit $path] }',
        '  if {$openroad} {',
        '    foreach path $macro_lefs { read_lef [file join $sram_kit $path] }',
        '  }',
        '}',
        '',
    ]
    return helpers + '\n'.join(lines).encode('ascii')


def release(version, lock, legacy_loader):
    files = {TECH_LEF: technology_lef().encode(),
             STD_LEF: ('VERSION 5.8 ;\nSITE zpdk45_core\nCLASS CORE ;\nEND zpdk45_core\n'
                       + ''.join(f'MACRO {name}\nEND {name}\n' for name in ALL_NAMES)
                       + 'END LIBRARY\n').encode()}
    for corner, side in product(TAGS, ('min', 'max')):
        path = liberty('zpdk45_std', corner, side)
        if version == '1.4':
            files[path] = (ROOT / 'liberty' / Path(path).name).read_bytes()
        else:
            cells = ''.join(f'  cell ({name}) {{ }}\n' for name in ALL_NAMES)
            files[path] = (f'library ({Path(path).stem}) {{\n  operating_conditions ({corner}) {{ }}\n'
                           f'{cells}}}\n').encode()
    for member in MEMBERS if version == '1.5' else ('4x2',):
        name = MASTER[member]
        lef_pins = ''.join(f'PIN {pin}\nEND {pin}\n' for pin in pins(member))
        content = dict(
            gds=gds_cell(name),
            lef=f'VERSION 5.8 ;\nMACRO {name}\nCLASS BLOCK ;\n{lef_pins}END {name}\nEND LIBRARY\n'.encode(),
            cdl=f'.subckt {name} {" ".join(pins(member))}\n.ends {name}\n'.encode(),
            behavior=f'module {name}(input CLK);\nendmodule\n'.encode(),
            blackbox=f'(* blackbox *)\nmodule {name}(input CLK);\nendmodule\n'.encode(),
        )
        for kind, raw in content.items():
            files[artifact(member, kind)] = raw
        macro = ((ROOT / 'generators/sram/macro.json').read_bytes()
                 if member == '4x2' else encoded(project_contract(member)))
        files[DIR[member] + '/macro.json'] = macro
        files[DIR[member] + '/views.json'] = encoded({
            'schema': 1, 'contract_sha256': digest(macro),
            'files': {views(member)[kind]: digest(raw) for kind, raw in content.items()},
        })
        pair_rows = []
        for corner, side in product(TAGS, ('min', 'max')):
            path = liberty(LIB[member], corner, side)
            basename = Path(path).name
            raw = ((ROOT / 'sram/liberty' / basename).read_bytes() if version == '1.4'
                   else family_liberty(path, corner, name))
            files[path] = raw
            pair_rows.append(dict(corner=corner, view=side, filename=basename, sha256=digest(raw)))
        files[DIR[member] + '/liberty/record.json'] = encoded({
            'schema': 'zpdk45-sram-liberty-v2' if version == '1.4' else 'zpdk45-sram-liberty-v3',
            'master': name, 'provenance': 'measured', 'contract_sha256': digest(macro),
            'freeze_sha256': digest(name.encode()), 'collection_sha256': digest((name + version).encode()),
            'tool': dict(lock_sha256=lock, ngspice_version='44.2'),
            'bounds': {'sample': [1.5, 2.5]}, 'files': pair_rows,
        })
    files[LOADER] = legacy_loader if version == '1.4' else family_loader(files, legacy_loader)
    return [dict(path=path, sha256=digest(raw), bytes=raw) for path, raw in files.items()]


def hashes(rows):
    return {entry['path']: entry['sha256'] for entry in rows}


def manifest(entries):
    return [dict(path=path, sha256=checksum) for path, checksum in entries.items()]


def reference(root, path, installed):
    return dict(path=f'{root}/{path}', sha256=installed[path])


def probe(step, tool, corner, request, root, installed):
    row = dict(step=step, tool=tool, corner=corner, command='zpdk45::load_sram', request=request,
               exit_code=0, refusal=None,
               source=reference(root, LOADER, installed), events=[], instances=[])
    if request and UNKNOWN in request:
        row['refusal'] = f'Unknown SRAM master: {UNKNOWN}'
        return row
    members = [member for master in request or [MASTER['4x2']] for member in MEMBERS if MASTER[member] == master]
    std_pair = [liberty('zpdk45_std', corner, side) for side in ('min', 'max')]
    macro_pairs = [[liberty(LIB[m], corner, side) for side in ('min', 'max')] for m in members]
    shared_lefs = [('read_lef', path) for path in (TECH_LEF, STD_LEF)] if tool == 'openroad' else []
    macro_lefs = [('read_lef', artifact(m, 'lef')) for m in members] if tool == 'openroad' else []
    macro_calls = [call for pair in macro_pairs for call in zip(('read_min', 'read_max'), pair, strict=True)]
    operations = [('hash', path) for pair in [std_pair, *macro_pairs] for path in pair]
    operations.extend(zip(('read_min', 'read_max'), std_pair, strict=True))
    if step == 'legacy':
        operations.extend(macro_calls + shared_lefs)
    else:
        operations.extend(shared_lefs + macro_calls)
    operations.extend(macro_lefs)
    row['events'] = [dict(op=op, exit_code=0, **reference(root, path, installed)) for op, path in operations]
    for member, pair in zip(members, macro_pairs, strict=True):
        name = f'u_{member}'
        row['instances'].append(dict(
            name=name, cell=MASTER[member], early_library=Path(pair[0]).stem, late_library=Path(pair[1]).stem,
            pins={pin: f'{name}_{pin}' for pin in pins(member)[:-2]}, rails=dict(VDD='VDD', VSS='VSS'),
        ))
    return row


def seal(bundle, report, *, status=True):
    roots = {name: bundle[name] for name in LOCATIONS}
    lock = bundle['tool_lock_sha256']
    if status:
        for row in report['round_trip']:
            receipt = row['status']
            receipt['binding'] = digest(encoded([
                row['step'], row['version'], roots['roundtrip_kit'], lock, hashes(row['manifest']), receipt['report'],
            ]))
    unsigned = {field: value for field, value in report.items() if field != 'binding'}
    report['binding'] = digest(encoded([
        roots, lock, {'1.4': hashes(bundle['legacy']), '1.5': hashes(bundle['family'])}, unsigned,
    ]))
    bundle['report'] = encoded(report)
    bundle['capture_report_sha256'] = digest(bundle['report'])


def fixture(legacy_loader, locations=LOCATIONS):
    lock = digest((ROOT / 'env/tools.lock.json').read_bytes())
    bundle = dict(**locations, tool_lock_sha256=lock,
                  legacy=release('1.4', lock, legacy_loader), family=release('1.5', lock, legacy_loader))
    old, new = hashes(bundle['legacy']), hashes(bundle['family'])
    stages = [('initial', '1.5', new), ('legacy', '1.4', old), ('restored', '1.5', new)]
    round_trip = [dict(step=step, version=version, manifest=manifest(entries),
                       status=dict(exit_code=0, report=f'Release {version}\nSRAM install: pass'))
                  for step, version, entries in stages]
    rollback = dict(exit_code=0, previous_version='1.4', injected_failure=True,
                    before=dict(manifest=manifest(old), verified=True),
                    after=dict(manifest=manifest(old), verified=True),
                    retry=dict(manifest=manifest(new), verified=True))
    hierarchy = {kind: dict(exit_code=0, instances=[
        dict(name=f'u_{m}', cell=MASTER[m], **reference(bundle['kit'], artifact(m, kind), new)) for m in MEMBERS
    ]) for kind in ('gds', 'cdl')}
    requests = [None, *([MASTER[m]] for m in MEMBERS), [MASTER[m] for m in ('8x4', '4x2', '8x2')],
                [MASTER['8x4'], UNKNOWN]]
    probes = [probe('relocated', tool, corner, request, bundle['kit'], new)
              for tool, corner, request in product(('sta', 'openroad'), TAGS, requests)]
    probes.extend(probe(step, tool, corner, None, bundle['roundtrip_kit'], installed)
                  for (step, _, installed), tool, corner in product(stages, ('sta', 'openroad'), TAGS))
    report = dict(schema=1, round_trip=round_trip, rollback=rollback, hierarchy=hierarchy, probes=probes)
    seal(bundle, report)
    return bundle, report


def row(bundle, release_name, path):
    return next(item for item in bundle[release_name] if item['path'] == path)


def replace_bytes(bundle, release_name, path, raw):
    row(bundle, release_name, path).update(bytes=raw, sha256=digest(raw))


def mutate_json(bundle, release_name, path, change):
    data = json.loads(row(bundle, release_name, path)['bytes'])
    change(data)
    replace_bytes(bundle, release_name, path, encoded(data))


def bind_artifact(bundle, release_name, member, path):
    checksum = row(bundle, release_name, path)['sha256']
    local = path.removeprefix(DIR[member] + '/')
    if local.startswith('liberty/'):
        def update(record):
            entry = next(item for item in record['files'] if item['filename'] == Path(path).name)
            entry['sha256'] = checksum

        mutate_json(bundle, release_name, DIR[member] + '/liberty/record.json', update)
    else:
        mutate_json(bundle, release_name, DIR[member] + '/views.json',
                    lambda view: view['files'].update({local: checksum}))


def replace_family_view(bundle, report, member, kind, change):
    path = artifact(member, kind)
    raw = row(bundle, 'family', path)['bytes']
    replace_bytes(bundle, 'family', path, change(raw))
    bind_artifact(bundle, 'family', member, path)
    refresh_observed_hashes(bundle, report, 'family')


def refresh_observed_hashes(bundle, report, release_name):
    version = '1.5' if release_name == 'family' else '1.4'
    installed = hashes(bundle[release_name])
    steps = {capture['step'] for capture in report['round_trip'] if capture['version'] == version}
    for capture in report['round_trip']:
        if capture['step'] in steps:
            capture['manifest'] = manifest(installed)
    rollback = report['rollback']
    if rollback['previous_version'] == version:
        for capture in ('before', 'after'):
            rollback[capture]['manifest'] = manifest(installed)
    if version == '1.5':
        steps.add('relocated')
        rollback['retry']['manifest'] = manifest(installed)
        for capture in report['hierarchy'].values():
            for instance in capture['instances']:
                instance['sha256'] = installed[instance['path'].removeprefix(bundle['kit'] + '/')]
    for observation in report['probes']:
        if observation['step'] in steps:
            root = bundle['kit' if observation['step'] == 'relocated' else 'roundtrip_kit']
            for read in (observation['source'], *observation['events']):
                read['sha256'] = installed[read['path'].removeprefix(root + '/')]


def transplant(bundle, report, kind):
    if kind in ('lef', 'cdl', 'gds', 'behavior', 'blackbox'):
        source, target = (artifact(m, kind) for m in ('8x2', '8x4'))
    else:
        source, target = (liberty(LIB[m], 'ss', 'max') for m in ('8x2', '8x4'))
    replace_bytes(bundle, 'family', target, row(bundle, 'family', source)['bytes'])
    bind_artifact(bundle, 'family', '8x4', target)
    refresh_observed_hashes(bundle, report, 'family')


def remove_file(bundle, release_name, path):
    bundle[release_name].remove(row(bundle, release_name, path))


def mixed(report):
    return next(p for p in report['probes'] if (p['step'], p['tool'], p['corner']) == ('relocated', 'openroad', 'tt')
                and len(p['request'] or []) == 3)


def unknown(report):
    return next(p for p in report['probes'] if UNKNOWN in (p['request'] or []))


def accept_unknown(report):
    unknown(report)['refusal'] = None


def fail_retry(report):
    report['rollback']['retry']['verified'] = False


def corrupt_rollback(report, step):
    report['rollback'][step]['manifest'][0]['sha256'] = 'f' * 64


def duplicate_load(report, path_end):
    selected = mixed(report)
    event = next(event for event in selected['events']
                 if event['op'].startswith('read_') and event['path'].endswith(path_end))
    selected['events'].append(deepcopy(event))


def hierarchy_fault(report, kind):
    edges = report['hierarchy'][kind]['instances']
    replacement = deepcopy(edges[0])
    replacement['name'] = edges[-1]['name']
    edges[-1] = replacement


class FamilyInstallContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.legacy_loader = original_loader()
        cls.clean_bundle, cls.clean_report = fixture(cls.legacy_loader)

    def case(self):
        return deepcopy(self.clean_bundle), deepcopy(self.clean_report)

    def assert_verdict(self, bundle, status, diagnostic):
        result = verify(bundle)
        self.assertIs(type(result), InstallVerdict)
        self.assertIs(type(result.status), int)
        self.assertEqual(result.status, status, result.diagnostic)
        self.assertIn(diagnostic, result.diagnostic)

    def test_clean_bundle_and_restoration(self):
        self.assert_verdict(self.clean_bundle, 0, 'clean SRAM family install')
        bundle, report = self.case()
        report['rollback']['previous_version'] = '1.5'
        for step in ('before', 'after'):
            report['rollback'][step]['manifest'] = manifest(hashes(bundle['family']))
        seal(bundle, report)
        self.assert_verdict(bundle, 0, 'rollback, and release round-trip')
        moved, _ = fixture(self.legacy_loader, LOCATIONS | {
            'kit': '/captured/relocated kit', 'roundtrip_kit': '/captured/essai déplacé',
        })
        self.assert_verdict(moved, 0, 'clean SRAM family install')

    def test_shipped_timing_record_and_original_liberty(self):
        bundle, report = self.case()
        path = DIR['4x2'] + '/liberty/record.json'
        replace_bytes(bundle, 'legacy', path, (ROOT / 'sram/liberty/record.json').read_bytes())
        cdl = artifact('4x2', 'cdl')
        replace_bytes(bundle, 'legacy', cdl, (ROOT / 'checks/sram/core/reference.cdl').read_bytes())
        bind_artifact(bundle, 'legacy', '4x2', cdl)
        lef = standard_lef().encode()
        for corner, side in product(TAGS, ('min', 'max')):
            path = liberty('zpdk45_std', corner, side)
            replace_bytes(bundle, 'family', path, (ROOT / 'liberty' / Path(path).name).read_bytes())
        family_files = {entry['path']: entry['bytes'] for entry in bundle['family']}
        replace_bytes(bundle, 'family', LOADER, family_loader(family_files, self.legacy_loader))
        for release_name in ('legacy', 'family'):
            replace_bytes(bundle, release_name, STD_LEF, lef)
            refresh_observed_hashes(bundle, report, release_name)
        seal(bundle, report)
        self.assert_verdict(bundle, 0, 'clean SRAM family install')

    def test_semantic_controls(self):
        def swap_early_late(report):
            instance = mixed(report)['instances'][0]
            instance['early_library'], instance['late_library'] = instance['late_library'], instance['early_library']

        def shared_after_macro(report):
            events = mixed(report)['events']
            index = next(i for i, event in enumerate(events) if event['path'].endswith(TECH_LEF))
            events.append(events.pop(index))

        def switch_shared_lefs(report):
            events = mixed(report)['events']
            tech, standard = (next(i for i, event in enumerate(events) if event['path'].endswith(path))
                              for path in (TECH_LEF, STD_LEF))
            events[tech], events[standard] = events[standard], events[tech]

        def late_hash(report):
            events = mixed(report)['events']
            events.append(events.pop(0))

        def wrong_corner(report):
            event = next(event for event in mixed(report)['events'] if event['op'] == 'read_max'
                         and event['path'].endswith('8x4__tt_1p00V_27C__max.lib'))
            path = liberty(LIB['8x4'], 'ff', 'max')
            event.update(reference(LOCATIONS['kit'], path, hashes(self.clean_bundle['family'])))

        def legacy_order_changed(report):
            old = next(p for p in report['probes'] if p['step'] == 'legacy' and p['tool'] == 'openroad')
            events = old['events']
            std_lef = next(index for index, event in enumerate(events) if event['path'].endswith(STD_LEF))
            events.insert(std_lef - 1, events.pop(std_lef))

        cases = [
            ('unknown accepted', accept_unknown, f'accepted unknown master {UNKNOWN}'),
            ('unknown diagnostic', lambda r: unknown(r).update(refusal='not in catalog'),
             f'refusal does not name unknown master {UNKNOWN}'),
            ('unknown partial load', lambda r: unknown(r)['events'].append(deepcopy(mixed(r)['events'][0])),
             f'unknown master {UNKNOWN} left loads or instances'),
            ('known refused', lambda r: mixed(r).update(refusal='loader refused'), 'refused requested catalog masters'),
            ('duplicate stdlib', lambda r: duplicate_load(r, 'zpdk45_std__tt_1p00V_27C__min.lib'),
             'standard Liberty must load exactly once'),
            ('duplicate tech LEF', lambda r: duplicate_load(r, TECH_LEF), 'technology LEF must load exactly once'),
            ('duplicate std LEF', lambda r: duplicate_load(r, STD_LEF), 'standard LEF must load exactly once'),
            ('bus lane', lambda r: mixed(r)['instances'][0]['pins'].update({'A[2]': 'u_8x4_A[0]'}),
             '8x4 u_8x4: bus pin mapping differs from contract'),
            ('rail', lambda r: mixed(r)['instances'][0]['rails'].update(VDD='VSS'),
             '8x4 u_8x4: rail mapping differs from contract'),
            ('cell', lambda r: mixed(r)['instances'][0].update(cell=MASTER['8x2']),
             '8x4 u_8x4: linked cell differs from catalog master'),
            ('instance', lambda r: mixed(r)['instances'].pop(), 'explicit instance inventory differs from catalog'),
            ('early/late', swap_early_late, '8x4 u_8x4: wrong early_library for tt/min'),
            ('late', lambda r: mixed(r)['instances'][0].update(late_library='wrong_lib'),
             '8x4 u_8x4: wrong late_library for tt/max'),
            ('hash after load', late_hash, 'verify every min/max hash before loading'),
            ('shared after macro', shared_after_macro, 'shared libraries and technology LEF must load before macro'),
            ('shared LEF order', switch_shared_lefs, 'technology LEF must load before the standard LEF'),
            ('wrong corner', wrong_corner, 'unexpected macro Liberty or LEF loads'),
            ('legacy order', legacy_order_changed, 'original 4x2 load order changed'),
            ('GDS hierarchy', lambda r: hierarchy_fault(r, 'gds'), 'GDS hierarchy: mixed instance bindings'),
            ('CDL hierarchy', lambda r: hierarchy_fault(r, 'cdl'), 'CDL hierarchy: mixed instance bindings'),
            ('injection', lambda r: r['rollback'].update(injected_failure=False), 'staging failure was not observed'),
            ('old bytes', lambda r: corrupt_rollback(r, 'after'), 'staging failure changed or invalidated'),
            ('old verification', lambda r: r['rollback']['after'].update(verified=False),
             'staging failure changed or invalidated'),
            ('retry bytes', lambda r: corrupt_rollback(r, 'retry'), 'retry did not restore the requested 1.5 install'),
            ('retry verification', fail_retry, 'retry did not restore the requested 1.5 install'),
        ]
        for label, mutate, message in cases:
            with self.subTest(control=label):
                bundle, report = self.case()
                mutate(report)
                seal(bundle, report)
                self.assert_verdict(bundle, 1, message)

    def test_restored_family_manifest_changed_with_a_fresh_status(self):
        bundle, report = self.case()
        restored = report['round_trip'][-1]
        path = artifact('8x4', 'gds')
        entry = next(entry for entry in restored['manifest'] if entry['path'] == path)
        entry['sha256'] = 'a' * 64
        seal(bundle, report)
        self.assert_verdict(bundle, 1, 'round-trip 1.5: installed bytes differ from the requested family')

    def test_same_input_donor_report_cannot_erase_rollback_failure(self):
        donor, _ = self.case()
        self.assert_verdict(donor, 0, 'clean SRAM family install')
        for paired in (False, True):
            with self.subTest(failed_retry=paired):
                bundle, report = self.case()
                report['rollback']['after']['verified'] = False
                if paired:
                    fail_retry(report)
                seal(bundle, report)
                self.assert_verdict(bundle, 1, 'staging failure changed or invalidated')
                bundle['report'] = donor['report']
                self.assert_verdict(bundle, 2, 'report: SHA-256 differs from capture receipt')

    def test_capture_receipt_is_required(self):
        bundle, _ = self.case()
        del bundle['capture_report_sha256']
        self.assert_verdict(bundle, 2, 'expected fields')
        bundle['capture_report_sha256'] = 'invalid'
        self.assert_verdict(bundle, 2, 'capture report receipt: invalid SHA-256')

    def test_shared_view_identities_with_refreshed_captures(self):
        def replace_shared(bundle, report, target, source_release, source, release_name='legacy'):
            replace_bytes(bundle, release_name, target, row(bundle, source_release, source)['bytes'])
            refresh_observed_hashes(bundle, report, release_name)

        target = liberty('zpdk45_std', 'tt', 'max')
        donor = liberty('zpdk45_std', 'ff', 'min')
        self.assert_invalid_cases([
            ('macro in standard-cell LEF', lambda b, r: replace_shared(b, r, STD_LEF, 'family', artifact('8x4', 'lef')),
             f'1.4 {STD_LEF}: expected standard-cell LEF'),
            ('standard-cell LEF in technology LEF', lambda b, r: replace_shared(b, r, TECH_LEF, 'legacy', STD_LEF),
             f'1.4 {TECH_LEF}: expected technology LEF layer declarations'),
            ('FF/min in TT/max Liberty', lambda b, r: replace_shared(b, r, target, 'family', donor, 'family'),
             f'1.5 {target}: expected Liberty library {Path(target).stem}'),
        ], paired_fault=fail_retry)

    def test_legacy_shared_liberty_must_match_original_loader(self):
        def change_shared_timing(bundle, report, path):
            raw = row(bundle, 'legacy', path)['bytes']
            replace_bytes(bundle, 'legacy', path, raw + b'\n/* Same library identity, different bytes. */\n')
            refresh_observed_hashes(bundle, report, 'legacy')

        paths = [liberty('zpdk45_std', corner, side) for corner, side in product(TAGS, ('min', 'max'))]
        self.assert_invalid_cases([
            (path, lambda b, r, path=path: change_shared_timing(b, r, path),
             f'1.4 {path}: SHA-256 differs from original 1.4 loader')
            for path in paths
        ], paired_fault=fail_retry)

    def test_legacy_loader_and_record_schema_with_refreshed_captures(self):
        record = DIR['4x2'] + '/liberty/record.json'

        def family_loader(bundle, report):
            replace_bytes(bundle, 'legacy', LOADER, row(bundle, 'family', LOADER)['bytes'])
            refresh_observed_hashes(bundle, report, 'legacy')

        def legacy_loader(bundle, report, prefix=b''):
            replace_bytes(bundle, 'family', LOADER, prefix + row(bundle, 'legacy', LOADER)['bytes'])
            refresh_observed_hashes(bundle, report, 'family')

        def require_master_list(bundle, report):
            raw = row(bundle, 'family', LOADER)['bytes']
            optional = b'{masters {' + MASTER['4x2'].encode() + b'}}'
            replace_bytes(bundle, 'family', LOADER, raw.replace(optional, b'masters', 1))
            refresh_observed_hashes(bundle, report, 'family')

        def family_record_schema(bundle, report):
            mutate_json(bundle, 'legacy', record, lambda r: r.update(schema='zpdk45-sram-liberty-v3'))
            refresh_observed_hashes(bundle, report, 'legacy')

        expected = f'1.5 {LOADER}: zpdk45::load_sram must accept a corner and an optional master list'
        self.assert_invalid_cases([
            ('1.5 loader in 1.4', family_loader, f'1.4 {LOADER}: original 1.4 loader SHA-256 mismatch'),
            ('1.4 loader in 1.5', legacy_loader, expected),
            ('1.4 loader with a comment in 1.5', lambda b, r: legacy_loader(
                b, r, b'# proc zpdk45::load_sram {corner {masters {}}} {\n'), expected),
            ('required master list in 1.5', require_master_list, expected),
            ('v3 record in 1.4', family_record_schema, f'1.4 4x2 {record}: expected measured record schema '
             'zpdk45-sram-liberty-v2'),
        ], paired_fault=fail_retry)

    def test_effective_family_loader_uses_requested_masters(self):
        header = b'proc zpdk45::load_sram '
        raw = row(self.clean_bundle, 'family', LOADER)['bytes']
        helpers, procedure = raw.split(header, 1)
        namespaced = helpers + b'namespace eval zpdk45 {\n  proc load_sram ' + procedure + b'}\n'
        single_argument = b'namespace eval zpdk45 { proc load_sram {corner} { return } }\n'
        quoted_override = b'namespace eval zpdk45 "proc load_sram {corner} {return}"\n'
        escaped_procedure = procedure.replace(b'\\', b'\\\\').replace(b'"', b'\\"')
        escaped_procedure = escaped_procedure.replace(b'$', b'\\$').replace(b'[', b'\\[')
        quoted_loader = helpers + b'namespace eval zpdk45 "proc load_sram ' + escaped_procedure + b'"\n'
        original_signature = header + b'{corner}'
        optional_signature = header + b'{corner {masters {' + MASTER['4x2'].encode() + b'}}}'
        ignored_masters = self.legacy_loader.replace(original_signature, optional_signature, 1)
        unused_loop = ignored_masters.replace(optional_signature + b' {\n', optional_signature + b' {\n'
                                              b'  foreach master $masters { set last_requested $master }\n', 1)
        unused_lookup = unused_loop.replace(b'set last_requested $master',
                                            b'set last_requested [lsearch -exact $masters $master]', 1)
        ignored_lookup = unused_lookup.replace(b' $master] }', b' $master]\n'
                                               b'    if {$last_requested < 0} { set missing 1 }\n  }', 1)
        overwritten_lookup = unused_lookup.replace(b' $master] }', b' $master]\n'
                                                   b'    set last_requested 0\n'
                                                   b'    if {$last_requested < 0} { error "Unknown master" }\n  }', 1)

        def overwrite_lookup(script):
            return overwritten_lookup.replace(b'set last_requested 0\n', script + b'\n', 1)

        def corner_switch(default):
            return b'switch -exact -- $corner {tt - ss {set last_requested 0}' + default + b'}'

        fallthrough_if = overwrite_lookup(b'if {$corner eq "tt"} {set last_requested 0}')
        fallthrough_switch = overwrite_lookup(corner_switch(b''))
        copied_list = raw.replace(b'  foreach master $masters {',
                                  b'  set requested $masters\n  foreach master $requested {', 1)
        range_rebound = namespaced.replace(b'  foreach master $masters {',
                                          b'  set masters [lrange $masters 0 end]\n  foreach master $masters {', 1)
        range_copied = copied_list.replace(b'set requested $masters', b'set requested [lrange $masters 0 end]', 1)
        lookup_views = raw.replace(
            b'    if {![dict exists $lefs $master]} { error "Unknown SRAM master: $master" }\n', b'', 1)
        # A single request can use slot zero. A mixed request uses the surviving lookup.
        lookup_selection = raw.replace(
            b'    lappend selected',
            b'    set candidates [dict keys $lefs]\n'
            b'    set slot [lsearch -exact $candidates $master]\n'
            b'    if {[llength $masters] == 1} {\n'
            b'      set candidates $masters\n'
            b'      set slot 0\n'
            b'    }\n'
            b'    set master [lindex $candidates $slot]\n'
            b'    lappend selected', 1)
        overwritten_list = copied_list.replace(b'  foreach master $requested {',
                                               b'  set requested {ZPDK45_SRAM_4X2}\n'
                                               b'  foreach master $requested {', 1)
        helper_header = b'proc zpdk45::check_sram_liberty '
        dynamic_hash_helper = (helper_header + b'{path expected} {\n'
                               b'  namespace [list eval] ::zpdk45 {proc load_sram {corner} {return}}\n'
                               b'}\n')
        larger = [MASTER[member].encode() for member in ('8x2', '8x4')]
        switch_loader = raw.replace(header, b'proc zpdk45::load_sram_family ', 1) + optional_signature + b' {\n'
        switch_loader += b'  switch -exact -- $' + b'{masters} {\n'
        for master in larger:
            switch_loader += b'    ' + master + b' { load_sram_family $corner {' + master + b'} }\n'
        switch_loader += b'    default { load_sram_family $corner $masters }\n  }\n}\n'

        def install_loader(bundle, report, loader):
            replace_bytes(bundle, 'family', LOADER, loader)
            refresh_observed_hashes(bundle, report, 'family')

        def diagnostic(reason):
            return f'1.5 {LOADER}: zpdk45::load_sram {reason}'

        unused = diagnostic('must select views from the requested masters')
        signature = diagnostic('must accept a corner and an optional master list')
        dynamic = diagnostic('declaration cannot be verified statically')
        dynamic_selection = diagnostic('master selection cannot be verified statically')
        self.assert_invalid_cases([
            ('optional master list ignored', lambda b, r: install_loader(b, r, ignored_masters), unused),
            ('master list shadows the corner parameter', lambda b, r: install_loader(
                b, r, ignored_masters.replace(optional_signature, optional_signature.replace(b'masters', b'corner'))),
             signature),
            ('optional master list only mentioned in a comment', lambda b, r: install_loader(
                b, r, ignored_masters.replace(b'  switch -exact', b'  # foreach master $masters {}\n  switch -exact',
                                             1)), unused),
            ('loop ignores the requested master', lambda b, r: install_loader(
                b, r, raw.replace(b'foreach master $masters {', b'foreach ignored $masters {\n'
                                  b'    set master ' + MASTER['4x2'].encode(), 1)), unused),
            ('loop only assigns to an unread variable', lambda b, r: install_loader(b, r, unused_loop), unused),
            ('loop only stores an unused lookup', lambda b, r: install_loader(b, r, unused_lookup), unused),
            ('lookup guards an unused assignment', lambda b, r: install_loader(b, r, ignored_lookup), unused),
            ('lookup result overwritten before validation', lambda b, r: install_loader(b, r, overwritten_lookup),
             unused),
            ('lookup overwritten by both branches', lambda b, r: install_loader(b, r, overwrite_lookup(
                b'if {$corner eq "tt"} {set last_requested 0} else {set last_requested 1}')), unused),
            ('both branches assign the same constant', lambda b, r: install_loader(b, r, overwrite_lookup(
                b'if {$master eq "unknown"} {set last_requested 0} else {set last_requested 0}')), unused),
            ('lookup overwritten by all branches with elseif', lambda b, r: install_loader(b, r, overwrite_lookup(
                b'if {$corner eq "tt"} then {unset last_requested} '
                b'elseif {$corner eq "ss"} {set last_requested 1} {set last_requested 2}')), unused),
            ('lookup overwritten by a switch with default', lambda b, r: install_loader(
                b, r, overwrite_lookup(corner_switch(b' default {set last_requested 1}'))), unused),
            ('lookup overwritten on the only reachable branch', lambda b, r: install_loader(
                b, r, overwrite_lookup(b'if {true} {set last_requested 0}')), unused),
            ('lookup preserved only on an exiting branch', lambda b, r: install_loader(b, r, overwrite_lookup(
                b'if {$corner eq "tt"} {return} else {set last_requested 0}')), unused),
            ('self-lookup only guards an error after if fall-through', lambda b, r: install_loader(
                b, r, fallthrough_if), unused),
            ('self-lookup only guards an error after switch fall-through', lambda b, r: install_loader(
                b, r, fallthrough_switch), unused),
            ('copied list overwritten before the loop', lambda b, r: install_loader(b, r, overwritten_list), unused),
            ('copied list overwritten by both branches', lambda b, r: install_loader(b, r, overwritten_list.replace(
                b'set requested {ZPDK45_SRAM_4X2}', b'if {$corner eq "tt"} {set requested {ZPDK45_SRAM_4X2}} '
                b'else {set requested {ZPDK45_SRAM_8X2}}')), unused),
            ('namespace definition shadows the family loader', lambda b, r: install_loader(
                b, r, raw + single_argument), signature),
            ('quoted namespace definition shadows the family loader', lambda b, r: install_loader(
                b, r, raw + quoted_override), signature),
            ('qualified definition shadows the namespace family loader', lambda b, r: install_loader(
                b, r, namespaced + header + b'{corner} { return }\n'), signature),
            ('namespace script from a bracketed command', lambda b, r: install_loader(
                b, r, raw + b'namespace eval zpdk45 [list proc load_sram {corner} {return}]\n'), dynamic),
            ('namespace subcommand from a bracketed command', lambda b, r: install_loader(
                b, r, raw + b'namespace [list eval] zpdk45 {proc load_sram {corner} {return}}\n'), dynamic),
            ('declaration through a computed command name', lambda b, r: install_loader(
                b, r, raw + b'[list proc] ::zpdk45::load_sram {corner} {return}\n'), dynamic),
            ('namespace subcommand from a variable', lambda b, r: install_loader(
                b, r, raw + b'set subcommand eval\nnamespace $subcommand zpdk45 {proc load_sram {corner} {return}}\n'),
             dynamic),
            ('loader declaration with computed formals', lambda b, r: install_loader(
                b, r, raw + b'proc ::zpdk45::load_sram [list corner] {return}\n'), dynamic),
            ('loader declaration with computed body', lambda b, r: install_loader(
                b, r, raw + b'proc ::zpdk45::load_sram {corner} [list return]\n'), dynamic),
            ('uplevel with a computed script', lambda b, r: install_loader(
                b, r, raw + b'uplevel #0 [list proc ::zpdk45::load_sram {corner} {return}]\n'), dynamic),
            ('rename with a computed source', lambda b, r: install_loader(
                b, r, raw + b'rename [list ::zpdk45::load_sram] {}\n'), dynamic),
            ('declaration inside a source-time assignment', lambda b, r: install_loader(
                b, r, raw + b'set result [proc ::zpdk45::load_sram {corner} {return}]\n'), dynamic),
            ('computed command inside the loader body', lambda b, r: install_loader(b, r, raw.replace(
                b'  set openroad ', b'  set ignored [[list set] timing {}]\n  set openroad ', 1)), dynamic_selection),
            ('computed command inside a called helper', lambda b, r: install_loader(b, r, raw.replace(
                b'  set openroad ', b'  helper\n  set openroad ', 1)
                + b'proc zpdk45::helper {} { [list set] ignored 0 }\n'), dynamic_selection),
            ('Liberty hash helper redefined with a computed namespace subcommand', lambda b, r: install_loader(
                b, r, raw + dynamic_hash_helper), f'{dynamic}: procedure zpdk45::check_sram_liberty is redefined'),
            ('Liberty hash helper with a computed namespace subcommand', lambda b, r: install_loader(
                b, r, helpers.split(helper_header, 1)[0] + dynamic_hash_helper + header + procedure),
             dynamic_selection),
            ('computed namespace subcommand in an uncalled helper branch', lambda b, r: install_loader(
                b, r, raw + b'proc zpdk45::helper {} {\n'
                b'  switch -- safe { other { namespace [list eval] ::zpdk45 {} } }\n}\n'), dynamic_selection),
            ('namespace script from a quoted variable', lambda b, r: install_loader(
                b, r, raw + b'set script {proc load_sram {corner} {return}}\n'
                b'namespace eval ::zpdk45 "$script"\n'), dynamic),
            ('namespace script built from multiple words', lambda b, r: install_loader(
                b, r, raw + b'set body {return}\nnamespace eval zpdk45 proc load_sram {corner} $body\n'), dynamic),
            ('loader renamed from its namespace', lambda b, r: install_loader(
                b, r, raw + b'namespace eval zpdk45 { rename load_sram previous_loader }\n'), dynamic),
            ('another procedure renamed to the loader', lambda b, r: install_loader(
                b, r, raw + b'proc replacement {corner} {return}\nrename replacement ::zpdk45::load_sram\n'),
             dynamic),
            ('interpreter alias replaces the loader', lambda b, r: install_loader(
                b, r, raw + b'interp alias {} ::zpdk45::load_sram {} list\n'), dynamic),
            ('eval script from a bracketed command', lambda b, r: install_loader(
                b, r, raw + b'eval [list proc ::zpdk45::load_sram {corner} {return}]\n'), dynamic),
            ('literal eval replaces the loader', lambda b, r: install_loader(
                b, r, raw + b'eval {proc ::zpdk45::load_sram {corner} {return}}\n'), signature),
        ], paired_fault=fail_retry)

        loaders = (
            ('family loader in namespace', namespaced),
            ('family loader in a quoted namespace script', quoted_loader),
            ('family loader uses a copy of the master list', copied_list),
            ('family loader rebinds the master list to its full range', range_rebound),
            ('family loader copies the full range to another variable', range_copied),
            ('family loader reads files selected by lookup results', lookup_views),
            ('lookup survives if without else and selects the requested views', lookup_selection),
            ('namespace loader supersedes qualified loader', ignored_masters + namespaced[len(helpers):]),
            ('qualified loader supersedes namespace loader', helpers + single_argument + header + procedure),
            ('qualified loader switches on the master list', switch_loader),
        )
        for (name, loader), paired in product(loaders, (False, True)):
            with self.subTest(loader=name, paired=paired):
                bundle, report = self.case()
                install_loader(bundle, report, loader)
                if paired:
                    fail_retry(report)
                seal(bundle, report)
                self.assert_verdict(bundle, 1 if paired else 0,
                                    'retry' if paired else 'clean SRAM family install')

    def test_cdl_terminal_swaps_with_refreshed_captures(self):
        def change_view(bundle, report, kind, original, replacement):
            replace_family_view(bundle, report, '8x4', kind, lambda raw: raw.replace(original, replacement, 1))

        cdl, lef = (artifact('8x4', kind) for kind in ('cdl', 'lef'))
        self.assert_invalid_cases([
            ('CDL rail reversal', lambda b, r: change_view(b, r, 'cdl', b'VDD VSS', b'VSS VDD'),
             f'1.5 8x4 {cdl}: CDL terminal order differs from contract'),
            ('CDL data bit reversal', lambda b, r: change_view(b, r, 'cdl', b'DIN[3] DIN[2]', b'DIN[2] DIN[3]'),
             f'1.5 8x4 {cdl}: CDL terminal order differs from contract'),
            ('LEF pin substitution', lambda b, r: change_view(b, r, 'lef', b'PIN DIN[3]\nEND DIN[3]', b'PIN X\nEND X'),
             f'1.5 8x4 {lef}: LEF pins differ from contract'),
        ], paired_fault=fail_retry)

        bundle, report = self.case()
        change_view(bundle, report, 'cdl', b'DIN[3] DIN[2]', b'DIN[3]\n+ DIN[2]')
        seal(bundle, report)
        self.assert_verdict(bundle, 0, 'clean SRAM family install')

    def test_lef_block_identifiers_and_core_site(self):
        def change_macro(bundle, report, change):
            replace_family_view(bundle, report, '8x4', 'lef', change)

        def change_standard(bundle, report, original, replacement):
            raw = row(bundle, 'family', STD_LEF)['bytes']
            replace_bytes(bundle, 'family', STD_LEF, raw.replace(original, replacement, 1))
            refresh_observed_hashes(bundle, report, 'family')

        macro = ALL_NAMES[0].encode()
        lef = artifact('8x4', 'lef')
        self.assert_invalid_cases([
            ('dotted pin', lambda b, r: change_macro(b, r, lambda raw: raw.replace(b' CLK\n', b' CLK.alt\n')),
             f'{lef}: LEF pins differ from contract'),
            ('pin with embedded hash', lambda b, r: change_macro(
                b, r, lambda raw: raw.replace(b' CLK\n', b' CLK#alt\n')), f'{lef}: LEF pins differ from contract'),
            ('pin with non-ASCII comment separator', lambda b, r: change_macro(
                b, r, lambda raw: raw.replace(b' CLK\n', ' CLK\u00a0#alt\n'.encode())), f'{lef}: non-ASCII LEF PIN'),
            ('wrong pin end', lambda b, r: change_macro(b, r, lambda raw: raw.replace(b'END CLK', b'END CLK.alt')),
             f'{lef}: mismatched LEF PIN end'),
            ('pin outside macro', lambda b, r: change_macro(b, r, lambda raw: b'PIN CLK\nEND CLK\n'
             + raw.replace(b'PIN CLK\nEND CLK\n', b'')), f'{lef}: misplaced LEF block'),
            ('dotted macro', lambda b, r: change_standard(b, r, b'MACRO ' + macro + b'\nEND ' + macro + b'\n',
             b'MACRO ' + macro + b'.alt\nEND ' + macro + b'.alt\n'), f'{STD_LEF}: expected standard-cell LEF'),
            ('macro with embedded hash', lambda b, r: change_macro(
                b, r, lambda raw: raw.replace(MASTER['8x4'].encode(), MASTER['8x4'].encode() + b'#alt')),
             f'{lef}: expected MACRO {MASTER["8x4"]}'),
            ('macro with non-ASCII comment separator', lambda b, r: change_macro(
                b, r, lambda raw: raw.replace(MASTER['8x4'].encode(), (MASTER['8x4'] + '\u00a0#alt').encode())),
             f'{lef}: non-ASCII LEF MACRO'),
            ('wrong macro end', lambda b, r: change_standard(b, r, b'END ' + macro + b'\n',
             b'END ' + macro + b'.alt\n'), f'{STD_LEF}: mismatched LEF MACRO end'),
            ('wrong site end', lambda b, r: change_standard(b, r, b'END zpdk45_core', b'END zpdk45_core.alt'),
             f'{STD_LEF}: mismatched LEF SITE end'),
            ('wrong site class', lambda b, r: change_standard(b, r, b'CLASS CORE', b'CLASS PAD'),
             f'{STD_LEF}: expected zpdk45_core site with CLASS CORE'),
        ], paired_fault=fail_retry)

        bundle, report = self.case()
        change_macro(bundle, report, lambda raw: b'# view header\n' + raw.replace(b' CLK\n', b' CLK # pin\n'))
        seal(bundle, report)
        self.assert_verdict(bundle, 0, 'clean SRAM family install')

    def test_cdl_deck_end_and_case_equivalent_subcircuits(self):
        def change_cdl(bundle, report, change):
            replace_family_view(bundle, report, '8x4', 'cdl', change)

        def duplicate(raw):
            master = MASTER['8x4'].encode()
            return raw.replace(master, master.lower()).replace(b'VDD VSS', b'VSS VDD')

        cdl = artifact('8x4', 'cdl')
        master = MASTER['8x4'].encode()
        lookalike = MASTER['8x4'].replace('SRAM', '\u017fRAM').encode()
        self.assert_invalid_cases([
            ('master after end', lambda b, r: change_cdl(b, r, lambda raw: b'.END $ end of deck\n' + raw),
             f'{cdl}: expected CDL subcircuit {MASTER["8x4"]}'),
            ('case-equivalent duplicate', lambda b, r: change_cdl(b, r, lambda raw: raw + duplicate(raw)),
             f'{cdl}: duplicate CDL subcircuit'),
            ('terminal with embedded dollar', lambda b, r: change_cdl(
                b, r, lambda raw: raw.replace(b'VSS\n', b'VSS$alt\n')), f'{cdl}: CDL terminal order differs'),
            ('extra dollar terminal after a space', lambda b, r: change_cdl(
                b, r, lambda raw: raw.replace(b'VSS\n', b'VSS $alt\n')), f'{cdl}: CDL terminal order differs'),
            ('extra dollar terminal after a tab', lambda b, r: change_cdl(
                b, r, lambda raw: raw.replace(b'VSS\n', b'VSS\t$alt\n')), f'{cdl}: CDL terminal order differs'),
            ('extra dollar terminal on a continuation', lambda b, r: change_cdl(
                b, r, lambda raw: raw.replace(b'VSS\n', b'VSS\n+ $alt\n')), f'{cdl}: CDL terminal order differs'),
            ('terminal with non-ASCII comment separator', lambda b, r: change_cdl(
                b, r, lambda raw: raw.replace(b'VSS\n', 'VSS\u00a0$alt\n'.encode())),
             f'{cdl}: CDL terminal order differs'),
            ('non-ASCII master declaration', lambda b, r: change_cdl(
                b, r, lambda raw: raw.replace(master, lookalike)), f'{cdl}: non-ASCII CDL subcircuit name'),
            ('non-ASCII master end', lambda b, r: change_cdl(
                b, r, lambda raw: raw.replace(b'.ends ' + master, b'.ends ' + lookalike)),
             f'{cdl}: malformed CDL subcircuit end'),
        ], paired_fault=fail_retry)

        for paired in (False, True):
            with self.subTest(paired=paired):
                bundle, report = self.case()
                if paired:
                    fail_retry(report)
                change_cdl(bundle, report, lambda raw: b'$ comment\n' + raw.replace(
                    b'VDD VSS', b'VDD\n+ VSS').replace(
                    b'.ends ' + master, b'.EnDs $ closes master\n+ ' + master.lower()) + b'.end\n' + duplicate(raw))
                seal(bundle, report)
                self.assert_verdict(bundle, 1 if paired else 0,
                                    'retry' if paired else 'clean SRAM family install')

    def test_published_status_release_with_refreshed_bindings(self):
        def copy_family_status(_bundle, report):
            report['round_trip'][1]['status']['report'] = report['round_trip'][0]['status']['report']

        def end_list(block):
            return ('## Release 1.4\n\n1. Installation log\ncontinued\n' + block
                    + 'Outside paragraph\n2. ```text\n   ## Release 1.5\n')

        expected = 'round-trip legacy: published status must declare Release 1.4'
        self.assert_invalid_cases([
            ('1.5 status in 1.4', copy_family_status, expected),
            ('missing release', lambda b, r: r['round_trip'][1]['status'].update(report='SRAM install: pass'),
             expected),
            ('ambiguous release', lambda b, r: r['round_trip'][1]['status'].update(report='Release 1.4\nRelease 1.5'),
             expected),
            ('ambiguous release with closing hashes', lambda b, r: r['round_trip'][1]['status'].update(
                report='## Release 1.4\n## Release 1.5 ##'), expected),
            ('ambiguous release after carriage return', lambda b, r: r['round_trip'][1]['status'].update(
                report='## Release 1.4\r## Release 1.5 ##\n'), expected),
            ('release inside backtick fence', lambda b, r: r['round_trip'][1]['status'].update(
                report='```markdown\n## Release 1.4\n```\n'), expected),
            ('release inside tilde fence', lambda b, r: r['round_trip'][1]['status'].update(
                report='   ~~~~\n~~~\n## Release 1.4 ##\n   ~~~~\n'), expected),
            ('release inside list-item fence', lambda b, r: r['round_trip'][1]['status'].update(
                report='- ```\n  ## Release 1.4\n  ```\n'), expected),
            ('release inside a list-item fence after lazy continuation', lambda b, r: r['round_trip'][1]['status']
             .update(report='1. Installation log\ncontinued\n2. ```text\n   ## Release 1.4\n   ```\n'), expected),
            ('second release heading in a list continuation', lambda b, r: r['round_trip'][1]['status'].update(
                report='## Release 1.4\n\n- ```\n  example\n  ```\n\n    ## Release 1.5\n'), expected),
            ('ordered fence marker cannot interrupt a paragraph', lambda b, r: r['round_trip'][1]['status'].update(
                report='## Release 1.4\n\nInstallation log\n2. ```\n   ## Release 1.5\n'), expected),
            ('outdented quote ends the list after lazy continuation', lambda b, r: r['round_trip'][1]['status']
             .update(report=end_list('> # Summary\n')), expected),
            ('outdented heading ends the list after lazy continuation', lambda b, r: r['round_trip'][1]['status']
             .update(report=end_list('# Summary\n')), expected),
            ('outdented thematic break ends the list', lambda b, r: r['round_trip'][1]['status'].update(
                report=end_list('---\n')), expected),
            ('outdented fence ends the list', lambda b, r: r['round_trip'][1]['status'].update(
                report=end_list('~~~\nexample\n~~~\n')), expected),
            ('outdented HTML block ends the list', lambda b, r: r['round_trip'][1]['status'].update(
                report=end_list('<div>Summary</div>\n\n')), expected),
            ('blank separates the outdented paragraph from the list', lambda b, r: r['round_trip'][1]['status']
             .update(report=end_list('\n')), expected),
            ('blank ends an empty item before a paragraph', lambda b, r: r['round_trip'][1]['status'].update(
                report='## Release 1.4\n\n1.\n\n   Outside paragraph\n2. ```text\n   ## Release 1.5\n'), expected),
            ('visible heading inside a block quote', lambda b, r: r['round_trip'][1]['status'].update(
                report='## Release 1.4\n\n> ## Release 1.5\n'), expected),
            ('release inside indented code', lambda b, r: r['round_trip'][1]['status'].update(
                report='    ## Release 1.4 ##\n\tRelease 1.4'), expected),
        ], paired_fault=fail_retry)

        published = (
            '## Release 1.4\nSRAM install: pass',
            '## Release 1.4  ## \t\r\nSRAM install: pass',
            'SRAM install\r## Release 1.4 ##\rSRAM install: pass',
            '~~~\n## Release 1.5\n~~~\n\n    Release 1.5\n\n   ## Release 1.4 ##\n',
            '- ```\n  example\n  ```\n\n## Release 1.4\n',
            '* ~~~\n  ## Release 1.5\n  ~~~\n\n## Release 1.4\n',
            '1. ```\n   ## Release 1.5\n   ```\n\n## Release 1.4\n',
            'Installation log\n1. ```\n   ## Release 1.5\n   ```\n\n## Release 1.4\n',
            'Installation log\n\n2. ```\n   ## Release 1.5\n   ```\n\n## Release 1.4\n',
            '1. Installation log\n2. ```\n   ## Release 1.5\n   ```\n\n## Release 1.4\n',
            '1. Installation log\ncontinued\n2. ```text\n   ## Release 1.5\n   ```\n## Release 1.4\n',
            '1. Installation log\ncontinued\n## Release 1.4\n',
            'Installation log\n===\n2. ```\n   ## Release 1.5\n   ```\n\n## Release 1.4\n',
            '- List item\n\n  - ```\n    ## Release 1.5\n    ```\n\n## Release 1.4\n',
            '1. Installation log\ncontinued\n   > # Summary\n2. ```text\n   ## Release 1.5\n   ```\n## Release 1.4\n',
            '> ```text\n> ## Release 1.5\n> ```\n## Release 1.4\n',
        )
        for status_text, paired in product(published, (False, True)):
            with self.subTest(status_text=status_text, paired=paired):
                bundle, report = self.case()
                if paired:
                    fail_retry(report)
                report['round_trip'][1]['status']['report'] = status_text
                seal(bundle, report)
                self.assert_verdict(bundle, 1 if paired else 0,
                                    'retry' if paired else 'clean SRAM family install')

        for paired in (False, True):
            with self.subTest(paired=paired, changed_line_endings=True):
                bundle, report = self.case()
                if paired:
                    fail_retry(report)
                status = report['round_trip'][1]['status']
                status['report'] = published[2]
                seal(bundle, report)
                status['report'] = status['report'].replace('\r', '\n')
                seal(bundle, report, status=False)
                self.assert_verdict(bundle, 2, 'round-trip legacy: stale status binding')

    def test_inventory_limits_precede_payload_hashes(self):
        def add_files(bundle, count, raw):
            checksum = digest(raw)
            bundle['legacy'].extend(dict(path=f'extra/view-{i}', bytes=raw, sha256=checksum) for i in range(count))

        raw = b'x' * (16 * 1024 * 1024)
        cases = (
            (install_contract._INVENTORY_ENTRIES, b'x', 'inventory entry count exceeds limit'),
            (install_contract._INVENTORY_BYTES // len(raw) + 1, raw, 'inventory total size exceeds limit'),
        )
        for (count, payload, diagnostic), paired in product(cases, (False, True)):
            with self.subTest(limit=diagnostic, paired=paired):
                bundle, report = self.case()
                if paired:
                    fail_retry(report)
                add_files(bundle, count, payload)
                seal(bundle, report)
                with patch.object(install_contract, '_hash', wraps=install_contract._hash) as hash_payload:
                    self.assert_verdict(bundle, 2, f'1.4: {diagnostic}')
                    hash_payload.assert_not_called()

    def test_lef_token_limit(self):
        def dense_geometry(bundle, report):
            rectangles = b'RECT 0 0 1 1 ;\n' * (install_contract._LEF_TOKEN_LIMIT // 6 + 1)
            pin = b'PIN CLK\nPORT\nLAYER metal1 ;\n' + rectangles + b'END\nEND CLK'
            replace_family_view(bundle, report, '8x4', 'lef', lambda raw: raw.replace(b'PIN CLK\nEND CLK', pin))

        self.assert_invalid_cases([
            ('token-dense LEF', dense_geometry, f'{artifact("8x4", "lef")}: LEF token count exceeds limit'),
        ], paired_fault=fail_retry)

    def test_member_identity_controls_with_refreshed_hashes(self):
        cases = []
        for kind, message in (
            ('lef', f'expected MACRO {MASTER["8x4"]}'), ('cdl', f'expected CDL subcircuit {MASTER["8x4"]}'),
            ('liberty', 'expected Liberty library zpdk45_sram_8x4__ss_0p90V_125C__max'),
            ('gds', f'expected GDS top {MASTER["8x4"]}'), ('behavior', f'expected module {MASTER["8x4"]}'),
            ('blackbox', f'expected module {MASTER["8x4"]}'),
        ):
            path = liberty(LIB['8x4'], 'ss', 'max') if kind == 'liberty' else artifact('8x4', kind)
            cases.append((kind + ' transplant', lambda b, r, kind=kind: transplant(b, r, kind),
                          f'1.5 8x4 {path}: {message}'))
        for member, corner, side in product(MEMBERS, TAGS, ('min', 'max')):
            path = liberty(LIB[member], corner, side)
            cases.append((f'{member} {corner}/{side} missing',
                          lambda b, r, path=path: remove_file(b, 'family', path),
                          f'1.5 {member} {path}: missing {corner}/{side} Liberty pair side'))
        self.assert_invalid_cases(cases)

    def test_release_ownership_controls(self):
        def leak(bundle, report, member, capture):
            file = row(bundle, 'family', artifact(member, 'lef'))
            destination = report['round_trip'][1]['manifest'] if capture else bundle['legacy']
            destination.append({key: value for key, value in file.items() if not capture or key != 'bytes'})

        def replace_legacy_timing(bundle, report):
            path = liberty(LIB['4x2'], 'tt', 'max')
            replace_bytes(bundle, 'legacy', path, row(bundle, 'family', path)['bytes'])
            bind_artifact(bundle, 'legacy', '4x2', path)
            refresh_observed_hashes(bundle, report, 'legacy')

        def swap_pair(bundle, report):
            path = liberty(LIB['8x2'], 'ff', 'min')
            other = liberty(LIB['8x2'], 'ff', 'max')
            replace_bytes(bundle, 'family', path, row(bundle, 'family', other)['bytes'])
            bind_artifact(bundle, 'family', '8x2', path)
            refresh_observed_hashes(bundle, report, 'family')

        def record_pair_missing(bundle, _report):
            record = DIR['8x2'] + '/liberty/record.json'
            mutate_json(bundle, 'family', record, lambda obj: obj['files'].pop())

        def record_pair_duplicated(bundle, _report):
            record = DIR['8x2'] + '/liberty/record.json'
            mutate_json(bundle, 'family', record, lambda obj: obj['files'].append(obj['files'][0]))

        def wrong_status_snapshot(_bundle, report):
            path = liberty(LIB['4x2'], 'tt', 'min')
            file = next(entry for entry in report['round_trip'][1]['manifest'] if entry['path'] == path)
            file['sha256'] = 'a' * 64

        controls = [
            ('legacy power-qualification leak', replace_legacy_timing,
             f'1.4 4x2 {liberty(LIB["4x2"], "tt", "max")}: original timing SHA-256 mismatch'),
            ('wrong side with refreshed record', swap_pair,
             f'1.5 8x2 {liberty(LIB["8x2"], "ff", "min")}: '
             'expected Liberty library zpdk45_sram_8x2__ff_1p10V_m40C__min'),
            ('missing Liberty record side', record_pair_missing,
             f'8x2 {liberty(LIB["8x2"], "ff", "max")}: missing ff/max Liberty record pair side'),
            ('duplicate Liberty record side', record_pair_duplicated,
             f'8x2 {liberty(LIB["8x2"], "tt", "min")}: duplicate Liberty binding'),
            ('wrong legacy status bytes', wrong_status_snapshot,
             f'round-trip legacy {liberty(LIB["4x2"], "tt", "min")}: preserved 1.4 SHA-256 mismatch'),
        ]
        for member, capture in product(('8x2', '8x4'), (False, True)):
            controls.append((f'legacy leak {member}, capture={capture}',
                             lambda b, r, m=member, c=capture: leak(b, r, m, c),
                             f'1.4 {member} {artifact(member, "lef")}: unexpected installed file'))
        self.assert_invalid_cases(controls)

    def test_manifest_binding_location_and_tool_controls(self):
        def duplicate(bundle, _report, conflict):
            path = artifact('8x4', 'gds')
            new = deepcopy(row(bundle, 'family', path))
            if conflict:
                new.update(bytes=b'other content', sha256=digest(b'other content'))
            bundle['family'].append(new)

        def descendant(bundle, _report):
            path = artifact('8x4', 'gds') + '/child'
            bundle['family'].append(dict(path=path, sha256=digest(b'child'), bytes=b'child'))

        def fallback(bundle, report, place):
            mixed(report)['events'][0]['path'] = f'{bundle[place]}/{liberty("zpdk45_std", "tt", "min")}'

        def bad_rollback_before(_bundle, report):
            corrupt_rollback(report, 'before')

        path = artifact('8x4', 'gds')
        cases = [
            ('current checkout', lambda b, r: b.update(kit=b['checkout'] + '/kit'), 'kit: overlaps checkout'),
            ('previous checkout', lambda b, r: b.update(kit=b['previous_checkout'] + '/kit'),
             'kit: overlaps previous_checkout'),
            ('kit ancestor', lambda b, r: b.update(kit='/sources'), 'kit: overlaps checkout'),
            ('round-trip not disposable', lambda b, r: b.update(roundtrip_kit=b['kit'] + '/child'),
             'roundtrip_kit: overlaps relocated kit'),
            ('noncanonical kit', lambda b, r: b.update(kit='/captured//relocated'), 'kit: non-canonical path'),
            ('noncanonical manifest path', lambda b, r: row(b, 'family', path).update(path='bad\\file'),
             '1.5: non-canonical path'),
            ('dotdot manifest path', lambda b, r: row(b, 'family', path).update(path='libs.ref/../view.gds'),
             '1.5: non-canonical path'),
            ('noncanonical trace path', lambda b, r: mixed(r)['source'].update(path=b['kit'] + '/./' + LOADER),
             'loader: non-canonical path'),
            ('checkout loader fallback', lambda b, r: mixed(r)['source'].update(path=b['checkout'] + '/' + LOADER),
             'checkout fallback or input outside kit'),
            ('previous checkout file fallback', lambda b, r: fallback(b, r, 'previous_checkout'),
             'checkout fallback or input outside kit'),
            ('relocated lookalike prefix', lambda b, r: mixed(r)['source'].update(path=b['kit'] + '-other/' + LOADER),
             'checkout fallback or input outside kit'),
            ('ancestor', descendant, f'{path}/child: ancestor/descendant file path collision'),
            ('conflicting hashes', lambda b, r: duplicate(b, r, True),
             f'{path}: conflicting digests for the same path'),
            ('duplicate identical path', lambda b, r: duplicate(b, r, False), f'{path}: duplicate file path'),
            ('file digest mismatch', lambda b, r: row(b, 'family', path).update(sha256='a' * 64),
             f'{path}: file SHA-256 differs from manifest'),
            ('invalid digest', lambda b, r: row(b, 'family', path).update(sha256='0' * 63),
             f'{path}: invalid SHA-256'),
            ('wrong pinned tool lock', lambda b, r: b.update(tool_lock_sha256='0' * 64), 'wrong pinned tool lock'),
            ('probe run tool failure', lambda b, r: mixed(r).update(exit_code=1),
             'relocated openroad tt loader: expected exit_code == 0'),
            ('caught trace failure', lambda b, r: mixed(r)['events'][0].update(exit_code=1),
             'relocated openroad tt loader trace event: expected exit_code == 0'),
            ('hierarchy tool failure', lambda b, r: r['hierarchy']['cdl'].update(exit_code=1),
             'CDL hierarchy: expected exit_code == 0'),
            ('status tool failure', lambda b, r: r['round_trip'][2]['status'].update(exit_code=1),
             'round-trip restored status: expected exit_code == 0'),
            ('rollback runner failure', lambda b, r: r['rollback'].update(exit_code=-1),
             'rollback: expected exit_code == 0'),
            ('bad round-trip order', lambda b, r: r['round_trip'].reverse(), 'wrong release switch order'),
            ('bad rollback baseline', bad_rollback_before, 'rollback before: expected a verifiable previous install'),
            ('invalid probe digest', lambda b, r: mixed(r)['events'][0].update(sha256='a' * 64),
             'input SHA-256 differs from snapshot'),
            ('wrong loader source', lambda b, r: mixed(r).update(
                source=reference(b['kit'], TECH_LEF, hashes(b['family']))), 'wrong loader source'),
        ]
        self.assert_invalid_cases(cases)

    def test_stale_round_trip_and_evidence_bindings(self):
        for paired, target in product((False, True), ('status', 'envelope')):
            with self.subTest(paired=paired, target=target):
                bundle, report = self.case()
                if paired:
                    accept_unknown(report)
                if target == 'status':
                    report['round_trip'][2]['status']['report'] += '\nAdditional report line'
                    seal(bundle, report, status=False)
                    message = 'round-trip restored: stale status binding'
                else:
                    seal(bundle, report)
                    report['hierarchy']['gds']['instances'].reverse()
                    bundle['report'] = encoded(report)
                    bundle['capture_report_sha256'] = digest(bundle['report'])
                    message = 'report: stale round-trip/evidence binding'
                self.assert_verdict(bundle, 2, message)

    def test_malformed_structure_controls(self):
        view = DIR['8x4'] + '/views.json'
        contract = DIR['8x4'] + '/macro.json'
        record = DIR['8x4'] + '/liberty/record.json'
        path = artifact('8x4', 'lef')
        lib = liberty(LIB['8x4'], 'ss', 'min')

        def change_file(bundle, target, raw):
            replace_bytes(bundle, 'family', target, raw)
            bind_artifact(bundle, 'family', '8x4', target)

        def no_power(bundle, _report):
            raw = row(bundle, 'family', lib)['bytes'].replace(b'internal_power', b'timing')
            change_file(bundle, lib, raw)

        def wrong_operating_corner(bundle, _report):
            raw = row(bundle, 'family', lib)['bytes'].replace(b'operating_conditions (ss)',
                                                             b'operating_conditions (tt)')
            change_file(bundle, lib, raw)

        cases = [
            ('probe inventory', lambda b, r: r['probes'].pop(), 'loader probes: missing required probe case'),
            ('probe duplicate', lambda b, r: r['probes'].append(deepcopy(mixed(r))),
             'unexpected or duplicate probe case'),
            ('bad invocation', lambda b, r: mixed(r).update(request='8x4'), 'loader request: expected an array'),
            ('wrong loader command', lambda b, r: mixed(r).update(command='load_other'),
             'expected invocation of zpdk45::load_sram'),
            ('bad trace event', lambda b, r: mixed(r)['events'][0].update(op='bogus'), 'unknown trace operation'),
            ('bad trace event array', lambda b, r: mixed(r).update(events={}), 'loader: expected an array'),
            ('malformed pins', lambda b, r: mixed(r)['instances'][0].update(pins=[]), 'expected pin mapping object'),
            ('duplicated instance', lambda b, r: mixed(r)['instances'].append(deepcopy(mixed(r)['instances'][0])),
             'loader: duplicate instance name'),
            ('duplicated edge', lambda b, r: r['hierarchy']['gds']['instances'].append(
                deepcopy(r['hierarchy']['gds']['instances'][0])), 'GDS hierarchy: duplicate instance name'),
            ('empty status text', lambda b, r: r['round_trip'][0]['status'].update(report=' \t'),
             'round-trip initial: empty or malformed status report'),
            ('wrong rollback capture type', lambda b, r: r['rollback']['after'].update(verified=1),
             'rollback after: expected verification observation'),
            ('wrong injection type', lambda b, r: r['rollback'].update(injected_failure=0),
             'rollback: expected staging-failure observation'),
            ('wrong prior version', lambda b, r: r['rollback'].update(previous_version='1.6'),
             'rollback: unknown previous version'),
            ('absent view', lambda b, r: remove_file(b, 'family', path), f'{path}: missing installed file'),
            ('empty view', lambda b, r: replace_bytes(b, 'family', path, b''),
             f'{path}: expected nonempty bounded bytes'),
            ('wrong view schema', lambda b, r: mutate_json(b, 'family', view, lambda v: v.update(schema=True)),
             'invalid view manifest schema'),
            ('view contract binding', lambda b, r: mutate_json(
                b, 'family', view, lambda v: v.update(contract_sha256='a' * 64)), 'views.json: stale contract SHA-256'),
            ('wrong view hash', lambda b, r: mutate_json(
                b, 'family', view, lambda v: v['files'].update({views('8x4')['lef']: 'a' * 64})),
             f'{path}: view manifest SHA-256 mismatch'),
            ('contract shape', lambda b, r: mutate_json(b, 'family', contract, lambda c: c.update(banks=True)),
             'macro.json: contract shape differs from member'),
            ('contract bus', lambda b, r: mutate_json(b, 'family', contract,
                                                      lambda c: c['ports_in_order'][3].update(range=[0, 2])),
             'macro.json A: invalid bus range'),
            ('record provenance', lambda b, r: mutate_json(
                b, 'family', record, lambda v: v.update(provenance='synthetic-fixture')),
             'record.json: expected measured Liberty record'),
            ('record master', lambda b, r: mutate_json(b, 'family', record, lambda v: v.update(master=MASTER['8x2'])),
             'record.json: record master differs from member'),
            ('record tool lock', lambda b, r: mutate_json(
                b, 'family', record, lambda v: v['tool'].update(lock_sha256='a' * 64)),
             'record.json: wrong measured tool lock'),
            ('bad record corner', lambda b, r: mutate_json(
                b, 'family', record, lambda v: v['files'][0].update(corner='slow')),
             'record.json: invalid corner/side'),
            ('bad record filename', lambda b, r: mutate_json(
                b, 'family', record, lambda v: v['files'][0].update(filename='other.lib')),
             'Liberty binding filename mismatch'),
            ('bad record digest', lambda b, r: mutate_json(
                b, 'family', record, lambda v: v['files'][0].update(sha256='a' * 64)),
             'Liberty record SHA-256 mismatch'),
            ('wrong operating corner', wrong_operating_corner, f'{lib}: expected Liberty operating corner ss'),
            ('missing power groups', no_power, f'{lib}: missing power-qualified Liberty groups'),
            ('invalid LEF text', lambda b, r: change_file(b, path, b'\xff'), f'{path}: invalid UTF-8'),
            ('GDS record size', lambda b, r: change_file(b, artifact('8x4', 'gds'), b'\x00\x00\x00\x00'),
             'malformed GDS record size'),
        ]
        self.assert_invalid_cases(cases)

    def test_untrusted_json_and_objects_preempt_semantic_failure(self):
        def append_value(raw, value):
            return raw[:-1] + b',"extra":' + value + b'}'

        cases = [
            ('empty', lambda raw: b'', 'report: expected nonempty bounded bytes'),
            ('non-UTF-8', lambda raw: raw + b'\xff', 'report: invalid UTF-8'),
            ('duplicate equivalent key', lambda raw: raw[:-1] + b',"sch\\u0065ma":1}', 'report: duplicate JSON key'),
            ('NaN', lambda raw: append_value(raw, b'NaN'), 'report: non-finite JSON number'),
            ('Inf', lambda raw: append_value(raw, b'Infinity'), 'report: non-finite JSON number'),
            ('overflow float', lambda raw: append_value(raw, b'-1e99999'), 'report: non-finite JSON number'),
            ('oversized integer', lambda raw: append_value(raw, b'1' + b'0' * 4400), 'report: oversized JSON integer'),
            ('extreme depth', lambda raw: append_value(raw, b'[' * 12000 + b'0' + b']' * 12000),
             'report: JSON nesting exceeds 64 levels'),
            ('unclosed escaped string', lambda raw: raw[:-1] + b',"extra":"' + b'\\"' * 32768,
             'report: malformed JSON'),
        ]
        for label, mutate, message in cases:
            with self.subTest(control=label):
                bundle, report = self.case()
                accept_unknown(report)
                seal(bundle, report)
                bundle['report'] = mutate(bundle['report'])
                start = process_time()
                self.assert_verdict(bundle, 2, message)
                if label == 'unclosed escaped string':
                    self.assertLess(process_time() - start, 2.0)

        for label, field, value, message in (
            ('uninitialized object', 'report', object.__new__(InstallVerdict),
             'report: expected nonempty bounded bytes'),
            ('oversized Python int', 'tool_lock_sha256', 10**4400, 'tool lock: invalid SHA-256'),
            ('nonfinite Python float', 'tool_lock_sha256', float('nan'), 'tool lock: invalid SHA-256'),
        ):
            with self.subTest(control=label):
                bundle, report = self.case()
                accept_unknown(report)
                seal(bundle, report)
                bundle[field] = value
                self.assert_verdict(bundle, 2, message)
        self.assert_verdict(object.__new__(InstallVerdict), 2, 'bundle: expected an object')

    def test_resolved_contract_guards(self):
        path = DIR['8x4'] + '/macro.json'
        cases = [
            ('revision', lambda c: c.update(version=9), 'invalid contract version'),
            ('master', lambda c: c.update(master=MASTER['8x2']), 'contract identity differs from member'),
            ('bit syntax', lambda c: c.update(scalar_bit_format='%s<%d>'), 'invalid bus mapping'),
            ('sampling', lambda c: c['sample'].update(edge='falling'), 'invalid sampling or initial state'),
            ('modes', lambda c: c['modes'].pop(), 'invalid mode declarations'),
            ('timing', lambda c: c['timing']['clock_limits'].pop(), 'invalid timing declarations'),
            ('port count', lambda c: c['ports_in_order'].pop(), 'wrong port count'),
            ('port direction', lambda c: c['ports_in_order'][0].update(direction='output'),
             'CLK: invalid port identity'),
            ('active level', lambda c: c['ports_in_order'][1].update(active=True), 'CS: invalid active level'),
            ('output load', lambda c: c['ports_in_order'][5].update(max_capacitance_ff=-1),
             'DOUT: invalid output load'),
        ]
        self.assert_invalid_cases([
            (name, lambda b, r, change=change: mutate_json(b, 'family', path, change), message)
            for name, change, message in cases
        ])

    def test_view_and_record_format_guards(self):
        gds = artifact('8x4', 'gds')
        lef = artifact('8x4', 'lef')
        cdl = artifact('8x4', 'cdl')
        verilog = artifact('8x4', 'blackbox')
        lib = liberty(LIB['8x4'], 'tt', 'min')
        view = DIR['8x4'] + '/views.json'
        record = DIR['8x4'] + '/liberty/record.json'

        def change_bytes(bundle, target, change):
            raw = row(bundle, 'family', target)['bytes']
            replace_bytes(bundle, 'family', target, change(raw))
            bind_artifact(bundle, 'family', '8x4', target)

        formats = [
            (gds, 'wrong first record', lambda raw: bytes([*raw[:2], 2]) + raw[3:], 'missing GDS header'),
            (gds, 'missing library end', lambda raw: raw[:-4], 'incomplete GDS hierarchy'),
            (gds, 'partial record header', lambda raw: raw[:-2], 'malformed GDS record stream'),
            (lef, 'unexpected comment end', lambda raw: raw + b'/* unclosed', 'unclosed comment'),
            (lef, 'missing library end', lambda raw: raw.replace(b'END LIBRARY\n', b''), 'missing LEF library end'),
            (cdl, 'missing subcircuit end', lambda raw: raw.split(b'.ends')[0], 'unclosed CDL subcircuit'),
            (cdl, 'wrong subcircuit end', lambda raw: raw.replace(b'.ends ZPDK45_SRAM_8X4', b'.ends OTHER'),
             'malformed CDL subcircuit end'),
            (verilog, 'wrong Verilog kind', lambda raw: raw.replace(b'(* blackbox *)\n', b''),
             'wrong Verilog view kind'),
            (lib, 'unclosed group', lambda raw: raw[:-2], 'unclosed Liberty group'),
            (lib, 'extra closing brace', lambda raw: raw + b'}', 'unmatched Liberty brace'),
            (lib, 'unclosed quoted value', lambda raw: raw + b'"unclosed', 'malformed quoted string'),
        ]
        records = [
            (view, 'non-object bindings', lambda data: data.update(files=[]), 'invalid view bindings'),
            (view, 'foreign view binding', lambda data: data['files'].update({'extra': '0' * 64}),
             'unexpected view binding'),
            (record, 'stale record contract', lambda data: data.update(contract_sha256='0' * 64),
             'stale contract SHA-256'),
            (record, 'malformed freeze digest', lambda data: data.update(freeze_sha256='wrong'),
             'freeze_sha256: invalid SHA-256'),
            (record, 'empty measurement bounds', lambda data: data.update(bounds={}), 'missing measured bounds'),
        ]
        self.assert_invalid_cases([
            (name, lambda b, r, path=path, change=change: change_bytes(b, path, change), f'{path}: {message}')
            for path, name, change, message in formats
        ] + [
            (name, lambda b, r, path=path, change=change: mutate_json(b, 'family', path, change), message)
            for path, name, change, message in records
        ])

    def test_boolean_values_do_not_satisfy_integer_fields(self):
        self.assert_invalid_cases([
            ('probe exit', lambda b, r: mixed(r).update(exit_code=False), 'loader: expected exit_code == 0'),
            ('status exit', lambda b, r: r['round_trip'][0]['status'].update(exit_code=False),
             'round-trip initial status: expected exit_code == 0'),
            ('report schema', lambda b, r: r.update(schema=True), 'report: invalid schema'),
        ])

    def assert_invalid_cases(self, cases, *, paired_fault=accept_unknown):
        for (label, mutate, message), paired in product(cases, (False, True)):
            with self.subTest(control=label, paired=paired):
                bundle, report = self.case()
                if paired:
                    paired_fault(report)
                mutate(bundle, report)
                seal(bundle, report)
                self.assert_verdict(bundle, 2, message)
