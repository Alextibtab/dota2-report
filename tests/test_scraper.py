"""Scrape targeting and the OpenDota call budget (scraper.py). No network."""
import json
import tempfile
import unittest
from pathlib import Path

import scraper

TREADS = [{"slug": "power-treads"}] * 6
NORMAL = [{"slug": "phase-boots"}, {"slug": "black-king-bar"}, {"slug": "daedalus"}]
EARLY = [{"slug": "boots-of-speed"}, {"slug": "magic-wand"}, {"slug": "bracer"}]


def game(mid, duration="41:00", lobby="Normal", result="win", items=NORMAL, party=None, day=1):
    return {"match_id": mid, "duration": duration, "lobby": lobby, "result": result, "items": items,
            "party_size": party, "date": f"2026-05-{day:02d}T10:00:00+00:00"}


class Targets(unittest.TestCase):
    def test_strong_builds_are_targets_but_early_game_items_are_not(self):
        history = [game(1, items=TREADS), game(2, items=EARLY, duration="12:00"), game(3)]
        self.assertEqual([m["match_id"] for m in scraper.harvest_targets(history)], [1])

    def test_thrown_games_only_for_an_account_that_loses_them_all(self):
        throws = [game(i, "15:30", "Ranked", "loss", day=1 + i % 28) for i in range(1, 41)]
        self.assertEqual(len(scraper.thrown_games(throws)), 40)
        # an ordinary record in short ranked games: not a thrower
        mixed = [game(i, "15:30", "Ranked", "win" if i % 2 else "loss") for i in range(1, 41)]
        self.assertEqual(scraper.thrown_games(mixed), [])

    def test_fifteen_minute_games_need_the_habit(self):
        habit = [game(i, "15:20", party=5) for i in range(1, 41)] + [game(100 + i, "38:00", party=5) for i in range(40)]
        self.assertEqual(len(scraper.fifteen_minute_games(habit)), 40)
        rare = [game(i, "15:20", party=5) for i in range(1, 5)] + [game(100 + i, "38:00", party=5) for i in range(300)]
        self.assertEqual(scraper.fifteen_minute_games(rare), [])

    def test_newest_first_and_capped_per_kind(self):
        throws = [game(i, "15:30", "Ranked", "loss", day=1 + i % 28) for i in range(1, 101)]
        picked = scraper.harvest_targets(throws, per_kind=10)
        self.assertEqual(len(picked), 10)
        self.assertEqual(picked[0]["date"], max(m["date"] for m in throws))


BRACERS = [{"slug": "bracer"}] * 4
BOOTS = [{"slug": "arcane-boots"}, {"slug": "power-treads"}]


class BuildsFocusTargets(unittest.TestCase):
    KNOWN = {("bracer", "bracer", "bracer", "bracer")}

    def test_tiers(self):
        self.assertEqual(scraper.matching_tier(game(1, items=TREADS), self.KNOWN), 2)
        self.assertEqual(scraper.matching_tier(game(2, items=BOOTS), self.KNOWN), 2)      # nothing but boots
        self.assertEqual(scraper.matching_tier(game(3, items=BRACERS), self.KNOWN), 1)    # seen matching elsewhere
        self.assertEqual(scraper.matching_tier(game(4, items=BRACERS), set()), 0)
        self.assertEqual(scraper.matching_tier(game(5), self.KNOWN), 0)
        self.assertEqual(scraper.matching_tier(game(6, items=TREADS, lobby="Bot"), self.KNOWN), 0)
        self.assertEqual(scraper.matching_tier(game(7, items=TREADS, duration="03:00"), self.KNOWN), 0)

    def test_short_game_signatures_are_no_longer_targets(self):
        throws = [game(i, "15:30", "Ranked", "loss", day=1 + i % 28) for i in range(1, 41)]
        self.assertEqual(len(scraper.harvest_targets(throws)), 40)
        self.assertEqual(scraper.harvest_targets(throws, builds=self.KNOWN), [])

    def test_likeliest_first_then_newest_and_capped(self):
        history = [game(1, items=BRACERS, day=20), game(2, items=TREADS, day=3), game(3, items=TREADS, day=9), game(4)]
        self.assertEqual([m["match_id"] for m in scraper.harvest_targets(history, builds=self.KNOWN)], [3, 2, 1])
        many = [game(i, items=TREADS, day=1 + i % 28) for i in range(1, 50)]
        self.assertEqual(len(scraper.harvest_targets(many, per_kind=5, builds=self.KNOWN)), 15)


