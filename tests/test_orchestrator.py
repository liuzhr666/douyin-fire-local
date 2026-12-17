from __future__ import annotations

import logging
from dataclasses import replace
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from douyin_fire.artifacts import LOG_BACKUP_COUNT, LOG_MAX_BYTES, configure_logging, safe_contact_id
from douyin_fire.config import AppConfig, Friend
from douyin_fire.douyin_chat import (
    DouyinChatClient, DouyinChatError, SendNotDispatchedError, SendRejectedError, SendUncertainError,
)
from douyin_fire.ledger import DailyLedger
from douyin_fire.messages import MessageSelection, fingerprint
from douyin_fire.orchestrator import FireOrchestrator, default_client_factory
from douyin_fire.scheduler import ScheduleMissedError


class FakeClient:
    def __init__(self, *, send_error: Exception | None = None) -> None:
        self.active_identity: str | None = None
        self.send_calls = 0
        self.sent_messages: list[str] = []
        self.prepares = 0
        self.send_error = send_error

    def prepare_contact(self, friend: Friend) -> None:
        self.prepares += 1
        self.active_identity = friend.identity_key

    def assert_pre_send_conditions(self, friend: Friend) -> None:
        assert self.active_identity == friend.identity_key

    def send_and_verify(self, friend: Friend, message: str, *, before_enter: object = None) -> None:
        self.send_calls += 1
        self.sent_messages.append(message)
        assert self.active_identity == friend.identity_key
        if before_enter is not None:
            before_enter()
        if self.send_error:
            raise self.send_error

    def screenshot(self, path: Path) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
        return path.name


def _config(*, dry_run: bool = False, retry_count: int = 0, friend: Friend | None = None) -> AppConfig:
    return AppConfig(
        send_time=datetime.strptime("20:30", "%H:%M").time(),
        dry_run=dry_run,
        headless=False,
        wait_between_friends=0,
        retry_count=retry_count,
        retry_interval=0,
        schedule_grace_minutes=10,
        friends=(friend or Friend("固定备注A", True),),
    )


def _orchestrator(
    tmp_path: Path,
    client: FakeClient,
    *,
    dry_run: bool = False,
    retry_count: int = 0,
    friend: Friend | None = None,
    ledger: DailyLedger | None = None,
    messages: tuple[str, ...] = ("🔥",),
) -> FireOrchestrator:
    local_day = date(2026, 8, 31)
    return FireOrchestrator(
        config=_config(dry_run=dry_run, retry_count=retry_count, friend=friend),
        messages=messages,
        ledger=ledger or DailyLedger(tmp_path / "logs", local_day),
        screenshots_dir=tmp_path / "screenshots",
        logger=logging.getLogger("test_orchestrator"),
        client_factory=lambda: nullcontext(client),
        local_day=local_day,
        live_send_requested=not dry_run,
        sleep=lambda seconds: None,
    )


def test_local_selection_excludes_only_recent_confirmations_for_this_friend(tmp_path: Path) -> None:
    runner = _orchestrator(tmp_path, FakeClient(), messages=("a", "b", "c", "d"))
    friend = runner.config.friends[0]
    for age, texts in [(1, "ac"), (30, "b"), (31, "d")]:
        past = DailyLedger(runner.ledger.path.parent, runner.local_day - timedelta(days=age))
        past.friends[friend.identity_key] = {
            "status": "success", "message_sha256": fingerprint(texts[-1]),
            "confirmed_message_sha256s": [fingerprint(t) for t in texts],
        }
        past.friends["other"] = {"status": "success", "message_sha256": fingerprint("d")}
        past.flush()
    assert runner._selection_for(friend) == MessageSelection(3, fingerprint("d"), "d")
    runner.ledger.friends[friend.identity_key] = {
        "status": "failed_pre_send", "message_index": 0, "message_sha256": fingerprint("a"),
    }
    assert runner._selection_for(friend).text == "a"
    runner.ledger.friends[friend.identity_key]["status"] = "success"
    runner.messages = ("a", "b", "c")
    runner.config = replace(runner.config, always_send=True)
    assert runner._selection_for(friend).text == "b"


def test_contact_artifact_ids_do_not_collide_for_non_ascii_remarks() -> None:
    assert safe_contact_id("固定备注A") != safe_contact_id("固定备注B")


def test_dry_run_never_calls_send(tmp_path: Path) -> None:
    client = FakeClient()
    runner = _orchestrator(tmp_path, client, dry_run=True)

    runner.run()

    assert client.send_calls == 0
    assert runner.ledger.status("固定备注A") == "dry_run"
    assert runner.ledger.entry("固定备注A")["remark"] == "固定备注A"


