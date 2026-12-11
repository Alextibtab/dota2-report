"""Item-build and short-ranked heuristics (detection.py)."""
import unittest

import detection as d


def items(*slugs, slot=None):
    return [{"slug": s, **({"slot": slot} if slot else {})} for s in slugs]


class BuildSignatures(unittest.TestCase):
    def test_stacked_treads(self):
        self.assertTrue(d.is_bot_build(items(*["power-treads"] * 6)))
        self.assertEqual(d.signature_of(items(*["power-treads"] * 2)), "treads")
        self.assertTrue(d.is_strong_bot_build(["power-treads", "power-treads", "bracer"]))

    def test_one_pair_of_treads_is_an_ordinary_build(self):
        build = items("power-treads", "black-king-bar", "daedalus", "butterfly")
        self.assertFalse(d.is_bot_build(build))
        self.assertEqual(d.signature_of(build), "clean")

    def test_copies_of_one_item(self):
        self.assertEqual(d.stacked_slug(["helm-of-iron-will"] * 3), "helm-of-iron-will")
        self.assertEqual(d.signature_of(items(*["bracer"] * 4)), "stacked")
        # lane sustain that people really do buy in threes
        self.assertIsNone(d.stacked_slug(["iron-branch"] * 4))

    def test_early_game_kit_needs_its_core_to_stand_alone(self):
        kit = ["drum-of-endurance", "blink-dagger", "bracer"]
        self.assertTrue(d.is_strong_bot_build(kit))
        # a plain early-game inventory is what any short game leaves behind
        self.assertFalse(d.is_strong_bot_build(["boots-of-speed", "magic-wand", "bracer"]))
        self.assertEqual(d.signature_of(items("boots-of-speed", "magic-wand", "bracer")), "primitive")

    def test_empty_inventory_is_not_strong_evidence(self):
        self.assertFalse(d.is_strong_bot_build([]))
        self.assertEqual(d.signature_of([]), "empty")

    def test_neutral_items_are_ignored(self):
        build = items("power-treads", "power-treads", "kobold-cup")
        self.assertEqual(d.signature_of(build), "treads")
        self.assertEqual(d.active_slugs({"items": build}), ("power-treads", "power-treads"))

    def test_signature_agrees_with_is_bot_build(self):
        cases = [[], ["power-treads"] * 3, ["bracer"] * 3, ["boots-of-speed"], ["butterfly", "daedalus"]]
        for slugs in cases:
            with self.subTest(slugs=slugs):
                self.assertEqual(d.signature_of(items(*slugs)) != "clean", d.is_bot_build(items(*slugs)))

    def test_never_started_games_carry_no_build(self):
        self.assertFalse(d.has_build_evidence([], "03:10"))
        self.assertTrue(d.has_build_evidence([], "25:00"))
        self.assertTrue(d.has_build_evidence(items("tango"), "03:10"))


class ActiveSlots(unittest.TestCase):
    def test_only_the_six_inventory_slots_count(self):
        p = {"items": items("power-treads", slot="active") + items("blink-dagger", slot="backpack")
             + items("essence-ring", slot="neutral")}
        self.assertEqual(d.active_slugs(p), ("power-treads",))
        self.assertEqual(d.active_items(p), ["power-treads"])

    def test_archive_rows_have_no_slot(self):
        self.assertEqual(d.active_slugs({"items": items("b-item", "a-item")}), ("a-item", "b-item"))


class ShortRanked(unittest.TestCase):
    def test_window_is_ten_to_twenty_minutes_of_ranked(self):
        self.assertTrue(d.is_short_ranked("Ranked", 600))
        self.assertTrue(d.is_short_ranked("Ranked", 1199))
        self.assertFalse(d.is_short_ranked("Ranked", 1200))
        self.assertFalse(d.is_short_ranked("Ranked", 599))
        self.assertFalse(d.is_short_ranked("Normal", 900))
        self.assertFalse(d.is_short_ranked("Ranked", None))

    def test_roles(self):
        self.assertEqual(d.short_ranked_role(30, 3), "thrower")
        self.assertEqual(d.short_ranked_role(1133, 5), "thrower")
        self.assertEqual(d.short_ranked_role(40, 37), "boosted")
        self.assertIsNone(d.short_ranked_role(30, 4))    # 13%: above the bar
        self.assertIsNone(d.short_ranked_role(29, 0))    # too few games to say
        self.assertIsNone(d.short_ranked_role(200, 100))


