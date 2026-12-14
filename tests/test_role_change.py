"""Offline tests for bin/role_change.py."""

import sys
from pathlib import Path

import polars as pl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fantasydrafter"))

from bin.role_change import apply_role_factors, fit_role_factors, role_features  # noqa: E402


def _inputs():
    proj = pl.DataFrame(
        {
            "player_id": ["promo", "demo", "same", "mover", "nodepth", "kick"],
            "position": ["QB", "RB", "WR", "WR", "TE", "K"],
            "projected_fantasy_points": [100.0, 200.0, 150.0, 150.0, 80.0, 120.0],
        }
    )
    summary = pl.DataFrame(
        {
            "player_id": ["promo", "demo", "same", "mover", "nodepth", "kick"],
            "season": [2025] * 6,
            "team": ["ATL", "SF", "DET", "LAR", "BAL", "KC"],
        }
    )
    teams = pl.DataFrame(
        {"player_id": ["promo", "demo", "same", "mover", "nodepth", "kick"], "team": ["ATL", "SF", "DET", "LA", "NYG", "KC"]}
    )
    now = pl.DataFrame({"player_id": ["promo", "demo", "same", "mover", "kick"], "depth": [1, 2, 1, 1, 1]})
    prev = pl.DataFrame({"player_id": ["promo", "demo", "same", "mover"], "depth": [2, 1, 1, 1]})
    return proj, summary, teams, now, prev


def test_role_features_tags():
    proj, summary, teams, now, prev = _inputs()
    f = {r["player_id"]: r for r in role_features(proj, summary, 2026, teams, now, prev).iter_rows(named=True)}
    assert f["promo"]["role_change"] == "promoted"
    assert f["demo"]["role_change"] == "demoted"
    assert f["same"]["role_change"] == "same"
    # LAR (FantasyPros-style) and LA (nflverse) are the same team.
    assert f["mover"]["team_changed"] is False
    assert f["nodepth"]["role_change"] is None and f["nodepth"]["team_changed"] is True
    assert f["kick"]["role_change"] is None  # not a skill position


def test_apply_factors():
    proj, summary, teams, now, prev = _inputs()
    f = role_features(proj, summary, 2026, teams, now, prev)
    out = apply_role_factors(f, {"QB|promoted|stayed": 1.5, "RB|demoted|stayed": 0.5})
    pts = dict(zip(out["player_id"], out["projected_fantasy_points"]))
    assert pts["promo"] == pytest.approx(150.0)
    assert pts["demo"] == pytest.approx(100.0)
    assert pts["same"] == pytest.approx(150.0)
    assert pts["nodepth"] == pytest.approx(80.0)


def test_fit_factors_relative_to_no_change_and_shrunk():
    rows = pl.DataFrame(
        {
            "position": ["WR"] * 4 + ["WR"] * 2,
            "role_change": ["same"] * 4 + ["promoted"] * 2,
            "team_changed": [False] * 4 + [False] * 2,
            # Model is 10% too high overall (same/stayed ratio 0.9) and
            # promoted players beat their projection by 1.8x.
            "projected_fantasy_points": [100.0] * 4 + [100.0] * 2,
            "actual": [90.0] * 4 + [180.0] * 2,
        }
    )
    f = fit_role_factors(rows, shrink_n=2)
    # raw = 1.8 / 0.9 = 2.0; n = 2 -> halfway to 1.0
    assert f["WR|promoted|stayed"] == pytest.approx(1.5)
    assert "WR|same|stayed" not in f
