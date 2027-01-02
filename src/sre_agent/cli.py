"""Thin shell over triage(): parse args, load config, write the report. No logic of its own."""

import argparse
import json
import os
import sys
import tomllib
from pathlib import Path

from sre_agent.alert import alert_from_text, alerts_from_alertmanager
from sre_agent.docker import DockerSource
from sre_agent.docker_desktop import DockerDesktopSource
from sre_agent.journald import JournaldSource
from sre_agent.knowledge import KnowledgeSource, load_runbooks
from sre_agent.loki import LokiSource
from sre_agent.model import build_chat_model
from sre_agent.prometheus import PrometheusSource
from sre_agent.triage import TriageConfig, triage


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="sre-agent")
    sub = parser.add_subparsers(dest="command", required=True)
    t = sub.add_parser("triage", help="triage an Alert given as free text or an Alertmanager file")
    src = t.add_mutually_exclusive_group(required=True)
    src.add_argument("text", nargs="?")
    src.add_argument("--alert", type=Path, help="Alertmanager webhook payload (JSON); every Alert in it is triaged")
    t.add_argument("--config", type=Path, default=Path("sre-agent.toml"))
    t.add_argument("--out", type=Path, default=Path("reports"))
    kb = sub.add_parser("kb", help="manage the Knowledge Base").add_subparsers(dest="kb_command", required=True)
    load = kb.add_parser("load", help="load a Markdown Runbook, or every one in a folder")
    load.add_argument("path", type=Path)
    load.add_argument("--reviewer", required=True, help="who vetted these Runbooks; shown with each Citation")
    load.add_argument("--config", type=Path, default=Path("sre-agent.toml"))
    args = parser.parse_args(argv)

    if args.command == "kb":
        _load(args)
        return

    if args.alert:
        try:
            alerts = alerts_from_alertmanager(json.loads(args.alert.read_text(encoding="utf-8")))
        except ValueError as e:  # json.JSONDecodeError is a ValueError too
            sys.exit(f"error: {args.alert}: {e}")
    else:
        alerts = [alert_from_text(args.text)]

    cfg = tomllib.loads(args.config.read_text(encoding="utf-8"))
    report = triage(alerts, triage_config(cfg), model=build_chat_model(cfg["model"]), adapters=build_adapters(cfg.get("sources", {})))

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_text(report.to_markdown(), encoding="utf-8")
    (args.out / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
    print(f"{report.verdict}: wrote {args.out / 'report.md'} and {args.out / 'report.json'}")


def _load(args: argparse.Namespace) -> None:
    source = tomllib.loads(args.config.read_text(encoding="utf-8")).get("sources", {}).get("knowledge_base")
    if source is None:
        sys.exit(f"error: {args.config} has no [sources.knowledge_base]")
    try:
        count = load_runbooks(Path(source["path"]), args.path, args.reviewer)
    except ValueError as e:
        sys.exit(f"error: {e}")
    print(f"loaded {count} Runbook{'s' if count != 1 else ''} into {source['path']}")


def triage_config(cfg: dict) -> TriageConfig:
    return TriageConfig(
        **cfg.get("triage", {}),
        supervisor_prompt=_prompt(cfg, "supervisor"),
        infra_prompt=_prompt(cfg, "infra"),
        knowledge_prompt=_prompt(cfg, "knowledge"),
        onset=cfg.get("onset", {}),
        depends_on=_dependencies(cfg),
    )


def _dependencies(cfg: dict) -> dict[str, list[str]]:
    """The [depends_on] section. A misspelled service would silently name the wrong Root Cause."""
    known = {name for source in cfg.get("sources", {}).values() for names in source.values() if isinstance(names, dict) for name in names}
    depends_on = cfg.get("depends_on", {})
    if any(not isinstance(needed, list) for needed in depends_on.values()):
        raise ValueError("depends_on: write a list of services, as in worker = [\"redis\"]")
    if unknown := {*depends_on, *(name for needed in depends_on.values() for name in needed)} - known:
        raise ValueError(f"depends_on: {sorted(unknown)} not among the configured services {sorted(known)}")
    return depends_on


def _prompt(cfg: dict, agent: str) -> str | None:
    path = Path(cfg.get("prompts", {}).get(agent, f"prompts/{agent}.md"))
    if not path.exists():
        print(f"warning: {path} not found, the {agent} agent runs without a system prompt", file=sys.stderr)
        return None
    return path.read_text(encoding="utf-8")


def build_adapters(sources: dict) -> dict:
    """Only sources present in [sources.*] are built; the rest are reported as not checked."""
    adapters = {}
    if "docker" in sources:
        adapters["docker"] = DockerSource(sources["docker"]["containers"])
    if "prometheus" in sources:
        adapters["prometheus"] = PrometheusSource(sources["prometheus"]["url"], sources["prometheus"]["jobs"])
    inspect = DockerSource({}).inspect  # the log sources recognise a container by its id
    if "docker_desktop_log" in sources:
        log = Path(os.path.expandvars(sources["docker_desktop_log"]["path"]))
        adapters["docker_desktop_log"] = DockerDesktopSource(log, sources["docker_desktop_log"]["containers"], inspect)
    if "journald" in sources:
        adapters["journald"] = JournaldSource(sources["journald"]["containers"], inspect)
    if "loki" in sources:
        adapters["loki"] = LokiSource(sources["loki"]["url"], sources["loki"]["services"])
    if "knowledge_base" in sources:
        path = Path(sources["knowledge_base"]["path"])
        if path.exists():
            adapters["knowledge_base"] = KnowledgeSource(path)
        else:
            print(f"warning: no Knowledge Base at {path}, so nothing can be supported; run `sre-agent kb load <folder>`", file=sys.stderr)
    return adapters
