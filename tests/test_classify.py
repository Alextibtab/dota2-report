"""Lobby classification (build_data.classify_matches) on synthetic lobbies."""
import unittest

import build_data as bd

TREADS = ["power-treads"] * 6
HUMAN = [
    ["phase-boots", "black-king-bar", "desolator", "daedalus"],
    ["arcane-boots", "glimmer-cape", "force-staff"],
    ["power-treads", "manta-style", "butterfly", "eye-of-skadi"],
    ["tranquil-boots", "blink-dagger", "aghanims-scepter"],
    ["boots-of-travel", "kaya-and-sange", "shivas-guard", "octarine-core"],
]


def player(aid, faction, build, party=None, leaver=0):
    return {
        "account_id": aid, "faction": faction, "name": f"p{aid}", "net_worth": "12.0k",
        "party_id": None if party is None else (0 if faction == "radiant" else 1),
        "party_size": party, "leaver": leaver, "abandoned": False,
        "items": [{"slug": s, "slot": "active"} for s in build],
    }


def lobby(match_id, radiant, dire, duration="41:00", lobby="Normal", radiant_win=True):
    return {
        "match_id": match_id, "lobby": lobby, "duration": duration, "radiant_win": radiant_win,
        "roster": radiant + dire,
    }


def side(ids, faction, builds, party=None):
    return [player(a, faction, b, party) for a, b in zip(ids, builds)]


def classify(matches, known=frozenset(), throwers=frozenset(), timed=frozenset()):
    bd.classify_matches(matches, set(known), {}, set(throwers), set(timed))
    return matches


class BuildRules(unittest.TestCase):
    def test_tread_stacking_side_is_classified_and_direct(self):
        m = lobby(1, side(range(1, 6), "radiant", [TREADS] * 5), side(range(6, 11), "dire", HUMAN))
        classify([m])
        self.assertEqual(set(m["bot_sides"]), {"radiant"})
        self.assertEqual(bd.lobby_kind(m), "scripted")
        self.assertTrue(all(p["direct"] for p in m["roster"] if p["faction"] == "radiant"))
        self.assertFalse(any(p["bot_side"] or p["direct"] for p in m["roster"] if p["faction"] == "dire"))

    def test_human_teammate_on_a_scripted_side_is_not_direct(self):
        radiant = side(range(1, 5), "radiant", [TREADS] * 4) + [player(5, "radiant", HUMAN[0])]
        m = lobby(1, radiant, side(range(6, 11), "dire", HUMAN))
        classify([m])
        by_id = {p["account_id"]: p for p in m["roster"]}
        self.assertTrue(by_id[5]["bot_side"])   # the side is classified
        self.assertFalse(by_id[5]["direct"])    # this player's build is not part of it
        self.assertTrue(by_id[1]["direct"])

    def test_ordinary_game_is_not_classified(self):
        m = lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN))
        classify([m])
        self.assertEqual(m["bot_sides"], {})
        self.assertIsNone(bd.lobby_kind(m))

    def test_games_under_five_minutes_are_never_classified(self):
        empty = [[]] * 5
        m = lobby(1, side(range(1, 6), "radiant", empty), side(range(6, 11), "dire", empty), duration="03:40")
        classify([m])
        self.assertEqual(m["bot_sides"], {})

    def test_leavers_do_not_count_as_empty_builds(self):
        radiant = [player(i, "radiant", [], leaver=3) for i in range(1, 4)] + side([4, 5], "radiant", HUMAN[:2])
        m = lobby(1, radiant, side(range(6, 11), "dire", HUMAN))
        classify([m])
        self.assertEqual(m["bot_sides"], {})

    def test_valve_bot_lobbies_are_ignored(self):
        m = lobby(1, side(range(1, 6), "radiant", [TREADS] * 5), side(range(6, 11), "dire", HUMAN), lobby="Bot")
        classify([m])
        self.assertEqual(m["bot_sides"], {})


