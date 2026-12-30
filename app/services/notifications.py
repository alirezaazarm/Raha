import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional, List

import httpx
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.integrations.xui_api import build_xui_client
from app.models.notification import (
    Notification,
    NotificationCategory,
    NotificationState,
)
from app.utils.telegram import send_telegram_message

logger = logging.getLogger(__name__)

# Maximum notifications per user (can be made configurable via env)
MAX_NOTIFICATIONS_PER_USER = 100
_BROADCAST_CONCURRENCY = 10
_VALID_BROADCAST_TARGETS = {"all", "unpaid_loans", "active_configs", "joined_range"}
_PRESET_DELTAS = {
    "1d": timedelta(days=1),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}


async def notify_user(
    db: AsyncIOMotorDatabase,
    telegram_id: int,
    *,
    category: NotificationCategory,
    title: str,
    message: str,
    severity: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> Notification:
    """Push a single notification to a user's embedded list."""
    notification = Notification(
        category=category,
        title=title,
        message=message,
        severity=severity,
        metadata=metadata or {},
    )

    await db.users.update_one(
        {"telegram_id": telegram_id},
        {"$push": {"notifications": notification.model_dump()}},
    )

    # Cap: trim oldest READ items if over limit
    await _prune_notifications(db, telegram_id)

    logger.debug(
        "Notification %s pushed to user %d", notification.category.value, telegram_id
    )
    return notification


async def notify_users(
    db: AsyncIOMotorDatabase,
    telegram_ids: List[int],
    *,
    category: NotificationCategory,
    title: str,
    message: str,
    severity: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> int:
    """Fan-out a notification to many users. Returns count pushed."""
    pushed = 0
    notification_doc = Notification(
        category=category,
        title=title,
        message=message,
        severity=severity,
        metadata=metadata or {},
    ).model_dump()

    for tid in telegram_ids:
        try:
            await db.users.update_one(
                {"telegram_id": tid},
                {"$push": {"notifications": notification_doc}},
            )
            await _prune_notifications(db, tid)
            pushed += 1
        except Exception as exc:
            logger.warning("Failed to notify user %d: %s", tid, exc)

    logger.info(
        "Notified %d of %d users about %s", pushed, len(telegram_ids), category.value
    )
    return pushed


def _parse_date_bound(value: Optional[str], *, end_of_day: bool = False) -> Optional[datetime]:
    """Parse an ISO date (YYYY-MM-DD) or datetime string into a UTC datetime."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return dt
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_joined_filter(
    *,
    joined_preset: Optional[str] = None,
    joined_from: Optional[str] = None,
    joined_to: Optional[str] = None,
) -> dict:
    """Build a MongoDB created_at query filter from preset or custom date bounds."""
    if joined_preset and joined_preset in _PRESET_DELTAS:
        since = datetime.now(timezone.utc) - _PRESET_DELTAS[joined_preset]
        return {"created_at": {"$gte": since}}

    cond: dict = {}
    start_dt = _parse_date_bound(joined_from, end_of_day=False)
    end_dt = _parse_date_bound(joined_to, end_of_day=True)
    if start_dt is not None:
        cond["$gte"] = start_dt
    if end_dt is not None:
        cond["$lte"] = end_dt
    return {"created_at": cond} if cond else {}


async def resolve_broadcast_targets(
    db: AsyncIOMotorDatabase,
    target: str,
    *,
    settings=None,
    joined_preset: Optional[str] = None,
    joined_from: Optional[str] = None,
    joined_to: Optional[str] = None,
) -> List[int]:
    """Resolve recipient telegram_ids for a broadcast target and optional join-date filter."""
    if target not in _VALID_BROADCAST_TARGETS:
        raise ValueError(f"Unknown broadcast target: {target}")

    joined_query = (
        build_joined_filter(
            joined_preset=joined_preset,
            joined_from=joined_from,
            joined_to=joined_to,
        )
        if target == "joined_range"
        else {}
    )

    if target in ("all", "joined_range"):
        target_ids: List[int] = []
        async for doc in db.users.find(joined_query, {"telegram_id": 1}):
            tid = doc.get("telegram_id")
            if tid:
                target_ids.append(tid)
        return target_ids

    candidate_ids: set[int] = set()
    if target == "unpaid_loans":
        async for doc in db.loans.find({"status": "unpaid"}, {"telegram_id": 1}):
            tid = doc.get("telegram_id")
            if tid:
                candidate_ids.add(tid)
    elif target == "active_configs":
        if settings is not None:
            async def _fetch(server: dict) -> list[int]:
                tids: list[int] = []
                try:
                    xui = build_xui_client(server)
                    clients = await xui.get_client_info()
                    for c in clients:
                        if c.get("enable", True):
                            email = c.get("email", "")
                            try:
                                tids.append(int(email.split("-")[0]))
                            except (ValueError, IndexError):
                                pass
                except Exception as exc:
                    logger.warning("broadcast active_configs: server error: %s", exc)
                return tids

            results = await asyncio.gather(*[_fetch(s) for s in settings.get_enabled_servers()])
            for tids in results:
                candidate_ids.update(tids)

    if not candidate_ids:
        return []

    if not joined_query:
        return list(candidate_ids)

    query = {**joined_query, "telegram_id": {"$in": list(candidate_ids)}}
    filtered: List[int] = []
    async for doc in db.users.find(query, {"telegram_id": 1}):
        tid = doc.get("telegram_id")
        if tid:
            filtered.append(tid)
    return filtered


async def _send_telegram_pooled(
    client: httpx.AsyncClient,
    bot_token: str,
    chat_id: int,
    text: str,
) -> bool:
    """Send a Telegram message reusing a pooled AsyncClient, with 429 retry."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    for attempt in range(2):
        try:
            resp = await client.post(
                url,
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            )
            if resp.status_code == 200 and resp.json().get("ok", False):
                return True
            if resp.status_code == 429 and attempt == 0:
                retry_after = min(float(resp.json().get("parameters", {}).get("retry_after", 1)), 5.0)
                await asyncio.sleep(retry_after)
                continue
            return False
        except Exception as exc:
            logger.warning("Telegram broadcast failed for %d: %s", chat_id, exc)
            return False
    return False


async def broadcast(
    db: AsyncIOMotorDatabase,
    bot_token: Optional[str],
    *,
    title: str,
    message: str,
    target: str,
    send_as_notification: bool = True,
    send_via_telegram: bool = True,
    settings=None,
    joined_preset: Optional[str] = None,
    joined_from: Optional[str] = None,
    joined_to: Optional[str] = None,
    target_ids: Optional[List[int]] = None,
    on_progress: Optional[Callable[[dict], Awaitable[None]]] = None,
) -> dict:
    """Fan-out an announcement via in-app notifications and/or Telegram.

    Returns { sent, failed, total, telegram_sent, telegram_failed }.
    """
    if target_ids is None:
        target_ids = await resolve_broadcast_targets(
            db,
            target,
            settings=settings,
            joined_preset=joined_preset,
            joined_from=joined_from,
            joined_to=joined_to,
        )

    total = len(target_ids)
    sent = 0
    failed = 0
    telegram_sent = 0
    telegram_failed = 0
    processed = 0
    progress_lock = asyncio.Lock()

    notification_doc = Notification(
        category=NotificationCategory.announcement,
        title=title,
        message=message,
        severity="info",
        metadata={"target": target},
    ).model_dump()

    semaphore = asyncio.Semaphore(_BROADCAST_CONCURRENCY)

    async def _deliver(tid: int, http_client: Optional[httpx.AsyncClient]) -> None:
        nonlocal sent, failed, telegram_sent, telegram_failed, processed
        notif_ok = False
        tg_ok = False
        async with semaphore:
            if send_as_notification:
                try:
                    await db.users.update_one(
                        {"telegram_id": tid},
                        {"$push": {"notifications": notification_doc}},
                    )
                    await _prune_notifications(db, tid)
                    notif_ok = True
                except Exception as exc:
                    logger.warning("Broadcast notification failed for user %d: %s", tid, exc)

            if send_via_telegram and bot_token and http_client is not None:
                tg_ok = await _send_telegram_pooled(http_client, bot_token, tid, message)
                if tg_ok:
                    telegram_sent += 1
                else:
                    telegram_failed += 1

        async with progress_lock:
            processed += 1
            if notif_ok or tg_ok or (send_via_telegram and not bot_token and not send_as_notification):
                sent += 1
            else:
                failed += 1
            should_report = on_progress is not None and (processed % 10 == 0 or processed == total)
            snapshot = {
                "sent": sent,
                "failed": failed,
                "total": total,
                "telegram_sent": telegram_sent,
                "telegram_failed": telegram_failed,
            }
        if should_report and on_progress is not None:
            try:
                await on_progress(snapshot)
            except Exception:
                pass

    if send_via_telegram and bot_token and target_ids:
        async with httpx.AsyncClient(
            timeout=15,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        ) as http_client:
            await asyncio.gather(*[_deliver(tid, http_client) for tid in target_ids])
    elif target_ids:
        await asyncio.gather(*[_deliver(tid, None) for tid in target_ids])

    logger.info(
        "Broadcast '%s' sent (notif=%s telegram=%s): %d/%d (failed: %d, tg_ok: %d, tg_fail: %d)",
        title, send_as_notification, send_via_telegram, sent, total, failed, telegram_sent, telegram_failed,
    )
    return {
        "sent": sent,
        "failed": failed,
        "total": total,
        "telegram_sent": telegram_sent,
        "telegram_failed": telegram_failed,
    }


async def create_broadcast_job(
    db: AsyncIOMotorDatabase,
    *,
    title: str,
    message: str,
    target: str,
    total: int,
    send_as_notification: bool,
    send_via_telegram: bool,
    joined_preset: Optional[str] = None,
    joined_from: Optional[str] = None,
    joined_to: Optional[str] = None,
) -> dict:
    """Create a persistent broadcast job document in MongoDB."""
    job_id = str(uuid.uuid4())
    doc = {
        "job_id": job_id,
        "status": "running" if total > 0 else "completed",
        "title": title,
        "message": message,
        "target": target,
        "joined_preset": joined_preset,
        "joined_from": joined_from,
        "joined_to": joined_to,
        "send_as_notification": send_as_notification,
        "send_via_telegram": send_via_telegram,
        "total": total,
        "sent": 0,
        "failed": 0,
        "telegram_sent": 0,
        "telegram_failed": 0,
        "error": None,
        "created_at": datetime.now(timezone.utc),
        "completed_at": datetime.now(timezone.utc) if total == 0 else None,
    }
    await db.broadcast_jobs.insert_one(doc)
    doc.pop("_id", None)
    return doc


async def run_broadcast_job(
    db: AsyncIOMotorDatabase,
    bot_token: Optional[str],
    job_id: str,
    *,
    title: str,
    message: str,
    target: str,
    target_ids: List[int],
    send_as_notification: bool,
    send_via_telegram: bool,
) -> None:
    """Execute a broadcast in the background and persist live progress."""
    async def _on_progress(stats: dict) -> None:
        await db.broadcast_jobs.update_one({"job_id": job_id}, {"$set": stats})

    try:
        result = await broadcast(
            db,
            bot_token,
            title=title,
            message=message,
            target=target,
            send_as_notification=send_as_notification,
            send_via_telegram=send_via_telegram,
            target_ids=target_ids,
            on_progress=_on_progress,
        )
        await db.broadcast_jobs.update_one(
            {"job_id": job_id},
            {
                "$set": {
                    **result,
                    "status": "completed",
                    "completed_at": datetime.now(timezone.utc),
                }
            },
        )
    except Exception as exc:
        logger.exception("Broadcast job %s failed", job_id)
        await db.broadcast_jobs.update_one(
            {"job_id": job_id},
            {
                "$set": {
                    "status": "failed",
                    "error": str(exc),
                    "completed_at": datetime.now(timezone.utc),
                }
            },
        )


async def _prune_notifications(
    db: AsyncIOMotorDatabase, telegram_id: int
) -> None:
    """Trim oldest READ notifications when total exceeds MAX_NOTIFICATIONS_PER_USER.
    UNREAD notifications are NEVER deleted — they are always preserved."""
    user_doc = await db.users.find_one(
        {"telegram_id": telegram_id},
        {"notifications": 1},
    )
    if not user_doc:
        return

    items = user_doc.get("notifications", [])
    if len(items) <= MAX_NOTIFICATIONS_PER_USER:
        return

    unread_state = NotificationState.unread.value
    read_state = NotificationState.read.value
    unread_items = [n for n in items if n.get("state") == unread_state]
    read_items = [n for n in items if n.get("state") == read_state]
    keep_count = max(0, MAX_NOTIFICATIONS_PER_USER - len(unread_items))
    kept_read_ids = {n["notification_id"] for n in read_items[-keep_count:]}
    unread_ids = {n["notification_id"] for n in unread_items}
    keep_ids = unread_ids | kept_read_ids

    await db.users.update_one(
        {"telegram_id": telegram_id},
        {
            "$set": {
                "notifications": [
                    n for n in items if n["notification_id"] in keep_ids
                ]
            }
        },
    )
