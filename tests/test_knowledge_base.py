"""Adapter contract for the Knowledge Base: real SQLite FTS5 files, no fakes."""

import pytest

from sre_agent.infra import DockerSource
from sre_agent.knowledge import KnowledgeSource, build_knowledge_tools, load_runbooks

STOPPED = """# Service container stopped

## Signs

The container state is `stopped` with exit code 0, while `up` was 1 before.

## Response

Start the container again with your compose tooling.
"""
DISK = """# Disk full

## Signs

Writes fail with `ENOSPC: no space left on device`.
"""


@pytest.fixture
def kb(tmp_path):
    docs = tmp_path / "runbooks"
    docs.mkdir()
    (docs / "stopped.md").write_text(STOPPED, encoding="utf-8")
    (docs / "disk.md").write_text(DISK, encoding="utf-8")
    load_runbooks(tmp_path / "kb.db", docs, reviewer="Lam Do")
    return KnowledgeSource(tmp_path / "kb.db")


def tools(kb):
    return {t.name: t.func for t in build_knowledge_tools({"knowledge_base": kb})}


def test_search_ranks_the_matching_section_first_with_its_metadata(kb):
    first = tools(kb)["search_knowledge_base"]("api container stopped")[0]

    assert (first["kind"], first["source"], first["reviewer"]) == ("runbook", "stopped.md", "Lam Do")
    assert first["heading"] == "Service container stopped: Signs"
    assert first["relevance"] == 0.67  # "container" and "stopped" of three words


def test_search_matches_word_forms_and_exact_error_strings(kb):
    search = tools(kb)["search_knowledge_base"]

    assert search("container stopping")[0]["source"] == "stopped.md"
    assert search("ENOSPC: no space left on device")[0]["source"] == "disk.md"


def test_service_names_and_timestamps_copied_from_the_board_do_not_hide_a_match(kb):
    docker = DockerSource({"api": "sandbox-api-1"})
    search = {t.name: t.func for t in build_knowledge_tools({"knowledge_base": kb, "docker": docker})}["search_knowledge_base"]

    assert search("api stopped finished_at 2026-12-26T15:20:36.145322509Z state")[0]["source"] == "stopped.md"
    assert search("api") == []  # a service name alone matches nothing


@pytest.mark.parametrize("query", ["certificate expired on api", 'x" OR stopped NEAR(', "", "the of and"])
def test_nothing_relevant_enough_is_no_precedent(kb, query):
    assert tools(kb)["search_knowledge_base"](query) == []


def test_reading_a_found_section_gives_its_exact_text(kb):
    t = tools(kb)
    section = t["search_knowledge_base"]("container stopped")[0]["section"]

    read = t["read_document_section"](section)

    assert read["quote"] == "The container state is `stopped` with exit code 0, while `up` was 1 before."
    assert (read["kind"], read["source"], read["reviewer"]) == ("runbook", "stopped.md", "Lam Do")


def test_a_section_no_search_returned_cannot_be_read(kb):
    with pytest.raises(ValueError, match="search first"):
        tools(kb)["read_document_section"](1)


def test_loading_again_replaces_a_runbook_instead_of_duplicating_it(kb, tmp_path):
    changed = tmp_path / "runbooks" / "stopped.md"
    changed.write_text(STOPPED.replace("exit code 0", "exit code zero"), encoding="utf-8")

    load_runbooks(kb.path, tmp_path / "runbooks")

    found = [s for s in tools(kb)["search_knowledge_base"]("container stopped") if s["heading"].endswith("Signs")]
    assert len(found) == 1
    assert found[0]["reviewer"] is None


def test_a_folder_without_runbooks_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="no Markdown"):
        load_runbooks(tmp_path / "kb.db", tmp_path)


def test_a_missing_knowledge_base_is_a_readable_error_not_a_new_empty_file(tmp_path):
    with pytest.raises(ValueError, match="Knowledge Base"):
        tools(KnowledgeSource(tmp_path / "none.db"))["search_knowledge_base"]("container stopped")
    assert not (tmp_path / "none.db").exists()
