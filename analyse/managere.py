"""Hva skiller gode managere fra resten, og lønner differensialer seg?

Bruk:  python analyse/managere.py               (mellomlagret utvalg i analyse/data/)
       python analyse/managere.py --oppdater    (nytt utvalg: ca. 15 000 kall, 5-10 minutter)
       python analyse/managere.py --runde 8     (mål eierandel etter GW8 i stedet for GW5)

1. Trekker et tilfeldig utvalg managere og deler dem i femtedeler etter hvor mye malspillere
   startelleveren hadde etter --runde. Sammenligner poengene etterpå, justert for poengene før.
2. Sammenligner topp 1000 med aktive managere i utvalget: hits, kaptein, lagverdi, benk og chips.
Topp 1000 er valgt ut etter resultatet, så noe av forskjellen er flaks.
"""
import math
import random
import sys
from collections import Counter

from felles import cached, fetch, load_base, parallel

SAMPLE = 2600
SNAP = int(sys.argv[sys.argv.index("--runde") + 1]) if "--runde" in sys.argv else 5


def manager(eid, gws):
    h = fetch(f"entry/{eid}/history/")
    if not h or not h.get("current") or h["current"][0]["event"] != 1:
        return None
    out = {"id": eid, "history": h["current"], "chips": h["chips"], "picks": {}}
    for gw in gws:
        p = fetch(f"entry/{eid}/event/{gw}/picks/")
        if p:
            out["picks"][str(gw)] = [(x["element"], x["position"], x["multiplier"]) for x in p["picks"]]
    return out


def collect(boot, last):
    gws = sorted({SNAP, last - 2, last - 1, last})
    random.seed(42)
    ids = random.sample(range(1, boot["total_players"] + 1), SAMPLE)
    top = []
    for page in range(1, 21):
        s = fetch(f"leagues-classic/314/standings/?page_standings={page}")
        top += [r["entry"] for r in s["standings"]["results"]]
    rnd = [m for m in parallel(lambda e: manager(e, gws), ids, 8) if m]
    tp = [m for m in parallel(lambda e: manager(e, gws), top, 8) if m]
    return {"random": rnd, "top": tp, "last": last}


def net(m, a, b):
    return sum(h["points"] - h["event_transfers_cost"] for h in m["history"] if a <= h["event"] <= b)


def ols(X, y):
    """Minste kvadraters metode med standardfeil, uten numpy."""
    k = len(X[0])
    A = [[sum(r[i] * r[j] for r in X) for j in range(k)] for i in range(k)]
    inv = [[float(i == j) for j in range(k)] for i in range(k)]
    for i in range(k):
        p = max(range(i, k), key=lambda r: abs(A[r][i]))
        A[i], A[p], inv[i], inv[p] = A[p], A[i], inv[p], inv[i]
        d = A[i][i]
        A[i] = [v / d for v in A[i]]
        inv[i] = [v / d for v in inv[i]]
        for r in range(k):
            if r != i:
                f = A[r][i]
                A[r] = [a - f * b for a, b in zip(A[r], A[i])]
                inv[r] = [a - f * b for a, b in zip(inv[r], inv[i])]
    beta = [sum(inv[i][j] * sum(r[j] * t for r, t in zip(X, y)) for j in range(k)) for i in range(k)]
    res = [t - sum(b * v for b, v in zip(beta, r)) for r, t in zip(X, y)]
    s2 = sum(e * e for e in res) / (len(y) - k)
    return beta, [math.sqrt(s2 * inv[i][i]) for i in range(k)]


