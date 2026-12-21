"""Who made a film or show, and what else they made: from Wikidata (free, public, run by the Wikimedia Foundation).

Looked up by the title's IMDb number. Only the IMDb number is sent; answers are kept in memory for a day.
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request

ENDPOINT = "https://query.wikidata.org/sparql"
UA = "KHA-Infotech-Portal/1.0 (desktop app; film credits lookup)"
ROLES = [("P57", "Director"), ("P58", "Writer"), ("P162", "Producer"), ("P86", "Music"), ("P344", "Cinematography"), ("P1040", "Editor"), ("P161", "Cast")]
_cache = {}
_lock = threading.Lock()


def _sparql(q):
    url = ENDPOINT + "?" + urllib.parse.urlencode({"query": q, "format": "json"})
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/sparql-results+json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)["results"]["bindings"]


def _v(row, k):
    return (row.get(k) or {}).get("value", "")


def credits(imdb):
    imdb = (imdb or "").strip()
    if not re.fullmatch(r"tt\d{5,10}", imdb):
        raise ValueError("That isn't an IMDb title number")
    with _lock:
        hit = _cache.get(imdb)
        if hit and time.time() - hit[0] < 86400:
            return hit[1]
    vals = " ".join(f'(wdt:{p} "{n}")' for p, n in ROLES)
    rows = _sparql(f'''SELECT ?role ?person ?personLabel WHERE {{
      ?film wdt:P345 "{imdb}" . VALUES (?prop ?role) {{ {vals} }} ?film ?prop ?person .
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }} }} LIMIT 400''')
    people, seen = [], set()
    order = {n: i for i, (_, n) in enumerate(ROLES)}
    for r in rows:
        pid = _v(r, "person").rsplit("/", 1)[-1]
        key = (pid, _v(r, "role"))
        name = _v(r, "personLabel")
        if key in seen or not re.fullmatch(r"Q\d+", pid) or re.fullmatch(r"Q\d+", name):
            continue
        seen.add(key)
        people.append({"id": pid, "name": name, "role": _v(r, "role")})
    people.sort(key=lambda p: order.get(p["role"], 99))
    cast = [p for p in people if p["role"] == "Cast"][:12]
    crew = [p for p in people if p["role"] != "Cast"][:16]
    # more from the people who made it (directors first, then writers and producers)
    makers = []
    for p in crew:
        if p["role"] in ("Director", "Writer", "Producer") and p["id"] not in makers:
            makers.append(p["id"])
    makers = makers[:5]
    more = {}
    if makers:
        ids = " ".join("wd:" + m for m in makers)
        rows = _sparql(f'''SELECT ?person ?imdb ?filmLabel (MIN(?date) AS ?d) (SAMPLE(?ser) AS ?s) WHERE {{
          VALUES ?person {{ {ids} }} VALUES ?prop {{ wdt:P57 wdt:P58 wdt:P162 }} ?film ?prop ?person ; wdt:P345 ?imdb .
          FILTER(STRSTARTS(?imdb, "tt") && ?imdb != "{imdb}")
          ?film rdfs:label ?filmLabel . FILTER(LANG(?filmLabel) = "en")
          OPTIONAL {{ ?film wdt:P577 ?date }} OPTIONAL {{ ?film wdt:P31 wd:Q5398426 . BIND(1 AS ?ser) }} }}
          GROUP BY ?person ?imdb ?filmLabel LIMIT 600''')
        for r in rows:
            pid = _v(r, "person").rsplit("/", 1)[-1]
            t = _v(r, "imdb")
            name = _v(r, "filmLabel")
            if not re.fullmatch(r"tt\d{5,10}", t) or re.fullmatch(r"Q\d+", name):
                continue
            lst = more.setdefault(pid, {})
            if t not in lst:
                lst[t] = {"imdb": t, "name": name, "year": _v(r, "d")[:4], "type": "series" if _v(r, "s") else "movie"}
        more = {k: sorted(v.values(), key=lambda f: f["year"] or "0", reverse=True)[:40] for k, v in more.items()}
    out = {"imdb": imdb, "crew": crew, "cast": cast, "more": more, "source": "Wikidata"}
    with _lock:
        _cache[imdb] = (time.time(), out)
        if len(_cache) > 300:
            _cache.pop(next(iter(_cache)))
    return out
