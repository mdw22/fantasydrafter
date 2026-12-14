"""Offline tests for running the pipeline for a season nflreadpy doesn't serve yet."""

import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fantasydrafter"))

import bin.projection_model as pm  # noqa: E402


def test_player_teams_fall_back_to_last_season(monkeypatch):
    calls = []

    def fake_load_rosters(seasons):
        calls.append(seasons[0])
        if seasons[0] == 2027:
            raise ValueError("Season must be between 1920 and 2026")
        return pl.DataFrame({"gsis_id": ["A", None], "team": ["KC", "BUF"], "status": ["ACT", "ACT"]})

    monkeypatch.setattr(pm.nfl, "load_rosters", fake_load_rosters)
    teams = pm.load_player_teams(2027)
    assert calls == [2027, 2026]
    assert teams["player_id"].to_list() == ["A"]

