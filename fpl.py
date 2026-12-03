"""Lager fpl.md: en liten oversikt over laget ditt, kamper og byttekandidater."""
import json
import os
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BASE = "https://fantasy.premierleague.com/api/"
TEAM_ID = os.environ.get("FPL_TEAM_ID", "8215861")


def get(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def build(get=get, team_id=TEAM_ID):
    boot = get("bootstrap-static/")
    teams = {t["id"]: t["short_name"] for t in boot["teams"]}
    players = {p["id"]: p for p in boot["elements"]}
    pos = {1: "KEE", 2: "FOR", 3: "MID", 4: "ANG"}
    nxt = next((e for e in boot["events"] if e["is_next"]), None)
    cur = next((e for e in boot["events"] if e["is_current"]), None)
    now = datetime.now(timezone.utc).astimezone(ZoneInfo("Europe/Oslo"))
    out = ["# FPL-data", f"Oppdatert: {now:%Y-%m-%d %H:%M} norsk tid"]
    if not nxt or not cur:
        return "\n".join(out + ["Ingen aktiv eller neste gameweek."]) + "\n"

    deadline = datetime.fromisoformat(nxt["deadline_time"].replace("Z", "+00:00"))
    out.append(f"Neste: GW{nxt['id']}, frist {deadline.astimezone(ZoneInfo('Europe/Oslo')):%Y-%m-%d %H:%M} norsk tid")

    gw = cur["id"]
    picks = get(f"entry/{team_id}/event/{gw}/picks/")
    # Free Hit-laget gjelder bare en runde, bruk da runden før
    if picks.get("active_chip") == "freehit" and gw > 1:
        gw -= 1
        picks = get(f"entry/{team_id}/event/{gw}/picks/")
    bank = get(f"entry/{team_id}/event/{cur['id']}/picks/")["entry_history"]["bank"] / 10

    fixtures = {}
    for n in range(nxt["id"], min(nxt["id"] + 3, 39)):
        for f in get(f"fixtures/?event={n}"):
            h, a = f["team_h"], f["team_a"]
            fixtures.setdefault(h, []).append(f"GW{n} {teams[a]} (H, {f['team_h_difficulty']})")
            fixtures.setdefault(a, []).append(f"GW{n} {teams[h]} (B, {f['team_a_difficulty']})")

    def line(p, extra=""):
        chance = p.get("chance_of_playing_next_round")
        status = "ok" if p["status"] == "a" else f"status {p['status']}"
        if chance is not None and chance < 100:
            status += f", {chance} % spillesjanse"
        if p.get("news"):
            status += f": {p['news']}"
        return (f"- {p['web_name']} ({teams[p['team']]}, {pos.get(p['element_type'], '?')}, "
                f"{p['now_cost'] / 10:.1f}m, form {p['form']}, {p['total_points']}p){extra} | {status} | "
                + "; ".join(fixtures.get(p["team"], ["ingen kamp"])))

    out += ["", f"## Troppen etter GW{gw} (bank {bank:.1f}m)",
            "Bytter gjort etter forrige frist vises ikke."]
    for x in picks["picks"]:
        mark = " [K]" if x["is_captain"] else " [VK]" if x["is_vice_captain"] else ""
        if x["position"] > 11:
            mark += " [benk]"
        out.append(line(players[x["element"]], mark))

    mine = {x["element"] for x in picks["picks"]}
    out += ["", "## Byttekandidater (hoyest form, ikke i troppen)",
            "Tallet i kampene er FPL sin vanskelighetsgrad 1-5. Salgspris kan avvike fra pris."]
    for k, name in pos.items():
        pool = [p for p in players.values()
                if p["element_type"] == k and p["id"] not in mine and p["status"] == "a"]
        pool.sort(key=lambda p: (float(p["form"]), p["total_points"]), reverse=True)
        out += [f"### {name}"] + [line(p) for p in pool[:6]]
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    text = build()
    with open("fpl.md", "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
