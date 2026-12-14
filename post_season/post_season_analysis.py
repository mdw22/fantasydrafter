"""Score your draft and the draft-day board against actual results.

Usage: python post_season_analysis.py <repo>/fantasydrafter <cheat_sheet.json> <my_draft.csv> <out_dir>
Reuses the repo's own scoring functions so actual points match the league
scoring the projections were built for. Rerun after week 18 for final numbers.
"""
import json, sys, os
from pathlib import Path

pkg_dir, sheet_path, draft_path, out_dir = sys.argv[1:5]
sys.path.insert(0, pkg_dir)
import nflreadpy as nfl
import polars as pl
from bin.compute_fantasy_points import (
    compute_fantasy_points, build_season_summary, compute_kicker_points,
    build_kicker_season_summary, load_defense_weekly_stats,
    compute_defense_points, build_defense_season_summary,
)

SEASON = int(os.environ.get("SEASON", 2026))
LAST_FANTASY_WEEK = int(os.environ.get("LAST_FANTASY_WEEK", 15))  # later NFL weeks do not count
out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)

weekly = nfl.load_player_stats(seasons=[SEASON], summary_level="week").filter((pl.col("season_type") == "REG") & (pl.col("week") <= LAST_FANTASY_WEEK))
weeks_done = int(weekly["week"].max())
skill = build_season_summary(compute_fantasy_points(weekly))
kick = build_kicker_season_summary(compute_kicker_points(weekly))
teams = nfl.load_teams().select(["team_abbr", "team_nick"]).unique("team_abbr")
dfn = build_defense_season_summary(compute_defense_points(load_defense_weekly_stats([SEASON]).filter(pl.col("week") <= LAST_FANTASY_WEEK)), teams)
cols = ["player_id", "player_display_name", "position", "games_played", "fantasy_points_total", "fantasy_points_per_game"]
actual = pl.concat([skill.select(cols), kick.select(cols), dfn.select(cols)])
actual = actual.with_columns(
    pl.col("fantasy_points_total").rank("ordinal", descending=True).over("position").cast(pl.Int64).alias("actual_pos_rank")
)

board = pl.DataFrame(json.load(open(sheet_path))).with_columns(
    (pl.col("projected_fantasy_points") * weeks_done / 18).alias("proj_to_date")  # 18 weeks incl. bye
)
joined = board.join(actual.drop(["player_display_name", "position"]), on="player_id", how="left").with_columns(
    pl.col("fantasy_points_total").fill_null(0.0).alias("actual_pts"),
    pl.col("games_played").fill_null(0).alias("games"),
).with_columns(
    (pl.col("actual_pts") - pl.col("proj_to_date")).alias("pts_vs_proj"),
    (pl.col("projected_fantasy_points") / 17).alias("proj_ppg"),
)

# --- My roster ---
draft = pl.read_csv(draft_path, schema_overrides={"player_id": pl.Utf8})
mine = draft.join(joined.drop("position"), on="player_id", how="left").join(
    actual.select(["player_id", pl.col("actual_pos_rank").alias("pos_rank_if_unboarded"), pl.col("fantasy_points_total").alias("pts_if_unboarded"), pl.col("games_played").alias("g_if_unboarded")]),
    on="player_id", how="left")
mine = mine.with_columns(
    pl.coalesce("actual_pts", "pts_if_unboarded").alias("actual_pts"),
    pl.coalesce("games", "g_if_unboarded").alias("games"),
    pl.coalesce("actual_pos_rank", "pos_rank_if_unboarded").alias("actual_pos_rank"),
).select([
    "overall_pick", "round", "player_name", "position", "vbd_rank_overall", "position_rank", "tier",
    pl.col("projected_fantasy_points").round(0).alias("proj_season"), pl.col("proj_to_date").round(0),
    pl.col("actual_pts").round(1), "games", pl.col("pts_vs_proj").round(1), "actual_pos_rank",
])
mine.write_csv(out / "my_roster_vs_actual.csv")

# --- Board accuracy, top of each position ---
rows = []
for pos, n in {"QB": 24, "RB": 48, "WR": 60, "TE": 20, "K": 14, "DEF": 14}.items():
    sub = joined.filter((pl.col("position") == pos) & (pl.col("position_rank") <= n))
    corr = sub.select(pl.corr("projected_fantasy_points", "actual_pts", method="spearman")).item()
    top12_proj = set(sub.filter(pl.col("position_rank") <= 12)["player_id"])
    top12_act = set(actual.filter((pl.col("position") == pos) & (pl.col("actual_pos_rank") <= 12))["player_id"])
    rows.append({"position": pos, "players": sub.height, "rank_corr": round(corr, 3),
                 "top12_hit_rate": round(len(top12_proj & top12_act) / 12, 2),
                 "mean_pts_vs_proj": round(sub["pts_vs_proj"].mean(), 1)})
acc = pl.DataFrame(rows); acc.write_csv(out / "board_accuracy_by_position.csv")

top150 = joined.filter(pl.col("vbd_rank_overall") <= 150).sort("pts_vs_proj")
keep = ["vbd_rank_overall", "player_display_name", "position", pl.col("proj_to_date").round(0), pl.col("actual_pts").round(1), "games", pl.col("pts_vs_proj").round(1)]
top150.head(20).select(keep).write_csv(out / "biggest_misses_top150.csv")
top150.tail(20).reverse().select(keep).write_csv(out / "biggest_beats_top150.csv")

# Breakout scorers the board had low or missed entirely
breakouts = actual.join(board.select(["player_id", "vbd_rank_overall", "position_rank"]), on="player_id", how="left").filter(
    pl.col("position").is_in(["QB", "RB", "WR", "TE"]) & (pl.col("actual_pos_rank") <= 24)
    & (pl.col("vbd_rank_overall").is_null() | (pl.col("vbd_rank_overall") > 150))
).sort("fantasy_points_total", descending=True).select(
    ["player_display_name", "position", "actual_pos_rank", pl.col("fantasy_points_total").round(1), "vbd_rank_overall", "position_rank"])
breakouts.write_csv(out / "breakouts_board_missed.csv")

pl.Config.set_tbl_rows(40); pl.Config.set_tbl_cols(20); pl.Config.set_tbl_width_chars(250)
print(f"Weeks complete: {weeks_done}")
print(mine); print(acc); print(top150.head(12).select(keep)); print(top150.tail(12).reverse().select(keep)); print(breakouts.head(15))
