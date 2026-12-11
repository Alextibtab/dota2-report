#!/usr/bin/env python3
"""Prepare JSON data bundles for the Astro site (site/src/data/).

Reads:
  data/players/*/parsed/{overview,matches}.json
  data/matches/{*.json,*.opendota.json}

Writes three kinds of output, so the site build never loads the full dataset:
  site/src/data/            small build-time JSON (summary, id lists, builds)
  site/public/report-data/  gzipped payloads the pages fetch: one per build,
                            and the match and account records packed into
                            bundles (match-bundles/, player-bundles/)
  data/build/               the full classified dataset for local tools
                            (network.json, players.json) - never shipped
  data/report.sqlite        the same data as tables, for ad-hoc queries

Run before building: python3 build_data.py && (cd site && deno task build)
"""

import argparse
import gzip
import hashlib
import json
import re
import shutil
import sqlite3
import statistics
import time
from array import array
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
PLAYERS_DIR = ROOT / "data" / "players"
MATCHES_DIR = ROOT / "data" / "matches"
OUT = ROOT / "site" / "src" / "data"
# full classified dataset for local tools (the spreadsheet export) - too
# large for the site build, which reads only the small files in OUT
BUILD = ROOT / "data" / "build"
DB_FILE = ROOT / "data" / "report.sqlite"
HEROES_DIR = ROOT / "site" / "public" / "assets" / "heroes"
# published client-side data lives under /report-data/ instead of /data/ —
# deno deploy's uploader excludes directories named "data" (root .gitignore
# pattern), which blanked every client-side table on static deployments
PUB = ROOT / "site" / "public" / "report-data"

# Dota 2 x Monster Hunter crossover event (materials from every match,
# sticker capsules craftable at max Hunter Rank)
EVENT_START = datetime(2025, 11, 11, tzinfo=timezone.utc)
EVENT_END = datetime(2026, 2, 6, 23, 59, tzinfo=timezone.utc)


def in_event_window(week_key: str) -> bool:
    """week_key like '2025-W46' -> does that ISO week overlap the event?"""
    try:
        monday = datetime.strptime(f"{week_key}-1", "%G-W%V-%u").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return monday <= EVENT_END and monday + timedelta(days=7) >= EVENT_START


# ---- focus ----
# "focus": "builds" in site/site.config.json narrows the report to the sides
# whose players finished with matching builds (the uniform-builds rule
# below). Games flagged only for their length, or for the accounts in them,
# are set aside: still classified from what is on disk and still in
# data/report.sqlite, but not on the site, and the scraper stops following
# their accounts (data/network/involved.json). Remove the key to publish and
# collect every kind of evidence again.
def load_focus() -> str | None:
    try:
        cfg = json.loads((ROOT / "site" / "site.config.json").read_text())
    except (OSError, ValueError):
        return None
    return cfg.get("focus") or None


FOCUS = load_focus()

# Item slugs + bot-build heuristics live in detection.py (single source of
# truth shared with scraper.py). Side-classification thresholds stay here.
from detection import (
    BOOTS_FINISHED,
    BOOTS_PARTS,
    BOT_TREADS_MIN,
    CORE_SLUGS,
    NEUTRAL_SLUGS,
    PRIMITIVE_SLUGS,
    active_items,
    active_slugs,
    dur_to_s,
    is_boots_only,
    is_bot_build,
    is_strong_bot_build,
    nw_gold,
    has_build_evidence,
    in_fifteenth_minute,
    is_matchmaking,
    is_short_ranked,
    is_timed_account,
    short_ranked_role,
    THROW_MIN_GAMES,
    UNIFORM_MIN_PLAYERS,
    UNIFORM_MIN_SIMILARITY,
    uniform_group,
    THROW_MAX_WIN_RATE,
    TIMED_MIN_GAMES,
    TIMED_MIN_SHARE,
    stacked_slug,
    signature_of,
    treads_in,
)


# ---- bot-lobby classification ----
# A team is a bot side if any rule fires (final item builds, order-insensitive):
#   A  >= 3 players share one non-trivial build
#   B  >= 3 players finish with <= 1 active item
#   C  >= 4 players with >= 2 completed Power Treads
#   D  >= 2 known network accounts + >= 2 players holding >= 1 completed
#      Power Treads (catches partial-build sides queued with the network)
#   U  >= 4 players whose builds match each other (detection.uniform_group):
#      everyone on boots, everyone on Bracers, everyone on the same kit
# A match is a bot lobby if either side fires. Only bot-side members count as
# involved — human opponents never do.
IDENTICAL_MIN = 3
EMPTY_MAX_ITEMS = 1
EMPTY_MIN = 3
TREADS_SIDE_MIN = 4
COHORT_MIN = 2

# Games shorter than this evidence network membership but accrue no
# meaningful playtime (abandons, failed queues) — excluded from every hours
# metric, while still counting as bot games
BOT_MIN_SECS_FOR_HOURS = 600

# A build only counts from a classified lobby when the lobby itself carries
# enough evidence: at least this many players are individually suspicious
# (treads/primitive/stacked/empty) or share their build with a teammate.
# One odd build among ordinary ones is noise — a ragequit buy, a griefer, or
# a human mixed into a partly-bot team — however many copies of one item it
# contains.
LOBBY_EVIDENCE_MIN = 4

# Rules E (primitive-builds) and F (stacked-item) use the slug sets and
# helpers from detection.py (imported above).

# A lobby where both sides queued as complete premade 5-stacks is the farm
# network's matchmaking signature: the operators release two of their own
# stacks together so the matchmaker pairs them against each other. Replay
# review of these lobbies confirmed all ten accounts are bots even when the
# end-game builds look human — the scripts have moved from copied item kits
# to situational buys. Lobby structure, not item choice, is the durable
# signal. Once one known network account is in such a lobby, every player in
# it is on the network.
FULL_STACK_MIN = 5
FULL_STACK_PARTY = 5

# Rules that read the item builds of a side. Everything else links a side to
# the network through the accounts on it (association).
BUILD_RULES = {
    "uniform-builds", "identical-builds", "empty-builds", "treads-stacking", "primitive-builds", "stacked-item",
}

# A build has to turn up in matching groups this often before the scraper
# goes looking for more games that end on it.
SCRAPE_BUILD_MIN = 5

# What the "builds" focus keeps of a classified side: matching builds across
# the team, or a reviewer's verdict on the replay.
FOCUS_RULES = {"uniform-builds", "manual-confirm"}

# A game shorter than this never produced a build to judge: remakes and
# early abandons leave everyone with an empty inventory. Not classified.
MIN_LOBBY_SECS = 300

# A short ranked game is thrown when at least this many players on the losing
# side are accounts that lose nearly every short ranked game they play.
THROW_SIDE_MIN = 3

# ---- evidence tiers ----
# Every account on a classified side is in the registry; only accounts with
# evidence of their own are named on the site.
#   confirmed   scripted builds in several games, the short-ranked win-rate
#               signature, the fifteen-minute signature, or a reviewer's verdict
#   probable    scripted builds in one or two games, a near-perfect short
#               ranked win rate, or repeated appearances in classified games
#   unverified  seen on a classified side only by association - counted,
#               never named
TIER_CONFIRMED_GAMES = 3
TIER_PROBABLE_LOBBIES = 5
LISTED_TIERS = ("confirmed", "probable")


# Rules weak enough on their own to keep an account out of the listed network
# (quarantine) unless an archived game corroborates it. Cohort-only evidence
# can still be an unlucky human stack; the structural rule cannot.
WEAK_RULES = {"cohort"}


def load_verdicts() -> dict:
    """Hand-made verdicts from data/network/review_verdicts.json.

    {"matches": {"<id>": {"verdict": "bot" | "not-bot" | "later", ...}},
     "players": {...}}

    "bot" force-confirms a lobby/account, "not-bot" removes it, "later" only
    bookmarks a case. The file was written by the review page this project
    used to have; it is edited by hand now and survives rebuilds.
    """
    data = load_json(ROOT / "data" / "network" / "review_verdicts.json") or {}

    def _clean(v) -> dict:
        return v if isinstance(v, dict) and v.get("verdict") in ("bot", "not-bot", "later") else {}

    out = {"matches": {}, "players": {}}
    for kind in ("matches", "players"):
        for k, v in (data.get(kind) or {}).items():
            try:
                cleaned = _clean(v)
                if cleaned:
                    out[kind][int(k)] = cleaned
            except (TypeError, ValueError):
                continue
    return out


def full_stack_side(md: dict, fac: str) -> list:
    """The five active players of a complete premade stack on one side."""
    side = [
        p for p in md["roster"]
        if p.get("faction") == fac and not p.get("leaver") and not p.get("abandoned")
    ]
    if len(side) == FULL_STACK_MIN and all(
        (p.get("party_size") or 0) >= FULL_STACK_PARTY for p in side
    ):
        return side
    return []


def classify_team(ps: list, known: set, duration: str | None = None) -> dict | None:
    # players who left/abandoned get their items auto-sold by Dota, which
    # mimics the empty/primitive bot builds — drop statistical leavers
    # (net worth collapsed to near zero) before classifying
    golds = [nw_gold(p.get("net_worth")) for p in ps]
    golds_ok = [g for g in golds if g is not None]
    floor = 0.25 * statistics.median(golds_ok) if len(golds_ok) >= 3 else None
    for p, g in zip(ps, golds):
        if not (g is None or floor is None or g >= floor):
            p["net_worth_collapsed"] = True
    ps = [p for p in ps if not p.get("net_worth_collapsed")]
    builds = [active_items(p) for p in ps]
    tread_players = sum(1 for b in builds if b.count("power-treads") >= BOT_TREADS_MIN)
    empty_players = sum(1 for b in builds if len(b) <= EMPTY_MAX_ITEMS)
    cnt = Counter(tuple(b) for b in builds if len(b) > EMPTY_MAX_ITEMS)
    top_build, top_n = cnt.most_common(1)[0] if cnt else (None, 0)
    known_players = sum(1 for p in ps if p.get("account_id") in known)
    one_tread_players = sum(1 for b in builds if b.count("power-treads") >= 1)
    rules = []
    group = uniform_group(builds)
    if group:
        rules.append({
            "rule": "uniform-builds", "size": len(group), "build": None,
            # nothing but boots on every one of them, or some other shared kit
            "boots": all(is_boots_only(builds[i]) for i in group),
        })
        for i in group:
            ps[i]["uniform"] = True
    if top_n >= IDENTICAL_MIN:
        rules.append({"rule": "identical-builds", "size": top_n, "build": list(top_build)})
    if empty_players >= EMPTY_MIN:
        rules.append({"rule": "empty-builds", "size": empty_players, "build": None})
    if tread_players >= TREADS_SIDE_MIN:
        rules.append({"rule": "treads-stacking", "size": tread_players, "build": None})
    if known_players >= COHORT_MIN and one_tread_players >= 2:
        rules.append({"rule": "cohort", "size": known_players, "build": None})
    primitive_players = sum(1 for b in builds if all(x in PRIMITIVE_SLUGS for x in b))
    core_players = sum(1 for b in builds if sum(1 for x in b if x in CORE_SLUGS) >= 2)
    if primitive_players >= IDENTICAL_MIN and core_players >= 2:
        rules.append({"rule": "primitive-builds", "size": primitive_players, "build": None})
    stacked_players = sum(1 for b in builds if stacked_slug(b) is not None)
    if stacked_players >= IDENTICAL_MIN:
        rules.append({"rule": "stacked-item", "size": stacked_players, "build": None})
    if not rules:
        return None
    # Direct evidence: the players whose own build is part of a pattern that
    # fired. A human who queued into four bots is on the side but not part of
    # it, and must not link other lobbies. Early-game items alone do not
    # count: in a short game everybody finishes with those.
    fired = {r["rule"] for r in rules}
    if fired & BUILD_RULES:
        for p, b in zip(ps, builds):
            if (
                p.get("uniform")
                or ("treads-stacking" in fired and b.count("power-treads") >= BOT_TREADS_MIN)
                or ("stacked-item" in fired and stacked_slug(b) is not None)
                or ("identical-builds" in fired and len(b) > EMPTY_MAX_ITEMS and cnt[tuple(b)] >= 2)
                or ("primitive-builds" in fired and all(x in PRIMITIVE_SLUGS for x in b)
                    and sum(1 for x in b if x in CORE_SLUGS) >= 2)
                or ("empty-builds" in fired and len(b) <= EMPTY_MAX_ITEMS)
            ):
                p["direct"] = True
    return {"rules": rules, "size": max(r["size"] for r in rules)}


