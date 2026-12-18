# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Select the kit version and regenerate the pages for that selection."""
import argparse
from contextlib import ExitStack, contextmanager
import ctypes
import errno
import fcntl
from functools import partial
from hashlib import sha256
from importlib import reload
import json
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
import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from checks.status_inputs import STATUS_INPUTS, input_digests
from generators.klayout import release

ROOT = release.ROOT
STOP_SIGNALS = {signal.SIGINT, signal.SIGTERM}
GITIGNORE_CLASSES = {
    b'alnum': b'A-Za-z0-9', b'alpha': b'A-Za-z', b'blank': b' \t',
    b'cntrl': b'\x00-\x1f\x7f', b'digit': b'0-9', b'graph': b'!-~',
    b'lower': b'a-z', b'print': b' -~', b'punct': rb'!-\/:-@\[-`{-~',
    b'space': b' \t\n\r', b'upper': b'A-Z', b'xdigit': b'A-Fa-f0-9',
}


def checkout_bracket(pattern, index):
    """Translate a Git bracket expression over filename bytes."""
    negated = pattern[index:index + 1] in (b'!', b'^')
    index += negated
    members = []
    previous = b''
    while index < len(pattern):
        char = pattern[index:index + 1]
        index += 1
        if char == b'\\':
            char = pattern[index:index + 1]
            index += 1
            members.append(re.escape(char))
        elif char == b'-' and previous and pattern[index:index + 1] not in (b'', b']'):
            index += pattern[index:index + 1] == b'\\'
            end = pattern[index:index + 1]
            index += 1
            if previous <= end:
                members.append(re.escape(previous) + b'-' + re.escape(end))
            char = b''
        elif char == b'[' and pattern[index:index + 1] == b':':
            end = pattern.find(b']', index + 1)
            if end < 0:
                break
            if pattern[end - 1:end] == b':':
                name = pattern[index + 1:end - 1]
                if name not in GITIGNORE_CLASSES:
                    raise ValueError('Unknown Git ignore character class')
                members.append(GITIGNORE_CLASSES[name])
                char = b''
                index = end + 1
            else:
                members.append(rb'\[')
        else:
            members.append(re.escape(char))
        if pattern[index:index + 1] == b']':
            return (b'[^' if negated else b'[') + b''.join(members) + b']', index + 1
        previous = char
    raise ValueError('Unclosed Git ignore character class')


def checkout_component(tokens):
    if len(tokens) > 1 and all(token == b'*' for token in tokens):
        return None  # A whole globstar component can cross slashes.
    chunks = [b'']
    for token in tokens:
        if token == b'*':
            if len(chunks) == 1 or chunks[-1]:
                chunks.append(b'')
        else:
            chunks[-1] += token
    prefix, *rest = chunks
    if rest:
        # Commit to the earliest match for each interior star and its suffix.
        prefix += b''.join(b'(?>.*?' + chunk + b')' for chunk in rest[:-1])
        prefix += b'.*' + rest[-1]
    return re.compile(prefix, re.DOTALL).fullmatch


def checkout_pattern(pattern):
    tokens = []
    index = 0
    while index < len(pattern):
        char = pattern[index:index + 1]
        index += 1
        escaped = char == b'\\'
        if escaped:
            char = pattern[index:index + 1]
            if not char:
                raise ValueError('Trailing escape in Git ignore pattern')
            index += 1
        if char == b'/':
            yield checkout_component(tokens)
            tokens = []
        elif not escaped and char == b'[':
            bracket, index = checkout_bracket(pattern, index)
            tokens.append(bracket)
        elif not escaped and char in (b'*', b'?'):
            tokens.append(b'.' if char == b'?' else char)
        else:
            tokens.append(re.escape(char))
    yield checkout_component(tokens)


def checkout_ignore_rules(lines):
    for line in lines:
        # A backslash can protect a trailing space or a special character.
        line = re.sub(rb'(?<!\\)((?:\\\\)*) +$', rb'\1', line.removesuffix(b'\r'))
        if not line or line.startswith(b'#'):
            continue
        include = line.startswith(b'!')
        rule = line.removeprefix(b'!')
        directory_only = rule.endswith(b'/')
        rule = rule.removesuffix(b'/')
        anchored = b'/' in rule
        pattern = rule.removeprefix(b'/')
        if pattern:
            try:
                selectors = tuple(checkout_pattern(pattern))
            except ValueError:
                continue  # An invalid Git pattern never matches.
            yield selectors, anchored, directory_only, include


