from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, time as local_time
from pathlib import Path

from .artifacts import configure_logging, safe_contact_id
from .config import ConfigError, project_paths, load_config, load_messages
from .daily_messages import load_daily_messages
from .douyin_chat import DouyinChatClient
from .health import check_health
from .ledger import DailyLedger
from .locking import RunAlreadyActiveError, SingleRunLock
from .notifications import WindowsNotifier
from .orchestrator import ContactOutcome, FireOrchestrator, RunSummary, default_client_factory
from .run_state import RunState, scheduled_run_day
from .scheduler import ScheduleMissedError, plan_wait, scheduled_deadline, verify_wait_target

EXIT_SEND_FAILED = 5
EXIT_SEND_UNCERTAIN = 6
EXIT_HEALTH_FAILED = 7


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local, single-account Douyin Chat helper. Defaults to dry-run unless both config.json and --send opt into live sends."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run immediately without considering send_time (default).")
    mode.add_argument("--wait", action="store_true", help="Wait for today's configured send_time, then run once.")
    mode.add_argument("--login", action="store_true", help="Open the dedicated Chrome profile for manual QR login only.")
    mode.add_argument("--check-scheduled-health", action="store_true", help="Check the local heartbeat for today's scheduled task without opening Chrome.")
    mode.add_argument("--health-check", action="store_true", help="Inspect local configuration, task, history and storage without opening Chrome.")
    parser.add_argument("--cleanup-days", type=int, metavar="N", help="With --health-check, remove eligible artifacts older than N days. Add --dry-run to preview.")
    parser.add_argument("--send", action="store_true", help="Allow a live send only when config.json also has dry_run set to false.")
    parser.add_argument("--dry-run", action="store_true", help="Force dry-run even if config.json permits live sends.")
    parser.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--test-notification", action="store_true", help="Show a harmless local Windows notification and exit.")
    parser.add_argument("--root", type=Path, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cleanup_days is not None and (not args.health_check or not 1 <= args.cleanup_days <= 36500):
        parser.error("--cleanup-days requires --health-check and a value from 1 to 36500")
    if args.health_check and (args.send or args.scheduled or args.test_notification):
        parser.error("--health-check cannot be combined with --send, --scheduled or --test-notification")
    paths = project_paths(args.root)
    if args.health_check:
        report = check_health(paths, retention_days=args.cleanup_days, dry_run=args.dry_run)
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 0 if report["ok"] else EXIT_HEALTH_FAILED
    logger = configure_logging(paths.logs_dir)
    notifier = WindowsNotifier(logger)

    if args.test_notification:
        notifier.notify("Douyin Fire", "本地通知测试成功。未打开 Chrome，未发送消息。")
        return 0

    if args.login:
        return _login(paths, logger, notifier)

    try:
        config = load_config(paths)
    except ConfigError as error:
        logger.error("Configuration error: %s", error)
        notifier.notify("Douyin Fire 配置错误", f"{error}。请检查 config.json。")
        return 2

    if args.check_scheduled_health:
        try:
            return _check_scheduled_health(paths, config, logger, notifier)
        except Exception as error:
            logger.exception("Scheduled health check could not read or verify the local state.")
            notifier.notify("Douyin Fire 健康检查失败", f"无法核实发送记录（{type(error).__name__}）。具体原因已记录到 app.log；本次检查未发送消息。")
            return EXIT_HEALTH_FAILED

    try:
        messages = () if getattr(config, "ai_daily_messages", False) else load_messages(paths)
    except ConfigError as error:
        logger.error("Message configuration error: %s", error)
        notifier.notify("Douyin Fire 配置错误", f"{error}。请检查 messages.json。")
        return 2

    if args.send and args.dry_run:
        logger.error("--send and --dry-run cannot be used together.")
        notifier.notify("Douyin Fire 参数错误", "--send 不能与 --dry-run 同时使用。")
        return 2

    now = datetime.now().astimezone()
    deadline = None
    if args.scheduled and args.wait:
        try:
            deadline = scheduled_deadline(config, now)
        except ScheduleMissedError as error:
            logger.info("%s", error)
            return 3
    elif args.wait:
        try:
            decision = plan_wait(config, now)
        except ScheduleMissedError as error:
            logger.error("%s", error)
            notifier.notify("Douyin Fire 错过计划时间", "今天不会自动补发。请明天按正常计划处理。")
            return 3
        if decision.delay_seconds:
            logger.info("Waiting %.0f second(s) until %s.", decision.delay_seconds, decision.target.strftime("%H:%M"))
            time.sleep(decision.delay_seconds)
        try:
            now = datetime.now().astimezone()
            verify_wait_target(config, now, decision.target)
        except ScheduleMissedError as error:
            logger.error("%s", error)
            notifier.notify("Douyin Fire 错过计划时间", "电脑恢复或时间变化后超出窗口；今天不会自动补发。")
            return 3

    local_day = now.date()
    if deadline is None:
        # A manual invocation also belongs to exactly one local day's ledger.
        deadline = datetime.combine(local_day, local_time.max).astimezone()
    messages_by_friend = None
    if getattr(config, "ai_daily_messages", False):
        try:
            messages_by_friend = load_daily_messages(paths, local_day, config.friends)
        except ConfigError as error:
            logger.error("Daily AI message configuration error: %s", error)
            notifier.notify("Douyin Fire 今日 AI 文案未就绪", "未找到通过校验的当天文案，本次不发送，也不使用旧文案。请检查 Codex 自动化和 app.log。")
            return 2
    live_send_requested = args.send and not args.dry_run
    if live_send_requested and config.dry_run:
        logger.warning("config.json keeps dry_run=true; no message will be sent.")

    run_state = RunState(paths.logs_dir)
    try:
        with SingleRunLock(paths.lock_file):
            if args.scheduled:
                run_state.start(local_day, dry_run=config.dry_run or not live_send_requested)
            ledger = DailyLedger(paths.logs_dir, local_day)
            orchestrator = FireOrchestrator(
                config=config,
                messages=messages,
                ledger=ledger,
                screenshots_dir=paths.screenshots_dir,
                logger=logger,
                client_factory=default_client_factory(paths.profile_dir, headless=config.headless),
                local_day=local_day,
                live_send_requested=live_send_requested,
                messages_by_friend=messages_by_friend,
                scheduled=args.scheduled,
                send_deadline=deadline,
                on_outcome=lambda outcome: _report_outcome(logger, notifier, outcome),
            )
            logger.info("Starting local run for %s.", local_day.isoformat())
            summary = orchestrator.run()
            logger.info("Local run finished. %s", summary.compact_text())
            if args.scheduled:
                run_state.finish(summary.compact_text())
            if not args.scheduled or any(outcome.status != "skipped" for outcome in summary.outcomes):
                _notify_summary(notifier, summary)
    except ScheduleMissedError as error:
        logger.warning("%s", error)
        notifier.notify("Douyin Fire 运行窗口结束", "已到本次运行的截止时间，未确认的消息请在 Chat 中检查。")
        return 3
    except RunAlreadyActiveError as error:
        logger.warning("%s", error)
        notifier.notify("Douyin Fire 未运行", "已有登录或发送进程正在使用专用 Chrome；本次未发送消息。")
        return 4
    except Exception as error:
        logger.exception("The helper ended unexpectedly before it could complete its run.")
        notifier.notify("Douyin Fire 运行异常", f"程序异常（{type(error).__name__}）。具体原因已记录到 app.log。")
        return 1
    if summary.count("unknown"):
        return EXIT_SEND_UNCERTAIN
    if summary.count("failed_pre_send") or summary.count("rejected"):
        return EXIT_SEND_FAILED
    return 0


def _report_outcome(logger: logging.Logger, notifier: WindowsNotifier, outcome: ContactOutcome) -> None:
    if outcome.status in {"failed_pre_send", "rejected", "unknown"}:
        logger.warning(
            "%s status=%s reason=%s",
            safe_contact_id(outcome.remark),
            outcome.status,
            user_facing_failure_reason(outcome),
        )
    _notify_outcome(notifier, outcome)


def _notify_outcome(notifier: WindowsNotifier, outcome: ContactOutcome) -> None:
    if outcome.status == "success":
        notifier.notify("Douyin Fire 已确认发送", f"{outcome.remark}：服务端已确认发送，消息 ID 校验通过。")
    elif outcome.status == "rejected":
        notifier.notify("Douyin Fire 发送被拒绝", f"{outcome.remark}：{user_facing_failure_reason(outcome)}。今天不会自动重发。")
    elif outcome.status == "failed_pre_send":
        notifier.notify("Douyin Fire 发送前失败", f"{outcome.remark}：{user_facing_failure_reason(outcome)}。请查看 app.log 和截图。")
    elif outcome.status == "unknown":
        notifier.notify("Douyin Fire 发送结果不确定", f"{outcome.remark}：{user_facing_failure_reason(outcome)}。请打开 Chat 核对发送记录。")


def user_facing_failure_reason(outcome: ContactOutcome) -> str:
    """Convert internal error types into a concrete, non-sensitive notification reason."""
    error_type = outcome.error_type or ""
    detail = outcome.error_detail or ""
    if error_type == "LoginExpiredError":
        return "抖音登录未恢复，请运行 login.bat 重新登录"
    if error_type == "SendRejectedError":
        return f"服务端明确拒绝发送（{detail[:120]}）"
    if error_type == "ProtocolPreparationError":
        return f"接口登录校验或请求准备失败，未提交消息（{detail[:120]}）"
    if error_type == "ProtocolSendNotDispatchedError":
        return "消息请求未从浏览器发出"
    if error_type in {"ProtocolAccountMismatchError", "ProtocolSendBlockedError"}:
        return "账号或会话身份校验失败，已停止发送"
    if error_type == "ContactNotFoundError":
        return "没有搜索到完全匹配的联系人备注"
    if error_type == "ComposerUnavailableError":
        return "没有找到可用的消息编辑框"
    if error_type in {"SendUncertainError", "ConfirmedSendPersistenceError"}:
        if error_type == "ConfirmedSendPersistenceError" or "success status could not be persisted" in detail:
            return "消息已确认，但成功记录写入失败；请人工检查，避免重复发送"
        if "IM " in detail:
            return f"接口已提交但未取得有效成功回执（{detail[:140]}）"
        return "已经尝试发送，但没有确认出现新的本人消息，可能已经发送"
    if error_type == "SendingInterruptedError":
        return "上一次发送在确认前中断，可能已经发送；请打开 Chat 人工确认"
    if error_type == "PreviousUnknownError":
        return "此前发送结果仍不确定，可能已经发送；请打开 Chat 人工确认"
    if error_type == "MessageSelectionError":
        return "消息候选配置在此前尝试后发生变化，未选择新消息"
    if error_type == "ContactMismatchError":
        if "IM metadata" in detail:
            return "当前会话的接口信息无法核验，未提交消息"
        if "Search produced multiple" in detail:
            return "搜索到多个完全匹配结果，无法安全判断联系人"
        if "Conversation title" in detail or "Active conversation" in detail:
            return "打开的会话备注与配置不一致"
        if "origin" in detail.lower() or "approved test URL" in detail:
            return "页面来源校验失败，未执行发送"
        return "联系人身份校验失败，未执行发送"
    if error_type == "DouyinChatError":
        if "Search input" in detail or "enter the configured contact" in detail:
            return "没有找到或无法使用联系人搜索框"
        if "open the exact matching" in detail:
            return "搜索结果无法打开"
        if "load Douyin Chat" in detail:
            return "Douyin Chat 页面加载失败，可能是网络或登录状态问题"
        if "compose the message" in detail or "editor" in detail.lower():
            return "消息编辑器无法输入预定消息"
        return "Douyin Chat 页面未准备好，未执行发送"
    if error_type == "LedgerError":
        return "本地发送账本拒绝了本次操作"
    if error_type == "UnexpectedError":
        return "程序出现未预期异常，无法确认是否发送"
    return "发送前检查失败，未执行发送"


def _notify_summary(notifier: WindowsNotifier, summary: RunSummary) -> None:
    if not summary.outcomes:
        notifier.notify("Douyin Fire", "没有启用联系人，本次没有操作。")
        return
    if summary.has_attention_required:
        notifier.notify("Douyin Fire 需要检查", f"{summary.compact_text()}。查看 app.log 和 screenshots 核实未确认的消息。")
    else:
        notifier.notify("Douyin Fire 本次完成", summary.compact_text())


def _check_scheduled_health(paths: object, config: object, logger: logging.Logger, notifier: WindowsNotifier) -> int:
    now = datetime.now().astimezone()
    local_day = scheduled_run_day(now=now, send_time=getattr(config, "send_time"))
    state = RunState(getattr(paths, "logs_dir"))
    result = state.check(
        local_day=local_day,
        send_time=getattr(config, "send_time"),
        grace_minutes=getattr(config, "schedule_grace_minutes"),
        expected_contacts=tuple(friend.identity_key for friend in getattr(config, "friends") if friend.enabled),
        dry_run=getattr(config, "dry_run"),
    )
    if result.status == "healthy":
        logger.info("Scheduled run health check: healthy.")
        return 0
    if state.health_notified(local_day):
        logger.info("Scheduled run health notification already shown today.")
        return EXIT_HEALTH_FAILED
    logger.warning("Scheduled run health check: %s", result.status)
    notifier.notify("Douyin Fire 计划任务提醒", result.message)
    state.mark_health_notified(local_day)
    return EXIT_HEALTH_FAILED


def _login(paths: object, logger: logging.Logger, notifier: WindowsNotifier) -> int:
    profile_dir = getattr(paths, "profile_dir")
    lock_file = getattr(paths, "lock_file")
    logger.info("Opening the dedicated profile. Complete QR login manually, then press Enter here to close Chrome.")
    try:
        with SingleRunLock(lock_file):
            with DouyinChatClient(profile_dir) as client:
                client.open_for_login()
                input("Complete QR login in Chrome. Press Enter here after the Chat page is ready to close the browser... ")
    except RunAlreadyActiveError as error:
        logger.warning("%s", error)
        notifier.notify("Douyin Fire 登录未打开", "已有进程正在使用专用 Chrome，请先关闭该程序。")
        return 4
    except KeyboardInterrupt:
        logger.info("Manual login window closed by user.")
    except Exception:
        logger.exception("Could not open Chrome for manual login.")
        notifier.notify("Douyin Fire 登录失败", "请检查 Chrome 是否关闭、网络是否可用，然后重试登录。")
        return 1
    return 0
