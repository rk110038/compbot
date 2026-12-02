"""Background jobs: discover, enter, check inbox, maintenance. Each job is single-flight (one at a time)."""
from __future__ import annotations

import collections
import logging
import random
import threading
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import defer

from . import llm
from .analyse import COMP_URL_HINT, NEEDS_ANSWERS_RE, NON_ENTRY_URL_HINT, Analysis, apply_analysis, analyse, \
    registrable_domain
from .config import get_config
from .db import (
    DISK_BUSY_MESSAGE,
    SOURCE_LABELS,
    Competition,
    Email,
    EntryAttempt,
    JobRun,
    Listing,
    disk_stalled,
    disk_status,
    entries_today,
    get_profile,
    get_settings,
    get_state,
    is_busy_error,
    log_event,
    session_scope,
    set_state,
    utcnow,
)
from .dedup import HUB_MIN_COMPS, Candidate, Matcher, canonical_url, is_generic_path, recent_comps, title_similarity, \
    title_tokens
from .entry.forms import Ctx
from .sources import cdb, ct, flaresolverr, mse
from .sources.common import as_post

log = logging.getLogger("compbot.jobs")

_locks = {name: threading.Lock() for name in ("discover", "enter", "inbox", "maintenance")}
_stops = {name: threading.Event() for name in _locks}  # set by the Stop button; jobs check it between steps
_halted: set[str] = set()  # jobs that actually stopped early because of it
_progress: dict[str, str] = {}
_between: dict[str, tuple[str, float, float | None]] = {}  # job -> (what it's doing, since, until), for the Live page


def is_running(name: str) -> bool:
    return _locks[name].locked()


def progress(name: str) -> str:
    return _progress.get(name, "")


def between(name: str) -> dict | None:
    """What a running job is doing outside the browser (saving, waiting out the delay...), with epoch times."""
    v = _between.get(name)
    return {"what": v[0], "since": v[1], "until": v[2]} if v else None


def _step(name: str, what: str, seconds: float | None = None) -> None:
    now = time.time()
    _between[name] = (what, now, now + seconds if seconds else None)


def request_stop(name: str) -> bool:
    """Ask a running job to stop at its next safe point. False if it isn't running."""
    if not is_running(name):
        return False
    _stops[name].set()
    return True


def stop_requested(name: str) -> bool:
    return is_running(name) and _stops[name].is_set()


def _should_stop(name: str) -> bool:
    if _stops[name].is_set():
        _halted.add(name)
        return True
    return False


def _wait(name: str, seconds: float) -> None:
    """Sleep between steps, but wake as soon as the job is asked to stop."""
    left = seconds
    while left > 0 and not _stops[name].is_set():
        chunk = min(0.5, left)
        time.sleep(chunk)
        left -= chunk


def today_local() -> date:
    return datetime.now(ZoneInfo(get_config().tz)).date()


def _run(name: str, fn, *args, _held: bool = False, _note: str | None = None, **kwargs) -> str:
    """Run a job under its single-flight lock. `_held=True` means the caller already acquired the lock."""
    lock = _locks[name]
    if not _held and not lock.acquire(blocking=False):
        return f"{name} is already running"
    run_id = None
    _stops[name].clear()
    _halted.discard(name)
    try:
        if disk_stalled():
            # A write is stuck on the disk: starting now would just queue behind it and look like a hung run.
            msg = f"{name} not started: " + (disk_status() or {}).get("message", "the disk holding /data is stuck")
            log.warning(msg)
            return msg
        with session_scope() as s:
            jr = JobRun(job=name)
            s.add(jr)
            if _note:
                log_event(s, "user", _note)
            s.flush()
            run_id = jr.id
        summary = fn(*args, **kwargs) or ""
        stopped = name in _halted
        if stopped and "stopped by you" not in summary:
            summary += " - stopped by you"
        with session_scope() as s:
            jr = s.get(JobRun, run_id)
            jr.finished_at, jr.status, jr.summary = utcnow(), "stopped" if stopped else "ok", summary[:2000]
        return summary
    except Exception as exc:  # noqa: BLE001
        why = f"{type(exc).__name__}: {exc}"
        if is_busy_error(exc):
            why = "Stopped: " + DISK_BUSY_MESSAGE
            log.warning("%s stopped: database busy (%s)", name, exc)
        else:
            log.exception("%s failed", name)
        try:
            with session_scope() as s:
                if run_id:
                    jr = s.get(JobRun, run_id)
                    jr.finished_at, jr.status, jr.summary = utcnow(), "error", why[:2000]
                log_event(s, "system", f"{name} job failed: {why}", "error")
        except Exception:  # noqa: BLE001
            log.warning("couldn't record that %s failed (database still busy)", name)
        return f"error: {why}"
    finally:
        _progress.pop(name, None)
        _between.pop(name, None)
        _stops[name].clear()
        lock.release()


def start(name: str, fn, *args, _note: str | None = None, **kwargs) -> bool:
    """Atomically reserve the job lock, then run `fn` in a background thread. False if already running."""
    lock = _locks[name]
    if not lock.acquire(blocking=False):
        return False
    try:
        threading.Thread(target=_run, args=(name, fn, *args), kwargs={"_held": True, "_note": _note, **kwargs},
                         daemon=True, name=f"job-{name}").start()
    except Exception:
        lock.release()
        raise
    return True


def run_in_background(name: str, note: str | None = None) -> bool:
    """Start a job in a background thread; `note` is logged with it (from the job thread, so a slow disk can't
    hold up the web page that asked for it)."""
    target = {"discover": _discover, "enter": _enter, "inbox": _inbox, "maintenance": _maintenance}[name]
    return start(name, target, _note=note)


# --------------------------------------------------------------------------- discovery

def run_discovery() -> str:
    flaresolverr.reset_solved()  # the run summary counts only this run's FlareSolverr pages
    return _run("discover", _discover)


def _discover() -> str:
    with session_scope() as s:
        settings = get_settings(s)
        known = set(s.scalars(select(Listing.source_id)).all()) | set(s.scalars(select(Competition.source_id)).all())
        last = get_state(s, "mse_last_run")
        blocked = blocked_domains(s)
        comps, comp_sources = recent_comps(s, today_local())
    matcher = Matcher(comps, comp_sources)
    since = mse.default_since(datetime.fromisoformat(last) if last else None, int(settings.get("backfill_days", 14)))
    _progress["discover"] = "Fetching threads from MSE"
    threads = mse.fetch_threads(known, since)
    mse_via = sum(flaresolverr.solved_counts().values())
    counts: dict[str, int] = {}
    use_llm = llm.enabled(settings) and settings.get("llm_for_posts", True)
    eff = dict(settings, _ai_answers=bool(llm.enabled(settings) and settings.get("ai_answers", True)))
    for i, t in enumerate(reversed(threads), 1):  # oldest first so ids increase with time
        if _should_stop("discover"):
            break
        _progress["discover"] = f"Analysing {i}/{len(threads)}"
        a = analyse(t["title"], t["body"], eff, today_local())
        _unblock_check(a, blocked)
        if use_llm and a.status == "manual" and a.method in ("unknown", "web_form") and not a.answers:
            hint = llm.analyse_post(t["title"], a.text, a.entry_urls + a.other_links, settings)
            if hint:
                if hint.get("entry_url") and not a.entry_urls:
                    a.entry_urls = [hint["entry_url"]]
                    a.promoter_domain = registrable_domain(hint["entry_url"])
                if hint.get("answers") and isinstance(hint["answers"], list):
                    a.answers = [str(x) for x in hint["answers"] if str(x).strip()][:5]
                if a.entry_urls and (a.answers or not a.question) and hint.get("method") == "web_form":
                    a.method, a.status, a.reason = "web_form", "queued", "Web form (post analysed by LLM)"
        listing = {"source": "mse", "source_id": t["source_id"], "url": t["url"], "title": t["title"],
                   "posted_at": t["posted_at"], "closes_precise": True}
        outcome = _add_listing(listing, t["title"], a, matcher)
        counts[outcome] = counts.get(outcome, 0) + 1
    done = sum(counts.values())
    summary = f"MSE: {len(threads)} new threads{_via(mse_via)}: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
    if done < len(threads):
        summary += f" - stopped by you after {done} of {len(threads)}, the rest are picked up next run"
    with session_scope() as s:
        if done == len(threads):  # a stopped run leaves the rest to be picked up next time
            set_state(s, "mse_last_run", datetime.now(timezone.utc).replace(tzinfo=None).isoformat())

    for name, fetch in (("ct", ct.fetch_listings), ("cdb", cdb.fetch_listings)):
        part = _discover_source(name, fetch, settings, eff, known, blocked, matcher)
        if part:
            summary += f"; {part}"
    with session_scope() as s:
        expired = _expire(s)
        if expired:
            summary += f"; {expired} expired"
        log_event(s, "discovery", summary, "success")
    return summary


