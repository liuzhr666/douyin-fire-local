import json
import logging
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from douyin_fire import cli, orchestrator
from douyin_fire.config import ConfigError, Friend, project_paths
from douyin_fire.orchestrator import ContactOutcome, RunSummary
from douyin_fire.run_state import RunState
from douyin_fire.scheduler import ScheduleMissedError, scheduled_deadline


@pytest.mark.parametrize(("hour", "minute", "eligible"), [(0, 1, False), (20, 29, False), (20, 30, True), (23, 58, True), (23, 59, False)])
def test_scheduled_catchup_window_stays_on_same_day(hour, minute, eligible):
    config = SimpleNamespace(send_time=time(20, 30))
    now = datetime(2026, 11, 18, hour, minute).astimezone()
    if eligible:
        assert scheduled_deadline(config, now) == now.replace(hour=23, minute=59)
    else:
        with pytest.raises(ScheduleMissedError):
            scheduled_deadline(config, now)


def test_login_mode_does_not_require_config_or_messages(tmp_path: Path, monkeypatch) -> None:
    logger = logging.getLogger("test_cli_login")
    called: list[Path] = []

    monkeypatch.setattr(cli, "configure_logging", lambda _logs_dir: logger)
    monkeypatch.setattr(cli, "_login", lambda paths, _logger, _notifier: called.append(paths.root) or 17)
    monkeypatch.setattr(cli, "load_config", lambda _paths: (_ for _ in ()).throw(AssertionError("config should not be read")))
    monkeypatch.setattr(cli, "load_messages", lambda _paths: (_ for _ in ()).throw(AssertionError("messages should not be read")))

    result = cli.main(["--login", "--root", str(tmp_path)])

    assert result == 17
    assert called == [tmp_path.resolve()]


def test_health_mode_does_not_require_messages_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logger = logging.getLogger("test_cli_health")
    checked: list[Path] = []

    monkeypatch.setattr(cli, "configure_logging", lambda _logs_dir: logger)
    monkeypatch.setattr(cli, "WindowsNotifier", lambda _logger: object())
    monkeypatch.setattr(cli, "load_config", lambda _paths: object())
    monkeypatch.setattr(cli, "load_messages", lambda _paths: (_ for _ in ()).throw(AssertionError("messages should not be read")))
    monkeypatch.setattr(cli, "_check_scheduled_health", lambda paths, _config, _logger, _notifier: checked.append(paths.root) or 19)

    result = cli.main(["--check-scheduled-health", "--root", str(tmp_path)])

    assert result == 19
    assert checked == [tmp_path.resolve()]


@pytest.mark.parametrize("ok", [True, False])
def test_offline_health_cli_reports_without_runtime_side_effects(tmp_path, monkeypatch, capsys, ok):
    calls = []

    def check(paths, **options):
        calls.append((paths.root, options))
        return {"ok": ok}

    monkeypatch.setattr(cli, "check_health", check)
    monkeypatch.setattr(cli, "configure_logging", lambda *_: pytest.fail("no runtime logging"))
    args = ["--root", str(tmp_path), "--health-check", "--cleanup-days", "5", "--dry-run"]
    assert cli.main(args) == (0 if ok else cli.EXIT_HEALTH_FAILED)
    assert json.loads(capsys.readouterr().out) == {"ok": ok}
    assert calls == [(tmp_path, {"retention_days": 5, "dry_run": True})]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("args", [
    ["--cleanup-days", "5"], ["--health-check", "--cleanup-days", "0"],
    ["--health-check", "--cleanup-days", "36501"], ["--health-check", "--send"],
    ["--health-check", "--login"], ["--health-check", "--once"],
    ["--health-check", "--scheduled"], ["--health-check", "--test-notification"],
])
def test_invalid_health_arguments_stop_before_runtime(args, tmp_path):
    with pytest.raises(SystemExit) as failure:
        cli.main(["--root", str(tmp_path), *args])
    assert failure.value.code == 2
    assert not list(tmp_path.iterdir())


def test_manual_run_crossing_midnight_stops_before_browser(tmp_path, monkeypatch):
    class BeforeMidnight(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 11, 9, 23, 59, 59).astimezone()

    class AfterMidnight(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 11, 10, 0, 0, 1).astimezone()

    monkeypatch.setattr(cli, "datetime", BeforeMidnight)
    monkeypatch.setattr(orchestrator, "datetime", AfterMidnight)
    monkeypatch.setattr(cli, "configure_logging", lambda _: logging.getLogger("midnight"))
    monkeypatch.setattr(cli, "WindowsNotifier", lambda _: SimpleNamespace(notify=lambda *_: None))
    monkeypatch.setattr(cli, "load_config", lambda _: SimpleNamespace(
        friends=(Friend("A", True),), dry_run=True, headless=True, always_send=False,
    ))
    monkeypatch.setattr(cli, "load_messages", lambda _: ("fixture",))
    monkeypatch.setattr(cli, "default_client_factory", lambda *a, **kw: lambda: pytest.fail("no browser"))

    assert cli.main(["--once", "--dry-run", "--root", str(tmp_path)]) == 3
    assert not list((tmp_path / "logs").glob("*.json"))


