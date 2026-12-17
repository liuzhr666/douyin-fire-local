"""Install generated texts for today. This command cannot send messages."""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from pathlib import Path

from douyin_fire.config import ConfigError, load_config, project_paths
from douyin_fire.daily_messages import daily_messages_path, write_daily_messages
from douyin_fire.ledger import RECENT_SEND_DAYS
from douyin_fire.locking import RunAlreadyActiveError, SingleRunLock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate today's generated text against recent confirmed sends; never send.")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--date", required=True)
    args = parser.parse_args(argv)
    paths = project_paths()
    try:
        now = datetime.now().astimezone()
        local_day = date.fromisoformat(args.date)
        if local_day != now.date():
            raise ConfigError("Refusing AI text for a different local date")
        config = load_config(paths)
        if not config.ai_daily_messages:
            raise ConfigError("ai_daily_messages is not enabled")
        if now.time().replace(tzinfo=None) >= config.send_time:
            raise ConfigError("AI preparation missed send_time; no late catch-up")
        data = json.loads(args.input.read_text(encoding="utf-8"))
        with SingleRunLock(paths.lock_file):
            created = write_daily_messages(paths, local_day, config.friends, data)
        print(json.dumps({
            "ok": True, "date": local_day.isoformat(), "created": created,
            "contacts": sum(friend.enabled for friend in config.friends),
            "recent_confirmed_days": RECENT_SEND_DAYS,
            "path": str(daily_messages_path(paths, local_day)),
            "message_sent": False,
        }, ensure_ascii=True))
        return 0
    except (ConfigError, RunAlreadyActiveError, OSError, ValueError, UnicodeError) as error:
        print(json.dumps({"ok": False, "error_type": type(error).__name__,
                          "error": str(error)[:240], "message_sent": False}, ensure_ascii=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
