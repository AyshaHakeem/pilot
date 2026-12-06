from __future__ import annotations

from pathlib import Path

PATCH_NAME = Path(__file__).stem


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
    units = daemon.replaced_host_units
    for bench_dir in bench_dirs:
        units.update(get_admin_units(bench_dir))

    is_removed = daemon.remove_replaced_units(units)
    if bench_dirs or is_removed:
        # A daemon an earlier patch started while an old Admin held its port or lock must start again.
        daemon.sync(restart=is_removed)
    for bench_dir in bench_dirs:
        update_supervisor_admin(bench_dir)
        mark_applied(bench_dir, PATCH_NAME)
    if is_removed:
        print("Moved the Admins and the monitor onto the Pilot daemon.")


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
    config again, and supervisord starts the program again with the new command."""
    from pilot.config import BenchConfig
    from pilot.core.bench import Bench
    from pilot.managers.processes.supervisor import SupervisorProcessManager

    production = BenchConfig.read(bench_dir, validate=False).production
    if not production.enabled or production.process_manager != "supervisor":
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
