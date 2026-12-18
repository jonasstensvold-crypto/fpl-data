"""Felles for analysene: henting fra FPL-API-et med mellomlagring i analyse/data/."""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DATA = os.path.join(ROOT, "analyse", "data")
os.makedirs(DATA, exist_ok=True)


def fetch(path):
    """Henter fra FPL-API-et. None ved 404, tre forsøk ellers."""
    for t in range(3):
        try:
            req = urllib.request.Request("https://fantasy.premierleague.com/api/" + path,
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(2 + 3 * t)
        except Exception:
            time.sleep(2 + 3 * t)
    return None


def cached(name, make, refresh=False):
    """Leser analyse/data/<name>.json, eller lager og lagrer den med make()."""
    path = os.path.join(DATA, name + ".json")
    if os.path.exists(path) and not refresh:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    data = make()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return data


def parallel(fn, items, workers=6):
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(fn, items))


def load_base(refresh=False):
    boot = cached("bootstrap", lambda: fetch("bootstrap-static/"), refresh)
    fixtures = cached("fixtures", lambda: fetch("fixtures/"), refresh)

    def histories():
        ids = [p["id"] for p in boot["elements"] if p["minutes"] > 0]
        res = parallel(lambda pid: (pid, (fetch(f"element-summary/{pid}/") or {}).get("history", [])), ids)
        return {str(k): v for k, v in res}

    hist = {int(k): v for k, v in cached("historikk", histories, refresh).items()}
    return boot, fixtures, hist


def pearson(a, b):
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    c = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    d = (sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) ** 0.5
    return c / d if d else 0.0


def ranks(a):
    order = sorted(range(len(a)), key=lambda i: a[i])
    r = [0] * len(a)
    for k, i in enumerate(order):
        r[i] = k
    return r
