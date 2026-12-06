from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.core.server.daemon.service import PilotDaemonService
from pilot.core.server.monitoring_config import MonitorConfigurator


def test_monitor_install_makes_sure_the_daemon_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    syncs: list[bool] = []
    monkeypatch.setattr(PilotDaemonService, "sync", lambda self, restart=False: syncs.append(restart))

    MonitorConfigurator().install()

    assert syncs == [False]


def test_site_storage_install_is_idempotent(tmp_path: Path) -> None:
    from pilot.core.site.storage.systemd import SiteStorageConfigurator

    unit_dir = tmp_path / "user_units"
    with (
        patch("pilot.core.server.Server.root", tmp_path),
        patch("pilot.managers.systemd_user.user_unit_dir", return_value=unit_dir),
        patch("pilot.managers.systemd_user.run_command"),
        patch("pilot.managers.environment.AdminEnvManager"),
    ):
        configurator = SiteStorageConfigurator()
        configurator.install()
        with patch("pilot.managers.systemd_user.install_user_timer") as install:
            configurator.install()
        install.assert_not_called()

    assert (unit_dir / "pilot-storage.service").exists()
    timer = (unit_dir / "pilot-storage.timer").read_text()
    assert "OnCalendar=00/6:00:00" in timer
    assert "Persistent=true" in timer
