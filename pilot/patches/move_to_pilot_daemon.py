from __future__ import annotations

import os
import subprocess
import typing
from pathlib import Path

if typing.TYPE_CHECKING:
    from pilot.core.server.daemon.service import PilotDaemonService

PATCH_NAME = Path(__file__).stem
# What the daemon imports to stay up. The old Admin environment had gunicorn, not uvicorn and a2wsgi.
DAEMON_IMPORTS = "import a2wsgi, uvicorn, pilot.core.server.daemon"


def run(benches_root: Path) -> None:
    """Replace each systemd bench's Admin units and the monitor's with the Pilot daemon.

    The old units stop before the daemon starts, as an Admin holds its port and its bench's task worker lock.
    An update task that runs this as a child of an old Admin outlives it: that unit stops its main process only.
    The host units go on a host without benches too, where nothing marks the patch applied: the old monitor
    unit would restart forever on code that no longer runs it."""
    from pilot.core.server.daemon.service import PilotDaemonService
    from pilot.internal.patch_state import is_applied, mark_applied

    bench_dirs = [
        bench_dir
        for bench_dir in sorted(benches_root.glob("*"))
        if (bench_dir / "bench.toml").is_file() and not is_applied(bench_dir, PATCH_NAME)
    ]
    daemon = PilotDaemonService()
    if bench_dirs and daemon.is_needed:
        # Before the old units go, so a failure leaves them serving.
        prepare_admin_environment()
    units = daemon.replaced_host_units
    for bench_dir in bench_dirs:
        units.update(get_admin_units(bench_dir))

    is_removed = daemon.remove_replaced_units(units)
    if bench_dirs or is_removed:
        # A daemon an earlier patch started while an old Admin held its port or lock must start again.
        start_daemon(daemon, restart=is_removed)
    for bench_dir in bench_dirs:
        update_supervisor_admin(bench_dir)
        mark_applied(bench_dir, PATCH_NAME)
    if is_removed:
        print("Moved the Admins and the monitor onto the Pilot daemon.")


def prepare_admin_environment() -> None:
    """Install the Admin dependencies, and fail unless the Admin Python imports what the daemon needs.
    A `Type=simple` unit that dies on an import still reads as active right after its start."""
    from pilot.core.server import Server
    from pilot.exceptions import BenchError
    from pilot.managers.environment import AdminEnvManager

    root = Server().root
    environment = AdminEnvManager(root)
    environment.ensure()
    result = subprocess.run(
        [str(environment.python), "-c", DAEMON_IMPORTS],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise BenchError(f"The admin environment cannot run the Pilot daemon:\n{result.stderr.strip()}")


def start_daemon(daemon: PilotDaemonService, restart: bool) -> None:
    """Bring the daemon up and wait for it. A patch runs in its own process, never inside the daemon, so
    waiting is safe."""
    from pilot.exceptions import BenchError

    daemon.sync(restart=restart, wait=True)
    if daemon.is_needed and not daemon.is_active:
        raise BenchError(
            f"{daemon.service_name} did not start. See `systemctl --user status {daemon.service_name}` "
            f"and {daemon.log_dir / 'pilot.error.log'}."
        )


def get_admin_units(bench_dir: Path) -> dict[str, list[Path]]:
    """A systemd bench's old Admin units with their files, the socket first so no request starts the service
    again. None for another bench."""
    from pilot.config import BenchConfig

    config = BenchConfig.read(bench_dir, validate=False)
    if config.production.process_manager != "systemd":
        return {}
    services = bench_dir / "config" / "services"
    socket, service = f"{config.name}-admin.socket", f"{config.name}-admin.service"
    return {
        socket: [services / socket],
        service: [services / service, bench_dir / "config" / "admin-gunicorn.conf.py"],
    }


def update_supervisor_admin(bench_dir: Path) -> None:
    """A supervisor bench's `admin` program still names the old Admin server, which is gone. Write its
    config again, and supervisord starts the program again with the new command. A bench still in its
    setup wizard has that config too, as its Admin runs under supervisord."""
    from pilot.config import BenchConfig
    from pilot.core.bench import Bench
    from pilot.managers.processes.supervisor import SupervisorProcessManager

    if BenchConfig.read(bench_dir, validate=False).production.process_manager != "supervisor":
        return
    manager = SupervisorProcessManager(Bench(bench_dir))
    if not manager.is_configured():
        return
    manager.write_config()
    manager.reload_manager_config()
    (bench_dir / "config" / "admin-gunicorn.conf.py").unlink(missing_ok=True)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
