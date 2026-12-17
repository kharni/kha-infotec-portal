"""BINGE: the public CyTube rooms (cytu.be) that play shows and films around the clock, with posters.

The room list is CyTube's own public channel list. Rooms marked adult or with crude names are left out.
Posters come from Cinemeta (the free catalog Stremio uses), matched by the show's name. Rooms seen before
are remembered (just their names) so a quiet room stays on the list. Switch it off with --no-binge.
"""
import html
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (KHA-Infotech-Portal binge)"
HOME = "https://cytu.be/"
CINEMETA = "https://v3-cinemeta.strem.io/catalog/{t}/top/search={q}.json"
_lock = threading.Lock()
_cache = {"at": 0, "rooms": []}
_posters = {}
DATA_DIR = None

ADULT = re.compile(r"gay\s*dungeon|18\s*\+|\+\s*18|nsfw|porn|xxx|\bjav\b|hentai|onlyfans|nud[ei]|\bsex|fuck|\bcum|goon|step\s*(daughter|sis|mom)|teen|bbw|pmv|\banal\b|milf|"
                   r"teaser|bikini|\bbbc\b(?!.?(one|two|news|earth|america))|nigg|faggot|retard|hardcore|digital\s*desire|new sensations|raw video", re.I)
SLUG_NOISE = re.compile(r"[-_ ]?(zaelesh|show|channel|tv|uncut)$", re.I)


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(3_000_000)


def _store():
    return os.path.join(DATA_DIR or ".", "binge.json")


def _load_known():
    try:
        with open(_store(), encoding="utf-8") as f:
            d = json.load(f)
        return d.get("rooms", {}), d.get("posters", {})
    except Exception:
        return {}, {}


def _save_known(rooms, posters):
    try:
        tmp = _store() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"rooms": rooms, "posters": posters}, f)
        os.replace(tmp, _store())
    except Exception:
        pass


def show_name(slug):
    """American-Dad -> American Dad, Family-Guy-Show -> Family Guy, RickandMortyTV -> Rick and Morty."""
    s = SLUG_NOISE.sub("", slug.strip("-_ "))
    s = SLUG_NOISE.sub("", s)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    s = re.sub(r"(?i)\band\b", "and", s)
    s = re.sub(r"[-_]+", " ", s).strip()
    return re.sub(r"\s+", " ", s) or slug


def clean_title(t, slug):
    t = re.sub(r"\(\s*" + re.escape(slug) + r"\s*\)\s*$", "", t)
    t = re.sub(r"[❌✖╳⭐★✦✨🔥💀💥🍿🟥🟧🟨🟩🟦🟪⬜🔴🟠🟢]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -|:")
    return t[:140]


def _parse(page):
    rows = []
    for m in re.finditer(r'<tr><td><a href="/r/([A-Za-z0-9_-]{1,40})">(.*?)</a></td><td>(\d+)</td><td>(.*?)</td></tr>', page, re.S):
        slug, title, users, now = m.group(1), html.unescape(re.sub(r"<[^>]+>", "", m.group(2))), int(m.group(3)), html.unescape(re.sub(r"<[^>]+>", "", m.group(4)))
        if ADULT.search(slug) or ADULT.search(title) or ADULT.search(now):
            continue
        rows.append({"slug": slug, "name": show_name(slug), "title": clean_title(title, slug), "users": users,
                     "now": "" if now.strip() == "(Nothing Playing)" else now.strip()[:160]})
    return rows


def _words(s):
    return set(re.findall(r"[a-z0-9]{2,}", s.lower().replace("'", "").replace("’", ""))) - {"the", "and", "of", "show", "tv", "classic", "uncensored"}


EP = re.compile(r"(?i)^(.*?)[\s._-]*(?:\(\d{4}\)\s*)?[\s._-]*(?:s\d{1,2}\s*e\d{1,3}|season\s*\d+|\d{1,2}x\d{2}|episode\s*\d+)")


def show_from(now):
    """The show in 'Bob's Burgers S10E01 The Ring', or '' when it doesn't look like an episode."""
    m = EP.match(now or "")
    name = re.sub(r"[._]+", " ", m.group(1)).strip(" -|:.") if m else ""
    return name if 2 <= len(name) <= 60 else ""