def matches_checkout_glob(parts, pattern):
    # Track how many path components each prefix of the pattern can consume.
    positions = {0}
    for index, selector in enumerate(pattern):
        if not positions:
            return False
        if selector is None:
            # A trailing /** requires a descendant. Elsewhere **/ can be empty.
            start = min(positions) + (index == len(pattern) - 1)
            positions = range(start, len(parts) + 1)
        else:
            positions = {pos + 1 for pos in positions
                         if pos < len(parts) and selector(parts[pos])}
    return len(parts) in positions


def checkout_ignored(parts, rules, *, directory):
    parts = tuple(map(os.fsencode, parts))
    ignored = False
    for pattern, anchored, directory_only, include in rules:
        if directory or not directory_only:
            if matches_checkout_glob(parts if anchored else parts[-1:], pattern):
                ignored = not include
    return ignored


def checkout_files(source):
    source = source.resolve()
    metadata = source/'.git'
    if metadata.is_symlink():
        raise ValueError('Unexpected symlink at checkout metadata')
    if metadata.is_file():
        # An exported worktree can retain a pointer to unavailable metadata.
        pointer = metadata.read_text(encoding='utf-8').strip()
        metadata = source/pointer.removeprefix('gitdir: ')
    if metadata.is_dir() and shutil.which('git'):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        index = subprocess.check_output(['git', 'ls-files', '--cached', '-z'], cwd=source, env=env)
        yield from (Path(os.fsdecode(name)) for name in index.split(b'\0') if name)
        return

    ignore = source/'.gitignore'
    if not ignore.resolve().is_relative_to(source.resolve()):
        raise ValueError('Link leaves checkout: .gitignore')
    rules = tuple(checkout_ignore_rules(ignore.read_bytes().split(b'\n')))
    cache = source/os.environ.get('TOOLS_CACHE', 'build/cache')
    cache_directory = cache.resolve()
    # Path.walk lists symlinks to directories in files when links are not
    # followed, so copy_checkout checks and copies the link itself.
    for directory, dirs, files in source.walk(follow_symlinks=False):
        parts = directory.relative_to(source).parts
        # A negated child rule can only apply if its parent is visited.
        dirs[:] = [name for name in dirs if name not in ('.git', 'build', '__pycache__')
                   and directory/name != cache_directory
                   and not checkout_ignored((*parts, name), rules, directory=True)]
        for name in files:
            path = directory/name
            if (name == '.git' or path == cache or name.endswith('.pyc')
                    or checkout_ignored((*parts, name), rules, directory=False)):
                continue
            yield path.relative_to(source)


def copy_entry(source, target, *, copy_function=shutil.copy2):
    if source.is_symlink():
        # shutil's file copy can stat the referent before checking the link.
        os.symlink(os.readlink(source), target)
        shutil.copystat(source, target, follow_symlinks=False)
    else:
        copy_function(source, target, follow_symlinks=False)


def copy_checkout(source, destination, *, copy_function=shutil.copy2):
    root = source.resolve()
    for name in checkout_files(source):
        path = source/name
        target = destination/name
        if not path.resolve().is_relative_to(root):
            raise ValueError(f'Link leaves checkout: {name}')
        if path.is_symlink() and not (target.parent/path.readlink()).resolve().is_relative_to(destination.resolve()):
            raise ValueError(f'Link leaves checkout: {name}')
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_entry(path, target, copy_function=copy_function)
    return destination


