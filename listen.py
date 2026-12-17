"""Podcasts, audiobooks and followed feeds for KHA INFOTECH PORTAL.

Podcasts: Apple's public podcast directory (itunes.apple.com search and top charts, no key) finds shows;
episodes come straight from each show's own RSS feed.
Audiobooks: free public-domain recordings from LibriVox, served by the Internet Archive (no key).
Feeds: any RSS or Atom feed you follow, shown on the new tab.

Feeds are fetched by your own portal, with the same safety checks as Reader view: links that
point at your own computer or network are refused. Everything is cached for a while.
"""
import concurrent.futures as cf
import html
import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

try:
    import reader
except Exception:
    reader = None

UA = "Mozilla/5.0 (KHA-Infotech-Portal podcasts)"
_cache = {}
_lock = threading.Lock()


def _get(url, timeout=15, limit=6_000_000):
    """Fetch a public URL. Refuses links to this computer or the local network (also after redirects)."""
    if reader:
        reader.check_host(url)
        opener = reader._opener
    else:
        opener = urllib.request.build_opener()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with opener.open(req, timeout=timeout) as r:
        return r.read(limit)


def _cached(key, ttl, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
        if len(_cache) > 400:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:100]:
                _cache.pop(k, None)
    return val


def _clean(t, n=0):
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t or ""))).strip()
    return t[:n].rstrip() + "…" if n and len(t) > n else t


def _ts(s):
    if not s:
        return 0
    import email.utils
    try:
        return int(email.utils.parsedate_to_datetime(s).timestamp())
    except Exception:
        pass
    try:
        from datetime import datetime, timezone
        d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
    except Exception:
        return 0


def _dur(s):
    """itunes:duration is seconds, MM:SS or HH:MM:SS."""
    s = (s or "").strip()
    try:
        if ":" in s:
            secs = 0
            for p in s.split(":"):
                secs = secs * 60 + int(float(p or 0))
            return secs
        return int(float(s)) if s else 0
    except ValueError:
        return 0


def _safe_link(u):
    u = (u or "").strip()
    return u if re.match(r"^https?://", u, re.I) else ""


# ---------- podcasts (Apple directory) ----------

def _apple_show(r):
    return {"id": str(r.get("collectionId") or r.get("trackId") or ""), "title": r.get("collectionName") or r.get("trackName") or "",
            "author": r.get("artistName") or "", "art": r.get("artworkUrl600") or r.get("artworkUrl100") or "",
            "feed": r.get("feedUrl") or "", "genre": r.get("primaryGenreName") or "", "count": r.get("trackCount") or 0}


def podcast_search(q, country="AU"):
    q = (q or "").strip()[:120]
    if not q:
        return {"shows": []}

    def build():
        u = "https://itunes.apple.com/search?" + urllib.parse.urlencode({"media": "podcast", "entity": "podcast", "term": q, "limit": 40, "country": country})
        res = json.loads(_get(u)).get("results", [])
        return {"shows": [s for s in map(_apple_show, res) if s["feed"]]}
    return _cached(("ps", q.lower(), country), 3600, build)


GENRES = {"": "", "news": "1489", "tech": "1318", "comedy": "1303", "true crime": "1488", "business": "1321", "science": "1533",
          "history": "1487", "sports": "1545", "society": "1324", "health": "1512", "arts": "1301", "education": "1304"}


def podcast_top(country="AU", genre=""):
    country = re.sub(r"[^a-z]", "", (country or "au").lower())[:2] or "au"
    gid = GENRES.get((genre or "").lower(), "")

    def build():
        u = f"https://itunes.apple.com/{country}/rss/toppodcasts/limit=40{'/genre=' + gid if gid else ''}/json"
        ent = json.loads(_get(u)).get("feed", {}).get("entry", [])
        ids = [e.get("id", {}).get("attributes", {}).get("im:id") for e in (ent if isinstance(ent, list) else [ent])]
        ids = [i for i in ids if i and str(i).isdigit()][:40]
        if not ids:
            return {"shows": []}
        look = json.loads(_get("https://itunes.apple.com/lookup?" + urllib.parse.urlencode({"id": ",".join(ids), "entity": "podcast", "country": country})))
        by = {str(r.get("collectionId")): _apple_show(r) for r in look.get("results", [])}
        return {"shows": [by[i] for i in ids if i in by and by[i]["feed"]]}
    return _cached(("pt", country, gid), 6 * 3600, build)