def poster(name, strict=False):
    """A poster for a room named after a show or film, or None when nothing matches well.
    strict: the name must match the catalog's title exactly (for rooms we only know by their name)."""
    key = ("=" if strict else "") + name.lower()
    with _lock:
        if key in _posters:
            return _posters[key]
    found = None
    want = _words(name)
    if want and not (strict and len(name.split()) < 2):
        for t in ("series", "movie"):
            try:
                d = json.loads(_get(CINEMETA.format(t=t, q=urllib.parse.quote(name)), timeout=10))
            except Exception:
                continue
            for meta in (d.get("metas") or [])[:5]:
                got = _words(meta.get("name", ""))
                ok = got == want if strict else got and len(want & got) / len(want | got) >= 0.6
                if ok and str(meta.get("poster", "")).startswith("https://"):
                    found = {"poster": meta["poster"], "title": meta.get("name", ""), "year": meta.get("releaseInfo", ""), "imdb": meta.get("imdb_id", "")}
                    break
            if found:
                break
    with _lock:
        _posters[key] = found or {}
    return found


def rooms(force=False):
    with _lock:
        if not force and time.time() - _cache["at"] < 180 and _cache["rooms"]:
            return {"rooms": _cache["rooms"], "at": _cache["at"]}
    known, saved = _load_known()
    with _lock:
        for k, v in saved.items():
            _posters.setdefault(k, v)
    live = _parse(_get(HOME).decode("utf-8", "replace"))
    now = int(time.time())
    seen = {r["slug"] for r in live}
    for r in live:
        known[r["slug"]] = {"name": r["name"], "title": r["title"], "last": now}
    out = list(live)
    for slug, k in known.items():  # rooms seen before that are quiet right now (forgotten after 60 days)
        if slug not in seen and now - k.get("last", 0) < 60 * 86400 and not ADULT.search(slug + " " + k.get("title", "")):
            out.append({"slug": slug, "name": k.get("name") or show_name(slug), "title": k.get("title", ""), "users": 0, "now": "", "quiet": True})
    known = {s: k for s, k in known.items() if now - k.get("last", 0) < 60 * 86400}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        def pick(r):
            show = show_from(r["now"])
            return (poster(show) if show else None) or poster(r["name"], strict=True)
        ps = list(ex.map(pick, out))
    for r, p in zip(out, ps):
        if p:
            r.update(poster=p["poster"], show=p["title"], year=p["year"])
            n = lambda x: re.sub(r"^the", "", re.sub(r"[^a-z0-9]", "", x.lower()))
            if n(p["title"]) == n(r["name"]):  # Rickand Morty -> Rick and Morty
                r["name"] = p["title"]
        r["url"] = HOME + "r/" + r["slug"]
    with _lock:
        _cache.update(at=time.time(), rooms=out)
        posters = dict(_posters)
    _save_known(known, posters)
    return {"rooms": out, "at": _cache["at"]}


# ---------- what a room is playing right now, so it plays inside the portal ----------

_now = {}
QUALITY = ("2160", "1440", "1080", "720", "540", "480", "360", "240")


def _server(slug):
    d = json.loads(_get(f"{HOME}socketconfig/{urllib.parse.quote(slug)}.json"))
    servers = d.get("servers") or []
    pick = next((s for s in servers if s.get("secure")), None) or (servers[0] if servers else None)
    if not pick or not re.match(r"^https?://[a-z0-9.-]+\.cytu\.be(:\d+)?$|^https?://cytu\.be(:\d+)?$", pick.get("url", "")):
        raise ValueError("CyTube didn't say where this room lives")
    return pick["url"]