def generated_pages():
    from docs.guide.generate_reference import render as guide
    from docs.guide.links import unavailable_links
    from models.fit.limits import render as limits

    pages = {ROOT/name: text.encode('utf-8') for name, text in guide(ROOT, include_user_pages=True).items()}
    pages[ROOT/'docs/limits.md'] = limits(ROOT).encode('utf-8')
    selection = release.Projection(ROOT/'tech')
    for group in release.later_components(selection.version):
        terms = group.get('guide_terms')
        if not terms:
            continue
        tag = re.escape(group['release'])
        # A bare version number can also be a physical dimension.
        version = rf'(?<![\w.])(?:v{tag}|{tag}(?![ \t]+[µμ]m\b))(?![\w]|\.\d)'
        pattern = re.compile('|'.join([version, *map(re.escape, terms)]), re.IGNORECASE)
        for path, contents in pages.items():
            match = pattern.search(contents.decode('utf-8'))
            if match:
                raise ValueError(f'{path.relative_to(ROOT)}: later release reference {match[0]!r}')
    for path, contents in pages.items():
        unavailable = unavailable_links(ROOT, path, contents.decode('utf-8'), selection)
        if unavailable:
            raise ValueError(f'{path.relative_to(ROOT)}: unavailable release link {unavailable[0]!r}')
    return pages


def status_rows(table):
    return [line for line in table.decode().splitlines()
            if line.startswith('| ') and not line.startswith(('| Covers |', '| --- |'))]


def bind_inputs(table, inputs):
    """Bind each check and its input digest to the bytes of its report."""
    report = sha256(table).digest()
    return {name: sha256(report + name.encode() + b'\0' + digest.encode()).hexdigest()
            for name, digest in inputs.items() if isinstance(digest, str)}


def valid_seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def result_inputs(table, runner, *, runner_exit=None, require_current=False, staged=False,
                  publishing=False, directory=None):
    """Authenticate the results against the registry and the runner's own renderer."""
    if directory is None:
        with runner.open_directory(ROOT/'build/checks') as stage:
            raw = runner.read_staged(stage, 'results.json')
    else:
        raw = runner.read_staged(directory, 'results.json')
    record = release.loads_strict(raw, source='results.json')
    try:
        if record.get('inputs_changed_during_run', False) is not False:
            raise ValueError('Check results cannot be used when inputs or tools changed during the run')
        rows = record['results']
        if publishing or require_current:
            cold = record.get('cold') is True and record.get('reused_checks') == []
        else:
            historical = 'reuse_input_digests' not in record and 'tool_fingerprint' not in record
            cold = record.get('cold', historical) is True and not record.get('reused_checks')
        if not cold or any(row.get('reused') for row in rows):
            raise ValueError('Status publication requires cold check results')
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
        if not valid_seconds(seconds) or type(budget) is not int or budget < 1:
            raise ValueError('Invalid run timing or process budget')
        if 'schema_version' in record:
            version = record['schema_version']
            if type(version) is not int or version != runner.RESULTS_SCHEMA_VERSION:
                raise ValueError('Unknown check results format')
            if 'budget_seconds' in record or 'over_budget' in record:
                raise ValueError('Unexpected time classification in check results')
            if any(not valid_seconds(row.get('wall_seconds'))
                   for row in rows if 'wall_seconds' in row or row['status'] in ('pass', 'fail')):
                raise ValueError('Invalid check wall time')
            rendered = runner.render(rows, seconds, budget)
        else:
            if require_current or publishing:
                raise ValueError('Expected the current check results format')
            limit = record['budget_seconds']
            if (type(limit) is not int or limit not in (1800, 3600)
                    or (staged and limit != 3600)
                    or record['over_budget'] is not (seconds > limit)):
                raise ValueError('Invalid run timing or budget')
            rendered = runner.render_legacy(rows, seconds, budget, limit)
        if record['status_sha256'] != sha256(table).hexdigest() or rendered.encode() != table:
            raise ValueError('Rendered results differ from the status page')
        # A new publication must describe the current inputs. Release
        # switching checks saved bindings against current inputs per row.
        if publishing and digests != input_digests(ROOT, runner.CHECKS):
            raise ValueError('Check result digests do not match the checkout inputs')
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


