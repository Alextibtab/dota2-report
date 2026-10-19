#!/usr/bin/env bash
# Build the Astro site for static hosting (output: site/dist/), then mirror it
# to site/dist-deploy/ — the static directory configured on the Deno Deploy app
# (alextibtab/account-tracking).
#
# Deploy with: bash deploy.sh
set -e
cd "$(dirname $0)/site"

deno task build

# The deploy directory is a copy, so local `deno task serve` keeps serving
# site/dist while the Deno Deploy app gets exactly the path it expects.
rm -rf dist-deploy
cp -a dist dist-deploy

# Deno Deploy caps a deployment at 1 GiB. Client JSON ships gzipped
# (report-data/**.json.gz, inflated by the pages), which keeps the current
# payload around 0.8 GiB; fail loudly here if a future rebuild outgrows it.
BYTES=$(du -sb dist-deploy | cut -f1)
echo "build ready: site/dist-deploy ($((BYTES / 1048576)) MiB)"
if [ "$BYTES" -gt 1073741824 ]; then
  echo "ERROR: site/dist-deploy exceeds Deno Deploy's 1 GiB deployment limit" >&2
  exit 1
fi
