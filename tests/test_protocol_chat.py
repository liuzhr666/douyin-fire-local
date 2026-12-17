import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

from douyin_fire.config import Friend
from douyin_fire import protocol_chat
from douyin_fire.douyin_chat import (
    DouyinChatClient, DouyinChatError, LoginExpiredError, SendRejectedError, SendUncertainError,
)
from douyin_fire.conversation_info import SEARCH_CONVERSATION_METADATA
from douyin_fire.im_protocol import encode_fields, first, parse_fields
from douyin_fire.protocol_chat import (
    FETCH_SEND, INFO_PATH, READ_PATH, DouyinProtocolClient, ProtocolPreparationError,
)


class ReadinessPage:
    url = "https://www.douyin.com/chat"

    def __init__(self):
        self.seconds = 0.0
        self.visible_text = set()
        self.login_clicks = 0

    def get_by_text(self, text, *, exact):
        def click(*, timeout):
            self.login_clicks += 1
            self.visible_text.remove(text)
            raise TimeoutError("The login locator disappeared after being clicked")

        match = SimpleNamespace(is_visible=lambda: text in self.visible_text, click=click)
        return SimpleNamespace(count=lambda: int(match.is_visible()), is_visible=match.is_visible,
                               click=click, nth=lambda index: match)

    def wait_for_timeout(self, milliseconds):
        self.seconds += milliseconds / 1000


@pytest.fixture
def readiness_client(monkeypatch, tmp_path):
    page = ReadinessPage()
    client = DouyinProtocolClient(tmp_path, headless=True)
    client._guards_ready = True
    client._chat_loaded = True
    client.page = page
    client.CHAT_READY_TIMEOUT_SECONDS = 1
    monkeypatch.setattr(protocol_chat, "time", SimpleNamespace(monotonic=lambda: page.seconds))
    monkeypatch.setattr(client, "_first_visible_now", lambda selectors: None)
    return client, page


def test_chat_readiness_timeout_preserves_only_transport_category(readiness_client):
    client, page = readiness_client
    page.visible_text = {"一键登录"}
    client._network_failures[READ_PATH] = "err_connection_reset"

    with pytest.raises(ProtocolPreparationError, match="readiness timeout; IM read transport=err_connection_reset"):
        client._ensure_chat_page()

    # A reload can display the login button again, but the same session does
    # not repeat a click whose outcome was uncertain.
    page.visible_text = {"一键登录"}
    with pytest.raises(LoginExpiredError):
        client._ensure_chat_page()
    assert page.seconds == 2
    assert page.login_clicks == 1


def test_explicit_qr_login_does_not_wait_for_search_or_reopen_for_next_contact(readiness_client):
    client, page = readiness_client
    page.visible_text = {"扫码登录"}
    with pytest.raises(LoginExpiredError, match="QR login is required"):
        client.prepare_contact(Friend("first", True))
    page.visible_text.clear()
    with pytest.raises(LoginExpiredError, match="QR login is required"):
        client.prepare_contact(Friend("second", True))
    assert page.seconds == 0
    assert page.login_clicks == 0


def conversation_blob(*, short_id=123, ticket=b"fresh-ticket", participants=(1, 2)):
    return encode_fields({
        1: [(2, b"verified-conversation")], 2: [(0, short_id)], 3: [(0, 1)],
        4: [(2, ticket)],
        6: [(2, encode_fields({1: [(2, encode_fields({1: [(0, uid)]})) for uid in participants]}))],
        10: [(0, 7)], 51: [(2, encode_fields({5: [(0, 99)], 14: [(0, 100)], 16: [(0, 6)]}))],
    })


class SearchResult:
    def __init__(self, page):
        self.page = page

    def evaluate(self, script, remark):
        assert script == SEARCH_CONVERSATION_METADATA
        assert remark == "friend"
        return {"ids": [self.page.search_conversation], "uids": ["2"]}

    def is_visible(self):
        return True

    def click(self, *args, **kwargs):
        pytest.fail("A search result must never be clicked")


