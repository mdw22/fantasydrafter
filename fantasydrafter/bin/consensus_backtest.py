"""
consensus_backtest.py

Sets CONSENSUS_MODEL_WEIGHTS (lib/config.py) from evidence: for each past
season, rebuilds what the model would have projected (same functions as
bin/backtest.py), pulls that season's real preseason FantasyPros
consensus, and scores every model/consensus blend weight against what
actually happened.

Evaluation pool per position: anyone in either the model's or
consensus's top-N (roughly the players a 14-team draft actually takes).
A pooled player with no stats that season scored 0 — a missed season is
real draft-day cost. Metric: Spearman rank correlation between the
blended projection and actual points, within position. Also reported:
top-12 hit rate.

The consensus points curve for each test season is calibrated on the
OTHER seasons only (leave-one-season-out), so a season never grades its
own curve.

Weights are chosen on the full completed seasons (--fit-years); any
--holdout-years (e.g. the season in progress, scored through
--holdout-max-week) are reported but never used to choose.

Usage (from fantasydrafter/):
    python -m bin.consensus_backtest
    python -m bin.consensus_backtest --fit-years 2021,2022,2023,2024,2025 --holdout-years 2026 --holdout-max-week 15
"""

from __future__ import annotations

import argparse
from pathlib import Path

import polars as pl

from bin.backtest import load_year_context, build_backtest_projection
from bin.projection_model import load_season_summary
from bin.consensus import (
    load_ecr_archive,
    load_ff_player_ids,
    preseason_ecr,
    build_points_curve,
    attach_consensus,
    blend_projections,
)

POSITIONS = ["QB", "RB", "WR", "TE", "K", "DEF"]

# Roughly how many of each position a 14-team, 16-round draft takes.
POOL_SIZE = {"QB": 28, "RB": 70, "WR": 85, "TE": 28, "K": 14, "DEF": 14}

NOISE_BAND = 0.005

WEIGHT_GRID = [round(x * 0.1, 1) for x in range(11)]


def load_partial_season_actuals(season: int, max_week: int) -> pl.DataFrame:
    """Season totals for a season in progress (or one not yet in
    lib/fantasy_points_by_season.csv), through max_week, using the same
    scoring functions as compute_fantasy_points.py."""
    import nflreadpy as nfl
    import bin.compute_fantasy_points as cfp

    weekly = nfl.load_player_stats(seasons=[season], summary_level="week").filter(
        (pl.col("season_type") == "REG") & (pl.col("week") <= max_week)
    )
    skill = cfp.build_season_summary(cfp.compute_fantasy_points(weekly))
    kick = cfp.build_kicker_season_summary(cfp.compute_kicker_points(weekly))
    parts = [skill, kick]
    try:
        d = cfp.load_defense_weekly_stats([season]).filter(pl.col("week") <= max_week)
        names = nfl.load_teams().select(["team_abbr", "team_nick"])
        parts.append(cfp.build_defense_season_summary(cfp.compute_defense_points(d), names))
    except Exception as exc:  # noqa: BLE001
        print(f"  (no DEF actuals for {season}: {exc})")
    return pl.concat(parts, how="diagonal_relaxed").select(
        "player_id", "position", "season", "fantasy_points_total"
    )


def evaluate(blended: pl.DataFrame, pool_ids: pl.DataFrame, actuals: pl.DataFrame) -> pl.DataFrame:
    df = (
        blended.join(pool_ids, on=["player_id", "position"], how="inner")
        .join(actuals.select("player_id", "position", "fantasy_points_total"), on=["player_id", "position"], how="left")
        .with_columns(pl.col("fantasy_points_total").fill_null(0.0).alias("actual"))
        .with_columns(
            pl.col("projected_fantasy_points").rank(method="ordinal", descending=True).over("position").alias("p_rank"),
            pl.col("actual").rank(method="ordinal", descending=True).over("position").alias("a_rank"),
        )
    )
    return df.group_by("position").agg(
        pl.len().alias("n"),
        pl.corr("projected_fantasy_points", "actual", method="spearman").alias("spearman"),
        ((pl.col("p_rank") <= 12) & (pl.col("a_rank") <= 12)).sum().alias("top12_hits"),
    )


def pool_for(model: pl.DataFrame, ecr: pl.DataFrame) -> pl.DataFrame:
    parts = []
    for pos, n in POOL_SIZE.items():
        m = model.filter(pl.col("position") == pos).sort("projected_fantasy_points", descending=True).head(n)
        e = ecr.filter(pl.col("position") == pos).sort("ecr_position_rank").head(n)
        parts += [m.select("player_id", "position"), e.select("player_id", "position")]
    return pl.concat(parts).unique()


