# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Portable imported product names and privacy, with deliberate bad-text controls."""
from pathlib import Path
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import unittest

from tests.run_tests import EXTRA_JOBS, EXTRA_TESTS
from tests.test_python_requirement import entry_point_candidates

ROOT=Path(__file__).resolve().parents[1]
PRODUCT_FOLDERS = ('tech', 'devices', 'sources', 'models', 'checks', 'generators',
                   'tools', 'tests', 'examples', 'liberty')
PATTERNS = (re.compile(r'/(?:home|Users|tmp|var/tmp)/'),
            re.compile(r'https://github\.com/[^\s]+/issues/'),
            re.compile(r'\bIssue\s*#?\d+|\bADR-\d{4}\b', re.I))
PRODUCT_LABELS = re.compile(
    r'docs/decisions\.md\s+(?:[A-Z]\d+\b|docs/decisions\.md)'
    r'|\(C[45]\)|\bOD-LVS-\S+|\bMOD-[A-Z][A-Z-]*|\bitem\s+(?:2|10)\b'
    # Exclude JSON Unicode escapes and SPICE parameter assignments (u0=...).
    r'|(?<!\\)\bU\d+(?!\d)(?=\b|_)(?!\s*=)|\bADR\b|\bdecision\s+\d+\b', re.I)
HISTORY_LABELS = re.compile(
    r'\bissue(?:\s+view)?\s+#?\d+\b|\bdecision\s+\d+\b|recorded decision(?:/\d+)+',
    re.I)
ANALOG_VOCABULARY = re.compile(r'\b(?:reference|historical)\b', re.I)
SHELL_WORD = re.compile(r'''(?:[^\s'"`\\;&|<>()]+|'[^']*'|"(?:[^"\\]|\\.)*"|\\.)+''')
SHELL_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\+?=')
ASSEMBLER = re.compile(r'(?:.*/)?zpdk45_top\.py')
PYTHON_COMMAND = re.compile(r'(?:.*/)?python(?:3(?:\.\d+)?)?')
# These frozen inputs and selected checkpoints retain historical labels to
# preserve file-content pins. Their meanings are explained in the fit README.
FROZEN_LABEL_EXCEPTIONS = {
    'models/targets/nmos.json': 'd48e664553431f7ff5b414bf10723d8a67c6c6323e55d092a206f2e9974fe94f',
    'models/targets/pmos.json': '3743100a3f7c49c864eb8429163a5c486ed9326aefd66bd9d7849f4a9a9bf951',
    # The default-derived starts also retain their original serialized bytes.
    'models/fit/log/shipped/starts.json': '4f128089d375098fb9209b277feb6ed494deb0db1fa58541749c5d9b5ebcf5df',
    'models/fit/log/shipped/n-S2.json': 'ba287afabf415ed169162c3116118d6b9f530d43da072d9efe877a5797f9f16f',
    'models/fit/log/shipped/p-S2.json': '5c431f94b1889c805e1e8e979d70b0868da90efd0c80db677d347dcce55b71c8',
}
REVISION = re.compile(r'(?<![A-Za-z0-9])[0-9a-f]{7,40}(?![A-Za-z0-9])', re.I)
# File content digests are legitimate provenance; revision identifiers are not.
CONTENT_HASH = re.compile(
    r'"(?:[A-Za-z0-9]+_)*sha(?:1|256)"\s*:\s*"[0-9a-f]{40,64}"'
    r'|\bfile (?:sha-?1|sha-?256)\s*[:=]\s*`?[0-9a-f]{40,64}`?', re.I)


def violations(text):
    return [match.group() for pattern in PATTERNS for match in pattern.finditer(text)]


