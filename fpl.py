"""Lager fpl.md: varsler, langtidsplan, kapteinsvalg og bytteforslag for FPL-laget ditt.

Modellen regner forventede poeng (xP) per spiller per runde ut fra sesongtall,
ikke kortsiktig form:
- forventede mål og målgivende per 90 (xG/xA), krympet mot snittet ved få minutter
- hvor ofte spilleren starter
- lagstyrke i angrep og forsvar, regnet ut fra xG for og mot hele sesongen
- clean sheet-sjanse, baklengsmål, redninger, bonus og defensive bidrag
Runder lenger frem teller mindre (DECAY per runde).

Til slutt blandes modellen med form (FORM_WEIGHT) og kalibreres (CALIB). Testet mot
GW6-15 2026/27: 75 % modell + 25 % form traff best, og modellen alene spådde ca. 10 % for høyt.
"""
import itertools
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
# Modellens spredning var ca. 35 % for lav mot faktiske poeng per kamp (sjekket GW1-15 2026/27),
# fordi den ikke fanger usikkerheten i selve xG-tallene. Derfor skaleres den opp.
SD_SCALE = 1.35
FORM_WEIGHT = 0.25   # andel kortsiktig form i prognosen (momentum)
CALIB = 0.88         # modellen spådde ca. 13 % for høyt i testen (GW6-15), justeres ned
# Korrelasjon i poeng mellom lagkamerater i samme runde (målt GW1-15 2026/27, 8 900 par):
# keeper/forsvar svinger sterkt sammen (clean sheets), angrep mye mindre.
RHO = {"DD": 0.60, "AA": 0.14, "DA": 0.12}
SHRINK = 900        # minutter før egne tall veier like mye som posisjonssnittet

