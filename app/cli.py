"""CLI commands for database initialization and media sync."""

import sys
from pathlib import Path

import click
from sqlalchemy import inspect as sa_inspect
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from app.config import get_settings
from app.db import Base, get_engine, init_db, session_scope
from app.seed import seed_all


@click.group()
def cli():
    """Summer AI Content Automation CLI."""
    pass


@cli.command()
def init_db() -> None:
    """Initialize database: create tables, run migrations, seed data."""
    settings = get_settings()

    # Ensure data directory exists
    data_dir = Path(settings.DATABASE_URL.replace("sqlite:///", "")).parent
    data_dir.mkdir(parents=True, exist_ok=True)

    # Ensure media directories exist
    settings.MEDIA_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    if settings.MEDIA_SYNC_DIR:
        settings.MEDIA_SYNC_DIR.mkdir(parents=True, exist_ok=True)

    # Run Alembic migrations (creates all tables). Only falls back to
    # create_all+stamp for legacy DBs that were built without Alembic.
    alembic_cfg = AlembicConfig("alembic.ini")
    try:
        alembic_command.upgrade(alembic_cfg, "head")
    except Exception as e:
        engine = get_engine()
        if "alembic_version" in sa_inspect(engine).get_table_names():
            # A tracked database whose upgrade failed: stamping it "current" would hide missing columns forever.
            click.echo(f"Migration failed, database left as it was: {e}", err=True)
            sys.exit(1)
        Base.metadata.create_all(engine)
        alembic_command.stamp(alembic_cfg, "head")

    # Seed data
    with session_scope() as db:
        result = seed_all(db)
        click.echo(f"Seeded: {result['categories']} categories, {result['profiles']} profiles")

    click.echo("Database initialized successfully!")


@cli.command()
def sync_media() -> None:
    """Sync media from MEDIA_SYNC_DIR."""
    from app.services.assets import sync_media_dir

    settings = get_settings()
    if not settings.MEDIA_SYNC_DIR:
        click.echo("MEDIA_SYNC_DIR not configured", err=True)
        sys.exit(1)

    from app.services import AppError

    with session_scope() as db:
        try:
            result = sync_media_dir(db)
        except AppError as e:  # e.g. disk_low: nothing was registered
            click.echo(e.message, err=True)
            sys.exit(1)
        click.echo(f"Sync complete: {result['added']} added, {result['skipped']} skipped")


@cli.command()
@click.option("--profile", "profile_id", default=1, type=int, show_default=True)
@click.option("--platform", default="instagram", show_default=True)
@click.option("--seed", "seed", default=None, type=int,
              help="RNG seed for deterministic runs (e.g. reviews)")
def plan_week(profile_id: int, platform: str, seed) -> None:
    """Plan the next 7 days for one (profile, platform) rule (PLAN §9a)."""
    import random as _random
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from sqlalchemy import select as _select

    from app.models import PostingRule
    from app.db import utcnow
    from app.services.planner import plan_week as _plan_week

    with session_scope() as db:
        rule = db.execute(
            _select(PostingRule).where(PostingRule.model_profile_id == profile_id,
                                       PostingRule.platform == platform)
        ).scalar_one_or_none()
        if not rule:
            click.echo(f"No posting rule for profile {profile_id} / {platform}", err=True)
            sys.exit(1)
        rng = _random.Random(seed) if seed is not None else None
        result = _plan_week(db, rule, utcnow(), rng=rng)
        click.echo(
            f"[{platform}] slots={len(result.slots)} filled={len(result.filled)} "
            f"unfilled={len(result.unfilled)} topup_drafts={len(result.topup_drafts)}"
        )
        tz = ZoneInfo(rule.timezone)
        day = (utcnow().astimezone(tz) + timedelta(days=1)).date()
        for _i in range(7):
            times = [s.start_utc.astimezone(tz).strftime("%H:%M")
                     for s in sorted(result.slots, key=lambda s: s.start_utc) if s.local_day == day]
            click.echo(f"  {day.isoformat()}: {', '.join(times) or '-'} ({'filled' if times else 'unfilled'})")
            day = day + timedelta(days=1)


@cli.command()
@click.option("--profile", "profile_id", default=1, type=int, show_default=True)
@click.option("--write", is_flag=True, help="Really write the drafts (default: only explain what is blocking)")
def daily_check(profile_id: int, write: bool) -> None:
    """Per platform: does today need a draft? Prints the posts already covering today; --write makes the drafts."""
    from sqlalchemy import select as _select
    from zoneinfo import ZoneInfo

    from app.api.dependencies import get_claude_client
    from app.db import utcnow
    from app.models import PostingRule
    from app.services.planner import covering_today, plan_week as _plan_week

    now = utcnow()
    settings = get_settings()
    click.echo(f"mode={settings.PUBLISHING_MODE} cap/day={settings.PLANNER_MAX_TOPUP_PER_DAY} "
               f"media={settings.AUTO_DRAFT_MEDIA} reuse_used={settings.AUTO_DRAFT_INCLUDE_USED}")
    with session_scope() as db:
        rules = db.execute(_select(PostingRule).where(PostingRule.model_profile_id == profile_id,
                                                      PostingRule.is_active == True)).scalars().all()  # noqa: E712
        for rule in sorted(rules, key=lambda r: r.platform != "instagram"):
            covering = covering_today(db, rule, now)
            line = ", ".join(f"#{p.id} {p.status}" for p in covering) or "nothing"
            click.echo(f"[{rule.platform}] enabled={settings.platform_enabled(rule.platform)} covered by: {line}")
            if write:
                res = _plan_week(db, rule, now, start_day=now.astimezone(ZoneInfo(rule.timezone)).date(),
                                 client=get_claude_client())
                click.echo(f"  drafts written: {[p.id for p in res.topup_drafts]}")


