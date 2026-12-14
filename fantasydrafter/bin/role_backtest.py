"""
role_backtest.py

Learns ROLE_CHANGE_FACTORS (lib/config.py) for bin/role_change.py and
checks they help.

For each season, builds the model board WITHOUT role adjustments, tags
each player promoted / demoted / same and moved / stayed, and records
projection vs. actual. Then, leave-one-season-out: factors fit on the
other fit seasons are applied to the held-out season and scored
(Spearman vs. actual, same draftable pool as bin/consensus_backtest.py),
against no adjustment. Repeated for each shrink strength (how many
players a cell needs before its factor is trusted halfway).

Prints the final factors (fit on all fit seasons, chosen shrink) ready
to paste into config.

Usage (from fantasydrafter/):
    python -m bin.role_backtest --holdout-years 2026 --holdout-max-week 15
"""

from __future__ import annotations

import argparse

import polars as pl

from bin.backtest import load_year_context, build_backtest_projection
from bin.projection_model import load_season_summary
from bin.consensus import load_ecr_archive, load_ff_player_ids, preseason_ecr
from bin.consensus_backtest import POOL_SIZE, load_partial_season_actuals
from bin.role_change import apply_role_factors, fit_role_factors

SHRINK_GRID = [5, 10, 20, 40, 80]
POSITIONS = ["QB", "RB", "WR", "TE"]


def spearman_by_pos(model: pl.DataFrame, pool: pl.DataFrame) -> pl.DataFrame:
    df = pool.join(model.select("player_id", "position", "projected_fantasy_points", "actual"), on=["player_id", "position"], how="left").with_columns(
        pl.col("projected_fantasy_points").fill_null(0.0), pl.col("actual").fill_null(0.0)
    )
    return df.group_by("position").agg(pl.corr("projected_fantasy_points", "actual", method="spearman").alias("spearman"))


def main(fit_years, holdout_years, holdout_max_week):
    ss = load_season_summary()
    have = set(ss["season"].unique().to_list())
    archive, ids = load_ecr_archive(), load_ff_player_ids()

    data = {}
    for y in fit_years + holdout_years:
        print(f"== {y} ==")
        actual = (
            ss.filter(pl.col("season") == y)
            if (y in have and y not in holdout_years)
            else load_partial_season_actuals(y, holdout_max_week)
        ).select("player_id", "position", pl.col("fantasy_points_total").alias("actual"))
        ctx = load_year_context(ss, y)
        m = build_backtest_projection(ss, y, ctx, verbose=False, role_factors={})
        m = m.filter(pl.col("position").is_in(POSITIONS)).join(actual, on=["player_id", "position"], how="left").with_columns(
            pl.col("actual").fill_null(0.0)
        )
        ecr = preseason_ecr(archive, ids, y)
        parts = []
        for pos in POSITIONS:
            n = POOL_SIZE[pos]
            parts.append(ecr.filter(pl.col("position") == pos).sort("ecr_position_rank").head(n).select("player_id", "position"))
            parts.append(m.filter(pl.col("position") == pos).sort("projected_fantasy_points", descending=True).head(n).select("player_id", "position"))
        data[y] = (m, pl.concat(parts).unique())
        tagged = m.filter(pl.col("role_change").is_not_null())
        print(
            "  tagged:",
            tagged.group_by("role_change", "team_changed").len().sort("role_change", "team_changed").to_dicts(),
        )

    rows = []
    for y, (m, pool) in data.items():
        train = [t for t in fit_years if t != y]
        train_rows = pl.concat([data[t][0] for t in train])
        rows.append(spearman_by_pos(m, pool).with_columns(pl.lit(y).alias("year"), pl.lit("none").alias("variant")))
        for k in SHRINK_GRID:
            f = fit_role_factors(train_rows, k)
            adj = apply_role_factors(m.drop("role_change_factor", strict=False), f)
            rows.append(spearman_by_pos(adj, pool).with_columns(pl.lit(y).alias("year"), pl.lit(f"shrink{k}").alias("variant")))
    res = pl.concat(rows)

    with pl.Config(tbl_rows=60, tbl_width_chars=200):
        fit = (
            res.filter(pl.col("year").is_in(fit_years))
            .group_by("variant", "position")
            .agg(pl.col("spearman").mean().round(3))
            .pivot(on="position", index="variant", values="spearman")
            .sort("variant")
        )
        print("\nModel-only Spearman, leave-one-season-out over fit seasons:")
        print(fit.with_columns(pl.mean_horizontal(POSITIONS).round(3).alias("mean")))
        if holdout_years:
            print("\nHoldout:")
            print(
                res.filter(pl.col("year").is_in(holdout_years))
                .with_columns(pl.col("spearman").round(3))
                .pivot(on="position", index=["year", "variant"], values="spearman")
                .sort("variant")
                .with_columns(pl.mean_horizontal(POSITIONS).round(3).alias("mean"))
            )

    all_rows = pl.concat([data[t][0] for t in fit_years])
    for k in SHRINK_GRID:
        print(f"\nFactors fit on all fit seasons, shrink {k}:")
        print(dict(sorted(fit_role_factors(all_rows, k).items())))
    print("\nCell sizes:")
    print(
        all_rows.filter(pl.col("role_change").is_not_null())
        .group_by("position", "role_change", "team_changed")
        .len()
        .sort("position", "role_change", "team_changed")
        .to_pandas()
        .to_string()
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit-years", default="2021,2022,2023,2024,2025")
    ap.add_argument("--holdout-years", default="")
    ap.add_argument("--holdout-max-week", type=int, default=18)
    a = ap.parse_args()
    parse = lambda s: [int(x) for x in s.split(",") if x.strip()]
    main(parse(a.fit_years), parse(a.holdout_years), a.holdout_max_week)
