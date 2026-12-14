#
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
#
"""Report source and verification line counts and enforce release budgets."""
import argparse
import ast
import hashlib
from html.entities import html5
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from env.python_requirement import require_python

require_python()

from tools.strict_io import _open_directory, canonical_json, parse_strict_json, safe_path


ROOT = Path(__file__).absolute().parents[1]
VERIFICATION_DIRS = ('tests', 'checks')
PRODUCT_DIRS = ('generators', 'models', 'tools', 'examples', 'env', 'docs', 'sources')
VERIFICATION_SUFFIXES = {'.py', '.json', '.toml', '.yaml', '.yml'}
ARTIFACT_NAMES = {'build', '__pycache__', '.git'}
# Exclude these reference files only while their bytes match the pinned digests.
FROZEN_REFERENCES = {
    'checks/digital/sram_ctrl/fixtures/coupon.json': '0520677e8d9f67282c1b078f771e56006cef960d84e42fe1857f1c607a7e23bf',
    'checks/digital/sram_ctrl/fixtures/expectations.json': 'c7916c51bbe715af9a7df84cabdc91f5197cc06679ed02e476bd1a62485a574a',
    'checks/digital/sram_ctrl/fixtures/manifest.json': '5024dc968c88257d9e295c9f71635e8c0194fd5d97df5f8ce44a8ef1e08408ed',
    'checks/examples/expected.json': 'f6dea2a00a06edbcdb0b2db084e9e39552e9e2b93b2bfc8e3397badb8e9ae367',
    'checks/examples/ldo/spec.json': '81c1f810936eb98b2f9c3b8f5e8ec71907d1b1982330fdf380641b7193524a37',
    'checks/models/grid/expected.json': '50a32ffe42d7286a4236f57a674faa6bb340132e08f9d0ea51902a2b955b9cff',
    'checks/models/grid/measured.json': 'd03e27f99cfc2680b61e95e33b0123b606d58dc1a6e1a36035f45f6d7d837b51',
    'checks/models/junction/facts.json': '45c39535a27f840267e4a5ad034c1e7c5847a3272a2e9eb2f046deb65f5aaabc',
    'checks/models/qualification_matrix.json': '75701dc0cc703506c24b6be6638781ff495462cd5088db747a001ce3328b9493',
    'checks/models/tt_targets.expected.json': '1fdf9ffd4183e32a0a1b1119211d7076cf650a83c6e60be15507363f36a537e3',
    'checks/pex/expected.json': '43a7846cb5a56ab29ca1cfaf426f31dd5d28f9e554540e2177eca89b171f655a',
    'checks/pex/multiwire.json': '5b4776a6262dc0127cf6d19ca755c199354279cb5ddb861769ebecb99d805bcb',
    'checks/top/fixture.json': '89c7214ee2a7fa2681f7fd42434aa4a163adff1ed79a3a561a169e50cbf9a082',
    'tests/cell_physical_bytes.json': 'dfcda6584777bb061a9ae95568b8d49dfffe76c06c8822c4c35f053590114983',
}

