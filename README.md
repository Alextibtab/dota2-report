# Dota 2 Bot-Lobby / Hour-Farm Investigation

Scrapes Dotabuff (and enriches via OpenDota) to document arranged bot
lobbies that farm game-hours across several regions, and renders a static
Astro + Tailwind report site.

## What the data shows

- 16,726 bot lobbies across 10,631 accounts and 35 campaigns
  (Jul 2022 – Oct 2026). 2,671 of those accounts have their own archived
  games matching the build patterns, and 2,035 stacks appear in more than
  one game.
- The network queues as two complete five-player parties at once, so the
  matchmaker pairs them together. A lobby of two complete 5-stacks that
  contains an account already linked to the network counts in full: all
  ten players are bots, even when their final builds look ordinary.
- Builds still identify the older scripts: stacked boots, early-game
  items (drums, blink daggers, bracers), several copies of one item, or
  empty inventories. A build flags a side; the lobby is the unit.
- OpenDota replay parsing supplies party ids where the replay survives;
  where it has expired, parties are inferred from team grouping and
  marked unverified.
- Participating accounts accrued roughly 162k player-hours across the
  campaigns.

## Pipeline

```
# 1. browser session (needed for dotabuff /matches pages): log into dotabuff,
#    DevTools -> Network -> click any request -> "Copy as cURL (bash)", then:
python3 scraper.py session --from-curl "<pasted cURL string>"

# 2. scrape a player: overview, all match list pages, records + archive of
#    heroes/items/trends/scenarios/achievements/activity (resumable)
python3 scraper.py player <account_id>

# 3. deep-scrape match pages (all 10 players, items, region) for the
#    hour-farm matches; stores data/matches/<id>.json (resumable)
python3 scraper.py matches <account_id>            # --all for every match

# 4. OpenDota: submit parse jobs, poll, store party/account data
#    (key via OPENDOTA_API_KEY env var, or opendota.json — see opendota.json.example;
#    both are gitignored, never commit them)
python3 scraper.py opendota <account_id>

# 5. collate unique players from farm lobbies -> data/network/players.json
python3 scraper.py network <account_id>

# 6. scrape every collated player's profile (resumable, ~40s each)
python3 scraper.py scrape-network <account_id> --min-games 1
#    --probe initializes profiles fast (overview + first page); --tabs also
#    archives records/heroes/items/trends/scenarios/achievements/activity

# 7. re-enrich matches that still have anonymous roster slots (OpenDota
#    game-coordinator details come back even after replays expire)
python3 scraper.py anon-reparse

# 8. download item/hero icons, avatars, rank medals into site/public
python3 scraper.py assets
#    fill avatar gaps the overview scrape could not cover (Steam XML -> OpenDota);
#    resumable, skips files that already exist:
python3 scraper.py avatars

# 9. build the report site
python3 build_data.py        # scraped data -> site/src/data/*.json
cd site && deno install --allow-scripts && deno task build
```

There is also a one-shot expansion loop that chains collate -> archive ->
deep scrape -> enrich for N rounds:

```
python3 scraper.py auto --start-account <account_id> --rounds 3 --deep-limit 8
# keep it running instead: sweeps, archives, deep-scrapes, enriches and
# rebuilds round after round (Ctrl-C / cancel the job to stop):
python3 scraper.py auto --start-account <account_id> --forever --pause 600
```

`make_spreadsheets.py` exports bot_network.xlsx + players.csv + matches.csv
from the built site data (needs the venv with openpyxl).

## Raw page archive (the evidence layer)

Every page the scraper fetches is kept as raw HTML (`data/players/<id>/raw/`,
`data/matches/<id>.html`) — the original bytes prove what Dotabuff served at
scrape time, even if profiles later go private. The parsed JSON used by the
report is a small fraction of that (about 1 GB vs 10 GB), so the raw pages
are packed into zstd tars and read on demand:

```
python3 tools/archive_raw.py assets             # cache the original CSS/fonts/icons the pages reference
python3 tools/archive_raw.py compress --delete  # pack raw HTML into data/archive/*.tar.zst, drop the originals
python3 tools/archive_raw.py verify             # zstd checksum + member check against the manifest
python3 tools/archive_raw.py extract <account_id>/raw/overview.html --out /tmp
python3 tools/archive_raw.py view               # browse at http://localhost:8787
```