def worker_lock(settings):
    """Non-blocking exclusive lock on `<database file>.worker.lock` -> open file, or None if another
    worker holds it."""
    import tempfile
    from pathlib import Path

    url = settings.DATABASE_URL
    path = Path(url[len("sqlite:///"):] + ".worker.lock") if url.startswith("sqlite:///") \
        else Path(tempfile.gettempdir()) / "summer-worker.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


@cli.command()
@click.option("--once", "once", is_flag=True, help="Run one iteration and exit (for tests).")
def worker(once) -> None:
    """The one background process: poll the DB, publish/remind per PUBLISHING_MODE."""
    from app.logging_setup import configure_logging

    configure_logging()
    settings = get_settings()
    interval = settings.WORKER_INTERVAL_SECONDS

    if settings.PUBLISHING_MODE == "live" and not settings.live_publishing_ready:
        click.echo(
            "PUBLISHING_MODE=live needs PUBLIC_BASE_URL (https://), TOKEN_ENCRYPTION_KEY "
            "and MEDIA_URL_SECRET. Refusing to start (PLAN §2).",
            err=True,
        )
        sys.exit(1)
    if settings.PUBLISHING_MODE == "reminders" and not settings.notify_configured:
        click.echo(
            f"PUBLISHING_MODE=reminders needs a push channel: NOTIFY_PROVIDER={settings.NOTIFY_PROVIDER} "
            "has no credentials. Refusing to start (PLAN §9b).",
            err=True,
        )
        sys.exit(1)

    import signal
    import threading

    from app.services import accounts as _accounts

    lock = worker_lock(settings)  # held until the process exits (the OS frees it even on a crash)
    if lock is None:
        click.echo("Another worker is already running for this database. Refusing to start: two workers "
                   "would both refresh the Fanvue token and Fanvue would revoke the connection.", err=True)
        sys.exit(1)
    _accounts.is_worker = True  # the only process that refreshes rotating (Fanvue) tokens

    from app.platforms import http_client
    from app.services.scheduler import run_forever

    stop = threading.Event()

    def request_stop(signum, frame):  # finish the current iteration, then exit cleanly
        click.echo("Stop requested - finishing the current iteration...")
        stop.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK = Ctrl+Break on Windows
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), request_stop)

    click.echo(f"Worker started: interval={interval}s mode={settings.PUBLISHING_MODE}")
    http = http_client(settings)  # one shared client for the whole run
    try:
        run_forever(stop, interval, http=http, once=once, echo=click.echo)
    finally:
        http.close()
    click.echo("Worker stopped cleanly.")


@cli.command()
@click.option("--yes", is_flag=True, help="Really delete. Without it the command only counts.")
def delete_published(yes) -> None:
    """Delete the records of every PUBLISHED post, so their media can be drafted again.

    Permanent. The live posts on Instagram/TikTok/Fanvue are NOT touched; only the studio's record of them goes
    (caption, link, stats). Drafts, approved, scheduled and archived posts are kept. A copy of the database file is
    saved next to it first.
    """
    import shutil
    from collections import Counter
    from datetime import datetime

    from sqlalchemy import select as _select

    from app.models import ContentPost

    with session_scope() as db:
        posts = db.execute(_select(ContentPost).where(ContentPost.status == "published")).scalars().all()
        counts = Counter(p.platform for p in posts)
        click.echo(f"{len(posts)} published posts: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"))
        if not posts or not yes:
            if posts:
                click.echo("Nothing deleted. Run again with --yes to delete them (this cannot be undone).")
            return
        url = get_settings().DATABASE_URL
        if url.startswith("sqlite:///"):
            src = Path(url[len("sqlite:///"):])
            backup = src.with_name(f"{src.name}.before-delete-published-{datetime.now():%Y%m%d-%H%M%S}")
            shutil.copy2(src, backup)
            click.echo(f"Database copy saved: {backup}")
        for post in posts:
            db.delete(post)
    click.echo(f"Deleted {len(posts)} published post records. Their media can be used again.")


@cli.command()
def notify_test() -> None:
    """Send a test push via the configured NOTIFY_PROVIDER."""
    from app.services.notifications import configured, send_test

    settings = get_settings()
    if not configured(settings):
        click.echo(
            f"NOTIFY_PROVIDER={settings.NOTIFY_PROVIDER} has no credentials set. "
            "See .env.example (PLAN §9b).",
            err=True,
        )
        sys.exit(1)
    with session_scope() as db:
        ok = send_test(db)
    click.echo("Test notification sent." if ok else "Provider refused - check the log.")


@cli.command()
@click.option("--days", default=7, show_default=True, help="Refresh tokens that expire within this many days.")
def refresh_tokens(days) -> None:
    """Refresh platform tokens that are close to expiry (the worker does this automatically in B6)."""
    from datetime import timedelta

    from app.db import utcnow
    from app.platforms import PlatformError, http_client
    from app.services import accounts

    http = http_client()
    with session_scope() as db:
        due = accounts.accounts_expiring(db, utcnow(), timedelta(days=days))
        if not due:
            click.echo("Nothing to refresh.")
        for acct in due:
            if acct.platform in accounts.WORKER_ONLY_REFRESH:
                click.echo(f"{acct.platform} @{acct.username}: skipped - only the worker refreshes it")
                continue
            try:
                accounts.refresh_account(db, acct, http)
                click.echo(f"{acct.platform} @{acct.username}: refreshed, now expires {acct.token_expires_at:%Y-%m-%d}")
            except PlatformError as e:
                click.echo(f"{acct.platform} @{acct.username}: {e.code} - {accounts.sanitize(e.message)}", err=True)


if __name__ == "__main__":
    cli()