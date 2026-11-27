# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Select the kit version and regenerate the pages for that selection."""
import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha256
from importlib import reload
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.status_inputs import STATUS_INPUTS, input_digests
from generators.klayout import release
from generators.sram.liberty_release import _unique_fields

ROOT = release.ROOT


def generated_pages():
    from docs.guide.generate_reference import render as guide
    from models.fit.limits import render as limits

    pages = {ROOT/name: text.encode() for name, text in guide(include_user_pages=True).items()}
    pages[ROOT/'docs/limits.md'] = limits().encode()
    return pages


def status_rows(table):
    return [line for line in table.decode().splitlines()
            if line.startswith('| ') and not line.startswith(('| Covers |', '| --- |'))]


def bind_inputs(table, inputs):
    """Bind each check and its input digest to the bytes of its report."""
    report = sha256(table).digest()
    return {name: sha256(report + name.encode() + b'\0' + digest.encode()).hexdigest()
            for name, digest in inputs.items() if isinstance(digest, str)}


def result_inputs(table, runner, *, runner_exit=None):
    """Authenticate the results against the registry and the runner's own renderer."""
    record = json.loads((ROOT/'build/checks/results.json').read_bytes(), object_pairs_hook=_unique_fields)
    try:
        rows = record['results']
        names = runner.CHECKS.keys()
        digests = record['input_digests']
        if (not isinstance(rows, list) or len(rows) != len(names)
                or {row['name'] for row in rows} != names
                or digests.keys() != names
                or not all(re.fullmatch(r'(?:kit:)?[0-9a-f]{64}', digest) for digest in digests.values())):
            raise ValueError('Expected one result and one input digest per registered check')
        if any(row['status'] not in ('pass', 'fail', 'could not run', 'not run')
               or not isinstance(row['counts'], dict) for row in rows):
            raise ValueError('Invalid result row')
        expected_exit = runner.exit_code(rows)
        # Some integrations capture the process exit alongside the runner JSON.
        exits = [record['exit_code']] if 'exit_code' in record else []
        if runner_exit is not None:
            exits.append(runner_exit)
        if not exits or any(type(code) is not int or code != expected_exit for code in exits):
            raise ValueError('A recorded runner exit matching the row statuses is required')
        seconds, budget = record['wall_seconds'], record['process_budget']
        if (type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0
                or type(budget) is not int or budget < 1
                or record['budget_seconds'] != 1800 or record['over_budget'] is not (seconds > 1800)):
            raise ValueError('Invalid run timing or budget')
        if (record['status_sha256'] != sha256(table).hexdigest()
                or runner.render(rows, seconds, budget).encode() != table):
            raise ValueError('Rendered results differ from docs/status.md')
    except (AttributeError, IndexError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError('Malformed check results') from exc
    return bind_inputs(table, digests)


def publication_text(status_sha256, bound_inputs):
    lines = [
        # REUSE-IgnoreStart
        '# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors',
        '# SPDX-License-Identifier: Apache-2.0',
        # REUSE-IgnoreEnd
        '',
        f'status_sha256 = "{status_sha256}"', '', '[input_digests]',
    ]
    lines.extend(f'{json.dumps(name)} = "{digest}"' for name, digest in sorted(bound_inputs.items()))
    return '\n'.join(lines) + '\n'


def read_companion(path):
    """Reject any bytes outside the canonical publication format, including comments."""
    try:
        raw = path.read_bytes()
        record = tomllib.loads(raw.decode('utf-8'))
        status_hash = record['status_sha256']
        inputs = record['input_digests']
        if (isinstance(status_hash, str) and re.fullmatch(r'[0-9a-f]{64}', status_hash)
                and isinstance(inputs, dict)
                and all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)
                        for value in inputs.values())
                and raw == publication_text(status_hash, inputs).encode()):
            return record
    except (OSError, ValueError, KeyError):
        pass
    return {}


def matching_inputs(record, table, checks):
    if record.get('status_sha256') == sha256(table).hexdigest() and record['input_digests'].keys() == checks.keys():
        return record['input_digests']
    return None


def archived_inputs(path, table, checks, publication):
    archived = read_companion(path.with_suffix('.toml'))
    inputs = matching_inputs(archived, table, checks)
    if inputs is None or not publication:
        return None
    # All bindings include the report hash. An identical complete set
    # identifies the same publication even if one copy's hash was damaged.
    same_bindings = inputs == publication['input_digests']
    same_report = archived['status_sha256'] == publication['status_sha256']
    if same_report != same_bindings:
        return None
    return inputs


def publish_status(runner_exit=None):
    """Publish the validated report and refresh the selected release's archive."""
    archive = ROOT/'build/release-status'
    with release_update(archive) as replace:
        from checks import run_all as runner

        table = (ROOT/'docs/status.md').read_bytes()
        inputs = result_inputs(table, runner, runner_exit=runner_exit)
        companion = publication_text(sha256(table).hexdigest(), inputs).encode()
        tag = release.checked_release(release.read(ROOT/'tech/kit.json')['version'], 'kit version')
        replace(archive/f'{tag}.md', table)
        replace(archive/f'{tag}.toml', companion)
        replace(ROOT/STATUS_INPUTS, companion)


