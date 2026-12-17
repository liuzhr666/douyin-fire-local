from __future__ import annotations

import logging
import time
from collections import Counter
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Protocol

from .artifacts import artifact_path, safe_contact_id
from .config import AppConfig, Friend
from .douyin_chat import (
    ContactMismatchError, DouyinChatError, SendNotDispatchedError, SendRejectedError, SendUncertainError,
)
from .ledger import LOCAL_MESSAGE_DAYS, RESEND_AUTHORIZED_STATUS, DailyLedger, LedgerError, confirmed_message_hashes
from .messages import MessageSelection, MessageSelectionError, choose_message, fingerprint, restore_message
from .retry import retry_pre_send
from .scheduler import ScheduleMissedError


@dataclass(frozen=True)
class ContactOutcome:
    remark: str
    status: str
    error_type: str | None = None
    error_detail: str | None = None


@dataclass(frozen=True)
class RunSummary:
    outcomes: tuple[ContactOutcome, ...]

    def count(self, status: str) -> int:
        return sum(outcome.status == status for outcome in self.outcomes)

    @property
    def has_attention_required(self) -> bool:
        return any(outcome.status in {"failed_pre_send", "rejected", "unknown"} for outcome in self.outcomes)

    def compact_text(self) -> str:
        counts = Counter(outcome.status for outcome in self.outcomes)
        counts["failed_pre_send"] += counts["rejected"]
        return " ".join(
            f"{label}:{counts.get(status, 0)}"
            for label, status in (("confirmed", "success"), ("dry-run", "dry_run"), ("failed", "failed_pre_send"), ("unknown", "unknown"), ("skipped", "skipped"))
        )


class ChatClient(Protocol):
    active_identity: str | None

    def prepare_contact(self, friend: Friend) -> None: ...

    def assert_pre_send_conditions(self, friend: Friend) -> None: ...

    def send_and_verify(self, friend: Friend, message: str, *, before_enter: Callable[[], None] | None = None) -> None: ...

    def screenshot(self, path: Path) -> str: ...


ClientFactory = Callable[[], AbstractContextManager[ChatClient]]
OutcomeCallback = Callable[[ContactOutcome], None]
CONFIRMED_SEND_PERSISTENCE_DETAIL = "The message was confirmed, but its success status could not be persisted"


class ConfirmedSendPersistenceError(SendUncertainError):
    """Delivery is confirmed, but the success record could not be saved."""


