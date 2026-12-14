"""Offline tests for bin/draft_capital.py."""

import sys
from pathlib import Path

import polars as pl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fantasydrafter"))

from bin.draft_capital import (  # noqa: E402
    add_rookie_projections,
    curve_points,
    draft_capital_curves,
    shrink_second_year,
)


def _history():
    """Ten WR classes 2014-2023: earlier picks score more, in both years."""
    picks, actual = [], []
    for season in range(2014, 2024):
        for i, pick in enumerate([5, 20, 40, 70, 100, 150, 200, 250]):
            pid = f"{season}-{pick}"
            picks.append({"draft_season": season, "draft_pick": pick, "player_id": pid, "draft_name": pid, "position": "WR"})
            pts1 = 200 - 35 * i
            if i == 6:
                continue  # never played as a rookie -> 0
            actual.append({"player_id": pid, "season": season, "fantasy_points_total": float(pts1)})
            actual.append({"player_id": pid, "season": season + 1, "fantasy_points_total": float(pts1 + 20)})
    return pl.DataFrame(picks), pl.DataFrame(actual)


def test_curves_only_use_completed_seasons():
    picks, actual = _history()
    # Season-2 curve for 2024 may only use classes through 2022.
    poisoned = pl.concat(
        [actual, pl.DataFrame([{"player_id": "2023-5", "season": 2024, "fantasy_points_total": 9999.0}])]
    )
    clean = draft_capital_curves(picks, actual, 2024, classes=12)
    dirty = draft_capital_curves(picks, poisoned, 2024, classes=12)
    assert curve_points(clean, "WR", 2, 5) == pytest.approx(curve_points(dirty, "WR", 2, 5))


def test_curve_falls_with_pick_and_never_negative():
    picks, actual = _history()
    curves = draft_capital_curves(picks, actual, 2024, classes=12)
    early, late = curve_points(curves, "WR", 1, 5), curve_points(curves, "WR", 1, 250)
    assert early > late >= 0.0
    assert curve_points(curves, "TE", 1, 5) is None  # no TE sample


def test_add_rookies_skips_players_with_history():
    picks, actual = _history()
    curves = draft_capital_curves(picks, actual, 2024, classes=12)
    rookies = pl.DataFrame(
        [
            {"draft_season": 2024, "draft_pick": 5, "player_id": "R1", "draft_name": "Rookie One", "position": "WR"},
            {"draft_season": 2024, "draft_pick": 9, "player_id": "VET", "draft_name": "Already Has Row", "position": "WR"},
        ]
    )
    proj = pl.DataFrame({"player_id": ["VET"], "position": ["WR"], "projected_fantasy_points_raw": [123.0]})
    out = add_rookie_projections(proj, pl.concat([picks, rookies]), curves, 2024)
    assert out.filter(pl.col("player_id") == "VET")["projected_fantasy_points_raw"][0] == 123.0
    r1 = out.filter(pl.col("player_id") == "R1")
    assert r1["projected_fantasy_points_raw"][0] == pytest.approx(curve_points(curves, "WR", 1, 5))
    assert r1["is_rookie"][0] is True
    assert r1["player_display_name"][0] == "Rookie One"


def test_shrink_second_year_weights_by_games():
    picks, actual = _history()
    curves = draft_capital_curves(picks, actual, 2024, classes=12)
    prior = curve_points(curves, "WR", 2, 20)
    proj = pl.DataFrame(
        {
            "player_id": ["2023-20", "2020-5"],
            "position": ["WR", "WR"],
            "projected_fantasy_points_raw": [60.0, 300.0],
            "avg_games_played": [4.0, 16.0],
        }
    )
    out = shrink_second_year(proj, picks, curves, 2024, shrink_games=4)
    soph = out.filter(pl.col("player_id") == "2023-20")["projected_fantasy_points_raw"][0]
    assert soph == pytest.approx((4 * 60.0 + 4 * prior) / 8)
    # Not last year's class -> untouched.
    assert out.filter(pl.col("player_id") == "2020-5")["projected_fantasy_points_raw"][0] == 300.0


def test_shrink_zero_is_noop():
    picks, actual = _history()
    curves = draft_capital_curves(picks, actual, 2024, classes=12)
    proj = pl.DataFrame({"player_id": ["2023-20"], "position": ["WR"], "projected_fantasy_points_raw": [60.0], "avg_games_played": [4.0]})
    assert shrink_second_year(proj, picks, curves, 2024, shrink_games=0).equals(proj)
