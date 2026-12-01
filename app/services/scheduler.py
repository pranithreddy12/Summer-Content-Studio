"""Scheduler worker (PLAN_PHASE2 §9).

One background process: `python -m app.cli worker`. A plain loop calling run_once()
every WORKER_INTERVAL_SECONDS. No Celery/Redis/APScheduler.

run_once stages (each isolated: one failing stage never stops the others):
  off        -> heartbeat only
  live       -> recover stuck claims
  reminders  -> post_due pushes
  dry_run/live -> publish (or record a dry run) due posts
  live       -> refresh tokens that are close to expiry
  not off    -> planner tick (AUTO_PLAN_ENABLED)
  always     -> heartbeat
  live       -> Instagram metrics/comments sync (every few minutes)
"""

import logging
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import get_settings, publishing_mode
from app.db import utcnow
from app.models import ContentPost, PostStatus, PostingRule, WorkerHeartbeat
from app.services import dropbox_link
from app.services.notifications import poll_telegram
from app.services.planner import approve_stale_drafts

logger = logging.getLogger("app.services.scheduler")

REFRESH_WINDOW = {"instagram": timedelta(days=7), "tiktok": timedelta(hours=2),  # TikTok access tokens live 24 h
                  "fanvue": timedelta(minutes=20)}  # Fanvue: read expires_in (docs example ~1 h)
REFRESH_RETRY = timedelta(minutes=30)
_refresh_tried: dict[int, datetime] = {}  # ponytail: in-memory (one worker process); a restart simply retries once


def _heartbeat(db, result: dict, now) -> None:
    """Upsert the single worker_heartbeats row (id=1). `planner_ran` (last local day each rule was
    planned) is carried forward so a restart never re-runs today's plan."""
    hb = db.execute(select(WorkerHeartbeat).where(WorkerHeartbeat.id == 1)).scalar_one_or_none()
    if hb is None:
        hb = WorkerHeartbeat(id=1, last_seen=now, last_result=result)
        db.add(hb)
    else:
        prev = hb.last_result or {}
        for key in ("planner_ran", "planner_drafts", "engagement_at", "fan_inbox_at", "fan_purge_at", "fanvue_links_at",
                    "fanvue_digest_at"):   # state that must survive loops that do not touch it
            if key not in result and key in prev:
                result[key] = prev[key]
        hb.last_seen = now
        hb.last_result = result
    db.commit()


def worker_status(db) -> tuple[str | None, bool]:
    """(last_seen ISO or None, ok) - ok = heartbeat younger than 5 min (PLAN §5).
    Shared by /health and the overview banner."""
    from datetime import timezone

    try:
        hb = db.execute(select(WorkerHeartbeat).where(WorkerHeartbeat.id == 1)).scalar_one_or_none()
    except Exception:  # table missing on a pre-0003 DB
        db.rollback()
        return None, False
    if hb is None:
        return None, False
    last = hb.last_seen if hb.last_seen.tzinfo else hb.last_seen.replace(tzinfo=timezone.utc)
    return last.isoformat(), (utcnow() - last).total_seconds() < 300


# ---- selection -------------------------------------------------------------

def _daily_room(db, now: datetime) -> int | None:
    """Settings 'Most posts per day': how many more automatic posts / reminders may go out today (None = no cap).
    Counts what already went out or was reminded since local midnight (APP_TIMEZONE)."""
    from sqlalchemy import func, or_

    cap = get_settings().MAX_POSTS_PER_DAY
    if cap <= 0:
        return None
    start = now.astimezone(ZoneInfo(get_settings().APP_TIMEZONE)).replace(hour=0, minute=0, second=0, microsecond=0)
    start, end = start.astimezone(now.tzinfo), (start + timedelta(days=1)).astimezone(now.tzinfo)
    used = db.scalar(select(func.count()).select_from(ContentPost).where(or_(
        (ContentPost.published_at >= start) & (ContentPost.published_at < end),
        (ContentPost.reminded_at >= start) & (ContentPost.reminded_at < end)))) or 0
    return max(0, cap - used)