def publish_status(runner_exit=None, *, require_staged=False, verify=None):
    """Publish the validated report and refresh the selected release's archive."""
    archive = ROOT/'build/release-status'
    with release_update(archive, verify=verify) as (replace, config, _):
        tag = config['version']
        from checks import run_all as runner

        with runner.open_directory(ROOT/'build/checks') as directory:
            try:
                table = runner.read_staged(directory, 'status.md')
            except FileNotFoundError:
                if require_staged:
                    raise
                table = (ROOT/'docs/status.md').read_bytes()
            inputs = result_inputs(table, runner, runner_exit=runner_exit, require_current=True,
                                   publishing=True, directory=directory)
        companion = publication_text(sha256(table).hexdigest(), inputs).encode()
        replace(archive/f'{tag}.md', table)
        replace(archive/f'{tag}.toml', companion)
        replace(ROOT/'docs/status.md', table)
        replace(ROOT/STATUS_INPUTS, companion)
    return table, companion


def check_pinned_archive():
    from env.lock import load_lock, verify_input

    cache = Path(os.environ['TOOLS_CACHE'])
    pins = load_lock(ROOT/'env/tools.lock.json')
    pin = next((item for item in pins if item['name'] == 'ngspice' and item['kind'] == 'file'), None)
    if pin is None:
        raise ValueError('Expected a pinned ngspice file in the tool lock')
    archive = cache/pin['filename']
    if not archive.is_file():
        raise ValueError(f'Missing pinned archive {archive.name} in TOOLS_CACHE')
    verify_input(pin, archive)


def verify_status(table, companion, *, run=None):
    """Rebuild a clean checkout and require the restored publication to match."""
    from checks.run_all import CHECKS

    if run is None:
        run = subprocess.run
    check_pinned_archive()
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
    build = ROOT/'build'
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=build) as folder:
        checkout = copy_checkout(ROOT, Path(folder))
        config = release.read(checkout/'tech/kit.json')
        version = config['version']
        others = [tag for tag in release.selectable_versions(config) if tag != version]
        for module, args in [('pdk', []), *(('set_version', [tag]) for tag in [*others, version])]:
            run([sys.executable, '-m', f'generators.klayout.{module}', *args],
                cwd=checkout, env=env, check=True)

        restored = (checkout/'docs/status.md').read_bytes()
        if restored != table:
            raise ValueError(f'Restored docs/status.md differs from the {version} publication')
        evidence = checkout/STATUS_INPUTS
        if evidence.read_bytes() != companion:
            raise ValueError('Status companion changed during the version switch')
        bindings = matching_inputs(read_companion(evidence), restored, CHECKS)
        if bindings != bind_inputs(restored, input_digests(checkout, CHECKS)):
            raise ValueError('Status companion does not match the restored page and rebuilt inputs')
    route = ' -> '.join([version, *others, version])
    print(f'Verified the published page and companion after switching {route}.')


def run_under_lock(lock, argv, *, cwd, env=None, check=False, pass_lock=False):
    """Hold the inherited checkout lock until all descendants have exited."""
    group = os.getpgrp()
    guard = os.fork()
    if guard == 0:
        code = 125
        try:
            # Only the guard leaves the foreground group. The command and its
            # children still receive terminal interrupts in the ordinary way.
            os.setpgid(0, 0)
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.prctl(36, 1, 0, 0, 0) != 0:  # Linux PR_SET_CHILD_SUBREAPER
                raise OSError(ctypes.get_errno(), 'Cannot adopt orphaned check processes')
            # A stop directed at every process must spare the lock holder.
            # Only the guard keeps this mask. Its command inherits the
            # caller's mask and can still be stopped during exec or later.
            previous = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
            pass_fds = ()
            if pass_lock:
                from checks.run_all import CHECK_LOCK_FD

                env = {**(os.environ if env is None else env), CHECK_LOCK_FD: str(lock.fileno())}
                pass_fds = (lock.fileno(),)
            child = subprocess.Popen(argv, cwd=cwd, env=env, process_group=group, pass_fds=pass_fds,
                                     preexec_fn=partial(signal.pthread_sigmask, signal.SIG_SETMASK, previous))
            # The guard has no output of its own while waiting. Let readers
            # see EOF when the command exits, even if a descendant lives on.
            for fd in (0, 1, 2):
                if fd != lock.fileno():
                    os.closerange(fd, fd + 1)
            status = child.wait()
            while True:
                try:
                    os.wait()
                except ChildProcessError:
                    break
            code = status if status >= 0 else 128 - status
        except OSError as exc:
            print(exc, file=sys.stderr, flush=True)
        finally:
            os._exit(code)

    _, status = os.waitpid(guard, 0)
    code = os.waitstatus_to_exitcode(status)
    if check and code:
        raise subprocess.CalledProcessError(code, argv)
    return subprocess.CompletedProcess(argv, code)