# Release 5.0 limits.
V50_VERIF_LIMIT = 155_500
VERIF_HARD_LIMIT = 165_000
V50_PROD_LIMIT = 124_500
V50_TOOLS_LIMIT = 60
# Release 5.5 limits. They count the same lines as release 5.0.
V55_VERIF_LIMIT = 165_000
V55_PROD_LIMIT = 128_000
V55_TOOLS_LIMIT = 60
VERSIONED_NAME = re.compile(r'(^|/|test_)v\d+_')
VERSIONED_DIRS = ('generators', 'models', 'tools', 'checks', 'tests')
PRODUCT_CODE_DIRS = ('generators', 'models', 'tools')
# The version-prefixed files of release 4.5. Entries may be retired, never added.
VERSIONED_BASELINE = frozenset("""
generators/mixed/v45_sar10b.py generators/sram/v45_sram_kib.py generators/top/v20_floorplan.py
models/fit/v40_candidate_bridge.py models/fit/v40_lib_builder.py models/fit/v40_m1_physics_closure.py
models/fit/v40_noise_gummel.py models/fit/v40_pipeline.py models/fit/v40_targets.py
models/fit/v40_train_driver.py models/mc/v40_injector.py
checks/digital/routed_rc/v15_layout_rc_contract.py checks/io/v16_liberty_release_contract.py
checks/io/v16_pex_closure.py checks/io/v16_release_bridge.py checks/mixed/v20_die_assembly.py
checks/mixed/v45_dnwell_sub.py checks/top/v20_floorplan_check.py checks/top/v20_ldo_ir_signoff.py
checks/top/v20_power_ir_check.py checks/top/v20_preflight.py checks/top/v20_single_die_physical.py
""".split()) | frozenset(f'tests/test_{name}.py' for name in """
v15_release_closure v17_converter_bench v17_converter_closure v17_converter_pex_stitch
v20_single_die_closure v20_single_die_physical v21_temp_autofit v21_temp_qualification_diag
v22_openrcx_diagmodel v30_sram_reduction_equivalence v40_cosim_pkg v40_euler_stdcell_v2
v40_f0_extensions v40_f0_pkg v40_fast_kit_and_dropin_registry v40_m1_candidate_bridge
v40_m1_fit_pipeline v40_m1_lib_builder v40_m1_noise_gummel v40_m1_physics_closure v40_m1_train_driver
v40_m2_rtl_pnr_proof v40_m3_cosim_rff v40_m5_f0_die v40_passives_and_pdn_synth
v40_reseal_liberty_and_sta_gates v40_tech_schemas v45_dnwell_sub v45_sar10b v45_sram_kib
""".split())
CAPABILITIES = 'models/capabilities.json'
LIMITS_DOC = 'docs/limits.md'
VERDICTS = ['PASS', 'FAIL', 'UNSUPPORTED', 'INCONCLUSIVE']
# Inline Markdown, read left to right: whichever construct starts first holds the others.
_INLINE_HTML = (r"""(?P<comment><!--(?:-?>|.*?-->))"""
                r"""|(?P<tag></?[A-Za-z][A-Za-z0-9-]*(?:\s+[A-Za-z_:][\w.:-]*"""
                r"""(?:\s*=\s*(?:[^\s"'=<>`]+|'[^']*'|"[^"]*"))?)*\s*/?>)""")
INLINE_MARKDOWN = re.compile(r"""(?P<escape>\\[!-/:-@\[-`{-~])|(?P<ticks>`+)|""" + _INLINE_HTML, re.S)
# Raw HTML has no escapes and no code spans, so a backslash does not hide the tag after it.
RAW_INLINE = re.compile(_INLINE_HTML, re.S)
# The text of these elements is never parsed as markup, so a tag inside one defines no anchor.
RAW_TEXT_ELEMENTS = frozenset('script style textarea title xmp iframe noembed noframes plaintext'.split())
FENCE = re.compile(r' {0,3}(`{3,}(?=[^`]*$)|~{3,})')
# An ATX heading marker is followed by a space, a tab or the end of the line.
HEADING = re.compile(r' {0,3}(#{1,6})(?:[ \t]+|$)(.*?)(?:[ \t]+#+)?[ \t]*')
# A raw HTML block hides every Markdown construct. Type 1 ends at a closing tag, type 6 at a blank line.
RAW_HTML = re.compile(r' {0,3}<(?:pre|script|style|textarea)(?:[ \t>]|$)', re.I)
RAW_HTML_END = re.compile(r'</(?:pre|script|style|textarea)>', re.I)
BLOCK_HTML = re.compile(r' {0,3}</?(?:%s)(?:[ \t]|/?>|$)' % '|'.join("""
address article aside base basefont blockquote body caption center col colgroup dd details dialog dir div dl dt
fieldset figcaption figure footer form frame frameset h1 h2 h3 h4 h5 h6 head header hr html iframe legend li link
main menu menuitem nav noframes ol optgroup option p param search section summary table tbody td tfoot th thead
title tr track ul""".split()), re.I)
LIST_ITEM = re.compile(r' {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]')
ITEM_CONTENT = re.compile(r'( {0,3}(?:[-+*]|\d{1,9}[.)]))( +)\S')
# A reference definition, written at the start of a paragraph.
DEFINITION = re.compile(r' {0,3}\[((?:[^\[\]\\]|\\.)+)\]:[ \t]*\n?[ \t]*(?:<[^<>\n]*>|[^\s<]\S*)'
                        r"""(?:[ \t]+(?:"[^"]*"|'[^']*'|\([^()]*\)))?[ \t]*(?:\n|\Z)""")
