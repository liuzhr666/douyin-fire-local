import hashlib
from datetime import date
from dataclasses import replace
from types import SimpleNamespace

import pytest

from douyin_fire.config import Friend
from douyin_fire.douyin_chat import ContactMismatchError, DouyinChatError, SendUncertainError
from douyin_fire.im_protocol import SendReceipt, encode_fields
from douyin_fire.ledger import DailyLedger, LedgerError
from douyin_fire.messages import fingerprint
from douyin_fire.protocol_chat import DouyinProtocolClient
from test_orchestrator import FakeClient, _orchestrator
from test_protocol_chat import ProtocolPage, client as protocol_client


INTENT = {
    "client_message_id": "76a01da8-8c7f-4683-826a-83259b2a0520",
    "conversation_sha256": hashlib.sha256(b"verified-conversation").hexdigest(),
    "account_sha256": hashlib.sha256(b"1").hexdigest(),
}


def test_retry_discards_failed_page_and_read_request_but_pins_account():
    sender = DouyinProtocolClient.from_page(ProtocolPage())
    sender._guards_ready = sender._login_ready = sender._chat_loaded = True
    sender._own_uid = "1"
    sender._read_request = object()
    sender._initial_responses = [object()]
    sender._conversations = {"old": {}}
    sender.reset_preparation()
    assert sender._read_request is None and not sender._initial_responses
    assert not sender._conversations and not sender._chat_loaded and not sender._login_ready
    assert sender._own_uid == "1" and sender._guards_ready


def test_retry_uses_reset_before_preparing_again(tmp_path):
    class Client(FakeClient):
        reset = False

        def reset_preparation(self):
            self.reset = True

        def prepare_contact(self, friend):
            super().prepare_contact(friend)
            if not self.reset:
                raise DouyinChatError("stale page")

    client = Client()
    runner = _orchestrator(tmp_path, client, retry_count=1)
    assert runner.run().outcomes[0].status == "success"
    assert client.send_calls == 1


def test_identity_mismatch_never_becomes_retryable(tmp_path):
    class Client(FakeClient):
        def prepare_contact(self, friend):
            super().prepare_contact(friend)
            raise ContactMismatchError("account changed")

    client = Client()
    runner = _orchestrator(tmp_path, client, retry_count=3)
    runner.run()
    assert client.prepares == 1 and client.send_calls == 0


def test_intent_is_durable_before_submit_and_unknown_can_only_be_confirmed(tmp_path):
    ledger = DailyLedger(tmp_path, date(2026, 10, 27))
    ledger.mark_sending("friend", remark="friend", message_index=0,
                        message_sha256="abc", send_intent=INTENT)
    loaded = DailyLedger(tmp_path, date(2026, 10, 27))
    assert loaded.entry("friend")["client_message_id"] == INTENT["client_message_id"]
    loaded.mark_unknown("friend", error_type="SendUncertainError", screenshot=None)
    with pytest.raises(LedgerError):
        loaded.mark_reconciled_success("friend", client_message_id="wrong", server_message_id="123")
    assert loaded.status("friend") == "unknown"
    loaded.mark_reconciled_success(
        "friend", client_message_id=INTENT["client_message_id"], server_message_id="123")
    assert loaded.status("friend") == "success"
    assert loaded.entry("friend")["verification"] == "server_history"


@pytest.mark.parametrize("found", [True, False])
def test_missing_ack_is_reconciled_without_a_second_send(tmp_path, found):
    class Client(FakeClient):
        send_intent = INTENT
        lookups = 0

        def reconcile_send(self, friend, entry):
            self.lookups += 1
            assert entry["client_message_id"] == INTENT["client_message_id"]
            return SendReceipt("123", INTENT["client_message_id"]) if found else None

    client = Client(send_error=SendUncertainError("HTTP 200 JSON"))
    runner = _orchestrator(tmp_path, client, retry_count=3)
    summary = runner.run()
    runner.run()
    assert summary.outcomes[0].status == ("success" if found else "unknown")
    assert client.send_calls == 1 and client.lookups >= 1


