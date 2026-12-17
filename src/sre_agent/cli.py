"""Thin shell over triage(): parse args, load config, write the report. No logic of its own."""

import argparse
import sys
import tomllib
from pathlib import Path

from sre_agent.alert import alert_from_text
from sre_agent.model import build_chat_model
from sre_agent.triage import TriageConfig, triage


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="sre-agent")
    sub = parser.add_subparsers(dest="command", required=True)
    t = sub.add_parser("triage", help="triage an Alert given as free text")
    t.add_argument("text")
    t.add_argument("--config", type=Path, default=Path("sre-agent.toml"))
    t.add_argument("--out", type=Path, default=Path("reports"))
    args = parser.parse_args(argv)

    cfg = tomllib.loads(args.config.read_text(encoding="utf-8"))
    prompt_file = Path(cfg.get("prompts", {}).get("supervisor", "prompts/supervisor.md"))
    if not prompt_file.exists():
        print(f"warning: {prompt_file} not found, Supervisor runs without a system prompt", file=sys.stderr)
    config = TriageConfig(
        **cfg.get("triage", {}),
        supervisor_prompt=prompt_file.read_text(encoding="utf-8") if prompt_file.exists() else None,
    )
    report = triage([alert_from_text(args.text)], config, model=build_chat_model(cfg["model"]), adapters={})

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_text(report.to_markdown(), encoding="utf-8")
    (args.out / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
    print(f"{report.verdict}: wrote {args.out / 'report.md'} and {args.out / 'report.json'}")
