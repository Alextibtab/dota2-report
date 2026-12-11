#!/usr/bin/env python3
"""Scrape Dotabuff player data and store the parsed output.

Usage:
  # import a session from your browser (required for /matches and friends):
  #   1. log into dotabuff.com in your browser
  #   2. DevTools -> Network -> click any dotabuff request -> "Copy as cURL (bash)"
  #   3. run:  python3 scraper.py session --from-curl "$(pbpaste)"   # or paste manually
  #
  python3 scraper.py session --user-agent "Mozilla/5.0 ..."   # optional manual UA
  python3 scraper.py player 811754290 [--max-pages 30]
  python3 scraper.py player-file ids.txt
  python3 scraper.py report 811754290                          # build-pattern signal summary
  python3 scraper.py matches 811754290 [--all]                 # deep-scrape match pages
  python3 scraper.py matches 811754290 --source opendota       # same games as JSON from OpenDota
  python3 scraper.py player 811754290 --source opendota        # history in one OpenDota call
  python3 scraper.py reparse [--matches] [--players]           # re-run the parsers over pages extracted from data/archive
  python3 scraper.py network 811754290 [--min-games N]         # collate lobby players
  python3 scraper.py scrape-network 811754290 [--limit N]      # scrape collated players
  python3 scraper.py assets                                    # download item/hero icons
  python3 scraper.py avatars                                   # fill missing profile avatars (steam/opendota fallback)
  python3 scraper.py profiles                                  # refresh names + avatars of listed accounts from Steam
  python3 scraper.py auto --start-account <id> --rounds 3      # continuous expand loop
"""

import argparse
import contextlib
import http.client
import json
import os
import random
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotabuff.client import DotabuffClient, NotFound, load_session
from dotabuff.parse import (
    page_access, parse_match_page, parse_matches_page, parse_player_overview, parse_records_page,
)
from opendota_shape import (
    Constants, archive_rows_from_opendota, history_path, match_from_opendota, overview_from_opendota,
)

ROOT = Path(__file__).parent
DATA = ROOT / "data"
SESSION_FILE = ROOT / "session.json"

PROGRESS_DIR = DATA / "progress"


def report_progress(**kw):
    """Write a job progress snapshot (only when running under the job server)."""
    job_id = os.environ.get("JOB_ID")
    if not job_id:
        return
    try:
        PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
        p = PROGRESS_DIR / f"job-{job_id}.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"updated": time.time(), **kw}))
        tmp.replace(p)
    except OSError:
        pass


def player_dir(account_id: int) -> Path:
    d = DATA / "players" / str(account_id)
    (d / "parsed").mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- session ---


def cmd_session(args):
    session = {}
    if args.from_curl:
        tokens = shlex.split(args.from_curl)
        url = None
        headers, cookies = {}, {}
        i = 0
        while i < len(tokens):
            t = tokens[i]
            if t in ("-H", "--header"):
                hv = tokens[i + 1]
                name, _, value = hv.partition(":")
                name = name.strip().lower()
                if name == "cookie":
                    for pair in value.strip().split(";"):
                        if "=" in pair:
                            k, _, v = pair.strip().partition("=")
                            cookies[k.strip()] = v.strip()
                else:
                    headers[name] = value.strip()
                i += 2
                continue
            if t in ("-b", "--cookie"):
                value = tokens[i + 1]
                for pair in value.strip().split(";"):
                    if "=" in pair:
                        k, _, v = pair.strip().partition("=")
                        cookies[k.strip()] = v.strip()
                i += 2
                continue
            if t in ("--url",):
                url = tokens[i + 1]
                i += 2
                continue
            if t.startswith("http"):
                url = t
            i += 1
        if not cookies:
            sys.exit("No cookies found in the cURL string. Use the request to www.dotabuff.com.")
        session = {
            "user_agent": headers.get("user-agent"),
            "cookies": cookies,
            "imported_from": url,
        }
    else:
        session = load_session(SESSION_FILE)
        if args.user_agent:
            session["user_agent"] = args.user_agent
        if args.cookie:
            k, _, v = args.cookie.partition("=")
            session.setdefault("cookies", {})[k.strip()] = v.strip()
    SESSION_FILE.write_text(json.dumps(session, indent=2))
    print(f"wrote {SESSION_FILE}")
    print(f"  user-agent: {(session.get('user_agent') or '-')[:60]}...")
    print(f"  cookies: {sorted(session.get('cookies', {}).keys())}")


# ----------------------------------------------------------------- player ---


def scrape_player(account_id: int, client: DotabuffClient, max_pages: int = 50, with_tabs: bool = True,
                  probe: bool = False, source: str = "dotabuff"):
    """Archive one account: overview from Dotabuff, match history from
    Dotabuff's paged list (`source="dotabuff"`) or from OpenDota in a single
    call (`source="opendota"`). Only the parsed JSON is kept, not the pages."""
    out = player_dir(account_id)
    print(f"== player {account_id} -> {out}")
    report_progress(phase="overview", account_id=account_id, pages_done=0)

    overview_html = client.get(f"/players/{account_id}")
    overview = parse_player_overview(overview_html)
    overview["account_id"] = account_id
    (out / "parsed" / "overview.json").write_text(json.dumps(overview, indent=2))
    print(f"   overview: {overview['name']!r} record {overview.get('wins')}-{overview.get('losses')}")

    matches_file = out / "parsed" / "matches.json"
    archive_file = out / "parsed" / "archive.json"
    known = json.loads(matches_file.read_text()) if matches_file.exists() else []
    known_ids = {m.get("match_id") for m in known}
    try:
        prev_status = json.loads(archive_file.read_text()).get("status")
    except (OSError, json.JSONDecodeError):
        prev_status = None

    matches = []
    page = 1
    status = "incomplete"
    if source == "opendota":
        rows = od_fetch(history_path(account_id))
        page = 0
        if rows is None:
            print("   OpenDota history: request failed; will retry on the next run", file=sys.stderr)
        else:
            matches = archive_rows_from_opendota(rows, od_constants())
            # an empty list means the account does not expose its match data
            status = "complete" if matches else "private"
            print(f"   OpenDota history: {len(matches)} matches")
    while source == "dotabuff" and page <= max_pages:
        try:
            html = client.get(f"/players/{account_id}/matches", params={"page": page})
        except RuntimeError as e:
            print(f"   matches page {page}: {e}", file=sys.stderr)
            break
        parsed = parse_matches_page(html)
        rows = parsed["matches"]
        if not rows:
            # An empty list ends the archive only when the page proves why it
            # is empty. Signed out, Dotabuff serves the same empty list for
            # every account; calling that "complete" would silently retire
            # the whole queue behind an expired cookie.
            access = page_access(html)
            if access == "private":
                status = "private"
                print(f"   page {page}: profile is private")
            elif access == "signed-in":
                status = "complete"
                print(f"   page {page}: end of history")
            else:
                status = "blocked"
                print(f"   page {page}: no rows and the session is not signed in. Refresh session.json "
                      "(python3 scraper.py session --from-curl ...); this account stays queued.", file=sys.stderr)
            report_progress(phase="archive-pages", account_id=account_id, pages_done=page, done=True)
            break
        print(f"   page {page}: {len(rows)} matches")
        matches.extend(rows)
        report_progress(phase="archive-pages", account_id=account_id, pages_done=page, matches_collected=len(matches))
        if prev_status in ("complete", "max-depth") and all(m.get("match_id") in known_ids for m in rows):
            # a finished archive being refreshed: everything from here down
            # is already on disk
            status = prev_status
            print(f"   page {page}: already archived, stopping")
            break
        if not parsed["next_page"]:
            status = "complete"
            break
        if page >= max_pages:
            # probe mode: profile initialized with one page — the full archive
            # happens in a later pass; "probed" keeps it queued for that
            status = "probed" if probe else "max-depth"
            break
        page += 1

    # merge with previously collected matches so partial re-runs never lose data
    matches = known + [m for m in matches if m.get("match_id") not in known_ids]
    matches_file.write_text(json.dumps(matches, indent=2))
    archive_file.write_text(json.dumps({
        "status": status, "pages": page if matches or page > 1 else 0, "source": source,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }))
    print(f"   total matches collected: {len(matches)} ({status})")
    report_progress(phase="archive-pages", account_id=account_id, pages_done=page, total_matches=len(matches), done=True)

    if with_tabs:
        records_html = client.get(f"/players/{account_id}/records")
        (out / "parsed" / "records.json").write_text(json.dumps(parse_records_page(records_html), indent=2))
        print("   records saved")
    else:
        print("   skipping the records tab (fast sweep mode)", flush=True)
    return overview, matches


# ----------------------------------------------------------------- report ---


def signal_report(account_id: int):
    d = player_dir(account_id)
    overview = json.loads((d / "parsed" / "overview.json").read_text())
    matches = json.loads((d / "parsed" / "matches.json").read_text())
    if not matches:
        sys.exit("no matches parsed yet; run the player scrape first")

    total = len(matches)
    item_patterns: dict[tuple, int] = {}
    no_buy = 0
    treads_only = 0
    party = {"solo": 0}
    bootsless = 0
    for m in matches:
        items = [i["item"] for i in (m.get("items") or [])]
        slugs = [i["slug"] for i in (m.get("items") or [])]
        key = tuple(items[:6]) if items else ("(no items recorded)",)
        item_patterns[key] = item_patterns.get(key, 0) + 1
        if not items:
            no_buy += 1
        elif any("Treads" in i for i in items) and len(items) <= 4:
            treads_only += 1
        if items and not any("boots" in s or "treads" in s or "travel" in s or "phase" in s for s in slugs):
            bootsless += 1
        p = m.get("party_size")
        party[p if p else "unmarked"] = party.get(p if p else "unmarked", 0) + 1

    regions = {s["label"]: s for s in overview.get("stats", []) if s["category"] == "region"}
    modes = {s["label"]: s for s in overview.get("stats", []) if s["category"] == "mode"}
    lobbies = {s["label"]: s for s in overview.get("stats", []) if s["category"] == "lobby"}

    print(f"\nBUILD-PATTERN SIGNALS for {account_id} ({overview.get('name')})")
    print(f"  record: {overview.get('wins')}-{overview.get('losses')}  winrate {overview.get('win_rate')}%  rank: {overview.get('rank')}")
    print(f"  lifetime (dotabuff overview): {overview.get('stats_recorded')} matches recorded")
    for label, s in regions.items():
        print(f"  region {label}: {s['matches']} matches ({s['win_rate']}%)")
    for label, s in lobbies.items():
        print(f"  lobby {label}: {s['matches']} ({s['win_rate']}%)")
    print(f"  scraped {total} matches; party sizes (from match list, unmarked = icon absent): {party}")
    dates = sorted(m.get("date") or "" for m in matches if m.get("date"))
    if dates:
        print(f"  first match {dates[0][:10]}, last {dates[-1][:10]}")
    print(f"  item patterns (top {min(10, len(item_patterns))}):")
    for pattern, count in sorted(item_patterns.items(), key=lambda x: -x[1])[:10]:
        print(f"    {count:4d}x  {', '.join(p for p in pattern if p) or '(empty)'}")
    print(f"  games with no recorded items: {no_buy}")
    print(f"  treads-and-nothing-else games: {treads_only}")
    print(f"  games with no boots of any kind: {bootsless}")
    heroes = {}
    for m in matches:
        heroes[m.get("hero")] = heroes.get(m.get("hero"), 0) + 1
    print(f"  hero diversity: {len(heroes)} heroes; top: {sorted(heroes.items(), key=lambda x: -x[1])[:5]}")


def cmd_player(args):
    session = load_session(SESSION_FILE)
    client = DotabuffClient(
        session_file=SESSION_FILE,
        impersonate=args.impersonate,
        min_delay=args.delay,
        max_delay=args.delay * 2.2,
    )
    if session:
        print(f"session: {len(session.get('cookies', {}))} cookies loaded", file=sys.stderr)
    else:
        print("no session.json; /matches will need sign-in cookies", file=sys.stderr)
    for account_id in args.ids:
        scrape_player(account_id, client, args.max_pages, source=args.source)
        if len(args.ids) > 1:
            time.sleep(args.delay)
    for account_id in args.ids:
        signal_report(account_id)


# ------------------------------------------------------------ deep matches ---

MATCHES_DIR = ROOT / "data" / "matches"


# Bot-build detection (item sets + heuristics) lives in detection.py — the
# single source of truth shared with build_data.py.
from detection import (
    NEUTRAL_SLUGS, active_slugs, dur_to_s, has_build_evidence, in_fifteenth_minute, is_boots_only,
    is_bot_build, is_matchmaking, is_short_ranked, is_strong_bot_build, is_timed_account,
    short_ranked_role, signature_of,
)

# arranged short games fetched per account and run: the newest N. An account
# can hold over a thousand; the newest show who it is playing with now.
THROW_TARGETS = 40


