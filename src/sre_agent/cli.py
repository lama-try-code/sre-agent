"""Thin shell over triage(): parse args, load config, write the report. No logic of its own."""

import argparse
import json
import sys
import tomllib
from pathlib import Path

from sre_agent.alert import alert_from_text, alerts_from_alertmanager
from sre_agent.infra import DockerSource, PrometheusSource
from sre_agent.model import build_chat_model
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
    args = parser.parse_args(argv)

    if args.alert:
        try:
            alerts = alerts_from_alertmanager(json.loads(args.alert.read_text(encoding="utf-8")))
        except ValueError as e:  # json.JSONDecodeError is a ValueError too
            sys.exit(f"error: {args.alert}: {e}")
    else:
        alerts = [alert_from_text(args.text)]

    cfg = tomllib.loads(args.config.read_text(encoding="utf-8"))
    config = TriageConfig(
        **cfg.get("triage", {}),
        supervisor_prompt=_prompt(cfg, "supervisor"),
        infra_prompt=_prompt(cfg, "infra"),
    )
    report = triage(alerts, config, model=build_chat_model(cfg["model"]), adapters=_adapters(cfg.get("sources", {})))

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_text(report.to_markdown(), encoding="utf-8")
    (args.out / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
    print(f"{report.verdict}: wrote {args.out / 'report.md'} and {args.out / 'report.json'}")


def _prompt(cfg: dict, agent: str) -> str | None:
    path = Path(cfg.get("prompts", {}).get(agent, f"prompts/{agent}.md"))
    if not path.exists():
        print(f"warning: {path} not found, the {agent} agent runs without a system prompt", file=sys.stderr)
        return None
    return path.read_text(encoding="utf-8")


def _adapters(sources: dict) -> dict:
    """Only sources present in [sources.*] are built; the rest are reported as not checked."""
    adapters = {}
    if "docker" in sources:
        adapters["docker"] = DockerSource(sources["docker"]["containers"])
    if "prometheus" in sources:
        adapters["prometheus"] = PrometheusSource(sources["prometheus"]["url"], sources["prometheus"]["jobs"])
    return adapters
