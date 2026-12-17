"""Ask: "I want to watch a hectic 90s horror movie" -> a wall of films or shows to play.

Works with no keys: the request is read here (genre, decade, film or series, mood) and matched against Cinemeta's
open catalogs. With your own Anthropic API key in keys.env (ANTHROPIC_API_KEY), Claude reads the request and
picks the titles instead, and the same catalogs supply posters and the IDs the portal plays from.
Only the words you type are sent to Claude, and only when that key is set."""
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = "https://v3-cinemeta.strem.io"
UA = "KHA-INFOTECH-PORTAL"
MODEL = "claude-opus-5-5"
GENRES = ["Action", "Adventure", "Animation", "Biography", "Comedy", "Crime", "Documentary", "Drama", "Family", "Fantasy",
          "History", "Horror", "Mystery", "Romance", "Sci-Fi", "Sport", "Thriller", "War", "Western"]
WORDS = [  # words people use -> catalog genres
    (r"horror|scar(y|e)|spooky|creepy|slasher|gore|gory|haunt|ghost|zombie|demon|possess|monster|vampire|werewolf|terrif", ["Horror"]),
    (r"funny|comed|laugh|hilarious|silly|goofy|sitcom|stoner|spoof|parody", ["Comedy"]),
    (r"sci.?fi|science fiction|space|alien|robot|cyber|future|dystop|time travel", ["Sci-Fi"]),
    (r"action|explosion|shoot.?out|fight|martial|kung.?fu|car chase|adrenaline", ["Action"]),
    (r"thrill|suspense|tense|edge of|psycholog|twist|mind.?bend|paranoi", ["Thriller"]),
    (r"crime|gangster|mob|mafia|cop|detective|murder|serial killer|noir|heist", ["Crime"]),
    (r"myster|whodunn?it|puzzle|detective", ["Mystery"]),
    (r"romanc|romantic|love story|date night|rom.?com", ["Romance"]),
    (r"cartoon|animat|anime|pixar|ghibli", ["Animation"]),
    (r"kids|family|children", ["Family"]),
    (r"fantasy|magic|wizard|dragon|fairy", ["Fantasy"]),
    (r"adventur|quest|treasure|epic journey", ["Adventure"]),
    (r"war\b|battle|soldier|ww(1|2|i|ii)|vietnam", ["War"]),
    (r"western|cowboy|outlaw", ["Western"]),
    (r"documentar|true story|real life|true crime", ["Documentary"]),
    (r"sad|tear|drama|emotional|moving|heartbreak", ["Drama"]),
    (r"sport|boxing|football|basketball|soccer|racing", ["Sport"]),
    (r"biopic|biograph", ["Biography"]),
    (r"histor|period piece|medieval|ancient", ["History"]),
]
_cache = {}
_lock = threading.Lock()


def _get(url, timeout=12):
    with _lock:
        hit = _cache.get(url)
        if hit and hit[0] > time.time():
            return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read(4_000_000).decode("utf-8", "replace"))
    with _lock:
        _cache[url] = (time.time() + 3600, d)
        if len(_cache) > 400:
            _cache.pop(next(iter(_cache)))
    return d


def _year(m):
    y = re.match(r"\s*(\d{4})", str(m.get("releaseInfo") or m.get("year") or ""))
    return int(y.group(1)) if y else 0


def _card(m, why=""):
    return {"id": m.get("imdb_id") or m.get("id"), "type": m.get("type") or "movie", "name": m.get("name") or "",
            "poster": m.get("poster") or "", "year": _year(m) or "", "rating": m.get("imdbRating") or "",
            "genres": (m.get("genres") or m.get("genre") or [])[:4], "about": (m.get("description") or "")[:300], "why": why}


# ---------- reading the request without AI ----------