def _join(slug, wait=8.0):
    """Join the room as a guest over socket.io (long-polling, like CyTube's own page) and read the media it announces."""
    import http.cookiejar
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    base = _server(slug) + "/socket.io/?EIO=4&transport=polling"
    hdr = {"User-Agent": UA, "Origin": "https://cytu.be", "Referer": f"{HOME}r/{slug}"}

    def get(sid=None):
        u = base + (f"&sid={sid}" if sid else "") + f"&t={int(time.time() * 1000)}"
        with op.open(urllib.request.Request(u, headers=hdr), timeout=wait + 5) as r:
            return r.read(2_000_000).decode("utf-8", "replace")

    def post(sid, body):
        with op.open(urllib.request.Request(base + f"&sid={sid}", data=body.encode(), method="POST", headers={**hdr, "Content-Type": "text/plain;charset=UTF-8"}), timeout=10) as r:
            return r.read(1000)
    h = get()
    sid = json.loads(h[h.index("{"):])["sid"]
    post(sid, "40")
    get(sid)
    post(sid, "42" + json.dumps(["joinChannel", {"name": slug}]))
    media, upd, err = None, None, None
    end = time.time() + wait
    try:
        while time.time() < end and not (media and upd):
            for pkt in get(sid).split("\x1e"):
                if pkt == "2":
                    post(sid, "3")
                elif pkt.startswith("42"):
                    try:
                        ev = json.loads(pkt[2:])
                    except ValueError:
                        continue
                    if ev[0] == "changeMedia":
                        media = ev[1]
                    elif ev[0] == "mediaUpdate":
                        upd = ev[1]
                    elif ev[0] in ("errorMsg", "needPassword", "kick"):
                        err = ev[1].get("msg") if isinstance(ev[1], dict) else "This room is locked"
                        end = 0
                        break
            if media and not upd:
                end = min(end, time.time() + 1.5)
    finally:
        try:
            post(sid, "41")
        except Exception:
            pass
    if err and not media:
        raise ValueError(err if isinstance(err, str) else "CyTube refused")
    return media, upd


def _direct(meta):
    d = (meta or {}).get("direct") or {}
    for q in QUALITY:
        for s in d.get(q) or []:
            if str(s.get("link", "")).startswith(("http://", "https://")):
                return s["link"], s.get("contentType", "")
    for q, lst in d.items():
        for s in lst or []:
            if str(s.get("link", "")).startswith(("http://", "https://")):
                return s["link"], s.get("contentType", "")
    return None, ""


def now(slug):
    """What a room is playing, ready for the portal's player: a video file or stream, or a YouTube video."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", slug or ""):
        raise ValueError("Not a room")
    with _lock:
        hit = _now.get(slug)
        if hit and time.time() - hit["fetched"] < 12:
            return dict(hit, at=hit["at"] + (time.time() - hit["fetched"]) * (0 if hit.get("paused") else 1))
    media, upd = _join(slug)
    if not media:
        raise ValueError("Nothing is playing in this room right now")
    typ, mid, title = media.get("type"), str(media.get("id", "")), str(media.get("title", ""))[:200]
    at = float((upd or {}).get("currentTime", media.get("currentTime", 0)) or 0)
    out = {"room": slug, "title": title, "type": typ, "dur": media.get("seconds") or 0, "at": max(0.0, at),
           "paused": bool((upd or {}).get("paused", media.get("paused", False))), "fetched": time.time(), "src": "", "mime": "", "yt": "", "page": ""}
    if typ == "yt":
        out["yt"] = mid
    elif typ in ("fi", "hl") and mid.startswith(("http://", "https://")):
        out["src"], out["mime"] = mid, ("application/x-mpegURL" if typ == "hl" or ".m3u8" in mid else "")
    else:
        link, ctype = _direct(media.get("meta"))
        if link:
            out["src"], out["mime"] = link, ctype
        elif typ == "vi":
            out["page"] = f"https://player.vimeo.com/video/{urllib.parse.quote(mid)}"
        elif typ == "dm":
            out["page"] = f"https://www.dailymotion.com/embed/video/{urllib.parse.quote(mid)}"
        elif typ == "tw":
            out["page"] = f"https://player.twitch.tv/?channel={urllib.parse.quote(mid)}&parent=localhost"
    if out["src"]:  # through this computer, so hosts that only serve CyTube (by its referrer) play here too
        try:
            import media
            out["play"] = media.proxy_url(out["src"], "https://cytu.be/")
        except Exception:
            pass
    if not (out["src"] or out["yt"] or out["page"]):
        out["why"] = f"This room is playing something only CyTube's page can show ({typ})."
    with _lock:
        _now[slug] = out
        if len(_now) > 300:
            _now.clear()
    return dict(out)
