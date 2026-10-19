// Local report server: serves the static site from ./dist and exposes a job
// API so the UI can trigger scraping/enrichment/rebuilds.
//
//   POST /api/jobs   {type: "full"|"deep"|"new"|"rebuild", account_id?}
//   GET  /api/jobs   job statuses + log tails
//   POST /api/rebuild
//
// Requires the python scraper + dotabuff session to be present, so this only
// works when run locally (deno task serve) — not on a static host.

const SITE_ROOT = new URL(".", import.meta.url).pathname;
const PROJECT_ROOT = new URL("..", import.meta.url).pathname;
const DIST_ROOT = `${SITE_ROOT}dist`;
const LOGS_DIR = `${SITE_ROOT}logs`;
await Deno.mkdir(LOGS_DIR, { recursive: true });

// The server hosts long scrapes as child processes, so it must never die on a
// stray rejection or handler error: everything is logged instead, and a
// supervisor loop outside deno can restart it if it ever goes down.
const ERROR_LOG = `${LOGS_DIR}/serve-errors.log`;
const AUTOSTART_FILE = `${LOGS_DIR}/autostart.json`;
const RUNNING_FILE = `${LOGS_DIR}/running-job.json`;
function logError(where: string, err: unknown) {
  const detail = err instanceof Error ? (err.stack ?? err.message) : String(err);
  const line = `[${new Date().toISOString()}] ${where}: ${detail}\n`;
  console.error(line.trimEnd());
  try {
    Deno.writeTextFileSync(ERROR_LOG, line, { append: true, create: true });
  } catch { /* logging must never throw */ }
}
globalThis.addEventListener("unhandledrejection", (e) => {
  e.preventDefault();
  logError("unhandledrejection", e.reason);
});
globalThis.addEventListener("error", (e) => {
  e.preventDefault();
  logError("uncaught error", (e as ErrorEvent).error ?? (e as ErrorEvent).message);
});

const MIME: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".svg": "image/svg+xml",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".png": "image/png",
  ".webp": "image/webp",
  ".ico": "image/x-icon",
  ".json": "application/json",
  ".woff2": "font/woff2",
};

type JobType = "full" | "deep" | "new" | "auto" | "rebuild";

interface Job {
  id: number;
  type: JobType;
  account_id?: number;
  label: string;
  cmd: string;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  started?: number;
  finished?: number;
  logFile: string;
  childPid?: number;
  cancelRequested?: boolean;
}

const START_ACCOUNT = 811754290;
const jobs: Job[] = [];
let busy = false;
let seq = 1;

// rebuild step runs automatically after every successful job
const REBUILD_CMD = [
  `cd '${PROJECT_ROOT}' && python3 scraper.py assets`,
  `python3 build_data.py`,
  `cd site && deno task build`,
].join(" && ");

function makeJob(type: JobType, accountId?: number, opts?: Record<string, number>): Job {
  const id = seq++;
  let cmd = "";
  let label = "";
  switch (type) {
    case "full":
      cmd = `cd '${PROJECT_ROOT}' && python3 scraper.py player ${accountId} --max-pages 50`;
      label = `archive full profile ${accountId}`;
      break;
    case "deep":
      cmd = [
        `cd '${PROJECT_ROOT}' && python3 scraper.py matches ${accountId}`,
        `python3 scraper.py opendota ${accountId} --max-wait 20`,
        `python3 scraper.py network ${START_ACCOUNT} --min-games 1`,
      ].join(" && ");
      label = `deep scrape + enrich (${accountId})`;
      break;
    case "new":
      cmd = `cd '${PROJECT_ROOT}' && python3 scraper.py scrape-network ${START_ACCOUNT} --min-games 1`;
      label = "scrape newly discovered accounts";
      break;
    case "rebuild":
      cmd = REBUILD_CMD;
      label = "rebuild dataset + site";
      break;
    case "auto":
      cmd = [
        `cd '${PROJECT_ROOT}' && python3 scraper.py auto`,
        `--start-account ${START_ACCOUNT}`,
        `--rounds ${opts?.rounds ?? 3}`,
        `--deep-limit ${opts?.deep_limit ?? 8}`,
        ...(opts?.forever ? ["--forever"] : []),
      ].join(" ");
      label = opts?.forever
        ? "continuous expansion (running until cancelled)"
        : "expansion rounds (sweep + deep scrape + enrich)";
      break;
  }
  return { id, type, account_id: accountId, label, cmd, status: "queued", logFile: `${LOGS_DIR}/job-${id}.log` };
}