LINK_TITLE = re.compile(r"""[ \t\n]+(?:"[^"]*"|'[^']*'|\([^()]*\))""")
# Emphasis delimiters, strong before plain. An underscore inside a word is not a delimiter.
EMPHASIS = tuple(re.compile(pattern) for pattern in (
    r'\*\*(?=\S)(.+?)(?<=\S)\*\*', r'(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)',
    r'\*(?=\S)(.+?)(?<=\S)\*', r'(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)'))
CHARACTER_REFERENCE = re.compile(r'&(?:#(\d{1,7})|#[xX]([0-9A-Fa-f]{1,6})|([A-Za-z][A-Za-z0-9]*));')


def _raise_walk_error(error):
    raise error


def _tracked_paths(root, folders):
    # Treat the selected root as a whole tree. Test fixtures can live inside a checkout.
    marker = root / '.git'
    if marker.is_symlink():
        raise ValueError(f'Symlink in Git metadata path: {marker}')
    if marker.is_file():
        pointer = marker.read_bytes().rstrip(b'\r\n')
        if pointer.startswith(b'gitdir: ') and not (root / os.fsdecode(pointer[8:])).exists():
            # Exported worktrees can retain the pointer without the metadata.
            return None
    elif not marker.is_dir():
        return None
    result = subprocess.run(['git', '--literal-pathspecs', 'ls-files', '-z', '--cached', '--', *folders],
                            cwd=root, stdout=subprocess.PIPE, check=True)
    return sorted({Path(os.fsdecode(name)) for name in result.stdout.split(b'\0') if name})


def _budget_paths(root, folders):
    tracked = _tracked_paths(root, folders)
    for folder in folders:
        base = root / folder
        try:
            mode = base.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise ValueError(f'Budget root must be a directory: {folder}')
        for directory, subdirs, filenames in base.walk(on_error=_raise_walk_error):
            for name in (*subdirs, *filenames):
                path = directory / name
                if path.is_symlink():
                    raise ValueError(f'Symlink in budget input: {path.relative_to(root)}')
            if tracked is None:
                yield from ((directory / name).relative_to(root) for name in filenames if name not in ARTIFACT_NAMES)
            subdirs[:] = [name for name in subdirs if name not in ARTIFACT_NAMES]
    if tracked is not None:
        for relative in tracked:
            safe_path(root / relative)
            yield relative


def _read_budget_file(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with _open_directory(path.parent) as parent:
        fd = os.open(path.name, flags, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f'Budget input must be a regular file: {path}')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                return stream.read()
        finally:
            os.close(fd)


def _case_json(relative):
    """Select receipt fixtures that live among the examples."""
    parts = relative.parts
    return (len(parts) > 1 and parts[0] == 'examples' and relative.name.endswith('.json')
            and (parts[1] == 'repro_bundles' or any(part.startswith('bundle_') for part in parts[1:-1])))


def _staged(name):
    return any(part.startswith('stage0_') for part in name.split('.'))


def _plain_module(base, name):
    """True when the name is one source file, so what is imported from it is not a module."""
    if not name:
        return False
    path = base.joinpath(*name.split('.'))
    return os.path.isfile(f'{path}.py') and not os.path.isfile(path / '__init__.py')


def _stage0_imports(source, relative, root):
    """Name each statement that loads a stage0_* module."""
    found = []
    for node in ast.walk(ast.parse(source)):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ''
            parents = (root / relative).parents
            base = parents[min(node.level, len(parents)) - 1] if node.level else root
            if _staged(module):
                names = [module]
            elif not _plain_module(base, module):
                # A package, or a source this tree does not hold: each name can be a module.
                names = [f'{module}.{alias.name}' for alias in node.names]
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            called = getattr(node.func, 'attr', getattr(node.func, 'id', None))
            if called in ('import_module', '__import__', 'run_module') and isinstance(node.args[0].value, str):
                names = [node.args[0].value]
        found.extend(f'{relative}:{node.lineno}: {name.lstrip(".")}' for name in names if _staged(name))
    return found


def _inline(text, raw=False, markup=False):
    """Yield (kind, start, end) for each escape, code span, comment and HTML tag of one block.

    Raw HTML has no escapes and no code spans. With markup set, the text of a raw text element is
    skipped, because a browser reads it as text and not as tags.
    """
    pattern = RAW_INLINE if raw else INLINE_MARKDOWN
    position = 0
    while token := pattern.search(text, position):
        kind, start, position = token.lastgroup, token.start(), token.end()
        if kind == 'ticks':
            # A code span ends at a run of the same length. Without one the ticks are plain text.
            closing = re.compile(f'(?<!`){token[0]}(?!`)').search(text, position)
            if not closing:
                continue
            kind, position = 'code', closing.end()
        yield kind, start, position
        if markup and kind == 'tag' and text[start + 1] != '/':
            name = re.match(r'<([A-Za-z][A-Za-z0-9-]*)', token[0])[1].lower()
            if name in RAW_TEXT_ELEMENTS:
                closing = re.compile(f'</{name}(?=[\\s/>])', re.I).search(text, position)
                position = closing.start() if closing else len(text)


def _indent(line):
    """Return the width of the leading spaces and tabs, with a tab ending at the next multiple of 4."""
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(' '))


