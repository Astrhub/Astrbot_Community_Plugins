from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class _Remote:
    line: int
    kind: str


_Facts = dict[str, str | _Remote]
_HTTP_METHODS = ("request", "get", "post", "put", "patch", "delete", "head", "options")
_HTTP_CLIENTS = {
    "requests.Session",
    "requests.sessions.Session",
    "httpx.Client",
    "httpx.AsyncClient",
}
_RESPONSE_CALLS = {
    f"{owner}.{method}"
    for owner in ("requests", "httpx", *(f"{client}()" for client in _HTTP_CLIENTS))
    for method in _HTTP_METHODS
}
HTTP_OPERATIONS = _RESPONSE_CALLS | {
    "urllib.request.urlopen",
    "urllib.request.urlretrieve",
    "aiohttp.request",
    *(f"aiohttp.ClientSession().{method}" for method in _HTTP_METHODS),
}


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


def _value(node: ast.expr | None, facts: _Facts, remaining: int = 32) -> str | _Remote | None:
    if not remaining:
        return None
    if isinstance(node, ast.Name):
        return facts.get(node.id)
    if isinstance(node, ast.Await):
        return _value(node.value, facts, remaining - 1)
    if isinstance(node, ast.Attribute):
        receiver = _value(node.value, facts, remaining - 1)
        if isinstance(receiver, str):
            return f"{receiver}.{node.attr}"
        if isinstance(receiver, _Remote) and receiver.kind == "response":
            if node.attr in {"text", "content"}:
                return _Remote(receiver.line, "body")
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute):
            receiver = _value(node.func.value, facts, remaining - 1)
            method = node.func.attr
            if isinstance(receiver, _Remote):
                if (receiver.kind, method) in {("stream", "read"), ("body", "decode")}:
                    return _Remote(receiver.line, "body")
                return None
            name = f"{receiver}.{method}" if isinstance(receiver, str) else None
        else:
            name = _value(node.func, facts, remaining - 1)
        if name in _HTTP_CLIENTS or name == "aiohttp.ClientSession":
            return f"{name}()"
        if name in _RESPONSE_CALLS:
            return _Remote(node.lineno, "response")
        if name == "urllib.request.urlopen" and node.args:
            url = node.args[0]
            if isinstance(url, ast.Constant) and isinstance(url.value, str):
                if url.value.lower().startswith(("https://", "http://")):
                    return _Remote(node.lineno, "stream")
    return None


def _bound_names(node: ast.AST) -> Iterator[str]:
    for child in ast.walk(node):
        if isinstance(child, (ast.Name, ast.Attribute, ast.Subscript)) and not isinstance(
            child.ctx, ast.Load
        ):
            yield from (name.id for name in ast.walk(child) if isinstance(name, ast.Name))
        elif isinstance(child, ast.arg):
            yield child.arg
        elif isinstance(child, (ast.Import, ast.ImportFrom)):
            yield from import_bindings(child)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield child.name
        elif isinstance(child, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and child.name:
            yield child.name
        elif isinstance(child, ast.MatchMapping) and child.rest:
            yield child.rest


def _suites(node: ast.AST) -> Iterator[list[ast.stmt]]:
    for _, items in ast.iter_fields(node):
        if isinstance(items, list) and items:
            if isinstance(items[0], ast.stmt):
                yield items
            elif isinstance(items[0], (ast.ExceptHandler, ast.match_case)):
                for item in items:
                    yield item.body


def _simple_step(stmt: ast.stmt) -> tuple[ast.expr, list[str]] | None:
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
    elif isinstance(stmt, ast.AnnAssign):
        targets = [stmt.target]
    elif isinstance(stmt, (ast.Expr, ast.Return)):
        targets = []
    else:
        return None
    names = [target.id for target in targets if isinstance(target, ast.Name)]
    if len(names) != len(targets) or stmt.value is None:
        return None
    scoped_nodes = (ast.Lambda, ast.comprehension, ast.NamedExpr)
    if any(isinstance(node, scoped_nodes) for node in ast.walk(stmt.value)):
        return None
    return stmt.value, names


def network_execution_evidence(
    tree: ast.Module, sinks: Mapping[ast.Call, tuple[str, ast.expr | None]]
) -> tuple[tuple[int, ast.Call] | None, bool]:
    """Trace execution operands and recognize HTTP operations on locally bound clients."""
    has_request = False

    def scan(
        block: list[ast.stmt], facts: _Facts, outer_class_imports: _Facts | None = None
    ) -> tuple[int, ast.Call] | None:
        nonlocal has_request
        for statement in block:
            if isinstance(statement, (ast.Break, ast.Continue, ast.Raise)):
                break
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                if any(item.name == "*" for item in statement.names):
                    facts.clear()
                facts.update(import_bindings(statement))
                continue
            step = _simple_step(statement)
            if step is not None:
                value, names = step
                for node in ast.walk(value):
                    if not isinstance(node, ast.Call):
                        continue
                    target = _value(node.func, facts)
                    if target in HTTP_OPERATIONS:
                        has_request = True
                    if node not in sinks:
                        continue
                    name, operand = sinks[node]
                    if target != name:
                        continue
                    origin = _value(operand, facts)
                    if isinstance(origin, _Remote) and origin.kind == "body":
                        return origin.line, node
                if isinstance(statement, ast.Return):
                    break
                result = _value(value, facts) if names else None
                for name in names:
                    if result is None:
                        facts.pop(name, None)
                    else:
                        facts[name] = result
                continue

            if isinstance(statement, ast.Return):
                break
            definition = isinstance(
                statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
            if definition:
                # Methods close over the enclosing function or module, not the class namespace.
                enclosing = facts if outer_class_imports is None else outer_class_imports
                child_facts: _Facts = {k: v for k, v in enclosing.items() if isinstance(v, str)}
            else:
                child_facts = facts.copy()
            for name in _bound_names(statement):
                child_facts.pop(name, None)
            class_imports = outer_class_imports if not definition else None
            if isinstance(statement, ast.ClassDef):
                class_imports = child_facts
            body_facts = child_facts.copy()
            if isinstance(statement, (ast.With, ast.AsyncWith)):
                for item in statement.items:
                    target = item.context_expr
                    if (
                        isinstance(target, ast.Call)
                        and _value(target.func, facts) in HTTP_OPERATIONS
                    ):
                        has_request = True
                    if isinstance(item.optional_vars, ast.Name):
                        client = _value(target, facts)
                        if isinstance(client, str) and client.endswith("()"):
                            body_facts[item.optional_vars.id] = client
            for suite in _suites(statement):
                if evidence := scan(suite, body_facts.copy(), class_imports):
                    return evidence
            if definition:
                facts.pop(statement.name, None)
            else:
                facts = child_facts
        return None

    proof = scan(tree.body, {"exec": "exec", "eval": "eval"})
    return proof, has_request