async function runJob(job: Job) {
  job.status = "running";
  job.started = Date.now();
  try {
    // remove any stale progress file from a previous incarnation of this id
    try {
      await Deno.remove(`${PROJECT_ROOT}data/progress/job-${job.id}.json`);
    } catch { /* none */ }
    console.log(`[job ${job.id}] start: ${job.label}`);
    const file = await Deno.open(job.logFile, { write: true, create: true, truncate: true });
    try {
      // merge stderr into stdout inside bash — a single stream is piped, so the
      // child can never deadlock on a full pipe buffer. setsid gives the chain its
      // own process group so cancel can kill every child at once.
      const cmd = new Deno.Command("setsid", {
        args: ["bash", "-c", `{ ${job.cmd} ; } 2>&1`],
        cwd: PROJECT_ROOT,
        stdout: "piped",
        stderr: "null",
        env: { JOB_ID: String(job.id) },
      });
      const child = cmd.spawn();
      job.childPid = child.pid;
      // remember the job's process group so a restarted server can kill any
      // leftover scrape instead of running a second one alongside it
      try {
        await Deno.writeTextFile(RUNNING_FILE, JSON.stringify({ id: job.id, pgid: child.pid, label: job.label, started: Date.now() }));
      } catch (e) {
        logError("writing running-job file", e);
      }
      await child.stdout.pipeTo(file.writable);
      const status = await child.status;
      if (job.cancelRequested && status.signal === "SIGTERM") {
        job.status = "cancelled";
      } else {
        job.status = status.success ? "done" : "failed";
      }
    } finally {
      try {
        file.close();
      } catch { /* pipeTo already closed it */ }
    }
    job.finished = Date.now();
    console.log(`[job ${job.id}] ${job.status}`);
    try {
      await Deno.remove(RUNNING_FILE);
    } catch { /* none */ }
    // a finished/cancelled continuous-expansion job should not be resumed by
    // the supervisor after a restart
    if (job.type === "auto") {
      try {
        await Deno.remove(AUTOSTART_FILE);
      } catch { /* none */ }
    }
    // auto-rebuild so new scrape progress is visible without manual action
    if (job.status === "done" && job.type !== "rebuild") {
      const rb = makeJob("rebuild");
      jobs.push(rb);
      runJob(rb).catch((e) => logError(`rebuild after job ${job.id}`, e));
      return; // busy stays true; the rebuild job releases it when done
    }
    busy = false;
    startNext();
  } catch (err) {
    // a bookkeeping or spawn failure must never take the server down with it
    logError(`job ${job.id} (${job.label})`, err);
    job.status = "failed";
    job.finished = Date.now();
    try {
      await Deno.remove(RUNNING_FILE);
    } catch { /* none */ }
    if (job.type === "auto") {
      try {
        await Deno.remove(AUTOSTART_FILE);
      } catch { /* none */ }
    }
    busy = false;
    startNext();
  }
}

function cancelJob(id: number): boolean {
  const job = jobs.find((j) => j.id === id);
  if (!job || !job.childPid || (job.status !== "running" && job.status !== "queued")) return false;
  if (job.status === "queued") {
    job.status = "cancelled";
    job.finished = Date.now();
    return true;
  }
  job.cancelRequested = true;
  // kill the whole process group created by setsid (pgid == child pid)
  try {
    new Deno.Command("pkill", { args: ["-TERM", "-g", String(job.childPid)] }).output();
  } catch { /* fall through */ }
  try {
    Deno.kill(job.childPid, "SIGTERM");
  } catch { /* already dead */ }
  return true;
}

function startNext() {
  if (busy) return;
  const next = jobs.find((j) => j.status === "queued");
  if (!next) return;
  busy = true;
  runJob(next).catch((e) => logError(`startNext job ${next.id}`, e));
}

async function logTail(job: Job, max = 2400): Promise<string> {
  try {
    const text = await Deno.readTextFile(job.logFile);
    return text.slice(-max);
  } catch {
    return "";
  }
}

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json" } });

async function readProgress(job: Job): Promise<Record<string, unknown> | null> {
  try {
    return JSON.parse(await Deno.readTextFile(`${PROJECT_ROOT}data/progress/job-${job.id}.json`));
  } catch {
    return null;
  }
}