@pytest.mark.parametrize("include_second", [True, False])
def test_per_contact_ai_text_never_uses_shared_fallback(tmp_path: Path, include_second: bool) -> None:
    client = FakeClient()
    runner = _orchestrator(tmp_path, client, messages=("forbidden fallback",))
    runner.config = replace(runner.config, friends=(Friend("固定备注A", True), Friend("固定备注B", True)))
    runner.messages_by_friend = {"固定备注A": ("message A",)}
    if include_second:
        runner.messages_by_friend["固定备注B"] = ("message B",)
    summary = runner.run()
    assert client.sent_messages == (["message A", "message B"] if include_second else ["message A"])
    assert summary.outcomes[1].status == ("success" if include_second else "failed_pre_send")
    assert "forbidden fallback" not in client.sent_messages


def test_same_remark_keeps_daily_message_and_terminal_status(tmp_path: Path) -> None:
    client = FakeClient()
    friend = Friend("固定备注A", True)
    runner = _orchestrator(tmp_path, client, friend=friend)

    runner.run()
    repeated_runner = _orchestrator(tmp_path, client, friend=friend, ledger=runner.ledger)
    repeated_runner.run()

    assert client.send_calls == 1
    assert repeated_runner.ledger.status("固定备注A") == "success"
    assert repeated_runner.ledger.entry("固定备注A")["message_sha256"] == runner.ledger.entry("固定备注A")["message_sha256"]


def test_always_send_ignores_same_day_success(tmp_path: Path) -> None:
    client = FakeClient()
    friend = Friend("固定备注A", True)
    runner = _orchestrator(tmp_path, client, friend=friend)
    runner.config = replace(runner.config, always_send=True)

    runner.run()
    runner.run()

    assert client.send_calls == 2
    assert runner.ledger.status("固定备注A") == "success"


def test_live_send_does_not_retain_dry_run_screenshot(tmp_path: Path) -> None:
    client = FakeClient()
    runner = _orchestrator(tmp_path, client, dry_run=True)
    runner.run()
    assert runner.ledger.entry("固定备注A")["screenshot"].endswith("_dry_run.png")

    runner.config = replace(runner.config, dry_run=False, always_send=True)
    runner.live_send_requested = True
    runner.run()

    assert runner.ledger.status("固定备注A") == "success"
    assert "screenshot" not in runner.ledger.entry("固定备注A")


def test_scheduled_rerun_sends_only_to_contacts_without_success(tmp_path: Path) -> None:
    client = FakeClient()
    runner = _orchestrator(tmp_path, client)
    runner.run()
    runner.scheduled = True
    runner.config = replace(runner.config, always_send=True, friends=(*runner.config.friends, Friend("另一个备注", True)))

    assert [outcome.status for outcome in runner.run().outcomes] == ["skipped", "success"]
    assert client.send_calls == 2


def test_deadline_closing_during_preparation_blocks_submission(tmp_path: Path) -> None:
    class Client(FakeClient):
        def prepare_contact(self, friend: Friend) -> None:
            super().prepare_contact(friend)
            runner.send_deadline = datetime.now().astimezone() - timedelta(seconds=1)

        def send_and_verify(self, friend, message, *, before_enter=None):
            before_enter()
            self.send_calls += 1

    client = Client()
    runner = _orchestrator(tmp_path, client)

    with pytest.raises(ScheduleMissedError):
        runner.run()

    assert client.send_calls == 0
    assert runner.ledger.status("固定备注A") is None


def test_uncertain_send_is_terminal_and_never_retried(tmp_path: Path) -> None:
    client = FakeClient(send_error=SendUncertainError("unknown"))
    runner = _orchestrator(tmp_path, client, retry_count=3)
    runner.config = replace(runner.config, always_send=True)

    runner.run()
    runner.run()

    assert client.send_calls == 1
    assert runner.ledger.status("固定备注A") == "unknown"


def test_uncertain_send_can_retry_when_explicitly_enabled(tmp_path: Path) -> None:
    class Client(FakeClient):
        send_intent = {
            "client_message_id": "3a321c1c-39c2-41fa-b163-146c5959fe28",
            "conversation_sha256": "a" * 64,
            "account_sha256": "b" * 64,
        }
        lookups = 0

        def reconcile_send(self, friend, entry):
            self.lookups += 1
            return None

    client = Client(send_error=SendUncertainError("unknown"))
    runner = _orchestrator(tmp_path, client, retry_count=2)
    runner.config = replace(runner.config, allow_uncertain_retry=True)

    summary = runner.run()

    assert summary.outcomes[0].status == "unknown"
    assert client.send_calls == 3
    assert client.lookups == 3
    assert runner.ledger.status("固定备注A") == "unknown"


