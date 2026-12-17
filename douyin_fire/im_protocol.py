"""Small codec for the text-send schema observed in Douyin's web IM SDK.

Authentication and conversation tickets are supplied in memory by the signed-in
web client. This module never reads or writes browser credentials.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .douyin_chat import SendRejectedError, SendUncertainError


Fields = dict[int, list[tuple[int, Any]]]
MAX_RESPONSE_BYTES = 2_000_000


def parse_fields(data: bytes) -> Fields:
    position = 0
    result: Fields = {}

    def varint() -> int:
        nonlocal position
        value = 0
        for shift in range(0, 70, 7):
            if position >= len(data):
                raise ValueError("Truncated protobuf varint")
            byte = data[position]
            position += 1
            if shift == 63 and byte > 1:
                raise ValueError("Protobuf varint overflow")
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("Invalid protobuf varint")

    while position < len(data):
        tag = varint()
        number, wire = tag >> 3, tag & 7
        if not 0 < number < (1 << 29):
            raise ValueError("Invalid protobuf field number")
        if wire == 0:
            value = varint()
        elif wire in (1, 2, 5):
            length = varint() if wire == 2 else (8 if wire == 1 else 4)
            if length > len(data) - position:
                raise ValueError("Truncated protobuf field")
            value = data[position:position + length]
            position += length
        else:
            raise ValueError("Unsupported protobuf wire type")
        result.setdefault(number, []).append((wire, value))
    return result


def first(data: Fields, number: int, default: Any = None) -> Any:
    return data.get(number, [(None, default)])[0][1]


def encode_fields(data: Fields) -> bytes:
    def varint(value: int) -> bytes:
        if not isinstance(value, int) or not 0 <= value < (1 << 64):
            raise ValueError("Protobuf integer out of range")
        output = bytearray()
        while value > 127:
            output.append((value & 127) | 128)
            value >>= 7
        output.append(value)
        return bytes(output)

    output = bytearray()
    for number, values in data.items():
        for wire, value in values:
            output.extend(varint((number << 3) | wire))
            if wire == 0:
                output.extend(varint(value))
            elif wire in (1, 2, 5):
                if wire == 2:
                    output.extend(varint(len(value)))
                output.extend(value)
            else:
                raise ValueError("Unsupported protobuf wire type")
    return bytes(output)


def build_text_request(envelope: Fields, conversation: dict[str, Any], text: str, client_id: str) -> tuple[bytes, int]:
    sequence = first(envelope, 2)
    if not isinstance(sequence, int):
        raise ValueError("Authenticated request sequence missing")
    sequence += 10000
    content = json.dumps(
        {"aweType": 700, "type": 0, "text": text, "richTextInfos": []},
        ensure_ascii=False, separators=(",", ":"),
    )
    message: Fields = {
        1: [(2, conversation["id"].encode("utf-8"))],
        2: [(0, 1)],
        3: [(0, int(conversation["shortId"]))],
        4: [(2, content.encode("utf-8"))],
        6: [(0, 7)],
        7: [(2, conversation["ticket"].encode("utf-8"))],
        8: [(2, client_id.encode("ascii"))],
    }
    request = dict(envelope)
    request[1] = [(0, 100)]
    request[2] = [(0, sequence)]
    request[6] = [(0, conversation.get("inboxType") or 0)]
    request[8] = [(2, encode_fields({100: [(2, encode_fields(message))]}))]
    return encode_fields(request), sequence


@dataclass(frozen=True)
class SendReceipt:
    server_message_id: str
    client_message_id: str


def response_diagnostics(raw: bytes, *, http_status: int) -> str:
    """Describe transport failures without retaining response content or credentials."""
    context = f"http_status={http_status}; response_bytes={len(raw)}"
    if raw.lstrip().startswith((b"{", b"[")):
        codes = []
        if len(raw) <= MAX_RESPONSE_BYTES:
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    codes = [
                        f"{key}={data[key]}" for key in
                        ("code", "status_code", "error_code", "status", "ret", "errno")
                        if type(data.get(key)) is int
                    ]
            except (ValueError, UnicodeError):
                pass
        return f"format=json; {'; '.join(codes) or 'numeric_error_code=missing'}; {context}"
    if raw.lstrip().startswith(b"<"):
        return f"format=html_or_xml; {context}"
    return f"format=protobuf_or_binary; {context}"


def safe_transport_reason(error: Exception) -> str:
    """Keep only known network categories from third-party exception messages."""
    detail = str(error).lower()
    if "timeout" in detail or "timed out" in detail:
        return "timeout"
    if "failed to fetch" in detail:
        return "fetch_failed"
    for reason in ("err_proxy_connection_failed", "err_tunnel_connection_failed",
                   "err_connection_reset", "err_connection_closed", "err_connection_refused",
                   "err_name_not_resolved", "err_internet_disconnected",
                   "err_http2_protocol_error", "err_timed_out", "err_aborted", "err_failed"):
        if reason in detail:
            return reason
    return "request_or_decode_failure"


def parse_send_response(raw: bytes, *, http_status: int, sequence: int, client_id: str) -> SendReceipt:
    """Only a correlated success with both message IDs proves acceptance."""
    context = f"http_status={http_status}; response_bytes={len(raw)}"
    if not 200 <= http_status < 300:
        raise SendUncertainError(f"IM response HTTP failure; {context}")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise SendUncertainError(f"IM response exceeds limit; {context}")
    if raw.lstrip().startswith((b"{", b"[")):
        code = None
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                code = next((data[k] for k in ("code", "status_code", "error_code")
                             if isinstance(data.get(k), int)), None)
        except (ValueError, UnicodeError):
            pass
        raise SendUncertainError(
            f"IM response format=json; response_code={code}; "
            f"{response_diagnostics(raw, http_status=http_status)}"
        )
    if raw.lstrip().startswith(b"<"):
        raise SendUncertainError(f"IM response format=html_or_xml; {context}")
    try:
        outer = parse_fields(raw)
        if first(outer, 1) != 100 or first(outer, 2) != sequence:
            raise ValueError("Response command/sequence mismatch")
        status = first(outer, 3, 0)
        if not isinstance(status, int):
            raise ValueError("Protocol status is not an integer")
        if status != 0:
            raise SendRejectedError(f"IM protocol_status={status}")
        body_blob = first(parse_fields(first(outer, 6, b"")), 100)
        if body_blob is None:
            raise ValueError("Send response body missing")
        body = parse_fields(body_blob)
        send_status, check_code = first(body, 3, 0), first(body, 5, 0)
        if not isinstance(send_status, int) or not isinstance(check_code, int):
            raise ValueError("Send/check status is not an integer")
        if send_status != 0:
            raise SendRejectedError(f"IM send_status={send_status}; check_code={check_code}")
        echoed_id = first(body, 4, b"").decode("ascii")
        if echoed_id != client_id:
            raise ValueError("Response client message ID mismatch")
        server_id = first(body, 1, 0)
        if not isinstance(server_id, int) or server_id <= 0:
            raise ValueError("Server message ID missing")
        return SendReceipt(str(server_id), client_id)
    except (ValueError, TypeError, AttributeError) as error:
        raise SendUncertainError(f"IM protobuf response invalid: {error}; {context}") from error