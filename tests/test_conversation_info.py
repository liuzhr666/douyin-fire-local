import pytest

from douyin_fire.conversation_info import parse_conversation, select_conversation
from douyin_fire.im_protocol import encode_fields


def test_decode_read_positions_without_decoding_or_saving_chat_content():
    blob = encode_fields({
        1: [(2, b"0:1:2")], 2: [(0, 123)], 3: [(0, 1)], 4: [(2, b"ticket")],
        6: [(2, encode_fields({1: [
            (2, encode_fields({1: [(0, 1)]})), (2, encode_fields({1: [(0, 2)]})),
        ]}))],
        10: [(0, 10)],
        51: [(2, encode_fields({5: [(0, 100)], 14: [(0, 102)], 16: [(0, 9)]}))],
    })
    c = parse_conversation(blob)
    assert c["participants"] == {"1", "2"}
    assert c["ticket"] == "ticket" and c["unread_count"] == 1
    assert c["read_state"] == (100, 102, 9) and c["read_fields"] == (5, 14, 16)


@pytest.mark.parametrize(("ids", "uids", "participants", "kind"), [
    ([], ["2"], {"1", "2"}, 1),
    (["a", "b"], ["2"], {"1", "2"}, 1),
    (["a"], ["3"], {"1", "2"}, 1),
    (["a"], ["2"], {"3", "2"}, 1),
    (["a"], ["2"], {"1", "2", "3"}, 1),
    (["a"], ["2"], {"1", "2"}, 2),
])
def test_ambiguous_or_unverified_identity_is_refused(ids, uids, participants, kind):
    c = {"id": "a", "shortId": 123, "type": kind, "participants": participants}
    with pytest.raises(ValueError):
        select_conversation({"ids": ids, "uids": uids}, {"a": c, "b": c}, "1")


def test_unique_search_conversation_with_self_and_one_opponent():
    c = {"id": "a", "shortId": 123, "type": 1, "participants": {"1", "2"}}
    assert select_conversation({"ids": ["a"], "uids": []}, {"a": c}, "1") is c