def read(q):
    t = " " + q.lower() + " "
    kind = "series" if re.search(r"\b(show|shows|series|tv|episodes?|sitcom|season|binge)\b", t) else "movie"
    genres = []
    for pat, gs in WORDS:
        if re.search(pat, t):
            genres += [g for g in gs if g not in genres]
    yr = None
    names = {"twenties": 1920, "thirties": 1930, "forties": 1940, "fifties": 1950, "sixties": 1960, "seventies": 1970,
             "eighties": 1980, "nineties": 1990, "noughties": 2000, "two thousands": 2000}
    m = re.search(r"\b(20[0-2]0)'?s\b", t) or re.search(r"\b(?:19)?([2-9]0)'?s\b", t)
    if m:
        d = int(m.group(1))
        d = d if d > 100 else 1900 + d
        yr = (d, d + 9)
    else:
        m = re.search(r"\b(twenties|thirties|forties|fifties|sixties|seventies|eighties|nineties|noughties|two thousands)\b", t)
        if m:
            yr = (names[m.group(1)], names[m.group(1)] + 9)
    m = re.search(r"\b(19[2-9]\d|20[0-3]\d)\b", t)
    if m and not yr:
        y = int(m.group(1))
        yr = (y, y)
    if re.search(r"\b(new|recent|latest|this year)\b", t) and not yr:
        yr = (time.gmtime().tm_year - 2, time.gmtime().tm_year)
    if re.search(r"\b(old|classic|vintage|retro)\b", t) and not yr:
        yr = (1930, 1989)
    best = bool(re.search(r"\b(best|great|top|acclaimed|masterpiece|classic|highly rated|good)\b", t))
    deep = bool(re.search(r"\b(underrated|hidden gem|obscure|cult|weird|forgotten|b.?movie|lesser known)\b", t))
    return {"type": kind, "genres": genres[:3], "years": yr, "best": best, "deep": deep}


def _local(q, years=None):
    p = read(q)
    if years:
        p["years"] = years
    kind, gs, yr = p["type"], p["genres"] or [None], p["years"]
    urls = []
    for g in gs[:1]:
        ge = f"genre={urllib.parse.quote(g)}" if g else ""
        sort = ["imdbRating", "top"] if p["best"] else ["top", "imdbRating"]
        skips = [0, 100, 200, 300, 400] if (yr or p["deep"]) else [0, 100]
        for c in sort:
            for s in skips:
                extra = "&".join(x for x in (ge, f"skip={s}" if s else "") if x)
                urls.append(f"{BASE}/catalog/{kind}/{c}{'/' + extra if extra else ''}.json")
    if yr and yr[1] >= 1997 and not p["genres"]:  # the year catalogs: every title from a year (they carry no genres to filter by)
        for y in range(max(yr[0], 1997), min(yr[1], time.gmtime().tm_year) + 1):
            urls.append(f"{BASE}/catalog/{kind}/year/genre={y}.json")
    seen, out = set(), []
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda u: (_safe(u)), urls))
    for d in res:
        for m in (d or {}).get("metas", []):
            k = m.get("imdb_id") or m.get("id")
            if not k or k in seen:
                continue
            y = _year(m)
            if yr and not (yr[0] <= y <= yr[1]):
                continue
            mg = m.get("genres") or m.get("genre") or []
            if p["genres"] and mg and not set(p["genres"]) & set(mg):
                continue
            seen.add(k)
            out.append(m)
    if len(out) < 8:  # thin catalogs: fall back to searching titles for the words themselves
        stop = r"\b(i|want|wanna|to|watch|a|an|the|some|something|movie|movies|film|films|show|shows|series|tv|me|find|from|of|with|and|or|that|is|good|best|really|very|\d0'?s|\d{4})\b"
        words = re.sub(stop, " ", q.lower())
        words = re.sub(r"[^a-z0-9 ]", " ", words).split()
        for w in [" ".join(words[:3])] + words[:4]:
            if len(out) >= 30 or not w:
                break
            for m in (_safe(f"{BASE}/catalog/{kind}/top/search={urllib.parse.quote(w)}.json") or {}).get("metas", []):
                k = m.get("imdb_id") or m.get("id")
                if k and k not in seen and (not yr or yr[0] <= _year(m) <= yr[1]):
                    seen.add(k)
                    out.append(m)
    if p["deep"]:
        out = out[len(out) // 3:] + out[:len(out) // 3]
    elif p["best"]:
        out.sort(key=lambda m: -float(m.get("imdbRating") or 0))
    bits = [("series" if kind == "series" else "films"), ", ".join(g.lower() for g in p["genres"]) or "",
            f"{yr[0]}-{yr[1]}" if yr and yr[0] != yr[1] else (str(yr[0]) if yr else "")]
    note = "Looking for " + " · ".join(b for b in bits if b)
    return {"items": [_card(m) for m in out[:60]], "note": note, "plan": p}


def _safe(u):
    try:
        return _get(u)
    except Exception as e:
        print(f"ask: {u}: {e}", file=sys.stderr)
        return None


# ---------- reading the request with Claude (your own key) ----------

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["note", "picks"],
    "properties": {
        "note": {"type": "string", "description": "One short line on how you read the request."},
        "picks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["title", "year", "type", "why"],
            "properties": {"title": {"type": "string"}, "year": {"type": "integer"},
                           "type": {"type": "string", "enum": ["movie", "series"]},
                           "why": {"type": "string", "description": "Under 15 words."}}}},
    },
}
SYSTEM = ("You pick films and TV series for someone deciding what to watch tonight. Read their request for genre, era, "
          "mood, pace and anything they name, then return 18 to 24 real, released titles that fit it well, best fits first. "
          "Mix famous picks with a few lesser-known ones that fit. Use each title's original release year and its usual "
          "English title. If they ask for something you can't recommend, return an empty list and say why in the note.")


