from __future__ import annotations

import getpass
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError
from pilot.internal.atomic_file import fsync_directory_files
from pilot.internal.command import run_command
from pilot.managers.environment import AdminEnvManager
from pilot.managers.platform import Privileges
from pilot.managers.processes.base import (
    ManagedProcessManager,
    UnitGroup,
    override,
)
from pilot.managers.processes.definitions import ProcessState
from pilot.managers.processes.local import ProcessDefinition
from pilot.managers.processes.sandbox import PilotSandboxPaths
from pilot.managers.processes.systemd_render import SystemdRenderer
from pilot.managers.systemd_user import SystemdUserMixin, get_sandbox_error

if TYPE_CHECKING:
    from pilot.core.server.daemon.service import PilotDaemonService


class SystemdProcessManager(SystemdUserMixin, ManagedProcessManager):
    """Manages bench processes via systemd --user (no sudo required). The Pilot daemon serves the Admin."""

    # Longer than systemd's 90-second start limit, so systemd reports a slow start first.
    systemctl_timeout = 120

    # Workload sockets write_config rewrote, which install_config must hand their ports to.
    changed_sockets: tuple[str, ...] = ()

    @property
    def systemd_conf_dir(self) -> Path:
        """The unit files directory."""
        return self.bench.config_path / "services"

    @override
    def write_config(self) -> None:
        """Write the unit files."""
        from pilot.core.server import Server

        sockets_before = self._workload_socket_text()
        AdminEnvManager(Server().root).ensure()
        self._ensure_redis_config()
        self._ensure_gunicorn_config()
        self.systemd_conf_dir.mkdir(parents=True, exist_ok=True)

        # Build and probe first, so a broken app declaration or sandbox leaves the current units in place.
        defs = self._prod_process_definitions()
        sandbox_properties = self.get_checked_sandbox_properties(defs)
        self.record_flow_server_manager(defs)

        self._remove_units()
        renderer = SystemdRenderer(self.bench.config.name, self.database_service, sandbox_properties)
        workload_units = self._write_units(defs, renderer)
        (self.systemd_conf_dir / self._target_name()).write_text(renderer.render_target(workload_units))
        if self.bench.config.central.enabled:
            self._write_central_bootstrap(renderer)
        fsync_directory_files(self.systemd_conf_dir)
        sockets_after = self._workload_socket_text()
        self.changed_sockets = tuple(
            name for name, text in sockets_after.items() if sockets_before.get(name) != text
        )

    def record_flow_server_manager(self, defs: list[ProcessDefinition]) -> None:
        """Frappe's flow server writes in common_site_config.json that a process manager runs it, and the
        sandbox mounts that file read-only. So Pilot writes it before the units start, and Frappe skips it."""
        from pilot.config.common_site_config import read_common_site_config, update_common_site_config

        manager = next(
            (pd.env["FLOW_SERVER_MANAGER"] for pd in defs if "FLOW_SERVER_MANAGER" in pd.env), None
        )
        if (
            manager is None
            or read_common_site_config(self.bench.sites_path).get("flow_server_manager") == manager
        ):
            return
        with update_common_site_config(self.bench.sites_path) as config:
            config["flow_server_manager"] = manager

    @property
    def is_sandboxed(self) -> bool:
        """Whether the written web unit runs in the sandbox. `write_config` falls back to no sandbox on a
        host that cannot start one, so the unit, not the setting, says how the workload runs."""
        web_unit = self.systemd_conf_dir / self._unit_name("web")
        return web_unit.is_file() and "\nPrivateUsers=yes\n" in web_unit.read_text()

    @property
    def database_service(self) -> str:
        """The managed database unit the web process needs, or empty when the database is external."""
        database = self.bench.config.db_type
        if database not in {"mariadb", "postgres"} or getattr(self.bench.config, database).existing:
            return ""
        return f"pilot-{database}.service"

    def _remove_units(self) -> None:
        """Remove the old unit files."""
        target_file = self._target_name()
        for path in list(self.systemd_conf_dir.iterdir()):
            if path.is_file() and (path.suffix in (".service", ".socket") or path.name == target_file):
                path.unlink()

    def _write_units(self, defs: list, renderer: SystemdRenderer) -> list[str]:
        """Write each process unit and return the workload units the target groups."""
        workload_units: list[str] = []
        for pd in defs:
            (self.systemd_conf_dir / self._unit_name(pd.name)).write_text(renderer.render(pd))
            if not pd.starts_on_connect:
                workload_units.append(self._unit_name(pd.name))
            if socket := renderer.get_socket_name(pd):
                (self.systemd_conf_dir / socket).write_text(renderer.render_socket(pd))
                workload_units.append(socket)
        return workload_units

    def _write_central_bootstrap(self, renderer: SystemdRenderer) -> None:
        """Write the Central bootstrap unit."""
        from pilot.core.server import Server

        (self.systemd_conf_dir / self._central_bootstrap_name()).write_text(
            renderer.render_central_bootstrap(
                str(AdminEnvManager(Server().root).python),
                str(Server().root),
                str(self.bench.path),
                str(self.bench.logs_path / "central-bootstrap.log"),
            )
        )

    def get_checked_sandbox_properties(self, defs: list | None = None) -> list[str]:
        """Sandbox directives for the workload units, once a trial unit shows this host can start them."""
        production = self.bench.config.production
        if not production.is_sandboxed:
            return []
        # The bench's siblings are its neighbours, wherever the benches directory is.
        read_paths, write_paths = self.get_sandbox_paths()
        # Folders an app declares in the bench: for every unit, or for one process.
        declared = [*write_paths, *(path for pd in defs or [] for path in pd.write_paths)]
        PilotSandboxPaths.create_entries(self.bench, declared)
        properties = SystemdRenderer.get_sandbox_properties(
            self.bench.path, self.bench.path.parent, read_paths, write_paths
        )
        if error := self.get_python_error() or get_sandbox_error(properties):
            raise BenchError(
                f"Bench '{self.bench.config.name}' cannot run sandboxed units here: {error}\n"
                "Set sandbox = false under [production] to run the bench without it."
            )
        return properties

    def get_python_error(self) -> str:
        """Why the bench venv's Python cannot run beside the sandbox, or "". Outside the sandbox Pilot runs
        that Python with -P, so a workload's sites/frappe/ cannot replace Frappe, and -P needs 3.11.
        A new bench has no venv until setup builds it, and setup writes the units again then."""
        if not self.bench.python.exists():
            return ""
        version = self.bench.python_version
        if version >= (3, 11):
            return ""
        found = f"uses Python {'.'.join(map(str, version))}" if version else "has no known Python version"
        return (
            f"the bench venv {found}, and the sandbox needs 3.11 or later "
            "(python -P keeps sites/ off sys.path outside the sandbox)."
        )

    def get_sandbox_paths(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Paths every workload unit gets back from the masked home.

        Tier 1 is what Pilot needs and linked apps; tier 2 is what the active apps declare."""
        read = PilotSandboxPaths(self.bench).read
        write: list[str] = []
        active = self.bench.processes.active_apps
        for app in self.bench.apps():
            if app.is_linked:
                read.append(str(app.path.resolve()))
            if app.module_name in active:
                declared = app.processes.get_sandbox_paths()
                read += declared.read
                write += declared.write
        return tuple(read), tuple(write)

    def _workload_socket_text(self) -> dict[str, str]:
        """The workload socket units as they stand on disk, by name."""
        sockets = self.systemd_conf_dir.glob("*.socket") if self.systemd_conf_dir.is_dir() else []
        return {path.name: path.read_text() for path in sockets}

    @override
    def install_config(self) -> None:
        """Link and enable the units, then have the Pilot daemon serve the Admin."""
        self.install_units()
        self.apply_unit_action("start", UnitGroup.ADMIN)

    @override
    def start_workload(self) -> None:
        """Start the workload, then serve the Admin. An Admin request runs this, and the daemon sync, which
        may restart that daemon, must come last."""
        self.write_config()
        self.install_units()
        self.apply_unit_action("start", UnitGroup.WORKLOAD)
        self.apply_unit_action("start", UnitGroup.ADMIN)

    def install_units(self) -> None:
        """Link and enable the bench's units."""
        units = self.link_units()
        self._ensure_linger()

        env = self._systemctl_env()
        run_command(self._systemctl("daemon-reload"), env=env)
        # reset-failed clears rate-limit state so re-deploys can restart a socket.
        subprocess.run(self._systemctl("reset-failed", *units), capture_output=True, env=env)
        run_command(self._systemctl("enable", self._target_name()), env=env)
        self._enable_central_bootstrap(env)
        self._activate_sockets(env)

    def link_units(self) -> set[str]:
        """Link the bench's generated units into the user unit dir; stop and unlink dropped ones."""
        self.user_unit_dir.mkdir(parents=True, exist_ok=True)
        defs = self._prod_process_definitions()
        renderer = SystemdRenderer(self.bench.config.name)
        sockets = {socket for pd in defs if (socket := renderer.get_socket_name(pd))}
        units = (
            set(self._unit_name(pd.name) for pd in defs)
            | sockets
            | {self._target_name()}
            | self._central_bootstrap_units()
        )

        # Stop dropped units so they release ports before relinking.
        self._reap_stale_units(units)

        for dst in self.user_unit_dir.iterdir():
            if not dst.is_symlink():
                continue
            try:
                points_to_bench = dst.resolve(strict=False).parent == self.systemd_conf_dir.resolve()
            except OSError:
                continue
            if points_to_bench and dst.name not in units:
                dst.unlink()

        for unit in units:
            src = (self.systemd_conf_dir / unit).resolve()
            dst = self.user_unit_dir / unit
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            dst.symlink_to(src)
        return units

    def reopen_sockets(self) -> None:
        """Give each workload socket the address in its unit file, as after a port change."""
        self.changed_sockets = tuple(self._workload_socket_text())
        self._activate_sockets(self._systemctl_env())

    def _activate_sockets(self, env: dict) -> None:
        """A service that bound its port itself has to let go before its new socket can listen.
        A stopped workload keeps its sockets closed, or a request would start web alone."""
        is_workload_running = self.is_running()
        for socket in self.changed_sockets:
            service = socket.removesuffix(".socket") + ".service"
            was_active = subprocess.run(self._systemctl("is-active", service), capture_output=True, env=env)
            subprocess.run(self._systemctl("stop", service), capture_output=True, env=env)
            if not is_workload_running:
                continue
            run_command(self._systemctl("restart", socket), env=env, timeout=self.systemctl_timeout)
            if was_active.returncode == 0:
                run_command(self._systemctl("start", service), env=env, timeout=self.systemctl_timeout)
        self.changed_sockets = ()

    @staticmethod
    def _ensure_linger() -> None:
        """Units must survive logout. The installer enables this, so only reach
        for sudo - which cannot prompt from a task - when it somehow did not."""
        user = getpass.getuser()
        state = subprocess.run(
            ["loginctl", "show-user", user, "--property=Linger"],
            capture_output=True,
            text=True,
            check=False,
        )
        if state.stdout.strip() == "Linger=yes":
            return
        for command in (
            ["loginctl", "enable-linger", user],
            ["systemctl", "start", f"user@{os.getuid()}.service"],
        ):
            subprocess.run(Privileges.get_command(command), capture_output=True, check=False)

    @override
    def reload_manager_config(self) -> None:
        """Make systemd reread the units."""
        run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())

    @override
    def ensure_ready(self) -> None:
        """Install the units."""
        # Links the units an upgrade added, such as the web socket a web unit requires.
        self.install_config()

    @override
    def restart(self) -> None:
        """Restart the workload units, keeping sockets open."""
        # A target restart also restarts the sockets, which drops the requests waiting in them.
        if not self.is_running():
            return super().restart()
        self._restart_units(self.process_definitions, timeout=None)
        return None

    @override
    def apply_unit_action(self, action: str, role: UnitGroup) -> None:
        """Run an action on a group of units. The Pilot daemon serves the Admin, so an Admin start or stop
        clears or sets the bench's stopped mark there."""
        daemon = self.daemon
        if role is UnitGroup.WORKLOAD:
            run_command(self._systemctl(action, self._target_name()), env=self._systemctl_env())
        elif action == "restart":
            daemon.restart()
        elif action == "start":
            daemon.start_admin(self.bench.config.name)
            daemon.sync()
        else:
            daemon.stop_admin(self.bench.config.name)
            daemon.sync()

    @override
    def are_units_running(self, role: UnitGroup) -> bool:
        """Whether a group of units runs."""
        if role is UnitGroup.ADMIN:
            return self.daemon.is_admin_served(self.bench.config.name)
        try:
            result = subprocess.run(
                self._systemctl("is-active", self._target_name()),
                capture_output=True,
                env=self._systemctl_env(),
            )
            return result.returncode == 0
        except FileNotFoundError:
            return False

    @property
    def daemon(self) -> PilotDaemonService:
        """The Pilot daemon, which serves this bench's Admin and runs its task worker."""
        from pilot.core.server.daemon.service import PilotDaemonService

        return PilotDaemonService()

    @override
    def wake_admin(self) -> None:
        """Make sure the Pilot daemon runs. A stopped Admin stays stopped; the daemon still runs its worker."""
        self.daemon.sync()

    def start_admin(self) -> None:
        """Write and install the units, then start the Admin."""
        # Base start_admin only daemon-reloads; we need full install for a new bench.
        self.bench.logs_path.mkdir(parents=True, exist_ok=True)
        self.write_config()
        self.install_config()

    @override
    def get_process_states(self, definitions: list[ProcessDefinition]) -> dict[str, ProcessState]:
        """The state of each process."""
        units = {self._unit_name(definition.name): definition.name for definition in definitions}
        result = subprocess.run(
            self._systemctl("show", *units, "--property=Id,ActiveState,SubState,MainPID"),
            capture_output=True,
            text=True,
            env=self._systemctl_env(),
        )
        states = {}
        for block in result.stdout.strip().split("\n\n"):
            properties = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            name = units.get(properties.get("Id", ""))
            if name:
                state = f"{properties.get('ActiveState')} ({properties.get('SubState')})"
                states[name] = ProcessState(state, int(properties.get("MainPID") or 0) or None)
        return states

    @override
    def restart_processes(self, definitions: list[ProcessDefinition]) -> None:
        """Restart the processes."""
        # A restart waits for the slowest unit to stop, then for the units to start.
        timeout = self.systemctl_timeout + max(
            (definition.stop_timeout or 90 for definition in definitions), default=0
        )
        self._restart_units(definitions, timeout=timeout)

    def _restart_units(self, definitions: list[ProcessDefinition], timeout: int | None) -> None:
        """Restart the units; one started on connection restarts only if it runs, so it is not started early."""
        for action, on_connect in (("restart", False), ("try-restart", True)):
            units = [self._unit_name(pd.name) for pd in definitions if pd.starts_on_connect is on_connect]
            if units:
                run_command(self._systemctl(action, *units), env=self._systemctl_env(), timeout=timeout)

    def is_configured(self) -> bool:
        """Whether the bench target is enabled."""
        result = subprocess.run(
            self._systemctl("is-enabled", self._target_name()),
            capture_output=True,
            env=self._systemctl_env(),
        )
        return result.returncode == 0

    def remove_units(self) -> None:
        """Stop, disable and unlink every unit this bench owns (best-effort), and mark its Admin stopped."""
        env = self._systemctl_env()
        units = self._installed_bench_units() | {self._target_name()}
        subprocess.run(self._systemctl("stop", self._target_name()), capture_output=True, env=env)
        for unit in units:
            subprocess.run(self._systemctl("stop", unit), capture_output=True, env=env)
            subprocess.run(self._systemctl("disable", unit), capture_output=True, env=env)
        if self.user_unit_dir.is_dir():
            for dst in list(self.user_unit_dir.iterdir()):
                if not dst.is_symlink():
                    continue
                try:
                    if dst.resolve(strict=False).parent == self.systemd_conf_dir.resolve():
                        dst.unlink()
                except OSError:
                    continue
        subprocess.run(self._systemctl("daemon-reload"), capture_output=True, env=env)
        # The caller syncs the daemon as its last step: the sync may restart the daemon this runs in.
        self.daemon.stop_admin(self.bench.config.name)

    def _unit_name(self, service_name: str) -> str:
        """The unit name of a process."""
        return f"{self.bench.config.name}-{service_name}.service"

    def _central_bootstrap_name(self) -> str:
        """The Central bootstrap unit name."""
        return f"{self.bench.config.name}-central-bootstrap.service"

    def _central_bootstrap_units(self) -> set[str]:
        """The Central bootstrap units, if Central is on."""
        if not self.bench.config.central.enabled:
            return set()
        return {self._central_bootstrap_name()}

    def _enable_central_bootstrap(self, env: dict) -> None:
        """Enable and start the Central bootstrap unit."""
        for unit in self._central_bootstrap_units():
            run_command(self._systemctl("enable", "--now", unit), env=env)

    def _target_name(self) -> str:
        """The bench target name."""
        return f"{self.bench.config.name}.target"

    def _installed_bench_units(self) -> set[str]:
        """The installed units of this bench."""
        result = subprocess.run(
            self._systemctl(
                "list-units",
                "--all",
                "--no-legend",
                "--plain",
                "--type=service,socket",
                f"{self.bench.config.name}-*",
            ),
            capture_output=True,
            text=True,
            env=self._systemctl_env(),
        )
        units = set()
        for line in result.stdout.splitlines():
            parts = line.split()
            if parts and (parts[0].endswith(".service") or parts[0].endswith(".socket")):
                units.add(parts[0])
        return units

    def _reap_stale_units(self, desired: set[str]) -> None:
        """Stop and remove units that are no longer wanted."""
        env = self._systemctl_env()
        for unit in self._installed_bench_units() - desired:
            subprocess.run(self._systemctl("stop", unit), capture_output=True, env=env)
            subprocess.run(self._systemctl("disable", unit), capture_output=True, env=env)
