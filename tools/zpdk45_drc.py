# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the generated predictive zpdk45 DRC deck with the pinned application.

Exit codes: 0 clean (possibly density warnings), 1 violations, 2 input/tool error.
Each invocation generates its deck in a private temporary directory.
Batch mode takes an array of {id, layout, report} objects, with paths relative
to the working directory. The summary records each entry as clean, violation
or error, in manifest order.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from collections import Counter
from fractions import Fraction
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
from generators.klayout import generate
from generators.klayout.manifest import check_version, validate_manifest, executable


class CLIError(Exception):
    """A public diagnostic containing no user-provided paths or tool output."""


def add_timeout_argument(parser, unit='tool invocation'):
    def positive_seconds(value):
        try:
            seconds = float(value)
        except ValueError:
            seconds = 0
        if not math.isfinite(seconds) or seconds <= 0:
            raise argparse.ArgumentTypeError('expected positive, finite seconds')
        return seconds

    parser.add_argument('--timeout', type=positive_seconds, metavar='SECONDS',
                        help=f'Stop each {unit} after this many seconds (default: no time limit)')


def _stop_children():
    # Linux re-parents orphaned descendants to the supervisor, including
    # descendants that started a new session. Repeat as each parent exits.
    children = Path(f'/proc/self/task/{os.getpid()}/children')
    while True:
        pids = children.read_text().split()
        for pid in pids:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            os.waitpid(-1, 0 if pids else os.WNOHANG)
        except ChildProcessError:
            return


def _supervise(command, result_fd):
    """Run in an isolated subprocess so adoption never affects the caller."""
    import ctypes

    def stop(*_):
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, stop)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # Linux PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), 'Cannot adopt tool descendants')
        status = subprocess.Popen(command).wait()
        try:
            while True:
                os.wait()
        except ChildProcessError:
            pass
    except OSError as error:
        if error.errno is None:
            raise
        os.write(result_fd, f'errno {error.errno}'.encode('ascii'))
        return
    finally:
        _stop_children()
    os.write(result_fd, f'status {status}'.encode('ascii'))


def run_tool(command, *, timeout=None, **options):
    """Run a tool and, when requested, stop and reap its tree at the deadline."""
    if timeout is None:
        return subprocess.run(command, timeout=None, **options)
    check = options.pop('check', False)
    input_data = options.pop('input', None)
    if options.pop('capture_output', False):
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if input_data is not None:
        options['stdin'] = subprocess.PIPE
    # Relay the native exit status or launch error separately from tool output.
    with tempfile.TemporaryFile() as native_result:
        fd = native_result.fileno()
        supervisor = [sys.executable, '-IB', '-c',
                      'import runpy, sys; supervise = runpy.run_path(sys.argv[1])["_supervise"]; '
                      'supervise(sys.argv[3:], int(sys.argv[2]))',
                      str(Path(__file__).resolve()), str(fd), *command]
        options['start_new_session'] = True
        with subprocess.Popen(supervisor, pass_fds=(fd,), **options) as process:
            deadline = time.monotonic() + timeout
            pending_input = input_data
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    try:
                        # Keep long requests within the kernel poll range.
                        stdout, stderr = process.communicate(pending_input, timeout=min(remaining, 86400))
                        break
                    except subprocess.TimeoutExpired as error:
                        if time.monotonic() < deadline:
                            pending_input = None
                            continue
                        process.terminate()
                        try:
                            error.output, error.stderr = process.communicate()
                        except UnicodeDecodeError:
                            pass  # Retain the original bytes and timeout diagnostic.
                        raise subprocess.TimeoutExpired(command, timeout, error.output, error.stderr) from None
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait()
            status = process.returncode
        native_result.seek(0)
        if record := native_result.read():
            kind, value = record.split()
            status = int(value)
            if kind == b'errno':
                raise OSError(status, os.strerror(status))
    result = subprocess.CompletedProcess(command, status, stdout, stderr)
    if check:
        result.check_returncode()
    return result


