from __future__ import annotations

import typing
from pathlib import Path

from pilot.config.monitor import (
    bench_log_path,
    db_log_path,
    slow_query_log_path,
    system_log_path,
)
from pilot.exceptions import BenchError
from pilot.managers.platform import HostPlatform

if typing.TYPE_CHECKING:
    from pilot.core.bench import Bench


class MonitorConfigurator:
    """Runs the host-wide monitor and configures per-bench log files. The Pilot daemon runs host metrics
    and site uptime pings for every bench."""

    def __init__(self, bench: "Bench | None" = None):
        self.bench = bench

    def install(self) -> None:
        """Make sure the Pilot daemon, which runs the monitor, runs."""
        from pilot.core.server.daemon.service import PilotDaemonService

        PilotDaemonService().sync()

    @property
    def log_path(self) -> Path:
        """The bench metrics log."""
        return bench_log_path(self._require_bench().config.name)

    @property
    def system_log_path(self) -> Path:
        """The system metrics log."""
        return system_log_path()

    @property
    def db_log_path(self) -> Path:
        """The database metrics log."""
        return db_log_path()

    @property
    def slow_query_log_path(self) -> Path:
        """The slow query log."""
        return slow_query_log_path()

    def setup(self) -> None:
        """Install the monitor; raise unless the host runs Linux."""
        if not HostPlatform().is_linux:
            raise BenchError("Monitoring is only supported on linux based machines.")

        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def _require_bench(self) -> "Bench":
        """The bench; fail when none was given."""
        assert self.bench is not None, "MonitorConfigurator needs a bench for this operation"
        return self.bench