SAFE_CAPTAIN = 0.5   # xP du gir fra deg for en kaptein over 50 % eier (0 = bare xP teller)
LINEUP_FORMATIONS = [(3, 4, 3), (3, 5, 2), (4, 4, 2), (4, 3, 3), (4, 5, 1), (5, 3, 2), (5, 4, 1)]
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
        self.fdr = {}   # FPL sin vanskelighetsgrad 1-5, i samme rekkefølge som games
        for f in fixtures:
            if f["finished"]:
                self.played[f["team_h"]] += 1
                self.played[f["team_a"]] += 1
            elif f["event"] in self.gws:
                self.games.setdefault((f["team_h"], f["event"]), []).append((f["team_a"], True))
                self.games.setdefault((f["team_a"], f["event"]), []).append((f["team_h"], False))
                self.fdr.setdefault((f["team_h"], f["event"]), []).append(f["team_h_difficulty"])
                self.fdr.setdefault((f["team_a"], f["event"]), []).append(f["team_a_difficulty"])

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

    def _rel_base(self):
        """Forhåndsregning for rel_sd: alle spillere med eierandel, ingen i ditt lag."""
        if hasattr(self, "_rb"):
            return self._rb
        sd = {pid: sum(self.sd_gw(p, g) for g in self.gws) / len(self.gws)
              for pid, p in self.players.items() if p["minutes"] > 0 or self.own(p) > 0.01}
        diag, clubs = 0.0, {}
        for pid, s in sd.items():
            p = self.players[pid]
            a = -self.own(p)
            g = "D" if p["element_type"] <= 2 else "A"
            c = clubs.setdefault(p["team"], {"D": 0.0, "A": 0.0, "qD": 0.0, "qA": 0.0})
            c[g] += a * s
            c["q" + g] += (a * s) ** 2
            diag += (a * s) ** 2
        self._rb = (sd, diag, clubs)
        return self._rb

    @staticmethod
    def _club_cov(c):
        return (RHO["DD"] * (c["D"] ** 2 - c["qD"]) + RHO["AA"] * (c["A"] ** 2 - c["qA"])
                + 2 * RHO["DA"] * c["D"] * c["A"])

    def rel_sd(self, team):
        """Relativ spredning per runde mot alle andre managere, med korrelasjon mellom lagkamerater.

        Poengene dine minus snittmanagerens = sum over alle spillere av (eier du - eierandel) x poeng.
        Spillere fra samme lag svinger sammen (RHO), så tre fra samme lag er mer risiko enn tre fra ulike.
        """
        sd, diag, clubs = self._rel_base()
        total_cov = sum(self._club_cov(c) for c in clubs.values())
        touched = {}
        for p in team:
            s = sd.get(p["id"], 0.0)
            o = self.own(p)
            g = "D" if p["element_type"] <= 2 else "A"
            c = touched.setdefault(p["team"], dict(clubs.get(p["team"], {"D": 0.0, "A": 0.0, "qD": 0.0, "qA": 0.0})))
            c[g] += s                                    # a går fra -eierandel til 1 - eierandel
            c["q" + g] += ((1 - o) ** 2 - o ** 2) * s * s
            diag += ((1 - o) ** 2 - o ** 2) * s * s
        for t, c in touched.items():
            total_cov += self._club_cov(c) - self._club_cov(clubs.get(t, {"D": 0, "A": 0, "qD": 0, "qA": 0}))
        return math.sqrt(max(diag + total_cov, 0.0))

    def xp_gw(self, p, gw):
        key = (p["id"], gw)
        if key not in self._cache:
            i = self.gws.index(gw)
            games = self.games.get((p["team"], gw), [])
            model = sum(self.xp_game(p, opp, home) for opp, home in games)
            # Form per kamp, justert for FPL sin vanskelighetsgrad (snitt rundt 1)
            form = float(p["form"]) * sum(((6 - d) + (0.5 if home else 0)) / 3.25
                                          for d, (_, home) in zip(self.fdr.get((p["team"], gw), []), games))
            self._cache[key] = CALIB * self.availability(p, i) * (
                (1 - FORM_WEIGHT) * model + FORM_WEIGHT * form)
        return self._cache[key]

    def xp(self, p, gws=None):
        """Vektet sum av xP over horisonten (nære runder teller mest)."""
        gws = gws or self.gws
        return sum(DECAY ** i * self.xp_gw(p, gw) for i, gw in enumerate(gws))

    def best_lineup(self, squad, gw, safe=SAFE_CAPTAIN):
        """Beste lovlige startellever for én runde: 1 keeper, minst 3 forsvarere,
        2 midtbanespillere og 1 spiss. Gir (startellever, benk i bytterekkefølge, kaptein, visekaptein)."""
        x = lambda p: self.xp_gw(p, gw)
        by = {k: sorted((p for p in squad if p["element_type"] == k), key=x, reverse=True) for k in POS}
        best = None
        for d, mid, f in LINEUP_FORMATIONS:
            if len(by[2]) < d or len(by[3]) < mid or len(by[4]) < f or not by[1]:
                continue
            xi = by[1][:1] + by[2][:d] + by[3][:mid] + by[4][:f]
            v = sum(x(p) for p in xi)
            if best is None or v > best[0]:
                best = (v, xi)
        xi = best[1]
        rest = [p for p in squad if p not in xi]
        # FPL: reservekeeper har egen plass, utespillerne byttes inn i rekkefølge
        bench = ([p for p in rest if p["element_type"] == 1]
                 + sorted((p for p in rest if p["element_type"] != 1), key=x, reverse=True))
        ranked = sorted(xi, key=x, reverse=True)
        # Trygt kapteinsvalg: en spiller over halvparten eier, innenfor `safe` xP fra toppen,
        # foretrekkes. Står du uten ham som kaptein, taper du mye plassering når han leverer.
        template = [p for p in ranked if self.own(p) >= 0.5 and x(p) >= x(ranked[0]) - safe]
        cap = template[0] if template else ranked[0]
        vice = next(p for p in ranked if p is not cap)
        return xi, bench, cap, vice

    def fixtures_text(self, team, n=4):
        out = []
        for gw in self.gws[:n]:
            g = self.games.get((team, gw), [])
            out += [f"GW{gw} {self.teams[o]} ({'H' if h else 'B'})" for o, h in g] or [f"GW{gw} blank"]
        return "; ".join(out)


FREE_MIN = 2   # minste gevinst (xP over horisonten) for å bruke et gratisbytte
HIT_MIN = 6    # minste gevinst for å ta en hit på -4: klart over 4 for å tåle usikkerheten
MAX_FT = 5