class ProtocolPage:
    url = "https://www.douyin.com/chat"

    def __init__(self, *, failure=None, status=0):
        self.calls = 0
        self.failure = failure
        self.status = status
        self.events = []
        self.info_calls = 0
        self.fresh_short_id = 123
        self.search_conversation = "verified-conversation"
        self.search_remark = "friend"
        self.search_value = "friend"
        self.active_headers = 0
        self.metadata = {"id": "verified-conversation", "shortId": 123, "type": 1,
                         "ticket": "in-memory-only", "remark": "friend", "participants": {"1", "2"}}
        self.search_result = SearchResult(self)

    def locator(self, selector):
        assert selector == '[class*="RightPanelHeader"]'
        return SimpleNamespace(count=lambda: self.active_headers)

    def input_value(self, **kwargs):
        return self.search_value

    def fill(self, value, **kwargs):
        self.search_value = value

    def evaluate(self, script, args=None):
        assert script == FETCH_SEND
        payload = base64.b64decode(args["payload"])
        request = parse_fields(payload)
        if args["url"] == "https://imapi.douyin.com" + INFO_PATH:
            self.info_calls += 1
            raw = encode_fields({
                1: [(0, 610)], 2: [(0, first(request, 2))],
                6: [(2, encode_fields({610: [(2, encode_fields({
                    1: [(2, conversation_blob(short_id=self.fresh_short_id))],
                }))]}))],
            })
            return {"status": 200, "body": base64.b64encode(raw).decode()}
        assert args["url"] == "https://imapi.douyin.com/v1/message/send"
        route = Route("/v1/message/send", 100, payload=payload)
        self.sender._guard_request(route)
        assert route.continued and not route.aborted
        self.calls += 1
        self.events.append("submit")
        if self.failure:
            raise self.failure
        message = parse_fields(first(parse_fields(first(request, 8)), 100))
        assert first(message, 1) == b"verified-conversation"
        body = encode_fields({1: [(0, 987)], 3: [(0, self.status)], 4: [(2, first(message, 8))]})
        raw = encode_fields({1: [(0, 100)], 2: [(0, first(request, 2))],
                             6: [(2, encode_fields({100: [(2, body)]}))]})
        return {"status": 200, "body": base64.b64encode(raw).decode()}

    def wait_for_timeout(self, ms):
        pass


def client(page, monkeypatch):
    result = DouyinProtocolClient(Path("."), page=page)
    page.sender = result
    result.active_identity = "friend"
    result._guards_ready = True
    result._own_uid = "1"
    result._prepared = dict(page.metadata)
    result._conversations = {"verified-conversation": dict(page.metadata)}
    result._search_input, result._search_result = page, page.search_result
    monkeypatch.setattr(result, "_assert_login_state", lambda: None)
    monkeypatch.setattr(result, "_result_matches_remark",
                        lambda _, remark: page.search_remark == remark)
    monkeypatch.setattr(result, "_authenticated_envelope",
                        lambda: {1: [(0, 2048)], 2: [(0, 1)], 4: [(2, b"token")]})
    return result


def test_request_sent_once_after_persisting_intent_without_typing(monkeypatch):
    page = ProtocolPage()
    sender = client(page, monkeypatch)
    sender.send_and_verify(Friend("friend", True), "message",
                           before_enter=lambda: page.events.append("persist"))
    assert page.events == ["persist", "submit"]
    assert sender.last_receipt.server_message_id == "987"
    assert sender.send_requests_allowed == 1 and sender._pending_send is None


def test_failed_intent_write_never_submits(monkeypatch):
    page = ProtocolPage()
    sender = client(page, monkeypatch)

    def fail():
        raise OSError("disk unavailable")

    with pytest.raises(DouyinChatError, match="persist"):
        sender.send_and_verify(Friend("friend", True), "message", before_enter=fail)
    assert page.calls == 0


def test_timeout_never_retries_or_falls_back_to_enter(monkeypatch):
    page = ProtocolPage(failure=TimeoutError("request may have arrived"))
    sender = client(page, monkeypatch)
    with pytest.raises(SendUncertainError):
        sender.send_and_verify(Friend("friend", True), "message")
    assert page.calls == 1 and sender.last_receipt is None
    assert sender._pending_send is None


def test_server_rejection_is_not_retried(monkeypatch):
    page = ProtocolPage(status=19)
    sender = client(page, monkeypatch)
    with pytest.raises(SendRejectedError, match="send_status=19"):
        sender.send_and_verify(Friend("friend", True), "message")
    assert page.calls == 1


