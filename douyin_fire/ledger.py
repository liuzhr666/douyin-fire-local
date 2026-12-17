from __future__ import annotations

import json
import os
import re
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any


TERMINAL_STATUSES = frozenset({"success", "sending", "unknown", "rejected"})
RETRYABLE_STATUS = "failed_pre_send"
RESEND_AUTHORIZED_STATUS = "resend_authorized"
KNOWN_STATUSES = TERMINAL_STATUSES | {RETRYABLE_STATUS, "dry_run", RESEND_AUTHORIZED_STATUS}
RECENT_SEND_DAYS = 7
LOCAL_MESSAGE_DAYS = 30


class LedgerError(RuntimeError):
    """Raised when a daily state transition would weaken delivery safety."""


def confirmed_message_hashes(entry: dict[str, Any], *, strict: bool = False) -> tuple[str, ...]:
    stored = entry.get("confirmed_message_sha256s")
    if strict and "confirmed_message_sha256s" in entry and not isinstance(stored, list):
        raise LedgerError("Invalid confirmed message fingerprint list")
    candidates = list(stored) if isinstance(stored, list) else []
    confirmed = entry.get("status") == "success" or (
        entry.get("status") == RESEND_AUTHORIZED_STATUS and entry.get("resend_authorized_from") == "success"
    )
    if confirmed and "message_sha256" in entry:
        # Old ledgers only store the most recently confirmed fingerprint.
        candidates.append(entry["message_sha256"])
    valid = [digest for digest in candidates if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)]
    if strict and len(valid) != len(candidates):
        raise LedgerError("Invalid confirmed message fingerprint")
    return tuple(dict.fromkeys(valid))


def _record_confirmed_hashes(entry: dict[str, Any]) -> dict[str, Any]:
    hashes = confirmed_message_hashes(entry)
    return {"confirmed_message_sha256s": list(hashes)} if hashes else {}


