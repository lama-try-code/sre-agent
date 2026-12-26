"""triage(): the single entry point (spec #6). Supervisor graph on LangGraph (ADR-0002)."""

import json
import operator
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Protocol, TypedDict, get_args

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import StructuredTool, tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from pydantic import ValidationError

from sre_agent.alert import Alert
from sre_agent.gate import apply_gate, undocumented
from sre_agent.infra import Reading, build_infra_tools
from sre_agent.knowledge import build_knowledge_tools
from sre_agent.report import Citation, Evidence, Finding, TriageReport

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
    knowledge_prompt: str | None = None


# Tool rounds one Specialist may take for one Hypothesis before it must answer.
MAX_SPECIALIST_TOOL_ROUNDS = 4
# Extra tries when an agent's reply can be neither routed nor read. Some servers silently drop a call to a
# tool that was not offered, so an empty reply is a failure, never "finished".
MAX_REPLY_RETRIES = 2


# The Supervisor's only tools: ask a Specialist (ADR-0002). Bodies never run; the graph routes the call.
# A Hypothesis comes in parts because small models send an object even when asked for a sentence.
@tool
def ask_infra(service: str, state_or_change: str, signal: str) -> str:
    """Test a Hypothesis against runtime signals: container state and metrics."""
    raise NotImplementedError


@tool
def ask_app(service: str, state_or_change: str, signal: str) -> str:
    """Test a Hypothesis against what was written or changed: pull requests, deploys, diffs, service dependencies, configuration."""
    raise NotImplementedError


@tool
def ask_knowledge(service: str, state_or_change: str, signal: str) -> str:
    """Find Citations for a Hypothesis in Reviewed Documentation: Runbooks and Accepted Postmortems."""
    raise NotImplementedError


SPECIALIST_TOOLS = [ask_infra, ask_app, ask_knowledge]
NORMAL_STATES = {"running", "is running", "healthy", "is healthy"}