def test_mismatched_metadata_blocks_submission(monkeypatch):
    page = ProtocolPage()
    page.metadata["remark"] = "someone-else"
    sender = client(page, monkeypatch)
    with pytest.raises(DouyinChatError):
        sender.send_and_verify(Friend("friend", True), "message")
    assert page.calls == 0


def test_unauthenticated_read_blocks_submission(monkeypatch):
    page = ProtocolPage()
    sender = client(page, monkeypatch)
    monkeypatch.undo()
    sender._read_request = SimpleNamespace(
        response=lambda: SimpleNamespace(body=lambda: encode_fields({1: [(0, 2048)], 3: [(0, 1)]}))
    )
    with pytest.raises(ProtocolPreparationError):
        sender._authenticated_envelope()
    assert page.calls == 0


def test_authenticated_read_uses_same_request_when_response_wait_captures_another():
    sender = DouyinProtocolClient(Path("."), page=ProtocolPage())
    sender._own_uid = "1"
    later = SimpleNamespace(post_data_buffer=encode_fields({
        1: [(0, 2048)], 2: [(0, 42)],
    }))
    response = SimpleNamespace(status=200, body=lambda: encode_fields({
        1: [(0, 2048)], 2: [(0, 41)], 3: [(0, 0)], 13: [(0, 1)],
    }))

    def wait_for_response():
        # Playwright can dispatch another request event while awaiting this one.
        sender._read_request = later
        return response

    sender._read_request = SimpleNamespace(
        post_data_buffer=encode_fields({1: [(0, 2048)], 2: [(0, 41)]}),
        response=wait_for_response,
    )
    envelope = sender._authenticated_envelope()
    assert first(envelope, 2) == 41
    assert sender._read_request is later


@pytest.mark.parametrize(("mutation", "reason"), [
    ("http", "http_status"),
    ("command", "command_mismatch"),
    ("sequence", "sequence_mismatch"),
    ("status", "protocol_status"),
    ("missing_uid", "missing_account"),
    ("uid", "account_mismatch"),
])
def test_authenticated_read_reports_exact_validation_failure(mutation, reason):
    sender = DouyinProtocolClient(Path("."), page=ProtocolPage())
    sender._own_uid = "1"
    fields = {1: [(0, 2048)], 2: [(0, 41)], 13: [(0, 1)]}
    if mutation == "command":
        fields[1] = [(0, 610)]
    elif mutation == "sequence":
        fields[2] = [(0, 42)]
    elif mutation == "status":
        fields[3] = [(0, 1)]
    elif mutation == "missing_uid":
        del fields[13]
    elif mutation == "uid":
        fields[13] = [(0, 2)]
    response = SimpleNamespace(
        status=403 if mutation == "http" else 200,
        body=lambda: encode_fields(fields),
    )
    sender._read_request = SimpleNamespace(
        post_data_buffer=encode_fields({1: [(0, 2048)], 2: [(0, 41)]}),
        response=lambda: response,
    )
    with pytest.raises(ProtocolPreparationError, match=f"reason={reason}"):
        sender._authenticated_envelope()


def test_startup_waits_for_new_valid_read_after_incomplete_response():
    page = ProtocolPage()
    sender = DouyinProtocolClient(Path("."), page=page)
    sender._own_uid = "1"
    calls = []

    def request(sequence, *, include_account):
        fields = {1: [(0, 2048)], 2: [(0, sequence)]}
        if include_account:
            fields[13] = [(0, 1)]

        def response():
            calls.append(sequence)
            return SimpleNamespace(status=200, body=lambda: encode_fields(fields))

        return SimpleNamespace(
            post_data_buffer=encode_fields({1: [(0, 2048)], 2: [(0, sequence)]}),
            response=response,
        )

    sender._read_request = request(41, include_account=False)
    ready_request = request(42, include_account=True)
    page.wait_for_timeout = lambda _: setattr(sender, "_read_request", ready_request)
    envelope = sender._authenticated_envelope()
    assert first(envelope, 2) == 42
    assert calls == [41, 42]
    assert page.calls == 0