def initial_with_message(*, sender=1, client_id=INTENT["client_message_id"],
                         content=b'{"text":"hello"}', server_id=123):
    message = {
        1: [(2, b"verified-conversation")], 3: [(0, server_id)], 6: [(0, 7)],
        7: [(0, sender)], 8: [(2, content)],
        9: [(2, encode_fields({
            1: [(2, b"s:client_message_id")], 2: [(2, client_id.encode())],
        }))],
    }
    group = encode_fields({
        1: [(2, encode_fields({1: [(2, b"verified-conversation")]}))],
        2: [(2, encode_fields(message))],
    })
    return encode_fields({1: [(2, group)]})


@pytest.mark.parametrize("mutation", ["none", "sender", "client_id", "content", "server_id"])
def test_history_acceptance_requires_exact_sender_id_content_and_server_id(mutation):
    from douyin_fire.delivery_history import find_send_receipt
    kwargs = {
        "sender": 2, "client_id": "another-client",
        "content": b'{"text":"different"}', "server_id": 0,
    }
    raw = initial_with_message(**({mutation: kwargs[mutation]} if mutation != "none" else {}))
    receipt = find_send_receipt(
        raw, conversation_id="verified-conversation", own_uid="1",
        client_id=INTENT["client_message_id"],
        message_sha256=hashlib.sha256(b"hello").hexdigest(),
    )
    assert (receipt is not None) == (mutation == "none")


def test_browser_failure_before_guard_dispatch_is_safe_pre_send_failure(monkeypatch):
    from douyin_fire.protocol_chat import ProtocolPreparationError
    page = ProtocolPage()
    sender = protocol_client(page, monkeypatch)

    def fail_before_dispatch(*args):
        raise TimeoutError("browser fetch unavailable")

    page.evaluate = fail_before_dispatch
    intents = []
    with pytest.raises(ProtocolPreparationError, match="POST was not dispatched"):
        sender.send_and_verify(
            Friend("friend", True), "hello",
            before_enter=lambda: intents.append(dict(sender.send_intent)),
        )
    assert len(intents) == 1 and intents[0]["client_message_id"]
    assert sender.send_requests_allowed == 0 and sender._pending_send is None


def test_read_only_lookup_failure_never_releases_unknown_send(tmp_path):
    class Client(FakeClient):
        send_intent = INTENT

        def reconcile_send(self, *args):
            raise DouyinChatError("network still unavailable")

    client = Client(send_error=SendUncertainError("lost acknowledgement"))
    runner = _orchestrator(tmp_path, client, retry_count=3)
    runner.config = replace(runner.config, allow_uncertain_retry=True)
    assert runner.run().outcomes[0].status == "unknown"
    assert runner.run().outcomes[0].status == "unknown"
    assert client.send_calls == 1


def test_authenticated_history_receipt_prevents_retry_even_with_opt_in(tmp_path):
    class Client(FakeClient):
        send_intent = INTENT

        def reconcile_send(self, friend, entry):
            return SendReceipt("123", INTENT["client_message_id"])

    client = Client(send_error=SendUncertainError("lost acknowledgement"))
    runner = _orchestrator(tmp_path, client, retry_count=3)
    runner.config = replace(runner.config, allow_uncertain_retry=True)
    assert runner.run().outcomes[0].status == "success"
    assert client.send_calls == 1


def test_confirmed_send_is_not_retried_when_persistence_fails_even_with_opt_in(tmp_path, monkeypatch):
    class Client(FakeClient):
        send_intent = INTENT

        def reconcile_send(self, friend, entry):
            return None

    def fail_write(*args, **kwargs):
        raise OSError("simulated ledger write failure")

    client = Client()
    runner = _orchestrator(tmp_path, client, retry_count=3)
    runner.config = replace(runner.config, allow_uncertain_retry=True)
    monkeypatch.setattr(runner.ledger, "mark_success", fail_write)
    assert runner.run().outcomes[0].status == "unknown"
    assert runner.run().outcomes[0].status == "unknown"
    assert client.send_calls == 1


def test_previous_unknown_can_retry_only_after_successful_lookup_without_receipt(tmp_path):
    class Client(FakeClient):
        send_intent = INTENT
        lookups = 0

        def reconcile_send(self, friend, entry):
            self.lookups += 1
            return None

    client = Client(send_error=SendUncertainError("lost acknowledgement"))
    runner = _orchestrator(tmp_path, client)
    assert runner.run().outcomes[0].status == "unknown"
    runner.config = replace(runner.config, allow_uncertain_retry=True)
    client.send_error = None
    assert runner.run().outcomes[0].status == "success"
    assert client.lookups == 2 and client.send_calls == 2


