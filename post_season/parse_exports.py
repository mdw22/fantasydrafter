import re, csv, sys, glob
from datetime import datetime
recap_txt, moved_glob, out_dir = sys.argv[1:4]
POS = {"D/ST": "DEF"}
# Draft recap (two-column layout)
picks = []
rounds = None
for line in open(recap_txt):
    m = re.findall(r"Round (\d+)", line)
    if len(m) == 2 and "NO." not in line:
        rounds = [int(x) for x in m]; continue
    if rounds is None: continue
    parts = [p for p in re.split(r"\s{2,}", line.strip()) if p]
    if len(parts) == 6 and parts[0].isdigit() and parts[3].isdigit():
        for i, (no, pl_, team) in enumerate([parts[0:3], parts[3:6]]):
            mm = re.match(r"(.+?) (\w+), (\S+)$", pl_)
            name, nfl, pos = mm.groups()
            r = rounds[i]
            picks.append({"overall_pick": (r - 1) * 14 + int(no), "round": r, "round_pick": int(no),
                          "player_name": name, "nfl_team": nfl, "position": POS.get(pos, pos), "fantasy_team": team})
picks.sort(key=lambda p: p["overall_pick"])
assert len(picks) == 224, len(picks)
with open(f"{out_dir}/draft_recap_2026.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(picks[0])); w.writeheader(); w.writerows(picks)
# Lineup moves
moves = []
date_re = re.compile(r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) (\w{3}) (\d+)\b")
time_re = re.compile(r"^(\d{1,2}:\d{2} [ap]m)\b")
move_re = re.compile(r"moved (.+?), (\w+) (\S+) from (\S+) to (\S+)")
for path in glob.glob(moved_glob):
    blocks, cur = [], None
    for raw in open(path):
        line = re.sub(r"\s+", " ", raw).strip()
        if date_re.match(line):
            cur = {"date": date_re.match(line).group(0), "time": None, "moves": []}; blocks.append(cur)
        if cur is None: continue
        t = time_re.match(line)
        if t: cur["time"] = t.group(1)
        cur["moves"] += move_re.findall(line)
    for b in blocks:
        dt = datetime.strptime(f"2026 {b['date'].split(' ',1)[1]} {b['time']}", "%Y %b %d %I:%M %p")
        for name, nfl, pos, frm, to in b["moves"]:
            moves.append({"datetime_pt": dt.strftime("%Y-%m-%d %H:%M"), "player_name": name, "nfl_team": nfl,
                          "position": POS.get(pos, pos), "from_slot": frm, "to_slot": to})
moves.sort(key=lambda m: m["datetime_pt"])
with open(f"{out_dir}/lineup_moves_2026.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(moves[0])); w.writeheader(); w.writerows(moves)
print(len(picks), "picks;", len(moves), "moves")