async function handleApi(req: Request): Promise<Response | undefined> {
  const { pathname } = new URL(req.url);
  if (!pathname.startsWith("/api/")) return undefined;

  if (pathname === "/api/jobs" && req.method === "GET") {
    const list = await Promise.all(
      jobs.slice(-20).reverse().map(async (j) => ({
        id: j.id,
        type: j.type,
        account_id: j.account_id,
        label: j.label,
        status: j.status,
        started: j.started,
        finished: j.finished,
        running: j.status === "running",
        progress: j.status === "running" || j.status === "done" ? await readProgress(j) : null,
        tail: await logTail(j),
      })),
    );
    return json({ jobs: list, busy });
  }

  const cancelMatch = pathname.match(/^\/api\/jobs\/(\d+)\/cancel$/);
  if (cancelMatch && req.method === "POST") {
    const ok = cancelJob(Number(cancelMatch[1]));
    return json({ ok }, ok ? 200 : 404);
  }

  if (pathname === "/api/jobs" && req.method === "POST") {
    const body = await req.json().catch(() => ({}));
    const type = body.type as JobType;
    const accountId = body.account_id ? Number(body.account_id) : undefined;
    if (!["full", "deep", "new", "auto", "rebuild"].includes(type)) {
      return json({ error: "invalid job type" }, 400);
    }
    if ((type === "full" || type === "deep") && !accountId) {
      return json({ error: "account_id required" }, 400);
    }
    // remember a continuous-expansion request so the supervisor can resume it
    // if this server ever goes down (all scrape steps are resumable)
    if (type === "auto" && body.forever) {
      try {
        await Deno.writeTextFile(
          AUTOSTART_FILE,
          JSON.stringify({ type: "auto", forever: true, rounds: body.rounds, deep_limit: body.deep_limit }),
        );
      } catch (e) {
        logError("writing autostart file", e);
      }
    }
    const job = makeJob(type, accountId, body);
    jobs.push(job);
    startNext();
    return json({ ok: true, job: { id: job.id, label: job.label, status: job.status } }, 202);
  }

  if (pathname === "/api/rebuild" && req.method === "POST") {
    const job = makeJob("rebuild");
    jobs.push(job);
    startNext();
    return json({ ok: true, job: { id: job.id, label: job.label } }, 202);
  }

  if (pathname === "/api/review" && req.method === "GET") {
    try {
      const data = JSON.parse(await Deno.readTextFile(`${PROJECT_ROOT}data/network/review.json`));
      return json(data);
    } catch {
      return json({ players: {}, matches: {} });
    }
  }

  // low-confidence cases for the internal review page, with the reviewer's
  // saved verdicts overlaid so a verdict is visible before the next rebuild
  if (pathname === "/api/review-queue" && req.method === "GET") {
    try {
      const queue = JSON.parse(await Deno.readTextFile(`${PROJECT_ROOT}data/network/review_queue.json`));
      try {
        const verdicts = JSON.parse(await Deno.readTextFile(`${PROJECT_ROOT}data/network/review_verdicts.json`));
        const vm = verdicts?.matches ?? {};
        const vp = verdicts?.players ?? {};
        for (const m of queue.matches ?? []) m.verdict = vm[String(m.match_id)]?.verdict ?? null;
        for (const p of queue.players ?? []) {
          const v = vp[String(p.account_id)];
          if (v) {
            p.verdict = v.verdict;
            p.verdict_at = v.at ?? null;
          }
        }
      } catch { /* no verdicts yet */ }
      return json(queue);
    } catch {
      return json({ error: "review queue not built yet — run a rebuild", matches: [], players: [], counts: {} }, 404);
    }
  }

  // review-page verdict: {kind: "match"|"player", id, verdict: "bot"|"not-bot"|"later"|"none"}
  // Merges into data/network/review_verdicts.json; "none" undoes an entry.
  // A rebuild applies the verdict to the report.
  if (pathname === "/api/verdict" && req.method === "POST") {
    const body = await req.json().catch(() => null);
    if (!body || typeof body !== "object") return json({ error: "invalid body" }, 400);
    const kind = body.kind === "player" ? "players" : body.kind === "match" ? "matches" : null;
    const id = Number(body.id);
    const verdict = body.verdict;
    if (!kind || !Number.isFinite(id) || id <= 0 || !["bot", "not-bot", "later", "none"].includes(verdict)) {
      return json({ error: "kind, id and verdict are required" }, 400);
    }
    const file = `${PROJECT_ROOT}data/network/review_verdicts.json`;
    let data: Record<string, Record<string, unknown>> = {};
    try {
      data = JSON.parse(await Deno.readTextFile(file));
    } catch { /* first verdict */ }
    const group = (data[kind] ??= {});
    if (verdict === "none") {
      delete group[String(id)];
    } else {
      group[String(id)] = { verdict, at: new Date().toISOString() };
    }
    // atomic replace: a crash mid-write must not truncate the verdict file
    const tmp = `${file}.tmp`;
    await Deno.writeTextFile(tmp, JSON.stringify(data, null, 2) + "\n");
    await Deno.rename(tmp, file);
    console.log(`[verdict] ${kind}:${id} -> ${verdict}`);
    return json({ ok: true, kind, id, verdict });
  }

  // manual review removals: {players: [ids], matches: [ids], rebuild?: bool}
  // or {removePlayers: [...], removeMatches: [...]} to undo previous entries.
  // Merges into data/network/review.json and (by default) queues a rebuild
  // so the report reflects the removals immediately.
  if (pathname === "/api/review" && req.method === "POST") {
    const body = await req.json().catch(() => null);
    if (!body || typeof body !== "object") return json({ error: "invalid body" }, 400);
    const parseIds = (v: unknown): number[] =>
      Array.isArray(v)
        ? [...new Set(v.map((x) => Number(String(x).trim())).filter((n) => Number.isFinite(n) && n > 0))]
        : typeof v === "string"
        ? parseIds(v.split(/[\s,;]+/))
        : [];
    // build ids are hex strings (md5 of the item slug tuple)
    const parseStrs = (v: unknown): string[] =>
      Array.isArray(v)
        ? [...new Set(v.map((x) => String(x).trim()).filter(Boolean))]
        : typeof v === "string"
        ? parseStrs(v.split(/[\s,;]+/))
        : [];
    const players = parseIds(body.players ?? body.removePlayers);
    const matches = parseIds(body.matches ?? body.removeMatches);
    const builds = parseStrs(body.builds ?? body.removeBuilds);
    const removing =
      body.removePlayers !== undefined || body.removeMatches !== undefined ||
      body.removeBuilds !== undefined;
    if (!players.length && !matches.length && !builds.length) return json({ error: "no ids given" }, 400);

    const file = `${PROJECT_ROOT}data/network/review.json`;
    let current: { players?: unknown[]; matches?: unknown[]; builds?: unknown[]; updated?: string } = {};
    try {
      current = JSON.parse(await Deno.readTextFile(file));
    } catch { /* first entry */ }
    let curPlayers = parseIds(current.players);
    let curMatches = parseIds(current.matches);
    let curBuilds = parseStrs(current.builds);
    if (removing) {
      curPlayers = curPlayers.filter((p) => !players.includes(p));
      curMatches = curMatches.filter((m) => !matches.includes(m));
      curBuilds = curBuilds.filter((b) => !builds.includes(b));
    } else {
      curPlayers = [...new Set([...curPlayers, ...players])];
      curMatches = [...new Set([...curMatches, ...matches])];
      curBuilds = [...new Set([...curBuilds, ...builds])];
    }
    const payload = {
      comment:
        "Manual review removals (live page paste-box / debug delete buttons). Players are dropped from the report entirely; " +
        "matches are removed from every aggregated view; build ids are excluded from the builds index, /build pages and " +
        "all histograms. Raw files stay on disk — delete an id here to undo.",
      players: curPlayers,
      matches: curMatches,
      builds: curBuilds,
      updated: new Date().toISOString(),
    };
    await Deno.writeTextFile(file, JSON.stringify(payload, null, 2) + "\n");
    console.log(
      `[review] ${removing ? "un-removed" : "removed"} ${players.length} players, ${matches.length} matches, ${builds.length} builds (totals: ${payload.players.length}p/${payload.matches.length}m/${payload.builds.length}b)`,
    );

    let rebuildJob: { id: number } | null = null;
    if (body.rebuild !== false) {
      const job = makeJob("rebuild");
      jobs.push(job);
      startNext();
      rebuildJob = { id: job.id };
    }
    return json({
      ok: true,
      ...(removing
        ? { removed: { players: players.length, matches: matches.length, builds: builds.length } }
        : { added: { players: players.length, matches: matches.length, builds: builds.length } }),
      totals: { players: payload.players.length, matches: payload.matches.length, builds: payload.builds.length },
      rebuild: rebuildJob,
    }, 200);
  }

  return json({ error: "not found" }, 404);
}

