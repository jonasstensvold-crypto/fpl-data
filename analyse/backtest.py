"""Tester prognosen mot faktiske poeng: hva ville modellen visst etter runde T, og hvor godt traff den?

Bruk:  python analyse/backtest.py            (bruker mellomlagrede data i analyse/data/)
       python analyse/backtest.py --oppdater (henter alt på nytt, ca. 500 kall mot FPL)

For hvert tidspunkt T bygges spillerdata slik de så ut etter runde T, og prognosen for de
neste 5 rundene sammenlignes med faktiske poeng. Sammenligner langtidsmodellen (fpl.Model)
med form og poeng per kamp, og tester et wildcard-lag satt etter siste tidspunkt.
Kjør den etter noen runder og juster FORM_WEIGHT og CALIB i fpl.py hvis tallene flytter seg.
"""
import sys

from felles import load_base, pearson, ranks

import wildcard
from fpl import Model

H = 5
SUMS = ["minutes", "starts", "total_points", "bonus", "saves", "defensive_contribution"]
FLOATS = ["expected_goals", "expected_assists", "expected_goals_conceded"]


def snapshot(boot, fixtures, hist, T):
    """Spillerdata og kamper slik de så ut etter runde T (uten skadeinfo)."""
    els = []
    for p in boot["elements"]:
        h = [x for x in hist.get(p["id"], []) if x["round"] <= T]
        if not h:
            continue
        e = dict(p)
        for k in SUMS:
            e[k] = sum(x[k] for x in h)
        for k in FLOATS:
            e[k] = str(sum(float(x[k]) for x in h))
        apps = sum(1 for x in h if x["minutes"] > 0)
        e["points_per_game"] = str(e["total_points"] / apps if apps else 0)
        e["form"] = str(sum(x["total_points"] for x in h if x["round"] > T - 4) / 4)
        e["now_cost"] = h[-1]["value"]
        e["selected_by_percent"] = str(100 * h[-1]["selected"] / boot["total_players"])
        e.update(status="a", chance_of_playing_next_round=None, news="", can_transact=True,
                 price_change_projections=[])
        els.append(e)
    fx = [dict(f, finished=(f["event"] is not None and f["event"] <= T)) for f in fixtures]
    return dict(boot, elements=els), fx


class FormModel(Model):
    """Bare form x FPL sin vanskelighetsgrad."""
    def xp_gw(self, p, gw):
        games = self.games.get((p["team"], gw), [])
        return float(p["form"]) * sum(((6 - d) + (0.5 if home else 0)) / 3.25
                                      for d, (_, home) in zip(self.fdr.get((p["team"], gw), []), games))


class PPGModel(Model):
    def xp_gw(self, p, gw):
        return float(p["points_per_game"]) * len(self.games.get((p["team"], gw), []))


def main():
    boot, fixtures, hist = load_base("--oppdater" in sys.argv)
    played = max(x["round"] for h in hist.values() for x in h)
    cutoffs = list(range(6, played - H + 1, 2)) or [max(1, played - H)]
    actual = lambda pid, gws: sum(x["total_points"] for x in hist.get(pid, []) if x["round"] in gws)
    methods = (("Langtidsmodell", Model), ("Form x kamper", FormModel), ("Poeng per kamp", PPGModel))

    print(f"Prognose for neste {H} runder mot faktiske poeng (spillere med minst 360 minutter)\n")
    print(f"{'Tidspunkt':<16}{'Metode':<16}{'Korr.':>6}{'Rang':>6}{'Topp-8':>8}{'Prognose':>10}{'Faktisk':>9}")
    for T in cutoffs:
        b, fx = snapshot(boot, fixtures, hist, T)
        gws = list(range(T + 1, T + 1 + H))
        ps = [p for p in b["elements"] if p["minutes"] >= 360]
        act = [actual(p["id"], gws) for p in ps]
        for name, M in methods:
            m = M(b, fx, T + 1, H)
            pred = [sum(m.xp_gw(p, g) for g in gws) for p in ps]
            top = []
            for k in (1, 2, 3, 4):
                idx = sorted((i for i, p in enumerate(ps) if p["element_type"] == k), key=lambda i: -pred[i])[:8]
                top += [act[i] for i in idx]
            print(f"GW{T}->GW{T + 1}-{T + H:<6}{name:<16}{pearson(pred, act):6.2f}{pearson(ranks(pred), ranks(act)):6.2f}"
                  f"{sum(top) / len(top):8.1f}{sum(pred) / len(pred):10.1f}{sum(act) / len(act):9.1f}")
    print("\nKorr. = korrelasjon prognose/faktisk. Rang = samme på rangering. Topp-8 = faktiske poeng i snitt "
          "for de 8 beste per posisjon etter metoden. Prognose og Faktisk bør være like (kalibrering).")

    T = cutoffs[-1]
    b, fx = snapshot(boot, fixtures, hist, T)
    gws = list(range(T + 1, T + 1 + H))
    print(f"\nWildcard satt etter GW{T} med 100m, faktiske poeng GW{gws[0]}-{gws[-1]} (11 startere + kaptein):")
    for name, M in methods:
        m = M(b, fx, T + 1, H)
        best, xp, xp1, _ = wildcard.solve(m, 1000, H)
        _, _, xi, _ = best
        cap = max(xi, key=lambda p: xp1[p["id"]])
        pts = sum(actual(p["id"], gws) for p in xi) + actual(cap["id"], gws)
        print(f"  {name:<16}{pts:5d} poeng")


if __name__ == "__main__":
    main()