def free_transfers(history, next_gw):
    """Anslår gratisbytter til neste runde ut fra byttehistorikken.

    Regler som 2025/26: 1 nytt bytte per runde, maks 5 spart, wildcard og free hit
    bruker ingen gratisbytter. Ekstra bytter FPL deler ut (f.eks. under AFCON) er ikke med.
    """
    chips = {c["event"]: c["name"] for c in history.get("chips", [])}
    ft = 1
    for h in history["current"]:
        e = h["event"]
        if e < 2 or e >= next_gw:
            continue
        if chips.get(e) not in ("wildcard", "freehit"):
            paid = h["event_transfers_cost"] // 4
            ft = max(0, ft - (h["event_transfers"] - paid))
        ft = min(MAX_FT, ft + 1)
    return ft


def price_note(p):
    """FPL sin egen prisprognose: når spilleren ventes å stige eller falle 0,1m."""
    for proj in p.get("price_change_projections") or []:
        pct = float(proj["projected_percent"])
        if abs(pct) >= 100:
            when = "i natt" if proj["offset"] == 0 else f"om ca. {proj['offset']} døgn"
            return f" | ventes å {'stige' if pct > 0 else 'falle'} {when}"
    return ""




def lineup_text(m, squad, gw, teams, chip=None):
    """Startellever, kaptein og benk for én runde som tekstlinjer."""
    xi, bench, cap, vice = m.best_lineup(squad, gw)
    x = lambda p: m.xp_gw(p, gw)
    form = "-".join(str(sum(1 for p in xi if p["element_type"] == k)) for k in (2, 3, 4))
    mult = 3 if chip == "3xc" else 2
    total = sum(x(p) for p in xi) + (mult - 1) * x(cap) + (sum(x(p) for p in bench) if chip == "bboost" else 0)
    head = f"GW{gw} ({form}), xP {total:.1f}"
    if chip == "bboost":
        head += ", bench boost: benken teller også"
    if chip == "3xc":
        head += f", triple captain på {cap['web_name']}"
    lines = [head,
             "  Start: " + ", ".join(
                 f"{p['web_name']}{' (K)' if p is cap else ' (VK)' if p is vice else ''} {x(p):.1f}" for p in
                 sorted(xi, key=lambda p: (p["element_type"], -x(p)))),
             "  Benk: " + ", ".join(
                 [f"{p['web_name']} (keeper) {x(p):.1f}" for p in bench if p["element_type"] == 1]
                 + [f"{i}. {p['web_name']} {x(p):.1f}" for i, p in
                    enumerate((p for p in bench if p["element_type"] != 1), 1)])]
    return lines


CHIP_NAMES = {"wildcard": "Wildcard", "freehit": "Free hit", "bboost": "Bench boost",
              "3xc": "Triple captain"}


