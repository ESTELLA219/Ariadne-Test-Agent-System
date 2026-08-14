"""Shared Agent shells with workflow-specific strategies.

The public UI/API tools stay separate, while orchestration, job state and
service storage remain shared.  Strategies keep UI behavior stable and make a
future hybrid generator possible without introducing a second Agent runtime.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Protocol


class PlanningStrategy(Protocol):
    async def execute(self, **context: Any) -> Any: ...


class GenerationStrategy(Protocol):
    async def execute(self, **context: Any) -> Any: ...


class FailureAnalysisStrategy(Protocol):
    def execute(self, **context: Any) -> Any: ...


class Planner:
    def __init__(self, strategy: PlanningStrategy) -> None:
        self.strategy = strategy

    async def run(self, **context: Any) -> Any:
        return await self.strategy.execute(**context)


class Generator:
    def __init__(self, strategy: GenerationStrategy) -> None:
        self.strategy = strategy

    async def run(self, **context: Any) -> Any:
        return await self.strategy.execute(**context)


class FailureAnalyzer:
    def __init__(self, strategy: FailureAnalysisStrategy) -> None:
        self.strategy = strategy

    def analyze(self, **context: Any) -> Any:
        return self.strategy.execute(**context)


class UIPlanningStrategy:
    def __init__(self, callback: Callable[..., Awaitable[Any]]) -> None:
        self.callback = callback

    async def execute(self, **context: Any) -> Any:
        return await self.callback(**context)


class APIPlanningStrategy:
    async def execute(self, **context: Any) -> Any:
        from .api_planner import plan_api_tests

        return plan_api_tests(**context)


class UIGenerationStrategy:
    def __init__(self, callback: Callable[..., Awaitable[Any]]) -> None:
        self.callback = callback

    async def execute(self, **context: Any) -> Any:
        return await self.callback(**context)


class KarateGenerationStrategy:
    async def execute(self, **context: Any) -> Any:
        from .api_generator import generate_karate_test

        return generate_karate_test(**context)


class HybridGenerationStrategy:
    """Compose explicitly supplied Playwright UI and Karate generation callbacks."""

    def __init__(
        self,
        *,
        ui_callback: Callable[..., Awaitable[Any]],
        api_callback: Callable[..., Awaitable[Any]],
    ) -> None:
        self.ui_callback = ui_callback
        self.api_callback = api_callback

    async def execute(self, **context: Any) -> dict[str, Any]:
        ui_context = dict(context.get("ui_context") or {})
        api_context = dict(context.get("api_context") or {})
        return {
            "ui": await self.ui_callback(**ui_context),
            "api": await self.api_callback(**api_context),
        }


class UIFailureAnalysisStrategy:
    def __init__(self, callback: Callable[..., Any]) -> None:
        self.callback = callback

    def execute(self, **context: Any) -> Any:
        return self.callback(**context)


class APIFailureAnalysisStrategy:
    def execute(self, **context: Any) -> Any:
        from .api_failure_analyzer import analyze_api_failure

        return analyze_api_failure(**context)
