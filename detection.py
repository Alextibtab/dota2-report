#!/usr/bin/env python3
"""Bot-build detection: single source of truth for item slugs and heuristics.

Imported by both scraper.py (match selection) and build_data.py (lobby
classification, histograms). Do NOT duplicate these sets elsewhere — import
them from here so the two stages can never drift apart.
"""

from collections import Counter

# A team/player is a bot side if any rule fires (final item builds,
# order-insensitive). Era-agnostic: covers treads-stacking, primitive
# (movement/early items only — drums/blink kits, empty/near-empty builds)
# and stacked-item kits (e.g. 3+ copies of helm-of-iron-will).
BOT_TREADS_MIN = 2

# Rule E: primitive-builds — the whole build is movement/early items only.
# Catches bot sides whose builds vary slightly around one kit (drums + blink
# +/- blade mail), where no 3 players are exactly identical.
PRIMITIVE_SLUGS = {
    "drum-of-endurance", "blink-dagger", "blade-mail", "wind-lace", "boots-of-speed",
    "gloves-of-haste", "null-talisman", "belt-of-strength", "magic-stick",
    "magic-wand", "ring-of-protection", "ring-of-regen", "ring-of-basilius",
    "bracer", "wraith-band", "quelling-blade", "arcane-boots", "power-treads",
    "phase-boots", "tranquil-boots", "boots-of-bearing", "orb-of-corrosion",
    "falcon-blade",
    "band-of-elvenskin",
    "crown",
    "dust-of-appearance",
    "fluffy-hat",
    "healing-salve",
    "helm-of-iron-will",
    "iron-branch",
    "morbid-mask",
    "occult-bracelet",
    "ring-of-health",
    "robe-of-the-magi",
    "sages-mask",
    "searing-signet",
    "tiara-of-selemene",
    "tomokan-ringcap",
    # consumables that can legally finish in a bot inventory
    "enchanted-mango", "faerie-fire", "tango", "clarity",}
CORE_SLUGS = {"drum-of-endurance", "blink-dagger", "wind-lace"}

# Rule F: stacked-item — finishing with >= 3 copies of one (non-consumable,
# non-neutral) item is a bot signature (e.g. the helm-of-iron-will era kits
# of 3-6 identical helms). iron-branch excluded: cheap lane sustain that real
# players legitimately buy in multiples.
STACK_ITEM_MIN = 3
STACK_ITEM_EXCLUDE = {"iron-branch"}

NEUTRAL_SLUGS = {
    # 2026 neutral pool, sourced from OpenDota item constants (neutral-only
    # items: no qual, no cost, neutral tier) + dotabuff spellings + seen
    # variants. Orb of Frost is NOT here — it's a real buyable again (300g).
    # -- tier 1
    "ash-legion-shield", "chipped-vest", "dagger-of-ristul", "dormant-curio",
    "duelist-gloves", "foragers-kit", "kobold-cup", "occult-bracelet",
    "pollywog-charm", "polliwog-charm", "possessed-mask", "stonefeather-satchel",
    "weighted-dice",
    # -- tier 2
    "crippling-crossbow", "defiant-shell", "essence-ring", "mana-draught",
    "medallion-of-courage", "pogo-stick", "tumblers-toy", "poor-mans-shield",
    "searing-signet", "seeds-of-serenity",
    # -- tier 3
    "cloak-of-flames", "gunpowder-gauntlet", "gunpowder-gauntlets",
    "jidi-pollen-bag", "partisans-brand", "psychic-headband", "serrated-shiv",
    "spellslinger", "stormcrafter", "unrelenting-eye",
    # -- tier 4
    "conjurers-catalyst", "dandelion-amulet", "enchanters-bauble",
    "flayers-bota", "giants-maul", "giant-maul", "idol-of-screeauk",
    "metamorphic-mandible", "prophets-pendulum", "rattlecage",
    # -- tier 5
    "book-of-the-dead", "demonicon", "dezun-bloodrite", "divine-regalia",
    "fallen-sky", "harmonizer", "heavy-blade", "witchbane", "minotaur-horn",
    "riftshadow-prism", "spider-legs", "stygian-desolator", "desolator-2",
    # -- untiered neutral-class items (cost 0, no shop qual)
    "healing-lotus", "spark-of-courage", "sisters-shroud",
    "orb-of-destruction", "rippers-lash", "whisper-of-the-dread",
}


def treads_in(items: list) -> int:
    return sum(1 for i in items if i.get("slug") == "power-treads")


def stacked_slug(items: list) -> str | None:
    """Accepts item dicts or a plain slug list (as produced by active_items)."""
    c = Counter(
        (i if isinstance(i, str) else i.get("slug"))
        for i in items
        if (i if isinstance(i, str) else i.get("slug")) and
        (i if isinstance(i, str) else i.get("slug")) not in NEUTRAL_SLUGS
    )
    if not c:
        return None
    slug, n = c.most_common(1)[0]
    return slug if n >= STACK_ITEM_MIN and slug not in STACK_ITEM_EXCLUDE else None