The viewer serves archived pages with the cached Dotabuff stylesheet applied
(fetching and caching anything still missing from the live CDN once), strips
scripts/ads, and links out to the live Dotabuff page. Archived pages survive
offline once the CSS/fonts/icons are in the cache.

## Layout

- `scraper.py` — all scraping / enrichment / collation commands
- `dotabuff/` — HTTP client (curl_cffi TLS impersonation + cookies) and parsers
- `detection.py` — bot-build detection: single source of truth for item
  slugs and heuristics, shared by `scraper.py` and `build_data.py`
- `build_data.py` — collates scraped JSON into site data + `/build` histograms
- `tools/archive_raw.py` — raw-page archive: asset cache, compression, viewer
- `deno.jsonc` / `deno.lock` — workspace config and lockfile (site is a member)
- `data/players/<id>/raw/` — raw HTML archive of every page
- `data/players/<id>/parsed/` — overview.json, matches.json, records.json
- `data/matches/<id>.json` + `<id>.opendota.json` — match pages + OpenDota
- `data/archive/` — compressed raw-page tars + manifest (see above)
- `data/page-assets/` — cached CSS/fonts/icons for viewing archived pages
- `site/` — Astro + Tailwind (Deno 2 runtime), static output in `site/dist`
- `site/serve.ts` — static server + job API (`POST /api/jobs`, `POST /api/jobs/<id>/cancel`)
- `site/static/live.html` — **/live** dashboard: progress bars, counters, log tails, cancel
- `site/static/review.html` — **/review** case desk: low-confidence matches and players,
  verdicts saved to `data/network/review_verdicts.json`
- `make-deploy-snapshot.sh` — builds `site/dist` and mirrors it to `site/dist-deploy`
- `deploy.sh` — builds and deploys the static site to Deno Deploy

Jobs write structured progress to `data/progress/job-<id>.json` (page counters,
match counts, OpenDota phases) which the server merges into `/api/jobs`; the
live page polls it every second. Every successful job auto-rebuilds the
dataset + Astro site, so the report always reflects the latest scrape.

## Notes

- Dotabuff hides match lists behind login; `session.json` (gitignored)
  carries the browser cookies. cf_clearance is tied to the browser's
  user-agent, which `session --from-curl` captures automatically.
- Keep request rates polite (2-4.5s jitter, backoff on 403/429).
- OpenDota free keys: 60 calls/min; parse requests count as 10 calls.
- Python deps: `pip install -r requirements.txt` (`make_spreadsheets.py`
  additionally needs openpyxl, also listed there). The raw archive tooling
  needs GNU tar and `zstd`.
- `data/`, `site/dist/` and generated JSON are gitignored and stay local —
  only `data/network/excluded.json` (hand-curated exclusions) is tracked.
- Manual review: while `deno task serve` is running, `/review` presents low-confidence
  matches (structural, weak-evidence and unclassified candidates) and players (quarantined
  accounts, repeat participants). Verdicts — likely bot, not a bot, or later — are written
  to `data/network/review_verdicts.json` and applied on the next rebuild: `bot` force-confirms
  a lobby or account, `not-bot` removes it, `later` keeps it in the queue. The exclude
  buttons on player and match pages write to `data/network/review.json`; `/live` shows that
  filter list. Fold permanent exclusions into `excluded.json`.
- Deploys are static: `bash deploy.sh` builds `site/dist-deploy` (the static
  directory configured on the Deno Deploy app), stages it outside the repo
  (the CLI excludes generated files via `.gitignore`) and runs
  `deno deploy --prod`. Authenticate once via the `deno deploy` browser flow
  (token in the system keyring) or `DENO_DEPLOY_TOKEN`. Client-side JSON is
  written as `report-data/**.json.gz` and inflated with `DecompressionStream`,
  keeping the deployment (~812 MiB) under Deno Deploy's 1 GiB limit; the build
  script fails if that budget is exceeded.

## License

The code in this repository is MIT-licensed (see LICENSE). Scraped Dotabuff
pages, Steam avatars and Dotabuff/Valve icons remain the property of their
owners and are kept locally as evidence only — they are not distributed with
the repository.
