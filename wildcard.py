"""Foreslår et helt nytt lag (wildcard eller free hit) med langtidsmodellen i fpl.py.

Bruk:  python wildcard.py            (budsjett = lagverdien din minus 0.2m)
       python wildcard.py 101.5      (eget budsjett i millioner)
       python wildcard.py --runder 1 (free hit: bare neste runde teller)
       python wildcard.py --profil trygg     (mange eier dem, lite svingninger: beskytter plasseringen)
       python wildcard.py --profil offensiv  (få eier dem, store svingninger: sjanse til å klatre)
Standard er --profil balansert, som bare ser på forventede poeng.
"""
import itertools
import sys
from collections import Counter

from fpl import POS, TEAM_ID, Model, get

FORMATIONS = [(3, 4, 3), (3, 5, 2), (4, 4, 2), (4, 3, 3), (4, 5, 1), (5, 3, 2), (5, 4, 1)]
SQUAD = {1: 2, 2: 5, 3: 5, 4: 3}
BENCH_WEIGHT = 0.1   # benken teller litt, den kommer inn ved skader og blanke runder
# Hvor mye risiko teller: + søker svingninger og lav eierandel, - unngår dem
PROFILES = {"trygg": -0.3, "balansert": 0.0, "offensiv": 0.3}


def solve(m, budget, horizon, risk=0.0):
    gws = m.gws[:horizon]
    weight = sum(0.9 ** i for i in range(len(gws)))
    # Relativ risiko: svingninger du ikke deler med andre (1 - eierandel), i xP-enheter
    rel = {p["id"]: weight * (1 - m.own(p)) * sum(m.sd_gw(p, g) for g in gws) / len(gws)
           for p in m.players.values()}
    xp = {p["id"]: m.xp(p, gws) + risk * rel[p["id"]] for p in m.players.values()}
    true_xp = {p["id"]: m.xp(p, gws) for p in m.players.values()}
    xp1 = {p["id"]: m.xp_gw(p, gws[0]) for p in m.players.values()}
    usable = [p for p in m.players.values() if p["status"] in ("a", "d") and p["can_transact"]]
    by_pos = {k: sorted((p for p in usable if p["element_type"] == k), key=lambda p: -xp[p["id"]])
              for k in POS}
    cand = {k: v[:40] for k, v in by_pos.items()}

    def value(xi, bench):
        return (sum(xp[p["id"]] for p in xi) + max(xp1[p["id"]] for p in xi)
                + BENCH_WEIGHT * sum(xp[p["id"]] for p in bench))

    def valid(team):
        return (sum(p["now_cost"] for p in team) <= budget
                and len({p["id"] for p in team}) == len(team)
                and max(Counter(p["team"] for p in team).values()) <= 3)

    best = None
    for d, mid, f in FORMATIONS:
        need = {1: 1, 2: d, 3: mid, 4: f}
        # Benk: billigste spillere som faktisk spiller litt
        bench = []
        for k in POS:
            pool = sorted((p for p in by_pos[k] if p["status"] == "a" and p["minutes"] > 0),
                          key=lambda p: (p["now_cost"], -xp[p["id"]]))
            bench += pool[:SQUAD[k] - need[k]]
        xi = [p for k in POS for p in cand[k][:need[k]]]

        # Gjør laget lovlig: bytt til billigere der det koster minst xP per million
        while not valid(xi + bench):
            move = None
            for i, p in enumerate(xi):
                for q in by_pos[p["element_type"]]:
                    if q["now_cost"] >= p["now_cost"] or q in xi or q in bench:
                        continue
                    t = xi[:i] + [q] + xi[i + 1:]
                    over = max(Counter(x["team"] for x in xi + bench).values()) > 3
                    if not over and max(Counter(x["team"] for x in t + bench).values()) > 3:
                        continue
                    loss = (xp[p["id"]] - xp[q["id"]]) / (p["now_cost"] - q["now_cost"])
                    if move is None or loss < move[0]:
                        move = (loss, i, q)
            if move is None:
                break
            xi[move[1]] = move[2]
        if not valid(xi + bench):
            continue

        # Forbedre med enkelt- og dobbeltbytter til ingenting blir bedre
        cur = value(xi, bench)
        improved = True
        while improved:
            improved = False
            for i in range(11):
                for q in cand[xi[i]["element_type"]]:
                    t = xi[:i] + [q] + xi[i + 1:]
                    if valid(t + bench) and value(t, bench) > cur + 1e-9:
                        xi, cur, improved = t, value(t, bench), True
            if improved:
                continue
            for i, j in itertools.combinations(range(11), 2):
                for q in cand[xi[i]["element_type"]][:25]:
                    for r in cand[xi[j]["element_type"]][:25]:
                        if q in xi or r in xi or q is r:
                            continue
                        t = list(xi)
                        t[i], t[j] = q, r
                        if value(t, bench) > cur + 1e-9 and valid(t + bench):
                            xi, cur, improved = t, value(t, bench), True
                            break
                    if improved:
                        break
                if improved:
                    break

        # Bruk penger som er igjen på en benk som spiller fast
        for _ in range(8):
            left = budget - sum(p["now_cost"] for p in xi + bench)
            move = None
            for i, p in enumerate(bench):
                for q in by_pos[p["element_type"]]:
                    if q in xi or q in bench or q["now_cost"] - p["now_cost"] > left:
                        continue
                    t = bench[:i] + [q] + bench[i + 1:]
                    gain = xp[q["id"]] - xp[p["id"]]
                    if gain > 0 and valid(xi + t) and (move is None or gain > move[0]):
                        move = (gain, i, q)
            if not move:
                break
            bench[move[1]] = move[2]

        v = value(xi, bench)
        if best is None or v > best[0]:
            best = (v, (d, mid, f), xi, bench)
    return best, true_xp, xp1, gws