def test_server_rejection_stays_visible_and_never_retries(tmp_path: Path) -> None:
    client = FakeClient(send_error=SendRejectedError("IM send_status=19; check_code=7"))
    runner = _orchestrator(tmp_path, client, retry_count=3)
    summary = runner.run()
    repeated = runner.run()
    assert client.send_calls == 1
    assert runner.ledger.status("固定备注A") == "rejected"
    assert summary.outcomes[0].status == repeated.outcomes[0].status == "rejected"
    assert "send_status=19" in repeated.outcomes[0].error_detail
    assert summary.has_attention_required
    assert "failed:1" in summary.compact_text()


@pytest.mark.parametrize("status", ["success", "sending", "unknown"])
def test_terminal_contacts_never_open_browser_and_unknown_stays_visible(tmp_path: Path, status: str) -> None:
    runner = _orchestrator(tmp_path, FakeClient())
    runner.ledger.mark_sending("固定备注A", remark="固定备注A", message_index=0, message_sha256=fingerprint("🔥"))
    if status == "success":
        runner.ledger.mark_success("固定备注A")
    elif status == "unknown":
        runner.ledger.mark_unknown("固定备注A", error_type="SendUncertainError", screenshot=None)
    runner.client_factory = lambda: (_ for _ in ()).throw(AssertionError("No browser should be opened"))
    runner.sleep = lambda _seconds: (_ for _ in ()).throw(AssertionError("No wait is needed"))

    summary = runner.run()

    assert summary.outcomes[0].status == ("skipped" if status == "success" else "unknown")
    assert summary.has_attention_required is (status != "success")


def test_interrupted_sending_state_requires_manual_confirmation(tmp_path: Path) -> None:
    client = FakeClient()
    ledger = DailyLedger(tmp_path / "logs", date(2026, 8, 31))
    ledger.mark_sending("固定备注A", remark="固定备注A", message_index=0, message_sha256=fingerprint("🔥"))
    runner = _orchestrator(tmp_path, client, ledger=ledger)

    summary = runner.run()

    assert summary.outcomes[0].status == "unknown"
    assert summary.outcomes[0].error_type == "SendingInterruptedError"
    assert summary.has_attention_required is True
    assert client.send_calls == 0
    assert ledger.status("固定备注A") == "sending"


def test_pre_send_error_after_sending_marker_remains_retryable(tmp_path: Path) -> None:
    client = FakeClient(send_error=SendNotDispatchedError("guard proved no dispatch"))
    runner = _orchestrator(tmp_path, client, retry_count=1)

    summary = runner.run()

    assert summary.outcomes[0].status == "failed_pre_send"
    assert client.send_calls == 2
    assert runner.ledger.status("固定备注A") == "failed_pre_send"


def test_unspecified_error_after_intent_is_uncertain_without_automatic_resend(tmp_path: Path) -> None:
    client = FakeClient(send_error=DouyinChatError("submission stage not known"))
    runner = _orchestrator(tmp_path, client, retry_count=3)

    assert runner.run().outcomes[0].status == "unknown"
    assert runner.run().outcomes[0].status == "unknown"
    assert client.send_calls == 1


def test_retry_does_not_wait_past_send_deadline(tmp_path: Path) -> None:
    class UnreadyClient(FakeClient):
        def prepare_contact(self, friend: Friend) -> None:
            super().prepare_contact(friend)
            raise DouyinChatError("search not ready")

    client = UnreadyClient()
    runner = _orchestrator(tmp_path, client, retry_count=3)
    runner.config = replace(runner.config, retry_interval=120)
    runner.send_deadline = datetime.now().astimezone() + timedelta(seconds=60)
    runner.sleep = lambda seconds: pytest.fail(f"Unexpected retry delay: {seconds}")

    assert runner.run().outcomes[0].status == "failed_pre_send"
    assert client.prepares == 1
    assert client.send_calls == 0


