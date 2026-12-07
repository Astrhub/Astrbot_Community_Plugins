"""Select PY006 execution operands from bounded argument facts."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from .static_values import (
    UNKNOWN,
    Arguments,
    FileKey,
    PathValue,
    Remote,
    Symbol,
    Value,
    argument,
    body,
    file_key,
)

INLINE_FLAGS = {
    **dict.fromkeys(("sh", "bash", "dash", "ash", "zsh", "python"), ("-c",)),
    **dict.fromkeys(("perl", "ruby"), ("-e",)),
    "node": ("-e", "--eval"),
    "cmd": ("/c", "/C"),
    **dict.fromkeys(("powershell", "pwsh"), ("-Command", "-command")),
}
CODE_FLAGS = frozenset(flag for flags in INLINE_FLAGS.values() for flag in flags)
_SHELL_APIS = {
    "os.system",
    "os.popen",
    "subprocess.getoutput",
    "subprocess.getstatusoutput",
    "asyncio.create_subprocess_shell",
}


def program_name(value: Value) -> str:
    if isinstance(value, Symbol) and value.name == "sys.executable":
        return "python"
    if isinstance(value, PathValue) and isinstance(value.key, str):
        value = value.key
    if not isinstance(value, str):
        return ""
    name = PurePosixPath(value.replace("\\", "/")).name.casefold().removesuffix(".exe")
    return "python" if re.fullmatch(r"python(?:[23](?:\.\d+)?)?", name) else name


def execution_origin(
    name: str, args: tuple[Value, ...], kwargs: dict[str, Value], files: dict[FileKey, Remote]
) -> Remote | None:
    if name in {"eval", "exec", "builtins.eval", "builtins.exec"}:
        source = args[0] if args else UNKNOWN
        if isinstance(source, Remote) and source.kind == "code":
            return source
        return body(source)

    if name in _SHELL_APIS:
        key = "command" if name == "os.system" else "cmd"
        command = argument(args, kwargs, 0, key)
        if name.startswith("subprocess.") and isinstance(command, Arguments):
            command = command.items[0] if command.items else UNKNOWN
        if name != "asyncio.create_subprocess_shell":
            return body(command)
        if isinstance(command, Arguments) or kwargs.get("shell", True) is False:
            return None
    elif name == "asyncio.create_subprocess_exec":
        if kwargs.get("shell", False) is True:
            return None
        command = Arguments(args or (kwargs.get("program", UNKNOWN),))
    else:
        command = argument(args, kwargs, 0, "args")

    argv = command.items if isinstance(command, Arguments) else (command,)
    if not argv:
        return None
    if name.startswith("subprocess."):
        override = args[2] if len(args) > 2 else kwargs.get("executable")
        shell = args[8] if len(args) > 8 else kwargs.get("shell", False)
        cwd = args[9] if len(args) > 9 else kwargs.get("cwd")
    else:
        override = kwargs.get("executable")
        shell = kwargs.get("shell", name == "asyncio.create_subprocess_shell")
        cwd = kwargs.get("cwd")

    def downloaded(value: Value) -> Remote | None:
        key = file_key(value)
        if key is None or (cwd is not None and not (isinstance(key, str) and key.startswith("/"))):
            return None
        return files.get(key)

    def executable_origin(value: Value) -> Remote | None:
        if source := body(value):
            return source
        if source := downloaded(value):
            path = value.key if isinstance(value, PathValue) else value
            # A bare executable name is searched on PATH, not opened like a script operand.
            return source if isinstance(path, str) and "/" in path else source.possible()
        return None

    chosen = executable_origin(override)
    if chosen and chosen.confirmed:
        return chosen
    if shell is True:
        # POSIX prepends the shell and -c; only the first original argument is its command.
        if origin := body(argv[0]):
            if override is None or "-c" in INLINE_FLAGS.get(program_name(override), ()):
                return origin
            return origin.possible()
        return None
    program = argv[0] if override is None else override
    identity = program_name(program)
    if shell is False:
        chosen = executable_origin(program)
        if chosen and chosen.confirmed:
            return chosen
        if identity in INLINE_FLAGS and len(argv) > 1:
            operand = argv[1]
            if len(argv) > 2 and operand in INLINE_FLAGS[identity]:
                return body(argv[2])
            if (
                identity in {"powershell", "pwsh"}
                and operand in ("-File", "-file")
                and len(argv) > 2
            ):
                return downloaded(argv[2])
            spelling = operand.key if isinstance(operand, PathValue) else operand
            if identity != "cmd" and not (isinstance(spelling, str) and spelling.startswith("-")):
                if script := downloaded(operand):
                    return script

    # An unrecognised invocation can carry data arguments, so co-occurrence is not proof.
    if chosen:
        return chosen
    for value in argv:
        if origin := body(value) or downloaded(value):
            return origin.possible()
    return None
