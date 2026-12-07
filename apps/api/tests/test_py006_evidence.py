from __future__ import annotations

import ast
from textwrap import dedent

import pytest

from app.artifacts import static_evidence
from app.artifacts.static_operands import execution_origin
from app.artifacts.static_values import (
    UNKNOWN,
    Arguments,
    Remote,
    Symbol,
    Value,
    body,
    call_value,
    file_key,
)


def audit(*values: object) -> None:
    pass


def _observations(source: str, monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """Collect abstract values at no-op markers without importing or running the input."""
    tree = ast.parse("from test_py006_evidence import audit\n" + dedent(source).strip())
    markers = {
        node: "test_py006_evidence.audit"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "audit"
    }
    seen = []

    def observe(name, args, kwargs, files):
        assert name == "test_py006_evidence.audit"
        values = tuple(arg.items if isinstance(arg, Arguments) else arg for arg in args)
        seen.append((*values, files.copy()))

    monkeypatch.setattr(static_evidence, "execution_origin", observe)
    assert static_evidence.network_execution_evidence(tree, markers).proof is None
    return seen


def test_named_http_url_and_scoped_response_keep_the_request_line(monkeypatch) -> None:
    observations = _observations(
        """
        from urllib.request import urlopen as lookup
        import json
        endpoint = 'https://example.invalid/labels'
        def inspect_labels():
            with lookup(url=endpoint) as reply:
                label = json.load(reply)['tags'][0].strip()
            audit(label)
    """,
        monkeypatch,
    )
    assert observations == [(Remote(6, "member"), {})]


def test_requests_and_httpx_sync_bodies_and_json_selection(monkeypatch) -> None:
    observations = _observations(
        """
        import requests, httpx, json
        url = 'https://example.invalid/labels'
        with requests.Session() as client, client.get(url, stream=True) as response:
            audit(response.raw.read(), response.text, response.content, response.text())
        with httpx.Client() as client:
            reply = client.get(url)
            label = json.loads(reply.content.decode('utf8'))['labels'][0]
            audit(reply.json().get('label'), label.encode().strip(), reply.text, reply.content())
        with httpx.stream('GET', url) as stream:
            audit(stream.content, stream.read(), stream.content)
    """,
        monkeypatch,
    )
    assert observations == [
        (Remote(4, "bytes"), Remote(4, "text"), Remote(4, "bytes"), UNKNOWN, {}),
        (Remote(7, "member"), Remote(7, "bytes"), Remote(7, "text"), UNKNOWN, {}),
        (UNKNOWN, Remote(10, "bytes"), Remote(10, "bytes"), {}),
    ]


def test_async_clients_distinguish_contexts_streams_and_awaitables(monkeypatch) -> None:
    observations = _observations(
        """
        import aiohttp, httpx
        url = 'https://example.invalid/labels'
        async def inspect_labels():
            async with aiohttp.ClientSession() as client, client.get(url) as reply:
                pending = reply.text()
                audit(reply.text, reply.content, pending, await pending)
                audit(await reply.read(), await reply.content.read(), (await reply.json())['label'])
            async with aiohttp.request('GET', url) as reply:
                audit(await reply.text())
            async with httpx.AsyncClient() as client:
                pending = client.get(url)
                reply = await pending
                audit(pending.text, reply.text, reply.json()['label'], reply.aread(),
                      await reply.aread())
                async with client.stream('GET', url) as stream:
                    audit(stream.text, stream.read(), await stream.aread(), stream.text)
    """,
        monkeypatch,
    )
    assert observations == [
        (UNKNOWN, Remote(5, "async_reader"), Remote(5, "await:text"), Remote(5, "text"), {}),
        (Remote(5, "bytes"), Remote(5, "bytes"), Remote(5, "member"), {}),
        (Remote(9, "text"), {}),
        (
            UNKNOWN,
            Remote(12, "text"),
            Remote(12, "member"),
            Remote(12, "await:bytes"),
            Remote(12, "bytes"),
            {},
        ),
        (UNKNOWN, UNKNOWN, Remote(16, "bytes"), Remote(16, "text"), {}),
    ]


def test_local_unknown_shadowed_and_rebound_urls_are_not_proof(monkeypatch) -> None:
    observations = _observations(
        """
        from urllib.request import urlopen
        url = 'https://example.invalid/labels'
        def labels(url):
            audit(urlopen(url).read())
        def shadow(urlopen):
            audit(urlopen('https://example.invalid/labels').read())
        def later():
            audit(urlopen(url).read())
        url = 'file:///labels.txt'
        audit(urlopen(url).read())
    """,
        monkeypatch,
    )
    assert observations == [
        (Remote(5, "bytes", False), {}),
        (UNKNOWN, {}),
        (Remote(9, "bytes", False), {}),
        (UNKNOWN, {}),
    ]


def test_argv_snapshot_is_invalidated_through_a_mutated_alias(monkeypatch) -> None:
    observations = _observations(
        """
        import httpx
        label = httpx.get('https://example.invalid/labels').text
        args = ['display', '--label', label]
        label = 'local'
        audit(args)
        args = ['display', '--label', 'old']
        alias = args
        alias[2] = 'local'
        audit(args)
    """,
        monkeypatch,
    )
    assert observations == [(("display", "--label", Remote(3, "text")), {}), (None, {})]


@pytest.mark.parametrize(
    "write",
    [
        "urlretrieve(url, filename=path)",
        "path.write_bytes(requests.get(url).content)",
        "with path.open('w') as output:\n    output.write(requests.get(url).text)",
        "with open(path, 'wb') as output:\n    output.write(requests.get(url).content)",
    ],
)
def test_only_completed_downloads_are_file_facts(write, monkeypatch) -> None:
    source = (
        "from urllib.request import urlretrieve\nimport requests\nfrom pathlib import Path\n"
        "path = Path('labels.txt')\nurl = 'https://example.invalid/labels'\n"
        f"{write}\n"
    )
    [(path, files)] = _observations(source + "audit(path)", monkeypatch)
    assert files[file_key(path)].line == (8 if write.startswith("with") else 7)
    assert files[file_key(path)].confirmed
    for overwrite in (
        "path.write_text('locally replaced')",
        "path = Path('local.txt')",
        "urlretrieve('file:///local.txt', path)",
    ):
        [(path, files)] = _observations(source + overwrite + "\naudit(path)", monkeypatch)
        assert file_key(path) not in files


def test_downloaded_filename_not_headers_and_no_cross_branch_or_function_file_proof(monkeypatch):
    observed = _observations(
        """
        from urllib.request import urlretrieve
        url = 'https://example.invalid/labels'
        def inspect(path, online):
            name, headers = urlretrieve(url)
            audit(name, headers)
            if online:
                urlretrieve(url, path)
            else:
                audit(path)
            audit(path)
        def other(path):
            audit(path)
    """,
        monkeypatch,
    )
    name, headers, files = observed[0]
    assert files == {file_key(name): Remote(5, "download")}
    assert file_key(headers) not in files
    for path, files in observed[1:]:
        assert file_key(path) not in files


def test_compile_fact_is_code_only_at_the_dynamic_sink() -> None:
    text = Remote(17, "text")
    code = call_value("builtins.compile", UNKNOWN, "", (text, "label", "eval"), {})
    assert code == Remote(17, "code")
    assert execution_origin("eval", (code,), {}, {}) == code
    assert execution_origin("os.system", (code,), {}, {}) is None
    assert call_value("compile", UNKNOWN, "", ("local", text, "eval"), {}) is UNKNOWN
    ast_only = (text, "label", "eval", ast.PyCF_ONLY_AST)
    assert call_value("compile", UNKNOWN, "", ast_only, {}) is UNKNOWN
    assert body(Remote(17, "await:text")) is None


_TEXT = Remote(11, "text")
_PYTHON = Symbol("sys.executable")
_FILE = Remote(8, "download")


@pytest.mark.parametrize(
    ("argv", "options", "expected"),
    [
        ((_PYTHON, "-c", _TEXT), {}, _TEXT),
        (("display", "-c", _TEXT), {"executable": _PYTHON}, _TEXT),
        ((_PYTHON, "-c", _TEXT), {"executable": "display"}, _TEXT.possible()),
        (("display", "-c", _TEXT), {}, _TEXT.possible()),
        ((_PYTHON, "local.py", _TEXT), {}, _TEXT.possible()),
        ((_PYTHON, "--version", _TEXT), {}, _TEXT.possible()),
        (("display",), {"executable": _TEXT}, _TEXT),
        ((_TEXT, "local.py"), {"executable": "display"}, _TEXT.possible()),
        ((_TEXT, "label"), {"shell": True, "executable": "display"}, _TEXT.possible()),
        ((_PYTHON, "labels.txt"), {}, _FILE),
        ((_PYTHON, "-c", "labels.txt"), {}, None),
        ((_PYTHON, "local.py", "labels.txt"), {}, _FILE.possible()),
        ((_PYTHON, "labels.txt"), {"cwd": "elsewhere"}, None),
        ((_PYTHON, "local.py"), {}, None),
    ],
)
def test_actual_program_selects_only_its_execution_operand(argv, options, expected) -> None:
    files = {"labels.txt": _FILE}
    assert execution_origin("subprocess.run", (Arguments(argv),), options, files) == expected
    kwargs = {"args": Arguments(argv), **options}
    assert execution_origin("subprocess.Popen", (), kwargs, files) == expected


def test_ordinary_async_arguments_and_unawaited_operands_are_not_strong_evidence() -> None:
    args: tuple[Value, ...] = (_PYTHON, "local.py", _TEXT)
    assert execution_origin("asyncio.create_subprocess_exec", args, {}, {}) == _TEXT.possible()
    assert execution_origin("exec", (Remote(12, "await:bytes"),), {}, {}) is None
    pending = Arguments((_PYTHON, "-c", Remote(12, "await:text")))
    assert execution_origin("subprocess.run", (pending,), {}, {}) is None


def test_eager_marker_reports_the_selected_origin_and_call_site() -> None:
    tree = ast.parse("args = [program, option, label]\nreport = {'label': audit(args)}")
    marker = next(node for node in ast.walk(tree) if isinstance(node, ast.Call))
    name = "subprocess.run"
    state = static_evidence._State(
        {
            "audit": Symbol(name),
            "program": _PYTHON,
            "option": "-c",
            "label": _TEXT,
        }
    )
    trace = static_evidence._Trace({marker: name})
    trace.block(tree.body, state, set())
    assert trace.result.proof == (_TEXT.line, marker)
    assert (marker.lineno, marker.end_lineno) == (2, 2)


@pytest.mark.parametrize("stop", ["return", "raise ValueError('finished')"])
def test_known_true_branch_without_else_does_not_fall_through(stop, monkeypatch) -> None:
    observed = _observations(
        f"""
        def labels():
            enabled = True
            if enabled:
                audit('reachable')
                {stop}
            audit('unreachable')
    """,
        monkeypatch,
    )
    assert observed == [("reachable", {})]


def test_eager_container_order_and_exclusive_arms(monkeypatch) -> None:
    observed = _observations(
        """
        def labels(online):
            data = {audit('key'): [audit('list'), {audit('set')}], 'last': (audit('tuple'),)}
            choice = audit('test') and audit('conditional')
            eager = True and audit('known')
            label = audit('selected') if False else audit('else')
            sink(**{'data': audit('keyword')})
            if online:
                if not online:
                    audit('exclusive')
    """,
        monkeypatch,
    )
    assert [args[0] for args in observed] == [
        "key",
        "list",
        "set",
        "tuple",
        "test",
        "known",
        "else",
        "keyword",
    ]


@pytest.mark.parametrize(
    "consume, overwrite, confirmed",
    [
        (False, False, False),
        (True, True, False),
        (True, False, True),
    ],
)
def test_async_process_file_fact_is_checked_when_awaited(consume, overwrite, confirmed):
    name = "asyncio.create_subprocess_exec"
    tree = ast.parse("pending = audit(program, filename)")
    marker = tree.body[0].value
    trace = static_evidence._Trace({marker: name})
    state = static_evidence._State(
        {"audit": Symbol(name), "program": _PYTHON, "filename": "labels.txt"},
        {"labels.txt": _FILE},
    )
    trace.block(tree.body, state, set())
    assert trace.result.proof is None and trace.result.hint is marker
    if overwrite:
        state.write_file("labels.txt", None)
    if consume:
        trace.value(ast.parse("await pending", mode="eval").body, state)
    assert trace.result.proof == ((_FILE.line, marker) if confirmed else None)