def _view(line, column):
    """Return the line with tabs expanded and up to column leading columns taken away."""
    expanded = line.expandtabs(4)
    return expanded[min(column, _indent(expanded)):]


def _content_column(view):
    """Return the column where the content of the list item that opens the line begins."""
    found = ITEM_CONTENT.match(view)
    if not found:
        return LIST_ITEM.match(view).end()
    # Five or more spaces after the marker leave the content as indented code after one space.
    return len(found[1]) + (len(found[2]) if len(found[2]) < 5 else 1)


def _blocks(text):
    """Yield (first line number, text, raw) for each rendered block, leaving out code and comment blocks.

    A raw HTML block has raw set. It defines anchors, but it holds no fence and no heading.
    A line is read from the content column of the innermost list item that still holds it, so
    indented code is code relative to that item.
    """
    lines = text.splitlines()
    paragraph, first, number, columns = [], 0, 0, []
    while number < len(lines):
        line = lines[number]
        levels = [column for column in columns if column <= _indent(line)]
        base = levels[-1] if levels else 0
        view = _view(line, base)
        raw = RAW_HTML.match(view)
        block = BLOCK_HTML.match(view)
        fence = FENCE.match(view)
        comment = re.match(r' {0,3}<!--', view)
        alone = HEADING.fullmatch(view)
        interrupt = (fence or raw or block or comment or alone or not line.strip()
                     or re.match(r' {0,3}(?:(?:[-+*]|\d{1,9}[.)])[ \t]|\|)', view))
        continuing = bool(paragraph) and not interrupt
        if paragraph and interrupt:
            yield first, '\n'.join(paragraph), False
            paragraph = []
        if raw:
            start = number
            while not RAW_HTML_END.search(lines[number]) and number + 1 < len(lines):
                number += 1
            yield start, '\n'.join(lines[start:number + 1]), True
        elif block:
            start = number
            while number + 1 < len(lines) and lines[number + 1].strip():
                number += 1
            yield start, '\n'.join(lines[start:number + 1]), True
        elif fence:
            closing = re.compile(f' {{0,3}}{fence[1][0]}{{{len(fence[1])},}}[ \t]*')
            number += 1
            while number < len(lines) and not closing.fullmatch(_view(lines[number], base)):
                number += 1
        elif comment:
            # Only a comment that starts a line can hide the blocks after it.
            current = view
            end = current.find('-->', comment.end() - 2)
            while end < 0 and number + 1 < len(lines):
                number += 1
                current = lines[number]
                end = current.find('-->')
            if end >= 0 and current[end + 3:].strip():
                yield number, ' ' * (end + 3) + current[end + 3:], True
        elif alone:
            yield number, view, False
        elif line.strip() and (continuing or _indent(view) < 4):
            # Otherwise the line is indented code, which defines no heading and no anchor.
            if not paragraph:
                first = number
            paragraph.append(view)
        if LIST_ITEM.match(view):
            columns = [*levels, base + _content_column(view)]
        elif line.strip() and not continuing:
            columns = levels
        number += 1
    if paragraph:
        yield first, '\n'.join(paragraph), False


def _definitions(blocks):
    """Return the normalized labels of the reference definitions that start a paragraph."""
    labels = set()
    for _, source, raw in blocks:
        position = 0
        while not raw and (found := DEFINITION.match(source, position)):
            if found[1].strip():
                labels.add(_label(found[1]))
            position = found.end()
    return labels