class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    findings: Annotated[list[Finding], operator.add]
    board: Annotated[list[Evidence], operator.add]  # the Evidence Board: append-only
    citations: Annotated[list[Citation], operator.add]  # the board's other half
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
    # App tools arrive in a later ticket
    toolsets: dict[str, dict[str, StructuredTool]] = {
        "infra": {t.name: t for t in build_infra_tools(adapters, alert_start)},
        "knowledge": {t.name: t for t in build_knowledge_tools(adapters)},
    }
    prompts = {"infra": config.infra_prompt, "knowledge": config.knowledge_prompt}
    bound_models = {name: model.bind_tools(list(offered.values())) for name, offered in toolsets.items() if offered}

    problems: list[str] = []  # agent turns that went wrong; shown in the report

    def out_of_time() -> bool:
        return time.monotonic() >= deadline

    def ask_model(agent: str, bound: Any, messages: list[AnyMessage], tool_names: set[str],
                  is_final: Callable[[AIMessage], bool]) -> AIMessage | None:
        """One agent turn: a call to an offered tool, or a readable final answer. Anything else is retried with
        the reason; None when it stays unusable or time runs out. Bad replies are kept out of the history."""
        feedback: list[AnyMessage] = []
        for attempt in range(MAX_REPLY_RETRIES + 1):
            if attempt and out_of_time():
                return None
            try:
                reply = bound.invoke([*messages, *feedback])
            except Exception as e:  # noqa: BLE001 - each provider has its own errors; a dead model must not lose the report
                problems.append(f"{agent}: model call failed: {e!r}")
                return None
            called = [c["name"] for c in reply.tool_calls]
            # an ask_* call reaches a Finding, so it must state a Hypothesis; other arguments are checked by the tool
            bad_args = [c["name"] for c in reply.tool_calls if c["name"].startswith("ask_") and not hypothesis_text(c["args"])]
            if not bad_args and (any(name in tool_names for name in called) or (not called and is_final(reply))):
                return reply
            problem = f"no service and state in {bad_args}" if bad_args else f"called unknown tools {called}" if called else "malformed tool call" if reply.invalid_tool_calls else "unreadable final answer" if reply.content else "empty reply"
            problems.append(f"{agent}: {problem}")
            fix = ("Send the call again with `service` and `state_or_change` as plain text." if bad_args
                   else "Call one of them, if any, or reply with only the final JSON.")
            # added to, not replaced: at temperature 0 an identical request gets an identical reply
            feedback.append(HumanMessage(
                f"Your last reply could not be used ({problem}). Tools you can call: {', '.join(sorted(tool_names)) or 'none'}. "
                f"{fix}"
            ))
        return None

    def supervisor(state: State) -> dict:
        if out_of_time():
            return {"stop_reason": "time_limit"}
        reply = ask_model("supervisor", supervisor_model, state["messages"], {t.name for t in tools}, is_supervisor_answer)
        if reply is None:
            return {"stop_reason": "time_limit" if out_of_time() else "supervisor_failed"}
        return {"messages": [reply]}

    def run_specialist(specialist: str, hypothesis: str, board: list[Evidence], citations: list[Citation],
                       raw: dict[str, Any]) -> Finding:
        """A Specialist as a subagent: its own prompt, context and tools. It reads the whole board; what its own
        tool calls produced is appended to board, citations and raw."""
        tools_by_name = toolsets[specialist]
        intro = [SystemMessage(prompts[specialist])] if prompts[specialist] else []
        board_json = json.dumps([*compact_evidence(board), *compact_citations(citations)])
        messages: list[AnyMessage] = [*intro, HumanMessage(f"Hypothesis: {hypothesis}\n\nEvidence Board:\n{board_json}")]
        timed_out = Finding(specialist=specialist, hypothesis=hypothesis, verdict="inconclusive",
                            rationale="The time limit was reached before the Specialist could answer.")
        reply, seen, answer_now = None, {}, False
        for round_no in range(MAX_SPECIALIST_TOOL_ROUNDS + 1):
            if out_of_time():
                return timed_out
            # Small models repeat a call they already have the answer to; without tools they must answer.
            last = answer_now or round_no == MAX_SPECIALIST_TOOL_ROUNDS
            if last:
                messages.append(HumanMessage("Your tools are closed for this Hypothesis. Reply with only the final JSON."))
            reply = ask_model(specialist, model if last else bound_models[specialist], messages, set() if last else set(tools_by_name),
                              lambda r: read_finding(specialist, hypothesis, r, set(), set()) is not None)
            if reply is None:
                if out_of_time():
                    return timed_out
                break
            messages.append(reply)
            if not reply.tool_calls:
                break
            answer_now = True  # unless this round makes a new call
            for call in reply.tool_calls:
                if out_of_time():
                    return timed_out
                key = json.dumps([call["name"], call["args"]], sort_keys=True)
                if key in seen:
                    result = f"Already read for this Hypothesis: {seen[key]}"
                else:
                    answer_now = False
                    result = record_tool_call(specialist, call, board, citations, raw)
                    if not result.startswith("Error:"):  # a failed read may be tried again
                        seen[key] = result
                messages.append(ToolMessage(result, tool_call_id=call["id"]))
        entries = {e.id: e for e in board}
        finding = parse_finding(specialist, hypothesis, reply, set(entries), {c.id for c in citations})
        if finding.verdict != "inconclusive":
            # a Verdict from documentation compares the two, so it needs both
            missing = "Evidence" if not finding.evidence_ids else "Citation" if specialist == "knowledge" and not finding.citation_ids else None
            if missing:
                finding = downgraded(finding, f"No {missing} was cited.")
        # "api is running" may be true but explains no Alert, whatever the model says.
        if finding.verdict == "supported" and not any(entries[i].symptom for i in finding.evidence_ids):
            finding = downgraded(finding, "No cited Evidence shows a symptom.")
        return finding

    def record_tool_call(specialist: str, call: dict, board: list[Evidence], citations: list[Citation], raw: dict[str, Any]) -> str:
        t = toolsets[specialist].get(call["name"])
        if t is None:
            return f"Error: no tool named {call['name']}."
        try:
            args = t.args_schema.model_validate(call["args"]).model_dump()
            result = t.func(**args)
        except (ValidationError, ValueError, KeyError, OSError) as e:
            return f"Error: {e}"  # the Specialist sees the failure and can answer inconclusive
        if isinstance(result, Reading):
            ev = Evidence(id=f"E{len(board) + 1}", specialist=specialist, tool=t.name, args=args, timestamp=datetime.now(UTC),
                          data=result.data, baseline=result.baseline,
                          observed_at=result.observed_at, baseline_at=result.baseline_at, symptom=result.symptom)
            board.append(ev)
            raw[ev.id] = result.raw
            return json.dumps(compact_evidence([ev])[0])
        if t.name == "read_document_section":
            known = next((c for c in citations if (c.source, c.heading) == (result["source"], result["heading"])), None)
            if known is None:
                known = Citation(id=f"C{len(citations) + 1}", tool=t.name, timestamp=datetime.now(UTC), **result)
                citations.append(known)
            return json.dumps(compact_citations([known])[0])
        return json.dumps(result) if result else "No Precedent: nothing in the Knowledge Base is relevant enough."

    def first_look() -> tuple[list[Evidence], dict[str, Any]]:
        """Read each service's state before the Supervisor's first turn, so its first Hypothesis starts from
        Evidence instead of a guess. Every configured service: the cause is often not the one that alerted."""
        new, raw = [], {}
        if "service_status" not in toolsets["infra"]:
            return new, raw
        configured = get_args(toolsets["infra"]["service_status"].args_schema.model_fields["service"].annotation)
        # shortcut: one read at a time; read in parallel when many services are configured
        for service in configured:
            if out_of_time():
                break
            result = record_tool_call("infra", {"name": "service_status", "args": {"service": service}}, new, [], raw)
            if result.startswith("Error:"):
                problems.append(f"first look at {service}: {result}")
        return new, raw

    def specialists(state: State) -> dict:
        calls, findings, replies = state["specialist_calls"], [], []
        board, citations, raw = list(state["board"]), list(state["citations"]), {}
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
            hypothesis = hypothesis_text(call["args"])
            finding = test(specialist, hypothesis, board, citations, raw)
            # true, but explains no Alert, even when the same Evidence shows another symptom (e.g. a restart)
            if finding.verdict == "supported" and call["args"]["state_or_change"].strip().lower() in NORMAL_STATES:
                finding = downgraded(finding, "A normal state explains no Alert.")
            findings.append(finding)
            replies.append(ToolMessage(with_entries(finding, board, citations), tool_call_id=call["id"]))
        return {"messages": replies, "findings": findings, "specialist_calls": calls, "board": board[len(state["board"]):],
                "citations": citations[len(state["citations"]):], "raw": raw}

    def test(specialist: str, hypothesis: str, board: list[Evidence], citations: list[Citation], raw: dict[str, Any]) -> Finding:
        if specialist in bound_models:
            return run_specialist(specialist, hypothesis, board, citations, raw)
        return Finding(specialist=specialist, hypothesis=hypothesis, verdict="inconclusive",
                       rationale="Specialist tools are not implemented yet.")

    def documentation(state: State) -> dict:
        """The fixed Knowledge step (ADR-0003): every Hypothesis that Evidence supports is checked against
        Reviewed Documentation, whether or not the Supervisor thinks of it."""
        calls, findings, messages = state["specialist_calls"], [], []
        board, citations, raw = list(state["board"]), list(state["citations"]), {}
        for hypothesis in undocumented(state["findings"]):
            if out_of_time() or calls >= config.max_specialist_calls:
                break
            calls += 1
            finding = test("knowledge", hypothesis, board, citations, raw)
            findings.append(finding)
            messages.append(HumanMessage(f"Finding of the Knowledge Specialist: {with_entries(finding, board, citations)}"))
        return {"messages": messages, "findings": findings, "specialist_calls": calls, "citations": citations[len(state["citations"]):]}

    def after_findings(state: State) -> str:
        if any(g.label == "passed" for g in apply_gate(state["findings"], state["board"], state["citations"])):
            return "passed"
        if out_of_time():
            return "time"
        if state["specialist_calls"] >= config.max_specialist_calls:
            return "limit"
        if "knowledge" in enabled and undocumented(state["findings"]):
            return "documentation"
        return "supervisor"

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
    graph.add_node("documentation", documentation)
    graph.add_node("passed", lambda s: {"stop_reason": "gate_passed"})
    graph.add_node("limit", lambda s: {"stop_reason": "specialist_call_limit"})
    graph.add_node("time", lambda s: {"stop_reason": "time_limit"})
    graph.add_edge(START, "supervisor")
    graph.add_conditional_edges("supervisor", after_supervisor, ["specialists", "time", END])
    graph.add_conditional_edges("specialists", after_findings, ["passed", "time", "limit", "documentation", "supervisor"])
    graph.add_conditional_edges("documentation", after_findings, ["passed", "time", "limit", "supervisor"])
    graph.add_edge("passed", END)
    graph.add_edge("limit", END)
    graph.add_edge("time", END)

    intro = [SystemMessage(config.supervisor_prompt)] if config.supervisor_prompt else []
    alert_text = "\n".join(a.model_dump_json(exclude={"raw"}) for a in alerts)
    board, raw = first_look()
    seen = json.dumps(compact_evidence(board)) + "".join(f"\nNot read: {p}" for p in problems)
    final = graph.compile().invoke(
        {"messages": [*intro, HumanMessage(f"Alerts:\n{alert_text}\n\nEvidence:\n{seen}")], "findings": [], "board": board, "citations": [], "raw": raw, "specialist_calls": 0, "stop_reason": None},
        # each Specialist call costs two steps; leave headroom so the call limit, not recursion, ends a loop
        {"recursion_limit": 2 * config.max_specialist_calls + 10},
    )
    gate = apply_gate(final["findings"], final["board"], final["citations"])
    root_cause = next((g.hypothesis for g in gate if g.label == "passed"), None)
    return TriageReport(
        alert_titles=[a.title for a in alerts],
        verdict="supported" if root_cause else "inconclusive",
        root_cause=root_cause,
        gate=gate,
        citations=final["citations"],
        stop_reason=final["stop_reason"] or "supervisor_done",
        findings=final["findings"],
        evidence=final["board"],
        model_problems=problems,
        checks_made=[f"first look: {e.tool} {e.args['service']}" for e in board]
        + [f"{f.specialist}: {f.hypothesis}" for f in final["findings"]],
        suggested_next_checks=next_checks(final["messages"][-1]),
        sources_not_checked=not_checked,
    )


