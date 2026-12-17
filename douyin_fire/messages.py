from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass


class MessageSelectionError(ValueError):
    """Raised when saved non-sensitive message metadata no longer matches configuration."""


@dataclass(frozen=True)
class MessageSelection:
    index: int
    sha256: str
    text: str


def fingerprint(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def choose_message(messages: tuple[str, ...], *, randbelow: Callable[[int], int] | None = None) -> MessageSelection:
    if not messages:
        raise MessageSelectionError("No message candidates are configured")
    index = (randbelow or secrets.randbelow)(len(messages))
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(messages):
        raise MessageSelectionError("Message candidate selector returned an invalid index")
    text = messages[index]
    return MessageSelection(index=index, sha256=fingerprint(text), text=text)


def restore_message(
    messages: tuple[str, ...],
    entry: dict[str, object],
    fallback: MessageSelection | None = None,
) -> MessageSelection:
    saved_index = entry.get("message_index")
    saved_hash = entry.get("message_sha256")
    if saved_index is None and saved_hash is None:
        return fallback or choose_message(messages)
    if isinstance(saved_index, bool) or not isinstance(saved_index, int) or not isinstance(saved_hash, str):
        raise MessageSelectionError("Saved message metadata is malformed; refusing to choose a different message")
    matching_index = next(
        (index for index, message in enumerate(messages) if fingerprint(message) == saved_hash),
        None,
    )
    if matching_index is None:
        raise MessageSelectionError("messages.json changed after an attempt; refusing to choose a different message")
    message = messages[matching_index]
    return MessageSelection(index=matching_index, sha256=saved_hash, text=message)
