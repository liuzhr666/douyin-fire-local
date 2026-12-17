import json
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest

import prepare_ai_messages
from douyin_fire.config import ConfigError, Friend, project_paths
from douyin_fire.daily_messages import load_daily_messages, validate_daily_messages, write_daily_messages
from douyin_fire.ledger import RECENT_SEND_DAYS, DailyLedger, confirmed_message_hashes
from douyin_fire.messages import fingerprint


DAY = date(2026, 10, 19)
FRIENDS = (Friend("A", True), Friend("B", True), Friend("disabled", False))


def payload():
    return {"date": DAY.isoformat(), "messages": {"A": "今天有啥新鲜事？", "B": "来续个火花，晚饭吃啥？"}}


def test_daily_text_is_individual_and_exactly_date_bound(tmp_path):
    paths = project_paths(tmp_path)
    assert write_daily_messages(paths, DAY, FRIENDS, payload()) is True
    assert load_daily_messages(paths, DAY, FRIENDS) == {
        "A": ("今天有啥新鲜事？",), "B": ("来续个火花，晚饭吃啥？",),
    }
    with pytest.raises(ConfigError, match="missing"):
        load_daily_messages(paths, date(2026, 10, 20), FRIENDS)


def test_repeat_preparation_keeps_existing_daily_text(tmp_path):
    paths = project_paths(tmp_path)
    write_daily_messages(paths, DAY, FRIENDS, payload())
    changed = payload()
    changed["messages"]["A"] = "changed"
    assert write_daily_messages(paths, DAY, FRIENDS, changed) is False
    assert load_daily_messages(paths, DAY, FRIENDS)["A"] == ("今天有啥新鲜事？",)


@pytest.mark.parametrize("data", [
    {"date": "2026-10-18", "messages": {"A": "a", "B": "b"}},
    {"date": DAY.isoformat(), "messages": {"A": "a"}},
    {"date": DAY.isoformat(), "messages": {"A": "a", "B": "b", "disabled": "c"}},
    {"date": DAY.isoformat(), "messages": {"A": "same", "B": "same"}},
    {"date": DAY.isoformat(), "messages": {"A": "", "B": "b"}},
    {"date": DAY.isoformat(), "messages": {"A": " a", "B": "b"}},
    {"date": DAY.isoformat(), "messages": {"A": "a\nb", "B": "b"}},
    {"date": DAY.isoformat(), "messages": {"A": "a" * 61, "B": "b"}},
    {"date": DAY.isoformat(), "messages": {"A": ["a"], "B": "b"}},
])
def test_invalid_or_stale_generation_is_rejected(data):
    with pytest.raises(ConfigError):
        validate_daily_messages(data, DAY, FRIENDS)


