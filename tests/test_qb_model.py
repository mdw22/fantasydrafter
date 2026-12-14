"""Offline tests for bin/qb_model.py."""

import sys
from pathlib import Path

import polars as pl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fantasydrafter"))

from bin.qb_model import apply_qb_model, fit_expected_starts, qb_projection  # noqa: E402


def _starts():
    rows = []
    # Starter: 20 pts/start in 2025 (10 starts), 10 pts/start in 2024 (10 starts).
    rows += [{"player_id": "S", "season": 2025, "fantasy_points": 20.0}] * 10
    rows += [{"player_id": "S", "season": 2024, "fantasy_points": 10.0}] * 10
    # Backup: 2 starts at 15.
    rows += [{"player_id": "B", "season": 2025, "fantasy_points": 15.0}] * 2
    # Old data outside the lookback window is ignored.
    rows += [{"player_id": "S", "season": 2015, "fantasy_points": 99.0}]
    return pl.DataFrame(rows)


def test_points_per_start_recency_weighted():
    depth = pl.DataFrame({"player_id": ["S", "B"], "depth": [1, 2]})
    q = qb_projection(_starts(), depth, 2026, decay=0.5, expected_starts={1: 13.0, 2: 2.0, 3: 1.0}, lookback=5)
    s = q.filter(pl.col("player_id") == "S").row(0, named=True)
    # Each start weighted 1.0 (2025) or 0.5 (2024).
    assert s["qb_points_per_start"] == pytest.approx((10 * 20 + 5 * 10) / 15)
    assert s["qb_expected_starts"] == 13.0
    assert q.filter(pl.col("player_id") == "B")["qb_expected_starts"][0] == 2.0


def test_apply_mixes_only_qbs_with_coverage():
    proj = pl.DataFrame(
        {
            "player_id": ["S", "R", "W"],
            "position": ["QB", "QB", "WR"],
            "projected_fantasy_points_raw": [100.0, 150.0, 200.0],
        }
    )
    qb = pl.DataFrame({"player_id": ["S"], "qb_points_per_start": [20.0], "qb_starts_in_lookback": [20], "qb_expected_starts": [13.0]})
    out = apply_qb_model(proj, qb, mix=0.5)
    pts = dict(zip(out["player_id"], out["projected_fantasy_points_raw"]))
    assert pts["S"] == pytest.approx(0.5 * 260 + 0.5 * 100)
    assert pts["R"] == 150.0  # no starts history -> unchanged
    assert pts["W"] == 200.0


def test_fit_expected_starts_counts_zero_for_no_starts():
    starts = pl.DataFrame({"player_id": ["A"] * 15 + ["B"] * 3, "season": [2025] * 18, "fantasy_points": [1.0] * 18})
    depth = pl.DataFrame({"player_id": ["A", "B", "C"], "depth": [1, 2, 2]})
    es = fit_expected_starts(starts, {2025: depth})
    got = dict(zip(es["slot"], es["mean_starts"]))
    assert got[1] == 15
    assert got[2] == pytest.approx(1.5)
