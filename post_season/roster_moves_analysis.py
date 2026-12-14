"""Split your rostered points by how each player was acquired.

Usage: python roster_moves_analysis.py <repo>/fantasydrafter <my_draft.csv> <transactions.csv> <out_dir>
Counts a player's weekly points only for games that kicked off while he was on
the roster. ESPN's activity export excludes lineup moves, so this is points
ROSTERED, not points STARTED.
"""
import os
import sys
from datetime import datetime
from pathlib import Path

pkg_dir, draft_path, tx_path, out_dir = sys.argv[1:5]
sys.path.insert(0, pkg_dir)
import nflreadpy as nfl
import polars as pl
from bin.compute_fantasy_points import (
    compute_fantasy_points, compute_kicker_points, load_defense_weekly_stats, compute_defense_points,
)

SEASON = int(os.environ.get("SEASON", 2026))
LAST_FANTASY_WEEK = int(os.environ.get("LAST_FANTASY_WEEK", 15))  # later NFL weeks do not count
out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)

weekly = nfl.load_player_stats(seasons=[SEASON], summary_level="week").filter((pl.col("season_type") == "REG") & (pl.col("week") <= LAST_FANTASY_WEEK))
skill = compute_fantasy_points(weekly.filter(pl.col("position").is_in(["QB", "RB", "WR", "TE"])))
kick = compute_kicker_points(weekly)
cols = ["player_id", "player_display_name", "position", "week", "game_id", "fantasy_points"]
pts = pl.concat([skill.select(cols), kick.select(cols)])
teams = nfl.load_teams().select(["team_abbr", "team_nick"]).unique("team_abbr")
dfn = compute_defense_points(load_defense_weekly_stats([SEASON]).filter(pl.col("week") <= LAST_FANTASY_WEEK)).join(teams, left_on="team", right_on="team_abbr", how="left")
pts = pl.concat([pts, dfn.select([
    pl.col("team").alias("player_id"), (pl.col("team_nick") + " D/ST").alias("player_display_name"),
    pl.lit("DEF").alias("position"), "week", "game_id", "fantasy_points"])])

sched = nfl.load_schedules([SEASON]).select(["game_id", "gameday", "gametime"])
pts = pts.join(sched, on="game_id", how="left").with_columns(
    (pl.col("gameday") + " " + pl.col("gametime")).str.strptime(pl.Datetime, "%Y-%m-%d %H:%M").alias("kickoff"))

# Ownership events: draft = add before the season, then ESPN transactions in order.
draft = pl.read_csv(draft_path, schema_overrides={"player_id": pl.Utf8})
events = [(datetime(2026, 9, 1), "add", r["player_name"], r["position"], "draft") for r in draft.iter_rows(named=True)]
tx = pl.read_csv(tx_path)
for r in tx.iter_rows(named=True):
    events.append((datetime.strptime(f"{r['date']} {r['time']}", "%Y-%m-%d %H:%M"), r["action"], r["player_name"], r["position"], r["via"] or ""))
events.sort(key=lambda e: e[0])

names = {n for _, _, n, _, _ in events}
id_map = (pts.filter(pl.col("player_display_name").is_in(list(names)))
          .group_by(["player_display_name", "position"]).agg(pl.col("player_id").first()))
lookup = {(r["player_display_name"], r["position"]): r["player_id"] for r in id_map.iter_rows(named=True)}
unmatched = sorted({(n, p) for _, _, n, p, _ in events if (n, p) not in lookup})
if unmatched:
    print("No 2026 stats found for (treated as 0 pts):", unmatched)

rows = []
for (name, pos) in sorted({(n, p) for _, _, n, p, _ in events}):
    evs = [e for e in events if e[2] == name and e[3] == pos]
    first_add = next((e for e in evs if e[1] == "add"), None)
    source = first_add[4] if first_add else "unknown"
    source = {"waivers": "waivers/FA", "free agency": "waivers/FA"}.get(source, source)
    pid = lookup.get((name, pos))
    games = pts.filter(pl.col("player_id") == pid) if pid else pts.clear()
    owned_pts = not_owned_pts = 0.0; owned_games = 0
    for g in games.iter_rows(named=True):
        prior = [e for e in evs if e[0] < g["kickoff"]]
        if prior and prior[-1][1] == "add":
            owned_pts += g["fantasy_points"]; owned_games += 1
        else:
            not_owned_pts += g["fantasy_points"]
    on_roster_now = evs[-1][1] == "add"
    rows.append({"player": name, "position": pos, "acquired_via": source, "on_roster_now": on_roster_now,
                 "games_rostered": owned_games, "pts_while_rostered": round(owned_pts, 1),
                 "pts_elsewhere": round(not_owned_pts, 1), "times_added": sum(e[1] == "add" for e in evs)})
res = pl.DataFrame(rows).sort("pts_while_rostered", descending=True)
res.write_csv(out / "roster_points_by_acquisition.csv")
summary = res.group_by("acquired_via").agg(
    pl.len().alias("players"), pl.col("pts_while_rostered").sum().round(1), pl.col("pts_elsewhere").sum().round(1)
).sort("pts_while_rostered", descending=True)
summary.write_csv(out / "roster_points_summary.csv")
pl.Config.set_tbl_rows(80); pl.Config.set_tbl_width_chars(200)
print("Weeks in data:", int(pts["week"].max())); print(res); print(summary)
