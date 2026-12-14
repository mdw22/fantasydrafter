// Replay a past draft pick by pick and show what Robust RB would have
// recommended at each of your picks, under the 2026 rule and the current
// one, given who was actually gone by then.
//
// Usage:
//   node scripts/replay_draft.mjs --board <cheat_sheet.json> --recap <draft_recap_with_actuals.csv>
//        --team "<your fantasy team>" [--ecr-from <newer cheat_sheet.json>] [--points <player_id,season_pts csv>]
//   node scripts/replay_draft.mjs --board <cheat_sheet.json> --simulate-slot 5 [--ecr-from ...] [--points ...]
//
// --simulate-slot drafts a whole mock instead: you follow each rule's
// recommendation from that slot, every other team takes the best
// consensus (ecr_overall) player left. Shows the rosters each rule builds.
//
// --recap needs columns overall_pick, round, fantasy_team, player_id (the
// post-season kit's output/draft_recap_with_actuals.csv). --ecr-from copies
// ecr_overall from another board, for draft-day snapshots made before the
// consensus column existed. --points adds actual season points per pick.

import { readFileSync } from "node:fs";
import {
  buildScoreContext,
  compareByScoreThenVBD,
  computeRosterCounts,
  isPositionFull,
  makeRobustRB,
  robustRB2026,
  tierCliffAlerts,
} from "../src/strategies.js";

function args() {
  const out = {};
  const a = process.argv.slice(2);
  for (let i = 0; i < a.length; i += 2) out[a[i].replace(/^--/, "")] = a[i + 1];
  const need = out["simulate-slot"] ? ["board"] : ["board", "recap", "team"];
  for (const k of need) if (!out[k]) throw new Error(`--${k} is required`);
  return out;
}

function readCsv(path) {
  const [head, ...rows] = readFileSync(path, "utf8").trim().split(/\r?\n/);
  const cols = head.split(",");
  return rows.map((line) => {
    // Simple CSV: quoted fields may contain commas.
    const vals = line.match(/("([^"]|"")*"|[^,]*)(,|$)/g).map((v) => v.replace(/,$/, "").replace(/^"|"$/g, ""));
    return Object.fromEntries(cols.map((c, i) => [c, vals[i]]));
  });
}

export function recommend(scoreFn, available, rosterCounts, round, nextPick, picksMade, totalPicks) {
  if (picksMade >= totalPicks - 2) {
    const missing = ["DEF", "K"].filter((p) => (rosterCounts[p] ?? 0) === 0);
    const forced = available.filter((p) => missing.includes(p.position)).sort((a, b) => b.vbd - a.vbd);
    if (forced.length) return forced[0];
  }
  const ctx = buildScoreContext(available, nextPick);
  const eligible = available
    .filter((p) => !isPositionFull(p.position, rosterCounts))
    .map((p) => ({ ...p, strategyScore: scoreFn(p, rosterCounts, round, ctx) }));
  eligible.sort(compareByScoreThenVBD);
  return eligible[0] ?? null;
}