class _AnchorParser(HTMLParser):
    """Collect the anchors that one HTML start tag defines."""

    def __init__(self):
        super().__init__()
        self.anchors = set()

    def handle_starttag(self, tag, attrs):
        values = {}
        for key, value in attrs:
            values.setdefault(key, value)
        self.anchors.update(filter(None, (values.get('id'), values.get('name') if tag == 'a' else None)))


def _tag_anchors(tag):
    parser = _AnchorParser()
    parser.feed(tag)
    parser.close()
    return sorted(parser.anchors)


def _label(text):
    """Normalize the label of a reference: case-folded, with runs of white space made one space."""
    return ' '.join(text.split()).casefold()


def _target_end(text, index):
    """Return the index after the ) that closes the inline link target opening at index, or -1."""
    size = len(text)
    index = re.compile(r'[ \t\n]*').match(text, index + 1).end()
    if text[index:index + 1] == '<':
        pointed = re.compile(r'<[^<>\n]*>').match(text, index)
        if not pointed:
            return -1
        index = pointed.end()
    else:
        depth = 0
        while index < size and text[index] not in ' \t\n':
            # Parentheses in a destination nest. Unbalanced ones belong to no link.
            if text[index] == '(':
                depth += 1
            elif text[index] == ')':
                if not depth:
                    break
                depth -= 1
            index += 1
        if depth:
            return -1
    titled = LINK_TITLE.match(text, index)
    index = re.compile(r'[ \t\n]*').match(text, titled.end() if titled else index).end()
    return index + 1 if text[index:index + 1] == ')' else -1


def _unlink(text, defined, restore):
    """Return the text with each inline and defined reference link replaced by its link text."""
    result, index = [], 0
    while (start := text.find('[', index)) >= 0:
        depth, end = 0, -1
        for position in range(start, len(text)):
            depth += (text[position] == '[') - (text[position] == ']')
            if not depth:
                end = position
                break
        if end < 0:
            break
        inner = text[start + 1:end]
        after = text[end + 1:end + 2]
        label = re.compile(r'\[([^\[\]]*)\]').match(text, end + 1) if after == '[' else None
        stop = -1
        if after == '(':
            stop = _target_end(text, end + 1)
        elif label and _label(restore(label[1] or inner)) in defined:
            stop = label.end()
        elif _label(restore(inner)) in defined:
            # A shortcut reference, with no label of its own after it.
            stop = end + 1
        if stop < 0:
            result.append(text[index:start + 1])
            index = start + 1
        else:
            result.extend((text[index:start], _unlink(inner, defined, restore)))
            index = stop
    return ''.join((*result, text[index:]))


def _reference(found):
    """Return the character of a complete, known character reference. Anything else stays as written."""
    if found[3] is not None:
        return html5.get(found[3] + ';', found[0])
    code = int(found[1], 10) if found[1] is not None else int(found[2], 16)
    return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else '�'


def _slug(title, defined=frozenset()):
    """Return the anchor of a heading from the text that it renders."""
    title = title.replace('\0', '�')
    pieces, literal, source, last = [], [], [], 0
    for kind, start, end in _inline(title):
        pieces.append(title[last:start])
        last = end
        if kind in ('code', 'escape'):
            # Keep literal text away from the rules below.
            ticks = len(title[start:end]) - len(title[start:end].lstrip('`'))
            pieces.append(f'\0{len(literal)}\0')
            content = title[start + ticks:end - ticks] if ticks else title[start + 1:end]
            if ticks and content[:1] == content[-1:] == ' ' and content.strip():
                content = content[1:-1]
            literal.append(content)
            source.append(title[start:end])
    plain = _unlink(''.join((*pieces, title[last:])), defined,
                    lambda label: re.sub('\0(\\d+)\0', lambda kept: source[int(kept[1])], label))
    for emphasis in EMPHASIS:
        plain = emphasis.sub(r'\1', plain)
    # A reference gives literal text, so it can neither open emphasis nor stay in the anchor as source.
    plain = CHARACTER_REFERENCE.sub(_reference, plain)
    plain = re.sub('\0(\\d+)\0', lambda kept: literal[int(kept[1])], plain)
    return re.sub(r'[^\w\- ]', '', plain.strip().lower()).replace(' ', '-')