def due_reminder_posts(db, now: datetime, limit: int = 10) -> list[ContentPost]:
    """Scheduled posts whose slot is reached and not reminded yet, inside each
    post's posting window (hard rule §1 rule 11)."""
    from app.services.publishing import get_rule
    from app.services.window import in_window

    rows = db.execute(
        select(ContentPost)
        .where(
            ContentPost.status == PostStatus.scheduled.value,
            ContentPost.planned_publish_at.isnot(None),
            ContentPost.planned_publish_at <= now,
            ContentPost.next_attempt_at.is_(None),  # retries only matter in live mode
            ContentPost.reminded_at.is_(None),
        )
        .order_by(ContentPost.planned_publish_at.asc())
        .limit(200)  # wide net: posts of a switched-off platform / outside the window must not starve the rest
    ).scalars().all()
    enabled = get_settings().platform_enabled
    ok = [p for p in rows if enabled(p.platform) and in_window(get_rule(db, p.model_profile_id, p.platform), now)][:limit]
    room = _daily_room(db, now)
    return ok if room is None else ok[:room]


def due_publish_posts(db, now: datetime, limit: int = 10) -> list[ContentPost]:
    """Scheduled posts whose planned time and retry time have been reached, inside their
    posting window (hard rule). Oldest planned first."""
    from sqlalchemy import or_

    from app.services.publishing import get_rule
    from app.services.window import in_window

    rows = db.execute(
        select(ContentPost).where(
            ContentPost.status == PostStatus.scheduled.value,
            ContentPost.planned_publish_at.isnot(None),
            ContentPost.planned_publish_at <= now,
            or_(ContentPost.next_attempt_at.is_(None), ContentPost.next_attempt_at <= now),
        ).order_by(ContentPost.planned_publish_at.asc()).limit(200)
    ).scalars().all()
    enabled = get_settings().platform_enabled
    ok = [p for p in rows if enabled(p.platform) and in_window(get_rule(db, p.model_profile_id, p.platform), now)][:limit]
    room = _daily_room(db, now)
    return ok if room is None else ok[:room]


def _too_soon(db, post: ContentPost, now: datetime, seen: set, col, statuses=None) -> bool:
    """Backlog guard: after downtime, release overdue posts one per (profile, platform) per
    rule.min_gap_minutes instead of all at once. `col` = the timestamp that marks "already sent"."""
    from app.services.publishing import get_rule

    key = (post.model_profile_id, post.platform)
    if key in seen:
        return True
    seen.add(key)
    rule = get_rule(db, post.model_profile_id, post.platform)
    gap = timedelta(minutes=getattr(rule, "min_gap_minutes", 180))  # no rule: the 180-min default
    if not gap:
        return False
    q = select(ContentPost.id).where(
        ContentPost.model_profile_id == post.model_profile_id, ContentPost.platform == post.platform,
        ContentPost.id != post.id, col > now - gap, col <= now)
    if statuses:
        q = q.where(ContentPost.status.in_(statuses))
    return db.execute(q.limit(1)).first() is not None


# ---- stages ----------------------------------------------------------------

def recover_stuck(db, now: datetime, http) -> dict:
    """Posts left in `publishing` by a crashed worker: verify with the platform before any retry."""
    from app.services.publishing import STUCK_AFTER, recover_stuck_claim

    rows = db.execute(select(ContentPost).where(
        ContentPost.status == PostStatus.publishing.value,
        ContentPost.claimed_at.isnot(None),
        ContentPost.claimed_at <= now - STUCK_AFTER,
    ).order_by(ContentPost.claimed_at)).scalars().all()
    out = {"published": 0, "retry": 0, "failed": 0}
    for post in rows:
        out[recover_stuck_claim(db, post, now, http)] += 1
    return out