def check_and_publish():
    from checks import run_all as runner

    release.selectable_versions(release.read(ROOT/'tech/kit.json'))
    build = ROOT/'build'
    with runner.checkout_lock(build, busy='A complete check is already running in this checkout') as lock:
        check_pinned_archive()
        run = partial(run_under_lock, lock)
        run([sys.executable, '-m', 'generators.klayout.pdk'], cwd=ROOT, check=True)
        # An interrupted runner must never publish an older failed run's results.
        with runner.open_directory(build/'checks', create=True) as directory:
            for name in ('results.json', 'status.md'):
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass
        result = run([sys.executable, 'checks/run_all.py'], cwd=ROOT, pass_lock=True)
        signum = result.returncode - 128
        if signum in signal.valid_signals():
            try:
                name = signal.Signals(signum).name
            except ValueError:
                name = f'SIGRTMIN+{signum - signal.SIGRTMIN}'
            print(f'Check runner stopped by {name}', file=sys.stderr)
            return result.returncode
        publish_status(result.returncode, require_staged=True, verify=partial(verify_publication, run=run))
        return result.returncode


def verify_publication(*, run=None):
    verify_status((ROOT/'docs/status.md').read_bytes(), (ROOT/STATUS_INPUTS).read_bytes(), run=run)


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


def is_filtered_report(table, archived, inputs, checks, render):
    """Recognize a live page produced by filtering the archived report."""
    live_lines = set(table.splitlines())
    retained_titles = {line.partition(b' | ')[0][2:] for line in archived.splitlines()
                       if line.startswith(b'| ') and line in live_lines}
    retained = {name: inputs[name] for name, title in checks.items() if title.encode() in retained_titles}
    candidate, pending = select_rows(archived, inputs, retained, checks, render)
    if not pending or candidate == table:
        return pending
    # The lock may have changed since the live page was generated.
    header = re.search(rb'(?m)^Tool lock SHA-256 \(\[env/tools\.lock\.json\]\(\.\./env/tools\.lock\.json\)\) '
                       rb'is `([0-9a-f]{64})`\.$', candidate)
    if header is None:
        return False
    start, end = header.span(1)
    return (re.fullmatch(rb'[0-9a-f]{64}', table[start:end]) is not None
            and table[:start] == candidate[:start] and table[end:] == candidate[end:])


def report_completed_switch(signum, frame):
    message = f'{signal.Signals(signum).name} received after the switch completed\n'.encode()
    try:
        # Use the inherited offset and leave other writers' flags alone.
        os.pwritev(2, [message], -1, os.RWF_NOWAIT)
        return
    except (AttributeError, NotImplementedError):
        pass
    except OSError as exc:
        if exc.errno not in (errno.EOPNOTSUPP, errno.ENOSYS):
            return

    # Reopening a pipe or a PTY slave gives this write its own status flags.
    # Other descriptors may have a shared file offset or open a new device
    # (e.g. a PTY master), so drop the diagnostic if NOWAIT is unavailable.
    try:
        # A signal handler can rebind fd 2 between classification and open.
        original = os.dup(2)
        try:
            stderr = f'/proc/self/fd/{original}'
            if (not stat.S_ISFIFO(os.fstat(original).st_mode)
                    and not re.fullmatch(r'/dev/pts/[0-9]+', os.readlink(stderr))):
                return
            fd = os.open(stderr, os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
        finally:
            os.close(original)
        try:
            os.write(fd, message)
        finally:
            os.close(fd)
    except OSError:
        pass  # A lost diagnostic cannot change a committed switch's outcome.


@contextmanager
def defer_interrupts(*, exiting):
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    handlers = {}

    def commit_switch():
        watched = STOP_SIGNALS - previous
        # This pending-signal check is the last rollback point. From here
        # staging cleanup can discard originals, so later signals only report.
        if signal.sigpending() & watched:
            raise InterruptedError('Kit version switch interrupted')
        for sig in watched:
            handlers[sig] = signal.signal(sig, report_completed_switch)

    try:
        yield previous, commit_switch
    finally:
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        finally:
            # The command keeps the reporting handlers through process exit.
            # In-process callers regain their handlers when the switch returns.
            if not exiting:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)


