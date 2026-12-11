// Shared client code for pages that render a record fetched from
// /report-data (gzipped JSON: one file per build, matches and accounts in
// bundles).
// Imported by the page scripts, so Astro bundles it once.

export const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

export const num = (n) => (n ?? 0).toLocaleString("en-US");
export const day = (d) => (d ? String(d).slice(0, 10) : "");
export const pct = (part, whole) => {
  if (!whole) return "0%";
  const p = (100 * part) / whole;
  return p >= 1 || p === 0 ? `${Math.round(p)}%` : `${p.toFixed(1)}%`;
};

// Payloads ship gzipped to stay under the host's deployment size limit.
// If the host already decoded the response, res.json() works directly.
export async function fetchJsonGz(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(res.status === 404 ? "not-found" : `HTTP ${res.status}`);
  // the live host answers a missing file with the home page instead of a 404
  if ((res.headers.get("content-type") || "").includes("text/html")) throw new Error("not-found");
  if (res.headers.get("content-encoding")) return res.json();
  if (typeof DecompressionStream === "undefined") throw new Error("old-browser");
  return new Response(res.body.pipeThrough(new DecompressionStream("gzip"))).json();
}

// Match and account records are packed into bundles by id % count:
// /report-data/match-bundles/<n>.json.gz holds {"<id>": record, ...}.
// The counts have to match MATCH_BUNDLES and PLAYER_BUNDLES in build_data.py.
const BUNDLES = { match: 2048, player: 2048 };
export async function fetchRecord(kind, id) {
  const n = BigInt(id) % BigInt(BUNDLES[kind]);
  const bundle = await fetchJsonGz(`/report-data/${kind}-bundles/${n}.json.gz`);
  if (!Object.hasOwn(bundle, id)) throw new Error("not-found");
  return bundle[id];
}

// The match and account pages are one file each; the record they show is
// named in the address (/match/?id=123).
export function pageId() {
  const id = new URLSearchParams(location.search).get("id") || "";
  return /^\d{1,20}$/.test(id) ? id : "";
}

// Swap the page's part of the tab title, keeping " | <site name>".
export function setTitle(title) {
  const at = document.title.lastIndexOf(" | ");
  document.title = title + (at < 0 ? "" : document.title.slice(at));
}

// Message for a record that could not be loaded, in the page's own voice.
export function loadError(err, what) {
  if (err.message === "not-found") return `This ${what} isn't here anymore. It was probably taken down after a second look.`;
  if (err.message === "old-browser") return "Your browser is too old to open the data. Update it and reload.";
  return `Couldn't load this ${what}. Check your connection and reload.`;
}

// ---- the inventory slot: every item icon sits in a dark cell ----
// "helm-of-iron-will" -> "Helm of Iron Will", "recipe-yasha" -> "Recipe: Yasha"
const SMALL_WORDS = new Set(["of", "the", "and"]);
export const itemName = (slug) => {
  const recipe = slug.startsWith("recipe-");
  const words = (recipe ? slug.slice(7) : slug).split("-")
    .map((w, i) => (i > 0 && SMALL_WORDS.has(w) ? w : w.charAt(0).toUpperCase() + w.slice(1)));
  return (recipe ? "Recipe: " : "") + words.join(" ");
};

// A build as a sentence: "Arcane Boots, 5 Power Treads"
export const buildName = (items) => {
  const counts = new Map();
  for (const s of items) counts.set(s, (counts.get(s) || 0) + 1);
  return [...counts].map(([s, n]) => (n > 1 ? `${n} ${itemName(s)}` : itemName(s))).join(", ");
};

export function slot(slug, width = 26, plate = false) {
  const h = Math.round(width * 0.727); // item art is 88x64
  const size = `width:${width}px;height:${h}px`;
  if (!slug) return `<span class="slot slot--empty${plate ? " slot--plate" : ""}" style="${size}" title="empty slot"></span>`;
  // recipes have no icon of their own: show the finished item
  const icon = slug.replace(/^recipe-/, "");
  return `<span class="slot${plate ? " slot--plate" : ""}" style="${size}"><img src="/assets/items/${esc(icon)}.jpg" loading="lazy" alt="${esc(itemName(slug))}" title="${esc(itemName(slug))}" onerror="this.style.display='none'"></span>`;
}

// A full inventory: always six cells, so builds line up row to row.
export function inventory(items, width = 26, plate = false) {
  const cells = [...(items || []).slice(0, 6)];
  while (cells.length < 6) cells.push("");
  return `<span class="inline-flex flex-none gap-[3px]">${cells.map((s) => slot(s, width, plate)).join("")}</span>`;
}

export function heroIcon(slug, name, width = 30) {
  if (!slug) return "";
  return `<img src="/assets/heroes/${esc(slug)}.jpg" width="${width}" height="${Math.round(width * 0.5625)}" loading="lazy" alt="${esc(name || "")}" title="${esc(name || "")}" class="flex-none" onerror="this.style.display='none'">`;
}