BRACERS = ["bracer", "bracer", "bracer", "bracer"]
# each player stacking the stat item of their own hero: odd, but not one build
OWN_STACKS = [
    ["power-treads", "wraith-band", "wraith-band", "wraith-band"],
    ["tranquil-boots", "null-talisman", "null-talisman", "null-talisman"],
    ["phase-boots", "bracer", "bracer", "bracer"],
    ["power-treads", "wraith-band", "wraith-band", "wraith-band", "blade-of-alacrity"],
    ["arcane-boots", "null-talisman", "null-talisman", "null-talisman", "null-talisman"],
]


class MatchingBuilds(unittest.TestCase):
    def test_a_side_on_one_kit_fires_the_rule(self):
        m = lobby(1, side(range(1, 6), "radiant", [BRACERS] * 5), side(range(6, 11), "dire", HUMAN))
        classify([m])
        rules = {r["rule"]: r for r in m["bot_sides"]["radiant"]["rules"]}
        self.assertEqual(rules["uniform-builds"]["size"], 5)
        self.assertFalse(rules["uniform-builds"]["boots"])
        self.assertEqual(bd.matching_kind(m["bot_sides"]), "kit")
        self.assertTrue(all(p["uniform"] for p in m["roster"] if p["faction"] == "radiant"))

    def test_nothing_but_boots_is_its_own_kind(self):
        m = lobby(1, side(range(1, 6), "radiant", [TREADS] * 5), side(range(6, 11), "dire", [TREADS] * 5))
        classify([m])
        self.assertEqual(bd.matching_kind(m["bot_sides"]), "boots")

    def test_the_human_on_the_team_is_not_part_of_the_match(self):
        radiant = side(range(1, 5), "radiant", [TREADS] * 4) + [player(5, "radiant", HUMAN[0])]
        m = lobby(1, radiant, side(range(6, 11), "dire", HUMAN))
        classify([m])
        by_id = {p["account_id"]: p for p in m["roster"]}
        self.assertFalse(by_id[5]["uniform"])
        self.assertTrue(by_id[1]["uniform"])


class BuildsFocus(unittest.TestCase):
    def test_matching_side_stays_and_only_its_group_is_direct(self):
        radiant = side(range(1, 5), "radiant", [TREADS] * 4) + [player(5, "radiant", HUMAN[0])]
        m = lobby(1, radiant, side(range(6, 11), "dire", HUMAN))
        classify([m])
        bd.focus_on_builds([m])
        self.assertEqual(set(m["bot_sides"]), {"radiant"})
        self.assertEqual({r["rule"] for r in m["bot_sides"]["radiant"]["rules"]}, {"uniform-builds"})
        self.assertEqual(m["kind"], "boots")
        by_id = {p["account_id"]: p for p in m["roster"]}
        self.assertTrue(by_id[5]["bot_side"] and not by_id[5]["direct"])
        self.assertTrue(by_id[1]["direct"])
        self.assertFalse(by_id[6]["bot_side"])

    def test_a_thrown_ranked_game_is_set_aside(self):
        m = lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN),
                  duration="14:00", lobby="Ranked", radiant_win=True)
        classify([m], throwers={6, 7, 8})
        self.assertEqual(bd.lobby_kind(m), "short")
        bd.focus_on_builds([m])
        self.assertEqual(m["bot_sides"], {})
        self.assertIsNone(m["kind"])
        self.assertFalse(any(p["bot_side"] or p["direct"] for p in m["roster"]))

    def test_a_side_of_known_accounts_is_set_aside(self):
        m = lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN))
        classify([m], known=set(range(1, 6)))
        self.assertTrue(m["bot_sides"])
        bd.focus_on_builds([m])
        self.assertEqual(m["bot_sides"], {})

    def test_everyone_stacking_their_own_item_is_set_aside(self):
        m = lobby(1, side(range(1, 6), "radiant", OWN_STACKS), side(range(6, 11), "dire", HUMAN))
        classify([m])
        self.assertIn("stacked-item", {r["rule"] for r in m["bot_sides"]["radiant"]["rules"]})
        bd.focus_on_builds([m])
        self.assertEqual(m["bot_sides"], {})

    def test_tiers_count_only_the_accounts_own_matching_builds(self):
        entry = lambda scripted=0, bot_games=0: {"scripted_games": scripted, "bot_games": bot_games}
        tier = lambda e, role=None, manual=False, timed=False: bd.account_tier(e, role, manual, timed, "builds")
        self.assertEqual(tier(entry(scripted=3)), "confirmed")
        self.assertEqual(tier(entry(scripted=1)), "probable")
        self.assertEqual(tier(entry(), manual=True), "confirmed")
        self.assertEqual(tier(entry(bot_games=50)), "unverified")
        self.assertEqual(tier(entry(), role="thrower"), "unverified")
        self.assertEqual(tier(entry(), timed=True), "unverified")