def main():
    args = sys.argv[1:]
    horizon = None
    profile = "balansert"
    if "--profil" in args:
        i = args.index("--profil")
        profile = args[i + 1]
        del args[i:i + 2]
        if profile not in PROFILES:
            sys.exit(f"Ukjent profil {profile}, bruk {', '.join(PROFILES)}")
    if "--runder" in args:
        i = args.index("--runder")
        horizon = int(args[i + 1])
        del args[i:i + 2]
    boot = get("bootstrap-static/")
    nxt = next(e for e in boot["events"] if e["is_next"])
    cur = next(e for e in boot["events"] if e["is_current"])
    if args:
        budget = round(float(args[0]) * 10)
    else:
        budget = get(f"entry/{TEAM_ID}/event/{cur['id']}/picks/")["entry_history"]["value"] - 2
    m = Model(boot, get("fixtures/"), nxt["id"])
    best, xp, xp1, gws = solve(m, budget, horizon or len(m.gws), PROFILES[profile])
    if not best:
        print("Fant ikke noe lovlig lag innenfor budsjettet.")
        return
    _, form, xi, bench = best
    t = m.teams
    order = sorted(xi, key=lambda p: -xp1[p["id"]])
    cost = sum(p["now_cost"] for p in xi + bench)
    print(f"Wildcard ({profile}) for GW{gws[0]}-GW{gws[-1]}: formasjon {'-'.join(map(str, form))}, "
          f"pris {cost / 10:.1f}m av {budget / 10:.1f}m (bank {(budget - cost) / 10:.1f}m)")
    print(f"Kaptein: {order[0]['web_name']}, visekaptein: {order[1]['web_name']}")
    print(f"Startelleveren: xP {sum(xp[p['id']] for p in xi):.1f}, "
          f"snitt eierandel {sum(m.own(p) for p in xi) / 11:.0%}\n")
    print(f"| Pos | Spiller | Klubb | Pris | xP neste | ± | Eid | xP {len(gws)} | Kamper |")
    print("|---|---|---|---|---|---|---|---|---|")
    for p in sorted(xi, key=lambda p: (p["element_type"], -xp[p["id"]])) + bench:
        mark = " (benk)" if p in bench else ""
        print(f"| {POS[p['element_type']]} | {p['web_name']}{mark} | {t[p['team']]} | "
              f"{p['now_cost'] / 10:.1f} | {xp1[p['id']]:.1f} | {m.sd_gw(p, gws[0]):.1f} | "
              f"{m.own(p):.0%} | {xp[p['id']]:.1f} | "
              f"{m.fixtures_text(p['team'], 4)} |")


if __name__ == "__main__":
    main()
