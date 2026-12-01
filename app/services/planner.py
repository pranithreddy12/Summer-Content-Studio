"""Weekly random-slot planner (PLAN_PHASE2 §9a).

Client pattern: 10 posts/week per platform, >= 1/day, 3 days with 2 posts,
random times, only 08:00-21:00 local (hard window §1 rule 11), the same 10
posts mirrored on both platforms. The planner schedules APPROVED posts and may
create DRAFTS (auto_topup) - it never approves anything.
"""

import logging
import random
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ContentPost, PostStatus
from app.services import AppError
from app.services.window import build_window

logger = logging.getLogger("app.services.planner")

# Statuses that count against a day's quota (already planned or done)
OCCUPIED_STATUSES = [
    PostStatus.scheduled.value,
    PostStatus.published.value,
    PostStatus.sent_to_drafts.value,
    PostStatus.publishing.value,
]

# Slots end this many minutes before window_end, so a 60 s worker poll (plus
# publish time) still lands inside the window. ponytail: constant, make it a
# rule column if Lee ever wants a different margin.
END_MARGIN_MINUTES = 15


@dataclass
class Slot:
    start_utc: datetime  # aware UTC
    local_day: date      # date in the rule's timezone


@dataclass
class PlanResult:
    slots: list[Slot] = field(default_factory=list)
    filled: list[Slot] = field(default_factory=list)
    unfilled: list[Slot] = field(default_factory=list)
    topup_drafts: list = field(default_factory=list)


