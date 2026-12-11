#!/usr/bin/env python3
"""Deploy site/dist-deploy to Deno Deploy in instalments.

One deploy cannot carry a big change (all measured in Dec 2026, free plan):
a revision is cancelled after 5 minutes, a 38,000-file upload was still at
file 2,100 by then, and an upload of 1,500 small files is rejected within
seconds, while 880 go through in half a minute. Deno does keep the files of
every revision that completed, and skips them next time.

So when more than CHUNK files are new, this uploads them CHUNK at a time as
preview revisions (never routed to production), and then deploys the whole site
to production, by which point nearly everything is already there.

Which files Deno already has is remembered in data/progress/deploy-uploaded.json
(their SHA-256), so an interrupted run carries on where it stopped and a later
deploy only sends what changed.

Usage: python3 tools/deploy_staged.py <built site dir> <org> <app>
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data" / "progress" / "deploy-uploaded.json"
STAGE = Path(os.environ.get("DEPLOY_STAGE", "/tmp/opencode/deploy-site"))
SITE_DIR = "site/dist-deploy"  # the static directory configured on the app
CHUNK = 800
MIN_SECONDS_BETWEEN_DEPLOYS = 60
# a failed upload is tried again after these pauses (seconds), in case it was
# a dropped connection or the plan's limit on builds per hour
RETRY_PAUSES = [60, 300, 900]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_stage(src: Path, files: list[str], org: str, app: str) -> None:
    """A deployable folder holding `files` (paths relative to src). The app
    config is pinned here: static, no build, and unknown paths answered with
    the home page, which forwards the old per-record addresses."""
    shutil.rmtree(STAGE, ignore_errors=True)
    site = STAGE / SITE_DIR
    for rel in files:
        dst = site / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / rel, dst)
    (STAGE / "deno.json").write_text(json.dumps({
        "deploy": {
            "org": org,
            "app": app,
            "runtime": {"type": "static", "cwd": f"./{SITE_DIR}", "spa": True},
        },
    }, indent=2) + "\n")


_last_start = 0.0


def deno_deploy(org: str, app: str, prod: bool, what: str) -> bool:
    """Run one deploy of the staged folder, spaced out from the one before and
    tried again if it fails."""
    global _last_start
    cmd = ["deno", "deploy", "--org", org, "--app", app]
    if prod:
        cmd.insert(2, "--prod")
    for attempt, pause in enumerate([0, *RETRY_PAUSES], start=1):
        wait = max(pause, MIN_SECONDS_BETWEEN_DEPLOYS - (time.time() - _last_start))
        if wait > 0:
            time.sleep(wait)
        _last_start = time.time()
        again = f" (attempt {attempt})" if attempt > 1 else ""
        print(f"\n[{time.strftime('%H:%M:%S')}] {what}{again}", flush=True)
        if subprocess.run(cmd, cwd=STAGE).returncode == 0:
            return True
    return False


def main() -> int:
    if len(sys.argv) != 4 or not Path(sys.argv[1]).is_dir():
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    src, org, app = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]
    files = sorted(str(p.relative_to(src)) for p in src.rglob("*") if p.is_file())
    hashes = {rel: sha256(src / rel) for rel in files}
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if state.get("app") != f"{org}/{app}":
        state = {"app": f"{org}/{app}", "hashes": []}
    uploaded = set(state["hashes"])

    def remember(rels: list[str]) -> None:
        uploaded.update(hashes[r] for r in rels)
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps({"app": f"{org}/{app}", "hashes": sorted(uploaded)}))

    # one representative per content hash: Deno stores a file once per hash.
    # Largest first, so the record bundles go up before the avatars: a site
    # with every page working and some avatars missing is the better half-way
    # state if the run is interrupted.
    pending, seen = [], set(uploaded)
    for rel in sorted(files, key=lambda r: (-(src / r).stat().st_size, r)):
        if hashes[rel] not in seen:
            seen.add(hashes[rel])
            pending.append(rel)
    print(f"{len(files)} files, {len(pending)} not uploaded yet", flush=True)

    part = 0
    parts = max(0, (len(pending) - 1) // CHUNK)
    while len(pending) > CHUNK:
        part += 1
        chunk, pending = pending[:CHUNK], pending[CHUNK:]
        # every revision needs a home page to be a site at all
        stage_files = chunk if "index.html" in chunk else ["index.html", *chunk]
        write_stage(src, stage_files, org, app)
        if not deno_deploy(org, app, False, f"preview upload {part} of {parts}: {len(chunk)} files"):
            print(f"preview upload {part} failed; run again to carry on from here", file=sys.stderr)
            return 1
        remember(chunk)

    write_stage(src, files, org, app)
    if not deno_deploy(org, app, True, f"production deploy: {len(files)} files, {len(pending)} new"):
        print("production deploy failed; run again to retry it", file=sys.stderr)
        return 1
    remember(files)
    return 0


if __name__ == "__main__":
    sys.exit(main())
