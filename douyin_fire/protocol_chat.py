from __future__ import annotations

import base64
import hashlib
import re
import time
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

from .config import Friend
from .delivery_history import find_send_receipt
from .scheduler import ScheduleMissedError
from .conversation_info import (
    SEARCH_CONVERSATION_METADATA, parse_conversation, select_conversation,
)
from .douyin_chat import (
    DouyinChatClient, DouyinChatError, LoginExpiredError,
    ContactMismatchError, SendNotDispatchedError, SendRejectedError, SendUncertainError,
)
from .im_protocol import (
    build_text_request, encode_fields, first, parse_fields, parse_send_response,
    response_diagnostics, safe_transport_reason,
)


SEND_URL = "https://imapi.douyin.com/v1/message/send"
READ_PATH = "/v1/message/get_user_message"
INIT_PATH = "/v1/message/get_message_by_init"
INFO_PATH = "/v2/conversation/get_info_list"
READ_COMMANDS = {
    INIT_PATH: 2043, READ_PATH: 2048,
    "/v1/stranger/get_conversation_list": 1001, INFO_PATH: 610,
}

FETCH_SEND = """async ({url,payload}) => {
  const r=await fetch(url,{
    method:'POST',credentials:'include',redirect:'error',
    headers:{'Content-Type':'application/x-protobuf','Accept':'application/x-protobuf'},
    body:Uint8Array.from(atob(payload),c=>c.charCodeAt(0)),
    signal:AbortSignal.timeout(25000)
  });
  const bytes=new Uint8Array(await r.arrayBuffer());
  if(bytes.length>2000000)throw new Error('IM response exceeds limit');
  let s='';for(let i=0;i<bytes.length;i+=8192)
    s+=String.fromCharCode(...bytes.subarray(i,i+8192));
  return {status:r.status,contentType:r.headers.get('content-type'),body:btoa(s)};
}"""


class ProtocolPreparationError(DouyinChatError):
    pass


class ProtocolAccountMismatchError(ProtocolPreparationError, ContactMismatchError):
    pass


class ProtocolSendNotDispatchedError(ProtocolPreparationError, SendNotDispatchedError):
    pass


class ProtocolSendBlockedError(ProtocolSendNotDispatchedError, ContactMismatchError):
    pass