const avatar = (id, size) =>
  `<img src="/assets/avatars/${id}.jpg" width="${size}" height="${size}" loading="lazy" alt="" class="flex-none bg-panel2 object-cover" onerror="this.onerror=null;this.src='/assets/avatars/default.jpg'">`;
const blankAvatar = (size) =>
  `<img src="/assets/avatars/default.jpg" width="${size}" height="${size}" alt="" class="flex-none bg-panel2">`;

// A player in a roster or list. Only listed accounts are named with a link;
// an account on a classified side without evidence of its own stays unnamed.
export function playerTag(p, size = 22) {
  if (p.id) {
    return `<a href="/player/?id=${p.id}" class="group inline-flex min-w-0 items-center gap-2 no-underline">${avatar(p.id, size)}<span class="truncate font-medium text-ink group-hover:text-signal-ink">${esc(p.name || p.id)}</span></a>`;
  }
  if (p.unlisted) {
    return `<span class="inline-flex min-w-0 items-center gap-2 text-ink-3" title="Was in this game, but nothing else about this account stands out, so it isn't named.">${blankAvatar(size)}<span class="truncate">Unnamed account</span></span>`;
  }
  const label = p.name || (p.anon ? "Anonymous" : "Player");
  return `<span class="inline-flex min-w-0 items-center gap-2 text-ink-2" title="${p.anon ? "This player hides their match data." : "Not on a flagged team."}">${blankAvatar(size)}<span class="truncate">${esc(label)}</span></span>`;
}

// "builds" while the report is narrowed to teams whose players all finished
// on the same items (site.config.json "focus"; the layout puts it on <html>).
export const FOCUS = typeof document === "undefined" ? "" : document.documentElement.dataset.focus || "";

// ---- classification vocabulary, shared by every page ----
export const KIND = {
  scripted: { label: "Bot-like builds", pill: "pill-farm" },
  short: { label: "Suspiciously short", pill: "pill-short" },
  linked: { label: "Same accounts again", pill: "pill-linked" },
  // the two kinds the "builds" focus has
  boots: { label: "Nothing but boots", pill: "pill-farm" },
  kit: { label: "Matching items", pill: "pill-short" },
};

export const kindPill = (kind) =>
  KIND[kind] ? `<span class="pill ${KIND[kind].pill}">${KIND[kind].label}</span>` : "";

export const TIER = FOCUS === "builds"
  ? {
      confirmed: { label: "Strong signs", pill: "pill-farm", title: "Finished 3+ games with nearly the same items as most of its team, or was checked by hand." },
      probable: { label: "Some signs", pill: "pill-linked", title: "Finished one or two games with nearly the same items as most of its team." },
    }
  : {
      confirmed: { label: "Strong signs", pill: "pill-farm", title: "Bot-like builds in 3+ games, loses nearly every short ranked game, ends five-stack games right at 15:00, or was checked by hand." },
      probable: { label: "Some signs", pill: "pill-linked", title: "A bot-like build once or twice, or it keeps showing up in flagged games." },
    };

export const tierPill = (tier) =>
  TIER[tier] ? `<span class="pill ${TIER[tier].pill}" title="${esc(TIER[tier].title)}">${TIER[tier].label}</span>` : "";

const plural = (n, one, many) => `${num(n)} ${n === 1 ? one : many}`;

// One sentence per rule that fired on a side of a lobby.
const RULE_TEXT = {
  "uniform-builds": (n) => `${n} players on this team finished with the same items, or very nearly.`,
  "treads-stacking": (n) => `${n} players finished with two or more Power Treads.`,
  "identical-builds": (n) => `${n} players finished with the exact same items.`,
  "stacked-item": (n) => `${n} players finished with three or more copies of the same item.`,
  "primitive-builds": (n) => `${n} players finished with only early-game stuff built around drums, a blink dagger or wind lace.`,
  "empty-builds": (n) => `${n} players finished with one item or none, and they didn't abandon.`,
  "manual-confirm": () => "Checked by hand in the replay.",
  "ranked-throw": (n) => `${n} players on this team lose almost every short ranked game they play, and this one was over in under twenty minutes.`,
  "fifteen-minute": (n) => `${n} players on this team keep ending five-stack games right after 15:00, and this one ended there too.`,
  "known-side": (n) => `All ${n} players on this team were flagged in other games.`,
  cohort: (n) => `${n} players on this team were flagged in other games.`,
  "full-stack-lobby": () => "Both teams queued as full five-stacks.",
};
const RULE_CLASS = {
  "ranked-throw": "ev-short",
  "fifteen-minute": "ev-short",
  "known-side": "", cohort: "", "full-stack-lobby": "",
};
// (lines without a class get the amber "same accounts" marker)

// strongest evidence first: what the builds show, then the results, then
// what links the side to other games
const RULE_ORDER = Object.keys(RULE_TEXT);

