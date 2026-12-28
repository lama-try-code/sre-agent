"""Keeps docs/agents/adr-checks.md true: every ADR is listed and every test it names exists."""

import re
from pathlib import Path

import test_infra_adapters as fx
from fake_logs import FakeLogSource

from sre_agent.infra import build_infra_tools
from sre_agent.knowledge import KnowledgeSource, build_knowledge_tools

ROOT = Path(__file__).parent.parent


def test_every_adr_is_listed_with_tests_that_exist():
    table = (ROOT / "docs/agents/adr-checks.md").read_text(encoding="utf-8")
    tests = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "tests").glob("test_*.py"))

    adrs = {p.name[:4] for p in (ROOT / "docs/adr").glob("*.md")}
    assert adrs == set(re.findall(r"^\| (\d{4}) \|", table, re.MULTILINE))
    assert [name for name in re.findall(r"`(test_\w+)`", table) if f"def {name}(" not in tests] == []


def test_the_documents_agents_md_points_to_exist():
    paths = re.findall(r"`(docs/[^`]+|[A-Z]+\.md)`", (ROOT / "AGENTS.md").read_text(encoding="utf-8"))

    assert paths and [p for p in paths if not (ROOT / p).exists()] == []


def test_specialists_get_only_their_own_read_tools():
    # a new tool must be added here on purpose, after checking that it only reads (ADR-0004).
    # A write tool must also be refused in eval mode, which needs a mechanism that does not exist yet.
    sources = {"docker": fx.docker("docker_inspect_api_running.json"), "prometheus": fx.was_up(), "knowledge_base": KnowledgeSource("kb.db"),
               "host_log": FakeLogSource({"api": []})}

    assert {t.name for t in build_infra_tools(sources, fx.ALERT_START)} == {"service_status", "restart_count", "log_events"}
    assert {t.name for t in build_knowledge_tools(sources)} == {"search_knowledge_base", "read_document"}