def replace_staged(source, target):
    try:
        source.replace(target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # Copy into the destination filesystem before replacing its live entry.
        with tempfile.TemporaryDirectory(dir=target.parent) as folder:
            pending = Path(folder)/'pending'
            copy_entry(source, pending)
            pending.replace(target)
        source.unlink()


@contextmanager
def release_update(archive, *, requested=None, verify=None, exiting=False):
    """Serialize publication and selection, and roll back partial updates."""
    marker = ROOT/'tech/kit.json'
    # Refuse an invalid request before creating the archive or its lock, then
    # use the current marker once any concurrent switch has finished.
    release.selectable_versions(release.read(marker), requested=requested)
    archive.mkdir(parents=True, exist_ok=True)
    with ExitStack() as after_unlock, ExitStack() as locked:
        lock = locked.enter_context((archive/'lock').open('a'))
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = release.read(marker)
        pair = release.selectable_versions(config, requested=requested)
        # Publication delivers pending signals under the lock. A committed
        # version switch reports them only after cleanup and lock release.
        signals = locked if requested is None else after_unlock
        previous, commit_switch = signals.enter_context(defer_interrupts(exiting=exiting))
        with tempfile.TemporaryDirectory(dir=archive) as staging:
            stage = Path(staging)
            originals = {}
            updated = set()

            def replace(path, contents):
                # None removes the directory entry while retaining its original for rollback.
                try:
                    identity = path.lstat()
                except FileNotFoundError:
                    identity = None
                if contents is not None:
                    regular = identity is not None and stat.S_ISREG(identity.st_mode)
                    if regular and path.read_bytes() == contents:
                        return
                    pending = stage / 'pending'
                    pending.write_bytes(contents)
                    if regular:
                        pending.chmod(identity.st_mode)
                    path.parent.mkdir(parents=True, exist_ok=True)
                if path not in originals:
                    original = None
                    if identity is not None:
                        original = stage / f'original-{len(originals)}'
                        try:
                            os.link(path, original, follow_symlinks=False)
                        except OSError as exc:
                            if exc.errno != errno.EXDEV:
                                raise
                            copy_entry(path, original)
                    originals[path] = original, identity
                if contents is None:
                    path.unlink()
                else:
                    replace_staged(pending, path)
                updated.add(path)

            try:
                yield replace, config, pair
                if verify is not None:
                    # Keep the originals through comparison. Turn termination
                    # into an exception so it takes the same rollback path.
                    def terminate(signum, frame):
                        raise SystemExit(128 + signum)

                    handler = signal.signal(signal.SIGTERM, terminate)
                    try:
                        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
                        verify()
                    finally:
                        signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
                        signal.signal(signal.SIGTERM, handler)
                if requested is not None:
                    commit_switch()
            except BaseException:
                for path, (original, identity) in reversed(originals.items()):
                    if original is None:
                        path.unlink(missing_ok=True)
                    # A refused replacement still has its original directory entry.
                    elif (path in updated or not os.path.lexists(path)
                          or not os.path.samestat(path.lstat(), identity)):
                        replace_staged(original, path)
                raise


def _set_version(tag, *, exiting=False):
    if not isinstance(tag, str):
        raise ValueError('Expected a kit version string')
    archive = ROOT / 'build/release-status'
    with release_update(archive, requested=tag, exiting=exiting) as (replace, config, pair):
        marker = ROOT / 'tech/kit.json'
        previous = release.checked_release(config['version'], 'kit version')
        config['version'] = tag
        new_marker = (json.dumps(config, indent=2, ensure_ascii=False) + '\n').encode()
        prior = archive / f'{previous}.md'
        target = archive / f'{tag}.md'
        status = ROOT/'docs/status.md'
        table = status.read_bytes() if status.is_file() else b''
        # An obsolete marker has no selectable check registry. Read the
        # incoming registry when recovering a checkout from that version.
        if previous not in pair:
            replace(marker, new_marker)
        from checks import run_all as runner

        publication = read_companion(ROOT/STATUS_INPUTS)
        inputs = matching_inputs(publication, table, runner.CHECKS)
        prior_table = prior.read_bytes() if previous in pair and prior.is_file() else None
        prior_inputs = (archived_inputs(prior, prior_table, runner.CHECKS, publication)
                        if prior_table is not None else None)
        archived_page = prior_table == table
        if archived_page:
            inputs = prior_inputs
        elif publication and publication['status_sha256'] != sha256(table).hexdigest():
            # A different report can carry local measurements or a prior selection.
            try:
                inputs = result_inputs(table, runner)
            except (ValueError, OSError):
                inputs = None
        # A filtered live page carries no evidence of its own.
        filtered_page = (inputs is None and prior_inputs is not None and not archived_page
                         and is_filtered_report(table, prior_table, prior_inputs, runner.CHECKS, runner.render))

        def save(path, report, evidence):
            replace(path, report)
            contents = publication_text(sha256(report).hexdigest(), evidence).encode() if evidence is not None else b''
            replace(path.with_suffix('.toml'), contents)

        if previous in pair:
            if previous != tag and table and not filtered_page:
                save(prior, table, inputs)
            replace(marker, new_marker)
        if previous != tag:
            # The runner filters its registrations when its module is loaded.
            reload(runner)
        if tag in ('4.5', '5.0', '5.5', '6.0') and (ROOT/'models/capabilities.json').is_file():
            from generators.klayout.pdk import selected_capabilities

            replace(ROOT/'models/capabilities.json', selected_capabilities(ROOT, selected=release.version(tag)))
        pages = generated_pages()
        for path, contents in pages.items():
            replace(path, contents)
        checks = runner.CHECKS
        target_inputs = prior_inputs if archived_page or filtered_page else None
        if previous != tag:
            target_inputs = None
            if target.is_file():
                table = target.read_bytes()
                target_inputs = inputs = archived_inputs(target, table, checks, publication)
            elif inputs is None or inputs.keys() != checks.keys():
                # A fresh checkout may already carry the target version's report.
                inputs = None if archived_page else matching_inputs(publication, table, checks)
        elif filtered_page:
            table, inputs = prior_table, prior_inputs
        current = input_digests(ROOT, checks)
        table, pending = select_rows(table, inputs or {}, bind_inputs(table, current), checks, runner.render)
        if pending:
            print(f'Checks without matching inputs for kit {tag} are marked not run. '
                  'Run `make check` to regenerate docs/status.md.')
        replace(status, table)
        if not pending or target_inputs is None:
            # Missing inputs can bind a pending row, but can never match a real digest.
            evidence = inputs
            if pending:
                evidence = bind_inputs(table, {name: current.get(name, 'unavailable') for name in checks})
            save(target, table, evidence)
        for path in archive.iterdir():
            if (path.suffix in ('.md', '.toml', '.kit-sha256') and path.stem not in pair
                    and release.version(path.stem) is not None and (path.is_symlink() or path.is_file())):
                replace(path, None)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('version', nargs='?', metavar='MAJOR.MINOR')
    action.add_argument('--publish-status', action='store_true',
                        help='record the inputs for the report produced by make check')
    action.add_argument('--check-and-publish', action='store_true',
                        help='run all checks, publish their results and verify the version switch')
    action.add_argument('--verify-status', action='store_true',
                        help='verify the published page and companion in a fresh build')
    parser.add_argument('--runner-exit', type=int, choices=(0, 1),
                        help='exit status captured from checks/run_all.py for publication')
    args = parser.parse_args()
    if args.runner_exit is not None and not args.publish_status:
        parser.error('--runner-exit requires --publish-status')
    if args.check_and_publish or args.verify_status:
        # Keep the same cache when subprocesses enter disposable checkouts.
        os.environ['TOOLS_CACHE'] = str(Path(os.environ.get('TOOLS_CACHE', ROOT/'build/cache')).resolve())
    try:
        if args.version is not None:
            _set_version(args.version, exiting=True)
            sys.exit(0)
        if args.check_and_publish:
            raise SystemExit(check_and_publish())
        if args.verify_status:
            verify_publication()
        else:
            publish_status(args.runner_exit)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
