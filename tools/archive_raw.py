#!/usr/bin/env python3
"""Raw-page evidence archive: compression, asset caching and local viewing.

The scraper stores every Dotabuff page it fetches as raw HTML under
data/players/<id>/raw/ and data/matches/<id>.html. Nothing in the build
pipeline reads them again — they are the evidence layer: the original bytes
prove what Dotabuff served at scrape time, even if profiles later go private
or pages change. They are also big (about 10 GB versus 1.2 GB of parsed JSON),
so this tool packs them into zstd-compressed tars and can serve them locally
with the original Dotabuff stylesheets applied.

    python3 tools/archive_raw.py assets                # cache CSS/fonts/icons referenced by the pages
    python3 tools/archive_raw.py compress              # pack raw HTML into data/archive/ (originals kept)
    python3 tools/archive_raw.py compress --delete     # ... and remove the originals once verified
    python3 tools/archive_raw.py verify               # re-check every archive against the manifest
    python3 tools/archive_raw.py extract 811754290/raw/overview.html --out /tmp
    python3 tools/archive_raw.py view                  # browse the archive at http://localhost:8787

Layout (all under the gitignored data/ directory):

    data/archive/players-raw-0001.tar.zst   players/<id>/raw/*.html, sharded
    data/archive/matches-html-0001.tar.zst  matches/<id>.html, sharded
    data/archive/manifest.json              member lists + sizes (verify/lookup)
    data/page-assets/files/<host>/...       cached stylesheets, fonts, icons
    data/page-assets/manifest.json          url -> cached file

The viewer rewrites archived pages so that stylesheets and images load from
the cache (fetching and caching anything missing from the live CDN once, while
it is still online). External scripts/ads are stripped; links to Dotabuff
open the live site.

Requires GNU tar and the `zstd` binary. Asset fetching additionally uses
curl_cffi (already in requirements.txt) and, when present, session.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
PLAYERS = DATA / "players"
MATCHES = DATA / "matches"
ARCHIVE = DATA / "archive"
ASSETS = DATA / "page-assets"
MANIFEST = ARCHIVE / "manifest.json"
ASSET_MANIFEST = ASSETS / "manifest.json"
SESSION_FILE = ROOT / "session.json"

DOTABUFF_BASE = "https://www.dotabuff.com"
ZSTD_OPTS = "zstd -T0 -15 -q"
SHARD_SIZE = 1500

ASSET_EXTS = {".css", ".png", ".jpg", ".jpeg", ".svg", ".ico", ".webp", ".gif", ".woff", ".woff2", ".ttf", ".eot"}

# Hosts whose assets are cached / fetched on demand. Everything else is left
# as a live link (or replaced with a placeholder image) so archived pages
# never pull from ad/tracker domains.
ASSET_HOSTS = {
    "www.dotabuff.com",
    "steamcdn-a.akamaihd.net",
    "community.cloudflare.steamstatic.com",
}
FAST_HOSTS = {"steamcdn-a.akamaihd.net", "community.cloudflare.steamstatic.com"}

TRANSPARENT_GIF = "data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw=="

MIME = {
    ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8", ".json": "application/json",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".svg": "image/svg+xml", ".webp": "image/webp", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".eot": "application/vnd.ms-fontobject",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json(path: Path, default: dict) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(path)


# --------------------------------------------------------------- manifest ---


def load_manifest() -> dict:
    m = load_json(MANIFEST, {"version": 1, "archives": {}})
    m.setdefault("version", 1)
    m.setdefault("archives", {})
    return m


def member_index(manifest: dict) -> dict[str, str]:
    """member name -> archive file name (relative to data/archive)."""
    idx = {}
    for arc, info in manifest["archives"].items():
        for name in info.get("members", {}):
            idx[name] = arc
    return idx


def archive_members(path: Path) -> list[str]:
    r = subprocess.run(["tar", "--zstd", "-tf", str(path)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"tar -tf failed for {path}: {r.stderr.strip()}")
    return [ln for ln in r.stdout.splitlines() if ln]


def create_archive(base: Path, members: list[str], out: Path):
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".list") as fh:
        fh.write("\n".join(members) + "\n")
        listfile = fh.name
    try:
        subprocess.run(
            ["tar", "-C", str(base), f"--use-compress-program={ZSTD_OPTS}", "-cf", str(out), "--files-from", listfile],
            check=True,
        )
    finally:
        os.unlink(listfile)


def check_archive(path: Path, expected: set[str]) -> str | None:
    """zstd checksum + member set check. Returns an error string or None."""
    r = subprocess.run(["zstd", "-t", str(path)], capture_output=True, text=True)
    if r.returncode != 0:
        return f"zstd -t failed: {r.stderr.strip()[:200]}"
    actual = set(archive_members(path))
    missing = expected - actual
    extra = actual - expected
    if missing or extra:
        return f"member mismatch (missing {len(missing)}, unexpected {len(extra)}; e.g. {sorted(missing | extra)[:2]})"
    return None


# --------------------------------------------------------------- packing ---


def pending_members(manifest: dict) -> list[tuple[Path, str, Path]]:
    """Raw HTML on disk that is not in the manifest yet: (path, member, base)."""
    known = member_index(manifest)
    out = []
    for pdir in sorted(PLAYERS.iterdir()):
        raw = pdir / "raw"
        if not raw.is_dir():
            continue
        for f in sorted(raw.glob("*.html")):
            member = f"{pdir.name}/raw/{f.name}"
            if member not in known:
                out.append((f, member, PLAYERS))
    for f in sorted(MATCHES.glob("*.html"), key=lambda p: int(p.stem)):
        if f.name not in known:
            out.append((f, f.name, MATCHES))
    return out


def prefix_of(member: str) -> str:
    return "players-raw" if "/raw/" in member else "matches-html"


def cmd_compress(args):
    manifest = load_manifest()
    pending = pending_members(manifest)
    total_bytes = sum(p.stat().st_size for p, _, _ in pending)
    print(f"{len(pending)} raw HTML files not archived yet ({total_bytes / 1e6:.0f} MB)")
    if not pending:
        print("nothing to do")
        return

    for kind in ("players-raw", "matches-html"):
        items = [x for x in pending if prefix_of(x[1]) == kind]
        if not items:
            continue
        # group by base dir so one tar can pack all files of a shard
        for base in {x[2] for x in items}:
            group = [x for x in items if x[2] == base]
            for start in range(0, len(group), args.shard_size):
                chunk = group[start : start + args.shard_size]
                n = 1
                while (ARCHIVE / f"{kind}-{n:04d}.tar.zst").exists():
                    n += 1
                out = ARCHIVE / f"{kind}-{n:04d}.tar.zst"
                size_mb = sum(p.stat().st_size for p, _, _ in chunk) / 1e6
                print(f"creating {out.name}: {len(chunk)} files, {size_mb:.0f} MB raw ...", flush=True)
                if args.dry_run:
                    continue
                ARCHIVE.mkdir(parents=True, exist_ok=True)
                t0 = time.time()
                create_archive(base, [m for _, m, _ in chunk], out)
                members = {m: p.stat().st_size for p, m, _ in chunk}
                err = check_archive(out, set(members))
                if err:
                    sys.exit(f"ERROR: {out.name} failed verification ({err}); originals kept")
                compressed = out.stat().st_size / 1e6
                print(f"  ok: {compressed:.1f} MB compressed in {time.time() - t0:.0f}s")
                manifest["archives"][out.name] = {"members": members, "created": now()}
                save_json(MANIFEST, manifest)
                if args.delete:
                    for p, _, _ in chunk:
                        p.unlink()
                    print(f"  deleted {len(chunk)} originals")
    if args.dry_run:
        print("dry run: nothing written")
        return
    print(f"manifest: {MANIFEST}")


def cmd_verify(args):
    manifest = load_manifest()
    bad = 0
    for arc, info in sorted(manifest["archives"].items()):
        path = ARCHIVE / arc
        if not path.exists():
            print(f"MISSING {arc}")
            bad += 1
            continue
        err = check_archive(path, set(info.get("members", {})))
        print(f"{'ok  ' if not err else 'FAIL'} {arc} ({len(info.get('members', {}))} members){'  ' + err if err else ''}")
        bad += 1 if err else 0
    print(f"{len(manifest['archives'])} archives, {bad} problems")
    sys.exit(1 if bad else 0)


def find_member(member: str) -> str:
    manifest = load_manifest()
    idx = member_index(manifest)
    if member in idx:
        return idx[member]
    hits = [m for m in idx if m.endswith(member)]
    if len(hits) == 1:
        return idx[hits[0]]
    if not hits:
        sys.exit(f"member not found in any archive: {member}")
    sys.exit(f"ambiguous member {member!r}; matches: {hits[:5]}")


def cmd_extract(args):
    member = args.member
    if member.isdigit():
        member = f"{member}.html"
    arc = find_member(member)
    if args.out:
        dest = Path(args.out)
        if dest.is_dir():
            dest = dest / Path(member).name
        with open(dest, "wb") as fh:
            subprocess.run(["tar", "--zstd", "-xOf", str(ARCHIVE / arc), member], stdout=fh, check=True)
        print(f"{member}  <-  {arc}  ->  {dest}")
    else:
        subprocess.run(["tar", "--zstd", "-xOf", str(ARCHIVE / arc), member], check=True)


# ---------------------------------------------------------------- assets ---

_fetch_lock = threading.Lock()
_fetch_last = 0.0
_tls = threading.local()
_manifest_lock = threading.Lock()
_unsaved = 0
MIN_FETCH_INTERVAL = 0.1  # global spacing between request starts


def session_cookies():
    data = load_json(SESSION_FILE, {})
    return data.get("user_agent"), data.get("cookies") or {}


def _thread_session():
    """curl_cffi Session per thread: browser TLS fingerprint + connection reuse."""
    s = getattr(_tls, "session", None)
    if s is None:
        from curl_cffi import requests as cr

        _, cookies = session_cookies()
        s = cr.Session(impersonate="chrome")
        for k, v in cookies.items():
            s.cookies.set(k, v, domain="www.dotabuff.com", path="/")
        _tls.session = s
    return s


def live_fetch(url: str, timeout: int = 30) -> tuple[bytes, str] | None:
    """One polite live fetch (reuses the calling thread's connection)."""
    global _fetch_last
    ua, _ = session_cookies()
    headers = {"accept": "*/*"}
    if ua:
        headers["user-agent"] = ua
    with _fetch_lock:
        wait = MIN_FETCH_INTERVAL - (time.monotonic() - _fetch_last)
        if wait > 0:
            time.sleep(wait)
        _fetch_last = time.monotonic()
    try:
        r = _thread_session().get(url, headers=headers, timeout=timeout, allow_redirects=True)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    return r.content, r.headers.get("content-type", "")


def asset_local(url: str) -> Path:
    p = urlsplit(url)
    parts = [p.netloc.lower()] + [s for s in p.path.split("/") if s not in ("", ".", "..")]
    if not parts[-1:]:
        parts.append("index")
    name = parts[-1]
    if p.query:
        name += "__" + hashlib.sha1(p.query.encode()).hexdigest()[:8]
    parts[-1] = name
    safe = [re.sub(r"[^A-Za-z0-9._-]+", "_", s) or "_" for s in parts]
    return ASSETS / "files" / Path(*safe)


def asset_cached(url: str, manifest: dict) -> Path | None:
    info = (manifest.get("files") or {}).get(url)
    if not info:
        return None
    path = ASSETS / info["file"]
    return path if path.exists() else None


def _save_asset_manifest(manifest: dict):
    global _unsaved
    manifest["updated"] = now()
    save_json(ASSET_MANIFEST, manifest)
    _unsaved = 0


def fetch_asset(url: str, manifest: dict, save_now: bool = False) -> Path | None:
    host = urlsplit(url).netloc.lower()
    if host not in ASSET_HOSTS:
        return None
    with _manifest_lock:
        entry = (manifest.get("files") or {}).get(url)
    if entry:
        path = ASSETS / entry["file"]
        if path.exists():
            return path
    result = live_fetch(url)
    if not result:
        return None
    content, ctype = result
    path = asset_local(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    global _unsaved
    with _manifest_lock:
        manifest.setdefault("files", {})[url] = {
            "file": str(path.relative_to(ASSETS)),
            "size": len(content),
            "type": ctype,
            "fetched": now(),
        }
        _unsaved += 1
        if save_now or _unsaved >= 50:
            _save_asset_manifest(manifest)
    return path


CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""", re.I)
ATTR_RE = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")

# Reference scan via grep (C speed): first stage keeps attribute values,
# second pulls asset-looking URLs out of them. Plain-Python scanning of the
# ~10 GB of minified HTML takes minutes; this takes about a minute.
GREP_ATTRS = r'(src|href|data-src|srcset)="[^"]*"'
GREP_URLS = (
    r'(/|https?://)[A-Za-z0-9_./%~@:?&=+-]+'
    r'\.(css|png|jpg|jpeg|svg|ico|webp|gif|woff2?|ttf|eot)(\?[A-Za-z0-9_=&%~.+-]*)?'
)


def collect_refs(from_archives: bool) -> set[str]:
    if not from_archives:
        have_html = next(PLAYERS.glob("*/raw/*.html"), None) or next(MATCHES.glob("*.html"), None)
        if have_html is None:
            print("no raw HTML on disk (already compressed) — scanning the archives instead", flush=True)
            from_archives = True
    if from_archives:
        first = "for a in data/archive/*.tar.zst; do tar --zstd -xOf \"$a\"; done"
    else:
        first = f"grep -rhoE '{GREP_ATTRS}' data/players data/matches --include='*.html'"
    cmd = f"{first} | grep -aoE '{GREP_URLS}' | sort -u"
    r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, cwd=ROOT)
    if r.returncode not in (0, 1):
        sys.exit(f"reference scan failed: {r.stderr.strip()[:300]}")
    return {ln for ln in r.stdout.splitlines() if ln}


def absolute(value: str, base: str = DOTABUFF_BASE, page: str = "/") -> str | None:
    v = (value or "").strip()
    if not v or v.startswith(("data:", "javascript:", "mailto:", "#", "about:", "blob:")):
        return None
    if v.startswith("//"):
        return "https:" + v
    if v.startswith("/"):
        return base + v
    if v.startswith("http"):
        return v
    return urljoin(base + page.rstrip("/") + "/", v)


def scan_refs(values: set[str]) -> set[str]:
    found = set()
    for v in values:
        u = absolute(v)
        if u and Path(urlsplit(u).path).suffix.lower() in ASSET_EXTS:
            found.add(u)
    return found


def css_deps(css_url: str, css_text: str) -> set[str]:
    out = set()
    for m in CSS_URL_RE.finditer(css_text):
        u = absolute(m.group(2), DOTABUFF_BASE, urlsplit(css_url).path)
        if u and Path(urlsplit(u).path).suffix.lower() in ASSET_EXTS:
            out.add(u)
    return out


def fetch_wave(urls: list[str], manifest: dict, workers: int) -> tuple[dict, list[tuple[str, Path]]]:
    """Fetch a wave of assets in parallel. Returns counters + (css url, path) pairs."""
    from concurrent.futures import ThreadPoolExecutor

    stats = {"fetched": 0, "cached": 0, "failed": 0, "bytes": 0}
    css_done: list[tuple[str, Path]] = []
    done = 0
    total = len(urls)

    def work(url: str):
        cached = asset_cached(url, manifest)
        if cached:
            return url, cached, True
        return url, fetch_asset(url, manifest), False

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for url, path, was_cached in ex.map(work, urls):
            done += 1
            if path is None:
                stats["failed"] += 1
                print(f"  unavailable: {url}", flush=True)
            elif was_cached:
                stats["cached"] += 1
            else:
                stats["fetched"] += 1
                stats["bytes"] += path.stat().st_size
                if url.endswith(".css"):
                    css_done.append((url, path))
            if done % 100 == 0:
                print(
                    f"  {done}/{total} ({stats['fetched']} fetched, {stats['cached']} cached, "
                    f"{stats['bytes'] / 1e6:.1f} MB, {stats['failed']} failed)",
                    flush=True,
                )
    return stats, css_done


def cmd_assets(args):
    print("scanning raw HTML for asset references ...", flush=True)
    refs = scan_refs(collect_refs(args.from_archives))
    dotabuff = sorted(u for u in refs if urlsplit(u).netloc.lower() == "www.dotabuff.com")
    steam = sorted(u for u in refs if urlsplit(u).netloc.lower() in FAST_HOSTS)
    other = sorted(u for u in refs if u not in dotabuff and u not in steam)
    print(f"found {len(refs)} unique assets: {len(dotabuff)} dotabuff, {len(steam)} steam, {len(other)} other hosts", flush=True)
    if args.dry_run:
        for u in dotabuff[:15]:
            print(f"  {u}")
        print("  ...")
        print("dry run: nothing fetched")
        return

    manifest = load_json(ASSET_MANIFEST, {"files": {}})
    manifest.setdefault("files", {})
    totals = {"fetched": 0, "cached": 0, "failed": 0, "bytes": 0}

    def merge(st: dict):
        for k in totals:
            totals[k] += st[k]

    # stylesheets first, then the fonts/images they reference, then everything else
    css_urls = [u for u in dotabuff if u.endswith(".css")]
    st, css_done = fetch_wave(css_urls, manifest, args.workers)
    merge(st)
    deps: set[str] = set()
    for css_url, path in css_done:
        try:
            deps |= css_deps(css_url, path.read_text(errors="replace"))
        except OSError:
            pass
    dep_urls = sorted(u for u in deps if urlsplit(u).netloc.lower() in ASSET_HOSTS)
    rest = [u for u in dotabuff if u not in set(css_urls) and u not in set(dep_urls)]
    st, _ = fetch_wave(dep_urls, manifest, args.workers)
    merge(st)
    st, _ = fetch_wave(rest, manifest, args.workers)
    merge(st)
    if not args.no_steam:
        st, _ = fetch_wave(steam, manifest, max(args.workers, 6))
        merge(st)

    _save_asset_manifest(manifest)
    print(
        f"assets done: {totals['fetched']} fetched ({totals['bytes'] / 1e6:.1f} MB), "
        f"{totals['cached']} cached, {totals['failed']} unavailable",
        flush=True,
    )
    print(f"cache: {ASSETS}")


# ----------------------------------------------------------------- view ---

HTML_DOC = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>
body {{ font: 14px/1.5 system-ui, sans-serif; background:#1b2430; color:#dbe4ee; margin:0 }}
a {{ color:#7cc4ff; text-decoration:none }} a:hover {{ text-decoration:underline }}
header {{ position:sticky; top:0; background:#131a24; border-bottom:1px solid #2b3a4d; padding:10px 18px }}
header b {{ color:#fff }} header span {{ color:#7d8ea3; margin-left:10px }}
main {{ padding:18px; max-width:1100px }}
table {{ border-collapse:collapse; width:100% }} td, th {{ border-bottom:1px solid #263241; padding:5px 8px; text-align:left }}
th {{ color:#7d8ea3; font-weight:600 }} input {{ background:#0f151d; color:#dbe4ee; border:1px solid #33465c; padding:6px 9px; width:320px }}
.badge {{ color:#9fb2c7; font-size:12px }} code {{ color:#e5c15a }}
</style></head><body>
<header><b>raw archive</b><span>{title}</span></header><main>{body}</main>
<script>
const f = document.getElementById("filter");
if (f) f.addEventListener("input", () => {{
  const q = f.value.toLowerCase();
  document.querySelectorAll("tbody tr").forEach((tr) => {{
    tr.style.display = tr.textContent.toLowerCase().includes(q) ? "" : "none";
  }});
}});
</script></body></html>"""

PAGE_BANNER = (
    '<div style="position:sticky;top:0;z-index:9;background:#131a24;border-bottom:1px solid #2b3a4d;'
    'padding:6px 12px;font:12px/1.4 system-ui,sans-serif;color:#9fb2c7">'
    "archived Dotabuff page · <code>{file}</code> · "
    '<a href="{live}" target="_blank" rel="noopener" style="color:#7cc4ff">open live</a> · '
    '<a href="/" style="color:#7cc4ff">archive index</a></div>'
)


class Viewer:
    def __init__(self, port: int, do_fetch: bool):
        self.port = port
        self.do_fetch = do_fetch
        self.manifest = load_manifest()
        self.members = member_index(self.manifest)
        self.asset_manifest = load_json(ASSET_MANIFEST, {"files": {}})
        self.asset_manifest.setdefault("files", {})
        self.page_cache: dict[str, str] = {}
        self.by_player: dict[str, list[str]] = {}
        for m in self.members:
            pid, _, rest = m.partition("/")
            if rest.startswith("raw/"):
                self.by_player.setdefault(pid, []).append(rest[len("raw/"):])
        self.players: list[dict] = []
        for pdir in sorted(PLAYERS.iterdir()):
            ov = load_json(pdir / "parsed" / "overview.json", {})
            pages = set(self.by_player.get(pdir.name, []))
            raw = pdir / "raw"
            if raw.is_dir():
                pages |= {f.name for f in raw.glob("*.html")}
            self.players.append({"id": pdir.name, "name": ov.get("name") or "", "pages": len(pages)})

    # -- plumbing ---------------------------------------------------------
    def member_disk(self, member: str) -> Path:
        if "/raw/" in member:
            return PLAYERS / member
        return MATCHES / member

    def read_member(self, member: str) -> str | None:
        if member in self.page_cache:
            return self.page_cache[member]
        disk = self.member_disk(member)
        if disk.exists():
            text = disk.read_text(errors="replace")
        else:
            arc = self.members.get(member)
            if not arc:
                return None
            r = subprocess.run(["tar", "--zstd", "-xOf", str(ARCHIVE / arc), member], capture_output=True)
            if r.returncode != 0:
                return None
            text = r.stdout.decode("utf-8", errors="replace")
        self.page_cache[member] = text
        if len(self.page_cache) > 24:
            self.page_cache.pop(next(iter(self.page_cache)))
        return text

    def player_pages(self, pid: str) -> list[str]:
        pages = set(self.by_player.get(pid, []))
        raw = PLAYERS / pid / "raw"
        if raw.is_dir():
            pages |= {f.name for f in raw.glob("*.html")}
        def sort_key(name: str):
            if name == "overview.html":
                return (0, 0)
            m = re.search(r"p(\d+)", name)
            if m:
                return (1, int(m.group(1)))
            return (2, name)
        return sorted(pages, key=sort_key)

    # -- rendering --------------------------------------------------------
    def render_html(self, text: str, member: str) -> str:
        live = DOTABUFF_BASE + (
            "/" + member.split("/", 2)[-1].replace("matches-p", "") if "/raw/" in member else f"/matches/{Path(member).stem}"
        )
        if "/raw/" in member:
            pid, page = member.split("/")[0], Path(member).name
            live = f"{DOTABUFF_BASE}/players/{pid}" + ("" if page == "overview.html" else f"/{page.rsplit('-p', 1)[0]}")
        text = re.sub(r"<script\b[^>]*>.*?</script\s*>", "", text, flags=re.S | re.I)
        text = re.sub(r"<script\b[^>]*/>", "", text, flags=re.I)
        text = re.sub(r"<iframe\b[^>]*>.*?</iframe\s*>", "", text, flags=re.S | re.I)

        def fix_tag(m: re.Match) -> str:
            tag = m.group(1).lower()
            attrs = m.group(2)
            if tag not in ("a", "img", "link", "source", "video", "use", "object"):
                return m.group(0)

            def fix_attr(am: re.Match) -> str:
                key = am.group(1)
                value = am.group(2) if am.group(2) is not None else am.group(3) or ""
                k = key.lower()
                if k not in ("href", "src", "data-src", "poster", "srcset"):
                    return am.group(0)
                if k == "srcset":
                    parts = []
                    for part in value.split(","):
                        bits = part.strip().split(" ")
                        u = absolute(bits[0]) if bits and bits[0] else None
                        if u and tag == "img" and urlsplit(u).netloc.lower() not in ASSET_HOSTS:
                            bits[0] = TRANSPARENT_GIF
                        elif u:
                            bits[0] = f"/asset?u={quote(u, safe='')}"
                        parts.append(" ".join(bits))
                    return f'{key}="{",".join(parts)}"'
                u = absolute(value)
                if tag == "a":
                    if u:
                        return f'href="{u}" target="_blank" rel="noopener"'
                    return am.group(0)
                if tag == "link" and (not u or Path(urlsplit(u).path).suffix.lower() not in ASSET_EXTS):
                    return f'href="{u}"' if u else am.group(0)
                if u and urlsplit(u).netloc.lower() in ASSET_HOSTS:
                    return f'{key}="/asset?u={quote(u, safe="")}"'
                if u and tag == "img" and k in ("src", "data-src"):
                    return f'{key}="{TRANSPARENT_GIF}"'
                return am.group(0)

            attrs = ATTR_RE.sub(fix_attr, attrs)
            return f"<{m.group(1)}{attrs}>"

        text = re.sub(r"<([a-zA-Z][a-zA-Z0-9:-]*)\b([^>]*)>", fix_tag, text)
        text = re.sub(
            r"(<style[^>]*>)(.*?)(</style\s*>)",
            lambda m: m.group(1) + self.rewrite_css(m.group(2), DOTABUFF_BASE) + m.group(3),
            text,
            flags=re.S | re.I,
        )
        banner = PAGE_BANNER.format(file=member, live=live)
        if re.search(r"<body\b[^>]*>", text, re.I):
            text = re.sub(r"(<body\b[^>]*>)", r"\1" + banner, text, count=1, flags=re.I)
        else:
            text = banner + text
        return text

    def rewrite_css(self, css: str, css_url: str) -> str:
        def repl(m: re.Match) -> str:
            u = absolute(m.group(2), DOTABUFF_BASE, urlsplit(css_url).path)
            if not u or urlsplit(u).netloc.lower() not in ASSET_HOSTS:
                return m.group(0)
            return f'url("/asset?u={quote(u, safe="")}")'
        return CSS_URL_RE.sub(repl, css)

    # -- HTTP -------------------------------------------------------------
    def asset_response(self, url: str):
        entry = self.asset_manifest["files"].get(url)
        path = ASSETS / entry["file"] if entry else None
        if path is None or not path.exists():
            if not self.do_fetch:
                return None
            path = fetch_asset(url, self.asset_manifest, save_now=True)
            if path is None:
                return None
        data = path.read_bytes()
        ctype = MIME.get(Path(path).suffix.lower(), "application/octet-stream")
        if ctype.startswith("text/css"):
            data = self.rewrite_css(data.decode("utf-8", errors="replace"), url).encode()
        return ctype, data


def make_handler(viewer: Viewer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "raw-archive-viewer"

        def log_message(self, fmt, *args):
            pass

        def send(self, body: bytes, ctype: str, status: int = 200):
            self.send_response(status)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def send_html(self, text: str, status: int = 200):
            self.send(text.encode(), "text/html; charset=utf-8", status)

        def do_GET(self):
            try:
                self.route()
            except BrokenPipeError:
                pass
            except Exception as e:  # keep the viewer alive
                self.send_html(HTML_DOC.format(title="error", body=f"<p>error: {e}</p>"), 500)

        def route(self):
            u = urlsplit(self.path)
            path = unquote(u.path)
            if path == "/":
                return self.index()
            m = re.fullmatch(r"/p/(\d+)/?", path)
            if m:
                return self.player(int(m.group(1)))
            m = re.fullmatch(r"/p/(\d+)/raw/(.+)", path)
            if m:
                return self.raw_page(f"{m.group(1)}/raw/{m.group(2)}")
            m = re.fullmatch(r"/p/(\d+)/parsed/(.+)", path)
            if m:
                f = PLAYERS / m.group(1) / "parsed" / m.group(2)
                if f.exists():
                    return self.send(f.read_bytes(), "application/json")
                return self.send_html("not found", 404)
            m = re.fullmatch(r"/m/(\d+)", path)
            if m:
                return self.raw_page(f"{m.group(1)}.html")
            if path == "/asset":
                url = (parse_qs(u.query).get("u") or [None])[0]
                if url:
                    r = viewer.asset_response(url)
                    if r:
                        ctype, data = r
                        return self.send(data, ctype)
                return self.send(b"", "text/plain", 404)
            return self.send_html("not found", 404)

        def index(self):
            rows = "".join(
                f'<tr><td><a href="/p/{p["id"]}/">{p["id"]}</a></td>'
                f'<td>{p["name"]}</td><td class="badge">{p["pages"]} pages</td></tr>'
                for p in viewer.players
            )
            body = (
                f'<p class="badge">{len(viewer.players)} archived players · '
                f'{len(viewer.members)} archived pages · asset cache: {len(viewer.asset_manifest["files"])} files</p>'
                f'<p><input id="filter" placeholder="filter players by id or name…"></p>'
                f"<table><thead><tr><th>account</th><th>name</th><th></th></tr></thead><tbody>{rows}</tbody></table>"
                f'<p class="badge" style="margin-top:16px">match pages: open <code>/m/&lt;match id&gt;</code></p>'
            )
            self.send_html(HTML_DOC.format(title="index", body=body))

        def player(self, pid: int):
            name = next((p["name"] for p in viewer.players if p["id"] == str(pid)), "")
            pages = viewer.player_pages(str(pid))
            if not pages and not (PLAYERS / str(pid)).exists():
                return self.send_html("not found", 404)
            rows = "".join(
                f'<tr><td><a href="/p/{pid}/raw/{page}">{page}</a></td></tr>' for page in pages
            )
            parsed = PLAYERS / str(pid) / "parsed"
            plinks = "".join(
                f'<li><a href="/p/{pid}/parsed/{f.name}">{f.name}</a></td></li>' for f in sorted(parsed.glob("*.json"))
            ) if parsed.is_dir() else ""
            body = (
                f"<h2>{pid} — {name or 'unknown'}</h2>"
                f"<h3>raw pages</h3><table><tbody>{rows or '<tr><td>none archived</td></tr>'}</tbody></table>"
                + (f"<h3>parsed json</h3><ul>{plinks}</ul>" if plinks else "")
            )
            self.send_html(HTML_DOC.format(title=f"player {pid}", body=body))

        def raw_page(self, member: str):
            text = viewer.read_member(member)
            if text is None:
                return self.send_html("not found", 404)
            self.send_html(viewer.render_html(text, member))

    return Handler


def cmd_view(args):
    viewer = Viewer(args.port, not args.no_fetch)
    print(f"archive viewer: http://localhost:{args.port}  ({len(viewer.members)} archived pages)")
    print("Ctrl-C to stop")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(viewer))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


# ------------------------------------------------------------------ cli ---


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("assets", help="cache stylesheets/fonts/icons referenced by archived pages")
    a.add_argument("--dry-run", action="store_true", help="list what would be fetched")
    a.add_argument("--workers", type=int, default=4, help="parallel fetches (default 4)")
    a.add_argument("--no-steam", action="store_true", help="skip Steam avatars")
    a.add_argument("--from-archives", action="store_true", help="scan tar archives instead of raw dirs")
    a.set_defaults(fn=cmd_assets)

    c = sub.add_parser("compress", help="pack raw HTML into zstd tars under data/archive/")
    c.add_argument("--delete", action="store_true", help="delete originals after each archive verifies")
    c.add_argument("--dry-run", action="store_true", help="show what would be packed")
    c.add_argument("--shard-size", type=int, default=SHARD_SIZE, help=f"members per archive (default {SHARD_SIZE})")
    c.set_defaults(fn=cmd_compress)

    v = sub.add_parser("verify", help="re-check all archives against the manifest")
    v.set_defaults(fn=cmd_verify)

    e = sub.add_parser("extract", help="extract one member from the archive")
    e.add_argument("member", help="e.g. 811754290/raw/overview.html, or just a match id")
    e.add_argument("--out", "-o", help="write to this file/dir (default: stdout)")
    e.set_defaults(fn=cmd_extract)

    w = sub.add_parser("view", help="serve the archive locally (stylesheets applied)")
    w.add_argument("--port", type=int, default=8787)
    w.add_argument("--no-fetch", action="store_true", help="never hit the live CDN; serve cached assets only")
    w.set_defaults(fn=cmd_view)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
