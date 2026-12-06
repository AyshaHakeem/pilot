from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pilot.core.server.daemon import service as service_module
from pilot.core.server.daemon.service import PilotDaemonService
from pilot.exceptions import BenchError
from pilot.internal.patch_state import is_applied
from pilot.managers.environment import AdminEnvManager
from pilot.managers.processes.supervisor import SupervisorProcessManager
from pilot.patches import move_to_pilot_daemon
from pilot.patches.move_to_pilot_daemon import (
    PATCH_NAME,
    prepare_admin_environment,
    run,
    update_supervisor_admin,
)

_TOML = """[bench]
name = "{name}"
python = "3.14"

[production]
enabled = {enabled}
process_manager = "{process_manager}"

[admin]
domain = "{name}.example.com"
"""


class Host:
    """A host with the old units: each systemd bench's Admin and the monitor."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.benches_root = root / "benches"
        self.unit_dir = root / "user_units"
        self.unit_dir.mkdir()
        self.commands: list[list[str]] = []

    def add_bench(self, name: str, process_manager: str = "systemd", enabled: bool = True) -> Path:
        bench_dir = self.benches_root / name
        (bench_dir / "config" / "services").mkdir(parents=True)
        toml = _TOML.format(name=name, process_manager=process_manager, enabled=str(enabled).lower())
        (bench_dir / "bench.toml").write_text(toml)
        (bench_dir / "config" / "admin-gunicorn.conf.py").write_text("")
        if process_manager == "systemd":
            for unit in (f"{name}-admin.socket", f"{name}-admin.service"):
                self.add_unit(unit, bench_dir / "config" / "services" / unit)
        return bench_dir

    def add_unit(self, name: str, path: Path | None = None) -> None:
        if path is None:
            (self.unit_dir / name).write_text("")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        (self.unit_dir / name).symlink_to(path)

    def take_commands(self) -> list[list[str]]:
        commands, self.commands = self.commands, []
        return commands


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    host = Host(tmp_path)
    monkeypatch.setattr("pilot.core.server.Server.root", tmp_path)
    monkeypatch.setattr(PilotDaemonService, "user_unit_dir", host.unit_dir)
    monkeypatch.setattr(PilotDaemonService, "has_systemd", True)
    monkeypatch.setattr(service_module, "run_command", lambda argv, env=None: host.commands.append(argv[2:]))
    monkeypatch.setattr(
        service_module.subprocess,
        "run",
        lambda argv, **kwargs: host.commands.append(argv[2:]) or SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        PilotDaemonService,
        "sync",
        lambda self, restart=False, wait=False: host.commands.append(
            ["sync", f"restart={restart}", f"wait={wait}"]
        ),
    )
    monkeypatch.setattr(PilotDaemonService, "is_active", True)
    monkeypatch.setattr(
        move_to_pilot_daemon, "prepare_admin_environment", lambda: host.commands.append(["prepare"])
    )
    return host


@pytest.fixture
def supervisor(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record what the patch asks of a bench's supervisord."""
    calls: list[str] = []
    monkeypatch.setattr(SupervisorProcessManager, "write_config", lambda self: calls.append("write"))
    monkeypatch.setattr(
        SupervisorProcessManager, "reload_manager_config", lambda self: calls.append("reload")
    )
    return calls


def add_supervisor_config(bench_dir: Path) -> None:
    (bench_dir / "config" / "services" / "supervisord.conf").write_text("")


def test_the_old_units_stop_before_the_daemon_starts_once(host: Host) -> None:
    one = host.add_bench("one")
    old = host.add_bench("old", process_manager="supervisor")
    host.add_unit("pilot-monitor.service", host.root / "system" / "monitor" / "pilot-monitor.service")

    run(host.benches_root)

    units = ["pilot-monitor.service", "one-admin.socket", "one-admin.service"]
    assert host.take_commands() == [
        ["prepare"],
        *([action, unit] for unit in units for action in ("stop", "disable")),
        ["daemon-reload"],
        ["reset-failed", *units],
        ["sync", "restart=True", "wait=True"],
    ]
    assert list(host.unit_dir.iterdir()) == []
    assert list((host.root / "system" / "monitor").iterdir()) == []
    assert list((one / "config").rglob("*.*")) == []
    # A supervisor bench keeps its files.
    assert (old / "config" / "admin-gunicorn.conf.py").exists()
    assert is_applied(one, PATCH_NAME) and is_applied(old, PATCH_NAME)

    run(host.benches_root)
    assert host.take_commands() == []


