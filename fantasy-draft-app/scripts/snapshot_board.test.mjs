import { test } from "node:test";
import assert from "node:assert/strict";
import { join } from "node:path";
import { draftSeason, snapshotPath } from "./snapshot_board.mjs";

test("reads the draft season from config.py", () => {
  assert.equal(draftSeason("# x\nCURRENT_SEASON_OVERRIDE = 2027\n"), 2027);
  assert.throws(() => draftSeason("nothing here"));
});

test("never overwrites: adds -2, -3 for repeats on the same day", () => {
  const taken = new Set([
    join("s", "2027", "cheat_sheet_2027-08-29_deploy.json"),
    join("s", "2027", "cheat_sheet_2027-08-29_deploy-2.json"),
  ]);
  const path = snapshotPath("s", 2027, "2027-08-29", "deploy", (p) => taken.has(p));
  assert.equal(path, join("s", "2027", "cheat_sheet_2027-08-29_deploy-3.json"));
  assert.equal(snapshotPath("s", 2027, "2027-08-29", "", () => false), join("s", "2027", "cheat_sheet_2027-08-29.json"));
});
