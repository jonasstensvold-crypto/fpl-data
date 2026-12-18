"""Lager fpl.md: varsler, langtidsplan, kapteinsvalg og bytteforslag for FPL-laget ditt.

Modellen regner forventede poeng (xP) per spiller per runde ut fra sesongtall,
ikke kortsiktig form:
- forventede mål og målgivende per 90 (xG/xA), krympet mot snittet ved få minutter
- hvor ofte spilleren starter
- lagstyrke i angrep og forsvar, regnet ut fra xG for og mot hele sesongen
- clean sheet-sjanse, baklengsmål, redninger, bonus og defensive bidrag
Runder lenger frem teller mindre (DECAY per runde).
"""
import json
import math
import os
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BASE = "https://fantasy.premierleague.com/api/"
TEAM_ID = os.environ.get("FPL_TEAM_ID", "8215861")
OSLO = ZoneInfo("Europe/Oslo")
POS = {1: "KEE", 2: "FOR", 3: "MID", 4: "ANG"}
HORIZON = 8          # runder fremover i langtidsplanen
DECAY = 0.9          # vekt per runde lenger frem (1, 0.9, 0.81, ...)
NET_ALERT = 150_000  # netto overganger denne runden som gir prisvarsel
# Modellens spredning var ca. 35 % for lav mot faktiske poeng per kamp (sjekket GW1-15 2026/27),
# fordi den ikke fanger usikkerheten i selve xG-tallene. Derfor skaleres den opp.
SD_SCALE = 1.35
SHRINK = 900        # minutter før egne tall veier like mye som posisjonssnittet

GOAL_PTS = {1: 10, 2: 6, 3: 5, 4: 4}
CS_PTS = {1: 4, 2: 4, 3: 1, 4: 0}
DC_LIMIT = {2: 10, 3: 12, 4: 12}   # defensive bidrag som gir 2 poeng