def test_wait_between_contacts_does_not_cross_deadline(tmp_path: Path) -> None:
    client = FakeClient()
    runner = _orchestrator(tmp_path, client)
    runner.config = replace(runner.config, wait_between_friends=120,
                            friends=(Friend("固定备注A", True), Friend("固定备注B", True)))
    runner.send_deadline = datetime.now().astimezone() + timedelta(seconds=60)
    runner.sleep = lambda seconds: pytest.fail(f"Unexpected next-contact delay: {seconds}")

    with pytest.raises(ScheduleMissedError):
        runner.run()

    assert client.sent_messages == ["🔥"]
    assert runner.ledger.status("固定备注A") == "success"
    assert runner.ledger.status("固定备注B") is None


def test_unknown_send_remains_persisted_if_deadline_passes_before_reconciliation(tmp_path: Path) -> None:
    class Client(FakeClient):
        send_intent = {
            "client_message_id": "7ae3cfd2-5fa0-4ea1-87dc-0b670ff4cbca",
            "conversation_sha256": "a" * 64,
            "account_sha256": "b" * 64,
        }

        def send_and_verify(self, friend, message, *, before_enter=None):
            before_enter()
            runner.send_deadline = datetime.now().astimezone() - timedelta(seconds=1)
            raise SendUncertainError("timeout")

        def reconcile_send(self, friend, entry):
            pytest.fail("Read-only reconciliation started after the deadline")

    runner = _orchestrator(tmp_path, Client(), retry_count=2)
    runner.config = replace(runner.config, allow_uncertain_retry=True)
    assert runner.run().outcomes[0].status == "unknown"
    assert runner.ledger.status("固定备注A") == "unknown"
    assert runner.ledger.entry("固定备注A")["client_message_id"] == Client.send_intent["client_message_id"]


def test_dry_run_does_not_write_previous_day_after_deadline(tmp_path: Path) -> None:
    class Client(FakeClient):
        def prepare_contact(self, friend: Friend) -> None:
            super().prepare_contact(friend)
            runner.send_deadline = datetime.now().astimezone() - timedelta(seconds=1)

    runner = _orchestrator(tmp_path, Client(), dry_run=True)
    with pytest.raises(ScheduleMissedError):
        runner.run()
    assert runner.ledger.status("固定备注A") is None


def test_screenshot_directory_failure_does_not_mask_original_failure(tmp_path: Path) -> None:
    class Client(FakeClient):
        def prepare_contact(self, friend: Friend) -> None:
            raise DouyinChatError("search not ready")

    runner = _orchestrator(tmp_path, Client())
    runner.screenshots_dir.write_text("not a directory", encoding="utf-8")
    assert runner.run().outcomes[0].error_detail == "search not ready"
    assert runner.ledger.status("固定备注A") == "failed_pre_send"


def test_confirmed_send_persistence_failure_is_not_retryable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient()
    runner = _orchestrator(tmp_path, client)
    def fail_mark_success(identity_key: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(runner.ledger, "mark_success", fail_mark_success)

    summary = runner.run()

    assert summary.outcomes[0].status == "unknown"
    assert client.send_calls == 1
    assert runner.ledger.status("固定备注A") == "unknown"


@pytest.mark.parametrize("fail_unknown_write", [False, True])
def test_disk_write_failure_after_confirmation_remains_uncertain_without_resending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_unknown_write: bool
) -> None:
    client = FakeClient()
    runner = _orchestrator(tmp_path, client, retry_count=2)
    original_flush = runner.ledger.flush

    def fail_after_send() -> None:
        status = runner.ledger.status("固定备注A")
        if status == "success" or (status == "unknown" and fail_unknown_write):
            raise OSError("disk full")
        original_flush()

    monkeypatch.setattr(runner.ledger, "flush", fail_after_send)

    summary = runner.run()
    persisted = DailyLedger(tmp_path / "logs", runner.local_day)
    repeated = _orchestrator(tmp_path, client, ledger=persisted).run()

    assert summary.outcomes[0].status == repeated.outcomes[0].status == "unknown"
    assert "success status could not be persisted" in summary.outcomes[0].error_detail
    assert client.send_calls == 1
    assert persisted.status("固定备注A") == ("sending" if fail_unknown_write else "unknown")


