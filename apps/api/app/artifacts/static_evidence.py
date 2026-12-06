from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

from .static_operands import execution_origin
from .static_values import (
    HTTP_OPERATIONS,
    MAX_ARGS,
    MAX_LITERAL,
    UNKNOWN,
    Arguments,
    FileKey,
    OutputFile,
    PathValue,
    PendingProcess,
    PendingRead,
    Remote,
    Symbol,
    Unknown,
    Value,
    argument,
    attribute,
    awaited,
    body,
    call_value,
    entered,
    file_key,
    http_result,
    selected,
)

_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_MAX_NODES = 20_000
_MAX_BINDINGS = 512
_MAX_DEPTH = 32


def import_bindings(node: ast.Import | ast.ImportFrom) -> dict[str, str]:
    if isinstance(node, ast.Import):
        bindings = {}
        for item in node.names:
            root = item.name.split(".", 1)[0]
            bindings[item.asname or root] = item.name if item.asname else root
        return bindings
    prefix = "." * node.level + (node.module or "")
    return {
        item.asname or item.name: f"{prefix}.{item.name}" for item in node.names if item.name != "*"
    }


def _bound_names(nodes: list[ast.AST]) -> Iterator[str]:
    stack = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, _DEFINITIONS):
            yield node.name
            continue
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            yield node.id
        elif isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(
            node.ctx, (ast.Store, ast.Del)
        ):
            yield from (child.id for child in ast.walk(node.value) if isinstance(child, ast.Name))
        elif isinstance(node, ast.arg):
            yield node.arg
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            yield from import_bindings(node)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            yield node.name
        elif isinstance(node, ast.MatchMapping) and node.rest:
            yield node.rest
        stack.extend(ast.iter_child_nodes(node))


def _suites(node: ast.stmt) -> Iterator[list[ast.stmt]]:
    for _, items in ast.iter_fields(node):
        if isinstance(items, list) and items:
            if isinstance(items[0], ast.stmt):
                yield items
            elif isinstance(items[0], (ast.ExceptHandler, ast.match_case)):
                for item in items:
                    yield item.body


@dataclass(slots=True)
class Evidence:
    proof: tuple[int, ast.Call] | None = None
    hint: ast.Call | None = None
    has_request: bool = False
    limited: bool = False


@dataclass(slots=True)
class _State:
    names: dict[str, Value]
    files: dict[FileKey, Remote] = field(default_factory=dict)
    guards: dict[str, bool] = field(default_factory=dict)
    closing_write: tuple[ast.expr, OutputFile] | None = None

    def branch(self) -> _State:
        return _State(self.names.copy(), self.files.copy(), self.guards.copy())

    def forget(self, name: str) -> None:
        self.guards.pop(name, None)
        previous = self.names.pop(name, None)
        self.invalidate(previous)

    def invalidate(self, value: Value) -> None:
        if isinstance(value, Arguments) and value.mutable:
            value.items = None
        if isinstance(value, Remote) and value.kind == "member":
            for alias in [k for k, v in self.names.items() if v is value]:
                del self.names[alias]

    def buffered(self, response: Remote, kind: str) -> None:
        for name, value in self.names.items():
            if value is response:
                self.names[name] = response.as_kind(kind)

    def write_file(self, path: Value, origin: Remote | None) -> None:
        # Without filesystem access, two different path expressions may denote the same file.
        self.files.clear()
        key = file_key(path)
        if key is not None and origin is not None:
            self.files[key] = origin


class _Limit(Exception):
    pass


