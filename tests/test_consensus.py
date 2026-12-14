"""Offline tests for bin/consensus.py (no network: small hand-built frames)."""

import sys
from pathlib import Path

import polars as pl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fantasydrafter"))

from bin.consensus import (  # noqa: E402
    CHEATSHEET_PAGE,
    attach_consensus,
    blend_projections,
    build_points_curve,
    preseason_ecr,
)


def _archive_rows(season, date, page=CHEATSHEET_PAGE):
    return [
        {"fp_page": page, "scrape_date": date, "id": "1", "player": "Alpha WR", "pos": "WR", "team": "DET", "ecr": 2.0, "sd": 1.0},
        {"fp_page": page, "scrape_date": date, "id": "2", "player": "Beta WR", "pos": "WR", "team": "LAR", "ecr": 5.0, "sd": 2.0},
        {"fp_page": page, "scrape_date": date, "id": "3", "player": "Rookie RB", "pos": "RB", "team": "NYG", "ecr": 1.0, "sd": 1.0},
        {"fp_page": page, "scrape_date": date, "id": "9001", "player": "Jacksonville Jaguars", "pos": "DST", "team": "JAC", "ecr": 150.0, "sd": 9.0},
    ]


@pytest.fixture
def archive():
    rows = (
        _archive_rows(2026, "2026-08-01")
        + _archive_rows(2026, "2026-09-04")
        # After the cutoff (in-season), and from the prior year: both ignored.
        + _archive_rows(2026, "2026-09-20")
        + _archive_rows(2025, "2025-08-15")
        + _archive_rows(2026, "2026-09-01", page="/nfl/rankings/ros-ppr-overall.php")
    )
    # Make the 2026-09-04 snapshot distinguishable.
    for r in rows:
        if r["scrape_date"] == "2026-09-04" and r["id"] == "2":
            r["ecr"] = 1.5
    return pl.DataFrame(rows)


@pytest.fixture
def ids():
    return pl.DataFrame(
        {"fantasypros_id": ["1", "2", "3"], "gsis_id": ["00-A", "00-B", "00-R"]}
    )


def test_preseason_ecr_takes_last_snapshot_before_cutoff(archive, ids):
    ecr = preseason_ecr(archive, ids, 2026, cutoff="09-05")
    assert set(ecr["ecr_scrape_date"].to_list()) == {"2026-09-04"}
    wr = ecr.filter(pl.col("position") == "WR").sort("ecr_position_rank")
    # Beta moved ahead of Alpha in the 09-04 snapshot.
    assert wr["player_id"].to_list() == ["00-B", "00-A"]


def test_preseason_ecr_maps_dst_to_nflverse_team(archive, ids):
    ecr = preseason_ecr(archive, ids, 2026)
    dst = ecr.filter(pl.col("position") == "DEF")
    assert dst["player_id"].to_list() == ["JAX"]


def test_preseason_ecr_missing_season_is_empty(archive, ids):
    assert preseason_ecr(archive, ids, 2030).height == 0


def test_points_curve_is_strictly_decreasing():
    # Noisy actuals: rank 3 outscored rank 2. The curve must still fall.
    seasons = {}
    actual_rows = []
    for season in (2023, 2024):
        n = 12
        seasons[season] = pl.DataFrame(
            {
                "player_id": [f"{season}-{i}" for i in range(1, n + 1)],
                "position": ["TE"] * n,
                "ecr_position_rank": list(range(1, n + 1)),
            }
        )
        pts = [200, 150, 170, 140, 120, 115, 100, 90, 95, 80, 70, 60]
        for i, p in enumerate(pts, start=1):
            if i == 5 and season == 2024:
                continue  # missed season -> counted as 0
            actual_rows.append({"player_id": f"{season}-{i}", "position": "TE", "season": season, "fantasy_points_total": float(p)})
    curve = build_points_curve(seasons, pl.DataFrame(actual_rows), max_rank={"TE": 12})
    vals = curve.sort("ecr_position_rank")["ecr_implied_points"].to_list()
    assert len(vals) == 12
    assert all(a > b for a, b in zip(vals, vals[1:]))
    assert vals[0] > 150 and vals[-1] < 100


