from datetime import date, datetime
from pathlib import Path

import pytest

from douyin_fire.ledger import DailyLedger
from douyin_fire.run_state import RunState, scheduled_run_day


def test_health_check_after_midnight_inspects_previous_scheduled_day() -> None:
    now = datetime(2026, 9, 2, 0, 15).astimezone()

    assert scheduled_run_day(now=now, send_time=datetime.strptime("23:45", "%H:%M").time()) == date(2026, 9, 1)


def test_health_check_after_send_time_inspects_current_scheduled_day() -> None:
    now = datetime(2026, 9, 1, 21, 0).astimezone()

    assert scheduled_run_day(now=now, send_time=datetime.strptime("20:30", "%H:%M").time()) == date(2026, 9, 1)


def test_missing_scheduled_run_reports_missed(tmp_path: Path) -> None:
    result = RunState(tmp_path).check(local_day=date(2026, 9, 1), send_time=datetime.strptime("20:30", "%H:%M").time(), grace_minutes=10)
    assert result.status == "missed"
    assert "本次检查不会触发发送" in result.message


def test_started_but_unfinished_run_reports_attention(tmp_path: Path) -> None:
    state = RunState(tmp_path)
    state.start(date(2026, 9, 1))

    result = state.check(local_day=date(2026, 9, 1), send_time=datetime.strptime("20:30", "%H:%M").time(), grace_minutes=10)
    assert result.status == "unfinished"


def test_finished_run_is_healthy_and_notification_marker_persists(tmp_path: Path) -> None:
    state = RunState(tmp_path)
    state.start(date(2026, 9, 1))
    state.finish("confirmed:1 dry-run:0 failed:0 unknown:0 skipped:0")

    result = state.check(local_day=date(2026, 9, 1), send_time=datetime.strptime("20:30", "%H:%M").time(), grace_minutes=10)
    assert result.status == "healthy"
    assert not state.health_notified(date(2026, 9, 1))
    state.mark_health_notified()
    assert state.health_notified(date(2026, 9, 1))


def test_finished_run_with_attention_outcome_is_not_reported_healthy(tmp_path: Path) -> None:
    state = RunState(tmp_path)
    state.start(date(2026, 9, 1))
    state.finish("confirmed:0 dry-run:0 failed:0 unknown:1 skipped:0")

    result = state.check(local_day=date(2026, 9, 1), send_time=datetime.strptime("20:30", "%H:%M").time(), grace_minutes=10)

    assert result.status == "attention"


@pytest.mark.parametrize("summary", ["", "garbled", "failed:0", "confirmed:1 dry-run:0 failed:-1 unknown:0 skipped:0"])
def test_malformed_summary_is_never_healthy(tmp_path: Path, summary: str) -> None:
    state = RunState(tmp_path)
    state.start(date(2026, 9, 1))
    state.finish(summary)
    assert state.check(local_day=date(2026, 9, 1), send_time=datetime.strptime("20:30", "%H:%M").time(), grace_minutes=10).status == "attention"


@pytest.mark.parametrize(
    ("status", "dry_run", "expected"),
    [
        ("success", False, "healthy"),
        ("unknown", False, "attention"),
        ("sending", False, "attention"),
        ("dry_run", False, "attention"),
        ("dry_run", True, "healthy"),
        (None, False, "attention"),
    ],
)
def test_health_checks_each_enabled_contact_ledger(
    tmp_path: Path, status: str | None, dry_run: bool, expected: str
) -> None:
    local_day = date(2026, 9, 1)
    state = RunState(tmp_path)
    state.start(local_day, dry_run=dry_run)
    state.finish("confirmed:0 dry-run:0 failed:0 unknown:0 skipped:1")
    ledger = DailyLedger(tmp_path, local_day)
    if status is not None:
        ledger.friends["fixed"] = {"status": status}
        ledger.flush()
    result = state.check(
        local_day=local_day,
        send_time=datetime.strptime("20:30", "%H:%M").time(),
        grace_minutes=10,
        expected_contacts=("fixed",),
    )
    assert result.status == expected
    if expected != "healthy":
        assert "fixed" in result.message


@pytest.mark.parametrize("payload", ["[]", "{broken", '"string"'])
def test_corrupt_ledger_is_reported_without_overwriting_it(tmp_path: Path, payload: str) -> None:
    local_day = date(2026, 9, 1)
    state = RunState(tmp_path)
    state.start(local_day)
    state.finish("confirmed:1 dry-run:0 failed:0 unknown:0 skipped:0")
    path = tmp_path / "2026-09-01.json"
    path.write_text(payload, encoding="utf-8")

    result = state.check(
        local_day=local_day,
        send_time=datetime.strptime("20:30", "%H:%M").time(),
        grace_minutes=10,
        expected_contacts=("fixed",),
    )
    assert result.status == "ledger_error"
    assert path.read_text(encoding="utf-8") == payload
