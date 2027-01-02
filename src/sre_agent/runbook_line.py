"""Does the Runbook line a Knowledge Specialist relies on exist, and does its sign fit the Evidence? (ADR-0003, issue #31)

Seen with a small model: it quoted the line for exit code 137 while the Evidence held no exit code at all."""

import re
from collections.abc import Iterable
from typing import Any

from sre_agent.report import NO_USABLE_ANSWER, Citation, Evidence, Finding, split_words
from sre_agent.tree import ENDED, SIGKILL_CODE, UNEXPLAINED, standing

PROVEN_ENDS = set(ENDED) - set(UNEXPLAINED)

# How Runbooks write a state or how a service ended, in split_words() form.
_STATES = {"out of memory": "oom_killed", "oom killed": "oom_killed", "restarting": "restarting", "restarted": "restarting",
           "unhealthy": "unhealthy", "stopped": "stopped", "crashed": "crashed", "running": "running", "exited": "exited",
           "killed": "killed", "paused": "paused", "up": "running", "not listed": "removed", "not known": "unknown",
           "stopped by force": "force_killed", "host out of memory": "host_out_of_memory"}
_STATE = rf"({'|'.join(sorted(_STATES, key=len, reverse=True))})\b"
# "exit code 0", "Exited (137)", "exit status is 1 or 2"; not "exited 5 minutes ago", "exit code 1 to 127" or "exit code other than 0"
_EXIT_CODE = re.compile(r"\bexit(?:ed|s)?(?: with)?(?: codes?| status)?(?: is| was| of)?[\s:=(]{1,3}"
                        r"(\d{1,3}(?:(?:,| or| and|,? or) ?\d{1,3})*)\b(?! ?(?:-|to\b|s\b|sec|min|hour|day|times))")
_ANY_OTHER_CODE = re.compile(r"\b(?:any|every|all) other (?:exit )?(?:number|code|status|value)s?\b")
_OOM_FLAG = re.compile(r"\boom killed(?: is|:)? ?=? ?(true|false)\b")


def line_problem(finding: Finding, sign: Any, readable: list[Citation], board: list[Evidence],
                 services: Iterable[str] = ()) -> tuple[str | None, list[str]]:
    """What is wrong with the quoted line, or None, and the ids of the sections that hold it. readable: the sections read for
    this Hypothesis. services: the names a line can be about. A line without an exit code or a state cannot contradict anything,
    so it only has to exist."""
    cited = [c for c in readable if c.id in finding.citation_ids]
    if not (isinstance(sign, str) and _plain(sign)):
        # nothing to choose between when the cited section is one line
        if any(len(_lines(c.quote)) != 1 for c in cited):
            return "`sign` is missing; copy the one line of the section you rely on into it", finding.citation_ids
        holding = {c.id: _lines(c.quote) for c in cited}
    else:
        holding = {c.id: lines for c in readable if (lines := _quoted(c.quote, sign)) is not None}
        if not holding:
            return "`sign` is not in a section you read for this Hypothesis; copy the line exactly, word for word", finding.citation_ids
        if chosen := {i: lines for i, lines in holding.items() if i in finding.citation_ids}:
            holding = chosen
    if len({tuple(map(_plain, lines)) for lines in holding.values()}) > 1 or any(lines == [] for lines in holding.values()):
        return "`sign` fits several lines; copy the whole line you rely on", finding.citation_ids
    lines = next(iter(holding.values()))
    if lines and all(map(_introduces, lines)):
        return "that line only introduces a list; copy the item under it that fits the Evidence", finding.citation_ids
    entry = _reading(finding, board)
    # Documentation about another state is how a wrong Hypothesis is refuted. A state the Evidence shows cannot be.
    if finding.verdict == "supported" or any(e.onset_of(finding) for e in board):
        for line in lines:
            if others := {s for s in services if s != finding.service and _marks(line, s)} if not _names(line, finding.service) else ():
                return f"that line is about {' and '.join(sorted(others))}, not {finding.service}; choose the line that fits the Evidence", finding.citation_ids
            if problem := _contradiction(line, entry):
                return problem, finding.citation_ids
        # Any true line contradicts nothing, even "Owner: ...". A document that sorts causes by exit code has the sign there.
        sources = {c.source for c in readable if c.id in holding}
        deciding = {c.id for c in readable if c.source in sources and _sorts_by_exit_code(c)}
        code = entry.data["exit_code"] if entry else None
        if any(_ANY_OTHER_CODE.search(_plain(line)) for line in lines) and any(code in _codes(_plain(c.quote)) for c in readable if c.id in deciding):
            return f"that line is about any other exit code, but the section has a line for exit code {code}; choose that one", finding.citation_ids
        if any(_ANY_OTHER_CODE.search(_plain(line)) for line in lines) and not _ended_by_itself(entry):
            return "that line is about a service that ended by itself, which the Evidence does not show", finding.citation_ids
        if deciding and not deciding & holding.keys():
            return "that line is not in the section that tells the causes apart; choose the line there that fits the Evidence", finding.citation_ids
    return None, list(holding)


