"""Strict project-owned Liberty syntax reader."""
from dataclasses import dataclass, field
import re
import math
LEX = re.compile(r'/\*.*?\*/|//[^\r\n]*|\\\r?\n|"(?:\\.|[^"\\])*"|'
                 r'[A-Za-z_][A-Za-z_0-9]*|[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|\S', re.DOTALL)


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


def parse(text):
    tokens = [m.group() for m in LEX.finditer(text)
              if not m.group().startswith(('/*', '//', '\\'))]
    index = 0

    def take():
        nonlocal index
        if index == len(tokens):
            raise ValueError('Unexpected end of Liberty')
        value = tokens[index]
        index += 1
        return value

    def arguments():
        args, current = [], []
        while True:
            token = take()
            if token in (',', ')'):
                if current:
                    args.append(unquote(''.join(current)))
                    current = []
                elif token == ',':
                    raise ValueError('Empty Liberty argument')
                if token == ')':
                    return tuple(args)
            else:
                current.append(token)

    def body(group, nested=False):
        while index < len(tokens):
            name = take()
            if name == '}':
                if not nested:
                    raise ValueError('Unexpected closing group')
                return group
            if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', name):
                raise ValueError('Invalid Liberty statement')
            marker = take()
            if marker == ':':
                values = []
                while (token := take()) != ';':
                    if token in ('{', '}'):
                        raise ValueError('Unterminated Liberty attribute')
                    values.append(token)
                if not values or name in group.attrs:
                    raise ValueError('Empty or duplicate Liberty attribute: ' + name)
                group.attrs[name] = unquote(''.join(values))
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