class FireOrchestrator:
    def __init__(
        self,
        *,
        config: AppConfig,
        messages: tuple[str, ...],
        ledger: DailyLedger,
        screenshots_dir: Path,
        logger: logging.Logger,
        client_factory: ClientFactory,
        local_day: date,
        live_send_requested: bool,
        messages_by_friend: dict[str, tuple[str, ...]] | None = None,
        scheduled: bool = False,
        send_deadline: datetime | None = None,
        on_outcome: OutcomeCallback | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.messages = messages
        self.messages_by_friend = messages_by_friend
        self.ledger = ledger
        self.screenshots_dir = screenshots_dir
        self.logger = logger
        self.client_factory = client_factory
        self.local_day = local_day
        self.live_send_requested = live_send_requested
        self.scheduled = scheduled
        self.send_deadline = send_deadline
        self.on_outcome = on_outcome or (lambda outcome: None)
        self.sleep = sleep

    @property
    def dry_run(self) -> bool:
        return self.config.dry_run or not self.live_send_requested

    @property
    def always_send(self) -> bool:
        return self.config.always_send and not self.scheduled

    def run(self) -> RunSummary:
        enabled = [friend for friend in self.config.friends if friend.enabled]
        outcomes: list[ContactOutcome] = []
        if not enabled:
            self.logger.warning("No configured friends are enabled; nothing to do.")
            return RunSummary(())
        if self.dry_run:
            self.logger.info("DRY RUN is active. The helper will not type or send messages.")

        planned = [(friend, self._terminal_outcome(friend)) for friend in enabled]
        needs_browser = any(outcome is None for _, outcome in planned)
        if needs_browser:
            self._verify_send_deadline()
        with (self.client_factory() if needs_browser else nullcontext()) as client:
            for index, (friend, outcome) in enumerate(planned):
                if outcome is None:
                    assert client is not None
                    self._verify_send_deadline()
                    outcome = self._process_friend(client, friend)
                outcomes.append(outcome)
                self.on_outcome(outcome)
                if index < len(planned) - 1 and planned[index + 1][1] is None:
                    self._verify_send_deadline(self.config.wait_between_friends)
                    self.sleep(self.config.wait_between_friends)
        return RunSummary(tuple(outcomes))

    def _terminal_outcome(self, friend: Friend) -> ContactOutcome | None:
        if self.always_send and not self.dry_run and self.ledger.status(friend.identity_key) == "success":
            return None
        status = self.ledger.status(friend.identity_key)
        if self.scheduled and self.dry_run and status == "dry_run":
            return ContactOutcome(friend.remark, "skipped", error_type=status)
        if (not self.dry_run and status in {"sending", "unknown"}
                and self.ledger.entry(friend.identity_key).get("client_message_id")):
            return None  # Only a read-only reconciliation may process this contact.
        if status == "sending":
            detail = "A previous run persisted sending; delivery may have occurred and needs manual confirmation."
            self.logger.warning(
                "Previous send for %s was interrupted; manual confirmation is required.",
                safe_contact_id(friend.identity_key),
            )
            return ContactOutcome(friend.remark, "unknown", "SendingInterruptedError", detail)
        if status == "unknown":
            self.logger.warning("Previous send for %s remains unconfirmed.", safe_contact_id(friend.identity_key))
            return ContactOutcome(friend.remark, "unknown", "PreviousUnknownError",
                                  self.ledger.entry(friend.identity_key).get("error_detail"))
        if status == "rejected":
            entry = self.ledger.entry(friend.identity_key)
            return ContactOutcome(friend.remark, "rejected", "SendRejectedError", entry.get("error_detail"))
        if self.ledger.should_skip(friend.identity_key):
            self.logger.info("Skipping %s because today's status is %s.", safe_contact_id(friend.identity_key), status)
            return ContactOutcome(friend.remark, "skipped", error_type=status)
        return None

    def _process_friend(self, client: ChatClient, friend: Friend) -> ContactOutcome:
        previous_status = self.ledger.status(friend.identity_key)
        unresolved: ContactOutcome | None = None
        allow_uncertain_retry = self.config.allow_uncertain_retry
        if previous_status in {"sending", "unknown"}:
            entry = self.ledger.entry(friend.identity_key)
            reconciled, confirmed_absent = self._reconcile(
                client, friend, ContactOutcome(friend.remark, "unknown",
                                              "PreviousUnknownError", entry.get("error_detail")),
            )
            if (not confirmed_absent or not allow_uncertain_retry or previous_status != "unknown"
                    or entry.get("error_type") == ConfirmedSendPersistenceError.__name__
                    or entry.get("error_detail") == CONFIRMED_SEND_PERSISTENCE_DETAIL):
                return reconciled
            unresolved = reconciled
            self.logger.warning(
                "No exact receipt for %s; configured uncertain-send retry will try again.",
                safe_contact_id(friend.identity_key),
            )
        terminal = self._terminal_outcome(friend)
        if terminal is not None:
            return terminal
        try:
            selection = self._selection_for(friend)
        except MessageSelectionError as error:
            if unresolved is not None:
                return unresolved
            screenshot = self._capture(client, friend, "message_selection_failure")
            self.ledger.record_message_selection_failure(
                friend.identity_key,
                remark=friend.remark,
                error_type=type(error).__name__,
                screenshot=screenshot,
            )
            self.logger.error(
                "Could not select a configured message for %s: %s",
                safe_contact_id(friend.identity_key),
                type(error).__name__,
            )
            return ContactOutcome(friend.remark, "failed_pre_send", type(error).__name__, str(error))

        preparation_attempt = 0
        reconciled_success: ContactOutcome | None = None
        confirmed_absent = False

        def prepare_and_act() -> None:
            nonlocal preparation_attempt, unresolved, reconciled_success, confirmed_absent
            self._verify_send_deadline()
            preparation_attempt += 1
            try:
                reset = getattr(client, "reset_preparation", None)
                if preparation_attempt > 1 and callable(reset):
                    reset()
                self._prepare_and_act(
                    client,
                    friend,
                    selection,
                    allow_repeat=unresolved is not None,
                )
            except SendUncertainError as error:
                outcome, confirmed_absent = self._record_uncertain(client, friend, error)
                if outcome.status == "success":
                    reconciled_success = outcome
                    return
                unresolved = outcome
                raise
            except DouyinChatError as error:
                self.logger.warning(
                    "Pre-send check for %s failed on attempt %s/%s: %s: %s",
                    safe_contact_id(friend.identity_key),
                    preparation_attempt, self.config.retry_count + 1,
                    type(error).__name__, str(error)[:600],
                )
                raise

        def is_retryable(error: Exception) -> bool:
            if not (
                isinstance(error, DouyinChatError) and not isinstance(error, ContactMismatchError)
                or (allow_uncertain_retry and confirmed_absent and isinstance(error, SendUncertainError)
                    and not isinstance(error, ConfirmedSendPersistenceError))
            ):
                return False
            if not self._has_time_for(self.config.retry_interval):
                self.logger.warning("Not retrying %s: retry delay would exceed today's send window.",
                                    safe_contact_id(friend.identity_key))
                return False
            return True

        try:
            retry_pre_send(
                prepare_and_act,
                retry_count=self.config.retry_count,
                interval_seconds=self.config.retry_interval,
                sleep=self.sleep,
                is_retryable=is_retryable,
            )
        except SendRejectedError as error:
            screenshot = self._capture(client, friend, "send_rejected")
            try:
                self.ledger.mark_rejected(friend.identity_key, error_detail=str(error), screenshot=screenshot)
            except Exception:
                self.logger.exception("Could not persist server rejection for %s.", safe_contact_id(friend.identity_key))
                return ContactOutcome(friend.remark, "unknown", "SendUncertainError", "Server rejection could not be persisted")
            self.logger.error("Server rejected send for %s: %s", safe_contact_id(friend.identity_key), error)
            return ContactOutcome(friend.remark, "rejected", type(error).__name__, str(error))
        except SendUncertainError:
            assert unresolved is not None
            self.logger.error("Send outcome for %s remains unknown.", safe_contact_id(friend.identity_key))
            return unresolved
        except (DouyinChatError, LedgerError) as error:
            if unresolved is not None:
                return unresolved
            screenshot = self._capture(client, friend, "pre_send_failure")
            self.ledger.record_pre_send_failure(
                friend.identity_key,
                remark=friend.remark,
                message_index=selection.index,
                message_sha256=selection.sha256,
                error_type=type(error).__name__,
                screenshot=screenshot,
                error_detail=str(error),
                preparation_attempts=preparation_attempt,
            )
            self.logger.error("Could not safely process %s before sending: %s", safe_contact_id(friend.identity_key), type(error).__name__)
            return ContactOutcome(friend.remark, "failed_pre_send", type(error).__name__, str(error))
        except ScheduleMissedError:
            if unresolved is not None:
                return unresolved
            raise
        except Exception:
            if unresolved is not None:
                self.logger.exception("Retry failed for %s; delivery remains uncertain.", safe_contact_id(friend.identity_key))
                return unresolved
            screenshot = self._capture(client, friend, "unexpected_failure")
            self.ledger.record_pre_send_failure(
                friend.identity_key,
                remark=friend.remark,
                message_index=selection.index,
                message_sha256=selection.sha256,
                error_type="UnexpectedError",
                screenshot=screenshot,
            )
            self.logger.exception("Unexpected pre-send failure for %s", safe_contact_id(friend.identity_key))
            return ContactOutcome(friend.remark, "failed_pre_send", "UnexpectedError")

        if reconciled_success is not None:
            return reconciled_success
        if self.dry_run:
            return ContactOutcome(friend.remark, "dry_run")
        return ContactOutcome(friend.remark, "success")

    def _record_uncertain(
        self, client: ChatClient, friend: Friend, error: SendUncertainError,
    ) -> tuple[ContactOutcome, bool]:
        unresolved = ContactOutcome(friend.remark, "unknown", type(error).__name__, str(error))
        screenshot = self._capture(client, friend, "send_uncertain")
        try:
            self.ledger.mark_unknown(friend.identity_key, error_type=type(error).__name__,
                                     error_detail=str(error), screenshot=screenshot)
        except Exception:
            self.logger.exception(
                "Could not persist the uncertain outcome for %s; delivery still requires manual confirmation.",
                safe_contact_id(friend.identity_key),
            )
            # An exact receipt may still repair the ledger, but inability to
            # persist uncertainty must never allow a new submission.
            repaired, _ = self._reconcile(client, friend, unresolved)
            return repaired, False
        self.logger.warning("Send outcome for %s is unknown; checking for an exact receipt.",
                            safe_contact_id(friend.identity_key))
        return self._reconcile(client, friend, unresolved)

    def _reconcile(
        self, client: ChatClient, friend: Friend, unresolved: ContactOutcome,
    ) -> tuple[ContactOutcome, bool]:
        """Return the outcome and whether an authenticated lookup completed without a match."""
        entry = self.ledger.entry(friend.identity_key)
        lookup = getattr(client, "reconcile_send", None)
        if not entry.get("client_message_id") or not callable(lookup) or not self._has_time_for():
            return unresolved, False
        try:
            receipt = lookup(friend, dict(entry))
            if receipt is None:
                self.logger.warning(
                    "Authenticated history has no exact receipt for %s.",
                    safe_contact_id(friend.identity_key),
                )
                return unresolved, True
            self.ledger.mark_reconciled_success(
                friend.identity_key, client_message_id=receipt.client_message_id,
                server_message_id=receipt.server_message_id,
            )
        except Exception as error:
            self.logger.warning(
                "Read-only reconciliation for %s failed: %s; no resend is permitted.",
                safe_contact_id(friend.identity_key), type(error).__name__,
            )
            return unresolved, False
        self.logger.info("Confirmed %s in authenticated server history.", safe_contact_id(friend.identity_key))
        return ContactOutcome(friend.remark, "success"), False

    def _prepare_and_act(
        self,
        client: ChatClient,
        friend: Friend,
        selection: MessageSelection,
        *,
        allow_repeat: bool = False,
    ) -> None:
        client.prepare_contact(friend)
        client.assert_pre_send_conditions(friend)

        if self.dry_run:
            self._verify_send_deadline()
            screenshot = self._capture(client, friend, "dry_run")
            self._verify_send_deadline()
            self.ledger.record_dry_run(
                friend.identity_key,
                remark=friend.remark,
                message_index=selection.index,
                message_sha256=selection.sha256,
                screenshot=screenshot or "",
            )
            self.logger.info("DRY RUN - message not sent for %s.", safe_contact_id(friend.identity_key))
            return

        if client.active_identity != friend.identity_key:
            raise DouyinChatError("Final active-remark assertion failed")
        client.assert_pre_send_conditions(friend)
        if self.config.dry_run or not self.live_send_requested:
            raise DouyinChatError("Final dry-run assertion failed")
        if (
            self.ledger.should_skip(friend.identity_key)
            and not self.always_send
            and not allow_repeat
        ):
            raise LedgerError("Final daily status assertion failed")

        previous = dict(self.ledger.entry(friend.identity_key))
        intent_recorded = False

        def mark_sending() -> None:
            nonlocal intent_recorded
            self._verify_send_deadline()
            self.ledger.mark_sending(
                friend.identity_key,
                remark=friend.remark,
                message_index=selection.index,
                message_sha256=selection.sha256,
                send_intent=getattr(client, "send_intent", None),
                allow_repeat=(
                    allow_repeat
                    or (
                        self.always_send
                        and self.ledger.status(friend.identity_key) == "success"
                    )
                ),
            )
            intent_recorded = True

        try:
            client.send_and_verify(friend, selection.text, before_enter=mark_sending)
        except (SendRejectedError, SendUncertainError, ScheduleMissedError):
            raise
        except DouyinChatError as error:
            if intent_recorded:
                if not isinstance(error, SendNotDispatchedError):
                    raise SendUncertainError("Send intent was recorded but submission could not be ruled out") from error
                if previous.get("status") == "unknown":
                    self.ledger.restore_unknown_after_non_dispatch(friend.identity_key, previous)
                else:
                    self.ledger.record_pre_send_failure(
                        friend.identity_key,
                        remark=friend.remark,
                        message_index=selection.index,
                        message_sha256=selection.sha256,
                        error_type=type(error).__name__,
                        screenshot=None,
                    )
            raise
        except Exception as error:
            raise SendUncertainError("Send was attempted but the sender did not confirm it") from error
        try:
            self.ledger.mark_success(friend.identity_key)
        except Exception as error:
            raise ConfirmedSendPersistenceError(CONFIRMED_SEND_PERSISTENCE_DETAIL) from error
        self.logger.info("Verified one message send for %s.", safe_contact_id(friend.identity_key))

    def _selection_for(self, friend: Friend) -> MessageSelection:
        messages = self.messages if self.messages_by_friend is None else self.messages_by_friend.get(friend.identity_key, ())
        entry = self.ledger.entry(friend.identity_key)
        fresh = (self.always_send and not self.dry_run) or entry.get("status") == RESEND_AUTHORIZED_STATUS
        if not fresh and ("message_index" in entry or "message_sha256" in entry):
            return restore_message(messages, entry)
        if self.messages_by_friend is not None or len(messages) < 2:
            return choose_message(messages)

        # Scan newest first so a small pool falls back to the least recently used text.
        candidates = set(map(fingerprint, messages))
        for age in range(LOCAL_MESSAGE_DAYS + 1):
            day = self.local_day - timedelta(days=age)
            try:
                ledger = DailyLedger(self.ledger.path.parent, day) if age else self.ledger
                used = confirmed_message_hashes(ledger.entry(friend.identity_key), strict=True)
            except (LedgerError, OSError, UnicodeError):
                self.logger.warning("Skipping unreadable message history for %s.", day)
                continue
            remaining = candidates.difference(used)
            if not remaining:
                break
            candidates = remaining
        indices = [i for i, text in enumerate(messages) if fingerprint(text) in candidates]
        selected = choose_message(tuple(messages[i] for i in indices))
        return MessageSelection(indices[selected.index], selected.sha256, selected.text)

    def _has_time_for(self, delay: float = 0) -> bool:
        if self.send_deadline is None:
            return True
        now = datetime.now().astimezone()
        return now.date() == self.send_deadline.date() and (self.send_deadline - now).total_seconds() > delay

    def _verify_send_deadline(self, delay: float = 0) -> None:
        if not self._has_time_for(delay):
            raise ScheduleMissedError("Today's send window has insufficient time for the next operation.")

    def _capture(self, client: ChatClient, friend: Friend, kind: str) -> str | None:
        try:
            path = artifact_path(self.screenshots_dir, self.local_day, friend.identity_key, kind)
            return client.screenshot(path)
        except Exception:
            self.logger.exception("Could not save %s screenshot for %s", kind, safe_contact_id(friend.identity_key))
            return None


def default_client_factory(profile_dir: Path, *, headless: bool = False) -> ClientFactory:
    from .protocol_chat import DouyinProtocolClient

    return lambda: DouyinProtocolClient(profile_dir, headless=headless)