def test_invalid_startup_read_has_bounded_wait_and_is_not_reparsed():
    page = ProtocolPage()
    sender = DouyinProtocolClient(Path("."), page=page)
    sender._own_uid = "1"
    responses = []
    waits = []

    def response():
        responses.append(1)
        return SimpleNamespace(status=200, body=lambda: encode_fields({
            1: [(0, 2048)], 2: [(0, 41)],
        }))

    sender._read_request = SimpleNamespace(
        post_data_buffer=encode_fields({1: [(0, 2048)], 2: [(0, 41)]}),
        response=response,
    )
    page.wait_for_timeout = waits.append
    with pytest.raises(ProtocolPreparationError, match="reason=missing_account"):
        sender._authenticated_envelope()
    assert responses == [1]
    assert 0 < sum(waits) <= 10_000
    assert page.calls == 0


def test_startup_account_mismatch_stops_without_waiting_for_another_account():
    page = ProtocolPage()
    sender = DouyinProtocolClient(Path("."), page=page)
    sender._own_uid = "1"
    sender._read_request = SimpleNamespace(
        post_data_buffer=encode_fields({1: [(0, 2048)], 2: [(0, 41)]}),
        response=lambda: SimpleNamespace(status=200, body=lambda: encode_fields({
            1: [(0, 2048)], 2: [(0, 41)], 13: [(0, 2)],
        })),
    )
    page.wait_for_timeout = lambda _: pytest.fail("Account mismatch must stop immediately")
    with pytest.raises(ProtocolPreparationError, match="reason=account_mismatch"):
        sender._authenticated_envelope()


def test_prepare_refreshes_ticket_without_opening_chat_or_composer(monkeypatch):
    page = ProtocolPage()
    sender = client(page, monkeypatch)
    sender._prepared = None
    sender.active_identity = None
    monkeypatch.setattr(sender, "_ensure_chat_page", lambda: None)
    monkeypatch.setattr(sender, "_load_initial_conversations", lambda: None)
    monkeypatch.setattr(sender, "_first_visible", lambda *args, **kwargs: page)
    monkeypatch.setattr(sender, "_find_exact_search_result",
                        lambda *args, **kwargs: page.search_result)
    monkeypatch.setattr(DouyinChatClient, "prepare_contact",
                        lambda *args: pytest.fail("Old preparation must not be used"))
    monkeypatch.setattr(sender, "_composer", lambda: pytest.fail("No composer is needed"))
    sender.prepare_contact(Friend("friend", True))
    assert page.info_calls == 1 and page.calls == 0
    assert sender._prepared["ticket"] == "fresh-ticket"
    assert sender._prepared["unread_count"] == 1
    assert sender.active_identity == "friend"


def test_invalid_fresh_identity_never_falls_back_or_submits(monkeypatch):
    page = ProtocolPage()
    page.fresh_short_id = 456
    sender = client(page, monkeypatch)
    with pytest.raises(ProtocolPreparationError, match="refresh"):
        sender._refresh_conversation(page.metadata)
    assert page.calls == 0


@pytest.mark.parametrize("mutation", ["search_value", "search_remark", "search_conversation", "active_headers"])
def test_changed_search_or_open_chat_blocks_send(monkeypatch, mutation):
    page = ProtocolPage()
    sender = client(page, monkeypatch)
    setattr(page, mutation, 1 if mutation == "active_headers" else "other")
    with pytest.raises(DouyinChatError):
        sender.send_and_verify(Friend("friend", True), "message")
    assert page.calls == 0


def test_identity_change_during_ledger_write_stops_before_submit(monkeypatch):
    page = ProtocolPage()
    sender = client(page, monkeypatch)
    with pytest.raises(DouyinChatError):
        sender.send_and_verify(
            Friend("friend", True), "message",
            before_enter=lambda: setattr(page, "search_conversation", "other"),
        )
    assert page.calls == 0 and sender._pending_send is None


class Route:
    def __init__(self, path, command, *, host="imapi.douyin.com", method="POST", payload=None):
        self.request = SimpleNamespace(
            url=f"https://{host}{path}", method=method,
            post_data_buffer=payload if payload is not None else encode_fields({1: [(0, command)]}),
        )
        self.continued = self.aborted = False

    def continue_(self):
        self.continued = True

    def abort(self):
        self.aborted = True