export function ruleLines(rules) {
  return rules
    .filter((r) => RULE_TEXT[r.rule])
    .sort((a, b) => RULE_ORDER.indexOf(a.rule) - RULE_ORDER.indexOf(b.rule))
    .map((r) => `<li class="${RULE_CLASS[r.rule] ?? "ev-scripted"}">${RULE_TEXT[r.rule](r.size)}</li>`)
    .join("");
}

// What looks off about an account, strongest first.
export function evidenceLines(ev) {
  const out = [];
  if (ev.manual) out.push(`<li class="ev-scripted">Checked by hand.</li>`);
  if (FOCUS === "builds") {
    if (ev.scripted_games) {
      out.push(`<li class="ev-scripted">Finished ${plural(ev.scripted_games, "game", "games")} with nearly the same items as at least three teammates.</li>`);
    }
    const others = (ev.flagged_games || 0) - (ev.scripted_games || 0);
    if (others > 0) {
      out.push(`<li>Was on a team like that in ${plural(others, "more game", "more games")}, with different items of its own.</li>`);
    }
    return out.join("");
  }
  if (ev.scripted_games) {
    out.push(`<li class="ev-scripted">Finished ${plural(ev.scripted_games, "game", "games")} with a bot-like build: stacked boots, copies of one item, or the same early-game kit.</li>`);
  }
  const s = ev.short_ranked;
  if (s && ev.role === "thrower") {
    out.push(`<li class="ev-short">Won ${num(s.wins)} of ${plural(s.games, "ranked game", "ranked games")} that ended inside twenty minutes (${pct(s.wins, s.games)}).</li>`);
  } else if (s && ev.role === "boosted") {
    out.push(`<li class="ev-short">Won ${num(s.wins)} of ${plural(s.games, "ranked game", "ranked games")} that ended inside twenty minutes (${pct(s.wins, s.games)}), so it's usually on the winning side of those.</li>`);
  }
  const f = ev.fifteen;
  if (f && ev.timed) {
    out.push(`<li class="ev-short">${num(f.games)} of its ${plural(f.of, "five-stack game", "five-stack games")} ended between 15:00 and 15:59 (${pct(f.games, f.of)}). For most accounts that's under 2%.</li>`);
  }
  if (ev.flagged_games) {
    out.push(`<li>Was on a flagged team in ${plural(ev.flagged_games, "game", "games")} here.</li>`);
  }
  return out.join("");
}

// ---- paged tables: render only the visible page of an in-memory list ----
export function pagedTable(o) {
  let q = "";
  let size = Number(o.size?.value) || o.pageSize || 25;
  let page = 1;
  let filter = o.filter || null;
  const filtered = () => {
    let f = q ? o.rows.filter((r) => o.searchOf(r).includes(q)) : o.rows;
    if (filter) f = f.filter(filter);
    return f;
  };
  function render() {
    const f = filtered();
    const pages = Math.max(1, Math.ceil(f.length / size));
    page = Math.min(Math.max(1, page), pages);
    const slice = f.slice((page - 1) * size, page * size);
    o.body.innerHTML = slice.length ? slice.map(o.rowHtml).join("") : o.emptyHtml || "";
    if (o.count) o.count.textContent = `${num(f.length)} ${f.length === 1 ? o.noun?.[0] ?? "row" : o.noun?.[1] ?? "rows"}`;
    if (o.page) o.page.textContent = `${page} of ${pages}`;
    if (o.prev) o.prev.disabled = page <= 1;
    if (o.next) o.next.disabled = page >= pages;
  }
  const top = () => o.body.closest(".overflow-auto")?.scrollTo({ top: 0 });
  o.search?.addEventListener("input", () => { q = o.search.value.trim().toLowerCase(); page = 1; render(); });
  o.size?.addEventListener("change", () => { size = Number(o.size.value); page = 1; render(); });
  o.prev?.addEventListener("click", () => { page--; render(); top(); });
  o.next?.addEventListener("click", () => { page++; render(); top(); });
  render();
  return {
    setFilter(fn) { filter = fn; page = 1; render(); },
  };
}

// Markup for the controls of one paged table; ids are prefixed.
export function pager(id) {
  return `<div class="mt-3 flex items-center justify-between text-[12px] text-ink-3">
    <span id="${id}-count" class="tnum"></span>
    <div class="flex items-center gap-2">
      <button id="${id}-prev" class="btn btn-ghost" disabled>Previous</button>
      <span id="${id}-page" class="tnum"></span>
      <button id="${id}-next" class="btn btn-ghost" disabled>Next</button>
    </div>
  </div>`;
}

export const pagerRefs = (id) => ({
  count: document.getElementById(`${id}-count`),
  prev: document.getElementById(`${id}-prev`),
  next: document.getElementById(`${id}-next`),
  page: document.getElementById(`${id}-page`),
  search: document.getElementById(`${id}-search`),
  size: document.getElementById(`${id}-size`),
});