def get(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def chance(p):
    """Spillesjanse 0-1 neste runde. Ukjent regnes som 1 for tilgjengelige spillere."""
    c = p.get("chance_of_playing_next_round")
    if c is None:
        return 1.0 if p["status"] == "a" else 0.0
    return c / 100


def poisson_at_least(mean, k):
    """P(X >= k) for X ~ Poisson(mean)."""
    if mean <= 0:
        return 0.0
    return 1 - sum(math.exp(-mean) * mean ** i / math.factorial(i) for i in range(k))


class Model:
    def __init__(self, boot, fixtures, first_gw, horizon=HORIZON):
        self.teams = {t["id"]: t["short_name"] for t in boot["teams"]}
        self.players = {p["id"]: p for p in boot["elements"]}
        self.gws = list(range(first_gw, min(first_gw + horizon, 39)))

        # Kamper spilt per lag, og kommende kamper per (lag, runde)
        self.played = Counter()
        self.games = {}
        for f in fixtures:
            if f["finished"]:
                self.played[f["team_h"]] += 1
                self.played[f["team_a"]] += 1
            elif f["event"] in self.gws:
                self.games.setdefault((f["team_h"], f["event"]), []).append((f["team_a"], True))
                self.games.setdefault((f["team_a"], f["event"]), []).append((f["team_h"], False))

        # Lagstyrke: xG for og mot per kamp, relativt til ligasnittet
        xg = Counter()
        for p in boot["elements"]:
            xg[p["team"]] += float(p["expected_goals"])
        xga = {}
        for t in self.teams:
            keepers = [p for p in boot["elements"] if p["team"] == t and p["element_type"] == 1]
            mins = sum(p["minutes"] for p in keepers)
            xga[t] = (sum(float(p["expected_goals_conceded"]) for p in keepers) / mins * 90) if mins else 1.4
        games = {t: max(self.played[t], 1) for t in self.teams}
        self.att = {t: xg[t] / games[t] for t in self.teams}
        self.dfn = {t: xga[t] for t in self.teams}
        self.avg_att = sum(self.att.values()) / len(self.att)
        self.avg_dfn = sum(self.dfn.values()) / len(self.dfn)

        # Posisjonssnitt per 90 for krymping
        self.pos_avg = {}
        for k in POS:
            ps = [p for p in boot["elements"] if p["element_type"] == k and p["minutes"] >= 450]
            m = sum(p["minutes"] for p in ps) or 1
            self.pos_avg[k] = {key: sum(float(p[key]) for p in ps) / m * 90 for key in
                               ("expected_goals", "expected_assists", "bonus", "saves",
                                "defensive_contribution")}
        self._cache = {}

    def per90(self, p, key):
        mins = p["minutes"]
        own = float(p[key]) / mins * 90 if mins else 0.0
        w = mins / (mins + SHRINK)
        return w * own + (1 - w) * self.pos_avg[p["element_type"]][key]

    def start_rate(self, p):
        return min(1.0, p["starts"] / max(self.played[p["team"]], 1))

    def availability(self, p, i):
        """Sjanse for å være tilgjengelig i runde nr. i (0 = neste)."""
        c = chance(p)
        if i == 0 or c >= 1:
            return c
        if p["status"] in ("u", "n"):          # borte fra klubben / lånt ut
            return 0.0
        return min(1.0, c + 0.25 * i)           # skadde kommer gradvis tilbake

    def xp_game(self, p, opp, home):
        return self.game(p, opp, home)[0]

    def game(self, p, opp, home):
        """(forventede poeng, varians) for én kamp."""
        k = p["element_type"]
        mins = self.start_rate(p) * 85 + (1 - self.start_rate(p)) * 15
        play60 = self.start_rate(p) * 0.92
        share = mins / 90
        home_f = 1.1 if home else 0.9
        att_f = self.dfn[opp] / self.avg_dfn * home_f            # svakt forsvar hos motstander = flere mål
        def_f = self.att[opp] / self.avg_att / home_f            # sterkt angrep hos motstander = flere baklengs
        xga = self.avg_dfn * def_f * (self.dfn[p["team"]] / self.avg_dfn)

        # Hver del: forventning og varians (mål/assist/bonus ~ Poisson, CS/DC ~ ja/nei)
        goals = self.per90(p, "expected_goals") * share * att_f
        assists = self.per90(p, "expected_assists") * share * att_f
        bonus = self.per90(p, "bonus") * share
        pts = 2 * play60 + 1 * (1 - play60) * (mins > 0)
        var = play60 * (1 - play60)
        pts += goals * GOAL_PTS[k] + assists * 3 + bonus
        var += goals * GOAL_PTS[k] ** 2 + assists * 9 + bonus * 2.5
        if k in (1, 2, 3):
            cs = play60 * math.exp(-xga)
            pts += cs * CS_PTS[k]
            var += cs * (1 - cs) * CS_PTS[k] ** 2
        if k in (1, 2):
            pts -= play60 * xga / 2
            var += play60 * xga / 4
        if k == 1:
            saves = self.per90(p, "saves") * share
            pts += saves / 3
            var += saves / 9
        else:
            dc = play60 * poisson_at_least(self.per90(p, "defensive_contribution"), DC_LIMIT[k])
            pts += 2 * dc
            var += 4 * dc * (1 - dc)
        return pts, var

    def sd_gw(self, p, gw):
        """Standardavvik for poengene i én runde: hvor mye de svinger rundt xP."""
        a = self.availability(p, self.gws.index(gw))
        g = [self.game(p, o, h) for o, h in self.games.get((p["team"], gw), [])]
        mean = sum(x for x, _ in g)
        var = sum(v for _, v in g)
        return SD_SCALE * math.sqrt(a * var + a * (1 - a) * mean ** 2)

    def own(self, p):
        """Eierandel blant alle FPL-managere, 0-1."""
        return float(p["selected_by_percent"]) / 100

    def xp_gw(self, p, gw):
        key = (p["id"], gw)
        if key not in self._cache:
            i = self.gws.index(gw)
            self._cache[key] = self.availability(p, i) * sum(
                self.xp_game(p, opp, home) for opp, home in self.games.get((p["team"], gw), []))
        return self._cache[key]

    def xp(self, p, gws=None):
        """Vektet sum av xP over horisonten (nære runder teller mest)."""
        gws = gws or self.gws
        return sum(DECAY ** i * self.xp_gw(p, gw) for i, gw in enumerate(gws))

    def fixtures_text(self, team, n=4):
        out = []
        for gw in self.gws[:n]:
            g = self.games.get((team, gw), [])
            out += [f"GW{gw} {self.teams[o]} ({'H' if h else 'B'})" for o, h in g] or [f"GW{gw} blank"]
        return "; ".join(out)


def build(get=get, team_id=TEAM_ID):
    boot = get("bootstrap-static/")
    nxt = next((e for e in boot["events"] if e["is_next"]), None)
    cur = next((e for e in boot["events"] if e["is_current"]), None)
    now = datetime.now(timezone.utc).astimezone(OSLO)
    out = ["# FPL-data", f"Oppdatert: {now:%Y-%m-%d %H:%M} norsk tid"]
    if not nxt or not cur:
        return "\n".join(out + ["Ingen aktiv eller neste gameweek."]) + "\n"

    m = Model(boot, get("fixtures/"), nxt["id"])
    teams, players = m.teams, m.players
    deadline = datetime.fromisoformat(nxt["deadline_time"].replace("Z", "+00:00"))
    out.append(f"Neste: GW{nxt['id']}, frist {deadline.astimezone(OSLO):%Y-%m-%d %H:%M} norsk tid")
    out.append(f"xP = forventede poeng fra langtidsmodellen. «xP {len(m.gws)}» er vektet sum for "
               f"GW{m.gws[0]}-GW{m.gws[-1]}, der hver runde fremover teller {DECAY:.0%} av forrige. "
               "«±» er spredning (standardavvik): hvor mye poengene typisk svinger rundt xP i én runde. "
               "«eid» er andelen av alle managere som har spilleren.")

    gw = cur["id"]
    picks = get(f"entry/{team_id}/event/{gw}/picks/")
    # Free Hit-laget gjelder bare en runde, bruk da runden før
    if picks.get("active_chip") == "freehit" and gw > 1:
        gw -= 1
        picks = get(f"entry/{team_id}/event/{gw}/picks/")
    bank = get(f"entry/{team_id}/event/{cur['id']}/picks/")["entry_history"]["bank"] / 10

    squad = [players[x["element"]] for x in picks["picks"]]
    starters = [players[x["element"]] for x in picks["picks"] if x["position"] <= 11]
    mine = {p["id"] for p in squad}
    H = len(m.gws)

    def line(p, extra=""):
        c = p.get("chance_of_playing_next_round")
        status = "ok" if p["status"] == "a" else f"status {p['status']}"
        if c is not None and c < 100:
            status += f", {c} % spillesjanse"
        if p.get("news"):
            status += f": {p['news']}"
        return (f"- {p['web_name']} ({teams[p['team']]}, {POS[p['element_type']]}, "
                f"{p['now_cost'] / 10:.1f}m){extra} | xP neste {m.xp_gw(p, m.gws[0]):.1f} "
                f"±{m.sd_gw(p, m.gws[0]):.1f}, xP {H} {m.xp(p):.1f} | eid {m.own(p):.0%} | "
                f"{status} | " + m.fixtures_text(p["team"]))

    # Varsler: skader, prisendringer, spillere mange selger, blanke runder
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
        for g in m.gws[:4]:
            n = len(m.games.get((p["team"], g), []))
            if n != 1:
                alerts.append(f"- {p['web_name']}: {'ingen kamp' if n == 0 else 'dobbel runde'} i GW{g}")
    out += ["", "## Varsler"] + (alerts or ["- Ingen varsler for troppen."])

    # Kapteinsvalg for neste runde blant de 11 som starter
    cap = sorted(starters, key=lambda p: m.xp_gw(p, m.gws[0]), reverse=True)[:5]
    out += ["", f"## Kapteinskandidater GW{m.gws[0]}",
            "Høy eierandel = trygt for plasseringen (mange får de samme poengene). "
            "Lav eierandel og høy spredning = sjanse til å klatre, men også å falle."]
    for i, p in enumerate(cap, 1):
        kind = "trygg" if m.own(p) >= 0.25 else "differensial" if m.own(p) < 0.10 else "middels"
        out.append(f"{i}. {p['web_name']} ({teams[p['team']]}) xP {m.xp_gw(p, m.gws[0]):.1f} "
                   f"±{m.sd_gw(p, m.gws[0]):.1f}, eid {m.own(p):.0%} ({kind}) | "
                   + m.fixtures_text(p["team"], 1))

    # Spillere mange eier som du mangler: de koster deg plasseringer når de leverer
    missing = sorted((p for p in players.values() if p["id"] not in mine and m.own(p) >= 0.20
                      and p["status"] == "a"), key=lambda p: -m.own(p) * m.xp(p))[:6]
    out += ["", "## Mye eide spillere du ikke har",
            "Når disse får poeng, får de fleste andre det også, og du faller relativt."]
    out += [f"- {p['web_name']} ({teams[p['team']]}, {POS[p['element_type']]}, "
            f"{p['now_cost'] / 10:.1f}m) eid {m.own(p):.0%}, xP {H} {m.xp(p):.1f}"
            for p in missing] or ["- Ingen over 20 %."]

    # Differensialer: høy xP, få eier dem
    diffs = sorted((p for p in players.values() if p["id"] not in mine and m.own(p) < 0.05
                    and p["status"] == "a" and p["minutes"] >= 450), key=m.xp, reverse=True)[:6]
    out += ["", "## Differensialer (eid av under 5 %)",
            "Gir mest plassering per poeng fordi nesten ingen andre har dem."]
    out += [f"- {p['web_name']} ({teams[p['team']]}, {POS[p['element_type']]}, "
            f"{p['now_cost'] / 10:.1f}m) eid {m.own(p):.1%}, xP {H} {m.xp(p):.1f}, "
            f"±{m.sd_gw(p, m.gws[0]):.1f}" for p in diffs]

    # Kampprogram for lagene over hele horisonten
    def team_run(t, attack):
        tot = 0.0
        for i, g in enumerate(m.gws):
            for opp, home in m.games.get((t, g), []):
                hf = 1.1 if home else 0.9
                tot += DECAY ** i * ((m.dfn[opp] / m.avg_dfn * hf) if attack else (m.avg_att / m.att[opp] * hf))
        return tot
    for title, attack in (("angrep", True), ("forsvar", False)):
        ranked = sorted(teams, key=lambda t: team_run(t, attack), reverse=True)
        out += ["", f"## Beste kampprogram for {title}, GW{m.gws[0]}-GW{m.gws[-1]}",
                "Best: " + ", ".join(teams[t] for t in ranked[:5]),
                "Verst: " + ", ".join(teams[t] for t in ranked[-5:])]

    # Byttplan over flere uker: beste bytte, så beste bytte etter det, osv.
    def best_swap(current, money):
        clubs = Counter(p["team"] for p in current)
        ids = {p["id"] for p in current}
        best = None
        for old in current:
            budget = old["now_cost"] + round(money * 10)
            for p in players.values():
                if (p["element_type"] != old["element_type"] or p["id"] in ids or p["status"] != "a"
                        or p["now_cost"] > budget
                        or (p["team"] != old["team"] and clubs[p["team"]] >= 3)):
                    continue
                gain = m.xp(p) - m.xp(old)
                if best is None or gain > best[0]:
                    best = (gain, old, p)
        return best

    plan, current, money = [], list(squad), bank
    for step in range(3):
        s = best_swap(current, money)
        if not s or s[0] < 2:
            break
        gain, old, new = s
        money += (old["now_cost"] - new["now_cost"]) / 10
        current = [new if p is old else p for p in current]
        plan.append(f"{step + 1}. Ut {old['web_name']} -> inn {new['web_name']} "
                    f"({teams[new['team']]}, {new['now_cost'] / 10:.1f}m), +{gain:.1f} xP {H}, "
                    f"bank etterpå {money:.1f}m")
    out += ["", f"## Byttplan (rekkefølge, ett bytte per gratisbytte)",
            "Bytter med under 2 xP gevinst er ikke med: da er det bedre å spare byttet. "
            "Bruker dagens pris, salgsprisen din kan være lavere."] + (plan or ["- Ingen bytter verdt det nå."])

    out += ["", f"## Troppen etter GW{gw} (bank {bank:.1f}m)",
            "Bytter gjort etter forrige frist vises ikke."]
    for x in picks["picks"]:
        mark = " [K]" if x["is_captain"] else " [VK]" if x["is_vice_captain"] else ""
        if x["position"] > 11:
            mark += " [benk]"
        out.append(line(players[x["element"]], mark))

    out += ["", f"## Beste spillere per posisjon (xP {H}, ikke i troppen)"]
    for k, name in POS.items():
        pool = [p for p in players.values()
                if p["element_type"] == k and p["id"] not in mine and p["status"] == "a"]
        pool.sort(key=m.xp, reverse=True)
        out += [f"### {name}"] + [line(p) for p in pool[:6]]
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    text = build()
    with open("fpl.md", "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