def _bounds(posts_per_week: int, min_per_day: int, max_per_day: int) -> tuple[int, int]:
    """Effective (min, max) posts per day. posts_per_week is the truth: the daily range is a preference that
    widens when the weekly count does not fit in it (15 a week with max 2 a day -> up to 3 a day; 3 a week
    with min 1 a day -> no daily minimum)."""
    return min(min_per_day, posts_per_week // 7), max(max_per_day, -(-posts_per_week // 7))


def validate_rule_values(posts_per_week: int, min_per_day: int, max_per_day: int,
                         window_start: str, window_end: str, min_gap_minutes: int,
                         timezone_name: str) -> None:
    """Rule validation (PLAN §9a). Raises AppError 422 on the first violation."""
    def fail(field, msg):
        raise AppError("validation_error", f"{field}: {msg}", status=422)

    if not (1 <= posts_per_week <= 168):
        fail("posts_per_week", "must be between 1 and 168")
    if min_per_day < 0 or max_per_day < 1 or max_per_day > 24 or min_per_day > max_per_day:
        fail("min_per_day/max_per_day", "need 0 <= min_per_day <= max_per_day <= 24 (max at least 1)")
    max_per_day = _bounds(posts_per_week, min_per_day, max_per_day)[1]  # the weekly count wins over the daily range

    def minutes(value):
        try:
            h, m = value.strip().split(":")
            if not (0 <= int(h) <= 23 and 0 <= int(m) <= 59):
                raise ValueError(value)
            return int(h) * 60 + int(m)
        except Exception:
            fail("window", f"'{value}' must be local HH:MM")

    start_m, end_m = minutes(window_start), minutes(window_end)
    if start_m >= end_m:
        fail("window", f"window_start '{window_start}' must be before window_end '{window_end}'")
    if (end_m - start_m - END_MARGIN_MINUTES) < (max_per_day - 1) * min_gap_minutes:
        fail("window", f"too short for {max_per_day} posts/day with a {min_gap_minutes} min gap")
    if min_gap_minutes < 0:
        fail("min_gap_minutes", "must be >= 0")
    try:
        ZoneInfo(timezone_name)
    except Exception:
        fail("timezone", f"'{timezone_name}' is not a valid IANA timezone")


def _day_counts(rule, rng: random.Random) -> list[int]:
    """7 per-day counts: every day gets min_per_day; the remainder goes to
    distinct random days (never above max_per_day). Lee's numbers: exactly
    3 random days get 2."""
    lo, hi = _bounds(rule.posts_per_week, rule.min_per_day, rule.max_per_day)
    counts = [lo] * 7
    extra = rule.posts_per_week - 7 * lo
    while extra > 0:
        days = list(range(7))
        rng.shuffle(days)
        progressed = False
        for d in days:
            if extra == 0:
                break
            if counts[d] < hi:
                counts[d] += 1
                extra -= 1
                progressed = True
        if not progressed:
            break  # validation makes this unreachable
    return counts


def _pick_minutes(count: int, span: int, gap: int, rng: random.Random) -> list[int]:
    """`count` distinct minutes in [0, span] (inclusive), every gap >= `gap`.
    Random picks from the slack left after reserving (count-1)*gap, then spread by i*gap:
    always valid (validate_rule_values guarantees span >= (max_per_day-1)*gap)."""
    if count <= 0:
        return []
    step = max(gap, 1)
    slack = span - (count - 1) * step
    if slack < 0:  # cannot happen for a validated rule; stay evenly spaced rather than crash
        return [min(span, round(span / count * (i + 0.5))) for i in range(count)]
    return [p + i * step for i, p in enumerate(sorted(rng.randrange(slack + 1) for _ in range(count)))]


def make_slots(rule, start_day: date, now: datetime, rng: random.Random,
               day_targets: list[int] | None = None) -> list[Slot]:
    """7 days of random slots strictly inside the posting window.

    Pure: same rule + start_day + now + rng -> same slots. Drops any slot
    earlier than now + PLANNER_LEAD_MINUTES.
    """
    validate_rule_values(
        rule.posts_per_week, rule.min_per_day, rule.max_per_day,
        rule.window_start, rule.window_end, rule.min_gap_minutes, rule.timezone,
    )
    window = build_window(rule)
    tz = window.tz
    start_m = window.start.hour * 60 + window.start.minute
    end_m = window.end.hour * 60 + window.end.minute  # window end is inclusive
    span = end_m - start_m - END_MARGIN_MINUTES  # slots never in the last 15 min

    counts = list(day_targets) if day_targets is not None else _day_counts(rule, rng)
    lead = get_settings().PLANNER_LEAD_MINUTES
    cutoff = now + timedelta(minutes=lead)

    slots: list[Slot] = []
    day = start_day
    from app.services.window import is_quiet_day

    for i in range(len(counts)):  # 7 days, or fewer when plan_week got a shorter range
        for m in ([] if is_quiet_day(day) else _pick_minutes(counts[i], span, rule.min_gap_minutes, rng)):
            minute_of_day = start_m + m
            local_dt = datetime.combine(
                day, time(minute_of_day // 60, minute_of_day % 60), tzinfo=tz
            )
            start_utc = local_dt.astimezone(timezone.utc)
            if start_utc >= cutoff:  # drop slots earlier than now + lead
                slots.append(Slot(start_utc=start_utc, local_day=day))
        day = day + timedelta(days=1)
    return slots


def _rule_for(db: Session, profile_id: int, platform: str):
    from app.models import PostingRule

    return db.execute(
        select(PostingRule).where(PostingRule.model_profile_id == profile_id,
                                  PostingRule.platform == platform)
    ).scalar_one_or_none()


def _occupied_per_day(db: Session, rule, days: list[date]) -> dict[date, int]:
    """Posts already scheduled-or-beyond for each local day (rule tz)."""
    tz = ZoneInfo(rule.timezone)
    rows = db.execute(
        select(ContentPost).where(
            ContentPost.model_profile_id == rule.model_profile_id,
            ContentPost.platform == rule.platform,
            ContentPost.status.in_(OCCUPIED_STATUSES),
            ContentPost.planned_publish_at.isnot(None),
        )
    ).scalars().all()
    counts = {d: 0 for d in days}
    for post in rows:
        local_day = post.planned_publish_at.astimezone(tz).date()
        if local_day in counts:
            counts[local_day] += 1
    return counts


def _plan_post(db: Session, post, slot: Slot) -> None:
    """Apply the 'plan' transition: approved -> scheduled, planned_by='planner'."""
    from app.services.posts import apply_transition

    post.planned_publish_at = slot.start_utc
    post.planned_by = "planner"
    apply_transition(db, post, "plan", commit=False)
    post.updated_at = datetime.now(timezone.utc)
    db.add(post)


def _take(slots: list[Slot], taken: set[int], day: date | None = None):
    """Earliest free slot (on `day` if given), else None."""
    for slot in slots:
        if id(slot) in taken or (day is not None and slot.local_day != day):
            continue
        taken.add(id(slot))
        return slot
    return None


def _sibling_day(db: Session, post, tz) -> date | None:
    """Local day of an already-planned sibling (same group_key, other platform)."""
    sib = db.execute(
        select(ContentPost.planned_publish_at).where(
            ContentPost.group_key == post.group_key,
            ContentPost.platform != post.platform,
            ContentPost.planned_publish_at.isnot(None),
        ).limit(1)
    ).scalar_one_or_none()
    return sib.astimezone(tz).date() if sib else None


def _day_targets(rule, pattern: list[int], occupied: list[int]) -> list[int]:
    """New slots per day (one entry per planned day, 1-7) such that each day reaches min_per_day, follows the
    weekly pattern, stays <= max_per_day, and the total (occupied + new) never exceeds the pattern's total for
    those days (posts_per_week for a full week) - even when re-planning a part-filled range."""
    n = len(occupied)
    budget = max(0, sum(pattern[:n]) - sum(occupied))
    targets = [0] * n
    lo, hi = _bounds(rule.posts_per_week, rule.min_per_day, rule.max_per_day)
    for cap in ([lo] * n, pattern[:n], [hi] * n):
        for i in range(n):
            add = min(max(0, cap[i] - occupied[i] - targets[i]), budget)
            targets[i] += add
            budget -= add
    return targets


def _approve_now(db: Session, post, settings, why: str) -> bool:
    """Approve an automatic draft and give it a slot at once, then push a note saying so. The normal publish
    pre-flight (window, media, caption, connected account, platform enabled) still runs when it is due."""
    from app.services import AppError
    from app.services.notifications import notify
    from app.services.posts import _schedule_now, approve_post

    try:
        post = approve_post(db, post.id)
        if post.status == "approved":
            _schedule_now(db, post)
    except AppError:
        db.rollback()
        return False
    if settings.NOTIFY_NEW_DRAFTS:
        snippet = " ".join((post.caption or "").split())[:200]
        notify(db, "draft_auto_approved", f"auto:{post.id}", f"Auto-approved #{post.id} ({why}) · {post.platform} {post.content_type}",
               snippet, url=f"/posts/{post.id}")
    return True


def _auto_approve(db: Session, posts: list, settings) -> None:
    """Fully automatic platforms (Settings page): the AI drafts the planner just made are approved at once.
    Everything else (drafts made by hand, other platforms) still waits for a human."""
    for post in posts:
        if settings.auto_approve(post.platform):
            _approve_now(db, post, settings, "fully automatic")


def approve_stale_drafts(db: Session, now: datetime, limit: int = 20) -> int:
    """Settings 'Approve an unanswered automatic draft after N hours': AI-written drafts (source ai) that nobody
    approved or archived in time; drafts typed by hand (source manual) always wait. Returns how many were approved."""
    settings = get_settings()
    hours = settings.AUTO_APPROVE_AFTER_HOURS
    if hours <= 0:
        return 0
    rows = db.execute(select(ContentPost).where(
        ContentPost.status == "draft", ContentPost.source == "ai",
        ContentPost.created_at <= now - timedelta(hours=hours)).order_by(ContentPost.created_at).limit(limit)).scalars().all()
    return sum(_approve_now(db, p, settings, f"no answer in {hours} h") for p in rows if settings.platform_enabled(p.platform))


def covering_today(db: Session, rule, now: datetime) -> list[ContentPost]:
    """The posts that already cover today for this platform: planned/published today (rule tz), plus unplanned
    approved posts and drafts made today (they get a slot when approved, so a second draft would only pile up)."""
    tz = ZoneInfo(rule.timezone)
    today = now.astimezone(tz).date()
    midnight = datetime.combine(today, time.min, tzinfo=tz)  # a draft left over from an earlier day does not count
    rows = db.execute(select(ContentPost).where(
        ContentPost.model_profile_id == rule.model_profile_id, ContentPost.platform == rule.platform,
        (ContentPost.status.in_(OCCUPIED_STATUSES) & ContentPost.planned_publish_at.isnot(None))
        | (ContentPost.planned_publish_at.is_(None) & (
            (ContentPost.status == PostStatus.approved.value)
            | ((ContentPost.status == PostStatus.draft.value) & (ContentPost.created_at >= midnight)))))).scalars().all()
    return [p for p in rows if p.planned_publish_at is None or p.planned_publish_at.astimezone(tz).date() == today]


def _nothing_for_today(db: Session, rule, now: datetime) -> bool:
    return not covering_today(db, rule, now)


def _write_draft(db: Session, rule, client, settings, into: list) -> bool:
    """One automatic draft for the rule's platform (best effort; False when it failed)."""
    from app.models import Platform
    from app.schemas import RandomDraftRequest
    from app.services.random_draft import _notify_new_drafts, generate_random_drafts

    ig = rule.platform == "instagram"
    try:
        out = generate_random_drafts(db, RandomDraftRequest(
            platform=Platform(rule.platform), campaign="auto", count=1, profile_id=rule.model_profile_id,
            media_type="video" if rule.platform == "tiktok" else (
                None if settings.AUTO_DRAFT_MEDIA == "any" else settings.AUTO_DRAFT_MEDIA),
            include_used=settings.AUTO_DRAFT_INCLUDE_USED,
            both_platforms=settings.AUTO_DRAFT_BOTH_PLATFORMS and ig,
        ), client, announce=False, fanvue_twin=settings.AUTO_DRAFT_FANVUE_TWIN and ig,
            bundle=settings.AUTO_DRAFT_ALL_PLATFORMS and ig)
        into.extend(out["posts"])
        if settings.NOTIFY_NEW_DRAFTS:  # fully automatic platforms get the 'auto-approved' note instead
            _notify_new_drafts(db, [p for p in out["posts"] if not settings.auto_approve(p.platform)])
        return True
    except Exception as e:  # best-effort, never blocks the plan
        logger.warning("planner draft failed: %s", e)
        return False


def plan_week(db: Session, rule, now: datetime, rng: random.Random | None = None,
              start_day: date | None = None, client=None, days: int = 7) -> PlanResult:
    """Plan `days` days (1-7, default 7) from `start_day` (default tomorrow) for one (profile, platform) rule.
    Idempotent: running twice never double-schedules. Never approves."""
    if not isinstance(days, int) or not 1 <= days <= 7:
        raise AppError("validation_error", "days: must be between 1 and 7", status=422)
    rng = rng or random.Random()
    tz = ZoneInfo(rule.timezone)
    settings = get_settings()

    validate_rule_values(
        rule.posts_per_week, rule.min_per_day, rule.max_per_day,
        rule.window_start, rule.window_end, rule.min_gap_minutes, rule.timezone,
    )

    if rule.platform == "fanvue" and settings.platform_enabled("fanvue"):  # Instagram posts without a Fanvue copy get one
        from app.services.random_draft import _notify_new_drafts, backfill_fanvue_copies

        try:
            copies = backfill_fanvue_copies(db, rule.model_profile_id)
            if copies and settings.NOTIFY_NEW_DRAFTS:
                _notify_new_drafts(db, [p for p in copies if not settings.auto_approve(p.platform)])
            _auto_approve(db, copies, settings)
        except Exception as e:  # best-effort, never blocks the plan
            db.rollback()
            logger.warning("fanvue copies failed: %s", e)

    if start_day is None:
        # default: tomorrow in the rule tz (today counts only for slots after now+lead)
        start_day = (now.astimezone(tz) + timedelta(days=1)).date()

    week_days = [start_day + timedelta(days=i) for i in range(days)]
    occupied = _occupied_per_day(db, rule, week_days)

    # Day targets reduced by posts that are already scheduled/published
    # One day pattern per (profile, week), shared by every platform, so mirrored
    # siblings find a slot on the same day (Lee: same 10 posts on each platform).
    pattern = _day_counts(rule, random.Random(f"{rule.model_profile_id}:{start_day.isoformat()}"))
    targets = _day_targets(rule, pattern, [occupied[d] for d in week_days])
    slots = make_slots(rule, start_day, now, rng, day_targets=targets)

    result = PlanResult(slots=slots)
    taken: set[int] = set()

    # Candidate posts: approved, never planned, planner-owned slot to be.
    # Posts where planned_by='user' (they have a planned time) and posts past
    # approval are never touched.
    candidates = db.execute(
        select(ContentPost).where(
            ContentPost.model_profile_id == rule.model_profile_id,
            ContentPost.platform == rule.platform,
            ContentPost.status == PostStatus.approved.value,
            ContentPost.planned_publish_at.is_(None),
        ).order_by(ContentPost.created_at.asc())
    ).scalars().all()
    # When the app publishes by itself, a post that pre-flight will always refuse (wrong media
    # type, no media, ...) would only fail at its slot: leave it approved and unplanned.
    from app.services.publishing import asset_is_publishable, publishing_mode
    if publishing_mode() in ("live", "dry_run"):
        candidates = [p for p in candidates if asset_is_publishable(p)[0]]

    # Mirrored groups first (oldest group first), then singletons (oldest first):
    # both platforms walk their groups in the same order over the same day
    # pattern, and a post whose sibling is already planned is pinned to that day.
    group_age: dict[str, datetime] = {}
    for p in candidates:
        if p.group_key:
            group_age[p.group_key] = min(group_age.get(p.group_key, p.created_at), p.created_at)
    ordered = sorted(
        candidates,
        key=lambda p: (0, group_age[p.group_key], p.created_at) if p.group_key else (1, p.created_at, p.created_at),
    )
    for post in ordered:
        day = _sibling_day(db, post, tz) if post.group_key else None
        slot = _take(slots, taken, day) if day else None
        if slot is None:
            if day is not None:
                logger.warning("planner: no free %s slot on %s for group %s; using next free slot",
                               post.platform, day, post.group_key)
            slot = _take(slots, taken)
        if slot is None:
            break
        _plan_post(db, post, slot)
        result.filled.append(slot)

    result.unfilled = [s for s in slots if id(s) not in taken]

    # ---- Optional AI draft top-up: DRAFTS only, never approved; per-run cap
    # 'All platforms' mode drafts everything from the Instagram rule, so TikTok/Fanvue rules do not top up themselves
    if rule.auto_topup and client is not None and result.unfilled \
            and settings.PLANNER_MAX_TOPUP_PER_DAY > 0 \
            and not (settings.AUTO_DRAFT_ALL_PLATFORMS and rule.platform != "instagram"):
        from app.schemas import RandomDraftRequest
        from app.models import Platform
        from app.services.random_draft import _notify_new_drafts, generate_random_drafts

        remaining_cap = settings.PLANNER_MAX_TOPUP_PER_DAY
        while remaining_cap > 0 and result.unfilled:
            result.unfilled.pop(0)
            if not _write_draft(db, rule, client, settings, result.topup_drafts):
                break
            remaining_cap -= 1

    # ---- Daily check, per platform: nothing planned for today and no draft waiting -> one draft
    if client is not None and settings.PLANNER_MAX_TOPUP_PER_DAY > 0 and not result.topup_drafts \
            and _nothing_for_today(db, rule, now):  # no per-rule switch: every active platform gets its daily draft
        _write_draft(db, rule, client, settings, result.topup_drafts)

    _auto_approve(db, result.topup_drafts, settings)

    # ---- slots_unfilled push: unfilled slots within 48 h, deduped per day
    if result.unfilled:
        first = min(s.start_utc for s in result.unfilled)
        within_48h = [s for s in result.unfilled if s.start_utc <= first + timedelta(hours=48)]
        if within_48h:
            from app.services.notifications import notify

            first_day = sorted({s.local_day for s in within_48h})[0]
            description = ", ".join(
                s.start_utc.astimezone(tz).strftime("%H:%M")
                for s in sorted(within_48h, key=lambda s: s.start_utc)
            )
            notify(db, "slots_unfilled",
                   f"slots:{rule.model_profile_id}:{rule.platform}:{first_day.isoformat()}",
                   "Empty posting slots",
                   f"{len(within_48h)} slot(s) on the plan have no approved post ({description}).",
                   url="/planner")
            db.commit()

    db.commit()
    return result