def _via(pages: int) -> str:
    """'(2 pages via FlareSolverr)' when a listing site showed a bot check and FlareSolverr got past it."""
    if not pages:
        return ""
    return f" ({pages} page{'s' if pages != 1 else ''} via FlareSolverr)"


def _unblock_check(a: Analysis, blocked: set[str]) -> None:
    if a.status == "queued" and a.method == "web_form" and a.entry_urls and all(
            registrable_domain(u) in blocked for u in a.entry_urls):
        a.status, a.reason = "manual", "This site has blocked compbot's browser before - enter it yourself"


def _discover_source(name: str, fetch, settings: dict, eff: dict, known: set[str], blocked: set[str],
                     matcher: Matcher) -> str:
    """Read one extra competition site. Returns its part of the run summary ('' when it's switched off)."""
    label = SOURCE_LABELS[name]
    if not settings.get(f"source_{name}", True) or _should_stop("discover"):
        return ""
    if name == "cdb" and not get_config().cdb_enabled:
        return ""
    _progress["discover"] = f"Fetching competitions from {label}"
    before = flaresolverr.solved_counts()
    try:
        listings = fetch(known, lambda: _should_stop("discover"))
    except Exception as exc:  # noqa: BLE001 - one site failing mustn't stop the others
        with session_scope() as s:
            log_event(s, "discovery", f"{label}: couldn't read the list ({exc})", "warn")
        return f"{label}: couldn't read the list ({str(exc)[:120]})"
    counts: dict[str, int] = {}
    for i, listing in enumerate(listings, 1):
        if _should_stop("discover"):
            break
        if listing["source_id"] in known:  # listed twice in one read
            continue
        _progress["discover"] = f"{label}: {i}/{len(listings)}"
        title, body = as_post(listing)
        a = analyse(title, body, eff, today_local())
        if listing.get("closes_on"):
            a.closes_on = listing["closes_on"]
        a.promoter_domain = a.promoter_domain or listing.get("promoter_domain")
        if not a.entry_urls and a.method in ("unknown", "web_form") and a.status not in ("expired", "skipped") \
                and not matcher.find(_candidate(listing, a))[0]:
            found = _find_entry_page(listing)
            if found:
                listing = dict(listing, entry_urls=[found])
                title, body = as_post(listing)
                a = analyse(title, body, eff, today_local())
                if listing.get("closes_on"):
                    a.closes_on = listing["closes_on"]
                a.reason += "; entry page found by web search"
        _unblock_check(a, blocked)
        if not a.entry_urls and a.method in ("unknown", "web_form") and a.status not in ("expired", "skipped"):
            a.method, a.status = "web_form", "manual"
            a.reason = (f"No entry link: {label} doesn't give its entry links to bots"
                        + (" and web search didn't find the page" if name == "ct" else "")
                        + " - open it with Open link, or paste the link on this page and re-queue it")
        if listing.get("manual_link") and listing["manual_link"] not in a.other_links:
            a.other_links = a.other_links + [listing["manual_link"]]
        outcome = _add_listing(listing, title, a, matcher)
        counts[outcome] = counts.get(outcome, 0) + 1
        known.add(listing["source_id"])
    if not listings:
        return f"{label}: nothing new"
    after = flaresolverr.solved_counts()
    pages = sum(n - before.get(h, 0) for h, n in after.items())
    return (f"{label}: {len(listings)} new listings{_via(pages)}: "
            + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))


def _candidate(listing: dict, a: Analysis) -> Candidate:
    return Candidate(title=listing.get("title") or "", source=listing["source"], entry_urls=list(a.entry_urls),
                     promoter_domain=a.promoter_domain or listing.get("promoter_domain"), closes_on=a.closes_on,
                     closes_precise=listing.get("closes_precise", True), extra_title=listing.get("company") or "")


AGGREGATOR_DOMAINS = {"competitions-time.co.uk", "moneysavingexpert.com", "competitiondatabase.co.uk", "loquax.co.uk",
                      "theprizefinder.com", "superlucky.me", "latestfreestuff.co.uk", "hotukdeals.com",
                      "facebook.com", "instagram.com", "x.com", "twitter.com", "tiktok.com", "pinterest.com",
                      "pinterest.co.uk", "youtube.com", "reddit.com"}


def _find_entry_page(listing: dict) -> str | None:
    """Look a listing's competition page up on the web (Competitions-Time doesn't give bots its entry links)."""
    from urllib.parse import urlparse

    from . import websearch

    if listing.get("source") != "ct" or not websearch.providers():
        return None
    domain = listing.get("promoter_domain")
    want = title_tokens(listing.get("title"))
    query = f"{listing.get('title')} competition" + (f" site:{domain}" if domain else "")
    best, best_score = None, 0.0
    for r in websearch.search(query, n=8):
        url = r.get("url") or ""
        d = registrable_domain(url)
        if not url or d in AGGREGATOR_DOMAINS or (domain and d != domain) or is_generic_path(url):
            continue
        if NON_ENTRY_URL_HINT.search(urlparse(url).path):
            continue
        sim = title_similarity(want, title_tokens(f"{r.get('title')} {r.get('content')}"))
        looks_like_comp = bool(COMP_URL_HINT.search(url))
        if sim < (0.5 if domain else 0.6) or (not domain and not looks_like_comp):
            continue
        score = sim + (0.2 if looks_like_comp else 0)
        if score > best_score:
            best, best_score = url, score
    return best


def _add_listing(listing: dict, title: str, a: Analysis, matcher: Matcher) -> str:
    """Store a listing: as another listing of a competition compbot already has, or as a new competition.
    Returns what happened, for the run summary."""
    source, label = listing["source"], SOURCE_LABELS.get(listing["source"], listing["source"])
    dup, why = matcher.find(_candidate(listing, a))
    with session_scope() as s:
        row = Listing(source=source, source_id=listing["source_id"], url=(listing.get("url") or "")[:500],
                      title=(listing.get("title") or title)[:500])
        if dup is not None:
            comp = s.get(Competition, dup.id)
            row.competition_id = comp.id
            s.add(row)
            filled = _fill_gaps(comp, a, label)
            log_event(s, "discovery", f"Also listed on {label} ({why}): {comp.title[:100]}"
                      + (f" - added the {', '.join(filled)} from there" if filled else ""), competition_id=comp.id)
            matcher.note_source(dup, source)
            if "entry link" in filled:
                dup.entry_urls = list(comp.entry_urls)
                matcher.index_urls(dup, dup.entry_urls)
            return "already listed (merged)"
        comp = Competition(source=source, source_id=listing["source_id"], thread_url=(listing.get("url") or "")[:500],
                           title=title[:500], posted_at=listing.get("posted_at"))
        apply_analysis(comp, a)
        s.add(comp)
        s.flush()
        row.competition_id = comp.id
        s.add(row)
        log_event(s, "discovery", f"New ({label}): {comp.title} -> {comp.status} ({comp.status_reason})",
                  competition_id=comp.id)
    matcher.add(comp, {source})
    return a.status


