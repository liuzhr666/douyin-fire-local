"""Match an uncertain send to authenticated history; absence never permits resend."""
from __future__ import annotations

import hashlib
import json

from .im_protocol import SendReceipt, first, parse_fields


def find_send_receipt(
    initial_body: bytes, *, conversation_id: str, own_uid: str,
    client_id: str, message_sha256: str,
) -> SendReceipt | None:
    matches: set[str] = set()
    for _, group_blob in parse_fields(initial_body).get(1, []):
        group = parse_fields(group_blob)
        conversation = parse_fields(first(group, 1, b""))
        if first(conversation, 1, b"").decode("utf-8") != conversation_id:
            continue
        for _, message_blob in group.get(2, []):
            message = parse_fields(message_blob)
            if (first(message, 1, b"").decode("utf-8") != conversation_id
                    or str(first(message, 7)) != own_uid or first(message, 6) != 7
                    or first(message, 12, 0) != 0):
                continue
            extensions = [
                parse_fields(blob) for _, blob in message.get(9, [])
            ]
            client_ids = [
                first(item, 2, b"").decode("utf-8") for item in extensions
                if first(item, 1) == b"s:client_message_id"
            ]
            if client_ids != [client_id]:
                continue
            try:
                text = json.loads(first(message, 8, b"")).get("text")
            except (ValueError, AttributeError, UnicodeError):
                continue
            if (not isinstance(text, str)
                    or hashlib.sha256(text.encode("utf-8")).hexdigest() != message_sha256):
                continue
            server_id = first(message, 3)
            if type(server_id) is int and server_id > 0:
                matches.add(str(server_id))
    if len(matches) > 1:
        raise ValueError("Multiple server messages match one client message ID")
    return SendReceipt(matches.pop(), client_id) if matches else None