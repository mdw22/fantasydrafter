"""
consensus.py

FantasyPros expert consensus rankings (ECR), and the blend of those
rankings with this tool's own projection model.

Why: the 2026 post-season review found the model on its own had real
blind spots the market didn't (rookies missing from the board entirely,
players changing roles, QB rank correlation of about -0.09 vs. actual
results), and the old "ADP" was only last season's finish rank. ECR is
the closest free, scriptable stand-in for what other drafters will
actually do, and nflreadpy already serves it (load_ff_rankings, via
DynastyProcess) — including a weekly archive back to 2020, which is what
makes the blend weights backtestable instead of guessed.

How the blend works, per position:
  1. Take the last preseason PPR cheat-sheet scrape before the season
     starts (CONSENSUS_SNAPSHOT_CUTOFF) — ECR overall rank and the rank
     within position derived from it.
  2. Convert ECR position rank into points with a calibration curve: the
     average points actually scored by the player at that ECR position
     rank in past seasons (missed games and all — a WR5 by consensus has
     historically scored X on average). Smoothed and forced to never
     increase with rank.
  3. projected_fantasy_points = w * model + (1 - w) * consensus-implied,
     with w = CONSENSUS_MODEL_WEIGHTS[position] (set by
     bin/consensus_backtest.py). Players consensus ranks but the model
     has never seen (rookies, unsigned veterans) get the consensus-implied
     number alone, so they at least show up on the board.

The model's own number is kept as model_projected_fantasy_points so the
board can still show where the two disagree.
"""

from __future__ import annotations

import numpy as np
import polars as pl

from lib.config import (
    CONSENSUS_SNAPSHOT_CUTOFF,
    CONSENSUS_MODEL_WEIGHTS,
    CONSENSUS_CALIBRATION_MAX_RANK,
    CONSENSUS_ROOKIE_MODEL_WEIGHT,
)

CHEATSHEET_PAGE = "/nfl/rankings/ppr-cheatsheets.php"

# FantasyPros position codes -> this tool's
ECR_POSITION_MAP = {"QB": "QB", "RB": "RB", "WR": "WR", "TE": "TE", "K": "K", "DST": "DEF"}

# FantasyPros team codes -> nflverse codes (DEF player_id is the nflverse
# team abbreviation, see compute_fantasy_points.build_defense_season_summary)
ECR_TEAM_ALIASES = {"JAC": "JAX", "LAR": "LA"}

_DYNASTYPROCESS_RAW = "https://raw.githubusercontent.com/dynastyprocess/data/master/files/"


def _download_dynastyprocess(load_fn, raw_filename: str, reader) -> pl.DataFrame:
    """
    nflreadpy first; if that download fails (it uses github.com/.../raw/,
    which some networks block), read the same file straight from
    raw.githubusercontent.com.
    """
    try:
        return load_fn()
    except Exception as exc:  # noqa: BLE001 — any download failure
        print(f"  nflreadpy download failed ({exc.__class__.__name__}); trying raw.githubusercontent.com")
        import io

        import requests

        resp = requests.get(_DYNASTYPROCESS_RAW + raw_filename, timeout=120)
        resp.raise_for_status()
        return reader(io.BytesIO(resp.content))


def load_ecr_archive() -> pl.DataFrame:
    """All archived FantasyPros rankings (weekly scrapes since 2020, ~40 MB)."""
    import nflreadpy as nfl

    df = _download_dynastyprocess(
        lambda: nfl.load_ff_rankings("all"), "db_fpecr.parquet", pl.read_parquet
    )
    return df.with_columns(
        pl.col("scrape_date").cast(pl.Utf8).str.slice(0, 10),
        pl.col("id").cast(pl.Utf8),
    )


def load_ff_player_ids() -> pl.DataFrame:
    import nflreadpy as nfl

    df = _download_dynastyprocess(
        nfl.load_ff_playerids,
        "db_playerids.csv",
        lambda src: pl.read_csv(src, infer_schema_length=0),
    )
    return (
        df.select(
            pl.col("fantasypros_id").cast(pl.Utf8),
            pl.col("gsis_id").cast(pl.Utf8),
        )
        .filter(pl.col("fantasypros_id").is_not_null() & pl.col("gsis_id").is_not_null())
        .unique(subset="fantasypros_id", keep="first")
    )


