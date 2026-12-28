import tomllib
from pathlib import Path

from sre_agent.cli import build_adapters
from sre_agent.infra import LogSource

CONTAINERS = {"api": "sre-sandbox-api-1", "worker": "sre-sandbox-worker-1"}


def test_the_shipped_configuration_and_a_linux_host_get_their_log_sources():
    shipped = tomllib.loads((Path(__file__).parent.parent / "sre-agent.toml").read_text(encoding="utf-8"))["sources"]

    adapters = build_adapters(shipped | {"journald": {"containers": CONTAINERS}})

    logs = {name: a for name, a in adapters.items() if isinstance(a, LogSource)}
    assert logs.keys() == {"docker_desktop_log", "loki", "journald"}
    assert all(a.services.keys() == CONTAINERS.keys() for a in logs.values())