function main() {
  const opt = args();
  if (opt["simulate-slot"]) return mainSimulate(opt);
  const { board, points } = loadBoard(opt);
  const recap = readCsv(opt.recap).map((r) => ({ ...r, overall_pick: Number(r.overall_pick), round: Number(r.round) }));
  recap.sort((a, b) => a.overall_pick - b.overall_pick);
  const byId = new Map(board.map((p) => [p.player_id, p]));
  const mine = recap.filter((r) => r.fantasy_team === opt.team);
  if (!mine.length) throw new Error(`no picks for team ${opt.team}`);

  const rules = { "2026 rule": robustRB2026, "new rule": makeRobustRB() };
  const pts = (p) => (p && points.size ? ` ${Math.round(points.get(p.player_id) ?? 0)}` : "");
  const label = (p) => (p ? `${p.player_display_name} (${p.position}${pts(p)})` : "-");

  console.log(`pick | took | ${Object.keys(rules).join(" | ")} | QB/TE cliff alert`);
  mine.forEach((pick, i) => {
    const gone = new Set(recap.filter((r) => r.overall_pick < pick.overall_pick).map((r) => r.player_id));
    const available = board.filter((p) => !gone.has(p.player_id));
    const myIds = new Set(mine.slice(0, i).map((r) => r.player_id));
    const counts = computeRosterCounts(board, myIds);
    // Picks Mike made that weren't on this board still fill a position.
    for (const r of mine.slice(0, i)) if (!byId.has(r.player_id)) counts[r.position] = (counts[r.position] ?? 0) + 1;
    const nextPick = mine[i + 1]?.overall_pick ?? null;
    const recs = Object.values(rules).map((fn) =>
      recommend(fn, available, counts, pick.round, nextPick, i, mine.length)
    );
    const took = byId.get(pick.player_id) ?? { player_display_name: pick.player_name, position: pick.position, player_id: pick.player_id };
    const alerts = tierCliffAlerts(available, counts, nextPick, pick.overall_pick)
      .map((a) => `${a.position} T${a.tier}`)
      .join(", ");
    console.log(`${pick.overall_pick} | ${label(took)} | ${recs.map(label).join(" | ")} | ${alerts || ""}`);
  });
}

function loadBoard(opt) {
  const board = JSON.parse(readFileSync(opt.board, "utf8"));
  if (opt["ecr-from"]) {
    const ecr = new Map(JSON.parse(readFileSync(opt["ecr-from"], "utf8")).map((p) => [p.player_id, p.ecr_overall]));
    for (const p of board) p.ecr_overall = ecr.get(p.player_id) ?? null;
  }
  const points = new Map();
  if (opt.points) for (const r of readCsv(opt.points)) points.set(r.player_id, Number(r.season_pts));
  return { board, points };
}

function mainSimulate(opt) {
  const { board, points } = loadBoard(opt);
  simulate(board, Number(opt["simulate-slot"]), points);
}

function simulate(board, slot, points, teamCount = 14, rounds = 16) {
  const rules = { "2026 rule": robustRB2026, "new rule": makeRobustRB() };
  const marketOrder = [...board].sort(
    (a, b) => (a.ecr_overall ?? 1e9) - (b.ecr_overall ?? 1e9) || a.vbd_rank_overall - b.vbd_rank_overall
  );
  const myPicks = [];
  for (let r = 1; r <= rounds; r++) myPicks.push(r % 2 ? (r - 1) * teamCount + slot : (r - 1) * teamCount + (teamCount - slot + 1));
  for (const [name, fn] of Object.entries(rules)) {
    const gone = new Set();
    const mineIds = new Set();
    const lines = [];
    let total = 0;
    for (let pick = 1; pick <= teamCount * rounds; pick++) {
      const available = board.filter((p) => !gone.has(p.player_id));
      const i = myPicks.indexOf(pick);
      let p;
      if (i >= 0) {
        const counts = computeRosterCounts(board, mineIds);
        const round = Math.ceil(pick / teamCount);
        p = recommend(fn, available, counts, round, myPicks[i + 1] ?? null, i, rounds);
        mineIds.add(p.player_id);
        total += points.get(p.player_id) ?? 0;
        lines.push(`  ${pick}: ${p.player_display_name} (${p.position}, board #${p.vbd_rank_overall}, mkt #${Math.round(p.ecr_overall ?? 0) || "-"}${points.size ? `, ${Math.round(points.get(p.player_id) ?? 0)} pts` : ""})`);
      } else {
        p = marketOrder.find((x) => !gone.has(x.player_id));
      }
      gone.add(p.player_id);
    }
    console.log(`${name}${points.size ? ` (roster total ${Math.round(total)} actual pts)` : ""}:\n${lines.join("\n")}`);
  }
}

main();
