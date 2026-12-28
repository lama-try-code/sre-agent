"""What the eval harness measures from outside triage(). Part of the harness: never imported by the assistant."""

import math
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import wraps
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import ToolMessage

from sre_agent import triage as triage_module

PERCENTILE_METHOD = "nearest rank: the smallest measured value that at least p% of the n values do not exceed; with n below 100, p99 is the maximum"


def percentiles(values: Iterable[float], *points: int) -> dict[str, float | None]:
    """With the sample size, as a p99 of a few values says little."""
    ordered = sorted(values)
    return {"n": len(ordered)} | {
        f"p{p}": ordered[math.ceil(p * len(ordered) / 100) - 1] if ordered else None for p in points or (50, 95, 99)}


class Meter(BaseCallbackHandler):
    """Counts and times what the agents ask of the model."""

    def __init__(self) -> None:
        self.asked = 0
        self.answers: dict[str, str] = {}  # by tool call: every model call sends the whole history again
        self.usage: list[Any] = []
        self.model_calls_s: list[float] = []
        self._started: dict[Any, float] = {}

    def on_chat_model_start(self, serialized: Any, messages: Any, *, run_id: Any = None, **kwargs: Any) -> None:
        self.answers.update({m.tool_call_id: str(m.content) for batch in messages for m in batch if isinstance(m, ToolMessage)})
        self._started[run_id] = time.perf_counter()

    def on_llm_end(self, response: Any, *, run_id: Any = None, **kwargs: Any) -> None:
        self._ended(run_id)
        message = response.generations[0][0].message
        self.usage.append(message.usage_metadata)
        # ask_* are the Supervisor's calls, counted as steps. shortcut: a tool it calls by mistake is counted here;
        # model_problems shows it. Tell the agents apart when that happens often.
        self.asked += sum(not c["name"].startswith("ask_") for c in message.tool_calls)

    def on_llm_error(self, error: BaseException, *, run_id: Any = None, **kwargs: Any) -> None:
        self._ended(run_id)
        self.usage.append(None)

    def _ended(self, run_id: Any) -> None:
        if (started := self._started.pop(run_id, None)) is not None:
            self.model_calls_s.append(round(time.perf_counter() - started, 3))

    def tool_calls(self) -> dict[str, int]:
        # a reply with only unknown tools is asked again and has no answer: it is in the report's model_problems
        return {"asked": self.asked, "failed": sum(a.startswith("Error:") for a in self.answers.values()),
                "repeated": sum(a.startswith("Already read") for a in self.answers.values())}

    def tokens(self) -> dict[str, int] | None:
        """None when any reply came without its usage: a sum of the others would be too low."""
        if not self.usage or not all(self.usage):
            return None
        return {"input": sum(u["input_tokens"] for u in self.usage), "output": sum(u["output_tokens"] for u in self.usage)}


@contextmanager
def timed_tools(calls: dict[str, list[float]]) -> Iterator[None]:
    """Seconds of every tool call, by tool name. triage() runs its tools itself, so no callback of the model sees
    them: they are timed where it gets them from."""
    originals = {name: getattr(triage_module, name) for name in ("build_infra_tools", "build_knowledge_tools")}

    def timed(name: str, func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        def call(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            try:
                return func(*args, **kwargs)
            finally:
                calls.setdefault(name, []).append(round(time.perf_counter() - started, 3))
        return call

    def timing(build: Callable[..., Any]) -> Callable[..., Any]:
        def build_timed(*args: Any, **kwargs: Any) -> Any:
            tools = build(*args, **kwargs)
            for t in tools:
                t.func = timed(t.name, t.func)
            return tools
        return build_timed

    try:
        for name, build in originals.items():
            setattr(triage_module, name, timing(build))
        yield
    finally:
        for name, build in originals.items():
            setattr(triage_module, name, build)