def main(fit_years: list[int], holdout_years: list[int], holdout_max_week: int):
    season_summary = load_season_summary()
    have = set(season_summary["season"].unique().to_list())

    print("Loading consensus archive + id map...")
    archive = load_ecr_archive()
    ids = load_ff_player_ids()

    all_years = fit_years + holdout_years
    ecr_by_year = {y: preseason_ecr(archive, ids, y) for y in all_years}
    for y, e in ecr_by_year.items():
        print(f"  {y}: {e.height} ranked players, snapshot {e['ecr_scrape_date'][0] if e.height else '-'}")

    actuals = {}
    for y in all_years:
        if y in have and y not in holdout_years:
            actuals[y] = season_summary.filter(pl.col("season") == y)
        else:
            print(f"Loading {y} actuals through week {holdout_max_week}...")
            actuals[y] = load_partial_season_actuals(y, holdout_max_week)

    calib_actuals = pl.concat(
        [actuals[y].select("player_id", "position", "season", "fantasy_points_total") for y in fit_years]
    )

    results = []
    for y in all_years:
        print(f"\n== {y} ==")
        ctx = load_year_context(season_summary, y)
        # bin/backtest.py's rostered filter drops DEF (team ids never
        # match a player roster); the live pipeline exempts DEF, so do
        # the same here or DEF could never be scored.
        if ctx["rostered_ids"] is not None:
            def_ids = season_summary.filter(pl.col("position") == "DEF")["player_id"].unique().to_list()
            ctx = {**ctx, "rostered_ids": ctx["rostered_ids"] | set(def_ids)}
        model = build_backtest_projection(season_summary, y, ctx, verbose=False)
        calib_years = [s for s in fit_years if s != y]
        curve = build_points_curve({s: ecr_by_year[s] for s in calib_years}, calib_actuals)
        cons = attach_consensus(ecr_by_year[y], curve)
        pool = pool_for(model, cons)

        for w in WEIGHT_GRID:
            weights = {p: w for p in POSITIONS}
            blended = blend_projections(model, cons, weights, add_missing=True)
            r = evaluate(blended, pool, actuals[y]).with_columns(
                pl.lit(y).alias("year"), pl.lit(w).alias("model_weight")
            )
            results.append(r)

    res = pl.concat(results)
    out = Path("lib/consensus_backtest_results.csv")
    res.write_csv(out)

    fit = res.filter(pl.col("year").is_in(fit_years))
    summary = (
        fit.group_by("position", "model_weight")
        .agg(
            pl.col("spearman").mean().alias("mean_spearman"),
            pl.col("spearman").min().alias("worst_year"),
            pl.col("top12_hits").mean().alias("mean_top12_hits"),
        )
        .sort("position", "model_weight")
    )
    with pl.Config(tbl_rows=100):
        print("\nFit seasons, by position and model weight (1.0 = model only, 0.0 = consensus only):")
        print(summary)

    # Differences under NOISE_BAND in mean Spearman are noise at 5
    # seasons. Among weights that close to the best, take the one whose
    # worst season was least bad (steadier beats luckier).
    top = summary.group_by("position").agg(pl.col("mean_spearman").max().alias("_best"))
    best = (
        summary.join(top, on="position")
        .filter(pl.col("mean_spearman") >= pl.col("_best") - NOISE_BAND)
        .sort("worst_year", descending=True)
        .group_by("position")
        .first()
        .drop("_best")
        .sort("position")
    )
    print(f"\nChosen model weight per position (fit seasons; best worst-season within {NOISE_BAND} of the best mean):")
    print(best)

    if holdout_years:
        hold = res.filter(pl.col("year").is_in(holdout_years))
        chosen = best.select("position", pl.col("model_weight").alias("chosen"))
        cmp = (
            hold.join(chosen, on="position")
            .filter(pl.col("model_weight").is_in([0.0, 1.0]) | (pl.col("model_weight") == pl.col("chosen")))
            .select("year", "position", "model_weight", "chosen", "spearman", "top12_hits")
            .sort("year", "position", "model_weight")
        )
        with pl.Config(tbl_rows=100):
            print("\nHoldout seasons (not used to choose): consensus only, model only, chosen blend")
            print(cmp)

    print(f"\nWrote {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit-years", default="2021,2022,2023,2024,2025")
    ap.add_argument("--holdout-years", default="")
    ap.add_argument("--holdout-max-week", type=int, default=18)
    a = ap.parse_args()
    parse = lambda s: [int(x) for x in s.split(",") if x.strip()]
    main(parse(a.fit_years), parse(a.holdout_years), a.holdout_max_week)
