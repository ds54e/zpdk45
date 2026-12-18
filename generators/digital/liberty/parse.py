"""Strict project-owned Liberty syntax reader."""
from dataclasses import dataclass, field
import re
import math
_LEX = (r'(?P<trivia>/\*.*?\*/|//[^\r\n]*|\\\r?\n)|"(?:\\.|[^"\\])*"|'
        r'[A-Za-z_][A-Za-z_0-9]*|%s(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|'
        r'(?P<invalid>/\*|["\\])|\S')
LEX = re.compile(_LEX % '[+-]?', re.DOTALL)  # exported: contiguous signed scalars stay one token
_PARSE_LEX = re.compile(_LEX % '', re.DOTALL)  # parse(): signs are standalone tokens


@dataclass
class Group:
    name: str
    args: tuple
    attrs: dict = field(default_factory=dict)
    groups: list = field(default_factory=list)

    def children(self, name):
        return [g for g in self.groups if g.name == name]


def unquote(value):
    if value.startswith('"') and value.endswith('"'):
        return re.sub(r'\\(?:\r?\n|(.))', lambda m: m[1] or '', value[1:-1])
    return value


ATOM = re.compile(r'["A-Za-z_\d]|\.\d')
NUMBER = re.compile(r'\.?\d')


def join_tokens(items, name=None):
    """Join (token, start, end) items; reject adjacent values lacking a separator."""
    for i, (tok, start, _) in enumerate(items[1:], 1):
        prev = items[i - 1]
        signed = (i > 1 and tok[0] != '"' and NUMBER.match(tok) and prev[0] in ('+', '-')
                  and start == prev[2] and prev[1] > items[i - 2][2] and ATOM.match(items[i - 2][0]))
        split_dot = ((prev[0] == '.' and tok[0] != '"' and NUMBER.match(tok))
                     or (tok == '.' and prev[0][0] != '"' and NUMBER.match(prev[0])))
        if signed or split_dot or (ATOM.match(prev[0]) and ATOM.match(tok)):
            raise ValueError('Missing Liberty separator between split tokens' + (f' in {name}' if name else ''))
    return unquote(''.join(item[0] for item in items))


def parse(text):
    tokens = (match for match in _PARSE_LEX.finditer(text) if match.lastgroup != 'trivia')

    def take(attribute=None, *, eof_ok=False):
        nonlocal span
        match = next(tokens, None)
        if match is None:
            if eof_ok:
                return None
            raise ValueError('Unexpected end of Liberty')
        if match.lastgroup == 'invalid':
            context = f' in attribute {attribute!r}' if attribute is not None and match[0] == '\\' else ''
            raise ValueError(f'Invalid Liberty token {match[0]!r}{context} at offset {match.start()}')
        span = match.span()
        return match[0]

    span = None

    def arguments():
        args, current = [], []
        while True:
            token = take()
            if token in (',', ')'):
                if current:
                    args.append(join_tokens(current))
                    current = []
                elif token == ',' or args:
                    raise ValueError('Empty Liberty argument')
                if token == ')':
                    return tuple(args)
            else:
                current.append((token, *span))

    def body(group, nested=False):
        while (name := take(eof_ok=True)) is not None:
            if name == '}':
                if not nested:
                    raise ValueError('Unexpected closing group')
                return group
            if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', name):
                raise ValueError('Invalid Liberty statement')
            marker = take()
            if marker == ':':
                values = []
                while (token := take(name)) != ';':
                    if token in ('{', '}'):
                        raise ValueError('Unterminated Liberty attribute')
                    values.append((token, *span))
                if not values or name in group.attrs:
                    raise ValueError('Empty or duplicate Liberty attribute: ' + name)
                group.attrs[name] = join_tokens(values, name)
            elif marker == '(':
                args = arguments()
                end = take()
                if end == '{':
                    group.groups.append(body(Group(name, args), nested=True))
                elif end == ';':
                    if name in group.attrs:
                        raise ValueError('Duplicate Liberty attribute: ' + name)
                    group.attrs[name] = args
                else:
                    raise ValueError('Invalid Liberty group or complex attribute')
            else:
                raise ValueError('Invalid Liberty statement separator')
        if nested:
            raise ValueError('Unterminated Liberty group')
        return group

    root = body(Group('root', ()))
    if len(root.groups) != 1 or root.groups[0].name != 'library' or root.attrs:
        raise ValueError('Expected exactly one Liberty library')
    return root.groups[0]


def numbers(value):
    if isinstance(value, tuple):
        value = ','.join(value)
    try:
        result = [float(v.strip()) for v in value.split(',')]
    except (ValueError, AttributeError):
        raise ValueError('Invalid numeric table data') from None
    if not result or not all(math.isfinite(v) for v in result):
        raise ValueError('Nonfinite or empty table data')
    return result