def test_previous_unknown_is_restored_when_new_attempt_never_leaves_browser(tmp_path):
    from douyin_fire.douyin_chat import SendNotDispatchedError

    class Client(FakeClient):
        send_intent = {**INTENT, "client_message_id": "9dbfb3fb-febc-4d62-b0e7-6beddf139989"}
        lookup_fails = False

        def reconcile_send(self, friend, entry):
            assert entry["client_message_id"] == INTENT["client_message_id"]
            if self.lookup_fails:
                raise DouyinChatError("history unavailable")
            return None

    client = Client(send_error=SendNotDispatchedError("guard confirmed no dispatch"))
    runner = _orchestrator(tmp_path, client)
    runner.config = replace(runner.config, allow_uncertain_retry=True)
    identity = "固定备注A"
    runner.ledger.mark_sending(identity, remark=identity, message_index=0,
                               message_sha256=fingerprint("🔥"), send_intent=INTENT)
    runner.ledger.mark_unknown(identity, error_type="SendUncertainError", screenshot=None)
    previous = dict(runner.ledger.entry(identity))
    assert runner.run().outcomes[0].status == "unknown"

    runner.ledger = DailyLedger(tmp_path / "logs", runner.local_day)
    assert runner.ledger.entry(identity) == previous
    client.lookup_fails = True
    assert runner.run().outcomes[0].status == "unknown"
    assert client.send_calls == 1


def test_legacy_confirmed_send_write_failure_is_not_retried(tmp_path):
    class Client(FakeClient):
        def reconcile_send(self, friend, entry):
            return None

    client = Client()
    runner = _orchestrator(tmp_path, client)
    runner.config = replace(runner.config, allow_uncertain_retry=True)
    identity = "固定备注A"
    runner.ledger.mark_sending(identity, remark=identity, message_index=0,
                               message_sha256=fingerprint("🔥"), send_intent=INTENT)
    runner.ledger.mark_unknown(
        identity, error_type="SendUncertainError", screenshot=None,
        error_detail="The message was confirmed, but its success status could not be persisted",
    )

    assert runner.run().outcomes[0].status == "unknown"
    assert client.send_calls == 0


def test_crash_after_persisted_intent_is_reconciled_without_submitting(tmp_path):
    class Client(FakeClient):
        def reconcile_send(self, friend, entry):
            return SendReceipt("123", INTENT["client_message_id"])

    client = Client()
    runner = _orchestrator(tmp_path, client)
    runner.ledger.mark_sending("固定备注A", remark="固定备注A", message_index=0,
                               message_sha256="abc", send_intent=INTENT)
    assert runner.run().outcomes[0].status == "success"
    assert client.send_calls == 0 and runner.ledger.status("固定备注A") == "success"


def test_failed_preparation_persists_real_attempt_count_and_last_reason(tmp_path):
    class Client(FakeClient):
        def prepare_contact(self, friend):
            super().prepare_contact(friend)
            raise DouyinChatError(f"failure {self.prepares}")

    client = Client()
    runner = _orchestrator(tmp_path, client, retry_count=2)
    runner.run()
    entry = runner.ledger.entry("固定备注A")
    assert entry["preparation_attempts"] == 3
    assert entry["error_detail"] == "failure 3"
    assert client.send_calls == 0


def test_conflicting_history_receipts_do_not_confirm_success():
    from douyin_fire.delivery_history import find_send_receipt
    from douyin_fire.im_protocol import parse_fields
    raw_a = parse_fields(initial_with_message(server_id=123))[1][0]
    raw_b = parse_fields(initial_with_message(server_id=456))[1][0]
    with pytest.raises(ValueError, match="Multiple server messages"):
        find_send_receipt(
            encode_fields({1: [raw_a, raw_b]}),
            conversation_id="verified-conversation", own_uid="1",
            client_id=INTENT["client_message_id"],
            message_sha256=hashlib.sha256(b"hello").hexdigest(),
        )
