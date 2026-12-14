"""
backtest.py

Validates the projection model's actual predictive accuracy. For each
past season Y, builds projections using ONLY data available before Y —
by calling the exact same functions projection_model.py's real pipeline
uses (recency-weighted average, age adjustment, currently-rostered
filter, roster-status exclusion), just parameterized by a historical
year instead of CURRENT_SEASON_OVERRIDE — then compares those
projections against what players actually scored in season Y.

Reuses projection_model.py's functions rather than reimplementing the
model, so backtest results always reflect whatever the real pipeline
currently does, not a separate copy that can drift out of sync.

Does NOT run VBD/tiers (bin/vbd_and_tiers.py) — those are draft-strategy
overlays with no ground truth to check against; this only validates the
underlying point/rank predictions.

Network-dependent per-year data (ages, rostered ids, roster status) is
split out into load_year_context() separately from the config-dependent
scoring step, so bin/grid_search.py can fetch each year's context ONCE
and reuse it across many config variations instead of re-hitting
nflreadpy for every grid point.

Usage:
    python -m bin.backtest                        # last 5 completed seasons
    python -m bin.backtest --years 2021,2022,2023,2024,2025
"""

import argparse
from pathlib import Path

import polars as pl

from bin.projection_model import (
    load_season_summary,
    load_player_ages,
    recency_weighted_projection,
    apply_age_adjustment,
    load_player_teams,
    load_current_roster_status,
    filter_excluded_roster_status,
    load_team_offense_strength,
    apply_team_offense_adjustment,
    load_qb_rushing_emphasis,
    apply_qb_rushing_emphasis,
    load_target_share,
    apply_target_share_adjustment,
    add_position_rank,
)
from lib.config import (
    CURRENT_SEASON_OVERRIDE,
    LOOKBACK_SEASONS,
    DECAY,
    AGE_CURVES,
    AGE_TREND_DAMPENING,
    TEAM_OFFENSE_ADJUSTMENT_STRENGTH,
    QB_RUSHING_EMPHASIS_STRENGTH,
    TARGET_SHARE_ADJUSTMENT_STRENGTH,
    SECOND_YEAR_SHRINK_GAMES,
)
from bin.draft_capital import apply_draft_capital
from bin.role_change import role_features, apply_role_factors
from lib.config import ROLE_CHANGE_FACTORS, QB_START_DECAY, QB_EXPECTED_STARTS, QB_MODEL_MIX
from bin.qb_model import qb_projection, apply_qb_model

POSITIONS = ["QB", "RB", "WR", "TE"]


def load_year_context(season_summary: pl.DataFrame, year: int) -> dict:
    """
    Network-dependent data for a backtest year that does NOT change
    across config variations (ages, rostered ids/teams, roster status,
    team offense strength, target share) — fetch once per year and
    reuse across as many scoring calls as needed.

    load_player_teams() is fetched once and used to derive rostered_ids
    directly (rather than also calling load_currently_rostered_ids(),
    which would repeat the same load_rosters() network call).

    team_offense and target_share use their own default LOOKBACK_SEASONS/
    DECAY regardless of any lookback_seasons/decay override passed to
    score_year — kept independent of the player-level search so
    grid_search.py's LOOKBACK_SEASONS/DECAY stage doesn't inadvertently
    also move these team/usage-level signals; only their own *_STRENGTH
    knobs are meant to be tuned per-call. QB rushing emphasis is cheap
    enough (load_qb_rushing_emphasis has no network call — reads
    directly from season_summary, already loaded) that it's just
    recomputed fresh in build_backtest_projection instead of being
    cached here.
    """
    from bin.draft_capital import load_draft_picks
    from bin.role_change import load_preseason_depth
    from bin.qb_model import load_qb_start_points

    player_teams = load_player_teams(year)
    return {
        "draft_picks": load_draft_picks(),
        "depth_now": load_preseason_depth(year),
        "depth_prev": load_preseason_depth(year - 1),
        "qb_start_points": load_qb_start_points(list(range(year - LOOKBACK_SEASONS, year))),
        "ages": load_player_ages(year),
        "player_teams": player_teams,
        "rostered_ids": None if player_teams is None else set(player_teams["player_id"].to_list()),
        "roster_status": load_current_roster_status(year),
        "team_offense": load_team_offense_strength(year),
        "target_share": load_target_share(season_summary, year),
    }


