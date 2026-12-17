from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .ledger import DailyLedger, LedgerError


@dataclass(frozen=True)
class HealthResult:
    status: str
    message: str


def scheduled_run_day(*, now: datetime, send_time: time) -> date:
    """Return the calendar day whose scheduled run a health check should inspect."""
    local_now = now.astimezone()
    if local_now.time() < send_time:
        return local_now.date() - timedelta(days=1)
    return local_now.date()


class RunState:
    def __init__(self, logs_dir: Path) -> None:
        self.path = logs_dir / "run-state.json"

    def start(self, local_day: date, *, dry_run: bool = False) -> None:
        self._write({"date": local_day.isoformat(), "started_at": _timestamp(), "finished_at": None, "summary": None, "health_notified": False, "dry_run": dry_run})

    def finish(self, summary: str) -> None:
        state = self._load() or {}
        state["finished_at"] = _timestamp()
        state["summary"] = summary
        self._write(state)

    def check(
        self,
        *,
        local_day: date,
        send_time: time,
        grace_minutes: int,
        expected_contacts: tuple[str, ...] | None = None,
        dry_run: bool = False,
    ) -> HealthResult:
        state = self._load()
        if not state or state.get("date") != local_day.isoformat() or not state.get("started_at"):
            return HealthResult("missed", "该计划日没有可核实的任务启动记录。可能未触发、初始化失败或状态文件缺失或损坏；本次检查不会触发发送。")
        if not state.get("finished_at"):
            return HealthResult("unfinished", "计划任务在该计划日启动后未完成。请检查 app.log、Chrome 和登录状态。")
        if _summary_needs_attention(state.get("summary")):
            return HealthResult("attention", "计划任务已运行，但发送结果异常或运行摘要无法核实。请查看 app.log、截图和 Chat。")
        if expected_contacts is not None:
            try:
                ledger = DailyLedger(self.path.parent, local_day)
            except (LedgerError, OSError, UnicodeError):
                return HealthResult("ledger_error", "该计划日的发送账本损坏或无法读取，不能确认发送成功。请检查日志和 Chat。")
            is_dry_run = state.get("dry_run", dry_run)
            allowed = {"success", "dry_run"} if is_dry_run else {"success"}
            labels = {
                None: "没有运行记录",
                "dry_run": "仅演练，未发送",
                "failed_pre_send": "发送前失败",
                "rejected": "服务端拒绝发送",
                "sending": "发送确认前中断，可能已发送",
                "unknown": "结果不确定，可能已发送",
                "resend_authorized": "已授权但尚未完成重发",
            }
            problems = [
                f"{identity}：{labels.get(ledger.status(identity), '未确认成功')}"
                for identity in expected_contacts
                if ledger.status(identity) not in allowed
            ]
            if problems:
                return HealthResult("attention", "；".join(problems) + "。请人工检查。")
            if is_dry_run:
                return HealthResult("healthy", "计划任务在该计划日已完成演练，未发送消息。")
        return HealthResult("healthy", "计划任务在该计划日已完成。")

    def mark_health_notified(self, local_day: date | None = None) -> None:
        state = self._load()
        if local_day is not None and (not state or state.get("date") != local_day.isoformat()):
            state = {"date": local_day.isoformat()}
        if state:
            state["health_notified"] = True
            self._write(state)

    def health_notified(self, local_day: date) -> bool:
        state = self._load()
        return bool(state and state.get("date") == local_day.isoformat() and state.get("health_notified"))

    def _load(self) -> dict[str, Any] | None:
        try:
            with self.path.open("r", encoding="utf-8") as file:
                value = json.load(file)
        except FileNotFoundError:
            return None
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, dict) else None

    def _write(self, state: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as file:
            json.dump(state, file, ensure_ascii=False, indent=2, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.path)


def _timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _summary_needs_attention(summary: object) -> bool:
    if not isinstance(summary, str) or not re.fullmatch(
        r"confirmed:[0-9]+ dry-run:[0-9]+ failed:[0-9]+ unknown:[0-9]+ skipped:[0-9]+", summary
    ):
        return True
    return any(re.search(rf"(?:^|\s){status}:[1-9]\d*(?:\s|$)", summary) for status in ("failed", "unknown"))