def _fill_gaps(comp: Competition, a: Analysis, label: str) -> list[str]:
    """Copy what another listing knows and this competition doesn't. Returns what was added."""
    added = []
    open_ = comp.status not in ("expired", "skipped") and (comp.closes_on is None or comp.closes_on >= today_local())
    if not comp.entry_urls and a.entry_urls:
        comp.entry_urls = list(a.entry_urls)
        comp.promoter_domain = comp.promoter_domain or a.promoter_domain
        added.append("entry link")
        reason = comp.status_reason or ""
        if open_ and comp.status in ("manual", "new") and (
                comp.method == "unknown" or reason.startswith(("No entry link", "Couldn't work out"))):
            comp.method, comp.status = "web_form", "queued"
            comp.status_reason = f"Web form (entry link from {label})"
    if not comp.answers and a.answers:
        comp.answers = list(a.answers)
        added.append("answer" if len(a.answers) == 1 else "answers")
        if open_ and comp.status == "manual" and (comp.status_reason or "").startswith(("Needs an answer",
                                                                                          "Email entry needs answers")):
            comp.status, comp.status_reason = "queued", f"Answer from {label}"
    if not comp.question and a.question:
        comp.question = a.question
    if comp.closes_on is None and a.closes_on:
        comp.closes_on, comp.closes_time = a.closes_on, comp.closes_time or a.closes_time
        added.append("closing date")
    if comp.prize_value is None and a.prize_value:
        comp.prize_value = a.prize_value
    extra = [u for u in a.other_links if u not in (comp.other_links or []) and u not in (comp.entry_urls or [])]
    if extra:
        comp.other_links = list(comp.other_links or []) + extra[:3]
    return added

UNDATED_MANUAL_DAYS = 30  # a manual-queue comp with no closing date is dropped this long after it was found


def _expire(s) -> int:
    from .analyse import parse_title

    today = today_local()
    # Titles compbot couldn't date when they were found may be readable now ("Ends 12/11/2026", "R:29/11"...).
    for c in s.scalars(select(Competition).where(Competition.closes_on.is_(None),
                                                 Competition.status.in_(["new", "queued", "manual", "failed"]))).all():
        found = c.posted_at or c.discovered_at
        closes_on = parse_title(c.title, found.date() if found else today)["closes_on"]
        if closes_on:
            c.closes_on = closes_on
    rows = s.scalars(select(Competition).where(Competition.closes_on < today,
                                               Competition.status.in_(["new", "queued", "manual", "failed"]))).all()
    for c in rows:
        c.status, c.status_reason = "expired", "Closed before it was entered"
    undated = s.scalars(select(Competition).where(
        Competition.closes_on.is_(None), Competition.status == "manual",
        Competition.discovered_at < utcnow() - timedelta(days=UNDATED_MANUAL_DAYS))).all()
    for c in undated:
        c.status, c.status_reason = "expired", (f"No closing date - dropped from the manual queue "
                                                f"{UNDATED_MANUAL_DAYS} days after it was found")
    return len(rows) + len(undated)


# --------------------------------------------------------------------------- entries

ENTERED_RESULTS = {"entered", "unverified"}
# "login": only signed-in members can enter; "widget": the entry is a Gleam-style widget; "wrongpage": the link goes
# to the competition's rules, winners or sign-in page, not its entry form; "social": the page says you enter on
# social media, in an app or offline (a QR code on a poster). All need you.
MANUAL_RESULTS = {"captcha", "blocked", "tc_blocked", "needs_input", "login", "widget", "wrongpage", "social"}


def run_entries(comp_ids: list[int] | None = None, force: bool = False) -> str:
    return _run("enter", _enter, comp_ids, force)


def _due_competitions(s, settings: dict, comp_ids: list[int] | None) -> list[Competition]:
    today = today_local()
    if comp_ids:
        return list(s.scalars(select(Competition).where(Competition.id.in_(comp_ids))).all())
    _park_unenterable(s, settings)
    start_local = datetime.combine(today, datetime.min.time(), ZoneInfo(get_config().tz))
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    q = select(Competition).where(
        Competition.method.in_(["web_form", "email"]),
        or_(Competition.closes_on.is_(None), Competition.closes_on >= today),
        or_(
            Competition.status == "queued",
            (Competition.status == "entered") & Competition.is_daily.is_(True) & (
                or_(Competition.last_attempt_at.is_(None), Competition.last_attempt_at < start_utc)),
        ),
    ).order_by(Competition.closes_on.is_(None), Competition.closes_on, Competition.id)
    if settings.get("entry_mode") != "auto":
        q = q.where(Competition.last_attempt_at.is_(None))  # dry runs: try each comp once
    if not settings.get("enter_email_comps", True):
        q = q.where(Competition.method != "email")
    return list(s.scalars(q).all())


def _park_unenterable(s, settings: dict) -> int:
    """Queued comps no entry run would ever pick up (closed, re-queued by hand, links removed, email entries switched
    off...) leave the queue with the reason, instead of sitting in it until (or for ever after) the next discovery."""
    expired = _expire(s)
    if expired:
        it = "they" if expired != 1 else "it"
        log_event(s, "entry", f"{expired} competition{'s' if expired != 1 else ''} had closed before {it} could be "
                              "entered - marked expired")
    moved = 0
    for c in s.scalars(select(Competition).where(Competition.status == "queued")).all():
        why = None
        if c.method not in ("web_form", "email"):
            why = f"compbot can't enter {c.method.replace('_', ' ')} competitions automatically - enter it yourself"
        elif c.method == "web_form" and not c.entry_urls:
            why = "No entry link found - enter it yourself, or add the link on this page and re-queue it"
        elif c.method == "email" and not settings.get("enter_email_comps", True):
            why = "Email entries are switched off in Settings - enter it yourself"
        elif c.method == "web_form" and not c.is_daily and set(c.entry_urls) <= set(c.entered_urls or []):
            c.status, c.status_reason = "entered", "Entered on every site"
            moved += 1
            continue
        if why:
            c.status, c.status_reason = "manual", why
            moved += 1
    if moved:
        log_event(s, "entry", f"Took {moved} competition{'s' if moved != 1 else ''} out of the queue that no entry "
                              "run could enter (see each one's reason)", "warn")
    return moved


def _pending_urls(comp: Competition) -> list[str]:
    urls = list(comp.entry_urls or [])
    if comp.is_daily:
        return urls
    done = set(comp.entered_urls or [])
    return [u for u in urls if u not in done]


def _refusal_key(url: str) -> str:
    """What refuses compbot's browser: the site, or the shared platform behind many magazine sites' competitions."""
    from .analyse import BOT_BLOCKED_URL_RE

    return "the magazine competition platform" if BOT_BLOCKED_URL_RE.search(url) else registrable_domain(url)


# Between entries on different sites (and the sites of one competition): a short gap. The full delay
# (delay_min_seconds..delay_max_seconds) is kept between entries on the same site when "delay_same_site_only" is on.
OTHER_SITE_GAP_S = (3, 8)


def _pacing_wait(site: str, now: float, last_at: dict[str, float], last_any: float | None, same_gap: float,
                 other_gap: float) -> float:
    """Seconds to wait before an entry on `site`: at least `other_gap` since the last entry anywhere, and at least
    `same_gap` since the last entry on this site in this run."""
    wait = 0.0
    if last_any is not None:
        wait = last_any + other_gap - now
    if site in last_at:
        wait = max(wait, last_at[site] + same_gap - now)
    return max(0.0, wait)


def _urls_to_try(comp: Competition, blocked: set[str] | None = None) -> list[str]:
    from .analyse import BOT_BLOCKED_URL_RE

    blocked = blocked or set()
    return [u for u in _pending_urls(comp) if not BOT_BLOCKED_URL_RE.search(u) and registrable_domain(u) not in blocked]


BLOCK_MEMORY_DAYS = 21
# Results that prove the site let compbot's browser load the page (whatever happened next).
PAGE_LOADED_RESULTS = ["entered", "unverified", "dry_run_ok", "failed", "needs_input", "tc_blocked", "closed", "login",
                       "widget", "wrongpage", "social"]


