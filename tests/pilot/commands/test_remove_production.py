from __future__ import annotations

import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.commands.setup.remove_production import RemoveProductionCommand
from pilot.config import BenchConfig
from pilot.core.bench import Bench


def _make_bench(tmp_path: Path, *, enabled: bool, pm: str = "systemd") -> Bench:
    bench_dir = tmp_path / "benches" / "prod"
    (bench_dir / "sites").mkdir(parents=True, exist_ok=True)
    prod = f"[production]\nenabled = {'true' if enabled else 'false'}\n"
    if enabled:
        prod += f'process_manager = "{pm}"\n'
    (bench_dir / "bench.toml").write_text(
        '[bench]\nname = "prod"\npython = "3.14"\n\n'
        '[[apps]]\nname = "frappe"\nrepo = "r"\nbranch = "develop"\n\n'
        '[mariadb]\nroot_password = "root"\n\n'
        "[redis]\ncache_port = 13000\nqueue_port = 11000\n\n"
        '[admin]\ndomain = "admin-prod.example.com"\ntls = true\n\n' + prod
    )
    return Bench(BenchConfig.from_file(bench_dir / "bench.toml"), bench_dir)


def test_remove_noop_when_not_enabled(tmp_path: Path, capsys) -> None:
    bench = _make_bench(tmp_path, enabled=False)
    RemoveProductionCommand(bench).run()
    assert "not deployed to production" in capsys.readouterr().out


def test_remove_disables_keeps_domain(tmp_path: Path) -> None:
    bench = _make_bench(tmp_path, enabled=True, pm="systemd")
    with (
        patch("pilot.managers.processes.systemd.SystemdProcessManager") as Sys,
        patch("pilot.managers.nginx.NginxManager") as Nginx,
    ):
        Sys.return_value = MagicMock()
        Nginx.return_value = MagicMock()
        RemoveProductionCommand(bench).run()
        Sys.return_value.remove_units.assert_called_once()
        Nginx.return_value.uninstall_config.assert_called_once()
    data = tomllib.loads((bench.path / "bench.toml").read_text())
    assert data["production"]["enabled"] is False
    assert "process_manager" not in data["production"]
    assert data["admin"]["domain"] == "admin-prod.example.com"


@pytest.mark.parametrize(("pm", "restart"), [("systemd", True), ("supervisor", False)])
def test_remove_syncs_the_pilot_daemon_after_writing_bench_toml(
    tmp_path: Path, monkeypatch, pm: str, restart: bool
) -> None:
    from pilot.core.server.daemon.service import PilotDaemonService

    bench = _make_bench(tmp_path, enabled=True, pm=pm)
    syncs: list[tuple] = []

    def sync(self, restart: bool = False) -> None:
        production = tomllib.loads((bench.path / "bench.toml").read_text())["production"]
        syncs.append((production["enabled"], production.get("process_manager"), restart))

    monkeypatch.setattr(PilotDaemonService, "sync", sync)
    with (
        patch("pilot.managers.processes.systemd.SystemdProcessManager"),
        patch("pilot.managers.processes.supervisor.SupervisorProcessManager"),
        patch("pilot.managers.nginx.NginxManager"),
    ):
        RemoveProductionCommand(bench).run()

    assert syncs == [(False, None, restart)]


def _record_drop_syncs(tmp_path: Path, monkeypatch, bench: Bench, is_current_process: bool) -> list[tuple]:
    """Each Pilot daemon sync during a drop, with what is on disk when it runs."""
    from pilot.core.bench.production import BenchProduction
    from pilot.core.server.daemon.service import PilotDaemonService
    from pilot.managers.platform import LegacyBindMount

    monkeypatch.setattr(
        PilotDaemonService, "_systemctl_env", lambda self: {"XDG_RUNTIME_DIR": str(tmp_path / "run")}
    )
    monkeypatch.setattr(PilotDaemonService, "is_current_process", is_current_process)
    monkeypatch.setattr(BenchProduction, "_release_admin_domain", lambda self: None)
    monkeypatch.setattr(LegacyBindMount, "remove", lambda self: None)
    syncs: list[tuple] = []

    def sync(self, restart: bool = False, wait: bool = False) -> None:
        on_disk = (bench.path.exists(), (bench.path / "bench.toml").exists())
        syncs.append((*on_disk, self.is_admin_stopped("prod"), restart, wait))

    monkeypatch.setattr(PilotDaemonService, "sync", sync)
    return syncs


@pytest.mark.parametrize(
    ("is_current_process", "sync"),
    [(False, (True, False, False, True, True)), (True, (False, False, False, True, False))],
    ids=["outside the daemon", "inside the daemon"],
)
def test_drop_syncs_the_daemon_once_and_never_waits_on_itself(
    tmp_path: Path, monkeypatch, is_current_process: bool, sync: tuple
) -> None:
    from pilot.core.server.daemon.service import PilotDaemonService

    bench = _make_bench(tmp_path, enabled=True)
    syncs = _record_drop_syncs(tmp_path, monkeypatch, bench, is_current_process)
    PilotDaemonService().stop_admin("prod")

    with (
        patch("pilot.managers.processes.systemd.SystemdProcessManager"),
        patch("pilot.managers.nginx.NginxManager"),
    ):
        bench.drop(lambda message: None)

    # Outside the daemon its worker for the bench ends before the directory goes; inside, the restart is last.
    # A later bench of the same name gets its Admin served.
    assert syncs == [sync]
    assert not bench.path.exists()
