"""Portable identities, compact summaries and installation of shipped Liberty."""
import hashlib
import json
from pathlib import Path
import shutil

from . import writer
from .config import ROOT, CORNERS, GRIDS, Grid, ALL_NAMES
from generators.digital.stdcells import generate
from generators.digital.stdcells.generate import build, cdl

MODELS = ('zpdk45_mc.lib', 'zpdk45_corner.lib')
STALE = 'Liberty files are stale or incomplete; run make liberty.'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def filename(corner):
    return 'zpdk45_std__' + CORNERS[corner][2] + '.lib'


def grid_entry(name):
    grid = GRIDS[name]
    return dict(name=name, slews_ps=list(grid.slews_ps), loads_ff=list(grid.loads_ff))


def recorded_grid(record):
    entry = record['grid']
    if entry != grid_entry(entry['name']):
        raise ValueError('Invalid recorded grid')
    return Grid(tuple(entry['slews_ps']), tuple(entry['loads_ff']))


def input_identities(root=ROOT, grid='shipped'):
    root = Path(root)
    inputs = {'cells/' + name + '.cdl': digest(cdl(build(name, root=root)).encode())
              for name in ALL_NAMES}
    sources = [root/'models/lib'/name for name in MODELS]
    sources += sorted((root/'generators/digital/liberty').glob('*.py'))
    from .characterize.shipped_inputs import source_digest
    for source in sources:
        name = source.relative_to(root).as_posix()
        inputs[name] = source_digest(name, digest(source.read_bytes()))
    axes = GRIDS[grid]
    inputs['configuration'] = digest(json.dumps(dict(corners=CORNERS,
        slews_ps=axes.slews_ps, loads_ff=axes.loads_ff), sort_keys=True).encode())
    return inputs


def comparison_identities(root=ROOT):
    """Informational provenance, deliberately excluded from table freshness."""
    root = Path(root)
    return {p.relative_to(root).as_posix(): digest(p.read_bytes())
            for p in sorted((root/'checks/liberty').glob('*.py'))}


def counts(data):
    return dict(cells=len(data['cells']), arcs=sum(len(writer.arcs(s)) for s in data['cells'].values()),
                values=len(writer.validated(data)))


def check_metadata(record):
    if record['schema'] != 2 or record['simulator'] != 'ngspice-44.2':
        raise ValueError('Invalid record')
    if set(record['corners']) != set(CORNERS):
        raise ValueError('Invalid corner inventory')
    summary = record['independent']
    if summary['passed'] != summary['entries'] or any(
            summary['per_corner'][c]['entries'] < 133 for c in CORNERS):
        raise ValueError('Incomplete independent comparison')


def verify(directory=None, root=ROOT, current=None):
    directory = Path(directory) if directory is not None else Path(root)/'liberty'
    try:
        record = json.loads((directory/'record.json').read_text())
        if record['schema'] == 4:
            from .characterize.release import verify_final
            return verify_final(directory, record)
        check_metadata(record)
        grid = recorded_grid(record)
        if record['inputs'] != (input_identities(root, grid=record['grid']['name']) if current is None else current):
            raise ValueError('Changed inputs')
        expected = {filename(c) for c in CORNERS}
        if set(record['files']) != expected or {p.name for p in directory.glob('*.lib')} != expected:
            raise ValueError('Invalid file inventory')
        for corner in CORNERS:
            entry = record['corners'][corner]
            content = (directory/filename(corner)).read_bytes()
            if digest(content) != record['files'][filename(corner)]:
                raise ValueError('Changed Liberty file')
            data = writer.read_library(content.decode(), corner, grid=grid)
            if counts(data) != entry['counts']:
                raise ValueError('Changed measurement counts')
        from checks.liberty.validation import ordering
        facts = ordering({c: writer.read_values((directory/filename(c)).read_text()) for c in CORNERS})
        if facts != record['ordering'] or facts['exceptions']:
            raise ValueError('Invalid corner facts')
        return record
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(STALE) from exc