def test_a_host_that_never_had_the_old_units_only_starts_the_daemon(host: Host) -> None:
    host.add_bench("dev", process_manager="")

    run(host.benches_root)

    assert host.take_commands() == [["prepare"], ["sync", "restart=False", "wait=True"]]


def test_a_run_that_stopped_halfway_finishes_on_the_next(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    one = host.add_bench("one")

    def fail(self, restart: bool = False, wait: bool = False) -> None:
        raise RuntimeError("daemon-reload failed")

    with monkeypatch.context() as failing:
        failing.setattr(PilotDaemonService, "sync", fail)
        with pytest.raises(RuntimeError):
            run(host.benches_root)
    assert not is_applied(one, PATCH_NAME)
    host.take_commands()

    run(host.benches_root)

    assert host.take_commands() == [["prepare"], ["sync", "restart=False", "wait=True"]]
    assert is_applied(one, PATCH_NAME)


def test_a_daemon_that_did_not_start_fails_the_patch(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    one = host.add_bench("one")
    monkeypatch.setattr(PilotDaemonService, "is_active", False)

    with pytest.raises(BenchError, match="pilot.service did not start"):
        run(host.benches_root)

    assert not is_applied(one, PATCH_NAME)


def test_an_admin_environment_that_cannot_run_the_daemon_keeps_the_old_units(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = host.add_bench("one")

    def fail() -> None:
        raise BenchError("No module named 'uvicorn'")

    monkeypatch.setattr(move_to_pilot_daemon, "prepare_admin_environment", fail)

    with pytest.raises(BenchError):
        run(host.benches_root)

    assert host.take_commands() == []
    assert (host.unit_dir / "one-admin.service").is_symlink()
    assert not is_applied(one, PATCH_NAME)


def test_a_host_without_benches_loses_the_old_monitor_unit(host: Host) -> None:
    host.add_unit("pilot-monitor.service", host.root / "system" / "monitor" / "pilot-monitor.service")

    run(host.benches_root)
    run(host.benches_root)

    assert host.take_commands()[-2:] == [
        ["reset-failed", "pilot-monitor.service"],
        ["sync", "restart=True", "wait=True"],
    ]


def test_a_host_without_systemd_is_left_alone(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PilotDaemonService, "has_systemd", False)
    one = host.add_bench("one")

    run(host.benches_root)

    assert host.take_commands() == [["sync", "restart=False", "wait=True"]]
    assert (one / "config" / "admin-gunicorn.conf.py").exists()
    assert is_applied(one, PATCH_NAME)


@pytest.mark.parametrize("enabled", [True, False], ids=["in production", "in its setup wizard"])
def test_a_supervisor_bench_gets_the_new_admin_command(
    host: Host, supervisor: list[str], enabled: bool
) -> None:
    old = host.add_bench("old", process_manager="supervisor", enabled=enabled)
    add_supervisor_config(old)

    run(host.benches_root)

    assert supervisor == ["write", "reload"]
    assert not (old / "config" / "admin-gunicorn.conf.py").exists()
    assert is_applied(old, PATCH_NAME)


@pytest.mark.parametrize(
    ("process_manager", "has_supervisor_config"),
    [("systemd", True), ("", True), ("supervisor", False)],
    ids=["systemd bench", "development bench", "no supervisor config"],
)
def test_another_bench_keeps_its_admin_files(
    host: Host, supervisor: list[str], process_manager: str, has_supervisor_config: bool
) -> None:
    bench_dir = host.add_bench("one", process_manager=process_manager)
    if has_supervisor_config:
        add_supervisor_config(bench_dir)

    update_supervisor_admin(bench_dir)

    assert supervisor == []
    assert (bench_dir / "config" / "admin-gunicorn.conf.py").exists()


def write_python(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize(
    ("body", "is_ready"),
    [('exec python3 "$@"', True), ("echo \"No module named 'uvicorn'\" >&2; exit 1", False)],
    ids=["imports the daemon", "lacks uvicorn"],
)
def test_the_admin_environment_must_import_the_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, is_ready: bool
) -> None:
    import sys

    installs: list[Path] = []
    python = write_python(tmp_path / "bin" / "python", body.replace("python3", sys.executable))
    monkeypatch.setattr(AdminEnvManager, "python", python)
    monkeypatch.setattr(AdminEnvManager, "ensure", lambda self: installs.append(self.venv_path))

    if is_ready:
        prepare_admin_environment()
    else:
        with pytest.raises(BenchError, match="No module named 'uvicorn'"):
            prepare_admin_environment()
    assert len(installs) == 1
