// Save a dated copy of the current board (public/data/cheat_sheet.json)
// under snapshots/<season>/, so the board you drafted with is kept in git
// and later post-season analysis and replays can use it.
//
// Usage: npm run snapshot [-- <label>]     e.g. npm run snapshot -- draft-day
// Runs automatically before `npm run deploy` (label "deploy").
// Never overwrites an existing snapshot; a second one on the same day
// gets a -2, -3, ... suffix. Commit the new file afterwards.

import { copyFileSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const appDir = join(dirname(fileURLToPath(import.meta.url)), "..");
const source = join(appDir, "public", "data", "cheat_sheet.json");
const configPath = join(appDir, "..", "fantasydrafter", "lib", "config.py");

export function draftSeason(configText) {
  const m = configText.match(/^CURRENT_SEASON_OVERRIDE\s*=\s*(\d{4})/m);
  if (!m) throw new Error("CURRENT_SEASON_OVERRIDE not found in config.py");
  return Number(m[1]);
}

export function snapshotPath(dir, season, date, label, exists = existsSync) {
  const base = `cheat_sheet_${date}${label ? `_${label}` : ""}`;
  let path = join(dir, String(season), `${base}.json`);
  for (let n = 2; exists(path); n++) path = join(dir, String(season), `${base}-${n}.json`);
  return path;
}

function main() {
  if (!existsSync(source)) throw new Error(`no board at ${source}; run npm run refresh-data first`);
  const label = (process.argv[2] ?? "").replace(/[^A-Za-z0-9-]/g, "");
  const season = draftSeason(readFileSync(configPath, "utf8"));
  const now = new Date();
  const date = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  const dest = snapshotPath(join(appDir, "snapshots"), season, date, label);
  mkdirSync(dirname(dest), { recursive: true });
  copyFileSync(source, dest);
  console.log(`Saved ${dest}`);
}

if (process.argv[1] === fileURLToPath(import.meta.url)) main();