def settled_by(finding: Finding, citations: list[Citation], board: list[Evidence]) -> list[str]:
    """The sections, in a document the Finding cites, that list the exit code of the state the Evidence shows, or that have a
    line for any other code when the logs prove a crash. Whether two values are the same is not left to a model: a small one
    gave every Verdict on one line. None: its own Verdict counts."""
    entry = _reading(finding, board)
    if entry is None or entry.onset_of(finding) != "new" or entry.data["exit_code"] is None:
        return []
    code = entry.data["exit_code"]
    crashed = finding.state_or_change == "crashed"
    # with another service down as well, a document that sends the reader there is a reason to refute, so the Verdict stays the model's
    if crashed and any(s in e.symptoms for e in standing(board) if e.args.get("service") != finding.service and "exit_code" in e.data for s in ENDED):
        return []
    if "no precedent" in finding.rationale.casefold() or NO_USABLE_ANSWER in finding.rationale:  # a reason may stand before it
        return []
    # shortcut: that the document is about this service is the model's word; compare it too once a second Runbook lists exit codes
    sources = {c.source for c in citations if c.id in finding.citation_ids}
    return [c.id for c in citations if c.source in sources and _sorts_by_exit_code(c)
            and any((code in _codes(_plain(line)) or (crashed and code not in _codes(_plain(c.quote)) and _ANY_OTHER_CODE.search(_plain(line))))
                    and not _contradiction(line, entry) for line in _lines(c.quote))]


def _reading(finding: Finding, board: list[Evidence]) -> Evidence | None:
    """The reading of the service's state to compare with: the latest, as 137 fits a stop, a kill and out of memory alike and an
    earlier one may have had less of the log. An earlier one that shows the claimed state, when the latest shows no proven end:
    a log can fail on the second read, and a service can be up again. That disproves nothing."""
    readings = [e for e in standing(board) if e.args.get("service") == finding.service and "exit_code" in e.data]
    if readings and not PROVEN_ENDS & readings[-1].symptoms.keys():
        return next((e for e in reversed(readings) if e.onset_of(finding)), readings[-1])
    return readings[-1] if readings else None


def fitting_lines(finding: Finding, readable: list[Citation], board: list[Evidence]) -> list[str]:
    """What to choose from after a refusal: the lines listed next to the exit codes, without those the Evidence contradicts;
    only the ones that name its exit code or its state when there are any. The choice stays the Specialist's."""
    entry, service = _reading(finding, board), finding.service
    listed = [line for c in readable if _sorts_by_exit_code(c) for block in re.split(r"\n\s*\n", c.quote) if _codes(_plain(block))
              for line in _lines(block) if not _introduces(line) and not _contradiction(line, entry)
              and not (_ANY_OTHER_CODE.search(_plain(line)) and entry and (entry.data["exit_code"] in _codes(_plain(c.quote)) or not _ended_by_itself(entry)))]
    # one that names a state and is still here names the right one
    return [line.strip() for line in listed if _codes(_plain(line)) or _states(line, service) - {"exited"}] or [line.strip() for line in listed]


def _ended_by_itself(entry: Evidence | None) -> bool:
    return entry is None or not {"stopped", "killed", "oom_killed"} & entry.symptoms.keys()


def _codes(text: str) -> set[int]:
    return {int(n) for m in _EXIT_CODE.finditer(text) for n in re.findall(r"\d+", m.group(1))}


def _names(line: str, service: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(split_words(service).casefold())}(?!\w)", _plain(line).casefold()))