def blocked_domains(s) -> set[str]:
    """Sites that refused compbot's browser at least twice recently and never once let it load the page.

    A site that loaded even once (the entry then failed, needed input or hit a T&C rule...) doesn't block automated
    browsers - an occasional refusal there is a blip, or a false alarm - so it keeps being tried."""
    since = utcnow() - timedelta(days=BLOCK_MEMORY_DAYS)
    rows = s.execute(select(EntryAttempt.url, EntryAttempt.result).where(
        EntryAttempt.started_at >= since, EntryAttempt.mode != "manual",
        EntryAttempt.result.in_(["blocked", *PAGE_LOADED_RESULTS]))).all()
    blocked, ok = collections.Counter(), set()
    for url, result in rows:
        d = registrable_domain(url or "")
        if result == "blocked":
            blocked[d] += 1
        else:
            ok.add(d)
    return {d for d, n in blocked.items() if n >= 2 and d not in ok and d}


MAX_ERRORS_IN_A_ROW = 6  # more than this and the problem is compbot's side (network, browser), not the sites
TWIN_DAYS = 120  # an entry page entered for another competition this recently isn't entered again


def _entered_pages(s) -> dict[str, dict[int, date | None]]:
    """Entry pages entered for real (by compbot or you) recently -> {competition: its closing date}."""
    rows = s.execute(select(EntryAttempt.url, EntryAttempt.competition_id, Competition.closes_on)
                     .join(Competition, Competition.id == EntryAttempt.competition_id).where(
        EntryAttempt.started_at >= utcnow() - timedelta(days=TWIN_DAYS),
        EntryAttempt.mode.in_(["auto", "manual"]), EntryAttempt.result.in_(list(ENTERED_RESULTS)))).all()
    out: dict[str, dict[int, date | None]] = {}
    for url, cid, closes in rows:
        key = canonical_url(url)
        if key:
            out.setdefault(key, {})[cid] = closes
    return out


def _entered_as(pages: dict[str, dict[int, date | None]], url: str, comp: Competition, is_hub) -> int | None:
    """The other competition this entry page was already entered for in the same round, if any. Hub pages don't
    count (a rewards or competitions page shared by many different comps), nor does an earlier round of a comp that
    reuses its page (a different closing date)."""
    if is_hub(url):
        return None
    everyone = pages.get(canonical_url(url), {})
    if len(everyone) >= HUB_MIN_COMPS:
        return None
    same_round = [cid for cid, closes in everyone.items() if cid != comp.id and (
        comp.closes_on is None or closes is None or abs((closes - comp.closes_on).days) <= 1)]
    return min(same_round) if same_round else None


def _skip_twins(s, comp: Competition, pages: dict, is_hub, stats: dict) -> bool:
    """The same competition found twice (two sites, or posted twice) is entered once: pages already entered for the
    other one are counted as entered here. True when nothing is left to enter."""
    twins = {u: o for u in _pending_urls(comp) if (o := _entered_as(pages, u, comp, is_hub))}
    if not twins:
        return False
    comp.entered_urls = list(dict.fromkeys(list(comp.entered_urls or []) + list(twins)))
    note = ("Already entered as " + ", ".join(f"#{o}" for o in sorted(set(twins.values())))
            + " (the same competition, found twice)")
    log_event(s, "entry", f"{note}: {comp.title[:80]}", "info", comp.id)
    stats["already entered"] = stats.get("already entered", 0) + 1
    if _pending_urls(comp):
        return False
    comp.status, comp.status_reason = "entered", note
    return True


def _enter(comp_ids: list[int] | None = None, force: bool = False) -> str:
    cfg = get_config()
    run_started = utcnow()
    with session_scope() as s:
        settings = get_settings(s)
        profile = get_profile(s)
        missing = [k for k in ("first_name", "last_name", "email") if not profile.get(k)]
        if missing:
            log_event(s, "entry", "Entry run skipped: fill in your profile first (" + ", ".join(missing) + ")", "warn")
            return "Profile incomplete"
        cap = int(settings.get("daily_entry_cap", 25))
        done_today = entries_today(s, cfg.tz, settings.get("entry_mode") != "auto")
        comps = _due_competitions(s, settings, comp_ids)
        comp_ids_ordered = [c.id for c in comps]
        closes_by_id = {c.id: c.closes_on for c in comps}
        blocked = blocked_domains(s)
        entered_pages = _entered_pages(s)
        is_hub = Matcher(recent_comps(s, today_local())[0]).is_hub
    run_blocks: collections.Counter = collections.Counter()
    refused: set[str] = set()  # sites/platforms that refused compbot twice in this run: not tried again, even on a retry
    # The daily cap counts entries (as the dashboard does), so blocked, failed or CAPTCHA attempts don't use it up.
    # A forced retry instead allows a fixed number of attempts.
    counted = {"dry_run_ok"} if settings.get("entry_mode") != "auto" else ENTERED_RESULTS
    budget = max(0, cap - done_today) if not force else max(1, len(comp_ids_ordered) * 6)
    if budget == 0:
        return f"Daily cap reached ({cap})"
    stats: dict[str, int] = {}
    errors_in_a_row, stopped = 0, ""
    # Pacing: with "delay_same_site_only" (the default) the delay is kept between entries on the same site, and entries
    # on different sites follow a few seconds apart; switched off, every competition is followed by the delay. A run
    # of chosen competitions ("Run now") keeps its 2 s gaps either way.
    lo, hi = sorted((int(settings.get("delay_min_seconds", 20)), int(settings.get("delay_max_seconds", 60))))
    by_site = bool(settings.get("delay_same_site_only", True))
    last_at: dict[str, float] = {}
    last_any: float | None = None

    def spend(result: str) -> None:
        nonlocal budget, errors_in_a_row
        if force or result in counted:
            budget -= 1
        errors_in_a_row = errors_in_a_row + 1 if result == "error" else 0

    for n, cid in enumerate(comp_ids_ordered, 1):
        left = len(comp_ids_ordered) - n + 1
        if _should_stop("enter"):
            stopped = f"stopped by you, {left} left for the next run"
            break
        if budget <= 0:
            stopped = (f"stopped at the daily cap of {cap} entries, {left} left for the next run" if not force
                       else f"stopped after the retry's attempt limit, {left} left")
            break
        if errors_in_a_row >= MAX_ERRORS_IN_A_ROW:
            stopped = (f"stopped after {errors_in_a_row} errors in a row (is the network or browser OK?), "
                       f"{left} left for the next run")
            break
        with session_scope() as s:
            comp = s.get(Competition, cid)
            if comp.method == "web_form" and not comp.is_daily and _skip_twins(s, comp, entered_pages, is_hub, stats):
                continue
            pending = _pending_urls(comp)
            urls = _urls_to_try(comp, blocked) or (list(comp.entry_urls or []) if force else [])
            if comp.force_next:  # you asked to retry this one: try its sites despite the block memory...
                urls = pending or list(comp.entry_urls or [])
                comp.force_next = False
            urls = [u for u in urls if _refusal_key(u) not in refused]  # ...unless they've refused twice today
            method = comp.method
            _progress["enter"] = f"{n}/{len(comp_ids_ordered)}: {comp.title[:60]}"
            if method == "web_form" and pending and not urls:
                done_some = bool(comp.entered_urls)
                comp.status = "manual"
                comp.status_reason = ("Entered on some sites; the rest " if done_some else "This site ") + \
                    "blocks automated entry (refused compbot's browser, not a T&C rule) - enter it yourself"
                log_event(s, "entry", f"Skipped (site refused compbot's browser before - not a T&C rule): "
                                      f"{comp.title[:80]}", "warn", cid)
                stats["skipped_blocked_site"] = stats.get("skipped_blocked_site", 0) + 1
                continue
        if method == "email":
            _step("enter", "Sending the email entry")
            result = _enter_email(cid, settings, profile, force=force)
            stats[result] = stats.get(result, 0) + 1
            spend(result)
            continue
        if not urls:
            continue
        results: dict[str, str] = {}
        for url in urls:
            if budget <= 0 or errors_in_a_row >= MAX_ERRORS_IN_A_ROW or _should_stop("enter"):
                break
            if _refusal_key(url) in refused:  # refused twice already, earlier in this competition's list
                continue
            site = _refusal_key(url)
            if by_site:
                same_gap = 2 if comp_ids else random.uniform(lo, hi)
                other_gap = 2 if comp_ids else random.uniform(*OTHER_SITE_GAP_S)
                pause = _pacing_wait(site, time.monotonic(), last_at, last_any, same_gap, other_gap)
                if pause:
                    _step("enter", "Waiting before the next entry on this site" if site in last_at
                          else "Waiting before the next site", pause)
                    _wait("enter", pause)
            elif results:
                pause = random.uniform(*OTHER_SITE_GAP_S)
                _step("enter", "Waiting before the next site", pause)
                _wait("enter", pause)
            if _should_stop("enter"):
                break
            _step("enter", "Starting the browser")
            results[url] = _enter_web(cid, url, settings, profile)
            last_at[site] = last_any = time.monotonic()
            spend(results[url])
            if results[url] == "blocked":
                key = _refusal_key(url)
                run_blocks[key] += 1
                if run_blocks[key] >= 2:
                    refused.add(key)
        for o in results.values():
            stats[o] = stats.get(o, 0) + 1
        _finalise_web(cid, results, settings)
        for u, r in results.items():
            if r in ENTERED_RESULTS:
                entered_pages.setdefault(canonical_url(u), {})[cid] = closes_by_id.get(cid)
        if not by_site and n < len(comp_ids_ordered) and budget > 0 and errors_in_a_row < MAX_ERRORS_IN_A_ROW:
            pause = random.uniform(lo, hi) if not comp_ids else 2
            _step("enter", "Waiting before the next competition", pause)
            _wait("enter", pause)
    summary = ", ".join(f"{v} {k}" for k, v in sorted(stats.items())) or "Nothing to enter"
    if comp_ids_ordered and settings.get("entry_mode") == "auto":
        with session_scope() as s:
            left = s.scalars(select(Competition).where(Competition.id.in_(comp_ids_ordered),
                                                        Competition.status == "queued",
                                                        Competition.last_attempt_at >= run_started)).all()
            partly = sum(1 for c in left if c.entered_urls)
            retry = sum(1 for c in left if not c.entered_urls and c.failed_attempts > 0)
        notes = ([f"{retry} to retry after a failed try"] if retry else []) + (
            [f"{partly} partly entered (the other sites next run)"] if partly else [])
        if notes:
            summary += " - still queued: " + ", ".join(notes)
    if stopped:
        summary += f" - {stopped}"
    with session_scope() as s:
        log_event(s, "entry", f"Entry run finished: {summary}", "warn" if "errors in a row" in stopped else "success")
    return summary