class SteamProfiles(unittest.TestCase):
    XML = ("<profile><steamID64>76561198000000001</steamID64><steamID><![CDATA[ New Name ]]></steamID>"
           "<avatarFull><![CDATA[https://avatars.example/abc_full.jpg]]></avatarFull></profile>")

    def test_name_and_avatar(self):
        self.assertEqual(scraper.parse_steam_profile(self.XML),
                         {"name": "New Name", "avatar": "https://avatars.example/abc_full.jpg"})

    def test_default_silhouette_is_no_avatar(self):
        xml = self.XML.replace("abc_full", scraper.STEAM_DEFAULT_AVATAR + "_full")
        self.assertEqual(scraper.parse_steam_profile(xml)["avatar"], "")

    def test_not_a_profile(self):
        self.assertEqual(scraper.parse_steam_profile(
            "<response><error><![CDATA[The specified profile could not be found.]]></error></response>"), {})


class Budget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (scraper.PROGRESS_DIR, scraper.OD_CALLS_FILE, dict(scraper._od_budget))
        scraper.PROGRESS_DIR = Path(self.tmp.name)
        scraper.OD_CALLS_FILE = Path(self.tmp.name) / "calls.json"

    def tearDown(self):
        scraper.PROGRESS_DIR, scraper.OD_CALLS_FILE, budget = self.saved
        scraper._od_budget.update(budget)
        self.tmp.cleanup()

    def test_total_budget_stops_the_run(self):
        scraper.set_od_budget(None, 3)
        scraper._od_count()
        scraper._od_count(2)
        with self.assertRaises(scraper.BudgetExhausted) as ctx:
            scraper._od_count()
        self.assertEqual(ctx.exception.scope, "total")
        self.assertEqual(scraper.od_calls_today(), 3)

    def test_daily_budget_counts_calls_from_other_runs_too(self):
        scraper.set_od_budget(5, None)
        scraper._od_count(4)
        scraper.set_od_budget(5, None)   # a second process starting from zero
        with self.assertRaises(scraper.BudgetExhausted) as ctx:
            scraper._od_count(2)
        self.assertEqual(ctx.exception.scope, "daily")
        self.assertEqual(json.loads(scraper.OD_CALLS_FILE.read_text()).popitem()[1], 4)

    def test_total_budget_with_since_counts_other_commands(self):
        day = scraper.datetime.now(scraper.timezone.utc).date().isoformat()
        scraper.OD_CALLS_FILE.write_text(json.dumps({"2000-01-01": 99, day: 6}))   # 6 by another command
        scraper.set_od_budget(None, 10, since=day)
        self.assertEqual(scraper._od_budget["spent"], 6)
        scraper._od_count(4)
        self.assertEqual(scraper._od_budget["spent"], 10)
        with self.assertRaises(scraper.BudgetExhausted) as ctx:
            scraper._od_count()
        self.assertEqual(ctx.exception.scope, "total")
        self.assertGreaterEqual(scraper._od_budget["spent"], scraper.od_calls_today())

    def test_no_budget_never_stops(self):
        scraper.set_od_budget(None, None)
        for _ in range(50):
            scraper._od_count()
        self.assertEqual(scraper.od_calls_today(), 50)


class ParallelGames(unittest.TestCase):
    def test_runs_several_at_once_and_keeps_batch_order(self):
        import threading, time
        active, peak, lock = [0], [0], threading.Lock()

        def fetch(mid):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.02)
            with lock:
                active[0] -= 1
            # odd ids fail on the network, even ids come back
            scraper._od_tls.last_error = "network" if mid % 2 else None
            return None if mid % 2 else {"match_id": mid}

        out = list(scraper.fetch_games(list(range(40)), fetch, workers=4))
        self.assertEqual([mid for mid, _, _ in out], list(range(40)))
        self.assertTrue(1 < peak[0] <= 4, peak[0])
        # every result carries the error of its own request, not a neighbour's
        self.assertTrue(all((err == "network") == bool(mid % 2) for mid, _, err in out))
        self.assertTrue(all((rec is None) == bool(mid % 2) for mid, rec, _ in out))

    def test_a_spent_budget_stops_the_rest(self):
        started = []

        def fetch(mid):
            started.append(mid)
            if mid == 3:
                raise scraper.BudgetExhausted("total")
            return {"match_id": mid}

        with self.assertRaises(scraper.BudgetExhausted):
            list(scraper.fetch_games(list(range(500)), fetch, workers=2))
        self.assertLess(len(started), 500)

    def test_one_worker_is_the_old_sequential_behaviour(self):
        order = []
        list(scraper.fetch_games([5, 6, 7], lambda mid: order.append(mid), workers=1))
        self.assertEqual(order, [5, 6, 7])


