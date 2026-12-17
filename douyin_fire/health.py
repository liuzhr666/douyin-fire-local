"""Read local health evidence without opening Chrome or sending messages."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from .config import AppPaths, load_config, load_messages
from .daily_messages import daily_messages_path, load_daily_messages
from .ledger import LOCAL_MESSAGE_DAYS, RECENT_SEND_DAYS
from .locking import RunAlreadyActiveError, SingleRunLock


LOG_WINDOW_DAYS = 30
DEFAULT_RETENTION_DAYS = 30
TASK_NAMES = ("DouyinFireLocal", "DouyinFireLocal-HealthCheck")
LOG_HEADER = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"(DEBUG|INFO|WARNING|ERROR|CRITICAL) (.*)"
)
ROTATED_LOG = re.compile(r"app\.log\.[1-9]\d*")
DAILY_LEDGER = re.compile(r"(\d{4}-\d{2}-\d{2})\.json")
SCREENSHOT = re.compile(r"(\d{4}-\d{2}-\d{2})_contact_[a-f0-9]{10}_[A-Za-z0-9_-]+\.png")
LocalFile = tuple[Path, os.stat_result]


def _task_status() -> dict:
    if os.name != "nt":
        return {"status": "unsupported", "tasks": {}}
    # The in-box ScheduledTasks module is available to Windows PowerShell.
    command = (
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "@(Get-ScheduledTask -TaskPath '\\' | Where-Object { "
        "$_.TaskName -in @('DouyinFireLocal','DouyinFireLocal-HealthCheck') } | "
        "ForEach-Object { @{name=$_.TaskName; state=[string]$_.State} }) | "
        "ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, check=True, timeout=10, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        output = json.loads(result.stdout.lstrip("\ufeff")) if result.stdout.strip() else []
        if isinstance(output, dict):
            output = [output]
        states = {item["name"]: item["state"] for item in output}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as error:
        return {"status": "error", "error": type(error).__name__, "tasks": {}}
    return {"status": "checked", "tasks": {name: states.get(name, "not_registered") for name in TASK_NAMES}}


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _scan(directory: Path, errors: list[str]) -> Iterator[LocalFile]:
    """Yield regular files without following symlinks or Windows junctions."""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        errors.append(f"{directory.name}: {type(error).__name__}")
        return
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        errors.append(f"{directory.name}: expected a local directory")
        return
    pending = [directory]
    while pending:
        current = pending.pop()
        try:
            for child in current.iterdir():
                try:
                    info = child.lstat()
                except FileNotFoundError:
                    continue
                except OSError as error:
                    errors.append(f"{directory.name}: {type(error).__name__}")
                    continue
                if _is_link(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(child)
                elif stat.S_ISREG(info.st_mode):
                    yield child, info
        except OSError as error:
            errors.append(f"{directory.name}: {type(error).__name__}")


def _log_health(files: list[LocalFile], now: datetime, errors: list[str]) -> tuple[dict, dict | None]:
    start = (now.date() - timedelta(days=LOG_WINDOW_DAYS - 1)).isoformat()
    end = now.strftime("%Y-%m-%d %H:%M:%S,%f")[:23]
    records = error_records = warnings = 0
    evidence = None
    for path, _ in files:
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    match = LOG_HEADER.match(line)
                    if not match:
                        continue
                    timestamp, level, message = match.groups()
                    if not start <= timestamp <= end:
                        continue
                    records += 1
                    error_records += level in {"ERROR", "CRITICAL"}
                    warnings += level == "WARNING"
                    if ("LoginExpiredError" in message
                            or "reason=抖音登录未恢复" in message):
                        state = "last_reported_expired"
                    elif (message.startswith("Verified one message send for ")
                          or (message.startswith("Confirmed ") and message.endswith(" in authenticated server history."))):
                        state = "last_observed_authenticated"
                    else:
                        continue
                    if evidence is None or timestamp > evidence["at"]:
                        evidence = {"at": timestamp, "status": state}
        except OSError as error:
            errors.append(f"{path.name}: {type(error).__name__}")
    return {
        "window_days": LOG_WINDOW_DAYS, "records": records, "error_records": error_records,
        "warnings": warnings, "error_rate": error_records / records if records else None,
    }, evidence


def _expired(name: str, kind: str, info: os.stat_result, cutoff: datetime, now: datetime) -> bool:
    if info.st_mtime >= cutoff.timestamp():
        return False
    if kind == "logs" and ROTATED_LOG.fullmatch(name):
        return True
    boundary = cutoff.date()
    if kind == "logs":
        match = DAILY_LEDGER.fullmatch(name)
        boundary = min(boundary, now.date() - timedelta(days=max(RECENT_SEND_DAYS, LOCAL_MESSAGE_DAYS)))
    else:
        match = SCREENSHOT.fullmatch(name)
    if not match:
        return False
    try:
        file_day = date.fromisoformat(match[1])
    except ValueError:
        return False
    # Keep the entire boundary day, including today's delivery ledger.
    return file_day < boundary


def _storage(
    directory: Path, files: list[LocalFile], cutoff: datetime, now: datetime,
) -> tuple[dict, list[LocalFile]]:
    candidates = [(path, info) for path, info in files if path.parent == directory
                  and _expired(path.name, directory.name, info, cutoff, now)]
    return {
        "files": len(files), "bytes": sum(info.st_size for _, info in files),
        "old_files": len(candidates), "old_bytes": sum(info.st_size for _, info in candidates),
        "removed_files": 0, "removed_bytes": 0,
    }, candidates


def _cleanup(groups: tuple[tuple[dict, list[LocalFile]], ...], errors: list[str]) -> None:
    for summary, candidates in groups:
        for path, previous in candidates:
            try:
                parent = path.parent.lstat()
                if _is_link(parent) or not stat.S_ISDIR(parent.st_mode):
                    errors.append(f"{path.parent.name}: not a local directory during cleanup")
                    break
                current = path.lstat()
                if (_is_link(current) or not stat.S_ISREG(current.st_mode)
                        or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
                        != (previous.st_dev, previous.st_ino, previous.st_size, previous.st_mtime_ns)):
                    errors.append(f"{path.name}: changed during cleanup")
                    continue
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                errors.append(f"{path.name}: {type(error).__name__}")
            else:
                summary["removed_files"] += 1
                summary["removed_bytes"] += previous.st_size


def check_health(
    paths: AppPaths, *, retention_days: int | None = None, dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    if retention_days is not None and not 1 <= retention_days <= 36500:
        raise ValueError("retention_days must be between 1 and 36500")
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    age_days = retention_days or DEFAULT_RETENTION_DAYS
    cutoff = (now.astimezone(timezone.utc) - timedelta(days=age_days)).astimezone(now.tzinfo)
    errors: list[str] = []
    warnings: list[str] = []
    try:
        config = load_config(paths)
        if config.ai_daily_messages:
            if daily_messages_path(paths, now.date()).exists() or now.time() >= config.send_time:
                load_daily_messages(paths, now.date(), config.friends)
            else:
                warnings.append("Today's AI messages have not been prepared yet")
        else:
            load_messages(paths)
    except (OSError, ValueError) as error:
        config_status = "invalid"
        errors.append(f"configuration: {error}")
    else:
        config_status = "valid"
        if not any(friend.enabled for friend in config.friends):
            warnings.append("No contacts are enabled")

    tasks = _task_status()
    if tasks["status"] == "error":
        errors.append(f"Task Scheduler query failed: {tasks['error']}")
    elif tasks["tasks"].get(TASK_NAMES[0]) in {"not_registered", "Disabled"}:
        warnings.append("DouyinFireLocal is not registered or is disabled")

    log_files = list(_scan(paths.logs_dir, errors))
    screenshot_files = list(_scan(paths.screenshots_dir, errors))
    log_stats, evidence = _log_health(
        [(path, info) for path, info in log_files if path.parent == paths.logs_dir
         and (path.name == "app.log" or ROTATED_LOG.fullmatch(path.name))],
        now, errors,
    )
    try:
        profile = paths.profile_dir.lstat()
        profile_present = stat.S_ISDIR(profile.st_mode) and not _is_link(profile)
    except FileNotFoundError:
        profile_present = False
    except OSError as error:
        errors.append(f"profile: {type(error).__name__}")
        profile_present = False
    login = {
        "profile_present": profile_present,
        "current_status": "unverified_offline",
        "latest_log_evidence": evidence,
    }
    if not profile_present:
        warnings.append("Local Chrome profile is missing or is not a local directory")
    if evidence and evidence["status"] == "last_reported_expired":
        warnings.append("Latest login evidence in the logs reports an expired session")

    logs = _storage(paths.logs_dir, log_files, cutoff, now)
    screenshots = _storage(paths.screenshots_dir, screenshot_files, cutoff, now)
    if retention_days is not None and not dry_run and (logs[1] or screenshots[1]) and not errors:
        try:
            try:
                lock = paths.lock_file.lstat()
            except FileNotFoundError:
                pass
            else:
                if _is_link(lock) or not stat.S_ISREG(lock.st_mode):
                    raise OSError("Expected a local lock file")
            with SingleRunLock(paths.lock_file):
                _cleanup((logs, screenshots), errors)
        except (RunAlreadyActiveError, OSError) as error:
            errors.append(f"Cleanup could not acquire the run lock: {type(error).__name__}")
    return {
        "ok": not errors, "configuration": config_status, "scheduled_tasks": tasks,
        "login": login, "log_statistics": log_stats,
        "storage": {"age_days": age_days, "logs": logs[0], "screenshots": screenshots[0]},
        "cleanup": {"retention_days": retention_days, "dry_run": dry_run},
        "errors": errors, "warnings": warnings,
    }