def _enter_web(cid: int, url: str, settings: dict, profile: dict) -> str:
    from .entry.browser import enter_isolated

    with session_scope() as s:
        comp = s.get(Competition, cid)
        att = EntryAttempt(competition_id=cid, url=url, mode="dry_run" if settings.get("entry_mode") != "auto" else "auto")
        s.add(att)
        s.flush()
        att_id = att.id
        ctx = Ctx(profile=profile, answers=list(comp.answers or []), question=comp.question, tags=list(comp.tags or []),
                  marketing_opt_in=bool(settings.get("marketing_opt_in")))
        comp_context = {"title": comp.title, "question": comp.question, "known_answers": comp.answers,
                        "post_excerpt": (comp.body_text or "")[:800]}
    r = enter_isolated(url, ctx, settings, f"c{cid}_a{att_id}", comp_context)
    _step("enter", "Saving the result")
    with session_scope() as s:
        att = s.get(EntryAttempt, att_id)
        att.result, att.message, att.details = r.result, r.message, r.details
        att.screenshot_before, att.screenshot_after, att.final_url = r.screenshot_before, r.screenshot_after, r.final_url
        att.finished_at = utcnow()
        level = "success" if r.result in ENTERED_RESULTS | {"dry_run_ok"} else (
            "warn" if r.result in MANUAL_RESULTS | {"closed"} else "error")
        ai_used = [x for x in (r.details or {}).get("ai", []) if x.get("used")]
        ai_note = (" [AI answered: " + "; ".join(f"{x['answer'][:40]}" + (f" {x['confidence']}%" if x.get("confidence")
                                                                            is not None else "") for x in ai_used) + "]"
                   if ai_used else "")
        shutdown = ((r.details or {}).get("timing") or {}).get("shutdown_seconds")
        if isinstance(shutdown, str):
            ai_note += f" [browser shutdown {shutdown}]"
        log_event(s, "entry", f"{r.result}: {s.get(Competition, cid).title[:80]} - {r.message[:300]}{ai_note}", level, cid)
    return r.result


def _finalise_web(cid: int, results: dict[str, str], settings: dict) -> None:
    """Update a competition from this run's per-URL results (multi-site comps can finish across several runs)."""
    if not results:
        return
    now = utcnow()
    with session_scope() as s:
        comp = s.get(Competition, cid)
        comp.last_attempt_at = now
        entered_now = [u for u, r in results.items() if r in ENTERED_RESULTS]
        unverified = [u for u, r in results.items() if r == "unverified"]
        manual = [u for u, r in results.items() if r in MANUAL_RESULTS]
        failed = [u for u, r in results.items() if r not in ENTERED_RESULTS | MANUAL_RESULTS | {"dry_run_ok", "closed"}]
        if all(r == "dry_run_ok" for r in results.values()):
            comp.status_reason = "Dry run OK - will submit once entry mode is set to auto"
            return
        if entered_now:
            comp.entry_count += len(entered_now)
            comp.entered_at = comp.entered_at or now
            comp.last_entered_at = now
            if not comp.is_daily:
                comp.entered_urls = list(dict.fromkeys(list(comp.entered_urls or []) + entered_now))
            if unverified:
                comp.needs_review = True
        all_urls = list(comp.entry_urls or [])
        remaining = [u for u in all_urls if u not in (entered_now if comp.is_daily else (comp.entered_urls or []))]
        n_done, n_all = len(all_urls) - len(remaining), len(all_urls)
        site_note = f" on {n_done} of {n_all} sites" if n_all > 1 else ""
        review_note = " - submitted but no confirmation seen, please check the screenshot" if unverified else ""

        if not remaining:
            comp.status, comp.failed_attempts = "entered", 0
            comp.status_reason = ("Entered automatically" + site_note + review_note +
                                  (" (daily - re-entered each day)" if comp.is_daily else ""))
        elif manual:
            comp.status = "manual"
            last = s.scalars(select(EntryAttempt).where(EntryAttempt.competition_id == cid,
                                                        EntryAttempt.result.in_(list(MANUAL_RESULTS)))
                             .order_by(EntryAttempt.id.desc())).first()
            prefix = f"Entered{site_note}; " if n_done else ""
            comp.status_reason = prefix + (f"needs you: {last.message[:400]}" if last else "needs manual entry")
        elif "closed" in results.values() and not entered_now and not n_done:
            comp.status, comp.status_reason = "expired", "Competition page says it has closed"
        else:
            if failed:
                comp.failed_attempts += 1
            too_many = comp.failed_attempts >= int(settings.get("max_attempts", 2))
            comp.status = "manual" if too_many else "queued"
            if too_many:
                comp.status_reason = f"Automatic entry failed {comp.failed_attempts} times" + (
                    f" (entered{site_note})" if n_done else "")
            elif n_done:
                comp.status_reason = f"Partly entered{site_note}{review_note} - will continue next run"
            else:
                comp.status_reason = f"Attempt {comp.failed_attempts} failed - will retry"


def _email_clause(post_text: str, links: list[str]) -> str | None:
    """Automation-ban check for email comps: the post text plus the promoter's competition page/T&Cs."""
    from bs4 import BeautifulSoup

    from .entry.forms import find_automation_clause
    from .netguard import guarded_client

    text = post_text or ""
    pages = [u for u in links if u.startswith("http")][:2]
    if pages:
        try:
            with guarded_client(headers={"User-Agent": get_config().user_agent}, timeout=20) as client:
                for u in pages:
                    r = client.get(u)
                    if r.is_success and "html" in (r.headers.get("content-type") or ""):
                        text += "\n" + BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)[:200000]
        except Exception as exc:  # noqa: BLE001
            log.debug("email comp page fetch failed: %s", exc)
    return find_automation_clause(text)


