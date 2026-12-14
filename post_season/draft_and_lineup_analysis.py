"""Draft availability and lineup (start/sit) analysis for your season.

Usage: python draft_and_lineup_analysis.py <repo>/fantasydrafter <post-season dir> <cheat_sheet.json>
Reads draft_recap_2026.csv, my_draft_2026.csv, transactions_2026.csv, lineup_moves_2026.csv.
ESPN export times are Pacific; nflverse kickoffs are Eastern (+3h applied).
"""
import json, re, sys, os
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

pkg_dir, base, sheet_path = sys.argv[1:4]
base = Path(base); out = base / "output"; out.mkdir(exist_ok=True)
sys.path.insert(0, pkg_dir)
import nflreadpy as nfl
import polars as pl
from bin.compute_fantasy_points import compute_fantasy_points, compute_kicker_points, load_defense_weekly_stats, compute_defense_points

SEASON = int(os.environ.get("SEASON", 2026))
LAST_FANTASY_WEEK = int(os.environ.get("LAST_FANTASY_WEEK", 15))  # last week of the fantasy season
PT_TO_ET = timedelta(hours=3)

def norm(s):
    s = re.sub(r"\b(jr|sr|ii|iii|iv|v)\.?$", "", s.lower().strip())
    return re.sub(r"[^a-z]", "", s)

# ---------- weekly points (league scoring) ----------
weekly = nfl.load_player_stats(seasons=[SEASON], summary_level="week").filter(
    (pl.col("season_type") == "REG") & (pl.col("week") <= LAST_FANTASY_WEEK))
cols = ["player_id", "player_display_name", "position", "week", "game_id", "fantasy_points"]
pts = pl.concat([compute_fantasy_points(weekly.filter(pl.col("position").is_in(["QB", "RB", "WR", "TE"]))).select(cols),
                 compute_kicker_points(weekly).select(cols)])
teams = nfl.load_teams().select(["team_abbr", "team_nick"]).unique("team_abbr")
dfn = compute_defense_points(load_defense_weekly_stats([SEASON]).filter(pl.col("week") <= LAST_FANTASY_WEEK)).join(
    teams, left_on="team", right_on="team_abbr", how="left")
pts = pl.concat([pts, dfn.select([pl.col("team").alias("player_id"), (pl.col("team_nick") + " D/ST").alias("player_display_name"),
                                  pl.lit("DEF").alias("position"), "week", "game_id", "fantasy_points"])])
sched = nfl.load_schedules([SEASON]).select(["game_id", "gameday", "gametime"])
pts = pts.join(sched, on="game_id", how="left").with_columns(
    (pl.col("gameday") + " " + pl.col("gametime")).str.strptime(pl.Datetime, "%Y-%m-%d %H:%M").alias("kickoff_et"))
weeks_done = int(pts["week"].max())
season = pts.group_by(["player_id", "player_display_name", "position"]).agg(
    pl.col("fantasy_points").sum().alias("season_pts"), pl.len().alias("games"))
key_to_id = {}
for r in season.sort("season_pts").iter_rows(named=True):  # higher scorer wins on name collisions
    key_to_id[(norm(r["player_display_name"]), r["position"])] = r["player_id"]
def pid(name, pos):
    return key_to_id.get((norm(name), pos))
season_pts = {r["player_id"]: r["season_pts"] for r in season.iter_rows(named=True)}

board = {p["player_id"]: p for p in json.load(open(sheet_path))}

# ---------- 1. Draft: who was available at each of your picks ----------
recap = pl.read_csv(base / "draft_recap_2026.csv")
recap = recap.with_columns(pl.struct(["player_name", "position"]).map_elements(
    lambda s: pid(s["player_name"], s["position"]), return_dtype=pl.Utf8).alias("player_id"))
recap = recap.with_columns(
    pl.col("player_id").replace_strict(season_pts, default=0.0, return_dtype=pl.Float64).alias("season_pts"),
    pl.col("player_id").map_elements(lambda i: board.get(i, {}).get("vbd_rank_overall"), return_dtype=pl.Int64).alias("board_rank"))