def _parse_limits(text):
    """Return the headings and every final anchor that names more than one place or element."""
    sections, pending, seen, places, elements = [], [], {}, {}, {}

    def occupy(anchor, place, element=None):
        places.setdefault(anchor, set()).add(place)
        if element:
            elements.setdefault(anchor, set()).add(element)

    def release():
        # Anchors that no heading follows each stand for themselves.
        for anchor, element in pending:
            occupy(anchor, element, element)
        pending.clear()

    blocks = list(_blocks(text))
    defined = _definitions(blocks)
    for first, source, raw in blocks:
        # The residue is what remains after comments and <a> tags are blanked.
        declared, residue, visible, rendered = {}, list(source), list(source), list(source)
        for kind, start, end in _inline(source, raw, markup=True):
            token = source[start:end]
            blank = [char if char == '\n' else ' ' for char in token]
            if kind == 'comment':
                visible[start:end] = residue[start:end] = blank
                rendered[start:end] = [''] * len(blank)
            elif kind == 'tag':
                if re.match(r'</?a(?![\w-])', token, re.I):
                    residue[start:end] = blank
                number = first + source.count('\n', 0, start)
                # Each element has its own identity: its block's line and its offset there.
                declared.setdefault(number, []).extend((anchor, (first, start)) for anchor in _tag_anchors(token))
        # Judge the heading by the source line. A comment that is blanked or removed must not make one.
        heading = None if raw else HEADING.fullmatch(source)
        if heading:
            begin, stop = heading.span(2)
            title = ''.join(visible[begin:stop]).strip()
            # A comment renders as nothing, not as the spaces that stand for it in the title.
            slug = _slug(''.join(rendered[begin:stop]), defined)
            repeat = seen.get(slug, 0)
            seen[slug] = repeat + 1
            slug = f'{slug}-{repeat}' if repeat else slug
            found = [*pending, *declared.get(first, [])]
            pending.clear()
            # The slug and one explicit element may both name the same heading.
            place = ('heading', len(sections))
            occupy(slug, place)
            for anchor, element in found:
                occupy(anchor, place, element)
            sections.append((len(heading[1]), title, {slug, *(anchor for anchor, _ in found)}))
            continue
        for number, (line, rest) in enumerate(zip(source.split('\n'), ''.join(residue).split('\n')), first):
            found = declared.get(number, [])
            if not rest.strip() and _indent(line) <= 3:
                pending.extend(found)
            else:
                release()
                for anchor, element in found:
                    occupy(anchor, element, element)
    release()
    return sections, sorted(anchor for anchor, where in places.items()
                            if len(where) > 1 or len(elements.get(anchor, ())) > 1)