def _enter_email(cid: int, settings: dict, profile: dict, force: bool = False) -> str:
    from .entry import emailer

    cfg = get_config()
    with session_scope() as s:
        comp = s.get(Competition, cid)
        subject, body = emailer.compose_entry(comp, profile)
        to = comp.email_to
        comp_answers, comp_question, title = list(comp.answers or []), comp.question, comp.title or ""
        post_text, links = comp.body_text or "", [
            u for u in list(comp.other_links or []) + list(comp.entry_urls or [])
            if registrable_domain(u) not in AGGREGATOR_DOMAINS]  # listing sites' own links (and their bot-free redirects)
        dry = settings.get("entry_mode") != "auto"
        att = EntryAttempt(competition_id=cid, url=f"mailto:{to}", mode="dry_run" if dry else "email")
        s.add(att)
        s.flush()
        att_id = att.id
    clause = _email_clause(post_text, links) if settings.get("respect_automation_clauses", True) else None
    needs_answers = not (comp_answers or []) and bool(comp_question or NEEDS_ANSWERS_RE.search(post_text + " " + title))
    if not to:
        result, msg = "needs_input", "No email address to send the entry to"
    elif needs_answers:
        # A quiz, crossword or picture puzzle answered in the email itself: sent without the answers it would only
        # be a wasted entry (a re-queue from the manual queue mustn't send one).
        result, msg = "needs_input", "Email entry needs answers that aren't in the post - add them, then re-queue it"
    elif not force and not settings.get("enter_email_comps", True):
        result, msg = "needs_input", "Email entries are switched off in settings"
    elif clause:
        result, msg = "tc_blocked", f"T&Cs ban automated entries: \u201c{clause[:300]}\u201d"
    elif dry:
        result, msg = "dry_run_ok", f"Dry run: would email {to}\nSubject: {subject}\n\n{body}"
    elif not cfg.mail_enabled:
        result, msg = "needs_input", "Gmail is not configured, so email entries can't be sent"
    else:
        try:
            emailer.send_mail(to, subject, body)
            result, msg = "entered", f"Emailed {to} (subject: {subject})"
        except Exception as exc:  # noqa: BLE001
            result, msg = "error", f"Send failed: {exc}"
    with session_scope() as s:
        att = s.get(EntryAttempt, att_id)
        att.result, att.message, att.finished_at = result, msg, utcnow()
        att.details = {"subject": subject, "to": to}
        comp = s.get(Competition, cid)
        comp.last_attempt_at = utcnow()
        if result == "entered":
            comp.status, comp.entered_at, comp.entry_count = "entered", comp.entered_at or utcnow(), comp.entry_count + 1
            comp.last_entered_at = utcnow()
            comp.status_reason = f"Entered by email to {to}"
        elif result in ("needs_input", "tc_blocked"):
            comp.status, comp.status_reason = "manual", msg
        elif result == "dry_run_ok":
            comp.status_reason = "Dry run OK - email will be sent once entry mode is auto"
        else:
            comp.failed_attempts += 1
            if comp.failed_attempts >= int(settings.get("max_attempts", 2)):
                comp.status, comp.status_reason = "manual", msg
        log_event(s, "entry", f"{result}: {comp.title[:80]} - {msg.splitlines()[0][:200]}",
                  "success" if result in ("entered", "dry_run_ok") else "warn", cid)
    return result


# --------------------------------------------------------------------------- inbox

def run_inbox() -> str:
    return _run("inbox", _inbox)


EMAIL_TEXT_KEPT = 5000  # characters of each email's text kept for the Inbox (the rest is a click away in Gmail)
MATCH_DAYS = 200  # an email can be about a competition you entered (last) up to this many days before


def entered_comps(s, days: int | None = MATCH_DAYS, light: bool = False) -> list:
    """Competitions you've entered: the ones an email can be about (by default, entered in the last MATCH_DAYS).
    light: without each one's (long) forum post, for pages that only show titles."""
    stmt = select(Competition).where(or_(Competition.status == "entered", Competition.entry_count > 0))
    if days:
        stmt = stmt.where(or_(Competition.last_entered_at.is_(None),
                              Competition.last_entered_at >= utcnow() - timedelta(days=days)))
    if light:
        stmt = stmt.options(defer(Competition.body_text))
    return list(s.scalars(stmt).all())


def forget_own_alerts() -> int:
    """compbot's earlier alert emails, read back in from your own Gmail as if they were new mail: remove them, and undo
    a 'possible win' that only one of them pointed to (an alert quotes the win email, so it looked like one itself)."""
    from . import inbox

    own = (get_config().gmail_address or "").strip().lower()
    if not own:
        return 0
    with session_scope() as s:
        rows = [e for e in s.scalars(select(Email).where(Email.subject.like("[compbot]%"))).all()
                if inbox.is_own_alert(e.from_addr, e.subject, own_addr=own)]
        if not rows:
            return 0
        ids = [e.id for e in rows]
        for cid in {e.competition_id for e in rows if e.competition_id}:
            comp = s.get(Competition, cid)
            if not comp or comp.outcome != "possible_win":
                continue
            real = s.scalars(select(Email).where(Email.competition_id == cid, Email.category == "possible_win",
                                                 Email.id.not_in(ids))
                             .order_by(Email.received_at.desc().nulls_last())).first()
            if real:
                comp.outcome_note = f"Email: {real.subject[:200]}"
            else:
                comp.outcome, comp.outcome_note = "pending", ""
        for e in rows:
            s.delete(e)
        log_event(s, "inbox", f"Removed {len(rows)} of compbot's own alert email{'s' if len(rows) != 1 else ''} from "
                              "the Inbox: they had been read back in from your Gmail as if they were new mail")
    return len(rows)


def _win_alert(m, c, comp, email_id: int, gui_url: str | None, guesses=None) -> tuple[str, str, str | None]:
    """(subject, text, link) for a possible-win alert. It says what the email was - who sent it, its subject, when,
    and the sentence that says you've won - and which entry it looks like (or, when compbot can't tell, the entries
    it could be), so it makes sense without opening compbot."""
    from . import inbox

    cfg = get_config()
    ex = inbox.explain(m.subject, m.text, m.from_domain, comp, c.category, c.signals)
    sender = f"{m.from_name} <{m.from_addr}>" if m.from_name and m.from_name.lower() != m.from_addr else m.from_addr
    when = (m.received_at.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(cfg.tz)).strftime("%a %d %b %Y, %H:%M")
            if m.received_at else "unknown")
    lines = ["compbot thinks this email may say you've won a competition.", "",
             f"From:      {sender}",
             f"Subject:   {m.subject or '(no subject)'}",
             f"Received:  {when}" + (" (it was in Spam)" if inbox.folder_label(m.folder) == "Spam" else ""), ""]
    if ex.quote_hit:
        lines += ["What it says:", f"  \u201c{ex.quote}\u201d", ""]
    if comp:
        entered = comp.last_entered_at or comp.entered_at
        lines.append(f"Looks like your entry for: {comp.prize or comp.title}"
                     + (f" (entered {entered.day} {entered:%b %Y})" if entered else ""))
        if ex.match:
            lines.append(f"  because {' and '.join(ex.match)}")
    elif guesses and guesses.guesses:
        lines.append("compbot isn't sure which of your entries it's about. It could be:")
        for x in guesses.guesses:
            lines.append(f"  - {x.comp.prize or x.comp.title}" + (f" ({'; '.join(x.reasons)})" if x.reasons else ""))
        lines.append("Check it's genuine, then pick the right one in compbot's Inbox.")
    else:
        lines.append("It doesn't match a competition compbot knows you entered, so check it's genuine.")
    if ex.why:
        lines.append(f"Why it looks like a win: {'; '.join(ex.why)}")
    gmail = inbox.gmail_link(m.message_id, cfg.gmail_address)
    page = f"{gui_url.rstrip('/')}/inbox/{email_id}" if gui_url else None
    lines.append("")
    if gmail:
        lines.append(f"Open the email in Gmail: {gmail}")
    lines.append(f"Review it in compbot: {page}" if page else "Review it in compbot: Inbox \u2192 possible win")
    lines += ["", "A genuine promoter never asks for a fee or your bank details to claim a prize."]
    about = m.subject or (comp.prize or comp.title if comp else "") or f"an email from {m.from_addr}"
    return f"Possible win: {about}"[:180], "\n".join(lines), page or gmail