def publish(source, destination, summary, interpolation, ordering_result, inputs, *, grid='shipped'):
    source, destination = Path(source), Path(destination)
    if inputs != input_identities(grid=grid):
        raise ValueError('Characterization inputs changed during regeneration; run make liberty.')
    record = dict(schema=2, simulator='ngspice-44.2', grid=grid_entry(grid), inputs=inputs, files={}, corners={},
                  independent=dict(summary, source_sha256=comparison_identities()), interpolation=interpolation, ordering=ordering_result)
    for corner in CORNERS:
        data = json.loads((source/(corner+'.json')).read_text())
        content = (source/(corner+'.lib')).read_bytes()
        if writer.read_grid(writer.parse(content.decode())) != GRIDS[grid]:
            raise ValueError('Liberty axes differ from the release grid')
        writer.round_trip(data, content.decode())
        record['files'][filename(corner)] = digest(content)
        record['corners'][corner] = dict(counts=counts(data))
    # Publish only after all native comparisons and exact parse-back succeed.
    destination.mkdir(parents=True, exist_ok=True)
    for corner in CORNERS:
        shutil.copyfile(source/(corner+'.lib'), destination/filename(corner))
    (destination/'record.json').write_text(json.dumps(record, indent=2, allow_nan=False)+'\n')
    verify(destination, current=inputs)
    return record


def republish_arc_senses(source=ROOT/'liberty', *, destination=None):
    """Publish corrected conditional senses using the recorded measurements."""
    source = Path(source)
    destination = source if destination is None else Path(destination)
    record = json.loads((source/'record.json').read_text())
    check_metadata(record)
    grid = recorded_grid(record)
    current = input_identities(grid=record['grid']['name'])
    old = record['inputs']
    changed = {key for key in current if current[key] != old.get(key)}
    allowed = {'generators/digital/liberty/' + name
               for name in ('config.py', 'writer.py', 'record.py')}
    if old.keys() != current.keys() or not changed <= allowed:
        raise ValueError('Characterization inputs outside arc-sense publication changed')
    names = {filename(corner) for corner in CORNERS}
    if set(record['files']) != names or {p.name for p in source.glob('*.lib')} != names:
        raise ValueError('Invalid file inventory')
    outputs, values = {}, {}
    for corner in CORNERS:
        name = filename(corner)
        content = (source/name).read_bytes()
        if digest(content) != record['files'][name]:
            raise ValueError('Source Liberty hash differs from the record')
        text = writer.reemit_arc_senses(content.decode(), corner, grid=grid)
        data = writer.read_library(text, corner, grid=grid)
        if counts(data) != record['corners'][corner]['counts']:
            raise ValueError('Changed measurement counts')
        outputs[name] = text.encode()
        values[corner] = writer.validated(data)
    from checks.liberty.validation import ordering
    facts = ordering(values)
    if facts != record['ordering'] or facts['exceptions']:
        raise ValueError('Changed corner ordering')
    record['inputs'] = current
    record['files'] = {name: digest(content) for name, content in outputs.items()}
    # The independent comparison hashes describe the original measurements.
    destination.mkdir(parents=True, exist_ok=True)
    for name, content in outputs.items():
        (destination/name).write_bytes(content)
    (destination/'record.json').write_text(json.dumps(record, indent=2, allow_nan=False)+'\n')
    verify(destination, current=current)
    return record


def install(out, root=ROOT):
    source = Path(root)/'liberty'
    receipt = verify(source, root)
    if receipt['schema'] == 4 and set(receipt['cell_set']['cells']) != set(generate.ALL_NAMES):
        raise ValueError('The final Liberty release and installed standard-cell inventories differ')
    target = Path(out)/'libs.ref/zpdk45_std/liberty'
    target.mkdir(parents=True, exist_ok=True)
    for name in ('record.json', *receipt['files']):
        shutil.copyfile(source/name, target/name)
    # Remove former release views from an existing kit when switching views.
    for path in target.glob('zpdk45_std__*.lib'):
        if path.name not in receipt['files']:
            path.unlink()
    return target
