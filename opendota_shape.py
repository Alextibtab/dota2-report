"""OpenDota JSON -> the shapes the Dotabuff parsers produce.

OpenDota already serves, as JSON, most of what the Dotabuff HTML scrape
collects: all ten final inventories, levels, net worth, party sizes and
leaver flags for a match, and a whole match history in one call. These
converters let either source feed the same pipeline.

The item, hero, region and mode names follow Dotabuff's spelling, so builds
compare equal whichever source a record came from. Checked against 5,997
matches held from both sources: 99.9% of final inventories convert
identically (the remainder are the upgraded-item spellings handled below).
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

CONSTANTS_DIR = Path(__file__).parent / "data" / "constants"
CONSTANT_NAMES = ("items", "heroes", "region", "game_mode", "lobby_type", "cluster")

# OpenDota ids -> Dotabuff labels. Only the pairs observed in matches held
# from both sources are listed; anything else falls back to OpenDota's own
# name for the id.
LOBBY = {0: "Normal", 4: "Bot", 7: "Ranked"}
MODE = {
    1: "All Pick", 2: "Captains Mode", 3: "Random Draft", 4: "Single Draft",
    18: "Ability Draft", 22: "All Pick", 23: "Turbo",
}
# several server clusters are "China" on Dotabuff
REGION = {
    1: "US West", 2: "US East", 3: "Europe", 5: "SE Asia", 6: "Dubai", 7: "Australia",
    8: "Russia", 9: "Europe East", 11: "South Africa", 13: "China", 14: "Chile", 15: "Peru", 17: "China",
    18: "China", 19: "South Korea", 20: "China", 25: "China",
}
# heroes Dotabuff spells differently from OpenDota's localized_name
HERO_NAME = {"Outworld Devourer": "Outworld Destroyer", "Ring Master": "Ringmaster"}


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower().replace("'", "")).strip("-")


class Constants:
    """Item and hero id tables from OpenDota's /constants endpoints, cached in
    data/constants/. `fetch` is called with an API path for any table that is
    not on disk yet (scraper.od_fetch)."""

    def __init__(self, fetch=None, directory: Path = CONSTANTS_DIR):
        tables = {}
        for name in CONSTANT_NAMES:
            f = directory / f"{name}.json"
            if not f.exists():
                if fetch is None:
                    raise FileNotFoundError(f"{f} is missing; run `python3 scraper.py constants`")
                data = fetch(f"/constants/{name}")
                if not data:
                    raise RuntimeError(f"could not download OpenDota constants/{name}")
                directory.mkdir(parents=True, exist_ok=True)
                f.write_text(json.dumps(data))
            tables[name] = json.loads(f.read_text())
        self.items = {}
        for key, v in tables["items"].items():
            self.items[v["id"]] = (self._item_slug(key, v, tables["items"]), v.get("dname") or key)
        self.heroes = {
            int(k): HERO_NAME.get(v["localized_name"], v["localized_name"])
            for k, v in tables["heroes"].items()
        }
        self.regions = {int(k): v.title() for k, v in tables["region"].items()}
        # server cluster -> region id (match histories carry only the cluster)
        self.clusters = {int(k): int(v) for k, v in tables["cluster"].items()}
        self.modes = {int(k): self._label(v["name"], "game_mode_") for k, v in tables["game_mode"].items()}
        self.lobbies = {int(k): self._label(v["name"], "lobby_type_") for k, v in tables["lobby_type"].items()}

    @staticmethod
    def _label(name: str, prefix: str) -> str:
        return name.removeprefix(prefix).replace("_", " ").title()

    @staticmethod
    def _item_slug(key: str, v: dict, table: dict) -> str:
        if key.startswith("recipe_"):
            base = table.get(key[7:]) or {}
            return "recipe-" + slugify(base.get("dname") or key[7:])
        # Dotabuff names upgraded items by level: dagon-level-5
        m = re.fullmatch(r"dagon_(\d)", key)
        if m:
            return f"dagon-level-{m.group(1)}"
        return slugify(v["dname"]) if v.get("dname") else key.replace("_", "-")

    def item(self, item_id: int | None, slot: str | None = None) -> dict | None:
        if not item_id:
            return None
        slug, name = self.items.get(item_id, (f"unknown-{item_id}", f"Item {item_id}"))
        out = {"slug": slug, "item": name}
        if slot:
            out["slot"] = slot
        return out

    def region(self, region_id: int | None) -> str:
        return REGION.get(region_id) or self.regions.get(region_id) or "Unknown"

    def lobby(self, lobby_type: int | None) -> str:
        return LOBBY.get(lobby_type) or self.lobbies.get(lobby_type) or "Unknown"

    def mode(self, game_mode: int | None) -> str:
        return MODE.get(game_mode) or self.modes.get(game_mode) or "Unknown"


def clock(secs: int | None) -> str | None:
    """Seconds -> Dotabuff's duration text ('41:07', '1:02:13')."""
    if secs is None:
        return None
    if secs < 3600:
        return f"{secs // 60:02d}:{secs % 60:02d}"
    return f"{secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d}"


