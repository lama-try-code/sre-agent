"""What the eval measures from outside triage(): percentiles, and how long each model and tool call took."""

import re
from pathlib import Path
from uuid import uuid4

import pytest
from fake_model import FixtureAdapter
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tools import StructuredTool

from sre_agent import measure
from sre_agent import triage as triage_module


@pytest.mark.parametrize(("values", "expected"), [
    ([], {"n": 0, "p50": None, "p95": None, "p99": None}),
    ([7.0], {"n": 1, "p50": 7.0, "p95": 7.0, "p99": 7.0}),
    ([4, 1, 3, 2], {"n": 4, "p50": 2, "p95": 4, "p99": 4}),
    (range(1, 101), {"n": 100, "p50": 50, "p95": 95, "p99": 99}),
    (range(1, 301), {"n": 300, "p50": 150, "p95": 285, "p99": 297}),
])
def test_a_percentile_is_a_value_that_was_measured(values, expected):
    assert measure.percentiles(values) == expected


def test_only_the_percentiles_asked_for_are_given():
    assert measure.percentiles([1, 2], 50, 95) == {"n": 2, "p50": 1, "p95": 2}


def test_each_model_call_is_timed_also_one_that_fails(monkeypatch):
    clock = iter([0.0, 1.5, 2.0, 5.0])
    monkeypatch.setattr(measure.time, "perf_counter", lambda: next(clock))
    meter, first, second = measure.Meter(), uuid4(), uuid4()

    meter.on_chat_model_start({}, [], run_id=first)
    meter.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(content=""))]]), run_id=first)
    meter.on_chat_model_start({}, [], run_id=second)
    meter.on_llm_error(TimeoutError(), run_id=second)

    assert meter.model_calls_s == [1.5, 3.0]


def test_each_tool_call_is_timed_also_one_that_fails_and_triage_gets_its_own_tools_back(monkeypatch):
    def read(service: str) -> str:
        """Reads."""
        if service == "gone":
            raise ValueError("timed out")
        return service

    build = lambda *a, **k: [StructuredTool.from_function(read, name="service_status")]  # noqa: E731
    monkeypatch.setattr(triage_module, "build_infra_tools", build)
    calls: dict[str, list[float]] = {}

    with measure.timed_tools(calls):
        [tool] = triage_module.build_infra_tools({"docker": FixtureAdapter("infra")})
        assert tool.func(service="api") == "api"
        with pytest.raises(ValueError, match="timed out"):
            tool.func(service="gone")

    assert [len(v) for v in calls.values()] == [2]
    assert triage_module.build_infra_tools is build


def test_agent_code_does_not_import_the_harness_measurements():
    # the same rule as for evaluate and scoring (ADR-0004)
    importers = [p.name for p in (Path(__file__).parent.parent / "src/sre_agent").glob("*.py")
                 if re.search(r"^\s*(from|import)\b.*\bmeasure\b", p.read_text(encoding="utf-8"), re.MULTILINE)]

    assert importers == ["evaluate.py"]
