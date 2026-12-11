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

# Avatars are stored at Steam's 184 px; the deploy copy carries them at 96 px
# (the largest one shown is 72 px), a quarter of the bytes.
python3 ../tools/shrink_avatars.py dist-deploy/assets/avatars

# Deno Deploy caps a deployment at 1 GiB. Three things keep it under that:
# client JSON ships gzipped (report-data/**.json.gz, inflated by the pages),
# matches and accounts share one page each (/match/?id=, /player/?id=) instead
# of a file per record, and the avatars above are shrunk. That is about
# 0.7 GiB at 406,000 matches; fail loudly here if a future rebuild outgrows it.
BYTES=$(du -sb dist-deploy | cut -f1)
echo "build ready: site/dist-deploy ($((BYTES / 1048576)) MiB)"
if [ "$BYTES" -gt 1073741824 ]; then
  echo "ERROR: site/dist-deploy exceeds Deno Deploy's 1 GiB deployment limit" >&2
  exit 1
fi
