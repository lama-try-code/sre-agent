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


@pytest.mark.parametrize(("written", "query"), [
    ("OOMKilled", "oom_killed"), ("oom_killed", "OOMKilled"), ("exitCode", "exit_code"), ("OOMKilled", "api oom_killed 9")])
def test_an_identifier_is_found_however_its_words_are_joined(tmp_path, written, query):
    (tmp_path / "memory.md").write_text(f"# Memory\n\nDocker shows `{written}`.\n", encoding="utf-8")
    load_runbooks(tmp_path / "kb.db", tmp_path / "memory.md")
    docker = DockerSource({"api": "sandbox-api-1"})
    search = {t.name: t.func for t in build_knowledge_tools({"knowledge_base": KnowledgeSource(tmp_path / "kb.db"), "docker": docker})}["search_knowledge_base"]

    assert [s["source"] for s in search(query)] == ["memory.md"]


def test_a_number_counts_when_found_and_not_against_a_section_when_missing(kb):
    search = tools(kb)["search_knowledge_base"]

    assert search("stopped 9")[0]["relevance"] == 1.0
    assert search("stopped finished_at 0")[0]["relevance"] == 0.67
    assert search("certificate 0") == []  # a number is not enough to outweigh the missing word


def test_service_names_and_timestamps_copied_from_the_board_do_not_hide_a_match(kb):
    docker = DockerSource({"api": "sandbox-api-1"})
    search = {t.name: t.func for t in build_knowledge_tools({"knowledge_base": kb, "docker": docker})}["search_knowledge_base"]

    assert search("api stopped finished_at 2026-12-26T15:20:36.145322509Z state")[0]["source"] == "stopped.md"
    assert search("api") == []  # a service name alone matches nothing


@pytest.mark.parametrize("query", ["certificate expired on api", 'x" OR stopped NEAR(', "", "the of and", "_ __"])
def test_nothing_relevant_enough_is_no_precedent(kb, query):
    assert tools(kb)["search_knowledge_base"](query) == []


def test_reading_gives_every_section_of_that_document_with_its_exact_text(kb):
    t = tools(kb)
    section = t["search_knowledge_base"]("container stopped")[0]["section"]

    signs, response = t["read_document"](section)

    assert signs["quote"] == "The container state is `stopped` with exit code 0, while `up` was 1 before."
    assert (signs["kind"], signs["source"], signs["reviewer"]) == ("runbook", "stopped.md", "Lam Do")
    assert (response["heading"], response["quote"]) == (
        "Service container stopped: Response", "Start the container again with your compose tooling.")


def test_a_section_no_search_returned_cannot_be_read(kb):
    with pytest.raises(ValueError, match="search first"):
        tools(kb)["read_document"](1)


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


def test_a_service_name_with_punctuation_does_not_hide_a_match(kb):
    docker = DockerSource({"order-api": "c"})
    search = {t.name: t.func for t in build_knowledge_tools({"knowledge_base": kb, "docker": docker})}["search_knowledge_base"]

    assert search("order-api stopped")[0]["source"] == "stopped.md"


def test_a_section_that_a_reload_replaced_between_search_and_read_is_an_error_not_another_passage(kb, tmp_path):
    t = tools(kb)
    section = t["search_knowledge_base"]("ENOSPC no space left")[0]["section"]
    (tmp_path / "other.md").write_text("# Certificate expiry\n\nRenew it.\n", encoding="utf-8")
    kb.path.unlink()
    load_runbooks(kb.path, tmp_path / "other.md")

    with pytest.raises(ValueError, match="changed"):
        t["read_document"](section)


def test_a_file_is_read_with_its_bom_and_front_matter_left_out(tmp_path):
    (tmp_path / "r.md").write_text("---\nowner: sre\n---\n# Stopped\n\nThe container stopped.\n", encoding="utf-8-sig")
    load_runbooks(tmp_path / "kb.db", tmp_path / "r.md")

    assert tools(KnowledgeSource(tmp_path / "kb.db"))["search_knowledge_base"]("container stopped")[0]["heading"] == "Stopped"


@pytest.mark.parametrize(("content", "reason"), [
    (b"", "no text"),
    ("# Stopped\n\ntext".encode("utf-16"), "UTF-8"),
    (b"# Triage Report\n\n**Verdict:** supported\n", "reviewed"),  # ADR-0006
])
def test_a_file_that_cannot_be_reviewed_documentation_is_refused_by_name(tmp_path, content, reason):
    (tmp_path / "r.md").write_bytes(content)

    with pytest.raises(ValueError, match=f"r.md.*{reason}"):
        load_runbooks(tmp_path / "kb.db", tmp_path / "r.md")


def test_a_corrupt_database_is_a_readable_error_when_loading(kb, tmp_path):
    kb.path.write_bytes(b"not a database, just some text that is long enough")

    with pytest.raises(ValueError, match="kb.db"):
        load_runbooks(kb.path, tmp_path / "runbooks")
