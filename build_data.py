#!/usr/bin/env python3
"""Prepare JSON data bundles for the Astro site (site/src/data/).

Reads:
  data/players/*/parsed/{overview,matches}.json
  data/matches/{*.json,*.opendota.json}

Writes:
  site/src/data/players.json   - per-player dossiers
  site/src/data/network.json   - match rosters, party grouping, co-occurrence
  site/src/data/meta.json      - generation info

Run before building: python3 build_data.py && (cd site && deno task build)
"""

import gzip
import hashlib
import json
import re
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
PLAYERS_DIR = ROOT / "data" / "players"
MATCHES_DIR = ROOT / "data" / "matches"
OUT = ROOT / "site" / "src" / "data"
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

# Item slugs + bot-build heuristics live in detection.py (single source of
# truth shared with scraper.py). Side-classification thresholds stay here.
from detection import (
    BOT_TREADS_MIN,
    CORE_SLUGS,
    NEUTRAL_SLUGS,
    PRIMITIVE_SLUGS,
    active_items,
    active_slugs,
    dur_to_s,
    is_bot_build,
    is_strong_bot_build,
    nw_gold,
    has_build_evidence,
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

# Rules weak enough on their own to keep an account out of the listed network
# (quarantine) unless an archived game corroborates it. Cohort-only evidence
# can still be an unlucky human stack; the structural rule cannot.
WEAK_RULES = {"cohort"}


def load_verdicts() -> dict:
    """Review-page verdicts from data/network/review_verdicts.json.

    {"matches": {"<id>": {"verdict": "bot" | "not-bot" | "later", ...}},
     "players": {...}}

    "bot" force-confirms a lobby/account, "not-bot" removes it, "later" only
    bookmarks a case for the reviewer. Writes come from the internal review
    page (POST /api/verdict) and survive rebuilds.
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


def classify_team(ps: list, known: set) -> dict | None:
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
    return {"rules": rules, "size": max(r["size"] for r in rules)}


def classify_matches(matches: list, known: set, verdicts: dict | None = None) -> None:
    verdicts = verdicts or {}
    for md in matches:
        if (md.get("lobby") or "").lower() == "bot":
            # Valve's own scripted bots — a human queuing into bot lobbies is
            # not network activity, no matter what the item builds look like
            md["bot_sides"] = {}
            for p in md["roster"]:
                p["bot_side"] = False
            continue
        verdict = (verdicts.get(md["match_id"]) or {}).get("verdict")
        if verdict == "not-bot":
            # reviewer watched the replay: never classify this lobby
            md["bot_sides"] = {}
            for p in md["roster"]:
                p["bot_side"] = False
            continue
        stacks = {fac: full_stack_side(md, fac) for fac in ("radiant", "dire")}
        sides = {}
        if verdict == "bot":
            # manual confirmation overrides build evidence: every player in
            # the lobby is a bot (the review page only offers this on lobbies
            # that were already suspicious)
            for fac in ("radiant", "dire"):
                ps = [
                    p for p in md["roster"]
                    if p.get("faction") == fac and not p.get("leaver") and not p.get("abandoned")
                ]
                if len(ps) >= 3:
                    sides[fac] = {
                        "rules": [{"rule": "manual-confirm", "size": len(ps), "build": None}],
                        "size": len(ps),
                    }
        else:
            for fac in ("radiant", "dire"):
                # disconnected/abandoned players are excluded from classification
                # entirely: Dota auto-sells their items, which mimics empty/
                # primitive builds. Bots never disconnect (leaver_status 0);
                # unknown leaver status (no OpenDota doc) falls back to dotabuff's
                # per-player "Abandoned" badge, and to a net-worth collapse guard
                # inside classify_team.
                ps = [
                    p for p in md["roster"]
                    if p.get("faction") == fac and not p.get("leaver") and not p.get("abandoned")
                ]
                if len(ps) >= 3:
                    f = classify_team(ps, known)
                    if f:
                        sides[fac] = f
                    # A complete side of already-known network accounts is
                    # evidence on its own. The newer scripts swap builds from
                    # game to game, but the operator still fields the same
                    # accounts; a five-stack of known bots never becomes a
                    # human team.
                    if all(p.get("account_id") in known for p in ps):
                        sides.setdefault(fac, {"rules": [], "size": 0})
                        sides[fac]["rules"].append({
                            "rule": "known-side",
                            "size": len(ps),
                            "build": None,
                        })
                        sides[fac]["size"] = max(sides[fac]["size"], len(ps))
            # Structural rule: two complete premade 5-stacks in one lobby.
            # The network releases stacks together so they match each other;
            # once a known account is present, all ten players are bots. This
            # is what catches the evolved scripts whose builds look ordinary.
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


def load_json(p: Path):
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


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
    path.write_bytes(gzip.compress(data, 6))


def build_players(network_matches: dict[int, dict] | None = None, exclude: set[int] | None = None,
                  review_matches: set[int] | None = None) -> list:
    network_matches = network_matches or {}
    exclude = exclude or set()
    review_matches = review_matches or set()
    out = []
    for pdir in sorted(PLAYERS_DIR.iterdir(), key=lambda x: int(x.name)):
        if int(pdir.name) in exclude:
            continue
        ov = load_json(pdir / "parsed" / "overview.json")
        ms = load_json(pdir / "parsed" / "matches.json")
        if not ov or ms is None:
            continue
        # manually reviewed-out games (live page) disappear from the dossier
        ms = [m for m in ms if m.get("match_id") not in review_matches]
        # Dotabuff renders some stat tables without match counts for limited
        # profiles — rows without a number would surface as "null" bars
        ov["stats"] = [s for s in (ov.get("stats") or []) if isinstance(s.get("matches"), (int, float))]
        matches = sorted(ms, key=lambda m: m.get("date") or "")
        treads_hist = Counter(treads_in(m.get("items") or []) for m in matches)
        item_patterns = Counter(
            tuple(i["item"] for i in (m.get("items") or [])[:6]) for m in matches
        )
        heroes = Counter(m.get("hero") for m in matches)
        hero_wins = Counter(m.get("hero") for m in matches if m.get("result") == "win")
        weeks = Counter(); bot_weeks = Counter(); wins_weeks = Counter()
        for m in matches:
            if not m.get("date"):
                continue
            dt = datetime.fromisoformat(m["date"]).astimezone(timezone.utc)
            wk = dt.strftime("%G-W%V")
            weeks[wk] += 1
            if has_build_evidence(m.get("items") or [], m.get("duration")) and is_strong_bot_build(m.get("items") or []):
                bot_weeks[wk] += 1
            if m.get("result") == "win":
                wins_weeks[wk] += 1
        durations = [dur_to_s(m.get("duration")) for m in matches]
        durations = [d for d in durations if d]

        # ---- playtime / 100-hour ranked-requirement analysis ----
        # Tread games are split into blocks at gaps > 7 days; the largest
        # block is the "campaign" (the coordinated hour-farm). Isolated
        # post-campaign tread games are outliers — often trolling or
        # one-offs, NOT part of the farming campaign — and are excluded
        # from campaign metrics.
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

        tread_seconds_total = sum(d for m in tread_games if (d := dur_to_s(m.get("duration"))))
        main_seconds = sum(d for m in main_block if (d := dur_to_s(m.get("duration"))))
        cum = 0
        crossing = None
        for m in main_block:
            d = dur_to_s(m.get("duration"))
            if not d:
                continue
            cum += d
            if crossing is None and cum >= 100 * 3600:
                crossing = m["date"]
        main_start = main_block[0]["date"] if main_block else None
        main_end = main_block[-1]["date"] if main_block else None
        campaign_end_delay = None
        if crossing and main_end:
            campaign_end_delay = max(0, (datetime.fromisoformat(main_end) - datetime.fromisoformat(crossing)).days)
        first_tread = tread_games[0]["date"] if tread_games else None
        last_tread = tread_games[-1]["date"] if tread_games else None
        out.append({
            "account_id": int(pdir.name),
            "overview": ov,
            "playtime": {
                "tread_hours": round(tread_seconds_total / 3600, 1),
                "main_block_hours": round(main_seconds / 3600, 1),
                "total_tread_games": len(tread_games),
                "campaign": {"start": main_start, "end": main_end, "games": len(main_block)},
                "crossed_100h_at": crossing,
                "days_from_100h_to_campaign_end": campaign_end_delay,
                "outlier_games": len(outlier_games),
                "outlier_span": [outlier_dates[0], outlier_dates[-1]] if outlier_dates else None,
                "first_tread_game": first_tread,
                "last_tread_game": last_tread,
            },
            "stats": {
                "farm_matches": sum(v for k, v in treads_hist.items() if k >= 2),
                "normal_matches": sum(v for k, v in treads_hist.items() if k < 2),
                "party_sizes": {},
                "top_item_patterns": [
                    {"pattern": list(k), "count": v} for k, v in item_patterns.most_common(12)
                ],
                "heroes": [
                    {"hero": h, "games": c, "wins": hero_wins.get(h, 0)}
                    for h, c in heroes.most_common()
                ],
                "median_duration_min": round(statistics.median(durations) / 60, 1) if durations else None,
                "turbo_matches": sum(1 for m in matches if m.get("mode") == "Turbo"),
                "first_match": next((m.get("date") for m in matches if m.get("date")), None),
                "last_match": next((m.get("date") for m in reversed(matches) if m.get("date")), None),
                "timeline": [
                    {"week": wk, "matches": weeks[wk], "bot": bot_weeks.get(wk, 0), "wins": wins_weeks.get(wk, 0)}
                    for wk in sorted(weeks)
                ],
            },
            "matches": [
                {
                    "match_id": m.get("match_id"),
                    "hero": m.get("hero"),
                    "hero_slug": m.get("hero_slug"),
                    "result": m.get("result"),
                    "date": m.get("date"),
                    "lobby": m.get("lobby"),
                    "mode": m.get("mode"),
                    "party_size": m.get("party_size"),
                    "duration": m.get("duration"),
                    "kda": f'{m.get("kills", "?")}/{m.get("deaths", "?")}/{m.get("assists", "?")}',
                    "treads": treads_in(m.get("items") or []),
                    # deep-scraped lobbies have a local /matches/<id> page;
                    # archive rows link out to dotabuff instead
                    "scraped": m.get("match_id") in network_matches,
                    "items": [
                        {"slug": i["slug"]}
                        for i in (m.get("items") or [])
                    ],
                }
                for m in matches
            ],
        })

    # attach verified party info from deep-scraped lobbies (OpenDota)
    for p in out:
        for m in p["matches"]:
            nm = network_matches.get(m.get("match_id"))
            if not nm or not nm.get("has_opendota"):
                continue
            self_entry = next(
                (r for r in nm["roster"] if r.get("account_id") == p["account_id"]), None
            )
            if self_entry and self_entry.get("party_size"):
                m["party_size"] = self_entry["party_size"]
                m["party_verified"] = True
    out.sort(key=lambda p: (-p["stats"]["farm_matches"], -len(p["matches"])))
    return out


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
    """Manual review removals (live page paste-box / debug delete buttons):
    {"players": [...ids], "matches": [...ids], "builds": [...build ids]} from
    data/network/review.json. Players are dropped from the registry/dossiers
    entirely; matches are removed from every aggregated view (bot lobbies,
    campaigns, builds, histograms); build ids are excluded from the builds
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


def build_network(verdicts: dict | None = None) -> dict:
    verdicts = verdicts or load_verdicts()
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
        roster = []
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
                op = None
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
            roster.append({
                "account_id": aid,
                "anonymous": p.get("anonymous", aid is None),
                "name": name,
                "hero": p.get("hero"),
                "level": p.get("level"),
                "faction": p.get("faction"),
                "kda": f'{p.get("kills", "-")}/{p.get("deaths", "-")}/{p.get("assists", "-")}',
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
        match_entry = {
            "match_id": md["match_id"],
            "date": md.get("date"),
            "region": md.get("region"),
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
        matches.append(match_entry)

    # ---- classify bot lobbies ----
    # Rule D needs the known-account set, which the classification itself
    # produces: iterate to a fixpoint (converges in 2-3 passes). Review-page
    # verdicts seed the loop ("bot": an account the reviewer confirmed) or
    # veto it ("not-bot": an account that must not pull other lobbies in).
    manual_bot = {aid for aid, v in verdicts["players"].items() if v.get("verdict") == "bot"}
    manual_out = {aid for aid, v in verdicts["players"].items() if v.get("verdict") == "not-bot"}
    known: set[int] = set(manual_bot)
    for _ in range(6):
        classify_matches(matches, known - manual_out, verdicts["matches"])
        ids = {p["account_id"] for md in matches for p in md["roster"] if p.get("bot_side") and p.get("account_id")}
        ids -= manual_out
        ids |= manual_bot
        if ids == known:
            break
        known = ids

    # ---- recurring party stacks ----
    # exact same 5 players queued together (independent of side/party slot)
    stack_groups: dict = {}
    for md in matches:
        for party in md["parties"]:
            ids = tuple(sorted(set(str(m) for m in party["members"] if m is not None)))
            if len(ids) < 2:
                continue
            g = stack_groups.setdefault(ids, {
                "members": list(ids), "matches": 0, "first": None, "last": None, "match_ids": [],
                # verified = grouped by replay-parsed party ids; unverified
                # groups (party_id null, e.g. unparsed eras) are inferred
                # from same-team membership
                "verified": False,
            })
            g["matches"] += 1
            if party["party_id"] is not None:
                g["verified"] = True
            g["match_ids"].append(md["match_id"])
            d = md.get("date") or ""
            if d and (g["first"] is None or d < g["first"]):
                g["first"] = d
            if d and (g["last"] is None or d > g["last"]):
                g["last"] = d
    stacks = sorted(stack_groups.values(), key=lambda g: -g["matches"])
    for g in stacks:
        del g["match_ids"]

    # ---- registry ----
    players = {}
    for md in matches:
        for p in md["roster"]:
            aid = p["account_id"]
            if not aid:
                continue
            e = players.setdefault(aid, {
                "account_id": aid, "names": set(), "heroes": set(),
                "farm_games": 0, "deep_games": 0, "treads_total": 0, "bot_games": 0,
                "first_seen": None, "last_seen": None,
                "party_ids": Counter(),
                "party_peers": Counter(),
                "match_ids": [],
                "lobby_matches": [],
            })
            e["deep_games"] += 1
            e["treads_total"] += p.get("treads") or 0
            if (p.get("treads") or 0) >= 2:
                e["farm_games"] += 1
            if p.get("bot_side"):
                e["bot_games"] += 1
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
                "hero_slug": re.sub(r"[^a-z0-9]+", "-", (p.get("hero") or "").lower()),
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

    registry = []
    pruned = []
    fillers_n = 0
    for e in players.values():
        e["names"] = sorted(e["names"])
        e["heroes"] = sorted(e["heroes"])
        e["avg_treads"] = round(e["treads_total"] / e["deep_games"], 2) if e["deep_games"] else 0
        e["party_consistent"] = len(e["party_ids"]) <= 2  # same party id across games
        e["top_peers"] = [{"account_id": k, "games": v} for k, v in e["party_peers"].most_common(6)]
        e["party_ids"] = [f"{f or '?'}:{pid}" for f, pid in e["party_ids"].keys()]
        e.pop("party_peers", None)

        # own archived match history (scraped profile), independent of classified lobbies
        own_file = PLAYERS_DIR / str(e["account_id"]) / "parsed" / "matches.json"
        own = load_json(own_file)
        if own:
            own_stacked = sum(1 for m in own if treads_in(m.get("items") or []) >= 2)
            own_dates = sorted(m.get("date") or "" for m in own if m.get("date"))
            e.update({
                "own_matches": len(own),
                "own_stacked": own_stacked,
                "own_stacked_pct": round(100 * own_stacked / len(own)) if own else 0,
                "own_wins": sum(1 for m in own if m.get("result") == "win"),
                "own_first": own_dates[0][:10] if own_dates else None,
                "own_last": own_dates[-1][:10] if own_dates else None,
                "scraped": True,
            })
        else:
            e["scraped"] = False

        # manual exclusions: accounts reviewed by hand and judged not to be
        # network activity (see data/network/excluded.json) — always removed,
        # regardless of bot-side participation
        if e["account_id"] in excluded_ids:
            pruned.append({
                "account_id": e["account_id"], "names": e["names"],
                "own_matches": e.get("own_matches") or 0,
                "reason": f"manual-exclude: {excluded_ids[e['account_id']]}",
            })
            continue

        # manual review removals from the live page (data/network/review.json)
        if e["account_id"] in review["players"]:
            pruned.append({
                "account_id": e["account_id"], "names": e["names"],
                "own_matches": e.get("own_matches") or 0,
                "reason": "manual-review (live page)",
            })
            continue

        # review-page verdicts: a player marked not-bot is dropped even if a
        # lobby rule swept them in; a player marked bot stays even without a
        # single evidence-gated build
        if e["account_id"] in manual_out:
            pruned.append({
                "account_id": e["account_id"], "names": e["names"],
                "own_matches": e.get("own_matches") or 0,
                "reason": "manual-review (review page)",
            })
            continue

        # prune rule: involvement = membership on a bot-classified side.
        # Accounts never seen on a bot side (true randoms/fillers) are
        # excluded — scraping their histories to "confirm" a negative wastes
        # requests and can never complete for 2500+ game profiles.
        # Accounts with bot-side participation always stay. A manual "bot"
        # verdict keeps an account that has no classified lobby yet.
        if e["bot_games"] == 0 and e["account_id"] not in manual_bot:
            fillers_n += 1
            pruned.append({
                "account_id": e["account_id"], "names": e["names"],
                "own_matches": e.get("own_matches") or 0, "reason": "no-bot-evidence",
            })
            continue
        registry.append(e)

    # ---- item-build histograms over bot-side games ----
    # Sources, deduped per (match_id, account):
    #   a) bot-side roster appearances in classified matches (incl. anonymous)
    #   b) archived matches of involved players meeting the tread signature
    seen: set = set()
    agg_builds: Counter = Counter()
    per_player: dict[int, Counter] = {}
    slug_names: dict[str, str] = {}
    bot_secs: dict[int, float] = {}
    archived_games: dict[int, list] = {}
    # per build: matches (deduped, with per-match player counts) + accounts
    build_index: dict[tuple, dict] = {}

    def note_build(b: tuple, md: dict, aid: int | None, account_name: str | None = None, scraped: bool = False):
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
            if account_name and not bi.get(f"name:{aid}"):
                bi[f"name:{aid}"] = account_name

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
            suspicious = has_build_evidence(p.get("items") or [], md.get("duration")) and is_bot_build(p.get("items") or [])
            if suspicious or side_ctr[(p.get("faction"), b)] >= 2:
                evidence.append((i, p, b))
        if len(evidence) < LOBBY_EVIDENCE_MIN:
            continue
        for i, p, b in evidence:
            aid = p.get("account_id")
            key = (md["match_id"], aid if aid else f"anon:{i}")
            if key in seen:
                continue
            seen.add(key)
            for it in p.get("items") or []:
                slug_names[it["slug"]] = it.get("item") or it["slug"]
            agg_builds[b] += 1
            dur_s = dur_to_s(md.get("duration")) or 0
            if dur_s >= BOT_MIN_SECS_FOR_HOURS:
                bot_secs[aid] = bot_secs.get(aid, 0) + dur_s
            note_build(b, md, aid, p.get("name"), scraped=True)  # deep-scraped: local /matches page
            if aid:
                per_player.setdefault(aid, Counter())[b] += 1
    for e in registry:
        own = load_json(PLAYERS_DIR / str(e["account_id"]) / "parsed" / "matches.json") or []
        for m in own:
            # manually reviewed-out games (live page) are not evidence
            if m.get("match_id") in review["matches"]:
                continue
            # Valve-bot lobby games are not network evidence
            if (m.get("lobby") or "").lower() == "bot":
                continue
            if not has_build_evidence(m.get("items") or [], m.get("duration")):
                continue
            # empty/near-empty builds are not accepted here: without the
            # lobby page they are indistinguishable from an abandon (items sold)
            if not is_strong_bot_build(m.get("items") or []):
                continue
            key = (m.get("match_id"), e["account_id"])
            if key in seen:
                continue
            seen.add(key)
            for it in m.get("items") or []:
                slug_names[it["slug"]] = it.get("item") or it["slug"]
            b = tuple(sorted(i["slug"] for i in (m.get("items") or [])[:6] if i["slug"] not in NEUTRAL_SLUGS))
            agg_builds[b] += 1
            dur_s = dur_to_s(m.get("duration")) or 0
            if dur_s >= BOT_MIN_SECS_FOR_HOURS:
                bot_secs[e["account_id"]] = bot_secs.get(e["account_id"], 0) + dur_s
            archived_games.setdefault(e["account_id"], []).append({
                "match_id": m.get("match_id"), "date": m.get("date"),
                "secs": dur_to_s(m.get("duration")) or 0,
            })
            note_build(b, {"match_id": m.get("match_id"), "date": m.get("date"), "region": None,
                           "lobby": m.get("lobby"), "mode": m.get("mode"), "duration": m.get("duration"),
                           "winner": None, "radiant_win": None}, e["account_id"],
                      (e.get("names") or [None])[0],
                      scraped=False)  # archive-only: no local /matches page
            per_player.setdefault(e["account_id"], Counter())[b] += 1

    def build_id(b: tuple) -> str:
        return hashlib.md5(",".join(b).encode()).hexdigest()[:12]

    # builds.json: one slim index entry per unique build (id/items/count) for
    # getStaticPaths + overview counts. The full match + account lists go to
    # report-data/builds/<id>.json, fetched client-side by the paginated
    # /build/{id} pages — inlining them would bloat every page to megabytes.
    builds_out = []
    # clear stale payloads: build ids/accounts that no longer qualify must not
    # keep serving pages from an older build
    for stale in (PUB / "builds", PUB / "players"):
        if stale.is_dir():
            for f in stale.glob("*.json*"):
                f.unlink()
    (PUB / "builds").mkdir(parents=True, exist_ok=True)
    for k, v in agg_builds.most_common():
        bid = build_id(k)
        if bid in review["builds"]:
            continue  # manually excluded build (debug UI): no /build page,
            # no per-build json, not in the builds index
        bi = build_index.get(k) or {"matches": {}, "accounts": Counter()}
        all_ms = sorted(bi["matches"].values(), key=lambda m: m.get("date") or "", reverse=True)
        accounts = [
            {"account_id": aid, "name": bi.get(f"name:{aid}"),
             "games": g}
            for aid, g in sorted(bi["accounts"].items(), key=lambda x: -x[1])
        ]
        write_payload(PUB / "builds" / f"{bid}.json.gz", {
            "matches": all_ms, "accounts": accounts,
        })
        builds_out.append({
            "id": bid,
            "items": list(k),
            "names": [slug_names.get(s, s) for s in k],
            "count": v,
            "unique_matches": len(all_ms),
            "accounts": len(accounts),
        })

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
        c = per_player.get(e["account_id"]) or Counter()
        # bot_games counts every lobby the account was classified into (all
        # ten players in a structural lobby count). Evidence-gated builds are
        # tracked separately: the scripts' newer situational builds rarely
        # trip the item heuristics, but the lobby is still theirs.
        e["evidence_games"] = sum(c.values())
        e["bot_hours"] = round(e.get("bot_secs", 0) / 3600, 1)
        e["build_histogram"] = hist_rows(c, 15)
        # per-signature breakdown (era-aware: treads era, drums/primitive
        # era, stacked-item era, empty-build era). 'other' = team-rule-only
        # evidence, e.g. cohort sides with varied individual builds.
        sigs = Counter()
        for b, n in c.items():
            sigs[signature_of([{"slug": s} for s in b])] += n
        e["bot_signatures"] = {
            "treads": sigs.get("treads", 0),
            "stacked": sigs.get("stacked", 0),
            "empty": sigs.get("empty", 0),
            "primitive": sigs.get("primitive", 0),
            "other": sigs.get("clean", 0),
        }
        # quarantine: every bot-side lobby the account appeared in fired only
        # weak rules (cohort), and no archived bot-signature game corroborates
        # — too weak to list as involved (abandons, one-off trolls). Lobbies
        # stay classified; a structural lobby or a manual "bot" verdict is
        # strong evidence and never quarantines.
        rule_sets = [lobby_rules[mid] for mid in e["match_ids"] if mid in lobby_rules]
        if (
            rule_sets
            and all(s <= WEAK_RULES for s in rule_sets)
            and e["account_id"] not in archived_games
            and e["account_id"] not in manual_bot
        ):
            quarantined.append({
                "account_id": e["account_id"], "names": e["names"],
                "own_matches": e.get("own_matches") or 0,
                "rules": sorted({next(iter(s)) for s in rule_sets}),
                "lobby_matches": [
                    m for m in (e.get("lobby_matches") or []) if m.get("bot_side")
                ][:8],
                "reason": "single-weak-evidence",
            })
            continue
        kept.append(e)
    registry = kept
    pruned.extend(quarantined)
    registry.sort(key=lambda e: (-e["bot_games"], -(e.get("own_stacked") or 0), -e["deep_games"]))

    # ---- aggregate across all *involved* (non-pruned) archived histories ----
    # "archived_matches" counts DISTINCT games; the same lobby archived by 10
    # accounts is one game (total_records keeps the raw per-account entries)
    agg_hist = Counter()
    agg_weeks = Counter()
    agg_weeks_stacked = Counter()
    archived_ids_seen = set()
    total_records = 0
    total_stacked = 0
    for e in registry:
        ms = load_json(PLAYERS_DIR / str(e["account_id"]) / "parsed" / "matches.json") or []
        for m in ms:
            if m.get("match_id") in review["matches"]:
                continue  # manually reviewed-out (live page)
            total_records += 1
            if m.get("match_id"):
                archived_ids_seen.add(m["match_id"])
            t = treads_in(m.get("items") or [])
            if t >= 2:
                total_stacked += 1
                if m.get("date"):
                    agg_weeks_stacked[datetime.fromisoformat(m["date"]).astimezone(timezone.utc).strftime("%G-W%V")] += 1
            if m.get("date"):
                agg_weeks[datetime.fromisoformat(m["date"]).astimezone(timezone.utc).strftime("%G-W%V")] += 1
    total_archived = len(archived_ids_seen)

    # ---- bot activity timeline (weekly, from classified bot lobbies) ----
    # Filled from the first bot week through the current week so silent
    # periods (and the present day) stay visible on the axis.
    weeks_bot: dict[str, list[int]] = {}
    for md in matches:
        if not md["bot_sides"] or not md.get("date"):
            continue
        wk = datetime.fromisoformat(md["date"]).astimezone(timezone.utc).strftime("%G-W%V")
        acc = weeks_bot.setdefault(wk, [0, 0])
        acc[0] += 1
        acc[1] += sum(1 for p in md["roster"] if p.get("bot_side"))

    timeline = []
    if weeks_bot:
        first_wk = datetime.strptime(min(weeks_bot) + "-1", "%G-W%V-%u").replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        wk = first_wk
        while wk <= now:
            key = wk.strftime("%G-W%V")
            lobbies, games = weeks_bot.get(key, [0, 0])
            timeline.append({"week": key, "lobbies": lobbies, "games": games, "event": in_event_window(key)})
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
        # mode/region spread across classified bot lobbies (the operation's
        # own footprint — unlike per-player overview stats, which mix in
        # every non-bot game the accounts ever played). Mode and lobby are
        # separate axes in Dota (All Pick is a mode, Ranked is a queue), so
        # modes played in several queues get "Ranked All Pick"-style labels
        # while single-queue modes (there is no ranked Ability Draft) stand
        # alone.
        "modes": merged_modes,
        "regions": [
            {"label": k, "games": v}
            for k, v in Counter(
                (md.get("region") or "Unknown") for md in matches if md.get("bot_sides")
            ).most_common()
        ],
    }

    involved_ids = {e["account_id"] for e in registry}
    archived_ids = {e["account_id"] for e in registry if e.get("scraped")}
    anonymous_bot_slots = sum(
        1 for md in matches for p in md["roster"]
        if p.get("bot_side") and not p.get("account_id")
    )
    for md in matches:
        for p in md["roster"]:
            aid = p["account_id"]
            p["involved"] = aid in involved_ids
            p["archived"] = aid in archived_ids

    campaigns = build_campaigns(matches, {e["account_id"]: e for e in registry}, archived_games)

    # the stacks page resolves its stat counts from this copy at build time;
    # the memberInfo (profile links) needs has_dossier, which is only known
    # after dossiers are built in main() — written there, not here

    return {
        "matches": matches,
        "players": registry,
        "pruned": pruned,
        "stacks": stacks,
        "aggregate": aggregate,
        "campaigns": campaigns,
        "builds": builds_out,
        "totals": {
            "deep_matches": len(matches),
            "bot_lobbies": sum(1 for m in matches if m["bot_sides"]),
            "unique_players": len(registry),
            "involved_players": len(registry),
            "filler_players": fillers_n,
            "farm_players": sum(1 for e in registry if e["farm_games"] >= 2),
            "anonymous_only": sum(1 for e in registry if not e["names"]),
            "anonymous_bot_slots": anonymous_bot_slots,
            "with_opendota": sum(1 for m in matches if m["has_opendota"]),
            "recurring_stacks": sum(1 for g in stacks if g["matches"] >= 2),
            "pruned": len(pruned),
            "quarantined": len(quarantined),
        },
        "quarantined": quarantined,
    }


def build_campaigns(matches: list, registry_by_id: dict, archived_games: dict[int, list]) -> list:
    """Group classified bot lobbies into campaigns: consecutive activity split
    at gaps > 7 days. Per campaign: daily lobby counts, per-account games and
    playtime accrued within the period (verified lobbies + archived
    bot-signature games falling inside the campaign window), and the sorted
    match list."""
    dated = sorted(
        (m for m in matches if m.get("bot_sides") and m.get("date")),
        key=lambda m: m["date"],
    )
    blocks: list[dict] = []
    for m in dated:
        d = m["date"][:10]
        if blocks and (datetime.fromisoformat(d) - datetime.fromisoformat(blocks[-1]["last_day"])).days <= 7:
            blocks[-1]["last_day"] = d
            blocks[-1]["matches"].append(m)
        else:
            blocks.append({"first_day": d, "last_day": d, "matches": [m]})

    MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    out = []
    for i, b in enumerate(blocks, 1):
        games: Counter = Counter()
        lobby_games: Counter = Counter()
        secs: dict[int, float] = {}
        anon = 0
        daily: Counter = Counter()
        daily_games: Counter = Counter()
        match_rows = []
        for m in b["matches"]:
            dur = dur_to_s(m.get("duration")) or 0
            day = m["date"][:10]
            daily[day] += 1
            n_bots = 0
            for p in m["roster"]:
                if not p.get("bot_side"):
                    continue
                n_bots += 1
                daily_games[day] += 1
                aid = p.get("account_id")
                if aid:
                    games[aid] += 1
                    lobby_games[aid] += 1
                    if dur >= BOT_MIN_SECS_FOR_HOURS:
                        secs[aid] = secs.get(aid, 0) + dur
                else:
                    anon += 1
            match_rows.append({
                "match_id": m["match_id"], "date": m["date"], "region": m.get("region"),
                "lobby": m.get("lobby"), "mode": m.get("mode"), "duration": m.get("duration"),
                "winner": m.get("winner"), "radiant_win": m.get("radiant_win"), "n_bots": n_bots,
            })
        # archived bot-signature games of involved accounts inside the
        # campaign window count toward that account's games/hours too
        first, last = b["first_day"], b["last_day"]
        for aid, glist in archived_games.items():
            for g in glist:
                gday = (g.get("date") or "")[:10]
                if first <= gday <= last:
                    games[aid] = games.get(aid, 0) + 1
                    if (g.get("secs") or 0) >= BOT_MIN_SECS_FOR_HOURS:
                        secs[aid] = secs.get(aid, 0) + g["secs"]
        fy, ly = int(first[:4]), int(last[:4])
        fm, lm = int(first[5:7]), int(last[5:7])
        if first == last or (fy == ly and fm == lm):
            label = f"{MONTHS[fm - 1]} {fy}"
        else:
            f_year = f" {fy}" if fy != ly else ""
            label = f"{MONTHS[fm - 1]}{f_year} – {MONTHS[lm - 1]} {ly}"
        # verified = on a bot side in one of this campaign's classified
        # lobbies; games without lobby_games come from archived bot-signature
        # games inside the campaign window
        accounts = sorted(
            (
                {
                    "account_id": aid,
                    "name": (registry_by_id.get(aid, {}).get("names") or [None])[0],
                    "games": g,
                    "lobby_games": min(g, lobby_games.get(aid, 0)),
                    "hours": round(secs.get(aid, 0) / 3600, 1),
                }
                for aid, g in games.items()
            ),
            key=lambda a: (-a["games"], -a["hours"]),
        )
        # fill silent days between first and last activity
        daily_rows = []
        d0 = datetime.fromisoformat(first)
        d1 = datetime.fromisoformat(last)
        cur = d0
        while cur <= d1:
            key = cur.strftime("%Y-%m-%d")
            daily_rows.append({"day": key, "lobbies": daily.get(key, 0), "games": daily_games.get(key, 0)})
            cur += timedelta(days=1)
        out.append({
            "id": i, "label": label, "first_day": first, "last_day": last,
            "lobbies": len(b["matches"]), "bot_games": sum(games.values()) + anon,
            "hours": round(sum(secs.values()) / 3600, 1), "accounts": accounts,
            "anonymous_slots": anon,
            "daily": daily_rows,
            "matches": match_rows,
        })
    return out


def build_review_queue(network: dict, quarantined: list, verdicts: dict,
                       already_reviewed: set[int] | None = None) -> dict:
    """Cases worth a human look, for the internal review page.

    Matches fall into three buckets:
      * structural — classified only by the two-5-stacks rule (spot-check)
      * weak       — classified only by cohort evidence (possible false positive)
      * candidate  — unclassified, but network presence / builds / short game
                     make it a plausible false negative

    Players:
      * quarantined accounts (one weak rule, no archived corroboration)
      * repeat participants in unclassified lobbies who are not involved yet
      * anyone the reviewer already marked (so a verdict can be changed)
    """
    registry = {e["account_id"]: e for e in network["players"]}
    quarantined_by_id = {e["account_id"]: e for e in quarantined}
    verdict_matches = verdicts.get("matches") or {}
    verdict_players = verdicts.get("players") or {}
    already_reviewed = already_reviewed or set()
    known = set(registry)

    def is_suspicious(p: dict, duration) -> bool:
        if p.get("leaver") or p.get("abandoned") or p.get("net_worth_collapsed"):
            return False
        items = p.get("items") or []
        return has_build_evidence(items, duration) and is_bot_build(items)

    match_rows = []
    for md in network["matches"]:
        rules = {r["rule"] for f in (md.get("bot_sides") or {}).values() for r in f["rules"]}
        classified = bool(md.get("bot_sides"))
        saved_verdict = (verdict_matches.get(md["match_id"]) or {}).get("verdict")
        if classified:
            if saved_verdict:
                # keep a decided case in the queue so the verdict can be
                # changed without hand-editing the JSON
                confidence = "decided"
            elif rules == {"full-stack-lobby"}:
                confidence = "structural"
            elif rules <= WEAK_RULES:
                confidence = "weak"
            else:
                # ordinary build-classified lobby: not a review case
                continue
        else:
            confidence = "decided" if saved_verdict else "candidate"

        active = [
            p for p in md["roster"]
            if not p.get("leaver") and not p.get("abandoned") and not p.get("net_worth_collapsed")
        ]
        secs = dur_to_s(md.get("duration")) or 0
        two_stacks = all(full_stack_side(md, fac) for fac in ("radiant", "dire"))
        known_n = sum(1 for p in active if p.get("account_id") in known)
        suspect_n = sum(1 for p in active if is_suspicious(p, md.get("duration")))

        if not classified and not saved_verdict:
            # triage bar for false negatives: repeated network presence, a
            # cluster of pathological builds, or a short full-stack lobby
            if not (
                known_n >= 2
                or suspect_n >= 3
                or (two_stacks and known_n >= 1)
                or (known_n >= 1 and secs and secs < 1200 and suspect_n >= 1)
            ):
                continue

        score = (3 if two_stacks else 0) + min(known_n, 5) + min(suspect_n, 4)
        if secs and secs < 1200:
            score += 2
        if not classified:
            score += 2

        reasons = []
        if two_stacks:
            reasons.append("two complete 5-stacks")
        if known_n:
            reasons.append(f"{known_n} known account{'s' if known_n != 1 else ''}")
        if suspect_n:
            reasons.append(f"{suspect_n} suspicious build{'s' if suspect_n != 1 else ''}")
        if secs and secs < 1200:
            reasons.append(f"short game ({md.get('duration')})")
        if md.get("has_opendota") is False:
            reasons.append("no replay party data")
        if any(p.get("leaver") or p.get("abandoned") for p in md["roster"]):
            reasons.append("leaver in lobby")

        match_rows.append({
            "match_id": md["match_id"],
            "date": md.get("date"),
            "duration": md.get("duration"),
            "secs": secs,
            "mode": md.get("mode"),
            "lobby": md.get("lobby"),
            "region": md.get("region"),
            "winner": md.get("winner"),
            "radiant_win": md.get("radiant_win"),
            "classified": classified,
            "confidence": confidence,
            "rules": sorted(rules),
            "score": score,
            "reasons": reasons,
            "known": known_n,
            "suspicious": suspect_n,
            "has_opendota": bool(md.get("has_opendota")),
            "verdict": (verdict_matches.get(md["match_id"]) or {}).get("verdict"),
            "players": [
                {
                    "account_id": p.get("account_id"),
                    "name": p.get("name"),
                    "faction": p.get("faction"),
                    "hero": p.get("hero"),
                    "party_size": p.get("party_size"),
                    "known": p.get("account_id") in known,
                    "quarantined": p.get("account_id") in quarantined_by_id,
                    "suspicious": is_suspicious(p, md.get("duration")),
                    "leaver": bool(p.get("leaver")),
                    "abandoned": bool(p.get("abandoned")),
                    "items": [i["slug"] for i in (p.get("items") or [])],
                }
                for p in md["roster"]
            ],
        })

    match_rows.sort(key=lambda m: (-m["score"], m.get("date") or ""))

    # ---- player cases ----
    names: dict[int, set] = {}
    appearances: dict[int, dict] = {}
    for md in network["matches"]:
        for p in md["roster"]:
            aid = p.get("account_id")
            if not aid:
                continue
            if p.get("name"):
                names.setdefault(aid, set()).add(p["name"])
            if md.get("bot_sides"):
                continue
            a = appearances.setdefault(aid, {"games": 0, "first": None, "last": None})
            a["games"] += 1
            day = (md.get("date") or "")[:10]
            if day:
                if a["first"] is None or day < a["first"]:
                    a["first"] = day
                if a["last"] is None or day > a["last"]:
                    a["last"] = day

    rows = []
    seen: set[int] = set()

    def player_row(aid: int, reason: str) -> dict | None:
        if aid in seen:
            return None
        # already excluded through the old profile/match buttons: don't ask
        # again unless there is a review-page verdict to change
        if aid in already_reviewed and aid not in verdict_players:
            return None
        seen.add(aid)
        reg = registry.get(aid) or quarantined_by_id.get(aid) or {}
        all_names = set(reg.get("names") or []) | names.get(aid, set())
        a = appearances.get(aid) or {}
        return {
            "account_id": aid,
            "names": sorted(all_names)[:3],
            "reason": reason,
            "rules": sorted(reg.get("rules") or []),
            "lobbies": [
                {
                    "match_id": m.get("match_id"),
                    "date": m.get("date"),
                    "duration": m.get("duration"),
                    "hero": m.get("hero"),
                    "party_size": m.get("party_size"),
                }
                for m in (reg.get("lobby_matches") or [])
                if m.get("bot_side")
            ][:8],
            "queue_games": a.get("games") or 0,
            "first": a.get("first"),
            "last": a.get("last"),
            "bot_games": reg.get("bot_games") or 0,
            "bot_hours": reg.get("bot_hours") or 0,
            "quarantined": aid in quarantined_by_id,
            "involved": aid in registry,
            "verdict": (verdict_players.get(aid) or {}).get("verdict"),
        }

    for e in quarantined:
        row = player_row(e["account_id"], "single weak rule, no archived corroboration")
        if row:
            rows.append(row)
    for aid, a in appearances.items():
        if aid in known or aid in quarantined_by_id:
            continue
        if a["games"] >= 2:
            row = player_row(aid, f"repeat participant in {a['games']} unclassified lobbies")
            if row:
                rows.append(row)
    for aid, v in verdict_players.items():
        row = player_row(aid, "reviewed earlier")
        if row:
            row["verdict"] = v.get("verdict")
            rows.append(row)

    rows.sort(key=lambda r: (-(r["queue_games"]), -(r["bot_games"]), r["account_id"]))

    # hero display name -> icon filename for the review page (Dotabuff's
    # filenames are not always the naive slug: "Nature's Prophet" is
    # natures-prophet.jpg, "Queen of Pain" is queenofpain.jpg)
    hero_slugs = {}
    hero_dir = ROOT / "site" / "public" / "assets" / "heroes"
    if hero_dir.is_dir():
        for f in hero_dir.glob("*.jpg"):
            hero_slugs[re.sub(r"[^a-z0-9]+", "", f.stem.lower())] = f.stem

    return {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "heroSlugs": hero_slugs,
        "matches": match_rows,
        "players": rows,
        "counts": {
            "matches": len(match_rows),
            "players": len(rows),
            "structural": sum(1 for m in match_rows if m["confidence"] == "structural"),
            "weak": sum(1 for m in match_rows if m["confidence"] == "weak"),
            "candidates": sum(1 for m in match_rows if m["confidence"] == "candidate"),
        },
    }


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    review = load_review()
    verdicts = load_verdicts()
    network = build_network(verdicts)
    pruned_ids = {p["account_id"] for p in network["pruned"]}
    players = build_players({m["match_id"]: m for m in network["matches"]}, exclude=pruned_ids | review["players"],
                            review_matches=review["matches"])
    dossier_ids = {p["account_id"] for p in players}
    # rank distribution across involved accounts with public profiles
    # (private-profile accounts have no dossier and can't be ranked)
    MEDALS = ["Herald", "Guardian", "Crusader", "Archon", "Legend", "Ancient", "Divine", "Immortal"]
    rank_names = Counter()
    for p in players:
        raw = ((p.get("overview") or {}).get("rank") or "").strip()
        medal = next((m for m in MEDALS if raw.startswith(m)), None)
        rank_names[medal or "Uncalibrated"] += 1
    network["aggregate"]["ranks"] = [
        {"label": k, "accounts": rank_names[k]}
        for k in ["Uncalibrated"] + MEDALS if rank_names[k]
    ] + [
        {"label": k, "accounts": v}
        for k, v in sorted(rank_names.items()) if k not in MEDALS + ["Uncalibrated"]
    ]
    reg_by_id = {e["account_id"]: e for e in network["players"]}
    for d in players:
        e = reg_by_id.get(d["account_id"]) or {}
        d["stats"]["bot_games"] = e.get("bot_games") or 0
        # slim per-dossier rows for the client-side matches table
        lobby_extra = [
            {**m, "scraped": True}  # verified lobby games are deep-scraped
            for m in (e.get("lobby_matches") or [])
            if m.get("bot_side") and m["match_id"] not in {a["match_id"] for a in d["matches"]}
        ]
        rows = sorted([*d["matches"], *lobby_extra], key=lambda m: (m.get("date") or ""))
        write_payload(PUB / "players" / f"{d['account_id']}.json.gz", {"rows": rows})
        d["stats"]["build_histogram"] = e.get("build_histogram") or {"rows": [], "others": 0, "unique": 0, "total": 0}
        d["playtime"]["bot_hours"] = e.get("bot_hours") or 0
        # heroes played = archive heroes + heroes seen in verified lobby games
        seen_heroes = {h["hero"] for h in d["stats"]["heroes"]}
        for m in e.get("lobby_matches") or []:
            h = m.get("hero")
            if h and h not in seen_heroes:
                d["stats"]["heroes"].append({"hero": h, "games": 0, "wins": 0})
                seen_heroes.add(h)
        # Dotabuff placeholders private profiles as "Player <id>" — prefer the
        # real name recovered from match rosters
        ov_name = (d.get("overview") or {}).get("name")
        roster_names = e.get("names") or []
        if roster_names and (not ov_name or re.fullmatch(r"Player \d+", ov_name)):
            d["overview"]["name"] = roster_names[0]
    # slim cards for the players tab (client-side pagination) — AFTER the
    # merge loop so bot_games/heroes/name overrides are reflected
    cards = []
    for d in players:
        r = reg_by_id.get(d["account_id"]) or {}
        lobby_extra_n = sum(
            1 for m in (r.get("lobby_matches") or [])
            if m.get("bot_side") and m["match_id"] not in {a["match_id"] for a in d["matches"]}
        )
        o = d.get("overview") or {}
        cards.append({
            "id": d["account_id"],
            "name": o.get("name") or str(d["account_id"]),
            "rank": o.get("rank") if o.get("rank") not in (None, "Not Calibrated") else None,
            "matches": len(d["matches"]) + lobby_extra_n,
            "botGames": d["stats"].get("bot_games") or 0,
            "winrate": o.get("win_rate") if o.get("win_rate") is not None else None,
            "heroes": len(d["stats"].get("heroes") or []),
            "first": (d["stats"].get("first_match") or "")[:10] or None,
            "last": (d["stats"].get("last_match") or "")[:10] or None,
            "fromLobby": len(d["matches"]) == 0 and lobby_extra_n > 0,
            "deep": r.get("deep_games") or 0,
        })
    cards.sort(key=lambda c: (-c["botGames"], -c["matches"]))
    write_payload(PUB / "player_cards.json.gz", {"cards": cards})
    print(f"player_cards.json: {len(cards)} cards")
    (OUT / "players.json").write_text(json.dumps(players, ensure_ascii=False))
    print(f"players.json: {len(players)} dossier(s) ({len(pruned_ids)} pruned)")
    for e in network["players"]:
        e["has_dossier"] = e["account_id"] in dossier_ids
    for md in network["matches"]:
        for p in md["roster"]:
            p["dossier"] = p["account_id"] in dossier_ids

    # stacks.json with memberInfo — written here so has_dossier (profile
    # links on the stacks page) is populated
    stacks = network["stacks"]
    stacks_payload = {
        "stacks": stacks,
        "totals": network["totals"],
        "stats": {"recurring": sum(1 for g in stacks if g["matches"] >= 2), "singles": sum(1 for g in stacks if g["matches"] == 1)},
        "memberInfo": {str(e["account_id"]): {"name": (e.get("names") or [None])[0], "dossier": e["has_dossier"]} for e in network["players"]},
    }
    write_payload(PUB / "stacks.json.gz", stacks_payload)
    # the stacks page resolves its stat counts from this copy at build time —
    # totals/stats only, so the full payload stays client-fetched instead of
    # baked into the bundle
    (OUT / "stacks.json").write_text(json.dumps({
        "totals": stacks_payload["totals"],
        "stats": stacks_payload["stats"],
    }, ensure_ascii=False))

    # ---- 100-hour ranked-requirement test (across archived farmers) ----
    unlockers = [p["playtime"] for p in players if (p.get("playtime") or {}).get("crossed_100h_at")]
    farmers = [p["playtime"] for p in players if (p.get("playtime") or {}).get("total_tread_games")]
    end_delays = sorted(pt["days_from_100h_to_campaign_end"] for pt in unlockers if pt.get("days_from_100h_to_campaign_end") is not None)
    main_hours = sorted(pt.get("main_block_hours") or 0 for pt in farmers)
    network["aggregate"]["playtime"] = {
        "farmers_analysed": len(farmers),
        "crossed_100h": len(unlockers),
        "ceased_after_100h": sum(1 for pt in unlockers if (pt.get("days_from_100h_to_campaign_end") or 999) <= 7),
        "median_campaign_end_delay": round(statistics.median(end_delays), 1) if end_delays else None,
        "median_main_block_hours": round(statistics.median(main_hours), 1) if main_hours else None,
        "max_main_block_hours": max(main_hours) if main_hours else None,
        "players_with_outliers": sum(1 for pt in farmers if pt.get("outlier_games")),
        "outlier_games_total": sum(pt.get("outlier_games") or 0 for pt in farmers),
    }

    campaigns = network.pop("campaigns")
    builds = network.pop("builds")
    (OUT / "network.json").write_text(json.dumps(network, ensure_ascii=False))
    t = network["totals"]
    print(f"network.json: {t['deep_matches']} matches, {t['unique_players']} players, {t['farm_players']} farm players")

    (OUT / "campaigns.json").write_text(json.dumps({"campaigns": campaigns}, ensure_ascii=False))
    print(f"campaigns.json: {len(campaigns)} campaign(s)")

    write_payload(PUB / "campaigns.json.gz", {"campaigns": campaigns})
    (OUT / "builds.json").write_text(json.dumps({"builds": builds}, ensure_ascii=False))
    write_payload(PUB / "builds.json.gz", {"builds": builds})
    print(f"builds.json: {len(builds)} build(s)")

    # involved set for the scraper: bot-side participation is defined here
    # (post-classification), so the sweep can archive every involved account
    # that has no profile yet — including private ones whose archive yields
    # nothing but the overview needed to initialize their dossier.
    (ROOT / "data" / "network" / "involved.json").write_text(json.dumps({
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "accounts": sorted(e["account_id"] for e in network["players"]),
    }, ensure_ascii=False))
    print(f"involved.json: {len(network['players'])} accounts")

    # quarantined accounts: too-weak evidence to list (see build_network) —
    # kept as a separate reviewable file, lobbies stay classified
    quarantined = network.pop("quarantined")
    (ROOT / "data" / "network" / "quarantined.json").write_text(json.dumps({
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "accounts": quarantined,
    }, ensure_ascii=False))
    print(f"quarantined.json: {len(quarantined)} accounts")

    # internal review page: low-confidence matches and players, with the
    # reviewer's verdicts merged in for display
    review_queue = build_review_queue(
        network, quarantined, verdicts,
        set(load_exclusions()) | review["players"],
    )
    (ROOT / "data" / "network" / "review_queue.json").write_text(
        json.dumps(review_queue, ensure_ascii=False)
    )
    print(f"review_queue.json: {review_queue['counts']}")

    (OUT / "meta.json").write_text(json.dumps({
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }))
    print("meta.json written")


if __name__ == "__main__":
    main()
