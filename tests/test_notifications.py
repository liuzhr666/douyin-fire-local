from __future__ import annotations

import logging
import subprocess

import pytest

from douyin_fire.cli import _notify_outcome, user_facing_failure_reason
from douyin_fire.notifications import WindowsNotifier, toast_command
from douyin_fire.orchestrator import ContactOutcome


def test_toast_command_uses_encoded_payload_and_preserves_text_safely() -> None:
    command = toast_command(type("Notification", (), {"title": "标题 <tag>", "body": "正文 $value"})())
    assert command
    assert "标题" not in command
    assert "正文" not in command


def test_notification_runner_uses_hidden_noninteractive_powershell() -> None:
    calls: list[tuple[object, dict[str, object]]] = []

    def runner(*args: object, **kwargs: object) -> object:
        calls.append((args, kwargs))
        return object()

    notifier = WindowsNotifier(logging.getLogger("test_notification"), runner=runner)
    notifier.notify("title", "body")

    args, kwargs = calls[0]
    assert args[0][:5] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden"]
    assert kwargs["timeout"] == 5
    assert kwargs["capture_output"] is True
    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_notification_failure_does_not_raise() -> None:
    def runner(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired("powershell.exe", 5)

    notifier = WindowsNotifier(logging.getLogger("test_notification"), runner=runner)
    notifier.notify("title", "body")


def test_notification_nonzero_exit_logs_sanitized_warning(caplog: pytest.LogCaptureFixture) -> None:
    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[object]:
        return subprocess.CompletedProcess(args=["powershell.exe"], returncode=1)

    logger = logging.getLogger("test_notification_nonzero")
    notifier = WindowsNotifier(logger, runner=runner)

    with caplog.at_level(logging.WARNING, logger=logger.name):
        notifier.notify("private title", "private body")

    assert "PowerShell exited with code 1" in caplog.text
    assert "private title" not in caplog.text
    assert "private body" not in caplog.text


@pytest.mark.parametrize(
    ("error_type", "detail", "expected"),
    [
        ("ContactNotFoundError", "No visible search result", "没有搜索到完全匹配的联系人备注"),
        ("LoginExpiredError", "Douyin login page is active", "登录未恢复"),
        ("SendRejectedError", "IM send_status=19; check_code=7", "send_status=19"),
        ("ProtocolPreparationError", "", "未提交消息"),
        ("SendUncertainError", "IM response format=json; response_code=403", "response_code=403"),
        ("SendUncertainError", "No new visible outgoing message", "可能已经发送"),
        ("SendUncertainError", "The message was confirmed, but its success status could not be persisted", "成功记录写入失败"),
        ("ConfirmedSendPersistenceError", "", "成功记录写入失败"),
        ("ProtocolSendNotDispatchedError", "", "未从浏览器发出"),
        ("PreviousUnknownError", "", "此前发送结果仍不确定"),
        ("SendingInterruptedError", "A previous run persisted sending", "人工确认"),
        ("ContactMismatchError", "Search produced multiple exact remark matches", "多个完全匹配结果"),
        ("MessageSelectionError", "messages.json changed after an attempt", "消息候选配置在此前尝试后发生变化"),
    ],
)
def test_failure_reason_is_concrete_and_user_readable(error_type: str, detail: str, expected: str) -> None:
    outcome = ContactOutcome("固定备注A", "failed_pre_send", error_type, detail)

    assert expected in user_facing_failure_reason(outcome)


def test_failure_notification_contains_specific_reason() -> None:
    notifications: list[tuple[str, str]] = []

    class FakeNotifier:
        def notify(self, title: str, body: str) -> None:
            notifications.append((title, body))

    _notify_outcome(
        FakeNotifier(),
        ContactOutcome("固定备注A", "failed_pre_send", "ContactNotFoundError", "No visible search result"),
    )

    assert notifications == [("Douyin Fire 发送前失败", "固定备注A：没有搜索到完全匹配的联系人备注。请查看 app.log 和截图。")]