def preseason_ecr(
    archive: pl.DataFrame,
    player_ids: pl.DataFrame,
    season: int,
    cutoff: str = CONSENSUS_SNAPSHOT_CUTOFF,
) -> pl.DataFrame:
    """
    The last PPR cheat-sheet snapshot on or before `{season}-{cutoff}`
    (and no earlier than March of that season, so a stale snapshot from
    the previous year is never used by accident).

    Returns one row per ranked player: player_id (gsis id, or the team
    code for DEF), position, ecr_name, ecr_team, ecr_overall,
    ecr_position_rank, ecr_sd, ecr_scrape_date. Players FantasyPros ranks
    but nflverse can't match to a gsis id (a few rookie kickers) are
    dropped.
    """
    window = archive.filter(
        (pl.col("fp_page") == CHEATSHEET_PAGE)
        & (pl.col("scrape_date") <= f"{season}-{cutoff}")
        & (pl.col("scrape_date") >= f"{season}-03-01")
    )
    if window.height == 0:
        print(f"  Warning: no preseason consensus snapshot found for {season}.")
        return pl.DataFrame()

    last = window["scrape_date"].max()
    snap = window.filter(pl.col("scrape_date") == last).filter(
        pl.col("pos").is_in(list(ECR_POSITION_MAP))
    )
    snap = snap.with_columns(
        pl.col("pos").replace_strict(ECR_POSITION_MAP).alias("position"),
        pl.col("team").replace(ECR_TEAM_ALIASES).alias("ecr_team"),
    ).join(player_ids, left_on="id", right_on="fantasypros_id", how="left")

    snap = snap.with_columns(
        pl.when(pl.col("position") == "DEF")
        .then(pl.col("ecr_team"))
        .otherwise(pl.col("gsis_id"))
        .alias("player_id")
    ).filter(pl.col("player_id").is_not_null())

    snap = snap.unique(subset="player_id", keep="first").with_columns(
        pl.col("ecr").rank(method="ordinal").over("position").cast(pl.Int64).alias("ecr_position_rank"),
        pl.lit(last).alias("ecr_scrape_date"),
    )
    return snap.select(
        "player_id",
        "position",
        pl.col("player").alias("ecr_name"),
        "ecr_team",
        pl.col("ecr").alias("ecr_overall"),
        "ecr_position_rank",
        pl.col("sd").alias("ecr_sd"),
        "ecr_scrape_date",
    )


def build_points_curve(
    ecr_by_season: dict[int, pl.DataFrame],
    actuals: pl.DataFrame,
    max_rank: int = CONSENSUS_CALIBRATION_MAX_RANK,
) -> pl.DataFrame:
    """
    Average actual season points by (position, ECR position rank) across
    the given seasons. `actuals` needs player_id, position, season,
    fantasy_points_total. A ranked player with no actual row scored 0
    (missed the season), which is real draft-day risk the curve should
    carry.

    Fitted as a + b*log(rank) + c*rank per position, then made strictly
    decreasing so a lower consensus rank can never imply more points.
    Returns position, ecr_position_rank, ecr_implied_points for ranks
    1..max_rank[position].
    """
    rows = []
    for season, ecr in ecr_by_season.items():
        if ecr.height == 0:
            continue
        act = actuals.filter(pl.col("season") == season).select(
            "player_id", "position", "fantasy_points_total"
        )
        rows.append(
            ecr.select("player_id", "position", "ecr_position_rank")
            .join(act, on=["player_id", "position"], how="left")
            .with_columns(pl.col("fantasy_points_total").fill_null(0.0))
        )
    if not rows:
        return pl.DataFrame(
            schema={"position": pl.Utf8, "ecr_position_rank": pl.Int64, "ecr_implied_points": pl.Float64}
        )

    raw = (
        pl.concat(rows)
        .group_by("position", "ecr_position_rank")
        .agg(pl.col("fantasy_points_total").mean().alias("mean_points"))
    )

    curves = []
    for pos, limit in max_rank.items():
        pos_raw = raw.filter(
            (pl.col("position") == pos) & (pl.col("ecr_position_rank") <= limit)
        ).sort("ecr_position_rank")
        if pos_raw.height < 5:
            continue
        # points = a + b*log(rank) + c*rank: the log term carries the
        # steep drop at the top of a position, the linear term the long
        # tail. Three numbers per position, so year-to-year noise at any
        # one rank (a WR5 who tore an ACL) doesn't leave a bump in the
        # curve. Tried first and rejected: a rolling mean + running
        # minimum (left long runs of exact ties, e.g. five RBs on 256.3)
        # and a quadratic in log(rank) (turned upward at the top for QB,
        # tying QB1-QB4).
        rk = pos_raw["ecr_position_rank"].to_numpy().astype(float)
        X = np.column_stack([np.ones_like(rk), np.log(rk), rk])
        coef, *_ = np.linalg.lstsq(X, pos_raw["mean_points"].to_numpy(), rcond=None)
        ranks = np.arange(1, limit + 1)
        fitted = coef[0] + coef[1] * np.log(ranks) + coef[2] * ranks
        # Safety net: never let a worse rank imply more points, and break
        # any ties in consensus order.
        fitted = np.minimum.accumulate(fitted) - 0.01 * (ranks - 1)
        curves.append(
            pl.DataFrame(
                {
                    "position": [pos] * limit,
                    "ecr_position_rank": ranks.astype(np.int64),
                    "ecr_implied_points": np.maximum(fitted, 0.0),
                }
            )
        )
    return pl.concat(curves)


