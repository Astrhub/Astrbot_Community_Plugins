from importlib import import_module
from typing import Protocol, cast


class _AstrbotStar(Protocol):
    pass


class _AstrbotStarModule(Protocol):
    Star: type[_AstrbotStar]


star = cast(_AstrbotStarModule, import_module("astrbot.api.star"))


class RuntimeTerminationFailurePlugin(star.Star):
    async def terminate(self) -> None:
        raise RuntimeError("runtime fixture termination failure")