def final_json(reply: AIMessage) -> dict[str, Any]:
    """The JSON object in a final answer, or {} when there is none."""
    match = re.search(r"\{.*\}", str(reply.content), re.DOTALL)  # models often wrap JSON in a code fence
    try:
        return json.loads(match.group(0)) if match else {}
    except json.JSONDecodeError:
        return {}


def is_supervisor_answer(reply: AIMessage) -> bool:
    return "hypothesis" in final_json(reply)  # it carries no Verdict: code decides that (ADR-0003)


def hypothesis_text(args: dict[str, Any]) -> str:
    """The Hypothesis an ask_* call states, "" when the service or its state is missing."""
    service, state, signal = (v.strip() if isinstance(v := args.get(k), str) else "" for k in ("service", "state_or_change", "signal"))
    if not (service and state):
        return ""
    return f"{service} {state} ({signal})" if signal else f"{service} {state}"


def next_checks(last: AnyMessage) -> list[str]:
    """The Supervisor's suggestions from its final answer; none when the triage stopped before one."""
    checks = final_json(last).get("next_checks") if isinstance(last, AIMessage) else None
    return [str(c) for c in checks] if isinstance(checks, list) else []


def compact_evidence(entries: list[Evidence]) -> list[dict[str, Any]]:
    """What an agent needs of each entry; small, because its context is."""
    return [e.model_dump(mode="json", include={"id", "tool", "args", "data", "baseline", "symptom"}) for e in entries]


