from importlib import import_module
from typing import Protocol, cast


class _AstrbotStar(Protocol):
    pass


class _AstrbotStarModule(Protocol):
    Star: type[_AstrbotStar]


star = cast(_AstrbotStarModule, import_module("astrbot.api.star"))


class RuntimeDependencyFixturePlugin(star.Star):
    pass
