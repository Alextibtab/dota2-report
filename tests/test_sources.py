"""Dotabuff parsers and the OpenDota converters.

The parser checks run against raw match pages under data/ (extracted from
data/archive/, not in the repository), so they are skipped when there are
none.
"""
import json
import unittest
from pathlib import Path

from dotabuff.parse import page_access, parse_match_page
from opendota_shape import (
    Constants, archive_rows_from_opendota, clock, gold, history_path, match_from_opendota,
    overview_from_opendota, rank_name, slugify,
)

ROOT = Path(__file__).parent.parent
MATCHES = ROOT / "data" / "matches"
CONSTANTS = ROOT / "data" / "constants"


class Helpers(unittest.TestCase):
    def test_formatting_matches_dotabuff(self):
        self.assertEqual(clock(2467), "41:07")
        self.assertEqual(clock(3723), "1:02:03")
        self.assertEqual(gold(11540), "11.5k")
        self.assertEqual(gold(156), "156")
        self.assertEqual(gold(None), "-")
        self.assertEqual(slugify("Aghanim's Scepter"), "aghanims-scepter")

    def test_history_request_names_every_column_it_needs(self):
        # naming any column replaces the endpoint's defaults
        path = history_path(42)
        for col in ("hero_id", "start_time", "duration", "game_mode", "lobby_type", "kills", "item_5"):
            self.assertIn(f"project={col}", path)
        self.assertIn("significant=0", path)

    def test_rank_names_match_dotabuff(self):
        self.assertEqual(rank_name(55), "Legend V")
        self.assertEqual(rank_name(11), "Herald I")
        self.assertEqual(rank_name(80), "Immortal")
        self.assertIsNone(rank_name(None))
        self.assertIsNone(rank_name(0))

    def test_overview_built_from_a_history(self):
        rows = [
            {"result": "win", "lobby": "Ranked", "mode": "All Pick", "region": "Russia", "date": "2026-05-01T10:00:00+00:00"},
            {"result": "loss", "lobby": "Ranked", "mode": "All Pick", "region": "Russia", "date": "2026-05-02T10:00:00+00:00"},
            {"result": "loss", "lobby": "Normal", "mode": "Turbo", "region": "Europe", "date": "2026-05-03T10:00:00+00:00"},
        ]
        ov = overview_from_opendota(7, {"profile": {"personaname": "someone"}, "rank_tier": 23}, rows)
        self.assertEqual((ov["name"], ov["rank"], ov["wins"], ov["losses"]), ("someone", "Guardian III", 1, 2))
        self.assertEqual(ov["last_match"], "2026-05-03T10:00:00+00:00")
        russia = next(x for x in ov["stats"] if x["category"] == "region" and x["label"] == "Russia")
        self.assertEqual((russia["matches"], russia["win_rate"]), (2, 50.0))
        # a profile that exposes nothing still makes a valid overview
        empty = overview_from_opendota(7, None, [])
        self.assertEqual((empty["name"], empty["wins"], empty["stats"]), ("", None, []))

    def test_page_access(self):
        self.assertEqual(page_access('<i title="This profile is private" class="fa fa-lock">'), "private")
        self.assertEqual(page_access('<div data-user-type="0" data-user-id="105215335"></div>'), "signed-in")
        self.assertEqual(page_access("<html><body>Sign in</body></html>"), "signed-out")