def select_rows(table, inputs, current, checks, render):
    """Keep a whole report verbatim, or copy only verified rows into a fresh table."""
    try:
        rows = status_rows(table) if inputs else []
    except UnicodeDecodeError:
        rows = []
    titles = [line.split(' | ', 1)[0][2:] for line in rows]
    names = {title: name for name, title in checks.items()}
    expected = set(names)
    complete = len(titles) == len(expected) and set(titles) == expected
    retained = {}
    if complete:
        retained = {title: row for title, row in zip(titles, rows)
                    if names[title] in current and inputs.get(names[title]) == current[names[title]]}
    if complete and len(retained) == len(rows):
        return table, False

    pending = [dict(name=name, status='not run', counts={}) for name in checks]
    fresh = render(pending, None, None)
    pending_rows = set(status_rows(fresh.encode()))
    if complete and all(title in retained or row in pending_rows
                        for title, row in zip(titles, rows)):
        return table, False
    lines = fresh.splitlines()
    for index, line in enumerate(lines):
        if line.startswith('| '):
            lines[index] = retained.get(line.split(' | ', 1)[0][2:], line)
    return ('\n'.join(lines) + '\n').encode(), True


@contextmanager
def release_update(archive):
    """Serialize publication and selection, and roll back partial updates."""
    archive.mkdir(parents=True, exist_ok=True)
    with (archive/'lock').open('a') as lock, tempfile.TemporaryDirectory(dir=archive) as staging:
        fcntl.flock(lock, fcntl.LOCK_EX)
        originals = {}
        stage = Path(staging)

        def replace(path, contents):
            old = path.read_bytes() if path.exists() else None
            if old != contents:
                pending = stage / 'pending'
                pending.write_bytes(contents)
                if old is not None:
                    pending.chmod(path.stat().st_mode)
                path.parent.mkdir(parents=True, exist_ok=True)
                if path not in originals:
                    original = None
                    if old is not None or path.is_symlink():
                        original = stage / f'original-{len(originals)}'
                        os.link(path, original, follow_symlinks=False)
                    originals[path] = original
                pending.replace(path)

        try:
            yield replace
        except BaseException:
            for path, original in reversed(originals.items()):
                if original is None:
                    path.unlink(missing_ok=True)
                # A refused replacement still has its original directory entry.
                elif not os.path.samestat(path.lstat(), original.lstat()):
                    original.replace(path)
            raise


def _set_version(tag):
    if release.version(tag) is None or tag.startswith('v'):
        raise ValueError('Expected a numeric major.minor kit version')
    archive = ROOT / 'build/release-status'
    with release_update(archive) as replace:
        marker = ROOT / 'tech/kit.json'
        original = marker.read_bytes()
        config = json.loads(original)
        previous = release.checked_release(config['version'], 'kit version')
        config['version'] = tag
        new_marker = (json.dumps(config, indent=2, ensure_ascii=False) + '\n').encode()
        prior = archive / f'{previous}.md'
        target = archive / f'{tag}.md'
        status = ROOT/'docs/status.md'
        table = status.read_bytes() if status.is_file() else b''
        from checks import run_all as runner

        publication = read_companion(ROOT/STATUS_INPUTS)
        inputs = matching_inputs(publication, table, runner.CHECKS)
        archived_page = prior.is_file() and prior.read_bytes() == table
        if archived_page:
            inputs = archived_inputs(prior, table, runner.CHECKS, publication)
        elif publication and publication['status_sha256'] != sha256(table).hexdigest():
            # A different report can carry local measurements or a prior selection.
            try:
                inputs = result_inputs(table, runner)
            except (ValueError, OSError):
                inputs = None

        def save(path, report, evidence):
            replace(path, report)
            contents = publication_text(sha256(report).hexdigest(), evidence).encode() if evidence is not None else b''
            replace(path.with_suffix('.toml'), contents)

        if previous != tag and table:
            save(prior, table, inputs)
        replace(marker, new_marker)
        if previous != tag:
            # The runner filters its registrations when its module is loaded.
            reload(runner)
        pages = generated_pages()
        for path, contents in pages.items():
            replace(path, contents)
        checks = runner.CHECKS
        if previous != tag:
            if target.is_file():
                table = target.read_bytes()
                inputs = archived_inputs(target, table, checks, publication)
            elif inputs is None or inputs.keys() != checks.keys():
                # A fresh checkout may already carry the target version's report.
                inputs = None if archived_page else matching_inputs(publication, table, checks)
        current = input_digests(ROOT, checks)
        table, pending = select_rows(table, inputs or {}, bind_inputs(table, current), checks, runner.render)
        if pending:
            print(f'Checks without matching inputs for kit {tag} are marked not run. '
                  'Run `make check` to regenerate docs/status.md.')
        replace(status, table)
        # Missing inputs can bind a pending row, but can never match a real digest.
        evidence = inputs
        if pending:
            evidence = bind_inputs(table, {name: current.get(name, 'unavailable') for name in checks})
        save(target, table, evidence)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('version', nargs='?', metavar='MAJOR.MINOR')
    action.add_argument('--publish-status', action='store_true',
                        help='record the inputs for the report produced by make check')
    parser.add_argument('--runner-exit', type=int, choices=(0, 1),
                        help='exit status captured from checks/run_all.py for publication')
    args = parser.parse_args()
    if args.runner_exit is not None and not args.publish_status:
        parser.error('--runner-exit requires --publish-status')
    if args.publish_status:
        try:
            publish_status(args.runner_exit)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    else:
        _set_version(args.version)