def is_bot_signature(m: dict) -> bool:
    items = m.get("items") or []
    return has_build_evidence(items, m.get("duration")) and is_bot_build(items)


def thrown_games(matches: list) -> list:
    """The short ranked losses of an account that loses nearly all of them
    (newest first); empty for every other account."""
    short = [
        m for m in matches
        if m.get("result") and is_short_ranked(m.get("lobby"), dur_to_s(m.get("duration")))
    ]
    wins = sum(1 for m in short if m["result"] == "win")
    if short_ranked_role(len(short), wins) != "thrower":
        return []
    return sorted((m for m in short if m["result"] == "loss"), key=lambda m: m.get("date") or "", reverse=True)


def fifteen_minute_games(matches: list) -> list:
    """The party-of-five games that ended in the minute after 15:00, for an
    account whose party games end there as a habit (newest first); empty for
    every other account."""
    party = [
        m for m in matches
        if m.get("party_size") == 5 and is_matchmaking(m.get("lobby")) and (dur_to_s(m.get("duration")) or 0) >= 300
    ]
    hits = [m for m in party if in_fifteenth_minute(dur_to_s(m.get("duration")))]
    if not is_timed_account(len(party), len(hits)):
        return []
    return sorted(hits, key=lambda m: m.get("date") or "", reverse=True)


def default_targets(matches: list, throw_limit: int = THROW_TARGETS) -> list:
    """Games worth fetching in full: scripted-build games, plus the newest
    arranged short games (thrown ranked games, games ended on the
    fifteen-minute mark) of an account that carries that signature."""
    out = [m for m in matches if is_bot_signature(m)]
    seen = {m.get("match_id") for m in out}
    for extra in (thrown_games(matches), fifteen_minute_games(matches)):
        for m in extra[:throw_limit]:
            if m.get("match_id") not in seen:
                seen.add(m.get("match_id"))
                out.append(m)
    return out


_od_constants: Constants | None = None


def od_constants() -> Constants:
    global _od_constants
    if _od_constants is None:
        _od_constants = Constants(fetch=od_fetch)
    return _od_constants


def scrape_match_opendota(match_id: int) -> dict | None:
    """One match from OpenDota: the stored (or freshly fetched) document
    converted to the parsed-page shape. No Dotabuff request, no raw HTML."""
    MATCHES_DIR.mkdir(parents=True, exist_ok=True)
    out = MATCHES_DIR / f"{match_id}.json"
    if out.exists():
        return json.loads(out.read_text())
    odf = MATCHES_DIR / f"{match_id}.opendota.json"
    try:
        od = json.loads(odf.read_text())
    except (OSError, json.JSONDecodeError):
        od = od_fetch(f"/matches/{match_id}")
        if od and od.get("players"):
            odf.write_text(json.dumps(od, separators=(",", ":")))
    parsed = match_from_opendota(od, od_constants()) if od else None
    if parsed is None:
        print(f"   match {match_id}: OpenDota has no usable record", file=sys.stderr)
        return None
    out.write_text(json.dumps(parsed, ensure_ascii=False, separators=(",", ":")))
    return parsed


def scrape_match(match_id: int, client: DotabuffClient) -> dict | None:
    MATCHES_DIR.mkdir(parents=True, exist_ok=True)
    out = MATCHES_DIR / f"{match_id}.json"
    if out.exists():
        return json.loads(out.read_text())
    try:
        parsed = parse_match_page(client.get(f"/matches/{match_id}"))
    except RuntimeError as e:
        print(f"   match {match_id}: {e}", file=sys.stderr)
        return None
    parsed["match_id"] = match_id
    parsed["source"] = "dotabuff"
    out.write_text(json.dumps(parsed, indent=2, ensure_ascii=False))
    return parsed


def select_targets(matches: list, args) -> list:
    """Match selection shared by deep-scrape and OpenDota enrichment.
    Default (no --mode/--sig-items/--max-items): scripted-build matches plus
    the newest thrown ranked games (see default_targets).
    --mode filters by exact game mode; --sig-items requires >= --min-sig of
    the given item names in final items; --max-items requires <= that many
    final items (empty/near-empty builds)."""
    if args.all:
        return list(matches)
    has_filter = (
        getattr(args, "mode", None) or getattr(args, "sig_items", None)
        or getattr(args, "max_items", None) is not None
    )
    if not has_filter:
        return default_targets(matches, getattr(args, "throw_limit", THROW_TARGETS))
    out = matches
    if getattr(args, "mode", None):
        out = [m for m in out if m.get("mode") == args.mode]
    if getattr(args, "sig_items", None):
        wanted = [s.strip().lower() for s in args.sig_items.split(",")]

        def has_sig(m):
            names = [i.get("item", "").lower() for i in (m.get("items") or [])]
            return sum(1 for w in wanted if any(w in n for n in names)) >= args.min_sig

        out = [m for m in out if has_sig(m)]
    if getattr(args, "max_items", None) is not None:
        out = [m for m in out if len(m.get("items") or []) <= args.max_items]
    return out


def cmd_matches(args):
    opendota = args.source == "opendota"
    client = None if opendota else DotabuffClient(
        SESSION_FILE, impersonate=args.impersonate, min_delay=args.delay, max_delay=args.delay * 2.2)
    matches = json.loads((player_dir(args.player_id) / "parsed" / "matches.json").read_text())
    targets = select_targets(matches, args)
    if getattr(args, "mode", None) or getattr(args, "sig_items", None) or getattr(args, "max_items", None) is not None:
        print(f"{len(targets)}/{len(matches)} matches match the filter; deep-scraping those (resume-safe)")
    else:
        print(f"{len(targets)}/{len(matches)} matches are scripted-build or arranged short games; fetching those from {args.source} (resume-safe)")
    done = skipped = 0
    total = len(targets)
    report_progress(phase="deep-matches", account_id=args.player_id, done=0, total=total, skipped=0)
    for i, m in enumerate(targets, 1):
        if m.get("match_id") and (MATCHES_DIR / f"{m['match_id']}.json").exists():
            skipped += 1
        elif (scrape_match_opendota(m["match_id"]) if opendota else scrape_match(m["match_id"], client)):
            done += 1
        if i % 5 == 0 or i == total:
            report_progress(phase="deep-matches", account_id=args.player_id, done=i, total=total, fetched=done, skipped=skipped)
            print(f"   {i}/{total} done ({done} fetched, {skipped} skipped)", flush=True)
    print(f"deep scrape complete: {done} fetched, {skipped} already present, {total} total")


# ---------------------------------------------------------------- network ---


OD_API = "https://api.opendota.com/api"
OD_UA = {"User-Agent": "dota-lobby-research/0.1"}


_od_lock = threading.Lock()
_od_cooldown_until = 0.0


def _od_cooldown(sec: float):
    """Throttle ALL OpenDota workers (not just the failing request)."""
    global _od_cooldown_until
    with _od_lock:
        _od_cooldown_until = max(_od_cooldown_until, time.time() + sec)


def _od_wait():
    global _od_cooldown_until
    while True:
        with _od_lock:
            wait = _od_cooldown_until - time.time()
        if wait <= 0:
            return
        time.sleep(min(wait, 5))


# ---- OpenDota call budget ----
# Keyed calls are billed, so an unattended run needs a ceiling. Every HTTP
# attempt is counted (a parse request counts as ten, as OpenDota bills it) in
# data/progress/opendota_calls.json, per UTC day. With no budget set nothing
# is enforced and od_fetch never raises.
OD_CALLS_FILE = PROGRESS_DIR / "opendota_calls.json"
_od_budget = {"daily": None, "total": None, "spent": 0, "since": None}
_od_calls_lock = threading.Lock()
# outcome of the calling thread's last od_fetch: None | "404" | "http" | "network"
_od_tls = threading.local()


def od_last_error() -> str | None:
    return getattr(_od_tls, "last_error", None)


class BudgetExhausted(RuntimeError):
    """The OpenDota call budget is spent; .scope is 'daily' or 'total'."""

    def __init__(self, scope: str):
        super().__init__(f"OpenDota {scope} call budget is spent")
        self.scope = scope


def set_od_budget(daily: int | None, total: int | None, spent: int = 0, since: str | None = None):
    """`since` (a UTC date, YYYY-MM-DD) makes the total cover every keyed call
    any command has made from that day on, read from the shared day file, so
    it matches what the key is billed. Without it the total counts this
    process only."""
    _od_budget.update(daily=daily, total=total, spent=spent, since=since)
    if since:
        _od_budget["spent"] = od_calls_since(since)


def od_calls_since(day: str) -> int:
    try:
        return sum(n for d, n in json.loads(OD_CALLS_FILE.read_text()).items() if d >= day)
    except (OSError, json.JSONDecodeError):
        return 0


def od_calls_today() -> int:
    try:
        return json.loads(OD_CALLS_FILE.read_text()).get(datetime.now(timezone.utc).date().isoformat(), 0)
    except (OSError, json.JSONDecodeError):
        return 0


