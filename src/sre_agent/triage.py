"""triage(): the single entry point (spec #6). Supervisor graph on LangGraph (ADR-0002)."""

import json
import operator
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Protocol, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from pydantic import ValidationError

from sre_agent.alert import Alert
from sre_agent.infra import build_infra_tools
from sre_agent.report import Evidence, Finding, TriageReport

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
    infra_prompt: str | None = None


# Tool rounds one Specialist may take for one Hypothesis before it must answer.
MAX_SPECIALIST_TOOL_ROUNDS = 4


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
    board: Annotated[list[Evidence], operator.add]  # the Evidence Board: append-only
    raw: Annotated[dict[str, Any], operator.or_]  # raw tool output by Evidence id
    specialist_calls: int
    stop_reason: str | None


def triage(alerts: list[Alert], config: TriageConfig, *, model: BaseChatModel, adapters: dict[str, Adapter]) -> TriageReport:
    # shortcut: the deadline is checked before each model, tool and Specialist call, so one hung model
    # call can overrun it; add a per-call timeout on the model if that happens in the eval.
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
    alert_start = min(a.starts_at for a in alerts)
    infra_tools = {t.name: t for t in build_infra_tools(adapters, alert_start)}
    infra_model = model.bind_tools(list(infra_tools.values())) if infra_tools else None

    def out_of_time() -> bool:
        return time.monotonic() >= deadline

    def supervisor(state: State) -> dict:
        if out_of_time():
            return {"stop_reason": "time_limit"}
        return {"messages": [supervisor_model.invoke(state["messages"])]}

    def run_infra(hypothesis: str, board: list[Evidence]) -> tuple[Finding, list[Evidence], dict[str, Any]]:
        """The Infra Specialist as a subagent: its own prompt, context and tools. It reads the whole board
        and writes only Evidence its own tool calls produced."""
        intro = [SystemMessage(config.infra_prompt)] if config.infra_prompt else []
        board_json = json.dumps([e.model_dump(mode="json") for e in board])
        messages: list[AnyMessage] = [*intro, HumanMessage(f"Hypothesis: {hypothesis}\n\nEvidence Board:\n{board_json}")]
        new, raw = [], {}
        timed_out = Finding(specialist="infra", hypothesis=hypothesis, verdict="inconclusive",
                            rationale="The time limit was reached before the Specialist could answer.")
        reply = AIMessage(content="")
        for _ in range(MAX_SPECIALIST_TOOL_ROUNDS + 1):
            if out_of_time():
                return timed_out, new, raw
            reply = infra_model.invoke(messages)
            messages.append(reply)
            if not reply.tool_calls:
                break
            for call in reply.tool_calls:
                if out_of_time():
                    return timed_out, new, raw
                messages.append(ToolMessage(record_tool_call(call, len(board) + len(new) + 1, new, raw), tool_call_id=call["id"]))
        on_board = {e.id for e in [*board, *new]}
        return parse_finding("infra", hypothesis, reply, on_board), new, raw

    def record_tool_call(call: dict, next_id: int, new: list[Evidence], raw: dict[str, Any]) -> str:
        t = infra_tools.get(call["name"])
        if t is None:
            return f"Error: no tool named {call['name']}."
        try:
            args = t.args_schema.model_validate(call["args"]).model_dump()
            reading = t.func(**args)
        except (ValidationError, ValueError, KeyError, OSError) as e:
            return f"Error: {e}"  # the Specialist sees the failure and can answer inconclusive
        ev = Evidence(id=f"E{next_id}", specialist="infra", tool=t.name, args=args, timestamp=datetime.now(UTC),
                      data=reading.data, baseline=reading.baseline,
                      observed_at=reading.observed_at, baseline_at=reading.baseline_at)
        new.append(ev)
        raw[ev.id] = reading.raw
        return ev.model_dump_json()

    def specialists(state: State) -> dict:
        calls, findings, replies = state["specialist_calls"], [], []
        board, raw = list(state["board"]), {}
        for call in state["messages"][-1].tool_calls:
            specialist = call["name"].removeprefix("ask_")
            # every tool call needs a reply, or OpenAI-compatible endpoints reject the history
            if specialist not in enabled:
                replies.append(ToolMessage(f"Not run: no {specialist} Specialist is configured.", tool_call_id=call["id"]))
                continue
            if out_of_time():
                replies.append(ToolMessage("Not run: time limit reached.", tool_call_id=call["id"]))
                continue
            if calls >= config.max_specialist_calls:
                replies.append(ToolMessage("Not run: Specialist-call limit reached.", tool_call_id=call["id"]))
                continue
            calls += 1
            hypothesis = call["args"].get("hypothesis", "")
            if specialist == "infra" and infra_model:
                finding, new, new_raw = run_infra(hypothesis, board)
                board += new
                raw |= new_raw
            else:  # App and Knowledge Specialists arrive in later tickets
                finding = Finding(specialist=specialist, hypothesis=hypothesis, verdict="inconclusive",
                                  rationale="Specialist tools are not implemented yet.")
            findings.append(finding)
            replies.append(ToolMessage(finding.model_dump_json(), tool_call_id=call["id"]))
        return {"messages": replies, "findings": findings, "specialist_calls": calls,
                "board": board[len(state["board"]):], "raw": raw}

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
        lambda s: "time" if out_of_time() else "limit" if s["specialist_calls"] >= config.max_specialist_calls else "supervisor",
        ["time", "limit", "supervisor"],
    )
    graph.add_edge("limit", END)
    graph.add_edge("time", END)

    intro = [SystemMessage(config.supervisor_prompt)] if config.supervisor_prompt else []
    alert_text = "\n".join(a.model_dump_json(exclude={"raw"}) for a in alerts)
    final = graph.compile().invoke(
        {"messages": [*intro, HumanMessage(f"Alerts:\n{alert_text}")], "findings": [], "board": [], "raw": {}, "specialist_calls": 0, "stop_reason": None},
        # each Specialist call costs two steps; leave headroom so the call limit, not recursion, ends a loop
        {"recursion_limit": 2 * config.max_specialist_calls + 10},
    )
    return TriageReport(
        alert_titles=[a.title for a in alerts],
        verdict="inconclusive",  # the Gate arrives with real Specialists; nothing can be supported yet
        stop_reason=final["stop_reason"] or "supervisor_done",
        findings=final["findings"],
        evidence=final["board"],
        checks_made=[f"{f.specialist}: {f.hypothesis}" for f in final["findings"]],
        sources_not_checked=not_checked,
    )


def parse_finding(specialist: str, hypothesis: str, reply: AIMessage, on_board: set[str]) -> Finding:
    """Read a Specialist's final JSON. Ids not on the board are dropped; an unreadable reply is inconclusive."""
    match = re.search(r"\{.*\}", str(reply.content), re.DOTALL)  # models often wrap JSON in a code fence
    try:
        data = json.loads(match.group(0)) if match else {}
        return Finding(
            specialist=specialist,
            hypothesis=hypothesis,  # the Hypothesis asked, not the model's restatement of it
            verdict=data["verdict"],
            evidence_ids=[i for i in data.get("evidence_ids", []) if i in on_board],
            rationale=str(data.get("rationale", "")),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValidationError):
        return Finding(specialist=specialist, hypothesis=hypothesis, verdict="inconclusive",
                       rationale="The Specialist's reply was not a readable Finding.")