recap.write_csv(out / "draft_recap_with_actuals.csv")
unmatched = recap.filter(pl.col("player_id").is_null())["player_name"].to_list()
MIKE = os.environ["MY_FANTASY_TEAM"]  # your team name as ESPN shows it

# Undrafted players count as "available" too, but anyone can get them off waivers; keep to drafted pool + note.
rows = []
for p in recap.filter(pl.col("fantasy_team") == MIKE).iter_rows(named=True):
    avail = recap.filter(pl.col("overall_pick") >= p["overall_pick"])
    # "Realistic" alternatives: players taken within the next 14 picks (before your next turn)
    nxt = recap.filter((pl.col("overall_pick") > p["overall_pick"]) & (pl.col("fantasy_team") == MIKE))["overall_pick"].min() or 999
    window = avail.filter(pl.col("overall_pick") < nxt)
    best_any = avail.sort("season_pts", descending=True).row(0, named=True)
    best_window = window.sort("season_pts", descending=True).row(0, named=True)
    best_pos = avail.filter(pl.col("position") == p["position"]).sort("season_pts", descending=True).row(0, named=True)
    board_pick = avail.filter(pl.col("board_rank").is_not_null()).sort("board_rank").row(0, named=True)
    rows.append({"pick": p["overall_pick"], "round": p["round"], "mike_took": p["player_name"], "pos": p["position"],
                 "pts": round(p["season_pts"], 1),
                 "best_before_next_pick": f"{best_window['player_name']} ({best_window['position']}, {best_window['season_pts']:.0f})",
                 "best_same_pos_left": f"{best_pos['player_name']} ({best_pos['season_pts']:.0f})",
                 "best_anyone_left": f"{best_any['player_name']} ({best_any['position']}, {best_any['season_pts']:.0f})",
                 "board_top_available": f"{board_pick['player_name']} (#{board_pick['board_rank']}, {board_pick['season_pts']:.0f})",
                 "gap_vs_next_pick_best": round(best_window["season_pts"] - p["season_pts"], 1)})
avail_df = pl.DataFrame(rows); avail_df.write_csv(out / "draft_pick_alternatives.csv")

team_rank = recap.group_by("fantasy_team").agg(pl.col("season_pts").sum().round(1).alias("drafted_players_total_pts")).sort(
    "drafted_players_total_pts", descending=True).with_row_index("rank", offset=1)
team_rank.write_csv(out / "league_draft_haul_ranking.csv")

# ---------- 2. Lineups: started vs bench ----------
draft = pl.read_csv(base / "my_draft_2026.csv", schema_overrides={"player_id": pl.Utf8})
initial = {"Patrick Mahomes": "QB", "Kyren Williams": "RB", "Cam Skattebo": "RB", "Puka Nacua": "WR", "Zay Flowers": "WR",
           "Tucker Kraft": "TE", "Tony Pollard": "FLEX", "Jaguars D/ST": "D/ST", "Chase McLaughlin": "K"}  # ESPN default fill by draft order
slot, pos_of = {}, {}
groups = defaultdict(list)  # minute -> events
for r in draft.iter_rows(named=True):
    slot[r["player_name"]] = initial.get(r["player_name"], "BE"); pos_of[r["player_name"]] = r["position"]
for r in pl.read_csv(base / "transactions_2026.csv").iter_rows(named=True):
    t = datetime.strptime(f"{r['date']} {r['time']}", "%Y-%m-%d %H:%M") + PT_TO_ET
    groups[t].append({"kind": r["action"], "name": r["player_name"], "pos": r["position"]})
for r in pl.read_csv(base / "lineup_moves_2026.csv").iter_rows(named=True):
    t = datetime.strptime(r["datetime_pt"], "%Y-%m-%d %H:%M") + PT_TO_ET
    groups[t].append({"kind": "move", "name": r["player_name"], "pos": r["position"], "frm": r["from_slot"], "to": r["to_slot"]})

