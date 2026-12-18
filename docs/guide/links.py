# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Resolve local Markdown links against the selected guide and kit."""
from collections import defaultdict, deque
import re
from string import punctuation
from urllib.parse import unquote, urlsplit

FENCE_OPEN = re.compile(
    r' {0,3}(?P<fence>(?P<marker>(?P<backtick>`)|~)(?P=marker){2,})(?!(?P=marker))'
    r'(?(backtick)[^`\n]*|[^\n]*)')
FENCE = re.compile(
    '^' + FENCE_OPEN.pattern + r'(?:\n|\Z)'
    r'.*?(?:^ {0,3}(?P=fence)(?P=marker)*[ \t]*(?=\n|\Z)|\Z)', re.M | re.S)
HTML_BLOCK_TAGS = r'''address article aside base basefont blockquote body caption center col colgroup
dd details dialog dir div dl dt fieldset figcaption figure footer form frame frameset h[1-6] head header
hr html iframe legend li link main menu menuitem nav noframes ol optgroup option p param search section
summary table tbody td tfoot th thead title tr track ul'''.split()
HTML_OPEN = re.compile(
    r' {0,3}(?:(?P<comment><!--)|(?P<instruction><\?)|(?P<cdata><!\[CDATA\[)'
    r'|(?P<declaration><![A-Z])|<(?i:(?P<raw>pre|script|style|textarea))(?=[ \t>]|$)'
    + rf'|(?P<tag></?(?i:{"|".join(HTML_BLOCK_TAGS)})(?=[ \t]|/?>|$)))')
HTML_END = {kind: re.compile(end) for kind, end in (
    ('comment', '-->'), ('instruction', r'\?>'), ('cdata', r'\]\]>'),
    ('declaration', '>'), ('tag', '^ *$'))}
QUOTE_PREFIX = re.compile(r' {0,3}> ?')
LIST_ITEM = re.compile(r' {0,3}(?:[-+*]|(?P<number>[0-9]{1,9})[.)])(?= |$)(?P<padding> {1,4}(?=\S)| ?)')
HEADING = re.compile(r' {0,3}#{1,6}(?:[ \t]|$)')
BLOCK_END = re.compile(r' {0,3}(?:(?:=+|-+)[ \t]*|(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$')
REVERSED_THEMATIC_BREAK = re.compile(r' *(?P<marker>[-*_])(?: *(?P=marker)){2,}')
PUNCTUATION = '[' + re.escape(punctuation) + ']'
ESCAPE = rf'\\{PUNCTUATION}'
TICKS = re.compile(r'`+')
INLINE_TOKEN = re.compile(rf'{ESCAPE}|`+|!?\[|\]')
ANGLE_DESTINATION = re.compile(rf'<((?:{ESCAPE}|\\(?!{PUNCTUATION})|[^\\<>\n\x00])*)>')
DESTINATION_TOKEN = re.compile(rf'{ESCAPE}|[()<>\s\x00]')
WHITESPACE = re.compile(r'\s*')
TITLE = rf'''(?P<quote>["'])(?:{ESCAPE}|\\(?!{PUNCTUATION})|(?!(?P=quote))[^\\])*(?P=quote)'''
INLINE_END = re.compile(rf'(?:\s+{TITLE})?\s*\)')
REFERENCE_END = re.compile(rf'(?:\s+{TITLE})?[ \t]*(?=\n|\Z)')
REFERENCE_LABEL = re.compile(rf'\[((?:{ESCAPE}|\\(?!{PUNCTUATION})|[^\[\]\\\n])+)\]:')


def _container_prefix(line, containers, content_end):
    position = 0
    for depth, indent in enumerate(containers):
        if indent is None:
            quote = QUOTE_PREFIX.match(line, position)
            if not quote:
                return depth, position
            position = quote.end()
        elif position >= content_end or line.startswith(' ' * indent, position):
            position = min(position + indent, len(line))
        else:
            return depth, position
    return len(containers), position


def _html_end(line, position):
    if html := HTML_OPEN.match(line, position):
        if html['raw']:
            return re.compile(rf'</{html["raw"]}>', re.I)
        return HTML_END[html.lastgroup]


def _after_indent(line, column):
    # Keep tabs in the inline text, including in angle-bracket destinations.
    if '\t' not in line:
        return line[column:]
    current = 0
    for index, character in enumerate(line):
        if current >= column:
            return ' ' * (current - column) + line[index:]
        current += 4 - current % 4 if character == '\t' else 1
    return ''