def _od_count(cost: int = 1):
    """Count `cost` calls against today and the budget. The day file is
    locked while it is updated, so two commands running at once (a harvest
    and a control sample, say) do not lose each other's counts."""
    import fcntl

    with _od_calls_lock:
        PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
        day = datetime.now(timezone.utc).date().isoformat()
        since = _od_budget.get("since")
        with open(OD_CALLS_FILE, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                days = json.loads(f.read() or "{}")
            except json.JSONDecodeError:
                days = {}
            spent = sum(n for d, n in days.items() if d >= since) if since else _od_budget["spent"]
            if _od_budget["total"] is not None and spent + cost > _od_budget["total"]:
                _od_budget["spent"] = spent
                raise BudgetExhausted("total")
            if _od_budget["daily"] is not None and days.get(day, 0) + cost > _od_budget["daily"]:
                raise BudgetExhausted("daily")
            days[day] = days.get(day, 0) + cost
            f.seek(0)
            f.truncate()
            f.write(json.dumps(dict(sorted(days.items())[-60:])))
        _od_budget["spent"] = spent + cost


_od_api_key: str | None = None


def od_api_key() -> str:
    """OpenDota key: OPENDOTA_API_KEY env var first, opendota.json fallback.

    Cached after first load (od_fetch runs on worker threads — no point
    re-reading the file per request)."""
    global _od_api_key
    if _od_api_key is None:
        _od_api_key = os.environ.get("OPENDOTA_API_KEY") or json.loads((ROOT / "opendota.json").read_text())["api_key"]
    return _od_api_key


def od_fetch(path: str, method: str = "GET", tries: int = 6) -> dict | None:
    """Fetch from the OpenDota API. Returns None on failure; the only thing
    it raises is BudgetExhausted, when a call budget is set and spent.
    429 and 5xx responses trigger a global cooldown shared by all workers."""
    key = od_api_key()
    sep = "&" if "?" in path else "?"
    for attempt in range(tries):
        _od_wait()
        _od_count(10 if path.startswith("/request/") else 1)
        req = urllib.request.Request(
            f"{OD_API}{path}{sep}api_key={key}", data=b"" if method == "POST" else None,
            method=method, headers=OD_UA,
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                _od_tls.last_error = None
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            _od_tls.last_error = "http"
            if e.code == 404:
                _od_tls.last_error = "404"
                return None
            if e.code == 429:
                retry_after = e.headers.get("retry-after")
                wait = float(retry_after) if (retry_after or "").isdigit() else 65.0
                _od_cooldown(wait)
                print(f"  od_fetch 429 on {path}; cooling down {wait:.0f}s", file=sys.stderr, flush=True)
                continue
            wait = min(120.0, 15.0 * (2 ** attempt))
            _od_cooldown(wait)
            print(f"  od_fetch HTTP {e.code} on {path}; cooling down {wait:.0f}s (attempt {attempt + 1})", file=sys.stderr, flush=True)
            continue
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError,
                http.client.HTTPException, ValueError) as e:
            # HTTPException covers a body cut off mid-read; ValueError covers a
            # 200 whose body is not valid JSON (truncated or garbled).
            _od_tls.last_error = "network"
            wait = min(60.0, 10.0 * (attempt + 1))
            _od_cooldown(wait * 0.5)
            print(f"  od_fetch {type(e).__name__} on {path} (attempt {attempt + 1})", file=sys.stderr, flush=True)
            continue
    return None


def cmd_opendota(args):
    """Fetch/queue OpenDota parses for matches to get account_ids + party sizes."""
    matches = json.loads((player_dir(args.player_id) / "parsed" / "matches.json").read_text())
    targets = select_targets(matches, args)
    ids = [m["match_id"] for m in targets if m.get("match_id")]
    print(f"{len(ids)} target matches for OpenDota enrichment")

    def save(mid, data):
        (MATCHES_DIR / f"{mid}.opendota.json").write_text(json.dumps(data, indent=2))

    # phase 1: fetch any already-parsed matches (parallel — OpenDota latency
    # can be ~50s per request; 6 workers stays far below the 60 req/min cap)
    to_queue = []
    saved = 0

    def check_match(mid: int):
        f = MATCHES_DIR / f"{mid}.opendota.json"
        if f.exists():
            return mid, None
        return mid, od_fetch(f"/matches/{mid}")

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=6) as ex:
        for mid, d in ex.map(check_match, ids):
            if d and d.get("players") and "account_id" in d["players"][0]:
                save(mid, d)
                saved += 1
                report_progress(phase="opendota-fetch", account_id=args.player_id, total=len(ids), saved=saved, need_parse=len(to_queue))
                if saved % 10 == 0:
                    print(f"  {saved} already-parsed matches saved", flush=True)
            elif d:
                to_queue.append(mid)
    print(f"phase 1 done: {saved} saved, {len(to_queue)} need parsing", flush=True)

    # phase 2: handle matches without a usable doc.
    # Replays expire ~10 days after a match, so older games can NEVER be
    # replay-parsed — submitting parse jobs for them just creates stuck jobs
    # that stall polling. Old matches get a basic-doc retry instead; only
    # recent matches get a parse job.
    jobs_file = MATCHES_DIR / "parse_jobs.json"
    jobs = json.loads(jobs_file.read_text()) if jobs_file.exists() else {}
    submitted = 0
    retried_basic = 0
    now_ts = time.time()
    date_of = {m.get("match_id"): m.get("date") for m in targets}
    for i, mid in enumerate(to_queue, 1):
        if str(mid) in jobs:
            continue
        mdate = date_of.get(mid)
        old = False
        if mdate:
            try:
                old = (now_ts - datetime.fromisoformat(mdate).timestamp()) > 11 * 86400
            except Exception:
                old = False
        if old:
            # Basic-doc retry for old matches. Valve serves match details
            # (roster + account_ids) forever — only replay PARSING expires,
            # so we never submit parse jobs here. Failures are OpenDota-side
            # (5xx bursts, transient errors), hence the plain retry.
            d = od_fetch(f"/matches/{mid}")
            if d and d.get("players") and "account_id" in d["players"][0]:
                save(mid, d)
                retried_basic += 1
            else:
                print(f"  {mid}: no usable doc from OpenDota yet (transient errors); retry next run", flush=True)
            continue
        r = od_fetch(f"/request/{mid}", method="POST")
        if r is None:
            # transient API failure — leave unrecorded so a rerun retries it
            print(f"  submit failed (transient) for {mid}; will retry on next run", flush=True)
        elif r.get("job"):
            jobs[str(mid)] = r["job"]["jobId"]
            jobs_file.write_text(json.dumps(jobs))
            submitted += 1
            report_progress(phase="opendota-submit", account_id=args.player_id, done=i, total=len(to_queue), submitted=submitted)
            print(f"  queued parse {mid} (job {r['job']['jobId']})", flush=True)
        else:
            jobs[str(mid)] = None  # permanent failure (e.g. replay unavailable)
            jobs_file.write_text(json.dumps(jobs))
            print(f"  parse request failed permanently for {mid}", flush=True)
        time.sleep(1.1)  # counts as 10 calls each; stay well under 60/min
    print(f"phase 2 done: {submitted} parse jobs submitted, {retried_basic} old matches re-fetched", flush=True)

    # phase 3: poll ONLY the parse jobs submitted this run. The jobs file
    # accumulates stuck/abandoned jobs from older runs (expired replays) —
    # polling those burned the entire max-wait budget for nothing.
    if args.no_poll:
        return
    live = [int(mid) for mid in to_queue if jobs.get(str(mid)) and not (MATCHES_DIR / f"{mid}.opendota.json").exists()]
    if not live:
        print("no live parse jobs this run; skipping polling", flush=True)
        return
    budget = min(args.max_wait, 10) * 60
    deadline = time.time() + budget
    pending = live
    print(f"polling {len(pending)} parse jobs submitted this run (budget {budget // 60} min; stale jobs skipped)", flush=True)
    report_progress(phase="opendota-poll", account_id=args.player_id, pending=len(pending), saved_total=len(list(MATCHES_DIR.glob("*.opendota.json"))))
    while pending and time.time() < deadline:
        still = []
        for mid in pending:
            f = MATCHES_DIR / f"{mid}.opendota.json"
            d = od_fetch(f"/matches/{mid}")
            if d and d.get("players") and "account_id" in d["players"][0]:
                save(mid, d)
                print(f"  {mid}: parsed, saved", flush=True)
            else:
                still.append(mid)
            report_progress(phase="opendota-poll", account_id=args.player_id, pending=len(still), saved_total=len(list(MATCHES_DIR.glob("*.opendota.json"))))
            time.sleep(0.7)
        pending = still
        if pending:
            print(f"  {len(pending)} still parsing; sleeping 30s")
            time.sleep(30)
    print(f"done: {len(ids) - len(pending)} enriched, {len(pending)} still pending (rerun to resume)")


def _anon_targets() -> list[dict]:
    """Matches whose dotabuff roster has anonymous players that the stored
    OpenDota doc cannot demask (no doc, or doc players with null account_ids).
    Note: null ids are usually Valve's privacy masking ("anonymous" players) —
    no amount of reparsing recovers those identities."""
    targets = []
    for f in sorted(MATCHES_DIR.glob("*.json")):
        if f.name.endswith(".opendota.json") or not f.stem.isdigit():
            continue
        m = json.loads(f.read_text())
        ps = m.get("players") or []
        anon = [i for i, p in enumerate(ps) if p.get("account_id") is None]
        if not anon:
            continue
        slots = [
            (0 if ps[i].get("faction") == "radiant" else 128) + (ps[i].get("slot_index") or i % 5)
            for i in anon
        ]
        odf = f.with_name(f.name.replace(".json", ".opendota.json"))
        try:
            od = json.loads(odf.read_text())
        except (OSError, json.JSONDecodeError):
            od = None
        od_by_slot = {op.get("player_slot"): op for op in (od or {}).get("players") or []}
        unresolved = sum(
            1 for s in slots
            if (od_by_slot.get(s) or {}).get("account_id") is None
        )
        if unresolved:
            targets.append({"match_id": m["match_id"], "date": m.get("date"), "slots": slots, "has_od": od is not None})
    return targets


def _doc_resolves(doc: dict | None, slots: list[int]) -> bool:
    """True if a fetched doc has account_ids for every anonymous slot."""
    if not doc:
        return False
    by_slot = {op.get("player_slot"): op for op in doc.get("players") or []}
    return all((by_slot.get(s) or {}).get("account_id") is not None for s in slots)


def cmd_anon_reparse(args):
    """OpenDota re-enrichment for matches that still have anonymous roster
    slots: refresh stored docs and submit GC-backed parse jobs — game-coordinator
    match details (account ids + names) come back even for matches whose
    replays have long expired; only the rich per-player stats are lost."""
    targets = _anon_targets()
    stale = targets
    print(f"{len(targets)} matches with anonymous slots, all targeted "
          f"({sum(1 for t in targets if t['has_od'])} have a stored doc; stale docs are re-fetched)")

    def save(mid, data):
        (MATCHES_DIR / f"{mid}.opendota.json").write_text(json.dumps(data, indent=2))

    from concurrent.futures import ThreadPoolExecutor

    # phase 1: refresh basic docs. Null-id docs still carry leaver_status +
    # hero data used by the build, so they are stored even when no id comes back.
    to_queue = []
    improved = 0

    def check_match(t):
        mid = t["match_id"]
        f = MATCHES_DIR / f"{mid}.opendota.json"
        stored = json.loads(f.read_text()) if f.exists() else None
        # no stored doc, or it still can't demask the anonymous slots -> fetch
        if stored is not None and _doc_resolves(stored, t["slots"]):
            return mid, None, t
        d = od_fetch(f"/matches/{mid}")
        return mid, d, t

    with ThreadPoolExecutor(max_workers=6) as ex:
        for mid, d, t in ex.map(check_match, stale):
            # store whatever doc we got: even a privacy-masked one (null ids)
            # still carries leaver_status + patch data used by the build
            if d and d.get("players"):
                save(mid, d)
                improved += 1
                report_progress(phase="anon-fetch", done=improved, total=len(stale), need_parse=len(to_queue))
                if improved % 25 == 0:
                    print(f"  {improved} docs refreshed", flush=True)
            # queue for parse jobs only if identities are still missing
            if not _doc_resolves(d, t["slots"]):
                to_queue.append(t)
    print(f"phase 1 done: {improved} docs saved, {len(to_queue)} matches still missing identities", flush=True)

    # phase 2: submit parse jobs for everything still missing identities.
    # Replay retention does NOT gate identity recovery: the game-coordinator
    # step of a parse job fetches full match details (account ids) even when
    # the replay itself has expired — only the rich per-player stats are lost.
    jobs_file = MATCHES_DIR / "parse_jobs.json"
    jobs = json.loads(jobs_file.read_text()) if jobs_file.exists() else {}
    submitted = 0
    for t in to_queue:
        mid = t["match_id"]
        if str(mid) in jobs:
            continue
        r = od_fetch(f"/request/{mid}", method="POST")
        if r is None:
            print(f"  submit failed (transient) for {mid}; will retry on next run", flush=True)
        elif r.get("job"):
            jobs[str(mid)] = r["job"]["jobId"]
            jobs_file.write_text(json.dumps(jobs))
            submitted += 1
            report_progress(phase="anon-submit", submitted=submitted)
            print(f"  queued parse {mid} (job {r['job']['jobId']})", flush=True)
        else:
            jobs[str(mid)] = None  # permanent failure (e.g. match gone from GC)
            jobs_file.write_text(json.dumps(jobs))
            print(f"  parse request failed permanently for {mid}", flush=True)
        time.sleep(1.1)  # counts as 10 calls each; stay well under 60/min
    print(f"phase 2 done: {submitted} parse jobs submitted, "
          f"{sum(1 for t in to_queue if jobs.get(str(t['match_id'])) is None)} permanent failures recorded", flush=True)

    # phase 3: poll parse jobs submitted this run
    if args.no_poll:
        return
    live = [int(mid) for mid in to_queue if jobs.get(str(mid)) and not (MATCHES_DIR / f"{mid}.opendota.json").exists()]
    if not live:
        print("no live parse jobs this run; skipping polling", flush=True)
        return
    budget = min(args.max_wait, 10) * 60
    deadline = time.time() + budget
    pending = live
    print(f"polling {len(pending)} parse jobs (budget {budget // 60} min)", flush=True)
    while pending and time.time() < deadline:
        still = []
        for mid in pending:
            d = od_fetch(f"/matches/{mid}")
            if d and d.get("players") and "account_id" in d["players"][0]:
                save(mid, d)
                print(f"  {mid}: parsed, saved", flush=True)
            else:
                still.append(mid)
            time.sleep(0.7)
        pending = still
        if pending:
            print(f"  {len(pending)} still parsing; sleeping 30s")
            time.sleep(30)
    print(f"done: {len(live) - len(pending)} parsed, {len(pending)} still pending (rerun to resume)")


