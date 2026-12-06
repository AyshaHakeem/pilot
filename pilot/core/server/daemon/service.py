from __future__ import annotations

import fcntl
import os
import subprocess
import typing
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pilot.core.server import Server
from pilot.internal.command import run_command
from pilot.managers.platform import HostPlatform
from pilot.managers.systemd_user import SystemdUserMixin

if typing.TYPE_CHECKING:
    from pilot.config import BenchConfig

SERVICE_TEMPLATE = """\
[Unit]
Description=Pilot daemon
After=pilot-mariadb.service{socket_dependency}
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory={root}
Environment=PYTHONPATH={root}
Environment=PYTHONUNBUFFERED=1
Environment=MALLOC_ARENA_MAX=2
ExecStart={python} -m pilot.core.server.daemon
Restart=always
RestartSec=2s
KillMode=process
StandardOutput=append:{log_dir}/pilot.log
StandardError=append:{log_dir}/pilot.error.log

[Install]
WantedBy=default.target
"""

SOCKET_TEMPLATE = """\
[Unit]
Description=Pilot daemon listening sockets

[Socket]
{listen_lines}

[Install]
WantedBy=default.target
"""


class PilotDaemonService(SystemdUserMixin):
    """The owner of the `pilot.service` and `pilot.socket` user units, and of which Admins they serve."""

    service_name = "pilot.service"
    socket_name = "pilot.socket"

    @property
    def unit_dir(self) -> Path:
        """Where Pilot keeps the unit files it links into the user unit directory."""
        return Server().root / "system" / "daemon"

    @property
    def log_dir(self) -> Path:
        """Where the unit appends the daemon's output."""
        return Server().root / "system" / "logs"

    @property
    def stopped_admin_dir(self) -> Path:
        """Markers of stopped Admins. They live in the runtime directory, so a reboot clears them."""
        return Path(self._systemctl_env()["XDG_RUNTIME_DIR"]) / "pilot" / "admin-stopped"

    def get_systemd_benches(self) -> list[tuple[Path, BenchConfig]]:
        """Each bench whose processes systemd manages, with its config."""
        return [
            (path, config)
            for path, config in Server().benches.iter_configs()
            if config.production.process_manager == "systemd"
        ]

    def get_admin_benches(self) -> list[tuple[Path, BenchConfig]]:
        """The systemd benches whose Admin the daemon serves."""
        return [
            (path, config)
            for path, config in self.get_systemd_benches()
            if not self.is_admin_stopped(config.name)
        ]

    def is_admin_stopped(self, bench_name: str) -> bool:
        """Whether the bench's Admin was stopped since the last boot."""
        return (self.stopped_admin_dir / bench_name).exists()

    def stop_admin(self, bench_name: str) -> None:
        """Mark the bench's Admin as stopped. The next sync drops its port."""
        self.stopped_admin_dir.mkdir(parents=True, exist_ok=True)
        (self.stopped_admin_dir / bench_name).touch()

    def start_admin(self, bench_name: str) -> None:
        """Clear the bench's stopped mark. The next sync serves its port again."""
        (self.stopped_admin_dir / bench_name).unlink(missing_ok=True)

    @property
    def has_systemd(self) -> bool:
        """Whether this host runs systemd user units: Linux with `systemctl`. macOS and containers do not."""
        platform = HostPlatform()
        return platform.is_linux and platform.get_executable_path("systemctl") is not None

    @property
    def is_needed(self) -> bool:
        """Whether the host runs the daemon as a unit: it has systemd, and a systemd or production bench."""
        if not self.has_systemd:
            return False
        return any(
            config.production.process_manager == "systemd" or config.production.enabled
            for _, config in Server().benches.iter_configs()
        )

    @property
    def is_active(self) -> bool:
        """Whether `pilot.service` runs."""
        if not self.has_systemd:
            return False
        command = self._systemctl("is-active", "--quiet", self.service_name)
        return subprocess.run(command, env=self._systemctl_env(), check=False).returncode == 0

    def is_admin_served(self, bench_name: str) -> bool:
        """Whether the daemon runs and serves this bench's Admin."""
        return self.is_active and any(config.name == bench_name for _, config in self.get_admin_benches())

    def render_service(self, has_socket: bool) -> str:
        """The service unit. KillMode=process lets running tasks, its children, outlive a restart."""
        from pilot.managers.environment import AdminEnvManager

        root = Server().root
        return SERVICE_TEMPLATE.format(
            # Wants, not Requires: a port that cannot be bound must not keep the whole daemon down.
            socket_dependency=f"\nWants={self.socket_name}\nAfter={self.socket_name}" if has_socket else "",
            root=root,
            python=AdminEnvManager(root).python,
            log_dir=self.log_dir,
        )

    def render_socket(self, ports: list[int]) -> str:
        """The socket unit with one loopback listener per port."""
        lines = "\n".join(f"ListenStream=127.0.0.1:{port}" for port in sorted(set(ports)))
        return SOCKET_TEMPLATE.format(listen_lines=lines)

    def sync(self, restart: bool = False, wait: bool = False) -> None:
        """Bring the units in line with the benches on disk, and leave the service running. With `wait`,
        return only once systemd finished the job; never wait inside the daemon.

        Safe from any process, the daemon included: each start, stop or restart is one non-blocking
        systemctl job that systemd completes even when the caller dies. A no-op on a host without systemd."""
        if not self.has_systemd:
            return
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        # systemd cannot open the unit's append: targets if this is missing.
        self.log_dir.mkdir(parents=True, exist_ok=True)
        with self.lock():
            if not self.is_needed:
                self.remove_units()
                return
            ports = [config.admin.internal_port for _, config in self.get_admin_benches()]
            drops_socket = not ports and self.has_unit(self.socket_name)
            if drops_socket:
                self.run_systemctl("disable", self.socket_name)
                self.delete_unit(self.socket_name)
            socket_changed = bool(ports) and self.write_unit(self.socket_name, self.render_socket(ports))
            service_changed = self.write_unit(self.service_name, self.render_service(bool(ports)))
            if drops_socket or socket_changed or service_changed:
                self.run_systemctl("daemon-reload")
            self.run_systemctl("enable", self.service_name, *([self.socket_name] if ports else []))
            self.start_units(socket_changed, drops_socket, service_changed or restart, wait)

    def start_units(
        self, socket_changed: bool, drops_socket: bool, restart: bool, wait: bool = False
    ) -> None:
        """Issue the one job that brings the running units in line."""
        block = [] if wait else ["--no-block"]
        if socket_changed:
            # systemd will not start a socket whose service runs, so both go in one transaction.
            self.run_systemctl(*block, "restart", self.socket_name, self.service_name)
        elif drops_socket:
            self.run_systemctl(*block, "stop", self.socket_name)
            self.run_systemctl(*block, "restart", self.service_name)
        elif restart:
            self.run_systemctl(*block, "restart", self.service_name)
        else:
            self.run_systemctl(*block, "start", self.service_name)

    def restart(self) -> None:
        """Restart the daemon. The socket unit holds the ports, so requests queue meanwhile."""
        self.sync(restart=True)

    @property
    def is_current_process(self) -> bool:
        """Whether this process is the daemon, as in an Admin request. It must never wait on its own restart."""
        if not self.has_systemd:
            return False
        command = self._systemctl("show", "--property=MainPID", "--value", self.service_name)
        result = subprocess.run(
            command, env=self._systemctl_env(), capture_output=True, text=True, check=False
        )
        return result.stdout.strip() == str(os.getpid())

    def remove_units(self) -> None:
        """Disable and delete the units, then stop them; the caller holds the lock."""
        names = [name for name in (self.socket_name, self.service_name) if self.has_unit(name)]
        if not names:
            return
        self.run_systemctl("disable", *names)
        for name in names:
            self.delete_unit(name)
        self.run_systemctl("daemon-reload")
        self.run_systemctl("--no-block", "stop", *names)

    @property
    def replaced_host_units(self) -> dict[str, list[Path]]:
        """The host units the daemon replaced, with the files that define them."""
        return {"pilot-monitor.service": [Server().root / "system" / "monitor" / "pilot-monitor.service"]}

    def remove_replaced_units(self, units: dict[str, list[Path]]) -> bool:
        """Stop, disable and delete units the daemon replaced, in order, by name with the files that define
        them; return whether any was there. Call it before the daemon starts: an old unit may hold a port or
        a task worker lock."""
        files = {name: [self.user_unit_dir / name, *paths] for name, paths in units.items()}
        present = [
            name for name, paths in files.items() if any(path.is_symlink() or path.exists() for path in paths)
        ]
        if not present or not self.has_systemd:
            return False
        environment = self._systemctl_env()
        for name in present:
            # One unit at a time: systemd refuses a disable that names a unit it cannot find.
            for action in ("stop", "disable"):
                subprocess.run(
                    self._systemctl(action, name), env=environment, capture_output=True, check=False
                )
            for path in files[name]:
                path.unlink(missing_ok=True)
        self.run_systemctl("daemon-reload")
        # systemd keeps a removed unit that failed in memory until reset.
        subprocess.run(
            self._systemctl("reset-failed", *present), env=environment, capture_output=True, check=False
        )
        return True

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Hold the host's unit lock, so two processes never sync at once."""
        with (self.unit_dir / ".lock").open("w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            yield

    def has_unit(self, name: str) -> bool:
        """Whether Pilot wrote this unit."""
        return (self.unit_dir / name).exists()

    def write_unit(self, name: str, text: str) -> bool:
        """Write the unit and its link when the text changed; return whether it changed."""
        path = self.unit_dir / name
        link = self.user_unit_dir / name
        if path.exists() and path.read_text() == text and link.is_symlink():
            return False
        path.write_text(text)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(path.resolve())
        return True

    def delete_unit(self, name: str) -> None:
        """Delete the unit file and its link."""
        (self.user_unit_dir / name).unlink(missing_ok=True)
        (self.unit_dir / name).unlink(missing_ok=True)

    def run_systemctl(self, *args: str) -> None:
        """Run one `systemctl --user` command."""
        run_command(self._systemctl(*args), env=self._systemctl_env())