def active_side(md: dict, fac: str) -> list:
    """Players of one side who stayed in the game. Disconnected and abandoned
    players are left out everywhere: Dota sells their items, which mimics the
    empty and early-item builds."""
    return [
        p for p in md["roster"]
        if p.get("faction") == fac and not p.get("leaver") and not p.get("abandoned")
    ]


def classify_matches(matches: list, known: set, verdicts: dict | None = None,
                     throwers: set | None = None, timed: set | None = None) -> None:
    """Classify every lobby in place: md["bot_sides"] and per-player
    "bot_side" / "direct" flags.

    `known` are accounts with evidence of their own (scripted builds, the
    short-ranked signature, a reviewer's verdict). Only those can pull another
    lobby in — the association rules never chain."""
    verdicts = verdicts or {}
    throwers = throwers or set()
    timed = timed or set()

    def unclassified(md: dict) -> None:
        md["bot_sides"] = {}
        for p in md["roster"]:
            p["bot_side"] = False

    for md in matches:
        for p in md["roster"]:
            p["direct"] = False
            p["uniform"] = False
        if (md.get("lobby") or "").lower() == "bot":
            # Valve's own scripted bots — a human queuing into bot lobbies is
            # not network activity, no matter what the item builds look like
            unclassified(md)
            continue
        verdict = (verdicts.get(md["match_id"]) or {}).get("verdict")
        if verdict == "not-bot":
            # reviewer watched the replay: never classify this lobby
            unclassified(md)
            continue
        secs = dur_to_s(md.get("duration")) or 0
        if verdict != "bot" and secs < MIN_LOBBY_SECS:
            # remakes and early abandons: nobody has a build to judge
            unclassified(md)
            continue
        stacks = {fac: full_stack_side(md, fac) for fac in ("radiant", "dire")}
        sides = {}
        if verdict == "bot":
            # manual confirmation overrides build evidence: every player in
            # the lobby is a bot (the review page only offers this on lobbies
            # that were already suspicious)
            for fac in ("radiant", "dire"):
                ps = active_side(md, fac)
                if len(ps) >= 3:
                    sides[fac] = {
                        "rules": [{"rule": "manual-confirm", "size": len(ps), "build": None}],
                        "size": len(ps),
                    }
                    for p in ps:
                        p["direct"] = True
        else:
            for fac in ("radiant", "dire"):
                ps = active_side(md, fac)
                if len(ps) >= 3:
                    f = classify_team(ps, known, md.get("duration"))
                    if f:
                        sides[fac] = f
                    # A complete side of accounts that each carry evidence of
                    # their own is evidence, whatever they bought this time.
                    if all(p.get("account_id") in known for p in ps):
                        sides.setdefault(fac, {"rules": [], "size": 0})
                        sides[fac]["rules"].append({
                            "rule": "known-side",
                            "size": len(ps),
                            "build": None,
                        })
                        sides[fac]["size"] = max(sides[fac]["size"], len(ps))
            # Thrown ranked game: a ranked game over inside twenty minutes
            # whose losing side is mostly accounts that lose nearly every
            # such game they play.
            if is_short_ranked(md.get("lobby"), secs) and md.get("radiant_win") is not None:
                loser = "dire" if md["radiant_win"] else "radiant"
                n = sum(1 for p in active_side(md, loser) if p.get("account_id") in throwers)
                if n >= THROW_SIDE_MIN:
                    sides.setdefault(loser, {"rules": [], "size": 0})
                    sides[loser]["rules"].append({"rule": "ranked-throw", "size": n, "build": None})
                    sides[loser]["size"] = max(sides[loser]["size"], n)
            # Fifteen-minute game: a matchmaking game that ended in the minute
            # after 15:00, with a side made up mostly of accounts whose
            # party games end there as a habit.
            if is_matchmaking(md.get("lobby")) and in_fifteenth_minute(secs):
                for fac in ("radiant", "dire"):
                    n = sum(1 for p in active_side(md, fac) if p.get("account_id") in timed)
                    if n >= THROW_SIDE_MIN:
                        sides.setdefault(fac, {"rules": [], "size": 0})
                        sides[fac]["rules"].append({"rule": "fifteen-minute", "size": n, "build": None})
                        sides[fac]["size"] = max(sides[fac]["size"], n)
            # Structural rule: two complete premade 5-stacks in one lobby.
            # Two five-stacks meeting is ordinary matchmaking, so this only
            # counts next to other evidence in the same lobby: a side already
            # classified, or an account with evidence of its own.
            if all(stacks.values()) and (
                sides or any(p.get("account_id") in known for p in md["roster"])
            ):
                for fac in ("radiant", "dire"):
                    sides.setdefault(fac, {"rules": [], "size": 0})
                    sides[fac]["rules"].append({
                        "rule": "full-stack-lobby",
                        "size": FULL_STACK_MIN,
                        "build": None,
                    })
                    sides[fac]["size"] = max(sides[fac]["size"], FULL_STACK_MIN)
        md["bot_sides"] = sides
        for p in md["roster"]:
            p["bot_side"] = p.get("faction") in sides


def lobby_kind(md: dict) -> str | None:
    """What classified a lobby: 'scripted' (item builds), 'short' (an
    arranged short game: thrown ranked, or ended on the fifteen-minute mark),
    'linked' (accounts only) or None."""
    rules = {r["rule"] for f in (md.get("bot_sides") or {}).values() for r in f["rules"]}
    if not rules:
        return None
    if rules & BUILD_RULES or "manual-confirm" in rules:
        return "scripted"
    if rules & {"ranked-throw", "fifteen-minute"}:
        return "short"
    return "linked"


def matching_kind(sides: dict | None) -> str | None:
    """Which matching builds a lobby shows: 'boots' when every matching team
    holds nothing but boots, 'kit' when one shares some other build, None when
    no team's builds match."""
    found = [r for f in (sides or {}).values() for r in f["rules"] if r["rule"] == "uniform-builds"]
    if not found:
        return None
    return "boots" if all(r.get("boots") for r in found) else "kit"


# Lobby kinds that rest on item builds, with and without the focus.
BUILD_KINDS = ("scripted", "boots", "kit")


def focus_on_builds(matches: list) -> None:
    """Narrow classified lobbies to the "builds" focus, in place.

    A side stays only for the rules in FOCUS_RULES, and only the players in
    the matching group keep "direct": a fifth player with a build of their own
    was on that team, nothing more. Lobbies classified for anything else
    become unclassified, and md["kind"] turns into 'boots' or 'kit'."""
    for md in matches:
        sides = {}
        for fac, f in (md.get("bot_sides") or {}).items():
            rules = [r for r in f["rules"] if r["rule"] in FOCUS_RULES]
            if rules:
                sides[fac] = {"rules": rules, "size": max(r["size"] for r in rules)}
        manual = {fac for fac, f in sides.items() if any(r["rule"] == "manual-confirm" for r in f["rules"])}
        md["bot_sides"] = sides
        for p in md["roster"]:
            p["bot_side"] = p.get("faction") in sides
            p["direct"] = bool(
                p["bot_side"] and (p.get("uniform") or (p.get("faction") in manual and p.get("direct")))
            )
        md["kind"] = (matching_kind(sides) or "kit") if sides else None


def wide_view(matches: list, digest: dict, sheets: dict, roles: dict, timed: set,
              manual_bot: set, removed: set) -> dict:
    """Everything the full rule set classified, taken before the focus narrows
    it: lobby kinds, rules and per-player flags for data/report.sqlite, the
    accounts the scraper keeps following, and the result-sheet signals of each.

    The account set mirrors the registry in build_network: on a classified
    side or carrying a signature, minus accounts reviewed out and accounts
    whose every classified lobby fired only weak rules."""
    kinds, rules, flags = {}, [], {}
    on_side: Counter = Counter()
    direct: Counter = Counter()
    weak_only: dict[int, bool] = {}
    for md in matches:
        mid = md["match_id"]
        kinds[mid] = md.get("kind")
        flags[mid] = [(bool(p.get("bot_side")), bool(p.get("direct"))) for p in md["roster"]]
        if not md.get("bot_sides"):
            continue
        fired = set()
        for fac, f in md["bot_sides"].items():
            for r in f["rules"]:
                rules.append((mid, fac, r["rule"], r["size"]))
                fired.add(r["rule"])
        weak = fired <= WEAK_RULES
        for p in md["roster"]:
            aid = p.get("account_id")
            if not aid:
                continue
            weak_only[aid] = weak_only.get(aid, True) and weak
            if p.get("bot_side"):
                on_side[aid] += 1
                direct[aid] += bool(p.get("direct"))
    signed = set(roles) | timed | manual_bot
    quarantined = {
        aid for aid in on_side
        if weak_only.get(aid) and aid not in signed and not (digest.get(aid) or {}).get("strong")
    }
    involved = ((set(on_side) - quarantined) | signed) - removed
    signals = []
    for aid in sorted(involved):
        games, wins = sheets.get(aid, (0, 0))
        dg = digest.get(aid) or {}
        signals.append((
            aid, roles.get(aid), games, wins, int(aid in timed), dg.get("p5", 0), dg.get("n15", 0),
            on_side.get(aid, 0), direct.get(aid, 0),
        ))
    kind_n = Counter(k for k in kinds.values() if k)
    return {
        "kinds": kinds, "rules": rules, "flags": flags, "involved": sorted(involved), "signals": signals,
        "totals": {
            "lobbies": sum(kind_n.values()), "scripted": kind_n["scripted"], "short": kind_n["short"],
            "linked": kind_n["linked"], "accounts": len(involved),
            "throwers": sum(1 for r in roles.values() if r == "thrower"), "timed": len(timed),
        },
    }


_HERO_SLUGS: dict[str, str] | None = None


def hero_slug(name: str | None) -> str | None:
    """Hero display name -> icon filename on disk. Dotabuff's filenames are
    not always the naive slug ("Nature's Prophet" is natures-prophet.jpg)."""
    global _HERO_SLUGS
    if not name:
        return None
    if _HERO_SLUGS is None:
        _HERO_SLUGS = {}
        if HEROES_DIR.is_dir():
            for f in HEROES_DIR.glob("*.jpg"):
                _HERO_SLUGS[re.sub(r"[^a-z0-9]+", "", f.stem.lower())] = f.stem
    key = re.sub(r"[^a-z0-9]+", "", name.lower())
    return _HERO_SLUGS.get(key) or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


_WEEK_CACHE: dict[str, str] = {}


def week_of(date: str | None) -> str | None:
    """ISO week key ('2025-W46') of a scraped timestamp, in UTC."""
    if not date:
        return None
    key = date[:10] if date.endswith("+00:00") else date
    wk = _WEEK_CACHE.get(key)
    if wk is None:
        try:
            wk = datetime.fromisoformat(date).astimezone(timezone.utc).strftime("%G-W%V")
        except ValueError:
            return None
        _WEEK_CACHE[key] = wk
    return wk


def archive_build(items: list) -> tuple:
    """Final build of a personal-archive row (no slot info, neutrals dropped)."""
    return tuple(sorted(i["slug"] for i in items[:6] if i["slug"] not in NEUTRAL_SLUGS))


