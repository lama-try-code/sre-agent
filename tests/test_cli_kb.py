import pytest

from sre_agent import cli


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "sre-agent.toml"
    path.write_text(f"""[model]
model = "m"
provider = "openai"
[sources.knowledge_base]
path = "{(tmp_path / 'kb.db').as_posix()}"
""", encoding="utf-8")
    return path


def triage_adapters(config, tmp_path, monkeypatch):
    seen = {}
    real_triage = cli.triage

    def spy(*args, adapters, **kwargs):
        seen.update(adapters)
        return real_triage(*args, adapters={}, **kwargs)  # no adapters: stops before any model call

    monkeypatch.setattr(cli, "triage", spy)
    cli.main(["triage", "api down", "--config", str(config), "--out", str(tmp_path / "out")])
    return seen


def test_kb_load_makes_the_knowledge_base_available_to_triage(config, tmp_path, monkeypatch, capsys):
    (tmp_path / "stopped.md").write_text("# Stopped\n\nThe container stopped.\n", encoding="utf-8")

    cli.main(["kb", "load", str(tmp_path / "stopped.md"), "--reviewer", "Lam Do", "--config", str(config)])

    assert "loaded 1 Runbook" in capsys.readouterr().out
    assert "knowledge_base" in triage_adapters(config, tmp_path, monkeypatch)


def test_triage_without_a_loaded_knowledge_base_says_so_and_goes_on(config, tmp_path, monkeypatch, capsys):
    assert triage_adapters(config, tmp_path, monkeypatch) == {}
    assert "sre-agent kb load" in capsys.readouterr().err


def test_kb_load_of_a_missing_path_exits_with_the_reason(config, tmp_path):
    with pytest.raises(SystemExit, match="none.md"):
        cli.main(["kb", "load", str(tmp_path / "none.md"), "--reviewer", "Lam Do", "--config", str(config)])
    assert not (tmp_path / "kb.db").exists()
