"""triage(): the single entry point (spec #6). Supervisor graph on LangGraph (ADR-0002)."""

import itertools
import json
import operator
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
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

from sre_agent.alert import Alert, without_lone_surrogates
from sre_agent.gate import (
    apply_gate,
    failed_first,
    onset_on,
    order_unclear,
    to_check_first,
    undocumented,
)
from sre_agent.infra import SYMPTOMS, Reading, build_infra_tools, why_not
from sre_agent.knowledge import (
    KnowledgeSource,
    build_knowledge_tools,
    check_knowledge_base,
)
from sre_agent.report import (
    NO_USABLE_ANSWER,
    Citation,
    Evidence,
    Finding,
    TriageReport,
    WhyOpen,
)
from sre_agent.runbook_line import fitting_lines, line_problem, settled_by
from sre_agent.tree import ENDED, UNEXPLAINED, without_root_cause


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
    onset: dict[str, Any] = field(default_factory=dict)  # OnsetLimits for every service, and tables per service
    depends_on: dict[str, list[str]] = field(default_factory=dict)  # which services each one cannot work without


# Tool rounds one Specialist may take for one Hypothesis before it must answer.
MAX_SPECIALIST_TOOL_ROUNDS = 4
# Extra tries when an agent's reply can be neither routed nor read. Some servers silently drop a call to a
# tool that was not offered, so an empty reply is a failure, never "finished".
MAX_REPLY_RETRIES = 2
SOURCE_FAILED = "source failed:"  # starts a model_problems entry that is not the assistant's doing
NO_PRECEDENT = "No Precedent: nothing in the Knowledge Base is relevant enough."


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
    # call can overrun it by the model's request timeout.
    deadline = time.monotonic() + config.time_limit_s
    problems: list[str] = []  # what went wrong on the way; shown in the report
    if isinstance(kb := adapters.get("knowledge_base"), KnowledgeSource):
        try:
            check_knowledge_base(kb)
        except ValueError as e:
            problems.append(str(e))
            adapters = {name: a for name, a in adapters.items() if name != "knowledge_base"}
    answered: dict[str, bool] = {}  # each connected source that was asked, and whether it ever answered

    def not_checked() -> list[str]:
        """Connected sources that never answered. The Knowledge Base is the assistant's own, and nothing passes without it.
        Any other missing capability is an open branch, in no product's name."""
        return sorted({name for name, ok in answered.items() if not ok} | ({"knowledge_base"} - adapters.keys()))

    # Only Specialists with a source can verify a Hypothesis, so only they are offered to the model.
    enabled = {a.specialist for a in adapters.values()}
    tools = [t for t in SPECIALIST_TOOLS if t.name.removeprefix("ask_") in enabled]
    alerted = sorted({a.service or "the service of the Alert" for a in alerts})
    if not tools:
        return TriageReport(
            alert_titles=[a.title for a in alerts],
            verdict="inconclusive",
            stop_reason="no_verifiable_source",
            sources_not_checked=not_checked(),
            model_problems=problems,
            without_root_cause=without_root_cause([], dict.fromkeys(alerted, "not connected")),
        )
    supervisor_model = model.bind_tools(tools)
    # a resolved Alert in the group is not what needs explaining
    starts = [a.starts_at for a in alerts if a.status == "firing"] or [a.starts_at for a in alerts]
    # App tools arrive in a later ticket
    toolsets: dict[str, dict[str, StructuredTool]] = {
        "infra": {t.name: t for t in build_infra_tools(adapters, min(starts), max(starts), config.onset, answered)},
        "knowledge": {t.name: t for t in build_knowledge_tools(adapters)},
    }
    configured = {name: list(get_args(t.args_schema.model_fields["service"].annotation)) for name, t in toolsets["infra"].items()}
    # services whose state was not read yet, and why; what is left of them is an open branch of the report
    state_unread: dict[str, WhyOpen] = {
        s: "not checked" if s in configured.get("service_status", []) else "not connected"
        for s in dict.fromkeys(s for services in configured.values() for s in services)} or dict.fromkeys(alerted, "not connected")
    prompts = {"infra": config.infra_prompt, "knowledge": config.knowledge_prompt}
    bound_models = {name: model.bind_tools(list(offered.values())) for name, offered in toolsets.items() if offered}

    citation_numbers = itertools.count(1)  # an id is never given twice, even when its passage is dropped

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
            bad_args = [c["name"] for c in reply.tool_calls if c["name"].startswith("ask_") and not states_hypothesis(c["args"])]
            if not bad_args and (any(name in tool_names for name in called) or (not called and is_final(reply))):
                return reply
            problem = f"no service and state in {bad_args}" if bad_args else f"called unknown tools {called}" if called else "malformed tool call" if reply.invalid_tool_calls else "unreadable final answer" if reply.content else "empty reply"
            if bad_args and (unknown := [name for name in called if name not in tool_names]):
                problem += f"; called unknown tools {unknown}"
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

    def run_specialist(asked: Finding, board: list[Evidence], citations: list[Citation], raw: dict[str, Any]) -> Finding:
        """One Specialist tests one Hypothesis with its own prompt, context and tools. It reads the whole board; what
        its own tool calls produced is appended to board, citations and raw. asked is the Finding to fill in."""
        specialist = asked.specialist
        # new for each Hypothesis: a section found for another one must be searched for again before it can be cited
        tools_by_name = {t.name: t for t in build_knowledge_tools(adapters)} if specialist == "knowledge" else toolsets[specialist]
        intro = [SystemMessage(prompts[specialist])] if prompts[specialist] else []
        board_json = json.dumps([*compact_evidence(board), *compact_citations(citations)])
        messages: list[AnyMessage] = [*intro, HumanMessage(f"Hypothesis: {asked.hypothesis}{f' ({asked.signal})' if asked.signal else ''}\n\nEvidence Board:\n{board_json}")]
        timed_out = asked.model_copy(update={"rationale": "The time limit was reached before the Specialist could answer."})
        results: list[str] = []
        reply, seen, answer_now, reminded = None, set(), False, specialist != "knowledge"
        for round_no in range(MAX_SPECIALIST_TOOL_ROUNDS + 1):
            if out_of_time():
                return timed_out
            # Small models repeat a call they already have the answer to; without tools they must answer.
            last = answer_now or round_no == MAX_SPECIALIST_TOOL_ROUNDS
            if last:
                messages.append(HumanMessage("Your tools are closed for this Hypothesis. Reply with only the final JSON."))
            reply = ask_model(specialist, model if last else bound_models[specialist], messages, set() if last else set(tools_by_name),
                              lambda r: read_finding(asked, r, set(), set()) is not None)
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
                    result = "Already read for this Hypothesis; the result is above."
                    # seen with qwen2.5:7b: it searched twice, opened nothing, and then had no section to cite
                    if not reminded and not any('"read_document"' in k for k in seen) and any(r.startswith("[") for r in results):
                        result += " It only points to sections. Open the document that fits with read_document."
                        reminded, answer_now = True, False
                else:
                    answer_now = False
                    result = record_tool_call(specialist, tools_by_name, call, board, citations, raw)
                    results.append(result)
                    if not result.startswith("Error:"):  # a failed read may be tried again
                        seen.add(key)
                messages.append(ToolMessage(result, tool_call_id=call["id"]))
        entries = {e.id: e for e in board}
        # its own reads only: a passage read for another Hypothesis says nothing about this one
        citable = {c.id for c in citations if specialist != "knowledge" or any(json.dumps(compact_citations([c])[0]) in r for r in results)}
        finding = (reply and read_finding(asked, reply, set(entries), citable)) or asked.model_copy(
            update={"rationale": NO_USABLE_ANSWER})
        if unknown := cited_ids(reply) - entries.keys() - {c.id for c in citations}:
            problems.append(f"{specialist}: cited ids that are not on the board: {', '.join(sorted(unknown))}")
            if finding.verdict != "inconclusive":
                finding = downgraded(finding, "It cited ids that are not on the board.")
        if finding.verdict != "inconclusive":
            # a Verdict from documentation compares the two, so it needs both
            if not finding.evidence_ids:
                finding = downgraded(finding, "No Evidence was cited.")
            elif specialist == "knowledge" and not finding.citation_ids:
                finding = downgraded(finding, "No Citation read for this Hypothesis was cited.")
        if specialist == "knowledge" and finding.verdict != "inconclusive":
            finding = with_checked_line(finding, reply, messages, [c for c in citations if c.id in citable], board)
        if finding.verdict == "supported":
            shown = [e for i in finding.evidence_ids if (e := entries[i]).symptoms and e.args["service"] == asked.service]
            onset = onset_on(board, asked)
            if not shown:
                finding = downgraded(finding, "No cited Evidence shows a symptom of this service.")
            elif not any(e.onset_of(asked) for e in shown):
                seen_states = ", ".join(dict.fromkeys(s for e in shown for s in e.symptoms))
                finding = downgraded(finding, f"The cited Evidence does not show this state, only: {seen_states}.")
            # ADR-0003: Evidence is compared against a baseline from before the Alert
            elif onset != "new":
                finding = downgraded(finding, "No baseline from before the Alert to compare with, or no record of when the symptom began."
                                     if onset == "unknown" else f"The symptom was seen {onset}.")
            elif asked.state_or_change in UNEXPLAINED:  # true, but only a clue; the Supervisor must not stop here
                finding = finding.model_copy(update={"rationale": f"Why it ended is not proven, so this cannot be the Root Cause. {finding.rationale}"})
            elif first := failed_first(board, asked, config.depends_on):
                finding = finding.model_copy(update={"rationale": f"It depends on {' and '.join(first)}, which failed before it, so this cannot be the Root Cause. {finding.rationale}"})
            elif others := order_unclear(board, asked, config.depends_on):
                finding = finding.model_copy(update={"rationale": f"Nothing shows whether it or {' and '.join(others)} failed first, so this cannot be the Root Cause. {finding.rationale}"})
        if NO_PRECEDENT in results and not any(r.startswith(("[", "{")) for r in results) and not finding.rationale.startswith("No Precedent"):
            finding = finding.model_copy(update={"rationale": f"No Precedent. {finding.rationale}"})
        if specialist == "knowledge" and (ids := settled_by(finding, [c for c in citations if c.id in citable], board)):
            finding = finding.model_copy(update={"citation_ids": ids})  # for the Gate, which looks the value up itself
        return finding

    services = {name for adapter in adapters.values() for name in getattr(adapter, "services", ())}

    def with_checked_line(finding: Finding, reply: AIMessage, messages: list[AnyMessage], readable: list[Citation], board: list[Evidence]) -> Finding:
        """The Finding, citing the section that holds the Runbook line it relies on. A line that is not there or does not
        fit the Evidence is refused with the reason, and the Specialist may answer once more."""
        problem, holding = line_problem(finding, final_json(reply).get("sign"), readable, board, services)
        if problem and not out_of_time():
            problems.append(f"knowledge: refused the Runbook line: {problem}")
            options = "".join(f"\n{line}" for line in fitting_lines(finding, readable, board))
            offer = f"\n\nLines that do not contradict the Evidence; copy the one that fits, or answer inconclusive if none does:{options}" if options else ""
            retry = [*messages, HumanMessage(f"Your answer was refused: {problem}. Your tools are closed. Decide the verdict again from the line that fits, and reply with only the final JSON.{offer}")]
            ids = {e.id for e in board}
            again = ask_model("knowledge", model, retry, set(), lambda r: read_finding(finding, r, set(), set()) is not None)
            second = again and read_finding(finding, again, ids, {c.id for c in readable})
            # one more try, not a way around the checks its first answer passed
            if second and cited_ids(again) <= ids | {c.id for c in readable}:
                if second.verdict == "inconclusive":
                    return second
                finding = second
                problem, holding = line_problem(finding, final_json(again).get("sign"), readable, board, services)
                if not problem and not (finding.evidence_ids and finding.citation_ids):
                    problem = "it cited no Evidence or no Citation"
            if again is None:
                return downgraded(finding, NO_USABLE_ANSWER)
        if problem:
            return downgraded(finding, f"The Runbook line it relies on was refused: {problem}.")
        return finding.model_copy(update={"citation_ids": holding})

    def record_tool_call(specialist: str, tools_by_name: dict[str, StructuredTool], call: dict, board: list[Evidence],
                         citations: list[Citation], raw: dict[str, Any]) -> str:
        t = tools_by_name.get(call["name"])
        if t is None:
            problems.append(f"{specialist}: refused a call to {call['name']}, which is not one of its tools")
            return f"Error: no tool named {call['name']}."
        try:
            args = t.args_schema.model_validate(call["args"]).model_dump()
        except ValidationError as e:
            return f"Error: {e}"  # the model's own mistake; it can call again
        try:
            result = t.func(**args)
        except (ValueError, KeyError, OSError) as e:
            if specialist == "infra":  # a Knowledge tool also refuses a wrong call this way
                problems.append(f"{SOURCE_FAILED} {t.name} {args['service']}: {e}")
                if t.name == "service_status" and args["service"] in state_unread:
                    state_unread[args["service"]] = why_not(e)
            return f"Error: {e}"  # the Specialist sees the failure and can answer inconclusive
        if isinstance(result, Reading):
            ev = Evidence(id=f"E{len(board) + 1}", specialist=specialist, tool=t.name, args=args, timestamp=datetime.now(UTC),
                          data=result.data, baseline=result.baseline,
                          observed_at=result.observed_at, baseline_at=result.baseline_at, symptoms=result.symptoms, began_at=result.began_at,
                          confirmed=result.confirmed, ruled_out=result.ruled_out, unknown=result.unknown)
            board.append(ev)
            raw[ev.id] = result.raw
            if t.name == "service_status":
                state_unread.pop(args["service"], None)
            # a log the operator closed is a setting, not a failure that another run could mend
            for said, why in result.logs_unread.items():
                problem = said if why == "not allowed to read" else f"{SOURCE_FAILED} {said}"
                if problem not in problems:  # each reading meets it again
                    problems.append(problem)
            return json.dumps(compact_evidence([ev])[0])
        if t.name == "read_document":
            read = []
            for part in result:
                known = next((c for c in citations if (c.source, c.heading, c.quote) == (part["source"], part["heading"], part["quote"])), None)
                if known is None:
                    known = Citation(id=f"C{next(citation_numbers)}", tool=t.name, timestamp=datetime.now(UTC), **part)
                    citations.append(known)
                read.append(known)
            return json.dumps(compact_citations(read))
        return json.dumps(result) if result else NO_PRECEDENT

    def first_look() -> tuple[list[Evidence], dict[str, Any]]:
        """Read each service's state before the Supervisor's first turn, so its first Hypothesis starts from
        Evidence instead of a guess. Every configured service: the cause is often not the one that alerted."""
        new, raw = [], {}
        if "service_status" not in toolsets["infra"]:
            return new, raw
        # shortcut: one read at a time; read in parallel when many services are configured
        for service in configured["service_status"]:
            if out_of_time():
                break
            record_tool_call("infra", toolsets["infra"], {"name": "service_status", "args": {"service": service}}, new, [], raw)
        return new, raw

    def specialists(state: State) -> dict:
        calls, findings, replies = state["specialist_calls"], [], []
        board, citations, raw = list(state["board"]), list(state["citations"]), {}
        for call in state["messages"][-1].tool_calls:
            specialist = call["name"].removeprefix("ask_")
            # every tool call needs a reply, or OpenAI-compatible endpoints reject the history
            if call["name"] not in {t.name for t in tools}:
                problems.append(f"supervisor: refused a call to {call['name']}, which is not one of its tools")
                replies.append(ToolMessage(f"Not run: {call['name']} is not one of your tools.", tool_call_id=call["id"]))
                continue
            if out_of_time():
                replies.append(ToolMessage("Not run: time limit reached.", tool_call_id=call["id"]))
                continue
            if calls >= config.max_specialist_calls:
                replies.append(ToolMessage("Not run: Specialist-call limit reached.", tool_call_id=call["id"]))
                continue
            calls += 1
            args = without_lone_surrogates(call["args"])
            service = service_named(args["service"], board)
            symptom = symptom_named(args["state_or_change"], service, board)
            finding = ask_specialist(
                Finding(specialist=specialist, hypothesis=f"{service} {symptom}", service=service, state_or_change=symptom,
                        signal=signal if isinstance(signal := args.get("signal"), str) else "", verdict="inconclusive", rationale=""),
                board, citations, raw)
            findings.append(finding)
            replies.append(ToolMessage(with_entries(finding, board, citations), tool_call_id=call["id"]))
        return {"messages": replies, "findings": findings, "specialist_calls": calls, "board": board[len(state["board"]):],
                "citations": citations[len(state["citations"]):], "raw": raw}

    def ask_specialist(asked: Finding, board: list[Evidence], citations: list[Citation], raw: dict[str, Any]) -> Finding:
        if asked.specialist in bound_models:
            before = len(citations)
            finding = run_specialist(asked, board, citations, raw)
            # a document is read whole; only what the Finding cites stays, so the board fits the next agent's context
            citations[before:] = [c for c in citations[before:] if c.id in finding.citation_ids]
            return finding
        return asked.model_copy(update={"rationale": "Specialist tools are not implemented yet."})

    def passed(findings: list[Finding], board: list[Evidence], citations: list[Citation]) -> bool:
        return any(g.label == "passed" for g in apply_gate(findings, board, citations, config.depends_on))

    def to_document(findings: list[Finding], board: list[Evidence]) -> list[Finding]:
        """Not one that is held back for another service: no documentation can make it pass."""
        return [f for f in undocumented(findings) if not failed_first(board, f, config.depends_on) and not order_unclear(board, f, config.depends_on)]

    def documentation(state: State) -> dict:
        """The fixed Knowledge step (ADR-0003): every Hypothesis that Evidence supports is checked against
        Reviewed Documentation, whether or not the Supervisor thinks of it. Before that, what failed first is tested."""
        calls, findings, messages = state["specialist_calls"], [], []
        board, citations, raw = list(state["board"]), list(state["citations"]), {}
        for service, symptom in to_check_first(state["findings"], board, config.depends_on):
            if out_of_time() or calls >= config.max_specialist_calls:
                break
            calls += 1
            finding = ask_specialist(Finding(specialist="infra", hypothesis=f"{service} {symptom}", service=service, state_or_change=symptom,
                                             verdict="inconclusive", rationale=""), board, citations, raw)
            findings.append(finding)
            messages.append(HumanMessage(f"Finding of the Infra Specialist: {with_entries(finding, board, citations)}"))
        for supported in to_document([*state["findings"], *findings], board):
            if out_of_time() or calls >= config.max_specialist_calls or passed([*state["findings"], *findings], board, citations):
                break
            calls += 1
            finding = ask_specialist(supported.model_copy(update={
                "specialist": "knowledge", "verdict": "inconclusive", "evidence_ids": [], "rationale": ""}), board, citations, raw)
            findings.append(finding)
            messages.append(HumanMessage(f"Finding of the Knowledge Specialist: {with_entries(finding, board, citations)}"))
        return {"messages": messages, "findings": findings, "specialist_calls": calls, "board": board[len(state["board"]):],
                "citations": citations[len(state["citations"]):], "raw": raw}

    def after_findings(state: State) -> str:
        if passed(state["findings"], state["board"], state["citations"]):
            return "passed"
        if out_of_time():
            return "time"
        if state["specialist_calls"] >= config.max_specialist_calls:
            return "limit"
        if "knowledge" in enabled and (to_document(state["findings"], state["board"]) or to_check_first(state["findings"], state["board"], config.depends_on)):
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
    graph.add_conditional_edges("documentation", after_findings, ["passed", "time", "limit", "documentation", "supervisor"])  # again when what it tested depends on another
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
    gate = apply_gate(final["findings"], final["board"], final["citations"], config.depends_on)
    accepted = next((g for g in gate if g.label == "passed"), None)
    return TriageReport(
        alert_titles=[a.title for a in alerts],
        verdict=accepted.verdict if accepted else "inconclusive",
        root_cause=accepted.hypothesis if accepted else None,
        root_cause_service=accepted.service if accepted else None,
        root_cause_state=accepted.state if accepted else None,
        gate=gate,
        citations=final["citations"],
        stop_reason=final["stop_reason"] or "supervisor_done",
        findings=final["findings"],
        evidence=final["board"],
        model_problems=problems,
        checks_made=[f"first look: {e.tool} {e.args['service']}" for e in board]
        + [f"{f.specialist}: {f.hypothesis}" for f in final["findings"]],
        suggested_next_checks=next_checks(final["messages"][-1]),
        sources_not_checked=not_checked(),
        without_root_cause=None if accepted else without_root_cause(final["board"], state_unread),
    )


