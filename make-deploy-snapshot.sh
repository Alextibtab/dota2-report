#!/usr/bin/env bash
# Build the Astro site for static hosting (output: site/dist/).
# Deploy from site/ with:
#   deno deploy create --source local --app <name> \
#     --runtime-mode static --static-dir dist \
#     --do-not-use-detected-build-config --prod
# (re-deploys later: deno deploy --prod)
set -e
cd "$(dirname $0)/site"

deno task build

echo "build ready: site/dist ($(du -sh dist | cut -f1))"
