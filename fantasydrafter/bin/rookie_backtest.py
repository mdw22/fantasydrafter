"""
rookie_backtest.py

Checks bin/draft_capital.py against past seasons and picks
SECOND_YEAR_SHRINK_GAMES.

For each season it builds the MODEL-ONLY board (no consensus blend) three
ways and scores each against actual points, on the same draftable pool
bin/consensus_backtest.py uses (model top-N + consensus top-N, missed
season = 0):
  - before: no draft-capital step at all (rookies absent, as in 2026)
  - rookies only: rookies added, no second-year shrink
  - rookies + shrink S for each S in the grid

Also reports accuracy on just the first- and second-year players in the
pool, since that's where this step should show up.

Usage (from fantasydrafter/):
    python -m bin.rookie_backtest --holdout-years 2026 --holdout-max-week 15
"""

from __future__ import annotations

import argparse

import polars as pl

from bin.backtest import load_year_context, build_backtest_projection
from bin.projection_model import load_season_summary
from bin.consensus import load_ecr_archive, load_ff_player_ids, preseason_ecr
from bin.consensus_backtest import POOL_SIZE, load_partial_season_actuals

SHRINK_GRID = [0, 4, 8, 12, 17, 25, 40]
POSITIONS = ["QB", "RB", "WR", "TE"]


def score(model: pl.DataFrame, pool: pl.DataFrame, actual: pl.DataFrame, young_ids: set) -> pl.DataFrame:
    df = (
        pool.join(model.select("player_id", "position", "projected_fantasy_points"), on=["player_id", "position"], how="left")
        .join(actual.select("player_id", "position", "fantasy_points_total"), on=["player_id", "position"], how="left")
        .with_columns(
            # Not on the model's board at all = the model effectively
            # projected nothing for him.
            pl.col("projected_fantasy_points").fill_null(0.0),
            pl.col("fantasy_points_total").fill_null(0.0).alias("actual"),
        )
        .filter(pl.col("position").is_in(POSITIONS))
    )
    all_ = df.group_by("position").agg(
        pl.corr("projected_fantasy_points", "actual", method="spearman").alias("spearman")
    )
    young = df.filter(pl.col("player_id").is_in(list(young_ids)))
    yg = young.select(
        pl.lit("YOUNG").alias("position"),
        pl.corr("projected_fantasy_points", "actual", method="spearman").alias("spearman"),
    )
    return pl.concat([all_, yg])


def main(fit_years, holdout_years, holdout_max_week):
    ss = load_season_summary()
    have = set(ss["season"].unique().to_list())
    archive, ids = load_ecr_archive(), load_ff_player_ids()

    rows = []
    for y in fit_years + holdout_years:
        print(f"== {y} ==")
        actual = (
            ss.filter(pl.col("season") == y)
            if (y in have and y not in holdout_years)
            else load_partial_season_actuals(y, holdout_max_week)
        )
        ctx = load_year_context(ss, y)
        dp = ctx["draft_picks"]
        young_ids = set(dp.filter(pl.col("draft_season").is_in([y, y - 1]))["player_id"].to_list())
        ecr = preseason_ecr(archive, ids, y)

        variants = {"before": dict(add_rookies=False, second_year_shrink_games=0)}
        for s in SHRINK_GRID:
            variants[f"rookies+shrink{s}"] = dict(add_rookies=True, second_year_shrink_games=s)
        models = {k: build_backtest_projection(ss, y, ctx, verbose=False, **v) for k, v in variants.items()}

        # One fixed pool per season so every variant is graded on the same
        # players: consensus top-N plus the top-N of ANY variant.
        parts = []
        for pos, n in POOL_SIZE.items():
            if pos not in POSITIONS:
                continue
            parts.append(ecr.filter(pl.col("position") == pos).sort("ecr_position_rank").head(n).select("player_id", "position"))
            for m in models.values():
                parts.append(
                    m.filter(pl.col("position") == pos).sort("projected_fantasy_points", descending=True).head(n).select("player_id", "position")
                )
        pool = pl.concat(parts).unique()

        for name, m in models.items():
            rows.append(score(m, pool, actual, young_ids).with_columns(pl.lit(y).alias("year"), pl.lit(name).alias("variant")))

    res = pl.concat(rows)
    order = ["before"] + [f"rookies+shrink{s}" for s in SHRINK_GRID]
    fit = (
        res.filter(pl.col("year").is_in(fit_years))
        .group_by("variant", "position")
        .agg(pl.col("spearman").mean().round(3))
        .pivot(on="position", index="variant", values="spearman")
        .with_columns(pl.col("variant").replace_strict({v: i for i, v in enumerate(order)}).alias("_o"))
        .sort("_o")
        .drop("_o")
    )
    with pl.Config(tbl_rows=50, tbl_width_chars=200):
        print("\nModel-only Spearman, mean over fit seasons (YOUNG = first/second-year players only):")
        print(fit)
        if holdout_years:
            hold = (
                res.filter(pl.col("year").is_in(holdout_years))
                .with_columns(pl.col("spearman").round(3))
                .pivot(on="position", index=["year", "variant"], values="spearman")
            )
            print("\nHoldout:")
            print(hold)
    res.write_csv("lib/rookie_backtest_results.csv")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit-years", default="2021,2022,2023,2024,2025")
    ap.add_argument("--holdout-years", default="")
    ap.add_argument("--holdout-max-week", type=int, default=18)
    a = ap.parse_args()
    parse = lambda s: [int(x) for x in s.split(",") if x.strip()]
    main(parse(a.fit_years), parse(a.holdout_years), a.holdout_max_week)