// After a restart, a scrape may still be alive from the previous server (the
// job process group is detached on purpose). Kill it before resuming, or the
// resumed job would run a second scraper alongside the orphan.
async function killLeftoverJob() {
  try {
    const state = JSON.parse(await Deno.readTextFile(RUNNING_FILE));
    const pgid = Number(state?.pgid);
    if (pgid > 0) {
      const alive = new Deno.Command("pkill", { args: ["-0", "-g", String(pgid)] }).outputSync();
      if (alive.success) {
        console.log(`[serve] killing leftover job process group ${pgid} (${state.label ?? "unknown"})`);
        new Deno.Command("pkill", { args: ["-TERM", "-g", String(pgid)] }).outputSync();
        await new Promise((r) => setTimeout(r, 2500));
      }
    }
  } catch { /* no leftovers */ }
  try {
    await Deno.remove(RUNNING_FILE);
  } catch { /* none */ }
}
await killLeftoverJob();

// resume a continuous-expansion job after a server restart: the supervisor
// brings the server back, and every scrape step is resumable, so the round
// loop simply picks up where it left off
async function resumeAutostart() {
  try {
    const cfg = JSON.parse(await Deno.readTextFile(AUTOSTART_FILE));
    if (cfg?.type !== "auto") return;
    const job = makeJob("auto", undefined, cfg);
    jobs.push(job);
    console.log(`[serve] resuming continuous expansion as job ${job.id}`);
    startNext();
  } catch { /* nothing to resume */ }
}
await resumeAutostart();