# ---------- any RSS / Atom feed ----------

def _kids(el, name):
    return [c for c in el if c.tag.split("}")[-1] == name]


def _kid(el, name):
    return next(iter(_kids(el, name)), None)


def _txt(el, name):
    c = _kid(el, name)
    return (c.text or "").strip() if c is not None and c.text else ""


def parse_feed(raw, url=""):
    root = ET.fromstring(raw)
    chan = next((e for e in root.iter() if e.tag.split("}")[-1] == "channel"), None)
    atom = chan is None
    head = root if atom else chan
    img = ""
    for c in head:
        t = c.tag.split("}")[-1]
        if t == "image":
            img = c.get("href") or _txt(c, "url") or img
        elif t in ("logo", "icon") and not img:
            img = (c.text or "").strip()
    link = _txt(head, "link")
    if atom:
        l = next((c for c in _kids(head, "link") if c.get("rel") in (None, "alternate")), None)
        link = l.get("href") if l is not None else ""
    out = {"title": _clean(_txt(head, "title"), 200), "author": _clean(_txt(head, "author") or _txt(head, "creator"), 120), "art": _safe_link(img),
           "link": _safe_link(link), "about": _clean(_txt(head, "description") or _txt(head, "summary") or _txt(head, "subtitle"), 600), "feed": url, "items": []}
    for it in root.iter():
        if it.tag.split("}")[-1] not in ("item", "entry"):
            continue
        enc = _kid(it, "enclosure")
        audio = ""
        if enc is not None and (enc.get("type", "").startswith(("audio", "video")) or re.search(r"\.(mp3|m4a|aac|ogg|opus|mp4|m4b)(\?|$)", enc.get("url", ""), re.I)):
            audio = enc.get("url", "")
        if not audio:
            for l in _kids(it, "link"):
                if l.get("rel") == "enclosure" and l.get("href"):
                    audio = l.get("href")
        l = _kid(it, "link")
        lk = (l.get("href") if l is not None and l.get("href") else (l.text if l is not None else "")) or ""
        if atom:
            alt = next((c for c in _kids(it, "link") if c.get("rel") in (None, "alternate")), None)
            lk = alt.get("href") if alt is not None else lk
        im = next((c.get("href") for c in it if c.tag.split("}")[-1] == "image" and c.get("href")), "")
        d = _txt(it, "pubDate") or _txt(it, "published") or _txt(it, "updated") or _txt(it, "date")
        title = _clean(_txt(it, "title"), 300)
        if not title:
            continue
        out["items"].append({"title": title, "url": _safe_link(lk), "audio": _safe_link(audio), "ts": _ts(d), "dur": _dur(_txt(it, "duration")),
                             "id": _txt(it, "guid") or _txt(it, "id") or audio or lk, "art": _safe_link(im),
                             "about": _clean(_txt(it, "summary") or _txt(it, "description") or _txt(it, "encoded") or _txt(it, "content"), 400)})
        if len(out["items"]) >= 400:
            break
    return out


def feed(url, ttl=900):
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise ValueError("That isn't a web link")
    return _cached(("feed", url), ttl, lambda: parse_feed(_get(url), url))


def feeds(urls):
    """Several followed feeds at once, newest items first, for the new tab."""
    urls = [u for u in urls if re.match(r"^https?://", u or "", re.I)][:30]

    def one(u):
        try:
            f = feed(u)
            return [{"title": i["title"], "url": i["url"] or i["audio"], "source": f["title"] or urllib.parse.urlsplit(u).hostname, "ts": i["ts"]}
                    for i in f["items"][:15] if i["url"] or i["audio"]], None
        except Exception as e:
            return [], f"{urllib.parse.urlsplit(u).hostname}: {e.__class__.__name__}"
    items, errs = [], []
    with cf.ThreadPoolExecutor(8) as ex:
        for res, err in ex.map(one, urls):
            items += res
            if err:
                errs.append(err)
    items.sort(key=lambda x: -x["ts"])
    return {"items": items[:80], "errors": errs}


# ---------- audiobooks (LibriVox on the Internet Archive) ----------

