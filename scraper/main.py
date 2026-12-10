"""One scrape pass. Started hourly by the bot's Cloudflare cron: python -m scraper.main"""
import html
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import requests

from . import dedupe, summarizer
from .db import DB
from .matcher import match
from .normalize import find_neighborhood
from .notifier import Telegram
from .sources import facebook, homeless, http_session, komo, yad2

log = logging.getLogger("scraper")
MAX_DETAIL_FETCHES = 30   # per source per run; new listings beyond this are matched on list data only
FAILS_BEFORE_WARNING = 3
WARN_AGAIN_AFTER = timedelta(hours=24)
BACKFILL_LIMIT = 10       # existing listings sent per source when a search is first seen
APIFY_MARGIN_USD = 0.3    # stop paid sources this close to the monthly Apify limit, before Apify blocks the account
PACE_HEAD_START_USD = 0.25  # spending may run this far ahead of the even monthly pace
REGROUP_DAYS = 90         # how far back each scan re-checks duplicate groups


def enabled_sources():
    sources = [homeless, komo]
    if os.environ.get("APIFY_TOKEN"):
        sources.insert(0, yad2)
        if facebook.groups():
            sources.append(facebook)
    return sources


def due(src, db: DB) -> bool:
    """Paid sources run every EVERY_HOURS (0 = never); free ones every pass."""
    every = getattr(src, "EVERY_HOURS", 1)
    if every <= 0:
        return False
    last = db.kv_get(f"last_run:{src.NAME}")
    if last:
        hours = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() / 3600
        if hours < every - 0.25:  # small slack: the cron fires at :07 but runs take a few minutes
            return False
    return True


def paced_allowance(limit: float, start: str | None, end: str | None, now: datetime | None = None) -> float:
    """How much of the monthly budget may be spent by now so it lasts the whole cycle.

    Spending follows a straight line from the cycle start to its end, plus a small head start so the
    first runs of a cycle aren't blocked. Paid sources skip a pass whenever spending is ahead of the line,
    which makes them run as often as the budget allows and no more.
    """
    usable = limit - APIFY_MARGIN_USD
    try:
        s = datetime.fromisoformat(start.replace("Z", "+00:00"))
        e = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return usable  # cycle unknown: fall back to the plain limit
    now = now or datetime.now(timezone.utc)
    elapsed = min(max((now - s) / (e - s), 0.0), 1.0)
    return min(usable, usable * elapsed + PACE_HEAD_START_USD)


def apify_budget_ok(db: DB, tg: Telegram, admin) -> bool:
    """False when this cycle's Apify usage is near the plan limit; tells the admin once per cycle."""
    try:
        r = requests.get("https://api.apify.com/v2/users/me/limits", timeout=30,
                         headers={"Authorization": f"Bearer {os.environ['APIFY_TOKEN']}"})
        r.raise_for_status()
        data = r.json()["data"]
    except Exception:
        log.warning("could not read Apify usage; running anyway", exc_info=True)
        return True
    used = data.get("current", {}).get("monthlyUsageUsd") or 0
    limit = data.get("limits", {}).get("maxMonthlyUsageUsd") or 5
    cycle = data.get("monthlyUsageCycle") or {}
    cycle_end = cycle.get("endAt", "")
    allowed = paced_allowance(limit, cycle.get("startAt"), cycle_end)
    log.info("apify usage %.2f / %.2f USD, pace allows %.2f now (cycle ends %s)",
             used, limit, allowed, cycle_end[:10])
    if used < limit - APIFY_MARGIN_USD:
        if used >= allowed:
            log.info("apify: ahead of the monthly pace, skipping paid sources this pass")
            return False
        return True
    if admin and db.kv_get("apify_budget_notice") != cycle_end:
        db.kv_set("apify_budget_notice", cycle_end)
        tg.send_text(admin, f"💸 התקציב החודשי של Apify כמעט נגמר ({used:.2f}$ מתוך {limit:.0f}$).\n"
                            f"יד2 ופייסבוק מושהים עד {cycle_end[:10] or 'תחילת החודש הבא'}. הומלס וקומו ממשיכים כרגיל.")
    return False


def warn_failure(db: DB, tg: Telegram, admin, name: str, fails: int, error: Exception):
    """Tell the admin about a failing source, then again once a day while it keeps failing."""
    key = f"fail_notice:{name}"
    last = db.kv_get(key)
    if last and datetime.now(timezone.utc) - datetime.fromisoformat(last) < WARN_AGAIN_AFTER:
        return
    db.kv_set(key, datetime.now(timezone.utc).isoformat())
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status in (401, 403) and "apify" in str(error):
        reason = ("הטוקן של Apify לא תקין (כנראה הוחלף או בוטל).\n"
                  "צריך טוקן חדש מ-Apify ← Settings ← API &amp; Integrations, "
                  "ולעדכן אותו ב-GitHub בסוד APIFY_TOKEN.")
    else:
        reason = f"<code>{html.escape(str(error)[:300])}</code>"
    tg.send_text(admin, f"⚠️ המקור {name} נכשל {fails} פעמים ברצף.\n{reason}")


