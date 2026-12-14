"""
draft_capital.py

Projections for players with little or no NFL history, from where they
were drafted.

Why: the model is built entirely on a player's own past seasons, so a
rookie has no row at all (2026: Carnell Tate, Emmett Johnson, KC
Concepcion and Jonah Coleman all finished as startable fantasy players
and never appeared on the board), and a second-year player is projected
off one season of maybe-part-time snaps (Matthew Golden: board WR85,
finished WR7).

Two pieces, both driven by curves of "points scored in NFL season k by
the player taken at overall pick N", fit per position on past draft
classes (only classes whose season k finished before the season being
projected, so a backtest never sees its own answer):

  1. add_rookie_projections: rookies in this year's draft class get the
     season-1 curve value for their pick as projected_fantasy_points_raw.
     They then flow through the same team-offense / target-share / age
     steps as everyone else.
  2. shrink_second_year: players in last year's class get their one-
     season projection pulled toward the season-2 curve value for their
     pick, weighted by how many games they actually played:
         raw = (G * own + S * prior) / (G + S)
     with S = SECOND_YEAR_SHRINK_GAMES (backtested in
     bin/rookie_backtest.py). A 17-game rookie mostly keeps his own
     number; a 4-game one mostly gets his draft slot's.

Undrafted players get nothing here; consensus (bin/consensus.py) still
puts the notable ones on the board.
"""

from __future__ import annotations

import numpy as np
import polars as pl

from lib.config import DRAFT_CAPITAL_CLASSES, SECOND_YEAR_SHRINK_GAMES

SKILL_POSITIONS = ["QB", "RB", "WR", "TE"]


def load_draft_picks() -> pl.DataFrame:
    import nflreadpy as nfl

    return (
        nfl.load_draft_picks()
        .filter(pl.col("position").is_in(SKILL_POSITIONS) & pl.col("gsis_id").is_not_null())
        .select(
            pl.col("season").cast(pl.Int64).alias("draft_season"),
            pl.col("pick").cast(pl.Int64).alias("draft_pick"),
            pl.col("gsis_id").alias("player_id"),
            pl.col("pfr_player_name").alias("draft_name"),
            "position",
        )
        .unique(subset="player_id", keep="first")
    )


def _fit_log_linear(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    X = np.column_stack([np.ones_like(x), np.log(x), x])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    return coef


def draft_capital_curves(
    draft_picks: pl.DataFrame,
    season_summary: pl.DataFrame,
    before_season: int,
    classes: int = DRAFT_CAPITAL_CLASSES,
) -> dict[tuple[str, int], np.ndarray]:
    """
    {(position, nfl_season_k): coefficients} for k in (1, 2), where
    points = a + b*log(pick) + c*pick. Fit on the `classes` most recent
    draft classes whose season k is complete before `before_season`. A
    drafted player with no stats that season scored 0.
    """
    actual = season_summary.select("player_id", "season", "fantasy_points_total")
    curves = {}
    for k in (1, 2):
        last_class = before_season - k
        sample = draft_picks.filter(
            (pl.col("draft_season") <= last_class) & (pl.col("draft_season") > last_class - classes)
        ).with_columns((pl.col("draft_season") + k - 1).alias("season"))
        sample = sample.join(actual, on=["player_id", "season"], how="left").with_columns(
            pl.col("fantasy_points_total").fill_null(0.0)
        )
        for pos in SKILL_POSITIONS:
            s = sample.filter(pl.col("position") == pos)
            if s.height < 10:
                continue
            curves[(pos, k)] = _fit_log_linear(
                s["draft_pick"].to_numpy().astype(float), s["fantasy_points_total"].to_numpy()
            )
    return curves


def curve_points(curves: dict, position: str, k: int, pick: int) -> float | None:
    coef = curves.get((position, k))
    if coef is None or pick is None:
        return None
    # Points can't go negative, and the curve shouldn't rise past the
    # last pick in the sample (pick 262 is the latest possible).
    p = float(min(max(pick, 1), 262))
    return max(float(coef[0] + coef[1] * np.log(p) + coef[2] * p), 0.0)


def add_rookie_projections(
    projections: pl.DataFrame,
    draft_picks: pl.DataFrame,
    curves: dict,
    season: int,
) -> pl.DataFrame:
    """Rows for this season's drafted QB/RB/WR/TE rookies the model has no
    history for, with the season-1 draft-capital projection."""
    rookies = draft_picks.filter(pl.col("draft_season") == season).join(
        projections.select("player_id"), on="player_id", how="anti"
    )
    if rookies.height == 0:
        return projections
    pts = [
        curve_points(curves, pos, 1, pick)
        for pos, pick in zip(rookies["position"], rookies["draft_pick"])
    ]
    rows = rookies.with_columns(
        pl.Series("projected_fantasy_points_raw", pts, dtype=pl.Float64),
        pl.lit(MAX_GAMES_FOR_ROOKIES, dtype=pl.Float64).alias("projected_games"),
    ).select(
        "player_id",
        pl.col("draft_name").alias("player_display_name"),
        "position",
        "projected_games",
        "projected_fantasy_points_raw",
        "draft_pick",
        pl.lit(True).alias("is_rookie"),
    ).filter(pl.col("projected_fantasy_points_raw").is_not_null())
    return pl.concat([projections, rows], how="diagonal_relaxed")


# Rookie curves already bake in missed games (a pick who sat all year
# counts as 0), so projected_games is informational only. 17 = MAX_GAMES.
MAX_GAMES_FOR_ROOKIES = 17.0


def shrink_second_year(
    projections: pl.DataFrame,
    draft_picks: pl.DataFrame,
    curves: dict,
    season: int,
    shrink_games: float = SECOND_YEAR_SHRINK_GAMES,
) -> pl.DataFrame:
    """Pull last year's draft class toward their pick's season-2 curve,
    weighted by games actually played (see module docstring)."""
    if shrink_games <= 0:
        return projections
    sophs = draft_picks.filter(pl.col("draft_season") == season - 1).select(
        "player_id", "position", pl.col("draft_pick").alias("_soph_pick")
    )
    joined = projections.join(sophs, on=["player_id", "position"], how="left")
    priors = [
        curve_points(curves, pos, 2, pick) if pick is not None else None
        for pos, pick in zip(joined["position"], joined["_soph_pick"])
    ]
    joined = joined.with_columns(pl.Series("_prior", priors, dtype=pl.Float64))
    g = pl.col("avg_games_played").fill_null(0.0)
    shrunk = (g * pl.col("projected_fantasy_points_raw") + shrink_games * pl.col("_prior")) / (g + shrink_games)
    return joined.with_columns(
        pl.when(pl.col("_prior").is_not_null())
        .then(shrunk)
        .otherwise(pl.col("projected_fantasy_points_raw"))
        .alias("projected_fantasy_points_raw"),
        pl.coalesce("draft_pick", "_soph_pick").alias("draft_pick")
        if "draft_pick" in joined.columns
        else pl.col("_soph_pick").alias("draft_pick"),
    ).drop("_soph_pick", "_prior")


def apply_draft_capital(
    projections: pl.DataFrame,
    season_summary: pl.DataFrame,
    season: int,
    draft_picks: pl.DataFrame,
    shrink_games: float = SECOND_YEAR_SHRINK_GAMES,
    add_rookies: bool = True,
) -> pl.DataFrame:
    curves = draft_capital_curves(draft_picks, season_summary, season)
    out = shrink_second_year(projections, draft_picks, curves, season, shrink_games)
    if add_rookies:
        out = add_rookie_projections(out, draft_picks, curves, season)
    return out
