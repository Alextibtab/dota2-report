// Build-time data loader (cwd must be site/ when building).
// Lazy singletons: each file is read and parsed once per build.
import { readFileSync } from "node:fs";

let _network = null;
let _players = null;

export function getNetwork() {
  if (!_network) _network = JSON.parse(readFileSync("src/data/network.json", "utf8"));
  return _network;
}

export function getPlayers() {
  if (!_players) _players = JSON.parse(readFileSync("src/data/players.json", "utf8"));
  return _players;
}