def cmd_network(args):
    """Collate unique players seen in hour-farm matches into a network registry."""
    registry: dict[int, dict] = {}
    match_files = sorted(MATCHES_DIR.glob("*.json"))
    match_files = [f for f in match_files if f.stem.isdigit() and not f.name.endswith(".opendota.json")]
    matches = [json.loads(f.read_text()) for f in match_files]
    # OpenDota docs demask anonymous roster players (account_id recovered from
    # Steam GetMatchDetails) — same resolution build_data applies, so the
    # registry here covers every involved account the report knows about
    od_of = {}
    for f in match_files:
        odf = f.with_name(f.name.replace(".json", ".opendota.json"))
        if odf.exists():
            try:
                od_of[f.stem] = json.loads(odf.read_text())
            except Exception:
                pass
    start_account = args.player_id
    start_matches = {m["match_id"] for m in matches for p in m.get("players", []) if p.get("account_id") == start_account}
    print(f"collating {len(matches)} archived matches ({len(start_matches)} contain the starting account)")
    for md in matches:
        od = od_of.get(str(md["match_id"]))
        od_players = list((od or {}).get("players") or [])
        od_by_slot = {op.get("player_slot"): op for op in od_players}
        for row_idx, p in enumerate(md.get("players", [])):
            aid = p.get("account_id")
            name = p.get("name")
            op = None  # reset per row — a leaked value would demask anonymous
            # players of matches without OpenDota data with the wrong account
            if od_players:
                slot = (0 if p.get("faction") == "radiant" else 128) + (p.get("slot_index") or row_idx % 5)
                op = od_by_slot.get(slot)
                if op is None and aid:
                    op = next((x for x in od_players if x.get("account_id") == aid), None)
                if op is not None:
                    if aid is None and op.get("account_id") is not None:
                        aid = op["account_id"]
                    name = name or op.get("personaname")
            if not aid:
                continue
            e = registry.setdefault(aid, {
                "account_id": aid, "names": set(), "heroes": set(), "sig_matches": 0,
                "all_matches": 0, "signatures": {}, "matches": [], "scraped": False,
            })
            e["all_matches"] += 1
            # bot-signature game: the player's own final build matches any bot
            # pattern (treads-stacking, primitive drums/bracers kits, stacked
            # items, empty builds) — NOT just treads. All patterns come from
            # detection.signature_of, the shared source of truth.
            sig = signature_of(active_slugs(p))
            sig_game = (
                sig != "clean"
                and has_build_evidence(p.get("items"), md.get("duration"))
            )
            if sig_game:
                e["sig_matches"] += 1
                e["signatures"][sig] = e["signatures"].get(sig, 0) + 1
            e["matches"].append({"match_id": md["match_id"], "hero": p.get("hero"), "signature": sig if sig_game else None, "with_start": start_account in {x.get("account_id") for x in md.get("players", [])} or md["match_id"] in start_matches})
            if name:
                e["names"].add(name)
            if p.get("hero"):
                e["heroes"].add(p["hero"])
    for e in registry.values():
        e["names"] = sorted(e["names"])
        e["heroes"] = sorted(e["heroes"])
        e["start_cooccurrence"] = sum(1 for mm in e["matches"] if mm["with_start"])
    out = ROOT / "data" / "network" / "players.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(sorted(registry.values(), key=lambda e: -e["sig_matches"]), indent=2, ensure_ascii=False))
    top = [e for e in registry.values() if e["sig_matches"] >= args.min_games]
    print(f"registry: {len(registry)} unique players -> {out}")
    print(f"players with >= {args.min_games} bot-signature games: {len(top)}")
    print(f"{'account_id':>12}  {'sig':>5}  {'all':>4}  signatures  names")
    for e in top[: args.limit or 40]:
        mix = " ".join(f"{k}:{v}" for k, v in sorted(e["signatures"].items(), key=lambda x: -x[1]))
        print(f"{e['account_id']:>12}  {e['sig_matches']:>5}  {e['all_matches']:>4}  {mix:<24}  {', '.join(e['names']) or '(anonymous)'}")


def cmd_scrape_network(args):
    """Scrape dotabuff profiles for collated network players (resumable)."""
    client = DotabuffClient(SESSION_FILE, impersonate=args.impersonate, min_delay=args.delay, max_delay=args.delay * 2.2)
    reg_file = ROOT / "data" / "network" / "players.json"
    registry = json.loads(reg_file.read_text())

    # involved set (bot-side participation), exported by build_data — includes
    # accounts with zero signature games of their own (fillers in every era).
    # Private members
    # fail their archive but the overview initializes their profile.
    involved_file = ROOT / "data" / "network" / "involved.json"
    involved: set[int] = set()
    if involved_file.exists():
        try:
            involved = set(json.loads(involved_file.read_text())["accounts"])
        except Exception:
            involved = set()

    def archive_state(e):
        pdir = ROOT / "data" / "players" / str(e["account_id"])
        mf = pdir / "parsed" / "matches.json"
        af = pdir / "parsed" / "archive.json"
        if af.exists():
            try:
                status = json.loads(af.read_text()).get("status")
                # probed = profile initialized but the full archive is pending
                if status == "probed":
                    return "probed"
                # complete (history exhausted) or max-depth (scraped to the
                # page cap) — either way there is nothing more to fetch
                if status in ("complete", "max-depth", "private"):
                    return "ok"
                # blocked = the session was signed out when this account came
                # up: nothing was learned, queue it again
                if status == "blocked":
                    return "missing"
            except Exception:
                pass
        if not mf.exists():
            return "missing"
        try:
            n = len(json.loads(mf.read_text()))
        except Exception:
            return "missing"
        if n == 0:
            return "empty"
        if n >= 490:
            # legacy archive of unknown depth (pre-marker); one re-pass
            # at full depth writes the marker, after which it's "ok"
            return "capped"
        return "ok"

    def _excluded() -> set:
        f = ROOT / "data" / "network" / "excluded.json"
        try:
            data = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            return set()
        return {int(e["account_id"]) if isinstance(e, dict) else int(e) for e in data.get("accounts", [])}

    # sweep targets: farmers (bot-signature evidence in verified lobbies, any
    # pattern: treads/drums/bracers/stacked/empty) plus every involved account
    # not yet archived — build_data's involved set covers all eras, so private
    # accounts get their (failing) archive attempt and profile initialization
    # automatically instead of requiring a manual profile scrape.
    excluded = _excluded()
    if args.probe:
        # probe pass: every involved account without an initialized profile
        targets = [
            e for e in registry
            if e["account_id"] in involved and archive_state(e) in ("missing", "probed")
            and e["account_id"] not in excluded
        ][: args.limit or None]
    else:
        targets = [
            e for e in registry
            if (e["sig_matches"] >= args.min_games or e["account_id"] in involved)
            and e["account_id"] not in excluded
        ][: args.limit or None]
    # prioritise: unarchived/probed accounts first — in probe mode these are
    # ~2 requests each (seconds per account, private or public), so every
    # profile initializes before any slow full archiving begins
    def prio(e):
        state = archive_state(e)
        if state in ("missing", "probed"):
            return 0
        if state == "capped":
            return 1
        return 2
    targets.sort(key=prio)
    print(f"scraping {len(targets)} collated players (>= {args.min_games} bot-signature games or needs archive confirmation)")
    report_progress(phase="archive-accounts", done=0, total=len(targets))
    for i, e in enumerate(targets, 1):
        aid = e["account_id"]
        if archive_state(e) == "ok":
            print(f"[{i}/{len(targets)}] {aid} archive done, skipping", flush=True)
            report_progress(phase="archive-accounts", done=i, total=len(targets), current=aid, skipped=True)
            continue
        state = archive_state(e)
        reason = {
            "missing": "not archived yet",
            "probed": "profile initialized — full archive pending",
            "empty": "empty archive (private profile?)",
            "capped": "legacy capped archive (re-archiving)",
        }.get(state, state)
        print(f"[{i}/{len(targets)}] scraping {aid} ({', '.join(e['names']) or 'anonymous'}, {reason})", flush=True)
        report_progress(phase="archive-accounts", done=i - 1, total=len(targets), current=aid, current_name=e["names"][0] if e["names"] else None)
        try:
            scrape_player(aid, client, 1 if args.probe else args.max_pages, with_tabs=False, probe=args.probe,
                          source=args.source)
        except Exception as ex:
            # transient Dotabuff errors (5xx bursts etc.) must skip the
            # account, not kill the pass — it retries on the next sweep
            print(f"   failed: {type(ex).__name__}: {ex}", file=sys.stderr)
    report_progress(phase="archive-accounts", done=len(targets), total=len(targets), done_all=True)


def cmd_assets(args):
    """Download item icons, hero icons and rank tier icons from dotabuff CDN."""
    from curl_cffi import requests as cr

    dest = ROOT / "site" / "public" / "assets"
    (dest / "items").mkdir(parents=True, exist_ok=True)
    (dest / "heroes").mkdir(parents=True, exist_ok=True)
    def expand_item_slugs(rows):
        """recipe-* slugs have no icons on dotabuff's CDN; download the
        finished item's icon instead."""
        out = set()
        for s in rows:
            if s.startswith("recipe-"):
                out.add(s[len("recipe-"):])
            else:
                out.add(s)
        return out

    slugs = set()
    for f in MATCHES_DIR.glob("*.json"):
        if not f.stem.isdigit() or f.name.endswith(".opendota.json"):
            continue
        for p in json.loads(f.read_text()).get("players", []):
            slugs |= expand_item_slugs(i["slug"] for i in p.get("items") or [])
    for pid_dir in (ROOT / "data" / "players").iterdir():
        mf = pid_dir / "parsed" / "matches.json"
        if mf.exists():
            for m in json.loads(mf.read_text()):
                slugs |= expand_item_slugs(i["slug"] for i in m.get("items") or [])
    print(f"downloading {len(slugs)} item icons, plus heroes")
    heroes_needed = set()
    for pid_dir in (ROOT / "data" / "players").iterdir():
        mf = pid_dir / "parsed" / "matches.json"
        if mf.exists():
            for m in json.loads(mf.read_text()):
                if m.get("hero_slug"):
                    heroes_needed.add(m["hero_slug"])
    for slug in sorted(slugs):
        fp = dest / "items" / f"{slug}.jpg"
        if fp.exists():
            continue
        r = cr.get(f"https://www.dotabuff.com/assets/items/{slug}.jpg", impersonate="chrome", timeout=30)
        if r.status_code == 200:
            fp.write_bytes(r.content)
        else:
            print(f"  item {slug}: HTTP {r.status_code}", file=sys.stderr)
        time.sleep(0.3)
    for slug in sorted(heroes_needed):
        fp = dest / "heroes" / f"{slug}.jpg"
        if fp.exists():
            continue
        r = cr.get(f"https://www.dotabuff.com/assets/heroes/{slug}.jpg", impersonate="chrome", timeout=30)
        if r.status_code == 200:
            fp.write_bytes(r.content)
        else:
            print(f"  hero {slug}: HTTP {r.status_code}", file=sys.stderr)
        time.sleep(0.3)

    # player avatars from steam CDN (recorded in overview pages)
    (dest / "avatars").mkdir(parents=True, exist_ok=True)
    for pdir in sorted((ROOT / "data" / "players").iterdir()):
        ovf = pdir / "parsed" / "overview.json"
        if not ovf.exists():
            continue
        ov = json.loads(ovf.read_text())
        url = ov.get("avatar_url")
        fp = dest / "avatars" / f"{ov['account_id']}.jpg"
        if url and not fp.exists():
            r = cr.get(url, impersonate="chrome", timeout=30)
            if r.status_code == 200:
                fp.write_bytes(r.content)
            time.sleep(0.2)

    # rank medal icons from OpenDota
    (dest / "rank").mkdir(parents=True, exist_ok=True)
    for tier in range(9):
        fp = dest / "rank" / f"rank_icon_{tier}.svg"
        if fp.exists():
            continue
        r = cr.get(f"https://www.opendota.com/assets/images/dota2/rank_icons/rank_icon_{tier}.svg", timeout=30)
        if r.status_code == 200:
            fp.write_bytes(r.content)
        time.sleep(0.2)

    print(f"assets in {dest}")


# ----------------------------------------------------------------- avatars ---

STEAM_DEFAULT_AVATAR = "fef49e7fa7e1997310d705b2a6158ff8dc1cdfeb"  # placeholder hash
AVATARS_DIR = ROOT / "site" / "public" / "assets" / "avatars"

_avatar_tls = threading.local()
_avatar_rate_lock = threading.Lock()
_avatar_last = 0.0
_avatar_spacing = 0.25  # global spacing between Steam Community lookups
_od_avatar_lock = threading.Lock()
_od_avatar_last = 0.0


def _avatar_session():
    """Thread-local curl_cffi session: reuse TLS connections across lookups."""
    s = getattr(_avatar_tls, "session", None)
    if s is None:
        from curl_cffi import requests as cr
        s = cr.Session(impersonate="chrome")
        _avatar_tls.session = s
    return s


_steam_pause_until = 0.0  # set when Steam answers 429: every worker holds off
_steam_refusals = 0       # 429s in a row, for a growing pause


def _steam_refused() -> float:
    """Steam said 429: pause every worker (30 s, doubling to 30 minutes while
    it keeps refusing). Returns the pause in seconds. Refusals have lasted
    over half an hour (15 Nov 2026), so the way through is to ask less."""
    global _steam_pause_until, _steam_refusals
    with _avatar_rate_lock:
        now = time.monotonic()
        if now < _steam_pause_until:      # another worker already called it
            return _steam_pause_until - now
        _steam_refusals += 1
        pause = min(1800.0, 30.0 * 2 ** (_steam_refusals - 1))
        _steam_pause_until = now + pause
    print(f"  Steam is refusing requests (429): pausing {pause:.0f} s", flush=True)
    return pause


def _steam_wait():
    global _avatar_last
    with _avatar_rate_lock:
        wait = max(_avatar_spacing - (time.monotonic() - _avatar_last),
                   _steam_pause_until - time.monotonic())
        if wait > 0:
            time.sleep(wait)
        _avatar_last = time.monotonic()