Deno.serve(async (req: Request) => {
  const { pathname } = new URL(req.url);
  if (pathname === "/live" || pathname === "/live/") {
    try {
      let html = await Deno.readTextFile(`${SITE_ROOT}static/live.html`);
      // inline the compiled Tailwind CSS from the Astro build so the page
      // always matches the report's styling exactly
      try {
        const index = await Deno.readTextFile(`${DIST_ROOT}/index.html`);
        const cssPath = index.match(/\/_astro\/[^"]+\.css/)?.[0];
        if (cssPath) {
          const css = await Deno.readTextFile(`${DIST_ROOT}${cssPath}`);
          html = html.replace("/*__TAILWIND__*/", css);
        }
      } catch { /* dist not built yet — page renders unstyled */ }
      return new Response(html, {
        headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-cache" },
      });
    } catch {
      return new Response("live page missing", { status: 404 });
    }
  }

  if (pathname === "/review" || pathname === "/review/") {
    try {
      let html = await Deno.readTextFile(`${SITE_ROOT}static/review.html`);
      try {
        const index = await Deno.readTextFile(`${DIST_ROOT}/index.html`);
        const cssPath = index.match(/\/_astro\/[^"]+\.css/)?.[0];
        if (cssPath) {
          const css = await Deno.readTextFile(`${DIST_ROOT}${cssPath}`);
          html = html.replace("/*__TAILWIND__*/", css);
        }
      } catch { /* dist not built yet — page renders unstyled */ }
      return new Response(html, {
        headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-cache" },
      });
    } catch {
      return new Response("review page missing", { status: 404 });
    }
  }

  const apiRes = await handleApi(req).catch((e) => json({ error: String(e) }, 500));
  if (apiRes) return apiRes;

  let path = decodeURIComponent(pathname).replaceAll("\0", "");
  if (path.includes("..")) return new Response("Bad request", { status: 400 });

  let file = `${DIST_ROOT}${path}`;
  try {
    const st = Deno.statSync(file);
    if (st.isDirectory) file = `${file.replace(/\/$/, "")}/index.html`;
  } catch {
    // try directory-style route
    try {
      Deno.statSync(`${file}/index.html`);
      file = `${file}/index.html`;
    } catch {
      return new Response("Not found", { status: 404 });
    }
  }
  try {
    const body = Deno.readFileSync(file);
    const ext = file.slice(file.lastIndexOf("."));
    return new Response(body, {
      headers: {
        "content-type": MIME[ext] ?? "application/octet-stream",
        // json is regenerated by every rebuild — caching it stale-fills all
        // client-rendered tables after a rebuild (html is already no-cache)
        "cache-control": ext === ".html" || ext === ".json" ? "no-cache" : "public, max-age=86400",
      },
    });
  } catch {
    return new Response("Not found", { status: 404 });
  }
});