def without_assembler_option(line):
    if '--reference ' not in line:
        return line
    words = list(SHELL_WORD.finditer(line))
    end = 0
    for command, word in enumerate(words):
        if line[end:word.start()].strip():
            return line
        if not SHELL_ASSIGNMENT.match(word.group()):
            break
        end = word.end()
    else:
        return line

    script = command
    if PYTHON_COMMAND.fullmatch(word.group().strip('\'"')):
        script += 1
        if script == len(words) or line[word.end():words[script].start()].strip():
            return line
    if not ASSEMBLER.fullmatch(words[script].group().strip('\'"')):
        return line

    # Stop at shell syntax between words, a comment, or the end of options.
    parts = []
    start = 0
    for previous, option, argument in zip(words[script:], words[script + 1:], words[script + 2:]):
        word = option.group()
        if line[previous.end():option.start()].strip() or word.startswith('#') or word == '--':
            break
        gap = line[option.end():argument.start()]
        filename = argument.group().strip('\'"')
        if (word == '--reference' and gap and not gap.strip(' ')
                and filename and not filename.startswith(('-', '#'))):
            parts.append(line[start:option.start()])
            start = option.end()
    return ''.join(parts) + line[start:]


def analog_vocabulary(text):
    # Join shell continuations between words without creating a separator.
    text = re.sub(r'(?<=[ \t])\\\n|\\\n(?=[ \t])', '', text)
    text = re.sub(r'`([^`\n]+)`', lambda match: f'`{without_assembler_option(match[1])}`', text)
    return ANALOG_VOCABULARY.search('\n'.join(map(without_assembler_option, text.splitlines())))


def history_violations(text):
    text = CONTENT_HASH.sub('[file content digest]', text)
    # Long fractional measurements are numbers, even when stored as strings.
    text = re.sub(r'(?<![A-Za-z0-9])[+-]?\d+\.\d+(?:[eE][+-]?\d+)?(?![A-Za-z0-9])',
                  '[decimal measurement]', text)
    return [match.group() for pattern in (HISTORY_LABELS, REVISION)
            for match in pattern.finditer(text)]


def generated_symbols():
    from generators.symbols import generate as symbols
    for sections in symbols.discover().values():
        for section, info in sections.items():
            yield symbols.selector(sections, section, family=info['family'])
    for contract in symbols.all_contracts().values():
        if contract['name'] in ('nfet_core', 'pfet_core', 'res_poly', 'cap_mom', 'dio_np', 'dio_pn'):
            yield (symbols.symbol(contract) if 'spice_model' in contract else
                   symbols.passive_symbol(contract, symbols.discover()))


def text_files(folder):
    """Scan UTF-8 text regardless of its filename or extension."""
    for path in folder.rglob('*'):
        if path.is_file():
            try:
                text = path.read_text(encoding='utf-8')
            except UnicodeDecodeError:
                continue
            yield path, text


def product_files(root=ROOT):
    paths = {root/'NOTICE', root/'docs/decisions.md', root/'docs/limits.md'}
    paths.update(path for folder in PRODUCT_FOLDERS for path in (root/folder).rglob('*')
                 if path.is_file() and path.suffix in ('.py', '.json', '.md', '.lib'))
    folders = (Path('docs'), Path('env'), EXTRA_TESTS.relative_to(ROOT).with_name('release'))
    paths.update(path for folder in folders for path in (root/folder).rglob('*.py'))
    paths.update(path for path, _ in text_files(root/EXTRA_JOBS.relative_to(ROOT)))
    return paths