class DouyinProtocolClient(DouyinChatClient):
    """Resolve search items without opening chats, then send one guarded request."""

    SERVICE_WORKERS = "block"
    CHAT_READY_TIMEOUT_SECONDS = 60
    CHAT_READY_INTERVAL_MS = 500

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._read_request: Any = None
        self._login_ready = False
        self._login_attempted = False
        self._login_failure: str | None = None
        self._guards_ready = False
        self._initial_responses: list[Any] = []
        self._conversations: dict[str, dict[str, Any]] = {}
        self._own_uid: str | None = None
        self._prepared: dict[str, Any] | None = None
        self._search_input: Any = None
        self._search_result: Any = None
        self._info_sequence = 0
        self._pending_send: bytes | None = None
        self.send_requests_allowed = 0
        self.blocked_im_requests = 0
        self.blocked_websockets = 0
        self.maximum_active_chat_headers = 0
        self.last_receipt = None
        self.send_intent: dict[str, str] | None = None
        self._refresh_required = False
        self._network_failures: dict[str, str] = {}

    def __enter__(self) -> "DouyinProtocolClient":
        super().__enter__()
        try:
            page = self._require_page()
            context = page.context
            if any(p.url not in ("about:blank", "") for p in context.pages):
                raise ProtocolPreparationError("Non-neutral startup page; stopped before navigation")
            context.route("**/*", self._guard_request)
            context.route_web_socket("**/*", self._block_websocket)
            page.on("request", self._capture_read)
            page.on("response", self._capture_initial)
            page.on("requestfailed", self._capture_network_failure)
            self._guards_ready = True
            self._chat_loaded = False
        except Exception:
            super().__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        try:
            super().__exit__(exc_type, exc, traceback)
        finally:
            self._guards_ready = False
            self._pending_send = None
            self._prepared = None
            self._read_request = None
            self._initial_responses.clear()
            self._conversations.clear()
            self._own_uid = None
            self._search_input = self._search_result = None
            self.active_identity = None
            self._login_ready = False
            self.send_intent = None
            self._refresh_required = False
            self._network_failures.clear()

    def _guard_request(self, route: Any) -> None:
        request = route.request
        url = urlsplit(request.url)
        if url.hostname == "imapi.douyin.com":
            try:
                command = first(parse_fields(request.post_data_buffer or b""), 1)
            except Exception:
                command = None
            if url.scheme == "https" and url.netloc == "imapi.douyin.com":
                if (request.method == "POST" and url.path in READ_COMMANDS
                        and command == READ_COMMANDS[url.path]):
                    route.continue_()
                    return
                if url.path == "/v1/message/send" and self._pending_send is not None:
                    if request.method == "OPTIONS":
                        route.continue_()
                        return
                    if (request.method == "POST" and command == 100
                            and request.post_data_buffer == self._pending_send):
                        self._pending_send = None
                        self.send_requests_allowed += 1
                        route.continue_()
                        return
            self.blocked_im_requests += 1
            route.abort()
        elif (re.search(r"mark.?read|read.?receipt", url.path, re.I)
              or "/im/user/active/update" in url.path
              or "/im/user/active/status" in url.path):
            self.blocked_im_requests += 1
            route.abort()
        else:
            route.continue_()

    def _block_websocket(self, route: Any) -> None:
        self.blocked_websockets += 1
        # A local mock only: never connect_to_server(), even for SDK retries.
        route.on_message(lambda message: None)

    def _assert_no_chat(self) -> None:
        if not self._guards_ready:
            raise ProtocolPreparationError("IM network guards are not installed")
        self._assert_chat_origin()
        count = self._require_page().locator('[class*="RightPanelHeader"]').count()
        self.maximum_active_chat_headers = max(self.maximum_active_chat_headers, count)
        if count:
            raise ContactMismatchError("A chat was opened; protocol preparation stopped")

    def _capture_initial(self, response: Any) -> None:
        url = urlsplit(response.url)
        if url.scheme == "https" and url.netloc == "imapi.douyin.com" and url.path == INIT_PATH:
            self._initial_responses.append(response)

    def _capture_read(self, request: Any) -> None:
        url = urlsplit(request.url)
        if (request.method == "POST" and url.scheme == "https"
                and url.netloc == "imapi.douyin.com" and url.path == READ_PATH):
            self._read_request = request

    def _capture_network_failure(self, request: Any) -> None:
        url = urlsplit(request.url)
        if (url.scheme == "https" and url.netloc == "imapi.douyin.com"
                and request.method == "POST"
                and url.path in {*READ_COMMANDS, "/v1/message/send"}):
            self._network_failures[url.path] = safe_transport_reason(
                RuntimeError(request.failure or ""),
            )

    def _ensure_chat_page(self) -> None:
        if not self._guards_ready:
            raise ProtocolPreparationError("IM network guards are not installed")
        super()._ensure_chat_page()
        if self._login_ready:
            return
        page = self._require_page()
        deadline = time.monotonic() + self.CHAT_READY_TIMEOUT_SECONDS
        # The first authenticated Chat load can remain on the skeleton screen
        # while the guarded IM reads finish. Use one shared deadline for all probes.
        while time.monotonic() < deadline:
            self._assert_chat_origin()
            if self._first_visible_now(self.SEARCH_INPUT_SELECTORS) is not None:
                self._assert_no_chat()
                self._login_ready = True
                return
            login = page.get_by_text("一键登录", exact=True)
            one_click_available = login.count() == 1 and login.is_visible()
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            if not self._login_attempted and one_click_available:
                self._login_attempted = True
                try:
                    login.click(timeout=min(5_000, remaining_ms))
                except Exception:
                    # A timed-out click may already have been applied. Keep
                    # observing the current page without clicking again.
                    pass
            elif not one_click_available and self._login_text_visible("扫码登录"):
                raise LoginExpiredError("Douyin QR login is required")
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms > 0:
                page.wait_for_timeout(min(self.CHAT_READY_INTERVAL_MS, remaining_ms))
        self._assert_login_state()
        failures = sorted({self._network_failures[path] for path in (INIT_PATH, READ_PATH)
                           if path in self._network_failures})
        detail = f"; IM read transport={','.join(failures)}" if failures else ""
        raise ProtocolPreparationError(f"Could not load Douyin Chat search before readiness timeout{detail}")

    def _login_text_visible(self, text: str) -> bool:
        matches = self._require_page().get_by_text(text, exact=True)
        return any(matches.nth(i).is_visible() for i in range(matches.count()))

    def _assert_login_state(self) -> None:
        if self._login_text_visible("一键登录") or self._login_text_visible("登录其他账号"):
            self._login_ready = False
            raise LoginExpiredError("Douyin login page is active; one-click login did not restore Chat")
        if self._login_text_visible("扫码登录"):
            self._login_ready = False
            raise LoginExpiredError("Douyin QR login is required")

    def prepare_contact(self, friend: Friend) -> None:
        if self._login_failure is not None:
            raise LoginExpiredError(self._login_failure)
        if self._refresh_required:
            self.reset_preparation()
        try:
            self._prepare_contact(friend)
        except LoginExpiredError as error:
            self._login_failure = str(error)
            raise
        except DouyinChatError:
            self._refresh_required = True
            raise

    def reset_preparation(self) -> None:
        """Reload the neutral page on the next prepare, retaining the pinned account."""
        if self._pending_send is not None:
            raise ProtocolPreparationError("Cannot reset while a send is pending")
        page = self._require_page()
        if page.url not in ("about:blank", ""):
            self._assert_no_chat()
        self._read_request = None
        self._initial_responses.clear()
        self._conversations.clear()
        self._prepared = None
        self._search_input = self._search_result = None
        self.active_identity = None
        self._login_ready = self._chat_loaded = self._refresh_required = False
        self._network_failures.clear()

    def _prepare_contact(self, friend: Friend) -> None:
        self.active_identity = None
        self._prepared = None
        self._search_result = self._search_input = None
        self._ensure_chat_page()
        self._assert_login_state()
        self._assert_no_chat()
        self._load_initial_conversations()
        self._authenticated_envelope()
        search = self._first_visible(self.SEARCH_INPUT_SELECTORS, timeout_ms=10_000)
        if search is None:
            raise ProtocolPreparationError("Search input was not found")
        try:
            search.fill(friend.search_term, timeout=5_000)
            result = self._find_exact_search_result(
                friend, timeout_seconds=self.SEARCH_RESULT_TIMEOUT_SECONDS,
            )
            selected = self._resolve_search_result(result, friend)
        except DouyinChatError:
            raise
        except Exception as error:
            raise ProtocolPreparationError(
                f"Could not resolve contact without opening a chat; error_type={type(error).__name__}"
            ) from error
        # Refresh the ticket via command 610; never click a search result.
        metadata = self._refresh_conversation(selected)
        self._prepared = {**metadata, "remark": friend.remark}
        self._search_input, self._search_result = search, result
        self.active_identity = friend.identity_key
        self.assert_pre_send_conditions(friend)

    def _load_initial_conversations(self) -> None:
        if self._conversations:
            return
        for _ in range(40):
            if self._initial_responses:
                break
            self._require_page().wait_for_timeout(250)
        try:
            for response in self._initial_responses:
                outer = parse_fields(response.body())
                request = parse_fields(response.request.post_data_buffer)
                if (not 200 <= response.status < 300 or first(outer, 1) != 2043
                        or first(outer, 2) != first(request, 2) or first(outer, 3, 0) != 0
                        or not first(outer, 13)):
                    raise ValueError("Authenticated initial response invalid")
                own_uid = str(first(outer, 13))
                if self._own_uid is not None and self._own_uid != own_uid:
                    raise ProtocolAccountMismatchError("Account changed during preparation")
                self._own_uid = own_uid
                init = parse_fields(first(parse_fields(first(outer, 6)), 2043))
                for _, group in init.get(1, []):
                    metadata = parse_conversation(first(parse_fields(group), 1))
                    self._conversations[metadata["id"]] = metadata
            if not self._conversations or not self._own_uid:
                raise ValueError("Initial single-chat list missing")
        except ProtocolAccountMismatchError:
            self._conversations.clear()
            raise
        except Exception as error:
            self._conversations.clear()
            raise ProtocolPreparationError(
                f"Could not validate initial conversations; error_type={type(error).__name__}"
            ) from error

    def _resolve_search_result(self, result: Any, friend: Friend) -> dict[str, Any]:
        try:
            profile = result.evaluate(SEARCH_CONVERSATION_METADATA, friend.remark)
            return select_conversation(profile, self._conversations, self._own_uid)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ContactMismatchError(
                "Search result could not be linked to one verified single-chat conversation"
            ) from error

    def _refresh_conversation(self, selected: dict[str, Any]) -> dict[str, Any]:
        self._assert_no_chat()
        envelope = self._authenticated_envelope()
        diagnostics = "response_unavailable"
        try:
            self._info_sequence += 1
            sequence = int(first(envelope, 2)) + 20000 + self._info_sequence
            info = encode_fields({1: [(2, encode_fields({
                1: [(2, selected["id"].encode("utf-8"))],
                2: [(0, int(selected["shortId"]))], 3: [(0, 1)],
            }))]})
            request = dict(envelope)
            request[1], request[2] = [(0, 610)], [(0, sequence)]
            request[6] = [(0, selected.get("inboxType") or 0)]
            request[8] = [(2, encode_fields({610: [(2, info)]}))]
            self._network_failures.pop(INFO_PATH, None)
            fetched = self._require_page().evaluate(FETCH_SEND, {
                "url": "https://imapi.douyin.com" + INFO_PATH,
                "payload": base64.b64encode(encode_fields(request)).decode("ascii"),
            })
            raw = base64.b64decode(fetched["body"], validate=True)
            diagnostics = response_diagnostics(raw, http_status=fetched["status"])
            outer = parse_fields(raw)
            status = first(outer, 3, 0)
            if (not 200 <= fetched["status"] < 300 or first(outer, 1) != 610
                    or first(outer, 2) != sequence):
                raise ValueError("Conversation response command/sequence mismatch")
            if status != 0:
                raise ProtocolPreparationError(f"Conversation query rejected; protocol_status={status}")
            body = parse_fields(first(parse_fields(first(outer, 6)), 610))
            matches = [parse_conversation(blob) for _, blob in body.get(1, [])]
            matches = [c for c in matches if c["id"] == selected["id"]]
            if len(matches) != 1:
                raise ValueError("Fresh conversation missing or ambiguous")
            metadata = matches[0]
            if (metadata["type"] != 1 or metadata["shortId"] != selected["shortId"]
                    or metadata["participants"] != selected["participants"] or not metadata["ticket"]):
                raise ValueError("Fresh conversation identity/ticket invalid")
            self._assert_no_chat()
            return metadata
        except DouyinChatError:
            raise
        except Exception as error:
            raise ProtocolPreparationError(
                f"Could not refresh conversation ticket; error_type={type(error).__name__}; "
                f"reason={self._network_failures.get(INFO_PATH, safe_transport_reason(error))}; {diagnostics}"
            ) from error

    def assert_pre_send_conditions(self, friend: Friend) -> None:
        self._assert_no_chat()
        metadata = self._prepared
        if (self.active_identity != friend.identity_key or not metadata
                or metadata.get("remark") != friend.remark or metadata.get("type") != 1
                or not all(metadata.get(k) for k in ("id", "shortId", "ticket"))):
            raise ContactMismatchError("Prepared protocol contact does not equal the configured remark")
        try:
            if (self._search_input.input_value(timeout=2_000) != friend.search_term
                    or not self._search_result.is_visible()
                    or not self._result_matches_remark(self._search_result, friend.remark)):
                raise ContactMismatchError("Exact matching search result changed before sending")
            selected = self._resolve_search_result(self._search_result, friend)
            if (selected["id"] != metadata["id"]
                    or selected["participants"] != metadata["participants"]
                    or selected["shortId"] != metadata["shortId"]):
                raise ContactMismatchError("Search conversation changed before sending")
        except DouyinChatError:
            raise
        except Exception as error:
            raise ContactMismatchError("Could not revalidate the search-only contact") from error

    def _conversation(self, friend: Friend) -> dict[str, Any]:
        self.assert_pre_send_conditions(friend)
        return dict(self._prepared)

    def _authenticated_envelope(self) -> dict:
        last_request = None
        last_error = None
        for _ in range(40):
            request = self._read_request
            if request is not None and request is not last_request:
                last_request = request
                try:
                    return self._validate_read_request(request)
                except ProtocolAccountMismatchError:
                    raise
                except ProtocolPreparationError as error:
                    last_error = error
            # Pump browser events so a new startup response can replace an
            # incomplete one. Never repeatedly validate the same failed read.
            self._require_page().wait_for_timeout(250)
        if last_error is not None:
            raise last_error
        raise ProtocolPreparationError("Authenticated IM read request missing")

    def _validate_read_request(self, request: Any) -> dict:
        # Waiting on Playwright can dispatch request events that replace the
        # latest read request. Keep response and payload paired to this object.
        diagnostics = "response_unavailable"
        try:
            response = request.response()
            if response is None:
                raise ValueError("Authenticated IM read response missing")
            raw = response.body()
            diagnostics = response_diagnostics(raw, http_status=response.status)
            baseline = parse_fields(raw)
            envelope = parse_fields(request.post_data_buffer)
            checks = (
                ("http_status", 200 <= response.status < 300),
                ("command_mismatch", first(baseline, 1) == 2048),
                ("sequence_mismatch", first(baseline, 2) == first(envelope, 2)),
                ("protocol_status", first(baseline, 3, 0) == 0),
                ("missing_account", bool(first(baseline, 13))),
                ("account_mismatch", self._own_uid is None
                 or str(first(baseline, 13)) == self._own_uid),
            )
            reason = next((name for name, valid in checks if not valid), None)
            if reason is not None:
                status = first(baseline, 3, 0)
                code = status if isinstance(status, int) else "invalid"
                error_class = (
                    ProtocolAccountMismatchError
                    if reason == "account_mismatch" else ProtocolPreparationError
                )
                raise error_class(
                    f"Authenticated IM read rejected; reason={reason}; "
                    f"protocol_status={code}; http_status={response.status}"
                )
            return envelope
        except ProtocolPreparationError:
            raise
        except Exception as error:
            raise ProtocolPreparationError(
                f"Authenticated IM read validation failed; error_type={type(error).__name__}; "
                f"reason={safe_transport_reason(RuntimeError(getattr(request, 'failure', None) or str(error)))}; "
                f"{diagnostics}"
            ) from error

    def send_and_verify(
        self, friend: Friend, message: str, *,
        before_enter: Callable[[], None] | None = None,
    ) -> None:
        self.last_receipt = None
        self.send_intent = None
        self.assert_pre_send_conditions(friend)
        self._assert_login_state()
        metadata = self._conversation(friend)
        envelope = self._authenticated_envelope()
        client_id = str(uuid.uuid4())
        try:
            payload, sequence = build_text_request(envelope, metadata, message, client_id)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise ProtocolPreparationError("Could not encode IM text request") from error
        self.send_intent = {
            "client_message_id": client_id,
            "conversation_sha256": hashlib.sha256(metadata["id"].encode("utf-8")).hexdigest(),
            "account_sha256": hashlib.sha256(str(self._own_uid).encode("utf-8")).hexdigest(),
        }
        if before_enter is not None:
            try:
                before_enter()
            except ScheduleMissedError:
                raise
            except Exception as error:
                raise DouyinChatError("Could not persist the send intent before sending") from error
        try:
            self.assert_pre_send_conditions(friend)
        except ContactMismatchError as error:
            raise ProtocolSendBlockedError(str(error)) from error
        posts_before = self.send_requests_allowed
        self._network_failures.pop("/v1/message/send", None)
        try:
            self._pending_send = payload
            response = self._require_page().evaluate(FETCH_SEND, {
                "url": SEND_URL, "payload": base64.b64encode(payload).decode("ascii"),
            })
            raw = base64.b64decode(response["body"], validate=True)
            self.last_receipt = parse_send_response(
                raw, http_status=response["status"], sequence=sequence, client_id=client_id,
            )
        except (SendRejectedError, SendUncertainError):
            raise
        except Exception as error:
            reason = self._network_failures.get("/v1/message/send", safe_transport_reason(error))
            if self.send_requests_allowed == posts_before:
                # The context guard runs before network dispatch. No permitted
                # POST means this browser never submitted the payload.
                raise ProtocolSendNotDispatchedError(
                    f"IM POST was not dispatched; reason={reason}; error_type={type(error).__name__}"
                ) from error
            raise SendUncertainError(
                f"IM request/response failed after submission; reason={reason}; error_type={type(error).__name__}"
            ) from error
        finally:
            self._pending_send = None

    def reconcile_send(self, friend: Friend, entry: dict[str, Any]) -> Any:
        """Only confirm an exact persisted client ID; never retry the send."""
        self.reset_preparation()
        self.prepare_contact(friend)
        metadata = self._conversation(friend)
        account_hash = hashlib.sha256(str(self._own_uid).encode("utf-8")).hexdigest()
        conversation_hash = hashlib.sha256(metadata["id"].encode("utf-8")).hexdigest()
        if (account_hash != entry.get("account_sha256")
                or conversation_hash != entry.get("conversation_sha256")):
            raise ContactMismatchError("Reconciliation account/conversation mismatch")
        receipts = set()
        try:
            for response in list(self._initial_responses):
                outer = parse_fields(response.body())
                request = parse_fields(response.request.post_data_buffer)
                if (not 200 <= response.status < 300 or first(outer, 1) != 2043
                        or first(outer, 2) != first(request, 2) or first(outer, 3, 0) != 0
                        or str(first(outer, 13)) != self._own_uid):
                    raise ValueError("History response failed correlation or account validation")
                body = first(parse_fields(first(outer, 6)), 2043)
                receipt = find_send_receipt(
                    body, conversation_id=metadata["id"], own_uid=self._own_uid,
                    client_id=entry["client_message_id"],
                    message_sha256=entry["message_sha256"],
                )
                if receipt:
                    receipts.add(receipt)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise ProtocolPreparationError(
                f"History validation failed; error_type={type(error).__name__}"
            ) from error
        if len(receipts) > 1:
            raise ProtocolPreparationError("History contains multiple matching server receipts")
        self._assert_no_chat()
        return next(iter(receipts), None)