class DailyLedger:
    def __init__(self, logs_dir: Path, local_day: date) -> None:
        self.path = logs_dir / f"{local_day.isoformat()}.json"
        self.local_day = local_day
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"date": self.local_day.isoformat(), "friends": {}}
        try:
            with self.path.open("r", encoding="utf-8") as file:
                data = json.load(file)
        except json.JSONDecodeError as error:
            raise LedgerError(f"Daily ledger is invalid JSON: {self.path}") from error
        if not isinstance(data, dict) or data.get("date") != self.local_day.isoformat() or not isinstance(data.get("friends"), dict):
            raise LedgerError(f"Daily ledger structure is invalid: {self.path}")
        for identity_key, entry in data["friends"].items():
            if not isinstance(identity_key, str) or not identity_key or not isinstance(entry, dict):
                raise LedgerError(f"Daily ledger contact entry is invalid: {self.path}")
            status = entry.get("status")
            if not isinstance(status, str) or status not in KNOWN_STATUSES:
                raise LedgerError(f"Daily ledger contains an unknown contact status: {self.path}")
        return data

    @property
    def friends(self) -> dict[str, dict[str, Any]]:
        return self.data["friends"]

    def entry(self, identity_key: str) -> dict[str, Any]:
        value = self.friends.get(identity_key)
        return value if isinstance(value, dict) else {}

    def status(self, identity_key: str) -> str | None:
        status = self.entry(identity_key).get("status")
        return status if isinstance(status, str) else None

    def should_skip(self, identity_key: str) -> bool:
        return self.status(identity_key) in TERMINAL_STATUSES

    def authorize_resend(self, identity_key: str, *, reason: str) -> None:
        """Allow one explicit resend attempt while retaining the prior terminal result."""
        status = self.status(identity_key)
        if status not in TERMINAL_STATUSES:
            raise LedgerError(f"Cannot authorize resend for {identity_key}; status is {status}")
        existing = self.entry(identity_key)
        self.friends[identity_key] = {
            **existing,
            **_record_confirmed_hashes(existing),
            "status": RESEND_AUTHORIZED_STATUS,
            "resend_authorized_from": status,
            "resend_authorized_at": _timestamp(),
            "resend_reason": reason,
        }
        self.flush()

    def record_dry_run(
        self,
        identity_key: str,
        *,
        remark: str,
        message_index: int,
        message_sha256: str,
        screenshot: str,
    ) -> None:
        existing = self.entry(identity_key)
        if self.should_skip(identity_key):
            raise LedgerError(f"Cannot overwrite terminal status for {identity_key}")
        self.friends[identity_key] = {
            **existing,
            "remark": remark,
            "status": "dry_run",
            "message_index": message_index,
            "message_sha256": message_sha256,
            "attempts": int(existing.get("attempts", 0)) + 1,
            "last_updated": _timestamp(),
            "screenshot": screenshot,
        }
        self.flush()

    def record_pre_send_failure(
        self,
        identity_key: str,
        *,
        remark: str,
        message_index: int,
        message_sha256: str,
        error_type: str,
        screenshot: str | None,
        error_detail: str | None = None,
        preparation_attempts: int | None = None,
    ) -> None:
        existing = self.entry(identity_key)
        if self.should_skip(identity_key) and self.status(identity_key) != "sending":
            raise LedgerError(f"Cannot overwrite terminal status for {identity_key}")
        self.friends[identity_key] = {
            **existing,
            "remark": remark,
            "status": RETRYABLE_STATUS,
            "message_index": message_index,
            "message_sha256": message_sha256,
            "attempts": int(existing.get("attempts", 0)) + 1,
            "last_updated": _timestamp(),
            "error_type": error_type,
            **({"error_detail": error_detail} if error_detail else {}),
            **({"preparation_attempts": preparation_attempts} if preparation_attempts else {}),
            **({"screenshot": screenshot} if screenshot else {}),
        }
        self.flush()

    def record_message_selection_failure(
        self,
        identity_key: str,
        *,
        remark: str,
        error_type: str,
        screenshot: str | None,
    ) -> None:
        """Record a pre-send candidate error without retaining stale message metadata."""
        existing = self.entry(identity_key)
        if self.should_skip(identity_key):
            raise LedgerError(f"Cannot overwrite terminal status for {identity_key}")
        entry = {
            **existing,
            "remark": remark,
            "status": RETRYABLE_STATUS,
            "attempts": int(existing.get("attempts", 0)) + 1,
            "last_updated": _timestamp(),
            "error_type": error_type,
        }
        entry.pop("message_index", None)
        entry.pop("message_sha256", None)
        if screenshot:
            entry["screenshot"] = screenshot
        self.friends[identity_key] = entry
        self.flush()

    def mark_sending(
        self,
        identity_key: str,
        *,
        remark: str,
        message_index: int,
        message_sha256: str,
        send_intent: dict[str, str] | None = None,
        allow_repeat: bool = False,
    ) -> None:
        status = self.status(identity_key)
        if status in TERMINAL_STATUSES and not allow_repeat:
            raise LedgerError(f"Refusing send for {identity_key}; terminal status is {status}")
        existing = dict(self.entry(identity_key))
        intent = {}
        if send_intent is not None:
            try:
                client_id = str(uuid.UUID(send_intent["client_message_id"]))
                hashes = {key: send_intent[key] for key in ("account_sha256", "conversation_sha256")}
                if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                       for value in hashes.values()):
                    raise ValueError("Invalid intent hash")
                intent = {**hashes, "client_message_id": client_id}
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                raise LedgerError("Cannot persist invalid send intent") from error
        for key in ("client_message_id", "account_sha256", "conversation_sha256",
                    "server_message_id", "verification"):
            existing.pop(key, None)
        existing.pop("screenshot", None)
        self.friends[identity_key] = {
            **existing,
            "remark": remark,
            "status": "sending",
            "message_index": message_index,
            "message_sha256": message_sha256,
            "last_updated": _timestamp(),
            **_record_confirmed_hashes(existing),
            **intent,
        }
        self.flush()

    def restore_unknown_after_non_dispatch(self, identity_key: str, previous: dict[str, Any]) -> None:
        current = self.entry(identity_key)
        if (current.get("status") != "sending" or previous.get("status") != "unknown"
                or current.get("remark") != previous.get("remark")):
            raise LedgerError("Cannot restore an unrelated uncertain send")
        self.friends[identity_key] = dict(previous)
        try:
            self.flush()
        except Exception:
            self.friends[identity_key] = current
            raise

    def mark_reconciled_success(
        self, identity_key: str, *, client_message_id: str, server_message_id: str,
    ) -> None:
        previous = self.entry(identity_key)
        if (self.status(identity_key) not in {"unknown", "sending"}
                or previous.get("client_message_id") != client_message_id
                or not isinstance(server_message_id, str)
                or not re.fullmatch(r"[0-9]+", server_message_id)
                or int(server_message_id) <= 0):
            raise LedgerError("Cannot confirm send without the exact persisted message ID")
        self.friends[identity_key] = {
            **previous, "status": "success", "server_message_id": server_message_id,
            "verification": "server_history", "last_updated": _timestamp(),
        }
        self.friends[identity_key].update(_record_confirmed_hashes(self.friends[identity_key]))
        try:
            self.flush()
        except Exception:
            self.friends[identity_key] = previous
            raise

    def mark_success(self, identity_key: str) -> None:
        if self.status(identity_key) != "sending":
            raise LedgerError(f"Cannot mark {identity_key} successful without persisted sending status")
        previous = self.entry(identity_key)
        self.friends[identity_key] = {**previous, "status": "success", "last_updated": _timestamp()}
        self.friends[identity_key].update(_record_confirmed_hashes(self.friends[identity_key]))
        try:
            self.flush()
        except Exception:
            self.friends[identity_key] = previous
            raise

    def mark_unknown(
        self, identity_key: str, *, error_type: str,
        screenshot: str | None, error_detail: str | None = None,
    ) -> None:
        if self.status(identity_key) != "sending":
            raise LedgerError(f"Cannot mark {identity_key} unknown without persisted sending status")
        self.friends[identity_key] = {
            **self.entry(identity_key),
            "status": "unknown",
            "last_updated": _timestamp(),
            "error_type": error_type,
            **({"error_detail": error_detail} if error_detail else {}),
            **({"screenshot": screenshot} if screenshot else {}),
        }
        self.flush()

    def mark_rejected(self, identity_key: str, *, error_detail: str, screenshot: str | None) -> None:
        if self.status(identity_key) != "sending":
            raise LedgerError(f"Cannot mark {identity_key} rejected without persisted sending status")
        previous = self.entry(identity_key)
        self.friends[identity_key] = {
            **previous,
            "status": "rejected",
            "last_updated": _timestamp(),
            "error_type": "SendRejectedError",
            "error_detail": error_detail,
            **({"screenshot": screenshot} if screenshot else {}),
        }
        try:
            self.flush()
        except Exception:
            self.friends[identity_key] = previous
            raise

    def flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        payload = json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        with temporary.open("w", encoding="utf-8", newline="\n") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.path)


def _timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