def chip_plan(m, boot, used, picks, next_gw):
    """Hvilke chips som er igjen i denne halvdelen, og beste runde for hver.

    Topp 1000 bruker nesten alle chips (93-98 %), så ubrukte chips er tapte poeng.
    Bare én chip per runde: planen fordeler dem på ulike runder.
    """
    halves = [c for c in boot.get("chips", []) if c["start_event"] <= next_gw <= c["stop_event"]]
    left = [c for c in halves if not any(u["name"] == c["name"] and c["start_event"] <= u["event"]
                                         <= c["stop_event"] for u in used)]
    out = ["## Chips"]
    if not left:
        return out + ["- Ingen chips igjen i denne halvdelen av sesongen."]
    stop = min(c["stop_event"] for c in left)
    rounds = [g for g in m.gws if g <= stop]
    players = [m.players[x["element"]] for x in sorted(picks["picks"], key=lambda x: x["position"])]
    xi, bench = players[:11], players[11:]

    def gain(name, g):
        if name == "3xc":
            return max(m.xp_gw(p, g) for p in xi)           # kapteinen får 3x i stedet for 2x
        if name == "bboost":
            return sum(m.xp_gw(p, g) for p in bench)
        return 0.5 * (stop - g)                              # wildcard/free hit: tidlig gir mest igjen

    names = [c["name"] for c in left]
    best = None
    if len(names) <= len(rounds):
        for gs in itertools.permutations(rounds, len(names)):
            total = sum(gain(n, g) for n, g in zip(names, gs))
            if best is None or total > best[0]:
                best = (total, dict(zip(names, gs)))
    out.append(f"Igjen før fristen i GW{stop}: " + ", ".join(CHIP_NAMES.get(n, n) for n in names)
               + f". {len(rounds)} runder igjen, maks én chip per runde.")
    if best is None:
        return out + [f"- Du har flere chips enn runder igjen, noen går tapt. Bruk én hver runde fra GW{rounds[0]}."]
    for n, g in sorted(best[1].items(), key=lambda t: t[1]):
        if n == "3xc":
            cap = max(xi, key=lambda p: m.xp_gw(p, g))
            why = f"{cap['web_name']} som kaptein, xP {m.xp_gw(cap, g):.1f}"
        elif n == "bboost":
            why = f"benken din har xP {gain(n, g):.1f} den runden"
        elif n == "wildcard":
            why = "tidlig gir nytt lag flest runder. Bygg benken for bench boost etterpå: " \
                  "python wildcard.py --benkboost <runde>"
        else:
            why = "best til en runde med mange blanke eller doble kamper"
        out.append(f"- GW{g}: {CHIP_NAMES.get(n, n)} ({why})")
    out.append("Planen gjelder dagens tropp. Endrer du laget, endrer beste runde seg.")
    return out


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
        note = price_note(p)
        if note:
            alerts.append(f"- {p['web_name']} ({p['now_cost'] / 10:.1f}m){note}")
        for g in m.gws[:4]:
            n = len(m.games.get((p["team"], g), []))
            if n != 1:
                alerts.append(f"- {p['web_name']}: {'ingen kamp' if n == 0 else 'dobbel runde'} i GW{g}")
    out += ["", "## Varsler"] + (alerts or ["- Ingen varsler for troppen."])
    history = get(f"entry/{team_id}/history/")
    out += [""] + chip_plan(m, boot, history["chips"], picks, nxt["id"])

    # Lagverdi: kjøp før prisøkning. Topp 1000 hadde over 3m mer i lagverdi enn snittet.
    risers = sorted((p for p in players.values() if p["id"] not in mine and p["status"] == "a"
                     and "stige" in price_note(p)), key=m.xp, reverse=True)[:6]
    out += ["", "## Prisøkninger på vei (spillere du ikke har)",
            "FPL sin egen prognose. Skal du kjøpe en av disse uansett, gjør det før økningen: "
            "da øker lagverdien din."]
    out += [f"- {p['web_name']} ({teams[p['team']]}, {POS[p['element_type']]}, {p['now_cost'] / 10:.1f}m), "
            f"xP {H} {m.xp(p):.1f}{price_note(p)}" for p in risers] or ["- Ingen ventede prisøkninger."]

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

    out += ["", "## Beste lag neste runde (din tropp)",
            f"Ut fra xP for GW{m.gws[0]}. Kapteinen er den mest eide spilleren hvis han er innen "
            f"{SAFE_CAPTAIN} xP fra toppen (trygt valg), ellers den med høyest xP."]
    out += lineup_text(m, squad, m.gws[0], teams)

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

    # Gratisbytter først. Hits (-4) bare når gevinsten er klart over 4 poeng:
    # topp 1000 tok i snitt 0,1 hits på 15 runder, vanlige aktive managere 3,4.
    ft = free_transfers(history, nxt["id"])
    plan, current, money = [], list(squad), bank
    for step in range(5):
        s = best_swap(current, money)
        free = step < ft
        if not s or s[0] < (FREE_MIN if free else HIT_MIN):
            break
        gain, old, new = s
        money += (old["now_cost"] - new["now_cost"]) / 10
        current = [new if p is old else p for p in current]
        plan.append(f"{step + 1}. {'Gratis' if free else 'Hit -4'}: ut {old['web_name']} -> inn {new['web_name']} "
                    f"({teams[new['team']]}, {new['now_cost'] / 10:.1f}m), +{gain:.1f} xP {H}"
                    f"{', netto +%.1f etter hit' % (gain - 4) if not free else ''}, bank etterpå {money:.1f}m"
                    + price_note(new))
    rest = ft - sum(1 for x in plan if "Gratis" in x)
    out += ["", f"## Byttplan (anslått {ft} gratisbytte{'r' if ft != 1 else ''} til GW{nxt['id']})",
            f"Gratisbytter brukes når gevinsten er minst {FREE_MIN} xP, hits bare ved minst {HIT_MIN} xP. "
            "Gratisbytter som ikke brukes, spares (maks 5). Antall gratisbytter er regnet ut fra "
            "historikken din og kan avvike, sjekk på FPL-siden. "
            "Bruker dagens pris, salgsprisen din kan være lavere."] + (plan or ["- Ingen bytter verdt det nå."])
    if rest > 0 and plan:
        out.append(f"- Spar de {rest} siste gratisbyttene.")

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
