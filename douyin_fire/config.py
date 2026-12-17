from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when a local configuration file is not safe to run."""


MAX_SAFE_INTEGER = (1 << 53) - 1
MAX_RETRY_COUNT = 10
MAX_RETRY_INTERVAL_SECONDS = 3_600
MAX_WAIT_BETWEEN_FRIENDS_SECONDS = 3_600
MAX_SCHEDULE_GRACE_MINUTES = 1_440


@dataclass(frozen=True)
class Friend:
    """A fixed contact identified by a user-maintained Chat remark."""

    remark: str
    enabled: bool

    @property
    def identity_key(self) -> str:
        return self.remark

    @property
    def search_term(self) -> str:
        return self.remark


@dataclass(frozen=True)
class AppConfig:
    send_time: time
    dry_run: bool
    headless: bool
    wait_between_friends: float
    retry_count: int
    retry_interval: float
    schedule_grace_minutes: int
    friends: tuple[Friend, ...]
    always_send: bool = False
    ai_daily_messages: bool = False
    allow_uncertain_retry: bool = False


@dataclass(frozen=True)
class AppPaths:
    root: Path

    @property
    def config_file(self) -> Path:
        return self.root / "config.json"

    @property
    def messages_file(self) -> Path:
        return self.root / "messages.json"

    @property
    def profile_dir(self) -> Path:
        return self.root / "profile"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def screenshots_dir(self) -> Path:
        return self.root / "screenshots"

    @property
    def lock_file(self) -> Path:
        return self.root / ".run.lock"


def project_paths(root: Path | None = None) -> AppPaths:
    return AppPaths((root or Path(__file__).resolve().parents[1]).resolve())


def _load_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError as error:
        raise ConfigError(f"Required file is missing: {path}") from error
    except json.JSONDecodeError as error:
        raise ConfigError(f"Invalid JSON in {path}: {error.msg}") from error


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false")
    return value


def _require_number(value: Any, name: str, minimum: float = 0, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a finite number")
    if isinstance(value, int) and abs(value) > MAX_SAFE_INTEGER:
        raise ConfigError(f"{name} must be a finite number within the safe integer range")
    try:
        number = float(value)
    except (OverflowError, ValueError) as error:
        raise ConfigError(f"{name} must be a finite number") from error
    if not math.isfinite(number) or number < minimum or (maximum is not None and number > maximum):
        bound = f"between {minimum} and {maximum}" if maximum is not None else f"greater than or equal to {minimum}"
        raise ConfigError(f"{name} must be a finite number {bound}")
    return number


def _parse_time(value: Any) -> time:
    if not isinstance(value, str):
        raise ConfigError("send_time must use HH:MM 24-hour format")
    try:
        hour_text, minute_text = value.split(":", maxsplit=1)
        hour = int(hour_text)
        minute = int(minute_text)
    except (TypeError, ValueError) as error:
        raise ConfigError("send_time must use HH:MM 24-hour format") from error
    if not 0 <= hour <= 23 or not 0 <= minute <= 59 or len(value) != 5:
        raise ConfigError("send_time must use HH:MM 24-hour format")
    return time(hour=hour, minute=minute)


def load_config(paths: AppPaths) -> AppConfig:
    raw = _load_json(paths.config_file)
    if not isinstance(raw, dict):
        raise ConfigError("config.json must contain an object")

    headless = _require_bool(raw.get("headless"), "headless")

    raw_friends = raw.get("friends")
    if not isinstance(raw_friends, list) or not 1 <= len(raw_friends) <= 3:
        raise ConfigError("friends must contain between 1 and 3 configured contacts")

    friends: list[Friend] = []
    remarks: set[str] = set()
    for index, entry in enumerate(raw_friends, start=1):
        if not isinstance(entry, dict):
            raise ConfigError(f"friends[{index}] must be an object")
        remark = entry.get("remark")
        if not isinstance(remark, str) or not remark.strip():
            raise ConfigError(f"friends[{index}].remark must be a non-empty string")
        if remark != remark.strip():
            raise ConfigError(f"friends[{index}].remark must not start or end with whitespace")
        if remark in remarks:
            raise ConfigError("Friend remarks must be unique")
        remarks.add(remark)
        friends.append(Friend(remark=remark, enabled=_require_bool(entry.get("enabled"), f"friends[{index}].enabled")))

    retry_count = _require_number(raw.get("retry_count"), "retry_count", 0, MAX_RETRY_COUNT)
    if not retry_count.is_integer():
        raise ConfigError("retry_count must be a whole number")

    grace = _require_number(raw.get("schedule_grace_minutes", 0), "schedule_grace_minutes", 0, MAX_SCHEDULE_GRACE_MINUTES)
    if not grace.is_integer():
        raise ConfigError("schedule_grace_minutes must be a whole number")

    return AppConfig(
        send_time=_parse_time(raw.get("send_time")),
        dry_run=_require_bool(raw.get("dry_run"), "dry_run"),
        always_send=_require_bool(raw.get("always_send", False), "always_send"),
        headless=headless,
        wait_between_friends=_require_number(
            raw.get("wait_between_friends"),
            "wait_between_friends",
            0,
            MAX_WAIT_BETWEEN_FRIENDS_SECONDS,
        ),
        retry_count=int(retry_count),
        retry_interval=_require_number(
            raw.get("retry_interval"),
            "retry_interval",
            0,
            MAX_RETRY_INTERVAL_SECONDS,
        ),
        schedule_grace_minutes=int(grace),
        friends=tuple(friends),
        ai_daily_messages=_require_bool(raw.get("ai_daily_messages", False), "ai_daily_messages"),
        allow_uncertain_retry=_require_bool(
            raw.get("allow_uncertain_retry", False), "allow_uncertain_retry"
        ),
    )


def load_messages(paths: AppPaths) -> tuple[str, ...]:
    raw = _load_json(paths.messages_file)
    if not isinstance(raw, dict) or not isinstance(raw.get("messages"), list):
        raise ConfigError("messages.json must contain a messages array")

    messages: list[str] = []
    for index, message in enumerate(raw["messages"], start=1):
        if not isinstance(message, str) or not message.strip():
            raise ConfigError(f"messages[{index}] must be a non-empty string")
        if len(message) > 100:
            raise ConfigError(f"messages[{index}] exceeds the 100-character safety limit")
        messages.append(message)
    if not messages:
        raise ConfigError("messages must not be empty")
    return tuple(messages)
