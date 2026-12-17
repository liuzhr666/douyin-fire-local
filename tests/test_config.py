from __future__ import annotations

import json
from pathlib import Path

import pytest

from douyin_fire.config import (
    MAX_RETRY_COUNT,
    MAX_RETRY_INTERVAL_SECONDS,
    MAX_SCHEDULE_GRACE_MINUTES,
    MAX_WAIT_BETWEEN_FRIENDS_SECONDS,
    ConfigError,
    load_config,
    load_messages,
    project_paths,
)


def _write_project(root: Path, config: dict[str, object], messages: dict[str, object]) -> None:
    (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (root / "messages.json").write_text(json.dumps(messages), encoding="utf-8")


def _base_config(friends: list[dict[str, object]]) -> dict[str, object]:
    return {
        "send_time": "20:30",
        "dry_run": True,
        "headless": False,
        "wait_between_friends": 5,
        "retry_count": 2,
        "retry_interval": 30,
        "schedule_grace_minutes": 10,
        "friends": friends,
    }


def test_loads_safe_config_and_messages(tmp_path: Path) -> None:
    _write_project(tmp_path, _base_config([{"remark": "固定备注A", "enabled": True}]), {"messages": ["🔥"]})

    config = load_config(project_paths(tmp_path))

    assert config.send_time.hour == 20
    assert config.friends[0].remark == "固定备注A"
    assert config.friends[0].identity_key == "固定备注A"
    assert load_messages(project_paths(tmp_path)) == ("🔥",)


def test_accepts_headless_config(tmp_path: Path) -> None:
    config = _base_config([{"remark": "固定备注A", "enabled": True}])
    config["headless"] = True
    _write_project(tmp_path, config, {"messages": ["🔥"]})

    assert load_config(project_paths(tmp_path)).headless is True


def test_ai_daily_messages_is_explicit_and_boolean(tmp_path: Path) -> None:
    config = _base_config([{"remark": "固定备注A", "enabled": True}])
    _write_project(tmp_path, config, {"messages": ["old"]})
    assert load_config(project_paths(tmp_path)).ai_daily_messages is False
    config["ai_daily_messages"] = True
    _write_project(tmp_path, config, {"messages": ["old"]})
    assert load_config(project_paths(tmp_path)).ai_daily_messages is True
    config["ai_daily_messages"] = "true"
    _write_project(tmp_path, config, {"messages": ["old"]})
    with pytest.raises(ConfigError, match="ai_daily_messages"):
        load_config(project_paths(tmp_path))


def test_always_send_is_explicit_and_boolean(tmp_path: Path) -> None:
    config = _base_config([{"remark": "固定备注A", "enabled": True}])
    _write_project(tmp_path, config, {"messages": ["old"]})
    assert load_config(project_paths(tmp_path)).always_send is False
    config["always_send"] = True
    _write_project(tmp_path, config, {"messages": ["old"]})
    assert load_config(project_paths(tmp_path)).always_send is True
    config["always_send"] = "true"
    _write_project(tmp_path, config, {"messages": ["old"]})
    with pytest.raises(ConfigError, match="always_send"):
        load_config(project_paths(tmp_path))


@pytest.mark.parametrize("remark", ["", " 固定备注A", "固定备注A "])
def test_rejects_invalid_remark(tmp_path: Path, remark: str) -> None:
    _write_project(tmp_path, _base_config([{"remark": remark, "enabled": True}]), {"messages": ["🔥"]})

    with pytest.raises(ConfigError, match="remark"):
        load_config(project_paths(tmp_path))


def test_rejects_duplicate_remarks(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        _base_config([{"remark": "固定备注A", "enabled": True}, {"remark": "固定备注A", "enabled": True}]),
        {"messages": ["🔥"]},
    )

    with pytest.raises(ConfigError, match="remarks"):
        load_config(project_paths(tmp_path))


def test_accepts_numeric_upper_boundaries(tmp_path: Path) -> None:
    config = _base_config([{"remark": "固定备注A", "enabled": True}])
    config.update(
        {
            "retry_count": MAX_RETRY_COUNT,
            "retry_interval": MAX_RETRY_INTERVAL_SECONDS,
            "wait_between_friends": MAX_WAIT_BETWEEN_FRIENDS_SECONDS,
            "schedule_grace_minutes": MAX_SCHEDULE_GRACE_MINUTES,
        }
    )
    _write_project(tmp_path, config, {"messages": ["🔥"]})

    loaded = load_config(project_paths(tmp_path))

    assert loaded.retry_count == MAX_RETRY_COUNT
    assert loaded.retry_interval == MAX_RETRY_INTERVAL_SECONDS
    assert loaded.wait_between_friends == MAX_WAIT_BETWEEN_FRIENDS_SECONDS
    assert loaded.schedule_grace_minutes == MAX_SCHEDULE_GRACE_MINUTES


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("retry_count", MAX_RETRY_COUNT + 1),
        ("retry_interval", MAX_RETRY_INTERVAL_SECONDS + 1),
        ("wait_between_friends", MAX_WAIT_BETWEEN_FRIENDS_SECONDS + 1),
        ("schedule_grace_minutes", MAX_SCHEDULE_GRACE_MINUTES + 1),
        ("retry_count", True),
        ("retry_interval", False),
        ("wait_between_friends", True),
        ("schedule_grace_minutes", False),
        ("retry_count", float("nan")),
        ("retry_interval", float("inf")),
        ("wait_between_friends", float("-inf")),
        ("schedule_grace_minutes", float("nan")),
        ("retry_count", 1.5),
        ("schedule_grace_minutes", 10.5),
        ("retry_interval", 10**100),
    ],
)
def test_rejects_unsafe_numeric_values(tmp_path: Path, field: str, value: object) -> None:
    config = _base_config([{"remark": "固定备注A", "enabled": True}])
    config[field] = value
    _write_project(tmp_path, config, {"messages": ["🔥"]})

    with pytest.raises(ConfigError, match=field):
        load_config(project_paths(tmp_path))
