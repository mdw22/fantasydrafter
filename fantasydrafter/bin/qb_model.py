"""
qb_model.py

QB projection as expected starts x points per start.

Why: the general model averages a QB's points per GAME PLAYED, so a
backup's relief appearances and a starter's injury-shortened outing drag
his rate down, and his projected games come from his own history rather
than whether he's actually the starter this year. In 2026 the board's
QB rank correlation with actual results was about -0.09; most of the
non-injury misses were starters ranked QB23-QB34 off partial or backup
seasons (Cousins, Cam Ward, Shough, Geno Smith, Brissett).

  points per start = recency-weighted average of his fantasy points in
                     games he STARTED (schedules' home_qb_id/away_qb_id),
                     over the last LOOKBACK_SEASONS seasons, with its own
                     decay (QB_START_DECAY) since QB rates are steadier
                     year to year than other positions.
  expected starts  = QB_EXPECTED_STARTS[preseason depth chart slot]
                     (1 = starter), the average starts QBs in that slot
                     actually made in past seasons (injuries included).

For QBs with at least one start in the lookback window and a preseason
depth chart slot, projected_fantasy_points_raw becomes a QB_MODEL_MIX
blend of this and the general model (bin/qb_backtest.py: the 50/50 mix
beat either alone). Everyone else (rookies, QBs off the depth chart)
keeps the general model's number.
"""

from __future__ import annotations

import polars as pl

from lib.config import LOOKBACK_SEASONS, QB_EXPECTED_STARTS, QB_MODEL_MIX, QB_START_DECAY


def load_qb_start_points(seasons: list[int]) -> pl.DataFrame:
    """player_id, season, fantasy_points for every regular-season game a
    QB started."""
    import nflreadpy as nfl
    import bin.compute_fantasy_points as cfp

    sched = nfl.load_schedules(seasons).filter(pl.col("game_type") == "REG")
    starts = pl.concat(
        [
            sched.select("game_id", pl.col("home_qb_id").alias("player_id")),
            sched.select("game_id", pl.col("away_qb_id").alias("player_id")),
        ]
    ).drop_nulls()

    weekly = nfl.load_player_stats(seasons=seasons, summary_level="week").filter(
        (pl.col("season_type") == "REG") & (pl.col("position") == "QB")
    )
    weekly = cfp.compute_fantasy_points(weekly).select("player_id", "season", "game_id", "fantasy_points")
    return starts.join(weekly, on=["game_id", "player_id"], how="inner").select("player_id", "season", "fantasy_points")


def qb_projection(
    start_points: pl.DataFrame,
    depth_now: pl.DataFrame,
    season: int,
    decay: float = QB_START_DECAY,
    expected_starts: dict = QB_EXPECTED_STARTS,
    lookback: int = LOOKBACK_SEASONS,
) -> pl.DataFrame:
    """player_id, qb_points_per_start, qb_expected_starts, qb_starts_in_lookback."""
    hist = start_points.filter((pl.col("season") < season) & (pl.col("season") >= season - lookback)).with_columns(
        (pl.lit(decay) ** (pl.lit(season) - 1 - pl.col("season"))).alias("w")
    )
    per_start = hist.group_by("player_id").agg(
        ((pl.col("fantasy_points") * pl.col("w")).sum() / pl.col("w").sum()).alias("qb_points_per_start"),
        pl.len().alias("qb_starts_in_lookback"),
    )
    slots = depth_now.select("player_id", pl.col("depth").clip(upper_bound=3).alias("_slot"))
    exp = pl.DataFrame(
        {"_slot": list(expected_starts.keys()), "qb_expected_starts": list(expected_starts.values())},
        schema={"_slot": pl.Int64, "qb_expected_starts": pl.Float64},
    )
    return per_start.join(slots, on="player_id", how="inner").join(exp, on="_slot", how="left").drop("_slot")


def apply_qb_model(projections: pl.DataFrame, qb: pl.DataFrame, mix: float = QB_MODEL_MIX) -> pl.DataFrame:
    """raw = mix * (points per start x expected starts) + (1 - mix) * the
    general model's raw, for QBs the starts model covers."""
    if qb.height == 0 or mix <= 0:
        return projections
    out = projections.join(qb, on="player_id", how="left")
    use = (pl.col("position") == "QB") & pl.col("qb_points_per_start").is_not_null() & pl.col("qb_expected_starts").is_not_null()
    return out.with_columns(
        pl.when(use)
        .then(
            mix * pl.col("qb_points_per_start") * pl.col("qb_expected_starts")
            + (1 - mix) * pl.col("projected_fantasy_points_raw")
        )
        .otherwise(pl.col("projected_fantasy_points_raw"))
        .alias("projected_fantasy_points_raw"),
    )


def fit_expected_starts(start_points: pl.DataFrame, depth_by_season: dict[int, pl.DataFrame]) -> pl.DataFrame:
    """Average starts actually made, by preseason depth slot (1, 2, 3+),
    for the given seasons. Used by bin/qb_backtest.py to set
    QB_EXPECTED_STARTS."""
    rows = []
    for season, depth in depth_by_season.items():
        made = start_points.filter(pl.col("season") == season).group_by("player_id").agg(pl.len().alias("starts"))
        rows.append(
            depth.join(made, on="player_id", how="left")
            .with_columns(pl.col("starts").fill_null(0), pl.col("depth").clip(upper_bound=3).alias("slot"), pl.lit(season).alias("season"))
            .select("season", "player_id", "slot", "starts")
        )
    return pl.concat(rows).group_by("slot").agg(pl.col("starts").mean().alias("mean_starts"), pl.len().alias("n")).sort("slot")
