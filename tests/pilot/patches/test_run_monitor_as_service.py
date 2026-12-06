from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pilot.core.server.daemon import service as service_module
from pilot.core.server.daemon.service import PilotDaemonService
from pilot.patches.run_monitor_as_service import run

TIMERS = {
    "pilot-monitor.timer": "monitor",
    "pilot-uptime.timer": "uptime",
    "pilot-uptime.service": "uptime",
}


def _bench(root: Path, name: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "bench.toml").write_text(f'[bench]\nname = "{name}"\npython = "3.14"\n')


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A host on the timers, with the old monitor service the move_to_pilot_daemon patch removes."""
    state = SimpleNamespace(unit_dir=tmp_path / "user_units", root=tmp_path / "benches", commands=[])
    state.unit_dir.mkdir()
    for name, folder in (*TIMERS.items(), ("pilot-monitor.service", "monitor")):
        (tmp_path / "system" / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / "system" / folder / name).write_text("")
        (state.unit_dir / name).symlink_to(tmp_path / "system" / folder / name)
    monkeypatch.setattr("pilot.core.server.Server.root", tmp_path)
    monkeypatch.setattr(PilotDaemonService, "user_unit_dir", state.unit_dir)
    monkeypatch.setattr(PilotDaemonService, "has_systemd", True)
    monkeypatch.setattr(service_module, "run_command", lambda argv, env=None: state.commands.append(argv[2:]))
    monkeypatch.setattr(
        service_module.subprocess,
        "run",
        lambda argv, **kwargs: state.commands.append(argv[2:]) or SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        PilotDaemonService, "sync", lambda self, restart=False: pytest.fail("started the daemon")
    )
    _bench(state.root, "one")
    _bench(state.root, "two")
    return state


def test_the_timers_are_removed_once_and_the_old_monitor_service_is_not_brought_back(
    host: SimpleNamespace,
) -> None:
    run(host.root)
    first = host.commands
    host.commands = []
    run(host.root)

    assert first[-2:] == [["daemon-reload"], ["reset-failed", *TIMERS]]
    assert host.commands == []
    assert [path.name for path in host.unit_dir.iterdir()] == ["pilot-monitor.service"]


def test_a_host_without_the_timers_is_only_marked_applied(host: SimpleNamespace) -> None:
    for name in TIMERS:
        (host.unit_dir / name).unlink()
        next(host.unit_dir.parent.glob(f"system/*/{name}")).unlink()

    run(host.root)

    assert host.commands == []