def build_backtest_projection(
    season_summary: pl.DataFrame,
    year: int,
    year_context: dict,
    *,
    lookback_seasons: int = LOOKBACK_SEASONS,
    decay: float = DECAY,
    age_curves: dict = AGE_CURVES,
    age_trend_dampening: float = AGE_TREND_DAMPENING,
    team_offense_adjustment_strength: float = TEAM_OFFENSE_ADJUSTMENT_STRENGTH,
    qb_rushing_emphasis_strength: float = QB_RUSHING_EMPHASIS_STRENGTH,
    target_share_adjustment_strength: float = TARGET_SHARE_ADJUSTMENT_STRENGTH,
    second_year_shrink_games: float = SECOND_YEAR_SHRINK_GAMES,
    add_rookies: bool = True,
    role_factors: dict | None = None,
    qb_model: bool = True,
    qb_decay: float = QB_START_DECAY,
    qb_expected_starts: dict | None = None,
    qb_mix: float | None = None,
    verbose: bool = True,
) -> pl.DataFrame:
    """
    Rebuilds what projection_model.py would have projected for `year`,
    using only data from before it. Mirrors projection_model.main()'s
    steps (minus ADP proxy, which needs no validation here).

    lookback_seasons/decay/age_curves/age_trend_dampening/
    team_offense_adjustment_strength/qb_rushing_emphasis_strength/
    target_share_adjustment_strength default to module-level config but
    can be overridden — used by bin/grid_search.py to test alternate
    values. verbose=False silences the per-call roster-status drop
    count, which would otherwise print once per grid point across a
    search.

    qb_rushing_emphasis is recomputed here (not cached in year_context)
    since it has no network call — cheap enough to just rebuild fresh
    each call.
    """
    projections = recency_weighted_projection(season_summary, year, lookback_seasons, decay)
    projections = apply_draft_capital(
        projections,
        season_summary,
        year,
        year_context["draft_picks"],
        shrink_games=second_year_shrink_games,
        add_rookies=add_rookies,
    )
    if qb_model:
        qb = qb_projection(
            year_context["qb_start_points"],
            year_context["depth_now"],
            year,
            decay=qb_decay,
            expected_starts=QB_EXPECTED_STARTS if qb_expected_starts is None else qb_expected_starts,
        )
        projections = apply_qb_model(projections, qb, QB_MODEL_MIX if qb_mix is None else qb_mix)
    projections = apply_age_adjustment(projections, year_context["ages"], age_curves, age_trend_dampening)

    rostered_ids = year_context["rostered_ids"]
    if rostered_ids is not None:
        projections = projections.filter(pl.col("player_id").is_in(list(rostered_ids)))

    projections = apply_team_offense_adjustment(
        projections,
        year_context["player_teams"],
        year_context["team_offense"],
        team_offense_adjustment_strength,
    )

    qb_yards = load_qb_rushing_emphasis(season_summary, year, lookback_seasons, decay)
    projections = apply_qb_rushing_emphasis(projections, qb_yards, qb_rushing_emphasis_strength)

    projections = apply_target_share_adjustment(
        projections, year_context["target_share"], target_share_adjustment_strength
    )

    projections = role_features(
        projections,
        season_summary,
        year,
        year_context["player_teams"],
        year_context["depth_now"],
        year_context["depth_prev"],
    )
    projections = apply_role_factors(projections, ROLE_CHANGE_FACTORS if role_factors is None else role_factors)

    projections = filter_excluded_roster_status(projections, year_context["roster_status"], verbose=verbose)
    projections = add_position_rank(projections)
    return projections


def score_year(
    season_summary: pl.DataFrame, year: int, year_context: dict, **config_overrides
) -> pl.DataFrame | None:
    """
    Builds the backtest projection for `year` and joins it against actual
    results for that season. Players the pipeline wouldn't have projected
    (not rostered, long-term reserve) are naturally excluded via the
    inner join — matching who'd actually have appeared in that year's
    real cheat sheet. config_overrides is forwarded to
    build_backtest_projection (lookback_seasons/decay/age_curves/
    age_trend_dampening).
    """
    projected = build_backtest_projection(season_summary, year, year_context, **config_overrides)

    actual = (
        season_summary.filter(pl.col("season") == year)
        .select(["player_id", "position", "fantasy_points_total"])
        .rename({"fantasy_points_total": "actual_points"})
    )
    if actual.height == 0:
        return None

    actual = actual.with_columns(
        pl.col("actual_points")
        .rank(method="ordinal", descending=True)
        .over("position")
        .cast(pl.Int64)
        .alias("actual_position_rank")
    )

    joined = projected.join(actual, on=["player_id", "position"], how="inner")
    joined = joined.with_columns(pl.lit(year, dtype=pl.Int64).alias("backtest_year"))
    return joined


