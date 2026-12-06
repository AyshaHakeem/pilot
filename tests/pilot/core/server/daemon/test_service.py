from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from pilot.core.bench.directory import BenchDirectory
from pilot.core.server import Server
from pilot.core.server.daemon import service as service_module
from pilot.core.server.daemon.service import PilotDaemonService
from pilot.managers.platform import HostPlatform


def bench(name: str, port: int, process_manager: str = "systemd", enabled: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        production=SimpleNamespace(process_manager=process_manager, enabled=enabled),
        admin=SimpleNamespace(internal_port=port),
    )


class Host:
    """A fake host: its benches and the systemctl commands run on it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.benches: list[SimpleNamespace] = []
        self.commands: list[list[str]] = []

    def take_commands(self) -> list[list[str]]:
        commands, self.commands = self.commands, []
        return commands


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    host = Host(tmp_path)
    monkeypatch.setattr(Server, "root", tmp_path)
    monkeypatch.setattr(PilotDaemonService, "user_unit_dir", tmp_path / "units")
    monkeypatch.setattr(
        PilotDaemonService, "_systemctl_env", lambda self: {"XDG_RUNTIME_DIR": str(tmp_path / "run")}
    )
    monkeypatch.setattr(
        BenchDirectory,
        "iter_configs",
        lambda self: iter((tmp_path / config.name, config) for config in host.benches),
    )
    monkeypatch.setattr(PilotDaemonService, "has_systemd", True)
    monkeypatch.setattr(service_module, "run_command", lambda argv, env=None: host.commands.append(argv[2:]))
    monkeypatch.setattr(
        service_module.subprocess,
        "run",
        lambda argv, **kwargs: host.commands.append(argv[2:]) or SimpleNamespace(returncode=0),
    )
    return host


def unit(host: Host, name: str) -> Path:
    return host.root / "system" / "daemon" / name


def test_the_service_runs_the_daemon_and_lets_tasks_outlive_it(host: Host) -> None:
    with_socket = PilotDaemonService().render_service(has_socket=True)
    without_socket = PilotDaemonService().render_service(has_socket=False)

    assert f"ExecStart={host.root}/.admin-venv/bin/python -m pilot.core.server.daemon\n" in with_socket
    assert "KillMode=process\n" in with_socket
    assert "Environment=MALLOC_ARENA_MAX=2\n" in with_socket
    assert "MemoryMax" not in with_socket
    # A port that cannot be bound must not keep the daemon down.
    assert "Wants=pilot.socket\nAfter=pilot.socket\n" in with_socket
    assert "Requires=" not in with_socket
    assert "pilot.socket" not in without_socket


def test_the_socket_listens_on_each_port_on_loopback_in_order_once() -> None:
    text = PilotDaemonService().render_socket([8002, 8001, 8002])

    assert "[Socket]\nListenStream=127.0.0.1:8001\nListenStream=127.0.0.1:8002\n\n" in text


def test_a_stopped_admin_is_not_served_but_its_bench_keeps_a_worker(host: Host) -> None:
    host.benches = [bench("one", 8001), bench("two", 8002), bench("dev", 8003, process_manager="")]
    service = PilotDaemonService()

    service.stop_admin("two")

    assert service.is_admin_stopped("two")
    assert [config.name for _, config in service.get_admin_benches()] == ["one"]
    assert [config.name for _, config in service.get_systemd_benches()] == ["one", "two"]
    service.start_admin("two")
    assert [config.name for _, config in service.get_admin_benches()] == ["one", "two"]


@pytest.mark.parametrize(
    ("benches", "is_needed"),
    [
        ([bench("one", 8001)], True),
        ([bench("old", 8001, process_manager="supervisor", enabled=True)], True),
        ([bench("dev", 8001, process_manager="")], False),
        ([], False),
    ],
    ids=["systemd bench", "production bench", "development bench", "no bench"],
)
def test_the_daemon_is_needed_for_a_systemd_or_production_bench(
    host: Host, benches: list, is_needed: bool
) -> None:
    host.benches = benches

    assert PilotDaemonService().is_needed is is_needed


def test_sync_installs_both_units_and_restarts_them_together(host: Host) -> None:
    host.benches = [bench("one", 8001)]

    PilotDaemonService().sync()

    assert host.take_commands() == [
        ["daemon-reload"],
        ["enable", "pilot.service", "pilot.socket"],
        ["--no-block", "restart", "pilot.socket", "pilot.service"],
    ]
    assert (host.root / "units" / "pilot.socket").resolve() == unit(host, "pilot.socket")
    assert (host.root / "system" / "logs").is_dir()


def test_sync_without_changes_only_starts_the_service(host: Host) -> None:
    host.benches = [bench("one", 8001)]
    PilotDaemonService().sync()
    host.take_commands()

    PilotDaemonService().sync()
    PilotDaemonService().restart()

    assert host.take_commands() == [
        ["enable", "pilot.service", "pilot.socket"],
        ["--no-block", "start", "pilot.service"],
        ["enable", "pilot.service", "pilot.socket"],
        ["--no-block", "restart", "pilot.service"],
    ]


@pytest.mark.parametrize(
    ("socket_changed", "drops_socket", "restart", "jobs"),
    [
        (True, False, False, [["restart", "pilot.socket", "pilot.service"]]),
        (False, True, False, [["stop", "pilot.socket"], ["restart", "pilot.service"]]),
        (False, False, True, [["restart", "pilot.service"]]),
        (False, False, False, [["start", "pilot.service"]]),
    ],
    ids=["socket changed", "socket dropped", "restart", "start"],
)
def test_a_waiting_sync_issues_blocking_jobs(
    host: Host, socket_changed: bool, drops_socket: bool, restart: bool, jobs: list[list[str]]
) -> None:
    PilotDaemonService().start_units(socket_changed, drops_socket, restart, wait=True)

    assert host.take_commands() == jobs


def test_a_waiting_restart_returns_once_systemd_finished(host: Host) -> None:
    host.benches = [bench("one", 8001)]
    PilotDaemonService().sync()
    host.take_commands()

    PilotDaemonService().sync(restart=True, wait=True)

    assert host.take_commands() == [["enable", "pilot.service", "pilot.socket"], ["restart", "pilot.service"]]


@pytest.mark.parametrize(
    ("main_pid", "is_current"), [(os.getpid(), True), (1, False)], ids=["daemon", "other"]
)
def test_the_current_process_is_the_daemon_only_when_it_is_the_service_main_pid(
    host: Host, monkeypatch: pytest.MonkeyPatch, main_pid: int, is_current: bool
) -> None:
    monkeypatch.setattr(
        service_module.subprocess, "run", lambda argv, **kwargs: SimpleNamespace(stdout=f"{main_pid}\n")
    )

    assert PilotDaemonService().is_current_process is is_current


def test_a_changed_service_restarts_only_the_service(host: Host) -> None:
    host.benches = [bench("one", 8001)]
    PilotDaemonService().sync()
    host.take_commands()
    unit(host, "pilot.service").write_text("[Service]\n")

    PilotDaemonService().sync()

    assert host.take_commands() == [
        ["daemon-reload"],
        ["enable", "pilot.service", "pilot.socket"],
        ["--no-block", "restart", "pilot.service"],
    ]


def test_a_new_bench_port_restarts_the_socket_with_the_service(host: Host) -> None:
    host.benches = [bench("one", 8001)]
    PilotDaemonService().sync()
    host.take_commands()
    host.benches.append(bench("two", 8002))

    PilotDaemonService().sync()

    assert host.take_commands()[-1] == ["--no-block", "restart", "pilot.socket", "pilot.service"]
    assert "ListenStream=127.0.0.1:8002" in unit(host, "pilot.socket").read_text()


def test_the_socket_goes_when_no_admin_is_served(host: Host) -> None:
    host.benches = [bench("one", 8001)]
    PilotDaemonService().sync()
    host.take_commands()

    PilotDaemonService().stop_admin("one")
    PilotDaemonService().sync()

    assert host.take_commands() == [
        ["disable", "pilot.socket"],
        ["daemon-reload"],
        ["enable", "pilot.service"],
        ["--no-block", "stop", "pilot.socket"],
        ["--no-block", "restart", "pilot.service"],
    ]
    assert not unit(host, "pilot.socket").exists()
    assert not (host.root / "units" / "pilot.socket").is_symlink()
    assert "pilot.socket" not in unit(host, "pilot.service").read_text()


def test_sync_removes_both_units_when_nothing_needs_the_daemon(host: Host) -> None:
    host.benches = [bench("one", 8001)]
    PilotDaemonService().sync()
    host.take_commands()
    host.benches = []

    PilotDaemonService().sync()

    assert host.take_commands() == [
        ["disable", "pilot.socket", "pilot.service"],
        ["daemon-reload"],
        ["--no-block", "stop", "pilot.socket", "pilot.service"],
    ]
    assert list((host.root / "units").iterdir()) == []
    assert not unit(host, "pilot.service").exists()


@pytest.mark.parametrize(
    ("is_linux", "systemctl"), [(False, "/bin/systemctl"), (True, None)], ids=["macos", "no-systemctl"]
)
def test_a_host_without_systemd_has_no_units_to_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_linux: bool, systemctl: str | None
) -> None:
    monkeypatch.setattr(Server, "root", tmp_path)
    monkeypatch.setattr(HostPlatform, "is_linux", is_linux)
    monkeypatch.setattr(HostPlatform, "get_executable_path", lambda self, name: systemctl)
    monkeypatch.setattr(service_module, "run_command", lambda *args, **kwargs: pytest.fail("ran systemctl"))
    service = PilotDaemonService()

    service.sync(restart=True)

    assert not service.has_systemd
    assert not service.is_needed
    assert not service.is_active
    assert not service.is_current_process
    assert not (tmp_path / "system").exists()


def test_replaced_units_stop_before_they_are_deleted_and_only_present_ones(host: Host) -> None:
    services = host.root / "benches" / "one" / "config" / "services"
    services.mkdir(parents=True)
    (services / "one-admin.service").write_text("")
    (host.root / "units").mkdir()
    # A link whose file is gone still names an enabled unit.
    (host.root / "units" / "one-admin.socket").symlink_to(services / "one-admin.socket")
    units = {
        "one-admin.socket": [services / "one-admin.socket"],
        "one-admin.service": [services / "one-admin.service"],
        "pilot-monitor.service": [],
    }

    assert PilotDaemonService().remove_replaced_units(units)

    assert host.take_commands() == [
        ["stop", "one-admin.socket"],
        ["disable", "one-admin.socket"],
        ["stop", "one-admin.service"],
        ["disable", "one-admin.service"],
        ["daemon-reload"],
        ["reset-failed", "one-admin.socket", "one-admin.service"],
    ]
    assert list(services.iterdir()) == []
    assert list((host.root / "units").iterdir()) == []
    assert not PilotDaemonService().remove_replaced_units(units)
    assert host.take_commands() == []