def _steam_xml(account_id: int, patient: bool = False) -> str | None:
    """Steam community profile XML (public, no key), or None when Steam did
    not answer. Steam refuses in long stretches (429) after a couple of
    thousand lookups: `patient` waits those out (all workers pause together)
    instead of giving the account up after one retry."""
    global _steam_refusals
    sid = 76561197960265728 + account_id
    url = f"https://steamcommunity.com/profiles/{sid}/?xml=1"
    try:
        for attempt in range(8 if patient else 2):
            _steam_wait()
            r = _avatar_session().get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 429:
                if r.status_code == 200:
                    _steam_refusals = 0
                break
            if patient:
                _steam_refused()
            else:
                time.sleep(5)
    except Exception:
        return None
    return r.text if r.status_code == 200 else None


def _steam_avatar(xml: str) -> str:
    """Full-size avatar URL in a profile XML; "" for none or the default."""
    m = re.search(r"<avatarFull><!\[CDATA\[(.*?)\]\]></avatarFull>", xml)
    u = m.group(1).strip() if m else ""
    return "" if STEAM_DEFAULT_AVATAR in u else u


def steam_avatar_url(account_id: int) -> str | None:
    """Steam community XML (public, no key) -> avatar full-size URL. "" when
    Steam answered and the profile has no avatar of its own."""
    xml = _steam_xml(account_id)
    return None if xml is None else _steam_avatar(xml)


def parse_steam_profile(xml: str) -> dict:
    """{"name", "avatar"} from a Steam community profile XML; {} when the
    page is not a profile (Steam's "could not be found" answer)."""
    m = re.search(r"<steamID><!\[CDATA\[(.*?)\]\]></steamID>", xml, re.S)
    if not m:
        return {}
    return {"name": m.group(1).strip(), "avatar": _steam_avatar(xml)}


def opendota_avatar_url(account_id: int) -> str | None:
    """OpenDota player profile -> avatar URL, serialized to respect 60/min."""
    global _od_avatar_last
    with _od_avatar_lock:
        wait = 1.05 - (time.monotonic() - _od_avatar_last)
        if wait > 0:
            time.sleep(wait)
        _od_avatar_last = time.monotonic()
        d = od_fetch(f"/players/{account_id}")
    if not d:
        return None
    p = d.get("profile") or {}
    for key in ("avatarfull", "avatarmedium", "avatar"):
        u = p.get(key)
        if u and STEAM_DEFAULT_AVATAR not in u:
            return u
    return None


def download_avatar(url: str | None) -> bytes | None:
    """GET an avatar URL, accepting only real image bytes (not HTML errors)."""
    if not url:
        return None
    try:
        r = _avatar_session().get(url, timeout=30)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    data = r.content
    is_image = (
        data[:3] == b"\xff\xd8\xff"              # jpeg
        or data[:4] == b"\x89PNG"                  # png
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )
    return data if is_image and len(data) > 200 else None


def _fetch_avatar(aid: int, pdir: Path) -> str | None:
    """One profile: dotabuff overview -> steam xml -> opendota. Returns source."""
    url = None
    ovf = pdir / "parsed" / "overview.json"
    if ovf.exists():
        try:
            url = (json.loads(ovf.read_text()) or {}).get("avatar_url")
        except (OSError, json.JSONDecodeError):
            pass
    data = download_avatar(url)
    source = "dotabuff"
    if not data:
        steam = steam_avatar_url(aid)
        if steam == "":
            # Steam replied and has no avatar for this profile; OpenDota would
            # only serve the same default silhouette, so don't spend a call.
            return None
        data = download_avatar(steam)
        source = "steam"
    if not data:
        data = download_avatar(opendota_avatar_url(aid))
        source = "opendota"
    if not data:
        return None
    (AVATARS_DIR / f"{aid}.jpg").write_bytes(data)
    return source


def cmd_avatars(args):
    """Fill in missing profile avatars: dotabuff overview -> Steam XML -> OpenDota."""
    from concurrent.futures import ThreadPoolExecutor

    global _avatar_spacing
    _avatar_spacing = max(0.05, args.delay)
    AVATARS_DIR.mkdir(parents=True, exist_ok=True)
    todo = []
    for pdir in sorted((ROOT / "data" / "players").iterdir()):
        if not pdir.is_dir() or not pdir.name.isdigit():
            continue
        fp = AVATARS_DIR / f"{pdir.name}.jpg"
        if fp.exists() and not args.refresh:
            continue
        todo.append((int(pdir.name), pdir))
    if args.limit:
        todo = todo[: args.limit]
    total = len(todo)
    print(f"{total} profiles need an avatar", flush=True)

    got = {"dotabuff": 0, "steam": 0, "opendota": 0, "failed": 0}
    report_progress(phase="avatars", done=0, total=total)
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        for i, source in enumerate(ex.map(lambda t: _fetch_avatar(*t), todo), 1):
            if source:
                got[source] += 1
            else:
                got["failed"] += 1
            if i % 100 == 0 or i == total:
                print(
                    f"  {i}/{total}  steam {got['steam']}  dotabuff {got['dotabuff']}  "
                    f"opendota {got['opendota']}  not found {got['failed']}",
                    flush=True,
                )
                report_progress(phase="avatars", done=i, total=total, **got)
    saved = got["steam"] + got["dotabuff"] + got["opendota"]
    have = len(list(AVATARS_DIR.glob("*.jpg")))
    print(f"avatars done: +{saved} saved (steam {got['steam']}, dotabuff {got['dotabuff']}, "
          f"opendota {got['opendota']}), {got['failed']} not found; {have} files total")


# ----------------------------------------------------------------- profiles ---
# Names and pictures change. The roster of an old match keeps the name the
# account had that day, and an avatar is only ever downloaded once, so the
# site drifts from what Steam shows. This re-reads each listed account's
# public Steam profile (no key, no OpenDota calls) into one file the build
# reads, and replaces the avatar when it has changed.

PROFILES_FILE = DATA / "network" / "profiles.json"


def _load_profiles() -> dict:
    try:
        return json.loads(PROFILES_FILE.read_text()).get("profiles") or {}
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}


def _save_profiles(profiles: dict):
    PROFILES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROFILES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "profiles": profiles,
    }, ensure_ascii=False))
    tmp.replace(PROFILES_FILE)


def refresh_profile(aid: int, previous: dict | None) -> tuple[dict | None, bool]:
    """One account from Steam: (entry for profiles.json, avatar replaced).
    None when Steam did not answer, so the account is tried again next run.
    The picture on disk is replaced only when Steam names a different one;
    an account that went back to the default silhouette keeps its old file."""
    xml = _steam_xml(aid, patient=True)
    if xml is None:
        return None, False
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    prof = parse_steam_profile(xml)
    if not prof:
        return {"missing": True, "ts": now}, False
    entry = {"name": prof["name"], "avatar": prof["avatar"], "ts": now}
    fp = AVATARS_DIR / f"{aid}.jpg"
    replaced = False
    if prof["avatar"] and (prof["avatar"] != (previous or {}).get("avatar") or not fp.exists()):
        data = download_avatar(prof["avatar"])
        if data:
            replaced = (not fp.exists()) or fp.read_bytes() != data
            fp.write_bytes(data)
        else:
            entry["avatar"] = (previous or {}).get("avatar", "")  # try the download again next run
    return entry, replaced


def cmd_profiles(args):
    """Refresh names and avatars from Steam for the accounts on the site."""
    from concurrent.futures import ThreadPoolExecutor

    global _avatar_spacing
    _avatar_spacing = max(0.05, args.delay)
    AVATARS_DIR.mkdir(parents=True, exist_ok=True)
    if args.ids:
        ids = list(args.ids)
    elif args.all:
        ids = json.loads((DATA / "network" / "involved.json").read_text())["accounts"]
    else:
        # the accounts that have a page: [[account_id, name], ...]
        ids = [p[0] for p in json.loads((ROOT / "site" / "src" / "data" / "ids.json").read_text())["players"]]
    profiles = _load_profiles()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=args.max_age_days)).isoformat(timespec="seconds")
    todo = [a for a in ids if args.force or (profiles.get(str(a)) or {}).get("ts", "") < cutoff]
    if args.limit:
        todo = todo[: args.limit]
    total = len(todo)
    print(f"{total} of {len(ids)} profiles to refresh from Steam", flush=True)
    got = {"refreshed": 0, "renamed": 0, "avatars": 0, "missing": 0, "failed": 0}
    report_progress(phase="profiles", done=0, total=total)
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        results = ex.map(lambda a: (a, *refresh_profile(a, profiles.get(str(a)))), todo)
        for i, (aid, entry, replaced) in enumerate(results, 1):
            if entry is None:
                got["failed"] += 1
            elif entry.get("missing"):
                got["missing"] += 1
                profiles[str(aid)] = entry
            else:
                old = (profiles.get(str(aid)) or {}).get("name")
                got["refreshed"] += 1
                got["renamed"] += bool(old and old != entry["name"])
                got["avatars"] += replaced
                profiles[str(aid)] = entry
            if i % 500 == 0 or i == total:
                _save_profiles(profiles)
                print(f"  {i}/{total}  refreshed {got['refreshed']}  avatars replaced {got['avatars']}  "
                      f"no such profile {got['missing']}  no answer {got['failed']}", flush=True)
                report_progress(phase="profiles", done=i, total=total, **got)
    _save_profiles(profiles)
    print(f"profiles done: {got['refreshed']} refreshed, {got['avatars']} avatars replaced, "
          f"{got['renamed']} renamed since the last refresh, {got['missing']} not found, "
          f"{got['failed']} without an answer (rerun to retry those). "
          f"Run build_data.py (or wait for the harvest's next rebuild) to put the names on the site.")


# --------------------------------------------------------------------- auto ---

DEEP_DONE_FILE = ROOT / "data" / "network" / "deep_done.json"