def main():
    boot, _, hist = load_base("--oppdater" in sys.argv)
    last = max(e["id"] for e in boot["events"] if e["finished"])
    D = cached(f"managere_gw{SNAP}", lambda: collect(boot, last), "--oppdater" in sys.argv)
    last = D["last"]
    R = [m for m in D["random"] if str(SNAP) in m["picks"] and len(m["history"]) >= last]
    own = Counter(pid for m in R for pid, _, _ in m["picks"][str(SNAP)])
    own = {k: v / len(R) for k, v in own.items()}
    diff = lambda m: sum(own.get(p, 0) for p, pos, _ in m["picks"][str(SNAP)] if pos <= 11) / 11
    active = [m for m in R if sum(h["event_transfers"] for h in m["history"] if h["event"] > SNAP) > 0]

    for label, ms in (("Alle i utvalget", R), ("Aktive (byttet etter GW%d)" % SNAP, active)):
        rows = sorted((diff(m), net(m, 1, SNAP), net(m, SNAP + 1, last)) for m in ms)
        q = len(rows) // 5
        print(f"\n{label}: {len(rows)} managere, femtedeler etter eierandel i startelleveren GW{SNAP}")
        print(f"{'Gruppe':<20}{'Eierandel':>10}{f'GW1-{SNAP}':>9}{f'GW{SNAP + 1}-{last}':>10}{'Spredning':>11}")
        for i, name in enumerate(["Mest differensial", "2", "3", "4", "Mest mal"]):
            g = rows[i * q:(i + 1) * q] if i < 4 else rows[4 * q:]
            v = [x[2] for x in g]
            mu = sum(v) / len(v)
            sd = math.sqrt(sum((x - mu) ** 2 for x in v) / (len(v) - 1))
            print(f"{name:<20}{sum(x[0] for x in g) / len(g):10.0%}{sum(x[1] for x in g) / len(g):9.1f}{mu:10.1f}{sd:11.1f}")
        beta, se = ols([(1, x[0], x[1]) for x in rows], [x[2] for x in rows])
        print(f"Justert for poeng GW1-{SNAP}: +10 prosentpoeng eierandel = {beta[1] / 10:+.1f} poeng "
              f"GW{SNAP + 1}-{last} (±{1.96 * se[1] / 10:.1f}, 95 %)")

    pts = lambda pid, gw: sum(x["total_points"] for x in hist.get(pid, []) if x["round"] == gw)

    def profile(ms, name):
        n = len(ms)
        avg = lambda f: sum(f(m) for m in ms) / n
        caps, capbest = [], []
        for m in ms:
            for gw in (last - 2, last - 1, last):
                pk = m["picks"].get(str(gw))
                c = next((p for p, _, mu in pk if mu >= 2), None) if pk else None
                if c is None:
                    continue
                caps.append(pts(c, gw))
                capbest.append(pts(c, gw) >= max(pts(p, gw) for p, pos, _ in pk if pos <= 11))
        chips = {}
        for m in ms:
            for c in m["chips"]:
                chips.setdefault(c["name"], []).append(c["event"])
        print(f"\n{name} ({n}): poeng GW1-{last} {avg(lambda m: net(m, 1, last)):.0f}, "
              f"bytter {avg(lambda m: sum(h['event_transfers'] for h in m['history'])):.1f}, "
              f"hits {avg(lambda m: sum(h['event_transfers_cost'] for h in m['history']) / 4):.1f}, "
              f"benkpoeng {avg(lambda m: sum(h['points_on_bench'] for h in m['history'])):.0f}, "
              f"lagverdi {avg(lambda m: m['history'][-1]['value'] / 10):.1f}m")
        if caps:
            print(f"  kaptein GW{last - 2}-{last}: {sum(caps) / len(caps):.1f} poeng i snitt, "
                  f"beste i startelleveren {sum(capbest) / len(capbest):.0%} av gangene")
        print("  chips: " + ", ".join(f"{k} {len(v) / n:.0%} (snitt GW{sum(v) / len(v):.0f})"
                                     for k, v in sorted(chips.items())))

    profile(active, "Aktive i utvalget")
    profile([m for m in D["top"] if len(m["history"]) >= last], "Topp 1000 nå")


if __name__ == "__main__":
    main()
