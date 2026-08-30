"""
espn_comparison.py

Diagnostic (not part of the regular pipeline, not run by refresh_cheat_sheet.sh):
pulls ESPN's own consensus PPR draft rankings from their undocumented
"leaguedefaults" endpoint (no league auth needed — this is the generic
default-league ranking set ESPN shows every user, not tied to a specific
private league) and compares them against our cheat_sheet.csv, position by
position, to find where our model disagrees most with market consensus.

This is a one-way diagnostic signal, not a target to match exactly — see
PROJECTNOTES.md for the reasoning on why we don't just copy ESPN's numbers.
Use it to find real, explainable disagreements (a modeling gap, a rookie
with zero NFL history, a name-matching miss) vs. noise.

Usage:
    python -m bin.espn_comparison [--refresh]

    --refresh: re-fetch from ESPN's API instead of using the cached
    lib/espn_rankings.csv (gitignored, same pattern as the other CSVs).
"""

import argparse
import re
import sys
from pathlib import Path

import polars as pl
import requests

ESPN_URL = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/segments/0/leaguedefaults/3"

# NOTE: this is NOT the same numbering as espn_api's eligibleSlots
# POSITION_MAP (2=RB/3=RB-WR/4=WR/5=WR-TE/6=TE/17=K) — defaultPositionId
# uses its own simpler scheme, confirmed empirically against known players
# (Josh Allen=1, Gibbs=2, Ja'Marr Chase=3, Trey McBride=4, Brandon
# Aubrey/K=5, Texans D/ST=16). Only the positions this project models are
# kept; individual defensive players (DT/DE/LB/etc, not used in this
# league's D/ST-only scoring) are dropped downstream.
ESPN_POSITION_MAP = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "DEF"}

CACHE_PATH = Path("lib/espn_rankings.csv")


def _extract_projected_points(player: dict, season: int) -> float | None:
    """
    ESPN's season-total PPR point projection for `player`, from the
    `stats` array — found by inspecting the raw response directly (not
    documented anywhere): the row with scoringPeriodId=0 (season total,
    not a specific week), statSourceId=1 (projected, not actual),
    statSplitTypeId=0 (season split, not per-game), and seasonId matching
    the season requested. Confirmed against a known real value (Jahmyr
    Gibbs, 364.86) before trusting this field.
    """
    for s in player.get("stats", []):
        if (
            s.get("scoringPeriodId") == 0
            and s.get("statSourceId") == 1
            and s.get("statSplitTypeId") == 0
            and s.get("seasonId") == season
        ):
            return s.get("appliedTotal")
    return None


def fetch_espn_rankings(season: int, limit: int = 700) -> pl.DataFrame:
    """
    Pulls ESPN's default-league PPR draft rankings. Each player's
    ownership.averageDraftPosition is real crowd-sourced ADP (not our
    prior-season-finish proxy); draftRanksByRankType.PPR.rank is ESPN's
    own single editorial ranking; espn_projected_points is ESPN's own
    season-total point projection (see _extract_projected_points) — a
    much more direct calibration check than rank order alone, since two
    rankings can agree on ORDER while disagreeing wildly on MAGNITUDE.
    """
    resp = requests.get(
        ESPN_URL.format(season=season),
        params={"view": "kona_player_info"},
        headers={
            "x-fantasy-filter": (
                '{"players":{"limit":%d,"sortDraftRanks":'
                '{"sortPriority":100,"sortAsc":true,"value":"PPR"}}}' % limit
            ),
            "Accept": "application/json",
        },
        timeout=30,
    )
    resp.raise_for_status()
    players = resp.json()["players"]

    rows = []
    for entry in players:
        p = entry["player"]
        pos_id = p.get("defaultPositionId")
        if pos_id not in ESPN_POSITION_MAP:
            continue
        ppr_rank_info = p.get("draftRanksByRankType", {}).get("PPR", {})
        ownership = p.get("ownership", {})
        rows.append(
            {
                "espn_full_name": p["fullName"],
                "position": ESPN_POSITION_MAP[pos_id],
                "espn_ppr_rank": ppr_rank_info.get("rank"),
                "espn_adp": ownership.get("averageDraftPosition"),
                "espn_percent_owned": ownership.get("percentOwned"),
                "espn_projected_points": _extract_projected_points(p, season),
            }
        )

    df = pl.DataFrame(rows)
    # ESPN's own rank sometimes has ties/gaps; ADP is the more continuous
    # signal, so that's what overall-rank comparisons below sort by.
    df = df.filter(pl.col("espn_adp").is_not_null()).sort("espn_adp")
    df = df.with_columns(pl.arange(1, df.height + 1).alias("espn_adp_rank"))
    df = df.with_columns(
        pl.col("espn_adp_rank").rank("ordinal").over("position").alias("espn_position_rank")
    )
    return df


