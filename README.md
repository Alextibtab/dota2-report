# Dota 2 Bot-Lobby / Hour-Farm Investigation

Scrapes Dotabuff (and enriches via OpenDota) to document arranged bot
lobbies that farm game-hours across several regions, and renders a static
Astro + Tailwind report site.

## What the data shows

As of the 10 Nov 2026 build (`python3 build_data.py` prints the current numbers):

- 17,173 flagged games out of 19,100 examined, Jul 2022 – Oct 2026, in
  three kinds:
  - **bot-like builds** (15,254): several players on a team finish with
    stacked boots, copies of one item, a fixed early-game kit or nothing.
    Games with this signature last about 41 minutes and are mostly unranked.
  - **suspiciously short games** (1,232), two signatures:
    - a ranked game over inside twenty minutes whose losing team is mostly
      accounts that lose nearly every such game (806 accounts have 30+ of
      those games and won 10% or fewer);
    - a game that ends between 15:00 and 15:59 where 3+ players on a team
      end a fifth or more of their five-stack games in that minute (542
      accounts; the usual share is about 0.5%, and ten times as many archived
      games end in the 20 seconds after 15:00 as in the 20 before).
  - **same accounts again** (687): nothing in the game itself, but it was
    played by accounts flagged in other games.
- 6,446 accounts are named: 4,336 with strong signs (a bot-like build in 3+
  games, the short-ranked losing streak, or the 15-minute habit) and 2,110
  with some signs (a bot-like build in 1–2 games, or 5+ flagged games).
  Another 4,708 accounts were in the same games and show nothing of their
  own; they are counted and never named.
- Association does not chain. Only an account with signs of its own can
  pull another lobby in, so a human stack matched against the network once
  cannot carry the label into its other games.
- Party sizes come from OpenDota's match details (no replay parse needed)
  and exist for 16,096 of the games on disk.
- The rules have not been run against a random sample of ordinary matches,
  so there is no measured false-positive rate yet. The site says so, and is
  written as data for others to look into, not as a verdict.

In the code the tiers are `confirmed` / `probable` / `unverified` and the
kinds are `scripted` / `short` / `linked`; the site shows them as strong
signs / some signs, and bot-like builds / suspiciously short / same accounts
again.

### The "builds" focus

Since 15 Nov 2026 `site/site.config.json` carries `"focus": "builds"`, which
narrows the published site to one kind of evidence: a team whose players
finished on matching builds. Short games and repeat accounts cannot tell a
script from people throwing for fun, so they are set aside for now.

- The rule (`detection.uniform_group`, `uniform-builds` in `lobby_rules`):
  at least 4 players on a side, each holding 2+ items, each sharing on
  average 60% or more of their items with the others in the group (items
  held by both over items held by either, copies counted). The player least
  like the rest is dropped until that holds or fewer than 4 remain.
- In the control sample no ordinary side comes close: the average overlap
  between teammates stays under 0.4 on all 6,000 sides but one (five players
  on three or four Bracers each).
- Kinds become `boots` (the matching builds are nothing but boots) and `kit`
  (any other shared build); the site shows them as nothing but boots /
  matching items.
- An account is named only when its own build was part of the match:
  `confirmed` at 3+ such games, `probable` at 1-2. Being on such a team with
  a different build is counted, not named. Archived games without a lobby on
  disk no longer count: there is no team to compare the build with.
- Nothing already collected is thrown away: the full classification still
  runs first over what is on disk and stays in `data/report.sqlite` (see
  below). Remove the `focus` key and rebuild to publish every kind of
  evidence again.
- The scraper follows the focus. `data/network/involved.json` lists only the
  accounts from teams with matching builds, most matches first, plus the
  builds seen matching 5+ times. `scraper.py harvest` fetches histories in
  that order and, from each history, only the games the account finished on
  stacked boots, nothing but boots, a drum/blink kit (about nine in ten of
  those on disk are a matching lobby) or one of the listed builds (roughly
  four in ten). Thrown ranked games and 15-minute games are no longer
  fetched.

### Names and avatars

`python3 scraper.py profiles` re-reads the public Steam profile of every
account with a page (no key, no OpenDota calls, about one a second) into
`data/network/profiles.json` and replaces avatars that changed. The next
build shows the current name everywhere and keeps the older ones under
"Also played as". Profiles checked in the last 7 days are skipped
(`--force` to redo them, `--all` for every followed account).

Steam refuses lookups (429) for long stretches after a couple of thousand
at four a second, which is why the default is one a second. On a refusal
the command pauses every worker (30 seconds, doubling to 30 minutes) and
carries on when Steam answers again; accounts it gave up on are picked up
by the next run.

