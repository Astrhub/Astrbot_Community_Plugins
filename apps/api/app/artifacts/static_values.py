"""Bounded value facts for PY006; no plugin expressions are evaluated."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, replace
from pathlib import PurePosixPath


@dataclass(frozen=True, slots=True)
class Symbol:
    name: str


@dataclass(frozen=True, slots=True)
class Remote:
    line: int
    kind: str
    confirmed: bool = True

    def as_kind(self, kind: str) -> Remote:
        return replace(self, kind=kind)

    def possible(self) -> Remote:
        return replace(self, confirmed=False)


class Unknown:
    """A distinct binding whose runtime value is unknown."""


UNKNOWN = Unknown()
FileKey = str | Unknown


@dataclass(frozen=True, slots=True)
class PathValue:
    key: FileKey


@dataclass(frozen=True, slots=True)
class OutputFile:
    path: FileKey
    kind: str


@dataclass(frozen=True, slots=True)
class PendingRead:
    response: Remote


@dataclass(frozen=True, slots=True)
class PendingProcess:
    call: ast.Call
    name: str
    args: tuple[Value, ...]
    kwargs: dict[str, Value]


@dataclass(eq=False, slots=True)
class Arguments:
    items: tuple[Value, ...] | None
    mutable: bool = False


Value = (
    str
    | bytes
    | int
    | None
    | Symbol
    | Remote
    | Unknown
    | PathValue
    | OutputFile
    | PendingRead
    | PendingProcess
    | Arguments
)
MAX_ARGS = 32
MAX_LITERAL = 4096
_BODY = {"text", "bytes", "member"}


def body(value: Value) -> Remote | None:
    return value if isinstance(value, Remote) and value.kind in _BODY else None


def file_key(value: Value) -> FileKey | None:
    if isinstance(value, PathValue):
        return value.key
    if isinstance(value, str) and value:
        return str(PurePosixPath(value))
    if isinstance(value, Unknown) and value is not UNKNOWN:
        return value
    return None


_METHODS = ("request", "get", "post", "put", "patch", "delete", "head", "options")
HTTP_CLIENTS = {
    "requests.Session": "requests",
    "requests.sessions.Session": "requests",
    "requests.session": "requests",
    "httpx.Client": "httpx",
    "httpx.AsyncClient": "async_httpx",
    "aiohttp.ClientSession": "aiohttp",
}
_HTTP_RESULTS = {
    f"{owner}.{method}": kind
    for owner, kind in {
        "requests": "requests",
        "requests.api": "requests",
        "requests()": "requests",
        "httpx": "httpx",
        "httpx()": "httpx",
        "async_httpx()": "await:httpx",
        "aiohttp()": "aiohttp_request",
    }.items()
    for method in _METHODS
}
_HTTP_RESULTS.update(
    {
        "httpx.stream": "with:httpx_stream",
        "httpx().stream": "with:httpx_stream",
        "async_httpx().stream": "async_with:httpx_async_stream",
        "aiohttp.request": "async_with:aiohttp",
        "urllib.request.urlopen": "reader",
        "urllib.request.urlretrieve": "download",
    }
)
HTTP_OPERATIONS = frozenset(_HTTP_RESULTS)
_HTTP_URL = re.compile(r"^https?://[^/?#\s]+", re.I)
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)


def argument(args: tuple[Value, ...], kwargs: dict[str, Value], index: int, key: str) -> Value:
    return args[index] if index < len(args) else kwargs.get(key, UNKNOWN)


def http_result(
    name: str, args: tuple[Value, ...], kwargs: dict[str, Value], line: int
) -> Remote | None:
    kind = _HTTP_RESULTS[name]
    if kind == "requests" and kwargs.get("stream") is True:
        kind = "requests_stream"
    method = name.rsplit(".", 1)[1]
    index = 1 if method in {"request", "stream"} else 0
    if len(args) <= index and "url" not in kwargs:
        return None
    url = argument(args, kwargs, index, "url")
    if isinstance(url, str) and _HTTP_URL.match(url):
        return Remote(line, kind)
    if isinstance(url, str) and (_SCHEME.match(url) or name.startswith("urllib.")):
        return None
    # Unlike the HTTP clients, urllib also accepts dynamically supplied local file URLs.
    return Remote(line, kind, confirmed=not name.startswith("urllib."))


def entered(value: Value, asynchronous: bool) -> Value:
    if isinstance(value, OutputFile) and not asynchronous:
        return value
    if isinstance(value, Symbol):
        clients = {"async_httpx()", "aiohttp()"} if asynchronous else {"requests()", "httpx()"}
        return value if value.name in clients else UNKNOWN
    if isinstance(value, Remote):
        if asynchronous and value.kind in {"aiohttp_request", "aiohttp"}:
            return value.as_kind("aiohttp")
        if not asynchronous and value.kind in {"requests", "requests_stream", "reader"}:
            return value
        prefix = "async_with:" if asynchronous else "with:"
        if value.kind.startswith(prefix):
            return value.as_kind(value.kind.removeprefix(prefix))
    return UNKNOWN


def awaited(value: Value) -> Value:
    if isinstance(value, Remote):
        if value.kind == "aiohttp_request":
            return value.as_kind("aiohttp")
        if value.kind.startswith("await:"):
            return value.as_kind(value.kind.removeprefix("await:"))
    return UNKNOWN


def attribute(receiver: Value, name: str) -> Value:
    if isinstance(receiver, Symbol):
        if len(receiver.name) + len(name) < 128:
            return Symbol(f"{receiver.name}.{name}")
    if isinstance(receiver, Remote):
        if name in {"text", "content"} and receiver.kind in {
            "requests",
            "requests_stream",
            "httpx",
        }:
            return receiver.as_kind("text" if name == "text" else "bytes")
        if receiver.kind == "aiohttp" and name == "content":
            return receiver.as_kind("async_reader")
        if receiver.kind == "requests_stream" and name == "raw":
            return receiver.as_kind("reader")
    return UNKNOWN


_READS = {
    ("reader", "read"): "bytes",
    ("httpx", "read"): "bytes",
    ("httpx", "aread"): "await:bytes",
    ("httpx_stream", "read"): "bytes",
    ("requests_stream", "json"): "member",
    ("async_reader", "read"): "await:bytes",
    ("aiohttp", "read"): "await:bytes",
    ("aiohttp", "text"): "await:text",
    ("aiohttp", "json"): "await:member",
    ("requests", "json"): "member",
    ("httpx", "json"): "member",
}


def call_value(
    name: str, receiver: Value, method: str, args: tuple[Value, ...], kwargs: dict[str, Value]
) -> Value:
    first = args[0] if args else UNKNOWN
    if name in HTTP_CLIENTS:
        return Symbol(f"{HTTP_CLIENTS[name]}()")
    if name == "pathlib.Path" and (key := file_key(first)) is not None and len(args) == 1:
        return PathValue(key)
    if name in {"compile", "builtins.compile"}:
        source = body(argument(args, kwargs, 0, "source"))
        mode = argument(args, kwargs, 2, "mode")
        flags = argument(args, kwargs, 3, "flags") if len(args) > 3 or "flags" in kwargs else 0
        if source and mode in ("eval", "exec", "single") and flags == 0:
            return source.as_kind("code")
    if name in {"json.loads", "json.load"}:
        key = "s" if name == "json.loads" else "fp"
        source = argument(args, kwargs, 0, key)
        if isinstance(source, Remote) and not (kwargs.keys() - {key}):
            if name == "json.loads" and body(source):
                return source.as_kind("member")
            if name == "json.load" and source.kind == "reader":
                return source.as_kind("member")
    if source := body(first):
        encoding = len(args) > 1 or "encoding" in kwargs
        if name in {"str", "builtins.str"} and (source.kind != "bytes" or encoding):
            return source.as_kind("text")
        if name in {"bytes", "builtins.bytes"} and (source.kind != "text" or encoding):
            return source.as_kind("bytes")
    if not isinstance(receiver, Remote):
        return UNKNOWN
    if receiver.kind == "httpx_async_stream" and method == "aread" and not (args or kwargs):
        return PendingRead(receiver)
    kind = _READS.get((receiver.kind, method))
    if kind:
        if method == "json" and (kwargs.keys() - {"encoding", "content_type"}):
            return UNKNOWN
        return receiver.as_kind(kind)
    if receiver.kind == "member" and method == "get" and args:
        return receiver if len(args) == 1 or args[1] is None else receiver.possible()
    if body(receiver):
        if method == "decode" and receiver.kind in {"bytes", "member"}:
            return receiver.as_kind("text")
        if method == "encode" and receiver.kind in {"text", "member"}:
            return receiver.as_kind("bytes")
        if method in {"strip", "lstrip", "rstrip", "replace", "removeprefix", "removesuffix"}:
            return receiver
        if method in {"split", "rsplit", "splitlines"}:
            return receiver.as_kind("parts:" + receiver.kind)
    return UNKNOWN


def selected(value: Value, index: Value, *, sliced: bool = False) -> Value:
    if isinstance(value, Arguments) and value.items is not None and isinstance(index, int):
        if -len(value.items) <= index < len(value.items):
            return value.items[index]
    if isinstance(value, Remote):
        if value.kind.startswith("parts:") and not sliced:
            return value.as_kind(value.kind.removeprefix("parts:"))
        if value.kind == "member" or (sliced and body(value)) or value.kind == "text":
            return value
    return UNKNOWN