def limit_sections(text):
    """Return (level, heading, anchors) for each Markdown heading outside code and comments."""
    return _parse_limits(text)[0]


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def limit_report(root=ROOT):
    """Compare the capability registry with the headings of the limits page, both ways."""
    root = safe_path(root)
    missing, unmapped, errors = set(), [], []
    try:
        sections, ambiguous = _parse_limits(_read_budget_file(root / LIMITS_DOC).decode('utf-8'))
    except (OSError, ValueError) as error:
        sections, ambiguous = [], []
        errors.append(f'{LIMITS_DOC}: unreadable ({type(error).__name__})')
    errors.extend(f'{LIMITS_DOC}: ambiguous anchor {anchor!r}' for anchor in ambiguous)
    try:
        registry = parse_strict_json(_read_budget_file(root / CAPABILITIES), CAPABILITIES)
    except (OSError, ValueError, RecursionError) as error:
        registry = None
        errors.append(f'{CAPABILITIES}: unreadable ({type(error).__name__})')
    if not isinstance(registry, dict):
        registry = {}
    keys = {'schema_version', 'kit_release', 'verdict_enum', 'capabilities', 'limits'}
    if (set(registry) != keys or type(registry.get('schema_version')) is not int
            or registry['schema_version'] != 1 or registry['kit_release'] != '5.0'
            or registry['verdict_enum'] != VERDICTS):
        errors.append('registry header differs from schema version 1 of release 5.0')
    limits, domains = registry.get('limits'), registry.get('capabilities')
    if not isinstance(limits, dict) or not limits:
        errors.append('limits must be a nonempty object')
        limits = {}
    if not isinstance(domains, dict) or not domains:
        errors.append('capabilities must be a nonempty object')
        domains = {}

    mapped = {}
    for limit_id, entry in sorted(limits.items()):
        targets = []
        if (isinstance(entry, dict) and set(entry) == {'doc_path', 'anchor', 'heading'}
                and entry['doc_path'] == LIMITS_DOC and _text(entry['anchor'])
                and entry['anchor'] not in ambiguous):
            targets = [index for index, (_, title, anchors) in enumerate(sections)
                       if entry['anchor'] in anchors and entry['heading'] == title]
        if len(targets) != 1:
            missing.add(limit_id)
        elif targets[0] in mapped:
            errors.append(f'{limit_id} and {mapped[targets[0]]} name the same section')
        else:
            mapped[targets[0]] = limit_id
    unmapped.extend(title for index, (level, title, _) in enumerate(sections)
                    if level == 2 and index not in mapped)

    for domain, entries in sorted(domains.items()):
        if not isinstance(entries, dict) or not entries:
            errors.append(f'capabilities.{domain}: expected a nonempty object')
            continue
        for name, entry in sorted(entries.items()):
            if not (isinstance(entry, dict) and set(entry) == {'status', 'consumer_gate', 'limit_ids'}
                    and _text(entry['status']) and _text(entry['consumer_gate'])
                    and isinstance(entry['limit_ids'], list) and all(map(_text, entry['limit_ids']))):
                errors.append(f'capabilities.{domain}.{name}: invalid entry')
                continue
            missing.update(limit_id for limit_id in entry['limit_ids'] if limit_id not in limits)
    return {'missing_limit_ids': sorted(missing), 'unmapped_limit_sections': unmapped,
            'registry_errors': errors}