def tracked_python(root=ROOT):
    try:
        result = subprocess.run(['git', 'ls-files', '-z', '--', '*.py'], cwd=root,
                                capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        # Source snapshots may lack Git metadata. Include all source candidates
        # there, pruning ignored outputs and tool/session directories.
        ignored = {'build', 'logs', 'reviews', '__pycache__'}
        paths = set()
        for directory, folders, files in os.walk(root):
            if Path(directory) == root:
                folders[:] = [name for name in folders if not name.startswith('.')]
            folders[:] = [folder for folder in folders if folder not in ignored]
            paths.update(Path(directory)/name for name in files if name.endswith('.py'))
        return paths
    paths = {Path(os.fsdecode(name)) for name in result.stdout.split(b'\0') if name}
    return {root/path for path in paths if len(path.parts) == 1 or not path.parts[0].startswith('.')}


def uncovered_python(tracked):
    return {path for path in tracked - product_files() - entry_point_candidates()
            if not path.is_relative_to(EXTRA_TESTS)}


class ImportHygieneTests(unittest.TestCase):
    def test_examples_and_limits_use_project_values(self):
        # Keep the generated limits' existing inline LVS option names.
        for path in (ROOT/'models/fit/limits.py', ROOT/'docs/limits.md'):
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertIsNone(analog_vocabulary(path.read_text().replace('`--reference`', '')))
        examples = dict(text_files(ROOT/'examples'))
        self.assertIn(ROOT/'examples/first_exercise.py', examples)
        expected = ROOT/'checks/examples/expected.json'
        examples[expected] = expected.read_text()
        for path, text in examples.items():
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertIsNone(analog_vocabulary(text))
        from models.fit.limits import render
        self.assertIsNone(analog_vocabulary(render().replace('`--reference`', '')))
        for bad in ('Reference', 'reference acceptance', 'retained from the reference', 'historical'):
            self.assertIsNotNone(analog_vocabulary(bad))
        self.assertIsNone(analog_vocabulary('Project values; typical corner and 27 °C.'))

    def test_assembler_defines_reference_option(self):
        tool = ROOT/'tools/zpdk45_top.py'
        result = subprocess.run([sys.executable, str(tool), '--help'], check=True,
                                capture_output=True, text=True)
        self.assertRegex(result.stdout, r'(?m)^  --reference [A-Z_]+\b')

    def test_assembler_option_is_allowed_in_commands(self):
        for text in ('python tools/zpdk45_top.py chip.json --reference other.cdl --out chip',
                     'MODE=check LABEL="my die" "$TOOLS_PREFIX/bin/python3.12" '
                     'tools/zpdk45_top.py chip.json --reference other.cdl',
                     'MODE=check tools/zpdk45_top.py chip.json --reference other.cdl',
                     'Run `"my checkout/tools/zpdk45_top.py" chip.json --out chip '
                     '--reference "my die.cdl"`.'):
            with self.subTest(text=text):
                self.assertIsNone(analog_vocabulary(text))

    def test_converter_readme_rejects_reference_outside_assembler_option(self):
        readme = (ROOT/'examples/mixed/converter/README.md').read_text()
        self.assertIsNone(analog_vocabulary(readme))
        for bad in ('Keep a reference for comparison.',
                    'python tools/zpdk45_lvs.py --reference schematic.cdl',
                    'Run `python tools/zpdk45_lvs.py --reference schematic.cdl`.',
                    'Use `--reference` to compare the circuits.',
                    'python tools/zpdk45_top.py chip.json --reference',
                    'python tools/zpdk45_top.py chip.json --reference --out chip',
                    'python tools/zpdk45_top.py chip.json --reference=schematic.cdl',
                    'python tools/zpdk45_top.py chip.json --reference\\\n./schematic.cdl',
                    'python tools/zpdk45_top.py chip.json # --reference schematic.cdl',
                    'echo python tools/zpdk45_top.py --reference schematic.cdl',
                    'tool=tools/zpdk45_top.py echo --reference schematic.cdl',
                    'python tools/zpdk45_top.py chip.json; echo --reference schematic.cdl',
                    'python tools/zpdk45_top.py chip.json "--reference schematic.cdl"'):
            with self.subTest(text=bad):
                match = analog_vocabulary(f'{readme}\n{bad}\n')
                self.assertIsNotNone(match)
                self.assertEqual(match.group(), 'reference')

    def test_examples_vocabulary_in_any_text_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = ('README', 'notes.txt', 'data.yaml', 'nested/example.unlisted')
            for name in names:
                path = root/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('Reference acceptance; historical bounds.', encoding='utf-8')
            (root/'binary').write_bytes(b'\xff\xfe')
            scanned = {path.relative_to(root).as_posix(): text for path, text in text_files(root)}
            self.assertEqual(set(scanned), set(names))
            for name, text in scanned.items():
                with self.subTest(name=name):
                    self.assertIsNotNone(analog_vocabulary(text))

    def test_imported_product_and_user_pages(self):
        for p in sorted(product_files()):
            with self.subTest(path=p.relative_to(ROOT)):
                self.assertEqual(violations(p.read_text()),[])

    def test_product_data_has_no_unresolved_labels(self):
        for folder in ('tech', 'devices', 'sources', 'models/lib'):
            for path in (ROOT/folder).rglob('*'):
                if path.is_file() and path.suffix in ('.json', '.md', '.py', '.lib'):
                    with self.subTest(path=path.relative_to(ROOT)):
                        self.assertIsNone(PRODUCT_LABELS.search(path.read_text()))

    def test_generated_symbols_have_no_unresolved_labels(self):
        for text in generated_symbols():
            self.assertIsNone(PRODUCT_LABELS.search(text))

    def test_unresolved_label_controls(self):
        for text in ('docs/decisions.md B1', 'docs/decisions.md docs/decisions.md',
                     '(C4)', '(C5)', 'OD-LVS-5(A)', 'MOD-MC', 'item 2', 'item 10',
                     'U2', 'U17 target specification', 'U8_document.md',
                     'ADR', 'decision 123'):
            with self.subTest(text=text):
                self.assertIsNotNone(PRODUCT_LABELS.search(text))
        for text in ('docs/decisions.md; interlayer dielectric interpretation',
                     r'2\u20135 layers; u0=0.02'):
            self.assertIsNone(PRODUCT_LABELS.search(text))

    def test_every_tracked_python_file_is_scanned(self):
        tracked = tracked_python()
        exercise = ROOT/'examples/first_exercise.py'
        self.assertIn(exercise, tracked)
        self.assertIn(exercise, product_files())
        self.assertIn(exercise, entry_point_candidates())
        self.assertEqual(sorted(path.relative_to(ROOT) for path in uncovered_python(tracked)), [])
        missed = ROOT/'new_folder/missed.py'
        self.assertEqual(uncovered_python(tracked | {missed}), {missed})

    def test_extra_job_text_is_scanned(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            jobs = root/EXTRA_JOBS.relative_to(ROOT)
            jobs.mkdir(parents=True)
            for name in ('measure.py', 'run.sh'):
                path = jobs/name
                path.write_text(f'Issue #{123}\n')
                self.assertIn(path, product_files(root))
                self.assertTrue(violations(path.read_text()))

    def test_frozen_inputs_keep_their_recorded_digests(self):
        for name, digest in FROZEN_LABEL_EXCEPTIONS.items():
            with self.subTest(path=name):
                self.assertEqual(hashlib.sha256((ROOT/name).read_bytes()).hexdigest(), digest)


    def test_model_history_has_no_unresolved_labels_or_revision_identifiers(self):
        paths = [*(ROOT/'models').rglob('*.md'), *(ROOT/'models').rglob('*calibration*.json'),
                 *(ROOT/'models/mc').glob('*.json')]
        for path in paths:
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertEqual(history_violations(path.read_text()), [])

    def test_history_controls_and_content_hash_exceptions(self):
        for text in ('a1b2c3d', '0123456', 'a' * 40, '"source_commit": "' + 'b' * 40 + '"',
                     f'Issue #{89}', 'gh issue view 89', 'adjacent decision 29',
                     'recorded decision/0035/0036/0040'):
            with self.subTest(text=text):
                self.assertTrue(history_violations(text))
        for text in ('"card_sha256": "' + 'a' * 64 + '"',
                     '"waveform_sha1": "' + 'b' * 40 + '"',
                     'file SHA-1: `' + 'c' * 40 + '`',
                     '"k": "1.055593268980115000000000000"',
                     '[historical revision redacted]', '2026-11-08', 'J0/G1/J8'):
            with self.subTest(text=text):
                self.assertEqual(history_violations(text), [])

    def test_bad_text_controls_and_upstream_names(self):
        for text in ('/'+ 'home'+'/sample/file', 'https:' + '//github.com/example/project/issues/123',
                     f'Issue #{123}', f'ADR-{1234}'):
            self.assertTrue(violations(text))
        self.assertEqual(violations('zpdk45 FreePDK45 freepdk45 upstream attribution'),[])