def run_source(src, db: DB, tg: Telegram, session, searches, recent, admin):
    """Returns True when the source was fetched successfully."""
    fail_key = f"fails:{src.NAME}"
    try:
        items = src.fetch(session, searches)
        if not items and getattr(src, "EMPTY_IS_ERROR", False):  # an empty board: page changed or blocked
            raise RuntimeError("no listings returned")
    except Exception as e:
        fails = (db.kv_get(fail_key) or 0) + 1
        db.kv_set(fail_key, fails)
        log.exception("%s failed (%d in a row)", src.NAME, fails)
        if admin and fails >= FAILS_BEFORE_WARNING:
            warn_failure(db, tg, admin, src.NAME, fails, e)
        return False
    db.kv_set(fail_key, 0)

    known = db.known_ids(src.NAME, [i.source_id for i in items])
    new = [i for i in items if i.source_id not in known]
    # first listings ever seen from this source are stored quietly (backfill sends the matching ones)
    bootstrap = not db.source_listings(src.NAME, days=3650, limit=1)
    log.info("%s: %d listings, %d new%s", src.NAME, len(items), len(new), " (bootstrap)" if bootstrap else "")

    for n, listing in enumerate(new):
        if src.NEEDS_DETAILS and n < MAX_DETAIL_FETCHES:
            try:
                src.enrich(session, listing)
                time.sleep(1)
            except Exception:
                log.warning("details failed for %s %s", src.NAME, listing.source_id, exc_info=True)

        if not listing.neighborhood:  # e.g. Yad2/Homeless left it empty but the text says "ברובע י"ז"
            listing.neighborhood = find_neighborhood(listing.text())
        group_id = dedupe.find_group(listing, recent)
        db.add_listing(listing, group_id)
        recent.insert(0, listing)
        if bootstrap:
            continue

        if group_id and db.group_alerts(listing.group_id):
            continue  # same apartment already alerted: never send it again

        alert_searches(listing, db, tg, searches, recent)

    return True


def backfill(source: str, db: DB, tg: Telegram, searches, recent):
    """A search seen for the first time gets the matching listings that already exist, up to BACKFILL_LIMIT."""
    pending = [s for s in searches if not db.kv_get(f"backfill:{s['id']}:{source}")]
    if not pending:
        return
    existing = db.source_listings(source)
    if not existing:  # nothing collected yet; try again next run
        return
    for s in pending:
        matches = [(l, m) for l in existing if (m := match(l, s))]
        matches.sort(key=lambda lm: not lm[1].full)  # full matches first, newest first within each
        sent = 0
        for listing, m in matches:
            if sent >= BACKFILL_LIMIT:
                break
            alert = db.add_alert(s["chat_id"], listing, s["id"])
            if not alert:
                continue
            try:
                median = dedupe.median_price(listing, recent)
                msg_id = tg.send_alert(s["chat_id"], listing, m, summarizer.summarize(listing, median), median, alert["id"])
                db.update("alerts", {"message_id": msg_id}, id=alert["id"])
                sent += 1
            except Exception:
                log.exception("backfill alert to %s failed", s["chat_id"])
        log.info("backfill %s search %s: %d sent", source, s["id"], sent)
        db.kv_set(f"backfill:{s['id']}:{source}", True)


def alert_searches(listing, db: DB, tg: Telegram, searches, recent):
    matches = {}
    for s in searches:
        m = match(listing, s)
        # one alert per user; prefer a search that matches fully
        if m and (s["chat_id"] not in matches or (m.full and not matches[s["chat_id"]].full)):
            matches[s["chat_id"]] = m
    if not matches:
        return
    median = dedupe.median_price(listing, recent[1:])
    summary = summarizer.summarize(listing, median)
    for chat_id, m in matches.items():
        alert = db.add_alert(chat_id, listing, m.search_id)
        if not alert:
            continue
        try:
            msg_id = tg.send_alert(chat_id, listing, m, summary, median, alert["id"])
            db.update("alerts", {"message_id": msg_id}, id=alert["id"])
        except Exception:
            log.exception("alert to %s failed", chat_id)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    db = DB(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
    tg = Telegram(os.environ["TELEGRAM_BOT_TOKEN"])
    admin = os.environ.get("ADMIN_CHAT_ID")
    searches = db.active_searches()
    recent = db.recent_listings()
    session = http_session()
    log.info("%d active searches, %d recent listings", len(searches), len(recent))
    budget_ok = None
    for src in enabled_sources():
        if getattr(src, "PAID", False):
            if not searches or not due(src, db):
                log.info("%s: skipped this pass", src.NAME)
                continue
            if budget_ok is None:
                budget_ok = apify_budget_ok(db, tg, admin)
            if not budget_ok:
                continue
            db.kv_set(f"last_run:{src.NAME}", datetime.now(timezone.utc).isoformat())
        if run_source(src, db, tg, session, searches, recent, admin):
            backfill(src.NAME, db, tg, searches, recent)
    # Merge missed duplicates and split groups that held two apartments. A group's first listing may be
    # older than the window: bring it in, so its group isn't broken up for lack of it.
    window = db.recent_listings(days=REGROUP_DAYS)
    anchors = {l.group_id for l in window if l.group_id} - {l.id for l in window}
    changes = dedupe.regroup(window + db.listings_by_ids(anchors))
    if changes:
        db.set_groups(changes)
        log.info("regrouped %d listings: %s", len(changes), changes)
    db.kv_set("last_scan_finished", datetime.now(timezone.utc).isoformat())  # shown on the dashboard


if __name__ == "__main__":
    main()