def test_pre_send_errors_can_retry(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    class RetryClient(FakeClient):
        def prepare_contact(self, friend: Friend) -> None:
            super().prepare_contact(friend)
            if self.prepares == 1:
                raise DouyinChatError("not ready")

    client = RetryClient()
    runner = _orchestrator(tmp_path, client, retry_count=1)

    runner.run()

    assert client.prepares == 2
    assert client.send_calls == 1
    assert runner.ledger.status("固定备注A") == "success"
    assert "attempt 1/2: DouyinChatError: not ready" in caplog.text
    assert "固定备注A" not in caplog.text


def test_message_selection_failure_does_not_abort_other_contacts(tmp_path: Path) -> None:
    client = FakeClient()
    local_day = date(2026, 8, 31)
    ledger = DailyLedger(tmp_path / "logs", local_day)
    ledger.record_pre_send_failure(
        "固定备注A",
        remark="固定备注A",
        message_index=0,
        message_sha256="old-message",
        error_type="OldError",
        screenshot=None,
    )
    config = AppConfig(
        send_time=datetime.strptime("20:30", "%H:%M").time(),
        dry_run=False,
        headless=False,
        wait_between_friends=0,
        retry_count=0,
        retry_interval=0,
        schedule_grace_minutes=10,
        friends=(Friend("固定备注A", True), Friend("固定备注B", True)),
    )
    runner = FireOrchestrator(
        config=config,
        messages=("new-message",),
        ledger=ledger,
        screenshots_dir=tmp_path / "screenshots",
        logger=logging.getLogger("test_orchestrator_selection_failure"),
        client_factory=lambda: nullcontext(client),
        local_day=local_day,
        live_send_requested=True,
        sleep=lambda seconds: None,
    )

    summary = runner.run()

    assert [outcome.status for outcome in summary.outcomes] == ["failed_pre_send", "success"]
    assert client.send_calls == 1
    assert ledger.status("固定备注A") == "failed_pre_send"
    assert "message_index" not in ledger.entry("固定备注A")
    assert ledger.status("固定备注B") == "success"


def test_authorized_resend_selects_from_current_candidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient()
    local_day = date(2026, 8, 31)
    ledger = DailyLedger(tmp_path / "logs", local_day)
    ledger.mark_sending("固定备注A", remark="固定备注A", message_index=0, message_sha256=fingerprint("old-message"))
    ledger.mark_success("固定备注A")
    ledger.authorize_resend("固定备注A", reason="User confirmed a resend")
    messages = ("new-message-a", "new-message-b", "new-message-c", "new-message-d")
    selected = MessageSelection(index=3, sha256=fingerprint(messages[3]), text=messages[3])
    monkeypatch.setattr("douyin_fire.orchestrator.choose_message", lambda candidates: selected)
    runner = _orchestrator(tmp_path, client, ledger=ledger, messages=messages)

    runner.run()

    assert client.sent_messages == ["new-message-d"]
    assert ledger.status("固定备注A") == "success"
    assert ledger.entry("固定备注A")["message_index"] == 3


@pytest.mark.parametrize("dry_run", [True, False])
def test_long_term_logs_use_safe_contact_id(tmp_path: Path, caplog: pytest.LogCaptureFixture, dry_run: bool) -> None:
    client = FakeClient()
    runner = _orchestrator(tmp_path, client, dry_run=dry_run)

    with caplog.at_level(logging.INFO, logger="test_orchestrator"):
        runner.run()

    assert "固定备注A" not in caplog.text
    assert safe_contact_id("固定备注A") in caplog.text


def test_logging_uses_size_rotation(tmp_path: Path) -> None:
    logger = configure_logging(tmp_path / "logs")
    try:
        file_handlers = [handler for handler in logger.handlers if isinstance(handler, RotatingFileHandler)]
        assert len(file_handlers) == 1
        assert file_handlers[0].maxBytes == LOG_MAX_BYTES
        assert file_handlers[0].backupCount == LOG_BACKUP_COUNT
    finally:
        for handler in logger.handlers:
            handler.close()
        logger.handlers.clear()


def test_client_factory_preserves_headless_setting_and_login_stays_visible(tmp_path: Path) -> None:
    background_client = default_client_factory(tmp_path / "profile", headless=True)()
    visible_client = default_client_factory(tmp_path / "profile", headless=False)()
    login_client = DouyinChatClient(tmp_path / "profile")

    assert background_client.headless is True
    assert visible_client.headless is False
    assert login_client.headless is False


def test_logging_without_console_still_writes_to_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("douyin_fire.artifacts.sys.stderr", None)
    logger = configure_logging(tmp_path / "logs")
    try:
        assert len(logger.handlers) == 1
        logger.info("Background logging works")
        assert "Background logging works" in (tmp_path / "logs" / "app.log").read_text(encoding="utf-8")
    finally:
        for handler in logger.handlers:
            handler.close()
        logger.handlers.clear()
