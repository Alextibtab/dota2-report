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
# `spa` makes the host answer an unknown path with the home page instead of a
# 404. The home page forwards the old per-record addresses (/matches/123,
# /players/123) to the shared pages (/match/?id=123, /player/?id=123).
#
# Auth: `deno deploy` stores its token in the system keyring on first use, or
# set DENO_DEPLOY_TOKEN.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")" && pwd)
ORG=$(python3 -c "import json;print(json.load(open('$ROOT/site/deno.json'))['deploy']['org'])")
APP=$(python3 -c "import json;print(json.load(open('$ROOT/site/deno.json'))['deploy']['app'])")

bash "$ROOT/make-deploy-snapshot.sh"

STAGE=${DEPLOY_STAGE:-/tmp/opencode/deploy-site}
rm -rf "$STAGE"
mkdir -p "$STAGE/site"
cp -a "$ROOT/site/dist-deploy" "$STAGE/site/dist-deploy"
cat > "$STAGE/deno.json" <<EOF
{
  "deploy": {
    "org": "$ORG",
    "app": "$APP",
    "runtime": {
      "type": "static",
      "cwd": "./site/dist-deploy",
      "spa": true
    }
  }
}
EOF

cd "$STAGE"
deno deploy --prod --org "$ORG" --app "$APP"