def compute_metrics(joined: pl.DataFrame, group_cols: list[str]) -> pl.DataFrame:
    agg = [
        pl.len().alias("n_players"),
        pl.corr("projected_fantasy_points", "actual_points").alias("point_correlation"),
        pl.corr("position_rank", "actual_position_rank").alias("rank_correlation"),
        (pl.col("projected_fantasy_points") - pl.col("actual_points")).abs().mean().alias("mae"),
        (((pl.col("projected_fantasy_points") - pl.col("actual_points")) ** 2).mean()).sqrt().alias("rmse"),
    ]
    if group_cols:
        return joined.group_by(group_cols).agg(agg).sort(group_cols)
    return joined.select(agg)


def top_n_hit_rate(joined: pl.DataFrame, n: int = 12) -> pl.DataFrame:
    """
    Of the players projected as a top-N finisher at their position, what
    fraction actually finished top N that season? A concrete,
    draft-relevant check on top of the correlation/error metrics above —
    those can look fine in aggregate while still whiffing on exactly the
    picks that matter most (the players drafted early).
    """
    predicted_top = joined.filter(pl.col("position_rank") <= n)
    hits = predicted_top.filter(pl.col("actual_position_rank") <= n)

    predicted_counts = predicted_top.group_by(["backtest_year", "position"]).agg(
        pl.len().alias("predicted_top_n")
    )
    hit_counts = hits.group_by(["backtest_year", "position"]).agg(pl.len().alias("hits"))

    return (
        predicted_counts.join(hit_counts, on=["backtest_year", "position"], how="left")
        .with_columns(pl.col("hits").fill_null(0))
        .with_columns((pl.col("hits") / pl.col("predicted_top_n")).alias("hit_rate"))
        .sort(["backtest_year", "position"])
    )


def main(years: list[int]):
    season_summary = load_season_summary()

    all_results = []
    for year in years:
        print(f"\n=== Backtesting {year} ===")
        print(f"  Loading roster/age/status context for {year}...")
        year_context = load_year_context(season_summary, year)
        print(f"  Building projections as of {year} (using only data before it)...")
        result = score_year(season_summary, year, year_context)
        if result is None:
            print(f"  No actual {year} results found in fantasy_points_by_season.csv — skipping.")
        else:
            print(f"  Scored {result.height} players with both a projection and an actual {year} result.")
            all_results.append(result)

    if not all_results:
        print("\nNo backtest years produced results — nothing to report.")
        return

    combined = pl.concat(all_results, how="diagonal_relaxed")

    by_year_position = compute_metrics(combined, ["backtest_year", "position"])
    by_position = compute_metrics(combined, ["position"])
    overall = compute_metrics(combined, [])
    hit_rates = top_n_hit_rate(combined, n=12)

    print("\n" + "=" * 78)
    print("ACCURACY BY YEAR AND POSITION")
    print("(point_correlation/rank_correlation closer to 1.0 = better;")
    print(" mae/rmse in fantasy points, lower = better)")
    print("=" * 78)
    with pl.Config(tbl_rows=200):
        print(by_year_position)

    print("\n" + "=" * 78)
    print("ACCURACY BY POSITION (all backtest years combined)")
    print("=" * 78)
    print(by_position)

    print("\n" + "=" * 78)
    print("OVERALL ACCURACY (all years, all positions)")
    print("=" * 78)
    print(overall)

    print("\n" + "=" * 78)
    print("TOP-12 HIT RATE")
    print("(of players projected as a top-12 finisher at their position,")
    print(" what fraction actually finished top 12 that season?)")
    print("=" * 78)
    with pl.Config(tbl_rows=200):
        print(hit_rates)

    out_path = Path("lib/backtest_results.csv")
    by_year_position.write_csv(out_path)
    print(f"\nWrote year-by-position results to {out_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backtest the projection model against past seasons.")
    parser.add_argument(
        "--years",
        type=str,
        default=None,
        help=(
            "Comma-separated seasons to backtest, e.g. 2021,2022,2023,2024,2025. "
            "Defaults to the last 5 completed seasons."
        ),
    )
    args = parser.parse_args()

    if args.years:
        selected_years = [int(y.strip()) for y in args.years.split(",")]
    else:
        last_completed = CURRENT_SEASON_OVERRIDE - 1
        selected_years = list(range(last_completed - 4, last_completed + 1))

    main(selected_years)