def reminders(db, now: datetime, http, result: dict) -> None:
    """Slot reached (+ inside window) -> ONE post_due push; the post stays scheduled and a human
    posts it by hand and clicks Mark as posted. The push carries the full caption + hashtags so it
    works from a phone before the dashboard is reachable."""
    from app.services.notifications import notify
    from app.services.publishing import render_caption

    seen: set = set()
    posts = [p for p in due_reminder_posts(db, now) if not _too_soon(db, p, now, seen, ContentPost.reminded_at)]
    result["due"] = len(posts)
    if posts and not get_settings().notify_configured:
        result["note"] = "reminders mode but NOTIFY_PROVIDER has no credentials - nothing sent"
        result["skipped"] = len(posts)
        return
    for post in posts:
        sent = notify(
            db, "post_due", f"due:{post.id}",
            f"Time to post to {post.platform} ({post.content_type})",
            render_caption(post)[:3500] + "\n\nAfter posting, open the post and click Mark as posted.",
            url=f"/posts/{post.id}", http=http,
        )
        if sent:  # a failed push stays un-reminded and is retried next loop
            post.reminded_at = now
            db.add(post)
            result["reminded"] += 1
    db.commit()


def publish_due(db, now: datetime, http, mode: str, result: dict, beat=None) -> None:
    """Due, inside the window, retry time reached -> publish (live) or record a dry run."""
    from sqlalchemy import func

    from app.models import PublishAttempt
    from app.services.publishing import PERSISTENT_PREFLIGHT, fail_preflight, publish_post

    def dry_attempts() -> int:
        return db.scalar(select(func.count()).select_from(PublishAttempt).where(PublishAttempt.trigger == "dry_run"))

    before = dry_attempts()
    posts = due_publish_posts(db, now)
    result["due"] = len(posts)
    seen: set = set()
    for post in posts:
        if mode == "live" and _too_soon(
                db, post, now, seen, func.coalesce(ContentPost.published_at, ContentPost.updated_at),
                ("published", "sent_to_drafts")):
            continue  # backlog: next one goes out min_gap_minutes after the last
        try:
            out = publish_post(db, post.id, trigger="retry" if post.next_attempt_at else "schedule", now=now, http=http)
        except Exception as e:  # pre-flight problem: the post is untouched
            db.rollback()
            code = getattr(e, "code", type(e).__name__)
            if mode == "live" and code in PERSISTENT_PREFLIGHT:   # will never fix itself: fail visibly, user hits Retry
                fail_preflight(db, post.id, e, now)
                result["failed"] += 1
            else:
                logger.warning("publish skipped for post %s: %s", post.id, code)
                result["skipped"] += 1
            continue
        if out.status in ("published", "sent_to_drafts"):
            result["published"] += 1
        elif out.status == "failed":
            result["failed"] += 1
        if beat:
            beat()  # a publish can take minutes: keep the heartbeat fresh between posts
    if mode == "dry_run":
        result["dry_runs"] = dry_attempts() - before  # NEW "would publish" attempts only


def refresh_due_tokens(db, now: datetime, http) -> dict:
    """Refresh tokens close to expiry (Instagram: within 7 days, TikTok: within 2 h). A rejected
    refresh marks the account `expired` (+ push) inside accounts.refresh_account; transient failures
    are retried at most every 30 minutes."""
    from app.platforms import PlatformError
    from app.services import AppError, accounts

    out = {"refreshed": 0, "failed": 0}
    for acct in accounts.accounts_expiring(db, now, max(REFRESH_WINDOW.values())):
        if acct.token_expires_at - now > REFRESH_WINDOW.get(acct.platform, timedelta(days=7)):
            continue
        last = _refresh_tried.get(acct.id)
        retry = timedelta(minutes=2) if acct.platform in accounts.WORKER_ONLY_REFRESH else REFRESH_RETRY
        if last and now - last < retry:
            continue
        _refresh_tried[acct.id] = now
        try:
            accounts.refresh_account(db, acct, http)
            out["refreshed"] += 1
        except (PlatformError, AppError) as e:
            db.rollback()
            logger.warning("token refresh failed for account %s: %s", acct.id, getattr(e, "code", "error"))
            out["failed"] += 1
    return out


def engagement_stage(db, now: datetime, http, result: dict) -> None:
    """Instagram metrics + comments every few minutes (live mode). Last run time lives in the heartbeat row."""
    from app.services import engagement

    hb = db.execute(select(WorkerHeartbeat).where(WorkerHeartbeat.id == 1)).scalar_one_or_none()
    last = (hb.last_result or {}).get("engagement_at") if hb else None
    if last and now - datetime.fromisoformat(last) < engagement.SYNC_EVERY:
        return
    result["engagement_at"] = now.isoformat()   # set first: a failing sync is not retried every minute
    result["engagement"] = engagement.sync(db, now, http)


