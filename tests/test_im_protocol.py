import json

import pytest

from douyin_fire.douyin_chat import SendRejectedError, SendUncertainError
from douyin_fire.im_protocol import build_text_request, encode_fields, first, parse_fields, parse_send_response


def response(*, sequence=10001, status=0, send_status=0, server_id=123, client_id="client-test"):
    body = {1: [(0, server_id)], 3: [(0, send_status)], 4: [(2, client_id.encode())]}
    return encode_fields({
        1: [(0, 100)], 2: [(0, sequence)], 3: [(0, status)],
        6: [(2, encode_fields({100: [(2, encode_fields(body))]}))],
    })


def parse(raw, **kwargs):
    return parse_send_response(raw, http_status=kwargs.get("http_status", 200),
                               sequence=10001, client_id="client-test")


def test_build_text_request_keeps_auth_and_exact_unicode_content():
    envelope = {1: [(0, 2048)], 2: [(0, 1)], 4: [(2, b"memory-only-token")],
                8: [(2, b"old-read-body")]}
    conversation = {"id": "selected-conversation", "shortId": "12345", "ticket": "memory-only-ticket"}
    raw, sequence = build_text_request(envelope, conversation, "有毒？🔥", "client-test")
    request = parse_fields(raw)
    message = parse_fields(first(parse_fields(first(request, 8)), 100))
    assert sequence == 10001 and first(request, 1) == 100
    assert first(request, 4) == b"memory-only-token"
    assert first(envelope, 1) == 2048 and first(envelope, 8) == b"old-read-body"
    assert first(message, 1) == b"selected-conversation"
    assert first(message, 7) == b"memory-only-ticket"
    assert first(message, 6) == 7
    assert json.loads(first(message, 4)) == {
        "aweType": 700, "type": 0, "text": "有毒？🔥", "richTextInfos": [],
    }


def test_correlated_server_acknowledgement_confirms_send():
    receipt = parse(response())
    assert receipt.server_message_id == "123"
    assert receipt.client_message_id == "client-test"


@pytest.mark.parametrize("raw, reason", [
    (b'{"code":403,"secret":"must-not-appear"}', "format=json"),
    (b"<html>must-not-appear</html>", "format=html"),
    (b"", "command/sequence"),
    (b"\x0a\xff", "Truncated"),
    (response(sequence=2), "sequence mismatch"),
    (response(client_id="someone-else"), "client message ID mismatch"),
    (response(server_id=0), "Server message ID missing"),
    (encode_fields({1: [(0, 100)], 2: [(0, 10001)]}), "body missing"),
])
def test_http_200_alone_never_confirms_send(raw, reason):
    with pytest.raises(SendUncertainError, match=reason) as caught:
        parse(raw)
    assert "must-not-appear" not in str(caught.value)


def test_http_error_is_uncertain_even_with_success_shaped_body():
    with pytest.raises(SendUncertainError, match="http_status=503"):
        parse(response(), http_status=503)


@pytest.mark.parametrize("raw, reason", [
    (response(status=2), "protocol_status=2"),
    (response(send_status=19, client_id=""), "send_status=19"),
])
def test_explicit_correlated_rejection_is_distinct_from_unknown(raw, reason):
    with pytest.raises(SendRejectedError, match=reason):
        parse(raw)


@pytest.mark.parametrize("raw", [b"\x0a\x05x", b"\x08" + b"\xff" * 10, b"\x00", b"\x0f"])
def test_malformed_protobuf_is_rejected(raw):
    with pytest.raises(ValueError):
        parse_fields(raw)


def test_response_diagnostics_keeps_numeric_codes_without_response_secrets():
    from douyin_fire.im_protocol import response_diagnostics
    detail = response_diagnostics(
        b'{"ret":-1,"errno":42,"message":"private-chat","token":"private-token"}',
        http_status=200,
    )
    assert "ret=-1" in detail and "errno=42" in detail
    assert "private" not in detail and "token" not in detail


def test_safe_transport_reason_never_exposes_error_urls_or_tokens():
    from douyin_fire.im_protocol import safe_transport_reason
    assert safe_transport_reason(RuntimeError(
        "net::ERR_CONNECTION_RESET at https://example.com?token=secret"
    )) == "err_connection_reset"
    assert safe_transport_reason(RuntimeError("private-token")) == "request_or_decode_failure"