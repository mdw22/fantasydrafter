"""
role_change.py

Adjusts projections for players whose situation changed since the
seasons the model learned from: a new team, or a move up or down the
depth chart.

Why: the model projects off a player's own past per-game rate. A backup
QB who becomes a starter (Kirk Cousins 2026: board QB34, finished QB9) or
a TE2 who becomes a TE1 (Isaiah Likely 2026: board TE31, finished TE2)
gets projected at backup volume, and a starter who lost his job keeps
his starter projection.

How:
  1. Preseason depth chart for the season (nflreadpy load_depth_charts):
     2025+ is ESPN daily snapshots, take the last one on or before
     DEPTH_SNAPSHOT_CUTOFF; 2024 and earlier is weekly, take week 1.
     Starter = depth 1 (any of the three WR spots counts for WR).
  2. Compare with the same thing for the previous season:
       promoted = starter now, not a starter last preseason
       demoted  = starter last preseason, not now
       same     = everything else
     and whether his team changed (current roster team vs. the team he
     played most games for last season).
  3. Multiply the projection by ROLE_CHANGE_FACTORS[(position, role,
     team_changed)], learned by bin/role_backtest.py from how far actual
     results landed from the model's projection for past players in the
     same situation (relative to players with no change), shrunk toward
     1.0 for small samples.

Players with no depth-chart or history info get no adjustment.
"""

from __future__ import annotations

import polars as pl

from lib.config import DEPTH_SNAPSHOT_CUTOFF, ROLE_CHANGE_FACTORS

SKILL = ["QB", "RB", "WR", "TE"]
NEW_FORMAT_FROM = 2025
TEAM_ALIASES = {"AZ": "ARI", "LAR": "LA", "JAC": "JAX"}


def load_preseason_depth(season: int, cutoff: str = DEPTH_SNAPSHOT_CUTOFF) -> pl.DataFrame:
    """player_id, depth_team, depth (1 = starter) for QB/RB/WR/TE."""
    import nflreadpy as nfl

    try:
        raw = nfl.load_depth_charts([season])
    except Exception as exc:  # noqa: BLE001
        print(f"  Warning: no depth charts for {season} ({exc.__class__.__name__}).")
        return pl.DataFrame(schema={"player_id": pl.Utf8, "depth_team": pl.Utf8, "depth": pl.Int64})

    if "dt" in raw.columns:
        d = raw.filter(pl.col("pos_abb").is_in(SKILL)).with_columns(pl.col("dt").str.slice(0, 10).alias("day"))
        eligible = d.filter(pl.col("day") <= f"{season}-{cutoff}")
        day = eligible["day"].max() if eligible.height else d["day"].min()
        d = d.filter(pl.col("day") == day).select(
            pl.col("gsis_id").alias("player_id"),
            pl.col("team").alias("depth_team"),
            pl.col("pos_rank").cast(pl.Int64).alias("depth"),
        )
    else:
        d = raw.filter(
            (pl.col("week") == raw.filter(pl.col("game_type") == "REG")["week"].min())
            & (pl.col("game_type") == "REG")
            & (pl.col("formation") == "Offense")
            & pl.col("depth_position").is_in(SKILL)
        ).select(
            pl.col("gsis_id").alias("player_id"),
            pl.col("club_code").alias("depth_team"),
            pl.col("depth_team").cast(pl.Int64, strict=False).alias("depth"),
        )
    return (
        d.drop_nulls(["player_id", "depth"])
        .with_columns(pl.col("depth_team").replace(TEAM_ALIASES))
        .group_by("player_id")
        .agg(pl.col("depth").min(), pl.col("depth_team").first())
    )


