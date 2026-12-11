#!/usr/bin/env bash
# Deploy the prebuilt site to Deno Deploy.
#
# The app is configured with static directory `site/dist-deploy`. The CLI
# applies .gitignore when it collects files, which excludes the generated site,
# so the deployment is staged outside the repo and the app config is pinned in
# the staged deno.json: static runtime, no remote install/build. That keeps the
# upload to the prebuilt assets and avoids rebuilding Astro on the builder
# (the builder does not have the scraped data).
#
# Deno Deploy takes an upload at about 6.5 files a second and cancels a
# revision after 5 minutes, so tools/deploy_staged.py sends a large change in
# instalments: preview revisions of 1,500 new files each, then the production
# deploy. A change of under 1,500 files is one production deploy as before.
#
# `spa` in the staged config makes the host answer an unknown path with the
# home page instead of a 404. The home page forwards the old per-record
# addresses (/matches/123, /players/123) to the shared pages (/match/?id=123,
# /player/?id=123).
#
# Auth: `deno deploy` stores its token in the system keyring on first use, or
# set DENO_DEPLOY_TOKEN.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
ORG=$(python3 -c "import json;print(json.load(open('$ROOT/site/deno.json'))['deploy']['org'])")
APP=$(python3 -c "import json;print(json.load(open('$ROOT/site/deno.json'))['deploy']['app'])")

bash "$ROOT/make-deploy-snapshot.sh"

python3 "$ROOT/tools/deploy_staged.py" "$ROOT/site/dist-deploy" "$ORG" "$APP"