BOOK_GENRES = ["", "fiction", "mystery", "science fiction", "adventure", "horror", "romance", "poetry", "philosophy", "history", "children", "humor", "biography"]


def _book_row(d):
    c = d.get("creator") or ""
    return {"id": d.get("identifier", ""), "title": _clean(d.get("title", ""), 200), "author": _clean(", ".join(c) if isinstance(c, list) else c, 160),
            "art": f"https://archive.org/services/img/{d.get('identifier', '')}", "downloads": d.get("downloads") or 0}


def books(q="", genre=""):
    q = (q or "").strip()[:120]
    genre = genre if genre in BOOK_GENRES else ""

    def build():
        query = "collection:librivoxaudio"
        if q:
            safe = re.sub(r'[^\w\s\'-]', " ", q).strip()
            query += f' AND (title:({safe}) OR creator:({safe}))'
        if genre:
            query += f' AND subject:("{genre}")'
        u = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(
            [("q", query), ("fl[]", "identifier"), ("fl[]", "title"), ("fl[]", "creator"), ("fl[]", "downloads"),
             ("sort[]", "downloads desc"), ("rows", "60"), ("output", "json")])
        docs = json.loads(_get(u)).get("response", {}).get("docs", [])
        return {"books": [_book_row(d) for d in docs if d.get("identifier")]}
    return _cached(("bk", q.lower(), genre), 6 * 3600, build)


def book(ident):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", ident or ""):
        raise ValueError("Unknown book")

    def build():
        m = json.loads(_get(f"https://archive.org/metadata/{ident}"))
        meta = m.get("metadata", {})
        files = [f for f in m.get("files", []) if f.get("name", "").lower().endswith(".mp3")]
        low = [f for f in files if f["name"].lower().endswith("_64kb.mp3")]
        files = low or files
        def order(f):
            try:
                return (int(re.match(r"\d+", str(f.get("track", "")) or "x").group()), f["name"])
            except Exception:
                return (9999, f["name"])
        files.sort(key=order)
        chapters = [{"title": _clean(f.get("title") or f["name"].rsplit(".", 1)[0], 200), "audio": f"https://archive.org/download/{ident}/{urllib.parse.quote(f['name'])}",
                     "dur": _dur(str(f.get("length") or "")), "id": f["name"]} for f in files]
        c = meta.get("creator") or ""
        return {"id": ident, "title": _clean(meta.get("title", ""), 200), "author": _clean(", ".join(c) if isinstance(c, list) else c, 160),
                "about": _clean(meta.get("description", ""), 1200), "art": f"https://archive.org/services/img/{ident}",
                "link": f"https://archive.org/details/{ident}", "chapters": chapters}
    return _cached(("book", ident), 24 * 3600, build)


# ---------- the Internet Archive (archive.org): search everything, open any item ----------

IA_TYPES = {"": "", "texts": "texts", "movies": "movies", "audio": "audio", "software": "software", "image": "image", "etree": "etree", "collection": "collection"}


def archive_search(q="", kind="", page=1, sort="", coll=""):
    q = (q or "").strip()[:200]
    coll = coll if re.fullmatch(r"[A-Za-z0-9._-]{1,80}", coll or "") else ""
    kind = IA_TYPES.get(kind or "", "")
    page = max(1, min(int(page or 1), 50))
    sort = sort if sort in ("downloads desc", "publicdate desc", "date desc", "") else ""

    def build():
        parts = []
        if q:
            words = [w for w in re.sub(r"[^\w\s'-]", " ", q).split() if w.upper() not in ("AND", "OR", "NOT")][:12]
            if words:
                allw = " AND ".join(words)
                parts.append(f"(title:({allw}) OR creator:({allw}) OR subject:({allw}))")
        if kind:
            parts.append(f"mediatype:({kind})")
        if coll:
            parts.append(f"collection:({coll})")
        if not parts:
            parts.append("mediatype:(movies OR audio OR texts OR software)")
        query = " AND ".join(parts) + " AND -collection:(stream_only) AND -access-restricted-item:(true)"
        u = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(
            [("q", query)] + [("fl[]", f) for f in ("identifier", "title", "creator", "mediatype", "year", "downloads", "description")] +
            [("sort[]", sort or "downloads desc"), ("rows", "48"), ("page", str(page)), ("output", "json")])
        r = json.loads(_get(u)).get("response", {})
        def one(d):
            c = d.get("creator") or ""
            desc = d.get("description") or ""
            return {"id": d.get("identifier", ""), "title": _clean(d.get("title", "") if isinstance(d.get("title"), str) else str(d.get("title")), 200),
                    "author": _clean(", ".join(c) if isinstance(c, list) else c, 120), "type": d.get("mediatype", ""), "year": str(d.get("year") or "")[:4],
                    "downloads": d.get("downloads") or 0, "about": _clean(" ".join(desc) if isinstance(desc, list) else desc, 240)}
        return {"total": r.get("numFound", 0), "page": page, "items": [one(d) for d in r.get("docs", []) if d.get("identifier")]}
    return _cached(("ia", q.lower(), kind, page, sort, coll), 1800, build)