def _consensus():
    ecr = pl.DataFrame(
        {
            "player_id": ["00-A", "00-B", "00-R", "00-X"],
            "position": ["WR", "WR", "RB", "RB"],
            "ecr_name": ["Alpha WR", "Beta WR", "Rookie RB", "Injured RB"],
            "ecr_team": ["DET", "LAR", "NYG", "SF"],
            "ecr_overall": [2.0, 5.0, 1.0, 30.0],
            "ecr_position_rank": [1, 2, 1, 2],
            "ecr_sd": [1.0, 2.0, 1.0, 3.0],
            "ecr_scrape_date": ["2026-09-04"] * 4,
        }
    )
    curve = pl.DataFrame(
        {
            "position": ["WR", "WR", "RB", "RB"],
            "ecr_position_rank": [1, 2, 1, 2],
            "ecr_implied_points": [300.0, 250.0, 280.0, 200.0],
        }
    )
    return attach_consensus(ecr, curve)


def _model():
    return pl.DataFrame(
        {
            "player_id": ["00-A", "00-B", "00-M"],
            "player_display_name": ["Alpha WR", "Beta WR", "Model Only TE"],
            "position": ["WR", "WR", "TE"],
            "team": ["DET", "LAR", "KC"],
            "projected_fantasy_points": [200.0, 350.0, 120.0],
        }
    )


def test_blend_math_and_sources():
    out = blend_projections(_model(), _consensus(), {"WR": 0.4, "RB": 0.0, "TE": 0.5}, never_add={"00-X"})
    by_id = {r["player_id"]: r for r in out.iter_rows(named=True)}

    assert by_id["00-A"]["projected_fantasy_points"] == pytest.approx(0.4 * 200 + 0.6 * 300)
    assert by_id["00-A"]["model_projected_fantasy_points"] == 200.0
    assert by_id["00-A"]["projection_source"] == "blend"

    # No consensus row -> model number unchanged.
    assert by_id["00-M"]["projected_fantasy_points"] == 120.0
    assert by_id["00-M"]["projection_source"] == "model_only"

    # Rookie the model never saw is added from consensus alone.
    assert by_id["00-R"]["projected_fantasy_points"] == 280.0
    assert by_id["00-R"]["projection_source"] == "consensus_only"
    assert by_id["00-R"]["player_display_name"] == "Rookie RB"

    # A player the pipeline excluded (e.g. out for the season) stays off.
    assert "00-X" not in by_id


def test_blend_without_consensus_is_model_only():
    out = blend_projections(_model(), pl.DataFrame())
    assert out["projected_fantasy_points"].to_list() == _model()["projected_fantasy_points"].to_list()
    assert set(out["projection_source"].to_list()) == {"model_only"}


def test_rookies_use_rookie_weight():
    model = _model().with_columns(pl.lit(None, dtype=pl.Boolean).alias("is_rookie"))
    rookie = pl.DataFrame(
        {"player_id": ["00-R"], "player_display_name": ["Rookie RB"], "position": ["RB"], "team": ["NYG"],
         "projected_fantasy_points": [100.0], "is_rookie": [True]}
    )
    model = pl.concat([model, rookie], how="diagonal_relaxed")
    out = blend_projections(model, _consensus(), {"WR": 0.4, "RB": 1.0, "TE": 0.5}, never_add={"00-X"}, rookie_weight=0.25)
    r = out.filter(pl.col("player_id") == "00-R")
    # RB weight is 1.0 (model only), but the rookie gets 0.25.
    assert r["projected_fantasy_points"][0] == pytest.approx(0.25 * 100 + 0.75 * 280)
    a = out.filter(pl.col("player_id") == "00-A")
    assert a["projected_fantasy_points"][0] == pytest.approx(0.4 * 200 + 0.6 * 300)