def is_bot_build(items: list) -> bool:
    """Bot heuristic over a final item build (no roster to classify):
    tread-stacking, a primitive build (movement/early items only, empty
    builds included), or 3+ copies of one item (stacked-item kits)."""
    if treads_in(items) >= BOT_TREADS_MIN:
        return True
    items = [i for i in items if i.get("slug") not in NEUTRAL_SLUGS]
    if all(i.get("slug") in PRIMITIVE_SLUGS for i in items):
        return True
    return stacked_slug(items) is not None


def has_build_evidence(items: list, duration: str | None) -> bool:
    """False for never-started lobbies: no recorded items AND under 5 min.

    Guards archived scans against abandon artifacts — with no items there is
    no build to judge, and a sub-5-minute game never produced one. Lobby
    classification is unaffected (roster items come from match pages, and
    the empty-builds team rule judges those in context)."""
    if items:
        return True
    return (dur_to_s(duration) or 0) >= 300


def is_strong_bot_build(items: list) -> bool:
    """Item-only evidence strong enough to count without lobby context.

    Repeat tread stacks, or a primitive kit built around drum/blink/wind lace.
    Deliberately excludes empty builds (a player who abandons has their items
    sold) and generic stacked copies: six hearts or six quelling blades are
    griefing builds humans make in otherwise ordinary games, and they can only
    be judged against their lobby, which personal archives do not have.
    Accepts item dicts or plain slug strings."""
    slugs = [(i if isinstance(i, str) else (i.get("slug") or "")) for i in items]
    slugs = [s for s in slugs if s and s not in NEUTRAL_SLUGS]
    if slugs.count("power-treads") >= BOT_TREADS_MIN:
        return True
    core = sum(1 for s in slugs if s in CORE_SLUGS)
    return core >= 2 and all(s in PRIMITIVE_SLUGS for s in slugs)


def signature_of(items: list) -> str:
    """Primary bot signature of one final-item build: 'treads' | 'stacked' |
    'empty' | 'primitive' | 'clean' (or 'other' for team-rule-only evidence,
    assigned by the caller). Accepts item dicts or slug strings.

    Guaranteed consistent with is_bot_build: signature != 'clean' ⟺ True."""
    slugs = [(i if isinstance(i, str) else i.get("slug")) for i in items]
    slugs = [s for s in slugs if s and s not in NEUTRAL_SLUGS]
    if sum(1 for s in slugs if s == "power-treads") >= BOT_TREADS_MIN:
        return "treads"
    c = Counter(s for s in slugs)
    if c:
        slug, n = c.most_common(1)[0]
        if n >= STACK_ITEM_MIN and slug not in STACK_ITEM_EXCLUDE:
            return "stacked"
    if len(slugs) <= 1 and all(s in PRIMITIVE_SLUGS for s in slugs):
        return "empty"
    if all(s in PRIMITIVE_SLUGS for s in slugs):
        return "primitive"
    return "clean"


def active_slugs(p: dict) -> tuple:
    """The player's real item build: active-slot items, neutrals excluded,
    capped to the six inventory slots, sorted so builds compare regardless of
    slot order. Rows without slot information (personal match archives) count
    every item as active."""
    slugs = [
        i["slug"] for i in (p.get("items") or [])
        if (not i.get("slot") or i.get("slot") == "active") and i["slug"] not in NEUTRAL_SLUGS
    ]
    return tuple(sorted(slugs[:6]))


# Boots-only builds: the inventory holds nothing but boots. In the lobbies
# where all ten players hold Power Treads, these seven items are everything
# that turns up (bar about twenty stray items in 12,000 games): finished Power
# Treads, the odd pair of Arcane Boots, and the parts Power Treads are made of.
BOOTS_FINISHED = {"power-treads", "arcane-boots"}
BOOTS_PARTS = {"boots-of-speed", "gloves-of-haste", "belt-of-strength", "robe-of-the-magi", "band-of-elvenskin"}


def is_boots_only(build) -> bool:
    """True when a final build (item slugs, neutrals already removed) has at
    least one finished pair of boots and nothing that is not boots or a Power
    Treads part. An empty inventory is not a boots-only build."""
    return (
        any(i in BOOTS_FINISHED for i in build)
        and all(i in BOOTS_FINISHED or i in BOOTS_PARTS for i in build)
    )


# ---- matching builds across a team ----
# Five people picking five heroes do not end up with the same inventory. Over
# the 6,000 sides of the random control sample, the average overlap between
# two teammates' final items never passes 0.4 (one side excepted: five players
# holding three or four Bracers each, eight minutes in). On the sides where
# everybody builds boots, or everybody builds Bracers, it sits above 0.9.
#
# A side has matching builds when at least UNIFORM_MIN_PLAYERS of its players
# each share, on average, at least UNIFORM_MIN_SIMILARITY of their items with
# the others in the group. Inventories of fewer than UNIFORM_MIN_ITEMS items
# are left out: two empty inventories are not a shared build.
UNIFORM_MIN_PLAYERS = 4
UNIFORM_MIN_ITEMS = 2
UNIFORM_MIN_SIMILARITY = 0.6


