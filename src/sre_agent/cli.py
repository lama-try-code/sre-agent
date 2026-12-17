"""Thin shell over triage(): parse args, load config, write the report. No logic of its own."""

import argparse
import json
import sys
import tomllib
from pathlib import Path

from sre_agent.alert import alert_from_text, alerts_from_alertmanager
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
    prompt_file = Path(cfg.get("prompts", {}).get("supervisor", "prompts/supervisor.md"))
    if not prompt_file.exists():
        print(f"warning: {prompt_file} not found, Supervisor runs without a system prompt", file=sys.stderr)
    config = TriageConfig(
        **cfg.get("triage", {}),
        supervisor_prompt=prompt_file.read_text(encoding="utf-8") if prompt_file.exists() else None,
    )
    report = triage(alerts, config, model=build_chat_model(cfg["model"]), adapters={})

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_text(report.to_markdown(), encoding="utf-8")
    (args.out / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
    print(f"{report.verdict}: wrote {args.out / 'report.md'} and {args.out / 'report.json'}")