class CurrentNames(unittest.TestCase):
    def test_match_pages_show_the_name_a_listed_account_has_today(self):
        m = lobby(1, side(range(1, 6), "radiant", [TREADS] * 5), side(range(6, 11), "dire", HUMAN))
        m.update({"parties": [], "date": "2026-01-01"})
        classify([m])
        bd.focus_on_builds([m])
        payload = bd.match_payload(m, {1, 2}, {1: "Renamed"})
        by_id = {p.get("id"): p for p in payload["roster"]}
        self.assertEqual(by_id[1]["name"], "Renamed")
        self.assertEqual(by_id[2]["name"], "p2")           # no refreshed profile: the roster name


class WideView(unittest.TestCase):
    def test_the_full_classification_is_kept_for_the_database_and_the_scraper(self):
        boots = lobby(1, side(range(1, 6), "radiant", [TREADS] * 5), side(range(6, 11), "dire", HUMAN))
        thrown = lobby(2, side(range(11, 16), "radiant", HUMAN), side(range(16, 21), "dire", HUMAN),
                       duration="14:00", lobby="Ranked", radiant_win=True)
        matches = classify([boots, thrown], throwers={16, 17, 18})
        for m in matches:
            m["kind"] = bd.lobby_kind(m)
        wide = bd.wide_view(matches, {}, {16: (40, 1)}, {16: "thrower", 17: "thrower", 18: "thrower"},
                            set(), set(), removed={3})
        bd.focus_on_builds(matches)
        self.assertEqual(wide["kinds"], {1: "scripted", 2: "short"})
        self.assertEqual(wide["totals"]["lobbies"], 2)
        # the scraper keeps following the thrown game's losing side, minus removals
        self.assertEqual(set(wide["involved"]), ({1, 2, 4, 5} | set(range(16, 21))))
        self.assertIn((2, "dire", "ranked-throw", 3), wide["rules"])
        signals = {row[0]: row for row in wide["signals"]}
        self.assertEqual(signals[16][1:4], ("thrower", 40, 1))
        # while the report itself only has the boots game left
        self.assertEqual([m["kind"] for m in matches], ["boots", None])


class Association(unittest.TestCase):
    def two_stacks(self, match_id, radiant_ids, dire_ids):
        return lobby(match_id, side(radiant_ids, "radiant", HUMAN, party=5), side(dire_ids, "dire", HUMAN, party=5))

    def test_two_five_stacks_alone_are_ordinary_matchmaking(self):
        m = self.two_stacks(1, range(1, 6), range(6, 11))
        classify([m])
        self.assertEqual(m["bot_sides"], {})

    def test_a_known_account_links_both_stacks(self):
        m = self.two_stacks(1, range(1, 6), range(6, 11))
        classify([m], known={1})
        self.assertEqual(set(m["bot_sides"]), {"radiant", "dire"})
        self.assertEqual(bd.lobby_kind(m), "linked")
        self.assertFalse(any(p["direct"] for p in m["roster"]))

    def test_a_side_of_known_accounts_is_classified(self):
        m = lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN))
        classify([m], known=set(range(1, 6)))
        self.assertEqual(set(m["bot_sides"]), {"radiant"})
        self.assertEqual(bd.lobby_kind(m), "linked")


