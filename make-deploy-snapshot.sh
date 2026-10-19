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

# Deno Deploy caps a deployment at 1 GiB. Client JSON ships gzipped
# (report-data/**.json.gz, inflated by the pages), which keeps the current
# payload around 0.8 GiB; fail loudly here if a future rebuild outgrows it.
BYTES=$(du -sb dist | cut -f1)
echo "build ready: site/dist ($((BYTES / 1048576)) MiB)"
if [ "$BYTES" -gt 1073741824 ]; then
  echo "ERROR: site/dist exceeds Deno Deploy's 1 GiB deployment limit" >&2
  exit 1
fi