@pytest.mark.parametrize(("path", "command"), [
    ("/v1/conversation/mark_read", 2002),
    ("/v2/conversation/batch_mark_read", 2105),
    ("/v3/conversation/batch_mark_read", 9999),
    (INFO_PATH, 2002),
    ("/v1/message/send", 100),
    ("/unknown", 610),
])
def test_guard_denies_read_reports_unrequested_sends_and_unknown_commands(path, command):
    sender = DouyinProtocolClient(Path("."), page=ProtocolPage())
    route = Route(path, command)
    sender._guard_request(route)
    assert route.aborted and not route.continued


def test_guard_permits_only_exact_payload_once():
    sender = DouyinProtocolClient(Path("."), page=ProtocolPage())
    payload = encode_fields({1: [(0, 100)], 2: [(0, 10000)]})
    sender._pending_send = payload
    wrong = Route("/v1/message/send", 100)
    sender._guard_request(wrong)
    assert wrong.aborted and sender._pending_send == payload
    allowed = Route("/v1/message/send", 100, payload=payload)
    sender._guard_request(allowed)
    duplicate = Route("/v1/message/send", 100, payload=payload)
    sender._guard_request(duplicate)
    assert allowed.continued and duplicate.aborted and sender.send_requests_allowed == 1


@pytest.mark.parametrize(("path", "command"), [
    ("/v1/message/get_message_by_init", 2043),
    ("/v1/message/get_user_message", 2048),
    (INFO_PATH, 610),
])
def test_guard_allows_verified_read_queries(path, command):
    sender = DouyinProtocolClient(Path("."), page=ProtocolPage())
    route = Route(path, command)
    sender._guard_request(route)
    assert route.continued and not route.aborted


def test_guard_blocks_activity_updates_on_web_host():
    sender = DouyinProtocolClient(Path("."), page=ProtocolPage())
    route = Route("/aweme/v1/web/im/user/active/update/", 0, host="www.douyin.com")
    sender._guard_request(route)
    assert route.aborted


def test_websocket_is_local_mock_with_no_server_connection():
    sender = DouyinProtocolClient(Path("."), page=ProtocolPage())
    received = []
    sender._block_websocket(SimpleNamespace(on_message=lambda handler: received.append(handler)))
    assert sender.blocked_websockets == 1
    assert received[0]("ignored frame") is None


def test_client_installs_context_guards_before_navigation():
    page = ProtocolPage()
    page.url = "about:blank"
    events = []
    page.context = SimpleNamespace(
        pages=[page],
        route=lambda *args: events.append("http_guard"),
        route_web_socket=lambda *args: events.append("websocket_guard"),
    )
    page.on = lambda event, callback: events.append(event)
    with DouyinProtocolClient(Path("."), page=page) as sender:
        assert sender._guards_ready and not sender._chat_loaded
        assert sender.SERVICE_WORKERS == "block"
        assert events == ["http_guard", "websocket_guard", "request", "response", "requestfailed"]
    assert not sender._guards_ready


def test_preloaded_chat_is_refused_before_preparation():
    page = ProtocolPage()
    page.context = SimpleNamespace(pages=[page])
    with pytest.raises(ProtocolPreparationError, match="startup"):
        with DouyinProtocolClient(Path("."), page=page):
            pytest.fail("Preloaded pages must not be used")


def test_ticket_json_failure_reports_format_and_numeric_code_without_body(monkeypatch):
    page = ProtocolPage()
    sender = client(page, monkeypatch)
    page.evaluate = lambda *args: {
        "status": 200,
        "body": base64.b64encode(b'{"ret":-1,"token":"private-token"}').decode(),
    }
    with pytest.raises(ProtocolPreparationError) as caught:
        sender._refresh_conversation(page.metadata)
    detail = str(caught.value)
    assert "format=json" in detail and "ret=-1" in detail and "http_status=200" in detail
    assert "private-token" not in detail and page.calls == 0


def test_read_json_failure_reports_response_context_without_body():
    sender = DouyinProtocolClient(Path("."), page=ProtocolPage())
    request = SimpleNamespace(response=lambda: SimpleNamespace(
        status=200, body=lambda: b'{"status_code":7,"token":"private-token"}',
    ))
    with pytest.raises(ProtocolPreparationError) as caught:
        sender._validate_read_request(request)
    detail = str(caught.value)
    assert "format=json" in detail and "status_code=7" in detail
    assert "private-token" not in detail