def _marks(line: str, service: str) -> bool:
    """Whether the line is marked with a state of this service by name, as in `worker crashed`."""
    return any(re.match(rf"(?:the )?{re.escape(split_words(service))} (?:is |was |has )?{_STATE}", _plain(m)) for m in re.findall(r"`([^`]+)`", line))


def _states(line: str, service: str) -> set[str]:
    """Only a state the line is marked with is its sign; the same word in running text can mean anything ("not stopped")."""
    marked = [_plain(m) for m in re.findall(r"`([^`]+)`|\*\*(.+?)\*\*", line) for m in m if m] + re.findall(rf"\bstate(?: is|:|=)? {_STATE}", _plain(line))
    sign = rf"(?:(?:the )?{re.escape(split_words(service))} (?:is |was |has )?)?{_STATE}"  # "The worker crashed" names one as well
    # `up` alone is the name of a metric
    return {_STATES[m.group(1)] for mark in marked if mark != "up" and (m := re.match(sign, mark)) and not _OOM_FLAG.match(mark)}


def _sorts_by_exit_code(section: Citation) -> bool:
    return len(_codes(_plain(section.quote))) > 1


def _plain(text: str) -> str:
    """Without Markdown, list markers, case and line breaks, which models drop or change when they copy."""
    text = re.sub(r"^[ \t]*(?:(?:[-+*>#]+|\d+\.)[ \t]+)+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[`*\\]", "", text).translate(str.maketrans("“”‘’–—", "\"\"''--"))
    return " ".join(split_words(text).split())


def _words(text: str) -> str:
    """For finding a copied line: a small model drops a colon or a comma, but every word and number has to be there."""
    return re.sub(r"[:;,.]+(?=\s|$)", "", _plain(text).strip(" \"'.,;:"))


def _lines(quote: str) -> list[str]:
    return [line for line in quote.splitlines() if _plain(line)]


def _quoted(quote: str, sign: str) -> list[str] | None:
    """The lines of the section that the sign was copied from; None when it is not there, [] when it fits several places."""
    wanted = _words(sign)
    text, spans = "", []
    for line in _lines(quote):
        start = len(text)
        text += _words(line) + " "
        spans.append((start, len(text) - 1, line))
    places = [[line for start, end, line in spans if start < m.end() and m.start() < end]
              for m in re.finditer(rf"(?<!\w){re.escape(wanted)}(?!\w)", text)] if wanted else []
    if not places:
        return _whole_lines(quote, wanted)
    return places[0] if all(p == places[0] for p in places) else []


def _whole_lines(quote: str, wanted: str) -> list[str] | None:
    """A list item copied together with the line that introduces its list, without the items between them. Only whole lines
    count: halves of two lines make a sentence that the document does not say."""
    rest, used = wanted, []
    for line in _lines(quote):
        if (whole := _words(line)) and whole in rest:
            rest = rest.replace(whole, " ", 1)
            used.append(line)
    return used if used and not re.search(r"\w", rest) else None


def _introduces(line: str) -> bool:
    return _plain(line).endswith(":")


def _contradiction(line: str, entry: Evidence | None) -> str | None:
    text = _plain(line)
    data = entry.data if entry else {}
    codes = _codes(text)
    if codes and data.get("exit_code") not in codes:
        shown = "no exit code" if data.get("exit_code") is None else f"exit code {data['exit_code']}"
        return f"that line is about exit code {' or '.join(map(str, sorted(codes)))}, but the Evidence shows {shown}; choose the line that fits the Evidence"
    if entry is None:
        return None
    fits = {str(data.get("state")), str(data.get("ended_as")), *entry.symptoms, *entry.confirmed}
    if fits & {*ENDED}:
        fits.add("exited")
    if data.get("exit_code") == SIGKILL_CODE:
        fits.add("killed")
    flag = _OOM_FLAG.search(text)
    if flag and (flag.group(1) == "true") != ("oom_killed" in fits):
        return f"that line is about a service {'' if flag.group(1) == 'true' else 'not '}out of memory, which the Evidence does not show; choose the line that fits the Evidence"
    named = _states(line, entry.args["service"])
    if flag:
        named.discard("oom_killed")
    if named and not named & fits:
        return f"that line is about {' or '.join(map(split_words, sorted(named)))}, but the Evidence shows {split_words(str(data.get('state')))}; choose the line that fits the Evidence"
    return None