class ThrownRankedGames(unittest.TestCase):
    def test_losing_side_of_throwers_in_a_short_ranked_game(self):
        m = lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN),
                  duration="15:30", lobby="Ranked", radiant_win=True)
        classify([m], throwers={6, 7, 8})
        self.assertEqual(set(m["bot_sides"]), {"dire"})
        self.assertEqual(bd.lobby_kind(m), "short")

    def test_needs_three_throwers_on_the_losing_side(self):
        m = lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN),
                  duration="15:30", lobby="Ranked", radiant_win=True)
        classify([m], throwers={6, 7})
        self.assertEqual(m["bot_sides"], {})

    def test_a_long_game_is_not_a_throw(self):
        m = lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN),
                  duration="38:00", lobby="Ranked", radiant_win=True)
        classify([m], throwers={6, 7, 8})
        self.assertEqual(m["bot_sides"], {})

    def test_throwers_on_the_winning_side_do_not_count(self):
        m = lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN),
                  duration="15:30", lobby="Ranked", radiant_win=False)
        classify([m], throwers={6, 7, 8})
        self.assertEqual(m["bot_sides"], {})


class FifteenMinuteGames(unittest.TestCase):
    def game(self, duration, lobby="Normal"):
        return lobby_(duration, lobby)

    def test_both_sides_of_timed_accounts(self):
        m = lobby_("15:21")
        classify([m], timed={1, 2, 3, 6, 7, 8})
        self.assertEqual(set(m["bot_sides"]), {"radiant", "dire"})
        self.assertEqual(bd.lobby_kind(m), "short")

    def test_only_the_side_with_three_timed_accounts(self):
        m = lobby_("15:59")
        classify([m], timed={1, 2, 3, 6})
        self.assertEqual(set(m["bot_sides"]), {"radiant"})

    def test_the_same_accounts_in_a_normal_length_game(self):
        for duration in ("14:59", "16:00", "38:00"):
            with self.subTest(duration=duration):
                m = lobby_(duration)
                classify([m], timed={1, 2, 3, 6, 7, 8})
                self.assertEqual(m["bot_sides"], {})

    def test_ranked_counts_too_but_cup_lobbies_do_not(self):
        m = lobby_("15:10", "Ranked")
        classify([m], timed={1, 2, 3})
        self.assertEqual(set(m["bot_sides"]), {"radiant"})
        m = lobby_("15:10", "Battle Cup")
        classify([m], timed={1, 2, 3})
        self.assertEqual(m["bot_sides"], {})


def lobby_(duration, queue="Normal"):
    return lobby(1, side(range(1, 6), "radiant", HUMAN), side(range(6, 11), "dire", HUMAN),
                 duration=duration, lobby=queue, radiant_win=True)


class Tiers(unittest.TestCase):
    def entry(self, scripted=0, bot_games=0):
        return {"scripted_games": scripted, "bot_games": bot_games}

    def test_tiers(self):
        self.assertEqual(bd.account_tier(self.entry(scripted=3), None, False), "confirmed")
        self.assertEqual(bd.account_tier(self.entry(), "thrower", False), "confirmed")
        self.assertEqual(bd.account_tier(self.entry(), None, True), "confirmed")
        self.assertEqual(bd.account_tier(self.entry(), None, False, timed=True), "confirmed")
        self.assertEqual(bd.account_tier(self.entry(scripted=1), None, False), "probable")
        self.assertEqual(bd.account_tier(self.entry(), "boosted", False), "probable")
        self.assertEqual(bd.account_tier(self.entry(bot_games=5), None, False), "probable")
        self.assertEqual(bd.account_tier(self.entry(bot_games=4), None, False), "unverified")


if __name__ == "__main__":
    unittest.main()