## The Power Treads list

`data/exports/power_treads_all_ten_players.txt` is every account that could
be identified in a game where all ten players finished with two or more
Power Treads: 22,913 account IDs, one per line, from 250,538 games played
between 24 April 2025 and 15 November 2026 (as of the 16 Nov 2026 build).

- The IDs are Dota 2 account IDs, the 32-bit Steam account ID that Dotabuff
  and OpenDota use in their URLs. Add 76561197960265728 for the 64-bit
  SteamID.
- An account is on the list when it is named on the scoreboard of one of
  those games (22,730 accounts), or when the game appears in the account's
  own match history although its scoreboard slot is anonymous (183).
- About 1.4 million of the 2.5 million player slots in those games are
  anonymous and cannot be tied to an account, so the list is a floor, not
  the full roster.
- It is narrower than the site: accounts flagged only for some other shared
  build are not on it.

## Pipeline

```
# 1. browser session (needed for dotabuff /matches pages): log into dotabuff,
#    DevTools -> Network -> click any request -> "Copy as cURL (bash)", then:
python3 scraper.py session --from-curl "<pasted cURL string>"

# 2. scrape a player: overview, all match list pages, records (resumable).
#    Only the parsed JSON is kept, not the pages themselves.
python3 scraper.py player <account_id>
#    --source opendota takes the whole match history from OpenDota in one
#    call instead of up to 50 Dotabuff pages (the overview still comes
#    from Dotabuff)

# 3. fetch the full record (all 10 players, items, region) of the account's
#    scripted-build games and its newest thrown ranked games;
#    stores data/matches/<id>.json (resumable)
python3 scraper.py matches <account_id>            # --all for every match
#    --source opendota builds the same record from OpenDota's match JSON,
#    with no Dotabuff request: use it for volume.

# 4. OpenDota: submit parse jobs, poll, store party/account data
#    (key via OPENDOTA_API_KEY env var, or opendota.json — see opendota.json.example;
#    both are gitignored, never commit them)
python3 scraper.py opendota <account_id>

# 5. collate unique players from farm lobbies -> data/network/players.json
python3 scraper.py network <account_id>

# 6. scrape every collated player's profile (resumable, ~40s each)
python3 scraper.py scrape-network <account_id> --min-games 1
#    --probe initializes profiles fast (overview + first page)

# 7. re-enrich matches that still have anonymous roster slots (OpenDota
#    game-coordinator details come back even after replays expire)
python3 scraper.py anon-reparse

# 8. download item/hero icons, avatars, rank medals into site/public
python3 scraper.py assets
#    fill avatar gaps the overview scrape could not cover (Steam XML -> OpenDota);
#    resumable, skips files that already exist:
python3 scraper.py avatars

# 9. build the report site
python3 build_data.py        # scraped data -> site data, page payloads, data/report.sqlite
cd site && deno install --allow-scripts && deno task build
```

The scraper keeps only the parsed JSON, so a parser fix reaches new scrapes
only. For the older pages packed into `data/archive/`, extract them and run
`python3 scraper.py reparse` (`--dry-run` reports what would change).

`python3 -m unittest discover -s tests -t .` runs the tests: detection rules,
lobby classification on synthetic lobbies, the OpenDota converters, and a
parser regression check against raw match pages extracted from the archive
(skipped when there are none on disk).

## Unattended collection (OpenDota only)

`harvest` is the loop to leave running. It makes no Dotabuff requests: names,
ranks, match histories and match records all come from OpenDota's API, under
a call budget (keyed calls are billed).

```
python3 scraper.py harvest --days 7 --daily-budget 30000 --total-budget 86000
```

Each round it (1) fetches the profile and whole match history of registry
accounts that have none, then of those Dotabuff cut off at 2,500 games,
(2) fetches the newest flagged-looking games of every archived account
(thrown ranked games, games ended at 15:00, strong builds; 40 of each per
account), newest first, and (3) rebuilds the data and the site so accounts
found in those games join the next round.

- An account that had no public games is asked again: always when the empty
  answer came from an old Dotabuff scrape, otherwise once it is
  `--recheck-private-days` old (7). People switch their match data on and
  off. A recheck that still finds nothing costs one call; `now_public` in
  the status file counts the ones that had games this time. The account's
  page says when it was last found without a public history, or that its
  history has not been fetched yet.
- Calls are counted per UTC day in `data/progress/opendota_calls.json`. When
  the day's budget is spent it sleeps until 00:00 UTC; when the total is
  spent it stops.
- After 15 failures in a row it waits 30 minutes; after four such waits with
  nothing succeeding it stops.