def normalize_name(name: str) -> str:
    """
    Best-effort join key between nflreadpy's player_display_name and
    ESPN's fullName — these mostly already match, but periods
    (e.g. "A.J. Brown" vs "AJ Brown"), suffixes, and apostrophes
    occasionally differ.
    """
    name = name.lower()
    name = re.sub(r"[.\']", "", name)
    name = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def load_our_rankings() -> pl.DataFrame:
    path = Path("lib/cheat_sheet.csv")
    if not path.exists():
        raise FileNotFoundError(f"{path} not found — run the pipeline first.")
    df = pl.read_csv(path)
    return df.select(
        [
            "player_display_name",
            "position",
            "team",
            "projected_fantasy_points",
            "position_rank",
            "vbd_rank_overall",
            "tier",
        ]
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--season", type=int, default=2026)
    args = parser.parse_args()

    if args.refresh or not CACHE_PATH.exists():
        print(f"Fetching ESPN consensus rankings for {args.season}...")
        espn = fetch_espn_rankings(args.season)
        espn.write_csv(CACHE_PATH)
    else:
        espn = pl.read_csv(CACHE_PATH)
        print(f"Using cached {CACHE_PATH} (pass --refresh to re-pull).")

    ours = load_our_rankings()

    espn = espn.with_columns(
        pl.col("espn_full_name").map_elements(normalize_name, return_dtype=pl.Utf8).alias("join_key")
    )
    ours = ours.with_columns(
        pl.col("player_display_name").map_elements(normalize_name, return_dtype=pl.Utf8).alias("join_key")
    )

    joined = ours.join(espn, on=["join_key", "position"], how="inner")
    unmatched_ours = ours.join(espn, on=["join_key", "position"], how="anti")
    unmatched_espn = espn.join(ours, on=["join_key", "position"], how="anti").filter(
        pl.col("espn_adp_rank") <= 250
    )

    print(f"\nMatched {joined.height} players.")
    print(
        f"Unmatched from our cheat_sheet (top 250 ESPN players we're missing "
        f"entirely would show up on the ESPN side, not here): {unmatched_ours.height}"
    )
    print(f"Unmatched top-250 ESPN players with no match in our cheat_sheet: {unmatched_espn.height}")
    if unmatched_espn.height:
        with pl.Config(tbl_rows=-1):
            print(unmatched_espn.select(["espn_full_name", "position", "espn_adp_rank"]).sort("espn_adp_rank"))

    joined = joined.with_columns(
        (pl.col("vbd_rank_overall") - pl.col("espn_adp_rank")).alias("rank_diff")
    )

    # K/DEF excluded from every OVERALL (cross-position) comparison below:
    # vbd_rank_overall deliberately suppresses them via LATE_ROUND_VBD_OFFSET
    # (see PROJECTNOTES.md "K/DEF late-round push") so they never look like
    # legit early picks — comparing that suppressed number against ESPN's
    # real ADP would just re-report a known, intentional design choice as a
    # bug. K/DEF still get compared fairly below, position-rank-to-position-
    # rank, in the per-position loop.
    skill = joined.filter(pl.col("position").is_in(["QB", "RB", "WR", "TE"]))

    # Overall rank correlation (Spearman via rank-of-ranks Pearson, since
    # both columns are already ranks).
    top300 = skill.filter(pl.col("espn_adp_rank") <= 300)
    corr = top300.select(pl.corr("vbd_rank_overall", "espn_adp_rank")).item()
    print(f"\nOverall rank correlation, QB/RB/WR/TE only (our vbd_rank_overall vs ESPN ADP rank, top 300 ESPN players): {corr:.4f}")

    print("\nPer-position rank correlation (our position_rank vs ESPN's own position rank):")
    for pos in ["QB", "RB", "WR", "TE", "K", "DEF"]:
        pos_df = joined.filter(pl.col("position") == pos)
        if pos_df.height < 5:
            continue
        pos_corr = pos_df.select(pl.corr("position_rank", "espn_position_rank")).item()
        print(f"  {pos}: n={pos_df.height}, corr={pos_corr:.4f}")

    print("\nBiggest disagreements (our rank much LOWER than ESPN — we're underrating), QB/RB/WR/TE only:")
    with pl.Config(tbl_rows=25, tbl_cols=-1):
        print(
            skill.filter(pl.col("espn_adp_rank") <= 200)
            .sort("rank_diff", descending=True)
            .select(["player_display_name", "position", "team", "vbd_rank_overall", "espn_adp_rank", "rank_diff"])
            .head(25)
        )

    print("\nBiggest disagreements (our rank much HIGHER than ESPN — we're overrating), QB/RB/WR/TE only:")
    with pl.Config(tbl_rows=25, tbl_cols=-1):
        print(
            skill.filter(pl.col("espn_adp_rank") <= 200)
            .sort("rank_diff")
            .select(["player_display_name", "position", "team", "vbd_rank_overall", "espn_adp_rank", "rank_diff"])
            .head(25)
        )

    joined.sort("espn_adp_rank").write_csv("lib/espn_comparison.csv")
    print("\nWrote full joined comparison to lib/espn_comparison.csv")


if __name__ == "__main__":
    main()
