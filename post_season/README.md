# Post-season analysis

Scores the draft-day board and your draft against what actually happened,
after the fantasy season ends. Built after the 2026 season. Run each script
from the repo root.

Your league's ESPN exports stay out of git (this repo is public). Put them
in `post_season/data/<season>/` (gitignored), and write results to
`post_season/output/<season>/` (gitignored too).

Settings come from environment variables:
- `SEASON`: the season to score (default 2026).
- `LAST_FANTASY_WEEK`: the last week your fantasy season counts (default 15).
- `MY_FANTASY_TEAM`: your team name as ESPN shows it (needed for
  `draft_and_lineup_analysis.py`).

The draft-day board is the snapshot saved by `npm run snapshot` /
`npm run deploy`, under `fantasy-draft-app/snapshots/<season>/`.

## Inputs (in `post_season/data/<season>/`)
- `my_draft_<season>.csv`: overall_pick, round, player_name, nfl_team,
  position, player_id (nflverse gsis id).
- `draft_recap_<season>.csv` and `lineup_moves_<season>.csv`: parsed from
  ESPN's Draft Recap and Recent Activity (Moved) PDFs, saved as text, by
  `parse_exports.py <recap.txt> "<moved*.txt>" <out_dir>`.
- `transactions_<season>.csv`: every add, drop and trade from ESPN Recent
  Activity (lineup moves excluded).

ESPN export times are Pacific. The lineup script adds 3 hours to compare
them with nflverse's Eastern kickoffs.

## Scripts
    pip install nflreadpy polars pyarrow
    S=2026; D=post_season/data/$S; O=post_season/output/$S; B=fantasy-draft-app/snapshots/$S/cheat_sheet_2026-08-30_draft-day.json

    # Board accuracy by position, biggest misses, your roster vs. projection
    SEASON=$S python post_season/post_season_analysis.py fantasydrafter $B $D/my_draft_$S.csv $O

    # Points by how each player was acquired (draft, trade, waivers)
    SEASON=$S python post_season/roster_moves_analysis.py fantasydrafter $D/my_draft_$S.csv $D/transactions_$S.csv $O

    # Who was available at each of your picks; all teams' draft hauls; start/sit
    SEASON=$S MY_FANTASY_TEAM="<your team>" python post_season/draft_and_lineup_analysis.py fantasydrafter $D $B

`draft_and_lineup_analysis.py` reads its inputs from the folder you pass and
writes to `<that folder>/output`.

To replay the draft under the current Robust RB rule, see
`fantasy-draft-app/scripts/replay_draft.mjs` (`npm run replay`).