def deck(cache, tech=ROOT / 'tech'):
    """Reuse only byte-for-byte audited generator outputs for the current tech."""
    cache = Path(cache)
    doc = generate.load_tech(tech)
    expected = generate.render(doc)
    target = cache / 'libs.tech/klayout'
    try:
        outputs = {name: (target / name).read_text() for name in expected}
        generate.audit(outputs, doc)
    except (OSError, ValueError):
        # Rebuild from the same technology snapshot used for report validation.
        target = generate.generate(cache, doc=doc)
    return target / 'drc/zpdk45.drc', doc


def report_counts(path, doc):
    """Parse marker counts from a structurally valid native report."""
    root = ET.parse(path).getroot()
    item_lists = root.findall('items')
    if (root.tag != 'report-database' or root.find('categories') is None
            or len(item_lists) != 1 or root.find('item') is not None):
        raise CLIError('Invalid DRC report structure')
    items = item_lists[0]
    rules = {r['id']: r for r in generate.output_rules(doc)}
    categories = set()
    if any(node.tag != 'category' for node in root.find('categories')):
        raise CLIError('Invalid DRC report categories')
    if any(node.tag != 'item' for node in items):
        raise CLIError('Invalid DRC report items')
    for category in root.findall('./categories/category'):
        name = category.findtext('name')
        if name not in rules or name in categories:
            raise CLIError('Invalid DRC report category')
        categories.add(name)
    counts = Counter()
    for item in items:
        # KLayout serializes category references as quoted category paths.
        if len(item.findall('category')) != 1:
            raise CLIError('Invalid DRC report item')
        name = item.findtext('category', '')
        if len(name) >= 2 and name[0] == name[-1] == "'":
            name = name[1:-1]
        if name not in categories:
            raise CLIError('Invalid DRC report category reference')
        counts[name] += 1
    warnings = {identifier for identifier, rule in rules.items()
                if generate.rule_severity(rule) == 'warning'}
    return counts, warnings


def report_complete(path, generated, doc):
    """Require a category for every output in the audited, executed deck.

    Zero-marker categories count: an empty item list alone cannot establish
    completeness. Keep this separate from report_counts for existing callers.
    """
    outputs = re.findall(r'\.output\(\s*"([^"]+)"', Path(generated).read_text())
    expected = set(outputs)
    rules = {r['id'] for r in generate.output_rules(doc)}
    if not expected or len(outputs) != len(expected) or expected != rules:
        raise CLIError('Invalid DRC deck output categories')
    categories = {node.findtext('name') for node in ET.parse(path).findall('./categories/category')}
    missing = expected - categories
    if missing:
        raise CLIError('Incomplete DRC report; missing categories: ' + ', '.join(sorted(missing)))


def path_violations(source, doc, *, top=None, stream_rule=None):
    """Audit the stored widths while the layout still contains PATH shapes."""
    if doc.get('kit_version', generate.KIT_RELEASE) < (6, 0):
        return []
    try:
        import klayout.db as db
    except ImportError:
        raise CLIError('The pinned KLayout Python module is required') from None
    layout = db.Layout()
    try:
        layout.read(str(source))
    except RuntimeError:
        prefix = f'{stream_rule}: ' if stream_rule else ''
        raise CLIError(prefix + 'unverifiable input stream') from None
    cells = layout.each_cell()
    if top is not None:
        cell = layout.cell(top)
        if cell is None:
            raise CLIError('Unknown top cell')
        cells = (layout.cell(index) for index in (cell.cell_index(), *cell.called_cells()))

    rules = generate.output_rules(doc)
    grid = next(rule for rule in rules if rule['id'] == 'GRID.1')

    def nm(rule):
        return Fraction(str(rule['value'])) / {'nm': 1, 'pm': 1000}[rule['unit']]

    grid_nm = nm(grid)
    dbu_nm = Fraction(str(layout.dbu)) * 1000
    widths = {}
    for rule in rules:
        if rule['kind'] == 'width':
            for name in rule['layers']:
                widths.setdefault(name, []).append((rule['id'], nm(rule)))
    grid_layers = set(grid['layers'])
    subjects = {}
    for layer in doc['layers.json']['layers']:
        name = layer['name']
        if name not in grid_layers and name not in widths:
            continue
        for purpose in ('drawing', 'fill'):
            if purpose in layer['purposes']:
                index = layout.find_layer(layer['gds_layer'], layer['purposes'][purpose])
                if index is not None:
                    subjects[index] = (name in grid_layers, widths.get(name, ()))

    findings = []
    for cell in cells:
        for index, (check_grid, limits) in subjects.items():
            for shape in cell.shapes(index).each(db.Shapes.SPaths):
                path = shape.path
                width_nm = path.width * dbu_nm
                violations = [rule for rule, minimum in limits if width_nm < minimum]
                if check_grid and (path.width % 2 or width_nm % grid_nm):
                    violations.append(grid['id'])
                if violations:
                    findings.append((cell.name, path.to_dtype(layout.dbu), path.width, violations))
    return findings