def fits(slot_name, pos):
    return slot_name == pos or (slot_name == "FLEX" and pos in ("RB", "WR", "TE")) or (slot_name == "D/ST" and pos == "DEF")

# Replay: ESPN lists same-minute events in no reliable order, so within a minute apply
# moves whose from-slot matches the current state first; an add paired with a drop
# inherits the dropped player's starting slot when the position fits (ESPN behavior).
timeline = []  # (time, state dict after the minute's events)
state = dict(slot); bad = 0
for t in sorted(groups):
    todo = list(groups[t])
    while todo:
        pick = next((e for e in todo if e["kind"] == "move" and state.get(e["name"]) == e["frm"]), None) \
            or next((e for e in todo if e["kind"] == "add"), None) \
            or next((e for e in todo if e["kind"] == "drop"), None) or todo[0]
        todo.remove(pick); pos_of.setdefault(pick["name"], pick["pos"])
        if pick["kind"] == "move":
            if state.get(pick["name"]) != pick["frm"]:
                bad += 1
                print("lineup log mismatch:", t, pick["name"], pick["frm"], "->", pick["to"], "| replay had", state.get(pick["name"]))
            state[pick["name"]] = pick["to"]
        elif pick["kind"] == "add":
            new_slot = "BE"
            for d in [e for e in todo if e["kind"] == "drop"]:
                s_ = state.get(d["name"], "BE")
                if s_ not in ("BE", "IR") and fits(s_, pick["pos"]):
                    new_slot = s_; todo.remove(d); state.pop(d["name"], None); break
            state[pick["name"]] = new_slot
        else:
            state.pop(pick["name"], None)
    timeline.append((t, dict(state)))

import bisect
times = [t for t, _ in timeline]
def state_at(t):
    i = bisect.bisect_left(times, t)  # events strictly before kickoff
    return timeline[i - 1][1] if i else slot

games_by_player = defaultdict(list)
for g in pts.iter_rows(named=True):
    games_by_player[g["player_id"]].append(g)
all_names = set(slot) | {e["name"] for evs in groups.values() for e in evs}

weekly_rows = []
for wk in range(1, weeks_done + 1):
    started = bench = 0.0; roster_scores = []
    for name in all_names:
        pos = pos_of.get(name); i = pid(name, pos) if pos else None
        if not i: continue
        for g in games_by_player[i]:
            if g["week"] != wk: continue
            s = state_at(g["kickoff_et"]).get(name)
            if s is None: continue
            fp = g["fantasy_points"]
            if s in ("BE", "IR"): bench += fp
            else: started += fp
            roster_scores.append((name, pos, fp, s))
    # Optimal lineup from players rostered at their kickoff (hindsight)
    by = defaultdict(list)
    for n, p, fp, s in roster_scores: by[p].append(fp)
    for p in by: by[p].sort(reverse=True)
    opt = sum(by["QB"][:1]) + sum(by["RB"][:2]) + sum(by["WR"][:2]) + sum(by["TE"][:1]) + sum(by["K"][:1]) + sum(by["DEF"][:1])
    flex = sorted(by["RB"][2:] + by["WR"][2:] + by["TE"][1:], reverse=True)[:1]
    opt += sum(flex)
    weekly_rows.append({"week": wk, "started_pts": round(started, 1), "optimal_pts": round(opt, 1),
                        "left_on_bench": round(opt - started, 1), "bench_total_pts": round(bench, 1)})
wk_df = pl.DataFrame(weekly_rows); wk_df.write_csv(out / "weekly_lineup_efficiency.csv")

pl.Config.set_tbl_rows(40); pl.Config.set_tbl_width_chars(260); pl.Config.set_fmt_str_lengths(40)
print("weeks:", weeks_done, "| unmatched recap names:", unmatched, "| lineup-state mismatches:", bad)
print(avail_df); print(team_rank); print(wk_df)
print("Season started:", wk_df["started_pts"].sum(), "optimal:", wk_df["optimal_pts"].sum(), "left:", wk_df["left_on_bench"].sum())