def final_json(reply: AIMessage) -> dict[str, Any]:
    """The JSON object in a final answer, or {} when there is none."""
    match = re.search(r"\{.*\}", str(reply.content), re.DOTALL)  # models often wrap JSON in a code fence
    try:
        return without_lone_surrogates(json.loads(match.group(0))) if match else {}
    except (ValueError, RecursionError):  # not JSON, a number too long to convert, or brackets without end
        return {}


def is_supervisor_answer(reply: AIMessage) -> bool:
    return "hypothesis" in final_json(reply)  # it carries no Verdict: code decides that (ADR-0003)


def states_hypothesis(args: dict[str, Any]) -> bool:
    """Whether an ask_* call names a service and its state as text."""
    return all(isinstance(v := args.get(k), str) and v.strip() for k in ("service", "state_or_change"))


def service_named(text: str, board: list[Evidence]) -> str:
    """The service on the board that the model means by e.g. "the API container"; its own words when there is none."""
    said = " ".join(text.split())
    bare = re.sub(r"^the | (container|service)$", "", said.casefold())
    return next((name for e in board if (name := str(e.args.get("service"))).casefold() in (said.casefold(), bare)), said)


def symptom_named(text: str, service: str, board: list[Evidence]) -> str:
    """The state a Hypothesis is about, in the tools' own words. The model picks a symptom; when it writes something no
    tool can report ("down", "exited because the disk is full"), the main symptom the board shows is tested instead, so
    neither a Root Cause nor a refutation depends on how the model words it. Its own words when there is no symptom."""
    said = re.sub(r"[\W_]", "", text).casefold()
    shown = [s for e in board if e.args.get("service") == service for s in e.symptoms]
    ended = next((s for s in ENDED if s in shown), None)  # a proven state before "exited", when a later reading proved it
    if ended and said.startswith("restart"):  # that is how it came back; what took it down is the Hypothesis
        return ended
    fallback = "restarted" if said.startswith("restart") else " ".join(text.split())  # e.g. "restarts_15m is 1", not read yet
    return next((s for s in SYMPTOMS if s.replace("_", "") == said), ended or (shown[0] if shown else fallback))


