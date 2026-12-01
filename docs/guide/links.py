# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Resolve local Markdown links against the selected guide and kit."""
import re
from urllib.parse import unquote, urlsplit

FENCE = re.compile(
    r'^ {0,3}(?P<fence>(?P<marker>[`~])(?P=marker){2,})(?!(?P=marker))[^\n]*\n'
    r'.*?(?:^ {0,3}(?P=fence)(?P=marker)*[ \t]*(?=\n|\Z)|\Z)', re.M | re.S)
LINK = re.compile(
    r'\]\(\s*(?:<([^>\n]+)>|([^\s)]+))(?:\s+(?:"[^"\n]*"|\'[^\'\n]*\'))?\s*\)'
    r'|^ {0,3}\[[^\]\n]+\]:\s*(?:<([^>\n]+)>|(\S+))', re.M
)


def relative_links(page, text):
    for fields in LINK.findall(FENCE.sub('', text)):
        url = next(value for value in fields if value)
        parts = urlsplit(url)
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