def _last(db, key: str):
    hb = db.execute(select(WorkerHeartbeat).where(WorkerHeartbeat.id == 1)).scalar_one_or_none()
    value = (hb.last_result or {}).get(key) if hb else None
    return datetime.fromisoformat(value) if value else None


def fan_inbox_stage(db, now: datetime, http, result: dict, client_factory=None) -> None:
    """Fanvue inbox every FANVUE_INBOX_POLL_SECONDS (live mode): sync, then AI drafts for Lee."""
    from app.services import fan_inbox

    last = _last(db, "fan_inbox_at")
    if last and now - last < timedelta(seconds=get_settings().FANVUE_INBOX_POLL_SECONDS):
        return
    result["fan_inbox_at"] = now.isoformat()   # set first: a failing sync is not retried every minute
    result["fan_inbox"] = fan_inbox.sync(db, now, http)
    if not fan_inbox.has_draft_work(db):   # build the AI client only when a chat is waiting for a draft
        return
    if client_factory is None:
        from app.api.dependencies import get_claude_client as client_factory
    result["fan_drafts"] = fan_inbox.auto_draft(db, now, client_factory())


def _fanvue_connected(db) -> bool:
    from app.models import PlatformAccount

    return db.execute(select(PlatformAccount.id).where(PlatformAccount.platform == "fanvue",
                                                       PlatformAccount.status == "connected")).first() is not None


def fanvue_links_stage(db, now: datetime, http, result: dict) -> None:
    """Tracking-link counts every 6 hours (live mode, Fanvue connected)."""
    from app.services import fanvue_report

    last = _last(db, "fanvue_links_at")
    if (last and now - last < fanvue_report.SYNC_EVERY) or not _fanvue_connected(db):
        return
    result["fanvue_links_at"] = now.isoformat()
    result["fanvue_links"] = fanvue_report.sync_links(db, http, now)


def fanvue_digest_stage(db, now: datetime, http, result: dict) -> None:
    """Weekly report push; checked at most hourly so a failing push is not retried every minute."""
    from app.services import fanvue_report

    last = _last(db, "fanvue_digest_at")
    if (last and now - last < timedelta(hours=1)) or not _fanvue_connected(db):
        return
    result["fanvue_digest_at"] = now.isoformat()
    result["fanvue_digest"] = fanvue_report.weekly_digest(db, http, now)


def fan_purge_stage(db, now: datetime, result: dict) -> None:
    """Delete fan message text past FAN_DATA_RETENTION_DAYS, once a day (H8)."""
    from app.services import fan_inbox

    last = _last(db, "fan_purge_at")
    if last and now - last < timedelta(days=1):
        return
    result["fan_purge_at"] = now.isoformat()
    result["fan_purge"] = fan_inbox.purge_old(db, now)


def planner_tick(db, now: datetime, state: dict, drafts: dict | None = None) -> dict:
    """AUTO_PLAN_ENABLED: once per local day, from PLANNER_RUN_HOUR on, plan the next 7 days for every
    active rule. `state` maps rule id -> last local day planned (persisted in the heartbeat row)."""
    from app.api.dependencies import get_claude_client
    from app.services.planner import plan_week

    settings = get_settings()
    out = {"planned": 0, "filled": 0}
    rules = db.execute(select(PostingRule).where(PostingRule.is_active == True).order_by(PostingRule.id)).scalars().all()  # noqa: E712
    for rule in sorted(rules, key=lambda r: r.platform != "instagram"):  # Instagram first: its bundle covers TikTok/Fanvue
        local = now.astimezone(ZoneInfo(rule.timezone))
        today = local.date().isoformat()
        if not settings.platform_enabled(rule.platform) or local.hour < settings.PLANNER_RUN_HOUR or state.get(str(rule.id)) == today:
            continue
        state[str(rule.id)] = today  # mark first: a failing plan must not retry every minute
        try:
            res = plan_week(db, rule, now, start_day=local.date(), client=get_claude_client() if rule.auto_topup else None)
            if drafts is not None:  # shown on the Planner page: "last run, drafts written"
                drafts[str(rule.id)] = f"{today}:{len(res.topup_drafts)}"
            out["planned"] += 1
            out["filled"] += len(res.filled)
        except Exception:
            db.rollback()
            logger.exception("planner tick failed", extra={"event": "planner_failed", "rule_id": rule.id})
    return out