def test_missing_ai_text_stops_before_browser_and_never_loads_fixed_text(tmp_path, monkeypatch):
    notifications = []
    monkeypatch.setattr(cli, "configure_logging", lambda _: logging.getLogger("ai-test"))
    monkeypatch.setattr(cli, "WindowsNotifier",
                        lambda _: SimpleNamespace(notify=lambda title, body: notifications.append(title)))
    monkeypatch.setattr(cli, "load_config",
                        lambda _: SimpleNamespace(ai_daily_messages=True, friends=(Friend("A", True),)))
    monkeypatch.setattr(cli, "load_messages",
                        lambda _: (_ for _ in ()).throw(AssertionError("Fixed candidates must not load")))
    monkeypatch.setattr(cli, "load_daily_messages",
                        lambda *args: (_ for _ in ()).throw(ConfigError("Today's AI text missing")))
    monkeypatch.setattr(cli, "default_client_factory",
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("No browser allowed")))
    assert cli.main(["--once", "--send", "--root", str(tmp_path)]) == 2
    assert notifications == ["Douyin Fire 今日 AI 文案未就绪"]


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (("success",), 0),
        (("dry_run",), 0),
        (("skipped",), 0),
        (("failed_pre_send",), cli.EXIT_SEND_FAILED),
        (("rejected",), cli.EXIT_SEND_FAILED),
        (("unknown",), cli.EXIT_SEND_UNCERTAIN),
        (("failed_pre_send", "unknown"), cli.EXIT_SEND_UNCERTAIN),
        (("rejected", "unknown"), cli.EXIT_SEND_UNCERTAIN),
    ],
)
def test_main_reports_contact_failures_to_task_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statuses: tuple[str, ...], expected: int
) -> None:
    notifications: list[tuple[str, str]] = []
    summary = RunSummary(tuple(ContactOutcome(f"contact{index}", status) for index, status in enumerate(statuses)))

    class FakeOrchestrator:
        def __init__(self, **kwargs: object) -> None:
            self.callback = kwargs["on_outcome"]

        def run(self) -> RunSummary:
            for outcome in summary.outcomes:
                self.callback(outcome)
            return summary

    monkeypatch.setattr(cli, "configure_logging", lambda _path: logging.getLogger("test_exit_code"))
    monkeypatch.setattr(cli, "WindowsNotifier", lambda _logger: SimpleNamespace(notify=lambda title, body: notifications.append((title, body))))
    monkeypatch.setattr(cli, "load_config", lambda _paths: SimpleNamespace(dry_run=False, headless=True))
    monkeypatch.setattr(cli, "load_messages", lambda _paths: ("fixture",))
    monkeypatch.setattr(cli, "FireOrchestrator", FakeOrchestrator)

    assert cli.main(["--once", "--send", "--scheduled", "--root", str(tmp_path)]) == expected
    assert bool(notifications) == (statuses != ("skipped",))
    assert RunState(tmp_path / "logs")._load()["summary"] == summary.compact_text()


def test_configuration_error_is_logged_without_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    notifications: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "configure_logging", lambda _path: logging.getLogger("test_config_error"))
    monkeypatch.setattr(cli, "WindowsNotifier", lambda _logger: SimpleNamespace(notify=lambda title, body: notifications.append((title, body))))
    monkeypatch.setattr(cli, "load_config", lambda _paths: (_ for _ in ()).throw(ConfigError("retry_count must be a whole number")))
    monkeypatch.setattr("sys.stderr", None)

    with caplog.at_level(logging.ERROR, logger="test_config_error"):
        assert cli.main(["--root", str(tmp_path)]) == 2

    assert "retry_count must be a whole number" in caplog.text
    assert "retry_count must be a whole number" in notifications[0][1]


@pytest.mark.parametrize("healthy", [True, False])
def test_health_exit_code_remains_failed_after_notification_was_shown(tmp_path: Path, healthy: bool) -> None:
    paths = project_paths(tmp_path)
    notifications: list[tuple[str, str]] = []
    config = SimpleNamespace(
        send_time=(datetime.now().astimezone() - timedelta(minutes=1)).time(),
        schedule_grace_minutes=10,
        friends=(Friend("fixed", True),),
        dry_run=False,
    )
    local_day = cli.scheduled_run_day(now=datetime.now().astimezone(), send_time=config.send_time)
    if healthy:
        state = RunState(paths.logs_dir)
        state.start(local_day)
        state.finish("confirmed:1 dry-run:0 failed:0 unknown:0 skipped:0")
        ledger = cli.DailyLedger(paths.logs_dir, local_day)
        ledger.mark_sending("fixed", remark="fixed", message_index=0, message_sha256="fixture")
        ledger.mark_success("fixed")
    notifier = SimpleNamespace(notify=lambda title, body: notifications.append((title, body)))
    logger = logging.getLogger("test_health_exit")

    for _ in range(2):
        assert cli._check_scheduled_health(paths, config, logger, notifier) == (0 if healthy else cli.EXIT_HEALTH_FAILED)
    assert len(notifications) == (0 if healthy else 1)


def test_health_read_error_is_visible_without_console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notifications: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "configure_logging", lambda _path: logging.getLogger("test_health_read_error"))
    monkeypatch.setattr(cli, "WindowsNotifier", lambda _logger: SimpleNamespace(notify=lambda title, body: notifications.append((title, body))))
    monkeypatch.setattr(cli, "load_config", lambda _paths: object())
    monkeypatch.setattr(cli, "_check_scheduled_health", lambda *_args: (_ for _ in ()).throw(OSError("permission denied")))

    assert cli.main(["--check-scheduled-health", "--root", str(tmp_path)]) == cli.EXIT_HEALTH_FAILED
    assert "OSError" in notifications[0][1]
