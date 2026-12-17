"""triage(): the single entry point (spec #6). Supervisor graph on LangGraph (ADR-0002)."""

import operator
import time
from dataclasses import dataclass
from typing import Annotated, Literal, Protocol, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from sre_agent.alert import Alert
from sre_agent.report import Finding, TriageReport

# Data sources a Specialist can use; any without an adapter is reported as not checked.
ALL_SOURCES = {"prometheus", "loki", "docker", "github", "knowledge_base"}


class Adapter(Protocol):
    """A configured data source. It names the Specialist whose tools it backs, so enabling a source in
    config switches that Specialist on without changing agent code."""

    specialist: Literal["infra", "app", "knowledge"]


@dataclass(frozen=True)
class TriageConfig:
    max_specialist_calls: int = 6
    time_limit_s: float = 300.0
    supervisor_prompt: str | None = None  # owner-written prompt file contents; none until provided


# The Supervisor's only tools: ask a Specialist (ADR-0002). Bodies never run; the graph routes the call.
@tool
def ask_infra(hypothesis: str) -> str:
    """Ask the Infra Specialist to test a Hypothesis against runtime signals."""
    raise NotImplementedError


@tool
def ask_app(hypothesis: str) -> str:
    """Ask the App Specialist to test a Hypothesis against code changes and configuration."""
    raise NotImplementedError


@tool
def ask_knowledge(hypothesis: str) -> str:
    """Ask the Knowledge Specialist for Citations and Precedents about a Hypothesis."""
    raise NotImplementedError


SPECIALIST_TOOLS = [ask_infra, ask_app, ask_knowledge]


class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    findings: Annotated[list[Finding], operator.add]
    specialist_calls: int
    stop_reason: str | None


def triage(alerts: list[Alert], config: TriageConfig, *, model: BaseChatModel, adapters: dict[str, Adapter]) -> TriageReport:
    # shortcut: the deadline is checked between steps, so one hung model call can overrun it; add a
    # per-call timeout on the model when real Specialists land.
    deadline = time.monotonic() + config.time_limit_s
    not_checked = sorted(ALL_SOURCES - adapters.keys())
    # Only Specialists with a source can verify a Hypothesis, so only they are offered to the model.
    enabled = {a.specialist for a in adapters.values()}
    tools = [t for t in SPECIALIST_TOOLS if t.name.removeprefix("ask_") in enabled]
    if not tools:
        return TriageReport(
            alert_titles=[a.title for a in alerts],
            verdict="inconclusive",
            stop_reason="no_verifiable_source",
            sources_not_checked=not_checked,
        )
    supervisor_model = model.bind_tools(tools)

    def out_of_time() -> bool:
        return time.monotonic() >= deadline

    def supervisor(state: State) -> dict:
        if out_of_time():
            return {"stop_reason": "time_limit"}
        return {"messages": [supervisor_model.invoke(state["messages"])]}

    def specialists(state: State) -> dict:
        calls, findings, replies = state["specialist_calls"], [], []
        for call in state["messages"][-1].tool_calls:
            specialist = call["name"].removeprefix("ask_")
            # every tool call needs a reply, or OpenAI-compatible endpoints reject the history
            if specialist not in enabled:
                replies.append(ToolMessage(f"Not run: no {specialist} Specialist is configured.", tool_call_id=call["id"]))
                continue
            if calls >= config.max_specialist_calls:
                replies.append(ToolMessage("Not run: Specialist-call limit reached.", tool_call_id=call["id"]))
                continue
            calls += 1
            # Walking skeleton: Specialists have no tools yet, so every Hypothesis stays untested.
            finding = Finding(
                specialist=specialist,
                hypothesis=call["args"].get("hypothesis", ""),
                verdict="inconclusive",
                rationale="Specialist tools are not implemented yet.",
            )
            findings.append(finding)
            replies.append(ToolMessage(finding.model_dump_json(), tool_call_id=call["id"]))
        return {"messages": replies, "findings": findings, "specialist_calls": calls}

    def after_supervisor(state: State) -> str:
        if state["stop_reason"]:
            return END
        if not getattr(state["messages"][-1], "tool_calls", None):
            return END
        if out_of_time():
            return "time"
        return "specialists"

    graph = StateGraph(State)
    graph.add_node("supervisor", supervisor)
    graph.add_node("specialists", specialists)
    graph.add_node("limit", lambda s: {"stop_reason": "specialist_call_limit"})
    graph.add_node("time", lambda s: {"stop_reason": "time_limit"})
    graph.add_edge(START, "supervisor")
    graph.add_conditional_edges("supervisor", after_supervisor, ["specialists", "time", END])
    graph.add_conditional_edges(
        "specialists",
        lambda s: "limit" if s["specialist_calls"] >= config.max_specialist_calls else "supervisor",
        ["limit", "supervisor"],
    )
    graph.add_edge("limit", END)
    graph.add_edge("time", END)

    intro = [SystemMessage(config.supervisor_prompt)] if config.supervisor_prompt else []
    alert_text = "\n".join(a.model_dump_json(exclude={"raw"}) for a in alerts)
    final = graph.compile().invoke(
        {"messages": [*intro, HumanMessage(f"Alerts:\n{alert_text}")], "findings": [], "specialist_calls": 0, "stop_reason": None},
        # each Specialist call costs two steps; leave headroom so the call limit, not recursion, ends a loop
        {"recursion_limit": 2 * config.max_specialist_calls + 10},
    )
    return TriageReport(
        alert_titles=[a.title for a in alerts],
        verdict="inconclusive",  # the Gate arrives with real Specialists; nothing can be supported yet
        stop_reason=final["stop_reason"] or "supervisor_done",
        findings=final["findings"],
        checks_made=[f"{f.specialist}: {f.hypothesis}" for f in final["findings"]],
        sources_not_checked=not_checked,
    )
