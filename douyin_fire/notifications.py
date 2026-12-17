from __future__ import annotations

import base64
import json
import logging
import subprocess
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Notification:
    title: str
    body: str


class WindowsNotifier:
    """Best-effort local toast notifications for the interactive Windows user."""

    def __init__(self, logger: logging.Logger, runner: Callable[..., object] = subprocess.run) -> None:
        self.logger = logger
        self._runner = runner

    def notify(self, title: str, body: str) -> None:
        notification = Notification(_short(title, 80), _short(body, 240))
        try:
            result = self._runner(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand", toast_command(notification)],
                check=False,
                capture_output=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            returncode = getattr(result, "returncode", 0)
            if returncode != 0:
                self.logger.warning("Windows notification could not be shown: PowerShell exited with code %s", returncode)
        except (OSError, subprocess.SubprocessError) as error:
            self.logger.warning("Windows notification could not be shown: %s", type(error).__name__)


def toast_command(notification: Notification) -> str:
    payload = base64.b64encode(json.dumps({"title": notification.title, "body": notification.body}, ensure_ascii=False).encode("utf-8")).decode("ascii")
    script = f"""
$payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}')) | ConvertFrom-Json
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null
$template = [Windows.UI.Notifications.ToastTemplateType]::ToastText02
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($template)
$text = $xml.GetElementsByTagName('text')
[void]$text.Item(0).AppendChild($xml.CreateTextNode([string]$payload.title))
[void]$text.Item(1).AppendChild($xml.CreateTextNode([string]$payload.body))
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell').Show($toast)
""".strip()
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


def _short(value: str, limit: int) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()[:limit]
