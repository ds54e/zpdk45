# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fail-closed source guard for concurrency settings in native checks."""
import ast
import shlex


# No check currently needs direct fan-out. Any exception must name a file and
# explain how its live children stay within the shared process limit.
FANOUT_EXCEPTIONS = {}
LIMIT_NAMES = {'max_workers', 'processes', 'jobs'}
BUDGET_SOURCES = {'checks.common.job_budget', 'checks.common.elastic_job_ceiling'}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
SCOPES = (*FUNCTIONS, ast.ClassDef, ast.Module)
LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp,
         ast.DictComp, ast.GeneratorExp)


def fixed_limits(source, filename=''):
    """Return lines whose concurrency setting lacks approved provenance.

    Values must come from checks.common.job_budget, checks.common.elastic_job_ceiling, a received parameter, or
    aliases of those values. Check the size passed into the test runner's
    pool helper as well as the executor itself. The check runner's thread
    limit and the library CLI's numeric-free cap preserve that provenance.
    Unknown expressions fail.
    Bindings are scoped and all writes are checked, including tuple unpacking,
    annotated assignments and assignment expressions.
    """
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def evaluation_children(node):
        if isinstance(node, ast.Assign):
            return (node.value, *node.targets)
        if isinstance(node, ast.AnnAssign):
            return (node.value, node.target, node.annotation)
        if isinstance(node, ast.NamedExpr):
            return (node.value, node.target)
        if isinstance(node, ast.Dict):
            return (part for pair in zip(node.keys, node.values) for part in pair)
        return ast.iter_child_nodes(node)

    # Visit children from last to first and the parent before its children.
    # Reversing that traversal gives the completion order of the operations.
    pending = [tree]
    reverse_order = []
    while pending:
        node = pending.pop()
        reverse_order.append(node)
        pending.extend(child for child in evaluation_children(node) if child is not None)
    sequence = {node: index for index, node in enumerate(reversed(reverse_order))}

    def scope(node):
        # Defaults, decorators and bases are evaluated in the enclosing scope.
        while node in parents:
            parent = parents[node]
            if isinstance(parent, ast.Lambda):
                if node is parent.body:
                    return parent
            elif isinstance(parent, SCOPES) and node in parent.body:
                return parent
            node = parent
        return None

    def outer(frame):
        return scope(frame) if frame is not tree else None

    global_names = {}
    nonlocal_names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            global_names.setdefault(scope(node), set()).update(node.names)
        elif isinstance(node, ast.Nonlocal):
            nonlocal_names.setdefault(scope(node), set()).update(node.names)

    def binding_scope(frame, name):
        return tree if name in global_names.get(frame, ()) else frame

    def binding_frames(frame, name):
        while frame is not None:
            frame = binding_scope(frame, name)
            if name not in nonlocal_names.get(frame, ()):
                yield frame
            frame = outer(frame)
            # Skip class namespaces when walking outward from a nested scope.
            while isinstance(frame, ast.ClassDef):
                frame = outer(frame)

    bindings = {}
    imports = {}
    nonlocal_imports = {}
    name_writes = {}
    parameters = {}
    parameter_defaults = {}
    cli_defaults = {}
    parsed_args = {}
    assigned_targets = {}
    references = {}
    generator_frames = set()

    def bind_import(frame, name, qualified_name, statement):
        key = (binding_scope(frame, name), name)
        imports.setdefault(key, []).append((qualified_name, statement))

    def straight_line_expression(frame, node):
        expression, parent = node, parents[node]
        while not isinstance(parent, ast.stmt):
            if (parent is frame or isinstance(parent, (*LOOPS, ast.comprehension))
                    or isinstance(parent, ast.BoolOp) and expression is not parent.values[0]
                    or isinstance(parent, ast.IfExp) and expression is not parent.test
                    or isinstance(parent, ast.Compare) and expression in parent.comparators[1:]):
                return False
            expression, parent = parent, parents[parent]
        return (parents.get(parent) is frame
                and isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Expr, ast.Return)))

    def record_name_write(frame, name, statement, value, *, point=None):
        if statement is not None and (parents.get(statement) is frame
                                      or isinstance(statement, ast.NamedExpr)
                                      and straight_line_expression(frame, statement)):
            name_writes.setdefault((frame, name), []).append((point or statement, value))

    def write_point(target, statement):
        # Augmented assignment evaluates the target first but stores last.
        return statement if isinstance(statement, ast.AugAssign) else target

    def bind(frame, target, value, statement=None):
        while isinstance(value, ast.NamedExpr):
            value = value.value
        assigned_targets[target] = value
        if isinstance(target, (ast.Tuple, ast.List)):
            values = value.elts if isinstance(value, (ast.Tuple, ast.List)) else [value] * len(target.elts)
            if len(values) != len(target.elts):
                values = [None] * len(target.elts)
            for item, expression in zip(target.elts, values):
                bind(frame, item, expression, statement)
        elif isinstance(target, ast.Name):
            bindings.setdefault((binding_scope(frame, target.id), target.id), []).append(value)
            if not isinstance(statement, ast.AnnAssign) or statement.value is not None:
                record_name_write(frame, target.id, statement, value, point=write_point(target, statement))
        elif isinstance(target, ast.Attribute):
            bindings.setdefault((frame, ast.unparse(target)), []).append(value)

    for node in ast.walk(tree):
        frame = scope(node)
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split('.')[0]
                bind_import(frame, alias.asname or root, alias.name if alias.asname else root, node)
        elif isinstance(node, ast.ImportFrom):
            prefix = '.' * node.level + (node.module + '.' if node.module else '')
            for alias in node.names:
                bind_import(frame, alias.asname or alias.name, prefix + alias.name, node)
        elif isinstance(node, ast.ClassDef):
            bindings.setdefault((binding_scope(frame, node.name), node.name), []).append(None)
            record_name_write(frame, node.name, node, None)
        elif isinstance(node, FUNCTIONS):
            if not isinstance(node, ast.Lambda):
                bindings.setdefault((binding_scope(frame, node.name), node.name), []).append(None)
                record_name_write(frame, node.name, node, None)
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            parameters[node] = {arg.arg for arg in (*args, node.args.vararg, node.args.kwarg) if arg is not None}
            positional = [*node.args.posonlyargs, *node.args.args]
            defaults = node.args.defaults
            defaults = list(zip(positional[-len(defaults):], defaults)) if defaults else []
            defaults += list(zip(node.args.kwonlyargs, node.args.kw_defaults))
            parameter_defaults.update(((node, arg.arg), value) for arg, value in defaults if value is not None)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                bind(frame, target, None if isinstance(node, ast.AugAssign) else node.value, node)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            references.setdefault(node.id, []).append(node)
        elif isinstance(node, (ast.Yield, ast.YieldFrom)):
            generator_frames.add(frame)

    # A loop target, with-target or other unrecognised write must not inherit
    # approval from a same-named parameter or an earlier assignment.
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Store):
            if node not in assigned_targets:
                bind(scope(node), node, None)

    def name_binding_frame(frame, name):
        return next((current for current in binding_frames(frame, name)
                     if (current, name) in bindings or (current, name) in imports
                     or name in parameters.get(current, ())), None)

    # Keep possible sources of nonlocal writes, with an unknown value to keep the
    # enclosing binding ineligible for pool approval.
    for frame, names in nonlocal_names.items():
        for name in names:
            local = (frame, name)
            if local not in bindings and local not in imports:
                continue
            current = name_binding_frame(frame, name)
            if current is not None:
                key = (current, name)
                bindings.setdefault(key, []).extend([None, *bindings.pop(local, ())])
                if local in imports:
                    nonlocal_imports.setdefault(key, []).extend(imports.pop(local))

    def qualified(node, frame):
        if isinstance(node, ast.Attribute):
            return qualified(node.value, frame) + '.' + node.attr
        if not isinstance(node, ast.Name):
            return ''
        for current in binding_frames(frame, node.id):
            if (current, node.id) in imports:
                return imports[current, node.id][-1][0]
        return node.id

    def last_write(writes, node):
        return max((write for write in reversed(writes) if sequence[write[0]] < sequence[node]),
                   key=lambda write: sequence[write[0]], default=(None, None))

    def straight_line_writes(frame, name, sources):
        writes = [(statement, qualified_name) for qualified_name, statement in sources
                  if parents.get(statement) is frame]
        writes.extend(name_writes.get((frame, name), ()))
        return writes

    def last_name_write(frame, node, sources):
        return last_write(straight_line_writes(frame, node.id, sources), node)

    def direct_calls(frame, entry):
        if not isinstance(entry, ast.FunctionDef) or entry.decorator_list or entry in generator_frames:
            return []
        calls = []
        function_imports = imports.get((frame, entry.name), ())
        for use in references.get(entry.name, ()):
            use_frame = scope(use)
            if name_binding_frame(use_frame, use.id) is not frame:
                continue
            call = parents[use]
            if (use_frame is not frame or not isinstance(call, ast.Call) or call.func is not use
                    or last_name_write(frame, use, function_imports)[0] is not entry):
                return []
            parent = parents[call]
            while parent is not frame and not isinstance(parent, LOOPS):
                parent = parents[parent]
            if parent is not frame:
                return []
            calls.append(call)
        return calls

    def final_name_write(frame, name, sources):
        # A compound statement could bypass a later write or change the cell.
        for statement in frame.body:
            if isinstance(statement, ast.Return):
                break
            if not isinstance(statement, (ast.Nonlocal, ast.Global, ast.Import, ast.ImportFrom,
                                          ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Expr, ast.Pass)):
                return (None, None)
        else:
            statement = frame
        return last_write(straight_line_writes(frame, name, sources), statement)

    def enclosing_writes(frame, name, nested, sources, local_imports):
        writes = straight_line_writes(frame, name, sources)
        entry = nested
        while outer(entry) is not frame:
            entry = outer(entry)
        calls = direct_calls(frame, entry)
        if calls:
            incoming = {last_write(writes, call) for call in calls}
            if entry is not nested:
                return incoming, True
            if len(incoming) == len(calls):
                return incoming, False
            # Calls with the same preceding write can inherit the final
            # binding left by an earlier call.
            final = final_name_write(nested, name, local_imports)
            if final[0] is None:
                return incoming, True
            incoming.add(final)
            return incoming, False
        # An indirect or looped call may repeat. Keep both the closure's
        # imports and enclosing writes that may reach the call.
        incoming = {last_write(writes, entry), *(write for write in writes if sequence[write[0]] > sequence[entry])}
        return incoming, True

    def written_sources(write, key, seen):
        point, value = write
        while isinstance(value, ast.Name):
            frame = scope(value)
            prior = last_name_write(frame, value, imports.get((frame, value.id), ()))
            if prior[0] is None:
                break
            point, value = prior
        if isinstance(value, str):
            return {(value, point)}
        if key in seen:
            return set()
        return imported_sources(value, scope(value), seen | {key}, for_arity=True)

    def imported_sources(node, frame, seen=frozenset(), *, possible=False, for_arity=False):
        expression = node
        prefixes = []
        while isinstance(node, ast.Attribute):
            prefixes.append(ast.unparse(node))
            node = node.value
        if not isinstance(node, ast.Name):
            return set()
        suffix = prefixes[0][len(node.id):] if prefixes else ''
        for current in binding_frames(frame, node.id):
            key = (current, node.id)
            sources = imports.get(key, ())
            nested_imports = nonlocal_imports.get(key, ())
            values = bindings.get(key, ())
            parameter = node.id in parameters.get(current, ())
            if for_arity and not suffix and nested_imports:
                local_imports = [(name, statement) for name, statement in nested_imports if scope(statement) is frame]
                if local_imports and all(parents.get(statement) is frame for _, statement in local_imports):
                    write = last_name_write(frame, node, local_imports)
                    if write[0] is not None:
                        return written_sources(write, key, seen)
                    writes, keep_local_imports = enclosing_writes(current, node.id, frame, sources, local_imports)
                    candidates = set(nested_imports)
                    if not keep_local_imports:
                        candidates.difference_update(local_imports)
                    candidates.update((name, statement) for name, statement in sources
                                      if parents.get(statement) is not current)
                    for write in writes:
                        candidates.update(written_sources(write, key, seen))
                    return candidates
                return set(nested_imports)
            if key in seen or (not possible and (parameter or any((current, p) in bindings for p in prefixes))):
                return set()
            if not (sources or values or nested_imports or parameter):
                continue
            if not possible and sources and values:
                return set()
            resolved = [imported_sources(value, scope(value), seen | {key},
                                         possible=possible, for_arity=for_arity) for value in values]
            if not possible and not all(resolved):
                return set()
            candidates = set(sources).union(nested_imports, *resolved)
            if not possible and len({name for name, _ in candidates}) != 1:
                return set()
            if for_arity and len(sources) > 1 and frame is tree and all(
                    parents.get(statement) is tree for _, statement in candidates):
                preceding = [source for source in candidates if sequence[source[1]] < sequence[node]]
                if preceding:
                    candidates = {max(preceding, key=lambda source: sequence[source[1]])}
            if for_arity and suffix:
                return {(name + suffix, expression) for name, _ in candidates}
            return {(name + suffix, statement) for name, statement in candidates}
        return set()

    # Attribute writes affect the imported module regardless of its local name.
    attribute_writes = set()
    module_writes = {}
    for target, value in assigned_targets.items():
        if not isinstance(target, ast.Attribute):
            continue
        frame = scope(target)
        for owner, _ in imported_sources(target.value, frame, possible=True):
            attribute_writes.add(owner + '.' + target.attr)

        # A straight-line module assignment to a known owner changes the value
        # that a later direct import captures.
        statement = parents[target]
        while isinstance(statement, (ast.Tuple, ast.List)):
            statement = parents[statement]
        if (parents.get(statement) is tree and isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign))
                and statement.value is not None):
            for owner, _ in imported_sources(target.value, frame):
                name = owner + '.' + target.attr
                module_writes.setdefault(name, []).append((write_point(target, statement), value))

    def module_has_budget_source(name, node):
        if name not in BUDGET_SOURCES:
            return False
        statement, value = last_write(module_writes.get(name, ()), node)
        return statement is None or restores_budget_source(value)

    def restores_budget_source(node):
        if isinstance(node, ast.Name):
            statement, value = last_name_write(tree, node, imports.get((tree, node.id), ()))
            if isinstance(value, str):
                return isinstance(statement, ast.ImportFrom) and module_has_budget_source(value, statement)
            return restores_budget_source(value)
        if isinstance(node, ast.Attribute):
            return any(module_has_budget_source(owner + '.' + node.attr, node)
                       for owner, _ in imported_sources(node.value, tree))
        return False

    def unmodified_budget_source(name):
        return name in BUDGET_SOURCES and name not in attribute_writes and 'checks.common' not in attribute_writes

    def imports_budget_source(node, frame):
        return any(unmodified_budget_source(name) for name, _ in imported_sources(node, frame))

    def captures_budget_source(name, statement):
        if isinstance(statement, ast.Attribute):
            return unmodified_budget_source(name)
        return isinstance(statement, ast.ImportFrom) and module_has_budget_source(name, statement)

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
            if imports_budget_source(node.func, frame):
                return not (node.args or node.keywords)
            # The scheduler separately tests this thread limit and its
            # process-slot accounting.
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
        for current in binding_frames(frame, key.partition('.')[0]):
            marker = (current, key)
            if marker in seen:
                # args.jobs = min(args.jobs, budget) refers to the parser's
                # budget-derived initial value on the right-hand side.
                return cli_value(node, current, seen)
            values = bindings.get(marker, [])
            if values:
                return all(approved(value, scope(value), seen | {marker}) for value in values)
            if isinstance(node, ast.Name) and key in parameters.get(current, set()):
                default = parameter_defaults.get((current, key))
                return (default is None or isinstance(default, ast.Constant) and default.value is None
                        or approved(default, outer(current), seen))
            if cli_value(node, current, seen):
                return True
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
        frame = scope(node)
        if node.args or node.keywords:
            # A direct import can keep the original function across later module writes.
            if imports_budget_source(node.func, frame) or any(
                    captures_budget_source(name, statement)
                    for name, statement in imported_sources(node.func, frame, for_arity=True)):
                found.add(node.lineno)
        name = qualified(node.func, frame)
        short = name.rsplit('.', 1)[-1]
        if short == 'collect_jobs':
            processes = node.args[2] if len(node.args) > 2 else None
            require(next((kw.value for kw in node.keywords if kw.arg == 'processes'), processes), node)
        elif short.endswith('Executor') or short in ('Pool', 'ThreadPool', 'batch'):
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