- `data/progress/harvest.json` is the status: phase, calls, counts, message.
- Stopping and rerunning resumes the same harvest (same window, same call
  count). `--fresh` starts a new one.

To host it for a week without a terminal:

```
systemd-run --user --unit dota-harvest --collect \
  --working-directory "$PWD" -p RuntimeMaxSec=8d \
  python3 scraper.py harvest --days 7 --daily-budget 30000 --total-budget 86000
journalctl --user -u dota-harvest -f      # follow it
systemctl --user stop dota-harvest        # stop it
```

## Control sample

```
python3 scraper.py control --n 3000 --accounts 400
python3 build_data.py
```

`control` draws random public matches from the last ~85 days (OpenDota's
`/publicMatches`, unranked and ranked queues) and the match histories of a
random draw of the accounts in them, into `data/control/`. The next data
build runs the same rules over them with nothing known in advance and writes
`data/build/control.json`: how many random games a build rule flags, and how
many random accounts would carry the short-ranked, fifteen-minute or
strong-build signature. The site quotes those numbers under "Stuff to keep
in mind". A flagged control game is not automatically a false positive (the
same accounts play public games), so read it as an upper bound.

## Naming anonymous players from Dotabuff

The two sites hide different players. In the 2,531 games held from both,
Dotabuff names 3,208 players that OpenDota shows as anonymous, and OpenDota
names 4,230 the other way round. The harvest only asks OpenDota, so:

```bash
python3 scraper.py fill-anonymous --dry-run     # count the games, fetch nothing
python3 scraper.py fill-anonymous --limit 500   # one page every 4-9 seconds
```

fetches the Dotabuff page of flagged games that still have anonymous players
(most anonymous players on a flagged team first) and keeps only the roster,
as `data/matches/<id>.dotabuff.json`. No raw HTML is stored. The next
`build_data.py` run merges it: a Dotabuff id is used only for a slot that is
still anonymous, never to replace one. It needs the Dotabuff session cookies
in `session.json`, stops after five failures in a row, and resumes on rerun.

## Dotabuff loop (older)

There is also a one-shot expansion loop that chains collate -> archive ->
deep scrape -> enrich for N rounds:

```
python3 scraper.py auto --start-account <account_id> --rounds 3 --deep-limit 8
# keep it running instead: sweeps, archives, deep-scrapes, enriches and
# rebuilds round after round (Ctrl-C / cancel the job to stop):
python3 scraper.py auto --start-account <account_id> --forever --pause 600
```

`make_spreadsheets.py` exports bot_network.xlsx + players.csv + matches.csv
from the last data build (needs the venv with openpyxl). The export lists
every registry account with its tier, including the ones the site does not
name: treat it as a working file.

## Querying the data

Every build also writes `data/report.sqlite` (`--no-db` skips it):

| table | one row per |
|---|---|
| `accounts` | registry account: tier, role, evidence counts (only what the site shows, under a focus) |
| `account_signals` | account the full rule set involves, focus or not: short-ranked sheet, 15-minute habit, games on classified sides |
| `lobbies` | game on disk: date, length, queue, what classified it (`kind`, full rules) and whether a team's builds match (`matching`: boots / kit) |
| `lobby_players` | player in a game: side, party size, final items, flags (full rules), and `matching` when their build is part of a matching group |
| `lobby_rules` | rule that fired on a side (full rules) |
| `account_games` | row of an account's own match history (about 6.8M) |

```
sqlite3 data/report.sqlite "SELECT tier, role, COUNT(*) FROM accounts GROUP BY 1, 2"
# what the "builds" focus set aside, by the kind the full rules gave it
sqlite3 data/report.sqlite "SELECT kind, COUNT(*) FROM lobbies WHERE kind IS NOT NULL AND matching IS NULL GROUP BY 1"
```

## Raw page archive (older scrapes only)

The scraper used to keep every page it fetched as raw HTML. It no longer
does: the pages ran to 56 GB against about 1 GB of parsed JSON, and nothing
in the build reads them. What was packed into zstd tars on 2026-10-18 is
still in `data/archive/` (about 270 MB) and can be read on demand:

```
python3 tools/archive_raw.py assets             # cache the original CSS/fonts/icons the pages reference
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
- `opendota_shape.py` — converts OpenDota match and history JSON to the
  shapes the Dotabuff parsers produce, so either source feeds the pipeline
- `detection.py` — item-build and short-ranked heuristics: single source of
  truth, shared by `scraper.py` and `build_data.py`
- `build_data.py` — classifies lobbies, assigns evidence tiers and writes
  the site data, the per-page payloads and `data/report.sqlite`
- `tests/` — unit tests (see above)
- `data/build/` — the full classified dataset of the last build, for local
  tools; never read by the site build
- `data/constants/` — OpenDota item/hero id tables (`scraper.py constants`)
- `tools/archive_raw.py` — raw-page archive of older scrapes: asset cache, viewer
- `deno.jsonc` / `deno.lock` — workspace config and lockfile (site is a member)
- `data/players/<id>/parsed/` — overview.json, matches.json, records.json
- `data/matches/<id>.json` + `<id>.opendota.json` — match pages + OpenDota
- `data/archive/` — compressed raw pages from older scrapes + manifest (see above)
- `data/page-assets/` — cached CSS/fonts/icons for viewing archived pages
- `site/` — Astro + Tailwind (Deno 2 runtime), static output in `site/dist`.
  Match, account and build pages are small static shells that
  fetch their record from `site/public/report-data/**.json.gz` (matches and
  accounts from bundles of about 100 kB), so the site builds in seconds and
  never loads the dataset
- `site/site.config.json` — site name, description, the contact link for
  corrections (the footer shows it only when `contact` is set) and the
  `focus` switch (see "The builds focus" above)
- `site/src/client/` — client code shared by those pages
- `make-deploy-snapshot.sh` — builds `site/dist` and mirrors it to `site/dist-deploy`
- `deploy.sh` — builds and deploys the static site to Deno Deploy

To look at the built site locally, serve `site/dist` with any static server,
for example `python3 -m http.server 8000 --bind 127.0.0.1 -d site/dist`.

## Notes

- Dotabuff hides match lists behind login; `session.json` (gitignored)
  carries the browser cookies. An empty match list ends an archive only on a
  page that is signed in or marked private; signed out, the account is left
  queued (`blocked`) and the scraper says to refresh the session. cf_clearance is tied to the browser's
  user-agent, which `session --from-curl` captures automatically.
- Keep request rates polite (2-4.5s jitter, backoff on 403/429).
- OpenDota free keys: 60 calls/min; parse requests count as 10 calls.
- Python deps: `pip install -r requirements.txt` (`make_spreadsheets.py`
  additionally needs openpyxl, also listed there). The raw archive tooling
  needs GNU tar and `zstd`.
- `data/`, `site/dist/` and generated JSON are gitignored and stay local —
  only `data/network/excluded.json` (hand-curated exclusions) is tracked.
- Manual review is done by editing two files, both applied on the next
  rebuild. `data/network/review.json` (`{"players": [...], "matches": [...],
  "builds": [...]}`) removes accounts, games and builds from the report.
  `data/network/review_verdicts.json` holds per-game and per-account verdicts:
  `bot` force-confirms a lobby or account and `not-bot` removes it. Fold
  permanent exclusions into `excluded.json`.
- Deploys are static: `bash deploy.sh` builds `site/dist-deploy` (the static
  directory configured on the Deno Deploy app), stages it outside the repo
  (the CLI excludes generated files via `.gitignore`) and deploys it with
  `tools/deploy_staged.py`. One upload cannot carry a big change (a revision
  is cancelled after 5 minutes, and an upload of 1,500 small files is
  rejected), so new files go up 800 at a time as preview revisions and a
  final `deno deploy --prod` makes the whole site live. Progress is kept in
  `data/progress/deploy-uploaded.json`: an interrupted run carries on from
  where it stopped, and a small change is a single production deploy. Run it
  from your own terminal: each step reads the login from the system keyring,
  which asks for a password once it has locked. Authenticate once via the
  `deno deploy` browser flow (token in the system keyring) or
  `DENO_DEPLOY_TOKEN`.
- Deno Deploy takes at most 1 GiB per deployment, and every new file costs
  upload time. What keeps the site small on both counts: client-side JSON is
  written as `report-data/**.json.gz` and inflated with
  `DecompressionStream`; matches and accounts share one page each
  (`/match/?id=<match id>`, `/player/?id=<account id>`) and their records are
  packed into 2,048 bundles each
  (`report-data/match-bundles/<id % 2048>.json.gz`, the same for
  `player-bundles`); and `tools/shrink_avatars.py` keeps only the listed
  accounts' avatars in the deploy copy, at 96 px. The build script fails
  above 1 GiB or 60,000 files. The app runs in
  single-page mode, so the old `/matches/<id>` and `/players/<id>` addresses
  land on the home page, which forwards them to the shared pages.

## License

The code in this repository is MIT-licensed (see LICENSE). Scraped Dotabuff
pages, Steam avatars and Dotabuff/Valve icons remain the property of their
owners and are kept locally as evidence only — they are not distributed with
the repository.