def drc_results(report, generated, doc, findings):
    counts, warnings = report_counts(report, doc)
    report_complete(report, generated, doc)
    if findings:
        import klayout.rdb as rdb

        database = rdb.ReportDatabase()
        try:
            database.load(str(report))
            categories = {category.name(): category.rdb_id() for category in database.each_category()}
            for name, path, width, rules in findings:
                cell = database.cell_by_qname(name) or database.create_cell(name)
                for rule in rules:
                    item = database.create_item(cell.rdb_id(), categories[rule])
                    item.add_value(path)
                    item.add_value(f'Stored PATH width: {width} DBU')
                    counts[rule] += 1
            def save(staged):
                database.save(staged.name)
                os.chmod(staged.name, stat.S_IMODE(report.stat().st_mode))

            publish_batch_file(report, save)
        except RuntimeError:
            raise CLIError('Could not record PATH width violations') from None
    return counts, warnings


def invoke(command, timeout=None, *, stream_rule=None):
    try:
        result = run_tool(command, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
    except (OSError, subprocess.SubprocessError):
        raise CLIError('KLayout application could not run') from None
    if result.returncode:
        if 'ZPDK45_UNREADABLE_STREAM' in result.stderr.splitlines():
            prefix = f'{stream_rule}: ' if stream_rule else ''
            raise CLIError(prefix + 'unverifiable input stream') from None
        if 'ZPDK45_FILL_TOUCH' in result.stderr.splitlines():
            raise CLIError('Fill touches drawn metal')
        raise CLIError('KLayout application failed') from subprocess.CalledProcessError(
            result.returncode, command, stderr=result.stderr)
    return result


def invoke_deck(app, generated, arguments, timeout, *, stream_rule=None):
    return invoke([str(app), '-b', '-r', str(generated), *arguments], timeout, stream_rule=stream_rule)


def check_application(app, pin, timeout):
    version = invoke([str(app), '-b', '-v'], timeout)
    match = re.fullmatch(r'KLayout\s+(\d+\.\d+\.\d+)\s*', version.stdout)
    if not match:
        raise CLIError('Unrecognized KLayout application version')
    try:
        check_version(match[1], pin['version'])
    except ValueError:
        raise CLIError(f"KLayout version mismatch: expected {pin['version']}, got {match[1]}") from None


def run(layout, report, application, top=None, *, timeout=None):
    layout, report = Path(layout).resolve(), Path(report).resolve()
    if not layout.is_file():
        raise CLIError('Layout is missing or is not a file')
    try:
        same_file = layout == report or report.samefile(layout)
    except (FileNotFoundError, NotADirectoryError):
        same_file = False
    except OSError:
        raise CLIError('Report is not writable') from None
    if same_file:
        raise CLIError('Report must differ from layout')
    if not application or application == 'wheel':
        raise CLIError('Set TOOLS_PREFIX or specify --klayout')
    # A bare binary name must not trigger an implicit PATH search.
    app = Path(application).expanduser()
    if not app.is_file():
        raise CLIError('KLayout application is missing')
    app = str(app.resolve())
    data = validate_manifest()
    pin = data['tools']['klayout']['application']
    if pin is None:
        raise CLIError('No pinned KLayout application is available')
    check_application(app, pin, timeout)
    with tempfile.TemporaryDirectory(prefix='zpdk45-drc-') as directory:
        generated, doc = deck(Path(directory))
        policy = generate.oxide_policy(doc)
        stream_rule = next((r['id'] for r in policy['rules'] if r['kind'] == 'supported_drawing'),
                           None) if policy else None
        selected_args = []
        if top is not None:
            if not top:
                raise CLIError('Top cell must be nonempty')
            directory = Path(directory)
            selector = directory / 'select.rb'
            selected = directory / 'selected.gds'
            selector.write_text('''layout = RBA::Layout.new
begin
  layout.read($input)
rescue RuntimeError
  $stderr.puts "ZPDK45_UNREADABLE_STREAM"
  raise
end
cell = layout.cell($top)
raise "Unknown top cell" unless cell
options = RBA::SaveLayoutOptions.new
options.gds2_write_timestamps = false
options.select_cell(cell.cell_index)
layout.write($selected, options)
''')
            invoke([app, '-b', '-r', str(selector), '-rd', f'input={layout}',
                    '-rd', f'top={top}', '-rd', f'selected={selected}'], timeout, stream_rule=stream_rule)
            if not selected.is_file():
                raise CLIError('Top cell selection failed')
            # Limit the native checks to this cell. Keep the original GDS for
            # the drawing-form check, which needs the unrevised STRANS and AREF.
            selected_args = ['-rd', f'selected_layout={selected}']
        findings = path_violations(layout, doc, top=top, stream_rule=stream_rule)
        try:
            # Opening verifies writability; unlinking prevents accepting stale evidence.
            with report.open('w'):
                pass
            report.unlink()
        except OSError:
            raise CLIError('Report is not writable') from None
        invoke_deck(app, generated, ['-rd', f'input={layout}', '-rd', f'report={report}', *selected_args],
                    timeout, stream_rule=stream_rule)
        if not report.is_file():
            raise CLIError('KLayout did not write a report')
        counts, warnings = drc_results(report, generated, doc, findings)
    for identifier, count in sorted(counts.items()):
        print(f'{identifier}: {count}' + (' (warning)' if identifier in warnings else ''))
    errors = sum(count for identifier, count in counts.items() if identifier not in warnings)
    print(f'DRC: {errors} violations, {sum(counts[i] for i in warnings)} warnings')
    return 1 if errors else 0


def batch_path(value, *, input_file):
    """Validate path components before resolving aliases."""
    path = Path(value).absolute()
    for parent in reversed(path.parents):
        try:
            mode = parent.lstat().st_mode
        except FileNotFoundError:
            if input_file:
                raise
            break
        if not stat.S_ISDIR(mode):
            raise CLIError('Batch paths must use real directories')
    try:
        info = path.lstat()
    except FileNotFoundError:
        if input_file:
            raise
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise CLIError('Batch inputs and existing outputs must be regular files')
    aliases = {path.resolve()}
    if info is not None:
        aliases.add((info.st_dev, info.st_ino))
    return path, aliases


def batch_manifest(manifest, summary, *, lvs):
    """Load an ordered array of jobs, refusing ambiguous or aliased outputs."""
    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise CLIError('Duplicate batch manifest key')
        return result

    manifest, inputs = batch_path(manifest, input_file=True)
    summary, outputs = batch_path(summary, input_file=False)
    if not summary.parent.is_dir():
        raise CLIError('Summary directory is missing')
    entries = json.loads(manifest.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
    if not isinstance(entries, list) or not entries:
        raise CLIError('Batch manifest must be a nonempty array')
    sources = ('layout', 'netlist') if lvs else ('layout',)
    fields = {'id', 'report', *sources}
    if lvs:
        fields.add('cell')
    identities = set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != fields
                or any(not isinstance(value, str) or not value.strip() or '\0' in value
                       for value in entry.values())):
            raise CLIError('Invalid batch entry')
        if entry['id'] in identities:
            raise CLIError('Duplicate batch identity')
        identities.add(entry['id'])
        for field in sources:
            entry[field], aliases = batch_path(entry[field], input_file=True)
            inputs.update(aliases)
        report, aliases = batch_path(entry['report'], input_file=False)
        if outputs & aliases:
            raise CLIError('Duplicate batch output')
        outputs.update(aliases)
        entry['destination'] = report
        # Reject unpaired Unicode surrogates before sending paths to Ruby.
        for value in entry.values():
            str(value).encode('utf-8')
    if outputs & inputs:
        raise CLIError('Batch outputs must differ from all inputs')
    return entries, summary


def publish_batch_file(destination, write):
    """Stage in the destination directory so replacement is atomic."""
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as staged:
        candidate = Path(staged.name)
        try:
            write(staged)
            staged.close()
            os.replace(candidate, destination)
        finally:
            candidate.unlink(missing_ok=True)


# Compile the audited deck once. DRC uses the same engine lifecycle as the
# pinned application's .drc interpreter. The LVS deck owns its native cleanup.
# Paths and captured output travel as hex fields separated by tabs.
BATCH_DRIVER = r'''
class BatchDrcEngine < DRC::DRCEngine
  def source(*args)
    selected = super
    @batch_layout = selected.layout unless args.empty?
    selected
  end

  def report(*args)
    channel = super
    @batch_report = channel.rdb
    channel
  end

  def close
    @batch_report&._destroy
  ensure
    @batch_layout&._destroy
  end
end

def run_drc(deck)
  engine = BatchDrcEngine.new
  engine._generator = "drc: script='#{$deck}'"
  engine._start("DRC: #{$deck}")
  begin
    engine.instance_exec(&deck)
  ensure
    begin
      engine._finish
    ensure
      engine.close
    end
  end
end

def capture_job(deck, receipt)
  stdout, stderr = $stdout, $stderr
  failed = false
  messages = File.open("#{receipt}.stdout", "w+b") do |output|
    File.open("#{receipt}.stderr", "w+b") do |diagnostics|
      begin
        $stdout, $stderr = output, diagnostics
        if $reference_native
          Object.new.instance_exec(&deck)
        else
          run_drc(deck)
        end
      rescue StandardError
        failed = true
      ensure
        $stdout, $stderr = stdout, stderr
      end
      [output, diagnostics].map do |io|
        io.rewind
        io.read.unpack1("H*")
      end
    end
  end
  candidate = "#{receipt}.tmp"
  File.binwrite(candidate, [failed ? "1" : "0", *messages].join("\t"))
  File.rename(candidate, receipt)
end

raise "KLayout version mismatch" unless RBA::Application.instance.version.strip == "KLayout #{$version}"
deck = eval("-> do\n" + File.read($deck) + "\nend", TOPLEVEL_BINDING, $deck, 0)
File.foreach($jobs, chomp: true) do |line|
  $input, $report, receipt, reference = line.split("\t", -1).map do |field|
    [field].pack("H*").force_encoding("UTF-8")
  end
  $reference_native = reference.empty? ? nil : reference
  $selected_layout = $mixed = $routed_input = nil
  capture_job(deck, receipt)
ensure
  $input = $report = $reference_native = nil
end
'''


def run_batch(entries, summary, application, setup, *, timeout=None):
    """Prepare entries, run KLayout once, then validate and publish each result."""
    results = [dict(id=entry['id'], status='error', returncode=2, report=entry['report'], error=None)
               for entry in entries]
    native_failed = False
    with tempfile.TemporaryDirectory(prefix='zpdk45-batch-') as name:
        work = Path(name)
        try:
            if not application or application == 'wheel':
                raise CLIError('Set TOOLS_PREFIX or specify --klayout')
            app = Path(application).expanduser().resolve()
            if not app.is_file():
                raise CLIError('KLayout application is missing')
            tools = validate_manifest()['tools']
            pin = tools['klayout']['application']
            if pin is None:
                raise CLIError('No pinned KLayout application is available')
            check_application(app, pin, timeout)
            generated, prepare, verify = setup(work, tools)
        except CLIError as error:
            for record in results:
                record['error'] = str(error)
        except (OSError, ValueError, KeyError, TypeError, ImportError):
            for record in results:
                record['error'] = 'Invalid batch technology or tool configuration'
        else:
            jobs = []
            ready = []
            for index, (entry, record) in enumerate(zip(entries, results, strict=True)):
                try:
                    case = work / str(index)
                    (case / 'report').mkdir(parents=True)
                    report, receipt = case / 'report' / entry['destination'].name, work / f'{index}.receipt'
                    reference = prepare(entry, case) if prepare is not None else ''
                    job = (entry['layout'], report, receipt, reference)
                except CLIError as error:
                    record['error'] = str(error)
                except (OSError, ValueError, KeyError, TypeError):
                    record['error'] = 'Could not prepare batch entry'
                else:
                    try:
                        entry['destination'].unlink(missing_ok=True)
                    except OSError:
                        record['error'] = 'Could not remove prior batch report'
                        continue
                    jobs.append('\t'.join(str(field).encode('utf-8').hex() for field in job))
                    ready.append((entry, record, report, receipt))
            if jobs:
                driver, manifest = work / 'batch.rb', work / 'jobs.tsv'
                try:
                    driver.write_text(BATCH_DRIVER)
                    manifest.write_text('\n'.join(jobs) + '\n', encoding='ascii')
                    invoke_deck(app, driver, ['-rd', f'deck={generated}', '-rd', f'jobs={manifest}',
                                              '-rd', f'version={pin["version"]}'], timeout)
                except CLIError as error:
                    native_failed = True
                    native_error = str(error)
                except (OSError, ValueError):
                    native_failed = True
                    native_error = 'Could not stage or read KLayout batch'
                for entry, record, report, receipt in ready:
                    try:
                        if native_failed and not receipt.is_file():
                            raise CLIError(native_error)
                        failed, output, diagnostics = receipt.read_text(encoding='ascii').split('\t')
                        if failed not in ('0', '1'):
                            raise CLIError('Invalid batch receipt')
                        stdout, stderr = (bytes.fromhex(field).decode('utf-8', errors='replace')
                                          for field in (output, diagnostics))
                        code, status = verify(report, failed == '1', stdout, stderr)
                        with report.open('rb') as source:
                            publish_batch_file(entry['destination'], lambda target: shutil.copyfileobj(source, target))
                    except CLIError as error:
                        record['error'] = str(error)
                    except (OSError, ValueError, TypeError, ET.ParseError):
                        record['error'] = 'Invalid batch report or unwritable output'
                    else:
                        record.update(returncode=code, status=status)
    publish_batch_file(summary, lambda target: target.write((json.dumps(results, indent=2) + '\n').encode('utf-8')))
    return 2 if native_failed else max(record['returncode'] for record in results)


def drc_batch_setup(work, _tools):
    generated, doc = deck(work)
    policy = generate.oxide_policy(doc)
    stream_rule = next((r['id'] for r in policy['rules'] if r['kind'] == 'supported_drawing'), None) if policy else None

    findings = {}

    def prepare(entry, case):
        findings[case] = path_violations(entry['layout'], doc, stream_rule=stream_rule)
        return ''

    def verify(report, failed, _stdout, stderr):
        if failed:
            if 'ZPDK45_UNREADABLE_STREAM' in stderr.splitlines():
                prefix = f'{stream_rule}: ' if stream_rule else ''
                raise CLIError(prefix + 'unverifiable input stream')
            if 'ZPDK45_FILL_TOUCH' in stderr.splitlines():
                raise CLIError('Fill touches drawn metal')
            raise CLIError('KLayout application failed')
        counts, warnings = drc_results(report, generated, doc, findings.pop(report.parent.parent))
        code = int(any(count for rule, count in counts.items() if rule not in warnings))
        return code, 'violation' if code else 'clean'

    return generated, prepare, verify


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default diagnostic echoes arbitrary user input.
        raise CLIError('Invalid command arguments; use --help')


def main(argv=None):
    parser = Parser(description=__doc__, prog='zpdk45_drc.py')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--layout')
    mode.add_argument('--batch', metavar='MANIFEST', help='Run a JSON manifest of layouts (requires --summary)')
    parser.add_argument('--top')
    parser.add_argument('--report')
    parser.add_argument('--summary', metavar='OUT', help='Write ordered batch outcomes to this JSON file')
    parser.add_argument('--klayout', default=executable('klayout'))
    add_timeout_argument(parser)
    try:
        args = parser.parse_args(argv)
        if args.batch is not None:
            if args.summary is None or args.report is not None or args.top is not None:
                parser.error('Invalid batch arguments')
            entries, summary = batch_manifest(args.batch, args.summary, lvs=False)
            return run_batch(entries, summary, args.klayout, drc_batch_setup, timeout=args.timeout)
        if args.report is None or args.summary is not None:
            parser.error('Invalid single-layout arguments')
        return run(args.layout, args.report, args.klayout, args.top, timeout=args.timeout)
    except CLIError as error:
        print(f'Error: {error}', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError):
        print('Error: invalid technology, manifest or report', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
