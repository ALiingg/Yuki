import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import settings
from app.db import db
from app.proactive import (
    generate_and_deliver_proactive_message,
    push_ntfy,
    run_heartbeat_tick,
    schedule_next_random_heartbeat,
)
from app.senmaas_cred import get_senmaas_cred_status, renew_senmaas_cred
from app.subagents import event_bus

logger = logging.getLogger("mygrok.scheduler")
scheduler = AsyncIOScheduler()


async def check_due_reminders() -> None:
    now = datetime.now(timezone.utc)
    cfg = db.effective_config()
    for rem in db.list_reminders(status="pending"):
        try:
            due = datetime.fromisoformat(rem["trigger_at"].replace("Z", "+00:00"))
            if due.tzinfo is None:
                due = due.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

        if due <= now:
            logger.info("Triggering reminder %s: %s", rem["id"], rem["title"])
            db.mark_reminder_triggered(rem["id"])
            body = rem["note"] or f"温柔提醒一下，到时间处理「{rem['title']}」啦～"
            notif = db.add_notification(
                title=f"提醒 · {rem['title']}",
                body=body,
                kind="reminder",
            )
            event_bus.publish(
                "proactive_message",
                {
                    "notification": notif,
                    "message": None,
                    "spoken_summary": f"提醒你一下，{rem['title']}。{body}",
                },
            )
            await push_ntfy(cfg, f"Yuki 提醒 · {rem['title']}", body)


async def _heartbeat_poller() -> None:
    try:
        await run_heartbeat_tick(db, force=False)
    except Exception as exc:
        logger.warning("Proactive heartbeat tick failed: %s", exc)


async def _senmaas_cred_watchdog() -> None:
    """Every 6h: silently renew SenMaaS SSH bastion credential if <4h left."""
    try:
        st = get_senmaas_cred_status()
        vault = st.get("vault") or {}
        if not (vault.get("has_ssh_script") and vault.get("has_web_pass") and vault.get("has_totp_secret")):
            return
        ssh = st.get("ssh_prod") or {}
        rem = ssh.get("remaining_hours")
        if ssh.get("valid") and rem is not None and rem >= 4.0:
            return
        logger.info("SenMaaS SSH cred expiring soon (rem=%s h); running auto-renew", rem)
        res = await renew_senmaas_cred(target="ssh", check=False, verify=False, force=False)
        new_ssh = (res.get("status") or {}).get("ssh_prod") or {}
        if res.get("ok"):
            body = (
                f"已为你自动续期 SenMaaS 堡垒机 SSH 访问串，新有效期至 "
                f"{new_ssh.get('expires_at_local', '未知')}（剩余 {new_ssh.get('remaining_hours', '?')} 小时）。"
            )
            notif = db.add_notification(title="SenMaaS 凭证已自动续期", body=body, kind="system")
            event_bus.publish(
                "proactive_message",
                {"notification": notif, "message": None, "spoken_summary": body},
            )
        else:
            logs = ((res.get("results") or {}).get("ssh") or {}).get("logs") or []
            tail = logs[-1] if logs else "请查看管理台日志"
            db.add_notification(
                title="SenMaaS 凭证自动续期失败",
                body=f"堡垒机自动续期未成功：{tail}",
                kind="system",
            )
    except Exception as exc:
        logger.warning("SenMaaS cred watchdog failed: %s", exc)


async def execute_schedule_by_id(sched_id: str) -> dict | None:
    sched = db.get_schedule(sched_id)
    if not sched:
        return None
    logger.info("Executing recurring schedule %s: %s", sched["id"], sched["name"])
    db.update_schedule(sched_id, last_run_at=datetime.now(timezone.utc).isoformat())
    return await generate_and_deliver_proactive_message(
        database=db,
        title=sched["name"],
        instruction=sched["prompt"],
        kind="schedule",
        use_search=bool(sched.get("use_search")),
    )


def reload_schedule_jobs() -> None:
    """Sync all enabled recurring schedules from SQLite into APScheduler."""
    for job in list(scheduler.get_jobs()):
        if job.id.startswith("sched:"):
            scheduler.remove_job(job.id)

    cfg = db.effective_config()
    try:
        tz = ZoneInfo(cfg.get("timezone") or settings.timezone)
    except Exception:
        tz = ZoneInfo("America/Toronto")

    for sched in db.list_schedules():
        if not sched["enabled"]:
            continue
        job_id = f"sched:{sched['id']}"
        try:
            if sched["kind"] == "interval":
                mins = max(5, int(sched["expr"]))
                trigger = IntervalTrigger(minutes=mins, timezone=tz)
            else:
                trigger = CronTrigger.from_crontab(sched["expr"], timezone=tz)
            scheduler.add_job(
                execute_schedule_by_id,
                trigger=trigger,
                args=[sched["id"]],
                id=job_id,
                replace_existing=True,
            )
        except Exception as exc:
            logger.warning("Invalid schedule %s (%s): %s", sched["id"], sched["expr"], exc)


def start_scheduler() -> None:
    if not scheduler.running:
        scheduler.add_job(
            check_due_reminders,
            "interval",
            seconds=30,
            id="check_due_reminders",
            replace_existing=True,
        )
        scheduler.add_job(
            _heartbeat_poller,
            "interval",
            seconds=30,
            id="proactive_heartbeat_poller",
            replace_existing=True,
        )
        scheduler.add_job(
            _senmaas_cred_watchdog,
            "interval",
            hours=6,
            id="senmaas_cred_watchdog",
            replace_existing=True,
        )
        schedule_next_random_heartbeat(db.effective_config())
        reload_schedule_jobs()
        scheduler.start()


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
