from collections.abc import Callable
from importlib import import_module
from typing import Protocol, TypeVar, cast

_F = TypeVar("_F", bound=Callable[..., object])


class _AstrbotStar(Protocol):
    pass


class _AstrbotStarModule(Protocol):
    Star: type[_AstrbotStar]


class _AstrMessageEvent(Protocol):
    pass


class _Filter(Protocol):
    def command(self, name: str) -> Callable[[_F], _F]:
        raise NotImplementedError

    def on_astrbot_loaded(self) -> Callable[[_F], _F]:
        raise NotImplementedError


class _LlmTool(Protocol):
    def __call__(self, name: str) -> Callable[[_F], _F]:
        raise NotImplementedError


class _AstrbotApi(Protocol):
    llm_tool: _LlmTool


class _AstrbotEventModule(Protocol):
    AstrMessageEvent: type[_AstrMessageEvent]


api = cast(_AstrbotApi, import_module("astrbot.api"))
event_api = cast(_AstrbotEventModule, import_module("astrbot.api.event"))
star = cast(_AstrbotStarModule, import_module("astrbot.api.star"))
llm_tool = api.llm_tool
AstrMessageEvent = event_api.AstrMessageEvent
filter = cast(_Filter, import_module("astrbot.api.event.filter"))


class RuntimeFixturePlugin(star.Star):
    ready: bool
    loaded: bool

    async def initialize(self) -> None:
        self.ready = True

    @filter.command("runtime_fixture")
    async def runtime_fixture(self, event: AstrMessageEvent) -> None:
        return None

    @filter.on_astrbot_loaded()
    async def on_loaded(self) -> None:
        self.loaded = True

    @llm_tool("runtime_fixture_tool")
    async def runtime_fixture_tool(self, query: str) -> str:
        """Return the fixture query.

        Args:
            query(string): Fixture input.
        """
        return query

    async def terminate(self) -> None:
        self.ready = False
