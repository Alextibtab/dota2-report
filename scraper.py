#!/usr/bin/env python3
"""Scrape Dotabuff player data and store raw + parsed output.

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
  python3 scraper.py network 811754290 [--min-games N]         # collate lobby players
  python3 scraper.py scrape-network 811754290 [--limit N]      # scrape collated players
  python3 scraper.py assets                                    # download item/hero icons
  python3 scraper.py avatars                                   # fill missing profile avatars (steam/opendota fallback)
  python3 scraper.py auto --start-account <id> --rounds 3      # continuous expand loop
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
import threading
from datetime import datetime, timezone
from pathlib import Path

from dotabuff.client import DotabuffClient, load_session
from dotabuff.parse import parse_match_page, parse_matches_page, parse_player_overview, parse_records_page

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
    (d / "raw").mkdir(parents=True, exist_ok=True)
    (d / "parsed").mkdir(parents=True, exist_ok=True)
    return d


def save(client: DotabuffClient, path: str, params: dict | None, out: Path, name: str):
    html = client.get(path, params=params)
    (out / "raw" / f"{name}.html").write_text(html)
    return html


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


def scrape_player(account_id: int, client: DotabuffClient, max_pages: int = 50, with_tabs: bool = True, probe: bool = False):
    out = player_dir(account_id)
    print(f"== player {account_id} -> {out}")
    report_progress(phase="overview", account_id=account_id, pages_done=0)

    overview_html = save(client, f"/players/{account_id}", None, out, "overview")
    overview = parse_player_overview(overview_html)
    overview["account_id"] = account_id
    (out / "parsed" / "overview.json").write_text(json.dumps(overview, indent=2))
    print(f"   overview: {overview['name']!r} record {overview.get('wins')}-{overview.get('losses')}")

    matches_file = out / "parsed" / "matches.json"
    matches = []
    page = 1
    status = "incomplete"
    while page <= max_pages:
        try:
            html = save(client, f"/players/{account_id}/matches", {"page": page}, out, f"matches-p{page:03d}")
        except RuntimeError as e:
            print(f"   matches page {page}: {e}", file=sys.stderr)
            break
        parsed = parse_matches_page(html)
        rows = parsed["matches"]
        if not rows:
            status = "complete"
            print(f"   page {page}: no rows (end of history or sign-in required)")
            report_progress(phase="archive-pages", account_id=account_id, pages_done=page, done=True)
            break
        print(f"   page {page}: {len(rows)} matches")
        matches.extend(rows)
        report_progress(phase="archive-pages", account_id=account_id, pages_done=page, matches_collected=len(matches))
        if not parsed["next_page"]:
            status = "complete"
            break
        if page >= max_pages:
            # probe mode: profile initialized with one page — the full archive
            # happens in a later pass; "probed" keeps it queued for that
            status = "probed" if probe else "max-depth"
            break
        page += 1

    # merge with any previously collected matches so partial re-runs never lose data
    if matches_file.exists():
        known = json.loads(matches_file.read_text())
        known_ids = {m.get("match_id") for m in known}
        matches = known + [m for m in matches if m.get("match_id") not in known_ids]
    matches_file.write_text(json.dumps(matches, indent=2))
    (out / "parsed" / "archive.json").write_text(json.dumps({
        "status": status, "pages": page if matches or page > 1 else 0,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }))
    print(f"   total matches collected: {len(matches)} ({status})")
    report_progress(phase="archive-pages", account_id=account_id, pages_done=page, total_matches=len(matches), done=True)

    if with_tabs:
        records_html = save(client, f"/players/{account_id}/records", None, out, "records")
        (out / "parsed" / "records.json").write_text(json.dumps(parse_records_page(records_html), indent=2))
        print("   records saved")

        # archive every other public tab (raw only; parse later if needed)
        for tab in ["heroes", "items", "trends", "scenarios", "achievements", "activity"]:
            try:
                save(client, f"/players/{account_id}/{tab}", None, out, tab)
                print(f"   {tab} archived")
            except RuntimeError as e:
                print(f"   {tab}: {e}", file=sys.stderr)
    else:
        print("   skipping archive tabs (fast sweep mode)", flush=True)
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
        scrape_player(account_id, client, args.max_pages)
        if len(args.ids) > 1:
            time.sleep(args.delay)
    for account_id in args.ids:
        signal_report(account_id)


# ------------------------------------------------------------ deep matches ---

MATCHES_DIR = ROOT / "data" / "matches"


# Bot-build detection (item sets + heuristics) lives in detection.py — the
# single source of truth shared with build_data.py.
from detection import has_build_evidence, is_bot_build, signature_of, active_slugs


def is_bot_signature(m: dict) -> bool:
    items = m.get("items") or []
    return has_build_evidence(items, m.get("duration")) and is_bot_build(items)


def scrape_match(match_id: int, client: DotabuffClient) -> dict | None:
    MATCHES_DIR.mkdir(parents=True, exist_ok=True)
    out = MATCHES_DIR / f"{match_id}.json"
    if out.exists():
        return json.loads(out.read_text())
    raw = out.with_suffix(".html")
    try:
        if not raw.exists():
            raw.write_text(client.get(f"/matches/{match_id}"))
        parsed = parse_match_page(raw.read_text())
    except RuntimeError as e:
        print(f"   match {match_id}: {e}", file=sys.stderr)
        return None
    parsed["match_id"] = match_id
    parsed["source"] = "dotabuff"
    out.write_text(json.dumps(parsed, indent=2, ensure_ascii=False))
    return parsed


def select_targets(matches: list, args) -> list:
    """Match selection shared by deep-scrape and OpenDota enrichment.
    Default (no --mode/--sig-items/--max-items): bot-signature matches.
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
        return [m for m in matches if is_bot_signature(m)]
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
    client = DotabuffClient(SESSION_FILE, impersonate=args.impersonate, min_delay=args.delay, max_delay=args.delay * 2.2)
    matches = json.loads((player_dir(args.player_id) / "parsed" / "matches.json").read_text())
    targets = select_targets(matches, args)
    if getattr(args, "mode", None) or getattr(args, "sig_items", None) or getattr(args, "max_items", None) is not None:
        print(f"{len(targets)}/{len(matches)} matches match the filter; deep-scraping those (resume-safe)")
    else:
        print(f"{len(targets)}/{len(matches)} matches match the bot signature (treads-stacking / primitive / empty); deep-scraping those (resume-safe)")
    done = skipped = 0
    total = len(targets)
    report_progress(phase="deep-matches", account_id=args.player_id, done=0, total=total, skipped=0)
    for i, m in enumerate(targets, 1):
        if m.get("match_id") and (MATCHES_DIR / f"{m['match_id']}.json").exists():
            skipped += 1
        elif scrape_match(m["match_id"], client):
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
    """Fetch from the OpenDota API. Never raises: returns None on failure.
    429 and 5xx responses trigger a global cooldown shared by all workers."""
    key = od_api_key()
    sep = "&" if "?" in path else "?"
    for attempt in range(tries):
        _od_wait()
        req = urllib.request.Request(
            f"{OD_API}{path}{sep}api_key={key}", data=b"" if method == "POST" else None,
            method=method, headers=OD_UA,
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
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
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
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
                if status in ("complete", "max-depth"):
                    return "ok"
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
            scrape_player(aid, client, 1 if args.probe else args.max_pages, with_tabs=False, probe=args.probe)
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


def _steam_wait():
    global _avatar_last
    with _avatar_rate_lock:
        wait = _avatar_spacing - (time.monotonic() - _avatar_last)
        if wait > 0:
            time.sleep(wait)
        _avatar_last = time.monotonic()


def steam_avatar_url(account_id: int) -> str | None:
    """Steam community XML (public, no key) -> avatar full-size URL."""
    sid = 76561197960265728 + account_id
    url = f"https://steamcommunity.com/profiles/{sid}/?xml=1"
    _steam_wait()
    try:
        r = _avatar_session().get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 429:
            time.sleep(5)
            _steam_wait()
            r = _avatar_session().get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    except Exception:
        return None
    if r.status_code != 200:
        return None
    m = re.search(r"<avatarFull><!\[CDATA\[(.*?)\]\]></avatarFull>", r.text)
    if not m:
        return ""  # Steam answered, but this profile has no avatar at all
    u = m.group(1).strip()
    if not u or STEAM_DEFAULT_AVATAR in u:
        return ""  # default silhouette: treat as "no avatar"
    return u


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
                   "--min-games", "1", "--max-pages", str(args.max_pages)])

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
            sig = sum(1 for m in archived if is_bot_signature(m))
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
            _run_step([sys.executable, "scraper.py", "matches", str(aid)])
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
    sn.add_argument("--tabs", action="store_true", help="also archive records/heroes/items/etc (slower)")
    sn.add_argument("--probe", action="store_true", help="overview + first matches page only: initialize profiles fast")
    add_common(sn)
    sn.set_defaults(fn=cmd_scrape_network)

    sub.add_parser("assets", help="download item/hero icons for the site").set_defaults(fn=cmd_assets)

    av = sub.add_parser("avatars", help="fill in missing profile avatars (dotabuff -> steam -> opendota)")
    av.add_argument("--refresh", action="store_true", help="re-download avatars that already exist")
    av.add_argument("--limit", type=int, default=0, help="only check N profiles")
    av.add_argument("--workers", type=int, default=3, help="parallel lookups (default 3)")
    av.add_argument("--delay", type=float, default=0.25, help="spacing between Steam lookups (seconds)")
    av.set_defaults(fn=cmd_avatars)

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
    au.set_defaults(fn=cmd_auto)

    args = ap.parse_args()
    if args.cmd == "report":
        for account_id in args.ids:
            signal_report(account_id)
    else:
        args.fn(args)


if __name__ == "__main__":
    main()