class _Trace:
    def __init__(self, sinks: Mapping[ast.Call, str]) -> None:
        self.sinks = sinks
        self.result = Evidence()
        self.rebound: set[str] = set()

    def items(self, nodes: list[ast.expr], state: _State, depth: int) -> tuple[Value, ...] | None:
        values = []
        complete = True
        for node in nodes:
            if isinstance(node, ast.Starred):
                sequence = self.value(node.value, state, depth)
                if isinstance(sequence, Arguments) and sequence.items is not None:
                    values.extend(sequence.items)
                else:
                    complete = False
            else:
                values.append(self.value(node, state, depth))
            if len(values) > MAX_ARGS:
                raise _Limit
        return tuple(values) if complete else None

    def value(self, node: ast.expr | None, state: _State, depth: int = 0) -> Value:
        if depth > _MAX_DEPTH:
            raise _Limit

        def read(child: ast.expr) -> Value:
            return self.value(child, state, depth + 1)

        if isinstance(node, ast.Name):
            return state.names.get(node.id, UNKNOWN)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (str, bytes)) and len(node.value) <= MAX_LITERAL:
                return node.value
            if isinstance(node.value, int) or node.value is None:
                return node.value
        if isinstance(node, ast.Attribute):
            receiver = read(node.value)
            result = attribute(receiver, node.attr)
            if isinstance(receiver, Remote) and receiver.kind == "requests_stream" and body(result):
                state.buffered(receiver, "requests")
            return result
        if isinstance(node, ast.Await):
            value = read(node.value)
            if isinstance(value, PendingRead):
                state.buffered(value.response, "httpx")
                return value.response.as_kind("bytes")
            if isinstance(value, PendingProcess):
                origin = execution_origin(value.name, value.args, value.kwargs, state.files)
                if origin:
                    self.record(origin, value.call)
                state.files.clear()
                return UNKNOWN
            return awaited(value)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            if len(node.elts) <= MAX_ARGS and not isinstance(node, ast.Set):
                items = self.items(node.elts, state, depth + 1)
                return Arguments(items, mutable=isinstance(node, ast.List))
            if len(node.elts) > MAX_ARGS:
                self.result.limited = True
            for element in node.elts:
                read(element)
            return UNKNOWN
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if key is not None:
                    read(key)
                read(value)
            return UNKNOWN
        if isinstance(node, (ast.JoinedStr, ast.FormattedValue, ast.UnaryOp, ast.Slice)):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    read(child)
            return UNKNOWN
        if isinstance(node, ast.BoolOp):
            for index, expr in enumerate(node.values):
                value = read(expr)
                if index == len(node.values) - 1:
                    return value
                if not isinstance(value, (str, bytes, int)) and value is not None:
                    break
                if bool(value) == isinstance(node.op, ast.Or):
                    return value
        if isinstance(node, ast.IfExp):
            test = read(node.test)
            if isinstance(test, (str, bytes, int)) or test is None:
                return read(node.body if test else node.orelse)
        if isinstance(node, ast.Compare):
            read(node.left)
            read(node.comparators[0])
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            read(node.generators[0].iter)
        if isinstance(node, ast.NamedExpr):
            value = read(node.value)
            self.bind(node.target, value, state)
            return value
        if isinstance(node, ast.Subscript):
            return selected(
                read(node.value), read(node.slice), sliced=isinstance(node.slice, ast.Slice)
            )
        if isinstance(node, ast.BinOp):
            left, right = read(node.left), read(node.right)
            if not isinstance(node.op, ast.Add):
                return UNKNOWN
            if isinstance(left, str) and isinstance(right, str):
                return left + right if len(left) + len(right) <= MAX_LITERAL else UNKNOWN
            for source, other in ((body(left), right), (body(right), left)):
                if source and (body(other) or isinstance(other, (str, bytes))):
                    if not (
                        (isinstance(other, str) and source.kind == "bytes")
                        or (isinstance(other, bytes) and source.kind == "text")
                    ):
                        return source
        if isinstance(node, ast.Call):
            if len(node.args) + len(node.keywords) > MAX_ARGS:
                raise _Limit
            receiver: Value = UNKNOWN
            method = ""
            if isinstance(node.func, ast.Attribute):
                receiver, method = read(node.func.value), node.func.attr
                target = attribute(receiver, method)
            else:
                target = read(node.func)
            args = self.items(node.args, state, depth + 1)
            kwargs = {}
            for keyword in node.keywords:
                value = read(keyword.value)
                if keyword.arg is not None:
                    kwargs[keyword.arg] = value
            if args is not None and len(kwargs) == len(node.keywords):
                name = target.name if isinstance(target, Symbol) else ""
                return self.call(node, state, name, receiver, method, args, kwargs)
        if node is not None and not isinstance(node, ast.Constant):
            # Unmodelled expressions may have side effects or conditional evaluation order.
            for name in _bound_names([node]):
                state.forget(name)
            for child in ast.walk(node):
                if isinstance(child, ast.Name):
                    state.invalidate(state.names.get(child.id))
            state.files.clear()
        return UNKNOWN

    def record(self, origin: Remote, node: ast.Call) -> None:
        if origin.confirmed and self.result.proof is None:
            self.result.proof = origin.line, node
        elif self.result.hint is None:
            self.result.hint = node

    def call(
        self,
        node: ast.Call,
        state: _State,
        name: str,
        receiver: Value,
        method: str,
        args: tuple[Value, ...],
        kwargs: dict[str, Value],
    ) -> Value:
        if name and name == self.sinks.get(node):
            origin = execution_origin(name, args, kwargs, state.files)
            if name.startswith("asyncio.create_subprocess_"):
                if origin:
                    self.record(origin.possible(), node)
                return PendingProcess(node, name, args, kwargs)
            if origin:
                self.record(origin, node)
        if name in HTTP_OPERATIONS:
            source = http_result(name, args, kwargs, node.lineno)
            self.result.has_request |= source is not None
            if name == "urllib.request.urlretrieve":
                path = argument(args, kwargs, 1, "filename")
                if path is None or (len(args) < 2 and "filename" not in kwargs):
                    path = Unknown()
                state.write_file(path, source)
                return Arguments((path, UNKNOWN))
            return source or UNKNOWN
        is_path_open = isinstance(receiver, PathValue) and method == "open"
        if is_path_open or name in {"open", "builtins.open", "io.open"}:
            path = receiver if is_path_open else argument(args, kwargs, 0, "file")
            mode = argument(args, kwargs, 0 if is_path_open else 1, "mode")
            key = file_key(path)
            state.write_file(path, None)
            writable = mode in ("w", "wb", "wt", "x", "xb", "xt")
            if writable and key is not None and "opener" not in kwargs and len(args) < 8:
                return OutputFile(key, "bytes" if "b" in mode else "text")
            return UNKNOWN
        if isinstance(receiver, OutputFile) and method == "write":
            source = body(args[0]) if len(args) == 1 and not kwargs else None
            closing = state.closing_write
            if not (
                closing
                and closing[0] is node
                and closing[1] is receiver
                and source
                and source.kind in {receiver.kind, "member"}
            ):
                source = None
            state.write_file(receiver.path, source)
            return UNKNOWN
        if isinstance(receiver, PathValue) and method in {"write_bytes", "write_text"}:
            source = body(argument(args, kwargs, 0, "data"))
            expected = "bytes" if method == "write_bytes" else "text"
            state.write_file(
                receiver, source if source and source.kind in {expected, "member"} else None
            )
            return UNKNOWN
        result = call_value(name, receiver, method, args, kwargs)
        if isinstance(receiver, Remote) and isinstance(result, Remote):
            if receiver.kind == "httpx_stream" and method == "read":
                state.buffered(receiver, "httpx")
            elif receiver.kind == "requests_stream" and method == "json":
                state.buffered(receiver, "requests")
        if result is UNKNOWN:
            state.files.clear()
            for value in (receiver, *args, *kwargs.values()):
                state.invalidate(value)
            for rebound in state.names.keys() & self.rebound:
                state.forget(rebound)
        return result

    def bind(self, target: ast.expr, value: Value, state: _State) -> None:
        if isinstance(target, ast.Name):
            state.guards.pop(target.id, None)
            state.names[target.id] = Unknown() if value is UNKNOWN else value
        elif (
            isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, Arguments)
            and value.items is not None
            and len(target.elts) == len(value.items)
        ):
            for item, part in zip(target.elts, value.items, strict=True):
                self.bind(item, part, state)
        else:
            for name in _bound_names([target]):
                state.forget(name)
            state.files.clear()

    def block(
        self,
        block: list[ast.stmt],
        state: _State,
        unstable: set[str],
        depth: int = 0,
        class_outer: dict[str, Value] | None = None,
    ) -> bool:
        for stmt in block:
            if self.result.proof:
                return False
            if depth > _MAX_DEPTH or len(state.names) + len(state.files) > _MAX_BINDINGS:
                raise _Limit
            if isinstance(stmt, (ast.Break, ast.Continue, ast.Raise)):
                return False
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                if any(item.name == "*" for item in stmt.names):
                    state.names.clear()
                for local, symbol in import_bindings(stmt).items():
                    state.guards.pop(local, None)
                    state.names[local] = Symbol(symbol)
            elif isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return)):
                value = self.value(stmt.value, state)
                if isinstance(stmt, ast.Return):
                    return False
                if isinstance(stmt, ast.Assign):
                    for target in stmt.targets:
                        self.bind(target, value, state)
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    self.bind(stmt.target, value, state)
            elif isinstance(stmt, _DEFINITIONS):
                enclosing = class_outer if class_outer is not None else state.names
                captured = {
                    k: v
                    for k, v in enclosing.items()
                    if k not in unstable
                    and k not in self.rebound
                    and (isinstance(v, str) or isinstance(v, Symbol) and not v.name.endswith("()"))
                }
                writes = Counter(_bound_names(stmt.body))
                local = {k: v for k, v in captured.items() if k not in writes and k != stmt.name}
                if not isinstance(stmt, ast.ClassDef):
                    local.update({k: Unknown() for k in _bound_names([stmt.args])})
                self.block(
                    stmt.body,
                    _State(local),
                    {k for k, n in writes.items() if n > 1},
                    depth + 1,
                    captured if isinstance(stmt, ast.ClassDef) else None,
                )
                state.forget(stmt.name)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                handles = []
                known_contexts = True
                outputs = []
                for item in stmt.items:
                    context = self.value(item.context_expr, state)
                    value = entered(context, isinstance(stmt, ast.AsyncWith))
                    known_contexts &= value is not UNKNOWN
                    if isinstance(value, OutputFile):
                        outputs.append(value)
                    if item.optional_vars:
                        self.bind(item.optional_vars, value, state)
                        handles.extend(_bound_names([item.optional_vars]))
                # A single write in a known context finishes before the script file is used.
                state.closing_write = None
                if (
                    known_contexts
                    and len(outputs) == 1
                    and len(stmt.body) == 1
                    and isinstance(stmt.body[0], ast.Expr)
                ):
                    state.closing_write = stmt.body[0].value, outputs[0]
                continues = self.block(stmt.body, state, unstable, depth + 1, class_outer)
                state.closing_write = None
                if not continues:
                    return False
                if not known_contexts:
                    handles.extend(_bound_names(stmt.body))
                    state.files.clear()
                for name in handles:
                    state.forget(name)
            else:
                writes = set(_bound_names([stmt]))
                if isinstance(stmt, ast.If):
                    test = stmt.test
                    negated = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
                    condition = test.operand if negated else test
                    guard = condition.id if isinstance(condition, ast.Name) else None
                    value = self.value(condition, state)
                    truth = state.guards.get(guard) if guard else None
                    if isinstance(value, (str, bytes, int)) or value is None:
                        truth = bool(value)
                    if truth is not None:
                        suite = stmt.body if truth != negated else stmt.orelse
                        if not self.block(suite, state, unstable, depth + 1, class_outer):
                            return False
                        continue
                    continues = False
                    for positive, suite in ((True, stmt.body), (False, stmt.orelse)):
                        branch = state.branch()
                        if guard:
                            branch.guards[guard] = positive != negated
                        if self.block(suite, branch, unstable, depth + 1, class_outer):
                            continues = True
                    if not continues:
                        return False
                else:
                    for name in writes:
                        state.forget(name)
                    state.files.clear()
                    for suite in _suites(stmt):
                        self.block(suite, state.branch(), unstable, depth + 1, class_outer)
                for name in writes:
                    state.forget(name)
                state.files.clear()
        return True


def network_execution_evidence(tree: ast.Module, sinks: Mapping[ast.Call, str]) -> Evidence:
    """Trace only scoped facts, retaining the original HTTP and execution line numbers."""
    trace = _Trace(sinks)
    for count, node in enumerate(ast.walk(tree), 1):
        if count > _MAX_NODES:
            return Evidence(limited=True)
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            trace.rebound.update(node.names)
    writes = Counter(_bound_names(tree.body))
    names = {k: Symbol(k) for k in ("exec", "eval", "compile", "bytes", "str", "open")}
    try:
        trace.block(tree.body, _State(names), {k for k, n in writes.items() if n > 1})
    except _Limit:
        trace.result.limited = True
    return trace.result