def attach_consensus(ecr: pl.DataFrame, curve: pl.DataFrame) -> pl.DataFrame:
    """ECR rows plus their consensus-implied points (ranks past the curve
    get the curve's last value for that position)."""
    last = curve.group_by("position").agg(pl.col("ecr_implied_points").min().alias("_floor"))
    return (
        ecr.join(curve, on=["position", "ecr_position_rank"], how="left")
        .join(last, on="position", how="left")
        .with_columns(pl.coalesce("ecr_implied_points", "_floor").alias("ecr_implied_points"))
        .drop("_floor")
    )


def blend_projections(
    projections: pl.DataFrame,
    consensus: pl.DataFrame,
    weights: dict[str, float] = CONSENSUS_MODEL_WEIGHTS,
    add_missing: bool = True,
    never_add: set | None = None,
    rookie_weight: float = CONSENSUS_ROOKIE_MODEL_WEIGHT,
) -> pl.DataFrame:
    """
    Joins consensus onto the model's projections and replaces
    projected_fantasy_points with the per-position blend. The model's
    number moves to model_projected_fantasy_points.

    add_missing: consensus-ranked players the model has no row for
    (rookies, unsigned veterans) are appended with the consensus-implied
    points alone and projection_source = "consensus_only". Their other
    model columns are null. never_add: player_ids to keep off the board
    even if consensus ranks them (players the pipeline already excluded,
    e.g. out for the season per roster status).

    rookie_weight: model weight for rookies (is_rookie, from
    bin/draft_capital.py) instead of their position's weight. A
    draft-slot guess and a position's veteran model aren't the same
    quality of signal, so they're backtested separately.
    """
    if consensus.height == 0:
        return projections.with_columns(
            pl.col("projected_fantasy_points").alias("model_projected_fantasy_points"),
            pl.lit("model_only").alias("projection_source"),
        )

    cons_cols = ["ecr_name", "ecr_team", "ecr_overall", "ecr_position_rank", "ecr_sd", "ecr_implied_points"]
    merged = projections.join(
        consensus.select(["player_id", "position", *cons_cols]), on=["player_id", "position"], how="left"
    )

    if add_missing:
        missing = consensus.join(projections.select("player_id", "position"), on=["player_id", "position"], how="anti")
        if never_add:
            missing = missing.filter(~pl.col("player_id").is_in(list(never_add)))
        missing = missing.with_columns(
            pl.col("ecr_name").alias("player_display_name"),
            pl.col("ecr_team").alias("team"),
        ).select(["player_id", "player_display_name", "position", "team", *cons_cols])
        merged = pl.concat([merged, missing], how="diagonal_relaxed")

    w = pl.col("position").replace_strict(weights, default=1.0, return_dtype=pl.Float64)
    if "is_rookie" in merged.columns:
        w = pl.when(pl.col("is_rookie").fill_null(False)).then(pl.lit(rookie_weight)).otherwise(w)
    model = pl.col("model_projected_fantasy_points")
    cons = pl.col("ecr_implied_points")

    merged = merged.rename({"projected_fantasy_points": "model_projected_fantasy_points"})
    return merged.with_columns(
        pl.when(model.is_not_null() & cons.is_not_null())
        .then(w * model + (1 - w) * cons)
        .when(model.is_not_null())
        .then(model)
        .otherwise(cons)
        .alias("projected_fantasy_points"),
        pl.when(model.is_not_null() & cons.is_not_null())
        .then(pl.lit("blend"))
        .when(model.is_not_null())
        .then(pl.lit("model_only"))
        .otherwise(pl.lit("consensus_only"))
        .alias("projection_source"),
    )


def consensus_for_season(
    season: int,
    season_summary: pl.DataFrame,
    archive: pl.DataFrame | None = None,
    player_ids: pl.DataFrame | None = None,
    calibration_seasons: list[int] | None = None,
) -> pl.DataFrame:
    """
    Everything the live pipeline needs for one season: that season's
    preseason ECR with consensus-implied points, calibrated on
    calibration_seasons (default: every completed season in the archive
    before `season` that season_summary has actuals for).
    """
    archive = load_ecr_archive() if archive is None else archive
    player_ids = load_ff_player_ids() if player_ids is None else player_ids

    if calibration_seasons is None:
        have_actuals = set(season_summary["season"].unique().to_list())
        first_archive = int(archive["scrape_date"].min()[:4])
        calibration_seasons = [s for s in range(first_archive, season) if s in have_actuals]

    ecr_by_season = {s: preseason_ecr(archive, player_ids, s) for s in calibration_seasons}
    curve = build_points_curve(ecr_by_season, season_summary)
    ecr = preseason_ecr(archive, player_ids, season)
    if ecr.height == 0:
        return ecr
    return attach_consensus(ecr, curve)