def _run_step(cmd: list[str]):
    print(f"$ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=ROOT, check=False)


def cmd_auto(args):
    """Continuous expansion loop:
    collate -> archive new farmers -> deep scrape their bot-signature lobbies
  (treads-stacking, primitive drum/blink kits, empty builds) -> repeat.
    Fillers (no bot-signature evidence in verified lobbies) are never archived
    and are
    pruned from the report at build time (build_data.py). Raw archives stay on
    disk for anything pruned after a full-depth archive.
    """
    subprocess.run([sys.executable, "scraper.py", "assets"], cwd=ROOT, check=False)
    deep_done = json.loads(DEEP_DONE_FILE.read_text()) if DEEP_DONE_FILE.exists() else {}
    start_account = str(args.start_account)

    rounds_total = None if args.forever else args.rounds
    rnd = 0
    try:
      while True:
        rnd += 1
        if rounds_total is not None and rnd > rounds_total:
            break
        report_progress(phase=f"round-{rnd}-collate", round=rnd, rounds=rounds_total or 0)
        _run_step([sys.executable, "scraper.py", "network", start_account, "--min-games", "1"])
        reg_file = ROOT / "data" / "network" / "players.json"
        registry = json.loads(reg_file.read_text())

        # 1. archive every account not yet archived (or with a capped/empty archive)
        report_progress(phase=f"round-{rnd}-sweep", round=rnd, rounds=rounds_total or 0)
        _run_step([sys.executable, "scraper.py", "scrape-network", start_account,
                   "--min-games", "1", "--max-pages", str(args.max_pages), "--source", args.history_source])

        # 2. deep scrape + enrich bot-signature lobbies of accounts not yet
        # deep-scraped (any involved account: any bot-build era).
        # Priority = bot-signature games in the account's own archive (NOT
        # registry lobby-appearances — that only counts verified lobby
        # co-appearances
        # and starves farmers with hundreds of archived signature games but
        # few lobby co-appearances). An account is requeued whenever its
        # archive grew since the last deep scrape; accounts with no signature
        # games are skipped entirely (a deep scrape would be a no-op but
        # would still burn a deep_done slot forever).
        excl_file = ROOT / "data" / "network" / "excluded.json"
        try:
            excl = {int(e["account_id"]) if isinstance(e, dict) else int(e)
                    for e in json.loads(excl_file.read_text()).get("accounts", [])}
        except (OSError, json.JSONDecodeError):
            excl = set()

        def _deep_ts(v):
            # deep_done values: legacy = epoch float, current = {"ts", "sig"}
            if isinstance(v, dict):
                v = v.get("ts")
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0

        todo = []
        for e in registry:
            aid = e["account_id"]
            if aid in excl:
                continue
            mf = ROOT / "data" / "players" / str(aid) / "parsed" / "matches.json"
            if not mf.exists():
                continue
            try:
                archived = json.loads(mf.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            sig = len(default_targets(archived))
            if sig == 0:
                continue  # nothing a deep scrape could fetch from the archive
            # archive untouched since the last deep scrape -> already done
            if mf.stat().st_mtime <= _deep_ts(deep_done.get(str(aid))):
                continue
            todo.append({**e, "sig_matches": sig})
        todo.sort(key=lambda e: (-e["sig_matches"], -e["all_matches"]))
        batch = todo[: args.deep_limit]
        print(f"== round {rnd}: {len(todo)} accounts await deep scraping, doing {len(batch)}", flush=True)
        report_progress(phase=f"round-{rnd}-deep", round=rnd, rounds=rounds_total or 0, done=0, total=len(batch))
        for i, e in enumerate(batch, 1):
            aid = e["account_id"]
            print(f"== deep scraping {aid} ({', '.join(e['names']) or 'anonymous'}), {e['sig_matches']} signature / {e['all_matches']} archived games", flush=True)
            _run_step([sys.executable, "scraper.py", "matches", str(aid), "--source", args.match_source])
            _run_step([sys.executable, "scraper.py", "opendota", str(aid), "--max-wait", str(args.od_max_wait)])
            deep_done[str(aid)] = {"ts": time.time(), "sig": e["sig_matches"]}
            DEEP_DONE_FILE.write_text(json.dumps(deep_done))
            report_progress(phase=f"round-{rnd}-deep", round=rnd, rounds=rounds_total or 0, done=i, total=len(batch),
                            current=aid, current_name=e["names"][0] if e["names"] else None)

        # refresh registry with the newly discovered players before next round
        _run_step([sys.executable, "scraper.py", "network", start_account, "--min-games", "1"])

        if rounds_total is None:
            print(f"== round {rnd} complete; sleeping {args.pause}s before the next round", flush=True)
            time.sleep(args.pause)
    except KeyboardInterrupt:
        print("\nauto stopped", flush=True)
        return

    print("auto pipeline complete", flush=True)


# ------------------------------------------------------------------ harvest ---
# The unattended collector: OpenDota only, no Dotabuff requests, under a call
# budget. Each round archives match histories for registry accounts that lack
# one, fetches the newest flagged-looking games of every archived account,
# then rebuilds so newly found accounts join the next round.

HARVEST_STATUS = PROGRESS_DIR / "harvest.json"
UNAVAILABLE_FILE = MATCHES_DIR / "unavailable.json"
HISTORY_FAILS = PROGRESS_DIR / "history_failures.json"
HARVEST_PER_KIND = 40


def matching_tier(m: dict, builds: set) -> int:
    """How likely one archived game is to be a lobby with matching builds,
    judged by the account's own final items: 2 for stacked boots, a
    drum/blink kit or nothing but boots (about nine in ten of those games on
    disk are such a lobby), 1 for any other build already seen matching
    across a team, 0 for everything else."""
    items = m.get("items") or []
    if (
        (m.get("lobby") or "").lower() == "bot"
        or (dur_to_s(m.get("duration")) or 0) < 300
        or not has_build_evidence(items, m.get("duration"))
    ):
        return 0
    build = tuple(sorted(i["slug"] for i in items[:6] if i["slug"] not in NEUTRAL_SLUGS))
    if is_strong_bot_build(items) or is_boots_only(build):
        return 2
    return 1 if build in builds else 0


def harvest_targets(matches: list, per_kind: int = HARVEST_PER_KIND, builds: set | None = None) -> list:
    """Games of one account worth a full record, newest first within each
    kind: thrown ranked games, games ended on the fifteen-minute mark, and
    builds that are evidence without their lobby. Stricter than
    default_targets: a plain early-game inventory does not qualify.

    With `builds` (the report's "builds" focus) only one kind is left: games
    the account finished on a build that matches across teams elsewhere
    (matching_tier), likeliest first, up to three times `per_kind`."""
    if builds is not None:
        tiers = [(matching_tier(m, builds), m) for m in matches if m.get("match_id")]
        ranked = sorted(
            ((t, m.get("date") or "", m) for t, m in tiers if t),
            key=lambda x: (x[0], x[1]), reverse=True,
        )
        out, seen = [], set()
        for _, _, m in ranked:
            if m["match_id"] not in seen:
                seen.add(m["match_id"])
                out.append(m)
        return out[: per_kind * 3]
    strong = sorted(
        (
            m for m in matches
            if (m.get("lobby") or "").lower() != "bot"
            and has_build_evidence(m.get("items") or [], m.get("duration"))
            and is_strong_bot_build(m.get("items") or [])
        ),
        key=lambda m: m.get("date") or "", reverse=True,
    )
    out, seen = [], set()
    for kind in (thrown_games(matches), fifteen_minute_games(matches), strong):
        for m in kind[:per_kind]:
            if m.get("match_id") and m["match_id"] not in seen:
                seen.add(m["match_id"])
                out.append(m)
    return out


def history_state(account_id: int, refresh_days: float | None = None,
                  recheck_days: float | None = None) -> str:
    """'ok' or the reason an account's match history should be fetched.

    'recheck' is an account that had no public games when it was last looked
    at. People switch their match data on and off, so the answer goes stale:
    an empty archive that never came from OpenDota is always asked again, and
    one that did is asked again once it is `recheck_days` old."""
    pdir = DATA / "players" / str(account_id) / "parsed"
    try:
        a = json.loads((pdir / "archive.json").read_text())
    except (OSError, json.JSONDecodeError):
        return "missing"
    status = a.get("status")
    if recheck_days is not None and status in ("complete", "private"):
        try:
            empty = status == "private" or (pdir / "matches.json").stat().st_size <= 2
        except OSError:
            empty = True
        if empty:
            if a.get("source") != "opendota":
                return "recheck"
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(a["ts"])).total_seconds() / 86400
            except (KeyError, ValueError):
                age = recheck_days
            return "recheck" if age >= recheck_days else "ok"
    if a.get("source") != "opendota":
        # Dotabuff archives stop at 2,500 games; OpenDota returns the rest
        return "capped" if status == "max-depth" else "ok" if status in ("complete", "private") else "partial"
    if status not in ("complete", "private"):
        return "partial"
    if refresh_days and status == "complete":
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(a["ts"])).total_seconds() / 86400
        except (KeyError, ValueError):
            age = 0
        if age >= refresh_days and (a.get("last_match") or "") >= (datetime.now(timezone.utc).date().isoformat()[:7]):
            return "stale"  # still playing this month: look again
    return "ok"


def harvest_account(account_id: int) -> str:
    """Whole match history of one account from OpenDota, and its profile
    (two calls; one when an account that was private still is). Returns
    'archived', 'private' or 'failed'."""
    out = player_dir(account_id)
    # three tries, not six: when OpenDota's player database is struggling a
    # single account can otherwise hold the run up for ten minutes
    rows = od_fetch(history_path(account_id), tries=3)
    if rows is None:
        return "failed"
    fresh = archive_rows_from_opendota(rows, od_constants())
    mf = out / "parsed" / "matches.json"
    try:
        known = json.loads(mf.read_text())
    except (OSError, json.JSONDecodeError):
        known = []
    known_ids = {m.get("match_id") for m in known}
    merged = known + [m for m in fresh if m["match_id"] not in known_ids]
    mf.write_text(json.dumps(merged, ensure_ascii=False, separators=(",", ":")))
    # a Dotabuff overview that is already on disk has more in it; keep it,
    # unless Dotabuff saw a private profile (no games) and there are games now
    ovf = out / "parsed" / "overview.json"
    try:
        existing = json.loads(ovf.read_text())
    except (OSError, json.JSONDecodeError):
        existing = None
    replace = existing is None or existing.get("source") == "opendota" or (fresh and not known)
    # still nothing public and an overview on disk: the profile call adds nothing
    if replace and (fresh or existing is None):
        profile = od_fetch(f"/players/{account_id}", tries=3)
        overview = overview_from_opendota(account_id, profile, fresh)
        ovf.write_text(json.dumps(overview, indent=2, ensure_ascii=False))
        avatar = AVATARS_DIR / f"{account_id}.jpg"
        if overview.get("avatar_url") and not avatar.exists():
            data = download_avatar(overview["avatar_url"])
            if data:
                AVATARS_DIR.mkdir(parents=True, exist_ok=True)
                avatar.write_bytes(data)
    dates = [m["date"] for m in merged if m.get("date")]
    (out / "parsed" / "archive.json").write_text(json.dumps({
        "status": "complete" if merged else "private", "pages": 0, "source": "opendota",
        "last_match": max(dates) if dates else None,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }))
    return "archived" if merged else "private"


def fetch_games(batch: list, fetch, workers: int = 1, interval: float = 0.0):
    """Fetch games up to `workers` at a time; yields (match_id, record,
    last_error) in batch order. Each worker waits `interval` seconds after its
    own request, so the request rate is about workers / (latency + interval).
    An exception in `fetch` (a spent budget, say) surfaces at the yield and
    the games not yet started are dropped. Close the generator to stop early."""
    from concurrent.futures import ThreadPoolExecutor

    def one(mid):
        _od_tls.last_error = None  # a record read from disk makes no call
        record = fetch(mid)
        err = od_last_error()
        if interval:
            time.sleep(interval)
        return mid, record, err

    from collections import deque

    workers = max(1, workers)
    pool = ThreadPoolExecutor(max_workers=workers)
    # Hand the pool a short window at a time rather than the whole batch, so
    # that when one game raises, the games behind it have not already run.
    pending = deque()
    try:
        for mid in batch:
            pending.append(pool.submit(one, mid))
            if len(pending) >= workers * 2:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def _excluded_accounts() -> set:
    try:
        data = json.loads((DATA / "network" / "excluded.json").read_text())
    except (OSError, json.JSONDecodeError):
        return set()
    return {int(e["account_id"]) if isinstance(e, dict) else int(e) for e in data.get("accounts", [])}


def _seconds_to_utc_midnight() -> float:
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return (tomorrow - now).total_seconds()


