from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from douyin_fire import health
from douyin_fire.config import project_paths


NOW = datetime(2026, 11, 24, 20, 30, tzinfo=timezone(timedelta(hours=8)))


@pytest.fixture
def local_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = project_paths(tmp_path)
    paths.config_file.write_text(json.dumps({
        "send_time": "20:30", "dry_run": True, "headless": True,
        "wait_between_friends": 1, "retry_count": 1, "retry_interval": 1,
        "friends": [{"remark": "Example", "enabled": True}],
    }), encoding="utf-8")
    paths.messages_file.write_text('{"messages":["hello"]}', encoding="utf-8")
    paths.logs_dir.mkdir()
    paths.screenshots_dir.mkdir()
    paths.profile_dir.mkdir()
    monkeypatch.setattr(health, "_task_status", lambda: {
        "status": "checked", "tasks": {"DouyinFireLocal": "Disabled"},
    })
    return paths


def _write_old(path: Path, content: str = "old") -> Path:
    path.write_text(content, encoding="utf-8")
    modified = (NOW - timedelta(days=40)).timestamp()
    os.utime(path, (modified, modified))
    return path


def test_read_only_health_counts_log_levels_and_last_login_evidence(local_project) -> None:
    _write_old(local_project.logs_dir / "app.log.1",
               "2026-10-01 11:00:00,000 ERROR outside window\n"
               "2026-11-20 11:00:00,000 INFO Verified one message send for contact_example.\n")
    logfile = local_project.logs_dir / "app.log"
    logfile.write_text(
        "2026-11-22 11:00:00,000 ERROR Runtime problem\n"
        "Traceback line\n"
        "2026-11-24 12:00:00,000 WARNING contact_example status=failed_pre_send "
        "reason=抖音登录未恢复，请运行 login.bat 重新登录\n"
        "2026-11-25 11:00:00,000 ERROR future\n",
        encoding="utf-8",
    )
    report = health.check_health(local_project, now=NOW)
    assert report["ok"]
    assert report["configuration"] == "valid"
    assert report["scheduled_tasks"]["tasks"]["DouyinFireLocal"] == "Disabled"
    assert report["log_statistics"] == {
        "window_days": 30, "records": 3, "warnings": 1, "error_records": 1, "error_rate": 1 / 3,
    }
    assert report["login"] == {
        "profile_present": True,
        "current_status": "unverified_offline",
        "latest_log_evidence": {"at": "2026-11-24 12:00:00,000", "status": "last_reported_expired"},
    }
    assert report["storage"]["age_days"] == 30
    assert report["storage"]["logs"]["old_files"] == 1
    assert not local_project.lock_file.exists()
    assert (local_project.logs_dir / "app.log.1").exists()


def test_cleanup_and_dry_run_respect_boundaries_and_protected_artifacts(local_project) -> None:
    logs = local_project.logs_dir
    captures = local_project.screenshots_dir
    removed = [
        _write_old(logs / "app.log.2"),
        _write_old(logs / "2026-10-24.json"),
        _write_old(captures / "2026-11-20_contact_0123456789_timeout.png"),
    ]
    protected = [
        _write_old(logs / "2026-10-25.json"),
        _write_old(logs / "app.log"), _write_old(logs / "run-state.json"),
        _write_old(logs / "2026-11-17.json"), _write_old(logs / "2026-11-24.json"),
        _write_old(logs / "2026-02-31.json"),
        _write_old(captures / "2026-11-23_contact_0123456789_timeout.png"),
        _write_old(captures / "other.png"),
    ]
    nested = logs / "other"
    nested.mkdir()
    protected.append(_write_old(nested / "app.log.9"))

    preview = health.check_health(local_project, retention_days=1, dry_run=True, now=NOW)
    assert preview["ok"]
    assert preview["storage"]["logs"]["files"] == 9
    assert preview["storage"]["logs"]["old_files"] == 2
    assert preview["storage"]["screenshots"]["old_bytes"] == 3
    assert preview["storage"]["logs"]["removed_files"] == 0
    assert all(file.exists() for file in removed + protected)
    assert not local_project.lock_file.exists()

    actual = health.check_health(local_project, retention_days=1, now=NOW)
    assert actual["ok"]
    assert actual["storage"]["logs"]["removed_bytes"] == 6
    assert actual["storage"]["screenshots"]["removed_files"] == 1
    assert not any(file.exists() for file in removed)
    assert all(file.exists() for file in protected)


