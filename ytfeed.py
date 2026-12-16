"""YouTube channel feeds without an API key.

Every YouTube channel has a public Atom feed of its 15 newest videos at
https://www.youtube.com/feeds/videos.xml?channel_id=UC...  KHA INFOTECH PORTAL reads that
for uploads. To turn a link or @handle into a channel ID, and to see whether a
channel is live right now, it reads the channel's public page (unofficial:
switched off by --official-only, in which case only UC... IDs and uploads work).
"""
import json
import random
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
CID = re.compile(r"UC[A-Za-z0-9_-]{22}")
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "m": "http://search.yahoo.com/mrss/"}
_cache = {}


def _get(url, timeout=15):
    # SOCS skips the cookie-consent page YouTube shows in some countries
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9", "Cookie": "SOCS=CAI; CONSENT=YES+1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        host = urllib.parse.urlparse(r.geturl()).hostname or ""
        if not (host == "youtube.com" or host.endswith(".youtube.com")):
            raise RuntimeError("YouTube sent us somewhere else (" + host + ")")
        return r.read(3_000_000).decode("utf-8", "replace")


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    if len(_cache) > 2000:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:500]:
            _cache.pop(k, None)
    return val


def _meta(html, prop):
    m = re.search(r'<meta (?:property|name)="%s" content="([^"]*)"' % re.escape(prop), html)
    return _unescape(m.group(1)) if m else None


def _unescape(s):
    import html as h
    return h.unescape(s or "")


def channel_url(text):
    """Turn whatever the person pasted into (channel id or None, page url to look it up)."""
    t = (text or "").strip()
    m = CID.search(t)
    if m and ("/channel/" in t or t.startswith("UC")):
        return m.group(0), None
    if t.startswith("@") and re.fullmatch(r"@[\w.\-]{2,100}", t):
        return None, "https://www.youtube.com/" + urllib.parse.quote(t, safe="@")
    if not re.match(r"https?://", t):
        t = "https://" + t
    u = urllib.parse.urlparse(t)
    host = (u.hostname or "").lower()
    if not (host == "youtube.com" or host.endswith(".youtube.com")):
        if re.fullmatch(r"[\w.\-]{2,100}", (text or "").strip()):
            return None, "https://www.youtube.com/@" + urllib.parse.quote(text.strip())
        return None, None
    parts = [p for p in u.path.split("/") if p]
    if not parts:
        return None, None
    if parts[0] == "watch":
        return None, "https://www.youtube.com/watch?" + u.query
    return None, "https://www.youtube.com/" + "/".join(urllib.parse.quote(p, safe="@") for p in parts[:2])


def resolve(text, official_only=False):
    cid, page = channel_url(text)
    if cid and (official_only or not page):
        info = {"id": cid, "title": None, "avatar": None}
        try:
            f = feed(cid)
            info["title"] = f.get("title")
        except Exception:
            pass
        return info
    if not page:
        raise ValueError("That doesn't look like a YouTube channel link, @handle or channel ID")
    if official_only:
        raise ValueError("With --official-only, paste the channel ID (starts with UC) or a youtube.com/channel/UC… link")

    def look():
        html = _get(page)
        m = (re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]{22})"', html)
             or re.search(r'"externalId":"(UC[A-Za-z0-9_-]{22})"', html)
             or re.search(r'"channelId":"(UC[A-Za-z0-9_-]{22})"', html))
        if not m:
            raise ValueError("Couldn't find that channel on YouTube")
        handle = re.search(r'"canonicalBaseUrl":"/(@[^"]+)"', html)
        return {"id": m.group(1), "title": _meta(html, "og:title"), "avatar": _meta(html, "og:image"),
                "handle": handle.group(1) if handle else None}
    return _cached("resolve:" + page.lower(), 86400, look)


def feed(cid):
    def load():
        xml = _get("https://www.youtube.com/feeds/videos.xml?channel_id=" + cid)
        root = ET.fromstring(xml)
        title = root.findtext("a:title", default="", namespaces=NS)
        vids = []
        for e in root.findall("a:entry", NS):
            vid = e.findtext("yt:videoId", default="", namespaces=NS)
            if not vid:
                continue
            stats = e.find("m:group/m:community/m:statistics", NS)
            vids.append({"id": vid, "title": e.findtext("a:title", default="", namespaces=NS),
                         "published": e.findtext("a:published", default="", namespaces=NS),
                         "views": int(stats.get("views") or 0) if stats is not None else None,
                         "short": "/shorts/" in ((e.find("a:link", NS).get("href") if e.find("a:link", NS) is not None else "") or "")})
        return {"title": title, "videos": vids}
    return _cached("feed:" + cid, 600, load)


def live_now(cid):
    """The video ID if the channel is live right now, else None. Reads the public /live page."""
    def look():
        html = _get(f"https://www.youtube.com/channel/{cid}/live")
        if '"isLiveNow":true' not in html and '"isLive":true' not in html:
            return None
        m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([A-Za-z0-9_-]{11})"', html) \
            or re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', html)
        if not m:
            return None
        viewers = re.search(r'"originalViewCount":"(\d+)"', html) or re.search(r'"concurrentViewers":"(\d+)"', html)
        return {"id": m.group(1), "title": _meta(html, "og:title") or "", "viewers": int(viewers.group(1)) if viewers else None}
    return _cached("live:" + cid, 180, look)


def feeds(ids, official_only=False):
    out = []
    for cid in ids[:60]:
        ch = {"id": cid, "videos": [], "live": None, "error": None}
        try:
            f = feed(cid)
            ch["title"], ch["videos"] = f["title"], f["videos"]
        except Exception as e:
            ch["error"] = f"feed: {e}"
        if not official_only:
            try:
                ch["live"] = live_now(cid)
            except Exception:
                pass
        out.append(ch)
    return out


def demo_feeds(ids):
    now = datetime.now(timezone.utc)
    out = []
    for n, cid in enumerate(ids[:60]):
        rng = random.Random(cid)
        title = "Demo channel " + cid[-4:]
        vids = [{"id": "dQw4w9WgXcQ", "title": f"[DEMO] {rng.choice(['Road trip vlog', 'Night stream highlights', 'Q&A', 'Cooking with chat', 'IRL in Sydney', 'Reacting to clips'])} #{i + 1}",
                 "published": (now - timedelta(hours=rng.randint(1, 24 * 20))).isoformat(), "views": rng.randint(50, 90000), "short": rng.random() < .2}
                for i in range(rng.randint(4, 9))]
        live = {"id": "dQw4w9WgXcQ", "title": f"[DEMO] {title} is live", "viewers": rng.randint(20, 3000)} if n % 3 == 0 else None
        out.append({"id": cid, "title": title, "videos": vids, "live": live, "error": None})
    return out


if __name__ == "__main__":
    import sys
    print(json.dumps(resolve(sys.argv[1]), indent=1))