def compact_citations(entries: list[Citation]) -> list[dict[str, Any]]:
    return [c.model_dump(include={"id", "kind", "source", "heading", "quote"}) for c in entries]


def with_entries(finding: Finding, board: list[Evidence], citations: list[Citation]) -> str:
    """A Finding with what it cites, so facts travel verbatim (ADR-0002), not only through the rationale."""
    return json.dumps({
        **finding.model_dump(),
        "evidence": compact_evidence([e for e in board if e.id in finding.evidence_ids]),
        "citations": compact_citations([c for c in citations if c.id in finding.citation_ids]),
    })


def downgraded(finding: Finding, reason: str) -> Finding:
    return finding.model_copy(update={"verdict": "inconclusive", "rationale": f"{reason} {finding.rationale}"})


def parse_finding(specialist: str, hypothesis: str, reply: AIMessage | None, evidence: set[str], citations: set[str]) -> Finding:
    """The Specialist's Finding; inconclusive when it gave no readable one."""
    return (reply and read_finding(specialist, hypothesis, reply, evidence, citations)) or Finding(
        specialist=specialist, hypothesis=hypothesis, verdict="inconclusive",
        rationale="The Specialist's reply was not a readable Finding.")


def read_finding(specialist: str, hypothesis: str, reply: AIMessage, evidence: set[str], citations: set[str]) -> Finding | None:
    """Read a Specialist's final JSON. Ids not on the board are dropped; None when unreadable."""
    data = final_json(reply)
    try:
        return Finding(
            specialist=specialist,
            hypothesis=hypothesis,  # the Hypothesis asked, not the model's restatement of it
            verdict=data["verdict"],
            evidence_ids=[i for i in data.get("evidence_ids", []) if i in evidence],
            citation_ids=[i for i in data.get("citation_ids", []) if i in citations],
            rationale=str(data.get("rationale", "")),
        )
    except (KeyError, TypeError, ValidationError):
        return None
