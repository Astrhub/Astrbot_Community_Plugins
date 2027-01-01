from importlib import import_module
from typing import Protocol, cast


class _AstrbotStar(Protocol):
    pass


class _AstrbotStarModule(Protocol):
    Star: type[_AstrbotStar]


star = cast(_AstrbotStarModule, import_module("astrbot.api.star"))


class RuntimeInitializeFailurePlugin(star.Star):
    async def initialize(self) -> None:
        raise RuntimeError("runtime fixture initialize failure")