def _inline_blocks(text):
    lines, containers = [], []  # A quote is None. A list item stores its content indent.
    empty_item = False
    hidden_end = None
    for original in text.split('\n'):
        line = original.expandtabs(4)
        content_end = len(line.rstrip(' '))
        depth, position = _container_prefix(line, containers, content_end)
        # A blank line ends a list item whose marker had no content.
        if empty_item and depth == len(containers) and position >= content_end:
            depth -= 1
        if hidden_end:
            if depth == len(containers):
                if hidden_end.search(line[position:]):
                    hidden_end = None
                continue
            hidden_end = None

        # A thematic break takes precedence over list markers. Locate its
        # suffix once so runs of nested markers are scanned by offset.
        thematic = REVERSED_THEMATIC_BREAK.match(line[::-1])
        thematic_start = len(line) - thematic.end() if thematic else len(line)
        entered = []
        while position < content_end:
            if quote := QUOTE_PREFIX.match(line, position):
                entered.append(None)
                position = quote.end()
                continue
            item = LIST_ITEM.match(line, position)
            if not item or (thematic and position + 3 >= thematic_start and BLOCK_END.fullmatch(line, position)):
                break
            sibling = depth < len(containers) and containers[depth] is not None
            if lines and not entered and not sibling and (
                    item.end() >= content_end or item['number'] not in (None, '1')):
                break
            entered.append(item.end() - position + (not item['padding']))
            position = item.end()

        heading = HEADING.match(line, position)
        separator = position >= content_end or BLOCK_END.fullmatch(line, position)
        fence = FENCE_OPEN.fullmatch(line, position)
        if fence:
            hidden_end = re.compile(rf'^ {{0,3}}{fence["marker"]}{{{len(fence["fence"])},}} *$')
        else:
            hidden_end = _html_end(line, position)
        if lines and (entered or heading or separator or hidden_end):
            yield '\n'.join(lines)
            lines = []
        # Only paragraph text can continue without its container prefix.
        if not lines:
            containers[depth:] = entered
            empty_item = bool(entered) and entered[-1] is not None and position >= content_end
        if hidden_end:
            if not fence and hidden_end.search(line[position:]):
                hidden_end = None
        elif heading:
            yield _after_indent(original, position)
        elif not separator and (lines or not line.startswith('    ', position)):
            lines.append(_after_indent(original, position))
    if lines:
        yield '\n'.join(lines)


def _bare_parentheses(text):
    # Index pairs within bare destinations so a malformed opener cannot make
    # each later link candidate scan the same unbalanced suffix.
    openings, closing_ends = [], {}
    for token in DESTINATION_TOKEN.finditer(text):
        if token[0] == '(':
            openings.append(token.start())
        elif token[0] == ')':
            if openings:
                closing_ends[openings.pop()] = token.end()
        elif len(token[0]) == 1:
            openings.clear()
    return closing_ends


def _destination(text, start, closing_ends):
    if text.startswith('<', start):
        match = ANGLE_DESTINATION.match(text, start)
        return (match[1], match.end()) if match else ('', start)
    position = start
    while token := DESTINATION_TOKEN.search(text, position):
        position = token.end()
        if token[0] == '(':
            position = closing_ends.get(token.start())
            if position is None:
                return '', start
        elif len(token[0]) == 1:
            return text[start:token.start()], token.start()
    return text[start:], len(text)


def _reference_definition(text, opening, closing_ends):
    line_start = text.rfind('\n', max(0, opening - 4), opening) + 1
    if opening - line_start > 3 or text[line_start:opening].strip(' '):
        return None
    label = REFERENCE_LABEL.match(text, opening)
    if label and label[1].strip():
        start = WHITESPACE.match(text, label.end()).end()
        url, end = _destination(text, start, closing_ends)
        if end > start and (tail := REFERENCE_END.match(text, end)):
            return url, tail.end()


def _link_urls(text):
    ticks = defaultdict(deque)
    for run in TICKS.finditer(text):
        ticks[len(run[0])].append(run.start())
    closing_ends = _bare_parentheses(text)
    labels = []
    link_count = 0
    position = 0
    while match := INLINE_TOKEN.search(text, position):
        position = match.end()
        if match[0].startswith('`'):
            length = len(match[0])
            closers = ticks[length]
            while closers and closers[0] < position:
                closers.popleft()
            if closers:
                position = closers.popleft() + length
        elif match[0] in ('[', '!['):
            if match[0] == '[' and (definition := _reference_definition(text, match.start(), closing_ends)):
                url, position = definition
                if url:
                    yield url
                labels.clear()
            else:
                labels.append(None if match[0] == '![' else link_count)
        if match[0] != ']' or not labels:
            continue
        opened_after = labels.pop()
        if opened_after is not None and opened_after != link_count:
            continue
        if not text.startswith('(', position):
            continue
        start = WHITESPACE.match(text, position + 1).end()
        url, end = _destination(text, start, closing_ends)
        # An empty destination still consumes its link syntax and title.
        if (end > start or text.startswith(')', start)) and (tail := INLINE_END.match(text, end)):
            if url:
                yield url
            position = tail.end()
            # Links disable earlier link openers. Image openers stay active.
            if opened_after is not None:
                link_count += 1


def relative_links(page, text):
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    for inline in _inline_blocks(text):
        for url in _link_urls(inline):
            parts = urlsplit(re.sub(ESCAPE, lambda match: match[0][1], url))
            if parts.scheme or parts.netloc or parts.path.startswith('/'):
                continue
            target = (page.parent/unquote(parts.path)).resolve() if parts.path else page
            yield url, target, unquote(parts.fragment)


def unavailable_links(root, page, text, selection):
    excluded = {fragment['path'] for group in selection.omitted for fragment in group.get('fragments', [])}
    if not selection.oxide or not selection.includes('devices/ind_spiral.json'):
        # These source files include material for later components.
        excluded.update({'devices/README.md', 'generators/symbols/README.md', 'models/passive/README.md',
                         'tech/layers.json', 'tech/rules.json', 'tech/hvt.json', 'tech/README.md'})
    if not selection.oxide:
        excluded.add('docs/guide/thick-oxide.md')

    errors = []
    for url, target, _ in relative_links(page, text):
        if target.is_dir():
            target = (target/'README.md').resolve()
        if not target.is_relative_to(root):
            errors.append(url)
            continue
        relative = target.relative_to(root).as_posix()
        if relative in excluded or not selection.includes(relative):
            errors.append(url)
    return errors