def next_checks(last: AnyMessage) -> list[str]:
    """The Supervisor's suggestions from its final answer; none when the triage stopped before one."""
    checks = final_json(last).get("next_checks") if isinstance(last, AIMessage) else None
    return [str(c) for c in checks] if isinstance(checks, list) else []


def compact_evidence(entries: list[Evidence]) -> list[dict[str, Any]]:
    """What an agent needs of each entry; small, because its context is."""
    return [e.model_dump(mode="json", include={"id", "tool", "args", "data", "baseline", "symptom", "began_at"}) for e in entries]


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


def cited_ids(reply: AIMessage | None) -> set[str]:
    data = final_json(reply) if reply else {}
    lists = [data.get("evidence_ids"), data.get("citation_ids")]
    return {str(i) for ids in lists if isinstance(ids, list) for i in ids}


def read_finding(asked: Finding, reply: AIMessage, evidence: set[str], citations: set[str]) -> Finding | None:
    """asked, filled in from a Specialist's final JSON. Ids that may not be cited are dropped; None when unreadable."""
    data = final_json(reply)
    try:
        return Finding(**asked.model_dump() | {  # the Hypothesis stays as asked, not as the model restates it
            "verdict": data["verdict"],
            "evidence_ids": [i for i in data.get("evidence_ids", []) if i in evidence],
            "citation_ids": [i for i in data.get("citation_ids", []) if i in citations],
            # the prompt asks for these words in `sign` as well, which the Finding does not keep
            "rationale": ("No Precedent. " if str(data.get("sign")).casefold().startswith("no precedent") else "") + str(data.get("rationale", "")),
        })
    except (KeyError, TypeError, ValidationError):
        return None