def role_features(
    projections: pl.DataFrame,
    season_summary: pl.DataFrame,
    season: int,
    player_teams: pl.DataFrame | None,
    depth_now: pl.DataFrame,
    depth_prev: pl.DataFrame,
) -> pl.DataFrame:
    """projections + role ('promoted'/'demoted'/'same'/None) and
    team_changed (bool or None)."""
    last_team = (
        season_summary.filter(pl.col("season") == season - 1)
        .select("player_id", pl.col("team").alias("_last_team"))
        .unique("player_id")
    )
    out = projections.join(last_team, on="player_id", how="left")
    if player_teams is not None:
        out = out.join(
            player_teams.select("player_id", pl.col("team").alias("_now_team")), on="player_id", how="left"
        )
    else:
        out = out.with_columns(pl.lit(None, dtype=pl.Utf8).alias("_now_team"))

    out = out.join(depth_now.select("player_id", pl.col("depth").alias("depth_now")), on="player_id", how="left")
    out = out.join(depth_prev.select("player_id", pl.col("depth").alias("depth_prev")), on="player_id", how="left")

    starter_now = pl.col("depth_now") == 1
    starter_prev = pl.col("depth_prev").fill_null(99) == 1
    return out.with_columns(
        pl.when(~pl.col("position").is_in(SKILL) | pl.col("depth_now").is_null())
        .then(pl.lit(None, dtype=pl.Utf8))
        .when(starter_now & ~starter_prev)
        .then(pl.lit("promoted"))
        .when(~starter_now & starter_prev)
        .then(pl.lit("demoted"))
        .otherwise(pl.lit("same"))
        .alias("role_change"),
        pl.when(pl.col("_last_team").is_null() | pl.col("_now_team").is_null())
        .then(pl.lit(None, dtype=pl.Boolean))
        .otherwise(pl.col("_last_team").replace(TEAM_ALIASES) != pl.col("_now_team").replace(TEAM_ALIASES))
        .alias("team_changed"),
    ).drop("_last_team", "_now_team")


def factor_key(position: str, role: str | None, team_changed: bool | None) -> str | None:
    if role is None:
        return None
    return f"{position}|{role}|{'moved' if team_changed else 'stayed'}"


def apply_role_factors(features: pl.DataFrame, factors: dict = ROLE_CHANGE_FACTORS) -> pl.DataFrame:
    keys = [
        factor_key(p, r, t)
        for p, r, t in zip(features["position"], features["role_change"], features["team_changed"])
    ]
    mult = [factors.get(k, 1.0) if k else 1.0 for k in keys]
    return features.with_columns(
        pl.Series("role_change_factor", mult, dtype=pl.Float64)
    ).with_columns(
        (pl.col("projected_fantasy_points") * pl.col("role_change_factor")).alias("projected_fantasy_points")
    )


def fit_role_factors(rows: pl.DataFrame, shrink_n: float) -> dict:
    """
    rows: position, role_change, team_changed, projected_fantasy_points
    (model, before this step), actual. For each (position, role, moved)
    cell, factor = (sum actual / sum projected in the cell) divided by
    the same ratio for that position's no-change cell (same, stayed), so
    the model's overall level isn't re-fit here. Shrunk toward 1.0:
    1 + (raw - 1) * n / (n + shrink_n).
    """
    r = rows.filter(pl.col("role_change").is_not_null() & (pl.col("projected_fantasy_points") > 0)).with_columns(
        pl.when(pl.col("team_changed").fill_null(False)).then(pl.lit("moved")).otherwise(pl.lit("stayed")).alias("moved")
    )
    cells = r.group_by("position", "role_change", "moved").agg(
        pl.len().alias("n"),
        (pl.col("actual").sum() / pl.col("projected_fantasy_points").sum()).alias("ratio"),
    )
    base = cells.filter((pl.col("role_change") == "same") & (pl.col("moved") == "stayed")).select(
        "position", pl.col("ratio").alias("base")
    )
    cells = cells.join(base, on="position").with_columns((pl.col("ratio") / pl.col("base")).alias("raw"))
    factors = {}
    for row in cells.iter_rows(named=True):
        if row["role_change"] == "same" and row["moved"] == "stayed":
            continue
        f = 1 + (row["raw"] - 1) * row["n"] / (row["n"] + shrink_n)
        factors[f"{row['position']}|{row['role_change']}|{row['moved']}"] = round(float(f), 3)
    return factors
