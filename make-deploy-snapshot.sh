#!/usr/bin/env bash
# Build the Astro site for static hosting (output: site/dist/), then mirror it
# to site/dist-deploy/ — the static directory configured on the Deno Deploy app
# (alextibtab/account-tracking).
#
# Deploy with: bash deploy.sh
set -e
cd "$(dirname $0)/site"

deno task build

# The deploy directory is a copy, so a local preview keeps serving site/dist
# while the Deno Deploy app gets exactly the path it expects.
rm -rf dist-deploy
cp -a dist dist-deploy

# Avatars are stored at Steam's 184 px for every account ever looked at; the
# deploy copy keeps the listed accounts' and carries them at 96 px (the
# largest one shown is 72 px).
python3 ../tools/shrink_avatars.py dist-deploy/assets/avatars src/data/ids.json

# Deno Deploy caps a deployment at 1 GiB, and its upload gave out at 520,000
# files (Dec 2026; 38,000 had worked). What keeps the site inside both:
# client JSON ships gzipped (report-data/**.json.gz, inflated by the pages),
# matches and accounts share one page each (/match/?id=, /player/?id=) with
# their records packed into bundles, and the avatars above are trimmed. That
# is about 0.45 GiB in 38,000 files at 406,000 matches; fail loudly here if a
# future rebuild outgrows either.
BYTES=$(du -sb dist-deploy | cut -f1)
FILES=$(find dist-deploy -type f | wc -l)
echo "build ready: site/dist-deploy ($((BYTES / 1048576)) MiB, $FILES files)"
if [ "$FILES" -gt 60000 ]; then
  echo "ERROR: site/dist-deploy has $FILES files; the Deno Deploy upload is only known to work up to about 38,000" >&2
  exit 1
fi
if [ "$BYTES" -gt 1073741824 ]; then
  echo "ERROR: site/dist-deploy exceeds Deno Deploy's 1 GiB deployment limit" >&2
  exit 1
fi