def cmd_harvest(args):
    """Unattended OpenDota-only collection under a call budget (see above)."""
    try:
        prior = json.loads(HARVEST_STATUS.read_text())
    except (OSError, json.JSONDecodeError):
        prior = {}
    resume = prior if (prior and not args.fresh) else {}
    started = resume.get("started") or datetime.now(timezone.utc).isoformat(timespec="seconds")
    # both budgets count every keyed call from the start day on, whichever
    # command made it, because that is what the key is billed for
    set_od_budget(args.daily_budget or None, args.total_budget, since=started[:10])
    deadline = datetime.fromisoformat(started) + timedelta(days=args.days)
    tally = {k: resume.get(k, 0) for k in ("histories", "private", "now_public", "matches", "no_record", "failed", "rebuilds")}
    state = {"consecutive": 0, "pauses": 0, "last_write": 0.0, "round": resume.get("round", 0)}
    try:
        unavailable = set(json.loads(UNAVAILABLE_FILE.read_text()))
    except (OSError, json.JSONDecodeError):
        unavailable = set()
    try:
        hist_fails = json.loads(HISTORY_FAILS.read_text())
    except (OSError, json.JSONDecodeError):
        hist_fails = {}

    status_lock = threading.Lock()

    def status(phase: str, message: str = "", force: bool = True, **extra):
        with status_lock:  # workers report a spent daily budget from their own threads
            if not force and time.time() - state["last_write"] < 20:
                return
            state["last_write"] = time.time()
            PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
            tmp = HARVEST_STATUS.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "started": started, "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "stops_at": deadline.isoformat(timespec="seconds"), "phase": phase, "message": message,
                "round": state["round"], "calls_today": od_calls_today(), "calls_total": _od_budget["spent"],
                "budget_daily": args.daily_budget, "budget_total": args.total_budget, **tally, **extra,
            }, indent=1))
            tmp.replace(HARVEST_STATUS)

    def say(msg: str):
        print(f"[{datetime.now(timezone.utc).strftime('%m-%d %H:%M:%S')}] {msg}", flush=True)

    def outcome(ok: bool):
        """Circuit breaker: a run of failures means OpenDota is down or
        refusing us. Back off for half an hour; give up after four backoffs
        with nothing succeeding in between."""
        if ok:
            state["consecutive"] = state["pauses"] = 0
            return
        state["consecutive"] += 1
        if state["consecutive"] < 15:
            return
        state["consecutive"] = 0
        state["pauses"] += 1
        if state["pauses"] >= 4:
            raise SystemExit("OpenDota kept failing for two hours; stopped. Rerun `scraper.py harvest` to resume.")
        say("15 failures in a row; pausing 30 minutes")
        status("paused", "OpenDota is failing; waiting 30 minutes")
        _od_cooldown(1800)  # holds every worker, not only this thread
        time.sleep(1800)

    def budgeted(fn):
        """Run one step; when the day's budget is spent, sleep to the next UTC day."""
        while True:
            try:
                return fn()
            except BudgetExhausted as e:
                if e.scope == "total":
                    raise
                wait = _seconds_to_utc_midnight()
                say(f"daily budget of {args.daily_budget} calls spent; sleeping {wait / 3600:.1f}h")
                status("sleeping", "daily call budget spent; resumes at 00:00 UTC")
                time.sleep(wait)

    say(f"harvest: {args.days} days from {started}, "
        f"{f'{args.daily_budget} calls/day' if args.daily_budget else 'no daily cap'}, "
        f"{args.total_budget} calls in total ({_od_budget['spent']} already spent)")
    od_constants()
    try:
        while datetime.now(timezone.utc) < deadline:
            state["round"] += 1
            excluded = _excluded_accounts()
            try:
                doc = json.loads((DATA / "network" / "involved.json").read_text())
                involved = doc["accounts"]
            except (OSError, json.JSONDecodeError, KeyError):
                doc, involved = {}, []
            involved = [a for a in involved if a not in excluded]
            # Under the report's "builds" focus the build lists only accounts
            # from teams with matching builds, in order of how often they
            # matched, along with the builds seen matching: follow those
            # accounts in that order and fetch only games that look like more.
            focus_builds = (
                {tuple(b) for b in doc.get("builds") or []} if doc.get("focus") == "builds" else None
            )
            rank = {aid: i for i, aid in enumerate(involved)} if focus_builds is not None else {}

            # 1. match histories: accounts with none first, then Dotabuff's capped ones
            # ("recheck" is an account that was private when last asked; it
            # takes its turn with the unfetched ones, by how often it matched)
            order = {"missing": 0, "recheck": 0, "partial": 1, "capped": 2, "stale": 3}
            # accounts whose history failed before go to the back, so the same
            # few cannot hold up every round
            need = sorted(
                ((hist_fails.get(str(aid), 0), order[st], rank.get(aid, aid), aid) for aid in involved
                 if (st := history_state(aid, args.refresh_days, args.recheck_private_days)) != "ok"),
            )[: args.history_batch]
            need = [(fails, st, aid) for fails, st, _, aid in need]
            say(f"round {state['round']}: {len(need)} match histories to fetch"
                + (f" (builds focus: {len(involved)} accounts followed)" if focus_builds is not None else ""))
            phase_start, streak = time.time(), 0
            for i, (_, _, aid) in enumerate(need, 1):
                was_private = history_state(aid, None, args.recheck_private_days) == "recheck"
                result = budgeted(lambda: harvest_account(aid))
                outcome(result != "failed")
                tally["failed" if result == "failed" else "private" if result == "private" else "histories"] += 1
                # an account that showed no games before and does now
                tally["now_public"] += was_private and result == "archived"
                if result == "failed":
                    streak += 1
                    hist_fails[str(aid)] = hist_fails.get(str(aid), 0) + 1
                else:
                    streak = 0
                    hist_fails.pop(str(aid), None)
                status("histories", f"{i}/{len(need)} this round", force=False)
                # OpenDota's match histories and its match records fail
                # separately; when histories are failing or crawling, go and
                # fetch games and come back to the rest next round
                if streak >= 3:
                    say(f"  3 histories failed in a row after {i}; moving on to games")
                    break
                if time.time() - phase_start > args.history_minutes * 60 and i < len(need):
                    say(f"  histories are slow ({i} in {args.history_minutes:.0f} minutes); moving on to games")
                    break
                time.sleep(args.interval)
            HISTORY_FAILS.write_text(json.dumps(hist_fails))

            # 2. match records, newest first across every archived account
            queue: dict[int, tuple] = {}
            for aid in involved:
                mf = DATA / "players" / str(aid) / "parsed" / "matches.json"
                try:
                    archived = json.loads(mf.read_text())
                except (OSError, json.JSONDecodeError):
                    continue
                for m in harvest_targets(archived, args.per_kind, focus_builds):
                    mid = m["match_id"]
                    if mid in unavailable or (MATCHES_DIR / f"{mid}.json").exists():
                        continue
                    # likeliest games first under the focus, then newest
                    key = (matching_tier(m, focus_builds) if focus_builds is not None else 0, m.get("date") or "")
                    if mid not in queue or key > queue[mid]:
                        queue[mid] = key
            todo = sorted(queue, key=lambda mid: queue[mid], reverse=True)
            batch = todo[: args.match_batch]
            say(f"round {state['round']}: {len(todo)} games queued, fetching {len(batch)}")
            games = fetch_games(batch, lambda mid: budgeted(lambda: scrape_match_opendota(mid)),
                                workers=args.workers, interval=args.interval)
            with contextlib.closing(games):
                for i, (mid, parsed, err) in enumerate(games, 1):
                    if parsed:
                        tally["matches"] += 1
                        outcome(True)
                    elif err in (None, "404"):
                        # OpenDota answered: it has nothing usable for this match
                        tally["no_record"] += 1
                        unavailable.add(mid)
                        outcome(True)
                    else:
                        tally["failed"] += 1
                        outcome(False)
                    if i % 200 == 0 or i == len(batch):
                        UNAVAILABLE_FILE.write_text(json.dumps(sorted(unavailable)))
                        say(f"  {i}/{len(batch)} games ({tally['matches']} fetched in total, {_od_budget['spent']} calls)")
                    status("matches", f"{i}/{len(batch)} this round, {len(todo) - i} queued", force=False,
                           queue_matches=len(todo) - i)

            # 3. rebuild, so accounts found in the new games join the next round
            if need or batch:
                status("rebuilding", "classifying what was fetched")
                subprocess.run([sys.executable, "build_data.py"], cwd=ROOT, check=False,
                               stdout=subprocess.DEVNULL)
                if not args.no_site:
                    subprocess.run(["deno", "task", "build"], cwd=ROOT / "site", check=False,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                tally["rebuilds"] += 1
                say(f"round {state['round']} done: rebuilt")
            else:
                say(f"nothing left to fetch; checking again in {args.pause / 60:.0f} minutes")
                status("idle", "queues are empty; waiting for accounts to play more")
                time.sleep(args.pause)
        status("finished", f"the {args.days}-day window is over")
        say("harvest window over")
    except BudgetExhausted:
        status("stopped", f"total budget of {args.total_budget} calls spent; raise --total-budget to continue")
        say("total call budget spent; stopping")
    except KeyboardInterrupt:
        status("stopped", "stopped by hand; rerun to resume")
        say("stopped")
    except SystemExit as e:
        status("stopped", str(e))
        raise


# ---------------------------------------------------------- fill-anonymous ---
# Dotabuff and OpenDota hide different players: in the 2,531 games held from
# both, Dotabuff names 3,208 players OpenDota shows as anonymous (and OpenDota
# names 4,230 the other way round). This fetches the Dotabuff page of flagged
# games that still have anonymous players and keeps only its roster, as
# data/matches/<id>.dotabuff.json; build_data.py merges it on the next build.


def has_dotabuff_roster(match_id: int) -> bool:
    """True when the roster on disk already carries what Dotabuff shows: a
    fill-anonymous roster, or a match record scraped from Dotabuff itself."""
    if (MATCHES_DIR / f"{match_id}.dotabuff.json").exists():
        return True
    try:
        return json.loads((MATCHES_DIR / f"{match_id}.json").read_text()).get("source") == "dotabuff"
    except (OSError, json.JSONDecodeError):
        return False


def anonymous_targets() -> list[dict]:
    """Flagged games in the last build that still have an anonymous player and
    no Dotabuff page yet: most anonymous players on a flagged team first, then
    newest."""
    try:
        matches = json.loads((DATA / "build" / "network.json").read_text())["matches"]
    except (OSError, json.JSONDecodeError, KeyError):
        raise SystemExit("no data/build/network.json yet; run build_data.py first")
    targets = []
    for m in matches:
        if not m.get("kind"):
            continue
        anon = [p for p in m["roster"] if p.get("account_id") is None]
        if not anon:
            continue
        mid = m["match_id"]
        if has_dotabuff_roster(mid):
            continue
        targets.append({"match_id": mid, "date": m.get("date") or "", "anonymous": len(anon),
                        "flagged_side": sum(1 for p in anon if p.get("bot_side"))})
    targets.sort(key=lambda t: (t["flagged_side"], t["date"]), reverse=True)
    return targets


def dotabuff_roster(match_id: int, html: str) -> dict:
    """The part of a Dotabuff match page worth keeping: who was in which slot."""
    parsed = parse_match_page(html)
    return {
        "match_id": match_id,
        "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "players": [
            {"faction": p.get("faction"), "slot_index": p.get("slot_index"),
             "account_id": p.get("account_id"), "name": p.get("name")}
            for p in parsed.get("players") or []
        ],
    }


def cmd_fill_anonymous(args):
    targets = anonymous_targets()
    slots = sum(t["anonymous"] for t in targets)
    print(f"{len(targets)} flagged games still have anonymous players ({slots} of them) and no Dotabuff page")
    batch = targets[: args.limit]
    if args.dry_run or not batch:
        print(f"would fetch {len(batch)} Dotabuff match pages, one every {args.delay:.0f}-{args.delay * 2.2:.0f}s")
        return
    client = DotabuffClient(SESSION_FILE, impersonate=args.impersonate, min_delay=args.delay, max_delay=args.delay * 2.2)
    named = fetched = failures = 0
    for i, t in enumerate(batch, 1):
        mid = t["match_id"]
        try:
            doc = dotabuff_roster(mid, client.get(f"/matches/{mid}"))
            failures = 0
        except NotFound:
            doc = {"match_id": mid, "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds"), "players": []}
        except RuntimeError as e:
            # blocked, signed out or a page that no longer parses: do not hammer
            failures += 1
            print(f"   match {mid}: {e}", file=sys.stderr)
            if failures >= 5:
                raise SystemExit("5 Dotabuff failures in a row; stopped. Check the session cookies, then rerun to resume.")
            continue
        (MATCHES_DIR / f"{mid}.dotabuff.json").write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
        fetched += 1
        named += sum(1 for p in doc["players"] if p["account_id"] is not None)
        if i % 25 == 0 or i == len(batch):
            print(f"   {i}/{len(batch)} pages ({fetched} saved)", flush=True)
    print(f"done: {fetched} Dotabuff rosters saved, {named} players named on them. "
          f"Run build_data.py (or wait for the harvest's next rebuild) to merge them.")


# ------------------------------------------------------------------ control ---
# A random sample of ordinary public matches (and of the accounts in them),
# run through the same rules, to see how often the rules fire on games that
# nobody picked for looking suspicious.

CONTROL_DIR = DATA / "control"
# match ids advance by roughly this many per day (measured Oct-Nov 2026)
MATCH_IDS_PER_DAY = 1_500_000


def cmd_control(args):
    (CONTROL_DIR / "players").mkdir(parents=True, exist_ok=True)
    set_od_budget(None, args.max_calls)
    const = od_constants()
    rng = random.Random(args.seed)
    have = {int(f.name.split(".")[0]) for f in CONTROL_DIR.glob("*.opendota.json")}
    latest = od_fetch("/publicMatches")
    if not latest:
        sys.exit("OpenDota /publicMatches returned nothing; try again later")
    top = max(m["match_id"] for m in latest)
    span = int(args.days * MATCH_IDS_PER_DAY)
    print(f"control sample: {len(have)} matches on disk, want {args.n}; sampling the last {args.days} days")
    try:
        while len(have) < args.n:
            page = od_fetch(f"/publicMatches?less_than_match_id={top - rng.randrange(span)}") or []
            # ordinary matchmaking only: unranked and ranked queues, games that were played
            rows = [m for m in page if m.get("lobby_type") in (0, 7) and (m.get("duration") or 0) > 0]
            rng.shuffle(rows)
            for m in rows[: args.per_page]:
                mid = m["match_id"]
                if mid in have or len(have) >= args.n:
                    continue
                od = od_fetch(f"/matches/{mid}")
                parsed = match_from_opendota(od, const) if od else None
                if parsed is None:
                    continue
                (CONTROL_DIR / f"{mid}.opendota.json").write_text(json.dumps(od, separators=(",", ":")))
                (CONTROL_DIR / f"{mid}.json").write_text(json.dumps(parsed, ensure_ascii=False, separators=(",", ":")))
                have.add(mid)
                time.sleep(args.interval)
            print(f"  {len(have)}/{args.n} matches", flush=True)
        # accounts: a random draw of the players in those matches who show their id
        ids = set()
        for f in CONTROL_DIR.glob("*.json"):
            if f.name.endswith(".opendota.json"):
                continue
            ids |= {p["account_id"] for p in json.loads(f.read_text()).get("players", []) if p.get("account_id")}
        done = {int(f.stem) for f in (CONTROL_DIR / "players").glob("*.json")}
        pool = sorted(ids - done)
        rng.shuffle(pool)
        for aid in pool[: max(0, args.accounts - len(done))]:
            rows = od_fetch(history_path(aid))
            if rows is None:
                continue
            (CONTROL_DIR / "players" / f"{aid}.json").write_text(json.dumps(
                archive_rows_from_opendota(rows, const), ensure_ascii=False, separators=(",", ":")))
            done.add(aid)
            if len(done) % 50 == 0:
                print(f"  {len(done)}/{args.accounts} account histories", flush=True)
            time.sleep(args.interval)
        print(f"control sample ready: {len(have)} matches, {len(done)} account histories "
              f"({_od_budget['spent']} calls). Run build_data.py to score it.")
    except BudgetExhausted:
        print(f"stopped at the {args.max_calls}-call ceiling: {len(have)} matches on disk. Rerun to continue.")


