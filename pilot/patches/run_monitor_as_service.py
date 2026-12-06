from __future__ import annotations

from pathlib import Path

PATCH_NAME = Path(__file__).stem


def run(benches_root: Path) -> None:
    """Remove the pilot-monitor and pilot-uptime timers. The Pilot daemon runs the monitor now, and the
    move_to_pilot_daemon patch starts it. The timers are host-wide, so the first bench that needs it removes them."""
    from pilot.core.server import Server
    from pilot.core.server.daemon.service import PilotDaemonService
    from pilot.internal.patch_state import is_applied, mark_applied

    root = Server().root
    timers = {
        "pilot-monitor.timer": [root / "system" / "monitor" / "pilot-monitor.timer"],
        "pilot-uptime.timer": [root / "system" / "uptime" / "pilot-uptime.timer"],
        "pilot-uptime.service": [root / "system" / "uptime" / "pilot-uptime.service"],
    }
    for bench_dir in sorted(benches_root.glob("*")):
        if not bench_dir.is_dir() or not (bench_dir / "bench.toml").exists():
            continue
        if is_applied(bench_dir, PATCH_NAME):
            continue
        if PilotDaemonService().remove_replaced_units(timers):
            print("Removed the monitor and uptime timers.")
        mark_applied(bench_dir, PATCH_NAME)


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from pilot.core.server import Server

    run(Server().benches_dir)
