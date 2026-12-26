"""Knowledge Base (ADR-0005): one SQLite file with FTS5, and the Knowledge Specialist's read-only tools."""

import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from langchain_core.tools import StructuredTool

# A section is relevant when it holds more than this share of the query's words. BM25 only ranks: its score
# depends on how many sections exist (a full match in a one-document base scores about 0), so it cannot say
# "nothing relevant".
MIN_RELEVANCE = 0.5
MAX_RESULTS = 5
STOPWORDS = frozenset(["a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "in", "is", "it", "its", "not", "of", "on", "or", "that", "the", "to", "was", "were", "with"])
TIMESTAMP = r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d\S*"


@dataclass(frozen=True)
class KnowledgeSource:
    path: Path
    specialist: Literal["knowledge"] = "knowledge"


def load_runbooks(db: Path, path: Path, reviewer: str | None = None) -> int:
    """Load one Markdown Runbook, or every one under a folder; a Runbook loaded before is replaced.
    Returns the number of Runbooks."""
    files = sorted(f for f in path.rglob("*.md") if f.is_file()) if path.is_dir() else [path]
    if not files:
        raise ValueError(f"no Markdown files in {path}")
    root = path if path.is_dir() else path.parent
    runbooks = {file.relative_to(root).as_posix(): _sections(file) for file in files}  # all readable before any is stored
    try:
        with closing(sqlite3.connect(db)) as con, con:
            con.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS sections USING fts5"
                "(heading, body, kind UNINDEXED, source UNINDEXED, reviewer UNINDEXED, tokenize = 'porter unicode61')"
            )
            for source, sections in runbooks.items():
                con.execute("DELETE FROM sections WHERE source = ?", (source,))
                con.executemany(
                    "INSERT INTO sections (heading, body, kind, source, reviewer) VALUES (?, ?, 'runbook', ?, ?)",
                    [(heading, body, source, reviewer) for heading, body in sections],
                )
    except sqlite3.Error as e:
        raise ValueError(f"Knowledge Base {db} could not be written: {e}") from e
    return len(runbooks)


def _sections(file: Path) -> list[tuple[str, str]]:
    try:
        text = file.read_text(encoding="utf-8-sig")
    except OSError as e:
        raise ValueError(f"{file} could not be read: {e.strerror}") from e
    except UnicodeDecodeError as e:
        raise ValueError(f"{file} is not UTF-8 text") from e
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.DOTALL)  # YAML front matter
    if text.lstrip().startswith("# Triage Report"):
        raise ValueError(f"{file} is a Triage Report; it is not reviewed documentation until a person accepts it (ADR-0006)")
    # shortcut: a line starting with "## " inside a code block also splits; use a Markdown parser if Runbooks need it
    intro, *parts = re.split(r"^## ", text, flags=re.MULTILINE)
    title_line, _, intro_body = intro.strip().partition("\n")
    title = title_line.removeprefix("# ").strip() or file.stem
    sections = [(title, intro_body.strip())]
    for part in parts:
        heading, _, body = part.partition("\n")
        sections.append((f"{title}: {heading.strip()}", body.strip()))
    sections = [(heading, body) for heading, body in sections if body]
    if not sections:
        raise ValueError(f"{file} has no text under a heading")
    return sections


def check_knowledge_base(kb: KnowledgeSource) -> None:
    """Raise ValueError when nothing can be read from it, so it is not mistaken for missing documentation."""
    _query(kb, lambda con: con.execute("SELECT rowid FROM sections LIMIT 1").fetchone())


def build_knowledge_tools(adapters: dict[str, Any]) -> list[StructuredTool]:
    kb = k if isinstance(k := adapters.get("knowledge_base"), KnowledgeSource) else None
    if kb is None:
        return []
    # Agents copy whole board entries into a query. A service's name and a time say nothing about what went wrong.
    services = [name for a in adapters.values() for name in (getattr(a, "services", None) or getattr(a, "jobs", None) or ())]
    noise = re.compile("|".join([TIMESTAMP, *(rf"(?<![\w-]){re.escape(name)}(?![\w-])" for name in services)]), re.IGNORECASE)
    found: dict[int, tuple[str, str]] = {}  # only a section a search judged relevant can be read, and so cited

    def search_knowledge_base(query: str) -> list[dict[str, Any]]:
        # shortcut: one query per word; fine for a team's Runbooks, use fts5vocab if the base grows large
        terms = {}  # what counts as one word -> how FTS5 looks for it
        for word in re.findall(r"\w*[^\W_]\w*", noise.sub(" ", query)):
            if word.lower() not in STOPWORDS:
                # tools and Runbooks join an identifier's words differently: oom_killed, OOMKilled
                apart = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|_+", " ", word).strip().lower()
                terms[apart.replace(" ", "")] = f'"{apart}" OR "{apart.replace(" ", "")}"'
        # a missing number (exit code, signal) does not count against a section: Runbooks rarely give every value
        expected = {w for w in terms if not w.isdigit()}
        if not terms:
            return []

        def read(con: sqlite3.Connection) -> list[dict[str, Any]]:
            hits: dict[int, set[str]] = {}
            for word, spellings in terms.items():
                for (rowid,) in con.execute("SELECT rowid FROM sections WHERE sections MATCH ?", (spellings,)):
                    hits.setdefault(rowid, set()).add(word)
            rows = con.execute(
                "SELECT rowid AS section, heading, kind, source, reviewer FROM sections WHERE sections MATCH ? ORDER BY bm25(sections)",
                (" OR ".join(terms.values()),),
            )
            share = {rowid: len(found_words) / len(found_words | expected) for rowid, found_words in hits.items()}
            relevant = [dict(r) | {"relevance": round(share[r["section"]], 2)} for r in rows if share[r["section"]] > MIN_RELEVANCE]
            return relevant[:MAX_RESULTS]

        results = _query(kb, read)
        found.update({r["section"]: (r["source"], r["heading"]) for r in results})
        return results

    def read_document(section: int) -> list[dict[str, Any]]:
        if section not in found:
            raise ValueError(f"section {section} was not returned by a search; search first")
        rows = _query(kb, lambda con: con.execute(
            "SELECT rowid, heading, kind, source, reviewer, body AS quote FROM sections WHERE source = ? ORDER BY rowid",
            (found[section][0],)).fetchall())
        if (section, found[section][1]) not in [(r["rowid"], r["heading"]) for r in rows]:
            raise ValueError(f"section {section} changed since the search; search again")
        return [{k: r[k] for k in r.keys() if k != "rowid"} for r in rows]  # noqa: SIM118 - sqlite3.Row iterates values

    return [
        StructuredTool.from_function(
            search_knowledge_base,
            description="Ranked sections of Runbooks and Accepted Postmortems that hold the query's words, with kind, source, "
            "reviewer and relevance (the share of the words found). No Precedent when nothing is relevant enough.",
        ),
        StructuredTool.from_function(
            read_document,
            description="The whole document that holds a `section` a search returned: every section with its exact text and its own Citation id.",
        ),
    ]


def _query[T](kb: KnowledgeSource, read: Callable[[sqlite3.Connection], T]) -> T:
    try:
        with closing(sqlite3.connect(f"{kb.path.resolve().as_uri()}?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            return read(con)
    except sqlite3.Error as e:
        raise ValueError(f"Knowledge Base {kb.path} could not be read: {e}") from e