def _inbox() -> str:
    from . import inbox
    from .entry import emailer

    cfg = get_config()
    if not cfg.mail_enabled:
        return "Gmail not configured"
    forget_own_alerts()
    with session_scope() as s:
        settings = get_settings(s)
        last = get_state(s, "inbox_last_run")
        gui_url = get_state(s, "gui_url")
        known = set(s.scalars(select(Email.message_id)).all())
        # Detached snapshot of entered comps for matching (expire_on_commit=False keeps attributes loaded).
        comps = entered_comps(s)
    index = inbox.CompIndex(comps)
    started = utcnow()
    since = inbox.default_since(datetime.fromisoformat(last) if last else None)
    _progress["inbox"] = "Connecting to Gmail"
    msgs, truncated = inbox.fetch_messages(cfg.imap_host, cfg.gmail_address, cfg.gmail_app_password,
                                           cfg.imap_folders, since, known, own_addr=cfg.gmail_address)
    counts: dict[str, int] = {}
    titles = {c.id: c.title for c in comps}
    stopped_at = None
    for i, m in enumerate(msgs, 1):
        if _should_stop("inbox"):
            stopped_at = i - 1
            break
        _progress["inbox"] = f"Classifying {i}/{len(msgs)}"
        if m.message_id in known or m.own:
            continue
        known.add(m.message_id)
        c = inbox.classify(m, comps, index)
        if llm.enabled(settings) and settings.get("llm_for_email") and (c.score >= 1 or c.competition_id):
            verdict = llm.classify_email(m.from_addr, m.subject, m.text, titles.get(c.competition_id), settings)
            if verdict and verdict.get("category") in {"possible_win", "loss", "confirm", "entry_ack", "promo",
                                                       "scam_suspect", "other"}:
                c.signals.append(f"llm:{verdict['category']} ({str(verdict.get('reason', ''))[:80]})")
                c.category = verdict["category"]
        counts[c.category] = counts.get(c.category, 0) + 1
        # 1) Record the email and any outcome change (committed on its own, so one bad mail can't undo others).
        follow_up = None
        with session_scope() as s:
            row = Email(message_id=m.message_id[:500], folder=m.folder, from_addr=m.from_addr[:300],
                        from_name=m.from_name[:300], from_domain=m.from_domain[:200], subject=m.subject[:1000],
                        received_at=m.received_at, snippet=m.text[:EMAIL_TEXT_KEPT], category=c.category,
                        score=c.score, signals=c.signals, competition_id=c.competition_id)
            s.add(row)
            s.flush()
            email_id = row.id
            comp = s.get(Competition, c.competition_id) if c.competition_id else None
            if c.category == "possible_win":
                if comp and comp.outcome != "won":
                    comp.outcome, comp.outcome_note = "possible_win", f"Email: {m.subject[:200]}"
                where = f" (looks like: {comp.title})" if comp else " (no matching entry found - check it's genuine)"
                log_event(s, "inbox", f"Possible win: '{m.subject}' from {m.from_addr}{where}", "success",
                          comp.id if comp else None)
                try:
                    guesses = None if comp else index.rank(m.subject, m.text, m.from_domain, m.from_name,
                                                           m.received_at)
                    alert = _win_alert(m, c, comp, email_id, gui_url, guesses)
                except Exception as exc:  # noqa: BLE001 - never lose the email over its alert's wording
                    log.warning("possible-win alert text failed: %s", exc)
                    alert = (f"Possible win: {m.subject}"[:180], f"From: {m.from_addr}\nSubject: {m.subject}\n{where}"
                             "\n\nOpen compbot's Inbox to review it.", None)
                follow_up = ("notify", alert)
            elif c.category == "loss" and comp and comp.outcome == "pending":
                comp.outcome, comp.outcome_note = "lost", f"Email: {m.subject[:200]}"
            elif c.category == "confirm" and c.confirm_link and comp and settings.get("auto_confirm_links", True):
                recent = comp.last_entered_at or comp.entered_at
                if recent and recent >= utcnow() - timedelta(days=10):
                    row.action = "confirmation link pending"
                    follow_up = ("confirm", c.confirm_link, comp.id, comp.title)
            elif c.category == "entry_ack" and comp and comp.needs_review:
                comp.needs_review = False
                row.action = "Entry acknowledged by promoter - cleared 'check entry' flag"
            elif c.category == "scam_suspect":
                row.action = "Flagged as a likely scam (asks for fees/bank details)"
        # 2) Side effects after the commit; record their result separately.
        if follow_up and follow_up[0] == "notify":
            subject, text, link = follow_up[1]
            emailer.notify(subject, text, click=link)
        elif follow_up and follow_up[0] == "confirm":
            outcome = _click_confirm(follow_up[1])
            with session_scope() as s:
                s.get(Email, email_id).action = outcome
                log_event(s, "inbox", f"Confirmation link for '{follow_up[3][:80]}': {outcome}", "info", follow_up[2])
    with session_scope() as s:
        if not truncated and stopped_at is None:
            set_state(s, "inbox_last_run", started.isoformat())
        summary = f"{len(msgs)} new emails: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        if stopped_at is not None:
            summary += f" - stopped by you after {stopped_at} of {len(msgs)}, the rest are checked next run"
        elif truncated:
            summary += " (more waiting - will continue next run)"
        log_event(s, "inbox", summary, "success")
    return summary


def _click_confirm(url: str) -> str:
    from .netguard import guarded_client

    try:
        with guarded_client(headers={"User-Agent": get_config().user_agent}) as client:
            r = client.get(url)
        return f"opened confirmation link (HTTP {r.status_code})"
    except Exception as exc:  # noqa: BLE001
        return f"confirmation link failed: {exc}"


# --------------------------------------------------------------------------- maintenance

RETRYABLE_RESULTS = {"failed", "needs_input", "error"}

# Why a competition is in the manual queue -> label, help text, and whether compbot can retry it.
RETRY_CATEGORIES: dict[str, dict] = {
    "question": {"label": "Question the post didn't answer", "retry": True,
                 "help": "The AI (if you've chosen a model) will try to answer it from the page and its knowledge."},
    "failed": {"label": "No form found / submit problem / form error", "retry": True,
               "help": "Often fixed by newer versions of compbot - worth retrying after an update."},
    "error": {"label": "Page error or time-out", "retry": True, "help": "Usually temporary."},
    "needs_input": {"label": "A field compbot couldn't fill", "retry": True,
                    "help": "Retry after updating compbot or adding missing details to your profile."},
    "phone": {"label": "Needs a phone number", "retry": True,
              "help": "Add your phone number in Settings first, then retry."},
    "captcha": {"label": "CAPTCHA", "retry": True,
                "help": "compbot now ignores invisible reCAPTCHA badges, so some of these may go through now. Real "
                        "\u201cI'm not a robot\u201d checks will come straight back here."},
    "blocked": {"label": "Site blocks automated browsers", "retry": True,
                "help": "Tried once more, even though the site blocked compbot before - most will be blocked again."},
    "tc": {"label": "T&Cs ban automated entries", "retry": True,
           "help": "The T&Cs are checked again on retry, so these come back unless the T&Cs have changed."},
    "other": {"label": "Other", "retry": True, "help": ""},
    "login": {"label": "Needs you to sign in", "retry": False, "help": "compbot can't log in to sites for you."},
    "nolink": {"label": "No entry link", "retry": False,
               "help": "The site that listed it doesn't give its entry links to bots. Use Open link, or paste the entry "
                       "link on the competition's page and re-queue it."},
    "wronglink": {"label": "Link isn't the entry form", "retry": False,
                  "help": "The listing linked to the competition's rules, winners or sign-in page. Use Open link to find "
                          "the entry form, or paste its link on the competition's page and re-queue it."},
    "social": {"label": "Social media, Gleam, app, vote or magazine", "retry": False,
               "help": "Not something compbot can enter automatically."},
}
CATEGORY_ORDER = ["question", "failed", "error", "needs_input", "phone", "captcha", "blocked", "tc", "other",
                  "nolink", "wronglink", "login", "social"]