def archive_item(ident):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", ident or ""):
        raise ValueError("Unknown item")

    def build():
        m = json.loads(_get(f"https://archive.org/metadata/{ident}"))
        if not m or not m.get("metadata"):
            raise ValueError("That item isn't on the Internet Archive")
        meta = m["metadata"]
        files = m.get("files", [])
        dl = lambda f: f"https://archive.org/download/{ident}/{urllib.parse.quote(f['name'])}"
        def pick(exts, prefer=None):
            out = [f for f in files if f.get("name", "").lower().endswith(exts) and not f.get("private")]
            if prefer:
                best = [f for f in out if prefer(f)]
                out = best or out
            return out
        vids = pick((".mp4", ".webm", ".ogv", ".m4v"), lambda f: f.get("source") == "derivative" or "h.264" in (f.get("format") or "").lower())
        if any(f["name"].lower().endswith(".mp4") for f in vids):
            vids = [f for f in vids if f["name"].lower().endswith(".mp4")]
        auds = pick((".mp3",), lambda f: f["name"].lower().endswith("_64kb.mp3")) or pick((".mp3", ".ogg", ".flac", ".m4a"))
        imgs = [f for f in pick((".jpg", ".jpeg", ".png", ".gif")) if not re.search(r"(_thumb|__ia_thumb|\.thumbs/)", f["name"], re.I)]
        docs = pick((".pdf", ".epub", "_djvu.txt"))
        def row(f):
            dur = _dur(str(f.get("length") or ""))
            return {"title": _clean(f.get("title") or f["name"].rsplit("/", 1)[-1].rsplit(".", 1)[0], 200), "url": dl(f), "name": f["name"], "dur": dur,
                    "size": int(f.get("size") or 0)}
        def order(f):
            try:
                return (int(re.match(r"\d+", str(f.get("track", "")) or "x").group()), f["name"])
            except Exception:
                return (99999, f["name"])
        c = meta.get("creator") or ""
        d = meta.get("description") or ""
        return {"id": ident, "title": _clean(meta.get("title", "") if isinstance(meta.get("title"), str) else str(meta.get("title")), 300),
                "author": _clean(", ".join(c) if isinstance(c, list) else c, 200), "type": meta.get("mediatype", ""), "date": str(meta.get("date") or meta.get("year") or "")[:20],
                "about": _clean(" ".join(d) if isinstance(d, list) else d, 3000), "art": f"https://archive.org/services/img/{ident}",
                "link": f"https://archive.org/details/{ident}", "embed": f"https://archive.org/embed/{ident}",
                "videos": [row(f) for f in sorted(vids, key=order)][:200], "audio": [row(f) for f in sorted(auds, key=order)][:400],
                "images": [row(f) for f in imgs][:60], "docs": [row(f) for f in docs][:20],
                "collection": (meta.get("collection") if isinstance(meta.get("collection"), list) else [meta.get("collection")] if meta.get("collection") else [])[:5]}
    return _cached(("iai", ident), 6 * 3600, build)


def wayback(url):
    """The newest saved copy of a web page, from the Wayback Machine."""
    url = (url or "").strip()[:2000]
    if not url:
        raise ValueError("Type a web address")
    d = json.loads(_get("https://archive.org/wayback/available?" + urllib.parse.urlencode({"url": url})))
    s = (d.get("archived_snapshots") or {}).get("closest") or {}
    return {"url": url, "snapshot": s.get("url", "").replace("http://", "https://", 1), "time": s.get("timestamp", ""), "available": bool(s.get("available"))}