@unittest.skipUnless((CONSTANTS / "items.json").exists(), "OpenDota constants not downloaded")
class OpenDotaShape(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.const = Constants()

    def test_item_spelling_follows_dotabuff(self):
        slugs = {slug for slug, _ in self.const.items.values()}
        for slug in ("power-treads", "boots-of-speed", "blink-dagger", "dagon-level-5", "drum-of-endurance"):
            self.assertIn(slug, slugs)

    def test_history_rows(self):
        rows = [{
            "match_id": 1, "player_slot": 130, "radiant_win": True, "hero_id": 1, "start_time": 1764513962,
            "duration": 930, "game_mode": 22, "lobby_type": 7, "kills": 0, "deaths": 2, "assists": 1,
            "party_size": 5, "item_0": 63, "item_1": 63, "item_2": 0,
        }]
        (row,) = archive_rows_from_opendota(rows, self.const)
        self.assertEqual(row["result"], "loss")   # dire slot, radiant won
        self.assertEqual((row["lobby"], row["mode"], row["duration"]), ("Ranked", "All Pick", "15:30"))
        self.assertEqual([i["slug"] for i in row["items"]], ["power-treads", "power-treads"])
        self.assertEqual(row["party_size"], 5)
        self.assertEqual(row["hero"], "Anti-Mage")

    @unittest.skipUnless(MATCHES.is_dir(), "no scraped matches on disk")
    def test_conversion_agrees_with_the_dotabuff_scrape(self):
        """Matches held from both sources must classify the same either way."""
        checked = 0
        for odf in sorted(MATCHES.glob("*.opendota.json"))[:400]:
            dbf = odf.with_name(odf.name.replace(".opendota.json", ".json"))
            if not dbf.exists():
                continue
            scraped = json.loads(dbf.read_text())
            if scraped.get("source") != "dotabuff" or len(scraped.get("players") or []) != 10:
                continue
            conv = match_from_opendota(json.loads(odf.read_text()), self.const)
            if conv is None:
                continue
            checked += 1
            self.assertEqual((conv["winner"], conv["duration"]), (scraped["winner"], scraped["duration"]), odf.name)
            for a, b in zip(conv["players"], scraped["players"]):
                self.assertEqual((a["faction"], a["hero"], a["level"]), (b["faction"], b["hero"], b.get("level")), odf.name)
        self.assertGreater(checked, 50)


@unittest.skipUnless(any(MATCHES.glob("*.html")) if MATCHES.is_dir() else False, "no raw match pages on disk")
class ParserRegression(unittest.TestCase):
    def test_match_pages_still_parse_to_the_stored_record(self):
        """A parser change that alters stored records must be deliberate
        (then run `python3 scraper.py reparse`)."""
        checked = 0
        for raw in sorted(MATCHES.glob("*.html"))[:150]:
            stored_file = raw.with_suffix(".json")
            if not stored_file.exists():
                continue
            stored = json.loads(stored_file.read_text())
            if stored.get("source") != "dotabuff":
                continue
            parsed = parse_match_page(raw.read_text())
            parsed["match_id"] = int(raw.stem)
            parsed["source"] = "dotabuff"
            self.assertEqual(parsed, stored, raw.name)
            checked += 1
        self.assertGreater(checked, 0)


class DotabuffRosterMerge(unittest.TestCase):
    """build_data.read_match with the roster kept by `scraper.py fill-anonymous`."""

    @staticmethod
    def record():
        md = {"match_id": 1, "players": [
            {"faction": "radiant", "slot_index": 0, "account_id": 11, "name": "a", "items": []},
            {"faction": "radiant", "slot_index": 1, "account_id": None, "name": None, "anonymous": True, "items": []},
            {"faction": "dire", "slot_index": 1, "account_id": None, "name": None, "anonymous": True, "items": []},
        ]}
        od = {"players": [
            {"player_slot": 0, "account_id": 11}, {"player_slot": 1, "account_id": None},
            {"player_slot": 129, "account_id": 33, "personaname": "from opendota"},
        ]}
        db = {"match_id": 1, "players": [
            {"faction": "radiant", "slot_index": 0, "account_id": 99, "name": "ignored"},
            {"faction": "radiant", "slot_index": 1, "account_id": 22, "name": "from dotabuff"},
            {"faction": "dire", "slot_index": 1, "account_id": 44, "name": "also ignored"},
        ]}
        return md, od, db

    def test_dotabuff_names_only_players_still_anonymous(self):
        import build_data as bd
        md, od, db = self.record()
        roster = bd.read_match(md, od, db)["roster"]
        self.assertEqual([p["account_id"] for p in roster], [11, 22, 33])
        self.assertEqual(roster[1]["name"], "from dotabuff")
        self.assertEqual(roster[2]["name"], "from opendota")

    def test_without_a_dotabuff_roster_nothing_changes(self):
        import build_data as bd
        md, od, _ = self.record()
        self.assertEqual([p["account_id"] for p in bd.read_match(md, od)["roster"]], [11, None, 33])
        self.assertEqual([p["account_id"] for p in bd.read_match(md, od, {"players": []})["roster"]], [11, None, 33])


if __name__ == "__main__":
    unittest.main()
