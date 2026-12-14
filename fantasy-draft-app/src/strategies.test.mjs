// Run with: npm test (node --test src/strategies.test.mjs)
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  buildScoreContext,
  makeRobustRB,
  robustRB2026,
  tierCliffAlerts,
  ROBUST_MAX_LIFT_SPOTS,
} from "./strategies.js";

const noRoster = { QB: 0, RB: 0, WR: 0, TE: 0, K: 0, DEF: 0 };

function boardOf(n) {
  // Players ranked 1..n by vbd (100, 99, ...), alternating WR/RB.
  return Array.from({ length: n }, (_, i) => ({
    player_id: `p${i}`,
    position: i % 2 ? "RB" : "WR",
    vbd: 100 - i,
    tier: 1,
    ecr_overall: i + 1,
  }));
}

test("boost lifts a player at most ROBUST_MAX_LIFT_SPOTS above his raw rank", () => {
  const board = boardOf(60);
  const rb = { ...board[41], vbd: 59, ecr_overall: null }; // rank 42, no market rank
  const ctx = buildScoreContext(board, null);
  const score = makeRobustRB({ multiplier: 3 })(rb, noRoster, 1, ctx);
  const capRankValue = ctx.availableValues[41 - ROBUST_MAX_LIFT_SPOTS];
  assert.equal(score, capRankValue);
  // The 2026 rule had no cap.
  assert.ok(robustRB2026(rb, noRoster, 1, ctx) > capRankValue);
});

test("no boost when consensus says he lasts to the next pick", () => {
  const board = boardOf(60);
  const rb = { position: "RB", vbd: 50, ecr_overall: 120 };
  const ctx = buildScoreContext(board, 40);
  assert.equal(makeRobustRB()(rb, noRoster, 2, ctx), 50);
  const soon = { ...rb, ecr_overall: 30 };
  assert.ok(makeRobustRB()(soon, noRoster, 2, ctx) > 50);
});

test("no boost once the target count is met, or for negative value", () => {
  const ctx = buildScoreContext(boardOf(10), null);
  assert.equal(makeRobustRB()({ position: "RB", vbd: 40 }, { ...noRoster, RB: 3 }, 2, ctx), 40);
  assert.equal(makeRobustRB()({ position: "RB", vbd: -5 }, noRoster, 2, ctx), -5);
});

test("tier-cliff alert fires only when the tier likely empties and the drop is big", () => {
  const te = (id, vbd, tier, ecr) => ({ player_id: id, position: "TE", vbd, tier, ecr_overall: ecr });
  const available = [te("a", 60, 2, 20), te("b", 55, 2, 22), te("c", 20, 3, 80)];
  const alerts = tierCliffAlerts(available, noRoster, 40, 18);
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].position, "TE");
  assert.equal(Math.round(alerts[0].drop), 40);
  // Already have a TE, round 1, or a small drop: no alert.
  assert.equal(tierCliffAlerts(available, { ...noRoster, TE: 1 }, 40, 18).length, 0);
  assert.equal(tierCliffAlerts(available, noRoster, 40, 5).length, 0);
  assert.equal(tierCliffAlerts([te("a", 60, 2, 20), te("c", 50, 3, 80)], noRoster, 40, 18).length, 0);
  // Tier likely still there at the next pick: no alert.
  assert.equal(tierCliffAlerts([te("a", 60, 2, 90), te("c", 20, 3, 120)], noRoster, 40, 18).length, 0);
});
