"""Lager fpl.md: oversikt over laget ditt, varsler, kapteinsvalg, bytteforslag og kamper."""
import json
import os
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BASE = "https://fantasy.premierleague.com/api/"
TEAM_ID = os.environ.get("FPL_TEAM_ID", "8215861")
OSLO = ZoneInfo("Europe/Oslo")
POS = {1: "KEE", 2: "FOR", 3: "MID", 4: "ANG"}
HORIZON = 3          # antall runder fremover som teller for bytter
NET_ALERT = 150_000  # netto overganger denne runden som gir prisvarsel


def get(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def chance(p):
    """Spillesjanse 0-1. Ukjent regnes som 1 for tilgjengelige spillere."""
    c = p.get("chance_of_playing_next_round")
    if c is None:
        return 1.0 if p["status"] == "a" else 0.0
    return c / 100


def build(get=get, team_id=TEAM_ID):
    boot = get("bootstrap-static/")
    teams = {t["id"]: t["short_name"] for t in boot["teams"]}
    players = {p["id"]: p for p in boot["elements"]}
    nxt = next((e for e in boot["events"] if e["is_next"]), None)
    cur = next((e for e in boot["events"] if e["is_current"]), None)
    now = datetime.now(timezone.utc).astimezone(OSLO)
    out = ["# FPL-data", f"Oppdatert: {now:%Y-%m-%d %H:%M} norsk tid"]
    if not nxt or not cur:
        return "\n".join(out + ["Ingen aktiv eller neste gameweek."]) + "\n"

    deadline = datetime.fromisoformat(nxt["deadline_time"].replace("Z", "+00:00"))
    out.append(f"Neste: GW{nxt['id']}, frist {deadline.astimezone(OSLO):%Y-%m-%d %H:%M} norsk tid")

    gw = cur["id"]
    picks = get(f"entry/{team_id}/event/{gw}/picks/")
    # Free Hit-laget gjelder bare en runde, bruk da runden før
    if picks.get("active_chip") == "freehit" and gw > 1:
        gw -= 1
        picks = get(f"entry/{team_id}/event/{gw}/picks/")
    bank = get(f"entry/{team_id}/event/{cur['id']}/picks/")["entry_history"]["bank"] / 10

    # fx[lag] = [(gw, motstander, hjemme, vanskelighetsgrad), ...]
    gws = range(nxt["id"], min(nxt["id"] + HORIZON, 39))
    fx = {}
    for n in gws:
        for f in get(f"fixtures/?event={n}"):
            h, a = f["team_h"], f["team_a"]
            fx.setdefault(h, []).append((n, a, True, f["team_h_difficulty"]))
            fx.setdefault(a, []).append((n, h, False, f["team_a_difficulty"]))

    def ease(team, only_gw=None):
        """Sum av hvor lette kampene er (5 = lettest per kamp). Doble runder teller dobbelt."""
        return sum((6 - d) + (0.5 if home else 0)
                   for n, _, home, d in fx.get(team, []) if only_gw in (None, n))

    def score(p, only_gw=None):
        return float(p["form"]) * ease(p["team"], only_gw) * chance(p)

    def fixtures_text(team):
        return "; ".join(f"GW{n} {teams[o]} ({'H' if home else 'B'}, {d})"
                         for n, o, home, d in fx.get(team, [])) or "ingen kamp"

    def line(p, extra=""):
        c = p.get("chance_of_playing_next_round")
        status = "ok" if p["status"] == "a" else f"status {p['status']}"
        if c is not None and c < 100:
            status += f", {c} % spillesjanse"
        if p.get("news"):
            status += f": {p['news']}"
        return (f"- {p['web_name']} ({teams[p['team']]}, {POS.get(p['element_type'], '?')}, "
                f"{p['now_cost'] / 10:.1f}m, form {p['form']}, {p['total_points']}p){extra} | {status} | "
                + fixtures_text(p["team"]))

    squad = [players[x["element"]] for x in picks["picks"]]
    starters = [players[x["element"]] for x in picks["picks"] if x["position"] <= 11]
    mine = {p["id"] for p in squad}

    # Varsler: skader, prisendringer og spillere mange selger
    alerts = []
    for p in squad:
        if p["status"] != "a" or chance(p) < 1:
            alerts.append(f"- {p['web_name']}: {p.get('news') or 'status ' + p['status']}")
        if p["cost_change_event"]:
            alerts.append(f"- {p['web_name']}: pris {'opp' if p['cost_change_event'] > 0 else 'ned'} "
                          f"{abs(p['cost_change_event']) / 10:.1f}m denne runden "
                          f"(nå {p['now_cost'] / 10:.1f}m)")
        net = p["transfers_in_event"] - p["transfers_out_event"]
        if abs(net) >= NET_ALERT:
            alerts.append(f"- {p['web_name']}: netto {f'{net:+,}'.replace(',', ' ')} overganger "
                          f"denne runden, kan {'stige' if net > 0 else 'falle'} i pris")
        if not fx.get(p["team"]) or not any(n == nxt["id"] for n, *_ in fx[p["team"]]):
            alerts.append(f"- {p['web_name']}: ingen kamp i GW{nxt['id']}")
    out += ["", "## Varsler"] + (alerts or ["- Ingen varsler for troppen."])

    # Kapteinsvalg for neste runde blant de 11 som starter
    cap = sorted(starters, key=lambda p: score(p, nxt["id"]), reverse=True)[:5]
    out += ["", f"## Kapteinskandidater GW{nxt['id']}",
            "Poeng = form x hvor lett kampen er x spillesjanse. Grovt anslag, ikke fasit."]
    for i, p in enumerate(cap, 1):
        out.append(f"{i}. {p['web_name']} ({teams[p['team']]}) {score(p, nxt['id']):.1f} | "
                   + "; ".join(f"{teams[o]} ({'H' if h else 'B'}, {d})"
                               for n, o, h, d in fx.get(p["team"], []) if n == nxt["id"]))

    # Bytteforslag du har råd til, med maks 3 per klubb
    clubs = Counter(p["team"] for p in squad)
    ideas = []
    for old in squad:
        budget = old["now_cost"] + round(bank * 10)
        pool = [p for p in players.values()
                if p["element_type"] == old["element_type"] and p["id"] not in mine
                and p["status"] == "a" and p["now_cost"] <= budget
                and (p["team"] == old["team"] or clubs[p["team"]] < 3)]
        if not pool:
            continue
        new = max(pool, key=score)
        gain = score(new) - score(old)
        if gain > 0:
            ideas.append((gain, old, new))
    ideas.sort(key=lambda t: t[0], reverse=True)
    seen, shown = set(), []
    for gain, old, new in ideas:
        if new["id"] in seen:
            continue
        seen.add(new["id"])
        left = bank + (old["now_cost"] - new["now_cost"]) / 10
        shown.append(f"- Ut {old['web_name']} ({score(old):.1f}) -> inn {new['web_name']} "
                     f"({teams[new['team']]}, {new['now_cost'] / 10:.1f}m, {score(new):.1f}), "
                     f"igjen i banken {left:.1f}m")
        if len(shown) == 5:
            break
    out += ["", f"## Bytteforslag du har råd til (GW{gws.start}-GW{gws.stop - 1})",
            f"Poeng = form x kampprogram x spillesjanse. Bank {bank:.1f}m. "
            "Bruker dagens pris, salgsprisen din kan være lavere."] + (shown or ["- Ingen klare forbedringer."])

    out += ["", f"## Troppen etter GW{gw} (bank {bank:.1f}m)",
            "Bytter gjort etter forrige frist vises ikke."]
    for x in picks["picks"]:
        mark = " [K]" if x["is_captain"] else " [VK]" if x["is_vice_captain"] else ""
        if x["position"] > 11:
            mark += " [benk]"
        out.append(line(players[x["element"]], mark))

    out += ["", "## Byttekandidater (hoyest form, ikke i troppen)",
            "Tallet i kampene er FPL sin vanskelighetsgrad 1-5. Salgspris kan avvike fra pris."]
    for k, name in POS.items():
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