def test_invalid_message_configuration_and_empty_history_are_reported(local_project) -> None:
    local_project.messages_file.write_text("not JSON", encoding="utf-8")
    report = health.check_health(local_project, now=NOW)
    assert not report["ok"]
    assert report["configuration"] == "invalid"
    assert any("messages.json" in error for error in report["errors"])
    assert report["log_statistics"]["error_rate"] is None
    assert report["login"]["latest_log_evidence"] is None


def test_cleanup_handles_an_active_run_without_removing_candidates(local_project, monkeypatch) -> None:
    path = _write_old(local_project.logs_dir / "app.log.2")

    def occupied(*args):
        raise health.RunAlreadyActiveError("already active")

    monkeypatch.setattr(health, "SingleRunLock", occupied)
    report = health.check_health(local_project, retention_days=1, now=NOW)
    assert not report["ok"]
    assert any("RunAlreadyActiveError" in error for error in report["errors"])
    assert path.exists()


def test_health_checks_active_ai_file_and_respects_preparation_deadline(local_project):
    config = json.loads(local_project.config_file.read_text(encoding="utf-8"))
    config["ai_daily_messages"] = True
    local_project.config_file.write_text(json.dumps(config), encoding="utf-8")
    local_project.messages_file.unlink()  # Fixed candidates are optional in AI mode.
    earlier = NOW - timedelta(minutes=1)
    pending = health.check_health(local_project, now=earlier)
    assert pending["ok"] and any("not been prepared" in w for w in pending["warnings"])
    assert not health.check_health(local_project, now=NOW)["ok"]
    ready = local_project.root / "daily_messages" / f"{NOW.date()}.json"
    ready.parent.mkdir()
    ready.write_text("{}", encoding="utf-8")
    assert not health.check_health(local_project, now=earlier)["ok"]
    ready.write_text(json.dumps({"date": str(NOW.date()), "messages": {"Example": "hello"}}), encoding="utf-8")
    assert health.check_health(local_project, now=NOW)["ok"]


def test_windows_task_query_is_read_only_and_missing_tasks_are_reported(monkeypatch) -> None:
    monkeypatch.setattr(health.os, "name", "nt")
    monkeypatch.setattr(health.subprocess, "CREATE_NO_WINDOW", 0, raising=False)

    def query(argv, **kwargs):
        assert "Get-ScheduledTask" in argv[-1]
        assert "Start-ScheduledTask" not in argv[-1]
        assert kwargs["timeout"] == 10
        return subprocess.CompletedProcess(argv, 0, '{"name":"DouyinFireLocal","state":"Ready"}')

    monkeypatch.setattr(health.subprocess, "run", query)
    assert health._task_status() == {
        "status": "checked",
        "tasks": {"DouyinFireLocal": "Ready", "DouyinFireLocal-HealthCheck": "not_registered"},
    }


def test_retention_limit_accepts_a_cutoff_before_the_unix_epoch(local_project) -> None:
    _write_old(local_project.logs_dir / "app.log.1")
    report = health.check_health(local_project, retention_days=36500, dry_run=True, now=NOW)
    assert report["ok"]
    assert report["storage"]["logs"]["old_files"] == 0


@pytest.mark.parametrize("dry_run, retention_days", [(False, None), (True, 1), (False, 1)])
def test_health_does_not_follow_redirected_log_directory(local_project, dry_run, retention_days) -> None:
    outside = local_project.root / "other"
    outside.mkdir()
    protected = _write_old(outside / "app.log.1", "2026-11-20 11:00:00,000 ERROR outside\n")
    local_project.logs_dir.rmdir()
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/j", str(local_project.logs_dir), str(outside)],
            check=True, capture_output=True,
        )
    else:
        local_project.logs_dir.symlink_to(outside, target_is_directory=True)

    report = health.check_health(local_project, dry_run=dry_run, retention_days=retention_days, now=NOW)
    assert not report["ok"]
    assert "logs: expected a local directory" in report["errors"]
    assert report["log_statistics"]["records"] == 0
    assert report["storage"]["logs"]["files"] == 0
    assert not local_project.lock_file.exists()
    assert protected.exists()