def have_claude():
    if not os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("KHA_NO_ASK_AI"):
        return False
    try:
        import anthropic  # noqa: F401
        return True
    except Exception:
        return False


def _claude(q):
    import anthropic
    client = anthropic.Anthropic(timeout=60.0)
    r = client.beta.messages.create(
        model=MODEL,
        max_tokens=4000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=SYSTEM,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": q[:500]}],
    )
    if r.stop_reason == "refusal":
        return {"note": "Claude wouldn't pick for that one.", "picks": []}
    text = next((b.text for b in r.content if b.type == "text"), "")
    return json.loads(text)


def _find(p):
    t = "series" if p.get("type") == "series" else "movie"
    d = _safe(f"{BASE}/catalog/{t}/top/search={urllib.parse.quote(p.get('title', '')[:80])}.json")
    ms = (d or {}).get("metas", [])
    want = int(p.get("year") or 0)
    name = re.sub(r"[^a-z0-9]", "", p.get("title", "").lower())
    for m in ms:
        if re.sub(r"[^a-z0-9]", "", (m.get("name") or "").lower()) == name and (not want or abs(_year(m) - want) <= 1):
            return m
    for m in ms:
        if want and abs(_year(m) - want) <= 1:
            return m
    return ms[0] if ms and not want else None


def _years(a, b):
    now = time.gmtime().tm_year
    try:
        a = int(a) if str(a).strip() else 0
        b = int(b) if str(b).strip() else 0
    except ValueError:
        return None
    if not a and not b:
        return None
    a, b = max(1900, a or 1900), min(now + 1, b or now + 1)
    return (min(a, b), max(a, b))


def ask(q, yfrom="", yto=""):
    q = re.sub(r"\s+", " ", str(q or "")).strip()[:500]
    yr = _years(yfrom, yto)
    if not q and yr:
        q = "great films"
    if not q:
        raise ValueError("Say what you're in the mood for")
    if have_claude():
        try:
            plan = _claude(q + (f" (released {yr[0]}" + (f" to {yr[1]})" if yr[1] != yr[0] else ")") if yr else ""))
            with ThreadPoolExecutor(8) as ex:
                found = list(ex.map(_find, plan.get("picks", [])[:30]))
            items, seen = [], set()
            for p, m in zip(plan.get("picks", []), found):
                if m and yr and not (yr[0] <= _year(m) <= yr[1]):
                    continue
                if m and (m.get("imdb_id") or m.get("id")) not in seen:
                    seen.add(m.get("imdb_id") or m.get("id"))
                    items.append(_card(m, p.get("why", "")))
            return {"q": q, "by": "claude", "note": plan.get("note", ""), "items": items}
        except Exception as e:
            print(f"ask (Claude): {e.__class__.__name__}: {e}", file=sys.stderr)
            r = _local(q, yr)
            return {"q": q, "by": "local", "note": r["note"] + f" (Claude didn't answer: {e.__class__.__name__})", "items": r["items"]}
    r = _local(q, yr)
    return {"q": q, "by": "local", "note": r["note"], "items": r["items"]}