QUESTION_NOTES_RE = ("question with no known answer", "required choice with no known answer", "AI wasn't sure",
                     "AI couldn't", "second check")


def manual_category(c: Competition, last: EntryAttempt | None) -> str:
    """Why a manual-queue competition is there (see RETRY_CATEGORIES)."""
    from .analyse import ACCOUNT_URL_RE

    if c.method == "account" or (c.method == "web_form" and any(ACCOUNT_URL_RE.search(u) for u in (c.entry_urls or []))):
        return "login"
    if c.method in ("social", "widget", "magazine", "vote", "purchase"):
        return "social"
    reason = c.status_reason or ""
    if c.method == "web_form" and not c.entry_urls and reason.startswith("No entry link"):
        return "nolink"
    if last is None:
        if reason.startswith(("Needs an answer", "Re-queued: the AI")) or "needs answers" in reason:
            return "question"
        if "blocks automated entry" in reason or "blocked compbot" in reason:
            return "blocked"
        return "other"
    msg = last.message or ""
    if "blocks automated entry" in reason and last.result not in ("blocked",):
        return "blocked"
    if last.result == "captcha":
        return "captcha"
    if last.result == "blocked":
        return "blocked"
    if last.result == "login":
        return "login"
    if last.result in ("widget", "social"):
        return "social"
    if last.result == "wrongpage":
        return "wronglink"
    if last.result == "tc_blocked":
        return "tc"
    if last.result == "needs_input":
        if "profile has no phone" in msg:
            return "phone"
        if any(k in msg for k in QUESTION_NOTES_RE):
            return "question"
        return "needs_input"
    if last.result == "failed":
        return "failed"
    if last.result == "error":
        return "error"
    return "other"


def manual_breakdown(s) -> tuple[dict[str, list[int]], dict[int, str]]:
    """Open manual-queue competitions grouped by why they're there."""
    today = today_local()
    comps = s.scalars(select(Competition).where(
        Competition.status == "manual", or_(Competition.closes_on.is_(None), Competition.closes_on >= today))).all()
    ids = [c.id for c in comps]
    last: dict[int, EntryAttempt] = {}
    if ids:
        for att in s.scalars(select(EntryAttempt).where(EntryAttempt.competition_id.in_(ids),
                                                        EntryAttempt.mode != "dry_run")
                             .order_by(EntryAttempt.id.desc())).all():
            last.setdefault(att.competition_id, att)
    groups: dict[str, list[int]] = {k: [] for k in CATEGORY_ORDER}
    by_id: dict[int, str] = {}
    for c in comps:
        cat = manual_category(c, last.get(c.id))
        groups.setdefault(cat, []).append(c.id)
        by_id[c.id] = cat
    return groups, by_id


def recommended_categories(settings: dict, profile: dict) -> set[str]:
    rec = {"failed", "error", "needs_input", "captcha", "other"}
    if llm.enabled(settings) and settings.get("ai_answers", True):
        rec.add("question")
    if profile.get("phone"):
        rec.add("phone")
    return rec


def requeue_categories(categories: list[str] | set[str]) -> str:
    """Send manual-queue competitions with the chosen reasons back to the queue."""
    wanted = {c for c in categories if RETRY_CATEGORIES.get(c, {}).get("retry")}
    if not wanted:
        return "Nothing selected to retry"
    counts: collections.Counter = collections.Counter()
    with session_scope() as s:
        _, by_id = manual_breakdown(s)
        for cid, cat in by_id.items():
            if cat not in wanted:
                continue
            c = s.get(Competition, cid)
            c.status, c.failed_attempts, c.last_attempt_at, c.needs_review = "queued", 0, None, False
            c.force_next = cat == "blocked"
            c.status_reason = f"Re-queued by you ({RETRY_CATEGORIES[cat]['label'].lower()})"
            counts[cat] += 1
        total = sum(counts.values())
        detail = ", ".join(f"{n} {RETRY_CATEGORIES[k]['label'].lower()}" for k, n in counts.most_common())
        msg = f"Re-queued {total} competition{'s' if total != 1 else ''}" + (f": {detail}" if detail else "")
        log_event(s, "user", msg)
    return msg


def requeue_retryable() -> str:
    """The 'recommended' retry: everything compbot may now manage."""
    with session_scope() as s:
        rec = recommended_categories(get_settings(s), get_profile(s))
    return requeue_categories(rec)


def clear_dry_runs(requeue_manual: bool = False) -> str:
    """Delete dry-run attempts + their screenshots and reset competitions that were only ever dry-run."""
    from sqlalchemy import delete

    cfg = get_config()
    shots: list[str] = []
    with session_scope() as s:
        rows = s.execute(select(EntryAttempt.id, EntryAttempt.competition_id, EntryAttempt.screenshot_before,
                                EntryAttempt.screenshot_after).where(EntryAttempt.mode == "dry_run")).all()
        if not rows:
            return "No dry-run history to clear"
        comp_ids = {r.competition_id for r in rows}
        shots = [n for r in rows for n in (r.screenshot_before, r.screenshot_after) if n]
        s.execute(delete(EntryAttempt).where(EntryAttempt.mode == "dry_run"))
        s.flush()
        reset = requeued = 0
        today = today_local()
        for cid in comp_ids:
            c = s.get(Competition, cid)
            if c is None:
                continue
            real = s.scalar(select(EntryAttempt.id).where(EntryAttempt.competition_id == cid).limit(1))
            if real is not None:
                if (c.status_reason or "").startswith("Dry run OK"):
                    c.status_reason = "Queued"
                continue
            c.last_attempt_at, c.failed_attempts = None, 0
            reset += 1
            open_ = c.closes_on is None or c.closes_on >= today
            if (c.status_reason or "").startswith("Dry run OK"):
                c.status_reason = "Queued"
            elif requeue_manual and c.status == "manual" and c.method in ("web_form", "email") and open_ and (
                    c.entry_urls or c.email_to):
                c.status, c.status_reason = "queued", "Re-queued after clearing dry-run history"
                requeued += 1
        summary = f"Cleared {len(rows)} dry-run attempts on {len(comp_ids)} competitions ({reset} reset" + (
            f", {requeued} re-queued from manual" if requeue_manual else "") + ")"
        log_event(s, "user", summary, "warn")
    removed = 0
    for name in shots:
        p = cfg.screenshot_dir / name
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    return f"{summary}; {removed} screenshots deleted"


def run_maintenance() -> str:
    return _run("maintenance", _maintenance)


def _maintenance() -> str:
    cfg = get_config()
    with session_scope() as s:
        settings = get_settings(s)
        expired = _expire(s)
        days = int(settings.get("presumed_lost_days", 60))
        cutoff = today_local() - timedelta(days=days)
        lost = s.scalars(select(Competition).where(Competition.outcome == "pending", Competition.status == "entered",
                                                   Competition.closes_on.is_not(None),
                                                   Competition.closes_on < cutoff)).all()
        for c in lost:
            c.outcome, c.outcome_note = "lost", f"Presumed lost: no win email {days} days after closing"
        # Prune screenshots older than 120 days to save space.
        pruned = 0
        old = time.time() - 120 * 86400
        if cfg.screenshot_dir.exists():
            for p in cfg.screenshot_dir.glob("*.jpg"):
                if _should_stop("maintenance"):
                    break
                if p.stat().st_mtime < old:
                    p.unlink(missing_ok=True)
                    pruned += 1
        summary = f"{expired} expired, {len(lost)} presumed lost, {pruned} old screenshots removed"
        log_event(s, "system", f"Maintenance: {summary}")
    return summary
