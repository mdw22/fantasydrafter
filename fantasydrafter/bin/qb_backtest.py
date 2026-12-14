"""
qb_backtest.py

Checks bin/qb_model.py (QB = expected starts x points per start) against
the general model, and picks QB_START_DECAY and QB_EXPECTED_STARTS.

Expected starts per depth slot are fit leave-one-season-out (from the
other fit seasons) so a season never grades its own numbers.

Two scores per season, QBs only:
  - season: Spearman of projected season points vs. actual, over the
    QB scoring pool (consensus, actual and every variant's top-28;
    missed season = 0). This is what the draft board cares about.
  - per game: Spearman of projected points per start vs. actual points
    per start, QBs with 6+ starts that season. Takes injuries out, so it
    shows whether the RATE is right.

Variants: the general model (role factors on), and the QB model at each
decay (QB role factors off, since depth chart slot is already in it).

Usage (from fantasydrafter/):
    python -m bin.qb_backtest --holdout-years 2026 --holdout-max-week 15
"""

from __future__ import annotations

import argparse

import polars as pl

from bin.backtest import load_year_context, build_backtest_projection
from bin.projection_model import load_season_summary
from bin.consensus import load_ecr_archive, load_ff_player_ids, preseason_ecr
from bin.consensus_backtest import load_partial_season_actuals
from bin.qb_model import fit_expected_starts, load_qb_start_points
from lib.config import ROLE_CHANGE_FACTORS

DECAY_GRID = [0.2, 0.4, 0.6, 0.8, 1.0]
POOL = 28


def main(fit_years, holdout_years, holdout_max_week):
    ss = load_season_summary()
    have = set(ss["season"].unique().to_list())
    archive, ids = load_ecr_archive(), load_ff_player_ids()
    years = fit_years + holdout_years

    all_starts = load_qb_start_points(list(range(min(years) - 5, max(years) + 1)))
    if holdout_years:
        # Holdout season: only starts through the cutoff week count as "actual".
        pass

    ctxs = {y: load_year_context(ss, y) for y in years}
    depth = {y: ctxs[y]["depth_now"] for y in years}
    no_qb_roles = {k: v for k, v in ROLE_CHANGE_FACTORS.items() if not k.startswith("QB|")}

    rows, exp_report = [], []
    for y in years:
        actual = (
            ss.filter(pl.col("season") == y)
            if (y in have and y not in holdout_years)
            else load_partial_season_actuals(y, holdout_max_week)
        ).filter(pl.col("position") == "QB").select("player_id", pl.col("fantasy_points_total").alias("actual"))
        made = all_starts.filter(pl.col("season") == y).group_by("player_id").agg(
            pl.len().alias("starts"), pl.col("fantasy_points").mean().alias("actual_pps")
        )
        ecr = preseason_ecr(archive, ids, y).filter(pl.col("position") == "QB").sort("ecr_position_rank").head(POOL)

        train = [t for t in fit_years if t != y]
        es = fit_expected_starts(all_starts, {t: depth[t].filter(pl.col("player_id").is_in(all_starts["player_id"].unique().to_list()) | True) for t in train})
        # Only QB rows: depth tables hold all skill positions.
        qb_ids = set(ss.filter(pl.col("position") == "QB")["player_id"].unique().to_list()) | set(ecr["player_id"].to_list())
        es = fit_expected_starts(all_starts, {t: depth[t].filter(pl.col("player_id").is_in(list(qb_ids))) for t in train})
        exp = dict(zip(es["slot"].to_list(), es["mean_starts"].to_list()))
        exp_report.append({"year": y, **{f"slot{k}": round(v, 2) for k, v in exp.items()}})

        variants = {"general model": build_backtest_projection(ss, y, ctxs[y], verbose=False, qb_model=False)}
        for d in DECAY_GRID:
            variants[f"qb decay {d}"] = build_backtest_projection(
                ss, y, ctxs[y], verbose=False, qb_model=True, qb_decay=d, qb_expected_starts=exp, role_factors=no_qb_roles, qb_mix=1.0
            )
        # Exactly what the pipeline runs with the current config.
        variants["current config"] = build_backtest_projection(ss, y, ctxs[y], verbose=False, qb_expected_starts=exp)
        g = variants["general model"].select("player_id", "position", pl.col("projected_fantasy_points").alias("_g"))
        for d in (0.6, 0.8):
            m = variants[f"qb decay {d}"].join(g, on=["player_id", "position"], how="left")
            variants[f"avg general+qb {d}"] = m.with_columns(
                ((pl.col("projected_fantasy_points") + pl.col("_g").fill_null(pl.col("projected_fantasy_points"))) / 2).alias("projected_fantasy_points")
            )
        # Same pool for every variant: consensus, actual and every
        # variant's own top-N (see consensus_backtest.scoring_pool).
        pool = pl.concat(
            [ecr.select("player_id"), actual.sort("actual", descending=True).head(POOL).select("player_id")]
            + [m.filter(pl.col("position") == "QB").sort("projected_fantasy_points", descending=True).head(POOL).select("player_id") for m in variants.values()]
        ).unique()

        for name, m in variants.items():
            q = m.filter(pl.col("position") == "QB").select(
                "player_id",
                "projected_fantasy_points",
                pl.when(pl.col("qb_points_per_start").is_not_null() if "qb_points_per_start" in m.columns else pl.lit(False))
                .then(pl.col("qb_points_per_start") if "qb_points_per_start" in m.columns else pl.lit(None))
                .otherwise(pl.col("projected_ppg"))
                .alias("rate"),
            )
            season_df = pool.join(q, on="player_id", how="left").join(actual, on="player_id", how="left").fill_null(0.0)
            rate_df = q.join(made.filter(pl.col("starts") >= 6), on="player_id", how="inner").drop_nulls("rate")
            rows.append(
                {
                    "year": y,
                    "variant": name,
                    "season": season_df.select(pl.corr("projected_fantasy_points", "actual", method="spearman")).item(),
                    "per_game": rate_df.select(pl.corr("rate", "actual_pps", method="spearman")).item(),
                    "n_rate": rate_df.height,
                }
            )

    res = pl.DataFrame(rows)
    with pl.Config(tbl_rows=60, tbl_width_chars=200):
        print("\nExpected starts by depth slot (fit on the other seasons):")
        print(pl.DataFrame(exp_report))
        print("\nQB Spearman, mean over fit seasons:")
        print(
            res.filter(pl.col("year").is_in(fit_years))
            .group_by("variant")
            .agg(pl.col("season").mean().round(3), pl.col("season").min().round(3).alias("season_worst"), pl.col("per_game").mean().round(3))
            .sort("variant")
        )
        if holdout_years:
            print("\nHoldout:")
            print(res.filter(pl.col("year").is_in(holdout_years)).with_columns(pl.col("season", "per_game").round(3)).sort("variant"))
    final = fit_expected_starts(all_starts, {t: depth[t].filter(pl.col("player_id").is_in(list(set(ss.filter(pl.col("position") == "QB")["player_id"].to_list())))) for t in fit_years})
    print("\nExpected starts fit on all fit seasons:")
    print(final)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--fit-years", default="2021,2022,2023,2024,2025")
    ap.add_argument("--holdout-years", default="")
    ap.add_argument("--holdout-max-week", type=int, default=18)
    a = ap.parse_args()
    parse = lambda s: [int(x) for x in s.split(",") if x.strip()]
    main(parse(a.fit_years), parse(a.holdout_years), a.holdout_max_week)