def build_similarity(a, b) -> float:
    """Share of items two final builds have in common, counting copies:
    items held by both over items held by either (0.0 to 1.0)."""
    ca, cb = Counter(a), Counter(b)
    either = sum((ca | cb).values())
    return sum((ca & cb).values()) / either if either else 0.0


def uniform_group(builds: list) -> list[int]:
    """Indexes of the players on one side whose final builds match each
    other, or [] when fewer than UNIFORM_MIN_PLAYERS do.

    Starts from every player with a build and drops the one least like the
    rest until everyone left shares, on average, UNIFORM_MIN_SIMILARITY of
    their items with the others. A human who queued with four scripted
    accounts falls out of the group; the four stay."""
    group = [i for i, b in enumerate(builds) if len(b) >= UNIFORM_MIN_ITEMS]
    while len(group) >= UNIFORM_MIN_PLAYERS:
        fit = {
            i: sum(build_similarity(builds[i], builds[j]) for j in group if j != i) / (len(group) - 1)
            for i in group
        }
        worst = min(group, key=lambda i: fit[i])
        if fit[worst] >= UNIFORM_MIN_SIMILARITY:
            return group
        group.remove(worst)
    return []


def active_items(p: dict) -> list:
    """List form of active_slugs (kept for callers that count items)."""
    return list(active_slugs(p))


def nw_gold(s: str | None) -> int | None:
    """Dotabuff net worth strings ('11.5k', '156', '-') -> gold."""
    if not s or s == "-":
        return None
    s = s.strip().lower()
    try:
        if s.endswith("k"):
            return int(round(float(s[:-1]) * 1000))
        return int(round(float(s)))
    except ValueError:
        return None


def dur_to_s(d: str | None) -> int | None:
    if not d:
        return None
    parts = d.split(":")
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return None


# ---- short ranked games (the win-rate signature) ----
# The newer accounts buy ordinary items, so builds no longer identify them.
# What they cannot hide is the result sheet: ranked games that end between
# ten and twenty minutes, lost (or won) almost every time. An honest player
# sees few ranked games that short and wins about half of them; losing 27 of
# 30 by chance has a probability near 4 in a million.
SHORT_RANKED_MIN_SECS = 600
SHORT_RANKED_MAX_SECS = 1200
THROW_MIN_GAMES = 30
THROW_MAX_WIN_RATE = 0.10
BOOST_MIN_WIN_RATE = 0.90


def is_short_ranked(lobby: str | None, secs: int | None) -> bool:
    """A ranked game that ended between ten and twenty minutes."""
    return (
        (lobby or "").strip().lower() == "ranked"
        and secs is not None
        and SHORT_RANKED_MIN_SECS <= secs < SHORT_RANKED_MAX_SECS
    )


def short_ranked_role(games: int, wins: int) -> str | None:
    """'thrower' (loses nearly all of them), 'boosted' (wins nearly all of
    them) or None, over an account's short ranked games."""
    if games < THROW_MIN_GAMES:
        return None
    rate = wins / games
    if rate <= THROW_MAX_WIN_RATE:
        return "thrower"
    if rate >= BOOST_MIN_WIN_RATE:
        return "boosted"
    return None


# ---- games that end on the fifteen-minute mark ----
# Ten times as many archived games end in the twenty seconds after 15:00 as in
# the twenty before it: a full party can end a game there. Across accounts
# with party-of-five games, about 0.5% of those games end in that minute. The
# accounts below end a fifth or more of theirs there, at an ordinary win
# rate and mostly in the unranked queue: two of the network's parties meeting
# and stopping as soon as the game allows.
FIFTEENTH_MIN_SECS = 900
FIFTEENTH_MAX_SECS = 960
TIMED_MIN_GAMES = 30
TIMED_MIN_SHARE = 0.20


def is_matchmaking(lobby: str | None) -> bool:
    """Public matchmaking, ranked or not (no bot, practice or cup lobbies)."""
    return (lobby or "").strip().lower() in ("normal", "ranked")


def in_fifteenth_minute(secs: int | None) -> bool:
    """A game that ended between 15:00 and 15:59."""
    return secs is not None and FIFTEENTH_MIN_SECS <= secs < FIFTEENTH_MAX_SECS


def is_timed_account(party5_games: int, fifteenth_minute_games: int) -> bool:
    """True when an account's party-of-five games end on the fifteen-minute
    mark far too often: at least TIMED_MIN_GAMES of them, making up at least
    TIMED_MIN_SHARE of all its party-of-five matchmaking games."""
    return (
        fifteenth_minute_games >= TIMED_MIN_GAMES
        and party5_games > 0
        and fifteenth_minute_games / party5_games >= TIMED_MIN_SHARE
    )