def scan_archives(review_matches: set[int], db: sqlite3.Connection | None = None) -> dict[int, dict]:
    """One pass over every personal match archive.

    Everything later stages need from an archive is reduced here, so each
    file is parsed once: record and win counts, the short-ranked result sheet,
    the games whose build is evidence on its own, and the weekly counts.
    Rows also go into the account_games table when a database is open."""
    out: dict[int, dict] = {}
    for pdir in PLAYERS_DIR.iterdir():
        if not pdir.name.isdigit():
            continue
        ms = load_json(pdir / "parsed" / "matches.json")
        if not ms:
            continue
        aid = int(pdir.name)
        d = {
            "n": len(ms), "wins": 0, "stacked": 0, "first": None, "last": None,
            "short": {}, "strong": [], "weeks": Counter(), "weeks_stacked": Counter(),
            "ids": array("q"), "records": 0, "records_stacked": 0,
            # party-of-five matchmaking games, and those that ended in the
            # minute after 15:00 (and how many of them were won)
            "p5": 0, "n15": 0, "w15": 0,
        }
        rows = []
        for m in ms:
            mid = m.get("match_id")
            date = m.get("date")
            items = m.get("items") or []
            secs = dur_to_s(m.get("duration"))
            won = m.get("result") == "win"
            stacked = treads_in(items) >= BOT_TREADS_MIN
            if won:
                d["wins"] += 1
            if stacked:
                d["stacked"] += 1
            if date:
                if d["first"] is None or date < d["first"]:
                    d["first"] = date
                if d["last"] is None or date > d["last"]:
                    d["last"] = date
            if db is not None and mid:
                rows.append((
                    aid, mid, date, m.get("hero"), m.get("result"), m.get("lobby"), m.get("mode"),
                    secs, m.get("party_size"), m.get("kills"), m.get("deaths"), m.get("assists"),
                    " ".join(i["slug"] for i in items),
                ))
            if mid in review_matches:
                continue  # manually reviewed out: not evidence, not counted
            d["records"] += 1
            if mid:
                d["ids"].append(mid)
            wk = week_of(date)
            if wk:
                d["weeks"][wk] += 1
            if stacked:
                d["records_stacked"] += 1
                if wk:
                    d["weeks_stacked"][wk] += 1
            if mid and m.get("result") and is_short_ranked(m.get("lobby"), secs):
                d["short"][mid] = won
            if m.get("party_size") == 5 and is_matchmaking(m.get("lobby")) and (secs or 0) >= MIN_LOBBY_SECS:
                d["p5"] += 1
                if in_fifteenth_minute(secs):
                    d["n15"] += 1
                    d["w15"] += won
            # A build counts without its lobby only when an abandon cannot
            # explain it: empty inventories are excluded, and so are games in
            # Valve's own bot lobbies.
            if (
                (m.get("lobby") or "").lower() != "bot"
                and has_build_evidence(items, m.get("duration"))
                and is_strong_bot_build(items)
            ):
                d["strong"].append({
                    "match_id": mid, "date": date, "secs": secs or 0,
                    "b": archive_build(items), "lobby": m.get("lobby"), "mode": m.get("mode"),
                    "duration": m.get("duration"),
                    "names": {i["slug"]: i.get("item") or i["slug"] for i in items},
                })
        if db is not None and rows:
            db.executemany("INSERT INTO account_games VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        out[aid] = d
    return out


def load_json(p: Path):
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


# Match and account records are packed into this many files each, by
# id % count. One file per record is 440,000 files, and the Deno Deploy upload
# gave out at that count (Dec 2026); a bundle is about 100 kB gzipped.
# site/src/client/report.js (BUNDLES) has to use the same numbers.
MATCH_BUNDLES = 2048
PLAYER_BUNDLES = 2048


class RecordBundles:
    """Per-record payloads packed into a fixed number of gzipped JSON files:
    `<folder>/<id % count>.json.gz` holds {"<id>": record, ...}. Records are
    held as encoded JSON until close(), which replaces the folder's bundles."""

    def __init__(self, folder: Path, count: int):
        self.folder, self.count = folder, count
        self.parts: dict[int, list[bytes]] = defaultdict(list)

    def add(self, record_id: int, obj) -> None:
        self.add_json(record_id, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())

    def add_json(self, record_id: int, encoded: bytes) -> None:
        rid = int(record_id)
        self.parts[rid % self.count].append(b'"%d":%s' % (rid, encoded))

    def close(self) -> int:
        self.folder.mkdir(parents=True, exist_ok=True)
        for f in self.folder.glob("*.json.gz"):
            f.unlink()
        for n, parts in self.parts.items():
            # mtime=0: the same records give the same bytes, so a deploy only
            # uploads the bundles that changed
            (self.folder / f"{n}.json.gz").write_bytes(gzip.compress(b"{" + b",".join(parts) + b"}", 6, mtime=0))
        written = len(self.parts)
        self.parts = defaultdict(list)
        return written


def write_payload(path: Path, obj) -> None:
    """Write a client-side JSON payload, gzipped.

    Deno Deploy caps a deployment at 1 GiB. The dossier and per-build
    payloads are ~324 MiB of JSON but ~33 MiB gzipped; the pages inflate
    them with DecompressionStream (see Base.astro). Only the .gz file is
    written — the stale plain .json is removed so it cannot ship by
    accident.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    plain = path.with_suffix("") if path.suffix == ".gz" else path
    if plain != path and plain.exists():
        plain.unlink()
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
    path.write_bytes(gzip.compress(data, 6, mtime=0))


def load_exclusions() -> dict[int, str]:
    """Manually excluded accounts: {account_id: reason} from
    data/network/excluded.json — reviewed non-bot accounts filtered from the
    registry, scraping sweeps and evidence aggregation."""
    data = load_json(ROOT / "data" / "network" / "excluded.json") or {}
    out = {}
    for e in data.get("accounts", []):
        if isinstance(e, dict):
            out[e["account_id"]] = e.get("reason") or "manual review"
        else:
            out[int(e)] = "manual review"
    return out


def load_review() -> dict:
    """Manual removals (the file is edited by hand):
    {"players": [...ids], "matches": [...ids], "builds": [...build ids]} from
    data/network/review.json. Players are dropped from the registry/dossiers
    entirely; matches are removed from every aggregated view (bot lobbies,
    builds, histograms); build ids are excluded from the builds
    index, /build pages and all histograms — the raw files stay on disk so a
    review can be undone by editing the file."""
    data = load_json(ROOT / "data" / "network" / "review.json") or {}

    def _ids(v) -> set[int]:
        out = set()
        if isinstance(v, list):
            for x in v:
                try:
                    out.add(int(x))
                except (TypeError, ValueError):
                    continue
        elif isinstance(v, dict):
            # {id: reason} form is also accepted
            for k in v:
                try:
                    out.add(int(k))
                except (TypeError, ValueError):
                    continue
        return out

    def _strs(v) -> set[str]:
        out = set()
        if isinstance(v, list):
            for x in v:
                s = str(x).strip()
                if s:
                    out.add(s)
        elif isinstance(v, dict):
            # {id: reason} form is also accepted
            for k in v:
                s = str(k).strip()
                if s:
                    out.add(s)
        return out

    return {
        "players": _ids(data.get("players")),
        "matches": _ids(data.get("matches")),
        "builds": _strs(data.get("builds")),
    }


def read_match(md: dict, od: dict | None, db: dict | None = None) -> dict:
    """One game on disk as the classifier sees it: the parsed match record
    joined to its OpenDota document (party sizes, leaver flags, the ids and
    names of players the page shows as anonymous). `db` is the optional
    Dotabuff roster (`<id>.dotabuff.json`, from `scraper.py fill-anonymous`):
    the two sites hide different players, so it names some that are still
    anonymous after the first two."""
    roster = []
    db_by_slot = {
        (q.get("faction"), q.get("slot_index")): q
        for q in (db or {}).get("players") or [] if q.get("account_id") is not None
    }
    od_players = list((od or {}).get("players") or [])
    od_by_slot = {op.get("player_slot"): op for op in od_players}
    for row_idx, p in enumerate(md.get("players", [])):
        aid = p.get("account_id")
        name = p.get("name")
        party_id = party_size = None
        op = None  # reset per row — a leaked value would mis-assign the
        # leaver flag (and names/party ids) of every match after one with
        # OpenDota data, silently excluding whole lobbies from classification
        if od_players:
            # primary: slot index (radiant 0-4, dire 128-132); fallback: account id
            slot = (0 if p.get("faction") == "radiant" else 128) + (p.get("slot_index") or row_idx % 5)
            op = od_by_slot.get(slot)
            if op is None and aid is not None:
                op = next((x for x in od_players if x.get("account_id") == aid), None)
            if op is not None:
                party_id = op.get("party_id")
                party_size = op.get("party_size")
                # Dotabuff renders private players as "Player <id>" even in
                # rosters — prefer OpenDota's real personaname then
                if not name or re.fullmatch(r"Player \d+", name):
                    name = op.get("personaname") or name
                if aid is None and op.get("account_id") is not None:
                    aid = op["account_id"]
        if aid is None and db_by_slot:
            q = db_by_slot.get((p.get("faction"), p.get("slot_index") if p.get("slot_index") is not None else row_idx % 5))
            if q is not None:
                aid = q["account_id"]
                if not name or re.fullmatch(r"Player \d+", name):
                    name = q.get("name") or name
        roster.append({
            "account_id": aid,
            "anonymous": p.get("anonymous", aid is None),
            "name": name,
            "hero": p.get("hero"),
            "hero_slug": hero_slug(p.get("hero")),
            "level": p.get("level"),
            "faction": p.get("faction"),
            # match documents keep Dotabuff's "-" for a zero
            "kda": "/".join("0" if p.get(k) == "-" else str(p.get(k, "-")) for k in ("kills", "deaths", "assists")),
            "net_worth": p.get("net_worth"),
            "party_id": party_id,
            "party_size": party_size,
            "treads": p.get("treads"),
            # dotabuff's per-player "Abandoned" badge — used when the
            # OpenDota leaver flag is unavailable
            "abandoned": bool(p.get("abandoned")),
            # Valve's disconnect flag (OpenDota replay data): bots never
            # leave; leavers are excluded from classification
            "leaver": op.get("leaver_status") if op is not None else None,
            "items": [
                {"slug": i["slug"], "slot": i.get("slot")}
                for i in (p.get("items") or [])
            ],
        })
    # party groups: (faction, party_id) -> members
    parties = {}
    for p in roster:
        key = (p["faction"], p["party_id"])
        parties.setdefault(key, []).append(p["account_id"] or p["name"])
    return {
        "match_id": md["match_id"],
        "date": md.get("date"),
        # games fetched before the region table had it carry OpenDota's raw name
        "region": "South Africa" if md.get("region") == "Southafrica" else md.get("region"),
        "lobby": md.get("lobby"),
        "mode": md.get("mode"),
        "duration": md.get("duration"),
        "winner": md.get("winner"),
        "radiant_win": md.get("winner") == "Radiant Victory" if md.get("winner") else None,
        "roster": roster,
        "parties": [
            {"faction": fac, "party_id": pid, "members": members}
            for (fac, pid), members in parties.items()
        ],
        "has_opendota": bool(od),
    }


def load_profiles() -> dict[int, dict]:
    """Current Steam names and avatars from `scraper.py profiles`
    (data/network/profiles.json): {account_id: {"name", "avatar", "ts"}}."""
    data = load_json(ROOT / "data" / "network" / "profiles.json") or {}
    out = {}
    for k, v in (data.get("profiles") or {}).items():
        if str(k).isdigit() and isinstance(v, dict):
            out[int(k)] = v
    return out


def new_entry(aid: int) -> dict:
    return {
        "account_id": aid, "names": set(), "heroes": set(),
        "farm_games": 0, "deep_games": 0, "treads_total": 0, "bot_games": 0, "direct_games": 0,
        "first_seen": None, "last_seen": None,
        "party_ids": Counter(),
        "party_peers": Counter(),
        "match_ids": [],
        "lobby_matches": [],
    }


def account_tier(e: dict, role: str | None, manual: bool, timed: bool = False,
                 focus: str | None = None) -> str:
    """Evidence tier of one registry account (see LISTED_TIERS). Under the
    "builds" focus only the account's own matching builds count: being on such
    a team again and again without one is not evidence."""
    scripted = e["scripted_games"]
    if focus == "builds":
        if manual or scripted >= TIER_CONFIRMED_GAMES:
            return "confirmed"
        return "probable" if scripted >= 1 else "unverified"
    if manual or timed or role == "thrower" or scripted >= TIER_CONFIRMED_GAMES:
        return "confirmed"
    if scripted >= 1 or role == "boosted" or e["bot_games"] >= TIER_PROBABLE_LOBBIES:
        return "probable"
    return "unverified"


def build_network(verdicts: dict, digest: dict[int, dict]) -> dict:
    excluded_ids = load_exclusions()
    review = load_review()
    matches = []
    for f in sorted(MATCHES_DIR.glob("*.json")):
        if f.name.endswith(".opendota.json") or not f.stem.isdigit():
            continue
        if int(f.stem) in review["matches"]:
            continue  # manually reviewed out (troll game etc.)
        md = load_json(f)
        od = load_json(f.with_name(f.name.replace(".json", ".opendota.json")))
        if not md:
            continue
        matches.append(read_match(md, od, load_json(f.with_name(f"{f.stem}.dotabuff.json"))))

    manual_bot = {aid for aid, v in verdicts["players"].items() if v.get("verdict") == "bot"}
    manual_out = {aid for aid, v in verdicts["players"].items() if v.get("verdict") == "not-bot"}

    # ---- short ranked result sheets ----
    # Per account: every ranked game that ended between ten and twenty
    # minutes, from the account's own archive and from the lobbies on disk
    # (private profiles have no archive), counted once per match.
    short: dict[int, dict] = defaultdict(dict)
    for aid, dg in digest.items():
        short[aid].update(dg["short"])
    for md in matches:
        if md.get("radiant_win") is None or not is_short_ranked(md.get("lobby"), dur_to_s(md.get("duration"))):
            continue
        for p in md["roster"]:
            if p.get("account_id"):
                short[p["account_id"]].setdefault(
                    md["match_id"], (p.get("faction") == "radiant") == md["radiant_win"]
                )
    sheets = {aid: (len(g), sum(g.values())) for aid, g in short.items()}
    roles = {
        aid: role for aid, (g, w) in sheets.items()
        if (role := short_ranked_role(g, w)) and aid not in manual_out
    }
    throwers = {aid for aid, role in roles.items() if role == "thrower"}
    # the fifteen-minute signature needs the share of an account's own
    # party games, so it is read from archives only
    timed = {
        aid for aid, dg in digest.items()
        if is_timed_account(dg["p5"], dg["n15"]) and aid not in manual_out
    }

    # ---- classify bot lobbies ----
    # Two passes, no fixpoint. The first finds accounts with evidence of
    # their own: scripted builds on a classified side, the short-ranked
    # signature, or a reviewer's verdict. The second lets those accounts link
    # the lobbies they appear in. An account that is only linked never links
    # anyone else, so a human stack matched against the network once cannot
    # carry the label into its other games.
    seed = (throwers | timed | manual_bot) - manual_out
    classify_matches(matches, seed, verdicts["matches"], throwers, timed)
    direct = {
        p["account_id"] for md in matches for p in md["roster"]
        if p.get("direct") and p.get("account_id")
    }
    known = (direct | seed) - manual_out
    classify_matches(matches, known, verdicts["matches"], throwers, timed)
    for md in matches:
        md["kind"] = lobby_kind(md)

    # ---- focus ----
    # The full classification above is kept for the database and the scraper;
    # from here on the report is built from the narrowed one.
    focus = FOCUS
    wide = wide_view(
        matches, digest, sheets, roles, timed, manual_bot,
        set(excluded_ids) | set(review["players"]) | manual_out,
    )
    if focus == "builds":
        focus_on_builds(matches)
        # the result-sheet signatures are set aside with the lobbies they flagged
        roles, timed = {}, set()

    # ---- recurring party stacks ----
    # exact same players queued together (independent of side/party slot)
    stack_groups: dict = {}
    for md in matches:
        for party in md["parties"]:
            ids = tuple(sorted(set(str(m) for m in party["members"] if m is not None)))
            if len(ids) < 2:
                continue
            g = stack_groups.setdefault(ids, {
                "members": list(ids), "matches": 0, "first": None, "last": None,
                # verified = grouped by replay-parsed party ids; unverified
                # groups (party_id null, e.g. unparsed eras) are inferred
                # from same-team membership
                "verified": False,
            })
            g["matches"] += 1
            if party["party_id"] is not None:
                g["verified"] = True
            d = md.get("date") or ""
            if d and (g["first"] is None or d < g["first"]):
                g["first"] = d
            if d and (g["last"] is None or d > g["last"]):
                g["last"] = d
    stacks = sorted(stack_groups.values(), key=lambda g: -g["matches"])

    # ---- registry ----
    players = {}
    for md in matches:
        for p in md["roster"]:
            aid = p["account_id"]
            if not aid:
                continue
            e = players.setdefault(aid, new_entry(aid))
            e["deep_games"] += 1
            e["treads_total"] += p.get("treads") or 0
            if (p.get("treads") or 0) >= 2:
                e["farm_games"] += 1
            if p.get("bot_side"):
                e["bot_games"] += 1
                if p.get("direct"):
                    e["direct_games"] += 1
                dur_s = dur_to_s(md.get("duration")) or 0
                if dur_s >= BOT_MIN_SECS_FOR_HOURS:
                    e["bot_secs"] = e.get("bot_secs", 0) + dur_s
            e["match_ids"].append(md["match_id"])
            winner = (md.get("winner") or "").split(" ")[0].lower()
            e["lobby_matches"].append({
                "match_id": md["match_id"],
                "date": md.get("date"),
                "region": md.get("region"),
                "hero": p.get("hero"),
                "hero_slug": p.get("hero_slug"),
                "result": "win" if p.get("faction") == winner else "loss",
                "lobby": md.get("lobby"),
                "mode": md.get("mode"),
                "party_size": p.get("party_size"),
                "duration": md.get("duration"),
                "kda": p.get("kda"),
                "treads": p.get("treads") or 0,
                "bot_side": bool(p.get("bot_side")),
                "items": [
                    {"slug": i["slug"]}
                    for i in (p.get("items") or [])
                ],
            })
            d = md.get("date") or ""
            if d and (e["first_seen"] is None or d < e["first_seen"]):
                e["first_seen"] = d
            if d and (e["last_seen"] is None or d > e["last_seen"]):
                e["last_seen"] = d
            if p.get("name"):
                e["names"].add(p["name"])
            if p.get("hero"):
                e["heroes"].add(p["hero"])
            e["party_ids"][(p["faction"], p["party_id"])] += 1
        # party peers
        for p in md["roster"]:
            aid = p["account_id"]
            if not aid:
                continue
            key = (p["faction"], p["party_id"])
            for other in md["roster"]:
                oid = other["account_id"]
                if oid and oid != aid and (other["faction"], other["party_id"]) == key:
                    players[aid]["party_peers"][oid] += 1
    # accounts whose archive alone carries a signature
    for aid in set(roles) | timed:
        if aid not in players:
            e = players[aid] = new_entry(aid)
            name = (load_json(PLAYERS_DIR / str(aid) / "parsed" / "overview.json") or {}).get("name")
            if name:
                e["names"].add(name)

    registry = []
    pruned = []
    fillers_n = 0
    profiles = load_profiles()
    for e in players.values():
        aid = e["account_id"]
        e["names"] = sorted(e["names"])
        # the name the account carries on Steam today goes first: every list
        # shows names[0], and the others stay as names it played under
        current = ((profiles.get(aid) or {}).get("name") or "").strip()
        if current:
            e["current_name"] = current
            e["names"] = [current] + [n for n in e["names"] if n != current]
        e["heroes"] = sorted(e["heroes"])
        e["avg_treads"] = round(e["treads_total"] / e["deep_games"], 2) if e["deep_games"] else 0
        e["party_consistent"] = len(e["party_ids"]) <= 2  # same party id across games
        e["top_peers"] = [{"account_id": k, "games": v} for k, v in e["party_peers"].most_common(6)]
        e["party_ids"] = [f"{f or '?'}:{pid}" for f, pid in e["party_ids"].keys()]
        e.pop("party_peers", None)

        # own archived match history (scraped profile), independent of classified lobbies
        dg = digest.get(aid)
        if dg:
            e.update({
                "own_matches": dg["n"],
                "own_stacked": dg["stacked"],
                "own_stacked_pct": round(100 * dg["stacked"] / dg["n"]) if dg["n"] else 0,
                "own_wins": dg["wins"],
                "own_first": dg["first"][:10] if dg["first"] else None,
                "own_last": dg["last"][:10] if dg["last"] else None,
                "scraped": True,
            })
        else:
            e["scraped"] = False

        def prune(reason: str) -> None:
            pruned.append({
                "account_id": aid, "names": e["names"],
                "own_matches": e.get("own_matches") or 0, "reason": reason,
            })

        # manual exclusions: accounts reviewed by hand and judged not to be
        # network activity (see data/network/excluded.json) — always removed,
        # regardless of bot-side participation
        if aid in excluded_ids:
            prune(f"manual-exclude: {excluded_ids[aid]}")
            continue
        # manual removals (data/network/review.json)
        if aid in review["players"]:
            prune("manual-review (review.json)")
            continue
        # hand-made verdicts: a player marked not-bot is dropped even if a
        # lobby rule swept them in
        if aid in manual_out:
            prune("manual-review (verdict)")
            continue
        # Accounts never seen on a classified side and without a signature of
        # their own are ordinary players who shared a lobby with the network.
        if e["bot_games"] == 0 and aid not in manual_bot and aid not in roles and aid not in timed:
            fillers_n += 1
            prune("no-bot-evidence")
            continue
        registry.append(e)

    # ---- item-build histograms over bot-side games ----
    # Sources, deduped per (match_id, account):
    #   a) bot-side roster appearances in classified matches (incl. anonymous)
    #   b) archived matches of registry accounts whose build is evidence alone
    seen: set = set()
    agg_builds: Counter = Counter()
    per_player: dict[int, Counter] = {}
    slug_names: dict[str, str] = {}
    archived_games: dict[int, list] = {}
    # per build: matches (deduped, with per-match player counts) + accounts
    build_index: dict[tuple, dict] = {}

    def note_build(b: tuple, md: dict, aid: int | None, scraped: bool = False):
        bi = build_index.setdefault(b, {"matches": {}, "accounts": Counter()})
        mm = bi["matches"].setdefault(md["match_id"], {
            "match_id": md["match_id"], "date": md.get("date"), "region": md.get("region"),
            "lobby": md.get("lobby"), "mode": md.get("mode"), "duration": md.get("duration"),
            "winner": md.get("winner"), "radiant_win": md.get("radiant_win"), "players": 0,
            "scraped": scraped,
        })
        if scraped:
            mm["scraped"] = True
        mm["players"] += 1
        if aid:
            bi["accounts"][aid] += 1

    for md in matches:
        if not md["bot_sides"]:
            continue
        # Lobby-context gate. A build is evidence only when the game around it
        # looks like a bot game: count players who are individually suspicious
        # (treads stack / primitive kit / stacked copies / empty with evidence)
        # or who share their exact build with a teammate. Below the threshold
        # the lobby is not convincingly a bot game, so nothing from it counts —
        # regardless of how many copies of one item a single player bought.
        side_ctr: Counter = Counter()
        for p in md["roster"]:
            if p.get("leaver") or p.get("abandoned") or p.get("net_worth_collapsed"):
                continue
            side_ctr[(p.get("faction"), active_slugs(p))] += 1
        evidence: list = []
        for i, p in enumerate(md["roster"]):
            if p.get("leaver") or p.get("abandoned") or p.get("net_worth_collapsed"):
                continue
            b = active_slugs(p)
            if focus == "builds":
                # the builds that match across the team, nothing else
                if p.get("direct"):
                    evidence.append((i, p, b))
                continue
            suspicious = has_build_evidence(p.get("items") or [], md.get("duration")) and is_bot_build(p.get("items") or [])
            if suspicious or side_ctr[(p.get("faction"), b)] >= 2:
                evidence.append((i, p, b))
        if focus != "builds" and len(evidence) < LOBBY_EVIDENCE_MIN:
            continue
        for i, p, b in evidence:
            aid = p.get("account_id")
            key = (md["match_id"], aid if aid else f"anon:{i}")
            if key in seen:
                continue
            seen.add(key)
            agg_builds[b] += 1
            note_build(b, md, aid, scraped=True)  # on disk: has a local match page
            if aid:
                per_player.setdefault(aid, Counter())[b] += 1
    # (under the "builds" focus archived games are left out: there is no lobby
    # on disk to compare the build with)
    for e in ([] if focus == "builds" else registry):
        aid = e["account_id"]
        lobby_mids = {m["match_id"] for m in e["lobby_matches"] if m["bot_side"]}
        for g in (digest.get(aid) or {}).get("strong") or []:
            key = (g["match_id"], aid)
            if key in seen:
                continue
            seen.add(key)
            slug_names.update(g["names"])
            b = g["b"]
            agg_builds[b] += 1
            # playtime: the lobby pass already counted games on disk
            if g["secs"] >= BOT_MIN_SECS_FOR_HOURS and g["match_id"] not in lobby_mids:
                e["bot_secs"] = e.get("bot_secs", 0) + g["secs"]
            archived_games.setdefault(aid, []).append({
                "match_id": g["match_id"], "date": g["date"], "secs": g["secs"],
            })
            note_build(b, {"match_id": g["match_id"], "date": g["date"], "region": None,
                           "lobby": g["lobby"], "mode": g["mode"], "duration": g["duration"],
                           "winner": None, "radiant_win": None}, aid,
                       scraped=False)  # archive-only: no local match page
            per_player.setdefault(aid, Counter())[b] += 1

    def build_id(b: tuple) -> str:
        return hashlib.md5(",".join(b).encode()).hexdigest()[:12]

    def hist_rows(c: Counter, top: int | None) -> dict:
        ranked = c.most_common()
        ranked = ranked if top is None else ranked[:top]
        # manually excluded builds (debug UI) disappear from every histogram
        ranked = [r for r in ranked if build_id(r[0]) not in review["builds"]]
        rows = [{
            "items": list(k), "names": [slug_names.get(s, s) for s in k], "count": v,
            "id": build_id(k),
            "single_match": next(iter(build_index[k]["matches"])) if v == 1 and k in build_index else None,
            # single-appearance builds link to the match directly; archive-only
            # appearances have no local page and fall back to opendota
            "single_scraped": (
                next(iter(build_index[k]["matches"].values()))["scraped"]
                if v == 1 and k in build_index and build_index[k]["matches"] else False
            ),
        } for k, v in ranked]
        return {
            "rows": rows,
            "others": sum(c.values()) - sum(r["count"] for r in rows),
            "unique": len(c),
            "total": sum(c.values()),
        }

    # rules fired per lobby, for the quarantine check below
    lobby_rules = {
        md["match_id"]: {r["rule"] for f in md["bot_sides"].values() for r in f["rules"]}
        for md in matches if md.get("bot_sides")
    }

    quarantined = []
    kept = []
    for e in registry:
        aid = e["account_id"]
        c = per_player.get(aid) or Counter()
        # bot_games counts every lobby the account was classified into.
        # Evidence-gated builds are tracked separately: the newer situational
        # builds rarely trip the item heuristics.
        e["evidence_games"] = sum(c.values())
        e["bot_hours"] = round(e.get("bot_secs", 0) / 3600, 1)
        e["build_histogram"] = hist_rows(c, 15)
        sigs = Counter()
        scripted = 0
        for b, n in c.items():
            sig = signature_of([{"slug": s} for s in b])
            sigs[sig] += n
            # scripted = a build no human assembles: stacked boots, copies of
            # one item, or a kit built around drums/blink/wind lace. A plain
            # early-game inventory is what any short game leaves behind.
            if sig in ("treads", "stacked") or (sig == "primitive" and is_strong_bot_build(list(b))):
                scripted += n
        # under the focus every counted build is one that matched its team
        e["scripted_games"] = e["evidence_games"] if focus == "builds" else scripted
        e["bot_signatures"] = {
            "treads": sigs.get("treads", 0),
            "stacked": sigs.get("stacked", 0),
            "empty": sigs.get("empty", 0),
            "primitive": sigs.get("primitive", 0),
            "other": sigs.get("clean", 0),
        }
        # quarantine: every bot-side lobby the account appeared in fired only
        # weak rules (cohort), and nothing else corroborates it
        rule_sets = [lobby_rules[mid] for mid in e["match_ids"] if mid in lobby_rules]
        if (
            rule_sets
            and all(s <= WEAK_RULES for s in rule_sets)
            and aid not in archived_games
            and aid not in manual_bot
            and aid not in roles
            and aid not in timed
        ):
            quarantined.append({
                "account_id": aid, "names": e["names"],
                "own_matches": e.get("own_matches") or 0,
                "rules": sorted({next(iter(s)) for s in rule_sets}),
                "lobby_matches": [
                    m for m in (e.get("lobby_matches") or []) if m.get("bot_side")
                ][:8],
                "reason": "single-weak-evidence",
            })
            continue
        # ---- evidence tier: what this account is listed for ----
        role = roles.get(aid)
        games, wins = (0, 0) if focus == "builds" else sheets.get(aid, (0, 0))
        sig = e["bot_signatures"]
        dg = {} if focus == "builds" else digest.get(aid) or {}
        e["tier"] = account_tier(e, role, aid in manual_bot, aid in timed, focus)
        e["listed"] = e["tier"] in LISTED_TIERS
        e["evidence"] = {
            "scripted_games": e["scripted_games"],
            "signatures": {k: v for k, v in sig.items() if v},
            "flagged_games": e["bot_games"],
            "direct_games": e["direct_games"],
            "short_ranked": {"games": games, "wins": wins} if games else None,
            "role": role,
            # party-of-five games that ended in the minute after 15:00
            "fifteen": {"games": dg["n15"], "of": dg["p5"], "wins": dg["w15"]} if dg.get("n15") else None,
            "timed": aid in timed,
            "manual": aid in manual_bot,
        }
        kept.append(e)
    registry = kept
    pruned.extend(quarantined)
    registry.sort(key=lambda e: (
        -e["scripted_games"] if focus == "builds" else 0,
        -e["bot_games"], -(e.get("own_stacked") or 0), -e["deep_games"],
    ))
    listed_ids = {e["account_id"] for e in registry if e["listed"]}

    # builds.json: one slim index entry per unique build (id/items/count) for
    # getStaticPaths + overview counts. The full match + account lists go to
    # report-data/builds/<id>.json, fetched client-side by the paginated
    # /build/{id} pages. Accounts that are not listed are counted, not named.
    builds_out = []
    name_of = {e["account_id"]: (e.get("names") or [None])[0] for e in registry}
    # clear stale payloads: ids that no longer qualify must not keep serving
    # pages from an older build
    for stale in ("builds",):
        if (PUB / stale).is_dir():
            for f in (PUB / stale).glob("*.json*"):
                f.unlink()
        (PUB / stale).mkdir(parents=True, exist_ok=True)
    # campaign pages are gone, and matches and accounts are bundled now (the
    # bundles replace themselves, see RecordBundles): drop what an older build
    # left behind
    for gone in ("campaigns", "players", "matches"):
        shutil.rmtree(PUB / gone, ignore_errors=True)
    for k, v in agg_builds.most_common():
        bid = build_id(k)
        if bid in review["builds"]:
            continue  # manually excluded build (debug UI): no /build page,
            # no per-build json, not in the builds index
        bi = build_index.get(k) or {"matches": {}, "accounts": Counter()}
        all_ms = sorted(bi["matches"].values(), key=lambda m: m.get("date") or "", reverse=True)
        accounts = [
            {"account_id": aid, "name": name_of.get(aid), "games": g}
            for aid, g in sorted(bi["accounts"].items(), key=lambda x: -x[1])
            if aid in listed_ids
        ]
        write_payload(PUB / "builds" / f"{bid}.json.gz", {
            "matches": all_ms, "accounts": accounts,
            "unlisted_accounts": len(bi["accounts"]) - len(accounts),
        })
        builds_out.append({
            "id": bid,
            "items": list(k),
            "names": [slug_names.get(s, s) for s in k],
            "count": v,
            "unique_matches": len(all_ms),
            "accounts": len(bi["accounts"]),
        })

    # ---- aggregate across the archived histories of registry accounts ----
    # "archived_matches" counts DISTINCT games; the same lobby archived by 10
    # accounts is one game (total_records keeps the raw per-account entries)
    archived_ids_seen: set = set()
    total_records = 0
    total_stacked = 0
    for e in registry:
        dg = digest.get(e["account_id"])
        if not dg:
            continue
        total_records += dg["records"]
        total_stacked += dg["records_stacked"]
        archived_ids_seen.update(dg["ids"])
    total_archived = len(archived_ids_seen)

    # ---- activity timeline (weekly, from classified lobbies, by kind) ----
    # Filled from the first week through the current week so silent periods
    # (and the present day) stay visible on the axis.
    weeks_bot: dict[str, Counter] = {}
    for md in matches:
        if not md["bot_sides"] or not md.get("date"):
            continue
        wk = week_of(md["date"])
        acc = weeks_bot.setdefault(wk, Counter())
        acc["lobbies"] += 1
        acc[md["kind"]] += 1
        acc["games"] += sum(1 for p in md["roster"] if p.get("bot_side"))

    timeline = []
    if weeks_bot:
        first_wk = datetime.strptime(min(weeks_bot) + "-1", "%G-W%V-%u").replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        wk = first_wk
        while wk <= now:
            key = wk.strftime("%G-W%V")
            acc = weeks_bot.get(key) or Counter()
            timeline.append({
                "week": key, "start": wk.strftime("%Y-%m-%d"), "lobbies": acc["lobbies"],
                "scripted": acc["scripted"], "short": acc["short"], "linked": acc["linked"],
                "boots": acc["boots"], "kit": acc["kit"],
                "games": acc["games"], "event": in_event_window(key),
            })
            wk += timedelta(days=7)

    mode_lobbies: dict[str, set] = {}
    mode_games: Counter = Counter()
    for md in matches:
        if not md.get("bot_sides"):
            continue
        lobby = md.get("lobby") or "Unknown"
        mode = md.get("mode") or "Unknown"
        mode_lobbies.setdefault(mode, set()).add(lobby)
        mode_games[(lobby, mode)] += 1
    merged_modes = [
        {"label": f"{lobby} {mode}" if len(mode_lobbies[mode]) > 1 else mode, "games": games}
        for (lobby, mode), games in mode_games.most_common()
    ]

    aggregate = {
        "build_histogram": hist_rows(agg_builds, None),
        "archived_matches": total_archived,
        "archived_records": total_records,
        "stacked_matches": total_stacked,
        "scraped_accounts": sum(1 for e in registry if e.get("scraped")),
        "timeline": timeline,
        # mode/region spread across classified lobbies. Mode and lobby are
        # separate axes in Dota (All Pick is a mode, Ranked is a queue), so
        # modes played in several queues get "Ranked All Pick"-style labels.
        "modes": merged_modes,
        "regions": [
            {"label": k, "games": v}
            for k, v in Counter(
                (md.get("region") or "Unknown") for md in matches if md.get("bot_sides")
            ).most_common()
        ],
    }

    registry_ids = {e["account_id"] for e in registry}
    anonymous_bot_slots = sum(
        1 for md in matches for p in md["roster"]
        if p.get("bot_side") and not p.get("account_id")
    )
    for md in matches:
        for p in md["roster"]:
            aid = p["account_id"]
            p["involved"] = aid in registry_ids
            p["listed"] = aid in listed_ids
            p["archived"] = aid in digest

    tiers = Counter(e["tier"] for e in registry)
    kinds = Counter(md["kind"] for md in matches if md["bot_sides"])
    return {
        "matches": matches,
        "players": registry,
        "pruned": pruned,
        "stacks": stacks,
        "aggregate": aggregate,
        "builds": builds_out,
        "sheets": sheets,
        "roles": roles,
        "focus": focus,
        "wide": wide,
        "totals": {
            "deep_matches": len(matches),
            "bot_lobbies": sum(kinds.values()),
            "lobbies_scripted": kinds["scripted"],
            "lobbies_short": kinds["short"],
            "lobbies_linked": kinds["linked"],
            "lobbies_boots": kinds["boots"],
            "lobbies_kit": kinds["kit"],
            "registry_players": len(registry),
            "listed_players": len(listed_ids),
            "confirmed_players": tiers["confirmed"],
            "probable_players": tiers["probable"],
            "unverified_players": tiers["unverified"],
            "throwers": sum(1 for e in registry if e["evidence"]["role"] == "thrower"),
            "timed": sum(1 for e in registry if e["evidence"]["timed"]),
            "boosted": sum(1 for e in registry if e["evidence"]["role"] == "boosted"),
            "filler_players": fillers_n,
            "tread_stackers": sum(1 for e in registry if e["farm_games"] >= 2),
            "anonymous_bot_slots": anonymous_bot_slots,
            "with_opendota": sum(1 for m in matches if m["has_opendota"]),
            "pruned": len(pruned),
            "quarantined": len(quarantined),
        },
        "quarantined": quarantined,
    }


def merge_stat_rows(rows: list) -> list:
    """Dotabuff's lifetime tables can repeat a label (both China clusters are
    "China"); merge them, weighting the win rate by matches. Rows without a
    match count (limited profiles) are dropped."""
    out: dict[str, dict] = {}
    for r in rows:
        n = r.get("matches")
        if not isinstance(n, (int, float)):
            continue
        a = out.setdefault(r["label"], {"label": r["label"], "matches": 0, "_w": 0.0, "_n": 0})
        a["matches"] += n
        if r.get("win_rate") is not None:
            a["_w"] += r["win_rate"] * n
            a["_n"] += n
    return [
        {"label": a["label"], "matches": a["matches"],
         "win_rate": round(a["_w"] / a["_n"], 2) if a["_n"] else None}
        for a in sorted(out.values(), key=lambda a: -a["matches"])
    ]


def tread_playtime(matches: list) -> dict:
    """100-hour ranked-requirement analysis over one archive. Tread games are
    split into blocks at gaps > 7 days; the largest block is the campaign.
    Isolated tread games outside it are outliers and excluded from it."""
    tread_games = sorted(
        (m for m in matches if treads_in(m.get("items") or []) >= 2 and m.get("date")),
        key=lambda m: m["date"],
    )
    blocks: list[list[dict]] = []
    for m in tread_games:
        d = datetime.fromisoformat(m["date"])
        if blocks and (d - datetime.fromisoformat(blocks[-1][-1]["date"])).days <= 7:
            blocks[-1].append(m)
        else:
            blocks.append([m])
    main_block = max(blocks, key=len) if blocks else []
    outlier_games = [m for b in blocks if b is not main_block for m in b]
    outlier_dates = sorted(m["date"] for m in outlier_games)
    cum = 0
    crossing = None
    for m in main_block:
        d = dur_to_s(m.get("duration"))
        if not d:
            continue
        cum += d
        if crossing is None and cum >= 100 * 3600:
            crossing = m["date"]
    main_end = main_block[-1]["date"] if main_block else None
    end_delay = None
    if crossing and main_end:
        end_delay = max(0, (datetime.fromisoformat(main_end) - datetime.fromisoformat(crossing)).days)
    return {
        "tread_hours": round(sum(d for m in tread_games if (d := dur_to_s(m.get("duration")))) / 3600, 1),
        "main_block_hours": round(cum / 3600, 1),
        "total_tread_games": len(tread_games),
        "campaign": {"start": main_block[0]["date"] if main_block else None, "end": main_end, "games": len(main_block)},
        "crossed_100h_at": crossing,
        "days_from_100h_to_campaign_end": end_delay,
        "outlier_games": len(outlier_games),
        "outlier_span": [outlier_dates[0], outlier_dates[-1]] if outlier_dates else None,
    }


def build_dossier(e: dict, network_matches: dict[int, dict], review_matches: set[int],
                  focus: str | None = None) -> tuple[dict, list]:
    """One listed account: (summary, match rows). The summary goes to the
    player page payload, the register cards and data/build/players.json; the
    rows only to the page payload."""
    aid = e["account_id"]
    pdir = PLAYERS_DIR / str(aid) / "parsed"
    ov = load_json(pdir / "overview.json") or {}
    ms = load_json(pdir / "matches.json") or []
    # manually reviewed-out games (live page) disappear from the dossier
    matches = sorted(
        (m for m in ms if m.get("match_id") not in review_matches),
        key=lambda m: m.get("date") or "",
    )
    lobby = {m["match_id"]: m for m in e["lobby_matches"]}
    rows = []
    heroes: Counter = Counter()
    durations = []
    for m in matches:
        mid = m.get("match_id")
        items = m.get("items") or []
        secs = dur_to_s(m.get("duration"))
        lm = lobby.get(mid)
        if secs:
            durations.append(secs)
        heroes[m.get("hero")] += 1
        row = {
            "match_id": mid, "date": m.get("date"), "hero": m.get("hero"),
            "hero_slug": m.get("hero_slug") or hero_slug(m.get("hero")),
            "result": m.get("result"), "lobby": m.get("lobby"), "mode": m.get("mode"),
            "party_size": m.get("party_size"), "duration": m.get("duration"),
            "kda": f'{m.get("kills", "?")}/{m.get("deaths", "?")}/{m.get("assists", "?")}',
            "items": [i["slug"] for i in items[:6]],
            # games on disk have a match page; the rest link out
            "page": mid in network_matches,
            # a classified lobby, or a build that is evidence without one
            # (under the "builds" focus only the lobby counts: an archived
            # game has no team to compare the build with)
            "bot": bool(lm and lm["bot_side"]) or (
                focus != "builds"
                and (m.get("lobby") or "").lower() != "bot"
                and has_build_evidence(items, m.get("duration"))
                and is_strong_bot_build(items)
            ),
            "short": is_short_ranked(m.get("lobby"), secs),
            "m15": is_matchmaking(m.get("lobby")) and in_fifteenth_minute(secs),
        }
        if lm and lm.get("party_size") and network_matches[mid].get("has_opendota"):
            row["party_size"] = lm["party_size"]
            row["party_verified"] = True
        rows.append(row)
    # classified lobby games missing from the archive: private profiles, or
    # games older than the pages Dotabuff still serves
    archived_ids = {m.get("match_id") for m in matches}
    for lm in e["lobby_matches"]:
        if not lm["bot_side"] or lm["match_id"] in archived_ids:
            continue
        heroes.setdefault(lm.get("hero"), 0)
        rows.append({
            "match_id": lm["match_id"], "date": lm.get("date"), "hero": lm.get("hero"),
            "hero_slug": lm.get("hero_slug"), "result": lm.get("result"), "lobby": lm.get("lobby"),
            "mode": lm.get("mode"), "party_size": lm.get("party_size"),
            "party_verified": bool(lm.get("party_size")), "duration": lm.get("duration"),
            "kda": lm.get("kda"), "items": [i["slug"] for i in lm.get("items") or []][:6],
            "region": lm.get("region"), "page": True, "bot": True,
            "short": is_short_ranked(lm.get("lobby"), dur_to_s(lm.get("duration"))),
            "m15": is_matchmaking(lm.get("lobby")) and in_fifteenth_minute(dur_to_s(lm.get("duration"))),
        })
    rows.sort(key=lambda m: m.get("date") or "")
    dates = [m["date"] for m in rows if m.get("date")]

    # Dotabuff shows private profiles as "Player <id>" — prefer the name the
    # account carried in match rosters
    name = (ov.get("name") or "").strip()
    roster_names = [n for n in e.get("names") or [] if n.strip()]
    if roster_names and (not name or re.fullmatch(r"Player \d+", name)):
        name = roster_names[0].strip()
    # a refreshed Steam profile beats both; what it used to be called stays
    # visible as an alias
    aliases = [a.get("alias") for a in ov.get("aliases") or []]
    if e.get("current_name"):
        older = [n for n in [name, *(x.strip() for x in roster_names)] if n and n != e["current_name"]]
        name = e["current_name"]
        aliases = list(dict.fromkeys([*older, *(a for a in aliases if a and a != name)]))[:12]
    stats = ov.get("stats") or []
    summary = {
        "account_id": aid,
        "name": name or str(aid),
        "tier": e["tier"],
        "evidence": e["evidence"],
        "private": not matches,
        # the day the account was last asked for its history and had none.
        # None with "private" set: its history has not been fetched yet, so
        # nothing is known about whether it is hidden
        "private_checked": (((load_json(pdir / "archive.json") or {}).get("ts") or "")[:10] or None)
        if not matches else None,
        "overview": {
            "rank": ov.get("rank"),
            "wins": ov.get("wins"), "losses": ov.get("losses"), "win_rate": ov.get("win_rate"),
            "aliases": aliases,
            "regions": merge_stat_rows([x for x in stats if x.get("category") == "region"]),
            "modes": merge_stat_rows([x for x in stats if x.get("category") == "mode"]),
        },
        "playtime": tread_playtime(matches),
        "stats": {
            "bot_games": e["bot_games"],
            "bot_hours": e["bot_hours"],
            "matches": len(rows),
            "archived_matches": len(matches),
            "deep_games": e["deep_games"],
            "heroes": len(heroes),
            "first_match": dates[0] if dates else None,
            "last_match": dates[-1] if dates else None,
            "turbo_matches": sum(1 for m in matches if m.get("mode") == "Turbo"),
            "median_duration_min": round(statistics.median(durations) / 60, 1) if durations else None,
            "build_histogram": e.get("build_histogram") or {"rows": [], "others": 0, "unique": 0, "total": 0},
        },
    }
    return summary, rows


def match_payload(md: dict, listed_ids: set[int], names: dict[int, str] | None = None) -> dict:
    """Public record of one lobby. Accounts that are not listed are never
    named on a classified side; the reasons the lobby was classified are
    included so the page can state them. `names` holds the display name of
    each listed account, so a renamed account reads the same on every page."""
    names = names or {}
    sizes = Counter(
        (p["faction"], p["party_id"]) for p in md["roster"] if p.get("party_id") is not None
    )
    parsed = sum(1 for party in md["parties"] if party["party_id"] is not None)
    if not md["parties"]:
        source = "none"
    elif parsed == 0:
        source = "inferred"
    else:
        source = "opendota" if parsed == len(md["parties"]) else "partial"
    roster = []
    for p in md["roster"]:
        aid = p.get("account_id")
        q = {
            "faction": p.get("faction"), "hero": p.get("hero"), "hero_slug": p.get("hero_slug"),
            "level": p.get("level"), "kda": p.get("kda"), "net_worth": p.get("net_worth"),
            "bot_side": bool(p.get("bot_side")), "direct": bool(p.get("direct")),
            "left": bool(p.get("leaver") or p.get("abandoned")),
            "party": sizes.get((p["faction"], p["party_id"])) if p.get("party_id") is not None else None,
            "items": [i["slug"] for i in p.get("items") or [] if i.get("slot") == "active"][:6],
        }
        if aid and aid in listed_ids:
            q["id"] = aid
            q["name"] = names.get(aid) or p.get("name")
        elif p.get("bot_side"):
            q["unlisted"] = True  # on a classified side without evidence of its own
        else:
            q["name"] = p.get("name")
            q["anon"] = not aid
        roster.append(q)
    return {
        "match_id": md["match_id"], "date": md.get("date"), "region": md.get("region"),
        "lobby": md.get("lobby"), "mode": md.get("mode"), "duration": md.get("duration"),
        "winner": md.get("winner"), "radiant_win": md.get("radiant_win"),
        "kind": md.get("kind"), "party_source": source,
        "parties": [{"faction": party["faction"], "size": len(party["members"])} for party in md["parties"]],
        "sides": {
            fac: [{"rule": r["rule"], "size": r["size"]} for r in f["rules"]]
            for fac, f in (md.get("bot_sides") or {}).items()
        },
        "roster": roster,
    }


def pick_boots_lobby(matches: list) -> tuple[dict | None, dict, dict]:
    """The games where all ten players finished with nothing but boots
    (detection.is_boots_only): how many there are, how they break down, and
    one ordinary-looking example to show. Returns (example, totals, detail)."""
    counts = {"all_ten_boots_only": 0, "all_ten_six_treads": 0, "all_ten_stacked_treads": 0}
    detail = {"games": 0, "six_treads": 0, "six_treads_match": None, "with_arcane": 0,
              "pairs": 0, "first_day": None, "last_day": None}
    best = best_key = None
    six_date = ""
    for md in matches:
        if len(md["roster"]) != 10:
            continue
        builds = [active_slugs(p) for p in md["roster"]]
        if md.get("kind") in BUILD_KINDS and all(b.count("power-treads") >= BOT_TREADS_MIN for b in builds):
            counts["all_ten_stacked_treads"] += 1
        if not all(is_boots_only(b) for b in builds):
            continue
        date = md.get("date") or ""
        counts["all_ten_boots_only"] += 1
        detail["pairs"] += sum(1 for b in builds for i in b if i in BOOTS_FINISHED)
        if date:
            detail["first_day"] = min(detail["first_day"] or date[:10], date[:10])
            detail["last_day"] = max(detail["last_day"] or date[:10], date[:10])
        if all(b.count("power-treads") == 6 for b in builds):
            counts["all_ten_six_treads"] += 1
            if date >= six_date:
                six_date, detail["six_treads_match"] = date, md["match_id"]
        arcane = any("arcane-boots" in b for b in builds)
        detail["with_arcane"] += arcane
        if md.get("kind") not in BUILD_KINDS:
            continue
        # the example: a common mix that shows each variation once (one player
        # on Arcane Boots, two with a half-built pair, the rest on six Power
        # Treads; the median game has 57 Power Treads in 60 slots), with the
        # fullest inventories, newest first
        with_parts = sum(1 for b in builds if any(i in BOOTS_PARTS for i in b))
        with_arcane = sum(1 for b in builds if "arcane-boots" in b)
        key = (min(with_parts, 2) + (with_arcane == 1), sum(len(b) for b in builds), date)
        if best_key is None or key > best_key:
            best, best_key = md, key
    detail["games"] = counts["all_ten_boots_only"]
    detail["six_treads"] = counts["all_ten_six_treads"]
    if best is None:
        return None, counts, detail
    return {
        "match_id": best["match_id"], "date": best.get("date"), "duration": best.get("duration"),
        "lobby": best.get("lobby"), "mode": best.get("mode"), "region": best.get("region"),
        "radiant_win": best.get("radiant_win"),
        "roster": [
            {"faction": p.get("faction"), "hero": p.get("hero"), "hero_slug": p.get("hero_slug"),
             "kda": p.get("kda"),
             "items": [i["slug"] for i in p.get("items") or []
                       if i.get("slot") == "active" and i["slug"] not in NEUTRAL_SLUGS][:6]}
            for p in best["roster"]
        ],
    }, counts, detail


def control_stats() -> dict | None:
    """Score the control sample (data/control/, from `scraper.py control`):
    random public matches and a random draw of the accounts in them, run
    through the same rules with nothing known in advance. Returns None when
    there is no sample."""
    cdir = ROOT / "data" / "control"
    files = [f for f in sorted(cdir.glob("*.json")) if not f.name.endswith(".opendota.json")] if cdir.is_dir() else []
    if not files:
        return None
    matches = []
    for f in files:
        md = load_json(f)
        od = load_json(f.with_name(f.name.replace(".json", ".opendota.json")))
        if md and md.get("players"):
            matches.append(read_match(md, od))
    classify_matches(matches, set(), {}, set(), set())
    flagged = [m for m in matches if m["bot_sides"]]
    rules = Counter(r["rule"] for m in flagged for f in m["bot_sides"].values() for r in f["rules"])
    secs = {m["match_id"]: dur_to_s(m.get("duration")) for m in matches}
    stacks = [m for m in matches if all(full_stack_side(m, fac) for fac in ("radiant", "dire"))]
    ranked = [m for m in matches if (m.get("lobby") or "") == "Ranked"]
    dates = sorted(m["date"] for m in matches if m.get("date"))

    # accounts: how many ordinary players would carry a signature
    accounts = {"sampled": 0, "with_history": 0, "throwers": 0, "boosted": 0, "timed": 0, "strong_builds_3plus": 0}
    for f in sorted((cdir / "players").glob("*.json")) if (cdir / "players").is_dir() else []:
        rows = load_json(f)
        if rows is None:
            continue
        accounts["sampled"] += 1
        if not rows:
            continue
        accounts["with_history"] += 1
        short = [r for r in rows if r.get("result") and is_short_ranked(r.get("lobby"), dur_to_s(r.get("duration")))]
        role = short_ranked_role(len(short), sum(1 for r in short if r["result"] == "win"))
        if role == "thrower":
            accounts["throwers"] += 1
        elif role == "boosted":
            accounts["boosted"] += 1
        party = [
            r for r in rows
            if r.get("party_size") == 5 and is_matchmaking(r.get("lobby")) and (dur_to_s(r.get("duration")) or 0) >= MIN_LOBBY_SECS
        ]
        if is_timed_account(len(party), sum(1 for r in party if in_fifteenth_minute(dur_to_s(r.get("duration"))))):
            accounts["timed"] += 1
        strong = sum(
            1 for r in rows
            if (r.get("lobby") or "").lower() != "bot"
            and has_build_evidence(r.get("items") or [], r.get("duration"))
            and is_strong_bot_build(r.get("items") or [])
        )
        if strong >= TIER_CONFIRMED_GAMES:
            accounts["strong_builds_3plus"] += 1
    return {
        "matches": len(matches),
        "first_day": dates[0][:10] if dates else None,
        "last_day": dates[-1][:10] if dates else None,
        "by_queue": dict(Counter(m.get("lobby") for m in matches)),
        "by_mode": dict(Counter(m.get("mode") for m in matches).most_common(6)),
        "flagged": len(flagged),
        # games where a team's builds match (what the "builds" focus publishes)
        "matching": sum(1 for m in flagged if matching_kind(m["bot_sides"])),
        "flagged_ids": [m["match_id"] for m in flagged][:200],
        "rules": dict(rules),
        "fifteenth_minute": sum(1 for m in matches if in_fifteenth_minute(secs[m["match_id"]])),
        "two_five_stacks": len(stacks),
        "two_five_stacks_fifteenth_minute": sum(1 for m in stacks if in_fifteenth_minute(secs[m["match_id"]])),
        "ranked": len(ranked),
        "ranked_short": sum(1 for m in ranked if is_short_ranked("Ranked", secs[m["match_id"]])),
        "all_ten_boots_only": sum(
            1 for m in matches
            if len(m["roster"]) == 10 and all(is_boots_only(active_slugs(p)) for p in m["roster"])
        ),
        "accounts": accounts,
    }


DB_SCHEMA = """
PRAGMA journal_mode = OFF;
PRAGMA synchronous = OFF;
CREATE TABLE account_games (
  account_id INTEGER, match_id INTEGER, date TEXT, hero TEXT, result TEXT, lobby TEXT,
  mode TEXT, duration_s INTEGER, party_size INTEGER, kills INTEGER, deaths INTEGER,
  assists INTEGER, items TEXT
);
-- accounts: the registry the site is built from (narrowed by the focus).
CREATE TABLE accounts (
  account_id INTEGER PRIMARY KEY, name TEXT, tier TEXT, listed INTEGER, role TEXT,
  flagged_games INTEGER, direct_games INTEGER, scripted_games INTEGER,
  short_ranked_games INTEGER, short_ranked_wins INTEGER, timed INTEGER,
  party5_games INTEGER, fifteenth_minute_games INTEGER, bot_hours REAL,
  archived_matches INTEGER, archived_wins INTEGER, first_seen TEXT, last_seen TEXT
);
-- account_signals: every account the full rule set involves, focus or not,
-- with its result-sheet signals and its games on classified sides.
CREATE TABLE account_signals (
  account_id INTEGER PRIMARY KEY, role TEXT, short_ranked_games INTEGER,
  short_ranked_wins INTEGER, timed INTEGER, party5_games INTEGER,
  fifteenth_minute_games INTEGER, flagged_games INTEGER, direct_games INTEGER
);
-- lobbies, lobby_players, lobby_rules: the full classification. kind is
-- scripted / short / linked; matching is boots / kit where a team's builds
-- match, which is what the "builds" focus publishes.
CREATE TABLE lobbies (
  match_id INTEGER PRIMARY KEY, date TEXT, duration_s INTEGER, lobby TEXT, mode TEXT,
  region TEXT, radiant_win INTEGER, kind TEXT, has_party_data INTEGER, matching TEXT
);
CREATE TABLE lobby_players (
  match_id INTEGER, account_id INTEGER, faction TEXT, hero TEXT, level INTEGER, kda TEXT,
  net_worth TEXT, party_size INTEGER, leaver INTEGER, abandoned INTEGER, bot_side INTEGER,
  direct INTEGER, items TEXT, matching INTEGER
);
CREATE TABLE lobby_rules (match_id INTEGER, faction TEXT, rule TEXT, size INTEGER);
"""


def open_db() -> tuple[sqlite3.Connection, Path]:
    """Fresh database next to the old one; swapped in when the build is done."""
    tmp = DB_FILE.with_suffix(".sqlite.tmp")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript(DB_SCHEMA)
    return db, tmp


def write_db(db: sqlite3.Connection, tmp: Path, network: dict, wide: dict) -> None:
    db.executemany("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        (
            e["account_id"], (e.get("names") or [None])[0], e["tier"], int(e["listed"]),
            e["evidence"]["role"], e["bot_games"], e["direct_games"], e["evidence"]["scripted_games"],
            (e["evidence"]["short_ranked"] or {}).get("games", 0),
            (e["evidence"]["short_ranked"] or {}).get("wins", 0),
            int(e["evidence"]["timed"]),
            (e["evidence"]["fifteen"] or {}).get("of", 0),
            (e["evidence"]["fifteen"] or {}).get("games", 0),
            e["bot_hours"], e.get("own_matches"), e.get("own_wins"), e.get("first_seen"), e.get("last_seen"),
        )
        for e in network["players"]
    ])
    db.executemany("INSERT INTO account_signals VALUES (?,?,?,?,?,?,?,?,?)", wide["signals"])
    lobbies, players = [], []
    for md in network["matches"]:
        mid = md["match_id"]
        # the uniform-builds rule survives the focus, so this reads the same
        # with and without it
        matching = matching_kind(md.get("bot_sides"))
        lobbies.append((
            mid, md.get("date"), dur_to_s(md.get("duration")), md.get("lobby"), md.get("mode"),
            md.get("region"), md.get("radiant_win"), wide["kinds"].get(mid), int(md.get("has_opendota") or 0),
            matching,
        ))
        for p, (bot_side, direct) in zip(md["roster"], wide["flags"][mid]):
            players.append((
                mid, p.get("account_id"), p.get("faction"), p.get("hero"), p.get("level"),
                p.get("kda"), p.get("net_worth"), p.get("party_size"), p.get("leaver"),
                int(p.get("abandoned") or 0), int(bot_side), int(direct),
                " ".join(i["slug"] for i in p.get("items") or [] if i.get("slot") == "active"),
                int(bool(p.get("uniform"))),
            ))
    db.executemany("INSERT INTO lobbies VALUES (?,?,?,?,?,?,?,?,?,?)", lobbies)
    db.executemany("INSERT INTO lobby_players VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", players)
    db.executemany("INSERT INTO lobby_rules VALUES (?,?,?,?)", wide["rules"])
    db.executescript("""
        CREATE INDEX account_games_account ON account_games (account_id, date);
        CREATE INDEX account_games_match ON account_games (match_id);
        CREATE INDEX lobby_players_account ON lobby_players (account_id);
        CREATE INDEX lobby_players_match ON lobby_players (match_id);
        CREATE INDEX lobby_rules_match ON lobby_rules (match_id);
    """)
    db.commit()
    db.close()
    tmp.replace(DB_FILE)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-db", action="store_true", help="skip writing data/report.sqlite")
    args = ap.parse_args()

    t0 = time.time()
    OUT.mkdir(parents=True, exist_ok=True)
    BUILD.mkdir(parents=True, exist_ok=True)
    review = load_review()
    verdicts = load_verdicts()
    db, db_tmp = (None, None) if args.no_db else open_db()

    digest = scan_archives(review["matches"], db)
    print(f"archives: {len(digest)} accounts with a match history ({time.time() - t0:.0f}s)")
    network = build_network(verdicts, digest)
    t = network["totals"]
    focus = network["focus"]
    wide = network.pop("wide")
    if focus == "builds":
        w = wide["totals"]
        print(f"focus: builds. {t['bot_lobbies']} lobbies with matching builds of {t['deep_matches']} on disk "
              f"(boots only {t['lobbies_boots']}, another kit {t['lobbies_kit']}); "
              f"set aside {w['lobbies'] - t['bot_lobbies']} of the {w['lobbies']} the full rules classify")
    else:
        print(f"lobbies: {t['bot_lobbies']} classified of {t['deep_matches']} on disk "
              f"(scripted {t['lobbies_scripted']}, short arranged {t['lobbies_short']}, linked {t['lobbies_linked']})")
    print(f"accounts: {t['listed_players']} listed (confirmed {t['confirmed_players']}, "
          f"probable {t['probable_players']}), {t['unverified_players']} unverified and not named")

    by_match = {m["match_id"]: m for m in network["matches"]}
    listed = [e for e in network["players"] if e["listed"]]
    listed_ids = {e["account_id"] for e in listed}

    # ---- player pages ----
    summaries = []
    player_bundles = RecordBundles(PUB / "player-bundles", PLAYER_BUNDLES)
    for e in listed:
        summary, rows = build_dossier(e, by_match, review["matches"], focus)
        player_bundles.add(e["account_id"], {**summary, "rows": rows})
        summaries.append(summary)
    player_bundles.close()
    summaries.sort(key=lambda d: (
        -d["evidence"]["scripted_games"] if focus == "builds" else 0,
        -d["stats"]["bot_games"], -d["stats"]["matches"],
    ))
    summary_by_id = {d["account_id"]: d for d in summaries}
    display_names = {d["account_id"]: d["name"] for d in summaries}
    cards = [
        {
            "id": d["account_id"],
            "name": d["name"],
            "tier": d["tier"],
            "rank": d["overview"]["rank"] if d["overview"]["rank"] not in (None, "Not Calibrated") else None,
            "matches": d["stats"]["matches"],
            "botGames": d["stats"]["bot_games"],
            "scripted": d["evidence"]["scripted_games"],
            "short": d["evidence"]["short_ranked"] if d["evidence"]["role"] else None,
            "role": d["evidence"]["role"],
            "fifteen": d["evidence"]["fifteen"] if d["evidence"]["timed"] else None,
            "winrate": d["overview"]["win_rate"],
            "first": (d["stats"]["first_match"] or "")[:10] or None,
            "last": (d["stats"]["last_match"] or "")[:10] or None,
            "private": d["private"] and bool(d["private_checked"]),
        }
        for d in summaries
    ]
    write_payload(PUB / "player_cards.json.gz", {"cards": cards})
    print(f"player pages: {len(cards)} ({time.time() - t0:.0f}s)")

    # ---- match pages ----
    match_bundles = RecordBundles(PUB / "match-bundles", MATCH_BUNDLES)
    for md in network["matches"]:
        match_bundles.add(md["match_id"], match_payload(md, listed_ids, display_names))
    match_bundles.close()
    print(f"match pages: {len(network['matches'])} ({time.time() - t0:.0f}s)")

    # rank distribution across listed accounts with public profiles
    MEDALS = ["Herald", "Guardian", "Crusader", "Archon", "Legend", "Ancient", "Divine", "Immortal"]
    rank_names = Counter()
    for d in summaries:
        if d["private"]:
            continue
        raw = (d["overview"]["rank"] or "").strip()
        rank_names[next((m for m in MEDALS if raw.startswith(m)), "Uncalibrated")] += 1
    ranks = [{"label": k, "accounts": rank_names[k]} for k in ["Uncalibrated"] + MEDALS if rank_names[k]]

    # ---- stacks: recurring lineups, listed accounts named, the rest counted ----
    name_of = {e["account_id"]: (summary_by_id[e["account_id"]]["name"]) for e in listed}
    stacks_out = []
    for g in network["stacks"]:
        members = []
        unlisted = 0
        for m in g["members"]:
            if m.isdigit():
                if int(m) in listed_ids:
                    members.append(int(m))
                else:
                    unlisted += 1
            else:
                unlisted += 1  # anonymous slot: identity hidden by Valve
        if len(members) < 2:
            continue
        stacks_out.append({**g, "members": members, "unlisted": unlisted})
    stack_stats = {
        "recurring": sum(1 for g in stacks_out if g["matches"] >= 2),
        "singles": sum(1 for g in stacks_out if g["matches"] == 1),
    }
    write_payload(PUB / "stacks.json.gz", {
        "stacks": stacks_out,
        "names": {str(a): name_of[a] for g in stacks_out for a in g["members"]},
    })

    builds = network.pop("builds")
    (OUT / "builds.json").write_text(json.dumps({"builds": builds}, ensure_ascii=False))
    write_payload(PUB / "builds.json.gz", {"builds": network["aggregate"]["build_histogram"]["rows"]})

    # ---- 100-hour ranked-requirement test (across archived tread stackers) ----
    unlockers = [d["playtime"] for d in summaries if d["playtime"].get("crossed_100h_at")]
    farmers = [d["playtime"] for d in summaries if d["playtime"].get("total_tread_games")]
    end_delays = sorted(pt["days_from_100h_to_campaign_end"] for pt in unlockers if pt.get("days_from_100h_to_campaign_end") is not None)
    main_hours = sorted(pt.get("main_block_hours") or 0 for pt in farmers)
    playtime = {
        "farmers_analysed": len(farmers),
        "crossed_100h": len(unlockers),
        "ceased_after_100h": sum(1 for pt in unlockers if (pt.get("days_from_100h_to_campaign_end") or 999) <= 7),
        "median_campaign_end_delay": round(statistics.median(end_delays), 1) if end_delays else None,
        "median_main_block_hours": round(statistics.median(main_hours), 1) if main_hours else None,
        "max_main_block_hours": max(main_hours) if main_hours else None,
    }
    network["aggregate"]["playtime"] = playtime
    network["aggregate"]["ranks"] = ranks

    # ---- summary: everything the static pages need at build time ----
    agg = network["aggregate"]
    bh = agg["build_histogram"]
    boots_lobby, tread_counts, boots = pick_boots_lobby(network["matches"])
    throwers = [e for e in listed if e["evidence"]["role"] == "thrower"]
    top_thrower = max(throwers, key=lambda e: e["evidence"]["short_ranked"]["games"], default=None)
    timed_accounts = [e for e in listed if e["evidence"]["timed"]]
    dated = sorted(m["date"] for m in network["matches"] if m["bot_sides"] and m.get("date"))
    t.update({
        "player_hours": round(sum(e.get("bot_secs", 0) for e in network["players"]) / 3600),
        "recurring_stacks": stack_stats["recurring"],
        "one_off_stacks": stack_stats["singles"],
        "private_profiles": sum(1 for d in summaries if d["private"] and d["private_checked"]),
        "history_unchecked": sum(1 for d in summaries if d["private"] and not d["private_checked"]),
        "builds_unique": bh["unique"],
        "builds_total": bh["total"],
        **tread_counts,
    })
    summary = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # what the site is narrowed to (see FOCUS), and what that leaves out
        "focus": focus,
        "set_aside": {
            "lobbies": wide["totals"]["lobbies"] - t["bot_lobbies"],
            "accounts": wide["totals"]["accounts"] - t["registry_players"],
            "throwers": wide["totals"]["throwers"],
            "timed": wide["totals"]["timed"],
        } if focus else None,
        "first_day": dated[0][:10] if dated else None,
        "last_day": dated[-1][:10] if dated else None,
        "totals": t,
        # the numbers the method text quotes, so the page cannot drift from the code
        "thresholds": {
            "throw_min_games": THROW_MIN_GAMES,
            "throw_max_win_pct": round(THROW_MAX_WIN_RATE * 100),
            "throw_side_min": THROW_SIDE_MIN,
            "timed_min_games": TIMED_MIN_GAMES,
            "timed_min_share_pct": round(TIMED_MIN_SHARE * 100),
            "tier_confirmed_games": TIER_CONFIRMED_GAMES,
            "tier_probable_lobbies": TIER_PROBABLE_LOBBIES,
            "uniform_min_players": UNIFORM_MIN_PLAYERS,
            "uniform_min_similarity_pct": round(UNIFORM_MIN_SIMILARITY * 100),
        },
        "boots_lobby": boots_lobby,
        "boots": boots,
        "short_ranked": {
            "accounts": len(throwers),
            "games": sum(e["evidence"]["short_ranked"]["games"] for e in throwers),
            "wins": sum(e["evidence"]["short_ranked"]["wins"] for e in throwers),
            "example": top_thrower and {
                "account_id": top_thrower["account_id"],
                "name": summary_by_id[top_thrower["account_id"]]["name"],
                **top_thrower["evidence"]["short_ranked"],
            },
        },
        "fifteen": {
            "accounts": len(timed_accounts),
            "games": sum(e["evidence"]["fifteen"]["games"] for e in timed_accounts),
            "of": sum(e["evidence"]["fifteen"]["of"] for e in timed_accounts),
            "wins": sum(e["evidence"]["fifteen"]["wins"] for e in timed_accounts),
        },
        "top_builds": bh["rows"][:6],
        "timeline": agg["timeline"],
        "modes": agg["modes"],
        "regions": agg["regions"],
        "ranks": ranks,
        "top_accounts": [
            {
                "id": d["account_id"], "name": d["name"], "tier": d["tier"],
                "bot_games": d["stats"]["bot_games"], "bot_hours": d["stats"]["bot_hours"],
                "scripted": d["evidence"]["scripted_games"],
                "short": d["evidence"]["short_ranked"] if d["evidence"]["role"] else None,
                "fifteen": d["evidence"]["fifteen"] if d["evidence"]["timed"] else None,
            }
            for d in summaries[:12]
        ],
        "playtime": playtime,
    }
    control = control_stats()
    if control:
        (BUILD / "control.json").write_text(json.dumps(control, ensure_ascii=False, indent=1))
        summary["control"] = {k: v for k, v in control.items() if k != "flagged_ids"}
        a = control["accounts"]
        print(f"control sample: {control['flagged']} of {control['matches']} random matches flagged; "
              f"of {a['with_history']} random accounts, {a['throwers']} throwers, {a['timed']} timed, "
              f"{a['strong_builds_3plus']} with 3+ strong builds")
    else:
        summary["control"] = None
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False))
    # id lists: every match with a record, and the listed accounts (the deploy
    # copy keeps only their avatars, see tools/shrink_avatars.py)
    (OUT / "ids.json").write_text(json.dumps({
        "matches": [m["match_id"] for m in network["matches"]],
        "players": [[d["account_id"], d["name"]] for d in summaries],
    }, ensure_ascii=False))
    (OUT / "meta.json").write_text(json.dumps({"generated": summary["generated"], "focus": focus}))
    # files earlier versions wrote for the site build: far too large to load
    for stale in ("network.json", "players.json", "campaigns.json", "stacks.json"):
        (OUT / stale).unlink(missing_ok=True)
    print(f"site data: summary.json, ids.json, builds.json ({len(builds)} builds)")

    # ---- local tools ----
    for e in network["players"]:
        e["has_dossier"] = e["listed"]
    # the scraper archives every registry account, named or not: an archive is
    # how an unverified account gains (or fails to gain) evidence of its own
    # Under the "builds" focus the scraper follows the focus too: only the
    # accounts from teams with matching builds, the ones that matched most
    # often first, and it is handed the builds seen matching so it can pick
    # the games in their histories that look like more of the same.
    involved = {
        "generated": summary["generated"],
        "accounts": sorted(e["account_id"] for e in network["players"]),
    }
    if focus == "builds":
        involved.update({
            "focus": focus,
            "accounts": [e["account_id"] for e in network["players"]],  # registry order: most matches first
            "builds": [b["items"] for b in builds if b["count"] >= SCRAPE_BUILD_MIN],
        })
    tmp = ROOT / "data" / "network" / "involved.json.tmp"
    tmp.write_text(json.dumps(involved, ensure_ascii=False))
    tmp.replace(ROOT / "data" / "network" / "involved.json")
    quarantined = network.pop("quarantined")
    (ROOT / "data" / "network" / "quarantined.json").write_text(json.dumps({
        "generated": summary["generated"], "accounts": quarantined,
    }, ensure_ascii=False))
    network.pop("sheets")
    network.pop("roles")
    (BUILD / "network.json").write_text(json.dumps(network, ensure_ascii=False))
    (BUILD / "players.json").write_text(json.dumps(summaries, ensure_ascii=False))
    # outputs of features that are gone (campaign pages, the review desk)
    (BUILD / "campaigns.json").unlink(missing_ok=True)
    (ROOT / "data" / "network" / "review_queue.json").unlink(missing_ok=True)
    if db is not None:
        write_db(db, db_tmp, network, wide)
        print(f"report.sqlite written ({DB_FILE.stat().st_size // 1048576} MiB)")
    print(f"done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