class FifteenthMinute(unittest.TestCase):
    def test_window_is_the_minute_after_fifteen(self):
        self.assertTrue(d.in_fifteenth_minute(900))
        self.assertTrue(d.in_fifteenth_minute(959))
        self.assertFalse(d.in_fifteenth_minute(899))
        self.assertFalse(d.in_fifteenth_minute(960))
        self.assertFalse(d.in_fifteenth_minute(None))

    def test_matchmaking_queues(self):
        self.assertTrue(d.is_matchmaking("Normal"))
        self.assertTrue(d.is_matchmaking("Ranked"))
        self.assertFalse(d.is_matchmaking("Bot"))
        self.assertFalse(d.is_matchmaking(None))

    def test_timed_account_needs_both_count_and_share(self):
        self.assertTrue(d.is_timed_account(822, 287))     # 35% of party games
        self.assertTrue(d.is_timed_account(150, 30))      # exactly 20%
        self.assertFalse(d.is_timed_account(2000, 40))    # many games, 2%: a busy player
        self.assertFalse(d.is_timed_account(40, 29))      # high share, too few games
        self.assertFalse(d.is_timed_account(0, 0))


class BootsOnly(unittest.TestCase):
    def test_treads_with_a_half_built_pair_or_arcane_boots(self):
        self.assertTrue(d.is_boots_only(["power-treads"] * 6))
        self.assertTrue(d.is_boots_only(["power-treads"] * 5 + ["gloves-of-haste"]))
        self.assertTrue(d.is_boots_only(["arcane-boots"] + ["power-treads"] * 4))
        self.assertTrue(d.is_boots_only(["power-treads"]))

    def test_anything_else_or_nothing_is_not_boots_only(self):
        self.assertFalse(d.is_boots_only([]))
        self.assertFalse(d.is_boots_only(["gloves-of-haste", "boots-of-speed"]))   # no finished pair
        self.assertFalse(d.is_boots_only(["power-treads", "magic-wand"]))
        self.assertFalse(d.is_boots_only(["power-treads", "phase-boots"]))


class MatchingBuilds(unittest.TestCase):
    TREADS = ("power-treads",) * 6
    BRACERS = ("bracer", "bracer", "bracer", "bracer")

    def test_similarity_counts_copies(self):
        self.assertEqual(d.build_similarity(self.TREADS, self.TREADS), 1.0)
        self.assertEqual(d.build_similarity(("bracer",) * 3, ("bracer",) * 4), 0.75)
        self.assertEqual(d.build_similarity(("power-treads", "magic-wand"), ("phase-boots", "bottle")), 0.0)
        self.assertEqual(d.build_similarity((), ()), 0.0)

    def test_a_whole_side_on_one_build(self):
        self.assertEqual(d.uniform_group([self.TREADS] * 5), [0, 1, 2, 3, 4])

    def test_near_copies_still_match(self):
        side = [self.BRACERS, ("bracer",) * 3, ("bracer",) * 5, self.BRACERS, self.BRACERS + ("boots-of-speed",)]
        self.assertEqual(d.uniform_group(side), [0, 1, 2, 3, 4])

    def test_the_odd_one_out_is_dropped_and_four_remain(self):
        human = ("blink-dagger", "magic-wand", "phase-boots", "black-king-bar")
        self.assertEqual(d.uniform_group([self.TREADS, human, self.TREADS, self.TREADS, self.TREADS]), [0, 2, 3, 4])

    def test_three_matching_players_are_not_enough(self):
        other = [("blink-dagger", "magic-wand", "phase-boots"), ("arcane-boots", "glimmer-cape", "force-staff")]
        self.assertEqual(d.uniform_group([self.TREADS] * 3 + other), [])

    def test_each_player_stacking_a_different_item_is_not_a_match(self):
        side = [("bracer",) * 4, ("wraith-band",) * 3 + ("power-treads",), ("null-talisman",) * 3 + ("tranquil-boots",),
                ("bracer",) * 3 + ("phase-boots",), ("wraith-band",) * 4]
        self.assertEqual(d.uniform_group(side), [])

    def test_ordinary_builds_do_not_match(self):
        side = [
            ("phase-boots", "magic-wand", "black-king-bar", "desolator"),
            ("arcane-boots", "magic-wand", "glimmer-cape", "force-staff"),
            ("power-treads", "magic-wand", "manta-style", "butterfly"),
            ("tranquil-boots", "magic-wand", "blink-dagger", "aghanims-scepter"),
            ("power-treads", "magic-wand", "black-king-bar", "shivas-guard"),
        ]
        self.assertEqual(d.uniform_group(side), [])

    def test_empty_inventories_are_not_a_shared_build(self):
        self.assertEqual(d.uniform_group([(), (), (), (), ()]), [])
        self.assertEqual(d.uniform_group([("boots-of-speed",)] * 5), [])


class Parsing(unittest.TestCase):
    def test_durations_and_net_worth(self):
        self.assertEqual(d.dur_to_s("41:07"), 2467)
        self.assertEqual(d.dur_to_s("1:02:03"), 3723)
        self.assertIsNone(d.dur_to_s(None))
        self.assertEqual(d.nw_gold("11.5k"), 11500)
        self.assertEqual(d.nw_gold("156"), 156)
        self.assertIsNone(d.nw_gold("-"))


if __name__ == "__main__":
    unittest.main()
