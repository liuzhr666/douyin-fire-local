"""Validate date-bound, per-contact text prepared by the Codex automation."""
from __future__ import annotations

import json
import os
import unicodedata
from collections.abc import Iterator
from datetime import date, timedelta
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path
from typing import Any

from .config import AppPaths, ConfigError, Friend, load_messages
from .ledger import RECENT_SEND_DAYS, DailyLedger, LedgerError, confirmed_message_hashes
from .messages import fingerprint


def _style_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    words = "".join(char for char in normalized if char.isalnum())
    symbols = "".join(char for char in normalized if unicodedata.category(char)[0] == "S")
    return words or symbols or "".join(char for char in normalized if unicodedata.category(char)[0] == "P")


def _similar(first: str, second: str) -> bool:
    return first == second or (
        min(len(first), len(second)) >= 4
        and SequenceMatcher(None, first, second, autojunk=False).ratio() >= 0.8
    )


def _recent_confirmed_messages(paths: AppPaths, local_day: date) -> Iterator[tuple[date, str, str | None]]:
    """Yield date, fingerprint and optional locally recoverable style for confirmed sends."""
    try:
        fixed_styles = {fingerprint(text): _style_key(text) for text in load_messages(paths)}
    except (ConfigError, OSError, UnicodeError):
        # AI mode does not require a fixed-text pool. Historical fingerprints still work.
        fixed_styles = {}

    for days_ago in range(RECENT_SEND_DAYS + 1):
        day = local_day - timedelta(days=days_ago)
        try:
            ledger = DailyLedger(paths.logs_dir, day)
        except (LedgerError, OSError, UnicodeError) as error:
            raise ConfigError(f"Cannot validate recent sends: unreadable ledger for {day}") from error
        if not ledger.friends:
            continue

        try:
            prepared = json.loads(daily_messages_path(paths, day).read_text(encoding="utf-8"))
            texts = (prepared.get("messages") if isinstance(prepared, dict)
                     and prepared.get("date") == day.isoformat() else None)
        except (OSError, ValueError, UnicodeError):
            texts = None

        for identity, entry in ledger.friends.items():
            prepared_text = texts.get(identity) if isinstance(texts, dict) else None
            try:
                digests = confirmed_message_hashes(entry, strict=True)
            except LedgerError as error:
                raise ConfigError(f"Cannot validate recent sends: invalid confirmed fingerprint for {day}") from error
            for digest in digests:
                if isinstance(prepared_text, str) and fingerprint(prepared_text) == digest:
                    yield day, digest, _style_key(prepared_text)
                else:
                    yield day, digest, fixed_styles.get(digest)


def _validate_style(paths: AppPaths, local_day: date, messages: dict[str, tuple[str, ...]]) -> None:
    candidates = [(fingerprint(text), _style_key(text)) for (text,) in messages.values()]
    if any(_similar(first, second) for (_, first), (_, second) in combinations(candidates, 2)):
        raise ConfigError("Today's AI messages are too similar; use distinct wording")
    for day, sent_digest, sent_style in _recent_confirmed_messages(paths, local_day):
        if any(digest == sent_digest or (sent_style is not None and _similar(style, sent_style))
               for digest, style in candidates):
            raise ConfigError(f"An AI message repeats recent confirmed wording ({day}); generate different text")


def daily_messages_path(paths: AppPaths, local_day: date) -> Path:
    return paths.root / "daily_messages" / f"{local_day.isoformat()}.json"


def validate_daily_messages(data: Any, local_day: date, friends: tuple[Friend, ...]) -> dict[str, tuple[str, ...]]:
    if not isinstance(data, dict) or data.get("date") != local_day.isoformat():
        raise ConfigError("AI messages must use today's exact local date")
    messages = data.get("messages")
    expected = {friend.identity_key for friend in friends if friend.enabled}
    if not isinstance(messages, dict) or set(messages) != expected or not expected:
        raise ConfigError("AI messages must contain exactly the enabled contacts")
    result = {}
    for identity, text in messages.items():
        if (not isinstance(text, str) or not text.strip() or text != text.strip()
                or len(text) > 60 or "\n" in text or "\r" in text):
            raise ConfigError("Each AI message must be one non-empty line of at most 60 characters")
        result[identity] = (text,)
    if len(set(messages.values())) != len(messages):
        raise ConfigError("Each contact must have a different AI message")
    return result


def load_daily_messages(paths: AppPaths, local_day: date, friends: tuple[Friend, ...]) -> dict[str, tuple[str, ...]]:
    path = daily_messages_path(paths, local_day)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as error:
        raise ConfigError("Today's AI messages are missing or unreadable; no fixed-text fallback") from error
    return validate_daily_messages(data, local_day, friends)


def write_daily_messages(
    paths: AppPaths, local_day: date, friends: tuple[Friend, ...], data: Any,
) -> bool:
    """Called under the project run lock. Never replace a day's prepared text."""
    messages = validate_daily_messages(data, local_day, friends)
    path = daily_messages_path(paths, local_day)
    if path.exists():
        load_daily_messages(paths, local_day, friends)
        return False
    _validate_style(paths, local_day, messages)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    return True