def budget_report(root=ROOT, stage=None):
    """Count physical lines in the budgeted files, including blank lines.

    The top-level totals and ratio describe the given stage, or stage0 without one.
    """
    root = safe_path(root)
    counts = dict.fromkeys((*VERIFICATION_DIRS, *PRODUCT_DIRS), 0)
    unpromoted_count = 0
    unpromoted_loc = 0
    v_helper_loc = 0
    case_json_loc = 0
    suffix_only_prod_loc = 0
    suffix_only_verif_loc = 0
    tools_py_count = 0
    versioned, stage0_imports, unreadable_cases = set(), set(), set()
    for relative in _budget_paths(root, counts):
        folder = relative.parts[0]
        name = relative.as_posix()
        if _case_json(relative):
            # Only releases 5.0 and 5.5 read these files, so a bad one must not stop the earlier stages.
            try:
                raw = _read_budget_file(root / relative)
            except (OSError, ValueError) as error:
                unreadable_cases.add(f'{name}: {type(error).__name__}')
                continue
            if FROZEN_REFERENCES.get(name) != hashlib.sha256(raw).hexdigest():
                case_json_loc += len(raw.splitlines())
            continue
        suffixes = VERIFICATION_SUFFIXES if folder in VERIFICATION_DIRS else {'.py'}
        counted_before_50 = relative.suffix in suffixes
        # Releases 5.0 and 5.5 match the whole name: Path('.py').suffix is empty, yet *.py matches it.
        if not relative.name.endswith(tuple(suffixes)):
            continue
        python = relative.name.endswith('.py')
        if python:
            if folder in VERSIONED_DIRS and VERSIONED_NAME.search(name) and name not in VERSIONED_BASELINE:
                versioned.add(name)
            if relative.parent == Path('tools'):
                tools_py_count += 1
        try:
            raw = _read_budget_file(root / relative)
        except (OSError, ValueError) as error:
            if counted_before_50:
                raise
            # Only releases 5.0 and 5.5 read a bare-suffix file, so a bad one must not stop the earlier stages.
            unreadable_cases.add(f'{name}: {type(error).__name__}')
            continue
        frozen = FROZEN_REFERENCES.get(relative.as_posix())
        if frozen is not None and hashlib.sha256(raw).hexdigest() == frozen:
            continue
        lines = len(raw.splitlines())
        shipped_probe = relative.parent == Path('tools') and relative.name.startswith('stage0_')
        if folder in PRODUCT_CODE_DIRS and python and not shipped_probe:
            try:
                stage0_imports.update(_stage0_imports(raw, name, root))
            except (SyntaxError, ValueError, RecursionError):
                stage0_imports.add(f'{name}: cannot parse')
        if not counted_before_50:
            if folder in VERIFICATION_DIRS:
                suffix_only_verif_loc += lines
            else:
                suffix_only_prod_loc += lines
        elif relative.parent == Path('tools') and relative.name.startswith('v'):
            unpromoted_count += 1
            unpromoted_loc += lines
            # Releases 5.0 and 5.5 count helpers whose names merely start with v as product code.
            if not VERSIONED_NAME.search(name):
                v_helper_loc += lines
        else:
            counts[folder] += lines

    # Stages before 5.0 keep their original counts: no example fixtures, tools/v*.py or bare suffixes.
    base_verif_loc = sum(counts[folder] for folder in VERIFICATION_DIRS)
    v50_verif_loc = base_verif_loc + case_json_loc + suffix_only_verif_loc
    prod_loc = sum(counts[folder] for folder in PRODUCT_DIRS)
    # Compare by integer multiplication so the exact limits pass.
    stage0_ok = (prod_loc > 0 and base_verif_loc * 100 <= prod_loc * 180
                 and base_verif_loc <= VERIF_HARD_LIMIT)
    v40_ok = prod_loc > 0 and base_verif_loc * 100 <= prod_loc * 150 and unpromoted_count <= 3
    v50_prod_loc = prod_loc + v_helper_loc + suffix_only_prod_loc
    limits = limit_report(root)
    v50_ok = (v50_prod_loc > 0 and v50_verif_loc <= min(V50_VERIF_LIMIT, VERIF_HARD_LIMIT)
              and v50_prod_loc <= V50_PROD_LIMIT and v50_verif_loc * 100 <= v50_prod_loc * 150
              and tools_py_count <= V50_TOOLS_LIMIT
              and not (versioned or stage0_imports or unreadable_cases or any(limits.values())))
    v55_ok = (v50_prod_loc > 0 and v50_verif_loc <= min(V55_VERIF_LIMIT, VERIF_HARD_LIMIT)
              and v50_prod_loc <= V55_PROD_LIMIT and v50_verif_loc * 100 <= v50_prod_loc * 150
              and tools_py_count <= V55_TOOLS_LIMIT
              and not (versioned or stage0_imports or unreadable_cases or any(limits.values())))
    status = {stage: 'pass' if ok else 'fail'
              for stage, ok in (('stage0', stage0_ok), ('v40', v40_ok), ('v50', v50_ok), ('v55', v55_ok))}
    stage_counts = {name: {'prod_loc': prod, 'verif_loc': verif}
                    for name, prod, verif in (('stage0', prod_loc, base_verif_loc),
                                              ('v40', prod_loc, base_verif_loc),
                                              ('v50', v50_prod_loc, v50_verif_loc),
                                              ('v55', v50_prod_loc, v50_verif_loc))}
    selected = stage_counts[stage or 'stage0']
    return {
        'verif_loc': selected['verif_loc'],
        'prod_loc': selected['prod_loc'],
        'ratio': selected['verif_loc'] / selected['prod_loc'] if selected['prod_loc'] else None,
        'unpromoted_v_tools': {'count': unpromoted_count, 'loc': unpromoted_loc},
        'per_dir_loc': counts,
        'stage_counts': stage_counts,
        'v50_checks': {'new_version_prefixed_files': sorted(versioned), 'tools_py_count': tools_py_count,
                       'case_json_loc': case_json_loc, 'stage0_product_imports': sorted(stage0_imports),
                       'unreadable_case_json': sorted(unreadable_cases), **limits},
        'status': status,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--report', action='store_true', help='print the counts and status for every stage')
    mode.add_argument('--enforce', action='store_true', help='exit with failure when the selected budget is exceeded')
    parser.add_argument('--stage', choices=('stage0', 'v40', 'v50', 'v55'))
    args = parser.parse_args(argv)
    if args.enforce != (args.stage is not None):
        parser.error('--stage is required with --enforce and applies only to --enforce')
    report = budget_report(ROOT, args.stage)
    sys.stdout.buffer.write(canonical_json(report))
    return int(args.enforce and report['status'][args.stage] != 'pass')


if __name__ == '__main__':
    raise SystemExit(main())