class PrivateRecheck(unittest.TestCase):
    """An account that showed no games last time is asked again later."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._saved = (scraper.DATA, scraper.AVATARS_DIR, scraper.od_fetch, scraper.od_constants,
                       scraper.archive_rows_from_opendota, scraper.download_avatar)
        scraper.DATA = Path(self.tmp.name)
        scraper.AVATARS_DIR = Path(self.tmp.name) / "avatars"
        scraper.od_constants = lambda: None
        scraper.archive_rows_from_opendota = lambda rows, const: [
            {"match_id": r["match_id"], "date": "2026-11-15T00:00:00+00:00"} for r in rows]
        scraper.download_avatar = lambda url: None
        self.calls = []

    def tearDown(self):
        (scraper.DATA, scraper.AVATARS_DIR, scraper.od_fetch, scraper.od_constants,
         scraper.archive_rows_from_opendota, scraper.download_avatar) = self._saved
        self.tmp.cleanup()

    def archive(self, aid, matches, days_old=0, **fields):
        from datetime import datetime, timedelta, timezone
        d = scraper.player_dir(aid) / "parsed"
        ts = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat(timespec="seconds")
        (d / "archive.json").write_text(json.dumps({"ts": ts, **fields}))
        (d / "matches.json").write_text(json.dumps(matches))
        return d

    def answer(self, rows):
        def od_fetch(path, tries=3):
            self.calls.append(path)
            return rows if "/matches" in path else {"profile": {"personaname": "Now Public"}}
        scraper.od_fetch = od_fetch

    def test_an_empty_dotabuff_archive_is_always_asked_again(self):
        self.archive(1, [], status="complete")
        self.assertEqual(scraper.history_state(1, 3, 7), "recheck")
        # without the option nothing changes
        self.assertEqual(scraper.history_state(1, 3), "ok")

    def test_an_opendota_private_answer_holds_for_a_week(self):
        self.archive(2, [], days_old=2, status="private", source="opendota")
        self.assertEqual(scraper.history_state(2, 3, 7), "ok")
        self.archive(3, [], days_old=8, status="private", source="opendota")
        self.assertEqual(scraper.history_state(3, 3, 7), "recheck")

    def test_an_account_with_games_is_not_a_recheck(self):
        self.archive(4, [{"match_id": 9}], days_old=30, status="complete")
        self.assertEqual(scraper.history_state(4, None, 7), "ok")

    def test_now_public_replaces_the_private_overview(self):
        d = self.archive(5, [], days_old=60, status="complete")
        (d / "overview.json").write_text(json.dumps({"name": "Old Name", "wins": 19}))
        self.answer([{"match_id": 11}, {"match_id": 12}])
        self.assertEqual(scraper.harvest_account(5), "archived")
        self.assertEqual(len(json.loads((d / "matches.json").read_text())), 2)
        self.assertEqual(json.loads((d / "overview.json").read_text())["name"], "Now Public")
        self.assertEqual(json.loads((d / "archive.json").read_text())["status"], "complete")
        self.assertEqual(scraper.history_state(5, None, 7), "ok")

    def test_still_private_costs_one_call_and_resets_the_clock(self):
        d = self.archive(6, [], days_old=60, status="complete")
        (d / "overview.json").write_text(json.dumps({"name": "Old Name"}))
        self.answer([])
        self.assertEqual(scraper.harvest_account(6), "private")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads((d / "overview.json").read_text())["name"], "Old Name")
        self.assertEqual(scraper.history_state(6, None, 7), "ok")

    def test_a_dotabuff_overview_with_games_is_kept(self):
        d = self.archive(7, [{"match_id": 1}], status="max-depth")
        (d / "overview.json").write_text(json.dumps({"name": "Dotabuff Name"}))
        self.answer([{"match_id": 1}, {"match_id": 2}])
        self.assertEqual(scraper.harvest_account(7), "archived")
        self.assertEqual(json.loads((d / "overview.json").read_text())["name"], "Dotabuff Name")
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