def gold(v: int | None) -> str:
    """Net worth the way Dotabuff prints it ('11.5k', '156', '-')."""
    if v is None:
        return "-"
    return f"{v / 1000:.1f}k" if v >= 1000 else str(v)


def iso(ts: int | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def _stat(v: int | None) -> str:
    return "-" if not v else str(v)


def match_from_opendota(od: dict, const: Constants) -> dict | None:
    """An OpenDota /matches/<id> document as a parsed Dotabuff match page."""
    players = od.get("players") or []
    if len(players) != 10 or od.get("radiant_win") is None:
        return None
    out = {
        "players": [],
        "winner": "Radiant Victory" if od["radiant_win"] else "Dire Victory",
        "lobby": const.lobby(od.get("lobby_type")),
        "mode": const.mode(od.get("game_mode")),
        "region": const.region(od.get("region")),
        "duration": clock(od.get("duration")),
        "date": iso(od.get("start_time")),
        "match_id": od["match_id"],
        "source": "opendota",
    }
    counters = {"radiant": 0, "dire": 0}
    for op in sorted(players, key=lambda p: p.get("player_slot") or 0):
        faction = "radiant" if (op.get("player_slot") or 0) < 128 else "dire"
        items = [const.item(op.get(f"item_{k}"), "active") for k in range(6)]
        items += [const.item(op.get(f"backpack_{k}"), "backpack") for k in range(3)]
        items.append(const.item(op.get("item_neutral"), "neutral"))
        items = [i for i in items if i]
        aid = op.get("account_id")
        out["players"].append({
            "team": faction,
            "faction": faction,
            "slot_index": counters[faction],
            "account_id": aid,
            "anonymous": aid is None,
            "hero": const.heroes.get(op.get("hero_id")),
            "name": op.get("personaname"),
            "level": op.get("level"),
            # leaver_status 0 = stayed, 1 = disconnected and came back
            "abandoned": (op.get("leaver_status") or 0) >= 2,
            "kills": _stat(op.get("kills")),
            "deaths": _stat(op.get("deaths")),
            "assists": _stat(op.get("assists")),
            "net_worth": gold(op.get("net_worth")),
            "last_hits": _stat(op.get("last_hits")),
            "denies": _stat(op.get("denies")),
            "gpm": _stat(op.get("gold_per_min")),
            "xpm": _stat(op.get("xp_per_min")),
            "items": items,
            "treads": sum(1 for i in items if i["slug"] == "power-treads"),
        })
        counters[faction] += 1
    return out


# Columns to ask /players/<id>/matches for. Naming any column replaces the
# endpoint's default set, so every field the archive needs is listed.
HISTORY_PROJECT = (
    "hero_id", "start_time", "duration", "game_mode", "lobby_type", "kills", "deaths", "assists",
    "party_size", "leaver_status", "cluster",
    "item_0", "item_1", "item_2", "item_3", "item_4", "item_5",
)


def history_path(account_id: int) -> str:
    """API path for an account's whole match history (every mode and queue)."""
    cols = "".join(f"&project={c}" for c in HISTORY_PROJECT)
    return f"/players/{account_id}/matches?significant=0{cols}"


def archive_rows_from_opendota(rows: list, const: Constants) -> list:
    """/players/<id>/matches rows as a parsed Dotabuff match list."""
    out = []
    for r in rows:
        if r.get("match_id") is None:
            continue
        radiant = (r.get("player_slot") or 0) < 128
        won = None if r.get("radiant_win") is None else (radiant == bool(r["radiant_win"]))
        row = {
            "hero": const.heroes.get(r.get("hero_id")),
            "match_id": r["match_id"],
            "result": None if won is None else ("win" if won else "loss"),
            "date": iso(r.get("start_time")),
            "lobby": const.lobby(r.get("lobby_type")),
            "mode": const.mode(r.get("game_mode")),
            "duration": clock(r.get("duration")),
            "kills": r.get("kills") or 0,
            "deaths": r.get("deaths") or 0,
            "assists": r.get("assists") or 0,
            "items": [i for i in (const.item(r.get(f"item_{k}")) for k in range(6)) if i],
            "source": "opendota",
        }
        if (r.get("party_size") or 0) > 1:
            row["party_size"] = r["party_size"]
        if r.get("cluster") in const.clusters:
            row["region"] = const.region(const.clusters[r["cluster"]])
        out.append(row)
    return out


MEDALS = ["Herald", "Guardian", "Crusader", "Archon", "Legend", "Ancient", "Divine", "Immortal"]
ROMAN = ["I", "II", "III", "IV", "V"]


def rank_name(rank_tier: int | None) -> str | None:
    """OpenDota rank_tier (tens = medal, ones = stars) as Dotabuff prints it:
    55 -> 'Legend V', 80 -> 'Immortal'."""
    if not rank_tier:
        return None
    medal, stars = divmod(int(rank_tier), 10)
    if not 1 <= medal <= 8:
        return None
    if medal == 8 or not 1 <= stars <= 5:
        return MEDALS[medal - 1]
    return f"{MEDALS[medal - 1]} {ROMAN[stars - 1]}"


def _tally(rows: list, key: str, category: str) -> list:
    """Lifetime table in the shape of Dotabuff's overview stats."""
    groups: dict[str, list] = {}
    for r in rows:
        if r.get(key):
            groups.setdefault(r[key], []).append(r)
    out = []
    for label, games in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        decided = [g for g in games if g.get("result")]
        wins = sum(1 for g in decided if g["result"] == "win")
        out.append({
            "category": category, "label": label, "matches": len(games),
            "win_rate": round(100 * wins / len(decided), 2) if decided else None,
        })
    return out


def overview_from_opendota(account_id: int, profile: dict | None, rows: list) -> dict:
    """A parsed Dotabuff overview built from OpenDota: the /players/<id>
    profile for name, avatar and rank, and the converted match history for
    the record and the by-region / by-mode / by-queue tables."""
    p = (profile or {}).get("profile") or {}
    decided = [r for r in rows if r.get("result")]
    wins = sum(1 for r in decided if r["result"] == "win")
    dates = sorted(r["date"] for r in rows if r.get("date"))
    return {
        "name": p.get("personaname") or "",
        "avatar_url": p.get("avatarfull"),
        "aliases": [],
        "stats": _tally(rows, "lobby", "lobby") + _tally(rows, "mode", "mode") + _tally(rows, "region", "region"),
        "last_match": dates[-1] if dates else None,
        "wins": wins if decided else None,
        "losses": len(decided) - wins if decided else None,
        "win_rate": round(100 * wins / len(decided), 2) if decided else None,
        "rank": rank_name((profile or {}).get("rank_tier")),
        "stats_recorded": len(rows),
        "account_id": account_id,
        "source": "opendota",
    }
