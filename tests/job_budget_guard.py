# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fail-closed source guard for concurrency settings in native checks."""
import ast
import shlex


# No check currently needs direct fan-out. Any exception must name a file and
# explain how its live children stay within the shared process limit.
FANOUT_EXCEPTIONS = {}
LIMIT_NAMES = {'max_workers', 'processes', 'jobs'}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
SCOPES = (*FUNCTIONS, ast.ClassDef, ast.Module)
LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp,
         ast.DictComp, ast.GeneratorExp)


def fixed_limits(source, filename=''):
    """Return lines whose concurrency setting lacks approved provenance.

    Values must come from checks.common.job_budget, a received parameter, or
    aliases of those values. The complete runner's division and the library
    CLI's numeric-free cap preserve that provenance. Unknown expressions fail.
    Bindings are scoped and all writes are checked, including tuple unpacking,
    annotated assignments and assignment expressions.
    """
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def scope(node):
        node = parents.get(node)
        while node is not None and not isinstance(node, SCOPES):
            node = parents.get(node)
        return node

    def outer(frame):
        return scope(frame) if frame is not tree else None

    bindings = {}
    imports = {}
    parameters = {}
    parameter_defaults = {}
    cli_defaults = {}
    parsed_args = {}
    assigned_targets = set()

    def bind(frame, target, value):
        assigned_targets.add(target)
        if isinstance(target, (ast.Tuple, ast.List)):
            values = value.elts if isinstance(value, (ast.Tuple, ast.List)) else [value] * len(target.elts)
            if len(values) != len(target.elts):
                values = [None] * len(target.elts)
            for item, expression in zip(target.elts, values):
                bind(frame, item, expression)
        elif isinstance(target, (ast.Name, ast.Attribute)):
            bindings.setdefault((frame, ast.unparse(target)), []).append(value)

    for node in ast.walk(tree):
        frame = scope(node)
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports[frame, alias.asname or alias.name.split('.')[0]] = alias.name if alias.asname else alias.name.split('.')[0]
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imports[frame, alias.asname or alias.name] = f'{node.module}.{alias.name}'
        elif isinstance(node, FUNCTIONS):
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            parameters[node] = {arg.arg for arg in args}
            positional = [*node.args.posonlyargs, *node.args.args]
            defaults = list(zip(positional[-len(node.args.defaults):], node.args.defaults)) if node.args.defaults else []
            defaults += list(zip(node.args.kwonlyargs, node.args.kw_defaults))
            parameter_defaults.update(((node, arg.arg), value) for arg, value in defaults if value is not None)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                bind(frame, target, None if isinstance(node, ast.AugAssign) else node.value)

    # A loop target, with-target or other unrecognised write must not inherit
    # approval from a same-named parameter or an earlier assignment.
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Store):
            if node not in assigned_targets:
                bind(scope(node), node, None)

    def qualified(node, frame):
        if isinstance(node, ast.Attribute):
            return qualified(node.value, frame) + '.' + node.attr
        if not isinstance(node, ast.Name):
            return ''
        current = frame
        while current is not None:
            if (current, node.id) in imports:
                return imports[current, node.id]
            current = outer(current)
        return node.id

    for node in ast.walk(tree):
        frame = scope(node)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == 'add_argument' and any(
                    isinstance(arg, ast.Constant) and arg.value in ('--jobs', '-j') for arg in node.args):
                cli_defaults[frame, ast.unparse(node.func.value)] = next(
                    (kw.value for kw in node.keywords if kw.arg == 'default'), None)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            call = node.value
            if isinstance(call.func, ast.Attribute) and call.func.attr == 'parse_args':
                for target in node.targets:
                    parsed_args[frame, ast.unparse(target)] = ast.unparse(call.func.value)

    def approved(node, frame, seen=frozenset()):
        if node is None:
            return False
        # No numeric fallback, arithmetic, conditional or hidden literal is
        # permitted in a setting, even when another operand reads the budget.
        if any(isinstance(part, ast.Constant) and isinstance(part.value, (int, float, complex))
               for part in ast.walk(node)):
            return False
        if isinstance(node, ast.NamedExpr):
            return approved(node.value, frame, seen)
        if isinstance(node, ast.Call):
            name = qualified(node.func, frame)
            if name == 'checks.common.job_budget':
                return not node.args and not node.keywords
            # This is the already-tested scheduler splitter, not an exemption
            # for arbitrary functions returning a process count.
            if name == 'division' and filename == 'checks/run_all.py':
                return len(node.args) == 1 and not node.keywords and approved(node.args[0], frame, seen)
            if name in ('str', 'int') and len(node.args) == 1 and not node.keywords:
                return approved(node.args[0], frame, seen)
            if name == 'min' and len(node.args) == 2 and not node.keywords:
                return all(approved(arg, frame, seen) for arg in node.args)
            return False
        if not isinstance(node, (ast.Name, ast.Attribute)):
            return False
        key = ast.unparse(node)
        current = frame
        while current is not None:
            marker = (current, key)
            if marker in seen:
                # args.jobs = min(args.jobs, budget) refers to the parser's
                # budget-derived initial value on the right-hand side.
                return cli_value(node, current, seen)
            values = bindings.get(marker, [])
            if values:
                return all(approved(value, current, seen | {marker}) for value in values)
            if isinstance(node, ast.Name) and key in parameters.get(current, set()):
                default = parameter_defaults.get((current, key))
                return (default is None or isinstance(default, ast.Constant) and default.value is None
                        or approved(default, outer(current), seen))
            if cli_value(node, current, seen):
                return True
            current = outer(current)
        return False

    def cli_value(node, frame, seen):
        if not isinstance(node, ast.Attribute) or node.attr != 'jobs':
            return False
        parser = parsed_args.get((frame, ast.unparse(node.value)))
        return parser is not None and approved(cli_defaults.get((frame, parser)), frame, seen)

    found = set()

    def require(value, owner):
        if not approved(value, scope(owner)):
            found.add(owner.lineno)

    def argument_list(elements, owner):
        for index, element in enumerate(elements):
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                text = element.value
                if text in ('--jobs', '-j'):
                    require(elements[index + 1] if index + 1 < len(elements) else None, owner)
                elif text.startswith(('--jobs=', '-j')):
                    found.add(owner.lineno)
                elif 'make' in text.split():
                    words = shlex.split(text)
                    if len(words) > 1:
                        argument_list([ast.Constant(value=word) for word in words], owner)
            elif isinstance(element, ast.JoinedStr) and element.values:
                prefix = element.values[0]
                if isinstance(prefix, ast.Constant) and prefix.value.startswith(('--jobs=', '-j')):
                    if (prefix.value not in ('--jobs=', '-j') or len(element.values) != 2
                            or not isinstance(element.values[1], ast.FormattedValue)
                            or element.values[1].format_spec is not None):
                        found.add(owner.lineno)
                    else:
                        require(element.values[1].value, owner)

    for node in ast.walk(tree):
        if isinstance(node, FUNCTIONS):
            args = [*node.args.posonlyargs, *node.args.args]
            defaults = list(zip(args[-len(node.args.defaults):], node.args.defaults)) if node.args.defaults else []
            defaults += list(zip(node.args.kwonlyargs, node.args.kw_defaults))
            for arg, value in defaults:
                if arg.arg in LIMIT_NAMES and value is not None:
                    # None is the standalone runner's sentinel; its body must
                    # replace it with job_budget before constructing a pool.
                    if not (isinstance(value, ast.Constant) and value.value is None):
                        require(value, node)
        if isinstance(node, (ast.List, ast.Tuple)):
            argument_list(node.elts, node)
        if not isinstance(node, ast.Call):
            continue
        name = qualified(node.func, scope(node))
        short = name.rsplit('.', 1)[-1]
        if short.endswith('Executor') or short in ('Pool', 'ThreadPool', 'batch'):
            positional = node.args[1:2] if short == 'batch' else node.args[:1]
            limits = [*positional, *(kw.value for kw in node.keywords if kw.arg in LIMIT_NAMES)]
            if not limits:
                found.add(node.lineno)
            for value in limits:
                require(value, node)
        if short == 'add_argument' and any(
                isinstance(arg, ast.Constant) and arg.value in ('--jobs', '-j') for arg in node.args):
            require(next((kw.value for kw in node.keywords if kw.arg == 'default'), None), node)
        if name in ('threading.Thread', 'subprocess.Popen'):
            parent = parents.get(node)
            while parent is not None and not isinstance(parent, SCOPES):
                if isinstance(parent, LOOPS) and filename not in FANOUT_EXCEPTIONS:
                    found.add(node.lineno)
                    break
                parent = parents.get(parent)
        # A shell command can hide -j in one string rather than argv elements.
        if name in ('subprocess.run', 'subprocess.call', 'subprocess.check_call',
                    'subprocess.check_output', 'subprocess.Popen', 'os.system'):
            for arg in node.args[:1]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    argument_list([ast.Constant(value=word) for word in shlex.split(arg.value)], node)
    return sorted(found)