def test_missing_and_corrupted_text_never_falls_back_to_fixed_candidates(tmp_path):
    paths = project_paths(tmp_path)
    with pytest.raises(ConfigError, match="no fixed-text fallback"):
        load_daily_messages(paths, DAY, FRIENDS)
    folder = tmp_path / "daily_messages"
    folder.mkdir()
    (folder / f"{DAY}.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ConfigError, match="no fixed-text fallback"):
        load_daily_messages(paths, DAY, FRIENDS)


@pytest.mark.parametrize("hour,minute,day_offset,expected", [
    (20, 25, 0, 0), (20, 30, 0, 2), (20, 31, 0, 2), (20, 25, 1, 2),
])
def test_preparation_command_refuses_late_or_wrong_day(tmp_path, monkeypatch, hour, minute, day_offset, expected):
    class Clock(datetime):
        @classmethod
        def now(cls):
            return datetime(2026, 10, 19 + day_offset, hour, minute).astimezone()

    paths = project_paths(tmp_path)
    monkeypatch.setattr(prepare_ai_messages, "datetime", Clock)
    monkeypatch.setattr(prepare_ai_messages, "project_paths", lambda: paths)
    monkeypatch.setattr(prepare_ai_messages, "load_config",
                        lambda _: SimpleNamespace(ai_daily_messages=True, send_time=time(20, 30), friends=FRIENDS))
    source = tmp_path / "input.json"
    source.write_text(json.dumps(payload()), encoding="utf-8")
    assert prepare_ai_messages.main(["--input", str(source), "--date", DAY.isoformat()]) == expected
    assert (tmp_path / "daily_messages" / f"{DAY}.json").exists() is (expected == 0)


def store_history(paths, day, text, status, *, prepared_text=None):
    ledger = DailyLedger(paths.logs_dir, day)
    ledger.friends["former-contact"] = {"status": status, "message_sha256": fingerprint(text)}
    ledger.flush()
    if prepared_text is not None:
        folder = paths.root / "daily_messages"
        folder.mkdir(exist_ok=True)
        (folder / f"{day}.json").write_text(json.dumps({
            "date": day.isoformat(), "messages": {"former-contact": prepared_text},
        }), encoding="utf-8")


@pytest.mark.parametrize("new_text", ["昨晚的电影真有意思！", "昨天的电影真有意思。"])
def test_recent_confirmed_ai_text_blocks_similar_wording(tmp_path, new_text):
    paths = project_paths(tmp_path)
    sent = "昨晚的电影真有意思？😄"
    day = DAY - timedelta(days=RECENT_SEND_DAYS)
    store_history(paths, day, sent, "success", prepared_text=sent)
    data = payload()
    data["messages"]["A"] = new_text
    with pytest.raises(ConfigError, match="recent confirmed wording"):
        write_daily_messages(paths, DAY, FRIENDS, data)
    assert not (paths.root / "daily_messages" / f"{DAY}.json").exists()


@pytest.mark.parametrize("status,days_ago", [("success", RECENT_SEND_DAYS + 1), ("dry_run", 1), ("unknown", 1)])
def test_old_or_unconfirmed_text_does_not_count_as_sent(tmp_path, status, days_ago):
    paths = project_paths(tmp_path)
    sent = payload()["messages"]["A"]
    store_history(paths, DAY - timedelta(days=days_ago), sent, status, prepared_text=sent)
    assert write_daily_messages(paths, DAY, FRIENDS, payload()) is True


def test_recent_hash_still_blocks_exact_repeat_without_historical_text(tmp_path):
    paths = project_paths(tmp_path)
    sent = payload()["messages"]["A"]
    store_history(paths, DAY - timedelta(days=1), sent, "success", prepared_text="Not the sent text")
    with pytest.raises(ConfigError, match="recent confirmed wording"):
        write_daily_messages(paths, DAY, FRIENDS, payload())


def test_unreadable_recent_ledger_does_not_silently_allow_repeat(tmp_path):
    paths = project_paths(tmp_path)
    paths.logs_dir.mkdir()
    (paths.logs_dir / f"{DAY - timedelta(days=1)}.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ConfigError, match="unreadable ledger"):
        write_daily_messages(paths, DAY, FRIENDS, payload())


@pytest.mark.parametrize("status,invalid", [
    ("success", {"message_sha256": None}),
    ("unknown", {"confirmed_message_sha256s": "not a list"}),
    ("failed_pre_send", {"confirmed_message_sha256s": ["not a fingerprint"]}),
])
def test_invalid_confirmed_fingerprint_blocks_new_preparation(tmp_path, status, invalid):
    paths = project_paths(tmp_path)
    ledger = DailyLedger(paths.logs_dir, DAY - timedelta(days=1))
    ledger.friends["A"] = {"status": status, **invalid}
    ledger.flush()
    with pytest.raises(ConfigError, match="invalid confirmed fingerprint"):
        write_daily_messages(paths, DAY, FRIENDS, payload())


def test_legacy_missing_and_unconfirmed_invalid_fingerprints_do_not_block(tmp_path):
    paths = project_paths(tmp_path)
    ledger = DailyLedger(paths.logs_dir, DAY - timedelta(days=1))
    ledger.friends["A"] = {"status": "success"}
    ledger.friends["B"] = {"status": "unknown", "message_sha256": None}
    ledger.flush()
    assert write_daily_messages(paths, DAY, FRIENDS, payload()) is True


def test_confirmed_fixed_text_can_be_recovered_by_hash(tmp_path):
    paths = project_paths(tmp_path)
    sent = "ＨＥＬＬＯ，周末愉快！"
    paths.messages_file.write_text(json.dumps({"messages": [sent]}), encoding="utf-8")
    store_history(paths, DAY - timedelta(days=1), sent, "success")
    data = payload()
    data["messages"]["A"] = "hello 周末愉快。"
    with pytest.raises(ConfigError, match="recent confirmed wording"):
        write_daily_messages(paths, DAY, FRIENDS, data)


def test_same_batch_needs_distinct_wording(tmp_path):
    paths = project_paths(tmp_path)
    data = payload()
    data["messages"]["B"] = "今天，有啥新鲜事！"
    with pytest.raises(ConfigError, match="Today's AI messages are too similar"):
        write_daily_messages(paths, DAY, FRIENDS, data)


def test_later_unconfirmed_send_does_not_overwrite_confirmed_history(tmp_path):
    paths = project_paths(tmp_path)
    first = fingerprint("first legacy confirmed message")
    second = fingerprint("second confirmed message")
    third = fingerprint("third unconfirmed message")
    ledger = DailyLedger(paths.logs_dir, DAY)
    ledger.friends["A"] = {"status": "success", "message_sha256": first}
    ledger.flush()
    ledger.mark_sending("A", remark="A", message_index=0, message_sha256=second, allow_repeat=True)
    ledger.mark_success("A")
    ledger.mark_sending("A", remark="A", message_index=0, message_sha256=third, allow_repeat=True)
    ledger.mark_unknown("A", error_type="TimeoutError", screenshot=None)
    reloaded = DailyLedger(paths.logs_dir, DAY)
    assert confirmed_message_hashes(reloaded.entry("A")) == (first, second)