# ---- one iteration ---------------------------------------------------------

def run_once(db, now, http=None) -> dict:
    """One worker iteration. Returns counters (used by tests and the heartbeat)."""
    import time

    t0 = time.monotonic()
    settings = get_settings()
    mode = publishing_mode()
    result = {"mode": mode, "due": 0, "reminded": 0, "published": 0, "failed": 0, "skipped": 0}

    if mode == "off":
        result["note"] = "publishing disabled (PUBLISHING_MODE=off)"
        _heartbeat(db, result, now)
        return result

    if http is None and mode == "live":
        from app.platforms import http_client

        http = http_client(settings)

    def beat() -> None:
        _heartbeat(db, dict(result), now + timedelta(seconds=time.monotonic() - t0))

    def stage(name: str, fn) -> None:
        try:
            fn()
        except Exception:
            db.rollback()
            logger.exception("worker stage failed", extra={"event": "stage_failed", "stage": name})
            result.setdefault("errors", []).append(name)

    if mode == "live":
        stage("recover_stuck", lambda: result.__setitem__("stuck", recover_stuck(db, now, http)))
    if mode == "reminders":
        stage("reminders", lambda: reminders(db, now, http, result))
    else:
        stage("publish", lambda: publish_due(db, now, http, mode, result, beat))
    if mode == "live":
        stage("refresh_tokens", lambda: result.__setitem__("tokens", refresh_due_tokens(db, now, http)))
    if mode == "live":
        stage("engagement", lambda: engagement_stage(db, now, http, result))
        stage("fan_inbox", lambda: fan_inbox_stage(db, now, http, result))
        stage("fanvue_links", lambda: fanvue_links_stage(db, now, http, result))
        stage("fanvue_digest", lambda: fanvue_digest_stage(db, now, http, result))
    stage("fan_purge", lambda: fan_purge_stage(db, now, result))
    stage("telegram_approvals", lambda: result.__setitem__("telegram_approved", poll_telegram(db)))
    stage("approve_stale", lambda: result.__setitem__("auto_approved", approve_stale_drafts(db, now)))
    if dropbox_link.configured(settings):
        stage("dropbox_purge", lambda: result.__setitem__("dropbox_purged", dropbox_link.purge_posted(db)))
    if settings.AUTO_PLAN_ENABLED:
        def tick() -> None:
            hb = db.execute(select(WorkerHeartbeat).where(WorkerHeartbeat.id == 1)).scalar_one_or_none()
            state = dict((hb.last_result or {}).get("planner_ran", {})) if hb else {}
            drafts = dict((hb.last_result or {}).get("planner_drafts", {})) if hb else {}
            result["planner"] = planner_tick(db, now, state, drafts)
            result["planner_ran"], result["planner_drafts"] = state, drafts
        stage("planner", tick)

    beat()  # stamped at the END of the iteration (a publish blocks for minutes)
    return result


# ---- the loop --------------------------------------------------------------

def run_forever(stop: threading.Event, interval: float, http=None, once: bool = False, echo=print,
                session_factory=None, clock=utcnow) -> int:
    """Loop until `stop` is set (SIGTERM / Ctrl+C) or once. The iteration in progress always finishes
    before exit, and the sleep is interruptible so shutdown is immediate. Returns iterations run."""
    from app.db import get_session_factory

    session_factory = session_factory or get_session_factory()
    runs = 0
    while not stop.is_set():
        db = session_factory()
        try:
            echo(f"worker: {run_once(db, clock(), http=http)}")
        except Exception as e:  # one bad iteration never kills the worker
            logger.exception("worker iteration failed")
            echo(f"worker iteration failed: {type(e).__name__}")
        finally:
            db.close()
        runs += 1
        if once:
            break
        stop.wait(interval)
    return runs
