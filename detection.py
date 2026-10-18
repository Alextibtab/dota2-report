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


def active_items(p: dict) -> list:
    # neutrals and the backpack strip are excluded — only the real item
    # build matters; capped to the 6 real inventory slots
    return sorted(
        i["slug"] for i in (p.get("items") or [])
        if i.get("slot") == "active" and i.get("slug") not in NEUTRAL_SLUGS
    )[:6]


def active_slugs(p: dict) -> tuple:
    slugs = [
        i["slug"] for i in (p.get("items") or [])
        if (not i.get("slot") or i.get("slot") == "active") and i["slug"] not in NEUTRAL_SLUGS
    ]
    return tuple(sorted(slugs[:6]))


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