def cmd_constants(args):
    """Download OpenDota's item/hero/region id tables into data/constants/."""
    c = od_constants()
    print(f"constants ready: {len(c.items)} items, {len(c.heroes)} heroes")


def cmd_reparse(args):
    """Re-run the parsers over raw HTML found under data/, so a parser fix
    reaches pages that were scraped before it. The scraper no longer keeps
    the pages it fetches, so this only sees pages extracted from
    data/archive/*.tar.zst with tools/archive_raw.py."""
    do_matches = args.matches or not args.players
    do_players = args.players or not args.matches
    if do_matches:
        changed = total = 0
        for raw in sorted(MATCHES_DIR.glob("*.html")):
            if not raw.stem.isdigit():
                continue
            out = raw.with_suffix(".json")
            parsed = parse_match_page(raw.read_text())
            if len(parsed.get("players") or []) != 10:
                continue  # not a scoreboard (challenge page, bot lobby): keep what is there
            parsed["match_id"] = int(raw.stem)
            parsed["source"] = "dotabuff"
            total += 1
            text = json.dumps(parsed, indent=2, ensure_ascii=False)
            if not out.exists() or out.read_text() != text:
                changed += 1
                if not args.dry_run:
                    out.write_text(text)
        print(f"matches: {total} pages parsed, {changed} {'would change' if args.dry_run else 'rewritten'}")
    if do_players:
        changed = total = 0
        for pdir in sorted((DATA / "players").iterdir()):
            pages = sorted((pdir / "raw").glob("matches-p*.html")) if (pdir / "raw").is_dir() else []
            if not pages:
                continue
            total += 1
            fresh = {}
            for page in pages:
                for m in parse_matches_page(page.read_text())["matches"]:
                    if m.get("match_id"):
                        fresh[m["match_id"]] = m
            mf = pdir / "parsed" / "matches.json"
            old = json.loads(mf.read_text()) if mf.exists() else []
            # rows whose page is still on disk are replaced; rows from pages
            # that were archived away (or came from OpenDota) are kept
            merged = [fresh.pop(m.get("match_id"), m) for m in old] + list(fresh.values())
            if merged != old:
                changed += 1
                if not args.dry_run:
                    mf.write_text(json.dumps(merged, indent=2))
        print(f"players: {total} archives with pages on disk, {changed} {'would change' if args.dry_run else 'rewritten'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("session", help="store browser cookies / user-agent")
    s.add_argument("--from-curl", help="paste a 'Copy as cURL (bash)' string from DevTools")
    s.add_argument("--user-agent")
    s.add_argument("--cookie", metavar="NAME=VALUE", action="append")
    s.set_defaults(fn=cmd_session)

    p = sub.add_parser("player", help="scrape player(s)")
    p.add_argument("ids", type=int, nargs="+")
    p.add_argument("--max-pages", type=int, default=50)
    p.add_argument("--delay", type=float, default=2.0)
    p.add_argument("--impersonate", default="chrome", choices=["chrome", "chrome124", "firefox", "safari"])
    p.add_argument("--source", choices=["dotabuff", "opendota"], default="dotabuff",
                   help="match history from Dotabuff's paged list or one OpenDota call")
    p.set_defaults(fn=cmd_player)

    sub.add_parser("report", help="print build-pattern signals for an already-scraped player").add_argument("ids", type=int, nargs="+")

    def add_common(sp):
        sp.add_argument("--delay", type=float, default=2.0)
        sp.add_argument("--impersonate", default="chrome", choices=["chrome", "chrome124", "firefox", "safari"])

    m = sub.add_parser("matches", help="deep-scrape match detail pages for a player's matches")
    m.add_argument("player_id", type=int)
    m.add_argument("--all", action="store_true", help="all matches, not just hour-farm ones")
    m.add_argument("--mode", help="only matches with this exact game mode (e.g. 'Ability Draft')")
    m.add_argument("--sig-items", help="comma-separated item names; match needs >= --min-sig of them")
    m.add_argument("--min-sig", type=int, default=2)
    m.add_argument("--max-items", type=int, help="only matches with <= this many final items (empty/near-empty builds)")
    m.add_argument("--source", choices=["dotabuff", "opendota"], default="dotabuff",
                   help="match pages from Dotabuff or match JSON from OpenDota")
    m.add_argument("--throw-limit", type=int, default=THROW_TARGETS,
                   help="newest arranged short games of each kind to fetch for an account that carries the signature")
    add_common(m)
    m.set_defaults(fn=cmd_matches)

    n = sub.add_parser("network", help="collate players seen in bot-signature games")
    n.add_argument("player_id", type=int)
    n.add_argument("--min-games", type=int, default=1)
    n.add_argument("--limit", type=int, default=40)
    n.set_defaults(fn=cmd_network)

    sn = sub.add_parser("scrape-network", help="scrape dotabuff profiles of collated players")
    sn.add_argument("player_id", type=int, help="starting account (for log naming)")
    sn.add_argument("--min-games", type=int, default=2)
    sn.add_argument("--limit", type=int, default=0, help="0 = no limit")
    sn.add_argument("--max-pages", type=int, default=10)
    sn.add_argument("--tabs", action="store_true", help="also fetch the records tab (slower)")
    sn.add_argument("--probe", action="store_true", help="overview + first matches page only: initialize profiles fast")
    sn.add_argument("--source", choices=["dotabuff", "opendota"], default="dotabuff",
                    help="match histories from Dotabuff's paged list or one OpenDota call each")
    add_common(sn)
    sn.set_defaults(fn=cmd_scrape_network)

    sub.add_parser("assets", help="download item/hero icons for the site").set_defaults(fn=cmd_assets)

    av = sub.add_parser("avatars", help="fill in missing profile avatars (dotabuff -> steam -> opendota)")
    av.add_argument("--refresh", action="store_true", help="re-download avatars that already exist")
    av.add_argument("--limit", type=int, default=0, help="only check N profiles")
    av.add_argument("--workers", type=int, default=3, help="parallel lookups (default 3)")
    av.add_argument("--delay", type=float, default=0.25, help="spacing between Steam lookups (seconds)")
    av.set_defaults(fn=cmd_avatars)

    pf = sub.add_parser("profiles", help="refresh names and avatars of the listed accounts from Steam (no OpenDota calls)")
    pf.add_argument("ids", type=int, nargs="*", help="only these accounts (default: every account with a page)")
    pf.add_argument("--all", action="store_true", help="every account the scraper follows, not only the listed ones")
    pf.add_argument("--force", action="store_true", help="refresh even profiles checked recently")
    pf.add_argument("--max-age-days", type=float, default=7, help="skip profiles refreshed within this many days (default 7)")
    pf.add_argument("--limit", type=int, default=0, help="only refresh N profiles")
    pf.add_argument("--workers", type=int, default=2, help="parallel lookups (default 2)")
    pf.add_argument("--delay", type=float, default=1.0,
                    help="spacing between Steam lookups (seconds, default 1: Steam refuses faster runs)")
    pf.set_defaults(fn=cmd_profiles)

    od = sub.add_parser("opendota", help="OpenDota enrichment: account ids + party sizes")
    od.add_argument("player_id", type=int)
    od.add_argument("--all", action="store_true")
    od.add_argument("--mode", help="only matches with this exact game mode (e.g. 'Ability Draft')")
    od.add_argument("--sig-items", help="comma-separated item names; match needs >= --min-sig of them")
    od.add_argument("--min-sig", type=int, default=2)
    od.add_argument("--max-items", type=int, help="only matches with <= this many final items (empty/near-empty builds)")
    od.add_argument("--no-poll", action="store_true")
    od.add_argument("--max-wait", type=float, default=30, help="polling budget in minutes")
    od.set_defaults(fn=cmd_opendota)

    ar = sub.add_parser("anon-reparse", help="OpenDota re-enrichment for matches with anonymous roster slots")
    ar.add_argument("--no-poll", action="store_true")
    ar.add_argument("--max-wait", type=float, default=20, help="polling budget in minutes")
    ar.set_defaults(fn=cmd_anon_reparse)

    au = sub.add_parser("auto", help="continuous expansion: sweep + deep scrape + collate, N rounds")
    au.add_argument("--start-account", dest="start_account", type=int, default=811754290, help="account id used to expand the network")
    au.add_argument("--forever", action="store_true", help="keep running round after round (until cancelled)")
    au.add_argument("--pause", type=float, default=600, help="seconds to wait between rounds with --forever")
    au.add_argument("--rounds", type=int, default=3)
    au.add_argument("--deep-limit", type=int, default=8, help="max accounts deep-scraped per round")
    au.add_argument("--max-pages", type=int, default=50, help="archive depth for sweeps")
    au.add_argument("--od-max-wait", type=float, default=12, help="OpenDota poll budget per account (minutes)")
    au.add_argument("--match-source", choices=["dotabuff", "opendota"], default="dotabuff",
                    help="where match records come from")
    au.add_argument("--history-source", choices=["dotabuff", "opendota"], default="dotabuff",
                    help="where match histories come from")
    au.set_defaults(fn=cmd_auto)

    sub.add_parser("constants", help="download OpenDota's item/hero id tables").set_defaults(fn=cmd_constants)

    hv = sub.add_parser("harvest", help="unattended OpenDota-only collection under a call budget")
    hv.add_argument("--days", type=float, default=7, help="stop this long after the harvest started")
    hv.add_argument("--daily-budget", type=int, default=12000,
                    help="OpenDota calls per UTC day; 0 for no daily cap, only the total")
    hv.add_argument("--total-budget", type=int, default=86000, help="OpenDota calls for the whole harvest")
    hv.add_argument("--interval", type=float, default=1.0, help="seconds between calls")
    hv.add_argument("--per-kind", type=int, default=HARVEST_PER_KIND, help="newest games of each kind per account")
    hv.add_argument("--history-batch", type=int, default=2000, help="match histories per round")
    hv.add_argument("--history-minutes", type=float, default=45,
                    help="longest a round spends on match histories before moving on to games (default 45)")
    hv.add_argument("--match-batch", type=int, default=4000, help="games per round, before a rebuild")
    hv.add_argument("--workers", type=int, default=1,
                    help="games fetched at the same time (default 1); each worker keeps --interval")
    hv.add_argument("--refresh-days", type=float, default=3, help="re-fetch histories of still-active accounts this old")
    hv.add_argument("--recheck-private-days", type=float, default=7,
                    help="ask again for the history of an account that had no public games this many days ago")
    hv.add_argument("--pause", type=float, default=3600, help="seconds to wait when nothing is queued")
    hv.add_argument("--no-site", action="store_true", help="rebuild the data only, not the site")
    hv.add_argument("--fresh", action="store_true", help="start a new harvest (new window, call count from zero)")
    hv.set_defaults(fn=cmd_harvest)

    fa = sub.add_parser("fill-anonymous",
                        help="fetch Dotabuff rosters for flagged games that still have anonymous players")
    fa.add_argument("--limit", type=int, default=500, help="pages to fetch in this run (default 500)")
    fa.add_argument("--delay", type=float, default=4.0, help="minimum seconds between requests (default 4)")
    fa.add_argument("--impersonate", default="chrome", choices=["chrome", "chrome124", "firefox", "safari"])
    fa.add_argument("--dry-run", action="store_true", help="count the games, fetch nothing")
    fa.set_defaults(fn=cmd_fill_anonymous)

    ct = sub.add_parser("control", help="fetch a random sample of ordinary public matches for the control check")
    ct.add_argument("--n", type=int, default=3000, help="matches in the sample")
    ct.add_argument("--accounts", type=int, default=400, help="account histories to draw from those matches")
    ct.add_argument("--days", type=float, default=85, help="sample from this many days back (OpenDota keeps about 90)")
    ct.add_argument("--per-page", type=int, default=25, help="matches taken from each random point in time")
    ct.add_argument("--interval", type=float, default=0.5, help="seconds between calls")
    ct.add_argument("--max-calls", type=int, default=5000, help="ceiling on OpenDota calls for this command")
    ct.add_argument("--seed", type=int, default=20261110)
    ct.set_defaults(fn=cmd_control)

    rp = sub.add_parser("reparse", help="re-run the parsers over pages extracted from data/archive")
    rp.add_argument("--matches", action="store_true", help="only match pages")
    rp.add_argument("--players", action="store_true", help="only player match lists")
    rp.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    rp.set_defaults(fn=cmd_reparse)

    args = ap.parse_args()
    if args.cmd == "report":
        for account_id in args.ids:
            signal_report(account_id)
    else:
        args.fn(args)


if __name__ == "__main__":
    main()
