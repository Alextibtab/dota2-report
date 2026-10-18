// Build-time data loader (cwd must be site/ when building).
// Lazy singletons: each file is read and parsed once per build.
import { readdirSync, readFileSync } from "node:fs";

let _network = null;
let _players = null;
let _heroSlugs = null;

export function getNetwork() {
  if (!_network) _network = JSON.parse(readFileSync("src/data/network.json", "utf8"));
  return _network;
}

export function getPlayers() {
  if (!_players) _players = JSON.parse(readFileSync("src/data/players.json", "utf8"));
  return _players;
}

// Map hero display names to the icon filenames actually on disk. Match pages
// only know the display name (e.g. "Nature's Prophet"), whose naive slug
// ("nature-s-prophet") doesn't always match Dotabuff's file ("natures-prophet").
export function heroSlug(name) {
  if (!_heroSlugs) {
    _heroSlugs = new Map();
    for (const f of readdirSync("public/assets/heroes")) {
      if (f.endsWith(".jpg")) {
        const stem = f.slice(0, -4);
        _heroSlugs.set(stem.toLowerCase().replace(/[^a-z0-9]+/g, ""), stem);
      }
    }
  }
  const key = name.toLowerCase().replace(/[^a-z0-9]+/g, "");
  return _heroSlugs.get(key) ?? name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
}
